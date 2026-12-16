"""Synthetic disclosure controls and public-page evidence. Never navigate away from local HTML."""

import pytest

from geo.publish import agent, manual
from geo.runners.browser import BrowserSession

from .test_agent_fencing import editor, run  # noqa: F401

LABEL = "采用AI生成内容"
FORM = '<input id="title" value="Sample"><div id="body">An example</div>'
DATA = {"title": "Sample", "text": "An example", "files": []}


def spec(**label):
    return {"title": {"selector": "#title"}, "body": {"selector": "#body"}, "ai_label": label}


@pytest.fixture(scope="module")
def page():
    session = BrowserSession("synthetic-declarations", headless=True)
    try:
        yield session
    finally:
        session.close()


def load(page, markup):
    page.call(lambda p: p.set_content(FORM + markup))


@pytest.mark.parametrize(
    "markup",
    [
        "<input type=checkbox id=a checked><label for=a>未采用AI生成内容</label>",
        "<label><input type=checkbox checked>不<span>采用AI生成内容</span></label>",
        "<div role=checkbox aria-checked=true>没有采用 AI 生成内容</div>",
        "<label><input type=checkbox checked>采用AI生成内容？</label>",
        "<input type=radio id=a checked><label for=a>采用AI生成内容</label>",
        (
            "<label><input type=checkbox checked>采用AI生成内容</label>"
            "<label><input type=checkbox>采用 AI 生成内容</label>"
        ),
        (
            "<label><input type=checkbox checked>采用AI生成内容</label>"
            "<label><input type=checkbox checked>未采用AI生成内容</label>"
        ),
        '<div role=checkbox aria-checked=false class="checkbox-checked">采用AI生成内容</div>',
        "<input id=c hidden type=checkbox checked><label for=c>采用AI生成内容</label>",
        "<label aria-checked=false><input type=checkbox checked>采用AI生成内容</label>",
        "<label aria-hidden=true><input type=checkbox checked>采用AI生成内容</label>",
        "<div><input type=checkbox checked><span>AI</span><span>采用AI生成内容</span></div>",
    ],
)
def test_ambiguous_checkbox_never_confirms_submission(page, markup, monkeypatch):
    load(page, markup)
    cfg = spec(checked_label=LABEL)
    monkeypatch.setattr(agent, "_click", lambda *args: False)
    assert not agent._ai_label(page, cfg)["ok"]
    assert not agent._matches(page, cfg, DATA, True)
    assert agent._mismatch(page, cfg, DATA, True)["failed"] == ["label"]


@pytest.mark.parametrize(
    ("label", "markup"),
    [
        ({"checked_text": LABEL}, "<div>未采用AI生成内容</div>"),
        ({"checked_text": LABEL}, "<p>未选择<span>采用AI生成内容</span></p>"),
        ({"checked_text": LABEL}, "<p>不<span>采用AI生成内容</span></p>"),
        ({"checked_text": LABEL}, "<label><input type=checkbox>采用AI生成内容</label>"),
        ({"checked_text": LABEL}, "<p><span>采用AI生成内容</span>：否</p>"),
        ({"checked_text": LABEL}, "<div><input type=radio><span>采用AI生成内容</span></div>"),
        ({"checked_text": LABEL}, "<div contenteditable=true>采用AI生成内容</div>"),
        ({"checked_text": LABEL}, "<span>采用AI生成内容</span><span>采用AI生成内容</span>"),
        ({"checked_selector": ".flag"}, "<input type=checkbox class=flag>"),
        ({"checked_selector": ".flag"}, "<label class=flag><input type=checkbox>AI</label>"),
        ({"checked_selector": ".flag"}, "<span hidden class=flag>Applied</span>"),
        ({"checked_selector": ".flag"}, "<span class=flag>A</span><span class=flag>B</span>"),
    ],
)
def test_initial_and_final_checks_require_one_visible_positive_signal(
    page, label, markup, monkeypatch
):
    load(page, markup)
    cfg = spec(**label)
    monkeypatch.setattr(agent, "_click", lambda *args: False)
    assert not agent._ai_label(page, cfg)["ok"]
    assert not agent._matches(page, cfg, DATA, True)


