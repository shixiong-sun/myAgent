# PR #12 Agent 日志离线暂存与可靠补传 — 独立验证报告（第一轮）

- 仓库：https://github.com/shixiong-sun/myAgent
- 目标 PR：https://github.com/shixiong-sun/myAgent/pull/12（验证时为 **Draft**）
- 生产分支：`feat/agent-log-offline-spool-20261221`
- **验证 SHA 校验：实际检出的生产 HEAD = `5779f15c6529b528001ad2227f61e11cf7c5876e`**，与 `gh pr view 12` headRefOid、`refs/pull/12/head`、`git rev-parse HEAD` 三处完全一致（未用旧提交代替）。
- 目标分支（基线）：`fix/agent-log-persistence-20261221` @ `a2ff48297a25ba4653eba17f6bd41271f9d0e6bc`（用于对照 flaky 与 PG 迁移基线）
- 独立验证分支：`test/pr12-agent-log-offline-spool-20261224`
- 验证时间：2026-12-24 02:14–02:52（Asia/Shanghai）
- 纪律：只验证，不修改生产代码；未改生产分支、未改 main、未合并任何 PR；未触碰 PR #16 / PR #22 分支；证据与日志全部在 `artifacts/pr12-agent-log-offline-spool/round1/`（测试令牌/密码已替换为 `<TEST_API_TOKEN>` / `<TEST_DEVICE_TOKEN>` / `<TEST_PG_PASSWORD>`）。
- 环境：macOS 14.8.9（M1）、独立 `.venv` Python 3.12.12、ruff 0.15.5、mypy 1.19.1、uvx codespell；真实数据库：云端 SQLite（临时文件）+ PostgreSQL 16.16（Lima VM `myagent-p20` 内 `postgres:16-alpine` 容器，宿主 `127.0.0.1:15432`）。**未连接任何生产环境或真实用户数据。**

## 一、最终结论

**PASS WITH OBSERVATIONS（通过，建议可进入 Ready for review；附 6 条不阻断观察项 + 1 条既有环境问题）**

- 六项必须证明的目标全部在**真实环境**下实测通过（真实 uvicorn 云端进程 + 真实 `python -m agent.executor` 子进程 + 真实 SQLite spool + 真实云端数据库 + 真实 WebSocket 中继断网/丢 ACK + 真实 SIGKILL 重启 + 真实 PostgreSQL 16 容器 stop/start）：
  1. Agent 输出不会因为 WebSocket 断开而丢失 —— 场景 A：断网期间本地 spool 从 0 增长到 121 条（逐条递增，无一条丢失），恢复后 121/121 全部补传，云端 `source_event_id` 缺失 0、重复 0。
  2. 执行器重启后未 ACK 日志仍然存在并能自动补传 —— 场景 B：SIGKILL 时 spool 残留 39 条，重启后全部补传；已被 ACK 删除的 3 条**没有**被重发。
  3. 云端只在日志事务提交后才 ACK —— 代码核对（`event_store.record_audit` 的 ack Future 只在 `_write_batch` 成功提交后 resolved）+ 探针（写库失败 0 条 ACK）+ 场景 D（停 PostgreSQL 16 期间 ACK 计数增量 **0**）。
  4. ACK 丢失后重复补传不产生重复数据库记录 —— 场景 C：26 条日志 ACK 全丢弃 → Host 重发 52 次 → 云端行数始终 26、`duplicate_groups=0` → 重新 ACK 26 条 → 本地 spool 归零。
  5. 日志补传失败不影响 Agent 正常执行和取消 —— 场景 D（DB 宕机期间 Agent 照常跑完）、场景 F（150+ 条日志期间取消，延迟 0.11s，任务/子任务/运行全部 `cancelled`，未伪造 `completed`，真实进程树停止）。
  6. 所有未确认日志最终能补传、不会永久卡住 —— 全部场景最终 spool 计数 0；场景 E：2573 条离线日志恢复后 11.13s 内全部补传（无遗漏、无重复行），后续 2625 条总事件全部入库。

### 状态计数

