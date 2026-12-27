# Issue #50 父任务审批/拒绝竞态修复（PR #55）独立验证报告

**验证者：** Hermes（独立验证）
**协调文件：** `coordination/myagent-issue-50-parent-approval-race-verification-20261228.md`（分支 `coordination/issue-50-parent-race-verify-20261228`，只读）
**待验证 PR：** [#55](https://github.com/shixiong-sun/myAgent/pull/55)（OPEN，base `feat/issue-50-subtask-approval-20261228`）
**验证分支：** `fix/issue-50-parent-approval-race-20261228`
**必须验证 HEAD：** `d83b3277dbd6d020e7df62721360eec929b3b082`
**报告路径：** `reviews/myagent-issue-50-parent-approval-race-20261228/result.md`（提交到协调分支 `coordination/issue-50-parent-race-verify-20261228`）
**验证时间：** 2026-12-28 02:55–03:05 CST（UTC+8）

---

## 1. 最终结论

**PASS WITH OBSERVATIONS（通过，有观察项）**

PR #55 已修复「多审批闸门」父任务竞态：在 FakeLLM/FakeAdapter 隔离应用上，对两个 `requires_approval=true` 子任务同时发起「批准 A + 拒绝 B」真实 HTTP 并发请求，**24/24 轮**均满足：拒绝请求必为 200、父任务最终 `cancelled`、全部子任务 `cancelled`、AgentRun 为空、FakeAdapter 调用数 0、日志中无额外父任务恢复（`awaiting_approval → approved` 仅初始任务级批准 1 次）。单子任务批准/拒绝并发互斥回归（approve/approve、reject/reject、approve/reject 各 4 轮）全部保持 200/409 语义。自动化测试 13 passed，ruff、mypy 通过。真实浏览器同步点击「批准子任务」+「拒绝并取消整个任务」最终任务取消、AgentRun 为空、子任务显示「已拒绝（任务已取消）」。

观察项（不影响核心结论）：批准请求在兄弟子任务被拒绝后仍可能返回 200（响应体明确说明「另一项审批已拒绝，整个任务已取消」，任务要求允许 200/409）；被批准后随任务取消的子任务 UI 文案显示「已单独批准；用户拒绝子任务审批：…」且状态为 cancelled，措辞略矛盾。

---

## 2. A. 版本与环境

| 项目 | 值 |
|---|---|
| 验证分支 | `fix/issue-50-parent-approval-race-20261228` |
| HEAD（克隆实测） | `d83b3277dbd6d020e7df62721360eec929b3b082`（与任务要求精确一致；PR #55 headRefOid 也为此值） |
| 提交历史 | `2b83959` serialize subtask decisions with parent task state、`27fa371` resume subtask approvals with an atomic parent transition、`e8d84bd` finish cleanup for atomically cancelled tasks、`1a9231d` tests concurrent approval and parent cancellation race、`d83b327` validate parent approval state transitions|
| 隔离克隆 | `~/.hermes/cache/scratch/issue50p-verify/repo`（用户仓库外 `git clone --single-branch --branch fix/issue-50-parent-approval-race-20261228`；克隆内 `git status --porcelain` 为空，HEAD 如上） |
| 环境 | macOS 14.8.9；uv 0.10.7（`/opt/homebrew/bin/uv`，另有 `~/.local/bin/uv`）；venv Python 3.12.12；`UV_PROJECT_ENVIRONMENT=~/.hermes/cache/scratch/issue50p-verify/.venv` |
| 改动文件（相对 PR #53 基线） | `src/agent/api/routes/approvals.py`、`src/agent/services/task_service.py`、`src/agent/services/dispatcher.py`、`tests/integration_tests/test_orchestrator_flow.py`（另含已有报告/基线同步提交） |
| 临时数据 | `~/.hermes/cache/scratch/issue50p-verify/data/`：`fake.db`（SQLite）、`checkpoints.db`、`idem.db`、`fake_adapter_calls.jsonl`；`ALLOWED_ROOTS` 指向临时目录 |
| 假模型/假适配器 | `tests.conftest.FakeLLM` 子类（默认返回 2 个 `requires_approval=true` 的 `code_edit` 子任务「并发批准项」「并发拒绝项」；消息含「单子任务」时返回单个审批子任务）+ `tests.fakes.fake_adapter.FakeAdapter(delay=0.05)` 子类（每次 `run()` 追加 jsonl 记录）。**未调用真实 DeepSeek / 真实 Agent CLI / 任何真实凭据** |
| 隔离应用 | `python fake_server.py <data> 8794 <随机令牌>`，uvicorn 127.0.0.1:8794；`ORCHESTRATOR_MODE=agents`、`NOTIFY_CHANNEL=log`、`INSTANCE_LOCK_NAME=issue50p-isolated`、`AGENT_CONFIG_PATH` 为 `write_cli_agents_config` 生成的临时 cli 配置；随机令牌不写入本报告 |

**修复实现要点（只读审查）：**
- `TaskService.approve_subtask(task_id, subtask_id)`：先按 `Task.id=… AND Task.status='awaiting_approval'` 条件更新父任务（与拒绝争用同一行锁；不满足返回 None → 409 `子任务审批已被处理，或任务已不在审批阶段`），再条件更新子任务（`status='blocked' AND requires_approval AND approved_at IS NULL AND task_id=…` → `ready`），失败回滚。
- `TaskService.reject_subtask(task_id, subtask_id, reason)`：同一事务内先把父任务按 `status='awaiting_approval'` 条件更新为 `cancelled`（含 `finished_at`），再把目标子任务更新为 `cancelled` 并记录原因；任一 `rowcount != 1` 回滚返回 None → 409。
- `TaskService.resume_task_after_subtask_approvals(task_id)`：条件更新 `Task` 为 `approved`，`WHERE status='awaiting_approval' AND NOT EXISTS(同任务 requires_approval 且 approved_at IS NULL 且 status='blocked' 的子任务)`；未命中时路由刷新任务状态并返回明确文案（已取消/状态已变化），不再无条件 `transition`。
- `approve_subtask` 路由改为：批准成功后若仍有其他待审批子任务 → 提示「还有 N 个待审批」不恢复；否则调用原子恢复并 `spawn_orchestrated`。
- `dispatcher.cancel_task`：任务已是 `cancelled`（被拒绝路径预先原子标记）时不再提前返回，继续停止活动运行并按 reason 清理子任务/运行。
- `admin.html`：`cancelled` 子任务且 error 以「用户拒绝子任务审批」开头时显示「已拒绝（任务已取消）」。

---

## 3. B. 自动化测试（实际输出）

| 命令 | 退出码 | 结果 |
|---|---|---|
| `uv run pytest tests/integration_tests/test_orchestrator_flow.py -q` | 0 | `.............` **13 passed in 3.55s**（0 failed/skipped） |
| `uv run pytest tests/integration_tests/test_orchestrator_flow.py -v -k "rejecting_one_subtask_cannot_race or concurrent_subtask"` | 0 | **4 passed**, 9 deselected (1.29s)：`test_concurrent_subtask_approvals_only_one_request_succeeds` PASSED、`test_concurrent_subtask_rejections_only_one_request_succeeds` PASSED、`test_concurrent_subtask_approve_and_reject_only_one_decision_wins` PASSED、`test_rejecting_one_subtask_cannot_race_with_approval_to_resume_parent` PASSED |
| `uv run ruff check src/agent/api/routes/approvals.py src/agent/services/task_service.py src/agent/services/dispatcher.py tests/integration_tests/test_orchestrator_flow.py` | 0 | `All checks passed!` |
| `uv run mypy --strict src/` | 0 | `Success: no issues found in 106 source files` |

---

## 4. C. 多审批闸门竞态压力验证（真实 HTTP，24 轮）

**方法**：每轮 `POST /api/chat` 创建含 2 个 `requires_approval=true` 独立子任务（「并发批准项」`s1`、「并发拒绝项」`s2`，无依赖）的任务 → `POST /api/tasks/{id}/approve` 批准任务级计划 → 等待任务回到 `awaiting_approval`（两子任务均 `blocked`、`approved_at=null`）→ 两个线程用 `threading.Barrier(2)` 同步后同时发送：`POST …/subtasks/{s1}/approve` 与 `POST …/subtasks/{s2}/reject`（奇偶轮交换线程启动顺序）→ 等待终态并核对任务/子任务/runs/FakeAdapter 调用数/任务日志。

**逐轮结果（approve 列=子任务 A 批准请求 HTTP；reject 列=子任务 B 拒绝请求 HTTP；`resume/run` = 日志中「awaiting_approval → approved」与「approved → running」出现次数，分别为 1 表示只有初始任务级批准一次、无比意外恢复）：**

| 轮次 | 任务 ID | approve | reject | 父任务终态 | 子任务终态(A/B) | AgentRun | 适配器增量 | resume/run | 判定 |
|---|---|---|---|---|---|---|---|---|---|
| 0 | `task_8a59b4f9031744e2` | 200 | 200 | cancelled | cancelled/cancelled | 0 | +0 | 1/1 | OK |
| 1 | `task_06335d174ea349f0` | 409 | 200 | cancelled | cancelled/cancelled | 0 | +0 | 1/1 | OK |
| 2 | `task_7cedecd4d5ad4d12` | 409 | 200 | cancelled | cancelled/cancelled | 0 | +0 | 1/1 | OK |
| 3 | `task_0eab8b7a31af4df9` | 409 | 200 | cancelled | cancelled/cancelled | 0 | +0 | 1/1 | OK |
| 4 | `task_bb65cff7dd00482e` | 200 | 200 | cancelled | cancelled/cancelled | 0 | +0 | 1/1 | OK |
| 5 | `task_4b96fb6f5a644f23` | 200 | 200 | cancelled | cancelled/cancelled | 0 | +0 | 1/1 | OK |
| 6 | `task_bd182798fc3244b9` | 200 | 200 | cancelled | cancelled/cancelled | 0 | +0 | 1/1 | OK |
| 7 | `task_2722c392595e46d0` | 409 | 200 | cancelled | cancelled/cancelled | 0 | +0 | 1/1 | OK |
| 8 | `task_c40368da27e64ba1` | 200 | 200 | cancelled | cancelled/cancelled | 0 | +0 | 1/1 | OK |
| 9 | `task_50b4934bdaa84611` | 200 | 200 | cancelled | cancelled/cancelled | 0 | +0 | 1/1 | OK |
| 10 | `task_2b9e359e1c5d4085` | 409 | 200 | cancelled | cancelled/cancelled | 0 | +0 | 1/1 | OK |
| 11 | `task_4072a720f6ec4408` | 409 | 200 | cancelled | cancelled/cancelled | 0 | +0 | 1/1 | OK |
| 12 | `task_e3f60a74db4b4563` | 200 | 200 | cancelled | cancelled/cancelled | 0 | +0 | 1/1 | OK |
| 13 | `task_7c3b4e4e18494056` | 409 | 200 | cancelled | cancelled/cancelled | 0 | +0 | 1/1 | OK |
| 14 | `task_7d6ca4d998e14568` | 409 | 200 | cancelled | cancelled/cancelled | 0 | +0 | 1/1 | OK |
| 15 | `task_60452262929b4cd2` | 409 | 200 | cancelled | cancelled/cancelled | 0 | +0 | 1/1 | OK |
| 16 | `task_f4efafd2a5674fab` | 200 | 200 | cancelled | cancelled/cancelled | 0 | +0 | 1/1 | OK |
| 17 | `task_e3f8928ecd234d2f` | 409 | 200 | cancelled | cancelled/cancelled | 0 | +0 | 1/1 | OK |
| 18 | `task_aad5a49206354c47` | 200 | 200 | cancelled | cancelled/cancelled | 0 | +0 | 1/1 | OK |
| 19 | `task_d35e561970324687` | 200 | 200 | cancelled | cancelled/cancelled | 0 | +0 | 1/1 | OK |
| 20 | `task_f0ef7c4c8b654b0c` | 200 | 200 | cancelled | cancelled/cancelled | 0 | +0 | 1/1 | OK |
| 21 | `task_152bf74c75d94494` | 200 | 200 | cancelled | cancelled/cancelled | 0 | +0 | 1/1 | OK |
| 22 | `task_2a533b87ef8c42d9` | 200 | 200 | cancelled | cancelled/cancelled | 0 | +0 | 1/1 | OK |
| 23 | `task_6c7543f969934ead` | 409 | 200 | cancelled | cancelled/cancelled | 0 | +0 | 1/1 | OK |

**汇总：24/24 通过。** reject 全部 200（`已拒绝该子任务，整个任务已取消；其他子任务不会继续执行`）；approve 结果分布 200×13 / 409×11（approve 409 响应体为 `子任务审批已被处理，或任务已不在审批阶段`；approve 200 时响应 message 均为「子任务已批准，还有 1 个待审批」）。所有轮次父任务终态均为 `cancelled`、两个子任务均为 `cancelled`、AgentRun 0、FakeAdapter 增量 0；日志中「awaiting_approval → approved」与「approved → running」各只出现 1 次（初始任务级批准），**未出现任何因审批列表暂时变空而恢复父任务、启动 Agent 的情况**。服务端日志无 error/traceback/locked。

### 4.1 单子任务并发回归（各 4 轮）

| 场景 | 轮数 | HTTP 状态码分布 | 终态/校验 | 结果 |
|---|---|---|---|---|
| 同一子任务 approve + approve | 4 | 4 轮均为 [200, 409] | 每轮任务 `succeeded`、子任务 `completed`、`approved_at` 非空、1 个 AgentRun、FakeAdapter 增量 +1 | 4/4 OK |
| 同一子任务 reject + reject | 4 | 4 轮均为 [200, 409] | 每轮任务 `cancelled`、子任务 `cancelled`、`approved_at=null`、AgentRun 0、FakeAdapter 增量 0 | 4/4 OK |
| 同一子任务 approve + reject | 4 | 4 轮均为 [200, 409] | approve 胜 3 轮（`succeeded`/`completed`/1 run/+1 调用）、reject 胜 1 轮（`cancelled`/`cancelled`/0 run/+0 调用），无双重决策 | 4/4 OK |

（详细任务 ID：approve/approve `task_0a84223d9b5a49eb`、`task_a24a186c90674a2c`、`task_630bb6dd41e247b4`、`task_a353fb8900bf4475`；reject/reject `task_96664c48c26945d1`、`task_3f94850b2be749cd`、`task_7adfcdeb038348cd`、`task_9e522ed287a54f7e`；approve/reject `task_75df4942d8c244fe`、`task_9cb7f9e60ca14674`、`task_f82f4c327ab24fb4`、`task_1ed37def2ae248b0`。）

全局 FakeAdapter 调用总数 = **7**（approve/approve 4 次 + approve/reject 中 approve 胜 3 次；多审批闸门 24 轮与浏览器场景均为 0 次），与 AgentRun 总数一致。

---

## 5. D. 真实浏览器控制台验证

**环境**：真实 Chromium（Hermes browser harness）打开 `http://127.0.0.1:8794/admin`，输入本轮随机令牌保存；使用隔离假应用（FakeLLM/FakeAdapter）。页面注入 fetch 记录器、`window.confirm` 记录器与 `#toast` MutationObserver。

- 在页面「提交新任务」输入「多审批浏览器验证：两个审批子任务」→ 提交（`POST /api/chat` 200）→ 任务 `task_f86fe3d811ac41cc` 停在 `awaiting_approval`，两个子任务 `并发批准项`（`sub_490acd5e0ddf4ab1`）与 `并发拒绝项`（`sub_b89a7ae4ce2f42e8`）。
- 「审批」页真实点击任务级「批准」→ `POST /api/tasks/task_f86fe3d811ac41cc/approve` 200 → 任务详情显示两行子任务均为 `blocked / 等待单独审批；等待子任务级审批`，每行都有「批准子任务」「拒绝并取消整个任务」按钮。
- 在同一 JS 事件循环内分别真实点击：`并发批准项` 行的「批准子任务」按钮 + `并发拒绝项` 行的「拒绝并取消整个任务」按钮（确认框文案实测：`拒绝该子任务将取消整个任务，并停止其他尚未完成的子任务。确认继续？`，确认）。
- 浏览器实测请求（仅 2 个，全部由页面按钮触发）：
  - `POST /api/tasks/task_f86fe3d811ac41cc/subtasks/sub_490acd5e0ddf4ab1/approve` → **200** `{"status":"ready","message":"子任务已批准，但另一项审批已拒绝，整个任务已取消"}`
  - `POST /api/tasks/task_f86fe3d811ac41cc/subtasks/sub_b89a7ae4ce2f42e8/reject` → **200** `{"status":"cancelled","message":"已拒绝该子任务，整个任务已取消；其他子任务不会继续执行"}`
- 页面提示序列：先显示「子任务已批准，但另一项审批已拒绝，整个任务已取消」，随后显示「已拒绝该子任务，整个任务已取消；其他子任务不会继续执行」。
- 刷新后的详情面板：任务 `cancelled`；`并发批准项` 子任务 `cancelled`，审批/说明 `已单独批准；用户拒绝子任务审批：并发拒绝项`；`并发拒绝项` 子任务 `cancelled`，审批/说明 `已拒绝（任务已取消）；用户拒绝子任务审批：并发拒绝项`；操作列均为 `-`；「AGENT 实际运行记录」为「暂无数据」。
- 服务端复核：`runs=[]`，两子任务 `status=cancelled`，任务日志仅：`pending→planning→awaiting_approval → approved → running → awaiting_approval（2 个子任务等待单独审批）→ cancelled`，无额外 `awaiting_approval → approved`、无 `approved → running` 二次出现、无 AgentRun、FakeAdapter 未增加。

---

## 6. 清理与用户原仓库核对

- 已停止隔离假应用（pid 41007；端口 8794 无监听）；已删除本轮创建的隔离克隆、venv、临时 SQLite/日志/脚本与令牌文件；未清理任何原有目录，未触碰用户原有服务/执行器进程。
- 用户原仓库 `/Users/sunchangpeng/myAgent` 验证前后只读快照（`git branch --show-current`、`git rev-parse HEAD`、`git status --porcelain`、`git diff | shasum -a 256`）逐字节一致（`diff` 为空）：分支 `fix/task-recovery-heartbeat-20261210`、HEAD `89ad1e6240f8e9f0375690f03e4df35953919a8f`，原有未提交改动与 diff 摘要保持不变；未执行 checkout/reset/clean/stash/add/commit/pull/merge。
- 克隆内工作区干净（`git status --porcelain` 为空）；本轮只提交了本报告文件到协调分支 `coordination/issue-50-parent-race-verify-20261228`，未提交产品代码或临时文件。

---

## 7. 观察项 / 未覆盖项 / 失败项

**失败项：** 无。

**观察项（不阻断）：**
1. **approve 返回 200 但任务已取消的语义**：多审批闸门批量并发时，若拒绝已把父任务取消，批准请求仍返回 200（`status=ready`），由 `message` 提示「子任务已批准，但另一项审批已拒绝，整个任务已取消」；任务要求允许 approve 返回 200 或 409，行为一致且无副作用。
2. **被批准后随任务取消的子任务文案**：`并发批准项` 最终状态 `cancelled`，但审批/说明列显示「已单独批准；用户拒绝子任务审批：并发拒绝项」——`已单独批准` 描述其审批记录、`cancelled` 描述最终状态，信息虽准确但同格并存略显矛盾；且该子任务的 `error` 被 `cancel_task` 写为兄弟子任务的拒绝原因（`用户拒绝子任务审批：并发拒绝项`），可能让用户误以为它也被拒绝。建议后续区分「因兄弟子任务被拒绝而取消」的文案/原因。
3. 浏览器中两个请求均由同一事件循环快速触发（真实按钮点击，非 API 脚本直调），请求到达服务端的先后顺序不受页面控制，本轮恰好 approve 先返回 200、reject 后返回 200；24 轮 API 压力测试覆盖了两种到达顺序（approve 200×13 / 409×11）。

**未覆盖项：**
- 真实 DeepSeek / 真实 Agent CLI / 生产部署（按边界禁止，全部使用 FakeLLM/FakeAdapter 与临时 SQLite）。
- 3 个及以上审批子任务同时并发、或同一时刻多个批准 + 多个拒绝的组合（本轮按协调要求验证 2 个审批子任务 + 单子任务回归）。
- PostgreSQL 等非 SQLite 数据库下的行锁并发行为（本轮为临时 SQLite，WAL + busy_timeout）。
- 移动端 App 对子任务审批界面的展示与交互。

---

**报告提交：** 本文件通过 GitHub Contents API 仅提交至协调分支 `coordination/issue-50-parent-race-verify-20261228`（提交前 HEAD `cdbfd389819c4bdb3283ff14fc5b0c738c1b01fd`），提交 SHA 与远程回读校验结果见交付回复。
