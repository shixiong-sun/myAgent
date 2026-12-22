"""WebSocket 通信协议（云端 ↔ 本地执行器）。

设计要点：
    - 所有消息共用一个信封 WsEnvelope，日志和时间序问题好排查；
    - task.execute 里带 approval_id + plan_hash + idempotency_key：
        * approval_id 让执行器知道自己是在谁的授权下干活（审计）；
        * plan_hash 保证下发的东西和用户批准的一致；
        * idempotency_key 让重复投递不会被执行两次。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from agent.core.utils import new_id, utcnow
from agent.schemas.enums import MessageType


class WsEnvelope(BaseModel):
    """所有 WebSocket 消息的统一外壳。"""

    message_id: str = Field(default_factory=lambda: new_id("msg"))
    type: str = Field(description="消息类型，取值见 enums.MessageType")
    timestamp: datetime = Field(default_factory=utcnow)
    device_id: str | None = Field(default=None, description="设备 ID（注册后每条都带）")
    task_id: str | None = Field(default=None, description="关联任务 ID")
    payload: dict[str, Any] = Field(default_factory=dict, description="具体内容")

    @field_validator("type")
    @classmethod
    def _known_type(cls, v: str) -> str:
        """未知类型直接拒绝，避免协议悄悄漂移。"""
        known = {m.value for m in MessageType}
        if v not in known:
            raise ValueError(f"未知的 WebSocket 消息类型：{v}")
        return v

    def dump_json(self) -> dict[str, Any]:
        """转成可 json.dumps 的 dict（datetime 转 ISO 字符串）。"""
        return self.model_dump(mode="json")

    @classmethod
    def parse(cls, raw: dict[str, Any]) -> WsEnvelope:
        """从原始 dict 解析，解析失败抛 ValidationError 由调用方兜底。"""
        return cls.model_validate(raw)


class CapabilityInfo(BaseModel):
    """执行器上报的一项能力。"""

    name: str = Field(description="能力名，如 disk.usage")
    description: str = Field(default="", description="中文说明，会出现在规划提示词里")
    risk_level: str = Field(default="low", description="low / medium / high")
    parameters: dict[str, Any] = Field(
        default_factory=dict, description="参数说明：{参数名: 描述}"
    )


class DeviceRegisterPayload(BaseModel):
    """device.register 的 payload。"""

    device_id: str
    name: str = "mac"
    hostname: str = ""
    platform: str = ""
    token: str = Field(default="", description="设备令牌，与云端 DEVICE_TOKEN 比对")
    capabilities: list[CapabilityInfo] = Field(default_factory=list)
    # 本机 config/agents.local.yaml 里配了哪些 Agent（id 列表）。
    # 云端据此把 agent.run 只派给真能拉起它的机器；老执行器不传时按「都能接」兼容。
    agent_ids: list[str] = Field(default_factory=list)
    # 本机此刻还在跑的 run_id。云端重启后如果这些 run 已经收尾，
    # 会主动下发 agent.cancel 清掉孤儿进程，避免「云端认为失败、Mac 还在改文件」。
    active_runs: list[str] = Field(default_factory=list)
    # 本地终态 Outbox 观测快照；心跳持续刷新，云端 /health 展示积压与死信。
    result_outbox_stats: dict[str, Any] = Field(default_factory=dict)
    # 阶段 3：系统详情（CPU / 内存 / 架构等），可选，老执行器不传也兼容
    system_info: dict[str, Any] = Field(default_factory=dict)
    # 阶段 3：这台设备的权限上限，云端派活前取交
    permission_ceiling: dict[str, Any] = Field(default_factory=dict)
    # 阶段 3：是否支持 git worktree 工作区隔离
    supports_workspaces: bool = False


class DeviceRegisteredPayload(BaseModel):
    """device.registered 的 payload：云端下发的确认信息。"""

    device_id: str
    accepted: bool = True
    message: str = "已注册"
    server_time: datetime = Field(default_factory=utcnow)


class TaskExecutePayload(BaseModel):
    """task.execute 的 payload：云端下发「执行方案里的一步」。

    这三个字段都用 min_length 约束：缺审批 ID 或幂等键的下发消息一律不合法，
    这样即使调度器写错，也发不出一条没有授权的指令。
    """

    approval_id: str = Field(min_length=1, description="审批记录 ID，执行器的审计凭据")
    plan_hash: str = Field(min_length=1, description="方案指纹，校验下发内容与批准内容一致")
    idempotency_key: str = Field(min_length=1, description="幂等键：task_id:seq:plan_hash 前 16 位")
    seq: int = Field(description="第几步")
    capability: str = Field(description="要调用的能力")
    parameters: dict[str, Any] = Field(default_factory=dict, description="能力参数")
    timeout_seconds: int = Field(default=120, description="执行器侧超时")


class TaskProgressPayload(BaseModel):
    """task.progress 的 payload：执行器报告进度。"""

    seq: int
    message: str
    percent: int = Field(default=0, ge=0, le=100)


class TaskLogPayload(BaseModel):
    """task.log 的 payload：一行执行日志。"""

    seq: int | None = None
    level: Literal["debug", "info", "warning", "error"] = "info"
    message: str


class TaskResultPayload(BaseModel):
    """task.result 的 payload：单步执行结果（含证据）。"""

    seq: int
    ok: bool
    exit_code: int = 0
    stdout: str = ""
    stderr: str = ""
    duration_ms: int = 0
    evidence: list[dict[str, Any]] = Field(default_factory=list)


class TaskErrorPayload(BaseModel):
    """task.error 的 payload：执行器侧异常（能力不存在、沙箱拒绝等）。"""

    seq: int | None = None
    error: str
    fatal: bool = Field(default=False, description="True 表示整个任务不用继续了")


class TaskCancelPayload(BaseModel):
    """task.cancel 的 payload。"""

    reason: str = ""


# Agent Host 消息协议。借鉴 AutoGen 的做法：消息只承载可序列化数据，
# 通过 Pydantic 模型定义边界契约；业务处理仍由 MyAgent 自己的 Broker/Host 完成。


class _StrictAgentPayload(BaseModel):
    """Agent Host 消息的共同基类：未知字段必须显式升级协议后才能使用。"""

    model_config = ConfigDict(extra="forbid", strict=True)


class AgentRunPayload(_StrictAgentPayload):
    """agent.run：云端下发给 Mac 的一次 Agent 运行请求。"""

    run_id: str = Field(min_length=1)
    agent_id: str = Field(min_length=1)
    task_id: str = ""
    subtask_id: str = ""
    prompt: str = ""
    working_directory: str | None = None
    timeout_seconds: int | float = Field(default=0, ge=0)
    capability: str = ""
    context: dict[str, Any] = Field(default_factory=dict)
    # W3C traceparent / tracestate，由后续观测分支填充；不传 baggage。
    trace_context: dict[str, str] | None = None


class AgentCancelPayload(_StrictAgentPayload):
    """agent.cancel：云端要求 Mac 停止指定 run。"""

    run_id: str = Field(min_length=1)


class AgentLogAckPayload(_StrictAgentPayload):
    """agent.log_ack：云端确认某条离线日志已持久化。"""

    log_id: str = Field(min_length=1)


class AgentResultAckPayload(_StrictAgentPayload):
    """agent.result_ack：云端确认某条终态结果已持久化，Host 可删除本地 outbox 行。"""

    result_id: str = Field(min_length=1)


class AgentResultRejectedPayload(_StrictAgentPayload):
    """agent.result_rejected：云端永久拒绝该结果，执行端应停止自动重发并保留死信。"""

    result_id: str = Field(min_length=1)
    reason: str = Field(min_length=1, max_length=4000)


class AgentStartedPayload(_StrictAgentPayload):
    """agent.started：Mac 已接受并开始运行。"""

    run_id: str = Field(min_length=1)


class AgentEventPayload(_StrictAgentPayload):
    """agent.log / agent.progress：一条可审计的运行事件。"""

    run_id: str = Field(min_length=1)
    subtask_id: str = ""
    agent_id: str = ""
    message: str
    log_id: str | None = None


class AgentCompletedPayload(_StrictAgentPayload):
    """agent.completed：Agent 成功结束。"""

    run_id: str = Field(min_length=1)
    # 执行端生成的稳定终态 ID（重试/重连保持不变），供云端按 result_id 幂等去重并回 agent.result_ack。
    # 可选：老执行器不传时仍按原语义处理，兼容旧客户端。
    result_id: str | None = Field(default=None, min_length=1)
    output: str = ""
    exit_code: int | None = None
    artifacts: list[str] = Field(default_factory=list)
    meta: dict[str, Any] = Field(default_factory=dict)


class AgentFailedPayload(_StrictAgentPayload):
    """agent.failed：Agent 失败、超时或取消。"""

    run_id: str = Field(min_length=1)
    # 同 AgentCompletedPayload.result_id：一次 run 一个稳定终态 ID。
    result_id: str | None = Field(default=None, min_length=1)
    error: str = Field(min_length=1)
    exit_code: int | None = None
    output: str = ""
    meta: dict[str, Any] = Field(default_factory=dict)


class AgentCancelledPayload(_StrictAgentPayload):
    """agent.cancelled：Mac 对进程树停止情况的明确回执。"""

    run_id: str = Field(min_length=1)
    stopped: bool
