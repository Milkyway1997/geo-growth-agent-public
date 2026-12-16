"""竞品实体分类（P1-6，2026-12-15）：读取时把工具/平台/机构从“同类商家”口径移出，保留原始证据。

- 规则确定性、不调模型；原始 judgment.entities 不改。
- 分类优先级：overrides > dictionary(别名) > 服务商特征 > 机构特征 > 工具后缀 > 疑似 AI > 上下文 > 默认 service。
- 默认保守：没有非服务商证据就按 service 计入（宁可漏标，不误杀真实商家）。
"""

from __future__ import annotations

import os
import re
from functools import lru_cache
from pathlib import Path

import yaml

PATH = Path(
    os.environ.get(
        "GEO_COMPETITOR_TAXONOMY",
        Path(__file__).resolve().parents[3] / "config" / "competitor_taxonomy.yaml",
    )
)


def _path() -> Path:
    # 测试可通过 env 指向临时配置；运行时读当前环境变量（lru_cache 以路径为键）
    return Path(os.environ.get("GEO_COMPETITOR_TAXONOMY", str(PATH)))


@lru_cache(maxsize=8)
def _load(path: str) -> dict:
    try:
        return yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        return {}


def load() -> dict:
    return _load(str(_path()))


def clear_cache() -> None:
    _load.cache_clear()


def _strip_punct(s: str) -> str:
    return re.sub(r"[\s.·•\-_+【】\[\]“”\"'「」]", "", (s or "").strip())


def normalize_key(name: str) -> str:
    """实体归一键：与旧 _norm 同口径（去括号/地区/通用后缀），再去掉 . - _ + 等标点并小写。"""
    n = re.sub(r"[（(][^）)]{0,30}[）)]", "", name or "")
    n = re.sub(r"[\s·•【】\[\]“”\"'「」]", "", n)
    n = re.sub(r"^(北京市?|上海市?|丰台区?|海淀区?|朝阳区?)", "", n)
    prev = None
    while prev != n:
        prev = n
        n = re.sub(
            r"(有限责任公司|股份有限公司|有限公司|公司|工作室|录音棚|录音室|studio|音乐|文化传媒|传媒)$",
            "",
            n,
            flags=re.IGNORECASE,
        )
    n = _strip_punct(n).lower()
    return n


def _dictionary_index() -> dict[str, tuple[str, dict]]:
    """规范化别名 → (规范 key, 词典条目)。"""
    out: dict[str, tuple[str, dict]] = {}
    for key, meta in (load().get("dictionary") or {}).items():
        names = [key, meta.get("display") or "", *(meta.get("aliases") or [])]
        for nm in names:
            if nm:
                out.setdefault(normalize_key(str(nm)), (key, meta))
                out.setdefault(_strip_punct(str(nm)).lower(), (key, meta))
    return out


def canonical(name: str) -> tuple[str, dict | None]:
    """返回 (规范 key, 词典条目或 None)；别名写法合并到同一规范 key（LALAL.AI / Lalal AI）。"""
    nm = name or ""
    for probe in (nm, _strip_punct(nm)):
        hit = _dictionary_index().get(normalize_key(probe)) or _dictionary_index().get(
            probe.lower()
        )
        if hit:
            return hit
    return normalize_key(nm), None


def entity_key(name: str) -> str:
    return canonical(name)[0]


def alias_keys(name: str) -> set[str]:
    """实体的归一键集合：主名 + 括号里的别名/店名。
    例：「百和乐胜（B.H.Y.S录音棚）」与「B.H.Y.S录音棚（百和乐胜）」共享 {百和乐胜, bhys}，应视为同一实体。"""
    nm = name or ""
    out = {canonical(nm)[0]}
    for part in re.findall(r"[（(]([^）)]{1,40})[）)]", nm):
        part = part.strip()
        if part:
            out.add(canonical(part)[0])
    # 无括号的“中文名 + 英文名”写法：玩乐录音棚 GIOSICA / 707 Studio 等；
    # 与「玩乐录音棚 (GIOSICA)」应共享别名键（2026-12-15 千问消费端答案抽取实测）。
    m = re.match(r"^(.*?)[\s·\-]+([A-Za-z][A-Za-z0-9&.\- ]{1,24})$", nm.strip())
    if m and re.search(r"[\u3400-\u9fff]", m.group(1)):
        base, eng = m.group(1).strip(), m.group(2).strip()
        if base:
            out.add(canonical(base)[0])
        if eng:
            out.add(canonical(eng)[0])
    return {k for k in out if k}


def _label(kind: str) -> str:
    cats = load().get("categories") or {}
    return (cats.get(kind) or {}).get("label", kind)


def _counted(kind: str) -> bool:
    cats = load().get("categories") or {}
    return bool((cats.get(kind) or {}).get("counted", True))


def _snippet(name: str, answer_text: str, window: int) -> str:
    if not answer_text or not name:
        return ""
    low, nm = answer_text.lower(), name.lower()
    idx = low.find(nm)
    if idx < 0:
        nm2 = _strip_punct(name).lower()
        idx = _strip_punct(answer_text).lower().find(nm2)
        if idx < 0:
            return ""
    start = max(0, idx - window * 2)
    return answer_text[start : idx + len(name) + window * 2].strip()[:240]


def _has_context(answer_text: str, name: str, patterns: list[str], window: int) -> bool:
    if not answer_text or not patterns:
        return False
    snip = _snippet(name, answer_text, window).lower()
    if not snip:
        return False
    return any(str(p).lower() in snip for p in patterns)


