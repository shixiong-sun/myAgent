# 执行器客户端非 UTF-8 二进制帧处理修复报告

- 仓库：https://github.com/shixiong-sun/myAgent
- 分支：`fix/executor-client-nonutf8-frame-handling-20261224`
- 基线：`abeeebe87024f830c0ab1a3684e0c1c1197ac2bf`（上一专项执行器原始帧日志脱敏已验证 HEAD；本次验证前后未变）
- 本轮新增提交：
  - 源码修复：`src/agent/executor/client.py`（提交 SHA 见交付输出，`fix(executor): ignore non-UTF8 binary frames without dropping connection`）
  - 测试：`tests/unit_tests/test_executor_client_nonutf8_frame_handling.py`、`tests/integration_tests/test_executor_client_nonutf8_frame_handling.py`（`test(executor): cover non-UTF8 binary frame handling with unit and real websocket tests`）
  - 报告与证据：本报告所在提交（`docs/reports/EXECUTOR_CLIENT_NONUTF8_FRAME_HANDLING_REPORT.md` + `artifacts/executor-client-nonutf8-frame-handling/`）
- 最终远端 HEAD：本报告所在提交（本地与远端一致）
- 时间：2026-12-24 22:40–23:00（Asia/Shanghai）
- 环境：macOS 14.8.9 arm64；Python **3.12.12**（`.venv`）与 **3.11.15**（`.venv311`）；ruff 0.15.5；mypy 1.19.1；uv（前景 `/opt/homebrew/bin/uv` 0.10.7；登录 shell `/Users/sunchangpeng/.local/bin/uv` 0.13.8，`logs/00_preconditions.txt` 已记录）；真实本地 TCP WebSocket 服务端（`websockets.serve` 16.0）+ 真实 `ExecutorClient` + 真实帧收发
- 最终结论：**PASS WITH OBSERVATIONS**（非 UTF-8 二进制帧已安全忽略并保持连接；单元/真实 WebSocket 集成测试与双版本门禁通过；仅存既有 flaky 与按要求未触碰的范围外事项）

## 一、修复内容（`logs/03_source_diff.txt`、`logs/20_audit.txt`）

问题（上一专项已复现，`logs/22_nonutf8_bytes_observation.txt` 旧证据在基线分支）：`_on_message()` 中 `json.loads(raw)` 对非 UTF-8 `bytes` 帧抛 `UnicodeDecodeError`（不是 `JSONDecodeError`），异常向上传播导致 `_connect_once()` 退出并触发重连。

修复（仅新增 8 行，`src/agent/executor/client.py`）：

```python
        except UnicodeDecodeError as exc:
            # 非 UTF-8 二进制帧在 json.loads 解码阶段就会失败（不属于 JSONDecodeError）。
            # 忽略该帧并保持连接；日志只记固定文案与异常类型，绝不记录原始 bytes/异常详情。
            logger.warning(
                "收到非 UTF-8 编码的云端消息，忽略（错误类型：%s）",
                type(exc).__name__,
            )
            return
```

对应目标逐条核对：
1. 捕获 `UnicodeDecodeError` ✅（只新增该精确异常类型，未捕获宽泛 `Exception`；现有 `JSONDecodeError` 分支保持原样）。
2. 记录固定文案 + 异常类型 ✅（`收到非 UTF-8 编码的云端消息，忽略（错误类型：UnicodeDecodeError）`，与 JSONDecodeError 文案明确区分但风格一致）。
3. 绝不记录原始 bytes / 异常详情 / payload ✅（只传 `type(exc).__name__`）。
4. 忽略当前非法帧 ✅（`return`）。
5. 保持当前连接 ✅（真实 WS 集成：同一连接后续收到两条 `agent.cancelled` 真实回执，`device.register` 仅 1 次，无重连）。
6. 后续合法消息正常处理 ✅（同上线真实回执验证）。
7. 正常 JSON 消息处理不变 ✅（单测覆盖合法 JSON `str` 与 `bytes` 均走原解析/分发路径）。
8. `task.error` 语义不变 ✅（未触碰该段代码；未修改 URL 日志、未知消息 DEBUG 日志、云端 WS 代码、任务执行/取消状态机）。

## 二、新增单元测试（`tests/unit_tests/test_executor_client_nonutf8_frame_handling.py`，4 passed × 两版本）

