# 执行器客户端 WebSocket 原始消息日志脱敏专项验证报告

- 仓库：https://github.com/shixiong-sun/myAgent
- 分支：`fix/executor-client-raw-frame-log-redaction-20261224`
- 基线：`5779f15c6529b528001ad2227f61e11cf7c5876e`（PR #12 生产 HEAD，验证前后未变）
- 验证起始 HEAD：`8853d2b700d394805d946f1b2c58c4f9bfae358a`（已包含 `29da7740f489eda2013ccbe41b129e20b1d4f3c0` 源码修复 + `8853d2b` 单元测试）
- 本轮新增提交：
  - 测试修复与新增：`tests/unit_tests/test_executor_client_raw_frame_log_redaction.py`（修正非法 JSON 夹具）+ 新增 `tests/integration_tests/test_executor_client_raw_frame_log_redaction.py`（提交 SHA 见交付输出）
  - 报告与证据：本报告所在提交（`docs/reports/EXECUTOR_CLIENT_RAW_FRAME_LOG_REDACTION_REPORT.md` + `artifacts/executor-client-raw-frame-log-redaction/`）
- 最终远端 HEAD：本报告所在提交（本地与远端一致）
- 时间：2026-12-24 22:10–22:35（Asia/Shanghai）
- 环境：macOS 14.8.9 arm64；Python **3.12.12**（`.venv`）与 **3.11.15**（`.venv311`）；ruff 0.15.5；mypy 1.19.1；uv：前景 shell `/opt/homebrew/bin/uv` 0.10.7、登录 shell `/Users/sunchangpeng/.local/bin/uv` 0.13.8（`logs/00_preconditions.txt` 同时记录两份）；真实本地 TCP WebSocket 服务端（`websockets.serve` 16.0）+ 真实 `ExecutorClient` + 真实 WS 收发
- 最终结论：**PASS WITH OBSERVATIONS**（源码修复本身有效且行为未变；已修正既有单元测试夹具不真实的缺陷、补齐真实 WebSocket 集成测试；双版本门禁与安全检索通过；存在 1 个既有 flaky 与 3 项审计观察）

## 一、对既有源码修改的审查（`29da774`，`logs/02_source_diff.txt`）

`src/agent/executor/client.py` 的 `_on_message` 原代码：

```python
except json.JSONDecodeError:
    logger.warning("收到无法解析的消息：%s", str(raw)[:200])
    return
```

`29da774` 行为：

```python
except json.JSONDecodeError as exc:
    logger.warning("收到无法解析的云端消息，忽略（错误类型：%s）", type(exc).__name__)
    return
```

审查结论：
- 只输出固定文案 + 异常类型 `JSONDecodeError`；不记录 `raw`、`str(raw)`、`repr(raw)`、异常详情、`payload`、Token。
- 非法 JSON 仍 `return` 忽略，消息循环继续；未改变 JSON 合法消息的分发路径与连接行为（`finally` 中心跳任务/离线日志 flush 任务取消逻辑未动）。
- 既有单元测试 `8853d2b` 的夹具本身不是非法 JSON（是合法 JSON 字符串/bytes：`{"type":"unknown","token":"…","payload":"sensitive"}`），因此首次运行 **2 failed**（`caplog.text` 为空、无「收到无法解析的云端消息」告警），首次失败日志已保留：`logs/01_first_run_committed_unit_test.txt`。已在当前分支把夹具改为真正非法的 JSON（缺闭合括号）并内嵌 `EXECUTOR_FRAME_SECRET_7d31` / `EXECUTOR_PAYLOAD_SECRET_4a92` / `EXECUTOR_BYTES_SECRET_8c13` 标记，同时加 `pytest.raises(json.JSONDecodeError)` 断言夹具确实非法。

## 二、新增真实 WebSocket 集成测试（`tests/integration_tests/test_executor_client_raw_frame_log_redaction.py`）

