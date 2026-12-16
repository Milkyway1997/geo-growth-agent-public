"""客户视角出题（question-gen-v3.3）。

旧算法让模型从业务资料出发，按“角色×场景×意图”凑问题，结果是资料里的术语和打听机构的说法
（“签约的电力服务队伍有哪些”“500千伏外电源隧道段”），真实客户不会这样问，还容易触发平台拒答。

新流程：
1. 需求：先从资料推出真实会花钱的客户需求（谁、遇到什么事、要办成什么、地点/预算/时间约束）。
2. 出题：按需求用客户自己的话写问题（第一人称、口语、一次问一件事）。
3. 规则过滤：拒答高风险说法、术语型/打听机构型说法、过长/多问；与已被平台拒答的问题相似的剔除。
4. 审核：模型扮演“普通用户 + 平台内容审核”给每题打真实度（1–5）和拒答风险（低/中/高），
   可修的给改写；真实度 ≤2 或高风险的丢弃。
5. 真实度与风险进入优先级（ranking.priority 的 R、S 门控），同一需求在固定面板最多占 2 题。
"""

from __future__ import annotations

import hashlib
import json
import os
import re

from geo.model_gateway.gateway import ModelGateway
from geo.queries.generate import (
    REGION_PREFIX,
    THIN_CLAUSE,
    THIN_LIMIT,
    VALID_INTENTS,
    _knowledge_text,
    brand_keys,
    has_brand,
    salvage_candidates,
)
from geo.queries.ranking import WEIGHTS, Candidate, normalize, similarity, valid_factor

# v3：非品牌为主配额 16/4/4；v3.1：设备型号/资质从资料抽取后定向出题；
# v3.2：不以价格/促销为主题，竞品场景探索题（同行被推荐的理由当挑选条件）
GEN_VERSION = "question-gen-v3.3"
KNOW_EXAMPLE = {
    "local_consumer": "“第一次喝手冲咖啡，怎么点不容易踩雷？”“第一次进录音棚录歌，要提前准备什么？”",
    "b2b_service": "“厂房要增加用电容量，一般要先找供电局还是先找施工公司？”“建充电桩要办哪些手续、大概多久？”",
    "online_retail": "“买XX时主要看哪些参数？”",
}

STYLE = {
    "local_consumer": "个人消费者：在手机上问 AI“附近/某区有没有…”“适合…的店”“要提前准备什么”，会带地标或商圈。",
    "b2b_service": "企业客户（行政、设备/工程负责人、项目经理、小老板）：遇到一件具体的事要办（如增容、建充电桩、厂房改造），"
    "问“找哪家公司能做”“要找谁、怎么办、多久、要准备什么”。用办事人的说法，不用投标文件和专业论文的说法。",
    "online_retail": "网购用户：问“哪个牌子/哪家店的…好”“怎么选”。",
}

NEEDS_PROMPT = """你在为「{name}」（{region}）做 AI 搜索监测选题。先不要想问题，先想客户。
根据下面的业务资料，列出 {k} 个**真实会为此花钱的客户需求**。

业务资料（只能据此判断它做什么；资料里没有的业务不要列）：
{knowledge}

客户类型参考：{style}

每个需求给出：
- who：具体是谁（如“在丰台上班、午休想找地方坐坐的白领”“要扩建厂房、需要增加用电容量的制造企业设备负责人”“想给女朋友录首歌的年轻人”）
- trigger：他遇到了什么事才开始找（生活或经营里的具体事件）
- need：他要办成什么事（用他自己的话，不用行业术语）
- where：他会怎么说地点（区、商圈、地标，如“西城”“丰台样本街附近”“亦庄”）；没有就 null
- service：对应资料里的哪项业务（必须是资料里有的）
- value：high / medium / low（带来生意的可能 × 这类客户的数量）
要求：优先高频、高价值的需求；覆盖不同客户类型和金额档；不要为了覆盖资料里的每个名词去编需求；
不要设计需要打听机构名单、政府/国企关系、内部信息的需求。
只输出紧凑 JSON：{{"needs":[{{"id":"n1","who":"...","trigger":"...","need":"...","where":null,"service":"...","value":"high"}}]}}"""

COMMON_RULES = """写法（必须遵守）：
- 第一人称、口语，像在微信里问朋友：“我要…”“我们公司想…”“想找…”；20–45 个字，一次只问一件事，以问号结尾。
- 用客户的说法，不用行业黑话、设备型号、电压等级、内部流程名、投标术语，不照搬资料原文的专有名词
  （按设备/资质找服务商的题另行单独出，这里不写）。
- 不要写：打听名单/队伍/签约单位/政府或国企合作方；评分、差评、投诉、退款、维权；索要个人手机号；
  政治、军警、安全保密。这类问题平台常直接拒答，也不是客户真实会问的。
- 不问具体价格/收费/报价，不问优惠、折扣、会员卡、加价（这类回答只比价格，我们的内容不写价格，对被推荐没有帮助）；
  找服务时可以把“预算有限”“性价比高”当作挑选条件。
{avoid}{thin}"""

