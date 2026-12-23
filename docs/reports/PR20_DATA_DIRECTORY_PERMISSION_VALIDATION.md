# PR #20 数据目录权限修复专项验收报告

- 验收方：Hermes（独立验证；**未修改任何被测文件 / `src/` / `main`；未连接生产 ECS；未使用生产数据库、令牌或凭据；未合并 PR #19 / PR #20**）
- 被测 PR：`https://github.com/shixiong-sun/myAgent/pull/20`（Draft）
- 被测分支：`fix/deploy-data-directory-permissions-20261223`
- 被测 HEAD：**`8dd15262b2b768f14cf35c5c0fb6c1d74eab1b86`**（提交 `7885144` + `8dd1526`，基线 `ddd631b8943d7b827aa592f3b5451aa6a3e16177` = PR #19 HEAD）
- 改动范围（`git diff ddd631b 8dd1526 --stat` → 2 files, 16+/1-）：仅 `deploy/README.md`（+12/-1）与 `docker-compose.yml`（+4 注释），**无 Python/运行时代码、Dockerfile、systemd unit 变更**
- 测试分支：`test/pr20-data-directory-permissions-20261223`（独立 worktree `~/myAgent-p20`，从 `8dd1526` 创建，HEAD = 本报告提交）
- 原始证据：`artifacts/pr20-data-directory-validation/`（`logs/` 原始日志 + `config/` 复现脚本已随本报告强制加入测试分支，可直接复核；仓库本地 `.git/info/exclude` 忽略 `artifacts/`，故需 `git add -f`；`.env` 测试文件与 `tokens.txt` 不入库）

## 总结论：**PASS**（PR #20 通过独立验收）

F-1（数据目录未创建 / 属主错误导致 Docker SQLite 首次部署失败、systemd `226/NAMESPACE` 崩溃循环）已修复并验证：**三个场景均在全新环境按 README 步骤跑通，产品侧无需任何文档外的手工补救**。systemd 场景的两次重试均为测试环境因素（文件复制权限、Lima 注入的宿主代理），非 README 或产品缺陷，日志保留在第 4 节；F-2（不跑 Alembic 直启 API 的“假健康”）按要求单独记录并复测，仍为既有风险（本 PR 未要求修复，未改动运行时代码）。

---

## 1. 环境与版本

| 项 | 实际值 |
|---|---|
| 宿主 | macOS 14.8.9 (23J631) / Apple M1 / 8 GB；Lima 2.3.0；宿主机**无 Docker** |
| 隔离 Linux 环境 | 全新 Lima VM **`myagent-p20`**（验证前删除旧的 `myagent-p3deploy` 并新建；干净 Ubuntu 24.04.5 LTS，kernel 6.8.0-147-generic aarch64，3 vCPU / 3 GiB / 25 GiB） |
| Docker / Compose | **29.1.3**（Ubuntu `docker.io`，rootful）/ **2.40.3+ds1-0ubuntu1~24.04.1** |
| 镜像内 Python | **3.12.16**（`python:3.12-slim`） |
| PostgreSQL | **16.16**（`postgres:16-alpine`，容器 `pr20-pg-db`） |
| 测试凭据 | 全部随机生成：`API_TOKEN`/`DEVICE_TOKEN` 两个不同 128-bit hex、`POSTGRES_PASSWORD` 随机 hex；`DEEPSEEK_API_KEY=sk-test-placeholder-not-real`；`NOTIFY_CHANNEL=log`；**未调用真实模型**（`artifacts/.../config/.env.{sqlite,pg}`，仅本地） |
| 隔离方式 | Compose 独立 project `pr20-sq` / `pr20-pg`；override 文件只覆盖 `container_name`/`ports`/`volumes.<name>.name`（`pr20-sq-api`、`pr20-pg-api`、`pr20-pg-db`、卷 `pr20-pgdata`、端口 18885/18886），不改 build 或运行语义；未触碰任何既有容器/卷/数据库；未接触生产 ECS |
| 与文档的偏差（均为测试环境所需，不影响被测内容） | ① Docker Hub 直连失败，VM 配 `/etc/docker/daemon.json` registry-mirrors（`docker.m.daocloud.io`、`docker.1ms.run`）；② `git clone git@github.com…` 需部署密钥，改用同一 commit 的 `git archive 8dd1526` 落盘到同一路径（内容一致）；③ 删除 Lima 自动注入 `/etc/environment` 的宿主代理变量（指向宿主机 Clash `192.168.5.2:7897`，会拖死 `uv run` 的解析；干净服务器没有该变量）。 |

