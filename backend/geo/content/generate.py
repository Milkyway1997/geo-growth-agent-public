"""内容起草与自动修订（10.2/10.3）：ContentBrief → 起草 → 程序检查 → 针对性修订 → 删除仍无依据的段落。
检查对象：关键主张必须引用提供的资料并带逐字原文；正文里的数字（价格/电话/日期/数量）必须出现在资料里。
不编造案例、资质、价格；资料不足就缩小范围，不写。"""

from __future__ import annotations

import html
import json
import re
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from geo.model_gateway.gateway import ModelGateway
from geo.model_gateway.structured import read_result
from geo.queries.ranking import similarity
from geo.storage.models import Action, ContentItem, ContentVersion, KnowledgeItem, Subject
from geo.subjects.service import active_knowledge

GEN_VERSION = "content-gen-v3.4"  # Include title and metadata in evidence review.
NUM = re.compile(r"\d[\d,.]*")
# 通用格式/规格词里的数字不是事实（MP3、4K、3D、5G…）；设备型号（U87、1073SPX）仍按资料核对
FORMAT_TOKENS = re.compile(
    r"(?i)(?<![a-z0-9])(mp3|mp4|m4a|4k|8k|1080p|720p|3d|2d|5g|4g|h5|24bit|48khz|44\.1khz)(?![a-z0-9])"
)
# 把写作依据说漏到正文里（“资料中未提及…”“根据提供的资料”）：对读者无意义、暴露是机器按资料写的，属于低质量信号
META_LEAK = re.compile(
    r"(资料|材料|知识库|提供的信息|已知信息)(中|里|上)?(并?未|没有?|暂无|未曾)(明确|详细)?"
    r"(提及|提到|说明|写|列出|显示|记载|详述|介绍|涉及|描述)"
    r"|(根据|依据|按照)(所给|提供的|上述|以上|已知|现有)?(资料|材料|知识库|信息)"
    r"|(资料|材料|知识库)(显示|提到|提及|中提到|里提到)"
)
_CONJ = re.compile(r"^(但是|但|不过|然而|可是)[，,]?")


ORG = re.compile(
    r"[一-龥A-Za-z0-9]{2,16}?(有限公司|公司|工作室|录音棚|音乐厂牌|唱片|传媒|文化|科技)"
)


def foreign_names(titles: list[str], facts: list[KnowledgeItem], own_name: str) -> list[str]:
    """被引用页面标题里出现、但不是我方且资料里没有的机构名：起草稿里不得出现（不借别家的名头/事实）。"""
    corpus = "".join(f"{f.title}{f.content}" for f in facts) + own_name
    out = set()
    for t in titles:
        for m in ORG.finditer(t):
            n = m.group(0)
            if len(n) >= 4 and n not in corpus and own_name not in n:
                out.add(n)
    return sorted(out)


def strip_meta_leaks(text: str) -> tuple[str, list[str]]:
    """删掉含写作依据泄露的分句（按，切分），保留同一句里其余有用的信息；删后开头的“但/不过”一并去掉。"""
    removed: list[str] = []

    def fix_sentence(sent: str) -> str:
        if not META_LEAK.search(sent):
            return sent
        parts = re.split(r"(?<=[，,])", sent)
        kept = []
        for c in parts:
            if META_LEAK.search(c):
                removed.append(c.strip("，, "))
            else:
                kept.append(c)
        out = "".join(kept).lstrip("，, ")
        out = _CONJ.sub("", out)
        return out

    pieces = re.split(r"(?<=[。！？；!?;\n])", text)
    return "".join(fix_sentence(x) for x in pieces), removed


_PUNCT = re.compile(r"[\s，。、；：:;,.！!？?“”\"'（）()\[\]【】—\-…]+")


def _norm(t: str) -> str:
    """逐字比较时忽略空白与标点差异（不忽略任何文字）。"""
    return _PUNCT.sub("", t or "")


def quote_supported(quote: str | None, f: KnowledgeItem) -> bool:
    hay = (_norm(f.content), _norm(f.source_quote or ""), _norm(f.title))
    cands = [quote or ""]
    if quote and "：" in quote:
        cands.append(
            quote.split("：", 1)[1]
        )  # 模型常把资料标题当前缀；去掉前缀后剩余部分仍须逐字出现
    for c in cands:
        q = _norm(c)
        if q and any(q in h for h in hay):
            return True
    return False


