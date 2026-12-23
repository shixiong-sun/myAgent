# PR #21 生产迁移门禁与部署可靠性 — 独立验证报告（第四轮复验）

- 仓库：https://github.com/shixiong-sun/myAgent
- PR：https://github.com/shixiong-sun/myAgent/pull/21（验证时为 **Draft**）
- **本轮实际检出的生产提交：`bc05b76d9dd3cb5b1cd421ad8e778fd48cba785d`**（`gh pr view 21` headRefOid = `refs/pull/21/head` = 实际 `git rev-parse HEAD`；未用旧提交 `6c7578bc` 代替）
- 生产分支：`fix/production-migration-readiness-and-deploy-docs-20261223`
- 基线：`aa63423d903b5138ef6f2b4055d7a39f501fa6cf`
- 验证分支：`test/pr21-production-migration-readiness-20261223`（已 rebase 到 `bc05b76d` 之上；远端 HEAD 见最终回复）
- 验证时间：2026-12-24 01:22–01:36（Asia/Shanghai）
- 未修改生产分支、未合并 PR、未改 main、未连接生产 ECS / 生产 PostgreSQL / 真实用户数据。
- 本轮原始证据：`artifacts/pr21-production-migration-readiness/round4/`（命令日志 `round4/logs/`、SQLite `round4/db/`、PG `round4/postgres/`、复跑脚本 `round4/scripts/`、CI `round4/ci_runs.json` / `ci_jobs_steps.json` / `ci_full_log.txt`）。日志中的测试令牌/密码在入库前替换为 `<TEST_API_TOKEN>` / `<TEST_DEVICE_TOKEN>` / `<TEST_PG_PASSWORD>` / `<REDACTED_FAKE_PASSWORD>`。
- 前三轮（`911131b`、`b43889f`、`6c7578bc`）完整记录保留在文末，只追加不改写。

## 0. 第四轮结论摘要

| 项 | 结果 |
|---|---|
| 生产提交 SHA 校验 | **PASS**：`git rev-parse HEAD` = `bc05b76d9dd3cb5b1cd421ad8e778fd48cba785d` = PR head = `refs/pull/21/head`；`git status --short` 干净（`round4/logs/00_preconditions.txt`） |
| A `test_recovered_retry.py::test_terminal_run_not_overwritten_and_no_retry` | **PASS**（exit 0，`1 passed in 1.04s`） |
| B `test_result_receipts.py::test_recovery_does_not_override_terminal_run_state` | **PASS**（exit 0，`1 passed in 0.82s`） |
| C `test_result_outbox.py::test_outbox_stats_exposes_pending_metrics` | **PASS**（exit 0，`1 passed in 0.61s`） |
| 本轮改动范围 | **仅 3 个测试文件**（+20 / −10），`src/ migrations/ apps/ scripts/ pyproject.toml deploy/ .github/` 零改动；无运行时行为放宽 |
| Ruff（`ruff check .`） | **PASS**：exit 0，`All checks passed!` |
| mypy `--strict src/` | **PASS**：exit 0，`Success: no issues found in 112 source files` |
| codespell | **PASS**：exit 0 |
| 单元测试 | **PASS**：**571 passed**（第三轮为 3 failed / 568 passed） |
| 集成测试 | **PASS**：111 passed / 3 skipped |
| 全量测试 `pytest tests` | **PASS**：exit 0，**682 passed / 3 skipped** |
| 第三轮已通过项回归 | **PASS**：D1 Ruff；D7+D8 测试 19 passed；D2 20/20；SQLite 8/8；PostgreSQL 6/6 |
| CI（run `51393084172`，headSha = `bc05b76d`） | **PASS**：Python 3.11 与 3.12 两个 job 全部步骤 success（ruff / mypy / codespell / pytest），最终 conclusion = **success** |
| 新发现问题 | **无** |
| VM systemd 部署 / Docker 重建 | **NOT RUN**（本轮按要求不重复） |

### 第四轮状态计数

| 组 | PASS | FAIL | BLOCKED | NOT RUN | SKIPPED |
|---|---|---|---|---|---|
| 三个专项测试（A/B/C） | 3 | 0 | 0 | 0 | 0 |
| 质量门禁 6 条命令 | 6 | 0 | 0 | 0 | 0 |
| 运行时未放宽核对 | 1 | 0 | 0 | 0 | 0 |
| 第三轮回归（D1/D7/D8/D2/20x/SQLite/PG） | 6 | 0 | 0 | 0 | 0 |
| CI | 1 | 0 | 0 | 0 | 0 |
| VM systemd 部署 / Docker | 0 | 0 | 0 | 2 | 0 |
| **合计** | **17** | **0** | **0** | **2** | **3**（集成测试内条件跳过，未计入 PASS） |

**是否建议 PR #21 转 Ready：建议（YES）。**
三个基线测试已按当前运行时契约修正并通过；全量测试本地与 CI（Python 3.11 + 3.12）全绿；Ruff / mypy strict / codespell 全绿；第三轮全部结论未被破坏；本轮未放宽任何运行时行为。

---

## 1. 环境与前置记录

| 项 | 值 |
|---|---|
| 宿主 | macOS 14.8.9（Apple M1），cwd `~/myAgent-pr21` |
| Python / 依赖 | `.venv` Python 3.12.12 |
| ruff / mypy | ruff 0.15.5 / mypy 1.19.1 |
| codespell | `uvx codespell` |
| PostgreSQL | 16.16（`postgres:16-alpine`，Lima VM `myagent-p20` 内，宿主 `127.0.0.1:15432`） |

前置记录（原文见 `round4/logs/00_preconditions.txt`）：

```
=== git rev-parse HEAD ===
bc05b76d9dd3cb5b1cd421ad8e778fd48cba785d
=== git status --short ===
(end)
=== PR head ===
bc05b76d9dd3cb5b1cd421ad8e778fd48cba785d fix/production-migration-readiness-and-deploy-docs-20261223 draft=true
=== refs/pull/21/head ===
bc05b76d9dd3cb5b1cd421ad8e778fd48cba785d	refs/pull/21/head
=== date ===
2026-12-24T01:22:32+08:00
```

本轮相对第三轮 HEAD（`6c7578bc`）的全部差异（`git diff --stat 6c7578bc..bc05b76d`）：

```
 tests/unit_tests/test_recovered_retry.py | 14 ++++++++------
 tests/unit_tests/test_result_outbox.py   |  1 +
 tests/unit_tests/test_result_receipts.py | 15 +++++++++++----
 3 files changed, 20 insertions(+), 10 deletions(-)
```

三个提交：`251bfac`（align late terminal receipt expectation with conflict policy）、`4af3d17`（assert conflicting terminal receipt is rejected and dead-lettered）、`bc05b76`（include dead-letter count in outbox stats expectation）。

---

## 2. 三个测试专项验证

| 项 | 命令 | 退出码 | 结果 | 日志 |
|---|---|---|---|---|
| A | `pytest tests/unit_tests/test_recovered_retry.py::test_terminal_run_not_overwritten_and_no_retry -q` | 0 | 1 passed in 1.04s | `01_A_recovered_retry.txt` |
| B | `pytest tests/unit_tests/test_result_receipts.py::test_recovery_does_not_override_terminal_run_state -q` | 0 | 1 passed in 0.82s | `02_B_result_receipts.txt` |
| C | `pytest tests/unit_tests/test_result_outbox.py::test_outbox_stats_exposes_pending_metrics -q` | 0 | 1 passed in 0.61s | `03_C_result_outbox.txt` |

### 2.1 A — recovered_retry

修改前：断言迟到冲突结果会生成回执并进入 `reconcile_error`（旧行为）。修改后：改为直接调用 `ResultReceiptService.accept_terminal_result(...)`，断言 `decision.accepted is False`、`decision.reason == "该 run 已有不同的历史终态结果"`，并保留 `snap["intents"] == []`、run/subtask 仍为 `timeout`，新增 `snap["receipts"] == []`（不创建第二条回执）。→ 与要求一致：冲突终态被拒绝、不创建回执、run/subtask 保持 timeout、不产生 RetryIntent。运行时拒绝逻辑位于 `src/agent/services/result_receipts.py:246-260`（`reason="该 run 已有不同的历史终态结果"`），未被本轮修改。

### 2.2 B — result_receipts

修改后断言：`_receipt(factory, "rid_late") is None`（不创建冲突回执）、`_acks(connected_device) == []`（不 ACK）、设备收到的 `AGENT_RESULT_REJECTED` 恰好 1 条且 `payload.result_id == "rid_late"`；run/subtask 仍为 `timeout`。运行时路径：`ws.py:428` 调 `accept_terminal_result` → `ws.py:446-462` 在 `decision.accepted=False` 时记录日志并调用 `_send_result_rejected(...)` 后直接 return（不 ACK、不结算）；`_send_result_rejected` 注释明确「执行端将其转入死信，停止无意义重发」（`ws.py:202-226`）。→ 与要求一致。

### 2.3 C — result_outbox

修改后仅在空 outbox 期望字典中补 `"dead_letter_results": 0`；其余断言不变：`pending_results == 1`、`delivery_attempts == 2`、`oldest_pending_age_seconds is not None` 且 `>= 0`。运行时 `AgentTerminalResultOutbox.stats()`（`src/agent/executor/result_outbox.py:323-346`）返回 `pending_results` / `dead_letter_results`（`dead_letter_at IS NOT NULL` 计数）/ `oldest_pending_age_seconds` / `delivery_attempts`。→ 与要求一致：dead_letter_results 正确返回、空 outbox 为 0、pending/attempts/oldest age 仍正确。

### 2.4 性质判断

三个测试失败均属**测试契约过期**（断言停留在 F6 冲突拒绝策略落地之前的旧行为，以及 `stats()` 尚未包含死信计数时的旧字典），不是运行时回归。本轮提交只更新测试期望，使其与既有运行时实现一致；未放宽、未删除任何保护性断言（实际上 A/B 断言比旧版更严格：从「有回执且 reconcile_error」变为「必须无回执、必须无 ACK、必须收到 REJECTED」）。

---

## 3. 全量质量门禁

| 命令 | 退出码 | 结果 | 日志 |
|---|---|---|---|
| `ruff check .` | 0 | `All checks passed!` | `04_ruff.txt` |
| `mypy --strict src/` | 0 | `Success: no issues found in 112 source files` | `05_mypy.txt` |
| `uvx codespell --ignore-words=.codespellignore README.md src/` | 0 | 干净 | `06_codespell.txt` |
| `pytest tests/unit_tests/test_migration_readiness.py tests/unit_tests/test_b5_reliability.py -q` | 0 | 19 passed | `07_d7_d8_tests.txt` |
| `pytest tests/unit_tests -q` | 0 | **571 passed**（57.41s） | `08_unit_tests.txt` |
| `pytest tests/integration_tests -q -rs` | 0 | **111 passed, 3 skipped**（27.74s） | `09_integration_tests.txt` |
| `pytest tests -q` | 0 | **682 passed, 3 skipped**（79.56s） | `10_full_suite.txt` |

集成的 3 个 skipped（未计入 PASS）：`test_hardening.py:241` 未提供 `XIAOXIAO_PG_URL` ×1；`test_real_agent_smoke.py:73/97` 未设 `XIAOXIAO_REAL_AGENT=1` ×2。
与第三轮对比：单元测试由 `3 failed / 568 passed` → `571 passed`；全量由 `3 failed / 679 passed / 3 skipped` → `682 passed / 3 skipped`；未使用 skip 或放宽断言绕过。

---

## 4. 运行时未放宽核对

`git diff --stat 6c7578bc..bc05b76d -- src migrations apps scripts pyproject.toml deploy .github` → **空输出**（`11_runtime_diff.txt`），即本轮只改了 3 个测试文件，以下运行时行为均未改动：

| 行为 | 位置（本轮均未改） | 核对 |
|---|---|---|
| 终态冲突保护 | `src/agent/services/result_receipts.py:200-260`（历史终态不一致 → `accepted=False`、`该 run 已有不同的历史终态结果`） | 未放宽 |
| ResultReceipt 持久化规则 | `result_receipts.py` 按 `result_id` 幂等、`run_id` 唯一冲突拒绝 | 未放宽 |
| WebSocket ACK / REJECTED 规则 | `src/agent/api/routes/ws.py:446-462` 拒绝时不 ACK、发送 `AGENT_RESULT_REJECTED` 并 return | 未放宽 |
| Outbox 死信统计 | `src/agent/executor/result_outbox.py:323-346` 返回 `dead_letter_results` | 未放宽（该字段在 `6c7578bc` 已存在） |

未发现任何运行时代码变化。

---

## 5. CI 验证（本轮 HEAD）

- Workflow Run ID：**51393084172**（event `pull_request`，headSha `bc05b76d9dd3cb5b1cd421ad8e778fd48cba785d`，created 2026-12-23T17:21:12Z）
- 最终 conclusion：**success**
- 证据：`round4/ci_runs.json`、`round4/ci_jobs_steps.json`、`round4/ci_full_log.txt`

| Job | ruff | mypy | codespell (README/src) | pytest | Job conclusion |
|---|---|---|---|---|---|
| 单元测试 (ubuntu-latest, 3.12) | success（`All checks passed!`） | success（`Success: no issues found in 112 source files`） | success / success | success：**681 passed, 4 skipped**（104.37s） | **success** |
| 单元测试 (ubuntu-latest, 3.11) | success（`All checks passed!`） | success（`Success: no issues found in 112 source files`） | success / success | success：**681 passed, 4 skipped**（118.59s） | **success** |

`gh run list --commit bc05b76d` 只有这一个 CI run（未引用旧 SHA 的 CI）。CI 的 4 个 skip = 本地的 3 个 + `test_capabilities.py::test_process_list_real`（`sys.platform != "darwin"` 时跳过，见 `test_capabilities.py:53`）；因此 Linux 上 681 passed 与本地 macOS 682 passed 的 1 条差异已定位，非失败。

---

## 6. 第三轮已通过项回归确认

| 项 | 本轮复核方式 | 结果 |
|---|---|---|
| D1 Ruff | 全项目 `ruff check .` exit 0 | PASS |
| D7 迁移拒绝启动错误处理 | `test_migration_readiness.py` 11 个用例全部通过（与 B5 合并跑 19 passed） | PASS |
| D8 Alembic logger 污染 | `test_b5_reliability.py` 8 个用例全部通过（19 passed 含其上） | PASS |
| D2 20 次稳定性 | 指定用例连跑 20 次 → **20/20**（每次 `1 passed`，0.92s 左右；`12_d2_test_20x.txt`） | PASS |
| SQLite 迁移门禁核心行为 | 重跑真实 uvicorn 场景：A 未迁移拒绝（exit 3、0 表）→ B 迁移后 200（26 表、`status=current`）→ C 旧 revision 拒绝（`status=out_of_date`）→ D 未知 revision 拒绝 → E 空版本表拒绝 → F 运行期 200→503→200 → G1 开发环境 200 `not_required` 25 表无 `alembic_version` → G2 删列后重启补回 | PASS（8/8，`round4/db/`、`13_sqlite_scenarios.txt`、`14_sqlite_dev_compat.txt`） |
| PostgreSQL 16 迁移门禁核心行为 | A 未迁移拒绝（0 表）→ B 迁移后 200（30 表、`d0e1f2a3b4c5`）→ C 旧 revision 拒绝（`status=out_of_date`）→ D 运行期 200→503→200 → 断库 `/health` 503 `unavailable`、断库期间启动 exit 3、恢复后 200 → 40/80/120 次 health 连接数恒定（2/2/2/2），停止后 0；错密码日志不泄漏密码 | PASS（6/6，`round4/postgres/`、`15_pg_scenarios.txt`、`16_pg_db_down.txt`、`17_pg_conn_stability.txt`） |
| VM systemd 部署 | 本轮未重复 | **NOT RUN** |
| Docker Compose 重建 | 本轮未重复 | **NOT RUN** |

