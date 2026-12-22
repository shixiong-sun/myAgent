# Phase 3 核心运行时缺陷修复报告（F1–F5）

- 分支：`fix/phase3-runtime-invariants-20261222`（从 Phase 3 分支 HEAD `37353faa0581d77dfba927ef77937a4d40706506` 创建；未改 `main`、未合并 PR、未 force push、未直接提交回 Phase 3 原分支）
- 代码基线：`ec61e5dcee2f50917f7ee8575f628d0d911b4e72`（Phase 3 竞态修复后的验收代码）
- 修复提交：`2a95890d5a5336c53058751f884e198ed97e8215`（代码 + 测试）
- 验证环境：macOS 14.8.9（M1/8GB），Python 3.12.12，SQLite（aiosqlite，WAL 文件库），uv 0.10.7，uv run（`UV_FROZEN=1` 防止重写 `uv.lock`）
- 验证日期：2026-12-22

---

## 1. 每个缺陷的根因

| 缺陷 | 根因（修复前） |
|---|---|
| F1 `finish_run` 并发双重释放名额 | `src/agent/services/task_service.py:698-744` 先 `session.get(AgentRun)` 读状态、再在内存改终态并 `_release_agent_slot` 后 commit。两个独立 Session 可同时读到 `running`，各自执行一次名额扣减与一条终态审计 → `Agent.active_runs` 被减两次；内存 `on_slot_released` 也被调用两次。 |
| F2 实时重试审计失败导致新 run 泄漏 | `src/agent/services/dispatcher.py:1443-1454` 在 `entry.run_id = new_run.id` **之前** `await self._record_retry(...)` 且未捕获异常。审计写库失败会落入 `:1466-1477` 的通用兜底，只对旧的 `entry.run_id` 调 `finish_run`（旧 run 已终态 → 提前返回），新 `new_run` 永久 `running`、名额泄漏，且 `suppress(Exception)` 无日志。 |
| F3 取消/启动对账内存名额不同步 + 多 run 只还一次 | `cancel_open_runs`（`task_service.py:870-885`）用 `for agent_id in {run.agent_id for run in closed}` **按去重后的 agent_id 只还一次**（同一 Agent 两个 run 被取消时少还一次），且没有内存回调；`_recover_agents_task`（`:1455-1487`）把 open run 改成 failed 时**完全没有**归还名额，也没有内存同步。取消/`_fail_task` 路径后续不经过 `sync_active_runs`。 |
| F4 `_launch_subtask` 启动中途异常泄漏 run | `dispatcher.py:761-784` `start_run` 成功（已有 run 与名额）后 `add_log` / `_start_active_run` 抛异常没有补偿：run 留 `running`，只能等 `_fail_task`/对账收尾，内存计数不同步。 |
| F5 恢复结果后重试决策失败永久丢失 | `settle_recovered_result` 先 `finish_run` 提交终态，再 `_decide_recovered_retry`（`dispatcher.py:1553/1603`）。`store.decide` 写库失败时异常被 `result_receipts.reconcile_receipt:555-567` 记成 `reconcile_error`；下一轮 `reconcile_receipt:536-548` 只看 `run_status not in _OPEN_RUN_STATUSES` 就把回执标成 `reconciled`，**不再补做重试决策** → Retry Intent 永久丢失、预算未扣、子任务留 `running` 直到租约过期重排。 |

## 2. 修复方案

### F1（`src/agent/services/task_service.py` `finish_run`）
- 状态转换改为**数据库原子条件更新**：`UPDATE agent_runs SET status/output/error/exit_code/external_run_id/meta/finished_at WHERE id=:id AND status IN ('pending','running')`，`synchronize_session=False`，校验 `rowcount == 1`。
- 只有 `rowcount == 1` 的调用方：在同一事务里 `_release_agent_slot` + 写 `execution_logs(kind=agent_run)`；`commit` 成功后调用一次 `on_slot_released`。
- `rowcount != 1` 时 `rollback()` 并返回**已终态**的 run：不覆盖业务字段、不释放名额、不写审计、不触发回调。
- 审计消息新增可选 `finished_at` / `exit_code` 参数，保证不依赖内存对象修改（避免 flush 覆盖并发结果）。
- SQLite 与 PostgreSQL 均按条件 UPDATE 的 rowcount 仲裁；名额释放与状态转换同事务。