def classify(name: str, answer_text: str = "") -> dict:
    """返回 {kind, label, counted, confidence, source, evidence, key, display, aliases}。"""
    nm = (name or "").strip()
    rules = load().get("rules") or {}
    window = int(rules.get("context_window") or 60)
    key, meta = canonical(nm)
    low = nm.lower()

    def out(kind: str, source: str, confidence: str = "suspected", evidence: str = "") -> dict:
        return {
            "key": key,
            "display": (meta or {}).get("display") or nm,
            "kind": kind,
            "kind_label": _label(kind),
            "counted": _counted(kind),
            "kind_confidence": confidence,
            "kind_source": source,
            "kind_evidence": evidence[:240],
            "aliases": list((meta or {}).get("aliases") or []),
        }

    # 1) 人工 overrides（raw / 规范化 / 词典 key 都匹配）
    overrides = load().get("overrides") or {}
    for ov_key, ov_val in overrides.items():
        ovk = str(ov_key)
        if ovk in (nm, key) or normalize_key(ovk) in (normalize_key(nm), key):
            kind = (
                ov_val if isinstance(ov_val, str) else (ov_val or {}).get("category") or "service"
            )
            return out(kind, "override", "confirmed", "人工 override")

    # 2) 词典
    if meta is not None:
        kind = meta.get("category") or "tool"
        return out(
            kind, "dictionary", "suspected", meta.get("note") or _snippet(nm, answer_text, window)
        )

    # 3) 强服务商特征（优先于 AI/工具疑似，避免误杀“AI 音乐工作室/录音棚”）
    if any(low.endswith(str(s).lower()) for s in rules.get("service_suffixes") or []):
        return out("service", "rule:service_suffix", "suspected", _snippet(nm, answer_text, window))
    if any(str(s).lower() in low for s in rules.get("service_contains") or []):
        return out(
            "service", "rule:service_contains", "suspected", _snippet(nm, answer_text, window)
        )

    # 4) 机构特征（出版社/院校/研究院等）
    if any(low.endswith(str(s).lower()) for s in rules.get("institution_suffixes") or []):
        return out(
            "institution", "rule:institution_suffix", "suspected", _snippet(nm, answer_text, window)
        )

    # 5) 工具后缀
    if any(low.endswith(str(s).lower()) for s in rules.get("tool_suffixes") or []):
        return out("tool", "rule:tool_suffix", "suspected", _snippet(nm, answer_text, window))

    # 6) 疑似工具后缀（AI）
    if any(low.endswith(str(s).lower()) for s in rules.get("tool_suspected_suffixes") or []):
        return out(
            "tool", "rule:tool_suspected_suffix", "suspected", _snippet(nm, answer_text, window)
        )

    # 7) 上下文证据
    tool_ctx = _has_context(answer_text, nm, rules.get("context_tool_patterns") or [], window)
    svc_ctx = _has_context(answer_text, nm, rules.get("context_service_patterns") or [], window)
    inst_ctx = _has_context(
        answer_text, nm, rules.get("context_institution_patterns") or [], window
    )
    if tool_ctx and not svc_ctx and not inst_ctx:
        return out("tool", "rule:context", "suspected", _snippet(nm, answer_text, window))
    if inst_ctx and not svc_ctx and not tool_ctx:
        return out("institution", "rule:context", "suspected", _snippet(nm, answer_text, window))
    if svc_ctx and not tool_ctx and not inst_ctx:
        return out("service", "rule:context", "suspected", _snippet(nm, answer_text, window))
    if (tool_ctx or inst_ctx) and svc_ctx:
        return out(
            "unknown", "rule:context_conflict", "suspected", _snippet(nm, answer_text, window)
        )

    # 8) 兜底：默认 service（不因没命中就删除）
    return out("service", "default", "suspected", _snippet(nm, answer_text, window))


def match_aliases(names: list[str], cite_text: str) -> bool:
    """名称/别名/规范 key 是否出现在来源标题+链接文本里（大小写、空白、标点归一化后匹配）。"""
    if not cite_text:
        return False
    hay = _strip_punct(cite_text).lower()
    for nm in names:
        if not nm:
            continue
        if nm in cite_text or _strip_punct(nm).lower() in hay:
            return True
        key, meta = canonical(nm)
        if key and key in hay:
            return True
        for al in (meta or {}).get("aliases") or []:
            if _strip_punct(str(al)).lower() in hay:
                return True
    return False


def is_stopword(name: str) -> bool:
    """明显平台/公用事业/管理单位（不是“工具型”）：不进竞品表；配置 stopwords 优先，缺失时用内置兜底。"""
    bare = re.sub(r"[（(][^）)]*[）)]", "", name or "")
    low = bare.casefold()
    sw = load().get("stopwords") or {}
    plat = {str(x).casefold() for x in (sw.get("platform_names") or [])}
    suffixes = tuple(str(x).casefold() for x in (sw.get("non_competitor_suffixes") or []))
    any_words = tuple(str(x).casefold() for x in (sw.get("non_competitor_any") or []))
    if plat and low in plat:
        return True
    if suffixes and low.endswith(suffixes):
        return True
    if any_words and any(w in (name or "").casefold() for w in any_words):
        return True
    if not sw:  # 配置缺失时的兜底，避免完全失守
        return bool(
            re.match(
                r"^(小红书|大众点评|美团|抖音|微博|知乎|百度|高德|淘宝|京东|豆包|千问|DeepSeek|微信|公众号|企查查|天眼查|爱企查|百度百科)$",
                bare,
                re.IGNORECASE,
            )
            or re.search(
                r"(网|平台|政府|供电所|供电公司|管理局|委员会|医院|学校|大学|中学|小学)$", bare
            )
            or re.search(r"国家电网|南方电网|电网公司|政府|供电局", name or "")
        )
    return False
