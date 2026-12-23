"""D8 第三轮：进程内 alembic upgrade 对 logger / 全局状态 / 数据库隔离的影响。"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import tempfile
from pathlib import Path

REPO = Path("/Users/sunchangpeng/myAgent-pr21")
OUT = Path("/Users/sunchangpeng/.hermes/cache/scratch/pr21/round3/probes/d8")
sys.path.insert(0, str(REPO / "src"))

os.environ["APP_ENV"] = "development"
os.environ.setdefault("API_TOKEN", "a" * 32)
os.environ.setdefault("DEVICE_TOKEN", "b" * 32)
os.environ.setdefault("NOTIFY_CHANNEL", "log")

from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402
from agent.config.settings import get_settings  # noqa: E402
import sqlite3  # noqa: E402


def snapshot() -> dict:
    loggers = {}
    for name, obj in logging.root.manager.loggerDict.items():
        if isinstance(obj, logging.Logger):
            loggers[name] = {
                "disabled": obj.disabled,
                "level": obj.level,
                "effective": logging.getLogger(name).getEffectiveLevel(),
            }
    root = logging.getLogger()
    return {
        "loggers": loggers,
        "root": {
            "level": root.level,
            "handlers": [type(h).__name__ for h in root.handlers],
            "disabled": root.disabled,
        },
    }


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    dev_db = REPO / "data" / "jarvis.db"
    dev_before = {"exists": dev_db.exists(), "size": dev_db.stat().st_size if dev_db.exists() else None}

    # 先创建几个带不同 disabled 状态的 logger（含项目自身 logger）
    probe_loggers = {
        "agent.probe.enabled": False,
        "agent.probe.disabled": True,
        "agent.probe.inherit": None,  # 不显式设置
    }
    for name, flag in probe_loggers.items():
        lg = logging.getLogger(name)
        if flag is not None:
            lg.disabled = flag

    before = snapshot()
    settings_before_id = id(get_settings())

    tmp_db = Path(tempfile.mkdtemp(prefix="pr21-d8-")) / "isolated.db"
    os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{tmp_db}"
    get_settings.cache_clear()
    settings_after_clear_id = id(get_settings())

    config = Config(str(REPO / "alembic.ini"))

    async def run() -> None:
        await asyncio.to_thread(command.upgrade, config, "head")

    asyncio.run(run())

    after = snapshot()

    # 对比已存在 logger 的 disabled
    changed_disabled = {
        name: (before["loggers"][name]["disabled"], after["loggers"].get(name, {}).get("disabled"))
        for name in before["loggers"]
        if after["loggers"].get(name, {}).get("disabled") != before["loggers"][name]["disabled"]
    }
    changed_level = {
        name: (before["loggers"][name]["level"], after["loggers"].get(name, {}).get("level"))
        for name in before["loggers"]
        if after["loggers"].get(name, {}).get("level") != before["loggers"][name]["level"]
    }
    new_disabled = {
        name: after["loggers"][name]["disabled"]
        for name in after["loggers"]
        if name not in before["loggers"] and after["loggers"][name]["disabled"]
    }

    # 临时库被迁移，开发库未动
    if tmp_db.exists():
        con = sqlite3.connect(tmp_db)
        tables = sorted(r[0] for r in con.execute("select name from sqlite_master where type='table'"))
        rev = con.execute("select version_num from alembic_version").fetchall() if "alembic_version" in tables else []
        con.close()
    else:
        tables, rev = [], []
    dev_after = {"exists": dev_db.exists(), "size": dev_db.stat().st_size if dev_db.exists() else None}

    # settings cache：清理后能读到新的 DATABASE_URL
    resolved_url = get_settings().db_url

    result = {
        "logger_count_before": len(before["loggers"]),
        "logger_count_after": len(after["loggers"]),
        "probe_loggers_before": {n: before["loggers"].get(n) for n in probe_loggers},
        "probe_loggers_after": {n: after["loggers"].get(n) for n in probe_loggers},
        "changed_disabled": changed_disabled,
        "changed_level": changed_level,
        "newly_created_disabled_loggers": new_disabled,
        "root_before": before["root"],
        "root_after": after["root"],
        "temp_db": {
            "path": str(tmp_db),
            "exists": tmp_db.exists(),
            "table_count": len(tables),
            "tables_sample": tables[:8],
            "alembic_version": [r[0] for r in rev],
        },
        "dev_db_before": dev_before,
        "dev_db_after": dev_after,
        "dev_db_untouched": dev_before == dev_after and dev_before["size"] in (0, None),
        "settings_cache_cleared_url_uses_tmp_db": str(tmp_db) in resolved_url,
        "settings_cache_cleared_picks_new_env": resolved_url.endswith("isolated.db"),
        "settings_id_changed_after_cache_clear": settings_before_id != settings_after_clear_id,
        "checks": {
            "no_enabled_logger_became_disabled": all(
                not after["loggers"].get(name, {}).get("disabled", True)
                for name, info in before["loggers"].items()
                if not info["disabled"]
            ),
            "temp_db_migrated": "alembic_version" in tables and len(rev) == 1,
            "dev_db_untouched": dev_before == dev_after,
            "settings_cache_isolated": str(tmp_db) in resolved_url,
        },
        "observations": {
            "pre_disabled_logger_was_re_enabled": changed_disabled,
            "note_pre_disabled": "CPython fileConfig(disable_existing_loggers=False) 会把已有 logger.disabled 统一赋为 False（stdlib _handle_existing_loggers: logger.disabled = disable_existing）",
            "root_handlers_changed": [h for h in after["root"]["handlers"] if h not in before["root"]["handlers"]],
            "root_level_before_after": [before["root"]["level"], after["root"]["level"]],
            "alembic_logger_level_before_after": [
                before["loggers"].get("alembic", {}).get("level"),
                after["loggers"].get("alembic", {}).get("level"),
            ],
        },
    }
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "d8_probe.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: result[k] for k in result if k != "probe_loggers_before"}, ensure_ascii=False, indent=2))
    print("ALL_D8_PROBE_CHECKS_PASS=", all(result["checks"].values()))


if __name__ == "__main__":
    main()
