# 生产部署准备专项验收报告（PR #19）

- 验收方：Hermes（独立验证；**未修改 `src/`、Dockerfile、docker-compose.yml、部署文档、`main`；未连接生产 ECS；未使用生产数据库/令牌/配置；未合并 PR**）
- 被测 PR：`https://github.com/shixiong-sun/myAgent/pull/19`
- 被测分支：`fix/production-deployment-migration-readiness-20261223`
- 被测 HEAD：`ddd631b8943d7b827aa592f3b5451aa6a3e16177`
- 基线：`c5eaedab5804db70bf6ed1c672c07da054f8464d`
- 被测提交：`adf2c42` / `1611416` / `e78c4b9`（Dockerfile 与聚合镜像内迁移/配置）+ `ddd631b`（回滚文档）
- 改动范围（`git diff --stat c5eaeda HEAD`，3 files, 41+/15-）：`Dockerfile`、`docker-compose.yml`、`deploy/README.md`
- 测试分支：`test/production-deployment-readiness-20261223`（独立 worktree `~/myAgent-p3deploy`，HEAD = 本报告提交）
- 原始日志：`artifacts/production-deployment-validation/`（本地保留，不进 git；见文末清单）

**总体结论**：PR 的核心修复（镜像包含 Alembic 迁移链与 `config/agents.yaml`、`--extra postgres` 依赖、Compose/文档改为“先迁移后启动”、回滚文档不再建议 `downgrade -1`）**全部验证通过**；但在**严格按文档从零部署**时发现 **2 个部署文档缺口（真实失败，可复现）**：
1. **数据目录权限/存在性缺口**（影响 Docker SQLite 路径与 systemd 路径）：`data/` 不存在或由 Docker 以 root 创建后，容器/服务用户 `uid 10001`（xiaoxiao）无法写入 → Compose SQLite 迁移 `unable to open database file`；systemd 单元直接 `226/NAMESPACE` 崩溃循环（`ReadWritePaths` 指向不存在的目录）。文档未写 `mkdir -p data && chown`。补上该步后两者均 PASS。
2. **无迁移直启的“假健康”行为**（场景 C，记录用）：全新库不跑 Alembic 直接启动 API，`create_all` 会建 25 张表 + 自动建 4 张 LangGraph checkpoint 表、`/health` 返回 `ok=true`，但 `alembic_version` 不存在——PR 文档已用“先迁移、后启动”规避，属既有启动行为，未改代码。

详见第 7 节“新发现问题”与第 8 节汇总表。

---

## 1. 测试环境与版本

| 项 | 实际值 |
|---|---|
| 验证机 | macOS 14.8.9 (23J631) / Apple M1 / 8 GB（宿主机**无** Docker/Colima/Podman） |
| 隔离 Linux 测试环境 | **Lima VM** `myagent-p3deploy`：Ubuntu 24.04.5 LTS，kernel 6.8.0-147-generic (aarch64)，3 vCPU / 3 GiB / 25 GiB；只用独立 VM 内资源，未接生产 ECS、未用生产库/令牌/配置 |
| Docker | **29.1.3**（Ubuntu `docker.io` 包，rootful；`docker build`, `docker compose`） |
| Docker Compose | **2.40.3+ds1-0ubuntu1~24.04.1**（plugin；无 buildx，使用经典 builder） |
| 镜像内 Python | **3.12.16**（`python:3.12-slim` 基础镜像） |
| PostgreSQL | **16.16**（`postgres:16-alpine`，docker 容器 `myagent-val-pg-db`，独立测试库 `xiaoxiao` / `xiaoxiao_nomig` / `xiaoxiao_native`） |
| 网络 | VM 无法直连 Docker Hub，已在 VM 的 `/etc/docker/daemon.json` 配置镜像加速（`docker.m.daocloud.io`、`docker.1ms.run`）；`ghcr.io`、`files.pythonhosted.org` 直连可达 |
| 测试凭据 | 全部为随机生成的测试值（`API_TOKEN`/`DEVICE_TOKEN` 两个不同 128-bit hex；`POSTGRES_PASSWORD` 随机 hex；`DEEPSEEK_API_KEY=sk-test-placeholder-not-real`，未调用真实模型），存于 `artifacts/.../config/.env.pg` 与 `.env.sqlite`（仅本地） |
| 隔离措施 | Compose 使用独立 project `myagent-deploy-validation` / `myagent-deploy-validation-sqlite`；容器名覆盖为 `myagent-val-pg-api`、`myagent-val-pg-db`、`myagent-val-sq-api`；PG 数据卷独立命名 `myagent-val-pgdata`；测试前确认 VM 内无 `xiaoxiao-api`/`xiaoxiao-db` 同名容器；未触碰任何既有容器/卷/数据库 |

