"""站点审计（9.1）：只读 HTTP + HTML 解析。每个发现都带 URL、实际值和证据；不把所有 URL 一律要求 200/可索引——
是否符合预期由页面用途（expected）决定，默认期望 200 + 可索引。"""

from __future__ import annotations

import json
import re
from collections import deque
from dataclasses import dataclass, field
from urllib.parse import urldefrag, urljoin, urlparse
from xml.etree import ElementTree

import httpx
from bs4 import BeautifulSoup

from geo.knowledge.public_http import fetch_page, same_site, site_client

UA = "GEO-Agent/0.1 (site-audit)"
AUDIT_VERSION = "audit-v2"
MAX_MAPS = 12
MAX_LINKS = 10_000


@dataclass
class PageInfo:
    url: str
    final_url: str
    status: int | None
    redirects: list[str] = field(default_factory=list)
    title: str | None = None
    meta_description: str | None = None
    h1: list[str] = field(default_factory=list)
    canonical: str | None = None
    robots_meta: str | None = None
    lang: str | None = None
    jsonld_types: list[str] = field(default_factory=list)
    internal_links: list[str] = field(default_factory=list)
    text_len: int = 0
    word_count_zh: int = 0
    error: str | None = None


@dataclass
class Finding:
    code: str
    severity: str  # high | medium | low
    url: str
    observed: str
    why: str
    evidence: dict = field(default_factory=dict)
    fix_hint: str = ""


def parse_page(
    url: str, final_url: str, status: int | None, html: str, redirects: list[str]
) -> PageInfo:
    soup = BeautifulSoup(html, "html.parser")

    def meta(name: str) -> str | None:
        t = soup.find("meta", attrs={"name": re.compile(f"^{name}$", re.IGNORECASE)})
        return t.get("content", "").strip() if t and t.get("content") else None

    can = soup.find("link", rel=lambda v: v and "canonical" in (v if isinstance(v, list) else [v]))
    types = []
    for sc in soup.find_all("script", type="application/ld+json"):
        try:
            d = json.loads(sc.string or "{}")
        except (json.JSONDecodeError, RecursionError):
            types.append("INVALID_JSON")
            continue
        nodes = d if isinstance(d, list) else [d]
        for n in nodes:
            graph = n.get("@graph", [n]) if isinstance(n, dict) else None
            if not isinstance(graph, list):
                types.append("INVALID_JSON")
                continue
            for node in graph:
                t = node.get("@type") if isinstance(node, dict) else None
                values = t if isinstance(t, list) else [t] if t else []
                types.extend(x if isinstance(x, str) else "INVALID_JSON" for x in values)
    links = []
    for a in soup.find_all("a", href=True, limit=MAX_LINKS):
        try:
            u = urldefrag(urljoin(final_url, a["href"]))[0]
        except ValueError:
            continue
        if same_site(final_url, u):
            links.append(u)
    for t in soup(["script", "style", "noscript"]):
        t.decompose()
    body = re.sub(r"\s+", "", soup.get_text())
    return PageInfo(
        url=url,
        final_url=final_url,
        status=status,
        redirects=redirects,
        title=(soup.title.string or "").strip() if soup.title and soup.title.string else None,
        meta_description=meta("description"),
        h1=[h.get_text(strip=True) for h in soup.find_all("h1")],
        canonical=can.get("href") if can else None,
        robots_meta=meta("robots"),
        lang=(soup.html.get("lang") if soup.html else None),
        jsonld_types=types,
        internal_links=list(dict.fromkeys(links)),
        text_len=len(body),
        word_count_zh=len(re.findall(r"[一-鿿]", body)),
    )


def fetch(client: httpx.Client, url: str, *, root: str | None = None) -> PageInfo:
    try:
        r = fetch_page(client, root or url, url, max_bytes=4_000_000)
    except httpx.HTTPError as e:
        return PageInfo(url=url, final_url=url, status=None, error=type(e).__name__)
    chain = [str(h.url) + f" [{h.status_code}]" for h in r.history]
    if "text/html" not in r.headers.get("content-type", ""):
        return PageInfo(
            url=url, final_url=str(r.url), status=r.status_code, redirects=chain, error="not_html"
        )
    return parse_page(url, str(r.url), r.status_code, r.text, chain)


