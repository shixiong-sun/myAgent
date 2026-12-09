# 无人值守调度中心改造 · 最终报告

> 分支：`feat/control-plane-unattended-20261209`
> 基线：`433d40b`（九阶段成果 + P0/P1 修复）
> 完成时间：2026-12-10
> 门禁：`543 passed / 1 failed / 3 skipped`（唯一失败 `test_process_list_real` 是沙箱禁 `ps` 的环境限制，非代码缺陷）；`ruff check src/ tests/ migrations/` 干净；`mypy --strict src/` 0 error

---

## 1. 原始架构问题

审计对象覆盖 `dispatcher.py` / `chat.py` / `task_service.py` / `automation_manager.py` / `registry.py` / `workflow/` / `agents/adapters/` / Web / APP / 数据库 / 全部测试。发现的核心问题：

| # | 问题 | 影响 |
|---|---|---|
| P1 | 正常任务停在 `awaiting_approval`，必须人工点击才执行 | 与「无人值守」目标直接冲突 |
| P2 | Web 控制台有审批 Tab 与批准/驳回按钮 | 用户被迫介入 |
| P3 | Flutter APP 有审批中心页面与批准按钮 | 同上 |
| P4 | 调度依赖进程内 `asyncio.create_task` | 进程一死任务永久卡住，无持久化兜底 |
| P5 | 重启只做 `recover_interrupted` 收尾，不重新入队；`approved` 任务甚至被判 failed | 重启后任务不会继续，甚至误判 |
| P6 | agents 模式验证未校验退出码 | 退出码非 0 却记为 completed 会漏判 |
| P7 | 无任务级租约/心跳/重试预算 | 多副本可能重复执行，失败可能无限重试 |
| P8 | 缺少「手动重跑失败任务」接口 | Web/APP 无法恢复失败任务 |
| P9 | 日志非结构化，无请求上下文 | 排障只能人肉 grep |

---

## 2. 最终架构

```
用户
  ↓
Web / Flutter APP
  ↓
API 接入层（FastAPI）
  ↓
任务理解与规划（workflow/planner.py，子任务 DAG）
  ↓
任务持久化（tasks / subtasks / agent_runs，Alembic 迁移）
  ↓
统一调度中心（services/dispatcher.py，approved→running 原子抢占）
  ↓
Agent 注册中心（registry.pick：能力匹配 + 并发名额原子抢占）
  ↓
Agent 适配器（claude_code / codex / hermes / host / executor_capability）
  ↓
执行结果收集（agent_runs + execution_logs + SSE 事件）
  ↓
独立验证（result_service：退出码 + 假成功判定 + verification 段）
  ↓
失败分析与自动恢复（指数退避 / Agent 切换 / 任务级预算）
  ↓
任务完成报告（workflow/aggregator.py）
  ↓
Web / APP 实时展示（SSE 回放 + 水位去重）

旁路（主副本专用，lifespan 租约控制）：
  任务恢复轮询器 task_reconciler —— 扫描 approved/僵尸 running 任务重新入队
```

**关键约束保持不变**：`local` 旧链路（executor + task_steps + `dispatch_task`）一行未动；状态只走状态机；`permission_ceiling` 与能力降级仍是硬边界。

---

## 3. 八个阶段完成情况

| 阶段 | 状态 | 关键产物 |
|---|---|---|
| 1 全面审计与架构统一 | ✅ 完成 | `docs/orchestrator/UNATTENDED-AUDIT.md`（P1–P9 问题清单 + 统一原则） |
| 2 全局取消人工审批 | ✅ 完成 | 合并 25 提交免审批分支；Web/APP 移除批准交互；保留权限边界 |
| 3 真正实现无人值守调度 | ✅ 完成 | 新增 `services/task_reconciler.py`；任务租约 + 心跳；持久化恢复 |
| 4 失败自动恢复与重新规划 | ✅ 完成 | 指数退避、重试审计、任务级预算、运行时长上限 |
| 5 结果验证与质量控制 | ✅ 完成 | 退出码硬证据、独立 verification 段、取消态区分 |
| 6 Web 与 APP 全面同步 | ✅ 完成 | 新增 `POST /api/tasks/{id}/retry`；Web/APP 重跑按钮 |
| 7 稳定性安全与性能 | ✅ 完成 | 结构化日志 + 上下文；`/health.scheduler` 指标 |
| 8 完整测试与最终交付 | ✅ 完成 | 8 场景 E2E；修复并发建用户竞态；本报告 |

