"""LangGraph 工作流节点。

分工（记住这条边界，以后加功能才不会乱）：
    节点只负责「思考」：调模型、产方案、算风险，返回 dict 给状态。
    节点绝不写数据库、绝不发 WebSocket —— 那些是 services/ 的事。
"""

from __future__ import annotations

import json
from typing import Any

from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage
from langgraph.types import interrupt

from agent.config.settings import Settings, get_settings
from agent.core.logging import get_logger
from agent.core.utils import extract_json_object
from agent.models.factory import build_llm
from agent.schemas.enums import RiskLevel
from agent.schemas.task import ExecutionPlan
from agent.workflow.planner import plan_subtasks
from agent.workflow.prompts import CHAT_SYSTEM, PLAN_SYSTEM, PLAN_USER
from agent.workflow.state import PlanningState

logger = get_logger(__name__)

# 各能力的「最低风险等级」。
# 目的：模型可能把 shell.run 标成 low，这里强制拉高，不让它自己降级。
CAPABILITY_BASE_RISK: dict[str, RiskLevel] = {
    "system.info": RiskLevel.LOW,
    "disk.usage": RiskLevel.LOW,
    "process.list": RiskLevel.LOW,
    "git.status": RiskLevel.LOW,
    "file.read": RiskLevel.MEDIUM,
    "shell.run": RiskLevel.MEDIUM,
    "system.restart": RiskLevel.HIGH,
}

_RISK_ORDER = {RiskLevel.LOW: 0, RiskLevel.MEDIUM: 1, RiskLevel.HIGH: 2}


def _reply_text(response: Any) -> str:
    """把模型回复统一成字符串（DeepSeek 有时返回 list[dict] 形式的内容块）。"""
    content = getattr(response, "content", response)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and "text" in item:
                parts.append(str(item["text"]))
            else:
                parts.append(str(item))
        return "".join(parts)
    return str(content)


async def ask_json(system: str, user: str, retries: int = 2) -> dict[str, Any]:
    """让模型输出 JSON，并做「解析失败就带着错误重试」的兜底。

    为什么不直接用 with_structured_output：
        DeepSeek 的 OpenAI 兼容接口对 function calling 的支持不如官方，
        实测偶尔不返回 tool_calls。用「提示词 + 宽容解析 + 重试」更稳。
    """
    llm = build_llm()
    messages: list[AnyMessage] = [SystemMessage(content=system), HumanMessage(content=user)]
    last_error: Exception | None = None

    for attempt in range(retries + 1):
        response = await llm.ainvoke(messages)
        text = _reply_text(response)
        try:
            return extract_json_object(text)
        except ValueError as exc:
            last_error = exc
            logger.warning("第 %d 次解析 JSON 失败：%s", attempt + 1, exc)
            # 把失败的输出和错误一起回喂，比单纯重试成功率高得多
            messages.append(AIMessage(content=text))
            messages.append(
                HumanMessage(
                    content=f"上面的输出不是合法 JSON（{exc}）。请只输出一个 JSON 对象，不要任何解释、不要代码块。"
                )
            )

    raise RuntimeError(f"模型连续 {retries + 1} 次没有返回合法 JSON：{last_error}")


def _normalize_risk(step_risk: RiskLevel, capability: str) -> RiskLevel:
    """按能力基线把风险等级拉到不会低于基线。"""
    base = CAPABILITY_BASE_RISK.get(capability, RiskLevel.LOW)
    return step_risk if _RISK_ORDER[step_risk] >= _RISK_ORDER[base] else base


def _max_risk(levels: list[RiskLevel]) -> RiskLevel:
    """取最高风险等级。"""
    if not levels:
        return RiskLevel.LOW
    return max(levels, key=lambda level: _RISK_ORDER[level])


async def _plan_agent_subtasks(state: PlanningState) -> dict[str, Any]:
    """Agents 模式规划：产出子任务 DAG（只写 state，不落库）。"""
    planned = await plan_subtasks(
        state.get("user_input", ""),
        memories=state.get("memories") or "",
        agent_capabilities=state.get("agent_capabilities") or [],
    )
    plans = planned.subtasks
    risk = (
        RiskLevel.MEDIUM
        if any(plan.requires_approval for plan in plans)
        else RiskLevel.LOW
    )
    summary = "、".join(f"{plan.id} {plan.title}" for plan in plans)
    return {
        "subtasks": [plan.to_dict() for plan in plans],
        "working_directory": planned.working_directory,
        "risk": risk.value,
        "reply": (
            f"方案已就绪：共 {len(plans)} 个子任务（{summary}），"
            "等待你的批准。"
        ),
    }


