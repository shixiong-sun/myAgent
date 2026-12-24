"""Agent 注册表：从数据库加载「有哪些 Agent、能干什么、当前忙不忙」。

为什么选 Agent 用「运行数最少」而不是轮询：
    轮询不感知每个 Agent 的 max_concurrency，容易把同一个 Agent 压爆；
    按当前 running run 数排序，天然实现「能者多劳但不超载」。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, cast

import yaml
from sqlalchemy import case, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent.agents.capability import GENERAL_TASK
from agent.config.settings import get_settings
from agent.core.logging import get_logger
from agent.core.utils import utcnow
from agent.db.models import Agent, AgentRun
from agent.schemas.enums import AgentRunStatus, AgentStatus

logger = get_logger(__name__)

# 这些状态表示「现在不能派活」；busy 仍可以参与排队，由 max_concurrency 兜底
# 这两类 Agent 的执行都在「本机执行器」进程里：长连接断了就没人接活
_EXECUTOR_BACKED_TYPES = {"host", "executor"}

_UNAVAILABLE_STATUSES = {AgentStatus.OFFLINE.value, AgentStatus.ERROR.value}
# executor = 通过在线执行器调用确定性能力（不拉 CLI）；见 adapters/executor_capability.py
_VALID_ADAPTER_TYPES = {"cli", "http", "host", "executor"}

# host 型 Agent 依赖本机执行器长连接；没连上时给出的可操作原因（dispatcher 直接展示）
HOST_OFFLINE_REASON = "Agent Host 未连接（需在 Mac 上启动 xiaoxiao-executor）"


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
    # 权限上限：算出来的 allow_writes/allow_bash 必须与它取交（默认全否）
    permission_ceiling: dict[str, Any] = field(default_factory=dict)
    # 已占用的并发名额（数据库里的原子计数快照）
    active_runs: int = 0

    @property
    def ceiling_writes(self) -> bool:
        """该 Agent 是否允许写文件。

        空 ceiling（没配过）视为「不额外限制」，保持老数据/老测试的行为；
        一旦显式配了 permission_ceiling，缺省键就是 False（配置写了什么就是什么）。
        配置播种会把两个键都写全，所以生产环境的语义始终是显式的。
        """
        if not self.permission_ceiling:
            return True
        return bool(self.permission_ceiling.get("writes", False))

    @property
    def ceiling_bash(self) -> bool:
        """该 Agent 是否允许执行命令（语义同 ceiling_writes）。"""
        if not self.permission_ceiling:
            return True
        return bool(self.permission_ceiling.get("bash", False))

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
            permission_ceiling=dict(agent.permission_ceiling or {}),
            active_runs=int(agent.active_runs or 0),
        )


class AgentRegistry:
    """Agent 注册表。全进程一个实例（模块底部 agent_registry）。"""

    def __init__(
        self, session_factory: async_sessionmaker[AsyncSession] | None = None
    ) -> None:
        """初始化空注册表；测试可以注入独立的 session 工厂。"""
        self._agents: dict[str, AgentRecord] = {}
        self._session_factory = session_factory
        # capability → 上次 pick 失败的可区分原因（目前只有 Host 未连接）
        self._unavailable_reasons: dict[str, str] = {}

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
        # 重新加载后旧的「为什么选不到」结论可能已经过期，清空重算
        self._unavailable_reasons.clear()
        logger.info("Agent 注册表已加载：%d 个", len(self._agents))
        return self.list_agents()

    def list_agents(self) -> list[AgentRecord]:
        """按 ID 排序列出全部 Agent。"""
        return sorted(self._agents.values(), key=lambda agent: agent.id)

    def has_eligible_candidate(self, capabilities: set[str]) -> bool:
        """判断是否存在在线且有能力的 Agent，不检查并发名额是否已满。"""
        matching = [
            agent
            for agent in self._agents.values()
            if agent.enabled and capabilities.intersection(agent.capabilities)
        ]
        host_blocked = any(
            agent.adapter_type in _EXECUTOR_BACKED_TYPES for agent in matching
        ) and not self._host_online()
        return any(
            (
                agent.status not in _UNAVAILABLE_STATUSES
                or (
                    agent.adapter_type in _EXECUTOR_BACKED_TYPES
                    and not host_blocked
                )
            )
            and not (
                host_blocked and agent.adapter_type in _EXECUTOR_BACKED_TYPES
            )
            for agent in matching
        )

    def get(self, agent_id: str) -> AgentRecord | None:
        """按 ID 取 Agent；不存在返回 None。"""
        return self._agents.get(agent_id)

    # ---------------------------------------------------------------- 健康
    async def health(self, agent_id: str) -> dict[str, Any] | None:
        """真正的健康检查：交给该 Agent 自己的适配器探测，结论写回数据库。

        为什么必须走适配器：
            只查「配置字段在不在」等于什么都没查 —— 配置里写着
            ``command: [claude, -p, {prompt}]`` 而服务器上根本没有 claude 时，
            旧实现会显示「注册信息完整，可以派发」，任务派下去才炸。
            CliAdapter.health() 会做 which + 可执行权限 + 白名单检查。

        Returns:
            检查结果；Agent 不存在时返回 None（路由层转 404）。
        """
        async with self._sessions()() as session:
            agent = await session.get(Agent, agent_id)
            if agent is None:
                return None

            record = AgentRecord.from_model(agent)
            ok, status, error = await self._probe(record)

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
            "detail": error or "适配器探测通过，可以派发",
        }

    async def _probe(self, record: AgentRecord) -> tuple[bool, str, str | None]:
        """探测一台 Agent 现在能不能接活，返回 (ok, status, 说明)。"""
        if not record.enabled:
            return False, AgentStatus.OFFLINE.value, "Agent 已禁用"
        if record.adapter_type not in _VALID_ADAPTER_TYPES:
            return (
                False,
                AgentStatus.ERROR.value,
                f"未知适配器类型：{record.adapter_type}",
            )

        from agent.agents.adapters import build_adapter

        try:
            adapter = build_adapter(record)
        except ValueError as exc:
            return False, AgentStatus.ERROR.value, f"构造适配器失败：{exc}"

        try:
            probe = await adapter.health()
        except Exception as exc:  # noqa: BLE001 - 探测异常本身就是结论
            logger.warning("Agent %s 健康探测异常：%s", record.id, exc)
            return False, AgentStatus.ERROR.value, f"健康探测异常：{exc}"

        ok = bool(probe.get("ok"))
        raw_status = str(probe.get("status") or "")
        detail = str(probe.get("detail") or "")
        if not ok:
            status = (
                AgentStatus.ERROR.value
                if raw_status == AgentStatus.ERROR.value
                else AgentStatus.OFFLINE.value
            )
            return False, status, detail or "适配器探测未通过"
        if record.active_runs >= record.max_concurrency:
            # 可达但名额已满：状态要如实说「忙」，否则前端会以为还能派活
            return True, AgentStatus.BUSY.value, detail or "并发已满"
        return True, AgentStatus.ONLINE.value, None

    # ---------------------------------------------------------------- 选人
    async def pick(
        self, capability: str, exclude: set[str] | None = None
    ) -> AgentRecord | None:
        """按能力挑一个最空闲的可用 Agent，并**原子抢占一个并发名额**。

        规则（与 ARCHITECTURE §7 一致）：
            enabled 且 status 不是 offline/error；
            host 型 Agent 还要求本机有在线执行器（没有长连接就没人接活）；
            能力包含 capability；
            抢到数据库里的并发名额才算选中（active_runs < max_concurrency）。

        为什么返回前就抢名额：
            旧实现是「先 count running、再插 run」——两个任务同时查都会看到 0，
            于是双双击中同一个 max_concurrency=1 的 Agent。
            现在抢占用条件 UPDATE，只有一个能拿到名额。

        Args:
            capability: 子任务需要的能力标签。
            exclude: 本次不参与选择的 Agent ID（例如刚失败、需要重新路由）。

        Returns:
            选中的 Agent（名额已占用，调用方必须在 run 结束后 release_slot）；
            没有可用者返回 None。失败原因若可区分，可用
            last_unavailable_reason(capability) 取到中文说明。
        """
        excluded = exclude or set()
        # 先按能力/启用/排除筛一遍（不看过期 status），用于判断「host 被跳过」是否是根因
        matching = [
            agent
            for agent in self._agents.values()
            if agent.id not in excluded
            and agent.enabled
            and capability in agent.capabilities
        ]
        # host 与 executor 两类都靠「本机执行器的长连接」活着：没连接 = 没人接活
        host_blocked = any(
            agent.adapter_type in _EXECUTOR_BACKED_TYPES for agent in matching
        ) and not self._host_online()

        # 执行器型 Agent 的 status 只是「上次探测的结论」，可能因为漏刷而陈旧；
        # 长连接在不在才是当下事实，所以这一类以连接状态为准。
        candidates = [
            agent
            for agent in matching
            if (
                agent.status not in _UNAVAILABLE_STATUSES
                or (
                    agent.adapter_type in _EXECUTOR_BACKED_TYPES
                    and not host_blocked
                )
            )
            and not (host_blocked and agent.adapter_type in _EXECUTOR_BACKED_TYPES)
        ]
        if not candidates:
            if host_blocked:
                self._unavailable_reasons[capability] = HOST_OFFLINE_REASON
            else:
                self._unavailable_reasons.pop(capability, None)
            return None

        # 排序规则（为什么是这个顺序）：
        #   1. 专才优先：带 general_task 的是兜底选手，只有当没有更窄的 Agent 能接时才用它。
        #      以前「查磁盘」被派给 hermes（通用 Agent，7 分 47 秒），
        #      而本机能力 Agent 只要 1 秒 —— 差别就在这个排序上。
        #   2. 最空闲者优先（运行数取库里真实值，快照可能滞后）。
        #   3. 并列按 ID 排序，保证结果稳定可复现。
        # 「是否还有名额」最终仍由 claim_slot 的条件 UPDATE 决定，不靠快照判断。
        running = await self._running_counts()
        for agent in sorted(
            candidates,
            key=lambda item: (
                1 if GENERAL_TASK in item.capabilities else 0,
                running.get(item.id, item.active_runs),
                item.id,
            ),
        ):
            if await self.claim_slot(agent.id, observed=running.get(agent.id, 0)):
                self._unavailable_reasons.pop(capability, None)
                return agent

        # 失败原因是并发已满，而不是 Host 没上线：不要给出误导性的提示
        self._unavailable_reasons.pop(capability, None)
        return None

    async def claim_slot(self, agent_id: str, observed: int = 0) -> bool:
        """原子抢占一个并发名额（数据库级，跨进程有效）。

        先用 observed（库里真实的 running run 数）把计数补齐，再条件 UPDATE：
        计数只会被"抬高"到真实值，永远不会因为一次读-写竞态被低估。
        这样老数据（计数还是 0）和进程被杀留下的漂移都能自愈。

        Args:
            agent_id: Agent ID。
            observed: 调用方刚查到的 running run 数（0 表示不校正）。

        Returns:
            True 表示抢到（active_runs 已 +1）；False 表示已满或 Agent 不存在。
        """
        async with self._sessions()() as session:
            if observed > 0:
                await session.execute(
                    update(Agent)
                    .where(Agent.id == agent_id, Agent.active_runs < observed)
                    .values(active_runs=observed)
                )
            result = await session.execute(
                update(Agent)
                .where(
                    Agent.id == agent_id,
                    Agent.active_runs < Agent.max_concurrency,
                )
                .values(active_runs=Agent.active_runs + 1)
            )
            await session.commit()
            claimed = int(getattr(result, "rowcount", 0) or 0) == 1
        if claimed:
            # 只同步内存快照（排序用）；真实判定始终看库里的条件 UPDATE
            record = self._agents.get(agent_id)
            if record is not None:
                record.active_runs = max(record.active_runs, observed) + 1
        return claimed

    async def release_slot(self, agent_id: str) -> None:
        """释放一个并发名额（幂等；计数不会降到 0 以下）。"""
        async with self._sessions()() as session:
            await session.execute(
                update(Agent)
                .where(Agent.id == agent_id)
                .values(
                    active_runs=case(
                        (Agent.active_runs > 0, Agent.active_runs - 1),
                        else_=0,
                    )
                )
            )
            await session.commit()
        record = self._agents.get(agent_id)
        if record is not None and record.active_runs > 0:
            record.active_runs -= 1

    async def sync_active_runs(self) -> int:
        """按 running 的 AgentRun 重算每个 Agent 的名额占用（启动对账用）。

        进程被杀时来不及 release，计数会漂移（僵尸名额），
        重启后必须用真实运行记录校正，否则并发名额会永远少几个。

        Returns:
            被校正的 Agent 数量。
        """
        counts = await self._running_counts()
        fixed = 0
        async with self._sessions()() as session:
            rows = list((await session.scalars(select(Agent))).all())
            for row in rows:
                expected = counts.get(row.id, 0)
                if int(row.active_runs or 0) != expected:
                    row.active_runs = expected
                    fixed += 1
            await session.commit()
        if fixed:
            logger.warning("启动对账：校正了 %d 个 Agent 的并发名额计数", fixed)
        return fixed

    def last_unavailable_reason(self, capability: str) -> str | None:
        """取上次 pick(capability) 失败时「为什么全被跳过」的中文原因。

        目前覆盖 host 型 Agent 因本机执行器未连接被跳过的场景；
        能力不匹配、并发已满等其它原因返回 None，由调用方给通用错误。
        """
        return self._unavailable_reasons.get(capability)

    @staticmethod
    def _host_online() -> bool:
        """是否有在线 Agent Host（执行器通过 /ws/executor 长连接在线）。"""
        from agent.services.registry import registry as device_registry

        return bool(device_registry.list())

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


def load_local_agent_entries(path: Path | None = None) -> list[dict[str, Any]]:
    """读取本机 Agent 配置（config/agents.local.yaml）的 agents 列表。

    这份文件只有执行器侧存在：它写真正的 command，云端完全不需要。
    文件缺失（例如云端部署）时返回空列表，由调用方回退到主配置。
    """
    return _load_config_entries(path or get_settings().agent_config_local_file)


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


def _ceiling(value: Any) -> dict[str, bool]:
    """解析 permission_ceiling 配置，只保留 writes / bash 两个布尔开关。

    缺省（没写或写错）= 两个都是 False：宁可不给权限，也不能因为配置手滑
    让一个通用 Agent 拿到写文件/跑命令的能力。
    """
    if not isinstance(value, dict):
        return {"writes": False, "bash": False}
    return {
        "writes": value.get("writes") is True,
        "bash": value.get("bash") is True,
    }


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
        permission_ceiling = _ceiling(entry.get("permission_ceiling"))
        # 显式 enabled 才覆盖：默认不动 enabled（那是用户与健康检查的状态），
        # 但配置里写 enabled: false 是刻意表达「这条不该被调度」，必须生效。
        raw_enabled = entry.get("enabled")
        explicit_enabled = raw_enabled if isinstance(raw_enabled, bool) else None

        agent = existing.get(agent_id)
        if agent is None:
            session.add(
                Agent(
                    id=agent_id,
                    name=name,
                    adapter_type=adapter_type,
                    capabilities=capabilities,
                    config=agent_config,
                    enabled=True if explicit_enabled is None else explicit_enabled,
                    status=AgentStatus.UNKNOWN.value,
                    max_concurrency=max_concurrency,
                    timeout_seconds=timeout_seconds,
                    permission_ceiling=permission_ceiling,
                )
            )
        else:
            agent.name = name
            agent.adapter_type = adapter_type
            agent.capabilities = capabilities
            agent.config = agent_config
            agent.max_concurrency = max_concurrency
            agent.timeout_seconds = timeout_seconds
            agent.permission_ceiling = permission_ceiling
            if explicit_enabled is not None:
                agent.enabled = explicit_enabled
            agent.updated_at = utcnow()
            # 刻意不动 status / last_health_at / last_error
        seeded += 1

    await session.commit()
    logger.info("Agent 配置播种完成：%d 个（来自 %s）", seeded, path)
    return seeded


# 全进程单例：API 路由、调度器都往这里取
agent_registry = AgentRegistry()
