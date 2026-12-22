# Phase 3 第二批结果投递完整性修复（F6–F9）

- 分支：`fix/phase3-result-delivery-integrity-20261223`
- 基线：`9c4d58fd385b6489aacd56ce8d8c39d3df2acc8e`（第一批 F1–F5 报告提交）
- 最后一次代码提交（报告提交之前）：`f2f6eff1ec5878f0808615b5c4b491405dcfe0c9`
- 涉及文件：13 个
- 代码修改：已推送到独立分支
- 测试状态：**待 Hermes 独立验证；本次没有执行 pytest / Ruff / Mypy / Codespell**
- `main`、Phase 3 原分支、第一批 F1–F5 分支均未修改；未合并、未 force push。
- GitHub 文件级提交操作累计形成 41 个分支提交；没有重写历史。

## F6：检查同一 Run 的历史终态

修改 `src/agent/services/result_receipts.py`：

1. 在创建新 Receipt 前读取对应 `AgentRun`。
2. 如果 Run 已经是终态，使用 Host 原有 `_result_from_payload` 规则解析新结果。
3. 比较状态、截断后的 output/error、exit_code、external_run_id 和 artifacts。
4. 与历史 Run 结果完全一致时，按已持久化的历史结果接受并 ACK，不再创建第二条 Receipt。
5. 内容不同则拒绝，不覆盖历史终态；拒绝响应由 F7 协议处理。

WebSocket 对「历史终态完全一致」的接受结果在 ACK 后直接返回，避免进入一个不存在 Receipt 的恢复分支。

## F7：永久拒绝响应与本地死信

修改：

- `src/agent/schemas/enums.py`
- `src/agent/schemas/messages.py`
- `src/agent/api/routes/ws.py`
- `src/agent/executor/client.py`
- `src/agent/executor/host_runner.py`
- `src/agent/executor/result_outbox.py`

实现：

1. 新增云端到执行端消息 `agent.result_rejected`，携带稳定 `result_id` 和拒绝原因。
2. Receipt 判定为永久拒绝时，云端发送明确拒绝响应；暂时性数据库异常仍不 ACK/不拒绝，执行端继续保留并重试。
3. 有稳定 result_id 的协议校验失败也返回永久拒绝，避免格式错误的结果无限重发。
4. 执行端收到拒绝后，将本地 Outbox 记录标记为 dead-letter，保留原 payload 和拒绝原因，不再自动补传。
5. Outbox 初始化时通过 SQLite `PRAGMA table_info` 检查并增补死信列，不重建数据库、不删除旧记录。
6. pending 查询、发送尝试和发送标记均排除死信记录；重复入队遇到已死信的 run 也不会重新发送。
7. 提供 `dead_letters()` / `AgentHostRunner.dead_letter_results()` 读取入口，并在统计中区分待确认与死信数量。

**部署兼容要求：**云端和 Mac 执行端需要配套升级。旧执行端不认识 `agent.result_rejected`，会忽略该消息并继续重发；不能把只升级云端视为 F7 已对旧客户端生效。

## F8：Outbox 可观测性与异常日志

修改：

- `src/agent/executor/client.py`
- `src/agent/services/registry.py`
- `src/agent/schemas/messages.py`
- `src/agent/api/routes/ws.py`
- `src/agent/api/main.py`
- `src/agent/services/dispatcher.py`
- `src/agent/services/monitor.py`
- `src/agent/services/task_reconciler.py`
- `src/agent/services/retry_intents.py`

实现：

1. 执行端注册消息和心跳上报 Outbox 指标：pending 数、dead-letter 数、累计发送尝试数、最老待确认年龄。
2. 云端在线设备连接保留最近一次指标；`/health` 增加 `agent_result_outbox` 汇总和逐设备数据。
3. 区分指标不可用与积压为零；旧版执行端未上报时不会伪装成零积压。
4. 执行端读取指标失败时仅上报 unavailable，不中断注册或心跳。
5. 将 Dispatcher、watchdog、TaskReconciler 和 RetryIntent 回执标记路径中的静默异常改为带上下文的异常日志。

观测范围说明：目前是在线连接的最近一次心跳快照，不是历史时序指标；设备离线后不会继续提供实时 Outbox 数据。

## F9：RetryIntent 所有权与作废粒度

修改 `src/agent/services/retry_intents.py` 和 `src/agent/services/dispatcher.py`：

