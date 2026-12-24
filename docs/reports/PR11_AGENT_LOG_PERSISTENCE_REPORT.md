# PR #11 Agent 日志持久化独立验证报告

- 仓库：https://github.com/shixiong-sun/myAgent
- PR：#11 `feat(logs): persist complete Agent execution logs`（验证时 OPEN / Draft，未合并、未转 Ready）
- 生产分支：`fix/agent-log-persistence-20261221`
- 生产 HEAD（验证前后未变）：`a2ff48297a25ba4653eba17f6bd41271f9d0e6bc`（= `gh pr view 11` headRefOid = `refs/pull/11/head`）
- Base 分支：`fix/process-tree-lifecycle-v2-20261221` @ `8c95a5df9fa4b1149aa1ec3a4600888bbe4bfe8d`
- 验证分支：`test/pr11-agent-log-persistence-20261224`（worktree `~/myAgent-pr11`，从生产 HEAD 创建）
- 最终 HEAD（含本报告与证据）：本报告所在提交（父提交 = `a2ff482`，即仅新增报告与证据，未改任何生产代码）
- 验证时间：2026-12-24 20:44–21:15（Asia/Shanghai）
- 环境：macOS 14.8.9 arm64（真实 Mac）；真实 uvicorn 子进程 + 真实执行器子进程（`python -m agent.executor`）+ 真实 SQLite；Python **3.12.12**（`.venv`）与 **3.11.15**（`.venv311`，`uv sync --frozen --python 3.11`）；uv 0.10.7；ruff 0.15.5；mypy 1.19.1；Flutter 3.50.4 stable（Dart 3.14.4，临时安装到 `~/flutter_dl`）；测试 Agent 为受控 stub（`tests` 无 LLM 调用、无费用产生）
- **最终结论：PASS WITH OBSERVATIONS**（核心承诺全部经真实链路实测通过；无阻断缺陷；见 §七 观察项与 §八 NOT RUN）
- 报告 SHA256：提交后计算（见验证交付输出；文件为 `docs/reports/PR11_AGENT_LOG_PERSISTENCE_REPORT.md`）
- 证据文件数量：66（`artifacts/pr11-agent-log-persistence/`）

## 一、验证目标与结论摘要

PR #11 核心承诺：Mac Host 产生的 Agent stdout/stderr 日志经 WebSocket 发到云端，经 EventStore 审计队列持久化到 `execution_logs`（kind=agent_log/agent_progress，含 run_id/subtask_id/agent_id），并可通过 `/api/tasks/{task_id}/logs`（with `after_id` 游标分页）查询、不被事件清理误删、手机端可翻页读取。

