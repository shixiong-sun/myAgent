"""自定义 HTTP Agent 适配器：POST <endpoint>/run。

请求体与 agent.run payload 一致，响应 200 时按 AgentResult 字段解析；
超时、非 2xx、非法 JSON 一律转成 failed，不抛给调度器。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx

from agent.agents.base import AgentAdapter, AgentRequest, AgentResult
from agent.agents.registry import AgentRecord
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

    async def health(self) -> dict[str, Any]:
        """只做配置级检查（B2 不对远端做主动探测）。"""
        endpoint = self._endpoint()
        if not endpoint:
            return {
                "ok": False,
                "status": AgentStatus.OFFLINE.value,
                "detail": "缺少 config.endpoint（HTTP 地址）",
            }
        return {
            "ok": True,
            "status": AgentStatus.ONLINE.value,
            "detail": f"已配置 HTTP Agent：{endpoint}",
        }

    async def run(
        self,
        req: AgentRequest,
        on_event: Callable[[str, str], None] | None = None,
    ) -> AgentResult:
        """POST /run 并解析响应；所有异常都转成 AgentResult。"""
        del on_event  # B2 不消费 HTTP Agent 的流式事件
        endpoint = self._endpoint()
        if not endpoint:
            return _failed("缺少 config.endpoint（HTTP 地址）")

        timeout = float(req.timeout_seconds or self.record.timeout_seconds)
        url = f"{endpoint.rstrip('/')}/run"
        try:
            # trust_env=False：避免系统代理劫走内网/本机地址
            async with httpx.AsyncClient(trust_env=False, timeout=timeout) as client:
                response = await client.post(url, json=_run_payload(req))
        except httpx.TimeoutException:
            return _failed(f"HTTP Agent 超时（{timeout:g} 秒）")
        except httpx.HTTPError as exc:
            return _failed(f"HTTP Agent 请求失败：{exc}")
        except Exception as exc:  # noqa: BLE001 - 适配器不允许抛异常
            logger.exception("HTTP Agent 异常：%s", url)
            return _failed(f"HTTP Agent 异常：{exc}")

        if not 200 <= response.status_code < 300:
            return _failed(f"HTTP Agent 返回非 2xx：{response.status_code}")

        try:
            data = response.json()
        except ValueError:
            return _failed("HTTP Agent 返回的不是合法 JSON")
        if not isinstance(data, dict):
            return _failed("HTTP Agent 响应 JSON 顶层不是对象")

        status_raw = str(data.get("status") or AgentRunStatus.COMPLETED.value)
        try:
            status = AgentRunStatus(status_raw)
        except ValueError:
            return _failed(f"HTTP Agent 返回了未知状态：{status_raw}")
        if status not in _TERMINAL_STATUSES:
            return _failed(f"HTTP Agent 返回了非终态状态：{status_raw}")

        meta_raw = data.get("meta")
        artifacts_raw = data.get("artifacts")
        exit_code = data.get("exit_code")
        external = data.get("external_run_id")
        return AgentResult(
            status=status,
            output=str(data.get("output") or ""),
            error=str(data["error"]) if data.get("error") else None,
            exit_code=exit_code if isinstance(exit_code, int) else None,
            external_run_id=str(external) if external else None,
            artifacts=(
                [str(item) for item in artifacts_raw]
                if isinstance(artifacts_raw, list)
                else []
            ),
            meta=(
                {str(key): value for key, value in meta_raw.items()}
                if isinstance(meta_raw, dict)
                else {}
            ),
        )

    async def cancel(self, run_id: str) -> None:
        """HTTP Agent 协议暂不支持取消；静默返回（契约要求不存在时不报错）。"""
        logger.info("HTTP Agent 不支持取消，忽略：run=%s", run_id)

    def _endpoint(self) -> str:
        """读取 config.endpoint。"""
        raw = self.record.config.get("endpoint")
        return str(raw).strip() if raw else ""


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


def _failed(error: str) -> AgentResult:
    """构造失败结果。"""
    return AgentResult(status=AgentRunStatus.FAILED, output="", error=error)