### F2（`src/agent/services/dispatcher.py` `_execute_run`）
- 先更新 `entry.run_id / agent_id / adapter / served_capability`（所有权归新 run），再调用 `_record_retry`。
- `_record_retry` 包 `try/except Exception`：失败仅 `logger.warning(..., exc_info=True)`（完整异常栈），**继续执行已创建的新 run**；审计写入使用独立 Session（`_record_retry` 内部 `async with session_factory()`），失败不影响执行链事务。

### F3（`src/agent/services/task_service.py` + 调用方）
- `_release_agent_slot(agent_id, count=1)`：支持按数量归零式扣减（`active_runs >= n ? active_runs - n : 0`）。
- `cancel_open_runs(..., on_slot_released=None)`：先查候选 run，逐条条件 UPDATE（`WHERE id=? AND status IN (pending,running)`）并统计 `Counter[agent_id]` 实际收尾数量；同一事务按数量释放 DB 名额；`commit` 成功后按次数回调内存计数。重复取消 rowcount=0 不重复归还。
- `_recover_agents_task(...) -> Counter[agent_id]`：逐条条件 UPDATE 收尾 open run，按实际数量归还 DB 名额并写审计；`recover_interrupted(on_slot_released=...)` 在 `commit` 成功后统一回调。
- 调用方接线：`dispatcher.cancel_task` / `_fail_task` / `api.main` 启动对账传入 `agent_registry.note_run_finished`。

### F4（`src/agent/services/dispatcher.py` `_launch_subtask`）
- 引入 `started` 标记：`start_run` 后到 `_start_active_run` 成功前任一异常，用独立 Session `finish_run(run.id, FAILED, error="启动阶段异常，运行已回收：...", on_slot_released=agent_registry.note_run_finished)` 补偿，然后重新抛出走 `dispatch_orchestrated` 的明确失败收尾；执行协程已接管后不再补偿（不误清理）。
- 补偿本身失败只记 `logger.exception`（含 run_id），run 留给 Reconciler / `_fail_task` 的取消收尾回收。

### F5（`src/agent/services/result_receipts.py` `reconcile_receipt`）
- 在「run 已是终态」分支中，若回执尚无 Retry Intent，按原策略可重入补做决策：读取 run 的 `subtask_id/task_id/agent_id/attempt` 与子任务/任务状态，满足 `state_allows_retry` 且 `_should_retry(result, attempt)` 时调用 `dispatcher._decide_recovered_retry(...)`（`RetryIntentService.decide` 按 `result_id` 幂等，预算条件 UPDATE 同事务提交）。
- 决策写库失败：`mark_reconcile_error(..., "重试决策失败（待重试）：...")` 并返回 `False`，回执保持未收尾，下一轮对账重试。
- 决策成功：意图 `pending` 时返回 `True` 且**不**标 `reconciled`（由意图生命周期收尾）；意图已 `done/aborted` 才标 reconciled。
- 无需重试（状态不允许/预算耗尽/不满足 `_should_retry`）才沿用原逻辑标 reconciled。

## 3. 修改文件

| 文件 | 修改 |
|---|---|
| `src/agent/services/task_service.py` | F1 原子 `finish_run` + 审计参数；`_release_agent_slot(count)`；F3 `cancel_open_runs` 条件更新/按量归还/提交后回调；`_recover_agents_task` 条件更新 + 按量归还并返回计数；`recover_interrupted(on_slot_released=...)` |
| `src/agent/services/dispatcher.py` | F2 先切所有权 + 审计容错；F4 启动阶段补偿；F3 调用方传 `on_slot_released` |
| `src/agent/services/result_receipts.py` | F5 终态 run 的可重入重试决策与 `reconciled` 一致性边界 |
| `src/agent/api/main.py` | 启动对账传 `on_slot_released=agent_registry.note_run_finished` |
| `tests/unit_tests/test_phase3_runtime_invariants.py` | 新增 15 个确定性测试（F1–F5 + 联合回归） |
| `docs/reports/PHASE3_RUNTIME_INVARIANTS_FIX.md` | 本报告 |

未修改：`main`、Phase 3 原分支、既有测试断言、测试超时、任何 sleep。

## 4. 新增测试（全部真实 SQLite WAL + 独立 AgentRegistry + FakeAdapter）

| 测试 | 覆盖 |
|---|---|
| `test_f1_concurrent_finish_run_releases_slot_once` | 两个独立 Session + `_ReadGate` 确定性竞态同时 finish 同一 run：仅一个完成转换；DB 名额减一次；回调恰好一次；终态审计一条 |
| `test_f1_repeated_finish_does_not_overwrite_or_double_release` | 重复 finish：终态不覆盖、名额/审计/回调不重复 |
| `test_f3_cancel_open_runs_releases_each_run_and_syncs_memory` | 同一 Agent 两个 run 被取消：名额减 2、内存同步 2；重复取消返回 0 不再归还 |
| `test_f3_recover_interrupted_releases_all_runs_and_syncs_memory` | 启动对账收尾 2 个 open run：DB/内存归零；重复对账不重复归还 |
| `test_f3_cancel_commit_failure_does_not_touch_memory` | commit 失败：内存不提前变化；重试成功后正确归还 |
| `test_f2_retry_audit_failure_keeps_new_run_ownership` | `_record_retry` 写库失败：entry 切到新 run、任务按新 run 完成、无孤儿 run、告警日志含完整栈 |
| `test_f4_start_active_run_failure_compensates_run` | `_start_active_run` 异常：run 补偿为 failed、名额归还、任务 failed |
| `test_f4_degraded_add_log_failure_compensates_run` | `start_run` 后 `add_log`（降级日志）失败：同样补偿 |
| `test_f4_compensation_failure_leaves_run_for_reconciler` | 补偿本身失败：ERROR 日志不伪装成功，`_fail_task` 取消收尾回收 run 与名额 |
| `test_f5_decide_failure_keeps_receipt_recoverable_and_replays_once` | finish_run 成功后 decide 失败：回执不标 reconciled、预算未扣、无意图；恢复后补决策仅一条意图/只扣一次；重复对账不重复；Reconciler 接管后任务 succeeded |
| `test_joint_f1_f3_concurrent_finish_and_cancel` | F1 并发 finish + F3 取消另一 run：各归还一次，回调共 2 次，DB/内存一致 |
| `test_joint_f2_f4_launch_failure_and_retry_audit_failure` | F2 审计失败 + F4 启动失败：无 running/pending 孤儿 run，DB/内存一致 |
| `test_joint_f3_f4_cancel_after_launch_failure_keeps_counts` | F4 补偿后再取消：0 个 open run，不重复归还 |
| `test_joint_f5_repeated_reconciler_recovery` | F5 恢复 + 重复 Reconciler/对账：意图 1 条、`retry_count==1`、attempt `[1,2]` |
| `test_joint_all_invariants_after_mixed_failures` | F1+F3+F4 混合：结束时不变量全部成立 |

联合回归均断言 `Agent.active_runs == 实际活动 AgentRun 数量` 且 `AgentRegistry.active_runs == 数据库名额`（`_assert_slot_invariants`）。

## 5. 原始测试结果（最终代码，`UV_FROZEN=1 uv run ...`）

| 命令 | 退出码 | Passed | Failed | Skipped | Not Run | 原始摘要 |
|---|---:|---:|---:|---:|---:|---|
| `pytest tests/unit_tests/test_phase3_runtime_invariants.py -v` | 0 | 15 | 0 | 0 | 0 | `15 passed in 3.02s` |
| `pytest tests/unit_tests/ -q` | 0 | 559 | 0 | 0 | 0 | `559 passed in 57.31s` |
| `pytest tests/integration_tests/ -q` | 0 | 111 | 0 | 3 | 0 | `111 passed, 3 skipped in 22.62s` |
| `pytest tests -q` | 0 | 670 | 0 | 3 | 0 | `670 passed, 3 skipped in 78.63s` |
| `ruff check .` | 0 | 通过 | 0 | 0 | 0 | `All checks passed!` |
| `mypy --strict src/` | 0 | 通过 | 0 | 0 | 0 | `Success: no issues found in 111 source files` |
| `codespell --ignore-words=.codespellignore README.md src/` | 0 | 通过 | 0 | 0 | 0 | 无输出 |

3 个 skipped 均为既有条件跳过（PG 专项 ×1、真实 Agent 冒烟 ×2），未新增跳过、未删除测试、未改任何既有断言。日志：`~/.hermes/cache/scratch/phase3-invariants/final.log`。

修复前失败对照（临时 worktree 检出修复前 HEAD `37353fa`，复制本报告新增测试文件执行 `pytest tests/unit_tests/test_phase3_runtime_invariants.py -q`，日志 `~/.hermes/cache/scratch/phase3-invariants/prefix.log`）：**13 failed / 2 passed**。失败：`f1_concurrent...`、`f3_cancel_open_runs...`、`f3_recover_interrupted...`、`f3_cancel_commit_failure...`、`f2_retry_audit_failure...`、`f4_start_active_run_failure...`、`f4_degraded_add_log_failure...`、`f4_compensation_failure...`、`f5_decide_failure...` 及全部联合用例（`joint_f1_f3`/`joint_f2_f4`/`joint_f3_f4`/`joint_all`）；通过：`test_f1_repeated_finish_does_not_overwrite_or_double_release`（原实现对顺序重复调用本就安全）、`test_joint_f5_repeated_reconciler_recovery`（无 decide 故障注入，原路径本可成功）。修复后 15 passed。中途还发现并修复了审计摘要未携带新 `exit_code` 的回归（`test_b5_reliability.py::test_finish_run_writes_agent_run_audit_once`），已复验通过。

## 6. DB / registry / AgentRun 一致性证据

- F1：`gather` 两个 `finish_run` 后，`agent_a.active_runs == 0`、`registry._agents["agent_a"].active_runs == 0`、`on_slot_released` 调用列表 `["agent_a"]`、`agent_run` 审计计数 `== 1`、run 状态 `completed`；重复 finish 保持 `failed` 且不再变更。
- F3：取消 2 个 run 后 DB/内存均 `0`；重复取消返回 `0`；commit 失败时 DB=2、内存=2；对账收尾 2 个 run 后 DB/内存均 `0`。
- F4：启动失败后 run `failed`，DB/内存均 `0`；补偿失败时由 `_fail_task` 取消收尾为 `cancelled`，DB/内存均 `0`。
- F5：第一次对账 `reconciled_at IS NULL`、`reconcile_error` 非空、`tasks.retry_count == 0`、零条意图；恢复后 1 条 `pending` 意图、`retry_count == 1`、`attempt == 2`；最终任务 `succeeded`、意图 `done`、run attempt `[1,2]`、回执 `reconciled_at` 非空、DB/内存名额均 `0`。
- 所有联合用例结束时 `_assert_slot_invariants` 均通过：无名额泄漏、无重复扣减、无永久 `running` 孤儿 run。

## 7. 未解决问题

1. **未在此分支修复的既有风险**：F6（同 run 历史终态但无回执时新 result_id 冲突只查 receipts 表）、F7（被拒终态无 ACK → 执行端永久重发、无死信隔离）、F8（Outbox 积压云端不可观测、恢复失败日志缺 task_id/exc_info、`suppress(Exception)` 静默）、F9（`decide` 覆盖同子任务 active 意图、`_abort_retry_intent` 子任务粒度）仍存在，建议作为第二批 F6–F9。
2. `reconcile_receipt` 在 F5 第一次失败时由通用 `except` 写入 `reconcile_error`（消息为「恢复失败：…」而不是「重试决策失败（待重试）…」）；两者都能让回执保持未收尾并由下一轮补决策，但错误文案不区分决策失败来源。
3. 多实例时钟偏差下的租约比较仍用应用层 `utcnow()`（既有行为，未改）。

## 8. Not Run

| 项 | 状态 | 说明 |
|---|---|---|
| PostgreSQL 并发语义（两个真实 PG Session 的 `finish_run` 竞争、行锁/死锁/隔离级别） | **NOT RUN** | 本机无 PostgreSQL（`XIAOXIAO_PG_URL` 未配置）；SQLite `rowcount` + 条件 UPDATE 语义已在 SQLite WAL 验证，但 PG 的锁等待/死锁行为需在 PG 环境复验 |
| 真实 Mac 断网恢复 / 真实 `kill -9` 后恢复 | **NOT RUN** | 本次仍为状态级/故障注入模拟，未杀进程、未真断网 |
| 真实 Agent CLI / 真模型链路（`XIAOXIAO_REAL_AGENT=1`） | **NOT RUN** | 需联网与费用，默认 skip |
| 大规模 Outbox/Receipt 积压、清理策略、长时间运行资源增长 | **NOT RUN** | 无相关压测 |
| 真实多副本部署（多实例并发调度 + 共享 PG）下的名额/租约不变量 | **NOT RUN** | 单机 SQLite 无法覆盖 |

## 9. 最终 SHA

| 项 | 值 |
|---|---|
| 分支 | `fix/phase3-runtime-invariants-20261222` |
| 代码+测试提交 | `2a95890d5a5336c53058751f884e198ed97e8215` |
| 报告提交 | 见 `git log -1` / 推送后最终回复 |
| 基线 | `37353faa0581d77dfba927ef77937a4d40706506`（Phase 3 验收 HEAD），代码基线 `ec61e5dcee2f50917f7ee8575f628d0d911b4e72` |
| `main` | 未修改（保持 `dce76297ec15a963e943ee26598eb7d37e8e90ed`） |
| Phase 3 原分支 | 未修改（保持 `37353fa`） |