| 组 | PASS | FAIL | BLOCKED | NOT RUN |
|---|---|---|---|---|
| 质量门禁 7 条命令（首次运行） | 5 | 2（均为既有 flaky `test_auto_approved_task_dispatch_is_idempotent`，非本 PR） | 0 | 0 |
| 代码/协议审查 10 项 | 10 | 0 | 0 | 0 |
| 故障注入 A–F（真实环境） | 6 | 0 | 0 | 0 |
| 故障注入 G（本地磁盘异常，含探针） | 9（含 5 条探针断言） | 0 | 0 | 1（ENOSPC 真写满） |
| 迁移兼容 SQLite / PG（PR 新增迁移） | 7 + 8 | 0 | 0 | 0 |
| 迁移兼容 PG 全链 | 0 | 2（base 与 PR 同样失败：既有 `c3d4e5f6a7b8` boolean 默认值问题） | 0 | 0 |
| 并发/取消探针 | 5 + 1 观察 | 0 | 0 | 0 |
| CI（该 SHA 已有 run） | 1 | 0 | 0 | 0 |

SKIPPED（3 个集成测试条件跳过）与 NOT RUN 均未计入 PASS。

**真实环境 vs 模拟测试区分**：`A / B / C / D / E / F` 全部为真实 uvicorn + 真实执行器子进程 + 真实 SQLite + 真实数据库 + 真实网络断开/重启/停库；仅以下为进程内探针（非端到端真实环境）：`probe_disk.py`（只读目录/只读 DB/缺 task_id/无 log_id 的 ACK 语义）、`probe_concurrency.py`（补传协程取消与并发 flush，用 FakeWebSocket 替代传输层）、`migrations_check.py` / `pg_migrations_check.py`（真实 SQLite / 真实 PostgreSQL 16 上的 alembic 命令）。

---

## 二、SHA 校验与前置记录

原文见 `logs/00_preconditions.txt`：

```
=== git rev-parse HEAD ===
5779f15c6529b528001ad2227f61e11cf7c5876e
=== git status --short ===
(end)
=== PR12 head ===
5779f15c6529b528001ad2227f61e11cf7c5876e feat/agent-log-offline-spool-20261221 draft=true
=== refs/pull/12/head ===
5779f15c6529b528001ad2227f61e11cf7c5876e	refs/pull/12/head
=== date ===
2026-12-24T02:14:32+08:00
```

本 PR 相对基线 `a2ff482` 的改动：19 个文件 +782/−28，核心为 `src/agent/executor/log_spool.py`（新增）、`executor/client.py`、`executor/host_runner.py`、`api/routes/ws.py`、`services/event_store.py`、`db/models.py`、迁移 `b8c9d0e1f2a3_execution_logs_add_source_event_id.py`（以及同分支内附带的可观测性/设备字段改动）。

---

## 三、第一阶段：代码与协议审查（10 项）

