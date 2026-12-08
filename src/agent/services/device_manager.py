"""统一设备管理（阶段 3）。

为什么需要这一层：
    设备管理现在散在三处 —— Device 表（资料）、DeviceRegistry（在线连接）、
    TaskService（CRUD）。用户想看「这台设备现在什么状态、能干什么、跑着哪些任务、
    在哪个工作区」要跨三个地方拼。DeviceManager 提供统一视图，并把
    「任务 → 设备」的追踪做成可查询接口。

边界：
    1. 在线状态以 registry 内存表为准（进程重启连接必断），DB 的 status 只做离线快照；
    2. 权限上限取交（设备 ceiling ∧ 请求权限），与 Agent 的 permission_ceiling 同口径；
    3. 任务追踪从 AgentRun / Subtask 反查设备：run.meta.device_id 或 subtrask.assigned 的
       host Agent 所在设备 —— 这里用更简单可靠的口径：AgentRun.meta.device_id。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agent.core.logging import get_logger
from agent.db.models import Agent, AgentRun, Device, DeviceCapability, Workspace
from agent.services.registry import registry

logger = get_logger(__name__)


class DeviceManager:
    """统一设备视图：资料 + 在线 + 能力 + Agent + 工作区 + 运行状态 + 任务追踪。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定数据库会话。"""
        self.session = session

    async def view(self, device_id: str) -> dict[str, Any] | None:
        """返回一台设备的完整视图；不存在返回 None。"""
        device = await self.session.get(Device, device_id)
        if device is None:
            return None
        return await self._build_view(device)

    async def list_devices(self) -> list[dict[str, Any]]:
        """所有设备的完整视图（DB 里登记过的，含离线）。"""
        rows = await self.session.scalars(select(Device).order_by(Device.created_at))
        return [await self._build_view(device) for device in rows.all()]

    async def tasks_on(self, device_id: str) -> list[dict[str, Any]]:
        """查询这台设备执行过的 AgentRun（任务 → 设备追踪）。

        口径：Agent 注册表 config.device_id 指向这台设备的 run。
        先在 Python 侧过滤出这台设备的 agent_id，再用 IN 查询 —— 完全避开
        JSON 字段查询（`.astext` 在不同数据库方言行为不一致），也不用往 meta
        里塞 device_id（现有写入路径没有这个字段）。SQLite / PG 都能跑。
        """
        all_agents = await self.session.scalars(select(Agent))
        agent_ids = [
            agent.id
            for agent in all_agents.all()
            if str((agent.config or {}).get("device_id") or "") == device_id
        ]
        if not agent_ids:
            return []
        rows = await self.session.scalars(
            select(AgentRun)
            .where(AgentRun.agent_id.in_(agent_ids))
            .order_by(AgentRun.started_at.desc())
        )
        return [
            {
                "run_id": run.id,
                "task_id": run.task_id,
                "subtask_id": run.subtask_id,
                "agent_id": run.agent_id,
                "status": run.status,
                "started_at": run.started_at.isoformat() if run.started_at else None,
            }
            for run in rows.all()
        ]

    async def effective_permissions(
        self, device_id: str, requested: dict[str, bool]
    ) -> dict[str, bool]:
        """权限取交：设备 ceiling 说不行就是不行（与 Agent 权限上限同口径）。"""
        device = await self.session.get(Device, device_id)
        ceiling = dict(device.permission_ceiling or {}) if device else {}
        return {
            "writes": bool(requested.get("writes")) and bool(ceiling.get("writes", False)),
            "bash": bool(requested.get("bash")) and bool(ceiling.get("bash", False)),
        }

    async def _build_view(self, device: Device) -> dict[str, Any]:
        """把 DB 资料 + registry 在线态 + 能力 + 工作区拼成一个视图。"""
        connection = registry.get(device.id)
        caps = await self.session.scalars(
            select(DeviceCapability).where(DeviceCapability.device_id == device.id)
        )
        workspaces = await self.session.scalars(
            select(Workspace).where(Workspace.agent_id.in_(device.agent_ids or []))
        )
        return {
            "device_id": device.id,
            "name": device.name,
            "hostname": device.hostname,
            "platform": device.platform,
            "online": connection is not None,
            "status": "online" if connection is not None else "offline",
            "last_seen_at": (
                connection.last_seen_at.isoformat()
                if connection is not None and connection.last_seen_at
                else (device.last_seen_at.isoformat() if device.last_seen_at else None)
            ),
            "system_info": dict(device.system_info or {}),
            "agent_ids": list(device.agent_ids or []),
            "permission_ceiling": dict(device.permission_ceiling or {}),
            "supports_workspaces": bool(device.supports_workspaces),
            "active_runs": (
                list(connection.active_runs)
                if connection is not None
                else list(device.active_runs or [])
            ),
            "capabilities": [
                {"name": cap.name, "description": cap.description, "risk_level": cap.risk_level}
                for cap in caps.all()
            ],
            "workspaces": [
                {"id": ws.id, "path": ws.path, "kind": ws.kind, "status": ws.status}
                for ws in workspaces.all()
            ],
        }
