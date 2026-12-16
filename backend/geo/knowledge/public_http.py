"""Anonymous, bounded website GETs. Redirects never expand the owner's site.

The production transport connects to the checked address while preserving Host
and TLS verification. Test clients supply their own transport (usually MockTransport).
"""

from __future__ import annotations

import socket
from collections.abc import Iterator
from contextlib import contextmanager
from ipaddress import ip_address

import httpx

MAX_REDIRECTS = 4


class SiteReadError(httpx.HTTPError):
    """A URL, redirect or response violated the website read contract."""


class PublicTransport(httpx.HTTPTransport):
    def __init__(self):
        # Pool keys use the destination IP. Never reuse a TLS session across names.
        super().__init__(limits=httpx.Limits(max_keepalive_connections=0))

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        host = request.url.raw_host.decode("ascii")
        try:
            records = socket.getaddrinfo(
                host,
                request.url.port or (443 if request.url.scheme == "https" else 80),
                type=socket.SOCK_STREAM,
            )
            addresses = [ip_address(r[4][0]) for r in records]
        except (OSError, ValueError, UnicodeError) as exc:
            raise SiteReadError("website address unavailable") from exc
        if not addresses or any(
            not ip.is_global or ip.is_multicast or ip.is_reserved for ip in addresses
        ):
            raise SiteReadError("public website address required")
        # Keep failover bounded even if resolution returns many addresses.
        targets = list(dict.fromkeys(addresses))[:2]
        for ip in targets:
            target = httpx.Request(
                "GET",
                request.url.copy_with(host=str(ip)),
                headers={
                    "Host": request.headers["host"],
                    "User-Agent": request.headers["user-agent"],
                    "Accept-Encoding": "identity",
                },
                extensions={**request.extensions, "sni_hostname": host},
            )
            try:
                return super().handle_request(target)
            except (httpx.ConnectError, httpx.ConnectTimeout):
                if ip == targets[-1]:
                    raise
        raise SiteReadError("website unavailable")


@contextmanager
def site_client(client: httpx.Client | None, ua: str) -> Iterator[httpx.Client]:
    if client is not None:
        yield client
        return
    with httpx.Client(timeout=20, transport=PublicTransport(), headers={"User-Agent": ua}) as owned:
        yield owned


def _site(value: str) -> httpx.URL:
    try:
        url = httpx.URL(value)
    except (httpx.InvalidURL, ValueError) as exc:
        raise SiteReadError("invalid website URL") from exc
    if (
        url.scheme not in ("http", "https")
        or not url.host
        or url.userinfo
        or url.port is not None
        or any(ch.isspace() for ch in url.host)
        or "%" in url.host
        or "\\" in value
    ):
        raise SiteReadError("invalid website URL")
    return url


def same_site(root: str, url: str) -> bool:
    try:
        src, dst = _site(root), _site(url)
        return src.raw_host.removeprefix(b"www.") == dst.raw_host.removeprefix(b"www.") and (
            src.scheme == "http" or dst.scheme == "https"
        )
    except SiteReadError:
        return False


def fetch_page(client: httpx.Client, root: str, url: str, *, max_bytes: int) -> httpx.Response:
    """Limit bytes before text/image parsing, even without a Content-Length header."""
    history = []
    for _ in range(MAX_REDIRECTS + 1):
        if not same_site(root, url) or (history and not same_site(str(history[-1].url), url)):
            raise SiteReadError("outside website scope")
        try:
            with client.stream(
                "GET", url, follow_redirects=False, headers={"Accept-Encoding": "identity"}
            ) as response:
                if response.is_redirect and response.next_request is not None:
                    history.append(response)
                    url = str(response.next_request.url)
                    continue
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise SiteReadError("unexpected content encoding")
                data = bytearray()
                for chunk in response.iter_bytes():
                    if len(data) + len(chunk) > max_bytes:
                        raise SiteReadError("website response too large")
                    data.extend(chunk)
                return httpx.Response(
                    response.status_code,
                    headers=response.headers,
                    content=bytes(data),
                    history=history,
                    request=response.request,
                )
        except httpx.InvalidURL as exc:
            raise SiteReadError("invalid website URL") from exc
    raise SiteReadError("too many redirects")