| # | 审查点 | 结论 | 代码位置与判断依据 |
|---|---|---|---|
| 1 | `AgentLogSpool` SQLite 事务 / WAL / 并发 / 恢复 | **通过** | `log_spool.py:19-54`：构造时 `PRAGMA journal_mode=WAL` + `CREATE TABLE IF NOT EXISTS` + 缺失 `sent_at` 列时自动 `ALTER TABLE`（兼容旧 spool 文件）；每次操作用短连接 `sqlite3.connect(timeout=10)` + `PRAGMA busy_timeout=5000`，`with self._connect()` 保证单条语句提交；索引 `(created_at, log_id)`。实测：执行器进程被 SIGKILL 后重新打开 spool 数据完整（场景 B）；WAL 模式下 2625 条写入后 `-wal` 约 2.5MB，进程恢复时 SQLite 自动回放。并发由 SQLite 锁 + busy_timeout 串行化（Host 写入与 ACK 删除来自不同协程，均用短连接）。 |
| 2 | `pending()` 分页与重试逻辑 | **通过** | `log_spool.py:90-119`：`WHERE sent_at IS NULL OR sent_at <= now - retry_after_seconds ORDER BY created_at, rowid LIMIT ?`，limit 夹在 1..2000。已发送未超 30s 的行不入队，因此大批量会自然分批向前推进，后续行不会被已发送行饿死（场景 E 2573 条 11.13s 全部补完，云端行数持续增长）。潜在风险见观察项 N1/O4（若有 ≥limit 条永久无法 ACK 的毒行，才可能占满窗口）。 |
| 3 | `mark_sent()` / `reset_inflight()` / `acknowledge()` 生命周期 | **通过** | `log_spool.py:121-141`：`mark_sent` 只写 `sent_at`（不删除）；`reset_inflight` 新连接注册后把全部 `sent_at=NULL`；`acknowledge` 按 `log_id` 删除且幂等（探针 `acknowledge_idempotent`）。删除只发生在收到云端 `agent.log_ack` 时（`client.py:_on_message`）。场景 B/C 实测：ACK 丢失/重启后行仍在，ACK 到达后才归零。 |
| 4 | ExecutorClient 补传任务是否并发/重复创建/取消 | **通过** | `client.py:162-175` 心跳循环中仅当 `_registered and pending_logs(limit=1) and (_log_flush_task is None or done())` 才创建；`client.py:192-205` 收到 `device.registered` 时先取消旧任务再创建新任务；`_connect_once` finally 中取消 heartbeat 与 flush 任务并 `gather(return_exceptions=True)`（`client.py:137-150`）。探针 `probe_concurrency.py`：中途取消无协程残留、无未处理异常；两次并发 flush 实测未产生重复发送（因 mark_sent 在 send 后同步完成）。 |
| 5 | 云端 EventStore 是否在 commit 成功后才 ACK | **通过** | `event_store.py:284-292`：带 `source_event_id` 的事件创建 Future 入队并 `await ack`；`_flush` 仅在 `_write_batch(events)` 成功返回后设置 `ack.set_result(None)`（`event_store.py:367-373`）；重试耗尽时设置 `ack.set_exception(RuntimeError("Agent 日志落库失败"))`（351-356），writer 被强杀时取消 acks（`_cancel_audit_acks`）。`ws.py:238-256`：ACK 只在 `record_audit` 未抛异常的 `else` 分支发出。探针 `cloud_ack_after_commit`、`cloud_db_failure_no_ack`（0 条 ACK）与场景 D（DB 停止期间 ACK 增量 0）共同验证。 |
| 6 | 数据库写入失败时 WS handler 恢复、Host 继续重试 | **通过** | `ws.py:233-247` 捕获异常只记 `logger.exception`，不发送 ACK，不阻止后续 `broker.push_event`；Host 侧 `client.py:_flush_pending_agent_logs` 与 20s 心跳会在 30s 重试窗口后重发。场景 D：真实停 PostgreSQL 16 容器 → spool 保留 57 条 → 恢复后 17.65s 内补传完成、全部 ACK、spool 归零。 |
| 7 | `source_event_id` 唯一索引幂等去重 | **通过** | `models.py:262-265`（`unique=True, index=True`）+ 迁移 `b8c9d0e1f2a3`（唯一索引 `ix_execution_logs_source_event_id`）+ `event_store._write_batch` 先查询已存在 id 并在批内 `seen_ids` 去重（`event_store.py:381-405`）。SQLite/PG 实测：同 id 第二次插入被唯一约束拒绝；多个 NULL 允许（向后兼容）；应用层重发返回旧行且重新 ACK（探针 `cloud_dedup_same_source_event_id`、`cloud_reack_on_duplicate`）。 |
| 8 | Alembic migration SQLite/PG 兼容 | **PR 新增迁移通过；PG 全链有既有阻塞** | SQLite：`migrations_check.py` 7/7 PASS（upgrade head → 列/唯一索引 → 重复拒绝 → 多 NULL 允许 → downgrade → 再 upgrade）。PostgreSQL 16：**全链 `upgrade head` 在 base `a2ff482` 与 PR `5779f15c` 上以相同错误失败**：`column "supports_workspaces" is of type boolean but default expression is of type integer`（来自既有迁移 `c3d4e5f6a7b8_devices扩展设备资料.py:25` 的 `sa.Boolean(), "0"`，早于本 PR，属既有 PG 兼容 bug）。隔离验证 PR 新增迁移：在 PG 上建 base schema 后 `stamp a7b8c9d0e1f2` 再 `upgrade head`（只跑新迁移）→ **8/8 PASS**（列 `character varying`、唯一索引 UNIQUE、重复插入 `UniqueViolation`、多 NULL 允许、downgrade 删列、再 upgrade）。 |
| 9 | `task_id` 缺失导致日志无法持久化 | **存在（低危，设计使然）** | `ws.py:209-214`：只有 `run_id and task_id` 同时存在才写入 `execution_logs`；缺 `task_id` 时不落库也不 ACK。Host 侧 `host_runner.py:241-253` 调 `spool.append(task_id=task_id or "")`，而 `log_spool.py:67-68` 对空 `task_id` 抛 `ValueError`，被 `host_runner.py:254-255` 捕获并 `logger.exception("Agent 日志本地暂存失败")`，随后**不带 log_id** 继续在线发送。因此不会在 spool 中留下永久重试的记录（不会卡死），但该条日志会丢失。实际协议路径（agent.run payload 带 task_id）下不会发生。探针 `cloud_drops_log_without_task_id` / `cloud_no_ack_without_task_id` 已复核。 |
| 10 | 大批量日志时的饥饿/阻塞/长期无法完成 | **通过（附风险）** | 场景 E：2500 行 stdout + 每 20 行一个 progress（共 2625 条事件）在断网期间全部落 spool，恢复后 **11.13s** 完成分批补传（≈230 条/秒），spool 归零；云端 `rows_with_source_event_id = distinct = 2625`、`duplicate_groups=0`。`pending(limit=100)` + `sent_at` 30s 排除机制避免队首阻塞（后续批次持续前进）。风险：① spool 无容量/时长上限（观察 N1）；② DB 长时间不可用时每条带 log_id 的日志在 WS 消费循环中串行等待写库重试（3 次退避 ≈1.7s）后才继续下一条，会阻塞同一设备后续上行消息（观察 N2）。 |

