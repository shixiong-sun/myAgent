# ExecutorClient WebSocket URL 日志凭据泄漏修复与验证报告

- 仓库：https://github.com/shixiong-sun/myAgent
- 分支：`fix/executor-client-url-log-redaction-20261224`
- 基线：`8c09ef99693135a47091970aa8bef7388da7d103`（分支起始 HEAD 已核对等于基线，工作区干净；基线分支 `fix/executor-client-nonutf8-frame-handling-20261224` 远端 = 该 SHA）
- 本轮新增提交：
  - 源码修复：`src/agent/executor/client.py`（`fix(executor): redact websocket URL credentials from logs`）
  - 测试：`tests/unit_tests/test_executor_client_url_log_redaction.py`、`tests/integration_tests/test_executor_client_url_log_redaction.py`（`test(executor): cover websocket URL log redaction`）
  - 报告与证据：本报告所在提交（`docs/reports/EXECUTOR_CLIENT_URL_LOG_REDACTION_REPORT.md` + `artifacts/executor-client-url-log-redaction/`）
- 最终远端 HEAD：本报告所在提交（本地与远端一致）
- 时间：2026-12-24 23:03–23:25（Asia/Shanghai）
- 环境：macOS 14.8.9 arm64；Python **3.12.12**（`.venv`）与 **3.11.15**（`.venv311`）；ruff 0.15.5；mypy 1.19.1；uv（前景 `/opt/homebrew/bin/uv` 0.10.7；登录 shell `/Users/sunchangpeng/.local/bin/uv` 0.13.8，`logs/00_preconditions.txt` 记录）；真实本地 TCP WebSocket 服务端（`websockets.serve` 16.0）+ 真实 `ExecutorClient`；GitHub SSH 22 超时，远端核对/推送经既有 Clash 代理（127.0.0.1:7897）走 HTTPS 完成
- 最终结论：**PASS WITH OBSERVATIONS**（URL 日志与连接失败日志凭据零泄漏、真实连接未受影响、双版本门禁通过；仅存既有 flaky、websockets 拒绝 fragment 导致的「带 fragment URL 真实成功建连」NOT RUN，以及连接失败日志中 OSError 系统描述的地址信息为已审查安全内容）

## 一、修复内容（`logs/03_source_diff.txt`）

改动仅 `src/agent/executor/client.py`（+75/−2），新增两个纯函数并把两处日志改用它们；`self.url`、`ws_connect(self.url, …)`、注册/心跳/消息处理/重连退避/`task.error` 等业务行为零改动。

### 1) `_redact_websocket_url_for_log(url: str) -> str`

策略（`logs/20_audit_url_path_and_loggers.txt`）：
- 仅接受 `ws` / `wss` scheme（大小写归一为小写）；其他 scheme、空串、空白、解析失败、缺 hostname、端口越界/非法（`.port` 抛 `ValueError`）、hostname 含控制字符/空白/引号/反引号/`<`/`>`/`@`/`?` 等可疑字符 → 统一返回固定占位符 **`<invalid-websocket-url>`**，绝不回显原始输入或解析异常详情。
- 保留：scheme、hostname（IPv6 加 `[...]` 方括号；`urlsplit().hostname` 正确拆分）、端口（如有）、path。
- 移除：username/password（含 URL 编码形式，如 `URL%5FUSER%5FSECRET_31a7:URL%5FPASS%5FSECRET_42b8@`——通过从 `hostname`/`port` 重建 netloc 实现，彻底丢弃 userinfo，不依赖参数名黑名单）、**整个 query string**（不尝试识别 `token`/`access_token`/`api_key`/`signature`/`auth`/`secret`，直接删除整个 `?…`）、**整个 fragment**（`#…`）。
- path 审查：仓库内 `settings.executor_ws_url` 默认 `ws://{host}:{port}/ws/executor`；`executor_url` 由部署者配置为服务地址；代码/文档/示例路径均为固定 `/ws/executor`（反向代理可能加 `/xiaoxiao` 前缀），不存在把凭据放入 path 的机制。因此 path 保留以维持运维定位价值，但对控制字符/空白做 `%XX` 百分号转义防日志注入/换行注入。
- 使用范围：**仅用于日志**（`_connect_once` 的「正在连接云端」INFO 行）。真实连接 `ws_connect(self.url, …)` 仍使用原始未修改的 `self.url`。

### 2) `_describe_connection_error_for_log(exc: BaseException) -> str`

