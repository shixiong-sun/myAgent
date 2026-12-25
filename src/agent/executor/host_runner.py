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
import time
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
from agent.core.trace_context import (
    agent_run_span,
    attach_trace_context,
    detach_trace_context,
)
from agent.executor.log_spool import AgentLogSpool
from agent.executor.process_registry import ProcessRegistry
from agent.executor.result_spool import AgentResultSpool
from agent.schemas.enums import AgentRunStatus, AgentStatus, MessageType
from agent.schemas.messages import (
    AgentCompletedPayload,
    AgentEventPayload,
    AgentFailedPayload,
    AgentHeartbeatPayload,
    AgentRunPayload,
    AgentStartedPayload,
)

logger = get_logger(__name__)

# (消息类型, task_id, payload) → 发送一条上行消息
SendEvent = Callable[[MessageType, str | None, dict[str, Any]], Coroutine[Any, Any, None]]

# Agent Run heartbeat is deliberately independent of device.heartbeat.
AGENT_RUN_HEARTBEAT_INTERVAL_SECONDS = 15.0


async def _send_run_heartbeats(
    send: SendEvent,
    task_id: str | None,
    run_id: str,
    progress_state: dict[str, str | None],
) -> None:
    """运行期间定期报告单次 Agent Run 活性；发送失败不终止 Agent。"""
    started = time.monotonic()
    sequence = 0
    while True:
        await asyncio.sleep(AGENT_RUN_HEARTBEAT_INTERVAL_SECONDS)
        sequence += 1
        payload = AgentHeartbeatPayload(
            run_id=run_id,
            sequence=sequence,
            elapsed_seconds=max(0.0, time.monotonic() - started),
            progress_message=progress_state.get("message"),
        ).model_dump(mode="json", exclude_none=True)
        try:
            await send(MessageType.AGENT_HEARTBEAT, task_id, payload)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - 心跳链路故障不能杀掉正在执行的 Agent
            logger.warning("Agent Run 心跳发送失败：run=%s sequence=%s", run_id, sequence, exc_info=True)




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
        # WebSocket 收到 AGENT_RUN 后、handle_run 真正执行前的窗口。
        self._starting: set[str] = set()
        self._cancel_requested: set[str] = set()
        self._confirmed_stopped: set[str] = set()
        settings = get_settings()
        spool_path = spool_path or getattr(settings, "idempotency_db_path", None)
        if spool_path is None:
            spool_path = (
                Path(tempfile.gettempdir())
                / f"myagent-agent-log-spool-{os.getpid()}.sqlite3"
            )
        self._log_spool = AgentLogSpool(Path(spool_path))
        self._result_spool = AgentResultSpool(Path(spool_path))
        self._run_finished: dict[str, asyncio.Event] = {}
        self._result_ack_events: dict[str, asyncio.Event] = {}
        self._result_persist_failed: set[str] = set()
        self._process_registry = ProcessRegistry(Path(spool_path))

    def reserve(self, run_id: str) -> None:
        """在消息循环里同步登记即将启动的 run，关闭 RUN/CANCEL 调度竞态。"""
        if run_id:
            self._starting.add(run_id)
            self._run_finished.setdefault(run_id, asyncio.Event())

    def _mark_stopped(
        self, run_id: str, adapter: AgentAdapter | None = None
    ) -> None:
        """记录停止证据并释放适配器专属 run 跟踪。"""
        if not run_id:
            return
        self._confirmed_stopped.add(run_id)
        # 停止证明必须跨越执行器重启保留；云端可能在收到 stopped ACK 后、
        # 写入任务终态前重启并重新请求同一 run 的取消。
        self._process_registry.mark_stopped(run_id)
        if len(self._confirmed_stopped) > 10_000:
            self._confirmed_stopped.pop()
        current = self._adapters.get(run_id)
        if adapter is None or current is adapter:
            self._adapters.pop(run_id, None)
        target = adapter or current
        release_run = getattr(target, "release_run", None)
        if callable(release_run):
            release_run(run_id)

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

    def pending_results(
        self, limit: int = 100, retry_after_seconds: float = 30.0
    ) -> list[dict[str, Any]]:
        """读取尚未发送或等待 ACK 超时的最终结果。"""
        return self._result_spool.pending(limit, retry_after_seconds=retry_after_seconds)

    def mark_result_sent(self, run_id: str) -> bool:
        """记录结果已通过当前连接发送，等待云端持久化 ACK。"""
        return self._result_spool.mark_sent(run_id)

    def reset_pending_result_sends(self) -> None:
        """新连接注册后重置发送标记，允许补传所有未 ACK 结果。"""
        self._result_spool.reset_inflight()

    def acknowledge_result(self, run_id: str) -> bool:
        """收到云端持久化 ACK 后删除结果并唤醒等待中的取消流程。"""
        acknowledged = self._result_spool.acknowledge(run_id)
        event = self._result_ack_events.pop(run_id, None)
        if event is not None:
            event.set()
        finished = self._run_finished.pop(run_id, None)
        if finished is not None:
            finished.set()
        return acknowledged

    def pending_result_count(self) -> int:
        """返回本机尚未收到云端 ACK 的最终结果数量。"""
        return self._result_spool.count()

    async def _wait_result_delivery(self, run_id: str) -> bool:
        """停止已确认后，限时等待结果生成并由云端持久化，超时保留重试状态。"""
        try:
            timeout = max(
                1.0, float(getattr(get_settings(), "cancel_ack_timeout_seconds", 30))
            )
        except (TypeError, ValueError):
            timeout = 30.0
        deadline = asyncio.get_running_loop().time() + timeout
        finished = self._run_finished.get(run_id)
        if finished is not None:
            try:
                await asyncio.wait_for(finished.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                logger.warning("等待 Agent 最终结果生成超时，暂不确认停止：run=%s", run_id)
                return False
        if run_id in self._result_persist_failed:
            logger.error("Agent 结果无法持久化，拒绝发送最终停止确认：run=%s", run_id)
            return False
        if not self._result_spool.contains(run_id):
            return True
        acknowledged = self._result_ack_events.setdefault(run_id, asyncio.Event())
        if self._result_spool.contains(run_id):
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return False
            try:
                await asyncio.wait_for(acknowledged.wait(), timeout=remaining)
            except asyncio.TimeoutError:
                logger.warning("等待云端最终结果持久化 ACK 超时：run=%s", run_id)
                return False
        if run_id in self._result_persist_failed:
            return False
        return not self._result_spool.contains(run_id)

    async def handle_run(
        self,
        send: SendEvent,
        payload: dict[str, Any],
        config_path: Path | None = None,
    ) -> None:
        """运行处理器结束前，确保最终结果已进入本地持久化队列。"""
        run_id = str(payload.get("run_id") or "")
        finished = self._run_finished.setdefault(run_id, asyncio.Event()) if run_id else None
        try:
            await self._handle_run_impl(send, payload, config_path)
        finally:
            if finished is not None:
                finished.set()
                if not self._result_spool.contains(run_id):
                    self._run_finished.pop(run_id, None)

    async def _handle_run_impl(
        self,
        send: SendEvent,
        payload: dict[str, Any],
        config_path: Path | None = None,
    ) -> None:
        """执行一次 agent.run 并回传 started / log / progress / completed / failed。"""
        raw_run_id = str(payload.get("run_id") or "")
        raw_task_id = str(payload.get("task_id") or "") or None
        if raw_run_id:
            self._starting.add(raw_run_id)

        async def _release_unstarted() -> bool:
            """清理尚未启动的 run；若取消先到，明确回报本机没有创建进程。"""
            self._starting.discard(raw_run_id)
            if raw_run_id in self._cancel_requested:
                self._cancel_requested.discard(raw_run_id)
                self._mark_stopped(raw_run_id)
                await send(
                    MessageType.AGENT_CANCELLED,
                    raw_task_id,
                    {"run_id": raw_run_id, "stopped": True},
                )
                return True
            return False

        if raw_run_id and raw_run_id in self._cancel_requested:
            await _release_unstarted()
            return

        try:
            request_payload = AgentRunPayload.model_validate(payload)
        except ValidationError as exc:
            invalid_run_id = payload.get("run_id") if isinstance(payload, dict) else None
            logger.warning("拒绝不符合协议的 agent.run payload：%s", exc)
            if isinstance(invalid_run_id, str) and invalid_run_id:
                if await _release_unstarted():
                    return
                await self._send_failed(
                    send,
                    raw_task_id,
                    invalid_run_id,
                    "agent.run payload 不符合协议，请检查云端与执行器版本",
                    exit_code=None,
                    meta={"protocol_error": True},
                )
            return

        payload = request_payload.model_dump(mode="python", exclude_none=True)
        run_id = request_payload.run_id
        agent_id = request_payload.agent_id
        task_id = request_payload.task_id or None

        record = load_local_agent(agent_id, config_path)
        if record is None or record.adapter_type not in {"cli", "host"}:
            if await _release_unstarted():
                return
            await self._send_failed(
                send,
                task_id,
                run_id,
                f"本机未配置 CLI Agent：{agent_id}（检查 config/agents.local.yaml）",
                exit_code=None,
                meta={"stopped": True},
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
                if await _release_unstarted():
                    return
                await self._send_failed(
                    send,
                    task_id,
                    run_id,
                    f"本机 Agent {agent_id} 缺少 config.command，无法拉起",
                    exit_code=None,
                    meta={"stopped": True},
                )
                return
            record.adapter_type = "cli"

        try:
            adapter = build_adapter(record)
        except Exception as exc:  # noqa: BLE001 - 适配器未启动时可安全报告已停止
            logger.exception("构建本机 Agent 适配器失败：run=%s", run_id)
            await self._send_failed(
                send,
                task_id,
                run_id,
                f"本机 Agent 适配器初始化失败：{type(exc).__name__}",
                exit_code=None,
                meta={"stopped": True},
            )
            return
        if run_id in self._cancel_requested:
            await _release_unstarted()
            return
        self._adapters[run_id] = adapter
        reserve = getattr(adapter, "reserve", None)
        if callable(reserve):
            reserve(run_id)
        self._starting.discard(run_id)
        trace_token = attach_trace_context(payload.get("trace_context"))
        heartbeat_task: asyncio.Task[None] | None = None
        try:
            await send(
                MessageType.AGENT_STARTED,
                task_id,
                AgentStartedPayload(run_id=run_id).model_dump(mode="json"),
            )
            request = _build_request(payload)
            # 心跳只描述本次 run，不复用设备级 DEVICE_HEARTBEAT。
            progress_state: dict[str, str | None] = {"message": None}
            heartbeat_task = asyncio.create_task(
                _send_run_heartbeats(send, task_id, run_id, progress_state)
            )
            # on_event 是同步回调；先挂成 task，结算前统一等它们发完，保证事件顺序
            event_tasks: list[asyncio.Task[None]] = []

            def on_event(kind: str, message: str) -> None:
                if kind == "progress":
                    progress_state["message"] = message[:500]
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
            with agent_run_span(
                "myagent.agent.execute",
                {
                    "myagent.task_id": task_id or "",
                    "myagent.subtask_id": str(payload.get("subtask_id") or ""),
                    "myagent.run_id": run_id,
                    "myagent.agent_id": agent_id,
                },
            ):
                result = await adapter.run(request, on_event)
            if event_tasks:
                await asyncio.gather(*event_tasks, return_exceptions=True)
            # 主进程退出不等于 Agent 子进程树退出。无论成功/失败/超时，都回报
            # 本机可核验的停止状态；云端不能只凭 exit code 或 run 协程结束推断停止。
            result.meta["stopped"] = await adapter.stopped(run_id)
            if result_note:
                result.meta.update(result_note)
            await self._send_result(send, task_id, run_id, result)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - Host 不能因为一个 run 崩掉
            logger.exception("Host 运行 Agent 异常：run=%s", run_id)
            try:
                stopped = await adapter.stopped(run_id)
            except Exception:  # noqa: BLE001 - 无法核验时按未停止处理
                logger.exception("Host 异常后无法核验 Agent 停止状态：run=%s", run_id)
                stopped = False
            await self._send_failed(
                send,
                task_id,
                run_id,
                f"Host 运行异常：{exc}",
                exit_code=None,
                meta={"stopped": stopped},
            )
        finally:
            if heartbeat_task is not None:
                heartbeat_task.cancel()
                await asyncio.gather(heartbeat_task, return_exceptions=True)
            # 如果进程树仍存在，必须保留 adapter 路由，后续取消请求才能找到原进程组。
            # run 协程结束不代表可安全清理这条记录。
            try:
                stopped = await adapter.stopped(run_id)
            except Exception:  # noqa: BLE001 - 状态查询失败时 fail closed
                logger.exception("查询 Agent 停止状态失败，保留运行路由：run=%s", run_id)
                stopped = False
            if stopped:
                self._mark_stopped(run_id, adapter)
                self._cancel_requested.discard(run_id)
            else:
                logger.error("Agent 进程树尚未确认停止，保留取消路由：run=%s", run_id)
            release_reservation = getattr(adapter, "release_reservation", None)
            if callable(release_reservation):
                release_reservation(run_id)
            detach_trace_context(trace_token)

    async def cancel(self, run_id: str) -> bool:
        """取消本机运行；无路由时留下 tombstone，绝不把未知状态当作已停止。"""
        if run_id in self._confirmed_stopped:
            return await self._wait_result_delivery(run_id)
        adapter = self._adapters.get(run_id)
        if adapter is None:
            self._cancel_requested.add(run_id)
            if len(self._cancel_requested) > 10_000:
                self._cancel_requested.pop()
            # 执行器重启后没有内存 Adapter，尝试从本地持久化进程登记恢复停止。
            # 没有记录或身份无法核验时仍然返回 False，绝不把未知状态当成已停止。
            stopped = await self._process_registry.cancel(run_id)
            if stopped:
                self._cancel_requested.discard(run_id)
                self._mark_stopped(run_id)
                return await self._wait_result_delivery(run_id)
            # 执行器重启后，进程登记可能已因正常退出而清理；若本地仍有
            # 未 ACK 的最终结果且其中记录 stopped=true，它本身就是本次 run
            # 已停止的持久化证据。仍须等云端提交结果后才确认取消。
            pending_result = self._result_spool.get(run_id)
            pending_meta = (
                pending_result["payload"].get("meta")
                if pending_result is not None
                else None
            )
            if isinstance(pending_meta, dict) and pending_meta.get("stopped") is True:
                self._confirmed_stopped.add(run_id)
                return await self._wait_result_delivery(run_id)
            logger.info("取消命中本机启动窗口或未知路由，保留 tombstone：run=%s", run_id)
            return False
        self._cancel_requested.add(run_id)
        if len(self._cancel_requested) > 10_000:
            self._cancel_requested.pop()
        try:
            await adapter.cancel(run_id)
        except Exception:
            logger.exception("本机适配器取消请求失败：run=%s", run_id)
        try:
            stopped = await adapter.stopped(run_id)
        except Exception:
            logger.exception("本机适配器停止状态检查失败：run=%s", run_id)
            stopped = False
        if stopped:
            self._mark_stopped(run_id, adapter)
            self._cancel_requested.discard(run_id)
            delivery_confirmed = await self._wait_result_delivery(run_id)
            stopped = stopped and delivery_confirmed
        logger.info("本机取消结果：run=%s stopped=%s", run_id, stopped)
        return stopped

    def active_run_ids(self) -> set[str]:
        """本机此刻还在跑的 run_id（注册时上报，供云端清理孤儿进程）。"""
        return set(self._adapters) | self._starting | set(self._process_registry.active_run_ids())

    async def _send_result(
        self,
        send: SendEvent,
        task_id: str | None,
        run_id: str,
        result: AgentResult,
    ) -> None:
        """把 AgentResult 翻译成 agent.completed / agent.failed。"""
        if result.status == AgentRunStatus.COMPLETED:
            await self._send_durable_result(
                send,
                task_id,
                run_id,
                MessageType.AGENT_COMPLETED,
                AgentCompletedPayload(
                    run_id=run_id,
                    output=result.output,
                    exit_code=result.exit_code,
                    artifacts=result.artifacts,
                    meta=result.meta,
                ).model_dump(mode="json"),
            )
            return

        meta = dict(result.meta)
        # 协议只有 completed/failed 两种终态消息，timeout/cancelled 放进 meta.status
        meta["status"] = result.status.value
        await self._send_failed(
            send,
            task_id,
            run_id,
            result.error or "Agent 运行失败",
            exit_code=result.exit_code,
            meta=meta,
            output=result.output,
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
    ) -> None:
        """发送 agent.failed（output 作为额外字段带回，便于排障）。"""
        await self._send_durable_result(
            send,
            task_id,
            run_id,
            MessageType.AGENT_FAILED,
            AgentFailedPayload(
                run_id=run_id,
                error=error,
                exit_code=exit_code,
                output=output,
                meta=meta,
            ).model_dump(mode="json"),
        )

    async def _send_durable_result(
        self,
        send: SendEvent,
        task_id: str | None,
        run_id: str,
        message_type: MessageType,
        payload: dict[str, Any],
    ) -> None:
        """先提交本地 SQLite，再发送；云端 ACK 前绝不删除。"""
        if not task_id:
            # 协议错误回执没有可关联的业务任务，不属于可持久化的 Agent 终态。
            logger.warning("Agent 协议错误回执缺少 task_id，不进入结果队列：run=%s", run_id)
            await send(message_type, task_id, payload)
            return
        try:
            self._result_spool.append(
                task_id=task_id,
                run_id=run_id,
                message_type=message_type.value,
                payload=payload,
            )
        except Exception:
            self._result_persist_failed.add(run_id)
            raise
        try:
            await send(message_type, task_id, payload)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 结果已落盘，等待重连补传
            logger.warning(
                "Agent 最终结果已暂存但实时发送失败：run=%s（错误类型：%s）",
                run_id,
                type(exc).__name__,
            )
        else:
            self._result_spool.mark_sent(run_id)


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
