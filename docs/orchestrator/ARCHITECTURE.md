# myAgent 目标架构：多 Agent 调度中心

> 本文件是改造的唯一契约。改代码前先读这里；与现有代码冲突时以本文件为准，并在 PR/提交里说明。
> 定位：myAgent 是**调度中心（orchestrator）**，不亲自执行专业任务。代码修改交给 Claude Code / Codex，
> 通用任务交给 Hermes。myAgent 只负责理解意图、拆任务、选 Agent、派发、跟踪、汇总、审批。

## 1. 三个核心概念（不许混用）

| 概念 | 表 | 含义 |
|---|---|---|
| Task | `tasks`（已有） | 用户提的一个目标 |
| Subtask | `subtasks`（新增） | 从目标拆出来的工作单元，带依赖，指派给某个 Agent |
| AgentRun | `agent_runs`（新增） | 某个 Agent 实际跑的一次实例（重试 = 新 run） |

`TaskStep` 保留：旧「本地执行器」路径（`ORCHESTRATOR_MODE=local`）继续用它，不要删。新路径（`agents` 模式）用 subtasks + agent_runs。

## 2. 文件落位

```
src/agent/agents/
├── __init__.py
├── base.py           # AgentRequest / AgentResult / AgentAdapter 抽象
├── registry.py       # AgentRegistry：从 DB + 配置加载、健康检查、pick(capability)
├── capability.py     # 能力标签常量 + 中文说明（给模型看的说明书）
└── adapters/
    ├── __init__.py   # build_adapter(record) 工厂
    ├── cli.py        # 通用 CLI 适配器（命令模板 + stdout/JSON 解析）
    ├── claude_code.py# claude -p --output-format json
    ├── codex.py      # codex exec
    ├── hermes.py     # hermes -p
    ├── host.py       # 远端 Agent Host（走 /ws/executor 的 agent.* 协议）
    └── custom_http.py# 任意 HTTP Agent（POST /run）
src/agent/services/
├── dispatcher.py     # 重写：DAG 调度器（保留旧函数供 local 模式）
├── scheduler.py      # 选出可运行子任务、依赖判定、并发闸门
├── monitor.py        # 运行状态跟踪、超时、进度事件
├── result_service.py # 结果保存 + 结构化
src/agent/workflow/
├── planner.py        # 模型产出 subtask DAG（替代旧的 ExecutionPlan 步骤）
├── router.py         # subtask.capability -> agent 选择策略（可由 registry 兜底）
├── aggregator.py     # 多 Agent 结果汇总成 Markdown 报告
```
`executor/` 保留为 **Agent Host**（Mac 端接入层）：它不再被主流程当默认执行目标，
而是「远端 Agent 运行环境」。新增 `src/agent/executor/host_runner.py` 负责在本地拉起
claude/codex/hermes 子进程并回传 `agent.*` 事件。

## 3. 枚举（schemas/enums.py）

- `TaskStatus` 新增 `AGGREGATING = "aggregating"`。
  新迁移：`RUNNING -> AGGREGATING`，`AGGREGATING -> SUCCEEDED|PARTIAL|FAILED|CANCELLED`。
  旧迁移（VERIFYING 那条链）保留不动。
- `SubtaskStatus`：`pending, ready, assigned, running, completed, failed, timeout, cancelled, blocked`
- `AgentRunStatus`：`pending, running, completed, failed, timeout, cancelled`
- `AgentStatus`：`online, offline, busy, error, unknown`

**状态只能过 `TaskService.transition()` / 子任务状态机校验函数**；Agent 自报状态不能直接决定 Task 状态。

## 4. 数据表（Alembic 迁移，不要删旧表旧列）

### agents
`id`(str PK) `name` `adapter_type`('cli'|'http'|'host') `capabilities`(JSON list[str])
`config`(JSON) `enabled`(bool) `status` `max_concurrency`(int, 默认1) `timeout_seconds`(int, 默认900)
`last_health_at`(dt|null) `last_error`(text|null) `created_at` `updated_at`

### subtasks
`id`(str PK) `task_id`(FK tasks.id) `seq`(int) `title` `description` `capability`
`dependencies`(JSON list[str]) `requires_approval`(bool, 默认false) `approved_at`(dt|null)
`assigned_agent_id`(str|null) `status` `result`(text|null) `error`(text|null)
`created_at` `updated_at` `started_at`(dt|null) `finished_at`(dt|null)

