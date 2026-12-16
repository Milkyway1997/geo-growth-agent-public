"""平台就绪图文包：把已通过事实检查的稿件，按平台格式改写，并重新检查。
改写只能重组表述，不得新增事实/数字/联系方式；检查不通过就返回问题，不放行（由人处理或重试）。"""

from __future__ import annotations

import json
import os
import re
import uuid
from pathlib import Path

import yaml
from sqlalchemy import select
from sqlalchemy.orm import Session

from geo.content.generate import check_draft
from geo.model_gateway.gateway import ModelGateway
from geo.model_gateway.structured import read_result
from geo.storage.models import Action, ContentVersion, KnowledgeItem, Subject

_CFG = Path(__file__).resolve().parents[3] / "config" / "publish_formats.yaml"
PACK_VERSION = "package-v9"  # Check headlines and tags along with the final body.


PROMPT = """把下面这篇已核对的稿件改写成「{name}」的图文。
平台风格：{style}
硬性要求：
1. 标题不超过 {title_max} 字；正文 {body_min}–{body_max} 字（不含标签）。
2. 只能重组、精简或扩写表述；不得新增任何稿件里没有的事实、数字、价格、案例、联系方式、资质；不得编造个人亲身经历。数字原样照抄（如 1.5–2 小时不能写成 5–2 小时）。
   不要提到“资料”“知识库”或说明资料里没写什么。
3. 不得放外链或二维码提示；不要夸大、不要“最/第一/保证”等绝对化用语；不写与政府/国企/电网公司的合作签约关系，不用国庆、奥运等国家活动做背书。
4. {tags_rule}
5. 保留对读者有用的增量信息（回答具体问题、给判断标准），不写具体价格（提到费用只说按需求咨询确认），不写电话/微信/二维码/外链。
   **不可写“本文含人工智能生成内容/由AI生成/事实依据为本机构提供”等关于内容生成方式的自述**（AI 声明由平台控件完成，正文绝不出现）。
6. 原稿里的 [图1]、[图2] 是配图位置标记：原样保留在相关段落之后（可删掉与平台篇幅不符的个别图位，不得新增编号）。
7. 保留/补上本渠道合规的到店或联系指引（CTA）：{cta}。不要改写成电话/微信/二维码/外链；抖音不得提第三方平台名。
原稿标题：{title}
原稿正文（HTML 已去标签）：
{body}
只输出 JSON：{{"title":"...","body":"...","tags":["..."]}}"""

# 序号不是事实：行首的“1.”“3、”“(2)”“### 4.”“**5.**”和 1️⃣ 这类键帽数字，数字检查前去掉
ORDINAL = re.compile(r"(?m)^[ \t>*#-]*(\*\*)?[(（]?\d{1,2}[.、)）](?!\d)|\d\ufe0f?\u20e3")


def strip_ordinals(text: str) -> str:
    return ORDINAL.sub(" ", text)


# 绝对化/承诺用语（广告法风险 + 平台低质信号）。只抓对商家/服务的最高级与结果承诺：
# “最好的录音棚”算，“最好提前预约”“找到最佳状态”不算；“保证满意”算，“保证了过程从容”不算。
ABS = re.compile(
    r"最(好|佳|优|专业|权威|便宜|划算|靠谱|正宗|强)的?(录音棚|工作室|服务|选择|品牌|公司|店|团队|机构|平台|方案|录音师|设备)"
    r"|唯一|100%|百分百|绝对|顶级|国家级|包过|包满意"
    r"|(行业|业内|全国|全网|全市|北京|本地|排名|销量)第一|第一(名|品牌|家)|No\.?1"
    r"|(承诺|保证)(您|你|客户|大家)?(一定|满意|效果|成功|通过|排名|收录|上榜|出片|好听)"
)


def to_plain(text: str) -> str:
    """平台图文是纯文本：模型偶尔输出 HTML，确定性转成纯文本（小标题单独成行、列表项加“· ”）。"""

    def _clean_md(t: str) -> str:
        t = re.sub(
            r"(?m)^\s*#{1,6}\s*", "", t
        )  # markdown 标题（纯文本输出时也必须清，2026-12-15 实测）
        t = re.sub(r"(?m)^\s*[*+-]\s+", "· ", t)  # markdown 无序列表 → · 列表
        t = re.sub(r"\*\*(.+?)\*\*", r"\1", t)  # 粗体标记不进平台正文
        t = re.sub(r"__(.+?)__", r"\1", t)
        return t

    if not re.search(r"</?(p|h\d|ul|ol|li|br|strong|b|em|div|span)\b", text or ""):
        return re.sub(r"\n{3,}", "\n\n", _clean_md(text or "")).strip()
    t = re.sub(r"(?i)<br\s*/?>", "\n", text)
    t = re.sub(r"(?i)<li[^>]*>", "\n· ", t)
    t = re.sub(r"(?i)</(p|h\d|li|div|ul|ol)>", "\n", t)
    t = re.sub(r"<[^>]+>", "", t)
    t = re.sub(r"[ \t]+\n", "\n", t)
    t = _clean_md(t)
    return re.sub(r"\n{3,}", "\n\n", t).strip()


