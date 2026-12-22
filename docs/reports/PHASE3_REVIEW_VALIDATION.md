# MyAgent Phase 3：最终联合验收报告（竞态修复整合后）

- 分支：`feat/recovered-terminal-result-retry-20261222`
- **最终验证对象 HEAD：`ec61e5dcee2f50917f7ee8575f628d0d911b4e72`**
  （验收开始时 `git ls-remote origin refs/heads/feat/recovered-terminal-result-retry-20261222` 返回同一 SHA；确认一致后才开始修改任何东西）
- 验收方式：独立 worktree `~/myAgent-phase3-final`（`git worktree add -B feat/recovered-terminal-result-retry-20261222 <sha>`）。
  **没有修改 `main`、没有合并 `main`、没有合并 PR、没有删除/跳过/降低任何既有测试断言、没有修改任何测试预期。**
- 历史说明：上一版报告验证的是 `249e0ce`。本报告**只以最终 HEAD `ec61e5d` 为验证对象**；此前轮次的结论（`fa42390 / 6fe2cca / 62809a5`）仅作为沿革，不再作为本次结果引用。
- 本次验收结论：**CONDITIONAL PASS（有条件通过）**。核心链路与竞态修复在 SQLite + 状态级模拟范围内通过；
  九模块静态审查记录 9 项风险（其中 F1/F2/F3/F5 为生产代码缺陷，需另立任务修复，本次按约束不改代码）；真实 PG / 断网 / kill -9 / 长稳压测均为 Not Run（§10）。
  50/50 竞态压力通过、7 个定向文件 110 passed、全量 655 passed / 3 skipped / 0 failed（连跑两次）、
  ruff / mypy / codespell 通过、SQLite 迁移链（Phase1→2→3→2→3）通过 → 核心链路达标（最终判定与条件见 §12.1，未完成真实环境项见 §10）。

---

## 1. 最终代码 SHA

| 项 | 值 |
|---|---|
| 验证对象 HEAD | `ec61e5dcee2f50917f7ee8575f628d0d911b4e72` |
| 本分支相对 `main`（`dce7629`）领先 | 200 个提交 |
| `main` 相对本分支领先 | 3 个提交（`dce7629`、`bac62f8`、`43e0a19`，只做兼容性审查，见 §11.7） |
| 本轮竞态修复相关提交 | `459e535` `fix(dispatcher): preserve active result waiters on duplicate dispatch`<br>`ec61e5d` `test(dispatcher): deterministically cover duplicate dispatch race` |
| 上一轮名额/双故障修复提交 | `62809a5` `fix(services): release agent slots and sync counters when recovering runs` |
| 验收结束时远端 SHA | `521333f0e82d947f902f6ff0d6c6ad83cfadd478`（本次只改文档：`521333f` 重写本报告，后续审查补充见 §12.5） |

---

## 2. 测试环境

| 项 | 值 |
|---|---|
| 机器 | MacBook Air M1，8 GB，macOS 14.8.9 |
| 工作树 | `~/myAgent-phase3-final`（独立 worktree，非主克隆） |
| Python | 3.12.12（该树自己的 `.venv`，`uv sync --all-extras --frozen` 生成） |
| 依赖自检 | `.venv/bin/python -c "import agent; print(agent.__file__)"` → `/Users/sunchangpeng/myAgent-phase3-final/src/agent/__init__.py`（确认 import 指向目标树，不是主克隆） |
| pytest | 9.0.3（anyio 4.14.2） |
| uv | 0.10.7 |
| 数据库 | **SQLite（aiosqlite）**；本机未配置 PostgreSQL（见 §10） |
| 执行纪律 | 验收期间没有并行跑其它重型任务；50 次压力测试每轮都是独立 pytest 进程、独立 `PYTHONHASHSEED`；用完即 `git status` 核对工作区干净 |

---

## 3. 所有执行命令

> 说明：任务书给的是 `uv run pytest ...`。在独立 worktree 里 `uv run` 会改写受版本控制的 `uv.lock`
> （本次实测出现过一次 ` M uv.lock`，已 `git checkout -- uv.lock` 还原），所以实际用**同一份 `.venv` 的解释器**
> 直接跑 pytest/alembic，参数与命令等价，且不产生无关 diff。静态检查同样用 `.venv/bin/python -m ruff|mypy`。

```bash
# 0) 建树与环境
git fetch origin --prune
git ls-remote origin refs/heads/feat/recovered-terminal-result-retry-20261222   # 核对 = ec61e5d
git worktree add -B feat/recovered-terminal-result-retry-20261222 ~/myAgent-phase3-final ec61e5d
cd ~/myAgent-phase3-final && UV_FROZEN=1 uv sync --all-extras --frozen
.venv/bin/python -c "import agent; print(agent.__file__)"

# 1) 竞态修复专项：50 次独立进程
#    每轮命令（由 harness 逐次 subprocess 启动，PYTHONHASHSEED=<第几轮>）：
.venv/bin/python -m pytest tests/integration_tests/test_full_loop.py::test_auto_approved_task_dispatch_is_idempotent -q -p no:cacheprovider
#    harness：~/.hermes/cache/scratch/phase3-final-artifacts/stress12.py 50

# 2) Phase 3 定向回归（逐个文件）
.venv/bin/python -m pytest tests/unit_tests/test_recovered_retry.py -q -p no:cacheprovider
.venv/bin/python -m pytest tests/unit_tests/test_result_receipts.py -q -p no:cacheprovider
.venv/bin/python -m pytest tests/unit_tests/test_orchestrated_dispatcher.py -q -p no:cacheprovider
.venv/bin/python -m pytest tests/unit_tests/test_task_reconciler.py -q -p no:cacheprovider
.venv/bin/python -m pytest tests/unit_tests/test_result_outbox.py -q -p no:cacheprovider
.venv/bin/python -m pytest tests/unit_tests/test_phase3_review_validation.py -q -p no:cacheprovider
.venv/bin/python -m pytest tests/integration_tests/test_full_loop.py -q -p no:cacheprovider

# 3) 完整测试（跑两次）
.venv/bin/python -m pytest tests -q -p no:cacheprovider
.venv/bin/python -m pytest tests -q -rs -p no:cacheprovider

# 4) 静态检查
.venv/bin/python -m ruff check .
.venv/bin/python -m mypy --strict src/
uv run codespell --ignore-words=.codespellignore README.md src/     # 未安装 codespell，见 §7
uvx codespell --ignore-words=.codespellignore README.md src/

# 5) 数据库迁移（真实 alembic CLI 子进程，SQLite 临时库）
.venv/bin/python -m alembic heads
.venv/bin/python ~/.hermes/cache/scratch/phase3-final-artifacts/mig_chain.py

# 6) 仓库外补充验证（不往 tests/ 塞临时文件）
PYTHONPATH=$PWD .venv/bin/python -m pytest ~/.hermes/cache/scratch/myAgent-val-artifacts/test_registry_poststate.py   -q -p tests.conftest -p tests.integration_tests.test_full_loop -p anyio -p no:cacheprovider
PYTHONPATH=$PWD .venv/bin/python -m pytest ~/.hermes/cache/scratch/phase3-final-artifacts/test_exception_ownership.py   -q -p tests.conftest -p tests.integration_tests.test_full_loop -p anyio -p no:cacheprovider

# 7) 反向验证（临时把生产文件退回竞态修复前基线，验证完立刻还原）
git checkout 2d0c7aa -- src/agent/services/dispatcher.py
python3 ~/.hermes/cache/scratch/phase3-final-artifacts/reverse.py ~/.hermes/cache/scratch/phase3-final-artifacts/reverse 6
git checkout HEAD -- src/agent/services/dispatcher.py && git diff --exit-code HEAD   # 还原干净

# 8) 链路幂等边界 15 个用例逐条 -v
.venv/bin/python -m pytest -v -p no:cacheprovider <15 个 node id>   # 见 §9

# 9) 稳定性复跑（定向文件再跑两遍，换 PYTHONHASHSEED）
PYTHONHASHSEED=41 .venv/bin/python -m pytest tests/unit_tests/test_phase3_review_validation.py tests/unit_tests/test_recovered_retry.py -q -p no:cacheprovider
PYTHONHASHSEED=42 .venv/bin/python -m pytest tests/unit_tests/test_phase3_review_validation.py tests/unit_tests/test_recovered_retry.py -q -p no:cacheprovider
```