运行时零改动（§4）与上述实测结果一致：第三轮结论未受影响。

---

## 7. 新发现问题

无。前三轮的 D1–D8 均已闭环；第三轮记录的观察项 **D9**（`fileConfig` 会把迁移前已禁用的 logger 重新启用）本轮代码未触碰，仍为低危观察项，不阻断。

---

## 8. 尚未验证的风险

1. VM systemd 部署与 Docker Compose 场景本轮 **NOT RUN**（代码自第二/三轮以来未变，仅本轮 3 个测试文件变动，不影响部署路径）。
2. 三个测试的修正依赖运行时「冲突终态拒绝 → REJECTED → 死信」语义；执行端（`host_runner`）收到 `AGENT_RESULT_REJECTED` 后转入死信的端到端链路本轮通过单元断言验证（`ws.py` 行为 + B 用例），未做真实设备端到端重连演练。
3. PostgreSQL 验证使用 Lima VM 内临时容器（16.16），未覆盖更高版本或托管 PG。
4. 本地 macOS 与 CI Linux 存在 1 个平台条件 skip 差异（已定位为 `test_process_list_real`）。

---

## 9. 最终判断

三个基线测试全部通过、全量测试通过、CI（Python 3.11 与 3.12）成功、运行时未被放宽、第三轮全部通过项未破坏 → **建议 PR #21 转 Ready**（合并决定由维护者执行；本轮未合并、未改 main、未改生产分支）。

---

# 第三轮复验记录（保留原文）

# PR #21 生产迁移门禁与部署可靠性 — 独立验证报告（第三轮复验）

- 仓库：https://github.com/shixiong-sun/myAgent
- PR：https://github.com/shixiong-sun/myAgent/pull/21（仍为 **Draft**）
- **本轮实际检出的生产提交：`6c7578bc00cbabb514603dd8ee10e381da26c586`**（`gh pr view 21` headRefOid = `refs/pull/21/head` = 实际 `git rev-parse HEAD`；未用旧提交 `b43889f` 代替）
- 生产分支：`fix/production-migration-readiness-and-deploy-docs-20261223`
- 基线：`aa63423d903b5138ef6f2b4055d7a39f501fa6cf`
- 验证分支：`test/pr21-production-migration-readiness-20261223`（已 rebase 到 `6c7578bc` 之上；远端 HEAD 见 §12 与最终回复）
- 验证时间：2026-12-24 01:05–01:28（Asia/Shanghai）
- 未修改生产分支、未合并 PR、未改 main、未连接生产 ECS / 生产 PostgreSQL / 真实用户数据。
- 本轮原始证据：`artifacts/pr21-production-migration-readiness/round3/`（命令日志 `round3/logs/`、D4/D6/D7/D8 探针 `round3/probes/`、SQLite `round3/db/`、PG `round3/postgres/`、复跑脚本 `round3/scripts/`、CI `round3/ci_checks_evidence.txt`）。所有测试令牌/密码在入库前替换为 `<TEST_API_TOKEN>` / `<TEST_DEVICE_TOKEN>` / `<TEST_PG_PASSWORD>` / `<REDACTED_FAKE_PASSWORD>`。
- 前两轮（`911131b`、`b43889f`）完整记录保留在文末，只追加不改写。

## 0. 第三轮结论摘要

| 项 | 结果 |
|---|---|
| 生产提交 SHA 校验 | **PASS**：`git rev-parse HEAD` = `6c7578bc00cbabb514603dd8ee10e381da26c586` = PR head = `refs/pull/21/head`；`git status --short` 干净（`round3/logs/00_preconditions.txt`） |
| D1 Ruff（`ruff check .`，全项目） | **PASS**：exit 0，`All checks passed!`；`pyproject.toml` / `.codespellignore` 在 `aa63423..6c7578bc` 无改动（未改配置绕过） |
| mypy `--strict src/` | **PASS**：exit 0，`Success: no issues found in 112 source files` |
| codespell | **PASS**：exit 0（无输出） |
| D7 迁移门禁拒绝路径（6 种 status） | **PASS**：6/6 全部抛 `RuntimeError`，无 `TypeError`、无 `SyntaxWarning`；status/current/expected/处置建议全部正确 |
| D8 Alembic logger 污染 | **PASS**（原有启用 logger 不再被禁用；6 个污染失败全部消失）；另有 **观察项 D9**（见 §4.4） |
| `test_migration_readiness.py` | **PASS**：11 passed（无 `SyntaxWarning`） |
| `test_b5_reliability.py` | **PASS**：8 passed（含新增 alembic logger 回归用例） |
| D2 重复稳定性（20 次） | **PASS**：20/20 |
| D8 稳定性（B5 连跑 10 次） | **PASS**：10/10 均 `8 passed` |
| 第二轮 6 个新增失败 | **PASS**：6/6 全部消失（单独跑 + 与 B5 合并跑均通过） |
| 完整单元测试 | **FAIL（仅基线既有 3 个）**：3 failed / 568 passed；无本轮新增失败 |
| 集成测试 | **PASS**：111 passed / 3 skipped（skip 原因同第二轮，未计入 PASS） |
| 完整套件 | **FAIL（仅基线既有 3 个）**：3 failed / 679 passed / 3 skipped |
| 基线 `aa63423` 对照 | 单元：3 failed / 556 passed；全量：3 failed / 667 passed / 3 skipped（失败集合与本 HEAD **完全一致**） |
| SQLite 真实验证矩阵 | **PASS**：8/8（A/B/C/D/E/F/G1/G2） |
| PostgreSQL 16 真实验证矩阵 | **PASS**：6/6（未迁移拒绝/迁移后 200/漂移拒绝/断库 503+拒绝启动/恢复 200/无连接泄漏） |
| D3 部署文档绝对路径 | **PASS（仅文本复核）**：`deploy/README.md` 自第二轮（`b43889f`）以来未改动，D3 修复原文仍在；本轮**未重跑 VM 部署** |
| D4 日志密码遮蔽 | **PASS**：假 PG URL 与真实 PG16 错密码两种场景均未出现明文密码 |
| D5 配置错误分类 | **PASS**：`configuration_error` 提示 `修复 alembic.ini / migrations 部署文件`，其余 status 提示备份 + `alembic upgrade head` |
| D6 脚本元数据缓存 | **PASS**：41 次状态检查只加载 1 次 `ScriptDirectory`，revision 变化实时可见 |
| CI（run `51388845697`，headSha = `6c7578bc`） | **FAIL**：ruff/mypy/codespell 全绿；pytest 阶段 3.12 与 3.11 均 **3 failed / 678 passed / 4 skipped**（即基线既有 3 个失败）；3.11 job 因矩阵 fail-fast 被标记 cancelled；最终 conclusion = failure |
| 新发现问题 | **无新增阻断项**；1 个低危观察项 **D9**（stdlib `fileConfig` 语义） |
| Docker Compose 重新构建/验证 | **NOT RUN**（本轮任务未要求；第一、二轮结论仍保留） |

### 第三轮状态计数

| 组 | PASS | FAIL | BLOCKED | NOT RUN | SKIPPED |
|---|---|---|---|---|---|
| 质量门禁 8 条命令 | 6 | 2（均为基线既有失败） | 0 | 0 | 0 |
| D1 / D7 / D8 | 3 | 0 | 0 | 0 | 0 |
| 重复稳定性（D2 20x / D8 10x） | 2 | 0 | 0 | 0 | 0 |
| 成对组合 5 组 + 第二轮 6 用例 | 6 | 0 | 0 | 0 | 0 |
| SQLite 场景 | 8 | 0 | 0 | 0 | 0 |
| PostgreSQL 16 场景 | 6 | 0 | 0 | 0 | 0 |
| D3 / D4 / D5 / D6 复检 | 3（D4/D5/D6） | 0 | 0 | 1（D3 VM 部署未重跑） | 0 |
| CI | 0 | 1 | 0 | 0 | 0 |
| Docker | 0 | 0 | 0 | 1 | 0 |
| **合计** | **28** | **3** | **0** | **2** | **0** |

注：集成测试的 3 个 `skipped`（未设 `XIAOXIAO_PG_URL` ×1、`XIAOXIAO_REAL_AGENT=1` ×2）在第三轮仍未计入 PASS。

**是否建议 PR #21 转 Ready：仍不建议（NO），阻断项是「CI 未全绿」，但原因不是本 PR 引入。**
D1、D7、D8 三项阻断缺陷均已修复并通过验证；第二轮 6 个新增失败全部消失；Ruff / mypy strict / codespell / SQLite / PostgreSQL 核心矩阵全部 PASS。
唯一未满足的门槛是「CI 全部成功」：CI 在 pytest 阶段失败于 **3 个基线既有失败**（`test_recovered_retry.py::test_terminal_run_not_overwritten_and_no_retry`、`test_result_outbox.py::test_outbox_stats_exposes_pending_metrics`、`test_result_receipts.py::test_recovery_does_not_override_terminal_run_state`），在基线 `aa63423` 本地、以及此前同分支 CI run `51370268371`（`0c6e5a5f`）上同样失败。按「只验证不修改」的纪律，本轮不修这些用例；是否转 Ready 需由维护者决定：**先修基线 3 个失败或接受其作为已知基线问题**，否则 CI 永远红。

---

## 1. 环境与前置记录

| 项 | 值 |
|---|---|
| 宿主 | macOS 14.8.9（Apple M1），cwd `~/myAgent-pr21` |
| Python / 依赖 | `.venv` Python 3.12.12（`uv sync --frozen --extra postgres`） |
| ruff / mypy | ruff 0.15.5 / mypy 1.19.1（compiled） |
| codespell | 通过 `uvx codespell`（宿主无全局二进制） |
| PostgreSQL | **16.16**（`postgres:16-alpine`，Lima VM `myagent-p20` 内，宿主经 `127.0.0.1:15432` 访问；`select version()` 已核对） |
| Lima | VM `myagent-p20`（Ubuntu 24.04 aarch64，3 CPU / 3 GB，Docker rootful 29.x） |

前置记录（原文见 `round3/logs/00_preconditions.txt`）：

```
=== git rev-parse HEAD ===
6c7578bc00cbabb514603dd8ee10e381da26c586
=== git status --short ===
(end status)
=== PR head (gh) ===
6c7578bc00cbabb514603dd8ee10e381da26c586 fix/production-migration-readiness-and-deploy-docs-20261223 draft=true
=== refs/pull/21/head ===
6c7578bc00cbabb514603dd8ee10e381da26c586	refs/pull/21/head
=== date ===
2026-12-24T01:05:10+08:00
```

本轮生产代码相对第二轮 HEAD（`b43889f`）的差异只有 4 个文件（见 `git diff --stat b43889f..6c7578bc`）：

```
 migrations/env.py                            |  2 +-
 src/agent/db/migration_readiness.py          | 16 +++++----
 tests/unit_tests/test_b5_reliability.py      | 45 ++++++++++++++++++++++++-
 tests/unit_tests/test_migration_readiness.py | 50 ++++++++++++++++++++++++++++
```

---

## 2. 质量门禁（任务第六组命令）

| # | 命令 | 退出码 | 结果 | 日志（`round3/logs/`） |
|---|---|---|---|---|
| 1 | `ruff check .` | 0 | `All checks passed!`（全项目，含 `tests/unit_tests/test_b5_reliability.py`、`src/agent/api/main.py`） | `01_ruff.txt` |
| 2 | `mypy --strict src/` | 0 | `Success: no issues found in 112 source files` | `02_mypy.txt` |
| 3 | `uvx codespell --ignore-words=.codespellignore README.md src/` | 0 | 干净 | `03_codespell.txt` |
| 4 | `pytest tests/unit_tests/test_migration_readiness.py -q` | 0 | **11 passed**（无 warning） | `04_test_migration_readiness.txt` |
| 5 | `pytest tests/unit_tests/test_b5_reliability.py -q` | 0 | **8 passed** | `05_test_b5_reliability.txt` |
| 6 | `pytest tests/unit_tests -q` | 1 | **3 failed, 568 passed**（失败集合 = 基线集合） | `16_unit_tests.txt` |
| 7 | `pytest tests/integration_tests -q` | 0 | **111 passed, 3 skipped** | `17_integration_tests.txt`、`17b_integration_skips.txt` |
| 8 | `pytest tests -q` | 1 | **3 failed, 679 passed, 3 skipped** | `18_full_suite.txt` |

### 基线对照（`aa63423d903b5138ef6f2b4055d7a39f501fa6cf`，同 venv、同命令）

| 套件 | 基线 `aa63423` | 本轮 `6c7578bc` | 差异 |
|---|---|---|---|
| `tests/unit_tests` | 3 failed, 556 passed | 3 failed, 568 passed | +12 passed（11 个 migration_readiness + 1 个新增 B5 用例）；**失败集合完全相同** |
| `tests` | 3 failed, 667 passed, 3 skipped | 3 failed, 679 passed, 3 skipped | +12 passed；**失败集合完全相同** |

基线失败 3 项（两棵树逐字一致）：

```
FAILED tests/unit_tests/test_recovered_retry.py::test_terminal_run_not_overwritten_and_no_retry
FAILED tests/unit_tests/test_result_outbox.py::test_outbox_stats_exposes_pending_metrics
FAILED tests/unit_tests/test_result_receipts.py::test_recovery_does_not_override_terminal_run_state
```

证据：`19_unit_tests_BASE_aa63423.txt`、`20_full_BASE_aa63423.txt`。→ **本轮无新增回归**；基线 3 失败为既有问题，未归因于本 PR。

---

## 3. D1 — Ruff import 排序（PASS）

- `ruff check .` 全项目 exit 0、`All checks passed!`（`01_ruff.txt`），未只跑单文件。
- `tests/unit_tests/test_b5_reliability.py` 头部 import 已按 isort 排序（`import pytest` 在 `from alembic ...` 之前），`src/agent/api/main.py` 亦干净。
- `git diff --stat aa63423..6c7578bc -- pyproject.toml .codespellignore` 为空 → **未修改 Ruff 配置绕过**。
- 与第二轮对比：第二轮唯一的 `I001`（`test_b5_reliability.py:7`）已消失。

---

## 4. D7 — 生产迁移门禁错误处理（PASS）

代码（`src/agent/db/migration_readiness.py:128-145`）改为先构造 `remediation` 与 `message` 再 `raise RuntimeError(message)`，不再有「字符串字面量后直接跟括号」的表达式。

### 4.1 六种状态的拒绝启动路径（`round3/probes/d7/d7_matrix.json`，日志 `11_d7_gate_matrix.txt`）

探针为真实对象路径：SQLite 文件库/缺失版本表/空版本表/旧 revision/未知 revision、缺失 `alembic.ini` 的复制树、不可连接数据库（sqlite 不可创建目录 → `unavailable`）。

