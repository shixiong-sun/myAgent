"""统一工具中心接口：/api/tools。

此 HTTP API 是低权限调用面：请求方不能自行授予写入、命令或网络目标权限。
写入和命令能力必须由可信的服务端执行流程提供，不能由请求 JSON 声明。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field

from agent.api.deps import require_token
from agent.config.settings import get_settings
from agent.tools import ToolContext, tool_registry
from agent.tools.builtins import register_builtins

router = APIRouter(prefix="/api/tools", tags=["tools"])

# 应用启动时注册内置工具（幂等）
register_builtins(tool_registry)


class ToolInvokeRequest(BaseModel):
    """调用一个工具；不接受调用方自带的权限或安全选项。"""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=128)
    params: dict[str, Any] = Field(default_factory=dict)
    working_directory: str | None = None
    source: str = Field(default="", max_length=128)


@router.get("")
async def list_tools(
    _: None = Depends(require_token),
) -> list[dict[str, Any]]:
    """工具清单（统一说明书）。"""
    return tool_registry.catalog()


@router.post("/invoke")
async def invoke_tool(
    request: ToolInvokeRequest,
    _: None = Depends(require_token),
) -> dict[str, Any]:
    """调用一个工具；HTTP API 默认只授予只读能力。

    allow_writes / allow_bash / allowed_hosts / timeout 等字段均由服务端控制，
    请求体不允许覆盖。需要写入或命令执行的工作必须走可信的任务执行链路。
    """
    settings = get_settings()
    context = ToolContext(
        allow_writes=False,
        allow_bash=False,
        working_directory=request.working_directory,
        source=request.source,
        options={"allowed_hosts": settings.agent_allowed_hosts_list},
    )
    result = await tool_registry.invoke(request.name, request.params, context)
    return result.to_dict()


@router.get("/logs")
async def tool_logs(
    limit: int = 50,
    _: None = Depends(require_token),
) -> list[dict[str, Any]]:
    """最近的调用日志（统一审计口径）。"""
    return tool_registry.logs(limit=min(max(limit, 1), 500))
