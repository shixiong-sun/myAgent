"""主动自动化管理（阶段 5）。

为什么需要这一层：
    myAgent 要从「被动接任务」变成「主动干活」：定时巡检、GitHub 事件、失败重规划。
    现有提醒轮询器（一次性提醒）、webhook 通知（出站）已覆盖一部分，这里补的是
    「入站触发 → 规则匹配 → 动作」的通用框架：

    1. 周期任务（interval）：next_run_at 到期触发，由 automation_scheduler 轮询；
    2. 入站 Webhook：HMAC-SHA256 验签（GitHub X-Hub-Signature-256 同款）+ 事件过滤；
    3. 失败重规划：分析失败任务，产出结构化建议（**只建议不自动执行**，高风险需审批）。

安全约束：
    - 规则默认 disabled，用户显式启用才生效；
    - webhook 配了 secret 就必须验签，签名不匹配一律拒绝（不区分密钥错误/篡改）；
    - create_task 动作走正常任务流（仍要审批），不绕过任何权限；
    - 重规划只生成建议，绝不自动改生产 / 发布版本。
"""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Sequence
from datetime import timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agent.core.logging import get_logger
from agent.core.utils import new_id, truncate, utcnow
from agent.db.models import Automation, AutomationRun, Task
from agent.services.task_service import DEFAULT_USER_ID, TaskService

logger = get_logger(__name__)

AUTOMATION_CONVERSATION_ID = "conv_automation"


class WebhookRejected(Exception):
    """Webhook 验签失败或规则不匹配（拒绝触发）。"""


