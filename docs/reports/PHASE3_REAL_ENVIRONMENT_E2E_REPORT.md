# Phase 3 真实环境端到端专项测试报告（真实 Mac Agent + 隔离云端 + PostgreSQL）

- 执行方：Hermes（独立测试；**未修改 `src/` 生产代码**，未改 `main`，未合并 PR）
- 被测生产代码分支：`fix/phase3-result-delivery-integrity-20261223`
- 被测生产代码提交：`6e8e5483c3650e1e46498b56dde7a8b2d73b9727`（Merge PR #17，合入 D1–D4 修复）
- 测试分支：`test/phase3-real-environment-e2e-20261223`（从 `6e8e5483` 创建；只放测试脚本与报告）
- 测试时间：2026-12-23 00:58 – 02:2x（CST）
- 最终结论：**PASS** —— A/B/C/D/E/F 六个真实环境场景全部通过；核心不变量逐条核对无违反。

---

## 1. 环境检查结果（实际值）

| 项目 | 实际值 |
|---|---|
| Mac 系统版本 | macOS 14.8.9（23J631），Apple M1 / 8 GB |
| Mac Agent commit | `6e8e5483c3650e1e46498b56dde7a8b2d73b9727`（工作副本 `~/myAgent-p3real`，同测试分支） |
| 云端 commit | 同 `6e8e5483c3650e1e46498b56dde7a8b2d73b9727`（同一棵工作副本启动，`src/` 与提交一致） |
| PostgreSQL 版本 | PostgreSQL 16.9（本机 `127.0.0.1:55432`，独立库 `myagent_e2e`，`trust` 认证，`asyncpg 0.32.0`） |
| 云端部署方式 | 单进程 uvicorn `127.0.0.1:8899`，`APP_ENV=development`，`DATABASE_URL=postgresql+asyncpg://…/myagent_e2e`，测试专用 `API_TOKEN`/`DEVICE_TOKEN`，`NOTIFY_CHANNEL=log`，`INSTANCE_LOCK_NAME=xiaoxiao-p3e2e`；`/health` 显示 `checkpointer=postgres`、`leader=true` |
| Agent 启动方式 | 独立进程 `.venv/bin/python -m agent.executor --url ws://127.0.0.1:8899/ws/executor --device-id mac_p3e2e --name "MacBook Air P3 E2E"`；`EXECUTOR_IDEMPOTENCY_DB=~/.hermes/cache/scratch/p3real-e2e/state/executor_idempotency.db`（非 launchd、非主克隆） |
| 日志位置 | 每个场景 `artifacts/phase3-real-e2e/<scenario>/<timestamp>/`：`cloud.log`（云端完整日志）、`executor.log`（执行器完整日志）、`commands.log`（每条命令+退出码+时间戳）、`meta.json`（版本环境）、`db_before.json`/`db_after.json`（PG 快照）、`outbox_before/after.json`、`ids*.json`、`summary.json`（逐条检查） |
| 测试网络控制方式 | **pfctl 包过滤**（管理员授权后执行 `scripts/e2e_phase3_real/netblock_pf.sh`：`block drop quick proto tcp … port 8899` + `pass all`，恢复时 `/etc/pf.conf` + `pfctl -d`），仅阻断本测试端口 8899，不影响生产端口与其它进程 |

隔离性核对：
- 生产执行器（pid 63959 → 华为云 ECS `ws://1.92.84.225:8080/xiaoxiao/ws/executor`）全程存活且未被触碰；
- 生产 ECS 上的 xiaoxiao / napcat / nginx 未被触碰；本轮数据库是本机独立 PostgreSQL 库 `myagent_e2e`（每个场景 drop+create 重建）；
- 云端只监听 `127.0.0.1:8899`，使用测试专用令牌；沙箱 `ALLOWED_ROOTS` 只指向 `~/.hermes/cache/scratch/p3real-e2e/work`；
- 测试环境里除 `codex` 外的 Agent 通过 `/api/agents/{id}/disable` 禁用（仅改测试库数据，不改代码/配置），保证路由确定；`codex` 为本机真实 CLI（DeepSeek 后端），工作目录/命令参数来自仓库自带 `config/agents.local.yaml`；
- 场景脚本：`scripts/e2e_phase3_real/{harness,flow,scenario_a..f,cloud_with_ack_gate,netblock_pf.sh,run_all.sh}`。

