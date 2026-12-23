"""FastAPI 应用入口。

启动方式（开发）：
    uv run uvicorn agent.api.main:app --reload --port 8765

职责：
    1. 生产环境先校验 Alembic 迁移状态，开发/测试环境按需建表；
    2. 初始化日志与运行资源；
    3. 挂载 HTTP 路由与执行器 WebSocket 网关。
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from agent.api.routes import (
    agents,
    app_update,
    approvals,
    asr,
    attachments,
    automations,
    chat,
    conversations,
    devices,
    dispatch,
    events,
    maintenance,
    memories,
    overview,
    reminders,
    search,
    sessions,
    tasks,
    tools,
    workspaces,
    ws,
)
from agent.config.settings import get_settings
from agent.core.logging import get_logger, setup_logging
from agent.core.utils import utcnow
from agent.db.migration_readiness import (
    get_migration_status,
    require_current_migrations,
)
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

    启动阶段做的事：
        0. 生产环境配置硬校验：令牌缺失 / 弱令牌直接拒绝启动；
        1. 生产环境校验 Alembic 已到当前全部 heads，且禁止 create_all 自动补表；
           开发/测试环境保留 create_all 兼容行为；
        2. 播种 Agent 注册表（每个副本都要做：它读的是共享库）；
        3. **抢实例租约**：只有主副本才把上一个进程留下的半路任务标成 failed，
           并启动提醒轮询 / 健康巡检 —— 否则两个副本会各推一遍提醒；
        4. 初始化持久化 checkpointer + 事件 writer（这两个是本进程自用的，不分主从）；
        5. 退出时先让出租约、再停轮询器，最后关 checkpointer 与数据库。

    多副本语义见 ``docs/orchestrator/ARCHITECTURE.md`` 与
    ``src/agent/services/instance_lock.py``；``INSTANCE_LOCK_ENABLED=false``
    回到旧的单副本行为（仍然可用，但重复派发的风险由部署方自己承担）。
    """
    settings = get_settings()
    settings.validate_for_production()
    setup_logging(settings.log_level, settings.log_format)
    settings.ensure_dirs()
    logger.info(
        "小小 云端启动：环境=%s，模型=%s，数据库驱动=%s，实例=%s",
        settings.app_env,
        settings.deepseek_model,
        settings.db_url.split(":", 1)[0],
        settings.resolved_instance_id,
    )
    if settings.is_production:
        # 必须在任何 create_all / 自动补列之前检查；否则空库会被伪装成健康库。
        migration_status = await require_current_migrations()
        logger.info(
            "生产数据库迁移已验证：current=%s",
            migration_status["current"],
        )
        await init_db(create_tables=False)
    else:
        await init_db()

    from agent.agents.registry import agent_registry, seed_agents_from_config
    from agent.db.session import get_session_factory
    from agent.services.automation_scheduler import automation_scheduler
    from agent.services.event_store import event_store
    from agent.services.health_scheduler import health_scheduler
    from agent.services.instance_lock import InstanceLockService, LeaderLease
    from agent.services.reminder_scheduler import reminder_scheduler
    from agent.services.task_reconciler import task_reconciler
    from agent.services.task_service import TaskService

    session_factory = get_session_factory()
    async with session_factory() as session:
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
    # 事件 writer 只写本进程发布的事件，不需要选主；放前面是为了让
    # 抢主过程中产生的日志/事件也有落库通道。
    await event_store.start()
    await event_store.purge(days=settings.event_retention_days)

    reconciliation_done = False

    async def on_elected() -> None:
        """成为主之后才跑：启动对账 + 提醒轮询 + 健康巡检。"""
        nonlocal reconciliation_done
        if not reconciliation_done:
            # 对账只在「第一次成为主」时做一次：本进程中途让位又抢回来时，
            # 自己的 dispatcher 可能还有在跑的 run，再对账会把自己的活判死。
            async with session_factory() as session:
                recovered = await TaskService(session).recover_interrupted(
                    on_slot_released=agent_registry.note_run_finished
                )
            if recovered:
                logger.warning(
                    "启动对账：收尾了 %d 个中断任务（%s）",
                    len(recovered),
                    "、".join(task.id for task in recovered[:5]),
                )
            reconciliation_done = True
        await reminder_scheduler.start()
        await health_scheduler.start()
        await automation_scheduler.start()
        # 任务恢复轮询：把「该跑却没在跑」的任务重新入队。只在主副本跑，
        # 多副本下不会有两个副本把同一个任务重新拉起来（任务租约 + 原子抢占）。
        await task_reconciler.start()

    async def on_lost() -> None:
        """让位之后：停掉只在主位运行的协程，避免和新主重复干活。"""
        await reminder_scheduler.stop()
        await health_scheduler.stop()
        await automation_scheduler.stop()
        await task_reconciler.stop()

    lease: LeaderLease | None = None
    if settings.instance_lock_enabled:
        lease = LeaderLease(
            InstanceLockService.from_settings(session_factory, settings),
            on_elected=on_elected,
            on_lost=on_lost,
        )
        app.state.leader_lease = lease
        is_leader = await lease.start()
        logger.info(
            "实例租约：%s（实例=%s）",
            "本副本为主" if is_leader else "本副本为从，等待接管",
            settings.resolved_instance_id,
        )
    else:
        # 关掉选主 = 旧行为：启动即对账、即起轮询器（单副本部署）
        logger.info("实例租约已关闭（INSTANCE_LOCK_ENABLED=false）：按单副本运行")
        await on_elected()

    try:
        yield
    finally:
        if lease is not None:
            # 先让出租约再关库：滚动重启时下一个副本能立刻接，不用等 TTL
            await lease.stop()
        await health_scheduler.stop()
        await event_store.stop()
        await reminder_scheduler.stop()
        await automation_scheduler.stop()
        await task_reconciler.stop()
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
        # FastAPI 0.162+ 原生 OTel：保留 HTTP/WebSocket traces 和 metrics，
        # 默认不导出异常日志，避免请求体/敏感信息未经脱敏流入观测平台。
        # 安装 .[observability] 并设置 FASTAPI_OTEL_AUTO_CONFIGURE=true 才会启用 OTLP。
        telemetry={"tracing": True, "metrics": True, "logs": False},
    )
    app.include_router(chat.router)
    app.include_router(attachments.router)
    app.include_router(asr.router)
    app.include_router(app_update.router)
    app.include_router(agents.router)
    app.include_router(conversations.router)
    app.include_router(tasks.router)
    app.include_router(tools.router)
    app.include_router(approvals.router)
    app.include_router(devices.router)
    app.include_router(dispatch.router)
    app.include_router(events.router)
    app.include_router(memories.router)
    app.include_router(reminders.router)
    app.include_router(search.router)
    app.include_router(sessions.router)
    app.include_router(workspaces.router)
    app.include_router(automations.router)
    app.include_router(automations.webhook_router)
    app.include_router(overview.router)
    app.include_router(maintenance.router)
    app.include_router(ws.router)

    # 控制中心概览要显示「运行了多久」，这里记一次进程启动时间（重启即重置）
    app.state.started_at = utcnow()

    async def _scheduler_metrics() -> dict[str, object]:
        """调度器关键指标：活跃任务数、未决运行数、恢复轮询是否在跑。

        这些数字回答的是「它真的在动吗」：active_tasks>0 说明有活在跑；
        orphan_candidates>0 说明有任务该跑却没在跑（等恢复轮询接手）。
        """
        from sqlalchemy import func, select

        from agent.db.models import AgentRun, Task
        from agent.db.session import get_session_factory
        from agent.services.task_reconciler import task_reconciler

        try:
            async with get_session_factory()() as session:
                active_tasks = int(
                    (
                        await session.scalar(
                            select(func.count(Task.id)).where(
                                Task.status.in_(["running", "aggregating", "approved"])
                            )
                        )
                    )
                    or 0
                )
                open_runs = int(
                    (
                        await session.scalar(
                            select(func.count(AgentRun.id)).where(
                                AgentRun.status.in_(["pending", "running"])
                            )
                        )
                    )
                    or 0
                )
                lease_holders = int(
                    (
                        await session.scalar(
                            select(func.count(Task.id)).where(
                                Task.lease_owner.is_not(None),
                                Task.status.in_(["running", "aggregating", "approved"]),
                            )
                        )
                    )
                    or 0
                )
        except Exception:  # noqa: BLE001 - 指标取不到不能让 /health 挂掉
            return {"available": False}
        worker = getattr(task_reconciler, "_task", None)
        receipt_metrics: dict[str, object]
        try:
            from agent.services.result_receipts import result_receipt_service

            receipt_metrics = {"available": True, **await result_receipt_service.stats()}
        except Exception:  # noqa: BLE001 - 回执指标取不到不能让 /health 挂掉
            receipt_metrics = {"available": False}
        return {
            "available": True,
            "active_tasks": active_tasks,
            "open_runs": open_runs,
            "leased_tasks": lease_holders,
            "reconciler_running": bool(worker is not None and not worker.done()),
            "result_receipts": receipt_metrics,
        }

    @app.get("/health", tags=["system"])
    async def health() -> Any:
        """健康/就绪检查：生产数据库迁移不完整时返回 HTTP 503。"""
        from agent.services.event_store import event_store
        from agent.services.instance_lock import LeaderLease
        from agent.services.registry import registry

        lease: LeaderLease | None = getattr(app.state, "leader_lease", None)
        online_devices = registry.list()
        outbox_devices = [
            (device.device_id, device.result_outbox_stats)
            for device in online_devices
            if device.result_outbox_stats
            and device.result_outbox_stats.get("available") is not False
        ]
        outbox_unavailable = sum(
            1
            for device in online_devices
            if not device.result_outbox_stats
            or device.result_outbox_stats.get("available") is False
        )
        outbox_pending = sum(
            int(stats.get("pending_results", 0) or 0)
            for _, stats in outbox_devices
        )
        outbox_dead = sum(
            int(stats.get("dead_letter_results", 0) or 0)
            for _, stats in outbox_devices
        )
        outbox_attempts = sum(
            int(stats.get("delivery_attempts", 0) or 0)
            for _, stats in outbox_devices
        )
        outbox_ages = [
            float(stats["oldest_pending_age_seconds"])
            for _, stats in outbox_devices
            if stats.get("oldest_pending_age_seconds") is not None
        ]
        migration_status: dict[str, object]
        if get_settings().is_production:
            # 启动后若有人误操作数据库降级，健康检查也必须及时暴露。
            migration_status = await get_migration_status()
        else:
            migration_status = {
                "ok": True,
                "status": "not_required",
                "current": [],
                "expected": [],
            }

        payload: dict[str, object] = {
            "ok": bool(migration_status["ok"]),
            "database_migrations": migration_status,
            "devices_online": len(online_devices),
            "agent_result_outbox": {
                "reported_devices": len(outbox_devices),
                "unavailable_devices": outbox_unavailable,
                "pending_results": outbox_pending,
                "dead_letter_results": outbox_dead,
                "delivery_attempts": outbox_attempts,
                "oldest_pending_age_seconds": max(outbox_ages) if outbox_ages else None,
                "devices": [
                    {
                        "device_id": device_id,
                        **stats,
                    }
                    for device_id, stats in outbox_devices
                ],
            },
            "model": get_settings().deepseek_model,
            # 方便确认「重启后能不能恢复暂停中的图」：memory 意味着重启就丢
            "checkpointer": checkpoint_backend(),
            # 多副本部署时一眼看出「这台是不是主」：主副本才跑提醒轮询与健康巡检
            "leader": bool(lease is not None and lease.is_leader),
            # 事件写入侧的真实状况：dropped>0 说明队列被灌满过，
            # write_failed>0 说明库写不进去（重试后仍失败的条数），
            # queue_depth 一直很大说明 writer 跟不上调度
            "events": event_store.stats(),
            # 调度侧关键指标（阶段 7）：一眼看出「有没有任务卡住 / 恢复轮询是否在跑」
            "scheduler": await _scheduler_metrics(),
        }
        if not migration_status["ok"]:
            return JSONResponse(status_code=503, content=payload)
        return payload

    return app


app = create_app()
