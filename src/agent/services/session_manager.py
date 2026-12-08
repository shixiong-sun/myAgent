"""Agent 会话管理（阶段 2）。

为什么要有这一层：
    Adapter 现在是一次性执行工具 —— 跑完就散，Agent 的原生会话能力（claude 的
    session_id、codex 的 thread id）没人接管。SessionManager 负责会话的创建、
    上下文累积、暂停/恢复、中断、人工接管与历史留痕，让 Agent 从「一次性工具」
    变成「可延续的工作伙伴」。

设计边界：
    1. 复用下游原生会话：external_session_id 存 claude/codex 的会话 ID，
       resume 时把它放回 context，由适配器决定是否透传给 CLI —— 不重复造会话机制。
    2. 状态只走 ensure_session_transition()：LLM 不能直接写 status。
    3. 每次状态迁移 / 上下文追加都写 SessionEvent，可回溯。
    4. 人工接管不改 Agent 归属，只置 assigned_to="human"，恢复时清掉。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from agent.core.logging import get_logger
from agent.core.utils import utcnow
from agent.db.models import AgentSession, SessionEvent
from agent.schemas.enums import SessionStatus, ensure_session_transition

logger = get_logger(__name__)

HUMAN_OWNER = "human"


class SessionNotFoundError(ValueError):
    """会话不存在。"""


class SessionManager:
    """Agent 会话生命周期管理：创建 / 保存 / 恢复 / 暂停 / 继续 / 接管 / 历史。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定一个数据库会话。"""
        self.session = session

    async def create(
        self,
        session_id: str,
        agent_id: str,
        *,
        task_id: str | None = None,
        subtask_id: str | None = None,
        external_session_id: str | None = None,
        context: dict[str, Any] | None = None,
    ) -> AgentSession:
        """创建一个 active 会话，并记一条 created 事件。"""
        record = AgentSession(
            id=session_id,
            agent_id=agent_id,
            task_id=task_id,
            subtask_id=subtask_id,
            external_session_id=external_session_id,
            status=SessionStatus.ACTIVE.value,
            context=dict(context or {}),
        )
        self.session.add(record)
        try:
            await self.session.flush()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ValueError(f"会话 id 已存在：{session_id}") from exc
        await self._record_event(session_id, "created", {"agent_id": agent_id})
        return record

    async def get(self, session_id: str) -> AgentSession:
        """按 id 取会话，不存在抛 SessionNotFoundError。"""
        record = await self.session.get(AgentSession, session_id)
        if record is None:
            raise SessionNotFoundError(f"会话不存在：{session_id}")
        return record

    async def find(
        self,
        session_id: str,
    ) -> AgentSession | None:
        """按 id 取会话，不存在返回 None（API 层用）。"""
        return await self.session.get(AgentSession, session_id)

    async def list_sessions(
        self,
        *,
        task_id: str | None = None,
        agent_id: str | None = None,
        status: str | None = None,
    ) -> list[AgentSession]:
        """按条件列会话（全部条件可选，AND 组合）。"""
        stmt = select(AgentSession)
        if task_id is not None:
            stmt = stmt.where(AgentSession.task_id == task_id)
        if agent_id is not None:
            stmt = stmt.where(AgentSession.agent_id == agent_id)
        if status is not None:
            stmt = stmt.where(AgentSession.status == status)
        stmt = stmt.order_by(AgentSession.created_at)
        return list((await self.session.scalars(stmt)).all())

    async def save_context(
        self, session_id: str, patch: dict[str, Any]
    ) -> AgentSession:
        """累积上下文（浅合并），记 context_added 事件。"""
        record = await self.get(session_id)
        context = dict(record.context or {})
        context.update(patch)
        record.context = context
        record.updated_at = utcnow()
        await self._record_event(session_id, "context_added", {"keys": sorted(patch)})
        return record

    async def bind_external_session(
        self, session_id: str, external_session_id: str
    ) -> AgentSession:
        """记下下游 CLI 的原生会话 ID，供后续 resume 用。"""
        record = await self.get(session_id)
        record.external_session_id = external_session_id
        record.updated_at = utcnow()
        await self._record_event(
            session_id, "context_added", {"external_session_id": external_session_id}
        )
        return record

    async def resume_context(self, session_id: str) -> dict[str, Any]:
        """取出可传给下一次 AgentRequest.context 的上下文快照。"""
        record = await self.get(session_id)
        context = dict(record.context or {})
        if record.external_session_id:
            context["external_session_id"] = record.external_session_id
        context["session_id"] = record.id
        return context

    async def pause(self, session_id: str) -> AgentSession:
        """暂停会话（active → paused）。"""
        return await self._transition(session_id, SessionStatus.PAUSED, "paused")

    async def resume(self, session_id: str) -> AgentSession:
        """恢复会话（paused/handed_off → active）。"""
        return await self._transition(session_id, SessionStatus.ACTIVE, "resumed")

    async def interrupt(self, session_id: str) -> AgentSession:
        """中断会话（active/paused/handed_off → interrupted，终态）。"""
        return await self._transition(session_id, SessionStatus.INTERRUPTED, "interrupted")

    async def end(self, session_id: str) -> AgentSession:
        """正常结束会话（→ ended，终态）。"""
        return await self._transition(session_id, SessionStatus.ENDED, "ended")

    async def hand_off(self, session_id: str, owner: str = HUMAN_OWNER) -> AgentSession:
        """人工接管：状态转 handed_off，assigned_to 记为接管人。"""
        record = await self._transition(session_id, SessionStatus.HANDED_OFF, "handed_off")
        record.assigned_to = owner
        record.updated_at = utcnow()
        return record

    async def take_back(self, session_id: str) -> AgentSession:
        """从人工接管取回（handed_off → active），清掉接管人。"""
        record = await self._transition(session_id, SessionStatus.ACTIVE, "resumed")
        record.assigned_to = None
        record.updated_at = utcnow()
        return record

    async def history(self, session_id: str) -> list[SessionEvent]:
        """按时间顺序返回会话事件历史。"""
        stmt = (
            select(SessionEvent)
            .where(SessionEvent.session_id == session_id)
            .order_by(SessionEvent.created_at, SessionEvent.id)
        )
        return list((await self.session.scalars(stmt)).all())

    async def _transition(
        self, session_id: str, target: SessionStatus, event_kind: str
    ) -> AgentSession:
        """统一的状态迁移入口：先校验状态机，再落库，再记事件。"""
        record = await self.get(session_id)
        old_status = record.status
        ensure_session_transition(old_status, target)
        record.status = target.value
        record.updated_at = utcnow()
        if target in (SessionStatus.ENDED, SessionStatus.INTERRUPTED):
            record.ended_at = utcnow()
        await self._record_event(
            session_id, event_kind, {"from": old_status, "to": target.value}
        )
        logger.info("会话 %s 状态迁移 → %s", session_id, target.value)
        return record

    async def _record_event(
        self, session_id: str, kind: str, payload: dict[str, Any]
    ) -> SessionEvent:
        """记一条会话事件。"""
        event = SessionEvent(session_id=session_id, kind=kind, payload=payload)
        self.session.add(event)
        await self.session.flush()
        return event