原 `run_forever` 失败日志 `logger.warning("连接云端失败（%s），%d 秒后重试", exc, backoff)` 直接打印 `str(exc)`。websockets 的 `InvalidURI` 异常字符串包含完整带凭据 URL（本次验证实际复现：`InvalidURI` 的 `str(exc)` 含 `URL_USER_SECRET_31a7`、query 与 fragment 标记），`InvalidStatus` 的响应对象也可能带敏感头部。修复为：
- 默认只输出**异常类型名**（如 `InvalidURI` / `InvalidHandshake` / `TimeoutError` / `ConnectionClosedError`）；
- 仅补充经过审查、不含凭据的结构化字段：`OSError` 的 `errno` 与 `strerror`（系统/asyncio 文本，最多含对端地址与端口）、响应的 `http_status=<int>`（如 `InvalidStatus（http_status=403）`）；
- **绝不输出 `str(exc)`/`repr(exc)`/异常详情/Traceback**；保留重试秒数（`backoff`）与日志位置信息（logger 的 `client.py` 行号仍由 logging 提供）。

## 二、实际连接 URL 未被修改的证据

1. 单元测试 `test_connect_log_uses_redacted_url_and_keeps_real_connect_url`：monkeypatch `ws_connect` 断言收到的第一个参数**精确等于**带 userinfo+query+fragment 的原始 URL；`client.url` 仍为原始 URL；仅日志行被脱敏。
2. 真实集成 `test_connect_success_log_redacts_url_but_real_connection_uses_original_url`：真实服务端收到的请求路径为 `/ws/executor?access_token=URL_QUERY_TOKEN_53c9&api_key=URL_API_KEY_64d0`，且 `Authorization` 头为预期 `Basic base64(URL_USER_SECRET_31a7:URL_PASS_SECRET_42b8)`——证明实际握手确实使用了原始 URL 的 query 与 userinfo；同时 `client.url == original_url`。
3. `src/agent/executor/client.py` 中 `ws_connect(self.url, …)` 未出现在 diff 中（diff 仅日志行与新增函数）。

## 三、URL 脱敏单元测试（`tests/unit_tests/test_executor_client_url_log_redaction.py`，28 passed × 两版本）

覆盖要求 1–12 全部条目：
- 普通 `ws://127.0.0.1:8080/ws/executor`、`wss://cloud.example.com:443/ws/executor` 原样保留（scheme/host/port/path 可定位）。
- userinfo（`URL_USER_SECRET_31a7` / `URL_PASS_SECRET_42b8`）与 URL 编码形式（`URL%5FUSER%5FSECRET_31a7:URL%5FPASS%5FSECRET_42b8@`）→ 结果 `ws://host:8080/ws/executor`，标记及百分号编码形式零命中。
- query 含 `token`、`access_token`、`api_key`、`signature&auth&secret` 四种参数名 → 整个 query 删除，结果无 `?`、无任何参数名/值。
- userinfo+query+fragment 同时存在 → 仅剩 `wss://host:8443/ws/executor`。
- IPv6：`wss://[2001:db8::1]:8443/ws/executor?token=…#…` → `wss://[2001:db8::1]:8443/ws/executor`；`ws://user:pass@[::1]:8080/…` → `ws://[::1]:8080/ws/executor`；`ws://[::1]/ws/executor` 保留。
- 空串/空白 → `<invalid-websocket-url>`。
- 非法 URL（`not a url`、裸标记、`http://`、未闭合 IPv6、端口 99999/-1、无主机 userinfo、NUL/引号/空格 host）→ `<invalid-websocket-url>`，不回显输入。
- 恶意特殊字符（`\n`/`\r\n`/`\t` 注入、带凭据 URL）→ 输出单行、无控制字符、无标记、长度受限，不原样带回原始 URL。
- `_describe_connection_error_for_log`：自定义异常 `str` 含全部标记 → 仅返回类名；`OSError(ECONNREFUSED)` → `ConnectionRefusedError（errno=61；…）`；伪 `InvalidStatus(response.status_code=403)` → `_InvalidStatus（http_status=403）`，响应头/体/凭据均不输出。
- **实际日志调用**（非只测 helper）：
  - `_connect_once`（fake `ws_connect` 但走真实 `_connect_once` 代码路径）：caplog 含 `正在连接云端：ws://127.0.0.1:8080/ws/executor（设备 dev_url_unit）`，无标记/`?`/`@`/`#`；`ws_connect` 实参为原始 URL。
  - `run_forever`（真实循环 + fake `ws_connect` 抛真实 `InvalidURI(original_url, …)`，先断言其 `str` 确实含用户名/query/fragment 标记）：警告为 `连接云端失败（InvalidURI），2 秒后重试`，caplog 零标记，无 `?`/`@`/`#`/Traceback。