| status | 抛出异常 | TypeError | SyntaxWarning | status 在消息 | current | expected | 处置建议 | 结论 |
|---|---|---|---|---|---|---|---|---|
| `missing` | RuntimeError | 无 | 无 | ✓ | ✓ | ✓ | 备份 + `alembic upgrade head` | PASS |
| `empty` | RuntimeError | 无 | 无 | ✓ | ✓ | ✓ | 备份 + `alembic upgrade head` | PASS |
| `out_of_date` | RuntimeError | 无 | 无 | ✓ | ✓ | ✓ | 备份 + `alembic upgrade head` | PASS |
| `unknown_revision` | RuntimeError | 无 | 无 | ✓ | ✓ | ✓ | 备份 + `alembic upgrade head` | PASS |
| `configuration_error` | RuntimeError | 无 | 无 | ✓ | ✓ | ✓ | `请修复 alembic.ini / migrations 部署文件`（且不含迁移命令建议） | PASS |
| `unavailable` | RuntimeError | 无 | 无 | ✓ | ✓ | ✓ | 备份 + `alembic upgrade head` | PASS |

实测消息（节选）：

```
status=missing，current=[]，expected=['d0e1f2a3b4c5']。请先备份数据库，再执行 alembic upgrade head。不要依赖应用启动时的 create_all 自动补表。
status=out_of_date，current=['c9d0e1f2a3b4']，expected=['d0e1f2a3b4c5']。请先备份数据库，再执行 alembic upgrade head。不要依赖应用启动时的 create_all 自动补表。
status=unknown_revision，current=['deadbeefdeadbeef']，expected=['d0e1f2a3b4c5']。请先备份数据库，再执行 alembic upgrade head。不要依赖应用启动时的 create_all 自动补表。
status=empty，current=[]，expected=['d0e1f2a3b4c5']。请先备份数据库，再执行 alembic upgrade head。不要依赖应用启动时的 create_all 自动补表。
status=unavailable，current=[]，expected=['d0e1f2a3b4c5']。请先备份数据库，再执行 alembic upgrade head。不要依赖应用启动时的 create_all 自动补表。
status=configuration_error，current=[]，expected=[]。请修复 alembic.ini / migrations 部署文件。不要依赖应用启动时的 create_all 自动补表。
```

- `status=current` 时 `require_current_migrations()` 正常返回（`ok=True, status=current`）。
- 状态分类矩阵（真实 SQLAlchemy 连接）：`missing/empty/unknown_revision/out_of_date/current` 五类全部命中预期。
- 真实 uvicorn 启动路径（SQLite A/C/D/E、PG A/C、无 alembic.ini 的树）日志里的 `RuntimeError:` 行均为上述格式，**不再是 `TypeError: 'str' object is not callable`**（见 §7 与 `round3/probes/d4/prod_no_alembic_ini/uvicorn.sanitized.log:156`）。

### 4.2 语法与「同类错误表达式」排查

- `.venv/bin/python -W error::SyntaxWarning -m compileall -q -f src migrations tests` → **exit 0**（无任何 SyntaxWarning）。
- `pytest tests/unit_tests/test_migration_readiness.py -q` → 11 passed，**无 warning**（第二轮有 1 条 `SyntaxWarning`）。
- 全仓正则扫描「字符串字面量紧跟 `(`」（`src migrations scripts apps`）仅命中 `__pycache__/*.pyc` 与一个 Kotlin 文件，Python 源码中**无同类表达式**。

### 4.3 单元测试

`tests/unit_tests/test_migration_readiness.py` 新增参数化用例 `test_require_current_migrations_reports_failure_actionably`（`out_of_date`、`configuration_error`），断言 `status/current/expected/remediation/create_all`，11 passed。

---

## 5. D8 — Alembic logger 污染（PASS，附观察项 D9）

### 5.1 配置与单元测试

- `migrations/env.py:28`：`fileConfig(config.config_file_name, disable_existing_loggers=False)` 在位。
- `pytest tests/unit_tests/test_b5_reliability.py -q` → **8 passed**（新增 `test_alembic_upgrade_does_not_disable_existing_loggers`）。

### 5.2 进程内真实升级探针（`round3/probes/d8/d8_probe.json`，日志 `12_d8_logger_probe.txt`）

对独立 `tmp_path` SQLite 文件库在进程内执行 `alembic.command.upgrade(cfg, "head")`：

| 检查点 | 实测 | 结果 |
|---|---|---|
| 迁移前存在的 logger 不得被禁用 | 124 → 128 个 logger，**无一个原本启用的 logger 被置 `disabled=True`** | PASS |
| 原先 `disabled=True` 的 logger | 被置回 `disabled=False`（见 D9 观察） | 观察项 |
| 测试库为独立临时文件库 | `/var/folders/.../pr21-d8-*/isolated.db`，26 表，`alembic_version=d0e1f2a3b4c5` | PASS |
| 不误迁移开发库 | `data/jarvis.db` 迁移前后均为 0 字节、未改动 | PASS |
| settings cache 正确清理 | `get_settings.cache_clear()` 后 `db_url` 指向临时库 | PASS |
| 不残留全局状态 | 迁移后在同进程继续读取状态正常；无新增 disabled logger | PASS |

### 5.3 成对组合（此前报告中的 6 个新增失败）

| 组合 | 结果 | 日志 |
|---|---|---|
| B5 单独 | 8 passed | `13a_pair_b5_alone.txt` |
| B5 + `notifier_summary` | 通过（exit 0） | `13b_pair_b5_notifier_summary.txt` |
| B5 + `phase3_review_validation` | 通过（exit 0） | `13c_pair_b5_phase3_review_validation.txt` |
| B5 + `phase3_runtime_invariants` | 通过（exit 0） | `13d_pair_b5_phase3_runtime_invariants.txt` |
| B5 + `result_outbox::persist_failure_blocks_send` | 通过（exit 0） | `13e_pair_b5_outbox_persist.txt` |
| B5 + 第二轮 6 个失败用例一起跑 | **14 passed**（2.85s） | `29_round2_six_tests_after_b5.txt` |

第二轮 6 个失败用例名称（全部 PASS、不再出现）：
`test_notifier_summary.py::test_all_three_channels_receive_same_notification`、
`test_phase3_review_validation.py::test_b_retry_intent_store_outage_is_not_treated_as_empty`、
`test_phase3_runtime_invariants.py::test_f2_retry_audit_failure_keeps_new_run_ownership`、
`test_phase3_runtime_invariants.py::test_f4_start_active_run_failure_compensates_run`、
`test_phase3_runtime_invariants.py::test_f4_compensation_failure_leaves_run_for_reconciler`、
`test_result_outbox.py::test_persist_failure_blocks_send`。

### 5.4 D9 观察项（低危，不阻断）

CPython 标准库 `logging.config.fileConfig(..., disable_existing_loggers=False)` 的真实语义（`_handle_existing_loggers` 中 `logger.disabled = disable_existing`，`_install_loggers` 中配置到的 logger 赋 `disabled = 0`）会导致：

1. 迁移前**已被显式禁用**的 logger 会被**重新启用**（实测 `agent.probe.disabled: True → False`；纯 stdlib 最小复现 `12b_d8_stdlib_repro.txt`，不依赖本项目代码）；
2. `alembic.ini` 列出的 logger（`root`、`sqlalchemy.engine`、`alembic`）会被重新配置：root 增加一个 `StreamHandler`、`alembic` logger level `NOTSET(0) → INFO(20)`、`disabled` 变成整数 `0`；
3. 因此「原有 `logger.disabled` 状态逐位保持不变」只在**原本启用**的 logger 上成立；`test_alembic_upgrade_does_not_disable_existing_loggers` 断言的是 disabled 位相等，但测试执行时进程内没有 `disabled=True` 的 logger，所以覆盖不到该方向。

影响评估：D8 的实质缺陷（进程内升级把项目 logger 全禁用、导致 6 个测试污染）已消除；剩余是 `fileConfig` 固有副作用，不产生测试失败。本次未改代码，仅记录为后续可选改进（例如用 `dictConfig` 只配置 `alembic` logger，或在迁移前快照/恢复 logger 状态）。

---

## 6. 重复与稳定性

| 项 | 命令 | 结果 |
|---|---|---|
| D2 连续 20 次 | `pytest tests/unit_tests/test_b5_reliability.py::test_startup_fails_in_production_without_enabled_agent -q` ×20 | **20/20 PASS**（每次 `1 passed`，0.93–1.08s；`14_d2_test_20x.txt`） |
| D8 连续 10 次 | `pytest tests/unit_tests/test_b5_reliability.py -q` ×10 | **10/10**（每次 `8 passed`，1.40–1.43s；`15_b5_10x.txt`），无 logger 状态残留、仓库无残留临时库文件、`data/jarvis.db` 仍 0 字节 |

---

## 7. 真实环境回归（SQLite / PostgreSQL 16）

脚本：`round3/scripts/sqlite_scenarios.py`、`run_sqlite.py`、`run_g.py`、`pg_scenarios.py`、`conn_stability.py`、`phase6_db_down.py`（与第二轮同构，仅路径换成 round3）。全部使用全新独立库 + 真实 `uvicorn agent.api.main:app` 进程（`APP_ENV=production/development`、测试令牌、独立 `CHECKPOINT_DB` / `EXECUTOR_IDEMPOTENCY_DB` / `INSTANCE_LOCK_NAME`）。

### 7.1 SQLite（证据 `round3/db/sqlite_*/result.json`，日志 `22_sqlite_scenarios.txt`、`23_sqlite_dev_compat.txt`）

| 场景 | 实测 | 结论 |
|---|---|---|
| A 未迁移直接启动（production） | 进程退出码 3；库文件 0 字节；**业务表 0 张**；日志 `status=missing` 门禁文案；无 `create_all` 旁路（`create_all_bypass=false`） | PASS |
| B 迁移后启动 | `alembic upgrade head` exit 0，rev `d0e1f2a3b4c5`，26 表；`/health` 200 `ok=true status=current`；`/api/agents` 4 个 | PASS |
| C 旧 revision（`c9d0e1f2a3b4`） | 退出码 3 拒绝；日志 `RuntimeError ... status=out_of_date`；业务表仍 26 张（未删数据） | PASS |
| D 未知 revision（`deadbeefdeadbeefdeadbeef`） | 退出码 3 拒绝；日志 `status=unknown_revision` | PASS |
| E 空版本表 | 退出码 3 拒绝；日志 `status=empty` | PASS |
| F 运行期漂移 | 200 current → 改旧 revision → **503** `out_of_date` → 恢复 revision → **200** current | PASS |
| G1 开发环境全新库 | `/health` 200 `database_migrations.status=not_required`，25 表，**无 `alembic_version`** | PASS |
| G2 开发环境 SQLite 补列 | 手工删 `agents.permission_ceiling`/`active_runs` 后重启 200，两列被补回 | PASS |

### 7.2 PostgreSQL 16.16（证据 `round3/postgres/*/result.json`，日志 `24_pg_scenarios.txt`、`25_pg_conn_stability.txt`、`26_pg_db_down.txt`）

| 场景 | 实测 | 结论 |
|---|---|---|
| A 未迁移直接启动 | 退出码 3；`pg_tables` 0 张、无 `alembic_version`；日志 `status=missing` 门禁文案 | PASS |
| B 迁移后启动 | 迁移 exit 0，`alembic heads` = `d0e1f2a3b4c5 (head)`，30 表（含 `checkpoint_blobs/checkpoint_migrations/checkpoint_writes/checkpoints`）；`/health` 200 `current`、`checkpointer=postgres`；`/api/agents` 4 个（`claude_code/codex/hermes/mac_host`） | PASS |
| C 旧 revision | 退出码 3 拒绝；日志 `RuntimeError ... status=out_of_date，current=['c9d0e1f2a3b4']` | PASS |
| D 运行期漂移 | 200 → 503 `out_of_date` → 恢复 200 | PASS |
| 数据库断开 / 恢复 | 40 次 `/health` 全 200；停容器后 `/health` **503** `status=unavailable, error=InterfaceError`；断库期间启动被拒（exit 3）；恢复后启动 200、`/health` 200 | PASS |
| 连续健康检查无连接泄漏 | 启动时 5、40 次后 5、80 次后 5、120 次后 5，停止后 **0**（`pg_stat_activity` 计数） | PASS |

D4 顺带复验（真实 PG16 + 错误密码 `<REDACTED_FAKE_PASSWORD>`，production 已迁移库）：进程 exit 3，`InvalidPasswordError: password authentication failed for user "pr21"`，日志中含 `数据库已连接：postgresql+asyncpg://pr21:***@127.0.0.1:15432/...`（密码已遮蔽），`wrong_password_secret_in_log=false`、`wrong_password_full_url_in_log=false`（`25_pg_conn_stability.txt`）。

---

## 8. D3 / D4 / D5 / D6 回归检查

| 项 | 检查方式 | 结果 |
|---|---|---|
| D3 部署 README 绝对路径 | `git diff b43889f..6c7578bc -- deploy/README.md` 为空（自第二轮未改动）；`grep` 复核 §一 `PROJECT_DIR=/home/xiaoxiao/myAgent` + `cp "$PROJECT_DIR/.env.example"`、§三 `sudo -u xiaoxiao sh -c 'cd ... && uv ...'`、§四 `PROJECT_DIR=...` + `sudo cp "$PROJECT_DIR/deploy/nginx-xiaoxiao.conf"` 仍在 | PASS（文本）；**VM 实际执行 NOT RUN** |
| D4 启动日志不泄漏密码 | `round3/probes/d4/`：4 个场景（假 PG URL production/development、无 alembic.ini 树、alembic CLI）`secret_in_log=false`、`raw_url_in_log=false`、`masked_password_marker=true`；日志只记录驱动名 `数据库驱动=postgresql+asyncpg`；真实 PG 错密码场景同上 | PASS |
| D5 配置错误分类 | 真实缺 `alembic.ini` 启动日志：`status=configuration_error ... 请修复 alembic.ini / migrations 部署文件`（`probes/d4/prod_no_alembic_ini/uvicorn.sanitized.log:156`）；D7 矩阵 6 类分类全部正确 | PASS |
| D6 脚本元数据缓存 | `round3/probes/d6/`：`ScriptDirectory.from_config` 调用 1 次、`lru_cache` hits=40/misses=1；改 revision → `out_of_date`；恢复 → `current`（DB 状态实时查询） | PASS |

---

## 9. CI 检查（本轮 HEAD）

- Workflow Run ID：**51388845697**（event `pull_request`，headSha `6c7578bc00cbabb514603dd8ee10e381da26c586`，created 2026-12-23T17:01:14Z）
- 最终 conclusion：**failure**
- 证据：`round3/ci_checks_evidence.txt`、`round3/logs/21b_ci_failed_logs.txt`、`21c_ci_jobs_steps.json`、`21e_ci_311_job_log.txt`

| Job | ruff | mypy strict | codespell (README/src) | pytest | 结论 |
|---|---|---|---|---|---|
| 单元测试 (ubuntu-latest, 3.12) | success | success | success / success | **3 failed, 678 passed, 4 skipped** | failure |
| 单元测试 (ubuntu-latest, 3.11) | success | success | success / success | **3 failed, 678 passed, 4 skipped**（跑完后被标记 cancelled：`##[error]The operation was canceled.`，源于矩阵 fail-fast） | cancelled |

CI 的 3 个失败即 §2 的基线既有失败（日志原文：`FAILED tests/unit_tests/test_recovered_retry.py::test_terminal_run_not_overwritten_and_no_retry`、`FAILED tests/unit_tests/test_result_outbox.py::test_outbox_stats_exposes_pending_metrics`、`FAILED tests/unit_tests/test_result_receipts.py::test_recovery_does_not_override_terminal_run_state`）。
与第二轮对比：第二轮 CI 在 **ruff** 阶段 16–19s 就红；本轮 ruff/mypy/codespell 已全部转绿，CI 才走到 pytest 并暴露基线 3 个失败。
旁证：同分支上一轮生产提交的 CI run `51370268371`（`0c6e5a5f`，早于 D1/D7/D8 修复）在 pytest 阶段同样是这 3 个失败（`21d_ci_0c6e5a5f_failed_logs.txt`：`3 failed, 666 passed, 4 skipped`）→ 与 `6c7578bc` 无关。

