# MyAgent PR #48 独立复验报告（第二轮最终专项验证）

- 仓库：`shixiong-sun/myAgent`
- PR：https://github.com/shixiong-sun/myAgent/pull/48 （STATE=OPEN, isDraft=true）
- 分支：`integration/p6-high-risk-approval-20261226`
- 被验证 HEAD：`0edd73a297fe3252ac06def341e11d3ab26f948a`
- 验证时间：2026-12-28（CST）
- 验证者：Hermes Agent（独立复验，不修改任何产品代码/测试/配置）

---

## 1. 最终结论

**FAIL**

原因：存在 **3 项 P1 缺陷**（1 项直接违反用户已确认的审批产品原则且为本 PR 新引入，2 项为「审批 / 取消并发」的安全状态机缺陷；其中 P1-2 因本 PR 把 agents 模式任务引导到 `awaiting_approval` 而变为常规可达路径）。这些问题不能因为 macOS 专项 10 项测试与 Ubuntu 主 CI 通过而被掩盖。

| 维度 | 结论 |
|---|---|
| macOS 进程组安全停止与重启恢复（代码审查） | PASS WITH OBSERVATIONS（2 项 P3 边界） |
| 高风险审批策略（对照产品原则） | **FAIL**（P1-1、P2-4、P2-5、P2-6） |
| P6 取消 / 重启恢复 / 结果交付 | **FAIL**（P1-2、P1-3；其余项 PASS） |
| 测试与证据审查 | PASS WITH OBSERVATIONS（P2-7） |
| 独立运行测试 | 10 passed / 192 passed / 799 passed 3 skipped（0 failed） |

---

## 2. 实际验证 HEAD SHA

三方核对（全部一致，未漂移）：

| 来源 | SHA |
|---|---|
| `gh pr view 48 --json headRefOid` | `0edd73a297fe3252ac06def341e11d3ab26f948a` |
| `git ls-remote https://github.com/shixiong-sun/myAgent.git refs/heads/integration/p6-high-risk-approval-20261226` | `0edd73a297fe3252ac06def341e11d3ab26f948a` |
| `git ls-remote https://github.com/shixiong-sun/myAgent.git refs/pull/48/head` | `0edd73a297fe3252ac06def341e11d3ab26f948a` |
| 本地隔离 worktree `~/myAgent-pr48-r2-0edd` `rev-parse HEAD` | `0edd73a297fe3252ac06def341e11d3ab26f948a` |

- PR base：`fix/cancelling-task-restart-recovery-stacked-20261225`（base tip `6176e66`）
- 相对 base 的改动面：34 文件，+1075/-190；产品源码改动集中在 `chat.py / approvals.py / dispatcher.py / scheduler.py / task_service.py / risk_policy.py / planner.py / prompts.py / tools/*`。
- 本轮验证的 HEAD 仅比上一轮（`1b75e88`）多 2 个 CI 提交（`b6492a1`、`0edd73a`，新增 `.github/workflows/macos-process-recovery.yml`、从 `unit-tests.yml` 移除 macOS job），产品源码未变。
- 本报告提交位于 `0edd73a` 之上，**仅新增报告文件**，不改动任何源码/测试/配置。

环境：macOS 14.8.9 (arm64)，Python 3.12.12，pytest 9.0.3，uv 环境（worktree 内 `.venv`）。

关键源码 SHA256（HEAD 0edd73a）：

```
3a18e8645b80db912ba2fb97ad26636f587dfa4fde31cc496c7255746539aad6  src/agent/workflow/risk_policy.py
d2a682f77dcb905dfc87ab4f71ba279a9af256abf8ce7bf7298965a03ff4b9bb  src/agent/api/routes/chat.py
f2bf4227caa4015d1cef8db4239506f37b18c52ee48f86c5f9f8d35d57191997  src/agent/services/task_service.py
0012c370acea955f956f79857b7b21e0e58bc8f6b2fa9250df3ed1c6fb06a969  src/agent/services/dispatcher.py
38578cf3b1dee158c7e19cd45a376d2d91c20ea9a900cbfc5cd2f0dbe0a80c92  src/agent/api/routes/approvals.py
f4738b8f4ec912c7426aafe5ac962c3d5c833e02a14d1d07563f3f7780a8ed89  src/agent/executor/process_registry.py
1a1c1ea97c73286c882d59d6959e583aa47ff658fef4683597916d90f4e66251  src/agent/executor/host_runner.py
```

