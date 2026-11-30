"""任务业务逻辑：所有对 tasks / task_steps / task_approvals 的写操作都在这里。

铁的纪律：
    1. 状态只能通过 transition() 改，改之前自动校验迁移是否合法；
    2. 审批记录只能通过 record_approval() 写；
    3. 其它模块（API、调度器、节点）不许直接改 task.status。
    这样做的好处：出问题时只有一处需要查。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from agent.core.logging import get_logger
from agent.core.utils import new_id, sha256_text, truncate, utcnow
from agent.db.models import (
    Conversation,
    Device,
    DeviceCapability,
    ExecutionEvidence,
    ExecutionLog,
    Memory,
    Message,
    Reminder,
    Task,
    TaskApproval,
    TaskStep,
    User,
)
from agent.schemas.enums import (
    ApprovalDecision,
    StepStatus,
    TaskStatus,
    ensure_transition,
)
from agent.schemas.task import ExecutionPlan

logger = get_logger(__name__)

DEFAULT_USER_ID = "user_owner"


class TaskService:
    """任务相关的一切数据库操作。构造时传入一个 AsyncSession。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定一个数据库会话（调用方负责开/关）。"""
        self.session = session

    # ------------------------------------------------------------ 会话 / 消息
    async def ensure_user(self, user_id: str = DEFAULT_USER_ID) -> User:
        """确保默认用户存在（V1 单用户，建一条记录撑住外键）。"""
        user = await self.session.get(User, user_id)
        if user is None:
            user = User(id=user_id, name="owner")
            self.session.add(user)
            await self.session.flush()
        return user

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
    ) -> Task:
        """建任务。带幂等键时，重复提交返回已存在的那个任务。"""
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
            idempotency_key=idempotency_key,
        )
        self.session.add(task)
        await self.session.commit()
        logger.info("任务已创建：%s（%s）", task.id, task.title)
        return task

    async def get_task(self, task_id: str) -> Task | None:
        """按 ID 取任务（steps 会随 selectin 一起加载）。"""
        return await self.session.get(Task, task_id)

    async def list_tasks(self, limit: int = 20, status: str | None = None) -> Sequence[Task]:
        """最近的任务列表。"""
        stmt = select(Task).order_by(Task.created_at.desc()).limit(limit)
        if status:
            stmt = stmt.where(Task.status == status)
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
        result = await self.session.execute(
            update(Task)
            .where(Task.id == task.id, Task.status == TaskStatus.APPROVED.value)
            .values(
                status=TaskStatus.RUNNING.value,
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
        return claimed

    async def save_plan(self, task: Task, plan: ExecutionPlan) -> Task:
        """保存方案快照 + 落每一步，并把任务推进到「等审批」。"""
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

        if task.status in {TaskStatus.PENDING.value, TaskStatus.PLANNING.value}:
            ensure_transition(task.status, TaskStatus.AWAITING_APPROVAL)
            task.status = TaskStatus.AWAITING_APPROVAL.value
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
        if task.status != TaskStatus.AWAITING_APPROVAL.value:
            raise ValueError(f"任务 {task.id} 当前状态是 {task.status}，不在待审批状态")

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

    async def add_log(
        self,
        task_id: str,
        message: str,
        level: str = "info",
        step_seq: int | None = None,
        device_id: str | None = None,
    ) -> None:
        """写一条执行日志。"""
        self.session.add(
            ExecutionLog(
                task_id=task_id,
                step_seq=step_seq,
                device_id=device_id,
                level=level,
                message=truncate(message, 4000),
            )
        )
        await self.session.commit()

    async def logs_of(self, task_id: str, limit: int = 200) -> list[ExecutionLog]:
        """取任务的执行日志。"""
        result = await self.session.scalars(
            select(ExecutionLog)
            .where(ExecutionLog.task_id == task_id)
            .order_by(ExecutionLog.id)
            .limit(limit)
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
    ) -> Device:
        """注册或更新设备信息与能力清单。"""
        device = await self.session.get(Device, device_id)
        if device is None:
            device = Device(id=device_id, name=name, hostname=hostname, platform=platform)
            self.session.add(device)
        device.name = name or device.name
        device.hostname = hostname or device.hostname
        device.platform = platform or device.platform
        device.status = "online"
        device.last_seen_at = utcnow()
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
        """启动时对账：把上一个进程留下的「半路任务」标成失败。

        为什么必须有：
            调度器的事件循环随进程一起消失，停在 planning/approved/running/verifying
            的任务没有人再推进它们 —— 不处理就永久卡在「执行中」，用户以为还在跑。
            这里统一收尾成 failed，并写清原因，用户可以重新发起。

        Returns:
            被收尾的任务列表（给启动日志用）。
        """
        stuck_statuses = {
            TaskStatus.PLANNING.value,
            TaskStatus.APPROVED.value,
            TaskStatus.RUNNING.value,
            TaskStatus.VERIFYING.value,
        }
        tasks = list(
            (await self.session.scalars(select(Task).where(Task.status.in_(stuck_statuses)))).all()
        )
        if not tasks:
            return []

        reason = "云端重启，任务中断（未执行完，可重新发起）"
        for task in tasks:
            steps = await self.session.scalars(
                select(TaskStep).where(TaskStep.task_id == task.id)
            )
            for step in steps.all():
                if step.status in {StepStatus.PENDING.value, StepStatus.RUNNING.value}:
                    step.status = StepStatus.FAILED.value
                    step.error = truncate(reason, 4000)
                    step.finished_at = utcnow()
            task.error = reason
            task.finished_at = utcnow()
            ensure_transition(task.status, TaskStatus.FAILED)
            task.status = TaskStatus.FAILED.value
            logger.warning("启动对账：任务 %s（%s）被标记为失败", task.id, task.title)
        await self.session.commit()
        return tasks
