# PostgreSQL Boolean 迁移默认值修复验收报告（PR #18）

- 验收方：Hermes（独立验证；**未修改 `src/`、未修改两个迁移文件、未改 `main`、未合并 PR**）
- 被测 PR：`https://github.com/shixiong-sun/myAgent/pull/18`（Draft）
- 被测分支：`fix/postgres-boolean-migration-defaults-20261223`
- 被测生产代码 HEAD：`e052483a2b3bcde070e898d3bec480f37e12b759`（提交 `1242310` + `e052483`，位于基线 `6e8e5483…` 之上）
- 基线（修复前）：`6e8e5483c3650e1e46498b56dde7a8b2d73b9727`
- 测试分支：`test/postgres-boolean-migration-validation-20261223`（从 `e052483` 创建；只放本报告）
- 被测改动（`git diff 6e8e5483 e052483`，3 增 3 删，全部在 `migrations/versions/`）：
  - `c3d4e5f6a7b8_devices扩展设备资料.py`：`("supports_workspaces", sa.Boolean(), "0")` → `("supports_workspaces", sa.Boolean(), "false")`（该迁移用 `server_default=sa.text(default)` 包装，渲染为 `DEFAULT false`）
  - `d0e1f2a3b4c5_agent_retry_intents.py`：`switchable` `server_default="1"` → `sa.text("true")`；`switched` `server_default="0"` → `sa.text("false")`
- 验证结论：**PASS**（场景 A/B/C/D 全部通过；反向复现成功：基线在 `c3d4e5f6a7b8` 真实失败；已单独说明 `d0e1f2a3b4c5` 的 `switchable/switched` 在 PostgreSQL 16.9 上原本并不会失败，属显式化/一致性改进）

---

## 1. 环境与版本

| 项 | 实际值 |
|---|---|
| PostgreSQL | **16.9**（本机源码编译，`127.0.0.1:55432`，`trust` 认证；`SELECT version()` = `PostgreSQL 16.9 on aarch64-apple-darwin23.6.0`） |
| Python / Alembic | Python 3.12.12；alembic 1.20.1（`~/myAgent-p3mig/.venv`，`uv sync --all-extras --offline --frozen` 独立 venv，`import agent` → `~/myAgent-p3mig/src/agent/__init__.py`） |
| 被测工作副本 | `~/myAgent-p3mig`（`test/postgres-boolean-migration-validation-20261223` @ `e052483`） |
| 基线工作副本 | `~/myAgent-p3mig-base`（detached `6e8e5483`；因 alembic 只跑迁移文件，基线复现时复用 `.venv` 并用 `PYTHONPATH=~/myAgent-p3mig-base/src`，已核对 `import agent` 指向基线 `src`） |
| 测试数据库（修复后） | `myagent_mig_fix`（A/B/C/D）、`myagent_mig_data`（已有数据升级） |
| 测试数据库（反向/基线） | `myagent_mig_baseline`、`myagent_mig_baseline2`、`myagent_mig_baseline3` |
| 生产数据库 | **未使用**（全部为本机新建独立测试库，生产 ECS 上的服务与库全程未触碰） |
| 原始证据目录 | `~/.hermes/cache/scratch/p3mig/val/`（`a_precheck.log`、`a_heads.log`、`a_upgrade.log`、`a_postcheck.log`、`b_defaults.log`、`c_defaults_insert.log`、`d_cycle.log`、`d_defaults_after_reupgrade.log`、`e_data_preserve.log`、`r_baseline_clean.log`、`r_baseline_switchable.log`、`r_baseline_switchable_defaults.log`、`r_baseline_sqlite.log`、`fix_sqlite.log`、`fix_sqlite_defaults.log`、`migrations_test.log`、`gates.log`） |

## 2. 场景 A：全新 PostgreSQL 库执行 `alembic upgrade head` — PASS

迁移前（`myagent_mig_fix`）：`\dt` 输出 `Did not find any relations.`；`select to_regclass('public.alembic_version') is null` → `t`（无 Alembic 历史）。

实际执行的命令（`LC_ALL=en_US.UTF-8`）：

```bash
cd ~/myAgent-p3mig
DATABASE_URL="postgresql+asyncpg://postgres@127.0.0.1:55432/myagent_mig_fix" \
  .venv/bin/alembic upgrade head
```

结果：**退出码 0**；`alembic current` → `d0e1f2a3b4c5 (head)`；`alembic_version` 表值 `d0e1f2a3b4c5`；`public` 下共 **26** 张表。

