"""附件接口：/api/attachments

手机端「＋」选的图片/文件先传到这里换一个 id，聊天请求里带 id 列表，
云端把**落盘路径**写进消息（agent 本来就能读文件，不需要把二进制塞进协议）。

为什么不用 base64 塞消息：
    1. 一次发一张 4MB 截图，base64 会变成 5.3MB 塞进 LLM 上下文，直接爆；
    2. agent 侧读文件路径就能拿到内容，视频/PDF 也不用额外通道。
"""

from __future__ import annotations

import re
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel

from agent.api.deps import require_token
from agent.config.settings import PROJECT_ROOT, get_settings

router = APIRouter(prefix="/api/attachments", tags=["attachments"])

_SAFE_NAME = re.compile(r"[^A-Za-z0-9._\u4e00-\u9fff-]+")


class AttachmentRead(BaseModel):
    """上传结果。`path` 给 agent 读，`url` 给客户端显示缩略图。"""

    id: str
    name: str
    size: int
    content_type: str
    path: str
    url: str


def _root() -> Path:
    settings = get_settings()
    base = Path(settings.attachments_dir)
    if not base.is_absolute():
        base = PROJECT_ROOT / base  # 相对路径一律以仓库根为基准
    base.mkdir(parents=True, exist_ok=True)
    return base


@router.post("", response_model=AttachmentRead)
async def upload(
    file: UploadFile = File(...),
    _: None = Depends(require_token),
) -> AttachmentRead:
    """收一个文件，落盘并返回 id。"""
    settings = get_settings()
    limit = settings.attachments_max_mb * 1024 * 1024

    # 分块读取并在超限时立即停止，不能先把任意大小的上传整体读进内存。
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(min(1024 * 1024, limit + 1 - total))
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise HTTPException(
                status_code=413,
                detail=f"文件超过 {settings.attachments_max_mb} MB 上限",
            )
        chunks.append(chunk)
    if total == 0:
        raise HTTPException(status_code=400, detail="空文件")
    data = b"".join(chunks)

    attachment_id = uuid.uuid4().hex
    raw_name = Path(file.filename or "file").name
    safe_name = _SAFE_NAME.sub("_", raw_name)[:80] or "file"
    folder = _root() / attachment_id
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / safe_name
    target.write_bytes(data)

    content_type = file.content_type or "application/octet-stream"
    return AttachmentRead(
        id=attachment_id,
        name=safe_name,
        size=total,
        content_type=content_type,
        path=str(target),
        url=f"/api/attachments/{attachment_id}",
    )


@router.get("/{attachment_id}")
async def download(attachment_id: str, _: None = Depends(require_token)) -> FileResponse:
    """按 id 取回文件（客户端渲染缩略图/预览用）。"""
    if not re.fullmatch(r"[0-9a-f]{32}", attachment_id):
        raise HTTPException(status_code=400, detail="附件 id 不合法")
    folder = _root() / attachment_id
    if not folder.is_dir():
        raise HTTPException(status_code=404, detail="附件不存在")
    files = [p for p in folder.iterdir() if p.is_file()]
    if not files:
        raise HTTPException(status_code=404, detail="附件为空")
    return FileResponse(
        files[0],
        filename=files[0].name,
        headers={
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox",
        },
    )