- 真实本地 TCP WebSocket 服务端（`websockets.serve` 绑定 `127.0.0.1:0`）+ 真实 `ExecutorClient`（真实 `ws_connect`、`_connect_once`、真实 TCP 帧收发），未 mock `_on_message`；连接存活不用「捕获任意异常」判定，而是要求收到客户端真实响应。
- 流程（`logs/18_integration_final_312.txt`、`18_integration_final_311.txt`）：
  1. 启动本地 WS 服务端；
  2. 启动真实 `ExecutorClient`，服务端收到其 `device.register`（校验 payload.device_id）；
  3. 服务端发 `device.registered`（客户端置 `_registered` 并创建离线日志 flush 任务）；
  4. 发送非法 JSON **文本帧**（含 `EXECUTOR_FRAME_SECRET_7d31`、`EXECUTOR_PAYLOAD_SECRET_4a92`）；
  5. 发送非法 JSON **bytes 二进制帧**（含 `EXECUTOR_FRAME_SECRET_7d31`、`EXECUTOR_BYTES_SECRET_8c13`；websockets 16 允许 binary 帧）；
  6. 等待 0.4s 后发送合法 `agent.cancel`（`run_id=run_missing_probe`），断言收到真实 `agent.cancelled` 回执（`run_id` 一致、`stopped=false`）→ 证明客户端未崩溃、未主动断开、后续合法消息仍被处理；
  7. 服务端正常 `close()`；`_connect_once` 正常返回；断言 `_registered is False`、`_log_flush_task is None`、无残留未完成任务、事件循环异常处理器零事件、服务端 handler 无异常；
  8. 客户端日志（完整日志 `logs/21_client_full_log.txt`）固定告警计数 **2**（文本帧与 bytes 帧各一次，证明 bytes 帧确实走了 `_on_message` 的 JSONDecodeError 分支），且不含任何敏感标记、`input_value`、`errors.pydantic.dev`、原始 JSON 字段、Traceback/异常详情。
- 客户端完整日志（4 行）：
  - `INFO 正在连接云端：ws://127.0.0.1:<port>/ws/executor（设备 exec_log_redaction_dev）`
  - `INFO 注册成功：exec_log_redaction_dev，共 6 项能力`
  - `WARNING 收到无法解析的云端消息，忽略（错误类型：JSONDecodeError）` ×2

单元测试（`logs/19_unit_final_312.txt`、`19_unit_final_311.txt`）：2 passed（str 与 bytes 参数各一，均断言非法 JSON、固定告警+异常类型、标记/`input_value`/`errors.pydantic.dev`/`token`/`payload` 不进日志）。

## 三、执行器客户端日志全面审计（`logs/20_audit_log_calls.txt`）

`src/agent/executor/client.py` 共 13 处 logger 调用逐一审查：

| 位置 | 内容 | 结论 |
|---|---|---|
| 188 `_on_message` 非法 JSON | 固定文案 + `type(exc).__name__` | 本次修复目标，已脱敏 |
| 243 `DEBUG 未处理的下行消息：%s` | `envelope.get("type")`（合法 JSON 但未知类型） | **观察 O2**：DEBUG 级别会打印对端可控的 `type` 字段字符串；不含 payload/raw，非本次原始帧泄漏路径，未改 |
| 199 `INFO 注册成功：%s` | `payload.get("device_id")` | 设备身份审计信息，无凭据 |
| 226 `WARNING 收到取消指令：%s` | `envelope.get("task_id")` | 业务 ID，无凭据 |
| 105 `INFO 正在连接云端：%s（设备 %s）` | `self.url`、`device_id` | 默认 URL `ws://host:port/ws/executor` 不含 token（token 仅在注册 payload 发送，不落日志）；若外部把凭据写进 `executor_url` 会被记录 → **观察 O3**（配置建议，未改） |
| 99 `WARNING 连接云端失败（%s），%d 秒后重试` | 异常字符串 `exc` | 非原始帧；**观察 O1**相关：非 UTF-8 bytes 帧的 `UnicodeDecodeError` 会经这里重连（消息仅含坏字节位置，不含帧内容） |
| 289 / 299 取消失败 / 取消回执发送失败 | `run_id` + 异常字符串 | 非原始帧/payload；保持语义不变 |
| 272 离线 Agent 日志补传失败 | `log_id` + 异常字符串 | 不打日志正文 message；保持语义不变 |
| 366 / 406 幂等等待失败 / 步上报异常 | `idem` / `seq` + 异常字符串 | 非原始帧/payload；保持语义不变 |
| 352 / 361 / 400 | 幂等键 / 步完成信息（capability、ok、exit、耗时） | 无凭据；保持语义不变 |
| 117-122 注册 payload / 168-… `_send` payload | 发送内容，不写日志 | 不落日志；`self.token` 仅在 register payload 中发送，从不打印 |