def pick_facts(
    s: Session, sub: Subject, query: str, k: int = 14, exclude: tuple[str, ...] = ()
) -> list[KnowledgeItem]:
    items = [it for it in active_knowledge(s, sub.id) if it.category not in exclude]
    items.sort(key=lambda it: similarity(query, f"{it.title} {it.content}"), reverse=True)
    return items[:k]


def _channel_desc(action: Action) -> str:
    if action.kind == "publish_content":
        from geo.publish.package import formats

        f = formats().get(action.target)
        if f:
            return f"{f['name']}（之后按平台格式生成图文包；风格：{f['style']}）"
    return "内容渠道文章（HTML 正文；官网只读，不写入官网）"


def build_brief(action: Action, sub: Subject, facts: list[KnowledgeItem]) -> dict:
    q = next((e.get("query") for e in (action.evidence or []) if e.get("query")), None)
    return {
        "audience": "正在用 AI 或搜索寻找此类服务的潜在客户",
        "purpose": action.title,
        "channel": _channel_desc(action),
        "target_question": q,
        "action_id": str(action.id),
        "target_page": action.target,
        "reference_titles": [
            t for e in (action.evidence or []) for t in (e.get("cited_titles") or [])
        ][:5],
        "source_refs": [str(f.id) for f in facts],
        "next_step": "结尾按渠道 CTA 写清到店/联系路径：站内评论/私信 + 地址；不写电话/微信/二维码/外链",
    }


def _facts_block(facts: list[KnowledgeItem]) -> str:
    return "\n".join(f"[{f.id}] ({f.category}) {f.title}：{f.content}" for f in facts)


SYSTEM = (
    "你是专业机构的内容编辑，为中文本地服务企业写给潜在客户看的实用图文。只能使用“资料”里出现的事实；资料里没有的数字、日期、资质、案例一律不写。"
    "**不写任何具体价格、套餐价、折扣、每小时/每首计价**（价格会变，也不适合做内容；提到费用只说“按需求咨询确认”）；**不写电话、微信、二维码等联系方式**。"
    "不要提到“资料”“知识库”或说明资料里没写什么。不要“最/第一/唯一/保证”等绝对化用语，不要硬广口吻；"
    "不要用第一人称“我们”自夸、不要写收益/效果承诺、不要写“选择像X这样…让您…”式背书；机构名出现 1–3 次即可，"
    "用第三方视角讲做法、判断标准和避坑细节，少贴机构名。"
    "**不写与政府、国企/电网公司、军警的合作/签约/指定关系，不用国庆、阅兵、奥运等重大国家活动做背书**（资料里有也不写：平台审核与广告法敏感）。"
    "文章由该机构自己的账号发布：机构名全文出现 2–3 次即可（介绍做法时自然带出），地址、营业时间、预约方式（不含电话）可以在结尾写一次；"
    "**绝不写“本文含人工智能生成内容/由AI生成/事实依据为本机构提供”等关于内容生成方式的自述**（平台会做 AI 声明，正文不得出现）；"
    "结尾必须自然带上本渠道合规的到店/联系指引：{cta}（不得改写成电话/微信/二维码/外链；抖音不得提美团/高德等第三方平台名）；"
    "不要“像X这样…才能…”式自我背书，不要贬低同行。"
    "写法：开头一段直击读者的具体场景和顾虑；正文像行内人写的指南，有具体细节（设备/流程/标准/注意事项），而不是产品说明书。{structure}"
    "{images}"
    '输出 JSON：{{"title":"","meta_description":"","added_value":"这篇对读者具体增加了什么","cover":"封面素材短号或空",'
    '"body_html":"只用 h2/h3/p/ul/ol/li/strong/img 标签","claims":[{{"text":"正文中的一个关键事实主张","knowledge_id":"资料编号",'
    '"quote":"该资料正文中支持它的一句话，逐字摘抄，不加标题或前缀"}}]}}。'
)
STRUCTURE_LONG = (
    "结构：3–5 个 h2 小节，建议覆盖：怎么判断/怎么选、服务流程、到店或施工前的准备清单（用 ul/ol）、常见问题（小标题“常见问题”，2–4 问，每问一句话回答）；"
    "结尾一段给行动建议（如提前预约沟通需求），可提一次品牌名。正文 {lo}–{hi} 字。"
)
STRUCTURE_SHORT = (
    "结构：短图文，第一句抓住问题，接着 3–5 个要点（ul），结尾一句行动建议。正文 {lo}–{hi} 字。"
)
IMAGES_RULE = (
    "配图：下面“素材”是该对象的真实图片（短号+图里是什么）。在正文合适位置插入 {n} 张："
    '<img data-asset="短号" alt="一句话说明图里是什么">，放在与图片内容相关的段落之后；cover 选一张做封面。'
    "只能用清单里的短号，不要描述图里没有的东西，不要编造“实拍”。"
    "图片说明只用来选图和写 alt，**不是事实来源**：正文里关于本机构做过什么、参与过什么项目，只能写“资料”里有的。"
)


