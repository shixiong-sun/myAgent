"""控制中心统一入口（阶段 7）：概览快照 + Web 管理界面。

设计取舍：
    - 概览是纯读聚合，前端轮询一次即可，不改任何既有接口；
    - Web 界面是单文件自包含 HTML（无构建、无 npm），由本路由直接吐出来，
      手机端浏览器同样能用（先把接口稳住，App 以后再说）；
    - 页面本身不需要令牌（只是静态壳），但页面里所有 API 调用都带
      X-API-Token，令牌由页面提示用户输入并存 localStorage。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from agent.api.deps import require_token
from agent.db.session import session_dep
from agent.services.overview import build_overview

router = APIRouter(tags=["control-center"])

# Web 界面文件（随包分发，package-data 已在 pyproject 里登记）
_ADMIN_HTML = Path(__file__).resolve().parent.parent.parent / "web" / "admin.html"


@router.get("/api/overview")
async def overview(
    request: Request,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> dict[str, Any]:
    """控制中心概览：任务/审批/Agent/设备/自动化/记忆/工具/事件的一次快照。"""
    lease = getattr(request.app.state, "leader_lease", None)
    started_at = getattr(request.app.state, "started_at", None)
    return await build_overview(
        session,
        started_at=started_at,
        is_leader=bool(lease is not None and lease.is_leader),
    )


@router.get("/admin", response_class=HTMLResponse, include_in_schema=False)
async def admin_page() -> HTMLResponse:
    """Web 控制中心（单页，无需构建）。"""
    if not _ADMIN_HTML.is_file():
        return HTMLResponse("<h1>控制中心页面缺失</h1>", status_code=500)
    return HTMLResponse(_ADMIN_HTML.read_text(encoding="utf-8"))
