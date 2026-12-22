# Phase 3 结果投递完整性（D1–D4）Hermes 独立复验报告

- 复验方：Hermes（独立验证；**未修改任何 `src/` 生产代码**）
- 被测生产分支：`fix/phase3-delivery-validation-findings-20261223`
- 被测生产代码 HEAD：`8cd1018bc5d98940b82f571c47fe8bf3850711a4`（文档提交；生产代码最后提交 `92d1209f86efb7a5f2d7e690589dc14595103f12`；D1/D2/D3 对应代码提交 `3a990f7` / `ef6422f` / `92d1209`）
- 测试分支：`test/phase3-result-delivery-integrity-20261223`
- 测试分支起点（本次更新前 HEAD）：`0722b4ffa9b80c4928dce281ad4c59e57a8a52bf`
- 测试分支新 HEAD：见推送后的最终回复 / `git rev-parse HEAD`（自引用 SHA 无法写进被提交的文件）
- 修复基线（第 1 轮 F6–F9 验收目标）：`45c4735429690e7115cd9ab8b2c8acf096524f25`
- 复验结论：**PASS** —— D1–D4 全部通过；F6–F9（63 用例）、F1–F5（15 用例）、全量 unit（616）、integration（117 passed / 4 skipped）、全量 pytest（733 passed / 4 skipped）、Ruff、Mypy strict、Codespell 全绿；PostgreSQL 专项 3/3 无回归。另有 1 项**既有环境问题**（全局设 `XIAOXIAO_PG_URL` 时 11 个无关集成用例失败，基线同样失败，非本批引入）与 2 项观察项，见第 8 节。

> 第 1 轮（F6–F9）的 FAIL 报告原文完整保留在本文末尾「附录」，未删除任何历史记录。

---

## 1. 复验环境

| 项 | 值 |
|---|---|
| 主机 | macOS 14.8.9（23J631），Apple M1，8 GB |
| Python | 3.12.12（各工作副本独立 `.venv`；被测树 `~/myAgent-p3deliv-fix/.venv`，`uv sync --all-extras --offline --frozen`） |
| pytest | 9.0.3（`anyio` asyncio 后端） |
| ruff / mypy / codespell | 0.15.5 / 1.19.1 / 2.4.3 |
| PostgreSQL | 16.9（本机源码编译 `~/.hermes/cache/scratch/pginstall`，数据目录 `~/.hermes/cache/scratch/pgdata`，监听 `127.0.0.1:55432`，库 `myagent_p3`，trust 认证，`asyncpg 0.32.0`） |
| 被测工作副本 | `~/myAgent-p3deliv-fix`（detached `8cd1018` = 被测生产代码 + 测试分支的 `tests/` 与本报告；**不推送**） |
| 测试分支工作副本 | `~/myAgent-p3batch2`（`test/phase3-result-delivery-integrity-20261223`，本轮只提交测试与报告） |
| 代码隔离核对 | `~/myAgent-p3deliv-fix/.venv/bin/python -c "import agent; print(agent.__file__)"` → `~/myAgent-p3deliv-fix/src/agent/__init__.py`；`git diff --stat HEAD -- src/` 为空（被测树 `src/` 与 `8cd1018` 一字不差） |
| 日志/JUnit/脚本 | `~/.hermes/cache/scratch/d4val/`（原始日志、JUnit XML、D2 独立用例 `test_d2_independent.py`） |

未使用真实 LLM / 真实 claude / codex / hermes 子进程；模型调用全部被测试补丁禁用。除 PostgreSQL 专项外，数据库均为临时文件 SQLite（WAL + `connect_args timeout=30`）。

## 2. 被测生产代码改动核对

`git diff 0722b4f 8cd1018 -- src/`（生产分支相对测试分支起点只有这三处改动）：

| 文件 | 改动 | 对应 |
|---|---|---|
| `src/agent/executor/host_runner.py` | 删除第二组重复的 `reject_result` / `dead_letter_results`（原 `:183-190`） | D1 |
| `src/agent/executor/client.py` | 心跳载荷由 `self._host_runner.result_outbox_stats()` 改为 `self._safe_result_outbox_stats()` | D2 |
| `src/agent/services/retry_intents.py` | 新增 `text` 导入；`decide()` 事务开头按 `session.get_bind().dialect.name == "sqlite"` 执行 `BEGIN IMMEDIATE` | D3 |

`ws.py` / `result_receipts.py` / `result_outbox.py` 与测试分支起点完全一致（因此 D4 只需更新断言，不需要回退生产语义）。

---

## 3. D1 — 静态门禁：PASS

| 命令（在 `~/myAgent-p3deliv-fix`，被测代码 `8cd1018`） | 结果 | 退出码 |
|---|---|---|
| `UV_FROZEN=1 uv run --no-sync ruff check .` | `All checks passed!` | 0 |
| `.venv/bin/ruff check . --select F811` | 无输出（0 个 F811） | 0 |
| `UV_FROZEN=1 uv run --no-sync mypy --strict src/` | `Success: no issues found in 111 source files` | 0 |
| `.venv/bin/mypy --strict src/ \| grep -c no-redef` | `0` | — |
| `codespell --ignore-words=.codespellignore README.md src/` | 0 issue | 0 |

**修复前对照（同一命令在测试分支起点 `0722b4f` 的生产代码上，日志 `d1_before_ruff.log` / `d1_before_mypy.log`）**：

```
ruff check .      → Found 2 errors（host_runner.py:183 reject_result / :187 dead_letter_results，F811）
mypy --strict src/ → host_runner.py:183 [no-redef] reject_result / :187 [no-redef] dead_letter_results
                     Found 2 errors in 1 file (checked 111 source files)
```

**「不存在通过忽略规则隐藏问题」的逐项核对**：

- `pyproject.toml` 的 `[tool.ruff.lint.per-file-ignores]` 只有 6 行规则：`scripts/*.py`(T201)、`apps/mobile/scripts/*.py`、`tests/*`(D,UP)、`tests/fakes/*`、`src/agent/executor/__main__.py`(T201)、`src/agent/cli/main.py`(T201) —— **不含 `src/agent/executor/` 与 `src/agent/services/`**，未豁免 F811。
- `[tool.ruff] lint.select` 包含 `F`（pyflakes），`lint.ignore` 只含 `UP006/UP007/UP035/D417/E501/D400/D415`，**不含任何 F 类规则**。
- 仓库无 `[tool.mypy]` / `mypy.ini` / `setup.cfg`（`grep -rln "tool.mypy\|\[mypy\]"` 无结果）→ mypy 无 `disable_error_code` / `ignore_errors` 可藏 no-redef。
- 三个改动文件中 `noqa` 仅有 `BLE001`（异常吞噬说明），**全仓 `grep -rn "F811\|no-redef" src/ pyproject.toml tests/` 零命中**；`host_runner.py` 无 `# type: ignore`。

## 4. D2 — 心跳指标异常：PASS

| 验收点 | 证据 | 结果 |
|---|---|---|
| 心跳仍能发送 | 仓库外独立用例（真实 `ExecutorClient._heartbeat_loop`，`HEARTBEAT_SECONDS=0.01`，前若干次 `result_outbox_stats()` 抛 `RuntimeError`）：仍收到多条 `device.heartbeat` | PASS |
| 指标标记 unavailable | 失败期间每条心跳 `payload.result_outbox_stats == {"available": False}`（精确等值断言） | PASS |
| 下一轮心跳继续运行 | 关闭注入后，后续心跳携带 `{"available": True, "pending_results": 2, "dead_letter_results": 1, "oldest_pending_age_seconds": 3.5, "delivery_attempts": 4}` | PASS |
| 不因一次（或再次）异常永久退出 coroutine | 阶段 1（连续失败）→ 阶段 2（恢复）→ 阶段 3（再次失败）每次都断言 `task.done() is False`，且阶段 3 仍持续发 unavailable 心跳 | PASS |
| 异常栈留日志 | `ERROR agent.executor.client:client.py:103 读取本地终态 Outbox 指标失败` + 完整 traceback（`logger.exception`） | PASS |
| 仓库内既有验收用例 | `test_phase3_f8_outbox_observability.py::test_f8_heartbeat_survives_metrics_read_failure` | PASS |