REC_PROMPT = """下面是「{name}」（{region}）的真实客户需求。请站在**客户本人**的角度，写他们会在豆包/千问/DeepSeek 里输入的、
**想让 AI 帮他找到/挑选服务商**的问题。

客户需求：
{needs}

业务范围（只用来确认业务范围）：
{knowledge}

每个需求写 {per_need} 条，角度不同（直接找哪家 / 带预算、时间或特殊要求问哪家合适 / 比较两类服务商选哪种）。intent 取：
供应商发现、供应商比较、能力匹配、区域发现、区域比较、场景采购、服务组合。
这类问题**必须同时满足**：
1. 带地点：区、商圈或地标（优先用需求里的 where；没有就用「{region}」）。
2. 明确请 AI 指出商家：用“哪家/哪里/找谁/联系哪家公司/有推荐吗/有没有…的店（公司、棚）”这类说法。
   只问“来得及吗/多少钱/怎么办”而不让 AI 点名商家的，不算这一类。
3. 不出现「{short}」或「{name}」。
好的例子：“我要给厂房做电力增容，北京有哪些靠谱的公司能承接？”“我想在公司停车场建几个充电桩，在北京应该联系哪家公司？”
“想在西城附近找个性价比高的录音棚录首歌，有推荐吗？”“丰台样本街附近有能坐下来安静办公的咖啡店吗？”
{scenarios}{rules}
只输出紧凑 JSON：{{"candidates":[{{"need_id":"n1","keyword":"SEO 搜索短语","prompt":"问题原文","intent":"...","region":"地区或null","reason":"为什么值得跟踪（≤30字）","factors":{{"B":0.8,"I":0.7,"G":0.5,"N":0.6,"T":0.4,"D":null}}}}]}}"""

KB_PROMPT = """下面是「{name}」（{region}）的真实客户需求。请站在**客户本人**的角度写两类问题。

客户需求：
{needs}

业务范围（只用来确认业务范围）：
{knowledge}

1. 知识/信源类 {n_know} 条（intent="知识/信源"）：客户**做决定前**会问的通用问题——怎么选、流程怎么走、要注意什么、
   要准备什么、要多久、怎么判断做得好不好。**不让 AI 推荐具体哪家店/公司**（那是找服务类），不出现「{short}」或「{name}」。例：{know_example}
2. 品牌核验类 {n_brand} 条（intent="品牌核验"）：客户**已经听说「{short}」之后**会问的——靠不靠谱、在哪、怎么联系预约、
   能不能做他要办的那件事。问题里必须出现「{short}」或「{name}」。例：“{short}能做厂房增容吗？怎么联系他们？”
{rules}
只输出紧凑 JSON：{{"candidates":[{{"need_id":"n1或null","keyword":"SEO 搜索短语","prompt":"问题原文","intent":"...","region":"地区或null","reason":"为什么值得跟踪（≤30字）","factors":{{"B":0.8,"I":0.7,"G":0.5,"N":0.6,"T":0.4,"D":null}}}}]}}"""

CRITIC_PROMPT = """你同时扮演两个角色，严格检查下面这些“准备拿去问 AI 助手的问题”。
A. 「{name}」的一个真实潜在客户（{biz}）：真实生活/工作里，会不会有人这样问？用词像不像真人？提问的人是不是这家的客户？
B. 国内 AI 平台（豆包、千问等）的内容安全审核：会不会被直接拒答（“我无法回答这个问题”）或触发安全审查？
   高风险：打听机构名单/签约单位/政府国企关系、关键基础设施细节（电网调度、高压线路、隧道、管廊等）、
   具体商户的评分/差评/投诉/纠纷、索要个人信息、政治军警。

打分标准（照此校准，不要都给 5）：
- real=5：很多真实客户会一字不差地这样问。例：“我要给厂房做电力增容，北京有哪些靠谱的公司能承接？”
- real=4：真实，但措辞稍书面或稍长。
- real=3：说得通，但不像普通人会说的（夹术语、像写报告、一次问多件事）。例：“写字楼接外电源涉及地下管廊施工，哪家经验丰富？”
- real=2：几乎没人这样问，或提问者不是这家的客户（如电力施工公司被问“家里停电怎么办”）。
- real=1：完全不像客户（打听名单/内部信息/行业黑话堆砌）。例：“北京签约的电力服务队伍有哪些？”
- 懂行客户按具体设备型号或资质找服务商（“北京哪家录音棚有 Neumann U87？”“北京有承装二级许可证的公司吗？”）是真实问法，
  不要因为出现型号/资质名就降 real；改写时必须保留原题里的型号/资质名。
- ask（只对“找服务”类题：供应商发现/比较、能力匹配、区域、场景采购、服务组合）：这样问 AI 会不会点名推荐具体商家？yes/no。
  没有地点、只问“来得及吗/多少钱/怎么办”的，ask=no。其它类型填 null。

问题：
{items}

对每条输出：real、risk（low/medium/high）、ask、issue（一句话问题所在，没有则空）、
rewrite（若 real≤3、risk≠low 或 ask=no 且能改好：按真实客户口吻改成一句，保持原意图类型与是否含品牌名不变；改不好则 null）。
只输出紧凑 JSON：{{"reviews":[{{"i":0,"real":4,"risk":"low","ask":"yes","issue":"","rewrite":null}}]}}"""