## 四、真实日志集成验证（`tests/integration_tests/test_executor_client_url_log_redaction.py`，3 passed × 两版本）

真实本地 TCP `websockets.serve` 服务端 / 真实网络失败；真实 `ExecutorClient`；未 mock `_connect_once` 或日志函数；连接存活以真实 `agent.cancelled` 回执为证。

| 用例 | 场景与结果 |
|---|---|
| `test_connect_success_log_redacts_url_but_real_connection_uses_original_url` | 真实服务端；原始 URL = `ws://URL_USER_SECRET_31a7:URL_PASS_SECRET_42b8@127.0.0.1:<port>/ws/executor?access_token=URL_QUERY_TOKEN_53c9&api_key=URL_API_KEY_64d0`；服务端收到真实 `device.register`（含 query 路径 + Basic Auth 头，证明原始 URL 生效）→ 回 `device.registered` → 发合法 `agent.cancel` → 收真实 `agent.cancelled`（`run_id=run_url_redaction_probe, stopped=false`）→ 正常关闭；`_connect_once` 返回；`_registered=False`、`_log_flush_task=None`、无残留任务、循环异常处理器零事件、服务端 handler 零异常。客户端日志（`logs/21_client_full_log_success.txt`）2 行：`正在连接云端：ws://127.0.0.1:<port>/ws/executor（设备 exec_url_redaction_itest）`、`注册成功…`，保留 scheme/host/port/path，零敏感标记、无 `?`/`@`/`query`/`userinfo` |
| `test_real_connection_refused_failure_log_redacts_url_credentials` | 真实连接失败：取空闲端口后关闭 → 带 userinfo+query 标记的 URL 触发真实 `ConnectionRefusedError`；`run_forever()` 警告 `连接云端失败（ConnectionRefusedError（errno=61；Connect call failed ('127.0.0.1', <port>)）），2 秒后重试`（`logs/22_client_full_log_failure_refused.txt`）；零标记、无 query/userinfo、无 Traceback；任务取消清理干净 |
| `test_real_invalid_uri_with_fragment_url_failure_log_redacts_credentials` | 真实库失败：带 userinfo+query+**fragment** 的 URL → websockets 16 真实抛 `InvalidURI`（异常字符串本身含完整 URL 与标记，见单元测试证明）；`run_forever()` 警告 `连接云端失败（InvalidURI），2 秒后重试`（`logs/23_client_full_log_failure_invalid_uri.txt`）；零标记、无原始 URL、无 Traceback；任务取消清理干净 |

**fragment 说明（NOT RUN 项）**：websockets 16 的客户端把 URI 中的 fragment 判为非法（`InvalidURI: fragment identifier is meaningless`），因此「带 fragment 的 URL 仍真实成功建立 WebSocket 连接」无法在本库/协议下真实发生——已按 NOT RUN 记录（不得计 PASS）。fragment 的**脱敏**由单元测试（成功/失败描述）与上述真实 `InvalidURI` 失败日志集成测试完整覆盖；真实成功建连使用 userinfo+query URL（无 fragment）完成并验证原始 URL 未被修改。

## 五、质量门禁（Python 3.12 / 3.11，`logs/` 原始输出）

