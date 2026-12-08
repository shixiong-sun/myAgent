# myAgent 连续开发进度（无人值守）

> 本文件是运行中断后恢复的唯一入口。每次改动后更新「下一步」。
> 分支：`feat/control-plane-unattended-20261209`　起始基线：`main@046bcf0`
> 门禁：`uv run pytest -q && uv run ruff check . && uv run mypy --strict src/`

## 基线审查（2026-12-09）

- 项目规模：约 100 个源文件、40+ 测试文件，FastAPI + LangGraph + SQLAlchemy。
- 原 B1–B6（契约 `docs/orchestrator/ARCHITECTURE.md`）全部已实现并有测试。
- 基线测试：`368 passed, 1 failed, 3 skipped`（32s）。
  - 唯一失败 `test_process_list_real`：`[Errno 1] Operation not permitted: 'ps'`，沙箱禁止进程列举，**环境问题**，非代码缺陷。
- REALCHAIN 五个缺陷真实状态：
  - B1 Planner 能力误判：**未修**（`planner.py` 只有 general_task→窄能力单向归一，缺反向 demote）。
  - B2 假成功：**已修**（HEAD `046bcf0`，`result_service.suspicious_output_reason`）。
  - A1 stderr 撑爆 meta：**未修**（`cli.py` stderr 全量进 meta）。
  - A2 Codex 多段截断：**未修**（`codex.py::_last_paragraph` 丢前半段）。
  - B3 Claude 全局配置污染：**未修**（无 `--model`、无配置隔离）。

## 八阶段总览

| 阶段 | 目标 | 状态 |
|---|---|---|
| 1 | 调度内核与任务可靠性 | ✅ 已实现并通过测试（7934281） |
| 2 | Agent Runtime（Session / Workspace Manager） | ✅ 已实现并通过测试 |
| 3 | 多设备执行环境管理 | ✅ 已实现并通过测试 |
| 4 | 记忆系统 | ✅ 已实现并通过测试 |
| 5 | 主动自动化与事件驱动 | ✅ 已实现并通过测试 |
| 6 | 统一工具中心 | ✅ 已实现并通过测试 |
| 7 | 统一交互控制中心 | ✅ 已实现并通过测试 |
| 8 | 自我维护与自我迭代 | 🔄 进行中 |

## 阶段 1 · 调度内核（已提交 7934281）
- B1 Planner 反向降级：窄能力无文本证据 → 打回 general_task；提示词同步收紧。
- A1 stderr 独立上限 8KB 保留尾部 + `stderr_truncated/stderr_total_chars` 审计元数据。
- A2 Codex 输出保留完整 stdout，末段摘要进 `meta.conclusion`（`meta.result` 兼容保留）。
- B3 Claude 显式 `--model`、`CLAUDE_CONFIG_DIR` 隔离、模型回落判定失败并报错。
- 测试 +14；门禁 382 passed。

## 阶段 2 · Agent Runtime（已提交）
- 完成：agent_sessions/session_events/workspaces/workspace_changes 四表 + Alembic 迁移 `b2c3d4e5f6a7`；
  SessionManager（创建/上下文/暂停/恢复/中断/人工接管/历史，状态机校验）；
  WorkspaceManager（项目工作区 + 真实 git worktree 创建/回收 + git status 变更追踪）。
- API：`/api/sessions/*`（含 `/pause /resume /interrupt /end /handoff /takeback /context /history`）、
  `/api/workspaces/*`（含 `/worktree /release /track`），均带令牌鉴权。
- 测试：12 passed（9 单元 + 3 集成，worktree 用真实 git 命令）。
  - 修复：`list` 方法名遮蔽内置类型导致 mypy valid-type error → 改名 `list_sessions/list_workspaces`。
- 门禁：394 passed / 3 skipped / 1 failed（沙箱禁 ps，环境）；ruff 干净；mypy 0 error。

## 阶段 3 · 统一设备管理（已提交）
- Device 表扩展 5 列（system_info/agent_ids/permission_ceiling/supports_workspaces/active_runs），
  Alembic 迁移 `c3d4e5f6a7b8` + SQLite 兜底补列。
- DeviceManager：DB 资料 + 在线连接 + 能力 + Agent 列表 + 工作区 的统一视图；
  权限取交（设备 ceiling）；任务→设备追踪（经 Agent.config.device_id，避开 PG 专有 JSON 查询）。
- API：`GET /api/devices/{id}`、`GET /api/devices/{id}/tasks`。
- 测试 8 passed（4 单元 + 4 集成）。

## 阶段 4 · 记忆系统（已提交）
- memories 表扩展 source/confidence/expires_at/last_confirmed_at，迁移 `d4e5f6a7b8c9`。
- MemoryManager：带来源写入、敏感信息拒绝、置信度只升不降、recall 过滤过期、
  用户确认、遗忘单条/过期清理、项目记忆聚合、作用域列举。
- API：`POST /api/memories` 支持 source/confidence/ttl；新增 `/detail` `/scopes`
  `/confirm` `/forget-expired`。
- 测试 11 passed（6 单元 + 5 集成）。

## 阶段 5 · 主动自动化（已提交）
- automations / automation_runs 两表，迁移 `e5f6a7b8c9d0`。
- AutomationManager：规则 CRUD、HMAC-SHA256 验签（GitHub 同款）、事件过滤、
  周期到期、create_task 幂等触发、notify、失败重规划建议（`auto_execute` 恒 False）。
- AutomationScheduler：主副本轮询，接入 lifespan 租约。
- API：`/api/automations/*`、`/api/webhooks/{name}`（入站验签）、`/replan/{task_id}`。
- 测试 13 passed（6 单元 + 7 集成）。

## 阶段 6 · 统一工具中心（已提交）
- 新增 `agent.tools` 子包：ToolSpec / ToolContext / ToolResult / ToolRegistry。
- 内置工具：http_request（trust_env=False + 主机白名单）、shell_command（复用沙箱
  check_command，无 shell）、file_read / file_write（复用 resolve_path 沙箱）。
- 统一：注册、参数校验、写/命令权限、异常收敛、环形调用日志 + 外部回调钩子。
- API：`GET /api/tools`、`POST /api/tools/invoke`、`GET /api/tools/logs`。
- 测试 21 passed（18 单元：真实文件 IO / 真子进程 / 真本机 HTTP 服务 + 3 集成）。

## 阶段 7 · 统一交互控制中心（已提交）
- `GET /api/overview`：任务状态/待审批/Agent/设备/自动化/记忆/工具/事件一次快照。
- `GET /admin`：单文件自包含 Web 控制台（无构建无 npm），九个面板，审批/启停/
  触发/遗忘可操作，令牌存 localStorage。
- CLI：`xiaoxiao overview` 终端看同一份聚合口径。
- 设备在线口径统一取进程内连接，不用库里可能过期的 status。
- 测试 9 passed（6 单元 + 3 集成）。

## 阶段 8 · 自我维护（进行中）
- 计划：代码自检服务（仓库结构/测试/门禁只读扫描）+ 自维护任务提案（建在独立分支、
  需人工审核，永不自动合并/发布）。
- 下一步：`services/self_maintenance.py` + `/api/maintenance/*` + 测试。

## 恢复指引
1. `cd ~/myAgent && git branch --show-current` 确认在 `feat/control-plane-unattended-20261209`。
2. 跑门禁看当前红绿。
3. 从上表第一个未勾选的「待办」继续。
4. 若 `ps` 测试因沙箱失败，属环境限制，勿改测试断言。