环境检查阶段的两次实测记录：
1. 首次 `alembic upgrade head` 在 PostgreSQL 上报错（见第 7 节问题 1），应用自身的 `init_db()`（`Base.metadata.create_all`）成功建出 29 张表，`/health` 的 `checkpointer=postgres` 正常 —— 本轮以应用启动路径建库，未绕过 PG。
2. 证据：`~/.hermes/cache/scratch/p3real-e2e/logs/cloud_dryrun.log`、`executor_dryrun.log`（环境检查演练）。

## 2. 场景执行步骤与结果

### 场景 A：正常执行和结果确认 — PASS（19 项检查全部通过）

- 证据目录：`artifacts/phase3-real-e2e/A_normal_execution/20261222T171059Z/`
- 任务 `task_963145878e614b1e` → 子任务 `sub_ab98f357504743d2` → run `run_eb915aa1236a47ab` → result `4c7d8035b8cc40efa3c40dfae11ec8e2`
- 步骤：`POST /api/chat`（真实 planner，DeepSeek）→ 真实审批/自动通过 → 云端调度到 `mac_p3e2e` → Mac 执行器拉起真实 `codex exec`（只读分析）→ 终态先写本地 Outbox → 云端落 Receipt → ACK → Outbox 删除 → 任务 `succeeded`。
- 关键证据：
  - Outbox 时间线 `outbox_timeline.json`：`result_id` 出现、`sent_at` 有值、`gone_after_ack=true`（ACK 后删除）；
  - Receipt 恰好 1 条：`received_at=01:11:15.535`、`acked_at=01:11:16.545`（不早于 received_at，说明提交后才 ACK）、`duplicate_count=0`；
  - 执行器日志同时含 `run_id`、`result_id` 与真实 codex 调用；云端日志含 `task_id`、`run_id`；
  - `agents.active_runs` 归零、无遗留 open run；无死信。
- 说明：为了让「Outbox 中先出现」可被采样到，本轮用 ACK 闸门把首条 ACK 延迟 1s（`cloud_with_ack_gate.py`，不改 `src/`）；链路与真实一致。

### 场景 B：真实网络断开期间产生终态结果 — PASS（23 项检查全部通过）

- 证据目录：`artifacts/phase3-real-e2e/B_real_network_outage/20261222T180009Z/`
- 任务 `task_5317a595f09848b5` → run `run_b19b7e12fc47488b` → result `f100f8a197df4082a44ca034907106ef`
- 网络阻断为**真实包过滤**（pfctl，管理员授权通过）：`pf_blocked.flag` 时间戳 1797962426，恢复时间 1797962481（阻断窗口 ≈55s）。
- 关键证据：
  - 阻断期间 `probe_during_block.json`：`tcp_connect=false`、`curl_exit=28`（超时）、`curl_http=000`；
  - 阻断期间终态结果仍在本地 Outbox（`outbox_during_outage.json`，`status=completed`）；
  - 直连 PG 查证云端**没有**收到结果（`Receipt 数为 0`）；
  - 恢复后 `probe_after_restore.json`：`tcp_connect=true`、`curl_http=200`；
  - 恢复后 ~30s 内 Outbox 清空、Receipt 1 条且已 ACK、任务 `succeeded`、无 RetryIntent、无重复结算；
  - 整个恢复过程**没有重新提交任务**（无新的 `/api/chat` 调用）。
- 备注：首次尝试因脚本内 `pfctl` 路径写成 `/usr/bin/pfctl`（macOS 实际是 `/sbin/pfctl`）失败一次，修正脚本后重跑通过；失败记录保留在同场景旧目录（`pf_rules.conf.err`）。

### 场景 C：Mac Agent 真正被 kill -9 — PASS（21 项检查全部通过）

