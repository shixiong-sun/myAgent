#!/bin/zsh
# Phase 3 真实环境端到端测试一键复跑（顺序执行，互斥使用 127.0.0.1:8899 与 myagent_e2e 库）。
#
# 前置：
#   1) PostgreSQL 16.9 已启动：~/.hermes/cache/scratch/pginstall/bin/pg_ctl -D ~/.hermes/cache/scratch/pgdata \
#        -o "-p 55432" -l ~/.hermes/cache/scratch/pg.log start
#   2) 仓库根 .env 已写入隔离测试配置（见 docs/reports/PHASE3_REAL_ENVIRONMENT_E2E_REPORT.md 第 1 节）
#   3) 场景 B 需要管理员授权（osascript 会弹出系统密码框，给 pfctl 加规则）
#
# 用法：scripts/e2e_phase3_real/run_all.sh [A B C D E F]
set -u
cd "$(dirname "$0")/../.." || exit 2
PY=".venv/bin/python"
SCENARIOS=("$@")
if [ ${#SCENARIOS[@]} -eq 0 ]; then
  SCENARIOS=(A B C D E F)
fi
rc_all=0
for sc in "${SCENARIOS[@]}"; do
  lower=$(echo "$sc" | tr 'A-Z' 'a-z')
  echo "===== 场景 ${sc} ====="
  LC_ALL=en_US.UTF-8 LANG=en_US.UTF-8 "$PY" "scripts/e2e_phase3_real/scenario_${lower}.py" \
    > "/tmp/p3_real_${sc}.log" 2>&1
  rc=$?
  echo "场景 ${sc} 退出码 ${rc}（日志 /tmp/p3_real_${sc}.log）"
  grep -E '^\[(PASS|FAIL|BLOCKED)\]' "/tmp/p3_real_${sc}.log" | tail -5
  [ $rc -ne 0 ] && rc_all=$rc
done
exit $rc_all
