# WebSocket 未知消息类型日志脱敏专项修复与验证报告

- 仓库：https://github.com/shixiong-sun/myAgent
- 分支：`fix/ws-unknown-message-log-redaction-20261224`
- 起始 HEAD（初始修复提交，验证前已存在）：`0a77ddf6e8151008b1db2930fc9b140134e932e0`
- 基线：`5779f15c6529b528001ad2227f61e11cf7c5876e`（PR #12 生产 HEAD，验证前后未变）
- 本轮新增提交：
  - 代码补齐：`18f6c27e630281cea2b0b5e60e9ca41a83cc3385`（`fix(ws): redact remaining gateway exception and payload log text`）
  - 测试新增：`ceeb3b0faa3b9181a287b40b55863b3b17d7292d`（`test(ws): cover unknown-message log redaction with unit and real websocket tests`）
  - 报告与证据：本报告所在提交（`docs/reports/WS_UNKNOWN_MESSAGE_LOG_REDACTION_REPORT.md` + `artifacts/ws-unknown-message-log-redaction/`）
- 验证分支最终 HEAD：本报告所在提交（远端与本地一致，见交付输出）
- 时间：2026-12-24 21:43–22:05（Asia/Shanghai）
- 环境：macOS 14.8.9 arm64；Python **3.12.12**（`.venv`）与 **3.11.15**（`.venv311`）；ruff 0.15.5；mypy 1.19.1；真实 uvicorn 子进程 + 真实 `websockets` TCP 客户端 + 真实 SQLite + 真实服务端日志文件。**uv 版本说明（经 ChatGPT 复核修正，见 §十一）**：本机存在两份真实 uv——登录 shell（后台门禁命令环境）用 `/Users/sunchangpeng/.local/bin/uv` = **0.13.8**（`logs/00_preconditions.txt` 记录值），前景 shell 用 `/opt/homebrew/bin/uv` = **0.10.7**（`logs/06_env.txt` 记录值）；两处原始记录均为真，核对日志见 `logs/40_env_uv_versions.txt`
- 最终结论：**PASS WITH OBSERVATIONS**（初始修复有效，且在本分支补齐了同类的其余泄漏路径；单元测试/真实 WebSocket 集成测试/双版本门禁全部通过；存在既有 flaky 与网关外一处同类观察项，均不阻断）

## 一、结论摘要

1. 初始修复 `0a77ddf` 已消除消息循环中 `收到无法解析的消息：%s（%s）` 的 `exc`/`str(raw)[:200]` 泄漏；但审查发现 `ws.py` 仍存在同类泄漏路径（注册握手阶段 `ValidationError`/`JSONDecodeError` 经外层 `logger.exception("执行器连接异常：%s", exc)` 进入日志并回显 `input_value`；外层通用异常与若干 warning 仍打印异常字符串；`agent.cancelled` 告警打印 `payload.get("stopped")` 原值）。已在当前分支（`18f6c27`）全部收口为「固定文案 + 异常类型（+ 不含异常文本的栈帧）」，并新增注册阶段显式拒绝分支（关闭码 4001，不注册设备）。
2. 基线 `5779f15c` 真实复现：未知类型帧与非法注册载荷中的 `UNKNOWN_TYPE_SECRET_TOKEN_9f3a` / `REGISTER_SECRET_MARKER_3d9e` / 原始未知类型字符串 / pydantic `input_value` 全部出现在云端日志；修复后真实云端日志中这些内容**全部零命中**，且仍保留固定告警与异常类型。
3. 真实 uvicorn 子进程 + 真实 TCP WebSocket 客户端（`/ws/executor`）验证：未知类型消息后连接保持（ping/pong 成功）、设备仍在线、`device.heartbeat` 正常、`task.log` 真实落库、正常关闭后设备离线清理执行；非法注册（校验失败/非 JSON）被拒绝且设备不注册、日志不泄漏。
4. 质量门禁与测试：Python 3.12 / 3.11 均通过（详见 §五）；既有 flaky `test_auto_approved_task_dispatch_is_idempotent` 在分支与基线均复现（分支 2/10 失败，基线 5/10 失败），首次失败日志保留、未以重跑覆盖。
5. 未修改 main、PR #12/#11/#16/#22 分支，未创建 PR、未合并；只在指定修复分支提交。

## 二、修复前后源码差异（`logs/02_source_diff.txt`）

相对基线 `5779f15c`（3 个文件，+516/−18）：

