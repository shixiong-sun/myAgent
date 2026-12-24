"""PR #11 迁移专项：fresh sqlite 上 upgrade head / downgrade 一步 / 再 upgrade。"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path("/Users/sunchangpeng/myAgent-pr11")
PY = str(REPO / ".venv/bin/python")
OUT = Path("/Users/sunchangpeng/.hermes/cache/scratch/pr11/round1/probes")


def run_alembic(db: Path, *args: str) -> tuple[int, str]:
    env = dict(os.environ)
    env["DATABASE_URL"] = f"sqlite+aiosqlite:///{db}"
    env["PYTHONPATH"] = str(REPO / "src")
    env.pop("HTTP_PROXY", None)
    env.pop("HTTPS_PROXY", None)
    proc = subprocess.run(
        [PY, "-m", "alembic", "-c", str(REPO / "alembic.ini"), *args],
        cwd=str(REPO),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    return proc.returncode, (proc.stdout + proc.stderr)[-1500:]


def columns(db: Path) -> list[str]:
    con = sqlite3.connect(db)
    try:
        return [row[1] for row in con.execute("PRAGMA table_info(execution_logs)").fetchall()]
    finally:
        con.close()


def indexes(db: Path) -> list[str]:
    con = sqlite3.connect(db)
    try:
        return [row[1] for row in con.execute("PRAGMA index_list(execution_logs)").fetchall()]
    finally:
        con.close()


def main() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="pr11-mig-"))
    db = tmp / "mig.db"
    result: dict[str, object] = {"db": str(db)}
    steps: list[dict[str, object]] = []

    code, out = run_alembic(db, "upgrade", "head")
    cols = columns(db)
    idx = indexes(db)
    steps.append(
        {
            "step": "upgrade_head_fresh",
            "exit": code,
            "has_run_id_column": "run_id" in cols,
            "has_run_id_index": "ix_execution_logs_run_id" in idx,
            "output_tail": out[-600:],
        }
    )

    # 插入一行带 run_id 的日志 + 一行旧式无 run_id 日志，验证兼容
    con = sqlite3.connect(db)
    try:
        now = "2026-12-24 12:00:00"
        con.execute(
            "INSERT INTO execution_logs (task_id, kind, level, message, run_id, subtask_id, agent_id, created_at) "
            "VALUES ('t_mig','agent_log','info','new-row','run_x','sub_x','agent_x',?)",
            (now,),
        )
        con.execute(
            "INSERT INTO execution_logs (task_id, kind, level, message, run_id, created_at) "
            "VALUES ('t_mig','log','info','legacy-row',NULL,?)",
            (now,),
        )
        con.commit()
    finally:
        con.close()

    code, out = run_alembic(db, "downgrade", "b7c8d9e0f1a2")
    cols_down = columns(db)
    idx_down = indexes(db)
    steps.append(
        {
            "step": "downgrade_to_prev_revision",
            "exit": code,
            "run_id_column_removed": "run_id" not in cols_down,
            "run_id_index_removed": "ix_execution_logs_run_id" not in idx_down,
            "output_tail": out[-600:],
        }
    )

    code, out = run_alembic(db, "upgrade", "head")
    cols_up = columns(db)
    idx_up = indexes(db)
    # 降级会重建表：旧数据是否保留取决于 Alembic SQLite batch 行为，这里记录事实
    con = sqlite3.connect(db)
    try:
        row_count = con.execute("SELECT COUNT(*) FROM execution_logs").fetchone()[0]
        legacy = con.execute(
            "SELECT message, run_id FROM execution_logs WHERE message='legacy-row'"
        ).fetchone()
    finally:
        con.close()
    steps.append(
        {
            "step": "upgrade_head_again",
            "exit": code,
            "run_id_column_restored": "run_id" in cols_up,
            "run_id_index_restored": "ix_execution_logs_run_id" in idx_up,
            "rows_after_roundtrip": row_count,
            "legacy_row": list(legacy) if legacy else None,
            "output_tail": out[-600:],
        }
    )

    code_head, out_head = run_alembic(db, "current")
    steps.append({"step": "alembic_current", "exit": code_head, "output": out_head.strip()[-300:]})
    result["steps"] = steps
    result["pass"] = bool(
        steps[0]["exit"] == 0
        and steps[0]["has_run_id_column"]
        and steps[0]["has_run_id_index"]
        and steps[1]["exit"] == 0
        and steps[1]["run_id_column_removed"]
        and steps[1]["run_id_index_removed"]
        and steps[2]["exit"] == 0
        and steps[2]["run_id_column_restored"]
        and steps[2]["run_id_index_restored"]
    )
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "migrations.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False)[:1600])


if __name__ == "__main__":
    main()
