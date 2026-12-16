"""内容质量（content-gen-v3，负责人 2026-12-11 要求：不写具体价格、图文并茂、更丰富专业、按平台风格）。

两层：
1. 硬规则（确定性）：具体价格、联系方式、结构（长文要有小标题/清单/常见问题）、配图（有素材就必须用：封面 + 正文配图）。
2. 编辑审稿（模型，人类编辑视角）：像不像专业机构写给客户的实用内容、对读者有没有用、结构、平台风格、图文是否匹配；
   不达标给出具体问题，改写一次，两稿择优。评分是模型估计，不是人工审核结论。
"""

from __future__ import annotations

import re

from geo.model_gateway.gateway import ModelGateway
from geo.model_gateway.structured import read_result

# 具体价格：带货币单位的数字、价格类词 + 数字、“/小时”“/首”这类计价。只写“费用按需求咨询确认”不算。
PRICE = re.compile(
    r"\d[\d,.]*\s*(元|块钱|万元|rmb|RMB)|[¥￥]\s*\d"
    r"|(起步价|特惠价?|优惠价|会员价|原价|折后价?|单价|套餐价|定价)[：:\s]*\d"
    r"|(价格|收费|费用|花费)[：:\s]*(为|是|约|大概|在|仅)?\s*\d"
    r"|\d[\d,.]*\s*/\s*(小时|首|次|人|位|套|平米|㎡)"
)
CONTACT = re.compile(
    r"(?<!\d)1[3-9]\d{9}(?!\d)|(?<!\d)0\d{2,3}[- ]?\d{7,8}(?!\d)|微信号|加微信|vx[:：]|wx[:：]|二维码|"
    r"联系电话|致电|拨打",
    re.IGNORECASE,
)
# 负责人 2026-12-15：正文绝不写“本文含人工智能生成内容/由AI生成/事实依据为本机构提供”等 AI 自述；
# AI 声明只走平台声明控件（抖音“内容由AI生成”、百家号“采用AI生成内容”）。只拦自述，不拦业务主题里的“AI 伴奏”等。
AI_SELF = re.compile(
    r"(本文|本内容|本篇文章|本稿|本图文|此内容|以上内容)[^。！？\n]{0,24}(人工智能|AI)[^。！？\n]{0,12}"
    r"(生成|合成|撰写|创作|辅助)"
    r"|(本文|本内容|本图文|本稿)[^。！？\n]{0,16}事实依据"
    r"|(由|经|使用)\s*(AI|人工智能)[^。！？\n]{0,10}(生成|撰写|创作|合成)"
    r"|(人工智能|AI)\s*生成\s*内容|事实依据为本机构提供",
    re.IGNORECASE,
)
# 敏感背书/关系表述（2026-12-11 负责人要求内容严格把控，避免平台判违规封号）：与政府、国企/电网、军警的合作/签约/指定关系，
# 重大国家活动保障（国庆、阅兵、两会、奥运/冬奥）用作宣传背书。资料里是真的也不写进对外发布的内容：
# 平台审核与《广告法》对“利用国家机关/国家活动名义”宣传敏感，且 AI 平台对这类问法常拒答。
SENSITIVE = re.compile(
    r"国网|国家电网|南方电网|电网公司|供电公司|政府|国企|央企|国资|部队|军队|军方|公安|武警"
    r"|国庆|阅兵|两会|奥运|冬奥|亚运|峰会保障|重大活动保障|政治"
    r"|签约(维护|抢修|服务)?(队伍|单位)|合作单位|指定(单位|服务商|供应商)|特供|入围(单位|名单)|中标单位"
)
# 促销用语（负责人：不写价格；回归场景 M：长文常见问题里“会员折扣/限时特惠”被编辑判广告嫌疑）：不带数字也算
PROMO = re.compile(
    r"限时(特惠|优惠|折扣|活动)?|特惠|打折|折扣|(?<!政策)优惠(?!政策)|会员(卡|价|折扣|充值|权益|专享|福利|制)"
    r"|返现|抢购|秒杀|充值送|买[一二三]送|免费送|新客(?!户)|新人(专享|福利|礼)|立减|赠送|满减"
    r"|免费(体验|试听|试用|试录|领取)|(粉丝|专属|会员)福利|首单"
    # 价格相关但不带数字的说法（回归场景 Q：“另行报价”“特定优惠”“会员权益”曾通过门槛）
    r"|(另行|单独|按需|具体|详细)报价|报价单|价格面议|面议|议价|询价"
)
LONG_FORM_MIN = 500  # 正文下限 ≥ 此值的渠道按长文要求结构与配图


