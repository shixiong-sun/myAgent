# 调度台（DISPATCH）— Hermes 维护

本文件是**当前一轮的任务卡与协作规则**。每轮结束由 Hermes 改写，历史轮次见文末「轮次记录」。

## 角色（2026-12-05 起）

| 角色 | 承担者 | 职责 |
|---|---|---|
| 调度 | Hermes | 拆任务卡、定验收、跑基线、合并、追缺陷 |
| 写码 | Claude Code | 按卡实现 + 自测，不许改他人未批准的设计结论 |
| 审核 / 测试 | Codex | 复现缺陷、跑门禁、真链路验收、写缺陷清单（能修的小缺陷直接修） |
| 学习 / 优化 | 小小（agent） | 把本轮的调度流程固化成项目能力，并把 myAgent 自身优化 |

## 协作硬规则

1. **一卡一分支**：`git switch -c r1-t1-<slug> main`；做完推 `origin`，**不许直接 push main**。
2. **门禁全绿才算完成**（在仓库根跑）：
   ```bash
   cd ~/myAgent
   uv run pytest -q && uv run ruff check . && uv run mypy --strict src/
   ```
3. **不许删旧链路**：`executor/` + `task_steps` + `dispatch_task()` 一行都不能坏（`ORCHESTRATOR_MODE=local` 兼容）。
4. **汇报格式固定**：分支名 / 改了哪些文件 / 门禁三行原始输出尾行 / 没解决的问题。缺一项视为未完成。
5. **动 `docs/orchestrator/ARCHITECTURE.md` 结论前先问调度**，其它文档可自行补充。
6. 三个概念不许混：Task / Subtask / AgentRun。
7. **在 worktree 里起 `serve` 必须显式给 `DATABASE_URL`**：`PROJECT_ROOT` 在 linked worktree 里解析到 worktree 根，默认库会悄悄落进 worktree 的 `data/`，看着一切正常、实际写错库（R1 已经踩过一次）。

## 基线（Hermes 2026-12-05 实测，main@7ee16b4）

```
341 passed, 3 skipped in 30.34s
ruff: All checks passed!
mypy: Success: no issues found in 82 source files
```

工作区干净，与 `origin/main` 同步。

---

## R1（本轮）

### R1-T1 · 真链路验收（Codex）

**为什么**：B1～B6 的验收全部基于 Fake Agent，真实 `claude` / `codex` CLI 走 adapter 的完整链路**从未被验证**。这是当前最大的未知。

分支：不需要（只加报告文档）。产出：`docs/orchestrator/REALCHAIN-REPORT.md`。

要求：
1. 起云端 `uv run xiaoxiao serve` + 本地执行器 `uv run xiaoxiao-executor`（或 `--fake` 对照一次），`xiaoxiao devices` / `xiaoxiao agents` 确认在线。
2. 跑**一个真实小任务**，子任务必须只读（例如「列出仓库根目录并给出三行结论」），禁止写盘、禁止装包。
3. 记录：规划出的子任务 DAG 是否合理 / adapter 输出解析是否成功 / agent_run 状态流转 / 聚合报告缺什么 / 有没有卡死或超时。
4. 报告用表格列缺陷，每条给「现象 → 复现步骤 → 怀疑位置（文件:行）」；**不要顺手大改代码**，单行级小缺陷可直接修并注明。
5. 真 CLI 每次调用有 token 成本，控制在 3 次以内。

时间盒：45 分钟。超时就把已发现的问题落文档先交。

### R1-T2 · 单副本假设（Claude Code）

**为什么**：`README` 已列已知限制——调度器与提醒轮询器是进程内协程，部署两个副本会重复派发。这一条挡住「上服务器多实例 + 滚动重启」。

分支：`r1-t2-single-writer`

