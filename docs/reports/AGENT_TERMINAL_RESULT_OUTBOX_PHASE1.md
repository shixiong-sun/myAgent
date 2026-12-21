# Agent 终态结果持久化 Outbox — Phase 1 交付报告

- 分支：`feat/agent-terminal-result-outbox-20261221`
- 基线提交：`cbc9354`（docs(architecture): specify durable agent terminal result delivery）
- 范围：仅 Mac 执行端本地 Outbox / ACK 接收 / 重连补传；云端 Inbox 与云端 ACK 发送端属 Phase 2，未实现。
- 投递语义：**at-least-once delivery + 稳定 result_id（供云端幂等去重）**；不声称网络层 exactly-once。

---

## 1. 实际修改文件

| 文件 | 类型 | 修改原因 |
|---|---|---|
| `src/agent/executor/log_spool.py` | 修改 | 抽出 `SqliteSpool` 基类（短连接、WAL、busy_timeout、自动建目录、`autocommit` 模式），供日志 spool 与终态 outbox 共用；`AgentLogSpool` 行为与表结构保持不变（含 `sent_at` 迁移与索引）。 |
| `src/agent/executor/result_outbox.py` | 新增 | `AgentTerminalResultOutbox`：独立表 `agent_terminal_result_outbox`，事务入队（`BEGIN IMMEDIATE` + 同 run 查重复用 `result_id`）、`pending` 分页查询（按 `created_at` 排序、重试间隔过滤）、`record_attempt` / `mark_sent` / `reset_inflight` / `acknowledge` / `count` / `oldest_pending_age_seconds`。 |
| `src/agent/executor/host_runner.py` | 修改 | 终态结果改走 `_deliver_terminal`：先写本地 outbox 才能发送；落库失败记录错误并放弃发送；发送失败只记警告、保留本地；成功只标记 `sent_at`。新增 outbox 访问口（`pending_results` / `mark_result_attempt` / `mark_result_sent` / `acknowledge_result` / `reset_pending_result_sends` / `pending_result_count` / `get_result` / `pending_result_oldest_age_seconds`）。`_send_failed` 增加 `agent_id` / `subtask_id` 可选参数，调用点补齐。 |
| `src/agent/executor/client.py` | 修改 | `device.registered` 后重置并自动补传（`_flush_pending_results`）；断线时取消补传任务；心跳周期在存在超时未确认结果时触发补传；新增 `agent.result_ack` 下行处理（严格校验、异常保留记录）；同连接内 30 秒重试间隔避免高频重复发送。 |
| `src/agent/schemas/enums.py` | 修改 | 新增 `MessageType.AGENT_RESULT_ACK = "agent.result_ack"`。 |
| `src/agent/schemas/messages.py` | 修改 | `AgentCompletedPayload` / `AgentFailedPayload` 增加可选 `result_id: str \| None`（`min_length=1`），老客户端不传仍合法；新增严格模型 `AgentResultAckPayload(result_id)`（`extra="forbid"`, `strict=True`）。 |
| `tests/unit_tests/test_result_outbox.py` | 新增 | 18 个测试：本地持久化、进程重启、网络故障、ACK 语义、并发、协议兼容、与日志 spool 共存、重试间隔。 |
| `docs/architecture-reuse/SOURCE_INSPIRATION.md` | 修改 | 记录本轮开源借鉴来源、许可证核对、复用边界。 |
| `docs/architecture-reuse/AGENT_TERMINAL_RESULT_OUTBOX.md` | 修改 | 状态标注 Phase 1 已实现、云端属 Phase 2。 |
| `docs/reports/AGENT_TERMINAL_RESULT_OUTBOX_PHASE1.md` | 新增 | 本交付报告。 |

未修改：`main` 分支、`src/agent/api/routes/ws.py`（云端路由）、任务取消状态机、调度/Agent 选择/执行逻辑、`AgentLogSpool` 既有接口语义。

---

## 2. 实际实现功能

### 2.1 持久化（任务 1）

