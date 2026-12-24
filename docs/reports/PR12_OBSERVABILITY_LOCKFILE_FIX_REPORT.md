# PR #12 observability lockfile 审查问题修复报告

- 仓库：https://github.com/shixiong-sun/myAgent
- PR：#12（生产分支 `feat/agent-log-offline-spool-20261221`，**未修改**）
- 工作分支：`fix/pr12-observability-lockfile-20261224`
- 起始 HEAD（= PR #12 当前 HEAD）：`5779f15c6529b528001ad2227f61e11cf7c5876e`
- 修复提交 SHA：`feb8dc945cbe51f7c09ce25972f2c5104e700444`（`fix(deps): lock observability optional dependencies`，仅 `uv.lock`）
- 报告 + 证据提交：本文件所在提交（其后）
- 时间：2026-12-24（Asia/Shanghai）
- 最终结论：**PASS**

## 一、修复前状态确认（`logs/00_preconditions.txt`、`logs/01_lock_check_before.txt`）

```
branch=fix/pr12-observability-lockfile-20261224
HEAD=5779f15c6529b528001ad2227f61e11cf7c5876e
PR12_head=5779f15c6529b528001ad2227f61e11cf7c5876e
main=dce76297ec15a963e943ee26598eb7d37e8e90ed
git status: (end)  # 工作区干净
uv 0.10.7 (Homebrew 2026-02-27)
uv.lock sha256(修复前)=954a078bcb7ddb7a27031e99e19f59b23ade42bb92f2df6410ba8f0587869ab7
```

- `uv lock --check`（修复前）：**exit 1**，`The lockfile at uv.lock needs to be updated, but --check was provided.`
- 修复前 `uv.lock`：`provides-extras = ["dev", "postgres"]`，无 `observability` extra 定义、无 `fastapi[opentelemetry]` 元数据。
- 未触碰 PR #12 生产分支、main、PR #16 / PR #22 分支；未合并任何 PR。

## 二、修改文件与 lockfile 变化

修改文件（修复提交）：**仅 `uv.lock`**（+38 / −21，59 变更行）。
工具：`uv lock --no-upgrade`（uv 0.10.7，lockfile `version = 1, revision = 3, requires-python = ">=3.10"`，解析包数 138 → 138，**无任何包版本变更**）。
完整 diff 见 `logs/uv_lock.diff`，修复前快照 `logs/uv.lock.before`。

lockfile 具体变化（全部为新增 extra 元数据与 marker 修正）：

1. `[package.optional-dependencies]` 新增：
   ```toml
   observability = [
       { name = "fastapi", version = "0.162.5", ..., extra = ["opentelemetry"], marker = "python_full_version < '3.11'" },
       { name = "fastapi", version = "0.165.0", ..., extra = ["opentelemetry"], marker = "python_full_version >= '3.11'" },
   ]
   ```
2. `[package.metadata] requires-dist` 新增：
   `{ name = "fastapi", extras = ["opentelemetry"], marker = "extra == 'observability'", specifier = ">=0.162.5" }`
3. `provides-extras = ["dev", "postgres", "observability"]`
4. `fastapi 0.162.5`（py<3.11 分支）与 `fastapi 0.165.0`（py>=3.11 分支）各自新增 `[package.optional-dependencies].opentelemetry`，指向 `opentelemetry-exporter-otlp-proto-http` + `opentelemetry-sdk`（分别带 py<3.11 / py>=3.11 marker）。
5. 10 个已存在的 OpenTelemetry 传递依赖（`googleapis-common-protos`、`opentelemetry-exporter-http-transport`、`-otlp-common`、`-otlp-proto-common`、`-otlp-proto-http`、`-proto`、`-sdk`、`-semantic-conventions` 等）去掉仅限 `python_full_version >= '3.11'` 的 marker，使 Python 3.10 分支也能解析到它们；**版本与哈希均未变化**。
6. 未手工拼接 TOML；无新增/删除包；无版本升级（`diff` 中无 `version =` 变化行）。

## 三、必须执行的验证（原始命令、退出码、结果）

日志目录：`artifacts/pr12-observability-lockfile-fix/logs/`

### A. 锁文件一致性

| 命令 | 退出码 | 结果 | 日志 |
|---|---|---|---|
| `uv lock --check`（修复前） | 1 | lockfile needs to be updated | `01_lock_check_before.txt` |
| `uv lock --no-upgrade` | 0 | `Resolved 138 packages in 114ms` | `02_lock_update.txt` |
| `uv lock --check`（修复后） | **0** | `Resolved 138 packages` / exit 0 | `03_lock_check_after.txt`、`15_final_summary.txt` |

### B/C. 冻结安装验证（干净环境，每个用例独立 venv，用 `UV_PROJECT_ENVIRONMENT` 指向全新目录；每次安装后校验 `uv.lock` sha256 未变化）

