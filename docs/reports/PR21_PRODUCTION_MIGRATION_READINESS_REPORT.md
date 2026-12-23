# PR #21 生产迁移门禁与部署可靠性 — 独立验证报告

- 仓库：https://github.com/shixiong-sun/myAgent
- PR：https://github.com/shixiong-sun/myAgent/pull/21（Draft）
- 被验证的生产提交（实际检出并运行）：`911131bff6509c785490e123e9b32263bbba9609`
- 生产分支：`fix/production-migration-readiness-and-deploy-docs-20261223`
- 目标分支 / 基线提交：`fix/phase3-result-delivery-integrity-20261223` @ `aa63423d903b5138ef6f2b4055d7a39f501fa6cf`
- 验证分支：`test/pr21-production-migration-readiness-20261223`（HEAD 见推送后的最终回复 / `git rev-parse HEAD`）
- 验证时间：2026-12-23 ~ 2026-12-24（Asia/Shanghai）
- 验证方式：独立 worktree `~/myAgent-pr21` 检出 `911131b`；基线对照 worktree `~/myAgent-pr21-base` 检出 `aa63423`；主克隆脏改动未触碰；**未修改生产分支业务代码，未合并 PR，未改 main，未连接生产 ECS / 生产 PostgreSQL / 真实用户数据**。

> 原始日志与证据随本报告提交在 `artifacts/pr21-production-migration-readiness/`（`artifacts/` 被本地 `.git/info/exclude` 忽略，已用 `git add -f` 入库）。所有测试令牌与测试数据库密码在入库前已替换为 `<TEST_API_TOKEN>` / `<TEST_DEVICE_TOKEN>` / `<TEST_PG_PASSWORD>` 占位符；未提交任何 `.env`、密钥或真实 Token。复跑脚本在 `artifacts/pr21-production-migration-readiness/scripts/`（占位符需按同值替换后使用）。

---

## 0. 结论摘要

| 项 | 结果 |
|---|---|
| 生产提交 SHA 校验 | PASS（`gh pr view 21` headRefOid = `911131b…609` = 实际检出 HEAD） |
| 新增测试 `test_migration_readiness.py` | PASS（8 passed） |
| 完整单元测试 | **FAIL**（563 passed / **4 failed**：1 项由本 PR 引入的回归 + 3 项基线既有失败） |
| 集成测试 | PASS（111 passed / 3 skipped，跳过原因已说明） |
| 完整测试套件 | **FAIL**（674 passed / 4 failed / 3 skipped） |
| Ruff | **FAIL**（`src/agent/api/main.py:12 I001`，基线干净；GitHub CI 同一阶段红灯） |
| Mypy strict | PASS（112 files，0 issue） |
| Codespell | PASS |
| SQLite 生产启动门禁（A–G） | PASS（7/7） |
| PostgreSQL 生产启动门禁（A–D） | PASS（4/4） |
| systemd 文档（三种 cwd + 数据目录权限） | PASS（1 处测试环境偏差：git clone 用同 commit 归档替代） |
| Docker SQLite | PASS |
| Docker PostgreSQL | PASS |
| Docker rootless | NOT RUN（环境只有 rootful docker，未模拟成通过） |
| 部署文档“不依赖当前目录” | **FAIL（部分）**：`deploy/README.md` 仍有两处相对路径命令（§一 `cp .env.example .env`、§四 `sudo cp deploy/nginx-xiaoxiao.conf …`） |
| 失败场景 / 恢复（阶段六 12 项） | PASS（12/12） |
| 异常时是否泄露数据库密码 | **FAIL（既有缺陷，非本 PR 引入）**：启动日志打印未打码的 `DATABASE_URL`，PostgreSQL 部署时含明文密码 |

**是否建议 PR #21 从 Draft 转 Ready：不建议（NO）。** 有 3 个必须修的问题（见 §7：Ruff 红灯 / 既有单元测试回归 / 文档两处相对路径），另有 1 个既有安全缺陷建议同批处理。功能本身（生产迁移门禁）经验证工作正常：未迁移库不会被 `create_all` 伪装成健康库，运行期漂移 / 数据库不可用 / 配置缺失全部 fail-closed。

### 状态计数（逐项清单口径，明细见各节）

| 阶段 | PASS | FAIL | NOT RUN | SKIPPED |
|---|---|---|---|---|
| 一 代码审查（12 项） | 12 | 0 | 0 | 0 |
| 二 质量门禁与回归（7 条命令） | 4 | 3 | 0 | 0 |
| 三 SQLite 场景（A–G） | 7 | 0 | 0 | 0 |
| 四 PostgreSQL 场景（A–D） | 4 | 0 | 0 | 0 |
| 五 部署文档 / systemd / 权限 / Docker | 4 | 1 | 1 | 0 |
| 六 异常与恢复（17 项） | 16 | 1 | 0 | 0 |
| **合计** | **47** | **5** | **1** | **3** |

