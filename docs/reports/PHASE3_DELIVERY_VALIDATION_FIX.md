# Phase 3 第二批验收缺陷修复记录（D1–D3）

- 仓库：`shixiong-sun/myAgent`
- 修复分支：`fix/phase3-delivery-validation-findings-20261223`
- 修复基线：`45c4735429690e7115cd9ab8b2c8acf096524f25`
- 当前生产代码提交：`92d1209f86efb7a5f2d7e690589dc14595103f12`
- 验收来源：`test/phase3-result-delivery-integrity-20261223`，HEAD `0722b4ffa9b80c4928dce281ad4c59e57a8a52bf`
- 本次只修改生产代码；没有执行测试、Ruff、Mypy 或 Codespell。等待 Hermes 独立验证。
- 未修改 main、Phase 3 原分支、F1–F5 分支或 Hermes 测试分支；未合并、未 force push。

## D1：HostRunner 重复方法定义

文件：`src/agent/executor/host_runner.py`

删除第二组重复的 `reject_result` 和 `dead_letter_results` 定义，保留第一组实现。

预期：消除 Ruff F811 与 Mypy no-redef；不改变公开行为。

## D2：心跳指标异常终止

文件：`src/agent/executor/client.py`

心跳发送的 `result_outbox_stats` 改为调用现有的 `_safe_result_outbox_stats()`。

该 helper 在指标读取失败时记录完整异常栈并返回 `{"available": False}`，使指标系统故障不会抛出到 `_heartbeat_loop` 的顶层异常捕获并终止心跳协程。

## D3：SQLite 并发 decide 双意图 / 双扣预算

文件：`src/agent/services/retry_intents.py`

在 SQLite 数据库上，`RetryIntentService.decide()` 进入事务后、执行任何查询之前，执行：

`BEGIN IMMEDIATE`

原因：
- SQLite 不支持 PostgreSQL 式行级 `SELECT ... FOR UPDATE`。
- 原代码先查询 result_id、Subtask 和 active intents，再扣预算、插入意图。
- 两个 SQLite Session 可以同时读到「没有活动意图」，之后各自扣预算并提交不同 result_id 的意图。
- `BEGIN IMMEDIATE` 在读决策状态之前取得 SQLite RESERVED 写锁，使「检查活动意图 → 条件扣预算 → 插入意图 → commit」按写事务串行化。
- PostgreSQL 路径保持原有 Subtask `FOR UPDATE` 行锁逻辑，不发送 SQLite 专用语句。

SQLite busy timeout 已由数据库初始化配置为 30 秒；若仍出现锁等待超时，应作为真实失败报告，不能忽略。

## D4：既有测试断言回归（交由 Hermes）

D4 是测试断言需要跟随已确认的产品语义更新，不通过回退生产行为来迁就旧断言。

请 Hermes 在自己的测试分支处理：

1. `test_result_receipts.py:506`：旧测试假设冲突的迟到结果会建立并 reconcile Receipt。F6 新语义是与历史终态冲突的结果必须拒绝，不 ACK，不创建 Receipt。更新断言并验证拒绝响应。
2. `test_recovered_retry.py:724`：同样更新为历史终态冲突被拒绝、不产生 RetryIntent、不覆盖已有终态。
3. `test_result_outbox.py:648`：`stats()` 新增 `dead_letter_results` 指标，更新空 Outbox 的精确字典断言，并覆盖死信计数。

不要修改 `src/` 来恢复旧测试的错误假设。

## Hermes 必须验证

- D1：Ruff F811 清零，Mypy no-redef 清零。
- D2：模拟 `result_outbox_stats()` 抛异常，心跳仍持续发送，指标标记 unavailable；后续心跳仍继续。
- D3：SQLite 两个独立 Session、不同 result_id 并发 decide，20 次独立进程压力测试；每次最多一条活动意图，retry_count 只增加一次。
- D3：同 result_id 并发幂等；已有 launched 意图顺接；不同子任务并发不应被不必要地全局串行化。
- D3：PostgreSQL 原有 3 项专项继续通过，确认 SQLite 分支未改变 PG 路径。
- D4：三条既有测试更新后通过。
- F6–F9、F1–F5 所有专项与联合回归通过。
- 完整 unit、integration、全量 pytest、Ruff、Mypy strict、Codespell。
- 明确记录每项 Passed / Failed / Skipped / Not Run。

## 交付边界

Hermes 只更新自己的测试分支：
`test/phase3-result-delivery-integrity-20261223`

不要修改生产代码分支，不要合并 PR，不要修改 main。

当前修复分支的生产代码尚未通过 Hermes 复验，因此 D1–D3 当前状态均为「代码已修改，待验证」，不能提前标记 PASS。