| 用例 | 命令 | 退出码 | 安装包数 | uv.lock 未变 | 结果 | 日志 |
|---|---|---|---|---|---|---|
| 默认 | `uv sync --frozen` | 0 | 113 | ✅ | PASS | `04_default.txt` |
| dev | `uv sync --frozen --extra dev` | 0 | 113 | ✅ | PASS | `04_dev.txt` |
| postgres | `uv sync --frozen --extra postgres` | 0 | 117 | ✅ | PASS | `04_postgres.txt` |
| observability | `uv sync --frozen --extra observability` | 0 | 113 | ✅ | PASS | `04_observability.txt` |
| Docker 层 1 等价 | `uv sync --frozen --no-dev --no-install-project` | 0 | 72 | ✅ | PASS | `04_docker_layer1.txt` |
| Docker 层 2 等价 | `uv sync --frozen --no-dev` | 0 | 72 | ✅ | PASS | `04_docker_layer2.txt` |

汇总：`04_frozen_install_matrix.txt`（6/6 exit 0，`lock_unchanged=true`）。
无外部数据库/服务依赖：`observability` 与默认/`dev` 安装仅装包，无需运行外部服务即可成功（postgres extra 同样安装成功；本次未启动 PG 运行应用，属 NOT RUN）。

- 默认依赖集合未变：用旧 lock（`git archive HEAD` 修复前项目）建默认 env 与新 lock 默认 env 包清单对比 → **IDENTICAL (113 packages)**（`06_old_lock_default_sync.txt`、`07_default_depset_compare.txt`）。
- 观察：`opentelemetry-*` 包在默认环境中原本已由依赖图引入（fastapi 0.165 核心依赖 `opentelemetry-api` 等，见 `07_default_depset_compare.txt`），因此 `--extra observability` 当前安装集合与默认一致；该 extra 的价值在于元数据契约与未来依赖完整性，非本次引入的问题。

### D. 元数据验证（`logs/05_metadata.txt`、`logs/10_observability_py310.txt`）

Python 3.12 的 observability env（`importlib.metadata`）：

```
Name: agent Version: 1.0.0
Provides-Extra: ['dev', 'postgres', 'observability']
Requires-Dist: fastapi[opentelemetry]>=0.162.5; extra == "observability"
installed: fastapi 0.165.0, opentelemetry-api 1.45.2, opentelemetry-sdk 1.45.2,
  opentelemetry-exporter-otlp-proto-http 1.45.1, opentelemetry-exporter-otlp-proto-common 1.45.1,
  opentelemetry-proto 1.45.1, opentelemetry-exporter-otlp-common 0.66b1,
  opentelemetry-exporter-http-transport 0.66b1, opentelemetry-exporter-prometheus 0.66b1,
  opentelemetry-semantic-conventions 0.66b2
import opentelemetry.sdk OK; import opentelemetry.exporter.otlp.proto.http.trace_exporter OK
```

### Python 版本矩阵

| Python | 命令 | 退出码 | 结果 | 日志 |
|---|---|---|---|---|
| 3.12.12 | `uv sync --frozen --extra observability` | 0 | fastapi 0.165.0, otel-sdk 1.45.2, otlp-http 1.45.1 | `04_observability.txt` |
| 3.11.15 | `uv sync --frozen --extra observability --python 3.11` | 0 | fastapi 0.165.0, otel-sdk 1.45.2 | `08_observability_py311.txt` |
| 3.10.19（经 `uv python install 3.10`） | `uv sync --frozen --extra observability --python 3.10.19` | 0 | **fastapi 0.162.5**（按 <3.11 marker）, otel-sdk 1.45.2, otlp-http 1.45.1；Provides-Extra 含 observability；import OK | `09_python310_install.txt`、`10_observability_py310.txt` |

### E. Docker 验证

- Dockerfile 使用的命令（静态检查，未修改 Dockerfile）：
  - `RUN uv sync --frozen --no-dev --no-install-project`（层 1）
  - `RUN uv sync --frozen --no-dev`（层 2）
  - **未启用** `--extra observability` → 不改变默认安装行为（保持原样）。
- 宿主机无 docker CLI；使用 Lima VM `myagent-p20`（docker 29.1.3）实际执行：
  - `docker build -t pr12-lockfile-verify:test <worktree>`：**exit 0**，`Successfully built 26ee1942940c`（`logs/13_docker_build.txt`；首次带 `--progress=plain` 因 legacy builder 不支持该参数 exit 125，原始日志保留在 `13a_docker_build_first_attempt.txt`）。
  - 容器内验证 frozen 锁可安装该 extra：
    `docker run --rm --user root -w /app pr12-lockfile-verify:test sh -c 'uv sync --frozen --extra observability --no-dev ...'` → **exit 0**，`sync_exit=0`，`extras ['dev','postgres','observability']`，`fastapi 0.165.0 / otel_sdk 1.45.2 / otlp_http 1.45.1`，模块导入成功（`logs/14_docker_observability_extra.txt`）。
