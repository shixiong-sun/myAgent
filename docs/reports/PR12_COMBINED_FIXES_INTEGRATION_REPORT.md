# PR #12 两项修复组合集成验证报告

- 仓库：https://github.com/shixiong-sun/myAgent
- 验证分支：`test/pr12-combined-fixes-integration-20261224`（由 ChatGPT 创建于 `5779f15c6529b528001ad2227f61e11cf7c5876e`）
- 集成分支最终 HEAD：本报告所在提交（代码提交链见下）
- PR #12 生产分支 `feat/agent-log-offline-spool-20261221`：验证前后均为 `5779f15c6529b528001ad2227f61e11cf7c5876e`（未修改）
- main：`dce76297ec15a963e943ee26598eb7d37e8e90ed`（未修改）
- 时间：2026-12-24 21:02–21:45（Asia/Shanghai）
- 环境：macOS 14.8.9 arm64（真实 Mac）；uv 0.10.7；Python 3.12.12（`.venv`）与 3.11.15（`.venv311`）；ruff 0.15.5；mypy 1.19.1；真实 uvicorn 子进程 + 真实 `python -m agent.executor` + 真实 SQLite + 真实 WebSocket（websockets 16.0 客户端）
- 最终结论：**PASS WITH OBSERVATIONS**（两项修复无冲突组合；lockfile/依赖矩阵、WS 真实链路 A–H、PR #12 离线 spool 原功能回归全部通过；存在 2 个既有 flaky 测试与若干既有观察项，无阻断问题）

## 一、组合代码与提交（§三/§四）

开始前核对：集成分支 HEAD `5779f15c`、工作区干净；PR #12 HEAD `5779f15c`；来源分支 `fix/pr12-observability-lockfile-20261224` = `5ac90f8a`、`fix/ws-invalid-json-frame-20261224` = `c2398598`；四个 cherry-pick 目标提交均存在。`logs/00_preconditions.txt`、`logs/01_cherry_pick.txt`、`logs/cp_*.log`。

| cherry-pick 源提交 | 新提交 SHA | 内容 | 冲突 |
|---|---|---|---|
| `feb8dc945cbe51f7c09ce25972f2c5104e700444` | **`cc797cb`** | `fix(deps): lock observability optional dependencies`（仅 `uv.lock`） | 无 |
| `a61396264839645b558c14fc7bcb858c34509d4b` | **`20db1b4`** | `fix(ws): ignore malformed JSON frames without dropping device connection`（`src/agent/api/routes/ws.py`） | 无 |
| `0fdcf490a5e22377070e33ecd76fcb2aa0577de1` | **`15fa226`** | `test(ws): cover malformed JSON frame handling`（单测） | 无 |
| `bcf3206f8a002e004e628af83aba815de8cc6ea3` | **`38378a4`** | `test(ws): add real WebSocket regression for malformed JSON frames`（单测补充 + 真实 WS 集成测试） | 无 |

- **两项修复无冲突**（4/4 cherry-pick exit 0），未做任何手工代码改动。
- 组合后相对 PR #12 `5779f15c` 仅 4 个文件变化：`src/agent/api/routes/ws.py`（+12/−1，`_receive_json_frame` 仅捕获 `json.JSONDecodeError`，固定告警文案，消息循环 `raw is None → continue`）、`tests/unit_tests/test_ws_invalid_json_frame.py`（5 个用例）、`tests/integration_tests/test_ws_malformed_json_frames.py`（真实 WS 集成 2 用例）、`uv.lock`（+38/−21）。
- 未混入两来源分支的报告/证据/日志（`git diff --name-only 5779f15c HEAD | grep -E "docs/reports|artifacts"` 为空）；原 PR #12 代码未被删除覆盖（未 cherry-pick `5ac90f8`、`c239859` 两个报告提交）。
- 集成代码 SHA（报告提交前）：`38378a4c91b20c09a6c5c2a42c7c971607af7074`。

## 二、lockfile 与依赖组合验证（§五）

`logs/02_lock.txt`、`logs/03_install_matrix.txt`、`logs/03_sync_*.txt`、`logs/04_import_and_deps.txt`、`logs/03_deps_diff.txt`、`logs/05_lock_sha_note.txt`：