Alembic 完整迁移日志（`a_upgrade.log` 原文）：

```
INFO  [alembic.runtime.migration] Context impl PostgresqlImpl.
INFO  [alembic.runtime.migration] Will assume transactional DDL.
INFO  [alembic.runtime.migration] Running upgrade  -> eee54ffe0404, 初始表结构：任务/步骤/审批/证据/记忆/提醒
INFO  [alembic.runtime.migration] Running upgrade eee54ffe0404 -> 3c9b7d1e5a42, 多 Agent 调度：注册表 / 子任务 / 运行记录
INFO  [alembic.runtime.migration] Running upgrade 3c9b7d1e5a42 -> b5a1c2d3e4f5, 执行日志增加 kind 列（agent_run 审计）
INFO  [alembic.runtime.migration] Running upgrade b5a1c2d3e4f5 -> d7e8f9a0b1c2, tasks 增加 working_directory
INFO  [alembic.runtime.migration] Running upgrade d7e8f9a0b1c2 -> c1d2e3f4a5b6, agents 增加权限上限与并发名额计数
INFO  [alembic.runtime.migration] Running upgrade c1d2e3f4a5b6 -> c3e4f5a6b7c8, execution_logs 增加事件定位列（subtask_id / agent_id）
INFO  [alembic.runtime.migration] Running upgrade c3e4f5a6b7c8 -> a1b2c3d4e5f6, instance_locks：多副本选主租约（去掉「单副本假设」）
INFO  [alembic.runtime.migration] Running upgrade a1b2c3d4e5f6 -> b2c3d4e5f6a7, agent_sessions / session_events / workspaces / workspace_changes：Agent Runtime（阶段 2）
INFO  [alembic.runtime.migration] Running upgrade b2c3d4e5f6a7 -> c3d4e5f6a7b8, devices 扩展系统信息 / Agent 列表 / 权限上限 / 工作区能力 / 运行快照（阶段 3）
INFO  [alembic.runtime.migration] Running upgrade c3d4e5f6a7b8 -> d4e5f6a7b8c9, memories 扩展来源 / 置信度 / 遗忘时间（阶段 4）
INFO  [alembic.runtime.migration] Running upgrade d4e5f6a7b8c9 -> e5f6a7b8c9d0, automations / automation_runs：主动自动化（阶段 5）
INFO  [alembic.runtime.migration] Running upgrade e5f6a7b8c9d0 -> f6a7b8c9d0e1, 阶段 8：自我维护提案表（maintenance_plans）。
INFO  [alembic.runtime.migration] Running upgrade f6a7b8c9d0e1 -> b7c8d9e0f1a2, tasks 增加无人值守调度所需的租约与预算列
INFO  [alembic.runtime.migration] Running upgrade b7c8d9e0f1a2 -> a7b8c9d0e1f2, 给 execution_logs 增加 run_id，关联到单次 Agent 执行。
INFO  [alembic.runtime.migration] Running upgrade a7b8c9d0e1f2 -> b8c9d0e1f2a3, 给执行日志增加来源事件 ID，支持 Agent 离线日志补传去重。
INFO  [alembic.runtime.migration] Running upgrade b8c9d0e1f2a3 -> c9d0e1f2a3b4, Agent 终态结果云端 Inbox：AgentRun 下发设备列 + agent_result_receipts 表。
INFO  [alembic.runtime.migration] Running upgrade c9d0e1f2a3b4 -> d0e1f2a3b4c5, 恢复重试意图表：云端恢复出的可重试终态结果的持久化重试决策。
exit_code=0
```

未使用 `init_db()`/create_all、未手工建表、未跳过迁移。

## 3. 场景 B：PostgreSQL 系统目录里的真实默认值 — PASS

用 `pg_attribute + pg_attrdef + pg_class`（`pg_get_expr`）查询（`myagent_mig_fix`）：

```
agent_retry_intents|switchable|boolean|true|t
agent_retry_intents|switched|boolean|false|t
devices|supports_workspaces|boolean|false|t
```

（列依次为：表 | 列 | 类型 | 真实默认表达式 | NOT NULL）

`information_schema.columns` 对照：

```
agent_retry_intents|switchable|boolean|true|NO
agent_retry_intents|switched|boolean|false|NO
devices|supports_workspaces|boolean|false|NO
```