- 证据目录：`artifacts/phase3-real-e2e/C_kill9_executor/20261222T171139Z/`
- 任务 `task_c03d039ab2a94142` → run `run_a453471885304aaf` → result `6116a0db8fed461eae2e16640c34eeac`
- 步骤：ACK 延迟 20s 把「结果已写 Outbox、未 ACK」窗口拉宽（`gate_mode=delay:20`）→ 确认 Outbox 有 pending 行 → 记录 PID `10708` → `os.kill(pid, SIGKILL)`（退出码 `-9`，`ps` 复查无此进程，`kill9_evidence_10708.json`）→ 重启执行器（新 pid `12371`，同 SQLite）→ 自动补传。
- 关键证据：杀后 Outbox 行仍在（未 ACK 不删）；重启后从 SQLite 恢复补传并收到 ACK；同一 `result_id` 仅 1 条 Receipt（`duplicate_count=1`，`acked_at` 有值）；`runs=1`、`tasks=1`、无 RetryIntent、`retry_count=0`、名额归零。

### 场景 D：云端收到 Receipt 后、ACK 前崩溃 — PASS（26 项检查全部通过）

- 证据目录：`artifacts/phase3-real-e2e/D_crash_before_ack/20261222T171240Z/`
- 任务 `task_566ac6463612460c` → run `run_c9b5b74dfa5442a7` → result `68445e8836ae4481a75c5bcd05cfb0e3`；被 kill 的云端 pid `12971`
- 故障注入（可控、不改 `src/`）：`cloud_with_ack_gate.py` 包裹 `agent.api.routes.ws._send_result_ack`，在「Receipt 事务已提交」之后、`registry.send(ACK)` 之前写拦截标记并永久阻塞。
- 关键证据（窗口已固定）：
  - `ack_intercept_markers.json`：`mode=hold`，`result_id=68445e…`，`intercepted_iso=2026-12-23T01:12:58+0800`；
  - `receipt_before_kill.json`：Receipt 已在 PG 提交（`status=completed`）、`acked_at=None`；
  - Outbox 仍持有该行（`rows=1`）；
  - `kill -9` 退出码 `-9`；杀后端口不可连；杀后 Receipt 仍在库且 `acked_at` 仍为空；Outbox 行仍在；
  - 重启云端（同库、无闸门）→ 执行器自动重连 → 重传 → `duplicate_count=1`、重新 ACK、Outbox 清空、任务 `succeeded`；
  - 无重复结算：`runs=1`、`receipts=1`、`intents=[]`、`retry_count=0`、名额归零。

### 场景 E：云端重启后恢复 RetryIntent — PASS（34 项检查全部通过）

- 证据目录：`artifacts/phase3-real-e2e/E_retry_intent_after_restart/20261222T172500Z/`
- 任务 `task_3080b4315287466a`；意图 `rtry_be5318eb7c324413`；run1 `run_d84d1c2d02dc46b0`（timeout，exit -15）→ run2 `run_d1ad385320af47d0`（completed）
- 步骤（真实三段）：
  1. 测试配置把 `codex.timeout_seconds` 设为 4s（改测试库数据 + `POST /api/agents/codex/health` 重载）→ 真实 codex 以「执行超时（4.0 秒），已终止进程」失败；ACK 闸门固定「Receipt 已提交、尚未结算」窗口 → `kill -9` 云端；
  2. 重启云端（先把超时恢复 900s）→ 执行器重传 → 云端用回执做恢复结算 → 持久化 `RetryIntent`（`pending`，`not_before=01:25:30`，退避 15s）→ `retry_count=1`；
  3. 在退避窗口内再次 `kill -9` 云端（意图尚未启动）→ 确认意图仍在 PG（pending）→ 第三次启动云端 → 恢复流程发现该意图并启动：`status=launched`、`new_run_id=run_d1ad385320af47d0`、attempt=2；新 run 真实跑完 → 任务 `succeeded`，意图 `done`，`retry_count` 仍为 1（没有重复扣），仅 1 条意图，名额归零，Outbox 清空；云端日志含 intent_id 与新 run_id。
