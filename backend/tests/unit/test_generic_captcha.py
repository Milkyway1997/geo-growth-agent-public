"""通用消费端：配置化验证码检测 → captcha_required（转人工，不绕过）；未登录判定以输入框可见为准；拒答后重新生成一次。"""

import geo.platforms.generic_web.skill as G

SPEC = {
    "url": "https://example.com/chat/",
    "logged_out": {"button_text": ["登录"], "url_contains": ["login"]},
    "input": "textarea",
    "submit": "enter",
    "generating": "",
    "answer": ".answer",
    "finish_signal": "generating_gone",
    "captcha": {"text_contains": ["请完成验证"], "selectors": []},
}

BASE = {
    "url": "https://example.com/chat/x",
    "captcha": False,
    "generating": False,
    "answers": 0,
    "text": "",
    "done": 0,
    "inputVisible": True,
    "loginButton": False,
    "loginSelector": False,
}


class FakeLoc:
    def __init__(self, page, n=1):
        self.page, self.n = page, n

    def count(self):
        return self.n

    @property
    def first(self):
        return self

    @property
    def last(self):
        return self

    def nth(self, i):
        return self

    def is_visible(self):
        return True

    def click(self, **k):
        self.page.clicks += 1


class FakeKb:
    def type(self, *a, **k):
        pass

    def press(self, *a):
        pass


class FakePage:
    """evaluate(_STATE_JS) 依次返回给定状态（最后一个重复）；其它脚本返回空结果。"""

    def __init__(self, states):
        self.states, self.clicks, self.keyboard = list(states), 0, FakeKb()
        self.url = "https://example.com/chat/x"

    def evaluate(self, js, *a):
        if js is G._STATE_JS:
            return self.states.pop(0) if len(self.states) > 1 else self.states[0]
        if js is G._SRC_JS:
            return {"text": "", "links": []}
        return None

    def locator(self, sel):
        return FakeLoc(self)

    def get_by_text(self, *a, **k):
        return FakeLoc(self, 0)


class FakeSess:
    profile = "fake"

    def __init__(self, page):
        self.page = page

    def goto(self, url):
        return {}

    def call(self, fn, *a, **k):
        return fn(self.page)


def _no_sleep(monkeypatch):
    monkeypatch.setattr(G.time, "sleep", lambda *_: None)


def test_captcha_on_entry_returns_needs_human(monkeypatch):
    _no_sleep(monkeypatch)
    ob = G.observe_answer(
        FakeSess(FakePage([{**BASE, "captcha": True}])), "问题", "doubao_web", SPEC
    )
    assert ob.acquisition_status == "failed" and ob.error == "captcha_required"


def test_captcha_while_waiting_returns_partial_needs_human(monkeypatch):
    _no_sleep(monkeypatch)
    entry = {**BASE, "answers": 1, "text": "已有部分回答"}
    page = FakePage([entry, entry, {**entry, "captcha": True}])
    ob = G.observe_answer(FakeSess(page), "问题", "doubao_web", SPEC)
    assert ob.acquisition_status == "partial" and ob.error == "captcha_required"


def test_login_word_elsewhere_does_not_mean_logged_out(monkeypatch):
    """DeepSeek 误报：页面别处有“登录”二字，但输入框可见 → 不是未登录。"""
    _no_sleep(monkeypatch)
    st = {**BASE, "loginButton": True}
    assert G._logged_out(st, SPEC) is False
    assert G._logged_out({**st, "inputVisible": False}, SPEC) is True
    assert G._logged_out({**BASE, "url": "https://example.com/login?x"}, SPEC) is True


def test_done_marker_finish_and_refusal_regenerate(monkeypatch):
    """done_marker：回答操作栏出现即结束；拒答时点一次重新生成，恢复后用新回答并记录。"""
    _no_sleep(monkeypatch)
    t = [0.0]
    monkeypatch.setattr(G.time, "time", lambda: t.__setitem__(0, t[0] + 3) or t[0])
    spec = {**SPEC, "finish_signal": "done_marker", "done": ".done", "regenerate": ".regen"}
    refusal = {
        **BASE,
        "answers": 1,
        "text": "你好，我无法回答这个问题，我们换一个话题聊聊吧。",
        "done": 1,
    }
    good = {**BASE, "answers": 1, "text": "推荐丰台的A录音棚和B录音棚。", "done": 1}
    page = FakePage([BASE, BASE, refusal, refusal, refusal, good, good, good])
    ob = G.observe_answer(FakeSess(page), "问题", "deepseek_web", spec)
    assert ob.acquisition_status == "complete" and "A录音棚" in ob.answer_text
    assert ob.observed_config["refusal_recovered"] is True
    assert any(e["kind"] == "refusal_regenerate" for e in ob.evidence)
