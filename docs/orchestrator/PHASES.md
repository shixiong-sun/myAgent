# 分阶段实施清单（Claude Code 每次只做一个批次）

每个批次结束必须全绿：`uv run pytest -q && uv run ruff check . && uv run mypy --strict src/`
（ruff 必须是 `.`，CI 覆盖 migrations/；mypy 必须 0 error）。

## B1 阶段0+1：契约、概念、Agent 注册中心

- [x] `docs/orchestrator/ARCHITECTURE.md`（已由主控写好，不要改结论）
- [x] `CLAUDE.md` 项目约定（已追加「orchestrator 改造」章节）
- [x] `schemas/enums.py`：新增 AGGREGATING + SubtaskStatus/AgentRunStatus/AgentStatus + 迁移表 + 子任务状态机校验函数
- [x] `db/models.py`：Agent/Subtask/AgentRun 三张表 + tasks 三个新列
- [x] `migrations/versions/`：一个 Alembic 迁移（手写，down_revision=当前 head）
- [x] `config/settings.py`：`orchestrator_mode`、`agent_max_parallel`、`plan_max_subtasks`、
  `agent_timeout_seconds`、`agent_allowed_binaries`、`agent_config_path`
- [x] `agents/base.py`、`agents/capability.py`、`agents/registry.py`（从 DB 读，pick(capability)）
- [x] `config/agents.yaml` + 启动时 `seed_agents_from_config()`（幂等 upsert，不覆盖用户改过的 enabled）
- [x] `api/routes/agents.py`（list/detail/health/enable/disable）
- [x] `cli/main.py` 新增 `agents` 子命令组
- [x] 测试：`tests/unit_tests/test_agent_registry.py`（pick 策略、disabled 跳过、能力不匹配返回 None）

验收：`xiaoxiao agents` 能看到 claude_code/codex/hermes 三条，能力正确；API 返回一致。

## B2 阶段2：统一适配器 + Agent Host

- [x] `agents/adapters/{base 实现已在上层, cli.py, claude_code.py, codex.py, hermes.py, host.py, custom_http.py}`
- [x] `adapters/__init__.py::build_adapter(record)` 工厂
- [x] `executor/host_runner.py`：本地拉起 Agent 子进程，复用 adapters
- [x] `executor/client.py`：新增 agent.run / agent.cancel 接收与 agent.* 事件回传；旧 capability.run 保留
- [x] 测试：用假 Agent（`tests/fakes/fake_agent.py`：睡眠 + 打印 JSON + 可控退出码）覆盖
  completed/failed/timeout/cancel/输出截断/非零退出码
- [x] 不写真实 API key 的测试；真机只允许 `claude --version` 这类只读命令

验收：`python -m agent.executor --fake` 起 Host 后，云端 `agents health` 全 online。

## B3 阶段3：多 Agent Dispatcher（核心）

- [x] `workflow/planner.py`（subtask DAG 生成 + 强校验 + 兜底）、`workflow/router.py`
- [x] `services/scheduler.py`（依赖判定、并发闸门、ready/blocked 计算）
- [x] `services/dispatcher.py`：新增 `dispatch_orchestrated(task_id)`，保留旧 `dispatch_task`（local 模式）
- [x] `services/task_service.py`：subtask/agent_run CRUD、原子抢占 run、子任务审批
- [x] `chat.py`：agents 模式下走 planner → 落 subtasks → awaiting_approval
- [x] `approvals.py`：批准后触发 orchestrator 调度；新增子任务级批准接口
- [x] 测试：单子任务、串行依赖、并行 2 个、依赖失败导致 blocked、无可用 Agent、超时重试、取消

验收：一个假任务拆 3 个子任务（串1+并2），全部完成后 Task=SUCCEEDED。

## B4 阶段4：监控 + 汇总

- [x] `services/monitor.py`（进度事件、超时监控、SSE 事件缓冲）
- [x] `services/result_service.py`（结果结构化/落库）
- [x] `workflow/aggregator.py`（代码结论 + 模型报告 + 兜底）
- [x] `api/routes/tasks.py`：`/subtasks`、`/runs`、`/report`、`/events`(SSE)
- [x] 测试：聚合报告包含失败项、改动文件并集、耗时可读；模型失败时用代码兜底

## B5 阶段5：安全与可靠性

- [x] 可执行文件白名单、工作目录校验、幂等条件 UPDATE、`recover_interrupted()` 扩展
- [x] 生产校验补：agents 模式必须至少一个 enabled agent
- [x] 测试：白名单外二进制被拒；工作目录越界被拒；并发同幂等键只有 1 个赢家；重启恢复

## B6 阶段6：CLI / 通知 / 手机就绪

- [x] CLI：`xiaoxiao agents`、`agents show/enable/disable/health`、`runs`、`report`、`watch` 显示子任务进度树
- [x] notifier：任务结束推一条含标题 + 状态 + 一行摘要 + 报告前 3 条要点的消息（三种通道都支持，按 `NOTIFY_SUMMARY_CHARS` 截断）
- [x] 文档：README 增加「多 Agent 调度中心」章节 + 新增 API 表 + 演示脚本 `scripts/demo_orchestrator.sh`
- [x] 手机端：**不做 App**，只保证 §9 接口齐全并被 `tests/integration_tests/test_mobile_api_contract.py` 覆盖

验收：`xiaoxiao ask "..."` → 批准 → `xiaoxiao watch` 看到子任务树 → `xiaoxiao report` 拿到中文报告。

## 手机 App（用户决定不做）

- [x] 2026-12-01：用户决定不做手机 App；本阶段只做「手机就绪检查」——
  九个接口各调一次（含 SSE 取一条事件），字段名由契约测试锁定，不做 Flutter 客户端。
