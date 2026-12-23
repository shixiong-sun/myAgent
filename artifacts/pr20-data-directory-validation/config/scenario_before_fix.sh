#!/bin/bash
# 对照：PR#19 HEAD（ddd631b，修复前文档）首次 Docker SQLite 部署，不做任何 data 目录准备
set -uo pipefail
A="$HOME/val/artifacts/before_fix"
mkdir -p "$A"
{
  echo "### 修复前文档（ddd631b）首次部署：全新目录、无 data/、无 chown/chmod 步骤"
  D="$HOME/val/before_clean"
  rm -rf "$D"
  cp -a /Users/sunchangpeng/.hermes/cache/scratch/pr20-before-ddd631b "$D"
  cd "$D" || exit 2
  test ! -e data && echo "data_dir_absent_before=yes"
  grep -c "chown 10001" deploy/README.md | sed 's/^/readme_chown_lines=/'
  cp "$HOME/val/config/.env.sqlite" .env
  sudo docker compose -p pr20-before -f docker-compose.yml build api > "$A/build.log" 2>&1
  echo "build_exit=$?"
  sudo docker compose -p pr20-before -f docker-compose.yml run --rm --no-deps api alembic upgrade head > "$A/migrate.log" 2>&1
  echo "migrate_exit=$?"
  sudo ls -ldn data 2>&1
  sudo ls -ln data 2>&1 | head -5
  tail -12 "$A/migrate.log" | cut -c1-220
  sudo docker compose -p pr20-before -f docker-compose.yml down -v >/dev/null 2>&1
  sudo docker rm -f pr20-before-api >/dev/null 2>&1
} > "$A/scenario.log" 2>&1
echo "scenario_script_exit=$?" >> "$A/scenario.log"

# 修复前 systemd unit 语义复现：ReadWritePaths 指向不存在目录 → 226/NAMESPACE
B="$HOME/val/artifacts/before_fix/systemd"
mkdir -p "$B"
{
  echo "### 修复前 systemd 语义复现：unit ReadWritePaths 指向不存在的目录"
  rm -rf /tmp/pr20-missing-data
  sudo tee /etc/systemd/system/pr20-before.service >/dev/null <<'EOF'
[Unit]
Description=pr20 before-fix namespace simulation
After=network-online.target
[Service]
Type=simple
User=nobody
WorkingDirectory=/tmp
ExecStart=/bin/sleep 30
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=read-only
ReadWritePaths=/tmp/pr20-missing-data
RestrictSUIDSGID=true
[Install]
WantedBy=multi-user.target
EOF
  sudo systemctl daemon-reload
  sudo systemctl start pr20-before.service 2>&1; echo "start_exit=$?"
  sleep 1
  echo "is_active=$(systemctl is-active pr20-before.service)"
  sudo journalctl -u pr20-before.service -n 10 --no-pager 2>&1 | cut -c1-220
  echo "namespace_error_count=$(sudo journalctl -u pr20-before.service --no-pager 2>&1 | grep -c '226/NAMESPACE')"
  sudo systemctl reset-failed pr20-before.service >/dev/null 2>&1
  sudo rm -f /etc/systemd/system/pr20-before.service
  sudo systemctl daemon-reload
  echo "### 修复后对照：同名 unit 在目录存在时"
  sudo install -d -o nobody -g nogroup -m 750 /tmp/pr20-missing-data
  grep -n "ReadWritePaths" /home/xiaoxiao/myAgent/deploy/xiaoxiao.service
  ls -ld /home/xiaoxiao/myAgent/data
  echo "fixed_unit_target_exists=yes"
  rm -rf /tmp/pr20-missing-data
} > "$B/scenario.log" 2>&1
echo "scenario_script_exit=$?" >> "$B/scenario.log"
exit 0