- `uv --version` = uv 0.10.7；`uv lock --check` → **exit 0**（`Resolved 138 packages`）。
- `uv.lock` SHA256：PR #12 原始（cherry-pick 前）= `954a078b…86ab7`；cherry-pick lockfile 修复后 = **`a9f70875fb32605d942e1d7aeb890f2c2560758238bb86aa7d4843a1c1b4128c`**，与 `feb8dc9` 提交的 `uv.lock` 完全一致；8 个 frozen sync 用例全部**未改动**锁文件（脚本中 `py311_all` 的 `lock_unchanged=false` 为基准文件名笔误，已在 `05_lock_sha_note.txt` 说明并复核实际 SHA 未变）。
- 依赖安装矩阵（全 `--frozen`，独立干净 env，真实执行）：

| 用例 | 命令 | 退出码 | 包数 | uv.lock 未变 |
|---|---|---|---|---|
| 3.12 默认 | `uv sync --frozen --python 3.12` | 0 | 113 | ✅ |
| 3.12 dev | `uv sync --frozen --python 3.12 --extra dev` | 0 | 113 | ✅ |
| 3.12 postgres | `uv sync --frozen --python 3.12 --extra postgres` | 0 | 117 | ✅ |
| 3.12 observability | `uv sync --frozen --python 3.12 --extra observability` | 0 | 113 | ✅ |
| 3.12 dev+postgres+observability | `uv sync --frozen --python 3.12 --extra dev --extra postgres --extra observability` | 0 | 117 | ✅ |
| 3.11 dev+postgres+observability | `uv sync --frozen --python 3.11 --extra dev --extra postgres --extra observability` | 0 | 117 | ✅（实际 SHA 未变，见说明） |
| Docker 层 1 等价 | `uv sync --frozen --python 3.12 --no-dev --no-install-project` | 0 | 72 | ✅ |
| Docker 层 2 等价 | `uv sync --frozen --python 3.12 --no-dev` | 0 | 72 | ✅ |

- observability 导入验证：Python 3.12 与 3.11 组合 env 均 `fastapi 0.165.0`、`opentelemetry-sdk 1.45.2`、`opentelemetry-exporter-otlp-proto-http 1.45.1`，`import opentelemetry.sdk`、`import opentelemetry.exporter.otlp.proto.http.trace_exporter` 成功；`agent` 元数据 `Provides-Extra: ['dev','postgres','observability']`。
- 默认依赖集合无意外增加：PR #12 原始 `uv.lock` 默认 env（113 包，版本列表 `logs/03_deps_old.txt`）与组合后默认 env（113 包，`logs/03_deps_new.txt`）**diff 完全一致（0 行差异）**（`logs/03_deps_diff.txt`）。
- 组合 extras 无版本冲突（全部 exit 0，无 resolver 报错）；`uv.lock` diff 与 lockfix 修复一致（仅新增 `observability` extra、`fastapi[opentelemetry]` 元数据、两版 fastapi 的 `opentelemetry` optional-deps 及 10 个既有 otel 传递依赖 marker 放宽，**无任何包版本升级**）。
- Dockerfile 实际命令为 `RUN uv sync --frozen --no-dev --no-install-project` 与 `RUN uv sync --frozen --no-dev`（第 30/34 行），与上表等价用例一致（Docker 镜像实际构建未在本任务执行，见 NOT RUN）。

## 三、WebSocket 非法 JSON 帧真实链路回归（§六，A–H）

真实 Mac 环境：真实 `uvicorn` 子进程 + 真实 TCP `/ws/executor` + 真实 `websockets` 客户端（非 ASGI/FakeWebSocket）+ 真实 SQLite。脚本 `scripts/ws_combined_probe.py`；结果 `ws_probe/result.json`、`logs/10_ws_combined_probe.txt`；服务端日志 `ws_probe/cloud.log`。

