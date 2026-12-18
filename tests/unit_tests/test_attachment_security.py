"""附件上传资源限制与下载响应安全测试。"""

import io
from types import SimpleNamespace

import pytest
from fastapi import HTTPException, UploadFile

import agent.api.routes.attachments as attachments


class _TrackingBytesIO(io.BytesIO):
    def __init__(self, data: bytes) -> None:
        super().__init__(data)
        self.read_sizes: list[int] = []

    def read(self, size: int = -1) -> bytes:
        self.read_sizes.append(size)
        return super().read(size)


@pytest.mark.anyio
async def test_upload_stops_at_size_limit_without_unbounded_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """上传超限时最多多读 1 字节，不会把完整大文件读入内存。"""
    limit = 1024 * 1024
    tracked = _TrackingBytesIO(b"x" * (limit + 1))
    upload = UploadFile(filename="large.bin", file=tracked)
    monkeypatch.setattr(
        attachments,
        "get_settings",
        lambda: SimpleNamespace(attachments_max_mb=1, attachments_dir=str(tmp_path)),
    )
    with pytest.raises(HTTPException) as rejected:
        await attachments.upload(upload, None)
    assert rejected.value.status_code == 413
    assert tracked.read_sizes == [limit, 1]


@pytest.mark.anyio
async def test_download_uses_attachment_and_nosniff_headers(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """HTML/SVG 等用户上传内容不能作为同源页面被浏览器执行。"""
    attachment_id = "a" * 32
    folder = tmp_path / attachment_id
    folder.mkdir()
    (folder / "payload.html").write_text("<script>alert(1)</script>", encoding="utf-8")
    monkeypatch.setattr(attachments, "_root", lambda: tmp_path)

    response = await attachments.download(attachment_id, None)
    assert "attachment" in response.headers["content-disposition"].lower()
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["content-security-policy"] == "sandbox"
