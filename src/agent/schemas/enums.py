"""全部枚举与状态机定义。

为什么把状态机放在这里而不是 scattered 在 service 里：
    状态转换规则是「协议」，谁能从什么状态走到什么状态必须是唯一真理来源。
    LLM 只能建议；真正的状态写入必须经过 ensure_transition() 校验。
"""

from __future__ import annotations

from enum import Enum


class TaskStatus(str, Enum):
    """任务生命周期。字符串值直接落库，别改已有值（改了旧数据就读不出来）。"""

    PENDING = "pending"                      # 刚创建，还没开始规划
    PLANNING = "planning"                    # 模型正在拆步骤
    AWAITING_APPROVAL = "awaiting_approval"  # 方案已生成，等用户点头
    APPROVED = "approved"                    # 用户已批准，等待下发
    REJECTED = "rejected"                    # 用户拒绝，终态
    RUNNING = "running"                      # 执行器正在跑
    CANCELLING = "cancelling"                # 正在请求停止，尚未确认远端进程树已结束
    AGGREGATING = "aggregating"              # 多 Agent 模式：子任务跑完，正在汇总
    VERIFYING = "verifying"                  # 执行完了，正在验证证据
    SUCCEEDED = "succeeded"                  # 全部步骤验证通过
    PARTIAL = "partial"                      # 部分步骤成功
    FAILED = "failed"                        # 失败
    CANCELLED = "cancelled"                  # 用户取消


# 允许的状态迁移：key 是当前状态，value 是可达状态集合。
# 没写在这张表里的迁移一律非法 —— 这是防止「模型直接把任务标成成功」的护栏。
ALLOWED_TRANSITIONS: dict[TaskStatus, set[TaskStatus]] = {
    TaskStatus.PENDING: {TaskStatus.PLANNING, TaskStatus.CANCELLING, TaskStatus.CANCELLED, TaskStatus.FAILED},
    TaskStatus.PLANNING: {
        TaskStatus.AWAITING_APPROVAL,  # 兼容历史手动审批任务
        TaskStatus.APPROVED,           # 新任务自动批准
        TaskStatus.FAILED,
        TaskStatus.CANCELLING,
        TaskStatus.CANCELLED,
    },
    TaskStatus.AWAITING_APPROVAL: {
        TaskStatus.APPROVED,
        TaskStatus.REJECTED,
        TaskStatus.AWAITING_APPROVAL,  # 用户要求改方案：原地重规划
        TaskStatus.CANCELLING,
        TaskStatus.CANCELLED,
    },
    TaskStatus.APPROVED: {TaskStatus.RUNNING, TaskStatus.CANCELLING, TaskStatus.FAILED, TaskStatus.CANCELLED},
    TaskStatus.RUNNING: {
        TaskStatus.AGGREGATING,
        TaskStatus.VERIFYING,
        TaskStatus.FAILED,
        TaskStatus.PARTIAL,
        TaskStatus.CANCELLING,
        TaskStatus.CANCELLED,
        # 服务重启 / 租约过期后的恢复：未完成子任务重置后重新入队。
        TaskStatus.APPROVED,
        # agents 模式：某个子任务需要单独审批时，父任务暂停等用户点头
        TaskStatus.AWAITING_APPROVAL,
    },
    TaskStatus.AGGREGATING: {
        TaskStatus.SUCCEEDED,
        TaskStatus.PARTIAL,
        TaskStatus.FAILED,
        TaskStatus.CANCELLING,
        TaskStatus.CANCELLED,
        # 汇总阶段进程中断后，保留已完成子任务并重新调度汇总。
        TaskStatus.APPROVED,
    },
    TaskStatus.VERIFYING: {TaskStatus.SUCCEEDED, TaskStatus.PARTIAL, TaskStatus.CANCELLING, TaskStatus.FAILED},
    TaskStatus.CANCELLING: {TaskStatus.CANCELLED, TaskStatus.FAILED},
    # 以下都是终态，不允许再迁移
    TaskStatus.SUCCEEDED: set(),
    TaskStatus.PARTIAL: set(),
    TaskStatus.FAILED: set(),
    TaskStatus.REJECTED: set(),
    TaskStatus.CANCELLED: set(),
}

