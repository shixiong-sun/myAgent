# MyAgent Phase 3：云端重启后的 Agent 失败结果恢复重试 — 交付报告

- 分支：`feat/recovered-terminal-result-retry-20261222`（基线提交 `e48d8931bf858390885b36fd9ffd9067555cec84`，即 Phase 2 分支 `feat/agent-terminal-result-inbox-20261221` 的 HEAD）
- 工作目录：独立 worktree `/Users/sunchangpeng/myAgent-retry`（主克隆与 `main` 未改动）
- 目标：让云端重启后 `reconcile_receipt` 恢复出来的 Agent 终态结果，按**原有**重试策略继续执行，并保证重启 / 重复对账 / 并发调度不会重复扣预算、重复建 run 或重复派发。
- 语义边界：沿用 Phase 1/2 的 at-least-once + 稳定 `result_id` 去重；不声称 exactly-once。本次**没有新增第三方运行时依赖**。

---

## 1. 修改文件清单

| 文件 | 类型 | 修改原因 |
|---|---|---|
| `src/agent/db/models.py` | 修改 | 新增 `AgentRetryIntent`（表 `agent_retry_intents`）：`result_id` 唯一、`source_run_id`、`previous_agent_id`、计划 `attempt`、`reason`、`switchable`、`backoff_seconds`、`not_before`、`budget_remaining`、`status`（pending/launched/done/aborted）、`agent_id`、`served_capability`、`switched`、`new_run_id`、`error` 等。 |
| `migrations/versions/d0e1f2a3b4c5_agent_retry_intents.py` | 新增 | Alembic 迁移（`down_revision=c9d0e1f2a3b4`）：建表 + 索引（`result_id` 唯一），含 `downgrade`；只新增表，不动 Phase 1/2 的表与数据。 |
| `src/agent/services/retry_intents.py` | 新增 | 重试意图仓储与生命周期：`decide`（同一事务里条件扣减 `tasks.retry_count` + 写意图，`result_id` 幂等）、`mark_launched`（pending→launched 条件更新）、`mark_subtask_done`、`abort_for_task` / `abort_for_subtask`、`reap_terminal`、`pending_for_task/subtask`、`get_by_result`；状态变化时同步对应回执的 `reconciled_at / reconcile_error`。 |
| `src/agent/services/dispatcher.py` | 修改 | `settle_recovered_result` 改为返回 `RecoveredSettleOutcome`：`finish_run` 后复用 `_should_retry` + 任务/子任务状态闸 → `_decide_recovered_retry` 持久化意图（不收尾子任务），否则照旧 `_finalize_subtask`；新增 `_launch_retry_intent`（复用 `pick_agent`/`claim_slot`/`release_slot`/`build_adapter`/`start_run`，退避窗口、同 Agent/换人规则、名额回滚）、`_start_active_run`（实时/恢复共用执行协程+看门狗）、`_retry_backoff_seconds`（退避公式统一）、`_pending_intents_for_task` 等；`_orchestrate_loop` 处理退避等待、待执行意图不提前收口/汇总；`_settle_unrunnable` 跳过带意图子任务；`_finalize_subtask`/`cancel_task`/`_fail_task` 关闭或作废意图；`_record_retry` 增加恢复重试审计字段。 |
| `src/agent/services/result_receipts.py` | 修改 | `reconcile_receipt` 感知重试意图（意图活跃时回执保持未收尾；aborted/done 后标记并写 `reconcile_error`）；调用 `settle_recovered_result(..., result_id=...)` 并处理 `RecoveredSettleOutcome`；顺带修掉本文件 2 处既有 mypy 报错（`_expected_device` 的 Any 返回、`parse_terminal_payload` 变量类型）。 |
| `src/agent/services/task_reconciler.py` | 修改 | `run_once` 在回执恢复之后、任务扫描之前清理已终态任务的遗留意图（`reap_terminal`），其余顺序与租约/抢占逻辑不变。 |
| `src/agent/services/task_service.py` | 修改 | `requeue_interrupted` 在重排后把被中断的 `launched` 重试意图放回 `pending`（其 run 已被收成 failed，新 run 的 attempt 顺延；`completed` 的 run 不重跑），预算不重复扣减。 |
| `tests/unit_tests/test_recovered_retry.py` | 新增 | 25 个真实 SQLite（WAL）状态测试，覆盖 A–E 全部场景（见 §7/§8）。 |
| `tests/integration_tests/test_migrations.py` | 修改 | 断言 head 含 `agent_retry_intents`（列与唯一约束）、downgrade→upgrade 恢复；新增 Phase 3 迁移用例验证「保留 Phase 2 回执数据 + 意图表可回滚重来」。 |
| `docs/architecture-reuse/AGENT_TERMINAL_RESULT_OUTBOX.md` | 修改 | 标注 Phase 3 已实现，补「Phase 3: recovered result retry」设计节。 |
| `docs/architecture-reuse/SOURCE_INSPIRATION.md` | 修改 | 记录本轮 Temporal / Celery 可核对来源（MIT / BSD-3-Clause）、借鉴点与未采用边界。 |
| `docs/reports/RECOVERED_AGENT_RETRY_PHASE3.md` | 新增 | 本报告。 |

