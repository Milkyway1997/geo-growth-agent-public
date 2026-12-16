"""候选问题生成（6.3 第一、二步）：基于该对象已入库的业务知识，让模型按
“客户角色 × 使用场景 × 需求阶段 × 地区 × 服务/产品”产生候选。
约束：问题里不得出现知识库没有支撑的业务事实；品牌核验与非品牌发现分开标注意图。"""

from __future__ import annotations

import json
import re
import unicodedata

from geo.model_gateway.gateway import ModelGateway
from geo.queries.ranking import Candidate

PROMPT = """你是 GEO（生成式引擎优化）监测的问题设计师。请为下面这个推广对象设计 {n} 条“真实潜在客户会向 AI 助手提出的问题”。

对象名称：{name}
所在地区：{region}
官网：{website}
已知业务资料（只能据此理解业务，不得编造资料里没有的服务、价格、资质或案例）：
{knowledge}

要求：
1. 问题必须覆盖不同的客户角色、使用场景、需求阶段和细分服务，不能只替换品牌名；同义改写不算新问题。
2. 意图 intent 只能取：供应商发现、供应商比较、能力匹配、区域发现、区域比较、场景采购、服务组合、知识/信源、品牌核验。
3. 供应商类问题不要在问题里出现对象的品牌名（用来检验客户不提品牌时能否被推荐）；品牌核验类问题才包含品牌名。
4. 知识/信源类问题是客户选购时想了解的通用知识（如何比较、注意什么），也不出现品牌名。
5. 数量大致分布：供应商/场景类约 55%，知识/信源约 20%，品牌核验约 20%，其余自由。
6. factors 给 0~1 的估计：B=与实际业务匹配，I=客户行动意图强度，G=可见性/内容缺口（拿不准给 0.5），N=相对其他问题的新信息价值，T=时效性；D（需求强度）无真实数据时填 null，不要编。
7. reason 用一句话说明为什么值得跟踪。
{thin}输出紧凑 JSON（不要缩进和换行，reason 不超过 30 字）：{{"candidates":[{{"keyword":"SEO搜索短语","prompt":"自然提问","intent":"...","region":"地区或null","reason":"...","factors":{{"B":0.8,"I":0.7,"G":0.5,"N":0.6,"T":0.4,"D":null}}}}]}}"""

VALID_INTENTS = {
    "供应商发现",
    "供应商比较",
    "能力匹配",
    "区域发现",
    "区域比较",
    "场景采购",
    "服务组合",
    "知识/信源",
    "品牌核验",
}


THIN_LIMIT = 15
THIN_CLAUSE = f"""8. 【资料很少】已知资料不足 {THIN_LIMIT} 条。只能围绕资料里确有的业务类型、地点和服务设计问题；不得假设资料没提到的服务、场景或功能（如外送、预约、自习、活动、价格、会员等）。拿不准业务细节时宁可少出题，也不要猜；确需探索的场景，reason 必须以“假设：”开头。
"""


# 资料很少时，固定面板（长期跟踪）只收资料能支撑的问题：含下列业务细节、而资料里没出现的，不进固定面板
DETAIL_TERMS = (
    "外卖",
    "外送",
    "配送",
    "快递",
    "停车",
    "地铁",
    "人均",
    "团购",
    "套餐",
    "优惠",
    "折扣",
    "会员",
    "限定",
    "特调",
    "包间",
    "包场",
    "自习",
    "办公",
    "约会",
    "拍照",
    "打卡",
    "宠物",
    "甜品",
    "早餐",
    "早午餐",
    "简餐",
    "轻食",
    "Wi-Fi",
    "WiFi",
    "插座",
    "24小时",
    "通宵",
    "夜宵",
    "上门",
    "加急",
    "发票",
    "资质",
    "证书",
    "保修",
    "售后",
    "分期",
    "免费",
    "试用",
    "活动",
)
SUFFIXES = (
    "有限责任公司",
    "股份有限公司",
    "有限公司",
    "分公司",
    "公司",
    "音乐工作室",
    "工作室",
    "咖啡馆",
    "咖啡店",
    "咖啡",
    "门店",
    "旗舰店",
    "店",
)
REGION_PREFIX = re.compile(r"^(北京|上海|天津|重庆|[\u4e00-\u9fa5]{2,3}(省|市))")


