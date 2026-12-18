"""站内更新接口：/api/app/latest、/api/app/download/{filename}

手机端「更多 → 检查更新」打这里，拿最新一版的版本号与下载地址。
为什么不做成应用商店那套：这个 App 只给自己用，服务端就在自己 Mac/云上，
把 APK 丢进 `data/releases/xiaoxiao-<versionCode>.apk` 就是「发布」。

约定（刻意简单到不用维护清单文件）：
    · 文件名必须是 `xiaoxiao-<versionCode>.apk`，版本号从文件名解析
    · 同目录可放 `xiaoxiao-<versionCode>.json`：{"version_name": "1.0.0", "notes": "改了什么"}
    · 取 versionCode 最大的那个当「最新」
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
from pathlib import Path

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel

from agent.api.deps import require_token
from agent.config.settings import PROJECT_ROOT, get_settings
from agent.core.logging import get_logger

logger = get_logger(__name__)

router = APIRouter(prefix="/api/app", tags=["app-update"])

_APK_NAME = re.compile(r"^xiaoxiao-(\d+)\.apk$")

_DOWNLOAD_TICKET_TTL_SECONDS = 300


def _download_signature(filename: str, expires: int, secret: str) -> str:
    """生成绑定文件名和过期时间的短期下载票据签名。"""
    message = f"{filename}:{expires}".encode("utf-8")
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


class AppRelease(BaseModel):
    """最新一版的信息。"""

    version_code: int
    version_name: str
    size: int
    sha256: str
    notes: str
    url: str


def _release_dir() -> Path:
    base = Path(get_settings().app_release_dir)
    if not base.is_absolute():
        # 必须以仓库根为基准：相对路径按 __file__ 往上数会数错一层，
        # 结果是包被找在 src/data/releases 白等一场（踩过）
        base = PROJECT_ROOT / base
    return base


def _latest_apk() -> tuple[Path, int] | None:
    folder = _release_dir()
    if not folder.is_dir():
        return None
    candidates: list[tuple[Path, int]] = []
    for item in folder.iterdir():
        match = _APK_NAME.match(item.name)
        if match and item.is_file():
            candidates.append((item, int(match.group(1))))
    return max(candidates, key=lambda pair: pair[1]) if candidates else None


@router.get("/latest")
async def latest(_: None = Depends(require_token)) -> AppRelease:  # noqa: ANN201 - 简单返回
    """最新一版 APK；一个都没有就 404（客户端据此说「还没有发布包」）。"""
    found = _latest_apk()
    if found is None:
        raise HTTPException(status_code=404, detail="服务端还没有发布任何安装包")
    path, version_code = found

    version_name = ""
    notes = ""
    sidecar = path.with_suffix(".json")
    if sidecar.is_file():
        try:
            meta = json.loads(sidecar.read_text(encoding="utf-8"))
            if isinstance(meta, dict):
                version_name = str(meta.get("version_name") or "")
                notes = str(meta.get("notes") or "")
        except (json.JSONDecodeError, OSError):
            logger.warning("发布说明 %s 解析失败，忽略", sidecar.name)

    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)

    secret = get_settings().api_token.get_secret_value()
    if secret:
        expires = int(time.time()) + _DOWNLOAD_TICKET_TTL_SECONDS
        signature = _download_signature(path.name, expires, secret)
        download_url = f"/api/app/download/{path.name}?expires={expires}&signature={signature}"
    else:
        download_url = f"/api/app/download/{path.name}"

    return AppRelease(
        version_code=version_code,
        version_name=version_name or f"build {version_code}",
        size=path.stat().st_size,
        sha256=digest.hexdigest(),
        notes=notes,
        url=download_url,
    )


@router.get("/download/{filename}")
async def download(
    filename: str,
    expires: int | None = Query(default=None),
    signature: str | None = Query(default=None),
    x_api_token: str | None = Header(default=None, alias="X-API-Token"),
) -> FileResponse:
    """下载某个安装包；浏览器链接只携带 5 分钟有效的文件级签名，不暴露长期令牌。"""
    expected = get_settings().api_token.get_secret_value()
    if expected:
        authorized = bool(x_api_token and hmac.compare_digest(x_api_token, expected))
        now = int(time.time())
        if not authorized and expires is not None and signature:
            if now <= expires <= now + _DOWNLOAD_TICKET_TTL_SECONDS:
                wanted = _download_signature(filename, expires, expected)
                authorized = hmac.compare_digest(signature, wanted)
        if not authorized:
            raise HTTPException(status_code=401, detail="下载票据无效或已过期")
    if not _APK_NAME.match(filename):
        raise HTTPException(status_code=400, detail="文件名不合法")
    path = _release_dir() / filename
    if not path.is_file():
        raise HTTPException(status_code=404, detail="安装包不存在")
    return FileResponse(
        path,
        media_type="application/vnd.android.package-archive",
        filename=filename,
    )