独立用例连跑 3 次全绿（`d2_independent_1..3.log`）。**反向验证**（同一用例 + `PYTHONPATH=~/myAgent-p3batch2/src` 用修复前 `client.py`）：`AssertionError: 等待超时，已收到 0 条心跳` —— 修复前 1 次指标异常即永久停心跳（`d2_reverse_prefix.log`，退出码 1）。

## 5. D3 — SQLite 并发 decide 与 PostgreSQL 回归：PASS

### 5.1 压力脚本

`scripts/verify_phase3_sqlite_retry_concurrency.py`（本轮随测试分支提交的测试代码；默认 `--runs 20`，每轮一个**独立 Python 子进程** + 新 SQLite 文件）：

```bash
cd ~/myAgent-p3deliv-fix
.venv/bin/python scripts/verify_phase3_sqlite_retry_concurrency.py --runs 20 \
  --work-dir ~/.hermes/cache/scratch/d4val/d3stress_repo
```

每个进程内跑 5 个场景（全部断言通过才 `ok=true`）：

- **A** 两个独立 `Session`（各自 `RetryIntentService(factory).decide`）并发决定不同 `result_id`（同子任务）→ 断言 意图行数 =1、活动意图 ≤1、恰好 1 个 `created`、另一个被明确冲突拒绝、`tasks.retry_count == 1`、无重复 `result_id` 行；
- **B** 3 个并发同 `result_id` decide → 1 条意图、都返回同一 `intent_id`、预算只扣 1 次；
- **C** 已有 `launched` 意图：不相关 `source_run_id` 被拒且父意图保持 `launched`/`new_run_id` 不变、不扣预算；`source_run_id == new_run_id` 才顺接（父意图 → `done`、只剩 1 条活动意图、预算扣 1 次）；再投同 `result_id` 幂等不再扣预算；
- **D** 不同子任务并发 decide → 两者都创建、每子任务 1 条意图、`retry_count == 2`、并发耗时上限 3 s（验证无应用级全局锁）；
- **E** 边界测量：另一连接持 `BEGIN IMMEDIATE` 0.4 s 时 decide 的等待时长（SQLite 单写者固有语义）。

### 5.2 原始结果（20 轮逐次落盘，`~/.hermes/cache/scratch/d4val/d3stress_repo/runs.jsonl`）

| # | exit | 用时(s) | A 并发 | B 幂等 | C 顺接 | D 多子任务 | E 写锁边界 | A retry_count | A 耗时ms | D 耗时ms | E 等待ms |
|---|---|---|---|---|---|---|---|---|---|---|---|
| 1 | 0 | 1.95 | PASS | PASS | PASS | PASS | PASS | 1 | 7.3 | 24.95 | 541.12 |
| 2 | 0 | 1.92 | PASS | PASS | PASS | PASS | PASS | 1 | 7.4 | 12.91 | 507.14 |
| 3 | 0 | 1.77 | PASS | PASS | PASS | PASS | PASS | 1 | 12.64 | 19.66 | 484.15 |
| 4 | 0 | 1.88 | PASS | PASS | PASS | PASS | PASS | 1 | 52.72 | 24.16 | 527.09 |
| 5 | 0 | 1.79 | PASS | PASS | PASS | PASS | PASS | 1 | 24.59 | 24.65 | 528.52 |
| 6 | 0 | 1.81 | PASS | PASS | PASS | PASS | PASS | 1 | 12.34 | 13.19 | 510.34 |
| 7 | 0 | 1.76 | PASS | PASS | PASS | PASS | PASS | 1 | 12.61 | 9.33 | 454.82 |
| 8 | 0 | 1.9 | PASS | PASS | PASS | PASS | PASS | 1 | 12.19 | 24.27 | 564.29 |
| 9 | 0 | 1.88 | PASS | PASS | PASS | PASS | PASS | 1 | 25.83 | 21.36 | 587.35 |
| 10 | 0 | 1.83 | PASS | PASS | PASS | PASS | PASS | 1 | 22.92 | 13.78 | 565.15 |
| 11 | 0 | 1.92 | PASS | PASS | PASS | PASS | PASS | 1 | 12.78 | 24.97 | 592.07 |
| 12 | 0 | 1.71 | PASS | PASS | PASS | PASS | PASS | 1 | 23.93 | 23.74 | 446.72 |
| 13 | 0 | 1.81 | PASS | PASS | PASS | PASS | PASS | 1 | 12.07 | 14.07 | 515.5 |
| 14 | 0 | 1.92 | PASS | PASS | PASS | PASS | PASS | 1 | 12.66 | 21.12 | 587.06 |
| 15 | 0 | 1.83 | PASS | PASS | PASS | PASS | PASS | 1 | 12.46 | 13.46 | 451.8 |
| 16 | 0 | 1.78 | PASS | PASS | PASS | PASS | PASS | 1 | 12.17 | 21.19 | 505.74 |
| 17 | 0 | 1.78 | PASS | PASS | PASS | PASS | PASS | 1 | 17.76 | 11.24 | 460.97 |
| 18 | 0 | 2.0 | PASS | PASS | PASS | PASS | PASS | 1 | 18.92 | 17.95 | 554.49 |
| 19 | 0 | 1.87 | PASS | PASS | PASS | PASS | PASS | 1 | 7.07 | 17.43 | 568.09 |
| 20 | 0 | 1.82 | PASS | PASS | PASS | PASS | PASS | 1 | 13.85 | 13.65 | 532.25 |

汇总（脚本自身输出，`d3stress_repo/summary.log`）：`runs=20, failed_runs=0`；每个场景 20/20，且每条断言 20/20：

| 场景 | 断言 | 通过 |
|---|---|---|
| A | single_intent_row / active_le_one / one_winner / one_loser_reported / budget_decremented_once / no_duplicate_result_rows | 各 20/20 |
| B | single_intent_row / all_same_intent_id / budget_decremented_once | 各 20/20 |
| C | unrelated_rejected / parent_untouched_on_reject / reject_did_not_spend_budget / advanced_created / parent_closed_done / single_active_after_advance / advance_spent_budget_once / repeat_is_idempotent | 各 20/20 |
| D | both_created / one_intent_each / budget_decremented_twice / no_long_serialization | 各 20/20 |
| E | decide_succeeded_after_wait / waited_for_holder / single_intent | 各 20/20 |

另有一份更早的**仓库外独立脚本**（`~/.hermes/cache/scratch/d4val/d3_stress.py`，同样 A–E 场景、20 独立进程）结果同为 20/20 全绿（`d4val/d3stress/d3_runs.jsonl`），用于交叉印证。

### 5.3 反向验证（修复前的 `retry_intents.py`）

`PYTHONPATH=~/myAgent-p3batch2/src`（修复前生产代码）跑场景 A（`d4val/d3_reverse_prefix_A.log`，退出码 1）：

```
results: [["rtry_069738f5…","created"], ["rtry_a85af4b5…","created"]]   ← 两个都成功
intents: 2 条 pending（rid_race_x / rid_race_y）
retry_count: 2            ← 预算被扣两次
ok: false（single_intent_row / active_le_one / one_winner / budget_decremented_once 全 false）
```

证明该压力用例确实能变红：D3 修复是实质改动，不是测试迁就。

### 5.4 PostgreSQL 专项（3/3 PASS，无回归）

```bash
cd ~/myAgent-p3deliv-fix
XIAOXIAO_PG_URL="postgresql+asyncpg://postgres@127.0.0.1:55432/myagent_p3" \
  .venv/bin/python -m pytest tests/integration_tests/test_phase3_pg_retry_lock.py -q -p no:cacheprovider
```

→ **3 passed in 1.74s**（退出码 0；`d4val/pg_retry_lock.log`、`pg_retry_lock.xml`）。