## 2. 场景 A：Docker 镜像构建 — PASS

命令（VM 内，worktree 副本）：
```bash
cd ~/val/repo && docker build -t myagent-deploy-validation:ddd631b .
```
- 退出码 **0**（日志 `A_image/build.log`，末行：`Successfully tagged myagent-deploy-validation:ddd631b`，`build_exit=0`）
- 镜像：`sha256:dd34ce4eabf8f65ff248fc1e8d90a3f01d30eaa525e5434b0ec5bbf573fe03a3`，`arm64`，147,504,380 bytes（压缩后 712 MB）
- 镜像内 Python 可启动：`docker run --rm --entrypoint python myagent-deploy-validation:ddd631b --version` → `Python 3.12.16`
- 镜像文件检查（`A_image/image_checks.log`）：

| 检查项 | 结果 |
|---|---|
| `/app/alembic.ini` | **PRESENT** |
| `/app/migrations/env.py` | **PRESENT** |
| `/app/migrations/versions/`（17 个迁移文件） | **PRESENT**，含 `d0e1f2a3b4c5_agent_retry_intents.py`、`c3d4e5f6a7b8_devices扩展设备资料.py` |
| `/app/config/agents.yaml` | **PRESENT** |
| `langgraph.checkpoint.postgres.aio` | 可导入（`AsyncPostgresSaver ok`，模块 `langgraph.checkpoint.postgres.aio`） |
| `psycopg` / `asyncpg` | `psycopg 3.3.9` / `asyncpg 0.32.0` |
| 镜像内 Alembic | `alembic heads` → `d0e1f2a3b4c5 (head)`；`alembic history` 17 条完整 |
| 镜像内 `alembic upgrade head` 可启动 | 临时容器 + SQLite：17 步迁移全跑完 `exit=0`，`alembic current` → `d0e1f2a3b4c5 (head)` |
| 镜像配置 | `User=xiaoxiao`，`Workdir=/app`，`Cmd=[uvicorn agent.api.main:app --host 0.0.0.0 --port 8765 --proxy-headers --forwarded-allow-ips *]` |

## 3. 场景 B：真实 PostgreSQL Compose 首次部署 — PASS（迁移/启动/健康/播种全部通过；附 1 个数据目录权限隐患）

独立 project `myagent-deploy-validation`，`.env` 按测试值（`APP_ENV=production`、`NOTIFY_CHANNEL=log`、`ALLOWED_ROOTS=/app/data`、`DATABASE_URL=postgresql+asyncpg://xiaoxiao:***@db:5432/xiaoxiao`），override 文件只做容器名/端口/卷名隔离（`compose-pg.override.yml`），未改被测 compose。

严格按顺序执行（`B_compose_pg/scenario_b.log`）：

