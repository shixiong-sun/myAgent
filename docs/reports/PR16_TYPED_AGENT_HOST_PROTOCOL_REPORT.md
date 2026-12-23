# PR #16 typed Agent Host protocol — 独立验证报告（第一轮）

- 仓库：https://github.com/shixiong-sun/myAgent
- PR：https://github.com/shixiong-sun/myAgent/pull/16（验证时为 **Draft**，未转 Ready，未合并）
- 生产分支：`feat/typed-agent-host-protocol-20261221`
- **生产 HEAD 校验**：`gh pr view 16` headRefOid = `refs/pull/16/head` = `git rev-parse HEAD` = **`289dc754cb46b9b931ee3c11cb0e42aaadcd5a87`**（三处一致，未用旧提交代替）
- Base（PR #12 分支）：`feat/agent-log-offline-spool-20261221` @ `5779f15c6529b528001ad2227f61e11cf7c5876e`（PR #12 分支远端 SHA 验证前后未变）
- main：`dce76297ec15a963e943ee26598eb7d37e8e90ed`（未修改）
- 独立验证分支：`test/pr16-typed-agent-host-protocol-20261224`（worktree `~/myAgent-pr16`，从生产 HEAD 检出；**未在 `feat/typed-agent-host-protocol-20261221` 上做任何测试或修改**）
- 验证时间：2026-12-24 02:39–03:0x（Asia/Shanghai）
- 环境：macOS 14.8.9（M1 arm64，真实 Mac）；Python 3.12.12；ruff 0.15.5；mypy 1.19.1；pydantic 2.12.5；fastapi 0.165.0；uvicorn 0.41.0；websockets 16.0；sqlalchemy 2.1.9；真实 SQLite（云端库 + 执行器 spool 独立文件）；测试令牌/设备令牌均为本地临时测试值，证据入库前已替换为 `<TEST_API_TOKEN>` / `<TEST_DEVICE_TOKEN>`；未连接任何生产环境或真实用户数据。
- 证据：`artifacts/pr16-typed-agent-host-protocol/round1/`（见 §十）

## 最终结论

**PASS WITH OBSERVATIONS**（建议可进入 Ready for review；8 条不阻断观察项 + 1 条非本 PR 引入的既有连接层缺陷 + 1 个既有 flaky 测试；无阻断项）

- 协议严格性、类型边界、消息隔离、真实 Mac E2E A–F、新旧兼容矩阵、质量门禁、安全语义均获实测通过。
- 唯一 FAIL 是既有 flaky 集成用例 `test_auto_approved_task_dispatch_is_idempotent`：PR #12 base 同样复现（base 隔离 3/10 失败，PR #16 隔离 6/10 失败），PR #16 不触碰调度器代码 → **判定为既有问题，非本 PR 引入**（§六）。
- 发现 1 条**既有**连接层缺陷（非 JSON 文本帧关闭设备 WebSocket 连接），已在 PR #12 base 云上复现同行为（§七 O1）。
- **未修改 PR #16 生产分支、未修改 main、未合并 PR、未转 Ready。**

### 状态计数

| 组 | PASS | FAIL | BLOCKED | NOT RUN | 说明 |
|---|---|---|---|---|---|
| 协议模型/边界/隔离探针（50 断言） | 50 | 0 | 0 | 0 | `probe_protocol.py` |
| 安全语义探针（9 断言） | 9 | 0 | 0 | 0 | `probe_security16.py` |
| 真实 Mac E2E A–F（6 场景） | 6 | 0 | 0 | 0 | 真实 uvicorn + 真实执行器子进程 + 真实 spool + 真实 WS 代理 |
| 兼容矩阵（3 组合） | 3 | 0 | 0 | 0 | 新+新、旧云+新 Mac、新云+旧 Mac |
| 质量门禁（首次运行） | 5（ruff/mypy/codespell/protocol+broker/unit） + integration | 1（full，既有 flaky） | 0 | 0 | integration 首次 110 passed, 3 skipped |
| flaky 对照（隔离 20 次 + 重跑 5 次） | PR16 4/10、base 7/10 通过 | PR16 6/10、base 3/10 失败 | 0 | 0 | 同一既有 flaky 用例，两边都失败 |
| CI（该 SHA 已有 run） | 2 job（3.11 / 3.12） | 0 | 0 | 0 | run 50834257806 |

---