**观察 O1（连接行为/健壮性，非日志泄漏）**：收到**非 UTF-8** 的二进制帧时，`json.loads(bytes)` 抛 `UnicodeDecodeError`（不是 `JSONDecodeError`），`_on_message` 未捕获 → 异常传播出 `_connect_once`（`run_forever` 会按连接失败处理并重连）。探针 `scripts/non_utf8_bytes_observation.py`（`logs/22_nonutf8_bytes_observation.txt`）：`raised_out_of_connect_once={type: UnicodeDecodeError, message: "'utf-16-le' codec can't decode byte 0x6e in position 38: truncated data"}`；客户端日志仅 2 行 info，`log_contains_secret_marker=false`、`log_has_raw_frame_content=false`。即不泄漏内容，但该帧型会导致连接断开；本次按「不改变消息处理行为」只记录不修改。
**观察 O3（既有）**：`task.error` 上报文本（`{"error": f"执行 {capability} 异常：{exc}"}`）为既有功能语义，按指示未修改（且该文本不写入客户端日志，仅发送给云端）。
**观察 O4**：`_execute_step` 等处的异常字符串日志（`%s`, exc）不属于原始 WS 帧路径，未发现其包含下行原始帧或凭据；保持原语义。

## 四、测试与质量门禁（Python 3.12 / 3.11）

原始日志见 `logs/`（`04/03/13/14/15/16/10/11/12` 为初始门禁，`17/18/19` 为加入可选日志落盘开关后的最终重跑）：

| 命令 | Python 3.12 | Python 3.11 |
|---|---|---|
| `ruff check .` | PASS（`All checks passed!`）`logs/10_ruff_312.txt`、最终 `17_ruff_final_312.txt` | PASS 同上 `311` |
| `mypy --strict src/` | PASS（`Success: no issues found in 108 source files`）`logs/11_mypy_312.txt` | PASS（108 files）`logs/11_mypy_311.txt` |
| `uvx codespell --ignore-words=.codespellignore README.md src/ tests/` | PASS exit 0 `logs/12_codespell_312.txt` | PASS exit 0 `logs/12_codespell_311.txt` |
| 新增单元测试 | **2 passed** `logs/04_new_unit_312.txt`、`19_unit_final_312.txt` | **2 passed** `logs/04_new_unit_311.txt`、`19_unit_final_311.txt` |
| 新增真实 WS 集成测试 | **1 passed** `logs/03_new_integration_312.txt`、`18_integration_final_312.txt` | **1 passed** `logs/03_new_integration_311.txt`、`18_integration_final_311.txt` |
| 执行器相关单测（`test_executor_capability_agent.py`、`test_log_spool.py`、新单测） | **11 passed** `logs/13_related_unit_312.txt` | **11 passed** `logs/13_related_unit_311.txt` |
| 全部单元测试 `pytest tests/unit_tests -q` | **466 passed** `logs/14_unit_312.txt` | **466 passed** `logs/14_unit_311.txt` |
| 全部集成测试 `pytest tests/integration_tests -q -rs` | **111 passed, 3 skipped** exit 0 `logs/15_integration_312.txt` | 首次 **1 failed, 110 passed, 3 skipped**（既有 flaky，`logs/15_integration_311.txt`） |
| 全量 `pytest tests -q` | **1 failed, 576 passed, 3 skipped**（既有 flaky，`logs/16_full_312.txt`） | **1 failed, 576 passed, 3 skipped**（既有 flaky，`logs/16_full_311.txt`） |

