"""全局事件流（手机端主动推送）的接口与总线契约。

为什么单独测这一层：
    手机 App 的「主动推送」完全依赖 `/api/events` 这一条长连接。
    它坏掉的表现是「App 一切正常，就是从来不会自己弹通知」——
    这种症状最难在现场排查，所以在这里用测试把两个关键点钉死：
        1. 总线上的全局主题确实能收到「任意任务」的事件；
        2. SSE 文本流里真的出现了 `data: {...}`，字段名与任务级流一致。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import pytest
from httpx import AsyncClient

from agent.api.routes.events import global_stream
from agent.services.monitor import task_event_bus

pytestmark = pytest.mark.anyio


@pytest.fixture(autouse=True)
def clean_bus() -> None:
    """每个用例前后清空总线，避免上一条用例的订阅者串味。"""
    task_event_bus.reset()
    yield
    task_event_bus.reset()


async def test_global_topic_receives_events_of_any_task() -> None:
    """订阅全局主题后，任意 task_id 的事件都应到达（这就是推送的基础）。"""
    iterator = task_event_bus.subscribe(task_event_bus.GLOBAL_TOPIC)
    try:
        task_event_bus.publish("task_abc", "subtask_completed", "子任务「改码」完成")
        event = await asyncio.wait_for(iterator.__anext__(), timeout=2)
    finally:
        await iterator.aclose()

    assert event["task_id"] == "task_abc"
    assert event["kind"] == "subtask_completed"
    assert event["message"] == "子任务「改码」完成"
    # 字段集合与任务级 SSE 完全一致，客户端只写一套解析
    assert set(event) == {"at", "task_id", "subtask_id", "agent_id", "kind", "message"}


async def test_task_topic_still_isolated() -> None:
    """订阅某个具体任务时，不应收到别的任务的事件（别把定向流做成全量流）。"""
    iterator = task_event_bus.subscribe("task_one")
    try:
        task_event_bus.publish("task_two", "task_status", "别的任务")
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(iterator.__anext__(), timeout=0.3)
    finally:
        await iterator.aclose()


async def test_global_stream_emits_sse_frames(client: AsyncClient) -> None:
    """SSE 文本流：先回放历史（可能是空的），再一条 connected 注释，然后推实时事件。

    依赖 client 夹具：回放要查 execution_logs，测试必须跑在临时库上，
    不能碰用户真实的 data/jarvis.db。
    """
    stream = global_stream()
    try:
        first = await asyncio.wait_for(stream.__anext__(), timeout=2)
        assert first.startswith(":")  # 注释行：客户端立刻知道连接通了

        task_event_bus.publish(
            "reminder:abc", "reminder", "喝水", subtask_id=None, agent_id=None
        )
        chunk = await asyncio.wait_for(stream.__anext__(), timeout=2)
    finally:
        await stream.aclose()

    assert chunk.startswith("data: ")
    payload: dict[str, Any] = json.loads(chunk[len("data: ") :].strip())
    assert payload["kind"] == "reminder"
    assert payload["message"] == "喝水"


async def test_events_endpoint_requires_token(client: AsyncClient) -> None:
    """无令牌必须 401：这条流会把所有任务进度泄给同一 Wi-Fi 下的任何人。"""
    from httpx import ASGITransport

    from agent.api.main import create_app

    async with AsyncClient(
        transport=ASGITransport(app=create_app()), base_url="http://test", timeout=10.0
    ) as anonymous:
        response = await anonymous.get("/api/events")
    assert response.status_code == 401


def test_events_route_is_registered() -> None:
    """路由必须存在且是 GET。

    这里刻意不走 HTTP 流式读取：httpx 的 ASGITransport 会等响应体结束才返回，
    而这条流是「永不结束」的，读它会挂住整个测试进程。流的内容由上面的
    `global_stream` 用例覆盖，这里只钉住「路径与方法确实注册了」。
    """
    from agent.api.main import create_app

    # 用 openapi() 而不是遍历 app.routes：FastAPI 0.16x 起 include_router 是惰性的，
    # app.routes 里只是一层 `_IncludedRouter` 占位，真正展开发生在生成 OpenAPI 时。
    paths = create_app().openapi()["paths"]
    assert "/api/events" in paths, "缺少 /api/events 路由"
    assert "get" in paths["/api/events"]


async def test_subscribe_happens_before_replay(monkeypatch: pytest.MonkeyPatch) -> None:
    """订阅必须先于回放 —— 顺序反了，回放期间发生的事件会永久丢失。

    这条测试的存在本身就是教训：代码注释写过三遍「可能重复几条但不会漏」，
    而实际顺序（先 await replay 再 subscribe）在 await 的窗口里是**会漏**的。
    现在用「回放函数执行时订阅数必须已经是 1」+「回放期间发布的事件必须出现在流里」
    两条断言把这个不变量钉住。改回去，这条测试立刻红。
    """
    from agent.services import event_store as event_store_module

    seen_subscribers: list[int] = []
    empty: list[dict[str, Any]] = []

    async def fake_iter_replay(
        **_kwargs: Any,
    ) -> AsyncIterator[dict[str, Any]]:
        # 回放被调用的那一刻，全局订阅必须已经登记
        seen_subscribers.append(
            task_event_bus.subscriber_count(task_event_bus.GLOBAL_TOPIC)
        )
        # 模拟「回放查询正在进行时，调度器发了一条事件」
        task_event_bus.publish("task_race", "subtask_completed", "回放期间发生")
        for item in empty:
            yield item

    monkeypatch.setattr(event_store_module.event_store, "iter_replay", fake_iter_replay)

    stream = global_stream()
    try:
        first = await asyncio.wait_for(stream.__anext__(), timeout=2)
        assert first.startswith(":")  # connected 注释帧
        chunk = await asyncio.wait_for(stream.__anext__(), timeout=2)
    finally:
        await stream.aclose()

    assert seen_subscribers == [1], "回放执行时还没有订阅者 → 这个窗口里的事件会丢"
    payload: dict[str, Any] = json.loads(chunk[len("data: ") :].strip())
    assert payload["message"] == "回放期间发生"


async def test_watermark_distinguishes_same_timestamp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一微秒的两条不同事件不能互相「代表」：水位必须带内容指纹。

    构造：回放里有一条 (task_wm, subtask_completed, 「回放里的事件」) at=T；
    随后实时又来两条 at=T 的事件 —— 一条指纹完全相同（已被回放覆盖，必须过滤），
    一条只有时刻相同、内容不同（是新事件，必须推出去）。
    旧实现只比时刻（``event_epoch(event) <= watermark``），会把两条都当重复丢掉。
    """
    from datetime import datetime, timezone

    from agent.services import event_store as event_store_module
    from agent.services import monitor as monitor_module

    fixed = datetime(2026, 12, 1, 8, 0, 0, 123456, tzinfo=timezone.utc)
    at = fixed.isoformat()
    replayed: dict[str, Any] = {
        "id": 1,
        "task_id": "task_wm",
        "subtask_id": None,
        "agent_id": None,
        "kind": "subtask_completed",
        "level": "info",
        "message": "回放里的事件",
        "at": at,
    }

    async def fake_iter_replay(**_kwargs: Any) -> AsyncIterator[dict[str, Any]]:
        yield replayed

    monkeypatch.setattr(event_store_module.event_store, "iter_replay", fake_iter_replay)
    # publish() 内部取 utcnow()，固定成 T 才能构造「同一微秒」的实时事件
    monkeypatch.setattr(monitor_module, "utcnow", lambda: fixed)

    stream = global_stream()
    try:
        first = await asyncio.wait_for(stream.__anext__(), timeout=2)
        assert first.startswith(":")  # connected 注释帧
        frame = await asyncio.wait_for(stream.__anext__(), timeout=2)
        # 回放事件带库 id，帧里先有「id: 1」行，再取 data 行解析
        replayed_payload = json.loads(frame.split("data: ", 1)[1].strip())
        assert replayed_payload["message"] == "回放里的事件"

        # 同刻 + 同指纹：必须过滤；同刻 + 不同指纹：必须推送
        task_event_bus.publish("task_wm", "subtask_completed", "回放里的事件")
        task_event_bus.publish("task_wm", "subtask_completed", "同一时刻的另一条")
        chunk = await asyncio.wait_for(stream.__anext__(), timeout=2)
    finally:
        await stream.aclose()

    payload: dict[str, Any] = json.loads(chunk.split("data: ", 1)[1].strip())
    assert payload["message"] == "同一时刻的另一条"
    assert payload["at"] == at


async def test_task_stream_subscribes_before_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """任务级流的顺序同样必须是「先订阅再回放」（两条流各有一份窗口）。"""
    from agent.api.routes.tasks import _event_stream
    from agent.services import event_store as event_store_module

    seen_subscribers: list[int] = []
    empty: list[dict[str, Any]] = []

    async def fake_iter_replay(
        **_kwargs: Any,
    ) -> AsyncIterator[dict[str, Any]]:
        seen_subscribers.append(task_event_bus.subscriber_count("task_race"))
        task_event_bus.publish("task_race", "subtask_failed", "回放期间失败")
        for item in empty:
            yield item

    monkeypatch.setattr(event_store_module.event_store, "iter_replay", fake_iter_replay)

    stream = _event_stream("task_race")
    try:
        chunk = await asyncio.wait_for(stream.__anext__(), timeout=2)
    finally:
        await stream.aclose()

    assert seen_subscribers == [1], "任务级流回放时还没有订阅者 → 会丢事件"
    payload: dict[str, Any] = json.loads(chunk[len("data: ") :].strip())
    assert payload["kind"] == "subtask_failed"