## 一、验证环境与 SHA（`logs/00_environment.txt`）

```
=== branch ===
test/pr16-typed-agent-host-protocol-20261224
=== HEAD ===
289dc754cb46b9b931ee3c11cb0e42aaadcd5a87
=== PR16 head (gh) ===
289dc754cb46b9b931ee3c11cb0e42aaadcd5a87 feat/typed-agent-host-protocol-20261221 base=feat/agent-log-offline-spool-20261221 draft=true
=== refs/pull/16/head ===
289dc754cb46b9b931ee3c11cb0e42aaadcd5a87	refs/pull/16/head
=== PR12 base ===
5779f15c6529b528001ad2227f61e11cf7c5876e
=== main ===
dce76297ec15a963e943ee26598eb7d37e8e90ed
=== git status ===
(end)
=== python ===
Python 3.12.12
=== system ===
macOS 14.8.9 (23J631) arm64
=== deps ===
ruff 0.15.5 / mypy 1.19.1 / pydantic 2.12.5 / fastapi 0.165.0 / uvicorn 0.41.0 / websockets 16.0 / sqlalchemy 2.1.9
```

PR #16 相对 base `5779f15c` 改动：9 个文件（`schemas/messages.py`、`api/routes/ws.py`、`agents/adapters/host.py`、`agents/base.py`、`executor/client.py`、`executor/host_runner.py`、`tests/unit_tests/test_agent_protocol.py`、`tests/unit_tests/test_agent_broker.py`、`docs/architecture-reuse/SOURCE_INSPIRATION.md`），核心是把 8 种 `agent.*` payload 改成 strict pydantic 模型（`extra=forbid`、`strict=True`）。

---

## 二、协议代码审查（§四 12 项）

| # | 审查点 | 结论 | 文件/行号与依据 |
|---|---|---|---|
| 1 | Pydantic 消息模型是否真正严格 | 通过 | `src/agent/schemas/messages.py:156` `_StrictAgentPayload(BaseModel)`：`ConfigDict(extra="forbid", strict=True)`；8 个 `Agent*Payload` 全部继承它（162/183/196/201/206/210/217/226 行） |
| 2 | 未知字段是否拒绝 | 通过 | 同上 `extra="forbid"`；探针 `payload_*` 全部验证 `unknown_rejected=True`；`ws.py:216-232` 中 `AgentStartedPayload`/`AgentStartedPayload` 拒绝未知字段实测连接存活 |
| 3 | 必填字段是否完整 | 通过 | `AgentRunPayload` 必填 `run_id/agent_id`（min_length=1）；`AgentEventPayload` 必填 `run_id/message`；`AgentCancelPayload.run_id`、`AgentLogAckPayload.log_id`、`AgentFailedPayload.run_id/error` 均必填且 min_length=1；探针对每个必填字段逐一删除均被拒 |
| 4 | 字段类型是否严格 | 通过 | strict 模式下 `run_id:123`、`log_id:5`、`exit_code:"0"`、`artifacts:"a.txt"`/`[1]`、`meta:[]`、`context:[]`、`trace_context:{"a":1}` 全部拒绝（probe 断言） |
| 5 | `stopped` 是否始终真 bool | 通过 | `messages.py:230 stopped: bool`（strict）；`True/False` 接受，`"true"/1/"false"/0/None` 全拒；`ws.py:329-333` 校验失败只记日志并 return，不调用 `resolve_cancel`；探针 `cancelled_*` 与真实 WS 场景 D 验证 |
| 6 | `timeout_seconds` 小数/0/负数/字符串 | **通过 + 观察** | `messages.py:171 timeout_seconds: int | float = Field(default=0, ge=0)`：`0.05/0.5/1/1.0/120` 接受并原样保留（`0.05` → `0.05`）；`-1/-0.1/"1"/"0.05"/True` 拒绝；**0 被接受**（ge=0），见 O2；`host_runner.py:427` `float(payload.get(...) or 0)` 保留小数（对比 base `int(...)` 截断，见 §五 old-Mac 证据） |
| 7 | `trace_context` 正确传递 | **观察** | `messages.py:175 trace_context: dict[str,str] | None`：模型接受并 JSON 往返保留；`grep -rn trace_context src/` 仅此 1 处出现（`logs/10_code_refs.txt`）→ 云端不写入、HostRunner/适配器不消费，属预留字段（O6） |
| 8 | Broker Future 是否可能永不结束 | 通过 | 超时由 `loop.call_later` 置 `TimeoutError`（`broker_future_ends_on_timeout`）；取消等待由 `CANCEL_ACK_TIMEOUT_SECONDS=5` 限界（与 PR12 一致）；畸形 completed 后仍按时结束（`future_still_ends_after_malformed`） |
| 9 | 消息异常是否污染同一 WS 连接 | **既有缺陷（非本 PR）** | JSON 帧异常被 `ws.py:220/292/311/330` 捕获只记日志；但**非 JSON 文本帧**在 `ws.py:413 websocket.receive_json()` 抛 JSONDecodeError 未被捕获，直接结束该设备连接（O1；PR12 base 同行为）。云端进程不受影响、可重连（`reconnect_after_non_json_ok=true`） |
| 10 | 取消确认是否可靠 | 通过 | 真实取消场景 C：`agent.cancel` payload `{"run_id": ...}`；真实进程树（sh+sleep）被终止；回执 `{"run_id","stopped":true}`（bool）；错误设备/错误 run/字符串 stopped 均无法提前结算（probe + 场景 D） |
| 11 | spool ACK 是否可能错误确认未持久化消息 | 通过 | `ws.py:236-269` 仍为 `record_audit` 成功后的 else 分支才发 `AGENT_LOG_ACK`；客户端 `client.py:213` 用 `AgentLogAckPayload` 严格校验，非法 ACK（空 log_id/数字/未知字段/{}）不删除 spool（`invalid_ack_does_not_delete_spool`），合法 ACK 才删除；真实场景 F 重连后 spool 78→0 |
| 12 | 进程退出/取消/回执一致性 | 通过 | 场景 C 真实进程树消失、终态 cancelled、未伪造 completed；场景 B 非法 payload 不拉起适配器/子进程；`host_runner.py:180-183` 校验失败仅 WARNING、带 `meta.protocol_error=true` 回 `agent.failed`（合法 run_id 时） |

