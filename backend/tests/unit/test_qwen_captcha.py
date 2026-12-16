"""千问页面出现滑块安全验证时：返回 captcha_required（转人工），不继续自动操作。"""

import geo.platforms.qwen_web.skill as Q


class FakeSess:
    def __init__(self, states):
        self.states = list(states)
        self.sent = []

    def goto(self, url):
        return {}

    def call(self, fn, timeout=60):
        state = self.states.pop(0)
        return state


def test_captcha_on_entry_returns_needs_human(monkeypatch):
    monkeypatch.setattr(Q.time, "sleep", lambda *_: None)
    sess = FakeSess(
        [{"loggedOut": False, "captcha": True, "account": "Qwen1", "mode": "Qwen-快速"}]
    )
    ob = Q.observe_answer(sess, "测试问题")
    assert ob.acquisition_status == "failed" and ob.error == "captcha_required"
