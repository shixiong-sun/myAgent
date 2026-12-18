"""统一工具中心接口：/api/tools（阶段 6）。

列出所有已注册工具（模型/前端看的说明书）+ 统一调用入口 + 调用日志。
调用入口的写/命令权限由服务端策略决定，请求体中的布尔值仅为兼容字段。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from agent.api.deps import require_token
from agent.config.settings import get_settings
from agent.tools import ToolContext, tool_registry
from agent.tools.builtins import register_builtins

router = APIRouter(prefix="/api/tools", tags=["tools"])

# 应用启动时注册内置工具（幂等）
register_builtins(tool_registry)


class ToolInvokeRequest(BaseModel):
    """调用一个工具。"""

    name: str = Field(min_length=1, max_length=128)
    params: dict[str, Any] = Field(default_factory=dict)
    # 保留旧客户端字段兼容请求解析；授权始终由服务端配置决定。
    allow_writes: bool = False
    allow_bash: bool = False
    working_directory: str | None = None
    source: str = Field(default="", max_length=128)
    options: dict[str, Any] = Field(default_factory=dict)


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
    """统一调用一个工具；失败返回 ok=false + error，不抛 500。"""
    policy = get_settings()
    context = ToolContext(
        allow_writes=policy.tool_allow_writes,
        allow_bash=policy.tool_allow_bash,
        working_directory=request.working_directory,
        source=request.source,
        options=request.options,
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