用户原始仓库 `~/myAgent`（分支 `fix/task-recovery-heartbeat-20261210`，HEAD `89ad1e62`）开工前与收尾快照逐字节一致（含 18 行未提交改动/未跟踪文件），未触碰。

---

## 3. macOS 原始 CI 证据与测试结果

独立拉取原始日志（`gh run view --log`），非只看摘要：

### 3.1 macOS Process Recovery

- Run：https://github.com/shixiong-sun/myAgent/actions/runs/52322691330
- `headSha = 0edd73a297fe3252ac06def341e11d3ab26f948a`，`headBranch = integration/p6-high-risk-approval-20261226`，event=`pull_request`，conclusion=`success`
- Job：`161842484451`（`macOS 进程组恢复专项`）
- 原始日志关键行：

```
Operating System: macOS 26.7.3 (25G342) / Image: macos-26-arm64
platform darwin -- Python 3.12.10, pytest-9.0.3, pluggy-1.6.0
collected 10 items
tests/unit_tests/test_process_registry.py ........                       [ 80%]
tests/unit_tests/test_agent_broker.py ..                                 [100%]
============================== 10 passed in 5.70s ==============================
```

确认与任务摘要一致：macOS 26.7.3 ARM64、Python 3.12.10、pytest 9.0.3、10 passed / 5.70s；8 项来自 `test_process_registry.py`，2 项来自 `test_agent_broker.py` 的指定 nodeid。

### 3.2 Ubuntu 主 CI（同一 SHA）

- Run：https://github.com/shixiong-sun/myAgent/actions/runs/52322691150 ，`headSha = 0edd73a…`，conclusion=`success`
- `单元测试 (ubuntu-latest, 3.11)`：`platform linux -- Python 3.11.18, pytest-9.0.3`，`collected 802 items` → `798 passed, 4 skipped in 105.12s`；ruff `All checks passed!`；mypy `Success: no issues found in 112 source files`；codespell 通过。
- `单元测试 (ubuntu-latest, 3.12)`：`Python 3.12.16`，`collected 802 items` → `798 passed, 4 skipped in 83.13s`；ruff/mypy/codespell 同上通过。

### 3.3 Mobile checks（同一 SHA）

- Run `52322691155`，`headSha = 0edd73a…`，workflow `Mobile checks`，conclusion=`success`（`Flutter analyze and tests`）。

结论：本轮所有 GitHub Actions 证据均对应当前目标 HEAD `0edd73a…`。

---

## 4. 高风险审批策略逐项审查结论（对照产品原则）

### 4.1 逐项结论