| 场景 | 要求 | 实测 | 结果 |
|---|---|---|---|
| A 正常注册设备 | 收到 `device.registered`、设备在线 | `A_registered=true`，`/api/devices online=true` | PASS |
| B 注册后发非法 JSON 文本帧 `this is not json {{{` | 不断开、ping/pong 正常、设备在线、日志不记原始内容 | ping/pong 成功；`/api/devices online=true`、`/health devices_online=1`；云端日志只含固定告警「收到非 JSON WebSocket 文本帧，忽略」，不含原始文本 | PASS |
| C 非法帧后合法 heartbeat | heartbeat 正常处理 | 连接存活、ping/pong 成功、设备仍在线 | PASS |
| D 非法帧后合法 task.log | 日志真实写 SQLite | `execution_logs` 查到 `(task_id, device_id, 'ws-combo-log-row-ok')` 行 | PASS |
| E 正常关闭 WebSocket | 设备离线清理正常 | 关闭后 `/api/devices` 该设备 offline/不存在 | PASS |
| F 首帧注册就是非法 JSON | 注册失败、不可补发 register 绕过 | 连接被关闭；补发合法 register 后 `/api/devices` 无该设备、`devices_online=0` | PASS |
| G 连续 40 条畸形帧（20 非 JSON + 20 合法 JSON 未知类型混合） | 消息循环持续工作、无异常退出/日志无限增长 | burst 后 ping/pong 成功、设备在线；非 JSON 告警计数 **21**（B 1 + burst 20）与帧数精确相等；无主连接异常/崩溃 | PASS（见 O1） |
| H 非 JSON 帧含 Token 标记（`PR12_TOKEN_MARKER_9f3a` + `e2e_device_token`） | 日志不能出现原始帧或测试 Token | 云端日志：`log_contains_raw_invalid_text=false`、`log_contains_token_marker=false`、`log_contains_device_token=false`、`log_contains_api_token=false` | PASS |

- 脱敏真实帧记录：`ws_probe/result.json` 的 `frames_sent`（保留方向与消息名）；服务端日志 `ws_probe/cloud.log`。
- 另一个 cherry-pick 进来的真实 WS 集成测试 `tests/integration_tests/test_ws_malformed_json_frames.py` 在两版本 3.12/3.11 各 **2 passed**（`logs/24_ws_integration_312/311.txt`）。
- 注册首帧非法会走注册阶段异常分支（云端记一次「执行器连接异常」traceback，属预期安全拒绝；主连接阶段无异常）。

## 四、PR #12 离线 spool 原功能回归（§七，复用原专项脚本）

复用 PR #12 第一轮验证的真实故障注入脚本（`scripts/spool_harness.py`、`scripts/spool_scenarios.py`，仅将 `REPO`/`SCRATCH` 指向本集成分支与独立目录），真实 uvicorn + 真实执行器子进程 + 真实 SQLite spool + 可断网/丢 ACK 的真实 WebSocket 中继代理。结果：`scenarios/<场景>/result.json` + `executor.log`，命令日志 `logs/1{A,B,C,E,F}_spool_scenario_*.txt`，最终 spool 行数实测 `logs/16_spool_final_counts.txt`。

| 场景（覆盖项） | 发送/代理观测 | 云端持久化 | 重复组 | 丢失 | 最终 spool | 结果 |
|---|---|---|---|---|---|---|
| A 网络中断（1 本地 spool 先行、2 断网保留、3 重连补传、6 持久化后 ACK、7 ACK 后删除） | 断网期间 spool 增长到 **122** 条（全部未发送）；恢复后代理记录 `logs_from_host=126 / distinct=126 / acks_to_host=126` | `rows_with_source_event_id=126 / distinct=126`（总数 257） | **0** | **0**（`missing_count=0`） | 0 | PASS |
| B 执行器 SIGKILL 重启（8 未 ACK 恢复、已 ACK 不重发） | 杀前 spool 39 条（已删除 3 条已 ACK）；重启后重发 39 条，`resent_acked_deleted_ids=[]`；代理 `logs_from_host=81 / distinct=42 / acks_dropped=39` | 重启前后均 42 条 src 行（行数不变） | **0** | **0** | 0 | PASS |
| C ACK 丢失（4 重试、5 云端幂等去重、7 重新 ACK 后删除） | spool 26 条；Host 重发 52 条消息、丢弃 52 个 ACK；恢复后 26 个 ACK 全部送达，spool 26→0 | 首轮/重试中/恢复后均 `26 行 / distinct 26` | **0** | **0** | 0 | PASS |
| E 大批量 2,625 条（9） | 离线 spool 2544 条（采样，最终 2625 distinct）；恢复后 **11.68s** 补传完；代理 `logs_from_host=2664 / distinct=2625` | `rows_with_source_event_id=2625 / distinct=2625`（总行 5262） | **0** | **0** | 0 | PASS |
| F 并发输出时取消（10） | 取消延迟 **0.11s**，终态 task/subtask/run 全 `cancelled`；stub 进程消失、执行器存活、无协程泄漏标记；`logs_from_host=151 / acks_to_host=151` | `rows_with_source_event_id=151 / distinct=151`（总行 310） | **0** | **0** | 0 | PASS |

