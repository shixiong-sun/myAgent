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

import re
from collections import defaultdict
from collections.abc import Collection
from pathlib import Path
from typing import Any

from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage

from agent.agents.capability import GENERAL_TASK, describe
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

# 从自然语言里抽取绝对路径 / ~ 路径的候选：
#   - 不匹配 URL（前一个字符是冒号）和相对路径片段；
#   - 遇到空白、引号、括号、中文标点就截断；
#   - 末尾的英文句点/分号等由调用方再剥掉。
_PATH_CANDIDATE_RE = re.compile(
    # 排除集里放了半角括号与中文标点，但漏了全角括号/引号 —— 于是「/目录）」这种
    # 中文片段会被当成路径候选（真实 case）。全角标点一律不算路径字符。
    r"(?<![A-Za-z0-9_.~/:-])(~?/[^\s\"'`<>()\[\]{}（）【】《》〈〉「」『』“”‘’"
    r"，。；：、！？…—～,;]+)"
)


# 中日韩字符：用来识别「把用户话里的短语当成目录」的误判（/挂载点的总容量 之类）
_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")


def _accept_declared_working_directory(raw: str) -> str | None:
    """判断 declared 路径能否作为工作目录，本机不存在的中文短语一律丢弃。

    背景（2026-12-09 实测，来自 main 43e0a19 的修复，同步到本分支）：规划会把
    用户话里的短语当目录，库里出现过 `/挂载点的总容量`、`/分区的总容量`、`/构建版本`。
    `disk_usage` 这类不需要工作目录的能力看不出问题，但 `file_read` / `code_edit`
    会直接「目录不存在」硬失败。

    为什么不能只靠正则：正则只作用于「从文本里抽路径」，管不到模型在 JSON 里
    直接给出的 `working_directory` —— 那条路必须再过一遍语义判断。

    规则（仍是 declared 语义：不改写、不 resolve 符号链接，路径原样下发）：
        1. 本机存在且是目录 → 保留（最可信）；
        2. 本机不存在 + 含中日韩字符 + 只有一段 → 判为自然语言短语，丢弃；
        3. 其余（多段 ASCII，或多段中文路径如 `/Users/张三/项目`）→ 保留，交执行端校验。
    """
    try:
        declared = resolve_working_directory(raw, mode="declared")
    except UnsafeAgentRequest as exc:
        logger.warning("工作目录形状不合法，已丢弃：%s（%s）", raw, exc)
        return None
    try:
        segments = [part for part in Path(declared).parts if part not in ("/", "\\")]
        if Path(declared).expanduser().is_dir():
            return declared
        if not segments:
            return None
        if len(segments) == 1 and _CJK_RE.search(declared):
            logger.warning("疑似把短语当目录，已丢弃：%s", declared)
            return None
    except OSError:
        return None
    return declared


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


# ---------------------------------------------------------------- 能力归一（兜底）
# 为什么需要在代码侧兜这么一下：
#   提示词里已经写了「纯本机查询优先用窄能力」，但模型不是每次都听话 ——
#   同一句「查看我电脑磁盘还剩多少空间」，实测两次里一次给 disk_usage、
#   一次给 general_task。后者会被派给通用 CLI Agent，慢一个数量级（真机 7 分 47 秒）。
#   这类查询信号足够强，用关键词做一次确定性改写，比反复加提示词可靠。
_NARROW_HINTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("disk_usage", ("磁盘", "剩余空间", "容量", "硬盘", "disk space", "df ")),
    ("system_info", ("系统信息", "系统版本", "cpu", "内存占用", "内存使用", "运行时长", "主机名")),
    ("process_list", ("进程", "process list", "ps aux")),
    ("git_status", ("git 状态", "仓库状态", "工作区状态", "git status")),
)

# 出现这些词说明是「改代码/写文档」类任务，别被「内存」「进程」这类词误伤
_CODE_WORDS = ("代码", "函数", "重构", "测试", "模块", "文档", "脚本", "实现", "修复")


