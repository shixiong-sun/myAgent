#!/usr/bin/env bash
# PR21 Docker PostgreSQL 部分（接续第 2 部分：门禁已拒绝，接下来查表数→迁移→启动→验证）
set -u
LOG=/tmp/pr21_docker_run3.log
exec > >(tee "$LOG") 2>&1
BASE=/tmp/pr21_docker/pg
API_TOKEN=<TEST_API_TOKEN>

bashc() {
  local name="$1"; local cwd="$2"; local cmd="$3"
  echo "### STEP ${name} cwd=${cwd} :: ${cmd}"
  sudo bash -c "cd '${cwd}' && ${cmd}" </dev/null
  echo "### EXIT ${name} $?"
}

PGT=$(sudo docker exec xiaoxiao-db psql -U xiaoxiao -d xiaoxiao -tAc "select count(*) from pg_tables where schemaname='public'" 2>&1)
echo "PG_TABLES_BEFORE_MIGRATE: $PGT"
sudo docker inspect xiaoxiao-api --format 'State={{.State.Status}} ExitCode={{.State.ExitCode}} RestartCount={{.RestartCount}} User={{.Config.User}}'
bashc DP2b_stop "$BASE" "sudo docker compose --profile postgres stop api && sudo docker compose --profile postgres rm -f api"
bashc DP3_migrate "$BASE" "sudo docker compose --profile postgres run --rm --no-deps api alembic upgrade head"
REV=$(sudo docker exec xiaoxiao-db psql -U xiaoxiao -d xiaoxiao -tAc "select version_num from alembic_version" 2>&1)
echo "REV_AFTER_MIGRATE: $REV"
bashc DP4_up "$BASE" "sudo docker compose --profile postgres up -d api"
code=000
for i in $(seq 1 30); do
  code=$(curl -s -o /tmp/pr21_docker_health_pg.json -w '%{http_code}' -H "X-API-Token: $API_TOKEN" http://127.0.0.1:8765/health || true)
  echo "poll $i code=$code"
  [ "$code" = "200" ] && break
  sleep 2
done
echo "DOCKER_PG_HEALTH_CODE=$code"
echo "HEALTH_BODY: $(cat /tmp/pr21_docker_health_pg.json)"
sudo docker exec xiaoxiao-api id
sudo docker exec xiaoxiao-api sh -c 'touch /app/data/.probe && echo WRITE_OK && rm /app/data/.probe'
CP=$(sudo docker exec xiaoxiao-db psql -U xiaoxiao -d xiaoxiao -tAc "select string_agg(tablename,',' order by tablename) from pg_tables where schemaname='public' and tablename like 'checkpoint%'" 2>&1)
echo "CHECKPOINT_TABLES: $CP"
AG=$(sudo docker exec xiaoxiao-db psql -U xiaoxiao -d xiaoxiao -tAc "select count(*) from agents" 2>&1)
echo "AGENTS_ROWS: $AG"
TBL=$(sudo docker exec xiaoxiao-db psql -U xiaoxiao -d xiaoxiao -tAc "select count(*) from pg_tables where schemaname='public'" 2>&1)
echo "PG_TABLE_COUNT_AFTER: $TBL"
sudo ls -lan "$BASE/data"
sudo docker inspect xiaoxiao-api --format 'RestartCount={{.RestartCount}} User={{.Config.User}}'
bashc DP5_down "$BASE" "sudo docker compose --profile postgres down -v"
echo "=== DONE $(date -Is) ==="