- 全部 5 场景 `pass=true`；所有场景最终 spool 实际 SQLite 行数 = **0**（`logs/16_spool_final_counts.txt`）。
- 至少一次传输 + 云端按 `source_event_id` 幂等去重语义保持：重发/丢 ACK/重启/批量场景下 `duplicate_groups` 恒为 0、`missing_count` 均为 0、云端「持久化后才 ACK」与 Host「收到 ACK 才删除」均在 A/B/C/F 中验证。

## 五、质量门禁（§八，Python 3.12 与 3.11）

`logs/20_ruff_*.txt`、`21_mypy_*.txt`、`22_codespell_*.txt`、`23_pr12_unit_*.txt`、`24_ws_integration_*.txt`、`25_unit_*.txt`、`26_integration_*.txt`、`27_full_*.txt`：

| 命令 | Python 3.12 | Python 3.11 |
|---|---|---|
| `ruff check .` | PASS exit 0（`All checks passed!`） | PASS exit 0 |
| `mypy --strict src/` | PASS exit 0（`Success: no issues found in 108 source files`） | PASS exit 0（108 files） |
| `uvx codespell --ignore-words=.codespellignore README.md src/ tests/` | PASS exit 0 | PASS exit 0 |
| PR #12 相关单测 + WS 新增单测（`test_log_spool.py`、`test_agent_log_persistence.py`、`test_api_telemetry.py`、`test_ws_invalid_json_frame.py`） | **13 passed** exit 0 | **13 passed** exit 0 |
| WS 真实集成（`test_ws_malformed_json_frames.py`） | **2 passed** exit 0 | **2 passed** exit 0 |
| 全部单元测试 `pytest tests/unit_tests -q` | **469 passed** exit 0 | **469 passed** exit 0 |
| 全部集成测试 `pytest tests/integration_tests -q -rs` | **112 passed, 3 skipped** exit 0 | **112 passed, 3 skipped** exit 0 |
| 全量 `pytest tests -q`（首次） | **1 failed, 580 passed, 3 skipped** exit 1（既有 flaky，见 §六） | **1 failed, 580 passed, 3 skipped** exit 1（既有 flaky `test_mobile_api_contract`，见 §六） |

SKIPPED 3 项（未计 PASS）：`test_hardening.py:241` 未设 `XIAOXIAO_PG_URL` ×1；`test_real_agent_smoke.py:73/97` 未设 `XIAOXIAO_REAL_AGENT=1` ×2。

## 六、Flaky 首次失败与基线对照（未以重跑覆盖）

### 1) `tests/integration_tests/test_full_loop.py::test_auto_approved_task_dispatch_is_idempotent`（调度竞态）

- 首次失败保留：`logs/27_full_312.txt`（3.12 全量，`AssertionError: 任务 … 在 15.0s 内没有进入终态，最后状态：running`，1 failed / 580 passed / 3 skipped）。
- 集成分支隔离重复 10 次：**5 通过 / 5 失败**（run 1/3/5/6/10 失败）`logs/30_flake_isolated_integration.txt`。
- PR #12 基线 `5779f15c` 隔离重复 10 次：**2 通过 / 8 失败**（run 1-6、9、10 失败；其中 run 6/9 为 `1 failed, 1 error` 快速失败）`logs/31_flake_isolated_baseline.txt`。
- 重跑：集成 3.12 三次 **3/3 通过**（112 passed, 3 skipped）；全量 3.12 重跑 2 次均同用例失败（`logs/34_full_rerun_312_1/2.txt`）；全量 3.11 重跑 2 次均通过（581 passed, 3 skipped）。
- 结论：**既有调度竞态 flaky，基线同样复现（且更高 8/10），非本次两项修复引入**（组合 diff 未触碰 dispatcher/调度/该测试）。首次失败未覆盖。

