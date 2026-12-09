# myAgent 连续开发进度（无人值守）

> 本文件是运行中断后恢复的唯一入口。每次改动后更新「下一步」。
> 分支：`feat/control-plane-unattended-20261209`　起始基线：`main@046bcf0`
> 门禁：`uv run pytest -q && uv run ruff check . && uv run mypy --strict src/`

## 基线审查（2026-12-09）

- 项目规模：约 100 个源文件、40+ 测试文件，FastAPI + LangGraph + SQLAlchemy。
- 原 B1–B6（契约 `docs/orchestrator/ARCHITECTURE.md`）全部已实现并有测试。
- 基线测试：`368 passed, 1 failed, 3 skipped`（32s）。
  - 唯一失败 `test_process_list_real`：`[Errno 1] Operation not permitted: 'ps'`，沙箱禁止进程列举，**环境问题**，非代码缺陷。
- REALCHAIN 五个缺陷真实状态：
  - B1 Planner 能力误判：**未修**（`planner.py` 只有 general_task→窄能力单向归一，缺反向 demote）。
  - B2 假成功：**已修**（HEAD `046bcf0`，`result_service.suspicious_output_reason`）。
  - A1 stderr 撑爆 meta：**未修**（`cli.py` stderr 全量进 meta）。
  - A2 Codex 多段截断：**未修**（`codex.py::_last_paragraph` 丢前半段）。
  - B3 Claude 全局配置污染：**未修**（无 `--model`、无配置隔离）。

## 八阶段总览

| 阶段 | 目标 | 状态 |
|---|---|---|
| 1 | 调度内核与任务可靠性 | ✅ 已实现并通过测试（7934281） |
| 2 | Agent Runtime（Session / Workspace Manager） | ✅ 已实现并通过测试 |
| 3 | 多设备执行环境管理 | ✅ 已实现并通过测试 |
| 4 | 记忆系统 | ✅ 已实现并通过测试 |
| 5 | 主动自动化与事件驱动 | ✅ 已实现并通过测试 |
| 6 | 统一工具中心 | ✅ 已实现并通过测试 |
| 7 | 统一交互控制中心 | ✅ 已实现并通过测试 |
| 8 | 自我维护与自我迭代 | ✅ 已实现并通过测试 |
| 9 | 移动端 APP（控制中心） | ✅ 已实现并通过测试（App 侧 620 测试 + 7 条接口契约） |

> 当前状态：九阶段全部落地，`493 passed / 3 skipped / 1 failed`（唯一失败是沙箱禁 `ps` 的环境问题）。
> ruff 干净、mypy 0 error、Alembic 全新库升级 + 回滚 + 再升级均通过、真实 uvicorn 启动后接口实测通过。
> App：`flutter analyze lib` 0 error / 0 warning（23 条 info 全是既有 prefer_const），`flutter test` 620 passed。
> 六条端到端链路真实跑过：**25 PASS / 0 FAIL / 0 SKIP**（见下节）。
> 未合并到 `main`，等人工审核（用户规则第 1 条）。

## 阶段 1 · 调度内核（已提交 7934281）
- B1 Planner 反向降级：窄能力无文本证据 → 打回 general_task；提示词同步收紧。
- A1 stderr 独立上限 8KB 保留尾部 + `stderr_truncated/stderr_total_chars` 审计元数据。
- A2 Codex 输出保留完整 stdout，末段摘要进 `meta.conclusion`（`meta.result` 兼容保留）。
- B3 Claude 显式 `--model`、`CLAUDE_CONFIG_DIR` 隔离、模型回落判定失败并报错。
- 测试 +14；门禁 382 passed。

## 阶段 2 · Agent Runtime（已提交）
- 完成：agent_sessions/session_events/workspaces/workspace_changes 四表 + Alembic 迁移 `b2c3d4e5f6a7`；
  SessionManager（创建/上下文/暂停/恢复/中断/人工接管/历史，状态机校验）；
  WorkspaceManager（项目工作区 + 真实 git worktree 创建/回收 + git status 变更追踪）。
- API：`/api/sessions/*`（含 `/pause /resume /interrupt /end /handoff /takeback /context /history`）、
  `/api/workspaces/*`（含 `/worktree /release /track`），均带令牌鉴权。