---

## 4. 核心代码改动

### 4.1 免审批（阶段 2）
- `services/task_service.py`：`save_plan`/`store_subtasks` 不再推进到 `awaiting_approval`；`record_approval` 允许从 `planning` 自动批准。
- `services/dispatcher.py`：移除 `_orchestrate_loop` 的子任务级审批闸门；`derive_permissions` 明确审批不参与授权。
- `api/routes/chat.py`：规划后自动 `record_approval` + `spawn`/`spawn_orchestrated`。
- `workflow/graph.py`：规划图去掉 `interrupt` 节点，`plan → finalize` 直通。
- `workflow/prompts.py`：提示词要求子任务 `requires_approval` 恒为 false。

### 4.2 无人值守调度（阶段 3）
- 新增 `services/task_reconciler.py`：
  - 扫描 `approved` 未派发任务 → 抢租约后 `spawn_orchestrated`；
  - 扫描 `running` 但心跳陈旧/租约过期任务 → `requeue_interrupted`（收尾遗留 run、重置未完成子任务、保留已完成）；
  - 心跳新鲜 / 他副本租约 / 终态 → 跳过。
- `services/task_service.py`：新增 `requeue_interrupted`、`heartbeat`、`reset_for_retry`。
- `services/dispatcher.py`：抢占后与每轮循环刷新心跳 + 续租。
- `schemas/enums.py`：新增受限重入白名单 `TASK_REENTRY_TRANSITIONS` / `SUBTASK_REENTRY_TRANSITIONS`，不破坏终态护栏。
- `api/main.py`：reconciler 接入 leader 生命周期（on_elected 启动、on_lost 停止、退出清理）。

### 4.3 失败恢复（阶段 4）
- 重试前指数退避 `min(base*2^(n-1), cap)`。
- `_record_retry`：写 `execution_logs(kind=agent_run)` + 推 `subtask_retry` 事件，记录切换与退避。
- `_task_retry_budget_available`：`retry_count` 原子自增，到 `task_max_retries` 停止。
- `_exceeded_task_runtime`：超过 `task_max_runtime_seconds` 终止。

### 4.4 结果验证（阶段 5）
- `suspicious_output_reason` 新增 `exit_code` 判据（最高置信，放最前）。
- 结构化结果新增 `verification` 段：`verified` / `unverified`（带原因）/ `passed` / `summary`。
- 终态区分：无有效完成且存在 `cancelled` → `CANCELLED`。

### 4.5 Web/APP（阶段 6）
- 新增 `POST /api/tasks/{id}/retry`：重置失败/超时/阻塞子任务为 pending，保留 completed，预算归零。
- `admin.html`：审批页降级为只读「历史待批」；任务表加「重跑」按钮。
- Flutter：`approvals_page` 只读化；`chat_page`/`task_detail_page` 移除批准/驳回；`task_detail` 加「重新运行」；`api.dart` 加 `retryTask`/`Paths.taskRetry`。

### 4.6 可观测性（阶段 7）
- `core/logging.py`：`LOG_FORMAT=json` 结构化输出；`bind_context` 用 contextvars 打标（异步隔离）。
- `/health.scheduler`：`active_tasks` / `open_runs` / `leased_tasks` / `reconciler_running`。

---

## 5. 数据库变更

新增迁移 `b7c8d9e0f1a2_tasks增加租约与预算.py`（down_revision `f6a7b8c9d0e1`）：

| 列 | 类型 | 说明 |
|---|---|---|
| `lease_owner` | VARCHAR(128) NULL | 任务租约持有者（副本 id） |
| `lease_expires_at` | DATETIME NULL | 租约过期时间 |
| `retry_count` | INTEGER NOT NULL DEFAULT 0 | 任务级累计重试 |
| `heartbeat_at` | DATETIME NULL | 调度心跳 |