- `AgentTerminalResultOutbox` 继承 `SqliteSpool`，与 `AgentLogSpool` 复用同一个 SQLite 文件（`settings.idempotency_db_path`）、同一套短连接/WAL/busy_timeout 管理；表 `agent_terminal_result_outbox` 独立，不影响 `agent_log_spool` 数据。
- 字段：`result_id`（主键）、`run_id`（UNIQUE）、`task_id`、`subtask_id`、`agent_id`、`status`（completed/failed）、`message_type`、`payload`（完整 JSON，含 `result_id`）、`error`、`created_at`、`retry_count`、`last_attempt_at`、`sent_at`。没有重复保存可从 payload 推导的 `output` 等字段，只保存完整原始 payload 一封 + 索引所需的列。
- 写入在一个显式事务中完成：`BEGIN IMMEDIATE` → 按 `run_id` 查重 → 无则生成 `uuid4().hex` 作为 `result_id` 并写入 payload → `COMMIT`；任何异常 `ROLLBACK` 后抛出。
- `HostRunner._deliver_terminal`：先 `enqueue`，**成功后才 `send`**；`sqlite3.Error` 等异常时 `logger.error("终态结果本地持久化失败，放弃发送…")` 并直接返回，不发送、不假装成功。
- 稳定 ID：同一 run 重复入队返回原记录（`deduplicated=True`），不会生成第二个 `result_id`；重试/重连始终发送同一 stored payload。
- 并发：短连接 + WAL + `busy_timeout=5000` + `BEGIN IMMEDIATE`，多线程/多协程并发写入可串行化（见并发测试）。

### 2.2 待发送查询（任务 2）

- `pending(limit, retry_after_seconds)`：`WHERE sent_at IS NULL OR sent_at <= now - retry_after ORDER BY created_at, rowid LIMIT ?`，支持分批（上限 1000）、按创建时间排序、进程重启后从 SQLite 恢复（不依赖内存）。
- `ExecutorClient` 的补传循环每批 100 条，持续拉取直到为空。

### 2.3 ACK 删除（任务 3）

- 新增消息 `agent.result_ack`（`payload: {"result_id": "..."}`，严格模型，未知字段/空串被拒）。
- `ExecutorClient._on_message` 收到后：校验 → `get_result` + `acknowledge` → 只有 `DELETE ... WHERE result_id = ?` 命中才删除；未知/重复 ACK 返回 False，只记 warning，不抛异常、不误删。
- ACK 处理异常（测试里注入 `sqlite3.OperationalError`）被捕获，原记录保留。
- WebSocket `send` 成功只调用 `mark_sent` 写 `sent_at`，不删除；发送前调用 `record_attempt` 递增 `retry_count` 并更新 `last_attempt_at`。
- 未复用 `log_id` / `agent.log_ack` / `agent_log_spool` 表。
- 云端发送端未实现（符合任务约束）。

### 2.4 自动补传（任务 4）

- `device.registered`（首次连接/每次重连）→ `reset_pending_result_sends()` → 启动 `_flush_pending_results(websocket)` 后台任务；连接断开时在 `finally` 中取消并回收。
- 心跳循环（20s）发现 `pending_result_count() > 0` 且存在超过 30s 重试间隔的待发送记录、且补传任务空闲时，自动再启补传（处理 ACK 丢失）。
- 单条发送失败：记录 warning（含 result_id/run_id/task_id/attempts/异常）、保留数据、结束本批；不影响心跳与日志补传任务（独立 task），也不会让客户端崩溃。
- 同一连接发送成功后因 `sent_at` 过滤，30 秒内不会重复发送。
- 复用了现有日志补传的后台任务 + 重连生命周期模式，但终态结果有独立任务和独立表。

### 2.5 协议兼容（任务 5）

- `agent.completed` / `agent.failed` 业务字段不变，仅新增可选 `result_id`；新执行器总是携带，旧客户端不传仍通过校验。
- 新云端模型接受 `result_id` 并照旧交给 `AgentRunBroker`（未改云端路线代码）。
- 注意版本顺序：`_StrictAgentPayload` 是 `extra="forbid"`，旧云端代码会拒绝携带 `result_id` 的新执行器消息，因此部署时云端需先具备新 schema（见遗留问题）。

### 2.6 日志

新增日志均包含 `result_id / run_id / task_id / 操作类型 / 结果 / attempts(retry_count) / 异常原因`，不打印 `output` 等可能含敏感内容的执行结果：

