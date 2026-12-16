"""官网读取：同域名下抓取首页及内链页面（只读 GET，遵守页数上限），输出纯文本。"""

from __future__ import annotations

import re
from collections import deque
from dataclasses import dataclass, field
from urllib.parse import urldefrag, urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from geo.knowledge.public_http import fetch_page, same_site, site_client

UA = "GEO-Agent/0.1 (site-reader)"


@dataclass
class Page:
    url: str
    title: str
    text: str
    images: list[dict] = field(default_factory=list)  # [{src, alt}]：页面上的图片（供素材库，只读）


def page_images(soup: BeautifulSoup, base: str) -> list[dict]:
    """页面图片：img 的 src/data-src/srcset 与 picture 的 source，带 alt 与所在小节标题。"""
    out, seen = [], set()
    for img in soup.find_all("img"):
        cands = [img.get("src"), img.get("data-src")]
        for ss in (
            img.get("srcset"),
            *(
                s.get("srcset")
                for s in (img.find_parent("picture") or soup.new_tag("x")).find_all("source")
            ),
        ):
            if ss:
                # srcset 取最大的一张
                parts = [p.strip().split(" ") for p in ss.split(",") if p.strip()]
                if parts:
                    cands.insert(0, parts[-1][0])
        src = next((c for c in cands if c and not c.startswith("data:")), None)
        if not src:
            continue
        try:
            u = urljoin(base, src)
        except ValueError:
            continue
        if u in seen:
            continue
        seen.add(u)
        head = img.find_previous(["h1", "h2", "h3"])
        out.append(
            {
                "src": u,
                "alt": (img.get("alt") or img.get("title") or "").strip()[:200],
                "section": (head.get_text(" ", strip=True)[:80] if head else ""),
            }
        )
    return out


def _clean(html: str) -> tuple[str, str, list[str]]:
    soup = BeautifulSoup(html, "html.parser")
    links = [a["href"] for a in soup.find_all("a", href=True)]
    for t in soup(["script", "style", "noscript", "svg"]):
        t.decompose()
    title = (soup.title.string or "").strip() if soup.title else ""
    text = re.sub(r"[ \t　]+", " ", soup.get_text("\n"))
    text = re.sub(r"\n\s*\n+", "\n", text).strip()
    return title, text, links


def read_site(root: str, max_pages: int = 12, client: httpx.Client | None = None) -> list[Page]:
    if not (root or "").strip():
        raise ValueError("对象没有官网地址，无法读取官网")
    with site_client(client, UA) as c:
        return _read_site(c, root, max_pages)


def _read_site(c: httpx.Client, root: str, max_pages: int) -> list[Page]:
    queue, seen, pages = deque([root]), set(), []
    budget = max_pages * 3
    scheduled = {root}
    seen_final: set[str] = (
        set()
    )  # 不同链接重定向到同一最终页时只处理一次（避免重复事实与重复模型调用）
    while queue and len(pages) < max_pages and len(seen) < budget:
        url = queue.popleft()
        if url in seen:
            continue
        seen.add(url)
        try:
            r = fetch_page(c, root, url, max_bytes=4_000_000)
        except httpx.HTTPError:
            continue
        if r.status_code != 200 or "text/html" not in r.headers.get("content-type", ""):
            continue
        final = str(r.url)
        if final in seen_final:
            continue
        seen_final.add(final)
        title, text, links = _clean(r.text)
        imgs = page_images(BeautifulSoup(r.text, "html.parser"), final)
        pages.append(Page(url=final, title=title, text=text, images=imgs))
        for href in links:
            if len(scheduled) >= budget:
                break
            try:
                u = urldefrag(urljoin(final, href))[0]
                p = urlparse(u)
            except ValueError:
                continue
            if (
                u not in scheduled
                and same_site(root, u)
                and not re.search(r"\.(jpg|png|pdf|zip|css|js|svg|webp)$", p.path, re.IGNORECASE)
            ):
                scheduled.add(u)
                queue.append(u)
    return pages
