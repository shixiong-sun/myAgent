"""全局配置：所有环境变量只在进程启动时读一次，其它模块一律通过 get_settings() 取用。

为什么要统一收口（而不是到处写 os.getenv）：
    1. 改一个变量不用 grep 全仓；
    2. 字段带类型和默认值，写错在启动时立刻报错，而不是跑到一半才崩；
    3. 测试里可以 Settings(deepseek_model="fake-model") 造一份假配置，不碰真 .env；
    4. lru_cache 保证全进程只有一个实例，.env 只解析一次。
"""

from __future__ import annotations

import logging
import os
import socket
from functools import lru_cache
from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)

# 本文件位置：<仓库根>/src/agent/config/settings.py
# parents[0]=config  parents[1]=agent  parents[2]=src  parents[3]=仓库根
PROJECT_ROOT = Path(__file__).resolve().parents[3]

# 开发期用过的默认令牌：生产环境必须换掉，否则等于没有鉴权
WEAK_TOKENS = {"scp_jarvis", "changeme", "test", "dev", "secret", "password", "123456"}


class Settings(BaseSettings):
    """小小 的全部可调参数。

    pydantic-settings 的命名规则：字段名大写后即为环境变量名。
    所以字段 deepseek_api_key 对应 .env 里的 DEEPSEEK_API_KEY，无需额外映射。
    """

    model_config = SettingsConfigDict(
        # 固定用仓库根目录的 .env，避免从别的目录启动时读不到
        env_file=str(PROJECT_ROOT / ".env"),
        env_file_encoding="utf-8",
        # .env 里有多少与我们无关的变量都不报错
        extra="ignore",
    )

    # ------------------------------------------------------------------ 模型
    # DeepSeek 走 OpenAI 兼容协议，所以直接用 langchain-openai 的 ChatOpenAI
    deepseek_api_key: SecretStr = SecretStr("")
    deepseek_base_url: str = "https://api.deepseek.com/v1"
    deepseek_model: str = "deepseek-flash"
    # 语音转文字（手机端按住说话）：阿里云 DashScope 的 qwen3-asr-flash。
    # 没配 key 时 /api/asr 返回 501，并如实告诉客户端「没配置」，不假装成功。
    dashscope_api_key: SecretStr = SecretStr("")
    asr_model: str = "qwen3-asr-flash"
    asr_base_url: str = "https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation"
    # 站内更新的安装包目录：把 xiaoxiao-<versionCode>.apk 丢进去即视为「发布」
    app_release_dir: str = "data/releases"

    # 附件（图片/文件）落盘目录，相对仓库根；单个文件上限 MB
    attachments_dir: str = "data/attachments"
    attachments_max_mb: int = 25

    # 普通闲聊时使用的系统提示词（任务规划用 workflow/prompts.py 里的专用模板）
    system_prompt: str = "你是一个简洁、准确的中文助手。"
    temperature: float = 0.7

    # ------------------------------------------------------------------ 服务
    # 运行环境：development（本机）/ production（云端，强制校验令牌与部署前提）。
    # 生产环境启动时会做硬校验，见 validate_for_production()。
    app_env: str = "development"
    host: str = "127.0.0.1"
    port: int = 8765
    # CLI / 手机端访问 HTTP API 时放在 X-API-Token 头里的令牌。
    # 留空 = 本地开发模式（不校验），生产必须配。
    api_token: SecretStr = SecretStr("")
    # 本地执行器（Mac 上的 xiaoxiao-executor）连接 WebSocket 时用的令牌。
    # 留空 = 不校验。
    device_token: SecretStr = SecretStr("")

    # ---------------------------------------------------------------- 数据库
    # 留空则用 <仓库根>/data/jarvis.db（SQLite，零部署）。
    # 要上 PostgreSQL 就填 postgresql+asyncpg://user:pass@host/db 并装 asyncpg。
    database_url: str = ""

    # ---------------------------------------------------------------- 执行器
    # 执行器要连的云端地址；留空则由 host/port 推导 ws://host:port/ws/executor
    executor_url: str = ""
    # 允许执行器读写的目录白名单，逗号分隔，留空则拒绝一切（fail-closed，见 allowed_root_list）
    allowed_roots: str = ""
    # 文件工具（tools/invoke 的 file_read / file_write）的可读可写区白名单，逗号分隔。
    # 与 allowed_roots 分开是因为语义不同：那边是「工作目录 / 仓库根」，这边是「能读的文件区」
    # （~/wiki、~/servers.md 这类不是仓库，却该读）。留空则复用 allowed_roots。
    tool_allowed_roots: str = ""
    # 内置 HTTP 工具允许访问的主机白名单；只能由服务端配置，不能由调用请求覆盖。
    tool_allowed_hosts: str = "localhost,127.0.0.1"
    # 工具 API 的权限上限；请求体中的 allow_writes / allow_bash 不具有授权效力。
    tool_allow_writes: bool = False
    tool_allow_bash: bool = False
    # 调度台 force release 的独立管理员令牌；不配置时强制释放一律禁用。
    dispatch_admin_token: SecretStr = SecretStr("")
    # 建树（POST /api/workspaces/worktree）专用的目录白名单，逗号分隔，留空则复用 allowed_roots。
    # 为什么要拆：allowed_roots 同时喂给执行器沙箱（云端任务在这台机上读写），
    # 想收紧建树面又不掐掉执行器，只能分成两个；不配时行为与拆分前完全一致。
    workspace_allowed_roots: str = ""
    # 允许通过 shell.run 执行的命令「首个词」白名单，逗号分隔
    shell_allowlist: str = ""
    # 单步执行的超时时间（秒），超时即判失败，防止卡死整个任务
    task_timeout_seconds: int = 120
    # 单步失败后的重试次数（只重试「超时 / 传输失败」，业务失败不重试）。
    # 重试会复用同一个幂等键，所以不会让同一步动手两次。
    step_max_retries: int = 1
    # 执行器幂等结果落盘的 SQLite 文件；留空 = <仓库根>/data/executor_idempotency.db
    executor_idempotency_db: str = ""
    # LangGraph 状态（checkpointer）落盘文件；留空 = <仓库根>/data/langgraph_checkpoints.db
    # 用 PostgreSQL 时忽略本项（状态写进同一个 PG 库）
    checkpoint_db: str = ""
    # 规划阶段最多允许几步，防止模型拆出 20 步把用户烦死
    max_plan_steps: int = 6
    # 规划提示词里最多注入几条长期记忆（太多会挤占上下文）
    memory_prompt_limit: int = 20
    # 闲聊时带多少条历史消息（同一次对话内连贯；0 = 不带）
    chat_history_limit: int = 10
    # 闲聊后是否自动提取「值得长期记住的事实」写入记忆库
    memory_auto_capture: bool = False

    # ------------------------------------------------------------ 多 Agent 调度
    # local = 旧执行器链路（task_steps）；agents = 调度中心（subtasks + agent_runs）
    orchestrator_mode: str = "agents"
    # 同时在跑的 Agent 子任务上限
    agent_max_parallel: int = 3
    # 规划阶段最多拆几个子任务，防止模型拆出几十条把系统压垮
    plan_max_subtasks: int = 8
    # 单个 Agent 运行的默认超时（秒），注册表里可按 Agent 覆盖
    agent_timeout_seconds: int = 900
    # 调度器给适配器的额外宽限（秒）：适配器自己负责超时终止，
    # 外层等这么久还没回来就强制取消，避免一个卡死的 Agent 拖住整轮调度
    run_timeout_grace_seconds: int = 30
    # 允许启动的可执行文件名白名单，逗号分隔
    agent_allowed_binaries: str = "claude,codex,hermes"
    # Claude Code 运行时模型（B3 配置隔离）：显式下发 --model，避免继承
    # 本机 ~/.claude 的全局配置导致「unrecognized_model 静默回落」。
    # 留空 = 不指定模型，此时会在 meta.model_warning 里明确记录风险。
    claude_model: str = ""
    # Claude Code 配置目录：设置为非空时通过 CLAUDE_CONFIG_DIR 注入子进程，
    # 隔离本机全局 ~/.claude。留空 = 不隔离（向后兼容本机需要 OAuth 登录的场景）。
    claude_config_dir: str = ""
    # Agent 健康巡检间隔（秒）；0 = 关闭自动巡检（仍可手动 POST /health）
    health_check_interval_seconds: int = 60
    # 自动化周期任务轮询间隔（秒）：扫描到期的 interval 规则并触发
    automation_poll_seconds: int = 30
    # ------------------------------------------------------------------ 自我维护（阶段 8）
    # 被体检的仓库根；留空 = 本仓库根目录
    maintenance_repo_path: str = ""
    # 是否允许自我维护提案真的建 git 分支（默认关闭：只给建议名，不碰 git）
    maintenance_allow_branch: bool = False
    # 单个门禁命令的超时（秒）
    maintenance_gate_timeout_seconds: int = 300
    # 门禁清单，分号分隔 "名字=命令"；留空 = ruff / mypy / pytest 三件套
    maintenance_gate_commands: str = ""
    # 进度事件（execution_logs 里的 SSE 事件）保留天数；0 = 不清理
    event_retention_days: int = 7
    # 自定义 HTTP Agent 允许访问的主机白名单，逗号分隔；
    # 留空 = 只允许本机（127.0.0.1 / localhost），防止 endpoint 被改成任意外网地址
    agent_allowed_hosts: str = ""
    # Agent 注册表初始配置文件（相对路径按仓库根目录解析）
    agent_config_path: str = "config/agents.yaml"
    # 本机（Mac 执行器）用的 Agent 配置文件：云端文件只描述「这个 Agent 在哪台机器上」，
    # 本机文件才写真正的 command。执行器启动时读它，云端永远读不到也不需要读。
    agent_config_local_path: str = "config/agents.local.yaml"
    # 下发 agent.cancel 后等 Host 回执的秒数；超时即认为「取消未确认」，禁止重试。
    cancel_ack_timeout_seconds: int = 15
    # Host 模式的看门狗余量（秒）：云端等 req.timeout + 这个值才判「Host 失联」。
    # 必须大于 0：Host 自己的超时才是权威（它手里有进程，能杀），
    # 云端只是在 Host 完全不响应时兜底，两边同时到点会让取消回执无处安放。
    host_timeout_slack_seconds: int = 10

    # ---------------------------------------------------------------- 跨会话检索
    # 闲聊时是否自动检索其他会话的历史片段并注入提示词
    retrieval_enabled: bool = True
    # 注入几条检索命中
    retrieval_limit: int = 3
    # 每次检索扫描最近多少条消息（数据量大时调大更准、更慢）
    retrieval_scan_limit: int = 2000

    # ---------------------------------------------------------------- 提醒与推送
    # 任务完成 / 到期提醒的推送方式：macos（本机通知）/ webhook / log（只写日志）
    notify_channel: str = "macos"
    # webhook 地址（POST JSON），可填 Telegram Bot API 的 sendMessage 地址
    notify_webhook_url: str = ""
    # 追加到 webhook JSON 里的固定字段，JSON 字符串，例如 {"chat_id": "123"}
    notify_webhook_extra: str = "{}"
    # 任务结束通知里「摘要 + 前 3 条要点」的最大字符数（报告太长时截断）
    notify_summary_chars: int = 400
    # 到期提醒的轮询间隔（秒）
    reminder_poll_seconds: int = 15

    # ---------------------------------------------------------------- 多副本选主
    # 进程内协程（提醒轮询 / 健康巡检 / 启动对账）在多副本部署下会各跑一份，
    # 所以需要一个跨进程的「谁是主」的事实。关掉 = 回到单副本假设（会重复派发）。
    instance_lock_enabled: bool = True
    # 当前 DeviceRegistry 是进程内存；选主不等于 WebSocket 消息路由，多副本暂不支持。
    api_replica_count: int = 1
    # 锁名：同一套数据库共用一把锁；多套环境共用一个库时用它隔开
    instance_lock_name: str = "xiaoxiao-main"
    # 实例标识；留空 = hostname:pid。容器里 pid 常是 1，建议显式配成主机名/Pod 名
    instance_id: str = ""
    # 租约时长（秒）：这么久没心跳就视为进程已死，可被别的副本抢占
    instance_lock_ttl_seconds: int = 90
    # 心跳间隔（秒）：必须明显小于 TTL，否则一次数据库抖动就会把主位让出去
    instance_heartbeat_seconds: int = 20

    # ------------------------------------------------------------------ 日志
    log_level: str = "INFO"

    # ================================================== 派生属性
    # （放在这里而不是写成字段，是为了让 .env 里能写人类友好的逗号串，
    #   而不是被迫写 JSON 数组）

    @property
    def data_dir(self) -> Path:
        """本地数据目录（SQLite 文件等）。"""
        return PROJECT_ROOT / "data"

    @property
    def db_url(self) -> str:
        """SQLAlchemy 异步连接串。"""
        if self.database_url:
            return self.database_url
        return f"sqlite+aiosqlite:///{self.data_dir / 'jarvis.db'}"

    @property
    def allowed_root_list(self) -> list[Path]:
        """允许操作目录白名单，已解析成绝对路径。

        **空配置 = 拒绝一切**（fail-closed）：安全边界不能把「忘记配置」翻译成
        「全部放行」。生产环境直接抛错叫醒部署方；开发环境返回空列表并告警，
        三个消费方（`agents/safety.py`、`executor/sandbox.py`、`workspace_manager`）
        会自然拒绝所有路径。
        """
        if not self.allowed_roots.strip():
            if self.is_production:
                raise RuntimeError(
                    "ALLOWED_ROOTS 未配置：生产环境必须显式给出允许目录（逗号分隔）。"
                    "留空原来等于全放行，现按 fail-closed 处理。"
                )
            logger.warning(
                "ALLOWED_ROOTS 未配置：开发环境按「拒绝一切」处理。"
                "要放开请在 .env 里写 ALLOWED_ROOTS=<逗号分隔的目录>。"
            )
            return []
        return [Path(p.strip()).expanduser().resolve() for p in self.allowed_roots.split(",") if p.strip()]

    @property
    def tool_allowed_root_list(self) -> list[Path]:
        """文件工具（`tools/invoke` 的读写）白名单；没配就复用 :attr:`allowed_root_list`。"""
        raw = self.tool_allowed_roots.strip()
        if not raw:
            return self.allowed_root_list
        return [Path(p.strip()).expanduser().resolve() for p in raw.split(",") if p.strip()]

    @property
    def tool_allowed_hosts_list(self) -> list[str]:
        """内置 HTTP 工具允许访问的主机（服务端配置）。"""
        return [
            host.strip().lower().rstrip(".")
            for host in self.tool_allowed_hosts.split(",")
            if host.strip()
        ]

    @property
    def workspace_allowed_root_list(self) -> list[Path]:
        """建树专用白名单；没配就复用 :attr:`allowed_root_list`（保持拆分前的行为）。"""
        raw = self.workspace_allowed_roots.strip()
        if not raw:
            return self.allowed_root_list
        return [Path(p.strip()).expanduser().resolve() for p in raw.split(",") if p.strip()]

    @property
    def shell_allowlist_list(self) -> list[str]:
        """shell.run 允许的命令白名单（只匹配第一个词）。

        默认只给「纯只读、无写副作用」的命令。
        注意：`python3` / `node` / `git clean` 这类能改系统的已经不在默认名单里，
        而且即使被写进 .env，也会被 sandbox.HARD_DENIED_FIRST_WORDS 拦下。
        """
        if not self.shell_allowlist.strip():
            return [
                "ls", "cat", "head", "tail", "wc", "find", "grep", "du", "df",
                "ps", "uptime", "date", "whoami", "uname", "sw_vers", "sysctl",
                "pwd", "stat", "cut", "echo", "true", "git",
            ]
        return [p.strip() for p in self.shell_allowlist.split(",") if p.strip()]

    @property
    def agent_allowed_binaries_list(self) -> list[str]:
        """可执行文件白名单（已去掉空白项）。"""
        return [p.strip() for p in self.agent_allowed_binaries.split(",") if p.strip()]

    @property
    def agent_allowed_hosts_list(self) -> list[str]:
        """HTTP Agent 允许访问的主机白名单（统一小写）。

        留空时只允许本机回环地址：HTTP Agent 通常就是本机起的服务，
        默认放开任意域名等于让配置错误直接变成 SSRF 出口。
        """
        if not self.agent_allowed_hosts.strip():
            return ["127.0.0.1", "localhost"]
        return [
            p.strip().lower()
            for p in self.agent_allowed_hosts.split(",")
            if p.strip()
        ]

    @property
    def agent_config_file(self) -> Path:
        """Agent 注册表配置文件；相对路径一律相对仓库根目录。"""
        path = Path(self.agent_config_path).expanduser()
        if path.is_absolute():
            return path
        return PROJECT_ROOT / path

    @property
    def agent_config_local_file(self) -> Path:
        """本机 Agent 配置文件（只有执行器侧需要）。

        云端部署时这个文件可以不存在：云端读不到也不需要读，
        真正的 command 只在 Mac 上生效，避免「云端以为自己在跑 claude」。
        """
        path = Path(self.agent_config_local_path).expanduser()
        if path.is_absolute():
            return path
        return PROJECT_ROOT / path

    @property
    def idempotency_db_path(self) -> Path:
        """执行器幂等结果落盘路径。"""
        if self.executor_idempotency_db.strip():
            return Path(self.executor_idempotency_db).expanduser()
        return self.data_dir / "executor_idempotency.db"

    @property
    def checkpoint_db_path(self) -> Path:
        """LangGraph checkpointer 落盘路径（PostgreSQL 部署时用不到）。

        优先级：CHECKPOINT_DB > 「跟业务库同目录」> data/。
        跟着业务库走是为了别把测试库的状态写进真实 data 目录。
        """
        if self.checkpoint_db.strip():
            return Path(self.checkpoint_db).expanduser()
        url = self.database_url.strip()
        if url.startswith("sqlite"):
            # sqlite+aiosqlite:///abs/path.db → /abs/path.db
            raw = url.split("///", 1)[-1]
            if raw:
                return Path(raw).expanduser().resolve().parent / "langgraph_checkpoints.db"
        return self.data_dir / "langgraph_checkpoints.db"

    @property
    def is_production(self) -> bool:
        """是否生产环境（只有 production 才做强制校验）。"""
        return self.app_env.strip().lower() in {"production", "prod"}

    def validate_for_production(self, enabled_agent_count: int | None = None) -> None:
        """生产环境启动前的硬校验：不满足就直接崩，而不是悄悄裸奔。

        为什么不能只靠文档：
            「部署文档要求配置令牌」只是提醒，人一忙就会漏；
            漏了的表现是接口对公网敞着但一切看起来正常 —— 最危险的那种失败。
            所以这里把「生产必须满足的前提」写成代码，启动即失败。

        Args:
            enabled_agent_count: 库里启用的 Agent 数量。None 表示「调用方还没连数据库」，
                跳过 agents 模式的这一条；启动流程在播种后必须带上真实数量再校验一次。
                （不能把 None 当 0：配置校验本身发生在建库之前。）

        Raises:
            RuntimeError: 任一条不满足；消息里直接给出怎么改。
        """
        if not self.is_production:
            return

        problems: list[str] = []
        api = self.api_token.get_secret_value().strip()
        device = self.device_token.get_secret_value().strip()
        dispatch_admin = self.dispatch_admin_token.get_secret_value().strip()

        if not api:
            problems.append("API_TOKEN 为空（生产必须配置，客户端用它访问 HTTP 接口）")
        elif len(api) < 16:
            problems.append(f"API_TOKEN 太短（{len(api)} 字符，生产至少 16）")
        if not device:
            problems.append("DEVICE_TOKEN 为空（生产必须配置，执行器用它连 WebSocket）")
        elif len(device) < 16:
            problems.append(f"DEVICE_TOKEN 太短（{len(device)} 字符，生产至少 16）")
        if self.api_replica_count != 1:
            problems.append(
                "当前版本的执行器 WebSocket 连接表是进程内存，INSTANCE_LOCK 只负责选主、不会跨副本路由；"
                "API_REPLICA_COUNT 必须为 1，水平扩容需先部署共享消息总线"
            )
        if dispatch_admin and len(dispatch_admin) < 32:
            problems.append("DISPATCH_ADMIN_TOKEN 太短（配置后至少 32 字符）")
        if dispatch_admin and dispatch_admin == api:
            problems.append("DISPATCH_ADMIN_TOKEN 必须与 API_TOKEN 不同")
        if api and device and api == device:
            problems.append("API_TOKEN 与 DEVICE_TOKEN 不能相同（泄漏一个等于泄漏两个）")
        if api in WEAK_TOKENS or device in WEAK_TOKENS:
            problems.append("令牌是开发默认值（如 scp_jarvis），生产必须换掉")
        if self.host not in {"127.0.0.1", "localhost", "0.0.0.0"}:
            problems.append(f"HOST={self.host} 不是本机/容器监听地址，通常应留 127.0.0.1（由 nginx 反代）")
        if self.notify_channel.strip().lower() == "macos":
            problems.append("NOTIFY_CHANNEL=macos 在云端没有图形界面，改成 webhook 或 log")
        if (
            self.orchestrator_mode.strip().lower() == "agents"
            and enabled_agent_count is not None
            and enabled_agent_count < 1
        ):
            problems.append(
                "ORCHESTRATOR_MODE=agents 但库里没有任何启用的 Agent，"
                "任务将无人可派。修复：编辑 config/agents.yaml 补充 Agent 后重启，"
                "或执行 xiaoxiao agents enable <id> 启用已有 Agent"
            )

        if problems:
            detail = "\n".join(f"  - {p}" for p in problems)
            raise RuntimeError(
                "生产环境配置校验未通过（APP_ENV=production），拒绝启动：\n" f"{detail}"
            )

    @property
    def api_base_url(self) -> str:
        """给 CLI 用的 HTTP 基地址。"""
        return f"http://{self.host}:{self.port}"

    @property
    def resolved_instance_id(self) -> str:
        """本实例的租约标识（INSTANCE_ID 留空时用 hostname:pid）。

        默认值足够区分同一台机器上的两个进程（pid 不同），
        跨机器部署时 hostname 不同，也能区分。
        """
        if self.instance_id.strip():
            return self.instance_id.strip()
        return f"{socket.gethostname()}:{os.getpid()}"

    @property
    def executor_ws_url(self) -> str:
        """给本地执行器用的 WebSocket 地址。"""
        if self.executor_url:
            return self.executor_url
        return f"ws://{self.host}:{self.port}/ws/executor"

    def ensure_dirs(self) -> None:
        """确保运行期需要的目录存在（SQLite 的父目录不存在会直接打不开库）。"""
        self.data_dir.mkdir(parents=True, exist_ok=True)


@lru_cache
def get_settings() -> Settings:
    """进程内单例。测试里需要换配置时用 get_settings.cache_clear() 后再调用。"""
    return Settings()
