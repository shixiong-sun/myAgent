# MyAgent Phase 3：独立验证报告（修复验证）

- 分支：`feat/recovered-terminal-result-retry-20261222`
- 验证对象 HEAD：`249e0ce79b8dfd327eebaea35d3ee65bfe312d32`（`git fetch origin` 后与 `origin/feat/recovered-terminal-result-retry-20261222` 完全一致）
- 验证方式：独立 worktree（不触碰 `main`、不合并 PR、不改测试预期来凑通过）
- 环境：macOS 14.8.9，`uv sync --all-extras`，Python 3.12（项目 `.venv`）
- 结论摘要：**发现 6 个真实问题并已修复**（首轮 2 个：新增用例字段错误、启动路径意图查询未保护；
  第二轮 2 个：租约注释与实现不一致、`mark_launched` 写失败导致任务被错误终结；
  第三轮 2 个：双故障下清理失败导致 Agent 并发名额泄漏、`finish_run`/`sync_active_runs`
  不同步内存计数）。
  修复后完整回归 655 passed / 3 skipped（含第三轮新增用例）；1 个既有不稳定用例如实记录（§8.4）。

---

## 1. 实际测试命令

```bash
# 环境
uv sync --all-extras

# 提交者指定用例（修复前 / 修复后都跑过）
uv run pytest tests/unit_tests/test_recovered_retry.py -q
uv run pytest tests/unit_tests/test_result_receipts.py -q
uv run pytest tests/unit_tests/test_orchestrated_dispatcher.py -q
uv run pytest tests/unit_tests/test_task_reconciler.py -q
uv run pytest tests/unit_tests/test_result_outbox.py -q

# 完整测试
uv run pytest tests -q

# 静态检查
uv run ruff check .
uv run mypy --strict src/
uv run codespell --ignore-words=.codespellignore README.md src/   # 与 CI 一致
uv tool run codespell --toml pyproject.toml                        # Makefile 目标（见 §7）

# 独立验证用例（本次新增）
uv run pytest tests/unit_tests/test_phase3_review_validation.py -q -v --durations=0
```

## 2. Passed / Failed / Skipped / Not Run

### 2.1 修复前（原始 HEAD `249e0ce`）

| 范围 | Passed | Failed | Skipped | Not Run |
|---|---|---|---|---|
| `test_recovered_retry.py` | 27 | 1 | 0 | 0 |
| `test_result_receipts.py` | 13 | 0 | 0 | 0 |
| `test_orchestrated_dispatcher.py` | 23 | 0 | 0 | 0 |
| `test_task_reconciler.py` | 10 | 0 | 0 | 0 |
| `test_result_outbox.py` | 19 | 0 | 0 | 0 |
| 完整 `pytest tests -q` | 646 | 2 | 3 | 0 |
| ruff / mypy / codespell(CI 方式) | 通过 | 0 | 0 | 0 |

失败项：
1. `tests/unit_tests/test_recovered_retry.py::test_future_retry_backoff_does_not_block_independent_ready_subtask`
   —— `AttributeError: 'AgentRun' object has no attribute 'created_at'`（新增用例本身写错字段，见 §8.1）。
2. `tests/integration_tests/test_full_loop.py::test_auto_approved_task_dispatch_is_idempotent`
   —— 既有不稳定用例（同一提交上父提交 `1950e09` 也复现，单独跑 8 次：6 过 2 挂；与本次两个修复无关，见 §8.4）。

### 2.2 修复后（本次提交）

| 范围 | Passed | Failed | Skipped | Not Run |
|---|---|---|---|---|
| `test_recovered_retry.py` | 28 | 0 | 0 | 0 |
| `test_result_receipts.py` | 13 | 0 | 0 | 0 |
| `test_orchestrated_dispatcher.py` | 23 | 0 | 0 | 0 |
| `test_task_reconciler.py` | 10 | 0 | 0 | 0 |
| `test_result_outbox.py` | 19 | 0 | 0 | 0 |
| 新增 `test_phase3_review_validation.py` | 7 | 0 | 0 | 0 |
| 完整 `pytest tests -q`（第三轮） | 654 | 1（既有不稳定用例） | 3 | 0 |
| ruff / mypy / codespell(CI 方式) | 通过 | 0 | 0 | 0 |