---

## 四、第二阶段：真实故障注入（A–F 真实环境，G 探针 + 文件系统）

所有场景使用真实 `uvicorn`（进程内真实 FastAPI app，真实 SQLite/PG 云端库）、真实 `python -m agent.executor` 子进程（真实 WebSocket 客户端）、真实 SQLite spool（`EXECUTOR_IDEMPOTENCY_DB` 同一文件）、真实 CLI 子进程（白名单名 `hermes` 的可控日志 stub，每秒按设定输出 stdout 行，触发 `on_event("log")` 与每 20 行 `progress`）。执行器与云端之间是真实 WebSocket 中继代理，可真实断开连接、丢弃 `agent.log_ack`。

### A. 网络中断（真实） — PASS
`logs/1A_scenario_A.txt`、`scenarios/A_network_interrupt/result.json`

| 步骤 | 实测 |
|---|---|
| 运行真实 Agent（120 行 × 0.05s）期间断开 WebSocket | 断网前云端已有 5 条带 `source_event_id` 的日志（云端累计 15 行含任务日志） |
| 断网后本地继续写 spool | spool 采样从 0 → 5 → 10 → … → 121 持续增长（`spool_still_growing_during_outage=true`），断网结束时 121 行、全部 `sent_at IS NULL`（0 条被标记已发送） |
| 恢复网络 | 执行器重连（代理记录 1 次 cut、2 次 `device.registered`），随后 121 条全部补传 |
| 数据库核对 | 云端 `rows_with_source_event_id=126`、`distinct_source_event_ids=126`（5 条断网前 + 121 条补传）、`duplicate_groups=0`；**缺失 0**（本地 spool 121 个 log_id 全部出现在云端）；126 条 ACK 全部送达，spool 最终 0 |

### B. 执行器进程重启（真实 SIGKILL） — PASS
`logs/1B_scenario_B.txt`、`scenarios/B_executor_restart/result.json`

| 步骤 | 实测 |
|---|---|
| 产生未 ACK 日志 | 先正常 ACK 3 条（已从 spool 删除），随后开始丢弃 `agent.log_ack`，39 条未 ACK；云端 `rows_with_source_event_id=42`（=3+39），`duplicate_groups=0` |
| SIGKILL 执行器 | 进程被杀（exit code -9），1.5s 后用同一 spool 文件与同一设备身份重启 |
| 重新注册并自动补传 | 新进程注册成功（`device.reregistered`），spool 自动清空 |
| 未 ACK 日志全部补传 | 重发 39 条，`resent_ids_not_in_spool_before=[]`（重发的每一条都是 SIGKILL 前 spool 中未确认的记录） |
| 已 ACK 日志不重发 | 3 条已删除记录在重发集合中出现 0 次（`resent_acked_deleted_ids=[]`） |
| 数据库完整性 | 重启前后每场景日志行数不变（`rows_with_source_event_id` 42→42；总行数 94→94），`duplicate_groups=0`，缺失 0 |

### C. ACK 丢失（真实丢 ACK） — PASS
`logs/1C_scenario_C.txt`、`scenarios/C_ack_loss/result.json`

