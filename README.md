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

```mermaid
flowchart TB
    subgraph 客户端
        CLI["CLI<br/>Typer + Rich"]
        APP["手机 App<br/>(V1.1 预留)"]
    end

    subgraph 云端大脑["云端大脑 FastAPI :8765"]
        API["HTTP API<br/>chat / tasks / approvals / devices"]
        INTENT["意图分类"]
        PLAN["LangGraph 规划图<br/>plan → 审批闸门 → finalize"]
        SM["任务状态机<br/>纯 Python 校验"]
        SCHED["调度器<br/>授权校验 + 逐步下发"]
        VERIFY["验证器<br/>规则判定"]
        REPORT["汇报生成"]
        DB[("SQLite / PostgreSQL<br/>tasks · steps · approvals · evidence")]
    end

    subgraph Mac["Mac 本地执行器"]
        EXEC["Executor<br/>WebSocket 客户端"]
        CAP["能力<br/>system.info · disk.usage · process.list<br/>git.status · file.read · shell.run"]
        SBOX["沙箱<br/>目录白名单 + 命令白名单"]
    end

    CLI --> API
    APP --> API
    API --> INTENT --> PLAN
    API --> SM --> DB
    PLAN --> SM
    API -- 批准后触发 --> SCHED
    SCHED -- "task.execute（带 approval_id + plan_hash + 幂等键）" --> EXEC
    EXEC --> SBOX --> CAP
    CAP -- "task.result + 证据" --> SCHED
    SCHED --> VERIFY --> REPORT --> DB
```

**分工边界（改代码前必须认同）**

- LangGraph 节点只「思考」：调模型、产方案、算风险，**不写库、不发消息**。
- `services/` 只「执行」：状态迁移、授权校验、下发、验证、汇报。
- `executor/` 只「动手」：能力实现 + 沙箱，永远不主动连云端以外的地址。
- 模型永远不能改任务状态、不能给方案签字。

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
   路径必须在 `ALLOWED_ROOTS` 内；`shell.run` 只允许白名单首词，
   禁止 `; | & > < \` $()` 等拼接字符，命令超时强制中断。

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
```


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
| `MAX_PLAN_STEPS` | 方案最多几步，默认 6 |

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
│   ├── task_service.py       # 任务/步骤/审批/证据/设备/记忆的数据库操作
│   ├── registry.py           # 在线设备表 + 结果等待器（Future）
│   ├── dispatcher.py         # 授权校验 → 逐步下发 → 验证 → 汇报
│   └── verifier.py           # 按能力的规则验证（退出码 + 内容）
├── api/                      # FastAPI：chat / tasks / approvals / devices / ws
├── executor/                 # 能力、沙箱、WebSocket 客户端、命令行入口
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
| WS | `/ws/executor` | 执行器长连接网关 |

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
uv run pytest -q            # 61 个测试，全部本地、不花钱
uv run pytest -q tests/integration_tests/test_full_loop.py   # 完整闭环
```

- 单元测试：状态机、方案校验、协议校验、沙箱、验证器、本机能力（真跑只读命令）。
- 集成测试：用假模型 + 假执行器走完整 HTTP 链路（提需求 → 批准 → 执行 → 验证 → 汇报），
  含「未批准绝不下发」「重复批准 409」「指纹不匹配 409」「绕过 API 直接下发失败」等反例。

## 已完成 / 未做

已完成：阶段 0～6（工程基础、云端大脑、任务规划、本地执行器、安全与调度、结果验证与记忆、CLI）。

未做：

- **阶段 7 手机 App（Flutter）**：本机 Android SDK / Flutter 已删除，需先重装工具链；
  API 已按客户端无关设计，App 直接对接上表接口即可。（2026-12-01：用户决定暂不重装，本阶段搁置）
- PostgreSQL 迁移脚本（Alembic）、Docker Compose 部署、HTTPS/WSS 反向代理（阶段 8）。
- 长期记忆只做了最朴素的 key-value 落地（`memories` 表 + `TaskService.set_memory`），
  还没有接进规划提示词。

## 排障

| 现象 | 原因 / 处理 |
|---|---|
| `chat` 回「现在没有在线的本地执行器」 | 执行器没连上：`xiaoxiao-executor`，再 `xiaoxiao devices` 确认 |
| 规划失败 502 | 模型返回的不是合法 JSON：看服务端日志，`ask_json` 会自动带错重试 2 次 |
| `database is locked` | 已开 WAL + 30s busy_timeout；仍出现说明有长事务，检查是否有手写的 session 未关闭 |
| 下发超时 | 执行器卡在某个能力上；单步超时由 `TASK_TIMEOUT_SECONDS` 控制 |
| 令牌 401 | `.env` 里 `API_TOKEN` 与 CLI 使用的值不一致（CLI 自动读 `.env`） |