def price_num_in(n: str, text: str) -> bool:
    """价格资料里的数字是否以“价格”的形态出现在正文：设备/产品型号里的数字不算——
    与字母紧连（U87、1073SPX、M149）或后面跟着型号字母（M 149 Tube）；“翻唱MV 1999”这种名称后接数字仍算价格。"""
    return bool(re.search(rf"(?<![A-Za-z\d]){re.escape(n)}(?!\d)(?!\s?[A-Za-z])", text))


def text_of(html: str) -> str:
    return re.sub(r"<[^>]+>", " ", html or "")


def price_numbers(facts) -> set[str]:
    """价格类资料里的数字（≥3 位）：即使不带“元”，正文出现也算写了价格（如“翻唱MV 1999”）。"""
    out: set[str] = set()
    for f in facts:
        if getattr(f, "category", None) == "price":
            out |= {n for n in re.findall(r"\d{3,}", f"{f.title} {f.content}")}
    return out


def hard_issues(
    title: str,
    body_html: str,
    *,
    long_form: bool,
    n_assets: int,
    price_nums: set[str] = frozenset(),
) -> list[dict]:
    """价格/联系方式/结构/配图。n_assets：可用的真实图片数（不含 logo）。"""
    t = text_of(body_html)
    out: list[dict] = []
    hits = {x.group(0) for x in PRICE.finditer(f"{title} {t}")}
    hits |= {n for n in price_nums if price_num_in(n, f"{title} {t}")}
    if m := sorted(hits):
        out.append({"type": "price_mention", "value": m[:6]})
    if m := sorted({x.group(0) for x in PROMO.finditer(f"{title} {t}")}):
        out.append({"type": "promo_wording", "value": m[:6]})
    if m := sorted({x.group(0) for x in CONTACT.finditer(t)}):
        out.append({"type": "contact_info", "value": m[:6]})
    if m := sorted({x.group(0) for x in AI_SELF.finditer(f"{title} {t}")}):
        out.append({"type": "ai_self_statement", "value": m[:4]})
    if m := sorted({x.group(0) for x in SENSITIVE.finditer(f"{title} {t}")}):
        out.append({"type": "sensitive_endorsement", "value": m[:6]})
    if long_form:
        h2 = len(re.findall(r"<h2[^>]*>", body_html or "", re.IGNORECASE))
        if h2 < 3:
            out.append({"type": "structure_thin", "value": f"小标题 {h2} 个（至少 3 个）"})
        if not re.search(r"<(ul|ol)[^>]*>", body_html or "", re.IGNORECASE):
            out.append({"type": "no_checklist", "value": "缺少清单（准备清单/选择标准/流程）"})
        if not re.search(r"常见问题|FAQ|问[:：]|Q[:：]", t, re.IGNORECASE):
            out.append({"type": "no_faq", "value": "缺少常见问题"})
    imgs = len(re.findall(r"<img[^>]+data-asset=", body_html or "", re.IGNORECASE))
    need = min(2, n_assets) if long_form else min(1, n_assets)
    if n_assets and imgs < need:
        out.append(
            {
                "type": "too_few_images",
                "value": f"正文配图 {imgs} 张（至少 {need} 张，素材库有 {n_assets} 张）",
            }
        )
    return out


