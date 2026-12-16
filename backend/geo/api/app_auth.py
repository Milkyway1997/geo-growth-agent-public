import hmac
import os

from fastapi import Header, HTTPException, Request


def auth(request: Request, x_token: str | None = Header(default=None)) -> None:
    """工作台与接管通道必须有访问控制（12.10）：配置了 GEO_API_TOKEN 就校验；未配置则只允许本机。"""
    token = os.environ.get("GEO_API_TOKEN")
    if token:
        if (
            not token.strip()
            or not isinstance(x_token, str)
            or not hmac.compare_digest(x_token.encode(), token.encode())
        ):
            raise HTTPException(401, "需要有效的访问令牌")
    elif request.client is None or request.client.host not in ("127.0.0.1", "::1", "testclient"):
        raise HTTPException(403, "未配置 GEO_API_TOKEN 时仅允许本机访问")
