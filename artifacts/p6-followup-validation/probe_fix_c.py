# ruff: noqa: D
"""Fix C 独立探针：setup_logging("DEBUG") 下数据库驱动参数日志受限，应用 DEBUG 可见。"""

from __future__ import annotations

import asyncio
import io
import logging
import os
import tempfile

import aiosqlite

from agent.core.logging import setup_logging


async def main() -> None:
    log_buffer = io.StringIO()
    captured: list[str] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            captured.append(record.getMessage())

    setup_logging("DEBUG")
    logging.getLogger().addHandler(_Capture())
    # 将 setup_logging 的 stdout handler 输出也捕获到 buffer（避免污染证据里的敏感标记扫描）
    for handler in logging.getLogger().handlers:
        if isinstance(handler, logging.StreamHandler) and handler.stream is not None:
            handler.setStream(log_buffer)

    print("root_level=", logging.getLogger().level)
    print("aiosqlite_effective=", logging.getLogger("aiosqlite").getEffectiveLevel())
    print(
        "sqlalchemy.engine_effective=",
        logging.getLogger("sqlalchemy.engine").getEffectiveLevel(),
    )
    print(
        "sqlalchemy.engine.Engine_effective=",
        logging.getLogger("sqlalchemy.engine.Engine").getEffectiveLevel(),
    )

    secret = "P6_PROBE_SQL_SECRET_4a9e"
    path = os.path.join(tempfile.mkdtemp(), "probe.db")
    async with aiosqlite.connect(path) as connection:
        await connection.execute("CREATE TABLE probe (val TEXT)")
        await connection.execute("INSERT INTO probe (val) VALUES (?)", (secret,))
        cursor = await connection.execute(
            "SELECT val FROM probe WHERE val = ?", (secret,)
        )
        row = await cursor.fetchone()
        await cursor.close()
    print("sqlite_row_matches=", bool(row and row[0] == secret))

    logging.getLogger("p6.probe.app").debug("APP_DEBUG_PROBE_VISIBLE")
    all_logs = "\n".join(captured) + "\n" + log_buffer.getvalue()
    print("app_debug_visible=", "APP_DEBUG_PROBE_VISIBLE" in all_logs)
    print("secret_in_logs=", secret in all_logs)
    print("sql_text_in_logs=", "SELECT val FROM probe" in all_logs)


if __name__ == "__main__":
    asyncio.run(main())