| 用例 | 结果 |
|---|---|
| `test_pg_subtask_row_lock_really_blocks_second_session` | PASS |
| `test_pg_two_sessions_concurrent_decide_single_active_intent` | PASS |
| `test_pg_three_concurrent_same_result_id_single_intent` | PASS |

`decide()` 的 SQLite 分支由 `session.get_bind().dialect.name == "sqlite"` 守卫，PG 上不发 `BEGIN IMMEDIATE`；`FOR UPDATE` 行锁路径在 PG 16.9 上原样通过。

---

## 6. D4 — 三个既有测试断言更新：PASS

只改测试、不改 `src/`。三项都在测试分支提交，且在**测试分支自身（`0722b4f`）**与**被测生产代码（`8cd1018`）**上都通过。

| 文件:行（原行号） | 用例 | 改动要点 | 结果 |
|---|---|---|---|
| `tests/unit_tests/test_result_receipts.py:506` | `test_recovery_does_not_override_terminal_run_state` | 旧断言（冲突迟到结果仍建 Receipt、标 `reconcile_error`）改为 F6 语义：**不建 Receipt（数量 0）、不 ACK、收到 `agent.result_rejected`（result_id 一致、reason 含「历史终态」）、run/subtask 终态与 output/error/exit_code 一字未改**；并加「重复投递仍拒绝、仍不建 Receipt、终态仍不变」 | PASS |
| `tests/unit_tests/test_recovered_retry.py:724` | `test_terminal_run_not_overwritten_and_no_retry` | `_accept_receipt()` 增 `expect_accepted` 开关并返回 `ReceiptDecision`；用例断言 `decision.accepted is False`、`decision.reason == "该 run 已有不同的历史终态结果"`、`decision.status == "failed"`、`snap["receipts"] == []`、`intents == []`、run 仍 `timeout` 且 `error == "已超时收尾"`、subtask 仍 `timeout`，并重复投递一次同断言 | PASS |
| `tests/unit_tests/test_result_outbox.py:648` | `test_outbox_stats_exposes_pending_metrics` | 空 Outbox 精确字典补 `"dead_letter_results": 0`；补死信计数：`reject()` 后 `dead_letter_results == 1`、`pending_results == 0`、`oldest_pending_age_seconds is None`（并记录 `delivery_attempts` 只统计未死信行 → 0，见 8.2） | PASS |

| 验证命令 | 结果 |
|---|---|
| 在被测代码 `8cd1018` 上跑三个文件 | **60 passed in 7.78s**（退出码 0；日志 `d4val/…`，JUnit 见第 7 节） |
| 在测试分支起点 `0722b4f`（未叠加 D1–D3 修复）上跑三个文件 | **60 passed in 8.13s**（退出码 0；`d4val/d4_on_test_branch.log`） |

即：断言更新只跟随已确认的 F6/F8 语义，没有删断言、放宽比较、加 sleep 或 skip。

---

## 7. 完整回归：全部 PASS

以下均在 `~/myAgent-p3deliv-fix`（生产代码 `8cd1018` + 测试分支 HEAD 的 `tests/`）执行。

| 项 | 命令 | 结果 | 退出码 |
|---|---|---|---|
| 新增 F6–F9 + 联合 | `pytest tests/unit_tests/test_phase3_f{6,7,8,9}_*.py tests/unit_tests/test_phase3_batch2_joint.py tests/integration_tests/test_phase3_f8_health_outbox.py tests/integration_tests/test_phase3_batch2_joint_health.py -q` | **63 passed**（F6 10 / F7 17 / F8 单测 15 / F9 10 / 联合 5 / `/health` 5 / 联合健康 1），0 failed，0 skipped | 0 |
| F1–F5 原有 15 项 | `pytest tests/unit_tests/test_phase3_runtime_invariants.py -q` | **15 passed** | 0 |
| 全部 unit | `pytest tests/unit_tests/ -q` | **616 passed**（61.17 s） | 0 |
| 全部 integration | `pytest tests/integration_tests/ -q` | **117 passed, 4 skipped**（28.21 s） | 0 |
| 全量 pytest | `pytest tests -q` | **733 passed, 4 skipped**（84.25 s） | 0 |
| 全量 pytest + `XIAOXIAO_PG_URL` | 同上加 PG env | **11 failed, 726 passed, 2 skipped** —— 既有环境问题（基线同样失败），见 8.1 | 1 |
| Ruff | `ruff check .` | `All checks passed!` | 0 |
| Mypy strict | `mypy --strict src/` | `Success: no issues found in 111 source files` | 0 |
| Codespell | `codespell --ignore-words=.codespellignore README.md src/` | 0 issue | 0 |

4 个 skipped 明细（均为既有/条件跳过，非本轮验证项）：
1. `tests/integration_tests/test_phase3_pg_retry_lock.py`（模块级 skip，未设 PG env；已单独配 PG 执行，3/3 PASS）
2. `test_hardening.py::test_postgres_backend_round_trip`（同上）
3. `test_real_agent_smoke.py::test_real_claude_answers`
4. `test_real_agent_smoke.py::test_real_hermes_answers`（需 `XIAOXIAO_REAL_AGENT=1`、真 CLI、会花钱）

日志/JUnit：`d4val/f6_f9.{log,xml}`、`f1_f5.{log,xml}`、`unit.{log,xml}`、`integration.{log,xml}`、`full.{log,xml}`、`full_final.{log,xml}`、`full_with_pg.{log,xml}`、`final_ruff.log`、`final_mypy.log`、`final_codespell.log`、`versions.txt`。

---

## 8. 复验中发现的问题与复现证据

> 以下均为**既有环境/实现细节**，不是 D1–D4 修复引入的回归；按任务约束，验证方未修改生产代码。

### 8.1 既有环境问题（FAIL，基线同样失败）：全局设置 `XIAOXIAO_PG_URL` 会让 11 个无关集成用例失败

- 复现：
  ```bash
  cd ~/myAgent-p3deliv-fix && XIAOXIAO_PG_URL="postgresql+asyncpg://postgres@127.0.0.1:55432/myagent_p3" \
    .venv/bin/python -m pytest tests -q -p no:cacheprovider
  # 11 failed, 726 passed, 2 skipped
  ```
- 失败用例：`test_hardening.py::test_postgres_backend_round_trip`、`test_orchestrator_flow.py` 6 条、`test_unattended_scenarios.py` 4 条。
- 典型报错：`{"detail":"规划失败：the connection is closed"}`（`psycopg.OperationalError`，PG 连接池跨事件循环/被前一条用例 `drop_all` 后的连接复用）、以及 `assert "__interrupt__" in paused`（规划图未按预期暂停）。
- 归因证据：在测试分支起点 `0722b4f`（未叠加 D1–D3 生产改动）上用同一命令跑该子集 → **同样 11 failed, 3 passed**（`d4val/pg_env_subset_on_test_baseline.log`）。属既有问题（PG 环境变量被夹具当成全量默认库）。
- 影响：只有「给全量套件设 PG 环境变量」才触发；不带 PG env 的全量套件 733 passed / 4 skipped 全绿；PG 专项按文档单独跑 3/3 通过。
- 建议（未实施）：把 `XIAOXIAO_PG_URL` 的消费限制在 PG 专项文件内（用例内 `monkeypatch.setenv`），不要影响其它用例的默认 DB。

### 8.2 观察项：`stats()["delivery_attempts"]` 只统计未死信记录

`src/agent/executor/result_outbox.py:322-345` 的 `SUM(retry_count)` 带 `WHERE dead_letter_at IS NULL`：记录被 `reject()` 进死信后 `delivery_attempts` 从 2 变 0（同时 `pending_results` 归 0、`dead_letter_results` 变 1）。语义可解释（死信不再参与投递统计），但会让「总尝试次数」的旧预期落空；已在 D4 测试注释写明，建议接口文档补一句。

### 8.3 观察项：`BEGIN IMMEDIATE` 是数据库级写锁（SQLite 固有语义，非应用级锁）

