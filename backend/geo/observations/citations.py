"""Parse source identifiers without fetching any remote resource."""

from __future__ import annotations

import re
from ipaddress import ip_address
from urllib.parse import urlsplit


def hostname(value: object, *, url: bool = False) -> str:
    """Canonical comparison host. URL labels and paths never establish ownership."""
    if (
        not isinstance(value, str)
        or not value
        or any(ch.isspace() or ord(ch) < 32 or ch == "\\" for ch in value)
    ):
        return ""
    try:
        u = urlsplit(value if url or "://" in value else "//" + value)
        if u.scheme and u.scheme.lower() not in {"http", "https"}:
            return ""
        if not u.hostname or u.username is not None or u.port == 0 or (url and not u.scheme):
            return ""
        if "%" in u.hostname:
            return ""
        host = u.hostname.rstrip(".").lower()
        try:
            return str(ip_address(host))
        except ValueError:
            pass
        host = host.encode("idna").decode("ascii").removeprefix("www.")
        if len(host) > 253 or not all(
            re.fullmatch("[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part) for part in host.split(".")
        ):
            return ""
        return host
    except ValueError:
        return ""


def is_own(domain: str, website: str | None) -> bool:
    own = hostname(website)
    name = hostname(domain)
    return bool(own and (name == own or name.endswith("." + own)))


def normalize_citations(raw: object) -> tuple[list[dict], bool]:
    """A malformed displayed link makes the list incomplete, even alongside valid links."""
    out = []
    if not isinstance(raw, list):
        return out, False
    complete = True
    for c in raw:
        if not isinstance(c, dict):
            complete = False
            continue
        if c.get("kind") != "displayed_citation":
            continue
        domain = hostname(c.get("domain"))
        if c.get("url"):
            host = hostname(c["url"], url=True)
            if not host or (c.get("domain") and domain != host):
                complete = False
                continue
            domain = host
        if not domain:
            complete = False
            continue
        out.append(
            {
                **c,
                "domain": domain,
                "title": c.get("title") if isinstance(c.get("title"), str) else "",
            }
        )
    return out, complete
