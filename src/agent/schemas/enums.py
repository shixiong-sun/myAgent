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
    VERIFYING = "verifying"                  # 执行完了，正在验证证据
    SUCCEEDED = "succeeded"                  # 全部步骤验证通过
    PARTIAL = "partial"                      # 部分步骤成功
    FAILED = "failed"                        # 失败
    CANCELLED = "cancelled"                  # 用户取消


# 允许的状态迁移：key 是当前状态，value 是可达状态集合。
# 没写在这张表里的迁移一律非法 —— 这是防止「模型直接把任务标成成功」的护栏。
ALLOWED_TRANSITIONS: dict[TaskStatus, set[TaskStatus]] = {
    TaskStatus.PENDING: {TaskStatus.PLANNING, TaskStatus.CANCELLED, TaskStatus.FAILED},
    TaskStatus.PLANNING: {TaskStatus.AWAITING_APPROVAL, TaskStatus.FAILED, TaskStatus.CANCELLED},
    TaskStatus.AWAITING_APPROVAL: {
        TaskStatus.APPROVED,
        TaskStatus.REJECTED,
        TaskStatus.AWAITING_APPROVAL,  # 用户要求改方案：原地重规划
        TaskStatus.CANCELLED,
    },
    TaskStatus.APPROVED: {TaskStatus.RUNNING, TaskStatus.FAILED, TaskStatus.CANCELLED},
    TaskStatus.RUNNING: {
        TaskStatus.VERIFYING,
        TaskStatus.FAILED,
        TaskStatus.PARTIAL,
        TaskStatus.CANCELLED,
    },
    TaskStatus.VERIFYING: {TaskStatus.SUCCEEDED, TaskStatus.PARTIAL, TaskStatus.FAILED},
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

# 用户可能看到「正在处理」的状态集合（CLI 用来决定是否继续轮询）
IN_PROGRESS_STATUSES: set[TaskStatus] = {
    TaskStatus.PENDING,
    TaskStatus.PLANNING,
    TaskStatus.AWAITING_APPROVAL,
    TaskStatus.APPROVED,
    TaskStatus.RUNNING,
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
    allowed = ALLOWED_TRANSITIONS[old_s]
    if new_s not in allowed:
        allowed_text = "、".join(sorted(s.value for s in allowed)) or "无（终态）"
        raise StateTransitionError(f"非法状态迁移：{old_s.value} → {new_s.value}（允许：{allowed_text}）")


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
    PING = "ping"
    PONG = "pong"