| 步骤 | 命令 | 退出码 | 结果 |
|---|---|---|---|
| 1 启动独立 PG | `docker compose ... --profile postgres up -d db` | 0 | `db_ready_after=1s`，容器 `myagent-val-pg-db` healthy |
| 2 构建 API 镜像 | `docker compose ... build api` → `xiaoxiao-cloud:1.0.0` (`db01eaff7b11`) | 0 | — |
| 3 一次性迁移容器 | `docker compose ... run --rm --no-deps api alembic upgrade head` | **0** | 17 条迁移依次成功，末条 `c9d0e1f2a3b4 -> d0e1f2a3b4c5` |
| 4 检查 Alembic 版本 | `psql -c "select version_num from alembic_version"` | 0 | **`d0e1f2a3b4c5`** |
| 5 检查表 | `information_schema.tables` | 0 | 26 张（含 `alembic_version`）；`tasks, subtasks, agent_runs, users, agents, agent_result_receipts, agent_retry_intents` 全部存在 |
| 6 检查布尔默认值（真实 PG 目录） | `pg_get_expr(pg_attrdef…)` | 0 | `devices.supports_workspaces=false`、`agent_retry_intents.switchable=true`、`agent_retry_intents.switched=false`（PR #18 修复在镜像内生效） |
| 7 启动 API | `docker compose ... up -d api` | 0 | 容器 `myagent-val-pg-api` running |
| 8 `/health` | `curl http://127.0.0.1:18876/health` | 200（启动后 3 s） | 见下 |
| 9 稳定性 | `docker inspect` | — | `Status=running Running=true RestartCount=0 OOM=false ExitCode=0`（无启动循环、无迁移错误日志） |

`/health` 实际 JSON（`B_compose_pg/health.json`，节选）：
```json
{"ok":true,"devices_online":0,
 "agent_result_outbox":{"reported_devices":0,"unavailable_devices":0,"pending_results":0,"dead_letter_results":0,"delivery_attempts":0,"oldest_pending_age_seconds":null,"devices":[]},
 "model":"deepseek-flash","checkpointer":"postgres","leader":true,
 "events":{"written":0,"dropped":0,"write_failed":0,"forced_stops":0,"queue_depth":0},
 "scheduler":{"available":true,"active_tasks":0,"open_runs":0,"leased_tasks":0,"reconciler_running":true,
   "result_receipts":{"available":true,"total":0,"duplicates":0,"awaiting_reconciliation":0,"reconciliation_failures":0,"oldest_unreconciled_age_seconds":null}}}
```
- `ok=true`、`checkpointer="postgres"`、`leader=true`、`scheduler.available=true` 全部满足。
- **真实 PostgreSQL Checkpointer 初始化证据**（不只是 asyncpg 连接）：
  - API 日志：`agent.workflow.checkpoint | 规划图 checkpointer 就绪：postgres`（连接日志为 `agent.db.session | 数据库已连接：postgresql+asyncpg://xiaoxiao:***@db:5432/xiaoxiao`，两者独立）。
  - PG 表清单在 API 启动后新增 4 张 LangGraph 持久化表：`checkpoints`、`checkpoint_blobs`、`checkpoint_writes`、`checkpoint_migrations`（迁移刚结束时 26 张 → 启动后共 30 张）。
- **Agent 注册表/播种**：
  - 日志：`Agent 配置播种完成：4 个（来自 /app/config/agents.yaml）`、`Agent 注册表就绪：4 个（配置播种 4 条）`（未出现 0 个 Agent）。
  - 数据库 `agents` 表：`claude_code|host|t`、`codex|host|t`、`hermes|host|t`、`mac_host|executor|t`；`count(enabled)=4`。
  - `GET /api/agents`（`X-API-Token`）HTTP 200，返回 4 个 Agent（`B_compose_pg/api_agents.json`）。
- **隐患（F-1，见第 7 节）**：`data/` 由 Docker 自动创建为 `root:root 0755`，容器内 `uid=10001(xiaoxiao)` 对 `/app/data` 写失败（实测 `touch: Permission denied` / `PermissionError`）。本场景走 PG，启动阶段未写该目录所以健康检查全绿；但 `executor_idempotency.db`、附件、SQLite checkpointer 等写入 `/app/data` 的功能在该权限下会失败（场景 D 即直接暴露）。

## 4. 场景 C：全新库不迁移直接启动 API（记录行为，不改代码）— 行为已记录

做法：在同一 PG 容器新建空库 `xiaoxiao_nomig`（`tables_before=0`），不跑 Alembic，直接用镜像 `docker run` 启动 API 指向该库（`C_no_migration/scenario_c.log`）。