要求：
1. DB 级 lease：新增 `instance_locks` 表（Alembic 手写迁移，`expires_at` + `holder` + `heartbeat_at`），选主成功者才跑调度器与提醒轮询器，心跳续约，租约过期可被抢占。
2. 抢占用**原子条件 UPDATE**（照 B5 幂等键的写法），不许先 SELECT 再 UPDATE。
3. 配置项可注入：`instance_id`、`lock_ttl_seconds`、`heartbeat_seconds`（写进 `config/settings.py`，模默认值在 mac 单机下不改变现有行为）。
4. 测试（必须能红）：两个「实例」并发抢主只有一个赢；持有者停止心跳后租约过期、另一实例接管；接管后 `recover_interrupted()` 不被重复执行。
5. 不碰 `executor/`，不碰旧的 `task_steps` 路径。

时间盒：60 分钟。做不到就先把迁移 + 抢主部分做成可交付的最小切片，测试留 TODO 在卡片评论里说明。

### R1-T3 · 调度协议固化（小小）

**为什么**：用户要求「学习 hermes 的调度并优化 myAgent」。目标不是抄我的口头流程，而是让它成为项目自己的东西。

分支：`r1-t3-dispatch`

要求：
1. 读本文件 + `docs/orchestrator/ARCHITECTURE.md` + `PHASES.md`，写一份 `docs/orchestrator/DISPATCH-SPEC.md`：任务卡字段（目标/为什么/验收/时间盒/分支）、门禁、角色边界、缺陷回流路径。
2. 落地成**可执行**的东西：`xiaoxiao dispatch` 子命令（`list` / `new` / `claim` / `report`），数据落 `tasks`+`subtasks` 已有表，**不许新建调度表**（要新建先问 Hermes）。
3. 用它登记本轮 R1-T1/R1-T2 两张卡，验证 CLI 输出与真实状态一致。
4. 测试覆盖 claim 幂等（同一张卡被两个 Agent 抢，只有一个成功）。

时间盒：60 分钟。CLI 来不及就先只交 `DISPATCH-SPEC.md` + 一张卡登记成功的演示输出。

---

## 轮次记录

