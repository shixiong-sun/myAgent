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

from agent.api.routes import approvals, chat, conversations, devices, tasks, ws
from agent.config.settings import get_settings
from agent.core.logging import get_logger, setup_logging
from agent.db.session import close_db, init_db

logger = get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """应用生命周期：启动时准备资源，退出时释放。"""
    settings = get_settings()
    setup_logging(settings.log_level)
    settings.ensure_dirs()
    logger.info("JARVIS 云端启动：模型=%s，库=%s", settings.deepseek_model, settings.db_url)
    await init_db()
    try:
        yield
    finally:
        await close_db()
        logger.info("JARVIS 云端已停止")


def create_app() -> FastAPI:
    """构造应用（工厂函数的写法方便测试里造独立实例）。"""
    app = FastAPI(
        title="JARVIS Cloud",
        version="1.0.0",
        description="云端大脑：意图识别、任务规划、审批、调度、验证、汇报。",
        lifespan=lifespan,
    )
    app.include_router(chat.router)
    app.include_router(conversations.router)
    app.include_router(tasks.router)
    app.include_router(approvals.router)
    app.include_router(devices.router)
    app.include_router(ws.router)

    @app.get("/health", tags=["system"])
    async def health() -> dict[str, object]:
        """健康检查：顺便报告在线执行器数量，方便排查「为什么不下发」。"""
        from agent.services.registry import registry

        return {
            "ok": True,
            "devices_online": len(registry.list()),
            "model": get_settings().deepseek_model,
        }

    return app


app = create_app()