### agent_runs
`id`(str PK) `task_id` `subtask_id` `agent_id` `external_run_id`(str|null) `attempt`(int)
`status` `started_at` `finished_at` `exit_code`(int|null) `output`(text|null) `error`(text|null)
`meta`(JSON) `idempotency_key`(str unique|null)

### tasks 新列
`orchestrator_mode`(str, default 'agents') `aggregate`(JSON|null) `result_summary`(text|null)

## 5. 适配器契约（agents/base.py）

```python
@dataclass
class AgentRequest:
    run_id: str            # myAgent 的 AgentRun.id，同时是幂等键
    agent_id: str
    task_id: str
    subtask_id: str
    prompt: str            # 交给下游 Agent 的完整指令（含目标/上下文/交付要求）
    capability: str
    working_directory: str | None
    timeout_seconds: int
    context: dict[str, Any]  # 上游结果、审批范围、仓库路径等

@dataclass
class AgentResult:
    status: AgentRunStatus   # completed/failed/timeout/cancelled
    output: str
    error: str | None = None
    exit_code: int | None = None
    external_run_id: str | None = None
    artifacts: list[str] = field(default_factory=list)  # 改动/产出的文件路径
    meta: dict[str, Any] = field(default_factory=dict)

class AgentAdapter(ABC):
    async def health(self) -> dict[str, Any]: ...
    async def run(self, req: AgentRequest, on_event: Callable[[str, str], None] | None = None) -> AgentResult: ...
    async def cancel(self, run_id: str) -> None: ...
```

- `run()` 内部自己处理启动、等待、超时、解析。不允许把「等待」丢给 dispatcher 轮询。
- 统一支持 utf-8、超时 kill（先 SIGTERM，5s 后 SIGKILL）、输出截断（默认 200_000 字符）。
- 解析到的结构化信息放 `meta`（如 claude 的 `session_id`、`subtype`；codex 的 `exit_code`）。
- 任何异常都必须转成 `AgentResult(status=failed, error=...)`，不许把异常抛给 dispatcher 崩掉整轮。
- **权限分两路下发**：`context.allow_writes`（改文件）与 `context.allow_bash`（执行命令）相互独立，
  适配器各自翻译成本家 CLI 的权限开关 —— 改文件不等于能跑命令，反之亦然。
  claude：`allow_writes` → `--permission-mode acceptEdits`，`allow_bash` → `--allowedTools Bash`（可同时追加，
  `bash_args` 可覆盖，默认即上述参数）；codex：任一为真 → `writes_args`（默认 `--full-auto`），
  `allow_bash` 另读 `bash_args`（默认同 `writes_args`）；hermes：`writes_args` / `bash_args` 均从 config 读，默认空。
  `AgentResult.meta` 记录 `allow_writes`、`allow_bash` 与截断后的 argv 供审计。
- **权限三层叠加**（任何一层说不行就是不行）：
  1. 子任务能力（`code_edit` 可写、`code_testing` 可跑命令……）；
  2. **实际服务能力** `served_capability`：能力降级到 `general_task` 时权限按 `general_task` 算，
     不能沿用 `code_edit` 的权限（旧实现按原始能力算，等于降级就顺带扩权）；
  3. Agent 的 `permission_ceiling`（`{"writes": bool, "bash": bool}`）：配置里的硬边界，审批也绕不过。
  子任务显式审批且已批准时，可以突破第 1、2 层（用户看过具体动作），第 3 层始终生效。
- **能力降级 + 特权任务必须重新审批**：`code_edit` / `repo_operations` / `code_testing` 命中降级
  （如只剩 `general_task` 的 Agent）且该子任务未批准时，调度器把它标 `requires_approval`、
  子任务 `blocked`、任务转 `awaiting_approval`，并在日志/事件里写「能力降级」原因；
  用户批准后才跑，权限仍受 `permission_ceiling` 限制。

## 6. Agent Host 协议（远端执行，走现有 /ws/executor 连接）

