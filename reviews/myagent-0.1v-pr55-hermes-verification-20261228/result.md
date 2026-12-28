# MyAgent PR #55 独立验证报告（Hermes）

**验证者：** Hermes（独立验证）
**仓库：** `shixiong-sun/myAgent`
**PR：** [#55](https://github.com/shixiong-sun/myAgent/pull/55)（Merged into `feat/issue-50-subtask-approval-20261228`）
**必须验证的目标提交 SHA：** `9b4a340a30904b051c8433eb7cd11819556ac698`
**报告路径：** `reviews/myagent-0.1v-pr55-hermes-verification-20261228/result.md`
**验证时间：** 2026-12-28 03:10–03:22 CST（UTC+8）

---

## 0. 最终结论

**PASS WITH OBSERVATIONS（通过，有观察项）**

目标 SHA 精确核对通过；代码审查确认子任务批准/拒绝通过父任务行条件更新串行化、拒绝与父任务取消同事务提交、父任务恢复为条件更新、Dispatcher 不会启动已取消任务；全部自动化检查通过（全量 499 passed / 3 skipped，ruff、mypy clean，4 个并发用例重复 5 轮稳定通过）；独立真实 HTTP + Barrier 并发压测确认多审批闸门 approve+reject 20/20 轮父任务必取消且 0 AgentRun / 0 FakeAdapter 调用，并额外验证了并发「同时批准两个闸门」（10/10 正常恢复执行）、并发「同时拒绝两个闸门」（5/5 一个 200 一个 409）及单闸门回归（9/9）。未发现阻断缺陷、并发竞态或状态不一致风险。观察项包括测试覆盖盲区与 PG 未实测等（见 §7）。

---

## 1. 版本与环境（必须验证的 SHA）

| 项目 | 值 |
|---|---|
| 目标 SHA（要求） | `9b4a340a30904b051c8433eb7cd11819556ac698` |
| 克隆检出 HEAD（实测） | `9b4a340a30904b051c8433eb7cd11819556ac698`（detached HEAD，精确一致） |
| 提交性质 | Merge commit（parents：`48e7a94` + `4925dbc`），合并 PR #55 的 6 个提交：`2b83959`、`27fa371`、`e8d84bd`、`1a9231d`、`d83b327`、`4925dbc` |
| 相对前一轮审查点 `d83b327` 的差异 | 仅 `tests/unit_tests/test_orchestrated_dispatcher.py` 4 处调用点补传 `task_id`（`4925dbc`）；`src/` 产品代码与 `d83b327` 完全一致（`git diff d83b327..9b4a340 -- src` 为空） |
| PR 整体改动（vs `48e7a94`） | 5 文件 +155/−35：`src/agent/api/routes/approvals.py`（+33/−14）、`src/agent/services/task_service.py`（+64/−7）、`src/agent/services/dispatcher.py`（+10/−4）、`tests/integration_tests/test_orchestrator_flow.py`（+58）、`tests/unit_tests/test_orchestrated_dispatcher.py`（+4/−4） |
| 隔离克隆位置 | `~/.hermes/cache/scratch/pr55h-verify/repo`（用户仓库外全新克隆，`feat/issue-50-subtask-approval-20261228` 后 `git checkout 9b4a340…`；克隆内 `git status --porcelain` 为空） |
| 环境 | macOS 14.8.9；uv 0.10.7（`/opt/homebrew/bin/uv`，另有 `~/.local/bin/uv`）；venv Python 3.12.12；`UV_PROJECT_ENVIRONMENT=~/.hermes/cache/scratch/pr55h-verify/.venv` |
| 测试隔离 | 集成/单测使用框架自带 `tmp_path` 独立 SQLite；独立真实 HTTP 探针使用 `~/.hermes/cache/scratch/pr55h-verify/data/fake.db` 临时 SQLite + `FakeLLM` / `FakeAdapter(delay=0.05)`（子类记录调用数），服务绑定 127.0.0.1:8795，随机 API 令牌不写入报告；**未调用真实 DeepSeek / 真实 Agent CLI / 任何真实凭据 / 未连接生产环境** |

---

## 2. 实际执行的命令与真实结果

| # | 命令（在隔离克隆内执行，`UV_PROJECT_ENVIRONMENT=<scratch>/.venv`） | 退出码 | 实际输出摘要 |
|---|---|---|---|
| 1 | `uv sync --group dev` | 0 | 依赖同步完成；venv Python 3.12.12 |
| 2 | `uv run pytest tests/integration_tests/test_orchestrator_flow.py -q` | 0 | `.............` **13 passed in 3.65s** |
| 3 | `uv run pytest tests/unit_tests/test_orchestrated_dispatcher.py -q` | 0 | `......................` **22 passed in 3.96s** |
| 4 | `uv run ruff check src/agent/api/routes/approvals.py src/agent/services/task_service.py src/agent/services/dispatcher.py tests/integration_tests/test_orchestrator_flow.py tests/unit_tests/test_orchestrated_dispatcher.py` | 0 | `All checks passed!` |
| 5 | `uv run mypy --strict src/` | 0 | `Success: no issues found in 106 source files` |
| 6 | `uv run pytest -q`（全量） | 0 | **`499 passed, 3 skipped in 37.78s`**（0 failed；3 skipped 为环境相关跳过项，如 PG 专项需 `XIAOXIAO_PG_URL`） |
| 7 | 并发用例重复运行 ×5：`uv run pytest tests/integration_tests/test_orchestrator_flow.py -q -k "concurrent_subtask or rejecting_one_subtask_cannot_race"` | 0 ×5 | 5 轮均为 `4 passed, 9 deselected`（1.22–1.43s）；用例：`test_concurrent_subtask_approvals_only_one_request_succeeds`、`test_concurrent_subtask_rejections_only_one_request_succeeds`、`test_concurrent_subtask_approve_and_reject_only_one_decision_wins`、`test_rejecting_one_subtask_cannot_race_with_approval_to_resume_parent` |

**签名修复核对（`4925dbc`）**：`grep -rn "approve_subtask(\|reject_subtask(" src tests` 确认产品代码仅 `approvals.py:155`、`approvals.py:212` 两处调用，测试中 4 处（`tests/unit_tests/test_orchestrated_dispatcher.py:331/530/638/677`）均已传入 `(task_id, subtask_id)`，无遗留旧签名调用；单测文件 22 passed 验证。

---

## 3. 关键代码审查结论及证据（逐条回答验证任务）

### 3.1 子任务批准 / 拒绝的并发处理逻辑（审查结论：正确）

- `src/agent/services/task_service.py:774` `approve_subtask(task_id, subtask_id)`：先执行**父任务条件 UPDATE** `UPDATE tasks SET updated_at=now WHERE id=:task_id AND status='awaiting_approval'`（`rowcount!=1` → `rollback` 返回 `None`），随后在**同一事务**执行子任务条件 UPDATE `WHERE id=:subtask_id AND task_id=:task_id AND status='blocked' AND requires_approval=1 AND approved_at IS NULL` → `status='ready', approved_at=now`（`rowcount!=1` → `rollback` 返回 `None`），成功才 `commit`。任何失败路径都回滚父任务更新。
- `task_service.py:837` `reject_subtask(task_id, subtask_id, reason)`：先条件 UPDATE 父任务 `awaiting_approval → cancelled`（含 `finished_at`），再条件 UPDATE 目标子任务 `blocked → cancelled`（写入拒绝原因），两条语句在**同一事务**、最后一次性 `commit`；任一 `rowcount!=1` 则整体回滚返回 `None` → 路由 409。即：不存在「父任务已取消但子任务仍 blocked」或相反的中间可见状态。
- 路由 `src/agent/api/routes/approvals.py:127-184`：批准成功后统计 `remaining`（同任务 `requires_approval AND approved_at IS NULL AND status='blocked'` 的子任务）；仅当 `remaining` 为空才调用 `resume_task_after_subtask_approvals`，返回 `True` 才 `dispatcher.spawn_orchestrated`；若恢复返回 `False` 则 `session.refresh(task)` 并按实际状态给出明确文案（`…另一项审批已拒绝，整个任务已取消` / `…任务状态已变化，请刷新确认`），不再无条件 `transition(task, APPROVED)`。拒绝路由 `approvals.py:187-226` 调用 `reject_subtask` 后调用 `dispatcher.cancel_task(task_id, reason=…)` 完成运行/子任务清理。

### 3.2 父任务状态更新的原子性与事务边界（审查结论：正确）

- 批准：父任务行被条件 UPDATE「触碰」即持有该行写锁，与拒绝争用同一行，从而把同一父任务上的所有审批决策串行化；父任务本身状态未被批准改为 approved（仅 `updated_at`），真正的 `awaiting_approval → approved` 由 `resume_task_after_subtask_approvals`（`task_service.py:811-836`）以**单条条件 UPDATE** 完成：`WHERE id=:id AND status='awaiting_approval' AND NOT EXISTS(SELECT 1 FROM subtasks WHERE task_id=:id AND requires_approval=1 AND approved_at IS NULL AND status='blocked')`，`rowcount==1` 才算恢复成功并发布事件，随后才 `spawn_orchestrated`。
- 拒绝：父任务 `awaiting_approval → cancelled` 与子任务 `blocked → cancelled` 在同一 DB 事务提交（§3.1），提交后才调用 `dispatcher.cancel_task`。
- `dispatcher.cancel_task`（`dispatcher.py:1223-1290`）：任务已是 `cancelled`（由 `reject_subtask` 预先原子标记）时不再提前返回 `任务已是终态`，而是继续：取消活动 adapter 运行 → `asyncio.wait(active, timeout=5)` 等待并取消残留任务 → `cancel_open_runs(task_id, error=reason)` → 将未完成子任务迁移 `cancelled`（带 reason）→ 清理 `_active_runs` 并关闭事件主题。其他终态（succeeded 等）仍返回「任务已是终态，无法取消」。这修复了「父任务已取消导致 Dispatcher 提前退出、活动运行/子任务无人清理」的问题。

### 3.3 拒绝后父任务是否可能被并发批准错误恢复执行（审查结论：不会）

推演所有交错：
1. **拒绝先提交**：父任务变为 `cancelled`。批准请求的父任务条件 UPDATE `WHERE status='awaiting_approval'` 命中 0 行（PG 下等锁释放后重评 WHERE；SQLite 下写锁串行）→ 回滚 → 服务返回 `None` → 409。即使批准请求在拒绝提交前已查到旧状态，也无法通过服务层条件更新。
2. **批准先提交子任务批准（父仍 awaiting）**：此时若另一闸门仍未批准，`remaining` 非空 → 不调用 resume；随后拒绝提交父任务 `cancelled` + 子任务 `cancelled`；即便批准请求走到 resume，条件 UPDATE 因 `status='cancelled'` 命中 0 行 → 返回 False → 不 `spawn_orchestrated`，文案提示任务已取消。
3. **批准先完成全部闸门并 resume 成功**：父任务已是 `approved`（或已被抢占为 `running`）；后续拒绝请求的路由预检 `task.status != awaiting_approval` → 409（不执行 cancel），符合「单一决策获胜」语义。

**实证**：见 §4.1（20/20 轮 reject 均 200 且父任务终态均为 `cancelled`，approve 即使返回 200 其响应文案也未触发调度：所有轮次 AgentRun=0、FakeAdapter 增量 0、任务日志无第二次 `awaiting_approval → approved` / 无 `approved → running`）。

### 3.4 Dispatcher 是否可能启动已取消的任务（审查结论：不会）

- 审批路径下 `spawn_orchestrated` 仅在 `resume_task_after_subtask_approvals` 条件更新成功（`awaiting_approval → approved`，rowcount=1）后调用；父任务已 `cancelled` 时该条件更新必然失败，不会 spawn。
- 调度入口 `dispatch_orchestrated`（`dispatcher.py:456-480`）依赖 `TaskService.claim_for_dispatch`（`task_service.py:262-290`）的原子条件 UPDATE `WHERE id=:id AND status='approved'` → `running`，`rowcount!=1` 直接退出并记录「抢占失败」，因此即便重复 spawn 也只有一个调度者。
- 调度主循环 `_orchestrate_loop`（`dispatcher.py:500-510`）每轮开头 `await service.session.refresh(task)`，`if task.status != RUNNING: return`，取消后不会再派发后续子任务。
- `reject_subtask` 提交后**从未**调用 `spawn_orchestrated`；`cancel_task` 会停止活动运行并取消未完成子任务。
- **实证**：§4.1 20 轮、§4.3 5 轮及 §4.4 拒绝回归中，所有拒绝场景 `AgentRun=0`、`FakeAdapter 调用增量=0`、任务终态 `cancelled`、所有子任务 `cancelled`；服务端日志 0 条 error/traceback。

### 3.5 并发测试是否真正覆盖竞态（审查结论：基本覆盖，强度有限）

- 4 个并发用例（`tests/integration_tests/test_orchestrator_flow.py:211-397`）均用 `asyncio.gather(client.post(...), client.post(...))` 对 ASGITransport 并发发起两个请求，是**事件循环内真实并发协程**（在 `await` 点交错，能触发「两者都在提交前读到旧状态」的竞态窗口），不是顺序执行。`test_rejecting_one_subtask_cannot_race_with_approval_to_resume_parent` 断言并发后 `reject == 200`、`approve ∈ {200,409}`、终态 `cancelled`、全部子任务 `cancelled`、runs 为空、FakeAdapter 未调用恰好覆盖 P1 场景。
- 局限：① 未使用 barrier/多线程强制同时到达，交错程度依赖事件循环调度；② 新增用例只覆盖「单子任务 reject+approve 并发」和「双子任务 approve+reject 并发」，未覆盖「两个闸门同时批准」「两个闸门同时拒绝」；③ 未在 PostgreSQL / 多 worker 进程下测。为补足，本轮独立验证使用**真实 uvicorn HTTP + 线程 Barrier 同步**做了多轮压测（§4），其中「两个闸门同时批准」10/10 正常恢复、2 个 AgentRun，「两个闸门同时拒绝」5/5 为 200/409，多轮交叉竞态 20/20 无执行。

---

## 4. 独立并发 Stress 验证（真实 HTTP，临时 SQLite + FakeLLM / FakeAdapter，端口 8795）

方法：每轮 `POST /api/chat` 创建任务 → `POST /api/tasks/{id}/approve` 批准任务级计划 → 等任务回到 `awaiting_approval`、子任务均 `blocked`/`approved_at=null` → 两个线程 `threading.Barrier(2)` 同步后同时 POST 子任务操作（奇偶轮交换线程启动顺序）→ 等终态，查询任务/子任务/runs/日志并核对 FakeAdapter 调用行数。

### 4.1 双审批闸门：approve(A) + reject(B) 并发 × 20 轮（目标场景）

| 轮次 | 任务 ID | approve | reject | 父任务终态 | 子任务终态(A/B) | AgentRun | 适配器增量 | 判定 |
|---|---|---|---|---|---|---|---|---|
| 0 | `task_c7e5d8d1b2734653` | 200 | 200 | cancelled | cancelled/cancelled | 0 | +0 | OK |
| 1 | `task_445303652d1749b4` | 409 | 200 | cancelled | cancelled/cancelled | 0 | +0 | OK |
| 2 | `task_8f8ef504fa9546b6` | 200 | 200 | cancelled | cancelled/cancelled | 0 | +0 | OK |
| 3 | `task_d49cf76863354e70` | 409 | 200 | cancelled | cancelled/cancelled | 0 | +0 | OK |
| 4 | `task_0dd47fe6387b4e68` | 409 | 200 | cancelled | cancelled/cancelled | 0 | +0 | OK |
| 5 | `task_5a729140542142e2` | 409 | 200 | cancelled | cancelled/cancelled | 0 | +0 | OK |
| 6 | `task_22d15004f54e4420` | 200 | 200 | cancelled | cancelled/cancelled | 0 | +0 | OK |
| 7 | `task_c8c26821b9984668` | 409 | 200 | cancelled | cancelled/cancelled | 0 | +0 | OK |
| 8 | `task_bc87acf00cdc4173` | 200 | 200 | cancelled | cancelled/cancelled | 0 | +0 | OK |
| 9 | `task_c4951bb2765c4142` | 409 | 200 | cancelled | cancelled/cancelled | 0 | +0 | OK |
| 10 | `task_66666a2bb4524341` | 200 | 200 | cancelled | cancelled/cancelled | 0 | +0 | OK |
| 11 | `task_5a97b6e217074f5c` | 409 | 200 | cancelled | cancelled/cancelled | 0 | +0 | OK |
| 12 | `task_38643a3428e44b4d` | 200 | 200 | cancelled | cancelled/cancelled | 0 | +0 | OK |
| 13 | `task_5d2656790c0d459b` | 409 | 200 | cancelled | cancelled/cancelled | 0 | +0 | OK |
| 14 | `task_643a64fdcd4d4405` | 200 | 200 | cancelled | cancelled/cancelled | 0 | +0 | OK |
| 15 | `task_9d3875ec843b42a7` | 200 | 200 | cancelled | cancelled/cancelled | 0 | +0 | OK |
| 16 | `task_509ceb78662b4f2a` | 200 | 200 | cancelled | cancelled/cancelled | 0 | +0 | OK |
| 17 | `task_9687ba1a5cfc449d` | 200 | 200 | cancelled | cancelled/cancelled | 0 | +0 | OK |
| 18 | `task_7ffb01e77ad1460f` | 200 | 200 | cancelled | cancelled/cancelled | 0 | +0 | OK |
| 19 | `task_fbaf1a0f2fda4af4` | 409 | 200 | cancelled | cancelled/cancelled | 0 | +0 | OK |

**20/20 通过**：reject 全部 200（`已拒绝该子任务，整个任务已取消；其他子任务不会继续执行`）；approve 200×11 / 409×9（409 响应 `子任务审批已被处理，或任务已不在审批阶段`；200 响应 message 为「子任务已批准，还有 1 个待审批」或「…另一项审批已拒绝，整个任务已取消」）。每轮父任务终态 `cancelled`、两子任务均 `cancelled`、`AgentRun=0`、FakeAdapter 增量 0。

### 4.2 双审批闸门：approve(A) + approve(B) 并发 × 10 轮（额外边界：两闸门同时批准）

| 结果 | 次数 | 说明 |
|---|---|---|
| HTTP `[200, 200]` | 10/10 | 两子任务均获批（approved_at 均非空）；父任务全部恢复调度并最终 `succeeded`；每任务 `AgentRun=2`、FakeAdapter 增量 +2；无一轮遗留 `awaiting_approval`（stuck=0） |
| 响应 message 分布 | 「子任务已批准，继续调度」×10、「子任务已批准，还有 1 个待审批」×8、「子任务已批准，任务状态已变化，请刷新确认」×2 | 反映两请求交错：仅一个请求赢得 `resume_task_after_subtask_approvals`，另一请求收到 200 但文案说明状态已变化（由兄弟请求完成恢复），无重复恢复/重复调度 |

任务 ID：`task_428a87817f85454c`、`task_2ebfac65fecc4f30`、`task_804629e59a4d478e`、`task_b6d9969272b04362`、`task_2567aff246794acc`、`task_183eaf4cc1984389`、`task_5181add705db4ab1`、`task_387c8bed31e245a3`、`task_985b861f89814df0`、`task_53aaf24893254533`。

### 4.3 双审批闸门：reject(A) + reject(B) 并发 × 5 轮

5/5 均 `[200, 409]`，任务 `cancelled`、两子任务 `cancelled`、runs=0、FakeAdapter 增量 0（`task_e19027830b4048f3`、`task_b2fbc82f44184698`、`task_978cdbee53794a20`、`task_394b79c251654292`、`task_770a5fbc5abd44ae`）。

### 4.4 单闸门回归 × 3 轮 each

| 场景 | 结果 | 观察 |
|---|---|---|
| approve+approve | 3/3 `[200,409]` | 任务 `succeeded`、子任务 `completed`、1 AgentRun、适配器 +1 |
| reject+reject | 3/3 `[200,409]` | 任务/子任务 `cancelled`、0 AgentRun、适配器 +0 |
| approve+reject | 3/3 `[200,409]` | approve 胜 2 轮（succeeded/1 run/+1）、reject 胜 1 轮（cancelled/0 run/+0），无双重决策 |

（任务 ID：`aa` `task_af25863da8f74ea8`、`task_ac0a90adbb1247b2`、`task_330641cb73244c47`；`rr` `task_e9eef6b8e77d40fd`、`task_d68898719df54630`、`task_7d62086684854a9d`；`ar` `task_b4cae528f7b143c3`、`task_edcdcce3732f4cf5`、`task_daef6c8c34f24bf5`。）

**FakeAdapter 调用数核对**：完整一轮探针各场景增量合计 = **25**（approve_both 20 + 单闸门 approve 胜 3 + 单闸门交叉 approve 胜 2 + 所有拒绝/竞态取消 0），与 AgentRun 总数一致；jsonl 文件实际总行数 27，多出的 2 行为首个探针脚本中途因断言笔误中断前已完成的一轮 approve_both（任务 `task_428a87817f85454c` 同型场景），仍归因于批准执行，非拒绝场景泄漏。服务端日志 0 条 error/traceback。

---

## 5. 发现的问题

**阻断问题：无。未发现并发竞态或状态不一致可复现路径。**

实现层面已验证的四项关键修复点（对应 PR 描述）：
1. 父任务 `awaiting_approval` 在批准/拒绝子任务前被数据库条件更新认领（串行化点）；
2. 拒绝在**同一事务**提交父任务 `cancelled` 与目标子任务 `cancelled`；
3. 父任务恢复 `approved` 为条件更新（仍 awaiting 且不存在未批准的 blocked 审批子任务）；
4. `dispatcher.cancel_task` 对已原子取消的父任务仍完成停止运行与清理。
另：`4925dbc` 修复了全部 4 处 `approve_subtask` 旧签名单测调用，无遗留。

---

## 6. 测试覆盖盲区

1. **并发测试无强制同时到达**：pytest 并发用例用 `asyncio.gather` + ASGITransport，无 barrier；交错由事件循环驱动，强度弱于真实多线程 HTTP（本轮用线程 Barrier 补测）。
2. **缺多闸门 approve+approve / reject+reject 用例**：仓库自动化测试只有「单子任务 approve+approve」「单子任务 reject+reject」「单子任务 approve+reject」「双闸门 approve+reject」；本轮探针补测了双闸门同时批准（10/10）与同时拒绝（5/5），未纳入仓库测试。
3. **数据库方言**：全部在 SQLite（临时文件）验证；PostgreSQL 行锁 / READ COMMITTED 下并发行为未实测（逻辑上条件 UPDATE 语义一致，但未验证）。
4. **多进程 / 多 worker**：未验证多 uvicorn worker 或双实例共享库下的审批竞态（依赖 DB 条件更新，推理应成立，未实测）。
5. **3 个及以上审批闸门同时并发、取消 API 与子任务审批并发**：未覆盖。
6. **浏览器 / 前端交互**：本次任务未要求，未在本轮重复执行（上一轮已单独验证 UI 按钮与确认框）。

---

## 7. 观察项

1. `approve_subtask` 路由的 `remaining` 统计是提交后的独立 `SELECT`，且「是否恢复父任务」分两步：`remaining` 检查 + `resume_task_after_subtask_approvals` 条件更新。最终一致性由第二步的原子条件更新兜底，因此即使 `remaining` 读到过期数据也不会错误恢复已取消任务；双闸门并发批准时其中一个请求得到「任务状态已变化，请刷新确认」文案属预期提示，不是误报成功（状态确已批准，恢复由并发请求完成）。实测 10/10 正常执行。
2. 双闸门同时批准场景中，两个请求均为 200 且每个各生成 1 个 AgentRun（共 2 个），FakeAdapter 调用 2 次——是正常执行两个已批准子任务，不是重复执行。
3. `dispatcher.cancel_task` 对「已经是 cancelled 的任务」仍执行清理，职责集中；其他终态（succeeded/partial/failed/rejected）仍拒绝取消，符合设计。

---

## 8. 清理与用户原仓库核对

- 已停止本轮隔离假应用（pid 62747；端口 8795 无监听）；已删除本轮创建的隔离克隆、venv、临时数据库/日志/脚本与随机令牌文件；未清理任何原有目录，未触碰用户服务或凭据。
- 用户原仓库 `/Users/sunchangpeng/myAgent` 验证前后只读快照（`git branch --show-current`、`git rev-parse HEAD`、`git status --porcelain`、`git diff | shasum -a 256`）逐字节一致（`diff` 为空）：分支 `fix/task-recovery-heartbeat-20261210`、HEAD `89ad1e6240f8e9f0375690f03e4df35953919a8f`，原有未提交改动与 diff 摘要不变；未在用户原仓库执行任何 checkout/reset/clean/stash/add/commit/pull/merge。
- 隔离克隆工作区干净，未修改产品代码/配置/文档；只提交了本报告文件到 `feat/issue-50-subtask-approval-20261228`（在 `9b4a340` 之后新增报告提交，不改动被验证代码）。

---

**报告提交：** 本文件通过 GitHub Contents API 提交至 `feat/issue-50-subtask-approval-20261228`（提交前 HEAD=`9b4a340a30904b051c8433eb7cd11819556ac698`），提交 SHA 与远程回读校验见交付回复。
