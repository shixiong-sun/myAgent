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
import json
import traceback
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from pydantic import ValidationError
from sqlalchemy import select

from agent.agents.adapters.host import agent_run_broker
from agent.agents.base import AgentResult
from agent.config.settings import get_settings
from agent.core.logging import get_logger
from agent.db.models import AgentRun
from agent.db.session import get_session_factory
from agent.schemas.enums import AgentRunStatus, MessageType
from agent.schemas.messages import (
    AgentCancelledPayload,
    AgentCompletedPayload,
    AgentEventPayload,
    AgentFailedPayload,
    AgentHeartbeatPayload,
    AgentLogAckPayload,
    AgentResultAckPayload,
    AgentStartedPayload,
    DeviceRegisteredPayload,
    DeviceRegisterPayload,
    WsEnvelope,
)
from agent.services.registry import DeviceConnection, make_envelope, registry
from agent.services.task_service import TaskService

logger = get_logger(__name__)

router = APIRouter(tags=["executor"])

# 注册完成前最多等 20 秒，防止半开连接长期占资源
REGISTER_TIMEOUT_SECONDS = 20


async def _receive_json_frame(websocket: WebSocket) -> Any | None:
    """接收一帧 JSON；畸形或非 UTF-8 帧只丢弃当前帧，不影响长连接。"""
    try:
        return await websocket.receive_json()
    except json.JSONDecodeError:
        logger.warning("收到非 JSON WebSocket 文本帧，忽略")
        return None
    except UnicodeDecodeError:
        logger.warning("收到非 UTF-8 WebSocket 帧，忽略")
        return None


def _exc_frames(exc: BaseException) -> str:
    """只取异常栈帧位置，不包含异常对象字符串（可能带被拒绝的输入值/凭据）。"""
    frames = "".join(traceback.format_tb(exc.__traceback__))
    return f"\n{frames}" if frames else ""


def _warn_malformed_envelope(exc: BaseException) -> None:
    """单条无法解析的 WS 消息：只记固定告警与异常类型，绝不记录原始帧/异常文本。"""
    logger.warning(
        "收到无法解析的 WebSocket 消息，忽略（错误类型：%s）", type(exc).__name__
    )


def _warn_invalid_registration(exc: BaseException) -> None:
    """注册握手阶段的非法消息：只记固定告警与异常类型，不记录原始帧/异常文本。"""
    logger.warning(
        "注册消息不符合协议，拒绝连接（错误类型：%s）", type(exc).__name__
    )


def _log_gateway_exception(exc: BaseException) -> None:
    """连接级异常：只记错误类型与栈帧位置，不记录异常字符串（可能含敏感输入值）。"""
    logger.error(
        "执行器连接异常（错误类型：%s）%s", type(exc).__name__, _exc_frames(exc)
    )



async def _persist_host_agent_result(
    *,
    run_id: str,
    task_id: str,
    device_id: str,
    result: AgentResult,
) -> bool:
    """先把 Host 终态写入业务数据库；只有提交成功才允许 ACK。"""
    async with get_session_factory()() as session:
        return await TaskService(session).persist_host_result(
            run_id, task_id, device_id, result
        )


