#!/usr/bin/env bash
# 多 Agent 调度中心端到端演示：假模型 + 假 Agent，不调用任何真实外部 API。
#
# 流程：ask（拆子任务）→ approve（批准）→ watch（子任务进度树）→ report（中文报告）。
# 服务跑在 127.0.0.1:8766 + 临时 SQLite 库，不会碰 data/jarvis.db。
# macOS 兼容：不依赖 timeout 命令，变量一律 ${VAR}。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${ROOT}"

PORT="${DEMO_PORT:-8766}"
LLM_PORT="${DEMO_LLM_PORT:-8799}"
TOKEN="demo_token"
TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/xiaoxiao-demo.XXXXXX")"
SERVER_LOG="${TMP_DIR}/server.log"
LLM_LOG="${TMP_DIR}/llm.log"
SERVER_PID=""
LLM_PID=""
TASK_ID=""

cleanup() {
    if [ -n "${SERVER_PID}" ] && kill -0 "${SERVER_PID}" 2>/dev/null; then
        kill "${SERVER_PID}" 2>/dev/null || true
        wait "${SERVER_PID}" 2>/dev/null || true
    fi
    if [ -n "${LLM_PID}" ] && kill -0 "${LLM_PID}" 2>/dev/null; then
        kill "${LLM_PID}" 2>/dev/null || true
        wait "${LLM_PID}" 2>/dev/null || true
    fi
    rm -rf "${TMP_DIR}"
}

dump_logs() {
    echo ""
    echo "===== 演示失败：服务日志尾部（${SERVER_LOG}）====="
    tail -n 80 "${SERVER_LOG}" 2>/dev/null || true
    echo "===== 演示失败：假模型日志尾部（${LLM_LOG}）====="
    tail -n 30 "${LLM_LOG}" 2>/dev/null || true
}

trap cleanup EXIT
trap dump_logs ERR

cli() {
    uv run python -m agent.cli.main "$@"
}

wait_http() {
    local url="$1"
    local name="$2"
    local count=0
    while [ "${count}" -lt 120 ]; do
        if curl --noproxy '*' -fsS "${url}" >/dev/null 2>&1; then
            echo "${name}已就绪：${url}"
            return 0
        fi
        count=$((count + 1))
        sleep 0.25
    done
    echo "${name}启动超时：${url}" >&2
    return 1
}

# 假 Agent 要被适配器当可执行文件拉起，先确保有执行权限。
chmod +x tests/fakes/fake_agent.py

echo "== 1/5 启动本地假模型（127.0.0.1:${LLM_PORT}）=="
uv run python scripts/demo_fake_llm.py --port "${LLM_PORT}" >"${LLM_LOG}" 2>&1 &
LLM_PID=$!
wait_http "http://127.0.0.1:${LLM_PORT}/health" "假模型"

echo "== 2/5 启动云端（127.0.0.1:${PORT}，临时库）=="
env \
    HOST=127.0.0.1 \
    PORT="${PORT}" \
    API_TOKEN="${TOKEN}" \
    DATABASE_URL="sqlite+aiosqlite:///${TMP_DIR}/demo.db" \
    ORCHESTRATOR_MODE=agents \
    AGENT_CONFIG_PATH=config/agents_demo.yaml \
    AGENT_ALLOWED_BINARIES=fake_agent.py \
    ALLOWED_ROOTS="${ROOT}" \
    NOTIFY_CHANNEL=log \
    DEEPSEEK_API_KEY=demo-key \
    DEEPSEEK_BASE_URL="http://127.0.0.1:${LLM_PORT}/v1" \
    DEEPSEEK_MODEL=demo-model \
    uv run uvicorn agent.api.main:app --host 127.0.0.1 --port "${PORT}" \
    >"${SERVER_LOG}" 2>&1 &
SERVER_PID=$!
wait_http "http://127.0.0.1:${PORT}/health" "云端"

export HOST=127.0.0.1
export PORT="${PORT}"
export API_TOKEN="${TOKEN}"

echo "== 3/5 ask：把目标拆成子任务 DAG =="
cli ask "帮我分析仓库现状，并整理下一步建议" | tee "${TMP_DIR}/ask.out"

TASK_ID="$(grep -oE 'task_[0-9a-f]{16}' "${TMP_DIR}/ask.out" | head -n 1 || true)"
if [ -z "${TASK_ID}" ]; then
    # ask 的提示行可能被终端宽度折行，退一步从任务列表里取最近一个。
    TASK_ID="$(cli tasks -n 1 | grep -oE 'task_[0-9a-f]{16}' | head -n 1 || true)"
fi
if [ -z "${TASK_ID}" ]; then
    echo "没能从 ask 输出里解析到任务 ID" >&2
    exit 1
fi
echo "任务 ID：${TASK_ID}"

echo "== 子任务列表与依赖 =="
cli subtasks "${TASK_ID}"

echo "== 4/5 approve：批准执行 =="
cli approve "${TASK_ID}" --no-watch

echo "== 5/5 watch：子任务进度树（完成即退出）=="
cli watch "${TASK_ID}"

echo "== report：完整中文报告 =="
cli report "${TASK_ID}" | tee "${TMP_DIR}/report.out"

echo "== runs：Agent 运行记录 =="
cli runs "${TASK_ID}"

echo ""
echo "演示完成 ✅（临时库在 ${TMP_DIR}/demo.db，脚本退出后自动清理）"
