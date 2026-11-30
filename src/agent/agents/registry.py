"""Agent 注册表：从数据库加载「有哪些 Agent、能干什么、当前忙不忙」。

为什么选 Agent 用「运行数最少」而不是轮询：
    轮询不感知每个 Agent 的 max_concurrency，容易把同一个 Agent 压爆；
    按当前 running run 数排序，天然实现「能者多劳但不超载」。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, cast

import yaml
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent.config.settings import get_settings
from agent.core.logging import get_logger
from agent.core.utils import utcnow
from agent.db.models import Agent, AgentRun
from agent.schemas.enums import AgentRunStatus, AgentStatus

logger = get_logger(__name__)

# 这些状态表示「现在不能派活」；busy 仍可以参与排队，由 max_concurrency 兜底
_UNAVAILABLE_STATUSES = {AgentStatus.OFFLINE.value, AgentStatus.ERROR.value}
_VALID_ADAPTER_TYPES = {"cli", "http", "host"}


@dataclass
class AgentRecord:
    """注册表里的 Agent 快照（与 ORM 对象解耦，避免会话关闭后属性失效）。"""

    id: str
    name: str
    adapter_type: str
    capabilities: list[str]
    config: dict[str, Any]
    enabled: bool
    status: str
    max_concurrency: int
    timeout_seconds: int
    last_health_at: datetime | None
    last_error: str | None

    @classmethod
    def from_model(cls, agent: Agent) -> AgentRecord:
        """从 ORM 行构造快照。"""
        return cls(
            id=agent.id,
            name=agent.name,
            adapter_type=agent.adapter_type,
            capabilities=list(agent.capabilities or []),
            config=dict(agent.config or {}),
            enabled=agent.enabled,
            status=agent.status,
            max_concurrency=agent.max_concurrency,
            timeout_seconds=agent.timeout_seconds,
            last_health_at=agent.last_health_at,
            last_error=agent.last_error,
        )


class AgentRegistry:
    """Agent 注册表。全进程一个实例（模块底部 agent_registry）。"""

    def __init__(
        self, session_factory: async_sessionmaker[AsyncSession] | None = None
    ) -> None:
        """初始化空注册表；测试可以注入独立的 session 工厂。"""
        self._agents: dict[str, AgentRecord] = {}
        self._session_factory = session_factory

    def _sessions(self) -> async_sessionmaker[AsyncSession]:
        """取 session 工厂（默认用全局懒加载工厂）。"""
        if self._session_factory is not None:
            return self._session_factory

        from agent.db.session import get_session_factory

        return get_session_factory()

    # ---------------------------------------------------------------- 加载
    async def load_from_db(self) -> list[AgentRecord]:
        """从数据库重新加载全部 Agent，返回加载后的列表。"""
        async with self._sessions()() as session:
            rows = list((await session.scalars(select(Agent).order_by(Agent.id))).all())
        self._agents = {row.id: AgentRecord.from_model(row) for row in rows}
        logger.info("Agent 注册表已加载：%d 个", len(self._agents))
        return self.list_agents()

    def list_agents(self) -> list[AgentRecord]:
        """按 ID 排序列出全部 Agent。"""
        return sorted(self._agents.values(), key=lambda agent: agent.id)

    def get(self, agent_id: str) -> AgentRecord | None:
        """按 ID 取 Agent；不存在返回 None。"""
        return self._agents.get(agent_id)

    # ---------------------------------------------------------------- 健康
    async def health(self, agent_id: str) -> dict[str, Any] | None:
        """检查 Agent 注册信息是否完整，并把结论写回数据库。

        B1 先做「注册信息」级别的检查（配置是否完整、是否启用）；
        真正的进程连通性由 B2 的适配器 health() 补充。

        Returns:
            检查结果；Agent 不存在时返回 None（路由层转 404）。
        """
        async with self._sessions()() as session:
            agent = await session.get(Agent, agent_id)
            if agent is None:
                return None

            record = AgentRecord.from_model(agent)
            ok, status, error = self._check_registration(record)
            if ok and record.status == AgentStatus.BUSY.value:
                # 正在忙的 Agent 不要因为一次健康检查被误标成空闲
                status = AgentStatus.BUSY.value

            now = utcnow()
            agent.status = status
            agent.last_health_at = now
            agent.last_error = error
            agent.updated_at = now
            await session.commit()

            updated = AgentRecord.from_model(agent)

        self._agents[agent_id] = updated
        return {
            "id": updated.id,
            "ok": ok,
            "status": updated.status,
            "last_health_at": now.isoformat(),
            "last_error": updated.last_error,
            "detail": "注册信息完整，可以派发" if ok else (error or "健康检查未通过"),
        }

    @staticmethod
    def _check_registration(record: AgentRecord) -> tuple[bool, str, str | None]:
        """检查注册信息是否足以派发，返回 (是否通过, 状态, 错误说明)。"""
        if not record.enabled:
            return False, AgentStatus.OFFLINE.value, "Agent 已禁用"

        if record.adapter_type == "cli":
            if not record.config.get("command"):
                return False, AgentStatus.ERROR.value, "缺少 config.command（CLI 命令模板）"
        elif record.adapter_type == "http":
            if not record.config.get("endpoint"):
                return False, AgentStatus.ERROR.value, "缺少 config.endpoint（HTTP 地址）"
        elif record.adapter_type == "host":
            # Host 走执行器长连接，连接状态在 B2 的适配器里检查
            pass
        else:
            return (
                False,
                AgentStatus.ERROR.value,
                f"未知适配器类型：{record.adapter_type}",
            )

        return True, AgentStatus.ONLINE.value, None

    # ---------------------------------------------------------------- 选人
    async def pick(
        self, capability: str, exclude: set[str] | None = None
    ) -> AgentRecord | None:
        """按能力挑一个最空闲的可用 Agent。

        规则（与 ARCHITECTURE §7 一致）：
            enabled 且 status 不是 offline/error；
            能力包含 capability；
            当前 running run 数 < max_concurrency；
            运行数最少者优先，并列时按 ID 排序保证结果稳定。

        Args:
            capability: 子任务需要的能力标签。
            exclude: 本次不参与选择的 Agent ID（例如刚失败、需要重新路由）。

        Returns:
            选中的 Agent；没有可用者返回 None。
        """
        excluded = exclude or set()
        candidates = [
            agent
            for agent in self._agents.values()
            if agent.id not in excluded
            and agent.enabled
            and agent.status not in _UNAVAILABLE_STATUSES
            and capability in agent.capabilities
        ]
        if not candidates:
            return None

        running = await self._running_counts()
        available = [
            agent
            for agent in candidates
            if running.get(agent.id, 0) < agent.max_concurrency
        ]
        if not available:
            return None
        return min(available, key=lambda agent: (running.get(agent.id, 0), agent.id))

    async def _running_counts(self) -> dict[str, int]:
        """当前每个 Agent 的 running run 数。"""
        async with self._sessions()() as session:
            rows = await session.execute(
                select(AgentRun.agent_id, func.count(AgentRun.id))
                .where(AgentRun.status == AgentRunStatus.RUNNING.value)
                .group_by(AgentRun.agent_id)
            )
            return {str(agent_id): int(count) for agent_id, count in rows.all()}


# ---------------------------------------------------------------- 配置播种


def _load_config_entries(path: Path) -> list[dict[str, Any]]:
    """读取 agents.yaml 里的 agents 列表；文件缺失或格式错误时返回空列表。"""
    if not path.exists():
        logger.warning("Agent 配置文件不存在，跳过播种：%s", path)
        return []
    try:
        raw: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        logger.warning("Agent 配置文件读取失败，跳过播种：%s（%s）", path, exc)
        return []
    if not isinstance(raw, dict):
        logger.warning("Agent 配置格式错误（顶层必须是对象），跳过播种：%s", path)
        return []
    entries = raw.get("agents")
    if not isinstance(entries, list):
        logger.warning("Agent 配置缺少 agents 列表，跳过播种：%s", path)
        return []
    return [cast("dict[str, Any]", entry) for entry in entries if isinstance(entry, dict)]


def load_agent_entries(path: Path | None = None) -> list[dict[str, Any]]:
    """读取 agents.yaml 的 agents 列表（注册表播种与 Host 侧共用）。"""
    return _load_config_entries(path or get_settings().agent_config_file)


def _str_list(value: Any) -> list[str]:
    """把配置里的列表转成去空白的字符串列表。"""
    if not isinstance(value, list):
        return []
    result: list[str] = []
    for item in value:
        text = str(item).strip()
        if text:
            result.append(text)
    return result


def _positive_int(value: Any, default: int) -> int:
    """解析正整数配置；非法值退回默认值。"""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default


async def seed_agents_from_config(
    session: AsyncSession,
    config_path: Path | None = None,
) -> int:
    """把 config/agents.yaml 幂等播种进 agents 表。

    已存在的 Agent：更新配置类字段（名称/能力/命令/并发/超时），
    但**不覆盖** enabled 与 status —— 那是用户和健康检查的状态，不能被启动重置。

    Returns:
        本次处理的配置条数。
    """
    path = config_path or get_settings().agent_config_file
    entries = _load_config_entries(path)
    if not entries:
        return 0

    settings = get_settings()
    rows = (await session.scalars(select(Agent))).all()
    existing = {agent.id: agent for agent in rows}

    seeded = 0
    for entry in entries:
        agent_id = str(entry.get("id") or "").strip()
        if not agent_id:
            logger.warning("Agent 配置缺少 id，已跳过：%s", entry)
            continue

        adapter_type = str(entry.get("adapter_type") or "cli").strip()
        if adapter_type not in _VALID_ADAPTER_TYPES:
            logger.warning(
                "Agent %s 的 adapter_type 非法（%s），已跳过", agent_id, adapter_type
            )
            continue

        raw_config = entry.get("config")
        agent_config = cast("dict[str, Any]", raw_config) if isinstance(raw_config, dict) else {}
        capabilities = _str_list(entry.get("capabilities"))
        name = str(entry.get("name") or agent_id)
        max_concurrency = _positive_int(entry.get("max_concurrency"), 1)
        timeout_seconds = _positive_int(
            entry.get("timeout_seconds"), settings.agent_timeout_seconds
        )

        agent = existing.get(agent_id)
        if agent is None:
            session.add(
                Agent(
                    id=agent_id,
                    name=name,
                    adapter_type=adapter_type,
                    capabilities=capabilities,
                    config=agent_config,
                    enabled=True,
                    status=AgentStatus.UNKNOWN.value,
                    max_concurrency=max_concurrency,
                    timeout_seconds=timeout_seconds,
                )
            )
        else:
            agent.name = name
            agent.adapter_type = adapter_type
            agent.capabilities = capabilities
            agent.config = agent_config
            agent.max_concurrency = max_concurrency
            agent.timeout_seconds = timeout_seconds
            agent.updated_at = utcnow()
            # 刻意不动 enabled / status / last_health_at / last_error
        seeded += 1

    await session.commit()
    logger.info("Agent 配置播种完成：%d 个（来自 %s）", seeded, path)
    return seeded


# 全进程单例：API 路由、调度器都往这里取
agent_registry = AgentRegistry()
