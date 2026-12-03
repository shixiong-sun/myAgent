"""语音转文字：/api/asr

手机端按住说话 → 录一段 → 传到这里 → 拿回文字填进输入框。
走阿里云 DashScope 的 qwen3-asr-flash（OpenAI 兼容之外的独立协议）。

为什么不在手机端直连 DashScope：
    那样 API Key 就得打进 APK，任何人 unzip 一下就拿到。
没配 `DASHSCOPE_API_KEY` 时返回 501 并说明原因，客户端据 status 给出「语音未配置」。
"""

from __future__ import annotations

import base64

import httpx
from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel

from agent.api.deps import require_token
from agent.config.settings import get_settings
from agent.core.logging import get_logger

logger = get_logger(__name__)

router = APIRouter(prefix="/api", tags=["asr"])


class TranscribeRead(BaseModel):
    """一段音频转出来的文字。"""

    text: str


@router.post("/asr", response_model=TranscribeRead)
async def transcribe(
    file: UploadFile = File(...),
    _: None = Depends(require_token),
) -> TranscribeRead:
    """一段音频 → 一句话。"""
    settings = get_settings()
    api_key = settings.dashscope_api_key.get_secret_value().strip()
    if not api_key:
        raise HTTPException(
            status_code=501,
            detail="服务端没配 DASHSCOPE_API_KEY，语音输入暂时不可用",
        )

    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="空音频")
    if len(data) > settings.attachments_max_mb * 1024 * 1024:
        raise HTTPException(status_code=413, detail="音频太大")

    content_type = file.content_type or "audio/wav"
    payload = {
        "model": settings.asr_model,
        "input": {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "audio": f"data:{content_type};base64,"
                            f"{base64.b64encode(data).decode()}"
                        }
                    ],
                }
            ]
        },
    }
    try:
        async with httpx.AsyncClient(timeout=60.0, trust_env=False) as client:
            response = await client.post(
                settings.asr_base_url,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json=payload,
            )
    except httpx.HTTPError as exc:
        logger.warning("ASR 请求失败：%s", exc)
        raise HTTPException(status_code=502, detail=f"语音服务连不上：{exc}") from exc

    if response.status_code >= 400:
        logger.warning("ASR 返回 %s：%s", response.status_code, response.text[:300])
        raise HTTPException(
            status_code=502,
            detail=f"语音服务返回 {response.status_code}",
        )

    body = response.json()
    try:
        choices = body["output"]["choices"]
        content = choices[0]["message"]["content"]
        # qwen3-asr 的 content 可能是字符串，也可能是 [{"text": ...}]
        if isinstance(content, str):
            text = content
        else:
            text = "".join(
                str(part.get("text", "")) for part in content if isinstance(part, dict)
            )
    except (KeyError, IndexError, TypeError) as exc:
        logger.warning("ASR 响应结构异常：%s", str(body)[:300])
        raise HTTPException(status_code=502, detail="语音服务返回结构异常") from exc

    return TranscribeRead(text=text.strip())