| 步骤 | 实测 |
|---|---|
| 云端成功提交 26 条，但代理丢弃全部 `agent.log_ack` | 云端 `rows_with_source_event_id=26`、`distinct=26`、`duplicate_groups=0`；本地 spool 保留 26；`acks_dropped` 计数随重试增长 |
| 等待 Host 重试 | 30s 重试窗口 + 20s 心跳驱动，期间 Host 重发 52 条、丢弃 52 个 ACK；云端重试前后行数不变（26→26），`duplicate_groups=0` |
| 允许 ACK 通过 | 云端对重复日志重新 ACK（`acks_to_host=26`），Host 收到后删除全部本地记录，spool 26→0 |

### D. 云端数据库写入失败（真实 PostgreSQL 16 容器停止） — PASS
`logs/1D_scenario_D.txt`、`scenarios/D_db_outage/result.json`

| 步骤 | 实测 |
|---|---|
| 停库前 | PG 中 6 条带 `source_event_id` 日志 |
| 真实 `docker stop pr21-pg` | 停库期间查询返回 `ConnectionRefusedError [Errno 61]`；云端日志显示 writer 三次重试失败（`事件落库失败（第 1/2 次）` → `Agent 日志落库失败`） |
| 云端不会提前 ACK | 停库期间 `acks_to_host` 增量 = **0**（6 → 6）；`RuntimeError: Agent 日志落库失败` 出现在 WS handler |
| Host 不删除本地日志 | 停库期间 spool 57 条（57 条已被标记 sent 但未 ACK，全部保留） |
| 恢复数据库 | `docker start pr21-pg` 后 17.65s 内补传完成并收到 63 条 ACK；spool 归零；PG 最终 `rows_with_source_event_id=63`、`distinct=63`、`duplicate_groups=0`；停库时捕获的 57 个 log_id **全部存在**（缺失 0） |

### E. 大批量日志（真实 2625 条事件） — PASS
`logs/1E_scenario_E.txt`、`scenarios/E_bulk_2500/result.json`

| 指标 | 实测 |
|---|---|
| 生产事件数 | 2500 行 stdout + 125 个 progress（每 20 行）= 2625 个唯一 `log_id`（代理 `distinct_log_ids=2625`） |
| 断网期间本地 spool | 采样到 2573 条（采样点早于最后一批 progress 事件）；全部为未 ACK 状态 |
| 恢复后补传耗时 | **11.13 秒**（≈236 条/秒；含 100 条/批的分页循环），过程中云端行数持续推进（`progress_samples`） |
| 补传完整性 | 云端 `rows_with_source_event_id=2625`、`distinct=2625`、`duplicate_groups=0`；本地 spool 缺失 0 |
| spool 归零 | 最终 `count=0` |
| 协议层重复发送 | `logs_from_host=2650` vs `distinct=2625` → 25 次重发（约 0.95%），全部被云端按 `source_event_id` 去重，数据库无重复行（观察 N4） |

### F. 并发与取消（真实） — PASS
`logs/1F_scenario_F.txt`、`scenarios/F_cancel_during_logs/result.json`

| 检查点 | 实测 |
|---|---|
| 大量日志期间取消及时性 | 云端已入库 151 条带 `source_event_id` 日志时 `POST /api/tasks/{id}/cancel` → 任务在 **0.11s** 内变为 `cancelled`（`task_status=cancelled`、子任务 `cancelled`、run `cancelled`，error=`运行已取消`） |
| 真实进程树停止 | 取消后 `pgrep -f <repo-copy>/bin/hermes` 无匹配（真实 stub 子进程已消失） |
| 不伪造完成状态 | 没有出现 `succeeded/completed`；run 终态为 `cancelled` |
| 补传任务取消无协程残留 | 真实执行器日志中 `Task was destroyed` / `coroutine was never awaited` / `Traceback` 标记数 **0**；进程仍存活可继续服务；剩余日志全部补传后 spool 归零 |
| 数据核对 | 取消后补传完成：云端 151 条唯一 `source_event_id`、`duplicate_groups=0`（首轮把取消点提前到 6 条时的结果也保留在 `result_first_run.json`：取消延迟 0.09s） |

### G. 本地磁盘异常（真实文件系统 + 进程内探针） — PASS（ENOSPC NOT RUN）
`logs/13_probe_disk_ack.txt`、`probes/disk_ack.json`