| 文件 | 变化 |
|---|---|
| `src/agent/api/routes/ws.py` | +80/−18：新增 `_exc_frames()`（只取栈帧位置）、`_warn_malformed_envelope()`（固定文案 + 异常类型）、`_warn_invalid_registration()`、`_log_gateway_exception()`；消息循环改用 `_warn_malformed_envelope(exc)`；注册握手对 `json.JSONDecodeError` 与 `ValidationError` 显式 `_warn_invalid_registration` + `close(code=4001, reason="注册消息不符合协议")` 拒绝；外层 `except Exception` 改 `_log_gateway_exception(exc)`（不再输出异常字符串/完整 traceback）；`ws.py` 内全部异常文本日志（孤儿清理/重探/落库/落库失败/ACK 失败/下线落库）改为只记 `type(exc).__name__`；`agent.cancelled` 告警不再打印 `payload.get("stopped")` 原值，改记 `stopped_type=...` |
| `tests/unit_tests/test_ws_unknown_message_log_redaction.py` | 新增 6 个单元测试（A–F） |
| `tests/integration_tests/test_ws_unknown_message_log_redaction.py` | 新增 2 个真实 WebSocket 集成测试（未知类型 12 步全流程 + 非法注册拒绝） |

初始修复 `0a77ddf`（已存在，验证时确认）只替换了消息循环中的一行：

```python
logger.warning("收到无法解析的 WebSocket 消息，忽略（错误类型：%s）", type(exc).__name__)
```

审查结论：该修复对「未知消息类型触发 `WsEnvelope.parse` 校验异常」路径有效；但其未覆盖的注册握手异常、外层通用异常文本与 `payload.get("stopped")` 打印属同类泄漏，已在本轮补齐（均为最小必要改动，未触碰业务语义/清理逻辑）。

## 三、修复前泄漏复现（基线 5779f15c，`logs/20_baseline_leak_repro.txt`、`logs/20_baseline_cloud.log`）

在 `git archive 5779f15c` 的隔离副本上起真实 uvicorn 子进程 + 真实 WS 客户端复现：

```json
{"scenario":"baseline_5779f15c_leak_repro","registered":true,"log_has_old_warning":true,
 "log_leaks_unknown_type":true,"log_leaks_payload_secret":true,
 "log_leaks_register_secret":true,"log_has_pydantic_input_value":true}
```

基线日志摘录（节选）：
- `Value error, 未知的 WebSocket 消息类型：agent.UNKNOWN_SECRET_TYPE_7c1d [type=value_error, input_value='agent.UNKNOWN_SECRET_TYPE_7c1d', ...]`
- `…（{'type': 'agent.UNKNOWN_SECRET_TYPE_7c1d', 'payload': {'note': 'UNKNOWN_TYPE_SECRET_TOKEN_9f3a'}}）`
- 注册校验失败：`Input should be a valid list [type=list_type, input_value='REGISTER_SECRET_MARKER_3d9e', ...]`

## 四、新增测试与真实 WebSocket 集成证据

### 1) 单元测试（`tests/unit_tests/test_ws_unknown_message_log_redaction.py`，6 passed）

| 用例 | 覆盖要求 | 断言要点 |
|---|---|---|
| `test_unknown_type_validation_error_log_redacted` | A/B/C/D | 真实 `ValidationError`（其 `str(exc)` 先断言确实含 `UNKNOWN_TYPE_SECRET_TOKEN_9f3a`）调用 `_warn_malformed_envelope` → caplog 含「收到无法解析的 WebSocket 消息，忽略（错误类型：ValidationError）」，不含 marker、不含 `input_value`/`payload`/无法解析详情 |
| `test_payload_validation_error_marker_not_logged` | B/C | `WsEnvelope` payload 类型错误（含 marker）→ 只记类型，不记 marker/`input_value` |
| `test_exception_message_text_not_logged` | 异常文本 | `RuntimeError("boom <marker>")` → 只记 `RuntimeError`，不含 `boom`/marker |
| `test_invalid_registration_warning_redacts_input` | 注册路径 | `DeviceRegisterPayload` 校验失败（含 marker）→ 固定文案「注册消息不符合协议，拒绝连接（错误类型：ValidationError）」，无 marker/`input_value` |
| `test_gateway_normal_disconnect_still_cleans_up` | E | 用 `AsyncMock` WebSocket 驱动真实 `executor_gateway`：`WebSocketDisconnect` → 日志「执行器断开」、不进入异常分支、注册表注销、`set_device_offline` 调用 |
| `test_gateway_unexpected_exception_redacted_and_cleans_up` | F | 非预期 `RuntimeError("UNEXPECTED_EXCEPTION_SECRET_TOKEN_5c7e")` → 日志「执行器连接异常（错误类型：RuntimeError）」，不含异常文本/`RuntimeError:`，注册表注销、下线落库仍执行 |