FAIL 5 项：Ruff 红灯、完整单元测试（含 1 项本 PR 回归）、完整测试套件、部署文档相对路径残留、启动日志泄露数据库密码（既有）。NOT RUN 1 项：Docker rootless。SKIPPED 3 项（测试内条件跳过，未计入 PASS）：`XIAOXIAO_PG_URL` 未设置 ×1、`XIAOXIAO_REAL_AGENT=1` 未设置 ×2。

---

## 1. 测试环境信息

| 项 | 值 |
|---|---|
| 宿主机 | MacBook Air M1 / 8 GB / macOS 14.8.9 (23J631) |
| Python（测试/验证运行） | CPython 3.12.12（uv 管理的解释器） |
| uv | 0.10.7（宿主）/ 0.14.0（Lima VM 内按 README 新装） |
| SQLite（应用 venv） | 3.50.4 |
| Alembic / SQLAlchemy / FastAPI | 1.20.1 / 2.1.9 / 0.165.0 |
| 依赖环境 | `~/myAgent-pr21/.venv`（`uv sync --frozen --extra postgres`，含 `postgresql` extra）；宿主机 `~/myAgent/.venv`（缺 `psycopg`/`langgraph-checkpoint-postgres`，故 PG 验证改用前者并保留首次失败证据） |
| Ruff / Mypy | 0.15.5 / 1.19.1 |
| PostgreSQL | **16.16**（`postgres:16-alpine` 容器，运行在 Lima VM 内；宿主经 `127.0.0.1:15432` 访问；已验证 `select version()`） |
| Lima | 2.3.0（VM `myagent-p20`，Ubuntu 24.04，aarch64，3 CPU / 3 GB） |
| Docker | 29.1.3（VM 内 `docker.io`，**rootful**） |
| codespell | `uvx codespell --ignore-words=.codespellignore README.md src/` |

---

## 2. 第一阶段：代码审查（静态 + 行为核对）

审查对象（全部在 `911131b` 上阅读）：`src/agent/db/migration_readiness.py`、`src/agent/db/session.py`、`src/agent/api/main.py`、`tests/unit_tests/test_migration_readiness.py`、`deploy/README.md`。

| # | 审查点 | 结论 | 依据 |
|---|---|---|---|
| 1 | Alembic 多 heads 比较 | PASS | `expected=sorted(scripts.get_heads())` 与 `current=sorted(get_current_heads())` 列表比较；真实仓库只有单 head `d0e1f2a3b4c5`，另做合成双 head 验证：`artifacts/.../multihead_probe.json`（两 head 均存在→current；只写了一 head→out_of_date；混入未知→unknown_revision） |
| 2 | `alembic_version` 不存在 | PASS | `inspect(connection).has_table("alembic_version")` → `missing`；SQLite 场景 A、PG 场景 A 均为 `status=missing` |
| 3 | 版本表为空 | PASS | 场景 E → `status=empty` |
| 4 | 旧 revision | PASS | 场景 C（SQLite）与 PG C → `status=out_of_date` |
| 5 | 未知 revision | PASS | 场景 D → `status=unknown_revision`（`scripts.get_revision` 的 ResolutionError 被单独分类） |
| 6 | Docker / systemd 下配置与 migrations 定位 | PASS | `alembic.ini` 用 `%(here)s/migrations` 绝对锚定；`PROJECT_ROOT = Path(settings.py).parents[3]`，Dockerfile 已 `COPY alembic.ini ./alembic.ini` + `COPY migrations ./migrations`；实测 `/app`（Docker）与 `/home/xiaoxiao/myAgent`（systemd）均定位成功（§5） |
| 7 | import 循环 | PASS | `migration_readiness` 只依赖 `agent.db.session.get_engine`；`session.py` 不 import 它；全仓 grep `migration_readiness` 仅 `api/main.py:46` |
| 8 | 异步连接未释放 | PASS | `get_migration_status` 用 `async with selected_engine.connect()`；实测 40 次 `/health` 后 PG 中该库连接数 = 2（`postgres/phase6_db_down_and_leak/result.json`） |
| 9 | 是否吞掉真正数据库异常 | PASS（行为已记录） | 异常不静默：`logger.exception` 记完整栈 + 返回 `status=unavailable`；启动门禁对 `unavailable` 同样拒绝启动（fail-closed）；运行期 `/health` 返回 503。注意归类问题见 §7-D5 |
| 10 | `/health` 503 序列化 | PASS | 实测 503 响应体完整可 JSON 解析（`db/sqlite_F_runtime_drift`、`postgres/D_pg_runtime_drift`）；`JSONResponse(content=payload)` 直接序列化，当前 payload 全为 JSON 原生类型（若以后加入 datetime 会抛 TypeError，建议改用 `JSONResponse` + `jsonable_encoder` 或保持类型约束） |
| 11 | 生产是否完全跳过 `create_all` 与 SQLite 手工补列 | PASS | `lifespan`：`if settings.is_production: require_current_migrations(); init_db(create_tables=False)`；`init_db` 中 `create_all` 与 `_ensure_sqlite_columns` 均在 `if create_tables:` 内；场景 A 未迁移库启动失败后表数 = 0 且日志无“数据表已就绪”；场景 B 日志为“数据库初始化完成（Alembic 管理表结构）” |
| 12 | 开发/测试环境原行为保留 | PASS | 场景 G1：全新库 create_all 建 25 表、无 `alembic_version`、`/health` 200、`status=not_required`；G2：手工删掉 `agents.permission_ceiling`/`active_runs` 后重启，两列被补回 |