async def plan_node(state: PlanningState) -> dict[str, Any]:
    """核心规划节点：把用户一句话变成结构化的可执行方案。"""
    settings = get_settings()
    # agents 模式：拆子任务 DAG，交给调度中心按能力选 Agent。
    # local 模式继续走下面的 ExecutionPlan 老链路，逻辑一行不动。
    if settings.orchestrator_mode == "agents":
        return await _plan_agent_subtasks(state)

    catalog = state.get("capability_catalog") or "（当前没有在线设备，无法执行）"
    user_input = state.get("user_input", "")
    memories_text = state.get("memories") or "（暂无）"

    data = await ask_json(
        system=PLAN_SYSTEM.format(max_steps=settings.max_plan_steps),
        user=PLAN_USER.format(
            user_input=user_input, memories=memories_text, catalog=catalog
        ),
    )

    try:
        plan = ExecutionPlan.model_validate(data)
    except Exception as exc:  # noqa: BLE001 - 模型输出不可信，任何异常都要转成可读错误
        raise RuntimeError(f"模型给的方案结构不合法：{exc}") from exc

    # --- 能力白名单过滤：模型可能凭空造能力名，这里直接砍掉 ---
    available = {line.split(":")[0].strip().lstrip("- ") for line in catalog.splitlines() if ":" in line}
    kept = [step for step in plan.steps if not available or step.capability in available]
    dropped = [step.capability for step in plan.steps if available and step.capability not in available]
    if dropped:
        logger.warning("方案里有不可用的能力，已剔除：%s", dropped)
    if not kept:
        raise RuntimeError(f"方案里没有任何可用能力（模型想用：{dropped or '空方案'}）")

    plan.steps = kept
    plan.resequence()

    # --- shell.run 预检：本地沙箱一定会拒的命令，别让用户白批一次 ---
    # 这里调的是纯函数（sandbox.check_command），不碰数据库也不发消息，仍然属于「思考」。
    from agent.executor.sandbox import SandboxError, check_command

    runnable = []
    for step in plan.steps:
        if step.capability == "shell.run":
            command = str((step.parameters or {}).get("command") or "")
            try:
                check_command(command)
            except SandboxError as exc:
                logger.warning("方案里的命令会被沙箱拒绝，已剔除：%s（%s）", command, exc)
                plan.risk_notes.append(f"第 {step.seq} 步命令被沙箱拒绝（{exc}），已剔除")
                continue
        runnable.append(step)
    if not runnable:
        raise RuntimeError("方案里所有 shell 命令都会被沙箱拒绝，请换个做法（只读命令）")
    plan.steps = runnable
    plan.resequence()

    # --- 风险重算：不完全信模型 ---
    for step in plan.steps:
        step.risk = _normalize_risk(step.risk, step.capability)
    plan.risk = _max_risk([step.risk for step in plan.steps])
    if plan.risk is not RiskLevel.LOW and not plan.risk_notes:
        plan.risk_notes = [f"包含风险等级 {plan.risk.value} 的操作，请确认后再批准"]

    # 步数上限兜底（模型偶尔无视提示词）
    if len(plan.steps) > settings.max_plan_steps:
        plan.steps = plan.steps[: settings.max_plan_steps]
        plan.risk_notes.append(f"步骤超过 {settings.max_plan_steps} 步，已截断")

    logger.info("方案已生成：%s（%d 步，风险 %s）", plan.title, len(plan.steps), plan.risk.value)
    return {
        "plan": plan.model_dump(mode="json"),
        "risk": plan.risk.value,
        "reply": f"方案已就绪：{plan.title}，共 {len(plan.steps)} 步，预计 {plan.estimated_seconds} 秒。",
    }