TERMINAL_STATUSES: set[TaskStatus] = {
    TaskStatus.SUCCEEDED,
    TaskStatus.PARTIAL,
    TaskStatus.FAILED,
    TaskStatus.REJECTED,
    TaskStatus.CANCELLED,
}

# 「恢复重入」专用迁移：仅任务恢复轮询器（进程中断后的重新入队）可以走。
# 普通业务代码仍受 ALLOWED_TRANSITIONS 约束，不能从 running/aggregating 回到 approved。
# 单独列出来而不是直接塞进 ALLOWED_TRANSITIONS，是为了让「谁能重入」这件事显式可见：
# 一旦有人滥用，差异会出现在这里，而不是悄悄放宽了主状态机的护栏。
TASK_REENTRY_TRANSITIONS: set[tuple[TaskStatus, TaskStatus]] = {
    (TaskStatus.RUNNING, TaskStatus.APPROVED),
    (TaskStatus.AGGREGATING, TaskStatus.APPROVED),
    # 手动重跑（POST /api/tasks/{id}/retry）：失败/部分完成/被取消的任务可重新入队。
    # 只由该接口显式调用，普通业务代码仍不能从终态迁出。
    (TaskStatus.FAILED, TaskStatus.APPROVED),
    (TaskStatus.PARTIAL, TaskStatus.APPROVED),
    (TaskStatus.CANCELLED, TaskStatus.APPROVED),
}

# 用户可能看到「正在处理」的状态集合（CLI 用来决定是否继续轮询）
IN_PROGRESS_STATUSES: set[TaskStatus] = {
    TaskStatus.PENDING,
    TaskStatus.PLANNING,
    TaskStatus.AWAITING_APPROVAL,
    TaskStatus.APPROVED,
    TaskStatus.RUNNING,
    TaskStatus.CANCELLING,
    TaskStatus.AGGREGATING,
    TaskStatus.VERIFYING,
}


class StateTransitionError(RuntimeError):
    """非法状态迁移。"""


def ensure_transition(old: TaskStatus | str, new: TaskStatus | str) -> None:
    """校验一次状态迁移是否合法，非法直接抛异常。

    Args:
        old: 当前状态（字符串或枚举都可以，从数据库读出来的是字符串）。
        new: 目标状态。

    Raises:
        StateTransitionError: 迁移不在 ALLOWED_TRANSITIONS 里。
    """
    old_s = TaskStatus(old)
    new_s = TaskStatus(new)
    if (old_s, new_s) in TASK_REENTRY_TRANSITIONS:
        # 恢复重入（进程中断后重新入队），已在本模块显式登记
        return
    allowed = ALLOWED_TRANSITIONS[old_s]
    if new_s not in allowed:
        allowed_text = "、".join(sorted(s.value for s in allowed)) or "无（终态）"
        raise StateTransitionError(f"非法状态迁移：{old_s.value} → {new_s.value}（允许：{allowed_text}）")


class SubtaskStatus(str, Enum):
    """子任务生命周期（agents 模式）。

    与 TaskStatus 分开：父任务在汇总，子任务可能已完成/已失败/正卡在审批，
    用同一套状态会把两件事混在一起。
    """

    PENDING = "pending"        # 刚拆出来，依赖还没满足
    READY = "ready"            # 依赖已满足，等调度器挑 Agent
    ASSIGNED = "assigned"      # 已选定 Agent，等待真正开跑
    RUNNING = "running"        # Agent 正在执行
    COMPLETED = "completed"    # 执行成功
    FAILED = "failed"          # 执行失败（含「无可用 Agent」）
    TIMEOUT = "timeout"        # 超时
    CANCELLED = "cancelled"    # 用户取消
    BLOCKED = "blocked"        # 依赖失败导致不可执行（终态）


