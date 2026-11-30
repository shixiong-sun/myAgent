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

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from agent.api.deps import require_token
from agent.config.settings import get_settings
from agent.core.logging import get_logger
from agent.core.utils import truncate
from agent.db.session import session_dep
from agent.schemas.enums import Intent, TaskStatus
from agent.schemas.task import ChatResponse, ExecutionPlan, TaskCreateRequest
from agent.services.registry import registry
from agent.services.retrieval import retrieve_past_context
from agent.services.task_service import TaskService
from agent.workflow.checkpoint import get_planning_graph
from agent.workflow.graph import chat_graph
from agent.workflow.intent import classify_intent
from agent.workflow.memory import spawn_capture

logger = get_logger(__name__)

router = APIRouter(prefix="/api", tags=["chat"])


@router.post("/chat", response_model=ChatResponse)
async def chat(
    request: TaskCreateRequest,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> ChatResponse:
    """收一句话，决定是聊天还是干活。"""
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
    )

    # 幂等命中：直接把已有任务的方案返回，不重复规划
    if task.status != TaskStatus.PENDING.value and task.plan:
        return ChatResponse(
            intent=task.intent,
            reply="这个请求之前已经处理过，返回已有任务的方案。",
            task_id=task.id,
            status=task.status,
            plan=ExecutionPlan.model_validate(task.plan),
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
        intent=intent.value, reply=reply, task_id=task.id, status=task.status, plan=plan
    )

