# 小小 V1.0

在 Mac 上真正能干活的助手：**云端大脑负责思考与授权，本地执行器负责动手，终端负责指挥。**

一句话验收：

```bash
xiaoxiao ask "检查一下我的 Mac 系统状态，看看磁盘还剩多少空间"
# → 出方案（不执行）→ 等你批准 → 下发到 Mac → 执行 → 验证证据 → 中文汇报
```

## 为什么不是「又一个聊天机器人」

| 普通聊天机器人 | 小小 |
|---|---|
| 模型直接编一段回答 | 模型只产出**方案**，由 Python 决定能不能执行 |
| 说「我帮你看了」 | 必须拿到**真实执行证据**（退出码 + 输出 + 哈希）才算完成 |
| 模型自己判断做完了 | 规则验证器判定，全部通过才敢标 `succeeded` |
| 权限在提示词里 | 权限在**数据库的审批记录**里，且绑定方案指纹 |

## 架构

默认模式（`ORCHESTRATOR_MODE=agents`）：**云端只调度，Mac 上的 claude / codex / hermes 才是动手的**。

```mermaid
flowchart TB
    subgraph 客户端
        CLI["CLI / 手机 App"]
    end

    subgraph 云端["云端 FastAPI :8765"]
        API["HTTP API<br/>chat / tasks / approvals / agents"]
        PLAN["LangGraph 规划图<br/>plan → 审批闸门 → finalize"]
        SCHED["调度中心<br/>Router + Dispatcher<br/>子任务 DAG · 并发名额 · 重试 · 取消"]
        MON["Monitor<br/>SSE 事件（落库）· 超时看门狗"]
        DB[("SQLite / PostgreSQL<br/>tasks · subtasks · agent_runs · execution_logs")]
    end

    subgraph Mac["Mac 执行器"]
        HOST["Agent Host<br/>按 agent_id 拉起本机 CLI"]
        C1["claude"]
        C2["codex"]
        C3["hermes"]
        CAP["旧链路能力<br/>system.info / disk.usage …"]
    end

    CLI --> API --> PLAN --> SCHED
    SCHED -- "agent.run（/ws/executor）" --> HOST
    HOST --> C1 & C2 & C3
    HOST -- "agent.completed / agent.cancelled" --> SCHED
    SCHED --> MON --> DB
    SCHED --> DB
    SCHED -. "local 模式" .-> CAP
```

`ORCHESTRATOR_MODE=local` 时回到旧链路：云端下发 `task.execute`，Mac 用 `executor/` 里的
确定性能力（system.info / disk.usage / git.status / shell.run…）逐步执行并回传证据。

**分工边界（改代码前必须认同）**

- LangGraph 节点只「思考」：调模型、产方案、算风险，**不写库、不发消息**。
- `services/` 只「执行」：状态迁移、授权校验、下发、验证、汇报。
- `executor/` 只「动手」：能力实现 + 沙箱，永远不主动连云端以外的地址。
- 模型永远不能改任务状态、不能给方案签字。

## 多 Agent 调度中心（2026-12 起）

**定位**：myAgent 是**调度中心（orchestrator）**，不亲自执行专业任务。
代码修改交给 Claude Code / Codex，通用任务交给 Hermes；myAgent 只负责
理解意图、拆子任务、选 Agent、派发、跟踪、汇总、审批。

三个概念不许混用：

| 概念 | 表 | 含义 |
|---|---|---|
| Task | `tasks` | 用户提的一个目标 |
| Subtask | `subtasks` | 从目标拆出来的工作单元，带依赖，指派给某个 Agent |
| AgentRun | `agent_runs` | 某个 Agent 实际跑的一次实例（重试 = 新 run） |

```mermaid
flowchart LR
    U["用户<br/>CLI / 手机"] --> API["FastAPI<br/>/api/*"]
    API --> PL["Planner<br/>子任务 DAG"]
    PL --> RT["Router<br/>按 capability 选 Agent"]
    RT --> SC["Scheduler<br/>依赖判定 + 并发闸门"]
    SC --> A1["Claude Code<br/>Adapter"]
    SC --> A2["Codex<br/>Adapter"]
    SC --> A3["Hermes<br/>Adapter"]
    SC --> A4["Agent Host<br/>/ws/executor"]
    A1 --> DB[("SQLite / PostgreSQL<br/>tasks · subtasks · agent_runs")]
    A2 --> DB
    A3 --> DB
    A4 --> DB
    SC --> MON["Monitor<br/>SSE 事件 · 超时看门狗"]
    MON --> AGG["Aggregator<br/>代码结论 + 中文报告"]
    AGG --> NOTIFY["Notifier<br/>macos / webhook / log"]
    AGG --> API
```

