# PR #22 Agent Run 心跳 — 独立验证报告（第一轮）

- 仓库：https://github.com/shixiong-sun/myAgent
- PR：https://github.com/shixiong-sun/myAgent/pull/22（验证时为 **Draft**）
- 生产分支：`feat/agent-run-heartbeat-20261224`
- **本轮实际检出的生产提交：`8e442cda7291caf42f1d688f401df06ae8f9de09`**（`gh pr view 22` headRefOid = `refs/pull/22/head` = 实际 `git rev-parse HEAD`，三处一致；未用旧提交代替）
- 目标分支（stacked）：`feat/typed-agent-host-protocol-20261221` @ `289dc754cb46b9b931ee3c11cb0e42aaadcd5a87`（用于基线对照）
- 验证分支：`test/pr22-agent-run-heartbeat-20261224`
- 验证时间：2026-12-24 01:35–02:20（Asia/Shanghai）
- 验证纪律：只验证、不修改任何代码；未修改生产分支、未改 main、未合并 PR；所有证据与原始日志保留在 `artifacts/pr22-agent-run-heartbeat/round1/`（日志中的测试令牌已替换为 `<TEST_API_TOKEN>` / `<TEST_DEVICE_TOKEN>`）。
- 环境：macOS 14.8.9（M1）、独立 `.venv` Python 3.12.12、ruff 0.15.5、mypy 1.19.1、codespell（uvx）。真实环境验证使用真实 uvicorn 云端进程 + 真实 `python -m agent.executor` 子进程 + 真实 150 秒 CLI 子进程（`sleep 150`），未连接任何生产环境。

## 0. 最终判断

**PASS（建议 PR #22 可进入 Ready 评审）。**

- 协议、Broker、HostRunner 三个专项的 9 项要求全部通过独立探针与仓库测试验证；
- 质量门禁全绿：`ruff check .`、`mypy --strict src/`、`codespell` 退出码均为 0；单元 482 passed；全量 `pytest tests` = **592 passed, 3 skipped**；
- CI（run `51395869326`，headSha = 本轮 HEAD）：Python 3.11 与 3.12 两个 job 全部步骤 success，最终 conclusion = **success**；
- 核心安全回归 8 项全部保持（心跳未放宽终态冲突保护、取消确认边界、重试门槛）；
- 真实 Mac 执行器环境 8 项全部实测通过（多次独立 Run 心跳、设备/Run 心跳分离、中断只标 stale、恢复清 stale、终态停心跳、取消核验真实进程树停止）。

**唯一需要注意的失败项**：集成测试 `test_auto_approved_task_dispatch_is_idempotent`（`test_full_loop.py`）在本轮第一次运行 `pytest tests/integration_tests -q` 时失败（exit 1，`1 failed, 109 passed, 3 skipped, 1 error`，`CancelledError`）。经对照 **同一失败在目标分支 `289dc754` 上同样出现（3 次运行中失败 2 次）**，隔离重复 20 次（PR 4/10 失败、基线 5/10 失败），判为**既有 flaky（调度抢占竞态）**，非本 PR 引入；仓库已有独立修复分支 `fix/flaky-full-loop-dispatch-race`。3 次完整重跑集成测试均 PASS，后续全量套件亦 PASS。

### 状态计数（本轮所有验证项）

| 组 | PASS | FAIL | NOT RUN | SKIPPED |
|---|---|---|---|---|
| 协议专项（AgentHeartbeatPayload） | 11 | 0 | 0 | 0 |
| Broker 专项（10 项要求） | 24 | 0 | 0 | 0 |
| HostRunner 专项（10 项要求） | 24 | 0 | 0 | 0 |
| 核心安全语义 | 13 + 8（仓库回归用例） | 0 | 0 | 0 |
| 质量门禁 7 条命令 | 6 | 1（既有 flaky，非本 PR） | 0 | 0 |
| CI（3.11 + 3.12） | 2 jobs | 0 | 0 | 0 |
| 真实环境（Mac 执行器 + 云端 + CLI 子进程） | 8 | 0 | 0 | 0 |
| VM / Docker 部署 | — | — | 2（未要求，未执行） | 0 |
| **合计** | **111** | **1（既有 flake）** | **2** | **3**（测试内条件跳过，未计入 PASS） |

