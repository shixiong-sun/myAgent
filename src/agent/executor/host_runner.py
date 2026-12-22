"""Agent Host 侧运行器：收到 agent.run 后在本机拉起 CLI Agent 并回传 agent.* 事件。

为什么要有这一层：
    云端只负责调度，真正动手的 Agent（claude / codex / hermes）装在这台 Mac 上；
    本模块把云端下发的 AgentRequest 落到 build_adapter + 本地 AgentRecord，
    再把适配器回调翻译成 WebSocket 事件。旧 capability.run 路径不受影响。
"""

from __future__ import annotations

import asyncio
import os
import tempfile
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from agent.agents.adapters import build_adapter
from agent.agents.base import AgentAdapter, AgentRequest, AgentResult
from agent.agents.registry import (
    AgentRecord,
    load_agent_entries,
    load_local_agent_entries,
)
from agent.agents.safety import UnsafeAgentRequest, resolve_working_directory
from agent.config.settings import get_settings
from agent.core.logging import get_logger
from agent.executor.log_spool import AgentLogSpool
from agent.executor.result_outbox import AgentTerminalResultOutbox
from agent.schemas.enums import AgentRunStatus, AgentStatus, MessageType
from agent.schemas.messages import (
    AgentCompletedPayload,
    AgentEventPayload,
    AgentFailedPayload,
    AgentRunPayload,
    AgentStartedPayload,
)

logger = get_logger(__name__)

# (消息类型, task_id, payload) → 发送一条上行消息
SendEvent = Callable[[MessageType, str | None, dict[str, Any]], Coroutine[Any, Any, None]]


def _merged_agent_entries(config_path: Path | None = None) -> list[dict[str, Any]]:
    """本机配置优先，主配置补齐。

    config/agents.local.yaml 写真正的 command（Mac 视角）；
    config/agents.yaml 是云端视角（adapter_type: host，没有 command）。
    同名 id 以本机配置为准，只在本机文件没写某个 id 时才回退主配置，
    这样两边都有定义的老条目（如 mac_host）不会因为拆分而突然消失。
    """
    local: list[dict[str, Any]] = []
    main: list[dict[str, Any]] = []
    if config_path is not None:
        local = load_local_agent_entries(config_path)
    else:
        local = load_local_agent_entries()
        main = load_agent_entries()

    seen = {str(entry.get("id") or "") for entry in local}
    merged = list(local)
    for entry in main:
        if str(entry.get("id") or "") not in seen:
            merged.append(entry)
    return merged


def local_agent_ids(config_path: Path | None = None) -> list[str]:
    """本机真正配了 command 的 Agent id 列表（注册时上报给云端）。"""
    ids: list[str] = []
    for entry in _merged_agent_entries(config_path):
        agent_id = str(entry.get("id") or "").strip()
        raw_config = entry.get("config")
        config = raw_config if isinstance(raw_config, dict) else {}
        if agent_id and config.get("command"):
            ids.append(agent_id)
    return ids


def load_local_agent(
    agent_id: str, config_path: Path | None = None
) -> AgentRecord | None:
    """从本机 Agent 配置里读取一个 Agent 的执行方式。

    Host 侧不查数据库：执行器可能单独启动，也不该依赖云端库；
    配置文件里的 command 才是本机真正要执行的命令。
    """
    entries = _merged_agent_entries(config_path)
    for entry in entries:
        if str(entry.get("id") or "") != agent_id:
            continue

        raw_config = entry.get("config")
        config = (
            {str(key): value for key, value in raw_config.items()}
            if isinstance(raw_config, dict)
            else {}
        )
        raw_capabilities = entry.get("capabilities")
        capabilities = (
            [str(item) for item in raw_capabilities]
            if isinstance(raw_capabilities, list)
            else []
        )
        settings = get_settings()
        try:
            timeout_seconds = int(
                entry.get("timeout_seconds", settings.agent_timeout_seconds)
            )
        except (TypeError, ValueError):
            timeout_seconds = settings.agent_timeout_seconds
        try:
            max_concurrency = int(entry.get("max_concurrency", 1))
        except (TypeError, ValueError):
            max_concurrency = 1

        return AgentRecord(
            id=agent_id,
            name=str(entry.get("name") or agent_id),
            adapter_type=str(entry.get("adapter_type") or "cli"),
            capabilities=capabilities,
            config=config,
            enabled=True,
            status=AgentStatus.ONLINE.value,
            max_concurrency=max(1, max_concurrency),
            timeout_seconds=max(1, timeout_seconds),
            last_health_at=None,
            last_error=None,
        )
    return None