| 承诺 | 实测结论 | 证据 |
|---|---|---|
| 真实链路 stdout/stderr → WS → 审计队列 → execution_logs | **通过**：真实 Mac 栈（uvicorn 子进程 + `python -m agent.executor` 子进程 + 真实 stub CLI 子进程 + 真实 SQLite）实测 9 条 agent_log（6 stdout + 3 stderr）按输出顺序落库 | `scenarios/A_normal/result.json`、`scenarios/A_ws_recording/result.json` |
| 关联字段 task_id / run_id / subtask_id / agent_id | **通过**：全部 agent_log 行与本次 run/subtask/agent 精确一致（`[stdout]`/`[stderr]` 前缀区分流） | 同上 |
| 可查询 + `after_id` 分页 + >200 条连续读取 | **通过**：215 行 stdout + 10 行 stderr → 225 条 agent_log（+10 条 agent_progress）；默认 limit=200 返回 200 条；`after_id` 游标 4 页读完 479 条全部日志，id 严格递增，与 DB 总数一致 | `scenarios/A2_bulk_pagination_restart/result.json` |
| 失败/取消场景日志不丢且不伪造成功 | **通过**：exit=1 失败（stdout 4 + stderr 3 全落库，终态 failed/exit_code=1）；取消（0.06s 取消，保留 5 条顺序 stdout，终态 cancelled，run/subtask 均 cancelled） | `scenarios/B1_failed_agent/`、`scenarios/B2_cancelled_agent/` |
| 写库失败不伪造成功、不破坏结果结算 | **通过**：后台 writer 失败（write_failed 计数、不写半条）、WS handler 不抛异常、实时 broker 照常收到事件并正常结算 `agent.completed`；直写路径异常同样被隔离 | `probes/pr11_probes.json`（`db_failure_*`、`direct_write_failure_*`） |
| 队列背压 & 审计日志不被进度挤掉 | **通过**：queue_max=2 时第 4 条 record_audit 阻塞等待（背压），释放后 4/4 全部写入且 dropped=0；队列满「全审计」丢新进度、混合队列只淘汰最旧进度 | `probes/pr11_probes.json`（`backpressure_*`、`queue_full_*`） |
| 多任务并发日志不串任务 | **通过**：两任务并行（ALPHA / BRAVO）各自 10 条 agent_log 顺序/内容/run_id/subtask_id/agent_id 全对应，互不包含对方标记 | `scenarios/B3_parallel_tasks_isolation/result.json` |
| 服务重启日志仍在 | **通过**：停止 uvicorn 子进程并在同一 DB 重启后，`/api/tasks/{id}/logs` 仍返回 479 条（含 225 条 agent_log 内容一致） | `scenarios/A2_bulk_pagination_restart/result.json` |
| 清理任务不删审计行 | **通过**：`EventStore.purge(days=7)` 删除 4 条旧进度事件，旧 `agent_log`/`agent_progress`/`agent_run` 全部保留，新事件全保留 | `probes/pr11_probes.json`（`purge_keeps_audit_kinds_*`） |
| 迁移升级/降级 | **通过**：fresh SQLite `alembic upgrade head` 新增 `run_id` 列 + 索引；`downgrade` 回 `b7c8d9e0f1a2` 移除列与索引；再 `upgrade head` 恢复；旧数据行保留（`legacy-row`, run_id NULL） | `probes/migrations.json`、`logs/15_migrations_311/312.txt` |
| 手机端分页 API 契约 | **通过（契约层）**：`/api/tasks/{id}/logs` 返回 `id/time/kind/level/seq/device/run_id/subtask_id/agent_id/message`，支持 `limit`(1..1000)/`after_id`(>=0)；mobile `api.dart` 传 `limit`/`after_id`，`task_detail_page.dart` 以最后一条 `id` 为游标追加去重分页；Flutter 单测 596 通过。**手机 UI 实机加载 NOT RUN**（见 §八） | `logs/34/35_flutter_*.txt`、`scenarios/A2_*`、静态代码审阅 |

## 二、SHA 与环境（`logs/00_preconditions.txt`）

```
branch=test/pr11-agent-log-persistence-20261224
HEAD=a2ff48297a25ba4653eba17f6bd41271f9d0e6bc
PR11_head=a2ff48297a25ba4653eba17f6bd41271f9d0e6bc   # 验证前后一致
Base=8c95a5df9fa4b1149aa1ec3a4600888bbe4bfe8d
python 3.12.12 / 3.11.15, uv 0.10.7, ruff 0.15.5, mypy 1.19.1, macOS 14.8.9 arm64
```

PR #11 相对 Base：15 文件 +469/−31（关键：`event_store.py`、`ws.py`、`routes/tasks.py`、`task_service.py`、`db/models.py`、`adapters/cli.py`、`host_runner.py`、迁移 `a7b8c9d0e1f2`、2 个移动端 Dart 文件、mobile CI workflow、4 个测试文件）。
代码审阅要点：`ws.py` 仅对带 `run_id+task_id` 的 `agent.log/agent.progress` 调 `event_store.record_audit(...)`，异常被捕获并 `logger.exception`（仅记 task/run/kind，不记消息体），随后仍调用 `agent_run_broker.push_event`；`EventStore.record_audit` 在 writer 存活时 `await queue.put`（背压、不丢），writer 不存在时直写并计入 `write_failed` 后重抛；`record()`（进度事件）队列满时只淘汰最旧非 `_KEEP_KINDS` 事件；`_KEEP_KINDS` 扩为 `("agent_run","agent_log","agent_progress")`，`purge()` 与 `replay()` 均按此过滤（即审计日志不进 SSE 进度回放流）；`logs_of(task_id, limit, after_id)` 按 `id` 游标 + `limit 1..1000` 查询。

## 三、真实 Mac 端到端测试（真实 uvicorn 子进程 + 真实执行器子进程 + 真实 SQLite + 受控 stub CLI）