def formats() -> dict:
    return yaml.safe_load(Path(os.environ.get("GEO_PUBLISH_FORMATS", _CFG)).read_text("utf-8"))[
        "formats"
    ]


def _package_copy(pkg: dict) -> str:
    return "\n".join([pkg.get("title", ""), pkg.get("body", ""), *(pkg.get("tags") or [])])


def validate_package(
    pkg: dict, spec: dict, facts: list[KnowledgeItem], subject_name: str
) -> list[dict]:
    issues = []
    t, body = (
        pkg.get("title", ""),
        re.sub(r"\[图\d+\]", " ", pkg.get("body", "")),
    )  # 配图标记不是正文数字
    copy_text = _package_copy(pkg)
    n = len(re.sub(r"\s+", "", body))
    if spec.get("locale") == "en":
        caption = re.sub(r"\[图\d+\]", "", pkg.get("body", "")).strip()
        n = len(caption)
        if not re.search("[A-Za-z]", caption.removesuffix(spec["cta"])) or re.search(
            r"[\u3400-\u9fff]", caption
        ):
            issues.append({"type": "english_caption_required"})
        if spec.get("ascii_only") and not caption.isascii():
            issues.append({"type": "ascii_only"})
        if re.search(
            r"(?:\bhttps?://|www\.|\b[\w-]+\.[a-z]{2,}\b|@|\+?\d[\d ()-]{7,}\d)",
            caption,
            re.IGNORECASE,
        ):
            issues.append({"type": "contact_info"})
        if re.search(
            r"[$€£¥]|\b(?:USD|EUR|GBP|discount|guaranteed|best|cheapest)\b", caption, re.IGNORECASE
        ):
            issues.append({"type": "promo_wording"})
        if "#" in caption or pkg.get("tags"):
            issues.append({"type": "tags_not_allowed"})
    if not t or len(t) > spec["title_max"]:
        issues.append({"type": "title_length", "value": len(t), "max": spec["title_max"]})
    if not spec["body_min"] <= n <= spec["body_max"]:
        issues.append(
            {"type": "body_length", "value": n, "range": [spec["body_min"], spec["body_max"]]}
        )
    if not spec.get("allow_links") and re.search(
        r"https?://|www\.|二维码", copy_text, re.IGNORECASE
    ):
        issues.append({"type": "link_not_allowed"})
    if m := [x.group(0) for x in ABS.finditer(copy_text)]:
        issues.append({"type": "absolute_claim", "value": sorted(set(m))})
    if spec.get("tags") and not pkg.get("tags"):
        issues.append({"type": "tags_missing"})
    from geo.content.quality import AI_SELF, CONTACT, PRICE

    if m := sorted({x.group(0) for x in PRICE.finditer(copy_text)}):
        issues.append({"type": "price_mention", "value": m[:6]})
    from geo.content.quality import PROMO

    if m := sorted({x.group(0) for x in PROMO.finditer(copy_text)}):
        issues.append({"type": "promo_wording", "value": m[:6]})
    if m := sorted({x.group(0) for x in CONTACT.finditer(copy_text)}):
        issues.append({"type": "contact_info", "value": m[:6]})
    if m := sorted({x.group(0) for x in AI_SELF.finditer(copy_text)}):
        issues.append({"type": "ai_self_statement", "value": m[:4]})
    from geo.content.quality import SENSITIVE

    if m := sorted({x.group(0) for x in SENSITIVE.finditer(copy_text)}):
        issues.append({"type": "sensitive_endorsement", "value": m[:6]})
    # 事实：数字必须在资料里；名称不得写错（复用起草检查，只取这两类）
    chk = check_draft(
        {
            "title": t,
            "meta_description": "\n".join(pkg.get("tags") or []),
            "body_html": strip_ordinals(body),
            "claims": [],
            "added_value": "x",
        },
        facts,
        subject_name,
    )
    issues += [
        i
        for i in chk["issues"]
        if i["type"] in ("number_not_in_facts", "wrong_name", "source_meta_leak")
    ]
    return issues


