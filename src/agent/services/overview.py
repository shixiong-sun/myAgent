"""控制中心概览（阶段 7）：把散在各表/各服务的状态聚成一个视图。

为什么单独一层而不是让前端拉 8 个接口：
    - 概览是「一次快照」，前端轮询一次就够，不做 N+1 请求；
    - 聚合口径集中在这里，CLI / Web / 手机端看到的是同一份数字；
    - 不改任何既有接口的响应结构（纯新增读接口，向后兼容）。

口径说明（容易误解的几处）：
    - devices.online 取自进程内连接注册表，不是库里的 status 字段（库里可能是重启前的残值）；
    - tasks 按状态分组计数，包含所有历史任务，方便看「卡在哪个状态」；
    - approvals 只列 awaiting_approval，这是唯一需要人动手的状态。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from agent.core.utils import utcnow
from agent.db.models import Agent, Automation, Device, Memory, Task
from agent.schemas.enums import TaskStatus
from agent.services.event_store import event_store
from agent.services.registry import registry
from agent.tools.registry import tool_registry

# 概览里附带的最近事件条数
RECENT_EVENT_LIMIT = 20
# 待审批列表上限（再多就不适合放在概览里了，去任务列表翻页）
APPROVAL_LIMIT = 20


async def _count_by_status(session: AsyncSession) -> dict[str, int]:
    """任务按状态分组计数；没出现过的状态补 0，前端不用判空。"""
    rows = await session.execute(select(Task.status, func.count()).group_by(Task.status))
    counts = {status.value: 0 for status in TaskStatus}
    for status, count in rows.all():
        counts[str(status)] = int(count)
    return counts


async def _awaiting_approvals(session: AsyncSession) -> list[dict[str, Any]]:
    """待审批任务（最老的排前面：等最久的先处理）。"""
    rows = await session.scalars(
        select(Task)
        .where(Task.status == TaskStatus.AWAITING_APPROVAL.value)
        .order_by(Task.created_at)
        .limit(APPROVAL_LIMIT)
    )
    return [
        {
            "task_id": task.id,
            "user_input": (task.user_input or "")[:200],
            "created_at": task.created_at.isoformat() if task.created_at else None,
        }
        for task in rows.all()
    ]


async def _agent_stats(session: AsyncSession) -> dict[str, Any]:
    """Agent 统计：总数 / 启用数 / 异常数 / 明细（含能力与状态）。"""
    rows = list((await session.scalars(select(Agent).order_by(Agent.id))).all())
    items = [
        {
            "id": agent.id,
            "name": agent.name,
            "adapter_type": agent.adapter_type,
            "enabled": bool(agent.enabled),
            "status": agent.status,
            "capabilities": list(agent.capabilities or []),
            "max_concurrency": agent.max_concurrency,
            "device_id": (agent.config or {}).get("device_id"),
        }
        for agent in rows
    ]
    return {
        "total": len(items),
        "enabled": sum(1 for item in items if item["enabled"]),
        "error": sum(1 for item in items if item["status"] == "error"),
        "items": items,
    }


async def _device_stats(session: AsyncSession) -> dict[str, Any]:
    """设备统计：库里的设备 + 进程内在线连接（在线判断以连接为准）。"""
    rows = list((await session.scalars(select(Device).order_by(Device.id))).all())
    online_ids = {conn.device_id for conn in registry.list()}
    items = [
        {
            "id": device.id,
            "name": device.name,
            "hostname": device.hostname,
            "platform": device.platform,
            "online": device.id in online_ids,
            # 库里 last_seen_at 可能比实际旧（心跳不一定每次都落库），只作参考
            "last_seen_at": device.last_seen_at.isoformat() if device.last_seen_at else None,
            "active_runs": list(device.active_runs or []),
        }
        for device in rows
    ]
    return {
        "total": len(items),
        "online": sum(1 for item in items if item["online"]),
        "items": items,
    }


async def _automation_stats(session: AsyncSession) -> dict[str, Any]:
    """自动化规则统计：总数 / 启用数。"""
    rows = await session.execute(select(Automation.enabled, func.count()).group_by(Automation.enabled))
    enabled = 0
    total = 0
    for flag, count in rows.all():
        total += int(count)
        if flag:
            enabled += int(count)
    return {"total": total, "enabled": enabled}


async def _memory_stats(session: AsyncSession) -> dict[str, Any]:
    """记忆统计：总数 + 按作用域分组（不含已过期：概览只看有效记忆）。"""
    now = utcnow()
    rows = await session.execute(
        select(Memory.scope, func.count())
        .where((Memory.expires_at.is_(None)) | (Memory.expires_at > now))
        .group_by(Memory.scope)
    )
    scopes = {str(scope): int(count) for scope, count in rows.all()}
    return {"total": sum(scopes.values()), "scopes": scopes}


async def _recent_events() -> list[dict[str, Any]]:
    """最近全局事件（只取白名单事件，避免概览被 SSE 明细淹掉）。"""
    try:
        rows = await event_store.replay(limit=RECENT_EVENT_LIMIT, scope="global")
    except Exception:  # noqa: BLE001 - 事件流不可用时概览仍要能出来
        return []
    return [
        {
            "id": row.get("id"),
            "at": row.get("at") or row.get("created_at"),
            "kind": row.get("kind"),
            "level": row.get("level"),
            "task_id": row.get("task_id"),
            "message": (row.get("message") or "")[:200],
        }
        for row in rows
    ]


def _uptime_seconds(started_at: datetime | None) -> int | None:
    """进程已运行秒数；没记录启动时间就返回 None（不猜）。"""
    if started_at is None:
        return None
    delta = utcnow() - started_at
    return max(0, int(delta.total_seconds()))


async def build_overview(
    session: AsyncSession,
    *,
    started_at: datetime | None = None,
    is_leader: bool = False,
) -> dict[str, Any]:
    """组装控制中心概览快照。"""
    tasks = await _count_by_status(session)
    return {
        "at": utcnow().isoformat(),
        "runtime": {
            "uptime_seconds": _uptime_seconds(started_at),
            "leader": is_leader,
        },
        "tasks": {
            "total": sum(tasks.values()),
            "by_status": tasks,
            # 一眼看出「有没有事卡住」：跑着的 + 等审批的 + 等调度的
            "active": tasks[TaskStatus.RUNNING.value]
            + tasks[TaskStatus.PLANNING.value]
            + tasks[TaskStatus.AGGREGATING.value]
            + tasks[TaskStatus.VERIFYING.value],
            "bad": tasks[TaskStatus.FAILED.value] + tasks[TaskStatus.PARTIAL.value],
        },
        "approvals": await _awaiting_approvals(session),
        "agents": await _agent_stats(session),
        "devices": await _device_stats(session),
        "automations": await _automation_stats(session),
        "memories": await _memory_stats(session),
        "tools": {"total": len(tool_registry.catalog())},
        "events": await _recent_events(),
    }