## 2. 场景 1：Docker SQLite 首次部署（全新目录，严格按 README）— **PASS**

全新目录 `~/val/sq_clean`（`test ! -e data` → `data_dir_absent_before=yes`，无 `.env`、无镜像残留），`.env` 为测试值（`DATABASE_URL` 留空=默认 SQLite）。

| 步骤 | 命令（README 原文） | 退出码 | 结果 |
|---|---|---|---|
| 1 准备目录 | `mkdir -p data && sudo chown 10001:10001 data && sudo chmod 750 data` | 0 | `stat: owner=10001:10001 mode=750`，`drwxr-x---` |
| 2 构建镜像 | `docker compose … build api` | **0** | `xiaoxiao-cloud:1.0.0`（镜像 Id `sha256:e5b10a6d94a6…`，712 MB / arm64） |
| 3 一次性迁移 | `docker compose … run --rm --no-deps api alembic upgrade head` | **0** | `migrations_applied=17`，末条 `c9d0e1f2a3b4 -> d0e1f2a3b4c5` |
| 4 启动 API | `docker compose … up -d api` | **0** | `Status=running RestartCount=0 ExitCode=0` |
| 5 `/health` | `curl http://127.0.0.1:18885/health` | 200（3 s） | `ok=true`、`checkpointer="sqlite:/app/data/langgraph_checkpoints.db"`、`leader=true`、`scheduler.available=true` |
| 6 容器 UID | `docker exec pr20-sq-api id` | 0 | `uid=10001(xiaoxiao) gid=10001(xiaoxiao)`；`ConfigUser=xiaoxiao` |
| 7 `/app/data` 可写 | `docker exec pr20-sq-api sh -c 'ls -ld /app/data; touch /app/data/.probe …'` | 0 | `drwxr-x--- 2 xiaoxiao xiaoxiao /app/data`、`WRITE_OK` |
| 8 SQLite 主库 | 镜像内 python 读 host `data/jarvis.db` | 0 | `alembic_version=('d0e1f2a3b4c5',)`、`tables=26`、`has_receipts=True` |
| 9 Checkpointer 文件 | 日志 + data 目录 | — | 日志 `规划图 checkpointer 就绪：sqlite:/app/data/langgraph_checkpoints.db`；`data/langgraph_checkpoints.db(|-shm|-wal)` 已创建（10001:10001） |
| 10 真实文件型组件（IdempotencyStore） | 容器内（uid 10001）`IdempotencyStore(settings.idempotency_db_path)` → `put` → `get` → 重新打开再 `get` | **0** | `path=/app/data/executor_idempotency.db exists=True size=4096`，`roundtrip={'ok': True, 'n': 42}`，`count=1`，`reopen_get` 一致；宿主机 `data/executor_idempotency.db` 16384 B **10001:10001 644** |
| 11 宿主机映射 | `sudo ls -lan data`（`data` 为 750/10001，普通用户无法 `ls`，需 sudo） | — | 全部文件属主 `10001:10001`：`executor_idempotency.db`、`jarvis.db`(+wal/shm)、`langgraph_checkpoints.db`(+wal/shm) |

结论：**从干净目录按 README 的 `mkdir/chown/chmod → build → run alembic → up -d` 一次通过，无需额外手工补救。**

失败/重试记录（测试脚本问题，非产品缺陷）：首次 IdempotencyStore 探针用 `docker exec … python -`（未加 `-i`，stdin 未接入 → 空脚本 exit 0、无输出），发现后用 `docker exec -i` 重跑成功，证据见 `docker_sqlite/idempotency_supplement.log`。

## 3. 场景 2：Docker PostgreSQL 首次部署（全新目录，按 README 先建 data）— **PASS**

全新目录 `~/val/pg_clean`（`data_dir_absent_before=yes`），`.env`：`DATABASE_URL=postgresql+asyncpg://xiaoxiao:***@db:5432/xiaoxiao`。

