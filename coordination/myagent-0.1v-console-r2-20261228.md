# MyAgent 0.1v 控制台第二轮交互验证

## 目标
验证第一轮控制台改动及审批接口修复，重点进行真实浏览器交互或等价的端到端 HTTP 验证，并确认 DeepSeek 作为统一底层模型时的任务规划路径。

## 基线
- 分支：`feat/myagent-0.1v-console-20261228`
- 预期 HEAD（任务更新前）：`6ebd16bad833b1208a9ed5c0f89e42275eab2c80`
- 本轮修复：`src/agent/web/admin.html` 的审批请求由错误的 `/api/approvals/{task_id}/{action}` 改为后端真实路由 `/api/tasks/{task_id}/{action}`。
- 第一轮验证报告：`reviews/myagent-0.1v-console-r1-20261228/result.md`

## 模型与 Agent 约定（必须遵守）
- Claude Code、Codex、Hermes 是不同 Agent/执行工具，不代表它们必须使用各自厂商的模型。
- 本项目统一使用 DeepSeek 作为底层模型。Agent 类型与模型提供商必须分开理解。
- 本轮如需真实模型推理，只允许使用项目已配置的 DeepSeek；不得回退或切换到 Anthropic、OpenAI 等其他模型提供商。
- 用户已明确授权本项目在必要时调用 DeepSeek。仍需控制调用次数和输入长度，不要进行无关的大规模调用。
- 不得把“使用 DeepSeek”理解为授权执行真实项目修改、批准任务或运行任意 Agent 命令。

## 验证要求
1. 确认分支、HEAD、工作区状态；若 HEAD 不同，记录实际值。
2. 检查前端调用与后端真实路由逐项匹配：
   - `POST /api/chat`
   - `GET /api/tasks`、`GET /api/tasks/{id}`
   - `GET /api/tasks/{id}/subtasks`
   - `GET /api/tasks/{id}/runs`
   - `GET /api/tasks/{id}/report`
   - `POST /api/tasks/{id}/approve`、`POST /api/tasks/{id}/reject`
3. 若环境和配置允许，可通过控制台提交一条无副作用、低成本的测试任务，验证真实 DeepSeek 规划调用，确认页面展示真实 API 返回的 task_id、计划和状态。测试任务只要求生成计划，不得批准，不得触发真实 Agent 执行。
4. 验证批准/拒绝请求使用正确的 `X-API-Token`、请求体字段和响应处理；批准/拒绝按钮的请求路径必须与后端路由一致。审批流程只使用 mock、测试客户端或明确不会触发执行的隔离测试数据；严禁批准真实任务。
5. 尽可能使用现有浏览器自动化或 Playwright（若环境已安装）验证：
   - 打开 `/admin`；
   - 填写测试任务并提交，确认展示真实 API 返回的 task_id 和计划；
   - 在隔离测试数据上模拟批准/拒绝，确认请求路径和响应处理正确；
   - 打开任务详情，确认子任务、AgentRun 和报告区块能显示或正确降级。
6. 若不能运行真实浏览器交互，至少用测试客户端/假数据验证页面交互逻辑和审批接口路径，并明确标注未覆盖内容。
7. 运行 `uv run pytest -q`、`uv run ruff check .`、`uv run mypy --strict src/`。

## 安全边界
- 只独立验证，不修改源码、不提交源码修复、不切换分支。
- 不批准真实任务，不运行真实 Agent，不修改真实项目文件。
- 不操作真实凭据或 Keychain，不输出或记录 API Token、DeepSeek Key 等秘密。
- 所有审批模拟使用临时测试数据或 mock。
- 不将 mock 流程描述成真实 Agent 端到端成功。
- 若 DeepSeek 配置不可用，不要猜测或索取明文密钥；记录阻塞原因并继续完成其余验证。

## 报告
写入 `reviews/myagent-0.1v-console-r2-20261228/result.md`。
报告包含最终结论、实际 HEAD、门禁结果、逐项 API 路由核对、DeepSeek 规划调用是否真实完成及其证据、浏览器/HTTP 交互证据、审批模拟方式、未覆盖范围。
