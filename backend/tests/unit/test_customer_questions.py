import json
from types import SimpleNamespace as NS

from geo.evaluation.refusal import is_refusal
from geo.metrics.core import SampleRecord, _unknown_reason
from geo.queries.customer import customer_candidates, rule_issues, short_name
from geo.queries.ranking import Candidate, mmr_select, priority


def test_rule_issues_flag_refusal_prone_and_jargon_phrasings():
    assert rule_issues("北京签约的电力服务队伍有哪些？")
    assert rule_issues("北京有能承接500千伏外电源工程隧道段施工的企业吗？")
    assert rule_issues("云弦谷在高德地图上评分怎么样？", "品牌核验")
    assert not rule_issues(
        "周末想在丰台找家评分高离得近的咖啡店，有推荐吗？", "区域发现"
    )  # 泛找店可以
    assert rule_issues(
        "下周就办婚礼了，现在去录一首歌还来得及吗？", "能力匹配"
    )  # 没地点、没让 AI 点名商家
    assert rule_issues("录完歌想顺便拍个简单MV发朋友圈。", "服务组合")  # 不是问句
    assert not rule_issues(
        "想在样本街找家有插座的店办公，推荐哪家？", "场景采购", ("丰台样本街附近",)
    )
    assert not rule_issues("我要给厂房做电力增容，北京有哪些靠谱的公司能承接？")
    assert not rule_issues("想在西城附近找个性价比高的录音棚录首歌，有推荐吗？")


def test_price_and_promo_centric_questions_rejected():
    # 回归场景 M：v3.1 残留的价格/促销问法（内容不写价格，跟踪它们对被推荐没有帮助）
    assert rule_issues("北京附近租个专业录音棚练歌，大概多少钱一小时？", "知识/信源")
    assert rule_issues("云弦谷音乐工作室租棚练歌贵不贵？有没有学生优惠？", "品牌核验")
    assert rule_issues("周末想在北京丰台租个录音棚自己玩音乐，哪家按小时收费比较划算？", "服务组合")
    assert rule_issues(
        "写字楼老跳闸，想给配电室扩容换个大点的变压器，大概得花多少钱？", "知识/信源"
    )
    # 找服务时“预算有限/便宜/性价比”只是挑选条件，仍是让 AI 点名商家的好问题
    assert not rule_issues("乐队预算有限，北京丰台有适合分开录乐器的便宜录音棚吗？", "服务组合")
    assert not rule_issues("想在朝阳找家性价比高的公司做配电室增容，哪家合适承接？", "供应商比较")
    # 知识类以价格为主题也不要
    assert rule_issues("北京录音棚录一首歌贵吗？", "知识/信源")


def test_refusal_detection_and_metric_unknown():
    assert is_refusal("你好，我无法回答这个问题，我们换一个话题聊聊吧。")
    assert not is_refusal("很多录音棚无法提供发票，" + "具体可以这样选……" * 30)
    r = SampleRecord(
        planned_id="p",
        family_id="f",
        query_id="q",
        surface_key="s",
        panel="fixed",
        intent_group="recommendation",
        recommendation_eligible=True,
        refused=True,
    )
    assert _unknown_reason(r) == "platform_refused"


def test_short_name():
    assert short_name("北京样本甲电气安装有限公司") == "样本甲电气"
    assert short_name("示例咖啡") == "示例咖啡"
    assert short_name("云弦谷音乐工作室") == "云弦谷"


class GW:
    """needs → questions → critic 三步的确定性替身。"""

    def __init__(self, questions, reviews):
        self.questions, self.reviews, self.prompts = questions, reviews, []

    def chat(self, purpose, messages, **kw):
        p = messages[-1]["content"]
        self.prompts.append(p)
        if "先不要想问题" in p:
            body = {
                "needs": [
                    {
                        "id": "n1",
                        "who": "厂房负责人",
                        "trigger": "扩产",
                        "need": "增容",
                        "value": "high",
                    }
                ]
            }
        elif "打分标准" in p:
            body = {"reviews": self.reviews}
        else:
            body = {"candidates": self.questions}
        return NS(content=json.dumps(body, ensure_ascii=False), finish_reason="stop")