- 全部可空或有 `server_default`，历史任务无需回填。
- 另在 `db/session.py::_SQLITE_ADDED_COLUMNS` 加 SQLite 补列兜底（老库未跑 Alembic 时也能启动）。
- **实测**：全新库 `alembic upgrade head` 12 个迁移依次成功；`downgrade f6a7b8c9d0e1` 后再 `upgrade head` 通过；`PRAGMA table_info(tasks)` 确认 4 列生效。

---

## 6. Web 改动

| 改动 | 文件 |
|---|---|
| 审批页 → 只读「历史待批」，移除批准/驳回 | `src/agent/web/admin.html` |
| 概览卡片/异常关注改为历史遗留口径 | 同上 |
| 任务表失败/部分完成显示「重跑」并调新接口 | 同上 |

## 7. APP 改动

| 改动 | 文件 |
|---|---|
| 审批中心 → 只读历史待批 | `features/approvals_page.dart` |
| 移除审批卡按钮，入口改名 | `features/console_page.dart` |
| 移除对话内批准/驳回 | `features/chat_page.dart` |
| 移除任务详情批准/驳回与子任务批准；加「重新运行」 | `features/task_detail_page.dart` |
| 入口改名「历史待批」 | `features/more_page.dart` |
| `retryTask` + `Paths.taskRetry` | `core/api.dart` |

`flutter analyze --no-fatal-infos lib`：**0 error / 0 warning**（66 条 info 均为既有 `prefer_const` 风格提示）；`flutter test`：**596 passed**。

---

## 8. 测试结果

### 8.1 后端门禁
```
543 passed, 1 failed, 3 skipped, 1 deselected   (97s)
```
- 唯一失败：`test_process_list_real` —— 沙箱禁止 `ps`，属环境限制（基线即如此，未改断言）。
- `ruff check src/ tests/ migrations/`：All checks passed。
- `mypy --strict src/`：107 个源文件，0 error。
- 排除项：`test_real_server_end_to_end`（需真实 uvicorn 长驻，单独跑会与其他用例抢资源）。

### 8.2 新增测试
| 文件 | 条数 | 覆盖 |
|---|---|---|
| `tests/unit_tests/test_task_reconciler.py` | 6 | 恢复轮询：approved 重入队、running 陈旧接管、心跳新鲜跳过、他副本租约跳过、终态不重入、requeue no-op |
| `tests/unit_tests/test_failure_recovery.py` | 8 | 重试判定、退避增长封顶、重试审计、任务级预算、运行时长上限 |
| `tests/unit_tests/test_verification_quality.py` | 6 | 退出码判定、状态不冒充成功、verification 字段、取消态 |
| `tests/integration_tests/test_task_retry_api.py` | 4 | 只重跑未完成、拒成功、拒进行中、404 |
| `tests/unit_tests/test_observability_security.py` | 6 | json/text 日志、上下文嵌套与恢复、异步隔离、审批不提权、ceiling 硬边界 |
| `tests/integration_tests/test_health_metrics.py` | 1 | `/health.scheduler` 字段 |
| `tests/integration_tests/test_unattended_scenarios.py` | 5 | 场景 1/3/5/8 + 取消 |

### 8.3 端到端场景覆盖矩阵（任务书八场景）

| 场景 | 覆盖测试 | 结果 |
|---|---|---|
| 1 简单任务自动跑完 | `test_scenario1_simple_task_auto_completes` | ✅ succeeded + verification.passed |
| 2 八阶段复杂任务多 Agent 协作 | `test_orchestrator_flow.py::test_chat_auto_orchestrate_end_to_end`（串行 DAG + 并行） | ✅ |
| 3 Agent 失败自动重试/不假成功 | `test_scenario3_agent_failure_is_not_fake_success` | ✅ failed/partial，绝不 succeeded |
| 4 重启恢复未完成任务 | `test_task_reconciler.py` + `test_b5_reliability.py` | ✅ 重新入队 |
| 5 多任务并发无重复调度 | `test_scenario5_concurrent_tasks_no_cross_talk` | ✅ 3 任务独立 |
| 6 手机建任务、Web 看实时状态 | `test_mobile_api_contract.py` + `test_mobile_console_contract.py` | ✅ 契约锁定 |
| 7 Web 建、APP 看日志与报告 | 同上（`/logs`、`/report` 契约） | ✅ |
| 8 无可用 Agent 正确报告 | `test_scenario8_no_available_agent_reports_clearly` | ✅ 明确失败/提示 |