---

## 4. 竞态修复专项：50 次独立 pytest 进程

对象：`tests/integration_tests/test_full_loop.py::test_auto_approved_task_dispatch_is_idempotent`

- 每轮都是**新的 pytest 子进程**（不是同一进程里循环调测试函数），`PYTHONHASHSEED=<轮次>`，`-p no:cacheprovider`。
- 每轮保存完整 stdout/stderr：`~/.hermes/cache/scratch/phase3-final-artifacts/stress/run-01.log … run-50.log`。
- 汇总（脚本读取 JSON 生成，不靠目测）：**Passed 50 / Failed 0 / Skipped 0 / Not Run 0**；退出码全为 0；
  单轮耗时 min 1.845s / max 3.319s / avg 2.210s；50 轮合计 110.5s。
- 50 轮里没有任何一轮接近 `_wait_terminal` 的 15s 超时（最长 3.319s，整轮进程耗时含解释器启动）。

### 4.1 逐次结果（退出码 / 耗时）

| 轮次 | exit_code | 耗时(s) | 结果 |
|---|---|---|---|
| 1 | 0 | 2.466 | PASSED |
| 2 | 0 | 2.550 | PASSED |
| 3 | 0 | 2.394 | PASSED |
| 4 | 0 | 2.361 | PASSED |
| 5 | 0 | 2.626 | PASSED |
| 6 | 0 | 2.204 | PASSED |
| 7 | 0 | 1.875 | PASSED |
| 8 | 0 | 1.906 | PASSED |
| 9 | 0 | 2.002 | PASSED |
| 10 | 0 | 1.909 | PASSED |
| 11 | 0 | 2.040 | PASSED |
| 12 | 0 | 1.908 | PASSED |
| 13 | 0 | 2.023 | PASSED |
| 14 | 0 | 1.912 | PASSED |
| 15 | 0 | 1.845 | PASSED |
| 16 | 0 | 1.898 | PASSED |
| 17 | 0 | 2.247 | PASSED |
| 18 | 0 | 2.096 | PASSED |
| 19 | 0 | 1.973 | PASSED |
| 20 | 0 | 2.198 | PASSED |
| 21 | 0 | 1.926 | PASSED |
| 22 | 0 | 1.976 | PASSED |
| 23 | 0 | 2.123 | PASSED |
| 24 | 0 | 3.319 | PASSED |
| 25 | 0 | 2.141 | PASSED |
| 26 | 0 | 2.609 | PASSED |
| 27 | 0 | 2.046 | PASSED |
| 28 | 0 | 1.898 | PASSED |
| 29 | 0 | 2.558 | PASSED |
| 30 | 0 | 1.893 | PASSED |
| 31 | 0 | 1.922 | PASSED |
| 32 | 0 | 2.410 | PASSED |
| 33 | 0 | 2.383 | PASSED |
| 34 | 0 | 1.973 | PASSED |
| 35 | 0 | 2.179 | PASSED |
| 36 | 0 | 2.549 | PASSED |
| 37 | 0 | 1.999 | PASSED |
| 38 | 0 | 2.889 | PASSED |
| 39 | 0 | 2.000 | PASSED |
| 40 | 0 | 1.957 | PASSED |
| 41 | 0 | 2.074 | PASSED |
| 42 | 0 | 2.286 | PASSED |
| 43 | 0 | 2.934 | PASSED |
| 44 | 0 | 2.104 | PASSED |
| 45 | 0 | 2.171 | PASSED |
| 46 | 0 | 1.940 | PASSED |
| 47 | 0 | 1.908 | PASSED |
| 48 | 0 | 2.471 | PASSED |
| 49 | 0 | 3.206 | PASSED |
| 50 | 0 | 2.228 | PASSED |

### 4.2 反向验证（证明这个用例真的能抓到这个竞态，不是空跑）

把 `src/agent/services/dispatcher.py` 临时退回竞态修复前基线 `2d0c7aa`（保留 `ec61e5d` 的测试），连跑 6 次：

| 轮次 | exit_code | 耗时(s) | 结果 |
|---|---|---|---|
| 1 | 1 | 18.993 | FAILED |
| 2 | 1 | 18.303 | FAILED |
| 3 | 1 | 17.502 | FAILED |
| 4 | 1 | 17.710 | FAILED |
| 5 | 1 | 17.981 | FAILED |
| 6 | 1 | 21.808 | FAILED |

**0 passed / 6 failed**（6/6 复现）。失败机制（`run-01.log` 原文）：

```
WARNING  agent.services.dispatcher:dispatcher.py:228 任务 task_846bdb03dfc04ed1 已在运行，忽略重复下发
WARNING  agent.services.registry:registry.py:183 收到无人等待的结果：task_846bdb03dfc04ed1:1（可能已超时）
AssertionError: 任务 task_846bdb03dfc04ed1 在 15.0s 内没有进入终态，最后状态：running
```

即：修复前，重复入口识别出 RUNNING 退出时仍执行 `finally: registry.clear_task(task_id)`，把真正执行者持有的
结果等待器清掉 → 执行器回结果时变成「收到无人等待的结果」→ 任务永久停在 running。
修复后 `finally` 只在 `claimed_dispatch=True`（真正抢到数据库调度权的调用者）时清理。

### 4.3 任务书要求的各项验证点

| 验证点 | 结果 | 证据 |
|---|---|---|
| 重复 dispatch 不会清除真正执行者的 Future | PASSED | 50/50 通过；反向 6/6 复现；`dispatcher.py` 中 `claimed_dispatch` 门控 |
| 真正执行者能收到 Agent 返回结果 | PASSED | 用例断言 `final["status"] == "succeeded"` |
| 两个步骤各执行一次 | PASSED | `len(execute_messages) == 2` |
| 不出现重复下发 | PASSED | 同上（`task.execute` 消息恰好 2 条） |
| 不出现重复 AgentRun | PASSED | 仓库外 poststate 用例（§4.4）断言 AgentRun/步骤计数；agents 模式下 `test_orchestrated_dispatcher.py` 23 passed |
| 任务最终进入 succeeded | PASSED | `final["status"] == "succeeded"` |
| 正常结束后 registry 不残留 | PASSED | poststate 用例：`registry._futures` 中该任务前缀为空 |
| 异常退出只清理当前调用者拥有的资源 | PASSED | 仓库外 `test_exception_ownership.py`：owner 异常退出只清本任务前缀，另一任务的等待器保留 |

### 4.4 仓库外 post-state 与异常归属验证

```text
$ PYTHONPATH=$PWD .venv/bin/python -m pytest ~/.hermes/cache/scratch/myAgent-val-artifacts/test_registry_poststate.py -q ...
2 passed in 1.95s        # registry 无残留 + 步骤/行数无重复
$ PYTHONPATH=$PWD .venv/bin/python -m pytest ~/.hermes/cache/scratch/phase3-final-artifacts/test_exception_ownership.py -q ...
1 passed in 2.84s        # owner 异常退出：任务 failed、只清自己 task_id 前缀、其它任务等待器完好
```