| 观察项 | 实际结果 |
|---|---|
| 是否启动成功 | 是：`docker_run_exit=0`，`Status=running RestartCount=0`，`/health` HTTP **200**、`ok=true`、`checkpointer=postgres`、`leader=true` |
| 是否因 `create_all` 建表 | **是**：启动后 `tables_after=29`（25 张业务表 + `agent_result_receipts`/`agent_retry_intents` 等新表 + 4 张 LangGraph `checkpoint*` 表；`has_receipts=t`、`has_retry_intents=t`、`devices.supports_workspaces` 列存在） |
| 是否存在迁移版本缺失 | **是**：`alembic_version_exists=f`；对同一库执行 `alembic current` 无版本输出（仅 `Context impl PostgresqlImpl.`） |
| 是否有明确错误日志 | **否**：日志无报错、无告警；Agent 也正常播种 4 个 |
| 是否“看似健康但未迁移” | **是**：`/health` 全绿但数据库没有 Alembic 历史 → 后续 `alembic upgrade head` 会在已有表上冲突/不可用 |
| 结论 | 现状：应用启动 `create_all` 会掩盖“未迁移”；PR 的文档/compose 已强制 `run --rm --no-deps api alembic upgrade head` 先于 `up -d api`（场景 B 验证通过），本场景仅如实记录，未修改生产代码 |

（本场景容器已删除，数据库 `xiaoxiao_nomig` 留在测试 PG 容器内作证据。）

## 5. 场景 D：SQLite 默认部署回归 — **首次 FAIL（文档路径权限缺口），补建/赋权 data/ 后 PASS**

独立 project `myagent-deploy-validation-sqlite`，`.env` 中 `DATABASE_URL` 留空（默认 SQLite），数据卷为独立目录 `./data`（未用任何已有用户 data 目录）。

| 步骤 | 命令/动作 | 退出码 | 结果 |
|---|---|---|---|
| 1 构建镜像 | `docker compose ... build api` | 0 | 缓存复用，`xiaoxiao-cloud:1.0.0` |
| 2 一次性迁移（**按文档路径，Docker 自动创建 `data/`**） | `docker compose ... run --rm --no-deps api alembic upgrade head` | **1 (FAIL)** | `sqlite3.OperationalError: unable to open database file`；`data/` 属主 `root:root`，容器用户 `uid=10001` 不可写（`D_sqlite/attempt1_migrate.log`） |
| 3 修复环境 | `chown -R 10001:10001 data` | 0 | `drwxr-xr-x 2 10001 10001 data` |
| 4 重试迁移 | 同步骤 2 | **0 (PASS)** | 17 条迁移全过（`D_sqlite/attempt2_migrate.log`） |
| 5 检查 SQLite | 容器内 python 读 `./data/jarvis.db` | 0 | `alembic_version=('d0e1f2a3b4c5',)`、26 张表、`agent_result_receipts=True`、`agent_retry_intents=True` |
| 6 启动 API | `docker compose ... up -d api` | 0 | `Status=running Running=true RestartCount=0 OOM=false` |
| 7 `/health` | `curl http://127.0.0.1:18877/health` | 200（3 s） | `ok=true`、`checkpointer="sqlite:/app/data/langgraph_checkpoints.db"`、`leader=true`、`scheduler.available=true` |
| 8 SQLite checkpointer | 日志 + 数据文件 | — | 日志 `规划图 checkpointer 就绪：sqlite:/app/data/langgraph_checkpoints.db`；`data/` 出现 `jarvis.db`、`jarvis_checkpoints.db` 对应文件 `langgraph_checkpoints.db`（含 `-wal/-shm`） |
| 9 Agent 配置 | 日志 + SQLite 查询 | — | `Agent 配置播种完成：4 个（来自 /app/config/agents.yaml）`；SQLite `agents`：`claude_code, codex, hermes, mac_host` 全 `enabled=1`，`enabled_count=4` |
| 10 PG 可选依赖未破坏 SQLite | 同一镜像（`--extra postgres`）跑到 SQLite | — | 正常启动与迁移，无 psycopg 相关错误 |

