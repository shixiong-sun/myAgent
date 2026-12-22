#!/bin/zsh
# 真实网络阻断（pfctl 包过滤）：由管理员权限调用（osascript with administrator privileges）。
# 用法：netblock_pf.sh <rule_file> <ready_file> <release_file> <done_file>
#   1) 写入 pf 规则并启用，drop 目标端口（127.0.0.1:8899）的所有 TCP 包
#   2) 写 ready_file 通知测试侧「已阻断」
#   3) 轮询等待 release_file 出现
#   4) 恢复系统默认 pf 配置并关闭 pf，写 done_file
set -u
RULE_FILE="$1"
READY_FILE="$2"
RELEASE_FILE="$3"
DONE_FILE="$4"
PORT="${P3_PF_PORT:-8899}"

cat > "$RULE_FILE" <<EOF
block drop quick proto tcp from any to 127.0.0.1 port $PORT
block drop quick proto tcp from 127.0.0.1 port $PORT to any
pass all
EOF

/sbin/pfctl -E >/dev/null 2>&1
if ! /sbin/pfctl -f "$RULE_FILE" 2>"${RULE_FILE}.err"; then
  echo "pfctl_load_failed" > "${READY_FILE}.failed"
  exit 2
fi
date +%s > "$READY_FILE"

while [ ! -f "$RELEASE_FILE" ]; do
  sleep 0.2
done

/sbin/pfctl -f /etc/pf.conf >/dev/null 2>&1
/sbin/pfctl -d >/dev/null 2>&1
date +%s > "$DONE_FILE"
exit 0