- 测试：12 passed（9 单元 + 3 集成，worktree 用真实 git 命令）。
  - 修复：`list` 方法名遮蔽内置类型导致 mypy valid-type error → 改名 `list_sessions/list_workspaces`。
- 门禁：394 passed / 3 skipped / 1 failed（沙箱禁 ps，环境）；ruff 干净；mypy 0 error。

## 阶段 3 · 统一设备管理（已提交）
- Device 表扩展 5 列（system_info/agent_ids/permission_ceiling/supports_workspaces/active_runs），
  Alembic 迁移 `c3d4e5f6a7b8` + SQLite 兜底补列。
- DeviceManager：DB 资料 + 在线连接 + 能力 + Agent 列表 + 工作区 的统一视图；
  权限取交（设备 ceiling）；任务→设备追踪（经 Agent.config.device_id，避开 PG 专有 JSON 查询）。
- API：`GET /api/devices/{id}`、`GET /api/devices/{id}/tasks`。
- 测试 8 passed（4 单元 + 4 集成）。

## 阶段 4 · 记忆系统（已提交）
- memories 表扩展 source/confidence/expires_at/last_confirmed_at，迁移 `d4e5f6a7b8c9`。
- MemoryManager：带来源写入、敏感信息拒绝、置信度只升不降、recall 过滤过期、
  用户确认、遗忘单条/过期清理、项目记忆聚合、作用域列举。
- API：`POST /api/memories` 支持 source/confidence/ttl；新增 `/detail` `/scopes`
  `/confirm` `/forget-expired`。
- 测试 11 passed（6 单元 + 5 集成）。

## 阶段 5 · 主动自动化（已提交）
- automations / automation_runs 两表，迁移 `e5f6a7b8c9d0`。
- AutomationManager：规则 CRUD、HMAC-SHA256 验签（GitHub 同款）、事件过滤、
  周期到期、create_task 幂等触发、notify、失败重规划建议（`auto_execute` 恒 False）。
- AutomationScheduler：主副本轮询，接入 lifespan 租约。
- API：`/api/automations/*`、`/api/webhooks/{name}`（入站验签）、`/replan/{task_id}`。
- 测试 13 passed（6 单元 + 7 集成）。

## 阶段 6 · 统一工具中心（已提交）
- 新增 `agent.tools` 子包：ToolSpec / ToolContext / ToolResult / ToolRegistry。
- 内置工具：http_request（trust_env=False + 主机白名单）、shell_command（复用沙箱
  check_command，无 shell）、file_read / file_write（复用 resolve_path 沙箱）。
- 统一：注册、参数校验、写/命令权限、异常收敛、环形调用日志 + 外部回调钩子。
- API：`GET /api/tools`、`POST /api/tools/invoke`、`GET /api/tools/logs`。
- 测试 21 passed（18 单元：真实文件 IO / 真子进程 / 真本机 HTTP 服务 + 3 集成）。

## 阶段 7 · 统一交互控制中心（已提交）
- `GET /api/overview`：任务状态/待审批/Agent/设备/自动化/记忆/工具/事件一次快照。
- `GET /admin`：单文件自包含 Web 控制台（无构建无 npm），九个面板，审批/启停/
  触发/遗忘可操作，令牌存 localStorage。
- CLI：`xiaoxiao overview` 终端看同一份聚合口径。
- 设备在线口径统一取进程内连接，不用库里可能过期的 status。
- 测试 9 passed（6 单元 + 3 集成）。

## 阶段 8 · 自我维护（已提交 7dec3ac + 2e1bb9d）
- maintenance_plans 表 + 迁移 `f6a7b8c9d0e1`（只加表，可回滚）。
- 只读体检：规模/待办标记/大文件/git 快照；真实门禁子进程（ruff/mypy/pytest，
  无 shell、限时、尾部保留）；提案生成（动作清单 + 风险 + 步骤）；Markdown 报告。
- 安全边界：不改代码、不合并、不发布；建分支要 `MAINTENANCE_ALLOW_BRANCH` 显式打开，
  且只跑 `git branch`（不切工作区），分支名走白名单正则。