未修改：`main`、PR、其他分支、Phase 1 执行端 outbox、取消状态机、任务成功判定规则、现有 `_should_retry` 判定语义、现有测试断言（只补强迁移断言）。

---

## 2. 原有实时重试流程分析（`dispatcher._execute_run`）

1. `dispatch_orchestrated(task_id)` 原子抢占任务（`claim_for_dispatch`：`approved→running` + 租约），`_orchestrate_loop` 计算 ready/blocked 并 `_launch_subtask`。
2. `_launch_subtask`：`pick_agent(registry, capability)`（内部已 `claim_slot`）→ `build_adapter`（失败 `release_slot` + 子任务 failed）→ `pending→ready→assigned` → `next_attempt()` → `start_run(subtask, agent, attempt)`（`assigned→running` 条件 UPDATE + `agent_runs.idempotency_key = subtask_id:attempt` 唯一仲裁）→ 起 `_execute_run` 协程 + 看门狗，记录 `_ActiveRun`。
3. `_execute_run` 的 `while True` 循环：
   - `_build_agent_request`（任务/子任务/上游结果/权限交集 `derive_permissions`）→ `adapter.run(request, on_event)`（外面包 `asyncio.wait_for(agent.timeout + grace)`，超时/取消/异常都转成 `AgentResult`）；
   - `finish_run(entry.run_id, result)`：写 run 终态/输出/进度、合并 artifacts、**在同一事务里释放并发名额**、写 `execution_logs(kind=agent_run)` 审计；run 已是终态则不覆盖；
   - `_should_retry(result, attempt)`：`cancel_confirmed is False` 直接 False；`attempt > step_max_retries` False；`TIMEOUT` True；其它状态（含 `CANCELLED`、`COMPLETED`）False；`FAILED` 仅在错误文本命中 `_TRANSPORT_ERROR_MARKERS` 时 True；
   - `_task_retry_budget_available(task_id, settings)`：对 `tasks.retry_count` 做条件 UPDATE（`retry_count < task_max_retries`）原子自增，`rowcount==1` 才算有预算；预算跨子任务共享、持久化在 `tasks` 表；
   - 重新路由：`result.artifacts` 为空 → `pick_agent(..., exclude=used_agents)`（可换人，已 claim slot）；否则不换人，退而 `claim_slot(原 Agent)`，失败就停止重试（不超并发）；
   - 换人时 `build_adapter` 失败 → `release_slot` 后回退原 Agent（再 `claim_slot` 失败则停）；
   - `start_run(subtask_id, next_agent.id, attempt+1)`（此时子任务仍为 running，靠幂等键仲裁唯一）；
   - `retry_backoff_seconds = min(base * 2^(attempt-1), cap)` → `asyncio.sleep`；
   - `_record_retry`：`execution_logs(kind=agent_run)` + `subtask_retry` 事件（含是否切换 Agent、退避秒数）；更新 `entry`（run_id/agent/adapter/served_capability）进入下一轮；
   - 循环结束后 `_finalize_subtask`（交付验收 `blocking_delivery_failure_reason` / `suspicious_output_reason`、子任务状态机、事件）→ `_mark_receipt_reconciled`（把同 run 的持久化回执标成已收尾）。
4. `_orchestrate_loop` 等待活动协程，全部子任务收尾后 `_aggregate`（`running→aggregating→终态`，`notify_task_finished`）。

**Phase 2 的断点**：`reconcile_receipt` → `settle_recovered_result` 只做 `finish_run + _finalize_subtask`，从未调用 `_should_retry` / 预算 / 重新路由 / `start_run`，恢复出的可重试失败直接被 `_finalize_subtask` 判成 failed/timeout。

---

## 3. 新的恢复重试调用链

