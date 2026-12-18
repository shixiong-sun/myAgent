"""APK 下载短期票据安全测试。"""

from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from pydantic import SecretStr

import agent.api.routes.app_update as app_update


@pytest.mark.anyio
async def test_signed_download_ticket_is_accepted(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """有效、未过期且绑定文件名的票据允许下载。"""
    secret = "long-lived-api-token"
    expires = 1200
    filename = "xiaoxiao-123.apk"
    (tmp_path / filename).write_bytes(b"apk")
    monkeypatch.setattr(app_update, "_release_dir", lambda: tmp_path)
    monkeypatch.setattr(app_update.time, "time", lambda: 1000)
    monkeypatch.setattr(
        app_update,
        "get_settings",
        lambda: SimpleNamespace(api_token=SecretStr(secret)),
    )
    signature = app_update._download_signature(filename, expires, secret)

    response = await app_update.download(filename, expires, signature, None)
    assert response.path == str(tmp_path / filename)


@pytest.mark.anyio
async def test_download_ticket_rejects_expired_or_wrong_filename(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """过期票据或把票据挪到另一个文件名上都必须拒绝。"""
    secret = "long-lived-api-token"
    filename = "xiaoxiao-123.apk"
    (tmp_path / filename).write_bytes(b"apk")
    monkeypatch.setattr(app_update, "_release_dir", lambda: tmp_path)
    monkeypatch.setattr(app_update.time, "time", lambda: 1000)
    monkeypatch.setattr(
        app_update,
        "get_settings",
        lambda: SimpleNamespace(api_token=SecretStr(secret)),
    )
    signature = app_update._download_signature(filename, 900, secret)

    with pytest.raises(HTTPException) as expired:
        await app_update.download(filename, 900, signature, None)
    assert expired.value.status_code == 401

    valid_signature = app_update._download_signature(filename, 1200, secret)
    with pytest.raises(HTTPException) as wrong_file:
        await app_update.download("xiaoxiao-124.apk", 1200, valid_signature, None)
    assert wrong_file.value.status_code == 401


@pytest.mark.anyio
async def test_download_no_longer_accepts_long_lived_query_token(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """长期 API_TOKEN 不再作为 URL 查询参数使用。"""
    secret = "long-lived-api-token"
    (tmp_path / "xiaoxiao-123.apk").write_bytes(b"apk")
    monkeypatch.setattr(app_update, "_release_dir", lambda: tmp_path)
    monkeypatch.setattr(
        app_update,
        "get_settings",
        lambda: SimpleNamespace(api_token=SecretStr(secret)),
    )
    with pytest.raises(HTTPException) as rejected:
        await app_update.download("xiaoxiao-123.apk", None, None, None)
    assert rejected.value.status_code == 401