def _narrow_capability(text: str, available: set[str]) -> str | None:
    """从文本里识别出更窄的本机能力；识别不出就返回 None。"""
    lowered = text.lower()
    if any(word in text for word in _CODE_WORDS):
        return None
    for capability, hints in _NARROW_HINTS:
        if capability not in available:
            continue
        if any(hint in lowered or hint in text for hint in hints):
            return capability
    return None


def _narrow_capability_supported(capability: str, text: str) -> bool:
    """判断文本里是否有支撑某个窄能力的明确信号（B1 反向校验）。

    ``_narrow_capability`` 是「文本 → 能力」的正向归一；这里要的是反向：
    模型已经给出窄能力，问文本里有没有对应的字面证据。复用同一张 hint 表，
    保证「归一出来的能力」一定通过「反向校验」（同一批 hint，口径一致）。
    """
    lowered = text.lower()
    for name, hints in _NARROW_HINTS:
        if name == capability:
            return any(hint in lowered or hint in text for hint in hints)
    return False


def _demote_unsupported_narrow_capabilities(
    plans: list[SubtaskPlan], available: set[str]
) -> list[SubtaskPlan]:
    """B1：模型给出窄能力、但任务文本没有对应证据时，降回通用能力。

    真链路事故：用户要求「检查 src/api 目录、给出三行结论」，模型把三个子任务
    全判成 ``disk_usage``，各自跑一次 ``df -h``，产出与目标完全无关，任务仍判成功。
    根因是能力判定单向 —— general_task 有人收窄，模型误给窄能力却没人打回。

    判据只有一条：文本里有没有该窄能力的字面证据。有证据就保留，没有就降回。
    代码类任务（含「代码/重构/审查」）本身没有磁盘/进程/git 的字面证据，自然会被
    降回通用能力交给代码 Agent，无需另设例外分支。
    另外两种保守情形：只校验窄能力表里的能力（专业意图 code_edit 等一律不碰）；
    通用能力不可用时保持原样（宁可让它跑窄能力，也不要派不出去）。
    """
    narrow_names = {name for name, _ in _NARROW_HINTS}
    for plan in plans:
        if plan.capability not in narrow_names:
            continue
        text = f"{plan.title} {plan.description}"
        if _narrow_capability_supported(plan.capability, text):
            continue
        if GENERAL_TASK not in available:
            logger.warning(
                "子任务 %s 的窄能力 %s 无文本支撑，但通用能力不可用，保持原样",
                plan.id,
                plan.capability,
            )
            continue
        logger.info(
            "子任务 %s 能力降级：%s → general_task（文本无对应证据）",
            plan.id,
            plan.capability,
        )
        plan.capability = GENERAL_TASK
    return plans


def _normalize_generic_capabilities(
    plans: list[SubtaskPlan], available: set[str]
) -> list[SubtaskPlan]:
    """把「general_task + 明显是系统查询」的子任务改写为窄能力。

    只改 general_task 这一种情况：其它能力都是模型明确表达的专业意图，
    覆盖它反而会掩盖模型的选择。窄能力不可用时保持原样（宁慢勿错）。
    """
    for plan in plans:
        if plan.capability != GENERAL_TASK:
            continue
        narrow = _narrow_capability(f"{plan.title} {plan.description}", available)
        if narrow is None:
            continue
        logger.info(
            "子任务 %s 能力归一：general_task → %s（文本命中系统查询）", plan.id, narrow
        )
        plan.capability = narrow
    return plans


def _validate_plans(data: dict[str, Any], available: set[str], max_subtasks: int) -> list[SubtaskPlan]:
    """完整校验：结构 → 能力白名单 → 依赖引用 → 无环。

    能力纠偏两步（顺序重要）：先把 general_task 按文本证据收窄，再把「无证据的
    窄能力」打回通用。先收窄后打回，保证正向归一的结果不会被自己误降。
    """
    plans = _parse_plans(data, max_subtasks)
    plans = _drop_unknown_capabilities(plans, available)
    plans = _normalize_generic_capabilities(plans, available)
    plans = _demote_unsupported_narrow_capabilities(plans, available)
    if not plans:
        raise PlanValidationError("没有任何子任务使用可用能力")
    _ensure_acyclic(plans)
    return plans


