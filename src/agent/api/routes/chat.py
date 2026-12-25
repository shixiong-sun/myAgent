"""对话接口：/api/chat。

一条请求的完整处理链：
    1. 建/取会话，记下用户原话；
    2. 意图分类（闲聊 / 执行任务 / 查进度）；
    3. 分流：
         chat         → chat_graph 直接回复
         query_status → 查最近任务
         execute_task → 建任务 → 自动规划 → 自动批准 → 后台执行
    4. 返回：闲聊只有 reply；任务类带 task_id + plan。
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from agent.agents.registry import agent_registry
from agent.agents.safety import UnsafeAgentRequest, resolve_working_directory
from agent.api.deps import require_token
from agent.config.settings import PROJECT_ROOT, Settings, get_settings
from agent.core.logging import get_logger
from agent.core.utils import truncate
from agent.db.models import Subtask
from agent.db.session import get_session_factory, session_dep
from agent.models.factory import build_llm
from agent.schemas.enums import (
    AgentStatus,
    ApprovalDecision,
    Intent,
    RiskLevel,
    TaskStatus,
)
from agent.schemas.task import (
    ChatResponse,
    ExecutionPlan,
    SubtaskBrief,
    SubtaskPlan,
    TaskCreateRequest,
)
from agent.services.dispatcher import dispatcher
from agent.services.registry import registry
from agent.services.retrieval import retrieve_past_context
from agent.services.task_service import TaskService
from agent.workflow.checkpoint import get_planning_graph
from agent.workflow.graph import chat_graph
from agent.workflow.intent import classify_intent
from agent.workflow.memory import spawn_capture
from agent.workflow.nodes import _reply_text, build_chat_messages
from agent.workflow.risk_policy import (
    contains_high_impact_action,
    requires_subtask_approval,
)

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


def _apply_attachments(request: TaskCreateRequest) -> None:
    """把附件 id 换成落盘路径，追加进这条消息的正文。

    直接改写 `request.message`：下游（意图分类 / 规划 / 闲聊）都读这一个字段，
    改在这里比在每个分支各加一遍参数安全。agent 本来就能读文件，
    所以只给路径，不塞二进制。
    """
    ids = [item for item in (request.attachments or []) if item.strip()]
    if not ids:
        return

    base = Path(get_settings().attachments_dir)
    if not base.is_absolute():
        base = PROJECT_ROOT / base  # 相对路径一律以仓库根为基准
    paths: list[str] = []
    for attachment_id in ids:
        if not re.fullmatch(r"[0-9a-f]{32}", attachment_id.strip()):
            raise HTTPException(status_code=400, detail=f"附件 id 不合法：{attachment_id}")
        folder = base / attachment_id.strip()
        files = sorted(p for p in folder.iterdir() if p.is_file()) if folder.is_dir() else []
        if not files:
            raise HTTPException(status_code=404, detail=f"附件不存在：{attachment_id}")
        paths.append(str(files[0]))

    listing = "\n".join(f"- {path}" for path in paths)
    request.message = (
        f"{request.message}\n\n[用户随这条消息附带了文件，可直接读取路径]\n{listing}"
    )


@router.post("/chat", response_model=ChatResponse)
async def chat(
    request: TaskCreateRequest,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> ChatResponse:
    """收一句话，决定是聊天还是干活（非流式；流式见 /chat/stream）。"""
    return await _chat_core(request, session)


async def _chat_core(
    request: TaskCreateRequest,
    session: AsyncSession,
    on_delta: Callable[[str], Awaitable[None]] | None = None,
    meta_out: dict[str, str] | None = None,
) -> ChatResponse:
    """对话主链。`on_delta` 非空时闲聊走真流式（模型吐一块转一块）。

    流式与非流式共用这一份逻辑：会话、意图、方案、记忆都走同一条路，
    只有「闲聊回复」这一步换成了 `astream`，别的地方不许分叉。
    """
    # 先校验显式工作目录与附件：非法请求不该在会话里留下任何痕迹
    explicit_directory = _explicit_working_directory(request)
    _apply_attachments(request)
    service = TaskService(session)
    # ---- 1. 会话 ----
    conversation_id = request.conversation_id
    if conversation_id:
        if await service.get_conversation(conversation_id) is None:
            raise HTTPException(status_code=404, detail="会话不存在")
    else:
        conversation = await service.create_conversation(title=truncate(request.message, 40))
        conversation_id = conversation.id
    if meta_out is not None:
        meta_out["conversation_id"] = conversation_id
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

        state: Any = {
            "user_input": request.message,
            "history": history,
            "past_context": await retrieve_past_context(
                session, request.message, conversation_id
            ),
            "memories": await service.memory_prompt_text(
                limit=settings.memory_prompt_limit
            ),
        }
        if on_delta is None:
            try:
                result = await chat_graph.ainvoke(state)
                reply = str(result.get("reply") or "").strip() or "（模型没有返回内容）"
            except Exception as exc:  # noqa: BLE001 - 模型不可用不该 500
                logger.exception("闲聊回复失败")
                reply = f"模型暂时不可用：{exc}"
        else:
            # 真流式：同一份提示词（build_chat_messages）喂给 astream，边收边推
            pieces: list[str] = []
            llm = build_llm()
            try:
                async for chunk in llm.astream(build_chat_messages(state)):
                    text = _reply_text(chunk)
                    if not text:
                        continue
                    pieces.append(text)
                    await on_delta(text)
                reply = "".join(pieces).strip() or "（模型没有返回内容）"
            except Exception as exc:  # noqa: BLE001 - 模型不可用不该 500
                logger.exception("闲聊流式回复失败")
                reply = f"模型暂时不可用：{exc}"
                await on_delta(reply)
            finally:
                # 每次请求新建一个 ChatOpenAI，它背后是 httpx 连接池：
                # 不关就会一直攒着，长驻服务里迟早耗尽 fd
                await _close_llm(llm)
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
    plan_text = "\n".join(
        [
            request.message,
            plan.title,
            plan.summary,
            *(step.title + " " + str(step.parameters) for step in plan.steps),
        ]
    )
    requires_approval = (
        plan.risk is RiskLevel.HIGH
        or any(step.risk is RiskLevel.HIGH for step in plan.steps)
        or contains_high_impact_action(plan_text)
    )
    if requires_approval:
        await service.transition(task, TaskStatus.AWAITING_APPROVAL)
        reply = "方案已生成，检测到高风险操作；请先批准方案，再开始执行。"
    else:
        await service.record_approval(
            task,
            ApprovalDecision.APPROVE,
            comment="系统自动批准普通任务；高风险操作由审批策略单独拦截",
        )
        # 规划提出的长期记忆只在自动批准后落库。
        for key, value in (plan.remember or {}).items():
            if str(key).strip():
                await service.set_memory(str(key).strip(), str(value))
        dispatcher.spawn(task.id)
        reply = "方案已生成，已自动开始执行。"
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
# agents 模式：planner → 风险复核 → 子任务落库 → 分层审批 → 后台调度
# ====================================================================


def _plan_from_dict(data: dict[str, Any], goal: str = "") -> SubtaskPlan:
    """还原子任务，并用服务端策略覆盖模型漏报的高风险动作。"""
    depends_raw = data.get("depends_on") or []
    depends_on = [str(dep) for dep in depends_raw] if isinstance(depends_raw, list) else []
    title = str(data.get("title") or "").strip()
    description = str(data.get("description") or title).strip()
    capability = str(data.get("capability") or "").strip()
    requires_approval = requires_subtask_approval(
        goal=goal,
        title=title,
        description=description,
        capability=capability,
        model_requested=data.get("requires_approval") is True,
    )
    return SubtaskPlan(
        id=str(data.get("id") or "").strip(),
        title=title,
        description=description,
        capability=capability,
        depends_on=depends_on,
        requires_approval=requires_approval,
    )


def _brief_from_plan(plan: SubtaskPlan) -> SubtaskBrief:
    """规划结果里给用户看的摘要（用计划内 ID s1/s2，便于对上依赖）。"""
    return SubtaskBrief(
        id=plan.id,
        title=plan.title,
        capability=plan.capability,
        depends_on=list(plan.depends_on),
        requires_approval=plan.requires_approval,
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
            requires_approval=row.requires_approval,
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
    """Agents 模式执行入口：规划子任务 DAG、自动批准并启动后台调度。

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
        _plan_from_dict(item, request.message)
        for item in raw_subtasks
        if isinstance(item, dict)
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
    await service.record_approval(
        task,
        ApprovalDecision.APPROVE,
        comment="系统自动批准任务目标；高风险子任务仍需单独确认",
    )
    # 工作目录优先级：请求里显式指定 > 规划器（模型值/代码推断）。
    # 规划结果已通过安全校验；越界/不存在时 planner 会给 None。
    planned_directory = result.get("working_directory")
    if explicit_directory is None and planned_directory:
        await service.set_working_directory(task, str(planned_directory))

    dispatcher.spawn_orchestrated(task.id)
    approval_count = sum(1 for plan in plans if plan.requires_approval)
    reply = (
        f"子任务规划完成，已自动开始调度；其中 {approval_count} 个高风险子任务会在执行前等待确认。"
        if approval_count
        else "子任务规划完成，已自动开始调度 Agent 执行。"
    )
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