---

## 1. 前置记录

原文见 `artifacts/pr22-agent-run-heartbeat/round1/logs/00_preconditions.txt`：

```
=== git rev-parse HEAD ===
8e442cda7291caf42f1d688f401df06ae8f9de09
=== git status --short ===
(end)
=== PR22 head ===
8e442cda7291caf42f1d688f401df06ae8f9de09 feat/agent-run-heartbeat-20261224 draft=true
=== refs/pull/22/head ===
8e442cda7291caf42f1d688f401df06ae8f9de09	refs/pull/22/head
=== date ===
2026-12-24T01:35:49+08:00
```

本轮 PR 相对目标分支的改动范围（`289dc754..8e442cda`）：7 个文件、+359 / −3 行，其中运行时代码 5 个（`schemas/enums.py`、`schemas/messages.py`、`api/routes/ws.py`、`agents/adapters/host.py`、`executor/host_runner.py`），测试 2 个（`test_agent_protocol.py`、`test_agent_broker.py`）。依赖文件（`pyproject.toml` / `uv.lock`）与 PR21 主线一致，无依赖变化。

---

## 2. 协议专项 — `AgentHeartbeatPayload`

定义（`src/agent/schemas/messages.py:196-202`）：继承 `_StrictAgentPayload`（`ConfigDict(extra="forbid", strict=True)`）：
`run_id: str(min_length=1)`、`sequence: int(ge=1)`、`elapsed_seconds: float(ge=0)`、`progress_message: str | None(max_length=500)`。

独立探针 `scripts/probe_protocol_broker.py`（结果 `probes/protocol_broker.json`、日志 `logs/10_probe_protocol_broker.txt`），11/11 PASS：

| 检查 | 结果 |
|---|---|
| 最小合法载荷（sequence=1, elapsed=0.0） | PASS |
| 缺 `run_id` / 空字符串 `run_id` | 均被 `ValidationError` 拒绝 |
| `sequence=0` / `sequence=-3` | 均被拒绝（必须 ≥1） |
| `elapsed_seconds=-0.1` | 被拒绝（不得为负） |
| 未知字段 `extra_field` | 被拒绝（`extra="forbid"`） |
| `progress_message` 501 字符 | 被拒绝；500 字符可接受 |
| strict 模式类型：`sequence: "1"`（字符串）、`elapsed_seconds: true`（布尔） | 均被拒绝 |

仓库测试 `tests/unit_tests/test_agent_protocol.py` 新增用例通过（与 broker 合跑 35 passed，`logs/04_protocol_broker.txt`）。

---

## 3. Broker 专项 — `AgentRunBroker`（`src/agent/agents/adapters/host.py`）

探针使用真实 `AgentRunBroker` 实例（心跳超时缩短为 0.05s 以观察超时路径），结果 `probes/protocol_broker.json`：