- 状态护栏：只有 proposed 能批准/驳回，终态不被静默改写。
- API：`/api/maintenance/scan`、`/gates`、`/plans`（POST/GET）、`/plans/{id}`、
  `approve`、`reject`；控制中心新增「自维护」面板。
- 真实运行暴露并修复的两个缺陷（2e1bb9d）：
  - 扫描把 `.worktrees/` 整套副本算进规模（1274 py / 26 万行 → 修正后 187 py / 3.9 万行）；
  - 门禁继承服务运行期配置（`ALLOWED_ROOTS`），同一仓库在服务里 3 failed、终端 1 failed；
    改为 `gate_env()` 剥离服务配置后与基线一致。
- 测试 13 passed（12 单元含真实 git 分支 + 1 集成）。

## 阶段 9 · 移动端 APP（控制中心）

技术栈决策：**沿用仓库既有 Flutter / Dart 实现，不改成 RN + Expo**。
依据：`apps/mobile` 已有 30 个 dart 文件、9 个页面、620 个测试全绿，且带附件/语音/TTS/
Markdown/推送；任务书里 RN 是「优先」而非强制，而「不推倒重写现有系统」是硬约束。
迁移到 RN 等于把已验证的东西推倒，收益是零。

本次新增（App 侧）：

| 页面 | 文件 | 数据来源 |
|---|---|---|
| 控制台（**新首页**） | `features/console_page.dart` | `/api/overview`，15 秒自动刷新 |
| 设备 | `features/devices_page.dart` | `/api/devices`、`/api/devices/{id}/tasks` |
| Session | `features/sessions_page.dart` | `/api/sessions*`（按状态只亮合法动作） |
| 审批中心 | `features/approvals_page.dart` | `/api/overview` → `/api/tasks/{id}/approve|reject` |
| 自动化 | `features/automations_page.dart` | `/api/automations*`（启停/触发/删除） |
| 工具 | `features/tools_page.dart` | `/api/tools`、`/api/tools/logs`（只读） |
| 自我维护 | `features/maintenance_page.dart` | `/api/maintenance/{scan,gates,plans}` |

- `core/api.dart` 新增 20 个管理面方法 + 路径常量（`overview/sessions/automations/tools/maintenance`）。
- 首页从「对话」改为「控制台」，对话与其余页面从控制台九宫格 / 抽屉进入
  —— 任务书明确要求「不要做成普通聊天软件」。
- `more_page` 工具网格 6 格 → 12 格；对话页抽屉新增「控制台」入口。
- 新增 `tests/integration_tests/test_mobile_console_contract.py`（7 条契约），
  锁住上面 7 个页面依赖的接口字段。
- 真实构建：`flutter build apk --release` → `app-release.apk` **54.6MB**（92 秒 Gradle）。
- 顺手修掉 `build.sh` 的一个实际坑：无参数 `flutter analyze` 遇到 info 级提示就返回非零，
  `set -e` 把整个构建掐掉（代码明明能编译）。改为 `--no-fatal-infos`，只让 error/warning 拦构建；
  并把 `test/gen_*_test.dart`（生成器产物）加进 `analysis_options.yaml` 的 exclude，
  否则 550 条生成用例的命名/const 提示会淹没真正告警。

顺带修掉两个真实缺陷：

1. **`POST /api/sessions/{id}/{action}` 状态机拒绝时返回 500**
   `StateTransitionError` 继承 `RuntimeError` 而非 `ValueError`，`sessions.py` 只 catch
   `ValueError` → 非法动作（例如终态后暂停）直接 500，客户端只看到 internal server error。
   改为 catch 后返回 409，并在契约测试里加断言（终态后 pause 必须 409）。
2. **App 会话页状态名对不上枚举**
   写成 `handoff`，而服务端 `SessionStatus` 是 `handed_off` → 人工接管中的会话永远不亮
   「收回」。已对齐 `active/paused/handed_off/ended/interrupted`。

## 六条端到端链路真实验证（2026-12-09 02:5x，非 Mock）

