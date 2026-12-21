# Agent 终态结果云端 Inbox — Phase 2 交付报告

- 分支：`feat/agent-terminal-result-inbox-20261221`（堆叠在 Phase 1 分支 `feat/agent-terminal-result-outbox-20261221` / `31660ee` 之上）
- 范围：云端持久化回执（Inbox）、`agent.result_ack` 发送端、回执提交后再结算 broker、云端重启后的回执恢复对账、run→设备归属落库、观测指标。
- 语义：at-least-once 投递 + 稳定 `result_id` 幂等去重；不声称网络层 exactly-once。云端回执 ACK 代表「云端已可靠持有结果并可恢复」，不代表任务验收成功。

---

## 1. 实际修改文件

| 文件 | 类型 | 修改原因 |
|---|---|---|
| `src/agent/db/models.py` | 修改 | 新增 `AgentResultReceipt`（表 `agent_result_receipts`：`result_id` 主键、`run_id` 唯一索引、`device_id`、`payload`、`duplicate_count`、`acked_at`、`reconciled_at`、`reconcile_error` 等）；`AgentRun` 增加可空 `device_id`（run 指派设备）。 |
| `migrations/versions/c9d0e1f2a3b4_agent_result_receipts.py` | 新增 | Alembic 迁移：建 `agent_result_receipts` 表与索引、给 `agent_runs` 加 `device_id`，可回滚。 |
| `src/agent/db/session.py` | 修改 | SQLite 旧库补列兜底：`agent_runs.device_id`。 |
| `src/agent/services/result_receipts.py` | 新增 | 云端回执服务 `ResultReceiptService`（设备校验、幂等/冲突判定、单事务落库、ACK 时间、恢复标记、统计）+ `reconcile_receipt` / `reconcile_pending_receipts`（恢复对账）。 |
| `src/agent/api/routes/ws.py` | 修改 | `agent.completed` / `agent.failed`：先写回执 → 回执提交后 `agent.result_ack` → 再结算 `AgentRunBroker` → 无等待者时立即尝试恢复；旧执行器无 `result_id` 时保留旧路径。 |
| `src/agent/agents/adapters/host.py` | 修改 | `HostAdapter.run` 下发 `agent.run` 前记录 `agent_runs.device_id`（best-effort）；`AgentRunBroker` 增加 `recently_settled` 防重复投递触发并发恢复。 |
| `src/agent/services/dispatcher.py` | 修改 | 新增 `settle_recovered_result`（恢复路径复用 `finish_run` + `_finalize_subtask` 同一业务收尾）；实时链路结束标记回执已收尾。 |
| `src/agent/services/task_reconciler.py` | 修改 | `run_once` 在扫描/重排队任务前先消费待恢复终态回执，避免 `requeue_interrupted` 把已完成 run 判失败。 |
| `src/agent/api/main.py` | 修改 | `/health` 的 `scheduler.result_receipts` 暴露回执观测指标。 |
| `src/agent/executor/result_outbox.py` | 修改 | 新增 `stats()`：待确认数、最老待确认年龄、累计发送尝试次数。 |
| `src/agent/executor/host_runner.py` | 修改 | 暴露 `result_outbox_stats()`。 |
| `tests/unit_tests/test_result_receipts.py` | 新增 | 13 个云端 Inbox / ACK / 幂等 / 恢复 / 端到端重发测试。 |
| `tests/unit_tests/test_result_outbox.py` | 修改 | 新增 `test_outbox_stats_exposes_pending_metrics`（执行端指标）。 |
| `docs/architecture-reuse/AGENT_TERMINAL_RESULT_OUTBOX.md` | 修改 | 标注 Phase 2 实现状态。 |
| `docs/architecture-reuse/SOURCE_INSPIRATION.md` | 修改 | 记录 Phase 2 借鉴来源与实现边界。 |
| `docs/reports/AGENT_TERMINAL_RESULT_INBOX_PHASE2.md` | 新增 | 本报告。 |

未修改：`main` 分支、任务取消状态机、调度/Agent 选择逻辑、任务成功判定规则、现有执行端取消/重试语义。

---

## 2. 实际实现功能

### 2.1 持久化回执（Inbox）

- 表 `agent_result_receipts`：`result_id` 主键（去重边界）、`run_id` 唯一索引（同一 run 只允许一个终态）、`task_id / subtask_id / agent_id`（从 `AgentRun` 补齐）、`device_id`（连接身份）、`status`、`message_type`、完整 `payload`、`received_at`、`duplicate_count`、`last_duplicate_at`、`acked_at`、`reconciled_at`、`reconcile_error`。
- `ResultReceiptService.accept_terminal_result` 在一个事务里完成查重 + 插入：
  - 新 `result_id`、run 无冲突 → 写入回执并 commit，提交成功才返回 accepted；
  - 同 `result_id` 同 payload → 幂等：`duplicate_count+1`、更新 `last_duplicate_at`，返回 accepted(duplicate)；
  - 同 `result_id` 不同 payload → 拒绝（不覆盖原回执，不 ACK）；
  - 同 `run_id` 不同 `result_id` → 拒绝（不 ACK）；
  - 唯一约束冲突（并发）→ 回滚后按已有记录重新判定。