| # | 检查点 | 结论 | 说明 |
|---|---|---|---|
| 1 | 普通任务创建不需要审批 | PASS（legacy 路径有误拦截，见 P2-4） | agents 模式普通子任务 `requires_approval=False` 自动调度 |
| 2 | Planner 规划本身不需要审批 | PASS | planner 调用不暂停，审批只在子任务落库后生效 |
| 3 | 普通 Agent 调度不需要审批 | **FAIL（P1-1）** | planner 设置 `requires_approval=true` 即暂停，服务端未识别风险也生效 |
| 4 | 普通代码编写/修改不需要审批 | 部分 FAIL（P1-1 / P2-5） | 正常 code_edit 通常不暂停，但模型标记可暂停；「清理 build 目录」类文本误判 |
| 5 | 普通测试/分析不需要审批 | **FAIL（P1-1）** | `code_analysis` + `model_requested=True` 实测暂停；测试步骤「运行 pytest 并清理 build 目录」被命中 |
| 6 | 只有真正高风险操作需要审批 | FAIL（P2-6 漏报 + 误报） | 见 4.2 正则边界 |
| 7 | 超出已授权范围需要额外授权 | PASS（按能力权限模型） | `derive_permissions` 与审批解耦，越权由能力+ceiling+沙箱拦截 |
| 8 | 审批不能扩大 Agent 权限 | PASS | `derive_permissions(capability, requires_approval, approved, ...)` 完全不使用审批/批准参数（dispatcher.py:116-146）；`test_model_requested_subtask_approval_pauses_until_approved` 断言批准后 `allow_writes=False, allow_bash=False` |
| 9 | 审批针对危险操作而非整个任务 | 部分 FAIL（P2-4） | agents 模式为子任务级（正确）；legacy chat.py 为整任务级且宽泛误判（见 P2-4） |
| 10 | `model_requested` 是否单方面强制审批 | **确认违反产品原则（P1-1）** | 见 4.2 |
| 11 | Planner 能否扩大审批范围 | 不能绕过，但能扩大暂停面 | `model_requested=True` 可给任意子任务（含只读）挂审批，进而让整个父任务暂停；不能把服务端识别的高风险降级（OR 逻辑） |
| 12 | 高风险子任务及下游 DAG 暂停 | PASS | `ready_subtasks` 排除未批准高风险子任务；`_settle_unrunnable` 把审批等待集合沿依赖传递闭包传播，不误收口为 BLOCKED；调度器在无活动运行时暂停父任务 |
| 13 | 审批后只恢复符合条件的任务 | PASS | `resume_after_subtask_approvals` 条件 UPDATE：`status=awaiting_approval AND NOT EXISTS(未批准高风险 pending/ready 子任务)`；已批准子任务才可被 `ready_subtasks` 放出 |
| 14 | 审批与权限 Grant 分离 | PASS | 见 #8；`start_run` 只校验 `approved_at IS NOT NULL`，不据此增权限 |
| 15 | 通过任务审批绕过 write/Bash 限制 | 未发现路径 | 任务级审批只写 TaskApproval + 状态；子任务仍需单独批准；权限仅由 capability ∧ served_capability ∧ ceiling 决定 |
| 16 | 旧版 chat.py / 非默认模式整体审批误拦截 | **确认存在（P2-4）** | 见 4.2 |
| 17 | 直接工具 API 自授权 | PASS（已封堵） | `/api/tools/invoke` 固定 `allow_writes=False, allow_bash=False, allow_high_risk=False`；`http_request` 主机白名单只读服务端配置；非 GET 需写权限 |

### 4.2 关键确认证据

**(P1-1) `model_requested` 单方面暂停 — 实测（隔离临时库探针 `probe_races.py`）**

```
[P4 model_requested 单方面暂停] code_analysis/model_requested=True -> True
```

- 代码：`src/agent/workflow/risk_policy.py:76-77`：`if model_requested: return True`（先于 privileged 与风险文本判断）；`src/agent/workflow/planner.py:127-128` 保留模型输出；`src/agent/api/routes/chat.py:355-362` 在落库前用同一函数覆盖。
- 本 PR 之前该字段是被强制关闭的（旧测试名 `test_model_requested_subtask_approval_is_ignored`，断言「模型即使要求审批也不能暂停调度」），本 PR 删除守卫并把 `tests/unit_tests/test_planner.py:83` 断言从 `requires_approval is False` 反转为 `is True`，并用 `test_model_requested_subtask_approval_pauses_until_approved` 固定。
- 判定：**违反已确认产品原则**（「只有真正的高风险操作需要审批」「普通 Agent 调度不需要审批」「审批针对危险操作，而不是针对整个任务」）。模型（含被提示注入的规划输出）可以无中生有地暂停任何普通/只读子任务，甚至把所有子任务标 true 从而冻结整个任务。方向是 fail-safe（不多授权限），但属于可用性与「谁有权暂停任务」的设计偏差。现有测试通过不能证明设计正确。
- 建议最小修复：服务端策略为唯一权威——`model_requested` 不再单独返回 True（忽略），或最多作为提示写日志；若保留，只能作为「与风险文本同时命中」的补充，且同步撤回上述两个反转测试并恢复「模型不能暂停调度」不变式测试。

