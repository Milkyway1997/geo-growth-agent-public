"""千问网页版来源抽屉解析。只认页面真实展示的条目（displayed_citation）；表头总数用于核对提取是否完整。

抽屉文本形态（2026-12 实测）：
    参考来源（N）
    <序号><标题>
    <站点名（可含空格，可为空或与域名相同）> <域名[:端口]>
    [<日期 - 摘要>]
序号与标题之间没有分隔：标题以数字开头时（“1707 Studio”“42026年…”）按期望序号切分，不用贪婪匹配。"""

from __future__ import annotations

import re

HEADER = re.compile(r"^参考来源[（(](\d+)[）)]")
DOMAIN = r"(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}"
SITE = re.compile(rf"^(?:.{{0,40}}?\s)?({DOMAIN})(?::\d{{2,5}})?\s*$")
MAX_GAP = 3  # 允许中间缺几条（被截断/未渲染），缺失由总数核对暴露


def _rank_prefix(line: str, lo: int, hi: int) -> tuple[int, str] | None:
    """行首是否为 lo..hi 中的某个序号（优先最小的）。"""
    for r in range(lo, hi + 1):
        p = str(r)
        if line.startswith(p) and len(line) > len(p):
            return r, line[len(p) :].strip()
    return None


def parse_sources(text: str, first_max: int = 1 + MAX_GAP) -> tuple[list[dict], int | None]:
    """返回 (条目列表, 表头声明的总数)。每条：rank/title/domain/kind='displayed_citation'。
    first_max：第一条允许的最大序号（滚动后读到的片段不从 1 开始）。"""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    total = None
    if lines and (m := HEADER.match(lines[0])):
        total = int(m.group(1))
        lines = lines[1:]
    out: list[dict] = []
    i = 0
    while i < len(lines):
        lo = (out[-1]["rank"] + 1) if out else 1
        hi = lo + MAX_GAP if out else first_max
        hit = _rank_prefix(lines[i], lo, hi)
        site = SITE.match(lines[i + 1]) if i + 1 < len(lines) else None
        if hit and site and hit[1]:
            out.append(
                {
                    "rank": hit[0],
                    "title": hit[1],
                    "domain": site.group(1).lower(),
                    "kind": "displayed_citation",
                }
            )
            i += 2
        else:
            i += 1  # 摘要行、标题换行等：跳过，不猜测；由总数核对暴露缺失
    return out, total


def merge_sources(chunks: list[str]) -> tuple[list[dict], int | None]:
    """抽屉分多次读取（滚动后才渲染后面的条目）时合并：按序号去重，表头总数取任一非空值。"""
    by_rank: dict[int, dict] = {}
    total = None
    for t in chunks:
        top = max(by_rank, default=0)
        items, tot = parse_sources(t, first_max=top + 1 + MAX_GAP)
        total = total if total is not None else tot
        for it in items:
            by_rank.setdefault(it["rank"], it)
    return [by_rank[r] for r in sorted(by_rank)], total