| 场景 | 级别 | 消息前缀 |
|---|---|---|
| 已持久化 | info | `终态结果已持久化` |
| 重复入队复用 ID | warning | `终态结果重复入队，复用原 result_id` |
| 落库失败（放弃发送） | error | `终态结果本地持久化失败，放弃发送` |
| 发送成功等待 ACK | info | `终态结果发送成功，等待云端 ACK` |
| 发送失败保留本地 | warning | `终态结果发送失败，保留本地等待补传` |
| 重连补传 | info | `终态结果重连补传` / `终态结果补传已发送，等待云端 ACK` |
| 补传失败 | warning | `终态结果补传失败，保留本地记录` |
| 收到 ACK 并删除 | info | `终态结果收到 ACK 并删除本地记录`（带 run/task/status/attempts） |
| 未知/重复 ACK | warning | `收到未知或重复的终态结果 ACK，未删除任何记录` |
| ACK 处理异常 | error | `终态结果 ACK 处理失败，保留本地记录` |
| ACK 格式不合法 | warning | `忽略不符合协议的 agent.result_ack` |

---

## 3. 开源项目借鉴

实际研究与记录（详见 `docs/architecture-reuse/SOURCE_INSPIRATION.md` 新增章节）：

1. **AWS Prescriptive Guidance — Transactional outbox pattern**
   - 地址：https://docs.aws.amazon.com/prescriptive-guidance/latest/cloud-design-patterns/transactional-outbox.html
   - 许可证：文档（无源码复制）。
   - 借鉴：双写问题、事务回滚不得发消息、消费端按已处理消息 ID 幂等去重、通知顺序与写库顺序一致。
2. **effect-queue**（Transaction outbox + idempotent inbox over SQLite，Python，零依赖）
   - 地址：https://github.com/jamarius-fortson/effect-queue
   - 许可证：MIT（核对自仓库 `LICENSE`，Copyright (c) 2026 effect-queue contributors），与 myAgent 的 MIT 兼容。
   - 借鉴：`deliver, THEN mark sent` 的顺序约定、SQLite `WAL + BEGIN IMMEDIATE` 写事务串行化、明确声明「at-least-once + 幂等」而非 exactly-once。
   - 复用方式：**只借鉴设计，未复制任何源码文件**；实现基于 myAgent 已有 `AgentLogSpool` 的 SQLite 模式。
3. **Temporal Python SDK / OpenHands**（前序分支已记录在 `SOURCE_INSPIRATION.md`）：本轮不改取消状态机，保持「停止确认」语义。
4. **myAgent 自身既有实现**：日志离线 spool（`AgentLogSpool` 的 SQLite/WAL/重连/ACK 机制）、`_StrictAgentPayload` 协议边界、`ExecutorClient` 补传任务生命周期。

---

## 4. 测试结果

执行环境：macOS 14.8.9，Python 3.12.12（`/Users/sunchangpeng/myAgent/.venv/bin/python`），pytest 9.0.3，工作树 `/Users/sunchangpeng/myAgent-outbox`（分支 `feat/agent-terminal-result-outbox-20261221`），`PYTHONPATH=src` 保证导入本分支源码。

### 4.1 新增测试（18 个）

命令：

```bash
PYTHONPATH=src /Users/sunchangpeng/myAgent/.venv/bin/python -m pytest \
  tests/unit_tests/test_result_outbox.py -q
```

结果：**Passed 18 / Failed 0 / Skipped 0**（`18 passed in 1.32s`）。

| 需求 | 测试节点 | 结果 |
|---|---|---|
| A1 completed 落库可读 | `test_completed_result_is_persisted_and_readable` | Passed |
| A2 failed 落库 | `test_failed_result_is_persisted_with_error` | Passed |
| A4 重复写入不产生重复记录/新 ID | `test_duplicate_enqueue_reuses_result_id_and_single_row`、`test_concurrent_enqueue_same_run_produces_single_result_id` | Passed |
| A5 不同结果不同 result_id | `test_distinct_results_get_distinct_result_ids` | Passed |
| A6 落库失败不得假装发送 | `test_persist_failure_blocks_send` | Passed |
| 先落库后发送 | `test_terminal_persisted_before_send` | Passed |
| B 进程重启后未确认结果仍在 | `test_outbox_survives_process_restart_until_ack` | Passed |
| C 网络故障→保留→重连补传→ACK 删除 | `test_network_failure_keeps_result_then_replays_and_deletes_after_ack` | Passed |
| D 错误 ID ACK 不误删 | `test_ack_for_wrong_id_does_not_delete_other_rows` | Passed |
| D 畸形/未知字段 ACK 被忽略 | `test_malformed_ack_is_ignored_and_row_kept` | Passed |
| D ACK 处理异常保留记录 | `test_ack_storage_failure_keeps_record` | Passed |
| D ACK 丢失后可重发同 ID | `test_ack_lost_allows_resend_with_same_result_id` | Passed |
| E 并发写/查/ACK | `test_concurrent_enqueue_query_and_ack` | Passed |
| F 协议兼容（可选 result_id / 严格 ACK） | `test_terminal_payloads_accept_optional_result_id`、`test_result_ack_payload_is_strict` | Passed |
| 与日志 spool 共存 | `test_outbox_shares_database_without_touching_log_spool` | Passed |
| 同连接重试间隔防高频重复 | `test_retry_after_interval_prevents_immediate_resend_on_same_connection` | Passed |

