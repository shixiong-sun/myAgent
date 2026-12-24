# ExecutorClient 未知下行消息类型 DEBUG 日志脱敏专项报告（O2）

- 仓库：https://github.com/shixiong-sun/myAgent
- 分支：`fix/executor-client-unknown-message-log-redaction-20261224`
- 开工基线核验（`logs/00_preconditions.txt`）：当前分支 = 指定分支；本地 HEAD = 远端 HEAD = **`a723e9da9170e781436c2d3f1e930247606a609e`**；`git status --short` 为空（干净）。三项均满足后才开工。
- 本轮新增提交：
  - 源码修复：`src/agent/executor/client.py`（`fix(executor): log fixed text for unknown downstream message types`）
  - 测试：新增 `tests/unit_tests/test_executor_client_unknown_message_log_redaction.py`、`tests/integration_tests/test_executor_client_unknown_message_log_redaction.py`，并更新旧测试 `tests/unit_tests/test_executor_client_nonutf8_frame_handling.py` 中一条断言旧日志文案的断言（见 §六）
  - 报告与证据：本报告所在提交
- 最终远端 HEAD：本报告所在提交（本地与远端一致）
- 时间：2026-12-24 23:27–23:50（Asia/Shanghai）
- 环境：macOS 14.8.9 arm64；Python **3.12.12**（`.venv`）与 **3.11.15**（`.venv311`）；ruff 0.15.5；mypy 1.19.1；uv（前景 0.10.7 / 登录 shell 0.13.8）；真实本地 TCP WebSocket 服务端（`websockets.serve` 16.0）+ 真实 `ExecutorClient`
- 最终结论：**PASS WITH OBSERVATIONS**

## 一、结论分类

| 类别 | 内容 |
|---|---|
| **PASS** | 源码修复完成；新增单元测试 8 passed ×2 版本；新增真实 WebSocket 集成 1 passed ×2 版本；双版本 ruff/mypy/codespell 通过；回归测试（URL 脱敏、原始帧脱敏、非 UTF-8、执行器相关）43 + 5 passed ×2；全部单元 506 passed ×2；全量 622 passed, 3 skipped ×2；客户端完整日志 9 行、敏感标记零命中、无注入/截断/超长内容 |
| **FAIL** | 无未解决失败（首次运行因旧测试断言旧日志文案失败已在保留首次失败日志后按新契约更新断言；既有 flaky 见 §七） |
| **SKIPPED** | 3 项（未计 PASS）：`test_hardening.py:241` 未设 `XIAOXIAO_PG_URL`×1；`test_real_agent_smoke.py:73/97` 未设 `XIAOXIAO_REAL_AGENT=1`×2 |
| **NOT RUN** | 真实生产云端/真实 LLM 端到端（联网/费用）；`task.error` 专项按要求未处理 |
| **OBSERVATIONS** | O1：旧测试 `test_valid_json_str_and_bytes_still_use_normal_parsing` 原先断言旧日志文案，本次按 O2 新契约更新（非绕过，见 §六）；O2：既有协议假设下行顶层为 JSON object——顶层为 `[]`/`"str"`/`1`/`null` 时 `_on_message` 会抛 `AttributeError: … has no attribute 'get'`（`logs/24_malformed_top_level_observation.txt`，既有行为，不在本次日志脱敏范围，未修改业务协议；本任务要求的「type 字段为 dict/list/null」均正常解析并忽略，已测）；O3：既有 flaky `test_auto_approved_task_dispatch_is_idempotent`（基线对照见 §七） |

## 二、具体修复内容（`logs/03_source_diff.txt`、`logs/20_audit.txt`）

原代码（`src/agent/executor/client.py` `_on_message` 末尾）：

```python
logger.debug("未处理的下行消息：%s", message_type)
```

修复后（仅 +2/−1 行）：

```python
# 未知消息类型是外部输入：只记固定文案，绝不记录 message_type/payload/raw 或任何动态字段。
logger.debug("收到未知类型的云端消息，忽略")
```

逐条核对：
1. 未知消息日志改为固定文案，不含 `%s` 占位符，无任何外部输入。
2. 不写入 `message_type`、`envelope`、`payload`、`raw`、`str(exc)` 或任何从未知消息提取的动态字段（`logs/20_audit.txt` 搜索 `logger.*message_type/envelope/payload/raw` 无命中）。
3. 不使用截断方式保留未知类型（固定文案本身不含类型）。
4. 未知消息仍走原有逻辑被忽略，不断开 WebSocket（真实集成验证后续合法消息回执）。
5. 已知消息类型分支（`device.registered`/`agent.log.ack`/`capability.execute`/`task.execute`/`task.cancel`/`agent.run`/`agent.cancel`）仍为枚举值精确比较，未改动（`logs/20_audit.txt`）。
6. 未修改：URL 日志脱敏 helper、WS 非法 JSON 帧处理、非 UTF-8 binary frame 处理、注册/心跳/取消/任务执行/Agent Host 协议、日志补传/ACK/重连退避、`task.error`、其他模块。