```
TaskReconciler.run_once()
  ├─ reconcile_pending_receipts(factory)                 # 顺序不变：回执先于任务
  │    └─ reconcile_receipt(result_id)
  │         ├─ 已有意图？活跃(pending/launched) → 返回（回执保持未收尾，不提前标已处理）
  │         │                 done/aborted      → mark_reconciled(error)
  │         ├─ broker 有等待者 / recently_settled → 跳过（仍由实时链路结算）
  │         ├─ run 不存在 / 已终态 → 不覆盖业务状态（保持 Phase 2 行为）
  │         └─ run open → dispatcher.settle_recovered_result(run_id, result, result_id=...)
  │               ├─ finish_run（状态/审计/名额释放，同一事务）
  │               ├─ 状态闸：task.status==running 且 subtask.status==running 且 _should_retry(result, attempt)
  │               │    └─ 成立 → _decide_recovered_retry
  │               │         └─ RetryIntentService.decide（同一事务）：
  │               │              条件 UPDATE tasks SET retry_count=retry_count+1
  │               │                  WHERE status='running' AND retry_count < task_max_retries
  │               │              + 关闭同子任务旧活跃意图 + INSERT agent_retry_intents(pending)
  │               │         → 返回 retry_intent_id；**不收尾子任务**，回执保持未收尾
  │               └─ 否则 → _finalize_subtask（交付验收 + 子任务状态机 + 事件）→ 回执标记已收尾
  ├─ RetryIntentService.reap_terminal()                  # 清理任务/子任务已终态的遗留意图
  └─ 任务扫描（租约过期 + 心跳陈旧）
       └─ _acquire_and_spawn(resume_running=True)
            ├─ 条件 UPDATE 抢租约（租约为空/过期 + 心跳陈旧）
            ├─ TaskService.requeue_interrupted：未完成子任务→pending；open run→failed；
            │    launched 意图（run 已被中断收尾）→ pending（new_run_id 清空，attempt 之后顺延）
            └─ dispatcher.spawn_orchestrated(task_id)
                 └─ dispatch_orchestrated → claim_for_dispatch(approved→running) → _orchestrate_loop
                      ├─ pending 意图退避窗口未到 → sleep(min(remaining, heartbeat_interval)) 后续租
                      ├─ _launch_subtask → 发现 pending 意图 → _launch_retry_intent
                      │    ├─ 状态闸：task running / subtask 可启动；否则作废意图
                      │    ├─ 退避窗口未到 → 保留 pending 返回
                      │    ├─ switchable（无 artifacts）→ pick_agent(exclude=原 Agent) [已 claim slot]
                      │    │   否则/无人可换 → claim_slot(原 Agent)
                      │    ├─ build_adapter（失败：release_slot；换人失败回退原 Agent；都失败保留意图）
                      │    ├─ pending→ready→assigned
                      │    ├─ attempt = max(next_attempt(), intent.attempt)
                      │    ├─ start_run(subtask, agent, attempt)   # idempotency_key 唯一仲裁
                      │    ├─ mark_launched：pending→launched（条件 UPDATE）+ 回执标已收尾
                      │    ├─ _record_retry（日志 + 事件：原 run/新 run/result_id/原/新 Agent/attempt/
                      │    │    失败原因/是否切换/退避/预算剩余）
                      │    └─ _start_active_run → _execute_run（此后与实时链路完全同一条重试循环）
                      ├─ 无可用 Agent/名额/设备离线 → 保留 pending 意图 → 循环 return（不判失败、不汇总、不聚合）
                      └─ 全部子任务收尾 → _complete_retry_intents → _aggregate → 终态
```

- 恢复出来的 run 进入 `_execute_run` 后，如果这一次又失败且仍可重试，由**同一实时循环**继续重试（不退化成第二套机制）。
- 取消（`cancel_task`）与兜底失败（`_fail_task`）会 `abort_for_task` 作废未完成意图；`_finalize_subtask` 收尾时 `mark_subtask_done`（pending→aborted / launched→done）。

---

## 4. 数据库持久化与幂等设计

### 4.1 `agent_retry_intents`

