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
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from agent.agents.base import AgentAdapter, AgentRequest, AgentResult
from agent.agents.registry import HOST_OFFLINE_REASON, AgentRecord
from agent.agents.safety import UnsafeAgentRequest, resolve_working_directory
from agent.config.settings import get_settings
from agent.core.logging import get_logger
from agent.schemas.enums import AgentRunStatus, AgentStatus, MessageType
from agent.services.registry import (
    DeviceConnection,
    make_envelope,
)
from agent.services.registry import (
    registry as device_registry,
)

logger = get_logger(__name__)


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
    # waiting = 还在正常等结果；cancelling = 已超时/已请求取消，等 agent.cancelled 回执
    state: str = "waiting"
    cancel_future: asyncio.Future[bool] | None = None


class AgentRunBroker:
    """按 run_id 管理等待中的远端运行。全进程一个实例（模块底部 agent_run_broker）。"""

    def __init__(self) -> None:
        """初始化空的等待表。"""
        self._pending: dict[str, _PendingRun] = {}
        # cancel 先于 HostAdapter.run() 注册 broker 的竞态标记；run_id 唯一，消费后删除。
        self._cancel_before_start: set[str] = set()
        # 只有收到执行器 stopped=true 回执，才记录可复用的停止证据。
        self._confirmed_stopped: set[str] = set()

    def mark_confirmed_stopped(self, run_id: str) -> None:
        """记录执行器明确确认停止的 run；供迟到的取消重试读取。"""
        if not run_id:
            return
        self._confirmed_stopped.add(run_id)
        if len(self._confirmed_stopped) > 10_000:
            self._confirmed_stopped.pop()

    def was_confirmed_stopped(self, run_id: str) -> bool:
        """没有 broker 等待记录时，只有这份明确证据才能返回 stopped=True。"""
        return run_id in self._confirmed_stopped

    # ---------------------------------------------------------------- 注册
    def mark_cancel_before_start(self, run_id: str) -> None:
        """记录取消先于远端运行注册；HostAdapter.run 必须消费该标记并拒绝下发。"""
        if not run_id:
            return
        self._cancel_before_start.add(run_id)
        # run_id 不复用；限制异常调用下的内存增长。
        if len(self._cancel_before_start) > 10_000:
            self._cancel_before_start.pop()

    def consume_cancel_before_start(self, run_id: str) -> bool:
        """消费启动前取消标记；返回 True 表示本次 run 必须直接以 cancelled 收尾。"""
        if run_id in self._cancel_before_start:
            self._cancel_before_start.discard(run_id)
            return True
        return False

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

        loop = asyncio.get_running_loop()
        future: asyncio.Future[dict[str, Any]] = loop.create_future()
        handle = loop.call_later(
            max(float(timeout_seconds), 0.001), self._on_timeout, run_id
        )
        self._pending[run_id] = _PendingRun(
            run_id=run_id,
            device_id=device_id,
            future=future,
            timeout_handle=handle,
            on_event=on_event,
        )
        return future

    def forget(self, run_id: str) -> None:
        """清理等待者（超时/取消/结算后调用，幂等）。"""
        pending = self._pending.pop(run_id, None)
        if pending is None:
            return
        if pending.timeout_handle is not None:
            pending.timeout_handle.cancel()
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
        if pending.cancel_future is None or pending.cancel_future.done():
            pending.cancel_future = asyncio.get_running_loop().create_future()
        return pending.cancel_future

    def resolve_cancel(self, run_id: str, device_id: str, stopped: bool) -> bool:
        """agent.cancelled：回执到达，唤醒等回执的一方并清理等待记录。"""
        pending = self._pending.get(run_id)
        if pending is None:
            # 回执晚于 forget（例如回执超时后才到）：不是错误，只记日志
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
        if not stopped:
            # false 不是取消完成：保持 cancel_future 未决，等待 Host 后续补发 stopped=true；
            # 若始终没有 true，调用方超时后可再次发起取消。
            logger.error("远端进程尚未停止，保留取消跟踪：run=%s device=%s", run_id, device_id)
            return True
        if pending.cancel_future is not None and not pending.cancel_future.done():
            pending.cancel_future.set_result(True)

        # 只有 Host 明确确认进程树退出，才结束等待并释放取消跟踪。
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
        return True

    # ---------------------------------------------------------------- 结算
    def resolve(
        self, run_id: str, payload: dict[str, Any], device_id: str
    ) -> bool:
        """agent.completed：取消期间不能用普通完成回执替代 stopped=true。"""
        pending = self._pending.get(run_id)
        if pending is None:
            return False
        if pending.device_id != device_id:
            logger.warning(
                "Agent 完成结果来源设备不匹配，已丢弃：run=%s 期望=%s 实际=%s",
                run_id,
                pending.device_id,
                device_id,
            )
            return False
        if pending.state == "cancelling" or pending.future.done():
            # 取消已开始或运行已超时：普通完成回执不能证明后台进程树已停止。
            logger.warning("取消期间收到普通完成回执，保留停止确认等待：run=%s", run_id)
            return False
        pending = self._take(run_id, device_id)
        if pending is None:
            return False
        pending.future.set_result(dict(payload))
        return True

    def fail(self, run_id: str, payload: dict[str, Any], device_id: str) -> bool:
        """agent.failed：取消期间失败回执不能替代 stopped=true。"""
        pending = self._pending.get(run_id)
        if pending is None:
            return False
        if pending.device_id != device_id:
            logger.warning(
                "Agent 失败结果来源设备不匹配，已丢弃：run=%s 期望=%s 实际=%s",
                run_id,
                pending.device_id,
                device_id,
            )
            return False
        if pending.state == "cancelling" or pending.future.done():
            logger.warning("取消期间收到普通失败回执，保留停止确认等待：run=%s", run_id)
            return False
        meta = payload.get("meta")
        meta = meta if isinstance(meta, dict) else {}
        status = str(payload.get("status") or meta.get("status") or "")
        if status in {
            AgentRunStatus.TIMEOUT.value,
            AgentRunStatus.CANCELLED.value,
        } and meta.get("stopped") is not True:
            # 超时/取消结果没有 stopped=true 时，保留 run→device 路由供后续重试。
            pending.state = "cancelling"
            error = str(payload.get("error") or "Agent 未确认停止")
            pending.future.set_exception(AgentRunFailedError(error, dict(payload)))
            pending.future.exception()
            logger.error(
                "Host 回报超时/取消但未确认进程停止；保留取消路由：run=%s device=%s",
                run_id,
                device_id,
            )
            return True
        pending = self._take(run_id, device_id)
        if pending is None:
            return False
        error = str(payload.get("error") or "Agent 运行失败")
        pending.future.set_exception(AgentRunFailedError(error, dict(payload)))
        pending.future.exception()
        return True

    def push_event(
        self,
        run_id: str,
        kind: str,
        message: str,
        device_id: str,
        *,
        notify: bool = True,
    ) -> bool:
        """agent.started / agent.log / agent.progress：按需转发给 on_event。"""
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
        if notify and pending.on_event is not None:
            try:
                pending.on_event(kind, message)
            except Exception as exc:  # noqa: BLE001 - 回调异常不能影响结算链路
                logger.warning("Agent 事件回调异常：run=%s（%s）", run_id, exc)
        return True

    # ---------------------------------------------------------------- 取消
    def device_for(self, run_id: str) -> str | None:
        """查一个运行发给了哪台设备（取消时用）。"""
        pending = self._pending.get(run_id)
        return pending.device_id if pending is not None else None

    def cancel_local(self, run_id: str) -> bool:
        """本地立即把等待者结算为 cancelled（真正的取消指令由 HostAdapter 发出）。"""
        pending = self._pending.get(run_id)
        if pending is None or pending.future.done():
            # 已经超时/结算过：保留条目等取消回执，别在这里把 device_id 弄丢
            return False
        self._pending.pop(run_id, None)
        if pending.timeout_handle is not None:
            pending.timeout_handle.cancel()
        pending.future.set_result(
            {
                "run_id": run_id,
                "status": AgentRunStatus.CANCELLED.value,
                "error": "运行已取消",
            }
        )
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
        """下发 agent.run 并按 run_id 等待 agent.completed / agent.failed。

        第一步先消费启动前取消标记，避免 cancel 先于 broker.register 时仍下发远端任务。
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
        # 未确认停止时保留 run → device 映射，后续取消请求/迟到回执仍能对上原执行器。
        keep_tracking = False
        try:
            await device_registry.send(
                device.device_id,
                make_envelope(
                    MessageType.AGENT_RUN,
                    device_id=device.device_id,
                    task_id=req.task_id,
                    payload=_run_payload(req),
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
        except asyncio.TimeoutError:
            confirmed = await self._cancel_remote(
                req.run_id, device.device_id, wait_ack=True
            )
            keep_tracking = not confirmed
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
                },
                cancel_confirmed=confirmed,
            )
        except AgentRunFailedError as exc:
            result = _result_from_payload(
                exc.payload,
                default_status=AgentRunStatus.FAILED,
                error=str(exc),
            )
            if (
                result.status in (AgentRunStatus.TIMEOUT, AgentRunStatus.CANCELLED)
                and result.cancel_confirmed is not True
            ):
                keep_tracking = True
            return result
        except asyncio.CancelledError:
            # 外层取消等待时只发命令，不代表远端已经停；保留 broker 供后续真实回执结算。
            await self._cancel_remote(req.run_id, device.device_id, wait_ack=False)
            keep_tracking = True
            raise
        finally:
            if not keep_tracking:
                agent_run_broker.forget(req.run_id)

        return _result_from_payload(payload, default_status=AgentRunStatus.COMPLETED)

    async def cancel(self, run_id: str) -> bool:
        """取消远端运行；只有真实停止证据才返回 True。"""
        if agent_run_broker.was_confirmed_stopped(run_id):
            return True
        device_id = agent_run_broker.device_for(run_id)
        if device_id is None:
            # 可能是尚未注册，也可能是普通失败回执已使 broker 失去路由；
            # 写 tombstone 可阻止未来下发，但不能据此宣称已经停止。
            agent_run_broker.mark_cancel_before_start(run_id)
            logger.info("取消没有可确认的远端运行路由，保留未确认状态：run=%s", run_id)
            return False
        return await self._cancel_remote(run_id, device_id, wait_ack=True)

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
        ack = agent_run_broker.begin_cancel(run_id)
        try:
            await device_registry.send(
                device_id,
                make_envelope(
                    MessageType.AGENT_CANCEL,
                    device_id=device_id,
                    payload={"run_id": run_id},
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
            stopped = await asyncio.wait_for(ack, timeout=timeout)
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
    """agent.run 的 payload（与 ARCHITECTURE §6 一致）。"""
    return {
        "run_id": req.run_id,
        "agent_id": req.agent_id,
        "task_id": req.task_id,
        "subtask_id": req.subtask_id,
        "prompt": req.prompt,
        "working_directory": req.working_directory,
        "timeout_seconds": req.timeout_seconds,
        "capability": req.capability,
        "context": req.context,
    }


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
    # Host 自己超时/取消时会在 meta.stopped 里回报「进程确认已停」，
    # 云端据此决定能不能重试；拿不到该字段（老版本 Host）就当未确认。
    confirmed: bool | None = None
    if status in (AgentRunStatus.TIMEOUT, AgentRunStatus.CANCELLED):
        raw_stopped = meta.get("stopped")
        confirmed = bool(raw_stopped) if isinstance(raw_stopped, bool) else None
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