---

## 5. Phase 3 定向回归（A–E）

| 文件 | Passed | Failed | Skipped | Not Run | 耗时 |
|---|---|---|---|---|---|
| `tests/unit_tests/test_recovered_retry.py` | 28 | 0 | 0 | 0 | 9.90s |
| `tests/unit_tests/test_result_receipts.py` | 13 | 0 | 0 | 0 | 2.17s |
| `tests/unit_tests/test_orchestrated_dispatcher.py` | 23 | 0 | 0 | 0 | 8.08s |
| `tests/unit_tests/test_task_reconciler.py` | 10 | 0 | 0 | 0 | 1.32s |
| `tests/unit_tests/test_result_outbox.py` | 19 | 0 | 0 | 0 | 1.04s |
| `tests/unit_tests/test_phase3_review_validation.py` | 7 | 0 | 0 | 0 | 16.69s |
| `tests/integration_tests/test_full_loop.py` | 10 | 0 | 0 | 0 | 2.34s |

合计 **110 passed / 0 failed / 0 skipped / 0 not run**。
稳定性复跑：`test_phase3_review_validation.py` + `test_recovered_retry.py` 换 `PYTHONHASHSEED` 再跑 2 次，两次均 35 passed（24.33s / 24.60s）。

### 5.1 场景 A：退避与调度隔离（PASSED）

| 要求 | 用例 | 结果 |
|---|---|---|
| 子任务 A 有 10 秒退避时，子任务 B 不被阻塞 | `test_phase3_review_validation.py::test_a_backoff_does_not_block_independent_ready_subtask`（退避 10s） | PASSED |
| 同一场景（提交者自带，退避 0.4s） | `test_recovered_retry.py::test_future_retry_backoff_does_not_block_independent_ready_subtask` | PASSED |
| A 到期后正常重试 | 同上（A 的 run `attempt=2`，`started_at >= not_before`） | PASSED |
| 多个 Retry Intent 的不同到期时间互不阻塞 | `test_phase3_review_validation.py::test_c_multiple_intents_schedule_by_deadline`（2s / 4s 两个意图）、`test_recovered_retry.py::test_retry_intent_wait_uses_earliest_deadline` | PASSED |

### 5.2 场景 B：Retry Intent 数据库故障（PASSED）

故障注入是**真实 SQLAlchemy 异常**（AsyncSession 代理在 SQL 文本含 `agent_retry_intents` 时抛
`sqlalchemy.exc.OperationalError`）——**这是状态级模拟，不是真实 PostgreSQL 断网，也不是真实进程崩溃**。

| 要求 | 用例 | 结果 |
|---|---|---|
| 查询异常不能被当成空列表 | `test_b_retry_intent_store_outage_is_not_treated_as_empty`、`test_pending_retry_intent_query_failure_is_not_treated_as_empty` | PASSED |
| 不把 Task 错标 FAILED / 不把 Subtask 错标 BLOCKED | 同上 | PASSED |
| 不作废尚未处理的 pending 意图 | 同上 | PASSED |
| 启动路径查询故障也不影响 | `test_d_launch_path_intent_query_outage_does_not_fail_task` | PASSED |
| 数据库恢复后重新接管（租约过期后） | `test_b…`、`test_e…` 恢复段 | PASSED |

### 5.3 场景 C：`mark_launched` 故障（PASSED）

| 要求 | 用例 | 结果 |
|---|---|---|
| 新 Run 已建、`mark_launched` 写失败时不提前执行 Agent | `test_f_mark_launched_write_failure_keeps_task_and_no_duplicate_run`（适配器 0 次调用） | PASSED |
| 不重复扣任务预算 | 同上（`retry_count == 1`） | PASSED |
| 失败的 Run 得到正确收尾 | 同上（run 序列 `[timeout, failed, completed]`，3 个唯一 `idempotency_key`） | PASSED |
| Agent 数据库名额与内存计数一致 | 同上（`active_runs == 0`）；`test_adapter_build_failure_releases_slot_and_keeps_intent` | PASSED |

### 5.4 场景 D：双故障（`mark_launched` 失败 + `finish_run` 失败）（PASSED）

用例：`test_phase3_review_validation.py::test_g_mark_launched_and_cleanup_failure_stays_consistent_and_recovers`

| 要求（恢复后） | 结果 | 证据（断言点） |
|---|---|---|
| 不重复派发 | PASSED | 适配器只真正执行 1 次；`task.execute`/run 序列 `[timeout, failed, completed]` |
| 不重复扣预算 | PASSED | `retry_count == 1` |
| 不永久占用 Agent 并发名额 | PASSED | 数据库名额与内存计数均回到 0 |
| 内存 `active_runs` 与数据库一致 | PASSED | 暂停期与恢复后两处都断言一致（1/1 → 0/0） |
| 最终任务正确结束 | PASSED | `task.status == "succeeded"`，意图 `done` |

### 5.5 场景 E：租约（PASSED）

用例：`test_phase3_review_validation.py::test_e_valid_lease_is_not_taken_over_by_another_instance`

| 要求 | 结果 |
|---|---|
| 有效租约不被另一实例提前抢占 | PASSED（`INSTANCE_ID=instance-b` 的 `TaskReconciler.run_once()` 返回 `[]`，`lease_owner` 仍为 `instance-a`） |
| 租约过期后能被另一实例接管 | PASSED（把租约拨到过期后 `run_once()` 返回 `[task_id]`，`lease_owner == "instance-b"`） |
| 接管后不产生重复执行 | PASSED（任务 `succeeded`、意图 `done`、`retry_count == 1`） |

---

## 6. 完整 pytest 结果

```text
# 第 1 次
$ .venv/bin/python -m pytest tests -q -p no:cacheprovider
655 passed, 3 skipped in 95.34s (0:01:35)

# 第 2 次（带 -rs 看跳过原因）
$ .venv/bin/python -m pytest tests -q -rs -p no:cacheprovider
SKIPPED [1] tests/integration_tests/test_hardening.py:241: 未提供 XIAOXIAO_PG_URL（PG 验证需显式开启）
SKIPPED [1] tests/integration_tests/test_real_agent_smoke.py:73: 设置 XIAOXIAO_REAL_AGENT=1 才跑真实 Agent（会真花钱、要联网）
SKIPPED [1] tests/integration_tests/test_real_agent_smoke.py:97: 设置 XIAOXIAO_REAL_AGENT=1 才跑真实 Agent（会真花钱、要联网）
655 passed, 3 skipped in 96.80s (0:01:36)
```

- **Passed 655 / Failed 0 / Skipped 3 / Not Run 0**（连跑两次结果一致）。
- skipped 是既有的条件跳过（PG 专项 ×1、真实 Agent 冒烟 ×2），**没有把 skipped 计为 passed**，也没有为了跑绿去跳过任何用例。
- 完整日志：`~/.hermes/cache/scratch/phase3-final-artifacts/full_tests.log`。
- 日志中未出现 `coroutine … was never awaited` / `Task exception was never retrieved` / `RuntimeWarning` 等-asyncio 告警。

### 6.1 任务书点名的旁路检查