**(P2-4) legacy chat.py 整任务宽泛误拦截 — 实测**

```
[P5 legacy chat 全文匹配] '帮我查看 release 分支的提交记录' -> True
[P5 legacy chat 全文匹配] '写一篇公众号文章并发布' -> True
[P5 legacy chat 全文匹配] '分析这份日志，不要删除任何文件' -> True
[P5 legacy chat 全文匹配] '把 demo 部署文档翻译成英文' -> True
[P5 legacy chat 全文匹配] '修复登录页样式' -> False
```

- 代码：`src/agent/api/routes/chat.py:300-313` 把 `request.message`、`plan.title/summary` 与步骤全部拼接后套 `contains_high_impact_action`，**不区分 capability**，随后把整个任务 `planning → awaiting_approval`。
- 结果：纯只读/文档类任务仅因字面出现「release / 发布 / 部署 / 不要删除任何文件」就整任务暂停，既违反「只有真正高风险操作需要审批」，也让审批退化为「整任务审批」。这是非默认 `local` 模式，但仍是产品路径。

**(P2-5) agents 服务端策略误伤普通测试步骤 — 实测**

```
运行 pytest 并清理 build 目录 -> contains=True
code_testing + '清空 logs 目录' -> requires=False（漏报见 P2-6）
```

- 代码：`risk_policy.py:21` `清理.{0,32}(?:...|目录)` 命中「清理 build 目录」，普通 code_testing 子任务被暂停，违反「普通测试不需要审批」。

**(P2-6) 风险策略漏报边界 — 实测（privileged 能力内）**

```
'rm -fr /tmp/x' -> False        'git reset --hard origin/main' -> False
'chmod 777 /etc/x' -> False     'killall node' -> False
'清空 logs 目录' -> False       （rule 要求「清空」紧邻名词，中英混排可绕过）
```

- 说明：这是保守关键字策略而非硬边界；非 privileged 能力描述危险动作也不触发审批，但下游 `derive_permissions` / 沙箱 / HARD_DENIED 会拦截实际写盘与命令执行（不构成越权）。但在 `code_testing / code_edit / repo_operations` 这些**本来就带 bash/write 权限**的子任务里，命中不到就等同无人确认即执行危险命令（执行边界只剩 CLI 沙箱/用户配置的 Agent 权限）。建议补充常见破坏性命令形态与中英混排规则，并明确这是「补充检测」而非「唯一防线」。

---

## 5. P6 取消、重启恢复、结果交付审查结论

### 5.1 通过项

