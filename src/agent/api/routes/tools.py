"""统一工具中心接口：/api/tools（阶段 6）。

列出所有已注册工具（模型/前端看的说明书）+ 统一调用入口 + 调用日志。
直接 API 调用仅开放只读能力；写入、命令和高风险权限只由可信内部调度路径授予。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from agent.api.deps import require_token
from agent.tools import ToolContext, tool_registry
from agent.tools.builtins import register_builtins

router = APIRouter(prefix="/api/tools", tags=["tools"])

# 应用启动时注册内置工具（幂等）
register_builtins(tool_registry)


class ToolInvokeRequest(BaseModel):
    """调用一个工具。"""

    name: str = Field(min_length=1, max_length=128)
    params: dict[str, Any] = Field(default_factory=dict)
    # Direct API invocation is intentionally read-only. Write/Bash/high-risk
    # permissions are granted only by trusted internal orchestration paths.
    working_directory: str | None = None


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
    """统一调用一个工具。此 HTTP 入口固定为只读，不接受客户端权限声明。"""
    context = ToolContext(
        allow_writes=False,
        allow_bash=False,
        allow_high_risk=False,
        working_directory=request.working_directory,
        source="api.tools.invoke",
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
