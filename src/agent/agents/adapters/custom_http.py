"""自定义 HTTP Agent 适配器：POST <endpoint>/run。

请求体与 agent.run payload 一致，响应 200 时按 AgentResult 字段解析；
超时、非 2xx、非法 JSON 一律转成 failed，不抛给调度器。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from urllib.parse import urlparse

import httpx

from agent.agents.base import AgentAdapter, AgentRequest, AgentResult
from agent.agents.registry import AgentRecord
from agent.agents.safety import UnsafeAgentRequest, resolve_working_directory
from agent.config.settings import get_settings
from agent.core.logging import get_logger
from agent.schemas.enums import AgentRunStatus, AgentStatus

logger = get_logger(__name__)

_TERMINAL_STATUSES = {
    AgentRunStatus.COMPLETED,
    AgentRunStatus.FAILED,
    AgentRunStatus.TIMEOUT,
    AgentRunStatus.CANCELLED,
}


class CustomHttpAdapter(AgentAdapter):
    """任意 HTTP Agent：对方只需实现 POST /run。"""

    def __init__(self, record: AgentRecord) -> None:
        """保存 Agent 注册快照。"""
        self.record = record
        self._confirmed_stopped: set[str] = set()

    def _mark_stopped(self, run_id: str) -> None:
        """记录已收到 HTTP Agent 的终态响应。"""
        self._confirmed_stopped.add(run_id)
        if len(self._confirmed_stopped) > 10_000:
            self._confirmed_stopped.pop()

    async def health(self) -> dict[str, Any]:
        """只做配置级检查（B2 不对远端做主动探测）。"""
        error = self._endpoint_error()
        if error is not None:
            return {
                "ok": False,
                "status": AgentStatus.OFFLINE.value,
                "detail": error,
            }
        return {
            "ok": True,
            "status": AgentStatus.ONLINE.value,
            "detail": f"已配置 HTTP Agent：{self._endpoint()}",
        }

    async def run(
        self,
        req: AgentRequest,
        on_event: Callable[[str, str], None] | None = None,
    ) -> AgentResult:
        """POST /run 并解析响应；所有异常都转成 AgentResult。

        第一步先做工作目录与 endpoint 安全校验，不合法时绝不出网。
        """
        del on_event  # B2 不消费 HTTP Agent 的流式事件
        self._confirmed_stopped.discard(req.run_id)
        try:
            req.working_directory = resolve_working_directory(
                req.working_directory, get_settings()
            )
        except UnsafeAgentRequest as exc:
            logger.warning("拒绝 HTTP Agent 运行（工作目录不安全）：%s", exc)
            self._mark_stopped(req.run_id)
            return _failed(str(exc), stopped=True)

        error = self._endpoint_error()
        if error is not None:
            self._mark_stopped(req.run_id)
            return _failed(error, stopped=True)
        endpoint = self._endpoint()

        timeout = float(req.timeout_seconds or self.record.timeout_seconds)
        url = f"{endpoint.rstrip('/')}/run"
        try:
            # trust_env=False：避免系统代理劫走内网/本机地址
            async with httpx.AsyncClient(trust_env=False, timeout=timeout) as client:
                response = await client.post(url, json=_run_payload(req))
        except httpx.TimeoutException:
            return _failed(f"HTTP Agent 超时（{timeout:g} 秒）", stopped=False)
        except httpx.HTTPError as exc:
            return _failed(f"HTTP Agent 请求失败：{exc}", stopped=False)
        except Exception as exc:  # noqa: BLE001 - 适配器不允许抛异常
            logger.exception("HTTP Agent 异常：%s", url)
            return _failed(f"HTTP Agent 异常：{exc}", stopped=False)

        if not 200 <= response.status_code < 300:
            return _failed(f"HTTP Agent 返回非 2xx：{response.status_code}", stopped=False)

        try:
            data = response.json()
        except ValueError:
            return _failed("HTTP Agent 返回的不是合法 JSON", stopped=False)
        if not isinstance(data, dict):
            return _failed("HTTP Agent 响应 JSON 顶层不是对象", stopped=False)

        status_raw = str(data.get("status") or AgentRunStatus.COMPLETED.value)
        try:
            status = AgentRunStatus(status_raw)
        except ValueError:
            return _failed(f"HTTP Agent 返回了未知状态：{status_raw}", stopped=False)
        if status not in _TERMINAL_STATUSES:
            return _failed(f"HTTP Agent 返回了非终态状态：{status_raw}", stopped=False)

        meta_raw = data.get("meta")
        meta = (
            {str(key): value for key, value in meta_raw.items()}
            if isinstance(meta_raw, dict)
            else {}
        )
        raw_stopped = meta.get("stopped")
        if isinstance(raw_stopped, bool):
            stopped = raw_stopped
        elif "stopped" in meta:
            stopped = False
            meta["stopped"] = False
        else:
            # 同步 HTTP Agent 的 completed/failed 响应代表请求处理已结束；
            # TIMEOUT/CANCELLED 必须由远端显式提供 stopped=true 才算安全。
            stopped = status in {
                AgentRunStatus.COMPLETED,
                AgentRunStatus.FAILED,
            }
            meta["stopped"] = stopped
        if stopped:
            self._mark_stopped(req.run_id)
        artifacts_raw = data.get("artifacts")
        exit_code = data.get("exit_code")
        external = data.get("external_run_id")
        return AgentResult(
            status=status,
            output=str(data.get("output") or ""),
            error=str(data["error"]) if data.get("error") else None,
            exit_code=_parse_exit_code(exit_code),
            external_run_id=str(external) if external else None,
            artifacts=(
                [str(item) for item in artifacts_raw]
                if isinstance(artifacts_raw, list)
                else []
            ),
            meta=meta,
            cancel_confirmed=stopped,
        )

    async def cancel(self, run_id: str) -> bool:
        """HTTP 请求不可中断；保留请求直到响应返回，再确认是否已结束。"""
        return await self.stopped(run_id)

    async def stopped(self, run_id: str) -> bool:
        """只有收到可接受的终态响应，才确认 HTTP Agent 运行已结束。"""
        return run_id in self._confirmed_stopped

    def _endpoint(self) -> str:
        """读取 config.endpoint。"""
        raw = self.record.config.get("endpoint")
        return str(raw).strip() if raw else ""

    def _endpoint_error(self) -> str | None:
        """校验 endpoint：只允许 http(s)，且主机必须在 AGENT_ALLOWED_HOSTS 内。"""
        endpoint = self._endpoint()
        if not endpoint:
            return "缺少 config.endpoint（HTTP 地址）"

        try:
            parsed = urlparse(endpoint)
        except ValueError as exc:
            return f"HTTP Agent endpoint 无法解析：{endpoint}（{exc}）"

        if parsed.scheme not in {"http", "https"}:
            return (
                f"HTTP Agent endpoint 协议不允许：{parsed.scheme or '（空）'}"
                "（只允许 http/https）"
            )
        host = (parsed.hostname or "").lower()
        allowed = get_settings().agent_allowed_hosts_list
        if host not in {item.lower() for item in allowed}:
            return (
                f"HTTP Agent endpoint 主机不在允许列表：{host or '（空）'}"
                f"（允许：{', '.join(allowed) or '无'}）"
            )
        return None


def _run_payload(req: AgentRequest) -> dict[str, Any]:
    """agent.run 的 payload（HTTP Agent 与 Host 协议共用同一份字段）。"""
    return {
        "run_id": req.run_id,
        "agent_id": req.agent_id,
        "task_id": req.task_id,
        "subtask_id": req.subtask_id,
        "prompt": req.prompt,
        "working_directory": req.working_directory,
        "timeout_seconds": req.timeout_seconds,
        "capability": req.capability,
        "context": req.context,
    }


def _parse_exit_code(value: Any) -> int | None:
    """只接受真正的 JSON 整数；bool 是 int 的子类，必须显式排除。"""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return int(value)


def _failed(error: str, *, stopped: bool | None = None) -> AgentResult:
    """构造失败结果；没有远端停止证据时必须显式 fail-closed。"""
    meta: dict[str, Any] = {}
    if stopped is not None:
        meta = {"stopped": stopped, "cancel_confirmed": stopped}
    return AgentResult(
        status=AgentRunStatus.FAILED,
        output="",
        error=error,
        meta=meta,
        cancel_confirmed=stopped,
    )
