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

### 平台边界

- POSIX（macOS / Linux）使用进程组清理。
- 非 POSIX 平台当前只能确认直接子进程，代码不会声称具备完整进程树保证。
- 执行器进程本身崩溃后，尚未实现跨重启的进程组持久化对账；这仍需单独设计 PID/启动时间校验与安全恢复，不能仅凭 PID 杀进程。当前找不到内存取消路由时返回 `stopped=false`，宁可阻止重试，也不把未知状态当作已停止。

## 后续源码借鉴方向

| myAgent 模块 | 参考项目 | 只借鉴的机制 | 当前处理 |
|---|---|---|---|
| 工作流与恢复 | Temporal Python SDK | 持久化历史、重试边界、取消语义、心跳 | 先保持现有 LangGraph / 调度器，按故障用例逐项吸收 |
| Agent 运行时 | OpenHands Runtime / Software Agent SDK | 执行接口与运行环境分层、事件/观察结果边界 | 不引入整套 Agent Server |
| 多 Agent 消息协作 | Microsoft AutoGen | 消息驱动、角色交接、运行时抽象 | 仓库已归档，不作为生产依赖；只参考历史设计 |
| 运行追踪 | OpenTelemetry / Langfuse | trace/span 关联、指标与可观测性 | 先核对现有 event_store / execution_logs，避免重复存储 |
| 交付验收 | myAgent 现有 ResultService + 独立测试 | 交付物、测试证据、真实退出码的交叉验证 | 保持自研业务裁判，不让观测平台判定任务成功 |

## 下一阶段：OpenTelemetry 与 Langfuse

### 复用决策与首轮落地

当前依赖的 FastAPI 最低版本为 0.162.5；该版本已经提供原生 OpenTelemetry 配置，不需要再额外套一层重复的 FastAPI Instrumentor。

已在应用入口启用原生 HTTP / WebSocket tracing 与 metrics，并明确关闭 FastAPI 自动异常日志采集，避免请求体或异常内容未经脱敏进入外部观测平台。新增可选依赖组 observability：安装项目的 observability extra 后，设置 FASTAPI_OTEL_AUTO_CONFIGURE=true 和 OTEL_EXPORTER_OTLP_ENDPOINT 即可启用 OTLP HTTP 导出。默认不自动配置 exporter，因此普通安装不增加观测服务依赖或外发数据。

FastAPI 原生 exporter 配置失败会记录 warning，不会阻止 myAgent 启动；原始 execution_logs 仍是排障事实来源。

官方资料：
- https://fastapi.tiangolo.com/advanced/opentelemetry/
- https://opentelemetry.io/docs/languages/python/instrumentation/
- https://opentelemetry.io/docs/languages/python/propagation/

### 关键限制

FastAPI 原生集成能自动追踪 WebSocket 连接，但不会自动解析 WebSocket 消息体里的 trace context。myAgent 的云端与 Mac Host 通过 WebSocket 消息交接任务，因此后续需要显式在 agent.run / agent.log 消息中传递 W3C traceparent，再由接收端 extract，才能把云端调度、Mac Agent 执行和回传日志串成同一条 trace。

Langfuse 应作为 OTLP trace 的可选查看与评估界面，不作为任务状态、日志持久化或成功验收的裁判。先完成 task_id / subtask_id / run_id / device_id 的稳定关联，再接 Langfuse；不能先接 UI 再补数据关联。

## 许可证与复用边界