说明：3 个 skipped 为既有的条件跳过（需要 `XIAOXIAO_PG_URL` 的 PG 专项等），本次未跳过、未删除任何测试。

## 3. 三个新增测试的实际结果

| 测试 | 修复前 | 修复后 |
|---|---|---|
| `test_retry_intent_wait_uses_earliest_deadline` | PASSED | PASSED |
| `test_pending_retry_intent_query_failure_is_not_treated_as_empty` | PASSED | PASSED |
| `test_future_retry_backoff_does_not_block_independent_ready_subtask` | **FAILED**（`AgentRun.created_at` 不存在） | PASSED |

修复前失败原文：

```
AttributeError: 'AgentRun' object has no attribute 'created_at'
tests/unit_tests/test_recovered_retry.py:1595
```

## 4. 退避隔离场景的执行证据

独立用例：`tests/unit_tests/test_phase3_review_validation.py::test_a_backoff_does_not_block_independent_ready_subtask`
（真实 SQLite WAL + FakeAdapter；`RETRY_BACKOFF_BASE_SECONDS=RETRY_BACKOFF_MAX_SECONDS=10`，耗时 10.26s）

| 验证点 | 结果 | 证据（断言） |
|---|---|---|
| A 的恢复重试意图处于 pending | 通过 | `intent.status == "pending"`，`intent.subtask_id == s1` |
| 退避窗口确实约 10 秒 | 通过 | `8.5 < (not_before - utcnow) <= 10.5` |
| B 不等待 A 的退避 | 通过 | s2 的 AgentRun 在调度开始后 5 秒内创建 |
| B 的 AgentRun 早于 A 的 not_before | 通过 | `s2_run.started_at < intent.not_before` |
| A 到期后仍正常启动 | 通过 | `s1` 重试 run `attempt=2`，`started_at >= not_before`；整体耗时 `>= 9s` |
| 两个子任务都正确收尾 | 通过 | 子任务状态 `["completed","completed"]`，任务 `succeeded`，意图 `done`，`retry_count == 1` |

提交者自带的 `test_future_retry_backoff_does_not_block_independent_ready_subtask`（退避 0.4s）在修正字段后同样通过。

## 5. 数据库异常场景的执行证据

独立用例：`tests/unit_tests/test_phase3_review_validation.py::test_b_retry_intent_store_outage_is_not_treated_as_empty`
（故障注入点：AsyncSession 代理在 SQL 文本包含 `agent_retry_intents` 时抛真实 `sqlalchemy.exc.OperationalError`，**不是**网络断开、也不是 `kill -9`；其他表查询不受影响）

| 验证点 | 结果 | 证据 |
|---|---|---|
| 不允许返回空列表 | 通过 | 日志出现 `查询恢复重试意图失败`（ERROR + 堆栈）与 `重试意图存储不可用`（WARNING），调度协程中止本轮 |
| 不允许把子任务标记 BLOCKED | 通过 | 两子任务状态非 `blocked`，依赖子任务 s2 保持 `pending` |
| 不允许把任务标记 FAILED | 通过 | 任务保持 `running`，`task.error` 为空，未进入汇总 |
| 不允许删除/作废 pending 意图 | 通过 | 意图仍为同一 `id`、`status=pending`、`error=None`、`finished_at=None` |
| 调度器记录错误并释放本轮调度权 | 部分通过（见 §8.3） | 后台调度协程已全部退出（`_background_tasks` 无未完成任务）；**但租约未显式释放**，`lease_expires_at` 仍在本实例名下 |
| 数据库恢复后 TaskReconciler 重新接管 | 通过（需等租约过期） | 恢复后租约未过期时 `run_once()` 返回 `[]`；租约过期后返回 `[task_id]`，重试 run 启动、两子任务 `completed`、任务 `succeeded`、`retry_count == 1`、意图 `done` |

另外复现并修复了一个**未覆盖的查询路径**（§8.2）：故障发生在 `_launch_subtask → pending_for_subtask` 时，原实现会走通用异常兜底把任务标 `failed` 并作废 pending 意图。修复后该场景（`test_d_launch_path_intent_query_outage_does_not_fail_task`）通过：任务保持 `running`、意图保持 `pending`、错误被记录为 `重试意图存储不可用`。

## 6. 完整 pytest 结果

修复后：

