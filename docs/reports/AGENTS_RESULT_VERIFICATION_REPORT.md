# Agents 模式独立结果验证层（P6）交付报告

- 分支：`feat/agents-result-verification-20261225`
- 指定基线：`8e442cda7291caf42f1d688f401df06ae8f9de09`（分支 `feat/agent-run-heartbeat-20261224`）
- 工作方式：独立 worktree `~/myAgent-p6`，未触碰 `~/myAgent` 主工作区的未提交改动；未修改 `main`、未修改任何既有 PR 分支、未创建/合并 PR。
- 既有 flaky 修复复用：从 `fix/flaky-full-loop-dispatch-race` cherry-pick 两个提交（`459e535` → 新 `2e1c8dad18a74aee54093c439f3a5a6b8a0fa221`；`ec61e5d` → 新 `e65b4c967d10f11ab3d0c10a4943c955ccfb1ab5`）。cherry-pick 前对两个提交逐一执行 `git show <sha> -- src/agent/services/dispatcher.py tests/integration_tests/test_full_loop.py | git apply --check`，均通过（无冲突）；原修复分支未改动；原始基线对照证据保留在 `artifacts/agents-result-verification/logs/05_existing_flaky_baseline_validation.md`，兼容性记录在 `06_flaky_cherry_pick_compat.txt`。
- 功能提交：`8316c63a396b385686028d63af8d5819efd6f688`（源码 6 文件，+489/−58）
- 测试提交：`b9b1cc4c4daef614f086df9a93b70c6508a5984a`（测试 4 文件，+1030）
- 文档与证据提交：本分支后续 docs/evidence 提交（最终 HEAD 见交付汇报）

## 一、核心架构变化

**原则：Agent 自己声称成功（exit_code=0 / status=completed）不等于任务真的成功；只有通过独立、确定性、可审计的验证，子任务才允许标记 COMPLETED。**

1. **验证器（`src/agent/services/verifier.py`）**
   - 新增 `verify_agent_result(capability, output, exit_code, artifacts, meta) -> VerificationOutcome`。
   - `VerificationOutcome` 增加 `check_name: str = ""`（默认值保持旧构造调用兼容）。
   - 能力名归一（`resolve_agent_capability`）：`disk_usage→disk.usage`、`system_info→system.info`、`git_status→git.status`、`file_read→file.read`；已是点号名保持原样；未知能力保持原样。
   - 验证顺序：① `exit_code not in (None, 0)` → 失败（`exit_code`）；② 输出为空且无有效产出文件（空字符串/纯空白 artifacts 忽略）→ 失败（`output.empty`）；`system.restart`/`shell.run` 按既有 `_ALLOW_EMPTY_OUTPUT` 放行；③ 已知能力复用 Local 模式 `_EXTRA_CHECKS` 做确定性内容校验（`capability.disk.usage` 等）；④ 未知/通用能力只做确定性通用规则（退出码 + 非空输出或产出文件，`generic.output`），不靠关键词猜结论。
   - `suspicious_output_reason` 保留为**附加风险信号**，不是唯一验证依据；`meta` 仅透传给校验函数，不进入 summary/reason/check_name/日志。
   - Local 模式 `verify_plan()` 一行未改，回归通过。
2. **Dispatcher 接入（`src/agent/services/dispatcher.py::_finalize_subtask`）**
   - 仅当目标状态为 `COMPLETED` 时进入验证：先保留既有 `blocking_delivery_failure_reason`（空产出/不可读/非零退出码）与 `suspicious_output_reason` 保护；`blocking` 未命中时调用 `verify_agent_result`。
   - 验证失败：子任务改 `FAILED`，错误为固定安全文案 `结果验证失败（检查项 <check_name>）：<固定原因>`（**不回显原始 Agent 产出**）；下游依赖由既有调度规则置 `blocked`；不产生虚假成功。
   - 记录结构化事件：发布 `verification_failed`（task_id/subtask_id/agent_id + 固定文案）并写 `execution_logs`（`kind=agent_run`, `level=error`）。
   - `AgentRun` 真实进程结果不被覆盖：`finish_run` 仍记录真实 `status`/`exit_code`（例如执行 completed + exit_code=0，但子任务因验证失败为 failed）。
   - 日志/事件只在状态迁移成功后写入，避免重复收口重复记录。
