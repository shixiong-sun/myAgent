"""子任务规划器（agents 模式）。

职责边界：
    只负责「思考」——把用户目标拆成带依赖的子任务 DAG。
    不写数据库、不发 WebSocket；落库由 api 层调用 TaskService.store_subtasks()。

为什么要在代码侧做强校验：
    模型输出不可信。提示词写得再清楚，它仍可能发明能力名、写重复 id、
    引用不存在的依赖，甚至依赖成环。任何一条都会让调度器卡死或派给错误的 Agent，
    所以解析之后必须逐条校验；失败先带着错误重试一次，仍失败就退化为单子任务，
    保证用户至少能拿到一个可执行的计划，而不是一个 500。
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection
from typing import Any

from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage

from agent.agents.capability import describe
from agent.agents.safety import UnsafeAgentRequest, resolve_working_directory
from agent.config.settings import get_settings
from agent.core.logging import get_logger
from agent.core.utils import extract_json_object
from agent.models.factory import build_llm
from agent.schemas.task import PlannedWork, SubtaskPlan
from agent.workflow.prompts import SUBTASK_PLAN_SYSTEM, SUBTASK_PLAN_USER

logger = get_logger(__name__)

# 降级时优先使用的能力；它不存在时用可用能力集合里排序最靠前的一个
FALLBACK_CAPABILITY = "code_analysis"
# 解析/校验失败后重试几次（总调用次数 = 1 + PLAN_RETRIES）
PLAN_RETRIES = 1


class PlanValidationError(ValueError):
    """模型给出的子任务 DAG 不合法（消息会原样回喂给模型）。"""


def _reply_text(response: Any) -> str:
    """把模型回复统一成字符串（兼容内容块 list 形式）。"""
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


def _capability_catalog(available: set[str]) -> str:
    """把可用能力拼成提示词清单（带中文说明）。"""
    if not available:
        return "（当前没有可用的 Agent 能力）"
    return "\n".join(
        f"- {name}: {describe(name) or '（无说明）'}" for name in sorted(available)
    )


def _dedupe_dependencies(raw: list[Any]) -> list[str]:
    """把 depends_on 转成去重后的字符串列表（保持模型给出的顺序）。"""
    result: list[str] = []
    for item in raw:
        dep = str(item).strip()
        if dep and dep not in result:
            result.append(dep)
    return result


def _parse_plans(data: dict[str, Any], max_subtasks: int) -> list[SubtaskPlan]:
    """把模型 JSON 解析成 SubtaskPlan 列表（只做结构校验，不碰能力白名单）。"""
    raw = data.get("subtasks")
    if not isinstance(raw, list) or not raw:
        raise PlanValidationError("subtasks 必须是非空数组")
    if len(raw) > max_subtasks:
        raise PlanValidationError(
            f"子任务数量 {len(raw)} 超过上限 {max_subtasks}"
        )

    plans: list[SubtaskPlan] = []
    seen: set[str] = set()
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            raise PlanValidationError(f"第 {index} 个子任务不是 JSON 对象")
        plan_id = str(item.get("id") or "").strip()
        if not plan_id:
            raise PlanValidationError(f"第 {index} 个子任务缺少 id")
        if plan_id in seen:
            raise PlanValidationError(f"子任务 id 重复：{plan_id}")
        title = str(item.get("title") or "").strip()
        if not title:
            raise PlanValidationError(f"子任务 {plan_id} 缺少 title")
        capability = str(item.get("capability") or "").strip()
        if not capability:
            raise PlanValidationError(f"子任务 {plan_id} 缺少 capability")
        depends_raw = item.get("depends_on") or []
        if not isinstance(depends_raw, list):
            raise PlanValidationError(f"子任务 {plan_id} 的 depends_on 必须是数组")
        plans.append(
            SubtaskPlan(
                id=plan_id,
                title=title,
                description=str(item.get("description") or title).strip(),
                capability=capability,
                depends_on=_dedupe_dependencies(depends_raw),
                requires_approval=bool(item.get("requires_approval", False)),
            )
        )
        seen.add(plan_id)
    return plans


def _drop_unknown_capabilities(
    plans: list[SubtaskPlan], available: set[str]
) -> list[SubtaskPlan]:
    """丢弃能力未知的子任务，以及依赖它们（无法运行）的下游子任务。"""
    dropped = {plan.id for plan in plans if plan.capability not in available}
    for plan in plans:
        if plan.id in dropped:
            logger.warning(
                "子任务 %s 的能力不在可用集合，已丢弃：capability=%s",
                plan.id,
                plan.capability,
            )

    # 下游依赖被丢弃后也跑不起来，一并丢弃（传递闭包）
    changed = True
    while changed:
        changed = False
        for plan in plans:
            if plan.id in dropped:
                continue
            if any(dep in dropped for dep in plan.depends_on):
                dropped.add(plan.id)
                changed = True
                logger.warning(
                    "子任务 %s 依赖了被丢弃的子任务，已一并丢弃", plan.id
                )

    return [plan for plan in plans if plan.id not in dropped]


def _ensure_acyclic(plans: list[SubtaskPlan]) -> None:
    """用 Kahn 拓扑排序检查依赖是否有环。"""
    indegree = {plan.id: 0 for plan in plans}
    children: dict[str, list[str]] = defaultdict(list)
    for plan in plans:
        for dep in plan.depends_on:
            if dep not in indegree:
                raise PlanValidationError(
                    f"子任务 {plan.id} 依赖了不存在的子任务：{dep}"
                )
            indegree[plan.id] += 1
            children[dep].append(plan.id)

    queue = [plan_id for plan_id, degree in indegree.items() if degree == 0]
    visited = 0
    while queue:
        current = queue.pop()
        visited += 1
        for child in children[current]:
            indegree[child] -= 1
            if indegree[child] == 0:
                queue.append(child)
    if visited != len(plans):
        raise PlanValidationError("子任务依赖存在环，无法构成 DAG")


def _validate_plans(data: dict[str, Any], available: set[str], max_subtasks: int) -> list[SubtaskPlan]:
    """完整校验：结构 → 能力白名单 → 依赖引用 → 无环。"""
    plans = _parse_plans(data, max_subtasks)
    plans = _drop_unknown_capabilities(plans, available)
    if not plans:
        raise PlanValidationError("没有任何子任务使用可用能力")
    _ensure_acyclic(plans)
    return plans


def _resolve_planned_working_directory(data: dict[str, Any]) -> str | None:
    """解析模型给出的工作目录；越界/不存在时降级为 None，不阻断规划。

    为什么不抛错：
        工作目录只是「让下游 Agent 少猜路径」的增强信息，不是任务能否执行的前提。
        一个越界或手误的路径不应该让整次规划重试甚至失败，退回 Agent 默认目录即可。
    """
    raw = data.get("working_directory")
    if not isinstance(raw, str) or not raw.strip():
        return None
    candidate = raw.strip()
    try:
        return resolve_working_directory(candidate)
    except UnsafeAgentRequest as exc:
        logger.warning(
            "规划器给出的工作目录不可用，已降级为 Agent 默认目录：%s（%s）",
            candidate,
            exc,
        )
        return None


def _fallback_plan(goal: str, available: set[str]) -> SubtaskPlan:
    """校验彻底失败时的兜底：一个交给默认 Agent 的通用子任务。"""
    if FALLBACK_CAPABILITY in available:
        capability = FALLBACK_CAPABILITY
    elif available:
        capability = sorted(available)[0]
    else:
        capability = FALLBACK_CAPABILITY
    return SubtaskPlan(
        id="s1",
        title="完成用户目标",
        description=goal,
        capability=capability,
        depends_on=[],
        requires_approval=False,
    )


async def plan_subtasks(
    goal: str,
    *,
    memories: str = "",
    agent_capabilities: Collection[str] = (),
) -> PlannedWork:
    """把用户目标拆成子任务 DAG，并提取可选的工作目录。

    Args:
        goal: 用户原话（总目标）。
        memories: 已格式化的长期记忆文本，拼进提示词。
        agent_capabilities: 当前可用 Agent 的能力集合；未知能力会被丢弃。

    Returns:
        PlannedWork：至少一个、至多 settings.plan_max_subtasks 个 SubtaskPlan，
        以及模型给出的工作目录（不安全/不存在时已降级为 None）。
        模型两次都输出非法时，退化为单个子任务。
    """
    settings = get_settings()
    available = {str(cap).strip() for cap in agent_capabilities if str(cap).strip()}
    max_subtasks = max(1, int(settings.plan_max_subtasks))

    llm = build_llm()
    messages: list[AnyMessage] = [
        SystemMessage(content=SUBTASK_PLAN_SYSTEM.format(max_subtasks=max_subtasks)),
        HumanMessage(
            content=SUBTASK_PLAN_USER.format(
                goal=goal,
                memories=memories or "（暂无）",
                catalog=_capability_catalog(available),
            )
        ),
    ]

    last_error: Exception | None = None
    for attempt in range(PLAN_RETRIES + 1):
        response = await llm.ainvoke(messages)
        text = _reply_text(response)
        try:
            data = extract_json_object(text)
            plans = _validate_plans(data, available, max_subtasks)
        except (ValueError, PlanValidationError) as exc:
            last_error = exc
            logger.warning("第 %d 次子任务规划校验失败：%s", attempt + 1, exc)
            messages.append(AIMessage(content=text))
            messages.append(
                HumanMessage(
                    content=(
                        f"上面的输出不合法：{exc}。请修正后只输出一个 JSON 对象，"
                        "不要解释、不要代码块；capability 必须来自可用能力清单，"
                        "depends_on 只能引用本次输出里存在的 id，且不能成环。"
                    )
                )
            )
            continue

        working_directory = _resolve_planned_working_directory(data)
        logger.info(
            "子任务规划完成：%d 个（工作目录：%s）",
            len(plans),
            working_directory or "未指定",
        )
        return PlannedWork(subtasks=plans, working_directory=working_directory)

    logger.warning("子任务规划连续失败，退化为单个子任务：%s", last_error)
    return PlannedWork(subtasks=[_fallback_plan(goal, available)])
