#!/usr/bin/env bash
# PR21 部署文档 systemd 路径真实验证（在 Lima VM myagent-p20 内，作为 sunchangpeng 运行，sudo 可用）
set -u
LOG=/tmp/pr21_systemd_run.log
exec > >(tee "$LOG") 2>&1

step() {
  local name="$1"; local cwd="$2"; shift 2
  local cmd="$*"
  echo "### STEP ${name} cwd=${cwd} :: ${cmd}"
  ( cd "$cwd" && bash -c "$cmd" )
  echo "### EXIT ${name} $?"
}

echo "=== ENV ==="
date -Is; hostname; uname -sr; python3 -V; cat /etc/os-release | grep PRETTY_NAME

echo "=== PRECHECK (fresh state) ==="
id xiaoxiao 2>&1 || true
ls /home/xiaoxiao 2>&1 || true
systemctl is-active xiaoxiao 2>&1 || true

echo "=== README step1: user + repo + data dir ==="
step S1a /tmp "sudo useradd --system --create-home --shell /usr/sbin/nologin xiaoxiao"
# 偏差说明：README 用 git clone（private repo，system 用户无 SSH key），改用同 commit 归档落盘
step S1b /tmp "sudo mkdir -p /home/xiaoxiao/myAgent && sudo tar -xzf /Users/sunchangpeng/.hermes/cache/scratch/pr21/pr21-src.tgz -C /home/xiaoxiao/myAgent && sudo chown -R xiaoxiao:xiaoxiao /home/xiaoxiao/myAgent"
step S1c /tmp "sudo install -d -o xiaoxiao -g xiaoxiao -m 750 /home/xiaoxiao/myAgent/data && stat -c 'data owner=%u:%g mode=%a' /home/xiaoxiao/myAgent/data"

echo "=== README step2: uv install + sync（从 /tmp 与 家目录 两个 cwd 各试一次） ==="
step S2a /tmp "curl -LsSf https://astral.sh/uv/install.sh | sudo -u xiaoxiao sh"
step S2b /tmp "sudo -u xiaoxiao sh -c 'cd /home/xiaoxiao/myAgent && /home/xiaoxiao/.local/bin/uv sync --frozen --no-dev --extra postgres'"
step S2c /home/xiaoxiao "sudo -u xiaoxiao bash -lc 'cd ~ && ls /home/xiaoxiao/myAgent/.env.example >/dev/null && /home/xiaoxiao/.local/bin/uv sync --frozen --no-dev --extra postgres'"

echo "=== README step3: .env（从 /tmp 与 项目目录 两个 cwd 各试一次） ==="
step S3a /tmp "sudo -u xiaoxiao cp /home/xiaoxiao/myAgent/.env.example /home/xiaoxiao/myAgent/.env && ls -l /home/xiaoxiao/myAgent/.env"
step S3b /home/xiaoxiao/myAgent "sudo -u xiaoxiao cp /home/xiaoxiao/myAgent/.env.example /home/xiaoxiao/myAgent/.env"
step S3c /tmp "sudo -u xiaoxiao python3 - <<'PY'
from pathlib import Path
p = Path('/home/xiaoxiao/myAgent/.env')
t = p.read_text(encoding='utf-8')
repl = {
  'APP_ENV=development': 'APP_ENV=production',
  'NOTIFY_CHANNEL=macos': 'NOTIFY_CHANNEL=log',
  'API_TOKEN=': 'API_TOKEN=<TEST_API_TOKEN>',
  'DEVICE_TOKEN=': 'DEVICE_TOKEN=<TEST_DEVICE_TOKEN>',
}
for k, v in repl.items():
    lines = []
    for line in t.splitlines():
        if line.startswith(k):
            lines.append(v)
        else:
            lines.append(line)
    t = '\n'.join(lines) + '\n'
p.write_text(t, encoding='utf-8')
print('env patched')
PY"

echo "=== README step4: alembic upgrade head（项目目录 / 家目录 两个 cwd） ==="
step S4a /home/xiaoxiao/myAgent "sudo -u xiaoxiao sh -c 'cd /home/xiaoxiao/myAgent && /home/xiaoxiao/.local/bin/uv run alembic upgrade head'"
step S4b /home/xiaoxiao "sudo -u xiaoxiao bash -lc 'cd ~ && cd /home/xiaoxiao/myAgent && /home/xiaoxiao/.local/bin/uv run alembic current'"

echo "=== README step5: systemd unit（从 /tmp 复制） ==="
step S5a /tmp "sudo cp /home/xiaoxiao/myAgent/deploy/xiaoxiao.service /etc/systemd/system/xiaoxiao.service"
step S5b /home/xiaoxiao "sudo systemctl daemon-reload"
step S5c /home/xiaoxiao "sudo systemctl enable --now xiaoxiao"

echo "=== 等待服务就绪 ==="
for i in $(seq 1 30); do
  code=$(curl -s -o /tmp/pr21_health.json -w '%{http_code}' -H 'X-API-Token: <TEST_API_TOKEN>' http://127.0.0.1:8765/health || true)
  echo "poll $i code=$code"
  [ "$code" = "200" ] && break
  sleep 2
done
echo "HEALTH_BODY: $(cat /tmp/pr21_health.json 2>/dev/null)"

echo "=== 服务状态与日志 ==="
systemctl is-active xiaoxiao; systemctl show xiaoxiao -p NRestarts -p ExecMainStatus -p ActiveState -p SubState
sleep 8
systemctl show xiaoxiao -p NRestarts
journalctl -u xiaoxiao --no-pager -n 40
echo "JOURNAL_ERR_COUNT: $(journalctl -u xiaoxiao --no-pager | grep -cE '226/NAMESPACE|Permission denied|Traceback' || true)"

echo "=== 数据目录权限检查 ==="
stat -c 'data dir: owner=%U(%u) group=%G(%g) mode=%a' /home/xiaoxiao/myAgent/data
sudo ls -lan /home/xiaoxiao/myAgent/data
echo "-- xiaoxiao 能写 --"
sudo -u xiaoxiao bash -c 'echo ok > /home/xiaoxiao/myAgent/data/.pr21_probe && cat /home/xiaoxiao/myAgent/data/.pr21_probe'
echo "xiaoxiao_write_exit=$?"
echo "-- root 能读并备份到独立目录 --"
sudo install -d -m 700 /root/pr21-backup
sudo tar czf /root/pr21-backup/data-backup.tgz -C /home/xiaoxiao/myAgent data && sudo ls -la /root/pr21-backup/data-backup.tgz
echo "root_backup_exit=$?"
echo "-- 无权限的普通用户不能读 --"
id nobody
sudo -u nobody ls /home/xiaoxiao/myAgent/data 2>&1 | head -2
echo "nobody_ls_exit=${PIPESTATUS[0]}"
sudo -u nobody cat /home/xiaoxiao/myAgent/data/jarvis.db > /dev/null 2>&1; echo "nobody_read_db_exit=$?"
echo "-- 目录权限不是 777 --"
stat -c '%a' /home/xiaoxiao/myAgent/data
echo "-- data 内文件属主 --"
sudo ls -lan /home/xiaoxiao/myAgent/data | head -10

echo "=== /health 再次确认（执行器 / leader / checkpointer） ==="
curl -s -H 'X-API-Token: <TEST_API_TOKEN>' http://127.0.0.1:8765/health | python3 -m json.tool | head -30
echo "=== 停止服务（收尾）==="
systemctl show xiaoxiao -p NRestarts
echo "=== DONE $(date -Is) ==="