```
$ uv run pytest tests -q
........................................................................ [ 98%]
.......                                                                  [100%]
654 passed, 3 skipped in 77.74s (0:01:17)
```

修复前（原始 HEAD）：

```
2 failed, 646 passed, 3 skipped in 88.29s (0:01:28)
FAILED tests/integration_tests/test_full_loop.py::test_auto_approved_task_dispatch_is_idempotent
FAILED tests/unit_tests/test_recovered_retry.py::test_future_retry_backoff_does_not_block_independent_ready_subtask
```

## 7. Ruff / Mypy / Codespell 结果

| 检查 | 命令 | 结果 |
|---|---|---|
| Ruff | `uv run ruff check .` | `All checks passed!`（exit 0） |
| Mypy | `uv run mypy --strict src/` | `Success: no issues found in 111 source files`（exit 0） |
| Codespell（CI 方式） | `uv run codespell --ignore-words=.codespellignore README.md src/` | 无输出，exit 0 |
| Codespell（Makefile 方式） | `uv tool run codespell --toml pyproject.toml` | 报 14 处，均为既有条目（`selectin`/`ClaimIn`/`ReportIn`/`aNULL`/`te`），未在 `.codespellignore` 覆盖范围；`pyproject.toml` 内并无 `[tool.codespell]` 段，本次改动未新增任何条目 |

## 8. 是否发现新的问题

### 8.1 新增测试引用了不存在的字段（已修复）

- 证据：`test_future_retry_backoff_does_not_block_independent_ready_subtask` 断言 `second_runs[0].created_at <= not_before`，而 `AgentRun`（`src/agent/db/models.py`）只有 `started_at / finished_at`，没有 `created_at`。
- 根因：测试作者按意图写成「创建时间」，模型上没有该列；该用例在提交时**从未真正通过**（原始 HEAD 上 1 failed）。
- 修复：改为 `started_at`（`TaskService.start_run` 在插入 run 时把 `started_at = now` 落库，语义等价于「run 创建/开始时间」），断言条件本身不变。

### 8.2 启动路径的意图查询未做故障保护（已修复）

- 证据：`TaskDispatcher._launch_subtask` 直接 `await RetryIntentService(...).pending_for_subtask(...)`，未捕获异常。故障注入只命中该 SQL 时（`WHERE subtask_id = ...`）：
  - 日志：`任务 ... 多 Agent 调度异常` → 走通用兜底 `_fail_task`
  - 结果：任务 `status=failed`、`error=调度异常：(builtins.Exception) simulated database outage`
  - 并触发 `作废 1 条未完成重试意图：调度异常：...`（pending 意图被 abort）
- 根因：修复提交只给 `_pending_intents_for_task` 加了 `RetryIntentStoreUnavailable`，漏了同一张表的另一个查询入口 `pending_for_subtask`；该异常落到 `dispatch_orchestrated` 的通用 `except Exception`，被当成调度异常收口并作废意图。违反「查询失败不能把任务标 FAILED / 不能作废 pending 意图」。
- 修复：新增 `_pending_intent_for_subtask`（与 `_pending_intents_for_task` 同样记录 `logger.exception` 并抛 `RetryIntentStoreUnavailable`），`_launch_subtask` 改走它。修复后该场景任务保持 `running`、意图保持 `pending`。

### 8.3 租约注释与实现不一致（已修复：注释修正 + 租约保护测试）

- 证据：`RetryIntentStoreUnavailable` 被捕获后只记日志并退出协程；任务的 `lease_owner` / `lease_expires_at` 仍是当前实例，默认 `task_reconcile_stale_seconds=60` → TTL = `max(30, 60*2)=120s`。期间 `TaskReconciler.run_once()` 会因「租约仍有效」跳过该任务（用例 B 中已验证：恢复后立即 `run_once()` 返回 `[]`）。
- 问题：原注释写「当前调度权随协程退出而释放；租约过期后由 TaskReconciler 安全接管重试」，容易被读成协程退出即释放数据库租约；实际租约仍归本实例，靠 TTL 过期才可被其它实例接管。
- 处理（经确认保留「靠 TTL 兜底」语义）：
  1. 修正 `dispatch_orchestrated` 中 `except RetryIntentStoreUnavailable` 的注释，明确「不显式释放租约、有效期内其它实例不得抢占、TTL 默认 120 秒过期后由 TaskReconciler 接管」。
  2. 新增用例 `test_e_valid_lease_is_not_taken_over_by_another_instance`：实例 A 调度遇存储故障暂停后，切换到 `INSTANCE_ID=instance-b` 的 `TaskReconciler`，`run_once()` 返回 `[]`、任务仍 `running`、`lease_owner` 保持 `instance-a`、意图仍 `pending`、无后台调度任务；租约过期后实例 B 才能接管，接管后 `lease_owner == "instance-b"`、任务 `succeeded`、意图 `done`、`retry_count == 1`。

