# PR #19 + PR #20 合并后集成验收报告（Hermes 独立验证）

- 验收方：Hermes（独立验证；**未修改任何被测文件 / 生产分支 / main；未合并 PR #19；未连接生产 ECS；未使用生产数据库、Token 或凭据**）
- 被测仓库：`shixiong-sun/myAgent`
- 生产分支：`fix/production-deployment-migration-readiness-20261223`
- 被测生产 HEAD：**`0c6e5a5fa7dfed141dc9a069fa249fc862ca7167`**（`Merge PR #20: fix deployment data directory permissions`，父提交 `ddd631b`（PR #19 原 HEAD）+ `8dd1526`（PR #20））
- 基线校验（测试前执行）：
  - `git rev-parse origin/fix/production-deployment-migration-readiness-20261223` → `0c6e5a5fa7dfed141dc9a069fa249fc862ca7167`（与任务指定一致）
  - `git show --no-patch --format="%P" 0c6e5a5` → `ddd631b 8dd1526`；`git merge-base --is-ancestor 8dd1526 0c6e5a5` → 真（**PR #20 已合入**）
  - `git rev-parse origin/main` → `dce76297ec15a963e943ee26598eb7d37e8e90ed`（与合并前相同，**main 未改变**；提交后再核一次，见第 9 节）
  - 工作目录：`~/myAgent` 当前分支 `fix/task-recovery-heartbeat-20261210`，不是生产分支；测试在独立 worktree `~/myAgent-pr19final`（分支 `test/pr19-post-pr20-integration-20261223`，起点 `0c6e5a5`）执行
  - 合并后变更范围 `git diff ddd631b 0c6e5a5 --stat` → 仅 `deploy/README.md` (+12/-1) 与 `docker-compose.yml` (+4 注释)，无运行时代码差异（即 PR #20 的文档改动）
- 测试分支：`test/pr19-post-pr20-integration-20261223`（独立 worktree `~/myAgent-pr19final`；本报告提交后的 SHA 见最终回复与 `git rev-parse HEAD`）
- 原始日志：`artifacts/pr19-post-pr20-integration/`（`docker_sqlite/`、`docker_pg/`、`systemd/`、`regression/`、`env.log`、`config/` 测试脚本；已随本报告提交到测试分支）
- 总结论：**A PASS / B PASS / C PASS / D PASS / E 结果已准确记录（F-2 仍存在）/ 无 BLOCKED / 无产品级未解释 FAIL → 建议 PR #19 进入下一步合并（最终合并不由本验证执行）**

---

## 1. 测试环境（全新隔离 Linux 环境）

| 项 | 实际值 |
|---|---|
| 宿主 | macOS 14.8.9 (23J631) / Apple M1 / 8 GB；宿主机无 Docker |
| 隔离环境 | **全新新建** Lima VM `pr19final`（`limactl create`，Ubuntu 24.04.5 LTS，`6.8.0-147-generic` aarch64，3 vCPU / 2.8 GiB / 25 GiB，未复用 PR #20 验证 VM） |
| Docker / Compose | **29.1.3**（`docker.io`，rootful）/ **2.40.3+ds1-0ubuntu1~24.04.1** |
| 镜像内 Python | **3.12.16**（`python:3.12-slim`） |
| PostgreSQL | **16.16**（`postgres:16-alpine`，容器 `pr19-final-postgres-db`） |
| 凭据 | 本轮**重新随机生成**：`API_TOKEN`、`DEVICE_TOKEN` 两个不同 128-bit hex，`POSTGRES_PASSWORD` 随机 hex；`DEEPSEEK_API_KEY=sk-test-not-a-real-key`（未调用真实模型；`NOTIFY_CHANNEL=log`） |
| Compose 隔离 | 独立 project `pr19-final-sqlite`（容器 `pr19-final-sqlite-api`，端口 `127.0.0.1:18885`）与 `pr19-final-postgres`（`pr19-final-postgres-api` / `pr19-final-postgres-db`，端口 `127.0.0.1:18886`，卷 `pr19-final-postgresdata`）；override 仅覆盖 container_name / ports / 卷名，未改 build 或运行语义 |
| 与文档的必要偏差（测试环境因素） | ① Docker Hub 直连失败 → VM 配 registry-mirrors（`docker.m.daocloud.io`、`docker.1ms.run`）；② `git clone git@github.com…` 需部署密钥 → 用**同一 commit `0c6e5a5` 的 `git archive`** 落盘到同一路径（内容一致）；③ 删除 Lima 自动注入 `/etc/environment` 的宿主代理变量（`192.168.5.2:7897`，干净服务器不存在）；④ systemd 小节中 `nano .env` 用 `tee` 写入测试值替代 |