| 命令 | Python 3.12 | Python 3.11 |
|---|---|---|
| `ruff check .` | PASS（`All checks passed!`）`logs/10_ruff_312.txt` | PASS `logs/10_ruff_311.txt` |
| `mypy --strict src/` | PASS（`Success: no issues found in 108 source files`）`logs/11_mypy_312.txt` | PASS（108 files）`logs/11_mypy_311.txt` |
| `uvx codespell --ignore-words=.codespellignore README.md src/ tests/` | PASS exit 0 `logs/12_codespell_312.txt` | PASS exit 0 `logs/12_codespell_311.txt` |
| 新增 URL 脱敏单测 | **28 passed** `logs/01_new_unit_312.txt` | **28 passed** `logs/01_new_unit_311.txt` |
| 新增真实 WebSocket 集成 | **3 passed** `logs/02_new_integration_312.txt` | **3 passed** `logs/02_new_integration_311.txt` |
| 回归：原始帧脱敏 + 非 UTF-8 单测 + 执行器相关单测 | **15 passed** `logs/13_regression_unit_312.txt` | **15 passed** `logs/13_regression_unit_311.txt` |
| 回归：原始帧脱敏集成 + 非 UTF-8 集成 | **2 passed** `logs/14_regression_integration_312.txt` | **2 passed** `logs/14_regression_integration_311.txt` |
| 全部单元测试 `pytest tests/unit_tests -q` | **498 passed** `logs/15_unit_312.txt` | **498 passed** `logs/15_unit_311.txt` |
| 全部集成测试 `pytest tests/integration_tests -q -rs` | **115 passed, 3 skipped** exit 0 `logs/16_integration_312.txt` | **115 passed, 3 skipped** exit 0 `logs/16_integration_311.txt` |
| 全量 `pytest tests -q` | **613 passed, 3 skipped** exit 0 `logs/17_full_312.txt` | **1 failed, 612 passed, 3 skipped**（既有 flaky `test_auto_approved_task_dispatch_is_idempotent`，`logs/17_full_311.txt`） |
| 最终集成复跑（带日志落盘） | 3 passed exit 0 `logs/24_final_integration_with_log_dump.txt` | — |

- SKIPPED 3 项（未计 PASS）：`test_hardening.py:241` 未设 `XIAOXIAO_PG_URL`×1；`test_real_agent_smoke.py:73/97` 未设 `XIAOXIAO_REAL_AGENT=1`×2。
- 初始门禁脚本首版在 `git ls-remote origin`（SSH 22 超时）挂起后被杀掉，未产生 10+ 日志；远端信息改为经 HTTPS 代理写入 `00_preconditions.txt` 后重跑门禁（无代码/测试变更），上述日志均为重跑后完整原始输出。

## 六、首次失败与处理（全部保留原始日志，未用重跑覆盖）

| 日志 | 首次失败原因 | 处理 |
|---|---|---|
| `logs/01_new_unit_312_first_fail.txt` | 单测断言 `"OSError" in refused`，但 `OSError(errno.ECONNREFUSED, …)` 实际实例化为子类 `ConnectionRefusedError`（脱敏描述正确：`ConnectionRefusedError（errno=61；Connection refused）`） | 修正测试断言为 `ConnectionRefusedError`（产品代码未改）；重跑 28 passed |
| `logs/01_new_unit_312_second_fail.txt` | `run_forever` 单测 caplog 级别设为 WARNING，未捕获 INFO 连接行，断言脱敏连接行失败 | 测试 caplog 级别改为 DEBUG（同时验证连接行与失败行）；重跑 28 passed |
| `logs/02_new_integration_312_first_fail.txt` | 集成断言等待精确字符串 `"Connection refused"`，但 asyncio 的 `ConnectionRefusedError.strerror` 实为 `Connect call failed ('127.0.0.1', port)`（无凭据） | 断言改为 `ConnectionRefusedError（errno=` + `），2 秒后重试` + 失败行含 `ConnectionRefusedError`；重跑 3 passed |

## 七、Flaky 首次失败与基线 `8c09ef9` 对照

唯一 flaky：`tests/integration_tests/test_full_loop.py::test_auto_approved_task_dispatch_is_idempotent`（既有调度竞态；本次 diff 仅改执行器客户端日志与新增测试，未触碰调度器）。

| 项 | 当前分支 | 基线 `8c09ef99693135a47091970aa8bef7388da7d103`（`git archive` 隔离副本） |
|---|---|---|
| 该用例隔离重复 10 次 | **2 失败 / 8 通过**（失败 run 6,8；`logs/30_flake_isolated_branch.txt`） | **4 失败 / 6 通过**（失败 run 2,6,7,9；`logs/31_flake_isolated_baseline.txt`） |
| 集成重跑 3 次（3.12） | 1 次通过（115 passed, 3 skipped）、2 次同用例失败（`logs/33_rerun_summary.txt`、`33_integration_rerun_1..3.txt`） | — |
| 全量重跑 2 次 | 3.12：2/2 通过（613 passed, 3 skipped）；3.11：2/2 通过（`logs/34_full_rerun_312_1/2.txt`、`35_full_rerun_311_1/2.txt`） | — |

结论：**既有 flaky，当前分支（2/10）与基线（4/10）均复现**，非本次修复引入；首次失败日志（`17_full_311.txt` 及重跑失败日志）全部保留，未覆盖。

## 八、安全审计与敏感标记检索（`logs/25_sensitive_marker_grep.txt`）

