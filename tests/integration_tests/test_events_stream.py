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

