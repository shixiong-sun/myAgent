# 开源源码借鉴记录：Agent 进程树生命周期

本轮按“借鉴成熟机制、落到现有代码，不为引入框架而引入框架”的原则实施。没有新增第三方运行时依赖，也没有整段复制第三方源码。

## 问题

CLI Adapter 原来只终止 Agent 主进程。Claude Code、Codex、Hermes 等 CLI 可能启动子进程或后台进程；主进程退出并不代表它们停止。旧子进程如果继续写工作区，会造成取消假成功、重试时新旧 Agent 并发修改同一目录。

## 借鉴来源与边界

### Temporal

参考 Temporal Activity 的取消机制：
- 取消请求会通知正在执行的 Activity，并给它机会清理自己创建的资源。
- 长时间运行的 Activity 需要 heartbeat 才能及时收到取消；取消不是服务端替 Worker 杀死任意外部进程。
- Python SDK 使用 asyncio cancellation，并允许在 finally / shield 范围做清理。

官方资料：
- https://docs.temporal.io/activity-execution
- https://docs.temporal.io/develop/python/activities/timeouts
- https://github.com/temporalio/sdk-python

本项目只吸收“取消请求与资源停止确认分离”的原则，不在本轮引入 Temporal 服务。

### OpenHands Runtime

参考 OpenHands 把 Agent 决策与外部 Runtime 执行边界分离的思路：
- Agent 负责提出动作；
- Runtime 执行动作并管理外部环境；
- 运行环境的状态不能仅凭 Agent 说“完成”来判断。

官方仓库：
- https://github.com/All-Hands-AI/OpenHands

本轮没有复制 OpenHands 代码，也没有引入其完整 Runtime。

### POSIX 进程组

真正清理进程树采用 Python 标准库和 POSIX 进程组机制：
- 每次 CLI 运行使用独立 session / process group；
- 先对进程组发送 SIGTERM；
- 宽限期后仍存在则 SIGKILL；
- 使用进程组存活检查确认停止，而不是只看父进程 return code。

这套机制也与仓库原有真实进程测试工具的隔离方式一致。

## 本轮改造

1. POSIX 平台启动 CLI 时创建独立 session，Agent 派生的子进程继承专属进程组。
2. 正常结束、超时、取消后均检查进程组，防止父进程提前退出而遗留子进程。
3. 进程组仍存在时，不把结果视为安全完成；返回失败并保留本地 Adapter 取消路由。
4. Host 将 stopped 状态随终态消息回传。stopped=false 会映射为 cancel_confirmed=false，Dispatcher 已有的 no-retry 保护据此阻止自动重试。
5. Host 找不到运行路由时继续 fail closed：返回未确认，而不是假装进程已停止。
6. 增加后台子进程忽略 SIGTERM 的测试，验证升级到 SIGKILL 后它不能继续写入标记文件；增加 Host 路由保留和云端禁止重试测试。

## 平台边界与未完成事项

- macOS / Linux：本轮通过 POSIX 进程组管理进程树。
- Windows / 非 POSIX：当前只确认直接子进程，meta 明确标记为 direct_process_only，不宣称进程树保证。
- 执行器自身崩溃或 Mac 重启后，内存里的 Adapter 路由会丢失。本轮采取 fail-closed 阻止重试，但尚未实现跨重启的 PID + 启动时间校验、进程组对账和安全清理。
- 进程组存在性检查不能替代真实 macOS 上 Hermes / Claude Code / Codex 的验收；仍需在 Mac 上测试真实 CLI 派生进程。

## 许可证与复用

- 仓库许可证为 MIT。
- 本轮新增实现使用 Python 标准库和 myAgent 自有接口，没有复制第三方源文件。
- 未来若改编第三方源码，必须逐个核对源文件许可证、保留版权与许可声明，并记录来源路径、版本和改动；不兼容或来源不清楚时只借鉴设计，不复制代码。

## 验收口径

- Ruff / mypy / pytest 的 CI 结果分别记录。
- POSIX 真实子进程测试必须实际执行，不得把 skip 计为通过。
- GitHub CI 不能替代真实 Mac Agent 进程树验收。
- 未完成的项目标记 BLOCKED / NOT RUN，不得写成 PASS。