`env.log` 记录了 VM/镜像/PG 版本；`config/` 保留全部执行脚本以便复核。

## 2. 场景 A：Docker + SQLite 全新部署 — **PASS**

全新目录 `~/val/sq_clean`（`data_dir_absent_before=yes`，无 data/、无 .env、无镜像残留），`.env` 中 `DATABASE_URL=` 为空 = 默认 SQLite。严格按 README 顺序执行：

| # | 步骤 / 命令 | 退出码 | 结果 |
|---|---|---|---|
| 1 | `mkdir -p data` | 0 | 创建成功 |
| 2 | `sudo chown 10001:10001 data` | 0 | `stat: owner=10001:10001 mode=750` |
| 3 | `sudo chmod 750 data` | 0 | `drwxr-x--- 2 10001 10001 data` |
| 4 | `docker compose -p pr19-final-sqlite -f docker-compose.yml -f compose-sq.override.yml build api` | **0** | 镜像 `xiaoxiao-cloud:1.0.0`（Id `sha256:cfad20b61494…`，712 MB arm64） |
| 5 | `docker compose … run --rm --no-deps api alembic upgrade head` | **0** | `migrations_applied=17`，最终 revision **`d0e1f2a3b4c5`** |
| 6 | `docker compose … up -d api` | **0** | `Status=running Running=true RestartCount=0 ExitCode=0` |
| 7 | `curl http://127.0.0.1:18885/health` | HTTP **200**（3 s） | `ok=true`、`checkpointer="sqlite:/app/data/langgraph_checkpoints.db"`、`leader=true`、`scheduler.available=true`（完整 JSON 见 `docker_sqlite/health.json`） |
| 8 | `docker exec pr19-final-sqlite-api id` | 0 | `uid=10001(xiaoxiao) gid=10001(xiaoxiao)`；`ConfigUser=xiaoxiao` |
| 9 | `docker exec … sh -c 'ls -ld /app/data; touch /app/data/.probe …'` | 0 | `drwxr-x--- 2 xiaoxiao xiaoxiao /app/data`、`WRITE_OK` |
| 10 | 镜像内 python 读宿主 `data/jarvis.db` | 0 | `alembic_version=('d0e1f2a3b4c5',)`、`tables=26`、`has_receipts=True` |
| 11 | SQLite Checkpointer | — | 日志 `规划图 checkpointer 就绪：sqlite:/app/data/langgraph_checkpoints.db`；宿主 `data/langgraph_checkpoints.db(+ -shm/-wal)` 已生成，属主 10001:10001 |
| 12 | 真实文件型组件 `IdempotencyStore`（容器内 UID 10001：创建→`put`→`get`→关闭后**重新打开**读） | **0** | `idempotency_supplement.log`：`path=/app/data/executor_idempotency.db exists=True size=4096`，`roundtrip={'ok': True, 'n': 42}`，`count=1`，`reopen_get={'ok': True, 'n': 42}` |
| 13 | 宿主 data 文件属主/权限 | — | `sudo ls -ln`：`executor_idempotency.db`(16384 B)、`jarvis.db`、`jarvis.db-wal/-shm`、`langgraph_checkpoints.db`、`…-wal/-shm` 全部 **10001:10001 644**；目录 `drwxr-x--- 10001:10001` |

失败/重试（测试脚本问题，非产品）：脚本第 12 步首次用 `docker exec … python -`（漏 `-i`，stdin 未接入 → 空脚本 exit 0 无输出），发现后以 `docker exec -i` 重跑成功，日志 `docker_sqlite/idempotency_supplement.log` 已保留。