def _infer_working_directory(texts: list[str]) -> str | None:
    """从用户目标与子任务描述里推断工作目录。

    两轮扫描：
        1. 本机存在且是目录（或文件取其父目录）的路径 —— 最可信，直接返回；
        2. 本机不存在、但形状合法的绝对路径 —— 云端看不到 Mac 的文件系统，
           不能因为「服务器上没这个目录」就把用户明确写的路径丢掉，
           否则 Agent 会在默认家目录里跑，用户以为它在读目标项目。
           这类路径交给执行端做存在性校验（不存在就明确报错，不静默跑偏）。
    """
    fallback: str | None = None
    for text in texts:
        for match in _PATH_CANDIDATE_RE.finditer(text):
            raw = match.group(1).rstrip(".,;:!?")
            if not raw:
                continue
            # 形状先行：含 .. 的串一律不猜（否则本机存在时会被 resolve 成任意目录）
            if ".." in Path(raw).parts:
                continue
            candidate = Path(raw).expanduser()
            try:
                if candidate.exists():
                    if candidate.is_file():
                        candidate = candidate.parent
                    elif not candidate.is_dir():
                        continue
                    return str(candidate.resolve())
            except OSError:
                # 路径字符非法、过长等：当作没提过，继续看下一个候选
                continue

            if fallback is None:
                fallback = _accept_declared_working_directory(raw)
    if fallback is not None:
        logger.info("推断出的工作目录本机不存在，交给执行端校验：%s", fallback)
    return fallback


def _resolve_inferred_working_directory(texts: list[str]) -> str | None:
    """推断工作目录并做形状校验；明显非法时返回 None（只记 warning）。"""
    inferred = _infer_working_directory(texts)
    if inferred is None:
        return None
    return _accept_declared_working_directory(inferred)


def _choose_working_directory(
    data: dict[str, Any], texts: list[str]
) -> str | None:
    """决定最终工作目录：模型给的值优先，非法或缺失时再从文本推断。

    为什么不抛错：
        工作目录只是「让下游 Agent 少猜路径」的增强信息，不是任务能否执行的前提。
        模型给了一个越界/手误的路径时，不应该让整次规划失败，而是继续尝试从
        用户目标和子任务描述里推断；推断也没有就退回 Agent 默认目录。
    """
    raw = data.get("working_directory")
    if isinstance(raw, str) and raw.strip():
        candidate = raw.strip()
        # declared：只查形状 + 丢弃「本机不存在的中文短语」（见 _accept_declared_working_directory）。
        # 越界 / 不存在的判断仍交给真正动手的那一端，云端看不到执行机的文件系统。
        accepted = _accept_declared_working_directory(candidate)
        if accepted is not None:
            return accepted
    return _resolve_inferred_working_directory(texts)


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
        以及最终确定的工作目录（模型值优先，缺失/非法时从用户目标与子任务描述推断；
        仍不安全/不存在则降级为 None）。模型两次都输出非法时，退化为单个子任务。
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

        # 兜底推断：提示词可能让模型漏掉路径，代码再按「用户目标 + 子任务描述」找一次。
        texts = [goal, *(plan.description for plan in plans)]
        working_directory = _choose_working_directory(data, texts)
        logger.info(
            "子任务规划完成：%d 个（工作目录：%s）",
            len(plans),
            working_directory or "未指定",
        )
        return PlannedWork(subtasks=plans, working_directory=working_directory)

    logger.warning("子任务规划连续失败，退化为单个子任务：%s", last_error)
    # 即便规划失败，只要用户目标里带了路径，也能给下游 Agent 一个正确的工作目录。
    return PlannedWork(
        subtasks=[_fallback_plan(goal, available)],
        working_directory=_resolve_inferred_working_directory([goal]),
    )