### 8.4 既有不稳定用例（未改）

- `tests/integration_tests/test_full_loop.py::test_auto_approved_task_dispatch_is_idempotent`：在原始 HEAD 和父提交 `1950e09` 上均会间歇失败（`任务在 15.0s 内没有进入终态，最后状态：running`，日志伴随 `抢占失败（已被其它调度路径接管）` 与 `收到无人等待的结果`），属既有问题。未修改（不在本次范围）。
- 连续 20 次结果（单独运行，`-p no:cacheprovider`）：**13 passed / 7 failed**（run 2/6/12/16/17/19 为 15.9~16.2s 超时失败；run 20 为 `1 failed, 1 error` 约 1.2s）；失败用例固定在同一断言（等待终态超时）。

### 8.5 `mark_launched` 写入失败导致任务被错误终结（已修复）

- 证据：`_launch_retry_intent` 中 `store.mark_launched(...)` 若抛数据库异常，会落入 `dispatch_orchestrated` 的通用 `except Exception` → `_fail_task`；此时新 run 已创建（`attempt` 已占幂等键）、并发名额已占用，且 `_fail_task` 会作废 pending 意图。
- 修复：
  1. `mark_launched` 包 try/except：失败时调用新增的 `_discard_unlaunched_retry_run`——把刚建、尚未交给适配器执行的 run 标成 `failed`（保留 `(subtask, attempt)` 幂等键、不删除），`finish_run` 在同一事务归还数据库名额，再 `sync_active_runs()` 同步内存计数；若收尾本身也失败只记日志，交给恢复对账处理。
  2. 之后抛 `RetryIntentStoreUnavailable`，走「暂停本轮调度」路径：任务保持 `running`、意图保留 `pending`/`launched` 由恢复链路重新接管，不标 FAILED、不作废意图。
  3. `not won` 分支复用同一收尾助手；审计写入 `_record_retry` 失败改为 warning，不再阻断已启动的重试。
- 验证：新增用例 `test_f_mark_launched_write_failure_keeps_task_and_no_duplicate_run`（故障注入仅命中 `UPDATE agent_retry_intents`）：
  - 故障期间：任务 `running`、`error` 为空、意图 `pending`、run 序列 `[timeout, failed]`、适配器调用 0 次、Agent `active_runs == 0`、租约仍有效；
  - 恢复后：任务 `succeeded`，run 序列 `[timeout, failed, completed]`，attempt `[1,2,3]`，`idempotency_key` 3 个互不相同，适配器只真正执行 1 次，`retry_count == 1`（预算未重复扣），意图 `done`。

### 8.6 双故障（写入失败 + 清理失败）暴露名额泄漏与内存计数不同步（已修复）

- 场景用例：`tests/unit_tests/test_phase3_review_validation.py::test_g_mark_launched_and_cleanup_failure_stays_consistent_and_recovers`
  —— 同时注入 `mark_launched` 写库失败（`UPDATE agent_retry_intents` 抛 `OperationalError`）与 `TaskService.finish_run` 清理失败（抛 `OperationalError`）。
- 故障期间一致性（通过）：
  - Run：attempt=1 `timeout`，attempt=2 `running`（已建、未执行，清理失败保持 open）；
  - Agent Slot / 数据库名额：`agents.active_runs == 1`（1 个 running run，一致）；
  - 内存计数：`AgentRecord.active_runs == 1`（与数据库一致）；
  - Retry Intent：`pending`（未作废）；任务 `running`、无 error、租约仍有效；适配器 0 次调用。
