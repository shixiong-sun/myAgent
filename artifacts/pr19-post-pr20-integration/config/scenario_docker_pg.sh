#!/bin/bash
# 场景 2：Docker PostgreSQL 全新首次部署（严格按 PR#20 README）
set -uo pipefail
D=~/val/pg_clean
BASE=~/val/base
CFG="$HOME/val/config"
A="$HOME/val/artifacts/docker_pg"
OVR="$CFG/compose-pg.override.yml"
mkdir -p "$A"
cd "$HOME/val" || exit 2

{
  echo "### 准备干净目录"
  rm -rf "$D"
  cp -a "$BASE" "$D"
  cd "$D" || exit 2
  test ! -e data && echo "data_dir_absent_before=yes"

  echo "### 配置测试 .env（PG，随机测试凭据）"
  cp "$CFG/.env.pg" .env && echo ".env copied"

  echo "### README 步骤：创建并授权 data/"
  mkdir -p data
  sudo chown 10001:10001 data
  sudo chmod 750 data
  echo "stat: $(stat -c 'owner=%u:%g mode=%a' data)"

  DC="sudo docker compose -p pr19-final-postgres -f docker-compose.yml -f $OVR --profile postgres"

  echo "### README 步骤：docker compose --profile postgres up -d db"
  $DC up -d db
  echo "db_up_exit=$?"
  for i in $(seq 1 90); do
    if sudo docker exec pr19-final-postgres-db pg_isready -U xiaoxiao >/dev/null 2>&1; then echo "db_ready_after=${i}s"; break; fi
    sleep 1
  done

  echo "### README 步骤：docker compose build api"
  $DC build api > "$A/build.log" 2>&1
  echo "build_exit=$?"
  tail -2 "$A/build.log"

  echo "### README 步骤：docker compose run --rm --no-deps api alembic upgrade head"
  $DC run --rm --no-deps api alembic upgrade head > "$A/migrate.log" 2>&1
  echo "migrate_exit=$?"
  grep -cE "Running upgrade" "$A/migrate.log" | sed 's/^/migrations_applied=/'
  sudo docker exec pr19-final-postgres-db psql -U xiaoxiao -d xiaoxiao -tAc "select version_num from alembic_version" | sed 's/^/alembic_version=/'

  echo "### README 步骤：docker compose up -d api"
  $DC up -d api
  echo "api_up_exit=$?"
  code=000
  for i in $(seq 1 60); do
    code=$(curl -s -o "$A/health.json" -m 3 -w '%{http_code}' http://127.0.0.1:18886/health || true)
    [ "$code" = "200" ] && { echo "health_200_after=${i}s"; break; }
    sleep 1
  done
  echo "health_http=$code"
  cat "$A/health.json" 2>/dev/null; echo
  sudo docker inspect pr19-final-postgres-api --format 'api Status={{.State.Status}} Running={{.State.Running}} RestartCount={{.RestartCount}} OOM={{.State.OOMKilled}} ExitCode={{.State.ExitCode}}'

  echo "### 容器 UID / /app/data 可写（宿主机 data 目录属主/权限）"
  sudo docker exec pr19-final-postgres-api id
  sudo docker exec pr19-final-postgres-api sh -c 'ls -ld /app/data; ls -ln /app/data; touch /app/data/.probe && echo WRITE_OK && rm -f /app/data/.probe'
  ls -ld data; stat -c 'host owner=%u:%g mode=%a' data

  echo "### 真实文件型组件：executor IdempotencyStore 创建/写入/重开读取（容器内 uid 10001）"
  sudo docker exec -i pr19-final-postgres-api python - <<'PY'
from agent.config.settings import get_settings
from agent.executor.idempotency import IdempotencyStore
s = get_settings()
p = s.idempotency_db_path
st = IdempotencyStore(p)
st.put("pr19-final-postgres-key", {"ok": True, "value": "hello-file-component"})
print("path:", p, "exists:", p.exists(), "size:", p.stat().st_size)
st2 = IdempotencyStore(p)   # 重新打开，模拟进程重启后再读
print("reopen_get:", st2.get("pr19-final-postgres-key"))
print("count:", st2.count())
PY
  echo "idempotency_exec_exit=$?"

  echo "### 第二个真实文件型组件：容器内直接写/读普通文件（uid 10001）"
  sudo docker exec pr19-final-postgres-api python -c "
from pathlib import Path
p = Path('/app/data/pr19-write-read.txt')
p.write_text('pr19-file-ok')
print('read_back:', p.read_text())
" ; echo "plain_file_exit=$?"

  echo "### 宿主机映射检查（文件属主/权限应为 10001:10001）"
  ls -ln data
  ls -la data

  echo "### PG Checkpointer 证据（日志 + PG 表）"
  $DC logs api 2>&1 | grep -E "checkpointer|Agent 配置播种|数据表已就绪|数据库已连接" | tail -8 | cut -c1-200
  sudo docker exec pr19-final-postgres-db psql -U xiaoxiao -d xiaoxiao -tAc "select string_agg(tablename, ',' order by tablename) from pg_tables where schemaname='public' and tablename like 'checkpoint%'"
  echo "--- agents ---"
  sudo docker exec pr19-final-postgres-db psql -U xiaoxiao -d xiaoxiao -tAF'|' -c "select id,adapter_type,enabled from agents order by id; select count(*) from agents where enabled"
} > "$A/scenario.log" 2>&1
echo "scenario_script_exit=$?" >> "$A/scenario.log"
exit 0