| # | 要求 | 实测 | 结果 |
|---|---|---|---|
| 1 | 正确设备递增心跳被接受 | `record_heartbeat("run_hb","mac_a",1,1.0)` → True；seq 3 亦 True | PASS |
| 2 | 错误设备心跳被拒绝 | `mac_b` → False，快照未被修改 | PASS |
| 3 | 重复序号被拒绝 | 重复 seq=1 → False | PASS |
| 4 | 乱序（更小）序号被拒绝 | 已接受 3 后发 2 → False | PASS |
| 5 | `elapsed_seconds` 倒退被拒绝 | seq=4 但 elapsed 2.0 < 3.0 → False | PASS |
| 6 | 心跳不结算 Agent Future | 多次心跳后 `future.done() is False`；WS 路由心跳同样不结算 | PASS |
| 7 | 心跳超时只标 stale，不改终态 | 0.05s 后 `stale=True`；`pending.state` 仍 `waiting`、`cancel_future is None`、future 未完成；仓库测试 `test_stale_run_heartbeat_does_not_settle_or_retry` 通过 | PASS |
| 8 | 恢复心跳清除 stale | 新 seq=5 心跳后 `stale=False`、future 仍未结算；仓库测试覆盖再次超时→stale | PASS |
| 9 | 心跳超时不能直接触发重试 | `_pending` 集合仍只有原 run（无新 attempt/新 run 注册），无取消、无结算 | PASS |
| 10 | 清理时必须取消心跳计时器 | `forget()` 前 `heartbeat_timeout_handle.cancelled()==False`，`forget()` 后为 True；`resolve()` 结算路径与 `cancel_local()` 路径同样取消；`_take()`（正常结算）也取消 | PASS |

补充核对：

- `_on_heartbeat_timeout` 用 `expected_sequence` 校验，旧计时器不会误标新一轮心跳为 stale；
- `record_heartbeat` 在 `register()` 之后、`forget()/resolve()` 之后的行为：未注册 run → False；结算后 → False（迟到心跳不能覆盖已结算终态）；
- 设备在线与 Run 在线是两套独立状态：Broker 心跳状态只存在于 `_PendingRun.heartbeat_*` 字段，与 `DeviceConnection.last_seen_at` 完全无关（见 §6 探针实测）。

---

## 4. HostRunner 专项（`src/agent/executor/host_runner.py`）

独立探针 `scripts/probe_host_runner.py`（结果 `probes/host_runner.json`、日志 `logs/11_probe_host_runner.txt`），用真实 `AgentHostRunner.handle_run` + 受控假适配器，24/24 PASS：

| 要求 | 实测 | 结果 |
|---|---|---|
| Agent 启动后建立 Run 心跳任务 | `handle_run` 在 `agent.started` 之后创建 `_send_run_heartbeats` 任务（代码位置 `host_runner.py:294-298`） | PASS |
| 每 15 秒发送一次 | 常量 `AGENT_RUN_HEARTBEAT_INTERVAL_SECONDS == 15.0`；循环 `await asyncio.sleep(interval)`；压缩间隔为 0.02s 实测发送间隔均 ≥ 0.015s | PASS |
| 心跳包含正确 run_id | 所有心跳 `run_id == "run_done"` | PASS |
| sequence 单调递增 | `[1, 2, 3, …]` 连续递增 | PASS |
| elapsed_seconds 单调递增 | 非递减（`b >= a` 全部成立） | PASS |
| 最近 progress 进入心跳 | `on_event("progress", "第一步…")` 后心跳携带；再发「第二步…」后最新心跳为第二步；>500 字符被截断到 500 | PASS |
| Agent 完成后心跳任务停止 | 完成后 60ms 再观察，心跳条数不变；无 `_send_run_heartbeats` 任务残留 | PASS |
| Agent 取消后心跳任务停止 | 取消 `handle_run` 协程后心跳条数不变；未伪造 `agent.completed`；进程树未确认停止时路由保留（`active_run_ids` 仍含该 run） | PASS |
| 心跳发送异常不会终止 Agent | 让心跳发送抛 `RuntimeError`，Agent 仍正常跑完并上报 `agent.completed`，未上报 `agent.failed` | PASS |
| 心跳任务取消不产生未处理异常 | 直接取消 `_send_run_heartbeats` 协程及取消 run 协程两种路径，自定义 loop exception handler 捕获数均 0（`finally` 中 `gather(..., return_exceptions=True)`） | PASS |
| 不允许心跳协程泄漏 | 每次场景前后 `asyncio.all_tasks()` 差集为空 | PASS |

仓库新增测试 `test_host_runner_emits_run_heartbeats_and_stops_them_on_completion` 亦通过（`logs/04_protocol_broker.txt`）。