| 步骤 | 命令 | 退出码 | 结果 |
|---|---|---|---|
| 1 建目录 | `mkdir -p data && sudo chown 10001:10001 data && sudo chmod 750 data` | 0 | `host owner=10001:10001 mode=750` |
| 2 启动 PG | `docker compose --profile postgres up -d db` | 0 | `db_ready_after=1s`（`pr20-pg-db`） |
| 3 构建 | `docker compose build api` | 0 | — |
| 4 一次性迁移 | `docker compose run --rm --no-deps api alembic upgrade head` | **0** | `migrations_applied=17`；`alembic_version=d0e1f2a3b4c5` |
| 5 启动 API | `docker compose up -d api` | 0 | `api Status=running RestartCount=0 OOM=false ExitCode=0` |
| 6 `/health` | `curl 127.0.0.1:18886/health` | 200（4 s） | `ok=true`、**`checkpointer="postgres"`**、`leader=true`、`scheduler.available=true` |
| 7 容器 UID | `docker exec pr20-pg-api id` | 0 | `uid=10001(xiaoxiao)` |
| 8 `/app/data` 可写 | 容器内 `ls -ld /app/data; touch /app/data/.probe` | 0 | `drwxr-x--- 2 xiaoxiao xiaoxiao`、`WRITE_OK` |
| 9 **真实文件型组件 1**：IdempotencyStore | 容器内 `IdempotencyStore(settings.idempotency_db_path)`：创建 → `put` → 新实例重开 `get` | **0** | `path=/app/data/executor_idempotency.db exists=True size=4096`；`reopen_get={'ok': True, 'value': 'hello-file-component'}`；`count=1` |
| 10 **真实文件型组件 2**：普通文件写读 | 容器内 `Path('/app/data/pr20-write-read.txt').write_text('pr20-file-ok')` 再读回 | 0 | `read_back: pr20-file-ok` |
| 11 宿主机映射 | `sudo ls -lan data` | — | `executor_idempotency.db` 16384 B、`pr20-write-read.txt` 12 B，均 **10001:10001**；目录 `drwxr-x--- 10001:10001` |
| 12 PG Checkpointer | 日志 + PG 表 | — | 日志 `规划图 checkpointer 就绪：postgres`；PG 新增 `checkpoints, checkpoint_blobs, checkpoint_writes, checkpoint_migrations` |
| 13 Agent 配置播种 | 日志 + DB | — | `Agent 配置播种完成：4 个（来自 /app/config/agents.yaml）`；DB `agents`: `claude_code|host|t`、`codex|host|t`、`hermes|host|t`、`mac_host|executor|t`，`enabled=4` |

（宿主侧 `ls data` 非 sudo 报 Permission denied，属 750 + uid 10001 的预期保护；已用 `sudo ls -lan` 取属主/权限证据。）

## 4. 场景 3：全新 Ubuntu 24.04 systemd 部署（严格按 README）— **PASS**

VM 为干净 Ubuntu（验证前 `id xiaoxiao` = 无此用户、无 uv）。按 README 三、systemd 步骤：

