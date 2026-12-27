# MyAgent 0.1v 控制台第二轮交互验证

## 目标
验证第一轮控制台改动及本轮审批接口修复，重点进行真实浏览器交互或等价的端到端 HTTP 验证。

## 基线
- 分支：`feat/myagent-0.1v-console-20261228`
- 预期 HEAD：`6ebd16bad833b1208a9ed5c0f89e42275eab2c80`
- 本轮修复：`src/agent/web/admin.html` 的审批请求由错误的 `/api/approvals/{task_id}/{action}` 改为后端真实路由 `/api/tasks/{task_id}/{action}`。
- 第一轮验证报告：`reviews/myagent-0.1v-console-r1-20261228/result.md`

## 验证要求
1. 确认分支、HEAD、工作区状态；若 HEAD 不同，记录实际值。
2. 检查前端调用与后端真实路由逐项匹配：
   - `POST /api/chat`
   - `GET /api/tasks`、`GET /api/tasks/{id}`
   - `GET /api/tasks/{id}/subtasks`
   - `GET /api/tasks/{id}/runs`
   - `GET /api/tasks/{id}/report`
   - `POST /api/tasks/{id}/approve`、`POST /api/tasks/{id}/reject`
3. 验证批准/拒绝请求使用正确的 `X-API-Token`、请求体字段和响应处理；批准时必须仍由后端审批闸门决定是否开始执行。
4. 尽可能使用现有浏览器自动化或 Playwright（若环境已安装）验证：
   - 打开 /admin；
   - 填写任务并提交，确认展示真实 API 返回的 task_id 和计划；
   - 在审批页执行批准/拒绝的模拟流程，确认请求路径正确；
   - 打开任务详情，确认子任务、AgentRun 和报告区块能显示或正确降级。
5. 若不能运行真实浏览器交互，至少用测试客户端/假数据验证审批接口路径和页面交互逻辑，并明确标注未覆盖内容。
6. 运行 `uv run pytest -q`、`uv run ruff check .`、`uv run mypy --strict src/`。
7. 不调用真实付费模型，不操作真实项目文件，不操作真实凭据或 Keychain，不运行真实 Agent 任务。

## 安全边界
- 只独立验证，不修改源码、不提交修复、不切换分支。
- 所有执行都使用临时测试数据或 mock。
- 不将 mock 流程描述成真实 Agent 端到端成功。

## 报告
写入 `reviews/myagent-0.1v-console-r2-20261228/result.md`。
报告包含最终结论、HEAD、门禁结果、逐项 API 路由核对、浏览器/HTTP 交互证据、未覆盖范围。
