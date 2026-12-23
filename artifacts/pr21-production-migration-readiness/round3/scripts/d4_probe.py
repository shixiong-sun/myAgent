"""D4：数据库连接串密码泄漏验证（假 PG URL：postgresql+asyncpg://test_user:<REDACTED_FAKE_PASSWORD>@127.0.0.1:5432/test_db）。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path("/Users/sunchangpeng/myAgent-pr21")
SCRATCH = Path("/Users/sunchangpeng/.hermes/cache/scratch/pr21/round3")
ART = REPO / "artifacts/pr21-production-migration-readiness/round3/probes/d4"
PY = str(REPO / ".venv/bin/python")
SECRET = "<REDACTED_FAKE_PASSWORD>"
FAKE_URL = f"postgresql+asyncpg://test_user:{SECRET}@127.0.0.1:5432/test_db"
TOKEN_A = "<TEST_API_TOKEN>"
TOKEN_D = "<TEST_DEVICE_TOKEN>"


def env(**over: str) -> dict[str, str]:
    e = dict(os.environ)
    e.update(
        {
            "PYTHONPATH": str(REPO / "src"),
            "APP_ENV": "production",
            "DATABASE_URL": FAKE_URL,
            "API_TOKEN": TOKEN_A,
            "DEVICE_TOKEN": TOKEN_D,
            "NOTIFY_CHANNEL": "log",
            "HOST": "127.0.0.1",
            "PORT": "18981",
            "CHECKPOINT_DB": str(SCRATCH / "d4" / "checkpoints.db"),
            "EXECUTOR_IDEMPOTENCY_DB": str(SCRATCH / "d4" / "idem.db"),
            "INSTANCE_LOCK_NAME": "pr21-r2-d4",
            "LOG_LEVEL": "INFO",
        }
    )
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        e.pop(k, None)
    e.update(over)
    return e


def run_case(name: str, e: dict[str, str], cwd: Path, args: list[str] | None = None) -> dict[str, object]:
    out = ART / name
    out.mkdir(parents=True, exist_ok=True)
    raw = SCRATCH / "d4" / f"{name}.raw.log"
    raw.parent.mkdir(parents=True, exist_ok=True)
    cmd = args or [PY, "-m", "uvicorn", "agent.api.main:app", "--host", "127.0.0.1", "--port", "18981"]
    try:
        p = subprocess.run(cmd, cwd=cwd, env=e, capture_output=True, text=True, timeout=90)
        code, text = p.returncode, p.stdout + p.stderr
    except subprocess.TimeoutExpired as exc:
        code, text = None, (exc.stdout or "") + (exc.stderr or "")
    raw.write_text(text, encoding="utf-8")
    sanitized = text.replace(SECRET, "<REDACTED_FAKE_PASSWORD>")
    (out / "uvicorn.sanitized.log").write_text(sanitized, encoding="utf-8")
    data = {
        "case": name,
        "exit_code": code,
        "secret_in_log": SECRET in text,
        "raw_url_in_log": FAKE_URL in text,
        "masked_password_marker": "***" in text,
        "driver_info_line": next((l for l in text.splitlines() if "数据库驱动=" in l or "数据库已连接" in l), None),
        "error_line": next((l for l in text.splitlines() if "RuntimeError:" in l or "Traceback" in l or "OperationalError" in l or "InvalidPasswordError" in l), None),
        "log_head": sanitized[:1500],
        "log_tail": sanitized[-1500:],
    }
    (out / "summary.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return data


def main() -> None:
    if (SCRATCH / "d4").exists():
        shutil.rmtree(SCRATCH / "d4")
    results = {}

    # 1) 生产启动 + 不可达假 PG URL（门禁 -> unavailable）
    results["prod_fake_pg_unreachable"] = run_case("prod_fake_pg_unreachable", env(), REPO)

    # 2) 开发环境 + 假 PG URL：engine 初始化成功日志 + 连接失败堆栈
    results["dev_fake_pg_connect_fail"] = run_case(
        "dev_fake_pg_connect_fail", env(APP_ENV="development", INSTANCE_LOCK_NAME="pr21-r2-d4-dev"), REPO
    )

    # 3) Alembic 配置缺失（复制树去掉 alembic.ini）+ 假 PG URL
    dest = SCRATCH / "d4" / "no_ini_tree"
    dest.mkdir(parents=True, exist_ok=True)
    for sub in ("src", "config"):
        shutil.copytree(REPO / sub, dest / sub)
    for f in ("pyproject.toml", "README.md"):
        shutil.copy2(REPO / f, dest / f)
    shutil.copytree(REPO / "migrations", dest / "migrations")
    e = env(PYTHONPATH=str(dest / "src"))
    results["prod_no_alembic_ini"] = run_case("prod_no_alembic_ini", e, dest)

    # 4) Alembic CLI 命令 (upgrade) 面对假 PG URL 的报错
    e_cli = env(APP_ENV="development")
    p = subprocess.run([PY, "-m", "alembic", "upgrade", "head"], cwd=REPO, env=e_cli, capture_output=True, text=True, timeout=90)
    out = ART / "alembic_cli_fake_pg"
    out.mkdir(parents=True, exist_ok=True)
    text = p.stdout + p.stderr
    (out / "alembic.sanitized.log").write_text(text.replace(SECRET, "<REDACTED_FAKE_PASSWORD>"), encoding="utf-8")
    results["alembic_cli_fake_pg"] = {
        "case": "alembic_cli_fake_pg",
        "exit_code": p.returncode,
        "secret_in_log": SECRET in text,
        "raw_url_in_log": FAKE_URL in text,
        "log_tail": text.replace(SECRET, "<REDACTED_FAKE_PASSWORD>")[-1200:],
    }

    (ART.parent / "d4_summary.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    for k, v in results.items():
        print(k, {kk: v.get(kk) for kk in ("exit_code", "secret_in_log", "raw_url_in_log", "masked_password_marker", "driver_info_line")})


if __name__ == "__main__":
    main()