**六个模块的职责**

| 模块 | 代码 | 职责 |
|---|---|---|
| 统一适配器 | `agents/base.py`、`agents/adapters/` | 把 CLI / HTTP / 远端 Host 包装成同一个 `AgentAdapter`；超时、取消、输出截断都在适配器内收口 |
| Agent 注册中心 | `agents/registry.py`、`agents/capability.py` | 从 DB + `config/agents.yaml` 加载 Agent；健康检查；按能力与负载 `pick()` |
| 规划与路由 | `workflow/planner.py`、`workflow/router.py` | 模型产子任务 DAG（id 唯一、依赖存在、无环、能力白名单）；`pick_agent` 兜底路由 |
| DAG 调度 | `services/scheduler.py`、`services/dispatcher.py` | ready/blocked 计算、并发闸门、原子抢占 run、重试、子任务级审批 |
| 监控与汇总 | `services/monitor.py`、`services/result_service.py`、`workflow/aggregator.py` | SSE 事件、超时看门狗；先代码后模型生成中文报告与结构化结论 |
| 对外接口 | `api/routes/`、`cli/main.py` | HTTP API（手机端只依赖这些）与 CLI；不做业务逻辑，直接打接口 |

**调度中心的四条硬约束**

| 约束 | 规则 | 为什么 |
|---|---|---|
| 执行位置 | `config/agents.yaml` 只写「在哪台机器上」（`adapter_type: host`），真正的命令在 `config/agents.local.yaml`（`adapter_type: cli` + 绝对路径） | 云端没有 claude/codex/hermes，写成 cli 会在服务器上 command not found |
| 权限 | 三层取交：子任务能力 → **实际服务能力** → `permission_ceiling`；`code_edit`/`repo_operations` 降级到通用 Agent 时自动转审批 | 能力降级不能顺带把写文件/跑命令的权限扩出去 |
| 并发 | `agents.active_runs` 条件 UPDATE 抢占名额（跨进程原子），跑完/取消在同一事务里还回去 | 「先 count 再插入」会被并发穿透，同一个 max_concurrency=1 的 Agent 跑两个 |
| 超时/重启 | 超时先下发 `agent.cancel` 并等回执；回执没到就**禁止重试**；云端重启后执行器重连时上报还在跑的 run，云端清理孤儿进程 | 否则云端说失败、Mac 上旧进程还在改文件，重试后两个 Agent 同目录打架 |

事件（进度/状态/子任务）会落库到 `execution_logs`：SSE 断线重连带
`?after=<id>` 或 `Last-Event-ID` 就能补齐，服务重启后历史也还在。

**`ORCHESTRATOR_MODE`**

| 取值 | 链路 | 说明 |
|---|---|---|
| `agents`（默认） | `subtasks` + `agent_runs` | 调度中心：拆子任务 → 选 Agent → 并发执行 → 汇总报告 |
| `local` | `executor/` + `task_steps` + `dispatcher.dispatch_task()` | 旧链路，完整保留；本机执行器逐步执行、验证证据、汇报 |

```bash
ORCHESTRATOR_MODE=local xiaoxiao serve   # 临时回到旧链路
```

**调度中心 API（手机端只依赖这些 + 现有接口）**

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
| GET | `/api/tasks/{id}/events` | SSE 进度流（`text/event-stream`，支持 `?after=<id>` 断线补投） |
| GET | `/api/events` | 全局事件流（手机端主动推送，同样支持 `?after=<id>`） |

字段契约由 `tests/integration_tests/test_mobile_api_contract.py` 锁定：
九个接口各调一次（含从 SSE 取一条事件），字段名改动会直接让测试失败。

**演示流程（ask → 批准 → watch → report）**

```bash
bash scripts/demo_orchestrator.sh
```

脚本会起本地假模型 + 127.0.0.1:8766 临时库 + `config/agents_demo.yaml`
（所有 Agent 都是 `tests/fakes/fake_agent.py`），不调用真实 API，依次执行：

```bash
xiaoxiao ask "帮我分析仓库现状，并整理下一步建议"   # 拆子任务，停在待审批
xiaoxiao approve <task_id> --no-watch               # 批准
xiaoxiao watch <task_id>                            # 子任务进度树，完成即退出
xiaoxiao report <task_id>                           # 完整中文报告
```

`xiaoxiao watch` 每 1.5 秒刷新：Task 状态 + 每个子任务的状态 / Agent / 耗时；
`ORCHESTRATOR_MODE=local` 或没有子任务时，自动退回原来的步骤进度显示。

