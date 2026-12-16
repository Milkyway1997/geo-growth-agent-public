"""竞品份额（对标）：非品牌推荐题的回答里，被点名的具体商家/机构各出现在多少条回答里，按平台分开。

- 名称由模型从回答里抽取，但必须逐字出现在回答原文中（防编造）；平台名/泛称不算。
- “已核实”：该名称出现在本条回答展示的来源标题/链接里，或在 ≥2 个不同平台的回答里被点名。
  未核实的名称照常列出但标“未核实”（AI 回答可能编造商家，调研与 12-11 实测都见到过）。
- 抽取结果缓存在样本判读结果里（judgment.entities，按 entities_version 失效重抽），只补没抽过的；每次刷新有数量上限，受全局预算约束。
- 分母是“有有效回答的非品牌推荐题样本”（按平台），失败/拒答/协议偏离不进分母。
"""

from __future__ import annotations

import re
import uuid
from collections import defaultdict

from sqlalchemy import select
from sqlalchemy.orm import Session

from geo.evaluation.competitor_taxonomy import (
    alias_keys,
    canonical,
    classify,
    entity_key,
    is_stopword,
    match_aliases,
)
from geo.evaluation.competitor_taxonomy import (
    load as load_taxonomy,
)
from geo.model_gateway.structured import read_result
from geo.storage.models import PlannedSample, PromptRevision, Query, Run, SampleAttempt, Subject

ENTITIES_VERSION = "entities-v5"  # Boolean recommendations and answer-level alias unions
# AI 推荐一个商家时给出的理由方面（固定清单，便于跨回答汇总；“理由”必须是回答里写出来的）
FACTORS = {
    "equipment": "设备/环境",
    "expertise": "专业能力/团队经验",
    "cases": "案例/作品",
    "reviews": "口碑/评价",
    "price": "价格/性价比",
    "qualification": "资质/认证",
    "location": "位置/交通",
    "scope": "服务范围/项目",
    "speed": "响应速度/工期",
    "convenience": "营业时间/预约便利",
    "brand": "知名度/规模",
}
RUN_WINDOW = 12
_RETEST_PURPOSES = ("retest", "retest_base")
PROMPT = """下面是 AI 助手对用户问题的回答。列出回答里点名的、**与用户需求同类、用户可以去选择的具体服务商/商家/机构**（即竞争者）。
不要：平台或网站名（小红书、大众点评、高德、政府采购网等）、政府部门/供电所等管理单位、作为案例或客户出现的单位（医院、学校、项目名）、泛称、人名。
名称逐字照抄回答里的写法。recommended：回答是否把它作为推荐/候选给用户。
reasons：回答里**写出来的**推荐理由属于哪些方面，只从下面的代码里选（可多选；回答没给理由就给空列表，不要推测）：
equipment 设备/环境，expertise 专业能力/团队经验，cases 案例/作品，reviews 口碑/评价，price 价格/性价比，qualification 资质/认证，
location 位置/交通，scope 服务范围/项目，speed 响应速度/工期，convenience 营业时间/预约便利，brand 知名度/规模。
用户问题：{prompt}
回答：
{answer}
输出 JSON：{{"entities":[{{"name":"","recommended":true,"reasons":["equipment"]}}]}}"""


class InvalidEntityResponse(ValueError):
    """The model did not return a usable entity list."""