### 2) 真实 WebSocket 集成测试（`tests/integration_tests/test_ws_unknown_message_log_redaction.py`，2 passed；`logs/14_new_integration_312/311.txt`）

测试用真实 uvicorn 子进程（`real_process_helpers.start_uvicorn`）+ 真实 `websockets` TCP 客户端 + 真实 `/ws/executor` + 真实 SQLite + 真实 `cloud.log`：

**用例 1（12 步全流程）**：1 启动真实云端 → 2 发送合法 `device.register` → 3 收到 `device.registered` → 4 发送合法 JSON、不存在类型 `agent.UNKNOWN_SECRET_TYPE_7c1d` → 5 payload 含 `UNKNOWN_TYPE_SECRET_TOKEN_9f3a` 与 `PAYLOAD_SECRET_MARKER_b2e8` → 6 等待处理 → 7 ping/pong 成功（连接未断，且设备仍在线）→ 8 合法 `device.heartbeat`（再次 ping/pong + 在线）→ 9 合法 `task.log` → 10 SQLite `execution_logs` 实查该行存在 → 11 正常 `ws.close()` → 12 轮询 `/api/devices` 确认设备离线清理执行。对完整 `cloud.log` 断言：固定告警「收到无法解析的 WebSocket 消息，忽略（错误类型：ValidationError）」与「执行器断开」存在；`UNKNOWN_TYPE_SECRET_TOKEN_9f3a`、`PAYLOAD_SECRET_MARKER_b2e8`、原始未知类型字符串、`"payload"`、`input_value`、`ValidationError:`、`errors.pydantic.dev`、`执行器连接异常` **全部不存在**。

**用例 2（非法注册拒绝）**：① 合法 JSON 但注册 payload 非法（`capabilities="REGISTER_SECRET_MARKER_3d9e"`）→ 服务端关闭连接、设备未注册、`devices_online=0`、日志含「注册消息不符合协议，拒绝连接（错误类型：ValidationError）」且无 marker/`input_value`；② 首帧非 JSON 文本且含 marker → 同样被拒绝（`错误类型：JSONDecodeError`），日志无原始帧/marker。

**修复后真实云端日志证据**（`logs/22_fixed_cloud_unknown_type.log`、`logs/24_fixed_cloud_invalid_registration.log`）：
- 敏感标记/`input_value`/`errors.pydantic.dev` 命中数：**0 / 0**（`logs/25_sensitive_marker_grep.txt`）；
- 保留的告警：`收到无法解析的 WebSocket 消息，忽略（错误类型：ValidationError）`、`注册消息不符合协议，拒绝连接（错误类型：ValidationError）`、`注册消息不符合协议，拒绝连接（错误类型：JSONDecodeError）`、`执行器断开：…`。

## 五、Python 3.11 / 3.12 质量门禁与测试数量

所有命令均记录原始输出与退出码（`logs/10_*` ~ `logs/18_*`，首次失败另存 `*_first_fail.txt`）。