| 检查项 | 结果 | 依据 |
|---|---|---|
| 是否引入新的 flaky 测试 | 未发现 | 目标用例 50/50；`test_phase3_review_validation.py` + `test_recovered_retry.py` 连跑 3 次均 35 passed；全量跑两次一致 |
| 未 await 的协程 | 未发现 | 全量日志无 `was never awaited` 告警；`ruff` 规则集为 `E/F/I/D/T201/UP`（不含 asyncio 专用规则，故此项以运行期告警为准） |
| 后台任务异常被吞掉 | 未发现「静默吞掉」 | `dispatch_orchestrated` 对 `RetryIntentStoreUnavailable` 与 `Exception` 都有显式分支；见 §11 观察 2（延迟日志，非吞状态） |
| Agent slot 泄漏 | 未发现 | `test_finish_run_releases_slot`、`test_adapter_build_failure_releases_slot_and_keeps_intent`、场景 C/D 的 active_runs 断言 + 内存/DB 同步断言全过 |
| 重复创建 AgentRun | 未发现 | `(subtask_id, attempt)` 幂等键唯一；场景 C/D 断言 attempt `[1,2,3]` 与 3 个唯一 key；`test_crash_after_new_run_created_before_dispatch_resumes_without_duplicate` PASSED |
| 吞掉数据库异常的代码路径 | 未发现新增 | 意图仓储异常统一抛 `RetryIntentStoreUnavailable`（`pending_for_subtask`、`_pending_intents_for_task`、`mark_launched` 三处均包住）；`src/agent/` 内无 `except Exception: pass` 形态（grep 0 命中） |

---

## 7. Ruff / Mypy / Codespell

| 检查 | 命令 | 结果 |
|---|---|---|
| Ruff | `.venv/bin/python -m ruff check .` | **PASSED** — `All checks passed!`（exit 0） |
| Mypy | `.venv/bin/python -m mypy --strict src/` | **PASSED** — `Success: no issues found in 111 source files`（exit 0） |
| Codespell（任务书命令，首次） | `uv run codespell --ignore-words=.codespellignore README.md src/` | **NOT RUN** — 本 worktree `.venv` 未安装 codespell（`No module named codespell`）；CI 里该步是 GitHub Action，不是 Python 依赖 |
| Codespell（任务书命令，安装后） | `UV_FROZEN=1 uv pip install "codespell==2.4.3"` 后再执行 `uv run codespell --ignore-words=.codespellignore README.md src/` | **PASSED** — 无输出，exit 0 |

---

## 8. 数据库迁移（**SQLite 验证，不是 PostgreSQL**）

- `.venv/bin/python -m alembic heads` → `d0e1f2a3b4c5 (head)`（唯一 head，无 Multiple heads）。
- 独立脚本 `~/.hermes/cache/scratch/phase3-final-artifacts/mig_chain.py` 在临时 SQLite 文件上**真实调用 alembic CLI 子进程**逐档执行：

```text
$ alembic upgrade b8c9d0e1f2a3 -> exit=0      # Phase 1 head（无 receipts、无 retry_intents）
phase1 head ok: tasks row seeded, receipts/retry absent
$ alembic upgrade c9d0e1f2a3b4 -> exit=0      # Phase 2
phase2 head ok: receipts table + device_id + unique(run_id), 2 rows seeded
$ alembic upgrade head -> exit=0              # Phase 3
unique(result_id) enforced: UNIQUE constraint failed: agent_retry_intents.result_id
phase3 head ok: retry table + unique(result_id), receipts/tasks preserved
$ alembic downgrade c9d0e1f2a3b4 -> exit=0    # Phase 3 -> Phase 2
phase2 downgrade ok: retry table dropped, receipts/phase2 data preserved
$ alembic upgrade head -> exit=0              # Phase 2 -> Phase 3 再来一次
re-upgrade ok: alembic_version=d0e1f2a3b4c5, intent insertable, receipts=2
MIGRATION CHAIN: PASSED (SQLite only)
```

| 验证点 | 结果 | 证据 |
|---|---|---|
| Phase 1 → 2 → 3 upgrade 链 | PASSED | 三次 `upgrade` 均 exit 0；Phase1 期写入的 `tasks` 行全程保留 |
| Phase 3 → Phase 2 downgrade | PASSED | `agent_retry_intents` 被删表，`agent_result_receipts` 的 2 行 Receipt 与 `agent_runs.device_id`、Phase1 的 `tasks` 行全部保留 |
| Phase 2 → Phase 3 再 upgrade | PASSED | 表结构重建、可再次插入意图、`alembic_version=d0e1f2a3b4c5` |
| 历史 Receipt 数据保留 | PASSED | 升级/降级/再升级后 `COUNT(*)=2` |
| Retry Intent 表结构正确 | PASSED | 表存在、列与迁移定义一致（模型 `AgentRetryIntent` 读写通过对应单测） |
| 唯一索引生效 | PASSED | 同 `result_id` 第二次插入被 SQLite 拒绝（`UNIQUE constraint failed: agent_retry_intents.result_id`） |
| downgrade 不误删 Phase 2 数据 | PASSED | 见上 |
| 既有迁移测试（全量里） | PASSED | `test_migrations.py::test_alembic_upgrade_downgrade_upgrade`、`::test_phase3_retry_intent_migration_preserves_phase2_data` |
| PostgreSQL 迁移 | **NOT RUN** | 本机未配置 `XIAOXIAO_PG_URL`，`test_hardening.py` 的 PG 专项被 skip |

---

## 9. Outbox → Inbox → Retry 完整链路与幂等边界

逐条 `-v` 执行 15 个既定用例：**15 passed in 2.75s**（日志 `~/.hermes/cache/scratch/phase3-final-artifacts/chain_checklist.log`）。

### 9.1 十项链路要求

| # | 要求 | 用例 | 结果 |
|---|---|---|---|
| 1 | 执行端先持久化终态结果再发送 | `test_result_outbox.py::test_terminal_persisted_before_send` | PASSED |
| 2 | 重复发送相同 `result_id` 云端幂等 | `test_result_receipts.py::test_duplicate_result_is_idempotent_and_acked_again` | PASSED |
| 3 | 云端先持久化 Receipt 再 ACK | `test_result_receipts.py::test_first_result_creates_receipt_acks_and_settles_broker`、`::test_commit_failure_sends_no_ack_and_does_not_settle_broker` | PASSED |
| 4 | ACK 丢失后执行端补传 | `test_result_outbox.py::test_ack_lost_allows_resend_with_same_result_id`、`test_result_receipts.py::test_executor_lost_ack_replay_is_deduped_by_cloud` | PASSED |
| 5 | 云端重启后重新处理未收尾 Receipt | `test_result_receipts.py::test_pending_receipt_reconciler_applies_after_restart`、`::test_task_reconciler_applies_receipt_before_requeue` | PASSED |
| 6 | 失败结果能创建持久化 Retry Intent | `test_recovered_retry.py::test_recovered_timeout_retries_and_task_continues`、`::test_recovered_transport_failed_retries_with_same_agent_when_single` | PASSED |
| 7 | 重启后恢复 pending 意图 | `test_recovered_retry.py::test_intent_persisted_then_crash_can_resume`、`::test_crash_after_new_run_created_before_dispatch_resumes_without_duplicate`、`::test_crash_after_dispatch_restart_relaunches_once` | PASSED |
| 8 | 已完成/已取消任务不重启 | `test_recovered_retry.py::test_cancelled_task_never_restarts_agent`、`::test_terminal_run_not_overwritten_and_no_retry`、`::test_reconciler_reaps_intent_when_task_already_terminal` | PASSED |
| 9 | 相同结果不重复扣 `retry_count` | `test_recovered_retry.py::test_repeated_reconcile_is_idempotent_after_success`、`::test_two_concurrent_recovery_scans_create_one_run` | PASSED |
| 10 | 不同结果不共用同一 Retry Intent | `test_phase3_review_validation.py::test_c_multiple_intents_schedule_by_deadline`（2 条独立意图）+ 迁移验证的 `unique(result_id)` 索引 | PASSED |

