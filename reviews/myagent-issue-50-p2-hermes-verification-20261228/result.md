# MyAgent PR #52 遗留 P2 问题独立复核报告（Hermes）

**验证者：** Hermes（独立复核）
**复核对象：** Codex Review P2 —— “Verify a subtask is blocked for approval before rejecting it”
**仓库 / 分支：** `shixiong-sun/myAgent` @ `feat/issue-50-subtask-approval-20261228`
**复核时 HEAD：** `85e5217d2b369ffb5bb1faa89dfbc85347561a16`（隔离克隆精确检出，detached HEAD 实测一致）
**报告路径：** `reviews/myagent-issue-50-p2-hermes-verification-20261228/result.md`
**复核时间：** 2026-12-28（UTC+8）

---

## 0. 结论速览

| 问题 | 结论 |
|---|---|
| P2 是否真实存在 | **是，已端到端复现**：依赖失败导致 `blocked` 的 `requires_approval=true` 子任务，在父任务 `awaiting_approval` 时可以被 `POST …/subtasks/{sid}/reject` 成功拒绝（HTTP 200），并连带取消整个父任务——尽管该子任务从未到达审批闸门 |
| 是否影响正常批准/拒绝 | 正常闸门（无依赖或依赖已完成）的批准/拒绝不受影响（场景 C/D 回归通过）；修复只需加前置条件，不改 CAS 结构 |
| 是否影响 PR #55 并发安全修复 | **不影响**：修复为纯前置校验（新增「依赖全部完成」判定），父任务行条件更新这一串行化点、同事务提交、原子 resume 全部保留；PR #55 的并发用例（无依赖闸门）在该守卫下恒为真，行为不变 |
| 附带发现 | `approve` 接口与 admin 控制台存在**同一盲区**（对称问题）；BLocked 语义二义性还影响 PR #55 resume 条件的可达路径（见 §4.4） |

---

## 1. 静态审查：BLOCKED 的两种含义与现有判定

### 1.1 状态机与字段（`src/agent/schemas/enums.py`、`src/agent/db/models.py`）

- `SubtaskStatus.BLOCKED = "blocked"`，枚举注释自述二义：**「依赖失败或等待子任务级审批」**（enums.py:123）。
- 子任务表**没有** `blocked_reason` 字段（models.py:362-388），仅有 `requires_approval`、`approved_at`、`dependencies(JSON)`、`status`、`error`。两种 blocked 只能靠 `error` 文案区分：审批闸门写 `等待子任务级审批`（dispatcher.py:545），依赖级联写 `依赖的子任务未成功：<上游（状态）>`（dispatcher.py:596 `_blocked_reason`）。
- 依赖级联判定是**纯函数** `scheduler.blocked_subtasks()`（scheduler.py:112-129）：上游状态 ∈ {failed, timeout, cancelled, blocked}（`_BLOCKING_STATUSES`）即把 pending/ready 的下游置 blocked；级联还会传播（A 失败 → B blocked → 依赖 B 的 C blocked）。

### 1.2 审批路由与服务的现有检查（问题所在）

`src/agent/api/routes/approvals.py`：

- **reject**（:186-226）：只检查 ①父任务 `awaiting_approval` ②`requires_approval` ③`approved_at IS NULL` ④`status == BLOCKED`。**没有检查依赖是否已完成**。
- **approve**（:126-184）：同样的四个检查 + `remaining` 统计 + `resume_task_after_subtask_approvals`。**同样没有依赖检查**。

服务层 `task_service.py`：

- `reject_subtask`（:837-）：条件 UPDATE `WHERE status='blocked' AND requires_approval AND approved_at IS NULL` —— 与路由同一口径，不含依赖条件。
- `approve_subtask`（:774-）：条件 UPDATE 同口径。
- `resume_task_after_subtask_approvals`（:811-）：`NOT EXISTS (requires_approval AND approved_at IS NULL AND status='blocked')` —— 同样把「依赖失败的 blocked」误计为「待审批」。

### 1.3 对照：调度器内部对「等待审批」的定义其实是准确的

`dispatcher._orchestrate_loop` 第 2 步（dispatcher.py:536-558）：

```python
waiting_approval = [st for st in ready_subtasks(subtasks)
                    if st.requires_approval and st.approved_at is None]
```

`ready_subtasks()`（scheduler.py:96-109）要求**依赖全部 completed** 才算 ready —— 这才是「到达审批闸门」的准确定义。审批 API/服务/resume 没有复用这个语义，是 P2 的直接根因。

### 1.4 admin 控制台同病