class AgentHostRunner:
    """ExecutorClient 内部的 Agent 运行管理器。"""

    def __init__(self, spool_path: Path | None = None) -> None:
        """初始化 Agent 路由与本地离线日志队列；测试可注入独立 SQLite 路径。"""
        self._adapters: dict[str, AgentAdapter] = {}
        settings = get_settings()
        spool_path = spool_path or getattr(settings, "idempotency_db_path", None)
        if spool_path is None:
            spool_path = (
                Path(tempfile.gettempdir())
                / f"myagent-agent-log-spool-{os.getpid()}.sqlite3"
            )
        self._log_spool = AgentLogSpool(Path(spool_path))
        # 终态结果 outbox：与日志 spool 共用同一个 SQLite 文件，但使用独立表；
        # 日志与终态结果的生命周期/ACK 语义不同，不能混用。
        self._result_outbox = AgentTerminalResultOutbox(Path(spool_path))

    # ---- 终态结果 outbox 访问口（ExecutorClient 补传与 ACK 使用）----
    def pending_results(
        self, limit: int = 100, retry_after_seconds: float = 30.0
    ) -> list[dict[str, Any]]:
        """取未确认的终态结果，供重连/超时补传。"""
        return self._result_outbox.pending(
            limit, retry_after_seconds=retry_after_seconds
        )

    def mark_result_attempt(self, result_id: str) -> int:
        """记录一次发送尝试，返回累计尝试次数。"""
        return self._result_outbox.record_attempt(result_id)

    def mark_result_sent(self, result_id: str) -> bool:
        """WebSocket 发送成功：只标记 sent_at，等云端 ACK 才删除。"""
        return self._result_outbox.mark_sent(result_id)

    def acknowledge_result(self, result_id: str) -> bool:
        """收到云端 agent.result_ack 后删除匹配行；未知/重复 ACK 返回 False。"""
        return self._result_outbox.acknowledge(result_id)

    def reject_result(self, result_id: str, reason: str) -> bool:
        """永久拒绝后将结果保留在本地死信区，不再自动重发。"""
        return self._result_outbox.reject(result_id, reason)

    def dead_letter_results(self, limit: int = 100) -> list[dict[str, Any]]:
        """读取死信结果，供人工排障；不会自动发送。"""
        return self._result_outbox.dead_letters(limit)

    def reject_result(self, result_id: str, reason: str) -> bool:
        """永久拒绝后将结果保留在本地死信区，不再自动重发。"""
        return self._result_outbox.reject(result_id, reason)

    def dead_letter_results(self, limit: int = 100) -> list[dict[str, Any]]:
        """读取死信结果，供人工排障；不会自动发送。"""
        return self._result_outbox.dead_letters(limit)

    def reset_pending_result_sends(self) -> None:
        """新连接注册成功后，未 ACK 的终态结果全部重新进入待发送状态。"""
        self._result_outbox.reset_inflight()

    def pending_result_count(self) -> int:
        """本机尚未收到云端 ACK 的终态结果数量。"""
        return self._result_outbox.count()

    def get_result(self, result_id: str) -> dict[str, Any] | None:
        """按 result_id 读取终态结果（ACK 日志关联 run/task 用）。"""
        return self._result_outbox.get(result_id)

    def pending_result_oldest_age_seconds(self) -> float | None:
        """最早一条未确认终态结果的年龄（秒）。"""
        return self._result_outbox.oldest_pending_age_seconds()

    def result_outbox_stats(self) -> dict[str, Any]:
        """执行端观测指标：待确认结果数、最老年龄、累计发送尝试次数。"""
        return self._result_outbox.stats()


    def pending_logs(
        self, limit: int = 500, retry_after_seconds: float = 30.0
    ) -> list[dict[str, Any]]:
        """取未发送或 ACK 超时的本地日志，供重连/定时补传。"""
        return self._log_spool.pending(limit, retry_after_seconds=retry_after_seconds)

    def acknowledge_log(self, log_id: str) -> bool:
        """收到云端持久化 ACK 后删除本地日志。"""
        return self._log_spool.acknowledge(log_id)

    def pending_log_count(self) -> int:
        """本机尚未补传成功的日志数量。"""
        return self._log_spool.count()

    def mark_log_sent(self, log_id: str) -> bool:
        """记录当前连接已发送，等待服务端持久化 ACK。"""
        return self._log_spool.mark_sent(log_id)

    def reset_pending_log_sends(self) -> None:
        """新连接注册成功后，允许所有未 ACK 日志重新发送。"""
        self._log_spool.reset_inflight()

    async def handle_run(
        self,
        send: SendEvent,
        payload: dict[str, Any],
        config_path: Path | None = None,
    ) -> None:
        """执行一次 agent.run 并回传 started / log / progress / completed / failed。"""
        try:
            request_payload = AgentRunPayload.model_validate(payload)
        except ValidationError as exc:
            raw_run_id = payload.get("run_id") if isinstance(payload, dict) else None
            logger.warning("拒绝不符合协议的 agent.run payload：%s", exc)
            if isinstance(raw_run_id, str) and raw_run_id:
                raw_agent_id = payload.get("agent_id") if isinstance(payload, dict) else ""
                await self._send_failed(
                    send,
                    str(payload.get("task_id") or "") or None,
                    raw_run_id,
                    "agent.run payload 不符合协议，请检查云端与执行器版本",
                    exit_code=None,
                    meta={"protocol_error": True},
                    agent_id=str(raw_agent_id or ""),
                    subtask_id=(
                        str(payload.get("subtask_id") or "") or None
                        if isinstance(payload, dict)
                        else None
                    ),
                )
            return

        payload = request_payload.model_dump(mode="python", exclude_none=True)
        run_id = request_payload.run_id
        agent_id = request_payload.agent_id
        task_id = request_payload.task_id or None
        subtask_id = request_payload.subtask_id or None

        record = load_local_agent(agent_id, config_path)
        if record is None or record.adapter_type not in {"cli", "host"}:
            await self._send_failed(
                send,
                task_id,
                run_id,
                f"本机未配置 CLI Agent：{agent_id}（检查 config/agents.local.yaml）",
                exit_code=None,
                meta={},
                agent_id=agent_id,
                subtask_id=subtask_id,
            )
            return

        # 本机目录校验：云端只做过形状校验，真实存在性与白名单必须在执行这台机器上判。
        #
        # 校验失败时**降级而不是判死**：工作目录只是「让 Agent 少猜路径」的增强信息
        # （见 workflow/planner.py 的同名说明）。模型偶尔会把一句中文里的词当目录名，
        # 例如「查看磁盘分区」→ working_directory="/分区"，本机根本没这个目录。
        # 以前这里直接 failed，用户看到的是「路径越界」而不知道自己在等什么；
        # 现在丢掉这个目录、按 Agent 默认目录跑，并把降级事实写进日志与结果 meta。
        raw_working_dir = payload.get("working_directory")
        working_dir_note: str | None = None
        if raw_working_dir:
            try:
                resolve_working_directory(
                    str(raw_working_dir), get_settings(), mode="local"
                )
            except UnsafeAgentRequest as exc:
                working_dir_note = f"工作目录 {raw_working_dir} 在本机不可用（{exc}），已改用默认目录"
                logger.warning("run=%s %s", run_id, working_dir_note)
                await send(
                    MessageType.AGENT_LOG, task_id, {"run_id": run_id, "message": working_dir_note}
                )
                payload = {**payload, "working_directory": None}

        if record.adapter_type == "host":
            # host 是「云端视角」的路由语义：这类 Agent 由执行器远程承接。
            # 落到本机后真正执行它的仍是一条 CLI 命令，必须按 CLI 适配器拉起；
            # 没有 command 说明这台机器根本不知道该跑什么，直接给出可排查的错误。
            if not record.config.get("command"):
                await self._send_failed(
                    send,
                    task_id,
                    run_id,
                    f"本机 Agent {agent_id} 缺少 config.command，无法拉起",
                    exit_code=None,
                    meta={},
                    agent_id=agent_id,
                    subtask_id=subtask_id,
                )
                return
            record.adapter_type = "cli"

        adapter = build_adapter(record)
        self._adapters[run_id] = adapter
        try:
            await send(
                MessageType.AGENT_STARTED,
                task_id,
                AgentStartedPayload(run_id=run_id).model_dump(mode="json"),
            )
            request = _build_request(payload)
            # on_event 是同步回调；先挂成 task，结算前统一等它们发完，保证事件顺序
            event_tasks: list[asyncio.Task[None]] = []

            def on_event(kind: str, message: str) -> None:
                message_type = (
                    MessageType.AGENT_PROGRESS
                    if kind == "progress"
                    else MessageType.AGENT_LOG
                )
                log_kind = "agent_progress" if kind == "progress" else "agent_log"
                log_id: str | None = None
                try:
                    # 先落本地 SQLite，再发送 WebSocket；断线时记录仍留在 spool。
                    log_id = self._log_spool.append(
                        task_id=task_id or "",
                        run_id=run_id,
                        subtask_id=str(payload.get("subtask_id") or "") or None,
                        agent_id=agent_id,
                        kind=log_kind,
                        message=message,
                    )
                except Exception:  # noqa: BLE001 - 在线发送仍继续，错误会留在 Host 日志
                    logger.exception("Agent 日志本地暂存失败：run=%s kind=%s", run_id, log_kind)

                body = AgentEventPayload(
                    run_id=run_id,
                    subtask_id=str(payload.get("subtask_id") or ""),
                    agent_id=agent_id,
                    message=message,
                    log_id=log_id,
                ).model_dump(mode="json", exclude_none=True)
                event_tasks.append(
                    asyncio.create_task(send(message_type, task_id, body))
                )

            if working_dir_note is not None:
                result_note = {"working_directory_fallback": working_dir_note}
            else:
                result_note = {}
            result = await adapter.run(request, on_event)
            if event_tasks:
                await asyncio.gather(*event_tasks, return_exceptions=True)
            # 主进程退出不等于 Agent 子进程树退出。无论成功/失败/超时，都回报
            # 本机可核验的停止状态；云端不能只凭 exit code 或 run 协程结束推断停止。
            result.meta["stopped"] = await adapter.stopped(run_id)
            if result_note:
                result.meta.update(result_note)
            await self._send_result(
                send,
                task_id,
                run_id,
                result,
                agent_id=agent_id,
                subtask_id=subtask_id,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - Host 不能因为一个 run 崩掉
            logger.exception("Host 运行 Agent 异常：run=%s", run_id)
            await self._send_failed(
                send,
                task_id,
                run_id,
                f"Host 运行异常：{exc}",
                exit_code=None,
                meta={},
                agent_id=agent_id,
                subtask_id=subtask_id,
            )
        finally:
            # 如果进程树仍存在，必须保留 adapter 路由，后续取消请求才能找到原进程组。
            # run 协程结束不代表可安全清理这条记录。
            try:
                stopped = await adapter.stopped(run_id)
            except Exception:  # noqa: BLE001 - 状态查询失败时 fail closed
                logger.exception("查询 Agent 停止状态失败，保留运行路由：run=%s", run_id)
                stopped = False
            if stopped:
                self._adapters.pop(run_id, None)
            else:
                logger.error("Agent 进程树尚未确认停止，保留取消路由：run=%s", run_id)

    async def cancel(self, run_id: str) -> bool:
        """取消本机正在跑的一次 Agent，返回「进程是否确认已停」。

        Returns:
            True = 已确认停止（或本来就没在跑）；False = 没找到适配器／杀不掉。
        """
        adapter = self._adapters.get(run_id)
        if adapter is None:
            logger.warning(
                "取消请求没有可核验的本地运行路由：%s；不能证明孤儿进程已停止",
                run_id,
            )
            # 执行器重启后内存路由可能丢失，未知不能等同于已停止。
            # fail closed：返回 False，阻止云端安全重试。
            return False
        await adapter.cancel(run_id)
        stopped = await adapter.stopped(run_id)
        if stopped:
            self._adapters.pop(run_id, None)
        logger.info("本机取消结果：run=%s stopped=%s", run_id, stopped)
        return stopped

    def active_run_ids(self) -> list[str]:
        """本机此刻还在跑的 run_id（注册时上报，供云端清理孤儿进程）。"""
        return list(self._adapters)

    async def _send_result(
        self,
        send: SendEvent,
        task_id: str | None,
        run_id: str,
        result: AgentResult,
        *,
        agent_id: str = "",
        subtask_id: str | None = None,
    ) -> None:
        """把 AgentResult 翻译成 agent.completed / agent.failed，并先落本地 outbox。"""
        if result.status == AgentRunStatus.COMPLETED:
            payload = AgentCompletedPayload(
                run_id=run_id,
                output=result.output,
                exit_code=result.exit_code,
                artifacts=result.artifacts,
                meta=result.meta,
            ).model_dump(mode="json")
            await self._deliver_terminal(
                send,
                task_id=task_id,
                run_id=run_id,
                agent_id=agent_id,
                subtask_id=subtask_id,
                status="completed",
                payload=payload,
                error=None,
            )
            return

        meta = dict(result.meta)
        # 协议只有 completed/failed 两种终态消息，timeout/cancelled 放进 meta.status
        meta["status"] = result.status.value
        error = result.error or "Agent 运行失败"
        payload = AgentFailedPayload(
            run_id=run_id,
            error=error,
            exit_code=result.exit_code,
            output=result.output,
            meta=meta,
        ).model_dump(mode="json")
        await self._deliver_terminal(
            send,
            task_id=task_id,
            run_id=run_id,
            agent_id=agent_id,
            subtask_id=subtask_id,
            status="failed",
            payload=payload,
            error=error,
        )

    async def _send_failed(
        self,
        send: SendEvent,
        task_id: str | None,
        run_id: str,
        error: str,
        exit_code: int | None,
        meta: dict[str, Any],
        output: str = "",
        *,
        agent_id: str = "",
        subtask_id: str | None = None,
    ) -> None:
        """发送 agent.failed（先写本地 outbox，再尝试发送）。"""
        payload = AgentFailedPayload(
            run_id=run_id,
            error=error,
            exit_code=exit_code,
            output=output,
            meta=meta,
        ).model_dump(mode="json")
        await self._deliver_terminal(
            send,
            task_id=task_id,
            run_id=run_id,
            agent_id=agent_id,
            subtask_id=subtask_id,
            status="failed",
            payload=payload,
            error=error,
        )

    async def _deliver_terminal(
        self,
        send: SendEvent,
        *,
        task_id: str | None,
        run_id: str,
        agent_id: str,
        subtask_id: str | None,
        status: str,
        payload: dict[str, Any],
        error: str | None,
    ) -> None:
        """终态结果「先持久化、再发送」（Transactional Outbox 的本地执行端）。

        规则：
            1. SQLite 写入成功才允许发送；写入失败明确记错误并放弃本次发送，
               绝不能假装消息已经可靠保存。
            2. 稳定 result_id 由 outbox 生成并写进 payload；同一 run 重复入队复用原 ID。
            3. WebSocket 发送成功只标记 sent_at；ACK 丢失/断线时保留记录等待补传。
            4. 发送失败不抛出：结果已在本地，重连后由补传路径重发。
        日志只记录 ID/状态/次数，不打印 output 等可能含敏感内容的执行结果。
        """
        try:
            record = self._result_outbox.enqueue(
                run_id=run_id,
                task_id=task_id or "",
                agent_id=agent_id or "",
                subtask_id=subtask_id,
                status=status,
                payload=payload,
                error=error,
            )
        except Exception as exc:  # noqa: BLE001 - 落库失败必须显式暴露
            logger.error(
                "终态结果本地持久化失败，放弃发送：run=%s task=%s agent=%s status=%s error=%s",
                run_id,
                task_id,
                agent_id,
                status,
                exc,
            )
            return

        result_id = record["result_id"]
        if record.get("dead_letter_at") is not None:
            logger.error(
                "终态结果已在死信区，拒绝自动重新发送：result=%s run=%s reason=%s",
                result_id,
                record.get("run_id", ""),
                record.get("dead_letter_reason", ""),
            )
            return
        if record.get("deduplicated"):
            logger.warning(
                "终态结果重复入队，复用原 result_id：result=%s run=%s task=%s status=%s attempts=%s",
                result_id,
                record["run_id"],
                record["task_id"],
                record["status"],
                record["retry_count"],
            )
        else:
            logger.info(
                "终态结果已持久化：result=%s run=%s task=%s status=%s",
                result_id,
                record["run_id"],
                record["task_id"],
                record["status"],
            )

        attempts = self._result_outbox.record_attempt(result_id)
        try:
            await send(
                MessageType(record["message_type"]),
                task_id,
                record["payload"],
            )
        except Exception as exc:  # noqa: BLE001 - 发送失败保留本地，等重连/超时补传
            logger.warning(
                "终态结果发送失败，保留本地等待补传：result=%s run=%s task=%s status=%s attempts=%s error=%s",
                result_id,
                record["run_id"],
                record["task_id"],
                record["status"],
                attempts,
                exc,
            )
            return

        self._result_outbox.mark_sent(result_id)
        logger.info(
            "终态结果发送成功，等待云端 ACK：result=%s run=%s task=%s status=%s attempts=%s",
            result_id,
            record["run_id"],
            record["task_id"],
            record["status"],
            attempts,
        )


def _build_request(payload: dict[str, Any]) -> AgentRequest:
    """把 agent.run payload 转成适配器契约里的 AgentRequest。"""
    raw_context = payload.get("context")
    context = (
        {str(key): value for key, value in raw_context.items()}
        if isinstance(raw_context, dict)
        else {}
    )
    raw_working_dir = payload.get("working_directory")
    try:
        timeout_seconds = float(payload.get("timeout_seconds") or 0)
    except (TypeError, ValueError):
        timeout_seconds = 0
    return AgentRequest(
        run_id=str(payload.get("run_id") or ""),
        agent_id=str(payload.get("agent_id") or ""),
        task_id=str(payload.get("task_id") or ""),
        subtask_id=str(payload.get("subtask_id") or ""),
        prompt=str(payload.get("prompt") or ""),
        capability=str(payload.get("capability") or ""),
        working_directory=str(raw_working_dir) if raw_working_dir else None,
        timeout_seconds=timeout_seconds or get_settings().agent_timeout_seconds,
        context=context,
    )
