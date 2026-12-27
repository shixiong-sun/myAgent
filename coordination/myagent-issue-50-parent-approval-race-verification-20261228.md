# Issue #50 父任务审批/拒绝竞态修复独立验证任务

仓库：`shixiong-sun/myAgent`
待验证 PR：[#55](https://github.com/shixiong-sun/myAgent/pull/55)
产品代码分支：`fix/issue-50-parent-approval-race-20261228`
必须验证的代码 HEAD：`d83b3277dbd6d020e7df62721360eec929b3b082`
报告路径：`reviews/myagent-issue-50-parent-approval-race-20261228/result.md`

## 目标

独立验证 PR #55 修复 Codex 指出的 P1 竞态：
当一个任务有多个 `requires_approval=true` 子任务时，一个子任务被拒绝、另一个子任务同时获批，不得因为审批列表暂时变空而恢复父任务并启动 Agent。

核心预期：
- 父任务是审批决策的串行化点。
- 批准/拒绝子任务前，必须在数据库条件更新中确认父任务仍为 `awaiting_approval`。
- 拒绝必须在同一数据库事务中把父任务改为 `cancelled`、把目标子任务改为 `cancelled`。
- 父任务恢复 `approved` 必须使用条件更新：父任务仍是 `awaiting_approval` 且不存在未批准的 blocked 审批子任务。
- 一旦拒绝成功，父任务最终必须为 `cancelled`，不得启动 AgentRun 或 FakeAdapter。
- 拒绝后 Dispatcher 必须完成活动运行停止、AgentRun/子任务清理；不能因父任务已预先标记 cancelled 而提前退出。
- 现有单子任务批准/拒绝并发互斥语义不得回退。

## 安全边界

- 必须在仓库外全新隔离克隆。
- 严禁切换、修改、清理用户原仓库 `/Users/sunchangpeng/myAgent`。
- 使用临时 SQLite、FakeLLM、FakeAdapter；禁止真实 DeepSeek API、真实 Agent CLI、真实凭据。
- 不运行生产部署，不修改系统配置。
- 不提交产品代码；只允许提交本报告到本协调分支。
- 结束后清理本轮创建的临时服务、端口、数据库、克隆和脚本，并核实用户原仓库快照不变。

## 验证步骤

### A. 版本与环境
- 在仓库外全新克隆并检出 `fix/issue-50-parent-approval-race-20261228`。
- 确认 HEAD 精确等于 `d83b3277dbd6d020e7df62721360eec929b3b082`。
- 记录 Python、uv 版本、工作区状态。

### B. 自动化
运行并记录完整输出：
- `uv run pytest tests/integration_tests/test_orchestrator_flow.py -q`
- `uv run ruff check src/agent/api/routes/approvals.py src/agent/services/task_service.py src/agent/services/dispatcher.py tests/integration_tests/test_orchestrator_flow.py`
- `uv run mypy --strict src/`

特别验证：
- `test_rejecting_one_subtask_cannot_race_with_approval_to_resume_parent`
- `test_concurrent_subtask_approve_and_reject_only_one_decision_wins`
- `test_concurrent_subtask_approvals_only_one_request_succeeds`
- `test_concurrent_subtask_rejections_only_one_request_succeeds`

### C. 多审批闸门竞态压力验证
在 FakeLLM/FakeAdapter 隔离应用中创建至少两个独立的 `requires_approval=true` 子任务。父任务级批准后，同时对其中一个子任务发起批准、对另一个发起拒绝。至少重复 20 轮：
- 记录每个请求的 HTTP 状态码和响应体。
- 每轮拒绝请求成功时，父任务最终必须是 `cancelled`。
- 所有子任务最终必须是 `cancelled`。
- AgentRun 必须为空，FakeAdapter 调用数必须为 0。
- 不得出现父任务 `approved/running/succeeded`、AgentRun 创建或 FakeAdapter 调用。
- 如果 approve 先后顺序导致 approve 返回 200 或 409 都可接受，但 reject 成功后整个任务必须取消。
- 如发现任何一轮产生执行、状态不一致或取消失败，保留证据并判 FAIL，不得调整断言掩盖问题。

另做回归：
- 同一子任务 approve/approve：恰好一个成功，另一个 409，只产生一次执行。
- 同一子任务 reject/reject：恰好一个成功，另一个 409，不产生执行。
- 同一子任务 approve/reject：只有一个决策成功，不得双重决策。

### D. 真实浏览器（可用时）
- 用隔离应用和真实 Chromium 打开 `/admin`。
- 创建包含两个审批子任务的任务，批准任务级计划。
- 分别点击一个子任务的批准、另一个子任务的拒绝，验证最终取消状态、UI文案、AgentRun为空。
- 不得以脚本 API 调用代替要求的真实按钮点击。
- 浏览器不可用时明确记录未验证。

### E. 报告
写入 `reviews/myagent-issue-50-parent-approval-race-20261228/result.md`。
结论：PASS / PASS WITH OBSERVATIONS / FAIL / BLOCKED。
必须包含：
- 被验证 HEAD、环境、工作区状态。
- 自动化命令和完整测试结果。
- 至少 20 轮竞态逐轮 HTTP 状态、父任务/子任务最终状态、AgentRun 数、FakeAdapter 调用数。
- approve/reject 交叉和重复请求回归证据。
- 浏览器证据（或明确未验证）。
- 服务/资源清理结果。
- 用户原仓库验证前后分支、HEAD、工作区状态、diff 摘要一致性。
- 只提交报告文件到本协调分支，并回读确认远程报告与提交一致。