def extract(gw, prompt: str, answer: str) -> list[dict]:
    res = gw.chat(
        "extraction",
        [{"role": "user", "content": PROMPT.format(prompt=prompt, answer=answer[:6000])}],
        response_format={"type": "json_object"},
        temperature=0,
    )
    try:
        d = read_result(res)
    except ValueError as exc:
        raise InvalidEntityResponse("invalid_entity_response") from exc
    if not isinstance(d, dict) or not isinstance(d.get("entities"), list):
        raise InvalidEntityResponse("invalid_entity_response")
    out, seen = [], set()
    flat = re.sub(r"\s+", "", answer)
    for e in d.get("entities") or []:
        if (
            not isinstance(e, dict)
            or not isinstance(e.get("name"), str)
            or type(e.get("recommended")) is not bool
        ):
            raise InvalidEntityResponse("invalid_entity_fields")
        name = e["name"].strip()
        if len(name) < 2 or len(name) > 40 or is_stopword(name):
            continue
        if re.sub(r"\s+", "", name) not in flat:  # 必须逐字出现在回答里
            continue
        k = entity_key(name)
        if len(k) < 2 or k in seen:
            continue
        seen.add(k)
        reasons = (
            [r for r in (e.get("reasons") or []) if isinstance(r, str) and r in FACTORS]
            if isinstance(e.get("reasons"), list)
            else []
        )
        cls = classify(name, answer)
        out.append(
            {
                "name": name,
                "key": k,
                "recommended": e["recommended"],
                "reasons": sorted(set(reasons)),
                "kind": cls["kind"],
                "kind_confidence": cls["kind_confidence"],
                "kind_source": cls["kind_source"],
                "kind_evidence": cls["kind_evidence"],
            }
        )
    return out


def _records(s: Session, sub: Subject):
    from geo.observations.executor import sample_records

    runs = s.scalars(
        select(Run)
        .where(
            Run.subject_id == sub.id,
            Run.data_origin == "live",
            Run.purpose.notin_(_RETEST_PURPOSES),  # d0/复测只用于效果对比，不进常规竞品统计
        )
        .order_by(Run.created_at.desc())
        .limit(RUN_WINDOW)
    ).all()
    for run in runs:
        records = sample_records(s, run)
        attempt_ids = [uuid.UUID(r.attempt_id) for r in records if r.attempt_id]
        if not attempt_ids:
            continue
        attempts = {
            str(a.id): a
            for a in s.scalars(select(SampleAttempt).where(SampleAttempt.id.in_(attempt_ids)))
        }
        for r in records:
            if (
                r.intent_group != "recommendation"
                or r.refused
                or r.protocol_match != "matched"
                or not r.text_complete
                or not r.turn_finished
                or r.acquisition_status != "complete"
            ):
                continue
            at = attempts.get(r.attempt_id)
            if at is not None and at.answer_text:
                yield r, at


def _current_source(
    s: Session, subject_id: uuid.UUID, record, *, lock: bool
) -> SampleAttempt | None:
    """Recheck the source before spending and before writing, locking only for the merge."""
    query = (
        select(SampleAttempt, PromptRevision.prompt)
        .join(PlannedSample, PlannedSample.id == SampleAttempt.planned_sample_id)
        .join(Run, Run.id == PlannedSample.run_id)
        .join(PromptRevision, PromptRevision.id == PlannedSample.prompt_revision_id)
        .join(Query, Query.id == PromptRevision.query_id)
        .where(
            SampleAttempt.id == uuid.UUID(record.attempt_id),
            PlannedSample.id == uuid.UUID(record.planned_id),
            PromptRevision.id == uuid.UUID(record.prompt_revision_id),
            Run.subject_id == subject_id,
            Query.subject_id == subject_id,
            Run.data_origin == "live",
            Run.purpose.notin_(_RETEST_PURPOSES),
            SampleAttempt.is_valid.is_(True),
            SampleAttempt.acquisition_status == "complete",
            SampleAttempt.protocol_match == "matched",
            SampleAttempt.turn_finished.is_(True),
            SampleAttempt.text_complete.is_(True),
            SampleAttempt.response_kind.is_distinct_from("refusal"),
        )
        .execution_options(populate_existing=True)
    )
    if lock:
        query = query.with_for_update(of=SampleAttempt)
    row = s.execute(query).one_or_none()
    if row is None:
        return None
    at, prompt = row
    if prompt != record.prompt or at.answer_text != record.answer_text:
        return None
    if at.judgment is not None and not isinstance(at.judgment, dict):
        return None
    return at


def _cache_fields(judgment: dict | None) -> tuple:
    data = judgment or {}
    return data.get("entities_version"), data.get("entities")


