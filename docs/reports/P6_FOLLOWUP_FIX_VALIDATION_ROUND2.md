# P6 后续修复第二轮独立回归验证报告

- 验证分支：`fix/p6-finalize-result-write-race-20261225`
- **实际 HEAD**：`83d72e41838ee8cc1c8c3477acbc648e62488b2d`
- 本轮新增提交：`83d72e41838ee8cc1c8c3477acbc648e62488b2d`（`test: align delivery failure assertion with redacted errors`，仅改 `tests/unit_tests/test_orchestrated_dispatcher.py`，+3/−1）
- 基线分支：`feat/agents-result-verification-20261225`（基线 HEAD `a89f4db2442697ce95143a961a7b954436a86a4a`）
- HEAD 核验：本地 HEAD == 远端分支 HEAD == `83d72e41838ee8cc1c8c3477acbc648e62488b2d`；确认包含 `83d72e4` 与上一轮被验证提交 `7218dca210686c220099ffc97bc6841f2e580b19`（`git merge-base --is-ancestor` 均为 yes）。
- 验证环境：独立 worktree `~/myAgent-p6-fixvalid-r2`；macOS 14.8.9 arm64；Python 3.12.12 / 3.11.15。
- 验证纪律：未修改任何生产代码；未修改任何测试代码（本轮验证期间 `tests/` 零改动）；未 cherry-pick / rebase / merge；未改 `main` 或其他分支（远端 `main` 仍 `dce76297ec15a963e943ee26598eb7d37e8e90ed`，基线仍 `a89f4db2442697ce95143a961a7b954436a86a4a`）；未创建 PR；仅提交本报告与验证证据到当前验证分支。

## 一、逐项门禁结果

### 步骤一：单独运行旧测试

| Python | 命令 | 结果 | 日志 |
|---|---|---|---|
| 3.12.12 | `pytest tests/unit_tests/test_orchestrated_dispatcher.py::test_zero_delivery_exit_zero_fails_subtask_and_blocks_dependents -v` | **PASS**（1 passed） | `logs/01_single_test_312_first_run.txt` |
| 3.11.15 | 同上 | **PASS**（1 passed） | `logs/01_single_test_311.txt` |

### 步骤二：三个指定单元测试文件

| Python | 结果 | 日志 |
|---|---|---|
| 3.12.12 | **PASS**（73 passed） | `logs/02_required_unit_312.txt` |
| 3.11.15 | **PASS**（73 passed） | `logs/02_required_unit_311.txt` |

### 步骤三：完整门禁（Python 3.12.12）

| 检查 | 结果 | 日志 |
|---|---|---|
| 全量单元测试 `pytest tests/unit_tests -q` | **PASS**（514 passed） | `logs/06_unit_312.txt` |
| 全量集成测试 `pytest tests/integration_tests -q -rs` | **PASS**（116 passed, 3 skipped） | `logs/07_integration_312.txt` |
| 全量测试 `pytest tests -q` | **PASS**（630 passed, 3 skipped） | `logs/08_full_312.txt` |
| `ruff check .` | **PASS**（All checks passed! exit 0） | `logs/03_ruff_312.txt` |
| `mypy --strict src/` | **PASS**（Success: no issues found in 108 source files） | `logs/04_mypy_312.txt` |
| `codespell` | **PASS**（exit 0） | `logs/05_codespell_312.txt` |

### 步骤三：完整门禁（Python 3.11.15）

| 检查 | 结果 | 日志 |
|---|---|---|
| 全量单元测试 | **PASS**（514 passed） | `logs/06_unit_311.txt` |
| 全量集成测试 | **PASS**（116 passed, 3 skipped） | `logs/07_integration_311.txt` |
| 全量测试 | **PASS**（630 passed, 3 skipped） | `logs/08_full_311.txt` |
| `ruff check .` | **PASS**（All checks passed! exit 0） | `logs/03_ruff_311.txt` |
| `mypy --strict src/` | **PASS**（108 source files） | `logs/04_mypy_311.txt` |
| `codespell` | **PASS**（exit 0） | `logs/05_codespell_311.txt` |

### 补充：上一轮三项修复的独立验证测试复跑

上一轮新增的验证证据测试 `artifacts/p6-followup-validation/tests/test_p6_followup_validation.py`（6 用例：并发收口数据一致性、敏感内容泄露、DEBUG 数据库日志）在本轮 HEAD 上复跑：
- 3.12：**6 passed**（`logs/10_round1_validation_tests_312.txt`）
- 3.11：**6 passed**（`logs/10_round1_validation_tests_311.txt`）

说明本轮仅更新了既有测试断言，生产代码与上一轮被验证的 `7218dca` 一致（`git diff --stat 7218dca..HEAD -- src tests` 仅 `tests/unit_tests/test_orchestrated_dispatcher.py | 4 +++-`）。