# 图文包问题分类：fact＝与资料不符/无依据，要改内容；format＝平台格式/图片，要改排版或补图；
# wording＝措辞/合规（绝对化、价格、联系方式、写作依据外露）
ISSUE_CATEGORY = {
    "number_not_in_facts": "fact",
    "wrong_name": "fact",
    "unsupported_claim": "fact",
    "foreign_entity": "fact",
    "title_length": "format",
    "body_length": "format",
    "tags_missing": "format",
    "link_not_allowed": "format",
    "images_missing": "format",
    "no_media_assets": "format",
    "model_output_not_json": "format",
    "absolute_claim": "wording",
    "price_mention": "wording",
    "contact_info": "wording",
    "ai_self_statement": "wording",
    "sensitive_endorsement": "wording",
    "source_meta_leak": "wording",
    "promo_wording": "wording",
    "quality_gate_failed": "quality",
    "semantic_unavailable": "quality",
    "content_not_ready": "quality",
}


def build_package(s: Session, gw: ModelGateway, ver: ContentVersion, channel_key: str) -> dict:
    spec = formats().get(channel_key)
    if spec is None:
        raise ValueError(f"no_format_for_channel:{channel_key}")
    from geo.storage.models import ContentItem

    item = s.get(ContentItem, ver.item_id)
    sub = s.get(Subject, item.subject_id)
    from geo.content.cta import cta_for, ensure_cta
    from geo.content.generate import (
        drop_sentences,
        semantic_check,
        strip_meta_leaks,
        unresolved_claims,
    )
    from geo.content.quality import gate_of, plan_archived_block
    from geo.subjects.service import active_knowledge

    cta = cta_for(s, sub, channel_key)

    # 核对用对象全部非价格资料（与起草核对同一口径：设备型号等真实资料不被误判无依据）
    facts = [it for it in active_knowledge(s, sub.id) if it.category != "price"]
    all_facts = facts
    if item.action_id:
        act = s.get(Action, item.action_id)
        if arch := plan_archived_block(act.status if act is not None else None):
            return {
                "ok": False,
                "channel": channel_key,
                "issues": [{"type": "plan_archived", "value": arch, "category": "quality"}],
                "rounds": [],
                "version": PACK_VERSION,
                "source_version": ver.version,
            }
    if item.status not in ("ready", "published"):
        # 内容不是可发布状态（待修改/草稿）：不出图文包（回归：needs_revision 的内容调接口仍得到 ok=true）
        # published 不再一刀切拦：同一篇内容可能还要出第二个渠道的包，或发布后更新版本再出包。
        # 是否真的可发仍由 gate 与 publish_block 判断（下面 gate 不过/旧稿无 gate 都会拒绝）。
        return {
            "ok": False,
            "channel": channel_key,
            "issues": [{"type": "content_not_ready", "value": item.status, "category": "quality"}],
            "rounds": [],
            "version": PACK_VERSION,
            "source_version": ver.version,
        }
    gate = gate_of(ver.check_report)
    if gate is None:
        # 旧版本没有经过编辑审稿：与 publish_block 的 quality_gate_missing 同口径，不能出包。
        return {
            "ok": False,
            "channel": channel_key,
            "issues": [
                {
                    "type": "quality_gate_failed",
                    "value": ["quality_gate_missing：旧版本没有经过编辑审稿，请重新起草"],
                    "category": "quality",
                }
            ],
            "rounds": [],
            "version": PACK_VERSION,
            "source_version": ver.version,
        }
    if gate.get("passed") is not True:
        # 原稿没过可发布门槛（硬检查/编辑审稿）：不生成图文包，先按审稿意见重新起草
        return {
            "ok": False,
            "channel": channel_key,
            "issues": [
                {"type": "quality_gate_failed", "value": gate["reasons"], "category": "quality"}
            ],
            "rounds": [],
            "version": PACK_VERSION,
            "source_version": ver.version,
        }

    # 配图：正文里的 <img data-asset> 换成 [图n] 标记交给改写；包里带图片清单（封面 + 正文图位）
    plan = list((ver.check_report or {}).get("images") or [])
    inline = [p for p in plan if p.get("slot") == "inline"]
    marks = {p["asset_id"]: i + 1 for i, p in enumerate(inline)}

    def img_mark(m: re.Match) -> str:
        n = marks.get(m.group(1))
        return f"\n[图{n}]\n" if n else ""

    src_html = re.sub(
        r"<img[^>]*data-asset=[\"']?([A-Za-z0-9-]+)[\"']?[^>]*>", img_mark, ver.body_html
    )
    body_text = re.sub(r"<[^>]+>", "\n", src_html)
    msgs = [
        {
            "role": "user",
            "content": PROMPT.format(
                name=spec["name"],
                style=spec["style"],
                title_max=spec["title_max"],
                body_min=spec["body_min"],
                body_max=spec["body_max"],
                title=ver.title,
                body=body_text,
                tags_rule="末尾给 3-5 个话题标签（tags）。"
                if spec.get("tags")
                else "不需要标签，tags 给空数组。",
                cta=cta,
            ),
        }
    ]
    pkg, issues, leaks, rounds = None, [{"type": "model_output_not_json"}], [], []
    for attempt in range(2):  # 一次生成 + 一次针对具体问题的修订
        r = gw.chat("writing", msgs, max_tokens=3000, temperature=0.4)
        try:
            cand = read_result(r)
        except ValueError:
            rounds.append({"round": attempt, "issues": [{"type": "model_output_not_json"}]})
            continue
        if (
            not isinstance(cand, dict)
            or not all(isinstance(cand.get(k), str) for k in ("title", "body"))
            or not isinstance(cand.get("tags", []), list)
            or not all(isinstance(tag, str) for tag in cand.get("tags", []))
        ):
            rounds.append({"round": attempt, "issues": [{"type": "invalid_package_fields"}]})
            continue
        cand["body"], lk = strip_meta_leaks(
            to_plain(cand.get("body") or "")
        )  # 纯文本 + 删依据泄露分句
        cand["body"] = ensure_cta(cand["body"], cta)
        iss = validate_package(cand, spec, facts, sub.name)
        if not iss:  # 改写也可能新增“关于我方”的说法：语义核对
            uns = semantic_check(gw, sub.name, _package_copy(cand), all_facts, approved=body_text)
            if uns and not uns[0].get("sentence"):
                iss = [{"type": "semantic_unavailable"}]
                rounds.append({"round": attempt, "issues": iss})
                pkg, issues, leaks = cand, iss, lk
                break
            if attempt == 1 and uns:  # 最后一轮：逐句删除
                cand["body"], dropped = drop_sentences(cand["body"], [u["sentence"] for u in uns])
                rounds.append({"round": attempt, "issues": [], "semantic_dropped": dropped})
                cand["body"] = ensure_cta(cand["body"], cta)
                iss = validate_package(cand, spec, facts, sub.name)
                if unresolved_claims(_package_copy(cand), uns):
                    iss.append({"type": "unsupported_claim"})
            elif uns and uns[0].get("sentence"):
                iss = [{"type": "unsupported_claim", "value": u["sentence"]} for u in uns]
        rounds.append({"round": attempt, "issues": iss})
        pkg, issues, leaks = cand, iss, lk
        if not iss:
            break
        msgs += [
            {"role": "assistant", "content": json.dumps(cand, ensure_ascii=False)},
            {
                "role": "user",
                "content": "检查发现这些问题，请逐一修正后重新输出完整 JSON（数字必须与原稿一致，"
                "无依据的数字删掉或改成不含数字的说法）：" + json.dumps(iss, ensure_ascii=False),
            },
        ]
    images, img_issues = _package_images(s, sub, plan, inline, pkg, spec)
    if pkg is not None and img_issues:
        issues = [*issues, *img_issues]
    issues = [{**i, "category": ISSUE_CATEGORY.get(i.get("type"), "format")} for i in issues]
    if pkg is None:
        return {
            "ok": False,
            "channel": channel_key,
            "issues": issues,
            "rounds": rounds,
            "version": PACK_VERSION,
        }
    body = ensure_cta((pkg.get("body") or "").rstrip(), cta)
    return {
        "ok": not issues,
        "channel": channel_key,
        "title": pkg.get("title"),
        "body": body,
        "caption": re.sub(r"\[图\d+\]", "", body).strip() if spec.get("locale") == "en" else None,
        "cta": cta,
        "tags": pkg.get("tags", []),
        "images": images,
        "issues": issues,
        "removed_meta_clauses": leaks,
        "rounds": rounds,
        "version": PACK_VERSION,
        "source_version": ver.version,
    }