| 步骤 | 命令 | 退出码 | 结果 |
|---|---|---|---|
| 1 建用户/代码/数据目录 | `sudo useradd --system --create-home --shell /usr/sbin/nologin xiaoxiao`；代码落盘 `/home/xiaoxiao/myAgent`（测试用归档替代 git clone，见偏差②）；`sudo install -d -o xiaoxiao -g xiaoxiao -m 750 /home/xiaoxiao/myAgent/data` | 0 | `drwxr-x--- xiaoxiao xiaoxiao …/data`；`copy_repo_exit=0` |
| 2 装 uv 与依赖 | `curl -LsSf https://astral.sh/uv/install.sh \| sudo -u xiaoxiao sh`；`sudo -u xiaoxiao …/uv sync --frozen --no-dev --extra postgres` | 0 / **0** | `uv 0.14.0`；依赖装好（含 psycopg/asyncpg/langgraph-postgres） |
| 3 配置 `.env` | `sudo -u xiaoxiao cp .env.example .env` 后写入测试值（`APP_ENV=production`、`DATABASE_URL=postgresql+asyncpg://xiaoxiao:***@172.19.0.2:5432/xiaoxiao_p20`） | 0 | 权限 `600 xiaoxiao:xiaoxiao` |
| 4 建表 | `sudo -u xiaoxiao …/uv run alembic upgrade head` | **0** | `migrations_applied=17`；`alembic_version=d0e1f2a3b4c5`（新库 `xiaoxiao_p20`） |
| 5 unit 安装与启动 | `sudo cp deploy/xiaoxiao.service /etc/systemd/system/`；`daemon-reload && enable --now xiaoxiao` | 0 | 见下 |
| 6 服务状态 | `systemctl is-active xiaoxiao` / `status` | — | **active (running)**，MainPID 以 `xiaoxiao` 运行 uvicorn；`NRestarts=0`，`scheduled_restarts=0` |
| 7 故障检查 | `journalctl -u xiaoxiao \| grep -cE "226/NAMESPACE\|Permission denied"` | — | **`bad_events=0`**（无 226/NAMESPACE、无权限拒绝） |
| 8 unit 校验 | `sudo systemd-analyze verify /etc/systemd/system/xiaoxiao.service` | **0** | — |
| 9 `/health` | `curl 127.0.0.1:8765/health` | 200（1 s） | `ok=true`、`checkpointer="postgres"`、`leader=true`、`scheduler.available=true` |
| 10 进程与文件属主 | `ps -o pid,user,cmd -p $MAINPID`；`sudo ls -lan data` | — | 进程用户 `xiaoxiao`；`executor_idempotency.db`、`pr20-plain.txt` 均属 **xiaoxiao（本 VM uid 997/gid 988）**，目录 `drwxr-x---` |
| 11 真实文件型组件 | 以 `xiaoxiao` 跑 `uv run python pr20_probe.py`：IdempotencyStore 创建/put/reopen + 普通文件写读 | **0** | `path=/home/xiaoxiao/myAgent/data/executor_idempotency.db exists=True size=4096`；`reopen_get={'ok': True}`；`plain_read: systemd-ok` |
| 12 PG Checkpointer / Agent | 日志 + PG 表 | — | `规划图 checkpointer 就绪：postgres`；`checkpoint_blobs, checkpoint_migrations, checkpoint_writes, checkpoints`；`Agent 配置播种完成：4 个（来自 /home/xiaoxiao/myAgent/config/agents.yaml）`；DB 4 个 Agent 全 enabled |

失败与重试（保留日志）：
1. **尝试 1** `systemd/scenario_attempt1_failed.log`：测试脚本用 `sudo -u xiaoxiao cp -a <归档目录>`，但源目录 `/home/sunchangpeng.guest` 权限 750 不可读 → `/home/xiaoxiao/myAgent` 未生成，后续步骤连锁失败（`*.env.example` 缺失等）。**属测试脚本问题**；改为 `sudo cp -a` + `chown -R xiaoxiao:xiaoxiao`（等价于 README 中 `sudo -u xiaoxiao git clone` 的落盘结果）。
2. **尝试 2** `systemd/scenario_attempt2_uv_proxy_hang.log`：`sudo -u xiaoxiao uv run alembic upgrade head` 卡在解析（`uv` 连接 `192.168.5.2:7897`），根因是 Lima 自动在 VM `/etc/environment` 注入的宿主代理变量（`HTTP_PROXY=http://192.168.5.2:7897` 等）；干净 Ubuntu 无此变量。删除该块后重跑。
3. **尝试 3**（`systemd/scenario.log`）：全部 PASS。`scenario_script_exit=1` 仅因脚本最后一条 `grep -c "Scheduled restart job"` 计数为 0（grep 无匹配返回 1），非失败。

## 5. 回归检查（PR #19 项目逐项重跑，未引用旧报告）

