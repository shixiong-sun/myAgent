"""Agent 注册表接口：看看有哪些 Agent、各自会什么、当前负载多少。

手机端与 CLI 只依赖这些接口；真正的适配器与运行细节在 B2 接入。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from agent.agents.capability import CAPABILITY_DESCRIPTIONS
from agent.agents.registry import agent_registry
from agent.api.deps import require_token
from agent.core.utils import utcnow
from agent.db.models import Agent, AgentRun
from agent.db.session import session_dep
from agent.schemas.enums import AgentRunStatus

router = APIRouter(prefix="/api/agents", tags=["agents"])


async def _running_counts(session: AsyncSession) -> dict[str, int]:
    """每个 Agent 当前 running run 数。"""
    rows = await session.execute(
        select(AgentRun.agent_id, func.count(AgentRun.id))
        .where(AgentRun.status == AgentRunStatus.RUNNING.value)
        .group_by(AgentRun.agent_id)
    )
    return {str(agent_id): int(count) for agent_id, count in rows.all()}


def _serialize(agent: Agent, running: int) -> dict[str, Any]:
    """把 ORM 行转成 API 输出（能力同时给中文说明，方便客户端展示）。"""
    capabilities = list(agent.capabilities or [])
    return {
        "id": agent.id,
        "name": agent.name,
        "adapter_type": agent.adapter_type,
        "capabilities": capabilities,
        "capability_descriptions": {
            name: CAPABILITY_DESCRIPTIONS.get(name, "") for name in capabilities
        },
        "enabled": agent.enabled,
        "status": agent.status,
        "max_concurrency": agent.max_concurrency,
        "timeout_seconds": agent.timeout_seconds,
        # 权限上限：手机端/CLI 能看到「这个 Agent 最多能改文件到什么程度」
        "permission_ceiling": dict(agent.permission_ceiling or {}),
        "last_health_at": agent.last_health_at.isoformat() if agent.last_health_at else None,
        "last_error": agent.last_error,
        "load": {
            "running": running,
            "max_concurrency": agent.max_concurrency,
            # active_runs 是数据库级名额计数：并发抢占看的就是它
            "slots": int(agent.active_runs or 0),
        },
    }


@router.get("")
async def list_agents(
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> list[dict[str, Any]]:
    """Agent 列表：状态、能力与当前负载。"""
    agents = list((await session.scalars(select(Agent).order_by(Agent.id))).all())
    running = await _running_counts(session)
    return [_serialize(agent, running.get(agent.id, 0)) for agent in agents]


@router.get("/{agent_id}")
async def get_agent(
    agent_id: str,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> dict[str, Any]:
    """Agent 详情。"""
    agent = await session.get(Agent, agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail=f"Agent 不存在：{agent_id}")
    running = await _running_counts(session)
    return _serialize(agent, running.get(agent.id, 0))


@router.post("/{agent_id}/health")
async def check_health(
    agent_id: str,
    _: None = Depends(require_token),
) -> dict[str, Any]:
    """主动健康检查（B1 检查注册信息，B2 再接进程级探活）。"""
    result = await agent_registry.health(agent_id)
    if result is None:
        raise HTTPException(status_code=404, detail=f"Agent 不存在：{agent_id}")
    return result


async def _set_enabled(
    agent_id: str, enabled: bool, session: AsyncSession
) -> dict[str, Any]:
    """启用 / 禁用 Agent，并同步内存注册表。"""
    agent = await session.get(Agent, agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail=f"Agent 不存在：{agent_id}")

    agent.enabled = enabled
    agent.updated_at = utcnow()
    await session.commit()
    # 注册表是内存快照，改库后必须重载，否则调度器还会把活派给已禁用的 Agent
    await agent_registry.load_from_db()

    running = await _running_counts(session)
    data = _serialize(agent, running.get(agent.id, 0))
    data["message"] = f"Agent {agent_id} 已{'启用' if enabled else '禁用'}"
    return data


@router.post("/{agent_id}/enable")
async def enable_agent(
    agent_id: str,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> dict[str, Any]:
    """启用一个 Agent。"""
    return await _set_enabled(agent_id, True, session)


@router.post("/{agent_id}/disable")
async def disable_agent(
    agent_id: str,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> dict[str, Any]:
    """禁用一个 Agent（正在跑的 run 不受影响，新任务不再派给它）。"""
    return await _set_enabled(agent_id, False, session)