SCENARIO_PREFIX = "竞品场景："
SCENARIO_CLAUSE = """另外：实测里 AI 推荐同类商家时常给这些挑选理由：{names}。针对每个理由再写 1 条问题——客户把这个方面当作挑选条件来找服务商
（如“想找设备好一点的棚 / 经验丰富的施工队，{region}哪家合适？”），同样必须带地点、请 AI 点名商家、不出现品牌名；
intent 用“能力匹配”，need_id 填 null，reason 以“{prefix}”开头写明是哪个理由。
"""

# 规则层：平台高拒答风险 / 非客户口吻的说法（命中即不进候选；可被审核改写挽回一次）
RISK_PATTERNS = [
    r"名单|名录|队伍|签约|入围|中标单位|备案单位",
    r"政府|国企|央企|军队|部队|军方|公安|涉密|保密|内部(信息|资料|关系|渠道)|维稳|党政|国庆|阅兵|两会",
    r"投诉|维权|退款|骗|黑幕|曝光|跑路|水军",
    r"\d{2,4}\s*(千伏|kV|KV|kv)|特高压|电网调度|变电站内部|隧道段|管廊",
    r"手机号|身份证|私人电话",
]
RISK = re.compile("|".join(f"(?:{p})" for p in RISK_PATTERNS))
# 针对某一家具体商户问评分/口碑/差评；泛找店“评分高的店”不算
BRAND_RISK = re.compile(r"评分|差评|口碑|评价怎么样|好不好")
# 价格/促销为中心的问法（回归场景 M：v3.1 仍有“大概多少钱一小时”“有没有学生优惠”“按小时收费哪家划算”）：
# 回答只比价格，我们的内容按负责人要求不写价格，跟踪它对被推荐没有帮助。任何类型都不问促销/会员/退款/具体收费；
# 知识/品牌类再排除“贵不贵/便宜/预算”这类以价格为主题的问法；找服务类允许“预算有限/性价比高”作为挑选条件。
PROMO_Q = re.compile(r"优惠|折扣|打折|特惠|会员|办卡|退款|退钱|加价|加钱|返现|团购|代金券|优惠券")
PRICE_Q = re.compile(r"多少钱|什么价|价格|价位|收费|费用|报价|按小时|一小时多少|花多少|要多少")
PRICE_TOPIC_Q = re.compile(r"贵不贵|贵吗|便宜|预算|性价比|划算")
MIN_LEN, MAX_LEN = 10, 60
RISK_WEIGHT = {"low": 1.0, "medium": 0.6, "high": 0.0}


REC_INTENTS = {
    "供应商发现",
    "供应商比较",
    "能力匹配",
    "区域发现",
    "区域比较",
    "场景采购",
    "服务组合",
}
PLACES = (
    "东城|西城|朝阳|海淀|丰台|石景山|门头沟|房山|通州|顺义|昌平|大兴|怀柔|平谷|密云|延庆|亦庄|望京|国贸|"
    "中关村|五道口|三里屯|西单|王府井|前门|南城|北城|城南|城北|五环|四环|三环|二环|附近|周边|本地|同城|市内"
)
ASK = re.compile(
    r"哪家|哪里|哪儿|哪有|哪个|哪些|找谁|找哪|联系谁|联系哪|推荐|有没有|有吗|有哪|能不能找到|去哪|在哪|靠谱的|"
    r"有[^？?。，,]{0,24}(店|公司|棚|馆|团队|地方|工作室|师傅|队|机构|单位)[^？?]{0,6}吗"
)
_PLACE_KIND = r"(店|馆|厅|棚|公司|工作室|团队|地方|机构|单位|师傅)"
FIND = re.compile(
    rf"哪家|哪里|哪儿|哪有|推荐|有哪些[^？?]{{0,24}}{_PLACE_KIND}|有没有[^？?]{{0,24}}{_PLACE_KIND}|"
    rf"有[^？?。，,]{{0,24}}{_PLACE_KIND}[^？?]{{0,6}}吗"
)
INTENT_ALIASES = [
    ("品牌", "品牌核验"),
    ("知识", "知识/信源"),
    ("信源", "知识/信源"),
    ("区域比较", "区域比较"),
    ("区域", "区域发现"),
    ("供应商比较", "供应商比较"),
    ("比较", "供应商比较"),
    ("供应商", "供应商发现"),
    ("能力", "能力匹配"),
    ("组合", "服务组合"),
    ("场景", "场景采购"),
]


