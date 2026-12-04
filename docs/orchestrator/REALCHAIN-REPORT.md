# R1-T1 · 真链路验收报告（REALCHAIN）

**执行**：Codex　**时间**：2026-12-05 01:31–01:40　**代码**：`main@ac12b34`（worktree `r1-t1-realchain`）
**结论一句话**：真实 `claude` / `codex` 走 adapter 的链路**能跑通**（两次真调用 exit 0、状态流转正确、JSON 解析成功）；但**规划层会把「检查目录」误判成 `disk_usage`，并且判成功**——这条比 adapter 层的问题严重得多。

---

## 1. 现场

```
云端   : .venv/bin/python -m uvicorn agent.api.main:app --port 8788
         DATABASE_URL=sqlite+aiosqlite:///<scratch>/t1-realchain.db   ← 显式指定，不在 worktree 内落库
执行器 : .venv/bin/python -m agent.executor --url ws://127.0.0.1:8788/ws/executor
         device=mac_sunchangpengdeMacBook-Air，注册 6 项能力
/health: {"ok":true,"devices_online":1,"leader":true}
agents : claude_code / codex / hermes / mac_host 全部 online（claude_code、codex 走本机真实 CLI）
```

## 2. 四次真实调度（3 次真 CLI + 1 次零成本）

| # | 请求 | 规划结果 | 实跑 Agent | 结果 |
|---|---|---|---|---|
| 1 | 读仓库根 + 三行结论 | s1 ×1，cap=`code_analysis` | **claude_code**（真） | 15.8s，exit 0，`completed`，$0.252023 |
| 2 | 读 `src/agent` 子包 + 三行 | s1 ×1，cap=`code_analysis` | **codex**（真） | 13.6s，exit 0，`completed` |
| 3 | 「分两步」读 api + services | **塌成 1 个子任务** | —（已 reject，未执行） | 规划器不按「分两步」拆分 |
| 4 | 「拆成两个独立子任务并行」重问 | s1 + s2 并行 + s3 依赖二者 | **mac_host** ×3（零成本） | 3/3「成功」，产出全是 `df -h` |

**状态流转（第 1 次，serve 日志原文）**
```
pending → ready → assigned → running → completed      （17s 端到端）
任务 task_712a3a0cf3624649 汇总完成：succeeded
```
**第 4 次的 DAG 形状是对的**：`s1 deps=[]`、`s2 deps=[]`、`s3 deps=[s1,s2]`，两个 s1/s2 在同一秒内并行派发。**DAG 与并发没问题，错在能力判定。**

## 3. 缺陷表

### A. 一行能修（我未擅自改，等门禁流程）

| # | 现象 | 复现步骤 | 怀疑位置 |
|---|---|---|---|
| A1 | codex 单次 run 往 `agent_runs.meta` 写入 **89,995 字节**，其中 `stderr` 占 51,931 字节（模型全部思考过程） | 第 2 次请求后 `select length(meta), length(json_extract(meta,'$.stderr')) from agent_runs where agent_id='codex'` | `cli.py:30 MAX_OUTPUT_CHARS = 200_000` + `cli.py:330-332` 把 stderr 全量塞 meta |
| A2 | `_last_paragraph` 只保留**最后一段**，多段回答会静默丢前半部分 | 静态：本次 codex stdout 恰好只有一段，`blocks[-1]` 等于全文；两段即截断 | `codex.py:79-83` |

A1 建议：stderr 入 meta 前截断（如保留尾部 8 KB），`MAX_OUTPUT_CHARS` 对 stderr 单独设上限。
A2 建议：`output` 保留全文，末段另外放 `meta["conclusion"]`，而不是把全文替换成末段。

### B. 要设计决策（进 R2 卡）