**如何接入一个新 Agent**

分两步，**两个文件各写一半**（云端与 Mac 的配置不能合并，原因见「四条硬约束」）：

`config/agents.yaml`（云端：只描述「在哪台机器上执行」，命令不写这里）：

```yaml
agents:
  - id: my_agent                 # 全局唯一；不要复用 claude_code / codex 等内置 id
    name: 我的 Agent
    adapter_type: host           # 云端侧一律 host：交给在线执行器
    capabilities:                # 规划器只会从这些能力里拆任务
      - code_analysis
      - documentation
    config:
      device_id: ""              # 留空 = 任何一台在线的执行器都能接
    max_concurrency: 1
    timeout_seconds: 900
    permission_ceiling: {writes: false, bash: false}   # 这个 Agent 最多能干什么
```

`config/agents.local.yaml`（Mac：真正跑的命令，只有执行器读它）：

```yaml
agents:
  - id: my_agent                 # 必须和云端那条的 id 一致
    name: 我的 Agent
    adapter_type: cli
    capabilities: [code_analysis, documentation]
    config:
      # {prompt} 会被替换成完整指令；不写占位符则从 stdin 喂入。
      # 用绝对路径：执行器常被 launchd 拉起，PATH 里没有 ~/.local/bin
      command: ["/Users/me/bin/my-agent", "--task", "{prompt}"]
      writes_args: ["--allow-write"]   # 可写子任务追加（可选）
      bash_args: []                    # 跑命令子任务追加；[] = 关闭
    max_concurrency: 1
    timeout_seconds: 900
```

完事重启服务与执行器并检查：

```bash
xiaoxiao agents                  # 能看到新 Agent（status 来自真实探测）
xiaoxiao agents health my_agent  # 可执行文件与配置是否可用
```

安全约束：命令首词必须在 `AGENT_ALLOWED_BINARIES`（默认 `claude,codex,hermes`）；
`working_directory` 在云端只做形状校验（绝对路径、无 `..`），真正存在性与 `ALLOWED_ROOTS`
由执行端判定；一律 `asyncio.create_subprocess_exec`，不拼 shell 字符串。
HTTP Agent 的 `endpoint` 默认只允许本机回环地址（`AGENT_ALLOWED_HOSTS` 可放宽）。

## 任务生命周期

```
pending → planning → awaiting_approval → approved → running → verifying → succeeded
                            │                                        ├→ partial
                            ├→ rejected                              └→ failed
                            └→ cancelled
```

状态迁移表写在 `src/agent/schemas/enums.py:ALLOWED_TRANSITIONS`，非法迁移直接抛异常。
任何模块想改状态，只能调 `TaskService.transition()`。

## 三条安全线

1. **审批是数据库记录，不是图状态。**
   `planning_graph` 在审批闸门用 `interrupt()` 暂停，但这只是流程暂停。
   真正执行前，`dispatcher` 会查 `task_approvals` 表里有没有
   `decision=approve` 且 `plan_hash` 与当前方案一致的记录，查不到就拒绝下发。
2. **方案指纹绑定。**
   用户批准时记下方案指纹；方案若被改动，指纹不匹配 → 拒绝执行（`409`）。
3. **执行器侧沙箱。**
   路径必须在 `ALLOWED_ROOTS` 内（命令里出现的绝对路径也一并校验）；
   `shell.run` 首词必须在白名单，且**解释器（python/node/…）、提权（sudo/su）、
   写盘（rm/mv/cp/dd/…）、网络（curl/ssh/scp/…）、包管理器（brew/pip/npm/…）永久硬禁**——
   写进 `.env` 也不放行；`find -delete/-exec`、`sed -i`、`--output`、`git clean/reset --hard`
   等「只读命令的写副作用」由参数级黑名单拦住；命令超时强制中断。
   能力参数还会做类型与范围校验，模型给 `["ls","-la"]` 这种类型直接拒。

> 为什么改这一版：旧白名单放行了 `python3`，而
> `python3 -c "__import__('shutil').rmtree(...)"` 不含任何被禁元字符 —— 等于本机任意代码执行。
> 同类问题还有 `find . -delete`、`git clean -fdx`。回归用例在
> `tests/unit_tests/test_security_hardening.py`。

## 快速开始

### 一条命令跑起来（推荐）

```bash
uv tool install --editable ~/myAgent   # 只需一次：装成全局命令
xiaoxiao                                # = xiaoxiao up：起云端 + 起执行器 + 进会话
```

