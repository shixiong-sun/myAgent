"""数据库表结构（SQLAlchemy 2.0 异步 ORM）。

设计原则（很重要，改表前先读一遍）：
    1. LangGraph 的 checkpointer 只负责「图执行到哪了」，不能替代业务表。
       授权、任务状态、执行证据必须落在下面这些表里，否则重启就丢。
    2. 所有「状态」字段都是字符串枚举，改状态只能走 services/task_service.py，
       LLM 不能直接写状态。
    3. 所有 JSON 字段用 sa.JSON：SQLite 存文本、PostgreSQL 存 jsonb，两边都能跑。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from agent.core.utils import utcnow


class Base(DeclarativeBase):
    """所有 ORM 模型的基类。"""


class User(Base):
    """用户表。V1 是单用户自用，先留一张表方便以后接手机 App 多端。"""

    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(64), default="owner")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Conversation(Base):
    """会话表：一次连续对话（可以包含多个任务）。"""

    __tablename__ = "conversations"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(64), ForeignKey("users.id"), index=True)
    title: Mapped[str] = mapped_column(String(200), default="新会话")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    messages: Mapped[list[Message]] = relationship(back_populates="conversation")


class Message(Base):
    """消息历史：用户说了什么、小小 回了什么，全存，方便回看与调试。"""

    __tablename__ = "messages"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("conversations.id"), index=True
    )
    role: Mapped[str] = mapped_column(String(16))  # user / assistant / system
    content: Mapped[str] = mapped_column(Text)
    # 附加信息：比如 {「task_id」: ...}、模型的 token 用量等
    meta: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    conversation: Mapped[Conversation] = relationship(back_populates="messages")


class Task(Base):
    """任务主体。一个用户请求 = 一个 Task，它的生命周期由状态机控制。"""

    __tablename__ = "tasks"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("conversations.id"), index=True
    )
    user_id: Mapped[str] = mapped_column(String(64), index=True)

    # 用户原话，保留原样，方便回溯「我到底让它干了啥」
    user_input: Mapped[str] = mapped_column(Text)
    title: Mapped[str] = mapped_column(String(200), default="未命名任务")
    intent: Mapped[str] = mapped_column(String(32), default="execute_task")

    # 状态机当前状态，取值见 schemas/enums.py:TaskStatus
    status: Mapped[str] = mapped_column(String(32), default="pending", index=True)
    risk_level: Mapped[str] = mapped_column(String(16), default="low")

    # 执行方案的完整快照（含步骤）。用快照而不是引用 task_steps，
    # 是为了审批时能证明「用户批准的就是这一版方案」。
    plan: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    # 方案指纹：审批记录里也存一份，两者不一致说明方案被改过 → 拒绝执行
    plan_hash: Mapped[str] = mapped_column(String(64), default="")

    device_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 规划器识别出的统一工作目录（绝对路径，已通过 allowed_roots 校验）。
    # None = 下游 Agent 沿用自己配置的 working_directory 或默认根目录。
    working_directory: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    # 幂等键：同一个键重复提交不会产生第二个任务
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True, unique=True)

    # ------------------------------------------------------ 多 Agent 调度
    # local = 旧执行器链路（task_steps）；agents = 新调度中心（subtasks + agent_runs）
    orchestrator_mode: Mapped[str] = mapped_column(String(16), default="agents")
    # 汇总后的结构化结论（失败清单、改动文件、耗时等）
    aggregate: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    # 汇总后的中文 Markdown 报告（最终给用户看的）
    result_summary: Mapped[str | None] = mapped_column(Text, nullable=True)

    # ------------------------------------------------------ 无人值守调度（阶段3/4）
    # 任务级租约：允许一个副本「拥有」某任务的调度权，多副本下不重复执行。
    # 主副本的恢复轮询器只接管租约过期（或为空）的任务。
    lease_owner: Mapped[str | None] = mapped_column(String(128), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # 任务级重试/费用预算：累计重试次数与已消耗的 run 数，用于终止无限重试。
    retry_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # 心跳：调度器每轮推进都刷新，恢复轮询器据此判断「有没有人还在推进」。
    heartbeat_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # 最终给用户的自然语言汇报
    report: Mapped[str] = mapped_column(Text, default="")
    error: Mapped[str] = mapped_column(Text, default="")

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    steps: Mapped[list[TaskStep]] = relationship(
        back_populates="task", order_by="TaskStep.seq", lazy="selectin"
    )


class TaskStep(Base):
    """任务步骤：方案里的每一步落一行，执行结果也写回这里。"""

    __tablename__ = "task_steps"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    task_id: Mapped[str] = mapped_column(String(64), ForeignKey("tasks.id"), index=True)
    seq: Mapped[int] = mapped_column(Integer)  # 第几步，从 1 开始
    title: Mapped[str] = mapped_column(String(200))
    # 能力名，如 system.info / disk.usage / git.status / shell.run
    capability: Mapped[str] = mapped_column(String(64))
    parameters: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)

    status: Mapped[str] = mapped_column(String(16), default="pending")
    exit_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    output: Mapped[str] = mapped_column(Text, default="")
    error: Mapped[str] = mapped_column(Text, default="")
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)

    # 幂等键：执行器重复收到同一个 execute 消息时据此去重
    idempotency_key: Mapped[str] = mapped_column(String(160), default="")

    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    task: Mapped[Task] = relationship(back_populates="steps")

    __table_args__ = (UniqueConstraint("task_id", "seq", name="uq_task_step_seq"),)


class TaskApproval(Base):
    """审批记录：这是权限的唯一凭据。

    关键点：LangGraph 的 interrupt 恢复状态 ≠ 用户授权。
    执行前必须查这张表里有没有「approve 且 plan_hash 与当前方案一致」的记录。
    """

    __tablename__ = "task_approvals"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    task_id: Mapped[str] = mapped_column(String(64), ForeignKey("tasks.id"), index=True)
    decision: Mapped[str] = mapped_column(String(16))  # approve / reject
    decided_by: Mapped[str] = mapped_column(String(64), default="owner")
    comment: Mapped[str] = mapped_column(Text, default="")
    # 审批时看到的方案指纹，执行前要拿它跟 tasks.plan_hash 比对
    plan_hash: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Device(Base):
    """已注册的本地执行器（Mac / Windows / Linux / 云服务器）。

    阶段 3 扩展了系统信息、Agent 列表、权限上限、工作区能力等字段：
    在线状态仍以 registry 内存表为准（进程重启连接必断），这里只存设备资料，
    供离线时查看与规划参考。所有新列都有默认值并可在迁移里回滚。
    """

    __tablename__ = "devices"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(100), default="mac")
    hostname: Mapped[str] = mapped_column(String(100), default="")
    platform: Mapped[str] = mapped_column(String(100), default="")
    status: Mapped[str] = mapped_column(String(16), default="offline")  # online / offline
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # 阶段 3：系统详情（CPU / 内存 / 架构 / 版本），设备上报时写入
    system_info: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    # 阶段 3：这台机器能拉起的 Agent ID 列表（来自 config/agents.local.yaml）
    agent_ids: Mapped[list[str]] = mapped_column(JSON, default=list)
    # 阶段 3：权限上限（{"writes": bool, "bash": bool}），云端派活前要取交
    permission_ceiling: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    # 阶段 3：是否支持工作区隔离（git worktree）
    supports_workspaces: Mapped[bool] = mapped_column(Boolean, default=False)
    # 阶段 3：当前运行的 AgentRun ID 列表（断线恢复用，落库快照）
    active_runs: Mapped[list[str]] = mapped_column(JSON, default=list)


class DeviceCapability(Base):
    """设备上报的能力清单。规划阶段要把这份清单塞进提示词，模型才知道能干啥。"""

    __tablename__ = "device_capabilities"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    device_id: Mapped[str] = mapped_column(String(64), ForeignKey("devices.id"), index=True)
    name: Mapped[str] = mapped_column(String(64))
    description: Mapped[str] = mapped_column(Text, default="")
    risk_level: Mapped[str] = mapped_column(String(16), default="low")
    parameters_schema: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)

    __table_args__ = (UniqueConstraint("device_id", "name", name="uq_device_capability"),)


class ExecutionLog(Base):
    """执行日志：每一步做了什么、什么时候、耗时多少。排障第一现场。"""

    __tablename__ = "execution_logs"

    id: Mapped[int] = mapped_column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True)
    task_id: Mapped[str] = mapped_column(String(64), index=True)
    step_seq: Mapped[int | None] = mapped_column(Integer, nullable=True)
    device_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 日志类型：log = 普通执行日志；agent_run = 一次 Agent 运行的审计记录
    kind: Mapped[str] = mapped_column(
        String(32), default="log", server_default="log"
    )
    level: Mapped[str] = mapped_column(String(16), default="info")
    message: Mapped[str] = mapped_column(Text)
    # 事件定位：用户看到的进度事件要能点回「哪个子任务、哪个 Agent」。
    # 旧行（普通日志）这两列为空。
    subtask_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    agent_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Agent 原始日志按 run_id 关联，支持在任务日志里定位某一次 Agent 尝试。
    run_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    # Host 离线补传使用稳定事件 ID 去重；同一条日志重复发送只保留一份。
    source_event_id: Mapped[str | None] = mapped_column(
        String(64), nullable=True, unique=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ExecutionEvidence(Base):
    """执行证据：命令输出、文件摘要等，用来「证明任务真的做完了」。

    没有证据就判定为「未验证成功」，这是 小小 与聊天机器人的分界线。
    """

    __tablename__ = "execution_evidence"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    task_id: Mapped[str] = mapped_column(String(64), index=True)
    step_seq: Mapped[int | None] = mapped_column(Integer, nullable=True)
    kind: Mapped[str] = mapped_column(String(32), default="stdout")  # stdout / file / hash
    content: Mapped[str] = mapped_column(Text, default="")
    sha256: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Memory(Base):
    """长期记忆：用户偏好、常用路径、项目上下文等（阶段 4：带来源与置信度）。

    source 记录「这条记忆从哪来」（conversation / task / explicit / system），
    confidence 是可信度（0-1，低置信度的不注入规划提示词），
    expires_at 支撑遗忘机制（到期的记忆可被 forget_expired 清理）。
    """

    __tablename__ = "memories"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(64), index=True)
    scope: Mapped[str] = mapped_column(String(32), default="global")
    key: Mapped[str] = mapped_column(String(128))
    value: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )
    # 阶段 4：来源 / 置信度 / 遗忘 / 最后确认时间
    source: Mapped[str] = mapped_column(String(32), default="explicit")
    confidence: Mapped[float] = mapped_column(default=1.0)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_confirmed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    __table_args__ = (UniqueConstraint("user_id", "scope", "key", name="uq_memory_key"),)


class Reminder(Base):
    """提醒：到点推送一条消息（"10 分钟后提醒我喝水"）。

    为什么单独一张表而不是塞进 memory：
        提醒有生命周期（pending → fired / cancelled）和到期时间，
        状态机与轮询都必须查得到，不能只是「一条文本」。
    """

    __tablename__ = "reminders"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(64), index=True)
    text: Mapped[str] = mapped_column(Text)
    # 到期时间（UTC aware）。轮询器只取 due_at <= now 且 status=pending 的行。
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    # pending / fired / cancelled
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    channel: Mapped[str] = mapped_column(String(16), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    fired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


# ======================================================================
# 多 Agent 调度中心（B1）：Agent 注册表 / 子任务 / 运行记录
# ======================================================================


class Agent(Base):
    """可被调度的 Agent 注册信息。

    这里只存「怎么找到它、能干什么、并发多少」，具体怎么启动由适配器负责。
    status 是最近一次健康检查的结论，不能拿来推断任务状态。
    """

    __tablename__ = "agents"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(100), default="")
    # cli / http / host
    adapter_type: Mapped[str] = mapped_column(String(16), default="cli")
    # 能力标签，取值见 agents/capability.py
    capabilities: Mapped[list[str]] = mapped_column(JSON, default=list)
    # 适配器配置：命令模板、endpoint、环境变量等
    config: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    status: Mapped[str] = mapped_column(String(16), default="unknown", index=True)
    max_concurrency: Mapped[int] = mapped_column(Integer, default=1)
    timeout_seconds: Mapped[int] = mapped_column(Integer, default=900)
    # 该 Agent 的权限上限（{"writes": bool, "bash": bool}）。
    # 子任务能力算出来的 allow_writes/allow_bash 必须与它取交：
    # 否则「能力降级到通用 Agent」会把写文件/跑命令的权限顺手扩出去。
    permission_ceiling: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    # 当前占用的并发名额（数据库级原子计数）。
    # 先查运行数再插记录会让两个任务同时抢同一个 max_concurrency=1 的 Agent；
    # 这里用条件 UPDATE 抢名额，重启时按 running run 重算。
    active_runs: Mapped[int] = mapped_column(Integer, default=0)
    last_health_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class Subtask(Base):
    """从 Task 拆出来的工作单元，带依赖、指派给某个 Agent。"""

    __tablename__ = "subtasks"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    task_id: Mapped[str] = mapped_column(String(64), ForeignKey("tasks.id"), index=True)
    seq: Mapped[int] = mapped_column(Integer)
    title: Mapped[str] = mapped_column(String(200), default="")
    description: Mapped[str] = mapped_column(Text, default="")
    capability: Mapped[str] = mapped_column(String(64), default="")
    # 依赖的子任务 ID 列表（DAG 的一条边）
    dependencies: Mapped[list[str]] = mapped_column(JSON, default=list)
    requires_approval: Mapped[bool] = mapped_column(Boolean, default=False)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    assigned_agent_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    result: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (UniqueConstraint("task_id", "seq", name="uq_subtask_seq"),)


class AgentRun(Base):
    """某个 Agent 实际跑的一次实例。重试生成新 run（attempt + 1）。"""

    __tablename__ = "agent_runs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    task_id: Mapped[str] = mapped_column(String(64), ForeignKey("tasks.id"), index=True)
    subtask_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("subtasks.id"), index=True
    )
    agent_id: Mapped[str] = mapped_column(String(64), ForeignKey("agents.id"), index=True)
    # 这次运行实际下发到的执行器设备（HostAdapter 下发时落库）。终态结果回传时
    # 云端用它校验来源设备；进程重启后 broker 内存丢失，也仍能判断结果是否来自被指派设备。
    device_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    external_run_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    attempt: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    exit_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    output: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 解析到的结构化信息：session_id、artifacts、side_effects 等
    meta: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    # 幂等键：同一 (subtask_id, attempt) 只能有一个 run 抢到执行权
    idempotency_key: Mapped[str | None] = mapped_column(
        String(160), nullable=True, unique=True
    )


class AgentResultReceipt(Base):
    """Agent 终态结果的云端持久化回执（Inbox）。

    为什么单独一张表而不是复用 execution_logs：
        终态结果是「业务状态迁移的唯一输入」，不是普通日志。它需要
        按稳定 result_id 去重、检测同一 run 的冲突终态、在云端重启后仍能
        重放给 AgentRun/Subtask 的业务收尾路径，还要能审计「是否已经回 ACK」。

    去重边界：
        - result_id 主键：同一 result_id 重复投递只保留一行（相同 payload 才算重复）；
        - run_id 唯一：一次 run 只允许一个终态结果，第二个不同 result_id 会被拒绝。
    """

    __tablename__ = "agent_result_receipts"

    result_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    run_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    task_id: Mapped[str] = mapped_column(String(64), default="", index=True)
    subtask_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    agent_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 收到该结果的执行器连接身份（注册时校验过令牌的设备 ID）
    device_id: Mapped[str] = mapped_column(String(64))
    # completed / failed；message_type 为 agent.completed / agent.failed
    status: Mapped[str] = mapped_column(String(16))
    message_type: Mapped[str] = mapped_column(String(32))
    # 已通过严格协议校验的完整 payload（含 result_id），恢复时用它还原 AgentResult
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    duplicate_count: Mapped[int] = mapped_column(Integer, default=0)
    last_duplicate_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    acked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # 业务收尾（AgentRun/Subtask 状态迁移）完成时间；为空 = 等待恢复对账
    reconciled_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    reconcile_error: Mapped[str | None] = mapped_column(Text, nullable=True)


class AgentRetryIntent(Base):
    """云端恢复出的可重试终态结果所对应的「重试意图」（Phase 3）。

    为什么必须单独落库而不是放在内存协程里：
        云端重启后恢复出的终态结果，即使按原规则判定「应当重试」，新 run 创建
        与 Agent 下发也可能在两次崩溃之间丢失。把决策（预算已扣、计划 attempt、
        原 Agent、退避窗口、是否允许换 Agent）先持久化，调度循环/恢复轮询器才能
        反复发现并继续执行，且不会重复扣预算或重复创建 run。

    去重边界：
        - ``result_id`` 唯一：一条终态回执最多产生一条重试意图（幂等重放不重复决策）；
        - 新 run 的唯一性仍由 ``agent_runs.idempotency_key``（subtask_id:attempt）仲裁。

    状态：pending（已决策，等待启动）→ launched（已建新 run 并下发，new_run_id）
    → done（重试链路已收尾）/ aborted（状态已变化或无法继续，不再重试）。
    """

    __tablename__ = "agent_retry_intents"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    task_id: Mapped[str] = mapped_column(String(64), index=True)
    subtask_id: Mapped[str] = mapped_column(String(64), index=True)
    result_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    source_run_id: Mapped[str] = mapped_column(String(64), index=True)
    previous_agent_id: Mapped[str] = mapped_column(String(64), default="")
    # 决策时计划的尝试序号（原 run attempt + 1）；建 run 时若已被占用则顺延
    attempt: Mapped[int] = mapped_column(Integer, default=1)
    reason: Mapped[str] = mapped_column(Text, default="")
    # 是否允许按原规则切换 Agent（无 artifacts 才允许）
    switchable: Mapped[bool] = mapped_column(Boolean, default=True)
    backoff_seconds: Mapped[float] = mapped_column(Float, default=0.0)
    not_before: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # 扣减任务级预算后剩余的重试次数（审计用；拿不到时为 None）
    budget_remaining: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    # 实际选中的重试 Agent、实际使用的 attempt 与新建的 run
    agent_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    served_capability: Mapped[str] = mapped_column(String(64), default="")
    switched: Mapped[bool] = mapped_column(Boolean, default=False)
    new_run_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )
    launched_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class InstanceLock(Base):
    """跨副本租约（选主）：同一时刻只允许一个实例跑进程内调度器与提醒轮询。

    为什么要有这张表：
        reminder_scheduler / health_scheduler / 启动对账都是「进程内协程」，
        部署两个副本时每个副本都会各跑一份 —— 同一条提醒会被推两次、
        同一个半路任务会被两个进程同时判定失败。租约把「谁是主」变成跨进程、
        跨机器的共同事实，而不是写在某个配置文件里的假设。

    expires_at 是唯一的裁判：
        抢主 = 条件 UPDATE ... WHERE expires_at <= now（rowcount=1 才算赢）；
        续约 = 条件 UPDATE ... WHERE holder = 我 AND expires_at > now。
        写这句话的时候不要改成「先 SELECT 再 UPDATE」，两个副本之间没有事务边界。

    fence 是每次易主 +1 的栅栏号：日志里带上它，才能分辨「我这条日志是
    第几任主写的」，排查滚动重启期间的状态错乱时很有用。

    注意：SQLite 读回来的 datetime 不带 tzinfo（库里统一存 UTC），
    所以「过期没有」一律交给 SQL 判断，别在 Python 里比 datetime。
    """

    __tablename__ = "instance_locks"

    # 锁名：一张表可以放多把互不相关的锁（现在只用 "xiaoxiao-main"）
    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    # 持有者标识，默认 hostname:pid（多副本时一眼能看出是哪台机器）
    holder: Mapped[str] = mapped_column(String(128))
    acquired_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    heartbeat_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # 租约到期时间：过期即可被抢占；索引给「谁过期了」的巡检用
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    fence: Mapped[int] = mapped_column(BigInteger, default=1)


# ======================================================================
# 阶段 2 · Agent Runtime：会话管理 / 工作区管理
# ======================================================================


class AgentSession(Base):
    """Agent 会话（阶段 2）：让 Agent 不再是一次性执行工具。

    一个 Session 绑定一个 Agent + 一个可选的 Task/Subtask，记录下游 CLI 的原生
    session_id（claude 的 session_id / codex 的 thread id），从而复用它们的恢复能力，
    不重复造轮子。status 走 SessionStatus 状态机；人工接管时 assigned_to 置 "human"。
    """

    __tablename__ = "agent_sessions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    agent_id: Mapped[str] = mapped_column(String(64), ForeignKey("agents.id"), index=True)
    task_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    subtask_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 下游 CLI 的原生会话 ID（claude session_id / codex thread id），用于 resume
    external_session_id: Mapped[str | None] = mapped_column(String(160), nullable=True)
    # active/paused/ended/interrupted/handed_off
    status: Mapped[str] = mapped_column(String(16), default="active", index=True)
    # 上下文快照：累积的 prompt、上游结果、工作目录等（DOM 序列化）
    context: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    # 人工接管标记（"human" 或 None）
    assigned_to: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class SessionEvent(Base):
    """会话事件历史（阶段 2）：每次状态迁移 / 上下文传递都留痕，可回溯。"""

    __tablename__ = "session_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("agent_sessions.id"), index=True
    )
    # created/context_added/paused/resumed/interrupted/handed_off/ended
    kind: Mapped[str] = mapped_column(String(32), index=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Workspace(Base):
    """统一工作区（阶段 2）：隔离工作目录，支持 Git Worktree。

    kind=project 指向固定项目目录；kind=worktree 是 git worktree add 出来的临时分支，
    任务结束由 release 回收。多 Agent 并行时各拿一个 worktree，避免同目录改文件冲突。
    """

    __tablename__ = "workspaces"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    task_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    subtask_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    agent_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # project | worktree
    kind: Mapped[str] = mapped_column(String(16), default="project")
    path: Mapped[str] = mapped_column(Text)
    # worktree 用：主仓库路径 + 分支名 + 基线 commit（回滚点）
    repo_root: Mapped[str | None] = mapped_column(Text, nullable=True)
    branch: Mapped[str | None] = mapped_column(String(128), nullable=True)
    baseline_commit: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # active | released
    status: Mapped[str] = mapped_column(String(16), default="active", index=True)
    # 执行环境记录（设备、Agent、Python 版本等）
    meta: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class WorkspaceChange(Base):
    """工作区文件变更追踪（阶段 2）：产物管理与改动审计。"""

    __tablename__ = "workspace_changes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    workspace_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("workspaces.id"), index=True
    )
    # 相对路径
    path: Mapped[str] = mapped_column(Text)
    # added/modified/deleted
    change_type: Mapped[str] = mapped_column(String(16), default="modified")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (UniqueConstraint("workspace_id", "path", name="uq_workspace_change_path"),)


# ======================================================================
# 阶段 5 · 主动自动化：周期任务 / 入站 Webhook / 失败重规划
# ======================================================================


class Automation(Base):
    """一条自动化规则（阶段 5）：定时或事件触发，动作是创建任务 / 通知。

    trigger_type=interval → interval_seconds 到期触发；
    trigger_type=webhook  → 收到 /api/webhooks/{name} 且验签通过时触发；
    action=create_task   → 用 action_prompt 发起一个新任务（走正常审批流）；
    action=notify        → 推一条通知。
    用户显式启用才生效（enabled 默认 False），高风险动作仍需审批。
    """

    __tablename__ = "automations"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(128), default="")
    # interval | webhook | failure
    trigger_type: Mapped[str] = mapped_column(String(16), default="interval", index=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    # interval 触发的周期秒数
    interval_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # webhook 触发的 HMAC 密钥（不写进日志；留空 = 不验签，仅本地测试用）
    webhook_secret: Mapped[str | None] = mapped_column(String(256), nullable=True)
    # 触发后干什么：create_task / notify
    action: Mapped[str] = mapped_column(String(16), default="notify")
    action_prompt: Mapped[str] = mapped_column(Text, default="")
    # 触发事件过滤（webhook 用）：如 "push,pull_request"，空 = 不过滤
    event_filter: Mapped[str] = mapped_column(String(256), default="")
    # 上次/下次触发时间（interval 调度用）
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    next_run_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class AutomationRun(Base):
    """一次自动化触发记录（阶段 5）：触发原因、动作结果、是否创建了任务。"""

    __tablename__ = "automation_runs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    automation_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("automations.id"), index=True
    )
    # interval / webhook / failure / manual
    trigger: Mapped[str] = mapped_column(String(16), default="manual")
    event: Mapped[str] = mapped_column(String(64), default="")
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    result: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_task_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

# ======================================================================
# 阶段 8 · 自我维护：体检提案（只读扫描的产物，等人工批准）
# ======================================================================


class MaintenancePlan(Base):
    """一条自我维护提案：体检发现 + 建议动作 + 报告 + 状态。

    状态：proposed（等你决定）→ approved（已建分支引用，等 Agent 动手）/
    rejected（驳回）。这里**不存代码改动**，只存提案与证据。
    """

    __tablename__ = "maintenance_plans"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    status: Mapped[str] = mapped_column(String(16), default="proposed", index=True)
    title: Mapped[str] = mapped_column(String(200), default="")
    # 建议的独立分支名（真正建分支要显式批准 + 开关打开）
    branch: Mapped[str] = mapped_column(String(120), default="")
    risk_level: Mapped[str] = mapped_column(String(16), default="low")
    # {"scan": {...}, "gates": {...}, "git": {...}, "approval": {...}}
    findings: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    # 建议动作清单与执行步骤
    plan: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    report: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )
