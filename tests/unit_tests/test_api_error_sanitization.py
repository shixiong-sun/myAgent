"""生产环境 API 不得把未处理异常原文返回给客户端。"""

import json
from types import SimpleNamespace

import pytest

from agent.api import main as api_main


class _FakeRequest:
    method = "GET"
    url = SimpleNamespace(path="/api/test")


@pytest.mark.anyio
async def test_production_exception_response_is_sanitized(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        api_main, "get_settings", lambda: SimpleNamespace(app_env="production")
    )

    response = await api_main._handle_unexpected_exception(
        _FakeRequest(), RuntimeError("password=do-not-leak")  # type: ignore[arg-type]
    )

    body = json.loads(response.body)
    assert response.status_code == 500
    assert "do-not-leak" not in body["detail"]
    assert "服务器内部错误" in body["detail"]


@pytest.mark.anyio
async def test_development_exception_response_keeps_debug_detail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        api_main, "get_settings", lambda: SimpleNamespace(app_env="development")
    )

    response = await api_main._handle_unexpected_exception(
        _FakeRequest(), RuntimeError("debug detail")  # type: ignore[arg-type]
    )

    assert json.loads(response.body)["detail"] == "debug detail"