云端 → Host：
```json
{"type":"agent.run","payload":{"run_id":"...","agent_id":"claude_code","task_id":"...","subtask_id":"...",
 "prompt":"...","working_directory":"...","timeout_seconds":900,"capability":"code_review","context":{}}}
{"type":"agent.cancel","payload":{"run_id":"..."}}
```
Host → 云端：
```json
{"type":"agent.started","payload":{"run_id":"..."}}
{"type":"agent.log","payload":{"run_id":"...","message":"..."}}
{"type":"agent.progress","payload":{"run_id":"...","message":"..."}}
{"type":"agent.completed","payload":{"run_id":"...","output":"...","exit_code":0,"artifacts":[],"meta":{}}}
{"type":"agent.failed","payload":{"run_id":"...","error":"...","exit_code":1,"meta":{}}}
```
Host 侧复用 `executor/client.py` 的连接与令牌逻辑；旧 `capability.run` 协议继续保留（local 模式/兼容）。

## 7. Dispatcher 流程（agents 模式）

```
approve → claim_for_dispatch(原子) → status=running
loop:
  ready = [st for st in subtasks if st.status=='pending' and all(dep.status=='completed')]
  blocked = [st for st in subtasks if st.status=='pending' and any(dep.status in TERMINAL_FAIL)]
  for st in ready[: free_slots]:  st→ready→assigned(选 agent)→running，spawn asyncio task
  等任意 run 结束 → 落库 → st 终态
  无 running 且无 ready → 结束
全部终态 → AGGREGATING → aggregator → SUCCEEDED|PARTIAL|FAILED → notifier
```
- 并发上限 `settings.agent_max_parallel`（默认 3）。
- 选 Agent：capability 匹配 → enabled 且 status != error/offline → 未超 max_concurrency → 当前运行数最少者优先；
  没有可用 Agent 时该子任务 `failed`，错误写「无可用 Agent 能处理 capability=X」，不阻塞其它子任务。
- **host 型 Agent 额外要求在线执行器**：`adapter_type == "host"` 的 Agent 只有在
  `services.registry.list()`（`/ws/executor` 长连接）非空时才参与选择，否则一律跳过。
  所有 host Agent 都因这一条被跳过时，`AgentRegistry.last_unavailable_reason(capability)`
  返回「Agent Host 未连接（需在 Mac 上启动 xiaoxiao-executor）」，dispatcher 用它作为
  子任务失败原因。健康检查同口径：host 无在线执行器 → `offline`，有 → `online`。
- **并发名额是数据库级原子抢占**：选人时先按「运行数最少」排序，再对每个候选做
  `UPDATE agents SET active_runs = active_runs + 1 WHERE id = ? AND active_runs < max_concurrency`，
  只有 rowcount=1 才算抢到（跨进程有效，不用进程内锁）。`claim_slot(observed=...)` 会先用
  库里真实的 running run 数把计数抬高（自愈老数据与漂移），run 结束/取消在**同一个事务**里
  `active_runs - 1`（`TaskService._release_agent_slot`）。启动时 `sync_active_runs()` 按
  running run 重算，清掉进程被杀留下的僵尸名额。
- **健康检查真的探适配器**：`AgentRegistry.health()` → `build_adapter(record).health()`，
  cli 走 `which + 可执行权限 + 白名单`（缺失 → `error`），host 看是否有在线且声明支持该
  agent_id 的执行器，http 查 endpoint 配置。状态：`online` / `busy`（名额满）/
  `offline` / `error` / `unknown`。后台 `health_scheduler` 每 `HEALTH_CHECK_INTERVAL_SECONDS`
  （默认 60s，0=关闭）巡检一次；执行器连上/断开时立刻重探 host 型 Agent，不等下一轮。
- 重试：`settings.step_max_retries` 次，重试生成**新 run**（attempt+1，新幂等键），只有 timeout/传输失败才重试。
- 重新路由：仅当上一次 run 未产生副作用（`meta.side_effects == []` 或 `artifacts` 为空）才允许换 Agent 重跑。
- `requires_approval=True` 的子任务在开跑前若 `approved_at` 为空 → 该子任务 `blocked`，Task 转 `awaiting_approval`，
  用户批准后再继续（批准接口见 §9）。