| 列 | 说明 |
|---|---|
| `id` | `rtry_xxx` 主键 |
| `task_id` / `subtask_id` | 归属（索引） |
| `result_id` | **唯一索引**：一条终态回执最多一条重试意图（幂等决策边界） |
| `source_run_id` | 触发本次重试的原 run（索引） |
| `previous_agent_id` | 原 Agent（同 Agent/换人规则用） |
| `attempt` | 计划 attempt（原 attempt+1；实际建 run 时取 `max(next_attempt, 计划值)`） |
| `reason` / `switchable` | 失败原因 / 是否允许换 Agent（仅无 artifacts 为 True） |
| `backoff_seconds` / `not_before` | 由现有 `retry_backoff_*` 计算的退避与其绝对时刻（重启后仍生效） |
| `budget_remaining` | 扣预算后的任务级剩余次数（审计） |
| `status` | `pending` → `launched` → `done` / `aborted` |
| `agent_id` / `served_capability` / `switched` / `new_run_id` | 实际选中的 Agent、能力、是否切换、新建 run |
| `error` | 作废/中断原因（同时写入回执 `reconcile_error`） |
| `created_at/updated_at/launched_at/finished_at` | 时间戳 |

### 4.2 崩溃窗口对照（均已用真实 SQLite 状态测试覆盖，见 §9）

| 崩溃/故障点 | 预期 | 实现依据 |
|---|---|---|
| 回执已落库、业务未收尾就崩溃 | 对账轮恢复（Phase 2 行为） | `reconcile_pending_receipts` |
| 决策已定、意图写入前 / 扣预算后崩溃 | 预算与意图在**同一事务**提交，要么都有要么都没有 | `RetryIntentService.decide` 单事务 |
| 意图已落库、尚未派发就崩溃（D1） | 新进程 `run_once` 重新发现 pending 意图并启动；预算不重复扣 | `result_id` 唯一 + 条件预算 UPDATE；测试 `test_intent_persisted_then_crash_can_resume` |
| 新 run 已创建、Agent 未下发就崩溃（D2） | `requeue_interrupted` 收尾未下发 run（failed）并把意图放回 pending；新调度以顺延 attempt 建新 run 并只派发一次 | `_reopen_interrupted_retry_intents`；测试 `test_crash_after_new_run_created_before_dispatch_resumes_without_duplicate` |
| Agent 已下发后云端重启（D3） | 未完成 run 被收尾、意图重派一次；只有一次真实适配器执行 | 同上；测试 `test_crash_after_dispatch_restart_relaunches_once` |
| 重复执行同一回执恢复（D4） | 不重复建意图/扣预算/建 run/派发 | `reconcile_receipt` 意图分支 + `decide` 幂等；测试 `test_repeated_reconcile_is_idempotent_after_success` |
| 两个恢复扫描并发（D5） | 一条意图、一次派发；两个轮询器只有一个抢到任务租约 | 条件 UPDATE 租约 + 意图 pending→launched 条件更新 + `idempotency_key`；测试 `test_two_concurrent_recovery_scans_create_one_run` |
| 设备离线 / 无 Agent 期间持续扫描（D6） | 意图 pending、回执未收尾、预算不重复扣；设备上线后能继续 | 循环不判失败不汇总；测试 `test_offline_agent_keeps_retry_recoverable_across_scans` |
| 成功后再次扫描（D7） | 无待处理回执、无新 run、无新派发 | 测试同 D4 尾部断言 |
| 任务取消 / 已终态 | 作废意图（aborted）、写回执 `reconcile_error`、不启动 Agent | `cancel_task` / `reap_terminal`；两个专门测试 |

### 4.3 迁移

- 新 revision `d0e1f2a3b4c5`，`down_revision = c9d0e1f2a3b4`（Phase 2 head），单链、无分叉。
- `upgrade` 只 `create_table` + 索引；`downgrade` 只 drop 索引与表；**不触碰** `agent_result_receipts`、`agent_runs.device_id`、执行端 outbox 表。
- 真实 alembic 子进程验证：head 结构断言、`downgrade d7e8f9a0b1c2`→`upgrade head`、以及「Phase 2 head → 插入回执数据 → upgrade head → downgrade -1 → upgrade head：回执数据保留、意图表可重建」。
- 沿用项目约定：新表由 Alembic 迁移与 `Base.metadata.create_all`（测试/新库）共同覆盖；无新增列，因此不需要 `_SQLITE_ADDED_COLUMNS` 兜底。
- 兼容性说明：迁移只新增表，SQLite 老库可直接 `upgrade head`；未实测 PostgreSQL 实例（见 §9）。

---

## 5. 重试条件与安全约束

严格复用（未放宽、未另写一套）：