| 用例 | 内容 |
|---|---|
| `test_non_utf8_bytes_frame_is_ignored_and_log_redacted[frame_token_marker]` | 非 UTF-8 bytes 帧含 `NONUTF8_FRAME_SECRET_91a2`；先 `pytest.raises(UnicodeDecodeError)` 证明触发路径；调用真实 `_on_message`；caplog 含固定文案+`UnicodeDecodeError`，且不含标记、`input_value`、`errors.pydantic.dev`、`codec`、`can't decode`、`byte 0x`、`Traceback`、`token`、`payload`、`agent.run` |
| `test_non_utf8_bytes_frame_is_ignored_and_log_redacted[payload_marker]` | 非 UTF-8 bytes 帧含 `NONUTF8_PAYLOAD_SECRET_72b4` 与 `NONUTF8_FRAME_SECRET_91a2`；同上断言 |
| `test_valid_json_str_and_bytes_still_use_normal_parsing` | 合法 JSON `str` 与 `bytes` 各一条（未知类型）→ 不出现两种解析失败告警，正常走 DEBUG「未处理的下行消息：some.unknown.type」两次 |
| `test_unexpected_exception_is_not_swallowed` | monkeypatch `json.loads` 抛 `ValueError` → 异常照常向上抛出（不被宽泛捕获掩盖），无任何解析失败告警 |

**首次失败保留**：首次运行 `logs/01_new_unit_312_first_fail.txt`（`1 failed, 3 passed`）——参数 `payload_marker` 的旧夹具（`\xff\xfe` BOM + 偶数长度内容）被 `json.loads` 按 utf-16-le 偶然解码成功而抛 `JSONDecodeError`，未走 `UnicodeDecodeError` 路径；已改为非法 UTF-8 起始字节 `b"\xff"` 的夹具并保留 `pytest.raises(UnicodeDecodeError)` 断言，重跑两版本均 **4 passed**（`logs/01_new_unit_312.txt`、`01_new_unit_311.txt`）。首次失败日志未覆盖。

## 三、真实 WebSocket 集成测试（`tests/integration_tests/test_executor_client_nonutf8_frame_handling.py`，1 passed × 两版本）

真实本地 TCP WebSocket 服务端（`websockets.serve`，`127.0.0.1:0`）+ 真实 `ExecutorClient`（真实 `ws_connect` / `_connect_once` / 真实 binary frame），未 mock `_on_message`；连接存活以真实合法消息回执为证，不靠捕获异常：

1. 启动本地 WS 服务端与真实 `ExecutorClient`；
2. 服务端收到真实 `device.register`（断言 `payload.device_id`）；
3. 返回 `device.registered`；
4. 发送一条非 UTF-8 binary frame（`b"\xff\xfe\x00\n"` + 含 `NONUTF8_FRAME_SECRET_91a2`、`NONUTF8_PAYLOAD_SECRET_72b4` 的非法内容，测试先证明 `json.loads` 抛 `UnicodeDecodeError`）；
5. 等待 0.4s（断言期间连接未断，客户端无异常退出）；
6. 发送合法 `agent.cancel`（`run_id=run_nonutf8_probe_1`）；
7. 收到真实 `agent.cancelled` 回执 #1（payload 精确等于 `{"run_id": "run_nonutf8_probe_1", "stopped": false}`）；
8. 再发送一条合法 `agent.cancel`（`run_id=run_nonutf8_probe_2`）→ 收到真实 `agent.cancelled` 回执 #2（`{"run_id": "run_nonutf8_probe_2", "stopped": false}`）→ 后续处理正常；
9. 服务端正常 `close()`，客户端 `_connect_once()` 正常返回；
10. 断言：服务端 handler 无异常；`device.register` 仅收到 1 次（无重连）；`_registered is False`、`_log_flush_task is None`、无残留未完成任务、事件循环异常处理器零事件；客户端日志固定告警恰好 1 次（`收到非 UTF-8 编码的云端消息，忽略（错误类型：UnicodeDecodeError）`），且不含原始标记、`codec`/`can't decode`/`byte 0x`（异常详情）、`token`/`payload`、`Traceback`、`UnicodeDecodeError:` 详情。