- 取消：`POST /api/tasks/{id}/cancel` 取消所有运行中的 run（adapter.cancel），子任务置 cancelled。
- 超时 / 取消闭环（host 型）：cloud 侧看门狗 = `req.timeout + settings.host_timeout_slack_seconds`，
  **必须晚于** Host 自己的超时（Host 手里有进程，它的超时才权威）。到点后保留 broker 里的 `device_id`
  下发 `agent.cancel`，等 Host 回 `agent.cancelled {stopped}` 最多 `cancel_ack_timeout_seconds`。
  Host 自己超时/取消时在 `agent.failed.meta.stopped` 里直接回报进程已停。
  `AgentResult.cancel_confirmed is False` 时**禁止重试**（旧进程可能还在跑，重试会两个 Agent 同目录改文件）。
- 工作目录：`resolve_working_directory(mode=)` 分三档 —— `declared`（云端：只判绝对路径 / `..` / 控制字符，
  不碰磁盘；Mac 的 `/Users/...` 在云端不存在也必须放行）、`local`/`strict`（执行机：存在性 + `allowed_roots`）。
  planner 推断出的路径同样走 `declared`；`..` 一律不猜。
- 配置双文件：`config/agents.yaml`（云端视角：`adapter_type: host` + device_id）与
  `config/agents.local.yaml`（本机视角：`adapter_type: cli` + 绝对路径 command）。执行器注册时上报
  `agent_ids`，云端只把 agent.run 派给声明支持它的机器；条目可写 `enabled: false` 下架。
- 事件（SSE）持久化：`TaskEventBus.publish` 先把事件交给 `services/event_store.py`
  批量写入 `execution_logs`（补 `subtask_id` / `agent_id` 两列），再推给订阅者 ——
  **没有订阅者时也会落库**（以前直接 return，用户没打开进度页就全丢）。
  写入可靠性：`_flush` 失败重试 3 次（0.2/0.5/1s 退避）后计入 `write_failed`；
  `stop()` **不 cancel writer**，投哨兵让它把在途批 + 队列剩余刷完（超时才强杀）；
  `dropped / write_failed / written / forced_stops / queue_depth` 由 `/health.events` 暴露。
- SSE 两端（任务级 / 全局）的交接顺序固定为 **先订阅 → 再分页回放 → 水位去重 → 接实时**：
  `subscribe()` 调用即登记，前置零成本；反过来（先 `await replay()`）时，回放那个 await
  窗口里发布的事件既不进历史查询、也进不了还没成立的订阅 → **永久丢失**。
  回放用 `event_store.iter_replay()` 分页补到最新一条（单次查询 ≤1000 条，
  累计上限 `MAX_REPLAY_EVENTS`=2 万，超限补一条 `replay_truncated` 说明截断）；
  `?after=<id>` / `Last-Event-ID` 只补其后，没给就补最近一页（200 条）。
  水位去重（`api/sse.py:ReplayWatermark`）用「时刻 + 指纹」：早于水位→重复，晚于→不重复，
  同刻再比 `(task_id, kind, message)`。只比时刻会把同一微秒里刚发生的另一条事件误杀。
  前提是 `publish()` 里实时事件的 `at` 与入库的 `created_at` 取同一个 `now` —— 取两次
  `utcnow()` 差几微秒就把新事件当旧事件丢掉。实时事件本身不带 id（入库后才有）。
- 关闭信号与队列容量解耦：`stop()` 置位 `asyncio.Event`，writer 刷完手上批次和队列剩余后退出；
  不再往队列塞 None 哨兵（队列满时塞不进去，只能等满超时被强杀，在途批丢）。
- 全局流（`/api/events`）只回放 `GLOBAL_EVENT_KINDS` 白名单
  （`task_status/subtask_*/reminder/replay_truncated`）：`run_log`、`log` 是排障信息，
  推给手机就是刷屏；任务级流仍保留 Agent 输出。
- 保留期 `EVENT_RETENTION_DAYS`（默认 7 天），清理只删事件行，`kind=agent_run` 审计行保留。
- 重启收尾 + 孤儿清理：启动时 `recover_interrupted()` 把中断的任务/子任务/run 收成
  `partial|failed`，`sync_active_runs()` 校正名额；执行器重连时上报自己还在跑的
  `active_runs`（run_id 列表），云端对「已收尾或不认识」的 run 下发 `agent.cancel`，
  避免「云端认为失败、Mac 还在改文件」。schema 演进：新增列由 alembic 迁移负责
  （`c1d2e3f4a5b6` = permission_ceiling/active_runs，`c3e4f5a6b7c8` = execution_logs 的事件列）；
  `init_db()` 另有一层 SQLite 补列兜底，因为 `create_all` 不会给已有表加列，
  老 `data/jarvis.db` 会直接报 `no such column`。
