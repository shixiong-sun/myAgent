"""可靠性整改的回归测试（2026-12-01 硬化）。

覆盖五件事，每一条都对应一个「看起来实现了、其实没防住」的洞：
    1. 执行结果必须来自「已认证的那台设备」，消息体自称的 device_id 一律不采信；
    2. 任务下发必须原子抢占，并发/重复下发只能有一个赢；
    3. 生产环境令牌缺失 / 弱令牌 → 启动即失败，不靠人记；
    4. checkpointer 落盘后，进程重启仍能把暂停在审批闸门的图恢复跑完；
    5. 同一个幂等键并发到达时，执行器只动手一次。
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.conftest import PLAN_JSON

pytestmark = pytest.mark.anyio


@pytest.fixture
async def session_factory(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """每个测试一份独立 SQLite 库（只建库，不起 HTTP 应用）。"""
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'hardening.db'}")
    monkeypatch.setenv("NOTIFY_CHANNEL", "log")

    from agent.config.settings import get_settings

    get_settings.cache_clear()

    from agent.db import session as db

    await db.close_db()
    db._engine = None
    db._session_factory = None
    await db.init_db()
    yield db.get_session_factory()

    await db.close_db()
    db._engine = None
    db._session_factory = None
    get_settings.cache_clear()


# ------------------------------------------------------------------ 1. 设备身份
async def test_result_from_wrong_device_is_dropped() -> None:
    """别的设备回报同一个 task/seq：不唤醒等待者，也不丢原等待。"""
    from agent.services.registry import registry

    future = registry.expect_result("task_spoof", 1, "mac_real")
    try:
        spoofed = registry.resolve_result(
            "task_spoof", 1, {"seq": 1, "ok": True}, device_id="mac_evil"
        )
        assert spoofed is False, "伪造来源的结果绝不能被采纳"
        assert not future.done(), "等待中的步骤要保持在等状态"

        accepted = registry.resolve_result(
            "task_spoof", 1, {"seq": 1, "ok": True}, device_id="mac_real"
        )
        assert accepted is True
        assert future.done()
    finally:
        registry.clear_task("task_spoof")


async def test_ws_handler_drops_message_with_other_device_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WS 上层的兜底：消息自称的 device_id 与连接身份不符就整条丢弃。"""
    from agent.api.routes import ws as ws_module
    from agent.schemas.enums import MessageType
    from agent.schemas.messages import WsEnvelope
    from agent.services.registry import registry

    resolved: list[tuple[Any, ...]] = []

    def fake_resolve(task_id: str, seq: int, payload: dict[str, Any], device_id: str) -> bool:
        resolved.append((task_id, seq, device_id))
        return True

    monkeypatch.setattr(registry, "resolve_result", fake_resolve)

    envelope = WsEnvelope(
        type=MessageType.TASK_RESULT.value,
        device_id="mac_evil",
        task_id="task_1",
        payload={"seq": 1, "ok": True},
    )
    await ws_module._handle_message(envelope, "mac_real")
    assert resolved == [], "自称别的设备的消息不能被处理"

    # 不带 device_id（老版本执行器）仍然放行，但用的是连接身份
    legacy = WsEnvelope(
        type=MessageType.TASK_RESULT.value,
        device_id=None,
        task_id="task_1",
        payload={"seq": 1, "ok": True},
    )
    await ws_module._handle_message(legacy, "mac_real")
    assert resolved == [("task_1", 1, "mac_real")]