全部场景通过真实 TCP/WebSocket/HTTP 驱动，Agent 为受控 stub（按 prompt 内 `PR11[...]` 指令输出多行 stdout/stderr 并控制退出码/间隔），**未调用任何真实 LLM、未产生费用**。

| 场景 | 结果 | 关键实测 |
|---|---|---|
| A 正常日志持久化 | PASS | 任务 `succeeded`；`execution_logs` 共 agent_log=9（`[stdout] STDOUT[A] line 1..6` + `[stderr] STDERR[A] err 1..3`）顺序与预期逐条一致；每行 `run_id`=本次 run、`subtask_id`=`sub_a`、`agent_id`=`pr11_agent`、`level=info`；`/api/tasks/task_pr11_a/logs` 200 且返回字段 `id/time/kind/level/seq/device/run_id/subtask_id/agent_id/message`，内容与 DB 一致；`db_kinds`: agent_log 9 / agent_run 1 / run_log 10 / subtask_started 1 / subtask_completed 1 / task_status 5。`device_id` 为 NULL（见观察 O2） |
| A2 批量 + 分页 + 重启 | PASS | 215 stdout + 10 stderr → agent_log=225、agent_progress=10、总行 479；默认 limit 返回 200；`after_id` 游标 4 页读完 479 条（id 严格递增、与 DB 一致）；同 DB 重启 uvicorn 后 `/logs` 仍 479 条且 225 条 agent_log 内容完全一致 |
| A(WS) WebSocket 轨迹 | PASS | 本地记录代理捕获真实帧 12 条：`device.register → device.registered → agent.run → agent.started → agent.log × 7（payload 含 run_id/subtask_id/agent_id/message）→ agent.completed`；帧内容脱敏后保存在 `scenarios/A_ws_recording/result.json` |
| B1 Agent 中途失败 | PASS | 任务 `failed`、subtask `failed`、run `failed exit_code=1`；agent_log=7（stdout 4 + stderr 3）顺序完整；`/logs` 含 `[stderr]` 行；未伪造成功 |
| B2 真实取消 | PASS | 取消 HTTP 200、延迟 0.06s；终态 task/subtask/run 均 `cancelled`；取消前已输出的 5 条 agent_log 连续完整（`[stdout] ... line 1..5`） |
| B3 并行任务日志隔离 | PASS | 两任务（ALPHA/BRAVO）并行执行，各 10 条 agent_log 全部匹配各自预期、无对方 tag；`run_id` 集合 = 各自 run、`subtask_id`=各自子任务、`agent_id`=`pr11_agent` |

原始日志与 DB 查询结果：`artifacts/pr11-agent-log-persistence/scenarios/<场景>/{result.json,cloud.log,executor.log}`；DB 行（含 id/kind/message/run_id/subtask_id/agent_id/device_id）在 `result.json` 与 `probes/pr11_probes.json`。场景 A 的 `cloud.log` / `executor.log` 原始保留，未发现令牌泄漏。

## 四、失败场景与安全语义探针（`probes_pr11.py`：16/16 PASS；`probes/pr11_probes.json`）

- **日志写库异常（后台 writer）**：`_write_batch` 抛 `RuntimeError` → WS `_handle_message` 不抛异常；broker 仍收到事件；随后 `agent.completed` 正常结算 Future（`db_failure_does_not_block_result_settlement` PASS）；writer 重试退避后 `write_failed>=1`、`written==0`（不写半条、不伪造）。（`db_failure_*` 4 项 PASS）
- **日志写库异常（无 writer 直写路径）**：`record_audit` 重抛 → WS 捕获并记录，broker 仍收到事件（`direct_write_failure_isolated_from_broker` PASS）。
- **EventStore 队列背压**：queue_max=2、writer 被阻塞时，第 4 条 `record_audit` 挂起等待（背压，不丢）；释放后 4/4 全部落库、`dropped==0`（`backpressure_*` 2 项 PASS）。
- **队列满不挤掉审计日志**：全审计队列再入进度 → 丢弃新进度、3 条审计保留、dropped=1；混合队列 `[audit, 进度, audit]` 再入进度 → 只淘汰最旧进度，保留 2 条审计 + 新进度（`queue_full_*` 2 项 PASS）。
- **清理保留**：`purge(days=7)` 删除 4 条旧进度（log/run_log/subtask_started/task_status），旧/新 `agent_log`/`agent_progress`/`agent_run` 全保留（`purge_keeps_audit_kinds_removes_old_progress` PASS）。
- **事件回放隔离**：`replay(scope="task")` 只返回 `log`/`task_status`，`replay(scope="global")` 只返回 `task_status`——`agent_log`/`agent_progress` 不进入 SSE 回放（`replay_excludes_agent_audit_logs` PASS）。
- **API 边界**：旧数据空关联字段行（run_id/subtask_id/agent_id=NULL）可正常序列化；任务间日志隔离（task A 结果不含 task B 行，反之亦然）；`after_id` 分页正确；无/错 token → **401**；未知任务 → 404；`after_id=-1` / `limit=1001` → 422（`api_*` 5 项 PASS）。