async def _close_llm(llm: Any) -> None:
    """尽力关掉模型客户端底层的 HTTP 连接池（关不掉也不影响回复）。"""
    client = getattr(llm, "async_client", None)
    close = getattr(client, "close", None)
    if close is None:
        return
    try:
        await close()
    except Exception:  # noqa: BLE001 - 关闭失败不该冒泡到用户
        logger.debug("关闭模型客户端失败", exc_info=True)


def _sse(event: str, data: Any) -> str:
    """一条 SSE 帧。客户端只认 event 名，以后加事件不破坏旧客户端。"""
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@router.post("/chat/stream")
async def chat_stream(
    request: TaskCreateRequest,
    _: None = Depends(require_token),
) -> StreamingResponse:
    """SSE 版 /chat：闲聊逐字推，任务类把方案一次性推完。

    事件顺序：`open` → `meta{conversation_id}` → 若干个 `delta{text}`
    → 可选 `task{...完整 ChatResponse}` → `done`；出错给 `error{message}`。

    为什么自己在生成器里开会话：流式响应要在依赖清理之后继续跑，
    用 `session_dep` 拿到的会话可能已经被关掉。
    """
    queue: asyncio.Queue[tuple[str, Any] | None] = asyncio.Queue()
    meta: dict[str, str] = {}

    async def push_delta(text: str) -> None:
        await queue.put(("delta", {"text": text}))

    async def run() -> None:
        try:
            async with get_session_factory()() as session:
                response = await _chat_core(
                    request, session, on_delta=push_delta, meta_out=meta
                )
            # 任务类：把完整方案一次性交给客户端（它自己决定渲染方案卡还是进度）
            if response.task_id:
                await queue.put(("task", response.model_dump(mode="json")))
        except Exception as exc:  # noqa: BLE001 - 流里不能抛，转成 error 事件
            logger.exception("流式对话失败")
            await queue.put(("error", {"message": str(exc)}))
        finally:
            await queue.put(None)

    async def gen() -> AsyncIterator[str]:
        yield _sse("open", {})
        runner = asyncio.create_task(run())
        meta_sent = False
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                kind, payload = item
                if not meta_sent and "conversation_id" in meta:
                    yield _sse("meta", {"conversation_id": meta["conversation_id"]})
                    meta_sent = True
                yield _sse(kind, payload)
            if not meta_sent and "conversation_id" in meta:
                yield _sse("meta", {"conversation_id": meta["conversation_id"]})
        finally:
            # 客户端中途断开时生成器会被关掉：这里必须取消后台任务，
            # 否则它会带着一个已关闭 loop 的连接继续跑（现象是下一个用例报
            # RuntimeError: Event loop is closed）
            if not runner.done():
                runner.cancel()
            try:
                await runner
            except (asyncio.CancelledError, Exception):  # noqa: BLE001 - 收尾不抛
                pass
        yield _sse("done", {})

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            # nginx 反代必须禁缓冲，否则 token 会被攒成一批再吐
            "X-Accel-Buffering": "no",
        },
    )