`src/agent/web/admin.html:404-417`：`approvalState` 与操作按钮条件同样是 `requires_approval && !approved_at && status==='blocked' && task awaiting_approval`，会把依赖阻塞的子任务标成「等待单独审批」并展示「批准子任务 / 拒绝子任务」按钮。

---

## 2. 真实复现（端到端，非构造数据）

### 2.1 验证环境

- 隔离克隆 `~/.hermes/cache/scratch/p52p2-verify/repo` @ `85e5217d`，`uv sync --group dev`（venv Python 3.12.12）。
- 独立假应用（`fake_server.py`）：`FakeLLM`（注入 4 子任务 DAG）+ `ProbeFakeAdapter`（`capability=probe_fail` 立即失败、`code_edit` 0.15s 后成功；不启动子进程、不联网）+ 独立 SQLite（`data3/fake.db`）+ 独立端口 127.0.0.1:8796 + 随机令牌（不外泄）。**未调用真实模型/真实 Agent/真实凭据，未连接生产环境。**
- 基线确认：`uv run pytest tests/integration_tests/test_orchestrator_flow.py tests/unit_tests/test_orchestrated_dispatcher.py -q` → **35 passed in 7.01s**（该 HEAD 既有测试全绿）。

### 2.2 计划（FakeLLM 注入，DAG 如下）

```
s_ok   会成功的步骤          code_edit   deps=[]            requires_approval=false  → completed
s_fail 会失败的步骤          probe_fail  deps=[]            requires_approval=false  → failed
s_gate 审批关卡              code_edit   deps=[s_ok]        requires_approval=true   → 审批闸门
s_target 依赖失败后的审批项    code_edit   deps=[s_fail]      requires_approval=true   → 依赖失败 → blocked
```

### 2.3 场景 A（核心复现）：依赖失败 → blocked → 拒绝被接受

调度交错（服务端日志佐证）：s_fail 先失败 → 循环第 1 步把 s_target 置 `blocked`（`依赖的子任务未成功：会失败的步骤（failed）`）→ s_ok 完成 → 第 2 步把 s_gate 置 `blocked`（`等待子任务级审批`）→ 父任务 `awaiting_approval` 暂停。此时：

| 子任务 | 状态 | requires_approval | approved_at | deps | error |
|---|---|---|---|---|---|
| 会成功的步骤 | completed | false | null | [] | null |
| 会失败的步骤 | failed | false | null | [] | 脚本失败：依赖步骤执行失败 |
| 审批关卡 | **blocked** | true | null | [s_ok] | 等待子任务级审批 |
| **依赖失败后的审批项** | **blocked** | **true** | **null** | **[s_fail(failed)]** | **依赖的子任务未成功：会失败的步骤（failed）** |

操作与结果（task `task_dadc2589865742ce`）：

```
POST /api/tasks/task_dadc2589865742ce/subtasks/sub_5f47b3ad0dcb4f59/reject
→ HTTP 200 {"status":"cancelled","message":"已拒绝该子任务，整个任务已取消；其他子任务不会继续执行"}
```

随后：父任务 `cancelled`；s_target 与**从未到达闸门的 s_gate** 一并被取消（error 均为 `用户拒绝子任务审批：依赖失败后的审批项`）；AgentRun 总数 2（仅 s_ok/s_fail 两次，s_gate/s_target 从未派发）。服务端日志：`任务 task_dadc2589865742ce 与子任务 sub_5f47b3ad0dcb4f59 已原子取消/拒绝`。

**结论：API 错误地接受了针对「依赖阻塞」子任务的审批拒绝，并取消整个父任务。P2 复现成立。** 用户在本应先处理「上游失败/重试」的情况下被诱导做出「放弃整个计划」的决定。

### 2.4 对照场景：同一 DAG、不同交错（s_ok 先完成）时 API 行为正确

早期一次运行（task `task_b18fd6dea12c4b42`）中 s_ok 先完成、循环先暂停在 s_gate，s_fail 的失败发生在暂停之后、级联无人执行，s_target 停在 `pending`。此时拒绝：

```
POST …/subtasks/sub_b2d58e54b3ed4bca/reject → HTTP 409 {"detail":"子任务当前状态是 pending，不在待审批状态"}
```

父任务保持 `awaiting_approval`。**说明该 bug 的触发依赖具体交错**：只有「失败先于闸门暂停」的交错才会产生 blocked 态的依赖阻塞子任务——但该交错完全自然可达（s_fail 先失败即触发），不是人工构造。

### 2.5 场景 B：approve 的对称盲区（附带观察）

task `task_e9d9f26cd0bf4d1d`，同一状态：

