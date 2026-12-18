"""站内更新接口：/api/app/latest、/api/app/download

把这个接口想成「自己家的应用商店」：`data/releases/xiaoxiao-<versionCode>.apk`
一出现就算发布，客户端按 versionCode 比大小。
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from httpx import AsyncClient

pytestmark = pytest.mark.anyio


@pytest.fixture
async def release_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """把发布目录指到临时目录，避免碰到真实的 data/releases。"""
    folder = tmp_path / "releases"
    folder.mkdir()
    monkeypatch.setenv("APP_RELEASE_DIR", str(folder))
    from agent.config.settings import get_settings

    get_settings.cache_clear()
    yield folder
    get_settings.cache_clear()


def test_default_release_dir_is_repo_relative() -> None:
    """默认配置必须落在仓库根 data/releases，不能数错层级跑到 src/data 下。"""
    from agent.api.routes.app_update import _release_dir
    from agent.config.settings import PROJECT_ROOT

    assert _release_dir() == PROJECT_ROOT / "data" / "releases"


async def test_latest_404_when_nothing_published(
    client: AsyncClient, release_dir: Path
) -> None:
    response = await client.get("/api/app/latest")
    assert response.status_code == 404
    assert "没有发布" in response.json()["detail"]


async def test_latest_and_download(
    client: AsyncClient, release_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("API_TOKEN", "test_token")
    from agent.config.settings import get_settings

    get_settings.cache_clear()
    payload = b"fake-apk-bytes"
    apk = release_dir / "xiaoxiao-7.apk"
    apk.write_bytes(payload)
    (release_dir / "xiaoxiao-7.json").write_text(
        '{"version_name": "1.0.1", "notes": "修了流式光标"}', encoding="utf-8"
    )

    latest = (await client.get("/api/app/latest")).json()
    assert latest["version_code"] == 7
    assert latest["version_name"] == "1.0.1"
    assert latest["notes"] == "修了流式光标"
    assert latest["size"] == len(payload)
    assert latest["sha256"] == hashlib.sha256(payload).hexdigest()
    assert latest["url"].startswith("/api/app/download/xiaoxiao-7.apk?")
    assert "signature=" in latest["url"] and "expires=" in latest["url"]

    got = await client.get(latest["url"])
    assert got.status_code == 200
    assert got.content == payload

    # 有更新的版本就该选最大的那个
    (release_dir / "xiaoxiao-9.apk").write_bytes(b"newer")
    assert (await client.get("/api/app/latest")).json()["version_code"] == 9


async def test_download_rejects_bad_names(
    client: AsyncClient, release_dir: Path
) -> None:
    """只认 xiaoxiao-<数字>.apk，别的一律拒绝（防目录遍历）。"""
    assert (await client.get("/api/app/download/../secret.apk")).status_code in (400, 404)
    assert (await client.get("/api/app/download/xiaoxiao-x.apk")).status_code == 400
    assert (await client.get("/api/app/download/xiaoxiao-7.apk")).status_code == 404


async def test_download_rejects_long_lived_token_query(
    client: AsyncClient, release_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """浏览器下载使用短期文件签名；长期 API_TOKEN 不能放进 query。"""
    (release_dir / "xiaoxiao-3.apk").write_bytes(b"apk")
    from agent.api.routes import app_update
    from agent.config.settings import Settings

    test_settings = Settings(
        _env_file=None,
        api_token="test_token",
        app_release_dir=str(release_dir),
    )
    monkeypatch.setattr(app_update, "get_settings", lambda: test_settings)

    ticket = (await client.get("/api/app/latest")).json()["url"]
    assert "expires=" in ticket and "signature=" in ticket
    ok = await client.get(ticket)
    assert ok.status_code == 200
    bad = await client.get(
        "/api/app/download/xiaoxiao-3.apk",
        params={"token": "wrong"},
        headers={"X-API-Token": ""},
    )
    assert bad.status_code == 401