| 检查 | 实测结果 |
|---|---|
| 目录只读 → 构造 spool | `OperationalError: unable to open database file`（明确失败，不伪装可用） |
| 已有 spool 变成只读 → `append` | `OperationalError: attempt to write a readonly database`；已有记录仍可读（未被破坏） |
| spool 路径是目录 | `OperationalError: unable to open database file` |
| spool 写入失败时 Host 行为（真实 `AgentHostRunner.handle_run`） | 记录 2 条 `ERROR: Agent 日志本地暂存失败：run=… kind=…`；发送给云端的日志**不带 `log_id`**；Agent 仍正常 `agent.completed`，未伪造状态 |
| 云端对无 `log_id` 日志 | 正常写入 `execution_logs`（`source_event_id=NULL`），不发送 ACK（旧 Host 兼容路径，异步入队等待 writer 落库） |
| 云端写库失败（工厂抛错） | `sent_ack == []`（不 ACK），`write_failed=1` |
| **ENOSPC（真实磁盘写满）** | **NOT RUN** —— 写满真机磁盘风险过高；以只读/不可写路径与目录异常覆盖；`AgentLogSpool` 无额外空间检查，SQLite 抛出 `database or disk is full` 类 `OperationalError`（未在本机实测） |

---

## 五、数据完整性核对（汇总）

| 场景 | 本地 spool 记录（关键时刻） | 云端 `source_event_id` 行数 | 缺失（本地有/云端无） | 数据库重复行（重复组） | 最终 spool 剩余 |
|---|---|---|---|---|---|
| A 网络中断 | 断网期间 121（持续增长） | 126（5 断网前 + 121 补传） | **0** | **0** | **0** |
| B 执行器重启 | 39（3 条已 ACK 删除） | 42 → 重启后仍 42 | **0** | **0** | **0** |
| C ACK 丢失 | 26 | 26（重试 52 次后不变） | **0** | **0** | **0** |
| D PostgreSQL 宕机 | 57（宕机期间） | 63（6 宕机前 + 57 补传） | **0** | **0** | **0** |
| E 大批量 | 2573（采样）/ 2625 总事件 | 2625 | **0** | **0** | **0** |
| F 取消期间 | 151+（取消时已在库 151） | 151 | **0** | **0** | **0** |

- **重复日志数量（数据库层）**：所有场景 `duplicate_groups = 0`（云端唯一索引 + `_write_batch` 预查重 + 批内去重共同保证）。
- **协议层重发（非 DB 重复）**：A 0、B 39（重启重传，设计内）、C 52（ACK 丢弃重传，设计内）、E 25（恢复期在线发送与补传竞争）、F 0、D 23（重连后未 ACK 重发）——全部被幂等去重，无重复行。
- **未补传日志数量（最终）**：全部场景 **0**。
- **SQLite 剩余记录数量（最终）**：全部场景 **0**（A/B/C/D/E/F 的 `spool_final.count = 0`）。
- **SQLite spool 结构证据**：`spool_evidence/spool_schema_and_sample.json`（WAL 模式、表结构、索引、样例行）。

---

## 六、质量门禁（§五 命令）

工作目录 `~/myAgent-pr12`（`.venv` Python 3.12.12，`PYTHONPATH=src`）：

| # | 命令 | 退出码 | 结果 | 日志 |
|---|---|---|---|---|
| 1 | `ruff check .` | 0 | `All checks passed!` | `logs/01_ruff.txt` |
| 2 | `mypy --strict src/` | 0 | `Success: no issues found in 108 source files` | `logs/02_mypy.txt` |
| 3 | `uvx codespell --ignore-words=.codespellignore README.md src/` | 0 | 无输出 | `logs/03_codespell.txt` |
| 4 | `pytest tests/unit_tests/test_log_spool.py tests/unit_tests/test_agent_log_persistence.py -q` | 0 | **7 passed** | `logs/04_log_tests.txt` |
| 5 | `pytest tests/unit_tests -q` | 0 | **464 passed** | `logs/05_unit_tests.txt` |
| 6 | `pytest tests/integration_tests -q`（首次） | **1** | **1 failed, 109 passed, 3 skipped** | `logs/06_integration_tests.txt` |
| 6b | 同上重跑 3 次 | 0 / **1** / 0 | 2 次 **110 passed, 3 skipped**；第 2 次 **1 failed, 109 passed, 3 skipped**（同一既有 flaky 用例，36.27s） | `logs/10_integration_rerun_1..3.txt` |
| 7 | `pytest tests -q`（首次） | **1** | **1 failed, 573 passed, 3 skipped** | `logs/07_full_suite.txt` |
| 7b | 同上重跑 2 次 | 0/0 | 每次 **574 passed, 3 skipped** | `logs/11_full_rerun_1..2.txt` |