| 字段 | 期望 | 数据库实际默认值 | 结果 |
|---|---|---|---|
| `devices.supports_workspaces` | false | `false`（boolean，NOT NULL） | PASS |
| `agent_retry_intents.switchable` | true | `true`（boolean，NOT NULL） | PASS |
| `agent_retry_intents.switched` | false | `false`（boolean，NOT NULL） | PASS |

## 4. 场景 C：默认值实际生效（事务内插入后回滚）— PASS

```
BEGIN;
INSERT INTO devices (id,name,hostname,platform,status,created_at)
VALUES ('e2e_dev_defaults_c','c','host','macOS','online',now());
INSERT INTO agent_retry_intents (id,task_id,subtask_id,result_id,source_run_id,created_at,updated_at)
VALUES ('e2e_intent_defaults_c','task_c','sub_c','rid_c','run_c',now(),now());
SELECT id, supports_workspaces FROM devices WHERE id='e2e_dev_defaults_c';
SELECT id, switchable, switched FROM agent_retry_intents WHERE id='e2e_intent_defaults_c';
ROLLBACK;
```

输出（`c_defaults_insert.log`）：

```
 e2e_dev_defaults_c | f
 e2e_intent_defaults_c | t | f
 dev_rows_after_rollback | intent_rows_after_rollback
                        0 |                           0
exit_code=0
```

即：不显式提供三个布尔列时，数据库自动填 `supports_workspaces=f`、`switchable=t`、`switched=f`；随后 `ROLLBACK`，两行计数均回到 0。

## 5. 场景 D：`downgrade -1` 与重新 `upgrade head` — PASS

在 `myagent_mig_fix` 上（`d_cycle.log`）：

| 步骤 | 命令 | 退出码 | 观察 |
|---|---|---|---|
| 1 | `alembic downgrade -1` | **0** | 日志：`Running downgrade d0e1f2a3b4c5 -> c9d0e1f2a3b4, 恢复重试意图表…`；`alembic_version = c9d0e1f2a3b4` |
| 2 | 检查回滚结果 | 0 | `to_regclass('public.agent_retry_intents') is null` → **t**（表已删）；`pg_indexes` 中该表索引数 **0**；`public` 表总数 **25**；`devices.supports_workspaces` 默认值仍 `false`（未受影响） |
| 3 | `alembic upgrade head` | **0** | 版本回到 `d0e1f2a3b4c5`；表总数回到 **26**（`agent_retry_intents` 重新建出） |
| 4 | 再次查询默认值 | 0 | `devices.supports_workspaces=false`、`agent_retry_intents.switchable=true`、`agent_retry_intents.switched=false` |
| 5 | 重建后再插入验证 | 0 | `supports_workspaces=f`、`switchable=t / switched=f`（事务回滚） |

结论：`downgrade -1` 精确回滚最后一条迁移（表与索引），`upgrade head` 可重建且默认值仍正确。

### 附加：已有数据的老库升级（b2c3d4e5f6a7 → head）— PASS

`myagent_mig_data`：`alembic upgrade b2c3d4e5f6a7`（exit 0，`devices` 当时列：`id,name,hostname,platform,status,last_seen_at,created_at`）→ 插入一行旧设备 `old_dev_1` → `alembic upgrade head`（**exit 0**）→ `select id, supports_workspaces from devices where id='old_dev_1'` → **`old_dev_1|f`**（已有行被默认值 false 正确回填），`alembic_version=d0e1f2a3b4c5`，`devices.supports_workspaces` 默认值 `false`。

## 6. 反向验证（基线 `6e8e5483`，独立测试库）— 复现成功

### 6.1 缺陷 1：`c3d4e5f6a7b8` 的 `supports_workspaces`（真实失败）

```bash
cd ~/myAgent-p3mig-base   # detached 6e8e5483
PYTHONPATH=$PWD/src DATABASE_URL="postgresql+asyncpg://postgres@127.0.0.1:55432/myagent_mig_baseline3" \
  ~/myAgent-p3mig/.venv/bin/alembic upgrade head
```

- 退出码 **1**；迁移到 `b2c3d4e5f6a7 -> c3d4e5f6a7b8` 时失败（`r_baseline_clean.log`）：

```
asyncpg.exceptions.DatatypeMismatchError: column "supports_workspaces" is of type boolean but default expression is of type integer
...
sqlalchemy.exc.ProgrammingError: (sqlalchemy.dialects.postgresql.asyncpg.ProgrammingError) column "supports_workspaces" is of type boolean but default expression is of type integer
[SQL: ALTER TABLE devices ADD COLUMN supports_workspaces BOOLEAN DEFAULT 0 NOT NULL]
```