## 3. 场景 B：Docker + PostgreSQL 全新部署 — **PASS**

全新目录 `~/val/pg_clean`（`data_dir_absent_before=yes`），`.env`：`DATABASE_URL=postgresql+asyncpg://xiaoxiao:***@db:5432/xiaoxiao`。项目 `pr19-final-postgres`，端口 18886。

| # | 步骤 / 命令 | 退出码 | 结果 |
|---|---|---|---|
| 1 | `mkdir -p data && sudo chown 10001:10001 data && sudo chmod 750 data` | 0 | `stat: owner=10001:10001 mode=750` |
| 2 | `docker compose --profile postgres up -d db` | **0** | `db_ready_after=1s`（`pg_isready -U xiaoxiao`） |
| 3 | `docker compose build api` | **0** | 复用同一镜像 `xiaoxiao-cloud:1.0.0` |
| 4 | `docker compose run --rm --no-deps api alembic upgrade head` | **0** | `migrations_applied=17`，`alembic_version=d0e1f2a3b4c5` |
| 5 | `docker compose up -d api` | **0** | `api Status=running Running=true RestartCount=0 OOM=false ExitCode=0` |
| 6 | `curl http://127.0.0.1:18886/health` | HTTP **200**（3 s） | `ok=true`、**`checkpointer="postgres"`**、`leader=true`、`scheduler.available=true` |
| 7 | `docker exec pr19-final-postgres-api id` | 0 | `uid=10001(xiaoxiao) gid=10001(xiaoxiao)` |
| 8 | `/app/data` 可写 | 0 | `drwxr-x--- xiaoxiao xiaoxiao /app/data`、`WRITE_OK`；宿主 `data` owner=10001:10001 mode=750 |
| 9 | **真实文件型组件 1**：`IdempotencyStore` 创建→写入→新实例重新打开读取 | **0** | `idempotency_exec_exit=0`：`path=/app/data/executor_idempotency.db exists=True size=4096`，`reopen_get={'ok': True, 'value': 'hello-file-component'}` |
| 10 | **真实文件型组件 2**：普通文件写读 `/app/data/pr19-write-read.txt` | 0 | `read_back: pr19-file-ok` |
| 11 | 宿主映射 | — | `sudo ls -ln data`：`executor_idempotency.db` 16384 B、`pr19-write-read.txt` 12 B，均 **10001:10001**（非 sudo `ls data` 报 Permission denied 属 750 预期保护） |
| 12 | PG Checkpointer | — | 日志 `规划图 checkpointer 就绪：postgres`；PG `pg_tables`：`checkpoint_blobs, checkpoint_migrations, checkpoint_writes, checkpoints`（四张表齐全） |
| 13 | Agent 注册 | — | 日志 `Agent 配置播种完成：4 个（来自 /app/config/agents.yaml）`；DB `agents`：`claude_code|host|t`、`codex|host|t`、`hermes|host|t`、`mac_host|executor|t`，`enabled=4` |

**PG 模式下专门验证了真实文件写入**（非仅 `touch`：`IdempotencyStore` 创建+重开读、普通文件写读均成功，宿主机属主 10001:10001），因此不存在“PG 健康但 /app/data 不可写”的假通过。

## 4. 场景 C：systemd 全新 Ubuntu 部署 — **PASS**（O-3 文档缺陷复现）

全新 VM（验证前 `id xiaoxiao` 无此用户、无 uv），按合并后 README 三、systemd 小节执行：