- 设备校验顺序：broker 实时等待者 → 已有回执设备 → `agent_runs.device_id`。不符即拒绝（不建回执、不 ACK、不结算）。

### 2.2 ACK 与结算顺序

- 回执 commit 成功后才 `_send_result_ack` 发送 `agent.result_ack`（严格 `AgentResultAckPayload(result_id)`），并记录 `acked_at`；
- ACK 发送失败只记 warning（执行器会重发同一 `result_id`，重复投递会再次 ACK）；
- 回执提交后才调用 `agent_run_broker.resolve/fail` 结算实时等待者；
- 回执落库异常（如 DB 锁）→ 不 ACK、不结算、不建回执，执行器保留本地记录重试。

### 2.3 云端重启恢复

- 实时等待者不存在（云端重启 / 已超时收尾）时，保留回执（`reconciled_at IS NULL`）。
- `reconcile_receipt`：
  - broker 仍有等待者或刚在实时链路结算（`recently_settled`）→ 跳过，避免并发重复收尾；
  - 找不到 `AgentRun` → 保留待恢复并告警；
  - `AgentRun` 已是终态（如 timeout/cancelled）→ **不覆盖业务状态**，回执标成已审阅并写明 `reconcile_error`；
  - `AgentRun` 仍 pending/running → 用 `_result_from_payload` 还原 `AgentResult`（保持 `meta.status`、`meta.stopped=false` 等语义），走 `dispatcher.settle_recovered_result`：`TaskService.finish_run`（状态、审计、名额释放）+ `_finalize_subtask`（交付验收、子任务状态机、事件），成功后标记 `reconciled_at`。
- `TaskReconciler.run_once` 在扫描/重排任务**之前**先跑 `reconcile_pending_receipts`，避免 `requeue_interrupted` 先判死已完成 run；恢复失败只写 `reconcile_error`、保留 `reconciled_at` 为空以便下一轮重试。
- 实时链路正常完成后通过 `_mark_receipt_reconciled` 把回执标成已收尾。

### 2.4 设备归属

- `HostAdapter.run` 在下发 `agent.run` 前把 `device_id` 写入 `agent_runs.device_id`（best-effort，不阻断派活）。
- 云端重启后 broker 等待者消失，仍可凭 `agent_runs.device_id` 拒绝冒充设备的终态结果。

### 2.5 观测指标

- 云端 `/health` → `scheduler.result_receipts`：`total`、`duplicates`、`awaiting_reconciliation`、`reconciliation_failures`、`oldest_unreconciled_age_seconds`（取不到时 `{"available": false}`，不影响 /health）。
- 执行端 `HostRunner.result_outbox_stats()`：`pending_results`、`oldest_pending_age_seconds`、`delivery_attempts`。
- 日志包含 `result_id / run_id / task_id / device_id / status / 重复次数 / 原因`；不打印 execution output 等敏感内容。

---

## 3. 开源项目借鉴

承继 Phase 1 已核验来源（详见 `docs/architecture-reuse/SOURCE_INSPIRATION.md`），本轮**没有新增或复制第三方代码**：

1. **AWS Prescriptive Guidance — Transactional outbox pattern**
   https://docs.aws.amazon.com/prescriptive-guidance/latest/cloud-design-patterns/transactional-outbox.html
   （文档；无源码复制）。借鉴：消费端按已处理消息 ID 幂等去重；事务回滚不得通知/结算下游。
2. **effect-queue（MIT License）**
   https://github.com/jamarius-fortson/effect-queue （许可证核对自仓库 LICENSE）
   借鉴其 `inbox.py` 的「idempotent inbox：查找 + 处理 + 写 inbox 行」设计与「at-least-once + 幂等应用」的诚实边界声明。仅借鉴设计，未复制源码。
3. **myAgent 自身**：`AgentRunBroker` 一次性 Future 语义、`TaskService.finish_run` 审计/名额事务、`dispatcher._finalize_subtask` 交付验收与子任务状态机、`_result_from_payload` 的停止/超时语义。

---

## 4. 测试结果

执行环境：macOS 14.8.9，Python 3.12.12（`/Users/sunchangpeng/myAgent/.venv/bin/python`），pytest 9.0.3，工作树 `/Users/sunchangpeng/myAgent-outbox`，分支 `feat/agent-terminal-result-inbox-20261221`，`PYTHONPATH=src`。