# 子任务允许的状态迁移。没写进来的迁移一律非法。
SUBTASK_ALLOWED_TRANSITIONS: dict[SubtaskStatus, set[SubtaskStatus]] = {
    SubtaskStatus.PENDING: {
        SubtaskStatus.READY,
        SubtaskStatus.BLOCKED,
        SubtaskStatus.FAILED,
        SubtaskStatus.CANCELLED,
    },
    SubtaskStatus.READY: {
        SubtaskStatus.ASSIGNED,
        SubtaskStatus.BLOCKED,
        SubtaskStatus.FAILED,
        SubtaskStatus.CANCELLED,
    },
    SubtaskStatus.ASSIGNED: {
        SubtaskStatus.RUNNING,
        SubtaskStatus.FAILED,
        SubtaskStatus.CANCELLED,
    },
    SubtaskStatus.RUNNING: {
        SubtaskStatus.COMPLETED,
        SubtaskStatus.FAILED,
        SubtaskStatus.TIMEOUT,
        SubtaskStatus.CANCELLED,
    },
    # 依赖状态恢复后可重新进入 ready；审批本身不改变 BLOCKED
    SubtaskStatus.BLOCKED: {SubtaskStatus.READY, SubtaskStatus.CANCELLED},
    # 以下都是终态
    SubtaskStatus.COMPLETED: set(),
    SubtaskStatus.FAILED: set(),
    SubtaskStatus.TIMEOUT: set(),
    SubtaskStatus.CANCELLED: set(),
}

TERMINAL_SUBTASK_STATUSES: set[SubtaskStatus] = {
    SubtaskStatus.COMPLETED,
    SubtaskStatus.FAILED,
    SubtaskStatus.TIMEOUT,
    SubtaskStatus.CANCELLED,
    SubtaskStatus.BLOCKED,
}

# 「恢复重入」专用：进程中断后，遗留的 assigned/running 子任务没有真正在跑，
# 允许重置回 pending 由恢复轮询器重新调度。已完成（completed）不在其中 ——
# 已经成功的工作不重跑，避免重复副作用。
SUBTASK_REENTRY_TRANSITIONS: set[tuple[SubtaskStatus, SubtaskStatus]] = {
    (SubtaskStatus.ASSIGNED, SubtaskStatus.PENDING),
    (SubtaskStatus.READY, SubtaskStatus.PENDING),
    (SubtaskStatus.RUNNING, SubtaskStatus.PENDING),
    # 手动重跑（POST /api/tasks/{id}/retry）：失败/超时/被阻塞的子任务可拉回可执行。
    # completed 不在其中 —— 已经成功的工作不重跑。
    (SubtaskStatus.FAILED, SubtaskStatus.PENDING),
    (SubtaskStatus.TIMEOUT, SubtaskStatus.PENDING),
    (SubtaskStatus.BLOCKED, SubtaskStatus.PENDING),
}

def ensure_subtask_transition(old: SubtaskStatus | str, new: SubtaskStatus | str) -> None:
    """校验一次子任务状态迁移是否合法，非法直接抛异常。

    Args:
        old: 当前状态（数据库中存的是字符串）。
        new: 目标状态。

    Raises:
        StateTransitionError: 迁移不在 SUBTASK_ALLOWED_TRANSITIONS 里。
    """
    old_s = SubtaskStatus(old)
    new_s = SubtaskStatus(new)
    if (old_s, new_s) in SUBTASK_REENTRY_TRANSITIONS:
        # 恢复重入（进程中断后重新入队），由恢复轮询器显式使用
        return
    allowed = SUBTASK_ALLOWED_TRANSITIONS[old_s]
    if new_s not in allowed:
        allowed_text = "、".join(sorted(s.value for s in allowed)) or "无（终态）"
        raise StateTransitionError(
            f"非法子任务状态迁移：{old_s.value} → {new_s.value}（允许：{allowed_text}）"
        )


class AgentRunStatus(str, Enum):
    """某个 Agent 的一次运行（重试 = 新 run）。"""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"


class AgentStatus(str, Enum):
    """Agent 注册表里的可用状态。

    unknown：刚注册还没做过健康检查；busy：可达但已达并发上限。
    """

    ONLINE = "online"
    OFFLINE = "offline"
    BUSY = "busy"
    ERROR = "error"
    UNKNOWN = "unknown"


class SessionStatus(str, Enum):
    """Agent 会话生命周期（阶段 2）。"""

    ACTIVE = "active"            # 进行中，可继续追加上下文
    PAUSED = "paused"            # 暂停，等待恢复
    HANDED_OFF = "handed_off"    # 人工接管中
    ENDED = "ended"              # 正常结束（终态）
    INTERRUPTED = "interrupted"  # 被中断（终态）


