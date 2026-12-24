"""日志配置：全项目共用一个格式，方便用 wc/grep 直接看服务端日志。

为什么不用 structlog / loguru：
    V1 只需要「时间 级别 模块: 消息」，标准库 logging 足够，
    少一个依赖就少一个版本兼容坑（尤其 Python 3.12/3.14 混用时）。

为什么又要加 JSON / 请求上下文（阶段 7）：
    排障时最常问的是「这条日志属于哪个任务/哪次运行」。文本格式里只能靠人肉 grep，
    接入日志平台更是没法按字段检索。所以加两样东西，都不引入新依赖：
      - ``LOG_FORMAT=json`` 时输出单行 JSON（字段固定，便于采集）；
      - ``bind_context(task_id=...)`` 用 contextvars 给当前逻辑链路打标，
        该链路内所有日志自动带上这些字段，异步任务之间互不串味。
"""

from __future__ import annotations

import contextvars
import json
import logging
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

_CONFIGURED = False

# 当前逻辑链路的上下文（task_id / subtask_id / agent_id / run_id / instance_id）。
# 用 contextvars 而不是全局变量：asyncio 的每个任务有独立上下文，不会互相污染。
_LOG_CONTEXT: contextvars.ContextVar[dict[str, str]] = contextvars.ContextVar(
    "log_context", default={}
)


@contextmanager
def bind_context(**fields: str) -> Iterator[None]:
    """给当前逻辑链路绑定日志字段（退出时自动恢复）。

    用法：``with bind_context(task_id=task.id): ...`` —— 块内所有日志自动带上 task_id。
    嵌套时内层覆盖同名字段，外层字段保留。
    """
    token = _LOG_CONTEXT.set({**_LOG_CONTEXT.get(), **{k: str(v) for k, v in fields.items()}})
    try:
        yield
    finally:
        _LOG_CONTEXT.reset(token)


class _ContextFilter(logging.Filter):
    """把 contextvars 里的字段塞进每条日志记录。"""

    def filter(self, record: logging.LogRecord) -> bool:
        record.log_context = _LOG_CONTEXT.get()
        return True


class _TextFormatter(logging.Formatter):
    """文本格式：尾部追加 [k=v ...]，没上下文时不加，保持旧观感。"""

    def format(self, record: logging.LogRecord) -> str:
        base = super().format(record)
        context: dict[str, str] = getattr(record, "log_context", {}) or {}
        if context:
            tail = " ".join(f"{key}={value}" for key, value in context.items())
            return f"{base} [{tail}]"
        return base


class _JsonFormatter(logging.Formatter):
    """单行 JSON：时间/级别/模块/消息 + 上下文 + 异常栈。"""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        payload.update(getattr(record, "log_context", {}) or {})
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def setup_logging(level: str = "INFO", fmt: str = "text") -> None:
    """初始化根 logger。重复调用无副作用（幂等，但允许首次之外切换格式）。"""
    global _CONFIGURED

    handler = logging.StreamHandler(sys.stdout)
    if fmt.strip().lower() == "json":
        handler.setFormatter(_JsonFormatter())
    else:
        handler.setFormatter(
            _TextFormatter(
                fmt="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
                datefmt="%H:%M:%S",
            )
        )
    handler.addFilter(_ContextFilter())

    root = logging.getLogger()
    root.handlers.clear()  # 避免 uvicorn / pytest 重复挂 handler 导致一行日志打两遍
    root.addHandler(handler)
    root.setLevel(level.upper())

    # 第三方库的噪音调高门槛：httpx 每次请求都打 INFO，太吵
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("websockets").setLevel(logging.WARNING)
    # 数据库驱动/SQLAlchemy 在 DEBUG 下可能输出 SQL 绑定参数，其中包含
    # AgentRun.output/meta、Subtask.result 等原始任务内容。根 logger 即使设为
    # DEBUG，也不允许这些第三方 logger 把持久化数据写进应用日志。
    logging.getLogger("aiosqlite").setLevel(logging.WARNING)
    logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)

    _CONFIGURED = True


def get_logger(name: str) -> logging.Logger:
    """按模块名取 logger，惯例是传 __name__。"""
    return logging.getLogger(name)
