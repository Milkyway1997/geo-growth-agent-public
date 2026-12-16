from geo.seo.change import ExpectedOutcome, Snapshot, verify_and_recover


def mk():
    remote = {"title": "新标题", "robots.txt": "Allow: /", "body": "别人刚改的内容"}
    snap = Snapshot("https://x.com/a", {"title": "旧标题", "robots.txt": "Allow: /"})
    return remote, snap


def test_verified_no_restore():
    remote, snap = mk()
    calls = []
    r = verify_and_recover(
        snap,
        ExpectedOutcome("t", {"title": lambda v: v == "新标题"}),
        remote.get,
        lambda p, v: calls.append(p),
    )
    assert r.status == "verified" and not calls


def test_only_failed_part_restored_others_untouched():
    remote, snap = mk()
    remote["robots.txt"] = "Disallow: /"  # 误改
    exp = ExpectedOutcome(
        "t", {"title": lambda v: v == "新标题", "robots.txt": lambda v: v == "Allow: /x"}
    )
    r = verify_and_recover(snap, exp, remote.get, lambda p, v: remote.__setitem__(p, v))
    assert (
        r.mismatched == ["robots.txt"]
        and r.restored == ["robots.txt"]
        and r.status == "failed_restored"
    )
    assert remote["title"] == "新标题" and remote["body"] == "别人刚改的内容"  # 不动其他部分


def test_missing_snapshot_part_not_guessed():
    remote, snap = mk()
    r = verify_and_recover(
        snap, ExpectedOutcome("t", {"body": lambda v: False}), remote.get, lambda p, v: None
    )
    assert r.status == "failed_restore_incomplete" and r.unrestored == ["body"]


def test_same_field_changed_by_others_not_overwritten():
    remote = {"title": "别人后来改的标题"}
    snap = Snapshot("u", {"title": "旧标题"})
    exp = ExpectedOutcome(
        "u", {"title": lambda v: v == "目标标题"}, written={"title": "本次写入的标题"}
    )
    r = verify_and_recover(snap, exp, remote.get, lambda p, v: remote.__setitem__(p, v))
    assert r.changed_by_others == ["title"] and remote["title"] == "别人后来改的标题"
