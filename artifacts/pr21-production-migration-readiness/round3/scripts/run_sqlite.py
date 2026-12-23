"""跑 SQLite 场景 A..G，输出 JSON 证据。"""

from __future__ import annotations

import json
import shutil
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, "/Users/sunchangpeng/.hermes/cache/scratch/pr21/round3/scripts")

from sqlite_scenarios import (  # noqa: E402
    API_TOKEN,
    ART,
    PORT,
    REPO,
    SCRATCH,
    Api,
    alembic,
    base_env,
    prepare,
    revision_rows,
    set_revision,
    tables,
    write_json,
)

import subprocess  # noqa: E402

HEAD_FILE = SCRATCH / "head.txt"


def heads_in_repo() -> list[str]:
    env = base_env(SCRATCH / "db" / "probe.db", "development")
    out = subprocess.run(
        [str(Path("/Users/sunchangpeng/myAgent/.venv/bin/python")), "-m", "alembic", "heads"],
        cwd=REPO, env=env, capture_output=True, text=True, timeout=120,
    )
    return [line.split(" ")[0].strip() for line in out.stdout.splitlines() if "->" in line]


def run(cmd: list[str], env: dict[str, str]) -> tuple[int, str]:
    r = subprocess.run(cmd, cwd=REPO, env=env, capture_output=True, text=True, timeout=120)
    return r.returncode, (r.stdout + r.stderr)


def scenario_a() -> dict[str, object]:
    db, out = prepare("A_unmigrated_production")
    api = Api(db, "production", out)
    res = api.start(wait_seconds=30)
    api.stop()
    log = api.log_path.read_text(errors="replace")
    data = {
        "scenario": "A_未迁移_直接启动生产API",
        "db_path": str(db),
        "db_file_exists": db.exists(),
        "db_file_size": db.stat().st_size if db.exists() else 0,
        "startup": res,
        "tables_after": tables(db),
        "log_tail": log[-4000:],
        "gate_message_present": "生产数据库迁移检查未通过" in log,
        "create_all_bypass": "数据表已就绪" in log,
    }
    write_json(out, "result.json", data)
    return data


def scenario_b() -> dict[str, object]:
    db, out = prepare("B_migrated_production")
    mig = alembic(db, "upgrade", "head")
    (out / "alembic_upgrade.log").write_text(mig.stdout + mig.stderr, encoding="utf-8")
    rev_after = revision_rows(db)
    api = Api(db, "production", out)
    res = api.start(wait_seconds=40)
    extra: dict[str, object] = {}
    if res.get("started"):
        code, body = run(
            ["curl", "-s", "--noproxy", "*", "-H", f"X-API-Token: {API_TOKEN}",
             f"http://127.0.0.1:{PORT}/api/agents"], base_env(db, "production")
        )
        try:
            parsed = json.loads(body)
            items = parsed if isinstance(parsed, list) else parsed.get("agents", parsed.get("items", []))
            extra["agents_count"] = len(items)
            extra["agents_raw"] = (items if isinstance(items, list) else items)[:10].__str__()[:2000]
        except Exception as exc:  # noqa: BLE001
            extra["agents_parse_error"] = f"{type(exc).__name__}: {exc}; body={body[:500]}"
    health_body = res.get("body", "")
    api.stop()
    data = {
        "scenario": "B_迁移后正常启动",
        "alembic_exit": mig.returncode,
        "alembic_output_tail": (mig.stdout + mig.stderr)[-1500:],
        "revision_after_migrate": rev_after,
        "tables_after_migrate": tables(db),
        "table_count": len(tables(db)),
        "startup": {"started": res.get("started"), "http": res.get("code"), "exit_code": res.get("exit_code")},
        "health_body": health_body,
        "agents_probe": extra,
        "log_tail": api.log_path.read_text(errors="replace")[-2500:],
    }
    write_json(out, "result.json", data)
    return data


def _refuse_scenario(name: str, mutate) -> dict[str, object]:
    db, out = prepare(name)
    mig = alembic(db, "upgrade", "head")
    rev_before = revision_rows(db)
    mutation = mutate(db)
    api = Api(db, "production", out)
    res = api.start(wait_seconds=30)
    api.stop()
    log = api.log_path.read_text(errors="replace")
    data = {
        "scenario": name,
        "alembic_exit": mig.returncode,
        "revision_before_mutation": rev_before,
        "mutation": mutation,
        "revision_after_mutation": revision_rows(db),
        "startup": res,
        "tables_after": tables(db),
        "gate_message_present": "生产数据库迁移检查未通过" in log,
        "log_tail": log[-3500:],
    }
    write_json(out, "result.json", data)
    return data