- `_should_retry(result, attempt)` 原样复用：`cancel_confirmed is False` → 禁止；`attempt > step_max_retries` → 禁止；`TIMEOUT` → 允许；`CANCELLED` / `COMPLETED` → 禁止；`FAILED` 仅传输类错误（`_TRANSPORT_ERROR_MARKERS`）→ 允许。
- 任务级预算仍是 `tasks.retry_count` 同一列、同一上限 `task_max_retries`；恢复与实时重试共享预算；扣减放在意图创建同一事务的条件 UPDATE 中，状态不对或到顶则 `rowcount=0`（不扣不建意图）。
- 退避仍由 `retry_backoff_base_seconds` / `retry_backoff_max_seconds` 计算 `min(base*2^(attempt-1), cap)`（实时与恢复共用 `_retry_backoff_seconds`），并持久化成 `not_before`，重启后不会提前启动。
- Agent 选择：无 artifacts → `pick_agent(exclude={原 Agent})` 允许换人；有 artifacts → 只允许原 Agent；无可用 Agent/名额或适配器构造失败 → 保留 pending 意图（不伪造成功），构造失败必定 `release_slot` 回退/归还名额。
- 状态机闸门（恢复入口 `settle_recovered_result` 与启动入口 `_launch_retry_intent` 双重检查）：任务非 `running`、子任务非 `running`/非可启动态、子任务已收尾 → 不重试/作废意图；不覆盖 `timeout`/`cancelled` 状态；不绕过 `_finalize_subtask` 的交付验收；仍走 `TaskService.finish_run` / `transition_subtask` / `_aggregate`；不因为 receipt 已 ACK 或 exit_code=0 跳过验收。
- 幂等：`agent_retry_intents.result_id` 唯一；`agent_runs.idempotency_key(subtask_id:attempt)` 唯一；意图 `pending→launched` 条件更新；任务租约 + `claim_for_dispatch` 保证只有一个调度协程推进；意图启动失败时若条件更新输给另一路径，会立即 `finish_run` 收尾自己多建的 run 并释放名额。
- 回执状态：意图 `pending` 期间回执保持未收尾；`launched`（新 run 已产生）/`done`/`aborted` 时才标 `reconciled_at`，`aborted` 会写 `reconcile_error`。
- 其他细节：`_launch_subtask` 未改动实时路径的选人/降级/事件语义；`_orchestrate_loop` 对带 pending 意图的子任务不判 blocked、不 `_settle_unrunnable`、不提前汇总；取消/兜底会作废意图；`requeue_interrupted` 不重跑 `completed` 的 run（保持原测试语义）。
- 顺带修正 `result_receipts.py` 两处既有 mypy 报错（纯类型修复，行为不变），使 `mypy --strict src/` 归零。

---

## 6. 开源项目借鉴

> 2026-12-22 通过 `gh api repos/<owner>/<repo>/contents/...` 取回 main 分支源码核对（记录在 `~/.hermes/cache/scratch/oss/`），未整段复制任何第三方代码，未引入依赖。

| 项目 | 模块 / 机制 | 借鉴了什么 | 怎么落到 myAgent | 未采用 | 许可证 |
|---|---|---|---|---|---|
| Temporal（`temporalio/temporal` + `temporalio/sdk-python`） | 服务器 README（durable execution platform：以 resilient 方式执行 Workflow，自动处理间歇失败并重试）；SDK `temporalio/common.py` 的 `RetryPolicy`：`initial_interval`（默认 1s）、`backoff_coefficient`（2.0）、`maximum_interval`（默认 `initial*100`）、`maximum_attempts`（0=不限）、`non_retryable_error_types` | 重试策略是持久化状态的一部分；指数退避与上限、最大尝试次数、不可重试错误类型显式区分 | myAgent 已有 `_should_retry` 的「业务失败不重试」与 `_retry_backoff_*` settings；本轮补的是把**决策本身**持久化（`agent_retry_intents`），退避写成 `not_before`，重启后仍生效 | 不引入 Temporal 整套 durable execution 引擎（事件溯源历史 + 确定性重放 + 服务端定时器 + worker 轮询），也不做步骤级重试 | MIT（server 与 sdk-python 均为 MIT，LICENSE 文件已核对） |
| Celery（`celery/celery`） | `celery/app/task.py` → `Task.retry()`（~L817 起）：`retries = request.retries + 1`；`countdown`/`eta` 延迟重投；超过 `max_retries` 抛 `MaxRetriesExceededError`；`signature_from_request(..., retries=retries, countdown=countdown, eta=eta).apply_async()` 重新入队；抛 `Retry` 标记「已重试」而非完成 | 重试是「带重试计数与延迟的重新调度」，计数器与延迟必须持久化，不能只存在内存循环里 | 重试决策落库后由既有调度入口（租约抢占 → `dispatch_orchestrated`）重新接管；`attempt` 递增 + `idempotency_key` 唯一 + 意图状态机（pending→launched→done/aborted）等价于「重试计数 + 延迟重新入队 + 终态标记」 | 不引入 Celery/Broker 体系，也不需要其任务签名机制 | BSD-3-Clause |

