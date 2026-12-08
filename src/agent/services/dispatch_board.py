"""调度台（DISPATCH）：把「任务卡 → 认领 → 回报」固化成项目自己的能力。

设计取舍（先读这一节，再改代码）：

1. **不新建调度表**。一张卡就是一个 `tasks` 行（`intent="dispatch_card"`），
   卡的「认领单元」是它的唯一一条 `subtasks` 行（`seq=1`，`capability` 记角色）。
   理由是：卡的本质就是一个小任务，另建一套 dispatch_* 表会让
   「卡做完了 → 真正开一个任务」多一次搬运，反而更容易对不上。
2. **Task.status 不参与卡的生命周期**。卡的状态全部从那条 subtask 推导
   （ready=待认领 / assigned|running=进行中 / completed=已交付 / failed=失败），
   这样就不用为卡再造一套 TaskStatus 迁移，也不会把调度台混进用户任务状态机。
3. **抢卡用原子条件 UPDATE**（照 B5 幂等键的写法）：`WHERE status='ready'
   AND assigned_agent_id IS NULL`，看 rowcount 判断是否抢到。
   绝不允许「先 SELECT 看没人抢，再 UPDATE」，那样两个 Agent 同时抢会双赢。
4. 回报同样带 `assigned_agent_id` 条件：只有领取人能交，别人交不进来。
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from agent.core.utils import new_id, truncate, utcnow
from agent.db.models import Conversation, Subtask, Task, User
from agent.schemas.enums import SubtaskStatus, TaskStatus
from agent.services.task_service import DEFAULT_USER_ID

# 卡的识别标记：tasks.intent 取这个值，别的链路一律不认
CARD_INTENT = "dispatch_card"
# 调度台自己用的会话（卡要挂在会话下才能满足外键）
DISPATCH_CONVERSATION_TITLE = "调度台"

# 卡对外的四个状态（CLI 与文档用的是这一套，不是 DB 枚举）
CARD_OPEN = "open"
CARD_CLAIMED = "claimed"
CARD_DONE = "done"
CARD_FAILED = "failed"

CARD_STATUS_LABELS: dict[str, str] = {
    CARD_OPEN: "待认领",
    CARD_CLAIMED: "进行中",
    CARD_DONE: "已交付",
    CARD_FAILED: "已失败",
}

# subtasks.status → 卡状态
_SUBTASK_TO_CARD: dict[str, str] = {
    SubtaskStatus.PENDING.value: CARD_OPEN,
    SubtaskStatus.READY.value: CARD_OPEN,
    SubtaskStatus.ASSIGNED.value: CARD_CLAIMED,
    SubtaskStatus.RUNNING.value: CARD_CLAIMED,
    SubtaskStatus.COMPLETED.value: CARD_DONE,
    SubtaskStatus.FAILED.value: CARD_FAILED,
    SubtaskStatus.TIMEOUT.value: CARD_FAILED,
    SubtaskStatus.CANCELLED.value: CARD_FAILED,
    SubtaskStatus.BLOCKED.value: CARD_OPEN,
}


class CardNotClaimable(Exception):
    """卡不存在、或者已经不是「待认领」状态。"""


class ReportInvalid(CardNotClaimable):
    """交卡四项不合格（分支空 / 没有改动文件 / 门禁不足三行）。

    继承 CardNotClaimable 是为了让 API 层已有的 409 映射直接生效，
    同时测试可以精确断言「是内容不合格」而不是「状态不对」。
    """


MIN_GATE_LINES = 3
MAX_FIELD_CHARS = 500


@dataclass(frozen=True)
class CardSpec:
    """一张任务卡的输入（字段与 DISPATCH-SPEC.md 一一对应）。"""

    round_name: str
    card_id: str
    title: str
    why: str
    acceptance: list[str] = field(default_factory=list)
    timebox_min: int = 60
    branch: str = ""
    role: str = ""
    handle: str = ""


def dispatch_key(round_name: str, card_id: str) -> str:
    """幂等键：同一轮同一张卡重复登记只留一行。

    顺便把它当成「人不小心按了两次 dispatch new」的保险丝。
    """
    return f"dispatch:{round_name}:{card_id}"


def _parse_key(key: str | None) -> tuple[str, str]:
    """幂等键 → (round, card_id)。格式不对就当空卡。"""
    if not key or not key.startswith("dispatch:"):
        return "", ""
    parts = key.split(":", 2)
    if len(parts) != 3:
        return "", ""
    return parts[1], parts[2]


def _card_view(task: Task, sub: Subtask | None) -> dict[str, Any]:
    """ORM 行 → CLI/API 用的卡视图。状态全部从 subtask 推导。"""
    round_name, card_id = _parse_key(task.idempotency_key)
    spec = dict(task.plan or {})
    sub_status = sub.status if sub is not None else ""
    result: dict[str, Any] = {}
    if sub is not None and sub.result:
        try:
            parsed = json.loads(sub.result)
        except (TypeError, ValueError):
            parsed = {"raw": sub.result}
        result = parsed if isinstance(parsed, dict) else {"raw": sub.result}
    return {
        "task_id": task.id,
        "card_id": card_id or spec.get("card_id", ""),
        "round": round_name or spec.get("round", ""),
        "title": spec.get("title", task.title),
        "why": spec.get("why", ""),
        "acceptance": list(spec.get("acceptance") or []),
        "timebox_min": int(spec.get("timebox_min") or 0),
        "branch": spec.get("branch", ""),
        "role": spec.get("role", ""),
        "handle": spec.get("handle", ""),
        "status": _SUBTASK_TO_CARD.get(sub_status, CARD_OPEN),
        "attempts": int(sub.seq) if sub is not None else 0,
        "subtask_id": sub.id if sub is not None else None,
        "owner": sub.assigned_agent_id if sub is not None else None,
        "started_at": sub.started_at.isoformat() if sub is not None and sub.started_at else None,
        "finished_at": sub.finished_at.isoformat() if sub is not None and sub.finished_at else None,
        "report": result,
        "error": sub.error if sub is not None else None,
    }


def _report_items(field_name: str, values: Sequence[str], *, minimum: int) -> list[str]:
    """把交卡字段规整成非空字符串列表，不合格就抛 ReportInvalid。

    为什么要这么严：交卡是「完成任务」的唯一凭据，缺项会让上游把
    「没贴门禁」当成「门禁通过」。历史上 R1-T1 就是在 problems 里
    藏了 5 条缺陷、门禁却全是绿的，看的人只会记住绿。
    """
    items = [str(value).strip() for value in values]
    if len(items) < minimum:
        raise ReportInvalid(
            f"{field_name} 至少要 {minimum} 项，实际 {len(items)} 项"
        )
    for index, item in enumerate(items, start=1):
        if not item:
            raise ReportInvalid(f"{field_name} 第 {index} 项是空的，交卡要贴内容")
        if len(item) > MAX_FIELD_CHARS:
            raise ReportInvalid(
                f"{field_name} 第 {index} 项超过 {MAX_FIELD_CHARS} 字，只贴原始末行"
            )
    return items


def _validate_report(
    *,
    branch: str,
    files: Sequence[str],
    gates: Sequence[str],
    problems: Sequence[str],
) -> tuple[str, list[str], list[str], list[str]]:
    """交卡四项的强校验，返回规整后的值。"""
    if not str(branch).strip():
        raise ReportInvalid("分支名不能为空：没分支就没法回查改动")
    clean_branch = str(branch).strip()
    clean_files = _report_items("改动文件", files, minimum=1)
    clean_gates = _report_items("门禁", gates, minimum=MIN_GATE_LINES)
    clean_problems = _report_items("未解问题", problems, minimum=1)
    return clean_branch, clean_files, clean_gates, clean_problems


class DispatchBoard:
    """调度台的读写入口。所有判断都在这里，API 与 CLI 只做转发。"""

    def __init__(self, session: AsyncSession) -> None:
        """用一个 session 构造：同一请求内的读写共用同一事务。"""
        self.session = session

    # ------------------------------------------------------------ 登记
    async def _conversation_id(self) -> str:
        """取（或建）调度台专用会话。"""
        existing = await self.session.scalar(
            select(Conversation)
            .where(Conversation.title == DISPATCH_CONVERSATION_TITLE)
            .order_by(Conversation.created_at)
            .limit(1)
        )
        if existing is not None:
            return existing.id

        if await self.session.get(User, DEFAULT_USER_ID) is None:
            self.session.add(User(id=DEFAULT_USER_ID, name="owner"))
            await self.session.flush()
        conversation = Conversation(
            id=new_id("conv"), user_id=DEFAULT_USER_ID, title=DISPATCH_CONVERSATION_TITLE
        )
        self.session.add(conversation)
        await self.session.flush()
        return conversation.id

    async def create_card(self, spec: CardSpec) -> tuple[dict[str, Any], bool]:
        """登记一张卡。返回 (卡视图, 是否新建)。重复登记直接返回已有的那张。"""
        key = dispatch_key(spec.round_name, spec.card_id)
        existing = await self.session.scalar(select(Task).where(Task.idempotency_key == key))
        if existing is not None:
            return _card_view(existing, await self._sole_subtask(existing.id)), False

        conversation_id = await self._conversation_id()
        task = Task(
            id=new_id("card"),
            conversation_id=conversation_id,
            user_id=DEFAULT_USER_ID,
            user_input=spec.why or spec.title,
            title=truncate(f"{spec.card_id} · {spec.title}", 80),
            intent=CARD_INTENT,
            status=TaskStatus.PENDING.value,
            orchestrator_mode="agents",
            idempotency_key=key,
            plan={
                "card_id": spec.card_id,
                "round": spec.round_name,
                "title": spec.title,
                "why": spec.why,
                "acceptance": list(spec.acceptance),
                "timebox_min": spec.timebox_min,
                "branch": spec.branch,
                "role": spec.role,
                "handle": spec.handle,
            },
        )
        subtask = Subtask(
            id=new_id("sub"),
            task_id=task.id,
            seq=1,
            title=truncate(spec.title, 200),
            description=spec.why,
            capability=spec.role,
            dependencies=[],
            requires_approval=False,
            # 没有依赖，登记完立刻可认领
            status=SubtaskStatus.READY.value,
        )
        self.session.add_all([task, subtask])
        try:
            await self.session.commit()
        except IntegrityError:
            # 并发登记同一张卡：唯一键挡住了，回读已经存在的那张
            await self.session.rollback()
            existing = await self.session.scalar(
                select(Task).where(Task.idempotency_key == key)
            )
            if existing is None:
                raise
            return _card_view(existing, await self._sole_subtask(existing.id)), False
        return _card_view(task, subtask), True

    # ------------------------------------------------------------ 查询
    async def _sole_subtask(self, task_id: str) -> Subtask | None:
        """卡当前生效的认领单元：seq 最大的那条（旧行留作释放审计）。"""
        return await self.session.scalar(
            select(Subtask).where(Subtask.task_id == task_id).order_by(Subtask.seq.desc()).limit(1)
        )

    async def resolve(self, card_ref: str) -> Task | None:
        """支持三种写法：任务 ID / 幂等键 / 人给的卡号（R1-T1、r1-t1 都行）。"""
        task = await self.session.get(Task, card_ref)
        if task is not None and task.intent == CARD_INTENT:
            return task
        task = await self.session.scalar(
            select(Task).where(Task.idempotency_key == card_ref, Task.intent == CARD_INTENT)
        )
        if task is not None:
            return task
        # 卡号大小写不敏感：R1-T1 / r1-t1 / R1-t1 都指向同一张
        rows = await self.session.scalars(
            select(Task).where(Task.intent == CARD_INTENT).order_by(Task.created_at.desc())
        )
        wanted = card_ref.strip().upper()
        for row in rows.all():
            _, card_id = _parse_key(row.idempotency_key)
            if card_id.strip().upper() == wanted:
                return row
        return None

    async def list_cards(self, round_name: str | None = None) -> list[dict[str, Any]]:
        """所有卡（按登记顺序），可按轮次过滤。"""
        stmt = (
            select(Task)
            .where(Task.intent == CARD_INTENT)
            .order_by(Task.created_at, Task.idempotency_key)
        )
        rows = (await self.session.scalars(stmt)).all()
        views = [_card_view(row, await self._sole_subtask(row.id)) for row in rows]
        if round_name:
            wanted = round_name.strip().upper()
            views = [view for view in views if str(view["round"]).upper() == wanted]
        return views

    async def get_card(self, card_ref: str) -> dict[str, Any] | None:
        """单张卡的视图；卡不存在返回 None。"""
        task = await self.resolve(card_ref)
        if task is None:
            return None
        return _card_view(task, await self._sole_subtask(task.id))

    # ------------------------------------------------------------ 认领
    async def claim(self, card_ref: str, agent_id: str) -> tuple[bool, dict[str, Any]]:
        """抢卡。返回 (是否抢到, 卡视图)。抢不到时视图里就是抢到的那个人。"""
        task = await self.resolve(card_ref)
        if task is None:
            raise CardNotClaimable(f"卡不存在：{card_ref}")
        sub = await self._sole_subtask(task.id)
        if sub is None:
            raise CardNotClaimable(f"卡没有认领单元：{card_ref}")

        now = utcnow()
        # 原子条件更新：状态还得是 ready 且没人认领，才轮得到我
        # DML 走 execute 返回的是 CursorResult，rowcount 是判断「谁抢到」的唯一依据；
        # SQLAlchemy 的类型标注写的是 Result，所以这里显式标 Any。
        updated: Any = await self.session.execute(
            update(Subtask)
            .where(
                Subtask.id == sub.id,
                Subtask.status == SubtaskStatus.READY.value,
                Subtask.assigned_agent_id.is_(None),
            )
            .values(
                assigned_agent_id=agent_id,
                status=SubtaskStatus.ASSIGNED.value,
                started_at=now,
                updated_at=now,
            )
        )
        await self.session.commit()
        won = bool(updated.rowcount)
        await self.session.refresh(sub)
        return won, _card_view(task, sub)

    # ------------------------------------------------------------ 释放
    async def release(
        self,
        card_ref: str,
        *,
        agent_id: str,
        force: bool = False,
        reason: str = "",
    ) -> dict[str, Any]:
        """把卡退回「待认领」：领取人挂了、或卡被抢错了都靠它，不用手改库。

        为什么不直接把那条 subtask 改回 ready：
        `SUBTASK_ALLOWED_TRANSITIONS` 里没有 `assigned/running → ready` 这条边，
        手改等于绕过状态机。这里的做法是把旧认领**合法地取消**（→ cancelled，
        `error` 记原因，留作审计），再新开一条 `seq+1` 的可认领行。
        效果和「退回」一样，但历史查得到「谁在什么时候被释放、为什么」。

        Args:
            card_ref: 卡号 / 任务 ID / 幂等键。
            agent_id: 操作人（默认必须是当前领取人）。
            force: 调度强制释放（领取人已经挂了时用）；仍会记下 reason。
            reason: 释放原因，写进旧行的 error 字段。

        Raises:
            CardNotClaimable: 卡不在认领中、操作人不是领取人、或并发改动。
        """
        task = await self.resolve(card_ref)
        if task is None:
            raise CardNotClaimable(f"卡不存在：{card_ref}")
        sub = await self._sole_subtask(task.id)
        if sub is None:
            raise CardNotClaimable(f"卡没有认领单元：{card_ref}")
        if sub.status not in (SubtaskStatus.ASSIGNED.value, SubtaskStatus.RUNNING.value):
            raise CardNotClaimable(f"卡当前状态是 {sub.status}，不在认领中，不需要释放")
        if not force and sub.assigned_agent_id != agent_id:
            raise CardNotClaimable(
                f"这张卡的领取人是 {sub.assigned_agent_id or '（没人）'}，"
                f"{agent_id} 不能释放；要强制释放请加 --force 并写原因"
            )

        now = utcnow()
        stmt = update(Subtask).where(
            Subtask.id == sub.id,
            Subtask.status.in_(
                [SubtaskStatus.ASSIGNED.value, SubtaskStatus.RUNNING.value]
            ),
        )
        if not force:
            stmt = stmt.where(Subtask.assigned_agent_id == agent_id)
        updated: Any = await self.session.execute(
            stmt.values(
                status=SubtaskStatus.CANCELLED.value,
                error=reason or f"被 {agent_id} 释放",
                finished_at=now,
                updated_at=now,
            )
        )
        if not updated.rowcount:
            await self.session.rollback()
            raise CardNotClaimable("卡在释放过程中被改动了，请重新 dispatch list 确认")

        max_seq = await self.session.scalar(
            select(func.max(Subtask.seq)).where(Subtask.task_id == task.id)
        )
        revived = Subtask(
            id=new_id("sub"),
            task_id=task.id,
            seq=int(max_seq or 0) + 1,
            title=sub.title,
            description=sub.description,
            capability=sub.capability,
            dependencies=[],
            requires_approval=False,
            status=SubtaskStatus.READY.value,
        )
        self.session.add(revived)
        await self.session.commit()
        return _card_view(task, revived)

    # ------------------------------------------------------------ 回报
    async def report(
        self,
        card_ref: str,
        *,
        agent_id: str,
        branch: str,
        files: list[str],
        gates: list[str],
        problems: list[str],
    ) -> dict[str, Any]:
        """交卡：写四个固定项 + 落终态。只有领取人能交。"""
        task = await self.resolve(card_ref)
        if task is None:
            raise CardNotClaimable(f"卡不存在：{card_ref}")
        sub = await self._sole_subtask(task.id)
        if sub is None:
            raise CardNotClaimable(f"卡没有认领单元：{card_ref}")
        if sub.assigned_agent_id != agent_id:
            raise CardNotClaimable(
                f"这张卡的领取人是 {sub.assigned_agent_id or '（没人）'}，不是 {agent_id}"
            )
        if sub.status not in (SubtaskStatus.ASSIGNED.value, SubtaskStatus.RUNNING.value):
            raise CardNotClaimable(f"卡当前状态是 {sub.status}，不能再交")

        branch, files, gates, problems = _validate_report(
            branch=branch, files=files, gates=gates, problems=problems
        )
        payload = {
            "agent": agent_id,
            "branch": branch,
            "files": files,
            "gates": gates,
            "problems": problems,
            "reported_at": utcnow().isoformat(),
        }
        now = utcnow()
        # 先走合法的 ASSIGNED → RUNNING（已经是 running 就跳过），再 RUNNING → COMPLETED。
        # 两步都带 assigned_agent_id 条件，避免回报过程中卡被重新分配。
        await self.session.execute(
            update(Subtask)
            .where(
                Subtask.id == sub.id,
                Subtask.status == SubtaskStatus.ASSIGNED.value,
                Subtask.assigned_agent_id == agent_id,
            )
            .values(status=SubtaskStatus.RUNNING.value, updated_at=now)
        )
        updated: Any = await self.session.execute(
            update(Subtask)
            .where(
                Subtask.id == sub.id,
                Subtask.status == SubtaskStatus.RUNNING.value,
                Subtask.assigned_agent_id == agent_id,
            )
            .values(
                status=SubtaskStatus.COMPLETED.value,
                result=json.dumps(payload, ensure_ascii=False),
                finished_at=now,
                updated_at=now,
            )
        )
        if not updated.rowcount:
            await self.session.rollback()
            raise CardNotClaimable("卡在回报过程中被改动了，请重新 dispatch list 确认")
        task.report = render_report(payload)
        task.updated_at = now
        await self.session.commit()
        await self.session.refresh(sub)
        return _card_view(task, sub)


def render_report(payload: dict[str, Any]) -> str:
    """把回报四项渲染成 Markdown，直接给人看 / 存进 tasks.report。"""
    files = payload.get("files") or []
    gates = payload.get("gates") or []
    problems = payload.get("problems") or []
    lines = [
        f"**分支**：`{payload.get('branch') or '—'}`",
        "",
        "**改动文件**",
        *([f"- `{name}`" for name in files] or ["- （无）"]),
        "",
        "**门禁**",
        *([f"- {gate}" for gate in gates] or ["- （无）"]),
        "",
        "**未解问题**",
        *([f"- {problem}" for problem in problems] or ["- 无"]),
    ]
    return "\n".join(lines)