### 2) `tests/integration_tests/test_mobile_api_contract.py::test_mobile_api_contract`（SSE 首事件为空）

- 首次失败保留：`logs/27_full_311.txt`（3.11 全量，`AssertionError: SSE 没有收到任何事件`，1 failed / 580 passed / 3 skipped）。
- 集成分支隔离：3.12 3/3 通过、3.11 3/3 通过；基线 `5779f15c` 3.11 隔离 3/3 通过（`logs/32_mobile_contract_baseline.txt`）；3.11 全量重跑 2/2 通过（`logs/35_full_rerun_311_1/2.txt`）。
- 结论：**仅在全量并发负载下偶发**（SSE 订阅/事件到达时序敏感），隔离与基线均不复现，且组合 diff 未触碰 SSE/monitor/mobile 契约接口；判定为既有偶发测试，非本次修复引入，记录为观察项 O2。

## 七、差异与安全审查（§九）

| # | 检查点 | 结论 |
|---|---|---|
| 1 | lockfile 是否引入不必要升级 | **否**：无版本变化，仅新增 observability extra 元数据 + otel 依赖 marker 放宽；默认依赖集合与 PR12 原始锁 diff 0 行 |
| 2 | WS 是否只捕获 `JSONDecodeError` | **是**：`ws.py` `_receive_json_frame` 只 `except json.JSONDecodeError`；单测 `test_websocket_disconnect_is_not_swallowed` / `test_unexpected_exception_is_not_swallowed` 通过 |
| 3 | 首次注册握手安全校验是否保留 | **是**：注册段未改（`websocket.receive_json()` + 令牌校验）；真实 WS 场景 F 首帧非法 JSON → 关闭连接、不可补发 register 绕过、设备未在线/未入库 |
| 4 | `WebSocketDisconnect` 是否仍正常清理设备 | **是**：正常关闭后 `/api/devices` 离线（场景 E + 集成测试）；单测确认不吞 `WebSocketDisconnect` |
| 5 | 非法帧日志是否固定脱敏 | **是**：只输出固定文案「收到非 JSON WebSocket 文本帧，忽略」；场景 H 含 Token 标记的非法帧未在日志出现（O1 见下） |
| 6 | spool 至少一次 + 云端幂等语义 | **保持**：A/B/C/E/F 实测重发/丢 ACK/重启/批量/取消场景 `missing=0`、`duplicate_groups=0`、spool 归零 |
| 7 | 两项修复是否互相影响 | **无**：lockfile 变化与 WS 帧解析/runtime 无关；组合后 WS 场景 D（task.log 落库审计）与 spool 场景（agent.log 经 WS→record_audit→DB）均通过 |
| 8 | 新增测试是否真实覆盖线上路径 | **是**：集成测试为真实 uvicorn 子进程 + 真实 websockets 客户端 + 真实 SQLite；另加了 A–H 真实链路探针与真实 spool 场景 |

**观察项（不阻断）**：

- **O1（既有行为，pre-existing）**：合法 JSON 但未知消息类型的帧仍走 PR #12 原有解析异常路径 `logger.warning("收到无法解析的消息：…（raw[:200]）")`，会回显原始帧前 200 字符（本次探测 `unknown_type_marker_echoed_in_log=true`、`unknown_type_warning_count=20`）。非 JSON 帧本身已脱敏（固定告警）；该 raw 回显行在 PR12 基线即存在，非本次修复引入，建议后续改为只记类型/长度。
- **O2**：`test_mobile_api_contract` 全量并发下偶发「SSE 没有收到任何事件」（首次 3.11 全量失败，隔离 6/6 与基线 3/3 通过，全量重跑 2/2 通过）；既有测试时序敏感，非本次修复引入。
- **O3**：`test_auto_approved_task_dispatch_is_idempotent` 为既有调度竞态 flaky（集成分支 5/10 失败、基线 8/10 失败）；3.12 全量重跑 2 次仍失败该用例，与本次修复无关。
- **O4**：锁文件验证脚本 `py311_all` 行中 `lock_unchanged=false` 是比对基准文件名笔误（已复核实际 `uv.lock` SHA 未变，见 `logs/05_lock_sha_note.txt`）。
- **O5**：`error` 计数：注册首帧非法 JSON 会按预期记录一次「执行器连接异常」traceback（属安全拒绝路径）。