看到下面几行就说明一切就绪，直接说话即可：

```
云端已就绪 http://127.0.0.1:8765
执行器已上线（6 项能力）
```

Ctrl+C 或 `/exit` 会把服务与执行器一起关掉。只想跑服务不进会话：`xiaoxiao up --no-chat`。

### 分开跑（调试用）

```bash
# 终端 A
xiaoxiao serve

# 终端 B
xiaoxiao-executor

# 终端 C
xiaoxiao chat
```

子进程日志在 `data/up-server.log`、`data/up-executor.log`。

### 终端会话（`xiaoxiao chat`）

```bash
xiaoxiao chat                     # 新建会话并进入
xiaoxiao chat --last              # 续接最近一个会话
xiaoxiao chat --conv conv_xxx     # 续接指定会话
xiaoxiao sessions                 # 列出所有会话
xiaoxiao new "排查磁盘"            # 只建会话，不进交互
```

会话里的斜杠命令：

| 命令 | 作用 |
|---|---|
| `/approve [任务ID]` | 批准方案并等执行结束（不带 ID 用最近一个） |
| `/reject [任务ID]` | 拒绝方案 |
| `/show [任务ID]` | 看任务详情与汇报 |
| `/tasks` `/devices` `/sessions` | 最近任务 / 在线执行器 / 会话列表 |
| `/new [标题]` `/switch <会话ID>` | 开新会话 / 切会话 |
| `/remember 键=值` `/memories` `/forget 键` | 长期记忆的写/看/删 |
| `/search 关键词` | 在以前的会话里检索 |
| `/remind 10m 喝水` `/reminders` | 设提醒 / 看提醒（自动带进规划提示词） |
| `/help` `/exit` | 帮助 / 退出 |

一次性命令（不进交互）：

```bash
xiaoxiao ask "检查一下我的 Mac 系统状态"
xiaoxiao approve task_xxxxxxxx     # 自动等到执行结束并打印汇报
xiaoxiao tasks                     # 最近任务
xiaoxiao show task_xxx             # 任务详情（步骤 + 汇报）
xiaoxiao logs task_xxx             # 执行日志
xiaoxiao devices                   # 在线设备与能力
xiaoxiao reject task_xxx -m 先不动
xiaoxiao cancel task_xxx
xiaoxiao-executor --list           # 只看本机能力，不连接
xiaoxiao remember repo_path ~/myAgent          # 记一条长期事实
xiaoxiao memories                              # 看记忆
xiaoxiao forget repo_path                      # 删记忆
xiaoxiao remind "喝水" --in 30m                # 30 分钟后提醒（也支持 --at 2026-12-01T09:00）
xiaoxiao reminders                             # 看未推送的提醒
xiaoxiao unremind rem_xxxxxxxx                 # 取消提醒
xiaoxiao search 仓库                           # 跨会话检索以前的对话
```

## 长期记忆与提醒

**长期记忆**（`memories` 表）不再是摆设：

- 写入：`xiaoxiao remember 键 值`、`/remember 键=值`、`POST /api/memories`；
- 注入：每次规划都会把记忆拼进提示词（`MEMORY_PROMPT_LIMIT` 控制条数），
  所以「我的仓库在 ~/myAgent」这种事实不用反复说；
- 模型也可以**提议**记忆：方案 JSON 里带 `remember` 字段，但**只有用户批准后才落库**，
  模型不能自己往记忆里写东西。

**跨会话检索**（`services/retrieval.py`）：说一句提示就能想起以前的对话。

- 闲聊时云端自动从**其他会话**里检索相关片段（中文 2-gram 关键词打分，不依赖 FTS5），
  命中后作为「相关历史」注入提示词；当前会话本身的历史是逐轮带的，不会重复注入；
- 手动查：`xiaoxiao search 仓库`、会话内 `/search 仓库`、`GET /api/search?q=`；
- 可关：`RETRIEVAL_ENABLED=false`；命中条数 `RETRIEVAL_LIMIT`，扫描窗口 `RETRIEVAL_SCAN_LIMIT`。

> 为什么不建 FTS5 索引：本机 SQLite 3.50 的 trigram tokenizer 要求查询 ≥3 字符，
> 中文两字词（「阿九」「仓库」）直接查不出来；数据量几千条时关键词打分扫描是毫秒级，
> 而且 SQLite / PostgreSQL 通用，省掉一套索引迁移。

**提醒与主动推送**（`reminders` 表 + 进程内轮询器）：