### 9.2 五个幂等边界

| 边界 | 用例 | 结果 |
|---|---|---|
| 同 `result_id` + 相同 payload | `test_result_receipts.py::test_duplicate_result_is_idempotent_and_acked_again` | PASSED |
| 同 `result_id` + 不同 payload | `test_result_receipts.py::test_same_result_id_conflicting_payload_rejected` | PASSED |
| 同 `run_id` + 不同 `result_id` | `test_result_receipts.py::test_same_run_conflicting_terminal_result_rejected` | PASSED |
| 已取消 Task 的延迟终态结果 | `test_recovered_retry.py::test_cancelled_task_never_restarts_agent`、`::test_cancelled_result_is_not_retried` | PASSED |
| 已完成 Subtask 的重复结果 | `test_recovered_retry.py::test_subtask_finalized_by_other_path_never_retries` | PASSED |

---

## 10. 未完成的真实环境验证（**NOT RUN**）

| 项 | 状态 | 原因 / 现在的替代证据 |
|---|---|---|
| PostgreSQL 迁移与多实例并发（`XIAOXIAO_PG_URL` 专项） | **NOT RUN** | 本机没有 PG 实例；全量里该用例被既有条件跳过。现在的迁移验证**只有 SQLite**，不能声称 PostgreSQL 已验证 |
| 真实 `kill -9` / 断电式崩溃 | **NOT RUN** | 现在用的是状态级模拟（人为拨租约时间、故障注入、模拟重启后新会话读库），没有真杀进程 |
| 真实网络断开 / 丢包（断网重连补传） | **NOT RUN** | 现在是 WS 发送失败/ACK 丢失的受控模拟（`FakeWebSocket`） |
| 真实执行器 + 真实 Agent CLI / 真模型链路（`XIAOXIAO_REAL_AGENT=1`） | **NOT RUN** | 需要联网与真花钱，默认 skip；本次没有开启 |
| Linux CI 实跑（ubuntu + Python 3.11/3.12） | **NOT RUN** | 只在 macOS 本地跑；CI 配置差异见 §11.7 |
| 大规模 Outbox / Receipt 积压与清理策略 | **NOT RUN** | 没有任何保留期/容量策略代码，也没有压测（§11.2）；仅单机小数据量功能测试 |
| 长时间运行下的资源与日志增长 | **NOT RUN** | 没有长稳/浸泡测试；执行日志表、receipts、retry intents、本地 outbox 均无清理 |

> 以上各项本次均无实际运行证据，只能标记 **Not Run**，不得写成通过。

---

## 11. 剩余风险与观察

### 11.1 模拟vs真实的边界（最重要）
恢复语义目前全部建立在「真实 SQLite + 真实 SQLAlchemy 异常注入 + 状态级崩溃点」上。
真实 PG 的锁等待/死锁/连接池失效、真实进程被 OOM/断电打断，行为可能不同（倾向：更慢、更容易出现半事务）。
合并前若需要 PG 结论，必须另找 PG 环境跑 `XIAOXIAO_PG_URL` 专项。

### 11.2 无清理策略
`agent_result_receipts`、`agent_retry_intents`、执行端 outbox 都**没有保留期/容量上限**；
长期跑会缓慢增长（与执行端日志 spool 同一类遗留）。

### 11.3 旧执行器绕过 Inbox
不带 `result_id` 的终态仍在走「直接结算 broker、不写回执不 ACK」的旧路径（保留是为了兼容与避免给既有无库单测加依赖）。
要收紧要等所有执行端升级完之后单独立项。

### 11.4 实时链路的内存重试不写意图
只有「恢复出来的结果」走 `agent_retry_intents` 持久化；实时 `_execute_run` 的内存重试不写意图行
（共享同一套 `_should_retry` / 预算 / 退避 / 审计，但重启后不可恢复）。

### 11.5 观察（既有代码，本次未修改、不属于 Phase 3 改动）
本地模式 `_attempt_step` 在下发失败时调用 `registry.fail_result(...)` 给一个**不会被 await** 的 future 设异常。
在 anyio 测试里会被报成 `Future exception was never retrieved`（本次写仓库外探针时实际撞到：
`ExceptionGroup: Multiple exceptions occurred in asynchronous callbacks … RuntimeError: 下发失败：simulated transport failure`）；
生产里只是事件循环 GC 时的一条日志，不影响任务状态（任务已被记为失败结果）。既有行为，未改。

### 11.6 观察（既有代码，本次未修改）
`spawn_orchestrated` 的 done callback 只做 `_background_tasks.discard` + `clear_inflight`，不消费任务异常；
`dispatch_orchestrated` 在进入 `try` 之前（`get_task` / `claim_for_dispatch` / `list_subtasks`）或 `_fail_task` 里抛错时，
异常不会立刻落日志，而是 GC 时由 asyncio 打一条 `Task exception was never retrieved`。状态不会因此被吞（任务仍停在
running，租约过期后由 reconciler 接管），但排障可见性偏弱。未改。

### 11.7 `main` 最近 3 个提交的兼容性审查（**未合并、未 cherry-pick**）

`main` 领先的 3 个提交：
`43e0a19 fix(p1): 工作目录丢弃「本机不存在的中文短语」`
`bac62f8 fix(android): harden mobile push startup and lifecycle`
`dce7629 fix(ci/android): harden spellcheck and foreground-service timeout (#4)`

**`src/agent/workflow/planner.py`**

| 审查点 | 结论 |
|---|---|
| 工作目录路径提取规则 | `main` 新增 `_CJK_RE` + `_accept_declared_working_directory()`：本机存在且是目录 → 保留；本机不存在 + 含中日韩字符 + **只有一段** → 丢弃；其余（多段 ASCII、或多段中文如 `/Users/张三/项目`）→ 保留交执行端。仍是 `declared` 语义（不 expanduser/resolve）。**但分支已在更底层实现等价护栏**：`src/agent/agents/safety.py:39-43`（全角标点集）+ `:144-153`（单段且整段无 ASCII 字母数字 → 拒），commit `662cafa`，并有回归用例；main 的函数额外用本机 `Path(...).is_dir()` 判定「本机存在」，属服务器视角，与分支「云端只查形状、不看执行机文件系统」语义相反。**建议：选择性引入（实际可暂缓），且不得带入 `requires_approval` 行** |
| 中文全角标点处理 | **本分支已经比 main 更完整**：分支 `_PATH_CANDIDATE_RE` 的排除集含 `（）【】《》〈〉「」『』“”‘’ … — ～` 等全角标点，main 的版本只有 `（）` 之外的少量中文标点。合并时必须**保留分支版本**，不能被 main 的旧正则覆盖 |
| `requires_approval` 是否仍强制 False | 本分支是：`planner.py:128` 与 `:407` 两处硬编码 `requires_approval=False`（注释「全局免审批：模型不能通过该字段暂停调度」）；**`main` 上没有这条改动**（`origin/main` 的 `planner.py:158` 是 `requires_approval=bool(item.get("requires_approval", False))`） |
| 是否会让模型重新控制审批 | **如果按 `main` 的 planner.py 整文件覆盖，会**。合并/解冲突时必须保留分支的 `requires_approval=False`，不能取 main 那行。本分支已有的 `test_model_requested_subtask_approval_is_ignored`、`test_legacy_approval_flag_does_not_pause_scheduler` 就是这条约束的门禁，当前 PASSED |

**CI 配置（是否选择性引入）**

