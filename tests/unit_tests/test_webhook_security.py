"""Webhook 缺少密钥时必须 fail-closed。"""

import hashlib
import hmac
from types import SimpleNamespace

import pytest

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