- **首次失败保留**：
  - 既有提交 `8853d2b` 的单元测试首次运行 2 failed（夹具为合法 JSON）→ 已修正夹具，重跑 2 passed；首次失败日志 `logs/01_first_run_committed_unit_test.txt` 保留未覆盖。
  - 开发期间对修正后的单测文件首次跑 `ruff` 报 `I001`（import 排序）已 `ruff --fix` 修正并在最终门禁通过；门禁首轮日志 `10_ruff_*` 为通过结果；原始 01 失败日志完整保留。
- SKIPPED 3 项（未计 PASS）：`test_hardening.py:241` 未设 `XIAOXIAO_PG_URL`×1；`test_real_agent_smoke.py:73/97` 未设 `XIAOXIAO_REAL_AGENT=1`×2。
- 注：初始门禁（`03/04/13/14/15/16`）运行于新增集成测试加入「可选 `EXECUTOR_CLIENT_LOG_DUMP` 日志落盘开关」之前；该开关仅在设置环境变量时将客户端日志写入证据文件，不改变任何断言语义，之后已用最终文件重跑 `17/18/19`（ruff、集成、单元，两版本全部通过），并生成完整客户端日志 `21_client_full_log.txt`。

## 五、真实 WebSocket 证据与安全专项检索

- 真实链路：本地 TCP `websockets.serve` 服务端 ↔ 真实 `ExecutorClient`（`ws_connect`），非 FakeWebSocket、非 mock `_on_message`；非法文本帧与非法 bytes 帧都真实发送；随后合法 `agent.cancel` 得到真实 `agent.cancelled` 响应（`run_id=run_missing_probe`、`stopped=false`），证明消息循环继续工作、未主动断开；正常关闭后 `_registered=False`、`_log_flush_task=None`、无残留任务、无未处理异常。
- 客户端完整日志 `logs/21_client_full_log.txt`：4 行，固定告警 2 次（`收到无法解析的云端消息，忽略（错误类型：JSONDecodeError）`），无原文/标记/异常详情。
- 敏感标记检索（`logs/23_sensitive_marker_grep.txt`，检索 `EXECUTOR_FRAME_SECRET_7d31`、`EXECUTOR_PAYLOAD_SECRET_4a92`、`EXECUTOR_BYTES_SECRET_8c13`、`input_value`、`errors.pydantic.dev`）：
  - 修复后客户端完整日志：**零命中**；
  - 新增测试与全部门禁运行日志（`03/04/13/14/15/16/17/18/19`）：**零命中**；
  - 唯二命中文件：`01_first_run_committed_unit_test.txt`（修复前失败测试的 pytest 回显，属保留的首次失败证据）与 `02_source_diff.txt`（测试源码中的伪造标记常量定义），均非客户端运行日志。

## 六、Flaky 首次失败与基线对照

唯一 flaky：`tests/integration_tests/test_full_loop.py::test_auto_approved_task_dispatch_is_idempotent`（既有调度竞态 `AssertionError: 任务 … 在 15.0s 内没有进入终态，最后状态：running`）。本次 diff 仅修改执行器客户端相关测试，未触碰调度链路。

