"""执行器 WebSocket 网关：/ws/executor。

一条连接的生命周期：
    1. 执行器主动连上来，第一条消息必须是 device.register（带令牌）；
    2. 云端登记连接 + 落库设备资料与能力清单，回 device.registered；
    3. 之后云端下发 task.execute，执行器回 progress / log / result；
    4. 断线即下线，并让所有等待中的结果立刻失败（不傻等超时）。

为什么用 WebSocket 而不是云端主动连接 Mac：
    Mac 在家里 NAT 后面，云端连不进来；只能由 Mac 主动连出去，长连接常驻。
"""

from __future__ import annotations

import asyncio
import hmac
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from agent.agents.adapters.host import agent_run_broker
from agent.config.settings import get_settings
from agent.core.logging import get_logger
from agent.core.utils import new_id, utcnow
from agent.db.models import AgentRun, ExecutionLog
from agent.db.session import get_session_factory
from agent.schemas.enums import AgentRunStatus, MessageType
from agent.schemas.messages import (
    DeviceRegisteredPayload,
    DeviceRegisterPayload,
    WsEnvelope,
)
from agent.services.monitor import task_event_bus
from agent.services.registry import DeviceConnection, make_envelope, registry
from agent.services.task_service import TaskService

logger = get_logger(__name__)

router = APIRouter(tags=["executor"])

# 注册完成前最多等 20 秒，防止半开连接长期占资源
REGISTER_TIMEOUT_SECONDS = 20


async def _cancel_orphan_runs(device_id: str, run_ids: list[str]) -> None:
    """清理孤儿运行：Mac 上还在跑，但云端这边已经收尾/不认识。

    典型场景：云端重启 → `recover_interrupted` 把这些 run 标成 failed，
    而 Mac 上的 claude 子进程还活着。不清掉就是「云端说失败、文件还在被改」。
    反过来，如果云端认为 run 还在跑（网络抖动后重连），这里不会误杀。
    """
    if not run_ids:
        return
    try:
        async with get_session_factory()() as session:
            rows = (
                await session.scalars(
                    select(AgentRun).where(AgentRun.id.in_(run_ids))
                )
            ).all()
            alive = {
                row.id
                for row in rows
                if row.status
                in (AgentRunStatus.PENDING.value, AgentRunStatus.RUNNING.value)
            }
    except Exception as exc:  # noqa: BLE001 - 查库失败不该踢掉执行器
        logger.warning("孤儿运行检查失败：%s", exc)
        return

    stale = [run_id for run_id in run_ids if run_id not in alive]
    if not stale:
        return
    logger.warning(
        "发现 %d 个孤儿运行（云端已收尾，本机仍在跑），下发取消：%s",
        len(stale),
        "、".join(stale[:5]),
    )
    for run_id in stale:
        try:
            await registry.send(
                device_id,
                make_envelope(
                    MessageType.AGENT_CANCEL,
                    device_id=device_id,
                    payload={"run_id": run_id},
                ),
            )
        except Exception as exc:  # noqa: BLE001 - 尽力而为
            logger.warning("孤儿运行取消失败：run=%s（%s）", run_id, exc)


async def _refresh_host_agents() -> None:
    """执行器刚连上/断开：立刻重探「靠执行器活着」的 Agent，别等下一轮巡检。

    为什么必须做：启动时巡检可能比执行器先跑（那时设备还没连上），
    这类 Agent 会被标成 offline；如果没人纠正，接下来一整分钟
    pick() 都会跳过它，用户看到「无可用 Agent」而执行器明明在线。

    注意必须同时覆盖 host 与 executor 两种：
        host     = 让执行器拉起 CLI（claude / codex / hermes）
        executor = 让执行器跑确定性能力（disk.usage / system.info …）
    只刷 host 的话，executor 型 Agent 会永远停在 offline（真踩过：
    「查磁盘」一直兜底到 hermes，因为 mac_host 从没被重新探测）。
    """
    from agent.agents.registry import _EXECUTOR_BACKED_TYPES, agent_registry

    for record in agent_registry.list_agents():
        if record.adapter_type not in _EXECUTOR_BACKED_TYPES or not record.enabled:
            continue
        try:
            await agent_registry.health(record.id)
        except Exception as exc:  # noqa: BLE001 - 探测失败不影响连接
            logger.warning("执行器上线后重探 Agent %s 失败：%s", record.id, exc)