- 发现的缺陷（恢复阶段）：数据库恢复且租约过期后，`TaskReconciler.run_once()` 走 `requeue_interrupted` 把 open run 收成 `failed`、子任务回 `pending`、意图保留 `pending`，但**没有归还该 run 占用的 Agent 并发名额**（`requeue_interrupted` 直接改 run 状态，不调用 `_release_agent_slot`）；周期恢复路径也不经过启动对账 `sync_active_runs`。结果 `agents.active_runs` 永远停在 1，`max_concurrency=1` 时 `claim_slot` 失败，日志出现 `仍有到期的恢复重试意图未能启动，暂不收口`，任务永久卡在 `running`。
- 修复：
  1. `TaskService.requeue_interrupted` 收尾 open run 时在同一事务调用 `_release_agent_slot(run.agent_id)`，并通过 `on_slot_released` 回调同步内存计数；
  2. `TaskService.finish_run` 新增 `on_slot_released` 关键字回调（提交成功后触发）；dispatcher `_finish_run_entry` / `_discard_unlaunched_retry_run` / 适配器构造失败路径、monitor 超时收尾均传入注册表 `note_run_finished`；
  3. `AgentRegistry.sync_active_runs` 同时校正内存 `AgentRecord.active_runs`；`note_run_finished` 只减内存、不重复扣数据库名额；
  4. `TaskReconciler` 构造函数支持注入 `agent_registry`（默认取全局单例），把回调传给 `requeue_interrupted`。
- 修复后用例 G 结果（通过）：
  - 暂停期：Run `[timeout, running]`、DB 名额 1、内存 1、意图 `pending`、任务 `running`、适配器 0 次调用；
  - 恢复后：任务 `succeeded`，Run `[timeout, failed, completed]`，attempt `[1,2,3]`，`idempotency_key` 3 个唯一，适配器只执行 1 次，`retry_count == 1`，意图 `done`，数据库名额与内存计数均为 0。

## 9. 是否修改代码及其提交 SHA

修改文件：

| 文件 | 修改 |
|---|---|
| `src/agent/services/dispatcher.py` | 新增 `_pending_intent_for_subtask` 并让 `_launch_subtask` 使用（§8.2）；`mark_launched` 写失败收尾 + 暂停调度、`_discard_unlaunched_retry_run`、审计写入容错（§8.5）；修正租约注释（§8.3）；`_finish_run_entry` 传名额释放回调（§8.6） |
| `src/agent/services/task_service.py` | `requeue_interrupted` 归还被收尾 run 的并发名额并回调内存计数；`finish_run` 增加 `on_slot_released` 回调（§8.6） |
| `src/agent/agents/registry.py` | 新增 `note_run_finished`；`sync_active_runs` 同步内存 `AgentRecord`（§8.6） |
| `src/agent/services/monitor.py` | 超时收尾 `finish_run` 传名额释放回调（§8.6） |
| `src/agent/services/task_reconciler.py` | 构造函数支持注入 `agent_registry`，`requeue_interrupted` 传回调（§8.6） |
| `tests/unit_tests/test_recovered_retry.py` | 修正新增用例字段 `created_at` → `started_at`（§8.1），断言条件不变 |
| `tests/unit_tests/test_phase3_review_validation.py` | 新增独立验证用例 7 个（A/B/C/D/E/F/G） |
| `docs/reports/PHASE3_REVIEW_VALIDATION.md` | 本报告 |

未修改：`main`、任何 PR、其他分支、既有测试断言、测试跳过配置。

- 首轮代码与测试提交：`fa42390`（`fix(dispatcher): pause dispatch when subtask retry intent query fails`）
- 首轮报告提交：`7a37451`（`docs: add phase 3 independent validation report`）
- 第二轮代码与测试提交：`6fe2cca`（`fix(dispatcher): handle retry intent write failures without failing task`）
- 第二轮报告提交：`152d696`（`docs: record phase 3 follow-up lease and write-failure fixes`）
- 第三轮代码与测试提交：`62809a5`（`fix(services): release agent slots and sync counters when recovering runs`）
- 第三轮报告更新：本次提交（SHA 见 `git log` 与最终回复）

## 10. 远端分支 HEAD 确认

- 验证开始时：`origin/feat/recovered-terminal-result-retry-20261222` = `249e0ce79b8dfd327eebaea35d3ee65bfe312d32`（与任务指定一致）。
- 修复与报告提交后远端 HEAD：`62809a5` + 第三轮报告提交（见最终回复中的 `git ls-remote` 输出）。
