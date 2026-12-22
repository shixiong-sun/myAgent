"""本地执行器客户端：主动连云端、收任务、干活、回结果。

为什么要「主动连出去」：
    Mac 在家用网络后面，云端无法反向连入。长连接由本地发起，云端只负责分发。

可靠性设计：
    - 断线指数退避重连（2s → 4s → 8s … 最多 60s）；
    - 每步执行都在线程池里跑（子进程是阻塞的，不能卡住事件循环）；
    - 记一份「已执行过的幂等键 → 结果」缓存：云端超时重发时直接回旧结果，不会重复动手；
    - 心跳常驻，云端据此判断设备还活着。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import platform
import socket
from typing import Any

from pydantic import ValidationError

from agent.config.settings import get_settings
from agent.core.logging import get_logger
from agent.core.utils import new_id, utcnow
from agent.executor.capabilities import CAPABILITIES, capability_infos, execute
from agent.executor.host_runner import AgentHostRunner, local_agent_ids
from agent.executor.idempotency import IdempotencyStore
from agent.schemas.enums import MessageType
from agent.schemas.messages import (
    AgentCancelledPayload,
    AgentCancelPayload,
    AgentLogAckPayload,
    AgentResultAckPayload,
    AgentResultRejectedPayload,
)

logger = get_logger(__name__)

# websockets 15+ 把客户端搬到 websockets.asyncio.client，老版本在顶层。
try:  # pragma: no cover - 取决于安装版本
    from websockets.asyncio.client import connect as ws_connect
except ImportError:  # pragma: no cover
    from websockets import connect as ws_connect

# websockets 15+ 默认按系统/环境代理设置走（macOS 上是 Clash 的 SOCKS），
# 于是「连本机或连公网云端」的 WS 被劫走，报 `connecting through a SOCKS proxy
# requires python-socks`，而且只在日志里闪一行 warning —— 与 httpx 的
# trust_env=False 是同一个坑。老版本没有这个参数，所以按签名探测。
_WS_PROXY_KW: dict[str, Any] = {}
if "proxy" in inspect.signature(ws_connect).parameters:  # pragma: no cover
    _WS_PROXY_KW["proxy"] = None

HEARTBEAT_SECONDS = 20
MAX_BACKOFF_SECONDS = 60


def _resolve_exception(future: asyncio.Future[dict[str, Any]], exc: Exception) -> None:
    """把异常塞给等待方，并顺手取一次，避免「exception was never retrieved」噪音。"""
    if future.done():
        return
    future.set_exception(exc)
    future.exception()


class ExecutorClient:
    """一台 Mac 的执行器。"""

    def __init__(
        self,
        url: str | None = None,
        token: str | None = None,
        device_id: str | None = None,
        name: str | None = None,
    ) -> None:
        """参数都留空时，全部从 .env 推导（推荐用 `xiaoxiao-executor` 启动）。"""
        settings = get_settings()
        self.url = url or settings.executor_ws_url
        self.token = token if token is not None else settings.device_token.get_secret_value()
        self.device_id = device_id or f"mac_{socket.gethostname().split('.')[0]}"
        self.name = name or "mac"
        # 幂等缓存：key = idempotency_key，value = 结果 payload
        # 内存缓存只是快路径；真正的兜底是落盘的 IdempotencyStore（重启后仍然认账）
        self._done: dict[str, dict[str, Any]] = {}
        # 正在执行中的步骤：key = idempotency_key，value = 该步结果的 Future。
        # 光有缓存挡不住并发 —— 两条同样的 task.execute 同时到达时都会「查不到 → 各自执行」，
        # 有了这张表，第二条会等第一条的结果，绝不动手第二遍。
        self._inflight: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._store = IdempotencyStore(settings.idempotency_db_path)
        # B2：Agent Host 协议（agent.run / agent.cancel）由它拉起本地 Agent
        self._host_runner = AgentHostRunner()
        self._log_flush_task: asyncio.Task[None] | None = None
        self._result_flush_task: asyncio.Task[None] | None = None
        self._registered = False
        self._counter = 0

    def _safe_result_outbox_stats(self) -> dict[str, Any]:
        """读取 Outbox 指标失败时不影响注册与心跳；明确上报 unavailable。"""
        try:
            return {"available": True, **self._host_runner.result_outbox_stats()}
        except Exception:  # noqa: BLE001 - 观测故障不能中断连接/心跳
            logger.exception("读取本地终态 Outbox 指标失败")
            return {"available": False}

    # ------------------------------------------------------------ 连接循环
    async def run_forever(self) -> None:
        """断线自动重连的主循环。"""
        backoff = 2
        while True:
            try:
                await self._connect_once()
                backoff = 2  # 正常断开后重置退避
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 连接失败要能一直重试
                logger.warning("连接云端失败（%s），%d 秒后重试", exc, backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, MAX_BACKOFF_SECONDS)

    async def _connect_once(self) -> None:
        """建立一次连接并处理消息，直到断开。"""
        logger.info("正在连接云端：%s（设备 %s）", self.url, self.device_id)
        async with ws_connect(
            self.url, ping_interval=None, max_size=8 * 1024 * 1024, **_WS_PROXY_KW
        ) as websocket:
            # ---- 注册 ----
            await websocket.send(
                json.dumps(
                    {
                        "message_id": new_id("msg"),
                        "type": MessageType.DEVICE_REGISTER.value,
                        "timestamp": utcnow().isoformat(),
                        "device_id": self.device_id,
                        "payload": {
                            "device_id": self.device_id,
                            "name": self.name,
                            "hostname": socket.gethostname(),
                            "platform": f"{platform.system()} {platform.release()}",
                            "token": self.token,
                            "capabilities": capability_infos(),
                            # 本机真正能拉起的 Agent：云端据此过滤，别把 claude_code
                            # 派给一台没配 claude 的机器
                            "agent_ids": local_agent_ids(),
                            # 本机还在跑的 run：云端重启后会据此清掉孤儿进程
                            "active_runs": self._host_runner.active_run_ids(),
                            "result_outbox_stats": self._safe_result_outbox_stats(),
                        },
                    },
                    ensure_ascii=False,
                )
            )

            heartbeat = asyncio.create_task(self._heartbeat_loop(websocket))
            try:
                async for raw in websocket:
                    await self._on_message(websocket, raw)
            finally:
                background_tasks = [heartbeat]
                heartbeat.cancel()
                self._registered = False
                if self._log_flush_task is not None:
                    self._log_flush_task.cancel()
                    background_tasks.append(self._log_flush_task)
                    self._log_flush_task = None
                if self._result_flush_task is not None:
                    self._result_flush_task.cancel()
                    background_tasks.append(self._result_flush_task)
                    self._result_flush_task = None
                await asyncio.gather(*background_tasks, return_exceptions=True)

    async def _heartbeat_loop(self, websocket: Any) -> None:
        """定时发心跳。"""
        while True:
            await asyncio.sleep(HEARTBEAT_SECONDS)
            try:
                await websocket.send(
                    json.dumps(
                        {
                            "message_id": new_id("msg"),
                            "type": MessageType.DEVICE_HEARTBEAT.value,
                            "timestamp": utcnow().isoformat(),
                            "device_id": self.device_id,
                            "payload": {
                                "result_outbox_stats": self._host_runner.result_outbox_stats(),
                            },
                        }
                    )
                )
                if (
                    self._registered
                    and bool(self._host_runner.pending_logs(limit=1))
                    and (
                        self._log_flush_task is None
                        or self._log_flush_task.done()
                    )
                ):
                    # ACK 丢失或云端暂时无法落库时，定期重发超时日志。
                    self._log_flush_task = asyncio.create_task(
                        self._flush_pending_agent_logs(websocket)
                    )
                if (
                    self._registered
                    and self._host_runner.pending_result_count() > 0
                    and bool(self._host_runner.pending_results(limit=1))
                    and (
                        self._result_flush_task is None
                        or self._result_flush_task.done()
                    )
                ):
                    # 终态结果 ACK 丢失或上次连接发送未确认：超过重试间隔后补传同一 result_id。
                    self._result_flush_task = asyncio.create_task(
                        self._flush_pending_results(websocket)
                    )
            except Exception:  # noqa: BLE001 - 心跳失败由外层重连处理
                return

    # ------------------------------------------------------------ 消息处理
    async def _on_message(self, websocket: Any, raw: str | bytes) -> None:
        """解析并分发云端下行消息。"""
        try:
            envelope = json.loads(raw)
        except json.JSONDecodeError:
            logger.warning("收到无法解析的消息：%s", str(raw)[:200])
            return

        message_type = envelope.get("type")
        payload = envelope.get("payload") or {}

        if message_type == MessageType.DEVICE_REGISTERED.value:
            self._registered = True
            logger.info("注册成功：%s，共 %d 项能力", payload.get("device_id"), len(CAPABILITIES))
            # 新连接建立后，未收到云端 ACK 的日志全部重新进入待发送状态。
            if self._log_flush_task is not None:
                self._log_flush_task.cancel()
            self._host_runner.reset_pending_log_sends()
            self._log_flush_task = asyncio.create_task(
                self._flush_pending_agent_logs(websocket)
            )
            # 终态结果 outbox：同样在新连接上重置发送标记并自动补传。
            if self._result_flush_task is not None:
                self._result_flush_task.cancel()
            self._host_runner.reset_pending_result_sends()
            pending_results = self._host_runner.pending_result_count()
            if pending_results:
                logger.info("重连补传待确认终态结果：%d 条", pending_results)
            self._result_flush_task = asyncio.create_task(
                self._flush_pending_results(websocket)
            )
            return

        if message_type == MessageType.AGENT_LOG_ACK.value:
            try:
                ack_payload = AgentLogAckPayload.model_validate(payload)
            except ValidationError as exc:
                logger.warning("忽略不符合协议的 agent.log_ack：%s", exc)
                return
            self._host_runner.acknowledge_log(ack_payload.log_id)
            return

        if message_type == MessageType.AGENT_RESULT_ACK.value:
            try:
                result_ack = AgentResultAckPayload.model_validate(payload)
            except ValidationError as exc:
                logger.warning("忽略不符合协议的 agent.result_ack：%s", exc)
                return
            result_id = result_ack.result_id
            try:
                record = self._host_runner.get_result(result_id)
                deleted = self._host_runner.acknowledge_result(result_id)
            except Exception as exc:  # noqa: BLE001 - ACK 处理失败必须保留原始记录
                logger.error(
                    "终态结果 ACK 处理失败，保留本地记录：result=%s error=%s",
                    result_id,
                    exc,
                )
                return
            if deleted:
                logger.info(
                    "终态结果收到 ACK 并删除本地记录：result=%s run=%s task=%s status=%s attempts=%s",
                    result_id,
                    (record or {}).get("run_id", ""),
                    (record or {}).get("task_id", ""),
                    (record or {}).get("status", ""),
                    (record or {}).get("retry_count", 0),
                )
            else:
                logger.warning(
                    "收到未知或重复的终态结果 ACK，未删除任何记录：result=%s", result_id
                )
            return

        if message_type == MessageType.AGENT_RESULT_REJECTED.value:
            try:
                rejected = AgentResultRejectedPayload.model_validate(payload)
            except ValidationError as exc:
                logger.warning("忽略不符合协议的 agent.result_rejected：%s", exc)
                return
            try:
                record = self._host_runner.get_result(rejected.result_id)
            except Exception:  # noqa: BLE001 - 日志关联失败不能阻止死信写入
                logger.exception(
                    "读取被拒终态结果用于日志关联失败：result=%s",
                    rejected.result_id,
                )
                record = None
            try:
                moved = self._host_runner.reject_result(
                    rejected.result_id, rejected.reason
                )
            except Exception as exc:  # noqa: BLE001 - 死信写入失败必须保留原待发送记录
                logger.exception(
                    "终态结果转入死信失败，保留原记录继续重试：result=%s error=%s",
                    rejected.result_id,
                    exc,
                )
                return
            if moved:
                logger.error(
                    "终态结果被云端永久拒绝，已转入本地死信（不再自动重发）："
                    "result=%s run=%s task=%s reason=%s",
                    rejected.result_id,
                    (record or {}).get("run_id", ""),
                    (record or {}).get("task_id", ""),
                    rejected.reason,
                )
            return

        if message_type == MessageType.CAPABILITY_EXECUTE.value:
            # 本机能力调用（agents 模式）：载荷形状与 task.execute 相同，
            # 复用同一条执行路径（沙箱 / 参数校验 / 幂等都在里面）
            asyncio.create_task(self._execute_step(websocket, envelope))
            return
        if message_type == MessageType.TASK_EXECUTE.value:
            # 单步执行放到独立任务里，避免阻塞消息循环（否则心跳和后续指令都收不到）
            asyncio.create_task(self._execute_step(websocket, envelope))
            return

        if message_type == MessageType.TASK_CANCEL.value:
            logger.warning("收到取消指令：%s（V1 只能保证不再开始新步骤）", envelope.get("task_id"))
            return

        # ---- B2 Agent Host 协议：旧 capability.run 链路完全保留 ----
        if message_type == MessageType.AGENT_RUN.value:
            asyncio.create_task(self._run_agent(websocket, envelope))
            return

        if message_type == MessageType.AGENT_CANCEL.value:
            try:
                cancel_payload = AgentCancelPayload.model_validate(payload)
            except ValidationError as exc:
                logger.warning("忽略不符合协议的 agent.cancel：%s", exc)
                return
            # 不在消息循环里同步杀进程：cancel 可能要等 SIGTERM 宽限期（5 秒），
            # 阻塞这里会让心跳和后续指令都收不到。回执由 _cancel_agent 发。
            asyncio.create_task(
                self._cancel_agent(
                    websocket, cancel_payload.run_id, envelope.get("task_id")
                )
            )
            return

        logger.debug("未处理的下行消息：%s", message_type)

    async def _flush_pending_agent_logs(self, websocket: Any) -> None:
        """重连后补传本地未确认日志；服务端提交成功后才会发 ACK 并删除 spool 行。"""
        while True:
            batch = self._host_runner.pending_logs(limit=100)
            if not batch:
                return
            for item in batch:
                message_type = (
                    MessageType.AGENT_PROGRESS
                    if item["kind"] == "agent_progress"
                    else MessageType.AGENT_LOG
                )
                try:
                    await self._send(
                        websocket,
                        message_type,
                        str(item["task_id"]),
                        {
                            "run_id": item["run_id"],
                            "subtask_id": item.get("subtask_id") or "",
                            "agent_id": item.get("agent_id") or "",
                            "message": item["message"],
                            "log_id": item["log_id"],
                        },
                    )
                    self._host_runner.mark_log_sent(str(item["log_id"]))
                except Exception as exc:  # noqa: BLE001 - 保留本地记录，等待下一次重连
                    logger.warning(
                        "离线 Agent 日志补传失败：log=%s（%s）",
                        item["log_id"],
                        exc,
                    )
                    return

    async def _flush_pending_results(self, websocket: Any) -> None:
        """重连/超时后补传本地未确认的终态结果；只有云端 ACK 才删除记录。"""
        while True:
            batch = self._host_runner.pending_results(limit=100)
            if not batch:
                return
            for item in batch:
                result_id = str(item["result_id"])
                try:
                    message_type = MessageType(str(item["message_type"]))
                except ValueError:
                    logger.error(
                        "本地终态结果消息类型非法，跳过补传：result=%s type=%s",
                        result_id,
                        item.get("message_type"),
                    )
                    continue
                attempts = self._host_runner.mark_result_attempt(result_id)
                logger.info(
                    "终态结果重连补传：result=%s run=%s task=%s status=%s attempts=%s",
                    result_id,
                    item["run_id"],
                    item["task_id"],
                    item["status"],
                    attempts,
                )
                try:
                    await self._send(
                        websocket,
                        message_type,
                        item["task_id"] or None,
                        item["payload"],
                    )
                except Exception as exc:  # noqa: BLE001 - 保留本地记录，等下一次重连
                    logger.warning(
                        "终态结果补传失败，保留本地记录：result=%s run=%s task=%s attempts=%s error=%s",
                        result_id,
                        item["run_id"],
                        item["task_id"],
                        attempts,
                        exc,
                    )
                    return
                self._host_runner.mark_result_sent(result_id)
                logger.info(
                    "终态结果补传已发送，等待云端 ACK：result=%s run=%s task=%s attempts=%s",
                    result_id,
                    item["run_id"],
                    item["task_id"],
                    attempts,
                )

    async def _cancel_agent(self, websocket: Any, run_id: str, task_id: str | None) -> None:
        """取消本机一次 Agent 运行，并把「进程是否真的停了」回报给云端。

        为什么必须有这条回执：
            云端超时后如果直接重试，而旧 claude 进程还在跑，两个 Agent 会同目录改文件。
            云端只有拿到 stopped 才能决定「可以重试」还是「必须停下人工介入」。
        """
        try:
            stopped = await self._host_runner.cancel(run_id)
        except Exception as exc:  # noqa: BLE001 - 取消失败也要回执，否则云端只能干等
            logger.warning("本机取消失败：run=%s（%s）", run_id, exc)
            stopped = False
        try:
            await self._send(
                websocket,
                MessageType.AGENT_CANCELLED,
                task_id,
                AgentCancelledPayload(run_id=run_id, stopped=bool(stopped)).model_dump(mode="json"),
            )
        except Exception as exc:  # noqa: BLE001 - 连接已断时无可补救
            logger.warning("取消回执发送失败：run=%s（%s）", run_id, exc)

    async def _send(self, websocket: Any, message_type: MessageType, task_id: str | None,
                    payload: dict[str, Any]) -> None:
        """发送一条上行消息。"""
        await websocket.send(
            json.dumps(
                {
                    "message_id": new_id("msg"),
                    "type": message_type.value,
                    "timestamp": utcnow().isoformat(),
                    "device_id": self.device_id,
                    "task_id": task_id,
                    "payload": payload,
                },
                ensure_ascii=False,
            )
        )

    async def _run_agent(self, websocket: Any, envelope: dict[str, Any]) -> None:
        """执行一次云端下发的 agent.run（B2 Host 协议）。"""
        payload = envelope.get("payload") or {}
        envelope_task_id = str(envelope.get("task_id") or "") or None

        async def send(
            message_type: MessageType,
            task_id: str | None,
            body: dict[str, Any],
        ) -> None:
            await self._send(websocket, message_type, task_id or envelope_task_id, body)
            if message_type in (
                MessageType.AGENT_LOG,
                MessageType.AGENT_PROGRESS,
            ):
                log_id = str(body.get("log_id") or "")
                if log_id:
                    self._host_runner.mark_log_sent(log_id)

        await self._host_runner.handle_run(send, payload)

    async def _execute_step(self, websocket: Any, envelope: dict[str, Any]) -> None:
        """执行方案里的一步，并把结果回传。"""
        task_id = envelope.get("task_id") or ""
        payload = envelope.get("payload") or {}
        seq = int(payload.get("seq", 0))
        capability = str(payload.get("capability", ""))
        params = payload.get("parameters") or {}
        idem = str(payload.get("idempotency_key") or f"{task_id}:{seq}")

        # ---- 幂等①：这一步已经执行过，直接回旧结果 ----
        # 先查内存（快），再查落盘（执行器重启后仍然认账）
        cached = self._done.get(idem) or self._store.get(idem)
        if cached is not None:
            logger.info("幂等命中，复用执行结果：%s", idem)
            self._done[idem] = cached
            await self._send(websocket, MessageType.TASK_RESULT, task_id, cached)
            return

        # ---- 幂等②：同一步正在执行中，等它的结果，不再开第二份 ----
        # 云端超时重发、两条 task.execute 同时到达都靠这条挡住。
        inflight = self._inflight.get(idem)
        if inflight is not None:
            logger.info("幂等并发命中，等待已在执行的同一步：%s", idem)
            try:
                # shield：等待方被取消时不要把真正在跑的那一份也取消掉
                awaited = await asyncio.shield(inflight)
            except Exception as exc:  # noqa: BLE001 - 第一份已经上报过错误，这里不重复报
                logger.warning("同一步执行失败，等到的异常：%s（%s）", idem, exc)
                return
            await self._send(websocket, MessageType.TASK_RESULT, task_id, awaited)
            return

        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._inflight[idem] = future
        try:
            await self._send(
                websocket,
                MessageType.TASK_LOG,
                task_id,
                {"seq": seq, "level": "info", "message": f"开始执行 {capability}"},
            )

            try:
                # 子进程/文件 IO 都是阻塞的，丢线程池里跑
                result = await asyncio.to_thread(execute, capability, params)
            except Exception as exc:  # noqa: BLE001 - 执行器绝不能因为一步崩掉
                _resolve_exception(future, exc)
                await self._send(
                    websocket,
                    MessageType.TASK_ERROR,
                    task_id,
                    {"seq": seq, "error": f"执行 {capability} 异常：{exc}"},
                )
                return

            result_payload = result.to_payload(seq)
            self._done[idem] = result_payload
            self._store.put(idem, result_payload)
            if not future.done():
                future.set_result(result_payload)
            await self._send(websocket, MessageType.TASK_RESULT, task_id, result_payload)
            logger.info(
                "第 %d 步 %s 完成：ok=%s exit=%s %dms",
                seq, capability, result.ok, result.exit_code, result.duration_ms,
            )
        except Exception as exc:  # noqa: BLE001 - 上报失败也不能让等待方永远挂着
            _resolve_exception(future, exc)
            logger.warning("第 %d 步上报异常：%s", seq, exc)
        finally:
            self._inflight.pop(idem, None)
