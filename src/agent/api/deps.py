"""API 依赖：鉴权。

V1 的鉴权模型很简单：一个共享令牌放在 X-API-Token 头里。
理由：只有自己和手机端调用，不值得为此引入 OAuth/JWT 的复杂度。
以后要接公网时，换成「用户名密码 → JWT」即可，接口形状不变。
"""

from __future__ import annotations

import hmac

from fastapi import Header, HTTPException, status

from agent.config.settings import get_settings


async def require_token(
    x_api_token: str | None = Header(default=None, alias="X-API-Token"),
) -> None:
    """校验访问令牌。API_TOKEN 未配置时视为本地开发模式，直接放行。

    注意：这里刻意不把 Settings 声明成依赖参数。
    FastAPI 会把「带类型注解的参数」当成请求参数解析，
    一旦把 Settings 写在签名里，整个请求体就会被改成 embed 结构
    （变成 {"request": {...}, "settings": {...}}），非常反直觉。
    """
    expected = get_settings().api_token.get_secret_value()
    if not expected:
        return
    if not x_api_token or not hmac.compare_digest(x_api_token, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="令牌无效：请在请求头带上 X-API-Token",
        )