| 项目 | 结论 | 依据 |
|---|---|---|
| 进程组身份识别可靠（leader 启动时间 + 成员快照） | PASS | `process_registry.py:90-106, 134-216, 301-331`；leader 存在时比对启动 token；leader 退出时必须匹配登记成员身份；不匹配 fail-closed 拒绝 kill |
| 未登记 / 无法核验的 run 不报停止 | PASS | `register()` 失败抛错 → CLI 适配器 `_terminate` 后拒绝执行并返回失败（`cli.py:361-375`）；无登记无结果的 cancel 返回 False（`host_runner.py:572-596`） |
| 停止证明不会被“假停止”写入 | PASS | `ProcessRegistry.cancel` 只在进程组为空 / ProcessLookupError 或 `_wait_group_exit` 确认空组后 `mark_stopped`；`ps` 失败按未停止返回 False（`:282-371`） |
| 停止证明跨重启保留 | PASS | SQLite `stopped_agent_runs` 墓碑；`test_stopped_proof_survives_executor_restart_without_process_record`、`test_register_persists_stop_proof_when_process_already_exited` |
| 重启后恢复取消路由 | PASS | `host_runner.cancel` 无内存 adapter 时走 `ProcessRegistry.cancel(run_id)`；有 pending 结果且 `meta.stopped=true` 时以持久化结果作为停止证据 |
| 无结果时取消确认 | PASS | `_wait_result_delivery` 对 spool 中结果等待云端 ACK，超时返回 False 保留 cancelling；`test_host_runner_bounds_wait_for_result_ack` |
| ACK 超时不误确认、不丢结果 | PASS | 结果超时保留在本地 spool（`pending_result_count()==1`），任务保持 cancelling 由调度循环重试；不产生错误重试（`_should_retry` 仅限既有传输/超时类） |
| 审批与取消在子任务审批路径并发 | PASS（安全对照） | 探针 `[P3] resumed=False final_status=cancelling`：`resume_after_subtask_approvals` 用条件 UPDATE，未覆盖 cancelling |
| 审批/取消并发重复请求 | 部分 PASS | `approve_subtask` 条件 UPDATE（`requires_approval=1, approved_at IS NULL, status IN(pending,ready), 父任务 awaiting_approval`），重复/并发仅一个赢家，其余返回 None → 409 |
| stop proof 与结果一致性 | PASS | `runs_requiring_stop_confirmation` 识别 `stopped=True` / `cancel_confirmed=True`；host 结果缺停止证明时阻止任务重入队（`dispatcher.py:679-704`） |
| 取消状态机不允许非法回退 | **FAIL（P1-3）** | 见 5.2 |
| 取消与任务级审批并发 | **FAIL（P1-2）** | 见 5.2 |

### 5.2 确认缺陷（隔离临时库探针，仓库外 `probe_races.py`，全新 `DATABASE_URL` / `CHECKPOINT_DB` / `EXECUTOR_IDEMPOTENCY_DB`）

```
[P1 任务级批准 vs 取消] final_status= running  claim_for_dispatch= True  status_after_claim= running
[P2 暂停转移 vs 取消] final_status= awaiting_approval
[P3 子任务审批恢复 vs 取消] resumed= False  final_status= cancelling
```

**(P1-2) 任务级批准在取消之后生效，复活已取消任务并被调度器接管**

- 链路：`approvals.py:48-69`（路由先 `get_task` 判 `awaiting_approval`，再 `record_approval`）→ `task_service.py:382-420`（`record_approval` 用内存 `task.status` 校验，写审批记录并 `commit`，再 `transition(task, APPROVED)`）→ `task_service.py:251-270`（`transition` 只对内存 status 做 `ensure_transition` 后直接赋值 + `commit`，无 `WHERE status=...` 条件）。
- 探针：双 session 交错，A 读到 `awaiting_approval` 后 B 提交 `cancelling → cancelled`，A 继续 `record_approval(APPROVE)` → 最终 `status=running`（`claim_for_dispatch=True`），即**用户已经取消的任务被迟到批准复活并派发执行**。
- 本 PR 影响面：本 PR 把 agents 模式高风险任务暂停到 `awaiting_approval`，使任务级 `/approve` 路由在 agents 模式成为常规可达入口（移动端对非空子任务隐藏了按钮，但 HTTP/CLI/控制台仍可直接调用），放大了既有竞态的暴露面。
- 建议最小修复：`approve/reject` 路由改为在单事务内条件更新 `UPDATE tasks SET status=approved WHERE id=? AND status='awaiting_approval'`（rowcount=1 才写 `task_approvals`），或给 `transition()` 增加 `expected_status` 条件更新语义；补双 session 回归测试。

**(P1-3) 调度器暂停转移覆盖并发取消，写入状态机不允许的迁移**