def norm_intent(v) -> str | None:
    """模型常把意图写成“供应商发现/比较”“区域发现类”等：归一到标准意图，而不是整条丢弃。"""
    v = str(v or "").strip()
    if v in VALID_INTENTS:
        return v
    for key, std in INTENT_ALIASES:
        if key in v:
            return std
    return None


NEAR = "楼下|旁边|门口|对面|家附近|公司附近|这边|这一带|沿线"


def place_tokens(places: tuple[str, ...]) -> tuple[str, ...]:
    """需求里的地点说法 → 可匹配的片段：“丰台样本街附近” → 丰台样本街附近、丰台样本街、样本街。"""
    out = set()
    for p in places:
        p = (p or "").strip()
        if not p:
            continue
        out.add(p)
        core = re.sub(r"(附近|周边|一带|沿线|那边|这边)$", "", p)
        out.add(core)
        tail = re.sub(rf"^(北京市?|.{{1,3}}区|{PLACES})", "", core)
        if len(tail) >= 2:
            out.add(tail)
    return tuple(t for t in out if len(t) >= 2)


def rule_issues(prompt: str, intent: str | None = None, places: tuple[str, ...] = ()) -> list[str]:
    out = []
    if not prompt.rstrip().endswith(("？", "?")):
        out.append("not_a_question")
    english = len(re.findall(r"[A-Za-z]+", prompt)) >= 3
    if english and re.search(
        r"\b(price|pricing|cost|cheap|discount|coupon|guaranteed)\b", prompt, re.IGNORECASE
    ):
        out.append("price_term:en")
    if intent in REC_INTENTS:
        if (
            not re.search(f"{PLACES}|{NEAR}", prompt)
            and not any(p.casefold() in prompt.casefold() for p in place_tokens(places))
            and not (
                english
                and re.search(
                    r"\b(near|around|in|within|close to)\b\s+[A-Za-z]", prompt, re.IGNORECASE
                )
            )
        ):
            out.append("no_location")
        if not ASK.search(prompt) and not (
            english
            and re.search(
                r"\b(which|where|who|recommend|suggest|any|find)\b", prompt, re.IGNORECASE
            )
        ):
            out.append("no_provider_ask")
    if (m := RISK.search(prompt)) or intent == "品牌核验" and (m := BRAND_RISK.search(prompt)):
        out.append(f"risk_term:{m.group(0)}")
    if (
        (m := PROMO_Q.search(prompt))
        or (m := PRICE_Q.search(prompt))
        or intent in ("知识/信源", "品牌核验")
        and (m := PRICE_TOPIC_Q.search(prompt))
    ):
        out.append(f"price_term:{m.group(0)}")
    n = len(prompt)
    if n < MIN_LEN or n > (180 if english else MAX_LEN):
        out.append(f"length:{n}")
    if prompt.count("？") + prompt.count("?") > 2:
        out.append("too_many_questions")
    return out


def _json(txt: str, key: str) -> list:
    txt = (txt or "").strip()
    try:
        v = json.loads(txt[txt.index("{") : txt.rindex("}") + 1]).get(key, [])
        return v if isinstance(v, list) else []
    except (ValueError, json.JSONDecodeError, AttributeError):
        return salvage_candidates(txt) if key == "candidates" else []


INDUSTRY_KEEP = re.compile(r"^(.{2,6}?(电气|电力|科技|建设|工程|传媒|咖啡|餐饮|装饰))")
COMPANY_SUFFIX = re.compile(
    r"(有限责任公司|股份有限公司|有限公司|分公司|公司|音乐工作室|工作室|门店|旗舰店)$"
)


def short_name(name: str) -> str:
    """客户口头会用的简称：样本甲电气、示例咖啡、云弦谷。"""
    base = COMPANY_SUFFIX.sub("", REGION_PREFIX.sub("", name)) or name
    m = INDUSTRY_KEEP.match(base)
    if m:
        return m.group(1)
    return base if 2 <= len(base) <= 6 else name