```
APPROVE s_target(依赖失败) → HTTP 200 {"status":"ready","message":"子任务已批准，还有 1 个待审批"}
APPROVE s_gate           → HTTP 200 {"message":"子任务已批准，继续调度"}
→ 父任务恢复执行，最终 partial；s_target 被调度器重新置回 blocked（error 再次为 依赖的子任务未成功…），
  且 approved_at 非空 —— 出现「已批准却 blocked」的矛盾展示；s_target 始终未派发（runs=3，仅 s_ok/s_fail/s_gate）。
```

批准路径由调度器的 ready 重算自愈（没有让依赖失败的子任务跑起来），但 API 返回 200「已批准」具有误导性，且产生 `approved_at 非空 + status=blocked` 的混合状态。

### 2.6 场景 C/D：正常闸门回归

| 场景 | 结果 |
|---|---|
| C 无依赖 gated 子任务 reject | HTTP 200，父任务 `cancelled`，行为符合设计 |
| D 无依赖 gated 子任务 approve | HTTP 200「继续调度」，父任务 `succeeded` |

**修复不得破坏这两条路径**（见 §5 测试要求）。

---

## 3. 根本原因

1. **`BLOCKED` 状态语义过载**：审批闸门与依赖级联共用一个状态、无 `blocked_reason` 字段；枚举注释明示「依赖失败或等待子任务级审批」。
2. **审批链路没有复用调度器的准确语义**：调度器判定「等待审批」= `ready_subtasks()`（依赖全 completed）+ gated + 未批准；而 approve/reject 路由、`approve_subtask`/`reject_subtask` 的条件 UPDATE、`resume_task_after_subtask_approvals` 的 NOT EXISTS 都退化为 `status='blocked' AND requires_approval AND approved_at IS NULL`，把依赖阻塞误判为待审批。
3. `error` 文案虽可区分两种 blocked（`等待子任务级审批` vs `依赖的子任务未成功…`），但任何链路都没有使用它，且文案属脆弱契约，不应作为判定依据。

---

## 4. 影响面分析

1. **数据完整性**：拒绝依赖阻塞子任务会连带取消「真正等待审批」的子任务与整个父任务（场景 A），用户意图与系统行为错位。
2. **approve 对称盲区**（场景 B）：依赖失败子任务可被「批准」，产生 `approved_at 非空 + blocked` 混合态；靠调度器重算自愈，不产生错误执行，但 API 语义误导。
3. **PR #55 resume 条件的潜在卡点（推演，未单独复现）**：`resume_task_after_subtask_approvals` 的 `NOT EXISTS (blocked AND 未批准 AND gated)` 同样会匹配依赖阻塞子任务——若某闸门先获批而另一 gated 子任务因依赖失败 blocked，resume 将永远返回 False，父任务停在 `awaiting_approval`，而两个审批接口都会 409/200 混乱。该组合需要专门测试锁定（§5-T4）。
4. **admin UI**（admin.html:411）：对依赖阻塞子任务显示「等待单独审批」并给出批准/拒绝按钮，引导用户做出错误操作。

---

## 5. 推荐的最小修复方案

**核心判定（与调度器同源）**：子任务处于「等待审批」当且仅当 `requires_approval && approved_at IS NULL && status='blocked' && dependencies 全部 completed`（依赖缺失/上游 failed/timeout/cancelled/blocked 均不算到达闸门）。不新增 DB 字段、不改状态机、不改迁移。

1. **`scheduler.py` 增加纯函数**（可复用 `ready_subtasks` 的依赖判定）：
   `def waiting_for_approval(subtask, by_id) -> bool`。
2. **`approvals.py` reject / approve 路由**：在现有 4 项检查后增加依赖完成检查，不满足返回
   `409 {"detail":"该子任务尚未到达审批闸门（依赖未完成或上游失败），不能执行子任务审批"}`。
3. **`task_service.approve_subtask / reject_subtask`**：在事务内（条件 UPDATE 前）读取依赖状态并校验，校验失败返回 `None`（→ 409）。依赖的 completed/failed 均为终态、不可变，因此该校验不引入新竞态；原父任务行条件更新、同事务提交、原子 resume **全部保留**。
4. **`resume_task_after_subtask_approvals`**：NOT EXISTS 条件收紧为「blocked 且未批准 **且依赖全部 completed**」（SQL 侧可用 `NOT EXISTS (… AND NOT EXISTS (deps 未完成))`，或与路由同口径先算后判），避免 §4.3 卡点。
5. **`admin.html`**：按钮条件与展示文案改用同一判定；依赖阻塞的 gated 子任务显示「依赖阻塞（未到审批闸门）」，不显示批准/拒绝按钮。
6. （可选加固）把 `error` 前缀写成结构化字段（`blocked_reason: approval|dependency`）留作后续改进；本轮最小修复不依赖它。

