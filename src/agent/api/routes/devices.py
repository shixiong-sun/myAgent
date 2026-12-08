"""设备接口：看看哪些执行器在线、各自会什么本领。

规划阶段的能力清单就是从注册表（在线设备）来的，所以这里也是排障入口：
「为什么模型不肯安排步骤」→ 先看这里有没有能力。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from agent.api.deps import require_token
from agent.db.session import session_dep
from agent.services.device_manager import DeviceManager
from agent.services.registry import registry
from agent.services.task_service import TaskService

router = APIRouter(prefix="/api/devices", tags=["devices"])


@router.get("")
async def list_devices(
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> list[dict[str, Any]]:
    """设备列表：数据库里的资料 + 内存里的在线状态与能力。"""
    service = TaskService(session)
    devices = await service.list_devices()
    online = {conn.device_id: conn for conn in registry.list()}

    result: list[dict[str, Any]] = []
    for device in devices:
        connection = online.get(device.id)
        capabilities = await service.capabilities_of(device.id)
        result.append(
            {
                "device_id": device.id,
                "name": device.name,
                "hostname": device.hostname,
                "platform": device.platform,
                "online": connection is not None,
                "last_seen_at": device.last_seen_at.isoformat() if device.last_seen_at else None,
                "capabilities": [
                    {
                        "name": cap.name,
                        "description": cap.description,
                        "risk_level": cap.risk_level,
                    }
                    for cap in capabilities
                ],
            }
        )
    return result


@router.get("/{device_id}")
async def get_device(
    device_id: str,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> dict[str, Any]:
    """设备详情（阶段 3）：资料 + 在线态 + 能力 + Agent + 工作区 + 运行快照。"""
    view = await DeviceManager(session).view(device_id)
    if view is None:
        raise HTTPException(status_code=404, detail=f"设备不存在：{device_id}")
    return view


@router.get("/{device_id}/tasks")
async def device_tasks(
    device_id: str,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> list[dict[str, Any]]:
    """任务 → 设备追踪（阶段 3）：这台设备跑过的 AgentRun。"""
    return await DeviceManager(session).tasks_on(device_id)
