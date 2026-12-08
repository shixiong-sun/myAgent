# 调度协议（DISPATCH-SPEC）

> 本文件把「谁在做哪张卡、做到哪了、交了什么」从聊天记录搬进数据库。
> 与 `DISPATCH.md` 的分工：**DISPATCH.md 是本轮的任务卡清单**（每轮改写）；
> **本文件是卡的格式与规则**（跨轮不变）。改了规则先改这里，再改代码。

## 1. 一句话模型

一张卡 = `tasks` 一行（`intent="dispatch_card"`）+ 它的唯一一条 `subtasks` 行（`seq=1`）。

不新建调度表。理由：卡本来就是一个小任务，另立一套 `dispatch_*` 表会让
「卡做完 → 真开任务」多一次搬运，反而更容易对不上账。
卡的**状态全部从那条 subtask 推导**，`tasks.status` 不参与卡的流转
（TaskStatus 是用户任务的状态机，调度台不往里塞新状态）。

| 库里 | 是什么 |
|---|---|
| `tasks.idempotency_key` | `dispatch:<轮次>:<卡号>`，卡的身份，顺便挡住重复登记 |
| `tasks.intent` | 固定 `dispatch_card` |
| `tasks.plan` | 卡的正式字段（why / acceptance / timebox / branch / role / handle） |
| `subtasks.capability` | 卡的承担角色（写码 / 审核 / 学习与优化 …） |
| `subtasks.assigned_agent_id` | 领取人；`NULL` = 还没人抢 |
| `subtasks.result` | 交卡四项的 JSON（branch / files / gates / problems） |
| `tasks.report` | 同一份四项的 Markdown 渲染（给人看） |

## 2. 卡必须有的字段

缺任何一项，卡就是不合格的——「做什么」可以含糊，「算做完没有」不许含糊。

| 字段 | 必填 | 说明 |
|---|---|---|
| `card_id` | ✅ | 卡号，形如 `R1-T3`；同一轮内唯一 |
| `round` | ✅ | 轮次，形如 `R1` |
| `title` | ✅ | 一句话说清这张卡做什么 |
| `why` | ✅ | 为什么做（缺了它，下一个人只会照抄实现，不知道为什么） |
| `acceptance` | ✅ | 验收条件，逐条可判真假；写不出可判真假的验收 → 说明卡还没想清楚 |
| `timebox_min` | ✅ | 时间盒（分钟）；超时先交已知结论，不许无声拖延 |
| `branch` | ✅ | 一卡一分支，`r<轮>-t<号>-<slug>` |
| `role` | ✅ | 卡的承担角色，与 `DISPATCH.md` 的角色表对应 |
| `handle` | ✅ | 承担者（`@claude` 等），只为展示，不做权限 |

## 3. 生命周期

```
        dispatch new                dispatch claim               dispatch report
open ──────────────► open ──────────────────────► claimed ──────────────────────► done
（登记前）            （ready，等认领）            （assigned → running）          （completed）

claimed ──── dispatch release ────► open
          （旧认领行 → cancelled，另开一条 ready 行，attempts +1）
```

| 卡状态 | 来源 subtask 状态 | CLI 显示 |
|---|---|---|
| `open` | `ready`（还有 `pending`） | 待认领 |
| `claimed` | `assigned` / `running` | 进行中 |
| `done` | `completed` | 已交付 |
| `failed` | `failed` / `timeout` / `cancelled` | 已失败 |

只有 `open` 能被认领；一旦 `claimed` 别人再抢会被拒（409），不会覆盖。
交过卡的卡不能再交第二次（否则等于给同一张卡刷两条结论）。

## 4. 认领协议（为什么必须原子）

```sql
UPDATE subtasks
   SET assigned_agent_id = :agent, status = 'assigned', started_at = :now
 WHERE id = :subtask_id
   AND status = 'ready'
   AND assigned_agent_id IS NULL;
-- rowcount = 1 → 抢到；0 → 慢了，本次不算
```

**禁止**「先 SELECT 看没人抢，再 UPDATE」：两个 Agent 同时抢会双赢。
判据只有 `rowcount`，API 也用同一个判断决定 200 还是 409。

## 5. 交卡协议（固定四项）

```
dispatch report <卡号> --agent <领取人> --branch <分支> \
  --file <改动文件>（可多条） --gate "<门禁尾行>"（三条） --problem "<未解问题>"（可多条）
```

| 项 | 硬要求 |
|---|---|
| 分支 | 必填，且必须是这张卡的分支名 |
| 改动文件 | 至少一条；只写「改了不少地方」不算交卡 |
| 门禁 | **至少三条**：pytest / ruff / mypy 三条**原始尾行**（不是「都过了」）。少于三条会被拒收——「只贴一行绿」等于没报另外两道门 |
| 未解问题 | 字段必须显式给；没有就填「无」。空着 = 没汇报 |

- 只有**领取人**能交卡，别人交会被拒。
- 交卡时 `subtasks.status` 走合法的 `assigned → running → completed`，不是直接跳到终态。
- 四项同时写进 `subtasks.result`（JSON，给机器）和 `tasks.report`（Markdown，给人）。