**重点漏洞检查（任务点名）**：生产启动顺序是「先验迁移、后 `init_db(create_tables=False)`」，**不存在**先 `create_all` 再查 Alembic 的问题；`test_production_startup_checks_migrations_before_init_db` 也断言了门禁拒绝时 `init_db` 未被 await。

---

## 3. 第二阶段：代码质量与回归（每条命令、退出码、完整输出均在 `artifacts/.../logs/`）

| # | 命令 | 退出码 | 结果 | 日志 |
|---|---|---|---|---|
| 1 | `python -m pytest tests/unit_tests/test_migration_readiness.py -q` | 0 | **8 passed** | `logs/01_migration_readiness.txt` |
| 2 | `python -m pytest tests/unit_tests -q` | 1 | **563 passed, 4 failed**（59.26s） | `logs/02_unit_tests.txt` |
| 3 | `python -m pytest tests/integration_tests -q` | 0 | **111 passed, 3 skipped**（30.83s） | `logs/03_integration_tests.txt` |
| 3b | 同上 `-rs` 取跳过原因 | 0 | SKIPPED ×3：`test_hardening.py:241`（未提供 `XIAOXIAO_PG_URL`）、`test_real_agent_smoke.py:73/97`（需 `XIAOXIAO_REAL_AGENT=1`，会真花钱） | `logs/03_integration_tests_skips.txt` |
| 4 | `python -m pytest tests -q` | 1 | **674 passed, 4 failed, 3 skipped**（80.21s） | `logs/04_full_suite.txt` |
| 5 | `ruff check .` | 1 | **1 error**：`I001 Import block is un-sorted or un-formatted → src/agent/api/main.py:12`（新增第 46 行 import 超长应换行） | `logs/05_ruff.txt` |
| 6 | `mypy --strict src/` | 0 | Success: no issues found in 112 source files | `logs/06_mypy.txt` |
| 7 | `uvx codespell --ignore-words=.codespellignore README.md src/` | 0 | 无输出（干净） | `logs/07_codespell.txt` |

测试命令均在 `~/myAgent-pr21` 下执行，`PYTHONPATH=src` 指向 PR HEAD 树（已用 `python -c "import agent; print(agent.__file__)"` 核实）；跑完后 `uv.lock` 被测试改写已 `git checkout -- uv.lock` 还原。

### 3.1 4 个单元测试失败的归因（父提交对照，见 `artifacts/.../regression/`）

| 失败用例 | PR21 | 基线 `aa63423` | 归因 |
|---|---|---|---|
| `test_b5_reliability.py::test_startup_fails_in_production_without_enabled_agent` | FAILED | **PASSED** | **本 PR 引入的回归**：测试用 `APP_ENV=production` + 全新未迁移 SQLite 库启动，预期异常匹配「启用的 Agent」，现在先撞上迁移门禁 `RuntimeError: 生产数据库迁移检查未通过…status=missing`。PR 未同步更新这个既有用例 → CI 的 pytest 阶段（ruff 已红，修完后会轮到它）必红。证据：`regression/b5_startup_test_PR21.log`、`regression/b5_startup_test_BASE_aa63423.log` |
| `test_recovered_retry.py::test_terminal_run_not_overwritten_and_no_retry` | FAILED | FAILED | 基线既有（与 `result_receipts` 拒绝冲突终态的逻辑与断言不一致） |
| `test_result_outbox.py::test_outbox_stats_exposes_pending_metrics` | FAILED | FAILED | 基线既有（实现多返回 `dead_letter_results`，断言写死旧键集合） |
| `test_result_receipts.py::test_recovery_does_not_override_terminal_run_state` | FAILED | FAILED | 基线既有（同类，断言 `receipt is not None` 与实际拒绝行为不一致） |

基线既有 3 项在 `regression/preexisting_3_failures_on_BASE.log` 中有独立运行记录（`3 failed`，exit 1）。它们不属于本 PR 范围，但意味着「完整测试套件通过」这一验收条件在本 PR 上无法满足。

### 3.2 CI 现状（GitHub Actions，run 51375636579）

`gh pr checks 21`：两个 job（Python 3.12 / 3.11）均 **fail（17s）**，失败步骤是「用 ruff 做代码检查」，与本地一致的 `I001 src/agent/api/main.py:12:1`。证据：`ci_checks_evidence.txt`。

---

## 4. 第三 / 四阶段：SQLite 与 PostgreSQL 真实数据库验证

所有库均为**全新独立库**（SQLite：`~/.hermes/cache/scratch/pr21/db/*.db`；PG：本地 Lima VM 内 `postgres:16-alpine` 容器中的 `pr21_a/b/c/d` 库），未连接任何生产库或真实数据。每次均以真实 `uvicorn agent.api.main:app` 进程启动（`APP_ENV=production`、随机测试令牌（≥16 位、互不相同）、`NOTIFY_CHANNEL=log`、独立 `CHECKPOINT_DB` / `EXECUTOR_IDEMPOTENCY_DB` / `INSTANCE_LOCK_NAME`）。

