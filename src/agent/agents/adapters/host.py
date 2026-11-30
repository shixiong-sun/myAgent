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
from agent.agents.registry import AgentRecord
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
    """

    run_id: str
    device_id: str
    future: asyncio.Future[dict[str, Any]]
    timeout_handle: asyncio.TimerHandle | None
    on_event: Callable[[str, str], None] | None


class AgentRunBroker:
    """按 run_id 管理等待中的远端运行。全进程一个实例（模块底部 agent_run_broker）。"""

    def __init__(self) -> None:
        """初始化空的等待表。"""
        self._pending: dict[str, _PendingRun] = {}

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

    def _on_timeout(self, run_id: str) -> None:
        """超时到点：移除等待者并让 run() 抛 TimeoutError。"""
        pending = self._pending.pop(run_id, None)
        if pending is None or pending.future.done():
            return
        pending.future.set_exception(
            asyncio.TimeoutError(f"Agent 运行超时：{run_id}")
        )
        # 标记异常已被取过，避免 asyncio 打「exception was never retrieved」
        pending.future.exception()
        logger.warning("Agent 运行超时：run=%s device=%s", run_id, pending.device_id)

    # ---------------------------------------------------------------- 结算
    def resolve(
        self, run_id: str, payload: dict[str, Any], device_id: str
    ) -> bool:
        """agent.completed：来源设备一致才唤醒等待者。"""
        pending = self._take(run_id, device_id)
        if pending is None:
            return False
        if not pending.future.done():
            pending.future.set_result(dict(payload))
        return True

    def fail(self, run_id: str, payload: dict[str, Any], device_id: str) -> bool:
        """agent.failed：来源设备一致才唤醒等待者并抛 AgentRunFailedError。"""
        pending = self._take(run_id, device_id)
        if pending is None:
            return False
        error = str(payload.get("error") or "Agent 运行失败")
        if not pending.future.done():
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

    # ---------------------------------------------------------------- 取消
    def device_for(self, run_id: str) -> str | None:
        """查一个运行发给了哪台设备（取消时用）。"""
        pending = self._pending.get(run_id)
        return pending.device_id if pending is not None else None

    def cancel_local(self, run_id: str) -> bool:
        """本地立即把等待者结算为 cancelled（真正的取消指令由 HostAdapter 发出）。"""
        pending = self._pending.pop(run_id, None)
        if pending is None:
            return False
        if pending.timeout_handle is not None:
            pending.timeout_handle.cancel()
        if not pending.future.done():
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
        """取出等待者并校验来源设备；来源不符时保持等待。"""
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
                "detail": "没有在线的 Agent Host 执行器",
            }
        return {
            "ok": True,
            "status": AgentStatus.ONLINE.value,
            "detail": f"Host 在线：{device.device_id}（{device.hostname}）",
        }

    def _select_device(self) -> DeviceConnection | None:
        """选择承接本次运行的执行器。"""
        wanted = str(self.record.config.get("device_id") or "").strip()
        if wanted:
            return device_registry.get(wanted)
        devices = device_registry.list()
        return devices[0] if devices else None

    async def run(
        self,
        req: AgentRequest,
        on_event: Callable[[str, str], None] | None = None,
    ) -> AgentResult:
        """下发 agent.run 并按 run_id 等待 agent.completed / agent.failed。

        第一步先做工作目录安全校验：越界请求不下发给任何执行器。
        """
        try:
            req.working_directory = resolve_working_directory(
                req.working_directory, get_settings()
            )
        except UnsafeAgentRequest as exc:
            logger.warning("拒绝 Host Agent 运行（工作目录不安全）：%s", exc)
            return AgentResult(
                status=AgentRunStatus.FAILED,
                output="",
                error=str(exc),
            )

        device = self._select_device()
        if device is None:
            return AgentResult(
                status=AgentRunStatus.FAILED,
                output="",
                error="没有在线的 Agent Host 执行器",
            )

        timeout = (
            req.timeout_seconds
            or self.record.timeout_seconds
            or get_settings().agent_timeout_seconds
        )
        future = agent_run_broker.register(
            req.run_id, device.device_id, timeout, on_event
        )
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
            return AgentResult(
                status=AgentRunStatus.TIMEOUT,
                output="",
                error=f"Agent 运行超时（{timeout} 秒）",
            )
        except AgentRunFailedError as exc:
            return _result_from_payload(
                exc.payload,
                default_status=AgentRunStatus.FAILED,
                error=str(exc),
            )
        except asyncio.CancelledError:
            agent_run_broker.forget(req.run_id)
            raise
        finally:
            agent_run_broker.forget(req.run_id)

        return _result_from_payload(payload, default_status=AgentRunStatus.COMPLETED)

    async def cancel(self, run_id: str) -> None:
        """发 agent.cancel，并让本地等待立刻以 cancelled 结束。"""
        device_id = agent_run_broker.device_for(run_id)
        if device_id is None:
            return
        try:
            await device_registry.send(
                device_id,
                make_envelope(
                    MessageType.AGENT_CANCEL,
                    device_id=device_id,
                    payload={"run_id": run_id},
                ),
            )
        except Exception as exc:  # noqa: BLE001 - 设备掉线时取消也只能尽力而为
            logger.warning("下发 agent.cancel 失败：run=%s（%s）", run_id, exc)
        agent_run_broker.cancel_local(run_id)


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
    )


# 全进程单例：WebSocket 网关（云端）与 HostAdapter 都往这里取
agent_run_broker = AgentRunBroker()