- 静态：`src/agent/services/retry_intents.py` 中**没有任何 `asyncio.Lock` / `threading.Lock`**（`grep -n "Lock" src/agent/services/retry_intents.py` 零命中）。不同子任务并发 decide 20 轮×2 实例全部成功，耗时 6.98–65.43 ms（场景 D），无长时串行。
- 边界（场景 E）：另一连接持 `BEGIN IMMEDIATE` 400 ms 时，decide 等 446.7–592.1 ms 才完成（等待 ≥ 持锁时间，未触发 30 s busy timeout）。即 SQLite 单写者语义下，**别人的长写事务会阻塞 retry decide**（反之亦然）。当前 decide 事务仅几条读写（最短 7 ms），可接受；若以后在事务内加入慢操作需重新评估。
- WAL 下普通读不受影响；`decide()` 的早退分支（幂等/冲突/预算耗尽）靠 session 关闭回滚释放写锁，20 轮 × 数百次决策未见锁残留或超时。

---

## 9. NOT RUN 项

| 项 | 状态 | 原因 |
|---|---|---|
| 真实 Mac 执行器 ↔ 真实云端 ECS 联网联调（真断网、真心跳超时重连）、真 `kill -9` | NOT RUN | 本轮为本地进程角色 + 真实 SQLite / PostgreSQL 验证，未部署 ECS 或真机 |
| 真实旧执行器二进制与新云端混跑 | NOT RUN | 仓内无旧版本制品；以协议级用例覆盖 |
| PostgreSQL 上 dispatcher 全链路并发 / 多副本部署 | NOT RUN | PG 专项只验 `decide` 行锁与并发所有权 |
| dispatcher 超时取消 / 调度取消 / `_finish_run_entry` 失败的异常日志故障注入 | NOT RUN | 同第 1 轮，仅代码核对（看门狗 / Reconciler / Receipt 标记失败已实测） |
| 死信/Outbox 长时间运行容量与清理、`agent_retry_intents` 清理策略 | NOT RUN | 既有遗留 |
| `XIAOXIAO_REAL_AGENT=1` 真 claude / 真 hermes 冒烟 | NOT RUN | 会真花钱、需联网（既有条件跳过） |
| 跨进程**同一时刻**争抢同一子任务的 SQLite decide | NOT RUN（本轮口径） | 按任务书用「同进程两个独立 Session 并发 + 20 个独立进程各跑一轮」；SQLite 锁为库级，语义上等价，但未构造跨进程同时刻竞争 |

---

## 10. 历史沿革（只追加，不删除）

| 轮次 | 被测生产 HEAD | 测试分支 HEAD | 结论 |
|---|---|---|---|
| 第 1 轮（F6–F9 初次验收，报告原文见附录） | `45c4735`（代码 `f2f6eff`） | `0722b4f` | **FAIL**：D1（ruff F811×2 + mypy no-redef×2）、D2（心跳指标异常退出协程）、D3（SQLite 并发 decide 双意图 + 双扣预算）、D4（3 个既有单测回归）；全量 5 failed / 728 passed |
| 第 2 轮（本报告，D1–D4 复验） | `8cd1018`（代码 `92d1209`） | 本报告所在测试分支新提交 | **PASS**：D1–D4 全绿；F6–F9 63/63、F1–F5 15/15、unit 616、integration 117（4 skip）、全量 733 passed（4 skip）、PG 专项 3/3、Ruff / Mypy strict / Codespell 全绿 |

## 11. 最终判定与交付边界

- D1：**PASS**（F811=0、no-redef=0；无忽略规则/noqa/type: ignore 掩盖；修复前 2+2 → 修复后 0）
- D2：**PASS**（异常期间心跳继续、`{"available": false}`、恢复后带真实指标、再次异常仍存活；反向验证 0 条心跳）
- D3：**PASS**（SQLite 20 独立进程 × 5 场景 100% 通过；反向验证修复前双意图/双扣；PG 专项 3/3 无回归；无应用级全局锁，写锁边界已量化）
- D4：**PASS**（3 个既有测试按 F6/F8 语义更新，不删断言/不放宽/skip；两个代码基线上都 60 passed）
- 完整回归：**PASS**（第 7 节）
- 新发现：1 项既有环境问题（8.1）+ 2 项观察项（8.2 / 8.3），均不阻断 D1–D4 验收

交付边界：本轮**只改测试分支**（3 个既有测试 + 1 个压力脚本 + 本报告），未改 `src/`、未改 `main`、未合并、未 force push；`~/myAgent-p3deliv-fix` 是临时被测工作副本（detached `8cd1018`，不推送）。

---

# 附录：第 1 轮（F6–F9）Hermes 独立验收报告原文（保留，未改动）

# Phase 3 第二批（F6–F9）结果投递完整性：Hermes 独立验收报告

- 验收方：Hermes（独立验证；**未修改任何 `src/` 生产代码**）
- 被测分支：`fix/phase3-result-delivery-integrity-20261223`
- 目标 HEAD：`45c4735429690e7115cd9ab8b2c8acf096524f25`（最后一次生产代码提交 `f2f6eff1ec5878f0808615b5c4b491405dcfe0c9`）
- 对照基线：`9c4d58fd385b6489aacd56ce8d8c39d3df2acc8e`（第一批 F1–F5 报告提交）
- 测试分支：`test/phase3-result-delivery-integrity-20261223`（从目标 HEAD 创建；只新增测试与报告）
- 验证结论：**FAIL（不通过验收）** — F6 全绿、F7 全绿、F8 有 1 项实测失败、F9 在 SQLite 并发下失败（PostgreSQL 行锁路径通过）、另有 3 个既有单测回归与 2 个静态门禁失败。详见第 11 节缺陷清单。

---

## 1. 测试环境与版本

| 项 | 值 |
|---|---|
| 主机 | macOS 14.8.9（23J631），Apple M1，8 GB |
| Python | 3.12.12（uv 管理的独立 `.venv`，位于 `~/myAgent-p3batch2/.venv`） |
| pytest | 9.0.3（`anyio` asyncio 后端） |
| SQLAlchemy / asyncpg / pydantic | 2.1.9 / 0.32.0 / 2.12.5 |
| ruff / mypy / codespell | 0.15.5 / 1.19.1 / 2.4.3 |
| PostgreSQL | **16.9**（本机源码编译到 `~/.hermes/cache/scratch/pginstall`，数据目录 `~/.hermes/cache/scratch/pgdata`，监听 `127.0.0.1:55432`，库 `myagent_p3`，trust 认证） |
| 工作副本 | `~/myAgent-p3batch2`（测试分支），`~/myAgent-p3batch2-baseline`（detached `9c4d58f`，对照用） |
| 代码隔离 | 两棵树各自 `uv sync --all-extras --offline` 独立 `.venv`；`import agent` 指向各自 `src/` |
| codespell 安装说明 | 原命令 `uv run codespell` 先报 `Failed to spawn: codespell`；本机 pypi 直连被重置，经清华镜像 `uv pip install -i https://pypi.tuna.tsinghua.edu.cn/simple codespell` 后按原命令复跑（exit 0） |

未使用真实 LLM / 真实 claude/codex/hermes 子进程；所有模型调用均被测试补丁禁用（`aggregator.build_llm`、`report.build_llm` 抛错）。除 PostgreSQL 专项外，数据库均为临时文件 SQLite（WAL）。

## 2. 测试分支与 HEAD SHA

| 项 | SHA |
|---|---|
| 测试分支起点（= 目标 HEAD） | `45c4735429690e7115cd9ab8b2c8acf096524f25` |
| 最后一次生产代码提交 | `f2f6eff1ec5878f0808615b5c4b491405dcfe0c9` |
| 基线（对照） | `9c4d58fd385b6489aacd56ce8d8c39d3df2acc8e` |
| 本报告与测试提交 | 见推送后最终回复 / `git rev-parse HEAD`（自引用 SHA 无法写进被提交的文件） |

新增测试文件（全部新增，未修改任何既有测试与 `src/`）：