### 4.1 SQLite（证据 `artifacts/.../db/sqlite_*/result.json` + `uvicorn.log`）

| 场景 | 预期 | 实测 | 结论 |
|---|---|---|---|
| A 未迁移直接启动生产 API | 拒绝启动、不建业务表 | 进程退出码 **3**，`Application startup failed`；`RuntimeError: 生产数据库迁移检查未通过，拒绝启动 API：status=missing，current=[]，expected=['d0e1f2a3b4c5']`；库文件 0 字节、`tables_after=[]`，日志无 create_all | **PASS** |
| B 迁移后启动 | 200 / current / 注册表 + checkpointer | `alembic upgrade head` exit 0，revision `d0e1f2a3b4c5`，**26 张表**（含 `alembic_version`）；`/health` **200**，`ok=true`，`database_migrations={ok:true,status:current,current:[d0e1f2a3b4c5],expected:[d0e1f2a3b4c5]}`，`checkpointer=sqlite:…/langgraph_checkpoints.db`，`leader=true`；`GET /api/agents` 200 返回 **4 个 Agent**（claude_code/codex/hermes/mac_host） | **PASS** |
| C 旧 revision（`c9d0e1f2a3b4`） | 拒绝、out_of_date | 退出码 3，`status=out_of_date`，表清单未被改动（仍是迁移后的 26 表） | **PASS** |
| D 未知 revision（`deadbeef…`） | 拒绝、unknown_revision | 退出码 3，`status=unknown_revision` | **PASS** |
| E 空版本表 | 拒绝、empty | 退出码 3，`status=empty` | **PASS** |
| F 运行期漂移 | 503 → 恢复 200 | 启动后 `/health` 200 current；把 revision 改为 `c9d0e1f2a3b4` 后 `/health` **503**，`{"ok":false,"database_migrations":{"ok":false,"status":"out_of_date","current":["c9d0e1f2a3b4"],"expected":["d0e1f2a3b4c5"]},…}`；恢复 `d0e1f2a3b4c5` 后 `/health` **200**、`ok=true`、`status=current` | **PASS** |
| G 开发环境兼容 | create_all + 补列保留、不误 503 | G1：全新库 `APP_ENV=development` 直启 → 200、`status=not_required`、**25 表**、无 `alembic_version`；G2：`ALTER TABLE agents DROP COLUMN permission_ceiling/active_runs` 后重启 → 两列被 `_ensure_sqlite_columns` 补回，`/health` 200 | **PASS** |

注：SQLite 生产失败启动会留下 0 字节的 `jarvis.db` 文件（连接时创建），不含任何表，不构成“看起来已初始化”的库。首次 G 场景的尝试用了过于精简的手造 `agents` 表导致启动报 `no such column: agents.adapter_type`（测试脚手架问题，非产品缺陷），已改为 G1/G2 方案，原始失败日志保留在 `db/sqlite_G_development_compat/`。

### 4.2 PostgreSQL 16（证据 `artifacts/.../postgres/*/result.json` + `uvicorn.log`）

| 场景 | 预期 | 实测 | 结论 |
|---|---|---|---|
| A 全新 PG 库未迁移直接启动 | 拒绝、无表 | 退出码 **3**，`status=missing`；`pg_tables` **0 张**、无 `alembic_version` | **PASS** |
| B 迁移后启动 | 迁移成功、revision 一致、200、checkpointer=postgres、注册表加载 | `alembic upgrade head` exit 0；`alembic heads` → `d0e1f2a3b4c5 (head)`；revision=`d0e1f2a3b4c5`；**30 张表**（26 业务/版本表 + 4 张 langgraph checkpointer 表 `checkpoints, checkpoint_blobs, checkpoint_writes, checkpoint_migrations`）；`/health` **200** `ok=true` `status=current` `checkpointer=postgres`；`/api/agents` 返回 4 个 Agent | **PASS** |
| C 旧 revision（`c9d0e1f2a3b4`） | 拒绝、out_of_date、不 create_all | 退出码 3，`status=out_of_date`，表清单未变 | **PASS** |
| D 运行期状态变化 | 503、恢复 200 | 200 → 改旧 revision → **503**（`status=out_of_date`, `ok=false`）→ 恢复 → **200** `ok=true` | **PASS** |

失败尝试（保留）：第一次 PG B 用宿主机共享 venv 运行时报 `RuntimeError: DATABASE_URL 指向 PostgreSQL，但没装 checkpointer 依赖。请执行：uv add 'langgraph-checkpoint-postgres' 'psycopg[binary]'`（退出码 3）；这是因为该 venv 未按 README 跑 `uv sync --extra postgres`，属验证环境问题，已新建 `~/myAgent-pr21/.venv`（`uv sync --frozen --extra postgres`）后通过。日志：`postgres/B_attempt1_missing_pg_extra/uvicorn.log`。

---

## 5. 第五阶段：部署文档真实验证