| 项目 | 本次是否重跑 | 结果 |
|---|---|---|
| Docker 镜像构建 | **是**（场景 1/2 `compose build api`） | PASS（exit 0，镜像 `xiaoxiao-cloud:1.0.0` = `sha256:e5b10a6d94a6…`） |
| 镜像内文件/依赖 | **是**（`regression/scenario.log`） | PASS：`/app/alembic.ini`、`/app/migrations/env.py`、`/app/migrations/versions`（17 个，含 `d0e1f2a3b4c5`）、`/app/config/agents.yaml` 均 PRESENT；`Python 3.12.16`；`alembic heads` → `d0e1f2a3b4c5`；`psycopg 3.3.9` / `asyncpg 0.32.0` / `AsyncPostgresSaver` 可导入 |
| 镜像内 Alembic 迁移链 | **是** | PASS（17 条；`alembic heads/history` 正常） |
| PostgreSQL 迁移 | **是**（场景 2/3） | PASS（exit 0，`d0e1f2a3b4c5`） |
| SQLite 迁移 | **是**（场景 1） | PASS（exit 0，`d0e1f2a3b4c5`，26 表） |
| PostgreSQL Checkpointer | **是**（场景 2/3） | PASS（`checkpointer=postgres` + 4 张 checkpoint 表） |
| Agent 注册 | **是**（场景 1/2/3） | PASS（日志 4 个、DB 4 个 enabled） |
| 镜像回滚说明（文档） | **是**（文本核对） | PASS：`deploy/README.md` 仍保留“不要把 `alembic downgrade -1` 当成通用回滚按钮”“只回滚应用镜像”“恢复迁移前数据库备份”三条（第 92–94 行）；`git diff ddd631b 8dd1526` 未删改该节 |
| 实际构建旧 tag 镜像并回滚运行 | **NOT RUN** | 本 PR 未触及镜像/回滚路径（仅文档增量），PR #19 验收亦只做文本核对；如需运行级回滚演练另行安排 |

## 6. F-2 单独风险记录（本 PR 不要求修复，未改运行时代码）

复测（`regression/scenario.log`，全新 PG 库 `xiaoxiao_f2`，不跑 Alembic 直接 `docker run` 镜像启动 API）：
- `/health` HTTP 200（4 s），`ok=true`、`checkpointer=postgres`、`leader=true`、`scheduler.available=true`；
- `tables=29`（`create_all` 建表，含 checkpoint 表）、**`alembic_version` 不存在**、`agents=4`、日志 `ERROR/Traceback` 行数 **0**；
- 结论：**F-2 仍存在**（未迁移也能“看起来健康”）；PR #20 通过文档强制“先迁移后启动”规避；建议后续版本在 `/health` 或启动日志中暴露 `alembic_version` 缺失告警（非本次验收范围）。

## 7. 新观察（不阻塞，供文档参考）

- **O-1**：`data/` 为 `uid 10001`、`mode 750` 后，宿主机普通用户（非 root、非 10001）无法 `ls data`（本 VM 与真实服务器同理）。README 说“检查目录及其已有文件的属主/权限”“先备份”，但未提示需 `sudo` 查看/备份；建议补一句“用 `sudo ls -lan data` 检查、备份以 root 执行”。不阻塞 PR #20。
- **O-2**（环境提示，非产品问题）：rootless Docker 的 UID 映射注意事项已写入 README，本次验证用 rootful Docker 无法实测 user-namespace 映射场景 → 该项 **NOT RUN**。
- **O-3**（文档小瑕疵）：systemd 小节第 2 步的 `cd /home/xiaoxiao/myAgent` 是第 3、4 步（`cp .env.example .env`、`uv run alembic upgrade head`）隐含依赖的当前目录；若在新 shell 逐行复制会因不在项目目录而失败。实测脚本显式 `cd /home/xiaoxiao/myAgent` 后正常。不阻塞 PR #20。

## 8. PASS / FAIL / BLOCKED / NOT RUN 汇总

