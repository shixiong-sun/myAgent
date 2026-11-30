"""意图分类：先判断「要不要动手」，再决定走哪条流程。

调用时机：/api/chat 进来的第一件事。原因：
    1. 闲聊不该产生任务记录；
    2. 建任务是一个副作用（写库），必须在确认意图之后再发生。
"""

from __future__ import annotations

from agent.core.logging import get_logger
from agent.schemas.enums import Intent
from agent.workflow.nodes import ask_json
from agent.workflow.prompts import INTENT_SYSTEM

logger = get_logger(__name__)

# 模型不可用时的关键词兜底。宁可退化成规则，也不要整个服务挂掉。
_EXECUTE_HINTS = (
    "执行", "帮我", "检查", "查一下", "查看", "看下", "看一下", "系统状态", "磁盘",
    "内存", "cpu", "git", "仓库", "启动", "运行", "跑一下", "安装", "删除", "重启",
    "读文件", "列目录", "看看进程",
)
_STATUS_HINTS = ("进度", "任务列表", "跑到哪", "状态怎么样", "完成了没")


async def classify_intent(user_input: str) -> tuple[Intent, str]:
    """返回 (意图, 理由)。

    Raises:
        不抛异常：模型调用失败会退化成关键词判断，理由里会说明。
    """
    try:
        data = await ask_json(INTENT_SYSTEM, user_input, retries=1)
        raw_intent = str(data.get("intent", "chat")).strip().lower()
        intent = Intent(raw_intent)
        reason = str(data.get("reason", ""))
        logger.info("意图分类：%s（%s）", intent.value, reason)
        return intent, reason
    except Exception as exc:  # noqa: BLE001 - 分类失败不能阻断用户请求
        lowered = user_input.lower()
        if any(hint in lowered for hint in _STATUS_HINTS):
            intent = Intent.QUERY_STATUS
        elif any(hint in lowered for hint in _EXECUTE_HINTS):
            intent = Intent.EXECUTE_TASK
        else:
            intent = Intent.CHAT
        reason = f"模型不可用，按关键词兜底判定：{exc}"
        logger.warning("意图分类降级为关键词匹配 → %s", intent.value)
        return intent, reason
