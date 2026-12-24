# WebSocket 非 JSON 帧修复独立验证报告

- 仓库：https://github.com/shixiong-sun/myAgent
- 验证分支：`fix/ws-invalid-json-frame-20261224`
- 验证前 HEAD：`0fdcf490a5e22377070e33ecd76fcb2aa0577de1`（= 远端分支 HEAD，验证期间未变化）
- 基线：`5779f15c6529b528001ad2227f61e11cf7c5876e`（PR #12 分支；用 `git archive` 复制到隔离目录复现，未改动原分支）
- 验证后分支 HEAD（含本报告与新增测试）：本报告所在提交（其父提交为 `bcf3206`，再前为 `0fdcf49`、`a613962`）
- 时间：2026-12-24 20:30–20:55（Asia/Shanghai）
- 环境：macOS 14.8.9 arm64（真实 Mac）；Python 3.12.12；uv 0.10.7；pytest 9.0.3；websockets 16.0；fastapi 0.165.0；uvicorn 0.41.0；ruff 0.15.5；mypy 1.19.1
- 最终结论：**PASS**

## 一、修复代码审查（两个既有提交）

- `a613962` `fix(ws): ignore malformed JSON frames without dropping device connection`：`src/agent/api/routes/ws.py` 新增 `_receive_json_frame()`，仅捕获 `json.JSONDecodeError`，记录固定告警文案「收到非 JSON WebSocket 文本帧，忽略」（**不含原始帧内容**），返回 `None`；消息循环 `raw = await _receive_json_frame(websocket); if raw is None: continue`。
  - `WebSocketDisconnect` 与其它异常不捕获，仍走外层 `except WebSocketDisconnect / except Exception` 清理逻辑。
  - 首次注册握手仍使用 `asyncio.wait_for(websocket.receive_json(), timeout=REGISTER_TIMEOUT_SECONDS)`，**未改动**：首帧非法 JSON 抛 JSONDecodeError → 外层异常分支 → 连接结束、不注册设备。
- `0fdcf49` `test(ws): cover malformed JSON frame handling`：`tests/unit_tests/test_ws_invalid_json_frame.py` 覆盖「非法 JSON 被忽略」与「合法 JSON 原样返回」。

代码行为符合要求；本轮在其基础上补充了**真实 WebSocket 路由集成测试**与 3 条单元边界断言（见下）。

## 二、本轮新增测试（已提交到同一分支）

1. `tests/integration_tests/test_ws_malformed_json_frames.py`（真实 WebSocket 路由集成，非纯函数替身）
   - 启动**真实 uvicorn 子进程**（TCP 监听，真实 `/ws/executor` 路由）+ **真实 websockets 客户端**：
     连接 → 发送合法 `device.register` → 收到 `device.registered` → 发送非 JSON 文本帧 → ping/pong 确认连接未断 → 发送合法 JSON 但未知类型的协议错误帧（原有隔离逻辑）→ 发送合法 `device.heartbeat` → ping/pong + HTTP `/api/devices` 确认设备仍在线（`devices_online == 1`）→ 发送合法 `task.log` 并**实查 SQLite `execution_logs` 落库**（证明消息循环继续工作）→ 正常 `ws.close()` → HTTP 确认设备转为离线（清理逻辑仍执行）；同时断言服务端日志含「收到非 JSON WebSocket 文本帧，忽略」「执行器断开」，且无「执行器连接异常」。
   - 第二个用例 `test_invalid_json_as_first_register_frame_cannot_bypass_registration`：首帧（注册握手阶段）发送非法 JSON → 服务端关闭连接（客户端收帧失败）；再紧跟一条合法 `device.register` 也不得在同一连接补注册；HTTP `/api/devices` 无该设备、`/health.devices_online == 0`、服务端日志为「执行器连接异常」。**首次注册安全校验未被绕过。**
2. `tests/unit_tests/test_ws_invalid_json_frame.py` 追加 3 条（原 2 条保留）：
   - `test_invalid_json_warning_does_not_echo_raw_frame`：告警日志只含固定文案，不含非法帧原始内容（`SECRET_RAW_PAYLOAD_TOKEN_123` 不出现）。
   - `test_websocket_disconnect_is_not_swallowed`：`WebSocketDisconnect` 继续上抛。
   - `test_unexpected_exception_is_not_swallowed`：`RuntimeError` 等其它异常不被吞掉。