- 失败后库状态：`public` 表数 **0**、`alembic_version` 不存在（PostgreSQL 事务性 DDL 把整轮 upgrade 回滚干净，未留半迁移态）。
- 相同基线代码在 SQLite 上 `alembic upgrade head` 退出码 **0**（`r_baseline_sqlite.log`）—— 说明该缺陷只在 PostgreSQL 暴露。

### 6.2 缺陷 2：`d0e1f2a3b4c5` 的 `switchable` / `switched`（**实际不会在 PG 16.9 失败**）

为了只暴露第二个文件，先用**修复版**代码把新库 `myagent_mig_baseline2` 迁到 `c3d4e5f6a7b8`（exit 0，避开缺陷 1），再用**基线**代码（`PYTHONPATH=~/myAgent-p3mig-base/src`，已核对基线文件里仍是 `server_default="1"` / `server_default="0"`）执行 `alembic upgrade head`：

- 结果：**退出码 0**，顺利到 `d0e1f2a3b4c5`，26 张表（`r_baseline_switchable.log`）。
- 基线建出的列默认值（`r_baseline_switchable_defaults.log`）：
  ```
  agent_retry_intents|switchable|boolean|true
  agent_retry_intents|switched|boolean|false
  ```
- 插入验证：`switchable=t`、`switched=f`，`supports_workspaces=f`（该库的 supports_workspaces 列由修复版迁移建出）。
- 原因：`server_default="1"` 是**字符串**，SQLAlchemy 在 PostgreSQL 上把它渲染成带引号的布尔字面量 `DEFAULT '1'`/`DEFAULT '0'`，PG 接受（`'1'::boolean = true`、`'0'::boolean = false`）；而 `c3d4e5f6a7b8` 因为用 `sa.text(default)` 直接拼未加引号的 `0`，才触发 `boolean vs integer` 报错。
- 因此 PR 中 `switchable`/`switched` 的改动属于**显式化 / 一致性与可读性改进**（消除依赖隐式字符串引号的写法），不是修复一个已观测到的 PostgreSQL 失败；该改动本身在 PG 与 SQLite 上都行为正确（见第 7 节）。

## 7. 修复后 SQLite 回归与仓库门禁

| 项 | 命令 | 结果 | 退出码 |
|---|---|---|---|
| SQLite 迁移 | `DATABASE_URL=sqlite+aiosqlite:////tmp/p3mig_fix_sqlite.db alembic upgrade head` | 到 `d0e1f2a3b4c5`；`devices.supports_workspaces` 默认值 `false`、`switchable` `true`、`switched` `false`（`pragma table_info`），插入默认 `(0,)` / `(1, 0)` | 0 |
| 迁移集成测试 | `UV_FROZEN=1 pytest tests/integration_tests/test_migrations.py -q` | `2 passed in 8.80s` | 0 |
| Ruff | `ruff check .` | `All checks passed!` | 0 |
| Mypy strict | `mypy --strict src/` | `Success: no issues found in 111 source files` | 0 |
| Codespell | `codespell --ignore-words=.codespellignore README.md src/` | 0 issue | 0 |

迁移全量扫描：所有 `migrations/versions/*.py` 中只有上述两处 `sa.Boolean()` 带默认值（`3c9b7d1e5a42` 的 `enabled`/`requires_approval` 与 `e5f6a7b8c9d0` 的 `enabled` 是 `nullable=False` 且无 `server_default`，不受影响）；其余整数/浮点默认值（`active_runs`、`duplicate_count`、`retry_count`、`attempt`、`backoff_seconds`）均作用在 `Integer`/`Float`/`JSON` 列上，不属同类风险。**未发现遗漏的同类问题。**

## 8. PASS / FAIL / BLOCKED / NOT RUN 汇总