| # | 步骤 / 命令 | 退出码 | 结果 |
|---|---|---|---|
| 1 | `sudo useradd --system --create-home --shell /usr/sbin/nologin xiaoxiao` | 0 | 用户建立 |
| 2 | 项目目录落盘 `/home/xiaoxiao/myAgent`（同 commit 归档替代 git clone，见偏差②） | 0 | `copy_repo_exit=0` |
| 3 | `sudo install -d -o xiaoxiao -g xiaoxiao -m 750 /home/xiaoxiao/myAgent/data` | 0 | `drwxr-x--- xiaoxiao xiaoxiao …/data` |
| 4 | `curl -LsSf https://astral.sh/uv/install.sh \| sudo -u xiaoxiao sh` | 0 | `uv 0.14.0` |
| 5 | `cd /home/xiaoxiao/myAgent && sudo -u xiaoxiao …/uv sync --frozen --no-dev --extra postgres` | **0** | 安装含 psycopg/asyncpg/langgraph-checkpoint-postgres |
| 6 | `sudo -u xiaoxiao …/uv run alembic upgrade head`（同 shell，已 cd） | **0** | `migrations_applied=17`，`alembic_version=d0e1f2a3b4c5`（新库 `xiaoxiao_final`） |
| 7 | `sudo cp deploy/xiaoxiao.service /etc/systemd/system/`；`daemon-reload && enable --now xiaoxiao` | 0 | 见 8-11 |
| 8 | `systemctl is-active xiaoxiao` | — | **`active`**；MainPID 以 `xiaoxiao` 运行 uvicorn |
| 9 | `NRestarts` / `scheduled_restarts` | — | `NRestarts=0`、`scheduled_restarts=0`（`systemctl show` 输出：MainPID 12235 / ExecMainStatus 0 / NRestarts 0） |
| 10 | `journalctl -u xiaoxiao \| grep -cE "226/NAMESPACE\|Permission denied"` | — | **`bad_events=0`**（无 226/NAMESPACE、无 Permission denied） |
| 11 | `sudo systemd-analyze verify /etc/systemd/system/xiaoxiao.service` | **0** | 通过 |
| 12 | `curl 127.0.0.1:8765/health` | HTTP **200**（1 s） | `ok=true`、`checkpointer="postgres"`、`leader=true` |
| 13 | PG Checkpointer | — | 日志 `checkpointer 就绪：postgres`；PG 四表 `checkpoint_blobs, checkpoint_migrations, checkpoint_writes, checkpoints` |
| 14 | Agent 注册 | — | 日志 `Agent 配置播种完成：4 个（来自 /home/xiaoxiao/myAgent/config/agents.yaml）`；DB 4 个 Agent 全 enabled |
| 15 | 真实文件型组件（以 `xiaoxiao` 身份跑探针） | **0** | `path=/home/xiaoxiao/myAgent/data/executor_idempotency.db exists=True size=4096`，`reopen_get={'ok': True}`，`plain_read: systemd-ok`；文件属主 `xiaoxiao`（本 VM uid 997/gid 988），目录 `drwxr-x---` |
| 16 | `data/` 由 xiaoxiao 用户正常写入 | — | 上述探针 + uvicorn 均以 xiaoxiao 身份写入 `data/` |

### O-3 文档问题（已复现，记录为文档缺陷，未改生产分支）

README systemd 小节第 2 步 `cd /home/xiaoxiao/myAgent && …` 与第 3、4 步在同一代码块，后续命令隐含依赖该 shell 的当前目录：

| 执行方式 | 命令 | 实际结果 |
|---|---|---|
| 按 README 原样连续（同一 shell，已 `cd`） | `sudo -u xiaoxiao … uv run alembic upgrade head`；`cp .env.example …` | 成功：`alembic_exit=0`（17 条迁移）；`o3_same_shell_exit=0`，`alembic current` → `d0e1f2a3b4c5 (head)` |
| **新开 shell**（cwd=`/home/xiaoxiao`，未 cd）单独执行第 3 步 | `cp .env.example .env` | **失败** `cp: cannot stat '.env.example': No such file or directory`，`o3_new_shell_cp_exit=1`；原 `.env` sha256 未变（`e471b8cb…aaf` 前后一致，未被破坏） |
| **新开 shell** 单独执行第 4 步 | `… uv run alembic upgrade head` | **失败** `error: Failed to spawn: alembic  cause: No such file or directory`，`o3_new_shell_alembic_exit=2` |

结论：**O-3 文档缺陷仍存在**（影响“逐行开新终端复制命令”的人；按代码块连续执行不受影响）。建议 README 改为每步显式 `cd /home/xiaoxiao/myAgent` 或用 `sudo -u xiaoxiao sh -c 'cd /home/xiaoxiao/myAgent && …'`。**不阻塞本次部署路径验收**，未擅改生产分支。