| 命令 | Python 3.12 | Python 3.11 |
|---|---|---|
| `ruff check .` | PASS exit 0（`All checks passed!`）`logs/10_ruff_312.txt` | PASS exit 0 `logs/10_ruff_311.txt` |
| `mypy --strict src/` | PASS exit 0（108 source files）`logs/11_mypy_312.txt` | PASS exit 0（108 files）`logs/11_mypy_311.txt` |
| `uvx codespell --ignore-words=.codespellignore README.md src/ tests/` | PASS exit 0 `logs/12_codespell_312.txt` | PASS exit 0 `logs/12_codespell_311.txt` |
| 新增单元测试 `pytest tests/unit_tests/test_ws_unknown_message_log_redaction.py -q` | **6 passed** `logs/13_new_unit_312.txt` | **6 passed** `logs/13_new_unit_311.txt` |
| 新增真实 WS 集成测试 `pytest tests/integration_tests/test_ws_unknown_message_log_redaction.py -q` | **2 passed** `logs/14_new_integration_312.txt` | **2 passed** `logs/14_new_integration_311.txt` |
| 原有相关单测（`test_api_telemetry.py`、`test_agent_log_persistence.py`、`test_event_store.py`、`test_log_spool.py`） | **24 passed** `logs/15_related_unit_312.txt` | **24 passed** `logs/15_related_unit_311.txt` |
| 全部单元测试 `pytest tests/unit_tests -q` | **470 passed** `logs/16_unit_312.txt` | **470 passed** `logs/16_unit_311.txt` |
| 全部集成测试 `pytest tests/integration_tests -q -rs` | **112 passed, 3 skipped** exit 0 `logs/17_integration_312.txt` | 首次 **1 failed, 111 passed, 3 skipped**（既有 flaky，`17_integration_311_first_fail.txt`）；最终次同结果（`17_integration_311.txt`） |
| 全量 `pytest tests -q` | **1 failed, 581 passed, 3 skipped**（既有 flaky，`logs/18_full_312.txt` / `18_full_312_fail.txt`；重跑 2 次同 flaky 失败） | 首次 1 failed, 581 passed, 3 skipped（flaky，`18_full_311_first_fail.txt`）；最终次 **582 passed, 3 skipped** exit 0（`18_full_311.txt`；重跑 2 次均通过） |

- **首次失败记录**：
  - `ruff check .` 首次失败（`logs/10_ruff_312_first_fail.txt`、`10_ruff_311_first_fail.txt`）：新增集成测试中 `import pytest` 未使用（F401，exit 1）→ 已删除该导入，代码其余未改，重跑两版本 `All checks passed!`。
  - 3.11 集成与全量首次失败、3.12 全量最终次失败均为既有 flaky（见 §六）。
- SKIPPED 3 项（未计 PASS）：`test_hardening.py:241` 未设 `XIAOXIAO_PG_URL` ×1；`test_real_agent_smoke.py:73/97` 未设 `XIAOXIAO_REAL_AGENT=1` ×2。

## 六、Flaky 首次失败与基线对照

唯一 flaky：`tests/integration_tests/test_full_loop.py::test_auto_approved_task_dispatch_is_idempotent`（失败形态：`AssertionError: 任务 … 在 15.0s 内没有进入终态，最后状态：running`，日志含「抢占失败（已被其它调度路径接管）」——既有调度竞态，本次 diff 仅改 `ws.py` 日志与新增测试，未触碰调度器/该测试）。

| 项 | 当前分支 | 基线 `5779f15c`（`git archive` 隔离副本） |
|---|---|---|
| 该用例隔离重复 10 次 | **8 通过 / 2 失败**（run 5、9 失败）`logs/30_flake_isolated_branch.txt` | **5 通过 / 5 失败**（run 2、3、7、8、10 失败）`logs/31_flake_isolated_baseline.txt` |
| 集成重跑 3 次（3.12） | 1 次同用例失败、2 次通过（112 passed, 3 skipped）`logs/33_rerun_summary.txt`、`33_integration_rerun_*.txt` | — |
| 全量重跑 2 次 | 3.12：2/2 同用例失败（581 passed, 3 skipped，`logs/34_full_rerun_312_*.txt`）；3.11：2/2 通过（582 passed, 3 skipped，`logs/35_full_rerun_311_*.txt`） | — |

结论：**既有 flaky，基线复现且失败率更高（5/10 vs 2/10）**，非本次修复引入；首次失败全部保留，未以重跑成功覆盖。

## 七、其他日志路径审查（§三.4）

全量搜索 `src/` 中 WebSocket 相关日志路径（`logs/21_log_audit.txt`）：

1. `src/agent/api/routes/ws.py`：所有 `logger.*` 均不再打印原始帧、`ValidationError` 完整字符串、异常对象字符串或任意 `payload` 原值（异常日志统一 `type(exc).__name__`，仅异常栈帧位置用 `_exc_frames`）。`logger.debug("未处理的执行器消息：%s", message_type)` 只打已验证枚举值；`设备 %s 令牌错误` 只打 device_id（安全审计用途）。
2. **观察 O1（网关外，同类，未修改）**：`src/agent/executor/client.py:186` 执行器客户端仍有 `logger.warning("收到无法解析的消息：%s", str(raw)[:200])`，会将云端下发的无法解析消息前 200 字符写入 Mac 侧执行器日志。属执行器侧日志，不是云端 WS 网关；按「不无边界扩大改动」记录位置与影响范围，建议后续单独修复（同 PR #16/#12 验证中已列为类似观察）。
3. **观察 O2（既有设计）**：`ws.py` 的 `task.error` 分支 `logger.error("执行器报错 task=%s seq=%s：%s", task_id, err_seq, error)` 会记录执行器上报的错误文本（面向运维的显式错误上报，属功能语义；若错误文本含敏感内容可另行脱敏/截断）。
4. 观察 O3：`tests/integration_tests` 中 `test_mobile_api_contract` 这类 SSE 时序敏感测试在历史验证中偶发失败（本分支两版本集成运行未触发；仅记录，非本次相关）。