环境：真实 uvicorn（临时 SQLite、`API_TOKEN=e2e_token`）+ 真实 executor
（`--device-id e2e_mac`，注册 6 项能力）+ 真实模型 `deepseek-flash`。
脚本：`/tmp/e2e_verify.py`。**25 PASS / 0 FAIL / 0 SKIP**。

| 链路 | 结果（关键证据） |
|---|---|
| A 完整任务执行 | `intent=execute_task` → `awaiting_approval` → 子任务 `capability=disk_usage` → 批准 → **succeeded** → 报告 3432 字符 |
| B 会话恢复 | 建会话 → `paused` → `active` → 事件留痕 3 条 |
| C 记忆使用 | 写入 → 召回 2 条 → 作用域 `['global']` |
| D 主动自动化 | interval 规则 → 触发 `completed` → 真的建出任务 → 停用并删除 |
| E 自我维护 | 只读体检（scan+git）→ 提案 `maint_...` → 列表 → 驳回 |
| F 移动端控制面 | `/api/overview` 10 个键 → 任务 5 条 → 设备 1 台在线 → 工具 4 个 |

取证过程中的一条经验（写进脚本注释）：**新库播种的 Agent 全是 `offline`**，
而规划器只认非 offline/error 的 Agent —— 所以「部署完直接发任务」会得到
「当前没有可用的 Agent」。正确顺序是先起 executor 再跑健康检查。
这不是缺陷，但首次部署必须知道，否则会误判成坏了。

## 安卓实机验证（2026-12-09 23:4x，模拟器非 Mock）

环境：Apple Silicon（aarch64）+ emulator 37.3.10 + `system-images;android-34;google_apis;arm64-v8a`
+ AVD `myagent_verify`（Pixel 6）+ 真实 uvicorn（`0.0.0.0:8799`，令牌 `verify_token`）。

| 验证项 | 结果 |
|---|---|
| APK 安装 | `adb install -r app-release.apk` → **Success** |
| App 启动 | 冷启动进入 onboarding（未配置时）→ 写入配置后重启落在**控制台首页** |
| 连接真实后端 | `/api/overview` 真实数据：执行中 **0** / 待审批 **2** / 异常 **2** / 设备在线 **0/1**；任务分布 `awaiting_approval 2, succeeded 1, partial 1, failed 1` |
| 读真实状态 | 「等待你审批」列出 2 条真实任务（ID/创建时间与库中一致） |
| 做真实操作 | 审批页点「驳回」→ 后端 `task_ea25bee00e64480b` 实际变为 **rejected** |
| 九宫格入口 | 对话/任务/审批/Agent/设备/Session/自动化/工具/自维护 全部可达 |

两个踩坑记录：

1. **镜像架构必须匹配主机**：先装了 x86_64 镜像，emulator 直接
   `FATAL | Avd's CPU Architecture 'x86_64' is not supported by the QEMU2 emulator on aarch64 host`。
   本机是 Apple Silicon（别被 `flutter_tester` 是 darwin-x64 误导，那是 Rosetta 产物）。
   已卸载 x86_64 镜像（白占 4.2G）。
2. **`adb shell input text` 会把 `//` 压成一个 `/`**：`http://10.0.2.2:8799` 落进输入框变成
   `http:/10.0.2.2:8799`，App 再补协议就成了 `http://http:/10.0.2.2:8799`，报
   `Failed host lookup: 'http'`。绕法：`adb root` 后直接写
   `/data/data/com.xiaoxiao.app/shared_prefs/FlutterSharedPreferences.xml`
   （key 是 `flutter.server_base_url` / `flutter.api_token`），比在软键盘上折腾可靠得多。

## 真实环境验证（本次实际执行过，非推断）
- `alembic upgrade head` 全新 SQLite：12 个迁移全部依次成功。
- `alembic downgrade d4e5f6a7b8c9` 再 `upgrade head`：阶段 5/8 新表被干净删除后重建，
  阶段 3 设备扩展列保留 → 回滚可用、未破坏旧结构。
- 真实 uvicorn 启动（临时库、`API_TOKEN=boot_token`）：`/health` 200 且 leader=true；
  `/api/overview` 返回完整快照（4 Agent、4 工具）；`/admin` 200（28.7 KB 页面）。