（中间另有一次失败尝试：override 写了相对路径的额外 volumes，`.env` 端口 8765 与场景 B 冲突 → `port 8765 already allocated`；改用 Compose `!override` 替换端口后通过。日志保留在 `D_sqlite/scenario_d_attempt2_portconflict.log`，属测试环境配置问题，不是产品缺陷。）

## 6. 场景 E：systemd 部署命令检查（干净 Ubuntu 24.04 Linux）— 静态一致性 PASS；按 README 直跑 **FAIL（缺 data 目录，226/NAMESPACE 崩溃循环）**，补建后 **PASS**

均在 Lima Ubuntu 24.04.5 VM 原生执行（非 macOS 模拟）：

| 检查项 | 结果 |
|---|---|
| `uv sync --frozen --no-dev --extra postgres` | **PASS**：exit 0（uv 0.14.0，Python 3.12.3 系统解释器；作为 `xiaoxiao` 用户再跑一次也 exit 0，见 `E_systemd/uv_sync_as_xiaoxiao.log`） |
| PostgreSQL Checkpointer 依赖可导入 | **PASS**：`psycopg 3.3.9`、`asyncpg 0.32.0`、`alembic 1.20.1`、`langgraph.checkpoint.postgres.aio` / `AsyncPostgresSaver` OK |
| Alembic 找到配置与迁移文件 | **PASS**：`alembic heads` → `d0e1f2a3b4c5 (head)`；原生 SQLite `alembic upgrade head` exit 0；原生 venv 直连真实 PostgreSQL 容器（`xiaoxiao_native` 新库）`upgrade head` exit 0，版本落库 `d0e1f2a3b4c5` |
| 入口可执行文件 | **PASS**：`.venv/bin/uvicorn`（uvicorn 0.41.0）与 `.venv/bin/alembic` 存在且可执行 |
| unit ↔ 文档一致性（7 项断言） | **全部 PASS**：`WorkingDirectory=/home/xiaoxiao/myAgent` 与 README clone 路径一致；`EnvironmentFile=/home/xiaoxiao/myAgent/.env`；`ExecStart=/home/xiaoxiao/myAgent/.venv/bin/uvicorn agent.api.main:app …` 与 `uv sync` 产出的 `.venv/bin/uvicorn` 一致；`ReadWritePaths=/home/xiaoxiao/myAgent/data` 与文档数据目录一致；README 的 `--extra postgres` 与 `uv run alembic upgrade head` 均在 |
| unit 语法/路径校验 | `systemd-analyze verify`（未部署路径时因缺路径报 1，属测试位置差异）；按 README 部署到 `/home/xiaoxiao/myAgent` 并补建 `data/` 后 `sudo systemd-analyze verify /etc/systemd/system/xiaoxiao.service` → **exit 0** |
| **按 README 步骤 1→5 直跑 systemd** | **FAIL**：`systemctl start xiaoxiao` 后 `226/NAMESPACE` 崩溃循环（重启计数升至 53）：`Failed to set up mount namespacing: /home/xiaoxiao/myAgent/data: No such file or directory`（`E_systemd/scenario_e2_systemd_runtime.log`）——README 步骤 1–5 没有 `mkdir data/` |
| 补建目录后重启 | **PASS**：`sudo install -d -o xiaoxiao -g xiaoxiao -m 750 /home/xiaoxiao/myAgent/data` → `systemctl start xiaoxiao` → `is_active=active`、`SubState=running`、`MainPID` 以 `xiaoxiao` 运行、`/health` HTTP 200（1 s，`ok=true`、`checkpointer=postgres`、`leader=true`、`scheduler.available=true`）、日志含 `规划图 checkpointer 就绪：postgres`、Agent 播种 4 个（DB `agents`: claude_code/codex/hermes/mac_host 全 enabled）、`uv run alembic upgrade head` 复跑 exit 0（`E_systemd/scenario_e3_after_mkdir.log`、`E_systemd/systemd_health.json`） |

