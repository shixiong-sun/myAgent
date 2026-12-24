# 无人值守改造 · 阶段一架构审计清单

> 基线：`feat/control-plane-unattended-20261209@433d40b`（九阶段成果已落地）
> 审计时间：2026-12-10
> 门禁基线：`510 passed / 1 failed / 3 skipped`（唯一失败 `test_process_list_real` 是沙箱禁止 `ps` 的环境问题，非代码缺陷）

## 1. 现状：两套执行模式共存

| 模式 | 入口 | 状态载体 | 调度核心 | 审批依赖 |
|---|---|---|---|---|
| `local`（兼容） | `chat._chat_core` → `planning_graph` → `dispatcher.dispatch_task` | `tasks` + `task_steps` | `dispatcher._run_step` / `_attempt_step` | `task_approvals` + `plan_hash` |
| `agents`（默认） | `chat._execute_with_agents` → `planner.plan_subtasks` → `dispatcher.dispatch_orchestrated` | `subtasks` + `agent_runs` | `dispatcher._orchestrate_loop` | `subtasks.requires_approval/approved_at` |

**结论**：执行管理已有两套相对独立但功能对齐的调度核心。不推倒重写，`local` 一行不动；新能力统一落在 `agents` 模式。

## 2. 已具备的能力（不要重复造）

- **状态机**：`schemas/enums.py::ALLOWED_TRANSITIONS` + `ensure_transition`，`TaskService.transition()` 统一入口。
- **DAG 依赖**：`services/scheduler.py` 纯函数（`plan_waves` / `ready_subtasks` / `blocked_subtasks` / `free_slots`），依赖成环有校验。
- **并发闸门**：Agent 名额是数据库级原子抢占（`claim_slot` 条件 UPDATE + `sync_active_runs` 自愈），跨进程有效。
- **选主租约**：`services/instance_lock.py` + `main.py::lifespan`（心跳续约 / 过期抢占 / fence），已接入。
- **重启恢复**：`TaskService.recover_interrupted()` + `sync_active_runs()`，已在 lifespan 调用。
- **事件持久化**：`services/event_store.py` + `TaskEventBus.publish`（无订阅者也落库）+ SSE 分页回放与水位去重。
- **结果验证**：`services/verifier.py`（local 步骤 `verify_plan` + P6 `verify_agent_result`）、`services/result_service.py::suspicious_output_reason`（agents 附加风险启发式）。
- **失败处理**：`dispatcher._should_retry`（超时/传输失败重试）、重新路由仅当无副作用、`max_retries` 预算。
- **日志与报告**：`execution_logs` 统一日志、`workflow/aggregator.py` 汇总报告、notifier 三通道。
- **Web/APP**：`src/agent/web/admin.html` 单文件控制台；`apps/mobile` Flutter（9 页面 + 620 测试）；契约测试锁字段。

## 3. 审计发现的问题清单（按阶段归属）

| # | 问题 | 证据 | 归属阶段 | 处置 |
|---|---|---|---|---|
| P1 | 正常任务仍停在 `awaiting_approval`，必须人工点击才执行 | `chat.py` 两处 `record_approval` 缺失、graph 审批 interrupt、`dispatcher._orchestrate_loop` 子任务级审批闸门 | 二 | 合并 `feat/auto-run-no-approval`（25 提交，零冲突），保留历史审批兼容 |
| P2 | Web 控制台有审批 Tab 与批准/驳回按钮 | `admin.html` 的 `data-tab="approvals"`、`decide()` | 二/六 | 移除正常任务审批入口，保留自维护计划审批（不同语义） |
| P3 | Flutter APP 有审批中心页面 | `features/approvals_page.dart` | 二/六 | 移除正常任务审批交互，保留历史查询 |
| P4 | 调度依赖进程内 `asyncio.create_task`（`spawn_orchestrated`） | `dispatcher.py:448-454` | 三 | 补 DB 持久化待执行队列 + 租约选主下的后台轮询，作为 `create_task` 之外的可靠兜底 |
| P5 | 长任务无「服务重启后自动重新入队」的显式扫描 | lifespan 只做 `recover_interrupted` 收尾，不重新 spawn | 三/七 | 在 leader 侧增加 `pending/approved` 任务扫描，重新 spawn |
| P6 | `verifier.py` 只覆盖 local 的 `task_steps`，agents 模式靠 `result_service` 假成功判定 | `verifier.py` 全文 + `result_service.py` | 五 | **已处理（P6 交付）**：新增 `verify_agent_result`，接入 `dispatcher._finalize_subtask`、结构化结果 `timeline[].verification` 与 aggregator `## 结果验证`；单测+真实本地服务集成+FakeAdapter 覆盖，详见 `docs/reports/AGENTS_RESULT_VERIFICATION_REPORT.md` |
| P7 | 两套调度核心的异常/日志口径不完全一致 | `dispatcher.dispatch_task` vs `dispatch_orchestrated` | 一/七 | 不强行合并代码，统一事件 kind 与失败终态口径，加测试锁定 |
| P8 | 工作目录配置 `ALLOWED_ROOTS` 仍是 `$HOME`（wiki A6 欠账） | wiki `myagent-phase3-8-acceptance` | 七 | 属配置决定，代码层已 fail-closed；报告如实记录，不擅自改配置 |
| P9 | 免审批分支持有最小权限测试，合并后必须保持 | auto-run 分支 `test_..._without_permission_escalation` | 二/七 | 合并后跑全量门禁，确认权限测试未被覆盖 |

## 4. 统一原则（阶段二至七的共同约束）

1. 不删旧链路：`local` 模式 `executor/` + `task_steps` + `dispatch_task()` 保持可用。
2. 状态只走状态机：禁止 service 里直接 `status=...` 绕过校验。
3. 免审批 ≠ 提权：`permission_ceiling`、能力降级、路径白名单、命令白名单、工作目录限制全部保留；审批记录仅作历史审计。
4. 用户主动取消始终有效：`POST /api/tasks/{id}/cancel` 取消所有运行中 run。
5. 所有外部 Agent 仍在 myAgent 的调度控制之下，不被 Agent 反向接管。
6. 每次提交门禁：`uv run pytest -q && uv run ruff check . && uv run mypy --strict src/`。

## 5. 工作区注意事项

- 当前工作区有**并行任务的未提交 Flutter UI 改动**（主题/组件/页面，最近修改时间 01:18），本轮改造**不触碰也不提交**这些文件；提交时用精确路径 `git add`，不用 `git add -A`。
- 完整备份在 `/tmp/myagent-backup/`（含 patch + untracked tar.gz）。
