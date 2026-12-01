"""Agent 健康巡检：定时让每个 Agent 的适配器自检，结论写库。

为什么要定时跑，而不是「用户点开 Agent 页时才查」：
    - 点开才查 = 用户看到的是「上一次有人点开时」的状态，不是现在；
    - 派任务时的 choose 依赖 agent.status，状态过期会让调度器选中一个
      早就不可用的 Agent（例如服务器上 claude 被卸载了）。

为什么放在后台循环而不是接口里：
    一次 CLI Agent 的健康检查要 which + stat + 白名单校验，
    放在 GET /api/agents 里会让列表接口变慢，而且手机端轮询会把它放大 N 倍。
"""

from __future__ import annotations

import asyncio

from agent.agents.registry import AgentRegistry, agent_registry
from agent.config.settings import get_settings
from agent.core.logging import get_logger

logger = get_logger(__name__)


class HealthScheduler:
    """按固定间隔巡检全部 Agent（单进程一个实例）。"""

    def __init__(self) -> None:
        """初始化空的循环任务句柄。"""
        self._task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()

    async def start(self) -> None:
        """启动巡检循环；`HEALTH_CHECK_INTERVAL_SECONDS=0` 表示关闭。"""
        interval = get_settings().health_check_interval_seconds
        if interval <= 0:
            logger.info("Agent 健康巡检已关闭（HEALTH_CHECK_INTERVAL_SECONDS=0）")
            return
        if self._task is not None and not self._task.done():
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._loop(interval), name="agent-health-loop")
        logger.info("Agent 健康巡检已启动：每 %s 秒一次", interval)

    async def stop(self) -> None:
        """停止巡检循环（幂等）。"""
        self._stop.set()
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def _loop(self, interval: int) -> None:
        """定时跑一轮；单次失败只记日志，不让循环退出。"""
        while not self._stop.is_set():
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 巡检崩了不该带走服务
                logger.warning("Agent 健康巡检异常：%s", exc)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=interval)
            except asyncio.TimeoutError:
                continue

    @staticmethod
    async def run_once(registry: AgentRegistry | None = None) -> dict[str, str]:
        """对全部 Agent 跑一次健康检查，返回 {agent_id: status}。"""
        target = registry or agent_registry
        results: dict[str, str] = {}
        for record in target.list_agents():
            try:
                outcome = await target.health(record.id)
            except Exception as exc:  # noqa: BLE001 - 单个 Agent 失败不影响其它
                logger.warning("Agent %s 健康检查失败：%s", record.id, exc)
                continue
            if outcome is not None:
                results[record.id] = str(outcome.get("status"))
        return results


# 全进程单例：lifespan 里启停
health_scheduler = HealthScheduler()