唯一失败用例：`tests/integration_tests/test_full_loop.py::test_auto_approved_task_dispatch_is_idempotent`（`_wait_terminal` 15s 超时，anyio `CancelledError`，日志提示 `任务 … 抢占失败（已被其它调度路径接管）`）。**归属判定：既有 flaky，非本 PR 引入**——基线 `a2ff482` 上同一用例隔离重复 10 次失败 1 次，PR `5779f15c` 上失败 4 次（`logs/08_flake_isolated_PR12.txt`、`logs/09_flake_isolated_BASE.txt`）；仓库已有独立修复分支 `fix/flaky-full-loop-dispatch-race`。PR #12 不触碰调度器代码。重跑结果：集成 3 次中 2 次全绿、1 次再次命中同一 flaky 用例（`logs/10_integration_rerun_2.txt`）；全量 2/2 全绿（574 passed, 3 skipped）。

SKIPPED 3 项（未计 PASS）：`test_hardening.py:241` 未提供 `XIAOXIAO_PG_URL` ×1；`test_real_agent_smoke.py:73/97` 未设 `XIAOXIAO_REAL_AGENT=1` ×2。

### CI（该 SHA 的已有运行，非本次要求但记录）
- Run ID **50825395754**（event `pull_request`，headSha `5779f15c`，2026-12-21）：conclusion **success**；Python 3.12 与 3.11 两个 job 全部步骤 success（ruff `All checks passed!`、mypy `108 source files`、pytest 各 **573 passed, 4 skipped**）。证据：`logs/17_ci_run.json`、`logs/18_ci_log.txt`。

---

## 七、性能与磁盘风险

| 项 | 实测/评估 |
|---|---|
| 补传吞吐 | ≈230 条/秒（2625 条总事件，2573 条离线重放 11.13s）；每批 100 条；云端每消息一次 ACK，单设备 WS 串行处理。 |
| 本地 spool 磁盘 | 2573 行 → spool 文件 53KB + `-wal` 2.49MB（WAL 自动 checkpoint 前）；约 1KB/行（含 WAL）。**无容量/时长上限、无淘汰策略**：云端长时间不可达 + Agent 大量输出时磁盘会持续增长（观察 N1）。 |
| 云端背压 | EventStore 队列上限 5000；writer 每批 200，失败 3 次退避（0.2/0.5/1.0s）后把异常交给等待方（不 ACK）。**DB 不可用期间每条带 `log_id` 的消息在 WS 消费循环中串行等待 ≈1.7s**，会阻塞同一设备后续上行消息（观察 N2）。 |
| 重试节奏 | `retry_after_seconds=30` + 心跳 20s → ACK 丢失后最坏约 50s 重发一次；场景 C 实测两轮重试均正确去重。 |
| 长期无法完成风险 | 全部场景最终 spool=0；理论饥饿场景：队首 ≥`limit`（100）条永久无法 ACK 的行会占满窗口（当前代码路径下无此类毒行来源，仅记录风险）。 |

---

## 八、发现的问题（含严重程度）

