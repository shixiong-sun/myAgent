#!/bin/bash
# 场景 1：Docker SQLite 全新首次部署（严格按 PR#20 README）
set -uo pipefail
D=~/val/sq_clean
BASE=~/val/base
CFG="$HOME/val/config"
A="$HOME/val/artifacts/docker_sqlite"
OVR="$CFG/compose-sq.override.yml"
mkdir -p "$A"
cd "$HOME/val" || exit 2

{
  echo "### 准备干净目录（无 data/、无 .env、无镜像残留）"
  rm -rf "$D"
  cp -a "$BASE" "$D"
  cd "$D" || exit 2
  ls -a | tr '\n' ' '; echo
  test ! -e data && echo "data_dir_absent_before=yes"

  echo "### 配置测试 .env（随机测试令牌，无生产凭据）"
  cp "$CFG/.env.sqlite" .env && echo ".env copied"

  echo "### README 步骤：创建并授权 data/"
  mkdir -p data
  sudo chown 10001:10001 data
  sudo chmod 750 data
  echo "stat: $(stat -c 'owner=%u:%g mode=%a' data)"
  ls -ld data

  echo "### README 步骤：docker compose build api"
  sudo docker compose -p pr19-final-sqlite -f docker-compose.yml -f "$OVR" build api > "$A/build.log" 2>&1
  echo "build_exit=$?"
  tail -2 "$A/build.log"

  echo "### README 步骤：docker compose run --rm --no-deps api alembic upgrade head"
  sudo docker compose -p pr19-final-sqlite -f docker-compose.yml -f "$OVR" run --rm --no-deps api alembic upgrade head > "$A/migrate.log" 2>&1
  echo "migrate_exit=$?"
  grep -cE "Running upgrade" "$A/migrate.log" | sed 's/^/migrations_applied=/'
  tail -2 "$A/migrate.log"

  echo "### README 步骤：docker compose up -d api"
  sudo docker compose -p pr19-final-sqlite -f docker-compose.yml -f "$OVR" up -d api
  echo "api_up_exit=$?"
  code=000
  for i in $(seq 1 60); do
    code=$(curl -s -o "$A/health.json" -m 3 -w '%{http_code}' http://127.0.0.1:18885/health || true)
    [ "$code" = "200" ] && { echo "health_200_after=${i}s"; break; }
    sleep 1
  done
  echo "health_http=$code"
  cat "$A/health.json" 2>/dev/null; echo
  sudo docker inspect pr19-final-sqlite-api --format 'Status={{.State.Status}} Running={{.State.Running}} RestartCount={{.RestartCount}} OOM={{.State.OOMKilled}} ExitCode={{.State.ExitCode}}'

  echo "### 容器 UID / /app/data 可写"
  sudo docker exec pr19-final-sqlite-api id
  sudo docker exec pr19-final-sqlite-api sh -c 'ls -ld /app/data; touch /app/data/.probe && echo WRITE_OK && rm -f /app/data/.probe'
  echo "probe_exit=$?"

  echo "### 宿主机 data/ 目录与文件（属主/权限/映射）"
  ls -ln data

  echo "### 真实文件型组件：SQLite 主库 + LangGraph checkpointer 文件"
  sudo docker run --rm -v "$D/data:/d:ro" --entrypoint python xiaoxiao-cloud:1.0.0 -c "
import sqlite3
c=sqlite3.connect('/d/jarvis.db')
print('alembic_version:', c.execute('select version_num from alembic_version').fetchone())
print('tables:', c.execute(\"select count(*) from sqlite_master where type='table' and name not like 'sqlite_%'\").fetchone()[0])
print('has_receipts:', bool(c.execute(\"select 1 from sqlite_master where type='table' and name='agent_result_receipts'\").fetchone()))
" 2>&1 || true

  echo "### 真实文件型组件：executor IdempotencyStore 实际创建/写入/读取（容器内 uid 10001）"
  sudo docker exec pr19-final-sqlite-api python - <<'PY'
import json, os
from pathlib import Path
from agent.config.settings import get_settings
from agent.executor.idempotency import IdempotencyStore
s = get_settings()
p = s.idempotency_db_path
st = IdempotencyStore(p)
st.put("pr19-probe-key", {"ok": True, "n": 42})
back = st.get("pr19-probe-key")
print("path:", p)
print("exists:", p.exists(), "size:", p.stat().st_size)
print("roundtrip:", back)
print("count:", st.count())
PY
  echo "idempotency_exit=$?"
  echo "--- 宿主机 data/ 文件清单 ---"
  ls -ln data

  echo "### API 日志（尾 40 行）"
  sudo docker compose -p pr19-final-sqlite -f docker-compose.yml -f "$OVR" logs api --tail=40 2>&1 | cut -c1-220

  echo "### Runner 进程用户（容器 vs 宿主映射）"
  sudo docker inspect pr19-final-sqlite-api --format 'ConfigUser={{.Config.User}}'
  echo "host_uid_10001=$(getent passwd 10001 || echo 'no host user for 10001')"
} > "$A/scenario.log" 2>&1
echo "scenario_script_exit=$?" >> "$A/scenario.log"
exit 0
