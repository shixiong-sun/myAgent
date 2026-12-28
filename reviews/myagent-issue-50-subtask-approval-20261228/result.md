# Issue #50 子任务级审批独立验证报告

**验证者：** Hermes（独立验证）
**协调文件：** `coordination/myagent-issue-50-subtask-approval-verification-20261228.md`（分支 `coordination/issue-50-subtask-approval-verify-20261228`，只读）
**待验证 PR：** [#52](https://github.com/shixiong-sun/myAgent/pull/52)（draft，base `feat/myagent-0.1v-console-20261228`）
**待验证分支：** `feat/issue-50-subtask-approval-20261228`
**报告路径：** `reviews/myagent-issue-50-subtask-approval-20261228/result.md`
**验证时间：** 2026-12-28 02:38–02:44 CST（UTC+8）

---

## 1. 最终结论

**PASS WITH OBSERVATIONS（通过，有观察项）**

PR #52 在控制台任务详情中展示子任务级审批状态/原因/操作入口，真实浏览器点击「批准子任务」走 `POST /api/tasks/{task_id}/subtasks/{subtask_id}/approve` 后调度继续并成功完成；点击「拒绝并取消整个任务」出现二次确认，确认后走 `POST .../subtasks/{subtask_id}/reject`，父任务与所有未完成子任务安全收尾为 `cancelled`，被拒绝子任务未创建 AgentRun、FakeAdapter 未被调用；顺序重复/过期/错误 ID 请求均返回 404/409。自动化测试、ruff、mypy 全部通过。

观察项（不阻断核心功能，详见 §8）：**并发（同一瞬间）重复点击批准/拒绝时两次请求都返回 200 成功**（串行重复为 409；调度 CAS 拦截了第二次派发，未产生重复执行/状态损坏）；新增自动化测试只覆盖拒绝路径与顺序重复拒绝，未覆盖批准路径 409 与并发重复请求。

---

## 2. 代码版本与隔离

| 项目 | 值 |
|---|---|
| 待验证分支 | `feat/issue-50-subtask-approval-20261228` |
| PR #52 headRefOid | `fc0da8cf97942a8714cecda7786d3d65169a119e` |
| 分支远端 HEAD（验证前/后） | `fc0da8cf97942a8714cecda7786d3d65169a119e`（两者一致） |
| 基线（分支起点） | `a263cc0`（R3 报告提交）；本 PR 新增 5 个提交：`4e836c6`、`b92d761`、`266f32c`、`9d74f77`、`fc0da8c` |
| 改动范围 | 4 文件 +145/−7：`src/agent/api/routes/approvals.py`、`src/agent/services/dispatcher.py`、`src/agent/web/admin.html`、`tests/integration_tests/test_orchestrator_flow.py` |
| 隔离克隆位置 | `~/.hermes/cache/scratch/issue50-verify/repo`（仓库外 `git clone --single-branch --branch feat/issue-50-subtask-approval-20261228`；克隆内 HEAD=`fc0da8c…`、`git status --porcelain` 为空） |
| 环境 | macOS 14.8.9；uv 0.10.7（`/opt/homebrew/bin/uv`）；venv Python 3.12.12（`.python-version`=3.12.12）；`UV_PROJECT_ENVIRONMENT=~/.hermes/cache/scratch/issue50-verify/.venv` |
| 临时数据库/数据 | `~/.hermes/cache/scratch/issue50-verify/data/fake.db`（SQLite）、`checkpoints.db`、`idem.db`、`fake_adapter_calls.jsonl`；`ALLOWED_ROOTS` 指向同一临时目录 |
| 假模型/假适配器 | `tests.conftest.FakeLLM`（子类化：消息含「拒绝验证」时产出单个 `requires_approval=true` 子任务，否则使用仓库自带的 2 子任务计划 S1 code_analysis / S2 code_edit requires_approval）+ `tests.fakes.fake_adapter.FakeAdapter(delay=0.05)`（子类化记录每次 `run()` 调用到 jsonl）；**未调用真实 DeepSeek API、未启动真实 Claude/Codex/Hermes CLI** |
| 隔离应用启动 | `python fake_server.py <data> 8792 <随机令牌>`（`create_app()` + uvicorn 127.0.0.1:8792，`ORCHESTRATOR_MODE=agents`、`NOTIFY_CHANNEL=log`、`INSTANCE_LOCK_NAME=issue50-isolated`、`AGENT_CONFIG_PATH` 指向临时 cli 配置 `tests.conftest.write_cli_agents_config`）；API 令牌为本轮随机生成，不记录在报告 |
| 清理 | 验证后已停止隔离服务（pid 99078，端口 8792 无监听）；已删除本轮创建的隔离克隆、venv、临时数据库、假适配器调用日志、脚本与令牌文件；未清理任何原有目录 |

---

## 3. 自动化测试（实际输出）

| 命令 | 退出码 | 结果 |
|---|---|---|
| `uv run pytest tests/integration_tests/test_orchestrator_flow.py -q` | 0 | `.........` **9 passed in 2.93s**（0 failed, 0 skipped） |
| `uv run ruff check src/agent/api/routes/approvals.py src/agent/services/dispatcher.py tests/integration_tests/test_orchestrator_flow.py` | 0 | `All checks passed!` |
| `uv run mypy --strict src/` | 0 | `Success: no issues found in 106 source files` |

测试文件中与 Issue #50 相关的用例：`test_chat_approve_orchestrate_end_to_end`（既有：任务批准→S1 执行→S2 待子任务审批→子任务批准→全部成功）、`test_rejecting_approval_gated_subtask_cancels_task_without_agent_run`（本 PR 新增：拒绝→父任务 cancelled、子任务保留拒绝原因、runs 为空、FakeAdapter 未调用、重复拒绝 409）。

---

## 4. C. 子任务批准（API 验证，隔离假应用，真实 HTTP）

任务 `task_ac01c6e3f7a54660`（`POST /api/chat` 200，计划 `s1 分析现状/code_analysis` + `s2 实现改动/code_edit requires_approval=true`）：

1. `POST /api/tasks/{id}/approve` → 200 `{"decision":"approve","status":"approved"}`。
2. 等待任务回到 `awaiting_approval`：`GET /api/tasks/{id}/subtasks` 返回
   - `sub_e0ae96337ea44ebe`：`status=completed`、`requires_approval=false`、`approved_at=null`、`agent_id=claude_code`
   - `sub_51b73c941edd4817`：`status=blocked`、`requires_approval=true`、**`approved_at=null`**、`error="等待子任务级审批"`（字段 `requires_approval`/`approved_at`/`status`/`error` 审批原因齐全）。
3. `POST /api/tasks/task_ac01c6e3f7a54660/subtasks/sub_51b73c941edd4817/approve` → **200** `{"status":"ready","message":"子任务已批准，继续调度"}`。
4. 父任务恢复调度：终态 `succeeded`；两个子任务均 `completed`，被批准子任务 `approved_at=2026-12-27T18:41:47.231867`、`agent_id=codex`。
5. AgentRun：`run_a1ba349ebff3497e`（claude_code，completed，exit_code=0）、`run_8e86b4e121aa43e5`（codex，completed，exit_code=0）。
6. 异常/重复请求（全部符合预期）：

| 场景 | 请求 | HTTP | 响应 |
|---|---|---|---|
| 重复批准（顺序，任务已 succeeded） | POST …/subtasks/sub_51b7…/approve | 409 | `任务当前状态是 succeeded，不在子任务审批阶段` |
| 批准不存在任务 | POST /api/tasks/task_doesnotexist/subtasks/sub_x/approve | 404 | `任务不存在` |
| 批准不存在子任务 | POST …/subtasks/sub_doesnotexist/approve | 404 | `子任务不存在` |
| 批准不需要审批的子任务（任务已终态） | POST …/subtasks/sub_e0ae…/approve | 409 | `任务当前状态是 succeeded，不在子任务审批阶段` |
| 拒绝已批准子任务 | POST …/subtasks/sub_51b7…/reject | 409 | `任务当前状态是 succeeded，不能拒绝子任务审批` |
| 拒绝已完成任务 | POST …/subtasks/sub_51b7…/reject | 409 | `任务当前状态是 succeeded，不能拒绝子任务审批` |

---

## 5. D. 子任务拒绝（API 验证，隔离假应用，真实 HTTP）

任务 `task_3c335701ac3a4001`（`POST /api/chat` 200，消息含「拒绝验证」→ 单个 `requires_approval=true` 子任务 `sub_558b00f8099b4f59` 写入演示文件）：

1. `POST /api/tasks/{id}/approve` → 200；任务暂停 `awaiting_approval`，子任务 `status=blocked`、`approved_at=null`、`error="等待子任务级审批"`。
2. `POST /api/tasks/task_3c335701ac3a4001/subtasks/sub_558b00f8099b4f59/reject` → **200** `{"status":"cancelled","message":"已拒绝该子任务，整个任务已取消；其他子任务不会继续执行"}`。
3. 状态变化（日志）：`awaiting_approval → cancelled`；子任务 `cancelled`，`error="用户拒绝子任务审批：写入演示文件"`（拒绝原因保留）；事件 `subtask_failed 子任务「写入演示文件」已取消`。
4. `GET /api/tasks/{id}/runs` → `[]`（**未创建任何 AgentRun**）；FakeAdapter 调用记录（jsonl 行数）拒绝前 2 → 拒绝后 2（**未增加，未被调用**）。
5. 重复/过期请求：顺序重复拒绝 → 409 `任务当前状态是 cancelled，不能拒绝子任务审批`；拒绝后批准 → 409 `…不在子任务审批阶段`；错误任务 ID 拒绝 → 404 `任务不存在`；不存在子任务 → 409（任务已 cancelled 先行拦截）。
6. **并发重复（观察项）**：另建任务 `task_fad0a8f155cd4ac7`，用两个线程同时发送两次 reject，两次均返回 **200** `已拒绝该子任务，整个任务已取消…`；任务终态仍 `cancelled`、runs 为空；随后顺序第三次 reject 返回 409。

---

## 6. E. 真实浏览器控制台验证

**环境**：真实 Chromium（Hermes browser harness），打开 `http://127.0.0.1:8792/admin`，输入令牌保存；隔离应用使用 FakeLLM/FakeAdapter（未启动真实 Agent、未联网）。在页面注入 fetch 记录器与 `window.confirm` 记录器（记录提示文案与用户选择，不替代页面逻辑）。

### 6.1 批准子任务

- 任务 `task_f6bc3a3fd1964270`：页面「提交新任务」输入「帮我分析并修改代码」→ 点击「提交并生成计划」→ `POST /api/chat` 200，页面显示 `awaiting_approval`、2 个子任务（s1 code_analysis、s2 code_edit 依赖 s1）。
- 「审批」页真实点击「批准」→ `POST /api/tasks/task_f6bc3a3fd1964270/approve` **200** `{"decision":"approve","status":"approved",...}`；子任务 s1 经 FakeAdapter 完成（run_94fb3a6ee3394b5a，exit_code=0，0.1 秒）。
- 「任务」页点击「详情」→ 任务详情子任务表显示：`sub_fb95cb12514345fc 分析现状 completed 无需单独审批 -`；`sub_484c7cdd0e00412b 实现改动 blocked 等待单独审批；等待子任务级审批`，操作列出现按钮 **「批准子任务」「拒绝并取消整个任务」**（与 Issue 验收一致）。
- 真实点击「批准子任务」→ `POST /api/tasks/task_f6bc3a3fd1964270/subtasks/sub_484c7cdd0e00412b/approve` **200** `{"status":"ready","message":"子任务已批准，继续调度"}`；toast 显示该消息；页面自动 `loadOverview → loadTasks → showTask` 刷新：子任务 `已单独批准`、Agent 变为 `codex`、状态 `running` → 最终 `succeeded`，新增 run `run_a9940617051b43ee`（codex，completed，exit_code=0）；终态子任务均 completed。
- **重复点击观察**：在页面同一事件循环内连续两次点击「批准子任务」，两个请求均返回 **200** `子任务已批准，继续调度`（4ms 间隔，见 §8 观察项 1）；服务端日志显示第二次派发被 CAS 拦截（`抢占失败（已被其它调度路径接管）`），最终仅 2 个 run（s1 一个、s2 一个），无重复执行。

### 6.2 拒绝子任务

- 任务 `task_88a0d2c8c7fc49dd`：页面「提交新任务」输入「拒绝验证：创建演示文件」→ `POST /api/chat` 200、`awaiting_approval`、1 个子任务；「审批」页点击「批准」→ `POST .../approve` 200；任务详情显示 `blocked / 等待单独审批；等待子任务级审批` 及两个按钮。
- 真实点击「拒绝并取消整个任务」：
  - **第一次（取消确认）**：页面弹出确认框，文案实测为 `拒绝该子任务将取消整个任务，并停止其他尚未完成的子任务。确认继续？`；选择取消后**没有发出任何 reject 请求**，任务仍为 `awaiting_approval`、按钮仍在。
  - **第二次（确认）**：`POST /api/tasks/task_88a0d2c8c7fc49dd/subtasks/sub_c2bd5141f9ab41f7/reject` **200** `{"status":"cancelled","message":"已拒绝该子任务，整个任务已取消；其他子任务不会继续执行"}`；toast 显示该消息；页面刷新后任务状态 `cancelled`，子任务 `cancelled`、审批/说明列 `需要单独审批；用户拒绝子任务审批：写入演示文件`、操作列 `-`（按钮消失）；「AGENT 实际运行记录」显示「暂无数据」（0 个 AgentRun）。
- FakeAdapter 调用总数整个浏览器阶段为 4（批准场景 2 次；两个拒绝场景 0 次），拒绝前后未增加。

---

## 7. 用户原仓库与清理

- 用户原仓库 `/Users/sunchangpeng/myAgent` 验证前后只读快照（`git branch --show-current`、`git rev-parse HEAD`、`git status --porcelain`、`git diff | shasum -a 256`）逐字节一致：分支 `fix/task-recovery-heartbeat-20261210`、HEAD `89ad1e6240f8e9f0375690f03e4df35953919a8f`，原有未提交改动与 diff 摘要保持不变；未执行任何 checkout/reset/clean/stash/add/commit/pull/merge。
- 隔离克隆内未修改任何受跟踪文件（`git status --porcelain` 为空）；只提交并推送了本报告文件。
- 已清理本轮创建的隔离克隆、venv、临时数据库、临时配置、脚本、令牌文件；已确认隔离服务进程退出、端口 8792 无监听。未删除任何其他目录/服务。

---

## 8. 观察项、未覆盖项与失败项

**失败项：** 无。

**观察项：**
1. **并发重复请求不返回冲突（中等）**：`approve_subtask` / `reject_subtask` 路由的校验（任务/子任务状态、`approved_at`、`status=blocked`）与写操作不是原子的，同一瞬间的两个请求可同时通过校验并都返回 200 成功。实测：页面同时双击「批准子任务」→ 两次 200；两个并发 reject → 两次 200。串行重复（先完成后再次）均正确返回 409。未发现副作用：批准场景由调度器 CAS（`approved → running` 原子抢占）拦截第二次派发，最终 run 数/状态正确；拒绝场景 `cancel_task` 幂等、终态 `cancelled`、runs 为空。与 Issue 验收「重复点击有明确反馈，不误报成功」存在偏差：并发窗口内第二次请求仍收到成功响应。建议用条件 UPDATE（`WHERE status='blocked' AND approved_at IS NULL`，rowcount=1 才算成功）或其他互斥手段，落败方返回 409。
2. **自动化测试覆盖不完全**：本 PR 新增测试只覆盖「拒绝路径 + 顺序重复拒绝 409」；批准路径 409（重复批准/过期状态/错误 ID）与并发重复请求没有自动化测试（本轮由验证脚本和真实浏览器覆盖）。Issue 验收「自动化测试覆盖批准、拒绝、重复操作及状态转换」仅部分满足。
3. **拒绝后文案**：被拒绝子任务的「审批/说明」列显示为 `需要单独审批；用户拒绝子任务审批：写入演示文件`（status 为 cancelled 时 `approvalState` 仍回落到「需要单独审批」），信息正确但措辞可更明确（如「已拒绝（任务已取消）」）。
4. 详情面板仍是点击时的快照（与 R3 观察一致）；本次批准/拒绝操作后 `decideSubtask()` 主动调用 `loadOverview → loadTasks → showTask`，操作后状态刷新正确、无延迟问题。
5. `POST /api/tasks/{id}/subtasks/{sub}/approve` 在「非待审批阶段」统一报 409（任务级状态先行校验），未单独命中「该子任务不需要单独审批」分支；错误码符合预期。

**未覆盖项：**
- 真实 Agent / 真实 DeepSeek 链路（按任务安全边界禁止，全部使用 FakeLLM/FakeAdapter）。
- 多用户并发、真实网络延迟下的竞态压力测试（仅做了双请求并发）。
- 移动端 App 对子任务审批 API 的适配（不在本 Issue 范围）。
- 页面整体自动刷新机制（SSE/轮询）验证（属 R3 范围，本 PR 未改动）。

---

**报告提交：** 本文件通过 GitHub Contents API 仅提交至 `feat/issue-50-subtask-approval-20261228`（父提交 `fc0da8cf97942a8714cecda7786d3d65169a119e`），提交 SHA 与远程回读校验结果见交付回复。
