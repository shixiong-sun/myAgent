"""远端 Agent Host 适配器（云端侧）。

链路：
    HostAdapter.run() → 设备注册表选出在线执行器 → 下发 agent.run
    → 等待 agent.completed / agent.failed；agent.log / agent.progress 转给 on_event。

为什么把 Future 管理单独放 AgentRunBroker：
    设备注册表只管「连接与 task.* 结果」，AgentRun 的等待/超时/来源校验是另一套语义；
    混在一起会让两个协议互相污染。Broker 全进程一个实例，WebSocket 网关直接往里结算。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from agent.agents.base import AgentAdapter, AgentRequest, AgentResult
from agent.agents.registry import HOST_OFFLINE_REASON, AgentRecord
from agent.agents.safety import UnsafeAgentRequest, resolve_working_directory
from agent.config.settings import get_settings
from agent.core.logging import get_logger
from agent.core.trace_context import agent_run_span, inject_trace_context
from agent.db.models import AgentRun
from agent.db.session import get_session_factory
from agent.schemas.enums import AgentRunStatus, AgentStatus, MessageType
from agent.schemas.messages import AgentCancelPayload, AgentRunPayload
from agent.services.registry import (
    DeviceConnection,
    make_envelope,
)
from agent.services.registry import (
    registry as device_registry,
)

logger = get_logger(__name__)
LATE_CANCEL_ACK_GRACE_SECONDS = 300.0


class AgentRunFailedError(RuntimeError):
    """Host 回报 agent.failed：携带原始 payload 供适配器组装 AgentResult。"""

    def __init__(self, error: str, payload: dict[str, Any]) -> None:
        """保存错误文本与原始 payload。"""
        super().__init__(error)
        self.payload = payload


@dataclass
class _PendingRun:
    """一个等待中的远端 Agent 运行。

    device_id 必须记住：run 发给了哪台设备，就只有那台设备的回报才算数，
    否则任何一台已注册设备只要知道 run_id 就能伪造结果或事件。

    超时后**不能立刻删掉这条记录**：还要靠 device_id 把 agent.cancel 发出去，
    并等 Host 回执「进程真的停了」。删早了取消指令就没人可发，
    云端会一边认为超时一边重试，Mac 上两个 Agent 同时改同一个项目。
    """

    run_id: str
    device_id: str
    future: asyncio.Future[dict[str, Any]]
    timeout_handle: asyncio.TimerHandle | None
    on_event: Callable[[str, str], None] | None
    registered_monotonic: float
    heartbeat_timeout_handle: asyncio.TimerHandle | None = None
    heartbeat_stale: bool = False
    # waiting = 还在正常等结果；cancelling = 已超时/已请求取消，等 agent.cancelled 回执
    state: str = "waiting"
    cancel_future: asyncio.Future[bool] | None = None
    cleanup_handle: asyncio.TimerHandle | None = None
    heartbeat_sequence: int = 0
    heartbeat_elapsed_seconds: float = 0.0
    heartbeat_progress_message: str | None = None
    last_heartbeat_monotonic: float | None = None


class AgentRunBroker:
    """按 run_id 管理等待中的远端运行。全进程一个实例（模块底部 agent_run_broker）。"""

    def __init__(self, heartbeat_timeout_seconds: float = 45.0) -> None:
        """初始化等待表；Run 心跳超时只标记 stale，不结算或重试。"""
        self._pending: dict[str, _PendingRun] = {}
        self._heartbeat_timeout_seconds = max(float(heartbeat_timeout_seconds), 0.001)
        self._cancel_before_start: set[str] = set()
        self._confirmed_stopped: set[str] = set()

    def mark_confirmed_stopped(self, run_id: str) -> None:
        """记录 Host 明确确认停止的 run。"""
        if not run_id:
            return
        self._confirmed_stopped.add(run_id)
        if len(self._confirmed_stopped) > 10_000:
            self._confirmed_stopped.pop()

    def was_confirmed_stopped(self, run_id: str) -> bool:
        """只有明确停止回执才能返回 stopped=True。"""
        return run_id in self._confirmed_stopped

    def mark_cancel_before_start(self, run_id: str) -> None:
        """记录取消先于远端 run 注册，阻止之后误下发。"""
        if not run_id:
            return
        self._cancel_before_start.add(run_id)
        if len(self._cancel_before_start) > 10_000:
            self._cancel_before_start.pop()

    def consume_cancel_before_start(self, run_id: str) -> bool:
        """消费启动前取消标记。"""
        if run_id in self._cancel_before_start:
            self._cancel_before_start.discard(run_id)
            return True
        return False

    # ---------------------------------------------------------------- 注册
    def register(
        self,
        run_id: str,
        device_id: str,
        timeout_seconds: float,
        on_event: Callable[[str, str], None] | None = None,
    ) -> asyncio.Future[dict[str, Any]]:
        """登记一次等待，并在 timeout_seconds 后自动清理为超时。"""
        if run_id in self._pending:
            logger.warning("同一 run_id 重复登记，清理旧等待者：%s", run_id)
            self.forget(run_id)
        self._confirmed_stopped.discard(run_id)

        loop = asyncio.get_running_loop()
        future: asyncio.Future[dict[str, Any]] = loop.create_future()
        handle = loop.call_later(
            max(float(timeout_seconds), 0.001), self._on_timeout, run_id
        )
        pending = _PendingRun(
            run_id=run_id,
            device_id=device_id,
            future=future,
            timeout_handle=handle,
            on_event=on_event,
            registered_monotonic=time.monotonic(),
        )
        self._pending[run_id] = pending
        pending.heartbeat_timeout_handle = loop.call_later(
            self._heartbeat_timeout_seconds,
            self._on_heartbeat_timeout,
            run_id,
            pending.heartbeat_sequence,
        )
        return future

    def forget(self, run_id: str) -> None:
        """清理等待者（超时/取消/结算后调用，幂等）。"""
        pending = self._pending.pop(run_id, None)
        if pending is None:
            return
        if pending.timeout_handle is not None:
            pending.timeout_handle.cancel()
        if pending.heartbeat_timeout_handle is not None:
            pending.heartbeat_timeout_handle.cancel()
        if pending.cleanup_handle is not None:
            pending.cleanup_handle.cancel()
        if not pending.future.done():
            pending.future.cancel()
        if pending.cancel_future is not None and not pending.cancel_future.done():
            pending.cancel_future.cancel()

    def _on_timeout(self, run_id: str) -> None:
        """超时到点：让 run() 抛 TimeoutError，但**保留 device_id** 以便下发取消。

        真正的清理由调用方在拿到取消回执（或回执超时）之后调 forget()。
        """
        pending = self._pending.get(run_id)
        if pending is None or pending.future.done():
            return
        pending.state = "cancelling"
        pending.future.set_exception(
            asyncio.TimeoutError(f"Agent 运行超时：{run_id}")
        )
        # 标记异常已被取过，避免 asyncio 打「exception was never retrieved」
        pending.future.exception()
        logger.warning("Agent 运行超时：run=%s device=%s", run_id, pending.device_id)

    def restore_cancel_route(
        self, run_id: str, device_id: str
    ) -> asyncio.Future[bool] | None:
        """为云端重启后仍处于 open 的 run 恢复取消回执路由。

        只恢复 device_id 与持久化 Agent 配置匹配的路由；不伪造运行结果，
        也不把「消息已发送」当作停止证据。调用方必须等待 stopped 回执。
        """
        if not run_id or not device_id:
            return None
        pending = self._pending.get(run_id)
        if pending is not None:
            if pending.device_id != device_id:
                logger.warning(
                    "恢复取消路由的设备不匹配：run=%s expected=%s actual=%s",
                    run_id,
                    pending.device_id,
                    device_id,
                )
                return None
            return self.begin_cancel(run_id)

        loop = asyncio.get_running_loop()
        ack: asyncio.Future[bool] = loop.create_future()
        # 云端重启后没有原始运行 Future；这个占位 Future 只承载取消 ACK。
        self._pending[run_id] = _PendingRun(
            run_id=run_id,
            device_id=device_id,
            future=loop.create_future(),
            timeout_handle=None,
            on_event=None,
            registered_monotonic=time.monotonic(),
            state="cancelling",
            cancel_future=ack,
        )
        return ack

    def begin_cancel(self, run_id: str) -> asyncio.Future[bool] | None:
        """登记「等 Host 回执确认进程已停止」，返回回执 Future。

        Returns:
            回执 Future（True=已停止 / False=Host 说没停）；
            run_id 不在等待表里时返回 None（没有设备可查，取消发不出去）。
        """
        pending = self._pending.get(run_id)
        if pending is None:
            return None
        pending.state = "cancelling"
        if pending.cleanup_handle is not None:
            pending.cleanup_handle.cancel()
            pending.cleanup_handle = None
        if pending.heartbeat_timeout_handle is not None:
            pending.heartbeat_timeout_handle.cancel()
            pending.heartbeat_timeout_handle = None
        if pending.cancel_future is None or pending.cancel_future.done():
            pending.cancel_future = asyncio.get_running_loop().create_future()
        return pending.cancel_future

    def retain_for_late_cancel(
        self,
        run_id: str,
        grace_seconds: float = LATE_CANCEL_ACK_GRACE_SECONDS,
    ) -> bool:
        """Keep the device route briefly when stop has not been confirmed."""
        pending = self._pending.get(run_id)
        if pending is None:
            return False
        pending.state = "cancelling"
        if pending.cleanup_handle is not None:
            pending.cleanup_handle.cancel()
        pending.cleanup_handle = asyncio.get_running_loop().call_later(
            max(float(grace_seconds), 0.001), self._expire_late_cancel, run_id
        )
        return True

    def _expire_late_cancel(self, run_id: str) -> None:
        """Bound memory use if a Host never sends a cancellation acknowledgement."""
        pending = self._pending.get(run_id)
        if pending is None or pending.state != "cancelling":
            return
        logger.warning(
            "Agent 取消回执宽限期结束，释放云端路由：run=%s device=%s",
            run_id,
            pending.device_id,
        )
        self.forget(run_id)

    def resolve_cancel(self, run_id: str, device_id: str, stopped: bool) -> bool:
        """agent.cancelled：回执到达；只有 stopped=true 才释放路由。"""
        pending = self._pending.get(run_id)
        if pending is None:
            logger.info("收到无人等待的取消回执：run=%s device=%s", run_id, device_id)
            return False
        if pending.device_id != device_id:
            logger.warning(
                "取消回执来源设备不匹配，已丢弃：run=%s 期望=%s 实际=%s",
                run_id,
                pending.device_id,
                device_id,
            )
            return False
        if pending.cancel_future is not None and not pending.cancel_future.done():
            pending.cancel_future.set_result(bool(stopped))
        if stopped:
            self.mark_confirmed_stopped(run_id)
            if not pending.future.done():
                pending.future.set_result(
                    {
                        "run_id": run_id,
                        "status": AgentRunStatus.CANCELLED.value,
                        "error": "运行已取消",
                        "meta": {"stopped": True, "cancel_confirmed": True},
                    }
                )
            self.forget(run_id)
        else:
            self.retain_for_late_cancel(run_id)
        return True

    # ---------------------------------------------------------------- 结算
    def resolve(
        self, run_id: str, payload: dict[str, Any], device_id: str
    ) -> bool:
        """agent.completed：来源设备一致才唤醒等待者；只有 stopped=true 才释放路由。"""
        current = self._pending.get(run_id)
        if current is None or current.device_id != device_id:
            return False
        if current.cancel_future is not None:
            # 取消已经开始：completed 不是 stopped=true，必须等待独立取消回执。
            logger.warning("取消期间收到 Agent 完成消息，等待 stopped 回执：run=%s", run_id)
            return False

        meta = payload.get("meta")
        stopped = isinstance(meta, dict) and meta.get("stopped") is True
        if not stopped:
            if current.future.done():
                self.retain_for_late_cancel(run_id)
                return False
            current.future.set_result(dict(payload))
            self.retain_for_late_cancel(run_id)
            return True

        self.mark_confirmed_stopped(run_id)
        if current.future.done():
            self.forget(run_id)
            logger.warning("Agent 完成结果迟到，已丢弃并记录自然结束：run=%s", run_id)
            return False
        pending = self._take(run_id, device_id)
        if pending is None:
            return False
        pending.future.set_result(dict(payload))
        return True

    def fail(self, run_id: str, payload: dict[str, Any], device_id: str) -> bool:
        """agent.failed：未确认 stopped 时保留路由，禁止把失败消息当停止证明。"""
        current = self._pending.get(run_id)
        if current is None or current.device_id != device_id:
            return False
        if current.cancel_future is not None:
            # 取消已经开始：failed 可能先于进程树退出，必须等 stopped=true 回执。
            logger.warning("取消期间收到 Agent 失败消息，等待 stopped 回执：run=%s", run_id)
            return False

        meta = payload.get("meta")
        stopped = isinstance(meta, dict) and meta.get("stopped") is True
        error = str(payload.get("error") or "Agent 运行失败")
        if not stopped:
            if current.future.done():
                self.retain_for_late_cancel(run_id)
                return False
            current.future.set_exception(AgentRunFailedError(error, dict(payload)))
            current.future.exception()
            self.retain_for_late_cancel(run_id)
            return True

        self.mark_confirmed_stopped(run_id)
        if current.future.done():
            self.forget(run_id)
            logger.warning("Agent 失败结果迟到，已丢弃并记录自然结束：run=%s", run_id)
            return False
        pending = self._take(run_id, device_id)
        if pending is None:
            return False
        pending.future.set_exception(AgentRunFailedError(error, dict(payload)))
        pending.future.exception()
        return True

    def push_event(
        self, run_id: str, kind: str, message: str, device_id: str
    ) -> bool:
        """agent.started / agent.log / agent.progress：转发给 on_event。"""
        pending = self._pending.get(run_id)
        if pending is None:
            return False
        if pending.device_id != device_id:
            logger.warning(
                "Agent 事件来源设备不匹配，已丢弃：run=%s 期望=%s 实际=%s",
                run_id,
                pending.device_id,
                device_id,
            )
            return False
        if pending.on_event is not None:
            try:
                pending.on_event(kind, message)
            except Exception as exc:  # noqa: BLE001 - 回调异常不能影响结算链路
                logger.warning("Agent 事件回调异常：run=%s（%s）", run_id, exc)
        return True

    def _on_heartbeat_timeout(self, run_id: str, expected_sequence: int) -> None:
        """标记 Run 心跳陈旧；绝不把陈旧直接解释为停止或触发重试。"""
        pending = self._pending.get(run_id)
        if pending is None or pending.heartbeat_sequence != expected_sequence:
            return
        pending.heartbeat_stale = True
        logger.warning(
            "Agent Run 心跳超时，保留运行状态并等待终态/停止确认：run=%s sequence=%s",
            run_id,
            expected_sequence,
        )

    def record_heartbeat(
        self,
        run_id: str,
        device_id: str,
        sequence: int,
        elapsed_seconds: float,
        progress_message: str | None = None,
    ) -> bool:
        """记录来自原执行设备的单调递增 Run 心跳；不结算任务，也不触发重试。"""
        pending = self._pending.get(run_id)
        if pending is None or pending.device_id != device_id:
            return False
        if sequence <= pending.heartbeat_sequence:
            logger.warning(
                "丢弃重复或乱序的 Agent Run 心跳：run=%s previous=%s actual=%s",
                run_id,
                pending.heartbeat_sequence,
                sequence,
            )
            return False
        if elapsed_seconds < pending.heartbeat_elapsed_seconds:
            logger.warning("丢弃 elapsed_seconds 倒退的 Agent Run 心跳：run=%s", run_id)
            return False
        pending.heartbeat_sequence = sequence
        pending.heartbeat_elapsed_seconds = elapsed_seconds
        pending.heartbeat_progress_message = progress_message
        pending.last_heartbeat_monotonic = time.monotonic()
        pending.heartbeat_stale = False
        if pending.heartbeat_timeout_handle is not None:
            pending.heartbeat_timeout_handle.cancel()
        pending.heartbeat_timeout_handle = asyncio.get_running_loop().call_later(
            self._heartbeat_timeout_seconds,
            self._on_heartbeat_timeout,
            run_id,
            sequence,
        )
        return True

    def heartbeat_snapshot(self, run_id: str) -> dict[str, Any]:
        """返回最近 Run 心跳快照，供超时诊断；设备在线状态不参与该判断。"""
        pending = self._pending.get(run_id)
        if pending is None:
            return {"sequence": 0, "age_seconds": None, "elapsed_seconds": 0.0}
        now = time.monotonic()
        age = max(
            0.0,
            now - (
                pending.last_heartbeat_monotonic
                if pending.last_heartbeat_monotonic is not None
                else pending.registered_monotonic
            ),
        )
        return {
            "sequence": pending.heartbeat_sequence,
            "age_seconds": round(age, 3),
            "run_age_seconds": round(max(0.0, now - pending.registered_monotonic), 3),
            "stale": pending.heartbeat_stale,
            "elapsed_seconds": pending.heartbeat_elapsed_seconds,
            "progress_message": pending.heartbeat_progress_message,
        }

    # ---------------------------------------------------------------- 取消
    def device_for(self, run_id: str) -> str | None:
        """查一个运行发给了哪台设备（取消时用）。"""
        pending = self._pending.get(run_id)
        return pending.device_id if pending is not None else None

    def cancel_local(self, run_id: str) -> bool:
        """本地结算为 cancelled，但保留设备路由等待迟到的 stopped ACK。"""
        pending = self._pending.get(run_id)
        if pending is None or pending.future.done():
            return False
        if pending.timeout_handle is not None:
            pending.timeout_handle.cancel()
            pending.timeout_handle = None
        if pending.heartbeat_timeout_handle is not None:
            pending.heartbeat_timeout_handle.cancel()
            pending.heartbeat_timeout_handle = None
        pending.state = "cancelling"
        pending.future.set_result(
            {
                "run_id": run_id,
                "status": AgentRunStatus.CANCELLED.value,
                "error": "运行已取消",
            }
        )
        self.retain_for_late_cancel(run_id)
        return True

    def pending_count(self) -> int:
        """当前等待中的运行数（测试与排障用）。"""
        return len(self._pending)

    def _take(self, run_id: str, device_id: str) -> _PendingRun | None:
        """取出等待者并校验来源设备；来源不符时保持等待。

        已经结算过的条目（超时/取消后）**不摘除**：取消回执还要用它找到设备，
        摘掉就会出现「云端误以为取消没人接」并等满回执超时。
        """
        pending = self._pending.get(run_id)
        if pending is None:
            return None
        if pending.device_id != device_id:
            logger.warning(
                "Agent 结果来源设备不匹配，已丢弃：run=%s 期望=%s 实际=%s",
                run_id,
                pending.device_id,
                device_id,
            )
            return None
        if pending.future.done():
            return None
        self._pending.pop(run_id, None)
        if pending.timeout_handle is not None:
            pending.timeout_handle.cancel()
        if pending.heartbeat_timeout_handle is not None:
            pending.heartbeat_timeout_handle.cancel()
        if pending.cleanup_handle is not None:
            pending.cleanup_handle.cancel()
        return pending


class HostAdapter(AgentAdapter):
    """远端 Agent Host 适配器：把运行下发给在线执行器并等待 agent.* 回报。"""

    def __init__(self, record: AgentRecord) -> None:
        """保存 Agent 注册快照。"""
        self.record = record

    async def health(self) -> dict[str, Any]:
        """是否有一台在线执行器可以承接。"""
        device = self._select_device()
        if device is None:
            return {
                "ok": False,
                "status": AgentStatus.OFFLINE.value,
                "detail": (
                    f"{HOST_OFFLINE_REASON}"
                    f"；或在线执行器未配置 Agent {self.record.id}"
                ),
            }
        return {
            "ok": True,
            "status": AgentStatus.ONLINE.value,
            "detail": f"Host 在线：{device.device_id}（{device.hostname}）",
        }

    def _select_device(self) -> DeviceConnection | None:
        """选择承接本次运行的执行器。

        执行器注册时会带上自己本机配了哪些 agent_id（config/agents.local.yaml）；
        这里按它过滤，避免把 claude_code 派给一台根本没装 claude 的机器
        —— 那种失败要等 Mac 起来才报，用户只看到「运行失败」。
        老版本执行器不上报时（列表为空）退化成「都能接」，保持向后兼容。
        """
        wanted = str(self.record.config.get("device_id") or "").strip()
        if wanted:
            device = device_registry.get(wanted)
            if device is None:
                return None
            return device if _device_supports(device, self.record.id) else None
        for device in device_registry.list():
            if _device_supports(device, self.record.id):
                return device
        return None

    async def run(
        self,
        req: AgentRequest,
        on_event: Callable[[str, str], None] | None = None,
    ) -> AgentResult:
        """为一次远端运行建立调度 span，并向 Host 传播 W3C trace context。"""
        with agent_run_span(
            "myagent.agent.dispatch",
            {
                "myagent.task_id": req.task_id,
                "myagent.subtask_id": req.subtask_id,
                "myagent.run_id": req.run_id,
                "myagent.agent_id": req.agent_id,
            },
        ):
            return await self._run(req, on_event)

    async def _persist_run_device(self, run_id: str, device_id: str) -> None:
        """在下发远端命令前持久化实际执行设备，供云端重启后恢复取消路由。"""
        async with get_session_factory()() as session:
            run = await session.get(AgentRun, run_id)
            # 直接调用 HostAdapter 的轻量单元测试不创建数据库 AgentRun；
            # 生产调度路径必须先由 TaskService.start_run 落库，缺行只可能是非持久化调用。
            if run is None:
                logger.debug("AgentRun 不存在，跳过设备路由持久化：run=%s", run_id)
                return
            meta = dict(run.meta or {})
            meta["device_id"] = device_id
            run.meta = meta
            await session.commit()

    async def _run(
        self,
        req: AgentRequest,
        on_event: Callable[[str, str], None] | None = None,
    ) -> AgentResult:
        """下发 agent.run 并按 run_id 等待 agent.completed / agent.failed。

        第一步先做工作目录**形状**校验：云端看不到 Mac 的文件系统，
        存在性与白名单必须在 Mac 上判（mode="declared" 只挡明显非法路径）。
        超时不是终点：还要下发 agent.cancel 并等 Host 回执确认进程已停，
        否则云端重试会和旧进程同目录打架。
        """
        if agent_run_broker.consume_cancel_before_start(req.run_id):
            agent_run_broker.mark_confirmed_stopped(req.run_id)
            return AgentResult(
                status=AgentRunStatus.CANCELLED,
                output="",
                error="运行在启动前已取消",
                cancel_confirmed=True,
                meta={"cancel_confirmed": True, "stopped": True, "cancelled_before_dispatch": True},
            )
        try:
            if req.working_directory:
                req.working_directory = resolve_working_directory(
                    req.working_directory, get_settings(), mode="declared"
                )
        except UnsafeAgentRequest as exc:
            logger.warning("拒绝 Host Agent 运行（工作目录不合法）：%s", exc)
            agent_run_broker.mark_confirmed_stopped(req.run_id)
            return AgentResult(
                status=AgentRunStatus.FAILED,
                output="",
                error=str(exc),
            )

        device = self._select_device()
        if device is None:
            # 没有下发到任何 Host，本次 run 从未启动，不存在需要远端停止的进程。
            agent_run_broker.mark_confirmed_stopped(req.run_id)
            return AgentResult(
                status=AgentRunStatus.FAILED,
                output="",
                error=(
                    "没有在线的 Agent Host 执行器"
                    f"（或在线执行器未配置 Agent {self.record.id}）"
                ),
            )

        try:
            # 必须先把实际选中的 Host 写进 AgentRun，再下发执行；
            # Agent 配置允许 device_id 留空（任意在线 Host），不能靠静态配置恢复。
            await self._persist_run_device(req.run_id, device.device_id)
        except Exception as exc:  # noqa: BLE001 - 未能持久化路由就拒绝启动远端进程
            logger.exception("无法持久化 Agent 执行设备，拒绝下发：run=%s", req.run_id)
            agent_run_broker.mark_confirmed_stopped(req.run_id)
            return AgentResult(
                status=AgentRunStatus.FAILED,
                output="",
                error=f"无法安全记录执行设备，已拒绝启动：{type(exc).__name__}",
            )

        timeout = (
            req.timeout_seconds
            or self.record.timeout_seconds
            or get_settings().agent_timeout_seconds
        )
        # 云端看门狗比 Host 自己的超时晚一点：Host 手里有进程、能真正杀掉它，
        # 它先到点回报才是正常路径；这里只在 Host 失联时兜底。
        broker_timeout = timeout + max(1, get_settings().host_timeout_slack_seconds)
        future = agent_run_broker.register(
            req.run_id, device.device_id, broker_timeout, on_event
        )
        keep_cancel_route = False
        run_payload = _run_payload(req)
        trace_context = inject_trace_context()
        if trace_context:
            run_payload["trace_context"] = trace_context
        try:
            await device_registry.send(
                device.device_id,
                make_envelope(
                    MessageType.AGENT_RUN,
                    device_id=device.device_id,
                    task_id=req.task_id,
                    payload=run_payload,
                ),
            )
        except Exception as exc:  # noqa: BLE001 - 下发失败也是 AgentResult
            agent_run_broker.forget(req.run_id)
            return AgentResult(
                status=AgentRunStatus.FAILED,
                output="",
                error=f"下发 Agent 运行失败：{exc}",
            )

        try:
            payload = await future
            result_meta = payload.get("meta")
            if (
                payload.get("status") == AgentRunStatus.CANCELLED.value
                or not isinstance(result_meta, dict)
                or result_meta.get("stopped") is not True
            ):
                keep_cancel_route = agent_run_broker.retain_for_late_cancel(req.run_id)
        except asyncio.TimeoutError:
            heartbeat = agent_run_broker.heartbeat_snapshot(req.run_id)
            confirmed = await self._cancel_remote(
                req.run_id, device.device_id, wait_ack=True
            )
            if not confirmed:
                keep_cancel_route = agent_run_broker.retain_for_late_cancel(req.run_id)
            detail = "已确认停止" if confirmed else "未确认停止"
            return AgentResult(
                status=AgentRunStatus.TIMEOUT,
                output="",
                error=(
                    f"Agent 运行超时（{timeout} 秒），远端进程{detail}"
                    f"（run_id={req.run_id}）"
                ),
                meta={
                    "run_id": req.run_id,
                    "device_id": device.device_id,
                    "agent_id": self.record.id,
                    "cancel_confirmed": confirmed,
                    "run_heartbeat": heartbeat,
                },
                cancel_confirmed=confirmed,
            )
        except AgentRunFailedError as exc:
            failure_meta = exc.payload.get("meta")
            if not isinstance(failure_meta, dict) or failure_meta.get("stopped") is not True:
                keep_cancel_route = agent_run_broker.retain_for_late_cancel(req.run_id)
            return _result_from_payload(
                exc.payload,
                default_status=AgentRunStatus.FAILED,
                error=str(exc),
            )
        except asyncio.CancelledError:
            # 调度器取消时只发停止请求，不把未确认的远端路由提前清掉。
            await self._cancel_remote(req.run_id, device.device_id, wait_ack=False)
            keep_cancel_route = agent_run_broker.retain_for_late_cancel(req.run_id)
            raise
        finally:
            if not keep_cancel_route:
                agent_run_broker.forget(req.run_id)

        return _result_from_payload(payload, default_status=AgentRunStatus.COMPLETED)

    async def cancel(self, run_id: str) -> bool:
        """取消远端运行；只有真实停止证据才返回 True。"""
        if agent_run_broker.was_confirmed_stopped(run_id):
            return True
        device_id = agent_run_broker.device_for(run_id)
        if device_id is None:
            # 可能是尚未注册；写标记阻止未来误下发，但不能据此宣称已经停止。
            agent_run_broker.mark_cancel_before_start(run_id)
            logger.info("取消没有可确认的远端运行路由，保留未确认状态：run=%s", run_id)
            return False
        confirmed = await self._cancel_remote(run_id, device_id, wait_ack=True)
        if not confirmed:
            agent_run_broker.retain_for_late_cancel(run_id)
        return confirmed

    async def stopped(self, run_id: str) -> bool:
        """只有 broker 收到过 Host 的 stopped=true 回执，才确认远端停止。"""
        return agent_run_broker.was_confirmed_stopped(run_id)

    async def _cancel_remote(
        self, run_id: str, device_id: str, *, wait_ack: bool
    ) -> bool:
        """下发 agent.cancel，按需等回执，返回「是否确认已停止」。

        Args:
            run_id: 运行 ID。
            device_id: 当初接活的设备（超时后仍从 broker 的等待记录里取得到）。
            wait_ack: 是否等 agent.cancelled 回执。False 时只保证指令发出，
                返回 False 表示「未确认」（不是「失败」）。

        Returns:
            True=Host 明确回报进程已停；False=发不出去、没等或回执超时。
        """
        if agent_run_broker.was_confirmed_stopped(run_id):
            return True
        ack = agent_run_broker.begin_cancel(run_id)
        try:
            await device_registry.send(
                device_id,
                make_envelope(
                    MessageType.AGENT_CANCEL,
                    device_id=device_id,
                    payload=AgentCancelPayload(run_id=run_id).model_dump(mode="json"),
                ),
            )
        except Exception as exc:  # noqa: BLE001 - 设备掉线时取消只能尽力而为
            logger.warning("下发 agent.cancel 失败：run=%s（%s）", run_id, exc)
            return False

        if not wait_ack:
            return False
        if ack is None:
            logger.warning("无等待记录，无法确认远端是否停止：run=%s", run_id)
            return False

        timeout = max(1, get_settings().cancel_ack_timeout_seconds)
        try:
            stopped = await asyncio.wait_for(asyncio.shield(ack), timeout=timeout)
        except asyncio.TimeoutError:
            logger.warning(
                "取消回执超时（%s 秒）：run=%s device=%s —— 远端进程可能仍在运行",
                timeout,
                run_id,
                device_id,
            )
            return False
        except asyncio.CancelledError:
            raise
        logger.info("取消回执：run=%s stopped=%s", run_id, stopped)
        return bool(stopped)


def _device_supports(device: DeviceConnection, agent_id: str) -> bool:
    """这台执行器是否能在本机拉起该 Agent。

    老版本执行器不上报 agent_ids（空列表）时按「都能接」处理，
    否则升级云端就会把所有旧执行器全判成不可用。
    """
    reported = getattr(device, "agent_ids", None) or []
    if not reported:
        return True
    return agent_id in reported


def _run_payload(req: AgentRequest) -> dict[str, Any]:
    """按 AgentRunPayload 契约生成 agent.run，避免发送端悄悄漂移。"""
    return AgentRunPayload(
        run_id=req.run_id,
        agent_id=req.agent_id,
        task_id=req.task_id,
        subtask_id=req.subtask_id,
        prompt=req.prompt,
        working_directory=req.working_directory,
        timeout_seconds=req.timeout_seconds,
        capability=req.capability,
        context=req.context,
    ).model_dump(mode="json", exclude_none=True)


def _result_from_payload(
    payload: dict[str, Any],
    default_status: AgentRunStatus,
    error: str | None = None,
) -> AgentResult:
    """把 Host 回报的 payload 转成 AgentResult。"""
    meta_raw = payload.get("meta")
    meta: dict[str, Any] = (
        {str(key): value for key, value in meta_raw.items()}
        if isinstance(meta_raw, dict)
        else {}
    )

    status = default_status
    status_raw = str(payload.get("status") or meta.get("status") or "")
    if status_raw:
        try:
            status = AgentRunStatus(status_raw)
        except ValueError:
            logger.warning("Host 回报了未知状态：%s", status_raw)
            status = default_status
    if status in (AgentRunStatus.PENDING, AgentRunStatus.RUNNING):
        status = AgentRunStatus.FAILED
        error = error or "Host 回报了非终态状态"

    exit_code = payload.get("exit_code")
    artifacts_raw = payload.get("artifacts")
    external = payload.get("external_run_id")
    # Host 会在所有终态回报 meta.stopped。尤其 stopped=False 表示进程树仍活着，
    # 即使业务状态是 FAILED，也必须传给 Dispatcher 禁止重试。
    raw_stopped = meta.get("stopped")
    confirmed: bool | None = (
        bool(raw_stopped) if isinstance(raw_stopped, bool) else None
    )
    if raw_stopped is False:
        status = AgentRunStatus.FAILED
        error = error or "Host 未能确认 Agent 进程树停止，禁止重试"
    return AgentResult(
        status=status,
        output=str(payload.get("output") or ""),
        error=error or (str(payload["error"]) if payload.get("error") else None),
        exit_code=exit_code if isinstance(exit_code, int) else None,
        external_run_id=str(external) if external else None,
        artifacts=(
            [str(item) for item in artifacts_raw]
            if isinstance(artifacts_raw, list)
            else []
        ),
        meta=meta,
        cancel_confirmed=confirmed,
    )


# 全进程单例：WebSocket 网关（云端）与 HostAdapter 都往这里取
agent_run_broker = AgentRunBroker()