- 说明：本轮真实观察到「实时路径的重试不会产生 RetryIntent（由调度器进程内重试）」，RetryIntent 是恢复路径（重启后按回执结算）的持久化决策 —— 因此场景 E 采用「先崩在结算前、重启生成意图、意图启动前再崩」的真实两段崩溃来验证，未降低标准。
- 证据：`intent_before_kill.json`、`intent_after_restart.json`、`runs_after_restart.json`、`cloud_restarted_1.log`、`cloud_restarted_2.log`。

### 场景 F：取消与结果恢复竞争（10 轮）— PASS（10 轮 × 全部不变量通过）

- 证据目录：`artifacts/phase3-real-e2e/F_cancel_vs_result_race/20261222T181402Z/`
- 结构：先跑 1 轮校准（真实耗时 D=51.26s），再做 10 轮竞争：
  - 第 1–5 轮「耗时窗口」：在 (0.5–1.15)×D 时刻调用取消；
  - 第 6–10 轮「闸门窗口」：ACK 延迟 5s 把结算窗口拉宽，在确认「结果已写本地 Outbox 且云端已落 Receipt」后调用取消。
- 结果：

| 轮 | 模式 | 取消时刻（距 run 开始） | 取消时状态（任务 / run / 云端 Receipt） | 取消 HTTP | 最终终态 | 子任务 | run | Receipt | RetryIntent |
|---|---|---|---|---|---|---|---|---|---|
| 1 | 耗时窗口 | 49.96s | running / completed+running / 1 | 200 | cancelled | 2（1 completed, 1 cancelled） | completed + cancelled | 1 | 0 |
| 2 | 耗时窗口 | 40.04s | aggregating / completed / 1 | 200 | cancelled | 1 completed | completed | 1 | 0 |
| 3 | 耗时窗口 | 57.85s | succeeded / completed / 1 | 409 | **succeeded**（结果赢） | 1 completed | completed | 1 | 0 |
| 4 | 耗时窗口 | 43.48s | running / running / 0 | 200 | cancelled | 1 cancelled | cancelled | 0 | 0 |
| 5 | 耗时窗口 | 28.16s | running / running / 0 | 200 | cancelled | 1 cancelled | cancelled | 0 | 0 |
| 6 | 闸门窗口 | 结果已到（Receipt 1） | running / running / 1 | 200 | cancelled | 1 cancelled | cancelled | 1 | 0 |
| 7 | 闸门窗口 | 结果已到（Receipt 1） | running / running / 1 | 200 | cancelled | 1 cancelled | cancelled | 1 | 0 |
| 8 | 闸门窗口 | 结果已到（Receipt 1） | running / running / 1 | 200 | cancelled | 1 cancelled | cancelled | 1 | 0 |
| 9 | 闸门窗口 | 结果已到（Receipt 1） | running / running / 1 | 200 | cancelled | 1 cancelled | cancelled | 1 | 0 |
| 10 | 闸门窗口 | 结果已到（Receipt 1） | running / running / 1 | 200 | cancelled | 1 cancelled | cancelled | 1 | 0 |

分布：`cancelled` 9 轮 + `succeeded` 1 轮（第 3 轮取消时任务已终态，API 返回 409，属于「已终态任务拒绝取消」的正确行为）。
- 每轮逐项断言（`rounds.json` 内含每轮 `checks` 与 `state_diff_after_terminal`）：
  - `task_terminal`：任务最终进入终态（cancelled/succeeded），无悬挂；
  - `cancel_api_200_or_409`：取消接口返回 200（受理）或 409（已经终结）；
  - `no_duplicate_runs_per_subtask`：同一子任务不会出现第二个 run；
  - `receipts_unique_per_result` / `receipts_at_most_one_per_run`：result_id 唯一、每个 run 最多 1 条 Receipt；
  - `no_reschedule_after_terminal`：终态后 6s（含一个 3s 对账周期）内任务/子任务/run 状态、意图数、回执数都不再变化；
  - `slots_balanced`：`sum(agents.active_runs) == 真实处于 running/pending/cancelling 的 run 数`（实测为 0）；
  - `cancelled_no_retry_intent` / `cancelled_budget_untouched`：cancelled 的任务不产生 RetryIntent，`retry_count` 保持 0（若出现 `cancel_confirmed=False` 还额外断言无重试）；
  - 10 轮逐轮均通过（`rounds.json` 中 `all_ok: true`）。
