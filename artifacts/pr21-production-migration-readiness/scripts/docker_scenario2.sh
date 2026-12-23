#!/usr/bin/env bash
# PR21 Docker 验证第 2 部分（镜像已构建；从 SQLite 门禁重跑，所有交互命令 stdin=/dev/null）
set -u
LOG=/tmp/pr21_docker_run2.log
exec > >(tee "$LOG") 2>&1

bashc() {
  local name="$1"; local cwd="$2"; local cmd="$3"
  echo "### STEP ${name} cwd=${cwd} :: ${cmd}"
  sudo bash -c "cd '${cwd}' && ${cmd}" </dev/null
  echo "### EXIT ${name} $?"
}

ARCHIVE=/Users/sunchangpeng/.hermes/cache/scratch/pr21/pr21-src.tgz
BASE=/tmp/pr21_docker
API_TOKEN=<TEST_API_TOKEN>
PGPASS=<TEST_PG_PASSWORD>

echo "=== ENV ==="; date -Is
sudo docker version --format 'docker server={{.Server.Version}}' 2>&1
sudo docker compose version 2>&1
sudo docker images --format '{{.Repository}}:{{.Tag}} {{.ID}} {{.Size}}' | grep xiaoxiao-cloud

echo "=== 清理上一轮残留，重建两份干净副本（保留镜像） ==="
rm -rf "$BASE"
for name in sqlite pg; do
  mkdir -p "$BASE/$name"
  tar -xzf "$ARCHIVE" -C "$BASE/$name"
done
cat > "$BASE/sqlite/.env" <<EOF
APP_ENV=production
HOST=127.0.0.1
PORT=8765
API_TOKEN=$API_TOKEN
DEVICE_TOKEN=<TEST_DEVICE_TOKEN>
NOTIFY_CHANNEL=log
DEEPSEEK_API_KEY=sk-pr21-placeholder
DATABASE_URL=
EOF
cat > "$BASE/pg/.env" <<EOF
APP_ENV=production
HOST=127.0.0.1
PORT=8765
API_TOKEN=$API_TOKEN
DEVICE_TOKEN=<TEST_DEVICE_TOKEN>
NOTIFY_CHANNEL=log
DEEPSEEK_API_KEY=sk-pr21-placeholder
POSTGRES_PASSWORD=$PGPASS
DATABASE_URL=postgresql+asyncpg://xiaoxiao:$PGPASS@db:5432/xiaoxiao
EOF

echo "================ DOCKER SQLITE ================"
ls -la "$BASE/sqlite/data" 2>&1 || true
bashc DS2_mkdir_chown "$BASE/sqlite" "mkdir -p data && sudo chown 10001:10001 data && sudo chmod 750 data && sudo stat -c 'data owner=%u:%g mode=%a' data"

echo "--- 迁移前直接启动生产 API（应被门禁拒绝） ---"
bashc DS3_up_without_migrate "$BASE/sqlite" "sudo docker compose up -d api"
sleep 10
sudo docker inspect xiaoxiao-api --format 'State={{.State.Status}} ExitCode={{.State.ExitCode}} RestartCount={{.RestartCount}} User={{.Config.User}}'
echo "GATE_MESSAGE_IN_DOCKER_LOG: $(sudo docker logs xiaoxiao-api 2>&1 | grep -c '生产数据库迁移检查未通过' || true)"
sudo docker logs xiaoxiao-api 2>&1 | grep -m1 'RuntimeError: 生产数据库迁移检查未通过' || true
sudo ls -lan "$BASE/sqlite/data"
echo "TABLES_BEFORE_MIGRATE: $(bashc DS3_check_tables "$BASE/sqlite" "sudo docker compose run --rm --no-deps --entrypoint python api -c \"import sqlite3;c=sqlite3.connect('/app/data/jarvis.db');print([r[0] for r in c.execute(\\\"select name from sqlite_master where type='table'\\\").fetchall()])\"")"
bashc DS3b_stop "$BASE/sqlite" "sudo docker compose stop api && sudo docker compose rm -f api"