## 6. 释放协议（领取人挂了 / 抢错了）

```bash
xiaoxiao dispatch release R1-T3 --agent claude --reason "进程挂了"
xiaoxiao dispatch release R1-T3 --agent hermes --force --reason "claude 进程已死"   # 调度强制
```

- **默认只有领取人能释放**；`--force` 是调度专用逃生口，`--reason` 必填（写进审计）。
- 实现上**不是**把那条 subtask 改回 `ready`（状态机里没有 `assigned→ready` 这条边，
  手改等于绕过状态机）：旧认领行合法地 `→ cancelled`，`error` 记原因，
  再新开一条 `seq+1` 的 `ready` 行。效果等于「退回待认领」，但历史查得到谁在何时被释放。
- 释放后 `attempts`（= 当前 subtask 的 seq）加一，卡视图里直接看得到「第几次发放」。
- 已 done 的卡不能释放；重复释放会报错，不会越放越多行。

## 7. 门禁（在仓库根跑，三条全绿才算完成）

```bash
cd ~/myAgent
uv run pytest -q
uv run ruff check .
uv run mypy --strict src/
```

- 门禁尾行必须贴**原始输出**：`351 passed, 3 skipped in 30.69s` /
  `All checks passed!` / `Success: no issues found in N source files`。
- 只贴数字不贴命令不算；改过测试让它变绿也不算（红过的测试要说明为什么改）。
- 旧链路一条都不许坏：`executor/`、`task_steps`、`dispatch_task()`、
  `ORCHESTRATOR_MODE=local` 必须保持可用。

## 8. 角色边界

| 角色 | 能做 | 不能做 |
|---|---|---|
| 调度 | 开卡、改卡、合并、跑基线、追缺陷 | 替别人写实现（会失去独立审核） |
| 写码 | 在自己卡的分支上实现 + 自测 | 改别的卡的结论、直接 push main |
| 审核 / 测试 | 复现缺陷、跑门禁、写缺陷清单、修单行级小缺陷 | 大改别人的设计结论（先回调度） |
| 学习 / 优化 | 把流程固化成项目能力（本文件 + `dispatch` 命令） | 改业务链路行为 |

## 9. 缺陷回流

1. 发现缺陷 → 先写进**本卡的 `problems`**（交卡时带上），不要默默记在脑子里。
2. 单行级、看得懂的小缺陷：审核人可直接修，注明「顺手修」。
3. 需要设计判断的：回到调度，开新卡；新卡的 `why` 必须引用缺陷现象与复现步骤。
4. 缺陷卡与原卡不合并交付：原卡该 done 就 done，缺陷单独一张卡，账才清。

## 10. CLI

```bash
xiaoxiao dispatch                                   # = dispatch list
xiaoxiao dispatch list --round R1 --json            # 列表（--json 给脚本）
xiaoxiao dispatch new --card R1-T3 --title "调度协议固化" --why "..." \
    --accept "CLI 四个子命令可用" --timebox 60 \
    --branch r1-t3-dispatch --role "学习 / 优化" --handle @xiaoxiao
xiaoxiao dispatch claim R1-T3 --agent claude
xiaoxiao dispatch release R1-T3 --agent claude --reason "进程挂了"   # 退回待认领
xiaoxiao dispatch report R1-T3 --agent claude --branch r1-t3-dispatch \
    --file src/agent/services/dispatch_board.py \
    --gate "351 passed, 3 skipped" --gate "All checks passed!" \
    --gate "Success: no issues found in 85 source files" --problem "无"
```

- 卡号大小写不敏感（`r1-t3` = `R1-T3`），也接受任务 ID / 幂等键。
- CLI 仍然是纯 HTTP 客户端：所有判断在云端 `services/dispatch_board.py`，
  手机端接进来用同一套 `/api/dispatch/cards*` 接口。

## 11. 已知边界（照实写，别假装没有）

1. **卡会出现在 `xiaoxiao tasks` 里**：卡本质是 Task，没有从任务列表里过滤掉。
   要不要过滤是产品判断，先留着（能看到也是一种透明）。
2. **`tasks.status` 不动**：卡 done 之后 `tasks.status` 仍是 `pending`。
   这是故意的，代价是「按状态查任务」时卡看起来像没动过。
3. **分支保护靠人守**：协议要求一卡一分支、不许 push main，
   但仓库侧没有 hook 强制；要强制得加 CI / pre-push 钩子，属于后续卡。
4. **没有跨轮看板**：`dispatch list` 只按轮次过滤，不做跨轮统计与燃尽。
5. **并发登记靠唯一键**：两个人同时 `dispatch new` 同一张卡，只有一个建成，
   另一个拿到已有那张（`created=false`），行为正确但不会提示「刚才是别人建的」。
6. **一张卡可能有多条 subtask 行**：每释放一次就多一条（旧行 `cancelled`）。
   `dispatch list` 只展示 `seq` 最大那条（`attempts` 即 seq），
   要查「被谁释放过」得看 `subtasks` 表或 `xiaoxiao subtasks <task_id>`。
7. **释放不自动重新指派**：退回待认领后要有人再 `claim`；
   没有「自动换给下一个 Agent」的策略，也不打算在这轮加。
