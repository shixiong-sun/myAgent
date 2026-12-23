"""D6：Alembic 脚本元数据缓存行为验证。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
import tempfile
from pathlib import Path

REPO = Path("/Users/sunchangpeng/myAgent-pr21")
ART = REPO / "artifacts/pr21-production-migration-readiness/round3/probes/d6"
import sys  # noqa: E402

sys.path.insert(0, str(REPO / "src"))

tmp = Path(tempfile.mkdtemp(prefix="pr21-d6-"))
db = tmp / "probe.db"
os.environ.update(
    {
        "APP_ENV": "production",
        "API_TOKEN": "a" * 32,
        "DEVICE_TOKEN": "b" * 32,
        "NOTIFY_CHANNEL": "log",
        "DATABASE_URL": f"sqlite+aiosqlite:////{db}",
    }
)

from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402
from alembic.script import ScriptDirectory  # noqa: E402
from alembic.script import base as script_base  # noqa: E402

from agent.config.settings import get_settings, PROJECT_ROOT  # noqa: E402

get_settings.cache_clear()
from agent.db import migration_readiness as mr  # noqa: E402
from agent.db import session as db_session  # noqa: E402

# 用真实 alembic CLI 逻辑迁移一个新库（此处直接 command.upgrade 会污染日志，改子进程更干净）
import subprocess  # noqa: E402

env = dict(os.environ, PYTHONPATH=str(REPO / "src"))
subprocess.run(
    [str(REPO / ".venv/bin/python"), "-m", "alembic", "upgrade", "head"],
    cwd=REPO, env=env, capture_output=True, text=True, timeout=120, check=True,
)

counts = {"from_config": 0, "script_from_path": 0}
orig_from_config = ScriptDirectory.from_config.__func__
orig_from_path = script_base.Script._from_path


def counting_from_config(cls, cfg):  # type: ignore[no-untyped-def]
    counts["from_config"] += 1
    return orig_from_config(cls, cfg)


def counting_from_path(cls, path):  # type: ignore[no-untyped-def]
    counts["script_from_path"] += 1
    return orig_from_path(cls, path)


mr._load_script_directory.cache_clear()
ScriptDirectory.from_config = classmethod(counting_from_config)

async def main() -> dict[str, object]:
    out: dict[str, object] = {}
    first = await mr.get_migration_status()
    out["first_call"] = {"status": first["status"], "counts": dict(counts)}
    for _ in range(40):
        st = await mr.get_migration_status()
    out["after_40_calls"] = {"status": st["status"], "counts": dict(counts)}
    out["cache_info"] = {
        "hits": mr._load_script_directory.cache_info().hits,
        "misses": mr._load_script_directory.cache_info().misses,
        "maxsize": mr._load_script_directory.cache_info().maxsize,
    }

    # revision 变化实时可见（不被缓存）
    con = sqlite3.connect(db)
    con.execute("UPDATE alembic_version SET version_num='c9d0e1f2a3b4'")
    con.commit()
    con.close()
    changed = await mr.get_migration_status()
    out["after_revision_change"] = {"status": changed["status"], "current": changed["current"], "counts": dict(counts)}

    con = sqlite3.connect(db)
    con.execute("UPDATE alembic_version SET version_num='d0e1f2a3b4c5'")
    con.commit()
    con.close()
    restored = await mr.get_migration_status()
    out["after_revision_restore"] = {"status": restored["status"], "counts": dict(counts)}

    # 缓存对象是否就是同一个 ScriptDirectory
    s1 = mr._load_script_directory()
    s2 = mr._load_script_directory()
    out["same_instance"] = s1 is s2

    # 连接释放：40 次后并不留下连接（SQLite 文件句柄由引擎池管理，检查池状态）
    out["engine_pool_status"] = db_session.get_engine().pool.status()
    return out


try:
    result = asyncio.run(main())
finally:
    ScriptDirectory.from_config = classmethod(orig_from_config)
    script_base.Script._from_path = orig_from_path
ART.mkdir(parents=True, exist_ok=True)
(ART / "cache_probe.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
print(json.dumps(result, ensure_ascii=False, indent=2))