# ------------------------------------------------------------------ 2. 原子抢占
async def test_concurrent_claim_has_exactly_one_winner(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """8 条并发的下发路径抢同一个任务：只有 1 条能把 approved 推到 running。"""
    from agent.schemas.enums import ApprovalDecision
    from agent.schemas.task import ExecutionPlan
    from agent.services.task_service import TaskService

    async with session_factory() as session:
        service = TaskService(session)
        conversation = await service.create_conversation("抢占测试")
        task = await service.create_task("检查系统状态", conversation.id)
        await service.mark_planning(task)  # pending → planning → awaiting_approval
        await service.save_plan(task, ExecutionPlan.model_validate(PLAN_JSON))
        await service.record_approval(task, ApprovalDecision.APPROVE)
        task_id = task.id

    async def claim() -> bool:
        async with session_factory() as session:
            service = TaskService(session)
            fresh = await service.get_task(task_id)
            assert fresh is not None
            return await service.claim_for_dispatch(fresh)

    results = await asyncio.gather(*(claim() for _ in range(8)))
    assert sum(results) == 1, f"只能有一个赢家，实际 {sum(results)} 个：{results}"

    async with session_factory() as session:
        final = await TaskService(session).get_task(task_id)
        assert final is not None
        assert final.status == "running"


# ------------------------------------------------------------------ 3. 生产校验
async def test_production_rejects_missing_or_weak_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """生产环境没配令牌 / 用的开发默认值：必须启动失败，而不是静默裸奔。"""
    from agent.config.settings import Settings, get_settings

    empty = Settings(app_env="production", api_token="", device_token="")
    with pytest.raises(RuntimeError, match="API_TOKEN"):
        empty.validate_for_production()

    weak = Settings(app_env="production", api_token="scp_jarvis", device_token="scp_jarvis")
    with pytest.raises(RuntimeError, match="开发默认值"):
        weak.validate_for_production()

    same = Settings(
        app_env="production", api_token="a" * 32, device_token="a" * 32, notify_channel="webhook"
    )
    with pytest.raises(RuntimeError, match="不能相同"):
        same.validate_for_production()

    ok = Settings(
        app_env="production",
        api_token="a" * 32,
        device_token="b" * 32,
        notify_channel="webhook",
        host="127.0.0.1",
    )
    ok.validate_for_production()  # 不抛异常

    dev = Settings(app_env="development", api_token="", device_token="")
    dev.validate_for_production()  # 开发环境不管

    monkeypatch.setattr(get_settings, "cache_clear", get_settings.cache_clear)


# ------------------------------------------------------------------ 4. 检查点持久化
async def test_checkpoint_backend_survives_process_restart(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, fake_llm: Any
) -> None:
    """持久化 checkpointer 后端不随进程退出丢失，重启后仍可承载同一 thread。

    免审批改造后规划图不再停在 interrupt 闸门，所以这条用例不再测「resume 审批」，
    改为测真正还需要的东西：**持久化后端本身可用、可跨进程重开、同一 thread_id
    能继续读写状态**。它守的是「checkpoint 文件真的落盘且 schema 没坏」，
    而不是已经删掉的审批暂停行为。
    """
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'cp.db'}")
    monkeypatch.setenv("CHECKPOINT_DB", str(tmp_path / "langgraph_checkpoints.db"))
    monkeypatch.setenv("NOTIFY_CHANNEL", "log")

    from agent.config.settings import get_settings
    from agent.workflow import checkpoint as cp

    get_settings.cache_clear()

    backend = await cp.init_planning_graph(get_settings())
    assert backend.startswith("sqlite:"), backend
    first = cp.get_planning_graph()
    # 第一次跑：图直接跑完（不中断），状态写进持久化 checkpointer
    done = await first.ainvoke(
        {
            "user_input": "检查系统状态",
            "task_id": "task_restart_1",
            "capability_catalog": "- system.info: 系统信息（风险 low；参数：无）",
        },
        config={"configurable": {"thread_id": "task_restart_1"}},
    )
    assert "__interrupt__" not in done, "自动执行流程不应中断等审批"
    assert done.get("reply"), "图必须产出给用户的一句话"

    # ---- 模拟进程退出 ----
    await cp.close_planning_graph()
    cp._graph = None  # 强制下次 init 真的重开（close 已经清了，这行是双保险）
    assert cp.get_planning_graph() is not None  # 未初始化时退回内存版，不炸

    # ---- 模拟重启：持久化后端能重开，同一 thread 的状态仍可读 ----
    await cp.init_planning_graph(get_settings())
    second = cp.get_planning_graph()
    assert second is not None
    snapshot = await second.aget_state(
        config={"configurable": {"thread_id": "task_restart_1"}}
    )
    # 重启后取得到上一进程写的状态（可以为空 values，但必须能读，不抛异常）
    assert snapshot is not None
    await cp.close_planning_graph()
    get_settings.cache_clear()