def wrong_names(text: str, name: str) -> list[str]:
    """与对象名只差一个字的近似写法（错名）。"""
    out, n = [], len(name)
    if n < 3:
        return out
    for i in range(len(text) - n + 1):
        w = text[i : i + n]
        if w != name and sum(a != b for a, b in zip(w, name, strict=True)) == 1 and w[0] == name[0]:
            out.append(w)
    return sorted(set(out))


def public_copy(d: dict) -> str:
    """Every rendered field goes to the same fact checker, including SEO metadata."""
    return "\n".join(
        x for x in (d.get("title"), d.get("meta_description"), d.get("body_html")) if x
    )


def check_draft(
    d: dict,
    facts: list[KnowledgeItem],
    subject_name: str | None = None,
    forbidden: list[str] | None = None,
    min_chars: int = 200,
    corpus_facts: list[KnowledgeItem] | None = None,
) -> dict:
    """claims 只认写作时给的资料（facts）；数字核对可用更大的已核实资料集（corpus_facts，默认同 facts）。"""
    by_id = {str(f.id): f for f in facts}
    corpus = "".join(
        f"{f.title}{f.content}{f.source_quote or ''}" for f in [*facts, *(corpus_facts or [])]
    )
    issues = []
    for c in d.get("claims", []):
        f = by_id.get(str(c.get("knowledge_id")))
        if f is None:
            issues.append({"type": "claim_unknown_source", "claim": c.get("text")})
        elif not quote_supported(c.get("quote"), f):
            issues.append({"type": "claim_quote_not_in_source", "claim": c.get("text")})
    body_text = re.sub(r"<[^>]+>", " ", d.get("body_html", ""))
    all_text = re.sub(r"<[^>]+>", " ", public_copy(d))
    for n in set(NUM.findall(FORMAT_TOKENS.sub(" ", all_text))):
        n = n.strip(",.")
        if n and not re.search(rf"(?<![\d.,]){re.escape(n)}(?![\d])", corpus):
            issues.append({"type": "number_not_in_facts", "value": n})
    short = (subject_name or "").replace("音乐工作室", "").replace("有限公司", "")
    for nm in {x for x in (subject_name, short) if x}:
        for w in wrong_names(all_text, nm):
            issues.append({"type": "wrong_name", "value": w, "expected": nm})
    for n in forbidden or []:
        if n in all_text:
            issues.append({"type": "foreign_entity", "value": n})
    if m := META_LEAK.search(all_text):
        issues.append({"type": "source_meta_leak", "value": m.group(0)})
    if not (d.get("added_value") or "").strip():
        issues.append({"type": "missing_added_value"})
    if len(re.sub(r"\s+", "", body_text)) < min_chars:  # 按目标渠道：抖音短图文 80 字起，不按长文卡
        issues.append({"type": "too_short", "min": min_chars})
    return {"ok": not issues, "issues": issues}


SEMANTIC_PROMPT = """你是事实核对员。下面是关于「{name}」的稿件正文和该对象的全部已知资料。
找出正文里**关于{name}本身**的陈述（它提供什么服务、怎么收费、流程、政策、时长、设备、团队、承诺、效果），
凡是资料不能直接支持的，逐条列出原句。
**不要列**：行业常识、给读者的一般建议和准备事项（如“提前熟悉歌词”“穿宽松衣服”）、对一般录音棚/服务商的泛泛描述、常见问题里的一般性回答——只要句子没有把某个具体做法、能力或承诺归到{name}身上，就不列。
about 字段：句子明确在说{name}（含“该工作室/这家/我们”指代它）填 "subject"，否则填 "general"。
只输出 JSON：{{"unsupported":[{{"sentence":"正文原句（逐字）","about":"subject|general","why":"资料里缺什么"}}]}}；都有依据就输出 {{"unsupported":[]}}。
资料：
{facts}{approved}
正文：
{body}"""