### 4.2 相关回归测试

命令：

```bash
PYTHONPATH=src /Users/sunchangpeng/myAgent/.venv/bin/python -m pytest \
  tests/unit_tests/test_result_outbox.py tests/unit_tests/test_log_spool.py \
  tests/unit_tests/test_agent_broker.py tests/unit_tests/test_agent_protocol.py \
  tests/unit_tests/test_agent_log_persistence.py \
  tests/unit_tests/test_agent_local_config.py -q
```

结果：**Passed 79 / Failed 0 / Skipped 0**（`79 passed in 5.27s`）。原有 `test_log_spool.py` 等测试未被删除、跳过或弱化。

### 4.3 完整测试套件

命令：

```bash
PYTHONPATH=src /Users/sunchangpeng/myAgent/.venv/bin/python -m pytest tests -q
```

结果：**Passed 605 / Failed 0 / Skipped 3 / Not Run 0**（`605 passed, 3 skipped in 50.82s`）。

Skipped（均为环境条件门控，不是本次改动导致）：

| 测试 | 原因 |
|---|---|
| `tests/integration_tests/test_hardening.py:241` | 未提供 `XIAOXIAO_PG_URL`（PostgreSQL 验证需显式开启） |
| `tests/integration_tests/test_real_agent_smoke.py:73` | 需设置 `XIAOXIAO_REAL_AGENT=1`（真实 Agent、会联网/花钱） |
| `tests/integration_tests/test_real_agent_smoke.py:97` | 同上 |

静态检查：

```bash
/Users/sunchangpeng/myAgent/.venv/bin/python -m ruff check \
  src/agent/executor src/agent/schemas tests/unit_tests/test_result_outbox.py
```

结果：All checks passed。`ruff format --check` 对新增文件 `result_outbox.py` 通过、`test_result_outbox.py` 已格式化；`client.py` / `host_runner.py` / `log_spool.py` 在改动前即不符合该分支的 ruff format 基线，未做无关的整文件重排。

### 4.4 未运行的测试

- 真实云端联调（Mac 执行器连真实云端、真实 `agent.result_ack` 往返）：**Not Run** —— 云端 ACK 发送端属 Phase 2，本阶段不存在可联调的 ACK 端点。
- 真实网络断线（Wi-Fi 断开、DNS 失败）与真实 kill -9 进程崩溃：**Not Run** —— 本轮用可控 `FakeWebSocket` 抛 `ConnectionError`、SQLite `OperationalError` 注入、重建 outbox 对象模拟；没有做 OS 级真实断网/杀进程测试。

---

## 5. 故障模拟结果

