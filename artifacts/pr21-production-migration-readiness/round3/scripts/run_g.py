"""SQLite 场景 G（开发环境兼容）：G1 全新库 create_all；G2 删列后补列逻辑仍在。"""

from __future__ import annotations

import json
import sqlite3
import sys

sys.path.insert(0, "/Users/sunchangpeng/.hermes/cache/scratch/pr21/round3/scripts")

from sqlite_scenarios import Api, prepare, tables, write_json  # noqa: E402


def columns(db, table: str) -> list[str]:
    con = sqlite3.connect(db)
    try:
        return [r[1] for r in con.execute(f"pragma table_info({table})").fetchall()]
    finally:
        con.close()


def g1() -> dict[str, object]:
    db, out = prepare("G1_dev_fresh")
    api = Api(db, "development", out)
    res = api.start(wait_seconds=40)
    api.stop()
    data = {
        "scenario": "G1_开发环境全新库create_all",
        "startup": {"started": res.get("started"), "http": res.get("code"), "exit_code": res.get("exit_code")},
        "health_body": res.get("body"),
        "tables_after": tables(db),
        "table_count": len(tables(db)),
        "alembic_version_table_present": "alembic_version" in tables(db),
        "log_tail": api.log_path.read_text(errors="replace")[-1500:],
    }
    write_json(out, "result.json", data)
    return data


def g2() -> dict[str, object]:
    db, out = prepare("G2_dev_sqlite_add_columns")
    api = Api(db, "development", out)
    res = api.start(wait_seconds=40)
    api.stop()
    first_cols = columns(db, "agents")
    con = sqlite3.connect(db)
    con.execute("alter table agents drop column permission_ceiling")
    con.execute("alter table agents drop column active_runs")
    con.commit()
    con.close()
    after_drop = columns(db, "agents")
    api2 = Api(db, "development", out)
    # 第二次启动日志放到单独文件，避免覆盖第一次
    api2.log_path = out / "uvicorn_second_start.log"
    res2 = api2.start(wait_seconds=40)
    api2.stop()
    after_restart = columns(db, "agents")
    data = {
        "scenario": "G2_开发环境SQLite补列兜底",
        "first_start": {"started": res.get("started"), "http": res.get("code")},
        "agents_columns_first": first_cols,
        "agents_columns_after_drop": after_drop,
        "second_start": {"started": res2.get("started"), "http": res2.get("code"), "exit_code": res2.get("exit_code")},
        "health_body_second": res2.get("body"),
        "agents_columns_after_restart": after_restart,
        "log_tail_second": api2.log_path.read_text(errors="replace")[-1200:],
    }
    write_json(out, "result.json", data)
    return data


if __name__ == "__main__":
    for fn in (g1, g2):
        r = fn()
        slim = {k: r[k] for k in r if k not in ("log_tail", "log_tail_second", "health_body", "first_start")}
        if "health_body" in r and r.get("health_body"):
            try:
                hb = json.loads(str(r["health_body"]))
                slim["health_ok"] = hb.get("ok")
                slim["health_migrations"] = hb.get("database_migrations")
            except Exception:  # noqa: BLE001
                slim["health_body_raw"] = str(r["health_body"])[:200]
        print(json.dumps(slim, ensure_ascii=False)[:1500])