1. 决策时锁定 Subtask 行，并读取该子任务全部 pending/launched 意图。
2. 只有唯一一条 launched 意图且其 `new_run_id == source_run_id` 时，才允许顺接下一次重试。
3. 只将这条由当前 source_run 派生的旧意图标记 done，不再按 subtask_id 批量覆盖所有活动意图。
4. 如果有其他活动意图仍拥有子任务，拒绝创建新意图，不扣预算；Dispatcher 将该冲突作为可恢复错误抛出，保留 Receipt，不把子任务错误收尾。
5. 新增 `RetryIntentService.abort(intent_id, reason)`，使用 ID + active status 条件更新，只作废指定意图。
6. Dispatcher 的 `_abort_retry_intent` 改为调用按 ID 作废。真正的子任务/任务终态清理仍保留批量关闭入口。

## F5 补充

将恢复失败的 `reconcile_error` 文案改为明确说明「业务收尾或重试决策待重试」。RetryIntent 对应 Receipt 标记失败由 debug 改为 warning + 异常栈，便于发现后续对账重试。

## Hermes 必须验证的项目

### F6
- 历史终态没有 Receipt、incoming payload 完全一致：接受并 ACK，不新增 Receipt。
- 历史终态没有 Receipt、incoming status/output/error/exit_code/artifacts 任一字段冲突：拒绝并发出 `agent.result_rejected`。
- 历史终态存在来源设备不匹配：仍然拒绝。
- 同 result_id 同 payload、同 result_id 不同 payload 的既有幂等行为不回归。

### F7
- 服务端永久拒绝后客户端进入 dead-letter，原 payload 和 reason 保留。
- dead-letter 不再出现在 pending，不再增加 retry_count，不会因重连再次发送。
- 重复收到拒绝消息幂等。
- 死信列在旧版 SQLite Outbox 数据库上增量升级，原待确认行完整保留。
- 服务端拒绝消息发送失败时，执行端仍能通过后续补传再次收到拒绝响应。
- 临时 DB 异常不应发送永久拒绝；应保留 pending 并继续重试。

### F8
- 注册与心跳指标上报，云端连接状态更新，`/health` 汇总及逐设备指标正确。
- 老执行端不提供指标时显示 unavailable，而非零积压。
- 指标读取故障不终止心跳任务。
- 日志落库/取消/恢复/Receipt 标记故障均有异常栈和 run/task/result 上下文。
- dead-letter 数量和 pending 数量不能混淆。

### F9
- 同一 result_id 重复 decide：只一条意图、只扣一次预算。
- 同一子任务不同 result_id 并发 decide：最多一个意图拥有活动权；失败方不扣预算。
- launched 意图的 new_run_id 与 source_run_id 匹配时允许顺接，并只关闭父意图。
- launched 意图不匹配、pending 意图存在或多个 active 意图存在时，不得覆盖/作废。
- 旧调度帧 abort(intent-A) 时，intent-B 必须保持原状态。
- 活动意图冲突后 Receipt 保持可恢复，不能把 Subtask 错误标成终态。
- 有 PostgreSQL 环境时必须用两个独立 PG Session 验证行锁与并发语义；SQLite 结果不能替代 PG 证据。

### 联合回归
- F6 + F7：历史终态冲突拒绝后，执行端进入死信；相同终态接受后正确 ACK。
- F7 + F8：死信计数上报，死信不再重发。
- F9 + F5：重复对账与并发决策不重复扣预算、不丢失活动意图。
- F6 + F9：历史 Run 冲突不污染当前 RetryIntent。
- F1–F5 既有 `test_phase3_runtime_invariants.py` 全部回归通过。
- 完整 unit / integration / pytest、Ruff、Mypy strict、Codespell。
- 所有测试结果逐项报告 Passed / Failed / Skipped / Not Run；不得把 SQLite 测试说成 PostgreSQL 真实并发测试。

## 当前未验证 / 已知边界

- 本次代码修改没有运行测试、类型检查或 lint；等待 Hermes 独立验证。
- PostgreSQL 真实并发、真实 Mac 断网、kill -9、多副本部署仍需对应环境。
- 死信保留目前没有容量上限和自动清理策略；不能自动删除死信，因为它是被拒终态结果的本地审计证据。
- `/health` Outbox 数据来自在线设备的最近心跳，不是离线设备的实时状态，也不是历史监控系统。
- 新拒绝协议要求云端与执行端配套升级。