---

## 5. 质量门禁（实际命令、退出码、统计）

工作目录 `~/myAgent-pr22`，`.venv/bin/python`（Python 3.12.12），`PYTHONPATH=src`。

| # | 命令 | 退出码 | 统计 | 日志 |
|---|---|---|---|---|
| 1 | `ruff check .` | 0 | `All checks passed!` | `logs/01_ruff.txt` |
| 2 | `mypy --strict src/` | 0 | `Success: no issues found in 108 source files` | `logs/02_mypy.txt` |
| 3 | `uvx codespell --ignore-words=.codespellignore README.md src/` | 0 | 无输出 | `logs/03_codespell.txt` |
| 4 | `pytest tests/unit_tests/test_agent_protocol.py tests/unit_tests/test_agent_broker.py -q` | 0 | **35 passed**（5.66s） | `logs/04_protocol_broker.txt` |
| 5 | `pytest tests/unit_tests -q` | 0 | **482 passed**（33.08s） | `logs/05_unit_tests.txt` |
| 6 | `pytest tests/integration_tests -q`（首次） | **1** | **1 failed, 109 passed, 3 skipped, 1 error** | `logs/06_integration_tests.txt` |
| 6b | 同上，连续重跑 3 次 | 0 / 0 / 0 | 110 passed, 3 skipped（各 17–18s） | `logs/08_integration_rerun_1..3.txt` |
| 7 | `pytest tests -q` | 0 | **592 passed, 3 skipped**（48.00s） | `logs/07_full_suite.txt` |

集成测试 3 个 skip（不计入 PASS）：`test_hardening.py:241` 未提供 `XIAOXIAO_PG_URL` ×1；`test_real_agent_smoke.py:73/97` 未设 `XIAOXIAO_REAL_AGENT=1` ×2。

### 5.1 唯一失败项归因（既有 flaky，非本 PR 回归）

失败用例：`tests/integration_tests/test_full_loop.py::test_auto_approved_task_dispatch_is_idempotent`
失败表现：`_wait_terminal` 等待 15s 超时 → anyio 任务被取消（`asyncio.exceptions.CancelledError`），teardown 报 `anyio.ClosedResourceError`；日志中有 `任务 task_… 抢占失败（已被其它调度路径接管）` 与 `收到无人等待的结果`。

对照数据：

| 运行 | PR `8e442cda` | 目标分支 `289dc754`（基线） |
|---|---|---|
| 完整 `pytest tests/integration_tests -q` | 首次 1 failed / 3 次重跑全 PASS | 3 次中 2 次 failed（同一用例） |
| 隔离重复 10 次该用例 | **4/10 failed** | **5/10 failed** |
| 失败耗时 | ~16s（等待终态超时） | ~16s（同样） |

结论：同一测试在目标分支同样高频失败（基线更差），属既有调度抢占竞态；仓库另有修复分支 `fix/flaky-full-loop-dispatch-race`（未合并进本 stack）。**不是 PR #22 引入的回归**。其余全部 482 单元 + 109 集成用例稳定通过；全量 `pytest tests -q` 在 PR HEAD 上 PASS。

证据：`logs/06_integration_tests.txt`、`logs/08_integration_rerun_1..3.txt`、`logs/09_base_integration_1..3.txt`、`logs/17_flake_isolated_PR.txt`、`logs/18_flake_isolated_BASE.txt`。

---

## 6. 核心安全回归核验

独立探针 `scripts/probe_security.py`（结果 `probes/security.json`、日志 `logs/15_probe_security.txt`，13/13 PASS）+ 仓库既有安全用例（`logs/16_security_regression_tests.txt`，8 passed）：