| 编号 | 严重程度 | 描述 | 复现/证据 | 建议 |
|---|---|---|---|---|
| N1 | 中低（风险） | 本地 spool 无容量上限、无最大保留时长/淘汰策略；云端长期不可达时持续增长（实测 ~1KB/行，2573 条含 WAL ≈2.5MB） | 场景 E；`log_spool.py` 无任何上限逻辑 | 增加可配置上限（行数/字节/天数）与告警，或按策略丢弃最旧并计数 |
| N2 | 低 | 云端 DB 不可用期间，带 `log_id` 的日志在 WS 消费循环串行等待写库重试（3 次退避≈1.7s/条）后才处理下一条；持续断库会延迟同一设备的 `agent.completed`/`agent.cancelled` 等后续消息处理 | 场景 D 日志（writer 重试 1/2/3 次 → `Agent 日志落库失败`）；`event_store.py:339-362`、`ws.py:216-232` | 可考虑给 `await ack` 加超时或把 ACK 等待移出消息循环（异步回 ACK），避免阻塞控制面消息 |
| N3 | 低 | 缺 `task_id` 的 `agent.log` 不会落库、不 ACK；Host 侧 `spool.append` 抛 `ValueError` 被捕获后不带 `log_id` 在线发送（日志丢失，但不会卡死 spool） | 探针 `cloud_drops_log_without_task_id`、`cloud_no_ack_without_task_id`；`ws.py:209-214`、`host_runner.py:241-255`、`log_spool.py:67-68` | 正常协议路径不会出现；如需覆盖，可回退为按 `run_id` 关联/记录告警指标 |
| N4 | 低（信息） | 协议层重发存在（B 39、C 52、E 25、D 23 次），全部被云端幂等去重；DB 无重复行 | 各场景 `proxy` 统计与 `duplicate_groups=0` | 无需修改；观测指标可记录重发率 |
| N5 | 低（信息） | `reset_inflight()` 在每次注册成功时清空所有 `sent_at`，会重发「已到达但对端 ACK 未及送达」的日志（幂等设计内） | 场景 B/C；`log_spool.py:130-133` | 保持现设计即可 |
| N6 | 既有环境问题（非本 PR） | PostgreSQL 全链 `alembic upgrade head` 在既有迁移 `c3d4e5f6a7b8`（`devices.supports_workspaces` boolean 默认值 `"0"`）失败；base `a2ff482` 与 PR `5779f15c` 同样失败。PR 新增迁移在 PG 上隔离验证 8/8 通过 | `logs/14_migrations_check.txt`、`logs/15_pg_migrations_check.txt`、`probes/pg_migrations.json` | 由维护者另行修复既有迁移的 PG `server_default`（`sa.false()`/`text('false')`）；不属本 PR 范围 |
| N7 | 既有 flaky（非本 PR） | `test_auto_approved_task_dispatch_is_idempotent` 偶发 15s 超时（PR 4/10、base 1/10 失败） | `logs/06/07/08/09` | 已有分支 `fix/flaky-full-loop-dispatch-race` |

---

## 九、证据索引（`artifacts/pr12-agent-log-offline-spool/round1/`）

- `logs/`：`00_preconditions.txt`（注：`12_scenario_A.txt` 是场景 A 的早期尝试——场景目录未清理导致云端行数混入旧库数据、脚本自身判定为 false，已由清理后的正式运行 `1A_scenario_A.txt` / `scenarios/A_network_interrupt/` 取代，保留原样不删改）、`01_ruff.txt`、`02_mypy.txt`、`03_codespell.txt`、`04_log_tests.txt`、`05_unit_tests.txt`、`06_integration_tests.txt`、`07_full_suite.txt`、`08_flake_isolated_PR12.txt`、`09_flake_isolated_BASE.txt`、`10_integration_rerun_1..3.txt`、`11_full_rerun_1..2.txt`、`1A_scenario_A.txt`、`1B_scenario_B.txt`、`1C_scenario_C.txt`、`1D_scenario_D.txt`、`1E_scenario_E.txt`、`1F_scenario_F.txt`（含 `1F0_` 首轮）、`13_probe_disk_ack.txt`、`14_migrations_check.txt`、`15_pg_migrations_check.txt`、`16_probe_concurrency.txt`、`17_ci_run.json`、`18_ci_log.txt`
- `probes/`：`disk_ack.json`、`migrations.json`、`pg_migrations.json`、`concurrency.json`
- `scenarios/`：`A_network_interrupt/`、`B_executor_restart/`、`C_ack_loss/`、`D_db_outage/`、`E_bulk_2500/`、`F_cancel_during_logs/`（每个含 `result.json` + `executor*.log`；F 另含 `result_first_run.json`）
- `spool_evidence/`：`spool_schema_and_sample.json`
- `scripts/`：`harness.py`、`scenarios.py`、`scenario_d.py`、`probe_disk.py`、`probe_concurrency.py`、`migrations_check.py`、`pg_migrations_check.py`（可复跑，仅测试配置与脚本，未修改生产代码）

所有日志已脱敏（`<TEST_API_TOKEN>` / `<TEST_DEVICE_TOKEN>` / `<TEST_PG_PASSWORD>`）；本报告与证据仅提交到独立验证分支 `test/pr12-agent-log-offline-spool-20261224`。
