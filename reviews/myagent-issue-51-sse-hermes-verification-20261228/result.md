# MyAgent PR #58 独立验证报告（Hermes）

**验证者：** Hermes（独立验证）
**仓库：** `shixiong-sun/myAgent`
**PR：** [#58](https://github.com/shixiong-sun/myAgent/pull/58)（`feat/issue-51-console-sse-refresh-20261228` → `feat/myagent-0.1v-console-20261228`，Open）
**必须验证的精确 HEAD：** `8b1ff40b54afda8b15bb2ad264c6f061442280c0`（隔离克隆 detached checkout，`git rev-parse HEAD` 实测一致）
**报告路径：** `reviews/myagent-issue-51-sse-hermes-verification-20261228/result.md`
**验证时间：** 2026-12-28（UTC+8）

---

## 0. 最终结论

**PASS WITH OBSERVATIONS（通过，带观察项——含 3 个已实证的 P2 级问题，建议合并前修复 #1/#3）**

控制台 SSE 主链路在真实 Chromium 中端到端可用：带 `X-API-Token` 头的 fetch 流式订阅（无原生 EventSource、URL 不含 Token）、事件驱动自动刷新（实测延迟 752ms）、任务详情随子任务/Run/日志/报告自动更新、断连后指数退避重连并携带 `Last-Event-ID` 续传、页面隐藏停流/恢复精确恢复 1 条全局 + 1 条任务级订阅、终态任务无重连风暴、切换任务正常。全部自动化门禁通过（505 passed / ruff / mypy clean）。

但以下 3 个 P2 问题**均已在真实浏览器实证**，其中两个是 Codex Review 已指出且本 HEAD 仍未修复的：

| # | 问题 | 严重度 | 状态 |
|---|---|---|---|
| 1 | **连续事件流会饿死刷新**：`scheduleEventRefresh` 是纯 350ms debounce（每个事件 clearTimeout 重启），且 SSE 健康时 8s 兜底轮询被跳过 → 高频事件期间概览/列表/详情持续过期。实测 9 秒事件雨（71 个新任务，任务总数 4→75）期间概览 **0 次刷新**，唯一一次更新发生在雨停后约 6 秒 | P2 | **复现**（Codex 提出，未修复） |
| 2 | **详情日志只显示最旧 200 条**：`logs_of` 仍按 `id` 升序 + `limit`，`/logs?limit=200` 返回最旧段；>200 行任务的详情面板看不到最新日志（`NEWEST-TAIL` 实测不在返回中） | P2 | **复现**（Codex 提出，未修复） |
| 3 | **修改 API Token 后任务级 SSE 不恢复**：保存新令牌会 `stopEventStream()`（连带停掉任务级流）但只重启全局流；任务级 SSE 中断后不再重建（改回正确令牌也不恢复），需重新打开详情面板 | P2 | **新发现（本轮实证）** |

---

## 1. 验证环境与隔离

- 隔离克隆：`mktemp` 风格独立目录 `~/.hermes/cache/scratch/pr58-verify/repo`（验证后已删除），`git checkout 8b1ff40…`，工作区干净（`uv.lock` 未被改写）。
- 改动范围（vs merge-base `4366030a`）：`src/agent/web/admin.html` +246−5、`tests/unit_tests/test_admin_sse_contract.py` +46（新增）。无后端事件系统改动，无迁移。
- 隔离服务：`FakeLLM` + capability 键控 `FakeAdapter`（`probe_fail` 立即失败 / `code_edit` 0.3s 成功）+ 独立 SQLite + 127.0.0.1:8800 + 随机临时令牌（报告只出现其长度与哈希，不出现令牌值）。虚构任务 T1–T4。
- 浏览器：**真实 Chromium（HeadlessChrome/158.0.0.0，Macintosh）**，会话 `pr58`，经 `Page.bringToFront` 处理 headless 可见性。探针以 `Page.addScriptToEvaluateOnNewDocument` 在文档加载前注入：包装 `window.fetch` 记录 SSE 请求（URL、方法、`Last-Event-ID`、Token 头**仅记录长度+哈希**、URL 是否含 token、状态/错误），并挂 DOM MutationObserver（over-cards/over-status/over-attention/tasks-list/appr-list/events-list/详情面板）。
- 用户原仓库 `/Users/sunchangpeng/myAgent` 验证前后只读快照逐字节一致（`fix/task-recovery-heartbeat-20261210` @ `89ad1e62`，未提交改动不变）；未运行生产服务、未读取真实凭据、未部署。

---

## 2. 自动化测试（实际命令 / 退出码 / 原始结果）

| 命令（隔离克隆，venv Python 3.12.12 / uv 0.10.7） | 退出码 | 原始输出 |
|---|---|---|
| `uv run pytest tests/unit_tests/test_admin_sse_contract.py -q` | 0 | `3 passed in 2.42s` |
| `uv run pytest tests/integration_tests/test_events_stream.py -q` | 0 | `8 passed in 1.73s` |
| `uv run pytest tests/integration_tests/test_task_monitor_api.py -q` | 0 | `5 passed in 1.34s` |
| `uv run pytest -q`（全量） | 0 | **`505 passed, 3 skipped in 44.75s`**（0 failed，无 flaky 复现） |
| `uv run ruff check src/ tests/` | 0 | `All checks passed!` |
| `uv run mypy --strict src/` | 0 | `Success: no issues found in 106 source files` |

注：新增契约测试 `test_admin_sse_contract.py` 为对 `admin.html` 的静态字符串断言（fetch+Token 头、重连/可见性函数存在、详情资源刷新路径），能锁定关键实现形态，但对运行时行为（并发/竞态/时序）无覆盖——由本轮浏览器实测补足。

---

## 3. 真实浏览器验证证据

以下证据全部来自注入探针的运行时记录（原始 JSON 存 `~/.hermes/cache/scratch/pr58-evidence/`：`sse_log.json`、`dom_updates.json`、`overview_samples.json`）。

### 3.1 SSE 鉴权（§三.1）

- 页面加载即建立 `GET /api/events`：**HTTP 200**；请求头含 `x-api-token`（探针仅记录 `present(len=22, hash=3459038)`，值未落任何日志）与 `accept: text/event-stream`；**`tokenInUrl: false`**（URL 无任何 token 参数）。
- 页面代码不含 `new EventSource`（静态 grep + 运行时 DOM 检查均为 false）——使用 fetch 流式读取，不依赖原生 EventSource 绕过头鉴权。✅

### 3.2 全局事件刷新（§三.2）

- 三个虚构任务在服务端变为 `awaiting_approval` 后，页面概览无需手动刷新即显示「待审批 3」；T1 服务端变为 failed、T3 变为 rejected 后，概览状态分布自动更新为 `rejected 1 / failed 1 / awaiting_approval 1`（刷新页面验证前的服务端动作、页面自动跟进）。✅
- 任务列表/审批列表按当前激活标签刷新（§四「只刷新必要页面」）：实测事件驱动刷新请求序列为 `overview → tasks?limit=50 → 当前打开详情的全套资源`，切到非任务相关标签时不触碰其数据。✅

### 3.3 任务详情刷新（§三.3）

- 打开 T2 详情（UI 点击「详情」）即建立任务级订阅 `GET /api/tasks/{T2}/events`（HTTP 200，头含 Token，URL 无 Token）。✅
- 子任务/Run/报告：T2 批准子任务后自动经历 ready→running→completed 并生成 Run 行与汇总报告——面板自动更新为 `succeeded`、`completed` 行、报告段出现（`reportShown: true`）。✅（T4 详情在批准计划后同样自动从无子任务行变为 blocked 行）
- `run_log`/日志段：详情面板新增「执行日志」表（时间/类型/级别/内容），事件驱动刷新路径会重拉 `/logs?limit=200`。**但**在 >200 行日志的任务上只能看到最旧 200 条（见 §3.7 P2 #2）。⚠️

### 3.4 事件 → 页面更新延迟实测（§三.4）

- 方法：页面内直接 `fetch POST /api/tasks/{T2}/subtasks/{sid}/approve`（t0=Date.now()），MutationObserver 捕获概览 DOM 首次变化时间 t1。
- 实测：**`approve 200 → over-cards / over-status / over-attention 三块同时在 +752ms 更新`**（350ms debounce + SSE 传输 + 刷新请求耗时），服务端任务随后收敛 `succeeded`。非肉眼判断。✅

### 3.5 断线与恢复（§三.5）

以「kill -9 隔离服务进程 7 秒后重启同端口」制造真实连接中断（emulateNetworkConditions 不影响已建立连接，弃用）。断连标记 t0 后的客户端行为（探针原始记录）：

| t（相对 t0） | 请求 | Last-Event-ID | 结果 |
|---|---|---|---|
| +50.3s | GET /api/events | **1** | Failed to fetch（退避 1s 后首试） |
| +52.3s | GET /api/events | **1** | Failed to fetch（+2s） |
| +56.3s | GET /api/events | **1** | Failed to fetch（+4s） |
| +63.3s | — | — | **兜底轮询 `GET /api/overview`**（SSE 断开期间 8s 兜底生效） |
| +64.4s | GET /api/events | **1** | **HTTP 200 重连成功** |

- 重连请求全部携带 `Last-Event-ID: 1`（客户端收到的最后事件 id），指数退避 1→2→4→8s，恢复后 200。✅
- 兜底轮询：断开期间以 ~8s 间隔发起 `/api/overview`（+55.3s、+63.3s 两次记录）；重连成功后立即一次性刷新 `overview → tasks → 当前详情全套（task/subtasks/runs/logs/report）`，随后回归事件驱动、无周期轮询（恢复后请求序列实证）。✅
- 回放/实时无重复刷新错乱：重连后 DOM 无抖动（事件去重 `rememberEvent` 生效；详见 §4 观察项 2）。

### 3.6 页面隐藏与恢复（§三.6）

以覆盖 `document.visibilityState` + 派发 `visibilitychange` 模拟（页面内监听器语义与真实隐藏一致）：

- **隐藏**：两条流立即停止（随后 3 秒内 **0 个新 SSE 请求、0 次 DOM 更新**——期间服务端确实在发布事件：T4 计划批准 200）。✅
- **恢复**：**恰好 2 条**新订阅——`GET /api/events`（**Last-Event-ID: 1**）+ `GET /api/tasks/{T4}/events`（**Last-Event-ID: 289**，任务级游标跨隐藏/恢复保留——`0f8e7f5` 修复点实证），均 200；随后 12 次 DOM 更新完成追平。无重复订阅、无重复轮询。✅

### 3.7 任务终态与切换（§三.7）

- T1（failed 终态）详情打开后 **5 秒内仅 1 次**任务级 SSE 请求，无重连风暴（`d1149a6` 实证）。✅
- 关闭 T1 详情 → 打开 T3（rejected 终态）详情：新任务 SSE 正常建立（HTTP 200，`ff43690` 实证——终态详情流结束后仍可打开其他任务）。✅
- 全局流在全程保持单条，未因任务切换重复建立。✅

### 3.8 Token 修改（§三.8）

把页面令牌改为错误值并点「保存」：

- 全局流立即以**新 Token**（哈希 `-1933643638` ≠ 旧 `3459038`）重连，URL 无 Token，服务端对错误令牌返回 **401**（鉴权真实生效），并按退避持续重试；改回正确令牌保存后全局流 **200 恢复**（哈希回到 `3459038`）。全程 `tokenInUrl: false`，令牌值未出现在任何日志。✅（全局部分）
- **❌ 任务级流缺陷（§0 问题 #3）**：保存新令牌后 5 秒内 `/api/tasks/{T4}/events` 重连请求为 **0**（旧流被 `stopEventStream()` 连带中止，但没有任何代码重启任务级流）；改回正确令牌后仍为 **0**，详情面板保持静默，直到手动重新打开详情才重建（重建后正常）。**复现步骤**：打开任一非终态任务详情 → 修改页面 API Token 并保存 → 观察任务级 SSE 不再重建（全局正常）→ 改回正确令牌保存 → 仍不恢复 → 关闭并重新打开详情 → 恢复。根因：`save` 处理器只调用 `stopEventStream(); startEventStream();`，而 `stopEventStream()` 内部会连带 `stopDetailEventStream()`，缺少对应的 `startDetailEventStream(state.detailTaskId)`。

### 3.9 两个未修复 P2 的实证（§0 #1/#2）

**#1 连续事件流饿死刷新**（复现步骤）：

1. 页面停在概览标签，注入 300ms 采样器记录「任务总数」文本与 DOM 变更时间戳；
2. 服务端以 ~130ms 间隔连续提交新任务，持续 9 秒（共 72 次 POST，71 个新任务，每次产生多条 SSE 事件，事件间隔 < 350ms debounce 窗口）；
3. 结果：采样窗口 24.3s 内「任务总数」4→75，但概览 DOM **只更新 1 次（+17.7s，雨停后约 6 秒）**；事件雨全程（9 秒）概览零刷新。期间 SSE 健康（eventConnected=true），8s 兜底被跳过——与 Codex P2 描述一致，纯 debounce 无 maxWait，未修复。影响：高频 `run_log` 任务运行期间，概览/任务列表/详情持续过期（数据不丢，事件停后自动追平）。

**#2 详情日志只显示最旧 200 条**（复现步骤）：

1. 向 T2 的 `execution_logs` 直接插入 251 条虚构日志（临时 SQLite，第 251 条含标记 `NEWEST-TAIL`）；
2. `GET /api/tasks/{T2}/logs?limit=200` → 返回 200 条：first=`任务状态：pending → planning`（最旧），last=`虚构历史日志 #194`，**`NEWEST-TAIL` 不在返回中**；
3. 打开 T2 详情面板：「执行日志」表首行同为最旧的真实日志——最新日志对用户不可见。`logs_of`（task_service.py:983-991）仍为 `order_by(id).limit(limit)` 升序取前 N，未修复。

---

## 4. 重点代码审查结论（对照 §四）

| 审查点 | 结论 |
|---|---|
| 全局/任务级 SSE 重复建立 | 未发现重复：`startEventStream` 以 `eventController/eventRetryTimer` 防重入；`startDetailEventStream` 以 `sameTask/detailEventFinished/controller/retryTimer` 防重入并正确处理任务切换（generation 递增使旧流退出）。实证：全程全局流仅 1 条，任务级同时最多 1 条 |
| 事件去重误丢 | `rememberEvent` 以 `[at, task_id, kind, subtask_id, agent_id, message]` 六元组去重（`df8dd89` 已消除歧义）。正常事件有 subtask_id/agent_id/时间戳区分；残余误丢边界：同一毫秒、同任务、同 kind、同文案且 subtask_id/agent_id 均空的两条不同事件会被误判重复（概率极低，观察项） |
| Last-Event-ID 续传 | 正确。全局流跨断连（lastId=1）与跨隐藏（lastId=1）、任务级流跨隐藏（lastId=289）实证续传；仅接受纯数字 id（`/^\d+$/`），回放帧带 id、实时帧无 id 的服务端设计与客户端「最后见到的 id」语义兼容 |
| 任务切换/终态/隐藏竞态 | 未发现错误状态：切换任务走 `stop→重置游标→新流`；终态（EOF + 状态检查）置 `detailEventFinished` 停止重连；隐藏停流保留游标、恢复精确重建。观察项：关闭详情按钮只清 `detailTaskId`，`detailStreamTaskId` 残留旧任务 id（无害：重新打开时 `sameTask=false` 走全量重置） |
| 请求失败堆积刷新 | 无堆积：`refreshFromEvent` 以 `eventRefreshRunning/eventRefreshDirty` 合并并发触发为一次尾部补刷（finally 重调度一次）；失败静默由兜底轮询接管 |
| 只刷新必要页面 | 实证：事件刷新 = `loadOverview` + 当前激活标签（仅 tasks/approvals/events 三者）+ 当前打开的详情；Agent/设备/记忆/工具/自维护标签不被触碰 |
| run_log 异步落库 → 页面可见性 | 事件驱动刷新会重拉 logs；若 SSE 事件先于落库可见，下一次事件或兜底轮询会补上（最终一致）。**但在 >200 行任务上该路径只拿得到最旧 200 条（P2 #2），使「看到最新日志」失效** |

---

## 5. 发现的问题（含复现步骤）与严重度

1. **P2 连续事件流饿死刷新**（Codex 提出，未修复，已复现）— 复现步骤见 §3.9 #1。建议：把纯 debounce 改为「350ms debounce + 最大等待上限（如 2s 必刷）」的节流，或对 `run_log` 类事件单独低频节流。
2. **P2 详情日志只显示最旧 200 条**（Codex 提出，未修复，已复现）— 复现步骤见 §3.9 #2。建议：`logs_of` 改为 `order_by(id desc).limit(N)` 后在 API 层反转，或支持 `?order=desc` / 游标参数。
3. **P2 修改 Token 后任务级 SSE 不恢复**（本轮新发现，已复现）— 复现步骤见 §3.8。建议：`save` 处理器在 `startEventStream()` 后追加 `if (state.detailTaskId) { startDetailEventStream(state.detailTaskId); }`（与 visibilitychange 恢复分支一致）。
4. 【观察】去重六元组在「同刻同任务同 kind 同文案且无 subtask_id/agent_id」时可误丢不同事件（§4）。
5. 【观察】`detailStreamTaskId` 关闭面板后残留（无害）。

## 6. 尚未覆盖的边界

1. 真实高频 `run_log`（每秒 >5 条的单任务输出流）未直接模拟——事件雨以 chat/task_status 事件近似，二者走同一 `handleSseFrame → scheduleEventRefresh` 路径，饥饿结论可迁移。
2. PostgreSQL 后端、反向代理（nginx 缓冲/超时）下的 SSE 行为；移动端 App 的事件流未测。
3. 隐藏超过重连退避上限（30s）后的行为、服务端心跳（15s）对客户端判定的影响未专项测试。
4. 回放 + 实时混合流下服务端水位去重与客户端 `rememberEvent` 双重去重的交界（同刻同指纹事件）未构造专项用例。
5. 多标签页同时打开 /admin 时的多流行为未测（每标签各自两条流，服务端队列为每订阅独立）。
6. 非 Chromium 浏览器（EventSource 兼容性无关，fetch 流式读取的 Safari/Firefox 差异）未测。

## 7. 隔离清理与原工作区确认

- 隔离服务已停止（8800 无监听，进程 `kill -9` 确认）；隔离克隆/venv/SQLite 数据目录已删除。
- 测试与浏览器原始证据留存于 `~/.hermes/cache/scratch/pr58-evidence/`（`sse_log.json`、`overview_samples.json`、`dom_updates.json`、各 pytest/ruff/mypy 日志、仓库前后快照）。
- 用户原仓库 `/Users/sunchangpeng/myAgent` 前后快照 `diff` 为空：分支 `fix/task-recovery-heartbeat-20261210` @ `89ad1e62`、未提交改动与 diff 摘要完全一致 —— **原工作区未被触碰**。
- 本报告经 GitHub Contents API 提交至 `feat/issue-51-console-sse-refresh-20261228`（提交前 HEAD=`8b1ff40b…`），仅新增本报告文件；提交后从远程回读核对 SHA256 一致。
