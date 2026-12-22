# MyAgent Phase 3：最终联合验收报告（竞态修复整合后）

- 分支：`feat/recovered-terminal-result-retry-20261222`
- **最终验证对象 HEAD：`ec61e5dcee2f50917f7ee8575f628d0d911b4e72`**
  （验收开始时 `git ls-remote origin refs/heads/feat/recovered-terminal-result-retry-20261222` 返回同一 SHA；确认一致后才开始修改任何东西）
- 验收方式：独立 worktree `~/myAgent-phase3-final`（`git worktree add -B feat/recovered-terminal-result-retry-20261222 <sha>`）。
  **没有修改 `main`、没有合并 `main`、没有合并 PR、没有删除/跳过/降低任何既有测试断言、没有修改任何测试预期。**
- 历史说明：上一版报告验证的是 `249e0ce`。本报告**只以最终 HEAD `ec61e5d` 为验证对象**；此前轮次的结论（`fa42390 / 6fe2cca / 62809a5`）仅作为沿革，不再作为本次结果引用。
- 本次验收结论：**未发现新缺陷；未修改生产代码与测试**（本分支上的唯一改动就是本报告）。
  50/50 竞态压力通过、7 个定向文件 110 passed、全量 655 passed / 3 skipped / 0 failed（连跑两次）、
  ruff / mypy / codespell 通过、SQLite 迁移链（Phase1→2→3→2→3）通过 → **达到合并前验收标准**（未完成的真实环境项见 §10）。

---

## 1. 最终代码 SHA

| 项 | 值 |
|---|---|
| 验证对象 HEAD | `ec61e5dcee2f50917f7ee8575f628d0d911b4e72` |
| 本分支相对 `main`（`dce7629`）领先 | 200 个提交 |
| `main` 相对本分支领先 | 3 个提交（`dce7629`、`bac62f8`、`43e0a19`，只做兼容性审查，见 §11.7） |
| 本轮竞态修复相关提交 | `459e535` `fix(dispatcher): preserve active result waiters on duplicate dispatch`<br>`ec61e5d` `test(dispatcher): deterministically cover duplicate dispatch race` |
| 上一轮名额/双故障修复提交 | `62809a5` `fix(services): release agent slots and sync counters when recovering runs` |
| 验收结束时远端 SHA | 与验收开始时一致（本次只提交了文档，见 §12） |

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
| Codespell（任务书命令） | `uv run codespell --ignore-words=.codespellignore README.md src/` | **NOT RUN** — 本 worktree `.venv` 未安装 codespell（`No module named codespell`）；CI 里该步是 GitHub Action，不是 Python 依赖 |
| Codespell（等价执行） | `uvx codespell --ignore-words=.codespellignore README.md src/` | **PASSED** — 无输出，exit 0 |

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
| 工作目录路径提取规则 | `main` 新增 `_CJK_RE` + `_accept_declared_working_directory()`：本机存在且是目录 → 保留；本机不存在 + 含中日韩字符 + **只有一段** → 丢弃；其余（多段 ASCII、或多段中文如 `/Users/张三/项目`）→ 保留交执行端。仍是 `declared` 语义（不 expanduser/resolve）。本分支没有这个函数，**建议引入**（含 main 的 5 个新测试） |
| 中文全角标点处理 | **本分支已经比 main 更完整**：分支 `_PATH_CANDIDATE_RE` 的排除集含 `（）【】《》〈〉「」『』“”‘’ … — ～` 等全角标点，main 的版本只有 `（）` 之外的少量中文标点。合并时必须**保留分支版本**，不能被 main 的旧正则覆盖 |
| `requires_approval` 是否仍强制 False | 本分支是：`planner.py:128` 与 `:407` 两处硬编码 `requires_approval=False`（注释「全局免审批：模型不能通过该字段暂停调度」）；**`main` 上没有这条改动**（`origin/main` 的 `planner.py:158` 是 `requires_approval=bool(item.get("requires_approval", False))`） |
| 是否会让模型重新控制审批 | **如果按 `main` 的 planner.py 整文件覆盖，会**。合并/解冲突时必须保留分支的 `requires_approval=False`，不能取 main 那行。本分支已有的 `test_model_requested_subtask_approval_is_ignored`、`test_legacy_approval_flag_does_not_pause_scheduler` 就是这条约束的门禁，当前 PASSED |