def drop_price_contact(body_html: str, price_nums: set[str] = frozenset()) -> tuple[str, list[str]]:
    """修订后仍含价格/联系方式：删除含它们的段落/列表项（确定性兜底），返回删掉的文字。"""
    removed: list[str] = []

    def keep(m: re.Match) -> str:
        txt = re.sub(r"<[^>]+>", "", m.group(0))
        if (
            PRICE.search(txt)
            or CONTACT.search(txt)
            or AI_SELF.search(txt)
            or SENSITIVE.search(txt)
            or PROMO.search(txt)
            or any(price_num_in(n, txt) for n in price_nums)
        ):
            removed.append(txt[:80])
            return ""
        return m.group(0)

    return re.sub(r"<(p|li)>.*?</\1>", keep, body_html, flags=re.DOTALL), removed


# —— 配图：模型用素材短号（A1…）引用，系统换成真实素材 id；未知短号删除 ——
IMG_TAG = re.compile(r"<img[^>]*?data-asset=[\"']?([A-Za-z0-9-]+)[\"']?[^>]*>", re.IGNORECASE)


def media_block(assets) -> tuple[str, dict]:
    """给模型的素材清单与短号映射。logo 不作配图。"""
    alias, lines = {}, []
    for a in assets:
        if a.use == "logo":
            continue
        k = f"A{len(alias) + 1}"
        alias[k] = a
        lines.append(f"[{k}] ({a.use}) {a.caption or '（无说明）'}")
        if len(alias) >= 16:
            break
    return "\n".join(lines), alias


def resolve_images(d: dict, alias: dict) -> tuple[dict, list[dict]]:
    """把 body_html 里的 <img data-asset="A3" alt="..."> 换成真实素材；返回 (稿件, 图片计划)。"""
    plan: list[dict] = []
    used: set[str] = set()
    used_assets = []

    by_id = {str(a.id): a for a in alias.values()}
    from geo.content.media import similar_images

    def rep(m: re.Match) -> str:
        k = m.group(1)
        a = alias.get(k) or by_id.get(k)
        k = str(a.id) if a is not None else k
        if a is None or k in used:
            return ""
        # 同一场景/裁切的近似图只保留第一张，避免正文出现两张几乎一样的图。
        if any(similar_images(a, u) for u in used_assets):
            return ""
        used.add(k)
        used_assets.append(a)
        alt = re.search(r"alt=[\"']([^\"']*)[\"']", m.group(0))
        cap = (alt.group(1) if alt else "") or a.caption
        plan.append({"asset_id": str(a.id), "slot": "inline", "caption": cap[:120]})
        return f'<img data-asset="{a.id}" alt="{cap[:120]}">'

    body = IMG_TAG.sub(rep, d.get("body_html") or "")
    cover = alias.get(str(d.get("cover") or "")) or by_id.get(str(d.get("cover") or ""))
    if cover is not None and str(cover.id) in used:
        cover = None  # 封面不与正文配图重复（回归场景 M：4 张图里封面重复一张）
    if cover is None and alias:
        # 没选封面或与正文重复：优先未用过的空间/设备类大图，其次任一未用过的图；都用过了就不单设封面
        unused = [
            a
            for a in alias.values()
            if str(a.id) not in used and not any(similar_images(a, u) for u in used_assets)
        ]
        cover = next((a for a in unused if a.use in ("space", "equipment", "product")), None) or (
            unused[0] if unused else None
        )
    if cover is not None:
        plan.insert(0, {"asset_id": str(cover.id), "slot": "cover", "caption": cover.caption[:120]})
    return {**d, "body_html": body}, plan