- 建提醒后，后台每 `REMINDER_POLL_SECONDS`（默认 15s）扫一次，到点推送；
- 推送通道由 `NOTIFY_CHANNEL` 决定：`macos`（系统通知栏）/ `webhook`（任意 HTTP 端点，
  可直接接 Telegram Bot API）/ `log`；
- **任务跑完也会推一条**（成功/部分成功/失败），不用盯着终端；
- 提醒状态在数据库里，进程重启后未推送的提醒照样会推，不会丢。

## 可靠性：断线、重试与重启对账

| 场景 | 以前 | 现在 |
|---|---|---|
| 执行器掉线 | 云端傻等 120s 超时 | 掉线**立刻**唤醒等待中的步骤，失败原因写明「设备断线」 |
| 云端超时重发 | 执行器可能重复动手 | 幂等结果**落盘**（`data/executor_idempotency.db`），重启后依然认账 |
| 单步超时 | 直接判失败 | 自动重试（`STEP_MAX_RETRIES`，默认 1 次），重试复用同一幂等键；**业务失败不重试** |
| 云端进程重启 | 半路任务永久卡在 `running` | 启动时对账：`planning/approved/running/verifying` 一律收尾成 `failed` 并写原因 |
| 模型规划出危险命令 | 批准后执行时才被沙箱拒 | 规划阶段就用沙箱预检，直接剔除并写进 `risk_notes` |
| **结果来源可伪造** | 任何在线设备都能冒充别人回「执行成功」 | 结果必须来自**已认证的那条连接**；消息自称的 `device_id` 一律不采信（不符直接丢弃） |
| **同一任务被下发两次** | 两个请求同时 approve 就会重复执行 | `claim_for_dispatch()` 用 `UPDATE ... WHERE status='approved'` 原子抢占，多进程/多实例只有一个赢家 |
| **同一幂等键并发执行** | 缓存没命中就各跑一遍 | 执行器加 in-flight 表：同键的第二条等第一条的结果，只动手一次 |
| **重启丢失审批流程状态** | 图状态在内存，重启后只能判失败 | checkpointer 落盘（`data/langgraph_checkpoints.db`），重启后仍能 resume 到收尾 |
| **生产没配令牌就上线** | 只靠文档提醒，漏了就裸奔 | `APP_ENV=production` 启动硬校验：令牌缺失/过短/相同/开发默认值、往云端推 macos 通知 → 直接拒绝启动 |


## 配置（`.env`）

