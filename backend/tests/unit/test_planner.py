from geo.planning.planner import ChannelIn, FamilyIn, make_plan, need


def fam(i, p=0.1, known=4, cites=None, cite_n=4, **kw):
    return FamilyIn(f"f{i:02d}", f"族{i}", p, known, 0.6, cites or {}, cite_n, **kw)


def ch(key, cap=2, p=0.2, **kw):
    return ChannelIn(key, p, cap, **kw)


def test_unknown_and_brand_families_are_not_planned_and_need_orders():
    fams = [fam(0, known=0), fam(1, publishable=False), fam(2, p=0.2), fam(3, p=0.05)]
    plan = make_plan(fams, [ch("douyin", cap=5)], "s")
    planned = {i["family_id"] for i in plan["items"]} | {c["family_id"] for c in plan["controls"]}
    assert "f00" not in planned and "f01" not in planned  # 无可判读样本/品牌题不进计划
    assert need(fams[3]) > need(fams[2])


def test_matched_pairs_controls_disjoint_and_respect_contamination():
    fams = [fam(i, p=0.05 * i) for i in range(8)]
    fams[0].recently_published = True  # 近期发过 → 不能当对照
    fams[7].in_control = True  # 仍在对照期 → 本周不发
    plan = make_plan(fams, [ch("douyin", cap=3), ch("baijiahao", cap=3)], "seed-1")
    treated = {i["family_id"] for i in plan["items"]}
    ctl = {c["family_id"] for c in plan["controls"]}
    assert treated and ctl and not treated & ctl
    assert "f00" not in ctl and "f07" not in treated | ctl
    for it in plan["items"]:  # 每个对照都与一个处理配对
        if it["control_family_id"]:
            assert it["control_family_id"] in ctl


def test_capacity_and_max_items_and_determinism():
    fams = [fam(i) for i in range(12)]
    chans = [ch("douyin", cap=1), ch("baijiahao", cap=2)]
    p1 = make_plan(fams, chans, "w1")
    assert len(p1["items"]) == 3
    assert sum(i["channel"] == "douyin" for i in p1["items"]) <= 1
    assert len(make_plan(fams, chans, "w1", max_items=2)["items"]) == 2
    assert make_plan(fams, chans, "w1") == p1  # 同输入同种子 → 同计划


def test_topic_citation_fit_steers_channel_choice():
    f = fam(0, cites={"baijiahao": 4}, cite_n=4)
    plan = make_plan([f], [ch("douyin"), ch("baijiahao")], "x")
    assert plan["items"][0]["channel"] == "baijiahao"


def test_learned_effect_overrides_fit_when_evidence_is_strong():
    """越用越准：某渠道大量配对证据显示“发了和不发一样”，另一渠道显示有效 → 改选有效渠道。"""
    f = fam(0, cites={"douyin": 4}, cite_n=4)
    useless = ch("douyin", room=200, improved=50, control_room=200, control_improved=50)
    works = ch("baijiahao", room=200, improved=120, control_room=200, control_improved=50)
    plan = make_plan([f], [useless, works], "x")
    it = plan["items"][0]
    assert it["channel"] == "baijiahao" and it["effect_basis"]["learned"]
    # 没有历史时：同一题材适配下按引用结构选
    plan0 = make_plan([f], [ch("douyin"), ch("baijiahao")], "x")
    assert plan0["items"][0]["channel"] == "douyin"


def test_v2_winnable_neutral_by_default_and_raises_need():
    """v2：无推荐理由数据（winnable=0.5）时 need 与 v1 完全相同；能写出同行被推荐理由的问题族排前。"""
    a = FamilyIn("a", "A", 0.2, 5, 0.5, {}, 0)
    assert need(a) == (1 - 0.2) * (0.5 + 0.5 * 0.5)
    hi = FamilyIn("hi", "高", 0.2, 5, 0.5, {}, 0, winnable=0.9)
    lo = FamilyIn("lo", "低", 0.2, 5, 0.5, {}, 0, winnable=0.1)
    assert need(hi) > need(a) > need(lo)


def test_unused_capacity_is_explained():
    # Mac：云弦谷产能 抖音2/百家号2 只排了 2 篇 → 计划要写明原因（成对：一个发、一个对照）
    fams = [fam(i) for i in range(4)] + [fam(8, known=0), fam(9, publishable=False)]
    fams[3].in_control = True
    plan = make_plan(fams, [ch("douyin", cap=2), ch("baijiahao", cap=2)], "w")
    u = plan["unused_capacity"]
    assert len(plan["items"]) == 2 and sum(u["channels"].values()) == 2
    assert u["candidates"] == 3 and u["as_controls"] == 1 and "对照" in u["why"]
    assert u["excluded"] == {"not_publishable": 1, "no_data": 1, "in_control": 1}
    full = make_plan([fam(i) for i in range(12)], [ch("douyin", cap=2)], "w")
    assert full["unused_capacity"] is None  # 排满就不写


def test_negative_posterior_is_not_advertised_as_positive_exploration_floor():
    c = ch("test", room=30, improved=0, control_room=30, control_improved=27)
    for sample in (False, True):
        row = make_plan([fam(0)], [c], "bad", explore=sample)["items"][0]
        assert row["effect_mean"] < 0
        assert row["effect_weight"] == 0.01
        assert row["value"] > 0