| 项 | 结论 | 证据文件（`artifacts/pr20-data-directory-validation/`） |
|---|---|---|
| 场景 1 Docker SQLite 首次部署（干净目录，按 README） | **PASS**（build 0 / migrate 0 17 条 / up 0 / health 200 / RestartCount 0 / uid 10001 / WRITE_OK / jarvis.db+checkpoint 文件 / IdempotencyStore 实测） | `docker_sqlite/scenario.log`、`migrate.log`、`build.log`、`health.json`、`idempotency_supplement.log` |
| 场景 2 Docker PG 首次部署 | **PASS**（db 1 s ready / build 0 / migrate 0 / up 0 / health 200 / checkpointer=postgres / uid 10001 / WRITE_OK / IdempotencyStore 创建+重开读 / 普通文件写读 / 宿主机 10001:10001 / 4 Agents） | `docker_pg/scenario.log`、`migrate.log`、`health.json`、`data_listing_sudo.log` |
| 场景 3 systemd 全新 Ubuntu 部署 | **PASS**（uv install 0 / uv sync 0 / alembic 0（17 条）/ active / 无 226 / verify 0 / health 200 1 s / checkpointer=postgres / 4 Agents / data 文件归 xiaoxiao / IdempotencyStore 实测） | `systemd/scenario.log`、`scenario_attempt1_failed.log`、`scenario_attempt2_uv_proxy_hang.log`、`alembic.log`、`uv_sync.log`、`health.json` |
| PR #19 回归（镜像构建/内容/迁移链/PG 迁移/SQLite 迁移/PG Checkpointer/Agent 注册/回滚文档） | **PASS**（全部本次重跑） | `regression/scenario.log`、`env.log` |
| 实际旧镜像回滚运行演练 | **NOT RUN** | — |
| rootless Docker UID 映射验证 | **NOT RUN**（README 已写明注意事项） | — |
| F-2 不迁移直启的“假健康”风险 | **单独记录（复测仍存在）**，非本 PR 修复范围 | `regression/scenario.log`、`regression/f2_health.json` |
| BLOCKED | 无 | — |

## 9. 结论与给评审的要点

1. **PR #20 通过独立验收（PASS）**：`8dd15262b2b768f14cf35c5c0fb6c1d74eab1b86` 的文档改动消除了 F-1——全新机器上按 README 执行 Docker SQLite、Docker PostgreSQL、systemd 三条路径均可一次成功，无需文档外补救；容器与 systemd 进程均为非 root（`10001` / `xiaoxiao`），数据目录与真实文件型组件（SQLite 主库、LangGraph SQLite checkpointer、`executor_idempotency.db`、普通文件）均可创建、写入、重开读取，宿主机映射属主正确。
2. **PR #19 能力未回归**：镜像构建与内容（alembic 链 17 条至 `d0e1f2a3b4c5`、`config/agents.yaml`、psycopg/asyncpg/AsyncPostgresSaver）、PG/SQLite 迁移、PG Checkpointer、Agent 注册、回滚文档全部通过（本次重跑，未引用旧报告）。
3. **F-2 仍为独立未解决风险**（本次复测确认），按本 PR 约定不修；O-1/O-2 为文档与环境提示。PR #19 与 PR #20 均未合并，main 未动。

---

## 10. 修复前后对照（同一 VM、同一镜像缓存，独立复现）

为满足“首次执行结果 vs 修复后结果”的可复核对照，除上文三个 PASS 场景外，另用**修复前文档**（`ddd631b` = PR #19 HEAD，README 中 `chown 10001` 出现 0 次）在全新目录重放，证据 `before_fix/`（脚本 `config/scenario_before_fix.sh`）：

| 对照项 | 修复前 `ddd631b` | 修复后 `8dd1526` |
|---|---|---|
| Docker SQLite 全新目录（不手工建 data） | `build_exit=0`，`migrate_exit=1`：`data/` 被 bind mount 创建为 `root:root 755`，`alembic upgrade head` 报 `sqlalchemy.exc.OperationalError: (sqlite3.OperationalError) unable to open database file` | 按 README `mkdir/chown/chmod` 后 `migrate_exit=0`（17 条）、`up` 0、`/health` 200、`WRITE_OK` |
| systemd unit `ReadWritePaths=<不存在目录>` 语义（等价探针 unit `pr20-before.service`，`User=nobody`） | `is_active=failed`；journal：`Failed to set up mount namespacing: /tmp/pr20-missing-data: No such file or directory` → `Main process exited, code=exited, status=226/NAMESPACE`（`namespace_error_count=1`） | README 新增 `install -d -o xiaoxiao -g xiaoxiao -m 750 …/data`；实际 `xiaoxiao.service` 在本场景 3 中 `active (running)`、`bad_events=0` |

说明：上表 systemd 行是**语义级探针**（把同一 `ReadWritePaths` 指令指向不存在目录），不是历史 `xiaoxiao.service` 原始故障日志；PR #19 验收报告中记录的 F-1 原始 226/NAMESPACE 观察未被覆写。修复前 Docker 行是真实按旧 README 的首次部署结果，`docker compose -p pr20-before down -v` 后已清理，未触碰 `pr20-sq` / `pr20-pg` 测试项目。