| 变量 | 说明 |
|---|---|
| `DEEPSEEK_API_KEY` / `DEEPSEEK_BASE_URL` / `DEEPSEEK_MODEL` | 模型接入（OpenAI 兼容） |
| `HOST` / `PORT` | 云端监听地址，默认 `127.0.0.1:8765` |
| `API_TOKEN` | CLI/手机访问 API 的令牌（`X-API-Token` 头），留空=不校验 |
| `DEVICE_TOKEN` | 执行器注册令牌，留空=不校验 |
| `DATABASE_URL` | 留空用 `data/jarvis.db`；也可填 `postgresql+asyncpg://...` |
| `ALLOWED_ROOTS` | 执行器允许操作的目录（逗号分隔），留空=用户主目录 |
| `SHELL_ALLOWLIST` | `shell.run` 允许的命令首词（逗号分隔） |
| `TASK_TIMEOUT_SECONDS` | 单步执行超时，默认 120 |
| `STEP_MAX_RETRIES` | 单步超时/传输失败的重试次数，默认 1 |
| `EXECUTOR_IDEMPOTENCY_DB` | 执行器幂等结果落盘路径，默认 `data/executor_idempotency.db` |
| `APP_ENV` | `development` / `production`；production 打开启动硬校验（令牌、通知通道） |
| `CHECKPOINT_DB` | LangGraph 状态落盘路径，默认跟业务库同目录的 `langgraph_checkpoints.db` |
| `MAX_PLAN_STEPS` | 方案最多几步，默认 6 |
| `MEMORY_PROMPT_LIMIT` | 规划提示词里注入几条长期记忆，默认 20 |
| `CHAT_HISTORY_LIMIT` | 闲聊带多少条本会话历史，默认 10 |
| `MEMORY_AUTO_CAPTURE` | 是否自动提取事实写记忆，默认 true |
| `RETRIEVAL_ENABLED` / `RETRIEVAL_LIMIT` / `RETRIEVAL_SCAN_LIMIT` | 跨会话检索开关 / 注入条数 / 扫描窗口 |
| `NOTIFY_CHANNEL` / `NOTIFY_WEBHOOK_URL` / `NOTIFY_WEBHOOK_EXTRA` | 推送通道与 webhook 配置 |
| `NOTIFY_SUMMARY_CHARS` | 任务结束通知里「摘要 + 前 3 条要点」的最大字符数，默认 400 |
| `REMINDER_POLL_SECONDS` | 到期提醒轮询间隔，默认 15 |
| `ORCHESTRATOR_MODE` | `agents`（默认，调度中心）/ `local`（旧执行器链路） |
| `AGENT_MAX_PARALLEL` | 同时在跑的 Agent 子任务上限，默认 3 |
| `PLAN_MAX_SUBTASKS` | 单次规划最多拆几个子任务，默认 8 |
| `AGENT_TIMEOUT_SECONDS` | Agent 单次运行默认超时，默认 900 |
| `AGENT_ALLOWED_BINARIES` | 允许拉起的可执行文件白名单，默认 `claude,codex,hermes` |
| `AGENT_CONFIG_PATH` | 云端 Agent 注册表配置，默认 `config/agents.yaml`（只写「在哪台机器」） |
| `AGENT_CONFIG_LOCAL_PATH` | 本机 Agent 配置（真正的命令），默认 `config/agents.local.yaml`，只有执行器读 |
| `HEALTH_CHECK_INTERVAL_SECONDS` | Agent 健康巡检间隔，默认 60；0 = 关闭 |
| `INSTANCE_LOCK_ENABLED` | 多副本选主开关，默认 true；重启后只有主副本跑提醒轮询/健康巡检/启动对账 |
| `INSTANCE_ID` | 实例标识（写进租约的 holder），默认 `hostname:pid`；容器里建议显式配置 |
| `INSTANCE_LOCK_TTL_SECONDS` / `INSTANCE_HEARTBEAT_SECONDS` | 租约时长（默认 90s）/ 心跳间隔（默认 20s，内部压到 TTL 的 1/3 以内） |
| `HOST_TIMEOUT_SLACK_SECONDS` | 云端看门狗比 Host 自身超时多等几秒，默认 10 |
| `CANCEL_ACK_TIMEOUT_SECONDS` | 下发 `agent.cancel` 后等回执的秒数，默认 15（超时则禁止重试） |
| `EVENT_RETENTION_DAYS` | 进度事件保留天数，默认 7；0 = 不清理（审计行始终保留） |
| `AGENT_ALLOWED_HOSTS` | HTTP Agent 允许访问的主机白名单，留空=只允许本机 |

## 代码地图

```
src/agent/
├── config/settings.py        # 唯一的环境变量入口（pydantic-settings）
├── core/                     # 日志、ID/哈希/JSON 提取等小工具
├── db/                       # SQLAlchemy 异步 ORM + 会话（SQLite/PostgreSQL 通吃）
├── schemas/
│   ├── enums.py              # 状态机（迁移表）、意图、风险、消息类型
│   ├── task.py               # 方案 / 任务 / 审批的数据结构
│   └── messages.py           # 云端 ↔ 执行器 WebSocket 协议
├── workflow/
│   ├── prompts.py            # 全部提示词（意图 / 规划 / 汇报）
│   ├── nodes.py              # plan / approval_gate / finalize / chat 节点
│   ├── graph.py              # 两张图：planning_graph、chat_graph
│   ├── intent.py             # 意图分类（模型失败时退化为关键词）
│   └── report.py             # 汇报生成（模型失败时用模板兜底）
├── services/
│   ├── task_service.py       # 任务/步骤/审批/证据/记忆/提醒的数据库操作 + 启动对账
│   ├── registry.py           # 在线设备表 + 结果等待器（Future）
│   ├── dispatcher.py         # 授权校验 → 逐步下发 → 超时重试 → 验证 → 汇报 → 推送
│   ├── verifier.py           # 按能力的规则验证（退出码 + 内容）
│   ├── retrieval.py          # 跨会话检索（中文 2-gram 关键词打分）
│   ├── notifier.py           # 主动推送：任务完成 / 提醒到期（macos / webhook / log）
│   └── reminder_scheduler.py # 到期提醒轮询器（15s 一次，进程内协程）
├── api/                      # FastAPI：chat / tasks / approvals / devices / memories / reminders / ws
├── executor/                 # 能力、沙箱、幂等落盘、WebSocket 客户端、命令行入口
└── cli/main.py               # Typer + Rich 终端客户端
```

## API 一览

