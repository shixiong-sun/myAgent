#!/usr/bin/env bash
# PR21 systemd 文档验证 —— 第 2 部分：以 root cwd 模拟不同工作目录执行 README 剩余步骤（修正第 1 部分的测试脚本 cd 权限问题）
set -u
LOG=/tmp/pr21_systemd_run2.log
exec > >(tee "$LOG") 2>&1

step() {
  local name="$1"; local cwd="$2"; shift 2
  local cmd="$*"
  echo "### STEP ${name} cwd=${cwd} :: ${cmd}"
  sudo bash -c "cd '${cwd}' && ${cmd}"
  echo "### EXIT ${name} $?"
}

echo "=== ENV ==="; date -Is; hostname
echo "=== 目录权限（sudo 查看） ==="
sudo stat -c 'home=%U(%u):%G(%g) mode=%a' /home/xiaoxiao
sudo stat -c 'data=%U(%u):%G(%g) mode=%a' /home/xiaoxiao/myAgent/data

echo "=== README step3 .env：项目目录 cwd 用相对路径源验证 ==="
step S3b_relative_project_cwd /home/xiaoxiao/myAgent "sudo -u xiaoxiao cp .env.example .env.probe && sudo -u xiaoxiao ls -l .env.probe && sudo -u xiaoxiao rm .env.probe"
echo "=== README step3 .env：从 /tmp 用绝对路径 ==="
step S3a_absolute_tmp_cwd /tmp "sudo -u xiaoxiao cp /home/xiaoxiao/myAgent/.env.example /home/xiaoxiao/myAgent/.env && sudo ls -l /home/xiaoxiao/myAgent/.env"
echo "=== 写入 .env 生产配置（替代 nano） ==="
step S3c_patch_env /tmp "sudo -u xiaoxiao python3 - <<'PY'
from pathlib import Path
p = Path('/home/xiaoxiao/myAgent/.env')
t = p.read_text(encoding='utf-8')
for k, v in {
  'APP_ENV=development': 'APP_ENV=production',
  'NOTIFY_CHANNEL=macos': 'NOTIFY_CHANNEL=log',
  'API_TOKEN=': 'API_TOKEN=<TEST_API_TOKEN>',
  'DEVICE_TOKEN=': 'DEVICE_TOKEN=<TEST_DEVICE_TOKEN>',
}.items():
    t = '\\n'.join(v if line.startswith(k) else line for line in t.splitlines()) + '\\n'
p.write_text(t, encoding='utf-8')
print('env patched')
PY"

echo "=== README step4 alembic：项目目录 cwd ==="
step S4a_project_cwd /home/xiaoxiao/myAgent "sudo -u xiaoxiao sh -c 'cd /home/xiaoxiao/myAgent && /home/xiaoxiao/.local/bin/uv run alembic upgrade head'"
echo "=== README step4 复核：家目录 cwd ==="
step S4b_home_cwd /home/xiaoxiao "sudo -u xiaoxiao bash -lc 'cd /home/xiaoxiao && cd /home/xiaoxiao/myAgent && /home/xiaoxiao/.local/bin/uv run alembic current'"

echo "=== README step5：unit 复制（/tmp cwd）与 systemd 启动（家目录 cwd） ==="
step S5a_cp_unit /tmp "sudo cp /home/xiaoxiao/myAgent/deploy/xiaoxiao.service /etc/systemd/system/xiaoxiao.service"
step S5b_daemon_reload /home/xiaoxiao "sudo systemctl daemon-reload"
step S5c_enable_now /home/xiaoxiao "sudo systemctl enable --now xiaoxiao"

echo "=== 等待 /health 200 ==="
code=000
for i in $(seq 1 30); do
  code=$(curl -s -o /tmp/pr21_health.json -w '%{http_code}' -H 'X-API-Token: <TEST_API_TOKEN>' http://127.0.0.1:8765/health || true)
  echo "poll $i code=$code"
  [ "$code" = "200" ] && break
  sleep 2
done
echo "HEALTH_CODE=$code"
echo "HEALTH_BODY: $(cat /tmp/pr21_health.json 2>/dev/null)"

echo "=== 服务状态 ==="
systemctl is-active xiaoxiao
systemctl show xiaoxiao -p NRestarts -p ExecMainStatus -p ActiveState -p SubState -p ActiveEnterTimestamp
sleep 10
systemctl show xiaoxiao -p NRestarts
echo "--- 本次启动日志 ---"
journalctl -u xiaoxiao --no-pager -n 60 --since "$(date -d '-3 minutes' '+%Y-%m-%d %H:%M:%S')"
echo "JOURNAL_ERR_COUNT_RECENT: $(journalctl -u xiaoxiao --no-pager --since "$(date -d '-3 minutes' '+%Y-%m-%d %H:%M:%S')" | grep -cE '226/NAMESPACE|Permission denied|Traceback' || true)"

echo "=== 数据目录权限 ==="
sudo ls -lan /home/xiaoxiao/myAgent/data
echo "-- xiaoxiao 写 --"
sudo -u xiaoxiao bash -c 'echo ok > /home/xiaoxiao/myAgent/data/.pr21_probe && cat /home/xiaoxiao/myAgent/data/.pr21_probe && rm /home/xiaoxiao/myAgent/data/.pr21_probe'; echo "xiaoxiao_write_exit=$?"
echo "-- root 备份到独立目录 --"
sudo install -d -m 700 /root/pr21-backup
sudo tar czf /root/pr21-backup/data-backup.tgz -C /home/xiaoxiao/myAgent data; echo "root_backup_exit=$?"
sudo ls -la /root/pr21-backup/data-backup.tgz
echo "-- nobody 不能读 --"
sudo -u nobody ls /home/xiaoxiao/myAgent/data >/dev/null 2>&1; echo "nobody_ls_data_exit=$?"
sudo -u nobody ls /home/xiaoxiao/myAgent >/dev/null 2>&1; echo "nobody_ls_repo_exit=$?"
sudo -u nobody cat /home/xiaoxiao/myAgent/data/jarvis.db >/dev/null 2>&1; echo "nobody_cat_db_exit=$?"
echo "-- 组内其他用户（模拟备份账号加入 xiaoxiao 组） --"
sudo useradd -M -s /bin/sh pr21backup 2>/dev/null || true
sudo -u pr21backup ls /home/xiaoxiao/myAgent/data >/dev/null 2>&1; echo "backup_user_before_group_exit=$?"
sudo usermod -aG xiaoxiao pr21backup
sudo -u pr21backup bash -c 'ls /home/xiaoxiao/myAgent/data >/dev/null'; echo "backup_user_after_group_exit=$?"

echo "=== /health 详情 ==="
curl -s -H 'X-API-Token: <TEST_API_TOKEN>' http://127.0.0.1:8765/health | python3 -m json.tool | head -25
systemctl show xiaoxiao -p NRestarts
echo "=== DONE $(date -Is) ==="