async def _persist_device(payload: DeviceRegisterPayload) -> None:
    """把设备资料与能力清单写库（失败不影响连接，只记日志）。"""
    try:
        async with get_session_factory()() as session:
            service = TaskService(session)
            await service.upsert_device(
                device_id=payload.device_id,
                name=payload.name,
                hostname=payload.hostname,
                platform=payload.platform,
                capabilities=[cap.model_dump(mode="json") for cap in payload.capabilities],
                agent_ids=payload.agent_ids,
                active_runs=payload.active_runs,
                system_info=payload.system_info,
                permission_ceiling=payload.permission_ceiling,
                supports_workspaces=payload.supports_workspaces,
            )
    except Exception as exc:  # noqa: BLE001 - 落库失败不该踢掉执行器
        logger.warning("设备信息落库失败：%s", exc)


async def _persist_agent_event(
    run_id: str,
    event_id: str,
    payload: dict[str, Any],
    message_type: MessageType,
    device_id: str,
) -> tuple[bool, bool, str | None, str | None, str | None, str]:
    """持久化 Agent 事件并返回任务上下文，成功后才允许 ACK。"""
    message = str(payload.get("message") or "")
    if not message and message_type is MessageType.AGENT_STARTED:
        message = "Agent 已启动"
    message = message[:100_000] or f"Agent 事件：{message_type.value}"
    try:
        async with get_session_factory()() as session:
            run = await session.get(AgentRun, run_id)
            if run is None:
                logger.warning("Agent 事件对应的运行记录不存在：run=%s event=%s", run_id, event_id)
                return True, False, None, None, None, message
            context = (run.task_id, run.subtask_id, run.agent_id)
            existing_id = await session.scalar(
                select(ExecutionLog.id).where(ExecutionLog.event_id == event_id)
            )
            if existing_id is not None:
                return True, False, *context, message
            raw_level = str(payload.get("level") or "info").lower()
            level = raw_level if raw_level in {"debug", "info", "warning", "error"} else "info"
            raw_seq = payload.get("seq")
            step_seq = raw_seq if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) else None
            session.add(
                ExecutionLog(
                    task_id=run.task_id,
                    kind="run_log",
                    level=level,
                    message=message,
                    subtask_id=run.subtask_id,
                    agent_id=run.agent_id,
                    device_id=device_id,
                    step_seq=step_seq,
                    event_id=event_id,
                )
            )
            try:
                await session.commit()
            except IntegrityError:
                # 两条重放连接同时到达时，由 event_id 唯一索引裁决；已存在即视为成功。
                await session.rollback()
                return True, False, *context, message
        return True, True, *context, message
    except Exception as exc:  # noqa: BLE001 - 不确认未落库的日志，执行器会重试
        logger.warning("Agent 事件持久化失败：run=%s event=%s error=%s", run_id, event_id, exc)
        return False, False, None, None, None, message

async def _ack_agent_event(device_id: str, run_id: str, event_id: str) -> None:
    """日志/进度落库后，通知执行器删除本地 outbox 项。"""
    await registry.send(
        device_id,
        make_envelope(
            MessageType.AGENT_EVENT_ACK,
            device_id=device_id,
            payload={"run_id": run_id, "event_id": event_id},
        ),
    )


