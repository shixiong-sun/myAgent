# Issue #50 并发审批修复（PR #53）独立验证报告

**验证者：** Hermes（独立验证）
**协调文件：** `coordination/myagent-issue-50-approval-concurrency-verification-20261228.md`（分支 `fix/issue-50-approval-concurrency-20261228`，只读）
**待验证 PR：** [#53](https://github.com/shixiong-sun/myAgent/pull/53)（draft，base `feat/issue-50-subtask-approval-20261228`）
**验证分支：** `fix/issue-50-approval-concurrency-20261228`
**报告路径：** `reviews/myagent-issue-50-approval-concurrency-20261228/result.md`
**验证时间：** 2026-12-28 02:45–02:50 CST（UTC+8）

---

## 1. 最终结论

**PASS（通过）**

PR #52 报告中发现的并发重复审批问题已修复：在隔离假应用上以真实 HTTP 并发请求验证，并发批准、并发拒绝、批准/拒绝交叉竞态每种场景均**恰好一个 200 + 一个 409**，无重复 AgentRun/重复执行/状态损坏；控制台被拒绝子任务已显示「已拒绝（任务已取消）」；真实浏览器双击「批准子任务」实测一个 200、一个 409 冲突提示。自动化测试、Python ruff、mypy 全部通过。

---

## 2. A. 版本与环境

| 项目 | 值 |
|---|---|
| 待验证分支 | `fix/issue-50-approval-concurrency-20261228` |
| PR #53 headRefOid / 分支远端 HEAD | `ce8ade869898ab2c8a41fa46612cd810f0ee6be6`（一致；验证结束时远端 HEAD 未变） |
| PR #53 状态 | OPEN / draft；base `feat/issue-50-subtask-approval-20261228`（`0db3ea709ad8edcbadde52e050251a2b0dac2e17`） |
| PR 内提交（相对 base） | `98afbda` atomically claim subtask decisions、`973bd26` return conflict for concurrent decisions、`251344d` clarify rejected subtask status、`5d4000f` tests concurrent duplicate decisions、`a25233b` coordination doc、`ce8ade8` tests concurrent approve/reject race |
| 改动文件 | `src/agent/api/routes/approvals.py`（+5/−1）、`src/agent/services/task_service.py`（+50/−8）、`src/agent/web/admin.html`（+4/−1）、`tests/integration_tests/test_orchestrator_flow.py`（+132）、协调文档（+59） |
| 隔离克隆位置 | `~/.hermes/cache/scratch/issue50c-verify/repo`（用户仓库外 `git clone --single-branch --branch fix/issue-50-approval-concurrency-20261228`；克隆内 HEAD=`ce8ade8…`、`git status --porcelain` 为空，未修改任何受跟踪文件） |
| 环境 | macOS 14.8.9；uv 0.10.7（`/opt/homebrew/bin/uv`，另有 `~/.local/bin/uv`）；venv Python 3.12.12；仓库无 `.python-version`（uv 选 3.12.12）；`UV_PROJECT_ENVIRONMENT=~/.hermes/cache/scratch/issue50c-verify/.venv` |
| 临时数据 | `~/.hermes/cache/scratch/issue50c-verify/data/`：`fake.db`（SQLite）、`checkpoints.db`、`idem.db`、`fake_adapter_calls.jsonl`；`ALLOWED_ROOTS` 指向该临时目录 |
| 假模型/假适配器 | `tests.conftest.FakeLLM` 子类（子任务规划器固定返回单个 `requires_approval=true` 的 `code_edit` 子任务「写入演示文件」）+ `tests.fakes.fake_adapter.FakeAdapter(delay=0.05)` 子类（每次 `run()` 追加记录到 jsonl）；**未调用真实 DeepSeek / 真实 Agent CLI / 任何凭据** |
| 隔离应用 | `python fake_server.py <data> 8793 <随机令牌>`，uvicorn 127.0.0.1:8793；`ORCHESTRATOR_MODE=agents`、`NOTIFY_CHANNEL=log`、`INSTANCE_LOCK_NAME=issue50c-isolated`、`AGENT_CONFIG_PATH` 为 `write_cli_agents_config` 生成的临时 cli 配置；令牌随机生成，不写入本报告 |

**修复实现要点（只读审查）：** `TaskService.approve_subtask()` 改为条件 UPDATE（`WHERE id=… AND status='blocked' AND requires_approval=1 AND approved_at IS NULL` → `status=ready, approved_at=now`，`rowcount==1` 才算成功，否则返回 None → 路由 409 `子任务审批已被处理，请刷新后重试`）；新增 `TaskService.reject_subtask()` 同样以条件 UPDATE 原子占有（`status=cancelled`、`error=拒绝原因`），失败返回 None → 409；`cancel_task(reason=…)` 保留取消原因；`admin.html` 对被拒绝子任务显示「已拒绝（任务已取消）」。

---

## 3. B. 自动化检查（实际输出）

| 命令 | 退出码 | 结果 |
|---|---|---|
| `uv run pytest tests/integration_tests/test_orchestrator_flow.py -q` | 0 | `............` **12 passed in 3.44s**（0 failed/skipped） |
| `uv run pytest tests/integration_tests/test_orchestrator_flow.py -v -k concurrent` | 0 | 3 passed, 9 deselected (1.15s)：`test_concurrent_subtask_approvals_only_one_request_succeeds` PASSED、`test_concurrent_subtask_rejections_only_one_request_succeeds` PASSED、`test_concurrent_subtask_approve_and_reject_only_one_decision_wins` PASSED |
| `uv run ruff check src/agent/api/routes/approvals.py src/agent/services/task_service.py src/agent/web/admin.html tests/integration_tests/test_orchestrator_flow.py` | 1 | 失败原因：Ruff 不适用于 HTML（`invalid-syntax: Expected a statement --> src/agent/web/admin.html:1:1 <!DOCTYPE html>`，共 2028 条同类报错）。按任务说明按项目实际配置调整：排除 HTML 后重跑如下 |
| `uv run ruff check src/agent/api/routes/approvals.py src/agent/services/task_service.py tests/integration_tests/test_orchestrator_flow.py` | 0 | `All checks passed!`（项目未配置 HTML lint，admin.html 为无构建单文件页面，不纳入 ruff 属预期） |
| `uv run mypy --strict src/` | 0 | `Success: no issues found in 106 source files` |

---

## 4. C. 并发竞态验证（真实 HTTP，隔离假应用，多轮）

方法：每轮 `POST /api/chat` 创建任务（单个 `requires_approval=true` 子任务）→ `POST /api/tasks/{id}/approve` → 等任务回到 `awaiting_approval`、子任务 `blocked` → 两个线程用 `threading.Barrier(2)` 同步后同时发 HTTP POST → 等待终态 → 核对任务/子任务/runs/FakeAdapter 调用数。

### 4.1 并发批准（approve + approve）× 6 轮

| 轮次 | 任务 ID | HTTP 状态码 | 409 详情 | 最终任务 | 子任务 | approved_at | AgentRun | FakeAdapter 增量 |
|---|---|---|---|---|---|---|---|---|
| 0 | `task_4ea031b587084f22` | 200, 409 | 子任务审批已被处理，请刷新后重试 | succeeded | completed | 有 | 1 | +1 |
| 1 | `task_24de034b2aa740e2` | 200, 409 | 同上 | succeeded | completed | 有 | 1 | +1 |
| 2 | `task_e9bbbf787f3943d2` | 200, 409 | 同上 | succeeded | completed | 有 | 1 | +1 |
| 3 | `task_37c7a9e9d7e341c1` | 200, 409 | 同上 | succeeded | completed | 有 | 1 | +1 |
| 4 | `task_97325c3bef574787` | 200, 409 | 同上 | succeeded | completed | 有 | 1 | +1 |
| 5 | `task_74db00af9b254cc3` | 200, 409 | 同上 | succeeded | completed | 有 | 1 | +1 |

**6/6 通过**：恰好一个 200、一个 409；无重复 AgentRun（每任务 1 个）、FakeAdapter 每个任务只调用 1 次。

### 4.2 并发拒绝（reject + reject）× 6 轮

| 轮次 | 任务 ID | HTTP 状态码 | 最终任务 | 子任务 | approved_at | 拒绝原因 | AgentRun | FakeAdapter 增量 |
|---|---|---|---|---|---|---|---|---|
| 0 | `task_ee2384280aaa4f8a` | 200, 409 | cancelled | cancelled | null | 用户拒绝子任务审批：写入演示文件 | 0 | 0 |
| 1 | `task_3e364620b7aa47dc` | 200, 409 | cancelled | cancelled | null | 同上 | 0 | 0 |
| 2 | `task_a57f4eaf9a644d2f` | 200, 409 | cancelled | cancelled | null | 同上 | 0 | 0 |
| 3 | `task_cdafd0000962490a` | 200, 409 | cancelled | cancelled | null | 同上 | 0 | 0 |
| 4 | `task_195df032e58a4fbe` | 200, 409 | cancelled | cancelled | null | 同上 | 0 | 0 |
| 5 | `task_1773c150e6ef456e` | 200, 409 | cancelled | cancelled | null | 同上 | 0 | 0 |

**6/6 通过**：409 详情均为 `子任务审批已被处理，请刷新后重试`；runs 为空，FakeAdapter 调用数不增加。

### 4.3 批准/拒绝交叉竞态（approve + reject）× 8 轮（奇偶轮交换两线程先后顺序）

| 轮次 | 任务 ID | 发起顺序 | 状态码 | 胜者 | 最终任务 | 子任务 | approved_at | AgentRun | 适配器增量 |
|---|---|---|---|---|---|---|---|---|---|
| 0 | `task_39b1206e91be484b` | approve,reject | 200,409 | approve | succeeded | completed | 有 | 1 | +1 |
| 1 | `task_1c6dcff9a87346e9` | reject,approve | 200,409 | reject | cancelled | cancelled | null | 0 | 0 |
| 2 | `task_a22ce2050a5b4a11` | approve,reject | 200,409 | approve | succeeded | completed | 有 | 1 | +1 |
| 3 | `task_bd2251a5a4504c13` | reject,approve | 200,409 | approve | succeeded | completed | 有 | 1 | +1 |
| 4 | `task_1e98acc595ce45be` | approve,reject | 200,409 | approve | succeeded | completed | 有 | 1 | +1 |
| 5 | `task_a5961ac646d44160` | reject,approve | 200,409 | reject | cancelled | cancelled | null | 0 | 0 |
| 6 | `task_428bcc02c2f94a7d` | approve,reject | 200,409 | reject | cancelled | cancelled | null | 0 | 0 |
| 7 | `task_9c008661f2304991` | reject,approve | 200,409 | reject | cancelled | cancelled | null | 0 | 0 |

**8/8 通过**：胜者分布 approve 4 / reject 4（与发起顺序无关，符合真实竞态）；败者一律 409 `子任务审批已被处理，请刷新后重试`；终态只可能是「succeeded + completed + approved_at 有值 + 1 个 AgentRun + 适配器调用 1 次」或「cancelled + cancelled + approved_at=null + 0 AgentRun + 适配器 0 次」，**未出现双重决策、已取消却带 approved_at、或重复执行**。

### 4.4 顺序重复对照

任务 `task_b89a1d9c007f4236`：首次 reject → 200（`已拒绝该子任务，整个任务已取消…`），终态 cancelled；再次 reject → 409 `任务当前状态是 cancelled，不能拒绝子任务审批`；随后 approve → 409 `任务当前状态是 cancelled，不在子任务审批阶段`。

### 4.5 FakeAdapter 调用总数核对

全轮次 jsonl 行数 = **11** = 并发批准 6 次 + 交叉批准胜者 4 次 + 浏览器双击批准 1 次；所有拒绝/交叉拒绝胜者场景增量均为 0，与 AgentRun 数量逐项一致。服务端日志无 `error/traceback/locked`，无「抢占失败」重复派发记录。

---

## 5. D. 真实浏览器控制台验证

**环境**：真实 Chromium（Hermes browser harness），打开 `http://127.0.0.1:8793/admin`，输入本轮随机令牌保存；使用 FakeLLM/FakeAdapter 隔离应用（非真实 Agent）。页面内注入 fetch 记录器、`window.confirm` 记录器（返回选择并记录文案）与 `#toast` MutationObserver。

### 5.1 拒绝子任务显示「已拒绝（任务已取消）」

- 任务 `task_a2f9e0c7c9f440d1`：页面「提交新任务」输入「浏览器拒绝验证：创建演示文件」→ 提交 →「审批」页点击「批准」→「任务」页「详情」显示 `blocked / 等待单独审批；等待子任务级审批` 及「批准子任务」「拒绝并取消整个任务」按钮。
- 真实点击「拒绝并取消整个任务」：确认框文案 `拒绝该子任务将取消整个任务，并停止其他尚未完成的子任务。确认继续？`（确认）→ `POST /api/tasks/task_a2f9e0c7c9f440d1/subtasks/sub_7dda6924aeee49a5/reject` **200**；toast `已拒绝该子任务，整个任务已取消；其他子任务不会继续执行`；页面刷新后：
  - 任务状态 `cancelled`；子任务状态 `cancelled`，审批/说明列显示 **`已拒绝（任务已取消）；用户拒绝子任务审批：写入演示文件`**，操作列 `-`；「AGENT 实际运行记录」为「暂无数据」；
  - 服务端复核：`runs[]` 为空，子任务 `approved_at=null`、`error=用户拒绝子任务审批：写入演示文件`。

### 5.2 快速双击「批准子任务」

- 任务 `task_311c28097eca4f8e`：页面提交「浏览器并发批准双击验证」→「审批」页批准任务 →「任务」页打开详情，对「批准子任务」按钮在同一事件循环内快速双击（`b.click(); b.click()`）。
- 浏览器实测网络请求（仅 2 个，全部为页面按钮触发的真实请求，非脚本直调 API）：
  - `POST /api/tasks/task_311c28097eca4f8e/subtasks/sub_94ec651248934eab/approve` → **409** `{"detail":"子任务审批已被处理，请刷新后重试"}`（t=…272171）
  - 同 URL → **200** `{"status":"ready","message":"子任务已批准，继续调度"}`（t=…272172）
- 页面提示（MutationObserver 捕获序列）：先显示冲突 toast `子任务审批已被处理，请刷新后重试`（红），随即被成功 toast `子任务已批准，继续调度` 覆盖；随后详情面板刷新为 `已单独批准 / running`，最终 `succeeded`，仅 1 个 AgentRun `run_dd9a550d2b2242ed`（completed，exit_code=0），FakeAdapter 仅调用 1 次。

---

## 6. 清理与用户原仓库核对

- 已停止隔离假应用（pid 11082；端口 8793 无监听）；已删除本轮创建的隔离克隆、venv、临时 SQLite/日志/脚本与令牌文件；未清理任何原有目录，未触碰用户原有服务与执行器进程。
- 用户原仓库 `/Users/sunchangpeng/myAgent` 验证前后只读快照（`git branch --show-current`、`git rev-parse HEAD`、`git status --porcelain`、`git diff | shasum -a 256`）逐字节一致：分支 `fix/task-recovery-heartbeat-20261210`、HEAD `89ad1e6240f8e9f0375690f03e4df35953919a8f`，原有未提交改动保持不变；未执行 checkout/reset/clean/stash/add/commit/pull/merge。
- 只提交并推送本报告文件到 `fix/issue-50-approval-concurrency-20261228`；未提交任何代码或临时文件。

---

## 7. 观察项 / 未覆盖项 / 失败项

**失败项：** 无。

**观察项（不影响结论）：**
1. **双击时冲突提示被成功提示快速覆盖**：并发双击下页面先弹红色冲突 toast「子任务审批已被处理，请刷新后重试」，约 2ms 后被胜出请求的成功 toast 覆盖（MutationObserver 已同时捕获两条）。冲突已明确反馈，但肉眼可能只看到最终成功提示；如需更清晰可对冲突使用更长停留或去重提示。
2. **Ruff 不适用于 `admin.html`**：任务给定的 ruff 命令包含 HTML 文件，Ruff 报 `invalid-syntax`（2028 条）；项目未配置 HTML lint，排除 HTML 后 Python 文件 `All checks passed!`（属工具适用范围问题，非代码缺陷）。
3. **UI 文案与拒绝原因字符串耦合**：`admin.html` 用 `error.indexOf("用户拒绝子任务审批") === 0` 判断显示「已拒绝（任务已取消）」；若后端拒绝原因文案变更，该标签会回落到「需要单独审批」。当前实现下显示正确，建议后续改为基于状态字段而非文案前缀判断。
4. 浏览器双击的两次请求在网络层为同一事件循环内连续发起，实测被正确区分为 200/409；页面在胜出请求返回后会依次执行 `loadOverview → loadTasks → showTask`，详情面板最终状态正确（面板本身仍为快照式，需操作触发刷新，属既有行为）。

**未覆盖项：**
- 真实 DeepSeek / 真实 Agent CLI / 生产环境（按任务边界禁止，全部使用 FakeLLM/FakeAdapter 与临时 SQLite）。
- 同一任务包含**两个及以上**需单独审批子任务时的并发交叉场景（本轮按任务要求验证同一 blocked 子任务的 approve/approve、reject/reject、approve/reject；多子任务并发审批未覆盖）。
- 非 SQLite 数据库（PostgreSQL）下的并发行为（本轮为临时 SQLite）。
- 移动端 App 对子任务审批 API 的并发处理。

---

**报告提交：** 本文件通过 GitHub Contents API 仅提交至 `fix/issue-50-approval-concurrency-20261228`（父提交 `ce8ade869898ab2c8a41fa46612cd810f0ee6be6`），提交 SHA 与远程回读校验结果见交付回复。