| 安全边界 | 实测证据 | 结果 |
|---|---|---|
| 设备心跳不能冒充 Agent Run 心跳 | WS 路由：`DEVICE_HEARTBEAT` 携带 `run_id/sequence/elapsed` 时只更新 `connection.last_seen_at`，broker 序号保持 0；`AGENT_HEARTBEAT` 只进 broker，不更新 `last_seen_at` | PASS |
| Agent Run 心跳丢失不能被视为进程已停止 | 心跳超时后 `pending.state == "waiting"`、future 未完成；真实环境中 stale 期间 task/subtask/run 全部 `running`，无 `agent.cancel` | PASS |
| stale 不能直接变成 completed / failed | 代码层：`heartbeat_stale` 只被 `heartbeat_snapshot()` 读取（诊断），不参与 `resolve()/fail()/_on_timeout`；探针：stale 状态下 future 未结算；stale run 仍需真实终态结果才会结算 | PASS |
| stale 不能直接触发新 Agent attempt | 真实环境 stale 期间 DB 仅 1 条 AgentRun（`running`），无第二次尝试；Broker 层无新注册 | PASS |
| 云端总超时仍然必须发送 `agent.cancel` | 仓库用例 `test_host_adapter_timeout_sends_cancel_and_waits_ack` 通过（`AGENT_CANCEL` 在发送列表、`cancel_confirmed=True`、`pending_count()==0`） | PASS |
| 只有进程树停止得到确认才允许重试 | 真实环境取消路径：云端 `agent.cancel` → 执行器回 `agent.cancelled`（`stopped=true` 语义）→ 任务 `cancelled`、真实 `sleep 150` 进程消失；`test_host_runner_keeps_cancel_route_until_process_tree_stops` 通过 | PASS |
| `cancel_confirmed=false` 继续禁止重试 | `test_host_adapter_timeout_without_ack_forbids_retry` 通过；探针 `TaskDispatcher._should_retry(TIMEOUT, cancel_confirmed=False) is False`、传输类失败同样为 False、仅确认停止时为 True | PASS |
| 迟到 Agent 心跳不能覆盖已结算终态 | 结算（`resolve`）后 `record_heartbeat` 返回 False、`heartbeat_snapshot` 回到默认；总超时后迟到心跳只更新快照字段，future 保持 `TimeoutError`、`state` 仍 `cancelling`（见观察项 N1）；仓库 `test_ws_rejects_agent_cancelled_without_boolean_stop_confirmation`、`test_broker_timeout_keeps_device_for_cancel` 通过 | PASS |
| 无取消路由时 fail closed | `AgentHostRunner().cancel("run_unknown")` 返回 False；`test_host_runner_unknown_cancel_route_is_not_confirmed_stopped` 通过 | PASS |

未发现为了让心跳通过而放宽 PR #9 / #10 / #15 / #16 的进程树与取消边界：`host.py` 的 `_take/_on_timeout/begin_cancel/resolve_cancel/cancel_local` 既有语义均未改变（仅新增 `heartbeat_*` 字段与计时器取消）。

---

## 7. CI 验证

- Workflow Run ID：**51395869326**（event `pull_request`，headSha `8e442cda7291caf42f1d688f401df06ae8f9de09`，created 2026-12-23T17:34:33Z）
- 最终 conclusion：**success**
- 证据：`logs/13_ci_run.json`、`logs/14_ci_full_log.txt`

| Job | ruff | mypy | codespell (README/src) | pytest | Job 结论 |
|---|---|---|---|---|---|
| 单元测试 (ubuntu-latest, 3.11) | success（`All checks passed!`） | success（`108 source files`） | success / success | success：**591 passed, 4 skipped**（63.11s） | **success** |
| 单元测试 (ubuntu-latest, 3.12) | success（`All checks passed!`） | success（`108 source files`） | success / success | success：**591 passed, 4 skipped**（57.32s） | **success** |

该 Run 的 headSha 与本轮验证 HEAD 一致，未引用其他 SHA 的 CI。CI 的 4 个 skip = 本地的 3 个 + macOS 专属 `test_capabilities.py::test_process_list_real`（`sys.platform != "darwin"`）。

---

