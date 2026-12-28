# MyAgent PR #56 独立验证报告（Hermes）

**验证者：** Hermes（独立验证）
**仓库：** `shixiong-sun/myAgent`
**PR：** [#56](https://github.com/shixiong-sun/myAgent/pull/56)（`fix/issue-50-approval-dependency-gate-20261228` → `feat/myagent-0.1v-console-20261228`，Ready for review）
**必须验证的 HEAD SHA：** `48f3c9cf2882a9543d49750d9a85f0ee9bb62399`
**报告路径：** `reviews/myagent-pr56-p2-hermes-verification-20261228/result.md`
**验证时间：** 2026-12-28（UTC+8）

---

## 0. 最终结论

**FAIL（一处阻断缺陷：新增集成测试缺一行 import，导致 pytest 与 ruff 门禁在必须验证的 HEAD 上失败；产品代码本身的 P2 修复经静态审查、真实 HTTP 与真实浏览器验证均为正确）**

| 项目 | 结果 |
|---|---|
| 被验证 HEAD | `48f3c9cf2882a9543d49750d9a85f0ee9bb62399`（隔离克隆 detached checkout，`git rev-parse HEAD` 实测一致） |
| P2 修复代码审查（6 项检查点） | 全部符合（§3） |
| `pytest test_orchestrator_flow.py` | **1 failed, 15 passed**（失败即本报告 §6 的阻断缺陷） |
| `pytest test_orchestrated_dispatcher.py` | 22 passed |
| `pytest -q` 全量 | **1 failed, 501 passed, 3 skipped**（失败同上；无 flaky 复现） |
| `ruff check src/ tests/` | **Found 1 error（F821）** |
| `mypy --strict src/` | Success: no issues found in 106 source files |
| 新增测试 `…cannot_be_decided[approve]/[reject]` | **PASSED ×2** |
| 新增测试 `…resumes_when_sibling_gate_is_dependency_blocked` | **FAILED（NameError，缺 import）** |
| PR #55 并发回归 ×5 轮 | 4 个用例每轮全过（4 passed, 12 deselected） |
| 真实 HTTP A/B/C/D | 全部符合预期（§5） |
| 真实浏览器 /admin | 符合预期（§7） |

**阻断项（一处，一行修复）**：`tests/integration_tests/test_orchestrator_flow.py:516` 使用 `get_session_factory` 但函数体内没有 import —— 提交 `c224fe0`（"test: import isolated database session factory"）只给第一个新测试（:439）补了 `from agent.db.session import get_session_factory`，漏掉了第二个新测试 `test_approved_gate_resumes_when_sibling_gate_is_dependency_blocked`。运行即 `NameError`，`ruff` 报 `F821 Undefined name 'get_session_factory'`。**最小修复：在 :516 所在函数体内补同一行 import（与 ：439 完全相同的一行）。** 该行为独立验证按边界不得代改，据实判 FAIL；修复代码逻辑本身已由本报告 §5 场景 D（真实 HTTP）完整验证。

---

## 1. 版本核对与验证环境

- 隔离克隆 `~/.hermes/cache/scratch/pr56-verify/repo`（分支 `fix/issue-50-approval-dependency-gate-20261228`），`git checkout 48f3c9cf2882a9543d49750d9a85f0ee9bb62399`，实测 HEAD 一致，克隆工作区干净（测试运行后 `git status --porcelain` 为空）。
- 相对上一轮验证提交 `85e5217d`（含我方 P2 复核报告 `4f5933d`）的增量：`e9f1ad8`、`a168a33`、`bf79838`、`04051d7`（fix: distinguish dependency-blocked subtasks from approval gates）、`a21fa77`（test: cover dependency-blocked approval guards）、`c224fe0`（test: import isolated database session factory）、`48f3c9c`（refactor: reuse shared approval gate predicate）。
- 改动范围（vs `85e5217d`，不含报告文件）：`src/agent/api/routes/approvals.py` +19−9、`src/agent/services/scheduler.py` +23、`src/agent/services/task_service.py` +32、`src/agent/web/admin.html` +14−4、`tests/integration_tests/test_orchestrator_flow.py` +154。**无 schema 迁移、无新 DB 字段。**
- 环境：macOS 14.8.9；uv 0.10.7（`/opt/homebrew/bin/uv`）；venv Python 3.12.12（`UV_PROJECT_ENVIRONMENT=~/.hermes/cache/scratch/pr56-verify/.venv`）。
- 真实 HTTP/浏览器验证：独立假应用（`FakeLLM` + capability 键控 `FakeAdapter`：`probe_fail` 立即失败、`code_edit` 0.15s 成功）+ 独立 SQLite + 127.0.0.1:8797 + 随机令牌；真实 Chromium 打开 `/admin`。未调用真实模型/真实 Agent/真实凭据，未连接生产环境。

---

## 2. 实际执行的命令与原始结果

| 命令（隔离克隆内，`UV_PROJECT_ENVIRONMENT=<scratch>/.venv`） | 退出码 | 原始输出摘要 |
|---|---|---|
| `uv sync --group dev` | 0 | 依赖同步完成 |
| `uv run pytest tests/integration_tests/test_orchestrator_flow.py -q` | **1** | **`1 failed, 15 passed in 4.13s`**（失败：`test_approved_gate_resumes_when_sibling_gate_is_dependency_blocked`） |
| `uv run pytest tests/unit_tests/test_orchestrated_dispatcher.py -q` | 0 | `22 passed in 3.90s` |
| 新增测试 `-v`（两个新测试单独运行） | **1** | `[approve] PASSED`、`[reject] PASSED`、`[resumes…] FAILED` → `1 failed, 2 passed in 1.12s` |
| `uv run pytest -q`（全量） | **1** | **`1 failed, 501 passed, 3 skipped in 38.73s`**；唯一失败同上（`NameError: name 'get_session_factory' is not defined`，test 文件 :516）；本轮无 flaky 复现 |
| `uv run ruff check src/ tests/` | **1** | **`F821 Undefined name 'get_session_factory' --> tests/integration_tests/test_orchestrator_flow.py:516:16`**（仅此 1 处） |
| `uv run mypy --strict src/` | 0 | `Success: no issues found in 106 source files` |
| `uv run pytest … -k "concurrent_subtask or rejecting_one_subtask_cannot_race"` ×5 | 0 ×5 | 每轮 `4 passed, 12 deselected`（1.26–1.33s）：approve+approve、reject+reject、approve+reject、reject-vs-resume 交叉全部通过 |

日志文件：`pytest_flow.log`、`pytest_unit.log`、`pytest_new.log`、`pytest_full.log`、`ruff.log`、`mypy.log`、`pytest_conc_1..5.log`（验证工作区留存，报告提交后随工作区清理）。

---

## 3. P2 修复代码审查（对照验证任务 §一 的 6 项检查点）

1. **统一闸门判定（scheduler.py:96-115 新增）**：`is_waiting_for_approval(subtask, by_id)` = `requires_approval` ∧ `approved_at is None` ∧ `status == BLOCKED` ∧ **所有 `dependencies` 都存在且 `COMPLETED`**；`waiting_approval_subtasks()` 批量版与 `ready_subtasks()` 同一依赖语义。✅
2. **approve / reject 路由均拒绝依赖失败的 blocked**（approvals.py:155-159 approve、:210-214 reject）：新增 `service.is_subtask_waiting_for_approval(...)` 前置检查 → `409 {"detail":"该子任务尚未到达审批闸门（依赖未完成或上游失败），不能执行子任务审批"}`。✅
3. **TaskService 在父任务 CAS 之后、同一事务内复查依赖**（task_service.py）：`approve_subtask` 与 `reject_subtask` 都在父任务条件 UPDATE（`rowcount==1`）之后 `list_subtasks` 重读 + `is_waiting_for_approval(target)` 复查，不满足则 `rollback` 返回 `None`（→ 409）。✅
4. **`resume_task_after_subtask_approvals` 只统计真正到达闸门的子任务**（task_service.py:834-845）：`pending_ids = pending_subtask_approvals(task_id)`（新口径），EXISTS 增加 `Subtask.id.in_(pending_ids)`；依赖阻塞的兄弟不再阻塞恢复，空闸门时 `in_([])` 使 NOT EXISTS 恒真、正常恢复。✅
5. **admin.html**（:403-430）：新增 `isWaitingForApproval(s)`（与后端同口径，含依赖查表）；审批标签区分 `等待单独审批` / **`依赖阻塞（未到审批闸门）`**；「批准子任务 / 拒绝并取消整个任务」按钮仅在 `isWaitingForApproval(s) && task awaiting_approval` 时渲染。✅（浏览器实证见 §7）
6. **边界漏洞排查**：依赖缺失（dep 不在 by_id）→ `all(...)` 为 False → 409 ✅；依赖 failed/timeout/cancelled → 非 completed → 409 ✅；依赖仍 blocked（无论等待审批还是级联阻塞）→ 非 completed → 409 ✅（链式闸门：上游闸门未批时下游本就是 pending 或级联 blocked，均被正确拒判）；`dependencies` 为空 → `all([])==True` → 正常闸门不受影响 ✅。

**并发安全保留核对**：父任务行条件 UPDATE、批准/拒绝的同事务父子更新、resume 的原子条件 UPDATE 结构全部未动；`cancel_task` 的已取消清理逻辑未动；无迁移、无新字段。✅

---

## 4. 新增测试审查

- `test_dependency_blocked_gated_subtask_cannot_be_decided`（:403-479，参数化 approve/reject）：构造「闸门 + 依赖失败 target」状态后断言两个接口均 409、父任务保持 `awaiting_approval`、target `approved_at` 保持 NULL。**实测 PASSED ×2**。注：该测试在用例内直接通过 `get_session_factory()` 开第二个会话断言 DB 状态（:439 有本函数内的 lazy import，故能跑通）。
- `test_approved_gate_resumes_when_sibling_gate_is_dependency_blocked`（:481-530）：意图为「批准真实闸门后父任务应恢复、依赖失败兄弟不阻塞 resume」。**实测 FAILED**：函数体内使用 `get_session_factory`（:516）但**没有** `c224fe0` 给第一个测试补的那行 import → `NameError`。测试意图的行为本身已由本报告 §5 场景 D 以真实 HTTP 端到端验证成立。

---

## 5. 真实 HTTP 验证（隔离假应用，端口 8797）

注入计划（FakeLLM）：`s_ok 会成功的步骤(code_edit)→completed`、`s_fail 会失败的步骤(probe_fail)→failed`、`s_gate 审批关卡(code_edit, dep=[s_ok], gated)`、`s_target 依赖失败后的审批项(code_edit, dep=[s_fail], gated)`。

| 场景 | 操作 | 实际结果 | 判定 |
|---|---|---|---|
| **A 拒绝依赖失败的 gated**（task `task_7bd9addbfdd841eb`） | `POST …/subtasks/sub_11f4a8ce429d403d/reject` | **HTTP 409** `{"detail":"该子任务尚未到达审批闸门（依赖未完成或上游失败），不能执行子任务审批"}`；父任务仍 **`awaiting_approval`**；兄弟闸门 s_gate 保持 `blocked` + `等待子任务级审批`；父任务未取消；无新增 AgentRun | ✅ 符合 |
| **B 批准依赖失败的 gated**（同任务） | `POST …/subtasks/sub_11f4a8ce429d403d/approve` | **HTTP 409**（同文案）；`approved_at` 仍 **NULL**、status 仍 `blocked`——无「已批准但仍 blocked」混合态 | ✅ 符合 |
| **C 正常闸门批准**（task `task_8b0ba35883aa4a75`） | approve s_gate | **HTTP 200**「子任务已批准，继续调度」→ 父任务恢复并收敛 **`partial`**（s_gate `completed`+approved_at；s_target 仍 blocked 未执行）；runs=3（s_ok/s_fail/s_gate） | ✅ |
| **C2 正常闸门拒绝**（task `task_60eeabddd2cd4645`，单闸门） | reject | **HTTP 200**「已拒绝该子任务，整个任务已取消…」→ 父任务 `cancelled`、子任务 `cancelled`、runs=0 | ✅ |
| **D 恢复调度不卡死**（task `task_accb9106b86e484a`） | 仅批准 s_gate（兄弟 s_target 依赖失败 blocked、未批准） | **HTTP 200**「继续调度」→ 父任务 **未被卡在 `awaiting_approval`**，收敛 `partial`；s_gate 有 run 且 `completed`；**s_target 无任何 run（`target_runs=[]`）、`approved_at` 保持 NULL** | ✅ 符合 |

服务端日志佐证：`任务 … 暂停：1 个子任务等待单独审批`（仅闸门）、恢复后无重复调度；`fake_adapter_calls.jsonl` 各场景计数与 runs 一致（A/B 任务 2 次调用，C/D 3 次）。

---

## 6. 阻断缺陷详情（FAIL 依据）

```
tests/integration_tests/test_orchestrator_flow.py:516:16  F821 Undefined name `get_session_factory`
```

- 运行证据：`NameError: name 'get_session_factory' is not defined`（pytest 与 ruff 双重复现，确定性失败，非 flaky）。
- 根因：`c224fe0` 只在 `test_dependency_blocked_gated_subtask_cannot_be_decided` 内补了 `from agent.db.session import get_session_factory`（:439），第二个新测试 `test_approved_gate_resumes_when_sibling_gate_is_dependency_blocked`（:516 使用）漏补。
- 最小修复（一行，由 PR 作者完成，验证方不代改）：在 `test_approved_gate_resumes_when_sibling_gate_is_dependency_blocked` 内、首次使用前补同一行 `from agent.db.session import get_session_factory`（与 ：439 写法一致）。修复后该文件 ruff 应归零、全量应为 502 passed + 3 skipped 量级。
- 影响：CI（Python 3.11/3.12 的 pytest + lint）在该 HEAD 必失败，PR 不能以此 HEAD 进入 ready/merge。

---

## 7. 浏览器验证（真实 Chromium，隔离实例 /admin）

以场景 A 任务（`task_7bd9addbfdd841eb`，父任务 `awaiting_approval`）为主证据：

1. **子任务行渲染（DOM 实测）**：
   - `sub_6af89d606e6447f2 审批关卡`（blocked，等待审批）：标签 `等待单独审批；等待子任务级审批`，**按钮 = [批准子任务, 拒绝并取消整个任务]** ✅
   - `sub_11f4a8ce429d403d 依赖失败后的审批项`（blocked，依赖失败）：标签 **`依赖阻塞（未到审批闸门）；依赖的子任务未成功：会失败的步骤（failed）`**，**按钮 = []（无批准/拒绝按钮）** ✅
   - 同面板其他任务（C/D）中依赖失败行同样显示 `依赖阻塞（未到审批闸门）` 且无按钮 ✅
2. **真实点击「批准子任务」（s_gate）**：toast 记录器捕获 **`子任务已批准，继续调度`**；页面随后更新为 s_gate `running / 已单独批准`（按钮消失）、s_target 仍 `依赖阻塞（未到审批闸门）` 无按钮；API 终态父任务 `partial`、s_gate `completed`。✅
3. **真实点击「拒绝并取消整个任务」（新单闸门任务 `task_a5c0872ea0614983`）**：`window.confirm` 记录到确认框原文 **`拒绝该子任务将取消整个任务，并停止其他尚未完成的子任务。确认继续？`**；toast **`已拒绝该子任务，整个任务已取消；其他子任务不会继续执行`**；页面任务行更新为 `cancelled`，API 终态父任务 `cancelled`、子任务 `cancelled`（error=`用户拒绝子任务审批：单审批子任务`）、runs=0。✅

（注：控制台无 SSE，依赖 8s 轮询/手动刷新；本轮以「刷新详情/重新加载」后的页面行 + API 终态双重核对。）

---

## 8. PR #55 并发回归

- pytest 并发用例重复 5 轮全部通过（见 §2）：`test_concurrent_subtask_approvals_only_one_request_succeeds`、`test_concurrent_subtask_rejections_only_one_request_succeeds`、`test_concurrent_subtask_approve_and_reject_only_one_decision_wins`、`test_rejecting_one_subtask_cannot_race_with_approval_to_resume_parent`。
- 结构核对：PR #55 的父任务行 CAS、同事务提交、resume 原子条件更新均保留（§3）；新增守卫只做前置校验，不改变竞态语义。
- 结论：**PR #55 并发安全修复未受影响**。

---

## 9. 发现的问题与测试盲区

**问题**：
1. 【阻断】新测试缺 import → pytest/ruff 门禁失败（§6）。
2. 【观察】`is_waiting_for_approval`/`pending_subtask_approvals` 在路由层与事务内的复查读取的是 ORM 快照；依赖的 completed/failed 为终态不可变，不构成竞态，但若未来引入「依赖可重试/状态回退」语义，此处需重新评估。
3. 【观察】`resume_task_after_subtask_approvals` 先取 `pending_ids` 再条件 UPDATE；两步间若有闸门子任务恰好被并发批准，EXISTS 口径仍以 UPDATE 时的 `status='awaiting_approval'` 为准，语义安全（最坏多一次「未恢复」的良性 409/提示），与 PR #55 行为一致。
4. 【观察】admin 详情面板打开时会把同页其他任务的子任务一并渲染进同一段 DOM（本报告 §7 的定位即受此影响）；功能无碍，仅提示后续 UI 重构时留意。

**测试盲区**：
1. 缺「依赖缺失（dep id 不存在）」「依赖 cancelled」「依赖 blocked（链式闸门）」的直测用例——本轮仅静态审查 + 推演覆盖（§3-6），建议补参数化用例。
2. `test_approved_gate_resumes_when_sibling_gate_is_dependency_blocked` 修复 import 前，其后续断言（父任务 partial、target 无 run）未被 pytest 实际执行——本轮以真实 HTTP 场景 D 等价覆盖，但仓库内仍应以修复后的该测试为准。
3. PostgreSQL / 多 worker 进程下审批并发未测（与既往轮次一致）。
4. admin UI 的依赖阻塞行在任务非 `awaiting_approval` 态下的展示未专项断言（本轮仅在 awaiting 态验证）。

---

## 10. 安全边界与清理

- 未修改任何产品源码/配置/文档/测试；被测仓库为仓库外隔离克隆（验证后 `git status --porcelain` 为空，`uv.lock` 未被改写）。
- 假应用仅绑定 127.0.0.1:8797、独立 SQLite、随机令牌不入报告；浏览器为真实 Chromium 会话（session `pr56`），已随验证结束关闭。
- 已停止隔离服务（8797 无监听）；本轮隔离克隆/venv/数据目录在报告提交并回读核对后删除。
- 用户原仓库 `/Users/sunchangpeng/myAgent` 验证前后只读快照逐字节一致（分支 `fix/task-recovery-heartbeat-20261210` @ `89ad1e62`，未提交改动不变）；未执行任何 checkout/reset/stash/pull。
- 本报告经 GitHub Contents API 提交至 `fix/issue-50-approval-dependency-gate-20261228`（提交前 HEAD=`48f3c9cf2882a9543d49750d9a85f0ee9bb62399`），仅新增本报告文件，不改被验证代码；提交后从远程回读 SHA256 核对一致。