def brand_keys(name: str) -> set[str]:
    """问题里出现这些词就算“带品牌”：全名、去掉地区前缀/通用后缀后的核心名，以及核心名的前 2–4 字。
    例：示例咖啡 → {示例咖啡, 示例}；北京样本甲电气安装有限公司 → {…, 样本甲电气安装, 样本甲电, 样本甲, 样本}。"""
    if name.isascii():
        short = re.sub(
            r"\s+(studio|studios|ltd|llc|inc|company|cafe|coffee)\.?$",
            "",
            name.strip(),
            flags=re.IGNORECASE,
        )
        return {name, short} if len(short) >= 3 else {name}
    keys = {name}
    core = REGION_PREFIX.sub("", name)
    changed = True
    while changed:
        changed = False
        for suf in SUFFIXES:
            if core.endswith(suf) and len(core) > len(suf) + 1:
                core = core[: -len(suf)]
                changed = True
    keys.add(core)
    for n in (4, 3, 2):
        if len(core) >= n:
            keys.add(core[:n])
    return {k for k in keys if len(k) >= 2}


def has_brand(prompt: str, keys: set[str]) -> bool:
    prompt = unicodedata.normalize("NFKC", prompt)
    keys = {unicodedata.normalize("NFKC", k) for k in keys}
    return any(
        bool(re.search(r"(?<![a-z0-9])" + re.escape(k) + r"(?![a-z0-9])", prompt, re.IGNORECASE))
        if k.isascii()
        else k in prompt
        for k in keys
    )


def ungrounded_terms(text: str, corpus: str) -> list[str]:
    return [t for t in DETAIL_TERMS if t in text and t not in corpus]


def salvage_candidates(txt: str) -> list[dict]:
    """输出被长度截断时，逐个取出已完整输出的候选对象（不补全、不猜测被截断的那条）。"""
    i = txt.find("[", txt.find('"candidates"'))
    if i < 0:
        return []
    dec, out, j = json.JSONDecoder(), [], i + 1
    while True:
        k = txt.find("{", j)
        if k < 0:
            break
        try:
            obj, end = dec.raw_decode(txt, k)
        except json.JSONDecodeError:
            break
        if isinstance(obj, dict):
            out.append(obj)
        j = end
    return out


def _knowledge_text(items, limit: int = 60) -> str:
    return (
        "\n".join(f"- [{k.category}] {k.title}：{k.content}" for k in items[:limit])
        or "（暂无资料）"
    )


def generate_candidates(
    gw: ModelGateway,
    name: str,
    region: str | None,
    website: str | None,
    knowledge_items,
    n: int = 70,
    focus: str | None = None,
) -> list[Candidate]:
    res = gw.chat(
        "planning",
        [
            {
                "role": "user",
                "content": PROMPT.format(
                    n=n,
                    name=name,
                    region=region or "未知",
                    website=website or "未知",
                    knowledge=_knowledge_text(knowledge_items),
                    thin=THIN_CLAUSE if len(list(knowledge_items)) < THIN_LIMIT else "",
                )
                + (f"\n\n本次只补充以下类型（其它类型不要出）：{focus}" if focus else ""),
            }
        ],
        response_format={"type": "json_object"},
        temperature=0.7,
    )
    txt = (res.content or "").strip()
    try:
        raw = json.loads(txt[txt.index("{") : txt.rindex("}") + 1]).get("candidates", [])
    except (ValueError, json.JSONDecodeError) as e:
        # 截断（finish=length）时用已完整输出的候选；其它解析失败照常报错
        raw = salvage_candidates(txt) if res.finish_reason == "length" else []
        if not raw:
            raise RuntimeError(
                f"候选生成失败：模型未返回可解析 JSON（finish={res.finish_reason}, tokens={res.usage.total_tokens}, "
                f"len={len(txt)}）"
            ) from e
    out = []
    keys = brand_keys(name)
    for r in raw:
        if not isinstance(r, dict) or r.get("intent") not in VALID_INTENTS or not r.get("prompt"):
            continue
        # 供应商/知识类问题不得泄漏品牌名；品牌核验类必须包含品牌名（全名或核心名）
        branded = has_brand(r["prompt"], keys)
        if (r["intent"] == "品牌核验") != branded and r["intent"] in (
            "品牌核验",
            "知识/信源",
            "供应商发现",
            "供应商比较",
        ):
            continue
        f = {
            k: (v if isinstance(v, (int, float)) else None)
            for k, v in (r.get("factors") or {}).items()
        }
        out.append(
            Candidate(
                keyword=str(r.get("keyword") or r["prompt"][:12]),
                prompt=r["prompt"].strip(),
                intent=r["intent"],
                reason=str(r.get("reason", "")),
                region=r.get("region"),
                factors=f,
                source="model",
            )
        )
    if not out:
        raise RuntimeError(
            f"候选生成失败：模型返回 {len(raw)} 条候选但无一通过校验（intent/品牌名规则）；"
            f"finish={res.finish_reason}, tokens={res.usage.total_tokens}"
        )
    return out