## 8. 真实环境测试（真实 Mac 执行器 + 真实云端进程 + 真实 CLI 子进程）

**NOT RUN 项：无**（本节全部为真实执行，不是 FakeWebSocket / 模拟器）。未重复 VM systemd 与 Docker 重建（本任务不要求，不声称为通过）。

### 8.1 正向验收（`scripts/real_environment_proxy.py`，结果 `real/real_proxy.json`、`real/executor.log`、`logs/12b_real_env_proxy.txt`）

环境：真实 `uvicorn`（`create_app()`，SQLite，development）+ 真实 `python -m agent.executor` 子进程（`--url ws://127.0.0.1:18995/ws/executor`）+ 真实 CLI 子进程（本地 Agent `hermes` 的测试命令 stub `sleep 150`，脚本名保持白名单内）；执行器与云端之间插入真实 WebSocket 中继代理，仅在窗口内丢弃 `agent.heartbeat` 帧（设备心跳照常转发），以模拟「设备在线但 Run 心跳暂时中断」而不破坏连接。

| 验收点 | 实测数据 | 结果 |
|---|---|---|
| 长时 Agent（>35s）期间云端收到多次独立 Run 心跳 | 真实 run `run_04256d7ac625471b`；seq 1 @ t=16.43s（`elapsed_seconds=15.003`）、seq 2 @ t=31.22s（`elapsed_seconds=30.008`）；设备共发出 6 条 `agent.heartbeat`（代理丢弃 3 条，其余 3 条 seq 1/2/6 转发到云端） | PASS |
| 设备心跳与 Run 心跳分别识别 | 代理分别计数：`device.heartbeat` 5 条、`agent.heartbeat` 6 条（消息类型不同、路径不同）；云端仅对 `agent.heartbeat` 更新 broker 序号 | PASS |
| 模拟 Run 心跳中断（t=37.56s 起丢 3 条 `agent.heartbeat`，设备心跳继续） | 心跳超时 45s 后于 **t=76.49s** 标 `stale=true`；此时 `device_online=true`、`last_seen` 持续更新 → **设备在线 ≠ Run 在线**；DB：`run_count=1`、run `running`、subtask `running`、task `running`；云端出站仅 `agent.run`/`device.registered`，**无 `agent.cancel`、无重试**；broker `pending_state=waiting`、`future_done=false` | PASS |
| 恢复心跳后 stale 清除 | t=76.49s 关闭丢弃；下一心跳 seq 6（`elapsed=90.024`）于 **t=91.27s** 到达，`stale=false`，future 仍未结算（等待真实终态） | PASS |
| Agent 完成后不再发送 Run 心跳 | 取消收尾后统计：终态时刻 6 条，再等 16s 仍 6 条（`beats_at_terminal=6, beats_16s_later=6`） | PASS |
| 取消后仍核验真实进程树停止 | `POST /api/tasks/{id}/cancel` → 云端出站 `agent.cancel`、设备回执 1 条 `agent.cancelled`；任务 `cancelled`、子任务 `cancelled`、run `cancelled`；真实 `sleep 150` 进程 **已消失**（`real_sleep_process_alive_after_cancel=false`） | PASS |

### 8.2 附加真实压测：整进程冻结（`logs/12a_real_env_sigstop_attempt.txt`、`real_sigstop/`）

对真实执行器进程 `SIGSTOP` 约 39 秒再 `SIGCONT`（冻结期间设备心跳与 Run 心跳同时中断）：

- 距最后一次 Run 心跳 45s（即冻结约 39s）后云端将 run 标 `stale`（`Agent Run 心跳超时，保留运行状态并等待终态/停止确认`），期间无重试、无新 run；
- 冻结超过 WebSocket keepalive（ping 20s + timeout 20s）后连接被 1011 close，`设备下线：mac_hb_real`；**设备离线并不导致 run 失败或重试**，broker 仍 `waiting`；
- 执行器重连后重新注册，但原 run 的心跳发送闭包绑定的是旧连接，**重连后不会在新连接恢复该 run 的 Run 心跳**（观察项 N3）。旧 run 后续按云端超时/取消规则收尾，不产生重试。

