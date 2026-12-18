"""自动记忆不得静默覆盖用户已有事实。"""

from types import SimpleNamespace

import pytest

from agent.services.memory_manager import MemoryConflictError, MemoryManager


class _FakeSession:
    def __init__(self, row: object) -> None:
        self.row = row

    async def scalar(self, statement: object) -> object:
        return self.row

    async def flush(self) -> None:
        return None


@pytest.mark.anyio
async def test_conversation_memory_cannot_overwrite_existing_value() -> None:
    row = SimpleNamespace(
        value="old fact", source="explicit", confidence=1.0,
        expires_at=None, updated_at=None,
    )
    manager = MemoryManager(_FakeSession(row))  # type: ignore[arg-type]

    with pytest.raises(MemoryConflictError):
        await manager.remember("project", "new inferred fact", source="conversation", confidence=0.7)

    assert row.value == "old fact"


@pytest.mark.anyio
async def test_explicit_memory_can_update_existing_value() -> None:
    row = SimpleNamespace(
        value="old fact", source="explicit", confidence=0.8,
        expires_at=None, updated_at=None,
    )
    manager = MemoryManager(_FakeSession(row))  # type: ignore[arg-type]

    await manager.remember("project", "user-confirmed new fact", source="explicit", confidence=1.0)

    assert row.value == "user-confirmed new fact"
    assert row.confidence == 1.0


def test_automatic_memory_capture_defaults_to_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent.config.settings import Settings

    monkeypatch.delenv("MEMORY_AUTO_CAPTURE", raising=False)
    assert Settings(_env_file=None).memory_auto_capture is False