## 三、修复前 / 修复后对照（最核心证据）

| 场景 | 基线 `5779f15c`（`git archive` 隔离副本 + 本轮新测试） | 修复后 `0fdcf49`+新增测试 |
|---|---|---|
| 真实 WS：注册后收到非 JSON 帧 | **FAIL**：`websockets.exceptions.ConnectionClosedError: no close frame received or sent`（设备连接被服务端异常断开）——`logs/02_baseline_ws_integration.txt` | **PASS**：连接存活、心跳成功、设备在线、`task.log` 落库、正常关闭后离线 —— `logs/04_new_ws_integration.txt`、`logs/12_new_ws_integration_final.txt` |
| 单元测试（`_receive_json_frame`） | **ERROR**：`ImportError: cannot import name '_receive_json_frame'`（collection error, exit=2）——`logs/01_baseline_unit_test.txt` | **PASS**：5 passed —— `logs/11_new_unit_test_final.txt` |
| 首帧非法 JSON 注册绕过测试 | PASS（基线同样关闭连接，不注册设备）——`logs/02_baseline_ws_integration.txt`（1 failed, 1 passed） | **PASS**（行为保持不变）——`logs/12_new_ws_integration_final.txt`（2 passed） |

结论回答：① 修复前**能复现**设备 WS 被断开；② 修复后采用新的真实 WS 路由测试验证连接**保持**；③ 非法帧之后合法 `device.heartbeat` 正常处理（ping/pong 存活 + 设备在线 + 后续 `task.log` 落库）；④ 首次注册安全校验保持不变（首帧非法 JSON 仍拒绝且不注册）。

## 四、验证命令、退出码与结果（全部原始日志在 `artifacts/ws-invalid-json-frame-fix/logs/`）

### 最终有效运行（HEAD = `0fdcf49` + 本分支新增测试提交 `bcf3206`）

| 命令 | 退出码 | 结果 | 日志 |
|---|---|---|---|
| `pytest tests/unit_tests/test_ws_invalid_json_frame.py -q` | 0 | **5 passed** | `11_new_unit_test_final.txt` |
| `pytest tests/integration_tests/test_ws_malformed_json_frames.py -q` | 0 | **2 passed** | `12_new_ws_integration_final.txt` |
| `ruff check .` | 0 | `All checks passed!` | `13_ruff_final.txt` |
| `mypy --strict src/` | 0 | `Success: no issues found in 108 source files` | `14_mypy_final.txt` |
| `uvx codespell --ignore-words=.codespellignore README.md src/ tests/` | 0 | 无输出 | `15_codespell_final.txt` |
| `pytest tests/unit_tests -q` | 0 | **469 passed** | `16_unit_tests_final.txt` |
| `pytest tests/integration_tests -q -rs`（最终次） | **1** | **1 failed, 111 passed, 3 skipped**（既有 flaky，见 §五） | `17_integration_tests_final.txt` |
| `pytest tests -q`（最终次） | 0 | **581 passed, 3 skipped** | `18_full_suite_final.txt` |

### 首次门禁运行（扩展单元测试之前；保留供审计）

| 命令 | 退出码 | 结果 | 日志 |
|---|---|---|---|
| `pytest tests/unit_tests/test_ws_invalid_json_frame.py -q` | 0 | 2 passed | `03_new_unit_test.txt` |
| `pytest tests/integration_tests/test_ws_malformed_json_frames.py -q` | 0 | 2 passed | `04_new_ws_integration.txt` |
| `ruff check .` | 0 | `All checks passed!` | `05_ruff.txt` |
| `mypy --strict src/` | 0 | `Success: no issues found in 108 source files` | `06_mypy.txt` |
| `uvx codespell ...` | 0 | 无输出 | `07_codespell.txt` |
| `pytest tests/unit_tests -q` | 0 | 466 passed | `08_unit_tests.txt` |
| `pytest tests/integration_tests -q -rs`（首次） | **1** | **1 failed, 111 passed, 3 skipped** | `09_integration_tests.txt` |
| `pytest tests -q`（首次） | **1** | **1 failed, 577 passed, 3 skipped** | `10_full_suite.txt` |

SKIPPED 3 项（未计 PASS）：`test_hardening.py:241` 未设 `XIAOXIAO_PG_URL` ×1；`test_real_agent_smoke.py:73/97` 未设 `XIAOXIAO_REAL_AGENT=1` ×2。