- **P6 独立结果验证层（Agents 模式）**：Agent 进程 `exit_code=0` 不再直接等于子任务 `completed`。
  `_finalize_subtask` 在 `COMPLETED` 分叉先调用 `services/verifier.py::verify_agent_result(capability,
  output, exit_code, artifacts, meta) -> VerificationOutcome`：
  - 能力名归一：`disk_usage→disk.usage`、`system_info→system.info`、`git_status→git.status`、
    `file_read→file.read`，复用 Local 模式 `_EXTRA_CHECKS` 的确定性内容校验；未知能力走通用规则
    （退出码 + 非空输出/产出文件，不靠关键词猜）。
  - 验证失败：子任务改 `FAILED`（错误为「结果验证失败（检查项 X）：固定原因」，不回显原始产出），
    发布 `verification_failed` 事件 + `kind=agent_run` 错误日志，阻断下游依赖；`AgentRun` 保留真实
    进程 `status/exit_code`，不被验证结论覆盖；既有 `blocking_delivery_failure_reason` 与
    `suspicious_output_reason`（附加风险信号）全部保留。
  - 收口幂等：`TaskService.transition_subtask(..., expected_status=SubtaskStatus.RUNNING)` 用条件 UPDATE
    保证只有一个赢家；并发/重复收口不重复记录日志/事件、不回退或覆盖终态。
  - 结构化结果：每个 timeline 条目新增 `verification: {passed, reason, check_name}`；top-level
    `verification` 保留原四键（`verified/unverified/passed/summary`，unverified 增加 `check_name`）向后兼容。
  - 汇总报告新增固定段落 `## 结果验证`（在「改动文件」之后）：展示验证结论、已执行检查、
    逐项检查明细、失败原因与被阻止交付项，并明确「Agent 执行成功 ≠ 结果验证成功」。

## 8. Planner / Aggregator

**planner.py**：`plan_subtasks(goal, context, memories) -> list[SubtaskPlan]`
- 模型输出必须是 JSON：`{"subtasks":[{"id":"s1","title":..,"description":..,"capability":..,"depends_on":[],"requires_approval":false}]}`；
- 代码侧强校验：id 唯一、depends_on 引用存在、无环、数量 ≤ `settings.plan_max_subtasks`(默认 8)、
  capability 必须 ∈ registry 汇总能力集（未知 → 取默认能力或丢弃该子任务）；
- 校验失败：重试 1 次；仍失败 → 退化为单个子任务（capability=`code_analysis`，交默认 agent）。
- **保留**旧 `workflow/nodes.py` 的本地能力规划路径，mode=local 时继续用。

**aggregator.py**：`aggregate(task) -> (status, markdown, structured)`
- 先代码后模型：完备性（哪些必需子任务未完成）、失败清单、改动文件并集（来自各 run.artifacts）、
  耗时统计；再把代码结论喂给模型写成中文报告（模型失败则用代码拼的 markdown 兜底）。
- 报告段落（七段固定）：总体结论 / 执行时间线（子任务→Agent→状态）/ 各 Agent 结果要点 / 改动文件 /
  结果验证 / 未解决与失败项 / 建议下一步。`## 结果验证` 由 `_verification_lines()` 根据
  `structured.timeline[].verification` 生成，逐项列出检查项 `check_name`、通过状态与原因，
  并单列「被阻止交付」；提示词 `AGGREGATE_SYSTEM` 同步要求该段。
- 落库 `tasks.aggregate`(JSON) 与 `tasks.result_summary`(Markdown)。