## 三、单元测试（`tests/unit_tests/test_executor_client_unknown_message_log_redaction.py`，8 passed × 两版本）

全部真实调用 `ExecutorClient._on_message()`（非单独测试 helper），每条用例构造 `object.__new__(ExecutorClient)` 并 `asyncio.run(client._on_message(None, json))`，捕获 `agent.executor.client` DEBUG 日志并断言：恰好 1 条日志且 `getMessage() == "收到未知类型的云端消息，忽略"`、`未处理的下行消息` 不再出现、5 个伪造标记全部零命中、未知类型原始值/payload 字段（`token`/`api_key`/`content`/`Authorization` 等）不出现、无换行注入。

| 用例 | 覆盖要求 |
|---|---|
| `test_plain_unknown_string_type` | ① 普通未知字符串类型（`agent.some_unknown_type`） |
| `test_unknown_type_with_fake_token` | ② 未知类型含 `UNKNOWN_TYPE_TOKEN_42b8` |
| `test_unknown_type_with_newline_carriage_return_control_chars` | ③ 含 `\n`/`\r`/`\x00`/ANSI 转义与 `UNKNOWN_TYPE_INJECTION_75e1`，无伪造日志行 |
| `test_unknown_type_overlong_string` | ④ 5000+ 字符超长未知类型（日志总长 < 500 字节，无长串泄漏） |
| `test_unknown_type_is_dict` | ⑤ 未知类型字段为 dict（含 Token/API Key 标记） |
| `test_unknown_type_is_list` | ⑥ 未知类型字段为 list |
| `test_unknown_type_is_null` | ⑦ 未知类型字段为 null（日志不含 `None`/`null`） |
| `test_unknown_message_with_sensitive_payload` | ⑧ 未知消息带敏感 payload（`UNKNOWN_TYPE_PAYLOAD_SECRET_64d0`、`Authorization: Bearer`、换行注入） |

## 四、真实 WebSocket 集成测试（`tests/integration_tests/test_executor_client_unknown_message_log_redaction.py`，1 passed × 两版本）

真实本地 TCP `websockets.serve` 服务端 + 真实 `ExecutorClient`（真实 `ws_connect`/`_connect_once`/真实帧），未 mock 连接或 `_on_message`：

1. 启动本地 WS 服务端；
2. 真实 `ExecutorClient` 建立连接，服务端收到真实 `device.register`（校验 device_id）；
3. 返回 `device.registered`；
4. 连续发送 7 条可解析但类型未知/畸形的未知消息（全为合法 JSON 对象，`type` 字段依次为：未知字符串、含 `UNKNOWN_TYPE_TOKEN_42b8` 的类型、带敏感 payload 的未知类型、含 `\n`/`\r`/`\x00`/ANSI 与 `UNKNOWN_TYPE_INJECTION_75e1` 的类型、dict、list、null）；
5. 等待 0.4s，确认未断开；
6. 发送合法 `agent.cancel`（`run_id=run_unknown_msg_probe`）；
7. 收到真实 `agent.cancelled` 回执（payload 精确等于 `{"run_id": "run_unknown_msg_probe", "stopped": false}`），`device.register` 仅 1 次（无重连）；
8. 服务端正常关闭，`_connect_once()` 正常返回；
9. 断言：服务端 handler 无异常；`_registered is False`、`_log_flush_task is None`、无残留未完成任务、事件循环异常处理器零事件；
10. 客户端完整日志 `logs/21_client_full_log.txt`：**恰好 9 行** = 1 条连接 INFO + 1 条注册 INFO + **7 条固定 DEBUG 文案**（`DEBUG agent.executor.client 收到未知类型的云端消息，忽略`），每行最大长度 115 字符；`未处理的下行消息`、全部 5 个标记、原始未知类型字符串（含 `agent.unknown_plain_type`）、payload 字段与内容、`FAKE LOG LINE`、`Authorization`、`token`、`Traceback` 等均零命中；无 `\x00`/`\r` 注入行或伪造日志行。

## 五、质量门禁与回归（Python 3.12 / 3.11，`logs/` 原始日志；最终重跑结果）