def scenario_f() -> dict[str, object]:
    db, out = prepare("F_runtime_drift")
    mig = alembic(db, "upgrade", "head")
    head = revision_rows(db)[0]
    # 取一个真实存在的旧 revision
    rc, txt = run(["/Users/sunchangpeng/myAgent/.venv/bin/python", "-m", "alembic", "history"], base_env(db, "production"))
    old_rev = None
    entries = [line for line in txt.splitlines() if "->" in line]
    if entries:
        old_rev = entries[0].split("->")[0].strip()
    api = Api(db, "production", out)
    res = api.start(wait_seconds=40)
    from sqlite_scenarios import health  # noqa: PLC0415

    before = {"http": res.get("code"), "body": res.get("body")}
    set_revision(db, old_rev)
    code_old, body_old = health()
    set_revision(db, head)
    code_restored, body_restored = health()
    api.stop()
    data = {
        "scenario": "F_运行期间迁移状态漂移",
        "alembic_exit": mig.returncode,
        "head_revision": head,
        "old_revision_used": old_rev,
        "history_tail": txt[-800:],
        "health_before": before,
        "health_after_downgrade": {"http": code_old, "body": body_old},
        "health_after_restore": {"http": code_restored, "body": body_restored},
        "log_tail": api.log_path.read_text(errors="replace")[-2000:],
    }
    write_json(out, "result.json", data)
    return data


def scenario_g() -> dict[str, object]:
    db, out = prepare("G_development_compat")
    # 造一个"老库"：用 alembic 之前的 schema（只有 agents 表且缺补列）验证补列逻辑仍在
    con = sqlite3.connect(db)
    con.execute("create table agents (id VARCHAR(64) primary key, name VARCHAR(128))")
    con.commit()
    con.close()
    api = Api(db, "development", out)
    res = api.start(wait_seconds=40)
    cols = []
    if db.exists():
        con = sqlite3.connect(db)
        cols = [r[1] for r in con.execute("pragma table_info(agents)").fetchall()]
        con.close()
    api.stop()
    data = {
        "scenario": "G_开发环境兼容",
        "startup": {"started": res.get("started"), "http": res.get("code"), "exit_code": res.get("exit_code")},
        "health_body": res.get("body"),
        "agents_columns_after_start": cols,
        "tables_after": tables(db),
        "log_tail": api.log_path.read_text(errors="replace")[-2000:],
    }
    write_json(out, "result.json", data)
    return data


def scenario_c() -> dict[str, object]:
    db, out = prepare("C_old_revision")
    mig = alembic(db, "upgrade", "head")
    rc, txt = run(["/Users/sunchangpeng/myAgent/.venv/bin/python", "-m", "alembic", "history"], base_env(db, "production"))
    entries = [line for line in txt.splitlines() if "->" in line]
    old_rev = entries[0].split("->")[0].strip() if entries else "eee54ffe0404"
    (out / "alembic_history.log").write_text(txt, encoding="utf-8")
    mutation = set_revision(db, old_rev)
    api = Api(db, "production", out)
    res = api.start(wait_seconds=30)
    api.stop()
    log = api.log_path.read_text(errors="replace")
    data = {
        "scenario": "C_旧revision",
        "alembic_exit": mig.returncode,
        "old_revision_used": old_rev,
        "revision_after_mutation": revision_rows(db),
        "startup": res,
        "tables_after": tables(db),
        "gate_message_present": "生产数据库迁移检查未通过" in log,
        "out_of_date_reported": "status=out_of_date" in log,
        "log_tail": log[-3500:],
    }
    write_json(out, "result.json", data)
    return data


def scenario_d() -> dict[str, object]:
    return _refuse_scenario("D_unknown_revision", lambda db: set_revision(db, "deadbeefdeadbeefdeadbeef"))


def scenario_e() -> dict[str, object]:
    return _refuse_scenario("E_empty_version_table", lambda db: set_revision(db, None))


SCENARIOS = {
    "A": scenario_a,
    "B": scenario_b,
    "C": scenario_c,
    "D": scenario_d,
    "E": scenario_e,
    "F": scenario_f,
    "G": scenario_g,
}

if __name__ == "__main__":
    which = sys.argv[1:] or list(SCENARIOS)
    summary = {}
    for key in which:
        result = SCENARIOS[key]()
        summary[key] = {
            k: result.get(k)
            for k in ("scenario", "startup", "tables_after", "gate_message_present", "out_of_date_reported",
                      "revision_after_mutate", "revision_after_mutation", "health_after_downgrade")
            if k in result
        }
        print(json.dumps(summary[key], ensure_ascii=False)[:1200])
    (ART / "db" / "sqlite_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