| 故障场景 | 是否真实执行测试 | 测试方式 | 结果 |
|---|---|---|---|
| WebSocket 发送失败（断网/连接断开） | 是 | `FakeWebSocket(fail=True)` 抛 `ConnectionError` | Passed：记录保留，`sent_at IS NULL`，`retry_count` 递增 |
| WebSocket 恢复后自动补传 | 是 | 新 `FakeWebSocket` + 模拟 `device.registered` 触发补传任务 | Passed：自动重发，`result_id` 与 payload 不变 |
| 进程重启（未确认结果恢复） | 是（逻辑级） | 丢弃 outbox 对象，用同一 SQLite 路径重新初始化 | Passed：pending 仍在，ID/内容一致；未做真实 OS kill 进程 |
| ACK 丢失后重复发送 | 是 | `mark_sent` 后 `pending()` 为空；`reset_inflight` 与 `retry_after_seconds=0` 均重新返回同一条 | Passed：复用同一 result_id |
| 重复 ACK / 未知 result_id ACK | 是 | 通过 `_on_message` 发送 `agent.result_ack` | Passed：不误删、不抛异常 |
| ACK 处理期间存储异常（崩溃近似） | 是（逻辑级） | monkeypatch `acknowledge` 抛 `OperationalError` | Passed：捕获并保留记录；未做真实掉电/进程崩溃 |
| 本地 SQLite 写入失败 | 是（逻辑级） | monkeypatch `enqueue` 抛 `OperationalError` | Passed：不发送、记录错误日志 |
| 并发写入/查询/ACK 冲突 | 是 | 24 线程并发入队 + 后台查询线程 + 12 线程并发 ACK（含重复） | Passed：24 条无冲突、payload 完整、ACK 后剩 12 条准确 |
| 同一 run 并发重复入队 | 是 | 8 线程 barrier 同时入队同一 run | Passed：相同 result_id，只有 1 行 |

---

## 6. Git 信息

- 分支：`feat/agent-terminal-result-outbox-20261221`（基于 `origin/feat/agent-terminal-result-outbox-20261221` = `cbc9354`，与 `main` 无直接修改）
- 提交（按顺序）：
  1. `1b85498` refactor(executor): share SQLite spool infrastructure
  2. `00fc31e` feat(protocol): add stable result_id and agent.result_ack contract
  3. `ad33539` feat(executor): persist terminal results in local outbox
  4. 本报告提交（见 `git log -1`，紧随 `ad33539`）
- 修改文件数量：代码/测试/文档共 10 个文件（修改 7、新增 3：`result_outbox.py`、`test_result_outbox.py`、本报告）。核心代码提交 `ad33539` 含 6 个文件（+ 后续文档 3 个）。
- 工作方式：在独立 git worktree `/Users/sunchangpeng/myAgent-outbox` 开发，未触碰主工作区中其他未提交改动（`apps/mobile/**` 等）。
- 推送状态：已推送到 `origin/feat/agent-terminal-result-outbox-20261221`（首次推送后远端 `4d5652bd257e49f42acdca9ed944f641c9973bc1`，本行修正为其后一个 docs 提交）；未合并 PR，未改 main。主工作区 `~/myAgent` 中原有的未提交改动（`apps/mobile/**` 等）保持原样。

---

## 7. 遗留问题

1. **云端 ACK 发送端未实现（Phase 2）**：当前云端不会回 `agent.result_ack`，执行器收到 `agent.completed/failed` 后不会删除本地记录，outbox 会持续保留这些行。在 Phase 2 上线云端 Inbox（持久化 receipt + ACK + 幂等去重）前，这是预期行为，但会造成本地 outbox 增长。
2. **云端持久化 Inbox / 去重未实现（Phase 2）**：云端目前没有按 `result_id` 去重的 receipt 表；重复投递依赖 `AgentRunBroker` 一次性 Future（会 warning 但不写业务状态重复迁移），云端重启后无恢复路径。设计见 `docs/architecture-reuse/AGENT_TERMINAL_RESULT_OUTBOX.md`。
3. **版本上线顺序约束**：`AgentCompletedPayload` / `AgentFailedPayload` 是 `extra="forbid"`；旧云端代码会拒绝携带 `result_id` 的新执行器消息。部署时云端需先（或同时）具备新 schema。
4. **本地 outbox 无容量上限/归档**：目前不清理未 ACK 行，没有磁盘水位告警、没有最大条数/最大保留时间策略，需要与 Phase 2 一起补。
5. **重试没有退避曲线**：重连后一次性补传全部待发送结果（每批 100 条），同连接内固定 30 秒重试间隔；没有指数退避或抖动，海量积压时会形成突发。未影响正确性。
6. **未做真实 OS 级故障注入**：断网/杀进程/断电压测未做，仅做了可控异常注入与对象重建模拟（见 4.4 / 5）。
7. **云端仍会接收不带 `result_id` 的终态消息**：为兼容旧执行器保留了可选字段，Phase 2 若需强制去重，需要决定是否在云端对缺失 `result_id` 的消息降级处理（例如生成兼容 receipt key）。
8. **TASK_LOG/TASK_RESULT（旧 capability 链路）不在此 outbox 范围**：本次只覆盖 Agent Host 的 `agent.completed` / `agent.failed`，与任务范围一致。