def refresh(s: Session, sub: Subject, gw, max_new: int = 40, *, checkpoint: bool = False) -> int:
    """补抽并合并竞品字段。默认由调用方提交。

    独立作业可显式启用 checkpoint，使用无其它待提交写入的会话。
    每次模型请求前结束读取事务，成功回执逐条提交，后续预算中止时保留前面的缓存。
    """
    n = attempted = 0
    subject_id = sub.id
    for record, _ in _records(s, sub):
        if attempted >= max_new:
            break
        expected = _cache_fields(record.judgment)
        if expected[0] == ENTITIES_VERSION:
            continue
        # A different worker may have finished a prefetched answer during the preceding call.
        source = _current_source(s, subject_id, record, lock=False)
        if source is None or _cache_fields(source.judgment) != expected:
            continue
        if checkpoint:
            s.commit()
        attempted += 1
        try:
            entities = extract(gw, record.prompt, record.answer_text)
        except InvalidEntityResponse:
            # Bad output stays pending. It consumed the call allowance but is
            # not evidence of zero competitors.
            continue
        current = _current_source(s, subject_id, record, lock=True)
        if current is not None and _cache_fields(current.judgment) == expected:
            current.judgment = {
                **(current.judgment or {}),
                "entities": entities,
                "entities_version": ENTITIES_VERSION,
            }
            s.flush()
            n += 1
        if checkpoint:
            s.commit()
    return n


def own_matcher(sub: Subject):
    """返回 is_own(entity) ：名称是我方（全称/别名/含品牌核心词的分支）。"""
    from geo.evaluation.judge import find_mention
    from geo.observations.executor import aliases_for
    from geo.queries.generate import brand_keys

    own = {entity_key(a) for a in [sub.name, *aliases_for(sub)] if a}
    # 品牌核心词（≥3 字，如“样本甲”“云弦谷”）出现在名称里就是我方分支/别称（如“北京样本甲电力抢修中心”）
    cores = {k.lower() for k in brand_keys(sub.name) if len(k) >= 3}

    def is_own(e: dict) -> bool:
        k = e.get("key") or entity_key(e.get("name") or "")
        return k in own or find_mention(e.get("name") or "", sorted(cores)) is not None

    return is_own


def recommended_competitors(judgment: dict | None, is_own, answer_text: str = "") -> list[str]:
    """一条回答里被推荐的**同类服务商**（已抽取、当前版本、非我方、非工具/平台/机构）；没抽取过返回空。"""
    j = judgment or {}
    if j.get("entities_version") != ENTITIES_VERSION:
        return []
    out = []
    for e in j.get("entities") or []:
        if not e.get("recommended") or is_own(e):
            continue
        if classify(e.get("name") or "", answer_text).get("counted"):
            out.append(e.get("key") or entity_key(e.get("name") or ""))
    return out


# 各理由方面在本对象资料里的对应：资料类别或关键词（只用于判断“资料里有没有可写的事实”）
FACTOR_FACTS = {
    "equipment": (
        (),
        r"设备|器材|话筒|麦克风|声卡|监听|调音台|隔音|声学|仪器|车辆|工具|装备|机房|场地|环境",
    ),
    "expertise": ((), r"经验|团队|工程师|老师|资深|从业|技师|多年|\d+\s*年"),
    "cases": (("case",), r"案例|项目|作品|客户|服务过|合作"),
    "reviews": ((), r"评价|好评|口碑|评分|推荐指数"),
    "price": (("price",), r"价格|收费|费用|性价比"),
    "qualification": (("qualification",), r"资质|证书|认证|许可|执照|等级"),
    "location": (("region",), r"地址|地铁|交通|停车|位于|区"),
    "scope": (("service", "product"), r"服务|项目|业务|提供"),
    "speed": ((), r"响应|\d+\s*小时内|上门|工期|当天|加急|及时|快速"),
    "convenience": (("hours",), r"营业|预约|周末|夜间|全天|24\s*小时"),
    "brand": (("brand",), r"成立|规模|品牌|知名|门店"),
}
FACTOR_ADVICE = {
    "reviews": "口碑来自真实顾客：在点评/地图等条目上引导真实顾客评价（不刷评、不代写）",
    "price": "不写具体价格；可说明计费方式与“按需求确认”",
}