## 二、本轮测试断言确认（5 条全部满足）

更新后的测试：`tests/unit_tests/test_orchestrated_dispatcher.py::test_zero_delivery_exit_zero_fails_subtask_and_blocks_dependents`（证据见 `logs/09_assertion_verification.txt`，含源码行与提交 diff）：

```python
assert task.status == TaskStatus.FAILED.value
assert [row.status for row in subtasks] == ["failed", "blocked"]
assert "交付验收失败" in (subtasks[0].error or "")
assert "Agent 明确表示无法读取或访问所需输入" in (subtasks[0].error or "")
assert "无法真实读取" not in (subtasks[0].error or ""), "错误字段不得回显 Agent 原始产出"
assert "无法真实读取" in (subtasks[0].result or ""), "原始产出仍应保存在受控结果字段"
assert len(adapter.calls) == 1, "上游交付失败后不得启动依赖阶段"
assert len(runs) == 1
assert runs[0].status == AgentRunStatus.COMPLETED.value
assert runs[0].exit_code == 0, "保留进程真实结果，不伪造 AgentRun 失败"
```

| # | 确认项 | 测试断言 / 结果 |
|---|---|---|
| 1 | `subtask.error` 含固定失败原因 | 断言 `交付验收失败` + `Agent 明确表示无法读取或访问所需输入`（固定安全原因）；测试 PASS |
| 2 | `subtask.error` 不含原始 Agent 输出 | 断言 `"无法真实读取" not in subtask.error`（原始输出短语）；测试 PASS |
| 3 | `subtask.result` 保留原始输出 | 断言 `"无法真实读取" in subtask.result`；测试 PASS |
| 4 | 下游子任务仍被阻断 | 断言子任务状态为 `["failed", "blocked"]` 且 `len(adapter.calls) == 1`；测试 PASS |
| 5 | `AgentRun` 仍保留真实状态和 `exit_code` | 断言 `runs[0].status == completed` 且 `runs[0].exit_code == 0`；测试 PASS |

## 三、首次失败记录

- 本轮所有门禁均**首次运行即通过**（包括步骤一单独运行的旧测试、三个指定测试文件、全量测试及 ruff/mypy/codespell，Python 3.12 与 3.11 均如此）。
- **本轮无首次失败，无重试覆盖**：`logs/01_single_test_312_first_run.txt` 即首次运行日志（1 passed，exit 0）；`logs/02_required_unit_312.txt` 首次运行 73 passed。所有日志均为首次执行输出，未删除/覆盖任何失败记录。
- 上一轮（提交 `7218dca` 时）的既有回归失败（`test_zero_delivery_exit_zero_fails_subtask_and_blocks_dependents` 断言旧文案）已由本轮提交 `83d72e4` 对齐修复；上一轮失败日志仍保留在历史提交 `79515c8` 的 `artifacts/p6-followup-validation/logs/01_required_unit_312_first_run.txt`。

## 四、跳过项目及原因

**SKIPPED（3 项，不计入 PASS，与基线/上一轮一致，均为环境/授权开关）**：
1. `tests/integration_tests/test_hardening.py:241`：未提供 `XIAOXIAO_PG_URL`（PG 验证需显式开启）。
2. `tests/integration_tests/test_real_agent_smoke.py:73`：设置 `XIAOXIAO_REAL_AGENT=1` 才跑真实 Agent（会真花钱、要联网）。
3. `tests/integration_tests/test_real_agent_smoke.py:97`：同上。

**NOT RUN**：真实付费 LLM/CLI Agent（规则不主动消耗额度）；真实 PG / 生产 ECS / 真实用户数据（未连接）；独立 TCP/uvicorn 进程并发验证（本轮为回归门禁验证，沿用既有 SQLite 测试环境）。

## 五、最终结论

**PASS WITH OBSERVATIONS**

- 回归门禁**全部恢复通过**：Python 3.11 / 3.12 下单独旧测试 PASS、指定 3 个测试文件 73 passed、全量单元 514 passed、全量集成 116 passed / 3 skipped、全量测试 630 passed / 3 skipped、ruff/mypy --strict/codespell 全部 exit 0；无失败项，无阻塞项。
- 断言语义五项确认全部满足；上一轮三项修复的 6 条独立验证测试在两版本复跑仍全部通过。
- 观察项仅为既有 3 项环境/授权 SKIPPED 与真实付费 Agent NOT RUN（均不计为 PASS），无代码/测试缺陷观察项；无需新增修复。

（本报告与验证证据仅新增 `docs/reports/P6_FOLLOWUP_FIX_VALIDATION_ROUND2.md` 与 `artifacts/p6-followup-validation-round2/`，未修改任何生产代码或测试代码。）
