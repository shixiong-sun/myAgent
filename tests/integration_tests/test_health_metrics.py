"""阶段 7：/health 的调度指标。

单独一个异步文件的原因：test_admin_web.py 刻意保持同步（不建事件循环），
指标端点要连库，必须异步跑，混在一起会把那份「页面字符串比对」用例的
环境假设弄脏。
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.anyio


async def test_health_exposes_scheduler_metrics(client) -> None:
    """/health 必须带调度指标（活跃任务 / 未决运行 / 恢复轮询）。"""
    response = await client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert "scheduler" in body
    metrics = body["scheduler"]
    assert metrics.get("available") is True
    assert set(metrics) >= {
        "active_tasks",
        "open_runs",
        "leased_tasks",
        "reconciler_running",
    }
    # 新库：没有活跃任务，恢复轮询器在 lifespan 里未启动（测试用 TestClient 不走 lifespan）
    assert metrics["active_tasks"] >= 0
    assert metrics["open_runs"] >= 0
