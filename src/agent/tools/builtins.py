"""内置工具集（阶段 6）：HTTP / 本地命令 / 文件系统。

每个工具 = ToolSpec 声明 + async handler，统一由 ToolRegistry 管理。
复用现有沙箱校验（check_command / resolve_path），不另写一套安全规则。
MCP / GitHub 这类工具通过 http_request + 配置接入，不重复造轮子。
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx

from agent.config.settings import get_settings
from agent.core.logging import get_logger
from agent.executor.sandbox import SandboxError, check_command, resolve_path
from agent.tools.base import ToolContext, ToolError, ToolResult, ToolSpec
from agent.tools.registry import ToolRegistry

logger = get_logger(__name__)


# ---------------------------------------------------------------- HTTP API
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
    """调用受服务端主机白名单约束的 HTTP API；默认只允许只读请求。"""
    from urllib.parse import urlsplit

    url = str(params.get("url") or "")
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").rstrip(".").lower()
        # 强制解析端口，非法端口会由 urllib 抛 ValueError。
        _ = parsed.port
    except ValueError as exc:
        raise ToolError("url 格式非法") from exc

    if parsed.scheme.lower() not in {"http", "https"} or not host:
        raise ToolError("url 必须是带有效主机名的 http:// 或 https:// 地址")
    if parsed.username is not None or parsed.password is not None:
        raise ToolError("url 不允许包含用户名或密码")

    # 白名单为空也必须拒绝，不能把「未配置」解释为放行。
    allowed_hosts = {
        str(item).strip().rstrip(".").lower()
        for item in context.options.get("allowed_hosts", [])
        if str(item).strip()
    }
    if not allowed_hosts:
        raise ToolError("HTTP 工具未配置主机白名单，已按 fail-closed 拒绝")
    if not any(host == item or host.endswith("." + item) for item in allowed_hosts):
        raise ToolError(f"主机不在工具白名单：{host}")

    method = str(params.get("method") or "GET").upper()
    if method not in {"GET", "POST", "PUT", "DELETE", "PATCH"}:
        raise ToolError(f"不支持的 HTTP 方法：{method}")
    if method != "GET" and not context.allow_writes:
        raise ToolError(f"HTTP {method} 请求需要服务端授予写权限")

    headers = params.get("headers") if isinstance(params.get("headers"), dict) else {}
    body = params.get("body")
    timeout = float(context.options.get("timeout_seconds") or HTTP_SPEC.timeout_seconds)
    try:
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
            kwargs: dict[str, Any] = {"headers": headers}
            if isinstance(body, dict):
                kwargs["json"] = body
            elif body is not None:
                kwargs["content"] = str(body)
            response = await client.request(method, url, **kwargs)
        text = response.text
        data: dict[str, Any] = {"status_code": response.status_code}
        # 尝试解析 JSON 作为结构化数据（失败就只放文本）
        try:
            payload = response.json()
            if isinstance(payload, dict):
                data["json"] = payload
        except Exception:  # noqa: BLE001 - 非 JSON 响应正常
            pass
        return ToolResult(
            ok=200 <= response.status_code < 300,
            output=text,
            data=data,
            error=None if response.is_success else f"HTTP {response.status_code}",
            meta={"method": method, "url": url},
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
    try:
        args = check_command(command)
    except SandboxError as exc:
        raise ToolError(f"命令被拒绝：{exc}") from exc

    cwd_value = params.get("cwd") or context.working_directory
    # cwd 属于「工作目录」语义，用 allowed_root_list，不是文件工具的可读区。
    cwd = (
        str(resolve_path(str(cwd_value), roots=get_settings().allowed_root_list))
        if cwd_value and str(cwd_value).strip()
        else None
    )
    timeout = int(context.options.get("timeout_seconds") or COMMAND_SPEC.timeout_seconds)
    try:
        process = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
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
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise ToolError(f"读文件失败：{exc}") from exc
    return ToolResult(
        ok=True, output=content, data={"path": str(path), "size": len(content)}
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
