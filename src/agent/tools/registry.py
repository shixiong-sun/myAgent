"""工具注册中心（阶段 6）：统一注册 / 参数校验 / 权限 / 日志 / 异常 / 结果。

为什么不直接落库：
    工具中心是零依赖的纯 Python 组件，单测不需要数据库。调用日志写进内存环形
    缓冲（最近 N 条），生产侧通过 on_invoke 回调把它接到 event_store / execution_logs。
    这样「统一日志」有落地，又不把工具中心和数据库绑死。

权限口径（与 Agent 三层权限一致）：
    - 工具声明 requires_write / requires_bash；
    - 调用上下文 ToolContext 给出 allow_writes / allow_bash；
    - 任何一层说不行就拒绝（ToolError），且拒绝也记日志。
"""

from __future__ import annotations

import asyncio
import inspect
import time
from collections import deque
from typing import Any

from agent.core.logging import get_logger
from agent.core.utils import utcnow
from agent.tools.base import Tool, ToolContext, ToolError, ToolResult, ToolSpec

logger = get_logger(__name__)

MAX_LOG_ENTRIES = 500


class ToolRegistry:
    """进程内工具注册表 + 调用入口。"""

    def __init__(self) -> None:
        """初始化空注册表与日志缓冲。"""
        self._tools: dict[str, tuple[ToolSpec, Any]] = {}
        self._logs: deque[dict[str, Any]] = deque(maxlen=MAX_LOG_ENTRIES)
        # 后台回调任务持引用，避免被 GC 提前回收
        self._pending: set[asyncio.Future[Any]] = set()
        # 可选：外部把日志接到 event_store / 数据库
        self.on_invoke: Any | None = None

    def register(
        self,
        spec: ToolSpec,
        handler: Any,
    ) -> None:
        """注册一个工具（同名覆盖，记 warning）。"""
        if spec.name in self._tools:
            logger.warning("工具重复注册，已覆盖：%s", spec.name)
        self._tools[spec.name] = (spec, handler)

    def register_tool(self, tool: Tool) -> None:
        """注册一个 Tool 实例（声明与实现都在类里）。"""
        self.register(tool.spec(), tool.invoke)

    def unregister(self, name: str) -> bool:
        """注销工具，返回是否真的删了。"""
        return self._tools.pop(name, None) is not None

    def get(self, name: str) -> ToolSpec | None:
        """取工具声明，不存在返回 None。"""
        entry = self._tools.get(name)
        return entry[0] if entry else None

    def catalog(self) -> list[dict[str, Any]]:
        """工具清单（给模型看的说明书 + 给 API 展示）。"""
        return [
            {
                "name": spec.name,
                "description": spec.description,
                "kind": spec.kind,
                "parameters": dict(spec.parameters),
                "risk_level": spec.risk_level,
                "requires_write": spec.requires_write,
                "requires_bash": spec.requires_bash,
            }
            for spec, _ in sorted(self._tools.values(), key=lambda item: item[0].name)
        ]

    async def invoke(
        self,
        name: str,
        params: dict[str, Any] | None = None,
        context: ToolContext | None = None,
    ) -> ToolResult:
        """统一调用入口：校验存在性 → 参数 → 权限 → 执行 → 统一异常 → 记日志。"""
        params = dict(params or {})
        context = context or ToolContext()
        started = time.monotonic()
        spec_entry = self._tools.get(name)
        if spec_entry is None:
            return self._finish(
                name, params, context, started,
                ToolResult(ok=False, error=f"工具不存在：{name}"),
            )
        spec, handler = spec_entry

        try:
            self._validate_params(spec, params)
            self._check_permissions(spec, context)
            result = handler(params, context)
            if inspect.isawaitable(result):
                result = await result
            if not isinstance(result, ToolResult):
                result = ToolResult(ok=True, output=str(result))
        except ToolError as exc:
            result = ToolResult(ok=False, error=str(exc))
        except asyncio.TimeoutError:
            result = ToolResult(ok=False, error=f"工具超时（{spec.timeout_seconds}s）")
        except Exception as exc:  # noqa: BLE001 - 工具异常绝不外泄
            logger.warning("工具 %s 执行异常：%s", name, exc)
            result = ToolResult(ok=False, error=f"工具执行异常：{exc}")

        result.meta.setdefault("tool", name)
        result.meta.setdefault("kind", spec.kind)
        return self._finish(name, params, context, started, result)

    def _validate_params(self, spec: ToolSpec, params: dict[str, Any]) -> None:
        """参数校验：声明里的必填参数（说明不带 optional: 前缀的）必须给。"""
        # 约定：说明以 "可选" 开头的是可选参数，其余必填
        for key, desc in spec.parameters.items():
            if desc.startswith("可选") and key not in params:
                continue
            if key not in params or params[key] is None or params[key] == "":
                raise ToolError(f"工具 {spec.name} 缺少必填参数：{key}")

    @staticmethod
    def _check_permissions(spec: ToolSpec, context: ToolContext) -> None:
        """权限校验：写/命令两路独立，任一不满足就拒绝。"""
        if spec.risk_level not in {"low", "medium", "high"}:
            raise ToolError(f"工具 {spec.name} 的风险等级无效：{spec.risk_level}")
        if spec.requires_write and not context.allow_writes:
            raise ToolError(f"工具 {spec.name} 需要写权限（allow_writes）")
        if spec.requires_bash and not context.allow_bash:
            raise ToolError(f"工具 {spec.name} 需要命令权限（allow_bash）")
        if spec.risk_level == "high" and not context.allow_high_risk:
            raise ToolError(f"工具 {spec.name} 属于高风险操作，需要服务端审批授权")

    def _finish(
        self,
        name: str,
        params: dict[str, Any],
        context: ToolContext,
        started: float,
        result: ToolResult,
    ) -> ToolResult:
        """补耗时、记日志（含失败）、触发外部回调。"""
        result.duration_ms = int((time.monotonic() - started) * 1000)
        entry = {
            "at": utcnow().isoformat(),
            "tool": name,
            "source": context.source,
            "ok": result.ok,
            "error": result.error,
            "duration_ms": result.duration_ms,
            # 参数只记键（值可能含敏感信息）
            "param_keys": sorted(params),
        }
        self._logs.append(entry)
        if self.on_invoke is not None:
            try:
                callback = self.on_invoke(entry)
                if inspect.isawaitable(callback):
                    # 后台回调不阻塞调用方（失败只记日志）
                    future = asyncio.ensure_future(callback)
                    self._pending.add(future)
                    future.add_done_callback(self._pending.discard)
            except Exception as exc:  # noqa: BLE001
                logger.warning("工具日志回调失败：%s", exc)
        return result

    def logs(self, limit: int = 50) -> list[dict[str, Any]]:
        """最近的调用日志（新→旧）。"""
        return list(reversed(self._logs))[:limit]


# 全进程单例
tool_registry = ToolRegistry()