---

## 三、协议专项测试（`probe_protocol.py`：50/50 PASS）

- 8 种 payload（`agent.run / agent.cancel / agent.log_ack / agent.started / agent.log / agent.completed / agent.failed / agent.cancelled`）逐一验证：合法 JSON 往返一致、未知字段拒绝、逐必填字段缺失拒绝、非法类型拒绝、必填字符串空字符串拒绝、可选字符串空串允许、`WsEnvelope` 未知 type / 缺 type / payload 非 dict 拒绝、全部 `MessageType` 枚举值可解析。
- **类型边界全表**（`probes/protocol.json` 的 `type_boundaries`）：
  - `stopped=True/False` 接受；`stopped="true"/1/"false"/0/None` 拒绝。
  - `timeout_seconds=0.05/0.5/1/1.0/120` 接受并原值保留；`0` **接受**（值 0）；`-1/-0.1/"1"/"0.05"/True` 拒绝。
  - `host_runner._build_request` 保留 `0.05` 为 `0.05`（`host_runner_build_request_preserves_fractional_timeout`）。
- **消息隔离（真实 WS，场景 D）**：逐帧独立连接发送 8 类畸形帧——`unknown_message_type`、`completed_missing_run_id`、`cancelled_string_stopped`、`cancelled_int_stopped`、`log_missing_run_id`、`started_unknown_field`、`failed_missing_error` **全部 7 类仍保持连接存活**，畸形帧不提前结算 Broker Future/Cancel Future，随后同连接的合法 `agent.log` 被 broker 收到、合法 `agent.cancelled(stopped=true)` 正确结算；仅 `non_json_text` 一类关闭整条连接（O1）。
- 客户端校验（`client_protocol_checks`）：非法 `agent.log_ack` 不删 spool；非法 `agent.cancel` 不创建取消协程；畸形 `agent.run` 不构建适配器，带合法 run_id 时回 `agent.failed(error="...不符合协议...", meta.protocol_error=true)`，之后同一 runner 处理合法 run 成功。
- Broker/安全语义（`probe_protocol.py` + `probe_security16.py`，共 59 断言全 PASS）：畸形消息不解除 future；取消后迟到 `agent.completed` 被拒（`late_completed_after_cancel_not_applied`）；终态不可覆盖（`terminal_result_not_overwritten`）；错误 run/错误设备取消回执被拒；未来超时一定会结束。

---

