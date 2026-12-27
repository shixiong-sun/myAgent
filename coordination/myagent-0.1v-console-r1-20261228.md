# MyAgent 0.1v 控制台第一轮独立验证

## 目标
独立验证分支 `feat/myagent-0.1v-console-20261228` 上的控制台改动，确认新增任务提交和计划展示功能没有破坏现有控制台。

## 被验证代码
- 分支：`feat/myagent-0.1v-console-20261228`
- 当前预期 HEAD：`84ccd7e0c05811042ce7cd51a79571bac54f87f9`
- 改动文件：`src/agent/web/admin.html`
- 新增功能：
  1. 任务页增加任务输入框和“提交并生成计划”按钮。
  2. 调用现有 `POST /api/chat`，展示返回的任务 ID、状态、回复和子任务拆分/步骤计划。
  3. 任务详情增加 AgentRun 运行记录、退出码、耗时、输出/错误和最终汇总报告展示。

## 验证要求
1. 先确认当前分支和 HEAD；若 HEAD 与上面不同，记录实际值并验证实际代码。
2. 审查 HTML/JavaScript 结构与新增代码，重点检查：
   - 页面元素 ID 唯一，按钮事件绑定有效；
   - API 请求使用现有 `X-API-Token`；
   - 请求体字段符合 `TaskCreateRequest`（message、idempotency_key）；
   - 返回 intent=chat（无 task_id）时不会误报任务创建成功；
   - 返回 intent=execute_task 时能正确展示 task_id、status、subtasks 或 plan；
   - 所有模型返回文本通过 textContent 展示，不把不可信内容拼入 innerHTML；
   - AgentRun / report 接口暂不可用或报告未生成时页面不崩溃。
3. 运行项目门禁：
   `uv run pytest -q`
   `uv run ruff check .`
   `uv run mypy --strict src/`
   若环境无法运行，记录具体错误，不要猜测结果。
4. 如本机有浏览器自动化工具，启动临时服务并验证 `GET /admin` 返回 200、页面脚本可解析、页面加载不报错；不要为此安装新依赖。
5. 可用假 Agent / 测试数据库验证接口，不调用真实付费模型，不消耗 Claude/Codex/Hermes 模型额度，不操作真实项目文件。
6. 检查是否存在会让任务提交失败的 API 字段或状态不匹配；只报告问题，不修改源码。

## 安全边界
- 只做独立验证和审查。
- 不修改任何源码，不提交修复，不切换到其他分支。
- 不触碰真实凭据，不操作 login Keychain。
- 不运行真实付费模型调用。
- 不把假 Agent 测试描述成真实 Agent 端到端验证。

## 报告
请把完整报告写入：
`reviews/myagent-0.1v-console-r1-20261228/result.md`

报告必须包含：最终结论（PASS / PASS WITH OBSERVATIONS / FAIL）、被验证 HEAD、每项命令的真实输出摘要、页面验证证据、发现的问题、未覆盖范围。
