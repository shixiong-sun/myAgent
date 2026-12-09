"""工作流集成测试：验证图结构和假模型下的产出（不碰数据库）。"""

from __future__ import annotations

import pytest

from agent.workflow.graph import chat_graph, planning_graph

pytestmark = pytest.mark.anyio


async def test_chat_graph_replies(fake_llm) -> None:
    """闲聊图能产出一条回复。"""
    result = await chat_graph.ainvoke({"user_input": "你好"})
    assert result["reply"].strip()


async def test_planning_graph_auto_passes_without_interrupt(fake_llm) -> None:
    """规划图生成方案后直接自动放行，不再产生审批中断。"""
    result = await planning_graph.ainvoke(
        {
            "user_input": "检查系统状态",
            "task_id": "task_test_auto_run",
            "capability_catalog": "- system.info: 系统信息（风险 low；参数：无）",
        },
        config={"configurable": {"thread_id": "task_test_auto_run"}},
    )

    assert "__interrupt__" not in result
    assert result["plan"]["steps"]
    assert result["plan"]["steps"][0]["capability"] == "system.info"
    assert "自动" in result["reply"]


async def test_planning_graph_rejects_invented_capability(fake_llm) -> None:
    """模型发明不存在的能力时，该步骤被剔除；若全被剔除则整体失败。"""
    fake_llm.plan_json = {
        "title": "乱编方案",
        "summary": "用了不存在的能力",
        "steps": [
            {
                "seq": 1,
                "title": "重启 Mac",
                "capability": "system.restart.now",
                "parameters": {},
                "expected_output": "",
                "risk": "high",
            }
        ],
        "estimated_seconds": 5,
        "risk": "high",
        "risk_notes": [],
    }

    with pytest.raises(RuntimeError, match="没有任何可用能力"):
        await planning_graph.ainvoke(
            {
                "user_input": "重启我的 Mac",
                "task_id": "task_test_invented",
                "capability_catalog": "- system.info: 系统信息（风险 low；参数：无）",
            },
            config={"configurable": {"thread_id": "task_test_invented"}},
        )