- 链路：`dispatcher.py:946-974`：`await service.session.refresh(task)` → 判断 `RUNNING` → `await service.transition(task, TaskStatus.AWAITING_APPROVAL)`；`transition` 为内存校验 + 盲写。并发取消在 refresh 与 transition 之间提交 `cancelling`。
- 探针：最终 `status=awaiting_approval`。`ALLOWED_TRANSITIONS[CANCELLING] = {CANCELLED, FAILED}`（`enums.py:72`），因此 CANCELLING→AWAITING_APPROVAL 是**非法迁移被持久化**；用户的取消请求丢失，任务停在 `awaiting_approval`（不会执行，但也不会取消，需要再次取消或误点批准）。
- 建议最小修复：暂停转移改成条件 UPDATE `WHERE id=? AND status='running'`，rowcount!=1 时直接返回；补并发取消回归测试。

### 5.3 相关观察

- `reset_for_retry`（`task_service.py:1647-1700`）重置 failed/timeout/blocked 高风险子任务时不清 `approved_at`，手动重跑沿用旧批准，不再二次确认（同一子任务同一指令的重跑，P3）。
- `resume_after_subtask_approvals`（`:1088-1136`）无条件写 `started_at=now`（偏离「仅 None 才写」语义）；`approve_subtask` 与 `resume_after_subtask_approvals` 两段提交之间崩溃会停在已批未恢复态，无自愈（P3）。
- `scheduler.py:31` 注释仍称 blocked 可因审批恢复 ready，与 `enums.py` 新语义（审批不改变 BLOCKED）矛盾（P3 文档）。
- 任务级 `/approve` 在 agents 子任务暂停态可被调用：移动端已隐藏按钮，但 API 可达；调用后返回「已批准，任务开始执行」，调度器随即发现未批准子任务又暂停回 `awaiting_approval`（状态回弹，无越权；P3）。

---

## 6. 实际运行的测试命令、数量、通过/失败

均在同一隔离 worktree（HEAD `0edd73a…`，`.venv` 指向本 worktree 的 editable 包）执行，日志在 `~/.hermes/cache/scratch/pr48r2/logs/`（仓库外，未提交）。

| 命令 | 结果 |
|---|---|
| `.venv/bin/python -m pytest tests/unit_tests/test_process_registry.py tests/unit_tests/test_agent_broker.py::test_host_runner_recovers_stop_proof_from_pending_result_after_restart tests/unit_tests/test_agent_broker.py::test_host_runner_bounds_wait_for_result_ack -q` | **10 passed in 2.48s**（exit 0） |
| `.venv/bin/python -m pytest tests/unit_tests/test_risk_policy.py tests/unit_tests/test_planner.py tests/unit_tests/test_scheduler.py tests/unit_tests/test_tools.py tests/unit_tests/test_orchestrated_dispatcher.py tests/unit_tests/test_agent_broker.py tests/integration_tests/test_b5_api_security.py tests/integration_tests/test_mobile_api_contract.py tests/integration_tests/test_orchestrator_flow.py tests/integration_tests/test_runtime_api.py tests/integration_tests/test_full_loop.py -q` | **192 passed in 25.28s**（exit 0） |
| `.venv/bin/python -m pytest -q`（全量） | **799 passed, 3 skipped in 74.20s**（exit 0；收集 802） |
| `.venv/bin/python probe_races.py`（仓库外探针，临时库） | exit 0，输出见 4.2 / 5.2 |

汇总：**通过 1001 项（10+192+799），失败 0，跳过 3**（本机 macOS 3 项 skip；GitHub Ubuntu 为 4 项 skip）。本轮未复现既有 flaky（`test_auto_approved_task_dispatch_is_idempotent` 等）失败。

CI（引用，非本地执行）：macOS 10 passed / Ubuntu 3.11 798 passed 4 skipped / Ubuntu 3.12 798 passed 4 skipped（详见第 3 节，HEAD 一致）。

---