## 9. API 新增（手机端只依赖这些 + 现有接口）

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/api/agents` | Agent 列表（含状态/能力/负载） |
| GET | `/api/agents/{id}` | Agent 详情 |
| POST | `/api/agents/{id}/health` | 主动健康检查 |
| POST | `/api/agents/{id}/enable`、`/disable` | 启停 |
| GET | `/api/tasks/{id}/subtasks` | 子任务列表 |
| GET | `/api/tasks/{id}/runs` | 运行记录 |
| GET | `/api/tasks/{id}/report` | 汇总报告（markdown + 结构化） |
| POST | `/api/tasks/{id}/subtasks/{sid}/approve` | 子任务级审批 |
| GET | `/api/tasks/{id}/events` | SSE 进度流（text/event-stream） |

## 10. 安全与可靠性（硬要求）

- Agent 可执行文件白名单：`settings.agent_allowed_binaries`（逗号分隔，默认 claude,codex,hermes）；
  adapter 启动前 `shutil.which()` 解析绝对路径，不在白名单 → 拒绝并记 failed。
- `working_directory` 必须落在 `settings.allowed_roots`（复用 executor/sandbox 的校验函数）。
- 不允许拼接 shell 字符串：一律 `asyncio.create_subprocess_exec`。
- 幂等：同一 `(subtask_id, attempt)` 只有一个 run 能进 running（条件 UPDATE，rowcount=1 才算赢）。
- 恢复：启动时 `recover_interrupted()` 额外把 running 的 subtask/agent_run 收尾成 failed/timeout，Task 转 partial。
- 审批：计划级（现有 `task_approvals` + plan_hash）保持不变；子任务级审批新增 `subtasks.approved_at`。
- `allow_bash` 等于把该 Agent 的原生命令能力交给它：myAgent 的 shell 白名单/沙箱只约束自己的本机执行器
  （`executor/`），管不到下游 CLI 内部怎么跑命令。需要收紧时在 `config/agents.yaml` 按 Agent 关闭 ——
  把该 Agent 的 `bash_args` 设为空列表（hermes 默认即 `bash_args: []`，不授予命令权限）。

## 11. 兼容与回归

- `ORCHESTRATOR_MODE=local` 走旧链路（executor + task_steps），一行代码都不许坏。
- 默认 `agents`。
- 旧 API/CLI 全部保留。
- 每次改动必须过：`uv run pytest -q && uv run ruff check . && uv run mypy --strict src/`。

## 12. 本机能力直连（adapter_type = executor）

**问题**：agents 模式下规划器只能把能力派给 CLI 型 Agent，于是「查看磁盘」被归成
`general_task`、派给 hermes，实测 **7 分 47 秒**才回一句清理建议。而执行器里的
`disk.usage` / `system.info` 本来是确定性函数，毫秒级返回，却没有一条路通向它。

**做法**：新增 `adapter_type=executor`（`agents/adapters/executor_capability.py`）：
云端把子任务能力映射成执行器能力名（`disk_usage` → `disk.usage`），经 WebSocket 下发
`capability.execute`，执行器复用已有的 `_execute_step`（沙箱、参数校验、幂等都在里面），
结果原样回到云端成为 `AgentResult`。执行器侧不需要新写执行逻辑，只多一条消息分派。

**选人规则**：`registry.pick()` 排序改为「专才优先」——
带 `general_task` 的是兜底选手，只在没有更窄的 Agent 能接时才用；
executor 型 Agent 的可用性以**长连接是否在线**为准（DB 里的 status 可能是陈旧的），
执行器上线/断开时一并重探（`ws._refresh_host_agents` 覆盖 host + executor 两类）。

**规划兜底**：提示词里已要求「纯本机查询用窄能力」，但模型不稳定（同一句话两次规划，
一次 `disk_usage`、一次 `general_task`）。`workflow/planner.py` 因此加了一道确定性归一：
`general_task` + 系统查询关键词 → 改写为 `disk_usage` / `system_info` / `process_list` /
`git_status`；带「代码/测试/重构」等字样时不改写（避免误伤），窄能力不可用时保持原样。

**工作目录**：模型偶尔把中文词当目录名（真实案例：「查看磁盘分区」→ `working_directory="/分区"`）。
云端只做形状校验（看不到执行机的文件系统），本机执行器校验失败时**降级到默认目录继续跑**，
并把降级事实写进 `agent.log` 与结果 `meta.working_directory_fallback`，不再整条子任务判死。

**实测**：连续 3 次「查看我电脑磁盘还剩多少空间」→ 全部 `disk_usage @ mac_host`，
执行 0.0–0.1 秒，端到端 7–9 秒（规划占 3–7 秒）。