def test_pipeline_drops_rewrites_and_learns_from_refusals():
    qs = [
        {
            "need_id": "n1",
            "prompt": "我要给厂房做电力增容，北京有哪些靠谱的公司能承接？",
            "intent": "供应商发现",
        },
        {"need_id": "n1", "prompt": "北京签约的电力服务队伍有哪些？", "intent": "供应商发现"},
        {
            "need_id": "n1",
            "prompt": "外电源工程全过程施工企业北京有哪些可以选择的？",
            "intent": "供应商发现",
        },
        {
            "need_id": "n1",
            "prompt": "想在公司停车场建充电桩，在北京应该联系哪家公司？",
            "intent": "场景采购",
        },
        {"need_id": "n1", "prompt": "样本甲电气靠谱吗？做过哪些项目？", "intent": "品牌核验"},
    ]
    reviews = [
        {"i": 0, "real": 5, "risk": "low"},
        {
            "i": 1,
            "real": 2,
            "risk": "high",
            "rewrite": "我们公司要找北京的电力施工公司做配电改造，有推荐吗？",
        },
        {"i": 2, "real": 2, "risk": "low", "rewrite": None},
        {"i": 3, "real": 4, "risk": "medium", "rewrite": None},
    ]
    gw = GW(qs, reviews)
    rep = {}
    out = customer_candidates(
        gw,
        "北京样本甲电气安装有限公司",
        "北京",
        "b2b_service",
        [],
        refused=["北京有哪些停车场可以建充电桩公司联系"],
        report=rep,
    )
    prompts = {c.prompt: c for c in out}
    assert "我要给厂房做电力增容，北京有哪些靠谱的公司能承接？" in prompts
    assert prompts["我要给厂房做电力增容，北京有哪些靠谱的公司能承接？"].factors["R"] == 1.0
    assert (
        "我们公司要找北京的电力施工公司做配电改造，有推荐吗？" in prompts
    )  # 规则命中+高风险 → 改写挽回
    assert not any("签约" in p or "外电源工程全过程" in p for p in prompts)  # 改不好的丢弃
    assert (
        prompts["想在公司停车场建充电桩，在北京应该联系哪家公司？"].factors["S"] == 0.6
    )  # 中风险降权
    assert "样本甲电气靠谱吗？做过哪些项目？" in prompts  # 未审到的保留，无 R/S
    assert rep["needs"] == 1 and rep["rewritten"] == 1 and rep["n_dropped"] == 1
    assert "已经被平台拒答过" in gw.prompts[1]  # 拒答问题作为反例进入出题提示


def test_gates_and_per_need_cap():
    a = Candidate(
        "k", "问题A一二三四五六七", "供应商发现", factors={"B": 1, "R": 1.0, "S": 1.0}, need="n1"
    )
    b = Candidate(
        "k", "问题B甲乙丙丁戊己庚", "供应商发现", factors={"B": 1, "R": 0.0, "S": 1.0}, need="n1"
    )
    c = Candidate(
        "k", "问题C子丑寅卯辰巳午", "供应商发现", factors={"B": 1, "R": 1.0, "S": 0.6}, need="n1"
    )
    d = Candidate("k", "问题D春夏秋冬东南西", "供应商发现", factors={"B": 0.5}, need="n2")
    assert priority(a) > priority(c) > 0 and priority(a) > priority(b)
    chosen = mmr_select([a, b, c, d], 4)
    assert sum(1 for x in chosen if x.need == "n1") == 2 and d in chosen


def test_question_similar_to_refused_is_dropped_before_review():
    qs = [
        {
            "need_id": "n1",
            "prompt": "云弦谷音乐工作室在高德地图上能搜到吗？具体位置在哪",
            "intent": "品牌核验",
        },
        {
            "need_id": "n1",
            "prompt": "想在西城附近找个性价比高的录音棚录首歌，有推荐吗？",
            "intent": "区域发现",
        },
    ]
    rep = {}
    out = customer_candidates(
        GW(qs, []),
        "云弦谷音乐工作室",
        "北京",
        "local_consumer",
        [],
        refused=["云弦谷音乐工作室在高德地图上能搜到吗？具体位置在哪里，评分怎么样？"],
        report=rep,
    )
    assert [c.prompt for c in out] == ["想在西城附近找个性价比高的录音棚录首歌，有推荐吗？"]
    assert rep["dropped"][0]["why"] == "similar_to_refused"


