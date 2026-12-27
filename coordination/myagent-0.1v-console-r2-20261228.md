# MyAgent 0.1v 控制台第二轮交互验证

## 目标
验证控制台和真实 Agent 执行链路，完成一次受控的真实任务闭环：控制台提交任务、DeepSeek 生成计划、真实批准、真实 Agent 经 Mac Host 执行，并在控制台展示状态/日志/结果，最后由 Hermes 独立验证。

## 基线
- 分支：`feat/myagent-0.1v-console-20261228`
- 任务更新前的产品代码预期 HEAD：`6ebd16bad833b1208a9ed5c0f89e42275eab2c80`
- 第一轮验证报告：`reviews/myagent-0.1v-console-r1-20261228/result.md`

## 模型与 Agent 约定
- Claude Code、Codex、Hermes 是不同 Agent/执行工具。
- 所有 Agent 统一使用 DeepSeek 作为底层模型；Agent 类型与模型提供商分开配置。
- 本轮真实推理只允许使用项目已配置的 DeepSeek，不得切换到 Anthropic、OpenAI 等其他模型提供商。
- 控制调用次数和输入长度，不做无关的大规模调用。不得输出密钥值。

## 最重要：文件修改授权边界
用户允许真实批准任务、运行真实 Agent，也允许 Agent 创建和修改**MyAgent 项目以外的文件**，用于真实执行验证，例如创建一个独立的测试项目。

**明确禁止：本轮真实演示任务不得修改 MyAgent 仓库中的任何产品源码、配置、文档或其他跟踪文件。** 不得在 MyAgent 仓库内创建演示文件，不得提交任何 MyAgent 仓库变更。当前 MyAgent 分支只用于读取、运行和验证控制台。

允许的写入范围：
- 在 MyAgent 仓库之外创建一个独立、临时的演示项目目录，例如 `$TMPDIR/myagent-0.1v-demo-<unique>`。
- 让真实 Agent 在该独立目录中创建/修改示例文件并运行测试，以证明 MyAgent 能完成真实调度和执行。
- 可以在该演示目录内初始化 Git 仓库，记录 diff 和验证证据；不得把该目录放进 MyAgent 仓库。
- 测试完成后可以保留演示目录或清理它；报告中写明实际路径和文件变化。

执行前必须确认演示目录位于 MyAgent 仓库之外，且为空或由本轮新建。不得覆盖目录中已有内容。不得访问或修改其他真实项目、用户文件、系统配置或凭据。

## 用户授权与执行要求
- 可以通过控制台真实提交任务、检查计划并批准该演示任务。
- 可以调度真实 Agent，通过 Mac Host 在上述独立演示项目目录中执行任务。
- 真实批准前，检查计划明确限定在演示目录内；如果计划触及 MyAgent 仓库或其他路径，禁止批准。
- 不得把一次授权扩大为任意命令或无关项目的长期授权。
- 不操作真实凭据或 Keychain，不读取、打印、提交或泄露任何 API Token、DeepSeek Key 或秘密。
- 不做凭据轮换、生产部署、系统级配置修改、破坏性命令或高额付费操作。
- 如果任务计划超出范围、工作区状态不安全、目标路径不明确或可能产生明显费用，先停止并报告。

## 验证要求
1. 确认分支、HEAD、MyAgent 工作区状态；记录初始状态并确认没有用户未提交改动。全程保护用户现有改动。
2. 检查前端调用与后端真实路由逐项匹配：
   - `POST /api/chat`
   - `GET /api/tasks`、`GET /api/tasks/{id}`
   - `GET /api/tasks/{id}/subtasks`
   - `GET /api/tasks/{id}/runs`
   - `GET /api/tasks/{id}/report`
   - `POST /api/tasks/{id}/approve`、`POST /api/tasks/{id}/reject`
3. 检查真实 DeepSeek 配置和 Agent/Mac Host 可用性，不输出密钥。
4. 打开 `/admin`，通过真实控制台提交一个低风险任务：在 MyAgent 仓库之外的新建独立演示项目，生成一个简单示例文件（例如 README 和一个小脚本/测试），再运行对应检查。
5. 检查 DeepSeek 生成的真实计划。确认所有写入和命令都只作用于独立演示目录后，通过控制台真实批准。若计划包含任何 MyAgent 仓库路径或其他用户文件路径，不得批准。
6. 确认真实 Agent 被调度，Mac Host 实际执行；记录 Agent 类型、可见的 DeepSeek 模型标识、AgentRun、开始/结束状态、退出码、耗时和真实日志。不要把“已调度”当成“已执行”。
7. 在控制台查看任务详情、子任务、AgentRun、日志和报告，确认数据来自真实 API/执行事件，记录 UI 缺失或状态不同步。
8. Hermes 独立检查演示项目文件、Git diff、执行命令和测试结果，确认结果符合任务目标且没有超出独立目录。
9. 单独验证拒绝路径：用隔离测试任务或无副作用测试数据，确认拒绝请求路径、Token、请求体和状态变更正确。
10. 运行 `uv run pytest -q`、`uv run ruff check .`、`uv run mypy --strict src/`。这些检查只读验证 MyAgent 仓库；若工具会生成缓存，应确认不会改变受跟踪文件。记录执行前后 Git 状态。
11. 真实 DeepSeek、Agent 或 Mac Host 不可用时，不伪造证据；完成其余验证并明确阻塞项。

## 安全边界
- 本轮独立验证不得修改 MyAgent 仓库任何文件，也不得提交 MyAgent 仓库变更。
- 只允许在 MyAgent 仓库之外、本轮新建的独立演示项目目录中创建/修改测试文件。
- 不操作真实凭据或 Keychain，不输出或记录秘密。
- 不将 mock 流程描述成真实 Agent 端到端成功。
- 不执行生产部署、系统级改动、凭据变更、破坏性命令或无关任务。

## 报告
写入 MyAgent 仓库中的验证报告路径：`reviews/myagent-0.1v-console-r2-20261228/result.md`（这是唯一允许由验证者写入 MyAgent 仓库的文件；只提交报告，不修改产品文件）。
报告包含：最终结论和实际 HEAD；MyAgent 工作区初始/最终状态；API 路由核对；DeepSeek 规划证据（隐藏密钥）；真实批准证据；Agent 类型和 Mac Host 执行证据；task_id、子任务、AgentRun、退出码、耗时、日志和结果展示；独立演示项目路径、文件清单和 diff 摘要；Hermes 独立验证；拒绝路径验证；pytest/ruff/mypy 结果；未覆盖范围和阻塞项。