EDITOR_PROMPT = """你是有十年经验的内容平台编辑，负责把关「{name}」将发在「{channel}」的一篇图文。
读者是正在找这类服务的普通客户。按人类编辑的眼光审：这篇像不像一个专业机构写给客户的实用内容，还是像 AI 拼凑的说明书/广告？

逐项打分（1–5，5 最好；按锚点打，不要都给 4）：
- professional 专业可信：有具体细节（设备/流程/标准），不空泛。1=空话套话 3=有些细节 5=像行内人写的
- useful 对读者有用：读完能做决定或照着准备。1=读完没收获 3=有点用 5=有清单/标准/步骤可直接用
- structure 结构：{structure_anchor}
- style 平台风格：{style}。1=完全不符 3=一般 5=很贴合
- images 图文：配图与所在段落内容匹配，封面合适。没有配图且素材库为空时给 3。1=乱配 5=贴切
- ad_tone 广告味（反向）：1=硬广/自夸 3=略有推销 5=客观克制
列出最多 5 条最影响质量的具体问题（指出哪一段、怎么改），不要泛泛而谈。
注意：这篇按要求**不写具体价格、电话/微信/二维码/外链**，也**只能用该机构已核实的资料**——不要建议补充价格、预算区间、电话，
也不要建议加入资料外的数字、型号、时长、案例（那等于让作者编造）；只就表达、结构、实用性、广告味、图文匹配提问题。
这篇由该机构自己的账号发布：机构名出现 2–3 次、结尾写地址与站内评论/私信/到店指引（或本渠道允许的搜索指引），属于正常信息，不算硬广，也不算联系方式；
正文不允许出现“本文含人工智能生成内容/由AI生成/事实依据为本机构提供”等 AI 自述（AI 声明由平台控件完成）；
只有夸大、自吹（“像我们这样才能…”）、贬低同行、反复催促下单才算广告味。配图都是该机构素材库里的真实照片，只评图与段落是否相关。
语病、残句、重复标点要指出。

标题：{title}
正文（[图:说明] 表示配图位置）：
{body}

只输出 JSON：{{"scores":{{"professional":1,"useful":1,"structure":1,"style":1,"images":1,"ad_tone":1}},"problems":["..."]}}"""

PASS_MIN = 3.5  # 平均分低于此值、或任一项 ≤2 → 改写一次
STRUCTURE_ANCHOR_LONG = (
    "开头直击场景，小标题清楚，有清单和常见问题。1=一大段 3=有小标题 5=层次清楚易扫读"
)
# 抖音/小红书等短图文（body_max<500）：不要用长文 FAQ/多级小标题标准去压结构分（2026-12-15 实测首轮常被 3.17–3.5 卡）。
STRUCTURE_ANCHOR_SHORT = "短图文：开头一句抓住问题，3–5 个要点分点列出，结尾有行动/到店指引；不要求 FAQ 或长清单。1=一大段没重点 3=有分点 5=短、清楚、可扫读"
EDITOR_FIELDS = {"professional", "useful", "structure", "style", "images", "ad_tone"}


def _valid_scores(scores) -> bool:
    return (
        isinstance(scores, dict)
        and scores.keys() == EDITOR_FIELDS
        and all(type(v) in (int, float) and 1 <= v <= 5 for v in scores.values())
    )


def quality_gate(review: dict | None, hard_ok: bool, media_short: str | None = None) -> dict:
    """可发布门槛（回归场景 M P0：编辑 3.0 分、两项 2 分的稿子仍 ready）：硬检查通过 且 编辑审稿通过
    （平均 ≥ PASS_MIN 且没有任何一项 ≤2）。审稿没有结果（解析失败）也不算通过——宁可待修改，不放低质稿出去。"""
    reasons = []
    if hard_ok is not True:
        reasons.append("hard_checks_failed")
    if media_short:  # 目标渠道要求配图而素材库没有真实图片（回归：示例 0 图仍 ready，到出包才被拦）
        reasons.append(media_short)
    if review is None:
        reasons.append("editor_not_run")
    elif not isinstance(review, dict) or type(review.get("ok")) is not bool:
        reasons.append("editor_unavailable")
    elif review.get("ok") is False:
        sc = review.get("scores") or {}
        low = (
            sorted(str(k) for k, v in sc.items() if type(v) in (int, float) and v <= 2)
            if isinstance(sc, dict)
            else []
        )
        reasons.append(
            f"editor_below_bar:avg={review.get('avg')}" + (f",low={'/'.join(low)}" if low else "")
        )
    return {"passed": not reasons, "reasons": reasons, "pass_min": PASS_MIN}