def _read_sitemap(
    client: httpx.Client, root: str, url: str, seen: set[str], diag: dict, depth: int = 0
) -> tuple[list[str], str]:
    """Budget counts failed reads and nested indices, not just successful pages."""
    if url in seen or not same_site(root, url):
        return [], "skipped"
    if len(seen) >= MAX_MAPS:
        diag["truncated"] = True
        return [], "truncated"
    seen.add(url)
    try:
        r = fetch_page(client, root, url, max_bytes=4_000_000)
    except httpx.HTTPError:
        return [], "unreadable"
    if r.status_code != 200:
        return [], "missing" if r.status_code in (404, 410) else "unreadable"
    if "html" in r.headers.get("content-type", "").lower() or r.text.lstrip().lower().startswith(
        ("<!doctype html", "<html")
    ):
        return [], "html_soft_404"
    try:
        el = ElementTree.fromstring(r.content)
    except (ElementTree.ParseError, ValueError, LookupError):
        return [], "invalid"
    if el.tag.split("}")[-1] not in ("sitemapindex", "urlset"):
        return [], "invalid"
    locs = [
        e.text.strip()
        for e in el.iter()
        if e.tag.endswith("}loc") or e.tag == "loc"
        if e.text and not e.tag.startswith("{http://www.google.com/schemas/sitemap-image")
    ]
    if len(locs) > MAX_LINKS:
        diag["truncated"] = True
    if el.tag.endswith("sitemapindex"):
        if depth >= 2:
            diag["truncated"] = True
            return [], "truncated"
        out = []
        for child in locs[:MAX_LINKS]:
            if len(seen) >= MAX_MAPS or len(out) >= MAX_LINKS:
                diag["truncated"] = True
                break
            if child in seen:
                continue
            urls, status = _read_sitemap(client, root, child, seen, diag, depth + 1)
            if status != "ok":
                diag["sitemap_incomplete"] = True
            out.extend(urls)
        if len(out) > MAX_LINKS:
            diag["truncated"] = True
        return out[:MAX_LINKS], "ok"
    urls = [u for u in locs[:MAX_LINKS] if same_site(root, u)]
    if len(urls) != len(locs) or not urls:
        diag["sitemap_incomplete"] = True
    return urls, "ok"


def sitemap_urls(client: httpx.Client, root: str) -> tuple[list[str], str | None, dict]:
    """返回 (sitemap 页面 URL, robots.txt 文本, 诊断信息)。优先 robots.txt 声明，其次 /sitemap.xml。"""
    base = f"{urlparse(root).scheme}://{urlparse(root).netloc}"
    robots = ""
    robots_status = "unreadable"
    try:
        rr = fetch_page(client, root, base + "/robots.txt", max_bytes=512_000)
        if rr.status_code == 200 and "html" not in rr.headers.get("content-type", "").lower():
            robots = rr.text
            robots_status = "present"
        elif rr.status_code in {404, 410}:
            robots_status = "missing"
    except httpx.HTTPError:
        pass
    declared = re.findall(r"(?im)^sitemap:\s*(\S+)", robots)
    diag = {
        "declared": declared[:MAX_MAPS],
        "default_status": None,
        "robots_status": robots_status,
        "truncated": len(declared) > MAX_MAPS,
    }
    urls = []
    seen = set()
    default_url = base + "/sitemap.xml"
    for candidate in dict.fromkeys([*declared[:MAX_MAPS], default_url]):
        if len(urls) >= MAX_LINKS:
            diag["truncated"] = True
            break
        found, status = _read_sitemap(client, root, candidate, seen, diag)
        if candidate == default_url:
            diag["default_status"] = status
        if not declared or candidate in declared:
            if status not in ("ok", "missing"):
                diag["sitemap_incomplete"] = True
            urls.extend(found)
    if len(urls) > MAX_LINKS:
        diag["truncated"] = True
    urls = urls[:MAX_LINKS]
    try:  # 探测一个必然不存在的路径：返回 200 说明整站对未知地址返回软 404
        pr = fetch_page(client, root, base + "/geo-audit-probe-4f9c1e7a/", max_bytes=1_000_000)
        diag["unknown_path_status"] = pr.status_code
    except httpx.HTTPError:
        diag["unknown_path_status"] = None
    return list(dict.fromkeys(urls)), robots if robots_status == "present" else None, diag


def crawl(
    root: str, max_pages: int = 25, client: httpx.Client | None = None
) -> tuple[dict[str, PageInfo], list[str], str | None, dict]:
    with site_client(client, UA) as c:
        return _crawl(c, root, max_pages)


def _crawl(c: httpx.Client, root: str, max_pages: int):
    sm, robots, diag = sitemap_urls(c, root)
    queue = deque([root, *sm])
    scheduled = set(queue)
    pages: dict[str, PageInfo] = {}
    while queue and len(pages) < max_pages:
        u = urldefrag(queue.popleft())[0]
        if u in pages:
            continue
        p = fetch(c, u, root=root)
        pages[u] = p
        for link in p.internal_links:
            if len(scheduled) >= MAX_LINKS:
                diag["truncated"] = True
                break
            if link not in scheduled and not re.search(
                r"\.(jpg|jpeg|png|gif|pdf|zip|css|js|svg|webp|mp3|mp4|xml|txt)$",
                link,
                re.IGNORECASE,
            ):
                scheduled.add(link)
                queue.append(link)
    # 抓取被页数上限截断时，“孤立页面”无法可靠判断（链向它的页面可能没抓到）
    diag["truncated"] = diag["truncated"] or bool(queue)
    return pages, sm, robots, diag