def factor_rows(s: Session, sub: Subject, comp_f: dict, own_f: dict) -> list[dict]:
    """AI 推荐同类商家时最常给的理由方面 vs 推荐我方时的理由 vs 我方资料里有没有可写的事实 → 建议。"""
    from geo.subjects.service import active_knowledge

    facts = active_knowledge(s, sub.id)
    rows = []
    for f in sorted(set(comp_f) | set(own_f), key=lambda x: (-comp_f.get(x, 0), x)):
        cats, rx = FACTOR_FACTS[f]
        pat = re.compile(rx)
        n = sum(1 for k in facts if k.category in cats or pat.search(f"{k.title} {k.content}"))
        if f in FACTOR_ADVICE:
            advice = FACTOR_ADVICE[f]
        elif n:
            advice = f"资料里有 {n} 条相关事实：内容里具体写出来（不夸大）"
        else:
            advice = "资料里没有：请负责人补充真实信息（查不到就不写）"
        rows.append(
            {
                "factor": f,
                "name": FACTORS[f],
                "competitor": comp_f.get(f, 0),
                "own": own_f.get(f, 0),
                "our_facts": n,
                "advice": advice,
            }
        )
    return rows


FACTOR_GAP_MIN = 3  # 推荐同类商家时至少被提到这么多次才生成补资料行动（少于此只看方向）
FACTOR_EXAMPLES = {
    "equipment": "主要设备型号、场地/声学处理、车辆与工器具",
    "expertise": "团队人数、从业年限、核心人员经历（只写能核实的）",
    "cases": "做过的项目/作品（客户同意公开的）",
    "qualification": "资质证书名称、等级、编号与有效期",
    "location": "地址、交通与停车方式",
    "scope": "具体服务项目与适用场景",
    "speed": "响应时间、上门范围、常规工期",
    "convenience": "营业时间、预约方式（不含电话也可）",
    "brand": "成立时间、规模、门店数",
}


def actions_from_factors(s: Session, sub: Subject) -> dict:
    """推荐理由缺口 → 行动：同行常因某方面被推荐、而我方资料里没有该方面事实 → 请负责人补充真实资料；
    口碑方面 → 在已认领的条目上邀请真实顾客评价（不刷评、不以返现/礼品换好评）。价格不生成行动。"""
    from geo.actions.service import upsert_action

    created = updated = 0
    for f in share(s, sub).get("factors") or []:
        if f["competitor"] < FACTOR_GAP_MIN or f["factor"] == "price":
            continue
        if f["factor"] == "reviews":
            title = "邀请真实到店/服务过的客户在点评、地图条目上留下评价"
            steps = [
                "只在已认领、信息核对过的条目上做（见「渠道」页条目资料包）",
                "服务结束时口头或卡片提示客户“如果满意可以在某平台写写真实感受”",
                "不刷评、不代写、不以返现或礼品换好评（平台规则与广告法禁止）",
                "下一轮监测看推荐理由里“口碑/评价”方面是否开始出现我方",
            ]
            done = "条目上出现新的真实客户评价"
        elif f["our_facts"] == 0:
            title = f"补充“{f['name']}”方面的真实资料"
            steps = [
                f"负责人整理该方面的真实信息：{FACTOR_EXAMPLES.get(f['factor'], f['name'])}",
                "在「业务资料」里添加并注明来源（官网页面、证书、合同或负责人确认）；查不到就不写",
                "之后起草内容时，系统会把这一方面写进相关文章的要求里",
            ]
            done = f"业务资料里新增至少 1 条“{f['name']}”方面、有来源的事实"
        else:
            continue
        _, new = upsert_action(
            s,
            sub.id,
            kind="other",
            target=f"factor:{f['factor']}",
            cluster="recommend_factor_gap",
            title=title,
            observation=f"AI 推荐同类商家时，回答里 {f['competitor']} 次以“{f['name']}”作为理由；"
            f"推荐我方时 {f['own']} 次；我方资料里该方面事实 {f['our_facts']} 条。",
            judgment="AI 给推荐理由时依赖可查到的具体事实；我方这方面信息缺失或不可见，就难以被同样推荐。"
            "这是基于回答归类的假设，补上后要复测验证（不证明因果）。",
            judgment_status="hypothesis",
            steps=steps,
            done_criteria=done,
            evidence=[
                {
                    "url": f"factor:{f['factor']}",
                    "observed": f["advice"],
                    "version": ENTITIES_VERSION,
                }
            ],
            minutes=30,
            B=0.6,
            G=min(1.0, 0.4 + 0.05 * f["competitor"]),
            C=0.6,
            U=0.4,
        )
        created += new
        updated += not new
    return {"created": created, "updated": updated}