部署偏差说明：README 第 2 步用 `curl astral.sh/uv/install.sh | sudo -u xiaoxiao sh` 装到 `~xiaoxiao/.local/bin/uv`；本次为节省时间把 uv 0.14.0 放到 `/usr/local/bin/uv`（同版本二进制），其余路径/命令与 README 一致。此偏差不影响结论（uv 版本、sync 参数、venv 路径均相同）。

## 7. 新发现的问题（含复现证据）

### F-1【部署文档缺口 / 真实失败】`data/` 目录权限与存在性未说明，导致 Docker SQLite 首次部署与 systemd 首次启动失败

- **现象 A（Docker）**：按 `deploy/README.md` 方式 A（SQLite）执行：
  ```bash
  docker compose build api
  docker compose run --rm --no-deps api alembic upgrade head
  ```
  在干净宿主机上失败：Docker 自动创建的 `./data` 为 `root:root 0755`，容器以 `uid=10001(xiaoxiao)` 运行 →
  `sqlite3.OperationalError: unable to open database file`
  证据：`D_sqlite/attempt1_migrate.log`（退出码 1）、`ls -ld data` → `drwxr-xr-x 2 root root`。
- **现象 B（Docker PG 模式的潜在影响）**：场景 B 的容器内 `docker exec myagent-val-pg-api sh -c 'touch /app/data/probe'` → `Permission denied`；`python -c open('/app/data/probe2','w')` → `PermissionError`。即 PG 模式启动/健康检查正常，但任何写 `/app/data` 的功能（executor 幂等库、附件、迁移备份文件）都会失败。
- **现象 C（systemd）**：按 `deploy/README.md` 三、systemd 步骤 1→5 执行（克隆 → `uv sync --frozen --no-dev --extra postgres` → `.env` → `uv run alembic upgrade head` → 安装 unit 并 `enable --now`）：
  `xiaoxiao.service: Failed to set up mount namespacing: /home/xiaoxiao/myAgent/data: No such file or directory`，`Main process exited, code=exited, status=226/NAMESPACE`，`Restart=always` 使其崩溃循环（重启计数 53）。
  根因：unit 含 `ProtectHome=read-only` + `ReadWritePaths=/home/xiaoxiao/myAgent/data`，该路径必须已存在；README 未要求创建。
- **修复（手工、非代码）与验证**：
  - Docker：`mkdir -p data && chown 10001:10001 data`（或 compose 增加初始化）→ 迁移 exit 0、API `/health` 200、SQLite checkpointer/Agent 正常。
  - systemd：`sudo install -d -o xiaoxiao -g xiaoxiao -m 750 /home/xiaoxiao/myAgent/data` → 服务 active、`/health` 200、`checkpointer=postgres`。
- **建议**：在 `deploy/README.md` 两种方式的第一步补 `mkdir -p` + 属主设置（Docker 用 `chown 10001:10001 data`，systemd 部署在安装 unit 前用 xiaoxiao 身份 `mkdir -p data`）；或在 compose 里加一个一次性 `init-data`/`user: "0"` 的初始化步骤；unit 也可把 `ReadWritePaths` 改为 `ReadWritePaths=-/home/xiaoxiao/myAgent/data`（可选）。
- **归属**：非 PR #19 引入（Dockerfile 的用户/数据目录与 unit 均为既有文件），但 PR 目标为“生产部署准备”，且文档被本 PR 改写，建议在合并前补齐该步骤。

### F-2【既有启动行为，已记录】不执行 Alembic 直接启动 API 时，`create_all` 会建出全部表且 `/health` 全绿，但没有 `alembic_version`

- 证据：`C_no_migration/scenario_c.log`（`tables_before=0`、`tables_after=29`、`alembic_version_exists=f`、`health_http=200`、`ok=true`、无任何错误日志、`alembic current` 无版本）。
- 影响：若运维漏跑迁移，服务看起来完全健康，后续再跑 `alembic upgrade head` 会因表已存在而失败/需要手修；PR #19 的 compose 注释与 README 已把“先迁移、后启动”写死（`run --rm --no-deps api alembic upgrade head` → `up -d api`），场景 B 已验证该路径正确。建议（可选）在 `/health` 或启动日志中暴露 `alembic_version` 缺失告警；本 PR 未要求，不阻塞。