---

## 7. 每项测试实际执行命令

均在 worktree `/Users/sunchangpeng/myAgent-retry`，使用主克隆虚拟环境解释器 + `PYTHONPATH=src`（确保 import 指向本分支源码；`uv sync --offline` 已为 worktree 建 `.venv` 供迁移测试里的 `uv run alembic` 使用）。

| 命令 | 结果 |
|---|---|
| `PYTHONPATH=src ~/myAgent/.venv/bin/python -m pytest tests/unit_tests/test_result_outbox.py tests/unit_tests/test_result_receipts.py tests/unit_tests/test_orchestrated_dispatcher.py tests/unit_tests/test_task_reconciler.py tests/unit_tests/test_failure_recovery.py tests/unit_tests/test_recovered_retry.py tests/integration_tests/test_migrations.py -q -p no:cacheprovider` | **100 passed in 37.59s** |
| `PYTHONPATH=src ~/myAgent/.venv/bin/python -m pytest -q -p no:cacheprovider`（完整 `pytest tests`） | **645 passed, 3 skipped in 72.40s** |
| `PYTHONPATH=src ~/myAgent/.venv/bin/python -m pytest tests/unit_tests/test_recovered_retry.py -q`（`PYTHONHASHSEED=1..5` 连跑 5 次） | 每次 **25 passed**（6.26–6.49s） |
| `PYTHONPATH=src ~/myAgent/.venv/bin/python -m pytest tests/integration_tests/test_migrations.py -q -p no:cacheprovider` | **2 passed in 17.47s** |
| `~/myAgent/.venv/bin/ruff check .` | **All checks passed!** |
| `PYTHONPATH=src ~/myAgent/.venv/bin/python -m mypy --strict src/` | **Success: no issues found in 111 source files** |
| `uvx --offline codespell --ignore-words=.codespellignore src/ tests/ scripts/` | 退出码 0（无输出；codespell 2.4.3） |

新增测试文件 `tests/unit_tests/test_recovered_retry.py` 的 25 个用例（都走真实 SQLite 表状态变化，不是只 mock 私有函数）：

- A（2）：`test_recovered_timeout_retries_and_task_continues`（TIMEOUT→新 run→依赖子任务→succeeded，含 attempt 递增、旧 run 保留、审计日志/事件/预算断言）、`test_recovered_transport_failed_retries_with_same_agent_when_single`
- B（8）：`test_business_failure_is_not_retried_and_task_aggregates`、`test_cancelled_result_is_not_retried`、`test_cancel_unconfirmed_never_retries`、`test_attempt_beyond_limit_not_retried`、`test_task_retry_budget_exhausted_not_retried`、`test_cancelled_task_never_restarts_agent`、`test_terminal_run_not_overwritten_and_no_retry`、`test_subtask_finalized_by_other_path_never_retries`
- C（6）：`test_reroute_to_other_agent_when_original_unavailable`、`test_original_agent_reused_when_it_has_slot`、`test_no_slot_and_no_other_agent_keeps_intent_pending`、`test_artifacts_force_same_agent_and_never_switch`、`test_adapter_build_failure_releases_slot_and_keeps_intent`、`test_adapter_build_failure_on_reroute_falls_back_to_original_agent`
- D（8）：`test_intent_persisted_then_crash_can_resume`、`test_crash_after_new_run_created_before_dispatch_resumes_without_duplicate`、`test_crash_after_dispatch_restart_relaunches_once`、`test_repeated_reconcile_is_idempotent_after_success`、`test_two_concurrent_recovery_scans_create_one_run`、`test_offline_agent_keeps_retry_recoverable_across_scans`、`test_pending_retry_intent_is_aborted_when_task_cancelled`、`test_reconciler_reaps_intent_when_task_already_terminal`
- 退避（1）：`test_retry_backoff_comes_from_settings_and_is_persisted`

---

## 8. Passed / Failed / Skipped / Not Run