- 终态后遗留 Outbox：待确认 `pending=0`；死信 3 条（`outbox_leftover_dead_letters.json`，`dead_letter_reason="该 run 已有不同的历史终态结果"`），来自「取消后 run 仍回报失败结果」的轮次——云端按 F6 语义拒绝、执行器落死信，符合设计。
- 结论：**PASS**。10 轮覆盖了「取消先到、结果后到」「结果先到、取消在结算前到」「任务已终态取消被拒」三种真实时序；无重复结算、无终态被覆盖、无取消后重试、名额不泄漏。

## 3. 核心不变量逐条核对

| 不变量 | 验证场景 | 结果 |
|---|---|---|
| 同一个 result_id 不会重复创建 Receipt | A/C/D/B | PASS（每例仅 1 条 Receipt；重传 `duplicate_count=1` 不新增行） |
| 同一个 run_id 不会被重复结算 | C/D/E/F | PASS（`runs=1`/每子任务 1 个 run；无重复 settle） |
| 已经终态的任务不会被迟到结果覆盖 | F（闸门窗口）/D/E | PASS（取消后终态保持 cancelled；被恢复结算只写回执 reconcile 字段） |
| Outbox 只有在收到有效 ACK 后才删除记录 | A/B/C/D | PASS（ACK 前 Outbox 保留；ACK 后清空） |
| 网络断开期间的终态结果不会丢失 | B | PASS（阻断 55s，结果落 SQLite，恢复后自动补传成功） |
| Receipt 已持久化但 ACK 丢失时，重传是幂等的 | D | PASS（`duplicate_count=1`，1 条 Receipt，1 个 run） |
| RetryIntent 不会因为服务端重启丢失 | E | PASS（两次 kill -9 后仍在 PG；恢复后启动并 `done`） |
| 同一个子任务不会因为并发恢复而重复扣重试预算 | E | PASS（`retry_count=1`，单条意图） |
| 取消确认后不会继续重试 | F | PASS（cancelled 轮次 `retry_count=0`、无 RetryIntent；`cancel_confirmed=None` 轮次也无重试） |
| 活动 Agent 名额不会泄漏或重复归还 | A–F 全部 | PASS（每场景末尾 `sum(agents.active_runs)=0`，且与真实 open run 数相等） |
| 失败任务和成功任务都能通过日志还原完整执行过程 | A–F | PASS（`cloud.log`/`executor.log` 含 task/run/result 与 codex argv、超时原因） |

## 4. 数据库状态变化（每场景 before/after 快照）

每个场景的 `db_before.json` / `db_after.json` 保存了 `tasks/subtasks/agent_runs/agent_result_receipts/agent_retry_intents/agents` 六张表的完整行：

| 场景 | 任务终态 | runs | receipts | retry_intents | 备注 |
|---|---|---|---|---|---|
| A | succeeded | 1（completed） | 1（acked） | 0 | 正常链路 |
| B | succeeded | 1（completed） | 1（acked，dup 0） | 0 | 断网 55s，恢复后补传 |
| C | succeeded | 1（completed） | 1（acked，dup 1） | 0 | kill -9 执行器后重启补传 |
| D | succeeded | 1（completed） | 1（acked，dup 1） | 0 | 云端 ACK 前 kill -9 后重启 |
| E | succeeded | 2（timeout→completed） | 2（run1 failed/timeout，run2 completed） | 1（done） | 意图恢复续跑，`retry_count=1` |
| F | 10 cancelled + 1 succeeded（含校准轮共 11 个任务） | 12 | 9 | 0 | 见场景 F 表 |

## 5. 日志与证据位置

