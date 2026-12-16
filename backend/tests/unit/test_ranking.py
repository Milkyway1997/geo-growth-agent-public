from geo.queries.ranking import Candidate, assign_panels, dedupe, mmr_select, priority


def C(prompt, intent="供应商发现", region=None, **f):
    return Candidate(keyword=prompt[:6], prompt=prompt, intent=intent, region=region, factors=f)


def test_priority_weights_and_unknown_d_flagged():
    c = C("a", B=1, D=None, I=1, G=1, N=1, T=1, F=1)
    assert priority(c) == 92.5 and c.d_estimated


def test_dedupe_exact_and_region_not_merged():
    a = C("北京有哪些电力安装公司？", region="北京")
    b = C("北京有哪些电力安装公司", region="北京")  # 仅标点不同
    c = C("海淀有哪些电力安装公司", region="海淀")  # 地区不同保留
    assert dedupe([a, b, c]) == [a, c]


def test_mmr_prefers_diverse_when_priority_close():
    hi1 = C("北京电力安装公司推荐哪家", B=0.9)
    hi2 = C("北京电力安装公司推荐哪家好", B=0.9)
    other = C("厂区配电室运维托管服务商", B=0.85)
    got = mmr_select([hi1, hi2, other], 2)
    assert other in got and not (hi1 in got and hi2 in got)


def test_panels_default_shape_and_eligibility_by_intent_not_answer():
    cands = (
        [C(f"推荐问题{i}号供应商比较方案{i}", "供应商比较") for i in range(14)]
        + [C(f"场景{i}采购服务商考察要点{i}", "场景采购") for i in range(8)]
        + [C(f"知识问题{i}如何核实资质{i}", "知识/信源") for i in range(6)]
        + [C(f"品牌{i}核验公司介绍{i}", "品牌核验") for i in range(6)]
    )
    p = assign_panels(cands)
    assert len(p.fixed) == 24 and len(p.exploration) == 6
    assert sum(c.recommendation_eligible for c in p.fixed) == 16
    assert all(c.recommendation_eligible for c in p.exploration)
    assert not set(map(id, p.fixed)) & set(map(id, p.exploration))