## 八、NOT RUN / SKIPPED

| 项目 | 状态 | 说明 |
|---|---|---|
| Docker 镜像实际 `docker build` | NOT RUN | 本任务只要求核对 frozen install 命令与 Dockerfile 一致；已核对 Dockerfile 第 30/34 行并用等价冻结命令在干净 env 验证 exit 0（层 1/层 2 各 72 包） |
| 真实 LLM / 真实 Agent 场景（`XIAOXIAO_REAL_AGENT=1`） | SKIPPED（×2，未设环境变量） | 不产生费用；Agent 使用受控 stub + 仓库真实执行器 |
| PostgreSQL 后端 | SKIPPED（×1，未设 `XIAOXIAO_PG_URL`） | 本次未启动 PG 容器；PR #12 的 PG 故障注入场景 D 未在本轮重复 |
| 手机 App UI 运行 | NOT RUN | 本次组合未涉移动端变更；契约测试覆盖接口字段 |

## 九、证据索引（`artifacts/pr12-combined-fixes-integration/`）

- `logs/00_preconditions.txt`、`01_cherry_pick.txt`、`cp_*.log`（4 个 cherry-pick 原始输出）
- `logs/02_lock.txt`、`03_install_matrix.txt`、`03_sync_*.txt`（8 个安装用例原始日志）、`03_deps_old/new/diff.txt`、`04_import_and_deps.txt`、`05_lock_sha_note.txt`、`06_env.txt`
- `logs/10_ws_combined_probe.txt`（A–H 探针输出）
- `logs/1A..1F_spool_scenario_*.txt`（spool 场景命令输出 + 退出码）、`logs/16_spool_final_counts.txt`（spool 最终 SQLite 行数）
- `logs/20_ruff_*`、`21_mypy_*`、`22_codespell_*`、`23_pr12_unit_*`、`24_ws_integration_*`、`25_unit_*`、`26_integration_*`、`27_full_*`（3.12/3.11）
- `logs/30_flake_isolated_integration.txt`、`31_flake_isolated_baseline.txt`、`32_mobile_contract_baseline.txt`、`33_rerun_summary.txt`、`33_integration_rerun_1..3.txt`、`34_full_rerun_312_1..2.txt`、`35_full_rerun_311_1..2.txt`
- `scenarios/{A_network_interrupt,B_executor_restart,C_ack_loss,E_bulk_2500,F_cancel_during_logs}/{result.json,executor.log}`（复用 PR #12 原专项脚本的真实故障注入结果）
- `ws_probe/{result.json,cloud.log}`（真实 WebSocket A–H 结果与脱敏服务端日志）
- `scripts/`：`ws_combined_probe.py`、`spool_harness.py`、`spool_scenarios.py`（复跑脚本；测试令牌占位符化）

所有 Token/密钥已脱敏：测试 API/设备令牌在 logs/scenarios/ws_probe 中零命中（脚本内已改为 `<TEST_API_TOKEN>`/`<TEST_DEVICE_TOKEN>` 占位）；仅放入非 JSON 帧的 `PR12_TOKEN_MARKER_9f3a` 在日志中零命中；`UNKNOWN_TYPE_MARKER_7b2c` 仅出现在既有的未知类型告警行（观察 O1）。未修改任何原有验证报告和证据（PR #11/#12/#16/#22 及两个修复分支的既有报告与证据保持不动）。

## 十、合规确认

- 仅修改/提交 `test/pr12-combined-fixes-integration-20261224`；未创建 PR、未合并、未转 Ready、未合并进 PR #12。
- PR #12 生产分支仍 `5779f15c6529b528001ad2227f61e11cf7c5876e`；main 仍 `dce76297ec15a963e943ee26598eb7d37e8e90ed`；`fix/pr12-observability-lockfile-20261224` 仍 `5ac90f8a`；`fix/ws-invalid-json-frame-20261224` 仍 `c2398598`；PR #11 `a2ff482`、PR #16 `289dc754`、PR #22 `8e442cda` 均未变化（收尾 `git ls-remote` 复核）。
- 生产代码改动仅来自 4 个 cherry-pick 提交；本轮新增仅报告与证据。