class AutomationManager:
    """自动化规则 + 触发 + 执行记录的统一管理。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定数据库会话。"""
        self.session = session

    async def create(
        self,
        name: str,
        trigger_type: str,
        action: str,
        action_prompt: str,
        *,
        interval_seconds: int | None = None,
        webhook_secret: str | None = None,
        event_filter: str = "",
        enabled: bool = False,
    ) -> Automation:
        """创建一条自动化规则（默认禁用，用户显式启用才生效）。"""
        if trigger_type not in {"interval", "webhook", "failure"}:
            raise ValueError(f"未知触发类型：{trigger_type}")
        if action not in {"create_task", "notify"}:
            raise ValueError(f"未知动作：{action}")
        if trigger_type == "interval" and (not interval_seconds or interval_seconds < 1):
            raise ValueError("interval 触发必须给正的 interval_seconds")
        if trigger_type == "webhook" and enabled and not (webhook_secret or "").strip():
            raise ValueError("启用 webhook 规则必须配置 webhook_secret")
        record = Automation(
            id=new_id("auto"),
            name=name,
            trigger_type=trigger_type,
            action=action,
            action_prompt=action_prompt,
            interval_seconds=interval_seconds,
            webhook_secret=webhook_secret,
            event_filter=event_filter,
            enabled=bool(enabled),
            next_run_at=utcnow() + timedelta(seconds=interval_seconds)
            if trigger_type == "interval" and interval_seconds
            else None,
        )
        self.session.add(record)
        await self.session.flush()
        return record

    async def list_rules(self, *, enabled_only: bool = False) -> list[Automation]:
        """列出规则。"""
        stmt = select(Automation)
        if enabled_only:
            stmt = stmt.where(Automation.enabled.is_(True))
        stmt = stmt.order_by(Automation.created_at)
        return list((await self.session.scalars(stmt)).all())

    async def get(self, automation_id: str) -> Automation | None:
        """按 id 取规则。"""
        return await self.session.get(Automation, automation_id)

    async def set_enabled(self, automation_id: str, enabled: bool) -> Automation | None:
        """启用 / 禁用一条规则。"""
        record = await self.get(automation_id)
        if record is None:
            return None
        if enabled and record.trigger_type == "webhook" and not (record.webhook_secret or "").strip():
            raise ValueError("启用 webhook 规则必须配置 webhook_secret")
        record.enabled = bool(enabled)
        if enabled and record.trigger_type == "interval" and record.interval_seconds:
            record.next_run_at = utcnow() + timedelta(seconds=record.interval_seconds)
        await self.session.flush()
        return record

    async def delete(self, automation_id: str) -> bool:
        """删一条规则（连同它的触发记录，用户有权清理）。"""
        record = await self.get(automation_id)
        if record is None:
            return False
        runs = await self.session.scalars(
            select(AutomationRun).where(AutomationRun.automation_id == automation_id)
        )
        for run in runs.all():
            await self.session.delete(run)
        await self.session.delete(record)
        await self.session.flush()
        return True

    async def verify_webhook(
        self, name: str, event: str, body: bytes, signature: str | None
    ) -> Automation:
        """验签 + 事件过滤，通过则返回启用的 webhook 规则。"""
        record = await self.session.scalar(
            select(Automation).where(
                Automation.name == name,
                Automation.trigger_type == "webhook",
                Automation.enabled.is_(True),
            )
        )
        if record is None:
            raise WebhookRejected(f"没有启用的 webhook 规则：{name}")
        secret = (record.webhook_secret or "").strip()
        if not secret:
            raise WebhookRejected("Webhook 规则未配置 secret，已拒绝未签名请求")
        if not signature:
            raise WebhookRejected("缺少 webhook 签名")
        expected = "sha256=" + hmac.new(
            secret.encode("utf-8"), body, hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(expected, signature):
            raise WebhookRejected("webhook 签名不匹配")
        if record.event_filter:
            allowed = {item.strip() for item in record.event_filter.split(",") if item.strip()}
            if allowed and event not in allowed:
                raise WebhookRejected(f"事件 {event} 不在过滤清单里")
        return record

    async def due_intervals(self) -> list[Automation]:
        """取到期的周期任务（-next_run_at <= now），并推进下次时间。"""
        rows = await self.session.scalars(
            select(Automation).where(
                Automation.trigger_type == "interval",
                Automation.enabled.is_(True),
                Automation.next_run_at.is_not(None),
                Automation.next_run_at <= utcnow(),
            )
        )
        due = list(rows.all())
        for record in due:
            record.last_run_at = utcnow()
            if record.interval_seconds:
                record.next_run_at = utcnow() + timedelta(seconds=record.interval_seconds)
        if due:
            await self.session.flush()
        return due

    async def trigger(
        self,
        record: Automation,
        trigger: str,
        *,
        event: str = "",
        payload: dict[str, Any] | None = None,
    ) -> AutomationRun:
        """执行一条规则的动作，记一条 AutomationRun。"""
        run = AutomationRun(
            id=new_id("auto_run"),
            automation_id=record.id,
            trigger=trigger,
            event=event,
            status="pending",
            result={},
        )
        self.session.add(run)
        await self.session.flush()
        try:
            result = await self._perform_action(record, trigger, event, payload or {})
            run.status = "completed"
            run.result = result
            run.created_task_id = result.get("task_id")
        except Exception as exc:  # noqa: BLE001 - 触发失败要记下来，不能影响调度循环
            run.status = "failed"
            run.error = str(exc)
            logger.warning("自动化 %s 触发失败：%s", record.id, exc)
        await self.session.flush()
        return run

    async def _perform_action(
        self,
        record: Automation,
        trigger: str,
        event: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """执行动作：create_task（建任务走正常审批）或 notify（通知）。"""
        prompt = self._render_prompt(record.action_prompt, trigger, event, payload)
        if record.action == "create_task":
            await self._ensure_automation_conversation()
            service = TaskService(self.session)
            # 幂等键：同一规则 + 同一事件只建一个任务（防 webhook 重投重复建）
            idempotency_key = f"auto:{record.id}:{trigger}:{event}:{payload.get('delivery_id', '')}"
            task = await service.create_task(
                prompt,
                AUTOMATION_CONVERSATION_ID,
                idempotency_key=idempotency_key or None,
            )
            return {"task_id": task.id, "prompt": truncate(prompt, 200)}

        # notify：延迟导入，避免自动化模块强依赖通知通道配置
        from agent.services.notifier import notify

        sent = await notify(f"自动化：{record.name}", truncate(prompt, 300))
        return {"notified": sent, "prompt": truncate(prompt, 200)}

    async def _ensure_automation_conversation(self) -> None:
        """确保自动化专用会话存在（create_task 需要 conversation_id）。"""
        from agent.db.models import Conversation

        existing = await self.session.get(Conversation, AUTOMATION_CONVERSATION_ID)
        if existing is None:
            self.session.add(
                Conversation(
                    id=AUTOMATION_CONVERSATION_ID,
                    user_id=DEFAULT_USER_ID,
                    title="自动化任务",
                )
            )
            await self.session.flush()

    @staticmethod
    def _render_prompt(
        template: str, trigger: str, event: str, payload: dict[str, Any]
    ) -> str:
        """把触发上下文渲染进动作提示词（支持简单占位符，未知占位符留空）。"""
        context = {
            "trigger": trigger,
            "event": event,
            "payload": json.dumps(payload, ensure_ascii=False)[:1000],
        }
        rendered = template
        for key, value in context.items():
            rendered = rendered.replace(f"{{{{{key}}}}}", value)
        return rendered.strip() or f"自动化触发：{trigger}/{event}"

    async def recent_runs(self, limit: int = 50) -> list[AutomationRun]:
        """最近的触发记录。"""
        rows = await self.session.scalars(
            select(AutomationRun).order_by(AutomationRun.created_at.desc()).limit(limit)
        )
        return list(rows.all())


def analyze_failure(
    task: Task, subtasks: Sequence[Any], runs: Sequence[Any]
) -> dict[str, Any]:
    """失败后重规划建议（纯函数，阶段 5）。

    只分析不执行：给出根因分类与下一步建议，供用户审批。
    绝不自动改生产环境或发布版本 —— 那是用户保留的最终决定权。
    """
    failed = [item for item in subtasks if getattr(item, "status", "") == "failed"]
    timeout = [item for item in subtasks if getattr(item, "status", "") == "timeout"]
    blocked = [item for item in subtasks if getattr(item, "status", "") == "blocked"]
    no_agent = [
        run for run in runs
        if "无可用 Agent" in str(getattr(run, "error", "") or "")
    ]
    suggestions: list[str] = []
    if no_agent:
        suggestions.append("有子任务因无可用 Agent 失败：检查 Agent 是否启用/在线，或放宽能力匹配。")
    if timeout:
        suggestions.append("有子任务超时：调大 Agent 超时时间，或把子任务拆得更小。")
    if blocked:
        suggestions.append("有子任务被阻塞：检查依赖与审批状态后重试。")
    if failed and not no_agent:
        suggestions.append("有子任务执行失败：查看错误信息，修复后重新发起对应子任务。")
    if not suggestions:
        suggestions.append("未识别到明确根因，建议查看执行日志后人工分析。")
    return {
        "task_id": task.id,
        "status": task.status,
        "failed_count": len(failed),
        "timeout_count": len(timeout),
        "blocked_count": len(blocked),
        "suggestions": suggestions,
        "auto_execute": False,  # 永远不自动执行，需用户审批
    }