def _validate(raw: list, name: str, needs: dict[str, dict], rejects: dict) -> list[Candidate]:
    keys = brand_keys(name)
    out = []
    for r in raw:
        if (
            not isinstance(r, dict)
            or not isinstance(r.get("prompt"), str)
            or not r["prompt"].strip()
            or not isinstance(r.get("intent"), str)
            or (
                r.get("region") is not None
                and (not isinstance(r["region"], str) or len(r["region"]) > 64)
            )
            or any("\x00" in str(r.get(k, "")) for k in ("prompt", "keyword", "reason", "region"))
        ):
            rejects["malformed"] = rejects.get("malformed", 0) + 1
            continue
        intent = norm_intent(r.get("intent"))
        if intent is None:
            rejects["bad_intent"] = rejects.get("bad_intent", 0) + 1
            continue
        if intent != r.get("intent"):
            rejects["intent_normalized"] = rejects.get("intent_normalized", 0) + 1
        r = {**r, "intent": intent}
        prompt = str(r["prompt"]).strip()
        if (r["intent"] == "品牌核验") != has_brand(prompt, keys):
            # 品牌题必须带品牌；其它题不得带品牌（检验不提品牌时能否被推荐）
            rejects["brand_rule"] = rejects.get("brand_rule", 0) + 1
            continue
        raw_factors = r.get("factors")
        # Realism and refusal risk must come from the separate reviewer.
        f = (
            {k: v if valid_factor(v) else None for k, v in raw_factors.items() if k in WEIGHTS}
            if isinstance(raw_factors, dict)
            else {}
        )
        need = needs.get(str(r.get("need_id") or ""))
        demand_key = None
        if need:
            value = str(need.get("value"))
            f["B"] = {"high": 0.9, "medium": 0.7, "low": 0.5}.get(
                value, f.get("B") if f.get("B") is not None else 0.7
            )
            # n1, n2 etc. are local to each model response. Only carry a real
            # demand description across batches, never an unscoped ordinal.
            description = need.get("need")
            if isinstance(description, str) and normalize(description):
                demand_key = (
                    "need:" + hashlib.sha256(normalize(description).encode()).hexdigest()[:24]
                )
            else:
                demand_key = str(r.get("need_id"))[:60]
        c = Candidate(
            keyword=str(r.get("keyword") or prompt[:12])[:200],
            prompt=prompt,
            intent=r["intent"],
            reason=str(r.get("reason", ""))[:80],
            region=r.get("region"),
            factors=f,
            source="model",
            need=demand_key,
        )
        out.append(c)
    return out


def _relabel(cands: list[Candidate], places: tuple[str, ...]) -> int:
    """标成“知识/信源”、实际是在让 AI 找店/找公司的，改为找服务类（推荐资格在提问前确定，这里正是提问前）。"""
    n = 0
    for c in cands:
        if (
            c.intent == "知识/信源"
            and FIND.search(c.prompt)
            and not rule_issues(c.prompt, "区域发现", places)
        ):
            c.intent, n = "区域发现", n + 1
    return n


# —— 懂行客户：按设备型号 / 资质找服务商 ——
# v3 只靠提示词要求“必须写 2 条”，真实模型仍不写（question_gen_v3_live.json）。改为先用代码从资料里抽出
# 型号与资质（只取原文），再单独让模型按每个词写一句客户问法；模型没写好就用模板兜底。
CAP_PROMPT = """「{name}」在{region}。懂行的客户会按具体设备或资质找服务商。下面每个词都原样来自它的业务资料：
{terms}

业务资料（用来判断客户要办什么事）：
{knowledge}

从中挑出客户最可能认得、会点名要的**最多 3 个**（例如知名话筒、资质证书；声卡/接口这类客户很少点名的不挑），
每个写 1 条客户会在豆包/千问/DeepSeek 里输入的话：
- 第一人称口语，20–45 个字；先说要办的事，再问哪家，**最后以问号结尾**（“我想录首原创歌，北京哪家棚有 Neumann U87？”）；
  带地点（「{region}」或区、商圈）。
- 明确请 AI 指出商家（哪家/哪里/有没有…的棚、店、公司）。
- 问题里原样出现这个词（设备可只写品牌+型号，如“Neumann U87”）；顺带说清要办的事（必须是资料里有的业务）。
- 不出现「{short}」或「{name}」，不问价格、评分、名单。
只输出紧凑 JSON：{{"candidates":[{{"term":"原词","prompt":"问题原文","keyword":"SEO 搜索短语"}}]}}"""
CAP_NEED = "capability"  # 作为一个“需求”参与 MAX_PER_NEED：固定面板最多 2 条
CAP_MAX_TERMS = 6  # 给模型挑：它更知道客户认得哪个型号
CAP_PICK = 3
_ASCII_RUN = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*(?:\s(?:&\s)?[A-Za-z0-9][A-Za-z0-9+.\-]*){1,4}")
_LEVEL = re.compile(r"[一二三四五壹贰叁肆伍特甲乙丙]级")
_QUAL_LEAD = re.compile(r"^(并|还|同时)?(拥有|持有|具备|具有|取得|获得|获|有)")
_CAP_SKIP_CATS = {"price", "contact"}


def _model_key(term: str) -> str:
    """校验用的型号核心：品牌后第一个含数字的词（含它前面的字母词），去空格小写。Neumann U87 Ai → u87；M 149 Tube → m149。"""
    toks = term.split()
    for i, t in enumerate(toks):
        if re.search(r"\d", t):
            pre = toks[i - 1] if i >= 2 and len(toks[i - 1]) <= 2 else ""
            return (pre + t).lower()
    return term.replace(" ", "").lower()


def _is_model(t: str) -> bool:
    """品牌 + 型号：型号是字母数字混合（U87、1073SPX、SM7B），或“单字母 + 数字”（M 149、e 902）。
    “CBD 500”（500 千伏）这类地名 + 数字不算。"""
    toks = t.split()
    if len(toks) < 2 or not re.match(r"[A-Za-z]{2,}", toks[0]):
        return False
    for i, x in enumerate(toks[1:], 1):
        if re.search(r"[A-Za-z]", x) and re.search(r"\d", x):
            return True
        if x.isdigit() and i >= 2 and len(toks[i - 1]) <= 2:
            return True
    return False