- 仓库内 artifacts（本地保留，未提交以控制仓库体积；`git status` 干净）：`~/myAgent-p3real/artifacts/phase3-real-e2e/`
- 每个场景目录含：`summary.json`（逐条 PASS/FAIL 与证据摘要）、`checks`、`cloud.log`、`executor.log`、`commands.log`、`db_before.json`、`db_after.json`、`outbox_*.json`、`ids*.json`、`meta.json`
- 关键原始文件：
  - A：`outbox_timeline.json`、`result_ids.txt`
  - B：`pf_rules.conf`、`pf_blocked.flag`、`pf_restored.flag`、`probe_during_block.json`、`probe_after_restore.json`、`outbox_during_outage.json`、`executor_outage_log_tail.txt`
  - C：`kill9_evidence_10708.json`、`outbox_before_kill.json`、`receipt_at_kill_window.json`
  - D：`ack_intercept_markers.json`、`receipt_before_kill.json`、`receipt_at_kill_window`、`cloud.log`/`cloud_restarted.log`
  - E：`intent_before_kill.json`、`intent_after_restart.json`、`runs_after_restart.json`、`cloud_restarted_1.log`、`cloud_restarted_2.log`
  - F：`calibration.json`、`round_01..10.json`、`rounds.json`、`outcome_distribution.json`
- 运行期终端日志（本机）：`/tmp/p3_{a,b,c,d,e,f}_run*.log`；环境检查演练日志：`~/.hermes/cache/scratch/p3real-e2e/logs/`

## 6. PASS / FAIL / BLOCKED / NOT RUN 汇总

| 场景 | 结果 | 检查项 |
|---|---|---|
| A 正常执行与结果确认 | PASS | 19/19 |
| B 真实网络断开期间产生终态结果 | PASS | 23/23 |
| C Mac Agent 真 kill -9 | PASS | 21/21 |
| D Receipt 已提交、ACK 前云端崩溃 | PASS | 26/26 |
| E 云端重启后恢复 RetryIntent | PASS | 34/34 |
| F 取消与结果竞争（10 轮） | PASS | 10/10 轮全部不变量通过（脚本共 53 项检查全绿） |
| 迭代记录（脚本自身问题，非产品缺陷） | — | 首轮 A 采样窗口太短漏采 Outbox（加 1s ACK 延迟观测窗口）；首轮 B pfctl 路径写错（`/usr/bin` → `/sbin`）；首轮 C/F 断言取列/假设（「只有 1 个 run」与多子任务计划不符、死信行被当成遗留 pending、回执 reconcile 元数据在终态后才补齐）已改为按不变量断言；D/E 首轮断言在「run 行尚未结算」「云端已停仍调 HTTP」处误报，已改为读回执 payload / 直接查 DB。失败目录保留在 artifacts 中可审计，最终结论以 PASS 目录为准。 |

NOT RUN（本轮明确未覆盖）：
1. 真实公网/跨机链路（本轮 Mac 与云端同机，经真实 TCP + pf 包过滤，非 WAN 网络）；
2. 真实旧执行器二进制与新云端混跑；
3. 华为云 ECS 上以 PostgreSQL 部署本轮代码；
4. 执行器 `kill -9` 发生在「结果写入 SQLite 事务中间」的极窄窗口（本轮杀在结果已提交之后）；
5. 多副本云端（多实例选主并发）下的传输/重试；
6. 真实 `codex` 之外的其他 CLI（claude/hermes）执行路径。

## 7. 发现的问题与复现步骤

### 问题 1（生产缺陷，PG 迁移路径）：`alembic upgrade head` 在 PostgreSQL 上失败

- 复现：
  ```bash
  cd ~/myAgent-p3real
  DATABASE_URL="postgresql+asyncpg://postgres@127.0.0.1:55432/myagent_e2e" \
    LC_ALL=en_US.UTF-8 .venv/bin/alembic upgrade head
  ```
- 结果：
  ```
  sqlalchemy.exc.ProgrammingError: column "supports_workspaces" is of type boolean but default expression is of type integer
  [SQL: ALTER TABLE devices ADD COLUMN supports_workspaces BOOLEAN DEFAULT 0 NOT NULL]
  ```
