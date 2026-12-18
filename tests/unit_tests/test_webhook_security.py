"""Webhook 缺少密钥时必须 fail-closed。"""

import hashlib
import hmac
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.requests import Request
from starlette.types import Message

from agent.api.routes.automations import (
    MAX_WEBHOOK_BODY_BYTES,
    _read_bounded_webhook_body,
)
from agent.services.automation_manager import AutomationManager, WebhookRejected


class _FakeSession:
    def __init__(self, record: object) -> None:
        self.record = record

    async def scalar(self, statement: object) -> object:
        return self.record


@pytest.mark.anyio
async def test_enabled_webhook_without_secret_is_rejected() -> None:
    """历史遗留的无密钥 webhook 即使处于 enabled，也不能免验签。"""
    record = SimpleNamespace(webhook_secret=None, event_filter="")
    manager = AutomationManager(_FakeSession(record))  # type: ignore[arg-type]

    with pytest.raises(WebhookRejected, match="未配置 secret"):
        await manager.verify_webhook("public-hook", "push", b'{"ok":true}', None)


@pytest.mark.anyio
async def test_webhook_with_valid_hmac_is_accepted() -> None:
    """配置密钥后仍按 HMAC-SHA256 校验请求体。"""
    secret = "test-webhook-secret"
    body = b'{"ref":"refs/heads/main"}'
    signature = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    record = SimpleNamespace(webhook_secret=secret, event_filter="push,pull_request")
    manager = AutomationManager(_FakeSession(record))  # type: ignore[arg-type]

    result = await manager.verify_webhook("secure-hook", "push", body, signature)
    assert result is record


@pytest.mark.anyio
async def test_webhook_rejects_wrong_signature() -> None:
    """错误签名不能触发自动化动作。"""
    record = SimpleNamespace(webhook_secret="expected-secret", event_filter="")
    manager = AutomationManager(_FakeSession(record))  # type: ignore[arg-type]

    with pytest.raises(WebhookRejected, match="签名不匹配"):
        await manager.verify_webhook("secure-hook", "push", b"{}", "sha256=wrong")

def _request_with_body(
    body: bytes, headers: list[tuple[bytes, bytes]] | None = None
) -> Request:
    """构造最小 ASGI 请求，覆盖有/无 Content-Length 两种路径。"""
    sent = False

    async def receive() -> Message:
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/webhook",
        "raw_path": b"/webhook",
        "query_string": b"",
        "headers": headers or [],
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }
    return Request(scope, receive)


@pytest.mark.anyio
async def test_webhook_body_is_bounded_without_content_length() -> None:
    request = _request_with_body(b"x" * (MAX_WEBHOOK_BODY_BYTES + 1))
    with pytest.raises(HTTPException) as exc:
        await _read_bounded_webhook_body(request)
    assert exc.value.status_code == 413


@pytest.mark.anyio
async def test_webhook_rejects_oversized_content_length_before_reading() -> None:
    request = _request_with_body(
        b"{}",
        [(b"content-length", str(MAX_WEBHOOK_BODY_BYTES + 1).encode())],
    )
    with pytest.raises(HTTPException) as exc:
        await _read_bounded_webhook_body(request)
    assert exc.value.status_code == 413


@pytest.mark.anyio
async def test_webhook_body_within_limit_is_preserved() -> None:
    body = b'{"ref":"refs/heads/main"}'
    request = _request_with_body(body, [(b"content-length", str(len(body)).encode())])
    assert await _read_bounded_webhook_body(request) == body