---

## 10. 新发现的问题

| 编号 | 级别 | 描述 | 建议 |
|---|---|---|---|
| D9 | 低危（观察） | `fileConfig(disable_existing_loggers=False)` 会把迁移前已 `disabled=True` 的 logger 重新启用，并重新配置 `root`/`sqlalchemy.engine`/`alembic` 三个 logger（root 增加 StreamHandler、`alembic` level → 20、`disabled` 变整数 0）。属 CPython `_handle_existing_loggers` 语义，非项目代码缺陷 | 不阻断；如需严格「状态逐位不变」，可在迁移前快照并在 `env.py` 用 `dictConfig` 只配置 `alembic` logger，或在测试里补一条 `disabled=True` logger 的用例 |
| B3 | 中危（既有，非本轮引入） | 基线 `aa63423` 与 CI 均存在 3 个结果投递相关失败，导致 CI 长期红 | 由维护者在基线分支修复或明确豁免 |

本轮**未发现**新的阻断级缺陷；D1/D7/D8 均已按第二轮报告修复并验证通过。

---

## 11. 尚未验证的风险

1. **D3 的 systemd / nginx / VM 部署流程本轮未重跑**（`deploy/README.md` 自第二轮 `b43889f` 以来无改动，只做了文本与 diff 复核）。第二轮实测结论仍有效但非本轮证据。
2. **Docker Compose 场景本轮未重新构建/运行**（镜像构建耗时且本轮任务未要求），沿用第一、二轮记录。
3. 干净 CI 无法取得：由于基线 3 个失败，CI 保持 failure，无法验证「全绿 CI」下的 pytest 全流程；本地验证已覆盖同等命令。
4. `fileConfig` 的 D9 副作用仅在探针里验证；若未来有生产代码显式禁用 logger，进程内跑迁移会改变该状态。
5. PostgreSQL 验证使用 Lima VM 内临时容器（`postgres:16-alpine`，16.16），未覆盖 17+/托管 PG 的差异；连接数统计值 5（第二轮记录为 2）为不同运行时的池占用差异，两者均恒定且停止后归 0，未观察到泄漏，但未深究具体池配置来源。
6. `data/jarvis.db` 等开发数据文件全程未被迁移/写入（0 字节不变），未连接任何生产数据。

---

## 12. 验证分支与交付

- 报告：`docs/reports/PR21_PRODUCTION_MIGRATION_READINESS_REPORT.md`（本轮放在最前，前两轮原文保留）
- 证据：`artifacts/pr21-production-migration-readiness/round3/`（94 个文件，约 812 KB；日志已脱敏，无 `.env`/密钥）
- 验证分支：`test/pr21-production-migration-readiness-20261223`（已 rebase 到 `6c7578bc` 之上，并追加本轮报告与证据提交）
- 未修改生产分支 `fix/production-migration-readiness-and-deploy-docs-20261223`、未合并 PR、未改 `main`。
- 远端 HEAD（推送后 `git rev-parse origin/test/pr21-production-migration-readiness-20261223`）：见推送后的最终回复与提交记录。

---

# 第二轮复验记录（保留原文）

# PR #21 生产迁移门禁与部署可靠性 — 独立验证报告（第二轮复验）

- 仓库：https://github.com/shixiong-sun/myAgent
- PR：https://github.com/shixiong-sun/myAgent/pull/21（仍为 Draft）
- **本轮实际检出的生产提交：`b43889f9b4d7606b7e592ac9ac1f139e3bb65be2`**（`gh pr view 21` headRefOid 与 `refs/pull/21/head` 均等于此；未用旧提交 `911131b` 代替）
- 生产分支：`fix/production-migration-readiness-and-deploy-docs-20261223`
- 基线：`aa63423d903b5138ef6f2b4055d7a39f501fa6cf`
- 验证分支：`test/pr21-production-migration-readiness-20261223`（HEAD 见推送后的最终回复 / `git rev-parse HEAD`；本文件已 rebase 到 `b43889f` 之上）
- 验证时间：2026-12-24（Asia/Shanghai）
- 未修改生产分支、未合并 PR、未改 main、未连接生产 ECS / 生产 PostgreSQL / 真实用户数据。所有测试令牌/密码在入库前已替换为 `<TEST_API_TOKEN>` / `<TEST_DEVICE_TOKEN>` / `<TEST_PG_PASSWORD>` / `<REDACTED_FAKE_PASSWORD>`。
- 本轮原始证据：`artifacts/pr21-production-migration-readiness/round2/`（门禁日志 `round2/logs/`、D4/D5/D6/污染探针 `round2/probes/`、SQLite `round2/db/`、PG `round2/postgres/`、systemd/D3 `round2/systemd/`、CI `round2/ci_checks_evidence.txt`、复跑脚本 `round2/scripts/`）。
- 第一轮（`911131b`）完整记录保留在文末「第一轮验证记录」，只追加不改写。

## 0. 第二轮结论摘要

| 项 | 结果 |
|---|---|
| 生产提交 SHA 校验 | PASS（`b43889f9…5be2` = PR head = 实际检出 HEAD） |
| Ruff（D1） | **FAIL**：`tests/unit_tests/test_b5_reliability.py:7 I001`（修复换行后又出现 import 排序问题）；**GitHub CI 两个 Python 版本（3.12/3.11）仍红，失败步骤同为 ruff** |
| Mypy strict | **FAIL（新回归 D7）**：`src/agent/db/migration_readiness.py:133: error: "str" not callable [operator]` |
| Codespell | PASS（exit 0） |
| 新增/更新测试 `test_migration_readiness.py` | PASS（9 passed，含新增的配置错误用例；带 1 条 `SyntaxWarning: 'str' object is not callable`，来源即 D7） |
| `test_b5_reliability.py`（D2） | PASS（7 passed；目标用例单独连跑 20/20 通过，测试库为自建临时 SQLite 并已迁到 head，断言仍为「启用的 Agent」） |
| 完整单元测试 | **FAIL**：**9 failed / 559 passed** = 3 项基线既有 + **6 项本轮新引入（D8 测试污染）** |
| 集成测试 | PASS：111 passed / 3 skipped（跳过原因见 §3） |
| 完整套件 | **FAIL**：9 failed / 670 passed / 3 skipped |
| D1 Ruff | **FAIL** |
| D2 生产启动回归 | PASS（功能面）；但其修复方式引入 **D8** |
| D3 部署文档路径 | PASS（§一/§三/§四 命令在 `/tmp`、`/home/xiaoxiao`、`/home/xiaoxiao/myAgent` 三个 cwd 实际执行通过；systemd 服务 active `/health` 200） |
| D4 日志密码泄漏 | PASS（假 PG URL + 真实 PG 错误密码均未泄漏密码；保留驱动/主机与打码 URL） |
| D5 配置错误分类 | **状态分类矩阵 9/9 PASS；错误提示路径 FAIL**（拒绝启动时抛 `TypeError: 'str' object is not callable`，本应输出的分类提示根本到不了日志——同 D7） |
| D6 缓存行为 | PASS（41 次检查只加载 1 次脚本；revision 变化实时可见；断库 503 / 恢复 200；连接数 40/80/120 次健康检查后恒为 2，停止后为 0） |
| SQLite 核心场景复验 | PASS（6/6） |
| PostgreSQL 16 核心场景复验 | PASS（6/6） |
| 新发现问题 | **D7（阻断）**、**D8（阻断）** |
| Docker 重新构建/验证 | **NOT RUN**（本轮按任务 §9 只要求重跑 SQLite/PG 核心场景；第一轮结果仍有效，未重新构建镜像） |

### 第二轮状态计数

| 组 | PASS | FAIL | NOT RUN | SKIPPED |
|---|---|---|---|---|
| 质量门禁 8 条命令 | 4 | 4 | 0 | 0 |
| D1–D6 | 4（D2/D3/D4/D6） | 2（D1/D5） | 0 | 0 |
| SQLite 复验 6 组 | 6 | 0 | 0 | 0 |
| PostgreSQL 复验 6 组 | 6 | 0 | 0 | 0 |
| 新缺陷检查（D7/D8） | 0 | 2 | 0 | 0 |
| Docker | 0 | 0 | 1 | 0 |
| **合计** | **20** | **8** | **1** | **3** |

SKIPPED 3 项仍为测试内条件跳过（未设 `XIAOXIAO_PG_URL` ×1、未设 `XIAOXIAO_REAL_AGENT=1` ×2），未计入 PASS。

**是否建议 PR #21 转 Ready：仍然不建议（NO）。** D1（Ruff，CI 红灯）、D7（门禁拒绝路径运行时 TypeError + mypy strict 失败）、D8（新引入 6 个单元测试污染失败）三项必须修；D3/D4/D5（分类）/D6 已按任务要求通过。

---

## 1. 质量门禁（任务第一组 8 条命令）

环境：`~/myAgent-pr21/.venv`（`uv sync --frozen --extra postgres`，Python 3.12.12，ruff 0.15.5，mypy 1.19.1），`PYTHONPATH=src`，cwd = 验证 worktree（代码 = `b43889f`，多出的只有报告/证据）。

| # | 命令 | 退出码 | 结果 | 日志（`round2/logs/`） |
|---|---|---|---|---|
| 1 | `ruff check .` | 1 | **1 error**：`I001 Import block is un-sorted or un-formatted` → `tests/unit_tests/test_b5_reliability.py:7:1`（新增的 `from alembic import command` / `import pytest` 排序不对，`import pytest` 应在 from-import 之前） | `01_ruff.txt` |
| 2 | `mypy --strict src/` | 1 | **Found 1 error**：`src/agent/db/migration_readiness.py:133: error: "str" not callable [operator]` | `02_mypy.txt` |
| 3 | `uvx codespell --ignore-words=.codespellignore README.md src/` | 0 | 干净 | `03_codespell.txt` |
| 4 | `pytest tests/unit_tests/test_migration_readiness.py -q` | 0 | **9 passed, 1 warning**（warning = `SyntaxWarning: 'str' object is not callable; perhaps you missed a comma?` @ `migration_readiness.py:133`） | `04_test_migration_readiness.txt` |
| 5 | `pytest tests/unit_tests/test_b5_reliability.py -q` | 0 | **7 passed** | `05_test_b5_reliability.txt` |
| 6 | `pytest tests/unit_tests -q` | 1 | **9 failed, 559 passed** | `07_unit_tests.txt` |
| 7 | `pytest tests/integration_tests -q` | 0 | **111 passed, 3 skipped** | `09_integration_tests.txt`、`09b_integration_skips.txt` |
| 8 | `pytest tests -q` | 1 | **9 failed, 670 passed, 3 skipped** | `10_full_suite.txt` |

基线对照（同一 venv、同一命令）：`aa63423` 运行 `pytest tests/unit_tests -q` → **3 failed, 556 passed**（`08_unit_tests_BASE_aa63423.txt`）。PR 树比基线多 9 个测试（migration_readiness 9 个），多出的失败见 §2。

### 9 个单元测试失败归因

| 失败用例 | PR `b43889f` | 基线 `aa63423` | 归因 |
|---|---|---|---|
| `test_recovered_retry.py::test_terminal_run_not_overwritten_and_no_retry` | FAILED | FAILED | 基线既有（与本 PR 无关） |
| `test_result_outbox.py::test_outbox_stats_exposes_pending_metrics` | FAILED | FAILED | 基线既有 |
| `test_result_receipts.py::test_recovery_does_not_override_terminal_run_state` | FAILED | FAILED | 基线既有 |
| `test_notifier_summary.py::test_all_three_channels_receive_same_notification` | FAILED | （基线无此失败） | **本轮新引入 D8（测试污染）** |
| `test_phase3_review_validation.py::test_b_retry_intent_store_outage_is_not_treated_as_empty` | FAILED | — | **D8** |
| `test_phase3_runtime_invariants.py::test_f2_retry_audit_failure_keeps_new_run_ownership` | FAILED | — | **D8** |
| `test_phase3_runtime_invariants.py::test_f4_start_active_run_failure_compensates_run` | FAILED | — | **D8** |
| `test_phase3_runtime_invariants.py::test_f4_compensation_failure_leaves_run_for_reconciler` | FAILED | — | **D8** |
| `test_result_outbox.py::test_persist_failure_blocks_send` | FAILED | — | **D8** |

### CI 结果（GitHub Actions，run 51383031491，headSha = `b43889f`）

两个 Python 版本都 **fail**（3.12 耗时 16s、3.11 耗时 19s），失败步骤都是「用 ruff 做代码检查」，原文：`I001 [*] Import block is un-sorted or un-formatted → tests/unit_tests/test_b5_reliability.py:7:1` / `Found 1 error.`（`round2/ci_checks_evidence.txt`）。因为 ruff 先失败，CI 还没跑到 pytest 阶段（修完 ruff 后 D7 的 mypy 和 D8 的 pytest 会接着红）。`pyproject.toml` 在 `aa63423..b43889f` 之间无改动（`git diff` 为空，未通过改 Ruff 配置绕过）。

---

## 2. D1 / D2 专项

### D1（Ruff）— FAIL

- `main.py` 的 import 已在 `67c80e0` 改为括号多行（该处已干净），但 `252ae30` 改 `test_b5_reliability.py` 时新增的 `from alembic import command` / `from alembic.config import Config` 插在了 `import pytest` 之前，触发 I001（ruff isort：同组内纯 import 应在 from-import 之前）。
- 未动 ruff 配置绕过（见上）。
- CI 两个 Python 版本都因它失败。

### D2（生产启动回归）— 功能 PASS，但引入 D8

代码（`tests/unit_tests/test_b5_reliability.py` 的 `test_startup_fails_in_production_without_enabled_agent`）改动只有三处，断言未改：

1. 引入 `alembic.command` / `Config` 与 `PROJECT_ROOT`；
2. 在 `get_settings.cache_clear()` 之后、构造 app 之前，对该测试自己的临时 SQLite（`tmp_path / 'prod_empty.db'`，经 `DATABASE_URL` 环境变量注入）执行 `command.upgrade(Config(PROJECT_ROOT/'alembic.ini'), 'head')`；
3. 断言仍是 `pytest.raises(RuntimeError, match="启用的 Agent")`。

核对结果：

| 检查点 | 结果 | 证据 |
|---|---|---|
| 使用自己的临时 SQLite 库 | PASS：`tmp_path/'prod_empty.db'`，`monkeypatch.setenv("DATABASE_URL", ...)` | 代码 + `05_test_b5_reliability.txt` |
| Alembic 先迁到 head | PASS：`command.upgrade(..., "head")`，跑在 `asyncio.to_thread` 中 | 代码 |
| 真正进入「没有启用 Agent」校验 | PASS：断言匹配「启用的 Agent」且通过，说明已越过迁移门禁 | `05_test_b5_reliability.txt`、20 次循环 `06_d2_test_20x.txt` |
| 断言未被改成匹配迁移错误 | PASS：`git diff` 可见断言行未改 | `round2/` 无断言改动 |
| 结束后清理连接/缓存/全局 session | PASS（部分）：`finally` 中 `close_db()`、`_engine=None`、`_session_factory=None`、`get_settings.cache_clear()`；**但全局 logging 状态未清理** → D8 | 代码 + `probes/log_pollution_probe.txt` |
| 连续 20 次运行 | PASS：20/20 均 `1 passed`（0.93–1.08s） | `round2/logs/06_d2_test_20x.txt` |