- 根因：`migrations/versions/c3d4e5f6a7b8_devices扩展设备资料.py:25` `("supports_workspaces", sa.Boolean(), "0")`；`migrations/versions/d0e1f2a3b4c5_agent_retry_intents.py:46` 的 `switched Boolean server_default="0"` 同理。SQLite 允许布尔列用整数字面量默认值，PostgreSQL 不允许。
- 影响：只用 SQLite 的部署不受影响（`alembic upgrade head` 在 SQLite 上 exit 0）；但「PostgreSQL + alembic」部署会中断。本轮云端靠应用自己的 `init_db()`（create_all）建库（29 张表），`/health` 正常，所以不影响本轮场景结论。
- 建议修法（交 ChatGPT，本轮未改）：两处布尔默认值改为 `sa.text("false")`（或去掉 `server_default`）。
- 证据：`/tmp/alembic_e2e.log`、`~/myAgent-p3real/artifacts`；SQLite 对照 `/tmp/alembic_sqlite.log`。

### 观察 1（非缺陷，F 场景观察）：取消与结果到达相撞后的收口

- 当 ΔT 较小、取消与结果几乎同时发生时：任务终态为 `cancelled`、run 状态 `cancelled`，同时 PG 里存在该 run 的 `completed` Receipt（`reconciled_at` 在终态之后被恢复结算补齐）。终态保持 `cancelled` 未被结果覆盖，无 RetryIntent，`retry_count=0`，名额归零 —— 与「已终态不被迟到结果覆盖」「不重复结算」一致。
- 被取消 run 若仍向云端回报失败结果：云端按历史终态冲突拒绝（F6 语义），执行器把它落入本地死信区（`outbox_leftover_dead_letters.json`，`dead_letter_reason` 含冲突原因），既不丢证据也不再重发 —— 符合 F7 设计。故终态后 Outbox 里允许存在死信行，只要求无待确认行。

### 观察 2（测试环境）：真实 planner 对同一提示词可能拆出多个子任务

- 10 轮里出现 1 次拆成 3 个子任务（`sub_07c4a9…` 完成，其余 2 个被取消），对应 2 个 run；不变量按「每个子任务恰好 1 个 run」核对通过。非缺陷。

## 8. 是否需要修改生产代码

- 本轮六个场景**不需要**为功能修改生产代码：Phase 3 的 Outbox / Receipt / ACK / RetryIntent 语义在真实环境全部成立。
- 需要修的是 **PostgreSQL 迁移脚本**（问题 1，两行 `server_default`），属部署路径缺陷，不影响 SQLite 用户；建议由 ChatGPT 在 `fix/phase3-result-delivery-integrity-20261223` 后续提交里修。
- 本轮未修改任何 `src/`、未改 `main`、未合并 PR；测试脚本与报告放在 `test/phase3-real-environment-e2e-20261223`。

## 9. 尚未覆盖的风险

1. 跨机 WAN 链路（真实断网/恢复的 TCP 行为、NAT 超时）未覆盖：本轮 pf 阻断在真机上验证了「不可达→恢复」语义，但都发生在同一台 Mac 的 loopback 路径上；
2. 结果写入 SQLite 事务与 `kill -9` 重叠的窄窗口未覆盖（本轮杀在结果已提交之后）；
3. 多副本云端（leader 切换）与 PostgreSQL 上的 dispatcher 全链路并发未覆盖；
4. 真实旧版执行器与新云端混跑兼容性未覆盖；
5. 仅用 `codex`（DeepSeek）一种真实 CLI 验证；`claude`/`hermes` 适配器的真实执行未在本轮覆盖；
6. 只读任务为主，写入类/需要审批的子任务未在本轮真实环境覆盖。

## 10. 结论

**PASS**：六个要求的真实环境场景（A 正常执行确认、B 真实网络断开补传、C 执行器 kill -9 恢复、D Receipt 已提交 ACK 前云端崩溃、E 云端重启恢复 RetryIntent、F 取消与结果竞争 10 轮）全部通过，11 条核心不变量逐条成立；真实运行环境（Mac 真实进程 + 真实 codex CLI + 真实 PostgreSQL 16.9 + 真实 TCP/pf 阻断）与生产环境隔离、未触碰生产实例与生产库。

唯一需要后续处理的是第 7 节问题 1（PostgreSQL 迁移脚本布尔默认值，属既有的 PG 部署路径缺陷，本轮不改生产代码）。