3. **幂等与并发守卫（`src/agent/services/task_service.py::transition_subtask`）**
   - 新增可选 `expected_status` 参数：条件 UPDATE（`WHERE id=? AND status=?`，rowcount=1 才成功），只有从 `RUNNING` 结算的第一个赢家生效；后续/并发收口幂等返回 `None`，不抛异常、不覆盖已失败终态。
   - `_finalize_subtask` 使用 `expected_status=SubtaskStatus.RUNNING`。
4. **结构化结果（`src/agent/services/result_service.py`）**
   - 每个 timeline 条目新增 `verification: {passed: bool, reason: str, check_name: str}`（同时保留在 completed/failed 等列表，因为共用同一 dict）。
   - 复用同一 `verify_agent_result` 口径：completed 项按实际结果判定；failed 项若验证本身失败给具体检查项，否则 `execution_status`；timeout/cancelled/blocked 等给 `execution_status`。
   - top-level `verification` 保持旧四键 `verified/unverified/passed/summary`（API 向后兼容），`unverified` 条目额外提供 `check_name`；completed 但验证未通过绝不进入 `verified`，且阻止整体状态升为 `SUCCEEDED`。
5. **Aggregator 报告（`src/agent/workflow/aggregator.py`、`prompts.py`）**
   - 报告固定段落由 6 段扩为 7 段：`## 结果验证` 位于 `## 改动文件` 之后、`## 未解决与失败项` 之前；`fallback_markdown` 严格包含七段。
   - 「结果验证」段展示：验证结论（通过/未通过 + 通过项数）、已执行检查列表、逐项检查明细（check_name + 通过/未通过 + 原因）、被阻止交付项，并明确「**Agent 执行成功 ≠ 结果验证成功**」。
   - `AGGREGATE_SYSTEM` 提示词同步要求七段与验证段内容；`_results_for_prompt` 给每项附加独立验证结论。

### 设计借鉴（只借鉴设计，不复制第三方代码、未引入新依赖）
- OpenHands Critic / Verification Stack：执行与验证分离、结构化验证结果、不以 Agent 自我评价为成功依据。
- SWE-bench Evaluation Harness：基于实际产出/确定性断言的验证，而非仅看退出码。
- 项目自身 Local 模式 `verifier.py`：复用 `_EXTRA_CHECKS` 与既有校验规则（真正的代码复用）。

## 二、修改文件清单

| 文件 | 说明 |
|---|---|
| `src/agent/services/verifier.py` | 新增 `resolve_agent_capability` / `verify_agent_result`，`VerificationOutcome.check_name`；Local `verify_plan` 未改 |
| `src/agent/services/task_service.py` | `transition_subtask` 新增 `expected_status` 条件 UPDATE 幂等守卫（默认路径行为不变） |
| `src/agent/services/dispatcher.py` | `_finalize_subtask` 接入独立验证、失败阻断/事件/日志、守卫式收口、保留 AgentRun 真实结果 |
| `src/agent/services/result_service.py` | 每项 `verification` 结构、unverified 过滤与 `check_name`、验证失败阻止绿灯 |
| `src/agent/workflow/aggregator.py` | 七段报告、`## 结果验证` 段生成、提示词结果附验证结论 |
| `src/agent/workflow/prompts.py` | `AGGREGATE_SYSTEM` 七段与结果验证段要求 |
| `tests/unit_tests/test_agents_result_verification.py` | 新增 27 条纯函数验证器测试 |
| `tests/unit_tests/test_result_service.py` | 新增 2 条结构化 verification / 不绿灯 / 兜底报告测试 |
| `tests/unit_tests/test_orchestrated_dispatcher.py` | 新增 3 条 dispatcher：验证失败阻断+不泄露、失败不可被后续收口覆盖、并发收口幂等 |
| `tests/integration_tests/test_agents_result_verification.py` | 新增 6 条完整 `/api/chat` 链路场景测试（真实 FastAPI 应用 + SQLite + FakeAdapter/Stub 模型） |
| `docs/orchestrator/ARCHITECTURE.md` | §7 P6 验证层、§8 七段报告说明 |
| `docs/orchestrator/UNATTENDED-AUDIT.md` | P6 标为已处理，能力清单更新 |
| `docs/reports/AGENTS_RESULT_VERIFICATION_REPORT.md` | 本报告 |
| `artifacts/agents-result-verification/` | 证据目录（日志/首次失败/安全审计/差异/最终状态） |

Gate commit 明细：前置 flaky 复用 2 提交（`2e1c8da`、`e65b4c9`）→ 功能提交 `8316c63` → 测试提交 `b9b1cc4` → 文档/证据提交（最终 HEAD）。