客户端完整日志（`logs/21_client_full_log.txt`，3 行）：
```
INFO agent.executor.client 正在连接云端：ws://127.0.0.1:<port>/ws/executor（设备 exec_nonutf8_itest_dev）
INFO agent.executor.client 注册成功：exec_nonutf8_itest_dev，共 6 项能力
WARNING agent.executor.client 收到非 UTF-8 编码的云端消息，忽略（错误类型：UnicodeDecodeError）
```
（`logs/22_final_integration_with_log_dump.txt` 为带日志落盘复跑结果 1 passed exit 0。）

## 四、安全验证（`logs/23_sensitive_marker_grep.txt`）

检索词：`NONUTF8_FRAME_SECRET_91a2`、`NONUTF8_PAYLOAD_SECRET_72b4`、`input_value`、`errors.pydantic.dev`：
- **修复后客户端完整日志 `21_client_full_log.txt`**：两个伪造标记 / `input_value` / `errors.pydantic.dev` **零命中**；无原始 bytes、无 `UnicodeDecodeError` 异常详情（无 `codec`/`can't decode`/`byte 0x`）、无意外 payload/token 打印、无 Traceback 或未处理异常。唯一含「非 UTF-8」的行是固定告警文案本身（`收到非 UTF-8 编码的云端消息，忽略（错误类型：UnicodeDecodeError）`）。
- **修复后全部测试与门禁运行日志**（`01_new_unit_312/311`、`02_new_integration_312/311`、`22`、`10`–`16`）：零命中。
- 全量日志目录唯一命中：`03_source_diff.txt`（测试源码中伪造标记常量定义）与 `01_new_unit_312_first_fail.txt`（保留的修复前首次失败输出，pytest 回显测试夹具字面量）——均非客户端运行日志。

## 五、完整质量门禁（Python 3.12 / 3.11，`logs/`）

| 命令 | Python 3.12 | Python 3.11 |
|---|---|---|
| `ruff check .` | PASS（`All checks passed!`）`logs/10_ruff_312.txt` | PASS `logs/10_ruff_311.txt` |
| `mypy --strict src/` | PASS（`Success: no issues found in 108 source files`）`logs/11_mypy_312.txt` | PASS（108 files）`logs/11_mypy_311.txt` |
| `uvx codespell --ignore-words=.codespellignore README.md src/ tests/` | PASS exit 0 `logs/12_codespell_312.txt` | PASS exit 0 `logs/12_codespell_311.txt` |
| 新增单元测试 | **4 passed** `logs/01_new_unit_312.txt` | **4 passed** `logs/01_new_unit_311.txt` |
| 新增真实 WS 集成测试 | **1 passed** `logs/02_new_integration_312.txt` | **1 passed** `logs/02_new_integration_311.txt` |
| 执行器相关单测（`test_executor_capability_agent.py`、`test_log_spool.py`、`test_executor_client_raw_frame_log_redaction.py`、新单测） | **15 passed** `logs/13_related_unit_312.txt` | **15 passed** `logs/13_related_unit_311.txt` |
| 全部单元测试 `pytest tests/unit_tests -q` | **470 passed** `logs/14_unit_312.txt` | **470 passed** `logs/14_unit_311.txt` |
| 全部集成测试 `pytest tests/integration_tests -q -rs` | **1 failed, 111 passed, 3 skipped**（既有 flaky，`logs/15_integration_312.txt`） | **1 failed, 111 passed, 3 skipped, 1 error**（同既有 flaky + teardown CancelledError，`logs/15_integration_311.txt`） |
| 全量 `pytest tests -q` | **582 passed, 3 skipped** exit 0 `logs/16_full_312.txt` | **582 passed, 3 skipped** exit 0 `logs/16_full_311.txt` |

- 首次失败均保留：`logs/01_new_unit_312_first_fail.txt`（夹具问题，见 §二）；`logs/15_integration_312.txt`、`15_integration_311.txt`（既有 flaky，见 §六）。
- SKIPPED 3 项（未计 PASS）：`test_hardening.py:241` 未设 `XIAOXIAO_PG_URL`×1；`test_real_agent_smoke.py:73/97` 未设 `XIAOXIAO_REAL_AGENT=1`×2。

## 六、Flaky 首次失败与基线 `abeeebe` 对照

