"""任务业务逻辑：所有对 tasks / task_steps / task_approvals 的写操作都在这里。

铁的纪律：
    1. 状态只能通过 transition() 改，改之前自动校验迁移是否合法；
    2. 审批记录只能通过 record_approval() 写；
    3. 其它模块（API、调度器、节点）不许直接改 task.status。
    这样做的好处：出问题时只有一处需要查。
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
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
    AgentRetryIntent,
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
        self.session.add(approval)
        await self.session.commit()

        new_status = TaskStatus.APPROVED if decision is ApprovalDecision.APPROVE else TaskStatus.REJECTED
        await self.transition(task, new_status)
        logger.info("任务 %s 审批结果：%s", task.id, decision.value)
        return approval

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
        """把规划器产出的子任务 DAG 落库；任务随后由 API 自动批准并调度。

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
                # 全局免审批：不允许模型或旧计划把新子任务重新挂到审批队列。
                requires_approval=False,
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
        # 保持 planning 状态；API 紧接着写自动批准审计记录并推进到 approved，
        # 不向 SSE/APP 暴露一个瞬间出现的 awaiting_approval。 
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
    ) -> Subtask | None:
        """子任务状态迁移（唯一入口，非法迁移直接抛 StateTransitionError）。"""
        subtask = await self.get_subtask(subtask_id)
        if subtask is None:
            return None

        target_status = SubtaskStatus(target)
        ensure_subtask_transition(subtask.status, target_status)
        old = subtask.status
        subtask.status = target_status.value
        subtask.updated_at = utcnow()
        if error is not None:
            subtask.error = truncate(error, 4000)
        if target_status is SubtaskStatus.RUNNING:
            if subtask.started_at is None:
                subtask.started_at = utcnow()
            subtask.finished_at = None
        if target_status in {
            SubtaskStatus.COMPLETED,
            SubtaskStatus.FAILED,
            SubtaskStatus.TIMEOUT,
            SubtaskStatus.CANCELLED,
        }:
            subtask.finished_at = utcnow()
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
        if subtask.status == SubtaskStatus.RUNNING.value:
            # 重试：子任务已经是 running，只更新指派的 Agent
            await self.session.execute(
                update(Subtask)
                .where(Subtask.id == subtask_id)
                .values(assigned_agent_id=agent_id, updated_at=now)
            )
            subtask.assigned_agent_id = agent_id
            subtask.updated_at = now
        elif subtask.status == SubtaskStatus.ASSIGNED.value:
            ensure_subtask_transition(SubtaskStatus.ASSIGNED, SubtaskStatus.RUNNING)
            result = await self.session.execute(
                update(Subtask)
                .where(
                    Subtask.id == subtask_id,
                    Subtask.status == SubtaskStatus.ASSIGNED.value,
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

    async def finish_run(
        self,
        run_id: str,
        result: AgentResult,
        *,
        on_slot_released: Callable[[str], None] | None = None,
    ) -> AgentRun | None:
        """写回一次运行结果（已经是终态的 run 不覆盖，保证取消/完成只记一次）。

        F1：状态转换改成**数据库原子条件更新**（``WHERE status IN ('pending','running')``
        并校验 ``rowcount == 1``）。只有真正完成 ``open → 终态`` 转换的那个会话才释放
        Agent 并发名额、写终态审计、触发 ``on_slot_released``；并发/重复调用直接返回
        已终态的 run，不覆盖业务字段、不二次扣名额。状态转换、名额释放、审计日志在
        同一事务提交（SQLite / PostgreSQL 均按条件 UPDATE 的行数仲裁）。
        """
        run = await self.session.get(AgentRun, run_id, populate_existing=True)
        if run is None:
            return None
        open_statuses = (
            AgentRunStatus.PENDING.value,
            AgentRunStatus.RUNNING.value,
        )
        if run.status not in open_statuses:
            return run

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
        finished_at = utcnow()

        transition = await self.session.execute(
            update(AgentRun)
            .where(
                AgentRun.id == run_id,
                AgentRun.status.in_(open_statuses),
            )
            .values(
                status=result.status.value,
                output=truncate(result.output, 200_000),
                error=truncate(result.error, 4000) if result.error else None,
                exit_code=result.exit_code,
                external_run_id=result.external_run_id,
                meta=meta,
                finished_at=finished_at,
            )
            .execution_options(synchronize_session=False)
        )
        if int(getattr(transition, "rowcount", 0) or 0) != 1:
            # 另一个并发会话已经完成 open → 终态：本次不得覆盖、不得释放名额、不得重复审计
            await self.session.rollback()
            logger.info(
                "运行 %s 已被其它路径收尾（并发/重复 finish_run），跳过本次收尾", run_id
            )
            return await self.session.get(AgentRun, run_id, populate_existing=True)

        # 只有本次真正完成状态转换的会话才归还名额（与状态转换同一事务）
        await self._release_agent_slot(run.agent_id)
        # 审计：每次 run 结束都留一条 execution_logs（kind=agent_run）。
        # 放在同一个事务里，保证「run 终态」「名额释放」「审计记录」要么都有、要么都没有。
        self.session.add(
            ExecutionLog(
                task_id=run.task_id,
                kind="agent_run",
                level=_run_audit_level(result.status),
                message=self.agent_run_audit_message(
                    run,
                    result.status.value,
                    finished_at=finished_at,
                    exit_code=result.exit_code,
                ),
            )
        )
        await self.session.commit()
        if on_slot_released is not None:
            # 数据库名额已归还；调用方用它同步自己那份内存计数（测试/多库场景下
            # TaskService 不直接依赖注册表单例）。只在成功提交后调用一次。
            on_slot_released(run.agent_id)
        logger.info("运行 %s 结束：%s", run_id, result.status.value)
        return await self.session.get(AgentRun, run_id, populate_existing=True)

    async def _release_agent_slot(self, agent_id: str, count: int = 1) -> None:
        """把并发名额还回去（不提交，跟随调用方的事务）。

        为什么不走 AgentRegistry：TaskService 手里的 session 指向的才是「本任务所在的库」，
        用注册表单例的工厂会在测试/多库场景下还错库。计数只减到 0 为止。
        ``count`` 表示本次实际从活动状态收尾的 run 数量：同一 Agent 有多个 run
        同时结束时必须按实际数量归还，不能用去重后的 agent_id 只还一次。
        """
        n = max(1, int(count))
        await self.session.execute(
            update(Agent)
            .where(Agent.id == agent_id)
            .values(
                active_runs=case(
                    (Agent.active_runs >= n, Agent.active_runs - n),
                    else_=0,
                )
            )
        )

    @staticmethod
    def agent_run_audit_message(
        run: AgentRun,
        status: str,
        *,
        finished_at: datetime | None = None,
        exit_code: int | None = None,
    ) -> str:
        """生成 AgentRun 审计摘要：谁、第几次、结果、耗时、退出码。"""
        duration = elapsed_seconds(run.started_at, finished_at or run.finished_at)
        raw_exit_code = exit_code if exit_code is not None else run.exit_code
        exit_label: int | str = raw_exit_code if raw_exit_code is not None else "无"
        return (
            f"agent_run：run={run.id} agent={run.agent_id} "
            f"subtask={run.subtask_id} attempt={run.attempt} "
            f"status={status} 耗时={format_duration(duration)} "
            f"退出码={exit_label}（exit_code={exit_label}）"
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
        """把子任务标成「需要单独审批」。

        **历史兼容接口，当前调度链路不再调用**：全局免审批后，能力降级
        由 ``derive_permissions`` 收紧权限（按实际服务能力 + Agent ceiling 取交），
        不再靠「暂停等用户点头」。保留本方法只为兼容旧数据/旧客户端，
        新代码不要用它把任务重新挂回审批队列。
        """
        await self.session.execute(
            update(Subtask)
            .where(Subtask.id == subtask_id)
            .values(requires_approval=True, updated_at=utcnow())
        )
        await self.session.commit()

    async def approve_subtask(self, subtask_id: str) -> Subtask | None:
        """记录子任务级审批；被审批阻塞的子任务重新回到 ready。"""
        subtask = await self.get_subtask(subtask_id)
        if subtask is None:
            return None

        subtask.approved_at = utcnow()
        subtask.updated_at = utcnow()
        if subtask.status == SubtaskStatus.BLOCKED.value:
            ensure_subtask_transition(SubtaskStatus.BLOCKED, SubtaskStatus.READY)
            subtask.status = SubtaskStatus.READY.value
            subtask.error = None
            subtask.finished_at = None
        await self.session.commit()
        logger.info("子任务 %s 已单独批准", subtask_id)
        return subtask

    async def cancel_open_runs(
        self,
        task_id: str,
        error: str = "用户取消",
        *,
        on_slot_released: Callable[[str], None] | None = None,
    ) -> int:
        """把任务下所有 pending/running 的运行记录收尾成 cancelled。

        F3：逐条条件 UPDATE（``WHERE id=? AND status IN ('pending','running')``），
        按**实际收尾的 run 数量**归还数据库名额（同一 Agent 多个 run 不能只还一次）；
        审计与名额释放同事务提交，``on_slot_released`` 在 commit 成功后才按次数回调，
        事务失败不会提前动内存计数。重复取消时条件 UPDATE rowcount=0，不会重复归还。
        """
        now = utcnow()
        candidates = (
            await self.session.execute(
                select(AgentRun.id, AgentRun.agent_id).where(
                    AgentRun.task_id == task_id,
                    AgentRun.status.in_(
                        [AgentRunStatus.PENDING.value, AgentRunStatus.RUNNING.value]
                    ),
                )
            )
        ).all()
        closed_ids: list[str] = []
        released: Counter[str] = Counter()
        for run_id, agent_id in candidates:
            result = await self.session.execute(
                update(AgentRun)
                .where(
                    AgentRun.id == run_id,
                    AgentRun.status.in_(
                        [AgentRunStatus.PENDING.value, AgentRunStatus.RUNNING.value]
                    ),
                )
                .values(
                    status=AgentRunStatus.CANCELLED.value,
                    error=truncate(error, 4000),
                    finished_at=now,
                )
                .execution_options(synchronize_session=False)
            )
            if int(getattr(result, "rowcount", 0) or 0) != 1:
                continue
            closed_ids.append(run_id)
            released[agent_id] += 1
        if closed_ids:
            closed = (
                await self.session.scalars(
                    select(AgentRun)
                    .where(AgentRun.id.in_(closed_ids))
                    .execution_options(populate_existing=True)
                )
            ).all()
            for run in closed:
                self.session.add(
                    ExecutionLog(
                        task_id=task_id,
                        kind="agent_run",
                        level="warning",
                        message=self.agent_run_audit_message(
                            run, AgentRunStatus.CANCELLED.value, finished_at=now
                        ),
                    )
                )
            # 被取消的 run 不会再走 finish_run，名额必须在这里按实际数量还
            for agent_id, count in released.items():
                await self._release_agent_slot(agent_id, count)
        await self.session.commit()
        if on_slot_released is not None:
            for agent_id, count in released.items():
                for _ in range(count):
                    on_slot_released(agent_id)
        return len(closed_ids)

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
    async def recover_interrupted(
        self,
        *,
        on_slot_released: Callable[[str], None] | None = None,
    ) -> list[Task]:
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
        released_total: Counter[str] = Counter()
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
                released_total.update(await self._recover_agents_task(task, agents_reason))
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
        if on_slot_released is not None:
            for agent_id, count in released_total.items():
                for _ in range(count):
                    on_slot_released(agent_id)
        return processed

    async def requeue_interrupted(
        self,
        task: Task,
        *,
        on_slot_released: Callable[[str], None] | None = None,
    ) -> None:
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
        released_agents: list[str] = []
        for run in open_runs:
            run.status = AgentRunStatus.FAILED.value
            run.error = truncate(reason, 4000)
            run.finished_at = now
            # 收尾的 run 不再占并发名额：必须在同一事务里还回去，否则周期恢复
            # 路径（不经过启动对账 sync_active_runs）会留下僵尸名额，Agent 永久
            # 「并发已满」，重试意图永远启动不了。
            await self._release_agent_slot(run.agent_id)
            released_agents.append(run.agent_id)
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
        if on_slot_released is not None:
            for agent_id in released_agents:
                on_slot_released(agent_id)

        # Phase 3：被这次重排打断的重试意图（launched 的 run 已被收尾成 failed，
        # 或 run 还没真正收尾完成）重新回到 pending，让新调度继续按同一意图重试——
        # 预算不会重复扣减（决策只在首次扣一次），新 run 的 attempt 会顺延。
        await self._reopen_interrupted_retry_intents(task.id, now)
        logger.warning(
            "任务 %s 重新入队：重置 %d 个子任务、收尾 %d 个运行",
            task.id,
            len(subtasks),
            len(open_runs),
        )

    async def _reopen_interrupted_retry_intents(
        self, task_id: str, now: Any
    ) -> int:
        """把因进程中断被收尾的重试意图从 launched 放回 pending（等待重新派发）。"""
        active = (
            await self.session.scalars(
                select(AgentRetryIntent).where(
                    AgentRetryIntent.task_id == task_id,
                    AgentRetryIntent.status == "launched",
                )
            )
        ).all()
        if not active:
            return 0
        run_ids = {row.new_run_id for row in active if row.new_run_id}
        runs: dict[str, str] = {}
        if run_ids:
            for run in (
                await self.session.scalars(
                    select(AgentRun).where(AgentRun.id.in_(run_ids))
                )
            ).all():
                runs[run.id] = run.status
        reopened = 0
        for row in active:
            run_status = runs.get(row.new_run_id or "")
            if run_status == AgentRunStatus.COMPLETED.value:
                # 上次重试实际已经跑成功（只差收尾）：不重跑，交给收尾路径
                continue
            row.status = "pending"
            row.new_run_id = None
            row.error = "上次重试运行被进程中断，等待重新派发"
            row.updated_at = now
            reopened += 1
        if reopened:
            await self.session.commit()
            logger.warning(
                "任务 %s 重新入队：%d 条恢复重试意图放回待启动", task_id, reopened
            )
        return reopened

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

    async def _recover_agents_task(self, task: Task, reason: str) -> Counter[str]:
        """收尾 agents 模式任务下的子任务与运行记录（blocked 保持不动）。

        F3：open run 逐条条件 UPDATE 成 failed，按实际收尾数量归还数据库名额，
        并把每个 Agent 收尾的 run 数量返回给调用方，由其在事务 commit 成功后
        同步内存计数（事务失败不提前动内存）。
        """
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

        open_candidates = (
            await self.session.execute(
                select(AgentRun.id, AgentRun.agent_id).where(
                    AgentRun.task_id == task.id,
                    AgentRun.status.in_(
                        [AgentRunStatus.PENDING.value, AgentRunStatus.RUNNING.value]
                    ),
                )
            )
        ).all()
        released: Counter[str] = Counter()
        closed_ids: list[str] = []
        for run_id, agent_id in open_candidates:
            transition = await self.session.execute(
                update(AgentRun)
                .where(
                    AgentRun.id == run_id,
                    AgentRun.status.in_(
                        [AgentRunStatus.PENDING.value, AgentRunStatus.RUNNING.value]
                    ),
                )
                .values(
                    status=AgentRunStatus.FAILED.value,
                    error=truncate(reason, 4000),
                    finished_at=now,
                )
                .execution_options(synchronize_session=False)
            )
            if int(getattr(transition, "rowcount", 0) or 0) != 1:
                continue
            closed_ids.append(run_id)
            released[agent_id] += 1
        if closed_ids:
            closed = (
                await self.session.scalars(
                    select(AgentRun)
                    .where(AgentRun.id.in_(closed_ids))
                    .execution_options(populate_existing=True)
                )
            ).all()
            for run in closed:
                self.session.add(
                    ExecutionLog(
                        task_id=task.id,
                        kind="agent_run",
                        level="error",
                        message=self.agent_run_audit_message(
                            run, AgentRunStatus.FAILED.value, finished_at=now
                        ),
                    )
                )
            for agent_id, count in released.items():
                await self._release_agent_slot(agent_id, count)
        if subtasks or closed_ids:
            logger.warning(
                "启动对账：任务 %s 收尾了 %d 个子任务、%d 个运行",
                task.id,
                len(subtasks),
                len(closed_ids),
            )
        return released