| 文件 | 用例数 | 覆盖 |
|---|---|---|
| `tests/unit_tests/test_phase3_f6_history_conflict.py` | 10 | F6 |
| `tests/unit_tests/test_phase3_f7_rejection_deadletter.py` | 17 | F7（云端+执行端） |
| `tests/unit_tests/test_phase3_f8_outbox_observability.py` | 15 | F8（上报/心跳/云端连接/清洗/异常日志） |
| `tests/unit_tests/test_phase3_f9_retry_ownership.py` | 10 | F9（SQLite 状态级） |
| `tests/unit_tests/test_phase3_batch2_joint.py` | 5 | 联合（F6+F7 / F6+F9 / F9+F5 / 名额不变量） |
| `tests/integration_tests/test_phase3_f8_health_outbox.py` | 5 | `/health` 汇总、逐设备、unavailable |
| `tests/integration_tests/test_phase3_batch2_joint_health.py` | 1 | 联合 F7+F8（死信统计→/health→不重发） |
| `tests/integration_tests/test_phase3_pg_retry_lock.py` | 3 | **真实 PostgreSQL 行锁/并发**（无 `XIAOXIAO_PG_URL` 时整文件 skip） |

## 3. 每项缺陷测试结果（F6–F9）

状态口径：**PASS / FAIL / SKIPPED / NOT RUN**（未执行的写 NOT RUN，不算 PASS）。所有用例均在目标 HEAD 上执行。

### F6 历史终态冲突（10/10 PASS）

| # | 验收点 | 用例 | 结果 |
|---|---|---|---|
| 1 | 历史终态无 Receipt、内容一致 → 接受并 ACK（不新增 Receipt） | `test_f6_identical_historical_terminal_is_accepted_acked_without_receipt`、`test_f6_identical_historical_terminal_repeat_delivery_is_idempotent` | PASS |
| 2 | output 不一致 → 拒绝 | `test_f6_conflicting_historical_terminal_field_is_rejected[output-...]` | PASS |
| 3 | status 不一致 → 拒绝 | 同上 `[status-...]` | PASS |
| 4 | error 不一致 → 拒绝 | 同上 `[error-...]` | PASS |
| 5 | exit_code 不一致 → 拒绝 | 同上 `[exit_code-...]` | PASS |
| 6 | artifacts 不一致 → 拒绝 | 同上 `[artifacts-...]` | PASS |
| 7 | 来源设备不一致 → 拒绝 | `test_f6_historical_terminal_rejects_wrong_device_even_if_content_matches` | PASS |
| 8 | 同 result_id 同 payload 幂等 | `test_f6_same_result_id_same_payload_still_idempotent` | PASS |
| 9 | 同 result_id 不同 payload 拒绝 | `test_f6_same_result_id_different_payload_still_rejected` | PASS |

冲突用例同时断言：历史 `AgentRun` 的 status/output/error/exit_code/meta 一字未改、不建 Receipt、不 ACK、下发 `agent.result_rejected`（带 result_id 与原因）。**结论：F6 PASS。**

### F7 拒绝协议与死信（12/12 PASS）

| # | 验收点 | 用例 | 结果 |
|---|---|---|---|
| 1 | 云端永久拒绝 → 发 `agent.result_rejected` | `test_f7_cloud_permanent_rejection_sends_result_rejected` | PASS |
| 2 | Mac 收到后进入 dead-letter | `test_f7_client_moves_rejected_result_to_dead_letter` | PASS |
| 3 | 原 payload 与拒绝原因完整保留 | `test_f7_reject_moves_result_to_dead_letter_preserving_payload_and_reason`、`test_f7_client_moves_rejected_result_to_dead_letter` | PASS |
| 4 | dead-letter 不出现在 pending 查询 | 同上（`pending()==[]`、`count()==0`、`oldest_pending_age_seconds() is None`） | PASS |
| 5 | dead-letter 不再增加 retry_count | `test_f7_dead_letter_does_not_increase_retry_count_and_blocks_send_markers` | PASS |
| 6 | 重启执行器后不重发 | `test_f7_dead_letter_survives_restart_and_is_not_resent`、`test_f7_client_dead_letter_survives_new_client_reconnect_no_resend` | PASS |
| 7 | 重复拒绝消息不破坏记录 | `test_f7_duplicate_reject_is_idempotent_and_keeps_first_reason` | PASS |
| 8 | 旧 SQLite Outbox 升级后原记录完整 | `test_f7_old_outbox_schema_is_upgraded_in_place_preserving_rows`（手写旧 13 列表 + 旧行） | PASS |
| 9 | 死信不被普通 ACK 删除 | `test_f7_dead_letter_not_deleted_by_normal_ack` | PASS |
| 10 | 服务端临时 DB 异常不得误判永久拒绝 | `test_f7_cloud_transient_db_failure_is_not_treated_as_permanent_rejection`（不发 ACK、不发拒绝、不落回执） | PASS |
| 11 | 拒绝消息发送失败后补传仍收到拒绝 | `test_f7_rejection_send_failure_allows_repeat_rejection_on_resend`；联合用例 `test_joint_f6_f7_historical_conflict_reject_reaches_dead_letter` | PASS |
| 12 | 协议校验失败且有有效 result_id | `test_f7_cloud_protocol_failure_with_result_id_sends_rejection`（+ 无 result_id 不发：`test_f7_cloud_protocol_failure_without_result_id_sends_nothing`） | PASS |

补充用例：`test_f7_client_log_lookup_failure_still_quarantines`（`f2f6eff` 行为：诊断查询失败仍能入死信）、`test_f7_client_dead_letter_write_failure_keeps_pending`、`test_f7_client_malformed_rejection_is_ignored`、`test_f7_rejected_payload_schema_is_strict`。**结论：F7 PASS。**

### F8 Outbox 可观测性（9 PASS + 1 FAIL）

| # | 验收点 | 用例 | 结果 |
|---|---|---|---|
| 1 | Mac 注册时上报 Outbox 指标 | `test_f8_register_payload_reports_outbox_metrics`（真实 `_connect_once` 发 device.register） | PASS |
| 2 | 心跳持续更新指标 | `test_f8_heartbeat_continuously_reports_and_updates_metrics` | PASS |
| 3 | 云端 DeviceConnection 正确更新 | `test_f8_gateway_stores_register_and_heartbeat_metrics`（真实 `executor_gateway`）、`test_f8_heartbeat_updates_health_metrics_live` | PASS |
| 4 | `/health` 总待确认数 | `test_f8_health_reports_totals_and_per_device_metrics` | PASS |
| 5 | `/health` 死信数 | 同上（`dead_letter_results == 1`） | PASS |
| 6 | `/health` 最老待确认年龄 | 同上（`oldest_pending_age_seconds == 120.0`，取最大值） | PASS |
| 7 | `/health` 每台设备指标 | 同上（`devices[]` 两项，按 device_id 核对） | PASS |
| 8 | 旧执行端未上报必须 unavailable | `test_f8_health_legacy_executor_is_unavailable_not_zero_backlog`、`test_f8_gateway_legacy_executor_marks_metrics_unavailable`、`test_f8_health_treats_available_false_as_unavailable`、`test_f8_health_mixes_reported_and_unavailable_devices` | PASS |
| 9 | 本地读取 Outbox 指标失败**不能终止心跳** | `test_f8_heartbeat_survives_metrics_read_failure` | **FAIL（缺陷 D2）** |
| 9b | 注册路径失败降级为 unavailable | `test_f8_register_reports_unavailable_when_metrics_read_fails` | PASS |
| 10 | 日志/取消/恢复/Receipt 标记失败保留异常栈与关联 ID | `test_f8_retry_receipt_mark_failure_logs_trace_and_result_id`（Receipt 标记，warning+栈+result_id）= PASS；`test_f8_reconciler_loop_failure_keeps_traceback`（恢复对账，exception+栈）= PASS；`test_f8_watchdog_cancel_failure_logs_trace_with_run_id`（看门狗取消，exception+栈+task/run ID，且仍完成超时收尾）= PASS；dispatcher 超时/调度取消/`_finish_run_entry` 失败的 `logger.exception` 仅代码核对，未做故障注入实测 → **NOT RUN（该 3 条路径）** |