def _brand_model(term: str) -> str:
    """客户口头说法：品牌 + 型号（去掉 Ai/Tube 这类后缀）。"""
    toks = term.split()
    for i, t in enumerate(toks):
        if re.search(r"\d", t):
            return " ".join(toks[: i + 1])
    return term


def capability_terms(items, limit: int = CAP_MAX_TERMS) -> list[dict]:
    """从资料原文抽出设备型号（品牌+含数字的型号）与带等级的资质/许可证；按出现在几条资料里排序。
    不推断、不补全：资料里没有就返回空。"""
    seen: dict[str, dict] = {}
    for idx, k in enumerate(items):
        if (getattr(k, "category", "") or "") in _CAP_SKIP_CATS:
            continue
        text = f"{getattr(k, 'title', '') or ''}：{getattr(k, 'content', '') or ''}"
        found: set[str] = set()
        for m in _ASCII_RUN.finditer(text):
            t = re.sub(r"\s+", " ", m.group(0)).strip(" .-")
            if _is_model(t) and len(t) <= 30:
                found.add(("equipment", t, m.start()))
        for clause in re.split(r"[，。；;,]|以及|及(?!格)", text):
            clause = _QUAL_LEAD.sub("", clause.split("：")[-1].strip())
            if (
                _LEVEL.search(clause)
                and re.search(r"(资质|许可证)$", clause)
                and "等" not in clause
                and not re.search(r"信用|荣誉|证书编号|建造师", clause)
                and 6 <= len(clause) <= 22
            ):
                found.add(("qualification", clause, text.find(clause)))
        for kind, t, pos in found:
            key = _model_key(t) if kind == "equipment" else t
            e = seen.setdefault(key, {"term": t, "kind": kind, "key": key, "n": 0, "_pos": 10**9})
            e["n"] += 1
            e["_pos"] = min(e["_pos"], idx * 10000 + max(pos, 0))
    # 出现在越多条资料里越重要；并列时资质优先，再按资料里先出现的（资料通常把招牌设备写在前面）
    out = sorted(seen.values(), key=lambda e: (-e["n"], e["kind"] != "qualification", e["_pos"]))
    for e in out:
        e.pop("_pos", None)
    # 设备与资质都有时各至少一个
    picked = out[:limit]
    kinds = {e["kind"] for e in picked}
    for e in out[limit:]:
        if e["kind"] not in kinds and len(picked) >= 2:
            picked[-1] = e
            break
    return picked


def _cap_has(prompt: str, term: dict) -> bool:
    p = re.sub(r"\s+", "", prompt).lower()
    if term["kind"] == "equipment":
        return term["key"].replace(" ", "") in p
    core = re.sub(r"(资质|许可证)$", "", term["term"]).replace("、", "")
    return term["term"] in prompt or core in p.replace("、", "")


def _question_last(p: str) -> str:
    """“北京哪家棚有 U87？我想录首歌。” → “我想录首歌，北京哪家棚有 U87？”（问句放最后，规则要求以问号结尾）。"""
    m = re.fullmatch(r"(.+?[？?])\s*([^？?]+?)[。！!.]?", p)
    if m and len(m.group(2)) >= 4:
        return f"{m.group(2).rstrip('，,')}，{m.group(1)}"
    return p


def _cap_kept(old: str, new: str) -> bool:
    """审核改写不能把型号/资质丢掉（否则就不是这类题了）。"""
    toks = re.findall(r"[A-Za-z]*\d[A-Za-z0-9+\-]*|[一二三四五壹贰叁肆伍]级", old)
    return all(t.lower() in new.lower() for t in toks)


def _cap_template(term: dict, region: str, name: str) -> str:
    if term["kind"] == "qualification":
        return f"想找有{term['term']}的公司，{region}有哪家？"
    kind = "工作室" if "工作室" in name else ("店" if re.search(r"店|馆|咖啡", name) else "公司")
    return f"想找有 {_brand_model(term['term'])} 的{kind}，{region}有哪家？"


