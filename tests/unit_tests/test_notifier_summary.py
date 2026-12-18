"""任务结束通知：标题 + 状态 + 一行摘要 + 报告前 3 条要点，三种通道一致。"""

from __future__ import annotations

from typing import Any

import pytest

from agent.config.settings import get_settings
from agent.services import notifier


class _FakeTask:
    """只需要通知会用到的几个字段。"""

    def __init__(
        self,
        *,
        status: str = "succeeded",
        report: str = "",
        result_summary: str = "",
        error: str = "",
    ) -> None:
        self.id = "task_notify_001"
        self.title = "演示任务"
        self.status = status
        self.report = report
        self.result_summary = result_summary
        self.error = error


def _set_env(monkeypatch: pytest.MonkeyPatch, **values: str) -> None:
    """设置环境变量并清掉 Settings 缓存（否则读到上一个测试的配置）。"""
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()


REPORT = """# 任务结果汇总

## 总体结论
共 2 个子任务，全部成功。

## 执行时间线
| 1 | 分析 | agent_a | 成功 | 0.1 秒 |

## 各 Agent 结果要点
### 1. 分析现状（agent_a）
- 分析完成
- 实现完成
- 测试通过
- 第四条要点不该出现在通知里

## 未解决与失败项
- 无
"""


def test_notify_content_has_status_summary_and_three_points(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """正文 = 状态 + 一行摘要 + 前 3 条要点（第 4 条与占位「无」被丢弃）。"""
    _set_env(monkeypatch, NOTIFY_CHANNEL="log")
    task = _FakeTask(result_summary=REPORT)

    title, body = notifier.build_task_notification(task)

    assert "成功" in title
    assert "演示任务" in title
    assert "状态：成功" in body
    assert "共 2 个子任务，全部成功。" in body
    assert "1. 分析完成" in body
    assert "2. 实现完成" in body
    assert "3. 测试通过" in body
    assert "第四条" not in body
    assert "task_notify_001" in body


def test_notify_content_truncates_to_notify_summary_chars(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """报告很长时，摘要 + 要点截断到 settings.notify_summary_chars。"""
    _set_env(monkeypatch, NOTIFY_SUMMARY_CHARS="400")
    long_points = "\n".join(f"- 要点{index}：" + "长" * 500 for index in range(1, 4))
    report = f"## 总体结论\n这是一段很长的结论。\n## 各 Agent 结果要点\n{long_points}\n"
    task = _FakeTask(result_summary=report)

    title, body = notifier.build_task_notification(task)

    block = body.split("\n", 1)[1].rsplit("\n任务：", 1)[0]
    assert len(block) <= 400
    assert block.endswith("…")
    # 标题与状态不受截断影响
    assert "成功" in title
    assert body.startswith("状态：成功\n")


@pytest.mark.anyio
async def test_all_three_channels_receive_same_notification(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """macos / webhook / log 三条通道都能拿到同一份通知。"""
    task = _FakeTask(result_summary=REPORT)
    expected_title, expected_body = notifier.build_task_notification(task)
    captured: dict[str, tuple[str, str]] = {}

    async def fake_macos(title: str, body: str) -> bool:
        captured["macos"] = (title, body)
        return True

    async def fake_webhook(url: str, title: str, body: str) -> bool:
        captured["webhook"] = (title, body)
        return True

    logged: list[tuple[object, ...]] = []

    class _CaptureLogger:
        def info(self, *args: object, **kwargs: object) -> None:
            logged.append(args)

        def warning(self, *args: object, **kwargs: object) -> None:
            return None

    monkeypatch.setattr(notifier, "logger", _CaptureLogger())
    monkeypatch.setattr(notifier, "_send_macos", fake_macos)
    monkeypatch.setattr(notifier, "_send_webhook", fake_webhook)

    _set_env(
        monkeypatch,
        NOTIFY_CHANNEL="macos,webhook,log",
        NOTIFY_WEBHOOK_URL="http://127.0.0.1:9/hook",
    )
    assert await notifier.notify_task_finished(task) is None

    assert captured["macos"] == (expected_title, expected_body)
    assert captured["webhook"] == (expected_title, expected_body)
    assert any(
        expected_title in " ".join(str(part) for part in message)
        for message in logged
    )


def test_failed_task_uses_error_as_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    """没有报告的任务（调度兜底失败）用错误信息当摘要。"""
    _set_env(monkeypatch, NOTIFY_CHANNEL="log")
    task = _FakeTask(status="failed", error="调度异常：测试失败")

    title, body = notifier.build_task_notification(task)

    assert "失败" in title
    assert "状态：失败" in body
    assert "调度异常：测试失败" in body


def test_build_notification_never_raises_on_broken_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """字段缺失也不能抛异常（通知不能影响任务收尾）。"""
    _set_env(monkeypatch, NOTIFY_CHANNEL="log")

    class _Broken:
        def __getattr__(self, name: str) -> Any:
            raise RuntimeError(f"属性坏了：{name}")

    task = _Broken()
    import asyncio

    asyncio.run(notifier.notify_task_finished(task))