## 八、NOT RUN / SKIPPED

- NOT RUN：真实 LLM/真实执行器全天候部署验证、Docker 构建/生产部署（本次为网关日志脱敏专项，未构建镜像/未部署）；`claude`/`codex` 真实 Agent 未运行。
- SKIPPED：`XIAOXIAO_PG_URL`×1、`XIAOXIAO_REAL_AGENT`×2（见 §五，未计 PASS）。
- 未执行任何修改 PR 状态、创建 PR、合并操作。

## 九、证据索引（`artifacts/ws-unknown-message-log-redaction/`，共 55 个文件）

- `logs/00_preconditions.txt`（分支/HEAD/基线/各生产与 PR 分支远端 SHA/环境）
- `logs/02_source_diff.txt`（初始修复与本轮代码差异、相对基线完整 diff）
- `logs/10_ruff_{312,311}.txt`、`10_ruff_{312,311}_first_fail.txt`
- `logs/11_mypy_{312,311}.txt`、`logs/12_codespell_{312,311}.txt`
- `logs/13_new_unit_{312,311}.txt`、`14_new_integration_{312,311}.txt`、`15_related_unit_{312,311}.txt`、`16_unit_{312,311}.txt`、`17_integration_{312,311}.txt`、`17_integration_311_first_fail.txt`、`18_full_{312,311}.txt`、`18_full_312_fail.txt`、`18_full_311_first_fail.txt`
- `logs/20_baseline_leak_repro.txt`、`20_baseline_cloud.log`（修复前基线泄漏复现）
- `logs/21_log_audit.txt`（ws.py 与全仓日志路径审计）
- `logs/22_fixed_cloud_unknown_type.log`、`24_fixed_cloud_invalid_registration.log`（修复后真实云端日志）、`23_fixed_integration_capture.txt`
- `logs/25_sensitive_marker_grep.txt`（敏感标记检索结果）
- `logs/20_baseline_cloud.log`（基线复现日志）、`logs/22_fixed_cloud_unknown_type.log` / `24_fixed_cloud_invalid_registration.log`（修复后真实云端日志）
- `logs/30_flake_isolated_branch.txt`、`31_flake_isolated_baseline.txt`、`33_rerun_summary.txt`、`33_integration_rerun_{1,2,3}.txt`、`34_full_rerun_312_{1,2}.txt`、`35_full_rerun_311_{1,2}.txt`
- `logs/06_env.txt`、`logs/26_final_git_state.txt`（提交前最终 Git 状态与 diff 统计）
- `logs/40_env_uv_versions.txt`（uv 双版本核对）、`logs/03_round2_test_diff.txt`（复核轮测试改动 diff）
- `logs/41_round2_new_integration_312.txt`、`42_round2_new_integration_311.txt`、`43_round2_new_unit_312.txt`、`44_round2_new_unit_311.txt`、`45_round2_ruff_312.txt`、`46_round2_ruff_311.txt`、`47_round2_close_code_observed.txt`（复核轮原始日志）
- `scripts/round2_close_code_probe.py`（非法注册 close code=4001 真实探针）
- `scripts/baseline_leak_repro.py`（基线泄漏复现脚本，可复跑）

无 `.pyc`/`__pycache__` 进入证据目录；日志中无真实 Token/凭据（伪造标记仅出现在基线泄漏复现证据与源码 diff 的测试常量中，修复后真实云端日志标记命中数 0）。

## 十、提交与合规

- 仅提交/修改分支 `fix/ws-unknown-message-log-redaction-20261224`。
- 提交链：`0a77ddf`（既有初始修复）→ `18f6c27`（ws.py 收口）→ `ceeb3b0`（单元+真实 WS 集成测试）→ 本报告与证据提交。
- 未修改 main（`dce76297`）；PR #12 生产分支（`5779f15c`）、PR #11（`a2ff482`）、PR #16（`289dc754`）、PR #22（`8e442cda`）均未变化；未删除/覆盖任何既有报告与证据（本分支无既有报告目录，未触碰其他分支证据）；未创建 PR、未合并、未修改 PR 状态。


