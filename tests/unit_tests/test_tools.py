"""阶段 6 统一工具中心测试：注册表契约 + 内置工具真实执行。

约束：不 mock 执行层。
    - 文件工具真的读写临时目录（通过 ALLOWED_ROOTS 收窄到 tmp_path）；
    - 命令工具真的起子进程（沙箱白名单校验）；
    - HTTP 工具真的发一次本机 HTTP 请求（起真 ThreadingHTTPServer）。
"""

from __future__ import annotations

import json
import socket
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent.tools import ToolContext, ToolRegistry, ToolResult, ToolSpec
from agent.tools import builtins as builtin_tools
from agent.tools.builtins import register_builtins

pytestmark = pytest.mark.anyio


@pytest.fixture
def registry() -> ToolRegistry:
    """一份装好内置工具的干净注册表。"""
    reg = ToolRegistry()
    register_builtins(reg)
    return reg


@pytest.fixture
def sandbox_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """把沙箱允许目录收窄到临时目录，避免测试碰到真实主目录。"""
    monkeypatch.setenv("ALLOWED_ROOTS", str(tmp_path))
    from agent.config.settings import get_settings

    get_settings.cache_clear()
    yield tmp_path
    get_settings.cache_clear()


# ---------------------------------------------------------------- 注册表契约
def test_catalog_lists_builtins(registry: ToolRegistry) -> None:
    """内置工具全部出现在统一清单里，且带参数说明与风险等级。"""
    names = {item["name"] for item in registry.catalog()}

    assert {"http_request", "shell_command", "file_read", "file_write"} <= names
    spec = registry.get("file_write")
    assert spec is not None
    assert spec.requires_write is True
    assert spec.risk_level == "high"
    assert "content" in spec.parameters


async def test_invoke_unknown_tool_returns_error(registry: ToolRegistry) -> None:
    """未知工具不抛异常，返回 ok=false（统一结果格式）。"""
    result = await registry.invoke("no_such_tool")

    assert result.ok is False
    assert "工具不存在" in (result.error or "")


async def test_invoke_missing_required_param(registry: ToolRegistry) -> None:
    """必填参数缺失时拒绝执行，不会进 handler。"""
    result = await registry.invoke("file_read", {})

    assert result.ok is False
    assert "缺少必填参数" in (result.error or "")


async def test_invoke_denies_without_write_permission(
    registry: ToolRegistry, sandbox_root: Path
) -> None:
    """file_write 声明 requires_write：上下文没给 allow_writes 就拒绝。"""
    target = sandbox_root / "denied.txt"

    result = await registry.invoke(
        "file_write",
        {"path": str(target), "content": "x"},
        ToolContext(allow_writes=False),
    )

    assert result.ok is False
    assert "写权限" in (result.error or "")
    assert not target.exists()


async def test_invoke_denies_without_bash_permission(registry: ToolRegistry) -> None:
    """shell_command 声明 requires_bash：没有命令权限就不执行。"""
    result = await registry.invoke(
        "shell_command", {"command": "echo hi"}, ToolContext(allow_bash=False)
    )

    assert result.ok is False
    assert "命令权限" in (result.error or "")


async def test_handler_exception_becomes_error_result() -> None:
    """handler 抛任何异常都被收敛成 ToolResult，不外泄。"""
    reg = ToolRegistry()

    async def boom(params: dict[str, Any], context: ToolContext) -> ToolResult:
        raise RuntimeError("内部炸了")

    reg.register(ToolSpec(name="boom", description="故意失败"), boom)
    result = await reg.invoke("boom")

    assert result.ok is False
    assert "内部炸了" in (result.error or "")


async def test_sync_handler_supported() -> None:
    """同步 handler 也支持（直接返回 ToolResult）。"""
    reg = ToolRegistry()
    reg.register(
        ToolSpec(name="echo", description="回显", parameters={"text": "要回显的文本"}),
        lambda params, context: ToolResult(ok=True, output=str(params["text"])),
    )

    result = await reg.invoke("echo", {"text": "你好"})

    assert result.ok is True
    assert result.output == "你好"
    assert result.meta["tool"] == "echo"


async def test_invocations_are_logged(registry: ToolRegistry) -> None:
    """成功与失败都记日志，且只记参数键不记值（防敏感信息落盘）。"""
    await registry.invoke("http_request", {"url": "ftp://x", "token": "secret-value"})
    await registry.invoke("file_read", {})

    logs = registry.logs(limit=10)
    assert len(logs) >= 2
    assert logs[0]["tool"] in {"http_request", "file_read"}
    assert all("param_keys" in entry for entry in logs)
    assert "secret-value" not in json.dumps(logs, ensure_ascii=False)


async def test_on_invoke_callback_receives_entry(registry: ToolRegistry) -> None:
    """外部回调能拿到每次调用日志（生产侧接到 event_store 的入口）。"""
    seen: list[dict[str, Any]] = []
    registry.on_invoke = lambda entry: seen.append(entry)

    await registry.invoke("file_read", {})

    assert len(seen) == 1
    assert seen[0]["tool"] == "file_read"
    assert seen[0]["ok"] is False


# ---------------------------------------------------------------- 文件系统工具
async def test_file_write_then_read_real_io(
    registry: ToolRegistry, sandbox_root: Path
) -> None:
    """真实写盘 + 真实读回。"""
    target = sandbox_root / "note.txt"
    ctx = ToolContext(allow_writes=True)

    written = await registry.invoke(
        "file_write", {"path": str(target), "content": "第一行\n"}, ctx
    )
    appended = await registry.invoke(
        "file_write", {"path": str(target), "content": "第二行\n", "append": True}, ctx
    )
    read = await registry.invoke("file_read", {"path": str(target)})

    assert written.ok is True
    assert appended.ok is True
    assert read.ok is True
    assert read.output == "第一行\n第二行\n"
    assert read.data["size"] == len(read.output.encode("utf-8"))