## 五、迁移专项（`migration_probe.py` + `tests/integration_tests/test_migrations.py`）

`probes/migrations.json`（PASS）：
1. fresh SQLite `alembic upgrade head` exit 0：`execution_logs` 新增 `run_id` 列 + `ix_execution_logs_run_id` 索引；迁移链末尾 `b7c8d9e0f1a2 -> a7b8c9d0e1f2`。
2. `downgrade b7c8d9e0f1a2` exit 0：`run_id` 列与索引被移除。
3. 再次 `upgrade head` exit 0：列/索引恢复；2 行数据（含旧式 NULL 行 `legacy-row`）往返后仍存在。
4. `alembic current` 输出 `a7b8c9d0e1f2 (head)`。
另运行仓库自带 `pytest tests/integration_tests/test_migrations.py -q`：3.12 / 3.11 均 **1 passed**。

## 六、质量门禁（Python 3.11 与 3.12，原始输出与退出码在 `logs/`）

| 命令 | Python 3.12 | Python 3.11 |
|---|---|---|
| `ruff check .` | PASS（`All checks passed!`, exit 0）`logs/1312_ruff.txt` | PASS（exit 0）`logs/1311_ruff.txt` |
| `mypy --strict src/` | PASS（`Success: no issues found in 107 source files`, exit 0）`logs/12_mypy_312.txt` | PASS（107 files, exit 0）`logs/12_mypy_311.txt` |
| `uvx codespell --ignore-words=.codespellignore README.md src/ tests/` | PASS（exit 0）`logs/13_codespell.txt` | 同（同一次运行） |
| PR #11 日志专项单测 `pytest tests/unit_tests/test_agent_log_persistence.py tests/unit_tests/test_event_store.py -q` | **18 passed**, exit 0 `logs/14_log_tests_312.txt` | **18 passed**, exit 0 `logs/14_log_tests_311.txt` |
| 迁移测试 `pytest tests/integration_tests/test_migrations.py -q` | **1 passed**, exit 0 `logs/15_migrations_312.txt` | **1 passed**, exit 0 `logs/15_migrations_311.txt` |
| 全部单元测试 `pytest tests/unit_tests -q` | **457 passed**, exit 0 `logs/16_unit_312.txt` | **457 passed**, exit 0 `logs/16_unit_311.txt` |
| 全部集成测试 `pytest tests/integration_tests -q -rs` | 首次 **1 failed, 109 passed, 3 skipped**（flaky，见下）；重跑 3/3 **110 passed, 3 skipped** `logs/17_integration_312.txt`、`logs/22_integration_rerun_1..3.txt` | **110 passed, 3 skipped**, exit 0 `logs/17_integration_311.txt` |
| 全量 `pytest tests -q` | 首次 **1 failed, 566 passed, 3 skipped**；重跑 1 次通过（567 passed, 3 skipped）、1 次同 flaky 失败 `logs/18_full_312.txt`、`logs/23_full_rerun_1..2.txt` | **1 failed, 566 passed, 3 skipped**（同 flaky）`logs/18_full_311.txt` |
| Flutter analyze | `flutter analyze --no-fatal-infos` exit 0；输出 66 条 **info**（0 error / 0 warning）`logs/34_flutter_analyze.txt` | — |
| Flutter test | `flutter test` → **+596: All tests passed!** exit 0 `logs/35_flutter_test.txt` | — |

SKIPPED 3 项（未计 PASS）：`test_hardening.py:241` 未设 `XIAOXIAO_PG_URL` ×1；`test_real_agent_smoke.py:73/97` 未设 `XIAOXIAO_REAL_AGENT=1` ×2。

