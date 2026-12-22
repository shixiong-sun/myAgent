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


## 本轮新增：Agent Host 消息协议强类型化

### 上游源码依据

AutoGen Core 官方消息协议文档明确采用 Pydantic Model 或 dataclass 定义可序列化消息，并将消息本身限定为纯数据；消息处理逻辑由 Agent Runtime / handler 承担。

- 官方文档：[AutoGen Core — Message and Communication](https://microsoft.github.io/autogen/dev/user-guide/core-user-guide/framework/message-and-communication.html)
- 官方架构说明：[AutoGen Application Stack](https://microsoft.github.io/autogen/stable/user-guide/core-user-guide/core-concepts/application-stack.html)

### myAgent 本轮实际吸收

没有引入 AutoGen Runtime，也没有改动 MyAgent 的设备注册、Broker、DAG 调度和执行器架构；只吸收“消息是明确、可序列化的数据契约”这一设计。

- 在 `src/agent/schemas/messages.py` 增加 Agent Host 的 Pydantic payload：
  `AgentRunPayload`、`AgentCancelPayload`、`AgentLogAckPayload`、`AgentStartedPayload`、`AgentEventPayload`、`AgentCompletedPayload`、`AgentFailedPayload`、`AgentCancelledPayload`。
- Agent payload 使用严格字段校验：未知字段、空 run_id / agent_id、负超时、字符串形式的 stopped 等不合法载荷会被拒绝。
- 云端 HostAdapter 发送前校验 `agent.run`；Mac HostRunner 收到后再次校验。
- Mac 回传 started / log / progress / completed / failed 前按模型序列化。
- 云端 WebSocket 收到 Agent 事件、终态和取消回执时先校验，再交给 Broker。
- Mac 收到 agent.cancel / agent.log_ack 时先校验，避免畸形命令触发状态变更。
- 为 trace_context 预留可选字段，以便与 W3C Trace Context 分支衔接。

### 安全边界

- `stopped` 必须是 JSON boolean；不能把字符串 `"false"` 转成真值后误判停止。
- 未知字段不会被静默接受，防止云端与 Mac 对同一 payload 产生不同解释。
- 本轮没有新增协议版本字段；若未来出现跨版本并行部署需求，应先设计明确的版本协商与兼容策略，不应简单放开 extra 字段。

### Temporal 心跳设计：本轮只完成源码核验，暂不移植

Temporal 官方文档说明：Activity 心跳不仅用于检测 Worker 存活，也用于传递取消信号和小型 checkpoint；心跳超时并不会自动杀死 Worker 上正在运行的代码，超时重试甚至可能与旧 attempt 并发。因此 myAgent 不能照搬“心跳超时即安全重试”。

- 官方说明：[Detecting Activity Failures](https://docs.temporal.io/encyclopedia/detecting-activity-failures)
- 官方说明：[Activity Execution — Cancellation](https://docs.temporal.io/activity-execution)

对 myAgent 的落地要求：

1. 设备心跳与 run 心跳必须分开：设备在线不代表某个 Agent run 仍在推进。
2. run 心跳必须带 `run_id`、单调递增的序号或时间戳、阶段/最近进度时间。
3. 心跳超时只能把 run 标为疑似失联并触发查询/取消；不能直接释放设备路由或允许重试。
4. 只有 Mac 对原进程树回报 `stopped=true`，或通过可核验的进程身份恢复证明已停止，才允许安全重试。
5. checkpoint 只存小型、可恢复的进度引用；不能把大段 stdout 或敏感上下文塞进心跳。

本轮暂不实现 run heartbeat，避免在尚未定义租约、断线恢复和进程树清理语义前引入一个会造成误重试的新状态源。


## 本轮新增：Agent 终态结果持久化 Outbox（Phase 1，仅执行端）

### 借鉴来源（本轮实际研究与核验）

- **AWS Prescriptive Guidance — Transactional outbox pattern**
  https://docs.aws.amazon.com/prescriptive-guidance/latest/cloud-design-patterns/transactional-outbox.html
  （文档，无代码复制；AWS 文档内容按其站点条款引用）。借鉴要点：双写问题（写库 + 发消息不能同时保证）、事务回滚不得发送、重复投递由消费端按已处理消息幂等去重、通知顺序与写库顺序一致。
- **effect-queue（MIT License，Copyright (c) 2026 effect-queue contributors）**
  https://github.com/jamarius-fortson/effect-queue （许可证核对自仓库 LICENSE 文件）
  借鉴要点："deliver, THEN mark sent"（先投递再标记已发送）、SQLite `WAL + BEGIN IMMEDIATE` 的写事务串行化、诚实边界声明「at-least-once delivery + 幂等应用，而不是 exactly-once」。**没有复制其源码**：myAgent 的 outbox 基于项目已有 `AgentLogSpool` 的短连接/WAL/busy_timeout 模式重新实现，未引入其包或代码文件。
- **Temporal Python SDK / OpenHands（前几轮已记录）**：取消语义与「停止确认」边界继续沿用，不改动任务取消状态机。

### 本轮实现（执行端）

1. `src/agent/executor/result_outbox.py` 新增 `AgentTerminalResultOutbox`，复用 `AgentLogSpool` 抽出的 `SqliteSpool` 基础设施（同一 SQLite 文件、独立表 `agent_terminal_result_outbox`）。
2. 每条终态结果保存：`result_id`（UUID，入队时一次生成、写进 payload）、`run_id`（唯一约束）、`task_id`、`subtask_id`、`agent_id`、`status`、`message_type`、完整 `payload`（JSON）、`error`、`created_at`、`retry_count`、`last_attempt_at`、`sent_at`。
3. `HostRunner` 的 `_send_result` / `_send_failed` 统一走 `_deliver_terminal`：先在一个 `BEGIN IMMEDIATE` 事务里落库（同一 run 重复入队复用原 `result_id`），**落库失败直接报错并放弃发送**；落库成功后才发送 WebSocket，发送失败保留本地等待补传。
4. `ExecutorClient` 在 `device.registered`（首连/重连）后 `reset_inflight` 并启动补传任务；心跳周期检查超时未确认结果补传；同一连接发送成功只写 `sent_at`，30 秒重试间隔内不重复发送。
5. 新增下行消息 `agent.result_ack`（`AgentResultAckPayload`，严格 `result_id`）；只有匹配的 ACK 才删除本地行，未知/重复/畸形 ACK 不误删且不抛异常。
6. `AgentCompletedPayload` / `AgentFailedPayload` 增加可选 `result_id` 字段：新执行器总是携带，旧客户端不传仍合法。

### 明确边界

- 云端 ACK 发送端与云端持久化 Inbox 属于第二阶段，本轮**未实现**：当前云端不会回 `agent.result_ack`，因此未确认结果会一直保留在本地 outbox 中，需要第二阶段收尾。
- 云端的 `AgentCompletedPayload` 使用 `extra="forbid"`；云端与本分支同仓部署即可接受 `result_id`，若云端仍是旧版本会拒绝带 `result_id` 的消息。上线顺序要求云端先具备新 schema。
- 投递语义是 at-least-once + 稳定 `result_id` 去重；不声称网络层 exactly-once。
- 本地 outbox 暂无容量上限/归档策略，需与第二阶段一起补。


## 本轮新增：Agent 终态结果云端 Inbox（Phase 2）

分支：`feat/agent-terminal-result-inbox-20261221`（堆叠在 Phase 1 分支之上）。

### 借鉴来源（承继 Phase 1，无新增第三方代码）

- **AWS Prescriptive Guidance — Transactional outbox pattern**（同上）：消费端幂等去重（「track the processed messages」）、事务回滚不得通知下游。落点：`agent_result_receipts` 以 `result_id` 为主键、`run_id` 唯一，回执事务提交成功后才 ACK 与结算。
- **effect-queue（MIT）**：其结构里的 **idempotent inbox**（`Consumer.receive` 在同一个事务里做 inbox 查找 + 处理 + 写 inbox 行）与「重复投递不会重复应用」的边界声明。本轮只借鉴「持久化 Inbox 先行、业务处理后标记」的设计，没有复制源码；实现使用 myAgent 自己的 SQLAlchemy 模型、TaskService 状态机与 AgentRunBroker。
- **AgentRunBroker 一次性 Future 语义**（myAgent 自身）：重复投递时由 broker 的 one-shot Future 兜底，避免同一等待者被结算两次。

### 本轮实现（云端）

1. 新表 `agent_result_receipts`（模型 `AgentResultReceipt`）：`result_id` 主键、`run_id` 唯一索引、`task_id/subtask_id/agent_id/device_id/status/message_type/payload/received_at/duplicate_count/last_duplicate_at/acked_at/reconciled_at/reconcile_error`；新增 Alembic 迁移 `c9d0e1f2a3b4` 与 SQLite 补列兜底。
2. `agent_runs.device_id`：`HostAdapter.run` 下发 `agent.run` 时记录指派设备，用于云端重启后仍能校验结果来源设备。
3. `ResultReceiptService.accept_terminal_result`：
   - 设备校验（broker 实时等待者 → 已有回执 → `agent_runs.device_id`）；
   - 同 `result_id` 同 payload → 幂等重复（`duplicate_count+1`，再次 ACK）；
   - 同 `result_id` 不同 payload / 同 `run_id` 不同 `result_id` → 拒绝且不 ACK；
   - 新结果 → 单事务写入回执，提交成功才返回 accepted。
4. WebSocket 路由：回执 accepted 后先发 `agent.result_ack`，再结算 `AgentRunBroker`；无实时等待者时立即尝试 `reconcile_receipt`，否则保留回执等待对账。
5. 恢复对账：`reconcile_receipt` 用 `_result_from_payload` 还原 `AgentResult`（保持超时/取消/`stopped=false` 语义），走 `dispatcher.settle_recovered_result`（`finish_run` + `_finalize_subtask` 同一业务收尾路径）。`TaskReconciler.run_once` 在扫描/重排队任务**之前**先消费待恢复回执。实时链路完成后把对应回执标记为已收尾。
6. 观测：`/health` 的 `scheduler.result_receipts` 返回总数、重复次数、等待恢复数、恢复失败数、最老等待年龄；执行端 `result_outbox_stats()` 返回待确认数、最老年龄、累计发送尝试。

## 恢复终态结果的继续重试（Phase 3）

分支：`feat/recovered-terminal-result-retry-20261222`（堆叠在 Phase 2 分支 `feat/agent-terminal-result-inbox-20261221` / `e48d893` 之上）。

### 发现的问题

Phase 2 的 `reconcile_receipt` 在云端重启后把终态结果应用到 `AgentRun`/`Subtask`（`finish_run` + `_finalize_subtask`），但不会回到实时链路 `_execute_run` 的重试循环：实时运行里的 TIMEOUT/传输类 FAILED 会按 `_should_retry` + 任务级预算 + 重新路由自动重试，恢复出来的同样失败却直接判失败，业务行为不一致。

### 借鉴来源（2026-12-22 通过 GitHub API 取回 main 分支源码核对，非引述二手文档）

- **Temporal（`temporalio/temporal` + `temporalio/sdk-python`，均为 MIT License）**
  - 服务器 README 对平台的定位：durable execution platform，由服务器以 resilient 方式执行 Workflow，自动处理间歇性失败并重试失败操作。
  - SDK `temporalio/common.py` 的 `RetryPolicy`：`initial_interval`（默认 1s）、`backoff_coefficient`（默认 2.0）、`maximum_interval`（默认 `initial_interval * 100`）、`maximum_attempts`（0=不限）、`non_retryable_error_types`。
  - 借鉴点：**重试策略必须是持久化状态的一部分，且用不可重试错误类型区分「业务失败不重跑」**；指数退避与上限分离配置。
- **Celery（`celery/celery`，BSD-3-Clause License）**
  - `celery/app/task.py` 的 `Task.retry()`：`retries = request.retries + 1`；支持 `countdown`/`eta` 延迟重投；超过 `max_retries` 抛 `MaxRetriesExceededError`；通过 `signature_from_request(..., retries=retries)` 把重试计数与延迟一起重新入队，并用 `Retry` 异常把任务标记为「已重试」而不是「已完成」。
  - 借鉴点：**重试是一次新的持久化调度（带 retry 计数与延迟），不是内存里的循环**；预算/次数记在持久化记录上，重启后仍生效。

### 本轮采用与未采用

采用：
- 重试决策先落库（`agent_retry_intents`：result_id 唯一、计划 attempt、原 Agent、是否允许换 Agent、退避窗口、扣减后的预算剩余），再交给既有调度入口执行；
- 严格复用 myAgent 原 `_should_retry` 语义（超时/传输类失败可重试、业务失败与 `cancel_confirmed=false` 绝不重试）与任务级预算；
- 退避仍由现有 settings（`RETRY_BACKOFF_BASE_SECONDS`/`RETRY_BACKOFF_MAX_SECONDS`）按 `min(base*2^(n-1), cap)` 计算，并写成 `not_before` 持久化；
- 新 run 的唯一性继续由 `agent_runs.idempotency_key` 仲裁，重试意图的 `pending → launched` 用条件更新，重复对账/并发扫描不重复派发。

未采用（不适合 myAgent 当前形态）：
- Temporal 整套 durable execution 引擎（事件溯源历史 + 确定性重放 + 服务端定时器 + worker 轮询）——引入成本远大于收益，myAgent 已有自己的状态机、任务租约与恢复轮询器；
- 任意步骤级重试（只保留 AgentRun 级别重试，避免在不知道副作用的步骤上重放）；
- 不引入任何新的第三方运行时依赖，也不复制上述项目源码。