echo "--- 迁移 ---"
bashc DS4_migrate "$BASE/sqlite" "sudo docker compose run --rm --no-deps api alembic upgrade head"
echo "--- 启动 ---"
bashc DS5_up "$BASE/sqlite" "sudo docker compose up -d api"
code=000
for i in $(seq 1 30); do
  code=$(curl -s -o /tmp/pr21_docker_health.json -w '%{http_code}' -H "X-API-Token: $API_TOKEN" http://127.0.0.1:8765/health || true)
  echo "poll $i code=$code"
  [ "$code" = "200" ] && break
  sleep 2
done
echo "DOCKER_SQLITE_HEALTH_CODE=$code"
echo "HEALTH_BODY: $(cat /tmp/pr21_docker_health.json)"
sudo docker exec xiaoxiao-api id
sudo docker exec xiaoxiao-api sh -c 'touch /app/data/.probe && echo WRITE_OK && rm /app/data/.probe'
sudo docker exec xiaoxiao-api python -c "import sqlite3;c=sqlite3.connect('/app/data/jarvis.db');print('tables',len(c.execute(\"select name from sqlite_master where type='table'\").fetchall()));print('rev',c.execute('select version_num from alembic_version').fetchall())"
sudo ls -lan "$BASE/sqlite/data"
sudo docker inspect xiaoxiao-api --format 'RestartCount={{.RestartCount}} User={{.Config.User}}'
bashc DS6_down "$BASE/sqlite" "sudo docker compose down"

echo "================ DOCKER POSTGRES ================"
bashc DP0_data "$BASE/pg" "mkdir -p data && sudo chown 10001:10001 data && sudo chmod 750 data && sudo stat -c 'data owner=%u:%g mode=%a' data"
bashc DP1_db "$BASE/pg" "sudo docker compose --profile postgres up -d db"
for i in $(seq 1 30); do
  if sudo docker exec xiaoxiao-db pg_isready -U xiaoxiao >/dev/null 2>&1; then echo "pg ready at poll $i"; break; fi
  sleep 2
done
echo "--- PG 迁移前启动 API（应被门禁拒绝） ---"
bashc DP2_up_without_migrate "$BASE/pg" "sudo docker compose --profile postgres up -d api"
sleep 10
echo "GATE_MESSAGE_IN_DOCKER_LOG: $(sudo docker logs xiaoxiao-api 2>&1 | grep -c '生产数据库迁移检查未通过' || true)"
sudo docker logs xiaoxiao-api 2>&1 | grep -m1 'RuntimeError: 生产数据库迁移检查未通过' || true
echo "PG_TABLES_BEFORE_MIGRATE: $(sudo docker exec xiaoxiao-db psql -U xiaoxiao -d xiaoxiao -tAc \"select count(*) from pg_tables where schemaname='public'\" 2>&1)"
bashc DP2b_stop "$BASE/pg" "sudo docker compose --profile postgres stop api && sudo docker compose --profile postgres rm -f api"

bashc DP3_migrate "$BASE/pg" "sudo docker compose --profile postgres run --rm --no-deps api alembic upgrade head"
echo "REV_AFTER_MIGRATE: $(sudo docker exec xiaoxiao-db psql -U xiaoxiao -d xiaoxiao -tAc 'select version_num from alembic_version' 2>&1)"
bashc DP4_up "$BASE/pg" "sudo docker compose --profile postgres up -d api"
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
echo "CHECKPOINT_TABLES: $(sudo docker exec xiaoxiao-db psql -U xiaoxiao -d xiaoxiao -tAc \"select string_agg(tablename,',' order by tablename) from pg_tables where schemaname='public' and tablename like 'checkpoint%'\" 2>&1)"
echo "AGENTS_ROWS: $(sudo docker exec xiaoxiao-db psql -U xiaoxiao -d xiaoxiao -tAc 'select count(*) from agents' 2>&1)"
sudo docker inspect xiaoxiao-api --format 'RestartCount={{.RestartCount}} User={{.Config.User}}'
bashc DP5_down "$BASE/pg" "sudo docker compose --profile postgres down -v"
echo "=== DONE $(date -Is) ==="