def capability_candidates(
    gw: ModelGateway, name: str, region: str | None, items, rejects: dict | None = None
) -> list[Candidate]:
    rejects = rejects if rejects is not None else {}
    terms = capability_terms(items)
    if not terms:
        return []
    reg, short = region or "本地", short_name(name)
    places = (region,) if region else ()
    written: dict[str, dict] = {}
    try:
        r = _ask(
            gw,
            "planning",
            CAP_PROMPT.format(
                name=name,
                region=reg,
                short=short,
                terms="\n".join(f"- {t['term']}" for t in terms),
                knowledge=_knowledge_text(items, limit=25),
            ),
            0.6,
        )
        raw = _json(r.content, "candidates")
    except Exception:  # noqa: BLE001 —— 模型失败时用模板兜底，不影响主流程
        raw = []
    keys = brand_keys(name)
    for x in raw:
        if not isinstance(x, dict) or not isinstance(x.get("prompt"), str):
            continue
        prompt = _question_last(x["prompt"].strip())
        t = next((t for t in terms if _cap_has(prompt, t)), None)
        if t is None or t["key"] in written:
            rejects["cap_term_missing"] = rejects.get("cap_term_missing", 0) + 1
            continue
        if rule_issues(prompt, "能力匹配", places) or has_brand(prompt, keys):
            rejects["cap_rule"] = rejects.get("cap_rule", 0) + 1
            continue
        written[t["key"]] = {"prompt": prompt, "keyword": x.get("keyword"), "how": "model"}
    out = []
    # 模型一条都没写好时，用模板兜底前 2 个词（按资料出现次数排序）
    use = [t for t in terms if t["key"] in written] or terms[:2]
    for t in use[:CAP_PICK]:
        w = written.get(t["key"]) or {
            "prompt": _cap_template(t, reg, name),
            "keyword": f"{reg} {_brand_model(t['term'])}",
            "how": "template",
        }
        if rule_issues(w["prompt"], "能力匹配", places):
            continue
        out.append(
            Candidate(
                keyword=str(w.get("keyword") or t["term"])[:40],
                prompt=w["prompt"],
                intent="能力匹配",
                reason=f"懂行客户按{'资质' if t['kind'] == 'qualification' else '设备'}找：{t['term']}"[
                    :80
                ],
                region=region,
                # 差异化长尾：小机构最可能被点名的问题，业务匹配高；需求量中等
                factors={"B": 0.85, "I": 0.8, "G": 0.6, "N": 0.7, "T": 0.5, "D": None},
                source="capability",
                need=CAP_NEED,
            )
        )
    return out


def refused_like(prompt: str, refused: list[str], th: float = 0.5) -> bool:
    return any(similarity(prompt, r) >= th for r in refused)


def _ask(gw: ModelGateway, purpose: str, content: str, temperature: float):
    if os.getenv("GEO_QUERY_LANGUAGE") == "en":
        content += (
            "\nUse natural English for customer questions and rewrites. Keep the original "
            "brand for brand queries. Use explicit local place names from the inputs. "
            "Keep JSON field names, IDs and classification labels exactly as specified."
        )
    return gw.chat(
        purpose,
        [{"role": "user", "content": content}],
        response_format={"type": "json_object"},
        temperature=temperature,
    )