| 类别 | 数量 | 说明 |
|---|---|---|
| Passed | 645（完整套件）/ 100（定向回归）/ 25（本轮新增） | 见 §7 命令与耗时 |
| Failed | 0 | — |
| Skipped | 3 | 2 个 `test_real_agent_smoke.py`（需 `XIAOXIAO_REAL_AGENT=1`，会真花钱联网）；1 个 `test_hardening.py` PG 专项（需 `XIAOXIAO_PG_URL`）；均为既有跳过条件，与本轮无关 |
| Not Run | 真实 OS 级故障注入（`kill -9` 进程、真实断网、多实例 PostgreSQL 高并发）；真机 ECS/执行器端到端验收；`XIAOXIAO_REAL_AGENT=1` 真实 Agent 冒烟 | 见 §9 说明，未执行也未声称执行 |

门禁结果：`ruff check .` 通过、`mypy --strict src/` 0 error、`codespell` 0 issue、完整 pytest 0 failed。

---

## 9. 故障注入结果（如实说明）

**没有执行**：真实操作系统级故障注入——没有对进程执行真实 `kill -9`、没有真实拔网/断网、没有多实例 PostgreSQL 实测。下表全部是**进程内、状态级**模拟（直接构造数据库状态或注入异常），不能等同于真实 OS 故障测试。

| 场景 | 是否真实 OS 故障测试 | 测试方式 | 结果 |
|---|---|---|---|
| 恢复后 TIMEOUT 自动重试并真正派发新 run | 否（状态级） | 持久化回执 → 对账 → 新 `TaskReconciler` 实例 + FakeAdapter | Passed |
| 恢复后传输类 FAILED 自动重试 | 否（状态级） | 同上 | Passed |
| 业务失败 / CANCELLED / `stopped=false` / 超 attempt / 预算耗尽 | 否（状态级） | 持久化回执 + 状态闸 | Passed：均无意图、无新 run、无 Agent 调用 |
| 任务已取消 / run 已终态 / 子任务已收尾 | 否（状态级） | 预置终态后投递回执 | Passed：不覆盖状态、不重试 |
| 原 Agent 不可用 / 无名额 / 有 artifacts / 适配器构造失败 / 换人失败回退 | 否（状态级） | 注册表与 `build_adapter` 注入 + DB 名额状态 | Passed |
| 决策后崩溃（意图 pending 未派发） | 否（状态级） | 只落意图不调度，随后用新 reconciler 继续 | Passed：预算只扣 1 次，单意图，重启后跑通 |
| 新 run 已建、未下发即崩溃 | 否（状态级） | 手工构造 launched+run2 再走重启恢复 | Passed：run2 收尾 failed、attempt 顺延为 3、只派发一次 |
| 下发后云端重启 | 否（状态级） | 构造 run2（device_id 已写）+ launched | Passed：仅 1 次真实适配器执行 |
| 同回执重复恢复 / 成功后再次扫描 | 否（状态级） | 重复 `reconcile_pending_receipts` / `reconcile_receipt` / `run_once` | Passed：无新增 run/意图/预算扣减 |
| 两个恢复扫描并发 | 否（状态级） | `asyncio.gather` 两个 `reconcile_pending_receipts`、两个 `TaskReconciler.run_once`（同一 SQLite WAL 文件库） | Passed：1 意图、1 新 run、1 次派发、预算 1 |
| 设备离线期间持续扫描 | 否（状态级） | 注册表无 Agent，连续 3 轮恢复扫描 | Passed：意图 pending、回执未收尾、状态可恢复；上线后跑通 |
| 取消时作废待启动意图 / 对账清理已终态任务意图 | 否（状态级） | `cancel_task`、预置任务终态后 `run_once` | Passed |
| 退避窗口（配置 0.4s）重启后仍生效 | 否（状态级） | 校验意图 `backoff_seconds/not_before` 与调度耗时 | Passed（elapsed ≥ 0.35s，日志含「退避 0.4s」） |

---

## 10. 未解决问题（已知边界与后续）

