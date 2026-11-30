"""幂等结果落盘 + 步骤重试的测试。

这两件事是一体的：
    云端超时重发 → 执行器必须「认得出这一步做过」 → 才能安全地重试。
"""

from __future__ import annotations

import sqlite3
import time
from types import SimpleNamespace
from typing import Any

import pytest

from agent.executor.idempotency import IdempotencyStore

pytestmark = pytest.mark.anyio


def test_store_persists_across_process_restart(tmp_path: Any) -> None:
    """新实例（模拟执行器重启）还能读到旧结果。"""
    path = tmp_path / "idem.db"
    first = IdempotencyStore(path)
    first.put("task_1:1:abc", {"ok": True, "stdout": "hi"})

    second = IdempotencyStore(path)
    assert second.get("task_1:1:abc") == {"ok": True, "stdout": "hi"}
    assert second.count() == 1


def test_missing_key_and_empty_key(tmp_path: Any) -> None:
    """不存在的键返回 None；空键直接忽略（不写脏数据）。"""
    store = IdempotencyStore(tmp_path / "idem.db")
    assert store.get("nope") is None
    store.put("", {"ok": True})
    assert store.count() == 0


def test_expired_result_is_ignored(tmp_path: Any) -> None:
    """超过 TTL 的结果不再算「做过」，避免永远复用陈旧输出。"""
    path = tmp_path / "idem.db"
    store = IdempotencyStore(path)
    store.put("old", {"ok": True})

    # 手动把时间改成 8 天前
    with sqlite3.connect(path) as conn:
        conn.execute(
            "UPDATE step_results SET created_at = ? WHERE key = 'old'", (time.time() - 8 * 86400,)
        )
    assert store.get("old") is None


async def test_step_retries_on_transport_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """下发失败（设备掉线）会重试，且幂等键保持不变。"""
    from agent.services import dispatcher as dispatcher_module
    from agent.services.registry import registry

    sent_keys: list[str] = []

    async def always_fail(device_id: str, envelope: Any) -> None:
        """模拟发送时设备已掉线，并记下每次用的幂等键。"""
        sent_keys.append(envelope.payload["idempotency_key"])
        raise RuntimeError("设备断线")

    monkeypatch.setattr(registry, "send", always_fail)
    monkeypatch.setattr(
        registry, "expect_result", lambda task_id, seq, device_id: _DummyFuture()
    )

    async def no_sleep(_seconds: float) -> None:
        """把退避等待换成空操作，测试跑得快。"""
        return None

    monkeypatch.setattr(dispatcher_module.asyncio, "sleep", no_sleep)

    service = _FakeService()
    settings = SimpleNamespace(step_max_retries=1, task_timeout_seconds=1)
    result = await dispatcher_module.TaskDispatcher()._run_step(
        service,
        _FakeTask(),
        SimpleNamespace(device_id="mac_test"),
        SimpleNamespace(id="appr_1"),
        _FakeStep(),
        settings,
    )

    assert result["ok"] is False
    assert len(sent_keys) == 2, "应重试一次（共 2 次尝试）"
    assert len(set(sent_keys)) == 1, "重试必须复用同一个幂等键，否则会重复执行"
    assert any("重试" in log for log in service.logs)


async def test_step_does_not_retry_business_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """命令跑完了但退出码非 0：不重试（重跑也是白跑）。"""
    from agent.services import dispatcher as dispatcher_module

    dispatcher = dispatcher_module.TaskDispatcher()
    calls: list[int] = []

    async def fail_once(service: Any, task: Any, device: Any, approval: Any, step: Any, settings: Any):
        """第一次就返回「已执行但失败」，且声明不值得重试。"""
        calls.append(1)
        return dispatcher_module.TaskDispatcher._result(step, False, 1, "", "命令失败", 5), False

    monkeypatch.setattr(dispatcher, "_attempt_step", fail_once)
    service = _FakeService()
    result = await dispatcher._run_step(
        service,
        _FakeTask(),
        SimpleNamespace(device_id="mac_test"),
        SimpleNamespace(id="appr_1"),
        _FakeStep(),
        SimpleNamespace(step_max_retries=3, task_timeout_seconds=1),
    )

    assert result["ok"] is False
    assert len(calls) == 1, "业务失败不能重试"


# ------------------------------------------------------------------ 测试替身


class _DummyFuture:
    """永远不会被 resolve 的 Future 替身（用来测「下发就失败」的分支）。"""

    def done(self) -> bool:
        """永远未完成。"""
        return False


class _FakeService:
    """记录 dispatcher 调了哪些写库方法，不真的写库。"""

    def __init__(self) -> None:
        """初始化日志收集器。"""
        self.logs: list[str] = []
        self.finished: list[tuple[int, bool]] = []

    async def on_step_started(self, task_id: str, seq: int) -> None:
        """记录步骤开始。"""

    async def on_step_finished(
        self,
        task_id: str,
        seq: int,
        ok: bool,
        exit_code: int,
        stdout: str,
        stderr: str,
        duration_ms: int,
        evidence: Any = None,
    ) -> None:
        """记录步骤结束。"""
        self.finished.append((seq, ok))

    async def add_log(self, task_id: str, message: str, **kwargs: Any) -> None:
        """记录一条日志。"""
        self.logs.append(message)


class _FakeTask:
    """最小任务替身。"""

    id = "task_fake"
    plan_hash = "hash"
    device_id = "mac_test"


class _FakeStep:
    """最小步骤替身。"""

    seq = 1
    title = "采集系统概况"
    capability = "system.info"
    parameters: dict[str, Any] = {}
    idempotency_key = "task_fake:1:hash16"