| 项 | 来源 | 建议 |
|---|---|---|
| `env: NOTIFY_CHANNEL: log`（`unit-tests.yml` + `integration-tests.yml`，job 级） | `dce7629` | **建议引入**。Linux runner 没有 macOS 通知通道，默认值 `macos` 会让依赖通知的用例在 CI 上红；本地 macOS 测不出来（本次无法在本地验证 Linux 行为，属推断） |
| 新增 `push-digest` job（Kotlin + Flutter + `apps/mobile/scripts/verify_push_digest.sh`） | `dce7629` | **不建议单独引入**。该 job 依赖 `bac62f8` 带来的 `PushDigest.kt` / `push_digest.dart` / `verify_push_digest.sh`，本分支没有这些文件，单独带过来 job 必红；要带就等 android 提交一起合并 |
| `.codespellignore` 增补 `ClaimIn` / `ReportIn` | `dce7629` | 本分支**已与 main 完全一致**（`d3df146` 等价，`ClaimIn`/`ReportIn`/`selectin` 均在），无冲突、无需再引入 |
| 移动端 SHA-256 配置摘要、Dart/Kotlin 一致性脚本、推送生命周期 | `bac62f8` + `dce7629` | main 独有 `PushDigest.kt`、`lib/core/push_digest.dart`、`scripts/verify_push_digest.sh`（121 向量）、`test/push_lifecycle_test.dart`、`PushCoordinator` 状态机、resume 对账；分支**没有**这些文件（已 `ls` 核对），分支 `PushService.kt` 仅有 generation 守卫、无摘要与恢复对账。与 Phase 3 后端 Outbox/Receipt 无直接冲突，建议作为独立移动端 PR 移植并跑通跨语言脚本 |

### 11.7.1 三个提交逐项评估表（任务书格式）

| 提交 | 涉及功能 | 与 Phase 3 冲突 | 建议 |
|---|---|---|---|
| `43e0a19` | planner 丢弃本机不存在的中文短语（`_CJK_RE` + `_accept_declared_working_directory` + 5 测试）；同时把 `requires_approval` 改回读取模型字段 `bool(item.get(...))` | **有**：`requires_approval` 违反全局免审批；planner 正则与 `test_planner.py` 与分支已改动部分重叠；路径规则分支已在 `safety.py` 底层等价实现 | **选择性引入（可暂缓）**：只可取路径规则（收益有限）；`requires_approval` 行 **禁止带入**；保留分支全角标点正则 |
| `bac62f8` | Android/Flutter 推送启动与连接生命周期（Kotlin `generation` 世代、重复 start 主动 `disconnect()`、`isCurrent()` 守卫、`PushBridge` 返回真实 `started`） | **无**（只改 `PushService.kt`/`push.dart`/`main.dart`，与后端 Outbox/Receipt 无交集；但分支已各自改过这些文件， cherry-pick 需解冲突） | **暂缓**：与 `dce7629` 移动端部分一起按移动端线移植 |
| `dce7629` | CI `NOTIFY_CHANNEL: log`（unit+integration job env）、新增 `push-digest` job；`.codespellignore` 增 `ClaimIn`/`ReportIn`；移动端推送状态机 + `PushDigest.kt`/`push_digest.dart` SHA-256 摘要 + `verify_push_digest.sh` 121 向量 Dart/Kotlin 一致性 + Flutter 测试 | **部分有**：CI 文件与 ignore 无冲突（分支等价）；移动端 5 个文件（`PushService.kt`/`MainActivity.kt`/`push.dart`/`config.dart`/`settings_page.dart`/`main.dart`）分支已独立改造（`d1db321` SSE 生命周期、`096d0f6` 明文 HTTP 收口），**不能干净 cherry-pick** | **选择性引入**：CI 的 `NOTIFY_CHANNEL` env 可立即独立引入（纯增益）；`push-digest` job 必须与 Kotlin/Dart/脚本/测试整体手工移植；与 Phase 3 后端 Outbox/Receipt 无直接冲突 |

本次**没有合并、没有 cherry-pick、没有 rebase** 这三个提交；`main` 保持 `dce76297ec15a963e943ee26598eb7d37e8e90ed`。

---

### 11.8 Phase 3 九模块联合代码审查（静态 + 既有测试覆盖核对）

审查对象（最终 HEAD `ec61e5d`）：`src/agent/executor/result_outbox.py`、`src/agent/executor/host_runner.py`、`src/agent/api/routes/ws.py`、`src/agent/services/result_receipts.py`、`src/agent/services/retry_intents.py`、`src/agent/services/task_reconciler.py`、`src/agent/services/dispatcher.py`、`src/agent/services/task_service.py`、`src/agent/services/monitor.py`（附带 `agents/registry.py`、`schemas/messages.py`）。

#### 11.8.1 A. 结果可靠性

| 检查项 | 结论 | 依据 |
|---|---|---|
| Outbox 先持久化再发送 | 通过 | `host_runner.py:532-541` enqueue → `:573-578` send；落库失败 `:542-551` 放弃发送 |
| 同一 run 稳定 result_id | 通过 | `result_outbox.py:126-140` 按 `run_id` 复用/生成并写入 payload；表 `run_id NOT NULL UNIQUE`（`:51-52`） |
| ACK 严格匹配 result_id | 通过 | `executor/client.py:249-258` 校验 `AgentResultAckPayload`（`schemas/messages.py:190-193`）；删除 `DELETE ... WHERE result_id=?`（`result_outbox.py:243-252`） |
| 未 ACK 保留本地 | 通过 | `result_outbox.py:181-199` 仅按 `sent_at` 重发，无超时删除 |
| 云端先持久化再 ACK | 通过 | `ws.py:366-401` 先 `accept_terminal_result`（commit）再 `_send_result_ack`；失败不 ACK 不结算 |
| 重复消息幂等 | 通过 | `result_receipts.py:181-184` → `_handle_existing:273-331`；并发唯一冲突 `:225-247` |
| 冲突 payload 拒绝 | 通过（只写日志，见 F7） | `result_receipts.py:281-292` |
| 同一 run 不同终态拒绝 | 部分（见 F6） | `result_receipts.py:186-201` 只查 receipts 表 |

#### 11.8.2 B. 重试可靠性

| 检查项 | 结论 | 依据 |
|---|---|---|
| 重试预算原子扣减 | 通过 | `retry_intents.py:225-236` 单条条件 UPDATE + `rowcount==1`，与意图同事务提交 |
| retry_count 重复增加 | 通过（窄风险 F9） | `decide` 按 `result_id` 幂等（`:212-218`，唯一冲突 `:279-289`）；`requeue_interrupted` 不重扣 |
| idempotency_key 唯一 | 通过 | `models.py:437-439` 与迁移唯一约束 `agent_runs.idempotency_key` |
| not_before 生效 | 通过 | `dispatcher.py:903-905` 启动前判定；等待取最早到期 `:1171-1179` |
| 退避不阻塞其他 ready 子任务 | 通过 | `dispatcher.py:631-635` 先启用 ready，再按无活动运行决定等待（`:653-663`） |
| DB 故障不误标 FAILED | 通过（恢复决策路径缺口语义见 F5） | 保护点 `_pending_intents_for_task:1132-1142`、`_pending_intent_for_subtask:1144-1161`、`mark_launched:997-1023`；`abort_*` 异常只记日志 |
| pending 意图被错误作废 | 通过（窄风险 F9） | `_abort_retry_intent:1181-1190` 按子任务粒度，同子任务存在竞态窗口 |
| mark_launched 失败遗留 run/名额 | 通过 | `_discard_unlaunched_retry_run:1090-1119`；`test_f`/`test_g` 覆盖 |
| 取消/终态作废未完成意图 | 通过（`reset_for_retry` 小风险） | `cancel_task:2099`、`_fail_task:2138`、`_finalize_subtask:1854/1950`、`reap_terminal:448-499` |