唯一 flaky：`tests/integration_tests/test_full_loop.py::test_auto_approved_task_dispatch_is_idempotent`（既有调度竞态：`AssertionError: 任务 … 在 15.0s 内没有进入终态，最后状态：running`；3.11 另伴随 anyio teardown `CancelledError`）。本次改动仅涉及 `_on_message` 解析与执行器客户端测试，未触碰调度器。

| 项 | 当前分支 | 基线 `abeeebe87024f830c0ab1a3684e0c1c1197ac2bf`（`git archive` 隔离副本） |
|---|---|---|
| 该用例隔离重复 10 次 | **4 失败 / 6 通过**（失败 run 4,7,8,9；`logs/30_flake_isolated_branch.txt`） | **5 失败 / 5 通过**（失败 run 3,4,6,7,8；`logs/31_flake_isolated_baseline.txt`） |
| 集成重跑 3 次（3.12） | 1 次通过（112 passed, 3 skipped）；2 次同用例失败（`logs/33_rerun_summary.txt`、`33_integration_rerun_1..3.txt`） | — |
| 全量重跑 2 次 | 3.12：1 次同用例失败、1 次通过；3.11：1 次通过、1 次同用例失败（`logs/33_rerun_summary.txt`、`34/35_*`） | — |

结论：**既有 flaky，当前分支（4/10 失败）与基线（5/10 失败）失败率相当且均复现**，非本次修复引入；首次失败日志全部保留，未以重跑成功覆盖。

## 七、NOT RUN / SKIPPED

- NOT RUN：连接真实生产云端/真实 LLM 的端到端执行（联网/产生费用）；其余范围外事项（URL 日志、未知消息 DEBUG 日志、`task.error`）按任务要求未改动、不在本次验证范围。
- SKIPPED：`XIAOXIAO_PG_URL`×1、`XIAOXIAO_REAL_AGENT`×2（未计 PASS）。

## 八、证据索引（`artifacts/executor-client-nonutf8-frame-handling/`，共 35 个文件）

- `logs/00_preconditions.txt`（分支/基线/各生产与 PR 分支远端 SHA/环境/uv 双版本）
- `logs/01_new_unit_312_first_fail.txt`（首次失败保留）、`01_new_unit_{312,311}.txt`、`02_new_integration_{312,311}.txt`
- `logs/03_source_diff.txt`（相对基线完整源码与测试 diff）
- `logs/10_ruff_{312,311}.txt`、`11_mypy_{312,311}.txt`、`12_codespell_{312,311}.txt`、`13_related_unit_{312,311}.txt`、`14_unit_{312,311}.txt`、`15_integration_{312,311}.txt`、`16_full_{312,311}.txt`
- `logs/20_audit.txt`（修复后 `_on_message` 代码、修改范围、捕获异常类型审计）
- `logs/21_client_full_log.txt`（真实集成测试完整客户端日志）、`22_final_integration_with_log_dump.txt`
- `logs/23_sensitive_marker_grep.txt`（敏感标记检索结果）
- `logs/30_flake_isolated_branch.txt`、`31_flake_isolated_baseline.txt`、`33_rerun_summary.txt`、`33_integration_rerun_{1,2,3}.txt`、`34_full_rerun_312_{1,2}.txt`、`35_full_rerun_311_{1,2}.txt`
- 无 `.pyc`/`__pycache__`、无真实 Token/用户数据进入证据目录；`uv.lock` 已还原未提交。

## 九、提交与合规

- 仅提交/修改分支 `fix/executor-client-nonutf8-frame-handling-20261224`。
- 修改文件：`src/agent/executor/client.py`（+8 行）、`tests/unit_tests/test_executor_client_nonutf8_frame_handling.py`（新）、`tests/integration_tests/test_executor_client_nonutf8_frame_handling.py`（新），加报告与证据；相对基线共 3 个代码/测试文件 +325 行。
- 未修改 `task.error` 上报语义、URL 日志脱敏策略、未知消息类型 DEBUG 日志、云端 WebSocket 代码、其他任务执行/取消状态机。
- 未修改 main（`dce76297`）、PR #12 生产分支（`5779f15c`）、PR #11（`a2ff482`）、PR #16（`289dc754`）、PR #22（`8e442cda`）、WS 脱敏分支（`724ae9af`）、ws 非法 JSON 修复分支（`c2398598`）、上一执行器脱敏分支（`abeeebe8`）；未创建 PR、未合并、未改任何 PR 状态。