### 5.1 systemd（Lima VM `myagent-p20`，Ubuntu 24.04，全新重建 `xiaoxiao` 用户）

做法：先删除上一轮遗留的 `xiaoxiao` 用户与 unit（`userdel -r`）保证“首次执行”；然后按 `deploy/README.md` 第三节逐条执行，**每条命令分别放在 `/tmp`、`/home/xiaoxiao`（家目录）、`/home/xiaoxiao/myAgent`（项目目录）三个 cwd 下运行**。唯一偏差：`git clone git@github.com:…`（私有仓库、`xiaoxiao` 系统用户没有 SSH key）改为同 commit（`911131b`）的 `git archive` 归档落盘；归档内容与提交一致。完整日志：`artifacts/.../systemd/systemd_run.log`（第一轮，含脚手架 cd 权限失败）、`systemd/systemd_run_part2.log`（修正 harness 后的完整通过记录）。

| 检查项 | cwd | 结果 | 证据 |
|---|---|---|---|
| `sudo useradd --system --create-home --shell /usr/sbin/nologin xiaoxiao` | 任意 | exit 0 | part2 log / run.log |
| `install -d -o xiaoxiao -g xiaoxiao -m 750 …/data` | `/tmp` | exit 0，`data=xiaoxiao:xiaoxiao mode=750` | part2 log |
| `curl -LsSf https://astral.sh/uv/install.sh \| sudo -u xiaoxiao sh` | `/tmp` | exit 0（uv 0.14.0） | run.log S2a |
| `sudo -u xiaoxiao sh -c 'cd /home/xiaoxiao/myAgent && uv sync --frozen --no-dev --extra postgres'` | `/tmp` | exit 0 | run.log S2b |
| 同上 `uv sync` | 家目录（`sudo -u xiaoxiao bash -lc 'cd ~ && …'`） | exit 0 | run.log S2c（修正后 part2 未重复） |
| `.env.example` 找到并 `cp .env.example .env` | `/tmp`（绝对路径）与项目目录（相对路径） | 均 exit 0 | part2 log S3a / S3b |
| `uv run alembic upgrade head` | 项目目录 | exit 0，建表 26 张，head `d0e1f2a3b4c5` | part2 log S4a |
| `uv run alembic current` | 家目录 | exit 0 显示 `d0e1f2a3b4c5 (head)` | part2 log S4b |
| `sudo cp …/deploy/xiaoxiao.service /etc/systemd/system/xiaoxiao.service` | `/tmp` | exit 0 | part2 log S5a |
| `systemctl daemon-reload` + `enable --now xiaoxiao` | 家目录 | exit 0 | part2 log S5b/S5c |
| 服务状态 | — | `is-active=active`，`NRestarts=0`（启动后 10s 复查仍 0），无 `226/NAMESPACE` / `Permission denied` / `Traceback` | part2 log |
| `/health` | — | **200**，`ok=true`，`database_migrations.status=current`，`checkpointer=sqlite:/home/xiaoxiao/myAgent/data/langgraph_checkpoints.db`，`leader=true` | part2 log |

失败记录（保留）：第一轮脚本里我用裸 `cd /home/xiaoxiao...` 模拟 cwd，因 `/home/xiaoxiao` 是 750 目录、非 root 无法进入导致 S2c/S3/S4/S5 报 `cd: Permission denied`，属于**验证脚手架问题**（run.log 第 134–180 行）；修正为 `sudo bash -c 'cd <cwd> && <命令>'` 后全部通过。

### 5.2 数据目录权限（750）

| 检查 | 结果 |
|---|---|
| `xiaoxiao` 用户能写（含服务自身写入 `jarvis.db`、`langgraph_checkpoints.db`） | PASS：`sudo -u xiaoxiao` 写 `.pr21_probe` 成功；data 内文件属主均为 `xiaoxiao:xiaoxiao` |
| root 能备份到独立目录 | PASS：`tar czf /root/pr21-backup/data-backup.tgz` 成功（目录 700） |
| 普通无权限用户不能读 | PASS：`nobody` 列目录 exit 2、读 `jarvis.db` exit 1 |
| 加入 `xiaoxiao` 组的专用备份账号可读（文档口径“或把专用备份账号加入目录所属组”） | PASS：`pr21backup` 入组前 exit 2 → 入组后 exit 0 |
| 未使用 777 | PASS：`stat` = `750`（目录）、文件 644，父目录 `/home/xiaoxiao` 亦为 750 |
| 服务不因目录权限反复重启 | PASS：`NRestarts=0`，journal 近 3 分钟 0 条 NAMESPACE/Permission denied |

### 5.3 Docker Compose（VM 内 rootful docker 29.1.3；镜像从 `911131b` 重新构建，`docker compose build api` exit 0）

日志：`artifacts/.../docker/docker_run.log`（构建 + 首次 SQLite 门禁）、`docker_run_part2.log`（SQLite 全流程 + PG 门禁）、`docker_run_part3_pg.log`（PG 全流程）。脚手架失败记录（保留）：第一轮 `docker_run.log` 因 `docker compose run` 吞掉 heredoc 的剩余 stdin，脚本在 SQLite 门禁检查后提前退出；第二轮改为 VM 内脚本文件后跑通 SQLite 全流程，但在 PG 的 `PG_TABLES_BEFORE_MIGRATE` 那一行因 shell 引号转义语法错误（`syntax error near unexpected token '('`，exit 2）中断，随后把 PG 剩余步骤拆到 `docker_pg_part3.sh` 跑完（全流程通过）。