## 三、测试方案与真实执行结果

### 单元测试（27 条，`tests/unit_tests/test_agents_result_verification.py`）
覆盖：4 种已知能力（下划线 + 点号写法共 8 组）正确输出 PASS；空输出 FAIL；错误内容 FAIL（无百分比/过短/无关键字段/无分支/纯空白）；`exit_code` 非 0 FAIL；未知能力通用规则（有效输出/短有效输出/空输出/带 artifacts 空输出/空白 artifacts/非零退出码）；`_ALLOW_EMPTY_OUTPUT` 能力；meta 不泄露；Local `verify_plan` 行为不变；suspicious 仍作为附加信号。
另在 `test_result_service.py` 新增 2 条（verification 三字段契约、completed 但验证失败不绿灯 + 兜底七段报告）；`test_orchestrated_dispatcher.py` 新增 3 条（验证失败→下游 blocked + AgentRun 保留 + 敏感标记不进 error/事件/日志；失败终态不可被后续收口覆盖；并发收口幂等）。

### 集成测试（6 条，`tests/integration_tests/test_agents_result_verification.py`）
真实本地 FastAPI 应用（ASGI in-process，真实 SQLite 文件、真实路由/中间件/Dispatcher/ResultService/Aggregator 链路）+ FakeAdapter 与 Stub/FakeLLM（**不调用真实 LLM/付费 Agent**）：
1. 场景一：exit_code=0 + 无效 `system_info` 产出（"OK"）→ 子任务 failed、依赖项 blocked、任务 failed（非 succeeded）；报告含 `## 结果验证`、`被阻止交付`、`Agent 执行成功`；
2. 场景二：exit_code=0 + 有效磁盘信息 → 验证通过、任务 succeeded、timeline verification=`{passed:true, reason:"通过", check_name:"capability.disk.usage"}`；
3. 场景三：exit_code=0 + 有效 Git 状态（`On branch main / working tree clean`）→ 验证通过、任务 succeeded；
4. 场景四：exit_code=2（即使输出是合法磁盘信息）→ 不能 completed、任务 failed、AgentRun 保留 completed/exit_code=2；
5. 场景五：终态任务重复并发调度（`dispatch_orchestrated` ×2）→ 幂等、运行数不增、不再发布任何事件（并发重复收口幂等另由单测锁定：verification_failed 事件仅 1 次）；
6. 场景六：AgentRun 执行成功（completed, exit_code=0）但结果验证失败 → AgentRun 保留真实执行状态，Subtask=failed，任务 failed，结构化 verification.passed=false。

### 双版本门禁结果（真实 macOS 14.8.9 arm64）

| 检查 | Python 3.12.12 | Python 3.11.15 |
|---|---|---|
| `ruff check .` | PASS (exit 0) | PASS (exit 0) |
| `mypy --strict src/` | PASS（108 source files） | PASS（108 source files） |
| `codespell` | PASS (exit 0) | PASS (exit 0) |
| 新增单测 | 27 passed | 27 passed |
| 新增集成 | 6 passed | 6 passed |
| result_service/verifier 回归 | 36 passed | 36 passed |
| dispatcher/orchestrator/full_loop 回归 | 44 passed | 44 passed |
| 全量单元测试 | 514 passed | 514 passed |
| 全量集成测试 | 116 passed, 3 skipped | 116 passed, 3 skipped |
| 全量测试 | 630 passed, 3 skipped | 630 passed, 3 skipped |

说明：本轮新增测试首次运行有失败（详见「首次失败记录」），修正测试/实现后上述为修正后的正式门禁结果；没有用跳过测试获得通过，也没有用重跑成功覆盖首次失败。
**SKIPPED（3，不计为 PASS，与基线一致，均为环境/授权开关）**：
- `tests/integration_tests/test_hardening.py:241`：未提供 `XIAOXIAO_PG_URL`（PG 验证需显式开启）
- `tests/integration_tests/test_real_agent_smoke.py:73`、`:97`：设置 `XIAOXIAO_REAL_AGENT=1` 才跑真实 Agent（会真花钱、要联网）
**NOT RUN**：真实付费 LLM/CLI Agent 运行（规则不消耗额度）；真实生产 ECS/PG/用户数据验证（未连接）。