1. **真实 OS 级故障与多实例 PostgreSQL 未实测**：本轮崩溃窗口是状态级模拟；真实 `kill -9` 云端进程、真实断网、双实例共用一个 PostgreSQL 的竞态仍未演练。逻辑上依赖的唯一约束/条件 UPDATE 在 SQLite 与 PG 语义一致，但未实测。
2. **崩溃前未下发的重试会多消耗 attempt 编号**：D2 场景下未下发的 run 被 `requeue_interrupted` 记为 failed，下一次重派 attempt 顺延（1 → 2(中断) → 3），而不是复用原 attempt。它不重复扣预算、也不会触发无限重试（预算与 `task_max_runtime_seconds` 限制），但 attempt 数字会比「无崩溃路径」多 1；未来可以在 run 上更精细地区分「已下发/未下发」以复用未下发 run。
3. **等待可用 Agent 期间任务保持 running**：无可用 Agent/名额时按规格保留 pending 意图并在租约过期后重试，任务会一直 running 直到设备上线、任务超时（`task_max_runtime_seconds`）或被取消；没有独立的「等待 Agent」状态与界面提示。
4. **对账轮即时性**：意图创建后要等任务租约过期且心跳陈旧，才由 `TaskReconciler` 重新入队（最坏约 `max(30, stale*2)` 秒）；规格允许「通过现有调度入口、不绕过租约」，因此没有在恢复回调里直接 spawn。
5. **`agent_retry_intents` 无清理/归档策略**（与 Phase 2 回执表同）；已 done/aborted 的行会保留用于审计，长期增长。
6. **恢复路径与实时路径的共享意图只覆盖「恢复出来的结果」**：实时 `_execute_run` 的重试仍在内存循环里完成（决策不写意图行），只共享 `_should_retry`/预算列/退避公式/审计方法；实时链路中途崩溃会由恢复轮询器按既有 `requeue_interrupted` 重排，而不是恢复那条内存重试。
7. **`_launch_retry_intent` 的并发保护依赖任务租约**：同一任务若被误配置成多副本同时持有租约（比如租约 TTL 设为 0 或时钟漂移），仍由 `idempotency_key` 与意图条件更新兜底防重复 run，但可能留下一条 failed 的空 run；多副本场景未实测。
8. **PG 专项测试需显式开启**（`XIAOXIAO_PG_URL`），本轮未开启。

---

## 11. Git 分支和提交 SHA

- 分支：`feat/recovered-terminal-result-retry-20261222`（基于 `e48d8931bf858390885b36fd9ffd9067555cec84`）
- 提交：
  1. `310f3a6` feat(db): add durable agent retry intents table
  2. `142b69b` feat(services): resume recovered terminal results through the live retry policy
  3. `e235c68` test: cover recovered retry, safety gates, reroute and crash idempotency
  4. `f99e457` docs: record recovered terminal result retry design and reuse notes
  5. 本报告提交（紧随 `f99e457`）
- 未修改 `main`、未开/合并 PR、未覆盖远端提交、未触碰其他分支与主克隆的未提交改动。

---

## 12. 推送状态

- 已推送到 `origin/feat/recovered-terminal-result-retry-20261222`（新建远端分支，未合并 PR，未改 `main`）。
- 推送后核对：`git ls-remote origin refs/heads/feat/recovered-terminal-result-retry-20261222` 与本分支 HEAD 一致。

---

## 验收标准对照

- [x] 云端重启后能恢复可重试失败（TIMEOUT / 传输类 FAILED 测试通过）
- [x] 恢复重试严格复用原有重试规则（`_should_retry` 原样复用 + 状态闸）
- [x] 重试预算不会因重启重置（`tasks.retry_count` 同列、只扣一次）
- [x] attempt 正确递增（`[1,2]`、崩溃顺延 `[1,2,3]`）
- [x] Agent 切换和并发名额规则正确（无 artifacts 换人 / 有 artifacts 同人 / 名额失败保意图 / 构造失败还名额）
- [x] 重试意图持久化（`agent_retry_intents` + Alembic 迁移）
- [x] 重复对账不会重复派发（重复恢复、并发扫描测试）
- [x] 再次崩溃后仍然可以恢复（决策后 / 建 run 后 / 下发后三个崩溃窗口测试）
- [x] 不可重试结果正常收尾（业务失败、取消、预算/attempt 超限、终态不覆盖）
- [x] 取消和超时安全约束不被破坏（取消作废意图、`stopped=false` 不重试、状态机未放宽）
- [x] 任务能够继续推进到最终状态（依赖子任务继续、任务 succeeded/failed 正确）
- [x] 新增测试全部实际执行（25 个新用例 + 迁移测试）
- [x] 相关回归测试通过（Phase 1/2 回执/outbox、dispatcher、reconciler、failure_recovery 全过）
- [x] 完整测试结果如实报告（645 passed / 0 failed / 3 skipped，含 Not Run 说明）
- [x] 推送到指定分支
- [x] 生成完整交付报告（本文件）