失败/重试记录：`scenario_script_exit=1` 仅因脚本末尾 `grep -c "Scheduled restart job"` 匹配 0 返回 1，非产品/部署失败；本次场景 C **无其他重试**（首次执行即通过，未出现 PR #20 验证时的复制权限/代理问题，VM 为新建干净环境）。

## 5. 场景 D：PR #19 原有部署能力回归（全部本次重跑） — **PASS**

| # | 检查项 | 证据（本次执行） | 结果 |
|---|---|---|---|
| 1 | Docker 镜像构建 | 场景 A/B `compose build api` `build_exit=0`；`docker image inspect` → `Id=sha256:cfad20b614940eea7431b9cfc… Size=147501939 Arch=arm64` | PASS |
| 2 | `alembic.ini` 打包 | `docker run … test -e /app/alembic.ini` → `PRESENT /app/alembic.ini` | PASS |
| 3 | migrations 目录完整 | `PRESENT /app/migrations/env.py`、`PRESENT /app/migrations/versions`（`ls *.py \| wc -l` → `versions_count=17`，含 `d0e1f2a3b4c5_agent_retry_intents.py`） | PASS |
| 4 | `config/agents.yaml` 打包 | `PRESENT /app/config/agents.yaml` | PASS |
| 5 | 17 条迁移链完整 | `versions_count=17`；`docker run --entrypoint alembic … heads` → `d0e1f2a3b4c5 (head)` | PASS |
| 6 | 最新 revision `d0e1f2a3b4c5` | `heads` 输出 + A/B/C 的 `alembic_version` 均 `d0e1f2a3b4c5` | PASS |
| 7 | `psycopg` 可导入 | 镜像内 `psycopg 3.3.9` | PASS |
| 8 | `asyncpg` 可导入 | `asyncpg 0.32.0` | PASS |
| 9 | `AsyncPostgresSaver` 可导入 | `AsyncPostgresSaver AsyncPostgresSaver`；`image_checks_exit=0` | PASS |
| 10 | PostgreSQL 迁移成功 | 场景 B `migrate_exit=0`（17 条）+ 场景 C `alembic_exit=0`（17 条） | PASS |
| 11 | SQLite 迁移成功 | 场景 A `migrate_exit=0`（17 条，`tables=26`） | PASS |
| 12 | PostgreSQL Checkpointer 正常 | 场景 B/C 日志 `checkpointer 就绪：postgres` + PG 四张 checkpoint 表 | PASS |
| 13 | Agent 配置加载正常 | 场景 A/B/C 日志 `Agent 配置播种完成：4 个`；B/C DB `enabled=4` | PASS |
| 14 | 回滚文档未丢失 | `deploy/README.md` 第 92-94 行仍含「不要把 `alembic downgrade -1` 当成通用回滚按钮」「只回滚应用镜像」「恢复迁移前数据库备份」；`rollback_doc_grep_exit=0` | PASS |

## 6. 场景 E：F-2 风险复测 — **仍存在（已准确记录，不属本次部署 PR 修复范围）**

在独立全新 PG 库 `xiaoxiao_f2_final`（`DROP/CREATE DATABASE`），**不跑 Alembic**，直接用镜像 `docker run` 启动 API（相同 `.env` 变量，端口 18887，容器 `pr19-f2-api`）：

- 自动建表：`f2_tables=29`（`Base.metadata.create_all` 生成，含 checkpoint 表）
- `alembic_version` 是否存在：`f2_alembic_version_exists=f`（**不存在**）
- Agent 配置：`f2_agents=4`
- `/health`：**HTTP 200**（4 s），`ok=true`、`checkpointer=postgres`、`leader=true`、`scheduler.available=true`
- API 错误日志：`ERROR|Traceback` 行数 **0**（`f2_error_log_lines=0`）
- 结论：**F-2 仍然存在** —— 跳过迁移直启 API 会“看起来健康”（200 + checkpointer=postgres），但库由 `create_all` 建表且无 `alembic_version`，后续按 README 再跑 `alembic upgrade head` 可能失败/冲突。PR #19 通过文档强制“先迁移后启动”规避，未在运行时检测；本验证**未修复、未混入部署 PR**，建议后续版本在启动日志或 `/health` 暴露 `alembic_version` 缺失告警。证据：`regression/scenario.log`、`regression/f2_health.json`。