---

## 9. 真实 Agent 测试结果

- 三个 Agent CLI 均可用：`claude 2.1.328` / `codex-cli 0.172.0` / `Hermes Agent v0.23.6`。
- **真实付费调用未执行**：按项目既有规则（不主动消耗模型额度），本轮端到端用 `FakeAdapter` + `FakeLLM` 覆盖调度/验证/恢复语义；真实 CLI 只做了只读 `--version` 与路径白名单校验。
- 权限边界实测：`resolve_under_roots` 对 `/etc/passwd`、`../../etc/passwd`、`/Users/../etc` 一律拒绝。
- 真实链路的完整执行记录见 `docs/DEVELOPMENT_PROGRESS.md` 的「六条端到端链路真实验证」与「安卓实机验证」两节（2026-12-09，25 PASS / 0 FAIL）。

---

## 10. 仍然存在的问题

1. **`test_process_list_real` 红**：沙箱禁 `ps`，环境限制，非代码缺陷；已在报告与测试注释中标注，未改断言。
2. **`ALLOWED_ROOTS` 仍为 `$HOME`**：代码层已 fail-closed，但 `.env` 现值仍是家目录 → `~/.ssh` 等在可读范围。属**配置决定**（需用户点头收窄），不在代码改造范围。
3. **真实付费 Agent 全链路未跑**：需要额度授权；本轮用 Mock 覆盖了调度语义，但「Claude/Codex 真实产出质量」未测。
4. **APP 未做真机构建验证**：本轮只跑了 `flutter analyze` 与 `flutter test`（596 通过），未重新出 APK 装真机；视觉重构（磨砂玻璃主题）来自并行任务，未做真机回归。
5. **并行视觉重构与审批改造同文件**：Flutter 的 `theme/widgets/console/chat` 等文件同时含并行 UI 重组与本轮审批移除，已一并提交（提交信息注明），未丢失任何改动。
6. **`test_real_server_end_to_end` 未纳入全量**：需长驻 uvicorn，单独跑会被其他用例的资源竞争干扰；建议 CI 里单独 job。

---

## 11. Git 提交记录

本轮 9 个提交（基线 `433d40b` 之后）：

| 提交 | 内容 |
|---|---|
| `90c0c11` | docs(audit): 阶段一架构审计清单 |
| `30f9b0c` | merge(stage2): 合入全局免审批改造（25 提交） |
| `5546d4b` | feat(stage2): 全局取消人工审批，Web 与 APP 移除审批交互 |
| `1a66715` | feat(stage3): 无人值守调度——恢复轮询器与任务租约 |
| `d5dc6ab` | feat(stage4): 失败自动恢复——退避、审计、预算、时长上限 |
| `d787787` | feat(stage5): 结果验证强化——退出码、verification 段、取消态 |
| `36e7819` | feat(stage6): Web 与 APP 支持手动重跑失败任务 |
| `0a79632` | feat(stage7): 结构化日志、日志上下文与调度指标 |
| `d28fd06` | feat(stage8): 端到端场景测试 + 修复并发建用户竞态 |

合计：44 文件，+3660 / −1159。

---

## 12. 部署与升级说明

### 12.1 升级步骤
```bash
cd ~/myAgent
git checkout feat/control-plane-unattended-20261209
uv sync                                  # 依赖无新增，仅确认环境
alembic upgrade head                     # 应用 b7c8d9e0f1a2（租约/预算列）
# 重启服务（reconciler 在 lifespan 里启动）
xiaoxiao serve
```