其他：`test_f8_sanitize_outbox_stats`（4 组异常类型/越界值清洗）、`test_f8_gateway_heartbeat_without_stats_keeps_previous_metrics`、`test_f8_device_register_payload_accepts_optional_stats` 均 PASS。

**实测失败机制（D2）**：`src/agent/executor/client.py:185` 心跳载荷直接调用 `self._host_runner.result_outbox_stats()`，未走 `_safe_result_outbox_stats()`；该异常被 `_heartbeat_loop` 外层 `except Exception: return` 捕获后**直接退出心跳协程**，指标读取恢复后也不会再发心跳（用例观测到 `task.done() is True`、0 条心跳）。注册路径（`:147`）有降级保护，心跳路径没有。

### F9 RetryIntent 并发所有权（SQLite 9 PASS + 1 FAIL；PostgreSQL 3/3 PASS）

| # | 验收点 | 用例 | 结果 |
|---|---|---|---|
| 1 | 同 result_id 重复 decide 只有一条意图 | `test_f9_repeated_decide_same_result_id_single_intent_single_budget`、`test_f9_concurrent_decide_same_result_id_single_intent` | PASS |
| 2 | 同 result_id 重复 decide 不重复扣预算 | 同上（`tasks.retry_count == 1`） | PASS |
| 3 | 同子任务不同 result_id 并发 decide 不得产生多个活动意图 | PostgreSQL：`test_pg_two_sessions_concurrent_decide_single_active_intent` = **PASS**；SQLite：`test_f9_concurrent_decide_different_result_ids_single_active_intent_on_sqlite` = **FAIL（缺陷 D3）** | **FAIL（SQLite）/ PASS（PG）** |
| 4 | 已有 pending 意图不得被不相关意图覆盖 | `test_f9_pending_intent_blocks_unrelated_new_intent` | PASS |
| 5 | launched 仅 `new_run_id == source_run_id` 才顺接 | `test_f9_launched_intent_advances_only_when_run_matches` | PASS |
| 6 | 顺接只关闭对应父意图 | 同上（另一子任务 pending 意图 `rtry_unrelated` 保持 pending） | PASS |
| 7 | `abort(intent-A)` 时 intent-B 保持原状态 | `test_f9_abort_by_id_does_not_touch_other_active_intent`、`test_f9_dispatcher_abort_retry_intent_only_aborts_target` | PASS |
| 8 | 多条活动意图存在时拒绝继续决策、不擅自清理 | `test_f9_multiple_active_intents_refuse_decision_and_keep_all_rows` | PASS |
| 9 | 冲突不扣预算 | 同上（`retry_count == 0`） | PASS |
| 10 | 冲突时 Receipt 保持可恢复 | `test_f9_conflict_keeps_receipt_recoverable_and_subtask_running`（`reconciled_at is None`、`reconcile_error` 含「活动意图冲突」） | PASS |
| 11 | 冲突不把 Subtask 标成终态 | 同上（`subtask.status == running`） | PASS |
| 12 | 重复 Reconciler 不重复扣预算/创建重复 Run | `test_f9_repeated_reconcile_no_double_budget_and_no_duplicate_runs`；联合 `test_joint_f9_f5_repeated_reconciler_keeps_budget_and_slot_invariants` | PASS |

**实测失败机制（D3）**：`src/agent/services/retry_intents.py:225-247` 以 `SELECT ... FOR UPDATE` 锁 `subtasks` 行，但 SQLite 会忽略 `FOR UPDATE`；`active_rows` 读空后两个并发 decide 都能通过检查，随后各自的条件 `UPDATE tasks SET retry_count = retry_count + 1`（`:262-273`）在 `retry_count < task_max_retries(=12)` 下都成功提交 → 2 条 pending 意图 + 预算扣 2。代码注释「SQLite 由写事务的串行化保证最终只有一个活动意图能够通过后续预算更新/提交」与实际不符。实测 5/5 复现（独立脚本）且套内用例 20/20 稳定复现；PG 行锁下同一场景只产生 1 条活动意图、扣 1 次预算。

## 4. 联合测试结果

| 组合 | 用例 | 结果 |
|---|---|---|
| F6 + F7（冲突→死信；一致→ACK 清 Outbox） | `test_joint_f6_f7_historical_conflict_reject_reaches_dead_letter`、`test_joint_f6_f7_identical_history_acks_and_clears_outbox` | PASS |
| F7 + F8（死信统计→/health→不重发） | `test_joint_f7_f8_dead_letter_reported_to_health_and_not_resent` | PASS |
| F9 + F5（重复对账不重复扣预算/Run） | `test_joint_f9_f5_repeated_reconciler_keeps_budget_and_slot_invariants` | PASS |
| F6 + F9（历史 Run 冲突不污染 RetryIntent） | `test_joint_f6_f9_historical_conflict_does_not_pollute_retry_intent` | PASS |
| F1–F5 原有不变量回归 | `tests/unit_tests/test_phase3_runtime_invariants.py`（15 用例，随全量套件执行） | PASS（15/15） |
| 名额不变量：`Agent.active_runs == 实际活动 AgentRun 数`、`AgentRegistry.active_runs == DB 活动名额` | `test_joint_active_run_and_registry_slot_invariants_during_retry`（运行中断言三者均 =1；结束后均 =0）、`test_joint_f9_f5_...`（结束后均 =0） | PASS |

## 5. 完整 pytest 结果

按任务书「九、完整验证命令」原样执行（`UV_FROZEN=1` 仅用于阻止 `uv` 改写 `uv.lock`；收尾 `git status --short uv.lock` 为空）：

| 命令 | 结果 | 退出码 |
|---|---|---|
| `UV_FROZEN=1 uv run pytest tests/unit_tests/ -q` | **5 failed, 611 passed**（62.75 s） | 1 |
| `UV_FROZEN=1 uv run pytest tests/integration_tests/ -q` | **117 passed, 4 skipped**（25.23 s） | 0 |
| `UV_FROZEN=1 uv run pytest tests -q` | **5 failed, 728 passed, 4 skipped**（87.31 s） | 1 |

5 个失败逐一归类：

| 失败用例 | 归类 |
|---|---|
| `test_phase3_f8_outbox_observability.py::test_f8_heartbeat_survives_metrics_read_failure` | 新增验收用例，**新缺陷 D2** |
| `test_phase3_f9_retry_ownership.py::test_f9_concurrent_decide_different_result_ids_single_active_intent_on_sqlite` | 新增验收用例，**新缺陷 D3** |
| `test_recovered_retry.py::test_terminal_run_not_overwritten_and_no_retry` | **既有用例回归 D4**（本分支生产变更未同步更新） |
| `test_result_outbox.py::test_outbox_stats_exposes_pending_metrics` | **既有用例回归 D4** |
| `test_result_receipts.py::test_recovery_does_not_override_terminal_run_state` | **既有用例回归 D4** |

4 个 skipped（全量运行，不含 PG 环境变量）：`test_phase3_pg_retry_lock`（模块级 skip，单独配 PG 后已执行，见第 9 节）、`test_hardening::test_postgres_backend_round_trip`（既有，未配 PG env）、`test_real_agent_smoke::test_real_claude_answers`、`test_real_agent_smoke::test_real_hermes_answers`（既有，需真实 CLI 与 `XIAOXIAO_REAL_AGENT=1`）。

新增测试 20 次独立进程重复（每轮 `PYTHONHASHSEED=$i`、`-p no:cacheprovider`、单进程单独 pytest）：

- 20/20 轮均为 `2 failed, 61 passed`（约 5 s/轮），失败集合每轮完全相同（即 D2、D3 两条），**无额外 flaky**；
- 逐轮日志：`~/.hermes/cache/scratch/logs/stress/run_01.log … run_20.log`，汇总 `…/stress/summary.txt`。

