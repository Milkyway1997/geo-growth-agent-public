"""Agent 发布的编辑器核对：复选框类 AI 声明按选项文字认勾选态；核对失败说明哪一项不一致（不含内容）。

真实 Chromium 渲染本地合成页面，不连任何平台。
"""

import pytest

from geo.publish import agent
from geo.runners import browser

LABEL = "采用AI生成内容"

CHECKED = {
    # 组件库常见写法：label 包住 input 和文字，勾选态写在类名上
    "wrapper_class": (
        '<label class="cheetah-checkbox-wrapper cheetah-checkbox-wrapper-checked">'
        '<span class="cheetah-checkbox cheetah-checkbox-checked"><input type="checkbox" class="cheetah-checkbox-input">'
        "</span><span>采用AI生成内容</span></label>"
    ),
    # 原生 input 已勾选，文字在旁边的 span
    "native_sibling": '<div class="row"><input type="checkbox" checked><span>采用AI生成内容</span></div>',
    # label for=
    "label_for": '<input id="ai" type="checkbox" checked><label for="ai">采用AI生成内容</label>',
    # 选项文字被拆成几段（中间有加粗）
    "split_text": (
        '<label class="c-checkbox-wrapper"><span class="c-checkbox c-checkbox-checked"></span>'
        "<span>采用<b>AI</b>生成内容（了解详情）</span></label>"
    ),
    # 无 input 的自绘复选框，aria-checked
    "aria": '<div role="checkbox" aria-checked="true"><span>采用 AI 生成内容</span></div>',
}
UNCHECKED = {
    "wrapper_class": (
        '<label class="cheetah-checkbox-wrapper"><span class="cheetah-checkbox">'
        '<input type="checkbox" class="cheetah-checkbox-input"></span><span>采用AI生成内容</span></label>'
    ),
    "unchecked_class": '<label class="x-checkbox x-checkbox-unchecked"><span>采用AI生成内容</span></label>',
    # 别的选项勾上了，我们的没勾：同一块表单里有两个复选框，不能把别人的勾选算到声明头上
    "neighbour_checked": (
        '<div class="form"><label><input type="checkbox" checked><span>原创声明</span></label>'
        '<label><input type="checkbox"><span>采用AI生成内容</span></label></div>'
    ),
    "block_with_one_checked": (
        '<div class="form"><input type="checkbox" checked><span>允许转载</span>'
        "<p>采用AI生成内容</p></div>"
    ),
    # 只是说明文字，附近没有复选框
    "text_only": "<p>采用AI生成内容</p>",
    "hidden": '<label style="visibility:hidden"><input type="checkbox" checked><span>采用AI生成内容</span></label>',
}


@pytest.fixture(scope="module")
def page(tmp_path_factory):
    old = browser.PROFILES_DIR
    browser.PROFILES_DIR = tmp_path_factory.mktemp("profiles")
    sess = browser.BrowserSession("synthetic-label", headless=True)
    yield sess
    sess.close()
    browser.PROFILES_DIR = old


def _checked(page, markup: str) -> bool:
    page.call(lambda p: p.set_content(markup))
    return page.call(lambda p: p.evaluate(agent._LABEL_CHECKED_FN, LABEL)) is True


@pytest.mark.parametrize("name", sorted(CHECKED))
def test_checkbox_label_is_recognised_when_checked(page, name):
    assert _checked(page, CHECKED[name])


@pytest.mark.parametrize("name", sorted(UNCHECKED))
def test_checkbox_label_is_not_confused_with_neighbours_or_text(page, name):
    assert not _checked(page, UNCHECKED[name])


SPEC = {
    "title": {"selector": "#t"},
    "body": {"selector": "#b"},
    "images": {"done_selector": ".file"},
    "ai_label": {"checked_label": LABEL},
}
DATA = {"title": "示例标题", "text": "第一段\n第二段", "files": ["a", "b"]}
FORM = (
    '<input id=t value="示例标题"><div id=b><p>第一段</p><p>第二段</p></div>'
    "<i class=file></i><i class=file></i>"
)


def test_final_check_uses_checkbox_label_and_reports_only_shape(page):
    page.call(lambda p: p.set_content(FORM + CHECKED["wrapper_class"]))
    assert agent._matches(page, SPEC, DATA, True)
    page.call(lambda p: p.set_content(FORM + UNCHECKED["wrapper_class"]))
    assert not agent._matches(page, SPEC, DATA, True)
    assert agent._mismatch(page, SPEC, DATA, True)["failed"] == ["label"]
    # 正文多了一个字符、少一张图：说出是哪两项，带长度/张数，不带内容
    page.call(
        lambda p: p.set_content(
            '<input id=t value="示例标题"><div id=b><p>第一段}</p><p>第二段</p></div>'
            "<i class=file></i>" + CHECKED["wrapper_class"]
        )
    )
    detail = agent._mismatch(page, SPEC, DATA, True)
    assert detail["failed"] == ["body", "images"]
    assert detail["body_len"] == [7, 8] and detail["images"] == [2, 1]
    assert "第一段" not in str(detail)


def test_existing_draft_says_which_field_without_content(page):
    spec = {**SPEC, "resume_prompt": {"text_contains": ["你还有上次未发布的图文"]}}
    page.call(lambda p: p.set_content('<input id=t value=""><div id=b>旧正文</div>'))
    st = agent._state(page, spec)
    assert st["existing_draft"] and st["draft_parts"] == ["body"] and "旧正文" not in str(st)
    page.call(lambda p: p.set_content("<input id=t><div id=b></div><p>你还有上次未发布的图文</p>"))
    assert agent._state(page, spec)["draft_parts"] == ["resume_prompt"]
    page.call(lambda p: p.set_content("<input id=t><div id=b></div>"))
    st = agent._state(page, spec)
    assert not st["existing_draft"] and st["draft_parts"] == []


def test_checkbox_label_counts_as_configured_check():
    assert agent._label_check({"checked_label": LABEL})
    assert not agent._label_check({"checked_selector": "", "text": [LABEL]})
    spec = agent.spec_for("baijiahao", fresh=True)
    assert agent._label_check(spec["ai_label"])
