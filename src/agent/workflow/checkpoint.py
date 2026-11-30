"""LangGraph 状态持久化：把「图执行到哪了」从内存搬到磁盘。

为什么必须落盘（V1 的洞）：
    旧版用 InMemorySaver，进程一重启线程就没了。用户批准时图已经找不到线程，
    `ainvoke(Command(resume=...))` 必然失败，只能靠数据库里的审批记录兜底，
    于是「重启前暂停的任务」只能被判成失败。

落盘之后：
    重启后仍然能 resume 到 finalize，用户的批准流程是完整的；
    但授权凭据仍然只认 task_approvals 表 —— checkpointer 只是流程状态，
    不是权限，这两件事一定要分开看。

后端选择：
    SQLite（默认）→ AsyncSqliteSaver，文件 data/langgraph_checkpoints.db；
    PostgreSQL（DATABASE_URL 是 postgresql+asyncpg://）→ AsyncPostgresSaver，
    需要额外装 langgraph-checkpoint-postgres + psycopg，没装会在启动时直接报错。
"""

from __future__ import annotations

import importlib
from typing import Any

import aiosqlite
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from agent.config.settings import Settings
from agent.core.logging import get_logger
from agent.workflow.graph import build_planning_graph
from agent.workflow.graph import planning_graph as _memory_graph

logger = get_logger(__name__)

# 运行期单例：lifespan 启动时初始化，退出时释放
_graph: Any | None = None
_close: Any | None = None
_backend = "memory"


def get_planning_graph() -> Any:
    """取运行期的规划图。

    没初始化（单元测试、一次性 CLI 命令、langgraph dev 预览）时退回内存版，
    保证调用方永远不用写 `if graph is None`。
    """
    return _graph if _graph is not None else _memory_graph


def checkpoint_backend() -> str:
    """当前使用的 checkpointer 后端描述（写日志 / /health 用）。"""
    return _backend


async def init_planning_graph(settings: Settings) -> str:
    """按配置建持久化 checkpointer 并编译规划图。重复调用是幂等的。"""
    global _graph, _close, _backend

    if _graph is not None:
        return _backend

    if settings.db_url.startswith("postgresql"):
        saver, closer, desc = await _open_postgres_saver(settings.db_url)
    else:
        saver, closer, desc = await _open_sqlite_saver(settings)

    _graph = build_planning_graph(saver)
    _close = closer
    _backend = desc
    logger.info("规划图 checkpointer 就绪：%s", desc)
    return desc


async def close_planning_graph() -> None:
    """释放 checkpointer（进程退出时调）。"""
    global _graph, _close, _backend

    closer = _close
    _graph = None
    _close = None
    _backend = "memory"
    if closer is not None:
        try:
            await closer()
        except Exception as exc:  # noqa: BLE001 - 退出清理失败不值得崩进程
            logger.warning("checkpointer 关闭失败：%s", exc)


async def _open_sqlite_saver(settings: Settings) -> tuple[Any, Any, str]:
    """开一个 SQLite checkpointer（WAL，允许并发读）。"""
    path = settings.checkpoint_db_path
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = await aiosqlite.connect(str(path))
    # 与业务库同样的取舍：读多写少，WAL 下并发读不会被写阻塞
    await conn.execute("PRAGMA journal_mode=WAL")
    await conn.execute("PRAGMA busy_timeout=10000")
    await conn.commit()

    saver = AsyncSqliteSaver(conn)
    await saver.setup()

    async def _closer() -> None:
        await conn.close()

    return saver, _closer, f"sqlite:{path}"


async def _open_postgres_saver(url: str) -> tuple[Any, Any, str]:
    """开一个 Postgres checkpointer（多实例部署用；依赖需自行安装）。"""
    # 用 importlib 而不是直接 import：这个包是可选依赖，没装时 mypy/ruff 也不该报错，
    # 而运行期真要用的时候要给出「该装什么」的明确提示，而不是一个 ImportError traceback。
    try:
        module = importlib.import_module("langgraph.checkpoint.postgres.aio")
        postgres_saver = module.AsyncPostgresSaver
    except ImportError as exc:  # pragma: no cover - 取决于是否装了可选依赖
        raise RuntimeError(
            "DATABASE_URL 指向 PostgreSQL，但没装 checkpointer 依赖。"
            "请执行：uv add 'langgraph-checkpoint-postgres' 'psycopg[binary]'"
        ) from exc

    # LangGraph 的 psycopg 连接串不接受 SQLAlchemy 的 +asyncpg 方言后缀
    conninfo = url.replace("postgresql+asyncpg://", "postgresql://").replace(
        "postgresql+psycopg://", "postgresql://"
    )
    manager = postgres_saver.from_conn_string(conninfo)
    saver = await manager.__aenter__()
    await saver.setup()

    async def _closer() -> None:
        await manager.__aexit__(None, None, None)

    return saver, _closer, "postgres"