### 4.1 新增云端测试（13 个）

命令：

```bash
PYTHONPATH=src /Users/sunchangpeng/myAgent/.venv/bin/python -m pytest \
  tests/unit_tests/test_result_receipts.py -q
```

结果：**Passed 13 / Failed 0 / Skipped 0**。

| 设计清单项 | 测试节点 | 结果 |
|---|---|---|
| 首次结果只建一条回执，提交后 ACK 并结算 broker | `test_first_result_creates_receipt_acks_and_settles_broker`、`test_failed_result_creates_receipt_and_fails_broker` | Passed |
| 同 ID 同 payload 幂等并再次 ACK | `test_duplicate_result_is_idempotent_and_acked_again` | Passed |
| 同 ID 冲突 payload 被拒绝且不 ACK | `test_same_result_id_conflicting_payload_rejected` | Passed |
| 同 run 冲突终态被拒绝 | `test_same_run_conflicting_terminal_result_rejected` | Passed |
| 回执提交失败不 ACK、不结算 broker | `test_commit_failure_sends_no_ack_and_does_not_settle_broker` | Passed |
| 来源设备不符被拒绝（实时等待者 / 重启后 `agent_runs.device_id`） | `test_result_from_wrong_device_rejected`、`test_wrong_device_rejected_without_broker_waiter_using_run_assignment` | Passed |
| 无 broker 等待者时回执可恢复并更新 run/subtask 一次 | `test_receipt_recoverable_when_broker_waiter_absent`、`test_pending_receipt_reconciler_applies_after_restart` | Passed |
| run 已终态不覆盖业务状态 | `test_recovery_does_not_override_terminal_run_state` | Passed |
| 恢复顺序先于任务重排 | `test_task_reconciler_applies_receipt_before_requeue` | Passed |
| 执行器 ACK 丢失重发同一 ID → 云端幂等并再次 ACK，最终删除 outbox | `test_executor_lost_ack_replay_is_deduped_by_cloud` | Passed |

### 4.2 执行端新增指标测试

`tests/unit_tests/test_result_outbox.py::test_outbox_stats_exposes_pending_metrics`：Passed。

### 4.3 完整测试套件

```bash
PYTHONPATH=src /Users/sunchangpeng/myAgent/.venv/bin/python -m pytest tests -q
```

最终结果：**Passed 619 / Failed 0 / Skipped 3 / Not Run 0**（`619 passed, 3 skipped in 56.79s`）。

Skipped（环境门控，非本轮引入）：`test_hardening.py:241`（未配 `XIAOXIAO_PG_URL`）、`test_real_agent_smoke.py:73/97`（未设 `XIAOXIAO_REAL_AGENT=1`）。

如实记录：其中一次完整套件运行时 `tests/integration_tests/test_full_loop.py::test_auto_approved_task_dispatch_is_idempotent` 出现过一次失败（`任务在 15s 内没有进入终态`，日志显示两个调度路径竞态「抢占失败」）；该测试单独运行通过（10 passed），随后两次完整套件运行均通过（619 passed）。判断为该集成测试既有的时序抖动，未修改该测试。

静态检查：

```bash
/Users/sunchangpeng/myAgent/.venv/bin/python -m ruff check src/agent tests/unit_tests/test_result_receipts.py \
  tests/unit_tests/test_result_outbox.py migrations/versions/c9d0e1f2a3b4_agent_result_receipts.py
```

结果：All checks passed。迁移链测试 `tests/integration_tests/test_migrations.py`（真实 `uv run alembic upgrade/downgrade/upgrade`）在完整套件中通过；测试运行 `uv run` 会临时改写 `uv.lock`，已还原未提交。

### 4.4 未运行的测试

- 真实 Mac 执行器 ↔ 真实云端 WebSocket 长时间断网/重连联调：**Not Run**（本轮用测试内假连接与 tmp SQLite 验证协议与状态机）。
- 真实进程 kill -9 / 掉电故障注入：**Not Run**（云端恢复用「无 broker 等待者 + 待恢复回执」模拟重启窗口）。
- 多副本并发投递压测：**Not Run**。

---

## 5. 故障模拟结果

