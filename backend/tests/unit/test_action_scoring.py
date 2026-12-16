from geo.actions.scoring import ActionInput, effort_E, fingerprint, score_action


def A(minutes, **kw):
    d = {
        "kind": "update_page",
        "target": "https://x.com/s",
        "cluster": "c",
        "B": 0.8,
        "G": 0.8,
        "C": 0.8,
        "U": 0.8,
        "L": 0.8,
    }
    d.update(kw)
    return ActionInput(active_minutes=minutes, **d)


def test_effort_units_match_spec_examples():
    assert effort_E(15) == 0.5 and effort_E(90) == 3.0 and effort_E(0) == 0


def test_same_value_lower_effort_ranks_higher_and_numbers():
    fast, slow = score_action(A(15)), score_action(A(90))
    assert fast.score == round(100 * 0.8 / 1.5, 2) and slow.score == round(100 * 0.8 / 4, 2)
    assert fast.score > slow.score


def test_reference_changes_rank_explainably():
    # 换参考工时：分数变化但相对顺序可解释（工时越长惩罚越大）
    for ref in (30, 60):
        assert score_action(A(15), ref).score > score_action(A(90), ref).score


def test_missing_minutes_uses_prior_and_is_flagged():
    s = score_action(
        ActionInput(kind="fix_meta", target="t", cluster="c", B=1, G=1, C=1, U=1, L=None)
    )
    assert s.minutes == 10 and s.minutes_estimated and s.L_estimated


def test_fingerprint_dedup_ignores_scheme_www_trailing_slash():
    a = fingerprint("s1", "fix_meta", "https://www.x.com/a/", "title")
    assert a == fingerprint("s1", "fix_meta", "http://x.com/a", "TITLE")
    assert a != fingerprint("s1", "fix_meta", "https://x.com/b", "title")