def _agent_result_from_payload(
    message_type: str, payload: dict[str, Any]
) -> AgentResult:
    """把严格校验后的 WS 终态载荷转换为数据库服务使用的 AgentResult。"""
    meta = payload.get("meta")
    result_meta = dict(meta) if isinstance(meta, dict) else {}
    if message_type == MessageType.AGENT_COMPLETED.value:
        return AgentResult(
            status=AgentRunStatus.COMPLETED,
            output=str(payload.get("output") or ""),
            exit_code=payload.get("exit_code"),
            artifacts=list(payload.get("artifacts") or []),
            meta=result_meta,
        )
    raw_status = str(result_meta.get("status") or AgentRunStatus.FAILED.value)
    try:
        candidate_status = AgentRunStatus(raw_status)
    except ValueError:
        candidate_status = AgentRunStatus.FAILED
    # agent.failed 只能表达失败、超时或取消；不能靠 meta.status 把失败帧伪装成成功态。
    status = (
        candidate_status
        if candidate_status
        in {
            AgentRunStatus.FAILED,
            AgentRunStatus.TIMEOUT,
            AgentRunStatus.CANCELLED,
        }
        else AgentRunStatus.FAILED
    )
    if status not in {
        AgentRunStatus.FAILED,
        AgentRunStatus.TIMEOUT,
        AgentRunStatus.CANCELLED,
    }:
        # agent.failed 只能承载失败、超时或取消；非终态/成功态不能被 ACK 落库。
        status = AgentRunStatus.FAILED
    return AgentResult(
        status=status,
        output=str(payload.get("output") or ""),
        error=str(payload.get("error") or "Agent 运行失败"),
        exit_code=payload.get("exit_code"),
        meta=result_meta,
    )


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
        logger.warning("孤儿运行检查失败（错误类型：%s）", type(exc).__name__)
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
            logger.warning("孤儿运行取消失败：run=%s（错误类型：%s）", run_id, type(exc).__name__)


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
            logger.warning("执行器上线后重探 Agent %s 失败（错误类型：%s）", record.id, type(exc).__name__)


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
        logger.warning("设备信息落库失败（错误类型：%s）", type(exc).__name__)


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
                logger.warning("执行异常日志落库失败（错误类型：%s）", type(exc).__name__)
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
            logger.warning("执行日志落库失败（错误类型：%s）", type(exc).__name__)
        return

    # ---- 远端 Agent Host 事件：交给 broker 结算（broker 内部再校验来源设备）----
    if message_type in (
        MessageType.AGENT_STARTED.value,
        MessageType.AGENT_LOG.value,
        MessageType.AGENT_PROGRESS.value,
    ):
        try:
            event_payload = (
                AgentStartedPayload.model_validate(payload)
                if message_type == MessageType.AGENT_STARTED.value
                else AgentEventPayload.model_validate(payload)
            )
        except ValidationError as exc:
            logger.warning("拒绝不符合协议的 Agent 事件：type=%s（错误类型：%s）", message_type, type(exc).__name__)
            return
        payload = event_payload.model_dump(mode="python", exclude_none=True)
        run_id = event_payload.run_id
        kind = message_type.split(".", 1)[-1]
        message = str(payload.get("message", ""))
        source_event_id = str(payload.get("log_id") or "")
        if run_id and task_id and message_type in (
            MessageType.AGENT_LOG.value,
            MessageType.AGENT_PROGRESS.value,
        ):
            # Agent 原始输出属于排障审计，不走进度队列的「满了丢旧」策略。
            # 持久化失败要显式报错，但不能阻止 broker 收到实时事件/最终结果。
            from agent.services.event_store import event_store

            try:
                await event_store.record_audit(
                    task_id=task_id,
                    run_id=run_id,
                    source_event_id=source_event_id or None,
                    subtask_id=str(payload.get("subtask_id") or "") or None,
                    agent_id=str(payload.get("agent_id") or "") or None,
                    device_id=device_id,
                    kind=(
                        "agent_log"
                        if message_type == MessageType.AGENT_LOG.value
                        else "agent_progress"
                    ),
                    message=message,
                )
            except Exception:  # noqa: BLE001 - 日志落库失败要暴露，不能吞掉 Agent 结果
                logger.exception(
                    "Agent 原始日志持久化失败：task=%s run=%s kind=%s",
                    task_id,
                    run_id,
                    kind,
                )
            else:
                if source_event_id:
                    try:
                        await registry.send(
                            device_id,
                            make_envelope(
                                MessageType.AGENT_LOG_ACK,
                                device_id=device_id,
                                task_id=task_id,
                                payload=AgentLogAckPayload(log_id=source_event_id).model_dump(mode="json"),
                            ),
                        )
                    except Exception as exc:  # noqa: BLE001 - 未 ACK 时 Host 会在重连后补传
                        logger.warning(
                            "Agent 日志 ACK 发送失败：run=%s log=%s（错误类型：%s）",
                            run_id,
                            source_event_id,
                            type(exc).__name__,
                        )
        if not run_id or not agent_run_broker.push_event(
            run_id, kind, message, device_id=device_id
        ):
            logger.warning(
                "Agent 事件无人等待或来源不符：run=%s kind=%s device=%s",
                run_id,
                kind,
                device_id,
            )
        return

    # ---- Agent Run 心跳：只更新该 run 的执行活性，不代表设备心跳 ----
    if message_type == MessageType.AGENT_HEARTBEAT.value:
        try:
            heartbeat = AgentHeartbeatPayload.model_validate(payload)
        except ValidationError as exc:
            logger.warning("拒绝不符合协议的 Agent Run 心跳（错误类型：%s）", type(exc).__name__)
            return
        if not agent_run_broker.record_heartbeat(
            heartbeat.run_id,
            device_id,
            heartbeat.sequence,
            heartbeat.elapsed_seconds,
            heartbeat.progress_message,
        ):
            logger.warning(
                "Agent Run 心跳无人等待、来源不符或序号无效：run=%s device=%s sequence=%s",
                heartbeat.run_id,
                device_id,
                heartbeat.sequence,
            )
        return

    # ---- Agent 最终结果：先落库，再唤醒等待者并 ACK Host ----
    if message_type in (
        MessageType.AGENT_COMPLETED.value,
        MessageType.AGENT_FAILED.value,
    ):
        try:
            result_payload = (
                AgentCompletedPayload.model_validate(payload)
                if message_type == MessageType.AGENT_COMPLETED.value
                else AgentFailedPayload.model_validate(payload)
            )
        except ValidationError as exc:
            logger.warning(
                "拒绝不符合协议的 Agent 终态结果（类型=%s，错误类型=%s）",
                message_type,
                type(exc).__name__,
            )
            return
        payload = result_payload.model_dump(mode="python")
        run_id = result_payload.run_id
        if not task_id:
            logger.warning("Agent 最终结果缺少 task_id，拒绝持久化：run=%s", run_id)
            return
        result = _agent_result_from_payload(message_type, payload)
        try:
            persisted = await _persist_host_agent_result(
                run_id=run_id,
                task_id=task_id,
                device_id=device_id,
                result=result,
            )
        except Exception as exc:  # noqa: BLE001 - 不 ACK，Host 必须保留并重试
            logger.exception(
                "Agent 最终结果持久化失败，等待 Host 重试：run=%s error_type=%s",
                run_id,
                type(exc).__name__,
            )
            return
        if not persisted:
            logger.warning(
                "Agent 最终结果未通过归属/幂等校验，不发送 ACK：run=%s device=%s",
                run_id,
                device_id,
            )
            return

        if message_type == MessageType.AGENT_COMPLETED.value:
            settled = agent_run_broker.resolve(run_id, payload, device_id=device_id)
        else:
            settled = agent_run_broker.fail(run_id, payload, device_id=device_id)
        if not settled:
            logger.info(
                "Agent 结果已持久化，但当前没有可唤醒的等待者：run=%s device=%s",
                run_id,
                device_id,
            )

        try:
            await registry.send(
                device_id,
                make_envelope(
                    MessageType.AGENT_RESULT_ACK,
                    device_id=device_id,
                    task_id=task_id,
                    payload=AgentResultAckPayload(run_id=run_id).model_dump(mode="json"),
                ),
            )
        except Exception as exc:  # noqa: BLE001 - Host 未收到 ACK 会安全重发
            logger.warning(
                "Agent 结果已落库但 ACK 发送失败：run=%s error_type=%s",
                run_id,
                type(exc).__name__,
            )
        return

    # ---- Agent 取消回执：Host 确认进程是否真的停了（决定云端能不能重试）----
    if message_type == MessageType.AGENT_CANCELLED.value:
        try:
            cancelled_payload = AgentCancelledPayload.model_validate(payload)
        except ValidationError as exc:
            logger.warning("拒绝不符合协议的 agent.cancelled（错误类型：%s）", type(exc).__name__)
            return
        run_id = cancelled_payload.run_id
        if not agent_run_broker.resolve_cancel(
            run_id, device_id, cancelled_payload.stopped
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

    try:
        # ---------------- 1. 注册 ----------------
        try:
            raw = await asyncio.wait_for(
                websocket.receive_json(), timeout=REGISTER_TIMEOUT_SECONDS
            )
        except asyncio.TimeoutError:
            await websocket.close(code=4000, reason="注册超时")
            return
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            _warn_invalid_registration(exc)
            await websocket.close(code=4001, reason="注册消息不符合协议")
            return

        try:
            envelope = WsEnvelope.parse(raw)
        except ValidationError as exc:
            _warn_invalid_registration(exc)
            await websocket.close(code=4001, reason="注册消息不符合协议")
            return
        if envelope.type != MessageType.DEVICE_REGISTER.value:
            await websocket.close(code=4001, reason="第一条消息必须是 device.register")
            return

        try:
            payload = DeviceRegisterPayload.model_validate(envelope.payload)
        except ValidationError as exc:
            _warn_invalid_registration(exc)
            await websocket.close(code=4001, reason="注册消息不符合协议")
            return

        # 令牌校验：DEVICE_TOKEN 没配就是本地开发模式
        expected = get_settings().device_token.get_secret_value()
        if expected and payload.token != expected:
            logger.warning("设备 %s 令牌错误，拒绝连接", payload.device_id)
            await websocket.close(code=4003, reason="设备令牌无效")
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
            raw = await _receive_json_frame(websocket)
            if raw is None:
                continue
            try:
                message = WsEnvelope.parse(raw)
            except Exception as exc:  # noqa: BLE001 - 单条坏消息不该断连接
                _warn_malformed_envelope(exc)
                continue
            await _handle_message(message, device_id)

    except WebSocketDisconnect:
        logger.info("执行器断开：%s", device_id)
    except Exception as exc:  # noqa: BLE001 - 任何异常都要清理注册表
        _log_gateway_exception(exc)
    finally:
        if device_id:
            registry.unregister(device_id)
            # 设备下线 → host 型 Agent 立刻不可用，别让状态停在 online
            await _refresh_host_agents()
            try:
                async with get_session_factory()() as session:
                    await TaskService(session).set_device_offline(device_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("设备下线状态落库失败（错误类型：%s）", type(exc).__name__)
