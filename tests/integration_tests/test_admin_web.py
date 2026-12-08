"""Web 控制中心页面守卫（阶段 7）：页面里出现的每个接口都必须真实存在。

这条守卫来自一个真实 bug：审批按钮写成了 /api/approvals/...，而真实路由是
/api/tasks/{id}/approve，页面上点一下就是 404。只断言「页面能打开」抓不到这类问题。

刻意写成同步测试：不建事件循环、不连库。
原因：本机 httpx shim + 会话代理在「同一进程多轮事件循环」收尾时会抛
loop closed，这类环境产物不该由一个页面字符串比对用例去触发。
审批行为本身由 tests/integration_tests/test_full_loop.py 覆盖。
"""

from __future__ import annotations

import re

from agent.api.main import create_app
from agent.config.settings import PROJECT_ROOT


def _admin_page() -> str:
    """读控制中心页面源码（随包分发的单文件 HTML）。"""
    return (PROJECT_ROOT / "src" / "agent" / "web" / "admin.html").read_text(encoding="utf-8")


def test_admin_page_literals_all_have_routes() -> None:
    """页面里每个 "/api/..." 字面量都要能对上真实路由。"""
    page = _admin_page()
    assert "myAgent 控制中心" in page

    literals = set(re.findall(r'"(/api/[a-z0-9_\-/]+)"', page))
    assert literals, "页面里没有识别到任何 API 路径，正则可能要更新"

    route_paths = set(create_app().openapi().get("paths", {}))
    assert "/api/overview" in route_paths, "概览接口没注册上"

    missing = [
        literal
        for literal in literals
        if not any(
            path == literal or path.startswith(literal.rstrip("/") + "/")
            for path in route_paths
        )
    ]
    assert not missing, f"页面调用了不存在的接口：{sorted(missing)}"


def test_admin_page_approval_paths_registered() -> None:
    """审批按钮走的是 /api/tasks/{id}/approve|reject（不是 /api/approvals）。"""
    page = _admin_page()
    assert "/api/approvals" not in page

    routes = create_app().openapi()["paths"]
    assert "/api/tasks/{task_id}/approve" in routes
    assert "/api/tasks/{task_id}/reject" in routes
