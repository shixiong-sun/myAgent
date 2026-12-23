#!/bin/bash
# 场景 3：全新 Ubuntu 24.04 上按 PR#20 README 的 systemd 路径从零部署
set -uo pipefail
BASE=~/val/base
CFG="$HOME/val/config"
A="$HOME/val/artifacts/systemd"
PGPW=$(grep '^POSTGRES_PASSWORD=' "$CFG/.env.pg" | cut -d= -f2)
API=$(grep '^API_TOKEN=' "$CFG/.env.pg" | cut -d= -f2)
DEV=$(grep '^DEVICE_TOKEN=' "$CFG/.env.pg" | cut -d= -f2)
mkdir -p "$A"

{
  echo "### 前置：确认是干净 Ubuntu（无 xiaoxiao 用户、无 uv）"
  head -2 /etc/os-release; uname -r
  (id xiaoxiao 2>&1 || true); (ls /home/xiaoxiao/.local/bin/uv 2>&1 || true)

  echo "### README 步骤 1：建用户、代码目录与可写数据目录"
  sudo useradd --system --create-home --shell /usr/sbin/nologin xiaoxiao
  echo "useradd_exit=$?"
  # 说明：README 用 git clone（SSH 私有仓库，VM 无部署密钥）；本次用同一 commit 的 git archive 落盘，
  #      内容与被测 HEAD 8dd1526 一致（不干净处已在报告说明）。
  sudo cp -a "$BASE" /home/xiaoxiao/myAgent
  sudo chown -R xiaoxiao:xiaoxiao /home/xiaoxiao/myAgent
  echo "copy_repo_exit=$?"
  echo "(说明：README 为 sudo -u xiaoxiao git clone；VM 无部署密钥，改为同 commit 的归档落盘 + chown，内容一致)"
  sudo install -d -o xiaoxiao -g xiaoxiao -m 750 /home/xiaoxiao/myAgent/data
  echo "install_data_exit=$?"
  sudo ls -ld /home/xiaoxiao/myAgent /home/xiaoxiao/myAgent/data
  sudo -u xiaoxiao ls /home/xiaoxiao/myAgent | tr '\n' ' '; echo

  echo "### README 步骤 2：安装 uv 与依赖"
  curl -LsSf https://astral.sh/uv/install.sh | sudo -u xiaoxiao sh > "$A/uv_install.log" 2>&1
  echo "uv_install_exit=$?"
  sudo -u xiaoxiao /home/xiaoxiao/.local/bin/uv --version
  sudo -u xiaoxiao bash -lc 'cd /home/xiaoxiao/myAgent && /home/xiaoxiao/.local/bin/uv sync --frozen --no-dev --extra postgres' > "$A/uv_sync.log" 2>&1
  echo "uv_sync_exit=$?"
  tail -2 "$A/uv_sync.log"

  echo "### README 步骤 3：配置 .env（cp .env.example .env 后填入测试值；不调用真实模型）"
  sudo -u xiaoxiao cp /home/xiaoxiao/myAgent/.env.example /home/xiaoxiao/myAgent/.env
  DBIP=$(sudo docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' pr19-final-postgres-db)
  echo "pg_db_ip=$DBIP"
  sudo docker exec pr19-final-postgres-db psql -U xiaoxiao -d postgres -c "DROP DATABASE IF EXISTS xiaoxiao_final" >/dev/null 2>&1
  sudo docker exec pr19-final-postgres-db psql -U xiaoxiao -d postgres -c "CREATE DATABASE xiaoxiao_final OWNER xiaoxiao" >/dev/null 2>&1
  sudo tee /home/xiaoxiao/myAgent/.env >/dev/null <<EOF
APP_ENV=production
HOST=127.0.0.1
PORT=8765
API_TOKEN=$API
DEVICE_TOKEN=$DEV
DATABASE_URL=postgresql+asyncpg://xiaoxiao:$PGPW@$DBIP:5432/xiaoxiao_final
DEEPSEEK_API_KEY=sk-test-placeholder-not-real
NOTIFY_CHANNEL=log
ALLOWED_ROOTS=/home/xiaoxiao/myAgent/data
EOF
  sudo chown xiaoxiao:xiaoxiao /home/xiaoxiao/myAgent/.env
  sudo chmod 600 /home/xiaoxiao/myAgent/.env

  echo "### README 步骤 4：建表（uv run alembic upgrade head，以 xiaoxiao 身份）"
  sudo -u xiaoxiao bash -lc 'cd /home/xiaoxiao/myAgent && /home/xiaoxiao/.local/bin/uv run alembic upgrade head' > "$A/alembic.log" 2>&1
  echo "alembic_exit=$?"
  grep -cE "Running upgrade" "$A/alembic.log" | sed 's/^/migrations_applied=/'
  tail -2 "$A/alembic.log"
  sudo docker exec pr19-final-postgres-db psql -U xiaoxiao -d xiaoxiao_final -tAc "select version_num from alembic_version" | sed 's/^/alembic_version=/'

  echo "### README 步骤 5：安装 systemd unit 并启动"
  sudo cp /home/xiaoxiao/myAgent/deploy/xiaoxiao.service /etc/systemd/system/
  sudo systemctl daemon-reload
  sudo systemctl enable --now xiaoxiao 2>&1 | tail -2
  sleep 6
  echo "is_active=$(systemctl is-active xiaoxiao)"
  systemctl status xiaoxiao --no-pager 2>&1 | head -14
  echo "--- journalctl -u xiaoxiao (tail 30) ---"
  sudo journalctl -u xiaoxiao -n 30 --no-pager 2>&1 | cut -c1-220
  echo "--- 检查 226/NAMESPACE / Permission denied ---"
  sudo journalctl -u xiaoxiao --no-pager 2>&1 | grep -cE "226/NAMESPACE|Permission denied" | sed 's/^/bad_events=/'

  echo "### systemd-analyze verify"
  sudo systemd-analyze verify /etc/systemd/system/xiaoxiao.service; echo "verify_exit=$?"

  echo "### /health（127.0.0.1:8765）"
  code=000
  for i in $(seq 1 40); do
    code=$(curl -s -o "$A/health.json" -m 3 -w '%{http_code}' http://127.0.0.1:8765/health || true)
    [ "$code" = "200" ] && { echo "health_200_after=${i}s"; break; }
    sleep 1
  done
  echo "health_http=$code"; cat "$A/health.json" 2>/dev/null; echo

  echo "### 进程用户 / 数据目录与真实文件型组件（以 xiaoxiao 身份）"
  MAINPID=$(systemctl show xiaoxiao -p MainPID --value); ps -o pid,user,cmd -p "$MAINPID" | tail -2
  cat > /tmp/pr19_probe.py <<'PYEOF'
from agent.config.settings import get_settings
from agent.executor.idempotency import IdempotencyStore
s = get_settings()
p = s.idempotency_db_path
st = IdempotencyStore(p)
st.put("pr19-systemd-key", {"ok": True})
print("path:", p, "exists:", p.exists(), "size:", p.stat().st_size)
print("reopen_get:", IdempotencyStore(p).get("pr19-systemd-key"))
probe = p.parent / "pr19-plain.txt"
probe.write_text("systemd-ok")
print("plain_read:", probe.read_text())
PYEOF
  sudo cp /tmp/pr19_probe.py /home/xiaoxiao/myAgent/pr19_probe.py
  sudo chown xiaoxiao:xiaoxiao /home/xiaoxiao/myAgent/pr19_probe.py
  sudo -u xiaoxiao bash -lc 'cd /home/xiaoxiao/myAgent && /home/xiaoxiao/.local/bin/uv run python pr19_probe.py'
  echo "file_component_exit=$?"
  sudo ls -lan /home/xiaoxiao/myAgent/data

  echo "### PG Checkpointer / Agent 注册表证据"
  sudo journalctl -u xiaoxiao --no-pager 2>&1 | grep -E "checkpointer|Agent 配置播种|数据表已就绪" | tail -5 | cut -c1-200
  sudo docker exec pr19-final-postgres-db psql -U xiaoxiao -d xiaoxiao_final -tAc "select string_agg(tablename, ',' order by tablename) from pg_tables where schemaname='public' and tablename like 'checkpoint%'"
  sudo docker exec pr19-final-postgres-db psql -U xiaoxiao -d xiaoxiao_final -tAF'|' -c "select id,adapter_type,enabled from agents order by id; select count(*) from agents where enabled"

  echo "### O-3：README systemd 小节在新 shell 下单独执行第 3/4 步（当前目录=/home/xiaoxiao，未 cd）"
  ENVSHA_BEFORE=$(sudo sha256sum /home/xiaoxiao/myAgent/.env | cut -d' ' -f1)
  echo "env_sha_before=$ENVSHA_BEFORE"
  sudo -u xiaoxiao bash -lc 'cd $HOME && echo cwd=$PWD && cp .env.example .env' 2>&1
  echo "o3_new_shell_cp_exit=$?"
  sudo -u xiaoxiao bash -lc 'cd $HOME && echo cwd=$PWD && /home/xiaoxiao/.local/bin/uv run alembic upgrade head' 2>&1 | tail -6
  echo "o3_new_shell_alembic_exit=${PIPESTATUS[0]}"
  ENVSHA_AFTER=$(sudo sha256sum /home/xiaoxiao/myAgent/.env | cut -d' ' -f1)
  echo "env_sha_after=$ENVSHA_AFTER"
  echo "### O-3 对照：同一 shell 先 cd 再执行 steps 3/4（README 连续执行语义）"
  sudo -u xiaoxiao bash -lc 'cd /home/xiaoxiao/myAgent && cp .env.example /tmp/o3-env-copy && ls -l /tmp/o3-env-copy && /home/xiaoxiao/.local/bin/uv run alembic current' 2>&1 | tail -4
  echo "o3_same_shell_exit=${PIPESTATUS[0]}"

  echo "### 服务保持运行（供复查），记录 RestartCount"
  systemctl show xiaoxiao -p MainPID,ExecMainStatus,NRestarts --value
  sudo journalctl -u xiaoxiao --no-pager 2>&1 | grep -c "Scheduled restart job" | sed 's/^/scheduled_restarts=/'
} > "$A/scenario.log" 2>&1
echo "scenario_script_exit=$?" >> "$A/scenario.log"
exit 0