## 7. 问题清单（P0/P1/P2/P3）

### P0
无。

### P1
| ID | 问题 | 位置 | 证据/影响 |
|---|---|---|---|
| P1-1 | `model_requested=True` 可由模型单方面触发人工审批，暂停普通/只读子任务；本 PR 移除旧守卫并反转测试 | `risk_policy.py:76-77`；`planner.py:127-128`；`chat.py:355-362`；`tests/unit_tests/test_planner.py:43,83`；`test_orchestrated_dispatcher.py:328` | 探针 P4=True；违反「只有真正高风险操作需要审批 / 普通 Agent 调度不需要审批 / 审批针对危险操作」；模型可冻结任意普通任务。无权限扩大（fail-safe 方向）但设计偏差明确 |
| P1-2 | 任务级批准与取消并发：`record_approval`+`transition` 盲写 TOCTOU，迟到批准复活已取消任务并被 `claim_for_dispatch` 接管执行 | `approvals.py:48-69`；`task_service.py:251-270, 382-420` | 探针 P1：`final_status=running, claim=True`；本 PR 让 agents 模式任务常态进入 `awaiting_approval`，暴露面扩大 |
| P1-3 | 调度器暂停转移（RUNNING→AWAITING_APPROVAL）非原子，覆盖并发 `cancelling`，持久化非法迁移 CANCELLING→AWAITING_APPROVAL | `dispatcher.py:946-974`（969）；`enums.py:72` | 探针 P2：`final_status=awaiting_approval`；取消丢失、任务卡在等待审批 |

### P2
| ID | 问题 | 位置 | 证据 |
|---|---|---|---|
| P2-4 | 旧版 `chat.py` 整任务审批宽泛误拦截（匹配用户消息/方案全文且不看能力） | `chat.py:300-314`；`risk_policy.py:24-26, 21` | 探针 P5：`release 分支`/`写文章并发布`/`不要删除任何文件`/`翻译部署文档` 全部触发整任务审批；违反「审批针对危险操作而非整个任务」 |
| P2-5 | 服务端策略误伤普通测试步骤 | `risk_policy.py:21` | 实测 `运行 pytest 并清理 build 目录`（code_testing）→ 需审批，违反「普通测试不需要审批」 |
| P2-6 | 风险策略漏报常见破坏性形态 | `risk_policy.py:14-45` | 实测 `rm -fr`、`git reset --hard`、`chmod 777`、`killall node`、中英混排 `清空 logs 目录` 均 False；在带 bash/write 的 privileged 子任务里等同无人工确认。非 privileged 能力由权限层/沙箱兜底（不越权） |
| P2-7 | 测试盲区 / 固定错误设计 | `test_orchestrated_dispatcher.py:328-360, 394-425`；`test_planner.py:43-83`；`test_risk_policy.py` | 反转测试把「模型不能暂停调度」改为「必须暂停」；`test_approval_resume_never_overwrites_concurrent_cancellation` 为顺序调用非并发（被测 CAS 语句本身原子，风险低）；无任务级 approve/cancel 与暂停转移/cancel 并发测试；risk_policy 无中英混排与误报用例 |

### P3 / OBSERVATION
| ID | 内容 |
|---|---|
| P3-8 | `reset_for_retry` 不清 `approved_at`：已批准高风险子任务失败重跑沿用旧批准（`task_service.py:1647-1700`） |
| P3-9 | `resume_after_subtask_approvals` 无条件写 `started_at=now`； approve 与 resume 两段提交间崩溃无自愈 |
| P3-10 | `scheduler.py:31` 注释与 enums「审批不改变 BLOCKED」新语义矛盾 |
| P3-11 | `allow_high_risk=True` 在生产代码无任何写入点（仅测试）；`file_write` 等 `risk_level=high` 工具从全部产品路径不可达；`/api/tools/invoke` 固定只读为契约变更（测试已对齐，移动端 `toolInvoke` 常量已无调用方） |
| P3-12 | 进程身份 token 用 `ps -o lstart=`（秒级）；PID 复用且同秒启动的理论误杀窗口极小，无法在隔离环境复现，记录为已知边界 |
| P3-13 | agents 子任务暂停态下任务级 `/approve` 仍可达，造成「已批准」回弹状态显示（无越权） |

