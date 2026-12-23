#!/usr/bin/env bash
# PR21 第二轮 D3：deploy/README.md 命令在 3 个 cwd 下实际执行（b43889f）
set -u
LOG=/tmp/pr21_r2_systemd.log
exec > >(tee "$LOG") 2>&1

bashc() {
  local name="$1"; local cwd="$2"; local cmd="$3"
  echo "### STEP ${name} cwd=${cwd} :: ${cmd}"
  sudo bash -c "cd '${cwd}' && ${cmd}" </dev/null
  echo "### EXIT ${name} $?"
}

ARCHIVE=/Users/sunchangpeng/.hermes/cache/scratch/pr21/pr21-r2-src.tgz
echo "=== ENV ==="; date -Is; uname -sr; cat /etc/os-release | grep PRETTY_NAME
id xiaoxiao 2>&1 || true

echo "=== README step1: user + 仓库落盘（偏差：同 commit 归档替代 git clone）+ data 目录 ==="
bashc R2_S1a /tmp "sudo useradd --system --create-home --shell /usr/sbin/nologin xiaoxiao"
bashc R2_S1b /tmp "sudo mkdir -p /home/xiaoxiao/myAgent && sudo tar -xzf ${ARCHIVE} -C /home/xiaoxiao/myAgent && sudo chown -R xiaoxiao:xiaoxiao /home/xiaoxiao/myAgent"
bashc R2_S1c /tmp "sudo install -d -o xiaoxiao -g xiaoxiao -m 750 /home/xiaoxiao/myAgent/data && sudo stat -c 'data owner=%u:%g mode=%a' /home/xiaoxiao/myAgent/data"

echo "=== README 第一节 .env 复制：三个 cwd 各执行一次 ==="
for cwd in /tmp /home/xiaoxiao /home/xiaoxiao/myAgent; do
  bashc "R2_SEC1_envcopy_${cwd//\//_}" "$cwd" "sudo -u xiaoxiao env PROJECT_DIR=/home/xiaoxiao/myAgent sh -c 'cp \"\$PROJECT_DIR/.env.example\" \"\$PROJECT_DIR/.env\"' && sudo ls -l /home/xiaoxiao/myAgent/.env"
  bashc "R2_SEC1_rm_${cwd//\//_}" "$cwd" "sudo -u xiaoxiao rm -f /home/xiaoxiao/myAgent/.env"
done
# 保留一份 .env 并写入生产配置
bashc R2_SEC1_final_env /tmp "sudo -u xiaoxiao env PROJECT_DIR=/home/xiaoxiao/myAgent sh -c 'cp \"\$PROJECT_DIR/.env.example\" \"\$PROJECT_DIR/.env\"'"
bashc R2_patch_env /tmp "sudo -u xiaoxiao python3 - <<'PY'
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

echo "=== README 第三节 step2: uv install + sync（/tmp 与 家目录） ==="
bashc R2_S2a /tmp "curl -LsSf https://astral.sh/uv/install.sh | sudo -u xiaoxiao sh"
bashc R2_S2b /tmp "sudo -u xiaoxiao sh -c 'cd /home/xiaoxiao/myAgent && /home/xiaoxiao/.local/bin/uv sync --frozen --no-dev --extra postgres'"
bashc R2_S2c /home/xiaoxiao "sudo -u xiaoxiao bash -lc 'cd ~ && /home/xiaoxiao/.local/bin/uv sync --frozen --no-dev --extra postgres'"

echo "=== README 第三节 step4: alembic（项目目录 与 家目录） ==="
bashc R2_S4a /home/xiaoxiao/myAgent "sudo -u xiaoxiao sh -c 'cd /home/xiaoxiao/myAgent && /home/xiaoxiao/.local/bin/uv run alembic upgrade head'"
bashc R2_S4b /home/xiaoxiao "sudo -u xiaoxiao bash -lc 'cd /home/xiaoxiao/myAgent && /home/xiaoxiao/.local/bin/uv run alembic current'"

echo "=== README 第三节 step5: unit 复制（/tmp）+ systemd 启动（家目录） ==="
bashc R2_S5a /tmp "sudo cp /home/xiaoxiao/myAgent/deploy/xiaoxiao.service /etc/systemd/system/xiaoxiao.service"
bashc R2_S5b /home/xiaoxiao "sudo systemctl daemon-reload"
bashc R2_S5c /home/xiaoxiao "sudo systemctl enable --now xiaoxiao"

code=000
for i in $(seq 1 30); do
  code=$(curl -s -o /tmp/pr21_r2_health.json -w '%{http_code}' -H 'X-API-Token: <TEST_API_TOKEN>' http://127.0.0.1:8765/health || true)
  echo "poll $i code=$code"
  [ "$code" = "200" ] && break
  sleep 2
done
echo "SYSTEMD_HEALTH_CODE=$code"
echo "HEALTH_BODY: $(cat /tmp/pr21_r2_health.json 2>/dev/null)"
echo "NRestarts=$(systemctl show xiaoxiao -p NRestarts --value) is-active=$(systemctl is-active xiaoxiao)"
journalctl -u xiaoxiao --no-pager -n 12

echo "=== README 第四节 nginx 配置复制：三个 cwd 各执行一次（VM 无 nginx，仅验路径解析与目标文件） ==="
bashc R2_nginx_mkdir /tmp "sudo install -d -m 755 /etc/nginx/conf.d"
for cwd in /tmp /home/xiaoxiao /home/xiaoxiao/myAgent; do
  bashc "R2_SEC4_nginx_${cwd//\//_}" "$cwd" "sudo env PROJECT_DIR=/home/xiaoxiao/myAgent sh -c 'cp \"\$PROJECT_DIR/deploy/nginx-xiaoxiao.conf\" /etc/nginx/conf.d/nginx-xiaoxiao.conf' && sudo cmp /home/xiaoxiao/myAgent/deploy/nginx-xiaoxiao.conf /etc/nginx/conf.d/nginx-xiaoxiao.conf && echo COPY_IDENTICAL"
done

echo "=== data 目录权限复查 ==="
sudo stat -c 'data mode=%a owner=%U:%G' /home/xiaoxiao/myAgent/data
sudo -u xiaoxiao bash -c 'echo ok > /home/xiaoxiao/myAgent/data/.pr21_probe && cat /home/xiaoxiao/myAgent/data/.pr21_probe && rm /home/xiaoxiao/myAgent/data/.pr21_probe'; echo "xiaoxiao_write_exit=$?"
sudo -u nobody ls /home/xiaoxiao/myAgent/data >/dev/null 2>&1; echo "nobody_ls_data_exit=$?"
sudo install -d -m 700 /root/pr21-backup && sudo tar czf /root/pr21-backup/data-backup.tgz -C /home/xiaoxiao/myAgent data; echo "root_backup_exit=$?"
systemctl show xiaoxiao -p NRestarts
echo "=== DONE $(date -Is) ==="