---

## 3. D3 部署文档（全文执行验证）

代码改动（`c19189d`）：§一 改为 `PROJECT_DIR=/home/xiaoxiao/myAgent` + `cp "$PROJECT_DIR/.env.example" "$PROJECT_DIR/.env"`；§四 改为 `PROJECT_DIR=...` + `sudo cp "$PROJECT_DIR/deploy/nginx-xiaoxiao.conf" /etc/nginx/conf.d/nginx-xiaoxiao.conf`。全文再 grep 相对路径命令后，剩余只有 §二 Docker Compose 升级/回滚块里的 `docker compose ...` / `git pull`（Compose 工作流本身要求 cwd 在 compose 文件目录，见观察项）。

真实执行（Lima VM `myagent-p20`，Ubuntu 24.04，全新 `xiaoxiao` 用户；日志 `round2/systemd/systemd_d3.log`）：

| README 命令 | `/tmp` | `/home/xiaoxiao` | `/home/xiaoxiao/myAgent` |
|---|---|---|---|
| §一 `cp "$PROJECT_DIR/.env.example" "$PROJECT_DIR/.env"` | exit 0 | exit 0 | exit 0 |
| §三 `uv sync --frozen --no-dev --extra postgres`（命令内自带 `cd`） | exit 0 | exit 0（修正后；首轮失败是脚手架：我用不带 `cd` 的 `uv sync` 测了家目录） | — |
| §三 `uv run alembic upgrade head / current` | — | exit 0（`d0e1f2a3b4c5 (head)`） | exit 0（建表 26 张） |
| §三 `sudo cp /home/xiaoxiao/myAgent/deploy/xiaoxiao.service /etc/systemd/system/xiaoxiao.service` | exit 0 | — | exit 0（前一轮） |
| §四 `sudo cp "$PROJECT_DIR/deploy/nginx-xiaoxiao.conf" /etc/nginx/conf.d/nginx-xiaoxiao.conf` | exit 0 + `cmp` 一致 | exit 0 + `cmp` 一致 | exit 0 + `cmp` 一致 |

其它：`systemctl is-active=active`、`NRestarts=0`、`/health` **200**（`ok=true`、`status=current`、`checkpointer=sqlite:/home/xiaoxiao/myAgent/data/langgraph_checkpoints.db`）；`data` 目录 `750 xiaoxiao:xiaoxiao`，`xiaoxiao` 可写（exit 0），`nobody` 列目录 exit 2，root 备份到 `/root/pr21-backup` exit 0。VM 没有 nginx 二进制，§四 只验证到“源/目标路径解析 + 文件内容一致”，未跑 `nginx -t`（Docker/Certbot 步骤同理未跑）。

偏差/失败尝试（保留在日志）：① `git clone` 仍用同 commit 归档替代（`xiaoxiao` 系统用户无部署密钥）；② 首次执行时 VM 里残留上一轮的 `xiaoxiao` 组导致 `useradd` exit 9，清组后重跑全绿；③ 上面提到的 `uv sync` 家目录脚手架误跑。观察项：§二 的 Compose 命令与 `git pull` 仍隐含 cwd 在仓库目录（文档未写 `cd`），不影响 systemd 路径，但若严格要求“全文不依赖 cwd”可补一句 `cd "$PROJECT_DIR"`。

---

## 4. D4 安全日志验证

构造假 URL `postgresql+asyncpg://test_user:<REDACTED_FAKE_PASSWORD>@127.0.0.1:5432/test_db`（脚本 `round2/scripts/d4_probe.py`，证据 `round2/probes/d4/`、`round2/probes/d4_summary.json`；入库日志已把该假密码替换为 `<REDACTED_FAKE_PASSWORD>`）。另用真实 PG16 + 错误密码 `<REDACTED_FAKE_PASSWORD>` 复测（`round2/postgres/phase6_conn_stability/`）。

| 场景 | 退出码 | 日志含密码 | 日志含未脱敏 URL | 保留的排障信息 |
|---|---|---|---|---|
| 生产 + 不可达假 PG（启动） | 3 | 否 | 否 | `数据库驱动=postgresql+asyncpg`；连接失败原因 |
| 开发 + 假 PG（engine 初始化成功行 + 连接失败堆栈） | 3 | 否 | 否 | `数据库已连接：postgresql+asyncpg://test_user:***@127.0.0.1:5432/test_db`（`make_url().render_as_string(hide_password=True)`） |
| 生产 + `alembic.ini` 缺失 | 3 | 否 | 否 | 配置缺失栈只打路径/布尔值，不含 URL |
| Alembic CLI `upgrade head` + 假 PG | 1 | 否 | 否 | alembic 报错本身不含连接串 |
| 真实 PG16 + 错误密码（production，已迁移库） | 3 | 否 | 否 | `InvalidPasswordError: password authentication failed for user "pr21"`（只有用户名）；`数据库已连接：postgresql+asyncpg://pr21:***@127.0.0.1:15432/pr21_b` |

静态核对：`src/` 中向日志输出 `db_url/database_url` 的只有两处——`api/main.py:86` 新代码改为 `settings.db_url.split(":", 1)[0]`（只输出驱动前缀，如 `postgresql+asyncpg` / `sqlite+aiosqlite`），`db/session.py` 改为 `make_url(url).render_as_string(hide_password=True)`；其余用法是前缀判断或传给引擎/checkpointer，不打日志。异常堆栈实测（`ConnectionRefusedError` / `InvalidPasswordError` / SQLAlchemy `DBAPIError`）都不含密码。

结论：**D4 PASS**。

---

## 5. D5 配置错误分类

用 `round2/scripts/d5_probe.py` 直接调用 `get_migration_status()` 与 `require_current_migrations()`（结果 `round2/probes/d5/matrix.json`）：

| 场景 | 期望 | 实测 `status` | 结论 |
|---|---|---|---|
| `alembic.ini` 缺失 | configuration_error | `configuration_error`（`error=FileNotFoundError`） | PASS |
| `migrations/` 缺失 | configuration_error | `configuration_error`（`error=FileNotFoundError`） | PASS |
| migrations 存在但无任何 head（versions 为空） | configuration_error | `configuration_error` | PASS |
| 数据库无法连接（unreachable PG） | unavailable | `unavailable`（`error=ConnectionRefusedError`） | PASS |
| 版本表缺失 | missing | `missing` | PASS |
| 版本表为空 | empty | `empty` | PASS |
| revision 未知 | unknown_revision | `unknown_revision` | PASS |
| revision 落后 | out_of_date | `out_of_date` | PASS |
| 全部 head 已迁移 | current | `current`（`ok=true`） | PASS |

**但「错误提示不误导」这一条 FAIL**：`require_current_migrations()` 在两种错误下都抛 `TypeError: 'str' object is not callable`（`migration_readiness.py:133`，见 D7），原本按 `configuration_error` 区分「请修复 alembic.ini / migrations 部署文件」与「请先备份数据库，再执行 alembic upgrade head」的文案根本没构造出来，运维看到的是裸 TypeError 栈。修复 D7 后该文案逻辑本身是正确的（静态审阅：条件分支与文案对应关系正确）。

---

## 6. D6 缓存验证

`_load_script_directory` 加了 `@lru_cache(maxsize=1)`；`get_migration_status` 先取缓存脚本、再连库读 revision；`_migration_status_from_connection` 接受传入的 `scripts`（不再每次自己加载）。证据 `round2/probes/d6/cache_probe.json`、`load_revisions_probe.txt`：

| # | 检查点 | 实测 | 结论 |
|---|---|---|---|
| 1 | 首次调用正常加载 | `from_config` 调用 1 次，cache miss 1 次；`status=current` | PASS |
| 2 | 连续 40 次检查不重复扫描 | 41 次 `get_migration_status()`：`cache_info = hits 40 / misses 1`；`ScriptDirectory._load_revisions` 只被调用 **1** 次；`ScriptDirectory.from_config` 仅 1 次 | PASS |
| 3 | 数据库 revision 变化后仍实时发现 | 改库中 revision 后下一次调用立即 `out_of_date`（current `['c9d0e1f2a3b4']`），恢复后 `current`，期间缓存无新增 miss | PASS |
| 4 | 数据库断开后 `/health` 503 | 停 PG 容器后 `/health` 503，`status=unavailable`（`error=InterfaceError`），`expected` 仍带 head | PASS |
| 5 | 数据库恢复后 `/health` 200 | 启动容器后 `/health` 200 `status=current`；断库期间重启 API 也拒绝（exit 3），恢复后可启动 | PASS |
| 6 | 连接池无泄漏 | 40/80/120 次健康检查后 PG 连接数恒为 **2**，进程停止后为 **0**；进程内 SQLite 探针 pool：`Connections in pool 1, checked out 0` | PASS |
| 7 | 缓存不污染其它测试 | 现有测试无一处 monkeypatch `migration_readiness.PROJECT_ROOT`，新测试直接替换 `_load_script_directory` 符号（绕开缓存）；完整单元测试中 migration_readiness 9 项全过 | PASS（附注） |

附注（潜在风险，非当前缺陷）：`lru_cache(maxsize=1)` 没有把 `PROJECT_ROOT` 作为键，如果将来有测试/代码在进程内改 `PROJECT_ROOT` 且不调用 `cache_clear()`，会拿到上一棵树的 `ScriptDirectory`。建议在 `_load_script_directory` 的 docstring 注明或把 root 作为参数传入缓存函数。另：每次 `/health` 仍会创建一个 `MigrationContext`（日志各出现一次 `alembic.runtime.migration | Context impl …`），属日志噪声，不是脚本重扫。

---

## 7. 真实数据库复验（任务第七组）

脚本与第一轮同构（`round2/scripts/`），全部使用全新独立库（SQLite：`~/.hermes/cache/scratch/pr21/round2/scratch/db/*.db`；PG：Lima VM 内 `postgres:16-alpine`，PostgreSQL 16.16，库 `pr21_a/b/c/d`），真实 uvicorn 进程，`APP_ENV=production`、独立 `CHECKPOINT_DB` / `EXECUTOR_IDEMPOTENCY_DB` / `INSTANCE_LOCK_NAME`。

### SQLite（`round2/db/sqlite_*/`）

| 场景 | 实测 | 结论 |
|---|---|---|
| 未迁移直接启动 | 退出码 3，表 0 张，库文件 0 字节；**拒绝原因表现为 `TypeError: 'str' object is not callable`（D7）而不是带 status 的 RuntimeError** | PASS（行为）/ 缺陷 D7 |
| `alembic upgrade head` 后启动 | 迁移 exit 0，rev `d0e1f2a3b4c5`，26 表；`/health` 200，`ok=true`，`status=current`，`checkpointer=sqlite:…`，4 个 Agent | PASS |
| 旧 revision（`c9d0e1f2a3b4`） | 退出码 3，表仍是迁移后 26 张；日志异常为 TypeError（状态本身经 D5 矩阵确认为 `out_of_date`） | PASS（行为）/ D7 |
| 未知 revision / 空版本表 | 均退出码 3 拒绝（同上 TypeError） | PASS（行为）/ D7 |
| 运行期漂移 | 200 current → 改旧 revision → **503** `out_of_date` → 恢复 → **200** current | PASS |
| 开发环境兼容 | 全新库直启 200 `not_required`、25 表、无 `alembic_version`；手工删 `agents.permission_ceiling/active_runs` 后重启两列补回 | PASS |
| 失败后恢复 | 未迁移失败（0 字节库）→ 执行 `alembic upgrade head` → 启动 200 `current` | PASS |

### PostgreSQL 16（`round2/postgres/*/`）

| 场景 | 实测 | 结论 |
|---|---|---|
| 未迁移直接启动 | 退出码 3，`pg_tables` 0 张，无 `alembic_version`；异常为 TypeError（同 D7） | PASS（行为）/ D7 |
| 迁移后启动 | 迁移 exit 0，`alembic heads`=`d0e1f2a3b4c5 (head)`，30 表（含 4 张 `checkpoint*`）；`/health` 200 `current` `checkpointer=postgres`；`/api/agents` 4 个 | PASS |
| 旧 revision | 退出码 3 拒绝（TypeError；状态经 D5 矩阵确认为 `out_of_date`） | PASS（行为）/ D7 |
| 运行期漂移 | 200 → 503 `out_of_date` → 恢复 200 | PASS |
| 数据库断开 / 恢复 | 运行中断库 `/health` 503 `unavailable`（`error=InterfaceError`）；断库期间启动拒绝；恢复后启动 200、`/health` 200 | PASS |
| 连续健康检查无连接泄漏 | 40/80/120 次后连接数恒为 2，停止后 0 | PASS |

---

## 8. 新发现问题（D7 / D8）

### D7（阻断，本轮回合新引入）— 生产门禁拒绝时构造错误消息崩溃：`TypeError: 'str' object is not callable`

- 位置：`src/agent/db/migration_readiness.py:133`（`require_current_migrations` 的 `raise RuntimeError(...)`）。
- 原因：字符串字面量与条件表达式直接相邻——

  ```python
  "生产数据库迁移检查未通过，拒绝启动 API：" f"status=..." f"expected=..."
  (
      "请修复 alembic.ini / migrations 部署文件。"
      if status["status"] == "configuration_error"
      else "请先备份数据库，再执行 alembic upgrade head。"
  )
  + "不要依赖..."
  ```

  Python 把 `"..." (...)` 解析成对字符串的**调用**（少了一个 `+` 或缺少一段字面量拼接），所以只要门禁拒绝就会在 `raise` 行先抛 `TypeError`。
- 影响：① 所有生产拒绝启动场景（未迁移 / out_of_date / unknown / empty / configuration_error / unavailable）都变成裸 `TypeError`，运维看不到 status、current/expected 和处置建议；② `import` 时产生 `SyntaxWarning: 'str' object is not callable; perhaps you missed a comma?`（pytest 已报出）；③ `mypy --strict src/` 失败（CI 的 mypy 步骤在 ruff 修好后会红）；④ 现有测试无一覆盖 `require_current_migrations()` 失败分支（新测试只测 `get_migration_status()`，`test_production_startup_checks_migrations_before_init_db` 把 `require_current_migrations` mock 掉了），所以没被拦住。功能上仍 fail-closed（实测全部退出码 3、表 0 张），但诊断能力与门禁文案全丢。
- 证据：`mypy 02_mypy.txt`、`04_test_migration_readiness.txt` 的 SyntaxWarning、`round2/probes/d5/matrix.json`（`gate_config_error`/`gate_out_of_date` 均 `TypeError`）、`round2/db/sqlite_A_unmigrated_production/uvicorn.log` 末尾、`round2/postgres/A_pg_unmigrated/uvicorn.log`。
- 建议修复：把条件表达式拼成一个变量再 `+`，或改成两段 f-string 以外的显式拼接，例如 `message = ( ... + ("请修复…" if ... else "请先备份…") + "不要依赖…")`，然后 `raise RuntimeError(message)`；同时补一个直接调用 `require_current_migrations()` 失败分支的测试（断言 `RuntimeError` 消息含 `status=configuration_error` 与对应文案），并跑 `mypy --strict src/`。

### D8（阻断，本轮回合新引入）— `test_b5_reliability` 进程内跑 Alembic 升级污染全局 logging，导致 6 个其它单元测试失败