async def _persist_agent_result(
    run_id: str,
    payload: dict[str, Any],
    message_type: MessageType,
    *,
    accepted: bool,
) -> bool:
    """先把 Agent 终态回执持久化，再向执行器确认收到。

    这里只保存回执，不抢先改 AgentRun.status：真正的状态收尾由 TaskService.finish_run
    统一完成，它还负责释放并发名额和写 execution_logs。
    """
    try:
        async with get_session_factory()() as session:
            row = await session.get(AgentRun, run_id)
            if row is None:
                logger.warning("Agent 结果对应的运行记录不存在：%s", run_id)
                return True
            current_meta = dict(row.meta or {})
            received_at = utcnow().isoformat()
            receipt = {
                "message_type": message_type.value,
                "received_at": received_at,
                "payload": payload,
            }
            existing_receipt = current_meta.get("host_result_receipt")
            if accepted:
                # WebSocket 先唤醒 HostAdapter，再持久化回执；TaskService.finish_run
                # 可能并发写入 AgentResult.meta。这里必须把同一份 Host meta 一并合并，
                # 否则回执事务后提交时会用旧快照覆盖 binary / permission_audit 等审计字段。
                result_meta = payload.get("meta")
                if isinstance(result_meta, dict):
                    reserved_keys = {
                        "host_result_receipt",
                        "host_result_received_at",
                        "host_result_delivery",
                        "late_result",
                    }
                    for key, value in result_meta.items():
                        normalized_key = str(key)
                        if normalized_key not in reserved_keys:
                            current_meta[normalized_key] = value
                current_meta["host_result_receipt"] = receipt
                current_meta["host_result_received_at"] = received_at
                current_meta["host_result_delivery"] = "accepted"
            elif not (
                isinstance(existing_receipt, dict)
                and existing_receipt.get("payload") == payload
            ):
                # 超时/取消后迟到的结果不能把任务状态悄悄改成成功，但必须保留证据。
                current_meta["late_result"] = receipt
            row.meta = current_meta
            await session.commit()
        return True
    except Exception as exc:  # noqa: BLE001 - 不确认未落库的结果，执行器会重试补发
        logger.warning("Agent 终态结果持久化失败：run=%s error=%s", run_id, exc)
        return False


async def _ack_agent_result(device_id: str, run_id: str) -> None:
    """云端落库成功后，通知执行器删除本地 outbox 项。"""
    await registry.send(
        device_id,
        make_envelope(
            MessageType.AGENT_RESULT_ACK,
            device_id=device_id,
            payload={"run_id": run_id},
        ),
    )