### F-3【观察，不阻塞】`docker-compose.yml` 的 `api` 端口固定绑定 `127.0.0.1:8765`

- 同机并行跑多个 project 时需覆写端口（本次用 override + `ports: !override` 解决）。文档已说明端口只绑 127.0.0.1、公网走 nginx，不属缺陷。

### F-4【测试过程辅助失败尝试（非产品缺陷，保留记录）】

| 失败尝试 | 现象 | 处理 | 结果 |
|---|---|---|---|
| VM 首次 `setup_vm.sh`（apt） | `E: Could not get lock /var/lib/apt/lists/lock`（cloud-init 的 apt-get 仍在跑） | 等 30 s 后重跑 | exit 0，Docker 29.1.3 装好 |
| 场景 A 首次 `docker build --progress=plain` | `Usage: docker build …` / `build_exit=125`（Ubuntu `docker.io` 包无 buildx，不支持该 flag） | 去掉 `--progress=plain`，用普通 `docker build` | exit 0，`Successfully built dd34ce4eabf8` |
| 场景 D 首次重试 | Compose override 相对路径额外挂卷 + `.env` 端口 8765 与场景 B 冲突 → `port 8765 already allocated`（`api_up_exit=1`） | override 去掉额外 volumes，改为 `ports: !override ["127.0.0.1:18877:8765"]` | exit 0，`/health` 200 |
| `systemd-analyze verify` 以普通用户跑 | `Command /home/xiaoxiao/myAgent/.venv/bin/uvicorn is not executable: Permission denied`（无法穿越 `/home/xiaoxiao` 750） | 改用 `sudo systemd-analyze verify`（并已补建 data/） | exit 0 |

## 8. PASS / FAIL / BLOCKED / NOT RUN 汇总

| 项 | 结论 | 证据 |
|---|---|---|
| 场景 A Docker 镜像构建（exit 0、镜像文件、PG 依赖、alembic CLI、SQLite 升级 smoke） | **PASS** | `A_image/build.log`、`A_image/image_checks.log` |
| 场景 B 真实 PG Compose 首次部署（db → build → 一次性迁移 exit 0 → `d0e1f2a3b4c5` → 核心/Receipt/RetryIntent 表 → API → `/health` 200 `checkpointer=postgres`/`leader=true`/`scheduler.available=true`、无重启循环） | **PASS** | `B_compose_pg/scenario_b.log`、`health.json`、`api_agents.json` |
| 场景 B Agent 播种（`/app/config/agents.yaml` 读取、DB 4 个启用 Agent） | **PASS** | 同上 + PG `agents` 4 行 |
| 场景 B 数据目录可写性 | **FAIL（隐患 F-1）** | 容器内 `touch /app/data` → Permission denied |
| 场景 C 不迁移直启行为记录（create_all 建 29 表、无 `alembic_version`、`/health` 200 无错误） | **已记录（行为）** | `C_no_migration/scenario_c.log`、`health.json` |
| 场景 D SQLite 默认部署（按文档路径首次） | **FAIL（F-1）** | `D_sqlite/attempt1_migrate.log` |
| 场景 D SQLite 默认部署（补 `chown 10001 data` 后） | **PASS** | `D_sqlite/attempt2_migrate.log`、`scenario_d.log`、`health.json` |
| 场景 E `uv sync --frozen --no-dev --extra postgres`（Linux 原生） | **PASS** | `E_systemd/uv_sync.log`、`uv_sync_as_xiaoxiao.log` |
| 场景 E Alembic 找到配置/迁移文件（SQLite + PG 原生迁移） | **PASS** | `native_sqlite_migrate.log`、`native_pg_migrate.log` |
| 场景 E PG Checkpointer 依赖可导入 | **PASS** | `scenario_e.log` |
| 场景 E unit 配置一致性（静态 7 项 + `systemd-analyze verify` 补目录后 exit 0） | **PASS** | `scenario_e.log`、`scenario_e3_after_mkdir.log` |
| 场景 E 按 README 直跑 systemd 启动 | **FAIL（F-1）**，补建 `data/` 后 **PASS** | `scenario_e2_systemd_runtime.log`、`scenario_e3_after_mkdir.log` |
| 回滚安全文档检查（不把 `downgrade -1` 当通用回滚；区分应用镜像/数据库结构回滚；不可逆迁移用备份恢复；未对任何生产库执行回滚） | **PASS** | 见下节 + `git diff c5eaeda HEAD -- deploy/README.md` |
| BLOCKED | 无 | — |
| NOT RUN | 生产 ECS 实机部署（测试纪律禁止）；nginx/HTTPS/WSS 与真实执行器注册；真实模型调用；根目录以外路径的全量生产凭据校验；x86_64 架构镜像；多副本/多主机 PG 高可用 | — |