- 根因：D2 的修复让 `test_startup_fails_in_production_without_enabled_agent` 在测试进程内调用 `alembic.command.upgrade(...)`；`migrations/env.py:28` 的 `fileConfig(config.config_file_name)` 使用默认 `disable_existing_loggers=True`，于是把进程里已存在的 106–108 个 logger 全部 `disabled=True`（relay/输出到 caplog 的用例从此拿不到日志）。探针：`round2/probes/log_pollution_probe.txt`（升级前 `disabled_loggers=0`，升级后 `108`，`probe.logger.disabled=True`）。
- 表现：`pytest tests/unit_tests` → 9 failed（3 基线既有 + 以下 6 项）；同一批用例在基线 `aa63423` 或去掉 b5 后都不失败：
  - `test_notifier_summary.py::test_all_three_channels_receive_same_notification`（单独跑 5 passed；`b5 + notifier` → failed）
  - `test_phase3_review_validation.py::test_b_retry_intent_store_outage_is_not_treated_as_empty`（单独 7 passed；`b5 + 它` → failed）
  - `test_phase3_runtime_invariants.py::test_f2_retry_audit_failure_keeps_new_run_ownership` / `test_f4_start_active_run_failure_compensates_run` / `test_f4_compensation_failure_leaves_run_for_reconciler`（单独全过；`b5 + 它` → 3 failed）
  - `test_result_outbox.py::test_persist_failure_blocks_send`（`outbox` 单独只挂基线那 1 项；`b5 + outbox` → 多挂这一项）
  - 失败形态均为 `assert "<日志消息>" in ""` / `any(...)` 为假（`caplog` 之类拿到空日志）。
- 影响：`pytest tests/unit_tests` 与完整套件红色（CI 的 pytest 步骤在 D1/D7 修好后会红），属于本轮新增回归，与基线 3 个既有失败不同来源。
- 证据：`round2/logs/07_unit_tests.txt`、`round2/logs/10_full_suite.txt`、`round2/probes/log_pollution/*.txt`、`round2/probes/log_pollution_probe.txt`。
- 建议修复（二选一或都做）：① `migrations/env.py:28` 改 `fileConfig(config.config_file_name, disable_existing_loggers=False)`（同时也让生产 CLI 迁移不再关掉别的 logger）；② b5 测试改为子进程跑 alembic（`subprocess.run([sys.executable, "-m", "alembic", ...], env={...DATABASE_URL...})`），不在测试进程内执行 `fileConfig`（顺带避免 D2 里 20 次重复的 upgade 开关全局状态）；并在测试 `finally` 里恢复 logging（例如重新 `setup_logging`）更稳。

---

## 9. 完整代码审查（第四、八组检查点，除 D7/D8 外）

| 检查点 | 结论 |
|---|---|
| 不必要的全局状态 | 有且仅有一处：`_load_script_directory` 的进程级 `lru_cache(maxsize=1)`（有意缓存、无 PROJECT_ROOT 键，见 §6 附注）；`migrations/env.py` 的 `fileConfig` 属既有全局副作用，被 D2 的测试放大成 D8 |
| 测试污染 | **D8**（logging）；另 `test_b5_reliability` 升级后会在 tmp 库上留下表（在 tmp_path，无污染）；`_migration_status_from_connection` 默认 `scripts=None` 走缓存，新测试把 `_load_script_directory` 整体替换，不碰缓存 |
| 异常吞掉 | `get_migration_status` 两段 `except Exception` 都 `logger.exception` 后返回显式状态（configuration_error / unavailable），不是静默；`require_current_migrations` 失败分支因 D7 抛 TypeError 属于未预期异常，栈完整输出（不吞） |
| 启动失败资源未释放 | 门禁失败发生在 `init_db` 之前，连接用 `async with engine.connect()` 释放；实测失败后（0 字节 sqlite / PG 未迁移）重跑迁移即可启动 200，无残留锁/连接（`round2/db/sqlite_A_recovery/`、`phase6_*`） |
| 数据库连接池 | 健康检查后的 PG 连接数 40/80/120 次恒为 2、停止为 0；SQLite 探针 pool 无 checked-out 残留 |
| 误报健康路径 | 未发现：未迁移/漂移/不可用/配置缺失全部 fail-closed（除 D7 把异常类型换掉，退出码仍 3）；`/health` 只在 `ok=true` 返回 200 |
| 不合理异常信息 | **D7**（TypeError 取代明确的分类提示）；另 `require_current_migrations` 文案对 configuration_error 已被 D5 覆盖 |
| 迁移配置缺失时继续启动路径 | 未发现：scripts 加载失败立即返回 `configuration_error`，门禁拒绝（实测 `round2/probes/d4/prod_no_alembic_ini` 退出码 3） |
| 安全日志泄漏 | 未发现（D4 PASS）；`main.py` 只打印驱动前缀，`session.py` 用 `make_url().render_as_string(hide_password=True)`，异常栈不含密码 |
| 其它 | `settings.db_url.split(":", 1)[0]` 在 URL 含用户/密码时只取 scheme+driver（正确）；若未来 scheme 之外有人把密码放在第一个冒号前不成立，属可接受写法 |

---

## 10. 第二轮判定（任务 §12 十二条）

| # | 条件 | 结果 |
|---|---|---|
| 1 | Ruff 通过 | **FAIL**（D1：`test_b5_reliability.py:7` I001） |
| 2 | D2 回归通过 | PASS（20/20，断言未改）— 但引出 D8 |
| 3 | D3 文档路径实际执行通过 | PASS（三个 cwd 全部 exit 0；修正了首轮脚手架） |
| 4 | D4 日志无密码泄漏 | PASS（假 URL + 真实错误密码） |
| 5 | D5 配置错误分类准确 | 矩阵 PASS；**错误提示路径 FAIL（D7）** |
| 6 | D6 缓存行为正确 | PASS |
| 7 | 新增测试通过 | PASS（9 passed） |
| 8 | 全量测试没有新增失败 | **FAIL**（+6 新失败 = D8） |
| 9 | SQLite 和 PostgreSQL 核心验证通过 | PASS（行为层；拒绝原因的类型见 D7） |
| 10 | GitHub CI 两个 Python 版本通过 | **FAIL**（均红在 ruff） |
| — | Mypy strict（本轮新增门槛，也在 CI 里） | **FAIL**（D7：`"str" not callable`） |

**结论：PR #21 保持 Draft。** 本轮已确认修复到位的有：D3（README 路径）、D4（日志脱敏）、D5 的分类矩阵、D6（脚本元数据缓存，行为符合要求）、D2 的功能目标（测试真正走到“没有启用 Agent”校验且断言未变、20 次稳定）。仍阻断合并的是：**D1（Ruff，CI 两个版本红）、D7（门禁消息构造 TypeError + mypy strict 红 + SyntaxWarning）、D8（新增 6 个单元测试污染失败，CI pytest 必红）**。

---

## 11. 第二轮证据索引（`artifacts/pr21-production-migration-readiness/round2/`）

- `logs/01_ruff.txt` `02_mypy.txt` `03_codespell.txt` `04_test_migration_readiness.txt` `05_test_b5_reliability.txt` `06_d2_test_20x.txt` `07_unit_tests.txt` `08_unit_tests_BASE_aa63423.txt` `09_integration_tests.txt` `09b_integration_skips.txt` `10_full_suite.txt`
- `ci_checks_evidence.txt`：PR head、`gh pr checks`（3.12/3.11 均 fail）、run 51383031491 ruff 原文
- `probes/d4/`、`probes/d4_summary.json`：假 PG URL 四个场景（日志已脱敏）
- `probes/d5/matrix.json`：9 类状态 + 门禁拒绝实测（TypeError）
- `probes/d6/cache_probe.json`、`load_revisions_probe.txt`：缓存命中、单次扫描、revision 实时变化、连接池
- `probes/log_pollution_probe.txt`：升级前后 disabled logger 数（0 → 108）与来源行
- `probes/log_pollution/*.txt`：b5 与 notifier/phase3/review_validation/outbox 的两两组合对照
- `db/sqlite_*/`（A、B、C、D、E、F、G1、G2、A_recovery）、`postgres/{A,B,C,D}_*/`、`postgres/phase6_db_down_and_leak/`、`postgres/phase6_conn_stability/`
- `systemd/systemd_d3.log`：D3 三个 cwd 实跑（含脚手架失败与修正说明）
- `scripts/`：本轮全部复跑脚本（占位符版）

---
---

# 第一轮验证记录（生产提交 `911131bff6509c785490e123e9b32263bbba9609`，历史，原文保留）

> 以下为第一轮（2026-12-23）报告的原始内容，已被本轮复验更新取代；保留用于追溯失败尝试与第一轮发现的 D1–D6 原始证据。

## 0. 结论摘要

| 项 | 结果 |
|---|---|
| 生产提交 SHA 校验 | PASS（`gh pr view 21` headRefOid = `911131b…609` = 实际检出 HEAD） |
| 新增测试 `test_migration_readiness.py` | PASS（8 passed） |
| 完整单元测试 | **FAIL**（563 passed / **4 failed**：1 项由本 PR 引入的回归 + 3 项基线既有失败） |
| 集成测试 | PASS（111 passed / 3 skipped，跳过原因已说明） |
| 完整测试套件 | **FAIL**（674 passed / 4 failed / 3 skipped） |
| Ruff | **FAIL**（`src/agent/api/main.py:12 I001`，基线干净；GitHub CI 同一阶段红灯） |
| Mypy strict | PASS（112 files，0 issue） |
| Codespell | PASS |
| SQLite 生产启动门禁（A–G） | PASS（7/7） |
| PostgreSQL 生产启动门禁（A–D） | PASS（4/4） |
| systemd 文档（三种 cwd + 数据目录权限） | PASS（1 处测试环境偏差：git clone 用同 commit 归档替代） |
| Docker SQLite | PASS |
| Docker PostgreSQL | PASS |
| Docker rootless | NOT RUN（环境只有 rootful docker，未模拟成通过） |
| 部署文档“不依赖当前目录” | **FAIL（部分）**：`deploy/README.md` 仍有两处相对路径命令（§一 `cp .env.example .env`、§四 `sudo cp deploy/nginx-xiaoxiao.conf …`） |
| 失败场景 / 恢复（阶段六 12 项） | PASS（12/12） |
| 异常时是否泄露数据库密码 | **FAIL（既有缺陷，非本 PR 引入）**：启动日志打印未打码的 `DATABASE_URL`，PostgreSQL 部署时含明文密码 |

**是否建议 PR #21 从 Draft 转 Ready：不建议（NO）。** 有 3 个必须修的问题（见 §7：Ruff 红灯 / 既有单元测试回归 / 文档两处相对路径），另有 1 个既有安全缺陷建议同批处理。功能本身（生产迁移门禁）经验证工作正常：未迁移库不会被 `create_all` 伪装成健康库，运行期漂移 / 数据库不可用 / 配置缺失全部 fail-closed。

### 状态计数（逐项清单口径，明细见各节）

| 阶段 | PASS | FAIL | NOT RUN | SKIPPED |
|---|---|---|---|---|
| 一 代码审查（12 项） | 12 | 0 | 0 | 0 |
| 二 质量门禁与回归（7 条命令） | 4 | 3 | 0 | 0 |
| 三 SQLite 场景（A–G） | 7 | 0 | 0 | 0 |
| 四 PostgreSQL 场景（A–D） | 4 | 0 | 0 | 0 |
| 五 部署文档 / systemd / 权限 / Docker | 4 | 1 | 1 | 0 |
| 六 异常与恢复（17 项） | 16 | 1 | 0 | 0 |
| **合计** | **47** | **5** | **1** | **3** |

FAIL 5 项：Ruff 红灯、完整单元测试（含 1 项本 PR 回归）、完整测试套件、部署文档相对路径残留、启动日志泄露数据库密码（既有）。NOT RUN 1 项：Docker rootless。SKIPPED 3 项（测试内条件跳过，未计入 PASS）：`XIAOXIAO_PG_URL` 未设置 ×1、`XIAOXIAO_REAL_AGENT=1` 未设置 ×2。

---

## 1. 测试环境信息

| 项 | 值 |
|---|---|
| 宿主机 | MacBook Air M1 / 8 GB / macOS 14.8.9 (23J631) |
| Python（测试/验证运行） | CPython 3.12.12（uv 管理的解释器） |
| uv | 0.10.7（宿主）/ 0.14.0（Lima VM 内按 README 新装） |
| SQLite（应用 venv） | 3.50.4 |
| Alembic / SQLAlchemy / FastAPI | 1.20.1 / 2.1.9 / 0.165.0 |
| 依赖环境 | `~/myAgent-pr21/.venv`（`uv sync --frozen --extra postgres`，含 `postgresql` extra）；宿主机 `~/myAgent/.venv`（缺 `psycopg`/`langgraph-checkpoint-postgres`，故 PG 验证改用前者并保留首次失败证据） |
| Ruff / Mypy | 0.15.5 / 1.19.1 |
| PostgreSQL | **16.16**（`postgres:16-alpine` 容器，运行在 Lima VM 内；宿主经 `127.0.0.1:15432` 访问；已验证 `select version()`） |
| Lima | 2.3.0（VM `myagent-p20`，Ubuntu 24.04，aarch64，3 CPU / 3 GB） |
| Docker | 29.1.3（VM 内 `docker.io`，**rootful**） |
| codespell | `uvx codespell --ignore-words=.codespellignore README.md src/` |

---

## 2. 第一阶段：代码审查（静态 + 行为核对）

审查对象（全部在 `911131b` 上阅读）：`src/agent/db/migration_readiness.py`、`src/agent/db/session.py`、`src/agent/api/main.py`、`tests/unit_tests/test_migration_readiness.py`、`deploy/README.md`。

| # | 审查点 | 结论 | 依据 |
|---|---|---|---|
| 1 | Alembic 多 heads 比较 | PASS | `expected=sorted(scripts.get_heads())` 与 `current=sorted(get_current_heads())` 列表比较；真实仓库只有单 head `d0e1f2a3b4c5`，另做合成双 head 验证：`artifacts/.../multihead_probe.json`（两 head 均存在→current；只写了一 head→out_of_date；混入未知→unknown_revision） |
| 2 | `alembic_version` 不存在 | PASS | `inspect(connection).has_table("alembic_version")` → `missing`；SQLite 场景 A、PG 场景 A 均为 `status=missing` |
| 3 | 版本表为空 | PASS | 场景 E → `status=empty` |
| 4 | 旧 revision | PASS | 场景 C（SQLite）与 PG C → `status=out_of_date` |
| 5 | 未知 revision | PASS | 场景 D → `status=unknown_revision`（`scripts.get_revision` 的 ResolutionError 被单独分类） |
| 6 | Docker / systemd 下配置与 migrations 定位 | PASS | `alembic.ini` 用 `%(here)s/migrations` 绝对锚定；`PROJECT_ROOT = Path(settings.py).parents[3]`，Dockerfile 已 `COPY alembic.ini ./alembic.ini` + `COPY migrations ./migrations`；实测 `/app`（Docker）与 `/home/xiaoxiao/myAgent`（systemd）均定位成功（§5） |
| 7 | import 循环 | PASS | `migration_readiness` 只依赖 `agent.db.session.get_engine`；`session.py` 不 import 它；全仓 grep `migration_readiness` 仅 `api/main.py:46` |
| 8 | 异步连接未释放 | PASS | `get_migration_status` 用 `async with selected_engine.connect()`；实测 40 次 `/health` 后 PG 中该库连接数 = 2（`postgres/phase6_db_down_and_leak/result.json`） |
| 9 | 是否吞掉真正数据库异常 | PASS（行为已记录） | 异常不静默：`logger.exception` 记完整栈 + 返回 `status=unavailable`；启动门禁对 `unavailable` 同样拒绝启动（fail-closed）；运行期 `/health` 返回 503。注意归类问题见 §7-D5 |
| 10 | `/health` 503 序列化 | PASS | 实测 503 响应体完整可 JSON 解析（`db/sqlite_F_runtime_drift`、`postgres/D_pg_runtime_drift`）；`JSONResponse(content=payload)` 直接序列化，当前 payload 全为 JSON 原生类型（若以后加入 datetime 会抛 TypeError，建议改用 `JSONResponse` + `jsonable_encoder` 或保持类型约束） |
| 11 | 生产是否完全跳过 `create_all` 与 SQLite 手工补列 | PASS | `lifespan`：`if settings.is_production: require_current_migrations(); init_db(create_tables=False)`；`init_db` 中 `create_all` 与 `_ensure_sqlite_columns` 均在 `if create_tables:` 内；场景 A 未迁移库启动失败后表数 = 0 且日志无“数据表已就绪”；场景 B 日志为“数据库初始化完成（Alembic 管理表结构）” |
| 12 | 开发/测试环境原行为保留 | PASS | 场景 G1：全新库 create_all 建 25 表、无 `alembic_version`、`/health` 200、`status=not_required`；G2：手工删掉 `agents.permission_ceiling`/`active_runs` 后重启，两列被补回 |