def _unambiguous_global_block(robots: str) -> bool:
    """Conservative sufficient condition only. Never generalize a named group."""
    has_group = False
    blocks_root = False
    for line in robots.lstrip("\ufeff").splitlines():
        key, sep, value = line.partition("#")[0].partition(":")
        if not sep:
            continue
        key, value = key.strip().lower(), value.strip()
        if key == "user-agent":
            if value != "*":
                return False
            has_group = True
        elif key == "allow" and value:
            return False
        elif key == "disallow" and has_group and value == "/":
            blocks_root = True
    return blocks_root


def analyze(
    pages: dict[str, PageInfo],
    sitemap: list[str],
    robots_txt: str | None,
    root: str,
    expected: dict[str, dict] | None = None,
    sitemap_diag: dict | None = None,
) -> list[Finding]:
    """expected：{url: {"status": 301/200, "indexable": False}} 页面设计意图；未声明默认 200 + 可索引。"""
    expected = expected or {}
    out: list[Finding] = []
    # 按最终地址去重：http→https、裸域→www 的正常 301 不是两个页面
    seen_final: dict[str, str] = {}
    for u in list(pages):
        fu = pages[u].final_url.rstrip("/")
        if fu in seen_final and u != seen_final[fu]:
            del pages[u]
        else:
            seen_final[fu] = u
    titles: dict[str, list[str]] = {}
    inbound: dict[str, int] = {u: 0 for u in pages}
    for p in pages.values():
        for link in p.internal_links:
            if link in inbound and link != p.url:
                inbound[link] += 1
    for u, p in pages.items():
        exp = expected.get(u, {})
        want_status = exp.get("status", 200)
        if p.status is None:
            out.append(
                Finding(
                    "fetch_failed",
                    "high",
                    u,
                    f"请求失败：{p.error}",
                    "本轮读取未完成，需先区分访问限制、格式或网络原因。",
                    {"error": p.error},
                )
            )
            continue
        if p.status != want_status:
            sev = "high" if p.status >= 400 else "medium"
            out.append(
                Finding(
                    "unexpected_status",
                    sev,
                    u,
                    f"HTTP {p.status}（预期 {want_status}）",
                    "状态码与页面设计意图不符",
                    {"status": p.status, "redirects": p.redirects},
                )
            )
        if p.error == "not_html":
            continue
        indexable_expected = exp.get("indexable", True)
        noindex = bool(p.robots_meta and "noindex" in p.robots_meta.lower())
        if noindex and indexable_expected:
            out.append(
                Finding(
                    "unexpected_noindex",
                    "high",
                    u,
                    f"meta robots={p.robots_meta}",
                    "页面被设为不索引，但预期可索引",
                    {"robots": p.robots_meta},
                    "确认是否有意；无意则移除 noindex",
                )
            )
        if not p.title:
            out.append(
                Finding(
                    "missing_title",
                    "high",
                    u,
                    "没有 <title>",
                    "标题是搜索结果和 AI 引用时最先被读取的信息",
                    {},
                    "补充含业务/地区词的唯一标题",
                )
            )
        else:
            titles.setdefault(p.title, []).append(u)
            if len(p.title) > 60:
                out.append(
                    Finding(
                        "title_too_long",
                        "low",
                        u,
                        f"标题 {len(p.title)} 字",
                        "过长标题在结果页被截断",
                        {"title": p.title},
                    )
                )
        if not p.meta_description:
            out.append(
                Finding(
                    "missing_description",
                    "medium",
                    u,
                    "没有 meta description",
                    "缺少摘要，搜索结果摘要由引擎自行截取",
                    {},
                    "写一句说明页面回答什么问题",
                )
            )
        if len(p.h1) == 0:
            out.append(Finding("missing_h1", "medium", u, "没有 H1", "缺少页面主题的明确标题", {}))
        elif len(p.h1) > 1:
            out.append(
                Finding(
                    "multiple_h1",
                    "low",
                    u,
                    f"{len(p.h1)} 个 H1",
                    "多个 H1 让主题不清晰",
                    {"h1": p.h1},
                )
            )
        if p.canonical and urldefrag(urljoin(p.final_url, p.canonical))[0].rstrip(
            "/"
        ) != p.final_url.rstrip("/"):
            out.append(
                Finding(
                    "canonical_differs",
                    "medium",
                    u,
                    f"canonical → {p.canonical}",
                    "规范地址与当前页面不同，核对是否有意",
                    {"canonical": p.canonical},
                )
            )
        if not p.canonical:
            out.append(
                Finding(
                    "missing_canonical", "low", u, "没有 canonical", "多个 URL 变体可能分散权重", {}
                )
            )
        if not p.lang:
            out.append(
                Finding(
                    "missing_lang", "low", u, "<html> 没有 lang", "语言声明有助于识别中文内容", {}
                )
            )
        if p.word_count_zh < 150 and p.status == 200:
            out.append(
                Finding(
                    "thin_content",
                    "medium",
                    u,
                    f"中文字数仅 {p.word_count_zh}",
                    "正文很短，难以直接回答用户问题",
                    {"zh_chars": p.word_count_zh},
                )
            )
        if not p.jsonld_types:
            out.append(
                Finding(
                    "no_structured_data",
                    "low",
                    u,
                    "没有 JSON-LD",
                    "可为真实存在的企业/服务补充结构化数据（只写页面里确有的信息）",
                    {},
                )
            )
        if (
            not (sitemap_diag or {}).get("truncated")
            and inbound.get(u, 0) == 0
            and u.rstrip("/") != root.rstrip("/")
        ):
            out.append(
                Finding(
                    "orphan_page",
                    "medium",
                    u,
                    "抓取范围内没有任何页面链向它",
                    "孤立页面难被发现",
                    {},
                )
            )
    for t, us in titles.items():
        if len(us) > 1:
            out.append(
                Finding(
                    "duplicate_title",
                    "medium",
                    us[0],
                    f"{len(us)} 个页面共用标题「{t[:30]}」",
                    "重复标题让页面主题不可区分",
                    {"urls": us},
                )
            )
    diag = sitemap_diag or {}
    if diag.get("unknown_path_status") == 200:
        out.append(
            Finding(
                "sitewide_soft_404",
                "high",
                root.rstrip("/") + "/geo-audit-probe-4f9c1e7a/",
                "一条预期不存在的路径返回 HTTP 200",
                "可能存在软 404，请复核返回内容及其他路径。单次状态码无法证明全站行为。",
                {"probe_status": 200},
                "让服务端对未匹配的地址返回 404 状态码（可以仍显示友好的错误页）",
            )
        )
    if diag.get("default_status") == "html_soft_404":
        out.append(
            Finding(
                "sitemap_xml_soft_404",
                "medium",
                root.rstrip("/") + "/sitemap.xml",
                "/sitemap.xml 返回 200 但内容是 HTML 页面",
                "常见路径返回软 404：不读 robots.txt 的抓取器会拿到错误内容",
                {"declared": diag.get("declared")},
                "让 /sitemap.xml 重定向到真实 sitemap，或返回 404",
            )
        )
    incomplete = (
        diag.get("truncated")
        or diag.get("sitemap_incomplete")
        or diag.get("robots_status") == "unreadable"
    )
    if incomplete:
        out.append(
            Finding(
                "discovery_incomplete",
                "low",
                root,
                "抓取范围受限或部分发现文件无法读取",
                "暂不能判断页面是否缺失，请先核对读取状态和抓取上限。",
                {
                    k: diag.get(k)
                    for k in ("robots_status", "default_status", "sitemap_incomplete", "truncated")
                },
            )
        )
    elif not sitemap:
        out.append(
            Finding("no_sitemap", "medium", root, "未找到 sitemap", "sitemap 帮助发现全部页面", {})
        )
    else:
        in_sm = {x.rstrip("/") for x in sitemap}
        # 按最终地址比较：裸域/http 的正常 301 不算“不在 sitemap”
        missing = [
            u for u, p in pages.items() if p.status == 200 and p.final_url.rstrip("/") not in in_sm
        ]
        if missing:
            out.append(
                Finding(
                    "pages_not_in_sitemap",
                    "low",
                    root,
                    f"{len(missing)} 个已抓取页面不在 sitemap",
                    "sitemap 与实际页面不一致",
                    {"urls": missing[:10]},
                )
            )
    if robots_txt is None and diag.get("robots_status", "missing") == "missing":
        out.append(
            Finding(
                "no_robots_txt", "low", root, "没有 robots.txt", "无抓取规则也无 sitemap 声明", {}
            )
        )
    elif robots_txt and _unambiguous_global_block(robots_txt):
        out.append(
            Finding(
                "robots_blocks_all",
                "high",
                root,
                "robots.txt 含 Disallow: /",
                "整站禁止抓取",
                {"robots": robots_txt[:300]},
            )
        )
    return out
