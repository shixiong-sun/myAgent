"""FastAPI 应用入口。

启动方式（开发）：
    uv run uvicorn agent.api.main:app --reload --port 8765

职责：
    1. 启动时建表、初始化日志；
    2. 挂载四组路由：对话 / 任务 / 审批 / 设备，外加执行器 WebSocket 网关。
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI

from agent.api.routes import (
    agents,
    app_update,
    approvals,
    asr,
    attachments,
    chat,
    conversations,
    devices,
    dispatch,
    events,
    memories,
    reminders,
    search,
    tasks,
    ws,
)
from agent.config.settings import get_settings
from agent.core.logging import get_logger, setup_logging
from agent.db.session import close_db, init_db
from agent.workflow.checkpoint import (
    checkpoint_backend,
    close_planning_graph,
    init_planning_graph,
)

logger = get_logger(__name__)

@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """应用生命周期：启动时准备资源，退出时释放。

    启动阶段多做四件事（都是 V1 事后补的可靠性缺口）：
        0. 生产环境配置硬校验：令牌缺失 / 弱令牌直接拒绝启动（不是警告）；
        1. 建表 + 把上一个进程留下的半路任务标成 failed，不让它永久卡在 running；
        2. 初始化持久化 checkpointer（重启后仍能恢复暂停中的审批流程）+ 启动提醒轮询器；
        3. 退出时先停轮询器，再关 checkpointer 与数据库。
    """
    settings = get_settings()
    settings.validate_for_production()
    setup_logging(settings.log_level)
    settings.ensure_dirs()
    logger.info(
        "小小 云端启动：环境=%s，模型=%s，库=%s",
        settings.app_env,
        settings.deepseek_model,
        settings.db_url,
    )
    await init_db()

    from agent.agents.registry import agent_registry, seed_agents_from_config
    from agent.db.session import get_session_factory
    from agent.services.reminder_scheduler import reminder_scheduler
    from agent.services.task_service import TaskService

    async with get_session_factory()() as session:
        recovered = await TaskService(session).recover_interrupted()
        if recovered:
            logger.warning("启动对账：收尾了 %d 个中断任务（%s）", len(recovered),
                           "、".join(task.id for task in recovered[:5]))
        seeded = await seed_agents_from_config(session)
    loaded = await agent_registry.load_from_db()
    logger.info("Agent 注册表就绪：%d 个（配置播种 %d 条）", len(loaded), seeded)
    # 并发名额按真实 running run 重算：上个进程被杀时来不及 release 的僵尸名额在这里校正
    await agent_registry.sync_active_runs()
    # 生产校验的第二段：库建好、Agent 播种完才查得到真实数量。
    # agents 模式下没有任何启用 Agent = 任务永远无人可派，必须在启动时拦住。
    settings.validate_for_production(
        enabled_agent_count=sum(1 for record in loaded if record.enabled)
    )

    await init_planning_graph(settings)
    await reminder_scheduler.start()
    from agent.services.event_store import event_store
    from agent.services.health_scheduler import health_scheduler

    # 事件持久化：先启动 writer，再清理过期事件（历史/断线补投都靠它）
    await event_store.start()
    await event_store.purge(days=settings.event_retention_days)
    await health_scheduler.start()
    try:
        yield
    finally:
        await health_scheduler.stop()
        await event_store.stop()
        await reminder_scheduler.stop()
        await close_planning_graph()
        await close_db()
        logger.info("小小 云端已停止")


def create_app() -> FastAPI:
    """构造应用（工厂函数的写法方便测试里造独立实例）。"""
    app = FastAPI(
        title="小小 Cloud",
        version="1.0.0",
        description="云端大脑：意图识别、任务规划、审批、调度、验证、汇报。",
        lifespan=lifespan,
    )
    app.include_router(chat.router)
    app.include_router(attachments.router)
    app.include_router(asr.router)
    app.include_router(app_update.router)
    app.include_router(agents.router)
    app.include_router(conversations.router)
    app.include_router(tasks.router)
    app.include_router(approvals.router)
    app.include_router(devices.router)
    app.include_router(dispatch.router)
    app.include_router(events.router)
    app.include_router(memories.router)
    app.include_router(reminders.router)
    app.include_router(search.router)
    app.include_router(ws.router)

    @app.get("/health", tags=["system"])
    async def health() -> dict[str, object]:
        """健康检查：顺便报告在线执行器数量，方便排查「为什么不下发」。"""
        from agent.services.event_store import event_store
        from agent.services.registry import registry

        return {
            "ok": True,
            "devices_online": len(registry.list()),
            "model": get_settings().deepseek_model,
            # 方便确认「重启后能不能恢复暂停中的图」：memory 意味着重启就丢
            "checkpointer": checkpoint_backend(),
            # 事件写入侧的真实状况：dropped>0 说明队列被灌满过，
            # write_failed>0 说明库写不进去（重试后仍失败的条数），
            # queue_depth 一直很大说明 writer 跟不上调度
            "events": event_store.stats(),
        }

    return app


app = create_app()