## 四、真实 Mac 端到端测试（A–F，真实 macOS / uvicorn / ExecutorClient / HostRunner / SQLite spool / Agent 子进程）

架构：真实 `uvicorn` 云端（进程内真实 FastAPI app + 真实 SQLite 云端库）+ 真实 `python -m agent.executor` 子进程（真实 WebSocket 客户端，真实 SQLite spool）+ 真实 CLI 子进程（仓库拷贝中白名单命令 `hermes` 替换为可控 stub）+ 真实 WebSocket 中继代理（可断连、丢 ACK、向执行器注入云端下行帧）。所有场景 `result.json` + `executor.log` 在 `artifacts/.../scenarios16/`。

| 场景 | 结果 | 关键实测 |
|---|---|---|
| **A 正常执行** | PASS | 真实任务 `succeeded`，subtask `completed`，run `completed exit_code=0`；云端 `execution_logs` 带 `source_event_id` 63 行、`duplicate_groups=0`；代理观测到合法 `agent.run`→`agent.started`→`agent.log`×63→`agent.completed`(含 `output/exit_code/artifacts/meta`)；spool 最终 0；无协议错误日志 |
| **B 非法 Run 消息** | PASS | 向真实执行器注入 5 条非法 `agent.run`（未知字段、`timeout_seconds="30"`、`timeout_seconds=-1`、缺 `run_id`、空 `run_id`）：**未启动任何 stub 子进程**（pgrep 空）、`agent.started` 0 条；3 条带合法 run_id 的收到 `agent.failed`（error 含「不符合协议」+ `meta.protocol_error=true`）；缺/空 run_id 仅本地告警；随后合法任务照常 `succeeded`、云端 10 条带 `source_event_id` 日志、`duplicate_groups=0` |
| **C 真实取消** | PASS | 真实长跑子进程 `sh→sleep 60`：取消前进程存在、取消延迟 **0.1s** 任务转 `cancelled`；代理记录 `agent.cancel` payload `{"run_id": ...}`；回执 `agent.cancelled` payload `{"run_id","stopped":true}` 且 `stopped` 为 JSON bool；`pgrep` stub/sleep **0 个残留**；run/subtask 终态 `cancelled`，未伪造成功 |
| **D 畸形消息隔离** | PASS（含 O1 观察） | 7 类 JSON 畸形帧均不关闭连接、不提前结算、后续合法 log/cancel 正常；非 JSON 文本帧关闭该设备连接（既有，见 O1）；断连后可重连（`reconnect_after_non_json_ok=true`） |
| **E 小数超时** | PASS | 真实执行器接收合法 `agent.run`：`timeout_seconds=0.05` → 实测 1.06s 失败，错误「执行超时（**0.05** 秒），已终止进程」；`0.5` → 1.05s「（0.5 秒）」；`1.5` → 1.58s「（1.5 秒）」；小数在协议与错误文案中完整保留（子进程等待下限见 O3） |
| **F 断线重连与 spool ACK** | PASS | 前 6 条正常 ACK 后切「丢 ACK + 断网」：离线期 spool 稳定在 78 条（已 ACK 的 6 条已删除）；恢复后 78 条全部补传、`resent_ids_count=78`，**重发集合不含任何断网前已 ACK 的 log_id**（`resent_pre_acked_ids=[]`）、全部来自离线 spool；云端最终 `rows_with_source_event_id=84 / distinct=84 / duplicate_groups=0`；spool 归零、无缺失 |

---

## 五、兼容性矩阵（§七）

| 组合 | 结果 | 证据 | 说明 |
|---|---|---|---|
| 新云端(PR16) + 新 Mac(PR16) | PASS | 场景 A | 全链路 63 日志、completed、succeeded、无重复 |
| 旧云端(PR12 `5779f15c`) + 新 Mac(PR16) | PASS | `compat/oldcloud_newmac/` | 任务 `succeeded`，42 条带 id 日志、duplicate 0、旧云端 ACK 42、新执行器无「不符合协议」日志；旧云端 `agent.run` 无 `trace_context`、新 Mac 严格模型接受其缺省字段 |
| 新云端(PR16) + 旧 Mac(PR12 `5779f15c`) | PASS | `compat/newcloud_oldmac/` | 任务 `succeeded`，42 条带 id 日志、duplicate 0、新云端严格模型接受旧 Mac 的 started/log/completed 载荷（旧 Mac completed 无多余字段，严格模型全部接受） |
| 旧/新差异实测（补充） | 观察 | `compat/D_oldcloud_result.json`、`compat/E_oldmac_result.json` | ① 旧云端把 `stopped="true"` / `stopped=1` / `failed 缺 error` 用 `bool()`/宽松解析，实测**提前结算取消/失败 Future**（`malformed_early_cancel_settle=true`）；PR16 严格模型已拒绝这些载荷（场景 D `malformed_early_cancel_settle=false`）。② 旧 Mac 对 `0.05/0.5` 截断为 0 并回退默认超时（15s 内无超时回执）、`1.5` 截断为 1（错误「执行超时（1 秒）」）；PR16 已修复（场景 E）。③ 非 JSON 帧关连在旧云端同样发生（既有行为） |