---

## 8. 尚未验证的项目与验证限制

1. 按边界要求**未执行真实 Claude/Codex 付费模型端到端调用**；审批/调度链路全部使用 FakeLLM / FakeAdapter / stub 与隔离探针，不能等同于真实 Agent 行为验证。
2. Ubuntu Python 3.11/3.12 门禁未在本机复跑（本机仅 Python 3.12.12 全量 799+3）；以目标 SHA 的 GitHub 原始日志为证据。本地全量 skip 3 与 CI skip 4 的差异来自平台条件（POSIX/macOS 相关 skipif），未逐条比对。
3. Flutter 本机未安装 SDK，移动端仅做代码审查；以同一 SHA 的 `Mobile checks` run（52322691155）success 作为测试证据。
4. 多 worker/多实例并发未实测；P1-2/P1-3 用单进程 SQLite 双 session 交错复现（窗口宽度未量化，但代码层无任何条件更新，属结构性缺陷）。
5. Windows 平台进程组恢复不支持（代码显式限定 POSIX），未验证。
6. macOS 26.7.3 ARM64 未本机复跑（本机 macOS 14.8.9），以 GitHub runner 原始日志为证据；本机复跑 10 项通过。
7. 真实设备 / 生产环境未连接，未使用任何真实用户凭据。

---

## 9. 是否建议 PR #48 从 Draft 转为 Ready

**不建议。保持 Draft。**

阻断项：P1-1（审批策略违反产品原则）、P1-2（迟到批准复活已取消任务）、P1-3（暂停转移覆盖并发取消并写入非法迁移）。

---

## 10. 是否建议合并，以及合并前必须满足的条件

**不建议合并。**

合并前必须满足：
1. **修 P1-1**：服务端策略成为唯一审批权威（忽略 `model_requested`，或限定为「与风险文本同时命中」的补充且不作用于只读能力），撤回并重写两个反转测试，恢复「模型不能暂停普通调度」不变式测试；同步提示词说明。
2. **修 P1-2**：任务级 `approve/reject` 路由改为条件 UPDATE（`WHERE status='awaiting_approval'`）并在同一事务写审批记录；或给 `transition` 增加 `expected_status`；补双 session 并发批准/取消回归测试。
3. **修 P1-3**：调度器暂停转移改为条件 UPDATE（`WHERE status='running'`），失败即退出不写状态；补并发取消回归测试。
4. 建议同步处理 P2-4/P2-5（收窄 legacy 整任务匹配与「清理 build 目录」误报）、P2-7（补真并发与误报/漏报用例），并补 `evals`/文档说明风险策略是补充检测而非唯一防线。

修复后重跑清单：
- macOS 专项 10 项（新 SHA）
- `pytest tests/unit_tests tests/integration_tests`（3.11 / 3.12，全量）
- ruff / mypy --strict / codespell
- Flutter analyze + tests
- 双 session 并发探针（任务级 approve vs cancel、暂停转移 vs cancel、子任务批准/恢复 CAS）
- 更新后的 risk_policy / planner 单测与集成测试

---

## 附：报告提交信息

- 报告路径：`reviews/myagent-pr48-hermes-final-verification-20261228/result.md`
- 被验证父提交：`0edd73a297fe3252ac06def341e11d3ab26f948a`
- 本报告提交只新增此文件，位于父提交之上；报告提交 SHA 见提交回执（文件内容无法自引用自身 SHA）。
- 证据（仓库外 scratch，未提交）：原始 CI 日志 `macos_run.log` / `ubuntu_run.log`、本地测试日志、探针脚本与输出。