def _have_factors(s: Session, sub: Subject) -> set[str]:
    from geo.subjects.service import active_knowledge

    facts = active_knowledge(s, sub.id)
    have = set()
    for f, (cats, rx) in FACTOR_FACTS.items():
        pat = re.compile(rx)
        if any(k.category in cats or pat.search(f"{k.title} {k.content}") for k in facts):
            have.add(f)
    return have - set(FACTOR_ADVICE)


def family_winnability(s: Session, sub: Subject, surface: str | None = None) -> dict[str, float]:
    """各问题族：AI 推荐同类商家时写出的理由里，我方资料有事实可写的比例，(W+1)/(T+2) 收缩。
    只用已抽取（当前版本）的推荐题回答；没有数据的问题族不出现（计划里按 0.5 处理）。"""
    is_own = own_matcher(sub)
    have = _have_factors(s, sub)
    cnt: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for r, at in _records(s, sub):
        if surface and r.surface_key != surface:
            continue
        j = at.judgment or {}
        if j.get("entities_version") != ENTITIES_VERSION:
            continue
        for e in j.get("entities") or []:
            if not e.get("recommended") or is_own(e):
                continue
            if not classify(e.get("name") or "", at.answer_text or "").get("counted"):
                continue
            for f in e.get("reasons") or []:
                cnt[r.family_id][1] += 1
                cnt[r.family_id][0] += f in have
    return {fid: (w + 1) / (t + 2) for fid, (w, t) in cnt.items()}


def writable_factors(s: Session, sub: Subject, top: int = 4) -> list[dict]:
    """起草内容用：AI 推荐同类商家最常提到、且我方资料里有事实可写的理由方面（不含口碑/价格）。"""
    rows = share(s, sub).get("factors") or []
    return [
        r
        for r in rows
        if r["competitor"] > 0 and r["our_facts"] > 0 and r["factor"] not in FACTOR_ADVICE
    ][:top]


SCENARIO_MAX = 3  # 竞品场景探索题最多占探索位的一半


def scenario_factors(s: Session, sub: Subject, top: int = SCENARIO_MAX) -> list[dict]:
    """出探索题用：AI 推荐同类商家时最常给、且比推荐我方时更常出现的理由方面（≥FACTOR_GAP_MIN 次；不含价格）。
    用它出“把这个方面当挑选条件来找服务商”的问题，检验我方在同行被推荐的场景里是否被推荐。"""
    rows = share(s, sub).get("factors") or []
    return [
        r
        for r in rows
        if r["factor"] != "price"
        and r["competitor"] >= FACTOR_GAP_MIN
        and r["competitor"] > r["own"]
    ][:top]