Flutter 附加：`flutter pub get` exit 0（`logs/32`）；`dart format --output=none lib/core/api.dart lib/features/task_detail_page.dart` exit 0 但输出「Formatted 2 files (2 changed)」；加 `--set-exit-if-changed` 严格校验 **exit 1**（两个被 PR 修改的 Dart 文件未按 dart format 格式化）（`logs/33`、`logs/36`）。

## 七、Flaky 归因（保留首次失败，未以重跑覆盖）

唯一失败用例：`tests/integration_tests/test_full_loop.py::test_auto_approved_task_dispatch_is_idempotent`（失败形态：`AssertionError: 任务 … 在 15.0s 内没有进入终态，最后状态：running`；日志伴随 `任务 … 抢占失败（已被其它调度路径接管）`、`收到无人等待的结果`——既有调度竞态 flaky，PR #11 diff 未触碰 dispatcher 与该测试）。

| 验证项 | 当前分支 `test/pr11-…`（生产 HEAD `a2ff482`） | Base `8c95a5d`（`git archive` 隔离副本） |
|---|---|---|
| 该用例隔离重复 10 次 | **6 通过 / 4 失败**（run 2、3、8、9 失败，各 ~16-18s）`logs/20_flake_isolated_branch.txt` | **7 通过 / 3 失败**（run 2、4、7 失败）`logs/21_flake_isolated_base.txt` |
| 集成重跑 3 次（3.12） | 3/3 全通过（110 passed, 3 skipped）`logs/22_rerun_summary.txt` | — |
| 全量重跑 2 次（3.12） | 1 通过（567 passed, 3 skipped）、1 失败（同 flaky）`logs/22_rerun_summary.txt` | — |
| 3.11 集成 / 全量 | 集成 110 passed 3 skipped（一次通过）；全量 1 failed（同 flaky） | — |

结论：**存在既有 flaky，Base 同样复现（3/10）**；当前分支 4/10 同根因；首次失败日志（`17_integration_312.txt`、`18_full_312.txt`、`18_full_311.txt`）完整保留，不计为重跑通过。

## 八、安全检查结果（§E）

- **令牌泄漏扫描**：对全部证据（scenarios / probes / logs / DB 导出）grep `e2e_api_token`、`e2e_device_token` → **0 命中**；执行器日志仅打印 run/agent 名称与设备 id，不打印 token 与 stdout/stderr 内容；云端日志不含 token。
- **日志 API 鉴权**：`/api/tasks/{id}/logs` 无/错 `X-API-Token` → **401**（`api_logs_requires_token` PASS）；未知任务 404；参数边界 422。
- **任务间隔离**：`logs_of` 以 `task_id` 过滤；两任务混合写入后各自 API 只返回本任务行（`api_task_isolation` PASS）；E2E 并行场景无跨任务串行。说明：本系统为单用户单全局 API Token 设计，持有有效 token 即可读取任意任务日志（设计如此，非 PR #11 引入的越权）。
- **错误日志重复/敏感内容**：`ws.py` 记录 audit 持久化失败只输出 task/run/kind，不含日志消息体；`event_store` 失败日志只输出条数/重试次数/异常；`executor` 不打印子进程 stdout/stderr。观察 O4：`ws.py` 既有「收到无法解析的消息：…（raw 前 200 字符）」告警可能把畸形帧里的内容（若恰含敏感字段）写进云端日志——该行 PR #11 未修改（pre-existing），且只在异常消息时触发。
- **原始日志无脱敏**：`execution_logs`/API 原样存储与返回 Agent stdout/stderr（审计目的），若 Agent 自身打印密钥会被持久化并按 API 权限可见——属产品设计风险面（观察 O3），本次 stub 未打印真实密钥。

## 九、观察项（不阻断）与 NOT RUN

