# MyAgent PR #58 独立验证报告（Hermes）

**验证者：** Hermes（独立验证）
**仓库：** `shixiong-sun/myAgent`
**PR：** [#58](https://github.com/shixiong-sun/myAgent/pull/58)（`feat/issue-51-console-sse-refresh-20261228` → `feat/myagent-0.1v-console-20261228`，Open）
**报告路径：** `reviews/myagent-issue-51-sse-hermes-verification-20261228/result.md`
**报告版本：** 第 2 轮（修复后复验，2026-12-28 UTC+8；第 1 轮全文存档于文末）

---

## 0. 最终结论（第 2 轮）

**PASS WITH OBSERVATIONS**

第 1 轮的 3 个 P2 问题在本 HEAD `56f6e8dc20de938f4b195b0deba2e749d22cb00d` 上**逐项修复并经真实浏览器复验通过**（详见 §3/§4/§5）；六项自动化门禁全绿；第一轮已通过的功能（隐藏/恢复、断连重连、Last-Event-ID、终态停止、任务切换、审批实时刷新、详情资源刷新、8s 兜底）全部回归通过。尚存观察项均为低风险边界（§7）。

| 第 1 轮问题 | 本轮判定 |
|---|---|
| #1 连续事件流饿死刷新（纯 debounce 无 maxWait） | ✅ **PASS**：改为 350ms debounce + 2000ms maxWait 双计时器；实测 9.5s 事件雨（事件间隔 100–150ms）期间概览刷新 4 次（+2.06s / +4.12s / +6.13s / +8.24s），**刷新最大间隔 2102ms**，无堆积，最终状态追平 |
| #2 详情日志只显示最旧 200 条 | ✅ **PASS**：`logs_of` 改为 `id desc` 取最新 N 条后反转时间正序；API 实测 `limit=200` 返回 `tail-051…tail-250`（200 条、正序），`limit=1` 返回 `tail-250`，控制台详情面板含 `tail-250`、不含 `tail-000` |
| #3 修改 Token 后任务级 SSE 不恢复 | ✅ **PASS**：`save` 处理器补 `startDetailEventStream(state.detailTaskId)`；实测保存新 Token 后**全局与任务级两条流同时以新 Token 重连**（401 证明用新值），改回正确 Token 双流 200 恢复，Last-Event-ID（全局=1/8、任务级=275/449）跨 Token 修改保留，无重复订阅，URL 全程无 Token |

---

## 1. 验证 SHA 与修复范围

- 隔离克隆（仓库外全新目录，验证后已删）检出 `56f6e8dc20de938f4b195b0deba2e749d22cb00d`，`git rev-parse HEAD` 实测一致。
- 相对第 1 轮 HEAD `8b1ff40b` 的增量（`git diff --stat`）：`src/agent/services/task_service.py` +7−4（`logs_of` 最新 N 条 + 反转）、`src/agent/web/admin.html` +18−4（`eventRefreshMaxTimer` 双计时器节流、save 后重启任务级流、隐藏时清 maxTimer）、`tests/integration_tests/test_task_monitor_api.py` +30（新增 `test_logs_endpoint_returns_newest_limit_in_chronological_order`：251 条 `tail-000..tail-250` → 断言 `len==200`、`rows[0]=="tail-051"`、`rows[-1]=="tail-250"`）、`tests/unit_tests/test_admin_sse_contract.py` +3（锁定 maxTimer/startDetailEventStream 修复形态）、本报告文件。**除上述外无其他产品/测试改动。**

## 2. 自动化测试（实际命令 / 退出码 / 原始结果）

| 命令（隔离克隆，全新 `uv sync --group dev` venv，Python 3.12.12 / uv 0.10.7） | 退出码 | 原始输出 |
|---|---|---|
| `uv run pytest tests/unit_tests/test_admin_sse_contract.py -q` | 0 | **`3 passed in 2.53s`**（含新增 3 条断言） |
| `uv run pytest tests/integration_tests/test_task_monitor_api.py -q` | 0 | **`6 passed in 1.85s`**（含新增日志尾部正序用例） |
| `uv run pytest tests/integration_tests/test_events_stream.py -q` | 0 | `8 passed in 1.46s` |
| `uv run pytest -q`（全量） | 0 | **`506 passed, 3 skipped in 44.68s`**（0 failed；较上轮 +1 passed=新增日志用例，无 flaky 复现） |
| `uv run ruff check src/ tests/` | 0 | `All checks passed!` |
| `uv run mypy --strict src/` | 0 | `Success: no issues found in 106 source files` |

---

## 3. P2 #1 复验：事件刷新饿死（真实 Chromium，HeadlessChrome/158.0.0.0 / macOS）

方法：页面停留概览标签；服务端以 ~120–150ms 间隔（全部 <350ms）连续提交任务共 77 个、持续 9.5s（每个任务产生多条 SSE 事件）；页面以 250ms 采样器记录概览「任务总数」文本、MutationObserver 记录 `over-cards` 真实 DOM 变更时刻、fetch 包装器记录雨期间全部 API 请求。

**实测数据**：
- 雨期间概览真实 DOM 刷新 **4 次**，时刻为雨开始后 **+2059 / +4124 / +6133 / +8235 ms** —— 刷新间隔 ≈ **2.0s**，**最大间隔 2102ms**（= 2000ms maxWait + 刷新耗时），不再等到事件雨结束。✅
- 雨期间 API 请求共 **24 个**（`/api/overview` ×4 + 打开的 T2 详情 5 资源 ×4），对应 4 次刷新——`eventRefreshRunning/eventRefreshDirty` 合并机制生效，**无请求堆积**（未按事件数放大）。✅
- 雨停后最终状态追平：服务端任务总数 **81** = 页面概览显示 **81**。✅
- 对照第 1 轮：同参数事件雨下概览刷新 0 次、唯一一次在雨停后 ~6 秒——本轮行为完全改变。

## 4. P2 #2 复验：日志最新 200 条

虚构任务 T2，`execution_logs` 插入 251 条（`tail-000`…`tail-250`），另 T3 插入 3 条小日志：

| 请求/界面 | 实际结果 | 判定 |
|---|---|---|
| `GET /logs?limit=200` | 200 条；**first=`tail-051`、last=`tail-250`**；时间正序 | ✅ |
| `GET /logs?limit=1` | 1 条 = **`tail-250`**（最新 1 条） | ✅ |
| T3（小日志量）`limit=200` | 9 条全返回、正序（`small-0,1,2` 在尾部，前置状态日志保留） | ✅ |
| 控制台详情面板（打开 T2） | 日志表 **200 行**、首行 `tail-051`、**包含 `tail-250`**；不含 `tail-000`、不含旧真实日志（`pending → planning` 不在表中）——最新窗口覆盖旧日志 | ✅ |
| 运行中任务刷新 | T2 面板在事件驱动刷新后日志窗口保持最新段（`tail-059+`） | ✅ |

新增集成测试 `test_logs_endpoint_returns_newest_limit_in_chronological_order` 独立复跑通过（6 passed 之一）。

## 5. P2 #3 复验：Token 修改（Token 只记录长度+哈希）

环境：服务端令牌 A；页面打开非终态任务 T2 详情，确认全局 + 任务级两条流均以 A（`tokHash=461464252, len=22`）连接。

| 步骤 | 实测 | 判定 |
|---|---|---|
| 保存 Token B（与服务端不匹配） | **两条流均立即以 B（`tokHash=-559342552`）重连**：全局 ×3、任务级 ×3（1/2/4s 退避），全部 **401**；任务级重连请求 >0（第 1 轮为 0） | ✅ 修复生效 + 401 验证 |
| 全程 URL | 所有尝试 `tokenInUrl: false` | ✅ |
| 保存回正确 Token A | 两条流立即以 A 重连并 **HTTP 200**：全局（lastId=1）、任务级（**lastId=275**——游标未因 Token 修改丢失） | ✅ |
| 重复订阅 | 恢复后各仅 1 条活跃流（401 尝试为历史记录） | ✅ |
| Token B 完整会话 | 服务端重启为 Token B（页面仍 A → 401 循环）→ 保存 B → **全局 + 任务级双流 200**（`tokHash=-559342552`，全局 lastId=8、任务级 lastId=449）→ B 会话内触发事件 → 页面 5 次 DOM 更新 | ✅ |

## 6. 回归验证（第一轮通过功能，全部本轮重跑）

| 回归项 | 实测 |
|---|---|
| 子任务/AgentRun/日志/报告刷新 | T2、T1 批准子任务后详情自动更新：`ready→running→completed`、Run 行出现、报告段出现、日志窗口保持最新段 |
| 详情更新延迟 | T1：批准 POST → 详情面板 DOM 更新 **+737ms**（4 次 mutation，737–759ms） |
| 终态任务停止重连 | T1 收敛 `succeeded` 后 6 秒内任务级 SSE 新请求 **0 条** |
| 任务切换 | 关闭详情 → 打开另一任务（f0c8…）→ 新任务级订阅建立（恢复后 lastId=430） |
| 页面隐藏与恢复 | 隐藏：0 新请求/0 更新；恢复：**恰好 2 条订阅**（全局 lastId=5 + 任务级 **lastId=432**，各 200），无重复 |
| 断连重连 + Last-Event-ID | kill -9 服务 ~9s：全局（lastId=7）与任务级（lastId=449）**各自独立退避重连**（Failed to fetch 循环）；重启后双双 200 恢复，游标续传 |
| 8 秒兜底轮询 | 断连期间 `/api/overview` 以 ~8–14s 间隔持续发起（4 次记录，t=1798465814/828/836/844） |
| 审批列表实时刷新 | 审批标签下 API 拒绝 T3 → appr-list 自动移除该任务（观测窗口 ≤2.5s） |
| 恢复后事件驱动 | 断连恢复后触发批准事件 → 49 次 DOM 更新，链路正常 |

---

## 7. 与第一轮相比的变化与尚存问题

**变化**：3 个 P2 全部修复并实证（§3–§5）；新增 1 个日志正序集成测试 + 3 条契约断言；全量测试 505→506 passed。

**尚存问题（均为低风险观察项，不阻断合并）**：
1. 【观察】去重六元组 `[at, task_id, kind, subtask_id, agent_id, message]` 在「同刻、同任务、同 kind、同文案且 subtask_id/agent_id 均空」时仍可能误丢不同事件（正常事件有 subtask_id 区分，概率极低）。
2. 【观察】`refreshFromEvent` 每次重拉打开详情的全套 5 资源（含 `/logs?limit=200`）；在雨期间每次刷新 6 请求 × 每 2s 一次 = 稳态 3 req/s，可接受但高频任务 + 多详情同时打开时无倍增保护（当前 UI 单详情面板，实际不可达）。
3. 【观察】`detailStreamTaskId` 关闭面板后残留旧值（无害，重开走全量重置分支）。
4. 【观察，沿承】PostgreSQL / 反向代理 / 多 worker 与移动端 App 事件流未测；Safari/Firefox 的 fetch 流式兼容未测；隐藏超过退避上限（30s）行为未专项测试。
5. 【观察】本轮 `logs_of` 语义变更为「最新 N 条」——若有其他调用方依赖「最旧 N 条」语义需排查（当前仓库内唯一调用方为控制台与新增测试，`grep` 无其他消费方）。

## 8. 隔离清理与用户原工作区确认

- 隔离服务已停止（8801 无监听，进程 `kill -9` 确认）；隔离克隆/venv/SQLite 数据目录已删除。
- 测试与浏览器原始证据留存 `~/.hermes/cache/scratch/pr58r2-evidence/`（`sse_log.json`、`req_log.json`、`dom_updates.json`、6 项测试日志、仓库前后快照）。
- 用户原仓库 `/Users/sunchangpeng/myAgent` 复验前后只读快照 `diff` 为空：分支 `fix/task-recovery-heartbeat-20261210` @ `89ad1e62`、未提交改动与 diff 摘要完全一致 —— **原工作区未被触碰**。
- 本报告经 GitHub Contents API **更新**（覆盖旧版）至 `feat/issue-51-console-sse-refresh-20261228`（提交前 HEAD=`56f6e8dc…`，仅更新本报告文件），提交后从远程回读核对 SHA256 一致。

---

# 存档：第 1 轮报告全文（被验证 HEAD=`8b1ff40b54afda8b15bb2ad264c6f061442280c0`，结论 PASS WITH OBSERVATIONS）

> 以下为第 1 轮原文。其 §0 所列 3 个 P2 已在第 2 轮修复复验（见文首）；§3–§8 的产品行为证据对应产品代码 SHA `8b1ff40b…`，第 2 轮 HEAD 产品代码差异仅 `logs_of` 排序与 admin.html 节流/save 处理器（§1），其余行为一致。

## 0. 最终结论

**PASS WITH OBSERVATIONS（通过，带观察项——含 3 个已实证的 P2 级问题，建议合并前修复 #1/#3）**

控制台 SSE 主链路在真实 Chromium 中端到端可用：带 `X-API-Token` 头的 fetch 流式订阅（无原生 EventSource、URL 不含 Token）、事件驱动自动刷新（实测延迟 752ms）、任务详情随子任务/Run/日志/报告自动更新、断连后指数退避重连并携带 `Last-Event-ID` 续传、页面隐藏停流/恢复精确恢复 1 条全局 + 1 条任务级订阅、终态任务无重连风暴、切换任务正常。全部自动化门禁通过（505 passed / ruff / mypy clean）。

但以下 3 个 P2 问题**均已在真实浏览器实证**，其中两个是 Codex Review 已指出且本 HEAD 仍未修复的：

| # | 问题 | 严重度 | 状态 |
|---|---|---|---|
| 1 | 连续事件流会饿死刷新：纯 350ms debounce（每个事件 clearTimeout 重启），且 SSE 健康时 8s 兜底轮询被跳过 → 高频事件期间概览/列表/详情持续过期。实测 9 秒事件雨（71 个新任务，任务总数 4→75）期间概览 **0 次刷新**，唯一一次更新发生在雨停后约 6 秒 | P2 | 复现（Codex 提出，未修复） |
| 2 | 详情日志只显示最旧 200 条：`logs_of` 仍按 `id` 升序 + `limit` | P2 | 复现（Codex 提出，未修复） |
| 3 | 修改 API Token 后任务级 SSE 不恢复：`save` 只重启全局流 | P2 | 新发现（本轮实证） |

（第 1 轮 §1–§8 详细内容：隔离环境（FakeLLM/capability 键控 FakeAdapter/独立 SQLite/8800 端口/随机令牌、HeadlessChrome/158）、自动化结果（3/8/5 passed、全量 505 passed 3 skipped、ruff/mypy clean）、SSE 鉴权证据（fetch+/api/events 200、X-API-Token 头、URL 无 token、无原生 EventSource）、延迟 752ms、断连重连 4 次带 Last-Event-ID=1 与 8s 兜底轮询 /api/overview ×2、隐藏 0 请求恢复恰 2 条订阅（全局 lastId=1/任务 lastId=289）、终态 5s 内 1 次请求无风暴、Token 全局 hash 变化 401→恢复、P2 #1 雨期间 0 刷新（任务总数 4→75 仅雨停后 +6s 一次更新）、P2 #2 `/logs?limit=200` first=pending→planning/last=虚构历史#194/NEWEST-TAIL 缺失、清理与快照一致——全文与原始证据同见第 1 轮提交 `c3641b0e` 与 `scratch/pr58-evidence/`。）
