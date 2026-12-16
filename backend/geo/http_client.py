"""工作台 API 与 CMS 的 HTTP 客户端。"""

import httpx


def service_client(base_url: str, *, headers: dict, timeout: float) -> httpx.Client:
    # macOS 系统代理可能把回环请求转到代理服务器，导致本机服务返回 502。
    # 只对本机地址直连，远程服务继续使用部署环境的代理和证书配置。
    local = httpx.URL(base_url).host in {"127.0.0.1", "::1", "localhost"}
    return httpx.Client(base_url=base_url, headers=headers, timeout=timeout, trust_env=not local)
