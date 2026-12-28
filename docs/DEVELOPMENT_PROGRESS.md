# myAgent 连续开发进度（无人值守）

> **当前状态快照（2026-12-28，优先于下方历史记录）**
> 当前 Console 集成分支：`feat/myagent-0.1v-console-20261228`
> 当前 HEAD：`ee99e740cc3dda12d5ab114b13dd2d82fc534f6c`
> 当前阶段：0.1v Console 任务审批与 SSE 实时刷新收尾完成；尚未合并到 `main`。
>
> ## 最近完成
> - PR #55：子任务审批并发竞态修复，已合并并通过 Hermes 独立验证（PASS WITH OBSERVATIONS）。
> - PR #56：dependency-blocked 子任务审批闸门修复，已合并；Hermes 第二轮 PASS。
> - PR #58：Console SSE 实时刷新已 squash merge，合并提交 `ee99e740cc3dda12d5ab114b13dd2d82fc534f6c`。
> - PR #58 产品代码验证 SHA：`56f6e8dc20de938f4b195b0deba2e749d22cb00d`；Hermes 第二轮 PASS WITH OBSERVATIONS；506 passed、3 skipped，ruff/mypy 通过；PR 最新 HEAD 对应 CI 全绿。
> - Issue #50（子任务级审批）和 Issue #51（SSE 实时刷新）已按验收证据更新并关闭。
>
> ## 当前未完成事项 / 下一步
> 1. P6 主集成栈依赖顺序已核对为：#9 → #11 → #12 → #14 → #15 → #16 → #22 → #23 → #24 → #25 → #33 → #42 → #44 → #48。#10 是从 #9 分出的执行器重启恢复支线；#45 → #46 是独立高风险审批栈，已由 #48 集成。
> 2. 当前关键集成 PR 是 #48（head `1b75e88d`，base PR #44 head `6176e664`）。Ubuntu Python 3.11/3.12 与 Mobile checks 已通过；macOS 进程组恢复 job 首轮被取消，已重新排队，尚未完成。不得据此标记 CI 全绿或合并。
> 3. PR #44 当前 head `6176e664` 的 CI 已通过；PR #42、#33、#25、#24、#23、#16、#15、#14、#12、#11、#9 对应已查到的 CI 均通过。注意 PR 描述中的部分验证文字过期，应以当前 head SHA 对应的实际 workflow run 为准。
> 4. PR #10 的 macOS process lifecycle job 记录为 cancelled（不是测试失败）；#48 的 macOS 集成检查应作为当前集成栈的主要复验门禁。
> 5. PR #47 是 main 与 Control Plane 的差异审计，当前 mergeable=false，不可合并；先完成人工差异分类与基线确认。
> 6. 下一步：等待 #48 macOS job 完成并检查日志；之后由 Hermes 对 #48 最新精确 HEAD 做独立验证，覆盖 P6 取消确认、执行器重启恢复、结果持久化/ACK、审批闸门与真实 macOS 进程组行为。Hermes 演示写入只能发生在 MyAgent 仓库外新建的独立测试目录，严禁改仓库文件。
> 7. 不连接生产环境、不使用真实用户凭据。真实 Claude/Codex 付费模型端到端调用需用户在场并明确授权消耗额度；未授权前不执行，也不把模拟测试描述为真实模型验证。
> 8. 本分支尚未合并到 `main`；任何向 main 的合并仍需单独审查和授权。
>
> > 下方内容是 2026-12-09 起的历史连续开发记录，其中原分支名、测试数字和恢复指引反映当时状态，不代表当前分支快照。继续工作时以本节为准，并在每次阶段交付后更新本节「当前未完成事项 / 下一步」。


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
| 8 | 自我维护与自我迭代 | ✅ 已实现并通过测试 |