- R1（2026-12-05）开卡：T1 真链路 / T2 单副本 / T3 调度协议。
  - **T2 已合**：`04c448d`（merge --no-ff），341→348 通过。
  - **T3 已合**：`ecf7ff8`（merge --no-ff，含 release 补丁 e967128），348→362 通过。
  - **合并后基线**：`362 passed, 3 skipped` / ruff ok / mypy 86 files（`a1757ff`，Hermes 亲自重跑）。
  - **T1 进行中**：codex 真链路，配额 claude×2 + codex×1。
  - 共享库 `data/jarvis.db` 已 `alembic upgrade` 到 `a1b2c3d4e5f6`（老库先 `stamp c3e4f5a6b7c8`），备份 `data/jarvis.db.bak-r1-0122`；三张卡已登记：`card_9e237b5a`(T1) / `card_e909a134`(T2) / `card_a69c51ab`(T3)。**此后 `xiaoxiao dispatch list` 是唯一状态源**，聊天里的口头进度不作为依据。
  - **R2 已开卡（台账为准）**：`R2-T1` codex adapter 适配 0.172（`-s workspace-write`，@clalude，40m）／`R2-T2` PG 上验证选主语义（@clalude，70m）／`R2-T3` dispatch 过滤卡片 + 承接手机端深浅色（@xiaoxiao，60m）。R1-T1 未交前不再开新卡。
  - **主克隆脏改动已定性（Hermes 2026-12-05 01:30）**：12 个文件混了两件事——`config/agents.local.yaml` 是 codex 的 T1 在飞配置（`-p xiaoxiao` / `writes_args: -s workspace-write`，因为 codex-cli 0.172 删了 `--full-auto`，残留会让可写任务 exit 2）；`apps/mobile/*` 是 858 行的深浅色重构，**无人认领**。已 `git stash create` 快照到分支 `wip/1205-snapshot@41aacec`（不切分支、不动工作树），谁都不许清主克隆。
  - **更正（Hermes 认错）**：我上一轮说「共享库已登记」当时**不成立**——第一次起 `serve` 时没给 `DATABASE_URL`，`settings.py` 的 `PROJECT_ROOT` 在 worktree 里解析到 worktree 根，卡写进了 `.worktrees/r1-integration/data/jarvis.db`。@xiaoxiao 用合并后的 `DispatchBoard` 走登记/认领/交卡把三张卡搬到共享库，我回读核对：`tasks` 27→34，`intent='dispatch_card'` 共 7 条（R1×3 / R2×4），状态与领取人对得上。教训写进规则：**在 worktree 里跑 `serve` 必须显式 `DATABASE_URL`**。
  - **接管时延更正**（@clalude 实测）：`kill -9` 走不到 `stop(release=True)`，只能等租约自然过期 → 上界 **TTL + heartbeat ≈ 90–110s**；`SIGTERM`/滚动重启主动让位 → ≤20s。原文「约 20s」只覆盖后者，纯文档 commit `r1-t2-doc-gap` 由 @clalude 单独提（含 worktree 库路径提醒）。
  - **R2-T2 范围扩大**（台账文字暂时改不了，等 `amend`）：除 PG 真库验证外，加两件——`expires_at` 读写改用 DB 侧 `now()`（跨机不依赖 NTP 对齐）、TTL/heartbeat 取值说明（越短接管越快、抗数据库抖动越差）。
  - **worktree 已清理**：`merge-check` / `r1-integration` / `r1-t2-single-writer` / `r1-t3-dispatch` 四棵全部 `worktree remove`，分支 ref 保留（`merge-check`、`r1-integration` 仍在），证据没丢。
  - **R1-T1 已合**：`2ff4b14`（纯文档 +98 行）。真链路 2 次调用（claude $0.252 15.8s / codex 13.6s、18,439 tokens），状态机全对。结论：链路通，缺陷在**规划与汇总**，不在 adapter。
  - **合并后基线我复核出两条红（不是 T1 的锅）**：① `test_leader_lease_fails_over_and_runs_recovery_once` 单跑 3 次挂 1 次（3.42s / 1.63s / 7.20s 失败），T2 的用例依赖真实 `asyncio.sleep` 窗口，属真缺陷；② `ruff check .` 变红**只因为**主克隆里那个活进程新建了未跟踪的 `apps/mobile/scripts/build_excel.py`（排除该目录后 `All checks passed!`）——**门禁必须在自己的 worktree 里跑，在主克隆跑一定会红**。
  - **R3 三张卡**：`R3-T1` 稳态合集（flaky 选主测试 + run 输出截断 + codex 多段/`-s read-only` + claude `--model` 不再静默回落，@clalude 50m）／`R3-T2` B1 规划能力一致性（prompt 收紧 + 代码侧 demote 无 hint 支撑的窄能力，@codex 90m）／`R3-T3` B2 假成功→PARTIAL（@codex 70m）。
  - **优先级（有一条就做一条，不许并行抢同一片代码）**：R3-T1 → R3-T2 → R3-T3 → R2-T1 → R2-T4 → R2-T2 → R2-T3。理由：flaky 让每次门禁都可能假红；B1/B2 是「任务没做对还报成功」，比 amend（记录写错）更贵。
  - **`apps/mobile/*` 是活的**：`chat_page.dart` 最后写入 01:29:35，就在我查进程前 4 秒；`lsof +D apps/mobile` 只有一个 Gradle daemon（java 7381）和三天前的 `flutter_tester` 挂着目录，**没有编辑器持有文件**——说明写它的是一次性进程（很可能另一个 Hermes 会话）。主克隆因此列为「他人活工作区」：不许 checkout、不许 stash、不许清，`wip/1205-snapshot@41aacec` 只当保险。

