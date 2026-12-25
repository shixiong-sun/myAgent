"""任务相关的数据结构（Pydantic 模型）。

这些模型同时承担三个职责：
    1. 约束 LLM 的输出（规划结果必须能解析成 ExecutionPlan）；
    2. 约束 API 的出入参；
    3. 序列化进 tasks.plan / task_steps 的 JSON 字段。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field, field_validator

from agent.schemas.enums import RiskLevel, StepStatus, TaskStatus


@dataclass
class SubtaskPlan:
    """规划器产出的一个子任务（尚未落库）。

    为什么用 dataclass 而不是 Pydantic：
    它只在 workflow/services 内部传递，不直接作为 API 出入参；
    落库时由 TaskService 负责把局部 ID（s1/s2）映射成全局 ID。
    """

    id: str
    title: str
    description: str
    capability: str
    depends_on: list[str] = field(default_factory=list)
    requires_approval: bool = False

    def to_dict(self) -> dict[str, Any]:
        """转成可 JSON 序列化的 dict（写进 LangGraph state / 事件负载）。"""
        return {
            "id": self.id,
            "title": self.title,
            "description": self.description,
            "capability": self.capability,
            "depends_on": list(self.depends_on),
            # 审批标记进入计划快照与 plan_hash，避免审批策略变更后指纹不一致。
            "requires_approval": self.requires_approval,
        }


@dataclass
class PlannedWork:
    """一次子任务规划的全部产物。

    working_directory 是模型从用户话里识别出的工作目录（已经过 allowed_roots
    校验）；None 表示没有明确目录，下游 Agent 沿用自己配置或默认根目录。
    """

    subtasks: list[SubtaskPlan]
    working_directory: str | None = None


class PlanStep(BaseModel):
    """方案里的一步 = 一次能力调用。

    capability 必须是执行器真实上报过的能力名，否则规划阶段就被否决
    （避免模型凭空发明一个 "restart.my.mac" 这种没人实现的能力）。
    """

    seq: int = Field(description="步骤序号，从 1 开始")
    title: str = Field(description="这一步做什么，给用户看的中文短句")
    capability: str = Field(description="要调用的能力名，如 system.info / disk.usage")
    parameters: dict[str, Any] = Field(default_factory=dict, description="能力参数")
    expected_output: str = Field(default="", description="预期能拿到什么，用于后续验证")
    risk: RiskLevel = Field(default=RiskLevel.LOW, description="这一步的风险等级")


class ExecutionPlan(BaseModel):
    """完整的执行方案。用户在 CLI 上看到的就是它。"""

    title: str = Field(description="方案标题，如「Mac 系统状态检查」")
    summary: str = Field(description="一句话说明要做什么")
    steps: list[PlanStep] = Field(default_factory=list, description="执行步骤")
    # 模型提议写入长期记忆的键值（用户批准后才落库；批准即视为确认，见 approvals.py）
    remember: dict[str, str] = Field(
        default_factory=dict, description="批准后要写入长期记忆的键值对"
    )
    estimated_seconds: int = Field(default=10, description="预计总耗时（秒）")
    risk: RiskLevel = Field(default=RiskLevel.LOW, description="整体风险")
    risk_notes: list[str] = Field(default_factory=list, description="风险说明，逐条列出")

    @field_validator("steps")
    @classmethod
    def _at_least_one_step(cls, v: list[PlanStep]) -> list[PlanStep]:
        """空方案没有意义，直接拒绝（否则会出现「方案已就绪但什么都没干」）。"""
        if not v:
            raise ValueError("执行方案至少要有一步")
        return v

    def resequence(self) -> ExecutionPlan:
        """重排 seq 为 1..N，防止模型给出重复或跳号的序号。"""
        for index, step in enumerate(self.steps, start=1):
            step.seq = index
        return self


class TaskCreateRequest(BaseModel):
    """POST /api/chat 的请求体。"""

    message: str = Field(description="用户原话")
    conversation_id: str | None = Field(default=None, description="续接已有会话；不传则新建")
    idempotency_key: str | None = Field(
        default=None, description="幂等键，重试提交时不会产生重复任务"
    )
    working_directory: str | None = Field(
        default=None,
        description="显式指定的工作目录（优先级最高；必须是允许目录内已存在的目录）",
    )
    attachments: list[str] = Field(
        default_factory=list,
        description="先调 /api/attachments 拿到 id 列表；云端会把这些文件的绝对路径写进提示词",
    )


class SubtaskBrief(BaseModel):
    """子任务摘要（chat 响应里给用户看的计划，不含执行细节）。"""

    id: str
    title: str
    capability: str
    depends_on: list[str] = Field(default_factory=list)
    requires_approval: bool = False


class ChatResponse(BaseModel):
    """POST /api/chat 的响应。

    三种情况：
        intent=chat          → 只有 reply，没有 task_id；
        intent=execute_task（local）  → 有 task_id + plan，自动批准并后台执行；
        intent=execute_task（agents） → 有 task_id + subtasks，自动批准并后台调度。
    """

    intent: str
    reply: str
    task_id: str | None = None
    status: str | None = None
    plan: ExecutionPlan | None = None
    subtasks: list[SubtaskBrief] = Field(default_factory=list)
    # 规划器识别出的工作目录；None 表示没有明确目录，由下游 Agent 自己决定
    working_directory: str | None = None


class StepRead(BaseModel):
    """步骤的对外表示。"""

    seq: int
    title: str
    capability: str
    parameters: dict[str, Any] = Field(default_factory=dict)
    status: str = StepStatus.PENDING.value
    exit_code: int | None = None
    output: str = ""
    error: str = ""
    duration_ms: int = 0


class TaskRead(BaseModel):
    """任务的完整对外表示（GET /api/tasks/{id} 用）。"""

    id: str
    title: str
    user_input: str
    intent: str
    status: str
    risk_level: str
    plan: ExecutionPlan | None = None
    plan_hash: str = ""
    device_id: str | None = None
    working_directory: str | None = None
    report: str = ""
    error: str = ""
    steps: list[StepRead] = Field(default_factory=list)
    created_at: datetime | None = None
    updated_at: datetime | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None

    @property
    def is_terminal(self) -> bool:
        """是否已到终态。"""
        return TaskStatus(self.status) in {TaskStatus.SUCCEEDED, TaskStatus.PARTIAL,
                                           TaskStatus.FAILED, TaskStatus.REJECTED,
                                           TaskStatus.CANCELLED}


class TaskSummary(BaseModel):
    """任务列表里的一行，字段少一点，列表才轻。"""

    id: str
    title: str
    status: str
    risk_level: str
    created_at: datetime | None = None


class ApprovalRequest(BaseModel):
    """审批请求体。comment 会原样存进 task_approvals，作为审计凭据。"""

    comment: str = Field(default="", description="审批意见（拒绝时建议写清原因）")
    plan_hash: str | None = Field(
        default=None,
        description="用户批准时看到的方案指纹。传了就强校验，防止批准的是旧方案",
    )


class ApprovalResult(BaseModel):
    """审批处理结果。"""

    task_id: str
    decision: str
    status: str
    message: str


class ExecutionResultPayload(BaseModel):
    """执行器回传的单步执行结果（也是落库 execution_evidence 的来源）。"""

    task_id: str
    seq: int = Field(description="第几步")
    ok: bool
    exit_code: int = 0
    stdout: str = ""
    stderr: str = ""
    duration_ms: int = 0
    evidence: list[dict[str, Any]] = Field(
        default_factory=list, description="证据条目：[{kind, content, sha256}]"
    )