---

## 9. 失败项与原因

| 项 | 现象 | 原因判定 |
|---|---|---|
| `test_auto_approved_task_dispatch_is_idempotent` | 首次 `pytest tests/integration_tests -q` exit 1（1 failed, 109 passed, 3 skipped, 1 error） | **既有 flaky**：目标分支 `289dc754` 同样复现（完整运行 2/3 失败；隔离 5/10 失败；PR 隔离 4/10 失败）。调度抢占竞态，仓库有独立修复分支。非 PR #22 代码回归；重跑 3/3 PASS，全量套件 PASS |

本轮无 PR 自身功能失败项。

### 观察项（低危，不阻断，供后续参考）

- **N1**：云端总超时（`_on_timeout`，future 已 `TimeoutError`、state=`cancelling`）之后，迟到的 `agent.heartbeat` 仍会被 `record_heartbeat` 接受并更新快照字段（不影响终态、future 与状态机；仅诊断数据变化）。
- **N2**：`heartbeat_snapshot()` 在 run 未注册/已 `forget` 后返回精简默认 `{sequence, age_seconds, elapsed_seconds}`，缺少 `stale` / `progress_message` / `run_age_seconds` 键（活跃 run 才包含全部键）。调用方若直接按完整键读取会 `KeyError`（本轮验证脚本即踩到，已修正脚本）。建议后续统一返回结构。
- **N3**：执行器整进程冻结超过 WebSocket keepalive 后连接断开；重连成功也不会把旧 run 的 Run 心跳迁移到新连接（心跳发送闭包绑定旧 websocket）。因此「连接级中断」下 stale 无法自动恢复，只能靠云端既有超时/取消路径收尾；不影响安全语义（不重试、不伪造终态）。

---

## 10. NOT RUN 项目

| 项 | 原因 |
|---|---|
| VM systemd 部署回归 | 本任务未要求；PR #22 不改部署路径 |
| Docker Compose 重新构建/运行 | 本任务未要求 |
| 生产环境 / 真实生产数据库连接 | 按验证纪律禁止连接生产数据 |

未将任何 NOT RUN 或 SKIPPED 计为 PASS。

---

## 11. 证据索引

`artifacts/pr22-agent-run-heartbeat/round1/`（38 个文件，约 468 KB，已脱敏）：

- `logs/`：`00_preconditions.txt`、`01_ruff.txt`、`02_mypy.txt`、`03_codespell.txt`、`04_protocol_broker.txt`、`05_unit_tests.txt`、`06_integration_tests.txt`、`07_full_suite.txt`、`08_integration_rerun_1..3.txt`、`09_base_integration_1..3.txt`、`10_probe_protocol_broker.txt`、`11_probe_host_runner.txt`、`12a_real_env_sigstop_attempt.txt`、`12b0_...`（首轮代理尝试，脚本自身 KeyError）、`12b_real_env_proxy.txt`、`13_ci_run.json`、`14_ci_full_log.txt`、`15_probe_security.txt`、`16_security_regression_tests.txt`、`17_flake_isolated_PR.txt`、`18_flake_isolated_BASE.txt`
- `probes/`：`protocol_broker.json`、`host_runner.json`、`security.json`
- `scripts/`：`probe_protocol_broker.py`、`probe_host_runner.py`、`probe_security.py`、`real_environment.py`、`real_environment_proxy.py`
- `real/`、`real_sigstop/`：真实环境证据（`real_proxy.json`、`executor.log` 等）

验证分支：`test/pr22-agent-run-heartbeat-20261224`（基于 `8e442cda` 之上追加本报告与证据提交；未修改生产分支 `feat/agent-run-heartbeat-20261224`、未改 main、未合并任何 PR）。远端 HEAD 见最终回复。
