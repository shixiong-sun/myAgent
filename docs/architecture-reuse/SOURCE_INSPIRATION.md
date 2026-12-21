# 开源源码借鉴记录

本目录记录从成熟项目提取的设计原则，以及它们在 myAgent 中的具体落点。原则是**借鉴可验证的机制，不为引入框架而引入框架**；本轮没有新增第三方运行时依赖，也没有整段复制第三方源码。

## 本轮已落地：Agent 进程树生命周期

### 发现的问题

原 CLI 适配器使用 `asyncio.create_subprocess_exec` 启动 Agent，但只对 CLI 主进程调用 terminate/kill。Claude Code、Codex、Hermes 等 CLI 可能再启动子进程。主进程退出并不能证明子进程已停止；如果子进程仍在后台修改工作区，调度器就可能错误地允许后续重试或交接。

### 借鉴来源

- **Temporal Python SDK**：取消是协作式请求；Activity 需要定期 heartbeat 才能及时收到取消，取消一个 asyncio Task 也不会自动取消它创建的所有子任务。参考：[Temporal Python SDK cancellation / heartbeat](https://github.com/temporalio/sdk-python)。
- **OpenHands Runtime**：把 Agent 与外部执行环境分开，通过 Runtime Client / Action Execution Server 边界执行操作，避免把“Agent 结束”与“运行环境已清理”混为一谈。参考：[OpenHands Runtime README](https://github.com/togethercomputer/OpenHands/blob/main/openhands/runtime/README.md)。
- **myAgent 自身已有的真实进程测试工具**：`tests/integration_tests/real_process_helpers.py` 已使用独立 session、进程组信号和 SIGTERM → SIGKILL 清理孙进程。本轮把这套已在测试环境使用的机制补到生产 CLI Adapter。

### 本轮实现

1. POSIX 平台启动 Agent CLI 时创建独立 session，使 Agent 派生的子进程继承专属进程组。
2. 结束、超时或取消时，对整个进程组发送 SIGTERM；宽限期后仍存在则发送 SIGKILL。
3. 不只检查主进程 return code，而是轮询确认进程组消失。
4. 如果进程组仍无法确认停止，运行结果标记失败并保留 Adapter 的取消路由；不能把“主进程退出”伪装成“整棵进程树停止”。
5. 增加真实子进程回归测试：假 Agent 主进程退出后，后台子进程不得继续写入标记文件；增加 HostRunner 路由保留测试。
6. 增加 `ProcessRegistry`：进程组身份写入本地 SQLite；新建 Registry 实例模拟执行器重启后，仍可发现并取消原进程组；身份 token 不匹配时拒绝 kill。

### 平台边界

- POSIX（macOS / Linux）使用进程组清理。
- 非 POSIX 平台当前不支持持久化进程组恢复；代码不会声称具备完整进程树保证。
- 本地登记只保存进程身份，不保存 stdout/stderr 和最终 AgentResult。执行器在 Agent 运行中崩溃后，可以找回并停止进程组，但还不能重建丢失的最终输出；云端 run 结果恢复仍需后续补齐。
- 执行器重启恢复：新增 `ProcessRegistry`，在现有 `executor_idempotency.db` 中登记 run_id、PID、PGID、leader 启动时间；重新启动后把持久化 run 纳入 `active_runs`，云端下发取消时可恢复进程组路由。取消前核验进程组成员与 leader 启动时间；身份无法核验、查询失败或权限不足时返回 `stopped=false`，宁可阻止重试，也不把未知状态当作已停止。

### 执行器重启后的进程组身份核验

在进程组登记中，不能只保存 PID / PGID 数字：操作系统可能复用 PID，PGID 也可能在旧进程组消失后被新进程组复用。

当前实现额外保存登记时仍存活的组成员 PID + 启动时间快照：
- leader 仍在时，必须匹配 leader 启动时间；
- leader 已退出时，至少要匹配一个登记时记录的原成员；
- 没有任何成员身份匹配时，拒绝向该 PGID 发信号，宁可报告未确认，也不误杀后来复用编号的进程组。

如果 Agent 在登记之后才派生的子进程成为唯一幸存成员，且所有登记时成员都已退出，恢复会 fail closed；这是有意的安全取舍，避免把无法证明身份的 PGID 当成原 Agent。

## 后续源码借鉴方向

| myAgent 模块 | 参考项目 | 只借鉴的机制 | 当前处理 |
|---|---|---|---|
| 工作流与恢复 | Temporal Python SDK | 持久化历史、重试边界、取消语义、心跳 | 先保持现有 LangGraph / 调度器，按故障用例逐项吸收 |
| Agent 运行时 | OpenHands Runtime / Software Agent SDK | 执行接口与运行环境分层、事件/观察结果边界 | 不引入整套 Agent Server |
| 多 Agent 消息协作 | Microsoft AutoGen | 消息驱动、角色交接、运行时抽象 | 仓库已归档，不作为生产依赖；只参考历史设计 |
| 运行追踪 | OpenTelemetry / Langfuse | trace/span 关联、指标与可观测性 | 先核对现有 event_store / execution_logs，避免重复存储 |
| 交付验收 | myAgent 现有 ResultService + 独立测试 | 交付物、测试证据、真实退出码的交叉验证 | 保持自研业务裁判，不让观测平台判定任务成功 |

## 许可证与复用边界

- myAgent 当前仓库许可证为 MIT。
- 本轮新增逻辑是基于 Python 标准库和 myAgent 自有测试模式实现，没有复制上述项目的代码文件。
- 后续若复制或改编第三方代码，必须逐个确认源文件许可证、保留版权/许可声明，并记录来源路径与改动；许可证不兼容或来源不清楚时只借鉴思路，不复制代码。
- AutoGen 仓库已归档，不作为新生产依赖。参考：[Microsoft AutoGen repository notice](https://github.com/microsoft/autogen)。

## 验证口径

- 单元测试、静态检查、CI 和真实 Mac Agent 进程树测试分开记录。
- GitHub CI 通过不能代替真实 Mac 上 Hermes / Claude Code / Codex 的进程树验收。
- 未完成的测试标记为 BLOCKED / NOT RUN，不得写成 PASS。