def _package_images(s, sub, plan, inline, pkg, spec) -> tuple[list[dict], list[dict]]:
    """包里的图片：封面 + 正文中仍保留标记的图位，带本地文件路径（Agent 发布时上传）与说明。
    渠道要求有图（min_images）而没有素材/图位不足 → 记问题，发布守卫据此拦截（不发纯文字低质图文）。"""
    from geo.content.media import assets, file_of, similar_images
    from geo.storage.models import MediaAsset

    body = (pkg or {}).get("body") or ""
    out: list[dict] = []
    issues = []
    cover = next((p for p in plan if p.get("slot") == "cover"), None)
    kept = [p for i, p in enumerate(inline) if f"[图{i + 1}]" in body]
    if cover and cover["asset_id"] in {p["asset_id"] for p in kept}:
        cover = None  # 封面与正文配图是同一张（v3 旧稿）：不重复上传，平台默认取第一张图作封面
    for p in ([cover] if cover else []) + kept:
        try:
            a = s.get(MediaAsset, uuid.UUID(str(p["asset_id"])))
            if a is None or a.subject_id != sub.id or a.status != "active":
                raise FileNotFoundError
            file = str(file_of(a))
        except (FileNotFoundError, KeyError, ValueError):
            issues.append({"type": "image_unavailable", "value": "请重新选择当前对象的有效素材"})
            continue
        out.append(
            {
                "slot": p["slot"],
                "marker": None if p["slot"] == "cover" else f"[图{inline.index(p) + 1}]",
                "asset_id": p["asset_id"],
                "caption": p.get("caption") or a.caption,
                "file": file,
                "url": f"/api/media/{a.id}/file",
            }
        )
    # 近似配图去重（发布要求：两张图不能几乎一样）：保留封面，把重复的正文图位换成
    # 素材库里另一张不同场景的图；找不到替代才保留（但记问题，避免静默发重复图）。
    for i in range(len(out)):
        for j in range(i + 1, len(out)):
            if not similar_images(out[i]["file"], out[j]["file"]):
                continue
            idx = j if out[j]["slot"] == "inline" else (i if out[i]["slot"] == "inline" else j)
            used_ids = {p["asset_id"] for p in out}
            repl = None
            for a in assets(s, sub.id):
                if a.use == "logo" or str(a.id) in used_ids:
                    continue
                try:
                    p = file_of(a)
                except FileNotFoundError:
                    continue
                if any(k != idx and similar_images(p, out[k]["file"]) for k in range(len(out))):
                    continue
                repl = a
                break
            if repl is not None:
                out[idx] = {
                    **out[idx],
                    "asset_id": str(repl.id),
                    "caption": (out[idx].get("caption") or repl.caption or "")[:120],
                    "file": str(file_of(repl)),
                    "url": f"/api/media/{repl.id}/file",
                }
            else:
                issues.append(
                    {
                        "type": "images_similar",
                        "value": "素材库没有可替换的不同场景图片；请补充素材或删除重复图位",
                    }
                )
    need = int(spec.get("min_images", 0))
    if need and len(out) < need:
        if not assets(s, sub.id):
            issues.append(
                {"type": "no_media_assets", "value": "素材库没有真实图片：请上传或从官网收图"}
            )
        else:
            issues.append({"type": "images_missing", "value": len(out), "min": need})
    return out, issues


class PackageConflict(RuntimeError):
    """The source version or this channel package changed during generation."""


def save_package(s: Session, gw, item, channel_key: str) -> dict:
    """为内容最新版本生成并检查指定渠道的图文包（不发布），保存到 brief.packages（登记发布时按它回读核对）。"""

    from geo.storage.models import ContentVersion

    ver = s.scalar(
        select(ContentVersion)
        .where(ContentVersion.item_id == item.id)
        .order_by(ContentVersion.version.desc())
    )
    if ver is None or ver.version != item.current_version:
        raise PackageConflict("稿件已变更或缺少有效版本，请刷新后重试")
    revision = ver.version
    old = ((item.brief or {}).get("packages") or {}).get(channel_key)
    pkg = build_package(s, gw, ver, channel_key)
    s.refresh(item, with_for_update=True)
    if (
        item.current_version != revision
        or ((item.brief or {}).get("packages") or {}).get(channel_key) != old
    ):
        raise PackageConflict("稿件或渠道图文包已变更，请刷新后重试")
    packs = dict((item.brief or {}).get("packages") or {})
    packs[channel_key] = {**pkg, "content_version": ver.version}
    item.brief = {**(item.brief or {}), "packages": packs}
    return pkg