## 十一、ChatGPT 独立复核修复与复验（第二轮，2026-12-24 22:05）

本次仅处理 ChatGPT 复核指出的两项问题；未改动 `src/` 生产代码（`src/agent/executor/client.py:186` 按指示留作后续独立修复；`task.error` 功能语义不变，维持观察项 O2）。

### 1) 非法注册集成测试断言修复

- 文件：`tests/integration_tests/test_ws_unknown_message_log_redaction.py`（diff 见 `logs/03_round2_test_diff.txt`）。
- 原问题：`attempt()` 用 `except Exception: return True`，会把接收超时（`asyncio.TimeoutError`）或任意异常当成「服务端已关闭连接」。
- 修改：改为 `expect_server_close(frame, label) -> int`：
  - 只接受 `websockets.exceptions.ConnectionClosed`，且要求 `exc.rcvd is not None`（服务端确实发送了 close 帧）；
  - 断言 `rcvd.code == 4001`（不符即失败并打印实际 code）；
  - `asyncio.TimeoutError` → 明确 `AssertionError("服务端未在 8s 内关闭连接（超时不是预期关闭）")`；
  - 收到任何数据帧 → `AssertionError("预期服务端以 4001 关闭连接，却收到数据帧…")`。
- 保留原有两种非法注册场景：非法注册 payload（`capabilities=REGISTER_SECRET_MARKER_3d9e`，ValidationError）与首帧非 JSON 文本（含 marker，JSONDecodeError），并分别断言 close code 为 `4001`。
- **真实 close code 观测**（独立探针 `scripts/round2_close_code_probe.py`，`logs/47_round2_close_code_observed.txt`）：
  - `invalid_payload_validation_error`: `ConnectionClosedError, rcvd_present=true, close_code=4001, close_reason="注册消息不符合协议"`
  - `invalid_json_first_frame`: `ConnectionClosedError, rcvd_present=true, close_code=4001, close_reason="注册消息不符合协议"`
  - `both_are_close_code_4001: true`

### 2) 报告与证据 uv 版本统一

- 核对结论：`logs/00_preconditions.txt` 的 `uv 0.13.8 (3d97a6aad…apple-darwin)` 与 `logs/06_env.txt` 的 `uv 0.10.7 (Homebrew 2026-02-27)` 均为真实记录，差异来自 PATH：后台登录 shell 解析到 `/Users/sunchangpeng/.local/bin/uv`（0.13.8），前景/门禁 shell 解析到 `/opt/homebrew/bin/uv`（0.10.7）。核对与 `which -a uv` 输出保存于 `logs/40_env_uv_versions.txt`。
- 已把报告环境段修正为同时列明两份真实 uv 及对应记录文件（不再只写单一版本，也未改写任何原始日志）；`00_preconditions.txt`、`06_env.txt` 保持原样未覆盖。

### 3) 复核轮验证结果（未改动源码，仅测试断言与文档/证据）

| 命令 | Python 3.12 | Python 3.11 |
|---|---|---|
| 新增真实 WS 集成测试 `pytest tests/integration_tests/test_ws_unknown_message_log_redaction.py -q` | **2 passed** exit 0 `logs/41_round2_new_integration_312.txt` | **2 passed** exit 0 `logs/42_round2_new_integration_311.txt` |
| 新增单元测试 `pytest tests/unit_tests/test_ws_unknown_message_log_redaction.py -q` | **6 passed** exit 0 `logs/43_round2_new_unit_312.txt` | **6 passed** exit 0 `logs/44_round2_new_unit_311.txt` |
| `ruff check .` | PASS（`All checks passed!`）`logs/45_round2_ruff_312.txt` | PASS `logs/46_round2_ruff_311.txt` |

- 本轮所有命令首次运行即通过，无新增失败；上一轮首次失败日志（`10_ruff_*_first_fail.txt`、`17_integration_311_first_fail.txt`、`18_full_311_first_fail.txt`、`18_full_312_fail.txt`）原样保留未被覆盖。
- 未修改 main、PR #12 生产分支、PR #11/#16/#22；未创建 PR、未合并、未改任何 PR 状态；未处理 `src/agent/executor/client.py:186`。