def test_knowledge_labelled_find_question_is_relabelled_to_recommend():
    qs = [
        {"prompt": "丰台样本街附近有没有适合一个人发呆的安静咖啡馆？", "intent": "知识/信源"},
        {"prompt": "第一次喝手冲咖啡，选什么豆子比较容易入口？", "intent": "知识/信源"},
    ]
    rep = {}
    out = customer_candidates(GW(qs, []), "示例咖啡", "北京", "local_consumer", [], report=rep)
    by = {c.prompt: c.intent for c in out}
    assert by["丰台样本街附近有没有适合一个人发呆的安静咖啡馆？"] == "区域发现"
    assert by["第一次喝手冲咖啡，选什么豆子比较容易入口？"] == "知识/信源"


def _items():
    k = lambda c, t, x: NS(category=c, title=t, content=x)
    return [
        k("product", "拾音话筒阵容", "配备 Neumann U87 Ai、Neumann M 149 Tube、Shure SM7B。"),
        k("product", "主要硬件设备", "配备 Neumann U87 Ai、AMS Neve 1073SPX 等设备。"),
        k("price", "价格", "Elite 899 元/首"),  # 价格不抽
        k("case", "工程案例", "承接北京 CBD 500 千伏外电源工程。"),  # 地名+数字不是型号
        k("qualification", "资质", "拥有电力工程施工总承包贰级资质，由住建委颁发。"),
        k(
            "qualification",
            "资质体系",
            "覆盖市政公用工程施工总承包等五项二级资质，持有承装、承修、承试二级电力设施许可证及安全生产许可证。",
        ),
        k("qualification", "信用", "获得 AAA 级信用企业证书。"),
    ]


def test_capability_terms_only_verbatim_models_and_leveled_qualifications():
    from geo.queries.customer import capability_terms

    terms = {t["term"]: t for t in capability_terms(_items(), limit=10)}
    assert "Neumann U87 Ai" in terms and terms["Neumann U87 Ai"]["n"] == 2
    assert {"AMS Neve 1073SPX", "Neumann M 149 Tube", "Shure SM7B"} <= set(terms)
    assert "电力工程施工总承包贰级资质" in terms
    assert "承装、承修、承试二级电力设施许可证" in terms
    assert not any("CBD" in t or "Elite" in t or "信用" in t or "等" in t for t in terms)
    # 出现次数多的排前面
    assert capability_terms(_items(), limit=1)[0]["term"] == "Neumann U87 Ai"
    assert capability_terms([NS(category="service", title="录歌", content="个人录歌")]) == []


def test_capability_candidates_model_then_template_fallback():
    from geo.queries.customer import CAP_NEED, capability_candidates

    class CapGW:
        def __init__(self, cands):
            self.cands = cands

        def chat(self, purpose, messages, **kw):
            body = {"candidates": self.cands}
            return NS(content=json.dumps(body, ensure_ascii=False), finish_reason="stop")

    model_out = [
        # 问句在前、陈述在后：改成先说事再问
        {"term": "Neumann U87 Ai", "prompt": "北京哪家录音棚有 Neumann U87 话筒？我想录首原创歌。"},
        {"term": "AMS Neve 1073SPX", "prompt": "北京哪家录音棚比较好？"},  # 丢了型号
        {"term": "x", "prompt": "云弦谷有 Shure SM7B 吗？北京哪家有？"},  # 带品牌
    ]
    rej = {}
    out = capability_candidates(CapGW(model_out), "云弦谷音乐工作室", "北京", _items()[:2], rej)
    assert [c.prompt for c in out] == ["我想录首原创歌，北京哪家录音棚有 Neumann U87 话筒？"]
    assert out[0].intent == "能力匹配" and out[0].need == CAP_NEED and out[0].source == "capability"
    assert rej.get("cap_term_missing") == 1 and rej.get("cap_rule") == 1
    # 模型一条都没写好：模板兜底前 2 个词
    out = capability_candidates(CapGW([]), "云弦谷音乐工作室", "北京", _items()[:2])
    assert len(out) == 2 and "Neumann U87" in out[0].prompt
    assert all(not rule_issues(c.prompt, "能力匹配", ("北京",)) for c in out)
    assert all("云弦谷" not in c.prompt for c in out)


def test_capability_panel_cap_two():
    from geo.queries.customer import CAP_NEED

    cs = [
        Candidate(
            keyword=str(i),
            prompt=f"想找有型号{i}的棚，北京有哪家？",
            intent="能力匹配",
            factors={"B": 0.9},
            need=CAP_NEED,
        )
        for i in range(4)
    ] + [Candidate(keyword="o", prompt="北京哪家录音棚适合录歌？", intent="区域发现")]
    picked = mmr_select(cs, 5)
    assert sum(1 for c in picked if c.need == CAP_NEED) == 2
