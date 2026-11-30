"""日志配置：全项目共用一个格式，方便用 wc/grep 直接看服务端日志。

为什么不用 structlog / loguru：
    V1 只需要「时间 级别 模块: 消息」，标准库 logging 足够，
    少一个依赖就少一个版本兼容坑（尤其 Python 3.12/3.14 混用时）。
"""

from __future__ import annotations

import logging
import sys

_CONFIGURED = False


def setup_logging(level: str = "INFO") -> None:
    """初始化根 logger。重复调用无副作用（幂等）。"""
    global _CONFIGURED
    if _CONFIGURED:
        return

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(
        logging.Formatter(
            fmt="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
            datefmt="%H:%M:%S",
        )
    )

    root = logging.getLogger()
    root.handlers.clear()  # 避免 uvicorn / pytest 重复挂 handler 导致一行日志打两遍
    root.addHandler(handler)
    root.setLevel(level.upper())

    # 第三方库的噪音调高门槛：httpx 每次请求都打 INFO，太吵
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("websockets").setLevel(logging.WARNING)

    _CONFIGURED = True


def get_logger(name: str) -> logging.Logger:
    """按模块名取 logger，惯例是传 __name__。"""
    return logging.getLogger(name)
