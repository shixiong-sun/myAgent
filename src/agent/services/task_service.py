"""任务业务逻辑：所有对 tasks / task_steps / task_approvals 的写操作都在这里。

铁的纪律：
    1. 状态只能通过 transition() 改，改之前自动校验迁移是否合法；
    2. 审批记录只能通过 record_approval() 写；
    3. 其它模块（API、调度器、节点）不许直接改 task.status。
    这样做的好处：出问题时只有一处需要查。
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import timedelta
from typing import Any

from sqlalchemy import case, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from agent.agents.base import AgentResult
from agent.config.settings import get_settings
from agent.core.logging import get_logger
from agent.core.utils import (
    elapsed_seconds,
    format_duration,
    new_id,
    sha256_text,
    truncate,
    utcnow,
)
from agent.db.models import (
    Agent,
    AgentRun,
    Conversation,
    Device,
    DeviceCapability,
    ExecutionEvidence,
    ExecutionLog,
    Memory,
    Message,
    Reminder,
    Subtask,
    Task,
    TaskApproval,
    TaskStep,
    User,
)
from agent.schemas.enums import (
    AgentRunStatus,
    ApprovalDecision,
    StepStatus,
    SubtaskStatus,
    TaskStatus,
    ensure_subtask_transition,
    ensure_transition,
)
from agent.schemas.task import ExecutionPlan, SubtaskPlan
from agent.services.monitor import task_event_bus

logger = get_logger(__name__)

DEFAULT_USER_ID = "user_owner"

# 调度卡在 tasks 表里的 intent 标记。必须与 dispatch_board.CARD_INTENT 一致
# （有测试守着）；这里不直接 import，是因为 dispatch_board 反过来 import 本模块
# 的 DEFAULT_USER_ID，直接引用会绕成循环依赖。
DISPATCH_CARD_INTENT = "dispatch_card"


def _run_audit_level(status: AgentRunStatus) -> str:
    """AgentRun 审计日志的级别：只有成功是 info，取消是 warning，其余 error。"""
    if status is AgentRunStatus.COMPLETED:
        return "info"
    if status is AgentRunStatus.CANCELLED:
        return "warning"
    return "error"


class TaskService:
    """任务相关的一切数据库操作。构造时传入一个 AsyncSession。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定一个数据库会话（调用方负责开/关）。"""
        self.session = session

    # ------------------------------------------------------------ 会话 / 消息
    async def ensure_user(self, user_id: str = DEFAULT_USER_ID) -> User:
        """确保默认用户存在（V1 单用户，建一条记录撑住外键）。

        并发安全：多个请求同时进来时，「先查后插」会一起查不到、一起插入，
        第二个撞 ``users.id`` 唯一约束直接 500（实测同时发 3 个任务必现）。
        这里捕获 IntegrityError 后回滚并重新查询：别人已经建好了，直接用它。
        """
        user = await self.session.get(User, user_id)
        if user is not None:
            return user
        try:
            user = User(id=user_id, name="owner")
            self.session.add(user)
            await self.session.flush()
            return user
        except IntegrityError:
            # 并发下另一个请求先插入了：回滚本事务再回查，返回已有那条
            await self.session.rollback()
            existing = await self.session.get(User, user_id)
            if existing is None:
                raise
            return existing

    async def create_conversation(self, title: str = "新会话") -> Conversation:
        """新建会话。"""
        await self.ensure_user()
        conversation = Conversation(id=new_id("conv"), user_id=DEFAULT_USER_ID, title=truncate(title, 60))
        self.session.add(conversation)
        await self.session.commit()
        return conversation

    async def get_conversation(self, conversation_id: str) -> Conversation | None:
        """按 ID 取会话。"""
        return await self.session.get(Conversation, conversation_id)

    async def add_message(
        self, conversation_id: str, role: str, content: str, meta: dict[str, Any] | None = None
    ) -> Message:
        """记一条消息（用于回看与调试）。"""
        message = Message(
            id=new_id("msg"),
            conversation_id=conversation_id,
            role=role,
            content=content,
            meta=meta or {},
        )
        self.session.add(message)
        await self.session.commit()
        return message

    async def list_conversations(self, limit: int = 20) -> list[tuple[Conversation, int]]:
        """会话列表，附带每个会话的消息条数（给 CLI 的 `xiaoxiao sessions` 用）。

        返回 (会话, 消息条数)。用一次 count 子查询而不是逐条查，避免 N+1。
        """
        from sqlalchemy import func

        rows = await self.session.execute(
            select(Conversation, func.count(Message.id))
            .outerjoin(Message, Message.conversation_id == Conversation.id)
            .group_by(Conversation.id)
            .order_by(Conversation.created_at.desc())
            .limit(limit)
        )
        return [(conversation, int(count)) for conversation, count in rows.all()]

    async def last_conversation(self) -> Conversation | None:
        """最近一个会话（`xiaoxiao chat --last` 用）。"""
        return await self.session.scalar(
            select(Conversation).order_by(Conversation.created_at.desc()).limit(1)
        )

    async def messages_of(self, conversation_id: str, limit: int = 50) -> list[Message]:
        """会话历史消息（按时间正序，只取最后 limit 条）。"""
        rows = await self.session.scalars(
            select(Message)
            .where(Message.conversation_id == conversation_id)
            .order_by(Message.created_at.desc())
            .limit(limit)
        )
        return list(reversed(rows.all()))


    # ---------------------------------------------------------------- 任务
    async def create_task(
        self,
        user_input: str,
        conversation_id: str,
        intent: str = "execute_task",
        idempotency_key: str | None = None,
        *,
        working_directory: str | None = None,
    ) -> Task:
        """建任务。带幂等键时，重复提交返回已存在的那个任务。

        working_directory 可空：规划阶段还没跑时通常不传，规划完成后再由
        set_working_directory() 补写；传了就必须是已校验过的绝对路径。
        """
        if idempotency_key:
            existing = await self.session.scalar(
                select(Task).where(Task.idempotency_key == idempotency_key)
            )
            if existing is not None:
                logger.info("幂等命中，复用任务 %s", existing.id)
                return existing

        task = Task(
            id=new_id("task"),
            conversation_id=conversation_id,
            user_id=DEFAULT_USER_ID,
            user_input=user_input,
            title=truncate(user_input, 80),
            intent=intent,
            status=TaskStatus.PENDING.value,
            # 记下创建时生效的调度模式，审批/取消时据此分流；
            # 之后改环境变量不会让已有任务「换链路」
            orchestrator_mode=get_settings().orchestrator_mode,
            working_directory=working_directory,
            idempotency_key=idempotency_key,
        )
        self.session.add(task)
        await self.session.commit()
        logger.info("任务已创建：%s（%s）", task.id, task.title)
        return task

    async def get_task(self, task_id: str) -> Task | None:
        """按 ID 取任务（steps 会随 selectin 一起加载）。"""
        return await self.session.get(Task, task_id)

    async def set_working_directory(
        self, task: Task, working_directory: str | None
    ) -> Task:
        """记录规划器确认过的工作目录（None 表示沿用 Agent 默认目录）。

        路径安全校验在 planner 侧完成（agents/safety.resolve_working_directory）；
        这里只负责落库，不重复校验。
        """
        task.working_directory = working_directory
        task.updated_at = utcnow()
        await self.session.commit()
        return task

    async def list_tasks(
        self,
        limit: int = 20,
        status: str | None = None,
        *,
        include_cards: bool = False,
    ) -> Sequence[Task]:
        """最近的任务列表。

        默认**不含调度卡**：卡有自己的台账（`xiaoxiao dispatch list`），混进
        「最近任务」会让人分不清「我派的任务」和「团队在做的卡」，手机端的
        任务列表也会一半是卡。
        """
        stmt = select(Task).order_by(Task.created_at.desc()).limit(limit)
        if status:
            stmt = stmt.where(Task.status == status)
        if not include_cards:
            stmt = stmt.where(Task.intent != DISPATCH_CARD_INTENT)
        result = await self.session.scalars(stmt)
        return result.all()

    async def transition(self, task: Task, new_status: TaskStatus) -> Task:
        """状态迁移（唯一入口，非法迁移直接抛 StateTransitionError）。"""
        ensure_transition(task.status, new_status)
        old = task.status
        task.status = new_status.value
        task.updated_at = utcnow()
        if new_status is TaskStatus.RUNNING and task.started_at is None:
            task.started_at = utcnow()
        if new_status is TaskStatus.AWAITING_APPROVAL:
            # 审批暂停期间没有活动调度器；释放租约，避免批准请求落到另一
            # worker 时被旧 worker 的未过期租约挡住，导致任务空等一个 TTL。
            task.lease_owner = None
            task.lease_expires_at = None
            task.heartbeat_at = None
        if new_status in {
            TaskStatus.SUCCEEDED,
            TaskStatus.PARTIAL,
            TaskStatus.FAILED,
            TaskStatus.REJECTED,
            TaskStatus.CANCELLED,
        }:
            task.finished_at = utcnow()
        await self.session.commit()
        logger.info("任务 %s 状态：%s → %s", task.id, old, new_status.value)
        # SSE 进度流：任务每次合法迁移都广播（旧 local 链路同样适用，纯旁路不影响执行）
        task_event_bus.publish(
            task.id,
            "task_status",
            f"任务状态：{old} → {new_status.value}",
        )
        return task

    async def claim_for_dispatch(self, task: Task) -> bool:
        """原子抢占：把 approved 条件更新成 running，只有抢到的那条路径能执行。

        为什么必须是数据库条件更新（不能只靠 asyncio.Lock）：
            旧版是「读状态 → 判断 → 改状态」，两个请求同时进来都会通过；
            而进程内的锁在 uvicorn 多 worker / 多实例部署时完全不起作用。
            `UPDATE ... WHERE status='approved'` 的 rowcount 才是唯一可靠的仲裁：
            只有恰好一行被改到的那次调用算赢，其余全部拿到 0 并主动退出。

        Args:
            task: 已经加载的任务对象（会话内对象会被 refresh 成最新状态）。

        Returns:
            True 表示抢到（任务现在在内存里也是 running）；False 表示没抢到。
        """
        now = utcnow()
        settings = get_settings()
        instance_id = settings.resolved_instance_id
        lease_seconds = max(30, settings.task_reconcile_stale_seconds * 2)
        result = await self.session.execute(
            update(Task)
            .where(
                Task.id == task.id,
                Task.status == TaskStatus.APPROVED.value,
                or_(
                    Task.lease_expires_at.is_(None),
                    Task.lease_expires_at <= now,
                    Task.lease_owner == instance_id,
                ),
            )
            .execution_options(synchronize_session=False)
            .values(
                status=TaskStatus.RUNNING.value,
                lease_owner=instance_id,
                lease_expires_at=now + timedelta(seconds=lease_seconds),
                heartbeat_at=now,
                started_at=task.started_at or now,
                updated_at=now,
            )
        )
        await self.session.commit()
        claimed = int(getattr(result, "rowcount", 0) or 0) == 1
        # 条件更新绕过了 ORM，会话里的 task 仍是旧值：refresh 一次，避免后续判断读脏数据
        await self.session.refresh(task)
        if claimed:
            logger.info("任务 %s 抢占成功：approved → running", task.id)
            task_event_bus.publish(
                task.id,
                "task_status",
                "任务状态：approved → running",
            )
        return claimed

    async def save_plan(self, task: Task, plan: ExecutionPlan) -> Task:
        """保存方案快照 + 落每一步；API 随后自动批准并启动执行。"""
        plan_json = plan.model_dump(mode="json")
        task.plan = plan_json
        # 指纹算在「去掉易变字段之外」的完整 JSON 上，用户批准的就是这一版
        task.plan_hash = sha256_text(str(sorted(plan_json.items())))
        task.title = truncate(plan.title, 120)
        task.risk_level = plan.risk.value

        # 重新落步骤（支持「用户要求改方案后重规划」）
        # 注意：这里绝对不能写 `list(task.steps)` —— 新建的 Task 对象还没加载
        # 关系属性，直接访问会在同步上下文触发 lazy load，抛 MissingGreenlet。
        existing_steps = await self.session.scalars(
            select(TaskStep).where(TaskStep.task_id == task.id)
        )
        for old_step in existing_steps.all():
            await self.session.delete(old_step)
        await self.session.flush()

        for step in plan.steps:
            self.session.add(
                TaskStep(
                    id=new_id("step"),
                    task_id=task.id,
                    seq=step.seq,
                    title=step.title,
                    capability=step.capability,
                    parameters=step.parameters,
                    status=StepStatus.PENDING.value,
                    idempotency_key=f"{task.id}:{step.seq}:{task.plan_hash[:16]}",
                )
            )

        task.updated_at = utcnow()
        await self.session.commit()
        await self.session.refresh(task)
        logger.info("方案已保存：%s（%d 步，指纹 %s）", task.id, len(plan.steps), task.plan_hash[:12])
        return task

    async def mark_planning(self, task: Task) -> Task:
        """进入规划中状态。"""
        if task.status == TaskStatus.PENDING.value:
            await self.transition(task, TaskStatus.PLANNING)
        return task

    # ---------------------------------------------------------------- 审批
    async def record_approval(
        self,
        task: Task,
        decision: ApprovalDecision,
        comment: str = "",
        plan_hash: str | None = None,
        decided_by: str = DEFAULT_USER_ID,
    ) -> TaskApproval:
        """写审批记录，并推进状态。

        Args:
            plan_hash: 用户批准时看到的方案指纹。传了就强制比对，
                       防止「用户批的是旧方案，执行的是新方案」。
        """
        if task.status not in {
            TaskStatus.PLANNING.value,
            TaskStatus.AWAITING_APPROVAL.value,  # 兼容升级前已创建的历史任务
        }:
            raise ValueError(f"任务 {task.id} 当前状态是 {task.status}，不能自动批准")

        effective_hash = plan_hash or task.plan_hash
        if plan_hash and plan_hash != task.plan_hash:
            raise ValueError("方案指纹不匹配：你批准的不是当前方案，请重新查看后再决定")

        approval = TaskApproval(
            id=new_id("appr"),
            task_id=task.id,
            decision=decision.value,
            decided_by=decided_by,
            comment=comment,
            plan_hash=effective_hash,
        )
        new_status = TaskStatus.APPROVED if decision is ApprovalDecision.APPROVE else TaskStatus.REJECTED

        if task.status == TaskStatus.AWAITING_APPROVAL.value:
            # Manual approval must win a database CAS before its audit row is written.
            # A stale request must never revive a task that cancellation already won.
            ensure_transition(task.status, new_status)
            now = utcnow()
            values: dict[str, Any] = {
                "status": new_status.value,
                "updated_at": now,
            }
            if new_status is TaskStatus.REJECTED:
                values["finished_at"] = now
            result = await self.session.execute(
                update(Task)
                .where(
                    Task.id == task.id,
                    Task.status == TaskStatus.AWAITING_APPROVAL.value,
                )
                .values(**values)
                .execution_options(synchronize_session=False)
            )
            if int(getattr(result, "rowcount", 0) or 0) != 1:
                await self.session.rollback()
                await self.session.refresh(task)
                raise ValueError(
                    f"任务 {task.id} 已不处于待审批状态（当前状态：{task.status}）"
                )

            self.session.add(approval)
            await self.session.commit()
            await self.session.refresh(task)
            task_event_bus.publish(
                task.id,
                "task_status",
                f"任务状态：{TaskStatus.AWAITING_APPROVAL.value} → {new_status.value}",
            )
        else:
            # PLANNING is used only by the trusted automatic-approval path.
            self.session.add(approval)
            await self.session.commit()
            await self.transition(task, new_status)

        logger.info("任务 %s 审批结果：%s", task.id, decision.value)
        return approval

    async def pause_for_subtask_approval(self, task: Task) -> bool:
        """Atomically pause a running task; cancellation wins if it changed status first."""
        now = utcnow()
        result = await self.session.execute(
            update(Task)
            .where(
                Task.id == task.id,
                Task.status == TaskStatus.RUNNING.value,
            )
            .values(
                status=TaskStatus.AWAITING_APPROVAL.value,
                updated_at=now,
                lease_owner=None,
                lease_expires_at=None,
                heartbeat_at=None,
            )
            .execution_options(synchronize_session=False)
        )
        await self.session.commit()
        paused = int(getattr(result, "rowcount", 0) or 0) == 1
        await self.session.refresh(task)
        if paused:
            logger.info("任务 %s 因高风险子任务暂停等待审批", task.id)
            task_event_bus.publish(
                task.id,
                "task_status",
                f"任务状态：{TaskStatus.RUNNING.value} → {TaskStatus.AWAITING_APPROVAL.value}",
            )
        return paused

    async def get_valid_approval(self, task: Task) -> TaskApproval | None:
        """取「有效授权」：decision=approve 且指纹与当前方案一致。

        执行器发任务前必须调这个。查不到就绝不能执行。
        """
        approval = await self.session.scalar(
            select(TaskApproval)
            .where(
                TaskApproval.task_id == task.id,
                TaskApproval.decision == ApprovalDecision.APPROVE.value,
                TaskApproval.plan_hash == task.plan_hash,
            )
            .order_by(TaskApproval.created_at.desc())
            .limit(1)
        )
        return approval

    # ---------------------------------------------------------------- 执行
    async def on_step_started(self, task_id: str, seq: int) -> None:
        """标记某步开始执行。"""
        step = await self._get_step(task_id, seq)
        if step is not None:
            step.status = StepStatus.RUNNING.value
            step.started_at = utcnow()
            await self.session.commit()

    async def on_step_finished(
        self,
        task_id: str,
        seq: int,
        ok: bool,
        exit_code: int,
        stdout: str,
        stderr: str,
        duration_ms: int,
        evidence: list[dict[str, Any]] | None = None,
    ) -> None:
        """写回一步的执行结果 + 证据。"""
        step = await self._get_step(task_id, seq)
        if step is None:
            logger.warning("找不到任务 %s 的第 %d 步，结果丢弃", task_id, seq)
            return
        step.status = StepStatus.DONE.value if ok else StepStatus.FAILED.value
        step.exit_code = exit_code
        step.output = truncate(stdout, 8000)
        step.error = truncate(stderr, 4000)
        step.duration_ms = duration_ms
        step.finished_at = utcnow()

        for item in evidence or []:
            content = truncate(str(item.get("content", "")), 8000)
            self.session.add(
                ExecutionEvidence(
                    id=new_id("evi"),
                    task_id=task_id,
                    step_seq=seq,
                    kind=str(item.get("kind", "stdout")),
                    content=content,
                    sha256=sha256_text(content),
                )
            )
        await self.session.commit()

    async def _get_step(self, task_id: str, seq: int) -> TaskStep | None:
        """按 (task_id, seq) 取步骤。"""
        return await self.session.scalar(
            select(TaskStep).where(TaskStep.task_id == task_id, TaskStep.seq == seq)
        )

    async def steps_of(self, task_id: str) -> list[TaskStep]:
        """取任务的全部步骤（按序号）。"""
        result = await self.session.scalars(
            select(TaskStep).where(TaskStep.task_id == task_id).order_by(TaskStep.seq)
        )
        return list(result.all())

    # ---------------------------------------------------------------- 子任务 / 运行记录
    async def store_subtasks(
        self, task_id: str, plans: Sequence[SubtaskPlan]
    ) -> list[Subtask]:
        """把规划器产出的子任务 DAG 落库，并保留每个子任务的独立审批要求。

        为什么需要 ID 映射：
            规划器给的是 s1/s2 这种「本次计划内唯一」的 ID，
            而 subtasks.id 是全局主键。这里换成 sub_xxx，并把 depends_on
            一并翻译成落库后的 ID，否则调度器按依赖查不到人。

        Args:
            task_id: 父任务 ID。
            plans: 已通过 planner 校验的子任务列表。

        Returns:
            落库后的 Subtask 行（按 seq 排序）。
        """
        task = await self.session.get(Task, task_id)
        if task is None:
            raise ValueError(f"任务不存在：{task_id}")

        # 支持「用户要求改方案」后的重新规划：先清掉旧子任务
        existing = await self.session.scalars(
            select(Subtask).where(Subtask.task_id == task_id)
        )
        for row in existing.all():
            await self.session.delete(row)
        await self.session.flush()

        id_map = {plan.id: new_id("sub") for plan in plans}
        rows: list[Subtask] = []
        for seq, plan in enumerate(plans, start=1):
            row = Subtask(
                id=id_map[plan.id],
                task_id=task_id,
                seq=seq,
                title=truncate(plan.title, 200),
                description=plan.description,
                capability=plan.capability,
                dependencies=[id_map[dep] for dep in plan.depends_on],
                # 保留规划器审批请求；服务端风险策略会在落库前补充强制审批标记。
                requires_approval=bool(plan.requires_approval),
                status=SubtaskStatus.PENDING.value,
            )
            self.session.add(row)
            rows.append(row)

        snapshot = {
            "mode": "agents",
            "subtasks": [plan.to_dict() for plan in plans],
        }
        task.plan = snapshot
        task.plan_hash = sha256_text(
            json.dumps(snapshot, ensure_ascii=False, sort_keys=True)
        )
        old_status = task.status
        # 保持 planning 状态；API 随后批准用户的任务目标并启动调度。
        # 若存在高风险子任务，dispatcher 会在普通步骤完成后暂停父任务等待确认。
        task.updated_at = utcnow()
        await self.session.commit()
        if old_status != task.status:
            task_event_bus.publish(
                task.id,
                "task_status",
                f"任务状态：{old_status} → {task.status}",
            )
        logger.info("子任务已保存：%s（%d 个）", task_id, len(rows))
        return rows

    async def list_subtasks(self, task_id: str) -> list[Subtask]:
        """取任务的子任务（按 seq）。populate_existing 保证读到调度器刚写的新状态。"""
        result = await self.session.scalars(
            select(Subtask)
            .where(Subtask.task_id == task_id)
            .order_by(Subtask.seq)
            .execution_options(populate_existing=True)
        )
        return list(result.all())

    async def get_subtask(self, subtask_id: str) -> Subtask | None:
        """按 ID 取子任务（强制从数据库刷新，避免会话内读到旧状态）。"""
        return await self.session.get(Subtask, subtask_id, populate_existing=True)

    async def transition_subtask(
        self,
        subtask_id: str,
        target: SubtaskStatus | str,
        *,
        error: str | None = None,
        expected_status: SubtaskStatus | str | None = None,
        result_text: str | None = None,
    ) -> Subtask | None:
        """子任务状态迁移（唯一入口，非法迁移直接抛 StateTransitionError）。

        Args:
            expected_status: 可选的条件迁移守卫。给出时只有数据库里当前状态
                仍等于该值才执行迁移（条件 UPDATE，rowcount=1 才成功）；否则
                幂等返回 None，不抛异常、不产生重复日志/事件。用于调度器
                「收尾只允许从 running 结算一次」，避免并发/重复收口互相覆盖。
            result_text: 可选的执行结果文本。与状态迁移在同一条件 UPDATE/事务中
                写入，避免未取得收口权的重复调用覆盖先前结果。
        """
        subtask = await self.get_subtask(subtask_id)
        if subtask is None:
            return None

        target_status = SubtaskStatus(target)
        expected = SubtaskStatus(expected_status) if expected_status is not None else None
        if expected is not None and subtask.status != expected.value:
            logger.info(
                "子任务 %s 当前状态 %s（期望 %s），跳过迁移到 %s",
                subtask_id,
                subtask.status,
                expected.value,
                target_status.value,
            )
            return None
        ensure_subtask_transition(subtask.status, target_status)
        old = subtask.status

        def _build_values(now: Any) -> dict[str, Any]:
            values: dict[str, Any] = {
                "status": target_status.value,
                "updated_at": now,
            }
            if error is not None:
                values["error"] = truncate(error, 4000)
            if result_text is not None:
                values["result"] = truncate(result_text, 200_000)
            if target_status is SubtaskStatus.RUNNING:
                if subtask.started_at is None:
                    values["started_at"] = now
                values["finished_at"] = None
            if target_status in {
                SubtaskStatus.COMPLETED,
                SubtaskStatus.FAILED,
                SubtaskStatus.TIMEOUT,
                SubtaskStatus.CANCELLED,
            }:
                values["finished_at"] = now
            return values

        now = utcnow()
        if expected is not None:
            # 条件 UPDATE 保证并发收口只有一个赢家（与 start_run 同一模式）。
            result = await self.session.execute(
                update(Subtask)
                .where(
                    Subtask.id == subtask_id,
                    Subtask.status == expected.value,
                )
                .values(**_build_values(now))
            )
            if int(getattr(result, "rowcount", 0) or 0) != 1:
                await self.session.rollback()
                logger.warning(
                    "子任务 %s 条件迁移未命中（期望 %s → %s），可能已被其他收口路径处理",
                    subtask_id,
                    expected.value,
                    target_status.value,
                )
                return None
            await self.session.commit()
            # 条件 UPDATE 绕过了 ORM，手动同步会话内对象。
            subtask.status = target_status.value
            subtask.updated_at = now
            if error is not None:
                subtask.error = truncate(error, 4000)
            if result_text is not None:
                subtask.result = truncate(result_text, 200_000)
            if target_status is SubtaskStatus.RUNNING:
                if subtask.started_at is None:
                    subtask.started_at = now
                subtask.finished_at = None
            if target_status in {
                SubtaskStatus.COMPLETED,
                SubtaskStatus.FAILED,
                SubtaskStatus.TIMEOUT,
                SubtaskStatus.CANCELLED,
            }:
                subtask.finished_at = now
            logger.info("子任务 %s 状态：%s → %s", subtask_id, old, target_status.value)
            return subtask

        subtask.status = target_status.value
        subtask.updated_at = now
        if error is not None:
            subtask.error = truncate(error, 4000)
        if result_text is not None:
            subtask.result = truncate(result_text, 200_000)
        if target_status is SubtaskStatus.RUNNING:
            if subtask.started_at is None:
                subtask.started_at = now
            subtask.finished_at = None
        if target_status in {
            SubtaskStatus.COMPLETED,
            SubtaskStatus.FAILED,
            SubtaskStatus.TIMEOUT,
            SubtaskStatus.CANCELLED,
        }:
            subtask.finished_at = now
        await self.session.commit()
        logger.info("子任务 %s 状态：%s → %s", subtask_id, old, target_status.value)
        return subtask

    async def start_run(
        self, subtask_id: str, agent_id: str, attempt: int
    ) -> AgentRun | None:
        """原子创建一次运行记录；只有赢家能把子任务推进到 running。

        原子性由两层保证：
            1. 子任务状态的条件 UPDATE（assigned → running）只有 rowcount=1 才算赢；
            2. agent_runs.idempotency_key 唯一约束，同一 (subtask, attempt) 只能插一条。
        重试时子任务仍处于 running：不再改状态，靠唯一幂等键仲裁。

        Returns:
            新创建的 AgentRun；抢不到（已被别的调度路径接管）返回 None。
        """
        subtask = await self.get_subtask(subtask_id)
        if subtask is None:
            return None

        now = utcnow()
        # 子任务开跑不能发生在父任务等待审批、取消或终态时。
        # 保留 approved/planning 等既有测试与受控内部入口语义；真正的调度仍由
        # dispatch_orchestrated 的 approved → running 原子抢占负责。
        parent_active = (
            select(Task.id)
            .where(
                Task.id == subtask.task_id,
                Task.status.notin_(
                    [
                        TaskStatus.AWAITING_APPROVAL.value,
                        TaskStatus.CANCELLING.value,
                        TaskStatus.CANCELLED.value,
                        TaskStatus.REJECTED.value,
                        TaskStatus.FAILED.value,
                        TaskStatus.SUCCEEDED.value,
                        TaskStatus.PARTIAL.value,
                    ]
                ),
            )
            .exists()
        )
        approval_satisfied = or_(
            Subtask.requires_approval.is_(False),
            Subtask.approved_at.is_not(None),
        )
        if subtask.status == SubtaskStatus.RUNNING.value:
            # 重试：子任务已经是 running，只更新指派的 Agent；父任务取消后禁止重试。
            result = await self.session.execute(
                update(Subtask)
                .where(
                    Subtask.id == subtask_id,
                    parent_active,
                    approval_satisfied,
                )
                .values(assigned_agent_id=agent_id, updated_at=now)
            )
            if int(getattr(result, "rowcount", 0) or 0) != 1:
                await self.session.commit()
                return None
            subtask.assigned_agent_id = agent_id
            subtask.updated_at = now
        elif subtask.status == SubtaskStatus.ASSIGNED.value:
            ensure_subtask_transition(SubtaskStatus.ASSIGNED, SubtaskStatus.RUNNING)
            result = await self.session.execute(
                update(Subtask)
                .where(
                    Subtask.id == subtask_id,
                    Subtask.status == SubtaskStatus.ASSIGNED.value,
                    parent_active,
                    approval_satisfied,
                )
                .values(
                    status=SubtaskStatus.RUNNING.value,
                    assigned_agent_id=agent_id,
                    started_at=subtask.started_at or now,
                    updated_at=now,
                )
            )
            if int(getattr(result, "rowcount", 0) or 0) != 1:
                await self.session.commit()
                return None
            # 条件 UPDATE 绕过了 ORM，手动同步会话里的对象
            subtask.status = SubtaskStatus.RUNNING.value
            subtask.assigned_agent_id = agent_id
            subtask.started_at = subtask.started_at or now
            subtask.updated_at = now
        else:
            logger.warning(
                "子任务 %s 当前状态 %s，不能开跑", subtask_id, subtask.status
            )
            return None

        run = AgentRun(
            id=new_id("run"),
            task_id=subtask.task_id,
            subtask_id=subtask_id,
            agent_id=agent_id,
            attempt=attempt,
            status=AgentRunStatus.RUNNING.value,
            started_at=now,
            meta={},
            idempotency_key=f"{subtask_id}:{attempt}",
        )
        self.session.add(run)
        try:
            await self.session.commit()
        except IntegrityError:
            await self.session.rollback()
            logger.warning(
                "子任务 %s 第 %d 次运行已存在，本次不重复执行", subtask_id, attempt
            )
            return None
        logger.info("子任务 %s 开始运行：agent=%s attempt=%d", subtask_id, agent_id, attempt)
        return run
    async def finish_run(self, run_id: str, result: AgentResult) -> AgentRun | None:
        """写回一次运行结果（已经是终态的 run 不覆盖，保证取消/完成只记一次）。"""
        run = await self.session.get(AgentRun, run_id, populate_existing=True)
        if run is None:
            return None
        if run.status not in {
            AgentRunStatus.PENDING.value,
            AgentRunStatus.RUNNING.value,
        }:
            return run

        run.status = result.status.value
        run.output = truncate(result.output, 200_000)
        run.error = truncate(result.error, 4000) if result.error else None
        run.exit_code = result.exit_code
        run.external_run_id = result.external_run_id
        meta = dict(run.meta or {})
        meta.update(result.meta or {})
        # AgentResult.artifacts 是独立字段，之前只更新 meta 会把它丢掉；
        # 汇总要算「改动文件并集」，所以这里显式合并进 meta.artifacts。
        artifacts: list[str] = []
        raw_artifacts = meta.get("artifacts")
        if isinstance(raw_artifacts, list):
            artifacts.extend(str(item) for item in raw_artifacts if str(item).strip())
        for item in result.artifacts or []:
            path = str(item).strip()
            if path and path not in artifacts:
                artifacts.append(path)
        if artifacts:
            meta["artifacts"] = artifacts
        run.meta = meta
        run.finished_at = utcnow()
        # 名额必须在同一个事务里还：run 终态与名额释放要么都发生、要么都不发生
        await self._release_agent_slot(run.agent_id)
        # 审计：每次 run 结束都留一条 execution_logs（kind=agent_run）。
        # 放在同一个事务里，保证「run 终态」和「审计记录」要么都有、要么都没有。
        self.session.add(
            ExecutionLog(
                task_id=run.task_id,
                kind="agent_run",
                level=_run_audit_level(result.status),
                message=self.agent_run_audit_message(run, result.status.value),
            )
        )
        await self.session.commit()
        logger.info("运行 %s 结束：%s", run_id, result.status.value)
        return run

    async def persist_host_result(
        self,
        run_id: str,
        task_id: str,
        device_id: str,
        result: AgentResult,
    ) -> bool:
        """校验来源并持久化 Host 终态；取消后迟到的结果也必须保留。"""
        locked_run = await self.session.execute(
            select(AgentRun)
            .where(AgentRun.id == run_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        run = locked_run.scalar_one_or_none()
        if run is None or run.task_id != task_id:
            return False
        meta = dict(run.meta or {})
        recorded_device_id = str(meta.get("device_id") or "")
        if not recorded_device_id:
            # 兼容旧 run：只有静态 Agent 配置明确绑定了同一设备时才允许补写归属。
            agent = await self.session.get(Agent, run.agent_id)
            configured_device_id = (
                str((agent.config or {}).get("device_id") or "") if agent else ""
            )
            if configured_device_id != device_id:
                return False
            meta["device_id"] = device_id
            run.meta = meta
        elif recorded_device_id != device_id:
            logger.warning(
                "拒绝来源设备不匹配的 Agent 结果：run=%s expected=%s actual=%s",
                run_id,
                recorded_device_id,
                device_id,
            )
            return False

        result_output = truncate(result.output, 200_000)
        durable_payload = {
            "status": result.status.value,
            "output": result_output,
            "error": truncate(result.error, 4000) if result.error else None,
            "exit_code": result.exit_code,
            "external_run_id": result.external_run_id,
            "artifacts": list(result.artifacts or []),
            "meta": result.meta or {},
        }
        if run.status in {
            AgentRunStatus.PENDING.value,
            AgentRunStatus.RUNNING.value,
        }:
            # 把 Host 原始终态回执、子任务输出与 AgentRun 终态放在同一事务提交。
            # 云端若在 ACK 后、调度器处理 Future 前重启，结果汇总也不会丢输出。
            meta["host_result_receipt"] = durable_payload
            run.meta = meta
            subtask = await self.session.get(Subtask, run.subtask_id)
            if subtask is not None:
                if result_output:
                    subtask.result = result_output
                if result.error and not subtask.error:
                    subtask.error = truncate(result.error, 4000)
                subtask.updated_at = utcnow()
            # finish_run 会用 populate_existing 重新读取 AgentRun；先 flush 确保
            # receipt 与子任务输出仍处于同一事务中，不会被刷新覆盖。
            await self.session.flush()
            await self.finish_run(run_id, result)
            return True

        # 新 Host 结果有完整收据；只有所有终态字段完全一致才可 ACK。
        receipt = meta.get("host_result_receipt")
        if receipt is not None:
            return bool(receipt == durable_payload)

        if run.status in {
            AgentRunStatus.CANCELLED.value,
            AgentRunStatus.TIMEOUT.value,
            AgentRunStatus.FAILED.value,
            AgentRunStatus.COMPLETED.value,
        }:
            existing = meta.get("late_result")
            if existing is not None:
                return bool(existing == durable_payload)
            # 云端可能先因取消/超时收口，Host 结果稍后才补到。
            # 保留原终态，只把完整迟到结果另存，不能覆盖审计结论。
            meta["late_result"] = durable_payload
            raw_artifacts = meta.get("artifacts")
            artifacts = list(raw_artifacts) if isinstance(raw_artifacts, list) else []
            for artifact in result.artifacts or []:
                path = str(artifact).strip()
                if path and path not in artifacts:
                    artifacts.append(path)
            if artifacts:
                meta["artifacts"] = artifacts
            run.meta = meta
            if not run.output and result_output:
                run.output = result_output
            if run.exit_code is None:
                run.exit_code = result.exit_code
            # 结果汇总读取 Subtask.result；不能让迟到输出只躺在 AgentRun 里。
            subtask = await self.session.get(Subtask, run.subtask_id)
            if subtask is not None and not subtask.result and result_output:
                subtask.result = result_output
            await self.session.commit()
            return True

        # 兼容其它历史状态的有限字段校验。
        return (
            run.status == result.status.value
            and (run.output or "") == durable_payload["output"]
            and (run.error or None) == durable_payload["error"]
            and run.exit_code == result.exit_code
            and run.external_run_id == result.external_run_id
        )

    async def _release_agent_slot(self, agent_id: str) -> None:
        """把并发名额还回去（不提交，跟随调用方的事务）。

        为什么不走 AgentRegistry：TaskService 手里的 session 指向的才是「本任务所在的库」，
        用注册表单例的工厂会在测试/多库场景下还错库。计数只减到 0 为止。
        """
        await self.session.execute(
            update(Agent)
            .where(Agent.id == agent_id)
            .values(
                active_runs=case(
                    (Agent.active_runs > 0, Agent.active_runs - 1),
                    else_=0,
                )
            )
        )

    @staticmethod
    def agent_run_audit_message(run: AgentRun, status: str) -> str:
        """生成 AgentRun 审计摘要：谁、第几次、结果、耗时、退出码。"""
        duration = elapsed_seconds(run.started_at, run.finished_at)
        exit_code = run.exit_code if run.exit_code is not None else "无"
        return (
            f"agent_run：run={run.id} agent={run.agent_id} "
            f"subtask={run.subtask_id} attempt={run.attempt} "
            f"status={status} 耗时={format_duration(duration)} "
            f"退出码={exit_code}（exit_code={exit_code}）"
        )

    async def set_subtask_result(self, subtask_id: str, text: str) -> None:
        """保存子任务的输出文本（给汇总与人工排查用）。"""
        subtask = await self.get_subtask(subtask_id)
        if subtask is None:
            return
        subtask.result = truncate(text, 200_000)
        subtask.updated_at = utcnow()
        await self.session.commit()

    async def running_run_counts(self) -> dict[str, int]:
        """当前每个 Agent 正在运行的 run 数。"""
        rows = await self.session.execute(
            select(AgentRun.agent_id, func.count(AgentRun.id))
            .where(AgentRun.status == AgentRunStatus.RUNNING.value)
            .group_by(AgentRun.agent_id)
        )
        return {str(agent_id): int(count) for agent_id, count in rows.all()}

    async def next_attempt(self, subtask_id: str) -> int:
        """该子任务下一次运行应该用的 attempt 序号（从 1 开始）。"""
        latest = await self.session.scalar(
            select(func.max(AgentRun.attempt)).where(AgentRun.subtask_id == subtask_id)
        )
        return int(latest or 0) + 1

    async def mark_subtask_requires_approval(self, subtask_id: str) -> None:
        """把子任务标成「需要单独审批」，并清除旧审批时间，确保重新确认。"""
        await self.session.execute(
            update(Subtask)
            .where(Subtask.id == subtask_id)
            .values(requires_approval=True, approved_at=None, updated_at=utcnow())
        )
        await self.session.commit()

    async def approve_subtask(self, subtask_id: str) -> Subtask | None:
        """原子记录子任务审批；仅待审批任务可批准，重复/迟到请求返回 None。"""
        subtask = await self.get_subtask(subtask_id)
        if subtask is None:
            return None

        now = utcnow()
        parent_waiting = (
            select(Task.id)
            .where(
                Task.id == subtask.task_id,
                Task.status == TaskStatus.AWAITING_APPROVAL.value,
            )
            .exists()
        )
        result = await self.session.execute(
            update(Subtask)
            .where(
                Subtask.id == subtask_id,
                Subtask.requires_approval.is_(True),
                Subtask.approved_at.is_(None),
                Subtask.status.in_(
                    [SubtaskStatus.PENDING.value, SubtaskStatus.READY.value]
                ),
                parent_waiting,
            )
            .values(approved_at=now, updated_at=now)
            .execution_options(synchronize_session=False)
        )
        if int(getattr(result, "rowcount", 0) or 0) != 1:
            await self.session.rollback()
            return None

        self.session.add(
            ExecutionLog(
                task_id=subtask.task_id,
                kind="approval",
                level="info",
                message=truncate(f"高风险子任务「{subtask.title}」已通过审批接口确认", 4000),
            )
        )
        await self.session.commit()
        await self.session.refresh(subtask)
        logger.info("子任务 %s 已单独批准", subtask_id)
        return subtask

    async def resume_after_subtask_approvals(self, task_id: str) -> bool:
        """仅当父任务仍在等待审批且没有未批准子任务时，原子恢复调度。"""
        ensure_transition(TaskStatus.AWAITING_APPROVAL, TaskStatus.APPROVED)
        now = utcnow()
        pending_approvals = (
            select(Subtask.id)
            .where(
                Subtask.task_id == task_id,
                Subtask.requires_approval.is_(True),
                Subtask.approved_at.is_(None),
                Subtask.status.in_(
                    [SubtaskStatus.PENDING.value, SubtaskStatus.READY.value]
                ),
            )
            .exists()
        )
        result = await self.session.execute(
            update(Task)
            .where(
                Task.id == task_id,
                Task.status == TaskStatus.AWAITING_APPROVAL.value,
                ~pending_approvals,
            )
            .values(
                status=TaskStatus.APPROVED.value,
                started_at=now,
                lease_owner=None,
                lease_expires_at=None,
                heartbeat_at=None,
                updated_at=now,
            )
            .execution_options(synchronize_session=False)
        )
        if int(getattr(result, "rowcount", 0) or 0) != 1:
            await self.session.rollback()
            return False

        await self.session.commit()
        task_event_bus.publish(
            task_id,
            "task_status",
            "任务状态：awaiting_approval → approved",
        )
        logger.info("任务 %s 的子任务审批已全部完成，恢复调度", task_id)
        return True

    async def runs_requiring_stop_confirmation(self, task_id: str) -> list[AgentRun]:
        """列出尚无持久化停止证明的所有运行，包括已被 Host 结果提前写成终态的记录。"""
        result = await self.session.scalars(
            select(AgentRun)
            .where(AgentRun.task_id == task_id)
            .order_by(AgentRun.started_at, AgentRun.id)
        )
        unresolved: list[AgentRun] = []
        for run in result.all():
            meta = run.meta if isinstance(run.meta, dict) else {}
            stopped = meta.get("stopped")
            if (
                meta.get("stop_confirmed") is True
                or stopped is True
                or (meta.get("cancel_confirmed") is True and stopped is not False)
            ):
                continue
            proven = False
            for key in ("host_result_receipt", "late_result"):
                receipt = meta.get(key)
                receipt_meta = (
                    receipt.get("meta") if isinstance(receipt, dict) else None
                )
                if isinstance(receipt_meta, dict):
                    receipt_stopped = receipt_meta.get("stopped")
                    receipt_cancelled = (
                        receipt_meta.get("cancel_confirmed") is True
                        and receipt_stopped is not False
                    )
                    if receipt_stopped is True or receipt_cancelled:
                        proven = True
                        break
            if not proven:
                unresolved.append(run)
        return unresolved

    async def open_runs_of(self, task_id: str) -> list[AgentRun]:
        """列出仍处于 pending/running 的 AgentRun，供取消收尾前核对远端运行。"""
        result = await self.session.scalars(
            select(AgentRun).where(
                AgentRun.task_id == task_id,
                AgentRun.status.in_(
                    [AgentRunStatus.PENDING.value, AgentRunStatus.RUNNING.value]
                ),
            ).order_by(AgentRun.started_at, AgentRun.id)
        )
        return list(result.all())

    async def cancel_open_runs(self, task_id: str, error: str = "用户取消") -> int:
        """把任务下所有 pending/running 的运行记录收尾成 cancelled。

        条件 UPDATE 保证只动还开着的 run；随后给被这次调用收尾的 run
        各补一条 agent_run 审计（与 finish_run 的审计口径一致）。
        """
        now = utcnow()
        # 该方法只允许在调用方已确认任务内所有 Agent 停止后调用。
        # 把证明写入每条运行记录，覆盖「数据库已收尾 run、任务终态尚未提交」的崩溃窗口。
        all_runs = await self.session.scalars(
            select(AgentRun).where(AgentRun.task_id == task_id)
        )
        for run in all_runs.all():
            meta = dict(run.meta or {})
            meta["stop_confirmed"] = True
            run.meta = meta

        result = await self.session.execute(
            update(AgentRun)
            .where(
                AgentRun.task_id == task_id,
                AgentRun.status.in_(
                    [AgentRunStatus.PENDING.value, AgentRunStatus.RUNNING.value]
                ),
            )
            .values(
                status=AgentRunStatus.CANCELLED.value,
                error=truncate(error, 4000),
                finished_at=now,
            )
        )
        count = int(getattr(result, "rowcount", 0) or 0)
        if count:
            closed = (
                await self.session.scalars(
                    select(AgentRun).where(
                        AgentRun.task_id == task_id,
                        AgentRun.status == AgentRunStatus.CANCELLED.value,
                        AgentRun.finished_at == now,
                    )
                )
            ).all()
            for run in closed:
                self.session.add(
                    ExecutionLog(
                        task_id=task_id,
                        kind="agent_run",
                        level="warning",
                        message=self.agent_run_audit_message(
                            run, AgentRunStatus.CANCELLED.value
                        ),
                    )
                )
            # 被取消的 run 不会再走 finish_run，名额必须在这里还
            for agent_id in {run.agent_id for run in closed}:
                await self._release_agent_slot(agent_id)
        await self.session.commit()
        return count

    async def add_log(
        self,
        task_id: str,
        message: str,
        level: str = "info",
        step_seq: int | None = None,
        device_id: str | None = None,
        kind: str = "log",
    ) -> None:
        """写一条执行日志。kind=agent_run 表示一条 AgentRun 审计记录。"""
        self.session.add(
            ExecutionLog(
                task_id=task_id,
                step_seq=step_seq,
                device_id=device_id,
                kind=kind,
                level=level,
                message=truncate(message, 4000),
            )
        )
        await self.session.commit()

    async def logs_of(
        self, task_id: str, limit: int = 200, after_id: int = 0
    ) -> list[ExecutionLog]:
        """按 id 游标分页取任务日志，避免日志超过单页上限后无法查看。"""
        query = select(ExecutionLog).where(ExecutionLog.task_id == task_id)
        if after_id > 0:
            query = query.where(ExecutionLog.id > after_id)
        result = await self.session.scalars(
            query.order_by(ExecutionLog.id).limit(max(1, min(limit, 1000)))
        )
        return list(result.all())

    async def evidence_of(self, task_id: str) -> list[ExecutionEvidence]:
        """取任务的全部证据。"""
        result = await self.session.scalars(
            select(ExecutionEvidence).where(ExecutionEvidence.task_id == task_id).order_by(ExecutionEvidence.id)
        )
        return list(result.all())

    async def finish(self, task: Task, status: TaskStatus, report: str = "", error: str = "") -> Task:
        """收尾：写汇报/错误并迁移到终态。"""
        task.report = report
        task.error = truncate(error, 4000)
        await self.transition(task, status)
        return task

    # ---------------------------------------------------------------- 设备
    async def upsert_device(
        self,
        device_id: str,
        name: str,
        hostname: str,
        platform: str,
        capabilities: list[dict[str, Any]],
        *,
        agent_ids: list[str] | None = None,
        active_runs: list[str] | None = None,
        system_info: dict[str, Any] | None = None,
        permission_ceiling: dict[str, Any] | None = None,
        supports_workspaces: bool = False,
    ) -> Device:
        """注册或更新设备信息与能力清单（阶段 3：补充系统信息/Agent/权限/运行快照）。"""
        device = await self.session.get(Device, device_id)
        if device is None:
            device = Device(id=device_id, name=name, hostname=hostname, platform=platform)
            self.session.add(device)
        device.name = name or device.name
        device.hostname = hostname or device.hostname
        device.platform = platform or device.platform
        device.status = "online"
        device.last_seen_at = utcnow()
        # 新字段：有上报就覆盖，没上报保持原值（老执行器不传时兼容）
        if agent_ids is not None:
            device.agent_ids = list(agent_ids)
        if active_runs is not None:
            device.active_runs = list(active_runs)
        if system_info is not None:
            device.system_info = dict(system_info)
        if permission_ceiling is not None:
            device.permission_ceiling = dict(permission_ceiling)
        device.supports_workspaces = bool(supports_workspaces)
        await self.session.flush()

        # 能力先清后写，保证与执行器上报的完全一致
        existing = await self.session.scalars(
            select(DeviceCapability).where(DeviceCapability.device_id == device_id)
        )
        for row in existing.all():
            await self.session.delete(row)
        await self.session.flush()

        for cap in capabilities:
            self.session.add(
                DeviceCapability(
                    id=new_id("cap"),
                    device_id=device_id,
                    name=str(cap.get("name", "")),
                    description=str(cap.get("description", "")),
                    risk_level=str(cap.get("risk_level", "low")),
                    parameters_schema=cap.get("parameters", {}) or {},
                )
            )
        await self.session.commit()
        return device

    async def set_device_offline(self, device_id: str) -> None:
        """执行器断线时置为离线。"""
        device = await self.session.get(Device, device_id)
        if device is not None:
            device.status = "offline"
            device.last_seen_at = utcnow()
            await self.session.commit()

    async def list_devices(self) -> list[Device]:
        """设备列表。"""
        result = await self.session.scalars(select(Device).order_by(Device.created_at))
        return list(result.all())

    async def capabilities_of(self, device_id: str) -> list[DeviceCapability]:
        """某设备的能力清单。"""
        result = await self.session.scalars(
            select(DeviceCapability).where(DeviceCapability.device_id == device_id)
        )
        return list(result.all())

    # ---------------------------------------------------------------- 记忆
    async def set_memory(self, key: str, value: str, scope: str = "global") -> None:
        """写长期记忆（同 key 覆盖）。"""
        row = await self.session.scalar(
            select(Memory).where(
                Memory.user_id == DEFAULT_USER_ID, Memory.scope == scope, Memory.key == key
            )
        )
        if row is None:
            self.session.add(
                Memory(id=new_id("mem"), user_id=DEFAULT_USER_ID, scope=scope, key=key, value=value)
            )
        else:
            row.value = value
            row.updated_at = utcnow()
        await self.session.commit()

    async def get_memories(self, scope: str = "global") -> dict[str, str]:
        """读一份 scope 下的长期记忆。"""
        result = await self.session.scalars(
            select(Memory).where(Memory.user_id == DEFAULT_USER_ID, Memory.scope == scope)
        )
        return {row.key: row.value for row in result.all()}

    async def list_memories(self, scope: str = "global", limit: int = 50) -> list[Memory]:
        """列出记忆行（按更新时间倒序），给 API / CLI 展示用。"""
        result = await self.session.scalars(
            select(Memory)
            .where(Memory.user_id == DEFAULT_USER_ID, Memory.scope == scope)
            .order_by(Memory.updated_at.desc())
            .limit(limit)
        )
        return list(result.all())

    async def delete_memory(self, key: str, scope: str = "global") -> bool:
        """删掉一条记忆；不存在返回 False。"""
        row = await self.session.scalar(
            select(Memory).where(
                Memory.user_id == DEFAULT_USER_ID, Memory.scope == scope, Memory.key == key
            )
        )
        if row is None:
            return False
        await self.session.delete(row)
        await self.session.commit()
        return True

    async def memory_prompt_text(self, limit: int = 20) -> str:
        """把记忆压成提示词片段，注入规划提示词。

        为什么要注入：模型不知道「用户的仓库在 ~/myAgent」「用户偏好短回答」这类事实，
        每次都要靠用户重复说。注入后方案的路径/口径会明显更准。
        """
        rows = await self.list_memories(limit=limit)
        if not rows:
            return "（暂无）"
        return "\n".join(f"- {row.key}：{row.value}" for row in rows)

    # ---------------------------------------------------------------- 提醒
    async def add_reminder(self, text: str, due_at: Any, channel: str = "") -> Reminder:
        """建一条提醒。due_at 必须是带时区的 datetime。"""
        await self.ensure_user()
        reminder = Reminder(
            id=new_id("rem"),
            user_id=DEFAULT_USER_ID,
            text=truncate(text, 500),
            due_at=due_at,
            status="pending",
            channel=channel,
        )
        self.session.add(reminder)
        await self.session.commit()
        logger.info("提醒已创建：%s（%s）", reminder.id, due_at.isoformat())
        return reminder

    async def list_reminders(self, include_done: bool = False, limit: int = 50) -> list[Reminder]:
        """列出提醒（默认只列 pending）。"""
        stmt = select(Reminder).where(Reminder.user_id == DEFAULT_USER_ID)
        if not include_done:
            stmt = stmt.where(Reminder.status == "pending")
        stmt = stmt.order_by(Reminder.due_at).limit(limit)
        result = await self.session.scalars(stmt)
        return list(result.all())

    async def due_reminders(self, now: Any) -> list[Reminder]:
        """取所有已到期、还没推的提醒。"""
        result = await self.session.scalars(
            select(Reminder)
            .where(
                Reminder.user_id == DEFAULT_USER_ID,
                Reminder.status == "pending",
                Reminder.due_at <= now,
            )
            .order_by(Reminder.due_at)
        )
        return list(result.all())

    async def mark_reminder_fired(self, reminder_id: str) -> None:
        """标记提醒已推送（幂等：已经是 fired 就什么都不做）。"""
        reminder = await self.session.get(Reminder, reminder_id)
        if reminder is None or reminder.status != "pending":
            return
        reminder.status = "fired"
        reminder.fired_at = utcnow()
        await self.session.commit()

    async def cancel_reminder(self, reminder_id: str) -> bool:
        """取消一条还没推的提醒。"""
        reminder = await self.session.get(Reminder, reminder_id)
        if reminder is None or reminder.status != "pending":
            return False
        reminder.status = "cancelled"
        await self.session.commit()
        return True

    # ------------------------------------------------------------ 重启对账
    async def recover_interrupted(self) -> list[Task]:
        """启动时对账：把上一个进程留下的「半路任务」收尾。

        为什么必须有：
            调度器的事件循环随进程一起消失，停在 planning/approved/running/verifying/
            aggregating 的任务没有人再推进它们 —— 不处理就永久卡在「执行中」。

        收尾规则：
            - local 旧链路：task_steps 与 Task 保持原行为（failed）；
            - agents 链路：approved/running/aggregating 留给 TaskReconciler，
              等任务租约过期且心跳陈旧后再安全接管；planning 因尚无完整计划而收成 failed；
            - 正在等审批的 blocked 子任务保持不动：审批结果不能因为重启丢失。

        Returns:
            被收尾的任务列表（给启动日志用）。
        """
        stuck_statuses = {
            TaskStatus.PLANNING.value,
            TaskStatus.APPROVED.value,
            TaskStatus.RUNNING.value,
            TaskStatus.VERIFYING.value,
            TaskStatus.AGGREGATING.value,
        }
        tasks = list(
            (await self.session.scalars(select(Task).where(Task.status.in_(stuck_statuses)))).all()
        )
        if not tasks:
            return []

        legacy_reason = "云端重启，任务中断（未执行完，可重新发起）"
        agents_reason = "服务重启中断"
        processed: list[Task] = []
        for task in tasks:
            # agents 模式的 approved/running/aggregating 交给 TaskReconciler。
            # 它会等待任务租约过期并确认心跳陈旧后再接管，避免启动时把仍在运行
            # 的远端 Agent 直接判失败，也避免把任务收成终态后恢复器再也看不到。
            if task.orchestrator_mode == "agents" and task.status in {
                TaskStatus.APPROVED.value,
                TaskStatus.RUNNING.value,
                TaskStatus.AGGREGATING.value,
            }:
                continue

            steps = await self.session.scalars(
                select(TaskStep).where(TaskStep.task_id == task.id)
            )
            for step in steps.all():
                if step.status in {StepStatus.PENDING.value, StepStatus.RUNNING.value}:
                    step.status = StepStatus.FAILED.value
                    step.error = truncate(legacy_reason, 4000)
                    step.finished_at = utcnow()

            if task.orchestrator_mode == "agents":
                await self._recover_agents_task(task, agents_reason)
                target = (
                    TaskStatus.PARTIAL
                    if task.status
                    in {TaskStatus.RUNNING.value, TaskStatus.AGGREGATING.value}
                    else TaskStatus.FAILED
                )
                task.error = (
                    "服务重启中断：任务已收尾，已完成子任务的结果仍可查看"
                    if target is TaskStatus.PARTIAL
                    else agents_reason
                )
            else:
                target = TaskStatus.FAILED
                task.error = legacy_reason

            task.finished_at = utcnow()
            ensure_transition(task.status, target)
            task.status = target.value
            logger.warning(
                "启动对账：任务 %s（%s）被标记为 %s",
                task.id,
                task.title,
                target.value,
            )
            processed.append(task)
        await self.session.commit()
        return processed

    async def requeue_interrupted(self, task: Task) -> None:
        """把中断的 agents 任务重新入队：收尾遗留 run，重置未完成子任务，任务回 approved。

        与 ``recover_interrupted`` 的区别：
            - ``recover_interrupted`` 在**启动时**把任务收成 partial/failed（不重跑，
              因为不知道上一个进程的 Agent 到底做到了哪一步）；
            - 本方法用于**恢复轮询器**在确认「没有任何进程在推进」后主动接管：
              已完成的子任务保留结果，未完成的回到 pending 重新调度，任务回到 approved
              由 ``claim_for_dispatch`` 再次原子抢占。

        安全性：
            - 只重置 assigned/ready/running 的子任务（通过 SUBTASK_REENTRY_TRANSITIONS），
              completed 的子任务不动，避免重复副作用；
            - open 的 agent_run 收成 failed 并写审计，留有「它跑到哪了」的痕迹；
            - 任务若已是终态则直接返回，不做任何改动。
        """
        stuck = {
            TaskStatus.APPROVED.value,
            TaskStatus.RUNNING.value,
            TaskStatus.AGGREGATING.value,
        }
        if task.status not in stuck:
            return

        now = utcnow()
        reason = "进程中断，任务重新入队"
        subtasks = (
            await self.session.scalars(select(Subtask).where(Subtask.task_id == task.id))
        ).all()
        for subtask in subtasks:
            if subtask.status in {
                SubtaskStatus.ASSIGNED.value,
                SubtaskStatus.READY.value,
                SubtaskStatus.RUNNING.value,
            }:
                ensure_subtask_transition(subtask.status, SubtaskStatus.PENDING)
                subtask.status = SubtaskStatus.PENDING.value
                subtask.assigned_agent_id = None
                subtask.error = None
                subtask.started_at = None
                subtask.finished_at = None
                subtask.updated_at = now

        open_runs = (
            await self.session.scalars(
                select(AgentRun).where(
                    AgentRun.task_id == task.id,
                    AgentRun.status.in_(
                        [AgentRunStatus.PENDING.value, AgentRunStatus.RUNNING.value]
                    ),
                )
            )
        ).all()
        for run in open_runs:
            run.status = AgentRunStatus.FAILED.value
            run.error = truncate(reason, 4000)
            run.finished_at = now
            self.session.add(
                ExecutionLog(
                    task_id=task.id,
                    kind="agent_run",
                    level="warning",
                    message=self.agent_run_audit_message(
                        run, AgentRunStatus.FAILED.value
                    ),
                )
            )

        if task.status != TaskStatus.APPROVED.value:
            ensure_transition(task.status, TaskStatus.APPROVED)
            task.status = TaskStatus.APPROVED.value
        task.finished_at = None
        task.updated_at = now
        await self.session.commit()
        logger.warning(
            "任务 %s 重新入队：重置 %d 个子任务、收尾 %d 个运行",
            task.id,
            len(subtasks),
            len(open_runs),
        )

    async def reset_for_retry(self, task: Task) -> bool:
        """手动重跑：把失败/超时/阻塞的子任务重置为 pending，任务回 approved。

        Returns:
            True 表示至少重置了一个子任务（可以重新调度）；False 表示没有可重跑的。

        与 ``requeue_interrupted`` 的差别：
            - 那个处理「进程中断」的 running/assigned，且保留 completed；
            - 这个处理「已经失败/超时/被阻塞」的终态子任务，把它们拉回可执行。
        两者的共同点：completed 子任务一律保留，不重复副作用。
        """
        retryable = {
            SubtaskStatus.FAILED.value,
            SubtaskStatus.TIMEOUT.value,
            SubtaskStatus.BLOCKED.value,
        }
        now = utcnow()
        subtasks = (
            await self.session.scalars(select(Subtask).where(Subtask.task_id == task.id))
        ).all()
        reset_count = 0
        for subtask in subtasks:
            if subtask.status not in retryable:
                continue
            ensure_subtask_transition(subtask.status, SubtaskStatus.PENDING)
            subtask.status = SubtaskStatus.PENDING.value
            subtask.error = None
            subtask.result = None
            subtask.assigned_agent_id = None
            subtask.started_at = None
            subtask.finished_at = None
            subtask.updated_at = now
            reset_count += 1

        if reset_count == 0:
            await self.session.commit()
            return False

        if task.status != TaskStatus.APPROVED.value:
            ensure_transition(task.status, TaskStatus.APPROVED)
            task.status = TaskStatus.APPROVED.value
        # 预算重新起算：上次的耗时与重试不该把这次卡死
        task.finished_at = None
        task.started_at = None
        task.error = ""
        task.retry_count = 0
        task.updated_at = now
        await self.session.commit()
        logger.warning("任务 %s 手动重跑：重置 %d 个子任务", task.id, reset_count)
        return True

    async def heartbeat(
        self, task_id: str, *, lease_seconds: int | None = None
    ) -> bool:
        """刷新任务心跳与租约；租约已被别的实例持有时拒绝续约。"""
        now = utcnow()
        settings = get_settings()
        instance_id = settings.resolved_instance_id
        ttl = lease_seconds or max(30, settings.task_reconcile_stale_seconds * 2)
        result = await self.session.execute(
            update(Task)
            .where(
                Task.id == task_id,
                or_(Task.lease_owner.is_(None), Task.lease_owner == instance_id),
            )
            .values(
                lease_owner=instance_id,
                heartbeat_at=now,
                lease_expires_at=now + timedelta(seconds=ttl),
                updated_at=now,
            )
        )
        await self.session.commit()
        return int(getattr(result, "rowcount", 0) or 0) == 1

    async def _recover_agents_task(self, task: Task, reason: str) -> None:
        """收尾 agents 模式任务下的子任务与运行记录（blocked 保持不动）。"""
        now = utcnow()
        recoverable = {
            SubtaskStatus.PENDING.value,
            SubtaskStatus.READY.value,
            SubtaskStatus.ASSIGNED.value,
            SubtaskStatus.RUNNING.value,
        }

        subtasks = (
            await self.session.scalars(
                select(Subtask).where(Subtask.task_id == task.id)
            )
        ).all()
        for subtask in subtasks:
            if subtask.status not in recoverable:
                # blocked（等待审批）与终态子任务不碰
                continue
            ensure_subtask_transition(subtask.status, SubtaskStatus.FAILED)
            subtask.status = SubtaskStatus.FAILED.value
            subtask.error = truncate(reason, 4000)
            subtask.updated_at = now
            subtask.finished_at = now

        open_runs = (
            await self.session.scalars(
                select(AgentRun).where(
                    AgentRun.task_id == task.id,
                    AgentRun.status.in_(
                        [AgentRunStatus.PENDING.value, AgentRunStatus.RUNNING.value]
                    ),
                )
            )
        ).all()
        for run in open_runs:
            run.status = AgentRunStatus.FAILED.value
            run.error = truncate(reason, 4000)
            run.finished_at = now
            # 审计：被重启中断的 run 也要留一条记录，方便回答「它跑到哪了」
            self.session.add(
                ExecutionLog(
                    task_id=task.id,
                    kind="agent_run",
                    level="error",
                    message=self.agent_run_audit_message(
                        run, AgentRunStatus.FAILED.value
                    ),
                )
            )
        if subtasks or open_runs:
            logger.warning(
                "启动对账：任务 %s 收尾了 %d 个子任务、%d 个运行",
                task.id,
                len(subtasks),
                len(open_runs),
            )