async def _handle_message(envelope: WsEnvelope, device_id: str) -> None:
    """处理执行器上行消息（注册之后的所有消息都走这里）。

    Args:
        device_id: 这条连接在注册时认下来并校验过令牌的设备身份，**唯一可信来源**。
                   消息体里的 device_id 只是执行器「自称」，一律不采信：
                   否则任何一台已注册设备都能冒充别的设备回报结果。
    """
    if envelope.device_id and envelope.device_id != device_id:
        logger.warning(
            "设备身份不一致，丢弃消息：连接=%s 消息自称=%s 类型=%s",
            device_id,
            envelope.device_id,
            envelope.type,
        )
        return

    message_type = envelope.type
    task_id = envelope.task_id or ""
    payload: dict[str, Any] = envelope.payload or {}

    # ---- 步骤结果：唤醒调度器里等着的 Future ----
    if message_type == MessageType.TASK_RESULT.value:
        seq = int(payload.get("seq", 0))
        if not registry.resolve_result(task_id, seq, payload, device_id=device_id):
            logger.warning("结果无人等待或来源不符：task=%s seq=%s device=%s", task_id, seq, device_id)
        return

    # ---- 执行器报错：让等待者抛异常 ----
    if message_type == MessageType.TASK_ERROR.value:
        raw_seq = payload.get("seq")
        err_seq: int | None = int(raw_seq) if raw_seq is not None else None
        error = str(payload.get("error", "执行器异常"))
        logger.error("执行器报错 task=%s seq=%s：%s", task_id, err_seq, error)
        if err_seq is not None:
            registry.fail_result(task_id, err_seq, error, device_id=device_id)
        if task_id:
            try:
                async with get_session_factory()() as session:
                    await TaskService(session).add_log(
                        task_id, error, level="error",
                        step_seq=err_seq,
                        device_id=device_id,
                    )
            except Exception as exc:  # noqa: BLE001
                logger.warning("执行异常日志落库失败：%s", exc)
        return

    # ---- 日志 / 进度：落库，供 CLI 与网页查看 ----
    if message_type in (MessageType.TASK_LOG.value, MessageType.TASK_PROGRESS.value):
        if not task_id:
            return
        try:
            async with get_session_factory()() as session:
                await TaskService(session).add_log(
                    task_id,
                    str(payload.get("message", "")),
                    level=str(payload.get("level", "info")),
                    step_seq=int(payload["seq"]) if payload.get("seq") is not None else None,
                    device_id=device_id,
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("执行日志落库失败：%s", exc)
        return

    # ---- 远端 Agent Host 事件：交给 broker 结算（broker 内部再校验来源设备）----
    if message_type in (
        MessageType.AGENT_STARTED.value,
        MessageType.AGENT_LOG.value,
        MessageType.AGENT_PROGRESS.value,
    ):
        run_id = str(payload.get("run_id") or "")
        if not run_id:
            logger.warning("Agent 事件缺少 run_id：device=%s type=%s", device_id, message_type)
            return
        kind = message_type.split(".", 1)[-1]
        message = str(payload.get("message") or ("Agent 已启动" if kind == "started" else ""))
        event_id = str(payload.get("event_id") or new_id("evt"))
        persisted, is_new, persisted_task_id, subtask_id, agent_id, stored_message = (
            await _persist_agent_event(
                run_id,
                event_id,
                {**payload, "message": message},
                MessageType(message_type),
                device_id,
            )
        )
        if not persisted:
            return
        accepted = (
            agent_run_broker.push_event(
                run_id, kind, message, device_id=device_id, notify=False
            )
            if is_new
            else False
        )
        if is_new and persisted_task_id:
            # 数据库已同步提交；这里只推实时流，避免 EventStore 再异步插入一条重复日志。
            task_event_bus.publish(
                persisted_task_id,
                "run_log",
                stored_message,
                subtask_id=subtask_id,
                agent_id=agent_id,
                persist=False,
            )
        # 旧版执行器没有 event_id/outbox；新版只有带 event_id 才需要 ACK。
        if payload.get("event_id"):
            await _ack_agent_event(device_id, run_id, event_id)
        if is_new and not accepted:
            logger.warning(
                "Agent 事件无人等待或来源不符，已保存为执行日志：run=%s kind=%s device=%s",
                run_id,
                kind,
                device_id,
            )
        return

    # ---- Agent 运行成功：唤醒 HostAdapter 里等着的 Future ----
    if message_type == MessageType.AGENT_COMPLETED.value:
        run_id = str(payload.get("run_id") or "")
        if not run_id:
            return
        accepted = agent_run_broker.resolve(run_id, payload, device_id=device_id)
        if not await _persist_agent_result(
            run_id, payload, MessageType.AGENT_COMPLETED, accepted=accepted
        ):
            return
        await _ack_agent_result(device_id, run_id)
        if not accepted:
            logger.warning("Agent 完成结果迟到或无人等待，已保存为补充证据：run=%s device=%s", run_id, device_id)
        return

    # ---- Agent 运行失败/超时/取消：让等待者抛 AgentRunFailedError ----
    if message_type == MessageType.AGENT_FAILED.value:
        run_id = str(payload.get("run_id") or "")
        if not run_id:
            return
        accepted = agent_run_broker.fail(run_id, payload, device_id=device_id)
        if not await _persist_agent_result(
            run_id, payload, MessageType.AGENT_FAILED, accepted=accepted
        ):
            return
        await _ack_agent_result(device_id, run_id)
        if not accepted:
            logger.warning("Agent 失败结果迟到或无人等待，已保存为补充证据：run=%s device=%s", run_id, device_id)
        return

    # ---- Agent 取消回执：Host 确认进程是否真的停了（决定云端能不能重试）----
    if message_type == MessageType.AGENT_CANCELLED.value:
        run_id = str(payload.get("run_id") or "")
        if not run_id or not agent_run_broker.resolve_cancel(
            run_id, device_id, bool(payload.get("stopped", False))
        ):
            logger.warning(
                "Agent 取消回执无人等待或来源不符：run=%s device=%s stopped=%s",
                run_id,
                device_id,
                payload.get("stopped"),
            )
        return

    # ---- 心跳：只更新内存里的最后活跃时间 ----
    if message_type in (MessageType.DEVICE_HEARTBEAT.value, MessageType.PONG.value):
        connection = registry.get(device_id)
        if connection is not None:
            from agent.core.utils import utcnow

            connection.last_seen_at = utcnow()
        return

    logger.debug("未处理的执行器消息：%s", message_type)


@router.websocket("/ws/executor")
async def executor_gateway(websocket: WebSocket) -> None:
    """执行器长连接入口。"""
    await websocket.accept()
    device_id: str | None = None
    connection: DeviceConnection | None = None
    lease = getattr(websocket.app.state, "leader_lease", None)

    try:
        # ---------------- 1. 注册 ----------------
        try:
            raw = await asyncio.wait_for(websocket.receive_json(), timeout=REGISTER_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            await websocket.close(code=4000, reason="注册超时")
            return

        envelope = WsEnvelope.parse(raw)
        if envelope.type != MessageType.DEVICE_REGISTER.value:
            await websocket.close(code=4001, reason="第一条消息必须是 device.register")
            return

        payload = DeviceRegisterPayload.model_validate(envelope.payload)

        # 令牌校验：DEVICE_TOKEN 没配就是本地开发模式
        expected = get_settings().device_token.get_secret_value()
        if expected and not hmac.compare_digest(payload.token, expected):
            logger.warning("设备 %s 令牌错误，拒绝连接", payload.device_id)
            await websocket.close(code=4003, reason="设备令牌无效")
            return
        if lease is not None and not lease.is_leader:
            logger.warning("拒绝在非主实例上注册执行器：device=%s", payload.device_id)
            await websocket.close(code=4004, reason="当前实例不是调度主节点，请重连")
            return

        device_id = payload.device_id
        connection = DeviceConnection(
            device_id=payload.device_id,
            name=payload.name,
            hostname=payload.hostname,
            platform=payload.platform,
            websocket=websocket,
            capabilities=payload.capabilities,
            agent_ids=payload.agent_ids,
            active_runs=payload.active_runs,
        )
        await registry.register(connection)
        await _persist_device(payload)
        # 云端重启后本机可能还在跑已经收尾的 run：清掉，别让它在后台改文件
        await _cancel_orphan_runs(device_id, payload.active_runs)
        # 设备上线会改变 host 型 Agent 的可用性：立刻重探，别等下一轮巡检
        await _refresh_host_agents()

        await websocket.send_json(
            make_envelope(
                MessageType.DEVICE_REGISTERED,
                device_id=device_id,
                payload=DeviceRegisteredPayload(device_id=device_id).model_dump(mode="json"),
            ).dump_json()
        )

        # ---------------- 2. 消息循环 ----------------
        while True:
            raw = await websocket.receive_json()
            if lease is not None and not lease.is_leader:
                await websocket.close(code=4004, reason="调度主节点已切换，请重连")
                return
            # 连接被同设备的新连接替代后，旧连接不得继续提交事件。
            if registry.get(device_id) is not connection:
                await websocket.close(code=4000, reason="设备连接已被替代")
                return
            try:
                message = WsEnvelope.parse(raw)
            except Exception as exc:  # noqa: BLE001 - 单条坏消息不该断连接
                logger.warning("收到无法解析的消息：%s（%s）", exc, str(raw)[:200])
                continue
            try:
                await _handle_message(message, device_id)
            except Exception as exc:  # noqa: BLE001 - 单条异常消息不得踢掉整个设备连接
                logger.warning("处理设备消息失败，已忽略：device=%s type=%s error=%s", device_id, message.type, exc)
                continue

    except WebSocketDisconnect:
        logger.info("执行器断开：%s", device_id)
    except Exception as exc:  # noqa: BLE001 - 任何异常都要清理注册表
        logger.exception("执行器连接异常：%s", exc)
    finally:
        if device_id and connection is not None:
            removed = registry.unregister(device_id, connection)
            if removed and (lease is None or lease.is_leader):
                # 只有当前主实例上的连接真的下线，才能更新共享设备状态。
                await _refresh_host_agents()
                try:
                    async with get_session_factory()() as session:
                        await TaskService(session).set_device_offline(device_id)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("设备下线状态落库失败：%s", exc)