SESSION_ALLOWED_TRANSITIONS: dict[SessionStatus, set[SessionStatus]] = {
    SessionStatus.ACTIVE: {
        SessionStatus.PAUSED,
        SessionStatus.HANDED_OFF,
        SessionStatus.ENDED,
        SessionStatus.INTERRUPTED,
    },
    SessionStatus.PAUSED: {
        SessionStatus.ACTIVE,
        SessionStatus.HANDED_OFF,
        SessionStatus.ENDED,
        SessionStatus.INTERRUPTED,
    },
    SessionStatus.HANDED_OFF: {
        SessionStatus.ACTIVE,
        SessionStatus.ENDED,
        SessionStatus.INTERRUPTED,
    },
    SessionStatus.ENDED: set(),
    SessionStatus.INTERRUPTED: set(),
}


def ensure_session_transition(old: SessionStatus | str, new: SessionStatus | str) -> None:
    """校验一次会话状态迁移是否合法，非法直接抛异常。"""
    old_s = SessionStatus(old)
    new_s = SessionStatus(new)
    allowed = SESSION_ALLOWED_TRANSITIONS[old_s]
    if new_s not in allowed:
        allowed_text = "、".join(sorted(s.value for s in allowed)) or "无（终态）"
        raise StateTransitionError(
            f"非法会话状态迁移：{old_s.value} → {new_s.value}（允许：{allowed_text}）"
        )


class Intent(str, Enum):
    """用户这句话想干什么。"""

    CHAT = "chat"                    # 闲聊 / 提问，不需要动手
    EXECUTE_TASK = "execute_task"    # 需要在 Mac 上执行操作
    QUERY_STATUS = "query_status"    # 查询已有任务进度
    UNKNOWN = "unknown"


class RiskLevel(str, Enum):
    """风险等级。high 的方案默认必须审批（V1 里所有方案都要审批）。"""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class ApprovalDecision(str, Enum):
    """用户审批结论。"""

    APPROVE = "approve"
    REJECT = "reject"


class StepStatus(str, Enum):
    """单个步骤的执行状态。"""

    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    SKIPPED = "skipped"


class MessageType(str, Enum):
    """云端 ↔ 执行器之间的 WebSocket 消息类型。

    命名规则：<名词>.<动作>，方便日志里一眼看出方向。
    """

    # 执行器 → 云端
    DEVICE_REGISTER = "device.register"        # 上线注册（必须带令牌）
    DEVICE_HEARTBEAT = "device.heartbeat"      # 心跳
    CAPABILITY_REPORT = "capability.report"    # 能力清单变更
    TASK_PROGRESS = "task.progress"            # 步骤进度
    TASK_LOG = "task.log"                      # 执行日志
    TASK_RESULT = "task.result"                # 步骤结果 + 证据
    TASK_ERROR = "task.error"                  # 执行器侧异常

    # 云端 → 执行器
    DEVICE_REGISTERED = "device.registered"    # 注册确认
    TASK_EXECUTE = "task.execute"              # 下发单步执行
    TASK_CANCEL = "task.cancel"                # 取消任务
    # 本机能力调用（agents 模式）：和 task.execute 的区别是「没有方案/审批指纹」——
    # 授权来自子任务状态机（只读能力免审批，写盘/命令类子任务需子任务级批准）。
    CAPABILITY_EXECUTE = "capability.execute"
    PING = "ping"
    PONG = "pong"

    # Agent Host 协议（B2）：云端 ↔ 远端执行器上的 Agent 运行
    AGENT_RUN = "agent.run"                    # 云端 → Host：拉起一次 Agent
    AGENT_CANCEL = "agent.cancel"              # 云端 → Host：取消运行
    AGENT_LOG_ACK = "agent.log_ack"            # 云端 → Host：原始日志已持久化
    AGENT_RESULT_ACK = "agent.result_ack"      # 云端 → Host：最终运行结果已持久化
    AGENT_STARTED = "agent.started"            # Host → 云端：已开始
    AGENT_HEARTBEAT = "agent.heartbeat"        # Host → 云端：单次 Agent 仍在运行
    AGENT_LOG = "agent.log"                    # Host → 云端：一行日志
    AGENT_PROGRESS = "agent.progress"          # Host → 云端：进度
    AGENT_COMPLETED = "agent.completed"        # Host → 云端：成功结束
    AGENT_FAILED = "agent.failed"              # Host → 云端：失败/超时/取消
    AGENT_CANCELLED = "agent.cancelled"        # Host → 云端：取消回执（进程是否真的停了）