## 6. Ruff / Mypy / Codespell

| 命令 | 结果 | 退出码 |
|---|---|---|
| `UV_FROZEN=1 uv run ruff check .` | **2 errors**，均在 `src/agent/executor/host_runner.py:183` 与 `:187`（F811 `reject_result` / `dead_letter_results` 重复定义，前一份在 `:175`/`:179`）。测试文件曾有的 6 个 lint 问题（未排序 import、未使用 import）已由验证方修正，现在 `ruff check tests/` 全绿 | 1 |
| `UV_FROZEN=1 uv run mypy --strict src/` | **2 errors**（同源）：`host_runner.py:183: error: Name "reject_result" already defined on line 175 [no-redef]`、`:187: error: Name "dead_letter_results" already defined on line 179 [no-redef]`；检查 111 个源文件 | 1 |
| `UV_FROZEN=1 uv run codespell --ignore-words=.codespellignore README.md src/` | 0 issue | 0 |

> 说明：先按原命令跑时因环境未装 codespell 报 `Failed to spawn: codespell`（日志 `…/logs/codespell_uvrun.log`），经清华镜像安装后按原命令复跑得到上表结果。CI 的 unit 工作流同时跑 ruff + mypy，因此**当前分支 CI 必红**（缺陷 D1）。

## 7. 修复前后对照

方法：在独立 worktree `~/myAgent-p3batch2-baseline`（detached `9c4d58f`）中放入**完全相同**的 7 个新增测试文件（不含 PG 专项，基线无 F7 协议符号），用同一套命令执行；两份 JUnit XML 逐用例比对。未删除断言、未加 sleep、未扩大 skip。

| 指标 | 基线 `9c4d58f`（修复前） | 目标 `45c4735`（修复后） |
|---|---|---|
| 汇总 | **38 failed, 3 passed, 6 errors** | **61 passed, 2 failed** |
| 新增测试文件 | 7 个（同目标） | 7 个 |
| `test_phase3_f7_rejection_deadletter.py` | 模块导入失败（`ImportError: cannot import name 'AgentResultRejectedPayload'`）→ 17 条 **not collected** | 17 passed |
| 联合用例（F6+F7 / F6+F9 / F9+F5） | 5 条 fixture setup error（`agent.schemas.messages` / 缺 `result_outbox_stats` 等新字段） | 5 passed |
| 旧套件回归 3 条 | **3 passed**（基线全绿） | **3 failed**（D4） |

四类明细（逐用例表见 `~/.hermes/cache/scratch/logs/compare.csv`）：

- **修复前失败、修复后通过（41 条）**：F6 全部 10 条（基线无历史终态冲突判定，直接覆盖/接受）；F7 云端 5 条（不被告知拒绝）与执行端 12 条中已在基线可收集的 11 条（无死信表列/协议消息）；F8 单测 13 条 + `/health` 5 条 + 联合健康 1 条（基线 `/health` 无 `agent_result_outbox` 字段、注册/心跳不携带指标）；F9 6 条（基线 decide 会按 subtask 批量关闭旧意图、`abort` 无按 ID 入口、无冲突保护）。
- **修复前无法收集、修复后通过（17 条）**：F7 整个模块（新协议符号不存在）。
- **修复前后均通过（3 条）**：`test_f9_repeated_decide_same_result_id_single_intent_single_budget`、`test_f9_concurrent_decide_same_result_id_single_intent`、`test_f9_repeated_reconcile_no_double_budget_and_no_duplicate_runs`（基线已具备 result_id 幂等与对账幂等，本次未回归）。
- **修复前后均失败（2 条）**：D2（基线根本没有该指标上报路径，心跳用例在基线也失败于 `AttributeError`/无 `result_outbox_stats`）、D3（基线同样无行锁串行化，SQLite 并发同样产生双意图）。**这两条不是本批引入，但任务书 F8-9 / F9-3 明文要求，且目标分支实现注释声称已解决 → 仍判定为未完成项。**
- **修复前通过、修复后失败（3 条既有套件）**：见 D4。

## 8. 原始日志位置（本机绝对路径）

- 新测试（目标 HEAD）：`~/.hermes/cache/scratch/logs/target_new_tests.log`、`target_new_tests.xml`
- 新测试（基线）：`~/.hermes/cache/scratch/logs/baseline_new_tests.log`、`baseline_new_tests.xml`、逐用例对照 `compare.csv`
- 完整命令输出：`unit.log`、`integration.log`、`full.log`、`full_final.log`、`full_final.xml`
- 原样 `uv run` 命令输出：`uvrun_unit.log`、`uvrun_integration.log`、`uvrun_full.log`、`uvrun_ruff.log`、`uvrun_mypy.log`、`uvrun_codespell.log`、`codespell_uvrun.log`（安装前失败证据）
- 20 次重复：`~/.hermes/cache/scratch/logs/stress/run_01.log … run_20.log`、`stress/summary.txt`（驱动脚本 `~/.hermes/cache/scratch/logs/run_stress.sh`）
- PostgreSQL 专项：`~/.hermes/cache/scratch/logs/pg_retry_lock.log`（另见下文重跑命令）；PG 构建 `~/.hermes/cache/scratch/pgbuild/{configure,make,install}.log`、`initdb.log`、`pg.log`
- 独立缺陷复现脚本：`/tmp/dbg_conc.py`（SQLite 并发双意图）、`/tmp/dbg_f9.py`（decide 冲突 note）

## 9. PostgreSQL 真实测试证据

环境：本机源码编译 **PostgreSQL 16.9**（aarch64-apple-darwin23.6.0），`initdb -U postgres --auth=trust -E UTF8`，`pg_ctl -o "-p 55432"` 启动，`createdb myagent_p3`；`SELECT version()` 输出已核对。驱动 `asyncpg 0.32.0`，工厂 `pool_size=5`，每用例 `drop_all`+`create_all` 重建 schema（因此测试里补全了 PG 强制外键链 users→conversations/agents→tasks→subtasks→agent_runs —— SQLite 默认不开 FK 掩盖了这个顺序）。

命令与结果：

```
XIAOXIAO_PG_URL="postgresql+asyncpg://postgres@127.0.0.1:55432/myagent_p3" \
  UV_FROZEN=1 .venv/bin/python -m pytest tests/integration_tests/test_phase3_pg_retry_lock.py -q -p no:cacheprovider
```

→ **3 passed in 1.71s**（退出码 0）。

| 用例 | 证明的行为 | 结果 |
|---|---|---|
| `test_pg_subtask_row_lock_really_blocks_second_session` | Session A `SELECT ... FOR UPDATE` 持有 `subtasks` 行锁时，Session B 的独立 `RetryIntentService.decide` 0.5 s 后仍未完成（真阻塞）；A 回滚后 B 正常创建意图 | PASS |
| `test_pg_two_sessions_concurrent_decide_single_active_intent` | 两个独立 Session 并发 decide（不同 result_id，`max_retries=2`）：恰好 1 个 `created`、1 个被拒（「子任务已有其他活动重试意图」）、库中 1 条活动意图、`retry_count == 1` | PASS |
| `test_pg_three_concurrent_same_result_id_single_intent` | 3 个并发同 result_id decide：1 条意图、扣 1 次预算 | PASS |

**边界声明**：上述 PG 证据覆盖 `RetryIntentService.decide` 的行锁与并发所有权（任务书 F9 的核心并发要求），**不**覆盖 dispatcher 全链路在 PG 上并发调度的多实例行为；其余全部用例仍为 SQLite，不能当 PG 结果引用。

## 10. Not Run 项及原因

| 项 | 状态 | 原因 |
|---|---|---|
| 真实 Mac 执行器 ↔ 真实云端 ECS 的 F7/F8 端到端联网联调（真断网、真心跳超时重连） | NOT RUN | 验证在本地两进程角色（真实 `_handle_message` / 真实 `ExecutorClient._on_message` / 真实 outbox SQLite）完成；未部署到 ECS 或真机执行器，未模拟真实断网 |
| 真实 `kill -9` 执行器/云端进程后的死信与补传 | NOT RUN | 无真机进程编排；用新实例 + 同一 SQLite 文件模拟重启 |
| 真实旧执行器（升级前二进制）与新云端混跑兼容性 | NOT RUN | 仓内无旧版本制品；以「不带 `result_outbox_stats` 的注册帧」「无 result_id 的终态帧」协议级用例替代 |
| PostgreSQL 上的 dispatcher 全链路并发 / F6 回执并发写 / 多副本部署 | NOT RUN | PG 专项只验 decide 行锁与并发所有权（见第 9 节说明） |
| dispatcher 超时取消 / 调度取消 / `_finish_run_entry` 失败的异常日志故障注入 | NOT RUN | 未编写隔离故障注入用例（仅代码核对 `logger.exception` 与关联 ID）；看门狗取消与 Reconciler/Receipt 标记失败已实测 |
| 死信/Outbox 长时间运行容量与清理、`agent_retry_intents` 清理策略 | NOT RUN | 属已知遗留（实现方报告亦承认） |
| F8 `/health` 离线设备指标实时性 | 不适用 / 设计如此 | 指标是「在线连接最近一次心跳快照」，设备离线后不再提供（实现方已声明） |

## 11. 发现的新缺陷（交付 ChatGPT 修复）

> 以下均为本批提交引入或未达成任务书明文要求的缺陷；按任务约束，验证方**未修改生产代码**。

### D1（阻断 CI）：`host_runner.py` 重复定义两个方法
- 文件行号：`src/agent/executor/host_runner.py:175-190`（`reject_result` 定义在 `:175` 与 `:183`，`dead_letter_results` 定义在 `:179` 与 `:187`，两份实现完全相同）
- 复现：`UV_FROZEN=1 uv run ruff check .` → `Found 2 errors`（F811×2）；`UV_FROZEN=1 uv run mypy --strict src/` → `Found 2 errors [no-redef]`
- 预期：CI 三道门禁全绿；**实际**：ruff 与 mypy 均失败，CI unit 必红
- 修法建议：删除 `:183-190` 的重复定义

### D2（F8 第 9 条不满足）：心跳路径未保护 Outbox 指标读取失败，协程被终止
- 文件行号：`src/agent/executor/client.py:185`（心跳内 `"result_outbox_stats": self._host_runner.result_outbox_stats()`）；对照 `:98-104` 的 `_safe_result_outbox_stats()` 仅用于注册（`:147`）；`client.py:174-221` 的 `_heartbeat_loop` 遇异常 `return`
- 复现（用例）：`test_f8_heartbeat_survives_metrics_read_failure` —— 让 `result_outbox_stats()` 前 2 次抛 `RuntimeError`；0.12 s 后 `_heartbeat_loop` 任务已结束（`task.done() is True`），后续指标恢复也不再发心跳
- 实际：1 次读取失败即永久停心跳；预期：记录异常栈、上报 `available: false`、心跳继续
- 修法建议：心跳也改用 `_safe_result_outbox_stats()`（或 try/except 包裹，失败时发 `{"available": false}` 后继续循环），异常日志带 device_id

### D3（F9 第 3 条在默认部署下不满足）：SQLite 并发 decide 产生多条活动意图并重复扣预算
- 文件行号：`src/agent/services/retry_intents.py:225-247`（`with_for_update()` 在 SQLite 为空操作，注释宣称由写事务串行化保证唯一）、`:262-273`（条件 UPDATE 仅按 `retry_count < limit` 判，不校验是否已有活动意图）
- 复现（用例）：`test_f9_concurrent_decide_different_result_ids_single_active_intent_on_sqlite` —— 同一 running 子任务上 `asyncio.gather` 两个独立 `RetryIntentService(factory).decide(result_id="rid_x"|"rid_y", max_retries=2)`；实测 20/20 轮得到 2 条 `pending` 意图、`tasks.retry_count == 2`（默认 `task_max_retries=12` 时同样双成功）
- 预期：至多 1 条活动意图、预算只扣 1；PostgreSQL 上当前实现已满足（`test_pg_two_sessions_concurrent_decide_single_active_intent` PASS）
- 修法建议：把「无其他活动意图」纳入同一条原子条件写入 —— 例如给 `agent_retry_intents` 加 `(subtask_id) WHERE status IN ('pending','launched')` 的部分唯一索引（或 `active_slot` 唯一列），让 DB 唯一约束仲裁并捕获 `IntegrityError` 回滚预算；或对 SQLite 用 `BEGIN IMMEDIATE` 显式写事务覆盖「查活动意图 → 扣预算 → 插意图」整段，而不是依赖 `SELECT FOR UPDATE`

### D4（回归）：3 个既有单测被本批生产语义变更打红且未同步更新
1. `tests/unit_tests/test_result_receipts.py:506-530` `test_recovery_does_not_override_terminal_run_state`：断言「run 已终态（timeout）时迟到 completed 回执仍建 Receipt、标 `reconciled_at`、`reconcile_error` 含『未覆盖业务状态』」。新 F6 逻辑直接拒绝（无 Receipt、发 `agent.result_rejected`），断言在 `:527-528` 失败。预期：把断言改为「不建 Receipt、run 保持 timeout、下发拒绝」。
2. `tests/unit_tests/test_recovered_retry.py:724-761` `test_terminal_run_not_overwritten_and_no_retry`：同场景 `_accept_receipt` 断言 `decision.accepted` 失败（返回「该 run 已有不同的历史终态结果」）。预期：改用与历史 run 一致的 payload 或改为断言拒绝 + 无意图。
3. `tests/unit_tests/test_result_outbox.py:648-656` `test_outbox_stats_exposes_pending_metrics`：对 `stats()` 做全等比较，缺新增键 `dead_letter_results: 0`。预期：补该键断言。
- 三项在基线 `9c4d58f` 上均通过（见第 7 节）；修复前请明确是「改实现契约」还是「补 F6 语义分支」，不要用删断言/放宽比较了事。

### 观察项（未列为阻断缺陷，供参考）
- 注册载荷带 `available: true`（`_safe_result_outbox_stats`），心跳载荷不带 `available` 字段（云侧 `_sanitize_result_outbox_stats` 以 `raw.get("available") is not False` 兜底为可用）。当前两端配套可用，但协议不统一；心跳失败路径修好后建议统一由 `_safe_result_outbox_stats` 产出同构载荷。
- `AgentTerminalResultOutbox.reset_inflight()`（`result_outbox.py`）未加 `WHERE dead_letter_at IS NULL`；因 `reject()` 已把 `sent_at` 置 NULL 且 pending/mark_sent 都过滤死信，无功能影响，仅一致性瑕疵。
- `dispatcher._abort_retry_intent` 的失败日志仍是 `logger.warning(... exc)` 无 `exc_info`；不在本批 F8 修改清单的 4 条路径内，但同样属于「取消/作废失败」诊断面。

## 12. 最终判定

- F6：**PASS**
- F7：**PASS**
- F8：**FAIL**（9 项通过、1 项实测失败 D2；另有 3 条 dispatcher 异常日志路径 NOT RUN）
- F9：**FAIL**（SQLite 并发不满足 D3；PostgreSQL 行锁专项 3/3 PASS，但默认部署是 SQLite）
- 联合测试：**PASS**（5 组覆盖齐备，名额不变量成立）
- 既有套件回归 / 门禁：**FAIL**（D1 ruff+mypy 双红；D4 3 个既有单测回归；全量 `pytest tests`：5 failed, 728 passed, 4 skipped）

**条件合并建议**：先修 D1（一行删除）与 D4（3 个用例契约）以恢复 CI 绿；D2/D3 属功能缺口，需修完并补回归用例后再合并到 `main`。合并前须由 ChatGPT 按本报告复跑同样命令并贴出新结果；真实 Mac 断网/kill -9/多副本 PG 仍为 NOT RUN，不能当成已验证。
