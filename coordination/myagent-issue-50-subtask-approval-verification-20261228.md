# Issue #50 子任务级审批独立验证任务

仓库：`shixiong-sun/myAgent`
待验证代码分支：`feat/issue-50-subtask-approval-20261228`
待验证 PR：[#52](https://github.com/shixiong-sun/myAgent/pull/52)
关联 Issue：[#50](https://github.com/shixiong-sun/myAgent/issues/50)

## 目标

独立验证 PR #52 的子任务级审批实现，重点确认：
1. 需要单独审批的子任务会在控制台任务详情中显示审批状态和操作入口。
2. 点击「批准子任务」调用正确 API，批准后调度可以继续。
3. 点击「拒绝并取消整个任务」会明确提示用户，并安全取消父任务及所有未完成子任务，不会启动被拒绝的子任务。
4. 无效、过期、重复审批请求不会误报成功或触发执行。

## 安全边界

- 严禁切换或修改用户原有仓库 `/Users/sunchangpeng/myAgent` 的分支、文件或工作区。
- 不要在用户原仓库执行 checkout、reset、clean、stash、add、commit、pull 或 merge。
- 必须在原仓库之外创建全新隔离克隆，检出待验证分支。
- 不得修改 MyAgent 产品代码、配置或文档；本轮只允许在隔离克隆中运行测试。
- 所有测试数据使用临时 SQLite 和临时目录。
- 使用 FakeLLM/FakeAdapter；不得调用真实 DeepSeek API、真实 Claude/Codex/Hermes CLI 或任何付费模型。
- 不得读取或输出密钥、Token、Keychain 内容。
- 不得触碰其他项目、用户文件、系统配置或原有服务。
- 不做生产部署、凭据轮换或破坏性操作。
- 验证结束后清理仅由本轮创建的隔离克隆和临时数据，不能删除其他目录。
- 如果浏览器验证需要真实 Agent、真实密钥或影响现有服务，跳过该部分并标记 BLOCKED/未验证，不得扩大授权。

## 验证步骤

### A. 代码版本与隔离
- 记录 PR #52 的最新 HEAD SHA。
- 在仓库外全新克隆并检出 `feat/issue-50-subtask-approval-20261228`。
- 记录克隆路径、HEAD、工作区状态、Python/uv 版本。
- 不使用用户现有 MyAgent 仓库作为工作目录。

### B. 自动化测试
运行并记录实际输出：
- `uv run pytest tests/integration_tests/test_orchestrator_flow.py -q`
- `uv run ruff check src/agent/api/routes/approvals.py src/agent/services/dispatcher.py tests/integration_tests/test_orchestrator_flow.py`
- `uv run mypy --strict src/`

如有失败，保留完整失败摘要，不要自行修改代码后把结果报成原始 PR 通过。可以定位原因，但修复需另行反馈。

### C. 子任务批准
- 使用集成测试或隔离测试应用，构造一个 `requires_approval=true` 的子任务。
- 先批准父任务，等待子任务进入 `blocked` 且 `approved_at=null`。
- 验证子任务详情返回 `requires_approval`、`approved_at`、`status` 和审批原因。
- 验证批准 API：`POST /api/tasks/{task_id}/subtasks/{subtask_id}/approve`。
- 确认状态从 blocked 到 ready，所有待审批子任务批准后父任务恢复调度。
- 确认重复批准、错误任务 ID、非待审批状态请求被拒绝（预期 404/409），不会误报成功。

### D. 子任务拒绝
- 构造另一个独立的 `requires_approval=true` 子任务并使其进入待审批状态。
- 验证拒绝 API：`POST /api/tasks/{task_id}/subtasks/{subtask_id}/reject`。
- 确认接口明确返回父任务被取消，子任务记录保留拒绝原因。
- 确认父任务进入 `cancelled`，所有未完成子任务/run 被安全收尾。
- 确认没有为被拒绝子任务创建 AgentRun，FakeAdapter 没有被调用。
- 确认重复拒绝返回冲突，不重复执行取消动作。

### E. 真实浏览器控制台验证
- 如果本地 Hermes 浏览器工具可用，启动隔离克隆的应用，使用临时数据库和测试令牌。
- 仅使用 FakeLLM/FakeAdapter 或测试模式，不启动真实 Agent。
- 打开 `/admin`，展示任务详情中的审批状态、原因、按钮。
- 真实点击批准按钮，记录请求 URL/方法、响应、页面提示和刷新后的状态。
- 真实点击拒绝按钮，确认出现“将取消整个任务”的二次确认；确认后记录 API 请求、响应、页面提示和最终状态。
- 不得通过直接调用 API 冒充浏览器点击验证。
- 若无法安全启动页面，明确说明原因和未验证范围。

## 报告交付

报告写入：
`reviews/myagent-issue-50-subtask-approval-20261228/result.md`

报告必须包含：
- 最终结论：PASS / PASS WITH OBSERVATIONS / FAIL / BLOCKED。
- 验证分支和完整 HEAD SHA。
- 隔离克隆位置、临时数据库和清理情况。
- 自动化测试命令、通过/失败数量和关键输出。
- 批准与拒绝的 API 结果、状态变化、AgentRun/FakeAdapter 证据。
- 浏览器真实操作证据；未验证项明确标记。
- 用户原仓库验证前后分支、HEAD、工作区是否保持不变。
- 不得包含任何密钥或 Token。

只允许将上述报告文件提交并推送到 `feat/issue-50-subtask-approval-20261228` 分支。不得提交任何代码修改、临时文件或用户本地变更。推送后从 GitHub 重新读取报告核对一致，并提供报告链接和提交 SHA。