---

## 六、质量门禁（§八）

工作目录 `~/myAgent-pr16`（`.venv` Python 3.12.12，`PYTHONPATH=src`）：

| # | 命令 | 退出码 | 结果 | 日志 |
|---|---|---|---|---|
| 1 | `ruff check .` | 0 | `All checks passed!` | `logs/01_ruff.txt` |
| 2 | `mypy --strict src/` | 0 | `Success: no issues found in 108 source files` | `logs/02_mypy.txt` |
| 3 | `uvx codespell --ignore-words=.codespellignore README.md src/` | 0 | 无输出 | `logs/03_codespell.txt` |
| 4 | `pytest tests/unit_tests/test_agent_protocol.py tests/unit_tests/test_agent_broker.py -q` | 0 | **30 passed** | `logs/04_protocol_broker_tests.txt` |
| 5 | `pytest tests/unit_tests -q` | 0 | **477 passed** | `logs/05_unit_tests.txt` |
| 6 | `pytest tests/integration_tests -q` | 0 | **110 passed, 3 skipped**（首次即通过） | `logs/06_integration_tests.txt` |
| 7 | `pytest tests -q`（首次） | **1** | **1 failed, 586 passed, 3 skipped** | `logs/07_full_suite.txt` |

唯一失败用例：`tests/integration_tests/test_full_loop.py::test_auto_approved_task_dispatch_is_idempotent`（断言 `detail.json()["status"] in {"running","verifying","succeeded"}` 处失败，dispatch 竞态导致终态过早/不一致）。

### flaky 归因（按 §八 要求：单独复跑 ≥3、在 PR #12 base 同测、比较、不以重跑成功抹掉失败）

| 项 | PR #16 (`289dc754`) | PR #12 base (`5779f15c`) |
|---|---|---|
| 该用例隔离 10 次 | **4 通过 / 6 失败**（失败均 ~16s 超时/断言失败；`logs/22_flake_isolated_PR16.txt`） | **7 通过 / 3 失败**（`logs/23_flake_isolated_PR12BASE.txt`） |
| integration 重跑 3 次 | 2 次通过（110 passed, 3 skipped）、1 次同用例失败（`logs/24_integration_rerun_1..3.txt`） | — |
| full 重跑 2 次 | 1 次同用例失败、1 次通过（587 passed, 3 skipped）（`logs/25_full_rerun_1..2.txt`） | — |

**结论**：PR #12 base 上同一用例同样失败（3/10），PR #16 未触碰 `services/dispatcher*` 与 `test_full_loop.py`；失败是既有调度竞态 flaky（此前 PR #12 验证也记录 PR 4/10、base 1/10），**非 PR #16 引入**；不把重跑通过当作首次失败不存在。SKIPPED 3 项（`test_hardening.py` 未设 `XIAOXIAO_PG_URL` ×1；`test_real_agent_smoke.py` 未设 `XIAOXIAO_REAL_AGENT=1` ×2）未计 PASS。

### CI（该 SHA 已有运行）
`gh pr checks 16`：run **50834257806**（`gh run view` headSha=`289dc754…`，event=pull_request，conclusion=**success**），`单元测试 (ubuntu-latest, 3.11)` **pass**（2m7s）、`单元测试 (ubuntu-latest, 3.12)` **pass**（1m32s）；PR 仍 Draft。

---

## 七、安全与故障审查（§九）+ 发现/观察项