**CI 配置（是否选择性引入）**

| 项 | 来源 | 建议 |
|---|---|---|
| `env: NOTIFY_CHANNEL: log`（`unit-tests.yml` + `integration-tests.yml`，job 级） | `dce7629` | **建议引入**。Linux runner 没有 macOS 通知通道，默认值 `macos` 会让依赖通知的用例在 CI 上红；本地 macOS 测不出来（本次无法在本地验证 Linux 行为，属推断） |
| 新增 `push-digest` job（Kotlin + Flutter + `apps/mobile/scripts/verify_push_digest.sh`） | `dce7629` | **不建议单独引入**。该 job 依赖 `bac62f8` 带来的 `PushDigest.kt` / `push_digest.dart` / `verify_push_digest.sh`，本分支没有这些文件，单独带过来 job 必红；要带就等 android 提交一起合并 |
| `.codespellignore` 增补 `ClaimIn` / `ReportIn` | `dce7629` | 可选。本分支在当前 `.codespellignore` 下 codespell 已通过（§7），说明这两个词在本分支扫描范围内不产生告警；若后续合并 main 的移动端/新代码，按 main 的增补一起带上 |

本次**没有合并这三个提交**，也没有把它们 cherry-pick 到本分支。

---

## 12. 最终结论与交付

### 12.1 结论

- 目标 HEAD `ec61e5d` 上：**竞态修复成立**（50/50 通过；退回基线 6/6 失败，机制与日志对得上）；
  Phase 3 定向回归 110 passed；全量 655 passed / 3 skipped / 0 failed（两次一致）；静态检查全过；SQLite 迁移链通过。
- 本次**未发现需要修复的新缺陷**，因此**没有改生产代码、没有加仓库内测试、没有动任何既有断言或跳过项**
  （仓库内唯一改动 = 本报告，见 12.2）。
- 真实环境（PostgreSQL / 真实崩溃断网 / 真实 Agent / Linux CI）未验证，已在 §10 逐条标 NOT RUN。
- **合并前验收判定：达到**（在「SQLite + 状态级模拟」的验证边界内）。若要 PG 级别的签字，还需一次 PG 环境实跑。

### 12.2 修改文件清单

| 文件 | 改动 |
|---|---|
| `docs/reports/PHASE3_REVIEW_VALIDATION.md` | 本报告（以最终 HEAD `ec61e5d` 重写，替换旧 `249e0ce` 口径） |

未修改：`src/**`、`tests/**`、`migrations/**`、`.github/**`、`main`、任何 PR。

### 12.3 新增测试清单

- 仓库内：**无新增测试**（既有 `test_phase3_review_validation.py` 7 个 + `test_recovered_retry.py` 28 个 + 其余定向文件已覆盖任务书 A–E 与链路 10 项/5 边界）。
- 仓库外验证脚本（不提交、不参与 ruff 扫描，留在 `~/.hermes/cache/scratch/`）：
  - `phase3-final-artifacts/stress12.py`（50 次独立进程压力）
  - `phase3-final-artifacts/reverse.py`（逆向验证 6 次）
  - `phase3-final-artifacts/test_exception_ownership.py`（异常退出只清自己）
  - `phase3-final-artifacts/mig_chain.py`（SQLite 迁移链真实 alembic）
  - `myAgent-val-artifacts/test_registry_poststate.py`（registry/DB 后置状态）

### 12.4 交付与远端确认

- 本报告作为单独文档提交（不改代码）；提交后 `git push origin feat/recovered-terminal-result-retry-20261222`（不 force）。
- 提交前核对：`git status --short`、`git diff --check`、`git log -5 --oneline`、`git rev-parse HEAD`、
  `git ls-remote origin refs/heads/feat/recovered-terminal-result-retry-20261222`（远端 SHA 与本地 HEAD 一致，最终值见提交后的最终回复）。
- 验证期间工作区干净：`git diff --exit-code HEAD` 无输出（反向验证临时回退的 `dispatcher.py` 已 `git checkout HEAD --` 还原）。