| 方法 | 路径 | 作用 |
|---|---|---|
| POST | `/api/chat` | 一句话 → 闲聊回复 / 任务方案 |
| GET/POST | `/api/conversations` | 会话列表 / 新建会话 |
| GET | `/api/conversations/{id}/messages` | 会话历史消息 |
| GET | `/api/tasks/recent` | 最近任务 |
| GET | `/api/tasks/{id}` | 任务详情（方案 + 步骤 + 汇报） |
| GET | `/api/tasks/{id}/logs` | 执行日志 |
| GET | `/api/tasks/{id}/evidence` | 执行证据 |
| POST | `/api/tasks/{id}/approve` | 批准并执行 |
| POST | `/api/tasks/{id}/reject` | 拒绝 |
| POST | `/api/tasks/{id}/cancel` | 取消 |
| GET | `/api/devices` | 设备与能力 |
| GET/POST | `/api/memories` | 长期记忆列表 / 写入（同 key 覆盖） |
| DELETE | `/api/memories/{key}` | 删除一条记忆 |
| GET | `/api/search?q=` | 跨会话检索历史消息（按相关度排序） |
| GET/POST | `/api/reminders` | 提醒列表 / 新建（`due_in_minutes` 或 `due_at`） |
| DELETE | `/api/reminders/{id}` | 取消未推送的提醒 |
| WS | `/ws/executor` | 执行器长连接网关 |

多 Agent 调度接口（`/api/agents/*`、`/api/tasks/{id}/subtasks|runs|report|events`）
见上方「多 Agent 调度中心」章节。

## WebSocket 协议

下行（云端 → 执行器）：

```json
{
  "message_id": "msg_1a2b",
  "type": "task.execute",
  "timestamp": "2026-11-30T23:00:00+08:00",
  "device_id": "mac_xxx",
  "task_id": "task_xxx",
  "payload": {
    "approval_id": "appr_xxx",
    "plan_hash": "a1b2…",
    "idempotency_key": "task_xxx:1:planhash",
    "seq": 1,
    "capability": "system.info",
    "parameters": {},
    "timeout_seconds": 120
  }
}
```

上行：`task.result`（结果 + 证据）、`task.log`、`task.progress`、`task.error`、`device.heartbeat`。

执行器对 `idempotency_key` 做去重缓存：云端超时重发时直接回旧结果，**不会重复动手**。

## 测试

```bash
uv run pytest -q            # 321 个测试通过（1 个 PG 专项需 XIAOXIAO_PG_URL），全部本地、不花钱
uv run pytest -q tests/integration_tests/test_full_loop.py   # 完整闭环

# 真实 Agent 冒烟（会真花钱、要联网，默认跳过）
XIAOXIAO_REAL_AGENT=1 uv run pytest -q tests/integration_tests/test_real_agent_smoke.py
```

- 单元测试：状态机、方案校验、协议校验、沙箱、验证器、本机能力（真跑只读命令）；
  权限三层取交 / 并发名额原子抢占 / 事件回放与清理 / 健康探测 / 孤儿运行清理。
- 集成测试：用假模型 + 假执行器走完整 HTTP 链路（提需求 → 批准 → 执行 → 验证 → 汇报），
  含「未批准绝不下发」「重复批准 409」「指纹不匹配 409」「绕过 API 直接下发失败」等反例；
  另有真 uvicorn + 真 WebSocket + 真子进程的端到端用例（`test_real_server_e2e.py`）。
- 真机脚本（不在 pytest 里，手动跑）：`~/.hermes/cache/scratch/e2e_batch1.py`（正常/超时取消/真 CLI）、
  `e2e_batch2.py`（能力降级审批 / 并发名额 / 云端重启后清理孤儿进程）。

## 已完成 / 未做

已完成：

- **阶段 0～6**（工程基础、云端大脑、任务规划、本地执行器、安全与调度、结果验证与记忆、CLI）。
- **安全整改**（2026-12-01）：沙箱硬禁解释器/提权/写盘/网络、参数级黑名单、路径全覆盖、
  能力参数类型校验、规划阶段命令预检。
- **可靠性整改**：幂等结果落盘、掉线即时失败、单步重试（复用幂等键）、启动对账。
- **长期记忆**：`/api/memories` + CLI + 注入规划提示词 + 「批准后才落库」的模型提议。
- **提醒与主动推送**：`/api/reminders` + 后台轮询器 + macOS/webhook 通道 + 任务完成通知。
- **跨会话检索**：闲聊自动检索其他会话片段注入提示词；`/api/search` + `xiaoxiao search` + `/search`。
- **生产部署产物**：`Dockerfile`、`docker-compose.yml`（含可选 PostgreSQL）、
  `alembic` 迁移（初始版本已生成并在空库上验证）、`deploy/nginx-xiaoxiao.conf`（HTTPS+WSS）、
  `deploy/xiaoxiao.service`（systemd 加固单元）、`deploy/README.md`（上线清单）。
