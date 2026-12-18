"""设备注册表：云端内存里的「谁在线、能干什么、怎么发消息」。

为什么放内存而不是数据库：
    在线状态和 WebSocket 连接本身就是内存对象，写库没有意义（进程重启连接必然断）；
    数据库里只保留设备资料与能力清单，用于列表展示和离线规划参考。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from agent.core.logging import get_logger
from agent.core.utils import utcnow
from agent.schemas.enums import MessageType
from agent.schemas.messages import CapabilityInfo, WsEnvelope

logger = get_logger(__name__)


class SupportsSend(Protocol):
    """只要能 await send_json 就算「可发送对象」（真实 WebSocket 与测试假对象都满足）。"""

    async def send_json(self, data: dict[str, Any]) -> None:
        """发送一条 JSON 消息（真实 WebSocket 与测试假对象都要实现）。"""
        ...


@dataclass
class DeviceConnection:
    """一台在线执行器的连接状态。"""

    device_id: str
    name: str
    hostname: str
    platform: str
    websocket: SupportsSend
    capabilities: list[CapabilityInfo] = field(default_factory=list)
    # 本机配置了哪些 Agent（config/agents.local.yaml 里的 id）。
    # 云端用它判断「这台机器到底能不能拉起 claude_code」，避免把活派给没装 CLI 的机器。
    agent_ids: list[str] = field(default_factory=list)
    # 这台机器此刻还在跑的 run_id：云端重启后用它清理孤儿进程
    # （云端已经把 run 收尾成 failed，Mac 上还挂着的话就是「不可控执行」）
    active_runs: list[str] = field(default_factory=list)
    connected_at: datetime = field(default_factory=utcnow)
    last_seen_at: datetime = field(default_factory=utcnow)

    @property
    def capability_names(self) -> set[str]:
        """能力名集合，规划阶段用它做白名单校验。"""
        return {cap.name for cap in self.capabilities}

    def supports(self, capability: str) -> bool:
        """是否支持某能力。"""
        return capability in self.capability_names


@dataclass
class _PendingResult:
    """一个等待中的步骤结果。

    为什么要记 device_id：任务下发给了哪台设备，就只有那台设备的回报才算数。
    不绑定的话，任何一台已注册（哪怕令牌被换过、或只是个被入侵的旁支设备）
    只要知道 task_id + seq 就能伪造「执行成功」。
    """

    device_id: str
    future: asyncio.Future[dict[str, Any]]


class DeviceRegistry:
    """在线设备表 + 结果等待器。全进程一个实例（模块底部 registry）。"""

    def __init__(self) -> None:
        """初始化空的设备表与空的结果等待器表。"""
        self._devices: dict[str, DeviceConnection] = {}
        # key = f"{task_id}:{seq}"，value = 等待该步结果的 Future + 它必须来自哪台设备
        self._futures: dict[str, _PendingResult] = {}

    # ---------------------------------------------------------------- 设备
    async def register(self, connection: DeviceConnection) -> None:
        """设备上线。同名旧连接会被顶掉（避免重复消费任务）。"""
        old = self._devices.get(connection.device_id)
        self._devices[connection.device_id] = connection
        if old is not None and old.websocket is not connection.websocket:
            logger.warning("设备 %s 重复上线，旧连接被替换", connection.device_id)
            # 先登记新连接再关闭旧连接；旧 handler 的 finally 不能再注销新连接。
            close = getattr(old.websocket, "close", None)
            if callable(close):
                try:
                    await close(code=4000, reason="连接已被新连接替代")
                except Exception as exc:  # noqa: BLE001 - 旧连接关闭失败不影响新连接
                    logger.debug("关闭设备 %s 的旧连接失败：%s", connection.device_id, exc)
        logger.info(
            "设备上线：%s（%s，%d 项能力）",
            connection.device_id,
            connection.hostname,
            len(connection.capabilities),
        )

    def unregister(
        self, device_id: str, connection: DeviceConnection | None = None
    ) -> bool:
        """仅注销当前连接；旧 WebSocket 的 finally 不能误删新连接。"""
        current = self._devices.get(device_id)
        if current is None:
            return False
        if connection is not None and current is not connection:
            logger.info("忽略设备 %s 的旧连接下线回调", device_id)
            return False
        self._devices.pop(device_id, None)
        logger.info("设备下线：%s", device_id)
        for key, pending in list(self._futures.items()):
            # 只叫醒「这台设备」在跑的步骤，别的设备上的任务不受影响
            if pending.device_id != device_id or pending.future.done():
                continue
            self._futures.pop(key, None)
            task_id = key.split(":", 1)[0]
            pending.future.set_exception(
                RuntimeError(f"设备 {device_id} 断线，任务 {task_id} 执行中断")
            )
        return True

    def get(self, device_id: str) -> DeviceConnection | None:
        """取连接。"""
        return self._devices.get(device_id)

    def list(self) -> list[DeviceConnection]:
        """在线设备列表。"""
        return list(self._devices.values())

    def find_for(self, capabilities: set[str]) -> DeviceConnection | None:
        """找一台能覆盖所需全部能力的在线设备。"""
        for connection in self._devices.values():
            if capabilities <= connection.capability_names:
                return connection
        return None

    def capability_catalog_text(self) -> str:
        """把所有在线设备的能力拼成提示词用的清单文本。

        模型看到的「可用能力」就是这里生成的，所以它不会凭空发明能力名。
        """
        seen: dict[str, CapabilityInfo] = {}
        for connection in self._devices.values():
            for cap in connection.capabilities:
                seen.setdefault(cap.name, cap)
        if not seen:
            return ""
        lines: list[str] = []
        for name, cap in sorted(seen.items()):
            params = "、".join(f"{k}: {v}" for k, v in (cap.parameters or {}).items()) or "无"
            lines.append(
                f"- {name}: {cap.description}（风险 {cap.risk_level}；参数：{params}）"
            )
        return "\n".join(lines)

    # ---------------------------------------------------------------- 发送
    async def send(self, device_id: str, envelope: WsEnvelope) -> None:
        """给某台设备发一条消息。"""
        connection = self._devices.get(device_id)
        if connection is None:
            raise RuntimeError(f"设备 {device_id} 不在线")
        await connection.websocket.send_json(envelope.dump_json())
        logger.debug("→ %s %s", device_id, envelope.type)

    # ------------------------------------------------------------ 结果等待
    def expect_result(
        self, task_id: str, seq: int, device_id: str
    ) -> asyncio.Future[dict[str, Any]]:
        """登记「我在等这一步的结果，而且只认 device_id 这台设备回报的」。

        必须在 send 之前登记，否则执行器回得太快会丢消息（经典竞态）。
        """
        key = f"{task_id}:{seq}"
        loop = asyncio.get_running_loop()
        future: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._futures[key] = _PendingResult(device_id=device_id, future=future)
        return future

    def resolve_result(
        self, task_id: str, seq: int, payload: dict[str, Any], device_id: str
    ) -> bool:
        """执行器回结果时调用：来源设备对得上才唤醒等待者。

        Args:
            device_id: 这条结果「真实」来自哪台设备 —— 必须传连接身份，
                       绝不能用消息体里自称的 device_id（那正是可以被伪造的部分）。

        Returns:
            是否真的唤醒了等待者。对不上就丢弃并保持等待（可能是伪造或串台）。
        """
        key = f"{task_id}:{seq}"
        pending = self._futures.get(key)
        if pending is None:
            logger.warning("收到无人等待的结果：%s（可能已超时）", key)
            return False
        if pending.device_id != device_id:
            logger.warning(
                "结果来源设备不匹配，已丢弃：task=%s seq=%s 期望=%s 实际=%s",
                task_id,
                seq,
                pending.device_id,
                device_id,
            )
            return False
        self._futures.pop(key, None)
        if pending.future.done():
            return False
        pending.future.set_result(payload)
        return True

    def fail_result(self, task_id: str, seq: int, error: str, device_id: str) -> bool:
        """执行器报错时调用：让等待者抛异常（同样要求来源设备对得上）。"""
        key = f"{task_id}:{seq}"
        pending = self._futures.get(key)
        if pending is None or pending.future.done():
            return False
        if pending.device_id != device_id:
            logger.warning(
                "错误来源设备不匹配，已丢弃：task=%s seq=%s 期望=%s 实际=%s",
                task_id,
                seq,
                pending.device_id,
                device_id,
            )
            return False
        self._futures.pop(key, None)
        pending.future.set_exception(RuntimeError(error))
        return True

    def clear_task(self, task_id: str) -> None:
        """任务结束时清理残留等待器（防止内存泄漏）。"""
        for key in [k for k in self._futures if k.startswith(f"{task_id}:")]:
            pending = self._futures.pop(key, None)
            if pending is not None and not pending.future.done():
                pending.future.cancel()


# 全进程单例：API 路由、调度器都往这里取
registry = DeviceRegistry()


def make_envelope(
    message_type: MessageType,
    device_id: str | None = None,
    task_id: str | None = None,
    payload: dict[str, Any] | None = None,
) -> WsEnvelope:
    """构造一条消息的小助手，省得每次写一长串参数。"""
    return WsEnvelope(
        type=message_type.value,
        device_id=device_id,
        task_id=task_id,
        payload=payload or {},
    )
