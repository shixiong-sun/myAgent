"""调度台的 API 出入参。

只做形状校验，不做业务判断：卡能不能抢、「谁在抢」这些判断都在
services/dispatch_board.py，CLI 与手机端拿到的是同一套接口。
"""

from __future__ import annotations

from pydantic import BaseModel, Field


class CardCreate(BaseModel):
    """登记一张任务卡（字段与 DISPATCH-SPEC.md 的卡模板一一对应）。"""

    round: str = Field(min_length=1, max_length=32, description="轮次，例如 R1")
    card_id: str = Field(min_length=1, max_length=32, description="卡号，例如 R1-T3")
    title: str = Field(min_length=1, max_length=200)
    why: str = Field(default="", description="为什么做这张卡（背景与动机）")
    acceptance: list[str] = Field(default_factory=list, description="验收条件，逐条可判真假")
    timebox_min: int = Field(default=60, ge=1, le=600)
    branch: str = Field(default="", max_length=128)
    role: str = Field(default="", max_length=64, description="卡的承担角色（写码 / 审核 / 调度）")
    handle: str = Field(default="", max_length=64, description="承担者，例如 @clalude")


class ClaimIn(BaseModel):
    """抢卡：谁在抢。"""

    agent: str = Field(min_length=1, max_length=64)


class ReportIn(BaseModel):
    """交卡：固定四项，缺一项调度不认。

    problems 允许空列表（没有未解问题也是一种结论），但字段必须显式给。
    """

    agent: str = Field(min_length=1, max_length=64)
    branch: str = Field(min_length=1, max_length=128)
    files: list[str] = Field(min_length=1)
    gates: list[str] = Field(min_length=1)
    problems: list[str]


class ReleaseIn(BaseModel):
    """释放：把卡退回待认领。

    force=true 是调度专用逃生口（领取人已经挂了），reason 必填，
    否则事后查不出「这张卡为什么又空出来了」。
    """

    agent: str = Field(min_length=1, max_length=64)
    reason: str = Field(min_length=1, max_length=500)
    force: bool = False