## 7. PASS / FAIL / BLOCKED / NOT RUN 汇总

| 项 | 结论 | 关键证据 |
|---|---|---|
| A Docker + SQLite 全新部署 | **PASS** | `docker_sqlite/scenario.log`、`migrate.log`、`build.log`、`health.json`、`idempotency_supplement.log` |
| B Docker + PostgreSQL 全新部署 | **PASS** | `docker_pg/scenario.log`、`migrate.log`、`build.log`、`health.json` |
| C systemd 全新 Ubuntu 部署 | **PASS** | `systemd/scenario.log`、`uv_install.log`、`uv_sync.log`、`alembic.log`、`health.json` |
| D PR #19 回归（14 项，全部本次重跑） | **PASS** | `regression/scenario.log` + A/B/C 日志 |
| E F-2 复测 | **仍存在（准确记录）** | `regression/scenario.log`、`regression/f2_health.json` |
| O-3 文档问题复现 | **仍存在（文档缺陷，不阻塞部署）** | `systemd/scenario.log` 中 O-3 区块 |
| 失败/重试（测试脚本自身问题） | 已记录：A 场景幂等探针漏 `-i` 已补跑；C 场景 `scenario_script_exit=1` 为 grep 计数 0 的假失败 | 见第 2、4 节 |
| 实际旧镜像回滚运行演练 | **NOT RUN** | 本次任务未要求；PR #19/#20 仅文档指引，未实际跑旧 tag 镜像回滚 |
| rootless Docker UID 映射实测 | **NOT RUN** | 本次为 rootful Docker 29.1.3；README 已写明注意事项，未实测 user-namespace 场景 |
| 生产 ECS / 生产数据库 / 真实模型 | **NOT RUN（按约束禁止）** | 全部使用隔离 VM + 随机测试凭据 + 本地 Compose project |
| BLOCKED | 无 | — |

## 8. 关键原始日志路径（`artifacts/pr19-post-pr20-integration/`）

- `env.log`：VM/OS/kernel/Docker/Compose/镜像 Python/PG 版本
- `docker_sqlite/{scenario,build,migrate,idempotency_supplement}.log` + `health.json`
- `docker_pg/{scenario,build,migrate}.log` + `health.json`
- `systemd/{scenario,uv_install,uv_sync,alembic}.log` + `health.json`（含 O-3 区块）
- `regression/scenario.log` + `f2_health.json`（D 回归 + E F-2）
- `config/*.sh`、`config/*.yml`：本轮实际执行脚本与 Compose override（`.env` 随机凭据文件未入库）

每条命令的退出码、输出、表数量、UID、属主/权限、健康 JSON、文件读写与重新打开读取结果都保留在上述日志中，可按命令复核。

## 9. 最终结论与合并建议

1. **A / B / C / D 全部 PASS；E 的 F-2 结果被准确记录（风险仍存在）；无 BLOCKED、无无法解释的产品级 FAIL；main 未改变（测试前 `dce7629`，测试后复核仍为 `dce7629`）**。
2. **建议 PR #19 进入下一步合并流程**（本验证**未合并** PR #19，最终合并由用户授权）。
3. 合并后仍建议跟进（均不阻塞）：
   - O-3：README systemd 小节后续步骤补显式 `cd /home/xiaoxiao/myAgent`（或 `sh -c 'cd … && …'`），否则新 shell 逐行执行会失败（已实测记录）。
   - F-2：跳过 Alembic 直启 API 会 `create_all` 建表且 `/health` 200、无 `alembic_version`；建议在 `/health`/启动日志暴露 `alembic_version` 缺失告警。
   - O-1（沿用 PR #20 建议）：`data/` 750+10001 后宿主普通用户无法查看/备份，README 可提示用 `sudo`。