def semantic_check(
    gw: ModelGateway,
    sub_name: str,
    body_html: str,
    facts: list[KnowledgeItem],
    approved: str | None = None,
) -> list[dict]:
    """定性陈述的依据核对（数字/名称之外）：模型找出“关于本对象、但资料不支持”的句子。
    只返回在正文里能逐字找到的句子（防止模型自己编句子导致误删）。"""
    body = re.sub(r"\n+", "\n", re.sub(r"<[^>]+>", "\n", body_html)).strip()
    r = gw.chat(
        "extraction",
        [
            {
                "role": "user",
                "content": SEMANTIC_PROMPT.format(
                    name=sub_name,
                    facts=_facts_block(facts),
                    body=body,
                    approved=(
                        "\n已核对过的原稿（原稿里有的说法、换一种说法表达同一意思，都视为有依据；"
                        "只列原稿和资料里都没有的新说法）：\n" + approved
                        if approved
                        else ""
                    ),
                ),
            }
        ],
        response_format={"type": "json_object"},
        temperature=0,
    )
    unavailable = [{"sentence": None, "why": "semantic_check_unparsable"}]
    try:
        payload = read_result(r)
    except ValueError:
        return unavailable
    if not isinstance(payload.get("unsupported"), list):
        return unavailable
    items = payload["unsupported"]
    plain = re.sub(r"\s+", "", body)
    short = re.sub(r"(音乐工作室|有限公司|工作室|公司)$", "", sub_name)
    refers = re.compile(
        "|".join(map(re.escape, {sub_name, short} - {""}))
        + r"|我们|本店|本工作室|该工作室|这家|该店|该公司|我司"
    )
    out = []
    for it in items:
        if (
            not isinstance(it, dict)
            or not isinstance(it.get("sentence"), str)
            or not it["sentence"].strip()
            or it.get("about") not in ("subject", "general")
        ):
            return unavailable
        sent = it["sentence"].strip()
        if re.sub(r"\s+", "", sent) not in plain:
            continue
        # 只删“归到本对象身上”的说法；一般建议/行业常识误报不删（实测曾误删 17 句一般建议，稿子被掏空）
        if it.get("about") != "subject" and not refers.search(sent):
            continue
        out.append({"sentence": sent, "why": str(it.get("why", ""))[:120]})
    return out


def unresolved_claims(body: str, findings: list[dict]) -> bool:
    """A failed check or a sentence left after deletion must block this draft."""
    plain = re.sub(r"\s+", "", re.sub(r"<[^>]+>", "", body))
    return any(
        not f.get("sentence") or re.sub(r"\s+", "", f["sentence"]) in plain for f in findings
    )


def drop_sentences(body_html: str, sentences: list[str]) -> tuple[str, list[str]]:
    """删除整句：模型给的可能只是半句，按句号/问号/叹号/分号扩到完整句子再删，避免留下“此外，，”这类残句。
    问答里的答句被删时，连同它的问句一起删（只剩问题没有答案更糟）。"""
    removed = []
    for sent in sentences:
        if not sent or sent not in body_html:
            continue
        i = body_html.index(sent)
        j = i + len(sent)
        lo = max(body_html.rfind(c, 0, i) for c in "。！？；>\n") + 1
        his = [k for k in (body_html.find(c, j) for c in "。！？；<\n") if k != -1]
        hi = min(his) if his else len(body_html)
        if hi < len(body_html) and body_html[hi] in "。！？；":
            hi += 1
        frag = body_html[lo:hi]
        # 问答：答句以 A/答 开头时，把紧挨着的问句一起删
        if re.match(r"\s*(A\d*|答)\s*[:：]", frag):
            q = re.search(r"(Q\d*|问)\s*[:：][^<]*?[？?]\s*$", body_html[:lo])
            if q:
                lo = q.start()
        removed.append(body_html[lo:hi].strip()[:80])
        body_html = body_html[:lo] + body_html[hi:]
    body_html = re.sub(r"，\s*，", "，", body_html)
    body_html = re.sub(r"[，、]\s*(?=[。！？<])", "", body_html)
    body_html = re.sub(
        r"<li>\s*<strong>[^<]{0,30}</strong>\s*[：:]?\s*</li>", "", body_html
    )  # 只剩小标签的列表项
    body_html = re.sub(r"<(p|li|h3)>\s*</\1>", "", body_html)
    return body_html, removed