### Flaky 处理
- 实施前检查 `fix/flaky-full-loop-dispatch-race` 两个提交与 P6 基线（8e442cd）兼容性：`git apply --check` 对两个提交均 clean，无冲突，无需手改。
- 已 cherry-pick 至本分支（`2e1c8da`、`e65b4c9`），记录于 `logs/01_flaky_cherry_pick.txt`、`06_flaky_cherry_pick_compat.txt`；原修复分支未修改；原验证证据（反向 5/5 失败、修复后 50/50 通过）保留在 `05_existing_flaky_baseline_validation.md`。
- 加入该修复后，3.12 / 3.11 全量测试均 630 passed / 3 skipped，无 `test_auto_approved_task_dispatch_is_idempotent` 失败；P6 新增测试无 flaky 迹象（各门禁单次通过，且在两次全量中稳定通过）。

## 四、首次失败记录（已保留日志，未用重跑掩盖）

1. **result_service 新单测首次失败**（`logs/02_first_failure_result_service.txt`）
   - `test_structured_item_verification_fields_present`：`assert 'sub_...' in []` —— 测试只改了 `capability=disk_usage` 但任务目标仍是「完成一次改造」，既有 `suspicious_output_reason` 将磁盘输出标成与目标错配，故不在 verified；修正测试任务目标为磁盘查询。
   - `test_completed_but_verification_failed_is_not_greenlit`：`assert '百分比' in '未完成'` —— `unverified.reason` 原逻辑未覆盖「completed 但独立验证失败」；修正 `result_service` 在 completed 且验证未通过时优先取 `verification.reason`。
2. **dispatcher 新单测首次失败**（`logs/03_first_failure_dispatcher.txt`）
   - `assert 2 == 1`（`subtask_failed` 事件计数）——下游 blocked 子任务按既有规则也发布 `subtask_failed`；修正断言为 `subtask_failed=2`（`verification_failed=1` 不变）。
3. **集成测试首次失败**（`logs/04_first_failure_integration.txt`）
   - 场景一实际 succeeded：planner 对无字面证据的 `system_info` 做反向校验降级为 `general_task`；修正测试子任务标题/描述补齐能力证据词。
   - 场景三实际 failed：测试 Git 输出「未提交改动：无」命中既有 suspicious 正则被标为产出可疑；改用真实常见输出 `On branch main\nworking tree clean`。
   - 另修正测试中用计划 id `"s1"` 索引 timeline 的错误（实际子任务 id 是 `sub_...`）。

## 五、日志与安全审计

- **应用层日志捕获**（`logs/22_application_log_capture.txt`，`--log-cli-level=INFO`）：P6 失败告警固定为 `结果验证失败：check=<check_name> reason=<固定原因>`；敏感标记 `RESULT_VERIFY_SECRET_4c2d` / `AGENT_META_SECRET_7f3a` **零命中**。
- **全部门禁日志**（`logs/21_sensitive_marker_grep.txt`）：敏感标记 **0 行命中**。
- 单元测试断言：验证失败时 `subtask.error`、SSE 事件 message、`execution_logs` message 均不含原始产出敏感标记；`verify_agent_result` 的 outcome summary/reason/check_name 不含 meta 敏感标记。
- 新验证失败路径只输出固定检查项与固定原因，不写入 Agent 原始 output/meta；原有 `blocking_delivery_failure_reason` 分支的既有行为（错误里带截断原始产出，既有测试依赖）保持未改。
- **观察项 O1（既有基础设施，非 P6 新增）**：使用 `--log-cli-level=DEBUG` 时 `aiosqlite` 驱动会打印 SQL 参数，其中包含既有持久化字段 `agent_runs.output/meta`、`subtasks.result`（Agent 原始结果）与报告摘要；生产环境应保持 `LOG_LEVEL=INFO`（不启用 aiosqlite DEBUG SQL 参数日志）。本任务未修改全局日志配置。

## 六、已知观察项与边界

- **O1**：上述 DEBUG 级 aiosqlite SQL 参数日志（既有行为）；P6 新增日志/错误/事件/报告验证段均安全。
- **O2**：既有 `blocking_delivery_failure_reason` 错误路径仍带截断原始产出（≤400 字），为保持既有测试与排障语义未改；P6 新增验证失败路径不回显原始产出。建议后续独立专项收紧。
- **O3**：未知/通用能力（如 `code_analysis`/`code_edit`/`general_task`）的确定性验证只做 exit_code + 非空输出/产出文件（有 artifacts 时允许空 stdout），未设置任意统一长度阈值，避免把既有短有效交付（如「完成：s1」）误判；这些能力仍叠加既有 `suspicious_output_reason` 作为附加风险信号。已知 4 类本机能力（disk/system/git/file）有确定性内容断言。
- **O4**：集成测试通过真实 FastAPI 应用（ASGI in-process）执行完整路由/数据库/调度/汇总链路，使用 FakeAdapter/Stub LLM；未启动独立 TCP 端口，未调用真实付费 Agent。3 项环境/授权 SKIPPED 与真实付费 Agent NOT RUN 均不计为 PASS。
- **O5**：`top-level verification` 为向后兼容保留旧四键；新增的 `passed/reason/check_name` 位于每个子任务的 `timeline[].verification`（以及 `unverified[].check_name`）。