| 故障场景 | 是否真实执行测试 | 测试方式 | 结果 |
|---|---|---|---|
| 回执事务提交失败 | 是（异常注入） | `accept_terminal_result` 抛 `OperationalError` | Passed：无 ACK、broker 不结算、无回执 |
| 回执提交后、ACK 前崩溃（ACK 丢失） | 是（端到端） | 执行器发送成功但忽略 ACK，`reset_inflight` 重发同一 `result_id` | Passed：云端 1 条回执、`duplicate_count=1`、两次 ACK，执行器收到最后一次 ACK 后删除本地记录 |
| 云端重启（broker 无等待者） | 是（逻辑级） | 不注册 broker，直接投递带 `result_id` 的结果；另测已落回执待对账 | Passed：回执落库 + ACK + 通过既有收尾路径更新 run/subtask |
| 回执 commit 后进程崩溃、业务未收尾 | 是（逻辑级） | 直接写回执后调用 `reconcile_pending_receipts` | Passed：恢复一次；再跑一轮不重复处理 |
| 重复投递 | 是 | 同 payload 多次投递 | Passed：不新增回执、审计只写 1 条、状态迁移不重复 |
| 冲突终态（同 ID 不同 payload / 同 run 不同 ID） | 是 | 直接投递 | Passed：拒绝、不 ACK、原回执不变 |
| 来源设备冒充 | 是 | 用 `mac_evil` 连接投递被指派给 `mac_1` 的 run | Passed：无回执、无 ACK、broker 不结算、业务不变（含重启后仅靠 `agent_runs.device_id` 的场景） |
| timeout/cancelled 后迟到完成 | 是 | run/subtask 预置 timeout 后投递 completed | Passed：业务状态保持 timeout，回执标记「未覆盖业务状态」 |
| 取消/超时且 `stopped=false` 禁止重试 | 已有测试 | `test_result_payload_maps_host_stop_confirmation`（既有） | Passed（既有回归通过，未被修改） |
| 恢复先于任务重排（防已完成子任务被重跑） | 是 | `TaskReconciler.run_once` 含待恢复回执 + 陈旧 running 任务 | Passed：子任务 completed 保留，任务回 approved 重排 |

---

## 6. Git 信息

- 分支：`feat/agent-terminal-result-inbox-20261221`（基于 Phase 1 分支 `feat/agent-terminal-result-outbox-20261221` 的 `31660ee`）
- 提交：
  1. `6e18adc` feat(db): add terminal result receipts and run device assignment
  2. `46af884` feat(cloud): persist agent terminal results in durable inbox
  3. `970ede0` feat(executor): expose terminal result outbox metrics
  4. `c7636f0` docs: record terminal result inbox design and reuse notes
  5. 本报告提交（紧随 `c7636f0`）
- 修改文件数量：核心代码/迁移/测试 12 个文件（修改 10、新增 2：`result_receipts.py`、迁移文件；另有 1 个新测试文件），文档 3 个（含本报告）。
- 推送状态：推送到 `origin/feat/agent-terminal-result-inbox-20261221`（新分支，未合并 PR，未改 `main`，未触碰主工作区其他未提交改动）。
- 工作方式：独立 worktree `/Users/sunchangpeng/myAgent-outbox`；Phase 1 分支保持原状（`31660ee`）。

---

## 7. 遗留问题

1. **恢复失败结果不进入内存重试循环**：`settle_recovered_result` 走 `finish_run + _finalize_subtask` 同一业务收尾，但不在 dispatcher 协程的 `while True` 重试循环里；恢复后的失败子任务不会自动重试（与实时链路「失败可重试」存在差异），需要后续把恢复接入重试预算/换 Agent 决策，或明确不重试策略。
2. **恢复不直接推进任务调度**：恢复只完成 run/subtask 收尾，任务后续（重排未完成子任务 / 汇总）依赖 `TaskReconciler` 的陈旧心跳轮询，最坏延迟一个 `task_reconcile_stale_seconds` 周期。
3. **旧执行器（无 `result_id`）绕过 Inbox**：为兼容旧客户端保留旧路径：不落回执、不发 ACK、无法去重；待所有执行器升级后应收紧或移除。
4. **回执无清理策略**：`agent_result_receipts` 目前完全不清理（未接入 execution_logs 的清理，符合「未处理回执不得清理」，但已收尾回执也没有保留期/归档），长期会增长；需要定义保留期与审计边界。
5. **设备归属写入是 best-effort**：`_remember_run_device` 失败（DB 不可用等）时 `agent_runs.device_id` 为空；若此时 broker 也无等待者，设备校验会退化为「无证据 → 告警后接受」，安全性弱于理想状态。
6. **即时恢复在 WS handler 内联执行**：无等待者时 `reconcile_receipt` 在 `_handle_message` 里直接 await（含 DB 写与状态机），极端慢库会延迟后续消息处理；后续可改为后台任务。
7. **未做真实跨进程/断网/多副本压测**（见 4.4）；回执冲突/并发依赖 SQLite/DB 唯一约束与回滚重查，PostgreSQL 下的高并发行为未实测。
8. **Phase 1 outbox 无容量上限/退避曲线**（Phase 1 报告遗留 4/5 仍未解决），本轮仅增加指标暴露。