### 12.2 新增/变更配置
| 变量 | 默认 | 说明 |
|---|---|---|
| `TASK_RECONCILE_SECONDS` | 15 | 恢复轮询间隔；0 = 关闭（退回纯进程内调度） |
| `TASK_RECONCILE_STALE_SECONDS` | 60 | 心跳陈旧阈值，超过才接手 |
| `RETRY_BACKOFF_BASE_SECONDS` | 1.0 | 退避基数 |
| `RETRY_BACKOFF_MAX_SECONDS` | 30.0 | 退避上限 |
| `TASK_MAX_RETRIES` | 12 | 任务级累计重试上限 |
| `TASK_MAX_RUNTIME_SECONDS` | 3600 | 单任务最长时长；0 = 不限 |
| `TASK_MAX_SUBTASKS_HARD_CAP` | 32 | 已落库子任务硬上限 |
| `LOG_FORMAT` | text | `json` 为结构化日志 |

### 12.3 行为变化（升级需知）
1. **新任务创建即执行**：不再返回「等待审批」，`awaiting_approval` 只出现在升级前遗留任务。
2. **审批接口保留但语义变化**：`/subtasks/{sid}/approve` 对 `requires_approval=false` 的子任务返回 409（历史遗留任务仍可用）。
3. **多副本部署**：恢复轮询器只在主副本跑（`INSTANCE_LOCK_ENABLED=true` 时由租约控制）；关掉租约则退化为单副本行为。
4. **回滚**：`alembic downgrade f6a7b8c9d0e1` 可回退租约列；代码回滚到 `433d40b` 后旧逻辑仍可运行（新列冗余无害）。

---

## 13. 验收标准对照

| 验收项 | 状态 | 依据 |
|---|---|---|
| 所有正常任务不需要人工审批 | ✅ | 场景 1；chat 自动批准 |
| local 和 agents 模式执行逻辑一致 | ✅ | 两模式均自动批准并调度 |
| Web 与 APP 不再要求审批 | ✅ | admin.html / approvals_page 只读化 |
| 任务创建后自动开始执行 | ✅ | 场景 1、5 |
| 多 Agent 并行协作 | ✅ | `agent_max_parallel` + 并行 DAG 测试 |
| 子任务依赖自动推进 | ✅ | `scheduler.ready_subtasks` + 场景 2 |
| Agent 失败自动恢复 | ✅ | 退避 + 重试 + 预算（阶段 4） |
| 支持自动切换 Agent | ✅ | 无副作用时重新路由 + 审计 |
| 任务结果独立验证 | ✅ | `verification` 段 + 退出码判据 |
| 长任务持续运行 | ✅ | 恢复轮询 + 心跳续租 + 时长上限 |
| 服务重启后恢复任务 | ✅ | `task_reconciler` + `requeue_interrupted` |
| 前端断开不影响后台执行 | ✅ | 调度在服务端，SSE 可回放 |
| 支持任务取消 | ✅ | 场景「取消任务」cancelled 终态 |
| 完整执行日志 | ✅ | `execution_logs` + `/logs` + 结构化日志 |
| 最终执行报告 | ✅ | aggregator + `/report` |
| 数据库状态与实际执行一致 | ✅ | 状态机 + 原子抢占 + 租约 |
| 无明显资源泄漏 | ✅（代码层） | 子进程统一 exec、engine dispose、event_store 有序停止；**未做长稳压测** |
| 核心测试全部通过 | ✅ | 543 passed（1 环境限制） |
| 真实 Agent 集成测试有记录 | ⚠️ 部分 | CLI 版本 + 权限校验已测；付费全链路未跑（需授权） |
| Git 提交和推送状态明确 | 见 §11 / 下方 | 本地 9 提交；推送状态单独说明 |

---

## 14. 下一步建议（按优先级）

1. **收窄 `ALLOWED_ROOTS`**（安全欠账，需用户决策）：从 `$HOME` 改为项目清单 + 显式排除 `~/.ssh`、`~/.aws`、`~/Library`。
2. **跑一次真实付费 Agent 全链路**（需额度授权）：验证 Claude/Codex 的真实产出与验证器判定是否一致。
3. **APP 真机回归**：出 APK 装模拟器/真机，确认视觉重构 + 审批移除后各页面可达。
4. **长稳压测**：连续跑 24h 观察 `open_runs` / `queue_depth` / 内存曲线，验证「无明显资源泄漏」从代码层推断升级为实测。
