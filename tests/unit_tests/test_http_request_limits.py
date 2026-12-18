"""HTTP 工具必须限制请求体和响应体，避免远端响应耗尽内存。"""

import socket
from types import SimpleNamespace

import pytest

from agent.tools import builtins as builtin_tools
from agent.tools.base import ToolError


class _FakeResponse:
    status_code = 200
    is_success = True
    encoding = "utf-8"

    async def aiter_bytes(self):
        yield b"a" * builtin_tools.MAX_HTTP_RESPONSE_BYTES
        yield b"overflow"


class _FakeStream:
    async def __aenter__(self):
        return _FakeResponse()

    async def __aexit__(self, exc_type, exc, traceback):
        return None


class _FakeClient:
    def __init__(self, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return None

    def stream(self, method, url, **kwargs):
        return _FakeStream()


@pytest.mark.anyio
async def test_http_response_is_streamed_and_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        builtin_tools,
        "get_settings",
        lambda: SimpleNamespace(tool_allowed_hosts_list=["8.8.8.8"]),
    )
    monkeypatch.setattr(builtin_tools.httpx, "AsyncClient", _FakeClient)

    result = await builtin_tools.http_request(
        {"url": "https://8.8.8.8/data?token=secret"}, None  # type: ignore[arg-type]
    )

    assert result.ok is True
    assert len(result.output.encode()) == builtin_tools.MAX_HTTP_RESPONSE_BYTES
    assert result.data["truncated"] is True
    assert "token=secret" not in result.meta["url"]


@pytest.mark.anyio
async def test_http_request_body_has_a_size_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        builtin_tools,
        "get_settings",
        lambda: SimpleNamespace(tool_allowed_hosts_list=["example.com"]),
    )
    monkeypatch.setattr(
        builtin_tools.socket,
        "getaddrinfo",
        lambda *args, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))
        ],
    )

    with pytest.raises(ToolError, match="请求体超过"):
        await builtin_tools.http_request(
            {
                "url": "https://example.com/data",
                "method": "POST",
                "body": "x" * (builtin_tools.MAX_HTTP_REQUEST_BYTES + 1),
            },
            None,  # type: ignore[arg-type]
        )


@pytest.mark.anyio
async def test_http_tool_rejects_private_ip_even_when_allowlisted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        builtin_tools,
        "get_settings",
        lambda: SimpleNamespace(tool_allowed_hosts_list=["127.0.0.1"]),
    )
    with pytest.raises(ToolError, match="内网"):
        await builtin_tools.http_request({"url": "http://127.0.0.1:8080/"}, None)  # type: ignore[arg-type]


@pytest.mark.anyio
async def test_http_tool_rejects_hostname_resolving_to_private_ip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        builtin_tools,
        "get_settings",
        lambda: SimpleNamespace(tool_allowed_hosts_list=["example.com"]),
    )
    monkeypatch.setattr(
        builtin_tools.socket,
        "getaddrinfo",
        lambda *args, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.8", 443))
        ],
    )
    with pytest.raises(ToolError, match="内网"):
        await builtin_tools.http_request({"url": "https://example.com/"}, None)  # type: ignore[arg-type]