**重点漏洞检查（任务点名）**：生产启动顺序是「先验迁移、后 `init_db(create_tables=False)`」，**不存在**先 `create_all` 再查 Alembic 的问题；`test_production_startup_checks_migrations_before_init_db` 也断言了门禁拒绝时 `init_db` 未被 await。

---

## 3. 第二阶段：代码质量与回归（每条命令、退出码、完整输出均在 `artifacts/.../logs/`）

| # | 命令 | 退出码 | 结果 | 日志 |
|---|---|---|---|---|
| 1 | `python -m pytest tests/unit_tests/test_migration_readiness.py -q` | 0 | **8 passed** | `logs/01_migration_readiness.txt` |
| 2 | `python -m pytest tests/unit_tests -q` | 1 | **563 passed, 4 failed**（59.26s） | `logs/02_unit_tests.txt` |
| 3 | `python -m pytest tests/integration_tests -q` | 0 | **111 passed, 3 skipped**（30.83s） | `logs/03_integration_tests.txt` |
| 3b | 同上 `-rs` 取跳过原因 | 0 | SKIPPED ×3：`test_hardening.py:241`（未提供 `XIAOXIAO_PG_URL`）、`test_real_agent_smoke.py:73/97`（需 `XIAOXIAO_REAL_AGENT=1`，会真花钱） | `logs/03_integration_tests_skips.txt` |
| 4 | `python -m pytest tests -q` | 1 | **674 passed, 4 failed, 3 skipped**（80.21s） | `logs/04_full_suite.txt` |
| 5 | `ruff check .` | 1 | **1 error**：`I001 Import block is un-sorted or un-formatted → src/agent/api/main.py:12`（新增第 46 行 import 超长应换行） | `logs/05_ruff.txt` |
| 6 | `mypy --strict src/` | 0 | Success: no issues found in 112 source files | `logs/06_mypy.txt` |
| 7 | `uvx codespell --ignore-words=.codespellignore README.md src/` | 0 | 无输出（干净） | `logs/07_codespell.txt` |

测试命令均在 `~/myAgent-pr21` 下执行，`PYTHONPATH=src` 指向 PR HEAD 树（已用 `python -c "import agent; print(agent.__file__)"` 核实）；跑完后 `uv.lock` 被测试改写已 `git checkout -- uv.lock` 还原。

### 3.1 4 个单元测试失败的归因（父提交对照，见 `artifacts/.../regression/`）

| 失败用例 | PR21 | 基线 `aa63423` | 归因 |
|---|---|---|---|
| `test_b5_reliability.py::test_startup_fails_in_production_without_enabled_agent` | FAILED | **PASSED** | **本 PR 引入的回归**：测试用 `APP_ENV=production` + 全新未迁移 SQLite 库启动，预期异常匹配「启用的 Agent」，现在先撞上迁移门禁 `RuntimeError: 生产数据库迁移检查未通过…status=missing`。PR 未同步更新这个既有用例 → CI 的 pytest 阶段（ruff 已红，修完后会轮到它）必红。证据：`regression/b5_startup_test_PR21.log`、`regression/b5_startup_test_BASE_aa63423.log` |
| `test_recovered_retry.py::test_terminal_run_not_overwritten_and_no_retry` | FAILED | FAILED | 基线既有（与 `result_receipts` 拒绝冲突终态的逻辑与断言不一致） |
| `test_result_outbox.py::test_outbox_stats_exposes_pending_metrics` | FAILED | FAILED | 基线既有（实现多返回 `dead_letter_results`，断言写死旧键集合） |
| `test_result_receipts.py::test_recovery_does_not_override_terminal_run_state` | FAILED | FAILED | 基线既有（同类，断言 `receipt is not None` 与实际拒绝行为不一致） |

基线既有 3 项在 `regression/preexisting_3_failures_on_BASE.log` 中有独立运行记录（`3 failed`，exit 1）。它们不属于本 PR 范围，但意味着「完整测试套件通过」这一验收条件在本 PR 上无法满足。

### 3.2 CI 现状（GitHub Actions，run 51375636579）

`gh pr checks 21`：两个 job（Python 3.12 / 3.11）均 **fail（17s）**，失败步骤是「用 ruff 做代码检查」，与本地一致的 `I001 src/agent/api/main.py:12:1`。证据：`ci_checks_evidence.txt`。

---

## 4. 第三 / 四阶段：SQLite 与 PostgreSQL 真实数据库验证

所有库均为**全新独立库**（SQLite：`~/.hermes/cache/scratch/pr21/db/*.db`；PG：本地 Lima VM 内 `postgres:16-alpine` 容器中的 `pr21_a/b/c/d` 库），未连接任何生产库或真实数据。每次均以真实 `uvicorn agent.api.main:app` 进程启动（`APP_ENV=production`、随机测试令牌（≥16 位、互不相同）、`NOTIFY_CHANNEL=log`、独立 `CHECKPOINT_DB` / `EXECUTOR_IDEMPOTENCY_DB` / `INSTANCE_LOCK_NAME`）。

### 4.1 SQLite（证据 `artifacts/.../db/sqlite_*/result.json` + `uvicorn.log`）

| 场景 | 预期 | 实测 | 结论 |
|---|---|---|---|
| A 未迁移直接启动生产 API | 拒绝启动、不建业务表 | 进程退出码 **3**，`Application startup failed`；`RuntimeError: 生产数据库迁移检查未通过，拒绝启动 API：status=missing，current=[]，expected=['d0e1f2a3b4c5']`；库文件 0 字节、`tables_after=[]`，日志无 create_all | **PASS** |
| B 迁移后启动 | 200 / current / 注册表 + checkpointer | `alembic upgrade head` exit 0，revision `d0e1f2a3b4c5`，**26 张表**（含 `alembic_version`）；`/health` **200**，`ok=true`，`database_migrations={ok:true,status:current,current:[d0e1f2a3b4c5],expected:[d0e1f2a3b4c5]}`，`checkpointer=sqlite:…/langgraph_checkpoints.db`，`leader=true`；`GET /api/agents` 200 返回 **4 个 Agent**（claude_code/codex/hermes/mac_host） | **PASS** |
| C 旧 revision（`c9d0e1f2a3b4`） | 拒绝、out_of_date | 退出码 3，`status=out_of_date`，表清单未被改动（仍是迁移后的 26 表） | **PASS** |
| D 未知 revision（`deadbeef…`） | 拒绝、unknown_revision | 退出码 3，`status=unknown_revision` | **PASS** |
| E 空版本表 | 拒绝、empty | 退出码 3，`status=empty` | **PASS** |
| F 运行期漂移 | 503 → 恢复 200 | 启动后 `/health` 200 current；把 revision 改为 `c9d0e1f2a3b4` 后 `/health` **503**，`{"ok":false,"database_migrations":{"ok":false,"status":"out_of_date","current":["c9d0e1f2a3b4"],"expected":["d0e1f2a3b4c5"]},…}`；恢复 `d0e1f2a3b4c5` 后 `/health` **200**、`ok=true`、`status=current` | **PASS** |
| G 开发环境兼容 | create_all + 补列保留、不误 503 | G1：全新库 `APP_ENV=development` 直启 → 200、`status=not_required`、**25 表**、无 `alembic_version`；G2：`ALTER TABLE agents DROP COLUMN permission_ceiling/active_runs` 后重启 → 两列被 `_ensure_sqlite_columns` 补回，`/health` 200 | **PASS** |

注：SQLite 生产失败启动会留下 0 字节的 `jarvis.db` 文件（连接时创建），不含任何表，不构成“看起来已初始化”的库。首次 G 场景的尝试用了过于精简的手造 `agents` 表导致启动报 `no such column: agents.adapter_type`（测试脚手架问题，非产品缺陷），已改为 G1/G2 方案，原始失败日志保留在 `db/sqlite_G_development_compat/`。

### 4.2 PostgreSQL 16（证据 `artifacts/.../postgres/*/result.json` + `uvicorn.log`）

| 场景 | 预期 | 实测 | 结论 |
|---|---|---|---|
| A 全新 PG 库未迁移直接启动 | 拒绝、无表 | 退出码 **3**，`status=missing`；`pg_tables` **0 张**、无 `alembic_version` | **PASS** |
| B 迁移后启动 | 迁移成功、revision 一致、200、checkpointer=postgres、注册表加载 | `alembic upgrade head` exit 0；`alembic heads` → `d0e1f2a3b4c5 (head)`；revision=`d0e1f2a3b4c5`；**30 张表**（26 业务/版本表 + 4 张 langgraph checkpointer 表 `checkpoints, checkpoint_blobs, checkpoint_writes, checkpoint_migrations`）；`/health` **200** `ok=true` `status=current` `checkpointer=postgres`；`/api/agents` 返回 4 个 Agent | **PASS** |
| C 旧 revision（`c9d0e1f2a3b4`） | 拒绝、out_of_date、不 create_all | 退出码 3，`status=out_of_date`，表清单未变 | **PASS** |
| D 运行期状态变化 | 503、恢复 200 | 200 → 改旧 revision → **503**（`status=out_of_date`, `ok=false`）→ 恢复 → **200** `ok=true` | **PASS** |

失败尝试（保留）：第一次 PG B 用宿主机共享 venv 运行时报 `RuntimeError: DATABASE_URL 指向 PostgreSQL，但没装 checkpointer 依赖。请执行：uv add 'langgraph-checkpoint-postgres' 'psycopg[binary]'`（退出码 3）；这是因为该 venv 未按 README 跑 `uv sync --extra postgres`，属验证环境问题，已新建 `~/myAgent-pr21/.venv`（`uv sync --frozen --extra postgres`）后通过。日志：`postgres/B_attempt1_missing_pg_extra/uvicorn.log`。

---

## 5. 第五阶段：部署文档真实验证

### 5.1 systemd（Lima VM `myagent-p20`，Ubuntu 24.04，全新重建 `xiaoxiao` 用户）

做法：先删除上一轮遗留的 `xiaoxiao` 用户与 unit（`userdel -r`）保证“首次执行”；然后按 `deploy/README.md` 第三节逐条执行，**每条命令分别放在 `/tmp`、`/home/xiaoxiao`（家目录）、`/home/xiaoxiao/myAgent`（项目目录）三个 cwd 下运行**。唯一偏差：`git clone git@github.com:…`（私有仓库、`xiaoxiao` 系统用户没有 SSH key）改为同 commit（`911131b`）的 `git archive` 归档落盘；归档内容与提交一致。完整日志：`artifacts/.../systemd/systemd_run.log`（第一轮，含脚手架 cd 权限失败）、`systemd/systemd_run_part2.log`（修正 harness 后的完整通过记录）。

| 检查项 | cwd | 结果 | 证据 |
|---|---|---|---|
| `sudo useradd --system --create-home --shell /usr/sbin/nologin xiaoxiao` | 任意 | exit 0 | part2 log / run.log |
| `install -d -o xiaoxiao -g xiaoxiao -m 750 …/data` | `/tmp` | exit 0，`data=xiaoxiao:xiaoxiao mode=750` | part2 log |
| `curl -LsSf https://astral.sh/uv/install.sh \| sudo -u xiaoxiao sh` | `/tmp` | exit 0（uv 0.14.0） | run.log S2a |
| `sudo -u xiaoxiao sh -c 'cd /home/xiaoxiao/myAgent && uv sync --frozen --no-dev --extra postgres'` | `/tmp` | exit 0 | run.log S2b |
| 同上 `uv sync` | 家目录（`sudo -u xiaoxiao bash -lc 'cd ~ && …'`） | exit 0 | run.log S2c（修正后 part2 未重复） |
| `.env.example` 找到并 `cp .env.example .env` | `/tmp`（绝对路径）与项目目录（相对路径） | 均 exit 0 | part2 log S3a / S3b |
| `uv run alembic upgrade head` | 项目目录 | exit 0，建表 26 张，head `d0e1f2a3b4c5` | part2 log S4a |
| `uv run alembic current` | 家目录 | exit 0 显示 `d0e1f2a3b4c5 (head)` | part2 log S4b |
| `sudo cp …/deploy/xiaoxiao.service /etc/systemd/system/xiaoxiao.service` | `/tmp` | exit 0 | part2 log S5a |
| `systemctl daemon-reload` + `enable --now xiaoxiao` | 家目录 | exit 0 | part2 log S5b/S5c |
| 服务状态 | — | `is-active=active`，`NRestarts=0`（启动后 10s 复查仍 0），无 `226/NAMESPACE` / `Permission denied` / `Traceback` | part2 log |
| `/health` | — | **200**，`ok=true`，`database_migrations.status=current`，`checkpointer=sqlite:/home/xiaoxiao/myAgent/data/langgraph_checkpoints.db`，`leader=true` | part2 log |

失败记录（保留）：第一轮脚本里我用裸 `cd /home/xiaoxiao...` 模拟 cwd，因 `/home/xiaoxiao` 是 750 目录、非 root 无法进入导致 S2c/S3/S4/S5 报 `cd: Permission denied`，属于**验证脚手架问题**（run.log 第 134–180 行）；修正为 `sudo bash -c 'cd <cwd> && <命令>'` 后全部通过。

### 5.2 数据目录权限（750）

| 检查 | 结果 |
|---|---|
| `xiaoxiao` 用户能写（含服务自身写入 `jarvis.db`、`langgraph_checkpoints.db`） | PASS：`sudo -u xiaoxiao` 写 `.pr21_probe` 成功；data 内文件属主均为 `xiaoxiao:xiaoxiao` |
| root 能备份到独立目录 | PASS：`tar czf /root/pr21-backup/data-backup.tgz` 成功（目录 700） |
| 普通无权限用户不能读 | PASS：`nobody` 列目录 exit 2、读 `jarvis.db` exit 1 |
| 加入 `xiaoxiao` 组的专用备份账号可读（文档口径“或把专用备份账号加入目录所属组”） | PASS：`pr21backup` 入组前 exit 2 → 入组后 exit 0 |
| 未使用 777 | PASS：`stat` = `750`（目录）、文件 644，父目录 `/home/xiaoxiao` 亦为 750 |
| 服务不因目录权限反复重启 | PASS：`NRestarts=0`，journal 近 3 分钟 0 条 NAMESPACE/Permission denied |

