"""调度器：把「已批准的任务」下发到本地执行器，等结果，验证，汇报。

核心安全逻辑（改这里之前先想清楚）：
    下发前必须拿到「有效授权」= task_approvals 里一条 decision=approve
    且 plan_hash 与 tasks.plan_hash 完全一致的记录。
    拿不到就直接判失败，绝不「先跑起来再说」。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent.agents.adapters import build_adapter
from agent.agents.base import AgentAdapter, AgentRequest, AgentResult
from agent.agents.capability import allows_bash, allows_writes
from agent.agents.registry import AgentRecord, agent_registry
from agent.config.settings import Settings, get_settings
from agent.core.logging import bind_context, get_logger
from agent.core.utils import truncate, utcnow
from agent.db.models import Subtask, Task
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
from agent.services.retry_intents import RetryIntentService
from agent.services.scheduler import (
    blocked_subtasks,
    free_slots,
    ready_subtasks,
)
from agent.services.task_service import TaskService
from agent.workflow.report import generate_report
from agent.workflow.router import pick_agent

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


class RetryIntentStoreUnavailable(RuntimeError):
    """重试意图存储暂时不可用；调度器必须暂停恢复，不能把查询失败当成空结果。"""


@dataclass(slots=True)
class RecoveredSettleOutcome:
    """云端恢复终态结果后的业务结论（供回执恢复决定是否把回执标成已处理）。"""

    applied: bool
    # 已持久化的恢复重试意图 ID（非空表示这次结果决定继续重试、尚未收尾）
    retry_intent_id: str | None = None
    reason: str = ""


# task_id → subtask_id → 活动运行；进程内即可，重启由恢复流程收尾（B5）
_active_runs: dict[str, dict[str, _ActiveRun]] = {}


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
            except RetryIntentStoreUnavailable as exc:
                # 查询/写入重试意图失败时不能把「未知」当成「没有待处理意图」并收口任务。
                # 这里只退出调度协程，**不会**显式释放数据库任务租约：租约
                # （tasks.lease_owner / lease_expires_at）在有效期内仍属于本实例，
                # 其它实例的 TaskReconciler 不会抢占（避免旧协程未完全退出时双调度）；
                # 租约过期（TTL = max(30, task_reconcile_stale_seconds * 2)，默认 120 秒）
                # 后由 TaskReconciler 重新入队并安全接管重试。
                logger.warning(
                    "任务 %s 暂停调度：重试意图存储不可用，保留任务和意图等待恢复：%s",
                    task_id,
                    exc,
                )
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
                # 子任务都已收尾：把遗留的未完成重试意图关掉，避免永远挂在待恢复
                for st in subtasks:
                    await self._complete_retry_intents(
                        get_session_factory(), st.id, st.status
                    )
                break

            # 1) 上游失败/超时/取消 → 下游 blocked
            by_id = {st.id: st for st in subtasks}
            pending_intent_subtasks = {
                str(intent["subtask_id"])
                for intent in await self._pending_intents_for_task(task_id)
            }
            for st in blocked_subtasks(subtasks):
                if st.id in pending_intent_subtasks:
                    # 有待执行重试意图的子任务：保留给重试链路决定，不提前 blocked
                    continue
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

            # 2) 并发闸门：先启动当前已经 ready 的子任务。
            #    不能在这里等待恢复重试意图的退避窗口，否则一个子任务的 backoff
            #    会阻塞同一任务中完全无关、已经 ready 的子任务。
            heartbeat_interval = max(
                0.1,
                min(20.0, settings.task_reconcile_stale_seconds / 3),
            )
            ready = ready_subtasks(subtasks)
            active = self._active_entries(task_id)
            slots = free_slots(len(active), settings.agent_max_parallel)
            launched = 0
            for st in ready:
                if launched >= slots:
                    break
                if await self._launch_subtask(task_id, service, st):
                    launched += 1

            active_tasks = [
                entry.task for entry in self._active_entries(task_id) if entry.task is not None
            ]
            if active_tasks:
                # Agent 可能运行数分钟；不能一直等 FIRST_COMPLETED，否则心跳会停摆，
                # 恢复器会把仍在执行的任务误判为僵尸。按陈旧阈值的 1/3 定期醒来续租。
                await asyncio.wait(
                    active_tasks,
                    timeout=heartbeat_interval,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                continue

            # 3) 没有活动运行：检查尚未启动的恢复意图。
            #    若退避尚未到期，短暂等待并继续循环（每轮都会续租）；若已经到期
            #    但没有可用 Agent/名额，则释放本轮调度权，交给恢复轮询器稍后接管。
            pending_intents = await self._pending_intents_for_task(task_id)
            if pending_intents:
                wait_seconds = self._retry_intent_wait_seconds(pending_intents)
                if wait_seconds > 0:
                    await asyncio.sleep(min(wait_seconds, heartbeat_interval))
                    continue
                logger.warning(
                    "任务 %s 仍有到期的恢复重试意图未能启动，暂不收口，等待后续轮询",
                    task_id,
                )
                return

            # 5) 没有活动运行且还有子任务未收尾：把永远跑不了的收口，避免死循环
            if await self._settle_unrunnable(task_id, service):
                continue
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
    ) -> bool:
        """选 Agent、原子创建 run，并把运行交给后台协程。

        如果该子任务有持久化的恢复重试意图（Phase 3），改走 ``_launch_retry_intent``：
        沿用已持久化的重试决策（不再重复扣预算），按原规则选 Agent 并创建新 run。
        """
        intent = await self._pending_intent_for_subtask(subtask.id)
        if intent is not None:
            return await self._launch_retry_intent(task_id, service, subtask, intent)
        picked = await pick_agent(agent_registry, subtask.capability)
        if picked is None:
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

        # F4：start_run 之后到执行协程真正接管之前，任何异常都必须补偿这个 run，
        # 否则会留下 RUNNING 的孤儿 run 与泄漏的并发名额。
        started = False
        try:
            if picked.degraded:
                await service.add_log(
                    task_id,
                    f"子任务「{subtask.title}」能力降级："
                    f"{picked.requested_capability} → {picked.served_capability}（Agent={agent.id}）",
                    level="warning",
                )

            self._start_active_run(
                task_id=task_id,
                subtask=subtask,
                agent=agent,
                attempt=attempt,
                adapter=adapter,
                run_id=run.id,
                served_capability=picked.served_capability,
            )
            started = True
        except Exception as exc:  # noqa: BLE001 - 补偿后按明确失败路径抛出
            logger.exception(
                "子任务 %s 启动阶段异常（回收已创建的 run=%s）：%s",
                subtask.id,
                run.id,
                exc,
            )
            if not started:
                try:
                    async with get_session_factory()() as comp_session:
                        await TaskService(comp_session).finish_run(
                            run.id,
                            AgentResult(
                                status=AgentRunStatus.FAILED,
                                output="",
                                error=f"启动阶段异常，运行已回收：{exc}",
                            ),
                            on_slot_released=agent_registry.note_run_finished,
                        )
                except Exception:  # noqa: BLE001 - 补偿失败留给 Reconciler
                    logger.exception(
                        "子任务 %s 启动补偿失败（run=%s 留给恢复对账回收）",
                        subtask.id,
                        run.id,
                    )
            raise
        return started

    def _start_active_run(
        self,
        *,
        task_id: str,
        subtask: Subtask,
        agent: AgentRecord,
        attempt: int,
        adapter: AgentAdapter,
        run_id: str,
        served_capability: str,
    ) -> None:
        """为新创建的 run 挂执行协程与超时看门狗（实时链路与恢复重试共用）。"""
        entry = _ActiveRun(
            subtask_id=subtask.id,
            run_id=run_id,
            adapter=adapter,
            agent_id=agent.id,
            served_capability=served_capability,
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
        entry.watchdog = asyncio.create_task(
            watchdog(
                task_id,
                timeout_seconds,
                subtask_id=subtask.id,
                # 用动态入口：重试/换 Agent 后 entry.adapter 会变，
                # 看门狗必须取消「当前」适配器，而不是最初那一个
                cancel=lambda run_id: entry.adapter.cancel(run_id),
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

    async def _launch_retry_intent(
        self,
        task_id: str,
        service: TaskService,
        subtask: Subtask,
        intent: dict[str, Any],
    ) -> bool:
        """按持久化重试意图启动新一次运行；启动不了就保留意图等待后续轮询。

        与 ``_launch_subtask`` 的差别只在「怎么选人 / 什么时候能启动」：
            - 任务级预算已在决策时扣减，这里绝不再扣；
            - 无 artifacts 时按原规则排除刚失败的 Agent 重路由；有 artifacts 沿用原 Agent；
            - 没有可用 Agent / 并发名额 / 适配器构造失败时保留 pending 意图，
              不把子任务判失败，也不伪造重试成功；
            - 新建 run 仍走 ``TaskService.start_run``（idempotency_key 唯一仲裁），
              意图 pending→launched 是条件更新，重复调度不会重复派发。
        """
        factory = get_session_factory()
        store = RetryIntentService(factory)
        intent_id = str(intent["id"])

        # 状态机安全闸：任务/子任务必须仍处于执行态，否则作废意图，绝不启动新 Agent
        task = await service.get_task(task_id)
        if task is None or task.status != TaskStatus.RUNNING.value:
            await self._abort_retry_intent(
                intent_id,
                f"任务状态为 {task.status if task is not None else '不存在'}，不再重试",
            )
            return False
        if subtask.status in _SETTLED_SUBTASK_STATUSES:
            await self._abort_retry_intent(
                intent_id, f"子任务已收尾（{subtask.status}），不再重试"
            )
            return False
        if subtask.status not in {
            SubtaskStatus.PENDING.value,
            SubtaskStatus.READY.value,
        }:
            # 已被其他调度路径接管（assigned/running）：本次不启动，避免重复派发
            logger.info(
                "恢复重试：子任务 %s 当前状态 %s，跳过本次启动",
                subtask.id,
                subtask.status,
            )
            return False

        # 退避窗口未到：先不选人、不占名额（调度循环按心跳间隔等下一轮）
        not_before = intent.get("not_before")
        if not_before is not None and _as_aware(not_before) > utcnow():
            return False

        previous_agent_id = str(intent.get("previous_agent_id") or "")
        switchable = bool(intent.get("switchable", True))

        # 1) 选人：无 artifacts 才允许换 Agent；有 artifacts 必须沿用原 Agent
        agent: AgentRecord | None = None
        served = subtask.capability
        picked_next = None
        if switchable and subtask.capability:
            picked_next = await pick_agent(
                agent_registry,
                subtask.capability,
                exclude={previous_agent_id} if previous_agent_id else None,
            )
        if picked_next is not None:
            agent = picked_next.agent
            served = picked_next.served_capability
        else:
            record = agent_registry.get(previous_agent_id) if previous_agent_id else None
            if record is None or not await agent_registry.claim_slot(record.id):
                logger.info(
                    "恢复重试：暂无可用的 Agent/并发名额（subtask=%s 原Agent=%s），"
                    "保留意图等待后续轮询",
                    subtask.id,
                    previous_agent_id,
                )
                return False
            agent = record
            served = self._resolve_served_capability(record, subtask.capability)

        assert agent is not None
        try:
            adapter = build_adapter(agent)
        except Exception as exc:  # noqa: BLE001 - 构造失败必须还名额，不能伪造成功
            await agent_registry.release_slot(agent.id)
            if picked_next is not None and agent.id != previous_agent_id:
                # 与原实时链路一致：换人失败就回退原 Agent；原 Agent 也没名额则保持意图
                logger.warning(
                    "恢复重试：重新路由构造适配器失败（agent=%s），尝试沿用原 Agent：%s",
                    agent.id,
                    exc,
                )
                record = (
                    agent_registry.get(previous_agent_id) if previous_agent_id else None
                )
                if record is None or not await agent_registry.claim_slot(record.id):
                    return False
                try:
                    adapter = build_adapter(record)
                except Exception as fallback_exc:  # noqa: BLE001
                    await agent_registry.release_slot(record.id)
                    logger.warning(
                        "恢复重试：原 Agent 适配器也构造失败（agent=%s）：%s",
                        record.id,
                        fallback_exc,
                    )
                    return False
                agent = record
                served = self._resolve_served_capability(record, subtask.capability)
            else:
                logger.warning(
                    "恢复重试：构造 Agent 适配器失败（agent=%s）：%s，保留意图等待后续轮询",
                    agent.id,
                    exc,
                )
                return False

        # 2) 状态迁移：pending → ready → assigned（与正常启动路径完全一致）
        try:
            if subtask.status == SubtaskStatus.PENDING.value:
                await service.transition_subtask(subtask.id, SubtaskStatus.READY)
            await service.transition_subtask(subtask.id, SubtaskStatus.ASSIGNED)
        except StateTransitionError as exc:
            await agent_registry.release_slot(agent.id)
            logger.warning("子任务 %s 恢复重试启动前状态已变化：%s", subtask.id, exc)
            return False

        # 3) 原子创建新 run：attempt 取「计划 attempt 与当前下一个」的较大值，
        #    已被占用时顺延；同一 (subtask, attempt) 由 agent_runs.idempotency_key 仲裁
        attempt = max(
            await service.next_attempt(subtask.id), int(intent.get("attempt") or 1)
        )
        run = await service.start_run(subtask.id, agent.id, attempt)
        if run is None:
            await agent_registry.release_slot(agent.id)
            logger.warning(
                "子任务 %s 恢复重试 run 创建失败（可能已被接管），保留意图", subtask.id
            )
            return False

        switched = agent.id != previous_agent_id
        try:
            won = await store.mark_launched(
                intent_id,
                new_run_id=run.id,
                agent_id=agent.id,
                served_capability=served,
                switched=switched,
                attempt=attempt,
            )
        except Exception as exc:  # noqa: BLE001 - 写入失败不能把任务判失败，也不能重复派发
            # 意图仓储暂时不可用：状态未知（可能已提交也可能没提交）。刚建的 run
            # 还没交给适配器执行，先收尾并还名额；意图保持原状等待恢复，
            # 外层按「存储不可用」暂停本轮调度，绝不把任务标成 FAILED。
            logger.exception(
                "恢复重试意图写入失败：intent=%s subtask=%s run=%s",
                intent_id,
                subtask.id,
                run.id,
            )
            await self._discard_unlaunched_retry_run(
                factory,
                run.id,
                f"重试意图写入失败（{type(exc).__name__}），本次不执行",
            )
            raise RetryIntentStoreUnavailable(
                f"intent={intent_id}: {type(exc).__name__}: {exc}"
            ) from exc
        if not won:
            # 另一个调度路径已推进了这条意图：把自己刚建的 run 收尾并还名额，绝不重复派发
            await self._discard_unlaunched_retry_run(
                factory,
                run.id,
                "重试意图已被其他调度路径接续，本次不执行",
            )
            logger.warning(
                "恢复重试意图已被接续，放弃本次派发：intent=%s subtask=%s",
                intent_id,
                subtask.id,
            )
            return False

        # 4) 审计：原 run / 新 run / result_id / 原 Agent / 新 Agent / attempt /
        #    失败原因 / 是否切换 / 退避 / 重试预算剩余，全部进 execution_logs + 事件流
        try:
            await self._record_retry(
                session_factory=factory,
                subtask_id=subtask.id,
                task_id=task_id,
                attempt=attempt,
                previous_agent=previous_agent_id or agent.id,
                next_agent=agent.id,
                reason=str(intent.get("reason") or ""),
                backoff_seconds=float(intent.get("backoff_seconds") or 0.0),
                switched=switched,
                source_run_id=str(intent.get("source_run_id") or "") or None,
                new_run_id=run.id,
                result_id=str(intent.get("result_id") or "") or None,
                budget_remaining=intent.get("budget_remaining"),
                recovered=True,
            )
        except Exception as exc:  # noqa: BLE001 - 审计写入失败不能阻断已启动的重试
            logger.warning(
                "记录恢复重试审计失败：intent=%s run=%s（%s）", intent_id, run.id, exc
            )

        if served != subtask.capability:
            await service.add_log(
                task_id,
                f"子任务「{subtask.title}」恢复重试能力降级："
                f"{subtask.capability} → {served}（Agent={agent.id}）",
                level="warning",
            )

        self._start_active_run(
            task_id=task_id,
            subtask=subtask,
            agent=agent,
            attempt=attempt,
            adapter=adapter,
            run_id=run.id,
            served_capability=served,
        )
        logger.info(
            "子任务 %s 恢复重试已派发：intent=%s 原run=%s 新run=%s agent=%s attempt=%d",
            subtask.id,
            intent_id,
            intent.get("source_run_id"),
            run.id,
            agent.id,
            attempt,
        )
        return True

    async def _discard_unlaunched_retry_run(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        run_id: str,
        reason: str,
    ) -> None:
        """收尾「已建 run 但还没交给适配器」的重试运行，并归还并发名额。

        为什么必须收尾而不是删掉：``agent_runs.idempotency_key = subtask_id:attempt``
        是唯一仲裁，把这个 run 标成 failed 能占住该 attempt，后续恢复只会顺延
        attempt 新建 run，不会出现同一 attempt 的第二条 run 被派发。

        收尾本身也可能因数据库仍不可用而失败：只记日志，恢复对账会把遗留的
        open run 收成 failed。``finish_run`` 归还数据库名额后通过回调同步内存计数。
        """
        try:
            async with session_factory() as session:
                await TaskService(session).finish_run(
                    run_id,
                    AgentResult(
                        status=AgentRunStatus.FAILED,
                        output="",
                        error=reason,
                    ),
                    on_slot_released=agent_registry.note_run_finished,
                )
        except Exception as exc:  # noqa: BLE001 - 数据库仍不可用时交给恢复对账
            logger.warning(
                "收尾未启动的重试 run 失败（交给恢复对账）：run=%s（%s）", run_id, exc
            )

    @staticmethod
    def _resolve_served_capability(agent: AgentRecord, capability: str) -> str:
        """按路由器同一套降级链求「这个 Agent 实际按哪个能力接活」。"""
        from agent.workflow.router import CAPABILITY_FALLBACKS

        available = set(agent.capabilities or [])
        for candidate in [capability, *CAPABILITY_FALLBACKS.get(capability, [])]:
            if candidate and candidate in available:
                return candidate
        return capability

    async def _pending_intents_for_task(self, task_id: str) -> list[dict[str, Any]]:
        """任务下待启动的恢复重试意图（调度循环据此等待退避 / 不提前收口）。"""
        try:
            return await RetryIntentService(get_session_factory()).pending_for_task(
                task_id
            )
        except Exception as exc:  # noqa: BLE001 - 未知不能降级为空列表
            logger.exception("查询恢复重试意图失败：task=%s", task_id)
            raise RetryIntentStoreUnavailable(
                f"task={task_id}: {type(exc).__name__}: {exc}"
            ) from exc

    async def _pending_intent_for_subtask(self, subtask_id: str) -> dict[str, Any] | None:
        """取子任务最早一条待启动意图；查询失败不能降级成「没有意图」并继续启动。

        ``_launch_subtask`` 用它决定是否走恢复重试路径。若这里把数据库异常吞掉，
        调度器会当成普通子任务重新选 Agent 派发（重复扣预算 / 绕过退避）；若让原始
        异常冒泡，外层兜底会把任务标成 FAILED 并作废意图。两种都不允许，所以与
        ``_pending_intents_for_task`` 一样显式抛 ``RetryIntentStoreUnavailable``，
        由 ``dispatch_orchestrated`` 暂停本轮调度、保留任务与意图等待恢复。
        """
        try:
            return await RetryIntentService(
                get_session_factory()
            ).pending_for_subtask(subtask_id)
        except Exception as exc:  # noqa: BLE001 - 未知不能降级为空结果
            logger.exception("查询子任务恢复重试意图失败：subtask=%s", subtask_id)
            raise RetryIntentStoreUnavailable(
                f"subtask={subtask_id}: {type(exc).__name__}: {exc}"
            ) from exc

    async def _pending_intent_subtask_ids(self, task_id: str) -> set[str]:
        """带待启动恢复重试意图的子任务 ID 集合。"""
        return {
            str(intent["subtask_id"])
            for intent in await self._pending_intents_for_task(task_id)
        }

    @staticmethod
    def _retry_intent_wait_seconds(intents: list[dict[str, Any]]) -> float:
        """还有多久最早一条待启动意图才走出退避窗口（没有则 0）。"""
        now = utcnow()
        waits = [
            max(0.0, (_as_aware(intent["not_before"]) - now).total_seconds())
            for intent in intents
            if intent.get("not_before") is not None
        ]
        return min(waits) if waits else 0.0

    async def _abort_retry_intent(self, intent_id: str, reason: str) -> None:
        """状态机不允许继续重试时作废意图（并同步回执 reconcile_error）。"""
        intents = RetryIntentService(get_session_factory())
        try:
            intent = await intents.get(intent_id)
            if intent is None or intent["status"] not in ("pending", "launched"):
                return
            await intents.abort(intent_id, reason)
        except Exception as exc:  # noqa: BLE001 - 作废失败由对账轮清理
            logger.warning("作废恢复重试意图失败：intent=%s（%s）", intent_id, exc)

    async def _complete_retry_intents(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        subtask_id: str,
        subtask_status: str,
    ) -> None:
        """子任务收尾后关闭它的重试意图（pending 作废、launched 标完成）。"""
        error = (
            None
            if subtask_status == SubtaskStatus.COMPLETED.value
            else f"子任务已收尾（{subtask_status}），不再重试"
        )
        try:
            await RetryIntentService(session_factory).mark_subtask_done(
                subtask_id, error=error
            )
        except Exception as exc:  # noqa: BLE001 - 意图收尾失败不影响子任务收尾
            logger.debug("关闭子任务重试意图失败：subtask=%s（%s）", subtask_id, exc)

    async def _settle_unrunnable(self, task_id: str, service: TaskService) -> bool:
        """把不会再产生运行的子任务收口；返回是否发生了状态变化。

        Phase 3：带待执行恢复重试意图的子任务不在此列——它们的重试决策已持久化，
        只是暂时没有可用 Agent/名额或还在退避窗口，必须保留给后续轮询。
        """
        changed = False
        subtasks = await service.list_subtasks(task_id)
        by_id = {st.id: st for st in subtasks}
        pending_intent_subtasks = await self._pending_intent_subtask_ids(task_id)
        for st in blocked_subtasks(subtasks):
            if st.id in pending_intent_subtasks:
                continue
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

        for st in await service.list_subtasks(task_id):
            if st.status in _SETTLED_SUBTASK_STATUSES or st.id in pending_intent_subtasks:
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
                try:
                    result = await asyncio.wait_for(
                        adapter.run(request, on_event=_on_agent_event), timeout=timeout
                    )
                except asyncio.TimeoutError:
                    try:
                        await adapter.cancel(entry.run_id)
                    except Exception:  # noqa: BLE001 - 取消失败必须可诊断，不能静默吞掉
                        logger.exception(
                            "Agent 超时后取消适配器失败：task=%s run=%s",
                            task_id,
                            entry.run_id,
                        )
                    result = AgentResult(
                        status=AgentRunStatus.TIMEOUT,
                        output="",
                        error=f"运行超时（超过 {timeout} 秒）",
                    )
                except asyncio.CancelledError:
                    try:
                        await adapter.cancel(entry.run_id)
                    except Exception:  # noqa: BLE001 - 取消期间也要记录停止失败
                        logger.exception(
                            "调度协程取消时停止 Agent 失败：task=%s run=%s",
                            task_id,
                            entry.run_id,
                        )
                    result = AgentResult(
                        status=AgentRunStatus.CANCELLED,
                        output="",
                        error="运行被取消",
                    )
                    await self._finish_run_entry(session_factory, entry.run_id, result)
                    await self._finalize_subtask(session_factory, subtask_id, result)
                    await self._mark_receipt_reconciled(session_factory, entry.run_id)
                    raise
                except Exception as exc:  # noqa: BLE001 - 适配器异常不能拖垮整轮
                    result = AgentResult(
                        status=AgentRunStatus.FAILED,
                        output="",
                        error=f"Agent 运行异常：{exc}",
                    )

                await self._finish_run_entry(session_factory, entry.run_id, result)
                if not self._should_retry(result, current_attempt):
                    break
                # 任务级预算：累计重试次数到顶就停止，防止整单无限重试烧额度。
                if not await self._task_retry_budget_available(task_id, settings):
                    logger.warning(
                        "任务 %s 累计重试已达上限（%d），停止重试",
                        task_id,
                        settings.task_max_retries,
                    )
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
                                on_slot_released=agent_registry.note_run_finished,
                            )
                        break

                used_agents.add(next_agent.id)
                # 指数退避：瞬时错误立刻重打只会撞同一堵墙。
                # 第 n 次重试等 min(base * 2^(n-1), cap) 秒，给上游一点恢复时间。
                backoff = self._retry_backoff_seconds(settings, current_attempt)
                if backoff > 0:
                    await asyncio.sleep(backoff)
                # 审计：重试与 Agent 切换都要留痕，回答「它为什么换了个 Agent」。
                previous_agent_id = entry.agent_id
                switched = next_agent.id != previous_agent_id
                # F2：先把新 run 的所有权状态写进 entry，再尝试非关键审计写入。
                # 审计失败不得让已创建的新 run 失去所有权（否则会永久漏在 running）。
                entry.run_id = new_run.id
                entry.agent_id = next_agent.id
                entry.adapter = next_adapter
                entry.served_capability = next_served
                current_agent = next_agent
                current_attempt += 1
                try:
                    await self._record_retry(
                        session_factory,
                        subtask_id=subtask_id,
                        task_id=task_id,
                        attempt=current_attempt,
                        previous_agent=previous_agent_id,
                        next_agent=next_agent.id,
                        reason=result.error or result.status.value,
                        backoff_seconds=backoff,
                        switched=switched,
                    )
                except Exception as exc:  # noqa: BLE001 - 审计是非关键路径，不阻断已建 run
                    logger.warning(
                        "子任务 %s 重试审计写入失败（继续执行已创建的 run=%s attempt=%d）：%s",
                        subtask_id,
                        new_run.id,
                        current_attempt,
                        exc,
                        exc_info=True,
                    )
                logger.info(
                    "子任务 %s 第 %d 次重试：agent=%s%s（退避 %.1fs）",
                    subtask_id,
                    current_attempt,
                    next_agent.id,
                    "（已切换）" if switched else "",
                    backoff,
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
            try:
                await self._finish_run_entry(session_factory, entry.run_id, result)
            except Exception:  # noqa: BLE001 - 收尾失败交给恢复对账，保留完整异常
                logger.exception(
                    "子任务运行异常后的 run 收尾失败：task=%s subtask=%s run=%s",
                    task_id,
                    subtask_id,
                    entry.run_id,
                )

        await self._finalize_subtask(session_factory, subtask_id, result)
        await self._mark_receipt_reconciled(session_factory, entry.run_id)

    async def _mark_receipt_reconciled(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        run_id: str,
    ) -> None:
        """实时链路已完成该 run 的业务收尾：把对应终态回执标成已处理。

        失败只记 debug 日志：回执恢复对账发现 run 已是终态时会自行收口，
        不会覆盖业务状态，也不会重复结算。
        """
        try:
            from agent.services.result_receipts import ResultReceiptService

            await ResultReceiptService(session_factory).mark_run_reconciled(run_id)
        except Exception as exc:  # noqa: BLE001 - 回执标记失败不影响调度
            logger.debug("标记终态回执已收尾失败：run=%s（%s）", run_id, exc)

    async def settle_recovered_result(
        self,
        run_id: str,
        result: AgentResult,
        *,
        session_factory: async_sessionmaker[AsyncSession] | None = None,
        result_id: str | None = None,
    ) -> RecoveredSettleOutcome:
        """把持久化回执里的终态结果应用到 AgentRun / Subtask（云端重启恢复用）。

        与实时链路完全一致的顺序：
            1. ``finish_run``（run 状态/审计/名额释放）；
            2. 按原 ``_should_retry`` 语义 + 任务级预算判定是否重试：
               - 可重试且状态机允许 → 在同一事务里扣预算并持久化重试意图
                 （``agent_retry_intents``，pending），**不**收尾子任务；
                 后续由 TaskReconciler → dispatch_orchestrated → 启动意图继续执行，
                 再次崩溃也能接着恢复；
               - 否则 → ``_finalize_subtask``（交付验收 + 子任务状态机 + 事件）。

        Returns:
            ``RecoveredSettleOutcome``：applied=False 表示 run 不存在/已终态；
            retry_intent_id 非空表示已决定重试、回执保持未收尾（意图生命周期负责）。
        """
        from agent.db.models import AgentRun

        factory = session_factory or get_session_factory()
        async with factory() as session:
            run = await session.get(AgentRun, run_id)
            if run is None:
                return RecoveredSettleOutcome(applied=False, reason="run 不存在")
            if run.status not in {
                AgentRunStatus.PENDING.value,
                AgentRunStatus.RUNNING.value,
            }:
                return RecoveredSettleOutcome(
                    applied=False, reason=f"run 已是终态（{run.status}）"
                )
            subtask_id = run.subtask_id
            task_id = run.task_id
            agent_id = run.agent_id
            attempt = int(run.attempt or 1)
            subtask = await session.get(Subtask, subtask_id)
            task = await session.get(Task, task_id)
            state_allows_retry = (
                subtask is not None
                and subtask.status == SubtaskStatus.RUNNING.value
                and task is not None
                and task.status == TaskStatus.RUNNING.value
            )

        await self._finish_run_entry(factory, run_id, result)

        if result_id and state_allows_retry and self._should_retry(result, attempt):
            intent_id = await self._decide_recovered_retry(
                task_id=task_id,
                subtask_id=subtask_id,
                run_id=run_id,
                result_id=result_id,
                previous_agent_id=agent_id,
                source_attempt=attempt,
                result=result,
                settings=get_settings(),
                session_factory=factory,
            )
            if intent_id is not None:
                logger.info(
                    "回执恢复：已按原重试策略持久化重试意图（等待调度继续）："
                    "run=%s subtask=%s result=%s intent=%s",
                    run_id,
                    subtask_id,
                    result_id,
                    intent_id,
                )
                return RecoveredSettleOutcome(
                    applied=True, retry_intent_id=intent_id, reason="已持久化重试意图"
                )

        await self._finalize_subtask(factory, subtask_id, result)
        return RecoveredSettleOutcome(applied=True, reason="已按终态收尾")

    async def _decide_recovered_retry(
        self,
        *,
        task_id: str,
        subtask_id: str,
        run_id: str,
        result_id: str,
        previous_agent_id: str,
        source_attempt: int,
        result: AgentResult,
        settings: Settings,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> str | None:
        """恢复重试决策：复用原退避/换人规则，并把决策落成持久化重试意图。

        预算扣减与意图写入在 ``RetryIntentService.decide`` 的同一事务里完成，
        任务已取消/已收尾或预算耗尽时不会产生意图。
        """
        backoff = self._retry_backoff_seconds(settings, source_attempt)
        # 与原实时链路一致：只有「没有副作用（artifacts）」才允许换 Agent
        switchable = not bool(result.artifacts or [])
        reason = result.error or result.status.value
        store = RetryIntentService(session_factory)
        intent_id, note = await store.decide(
            task_id=task_id,
            subtask_id=subtask_id,
            source_run_id=run_id,
            result_id=result_id,
            previous_agent_id=previous_agent_id,
            attempt=source_attempt + 1,
            reason=reason,
            switchable=switchable,
            backoff_seconds=backoff,
            max_retries=settings.task_max_retries,
        )
        if intent_id is None and note.startswith("子任务已有其他活动重试意图"):
            # 另一个意图仍拥有该子任务：不能把当前结果当成最终失败收尾，
            # 否则 _finalize_subtask 会间接作废真正拥有执行权的旧意图。
            raise RuntimeError(
                f"恢复重试决策遇到活动意图冲突，保持回执待恢复：{note}"
            )
        if intent_id is None:
            logger.warning(
                "恢复重试决策未落库（按终态收尾）：task=%s subtask=%s run=%s result=%s 原因=%s",
                task_id,
                subtask_id,
                run_id,
                result_id,
                note,
            )
            return None
        return intent_id

    @staticmethod
    def _retry_backoff_seconds(settings: Settings, attempt: int) -> float:
        """指数退避：第 n 次重试等 min(base * 2^(n-1), cap) 秒（实时/恢复共用）。"""
        base = float(settings.retry_backoff_base_seconds)
        cap = float(settings.retry_backoff_max_seconds)
        factor = 2.0 ** max(0, attempt - 1)
        return float(min(base * factor, cap))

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
        source_run_id: str | None = None,
        new_run_id: str | None = None,
        result_id: str | None = None,
        budget_remaining: int | None = None,
        recovered: bool = False,
    ) -> None:
        """记录一次重试（含是否切换 Agent），写执行日志并推事件。

        为什么单独记：失败恢复最常被问的两件事是「为什么重试」「为什么换了 Agent」。
        只在 logger 里写，用户在 Web/APP 上看不到；必须进 execution_logs 才能查询。

        Phase 3：恢复重试额外带上 原run / 新run / result_id / 重试预算剩余，
        全部进同一条 execution_logs（kind=agent_run）+ subtask_retry 事件。
        """
        detail = (
            f"子任务 {subtask_id} 第 {attempt} 次重试：{previous_agent} → {next_agent}"
            f"（{'切换 Agent' if switched else '同 Agent'}，退避 {backoff_seconds:.1f}s）"
            f"，原因：{reason[:200]}"
        )
        if recovered:
            extra: list[str] = []
            if source_run_id:
                extra.append(f"原run={source_run_id}")
            if new_run_id:
                extra.append(f"新run={new_run_id}")
            if result_id:
                extra.append(f"回执={result_id}")
            if budget_remaining is not None:
                extra.append(f"重试预算剩余={budget_remaining}")
            detail = f"恢复重试：{detail}"
            if extra:
                detail = f"{detail}（{'，'.join(extra)}）"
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
            await TaskService(session).finish_run(
                run_id, result, on_slot_released=agent_registry.note_run_finished
            )

    async def _finalize_subtask(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        subtask_id: str,
        result: AgentResult,
    ) -> None:
        """收口子任务；进程 exit 0 不代表交付成功，先做代码侧交付可信度检查。"""
        target = _SUBTASK_FINAL_STATUS.get(result.status, SubtaskStatus.FAILED)
        final_error = result.error
        async with session_factory() as session:
            service = TaskService(session)
            await service.set_subtask_result(subtask_id, result.output)
            subtask = await service.get_subtask(subtask_id)
            if subtask is None:
                return
            if subtask.status != SubtaskStatus.RUNNING.value:
                # 子任务已被其他路径收尾：绝不覆盖状态，但要把遗留重试意图关掉
                await self._complete_retry_intents(
                    session_factory, subtask_id, subtask.status
                )
                return

            if target is SubtaskStatus.COMPLETED:
                task = await service.get_task(subtask.task_id)
                meta = result.meta or {}
                raw_artifacts = result.artifacts or meta.get("artifacts")
                if not isinstance(raw_artifacts, list):
                    nested = meta.get("result")
                    raw_artifacts = nested.get("artifacts") if isinstance(nested, dict) else []
                has_artifacts = any(str(path).strip() for path in raw_artifacts or [])
                reason = suspicious_output_reason(
                    result.output,
                    task.user_input if task is not None else "",
                    subtask.capability or "",
                    has_artifacts,
                    result.exit_code,
                )
                blocking_reason = blocking_delivery_failure_reason(
                    result.output, has_artifacts, result.exit_code
                )
                if blocking_reason:
                    # 只有明确无法读取输入、空产出或非零退出码才阻断依赖阶段。
                    # 把 Agent 原始产出一并留在错误里，排障时不必再猜命中的规则。
                    target = SubtaskStatus.FAILED
                    final_error = (
                        f"交付验收失败：{blocking_reason}；"
                        f"Agent 原始产出：{truncate(result.output or '', 400)}"
                    )
                    if result.error:
                        final_error += f"；Agent 错误：{result.error}"
                    await service.add_log(
                        subtask.task_id,
                        f"子任务「{subtask.title}」进程已结束，但交付验收未通过：{final_error}",
                        level="error",
                        kind="agent_run",
                    )
                    logger.warning(
                        "子任务 %s 进程完成但交付验收失败：%s",
                        subtask_id,
                        blocking_reason,
                    )
                elif reason:
                    # 一般可疑产出（例如只读任务未修改文件）保留真实 completed，
                    # 但 ResultService 会在任务汇总时降级，绝不因此给任务整体绿灯。
                    await service.add_log(
                        subtask.task_id,
                        f"子任务「{subtask.title}」进程正常结束，但产出可疑：{reason}",
                        level="warning",
                        kind="agent_run",
                    )
                    logger.warning(
                        "子任务 %s 产出可疑，保留进程状态供汇总降级：%s",
                        subtask_id,
                        reason,
                    )

            try:
                await service.transition_subtask(
                    subtask_id, target, error=final_error
                )
            except StateTransitionError as exc:
                logger.warning("子任务 %s 收尾迁移失败：%s", subtask_id, exc)
                return

            if target is SubtaskStatus.COMPLETED:
                # 事件里默认带结果预览：手机端不用再点进详情才知道这一步干了什么
                preview = _result_preview(result.output)
                message = f"子任务「{subtask.title}」完成"
                if preview:
                    message = f"{message}：{preview}"
                task_event_bus.publish(
                    subtask.task_id,
                    "subtask_completed",
                    message,
                    subtask_id=subtask_id,
                    agent_id=subtask.assigned_agent_id,
                )
            else:
                label = {
                    SubtaskStatus.FAILED: "失败",
                    SubtaskStatus.TIMEOUT: "超时",
                    SubtaskStatus.CANCELLED: "已取消",
                }.get(target, target.value)
                detail = f"：{final_error}" if final_error else ""
                task_event_bus.publish(
                    subtask.task_id,
                    "subtask_failed",
                    f"子任务「{subtask.title}」{label}{detail}",
                    subtask_id=subtask_id,
                    agent_id=subtask.assigned_agent_id,
                )

        # 子任务已收尾：关闭它的恢复重试意图（launched→done，pending→aborted）
        await self._complete_retry_intents(session_factory, subtask_id, target.value)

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
        """取消 agents 模式任务：先停 Agent，再把子任务与运行收尾成 cancelled。"""
        session_factory = get_session_factory()
        async with session_factory() as session:
            service = TaskService(session)
            task = await service.get_task(task_id)
            if task is None:
                return "任务不存在"
            if task.status in _TASK_TERMINAL_STATUSES:
                return f"任务已是终态（{task.status}），无法取消"
            try:
                await service.transition(task, TaskStatus.CANCELLED)
            except StateTransitionError as exc:
                return f"取消失败：{exc}"

        active = self._active_entries(task_id)
        for entry in active:
            try:
                await entry.adapter.cancel(entry.run_id)
            except Exception:  # noqa: BLE001 - 取消失败不能静默，仍继续收尾其他 run
                logger.exception(
                    "取消任务时适配器停止失败：task=%s run=%s",
                    task_id,
                    entry.run_id,
                )

        run_tasks = [entry.task for entry in active if entry.task is not None]
        if run_tasks:
            _done, pending = await asyncio.wait(run_tasks, timeout=5)
            for pending_task in pending:
                pending_task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

        async with session_factory() as session:
            service = TaskService(session)
            await service.cancel_open_runs(
                task_id,
                on_slot_released=agent_registry.note_run_finished,
            )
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

        _active_runs.pop(task_id, None)
        # 取消后绝不能再启动恢复重试：作废该任务下所有未完成的重试意图
        await self._abort_task_intents(task_id, "任务已取消，不再重试")
        task_event_bus.close_task(task_id)
        logger.info("任务 %s 已取消（agents 模式）", task_id)
        return "已取消"

    async def _abort_task_intents(self, task_id: str, reason: str) -> None:
        """任务取消/失败兜底：作废该任务下所有未完成的恢复重试意图。"""
        try:
            await RetryIntentService(get_session_factory()).abort_for_task(
                task_id, reason
            )
        except Exception as exc:  # noqa: BLE001 - 作废失败由对账轮清理
            logger.warning("作废任务恢复重试意图失败：task=%s（%s）", task_id, exc)

    async def _fail_task(self, task_id: str, error: str) -> None:
        """调度异常兜底：收尾运行/子任务，把任务标成 failed（不卡 running）。"""
        session_factory = get_session_factory()
        async with session_factory() as session:
            service = TaskService(session)
            task = await service.get_task(task_id)
            if task is None:
                return
            await service.cancel_open_runs(
                task_id,
                error=error,
                on_slot_released=agent_registry.note_run_finished,
            )
            for subtask in await service.list_subtasks(task_id):
                if subtask.status in _SETTLED_SUBTASK_STATUSES:
                    continue
                try:
                    await service.transition_subtask(
                        subtask.id, SubtaskStatus.FAILED, error=error
                    )
                except StateTransitionError as exc:
                    logger.warning("子任务 %s 兜底失败：%s", subtask.id, exc)
            if task.status not in _TASK_TERMINAL_STATUSES:
                try:
                    await service.finish(task, TaskStatus.FAILED, error=error)
                except StateTransitionError as exc:
                    logger.warning("任务 %s 兜底收尾失败：%s", task_id, exc)
                else:
                    await notify_task_finished(task)
        await self._abort_task_intents(task_id, error)
        _active_runs.pop(task_id, None)
        task_event_bus.close_task(task_id)


dispatcher = TaskDispatcher()