## 五、Flaky 归因（保留首次失败，不以重跑覆盖）

唯一失败用例：`tests/integration_tests/test_full_loop.py::test_auto_approved_task_dispatch_is_idempotent`
（失败详情：`assert detail.json()["status"] in {"running","verifying","succeeded"}` 或 `AssertionError: 任务 … 在 15.0s 内没有进入终态，最后状态：running`；日志同时出现 `任务 … 抢占失败（已被其它调度路径接管）`、`收到无人等待的结果`。属既有调度竞态 flaky，与本修复的 WS 帧解析无关，修复未触碰调度器/测试契约。）

| 验证项 | 当前分支（`fix/ws-invalid-json-frame-20261224`） | 基线 `5779f15c` |
|---|---|---|
| 该用例隔离重复 10 次 | **7 通过 / 3 失败**（run 4、6、7 失败，~16s 超时）`logs/20_flake_isolated_fix_branch.txt` | **6 通过 / 4 失败**（run 3 快速失败 `1 failed, 1 error`、run 4/8/9 失败）`logs/21_flake_isolated_baseline.txt` |
| `pytest tests/integration_tests -q` 重跑 3 次 | 第 1/2 次同用例失败（1 failed, 111 passed, 3 skipped），第 3 次全通过（112 passed, 3 skipped）`logs/22_integration_rerun_1..3.txt`、`22_rerun_summary.txt` | — |
| `pytest tests -q` 重跑 2 次 | 2/2 全通过（各 581 passed, 3 skipped）`logs/23_full_rerun_1..2.txt` | — |

结论：**存在既有 flaky（非本次修复引入）**；基线同样复现（4/10 失败），当前分支（3/10 失败）为同一用例同一根因。首次失败日志完整保留（`09`、`10`、`17`），未以重跑成功抹掉。

## 六、未执行项目（NOT RUN）

| 项目 | 状态 | 原因 |
|---|---|---|
| PostgreSQL 后端集成（`XIAOXIAO_PG_URL`） | NOT RUN（跳过 ×1） | 未提供外部 PG 实例；本次修复仅涉及 WS 帧解析，不触碰 DB 兼容层 |
| 真实 Agent 冒烟（`XIAOXIAO_REAL_AGENT=1`） | NOT RUN（跳过 ×2） | 需要真实 LLM 联网/花钱，默认关闭 |
| Docker / 生产部署验证 | NOT RUN | 本次仅 WS 路由与测试改动，未构建镜像/部署（Dockerfile 未改） |
| `uv.lock` 更新 | NOT RUN（未提交） | 验证期间环境工具意外改写工作区 `uv.lock`（未提交，已 `git checkout` 还原）；锁文件问题已在独立分支 `fix/pr12-observability-lockfile-20261224` 处理，不属本任务范围 |

## 七、问题与观察

- **本次修复引入的问题**：未发现。
- **原有问题（既有 flaky）**：`test_auto_approved_task_dispatch_is_idempotent`，基线 4/10 失败，见 §五。
- **环境限制 / 观察**：
  - 验证用 `uv sync --frozen` 环境（uv 0.10.7）下工作区 `uv.lock` 曾被工具意外改写（未产出任何业务影响，未提交，已还原）。
  - 基线复现方式：`git archive 5779f15c` 到隔离目录 + 复制本轮新测试运行（未修改任何原分支，包括 PR #12 分支）。
  - 合规检查：本任务只在 `fix/ws-invalid-json-frame-20261224` 上提交；未动 main、PR #11 原分支、PR #12 原分支（仍 `5779f15c`）、PR #16 原分支（`289dc754`）、PR #22 原分支（`8e442cda`）；未创建 PR、未合并。

## 八、最终 HEAD / 报告 / 证据路径

- 远端分支 `fix/ws-invalid-json-frame-20261224` 最终 HEAD：本报告所在提交（提交链：`a613962` 修复 → `0fdcf49` 原单测 → `bcf3206` 真实 WS 回归测试与本轮单测补充 → 本报告与证据提交）
- 报告路径：`docs/reports/WS_INVALID_JSON_FRAME_FIX_REPORT.md`（本文件）
- 证据目录：`artifacts/ws-invalid-json-frame-fix/logs/`（完整命令输出、退出码、首次失败与重跑、基线对照，全部原始保留）