## 9. 回滚安全文档检查 — PASS

`deploy/README.md` 在 `ddd631b` 中把原来的 `docker compose exec api alembic downgrade -1` 回滚指引替换为“回滚原则”：
- 明确写出 **“不要把 `alembic downgrade -1` 当成通用回滚按钮”**（举例：迁移可能删除新表及其中数据，如 RetryIntent）；
- 区分 **应用镜像回滚**（`docker tag xiaoxiao-cloud:<旧tag> xiaoxiao-cloud:1.0.0` + `docker compose up -d api`，数据库保留在新结构）与 **数据库结构回滚**（不可逆迁移时停服务 + 恢复迁移前备份 + 部署匹配旧镜像，“不要临时猜测 downgrade 命令”）；
- 升级流程新增“先备份并确认可恢复 → 停 API → 构建新镜像 → 一次性容器迁移 → 成功再启动 API；失败保持 API 停止”；
- 已检查全仓库其他文档：仅历史开发/验收报告在开发语境提到 `alembic downgrade`（非生产部署指引）；`deploy/`、`docker-compose.yml`、`Dockerfile` 中不再有把 `downgrade -1` 当回滚按钮的指引；
- 本次验证全程未连接生产 ECS、未对任何生产库执行回滚。

## 10. 原始证据清单（`artifacts/production-deployment-validation/`，本地保留，不进 git）

```
env.log                                     # 环境版本（Docker/Compose/PG/镜像/Python）
config/.env.pg  config/.env.sqlite          # 随机测试 .env（不含真实凭据）
config/compose-pg.override.yml  config/compose-sqlite.override.yml
config/setup_vm.sh  scenario_a_checks.sh  scenario_b.sh  scenario_c.sh  scenario_d.sh  scenario_e.sh  scenario_e2.sh  scenario_e3.sh
A_image/build.log  A_image/image_checks.log
B_compose_pg/scenario_b.log  health.json  api_agents.json
C_no_migration/scenario_c.log  health.json
D_sqlite/build_api.log  attempt1_migrate.log  attempt2_migrate.log  scenario_d.log  scenario_d_attempt2_portconflict.log  health.json
E_systemd/uv_sync.log  uv_sync_as_xiaoxiao.log  native_sqlite_migrate.log  native_pg_migrate.log  scenario_e.log  scenario_e2_systemd_runtime.log  scenario_e3_after_mkdir.log  systemd_health.json
```

测试环境：Lima VM `myagent-p3deploy`（Ubuntu 24.04.5，Docker 29.1.3 / Compose 2.40.3 / PG 16.16）；测试用 Compose project `myagent-deploy-validation`（PG）与 `myagent-deploy-validation-sqlite`（SQLite），容器名 `myagent-val-*`，未触碰任何既有容器/卷/数据库，未触碰生产 ECS。验证结束后可 `limactl stop myagent-p3deploy` / `limactl delete myagent-p3deploy` 清理（VM 内所有卷与测试库均为本轮新建）。