| 命令 | Python 3.12 | Python 3.11 |
|---|---|---|
| `ruff check .` | PASS `logs/10_ruff_312.txt` | PASS `logs/10_ruff_311.txt` |
| `mypy --strict src/` | PASS（`no issues found in 108 source files`）`logs/11_mypy_312.txt` | PASS（108 files）`logs/11_mypy_311.txt` |
| `uvx codespell --ignore-words=.codespellignore README.md src/ tests/` | PASS exit 0 `logs/12_codespell_312.txt` | PASS exit 0 `logs/12_codespell_311.txt` |
| 新增未知消息单测 | **8 passed** `logs/01_new_unit_312.txt` | **8 passed** `logs/01_new_unit_311.txt` |
| 新增真实 WS 集成 | **1 passed** `logs/02_new_integration_312.txt` | **1 passed** `logs/02_new_integration_311.txt` |
| 回归：URL 脱敏单测 + 原始帧脱敏单测 + 非 UTF-8 单测 + 执行器相关（`test_executor_capability_agent.py`、`test_log_spool.py`） | **43 passed** `logs/13_regression_unit_312.txt` | **43 passed** `logs/13_regression_unit_311.txt` |
| 回归集成：URL 脱敏集成 + 原始帧脱敏集成 + 非 UTF-8 集成 | **5 passed** `logs/14_regression_integration_312.txt` | **5 passed** `logs/14_regression_integration_311.txt` |
| 全部单元测试 `pytest tests/unit_tests -q` | **506 passed** `logs/15_unit_312.txt` | **506 passed** `logs/15_unit_311.txt` |
| 全部集成测试 `pytest tests/integration_tests -q -rs` | `1 failed, 115 passed, 3 skipped`（既有 flaky dispatch，`logs/16_integration_312.txt`） | `1 failed, 115 passed, 3 skipped`（同既有 flaky，`logs/16_integration_311.txt`） |
| 全量 `pytest tests -q` | **622 passed, 3 skipped** exit 0 `logs/17_full_312.txt` | **622 passed, 3 skipped** exit 0 `logs/17_full_311.txt` |
| 最终集成复跑（带日志落盘） | **1 passed** exit 0 `logs/22_final_integration_with_log_dump.txt` | — |

SKIPPED 3 项未计 PASS（见 §一）。

## 六、首次失败与处理（保留原始日志，未用重跑覆盖）

1. **旧测试断言旧日志文案**（预期内的契约变更，非产品缺陷）：
   - 首轮门禁 `logs/13_regression_unit_{312,311}_first_fail.txt`、`15_unit_{312,311}_first_fail.txt`、`17_full_{312,311}_first_fail.txt` 中 `tests/unit_tests/test_executor_client_nonutf8_frame_handling.py::test_valid_json_str_and_bytes_still_use_normal_parsing` 失败：该旧测试为证明「合法 JSON str/bytes 仍被正常解析」而断言 caplog 含 `未处理的下行消息：some.unknown.type` ×2；本次 O2 修复按任务要求删除了该外部输入日志，旧断言自然失效。
   - 处理：只更新该测试的日志断言为 **新契约**——`caplog.text.count("收到未知类型的云端消息，忽略") == 2` 且 `"未处理的下行消息" not in caplog.text`、`"some.unknown.type" not in caplog.text`（测试原本要验证的「合法 JSON str 与 bytes 均正常解析、不误报解析失败」意图完整保留，未跳过、未删除该测试、未改产品代码迎合测试）。首次失败日志全部保留；修复后该文件在 `13/15/17` 全部通过。
2. **既有 flaky**：首轮 `logs/16_integration_312_first_fail.txt`、`logs/17_full_311_first_fail.txt` 含 `test_auto_approved_task_dispatch_is_idempotent` 失败（首轮 `17_full_311` 为 dispatch flaky + 旧测试共 2 failed）。首次失败保留；基线对照见 §七。

## 七、Flaky 基线对照（既有 `test_auto_approved_task_dispatch_is_idempotent`）

| 项 | 当前分支 | 基线 `a723e9da9170e781436c2d3f1e930247606a609e`（`git archive` 隔离副本） |
|---|---|---|
| 隔离重复 10 次 | **5 失败 / 5 通过**（失败 run 3,5,8,9,10；`logs/30_flake_isolated_branch.txt`） | **5 失败 / 5 通过**（失败 run 1,3,8,9,10；`logs/31_flake_isolated_baseline.txt`） |
| 集成重跑 3 次（3.12） | 3/3 通过（116 passed, 3 skipped；`logs/33_rerun_summary.txt`、`33_integration_rerun_1..3.txt`） | — |
| 全量重跑 2 次 | 3.12：2/2 通过（622 passed, 3 skipped）；3.11：2/2 **同用例失败**（621 passed, 3 skipped；`logs/34/35_*`） | — |

