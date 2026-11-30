"""结果汇报：把「一堆执行证据」变成用户能看懂的一段中文。

设计取舍：
    汇报本身不需要图（没有分支、没有中断），所以直接用一次模型调用；
    模型挂了就用模板拼一段，保证用户总能看到结果。
"""

from __future__ import annotations

from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage

from agent.core.logging import get_logger
from agent.models.factory import build_llm
from agent.workflow.nodes import _reply_text, dump_plan_text
from agent.workflow.prompts import REPORT_SYSTEM, REPORT_USER

logger = get_logger(__name__)


def _steps_to_text(steps: list[dict[str, Any]]) -> str:
    """把每一步的结果压成提示词可读的文本（截断防止爆 token）。"""
    lines: list[str] = []
    for step in steps:
        stdout = (step.get("output") or "").strip()
        if len(stdout) > 800:
            stdout = stdout[:800] + "…（截断）"
        lines.append(
            f"第{step.get('seq')}步 [{step.get('capability')}] "
            f"状态={step.get('status')} 退出码={step.get('exit_code')}\n"
            f"输出：{stdout or '（空）'}"
        )
        if step.get("error"):
            lines.append(f"错误：{step['error']}")
    return "\n\n".join(lines) or "（没有执行记录）"


async def generate_report(
    user_input: str,
    plan: dict[str, Any],
    steps: list[dict[str, Any]],
    verification: str,
) -> str:
    """生成最终汇报文本。失败时退回模板，绝不抛异常打断任务收尾。"""
    try:
        llm = build_llm()
        response = await llm.ainvoke(
            [
                SystemMessage(content=REPORT_SYSTEM),
                HumanMessage(
                    content=REPORT_USER.format(
                        user_input=user_input,
                        plan_summary=dump_plan_text(plan),
                        steps_text=_steps_to_text(steps),
                        verification=verification,
                    )
                ),
            ]
        )
        text = _reply_text(response).strip()
        if text:
            return text
    except Exception as exc:  # noqa: BLE001 - 汇报失败不该让任务卡在 verifying
        logger.warning("模型生成汇报失败，使用模板兜底：%s", exc)

    # ---- 模板兜底 ----
    ok_count = sum(1 for step in steps if step.get("status") == "done")
    head = f"任务已结束：{ok_count}/{len(steps)} 步成功。"
    detail = "\n".join(
        f"· 第{step.get('seq')}步 {step.get('title', step.get('capability'))}：{step.get('status')}"
        for step in steps
    )
    return f"{head}\n{detail}\n{verification}".strip()
