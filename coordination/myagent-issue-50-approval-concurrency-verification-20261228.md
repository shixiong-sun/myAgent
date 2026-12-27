# Issue #50 并发审批修复独立验证任务

仓库：`shixiong-sun/myAgent`
待验证 PR：[#53](https://github.com/shixiong-sun/myAgent/pull/53)
验证分支：`fix/issue-50-approval-concurrency-20261228`
基线实现：[#52](https://github.com/shixiong-sun/myAgent/pull/52)

## 目标

验证 Hermes 在 PR #52 报告中发现的并发重复审批问题已被修复：
- 同一待审批子任务的并发重复批准：只能一个请求返回 200，另一个必须返回 409。
- 同一待审批子任务的并发重复拒绝：只能一个请求返回 200，另一个必须返回 409。
- 并发批准与拒绝交叉到达时，只有一个决策获胜，不得出现一个已批准又被拒绝或相反的状态。
- 不能产生重复 AgentRun、重复执行、状态损坏。
- 已拒绝子任务在控制台显示「已拒绝（任务已取消）」。

## 安全边界

- 不得切换、修改或清理用户原仓库 `/Users/sunchangpeng/myAgent`。
- 必须使用仓库外全新隔离克隆。
- 使用临时 SQLite、FakeLLM、FakeAdapter；禁止真实 DeepSeek API、真实 Agent CLI、真实凭据。
- 不得提交产品代码或任何临时文件；只允许提交本报告。
- 不做生产部署、系统配置修改、凭据读取或轮换。
- 验证完成清理本轮创建的临时资源，并核实用户原仓库快照不变。

## 验证步骤

### A. 版本
- 记录 PR #53 最新 HEAD SHA，在仓库外全新克隆检出该分支。
- 记录 Python/uv 版本、干净工作区状态。

### B. 自动化
运行：
- `uv run pytest tests/integration_tests/test_orchestrator_flow.py -q`
- `uv run ruff check src/agent/api/routes/approvals.py src/agent/services/task_service.py src/agent/web/admin.html tests/integration_tests/test_orchestrator_flow.py`（HTML 若不适用于 Ruff，按项目实际配置调整并说明）
- `uv run mypy --strict src/`

特别记录两个新用例：
- `test_concurrent_subtask_approvals_only_one_request_succeeds`
- `test_concurrent_subtask_rejections_only_one_request_succeeds`

### C. 竞态验证
- 通过真实 HTTP 并发请求验证 approve/reject。
- 每个场景必须恰好一个 200 和一个 409。
- 再增加交叉场景：同一个 blocked 子任务同时收到 approve 与 reject。确认一个请求成功、另一个冲突，最终状态只可能是 ready（已批准）或 cancelled（已拒绝），approved_at 与状态一致，不能双重决策。
- 验证批准场景 AgentRun 数量与 FakeAdapter 调用数一致且无重复；拒绝场景 runs 为空且 FakeAdapter 调用数不增加。
- 若 SQLite/测试并发环境不稳定，保留失败证据，不要调整断言把失败掩盖掉。

### D. 浏览器
- 使用隔离服务、FakeLLM/FakeAdapter，真实 Chromium 打开 /admin。
- 检查被拒绝子任务显示「已拒绝（任务已取消）」。
- 如可行，对同一审批按钮快速双击，确认一个请求成功、另一个显示冲突提示；不得以脚本 API 请求代替真实点击验证。
- 浏览器不可用时明确标记未验证。

### E. 报告
写入 `reviews/myagent-issue-50-approval-concurrency-20261228/result.md`。
报告结论：PASS / PASS WITH OBSERVATIONS / FAIL / BLOCKED。
包括 HEAD、环境、测试输出、每种竞态的 HTTP 状态、最终 DB 状态、AgentRun/FakeAdapter 证据、浏览器证据、清理结果及用户原仓库快照对比。
只提交报告文件到本分支，并回读确认远程报告内容与提交一致。