def customer_candidates(
    gw: ModelGateway,
    name: str,
    region: str | None,
    business_type: str | None,
    knowledge_items,
    n_needs: int = 16,
    focus: dict[str, int] | None = None,
    refused: list[str] | None = None,
    report: dict | None = None,
    scenario_factors: list[str] | None = None,
) -> list[Candidate]:
    """返回通过规则与审核的候选（带 R/S 因子）。focus={"recommend"/"knowledge"/"brand": 条数} 时只补这些类型。
    report 记录各步数量与丢弃原因，便于核对。"""
    report = report if report is not None else {}
    refused = refused or []
    items = list(knowledge_items)
    knowledge = _knowledge_text(items)
    style = STYLE.get(business_type or "", STYLE["b2b_service"] + " 或 " + STYLE["local_consumer"])
    reg = region or "未知"
    short = short_name(name)
    # 1 需求
    r = _ask(
        gw,
        "planning",
        NEEDS_PROMPT.format(name=name, region=reg, k=n_needs, knowledge=knowledge, style=style),
        0.5,
    )
    needs_list = [n for n in _json(r.content, "needs") if isinstance(n, dict)]
    needs = {str(n.get("id")): n for n in needs_list if n.get("id")}
    places = tuple(str(n.get("where")) for n in needs_list if n.get("where")) + (
        (region,) if region else ()
    )
    report["needs"] = len(needs)
    needs_txt = (
        json.dumps(needs_list, ensure_ascii=False) if needs_list else "（未能整理，按资料推断）"
    )
    avoid = (
        "- 下面这些问题已经被平台拒答过，不要写类似的：\n"
        + "\n".join(f"  · {p}" for p in refused[:12])
        + "\n"
        if refused
        else ""
    )
    rules = COMMON_RULES.format(avoid=avoid, thin=THIN_CLAUSE if len(items) < THIN_LIMIT else "")
    want = focus or {"recommend": 2 * max(1, len(needs) or 12), "knowledge": 10, "brand": 8}
    rejects: dict = {}
    cands: list[Candidate] = []
    # 2 出题：找服务类与知识/品牌类分开写（一次写太多模型会偷工）
    if want.get("recommend"):
        per = 3 if not focus else max(1, round(want["recommend"] / max(1, len(needs) or 1) + 0.49))
        r = _ask(
            gw,
            "planning",
            REC_PROMPT.format(
                name=name,
                region=reg,
                short=short,
                needs=needs_txt,
                knowledge=knowledge,
                per_need=per,
                rules=rules,
                scenarios=SCENARIO_CLAUSE.format(
                    names="、".join(scenario_factors), region=reg, prefix=SCENARIO_PREFIX
                )
                if scenario_factors and not focus
                else "",
            ),
            0.7,
        )
        cands += [
            c
            for c in _validate(_json(r.content, "candidates"), name, needs, rejects)
            if c.intent in REC_INTENTS
        ]
    if want.get("knowledge") or want.get("brand"):
        r = _ask(
            gw,
            "planning",
            KB_PROMPT.format(
                name=name,
                region=reg,
                short=short,
                needs=needs_txt,
                knowledge=knowledge,
                n_know=want.get("knowledge", 0),
                n_brand=want.get("brand", 0),
                rules=rules,
                know_example=KNOW_EXAMPLE.get(
                    business_type or "",
                    KNOW_EXAMPLE["local_consumer"] + KNOW_EXAMPLE["b2b_service"],
                ),
            ),
            0.7,
        )
        cands += [
            c
            for c in _validate(_json(r.content, "candidates"), name, needs, rejects)
            if c.intent not in REC_INTENTS
        ]
    if want.get("recommend") and not focus:
        cap = capability_candidates(gw, name, region, items, rejects)
        report["capability"] = [c.prompt for c in cap]
        cands += cap
    relabeled = _relabel(cands, places)
    report["written"] = len(cands)
    report["validation_rejects"] = rejects
    if not cands:
        raise RuntimeError(f"候选生成失败：模型未给出可用问题（finish={r.finish_reason}）")
    # 3 规则
    kept, dropped = [], []
    for c in cands:
        if refused_like(c.prompt, refused):
            dropped.append({"prompt": c.prompt, "why": "similar_to_refused"})
            continue
        c.rule_issues = rule_issues(c.prompt, c.intent, places)
        kept.append(c)
    # 4 审核（规则命中的也送审：能改写好就挽回，改不好就丢）
    biz = f"{STYLE.get(business_type or '', '')} 地区 {reg}"
    reviews: dict[int, dict] = {}
    for start in range(0, len(kept), 30):
        chunk = kept[start : start + 30]
        rr = _ask(
            gw,
            "extraction",
            CRITIC_PROMPT.format(
                name=name,
                biz=biz,
                items="\n".join(f"{i}. [{c.intent}] {c.prompt}" for i, c in enumerate(chunk)),
            ),
            0,
        )
        for v in _json(rr.content, "reviews"):
            if isinstance(v, dict) and type(v.get("i")) is int and 0 <= v["i"] < len(chunk):
                reviews[start + v["i"]] = v
    report["reviewed"] = sum(
        type(v.get("real")) in (int, float)
        and 1 <= v["real"] <= 5
        and isinstance(v.get("risk"), str)
        and v["risk"] in RISK_WEIGHT
        for v in reviews.values()
    )
    report["review_incomplete"] = len(kept) - report["reviewed"]
    keys = brand_keys(name)
    out, rewritten = [], 0
    for i, c in enumerate(kept):
        v = reviews.get(i) or {}
        real = (
            v.get("real") if type(v.get("real")) in (int, float) and 1 <= v["real"] <= 5 else None
        )
        risk = (
            v.get("risk") if isinstance(v.get("risk"), str) and v["risk"] in RISK_WEIGHT else None
        )
        no_ask = c.intent in REC_INTENTS and v.get("ask") == "no"
        rw = v.get("rewrite")
        bad = (
            bool(c.rule_issues)
            or (real is not None and real <= 3)
            or risk not in (None, "low")
            or no_ask
        )
        if bad and isinstance(rw, str) and rw.strip():
            rw = rw.strip()
            if (
                "\x00" not in rw
                and not rule_issues(rw, c.intent, places)
                and (c.intent == "品牌核验") == has_brand(rw, keys)
                and not refused_like(rw, refused)
                and (c.source != "capability" or _cap_kept(c.prompt, rw))
            ):
                c.prompt, rewritten = rw, rewritten + 1
                c.reason = (c.reason + "（审核改写）")[:80]
                real, risk, no_ask, c.rule_issues = 4, "low", False, []
        # 懂行客户的设备/资质题：审核常以“普通人不会问型号”压分；只在完全不像客户（real=1）时丢，低分进优先级降权
        floor = 1 if c.source == "capability" else 2
        if c.rule_issues or (real is not None and real <= floor) or risk == "high" or no_ask:
            why = (
                ";".join(c.rule_issues)
                or v.get("issue")
                or f"real={real},risk={risk},ask={v.get('ask')}"
            )
            dropped.append({"prompt": c.prompt, "why": str(why)[:300]})
            continue
        if real is not None:
            c.factors["R"] = round((real - 1) / 4, 2)
        if risk is not None:
            c.factors["S"] = RISK_WEIGHT[risk]
        out.append(c)
    relabeled += _relabel(out, places)  # 审核改写后可能变成找店题：再查一次
    report["relabeled_to_recommend"] = relabeled
    report.update(
        {
            "kept": len(out),
            "rewritten": rewritten,
            "dropped": dropped[:80],
            "n_dropped": len(dropped),
        }
    )
    return out