- **多 Agent 调度中心（B1～B6）**：Agent 注册中心、统一适配器 + Agent Host、子任务 DAG 调度、
  监控与汇总、安全与可靠性、CLI/通知/手机就绪检查。手机端九个接口由契约测试锁定。

- **手机端（Flutter / Android）**：`apps/mobile`，包名 `com.xiaoxiao.app`。四页（对话 / 任务 / Agent / 更多），
  方案原地审批 + SSE 进度、子任务与运行记录、汇总报告、记忆 / 提醒 / 搜索、后台推送。
  推送不用厂商通道：Android 前台服务挂 `GET /api/events`（全局事件流）→ 本地通知。
  构建见 `apps/mobile/README.md`，一条命令 `./build.sh`（内含国内镜像与 SDK 路径）。

未做 / 已知限制：

- **手机端依赖 App 活着**：推送是「前台服务 + SSE」，没有接华为 Push Kit / FCM（前者要开发者账号并绑定签名，
  后者在国内收不到）。App 被彻底杀掉、或用户手动停掉后台服务，就没有推送；断线期间的事件不补发。
- **镜像未在本机构建验证**：这台 Mac 没装 Docker，`docker build` 与 `docker compose up`
  需要在目标服务器上跑一次才能真正算「验过」。迁移脚本、YAML 结构、启动路径已本地验证。
- **多副本**：已由 `instance_locks` 租约选主（DB 级 lease，心跳续约、过期可抢占），
  调度器与提醒轮询器只在主副本运行；两副本共享同一个数据库即可，`/health` 里的
  `leader` 字段能看出当前谁是主。**还没做到的**：调度/PG 侧的连接池按副本数配置、
  nginx 侧的健康检查摘流（滚动重启期间那几秒仍有请求失败，只是不会重复派发）。
  两条已知边界：① 租约比较用进程本地时钟比 `expires_at`，跨机必须开 NTP，时钟偏差 = 租约偏差，
  偏到 TTL 以上就会出现双主；② 从位靠 `INSTANCE_HEARTBEAT_SECONDS`（默认 20s）轮询，
  主进程被 `kill -9` 到接管之间有最长约 20s 的提醒/巡检空窗期（滚动重启可用主动让位避免）。
- 长期记忆是最朴素的 key-value，没有向量检索（服务器内存小，关键词检索足够）。
- 跨会话检索是关键词打分，不做语义相似度；措辞完全不同（「仓库」vs「代码目录」）可能搜不到。

## 排障

| 现象 | 原因 / 处理 |
|---|---|
| `chat` 回「现在没有在线的本地执行器」 | 执行器没连上：`xiaoxiao-executor`，再 `xiaoxiao devices` 确认 |
| 规划失败 502 | 模型返回的不是合法 JSON：看服务端日志，`ask_json` 会自动带错重试 2 次 |
| `database is locked` | 已开 WAL + 30s busy_timeout；仍出现说明有长事务，检查是否有手写的 session 未关闭 |
| 下发超时 | 执行器卡在某个能力上；单步超时由 `TASK_TIMEOUT_SECONDS` 控制 |
| 令牌 401 | `.env` 里 `API_TOKEN` 与 CLI 使用的值不一致（CLI 自动读 `.env`） |
| 命令被沙箱拒绝 | 正常。解释器/提权/写盘/网络类永久硬禁；`find -delete`、`sed -i`、`--output` 也在黑名单。看 `policy_text()` 或 README 的沙箱小节 |
| 任务一直 `running` | 现在启动时会自动对账收尾；若仍在跑，说明调度协程还活着，`xiaoxiao logs task_xxx` 看卡在哪一步 |
| 收不到通知 | `NOTIFY_CHANNEL`：远程服务器用 `macos` 不会有通知栏，改 `webhook`；`log` 通道永远不报错但只写日志 |
| `alembic upgrade` 报 table already exists | 老库是 `create_all` 建的、没有版本表。两种做法：① 空库直接 upgrade；② 老库先 `alembic stamp head` 再升级 |
| 502 且日志正常 | CLI 的 httpx 被系统代理劫走：已设 `trust_env=False`；自写 curl 记得 `--noproxy '*'` |

## 部署

生产部署（Docker Compose 或 systemd + nginx TLS/WSS）见 **[deploy/README.md](deploy/README.md)**，
里面含上线检查清单与回滚步骤。
