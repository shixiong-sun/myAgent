"""对话接口：/api/chat。

一条请求的完整处理链：
    1. 建/取会话，记下用户原话；
    2. 意图分类（闲聊 / 执行任务 / 查进度）；
    3. 分流：
         chat         → chat_graph 直接回复
         query_status → 查最近任务
         execute_task → 建任务 → planning_graph 生成方案 → 停在等待审批
    4. 返回：闲聊只有 reply；任务类带 task_id + plan。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from agent.agents.registry import agent_registry
from agent.agents.safety import UnsafeAgentRequest, resolve_working_directory
from agent.api.deps import require_token
from agent.config.settings import Settings, get_settings
from agent.core.logging import get_logger
from agent.core.utils import truncate
from agent.db.models import Subtask
from agent.db.session import session_dep
from agent.schemas.enums import AgentStatus, Intent, TaskStatus
from agent.schemas.task import (
    ChatResponse,
    ExecutionPlan,
    SubtaskBrief,
    SubtaskPlan,
    TaskCreateRequest,
)
from agent.services.registry import registry
from agent.services.retrieval import retrieve_past_context
from agent.services.task_service import TaskService
from agent.workflow.checkpoint import get_planning_graph
from agent.workflow.graph import chat_graph
from agent.workflow.intent import classify_intent
from agent.workflow.memory import spawn_capture

logger = get_logger(__name__)

router = APIRouter(prefix="/api", tags=["chat"])


def _explicit_working_directory(request: TaskCreateRequest) -> str | None:
    """校验请求里显式指定的工作目录；明显非法路径直接 400，不静默忽略。

    用户显式给路径就是明确意图，静默丢弃会让他以为 Agent 会在那里干活，
    实际却跑在默认目录；这里宁可报错让他改。

    只做**形状**校验（绝对路径、无 .. 逃逸）：真正的执行机器可能是 Mac，
    云端根本没有那个目录，不能因为「服务器上没这个路径」就把任务拦下来。
    存在性与白名单由执行端（CliAdapter / Agent Host）最终校验。
    """
    raw = request.working_directory
    if raw is None:
        return None
    candidate = raw.strip()
    if not candidate:
        raise HTTPException(status_code=400, detail="工作目录不能为空")
    try:
        return resolve_working_directory(candidate, mode="declared")
    except UnsafeAgentRequest as exc:
        raise HTTPException(
            status_code=400, detail=f"工作目录不可用：{exc}"
        ) from exc


@router.post("/chat", response_model=ChatResponse)
async def chat(
    request: TaskCreateRequest,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> ChatResponse:
    """收一句话，决定是聊天还是干活。"""
    # 先校验显式工作目录：非法请求不该在会话里留下任何痕迹
    explicit_directory = _explicit_working_directory(request)
    service = TaskService(session)

    # ---- 1. 会话 ----
    conversation_id = request.conversation_id
    if conversation_id:
        if await service.get_conversation(conversation_id) is None:
            raise HTTPException(status_code=404, detail="会话不存在")
    else:
        conversation = await service.create_conversation(title=truncate(request.message, 40))
        conversation_id = conversation.id
    await service.add_message(conversation_id, "user", request.message)

    # ---- 2. 意图 ----
    intent, reason = await classify_intent(request.message)

    # ---- 3a. 查进度 ----
    if intent is Intent.QUERY_STATUS:
        recent = await service.list_tasks(limit=5)
        if not recent:
            reply = "目前还没有任何任务记录。"
        else:
            lines = [f"· {t.id} [{t.status}] {t.title}" for t in recent]
            reply = "最近的任务：\n" + "\n".join(lines)
        await service.add_message(conversation_id, "assistant", reply)
        return ChatResponse(intent=intent.value, reply=reply)

    # ---- 3b. 闲聊 ----
    if intent is Intent.CHAT:
        settings = get_settings()
        # 本会话历史：给人「接得上话」的感觉（最后一条是刚写入的这句，去掉）
        history: list[dict[str, str]] = []
        if settings.chat_history_limit > 0:
            history_rows = await service.messages_of(
                conversation_id, limit=settings.chat_history_limit + 1
            )
            history = [
                {"role": row.role, "content": row.content} for row in history_rows[:-1]
            ][-settings.chat_history_limit:]

        try:
            result = await chat_graph.ainvoke(
                {
                    "user_input": request.message,
                    "history": history,
                    "past_context": await retrieve_past_context(
                        session, request.message, conversation_id
                    ),
                    "memories": await service.memory_prompt_text(
                        limit=settings.memory_prompt_limit
                    ),
                }
            )
            reply = str(result.get("reply") or "").strip() or "（模型没有返回内容）"
        except Exception as exc:  # noqa: BLE001 - 模型不可用不该 500
            logger.exception("闲聊回复失败")
            reply = f"模型暂时不可用：{exc}"
        await service.add_message(conversation_id, "assistant", reply)
        # 后台提取「值得长期记住的事实」（不阻塞回复，失败只记日志）
        spawn_capture(request.message, reply)
        return ChatResponse(intent=intent.value, reply=reply)

    # ---- 3c. 执行任务 ----
    settings = get_settings()
    if settings.orchestrator_mode == "agents":
        return await _execute_with_agents(
            request=request,
            service=service,
            conversation_id=conversation_id,
            intent=intent,
            settings=settings,
            explicit_directory=explicit_directory,
        )

    # local 模式：沿用旧的 ExecutionPlan + 本地执行器链路（一行不动）
    catalog = registry.capability_catalog_text()
    if not catalog:
        reply = (
            "现在没有在线的本地执行器，我无法操作你的 Mac。\n"
            "先在终端跑 `xiaoxiao-executor`（或 `make executor`）让它上线，再试一次。"
        )
        await service.add_message(conversation_id, "assistant", reply)
        return ChatResponse(intent=intent.value, reply=reply)

    task = await service.create_task(
        user_input=request.message,
        conversation_id=conversation_id,
        intent=intent.value,
        idempotency_key=request.idempotency_key,
        working_directory=explicit_directory,
    )

    # 幂等命中：直接把已有任务的方案返回，不重复规划
    if task.status != TaskStatus.PENDING.value and task.plan:
        return ChatResponse(
            intent=task.intent,
            reply="这个请求之前已经处理过，返回已有任务的方案。",
            task_id=task.id,
            status=task.status,
            plan=ExecutionPlan.model_validate(task.plan),
            working_directory=task.working_directory,
        )

    await service.mark_planning(task)

    # 长期记忆注入：模型据此选择路径/口径，不用每次让用户重复
    memories_text = await service.memory_prompt_text(
        limit=get_settings().memory_prompt_limit
    )

    try:
        result = await get_planning_graph().ainvoke(
            {
                "user_input": request.message,
                "task_id": task.id,
                "capability_catalog": catalog,
                "memories": memories_text,
            },
            # thread_id 用 task_id：一个任务一个图线程，审批恢复时才找得到
            config={"configurable": {"thread_id": task.id}},
        )
    except Exception as exc:  # noqa: BLE001 - 规划失败要把任务标死，不能留 planning
        logger.exception("规划失败")
        await service.finish(task, TaskStatus.FAILED, error=f"规划失败：{exc}")
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY, detail=f"规划失败：{exc}"
        ) from exc

    plan_data = result.get("plan")
    if not plan_data:
        await service.finish(task, TaskStatus.FAILED, error="规划没有产出方案")
        raise HTTPException(status_code=502, detail="规划没有产出方案")

    plan = ExecutionPlan.model_validate(plan_data)
    await service.save_plan(task, plan)

    reply = str(result.get("reply") or "方案已就绪，请审批。")
    if "__interrupt__" in result:
        reply += "（已暂停，等待你的批准）"
    await service.add_message(
        conversation_id, "assistant", reply, {"task_id": task.id, "kind": "plan"}
    )
    logger.info("意图=%s 理由=%s 任务=%s 状态=%s", intent.value, reason, task.id, task.status)
    return ChatResponse(
        intent=intent.value,
        reply=reply,
        task_id=task.id,
        status=task.status,
        plan=plan,
        working_directory=task.working_directory,
    )


# ====================================================================
# agents 模式：planner → 子任务落库 → 等审批
# ====================================================================


def _plan_from_dict(data: dict[str, Any]) -> SubtaskPlan:
    """把图状态里的子任务快照还原成 SubtaskPlan。"""
    depends_raw = data.get("depends_on") or []
    depends_on = [str(dep) for dep in depends_raw] if isinstance(depends_raw, list) else []
    return SubtaskPlan(
        id=str(data.get("id") or "").strip(),
        title=str(data.get("title") or "").strip(),
        description=str(data.get("description") or data.get("title") or "").strip(),
        capability=str(data.get("capability") or "").strip(),
        depends_on=depends_on,
        requires_approval=bool(data.get("requires_approval", False)),
    )


def _brief_from_plan(plan: SubtaskPlan) -> SubtaskBrief:
    """规划结果里给用户看的摘要（用计划内 ID s1/s2，便于对上依赖）。"""
    return SubtaskBrief(
        id=plan.id,
        title=plan.title,
        capability=plan.capability,
        depends_on=list(plan.depends_on),
    )


def _briefs_from_rows(rows: Sequence[Subtask]) -> list[SubtaskBrief]:
    """把已落库的子任务还原成对外摘要（DB ID 映射回 s1/s2）。"""
    ref = {row.id: f"s{row.seq}" for row in rows}
    return [
        SubtaskBrief(
            id=ref[row.id],
            title=row.title,
            capability=row.capability,
            depends_on=[ref.get(dep, dep) for dep in (row.dependencies or [])],
        )
        for row in rows
    ]


async def _execute_with_agents(
    *,
    request: TaskCreateRequest,
    service: TaskService,
    conversation_id: str,
    intent: Intent,
    settings: Settings,
    explicit_directory: str | None = None,
) -> ChatResponse:
    """Agents 模式执行入口：规划子任务 DAG 并落库，停在等待审批。

    与 local 模式的关键区别：
        不再要求「有在线本地执行器」，而是要求「有可用 Agent」；
        规划产物是子任务列表，不是 ExecutionPlan。
    """
    agents = agent_registry.list_agents()
    if not agents:
        # 注册表可能还没加载（例如测试直接起 ASGI），补一次；
        # 生产环境 lifespan 已经加载好，这里不会重复查库。
        agents = await agent_registry.load_from_db()
    available = [
        agent
        for agent in agents
        if agent.enabled
        and agent.status not in {AgentStatus.OFFLINE.value, AgentStatus.ERROR.value}
    ]
    if not available:
        reply = (
            "当前没有可用的 Agent，无法拆任务。\n"
            "请检查 config/agents.yaml 的配置与 Agent 的启用状态后再试。"
        )
        await service.add_message(conversation_id, "assistant", reply)
        return ChatResponse(intent=intent.value, reply=reply)

    capabilities = sorted(
        {cap for agent in available for cap in agent.capabilities}
    )

    task = await service.create_task(
        user_input=request.message,
        conversation_id=conversation_id,
        intent=intent.value,
        idempotency_key=request.idempotency_key,
        working_directory=explicit_directory,
    )

    # 幂等命中：已有子任务方案就直接返回，不重复规划
    existing_subtasks = await service.list_subtasks(task.id)
    if task.status != TaskStatus.PENDING.value and existing_subtasks:
        return ChatResponse(
            intent=task.intent,
            reply="这个请求之前已经处理过，返回已有的子任务方案。",
            task_id=task.id,
            status=task.status,
            subtasks=_briefs_from_rows(existing_subtasks),
            working_directory=task.working_directory,
        )

    await service.mark_planning(task)
    memories_text = await service.memory_prompt_text(
        limit=settings.memory_prompt_limit
    )

    try:
        result = await get_planning_graph().ainvoke(
            {
                "user_input": request.message,
                "task_id": task.id,
                "memories": memories_text,
                "agent_capabilities": capabilities,
            },
            config={"configurable": {"thread_id": task.id}},
        )
    except Exception as exc:  # noqa: BLE001 - 规划失败要把任务标死
        logger.exception("子任务规划失败")
        await service.finish(task, TaskStatus.FAILED, error=f"规划失败：{exc}")
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY, detail=f"规划失败：{exc}"
        ) from exc

    raw_subtasks = result.get("subtasks") or []
    plans = [
        _plan_from_dict(item) for item in raw_subtasks if isinstance(item, dict)
    ]
    plans = [
        plan
        for plan in plans
        if plan.id and plan.title and plan.capability
    ]
    if not plans:
        await service.finish(task, TaskStatus.FAILED, error="规划没有产出子任务")
        raise HTTPException(status_code=502, detail="规划没有产出子任务")

    await service.store_subtasks(task.id, plans)
    # 工作目录优先级：请求里显式指定 > 规划器（模型值/代码推断）。
    # 规划结果已通过安全校验；越界/不存在时 planner 会给 None。
    planned_directory = result.get("working_directory")
    if explicit_directory is None and planned_directory:
        await service.set_working_directory(task, str(planned_directory))

    reply = str(result.get("reply") or "子任务方案已就绪，请审批。")
    if "__interrupt__" in result:
        reply += "（已暂停，等待你的批准）"
    await service.add_message(
        conversation_id, "assistant", reply, {"task_id": task.id, "kind": "subtasks"}
    )
    logger.info(
        "意图=%s 任务=%s 状态=%s 子任务=%d",
        intent.value,
        task.id,
        task.status,
        len(plans),
    )
    return ChatResponse(
        intent=intent.value,
        reply=reply,
        task_id=task.id,
        status=task.status,
        subtasks=[_brief_from_plan(plan) for plan in plans],
        working_directory=task.working_directory,
    )