| 编号 | 内容 | 影响/建议 |
|---|---|---|
| O1 | `dart format --set-exit-if-changed` 对 PR #11 修改的 `lib/core/api.dart`、`lib/features/task_detail_page.dart` 报 2 个文件需格式化（CI workflow 用 `--output=none` 不带 `--set-exit-if-changed`，所以 CI 通过）；`flutter analyze --no-fatal-infos` 有 66 条既有 info（其中 7 条位于改动文件，均 `prefer_const` 类 info），0 warning/0 error | 无功能风险；建议 CI 加严格格式门禁或格式化这两文件 |
| O2 | `agent_log` / `agent_progress` 行 `device_id` 为 NULL：`ws.py` 调 `record_audit` 时未传 `device_id`，`EventStore.record_audit` 也无该参数（模型列存在且可空） | 关联字段 task/run/subtask/agent 完整；如需按设备排障可后续补传 |
| O3 | 原始 Agent 日志按设计不脱敏存储/返回；访问控制为单一全局 API Token（单用户系统） | 若未来多用户/共享部署需加按任务授权与脱敏策略 |
| O4 | 既有 `收到无法解析的消息：…（str(raw)[:200]）` 告警可能回显畸形帧前 200 字符（PR #11 未改该行，pre-existing） | 可改为只记类型/长度（与 PR16 验证 O4 类似） |
| O5 | 手机端 UI 分页仅通过 API 契约测试 + 代码审阅 + Flutter 单测（596 通过）验证，**未在真机/模拟器运行 App** | 见 NOT RUN |

**NOT RUN**：
- 真实 LLM/真实 Agent 场景（`XIAOXIAO_REAL_AGENT=1` 跳过 ×2）：按要求只用仓库测试 Agent / 受控 stub，不产生费用；**真实 Mac 多 Agent 长任务现场完整性**仍未用真 CLI 验证。
- 手机 UI 实机加载/翻页（无模拟器/真机运行）；手机端只验证 API 契约 + Flutter 分析/单测。
- PostgreSQL 迁移/后端（`XIAOXIAO_PG_URL` 未设，跳过 ×1）；迁移仅在真实 SQLite 上验证。
- Docker/生产部署验证（本次未构建镜像/未部署）。
- 3.11 的 Flutter 无关；3.11/3.12 均完成 Python 套件验证。

## 十、证据索引（`artifacts/pr11-agent-log-persistence/`，66 个文件）

- `logs/00_preconditions.txt`（分支/HEAD/PR head/base/main/环境/依赖）
- `logs/1312_ruff.txt`、`1311_ruff.txt`、`12_mypy_312.txt`、`12_mypy_311.txt`、`13_codespell.txt`
- `logs/14_log_tests_312/311.txt`、`15_migrations_312/311.txt`、`16_unit_312/311.txt`、`17_integration_312/311.txt`、`18_full_312/311.txt`
- `logs/20_flake_isolated_branch.txt`、`21_flake_isolated_base.txt`、`22_rerun_summary.txt`、`22_integration_rerun_1..3.txt`、`23_full_rerun_1..2.txt`
- `logs/1A_scenario_A.txt`、`1A2_scenario_A2.txt`、`1B1_scenario_B1.txt`、`1B2_scenario_B2.txt`、`1B3_scenario_B3.txt`、`05_probes_pr11.txt`、`06_ws_recording.txt`
- `logs/30_flutter_clone.txt`、`31_flutter_version.txt`、`32_flutter_pub_get.txt`、`33_dart_format.txt`、`34_flutter_analyze.txt`、`35_flutter_test.txt`、`36_dart_format_strict_check.txt`
- `scenarios/{A_normal,A2_bulk_pagination_restart,A_ws_recording,B1_failed_agent,B2_cancelled_agent,B3_parallel_tasks_isolation}/{result.json,cloud.log,executor.log}`
- `probes/pr11_probes.json`（16 项断言）、`probes/migrations.json`（4 步）、`probes/api_probe/`
- `scripts/`：`harness_pr11.py`、`pr11_stub_agent.py`、`scenarios_pr11.py`、`probes_pr11.py`、`ws_recording.py`、`migration_probe.py`（可复跑；无密钥/令牌硬编码）

所有日志与证据均已脱敏（无 API/设备令牌、无真实 LLM key、无生产数据；DB 结果为测试临时 SQLite 通过 `result.json` 摘录）。本报告与证据仅提交到验证分支 `test/pr11-agent-log-persistence-20261224`。

## 十一、合规确认

- 仅向 `test/pr11-agent-log-persistence-20261224` 提交；未修改 PR #11 生产分支（仍 `a2ff482`）、main（`dce76297`）、PR #12（`5779f15c`）、PR #16（`289dc754`）、PR #22（`8e442cda`）、`fix/ws-invalid-json-frame-20261224`（`c239859`）。
- 未创建 PR、未合并、未转 Ready；生产代码零修改（仅新增报告与证据）。
