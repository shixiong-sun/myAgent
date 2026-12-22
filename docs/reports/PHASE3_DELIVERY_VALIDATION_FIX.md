# Phase 3 第二批验收缺陷修复记录（D1–D3）

- 仓库：`shixiong-sun/myAgent`
- 修复分支：`fix/phase3-delivery-validation-findings-20261223`
- 修复基线：`45c4735429690e7115cd9ab8b2c8acf096524f25`
- 生产代码修复提交：`92d1209f86efb7a5f2d7e690589dc14595103f12`
- 当前修复分支 HEAD：`8cd1018bc5d98940b82f571c47fe8bf3850711a4`
- 初始修复记录编写时，测试尚未执行；最终独立验收结果见本文末尾的「最终验收补充」。
- 本修复分支没有修改 `main`，也没有包含 Hermes 测试分支中的测试代码。

## D1：HostRunner 重复方法定义

文件：`src/agent/executor/host_runner.py`

删除第二组重复的 `reject_result` 和 `dead_letter_results` 定义，保留第一组实现。

## D2：心跳指标异常终止

文件：`src/agent/executor/client.py`

心跳发送的 `result_outbox_stats` 改为调用现有的 `_safe_result_outbox_stats()`。

该 helper 在指标读取失败时记录完整异常栈并返回 `{"available": false}`，使指标系统故障不会抛出到 `_heartbeat_loop` 的顶层异常捕获并终止心跳协程。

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

## D4：既有测试断言回归（测试分支处理）

D4 是测试断言需要跟随已确认的产品语义更新，不通过回退生产行为来迁就旧断言。

Hermes 在独立测试分支更新了：
1. `test_result_receipts.py`：历史终态冲突的迟到结果必须拒绝，不 ACK，不创建 Receipt。
2. `test_recovered_retry.py`：历史终态冲突被拒绝，不产生 RetryIntent，不覆盖已有终态。
3. `test_result_outbox.py`：更新 `dead_letter_results` 统计字段断言并覆盖死信计数。

这些测试断言更新没有进入本生产修复分支。

## 最终验收补充（2026-12-23）

Hermes 最终验收测试分支 HEAD：`edcaadb4e9cac459fa775786568cf9a7a815030a`。
被测生产代码 HEAD：`8cd1018bc5d98940b82f571c47fe8bf3850711a4`；Hermes 核对 `git diff HEAD -- src/` 为空，确认测试分支没有改动生产代码。

| 验收项 | 结果 | 证据 |
|---|---|---|
| D1 静态门禁 | PASS | Ruff 全绿；Mypy 111 files 无问题；F811=0、no-redef=0；未使用 ignore/排除规则掩盖 |
| D2 心跳指标异常 | PASS | 指标读取连续异常时仍发送心跳，状态为 unavailable；恢复后上报真实指标；反向基线无心跳 |
| D3 SQLite 并发 decide | PASS | 20 个独立进程 × 5 场景，20/20；每次 retry_count=1、意图 1 条；修复前反向测试复现双意图和双扣预算 |
| D3 PostgreSQL | PASS | PostgreSQL 专项 3 passed，原有 FOR UPDATE 路径无回归 |
| D4 既有测试 | PASS | 三条既有测试断言按新语义更新；两套代码基线上均 60 passed |
| F6–F9 | PASS | 63/63 |
| F1–F5 | PASS | 15/15 |
| Unit | PASS | 616 passed |
| Integration | PASS | 117 passed，4 skipped |
| Full suite | PASS | 733 passed，4 skipped |
| 静态检查 | PASS | Ruff、Mypy、Codespell 全绿 |

补充观察项（未修改生产代码）：
- 全量套件带 `XIAOXIAO_PG_URL` 时有 11 个无关集成用例失败；在基线 `0722b4f` 上同样失败，属于既有环境问题。PG 环境变量应只作用于 PostgreSQL 专项文件。
- `stats()["delivery_attempts"]` 只统计未死信行；`reject()` 后该值从 2 变 0，已在测试注释中说明。
- SQLite `BEGIN IMMEDIATE` 是数据库级写锁；不同子任务并发 7–65 ms 完成。另一连接持锁 400 ms 时，decide 等待约 446–592 ms 后完成，属于 SQLite 单写者语义。

## 尚未执行的真实环境验证

以下项目明确为 NOT RUN，不属于本次 PASS 范围：
- 真实 ECS/Mac 联网联调与断网重连；
- 真正的 `kill -9`；
- PostgreSQL dispatcher 全链路；
- 真实 CLI 冒烟；
- 跨进程同一时刻争抢同一子任务。

结论：D1–D4 及列明的自动化回归验收全部 PASS。该结论不代表上述真实环境项目已通过。