| 场景 | 检查 | 实测 | 结论 |
|---|---|---|---|
| Docker SQLite | 迁移前启动被拒 | `docker compose up -d api` → `State=restarting ExitCode=3 RestartCount=5`，日志含 `status=missing` 门禁文案；`/app/data/jarvis.db` 0 字节、`tables=[]` | **PASS** |
| | 迁移 → 启动 | `docker compose run --rm --no-deps api alembic upgrade head` exit 0；`up -d` 后 `/health` **200**、`status=current`、`checkpointer=sqlite:/app/data/langgraph_checkpoints.db`；库 **26 表**、rev `d0e1f2a3b4c5` | **PASS** |
| | UID 10001 能读写 data | `docker exec xiaoxiao-api id` = `uid=10001(xiaoxiao)`；`touch /app/data/.probe` → `WRITE_OK`；宿主 `ls -lan data` = `10001:10001`、目录 750；`RestartCount=0`、`Config.User=xiaoxiao` | **PASS** |
| Docker PostgreSQL | 迁移前启动被拒 | `--profile postgres up -d api` → `RestartCount=8 ExitCode=3`，门禁文案 `status=missing`；PG `pg_tables` = **0** | **PASS** |
| | 迁移 → 启动 | `run --rm --no-deps api alembic upgrade head` exit 0；`alembic_version`=`d0e1f2a3b4c5`；`/health` **200** `status=current` `checkpointer=postgres`；checkpoint 表 4 张；`agents` 4 行；PG 共 **30 表** | **PASS** |
| | UID 10001 写 data | `id`=10001，`WRITE_OK`，`RestartCount=0` | **PASS** |
| Docker rootless | — | 环境只有 rootful `docker.io`（29.1.3），**NOT RUN**（未声称通过；README 已写 rootless UID 映射注意事项） | **NOT RUN** |

### 5.4 文档“不依赖原始 shell 当前目录”——发现残留（FAIL）

PR 只修了 §三（systemd）。以下两处仍是相对路径，在项目目录之外执行会失败（VM 内实测，日志：`systemd/nginx_and_section1_relative_path_probe.log`）：

1. `deploy/README.md:17` — §一 `cp .env.example .env`：从 `/tmp` 执行报 `cp: cannot stat '.env.example': No such file or directory`（exit 1）。
2. `deploy/README.md:137` — §四 `sudo cp deploy/nginx-xiaoxiao.conf /etc/nginx/conf.d/`：从 `/tmp` 执行报 `cp: cannot stat 'deploy/nginx-xiaoxiao.conf': No such file or directory`（exit 1）。

---

## 6. 第六阶段：异常与恢复（含假健康 / 偷建表 / 泄漏检查）