#### 11.8.3 C. 并发与恢复

| 检查项 | 结论 | 依据 |
|---|---|---|
| Agent 并发名额正确归还 | **有缺陷（F1/F2/F3/F4）** | 见 §11.8.5 |
| DB active_runs 与内存一致 | 风险（F3） | `note_run_finished` 回调只在 finish_run 路径；取消/`_fail_task`/对账路径未覆盖 |
| 租约避免多个实例重复接管 | 通过（时钟风险见 F8） | `dispatcher.py:521-527` + `task_reconciler.py:186-217` 原子条件更新；比较用应用层 `utcnow()`，多机时钟偏差无测试 |
| 租约过期可恢复 | 通过 | `task_reconciler.py:145-164,186-206` 双条件；`_loop` 异常续跑；`test_phase3_review_validation.py:527` |
| 重复 dispatch 不清他人 Future | 通过 | `dispatcher.py:226,239,302-303` `claimed_dispatch` 门控；50/50 + 反向 5/5、6/6（§4） |
| 恢复过程不重复建 AgentRun | 通过 | `task_service.py:676-686` 唯一键 `subtask:attempt` + IntegrityError 回滚；`test_crash_after_new_run_created...` |

#### 11.8.4 D. 可观测性

| 检查项 | 结论 | 依据 |
|---|---|---|
| 每次重试有审计 | 部分（F2） | 实时重试 `dispatcher.py:1041` 有 try/warning；`:1443` 无保护 |
| 失败可追踪 run_id/result_id | 部分（F8） | 日志有 run_id；`task_service.py:745/771` 与 `dispatcher.py:1471` 无 result_id |
| Outbox/Receipt 积压可观测 | 半边（F7/F8） | Receipt `stats()` 经 `api/main.py:267` `/health` 暴露；Outbox `stats()` 仅 `host_runner.py:193` 本地使用，云端无暴露 |
| 恢复失败日志足够 | 部分（F8） | `task_reconciler.py:247-248` 无 exc_info/task_id；`dispatcher.py:1477`、`monitor.py:273`、`task_reconciler.py:267` 静默 suppress |
| 吞异常无法定位 | 除上述点外通过 | 其余 `except` 均有 logger 记录 |

#### 11.8.5 发现的问题清单（**只记录证据与影响，本次未改生产代码**）

| # | 文件:行 / 函数 | 触发条件 | 影响 | 测试覆盖 |
|---|---|---|---|---|
| F1 | `src/agent/services/task_service.py:698-744` `finish_run`（先读状态再写回/释放名额） | `monitor.py:266-283` 超时看门狗与 `dispatcher.py:1363-1375` 执行协程并发收尾同一 run | 两路都执行 `_release_agent_slot`（`:729`）→ 数据库名额双减，可能超出 `max_concurrency`；内存回调也触发两次 | 无并发用例；`test_orchestrated_dispatcher.py:659` 仅顺序调用 |
| F2 | `src/agent/services/dispatcher.py:1443-1454` `_execute_run` 重试路径 | 重试 `_record_retry`（写 execution_logs）写库失败；此时 `new_run` 已建且名额已占，`entry.run_id` 尚未更新（1454） | 异常落 `:1466-1477` 兜底只收尾旧 run（已终态，`finish_run` 提前返回）→ `new_run` 永久 running、名额泄漏；`with suppress(Exception)` 无日志 | 无；`test_failure_recovery.py:113` 仅成功路径 |
| F3 | `src/agent/services/task_service.py:878-880` `cancel_open_runs`、`:1459-1473` `_recover_agents_task` | 任务取消 / `_fail_task` / 启动对账收尾 open run | 只还 DB 名额，不调用 `note_run_finished` → 内存 `AgentRecord.active_runs` 偏高，`claim_slot` 可能误拒 | 无；tests 中 `note_run_finished` 0 命中 |
| F4 | `src/agent/services/dispatcher.py:761-784` `_launch_subtask` | `start_run` 成功后 `add_log`（`:770`）或 `_start_active_run`（`:777`）抛异常 | 无补偿：run 留 running、名额未即时归还，后续靠 `_fail_task` 回收且不同步内存 | 无 |
| F5 | `src/agent/services/dispatcher.py:1603` `store.decide`（未包 try） | 恢复结算已 `finish_run` 提交后，意图落库发生 DB 故障 | `result_receipts.py:555-567` 记 reconcile_error；下一轮 `:536-548` 见 run 已终态 → 标 reconciled；**重试决策永久丢失**，子任务留 RUNNING 等租约重排 | 无（grep 无 decide 故障用例） |
| F6 | `src/agent/services/result_receipts.py:186-201` `accept_terminal_result` 冲突判定 | run 已有历史终态但无 receipts 行（超时/取消/旧执行器路径），Mac 补传另一 `result_id` 的终态 | 被 accept + ACK，执行器删除本地唯一证据；业务状态不被覆盖但留下矛盾审计 | 既有语义固化：`test_result_receipts.py:506` |
| F7 | `src/agent/api/routes/ws.py:388-398` + `result_outbox.py:211-227` | 云端拒绝终态（payload 冲突/run 冲突）不 ACK；执行器 `record_attempt` 仅累加、无上限/熔断 | 每 ≥30s 永久重发同一结果；`pending_result_count/oldest_pending_age` 常非零，无死信队列 | 云端拒绝不 ACK 有测（`test_result_receipts.py:306/345`）；执行器侧重发无测试 |
| F8 | `result_outbox.py:273`、`task_reconciler.py:247-248`、`dispatcher.py:1477`、`monitor.py:273`、`task_reconciler.py:267` | 长期运行 / 恢复失败 / 收尾异常 | Outbox 积压云端不可观测；恢复失败无 exc_info/task_id；三处 `suppress(Exception)` 静默丢异常 | 无 |
| F9 | `retry_intents.py:245-258` `decide`；`dispatcher.py:1181-1190` `_abort_retry_intent` | 同子任务并发/接续出现两条不同 `result_id` 决策；或 abort 按子任务粒度 | 旧 active（含 launched）意图被直接标 DONE → 预算可能重复扣；极窄窗口新意图被一并作废 | 无 |

未发现问题的项：C4 租约过期恢复、C5 重复 dispatch 门控、C6 恢复期唯一 AgentRun；其余异常路径均有日志。

---

### 11.9 历史问题与修复沿革（保留记录，不与本次结果混用）

以下均为**此前轮次**（HEAD `249e0ce` 及更早）的失败与修复，保留证据供追溯；最新结果见 §4–§9。