def gate_of(check_report: dict | None) -> dict | None:
    """已有版本的门槛：v3.1 起记在 check_report.quality_gate；v3 版本按当时的审稿结果补算；
    v3 以前没有编辑审稿环节的版本返回 None（不追溯）。"""
    cr = check_report or {}
    if not isinstance(cr, dict):
        return None
    if "quality_gate" in cr:
        gate = cr["quality_gate"]
        if not isinstance(gate, dict) or type(gate.get("passed")) is not bool:
            return quality_gate(None, False)
        if gate["passed"] and (
            cr.get("semantic_ok", True) is not True
            or cr.get("final_ok", True) is not True
            or cr.get("hard_ok", True) is not True
        ):
            return quality_gate(None, False)
        return gate
    if "editor_review" not in cr:
        return None
    return quality_gate(cr.get("editor_review"), cr.get("final_ok") is True)


def publish_block(status: str, check_report: dict | None) -> str | None:
    """所有发布入口共用的内容门槛（回归 P0：发布接口曾只看 status，可绕过图文包的门槛）。
    返回不能发布的原因；None＝内容层面可发（目标可写性、账号、声明另查）。"""
    if status not in ("ready", "published"):
        return f"content_not_ready:{status}"
    g = gate_of(check_report)
    if g is None:
        return "quality_gate_missing：旧版本没有经过编辑审稿，请重新起草"
    if g.get("passed") is not True:
        reasons = g.get("reasons")
        return "quality_gate_failed:" + (
            ",".join(map(str, reasons)) if isinstance(reasons, list) else "unknown"
        )
    return None


def plan_archived_block(action_status: str | None) -> str | None:
    """旧计划归档（P0-3）：superseded 行动下的内容不再允许出包/发布/登记；新计划要重新排期/起草。"""
    if action_status == "superseded":
        return "plan_archived：该内容属于已归档的旧计划，请在新计划下重新起草/发布"
    return None


def editor_review(
    gw: ModelGateway,
    name: str,
    channel: str,
    style: str,
    title: str,
    body_html: str,
    short_form: bool = False,
) -> dict:
    body = re.sub(r"<img[^>]*alt=[\"']([^\"']*)[\"'][^>]*>", r"[图:\1]", body_html or "")
    body = re.sub(r"<h2[^>]*>", "\n## ", body)
    body = re.sub(r"<li[^>]*>", "\n- ", body)
    body = re.sub(r"<[^>]+>", "\n", body)
    body = re.sub(r"\n{2,}", "\n", body).strip()
    r = gw.chat(
        "extraction",
        [
            {
                "role": "user",
                "content": EDITOR_PROMPT.format(
                    name=name,
                    channel=channel,
                    style=style,
                    title=title,
                    body=body[:6000],
                    structure_anchor=(
                        STRUCTURE_ANCHOR_SHORT if short_form else STRUCTURE_ANCHOR_LONG
                    ),
                ),
            }
        ],
        response_format={"type": "json_object"},
        temperature=0,
    )
    try:
        d = read_result(r)
    except ValueError:
        d = None
    if not (
        isinstance(d, dict)
        and _valid_scores(d.get("scores"))
        and isinstance(d.get("problems", []), list)
        and all(isinstance(p, str) for p in d.get("problems", []))
    ):
        return {"ok": None, "scores": {}, "problems": [], "error": "invalid_editor_rubric"}
    sc = d["scores"]
    mean = sum(sc.values()) / len(sc)
    avg = round(mean, 2)
    ok = mean >= PASS_MIN and min(sc.values()) > 2
    return {
        "ok": ok,
        "avg": avg,
        "scores": sc,
        "problems": [str(p) for p in (d.get("problems") or [])][:5],
    }