- 验证范围：镜像为 linux/arm64（Lima VM aarch64）；linux/amd64 未实跑（NOT RUN）。

### F. 代码质量

| 命令 | 退出码 | 结果 | 日志 |
|---|---|---|---|
| `ruff check .` | 0 | `All checks passed!`（在修复后锁文件对应环境执行） | `11_ruff.txt` |
| `pytest tests/unit_tests -q` | 0 | **464 passed** | `12_unit_tests.txt` |

未修改任何业务代码、Dockerfile、测试或部署逻辑。

## 四、审查要求逐项结论

| # | 审查点 | 结论 |
|---|---|---|
| 1 | 是否引入无关依赖升级 | **否**：diff 无任何 `version =` 变更，138 包 → 138 包 |
| 2 | 是否改变默认安装依赖集合 | **否**：旧/新 lock 默认 env 包清单完全一致（113 == 113） |
| 3 | Python 3.10 / 3.11 / 3.12 兼容性 | **通过**：三个版本 `uv sync --frozen --extra observability` 均 exit 0；3.10 解析到 fastapi 0.162.5，3.11/3.12 解析到 0.165.0 |
| 4 | SQLite / PostgreSQL 两种安装模式 | **通过**：默认与 `--extra postgres` frozen sync 均 exit 0（PG 运行时未启动，NOT RUN） |
| 5 | 原有 Docker frozen 安装流程 | **未破坏**：Dockerfile 未改；`docker build` exit 0；层 1/层 2 命令等价本地与容器内验证通过 |
| 6 | 是否只增加必要 lockfile 内容 | **是**：仅 observability extra、fastapi[opentelemetry] 元数据、两版 fastapi 的 opentelemetry optional-deps、以及 10 个既有 otel 传递依赖的 marker 放宽 |

## 五、未执行项目（NOT RUN）与原因

| 项目 | 状态 | 原因 |
|---|---|---|
| `pytest tests/integration_tests -q` / `pytest tests -q` | NOT RUN | 本次仅修改 `uv.lock`（无业务代码/协议/配置变更），按范围只跑 ruff + 单元测试（464 passed）；未把未运行的全量测试计为 PASS |
| PostgreSQL 运行时应用验证 | NOT RUN | lockfile 变更不影响运行时；`--extra postgres` 仅做 frozen 安装验证（exit 0） |
| Docker 部署 / 生产镜像发布 | NOT RUN | 本次只验证锁文件与本地镜像构建，未部署、未推送镜像 |
| linux/amd64 平台安装 | NOT RUN | 本机 macOS arm64；容器为 linux/arm64；未在 amd64 上实跑（lockfile 平台 marker 由 uv 解析器生成并 `uv lock --check` 通过） |
| Windows 平台 | NOT RUN | 无环境 |

## 六、观察项（非本次修复引入、不影响结论）

- **O1**：`opentelemetry-*` 依赖在修复前默认环境中已存在（由 fastapi 核心依赖等传递引入），因此 `--extra observability` 目前安装集合与默认一致；修复的核心意义是元数据与锁文件契约完整，Docker `uv sync --frozen` 可保证一致解析。
- **O2**：`uv.lock` 的 `revision = 3` 与 `version = 1` 未变化（uv 0.10.7 生成），没有引入 lockfile 格式升级。

## 七、完整日志与证据索引（`artifacts/pr12-observability-lockfile-fix/`）

`logs/`（25 个文件）：

- `00_preconditions.txt`、`01_lock_check_before.txt`、`02_lock_update.txt`、`03_lock_check_after.txt`
- `04_default.txt`、`04_dev.txt`、`04_postgres.txt`、`04_observability.txt`、`04_docker_layer1.txt`、`04_docker_layer2.txt`、`04_frozen_install_matrix.txt`
- `05_metadata.txt`、`06_old_lock_default_sync.txt`、`07_default_depset_compare.txt`
- `08_observability_py311.txt`、`09_python310_install.txt`、`10_observability_py310.txt`
- `11_ruff.txt`、`12_unit_tests.txt`
- `13_docker_build.txt`、`13a_docker_build_first_attempt.txt`、`14_docker_observability_extra.txt`
- `15_final_summary.txt`
- `uv.lock.before`（修复前快照）、`uv_lock.diff`（完整 diff）

敏感信息：未涉及任何密钥/令牌/生产数据；日志仅包含本地路径与包名/版本。

## 八、提交与推送

- 修复提交：`feb8dc945cbe51f7c09ce25972f2c5104e700444` — `fix(deps): lock observability optional dependencies`（仅 `uv.lock`）
- 报告与证据：本文件 + `artifacts/pr12-observability-lockfile-fix/`，随后的 docs 提交推送到 `fix/pr12-observability-lockfile-20261224`
- 未修改 PR #12 生产分支（仍 `5779f15c`）、未修改 main（仍 `dce76297`）、未修改 PR #16 / PR #22 分支、未合并任何 PR。
