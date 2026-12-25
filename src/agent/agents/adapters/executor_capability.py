"""本机能力适配器：把执行器已经实现的系统级能力当成一个 Agent 用。

为什么需要它（这是 B 方案的核心）：
    agents 模式下，规划器只能把能力派给「CLI 型 Agent」。于是「查一下磁盘」这种
    毫秒级的系统查询被派给了 hermes，后者要加载技能、起工具、跑多轮模型推理，
    实测 7 分 47 秒才回一句清理建议。
    而执行器里 `disk.usage` / `system.info` 本来就是现成的、带沙箱和参数校验的实现，
    只是 agents 模式没有一条通往它的路。这个适配器补的就是这条路：
    云端 → WebSocket → 执行器 `execute()` → 结果原样回来。

和 host 适配器的区别：
    host 适配器拉起的是「另一个 AI CLI」（claude / codex），慢但能思考；
    本适配器调用的是「一个确定性函数」，快且结果可验证。
    所以规划器该把「读系统状态」这类子任务派给它，把「分析/改代码」留给 CLI。

安全边界：
    执行器侧仍在沙箱里跑（shell.run 的允许列表、路径白名单都在执行器里），
    这里只负责下发，不做任何放宽。
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Callable
from typing import Any

from agent.agents.base import AgentAdapter, AgentRequest, AgentResult
from agent.agents.registry import AgentRecord
from agent.core.logging import get_logger
from agent.core.utils import new_id
from agent.schemas.enums import AgentRunStatus, MessageType
from agent.schemas.messages import WsEnvelope
from agent.services.registry import registry

logger = get_logger(__name__)

# 注册表能力名 → 执行器能力名。
# 两个命名空间不一样（注册表用下划线、执行器用点号），映射集中放在这里，
# 加一个本机能力只需要改这张表 + capability.py 里的标签。
CAPABILITY_MAP: dict[str, str] = {
    "system_info": "system.info",
    "disk_usage": "disk.usage",
    "process_list": "process.list",
    "git_status": "git.status",
}


class ExecutorCapabilityAdapter(AgentAdapter):
    """通过在线执行器调用本机能力（不走 CLI、不起子进程）。"""

    def __init__(self, record: AgentRecord) -> None:
        """保存注册记录；真正的设备在 run 时才选（执行器可能换机器重连）。"""
        self.record = record
        self.device_id = str(record.config.get("device_id") or "")
        self._confirmed_stopped: OrderedDict[str, None] = OrderedDict()

    def _mark_stopped(self, run_id: str) -> None:
        """记录一次能力调用已收到执行器终态结果。"""
        self._confirmed_stopped[run_id] = None
        self._confirmed_stopped.move_to_end(run_id)
        if len(self._confirmed_stopped) > 10_000:
            self._confirmed_stopped.popitem(last=False)

    async def health(self) -> dict[str, Any]:
        """在线执行器数量就是健康度：没有执行器等于这项能力不可用。"""
        online = [conn.device_id for conn in registry.list()]
        return {
            "ok": bool(online),
            "status": "online" if online else "offline",
            "detail": f"在线执行器 {len(online)} 台",
            "devices": online,
        }

    def _parameters(self, req: AgentRequest) -> dict[str, Any]:
        """把子任务上下文翻译成能力参数。

        规划器现在不产出结构化参数（子任务只有描述），所以这里按能力给保守默认值：
            disk.usage   → 工作目录，没有就 /
            git.status   → 必须是工作目录，缺了就返回空（下游会给出明确错误）
            system.info / process.list → 无参数
        显式传入的 context["parameters"] 优先，留给以后规划器补参数。
        """
        explicit = req.context.get("parameters")
        if isinstance(explicit, dict) and explicit:
            return explicit

        if req.capability == "disk_usage":
            # 磁盘查询一律看根分区，**不要**用 working_directory：
            # 那是「在哪个目录干活」的语义，被规划器拿来当分区路径时，
            # 会得到「/分区的总容量」这种值，直接被沙箱拒掉（真机上踩过）。
            return {"path": "/"}
        if req.capability == "git_status":
            return {"path": req.working_directory} if req.working_directory else {}
        return {}

    async def run(
        self,
        req: AgentRequest,
        on_event: Callable[[str, str], None] | None = None,
    ) -> AgentResult:
        """下发一次能力调用并等结果。任何异常都转成 AgentResult。"""
        self._confirmed_stopped.pop(req.run_id, None)
        executor_capability = CAPABILITY_MAP.get(req.capability)
        if executor_capability is None:
            self._mark_stopped(req.run_id)
            return AgentResult(
                status=AgentRunStatus.FAILED,
                output="",
                error=(
                    f"本机能力适配器不支持 capability={req.capability}"
                    f"（支持：{', '.join(CAPABILITY_MAP)}）"
                ),
                cancel_confirmed=True,
                meta={"stopped": True, "cancel_confirmed": True},
            )

        device = (
            registry.get(self.device_id)
            if self.device_id
            else registry.find_for({executor_capability})
        )
        if device is None:
            self._mark_stopped(req.run_id)
            return AgentResult(
                status=AgentRunStatus.FAILED,
                output="",
                error=(
                    "没有在线的本机执行器：先在 Mac 上跑 `xiaoxiao-executor`"
                    "（或 `xiaoxiao up`）再试"
                ),
                cancel_confirmed=True,
                meta={"stopped": True, "cancel_confirmed": True},
            )

        seq = 1  # 一次运行只有一个能力调用；task_id 用 run_id，不会和方案步骤撞号
        future = registry.expect_result(req.run_id, seq, device.device_id)

        def _record_remote_completion(
            completed: asyncio.Future[dict[str, Any]],
        ) -> None:
            """迟到结果也能补上停止证明；断线异常不能当成完成。"""
            if completed.cancelled():
                return
            try:
                completed.result()
            except Exception:
                return
            self._mark_stopped(req.run_id)

        future.add_done_callback(_record_remote_completion)
        envelope = WsEnvelope(
            type=MessageType.CAPABILITY_EXECUTE.value,
            device_id=device.device_id,
            task_id=req.run_id,
            payload={
                "seq": seq,
                "capability": executor_capability,
                "parameters": self._parameters(req),
                "idempotency_key": new_id("capcap"),
                "timeout_seconds": req.timeout_seconds,
            },
        )

        if on_event is not None:
            on_event("info", f"调用本机能力 {executor_capability}")

        try:
            await registry.send(device.device_id, envelope)
        except Exception as exc:  # noqa: BLE001 - 连接已断
            registry.fail_result(
                req.run_id, seq, f"下发失败：{exc}", device_id=device.device_id
            )
            return AgentResult(
                status=AgentRunStatus.FAILED,
                output="",
                error=f"下发失败：{exc}",
                cancel_confirmed=False,
                meta={"stopped": False, "cancel_confirmed": False},
            )

        try:
            # shield 保留 Future：超时后执行器仍可能回结果，届时可补上停止证明。
            raw = await asyncio.wait_for(
                asyncio.shield(future), timeout=req.timeout_seconds
            )
        except asyncio.TimeoutError:
            return AgentResult(
                status=AgentRunStatus.TIMEOUT,
                output="",
                error=f"本机能力执行超时（>{req.timeout_seconds}s）",
                cancel_confirmed=False,
                meta={"stopped": False, "cancel_confirmed": False},
            )
        except Exception as exc:  # noqa: BLE001 - 设备掉线
            return AgentResult(
                status=AgentRunStatus.FAILED,
                output="",
                error=f"执行失败：{exc}",
                cancel_confirmed=False,
                meta={"stopped": False, "cancel_confirmed": False},
            )

        ok = bool(raw.get("ok"))
        stdout = str(raw.get("stdout") or "")
        stderr = str(raw.get("stderr") or "")
        self._mark_stopped(req.run_id)
        return AgentResult(
            status=AgentRunStatus.COMPLETED if ok else AgentRunStatus.FAILED,
            output=stdout if ok else (stderr or stdout),
            error=None if ok else (stderr or "执行失败（没拿到输出）"),
            exit_code=int(raw.get("exit_code") or 0),
            meta={
                "duration_ms": raw.get("duration_ms"),
                "capability": executor_capability,
                "stopped": True,
                "cancel_confirmed": True,
            },
            cancel_confirmed=True,
        )

    async def cancel(self, run_id: str) -> bool:
        """能力调用不可硬中断；保留等待器，等执行器返回终态后再确认停止。"""
        confirmed = await self.stopped(run_id)
        if not confirmed:
            logger.info(
                "本机能力运行 %s 尚未返回终态；保留结果等待器，不伪造停止确认",
                run_id,
            )
        return confirmed

    async def stopped(self, run_id: str) -> bool:
        """只有收到执行器终态结果，才确认本机能力调用已结束。"""
        return run_id in self._confirmed_stopped