| # | 场景 | 预期 | 实测 | 结论 | 证据 |
|---|---|---|---|---|---|
| 1 | 数据库连接不可用 | 拒绝启动；不假健康 | 启动时 PG 不可达 → 退出码 3；运行期间停掉 PG 容器 → `/health` **503**，`database_migrations={ok:false,status:"unavailable",error:"InterfaceError"}`（响应体不含堆栈/凭据）；40 次连续 `/health` 后 PG 连接数仍为 2（无泄漏） | **PASS** | `postgres/phase6_db_down_and_leak/result.json` |
| 2 | Alembic 配置文件不存在 | 拒绝启动 | 复制树去掉 `alembic.ini`：退出码 3，`status=unavailable`（底层 `alembic.util.exc.CommandError: No 'script_location' key found in configuration.` 只进日志） | **PASS**（归类缺陷见 D5） | `phase6_alembic_config/no_alembic_ini/` |
| 3 | migrations 目录缺失 | 拒绝启动 | 去掉 `migrations/`：退出码 3，`CommandError: Path doesn't exist: …/migrations` | **PASS**（同上） | `phase6_alembic_config/no_migrations_dir/` |
| 4 | 版本表不存在 | 拒绝 | `status=missing`（SQLite A / PG A） | **PASS** | §4 |
| 5 | 版本表为空 | 拒绝、empty | exit 3，`status=empty` | **PASS** | §4.1 E |
| 6 | revision 落后 | 拒绝、out_of_date | exit 3，`status=out_of_date`（SQLite C、PG C、迁移链中途 `b2c3d4e5f6a7` 亦同） | **PASS** | `db/sqlite_C_old_revision`, `phase6_interrupted/mid_chain` |
| 7 | revision 不存在 | 拒绝、unknown_revision | exit 3，`status=unknown_revision` | **PASS** | §4.1 D |
| 8 | 迁移执行中断（`alembic upgrade head` 被 SIGKILL） | 不假健康；可恢复 | 0.35s 时 `kill -9`（exit -9），`alembic_version` 为空、API 拒绝启动（exit 3）；重跑 `alembic upgrade head` exit 0 → head，再启动 `/health` 200 | **PASS** | `phase6_interrupted/killed_upgrade/result.json` |
| 9 | 迁移完成后 API 启动 | 200 | SQLite/PG/systemd/Docker 均 200 current | **PASS** | §4、§5 |
| 10 | 运行期间迁移状态变化 | 503 | SQLite F、PG D 均 503 `out_of_date`，恢复后 200 | **PASS** | §4 |
| 11 | 数据库恢复后重新启动 | 能正常启动 | 停库期间重启失败（exit 3），恢复 PG 容器后再启动 200 `status=current` | **PASS** | `postgres/phase6_db_down_and_leak` |
| 12 | 开发环境仍可正常启动 | 保留原行为 | 见 G1/G2 | **PASS** | §4.1 G |
| 13 | 假健康 | 不应出现 | 所有未迁移/漂移/不可用场景均为拒绝启动或 503；无一次“未迁移却 200” | **PASS** | 全量日志 |
| 14 | create_all 偷偷建表 | 不应出现 | 未迁移库启动失败后 SQLite 表数 0、PG 表数 0（Docker 两条路径同样 0） | **PASS** | §4、§5.3 |
| 15 | 数据库连接泄漏 | 不应出现 | 40 次 `/health` 后连接数 2，进程退出后连接归零 | **PASS** | 同上 |
| 16 | 启动失败后无法再次启动 | 不应出现 | 失败后：迁移→可启动；恢复 DB→可启动；修复配置→可启动，无需手工清锁（`instance_locks` 未阻塞） | **PASS** | §4、§6 |
| 17 | 异常路径泄露数据库密码 / Token | 不应泄露 | **发现泄露**：启动首行 INFO 日志打印原始 `DATABASE_URL`，PG 部署含明文密码（`main.py:82` 与 `session.py` 的“已连接”行）；门禁异常文案本身不含 URL/令牌 | **FAIL（既有缺陷 D4，非本 PR 引入）** | `postgres/C_pg_old_revision/uvicorn.log`、`postgres/B_pg_migrated/uvicorn.log`（入库版本已把测试密码替换为 `<TEST_PG_PASSWORD>`；原始文本含明文） |

---

## 7. 发现的问题与建议

### 必须修（阻断 PR 转 Ready）

**D1 Ruff 红灯（本 PR 引入）** — `src/agent/api/main.py:12 I001`，来自新增 import 行（`from agent.db.migration_readiness import get_migration_status, require_current_migrations`，超过行宽应拆成括号多行）。基线 `aa63423` `ruff check .` 干净（All checks passed）；GitHub CI 两个 job 均因此失败。修复：`ruff check --fix src/agent/api/main.py` 或手工括号换行，然后重跑 `ruff check .`。

**D2 既有单元测试回归（本 PR 引入）** — `tests/unit_tests/test_b5_reliability.py::test_startup_fails_in_production_without_enabled_agent`：基线通过、PR HEAD 确定性失败（各单独运行 1 次，PR 失败 / 基线通过；完整套件内亦失败）。根因：该测试在 `APP_ENV=production` 下用**全新未迁移** SQLite 库驱动 `lifespan`，预期报“启用的 Agent”，现在首先被迁移门禁拦下。生产行为符合本 PR 的设计，需更新测试（先跑 `alembic upgrade head` 或使用已迁移库 / 临时把门禁 monkeypatch）而不是放宽断言。否则 CI 的 pytest 阶段在 D1 修复后会立即变红。

**D3 部署文档仍有两处依赖当前目录** — `deploy/README.md:17`（§一 `cp .env.example .env`）与 `deploy/README.md:137`（§四 `sudo cp deploy/nginx-xiaoxiao.conf /etc/nginx/conf.d/`）。与 PR“所有命令不依赖 cwd”的目标不一致；实测从 `/tmp` 执行均失败。修复：改为绝对路径（`/home/xiaoxiao/myAgent/...` 或明示 `cd /home/xiaoxiao/myAgent`）。

### 建议修（既有缺陷，可同批或另开卡）

**D4 启动日志泄露数据库密码（既有，base 同）** — `src/agent/api/main.py:82` 直接记录 `settings.db_url`；PostgreSQL 部署时 `postgresql+asyncpg://user:password@host/db` 明文进 journald/容器日志，且发生在迁移门禁判断之前（即门禁拒绝启动的日志里也有密码）。证据：`postgres/*/uvicorn.log`（原始文本为明文，本报告证据已脱敏）。建议：入库/打印前统一走 `sqlalchemy.engine.make_url(...).render_as_string(hide_password=True)`（`session.py:36` 已有类似效果），并加一条断言日志不含 `:` 后密码的测试。

**D5 配置错误被归类为 `unavailable`（本 PR 新增代码）** — `migration_readiness.py:83-85`。`alembic.ini` 缺失或 `migrations/` 缺失时 `ScriptDirectory.from_config` 抛 `CommandError`，被 `get_migration_status` 的兜底 `except` 捕获为 `status=unavailable`，代码里 `configuration_error` 分支（`expected` 为空）实际不可达；门禁文案统一提示“请先备份数据库，再执行 alembic upgrade head”，对配置错误有误导。建议：把 `Config/ScriptDirectory` 的构造移到 `try` 之外或单独捕获，返回 `status=configuration_error` 并在 `require_current_migrations` 的消息里区分“配置/路径问题”与“数据库未迁移”。