## 七、严格验收标准核对（12 项）

| # | 验收项 | 结果 | 证据 |
|---|---|---|---|
| 1 | Agents 模式拥有独立结果验证入口 | PASS | `verify_agent_result` + 单测/集成 |
| 2 | exit 0 但验证失败不能标记 COMPLETED | PASS | 集成场景一/六 + 单测 |
| 3 | 下游依赖正确阻断 | PASS | 场景一 + dispatcher 单测（blocked，无下游调用） |
| 4 | AgentRun 保留真实执行状态 | PASS | 单测/集成场景四/六（completed+exit0 不被覆盖） |
| 5 | Local 模式零回归 | PASS | `verify_plan` 未改；全量测试通过 |
| 6 | API 向后兼容 | PASS | `test_mobile_api_contract` + top-level 验证四键不变；全量通过 |
| 7 | 结构化报告完整 | PASS | 七段报告 + `## 结果验证` + 被阻止交付 + 区分执行成功/验证成功 |
| 8 | 敏感信息不泄露 | PASS（见 O1/O2 既有观察） | 应用日志/错误/事件/新报告段零命中 |
| 9 | Python 3.11/3.12 测试通过 | PASS | 两版本 630 passed, 3 skipped + ruff/mypy/codespell |
| 10 | 无新增状态机漏洞 | PASS | `expected_status` 条件迁移单测 + 全量状态机测试 |
| 11 | 并发及重复收口正确 | PASS | `test_concurrent_finalize_is_idempotent` + 重复收口不可覆盖失败 + 重复调度幂等 |
| 12 | 独立验证证据完整 | PASS | `artifacts/agents-result-verification/logs/` 全部日志/差异/首次失败/安全审计 |

## 八、最终结论

**PASS WITH OBSERVATIONS**（12 项严格验收标准全部满足；Obs O1/O2 为既有行为/非阻断，O3/O4/O5 为设计/测试边界说明）。

**建议进入 PR Ready 评审：是**（建议在 PR 描述中保留观察项 O1/O2 与 3 项 SKIPPED/真实付费 Agent NOT RUN 的说明；不自动创建 PR、不合并）。

## P6.1 结果证据可信度加固（2026-12-25）

本节为后续加固记录，覆盖并修正上文初版报告中「有 artifacts 路径即可支持空 stdout」的旧规则；上文保留为当时实现与验证记录。

- **退出码未知不再视为成功**：`exit_code=None` 表示没有可核验的进程退出状态，结果验证失败，检查项为 `exit_code.unknown`。本机 CLI / Host CLI 应提供真实退出码；不提供退出码的自定义 HTTP Agent 不能仅凭 completed 状态通过严格验证。
- **路径声明不等于交付证据**：当前 `artifacts: list[str]` 只承载 Agent/Host 声明的路径，未携带执行端校验结果。云端无法访问远端 Mac 工作区，因此路径字符串不再用于绕过空输出检查，也不再被视为 verified artifact。
- **通用能力的成功条件**：明确 `exit_code=0` 且有非空输出；仅保留显式允许空输出的能力白名单。短但非空的有效输出仍可通过，不引入任意长度门槛。
- **兼容性边界**：空 stdout + 文件改动的任务暂时不能靠路径声明通过；后续需设计执行端生成的可信文件证据（至少包含受限工作区内的规范相对路径、普通文件检查、大小与 SHA-256），并在协议中区分 claimed artifacts 与 verified evidence。云端不得对远端路径执行 `Path.exists()`。
- **回归测试**：新增单元测试覆盖伪造路径与未知退出码；新增调度集成测试，确认不存在的 artifact 路径不能让空输出的通用任务通过。
- **验证状态**：本 PR 的 Mac 本地测试矩阵尚未执行；在 WorkBuddy/Hermes 回传测试证据前，PR 保持 Draft，不宣称验证通过。