- 真实自动化链路：建 interval 规则 → 手动触发 → `auto_run` completed 且真的创建了
  `task_9d12390be1f54ab0`（pending）。
- 真实 webhook 验签：无签名 401、正确 HMAC-SHA256 签名 accepted（run completed）。
- 真实 `/api/maintenance/gates`：ruff/mypy 通过，pytest 仅基线 `ps` 一项失败。

## 无人值守改造（2026-12-10，八阶段）

完整报告见 `docs/UNATTENDED_ORCHESTRATOR_FINAL_REPORT.md`。要点：

- **取消人工审批**：任务创建即自动批准并调度；Web/APP 审批页降级为只读「历史待批」。
- **持久化恢复**：新增 `services/task_reconciler.py`，主副本轮询 approved/僵尸 running 任务重新入队；
  tasks 加租约（`lease_owner`/`lease_expires_at`/`heartbeat_at`/`retry_count`），迁移 `b7c8d9e0f1a2`。
- **失败恢复**：指数退避 + 重试审计（`subtask_retry` 事件）+ 任务级重试预算 + 运行时长上限。
- **结果验证**：退出码非 0 判可疑；结构化结果新增独立 `verification` 段；取消态与部分完成分开。
- **手动重跑**：`POST /api/tasks/{id}/retry`；Web 任务表与 APP 详情页均有入口。
- **可观测性**：`LOG_FORMAT=json` 结构化日志 + `bind_context` 上下文；`/health.scheduler` 指标。
- **修掉真实缺陷**：并发建任务时 `ensure_user` 的 check-then-insert 竞态（同时发 3 个任务必现 500）。

门禁：`543 passed / 1 failed（沙箱禁 ps）/ 3 skipped`；ruff 干净；mypy 0 error；Flutter 596 passed。

## 未完成 / 需人工

- **`claude` / `codex` 真实付费调用仍未执行**：会消耗模型额度，无人值守期间按规则第 14 条
  不主动消耗。本次六链路用 `deepseek-flash`（真实模型）+ `mac_host`（确定性能力，零费用）
  验证，不依赖付费 CLI。
- **iOS 不在交付范围（用户 2026-12-09 22:50 明确：只做安卓）**：`apps/mobile` 只有
  `android/`，本机也没有 Xcode。这不是阻塞项，是范围决定 —— 不要再当未完成项统计。
  将来若要 iOS：装 Xcode → `flutter create --platforms=ios .` 生成原生工程即可，
  Dart 业务代码一行都不用重写（这也是当初选 Flutter 而非 RN 的另一个好处）。
- **APNs / FCM 真实推送 BLOCKED（凭据 + 方案差异）**：现有推送是
  「App 前台服务挂 `/api/events` SSE + 本地通知」，不依赖 APNs/FCM，因此也没有 token
  注册/解绑接口 —— 不是漏做，是方案不需要。若确实要改成 APNs/FCM，需要用户提供开发者
  凭据并明确同意，再补：客户端权限申请/取 token、`POST /api/push/tokens` 注册与解绑、
  服务端 token 与设备关联、通知偏好、失败重试与投递记录。**不得用模拟推送冒充真实推送。**
- **未合并到 `main`**：按规则第 1 条保留在 `feat/control-plane-unattended-20261209`，等人工审核。

## 恢复指引
0. **先跑迁移**：`alembic upgrade head`（无人值守改造新增 `b7c8d9e0f1a2`，缺列会起不来）。
1. `cd ~/myAgent && git branch --show-current` 确认在 `feat/control-plane-unattended-20261209`。
2. 跑门禁看当前红绿：`uv run pytest -q && uv run ruff check src/ tests/ migrations/ && uv run mypy --strict src/`。
3. App 门禁：`cd apps/mobile && flutter analyze lib && flutter test`。
4. 想复跑六链路：起服务（临时库）+ `python -m agent.executor --url ws://127.0.0.1:8799/ws/executor`
   + `POST /api/agents/mac_host/health` 让 agent 上线，再跑 `python /tmp/e2e_verify.py`。
   注意 WS 路径是 `/ws/executor`，云服务器前面才多一层 `/xiaoxiao`。
5. 若 `ps` 测试因沙箱失败，属环境限制，勿改测试断言。