| 项 | 结果 | 证据 |
|---|---|---|
| 场景 A 全新 PG 库 `alembic upgrade head` | **PASS**（exit 0，head `d0e1f2a3b4c5`，26 表） | `a_upgrade.log`、`a_postcheck.log` |
| 场景 B 三个布尔字段真实默认值 | **PASS**（false / true / false） | `b_defaults.log` |
| 场景 C 不提供字段插入 → 默认值生效 + 回滚 | **PASS**（f / t / f；回滚后 0 行） | `c_defaults_insert.log` |
| 场景 D `downgrade -1` → `upgrade head` | **PASS**（exit 0 / 0；表与索引正确回滚并重建；默认值不变） | `d_cycle.log`、`d_defaults_after_reupgrade.log` |
| 附加：已有数据老库升级 | **PASS**（旧行回填 `false`） | `e_data_preserve.log` |
| 反向：基线在 `c3d4e5f6a7b8` 失败 | **复现成功**（exit 1，DatatypeMismatchError，[SQL]… `BOOLEAN DEFAULT 0`） | `r_baseline_clean.log` |
| 反向：基线 `d0e1f2a3b4c5`（switchable/switched） | **未复现失败**（基线在 PG 16.9 也 exit 0；属显式化改进，非缺陷修复） | `r_baseline_switchable*.log` |
| SQLite 迁移回归 + 仓库门禁 | **PASS**（迁移 exit 0；test_migrations 2 passed；ruff/mypy/codespell exit 0） | `fix_sqlite*.log`、`migrations_test.log`、`gates.log` |
| NOT RUN | 生产 ECS 上的 PostgreSQL 部署（本机无 PG 生产实例；本轮只验证本机 PG 16.9） | — |
| NOT RUN | 其它 PG 版本（12–15）兼容性 | — |
| NOT RUN | 带并发写入的在线迁移 | — |

## 9. 结论

- 场景 A/B/C/D 全部 **PASS**，三个布尔字段在 PostgreSQL 16.9 真实系统目录里默认值正确（`false`/`true`/`false`）且插入时实际生效，`downgrade -1`/`upgrade head` 干净往返；修复后的迁移在 SQLite 上同样正常，仓库门禁全绿。
- 反向验证成功复现修复前的 PostgreSQL 失败（`supports_workspaces BOOLEAN DEFAULT 0` → `DatatypeMismatchError`，整轮迁移回滚，库内无残留表）。
- **对 PR #18 的两点如实说明**（不影响 PASS 结论，仅供评审参考）：
  1. `c3d4e5f6a7b8`（`supports_workspaces`）是**必要修复**：基线在 PG 上真实失败，修复后成功。
  2. `d0e1f2a3b4c5`（`switchable`/`switched`）在 PostgreSQL 16.9 上基线**并不会失败**（字符串默认值被 SQLAlchemy 加引号，PG 接受 `'1'`/`'0'`）；该改动是把隐式字符串写法改成显式 `sa.text("true"/"false")`，属一致性/可读性改进，行为与基线一致（默认 true/false）。
- 未修改任何生产代码、迁移文件、`main`；未合并 PR。测试分支只含本报告。

## 10. 证据可复查命令（复跑清单）

```bash
PG=~/.hermes/cache/scratch/pginstall/bin
$PG/pg_ctl -D ~/.hermes/cache/scratch/pgdata -o "-p 55432" -l ~/.hermes/cache/scratch/pg.log start
$PG/dropdb -h 127.0.0.1 -p 55432 -U postgres --if-exists myagent_mig_fix
$PG/createdb -h 127.0.0.1 -p 55432 -U postgres myagent_mig_fix

cd ~/myAgent-p3mig
DATABASE_URL="postgresql+asyncpg://postgres@127.0.0.1:55432/myagent_mig_fix" .venv/bin/alembic upgrade head
$PG/psql -h 127.0.0.1 -p 55432 -U postgres -d myagent_mig_fix -tAF'|' -c "
select c.relname,a.attname,format_type(a.atttypid,a.atttypmod),pg_get_expr(d.adbin,d.adrelid)
from pg_attribute a join pg_class c on c.oid=a.attrelid join pg_namespace n on n.oid=c.relnamespace
left join pg_attrdef d on d.adrelid=a.attrelid and d.adnum=a.attnum
where n.nspname='public' and ((c.relname='devices' and a.attname='supports_workspaces')
   or (c.relname='agent_retry_intents' and a.attname in ('switchable','switched')))
  and a.attnum>0 order by 1,2;"
DATABASE_URL="postgresql+asyncpg://postgres@127.0.0.1:55432/myagent_mig_fix" .venv/bin/alembic downgrade -1
DATABASE_URL="postgresql+asyncpg://postgres@127.0.0.1:55432/myagent_mig_fix" .venv/bin/alembic upgrade head

# 反向（基线）
cd ~/myAgent-p3mig-base
PYTHONPATH=$PWD/src DATABASE_URL="postgresql+asyncpg://postgres@127.0.0.1:55432/<新库名>" \
  ~/myAgent-p3mig/.venv/bin/alembic upgrade head    # 预期 exit 1：DatatypeMismatchError supports_workspaces
```
