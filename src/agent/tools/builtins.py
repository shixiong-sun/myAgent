"""内置工具集（阶段 6）：HTTP / 本地命令 / 文件系统。

每个工具 = ToolSpec 声明 + async handler，统一由 ToolRegistry 管理。
复用现有沙箱校验（check_command / resolve_path），不另写一套安全规则。
MCP / GitHub 这类工具通过 http_request + 配置接入，不重复造轮子。
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import socket
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from agent.config.settings import get_settings
from agent.core.logging import get_logger
from agent.executor.sandbox import SandboxError, check_command, resolve_path
from agent.tools.base import ToolContext, ToolError, ToolResult, ToolSpec
from agent.tools.registry import ToolRegistry

logger = get_logger(__name__)

MAX_FILE_READ_BYTES = 1_000_000


_SENSITIVE_FILE_NAMES = {
    ".env", ".netrc", ".npmrc", ".pypirc", "id_rsa", "id_ed25519",
    "id_ecdsa", "credentials", "credentials.json", "service-account.json", "secrets.json", "agents.local.yaml", "agents.local.yml",
}
_SAFE_ENV_EXAMPLES = {".env.example", ".env.sample", ".env.template"}


def _is_sensitive_path(path: Path) -> bool:
    """拒绝通过通用文件工具读取或覆盖常见凭据文件及 Git 配置。"""
    parts = {part.lower() for part in path.parts}
    name = path.name.lower()
    if ".git" in parts or ".ssh" in parts or ".aws" in parts or ".gnupg" in parts:
        return True
    if name in _SAFE_ENV_EXAMPLES:
        return False
    if name in _SENSITIVE_FILE_NAMES or name.startswith(".env."):
        return True
    if name.endswith((".pem", ".key", ".p12", ".pfx")):
        return True
    return False


# ---------------------------------------------------------------- HTTP API
MAX_HTTP_RESPONSE_BYTES = 1024 * 1024
MAX_HTTP_REQUEST_BYTES = 1024 * 1024


HTTP_SPEC = ToolSpec(
    name="http_request",
    description="调用一个 HTTP API（GET/POST/PUT/DELETE），用于接入外部服务、GitHub、Webhook 等。",
    kind="http",
    parameters={
        "url": "完整的 URL（http/https）",
        "method": "可选 HTTP 方法，默认 GET",
        "headers": "可选 请求头 dict",
        "body": "可选 请求体（dict 会按 JSON 发送，字符串原样发送）",
    },
    risk_level="medium",
    requires_bash=False,
    timeout_seconds=30,
)


async def http_request(params: dict[str, Any], context: ToolContext) -> ToolResult:
    """调用服务端白名单中的 HTTP API；调用方不能自行扩大目标主机范围。"""
    url = str(params.get("url") or "")
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower().rstrip(".")
        if parsed.scheme not in {"http", "https"} or not host or parsed.username or parsed.password:
            raise ToolError("url 必须是无凭据的 http:// 或 https:// 地址")
        allowed_hosts = set(get_settings().tool_allowed_hosts_list)
        if host not in allowed_hosts:
            raise ToolError(f"主机不在服务端 HTTP 白名单：{host}")
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            address = None
        if address is None:
            try:
                records = await asyncio.get_running_loop().getaddrinfo(
                    host, port, type=socket.SOCK_STREAM
                )
            except OSError as exc:
                raise ToolError(f"HTTP 目标主机 DNS 解析失败：{host}") from exc
            addresses = {ipaddress.ip_address(record[4][0]) for record in records}
        else:
            addresses = {address}
        if not addresses or any(
            not item.is_global
            or item.is_private
            or item.is_loopback
            or item.is_link_local
            or item.is_reserved
            or item.is_unspecified
            or item.is_multicast
            or str(item) == "100.100.100.200"
            for item in addresses
        ):
            raise ToolError(f"禁止访问内网、保留地址或云元数据地址：{host}")
    except ValueError as exc:
        raise ToolError(f"URL 不合法：{exc}") from exc

    method = str(params.get("method") or "GET").upper()
    if method not in {"GET", "POST", "PUT", "DELETE", "PATCH"}:
        raise ToolError(f"不支持的 HTTP 方法：{method}")
    raw_headers = params.get("headers")
    headers: dict[str, str] = (
        {str(name): str(value) for name, value in raw_headers.items()}
        if isinstance(raw_headers, dict)
        else {}
    )
    body = params.get("body")
    kwargs: dict[str, Any] = {"headers": headers}
    if isinstance(body, dict):
        encoded_body = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
        if len(encoded_body) > MAX_HTTP_REQUEST_BYTES:
            raise ToolError(f"HTTP 请求体超过 {MAX_HTTP_REQUEST_BYTES} 字节上限")
        kwargs["content"] = encoded_body
        json_headers = dict(headers)
        if not any(str(name).lower() == "content-type" for name in json_headers):
            json_headers["Content-Type"] = "application/json"
        kwargs["headers"] = json_headers
    elif body is not None:
        encoded_body = str(body).encode()
        if len(encoded_body) > MAX_HTTP_REQUEST_BYTES:
            raise ToolError(f"HTTP 请求体超过 {MAX_HTTP_REQUEST_BYTES} 字节上限")
        kwargs["content"] = encoded_body

    chunks: list[bytes] = []
    total_bytes = 0
    truncated = False
    try:
        async with httpx.AsyncClient(
            timeout=HTTP_SPEC.timeout_seconds,
            trust_env=False,
            follow_redirects=False,
        ) as client:
            async with client.stream(method, url, **kwargs) as response:
                async for chunk in response.aiter_bytes():
                    remaining = MAX_HTTP_RESPONSE_BYTES - total_bytes
                    if len(chunk) > remaining:
                        if remaining > 0:
                            chunks.append(chunk[:remaining])
                            total_bytes += remaining
                        truncated = True
                        break
                    chunks.append(chunk)
                    total_bytes += len(chunk)
                response_text = b"".join(chunks).decode(
                    response.encoding or "utf-8", errors="replace"
                )
                data: dict[str, Any] = {
                    "status_code": response.status_code,
                    "truncated": truncated,
                    "bytes_read": total_bytes,
                }
                if not truncated:
                    try:
                        payload = json.loads(response_text)
                        if isinstance(payload, dict):
                            data["json"] = payload
                    except (json.JSONDecodeError, TypeError):
                        pass
                safe_url = parsed._replace(query="", fragment="").geturl()
                return ToolResult(
                    ok=200 <= response.status_code < 300,
                    output=response_text,
                    data=data,
                    error=None if response.is_success else f"HTTP {response.status_code}",
                    meta={
                        "method": method,
                        "url": safe_url,
                        "truncated": truncated,
                        "max_response_bytes": MAX_HTTP_RESPONSE_BYTES,
                    },
                )
    except httpx.HTTPError as exc:
        raise ToolError(f"HTTP 请求失败：{exc}") from exc


# ---------------------------------------------------------------- 本地命令
COMMAND_SPEC = ToolSpec(
    name="shell_command",
    description="在本机执行一条只读白名单命令（复用执行器沙箱，无 shell 注入）。",
    kind="command",
    parameters={
        "command": "命令字符串（首词必须在命令白名单内）",
        "cwd": "可选 工作目录（必须在允许目录内）",
    },
    risk_level="medium",
    requires_bash=True,
    timeout_seconds=60,
)


async def shell_command(params: dict[str, Any], context: ToolContext) -> ToolResult:
    """执行白名单命令；复用 sandbox.check_command，绝不用 shell=True。"""
    command = str(params.get("command") or "")
    cwd_value = params.get("cwd") or context.working_directory
    # cwd 属于「工作目录」语义，用 allowed_root_list，不是文件工具的可读区。
    cwd = (
        str(resolve_path(str(cwd_value), roots=get_settings().allowed_root_list))
        if cwd_value and str(cwd_value).strip()
        else None
    )
    try:
        args = check_command(command, cwd=cwd)
    except SandboxError as exc:
        raise ToolError(f"命令被拒绝：{exc}") from exc

    try:
        timeout = int(context.options.get("timeout_seconds") or COMMAND_SPEC.timeout_seconds)
    except (TypeError, ValueError):
        timeout = COMMAND_SPEC.timeout_seconds
    timeout = min(max(timeout, 1), COMMAND_SPEC.timeout_seconds)
    try:
        child_env = os.environ.copy()
        if args[0] == "git":
            # Git 的 repo-local core.fsmonitor 可能执行任意命令；强制关闭 fsmonitor/hooks。
            child_env.update({
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_COUNT": "2",
                "GIT_CONFIG_KEY_0": "core.fsmonitor",
                "GIT_CONFIG_VALUE_0": "false",
                "GIT_CONFIG_KEY_1": "core.hooksPath",
                "GIT_CONFIG_VALUE_1": os.devnull,
            })
        process = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            env=child_env,
        )
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except asyncio.TimeoutError as exc:
        process.kill()
        await process.wait()
        raise ToolError(f"命令超时（{timeout}s）") from exc
    except OSError as exc:
        raise ToolError(f"命令启动失败：{exc}") from exc

    out = stdout.decode("utf-8", errors="replace")
    err = stderr.decode("utf-8", errors="replace")
    return ToolResult(
        ok=process.returncode == 0,
        output=out,
        data={"exit_code": process.returncode},
        error=err or (None if process.returncode == 0 else f"退出码 {process.returncode}"),
        meta={"argv": args, "cwd": cwd},
    )


# ---------------------------------------------------------------- 文件系统
FILE_READ_SPEC = ToolSpec(
    name="file_read",
    description="读取一个文本文件（路径必须在允许目录内）。",
    kind="filesystem",
    parameters={"path": "文件路径（绝对路径或 ~ 开头）"},
    risk_level="low",
    timeout_seconds=30,
)


async def file_read(params: dict[str, Any], context: ToolContext) -> ToolResult:
    """读文件（只读，复用沙箱 resolve_path）。"""
    raw = str(params.get("path") or "")
    try:
        path = resolve_path(raw, must_exist=True)
    except SandboxError as exc:
        raise ToolError(f"路径被拒绝：{exc}") from exc
    if not path.is_file():
        raise ToolError(f"不是文件：{path}")
    if _is_sensitive_path(path):
        raise ToolError("拒绝读取敏感凭据文件或 Git 内部配置")
    try:
        # read(limit + 1) 是有界读取；不能 read_bytes() 后再切片，否则大文件仍会占满内存。
        with path.open("rb") as handle:
            raw_bytes = handle.read(MAX_FILE_READ_BYTES + 1)
        truncated = len(raw_bytes) > MAX_FILE_READ_BYTES
        content = raw_bytes[:MAX_FILE_READ_BYTES].decode("utf-8", errors="replace")
        if truncated:
            content += f"\n...（文件超过 {MAX_FILE_READ_BYTES} 字节，已截断）"
    except OSError as exc:
        raise ToolError(f"读文件失败：{exc}") from exc
    return ToolResult(
        ok=True,
        output=content,
        data={"path": str(path), "size": len(raw_bytes), "truncated": truncated},
    )


FILE_WRITE_SPEC = ToolSpec(
    name="file_write",
    description="写入一个文本文件（路径必须在允许目录内，需要写权限）。",
    kind="filesystem",
    parameters={
        "path": "文件路径（绝对路径或 ~ 开头）",
        "content": "要写入的内容",
        "append": "可选 是否追加（默认 false 覆盖）",
    },
    risk_level="high",
    requires_write=True,
    timeout_seconds=30,
)


async def file_write(params: dict[str, Any], context: ToolContext) -> ToolResult:
    """写文件（需要 allow_writes，路径走沙箱校验，父目录必须存在）。"""
    raw = str(params.get("path") or "")
    content = str(params.get("content") or "")
    try:
        path = resolve_path(raw, must_exist=False)
    except SandboxError as exc:
        raise ToolError(f"路径被拒绝：{exc}") from exc
    if _is_sensitive_path(path):
        raise ToolError("拒绝写入敏感凭据文件或 Git 内部配置")
    if not path.parent.is_dir():
        raise ToolError(f"父目录不存在：{path.parent}")
    try:
        mode = "a" if params.get("append") is True else "w"
        with path.open(mode, encoding="utf-8") as handle:
            handle.write(content)
    except OSError as exc:
        raise ToolError(f"写文件失败：{exc}") from exc
    return ToolResult(
        ok=True, output=f"已写入 {path}", data={"path": str(path), "bytes": len(content)}
    )


def register_builtins(registry: ToolRegistry) -> None:
    """把内置工具注册到指定注册表（幂等，最多注册一次）。"""
    for spec, handler in (
        (HTTP_SPEC, http_request),
        (COMMAND_SPEC, shell_command),
        (FILE_READ_SPEC, file_read),
        (FILE_WRITE_SPEC, file_write),
    ):
        if registry.get(spec.name) is None:
            registry.register(spec, handler)