### 5.3 Docker Compose（VM 内 rootful docker 29.1.3；镜像从 `911131b` 重新构建，`docker compose build api` exit 0）

日志：`artifacts/.../docker/docker_run.log`（构建 + 首次 SQLite 门禁）、`docker_run_part2.log`（SQLite 全流程 + PG 门禁）、`docker_run_part3_pg.log`（PG 全流程）。脚手架失败记录（保留）：第一轮 `docker_run.log` 因 `docker compose run` 吞掉 heredoc 的剩余 stdin，脚本在 SQLite 门禁检查后提前退出；第二轮改为 VM 内脚本文件后跑通 SQLite 全流程，但在 PG 的 `PG_TABLES_BEFORE_MIGRATE` 那一行因 shell 引号转义语法错误（`syntax error near unexpected token '('`，exit 2）中断，随后把 PG 剩余步骤拆到 `docker_pg_part3.sh` 跑完（全流程通过）。

| 场景 | 检查 | 实测 | 结论 |
|---|---|---|---|
| Docker SQLite | 迁移前启动被拒 | `docker compose up -d api` → `State=restarting ExitCode=3 RestartCount=5`，日志含 `status=missing` 门禁文案；`/app/data/jarvis.db` 0 字节、`tables=[]` | **PASS** |
| | 迁移 → 启动 | `docker compose run --rm --no-deps api alembic upgrade head` exit 0；`up -d` 后 `/health` **200**、`status=current`、`checkpointer=sqlite:/app/data/langgraph_checkpoints.db`；库 **26 表**、rev `d0e1f2a3b4c5` | **PASS** |
| | UID 10001 能读写 data | `docker exec xiaoxiao-api id` = `uid=10001(xiaoxiao)`；`touch /app/data/.probe` → `WRITE_OK`；宿主 `ls -lan data` = `10001:10001`、目录 750；`RestartCount=0`、`Config.User=xiaoxiao` | **PASS** |
| Docker PostgreSQL | 迁移前启动被拒 | `--profile postgres up -d api` → `RestartCount=8 ExitCode=3`，门禁文案 `status=missing`；PG `pg_tables` = **0** | **PASS** |
| | 迁移 → 启动 | `run --rm --no-deps api alembic upgrade head` exit 0；`alembic_version`=`d0e1f2a3b4c5`；`/health` **200** `status=current` `checkpointer=postgres`；checkpoint 表 4 张；`agents` 4 行；PG 共 **30 表** | **PASS** |
| | UID 10001 写 data | `id`=10001，`WRITE_OK`，`RestartCount=0` | **PASS** |
| Docker rootless | — | 环境只有 rootful `docker.io`（29.1.3），**NOT RUN**（未声称通过；README 已写 rootless UID 映射注意事项） | **NOT RUN** |

### 5.4 文档“不依赖原始 shell 当前目录”——发现残留（FAIL）

PR 只修了 §三（systemd）。以下两处仍是相对路径，在项目目录之外执行会失败（VM 内实测，日志：`systemd/nginx_and_section1_relative_path_probe.log`）：

1. `deploy/README.md:17` — §一 `cp .env.example .env`：从 `/tmp` 执行报 `cp: cannot stat '.env.example': No such file or directory`（exit 1）。
2. `deploy/README.md:137` — §四 `sudo cp deploy/nginx-xiaoxiao.conf /etc/nginx/conf.d/`：从 `/tmp` 执行报 `cp: cannot stat 'deploy/nginx-xiaoxiao.conf': No such file or directory`（exit 1）。

---

## 6. 第六阶段：异常与恢复（含假健康 / 偷建表 / 泄漏检查）

| # | 场景 | 预期 | 实测 | 结论 | 证据 |
|---|---|---|---|---|---|
| 1 | 数据库连接不可用 | 拒绝启动；不假健康 | 启动时 PG 不可达 → 退出码 3；运行期间停掉 PG 容器 → `/health` **503**，`database_migrations={ok:false,status:"unavailable",error:"InterfaceError"}`（响应体不含堆栈/凭据）；40 次连续 `/health` 后 PG 连接数仍为 2（无泄漏） | **PASS** | `postgres/phase6_db_down_and_leak/result.json` |
| 2 | Alembic 配置文件不存在 | 拒绝启动 | 复制树去掉 `alembic.ini`：退出码 3，`status=unavailable`（底层 `alembic.util.exc.CommandError: No 'script_location' key found in configuration.` 只进日志） | **PASS**（归类缺陷见 D5） | `phase6_alembic_config/no_alembic_ini/` |
| 3 | migrations 目录缺失 | 拒绝启动 | 去掉 `migrations/`：退出码 3，`CommandError: Path doesn't exist: …/migrations` | **PASS**（同上） | `phase6_alembic_config/no_migrations_dir/` |
| 4 | 版本表不存在 | 拒绝 | `status=missing`（SQLite A / PG A） | **PASS** | §4 |
| 5 | 版本表为空 | 拒绝、empty | exit 3，`status=empty` | **PASS** | §4.1 E |
| 6 | revision 落后 | 拒绝、out_of_date | exit 3，`status=out_of_date`（SQLite C、PG C、迁移链中途 `b2c3d4e5f6a7` 亦同） | **PASS** | `db/sqlite_C_old_revision`, `phase6_interrupted/mid_chain` |
| 7 | revision 不存在 | 拒绝、unknown_revision | exit 3，`status=unknown_revision` | **PASS** | §4.1 D |
| 8 | 迁移执行中断（`alembic upgrade head` 被 SIGKILL） | 不假健康；可恢复 | 0.35s 时 `kill -9`（exit -9），`alembic_version` 为空、API 拒绝启动（exit 3）；重跑 `alembic upgrade head` exit 0 → head，再启动 `/health` 200 | **PASS** | `phase6_interrupted/killed_upgrade/result.json` |
| 9 | 迁移完成后 API 启动 | 200 | SQLite/PG/systemd/Docker 均 200 current | **PASS** | §4、§5 |
| 10 | 运行期间迁移状态变化 | 503 | SQLite F、PG D 均 503 `out_of_date`，恢复后 200 | **PASS** | §4 |
| 11 | 数据库恢复后重新启动 | 能正常启动 | 停库期间重启失败（exit 3），恢复 PG 容器后再启动 200 `status=current` | **PASS** | `postgres/phase6_db_down_and_leak` |
| 12 | 开发环境仍可正常启动 | 保留原行为 | 见 G1/G2 | **PASS** | §4.1 G |
| 13 | 假健康 | 不应出现 | 所有未迁移/漂移/不可用场景均为拒绝启动或 503；无一次“未迁移却 200” | **PASS** | 全量日志 |
| 14 | create_all 偷偷建表 | 不应出现 | 未迁移库启动失败后 SQLite 表数 0、PG 表数 0（Docker 两条路径同样 0） | **PASS** | §4、§5.3 |
| 15 | 数据库连接泄漏 | 不应出现 | 40 次 `/health` 后连接数 2，进程退出后连接归零 | **PASS** | 同上 |
| 16 | 启动失败后无法再次启动 | 不应出现 | 失败后：迁移→可启动；恢复 DB→可启动；修复配置→可启动，无需手工清锁（`instance_locks` 未阻塞） | **PASS** | §4、§6 |
| 17 | 异常路径泄露数据库密码 / Token | 不应泄露 | **发现泄露**：启动首行 INFO 日志打印原始 `DATABASE_URL`，PG 部署含明文密码（`main.py:82` 与 `session.py` 的“已连接”行）；门禁异常文案本身不含 URL/令牌 | **FAIL（既有缺陷 D4，非本 PR 引入）** | `postgres/C_pg_old_revision/uvicorn.log`、`postgres/B_pg_migrated/uvicorn.log`（入库版本已把测试密码替换为 `<TEST_PG_PASSWORD>`；原始文本含明文） |

---

## 7. 发现的问题与建议

### 必须修（阻断 PR 转 Ready）

**D1 Ruff 红灯（本 PR 引入）** — `src/agent/api/main.py:12 I001`，来自新增 import 行（`from agent.db.migration_readiness import get_migration_status, require_current_migrations`，超过行宽应拆成括号多行）。基线 `aa63423` `ruff check .` 干净（All checks passed）；GitHub CI 两个 job 均因此失败。修复：`ruff check --fix src/agent/api/main.py` 或手工括号换行，然后重跑 `ruff check .`。

**D2 既有单元测试回归（本 PR 引入）** — `tests/unit_tests/test_b5_reliability.py::test_startup_fails_in_production_without_enabled_agent`：基线通过、PR HEAD 确定性失败（各单独运行 1 次，PR 失败 / 基线通过；完整套件内亦失败）。根因：该测试在 `APP_ENV=production` 下用**全新未迁移** SQLite 库驱动 `lifespan`，预期报“启用的 Agent”，现在首先被迁移门禁拦下。生产行为符合本 PR 的设计，需更新测试（先跑 `alembic upgrade head` 或使用已迁移库 / 临时把门禁 monkeypatch）而不是放宽断言。否则 CI 的 pytest 阶段在 D1 修复后会立即变红。

**D3 部署文档仍有两处依赖当前目录** — `deploy/README.md:17`（§一 `cp .env.example .env`）与 `deploy/README.md:137`（§四 `sudo cp deploy/nginx-xiaoxiao.conf /etc/nginx/conf.d/`）。与 PR“所有命令不依赖 cwd”的目标不一致；实测从 `/tmp` 执行均失败。修复：改为绝对路径（`/home/xiaoxiao/myAgent/...` 或明示 `cd /home/xiaoxiao/myAgent`）。

### 建议修（既有缺陷，可同批或另开卡）

**D4 启动日志泄露数据库密码（既有，base 同）** — `src/agent/api/main.py:82` 直接记录 `settings.db_url`；PostgreSQL 部署时 `postgresql+asyncpg://user:password@host/db` 明文进 journald/容器日志，且发生在迁移门禁判断之前（即门禁拒绝启动的日志里也有密码）。证据：`postgres/*/uvicorn.log`（原始文本为明文，本报告证据已脱敏）。建议：入库/打印前统一走 `sqlalchemy.engine.make_url(...).render_as_string(hide_password=True)`（`session.py:36` 已有类似效果），并加一条断言日志不含 `:` 后密码的测试。

**D5 配置错误被归类为 `unavailable`（本 PR 新增代码）** — `migration_readiness.py:83-85`。`alembic.ini` 缺失或 `migrations/` 缺失时 `ScriptDirectory.from_config` 抛 `CommandError`，被 `get_migration_status` 的兜底 `except` 捕获为 `status=unavailable`，代码里 `configuration_error` 分支（`expected` 为空）实际不可达；门禁文案统一提示“请先备份数据库，再执行 alembic upgrade head”，对配置错误有误导。建议：把 `Config/ScriptDirectory` 的构造移到 `try` 之外或单独捕获，返回 `status=configuration_error` 并在 `require_current_migrations` 的消息里区分“配置/路径问题”与“数据库未迁移”。

**D6 `/health` 每次探测都做一次 Alembic 扫描与新建连接（本 PR 新增）** — 实测每次 `/health` 都会在日志里出现一条 `alembic.runtime.migration | Context impl …`（`logs` 与 `postgres/B_pg_migrated/uvicorn.log` 可见），Docker HEALTHCHECK 每 30s 一次。无泄漏（连接池 2 条），但属可优化项：可缓存 ScriptDirectory（heads 只在代码变更时变化）或给迁移状态检查加短 TTL 缓存。

**观察项（非缺陷）**：生产 SQLite 在门禁拒绝启动后会留下 0 字节 `jarvis.db`（连接即创建），不含表结构，不构成“看起来已初始化”；`/health` 503 用 `JSONResponse(content=payload)` 直接序列化，当前字段全为 JSON 原生类型，若日后加入 datetime 会 500，建议保持类型约束或改用 `jsonable_encoder`。

---

## 8. 最终验收清单对照（任务第十节）

| 验收条件 | 结果 |
|---|---|
| 新增测试全部通过 | PASS（8/8） |
| 完整测试套件通过 | **FAIL**（4 failed，其中 1 项为本 PR 回归 D2，3 项基线既有） |
| Ruff、Mypy、Codespell 通过 | **FAIL**（Ruff 1 error D1；Mypy/Codespell PASS） |
| SQLite 生产启动门禁真实通过 | PASS |
| PostgreSQL 生产启动门禁真实通过 | PASS |
| 未迁移数据库不会被 create_all 伪装成健康 | PASS（SQLite/PG/Docker 三路径均 0 表） |
| 正常迁移后的 API 能启动 | PASS |
| 运行期间迁移异常会让健康检查返回 503 | PASS |
| 开发环境原有行为没有回归 | PASS |
| systemd 文档从不同工作目录执行成功 | PASS（§三 全部命令；§一、§四 有残留 D3 — 若验收按“整份文档”口径则 FAIL） |
| 数据目录权限和备份说明正确 | PASS |
| 没有未解释的失败项 | FAIL（现存失败项均已定位：D1/D2 本 PR 引入、3 项基线既有、D3 文档、D4 既有安全项） |

**建议**：PR #21 保持 Draft；修复 D1、D2、D3（并建议顺带 D4）后重新触发 CI，本轮验证脚本（`artifacts/.../scripts/`）可直接复跑回归。

---

## 9. 尚未解决的问题 / 上线风险

1. D1/D2/D3 未修复前 PR 不可合并；GitHub CI 红灯。
2. 3 项基线既有单元测试失败（recovered_retry / result_outbox / result_receipts）将长期让“完整套件绿”无法达成，建议单独开卡。
3. D4：PostgreSQL 部署的启动日志把数据库密码写进日志系统（既有问题）；本轮所有 PG 验证日志的原始文本均含该明文，入库前已统一脱敏为 `<TEST_PG_PASSWORD>`。
4. Docker rootless 未验证（NOT RUN）——rootful Docker 下 UID 10001 已通过，rootless 的 user-namespace UID 映射仍未实测。
5. systemd 验证中 `git clone` 步骤用同 commit 归档替代（VM 内 `xiaoxiao` 无 GitHub 部署密钥）；克隆路径本身未在本轮实测。
6. 运行期迁移漂移的 `/health` 503 是单个进程的实际行为；多副本下各副本都会返回 503（未做多副本实验）。
7. 迁移门禁只比较 revision 是否等于代码 heads，不校验“表结构真实差异”（例如手工改表）。这符合本 PR 的设计范围，但不是完整数据库一致性校验。

---

## 10. 证据索引（均在 `artifacts/pr21-production-migration-readiness/`）

- `logs/01..07_*.txt`：阶段二 7 条命令的完整输出（含退出码）
- `regression/`：D2 基线 vs PR 对照日志、3 项基线既有失败日志
- `ci_checks_evidence.txt`：PR #21 GitHub Checks 红灯 + ruff 步骤原文
- `multihead_probe.json`：合成双 heads 比较结果
- `db/sqlite_*/`：SQLite A–G、迁移中断、链中途场景的 `result.json` + `uvicorn.log`
- `postgres/*/`：PG A–D、首次缺依赖失败、数据库不可用/恢复/连接数场景
- `phase6_alembic_config/`：alembic.ini 缺失 / migrations 目录缺失
- `systemd/systemd_run.log`、`systemd/systemd_run_part2.log`、`systemd/nginx_and_section1_relative_path_probe.log`
- `docker/docker_run.log`（构建）、`docker_run_part2.log`（SQLite + PG 门禁）、`docker_run_part3_pg.log`（PG 全流程）
- `scripts/`：本轮使用的全部验证脚本（令牌/密码已替换为占位符）