| 轮次 | 问题 | 修复 | 当时结果 |
|---|---|---|---|
| 首轮 | 新增用例 `test_future_retry_backoff_does_not_block_independent_ready_subtask` 引用不存在的 `AgentRun.created_at`（首次真实失败 `AttributeError`，原 HEAD 646 passed / 2 failed / 3 skipped） | 断言改为 `started_at`，条件不变 | `fa42390` 后通过 |
| 首轮 | 启动路径 `_launch_subtask` 的 `pending_for_subtask` 未做故障保护 → 意图表查询异常落入通用兜底，任务标 failed 且 pending 意图被作废 | 新增 `_pending_intent_for_subtask` + `RetryIntentStoreUnavailable`（`fa42390`） | 故障场景任务保持 running |
| 二轮 | 租约 TTL 与协程退出关系注释不准确（协程退出≠释放数据库租约；TTL = max(30, stale×2) 默认 120s 兜底） | 修正注释 + 新增 `test_e_valid_lease_is_not_taken_over_by_another_instance`（`6fe2cca`） | 有效期内另一实例不抢占，过期后可接管 |
| 二轮 | `mark_launched` 写失败导致任务错误终结、新 run 遗留且名额被占 | `_discard_unlaunched_retry_run` 收尾 run + 归还名额 + 暂停调度（`6fe2cca`） | `test_f` 通过（`retry_count==1`，3 个唯一 attempt） |
| 三轮 | 双故障（`mark_launched` 失败 + `finish_run` 失败）：`requeue_interrupted` 收尾 open run 不归还名额；`finish_run`/`sync_active_runs` 不同步内存计数 → `max_concurrency=1` 永久卡死 | `requeue_interrupted` 归还名额并回调；`finish_run` 增 `on_slot_released`；`AgentRegistry.note_run_finished` + `sync_active_runs` 校正内存（`62809a5`） | `test_g` 通过（DB/内存 1/1 → 0/0） |
| 历史 flaky | `test_full_loop.py::test_auto_approved_task_dispatch_is_idempotent` 单独 20 次仅 13 passed / 7 failed；失败日志 `收到无人等待的结果` + 任务停在 running | 根因：重复 dispatch 的 `finally` 无条件 `registry.clear_task`，清掉真正执行者的 Future；修复 `claimed_dispatch` 门控（`459e535`）+ 固定竞态顺序的确定性测试（`ec61e5d`） | 基线反向 5/5 失败（首次独立验证 `FLAKY_DISPATCH_VALIDATION.md`）；本次复验反向 6/6 失败；修复版 50/50 通过 |

> 注：首次独立验证（`FLAKY_DISPATCH_VALIDATION.md`）记录：反向 5/5、修复 50/50、`test_full_loop.py` 10 passed、全量 655 passed / 3 skipped、并发正确性 6 项全部 Passed；本次复验记录：反向 6/6、修复 50/50，两者分开记录、互不替代。

---

## 12. 最终结论与交付

### 12.1 结论：**CONDITIONAL PASS（有条件通过）**

- 目标 HEAD `ec61e5d` 上：**竞态修复成立**（50/50 通过；退回基线首次独立验证 5/5 失败、本次复验 6/6 失败，失败日志与机制对得上）；
  Phase 3 定向回归 110 passed；全量 655 passed / 3 skipped / 0 failed（两次独立运行一致）；
  Ruff / Mypy strict（111 文件）/ Codespell（安装 2.4.3 后按原 CI 命令）全部通过；SQLite 迁移链通过。
- **条件**（满足前不建议把「真实环境可用」作为结论对外声明）：
  1. 真实 PostgreSQL 迁移与多实例并发竞争未验证（本机无 `XIAOXIAO_PG_URL`）；
  2. 真实 Mac 断网恢复、真实 `kill -9` 后恢复未验证；
  3. 大规模 Outbox / Receipt 积压与清理策略、长时间运行资源与日志增长未验证；
  4. 九模块静态审查记录到 9 项风险（§11.8.5），其中 F1（`finish_run` 非原子并发双还名额）、F2（`_record_retry` 失败使 `new_run` 永久 running 泄漏名额）、F3（取消/对账路径内存计数不同步）、F5（`store.decide` 故障丢重试决策）属生产代码缺陷，需另立任务修复并补并发/异常测试；本次按约束未改生产代码与测试。
- 因此：**SQLite + 状态级模拟范围内通过；真实环境项均为 Not Run，不能声称已通过。**
- 本次**未修改生产代码、未加仓库内测试、未动任何既有断言或跳过项**（仓库内唯一改动 = 本报告，见 §12.2）。

| 项目 | Passed | Failed | Skipped | Not Run |
|---|---:|---:|---:|---:|
| 完整 pytest（两次一致） | 655 | 0 | 3 | 0 |
| `test_full_loop.py` | 10 | 0 | 0 | 0 |
| 竞态压力（修复版，50 次独立进程） | 50 | 0 | 0 | 0 |
| 反向验证（基线 dispatcher，本次 6 次） | 0 | 6（另有首次 5/5 失败记录） | 0 | 0 |
| Ruff (`uv run ruff check .`) | 通过（exit 0） | 0 | 0 | 0 |
| Mypy (`uv run mypy --strict src/`) | 通过（111 源文件） | 0 | 0 | 0 |
| Codespell（2.4.3，原 CI 命令） | 通过（exit 0） | 0 | 0 | 0 |
| 真实 Mac 断网恢复 | — | — | — | **Not Run** |
| 真实 `kill -9` 后恢复 | — | — | — | **Not Run** |
| PostgreSQL 多实例 / 迁移 | — | — | — | **Not Run** |
| Outbox/Receipt 大规模积压与清理 | — | — | — | **Not Run** |
| 长时间运行资源与日志增长 | — | — | — | **Not Run** |

### 12.2 修改文件清单

| 文件 | 改动 |
|---|---|
| `docs/reports/PHASE3_REVIEW_VALIDATION.md` | 本报告（最终 HEAD `ec61e5d` 口径 + 历史沿革 §11.9 + 九模块审查 §11.8 + main 三提交评估 §11.7 + Not Run 清单 §10） |

未修改：`src/**`、`tests/**`、`migrations/**`、`.github/**`、`main`、任何 PR。

### 12.3 新增测试清单

- 仓库内：**无新增测试**（既有 `test_phase3_review_validation.py` 7 个 + `test_recovered_retry.py` 28 个 + 其余定向文件已覆盖任务书 A–E 与链路 10 项/5 边界）。
- 仓库外验证脚本（不提交、不参与 ruff 扫描，留在 `~/.hermes/cache/scratch/`）：
  - `phase3-final-artifacts/stress12.py`（50 次独立进程压力）
  - `phase3-final-artifacts/reverse.py`（逆向验证 6 次）
  - `phase3-final-artifacts/test_exception_ownership.py`（异常退出只清自己）
  - `phase3-final-artifacts/mig_chain.py`（SQLite 迁移链真实 alembic）
  - `myAgent-val-artifacts/test_registry_poststate.py`（registry/DB 后置状态）
  - `phase3-final/pytest.log`、`phase3-final/static.log`（本次最终 HEAD 复跑日志）

### 12.4 交付与远端确认

- 本报告作为单独文档提交（不改代码）；提交后 `git push origin feat/recovered-terminal-result-retry-20261222`（不 force）。
- 提交前核对：`git status --short`、`git diff --check`、`git diff --stat`、`git rev-parse HEAD`、
  `git ls-remote origin refs/heads/feat/recovered-terminal-result-retry-20261222`。
- 验证期间工作区干净：`git diff --exit-code HEAD` 无输出（反向验证临时回退的 `dispatcher.py` 已 `git checkout HEAD --` 还原）。

### 12.5 最终提交 SHA

| 项 | 值 |
|---|---|
| 验证对象代码 HEAD | `ec61e5dcee2f50917f7ee8575f628d0d911b4e72` |
| 报告重写提交（已推送） | `521333f0e82d947f902f6ff0d6c6ad83cfadd478` |
| 本次审查补充提交 | 见推送后最终回复（`docs: complete phase 3 joint review (history, nine-module audit, main delta)`） |
| `main` | 保持 `dce76297ec15a963e943ee26598eb7d37e8e90ed`，未修改、未合并 |
| 未提交文件 | 无（`uv.lock` 已还原，临时产物都在仓库外 `~/.hermes/cache/scratch/`） |
