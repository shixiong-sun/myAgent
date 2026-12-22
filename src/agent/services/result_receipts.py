"""Agent 终态结果云端 Inbox 与恢复对账。

职责（Phase 2，云端）：
    1. 收到 `agent.completed` / `agent.failed` 后，先在一个事务里写入持久化回执
       `agent_result_receipts`（按 result_id 去重、run_id 唯一防冲突终态）；
    2. 只有回执事务提交后，WebSocket 路由才发送 `agent.result_ack` 并唤醒
       `AgentRunBroker` 的实时等待者；
    3. 重复投递（同 result_id 同 payload）只累加 duplicate_count，不重复写业务；
       同 result_id 不同 payload、同 run 不同 result_id 一律拒绝且不 ACK；
    4. 云端重启 / 等待者已消失时，回执仍保留并可由 `reconcile_pending_receipts`
       重放到既有的 run/subtask 收尾路径（不是「有回执就算任务成功」——仍然走
       AgentResult 翻译 + 交付验收 + 子任务状态机）。

投递语义：at-least-once + 按稳定 result_id 幂等；不声称网络层 exactly-once。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from agent.config.settings import get_settings
from agent.core.logging import get_logger
from agent.core.utils import utcnow
from agent.db.models import AgentResultReceipt, AgentRun, Subtask, Task
from agent.schemas.enums import AgentRunStatus, SubtaskStatus, TaskStatus
from agent.schemas.messages import AgentCompletedPayload, AgentFailedPayload

logger = get_logger(__name__)

_OPEN_RUN_STATUSES = {
    AgentRunStatus.PENDING.value,
    AgentRunStatus.RUNNING.value,
}


@dataclass(slots=True)
class ReceiptDecision:
    """一次终态结果接收的判定结果。"""

    accepted: bool
    duplicate: bool = False
    reason: str = ""
    result_id: str = ""
    run_id: str = ""
    task_id: str = ""
    subtask_id: str | None = None
    agent_id: str | None = None
    device_id: str = ""
    status: str = ""
    message_type: str = ""
    payload: dict[str, Any] | None = None
    duplicate_count: int = 0


def _canonical(payload: Any) -> str:
    """把 payload 规范化为可比较字符串（键顺序无关，兼容 JSON 往返）。"""
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)


def _snapshot(receipt: AgentResultReceipt) -> dict[str, Any]:
    """把 ORM 回执转成脱离 session 的普通 dict。"""
    return {
        "result_id": receipt.result_id,
        "run_id": receipt.run_id,
        "task_id": receipt.task_id,
        "subtask_id": receipt.subtask_id,
        "agent_id": receipt.agent_id,
        "device_id": receipt.device_id,
        "status": receipt.status,
        "message_type": receipt.message_type,
        "payload": dict(receipt.payload or {}),
        "received_at": receipt.received_at,
        "duplicate_count": int(receipt.duplicate_count or 0),
        "last_duplicate_at": receipt.last_duplicate_at,
        "acked_at": receipt.acked_at,
        "reconciled_at": receipt.reconciled_at,
        "reconcile_error": receipt.reconcile_error,
    }


class ResultReceiptService:
    """终态结果回执仓储与判定（可注入 session 工厂，方便测试隔离库）。"""

    def __init__(self, session_factory: Any | None = None) -> None:
        """session_factory 留空使用全局 session 工厂。"""
        self._session_factory = session_factory

    def _factory(self) -> Any:
        if self._session_factory is not None:
            return self._session_factory
        from agent.db.session import get_session_factory

        return get_session_factory()

    async def _expected_device(
        self,
        session: Any,
        run_id: str,
        existing: AgentResultReceipt | None,
        broker_device: str | None,
    ) -> str | None:
        """解析「这次 run 被指派给哪台设备」。

        顺序：broker 实时等待者（最权威）→ 已有回执记录的设备 → agent_runs.device_id。
        """
        if broker_device:
            return broker_device
        if existing is not None:
            return existing.device_id
        run = await session.get(AgentRun, run_id)
        if run is not None:
            device_id = run.device_id
            return str(device_id) if isinstance(device_id, str) and device_id else None
        return None

    async def accept_terminal_result(
        self,
        *,
        result_id: str,
        run_id: str,
        task_id: str,
        subtask_id: str | None,
        agent_id: str | None,
        device_id: str,
        status: str,
        message_type: str,
        payload: dict[str, Any],
        broker_device: str | None = None,
    ) -> ReceiptDecision:
        """按 result_id 幂等写入回执；返回是否接受（接受才允许 ACK / 结算）。"""
        if not result_id or not run_id:
            return ReceiptDecision(
                accepted=False,
                reason="缺少 result_id 或 run_id",
                result_id=result_id,
                run_id=run_id,
            )
        if status not in {"completed", "failed"}:
            return ReceiptDecision(
                accepted=False,
                reason=f"未知终态状态：{status}",
                result_id=result_id,
                run_id=run_id,
            )

        factory = self._factory()
        async with factory() as session:
            existing = await session.get(AgentResultReceipt, result_id)
            expected = await self._expected_device(
                session, run_id, existing, broker_device
            )
            if expected and expected != device_id:
                logger.warning(
                    "终态结果来源设备不符，拒绝：result=%s run=%s 期望=%s 实际=%s",
                    result_id,
                    run_id,
                    expected,
                    device_id,
                )
                return ReceiptDecision(
                    accepted=False,
                    reason="来源设备与指派设备不符",
                    result_id=result_id,
                    run_id=run_id,
                )
            if expected is None:
                # 没有任何归属证据（例如 run 行不存在）。仍落回执留档，但明确告警。
                logger.warning(
                    "无法核验终态结果的指派设备（无 broker 等待者且无 run/回执记录）："
                    "result=%s run=%s device=%s",
                    result_id,
                    run_id,
                    device_id,
                )

            if existing is not None:
                return await self._handle_existing(
                    session, existing, payload, device_id
                )

            # F6：历史终态可能由超时/取消/旧执行器路径写入，未必存在 Receipt。
            # 只有当新 result_id 的内容与已持久化 AgentRun 终态完全一致时才允许
            # ACK（业务结果已有 durable owner）；不同结果必须拒绝，不能制造第二个终态。
            run_row = await session.get(AgentRun, run_id)
            if run_row is not None and run_row.status not in _OPEN_RUN_STATUSES:
                from agent.agents.adapters.host import _result_from_payload

                incoming_default = (
                    AgentRunStatus.COMPLETED
                    if status == "completed"
                    else AgentRunStatus.FAILED
                )
                incoming = _result_from_payload(
                    payload,
                    default_status=incoming_default,
                    error=str(payload.get("error") or "") or None,
                )
                stored_meta = dict(run_row.meta or {})
                incoming_meta = dict(incoming.meta or {})
                stored_artifacts = stored_meta.pop("artifacts", []) or []
                incoming_meta.pop("artifacts", None)
                incoming_artifacts = list(incoming.artifacts or [])
                raw_meta_artifacts = (incoming.meta or {}).get("artifacts")
                if isinstance(raw_meta_artifacts, list):
                    incoming_artifacts.extend(str(item) for item in raw_meta_artifacts)
                same_terminal = (
                    incoming.status.value == run_row.status
                    and incoming.output[:200_000] == (run_row.output or "")
                    and (incoming.error[:4000] if incoming.error else None) == run_row.error
                    and incoming.exit_code == run_row.exit_code
                    and incoming.external_run_id == run_row.external_run_id
                    and _canonical(incoming_meta) == _canonical(stored_meta)
                    and sorted(incoming_artifacts) == sorted(
                        str(item) for item in stored_artifacts
                    )
                )
                if same_terminal:
                    logger.info(
                        "终态结果与历史 AgentRun 完全一致，按已持久化结果接受并 ACK："
                        "result=%s run=%s status=%s",
                        result_id,
                        run_id,
                        run_row.status,
                    )
                    return ReceiptDecision(
                        accepted=True,
                        duplicate=True,
                        reason="历史 AgentRun 已持久化相同终态结果",
                        result_id=result_id,
                        run_id=run_id,
                        task_id=run_row.task_id,
                        subtask_id=run_row.subtask_id,
                        agent_id=run_row.agent_id,
                        device_id=device_id,
                        status=status,
                        message_type=message_type,
                        payload=dict(payload),
                        duplicate_count=0,
                    )
                logger.error(
                    "拒绝与历史终态冲突的新结果：result=%s run=%s stored_status=%s incoming_status=%s",
                    result_id,
                    run_id,
                    run_row.status,
                    incoming.status.value,
                )
                return ReceiptDecision(
                    accepted=False,
                    reason="该 run 已有不同的历史终态结果",
                    result_id=result_id,
                    run_id=run_id,
                    task_id=run_row.task_id,
                    subtask_id=run_row.subtask_id,
                    agent_id=run_row.agent_id,
                    device_id=device_id,
                    status=status,
                    message_type=message_type,
                )

            conflict = await session.scalar(
                select(AgentResultReceipt).where(AgentResultReceipt.run_id == run_id)
            )
            if conflict is not None:
                logger.warning(
                    "同一 run 出现第二个冲突终态结果，拒绝：run=%s 已有 result=%s 新 result=%s",
                    run_id,
                    conflict.result_id,
                    result_id,
                )
                return ReceiptDecision(
                    accepted=False,
                    reason="同一 run 已存在其他终态结果",
                    result_id=result_id,
                    run_id=run_id,
                )

            receipt = AgentResultReceipt(
                result_id=result_id,
                run_id=run_id,
                task_id=task_id or "",
                subtask_id=subtask_id,
                agent_id=agent_id,
                device_id=device_id,
                status=status,
                message_type=message_type,
                payload=dict(payload),
                received_at=utcnow(),
                duplicate_count=0,
            )
            # 终态 payload 本身不带 subtask/agent 归属：从 AgentRun 补齐，便于审计与恢复
            run_row = await session.get(AgentRun, run_id)
            if run_row is not None:
                receipt.task_id = task_id or run_row.task_id or ""
                receipt.subtask_id = subtask_id or run_row.subtask_id
                receipt.agent_id = agent_id or run_row.agent_id
            session.add(receipt)
            try:
                await session.commit()
            except IntegrityError:
                # 并发投递同一 result_id/run_id：回滚后按已存在记录重新判定
                await session.rollback()
                existing = await session.get(AgentResultReceipt, result_id)
                if existing is not None:
                    return await self._handle_existing(
                        session, existing, payload, device_id
                    )
                conflict = await session.scalar(
                    select(AgentResultReceipt).where(
                        AgentResultReceipt.run_id == run_id
                    )
                )
                return ReceiptDecision(
                    accepted=False,
                    reason=(
                        f"同一 run 已存在 other 终态结果：{conflict.result_id}"
                        if conflict is not None
                        else "回执写入冲突"
                    ),
                    result_id=result_id,
                    run_id=run_id,
                )
            snap = _snapshot(receipt)
            logger.info(
                "终态结果回执已持久化：result=%s run=%s task=%s status=%s device=%s",
                result_id,
                run_id,
                task_id,
                status,
                device_id,
            )
            return ReceiptDecision(
                accepted=True,
                duplicate=False,
                reason="created",
                result_id=snap["result_id"],
                run_id=snap["run_id"],
                task_id=snap["task_id"],
                subtask_id=snap["subtask_id"],
                agent_id=snap["agent_id"],
                device_id=snap["device_id"],
                status=snap["status"],
                message_type=snap["message_type"],
                payload=snap["payload"],
                duplicate_count=0,
            )

    async def _handle_existing(
        self,
        session: Any,
        existing: AgentResultReceipt,
        payload: dict[str, Any],
        device_id: str,
    ) -> ReceiptDecision:
        """已有同 result_id 回执：payload 一致按幂等重复 ACK，不一致按冲突拒绝。"""
        if _canonical(existing.payload) != _canonical(payload):
            logger.error(
                "同一 result_id 出现冲突 payload，拒绝（不覆盖原回执）：result=%s run=%s",
                existing.result_id,
                existing.run_id,
            )
            return ReceiptDecision(
                accepted=False,
                reason="同一 result_id 的 payload 与已持久化回执不一致",
                result_id=existing.result_id,
                run_id=existing.run_id,
            )
        if existing.device_id != device_id:
            logger.warning(
                "重复终态结果来自不同设备，拒绝：result=%s run=%s 原设备=%s 新设备=%s",
                existing.result_id,
                existing.run_id,
                existing.device_id,
                device_id,
            )
            return ReceiptDecision(
                accepted=False,
                reason="重复投递的来源设备与首次不一致",
                result_id=existing.result_id,
                run_id=existing.run_id,
            )
        existing.duplicate_count = int(existing.duplicate_count or 0) + 1
        existing.last_duplicate_at = utcnow()
        await session.commit()
        snap = _snapshot(existing)
        logger.info(
            "终态结果重复投递，幂等接受（将再次 ACK）：result=%s run=%s duplicates=%s",
            snap["result_id"],
            snap["run_id"],
            snap["duplicate_count"],
        )
        return ReceiptDecision(
            accepted=True,
            duplicate=True,
            reason="duplicate",
            result_id=snap["result_id"],
            run_id=snap["run_id"],
            task_id=snap["task_id"],
            subtask_id=snap["subtask_id"],
            agent_id=snap["agent_id"],
            device_id=snap["device_id"],
            status=snap["status"],
            message_type=snap["message_type"],
            payload=snap["payload"],
            duplicate_count=snap["duplicate_count"],
        )

    async def mark_acked(self, result_id: str) -> bool:
        """记录 ACK 已发送（best-effort；失败只影响观测，不影响已持久化回执）。"""
        factory = self._factory()
        async with factory() as session:
            receipt = await session.get(AgentResultReceipt, result_id)
            if receipt is None:
                return False
            receipt.acked_at = utcnow()
            await session.commit()
            return True

    async def mark_reconciled(self, result_id: str, error: str | None = None) -> bool:
        """标记回执的业务收尾已完成（或已确定无需改动业务状态）。"""
        factory = self._factory()
        async with factory() as session:
            receipt = await session.get(AgentResultReceipt, result_id)
            if receipt is None:
                return False
            receipt.reconciled_at = utcnow()
            receipt.reconcile_error = error
            await session.commit()
            return True

    async def mark_reconcile_error(self, result_id: str, error: str) -> bool:
        """记录本次恢复失败原因，但保留 reconciled_at 为空以便下一轮重试。"""
        factory = self._factory()
        async with factory() as session:
            receipt = await session.get(AgentResultReceipt, result_id)
            if receipt is None:
                return False
            receipt.reconcile_error = error
            await session.commit()
            return True

    async def mark_run_reconciled(self, run_id: str) -> int:
        """实时调度已把某 run 的结果写入业务表：把对应回执标成已收尾。"""
        factory = self._factory()
        async with factory() as session:
            receipts = (
                await session.scalars(
                    select(AgentResultReceipt).where(
                        AgentResultReceipt.run_id == run_id,
                        AgentResultReceipt.reconciled_at.is_(None),
                    )
                )
            ).all()
            if not receipts:
                return 0
            now = utcnow()
            for receipt in receipts:
                receipt.reconciled_at = now
                receipt.reconcile_error = None
            await session.commit()
            return len(receipts)

    async def get(self, result_id: str) -> dict[str, Any] | None:
        """按 result_id 读取回执快照。"""
        factory = self._factory()
        async with factory() as session:
            receipt = await session.get(AgentResultReceipt, result_id)
            return _snapshot(receipt) if receipt is not None else None

    async def pending_reconciliation(self, limit: int = 100) -> list[dict[str, Any]]:
        """读取等待业务收尾的回执（云端重启后恢复用），按接收时间排序。"""
        factory = self._factory()
        async with factory() as session:
            rows = (
                await session.scalars(
                    select(AgentResultReceipt)
                    .where(AgentResultReceipt.reconciled_at.is_(None))
                    .order_by(
                        AgentResultReceipt.received_at, AgentResultReceipt.result_id
                    )
                    .limit(max(1, min(limit, 1000)))
                )
            ).all()
            return [_snapshot(row) for row in rows]

    async def stats(self) -> dict[str, Any]:
        """回执观测指标：总数、重复次数、待恢复数、对账失败数、最老待恢复年龄。"""
        factory = self._factory()
        async with factory() as session:
            rows = (await session.scalars(select(AgentResultReceipt))).all()
            total = len(rows)
            duplicates = sum(int(row.duplicate_count or 0) for row in rows)
            pending = [row for row in rows if row.reconciled_at is None]
            failed = [row for row in pending if row.reconcile_error]
            oldest_age: float | None = None
            if pending:
                timestamps = [_as_aware(row.received_at) for row in pending]
                oldest = min(t for t in timestamps if t is not None)
                oldest_age = max(0.0, (utcnow() - oldest).total_seconds())
            return {
                "total": total,
                "duplicates": duplicates,
                "awaiting_reconciliation": len(pending),
                "reconciliation_failures": len(failed),
                "oldest_unreconciled_age_seconds": oldest_age,
            }


def _as_aware(value: datetime | None) -> datetime | None:
    """SQLite 读回的时间可能没有 tzinfo，统一补 UTC 再比较。"""
    if value is None:
        return None
    if value.tzinfo is None:
        from datetime import timezone

        return value.replace(tzinfo=timezone.utc)
    return value


# 全进程单例；测试可替换其 _session_factory 指向临时库
result_receipt_service = ResultReceiptService()


def _result_from_receipt(receipt: dict[str, Any]) -> Any:
    """用既有 Host 翻译逻辑把回执 payload 还原成 AgentResult。

    必须走 `_result_from_payload`：meta.status / meta.stopped=false 等语义
    （禁止重试、超时与取消区分）必须和实时链路完全一致。
    """
    from agent.agents.adapters.host import _result_from_payload

    payload = dict(receipt.get("payload") or {})
    default_status = (
        AgentRunStatus.COMPLETED
        if receipt.get("status") == "completed"
        else AgentRunStatus.FAILED
    )
    return _result_from_payload(
        payload,
        default_status=default_status,
        error=str(payload.get("error") or "") or None,
    )


async def reconcile_receipt(
    result_id: str,
    *,
    session_factory: Any | None = None,
    service: ResultReceiptService | None = None,
) -> bool:
    """把一条未收尾回执应用到 AgentRun/Subtask；返回本次是否完成/确定无需处理。

    安全边界：
        - broker 仍有实时等待者，或刚在实时链路结算过（recently_settled）时跳过，
          由实时协程负责业务收尾；
        - 找不到 AgentRun 或 run 已是终态（例如超时/取消）时不覆盖业务状态，
          只把回执标成已审阅并写明原因；
        - run 仍 open 时走 dispatcher 既有收尾路径：finish_run（审计 + 名额释放）
          + _finalize_subtask（交付验收 + 子任务状态机 + 事件）。
    """
    from agent.agents.adapters.host import agent_run_broker
    from agent.services.dispatcher import dispatcher

    svc = service or (
        ResultReceiptService(session_factory)
        if session_factory
        else result_receipt_service
    )
    receipt = await svc.get(result_id)
    if receipt is None:
        return False
    if receipt.get("reconciled_at") is not None:
        return True

    run_id = str(receipt["run_id"])

    # Phase 3：这条回执已经产生持久化重试意图时，由意图生命周期负责收尾
    from agent.services.retry_intents import ACTIVE_INTENT_STATUSES, RetryIntentService

    intents = RetryIntentService(session_factory or svc._factory())
    intent = await intents.get_by_result(result_id)
    if intent is not None:
        if intent["status"] in ACTIVE_INTENT_STATUSES:
            # 重试意图还没启动/还没走完（无可用 Agent、退避窗口未到、等待新 run 结果）：
            # 回执保持未收尾，绝不提前标成已处理；调度循环会继续推进。
            return True
        await svc.mark_reconciled(
            result_id,
            error=intent["error"] if intent["status"] == "aborted" else None,
        )
        return True

    if agent_run_broker.device_for(run_id) is not None:
        # 还有实时等待者，实时链路会结算；不要抢先写业务表
        return False
    if agent_run_broker.recently_settled(run_id):
        # 实时链路刚刚结算过该 run（例如重复投递到达时），避免并发重复收尾
        return False

    factory = session_factory or svc._factory()
    async with factory() as session:
        run = await session.get(AgentRun, run_id)
        run_status = run.status if run is not None else None
        run_info: dict[str, Any] | None = None
        state_allows_retry = False
        if run is not None:
            subtask = await session.get(Subtask, run.subtask_id)
            task = await session.get(Task, run.task_id)
            run_info = {
                "id": run.id,
                "subtask_id": run.subtask_id,
                "task_id": run.task_id,
                "agent_id": run.agent_id,
                "attempt": int(run.attempt or 1),
            }
            # 与 settle_recovered_result 的重试前提保持同一判据
            state_allows_retry = (
                subtask is not None
                and subtask.status == SubtaskStatus.RUNNING.value
                and task is not None
                and task.status == TaskStatus.RUNNING.value
            )

    if run is None:
        logger.warning(
            "回执恢复：未找到对应 AgentRun，暂不处理：result=%s run=%s task=%s",
            result_id,
            run_id,
            receipt.get("task_id"),
        )
        return False
    if run_status not in _OPEN_RUN_STATUSES:
        # F5：run 已终态但尚无重试意图——上一次结算可能在 finish_run 提交后、
        # decide 写库时失败。这里按原策略可重入地补做决策：只有「无需重试」或
        # 「重试意图已确认持久化」才允许把回执标记为 reconciled；decide 仍失败时
        # 保持未收尾并写 reconcile_error，下一轮对账再来。
        if result_id and run_info is not None and state_allows_retry:
            result = _result_from_receipt(receipt)
            if dispatcher._should_retry(result, run_info["attempt"]):
                try:
                    intent_id = await dispatcher._decide_recovered_retry(
                        task_id=run_info["task_id"],
                        subtask_id=run_info["subtask_id"],
                        run_id=run_info["id"],
                        result_id=result_id,
                        previous_agent_id=run_info["agent_id"],
                        source_attempt=run_info["attempt"],
                        result=result,
                        settings=get_settings(),
                        session_factory=factory,
                    )
                except Exception as exc:  # noqa: BLE001 - 保持可恢复，不吞状态
                    logger.exception(
                        "回执恢复：终态 run 的重试决策失败（保持未收尾）："
                        "result=%s run=%s error=%s",
                        result_id,
                        run_id,
                        exc,
                    )
                    try:
                        await svc.mark_reconcile_error(
                            result_id, f"重试决策失败（待重试）：{exc}"
                        )
                    except Exception:
                        logger.exception(
                            "回执恢复失败状态写库异常：result=%s", result_id
                        )
                    return False
                if intent_id is not None:
                    logger.info(
                        "回执恢复：终态 run 已补做重试决策并持久化意图："
                        "result=%s run=%s intent=%s",
                        result_id,
                        run_id,
                        intent_id,
                    )
                    # 意图可能已被生命周期推进到 done/aborted（并发场景）：按意图状态收尾
                    refreshed = await intents.get_by_result(result_id)
                    if refreshed is not None and refreshed["status"] in ACTIVE_INTENT_STATUSES:
                        return True
                    await svc.mark_reconciled(
                        result_id,
                        error=(
                            refreshed["error"]
                            if refreshed is not None and refreshed["status"] == "aborted"
                            else None
                        ),
                    )
                    return True
        logger.info(
            "回执恢复：run 已是终态 %s，不覆盖业务状态：result=%s run=%s",
            run_status,
            result_id,
            run_id,
        )
        await svc.mark_reconciled(
            result_id, error=f"run 已终态（{run_status}），未覆盖业务状态"
        )
        return True

    result = _result_from_receipt(receipt)
    try:
        outcome = await dispatcher.settle_recovered_result(
            run_id, result, session_factory=factory, result_id=result_id
        )
    except Exception as exc:  # noqa: BLE001 - 单条恢复失败不能打死对账循环
        logger.exception(
            "回执恢复失败：result=%s run=%s task=%s error=%s",
            result_id,
            run_id,
            receipt.get("task_id"),
            exc,
        )
        try:
            await svc.mark_reconcile_error(
                result_id, f"恢复失败（业务收尾或重试决策待重试）：{exc}"
            )
        except Exception:
            logger.exception("回执恢复失败状态写库异常：result=%s", result_id)
        return False
    if not outcome.applied:
        logger.warning(
            "回执恢复未生效（run 状态已变化：%s）：result=%s run=%s",
            outcome.reason,
            result_id,
            run_id,
        )
        return False
    if outcome.retry_intent_id is not None:
        # 已持久化重试意图：回执保持未收尾（由意图启动/完成/作废时再标记），
        # 这样「设备离线 / 无可用 Agent」期间它仍是可恢复状态。
        logger.info(
            "回执恢复：已决定按原规则重试并持久化意图：result=%s run=%s intent=%s",
            result_id,
            run_id,
            outcome.retry_intent_id,
        )
        return True
    await svc.mark_reconciled(result_id)
    logger.info(
        "回执恢复已应用业务收尾：result=%s run=%s task=%s status=%s",
        result_id,
        run_id,
        receipt.get("task_id"),
        receipt.get("status"),
    )
    return True


async def reconcile_pending_receipts(
    session_factory: Any | None = None, limit: int = 50
) -> int:
    """对账一轮：处理所有待收尾回执，返回本轮完成数。"""
    svc = (
        ResultReceiptService(session_factory)
        if session_factory
        else result_receipt_service
    )
    try:
        pending = await svc.pending_reconciliation(limit=limit)
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取待恢复终态回执失败：%s", exc)
        return 0
    done = 0
    for receipt in pending:
        try:
            if await reconcile_receipt(
                receipt["result_id"], session_factory=session_factory, service=svc
            ):
                done += 1
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "终态回执对账异常：result=%s error=%s", receipt["result_id"], exc
            )
    return done


def parse_terminal_payload(
    message_type: str, payload: dict[str, Any]
) -> tuple[Any, str]:
    """按消息类型校验终态 payload，返回 (模型实例, status)。"""
    if message_type == "agent.completed":
        completed_model = AgentCompletedPayload.model_validate(payload)
        return completed_model, "completed"
    failed_model = AgentFailedPayload.model_validate(payload)
    return failed_model, "failed"
