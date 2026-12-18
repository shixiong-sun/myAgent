"""调度台强制释放必须使用独立管理员令牌。"""

from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from pydantic import SecretStr

from agent.api.routes import dispatch as dispatch_route
from agent.schemas.dispatch import ReleaseIn


@pytest.mark.anyio
async def test_force_release_is_denied_without_admin_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        dispatch_route,
        "get_settings",
        lambda: SimpleNamespace(dispatch_admin_token=SecretStr("")),
    )
    with pytest.raises(HTTPException) as rejected:
        await dispatch_route.release_card(
            "card-1", ReleaseIn(agent="agent-a", reason="worker crashed", force=True),
            object(), None, None,
        )
    assert rejected.value.status_code == 403


@pytest.mark.anyio
async def test_force_release_requires_matching_admin_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        dispatch_route,
        "get_settings",
        lambda: SimpleNamespace(dispatch_admin_token=SecretStr("separate-admin-secret")),
    )
    with pytest.raises(HTTPException) as rejected:
        await dispatch_route.release_card(
            "card-1", ReleaseIn(agent="agent-a", reason="worker crashed", force=True),
            object(), None, "wrong-token",
        )
    assert rejected.value.status_code == 403