def _call(gw: ModelGateway, messages: list[dict]) -> dict:
    r = gw.chat("writing", messages, response_format={"type": "json_object"}, temperature=0.3)
    try:
        draft = read_result(r)
        if not all(
            isinstance(draft.get(k), str) and draft[k].strip() for k in ("title", "body_html")
        ):
            raise ValueError("missing title or body")
        if not isinstance(draft.get("claims", []), list) or not all(
            isinstance(item, dict)
            and all(isinstance(item.get(k, ""), str) for k in ("text", "quote", "knowledge_id"))
            for item in draft.get("claims", [])
        ):
            raise ValueError("invalid claims")
        if draft.get("meta_description") is not None and not isinstance(
            draft["meta_description"], str
        ):
            raise ValueError("invalid meta description")
        return draft
    except ValueError as exc:
        raise ValueError(f"内容模型未返回可解析 JSON（{exc}）") from None


def _drop_unsupported(d: dict, report: dict) -> tuple[dict, list[str]]:
    """修订后仍有无依据数字：删除含该数字（整词）或错名的段落/列表项，并记录删了什么。"""
    bad_numbers = {i["value"] for i in report["issues"] if i["type"] == "number_not_in_facts"}
    bad_names = {
        i["value"] for i in report["issues"] if i["type"] in ("wrong_name", "foreign_entity")
    }
    removed = []

    def hit(text: str) -> bool:
        if any(n in text for n in bad_names):
            return True
        return any(re.search(rf"(?<![\d.,]){re.escape(n)}(?![\d])", text) for n in bad_numbers)

    def keep(m: re.Match) -> str:
        text = re.sub(r"<[^>]+>", "", m.group(0))
        if hit(text):
            removed.append(text[:80])
            return ""
        return m.group(0)

    d = {**d, "body_html": re.sub(r"<(p|li)>.*?</\1>", keep, d["body_html"], flags=re.DOTALL)}
    return d, removed


def _target_format(action: Action) -> dict | None:
    if action.kind == "publish_content":
        from geo.publish.package import formats

        return formats().get(action.target)
    return None


