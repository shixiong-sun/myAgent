"""全局事件流：`/api/events`。

为什么需要它：
    单个任务的 SSE（`/api/tasks/{id}/events`）只在「已经知道任务号」时有用。
    手机端要的是**主动推送** —— 任务跑完、子任务卡在审批、提醒到点，
    这些事件的共同点是「用户此刻并不知道该订阅哪个任务」。
    所以这里再开一条全局流，订阅总线上的 `*` 主题。

设计取舍：
    - 不做 WebSocket：App 侧只读、单向，SSE 更简单，断线重连语义也更清楚；
    - 事件会落库（execution_logs），断线重连带 `?after=<id>` 或 `Last-Event-ID`
      就能补齐；实时事件本身不带 id（要等批量写库）。

交接顺序（**别改回去**）：
    先订阅 → 再回放 → 边推边用水位去重。
    反过来（先回放再订阅）会在 `await replay()` 的那几千微秒里丢事件：
    这期间发生的事件既赶不上历史查询，也进不了还没成立的实时订阅，永久消失。
    曾经注释里写着「可能重复几条但不会漏」，而代码其实是会漏的 ——
    现在由 tests/integration_tests/test_events_stream.py::test_subscribe_happens_before_replay 守住。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse

from agent.api.deps import require_token
from agent.api.sse import event_epoch, format_event, resolve_after
from agent.services.monitor import task_event_bus

router = APIRouter(prefix="/api/events", tags=["events"])

# 心跳间隔（秒）：和任务级 SSE 保持一致，代理/手机不会误判连接已死
HEARTBEAT_SECONDS = 15.0


async def global_stream(after: int = 0) -> AsyncIterator[str]:
    """把总线上的全局事件转成 SSE 文本流（先订阅，再回放历史，再去重接实时）。

    用独立 pump 协程取事件的原因与任务级流相同：`wait_for(anext(...))`
    超时取消会把异步生成器一起关掉，所以取事件和发心跳必须分开。
    """
    from agent.services.event_store import event_store

    # 1) 先订阅：subscribe() 是普通方法，调用即登记，此后发布的事件一定进队列
    iterator = task_event_bus.subscribe(task_event_bus.GLOBAL_TOPIC)
    queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=1000)

    async def _pump() -> None:
        try:
            async for event in iterator:
                await queue.put(event)
        finally:
            await queue.put(None)

    pump = asyncio.create_task(_pump(), name="sse-pump-global")
    # 回放水位：已经补过的事件时刻，实时队列里不早于它的都算重复
    watermark = 0.0
    try:
        # 先发一条注释：客户端立刻知道连接建立成功，不用等第一个事件
        yield ": connected\n\n"
        # 2) 再回放：分页补到最新一条（手机离线攒了 1500 条也补得完）
        async for item in event_store.iter_replay(
            task_id=None, after_id=after, scope="global"
        ):
            watermark = max(watermark, event_epoch(item))
            yield format_event(item)
        # 3) 实时：跳过已被回放覆盖的（同一时刻同一条），其余原样推送
        while True:
            try:
                event = await asyncio.wait_for(queue.get(), timeout=HEARTBEAT_SECONDS)
            except asyncio.TimeoutError:
                yield ": keep-alive\n\n"
                continue
            if event is None:
                break
            if watermark > 0 and event_epoch(event) <= watermark:
                continue
            yield format_event(event)
    finally:
        pump.cancel()
        await asyncio.gather(pump, return_exceptions=True)
        await iterator.aclose()


@router.get("")
async def events(
    request: Request,
    after: int = Query(default=0, ge=0, description="只回放该 id 之后的事件"),
    _: None = Depends(require_token),
) -> StreamingResponse:
    """所有任务事件 + 提醒的实时流（text/event-stream，支持断线补投）。"""
    return StreamingResponse(
        global_stream(resolve_after(request, after)),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            # nginx 反代时必须禁用缓冲，否则事件会被攒成一批
            "X-Accel-Buffering": "no",
        },
    )
