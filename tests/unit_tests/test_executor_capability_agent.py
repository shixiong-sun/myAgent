"""本机能力 Agent（adapter_type=executor）：路由「专才优先」+ 适配器真能跑通。

背景（这是被真实耗时逼出来的改动）：
    「帮我查看电脑磁盘」曾被派给 hermes —— 通用 Agent 要加载技能、起工具、跑多轮推理，
    实测 7 分 47 秒；而执行器里的 `disk.usage` 只要几十毫秒。
    这里钉住两件事：
        1. 选人时，窄能力（不带 general_task）的 Agent 必须优先于通用 Agent；
        2. 适配器真的把能力和参数下发到执行器，并把它回的结果翻译成 AgentResult。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from agent.agents.base import AgentRequest
from agent.agents.registry import AgentRecord, AgentRegistry
from agent.db.models import Agent, Base
from agent.schemas.enums import AgentRunStatus, AgentStatus
from agent.services.registry import DeviceConnection, DeviceRegistry

pytestmark = pytest.mark.anyio

DISK_STDOUT = "Filesystem Size Used Avail Capacity Mounted\n/dev/disk3s1 228Gi 9.6Gi 63Gi 14% /\n"


class _RespondingSocket:
    """假执行器连接：收到能力调用就回一个成功结果。"""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_json(self, data: dict[str, Any]) -> None:
        self.sent.append(data)
        if data.get("type") not in {"capability.execute", "task.execute"}:
            return
        payload = data.get("payload") or {}
        task_id = data.get("task_id") or ""
        seq = int(payload.get("seq", 0))

        async def _respond() -> None:
            # 模拟一次往返（真执行器也有几十毫秒开销）
            await asyncio.sleep(0.01)
            device_registry.resolve_result(
                task_id,
                seq,
                {
                    "seq": seq,
                    "ok": True,
                    "exit_code": 0,
                    "stdout": DISK_STDOUT,
                    "stderr": "",
                    "duration_ms": 11,
                    "evidence": [],
                },
                device_id="mac_test",
            )

        asyncio.create_task(_respond())


# 适配器读的是「全局在线执行器注册表」，测试里必须隔离它
device_registry: DeviceRegistry


@pytest.fixture(autouse=True)
def isolated_devices() -> Iterator[DeviceRegistry]:
    """把全局在线执行器表换成一个空的实例，用例结束后还原。"""
    global device_registry
    import agent.services.registry as registry_module
    from agent.services.registry import registry as real_registry

    saved = real_registry
    device_registry = DeviceRegistry()
    registry_module.registry = device_registry
    # 适配器是 from ... import registry，导入时已绑定；这里同步改模块属性后重新绑定
    import agent.agents.adapters.executor_capability as adapter_module

    adapter_module.registry = device_registry
    adapter_module.registry = device_registry
    yield device_registry
    registry_module.registry = saved
    adapter_module.registry = saved


@pytest.fixture
async def registry_env(
    tmp_path: Path,
) -> AsyncIterator[tuple[AgentRegistry, async_sessionmaker[AsyncSession]]]:
    """独立的临时 SQLite 库 + 注册表实例。"""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'exec_agent.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield AgentRegistry(session_factory=factory), factory
    await engine.dispose()


async def _add_agent(
    factory: async_sessionmaker[AsyncSession],
    agent_id: str,
    capabilities: list[str],
    *,
    adapter_type: str = "cli",
) -> None:
    """插入一条 Agent 注册记录。"""
    async with factory() as session:
        session.add(
            Agent(
                id=agent_id,
                name=agent_id,
                adapter_type=adapter_type,
                capabilities=capabilities,
                config={},
                enabled=True,
                status=AgentStatus.ONLINE.value,
                max_concurrency=2,
                timeout_seconds=60,
            )
        )
        await session.commit()


async def _connect_executor(registry: DeviceRegistry, socket: _RespondingSocket) -> None:
    """注册一台在线执行器（长连接存在即视为可用）。"""
    from agent.schemas.messages import CapabilityInfo

    await registry.register(
        DeviceConnection(
            device_id="mac_test",
            name="mac",
            hostname="test-mac",
            platform="macOS 14.8",
            websocket=socket,  # type: ignore[arg-type]
            capabilities=[
                CapabilityInfo(name=name, description="测试能力", risk_level="low")
                for name in ("system.info", "disk.usage", "process.list", "git.status")
            ],
        )
    )


def _record(**overrides: Any) -> AgentRecord:
    """构造一份注册记录（适配器只读这几个字段）。"""
    data: dict[str, Any] = {
        "id": "mac_host",
        "name": "Mac 本机能力",
        "adapter_type": "executor",
        "capabilities": ["system_info", "disk_usage", "process_list", "git_status"],
        "config": {},
        "enabled": True,
        "status": AgentStatus.ONLINE.value,
        "max_concurrency": 4,
        "timeout_seconds": 60,
        "last_health_at": None,
        "last_error": None,
    }
    data.update(overrides)
    return AgentRecord(**data)


def _request(capability: str = "disk_usage", **overrides: Any) -> AgentRequest:
    """构造一次能力调用的请求。"""
    data: dict[str, Any] = {
        "run_id": "run_test_1",
        "agent_id": "mac_host",
        "task_id": "task_1",
        "subtask_id": "sub_1",
        "prompt": "看看磁盘",
        "capability": capability,
        "working_directory": None,
        "timeout_seconds": 10,
        "context": {},
    }
    data.update(overrides)
    return AgentRequest(**data)


async def test_specialist_is_preferred_over_general_agent(
    registry_env: tuple[AgentRegistry, async_sessionmaker[AsyncSession]],
) -> None:
    """同一个能力下，专才（不带 general_task）优先于通用 Agent。

    这正是「查磁盘 7 分 47 秒」的修复点：hermes 也能接 disk_usage（它有能力降级），
    但只要 mac_host 在线，就必须选 mac_host。
    """
    registry, factory = registry_env
    await _add_agent(factory, "hermes", ["general_task", "disk_usage", "research"])
    await _add_agent(
        factory, "mac_host", ["system_info", "disk_usage"], adapter_type="executor"
    )
    await registry.load_from_db()
    await _connect_executor(device_registry, _RespondingSocket())

    picked = await registry.pick("disk_usage")

    assert picked is not None
    assert picked.id == "mac_host"


async def test_adapter_dispatches_capability_and_returns_output() -> None:
    """适配器把 capability 映射成执行器能力名，并把 stdout 翻成 AgentResult。"""
    from agent.agents.adapters.executor_capability import ExecutorCapabilityAdapter

    socket = _RespondingSocket()
    await _connect_executor(device_registry, socket)
    adapter = ExecutorCapabilityAdapter(_record())

    result = await adapter.run(_request("disk_usage"))

    assert result.status is AgentRunStatus.COMPLETED
    assert "Avail" in result.output
    assert result.meta["stopped"] is True
    assert await adapter.stopped("run_test_1") is True
    sent = socket.sent[-1]
    assert sent["type"] == "capability.execute"
    assert sent["payload"]["capability"] == "disk.usage"
    # 没给工作目录时，磁盘查询默认看根分区
    assert sent["payload"]["parameters"] == {"path": "/"}


async def test_disk_usage_ignores_bogus_working_directory() -> None:
    """规划器给的工作目录不能被当成磁盘分区路径（真机上出现过「/分区的总容量」）。"""
    from agent.agents.adapters.executor_capability import ExecutorCapabilityAdapter

    socket = _RespondingSocket()
    await _connect_executor(device_registry, socket)
    adapter = ExecutorCapabilityAdapter(_record())

    await adapter.run(_request("disk_usage", working_directory="/分区的总容量"))

    assert socket.sent[-1]["payload"]["parameters"] == {"path": "/"}


async def test_adapter_uses_working_directory_as_path() -> None:
    """git_status 这类能力必须把工作目录当路径传下去。"""
    from agent.agents.adapters.executor_capability import ExecutorCapabilityAdapter

    socket = _RespondingSocket()
    await _connect_executor(device_registry, socket)
    adapter = ExecutorCapabilityAdapter(_record())

    await adapter.run(_request("git_status", working_directory="/Users/x/repo"))

    assert socket.sent[-1]["payload"]["parameters"] == {"path": "/Users/x/repo"}


async def test_adapter_without_executor_explains_what_to_do() -> None:
    """没有在线执行器时，错误里必须写清「去 Mac 上跑 xiaoxiao-executor」。"""
    from agent.agents.adapters.executor_capability import ExecutorCapabilityAdapter

    adapter = ExecutorCapabilityAdapter(_record())
    result = await adapter.run(_request())

    assert result.status is AgentRunStatus.FAILED
    assert result.error is not None and "xiaoxiao-executor" in result.error


async def test_adapter_rejects_capability_it_cannot_serve() -> None:
    """派错能力时立刻失败，别让子任务挂到超时。"""
    from agent.agents.adapters.executor_capability import ExecutorCapabilityAdapter

    await _connect_executor(device_registry, _RespondingSocket())
    adapter = ExecutorCapabilityAdapter(_record())

    result = await adapter.run(_request("code_edit"))

    assert result.status is AgentRunStatus.FAILED
    assert result.error is not None and "不支持" in result.error

async def test_cancel_keeps_capability_result_waiter_until_remote_completion() -> None:
    """能力调用不可中断时，取消不能清除 Future，否则永远收不到停止证明。"""
    from agent.agents.adapters.executor_capability import ExecutorCapabilityAdapter

    class _WaitingSocket:
        def __init__(self) -> None:
            self.sent = asyncio.Event()

        async def send_json(self, _data: dict[str, Any]) -> None:
            self.sent.set()

    socket = _WaitingSocket()
    await _connect_executor(device_registry, socket)  # type: ignore[arg-type]
    adapter = ExecutorCapabilityAdapter(_record())
    request = _request("disk_usage", run_id="run_waiting_capability")
    run_task = asyncio.create_task(adapter.run(request))

    await asyncio.wait_for(socket.sent.wait(), timeout=1)
    assert await adapter.cancel(request.run_id) is False
    assert device_registry.resolve_result(
        request.run_id,
        1,
        {
            "seq": 1,
            "ok": True,
            "exit_code": 0,
            "stdout": DISK_STDOUT,
            "stderr": "",
            "duration_ms": 11,
            "evidence": [],
        },
        device_id="mac_test",
    ) is True

    result = await asyncio.wait_for(run_task, timeout=1)
    assert result.status is AgentRunStatus.COMPLETED
    assert result.meta["stopped"] is True
    assert await adapter.stopped(request.run_id) is True

async def test_late_capability_result_restores_stop_proof_after_timeout() -> None:
    """超时后保留结果 Future；迟到的执行器回执仍可证明远端函数已结束。"""
    from agent.agents.adapters.executor_capability import ExecutorCapabilityAdapter

    class _WaitingSocket:
        def __init__(self) -> None:
            self.sent = asyncio.Event()

        async def send_json(self, _data: dict[str, Any]) -> None:
            self.sent.set()

    socket = _WaitingSocket()
    await _connect_executor(device_registry, socket)  # type: ignore[arg-type]
    adapter = ExecutorCapabilityAdapter(_record())
    request = _request(
        "disk_usage", run_id="run_late_capability", timeout_seconds=0.01
    )
    result = await adapter.run(request)

    assert result.status is AgentRunStatus.TIMEOUT
    assert result.cancel_confirmed is False
    assert await adapter.stopped(request.run_id) is False
    await asyncio.wait_for(socket.sent.wait(), timeout=1)

    assert device_registry.resolve_result(
        request.run_id,
        1,
        {
            "seq": 1,
            "ok": True,
            "exit_code": 0,
            "stdout": DISK_STDOUT,
            "stderr": "",
            "duration_ms": 11,
            "evidence": [],
        },
        device_id="mac_test",
    ) is True
    await asyncio.sleep(0)
    assert await adapter.stopped(request.run_id) is True