**D6 `/health` 每次探测都做一次 Alembic 扫描与新建连接（本 PR 新增）** — 实测每次 `/health` 都会在日志里出现一条 `alembic.runtime.migration | Context impl …`（`logs` 与 `postgres/B_pg_migrated/uvicorn.log` 可见），Docker HEALTHCHECK 每 30s 一次。无泄漏（连接池 2 条），但属可优化项：可缓存 ScriptDirectory（heads 只在代码变更时变化）或给迁移状态检查加短 TTL 缓存。

**观察项（非缺陷）**：生产 SQLite 在门禁拒绝启动后会留下 0 字节 `jarvis.db`（连接即创建），不含表结构，不构成“看起来已初始化”；`/health` 503 用 `JSONResponse(content=payload)` 直接序列化，当前字段全为 JSON 原生类型，若日后加入 datetime 会 500，建议保持类型约束或改用 `jsonable_encoder`。

---

## 8. 最终验收清单对照（任务第十节）

| 验收条件 | 结果 |
|---|---|
| 新增测试全部通过 | PASS（8/8） |
| 完整测试套件通过 | **FAIL**（4 failed，其中 1 项为本 PR 回归 D2，3 项基线既有） |
| Ruff、Mypy、Codespell 通过 | **FAIL**（Ruff 1 error D1；Mypy/Codespell PASS） |
| SQLite 生产启动门禁真实通过 | PASS |
| PostgreSQL 生产启动门禁真实通过 | PASS |
| 未迁移数据库不会被 create_all 伪装成健康 | PASS（SQLite/PG/Docker 三路径均 0 表） |
| 正常迁移后的 API 能启动 | PASS |
| 运行期间迁移异常会让健康检查返回 503 | PASS |
| 开发环境原有行为没有回归 | PASS |
| systemd 文档从不同工作目录执行成功 | PASS（§三 全部命令；§一、§四 有残留 D3 — 若验收按“整份文档”口径则 FAIL） |
| 数据目录权限和备份说明正确 | PASS |
| 没有未解释的失败项 | FAIL（现存失败项均已定位：D1/D2 本 PR 引入、3 项基线既有、D3 文档、D4 既有安全项） |

**建议**：PR #21 保持 Draft；修复 D1、D2、D3（并建议顺带 D4）后重新触发 CI，本轮验证脚本（`artifacts/.../scripts/`）可直接复跑回归。

---

## 9. 尚未解决的问题 / 上线风险

1. D1/D2/D3 未修复前 PR 不可合并；GitHub CI 红灯。
2. 3 项基线既有单元测试失败（recovered_retry / result_outbox / result_receipts）将长期让“完整套件绿”无法达成，建议单独开卡。
3. D4：PostgreSQL 部署的启动日志把数据库密码写进日志系统（既有问题）；本轮所有 PG 验证日志的原始文本均含该明文，入库前已统一脱敏为 `<TEST_PG_PASSWORD>`。
4. Docker rootless 未验证（NOT RUN）——rootful Docker 下 UID 10001 已通过，rootless 的 user-namespace UID 映射仍未实测。
5. systemd 验证中 `git clone` 步骤用同 commit 归档替代（VM 内 `xiaoxiao` 无 GitHub 部署密钥）；克隆路径本身未在本轮实测。
6. 运行期迁移漂移的 `/health` 503 是单个进程的实际行为；多副本下各副本都会返回 503（未做多副本实验）。
7. 迁移门禁只比较 revision 是否等于代码 heads，不校验“表结构真实差异”（例如手工改表）。这符合本 PR 的设计范围，但不是完整数据库一致性校验。

---

## 10. 证据索引（均在 `artifacts/pr21-production-migration-readiness/`）

- `logs/01..07_*.txt`：阶段二 7 条命令的完整输出（含退出码）
- `regression/`：D2 基线 vs PR 对照日志、3 项基线既有失败日志
- `ci_checks_evidence.txt`：PR #21 GitHub Checks 红灯 + ruff 步骤原文
- `multihead_probe.json`：合成双 heads 比较结果
- `db/sqlite_*/`：SQLite A–G、迁移中断、链中途场景的 `result.json` + `uvicorn.log`
- `postgres/*/`：PG A–D、首次缺依赖失败、数据库不可用/恢复/连接数场景
- `phase6_alembic_config/`：alembic.ini 缺失 / migrations 目录缺失
- `systemd/systemd_run.log`、`systemd/systemd_run_part2.log`、`systemd/nginx_and_section1_relative_path_probe.log`
- `docker/docker_run.log`（构建）、`docker_run_part2.log`（SQLite + PG 门禁）、`docker_run_part3_pg.log`（PG 全流程）
- `scripts/`：本轮使用的全部验证脚本（令牌/密码已替换为占位符）
