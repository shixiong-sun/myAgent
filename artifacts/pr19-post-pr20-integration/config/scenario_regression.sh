#!/bin/bash
# 场景 4：PR#19 回归复查（镜像内容、alembic 链、回滚文档）+ F-2 风险复测
set -uo pipefail
BASE=~/val/base
CFG="$HOME/val/config"
A="$HOME/val/artifacts/regression"
IMG=xiaoxiao-cloud:1.0.0
mkdir -p "$A"
PGPW=$(grep '^POSTGRES_PASSWORD=' "$CFG/.env.pg" | cut -d= -f2)
API=$(grep '^API_TOKEN=' "$CFG/.env.pg" | cut -d= -f2)
DEV=$(grep '^DEVICE_TOKEN=' "$CFG/.env.pg" | cut -d= -f2)

{
  echo "### 镜像检查（场景 1/2 构建的 xiaoxiao-cloud:1.0.0，即 PR#20 HEAD 内容）"
  sudo docker image inspect "$IMG" --format 'Id={{.Id}} Tags={{.RepoTags}} Size={{.Size}} Arch={{.Architecture}}'
  sudo docker run --rm --entrypoint python "$IMG" --version
  for f in /app/alembic.ini /app/migrations/env.py /app/migrations/versions /app/config/agents.yaml /app/migrations/versions/d0e1f2a3b4c5_agent_retry_intents.py; do
    if sudo docker run --rm --entrypoint sh "$IMG" -c "test -e '$f'"; then echo "PRESENT $f"; else echo "MISSING $f"; fi
  done
  echo "versions_count=$(sudo docker run --rm --entrypoint sh "$IMG" -c 'ls /app/migrations/versions/*.py | wc -l')"
  sudo docker run --rm --entrypoint alembic "$IMG" heads
  sudo docker run --rm --entrypoint python "$IMG" -c "
import importlib.metadata as m
import psycopg, asyncpg
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
print('psycopg', m.version('psycopg'), '| asyncpg', m.version('asyncpg'), '| AsyncPostgresSaver', AsyncPostgresSaver.__name__)
"
  echo "image_checks_exit=$?"

  echo "### 回滚文档检查（相对 PR#19 ddd631b 未被破坏）"
  cd "$BASE" 2>/dev/null || true
  grep -n "不要把 \`alembic downgrade -1\` 当成通用回滚按钮\|只回滚应用镜像\|恢复迁移前数据库备份" deploy/README.md | cut -c1-160
  echo "rollback_doc_grep_exit=$?"

  echo "### F-2 复测：全新 PG 库不跑 Alembic 直接启动 API（仅记录，不改代码）"
  sudo docker exec pr19-final-postgres-db psql -U xiaoxiao -d postgres -c "DROP DATABASE IF EXISTS xiaoxiao_f2_final" >/dev/null 2>&1
  sudo docker exec pr19-final-postgres-db psql -U xiaoxiao -d postgres -c "CREATE DATABASE xiaoxiao_f2_final OWNER xiaoxiao" >/dev/null 2>&1
  NET=$(sudo docker inspect -f '{{range $k,$v := .NetworkSettings.Networks}}{{$k}}{{end}}' pr19-final-postgres-db)
  echo "network=$NET"
  sudo docker rm -f pr19-f2-api >/dev/null 2>&1
  sudo docker run -d --name pr19-f2-api --network "$NET" -p 127.0.0.1:18887:8765 \
    -e APP_ENV=production -e HOST=0.0.0.0 -e PORT=8765 \
    -e API_TOKEN="$API" -e DEVICE_TOKEN="$DEV" \
    -e DATABASE_URL="postgresql+asyncpg://xiaoxiao:$PGPW@db:5432/xiaoxiao_f2_final" \
    -e DEEPSEEK_API_KEY=sk-test-placeholder-not-real -e NOTIFY_CHANNEL=log -e ALLOWED_ROOTS=/app/data \
    "$IMG" >/dev/null
  echo "f2_run_exit=$?"
  code=000
  for i in $(seq 1 45); do
    code=$(curl -s -o "$A/f2_health.json" -m 3 -w '%{http_code}' http://127.0.0.1:18887/health || true)
    [ "$code" = "200" ] && { echo "f2_health_200_after=${i}s"; break; }
    sleep 1
  done
  echo "f2_health_http=$code"
  cat "$A/f2_health.json" 2>/dev/null | cut -c1-220; echo
  echo "f2_tables=$(sudo docker exec pr19-final-postgres-db psql -U xiaoxiao -d xiaoxiao_f2_final -tAc "select count(*) from information_schema.tables where table_schema='public'")"
  echo "f2_alembic_version_exists=$(sudo docker exec pr19-final-postgres-db psql -U xiaoxiao -d xiaoxiao_f2_final -tAc "select to_regclass('public.alembic_version') is not null")"
  echo "f2_agents=$(sudo docker exec pr19-final-postgres-db psql -U xiaoxiao -d xiaoxiao_f2_final -tAc "select count(*) from agents")"
  sudo docker logs pr19-f2-api 2>&1 | grep -cE "ERROR|Traceback" | sed 's/^/f2_error_log_lines=/'
  sudo docker rm -f pr19-f2-api >/dev/null 2>&1 && echo "f2_container_removed"
} > "$A/scenario.log" 2>&1
echo "scenario_script_exit=$?" >> "$A/scenario.log"
exit 0