> 当前状态：八阶段全部落地，`458 passed / 3 skipped / 1 failed`（唯一失败是沙箱禁 `ps` 的环境问题）。
> ruff 干净、mypy 0 error、Alembic 全新库升级 + 回滚 + 再升级均通过、真实 uvicorn 启动后接口实测通过。
> 未合并到 `main`，等人工审核（用户规则第 1 条）。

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

## 阶段 8 · 自我维护（已提交 7dec3ac + 2e1bb9d）
- maintenance_plans 表 + 迁移 `f6a7b8c9d0e1`（只加表，可回滚）。
- 只读体检：规模/待办标记/大文件/git 快照；真实门禁子进程（ruff/mypy/pytest，
  无 shell、限时、尾部保留）；提案生成（动作清单 + 风险 + 步骤）；Markdown 报告。
- 安全边界：不改代码、不合并、不发布；建分支要 `MAINTENANCE_ALLOW_BRANCH` 显式打开，
  且只跑 `git branch`（不切工作区），分支名走白名单正则。
- 状态护栏：只有 proposed 能批准/驳回，终态不被静默改写。
- API：`/api/maintenance/scan`、`/gates`、`/plans`（POST/GET）、`/plans/{id}`、
  `approve`、`reject`；控制中心新增「自维护」面板。
- 真实运行暴露并修复的两个缺陷（2e1bb9d）：
  - 扫描把 `.worktrees/` 整套副本算进规模（1274 py / 26 万行 → 修正后 187 py / 3.9 万行）；
  - 门禁继承服务运行期配置（`ALLOWED_ROOTS`），同一仓库在服务里 3 failed、终端 1 failed；
    改为 `gate_env()` 剥离服务配置后与基线一致。
- 测试 13 passed（12 单元含真实 git 分支 + 1 集成）。

## 真实环境验证（本次实际执行过，非推断）
- `alembic upgrade head` 全新 SQLite：12 个迁移全部依次成功。
- `alembic downgrade d4e5f6a7b8c9` 再 `upgrade head`：阶段 5/8 新表被干净删除后重建，
  阶段 3 设备扩展列保留 → 回滚可用、未破坏旧结构。
- 真实 uvicorn 启动（临时库、`API_TOKEN=boot_token`）：`/health` 200 且 leader=true；
  `/api/overview` 返回完整快照（4 Agent、4 工具）；`/admin` 200（28.7 KB 页面）。
- 真实自动化链路：建 interval 规则 → 手动触发 → `auto_run` completed 且真的创建了
  `task_9d12390be1f54ab0`（pending）。
- 真实 webhook 验签：无签名 401、正确 HMAC-SHA256 签名 accepted（run completed）。
- 真实 `/api/maintenance/gates`：ruff/mypy 通过，pytest 仅基线 `ps` 一项失败。

## 未完成 / 需人工
- **真实付费模型调用未执行**：`claude` / `codex` 的端到端真实模型调用会消耗模型额度，
  无人值守期间按规则第 14 条不主动消耗；CLI 链路验证仍依赖 `tests/fakes/fake_agent.py`
  的真实子进程执行与仓库既有 `docs/orchestrator/REALCHAIN-REPORT.md` 记录。
- **未合并到 main**：按规则第 1 条保留在 `feat/control-plane-unattended-20261209`，等人工审核。
- 阶段 7 的手机端只保证 API 稳定，未做原生 App（用户已明确不做 App）。

## 恢复指引
1. `cd ~/myAgent && git branch --show-current` 确认在 `feat/control-plane-unattended-20261209`。
2. 跑门禁看当前红绿：`uv run pytest -q && uv run ruff check src/ tests/ migrations/ && uv run mypy --strict src/`。
3. 下一步可选：把 `apps/mobile/scripts/` 的 24 个 ruff 告警清理掉（工作区预存脏改动，本次未碰），
   或补 `claude`/`codex` 的真实付费调用验证（需人工在场、明确允许消耗额度）。
4. 若 `ps` 测试因沙箱失败，属环境限制，勿改测试断言。