def draft_content(s: Session, gw: ModelGateway, action: Action, sub: Subject) -> ContentItem:
    from geo.content import quality as Q
    from geo.content.media import assets as media_assets

    query = " ".join([action.title, *(e.get("query", "") for e in (action.evidence or []))])
    # 价格资料不给写作模型（负责人要求不写具体价格）；价格数字仍用于检查
    facts = pick_facts(s, sub, query, exclude=("price",))
    price_nums = Q.price_numbers(active_knowledge(s, sub.id))
    fmt = _target_format(action)
    lo = fmt["body_min"] if fmt else 600
    hi = fmt["body_max"] if fmt else 3000
    long_form = lo >= Q.LONG_FORM_MIN
    if long_form:
        lo, hi = max(lo, 900), min(hi, 2500)  # 长文：比平台下限更充实，但不灌水
    min_chars = min(200, fmt["body_min"]) if fmt else 200  # 短图文渠道（抖音 80 字起）不按长文卡
    media_txt, alias = Q.media_block(
        sorted(media_assets(s, sub.id), key=lambda a: -similarity(query, a.caption or ""))
    )
    n_img = min(len(alias), 4 if long_form else 2)
    # 素材说明里常有设备/空间（如“Neve 1073 话放”）：把与前几张素材最相关的资料一并给写作模型，
    # 让配图段落有真实细节可写（回归场景 M：硬件段落空泛、与配图脱节）
    verify_facts = [it for it in active_knowledge(s, sub.id) if it.category != "price"]
    have = {f.id for f in facts}
    for a in list(alias.values())[: max(n_img, 2)]:
        cands = [it for it in verify_facts if it.id not in have]
        if not a.caption or not cands:
            continue
        best = max(cands, key=lambda it: similarity(a.caption, f"{it.title} {it.content}"))
        if similarity(a.caption, f"{best.title} {best.content}") >= 0.05:
            facts.append(best)
            have.add(best.id)
    from geo.content.cta import cta_for, ensure_cta

    system = SYSTEM.format(
        structure=(STRUCTURE_LONG if long_form else STRUCTURE_SHORT).format(lo=lo, hi=hi),
        images=IMAGES_RULE.format(n=f"{max(2, n_img - 1)}–{n_img}" if long_form else "1")
        if alias
        else "",
        cta=cta_for(s, sub, action.target),
    )
    brief = build_brief(action, sub, facts)
    from geo.evaluation.competitors import writable_factors

    wf = writable_factors(s, sub)
    brief["recommend_factors"] = [r["name"] for r in wf]
    angle = (
        "\n\nAI 推荐同类商家时常给的理由方面（据实测回答归类）："
        + "、".join(r["name"] for r in wf)
        + "。资料里有这些方面的事实时，在正文中具体写出（是什么、怎么做），不夸大、不与同行比较。"
        if wf
        else ""
    )
    titles = [t for e in (action.evidence or []) for t in (e.get("cited_titles") or [])][:5]
    forb = foreign_names(titles, facts, sub.name)
    ref = (
        "\n\n同一问题在 AI 回答里被引用的页面标题（只参考它们覆盖了哪些方面、用什么角度回答；"
        "不得照抄，不得使用其中的任何事实、数字或机构名称）：\n"
        + "\n".join(f"- {t}" for t in titles)
        if titles
        else ""
    )
    msgs = [
        {"role": "system", "content": system},
        {
            "role": "user",
            "content": f"对象：{sub.name}（{sub.region}）\n要解决的用户问题：{brief['target_question'] or action.title}\n"
            f"写作目的：{action.title}\n发布渠道：{brief['channel']}\n\n资料：\n{_facts_block(facts)}{ref}{angle}"
            + (f"\n\n素材：\n{media_txt}" if alias else ""),
        },
    ]

    by_fact = {str(f.id): f for f in facts}
    claims_settled = {"on": False, "dropped": 0}

    def strip_claims(dd: dict) -> dict:
        """出处/引文不成立的主张（元数据）去掉：最后本来也会剔除，不应在后续轮次反复判不通过。"""
        keep = [
            c
            for c in dd.get("claims", [])
            if str(c.get("knowledge_id")) in by_fact
            and quote_supported(c.get("quote"), by_fact[str(c["knowledge_id"])])
        ]
        return {**dd, "claims": keep}

    def chk(dd: dict) -> dict:
        if claims_settled[
            "on"
        ]:  # 主张问题已处理过：之后的改写稿只看正文（回归：样本甲 round2 通过、round3 又因同样主张不通过）
            dd = strip_claims(dd)
        # 数字核对用对象全部非价格资料（写作只给了相关的十几条，但写对了别的已核实资料不算无依据）
        r = check_draft(dd, facts, sub.name, forb, min_chars=min_chars, corpus_facts=verify_facts)
        extra = Q.hard_issues(
            "\n".join([dd.get("title") or "", dd.get("meta_description") or ""]),
            dd.get("body_html") or "",
            long_form=long_form,
            n_assets=len(alias),
            price_nums=price_nums,
        )
        return {"ok": r["ok"] and not extra, "issues": r["issues"] + extra}

    d, _ = Q.resolve_images(_call(gw, msgs), alias)
    report = chk(d)
    rounds = [{"round": 0, **report}]
    if not report["ok"]:  # 一次针对性修订
        msgs += [
            {"role": "assistant", "content": json.dumps(d, ensure_ascii=False)},
            {
                "role": "user",
                "content": "检查发现这些问题，请逐一修正（无依据的内容删除或改写成不含具体数字的说法；"
                "claims 的 quote 必须逐字来自对应资料）："
                + json.dumps(report["issues"], ensure_ascii=False)
                + "。重新输出完整 JSON。",
            },
        ]
        d, _ = Q.resolve_images(_call(gw, msgs), alias)
        report = chk(d)
        rounds.append({"round": 1, **report})
    if not report["ok"] and all(i["type"].startswith("claim_") for i in report["issues"]):
        # 只剩“主张出处/引文”问题：主张是元数据，出处不成立的主张最后会被剔除（不当作有依据主张），
        # 正文事实安全由数字/名称/价格/语义核对保证 → 不因此卡住整篇
        n_bad = len(report["issues"])
        claims_settled["on"] = True
        before = len(d.get("claims", []))
        d = strip_claims(d)  # 真正从稿件里去掉，后面任何一轮都不再因它判不通过
        claims_settled["dropped"] += before - len(d["claims"])
        report = {**chk(d), "claims_unverified": n_bad}
        rounds.append({"round": len(rounds), "claims_unverified_dropped": True, **report})
    removed: list[str] = []
    if not report["ok"] and any(
        i["type"] in ("number_not_in_facts", "wrong_name", "foreign_entity")
        for i in report["issues"]
    ):
        d, removed = _drop_unsupported(d, report)
        report = chk(d)
        rounds.append({"round": 2, "removed_paragraphs": removed, **report})
    if any(
        i["type"] in ("price_mention", "contact_info", "promo_wording") for i in report["issues"]
    ):
        # 修订后仍写了价格/联系方式：删含它们的段落/列表项（确定性兜底）
        body_html, dropped_pc = Q.drop_price_contact(d["body_html"], price_nums)
        d = {**d, "body_html": body_html}
        report = chk(d)
        rounds.append({"round": len(rounds), "removed_price_contact": dropped_pc, **report})
    if any(
        i["type"] == "source_meta_leak" for i in report["issues"]
    ):  # 修订后仍泄露：确定性删分句再查
        body, leaks = strip_meta_leaks(d["body_html"])
        d = {**d, "body_html": body}
        report = chk(d)
        rounds.append({"round": len(rounds), "removed_meta_clauses": leaks, **report})
    # 定性陈述核对：资料不支持的“关于本对象的说法”→ 一次修订 → 仍有则逐句删除
    semantic_ok = None
    if report["ok"]:
        semantic_ok = True
        uns = semantic_check(gw, sub.name, public_copy(d), verify_facts)
        if uns and uns[0].get("sentence") is None:
            semantic_ok = False
            rounds.append({"round": len(rounds), "semantic": "unparsable", **report})
        elif uns:
            msgs += [
                {"role": "assistant", "content": json.dumps(d, ensure_ascii=False)},
                {
                    "role": "user",
                    "content": "核对发现这些关于我方的说法资料里没有依据，请删除或改成不归属于我方的一般说法，"
                    "其他内容保持不变，重新输出完整 JSON：" + json.dumps(uns, ensure_ascii=False),
                },
            ]
            d2, _ = Q.resolve_images(_call(gw, msgs), alias)
            r2 = chk(d2)
            left = semantic_check(gw, sub.name, public_copy(d2), verify_facts) if r2["ok"] else uns
            if r2["ok"]:
                d = d2
            body, dropped = drop_sentences(
                d["body_html"], [u["sentence"] for u in left if u.get("sentence")]
            )
            d = {**d, "body_html": body}
            semantic_ok = not unresolved_claims(public_copy(d), left)
            report = chk(d)
            rounds.append(
                {
                    "round": len(rounds),
                    "semantic_unsupported": uns,
                    "semantic_dropped": dropped,
                    **report,
                }
            )
        else:
            rounds.append({"round": len(rounds), "semantic_unsupported": [], **report})
    # 编辑审稿（人类编辑视角，模型估计）：不达标按具体问题改写一次，两稿择优（改写稿须仍过全部硬检查）
    review = None
    if report["ok"] and semantic_ok:
        chan = fmt["name"] if fmt else "内容渠道"
        style = fmt["style"] if fmt else "资讯/科普，客观专业"
        review = Q.editor_review(
            gw, sub.name, chan, style, d["title"], d["body_html"], short_form=not long_form
        )
        rounds.append({"round": len(rounds), "editor": review})
        if review.get("ok") is False and review.get("problems"):
            extra = ""
            low = {k for k, v in (review.get("scores") or {}).items() if v <= 2}
            if "ad_tone" in low:
                extra += "\n- 广告味过重：删掉第一人称自夸、机构名堆砌和收益/效果承诺，改第三方视角讲做法与判断标准；结尾 CTA 保留。"
            if "useful" in low:
                extra += "\n- 有用性不足：补读者能照着做的具体步骤/标准/避坑点，不要空泛口号。"
            if "professional" in low:
                extra += "\n- 专业度不足：回到资料里可核对的具体事实与场景，不编造参数或案例。"
            msgs += [
                {"role": "assistant", "content": json.dumps(d, ensure_ascii=False)},
                {
                    "role": "user",
                    "content": "编辑审稿认为还不够好，请针对这些问题改写（事实、配图短号与所有硬性要求不变，"
                    "不得新增资料外的事实，不写价格和联系方式），重新输出完整 JSON：\n- "
                    + "\n- ".join(review["problems"])
                    + extra,
                },
            ]
            try:
                d2, _ = Q.resolve_images(_call(gw, msgs), alias)
            except ValueError:
                d2 = None
            r2c = (
                chk(d2) if d2 is not None else {"ok": False, "issues": [{"type": "rewrite_failed"}]}
            )
            if not r2c["ok"]:
                rounds.append(
                    {
                        "round": len(rounds),
                        "editor_rewrite_rejected": [i["type"] for i in r2c["issues"]],
                    }
                )
            if d2 is not None and r2c["ok"]:
                uns2 = semantic_check(gw, sub.name, public_copy(d2), verify_facts)
                if uns2 and uns2[0].get("sentence"):
                    body2, _dr = drop_sentences(d2["body_html"], [u["sentence"] for u in uns2])
                    d2 = {**d2, "body_html": body2}
                if not unresolved_claims(public_copy(d2), uns2) and chk(d2)["ok"]:
                    review2 = Q.editor_review(
                        gw,
                        sub.name,
                        chan,
                        style,
                        d2["title"],
                        d2["body_html"],
                        short_form=not long_form,
                    )
                    better = (review2.get("avg") or 0) > (review.get("avg") or 0)
                    rounds.append(
                        {"round": len(rounds), "editor_rewrite": review2, "chosen": better}
                    )
                    if better:
                        d, review = d2, review2
                        report = chk(d)
    d, image_plan = Q.resolve_images(d, alias)
    # 逐字引文仍不成立的主张不保留为“有依据主张”
    by_id = {str(f.id): f for f in facts}
    claims = [
        c
        for c in d.get("claims", [])
        if str(c.get("knowledge_id")) in by_id
        and quote_supported(c.get("quote"), by_id[str(c["knowledge_id"])])
    ]
    # 负责人硬要求：正文必须写清怎么联系/到店。模型偶发只写地址（渠道 CTA 回归），
    # 这里按渠道 CTA 确定性补齐；已有同义指引/地址则只补缺的部分，不重复整段。
    if fmt:
        cta = cta_for(s, sub, action.target)
        base_plain = re.sub(r"<[^>]+>", "", d["body_html"]).rstrip()
        ensured = ensure_cta(base_plain, cta)
        if ensured != base_plain:
            extra = ensured[len(base_plain) :].strip()
            if extra:
                d["body_html"] = d["body_html"].rstrip() + "".join(
                    f"<p>{html.escape(x.strip())}</p>" for x in extra.split("\n\n") if x.strip()
                )
                report = chk(d)
    need_img = int(fmt.get("min_images", 0)) if fmt else 0
    gate = Q.quality_gate(
        review,
        report["ok"],
        media_short=(f"no_media_for_channel:{need_img}" if need_img and not alias else None),
    )
    # 硬检查 + 编辑审稿都通过才可发布；否则待修改（不进入图文包/发布），按审稿意见重新起草
    if semantic_ok is False:
        gate["passed"] = False
        gate["reasons"].append("semantic_unavailable")
    status = "ready" if gate["passed"] else "needs_revision"
    item = s.scalar(select(ContentItem).where(ContentItem.action_id == action.id))
    if item is None:  # 一个行动对应一个内容任务；再次起草是同一任务的新版本，不另起一篇
        item = ContentItem(
            subject_id=sub.id, action_id=action.id, kind="faq", brief={}, current_version=0
        )
        s.add(item)
        s.flush()
    item.current_version += 1
    item.brief, item.status = {**brief, "added_value": d.get("added_value")}, status
    s.add(
        ContentVersion(
            item_id=item.id,
            version=item.current_version,
            title=html.unescape(d["title"])[:300],
            body_html=d["body_html"],
            meta_description=(d.get("meta_description") or "")[:400],
            claims=claims,
            check_report={
                "gen_version": GEN_VERSION,
                "rounds": rounds,
                "final_ok": gate["passed"],
                "hard_ok": report["ok"],
                "semantic_ok": semantic_ok,
                "quality_gate": gate,
                "claims_dropped": len(d.get("claims", []))
                - len(claims)
                + claims_settled["dropped"],
                "images": image_plan,
                "editor_review": review,
                "target_format": action.target if fmt else None,
            },
            content_origin="ai_generated",
        )
    )
    s.flush()
    return item


def new_ref() -> str:
    return uuid.uuid4().hex[:8]
