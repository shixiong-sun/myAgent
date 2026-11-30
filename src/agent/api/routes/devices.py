"""设备接口：看看哪些执行器在线、各自会什么本领。

规划阶段的能力清单就是从注册表（在线设备）来的，所以这里也是排障入口：
「为什么模型不肯安排步骤」→ 先看这里有没有能力。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from agent.api.deps import require_token
from agent.db.session import session_dep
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