def approval_gate_node(state: PlanningState) -> dict[str, Any]:
    """审批闸门：在这里把图「停住」，等用户 approve / reject。

    关键安全约束：
        这里的 interrupt 只是「流程暂停」，不是授权凭据。
        真正执行前，services/dispatcher.py 还会查 task_approvals 表，
        确认有一条 plan_hash 与当前方案一致的 approve 记录。
        而且恢复状态现在虽然落盘了（workflow/checkpoint.py），它依然不是权限：
        checkpoint 只是流程位置，谁能改它（谁有库权限）谁就能"造"一个已暂停的流程。
    """
    plan = state.get("plan") or {}
    decision = interrupt(
        {
            "kind": "approval_required",
            "task_id": state.get("task_id", ""),
            "plan": plan,
            "subtasks": state.get("subtasks", []),
            "risk": state.get("risk", "low"),
            "question": "是否批准执行这个方案？",
        }
    )
    # 恢复时传进来的值形如 {"decision": "approve"} 或 {"decision": "reject"}
    if isinstance(decision, dict):
        value = str(decision.get("decision", "reject"))
    else:
        value = str(decision or "reject")
    return {"decision": value}


def finalize_node(state: PlanningState) -> dict[str, Any]:
    """审批结束后的收尾节点：只产出给用户的一句话，不碰数据库。"""
    if state.get("decision") == "approve":
        if state.get("subtasks"):
            return {"reply": "方案已批准，开始调度 Agent 执行。"}
        return {"reply": "方案已批准，开始下发到本机执行。"}
    return {"reply": "方案已被拒绝，任务不执行。"}


# ====================================================================
# 闲聊图（单独一张图，避免把规划节点拖进闲聊路径）
# ====================================================================


def build_chat_messages(state: PlanningState) -> list[AnyMessage]:
    """拼出闲聊这一轮要发给模型的消息（system + 历史 + 当前这句）。

    抽出来是为了让 `/api/chat/stream` 能拿同一份提示词去 `astream`，
    流式与非流式两条路必须用完全一样的上下文，否则回答会不一样。
    """
    settings = get_settings()

    # 为什么带历史与记忆：只发「当前这一句」时，模型接不上上文的「它叫什么」，
    # 也不知道用户的称呼和常用路径，只能回答「我没有记忆」。

    # 闲聊基础提示词用 prompts.CHAT_SYSTEM（之前这里误用了 .env 的通用 SYSTEM_PROMPT，
    # 导致 CHAT_SYSTEM 成了死代码、模型也不知道「需要动手时提醒加一句帮我执行」）。
    # .env 里的 SYSTEM_PROMPT 仍然生效，作为「额外要求」追加。
    system_text = CHAT_SYSTEM
    extra_prompt = settings.system_prompt.strip()
    if extra_prompt and extra_prompt != Settings.model_fields["system_prompt"].default:
        system_text += f"\n\n额外要求：{extra_prompt}"

    memories_text = str(state.get("memories") or "").strip()
    if memories_text and memories_text != "（暂无）":
        system_text += f"\n\n已知的长期记忆（跨会话的真实事实，优先采用）：\n{memories_text}"

    past_context = str(state.get("past_context") or "").strip()
    if past_context:
        system_text += (
            "\n\n相关历史（系统从你以前的会话里检索到的片段，只作参考；"
            "和当前问题无关就忽略，不要编造片段里没有的细节）：\n"
            f"{past_context}"
        )

    messages: list[AnyMessage] = [SystemMessage(content=system_text)]
    for item in state.get("history") or []:
        content = str(item.get("content") or "").strip()
        if not content:
            continue
        if item.get("role") == "assistant":
            messages.append(AIMessage(content=content))
        else:
            messages.append(HumanMessage(content=content))
    messages.append(HumanMessage(content=state.get("user_input", "")))
    return messages


async def chat_node(state: PlanningState) -> dict[str, Any]:
    """普通对话节点：一个节点到底，回复只依赖 build_chat_messages。"""
    llm = build_llm()
    response = await llm.ainvoke(build_chat_messages(state))
    return {"reply": _reply_text(response).strip()}


def dump_plan_text(plan: dict[str, Any]) -> str:
    """把方案压成几行纯文本，喂给汇报提示词用。"""
    steps = plan.get("steps", [])
    lines = [f"- 第{s.get('seq')}步 {s.get('title')}（{s.get('capability')}）" for s in steps]
    return "\n".join(lines) or "（无）"


def plan_json(plan: dict[str, Any]) -> str:
    """调试用：方案 JSON 字符串。"""
    return json.dumps(plan, ensure_ascii=False, indent=2)