结论：**既有调度竞态 flaky，当前分支与基线均为 5/10 失败**，与本次日志改动无关；首次失败日志全部保留，未以重跑成功覆盖。

## 八、日志安全审计（`logs/23_sensitive_marker_grep.txt`）

- 检索标记：`UNKNOWN_TYPE_SECRET_31a7`、`UNKNOWN_TYPE_TOKEN_42b8`、`UNKNOWN_TYPE_API_KEY_53c9`、`UNKNOWN_TYPE_PAYLOAD_SECRET_64d0`、`UNKNOWN_TYPE_INJECTION_75e1`；并检查 `Authorization`、`token`、`api_key`、`FAKE LOG LINE`、`evil`、`agent.unknown_plain_type`、`未处理的下行消息`、`Traceback`、换行/超长内容。
- 全量 `logs/`（除结果文件自身）唯一命中：`03_source_diff.txt`（测试源码中伪造标记常量与用例定义，10 行，属可解释命中，与运行日志泄漏无关）。
- 保留的首次失败日志（`13/15/16/17_*_first_fail`）：仅含旧测试失败断言与 flaky 输出，敏感标记零命中。
- **真实客户端完整日志 `21_client_full_log.txt`：零命中**（标记、未知类型原文、payload、注入内容、`Authorization`/`token`/`api_key`、`Traceback` 均无；9 行，单行最长 115 字符）。
- 修复后全部测试/门禁/flaky 运行日志（`01`、`02`、`22`、`10`–`17`、`13/14`、`33/34/35`）：**零命中**。

## 九、证据索引（`artifacts/executor-client-unknown-message-log-redaction/`，共 44 个文件）

- `logs/00_preconditions.txt`（开工分支/本地与远端 HEAD = 基线/工作区干净/各生产与 PR 分支 SHA/环境）
- `logs/03_source_diff.txt`（相对基线完整源码+测试 diff）
- `logs/20_audit.txt`（`client.py` 日志调用与未知消息分支审计、修改范围）
- `logs/01_new_unit_{312,311}.txt`、`02_new_integration_{312,311}.txt`
- `logs/10_ruff_{312,311}.txt`、`11_mypy_{312,311}.txt`、`12_codespell_{312,311}.txt`
- `logs/13_regression_unit_{312,311}.txt`、`14_regression_integration_{312,311}.txt`、`15_unit_{312,311}.txt`、`16_integration_{312,311}.txt`、`17_full_{312,311}.txt`
- 首次失败保留：`logs/13_regression_unit_{312,311}_first_fail.txt`、`15_unit_{312,311}_first_fail.txt`、`16_integration_312_first_fail.txt`、`17_full_{312,311}_first_fail.txt`
- `logs/21_client_full_log.txt`（真实集成测试完整客户端日志：9 行）、`22_final_integration_with_log_dump.txt`
- `logs/23_sensitive_marker_grep.txt`、`logs/24_malformed_top_level_observation.txt`（既有顶层非 object JSON 行为观察）
- `logs/30_flake_isolated_branch.txt`、`31_flake_isolated_baseline.txt`、`33_rerun_summary.txt`、`33_integration_rerun_{1,2,3}.txt`、`34_full_rerun_312_{1,2}.txt`、`35_full_rerun_311_{1,2}.txt`
- 无 `.pyc`/`__pycache__`、无真实 Token/生产 URL 凭据/用户数据；`uv.lock` 未修改。

## 十、提交与合规

- 仅修改/提交分支 `fix/executor-client-unknown-message-log-redaction-20261224`（基线 `a723e9d`）。
- 修改文件：`src/agent/executor/client.py`（+2/−1）、新增 `tests/unit_tests/test_executor_client_unknown_message_log_redaction.py`、新增 `tests/integration_tests/test_executor_client_unknown_message_log_redaction.py`、更新 `tests/unit_tests/test_executor_client_nonutf8_frame_handling.py`（仅 1 条日志断言，见 §六）、报告与证据。
- 未修改 main（`dce76297`）、PR #11（`a2ff482`）、PR #12（`5779f15c`）、PR #16（`289dc754`）、PR #22（`8e442cda`）、此前各专项分支（`724ae9af`、`c2398598`、`abeeebe8`、`8c09ef9`、`a723e9d`）；未创建 PR、未合并、未修改 PR 状态、未 cherry-pick 到 PR #12；未处理 `task.error`。
