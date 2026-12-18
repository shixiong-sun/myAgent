"""工具中心的服务端权限、HTTP 白名单与敏感文件回归测试。"""

from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.tools.base import ToolContext, ToolError, ToolResult, ToolSpec
from agent.tools.builtins import _is_sensitive_path, http_request
from agent.tools.registry import ToolRegistry


@pytest.mark.anyio
async def test_http_request_ignores_caller_supplied_host_allowlist(monkeypatch: pytest.MonkeyPatch) -> None:
    """调用方不能通过 options.allowed_hosts 把任意公网域名加入白名单。"""
    import agent.tools.builtins as builtins

    monkeypatch.setattr(
        builtins,
        "get_settings",
        lambda: SimpleNamespace(tool_allowed_hosts_list=["localhost", "127.0.0.1"]),
    )
    with pytest.raises(ToolError, match="服务端 HTTP 白名单"):
        await http_request(
            {"url": "https://attacker.example"},
            ToolContext(options={"allowed_hosts": ["attacker.example"]}),
        )


@pytest.mark.anyio
async def test_http_request_always_rejects_cloud_metadata_ip(monkeypatch: pytest.MonkeyPatch) -> None:
    """即使误配置白名单，也不能访问常见云元数据地址。"""
    import agent.tools.builtins as builtins

    monkeypatch.setattr(
        builtins,
        "get_settings",
        lambda: SimpleNamespace(tool_allowed_hosts_list=["169.254.169.254"]),
    )
    with pytest.raises(ToolError, match="元数据地址"):
        await http_request(
            {"url": "http://169.254.169.254/latest/meta-data/"}, ToolContext()
        )


def test_sensitive_paths_cover_env_git_and_private_keys(tmp_path: Path) -> None:
    """密钥文件与 Git 内部配置不能通过通用文件工具访问。"""
    assert _is_sensitive_path(tmp_path / ".env")
    assert _is_sensitive_path(tmp_path / ".env.production")
    assert _is_sensitive_path(tmp_path / ".git" / "config")
    assert _is_sensitive_path(tmp_path / ".ssh" / "id_ed25519")
    assert _is_sensitive_path(tmp_path / "server.pem")
    assert not _is_sensitive_path(tmp_path / ".env.example")
    assert not _is_sensitive_path(tmp_path / "README.md")


@pytest.mark.anyio
async def test_tool_api_uses_server_permission_ceiling(monkeypatch: pytest.MonkeyPatch) -> None:
    """请求体即使自报 allow_writes=True，也不能越过服务端权限上限。"""
    import agent.api.routes.tools as tools_route

    registry = ToolRegistry()
    registry.register(
        ToolSpec(name="write_test", description="test", requires_write=True),
        lambda params, context: ToolResult(ok=True),
    )
    monkeypatch.setattr(tools_route, "tool_registry", registry)
    monkeypatch.setattr(
        tools_route,
        "get_settings",
        lambda: SimpleNamespace(tool_allow_writes=False, tool_allow_bash=False),
    )
    request = tools_route.ToolInvokeRequest(name="write_test", allow_writes=True)
    result = await tools_route.invoke_tool(request, None)
    assert result["ok"] is False
    assert "需要写权限" in result["error"]