@pytest.mark.parametrize(
    ("label", "positive", "replacement"),
    [
        (
            {"checked_label": LABEL},
            "<label><input checked type=checkbox>采用 AI 生成内容</label>",
            "<label><input checked type=checkbox>未采用 AI 生成内容</label>",
        ),
        ({"checked_text": LABEL}, "<span>采用AI生成内容</span>", "<span>不采用AI生成内容</span>"),
        (
            {"checked_selector": ".flag"},
            "<input type=checkbox checked class=flag>",
            "<input type=checkbox class=flag>",
        ),
    ],
)
def test_changed_declaration_is_checked_again_before_submission(page, label, positive, replacement):
    cfg = spec(**label)
    load(page, positive)
    assert agent._ai_label(page, cfg)["already"]
    assert agent._matches(page, cfg, DATA, True)
    load(page, replacement)
    assert not agent._matches(page, cfg, DATA, True)


@pytest.mark.parametrize(
    "text",
    [
        "作者声明：未采用AI生成内容",
        "不含 AI 生成内容",
        "作者声明：内容并非由AI生成",
        "人工智能生成：否",
        "AI生成内容？",
        "如何识别 AI 生成内容",
        "未使用 AI 辅助创作",
    ],
)
def test_negation_or_discussion_is_not_a_public_disclosure(text):
    assert not manual.label_visible(text)


@pytest.mark.parametrize(
    "text",
    [
        "作者声明：内容由 AI 生成",
        "示例正文 作者声明：作品含AI生成内容",
        "AI 辅助创作",
        "人工智能生成",
    ],
)
def test_public_positive_labels_remain_recognisable(text):
    assert manual.label_visible(text)


ARTICLE = "A synthetic example of local storage. Further experiments require independent testing."


def read_page(text):
    def fetch(_):
        return {"ok": True, "status_code": 200, "text": text, "title": "Example", "via": "fixture"}

    return manual.readback("/fixture", "Example", ARTICLE, fetchers=(fetch,), want_label=True)


@pytest.mark.parametrize(
    "notice",
    [
        "扫码登录后查看全文",
        "验证码登录后查看全文",
        "密码登录后查看完整内容",
        "扫码登录后可见",
        "扫码登录后才可查看正文",
        "扫码登录后解锁全文",
        "扫码登录后继续阅读",
        "扫码登录 后 查看全文",
        "请先登录",
    ],
)
def test_access_wall_wins_over_a_matching_preview_and_comment_overlay(notice):
    page = read_page(f"登录后查看更多评论 {ARTICLE[:39]} {notice}")
    assert page["result"] == "pending" and page["login_wall"]


def test_nonblocking_comment_overlay_is_not_a_wall_or_proof_of_disclosure():
    page = read_page(f"扫码登录 登录后查看更多精彩评论 {ARTICLE} 作者声明：未采用AI生成内容")
    assert page["result"] == "passed" and page["ai_label_visible"] is False
    assert read_page("登录后查看更多评论")["result"] == "pending"


@pytest.mark.parametrize("required", [True, False])
def test_editor_change_during_intent_commit_prevents_click(editor, monkeypatch, required):  # noqa: F811
    if not required:
        from .test_agent_fencing import change

        change(editor.item, "declaration_status")

    def lose_label(session, spec, material, required):
        was_checked = session.matches
        session.matches = False
        return was_checked

    monkeypatch.setattr(agent, "_matches", lose_label)
    result = run(editor)
    assert result["status"] == "paused" and result["reason"] == "editor_mismatch"
    assert result["phase"] not in {"committing", "committed"}
    assert not editor.actions


def test_single_unchecked_option_can_be_confirmed(page):
    load(page, "<label><input type=checkbox>采用AI生成内容</label>")
    cfg = spec(checked_label=LABEL, text=[LABEL])
    assert agent._ai_label(page, cfg)["verified"]
    assert agent._matches(page, cfg, DATA, True)


def test_unchecked_custom_widget_is_actionable_but_mixed_state_is_not(page):
    load(page, "<div role=checkbox aria-checked=false>采用AI生成内容</div>")
    cfg = spec(checked_label=LABEL, text=[LABEL])
    page.call(
        lambda p: p.locator("[role=checkbox]").evaluate(
            """el => el.onclick = () => el.setAttribute("aria-checked", "true")"""
        )
    )
    assert agent._ai_label(page, cfg)["verified"]
    page.call(
        lambda p: p.locator("[role=checkbox]").evaluate(
            """el => el.setAttribute("aria-checked", "mixed")"""
        )
    )
    assert not agent._ai_label(page, cfg)["ok"]
    assert not agent._matches(page, cfg, DATA, True)


def test_diagnostic_fields_are_allowlisted():
    assert agent._safe_mismatch(
        {
            "failed": ["title", "untrusted", {}, False],
            "images": [2, 1],
            "body_len": ["other", 0],
            "title_len": [0, True],
            "extra": "unsafe",
        }
    ) == {"failed": ["title"], "images": [2, 1]}