- myAgent 当前仓库许可证为 MIT。
- 本轮新增逻辑是基于 Python 标准库和 myAgent 自有测试模式实现，没有复制上述项目的代码文件。
- 后续若复制或改编第三方代码，必须逐个确认源文件许可证、保留版权/许可声明，并记录来源路径与改动；许可证不兼容或来源不清楚时只借鉴思路，不复制代码。
- AutoGen 仓库已归档，不作为新生产依赖。参考：[Microsoft AutoGen repository notice](https://github.com/microsoft/autogen)。

## 验证口径

- 单元测试、静态检查、CI 和真实 Mac Agent 进程树测试分开记录。
- GitHub CI 通过不能代替真实 Mac 上 Hermes / Claude Code / Codex 的进程树验收。
- 未完成的测试标记为 BLOCKED / NOT RUN，不得写成 PASS。


## 本轮新增：Agent 原始日志持久化与断线补传

### 借鉴思路

- **OpenTelemetry / Langfuse 的关联原则**：每条观测记录必须能关联到一次具体执行。本项目使用 `task_id / subtask_id / agent_id / device_id / run_id / source_event_id` 关联日志，不让观测平台替代原始日志数据库。
- **消息系统的至少一次投递 + 幂等消费**：网络无法保证“只发送一次”。因此 Host 保留本地日志直到云端 ACK；云端用唯一 `source_event_id` 去重。重复发送可以接受，重复入库不可以。
- **背压而不是静默丢弃**：普通进度事件可以丢旧保新；Agent stdout/stderr 审计日志队列满时等待写入。队列全是审计日志时，优先丢普通进度。

### 本轮实现

1. Host 将每行 stdout/stderr/progress 先写入本地 SQLite spool，再发送 WebSocket。
2. 云端写入 `execution_logs`，事务提交成功后才发送 `agent.log_ack`。
3. Host 收到 ACK 才删除本地 spool 记录。
4. 断线重连时重发所有未确认日志；同一连接 ACK 超时后定期重试。
5. 云端通过唯一 `source_event_id` 幂等去重，避免重放产生重复日志。
6. 任务日志 API 支持 `after_id` 分页，手机端可继续加载历史日志。

### 明确边界

- 当前实现覆盖 stdout/stderr/progress 日志；最终 AgentResult / 完成回执还没有离线 spool。
- 本地磁盘不可写时只能记录错误并尝试在线发送，无法承诺断网期间仍可保存。
- 本地 spool 暂无容量上限和自动归档；需要后续增加磁盘水位告警与归档策略。


## 本轮新增：W3C Trace Context 跨云端 / Mac 传播

### 实际复用的上游 API

- 上游源码：OpenTelemetry Python 的 `opentelemetry-api/src/opentelemetry/propagate/__init__.py`。
- 复用入口：`opentelemetry.propagate.inject()` 与 `opentelemetry.propagate.extract()`，遵循 W3C Trace Context，而不是自造 trace ID 协议。
- 官方源码仓库：[opentelemetry-python](https://github.com/open-telemetry/opentelemetry-python)；规范：[W3C Trace Context](https://www.w3.org/TR/trace-context/)。
- 许可证：OpenTelemetry Python 使用 Apache-2.0。本次通过调用上游公开 API 复用能力，没有复制其实现代码。

### myAgent 的具体改动

1. 新增 `src/agent/core/trace_context.py`：可选导入 OpenTelemetry API；未安装时返回空上下文，不影响普通部署。
2. 云端 `HostAdapter.run()` 创建 `myagent.agent.dispatch` span，把当前 W3C trace context 放进 `agent.run.payload.trace_context`。
3. Mac `AgentHostRunner.handle_run()` 校验并 extract 远端上下文，在本地 `myagent.agent.execute` span 中运行 CLI Agent。
4. 只允许传递 `traceparent` / `tracestate`，不传递 baggage，避免把可能含用户信息的 baggage 带入 Agent 消息。
5. Host 运行结束后 detach 上下文，防止同一执行器后续任务串用上一次任务的 trace。

### 当前边界

- 这一步打通父子 trace context 的协议与代码路径；Mac 端是否实际导出 span，仍取决于执行器是否安装并配置 OpenTelemetry SDK / exporter。
- 目前没有把 trace ID 写进 execution_logs；原始日志仍由 SQLite spool + execution_logs 负责，不依赖 Langfuse。
- 真实 Mac / Hermes / Claude Code / Codex 的跨机器 trace 连通性仍需在目标环境验收。


## 本轮源码审计：取消清理与 Agent 消息协议

这部分是对上游真实源码的逐文件审计。下面列出的机制已经确认存在于源码中；除 W3C Trace Context API 外，本节其余内容是下一批候选改造，不代表已经移植。

### OpenHands：取消请求与清理完成是两件事

检查的源码：

- `OpenHands/software-agent-sdk/openhands-sdk/openhands/sdk/conversation/impl/local_conversation.py`：`_arun_task` 保存当前运行任务；`CancelledError` 会被转换成 PAUSED 状态并产生 InterruptEvent。
- `OpenHands/software-agent-sdk/openhands-agent-server/openhands/agent_server/event_service.py`：`interrupt()` 使用 `asyncio.wait_for(asyncio.shield(self._run_task), timeout=5.0)` 等待清理；只有确认任务真的结束才清空 `_run_task`，超时则保留引用，防止第二次 run 与未收尾的第一次并发。

对 myAgent 的启发：

- 不能因为调度协程被取消，就清除远端 Agent 的取消路由。
- 等待 ACK 的超时不应顺带取消共享 ACK Future；可用 `asyncio.shield(ack)` 保留迟到回执的处理机会。
- 对 myAgent 而言，OpenHands 的 asyncio Task 结束不等于 macOS CLI 进程树结束；仍必须以 Host 的 `stopped=true` 回执作为安全重试条件，不能直接照搬其 PAUSED 语义。

源码：
- [LocalConversation cancellation](https://github.com/OpenHands/software-agent-sdk/blob/main/openhands-sdk/openhands/sdk/conversation/impl/local_conversation.py)
- [EventService interrupt cleanup](https://github.com/OpenHands/software-agent-sdk/blob/main/openhands-agent-server/openhands/agent_server/event_service.py)

### Temporal：心跳是取消与恢复协议的一部分

检查的源码：

- `temporalio/sdk-python/temporalio/worker/_activity.py`：Worker 为活动保存 heartbeat details，并串行发送最新 heartbeat；SDK 把 heartbeat timeout、activity identity 和取消信息作为执行生命周期的一部分。
- 官方 Python SDK 文档明确说明：Activity 要及时收到取消请求，必须配置 heartbeat timeout 并定期调用 heartbeat；Workflow cancellation 与 terminate 是不同语义。

对 myAgent 的启发：

- 设备级 `device.heartbeat` 只能证明 Mac 在线，不能证明某一个 Agent run 仍然活着。
- 后续应评估增加 run 级心跳/活动租约，包含 run_id、last_progress_at 和可恢复的 checkpoint details；不能把普通日志当作可靠心跳。
- 在实现 run 级心跳前，现有 Host 超时 + 取消 ACK + 进程组核验仍是最终安全边界。

源码：
- [Temporal Python activity worker](https://github.com/temporalio/sdk-python/blob/main/temporalio/worker/_activity.py)
- [Temporal cancellation and heartbeat documentation](https://github.com/temporalio/documentation/blob/main/docs/develop/python/workflows/cancellation.mdx)

### AutoGen：消息类型、序列化和运行时路由

检查的源码：

- `microsoft/autogen/python/packages/autogen-core/src/autogen_core/_base_agent.py`：`BaseAgent` 通过 `on_message_impl(message, ctx)` 接收消息，`send_message()` 把消息交给 AgentRuntime；`@handles` 会为消息类型登记 serializer。
- AutoGen Core 的消息是可序列化数据，消息本身不承担业务逻辑，路由与执行由 Runtime 负责。

对 myAgent 的启发：

- MyAgent 的 `WsEnvelope` 已有统一信封，但部分 `agent.run / agent.log / agent.completed` payload 仍是普通 dict。
- 应逐步为 Agent Host 协议补齐 Pydantic payload 模型，在云端发送、Mac 接收、Mac 回传、云端结算四个边界分别校验。
- 不引入 AutoGen Runtime；MyAgent 保留自己的设备认证、Broker、DAG 调度和业务验收逻辑。

源码：
- [AutoGen BaseAgent](https://github.com/microsoft/autogen/blob/main/python/packages/autogen-core/src/autogen_core/_base_agent.py)
- [AutoGen message and communication guide](https://microsoft.github.io/autogen/dev/user-guide/core-user-guide/framework/message-and-communication.html)

### 本轮实际吸收与待吸收边界

| 来源 | 已实际吸收 | 下一步候选 |
|---|---|---|
| OpenTelemetry | 官方 inject / extract API、W3C trace context 传播 | Mac 端 exporter 初始化与真实跨机 trace 验收 |
| OpenHands | 本轮未复制其取消实现 | 参考 shield 等待清理、保留运行路由的模式，修正迟到取消 ACK 生命周期 |
| Temporal | 本轮未复制其 Worker 实现 | 设计 run 级 heartbeat 与活动租约 |
| AutoGen | 本轮未引入其 Runtime | 用强类型 payload 模型替代 Agent Host 协议中的裸 dict |