| 编号 | 级别 | 内容 | 证据 | 是否本 PR 引入 / 建议 |
|---|---|---|---|---|
| **O1** | 低-中（既有缺陷） | **非 JSON 文本帧关闭整条设备 WebSocket 连接**：`ws.py:413 `await websocket.receive_json()` 未包 try/except，`JSONDecodeError` 沿出 `executor_gateway`，连接被直接结束（该设备日志「执行器断开/设备下线」）；云端进程与其他任务不受影响，设备可重连。JSON 层面的畸形帧（未知 type / 非法 payload）均已正确隔离 | 场景 D（`non_json_frame_closes_connection=true`，`reconnect_after_non_json_ok=true`）；旧云同理（`compat/D_oldcloud_result.json`）；`logs/10_code_refs.txt` 行号 | **非 PR16 引入**（PR12 base 相同代码）；建议把 `receive_json` 包进 try/except（`json.JSONDecodeError/WebSocketDisconnect`）并只 warning 不中断 |
| O2 | 信息 | `timeout_seconds=0` 被 schema 接受（`ge=0`）；任务书要求核对「是否拒绝 0」，实际行为是**接受 0**。下游 `host_runner` 会保留 0，CLI 适配器按 `max(1,0)=1s` 等待；不会回退默认长超时（旧版会） | `probes/protocol.json` `observation_timeout_zero`；场景 E | 设计取舍；若希望 0 视为非法，可把 `ge=0` 改为 `gt=0`（与 `timeout_seconds or 0` 语义一致） |
| O3 | 信息 | CLI 适配器对子进程等待使用 `max(1, req.timeout_seconds)` 下限（既有实现，`agents/adapters/cli.py`），因此协议合法的 `0.05/0.5` 秒实际等待约 1 秒；错误文案与请求对象仍保留小数 | 场景 E（1.06s / 1.05s / 1.58s，文案 0.05/0.5/1.5） | 既有行为，可接受；如需要亚秒超时需同时调整适配器下限 |
| O4 | 低 | 校验失败日志会回显被拒绝字段的原值：pydantic ValidationError 文本含 `input_value='…'`，`host_runner.py:183` 以 WARNING 整段记录。若坏 `agent.run` 载荷包含敏感文本（如 prompt/context），会写入本地执行器日志（未外发） | `probes/security16.json` `observation_validation_error_log_leak`（`rejected_field_value_logged=true`） | 非阻断；建议日志只记错误类型与字段名，或截断/脱敏 `input_value` |
| O5 | 低 | 协议模型对 `message/output/meta/context` 无 `max_length`，500KB 字段可被校验通过；实际靠 WebSocket/HTTP 传输层上限（uvicorn/websockets 默认）保护 | `probes/security16.json` `observation_payload_size_limits` | 非阻断；可在协议层加长度上限与错误分类 |
| O6 | 信息 | `trace_context` 仅存在于 schema（`messages.py:175`），云端不填充、执行器不消费；模型层 JSON 往返保留正确 | `logs/10_code_refs.txt`（全仓库仅 1 处引用）；`payload_agent.run` round-trip | 预留字段；若用于链路追踪需另开任务接线 |
| O7 | 信息（既有 flaky） | `test_auto_approved_task_dispatch_is_idempotent` 在 PR16（6/10）与 base（3/10）均失败，属调度竞态既有问题 | §六 | 非本 PR；已有独立修复分支 `fix/flaky-full-loop-dispatch-race` |
| O8 | 信息 | 兼容性：旧 Mac `<1s` 超时被截断为 0 并回退默认超时、旧云端把非 bool `stopped` 强转真值——都是 PR16 已修复的旧行为 | §五 | 升级建议：云端与执行器同批升级，避免旧端截断小数超时/宽松 cancelled |

安全审查逐项结论：
- 非法协议消息**不能**启动任务（B + probe：无适配器构建、无子进程、无 started）。
- Broker Future 不会永久悬挂（超时一定结束；取消等待 CANCEL_ACK_TIMEOUT 限界）。
- 取消回执不能提前成功（错误设备/错误 run/字符串 stopped/数字 stopped 均拒；真实取消验证真实进程树已停）。
- 子进程不会残留（场景 C pgrep 0 匹配；B 未拉起）。
- spool 不会提前 ACK（仅 `record_audit` 成功后发 ACK；非法 ACK 不删 spool；F 重连 78→0 且无重复）。
- WebSocket 异常只影响该设备连接（JSON 畸形帧完全隔离；非 JSON 帧断开单设备，服务与其他任务不受影响）。
- 类型校验无绕过（strict 模式 bool/int/str 严格；未见 `bool()` 强转残留于回执路径）。
- 终态不被后续消息覆盖（probe：`terminal_result_not_overwritten`、`late_completed_after_cancel_not_applied`）。
- 错误日志敏感信息：未发现令牌泄漏（对全部日志/证据 `grep` 测试令牌为空）；仅 O4 的校验错误回显风险。

---

## 八、NOT RUN / BLOCKED

| 项目 | 状态 | 原因 |
|---|---|---|
| 真实云端生产环境兼容性（生产 PostgreSQL / 生产 ECS） | NOT RUN | 未触碰生产环境；兼容矩阵使用两个提交在本地真实 uvicorn+SQLite 上实测 |
| 新旧版本同时跨网络部署（不同机器的旧/新组合） | NOT RUN | 以本地同机双版本 worktree 实测替代，已覆盖协议层面双向兼容 |
| 跨大版本消息版本号协商 | NOT RUN | 协议中目前无版本字段（`WsEnvelope` 无 version），仅字段级兼容已验证 |

---

## 九、结论对照任务验收

- 协议模型严格性/类型边界/隔离：PASS（50 断言 + 场景 D）。
- 真实 Mac E2E A–F：全部 PASS（A 正常 / B 非法 run / C 取消 / D 畸形隔离 / E 小数超时 / F 断线重连 spool ACK）。
- 兼容性：新+新、旧云+新 Mac、新云+旧 Mac 全部 PASS。
- 质量门禁：ruff/mypy/codespell/protocol+broker/unit/integration 全 PASS；full 首次仅既有 flaky 失败，已做 base 对照并归因。
- 安全审查：全部通过，发现 1 条既有连接层缺陷（O1）与若干观察项，均不阻断。
- 最终：**PASS WITH OBSERVATIONS**；PR #16 保持在 Draft 由维护者决定是否转 Ready。

---

## 十、证据索引（`artifacts/pr16-typed-agent-host-protocol/round1/`，55 个文件）

- `logs/00_environment.txt`（分支/HEAD/PR head/refs/base/main/python/system/deps/时间）
- `logs/01_ruff.txt`、`02_mypy.txt`、`03_codespell.txt`、`04_protocol_broker_tests.txt`、`05_unit_tests.txt`、`06_integration_tests.txt`、`07_full_suite.txt`
- `logs/08_probe_protocol.txt`、`09_probe_security16.txt`、`10_code_refs.txt`
- `logs/1A_scenario_A.txt` … `1F_scenario_F.txt`（每个场景命令输出 + 退出码）
- `logs/20_compat_oldcloud_newmac.txt`、`21_compat_newcloud_oldmac.txt`、`20a/21a` 首次尝试（脚本状态判定笔误，保留原样）、`26_oldcloud_scenario_D.txt`、`27_oldmac_scenario_E.txt`
- `logs/22_flake_isolated_PR16.txt`、`23_flake_isolated_PR12BASE.txt`、`24_integration_rerun_1..3.txt`、`24_rerun_summary.txt`、`25_full_rerun_1..2.txt`
- `probes/protocol.json`（50 断言 + 类型边界全表 + timeout=0 观察）、`probes/security16.json`（9 断言 + 2 观察）
- `scenarios16/{A_normal,B_invalid_run,C_cancel,D_malformed_isolation,E_fractional_timeout,F_reconnect_spool}/{result.json,executor.log}`（D 另含 `registered.json`、`reconnect_registered.json`）
- `compat/{oldcloud_newmac,newcloud_oldmac}/{result.json,executor.log}` 及 `compat/{D_oldcloud_result.json,D_new_cloud_result.json,E_oldmac_result.json,E_new_mac_result.json,E_oldmac_executor.log}`
- `scripts/`：`harness.py`、`scenarios_16.py`、`compat16.py`、`probe_protocol.py`、`probe_security16.py`（可复跑；测试令牌已替换为 `<TEST_API_TOKEN>`/`<TEST_DEVICE_TOKEN>` 占位符，复跑时需自设）

所有日志/证据已脱敏（测试令牌已替换或不出现在日志中，扫描确认）；未包含 `.env`、真实密钥或生产数据。本报告与证据仅提交到独立验证分支 `test/pr16-typed-agent-host-protocol-20261224`。
