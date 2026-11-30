"""多进程抢占压测：验证「同一任务只会被下发一次」。

为什么需要真实多进程：
    单元测试里的 asyncio.gather 只证明「同一个事件循环」里不会重复；
    真正会出事的是 uvicorn --workers 4 / 多台实例同时接到 approve 的场景。
    那个场景下唯一能仲裁的东西是数据库的条件更新，所以必须用多进程压。

用法（默认用 .env 里的 DATABASE_URL，本机就是 SQLite）：
    uv run python scripts/stress_claim.py                 # 20 个进程 × 10 轮
    uv run python scripts/stress_claim.py -w 40 -r 20

对 PostgreSQL（可选部署）压同一套逻辑：
    DATABASE_URL='postgresql+asyncpg://user:pass@127.0.0.1:5432/xiaoxiao' \
        uv run python scripts/stress_claim.py -w 40 -r 20

退出码：0 = 每轮都恰好一个赢家；1 = 出现两个赢家或零个赢家（必须修）。
"""

from __future__ import annotations

import argparse
import asyncio
import multiprocessing as mp
import sys
from typing import Any

PLAN: dict[str, Any] = {
    "title": "压测方案",
    "summary": "只用来抢占，不会真的执行",
    "steps": [
        {
            "seq": 1,
            "title": "读取系统信息",
            "capability": "system.info",
            "parameters": {},
            "expected_output": "系统信息",
            "risk": "low",
        }
    ],
    "estimated_seconds": 5,
    "risk": "low",
    "risk_notes": [],
}


async def _prepare_task(round_no: int) -> str:
    """建一条 approved 状态的任务，返回 task_id。"""
    from agent.db.session import get_session_factory, init_db
    from agent.schemas.enums import ApprovalDecision
    from agent.schemas.task import ExecutionPlan
    from agent.services.task_service import TaskService

    await init_db()  # 空库（比如专门的压测库）也能直接跑
    async with get_session_factory()() as session:
        service = TaskService(session)
        conversation = await service.create_conversation(f"压测 {round_no}")
        task = await service.create_task(f"压测任务 {round_no}", conversation.id)
        await service.mark_planning(task)
        await service.save_plan(task, ExecutionPlan.model_validate(PLAN))
        await service.record_approval(task, ApprovalDecision.APPROVE)
        return task.id


def _worker(task_id: str, sink: Any) -> None:
    """子进程：尝试抢占一次，把 1/0 放进队列。"""
    from agent.db.session import get_session_factory
    from agent.services.task_service import TaskService

    async def run() -> int:
        async with get_session_factory()() as session:
            service = TaskService(session)
            task = await service.get_task(task_id)
            if task is None:
                return 0
            return 1 if await service.claim_for_dispatch(task) else 0

    sink.put(asyncio.run(run()))


async def _cleanup() -> None:
    from agent.db.session import close_db

    await close_db()


async def _run(workers_count: int, rounds_count: int) -> int:
    """同一个事件循环里跑完整轮压测。

    为什么不能每轮 asyncio.run()：asyncpg 的连接绑定在创建它的那个事件循环上，
    连接池跨轮复用 → 第二轮就会报 "attached to a different loop"。
    整个过程共用一个循环，顺带也更接近真实服务的行为。
    """
    ctx = mp.get_context("spawn")
    failures = 0

    for round_no in range(1, rounds_count + 1):
        task_id = await _prepare_task(round_no)
        sink: Any = ctx.Queue()
        processes = [
            ctx.Process(target=_worker, args=(task_id, sink), daemon=False)
            for _ in range(workers_count)
        ]
        for process in processes:
            process.start()
        for process in processes:
            process.join(timeout=120)
        results = [sink.get() for _ in range(workers_count)]
        winners = sum(results)
        status = "OK" if winners == 1 else "FAIL"
        if winners != 1:
            failures += 1
        print(
            f"第 {round_no:>2} 轮：{workers_count} 个并发 → 赢家 {winners} 个 [{status}]"
            f"（task={task_id}）"
        )

    await _cleanup()
    print()
    if failures:
        print(f"❌ {failures}/{rounds_count} 轮出现异常抢占数（必须修）")
        return 1
    print(f"✅ {rounds_count} 轮全部恰好 1 个赢家（并发下发不会重复执行）")
    return 0


def main() -> int:
    """解析参数并跑压测；返回进程退出码。"""
    parser = argparse.ArgumentParser(description="并发抢占压测")
    parser.add_argument("-w", "--workers", type=int, default=20, help="并发进程数")
    parser.add_argument("-r", "--rounds", type=int, default=10, help="轮数（每轮一个新任务）")
    args = parser.parse_args()

    from agent.config.settings import get_settings

    settings = get_settings()
    print(f"目标库：{settings.db_url}")
    print(f"并发：{args.workers} 个进程 × {args.rounds} 轮\n")
    return asyncio.run(_run(args.workers, args.rounds))


if __name__ == "__main__":
    sys.exit(main())