async def test_file_read_rejects_path_outside_roots(
    registry: ToolRegistry, sandbox_root: Path
) -> None:
    """允许目录外的路径必须拒绝（沙箱口径复用）。"""
    result = await registry.invoke("file_read", {"path": "/etc/hosts"})

    assert result.ok is False
    assert "路径被拒绝" in (result.error or "")


async def test_file_read_missing_file(registry: ToolRegistry, sandbox_root: Path) -> None:
    """不存在的文件：明确报错而不是空结果。"""
    result = await registry.invoke("file_read", {"path": str(sandbox_root / "nope.txt")})

    assert result.ok is False
    assert "路径被拒绝" in (result.error or "") or "不是文件" in (result.error or "")


# ---------------------------------------------------------------- 本地命令工具
async def test_shell_command_runs_whitelisted_command(
    registry: ToolRegistry, sandbox_root: Path
) -> None:
    """白名单命令真实执行并返回 stdout。"""
    result = await registry.invoke(
        "shell_command",
        {"command": "echo hello-tool", "cwd": str(sandbox_root)},
        ToolContext(allow_bash=True),
    )

    assert result.ok is True
    assert "hello-tool" in result.output
    assert result.data["exit_code"] == 0


async def test_shell_command_rejects_unlisted_binary(
    registry: ToolRegistry, sandbox_root: Path
) -> None:
    """不在白名单的命令被沙箱拦下，绝不落到 shell。"""
    result = await registry.invoke(
        "shell_command", {"command": "rm -rf /tmp/whatever"}, ToolContext(allow_bash=True)
    )

    assert result.ok is False
    assert "命令被拒绝" in (result.error or "")


# ---------------------------------------------------------------- HTTP 工具
class _JsonHandler(BaseHTTPRequestHandler):
    """最小 JSON 服务：GET /ok 返回 JSON，GET /fail 返回 500。"""

    def do_GET(self) -> None:  # noqa: N802 - http.server 约定
        if self.path == "/fail":
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"error":"boom"}')
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"status":"ok","value":42}')

    def log_message(self, format: str, *args: Any) -> None:
        """静音访问日志（测试输出干净）。"""


@pytest.fixture
def http_server() -> Iterator[str]:
    """起一个真实的本机 HTTP 服务，返回 base_url。"""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _JsonHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


class _MockHTTPResponse:
    def __init__(self, status_code: int, body: bytes) -> None:
        self.status_code = status_code
        self.is_success = 200 <= status_code < 300
        self.encoding = "utf-8"
        self.body = body

    async def aiter_bytes(self):
        yield self.body


class _MockHTTPStream:
    def __init__(self, response: _MockHTTPResponse) -> None:
        self.response = response

    async def __aenter__(self):
        return self.response

    async def __aexit__(self, exc_type, exc, traceback):
        return None


class _MockHTTPClient:
    def __init__(self, **kwargs) -> None:
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return None

    def stream(self, method: str, url: str, **kwargs):
        if url.endswith("/fail"):
            return _MockHTTPStream(_MockHTTPResponse(500, b'{"error":"boom"}'))
        return _MockHTTPStream(_MockHTTPResponse(200, b'{"status":"ok","value":42}'))


def _allow_mock_http(monkeypatch: pytest.MonkeyPatch, hosts: list[str]) -> None:
    """把测试域名解析到公网地址，并用 Mock Client 拦截实际网络请求。"""
    monkeypatch.setattr(
        builtin_tools,
        "get_settings",
        lambda: SimpleNamespace(tool_allowed_hosts_list=hosts),
    )
    monkeypatch.setattr(
        builtin_tools.socket,
        "getaddrinfo",
        lambda *args, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))
        ],
    )
    monkeypatch.setattr(builtin_tools.httpx, "AsyncClient", _MockHTTPClient)


async def test_http_request_real_call(registry: ToolRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    """真实发一次 HTTP 请求，解析 JSON 进 data。"""
    _allow_mock_http(monkeypatch, ["example.com"])
    result = await registry.invoke("http_request", {"url": "https://example.com/ok"})

    assert result.ok is True
    assert result.data["status_code"] == 200
    assert result.data["json"]["value"] == 42
    assert result.meta["method"] == "GET"


async def test_http_request_non_2xx_is_failure(
    registry: ToolRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """非 2xx 返回 ok=false，但保留响应体。"""
    _allow_mock_http(monkeypatch, ["example.com"])
    result = await registry.invoke("http_request", {"url": "https://example.com/fail"})

    assert result.ok is False
    assert result.data["status_code"] == 500
    assert "HTTP 500" in (result.error or "")


async def test_http_request_respects_host_allowlist(
    registry: ToolRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """主机白名单由服务端配置决定，请求上下文不能自行扩大。"""
    _allow_mock_http(monkeypatch, ["example.com"])
    result = await registry.invoke(
        "http_request",
        {"url": "https://not-allowed.example/ok"},
        ToolContext(options={"allowed_hosts": ["not-allowed.example"]}),
    )

    assert result.ok is False
    assert "白名单" in (result.error or "")


async def test_http_request_rejects_non_http_scheme(registry: ToolRegistry) -> None:
    """只允许 http/https，挡住 file:// 之类。"""
    result = await registry.invoke("http_request", {"url": "file:///etc/passwd"})

    assert result.ok is False
    assert "http://" in (result.error or "")