def share(s: Session, sub: Subject) -> dict:
    is_own = own_matcher(sub)
    by_surface: dict[str, dict] = defaultdict(lambda: {"answers": 0, "extracted": 0})
    agg: dict[str, dict] = {}
    excluded_agg: dict[str, dict] = {}
    comp_f: dict[str, int] = defaultdict(int)  # 推荐竞品时给出的理由方面
    own_f: dict[str, int] = defaultdict(int)  # 推荐我方时给出的理由方面

    def bucket(target: dict[str, dict], key: str, cls: dict) -> dict:
        return target.setdefault(
            key,
            {
                "names": defaultdict(int),
                "answers": set(),
                "recommended": set(),
                "surfaces": defaultdict(set),
                "in_sources": False,
                "kind": cls["kind"],
                "kind_label": cls["kind_label"],
                "kind_confidence": cls["kind_confidence"],
                "kind_source": cls["kind_source"],
                "evidence": [],
            },
        )

    own_rate = {}
    for r, at in _records(s, sub):
        bs = by_surface[r.surface_key]
        bs["answers"] += 1
        j = at.judgment or {}
        if j.get("entities_version") != ENTITIES_VERSION:
            continue
        bs["extracted"] += 1
        if type(j.get("mention")) is bool:
            own = own_rate.setdefault(r.surface_key, [0, 0])
            own[1] += 1
            own[0] += j["mention"]
        # 只用正文展示引用（displayed_citation）核对竞品是否出现在来源里；搜索候选/API 搜索来源不算。
        cite_text = " ".join(
            f"{c.get('title') or ''} {c.get('url') or ''}"
            for c in at.citations or []
            if c.get("kind") == "displayed_citation"
        )
        answer_text = at.answer_text or ""
        for e in j.get("entities") or []:
            cls = classify(e.get("name") or "", answer_text)
            k = cls["key"]
            if is_own(e):
                if e.get("recommended"):
                    for f in e.get("reasons") or []:
                        own_f[f] += 1
                continue  # 我方
            counted = bool(cls["counted"])
            if e.get("recommended") and counted:
                for f in e.get("reasons") or []:
                    comp_f[f] += 1
            a = bucket(agg if counted else excluded_agg, k, cls)
            a["names"][e["name"]] += 1
            a["answers"].add(r.planned_id)
            if e.get("recommended") is True:
                a["recommended"].add(r.planned_id)
            a["surfaces"][r.surface_key].add(r.planned_id)
            a["in_sources"] = a["in_sources"] or match_aliases(
                [e["name"], cls.get("display") or ""], cite_text
            )
            ev = cls.get("kind_evidence") or ""
            if ev and ev not in a["evidence"] and len(a["evidence"]) < 3:
                a["evidence"].append(ev)
    from geo.evaluation.entity_check import checks

    ec = checks(s, sub)  # 搜索核实结果（AI 推荐的商家搜不搜得到）

    def to_row(k: str, a: dict) -> dict:
        name = max(a["names"].items(), key=lambda kv: kv[1])[0]
        chk = ec.get(k)
        # 词典组优先用规范 display（LALAL.AI），其余用回答里最常见的原始写法
        _, meta = canonical(name)
        display = (meta or {}).get("display") or name
        kind = a["kind"]
        row = {
            "key": k,
            "name": display,
            "names": dict(a["names"]),
            "answers": len(a["answers"]),
            "recommended": len(a["recommended"]),
            "surfaces": {k: len(v) for k, v in a["surfaces"].items()},
            "share": {
                sk: round(len(n) / by_surface[sk]["extracted"], 3)
                for sk, n in a["surfaces"].items()
                if by_surface[sk]["extracted"]
            },
            "verified": bool(a["in_sources"])
            or len(a["surfaces"]) >= 2
            or (chk is not None and chk.status == "found"),
            # 搜索核实：found 搜得到 / not_found 搜不到（可能是编造的）/ None 没查过
            "exists": chk.status if chk is not None else None,
            "exists_evidence": chk.evidence.get("url") if chk is not None else None,
            "kind": kind,
            "kind_label": a["kind_label"],
            "kind_confidence": a["kind_confidence"],
            "kind_source": a["kind_source"],
        }
        if kind != "service":
            row["evidence"] = a["evidence"]
        return row

    # 括号别名归并：同一个实体可能写成「百和乐胜（B.H.Y.S录音棚）」或「B.H.Y.S录音棚（百和乐胜）」，
    # 共享括号内外归一 key 的桶合并成一个（2026-12-15 真实 API 答案抽取实测发现）。
    def _merge_into(dst: dict, src: dict) -> None:
        for nm, cnt in src["names"].items():
            dst["names"][nm] += cnt
        dst["answers"].update(src["answers"])
        dst["recommended"].update(src["recommended"])
        for sk, cnt in src["surfaces"].items():
            dst["surfaces"][sk].update(cnt)
        dst["in_sources"] = dst["in_sources"] or src["in_sources"]
        for ev in src["evidence"]:
            if ev not in dst["evidence"] and len(dst["evidence"]) < 3:
                dst["evidence"].append(ev)

    parent: dict[str, str] = {}

    def _find(x: str) -> str:
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    # A shared parenthetical place (Downtown, 朝阳店) is not a brand alias.
    # Require a primary name and exactly one claimant. A contested short
    # alias cannot connect unrelated businesses transitively.
    claims: dict[str, set[str]] = defaultdict(set)
    primary = agg.keys() | excluded_agg.keys()
    for k, a in [*agg.items(), *excluded_agg.items()]:
        for nm in a["names"]:
            for ak in alias_keys(nm) - {k}:
                if ak in primary and len(ak) >= 2 and not ak.endswith(("分店", "门店", "旗舰店")):
                    claims[ak].add(k)
    if claims:
        for ak, keys in claims.items():
            if len(keys) == 1:
                ra, rb = _find(ak), _find(next(iter(keys)))
                if ra != rb:
                    parent[max(ra, rb)] = min(ra, rb)
        new_agg: dict[str, dict] = {}
        for k, a in agg.items():
            root = _find(k)
            _merge_into(bucket(new_agg, root, a), a)
        new_exc: dict[str, dict] = {}
        for k, a in excluded_agg.items():
            root = _find(k)
            _merge_into(bucket(new_exc, root, a), a)
        agg, excluded_agg = new_agg, new_exc

    # 同一实体在不同回答里可能一次被判服务商、一次被判工具（上下文规则）；合并到同类桶，
    # 不把一个名称同时放进 competitors 与 excluded（审查 P2-2；保守地保留为同类、带证据）。
    for k in list(excluded_agg):
        if k not in agg:
            continue
        _merge_into(agg[k], excluded_agg.pop(k))
    rows = [to_row(k, a) for k, a in agg.items()]
    excluded_rows = [to_row(k, a) for k, a in excluded_agg.items()]
    rows = [x for x in rows if x["recommended"] > 0]  # 竞品＝被作为推荐/候选给用户的
    excluded_rows = [x for x in excluded_rows if x["recommended"] > 0]
    rows.sort(key=lambda x: (-x["recommended"], -x["answers"], x["name"]))
    excluded_rows.sort(key=lambda x: (-x["recommended"], -x["answers"], x["name"]))
    raw_names = sum(len(x["names"]) for x in rows) + sum(len(x["names"]) for x in excluded_rows)
    return {
        "version": ENTITIES_VERSION,
        "taxonomy_version": load_taxonomy().get("version") or "",
        "surfaces": {
            sk: {
                **v,
                "own_mention": own_rate.get(sk, [0, 0])[0],
                "own_known": own_rate.get(sk, [0, 0])[1],
                "own_share": round(own_rate[sk][0] / own_rate[sk][1], 3)
                if own_rate.get(sk, [0, 0])[1]
                else None,
            }
            for sk, v in by_surface.items()
        },
        "competitors": rows[:20],
        "excluded": excluded_rows[:50],
        "raw_competitor_count": raw_names,
        "competitor_count": len(rows),
        "excluded_count": sum(len(x["names"]) for x in excluded_rows),
        "factors": factor_rows(s, sub, comp_f, own_f),
        "pending": sum(v["answers"] - v["extracted"] for v in by_surface.values()),
        "note": "分母＝有有效回答的非品牌推荐题样本（按平台）；名称逐字出自回答；“已核实”＝出现在该回答的来源标题/链接里、或被 ≥2 个平台点名、或用名称+地区搜得到；"
        "“搜不到”的可能是 AI 编造的（也可能是没上网的小店），仍计入份额——AI 确实把它推荐给了用户。"
        "“推荐理由”＝回答里写出来的理由方面（模型按固定清单归类），用来决定内容里突出哪些真实事实。"
        "口径：同类商家份额/理由/可赢性只计同类服务商；工具/软件/App/平台/机构/出版社不静默删除，列在 excluded 并标“疑似，待核实”，不计入上述指标；同一实体不同写法已合并。样本少时只看方向。",
    }
