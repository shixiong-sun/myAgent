"""调度器：把「已批准的任务」下发到本地执行器，等结果，验证，汇报。

核心安全逻辑（改这里之前先想清楚）：
    下发前必须拿到「有效授权」= task_approvals 里一条 decision=approve
    且 plan_hash 与 tasks.plan_hash 完全一致的记录。
    拿不到就直接判失败，绝不「先跑起来再说」。
"""

from __future__ import annotations

import asyncio
from typing import Any

from agent.config.settings import get_settings
from agent.core.logging import get_logger
from agent.db.session import get_session_factory
from agent.schemas.enums import MessageType, StepStatus, TaskStatus
from agent.schemas.messages import TaskCancelPayload, TaskExecutePayload, WsEnvelope
from agent.schemas.task import ExecutionPlan
from agent.services.notifier import notify_task_finished
from agent.workflow.report import generate_report

logger = get_logger(__name__)

# 保存后台任务的强引用，否则事件循环可能在任务跑完前把它回收掉
_background_tasks: set[asyncio.Task[Any]] = set()


class TaskDispatcher:
    """任务下发与执行监控。一个进程一个实例。"""

    def __init__(self) -> None:
        """V1 不排队：每个任务一个协程，靠 Future 表串行等待步骤结果。

        并发安全**不靠这把锁**（进程内的锁在多 worker / 多实例下无效），
        而是靠数据库的条件更新抢占：TaskService.claim_for_dispatch()。
        """

    # ------------------------------------------------------------ 对外入口
    def spawn(self, task_id: str) -> None:
        """在后台启动一次下发（API 里不能 await，否则请求会挂住几十秒）。"""
        background = asyncio.create_task(self.dispatch(task_id), name=f"dispatch-{task_id}")
        _background_tasks.add(background)
        background.add_done_callback(_background_tasks.discard)

    async def dispatch(self, task_id: str) -> None:
        """下发并等结果。任何异常都会把任务标成 failed，不让它卡在 running。"""
        from agent.services.registry import registry
        from agent.services.task_service import TaskService
        from agent.services.verifier import verify_plan

        settings = get_settings()
        session_factory = get_session_factory()
        async with session_factory() as session:
            service = TaskService(session)
            task = await service.get_task(task_id)
            if task is None:
                logger.error("下发失败：任务 %s 不存在", task_id)
                return

            # ---- 1. 授权校验（核心）----
            approval = await service.get_valid_approval(task)
            if approval is None:
                await service.add_log(
                    task_id, "没有有效的用户审批记录，拒绝执行", level="error"
                )
                # 只有在「已批准/执行中」状态下才需要把它标死；
                # 待审批状态下什么都不做（状态机也不允许 awaiting_approval → failed）
                if task.status in {TaskStatus.APPROVED.value, TaskStatus.RUNNING.value}:
                    await service.finish(
                        task, TaskStatus.FAILED, error="没有有效的用户审批记录，拒绝执行"
                    )
                return

            # ---- 2. 原子抢占（并发 + 重复下发都靠它挡）----
            # 只有「把 approved 条件更新成 running」成功的那一条路径能继续执行。
            # 同一任务的两个 dispatch 同时进来时，第二个 rowcount=0，直接退出。
            try:
                if task.status == TaskStatus.RUNNING.value:
                    logger.warning("任务 %s 已在运行，忽略重复下发", task_id)
                    return
                if task.status != TaskStatus.APPROVED.value:
                    await service.add_log(task_id, f"状态 {task.status} 不允许下发", level="error")
                    return
                if not await service.claim_for_dispatch(task):
                    logger.warning("任务 %s 抢占失败（已被其它调度路径接管），本次不下发", task_id)
                    return

                plan = ExecutionPlan.model_validate(task.plan)
                # 用数据库里的步骤行（带 idempotency_key / 参数），而不是方案里的 PlanStep
                db_steps = await service.steps_of(task.id)
                if not db_steps:
                    await service.finish(task, TaskStatus.FAILED, error="任务没有可执行的步骤")
                    return
                needed = {step.capability for step in db_steps}
                device = registry.find_for(needed)
                if device is None:
                    await service.finish(
                        task,
                        TaskStatus.FAILED,
                        error=f"没有在线设备能执行所需能力：{sorted(needed)}",
                    )
                    return

                task.device_id = device.device_id
                await session.commit()
                await service.add_log(task_id, f"已下发到设备 {device.device_id}", device_id=device.device_id)

                # ---- 3. 逐步执行 ----
                results: list[dict[str, Any]] = []
                for step in db_steps:
                    result = await self._run_step(service, task, device, approval, step, settings)
                    results.append(result)
                    if not result["ok"]:
                        # V1 策略：某步失败就停止后续步骤，避免在错误前提上继续操作
                        await service.add_log(
                            task_id,
                            f"第 {step.seq} 步失败，停止后续步骤",
                            level="warning",
                            step_seq=step.seq,
                        )
                        break

                # ---- 4. 验证 ----
                await service.transition(task, TaskStatus.VERIFYING)
                outcome = verify_plan(results)
                report = await generate_report(
                    user_input=task.user_input,
                    plan=plan.model_dump(mode="json"),
                    steps=results,
                    verification=outcome.to_text(),
                )

                # ---- 5. 收尾 ----
                await service.finish(task, outcome.status, report=report)
                await service.add_message(
                    task.conversation_id, "assistant", report, {"task_id": task.id, "kind": "report"}
                )
                logger.info("任务 %s 结束：%s", task_id, outcome.status.value)
                # 主动推送：任务跑完给用户一条通知（失败只记日志，不影响收尾）
                await notify_task_finished(task)
            except Exception as exc:  # noqa: BLE001 - 兜底：任务绝不能卡在 running
                logger.exception("任务 %s 下发过程中异常", task_id)
                try:
                    await service.finish(task, TaskStatus.FAILED, error=f"下发异常：{exc}")
                    await notify_task_finished(task)
                except Exception:  # noqa: BLE001 - 状态可能已迁移，忽略
                    logger.error("兜底标记失败，任务 %s 需人工检查", task_id)
            finally:
                registry.clear_task(task_id)

    async def _run_step(
        self,
        service: Any,
        task: Any,
        device: Any,
        approval: Any,
        step: Any,
        settings: Any,
    ) -> dict[str, Any]:
        """下发单步并等结果；超时/断线会按 step_max_retries 重试。

        为什么可以放心重试：
            重试**复用同一个幂等键**，执行器侧有落盘的幂等缓存（idempotency.py），
            真跑过的步骤会把旧结果回给你，不会让同一操作动手两次。
            业务失败（命令退出码非 0）不重试 —— 那不是网络问题，重跑也是白跑。
        """
        attempts = max(1, int(settings.step_max_retries) + 1)
        last_result: dict[str, Any] | None = None

        for attempt in range(1, attempts + 1):
            result, retryable = await self._attempt_step(service, task, device, approval, step, settings)
            if not retryable:
                return result
            last_result = result
            if attempt < attempts:
                await service.add_log(
                    task.id,
                    f"第 {step.seq} 步{result['error']}；{min(2 ** attempt, 8)} 秒后第 {attempt + 1} 次重试"
                    "（幂等键不变，执行器会复用已跑过的结果）",
                    level="warning",
                    step_seq=step.seq,
                    device_id=device.device_id,
                )
                await asyncio.sleep(min(2 ** attempt, 8))

        return last_result if last_result is not None else {
            "seq": step.seq,
            "title": step.title,
            "capability": step.capability,
            "status": StepStatus.FAILED.value,
            "ok": False,
            "exit_code": -1,
            "output": "",
            "error": "步骤没有产生任何结果",
            "duration_ms": 0,
        }

    async def _attempt_step(
        self,
        service: Any,
        task: Any,
        device: Any,
        approval: Any,
        step: Any,
        settings: Any,
    ) -> tuple[dict[str, Any], bool]:
        """执行一次下发尝试。

        Returns:
            (结果 dict, 是否值得重试)。只有「下发失败 / 超时 / 连接异常」才值得重试。
        """
        from agent.services.registry import registry

        # 先登记等待器再发送，避免「执行器回得太快」导致的丢消息竞态
        future = registry.expect_result(task.id, step.seq, device.device_id)
        payload = TaskExecutePayload(
            approval_id=approval.id,
            plan_hash=task.plan_hash,
            idempotency_key=step.idempotency_key or f"{task.id}:{step.seq}",
            seq=step.seq,
            capability=step.capability,
            parameters=step.parameters or {},
            timeout_seconds=settings.task_timeout_seconds,
        )
        envelope = WsEnvelope(
            type=MessageType.TASK_EXECUTE.value,
            device_id=device.device_id,
            task_id=task.id,
            payload=payload.model_dump(mode="json"),
        )

        await service.on_step_started(task.id, step.seq)
        try:
            await registry.send(device.device_id, envelope)
        except Exception as exc:  # noqa: BLE001 - 设备掉线
            registry.fail_result(task.id, step.seq, f"下发失败：{exc}", device_id=device.device_id)
            await service.on_step_finished(
                task.id, step.seq, False, -1, "", f"下发失败：{exc}", 0
            )
            return self._result(step, False, -1, "", f"下发失败：{exc}", 0), True

        timeout = settings.task_timeout_seconds
        try:
            raw = await asyncio.wait_for(future, timeout=timeout)
        except asyncio.TimeoutError:
            await service.on_step_finished(
                task.id, step.seq, False, -1, "", f"执行超时（>{timeout}s）", 0
            )
            return self._result(step, False, -1, "", f"执行超时（>{timeout}s）", 0), True
        except Exception as exc:  # noqa: BLE001 - 设备断线等
            await service.on_step_finished(task.id, step.seq, False, -1, "", str(exc), 0)
            return self._result(step, False, -1, "", str(exc), 0), True

        ok = bool(raw.get("ok"))
        stdout = str(raw.get("stdout", ""))
        stderr = str(raw.get("stderr", ""))
        exit_code = int(raw.get("exit_code", 0))
        duration_ms = int(raw.get("duration_ms", 0))

        await service.on_step_finished(
            task.id, step.seq, ok, exit_code, stdout, stderr, duration_ms,
            evidence=raw.get("evidence") or [],
        )
        await service.add_log(
            task.id,
            f"第 {step.seq} 步{'成功' if ok else '失败'}（{step.capability}，{duration_ms}ms）",
            level="info" if ok else "error",
            step_seq=step.seq,
            device_id=device.device_id,
        )
        # 执行器真的跑完了：无论是成功还是命令失败，都不重试
        return self._result(step, ok, exit_code, stdout, stderr, duration_ms), False

    @staticmethod
    def _result(
        step: Any, ok: bool, exit_code: int, stdout: str, stderr: str, duration_ms: int
    ) -> dict[str, Any]:
        """统一的结果 dict（验证器与汇报都吃这个结构）。"""
        return {
            "seq": step.seq,
            "title": step.title,
            "capability": step.capability,
            "status": StepStatus.DONE.value if ok else StepStatus.FAILED.value,
            "ok": ok,
            "exit_code": exit_code,
            "output": stdout,
            "error": stderr,
            "duration_ms": duration_ms,
        }

    # ---------------------------------------------------------------- 取消
    async def cancel(self, task_id: str) -> str:
        """取消任务：能通知执行器就通知，然后落 CANCELLED。"""
        from agent.services.registry import registry
        from agent.services.task_service import TaskService

        session_factory = get_session_factory()
        async with session_factory() as session:
            service = TaskService(session)
            task = await service.get_task(task_id)
            if task is None:
                return "任务不存在"

            if task.device_id and registry.get(task.device_id) is not None:
                try:
                    await registry.send(
                        task.device_id,
                        WsEnvelope(
                            type=MessageType.TASK_CANCEL.value,
                            device_id=task.device_id,
                            task_id=task_id,
                            payload=TaskCancelPayload(reason="用户取消").model_dump(mode="json"),
                        ),
                    )
                except Exception as exc:  # noqa: BLE001 - 通知失败也要继续取消
                    logger.warning("取消通知发送失败：%s", exc)

            try:
                await service.finish(task, TaskStatus.CANCELLED, error="用户取消")
            except Exception as exc:  # noqa: BLE001 - 已是终态
                return f"取消失败：{exc}"
            registry.clear_task(task_id)
            return "已取消"


dispatcher = TaskDispatcher()