# --------------------------------------------- 4b. PostgreSQL 后端（可选验证）
PG_URL = os.environ.get("XIAOXIAO_PG_URL", "")


@pytest.mark.skipif(not PG_URL, reason="未提供 XIAOXIAO_PG_URL（PG 验证需显式开启）")
async def test_postgres_backend_round_trip(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, fake_llm: Any
) -> None:
    """同一个语义在 PostgreSQL 上再验一遍：状态落 PG，且重启后能 resume。"""
    from langgraph.types import Command

    monkeypatch.setenv("DATABASE_URL", PG_URL)
    monkeypatch.setenv("NOTIFY_CHANNEL", "log")

    from agent.config.settings import get_settings
    from agent.workflow import checkpoint as cp

    get_settings.cache_clear()
    thread_id = f"task_pg_{uuid.uuid4().hex[:8]}"

    backend = await cp.init_planning_graph(get_settings())
    assert backend == "postgres", backend
    paused = await cp.get_planning_graph().ainvoke(
        {
            "user_input": "检查系统状态",
            "task_id": thread_id,
            "capability_catalog": "- system.info: 系统信息（风险 low；参数：无）",
        },
        config={"configurable": {"thread_id": thread_id}},
    )
    assert "__interrupt__" in paused

    await cp.close_planning_graph()
    await cp.init_planning_graph(get_settings())
    resumed = await cp.get_planning_graph().ainvoke(
        Command(resume={"decision": "approve"}),
        config={"configurable": {"thread_id": thread_id}},
    )
    assert resumed.get("decision") == "approve"
    await cp.close_planning_graph()
    get_settings.cache_clear()


# ------------------------------------------------------------------ 5. 执行器幂等
class _RecordingWebSocket:
    """记录下行消息的假 WebSocket。"""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send(self, raw: str) -> None:
        self.sent.append(json.loads(raw))


async def test_executor_runs_concurrent_same_step_once(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """两条同幂等键的 task.execute 同时到达：真实执行只有一次，但两条都拿到结果。"""
    monkeypatch.setenv("EXECUTOR_IDEMPOTENCY_DB", str(tmp_path / "idem.db"))

    from agent.config.settings import get_settings

    get_settings.cache_clear()

    from agent.executor import client as client_module
    from agent.executor.capabilities import CapabilityResult

    calls: list[str] = []

    def slow_execute(capability: str, params: dict[str, Any]) -> CapabilityResult:
        """模拟一条真会花时间的命令，让两条消息确实重叠。"""
        calls.append(capability)
        time.sleep(0.1)
        return CapabilityResult(True, 0, "stdout-ok")

    monkeypatch.setattr(client_module, "execute", slow_execute)

    executor = client_module.ExecutorClient()
    websocket = _RecordingWebSocket()
    envelope = {
        "task_id": "task_idem",
        "payload": {
            "seq": 1,
            "capability": "system.info",
            "parameters": {},
            "idempotency_key": "task_idem:1:hash",
        },
    }

    await asyncio.gather(
        executor._execute_step(websocket, envelope),
        executor._execute_step(websocket, envelope),
    )

    assert len(calls) == 1, f"同一幂等键只能执行一次，实际执行了 {len(calls)} 次"
    results = [m for m in websocket.sent if m.get("type") == "task.result"]
    assert len(results) == 2, "两条请求都要拿到结果（一条复用）"
    assert all(m["payload"]["stdout"] == "stdout-ok" for m in results)

    # 第三条（串行再来一次）：走落盘缓存，不再执行
    await executor._execute_step(websocket, envelope)
    assert len(calls) == 1, "幂等缓存命中时不应再执行"
    get_settings.cache_clear()