### 修复后必须增加的自动化测试

| # | 测试 | 断言 |
|---|---|---|
| T1 | 依赖失败的 gated 子任务 reject（可用本报告 §2.2 的 DAG + probe_fail 适配器，或直接用 TaskService 构造 blocked+依赖失败状态） | HTTP 409；父任务仍 `awaiting_approval`；s_gate 仍 `blocked`/`等待子任务级审批`；无 AgentRun |
| T2 | 同构造下 approve | HTTP 409；`approved_at` 保持 NULL；无 `approved_at+blocked` 混合态 |
| T3 | 正常闸门（无依赖 / 依赖已 completed）approve / reject 仍 200，父任务分别 `succeeded` / `cancelled`（防回归，等价现有用例 + 显式「依赖已满足」变体） |
| T4 | resume 语义：gate 获批 + 兄弟 gated 子任务依赖失败 blocked → 父任务不停滞也不误恢复，终态可预期（`partial`/`failed`），且不启动依赖失败的子任务 |
| T5 | 保留并继续通过 PR #55 全部并发用例（approve+reject 交叉、approve+approve、reject+reject、单子任务三组合）——守卫加入后无依赖闸门行为不变 |
| T6 | admin UI：依赖阻塞 gated 子任务不渲染审批按钮（如该项目对 HTML 做断言的方式） |

---

## 6. 是否影响 PR #55 的并发安全修复

**不影响。** 理由：

1. PR #55 的并发安全完全建立在「父任务行条件 UPDATE 串行化 + 同事务提交 + 原子 resume 条件更新」上；本修复只**新增前置校验**（依赖完成判定），不触碰这些 CAS 结构与事务边界。
2. 依赖的 completed/failed 是终态，校验结果在事务内稳定，不存在「校验通过后依赖又变化」的窗口；即使并发下依赖刚失败，服务层条件 UPDATE 仍以 status='blocked' 为准，最多多拒绝一次（409），不会产生错误恢复。
3. PR #55 的测试场景子任务均无依赖（或有已完成依赖），守卫恒真，行为逐字节不变。本轮实测：在 `85e5217d`（含 PR #55 合并）上 4 个并发用例重复 5 轮全过、flow+unit 35 passed（见上一轮 PR #55 报告与本轮基线）。
4. 唯一需要同步收紧的是 `resume_task_after_subtask_approvals` 的 NOT EXISTS（§5-4）——这是 PR #55 引入的函数，修复属于**补齐其语义**（把「待审批」定义对齐调度器），不削弱其原子性。

---

## 7. 验证证据清单

- 静态：`enums.py:108-166`（BLOCKED 注释与迁移表）、`models.py:362-388`（无 blocked_reason）、`scheduler.py:17-129`（级联与 ready 判定）、`dispatcher.py:518-558`（两步置 blocked + 暂停）、`approvals.py:126-226`（路由四项检查）、`task_service.py:774/811/837`（条件 UPDATE 口径）、`admin.html:404-417`（UI 同口径）。
- 动态：场景 A/B/C/D 全量状态快照与 HTTP 响应（`probe_result.json`，随报告归档说明保留于验证工作区）；服务端日志关键行（`任务 … 已原子取消/拒绝`、`暂停：1 个子任务等待单独审批`）。
- 测试命令与输出：`uv sync --group dev`；`uv run pytest tests/integration_tests/test_orchestrator_flow.py tests/unit_tests/test_orchestrated_dispatcher.py -q` → `35 passed in 7.01s`。
- 关键任务 ID：复现 A `task_dadc2589865742ce`（target `sub_5f47b3ad0dcb4f59`）；对照 B `task_e9d9f26cd0bf4d1d`；早期 pending 对照 `task_b18fd6dea12c4b42`（409）；回归 C `task_ac611005c47b40b8`、D `task_7400fdbd2f7d4aab`。

## 8. 安全边界与清理

- 未修改任何产品源码/配置/文档；被测仓库为仓库外隔离克隆（工作区干净）；假应用仅绑定 127.0.0.1:8796，独立 SQLite，随机令牌不入报告。
- 已停止隔离服务（8796 无监听）；本轮临时克隆/venv/数据目录已删除。
- 用户原仓库 `/Users/sunchangpeng/myAgent` 验证前后只读快照逐字节一致（分支 `fix/task-recovery-heartbeat-20261210` @ `89ad1e62`，未提交改动不变）；未执行任何 checkout/reset/stash/pull。
- 本报告经 GitHub Contents API 提交至 `feat/issue-50-subtask-approval-20261228`（提交前 HEAD=`85e5217d`），仅新增本报告文件，不改被验证代码。
