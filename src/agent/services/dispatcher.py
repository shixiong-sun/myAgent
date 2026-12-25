"""调度器：把「已批准的任务」下发到本地执行器，等结果，验证，汇报。

核心安全逻辑（改这里之前先想清楚）：
    下发前必须拿到「有效授权」= task_approvals 里一条 decision=approve
    且 plan_hash 与 tasks.plan_hash 完全一致的记录。
    拿不到就直接判失败，绝不「先跑起来再说」。
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent.agents.adapters import build_adapter
from agent.agents.base import AgentAdapter, AgentRequest, AgentResult
from agent.agents.capability import allows_bash, allows_writes
from agent.agents.registry import AgentRecord, agent_registry
from agent.config.settings import Settings, get_settings
from agent.core.logging import bind_context, get_logger
from agent.core.utils import truncate, utcnow
from agent.db.models import AgentRun, Subtask, Task
from agent.db.session import get_session_factory
from agent.schemas.enums import (
    AgentRunStatus,
    MessageType,
    StateTransitionError,
    StepStatus,
    SubtaskStatus,
    TaskStatus,
)
from agent.schemas.messages import TaskCancelPayload, TaskExecutePayload, WsEnvelope
from agent.schemas.task import ExecutionPlan
from agent.services.monitor import task_event_bus, watchdog
from agent.services.notifier import notify_task_finished
from agent.services.result_service import (
    aggregate,
    blocking_delivery_failure_reason,
    suspicious_output_reason,
)
from agent.services.scheduler import (
    blocked_subtasks,
    free_slots,
    ready_subtasks,
)
from agent.services.task_service import TaskService
from agent.services.verifier import verify_agent_result
from agent.workflow.report import generate_report
from agent.workflow.router import CAPABILITY_FALLBACKS, pick_agent

logger = get_logger(__name__)

# 保存后台任务的强引用，否则事件循环可能在任务跑完前把它回收掉
_background_tasks: set[asyncio.Task[Any]] = set()

# 运行超时/传输失败才值得重试；业务失败（退出码非 0）重跑也是白跑
_TRANSPORT_ERROR_MARKERS = ("传输", "连接", "断线", "网络")

# AgentRunStatus → 子任务终态
_SUBTASK_FINAL_STATUS: dict[AgentRunStatus, SubtaskStatus] = {
    AgentRunStatus.COMPLETED: SubtaskStatus.COMPLETED,
    AgentRunStatus.FAILED: SubtaskStatus.FAILED,
    AgentRunStatus.TIMEOUT: SubtaskStatus.TIMEOUT,
    AgentRunStatus.CANCELLED: SubtaskStatus.CANCELLED,
}

# 调度循环认为「不必再等」的子任务状态（blocked 可能因审批/上游恢复重新开跑，
# 但在当前这一轮调度里它已经不会再产生运行，所以可以先收口）
_SETTLED_SUBTASK_STATUSES = {
    SubtaskStatus.COMPLETED.value,
    SubtaskStatus.FAILED.value,
    SubtaskStatus.TIMEOUT.value,
    SubtaskStatus.CANCELLED.value,
    SubtaskStatus.BLOCKED.value,
}

# 事件里带的结果预览长度：够看清「干成了什么」，又不至于把通知刷成小作文
_RESULT_PREVIEW_LIMIT = 180


def _as_aware(value: datetime) -> datetime:
    """把可能 naive 的时间（SQLite 读出来没有时区）补上 UTC，便于比较。"""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _result_preview(output: str, limit: int = _RESULT_PREVIEW_LIMIT) -> str:
    """把 Agent 输出压成一句能进通知/事件流的话。

    为什么必须压：Agent 的输出可能几万字符（diff、测试日志），
    原样塞进 SSE 事件会把手机通知撑爆，也会让事件流变成日志搬运工。
    这里只保留开头、折叠连续空白，让「推送」保持可读。
    """
    text = " ".join((output or "").split())
    if len(text) <= limit:
        return text
    return text[:limit] + "…"


# 任务级终态
_TASK_TERMINAL_STATUSES = {
    TaskStatus.SUCCEEDED.value,
    TaskStatus.PARTIAL.value,
    TaskStatus.FAILED.value,
    TaskStatus.REJECTED.value,
    TaskStatus.CANCELLED.value,
}


def derive_permissions(
    capability: str,
    requires_approval: bool,
    approved: bool,
    *,
    served_capability: str | None = None,
    ceiling_writes: bool = True,
    ceiling_bash: bool = True,
) -> tuple[bool, bool]:
    """把能力 + 审批状态 + Agent 权限上限翻译成 ``(allow_writes, allow_bash)``。

    三层叠加，任何一层说不行就是不行：
        1. 子任务能力（code_edit 可写、code_testing 可跑命令……）；
        2. **实际服务能力** served_capability：降级到 general_task 时权限按
           general_task 算，不能沿用 code_edit 的权限（这是之前的越权漏洞）；
        3. Agent 自身的 permission_ceiling：最后一刀，防未来新增 Agent 时又漏。

    审批状态不参与权限授予。自动执行只取消人工等待，不会扩大能力权限；
    实际服务能力与 Agent permission_ceiling 始终是硬边界。
    """
    served = served_capability or capability
    # 审批从不授予额外能力；权限只由请求能力、实际服务能力和 Agent 上限决定。
    writes = allows_writes(capability) and allows_writes(served)
    bash = allows_bash(capability) and allows_bash(served)
    return (writes and ceiling_writes, bash and ceiling_bash)


@dataclass
class _ActiveRun:
    """调度器内存里的一次活动运行（用于取消与并发计数）。"""

    subtask_id: str
    run_id: str
    adapter: AgentAdapter
    # 当前这次运行由哪个 Agent 承接（重试可能换人，用于审计切换）
    agent_id: str = ""
    # 这次运行实际按哪个能力接的活（降级后不是子任务的原始能力）；
    # 权限必须按它算，否则「降级」会顺手把写权限扩出去。
    served_capability: str = ""
    task: asyncio.Task[None] | None = None
    # 子任务超时看门狗：运行结束必须取消，否则会一直挂着轮询数据库
    watchdog: asyncio.Task[None] | None = None
    started: bool = False
    ever_started: bool = False
    cancel_requested: bool = False


# task_id → subtask_id → 活动运行；进程内即可，重启由恢复流程收尾（B5）
_active_runs: dict[str, dict[str, _ActiveRun]] = {}
_cancel_requested_tasks: set[str] = set()
_cancel_last_attempts: dict[str, float] = {}
_cancel_locks: dict[str, asyncio.Lock] = {}


class TaskDispatcher:
    """任务下发与执行监控。一个进程一个实例。"""

    def __init__(self) -> None:
        """V1 不排队：每个任务一个协程，靠 Future 表串行等待步骤结果。

        并发安全**不靠这把锁**（进程内的锁在多 worker / 多实例下无效），
        而是靠数据库的条件更新抢占：TaskService.claim_for_dispatch()。
        """

    # ------------------------------------------------------------ 对外入口
    def spawn(self, task_id: str) -> None:
        """在后台启动一次下发（API 里不能 await，否则请求会挂住几十秒）。"""
        background = asyncio.create_task(self.dispatch(task_id), name=f"dispatch-{task_id}")
        _background_tasks.add(background)
        background.add_done_callback(_background_tasks.discard)

    async def dispatch(self, task_id: str) -> None:
        """下发并等结果。任何异常都会把任务标成 failed，不让它卡在 running。"""
        from agent.services.registry import registry
        from agent.services.task_service import TaskService
        from agent.services.verifier import verify_plan

        settings = get_settings()
        session_factory = get_session_factory()
        async with session_factory() as session:
            service = TaskService(session)
            task = await service.get_task(task_id)
            if task is None:
                logger.error("下发失败：任务 %s 不存在", task_id)
                return

            # ---- 1. 授权校验（核心）----
            approval = await service.get_valid_approval(task)
            if approval is None:
                await service.add_log(
                    task_id, "没有有效的用户审批记录，拒绝执行", level="error"
                )
                # 只有在「已批准/执行中」状态下才需要把它标死；
                # 待审批状态下什么都不做（状态机也不允许 awaiting_approval → failed）
                if task.status in {TaskStatus.APPROVED.value, TaskStatus.RUNNING.value}:
                    await service.finish(
                        task, TaskStatus.FAILED, error="没有有效的用户审批记录，拒绝执行"
                    )
                return

            # ---- 2. 原子抢占（并发 + 重复下发都靠它挡）----
            # 只有「把 approved 条件更新成 running」成功的那一条路径能继续执行。
            # 同一任务的两个 dispatch 同时进来时，第二个 rowcount=0，直接退出。
            claimed_dispatch = False
            try:
                if task.status == TaskStatus.RUNNING.value:
                    logger.warning("任务 %s 已在运行，忽略重复下发", task_id)
                    return
                if task.status != TaskStatus.APPROVED.value:
                    await service.add_log(task_id, f"状态 {task.status} 不允许下发", level="error")
                    return
                if not await service.claim_for_dispatch(task):
                    logger.warning("任务 %s 抢占失败（已被其它调度路径接管），本次不下发", task_id)
                    return
                # 只有成功取得数据库调度权的调用方才拥有 task 级 registry 状态；
                # 重复入口即使看到 RUNNING 并退出，也不能清理真正执行者的结果等待器。
                claimed_dispatch = True

                plan = ExecutionPlan.model_validate(task.plan)
                # 用数据库里的步骤行（带 idempotency_key / 参数），而不是方案里的 PlanStep
                db_steps = await service.steps_of(task.id)
                if not db_steps:
                    await service.finish(task, TaskStatus.FAILED, error="任务没有可执行的步骤")
                    return
                needed = {step.capability for step in db_steps}
                device = registry.find_for(needed)
                if device is None:
                    await service.finish(
                        task,
                        TaskStatus.FAILED,
                        error=f"没有在线设备能执行所需能力：{sorted(needed)}",
                    )
                    return

                task.device_id = device.device_id
                await session.commit()
                await service.add_log(task_id, f"已下发到设备 {device.device_id}", device_id=device.device_id)

                # ---- 3. 逐步执行 ----
                results: list[dict[str, Any]] = []
                for step in db_steps:
                    result = await self._run_step(service, task, device, approval, step, settings)
                    results.append(result)
                    if not result["ok"]:
                        # V1 策略：某步失败就停止后续步骤，避免在错误前提上继续操作
                        await service.add_log(
                            task_id,
                            f"第 {step.seq} 步失败，停止后续步骤",
                            level="warning",
                            step_seq=step.seq,
                        )
                        break

                # ---- 4. 验证 ----
                await service.transition(task, TaskStatus.VERIFYING)
                outcome = verify_plan(results)
                report = await generate_report(
                    user_input=task.user_input,
                    plan=plan.model_dump(mode="json"),
                    steps=results,
                    verification=outcome.to_text(),
                )

                # ---- 5. 收尾 ----
                await service.finish(task, outcome.status, report=report)
                await service.add_message(
                    task.conversation_id, "assistant", report, {"task_id": task.id, "kind": "report"}
                )
                logger.info("任务 %s 结束：%s", task_id, outcome.status.value)
                # 主动推送：任务跑完给用户一条通知（失败只记日志，不影响收尾）
                await notify_task_finished(task)
            except Exception as exc:  # noqa: BLE001 - 兜底：任务绝不能卡在 running
                logger.exception("任务 %s 下发过程中异常", task_id)
                try:
                    await service.finish(task, TaskStatus.FAILED, error=f"下发异常：{exc}")
                    await notify_task_finished(task)
                except Exception:  # noqa: BLE001 - 状态可能已迁移，忽略
                    logger.error("兜底标记失败，任务 %s 需人工检查", task_id)
            finally:
                if claimed_dispatch:
                    registry.clear_task(task_id)

    async def _run_step(
        self,
        service: Any,
        task: Any,
        device: Any,
        approval: Any,
        step: Any,
        settings: Any,
    ) -> dict[str, Any]:
        """下发单步并等结果；超时/断线会按 step_max_retries 重试。

        为什么可以放心重试：
            重试**复用同一个幂等键**，执行器侧有落盘的幂等缓存（idempotency.py），
            真跑过的步骤会把旧结果回给你，不会让同一操作动手两次。
            业务失败（命令退出码非 0）不重试 —— 那不是网络问题，重跑也是白跑。
        """
        attempts = max(1, int(settings.step_max_retries) + 1)
        last_result: dict[str, Any] | None = None

        for attempt in range(1, attempts + 1):
            result, retryable = await self._attempt_step(service, task, device, approval, step, settings)
            if not retryable:
                return result
            last_result = result
            if attempt < attempts:
                await service.add_log(
                    task.id,
                    f"第 {step.seq} 步{result['error']}；{min(2 ** attempt, 8)} 秒后第 {attempt + 1} 次重试"
                    "（幂等键不变，执行器会复用已跑过的结果）",
                    level="warning",
                    step_seq=step.seq,
                    device_id=device.device_id,
                )
                await asyncio.sleep(min(2 ** attempt, 8))

        return last_result if last_result is not None else {
            "seq": step.seq,
            "title": step.title,
            "capability": step.capability,
            "status": StepStatus.FAILED.value,
            "ok": False,
            "exit_code": -1,
            "output": "",
            "error": "步骤没有产生任何结果",
            "duration_ms": 0,
        }

    async def _attempt_step(
        self,
        service: Any,
        task: Any,
        device: Any,
        approval: Any,
        step: Any,
        settings: Any,
    ) -> tuple[dict[str, Any], bool]:
        """执行一次下发尝试。

        Returns:
            (结果 dict, 是否值得重试)。只有「下发失败 / 超时 / 连接异常」才值得重试。
        """
        from agent.services.registry import registry

        # 先登记等待器再发送，避免「执行器回得太快」导致的丢消息竞态
        future = registry.expect_result(task.id, step.seq, device.device_id)
        payload = TaskExecutePayload(
            approval_id=approval.id,
            plan_hash=task.plan_hash,
            idempotency_key=step.idempotency_key or f"{task.id}:{step.seq}",
            seq=step.seq,
            capability=step.capability,
            parameters=step.parameters or {},
            timeout_seconds=settings.task_timeout_seconds,
        )
        envelope = WsEnvelope(
            type=MessageType.TASK_EXECUTE.value,
            device_id=device.device_id,
            task_id=task.id,
            payload=payload.model_dump(mode="json"),
        )

        await service.on_step_started(task.id, step.seq)
        try:
            await registry.send(device.device_id, envelope)
        except Exception as exc:  # noqa: BLE001 - 设备掉线
            registry.fail_result(task.id, step.seq, f"下发失败：{exc}", device_id=device.device_id)
            await service.on_step_finished(
                task.id, step.seq, False, -1, "", f"下发失败：{exc}", 0
            )
            return self._result(step, False, -1, "", f"下发失败：{exc}", 0), True

        timeout = settings.task_timeout_seconds
        try:
            raw = await asyncio.wait_for(future, timeout=timeout)
        except asyncio.TimeoutError:
            await service.on_step_finished(
                task.id, step.seq, False, -1, "", f"执行超时（>{timeout}s）", 0
            )
            return self._result(step, False, -1, "", f"执行超时（>{timeout}s）", 0), True
        except Exception as exc:  # noqa: BLE001 - 设备断线等
            await service.on_step_finished(task.id, step.seq, False, -1, "", str(exc), 0)
            return self._result(step, False, -1, "", str(exc), 0), True

        ok = bool(raw.get("ok"))
        stdout = str(raw.get("stdout", ""))
        stderr = str(raw.get("stderr", ""))
        exit_code = int(raw.get("exit_code", 0))
        duration_ms = int(raw.get("duration_ms", 0))

        await service.on_step_finished(
            task.id, step.seq, ok, exit_code, stdout, stderr, duration_ms,
            evidence=raw.get("evidence") or [],
        )
        await service.add_log(
            task.id,
            f"第 {step.seq} 步{'成功' if ok else '失败'}（{step.capability}，{duration_ms}ms）",
            level="info" if ok else "error",
            step_seq=step.seq,
            device_id=device.device_id,
        )
        # 执行器真的跑完了：无论是成功还是命令失败，都不重试
        return self._result(step, ok, exit_code, stdout, stderr, duration_ms), False

    @staticmethod
    def _result(
        step: Any, ok: bool, exit_code: int, stdout: str, stderr: str, duration_ms: int
    ) -> dict[str, Any]:
        """统一的结果 dict（验证器与汇报都吃这个结构）。"""
        return {
            "seq": step.seq,
            "title": step.title,
            "capability": step.capability,
            "status": StepStatus.DONE.value if ok else StepStatus.FAILED.value,
            "ok": ok,
            "exit_code": exit_code,
            "output": stdout,
            "error": stderr,
            "duration_ms": duration_ms,
        }

    # ---------------------------------------------------------------- 取消
    async def cancel(self, task_id: str) -> str:
        """取消任务：能通知执行器就通知，然后落 CANCELLED。"""
        from agent.services.registry import registry
        from agent.services.task_service import TaskService

        session_factory = get_session_factory()
        async with session_factory() as session:
            service = TaskService(session)
            task = await service.get_task(task_id)
            if task is None:
                return "任务不存在"

            if task.device_id and registry.get(task.device_id) is not None:
                try:
                    await registry.send(
                        task.device_id,
                        WsEnvelope(
                            type=MessageType.TASK_CANCEL.value,
                            device_id=task.device_id,
                            task_id=task_id,
                            payload=TaskCancelPayload(reason="用户取消").model_dump(mode="json"),
                        ),
                    )
                except Exception as exc:  # noqa: BLE001 - 通知失败也要继续取消
                    logger.warning("取消通知发送失败：%s", exc)

            try:
                await service.finish(task, TaskStatus.CANCELLED, error="用户取消")
            except Exception as exc:  # noqa: BLE001 - 已是终态
                return f"取消失败：{exc}"
            registry.clear_task(task_id)
            return "已取消"

    # ================================================================
    # agents 模式：子任务 DAG 调度（旧 dispatch_task 一行不动）
    # ================================================================
    def spawn_cancel_recovery(self, task_id: str) -> None:
        """在后台恢复一个云端重启前已进入 cancelling 的任务。"""
        background = asyncio.create_task(
            self.recover_cancelling_task(task_id), name=f"cancel-recovery-{task_id}"
        )
        _background_tasks.add(background)

        def _done(completed: asyncio.Task[None]) -> None:
            _background_tasks.discard(completed)
            from agent.services.task_reconciler import task_reconciler

            task_reconciler.clear_inflight(task_id)

        background.add_done_callback(_done)

    async def recover_cancelling_task(self, task_id: str) -> None:
        """从持久化 AgentRun + Agent.config.device_id 恢复取消路由并等待 Host ACK。"""
        from agent.agents.adapters.host import agent_run_broker  # noqa: I001
        from agent.db.models import Agent
        from agent.schemas.messages import AgentCancelPayload
        from agent.services.registry import registry as device_registry, make_envelope
        session_factory = get_session_factory()
        async with session_factory() as session:
            service = TaskService(session)
            task = await service.get_task(task_id)
            if task is None or task.status != TaskStatus.CANCELLING.value:
                return
            unresolved_runs = await service.runs_requiring_stop_confirmation(task_id)
            routes: list[tuple[str, str]] = []
            for run in unresolved_runs:
                if agent_run_broker.was_confirmed_stopped(run.id):
                    continue
                # 实际执行设备在 HostAdapter 下发前写入 AgentRun.meta；
                # 静态 Agent.config.device_id 可能为空（代表任意在线 Host），只能作旧数据回退。
                device_id = str((run.meta or {}).get("device_id") or "")
                if not device_id:
                    agent = await session.get(Agent, run.agent_id)
                    device_id = (
                        str((agent.config or {}).get("device_id") or "") if agent else ""
                    )
                if not device_id:
                    logger.warning("无法恢复取消路由：AgentRun 缺少执行设备：run=%s", run.id)
                    # 每个 open run 都必须有独立的停止确认；缺路由不能从聚合结果中消失。
                    routes.append((run.id, ""))
                    continue
                routes.append((run.id, device_id))

        settings = get_settings()
        timeout = max(1, settings.cancel_ack_timeout_seconds)
        # ACK 等待可能跨越多个 run；持续续租，避免恢复任务尚在等回执时
        # 租约过期并被另一云端实例重复接管。
        heartbeat_interval = max(
            1.0, min(10.0, max(30, settings.task_reconcile_stale_seconds * 2) / 3)
        )

        async def _await_ack_with_lease(ack: asyncio.Future[bool]) -> bool:
            deadline = asyncio.get_running_loop().time() + timeout
            while True:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    raise asyncio.TimeoutError
                try:
                    return await asyncio.wait_for(
                        asyncio.shield(ack), timeout=min(remaining, heartbeat_interval)
                    )
                except asyncio.TimeoutError:
                    if asyncio.get_running_loop().time() >= deadline:
                        raise
                    async with get_session_factory()() as heartbeat_session:
                        if not await TaskService(heartbeat_session).heartbeat(task_id):
                            logger.warning("取消恢复任务 %s 已失去租约，停止本轮 ACK 等待", task_id)
                            return False

        confirmations: list[bool] = []
        for run_id, device_id in routes:
            if not device_id:
                confirmations.append(False)
                continue
            connection = device_registry.get(device_id)
            if connection is None:
                confirmations.append(False)
                continue
            ack = agent_run_broker.restore_cancel_route(run_id, device_id)
            if ack is None:
                confirmations.append(False)
                continue
            try:
                await device_registry.send(
                    device_id,
                    make_envelope(
                        MessageType.AGENT_CANCEL,
                        device_id=device_id,
                        payload=AgentCancelPayload(run_id=run_id).model_dump(mode="json"),
                    ),
                )
                stopped = await _await_ack_with_lease(ack)
                confirmations.append(stopped is True)
            except asyncio.TimeoutError:
                logger.warning("重启恢复取消回执超时：task=%s run=%s", task_id, run_id)
                confirmations.append(False)
            except Exception:
                logger.exception("重启恢复取消失败：task=%s run=%s", task_id, run_id)
                confirmations.append(False)

        # 不在线、无路由、超时或 stopped=false 都保留 cancelling；下一轮继续重试。
        if not all(confirmations):
            logger.warning("任务 %s 仍有 Agent 未确认停止，保持 cancelling", task_id)
            return
        await self.cancel_task(task_id)

    async def recover_persisted_host_results(
        self,
        task_id: str,
        *,
        session_factory: async_sessionmaker[AsyncSession] | None = None,
    ) -> int:
        """云端重启后先结算已持久化的终态结果，再决定哪些子任务需要重跑。

        Host 结果可能已提交并 ACK，但云端在 Broker/Future 收口前重启。
        这种情况下 AgentRun 已是终态、Subtask 仍是 running；若直接
        requeue_interrupted，会把已完成的工作重新执行。这里复用正常的
        _finalize_subtask 路径，仍执行 P6 交付验证，不绕过结果验收。
        """
        factory = session_factory or get_session_factory()
        recoveries: list[tuple[str, AgentResult]] = []
        unconfirmed_host_stops: list[str] = []
        terminal_statuses = {status.value for status in _SUBTASK_FINAL_STATUS}

        async with factory() as session:
            service = TaskService(session)
            task = await service.get_task(task_id)
            if task is None or task.status not in {
                TaskStatus.RUNNING.value,
                TaskStatus.AGGREGATING.value,
            }:
                return 0

            for subtask in await service.list_subtasks(task_id):
                if subtask.status != SubtaskStatus.RUNNING.value:
                    continue
                run = await session.scalar(
                    select(AgentRun)
                    .where(AgentRun.subtask_id == subtask.id)
                    .order_by(AgentRun.attempt.desc())
                    .limit(1)
                )
                if run is None or run.status not in terminal_statuses:
                    continue

                run_meta = run.meta if isinstance(run.meta, dict) else {}
                receipt = run_meta.get("host_result_receipt")
                if isinstance(receipt, dict):
                    receipt_status = receipt.get("status")
                    if receipt_status != run.status:
                        logger.error(
                            "持久化 Host 收据与 AgentRun 状态不一致，按失败恢复：task=%s run=%s",
                            task_id,
                            run.id,
                        )
                        recovered_result = AgentResult(
                            status=AgentRunStatus.FAILED,
                            output="",
                            error="持久化 Agent 结果状态不一致，已阻止自动重执行",
                        )
                    else:
                        try:
                            result_status = AgentRunStatus(str(receipt_status))
                        except ValueError:
                            result_status = AgentRunStatus.FAILED
                        raw_meta = receipt.get("meta")
                        raw_artifacts = receipt.get("artifacts")
                        recovered_result = AgentResult(
                            status=result_status,
                            output=str(receipt.get("output") or ""),
                            error=(
                                receipt.get("error")
                                if isinstance(receipt.get("error"), str)
                                else None
                            ),
                            exit_code=receipt.get("exit_code"),
                            external_run_id=receipt.get("external_run_id"),
                            artifacts=(
                                list(raw_artifacts)
                                if isinstance(raw_artifacts, list)
                                else []
                            ),
                            meta=dict(raw_meta) if isinstance(raw_meta, dict) else {},
                            cancel_confirmed=(
                                bool(raw_meta.get("stopped"))
                                if isinstance(raw_meta, dict)
                                and isinstance(raw_meta.get("stopped"), bool)
                                else (
                                    bool(raw_meta.get("cancel_confirmed"))
                                    if isinstance(raw_meta, dict)
                                    and isinstance(raw_meta.get("cancel_confirmed"), bool)
                                    else None
                                )
                            ),
                        )
                else:
                    raw_artifacts = run_meta.get("artifacts")
                    recovered_result = AgentResult(
                        status=AgentRunStatus(run.status),
                        output=run.output or "",
                        error=run.error,
                        exit_code=run.exit_code,
                        external_run_id=run.external_run_id,
                        artifacts=(
                            list(raw_artifacts)
                            if isinstance(raw_artifacts, list)
                            else []
                        ),
                        meta=run_meta,
                        cancel_confirmed=(
                            bool(run_meta.get("stopped"))
                            if isinstance(run_meta.get("stopped"), bool)
                            else (
                                bool(run_meta.get("cancel_confirmed"))
                                if isinstance(run_meta.get("cancel_confirmed"), bool)
                                else None
                            )
                        ),
                    )
                is_host_result = isinstance(receipt, dict) or bool(
                    run_meta.get("device_id")
                )
                persisted_stop_proof = (
                    run_meta.get("stop_confirmed") is True
                    or run_meta.get("stopped") is True
                    or (
                        run_meta.get("cancel_confirmed") is True
                        and run_meta.get("stopped") is not False
                    )
                    or recovered_result.cancel_confirmed is True
                )
                if persisted_stop_proof:
                    recovered_result.cancel_confirmed = True
                    recovered_result.meta = {
                        **(recovered_result.meta or {}),
                        "cancel_confirmed": True,
                        "stopped": True,
                    }
                if is_host_result and not persisted_stop_proof:
                    unconfirmed_host_stops.append(run.id)
                    logger.error(
                        "持久化 Host 结果缺少停止证明，阻止任务重入队：task=%s run=%s",
                        task_id,
                        run.id,
                    )
                    continue

                # 保留原有的安全重试策略：只有既有规则明确允许的传输/超时失败
                # 才交给 requeue_interrupted 重跑；已完成结果绝不能重复执行。
                if self._should_retry(recovered_result, run.attempt):
                    logger.warning(
                        "持久化 Agent 结果符合既有重试条件：task=%s subtask=%s attempt=%s",
                        task_id,
                        subtask.id,
                        run.attempt,
                    )
                    continue
                recoveries.append((subtask.id, recovered_result))

            if unconfirmed_host_stops:
                if task.status in {
                    TaskStatus.RUNNING.value,
                    TaskStatus.AGGREGATING.value,
                }:
                    await service.transition(task, TaskStatus.CANCELLING)
                logger.error(
                    "云端重启后发现 %d 个 Host run 缺少停止证明；"
                    "任务转入 cancelling，等待执行器重新确认：task=%s runs=%s",
                    len(unconfirmed_host_stops),
                    task_id,
                    ",".join(unconfirmed_host_stops),
                )
                return 0

        for subtask_id, result in recoveries:
            await self._finalize_subtask(factory, subtask_id, result)
            logger.warning(
                "云端重启恢复已持久化的 Agent 结果：task=%s subtask=%s status=%s",
                task_id,
                subtask_id,
                result.status.value,
            )
        return len(recoveries)

    def spawn_orchestrated(self, task_id: str) -> None:
        """在后台启动一次多 Agent 调度（API 里不能 await，否则请求会挂住）。"""
        background = asyncio.create_task(
            self.dispatch_orchestrated(task_id), name=f"orchestrate-{task_id}"
        )
        _background_tasks.add(background)

        def _on_dispatch_done(completed: asyncio.Task[None]) -> None:
            _background_tasks.discard(completed)
            # 恢复器登记的 inflight 必须在调度协程退出后清除；
            # 否则一次未成功抢占就可能让 approved 任务永久被本进程跳过。
            from agent.services.task_reconciler import task_reconciler

            task_reconciler.clear_inflight(task_id)

        background.add_done_callback(_on_dispatch_done)

    async def dispatch_orchestrated(self, task_id: str) -> None:
        """调度一个任务的全部子任务，直到全部收尾并完成汇总。

        入口只认 approved → running 的原子抢占：重复调用、并发调用都只有一次能继续。
        """
        settings = get_settings()
        session_factory = get_session_factory()
        failure: str | None = None

        async with session_factory() as session:
            service = TaskService(session)
            task = await service.get_task(task_id)
            if task is None:
                logger.error("调度失败：任务 %s 不存在", task_id)
                return
            if task.orchestrator_mode != "agents":
                logger.warning(
                    "任务 %s 的调度模式是 %s，不走多 Agent 调度",
                    task_id,
                    task.orchestrator_mode,
                )
                return
            if not await service.claim_for_dispatch(task):
                logger.warning("任务 %s 抢占失败（已被其它调度路径接管）", task_id)
                return
            # 抢到调度权后立刻续租。若租约已被其它实例接管，当前调度器必须退出。
            if not await service.heartbeat(task_id):
                logger.warning("任务 %s 续租失败，放弃当前调度权", task_id)
                return

            subtasks = await service.list_subtasks(task_id)
            if not subtasks:
                await service.finish(
                    task, TaskStatus.FAILED, error="任务没有子任务，无法调度"
                )
                return

            logger.info("任务 %s 开始多 Agent 调度：%d 个子任务", task_id, len(subtasks))
            try:
                # 整轮调度内所有日志自动带 task_id，排障时能直接按任务过滤
                with bind_context(task_id=task_id):
                    await self._orchestrate_loop(task_id, task, service, settings)
            except Exception as exc:  # noqa: BLE001 - 兜底：任务不能卡在 running
                logger.exception("任务 %s 多 Agent 调度异常", task_id)
                failure = f"调度异常：{exc}"

        if failure is not None:
            await self._fail_task(task_id, failure)

    # ---------------------------------------------------------------- 主循环
    async def _orchestrate_loop(
        self,
        task_id: str,
        task: Task,
        service: TaskService,
        settings: Settings,
    ) -> None:
        """反复计算 ready/blocked、启动子任务、等待任意一个运行结束。"""
        while True:
            await service.session.refresh(task)
            if task.status == TaskStatus.CANCELLING.value:
                # 取消期间仍续租，并持续确认所有 Agent 的进程树已停止。
                if not await service.heartbeat(task_id):
                    logger.warning("取消中的任务 %s 已失去租约，停止当前调度循环", task_id)
                    return
                active_entries = self._active_entries(task_id)
                loop_now = asyncio.get_running_loop().time()
                last_cancel_attempt = _cancel_last_attempts.get(task_id, 0.0)
                cancel_lock = _cancel_locks.get(task_id)
                cancel_inflight = cancel_lock is not None and cancel_lock.locked()
                open_runs = await service.open_runs_of(task_id)
                all_runs_closed = not active_entries and not open_runs
                should_retry_cancel = not cancel_inflight and (
                    all_runs_closed
                    or task_id not in _cancel_requested_tasks
                    or loop_now - last_cancel_attempt >= 15.0
                )
                if should_retry_cancel:
                    await self.cancel_task(task_id)
                    active_entries = self._active_entries(task_id)
                active_tasks = [
                    entry.task for entry in active_entries if entry.task is not None
                ]
                if active_tasks:
                    await asyncio.wait(
                        active_tasks,
                        timeout=1.0,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    continue
                if active_entries:
                    await asyncio.sleep(1.0)
                    continue
                await service.session.refresh(task)
                if task.status in _TASK_TERMINAL_STATUSES:
                    return
                await asyncio.sleep(1.0)
                continue
            if task.status != TaskStatus.RUNNING.value:
                # 被取消或已被别的路径收尾，停止调度
                return
            # 每轮刷新心跳 + 续租：告诉恢复轮询器「这个任务有人推进，别接管」。
            if not await service.heartbeat(task_id):
                logger.warning("任务 %s 已失去租约，停止当前调度循环", task_id)
                return
            # 任务级总运行时长预算：防止一个卡住的任务无限占着并发名额与模型额度。
            if self._exceeded_task_runtime(task, settings):
                await self._fail_task(
                    task_id,
                    f"任务超过最长运行时长（{settings.task_max_runtime_seconds} 秒），已终止",
                )
                return

            subtasks = await service.list_subtasks(task_id)
            if all(st.status in _SETTLED_SUBTASK_STATUSES for st in subtasks):
                break

            # 1) 上游失败/超时/取消 → 下游 blocked
            by_id = {st.id: st for st in subtasks}
            for st in blocked_subtasks(subtasks):
                reason = self._blocked_reason(st, by_id)
                await service.transition_subtask(
                    st.id,
                    SubtaskStatus.BLOCKED,
                    error=reason,
                )
                task_event_bus.publish(
                    task_id,
                    "subtask_failed",
                    f"子任务「{st.title}」被阻塞：{reason}",
                    subtask_id=st.id,
                    agent_id=st.assigned_agent_id,
                )
            subtasks = await service.list_subtasks(task_id)

            # 2) 并发闸门：子任务自动放行，仍受能力权限、Agent 上限和沙箱约束。
            ready = ready_subtasks(subtasks)
            active = self._active_entries(task_id)
            slots = free_slots(len(active), settings.agent_max_parallel)
            launched = 0
            capacity_waiting = False
            for st in ready:
                if launched >= slots:
                    break
                launch_result = await self._launch_subtask(task_id, service, st)
                if launch_result is True:
                    launched += 1
                elif launch_result is None:
                    capacity_waiting = True

            active_tasks = [
                entry.task for entry in self._active_entries(task_id) if entry.task is not None
            ]
            if active_tasks:
                # Agent 可能运行数分钟；不能一直等 FIRST_COMPLETED，否则心跳会停摆，
                # 恢复器会把仍在执行的任务误判为僵尸。按陈旧阈值的 1/3 定期醒来续租。
                heartbeat_interval = max(
                    0.1,
                    min(1.0, settings.task_reconcile_stale_seconds / 3),
                )
                await asyncio.wait(
                    active_tasks,
                    timeout=heartbeat_interval,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                continue

            if capacity_waiting:
                # 其他任务可能占满全局 Agent 名额；短暂等待后重试，不把排队误判成失败。
                await asyncio.sleep(0.5)
                continue

            # 4) 没有活动运行时，先收口真正不可运行的分支。
            if await self._settle_unrunnable(task_id, service):
                continue

            subtasks = await service.list_subtasks(task_id)
            awaiting_approval = [
                st
                for st in subtasks
                if st.requires_approval
                and st.approved_at is None
                and st.status
                in {SubtaskStatus.PENDING.value, SubtaskStatus.READY.value}
            ]
            if awaiting_approval:
                await service.session.refresh(task)
                if task.status != TaskStatus.RUNNING.value:
                    return
                await service.transition(task, TaskStatus.AWAITING_APPROVAL)
                titles = "、".join(st.title for st in awaiting_approval[:5])
                task_event_bus.publish(
                    task_id,
                    "approval_required",
                    f"有 {len(awaiting_approval)} 个高风险子任务等待确认：{titles}",
                    subtask_id=awaiting_approval[0].id,
                )
                return
            break

        await self._aggregate(task, service)

    @staticmethod
    def _exceeded_task_runtime(task: Task, settings: Settings) -> bool:
        """任务是否已超过最长运行时长（0 = 不限）。"""
        limit = settings.task_max_runtime_seconds
        if limit <= 0:
            return False
        started = task.started_at or task.created_at
        if started is None:
            return False
        elapsed = (utcnow() - _as_aware(started)).total_seconds()
        return elapsed > limit

    @staticmethod
    def _blocked_reason(subtask: Subtask, by_id: dict[str, Subtask]) -> str:
        """给出「为什么 blocked」的可读原因。"""
        reasons: list[str] = []
        for dep in subtask.dependencies or []:
            row = by_id.get(dep)
            if row is None:
                reasons.append(f"{dep}（不存在）")
            else:
                reasons.append(f"{row.title}（{row.status}）")
        detail = "、".join(reasons) or "依赖未满足"
        return f"依赖的子任务未成功：{detail}"

    async def _launch_subtask(
        self, task_id: str, service: TaskService, subtask: Subtask
    ) -> bool | None:
        """选 Agent、原子创建 run，并把运行交给后台协程。"""
        if task_id in _cancel_requested_tasks:
            return False
        picked = await pick_agent(agent_registry, subtask.capability)
        if picked is None:
            fallback_capabilities = {
                subtask.capability,
                *CAPABILITY_FALLBACKS.get(subtask.capability, []),
            }
            if agent_registry.has_eligible_candidate(fallback_capabilities):
                # 有合适的 Agent，但并发名额暂满；保留子任务，等其他任务释放名额。
                logger.info(
                    "子任务 %s 暂无空闲 Agent 名额，保留待调度状态：capability=%s",
                    subtask.id,
                    subtask.capability,
                )
                return None
            base_error = f"无可用 Agent 能处理 capability={subtask.capability}"
            # 能区分「只是没人有能力」和「Host Agent 在、但本机执行器没上线」：
            # 后者给出可操作的中文提示，用户才知道要去 Mac 上启动 xiaoxiao-executor。
            reason = agent_registry.last_unavailable_reason(subtask.capability)
            error = f"{base_error}：{reason}" if reason else base_error
            await service.transition_subtask(
                subtask.id, SubtaskStatus.FAILED, error=error
            )
            # 事件落库由 publish 统一负责（见 services/event_store.py），不要再写一遍 add_log
            task_event_bus.publish(
                task_id,
                "subtask_failed",
                f"子任务「{subtask.title}」失败：{error}",
                subtask_id=subtask.id,
            )
            logger.warning("子任务 %s 失败：%s", subtask.id, error)
            return False

        agent = picked.agent

        # 不因能力降级弹出人工审批；权限仍按实际服务能力与 Agent 上限取交集。

        try:
            adapter = build_adapter(agent)
        except Exception as exc:  # noqa: BLE001 - 配置错误只影响这个子任务
            await agent_registry.release_slot(agent.id)
            error = f"构造 Agent 适配器失败：{exc}"
            await service.transition_subtask(
                subtask.id, SubtaskStatus.FAILED, error=error
            )
            task_event_bus.publish(
                task_id,
                "subtask_failed",
                f"子任务「{subtask.title}」失败：{error}",
                subtask_id=subtask.id,
                agent_id=agent.id,
            )
            logger.warning("子任务 %s %s", subtask.id, error)
            return False

        try:
            if subtask.status == SubtaskStatus.PENDING.value:
                await service.transition_subtask(subtask.id, SubtaskStatus.READY)
            await service.transition_subtask(subtask.id, SubtaskStatus.ASSIGNED)
        except StateTransitionError as exc:
            await agent_registry.release_slot(agent.id)
            logger.warning("子任务 %s 启动前状态已变化：%s", subtask.id, exc)
            return False

        attempt = await service.next_attempt(subtask.id)
        run = await service.start_run(subtask.id, agent.id, attempt)
        if run is None:
            # 名额已经抢到了但没开跑，必须还回去，否则这个 Agent 会永久少一个名额
            await agent_registry.release_slot(agent.id)
            logger.warning("子任务 %s 未能创建运行记录（可能已被接管）", subtask.id)
            return False

        if picked.degraded:
            await service.add_log(
                task_id,
                f"子任务「{subtask.title}」能力降级："
                f"{picked.requested_capability} → {picked.served_capability}（Agent={agent.id}）",
                level="warning",
            )

        entry = _ActiveRun(
            subtask_id=subtask.id,
            run_id=run.id,
            adapter=adapter,
            agent_id=agent.id,
            served_capability=picked.served_capability,
        )
        run_task = asyncio.create_task(
            self._execute_run(entry, task_id, subtask.id, agent, attempt),
            name=f"agent-run-{subtask.id}-{attempt}",
        )
        entry.task = run_task
        self._register_active(task_id, entry)

        # 超时兜底：适配器自己负责超时，这里再挂一层看门狗，
        # 防止某个适配器实现卡死把整个任务拖在 running。
        settings = get_settings()
        timeout_seconds = float(
            max(1, agent.timeout_seconds + settings.run_timeout_grace_seconds)
        )
        async def _cancel_current_adapter(run_id: str) -> None:
            """看门狗只发出取消请求；停止确认由 _execute_run 统一处理。"""
            await entry.adapter.cancel(run_id)

        entry.watchdog = asyncio.create_task(
            watchdog(
                task_id,
                timeout_seconds,
                subtask_id=subtask.id,
                # 用动态入口：重试/换 Agent 后 entry.adapter 会变，
                # 看门狗必须取消「当前」适配器，而不是最初那一个
                cancel=_cancel_current_adapter,
            ),
            name=f"watchdog-{subtask.id}",
        )
        task_event_bus.publish(
            task_id,
            "subtask_started",
            f"子任务「{subtask.title}」开始执行（Agent={agent.id}，第 {attempt} 次尝试）",
            subtask_id=subtask.id,
            agent_id=agent.id,
        )

        def _on_run_done(
            _task: asyncio.Task[None],
            *,
            current: _ActiveRun = entry,
            tid: str = task_id,
        ) -> None:
            if current.watchdog is not None:
                current.watchdog.cancel()
            self._discard_active(tid, current.subtask_id)

        run_task.add_done_callback(_on_run_done)
        logger.info(
            "子任务 %s 派发：agent=%s attempt=%d capability=%s",
            subtask.id,
            agent.id,
            attempt,
            subtask.capability,
        )
        return True

    async def _settle_unrunnable(self, task_id: str, service: TaskService) -> bool:
        """把不会再产生运行的子任务收口；返回是否发生了状态变化。"""
        changed = False
        subtasks = await service.list_subtasks(task_id)
        by_id = {st.id: st for st in subtasks}
        for st in blocked_subtasks(subtasks):
            reason = self._blocked_reason(st, by_id)
            await service.transition_subtask(
                st.id, SubtaskStatus.BLOCKED, error=reason
            )
            task_event_bus.publish(
                task_id,
                "subtask_failed",
                f"子任务「{st.title}」被阻塞：{reason}",
                subtask_id=st.id,
                agent_id=st.assigned_agent_id,
            )
            changed = True

        current = await service.list_subtasks(task_id)
        approval_waiting = {
            st.id
            for st in current
            if st.requires_approval
            and st.approved_at is None
            and st.status
            in {SubtaskStatus.PENDING.value, SubtaskStatus.READY.value}
        }
        # 依赖尚待审批的子任务也必须保留，不能误收口为 BLOCKED；
        # 否则审批通过后，下游 DAG 无法恢复。
        changed_waiting = True
        while changed_waiting:
            changed_waiting = False
            for st in current:
                if st.id not in approval_waiting and any(
                    dep in approval_waiting for dep in (st.dependencies or [])
                ):
                    approval_waiting.add(st.id)
                    changed_waiting = True

        for st in current:
            if st.id in approval_waiting or st.status in _SETTLED_SUBTASK_STATUSES:
                continue
            try:
                if st.status in {
                    SubtaskStatus.PENDING.value,
                    SubtaskStatus.READY.value,
                }:
                    error = "依赖无法满足，调度结束"
                    await service.transition_subtask(
                        st.id,
                        SubtaskStatus.BLOCKED,
                        error=error,
                    )
                    task_event_bus.publish(
                        task_id,
                        "subtask_failed",
                        f"子任务「{st.title}」被阻塞：{error}",
                        subtask_id=st.id,
                        agent_id=st.assigned_agent_id,
                    )
                    changed = True
                elif st.status == SubtaskStatus.ASSIGNED.value:
                    error = "调度中断，子任务未能开始"
                    await service.transition_subtask(
                        st.id,
                        SubtaskStatus.FAILED,
                        error=error,
                    )
                    task_event_bus.publish(
                        task_id,
                        "subtask_failed",
                        f"子任务「{st.title}」失败：{error}",
                        subtask_id=st.id,
                        agent_id=st.assigned_agent_id,
                    )
                    changed = True
            except StateTransitionError as exc:
                logger.warning("子任务 %s 收口失败：%s", st.id, exc)
        return changed

    # ---------------------------------------------------------------- 单次运行
    async def _execute_run(
        self,
        entry: _ActiveRun,
        task_id: str,
        subtask_id: str,
        agent: AgentRecord,
        attempt: int,
    ) -> None:
        """执行一次子任务运行（内部处理超时、重试与重新路由）。"""
        settings = get_settings()
        session_factory = get_session_factory()
        current_agent = agent
        current_attempt = attempt
        used_agents = {agent.id}
        result = AgentResult(
            status=AgentRunStatus.FAILED, output="", error="运行没有产生结果"
        )

        try:
            while True:
                request = await self._build_agent_request(
                    task_id,
                    subtask_id,
                    entry.run_id,
                    current_agent,
                    current_attempt,
                    entry.served_capability or None,
                )
                if request is None:
                    result = AgentResult(
                        status=AgentRunStatus.FAILED,
                        output="",
                        error="任务或子任务不存在，无法构建运行指令",
                    )
                    await self._finish_run_entry(session_factory, entry.run_id, result)
                    break

                adapter = entry.adapter
                current_agent_id = current_agent.id

                def _on_agent_event(kind: str, message: str) -> None:
                    """把适配器的进度回调转发到 SSE 事件总线（同步，不阻塞）。"""
                    task_event_bus.publish(
                        task_id,
                        "run_log",
                        message,
                        subtask_id=subtask_id,
                        agent_id=current_agent_id,
                    )

                timeout = max(
                    1,
                    current_agent.timeout_seconds
                    + settings.run_timeout_grace_seconds,
                )
                async def _invoke_adapter() -> AgentResult:
                    """把启动检查放进 wait_for 的协程内部，关闭调度器与适配器间的启动竞态。"""
                    if entry.cancel_requested or task_id in _cancel_requested_tasks:
                        return AgentResult(
                            status=AgentRunStatus.CANCELLED,
                            output="",
                            error="任务取消时 Agent 尚未启动",
                            cancel_confirmed=True,
                            meta={"cancel_confirmed": True, "cancelled_before_start": True},
                        )
                    entry.started = True
                    entry.ever_started = True
                    try:
                        return await adapter.run(
                            request, on_event=_on_agent_event
                        )
                    finally:
                        entry.started = False

                try:
                    result = await asyncio.wait_for(
                        _invoke_adapter(), timeout=timeout
                    )
                except asyncio.TimeoutError:
                    cancel_confirmed = False
                    try:
                        confirmed = await adapter.cancel(entry.run_id)
                        cancel_confirmed = (
                            confirmed
                            if isinstance(confirmed, bool)
                            else await adapter.stopped(entry.run_id)
                        )
                    except Exception:
                        logger.exception("Agent 超时后的停止确认失败：run=%s", entry.run_id)
                    result = AgentResult(
                        status=AgentRunStatus.TIMEOUT,
                        output="",
                        error=f"运行超时（超过 {timeout} 秒）",
                        cancel_confirmed=cancel_confirmed,
                        meta={"cancel_confirmed": cancel_confirmed},
                    )
                except asyncio.CancelledError:
                    stop_confirmed = False
                    try:
                        stop_confirmed = await adapter.cancel(entry.run_id)
                        if not stop_confirmed:
                            stop_confirmed = await adapter.stopped(entry.run_id)
                    except Exception:
                        logger.exception(
                            "运行协程被取消后，Agent 停止确认失败：run=%s",
                            entry.run_id,
                        )
                    if stop_confirmed:
                        result = AgentResult(
                            status=AgentRunStatus.CANCELLED,
                            output="",
                            error="运行被取消",
                            cancel_confirmed=True,
                            meta={"cancel_confirmed": True, "stopped": True},
                        )
                        await self._finish_run_entry(session_factory, entry.run_id, result)
                        await self._finalize_subtask(session_factory, subtask_id, result)
                    else:
                        # 没有停止证据就保留 AgentRun/subtask 的 open 状态，交给恢复流程对账。
                        logger.error(
                            "运行协程已取消，但 Agent 进程树未确认停止；保留 open run：%s",
                            entry.run_id,
                        )
                    raise
                except Exception as exc:  # noqa: BLE001 - 适配器异常不能拖垮整轮
                    result = AgentResult(
                        status=AgentRunStatus.FAILED,
                        output="",
                        error=f"Agent 运行异常：{exc}",
                    )

                cancel_requested = (
                    entry.cancel_requested or task_id in _cancel_requested_tasks
                )
                result_meta = result.meta or {}
                stop_unconfirmed = (
                    result.cancel_confirmed is False
                    or result_meta.get("cancel_confirmed") is False
                    or result_meta.get("stopped") is False
                    or result_meta.get("process_tree_stopped") is False
                )
                needs_stop_confirmation = (
                    cancel_requested
                    or result.status in {
                        AgentRunStatus.CANCELLED,
                        AgentRunStatus.TIMEOUT,
                    }
                    or stop_unconfirmed
                )
                if needs_stop_confirmation:
                    # AgentRun/subtask 在确认执行器进程树停止前必须保持 open；
                    # 这段等待期间 _active_runs 仍保留 entry，用户可以再次发起取消。
                    stop_confirmed = result.cancel_confirmed is True
                    waited_seconds = 0
                    while not stop_confirmed:
                        if (
                            waited_seconds > 0
                            and waited_seconds % 15 == 0
                            and not cancel_requested
                        ):
                            # 单纯超时的停止请求自动重试；用户取消由主调度循环定期重试。
                            try:
                                await adapter.cancel(entry.run_id)
                            except Exception:
                                logger.exception(
                                    "自动重试停止 Agent 失败：run=%s", entry.run_id
                                )
                        try:
                            stop_confirmed = await adapter.stopped(entry.run_id)
                        except Exception:
                            stop_confirmed = False
                            if waited_seconds == 0 or waited_seconds % 30 == 0:
                                logger.exception(
                                    "等待 Agent 停止确认时检查失败：run=%s",
                                    entry.run_id,
                                )
                        if stop_confirmed:
                            break
                        if waited_seconds == 0 or waited_seconds % 30 == 0:
                            logger.error(
                                "Agent 仍未确认停止；保留 AgentRun 和子任务为 open："
                                "run=%s waited=%ss",
                                entry.run_id,
                                waited_seconds,
                            )
                        await asyncio.sleep(1.0)
                        waited_seconds += 1
                        cancel_requested = (
                            entry.cancel_requested or task_id in _cancel_requested_tasks
                        )

                    if cancel_requested:
                        result = AgentResult(
                            status=AgentRunStatus.CANCELLED,
                            output=result.output,
                            error="用户取消",
                            exit_code=result.exit_code,
                            external_run_id=result.external_run_id,
                            artifacts=list(result.artifacts or []),
                            meta={
                                **(result.meta or {}),
                                "cancel_confirmed": True,
                                "stopped": True,
                            },
                            cancel_confirmed=True,
                        )
                    else:
                        result.cancel_confirmed = True
                        result.meta = {
                            **(result.meta or {}),
                            "cancel_confirmed": True,
                            "stopped": True,
                        }

                await self._finish_run_entry(session_factory, entry.run_id, result)
                if not self._should_retry(result, current_attempt):
                    break

                # 重试：只有「没有副作用」才允许换 Agent；有 artifact 就沿用原 Agent
                next_agent = current_agent
                next_served = entry.served_capability or request.capability
                next_adapter: AgentAdapter | None = None
                picked_next = None
                if not result.artifacts:
                    picked_next = await pick_agent(
                        agent_registry, request.capability, exclude=used_agents
                    )
                if picked_next is not None:
                    next_agent = picked_next.agent
                    next_served = picked_next.served_capability
                elif not await agent_registry.claim_slot(current_agent.id):
                    # 没有别的 Agent 可换，原 Agent 也没名额：停下（宁可失败也不超并发）
                    logger.warning(
                        "子任务 %s 重试时无可用的并发名额（agent=%s）",
                        subtask_id,
                        current_agent.id,
                    )
                    break

                if picked_next is not None and next_agent.id != current_agent.id:
                    try:
                        next_adapter = build_adapter(next_agent)
                    except Exception as exc:  # noqa: BLE001 - 换不了就沿用原 Agent
                        logger.warning("重新路由构造适配器失败，沿用原 Agent：%s", exc)
                        await agent_registry.release_slot(next_agent.id)
                        next_agent = current_agent
                        next_served = entry.served_capability or request.capability
                        if not await agent_registry.claim_slot(current_agent.id):
                            break

                async with session_factory() as session:
                    new_run = await TaskService(session).start_run(
                        subtask_id, next_agent.id, current_attempt + 1
                    )
                if new_run is None:
                    await agent_registry.release_slot(next_agent.id)
                    logger.warning("子任务 %s 重试 run 创建失败", subtask_id)
                    break

                if next_adapter is None:
                    try:
                        next_adapter = build_adapter(next_agent)
                    except Exception as exc:  # noqa: BLE001
                        async with session_factory() as session:
                            await TaskService(session).finish_run(
                                new_run.id,
                                AgentResult(
                                    status=AgentRunStatus.FAILED,
                                    output="",
                                    error=f"构造适配器失败：{exc}",
                                ),
                            )
                        break

                used_agents.add(next_agent.id)
                entry.run_id = new_run.id
                entry.adapter = next_adapter
                entry.served_capability = next_served
                current_agent = next_agent
                current_attempt += 1
                logger.info(
                    "子任务 %s 第 %d 次重试：agent=%s",
                    subtask_id,
                    current_attempt,
                    next_agent.id,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 兜底：子任务必须落到终态
            logger.exception("子任务 %s 运行异常", subtask_id)
            result = AgentResult(
                status=AgentRunStatus.FAILED,
                output="",
                error=f"调度运行异常：{exc}",
            )
            with suppress(Exception):
                await self._finish_run_entry(session_factory, entry.run_id, result)

        await self._finalize_subtask(session_factory, subtask_id, result)
    async def _build_agent_request(
        self,
        task_id: str,
        subtask_id: str,
        run_id: str,
        agent: AgentRecord,
        attempt: int,
        served_capability: str | None = None,
    ) -> AgentRequest | None:
        """组装交给下游 Agent 的完整指令（含目标、子任务、上游结果）。"""
        session_factory = get_session_factory()
        async with session_factory() as session:
            service = TaskService(session)
            task = await service.get_task(task_id)
            subtask = await service.get_subtask(subtask_id)
            if task is None or subtask is None:
                return None
            goal = task.user_input
            # 任务级工作目录优先：规划器从用户话里识别出的目录（如「审查 /tmp/...」）
            # 必须传给下游 Agent，否则 claude 会在 $HOME 起跑、读不到目标文件。
            task_working_directory = task.working_directory
            title = subtask.title
            description = subtask.description or subtask.title
            capability = subtask.capability
            # 权限分两路下发：allow_writes（改文件）与 allow_bash（执行命令）。
            # 适配器把它们各自翻译成本家 CLI 的权限开关，互不替代。
            # 第三层是 Agent 自身的 permission_ceiling：降级到通用 Agent 时，
            # 权限按「实际服务的能力」算并与上限取交，不能顺带扩权。
            allow_writes, allow_bash = derive_permissions(
                capability,
                requires_approval=bool(subtask.requires_approval),
                approved=subtask.approved_at is not None,
                served_capability=served_capability,
                ceiling_writes=agent.ceiling_writes,
                ceiling_bash=agent.ceiling_bash,
            )
            upstream: list[str] = []
            for dep_id in subtask.dependencies or []:
                dep = await service.get_subtask(dep_id)
                if dep is None:
                    continue
                upstream.append(
                    f"- {dep.title}（{dep.status}）："
                    f"{truncate(dep.result or '（无输出）', 2000)}"
                )

        prompt_lines = [
            f"你是 myAgent 调度中心指派的下游 Agent（{agent.name}）。",
            f"总目标：{goal}",
            "",
            f"本次子任务：{title}",
            description,
            "",
            f"需要的能力：{capability}",
            f"这是第 {attempt} 次尝试。",
        ]
        if upstream:
            prompt_lines.extend(["", "上游子任务结果：", *upstream])
        prompt_lines.extend(
            [
                "",
                "交付要求：直接完成上述子任务，用中文简述结果；"
                "如果产生文件改动，请在输出末尾列出改动路径。",
            ]
        )

        # 优先级：任务级目录 > Agent 自身配置 > None（适配器用默认根目录）
        working_directory = task_working_directory or agent.config.get("working_directory")
        return AgentRequest(
            run_id=run_id,
            agent_id=agent.id,
            task_id=task_id,
            subtask_id=subtask_id,
            prompt="\n".join(prompt_lines),
            capability=capability,
            working_directory=str(working_directory) if working_directory else None,
            timeout_seconds=agent.timeout_seconds,
            context={
                "goal": goal,
                "upstream": upstream,
                "attempt": attempt,
                "allow_writes": allow_writes,
                "allow_bash": allow_bash,
            },
        )

    @staticmethod
    def _should_retry(result: AgentResult, attempt: int) -> bool:
        """只有超时或传输类失败值得重试；业务失败不重跑。

        远端取消失败（cancel_confirmed=False）时**绝不重试**：
        旧 Agent 进程可能还在 Mac 上跑，重试会让新旧两个 Agent 同时改同一个项目。
        这种情形只能停下并带 run_id 报给用户，让人工确认。
        """
        if result.cancel_confirmed is False:
            logger.error(
                "远端进程未确认停止，禁止重试（run 可能仍在执行）：%s", result.error
            )
            return False
        if attempt > max(0, get_settings().step_max_retries):
            return False
        if result.status is AgentRunStatus.TIMEOUT:
            return True
        if result.status is not AgentRunStatus.FAILED:
            return False
        error = result.error or ""
        return any(marker in error for marker in _TRANSPORT_ERROR_MARKERS)

    async def _task_retry_budget_available(
        self, task_id: str, settings: Settings
    ) -> bool:
        """累加任务级重试计数，返回「还能不能继续重试」。

        用数据库条件更新做原子自增，跨进程/跨子任务共享同一份预算；
        历史任务的 retry_count 默认 0，不影响。
        """
        from sqlalchemy import update as _update

        from agent.db.models import Task as _Task

        limit = max(1, settings.task_max_retries)
        async with get_session_factory()() as session:
            result = await session.execute(
                _update(_Task)
                .where(_Task.id == task_id, _Task.retry_count < limit)
                .values(retry_count=_Task.retry_count + 1)
            )
            await session.commit()
        # 只有真正自增成功（rowcount=1）才算还有预算；条件不成立说明已到顶。
        return int(getattr(result, "rowcount", 0) or 0) == 1

    async def _record_retry(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        subtask_id: str,
        task_id: str,
        attempt: int,
        previous_agent: str,
        next_agent: str,
        reason: str,
        backoff_seconds: float,
        switched: bool,
    ) -> None:
        """记录一次重试（含是否切换 Agent），写执行日志并推事件。

        为什么单独记：失败恢复最常被问的两件事是「为什么重试」「为什么换了 Agent」。
        只在 logger 里写，用户在 Web/APP 上看不到；必须进 execution_logs 才能查询。
        """
        detail = (
            f"子任务 {subtask_id} 第 {attempt} 次重试：{previous_agent} → {next_agent}"
            f"（{'切换 Agent' if switched else '同 Agent'}，退避 {backoff_seconds:.1f}s）"
            f"，原因：{reason[:200]}"
        )
        async with session_factory() as session:
            await TaskService(session).add_log(
                task_id,
                detail,
                level="warning",
                kind="agent_run",
            )
        task_event_bus.publish(
            task_id,
            "subtask_retry",
            detail,
            subtask_id=subtask_id,
            agent_id=next_agent,
        )

    async def _finish_run_entry(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        run_id: str,
        result: AgentResult,
    ) -> None:
        """用独立会话写回运行结果（运行协程不能复用主调度会话）。"""
        async with session_factory() as session:
            await TaskService(session).finish_run(run_id, result)

    async def _finalize_subtask(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        subtask_id: str,
        result: AgentResult,
    ) -> None:
        """收口子任务；进程 exit 0 不代表交付成功，先做代码侧交付可信度检查。"""
        target = _SUBTASK_FINAL_STATUS.get(result.status, SubtaskStatus.FAILED)
        final_error = result.error
        verification_check: str | None = None
        verification_reason: str | None = None
        blocking_reason: str | None = None
        suspicious_reason: str | None = None
        async with session_factory() as session:
            service = TaskService(session)
            subtask = await service.get_subtask(subtask_id)
            if subtask is None or subtask.status != SubtaskStatus.RUNNING.value:
                return

            if target is SubtaskStatus.COMPLETED:
                task = await service.get_task(subtask.task_id)
                meta = result.meta or {}
                raw_artifacts = result.artifacts or meta.get("artifacts")
                if not isinstance(raw_artifacts, list):
                    nested = meta.get("result")
                    raw_artifacts = nested.get("artifacts") if isinstance(nested, dict) else []
                artifacts = [
                    str(path).strip() for path in raw_artifacts or [] if str(path).strip()
                ]
                # 这些只是 Agent/Host 声明的路径；云端看不到远端工作区，
                # 未经执行端校验前不能作为交付证明或绕过空输出拦截。
                has_artifacts = False
                blocking_reason = blocking_delivery_failure_reason(
                    result.output, has_artifacts, result.exit_code
                )
                if blocking_reason:
                    # 只有明确无法读取输入、空产出或非零退出码才阻断依赖阶段。
                    # 原始 output/error 保留在受控的 AgentRun/Subtask 结果字段中；
                    # 不复制进 error、execution_logs、SSE，避免敏感内容扩散。
                    target = SubtaskStatus.FAILED
                    final_error = f"交付验收失败：{blocking_reason}"
                else:
                    # P6：Agents 模式独立结果验证层。exit_code=0 也必须通过
                    # 能力级/通用确定性校验，否则不得标记 completed。
                    verification = verify_agent_result(
                        subtask.capability or "",
                        result.output,
                        result.exit_code,
                        artifacts,
                        meta if isinstance(meta, dict) else {},
                    )
                    if not verification.ok:
                        target = SubtaskStatus.FAILED
                        verification_check = verification.check_name or "unknown"
                        first_verdict = (
                            verification.verdicts[0] if verification.verdicts else None
                        )
                        verification_reason = (
                            first_verdict.reason
                            if first_verdict is not None and first_verdict.reason
                            else verification.summary
                        )
                        # 新验证失败文案只含固定检查项与固定原因，不回显 Agent
                        # 原始产出，避免敏感内容进入 error / 日志 / 事件。
                        final_error = (
                            f"结果验证失败（检查项 {verification_check}）："
                            f"{verification_reason}"
                        )
                    else:
                        suspicious_reason = suspicious_output_reason(
                            result.output,
                            task.user_input if task is not None else "",
                            subtask.capability or "",
                            has_artifacts,
                            result.exit_code,
                        )

            task_id = subtask.task_id
            subtask_title = subtask.title
            assigned_agent_id = subtask.assigned_agent_id
            try:
                # 守卫式收尾：只允许从 running 结算一次；并发/重复收口只有一个
                # 赢家，后续调用幂等返回，不产生重复日志与事件。
                transitioned = await service.transition_subtask(
                    subtask_id,
                    target,
                    error=final_error,
                    expected_status=SubtaskStatus.RUNNING,
                    result_text=result.output,
                )
            except StateTransitionError as exc:
                logger.warning("子任务 %s 收尾迁移失败：%s", subtask_id, exc)
                return
            if transitioned is None:
                logger.info("子任务 %s 收尾跳过：已由其他路径结算", subtask_id)
                return

            # 日志/事件只在状态迁移成功后记录一次。
            if verification_check is not None:
                verification_message = (
                    f"子任务「{subtask_title}」结果验证失败"
                    f"（检查项 {verification_check}）：{verification_reason}"
                )
                await service.add_log(
                    task_id,
                    verification_message,
                    level="error",
                    kind="agent_run",
                )
                logger.warning(
                    "子任务 %s 结果验证失败：check=%s reason=%s",
                    subtask_id,
                    verification_check,
                    verification_reason,
                )
                task_event_bus.publish(
                    task_id,
                    "verification_failed",
                    verification_message,
                    subtask_id=subtask_id,
                    agent_id=assigned_agent_id,
                )
            elif blocking_reason:
                await service.add_log(
                    task_id,
                    f"子任务「{subtask_title}」进程已结束，但交付验收未通过：{final_error}",
                    level="error",
                    kind="agent_run",
                )
                logger.warning(
                    "子任务 %s 进程完成但交付验收失败：%s",
                    subtask_id,
                    blocking_reason,
                )
            elif suspicious_reason:
                # 一般可疑产出（例如只读任务未修改文件）保留真实 completed，
                # 但 ResultService 会在任务汇总时降级，绝不因此给任务整体绿灯。
                await service.add_log(
                    task_id,
                    f"子任务「{subtask_title}」进程正常结束，但产出可疑：{suspicious_reason}",
                    level="warning",
                    kind="agent_run",
                )
                logger.warning(
                    "子任务 %s 产出可疑，保留进程状态供汇总降级：%s",
                    subtask_id,
                    suspicious_reason,
                )

            if target is SubtaskStatus.COMPLETED:
                # 事件里默认带结果预览：手机端不用再点进详情才知道这一步干了什么
                preview = _result_preview(result.output)
                message = f"子任务「{subtask_title}」完成"
                if preview:
                    message = f"{message}：{preview}"
                task_event_bus.publish(
                    task_id,
                    "subtask_completed",
                    message,
                    subtask_id=subtask_id,
                    agent_id=assigned_agent_id,
                )
            else:
                label = {
                    SubtaskStatus.FAILED: "失败",
                    SubtaskStatus.TIMEOUT: "超时",
                    SubtaskStatus.CANCELLED: "已取消",
                }.get(target, target.value)
                detail = f"：{final_error}" if final_error else ""
                task_event_bus.publish(
                    task_id,
                    "subtask_failed",
                    f"子任务「{subtask_title}」{label}{detail}",
                    subtask_id=subtask_id,
                    agent_id=assigned_agent_id,
                )

    # ---------------------------------------------------------------- 汇总
    async def _aggregate(self, task: Task, service: TaskService) -> None:
        """全部子任务收尾后：running → aggregating → 汇总 → 终态。

        汇总由 result_service.aggregate() 完成（代码结论 + 模型报告 + 兜底），
        这里只负责走状态机，不直接拼接报告。
        """
        await service.session.refresh(task)
        if task.status != TaskStatus.RUNNING.value:
            return

        try:
            await service.transition(task, TaskStatus.AGGREGATING)
        except StateTransitionError as exc:
            logger.warning("任务 %s 进入汇总失败（可能已被取消）：%s", task.id, exc)
            return

        aggregation_task = asyncio.create_task(
            aggregate(task.id), name=f"aggregate-{task.id}"
        )
        heartbeat_interval = max(
            0.1,
            min(20.0, get_settings().task_reconcile_stale_seconds / 3),
        )
        try:
            while not aggregation_task.done():
                await asyncio.wait(
                    {aggregation_task},
                    timeout=heartbeat_interval,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if aggregation_task.done():
                    break
                await service.session.refresh(task)
                if (
                    task.status != TaskStatus.AGGREGATING.value
                    or not await service.heartbeat(task.id)
                ):
                    logger.warning("任务 %s 汇总期间失去状态或租约，停止汇总", task.id)
                    aggregation_task.cancel()
                    await asyncio.gather(aggregation_task, return_exceptions=True)
                    return
            result = await aggregation_task
        except Exception:
            logger.exception("任务 %s 汇总失败", task.id)
            task_event_bus.close_task(task.id)
            raise

        try:
            await service.session.refresh(task)
            await service.transition(task, result.status)
        except StateTransitionError as exc:
            logger.warning("任务 %s 汇总收尾失败：%s", task.id, exc)
            task_event_bus.close_task(task.id)
            return

        # 汇总结果也默认推出去：手机通知里直接看到「任务完成：<报告开头>」
        await service.session.refresh(task)
        report_preview = _result_preview(task.result_summary or "")
        if report_preview:
            task_event_bus.publish(
                task.id,
                "task_status",
                f"任务{result.status.value}：{report_preview}",
            )
        logger.info("任务 %s 汇总完成：%s", task.id, result.status.value)
        # 主动推送：与 local 模式同一口径，内容含摘要 + 报告前 3 条要点
        await notify_task_finished(task)
        # 最后一条 task_status 已经广播完，结束所有 SSE 连接
        task_event_bus.close_task(task.id)

    # ---------------------------------------------------------------- 活动运行表
    def _active_entries(self, task_id: str) -> list[_ActiveRun]:
        """该任务当前在跑的所有运行。"""
        return list(_active_runs.get(task_id, {}).values())

    @staticmethod
    def _register_active(task_id: str, entry: _ActiveRun) -> None:
        """登记活动运行（取消与并发计数都靠它）。"""
        _active_runs.setdefault(task_id, {})[entry.subtask_id] = entry

    @staticmethod
    def _discard_active(task_id: str, subtask_id: str) -> None:
        """运行结束后注销活动记录。"""
        entries = _active_runs.get(task_id)
        if not entries:
            return
        entries.pop(subtask_id, None)
        if not entries:
            _active_runs.pop(task_id, None)

    # ---------------------------------------------------------------- 取消
    async def cancel_task(self, task_id: str) -> str:
        """串行处理同一任务的取消请求，避免 API 与调度循环重复并发发送。"""
        lock = _cancel_locks.get(task_id)
        if lock is None:
            lock = asyncio.Lock()
            _cancel_locks[task_id] = lock
        async with lock:
            try:
                return await self._cancel_task_impl(task_id)
            finally:
                if task_id in _cancel_requested_tasks:
                    _cancel_last_attempts[task_id] = asyncio.get_running_loop().time()
                    if len(_cancel_last_attempts) > 10_000:
                        _cancel_last_attempts.pop(next(iter(_cancel_last_attempts)))
                else:
                    _cancel_last_attempts.pop(task_id, None)

    async def _cancel_task_impl(self, task_id: str) -> str:
        """取消 agents 模式任务：先进入 cancelling，再逐个确认执行器进程已停止。"""
        from agent.agents.adapters.host import agent_run_broker
        # 在第一个 await 之前标记任务和当前 entry，阻止尚未启动的运行进入 adapter.run。
        _cancel_requested_tasks.add(task_id)
        active = self._active_entries(task_id)
        for entry in active:
            entry.cancel_requested = True

        session_factory = get_session_factory()
        async with session_factory() as session:
            service = TaskService(session)
            task = await service.get_task(task_id)
            if task is None:
                for entry in active:
                    entry.cancel_requested = False
                _cancel_requested_tasks.discard(task_id)
                _cancel_last_attempts.pop(task_id, None)
                return "任务不存在"
            if task.status in _TASK_TERMINAL_STATUSES:
                for entry in active:
                    entry.cancel_requested = False
                _cancel_requested_tasks.discard(task_id)
                _cancel_last_attempts.pop(task_id, None)
                return f"任务已是终态（{task.status}），无法取消"
            if task.status != TaskStatus.CANCELLING.value:
                try:
                    await service.transition(task, TaskStatus.CANCELLING)
                except StateTransitionError as exc:
                    for entry in active:
                        entry.cancel_requested = False
                    _cancel_requested_tasks.discard(task_id)
                    _cancel_last_attempts.pop(task_id, None)
                    return f"取消失败：{exc}"

        async def _cancel_and_confirm(entry: _ActiveRun) -> bool:
            if not entry.ever_started:
                # adapter.run 从未进入；上面的 cancel_requested 会阻止它之后启动。
                return True
            # task.done 只说明云端协程结束，不代表远端进程树已停止；
            # 即使协程已结束，也必须向适配器重新核实停止证据。
            try:
                confirmed = await entry.adapter.cancel(entry.run_id)
            except Exception:
                logger.exception("取消 Agent 失败：run=%s", entry.run_id)
                return False
            if confirmed is True:
                return True
            try:
                return await entry.adapter.stopped(entry.run_id)
            except Exception:
                logger.exception("检查 Agent 停止状态失败：run=%s", entry.run_id)
                return False

        confirmations = await asyncio.gather(
            *(_cancel_and_confirm(entry) for entry in active),
            return_exceptions=True,
        )
        all_stopped = all(item is True for item in confirmations)
        if not all_stopped:
            unconfirmed = [
                entry.run_id
                for entry, result in zip(active, confirmations)
                if result is not True
            ]
            logger.error(
                "任务 %s 取消未获全部停止确认，保持 cancelling；未确认 run=%s",
                task_id,
                ",".join(unconfirmed),
            )
            return (
                "取消请求已发送，但尚未确认所有 Agent 进程停止。"
                "任务保持 cancelling，不会启动新子任务；系统会自动重试停止请求。"
                "未确认运行：" + ", ".join(unconfirmed)
            )

        run_tasks = [entry.task for entry in active if entry.task is not None]
        if run_tasks:
            _done, pending = await asyncio.wait(run_tasks, timeout=10)
            if pending:
                logger.error(
                    "任务 %s 的 Agent 已报告停止，但云端运行协程尚未收尾：%d 个",
                    task_id,
                    len(pending),
                )
                return "Agent 已确认停止，云端仍在写入运行结果；任务保持 cancelling，请稍后再次取消以完成收尾。"

        async with session_factory() as session:
            service = TaskService(session)
            unresolved_runs = await service.runs_requiring_stop_confirmation(task_id)
            unconfirmed_runs = [
                run for run in unresolved_runs
                if not agent_run_broker.was_confirmed_stopped(run.id)
            ]
            if unconfirmed_runs:
                run_ids = [run.id for run in unconfirmed_runs]
                logger.error(
                    "任务 %s 仍有未确认停止的 AgentRun，不能宣称取消成功：%s",
                    task_id,
                    ",".join(run_ids),
                )
                return (
                    "仍有 AgentRun 未获得 stopped=true 回执，任务保持 cancelling；"
                    "需要恢复执行器连接并完成运行对账。未确认 run：" + ", ".join(run_ids)
                )
            await service.cancel_open_runs(task_id)
            for subtask in await service.list_subtasks(task_id):
                if subtask.status in {
                    SubtaskStatus.COMPLETED.value,
                    SubtaskStatus.FAILED.value,
                    SubtaskStatus.TIMEOUT.value,
                    SubtaskStatus.CANCELLED.value,
                }:
                    continue
                try:
                    await service.transition_subtask(
                        subtask.id, SubtaskStatus.CANCELLED, error="用户取消"
                    )
                except StateTransitionError as exc:
                    logger.warning("子任务 %s 取消迁移失败：%s", subtask.id, exc)
                    continue
                task_event_bus.publish(
                    task_id,
                    "subtask_failed",
                    f"子任务「{subtask.title}」已取消",
                    subtask_id=subtask.id,
                    agent_id=subtask.assigned_agent_id,
                )
            task = await service.get_task(task_id)
            if task is not None and task.status == TaskStatus.CANCELLING.value:
                await service.transition(task, TaskStatus.CANCELLED)

        _active_runs.pop(task_id, None)
        task_event_bus.close_task(task_id)
        _cancel_requested_tasks.discard(task_id)
        _cancel_last_attempts.pop(task_id, None)
        logger.info("任务 %s 已取消（agents 模式，全部进程已确认停止）", task_id)
        return "已取消：所有 Agent 进程均已确认停止"
    async def _fail_task(self, task_id: str, error: str) -> None:
        """调度异常兜底：先停止并确认所有 Agent，再把任务标成 failed。

        绝不能像旧实现那样直接把数据库里的 running AgentRun 批量改成
        cancelled：那只会改变云端记录，不会杀掉 Mac 上仍在运行的进程。
        """
        session_factory = get_session_factory()
        active = self._active_entries(task_id)
        _cancel_requested_tasks.add(task_id)
        for entry in active:
            entry.cancel_requested = True

        async with session_factory() as session:
            service = TaskService(session)
            task = await service.get_task(task_id)
            if task is None:
                _cancel_requested_tasks.discard(task_id)
                return
            if task.status not in _TASK_TERMINAL_STATUSES and task.status != TaskStatus.CANCELLING.value:
                try:
                    await service.transition(task, TaskStatus.CANCELLING)
                except StateTransitionError as exc:
                    logger.error(
                        "任务 %s 调度异常后无法进入 cancelling，保留现场：%s",
                        task_id,
                        exc,
                    )
                    return

        async def _stop_entry(entry: _ActiveRun) -> bool:
            if not entry.ever_started:
                return True
            # 不以本地协程结束代替远端停止确认；本次无法确认就保留 cancelling。
            try:
                confirmed = await entry.adapter.cancel(entry.run_id)
                if confirmed is True:
                    return True
                return await entry.adapter.stopped(entry.run_id)
            except Exception:
                logger.exception(
                    "调度异常后的 Agent 停止确认失败：run=%s", entry.run_id
                )
                return False

        confirmations = await asyncio.gather(
            *(_stop_entry(entry) for entry in active),
            return_exceptions=True,
        )
        if not all(item is True for item in confirmations):
            logger.error(
                "任务 %s 调度异常后未获得所有 Agent 的停止确认，保持 cancelling：%s",
                task_id,
                confirmations,
            )
            return

        run_tasks = [entry.task for entry in active if entry.task is not None]
        if run_tasks:
            _done, pending = await asyncio.wait(run_tasks, timeout=10)
            if pending:
                logger.error(
                    "任务 %s 调度异常后仍有 Agent 协程未收尾；保持 cancelling：%s",
                    task_id,
                    ", ".join(
                        entry.run_id
                        for entry in active
                        if entry.task is not None and not entry.task.done()
                    ),
                )
                return

        async with session_factory() as session:
            service = TaskService(session)
            open_runs = await service.open_runs_of(task_id)
            if open_runs:
                run_ids = [run.id for run in open_runs]
                logger.error(
                    "任务 %s 调度异常后仍有未收尾 AgentRun，不能标记 failed：%s；"
                    "停止确认=%s",
                    task_id,
                    ",".join(run_ids),
                    confirmations,
                )
                return

            for subtask in await service.list_subtasks(task_id):
                if subtask.status in _SETTLED_SUBTASK_STATUSES:
                    continue
                try:
                    await service.transition_subtask(
                        subtask.id, SubtaskStatus.FAILED, error=error
                    )
                except StateTransitionError as exc:
                    logger.warning("子任务 %s 兜底失败：%s", subtask.id, exc)

            task = await service.get_task(task_id)
            if task is not None and task.status not in _TASK_TERMINAL_STATUSES:
                try:
                    await service.finish(task, TaskStatus.FAILED, error=error)
                except StateTransitionError as exc:
                    logger.warning("任务 %s 兜底收尾失败：%s", task_id, exc)
                else:
                    await notify_task_finished(task)

        _active_runs.pop(task_id, None)
        _cancel_requested_tasks.discard(task_id)
        task_event_bus.close_task(task_id)
dispatcher = TaskDispatcher()