| # | 现象 | 证据 | 怀疑位置 |
|---|---|---|---|
| B1 | **「只读检查某目录」被规划成 `disk_usage`**，三个子任务各跑一次 `df -h` | 第 4 次请求：`sub_9dc32759… cap=disk_usage`、`sub_e31d58cb… cap=disk_usage`、`sub_7edad3e2… cap=disk_usage`；三个 run 的 output 全是 `Filesystem Size Used Avail…` | 模型侧：`prompts.py:88-91`「纯本机查询优先用窄能力」被过度套用；代码侧无「capability 与 title/description 是否一致」的校验（`_narrow_capability` 在 `planner.py:205-216`，只对 `general_task` 生效，管不到这种情况） |
| B2 | **假成功**：三个子任务产出与目标完全无关，任务仍判 `succeeded`，0 失败 | 同一任务的汇总报告自己写着「三个子任务虽均正常退出…但返回内容均为磁盘容量信息…没有形成实质文本产出」，`status=succeeded` | 汇总只看 `agent_run.status`，不校验产出与子任务目标的相关性（`result_service`/`dispatcher` 汇总路径） |
| B3 | claude 每次调用报 `[claude-code:unrecognized_model] {"model":"deepseek-flash[1m]"}`，随后**静默回落到默认模型** | `agent_runs.meta.stderr`（第 1 次 run）；adapter argv 里没有 `--model`，是继承本机 `~/.claude` 全局配置 | 环境耦合：`cli.py` 不透传模型、也不隔离 `~/.claude`；同一台机上的 claude 既服务 Hermes 又服务 myAgent，配置互相污染 |
| B4 | 规划器不会因为用户说「分两步」就拆子任务；必须显式说「拆成两个相互独立的子任务并行」才出 3 节点 | 第 3 次 vs 第 4 次同一意图、不同措辞 | `prompts.py` 拆解规则（未强制「步骤数 ≥2 时禁止合并为单节点」） |

## 4. 我之前两个预测的更正（如实）

1. **「codex 没有 `-s` 沙箱参数 → 理论上仍可写盘」——未成立**。`config/agents.local.yaml` 里 `writes_args: ["-s","workspace-write"]` 只在 `allow_writes=True` 时追加；本次只读子任务 argv 是
   `codex exec --skip-git-repo-check -p xiaoxiao <prompt>`，**未带 `-s`**，走 codex 默认 `read-only` 沙箱，运行 exit 0 无权限错误。
   仍建议显式写 `-s read-only`：现在正确是「依赖默认值」，改一次默认值就破。
2. **「`tokens used` 尾巴会被当成答复」——不成立，实际比预测好**。codex 0.172 把全部过程写 stderr（51,931 B），**stdout 只有 222 字节正文**：
   ```
   api：该子包提供 FastAPI 接口，以及 HTTP/WebSocket 路由和序列化。
   services：…
   workflow：…
   ```
   `tokens used / 18,439` 落在 stderr，没有污染结果。真正的风险是 A2 的多段截断。

## 5. 成本

| Agent | 调用 | 单价 | 合计 |
|---|---|---|---|
| claude_code | 1 次真调用 | $0.252023（adapter 从 JSON 结果里取到 `cost`） | $0.252 |
| codex | 1 次真调用 | 18,439 tokens（未计费字段，凭 stderr 的 `tokens used`） | — |
| mac_host | 3 次 | 0 | 0 |

预算申请的是 3 次真 CLI（claude 2 + codex 1），**实际用了 2 次**（claude 1 + codex 1）。第 4 次验证走的是零成本的 `mac_host` 能力，没花 token——因为它唯一能暴露的问题（能力误判）不需要真 CLI 也能复现。

## 6. 复核中发现：T2 的 failover 测试偶发失败（不属于 T1 范围，但同一棵树）

本 worktree 第一次跑全量门禁时：

```
FAILED tests/unit_tests/test_instance_lock.py::test_leader_lease_fails_over_and_runs_recovery_once
1 failed, 361 passed, 3 skipped in 40.35s
```

之后单跑该用例 5/5 通过，全量再跑 3 次全绿（362 passed）。当时机器上同时跑着 serve + executor，**判断为负载敏感的时序偶发（约 1/6）**，不是必现 bug。

根因在用例本身：`_service(..., ttl=0.6, heartbeat=0.2)` + `_wait_until(lambda: lease_b.is_leader)`（`test_instance_lock.py:311-333`）依赖真实 `asyncio.sleep`；`clock.advance(1.0)` 只拨一次表，若 B 的心跳循环在等待窗口内因调度延迟没跑到，断言就挂。

建议（@clalude，进 R2 顺手改，不动产品代码）：heartbeat 收到 `0.02`，或把 `_wait_until` 的等待上界放宽到 `ttl*5`，或改成「显式驱动一次 B 的循环」而不是靠 sleep。否则这条迟早会在 CI 的红灯里浪费别人半小时。

## 7. 没做的事

- **真 CLI 下的 3 节点 DAG + 聚合**未验证：走到那一步要 3 次 claude 调用，超出批准额度。等 R2 修完 B1 后再验，那时应能零成本用 `file.read` 覆盖只读路径。
- 未测超时/重试（`timeout_seconds=900`，人为 kill 需要构造）；`stuck` 路径仍是空白。
- 未测 `--fake` 对照（DISPATCH 建议的那一项）：真链路已经跑通，对照组价值不高。