检索词：`URL_USER_SECRET_31a7`、`URL_PASS_SECRET_42b8`、`URL_QUERY_TOKEN_53c9`、`URL_API_KEY_64d0`、`URL_FRAGMENT_SECRET_75e1`、`input_value`、`errors.pydantic.dev`。
- 全量 `logs/`（除结果文件自身）唯一命中：`03_source_diff.txt`（测试源码中伪造标记常量定义，10 行，属可解释命中）。
- 保留的首次失败日志 `01_new_unit_312_first_fail.txt`、`01_new_unit_312_second_fail.txt`、`02_new_integration_312_first_fail.txt`：**零命中**。
- 修复后客户端完整日志 `21_client_full_log_success.txt`、`22_client_full_log_failure_refused.txt`、`23_client_full_log_failure_invalid_uri.txt`：敏感标记零命中；无 query（`?`）、userinfo（`@`）、`access_token`、`api_key`、`token=`、原始带凭据 URL、异常详情凭据、Traceback 或未处理异常。失败日志中 OSError 描述只含 `errno` 与系统/asyncio 文本（对端地址+端口），属已审查安全内容。
- 修复后全部测试/门禁/flaky 对照运行日志：零命中。

## 九、NOT RUN / SKIPPED

- **NOT RUN**：①「带 fragment 的 URL 真实成功建立 WebSocket 连接」——websockets 16 拒绝 fragment（`InvalidURI`），无法真实建连；fragment 脱敏由单测与真实 `InvalidURI` 失败日志测试覆盖；②真实生产云端 / 真实 LLM 端到端（联网/费用）；③其他专项（未知消息 DEBUG 日志、`task.error`）按边界未处理。
- **SKIPPED**：`XIAOXIAO_PG_URL`×1、`XIAOXIAO_REAL_AGENT`×2（未计 PASS）。

## 十、证据索引（`artifacts/executor-client-url-log-redaction/`，共 41 个文件）

- `logs/00_preconditions.txt`（分支/基线/本地与远端各分支 SHA/环境/uv 双版本）
- `logs/01_new_unit_{312,311}.txt`、`logs/01_new_unit_312_first_fail.txt`、`logs/01_new_unit_312_second_fail.txt`
- `logs/02_new_integration_{312,311}.txt`、`logs/02_new_integration_312_first_fail.txt`
- `logs/03_source_diff.txt`（相对基线完整源码+测试 diff）
- `logs/10_ruff_{312,311}.txt`、`11_mypy_{312,311}.txt`、`12_codespell_{312,311}.txt`
- `logs/13_regression_unit_{312,311}.txt`、`14_regression_integration_{312,311}.txt`、`15_unit_{312,311}.txt`、`16_integration_{312,311}.txt`、`17_full_{312,311}.txt`
- `logs/20_audit_url_path_and_loggers.txt`（URL/path 审查、logger 与 `self.url` 审计、异常描述实现）
- `logs/21_client_full_log_success.txt`、`22_client_full_log_failure_refused.txt`、`23_client_full_log_failure_invalid_uri.txt`、`24_final_integration_with_log_dump.txt`
- `logs/25_sensitive_marker_grep.txt`
- `logs/30_flake_isolated_branch.txt`、`31_flake_isolated_baseline.txt`、`33_rerun_summary.txt`、`33_integration_rerun_{1,2,3}.txt`、`34_full_rerun_312_{1,2}.txt`、`35_full_rerun_311_{1,2}.txt`
- 无 `.pyc`/`__pycache__`、无真实 Token/生产 URL 凭据/用户数据；`uv.lock` 未修改。

## 十一、提交与合规

- 仅修改/提交分支 `fix/executor-client-url-log-redaction-20261224`（基线 `8c09ef9`）。
- 修改文件：`src/agent/executor/client.py`（+75/−2）、新增 `tests/unit_tests/test_executor_client_url_log_redaction.py`、新增 `tests/integration_tests/test_executor_client_url_log_redaction.py`、报告与证据。
- 未修改 main（`dce76297`）、PR #11（`a2ff482`）、PR #12（`5779f15c`）、PR #16（`289dc754`）、PR #22（`8e442cda`）、此前专项分支（`724ae9af`、`c2398598`、`abeeebe8`、`8c09ef9`）；未创建 PR、未合并、未修改任何 PR Draft/Ready 状态、未 cherry-pick 到 PR #12。
- 未顺便修改未知消息 DEBUG 日志、`task.error` 语义、任务执行/取消状态机、云端 WebSocket 代码。