| 项 | 当前分支 | 基线 `5779f15c`（`git archive` 隔离副本） |
|---|---|---|
| 该用例隔离重复 10 次 | **5 失败 / 5 通过**（失败 run 1,2,3,4,6；见 `logs/30_flake_isolated_branch.txt`） | **4 失败 / 6 通过**（失败 run 2,3,4,5；见 `logs/31_flake_isolated_baseline.txt`） |
| 集成重跑 3 次（3.12） | 3/3 通过（111 passed, 3 skipped）`logs/33_rerun_summary.txt` | — |
| 全量重跑 2 次 | 3.12：2/2 同用例失败（576 passed, 3 skipped，`logs/34_full_rerun_312_1/2.txt`）；3.11：2/2 同用例失败（576 passed, 3 skipped，`logs/35_full_rerun_311_1/2.txt`） | — |

结论：**既有 flaky，当前分支（5/10 失败）与基线（4/10 失败）失败率相当且均复现**，非本次修复引入；首次失败日志（`15_integration_311.txt`、`16_full_312.txt`、`16_full_311.txt`）全部保留，未以重跑成功覆盖。

## 七、NOT RUN / SKIPPED

- NOT RUN：连接真实生产云端/真实 LLM 的端到端执行（会联网/产生费用）；非 UTF-8 二进制帧仅做观察探针，未作为通过项，也未修改其断连行为（O1）。
- SKIPPED：`XIAOXIAO_PG_URL`×1、`XIAOXIAO_REAL_AGENT`×2（见 §四，未计 PASS）。

## 八、证据索引（`artifacts/executor-client-raw-frame-log-redaction/`，共 42 个文件）

- `logs/00_preconditions.txt`（分支/HEAD/基线/各生产与 PR 分支远端 SHA/环境）
- `logs/01_first_run_committed_unit_test.txt`（既有单元测试首次失败原始日志）
- `logs/02_source_diff.txt`（既有源码修复 29da774、既有单测 8853d2b、本轮测试改动完整 diff）
- `logs/03_new_integration_{312,311}.txt`、`04_new_unit_{312,311}.txt`、`13_related_unit_{312,311}.txt`、`14_unit_{312,311}.txt`、`15_integration_{312,311}.txt`、`16_full_{312,311}.txt`（初始门禁）
- `logs/10_ruff_{312,311}.txt`、`11_mypy_{312,311}.txt`、`12_codespell_{312,311}.txt`（初始门禁）
- `logs/17_ruff_final_{312,311}.txt`、`18_integration_final_{312,311}.txt`、`19_unit_final_{312,311}.txt`（最终测试文件重跑）
- `logs/20_audit_log_calls.txt`（全部 logger 调用与 raw/token/payload 位置审计）
- `logs/21_client_full_log.txt`（真实集成测试完整客户端日志）
- `logs/22_nonutf8_bytes_observation.txt`（非 UTF-8 bytes 帧观察探针结果）
- `logs/23_sensitive_marker_grep.txt`（敏感标记检索结果）
- `logs/30_flake_isolated_branch.txt`、`31_flake_isolated_baseline.txt`、`33_rerun_summary.txt`、`33_integration_rerun_{1,2,3}.txt`、`34_full_rerun_312_{1,2}.txt`、`35_full_rerun_311_{1,2}.txt`
- `scripts/non_utf8_bytes_observation.py`（观察探针脚本）
- 无 `.pyc`/`__pycache__`、无真实 Token/用户数据进入证据目录。

## 九、提交与合规

- 仅提交/修改分支 `fix/executor-client-raw-frame-log-redaction-20261224`。
- 提交链：`29da774`（既有源码修复）→ `8853d2b`（既有单元测试）→ 本轮测试修正/新增提交 → 本报告与证据提交。
- 未修改 `src/agent/executor/client.py`（保持既有修复语义与消息处理行为）；未修改 `task.error` 功能语义；未修改 main（`dce76297`）；PR #12 生产分支（`5779f15c`）、PR #11（`a2ff482`）、PR #16（`289dc754`）、PR #22（`8e442cda`）、WS 脱敏分支、ws 非法 JSON 修复分支均未变化；未创建 PR、未合并、未改变任何 PR 状态。
