"""D-CDP-2 修正语义回归：点「登录」后等两个结果之一再分支。

实勘结论（CDP 只读探针 data/scout/cdp-probe-portal-watch.json，2026-12-01）：
**门户 `/` 是公开首页，有有效会话也不自动跳转**（停 30s URL 不动、「登录」一直可见）。
点「登录」入口时税局检查会话：有效 → 直接落 `/loginb/`（登录后首页）；无效 → tpass 账密页。
所以 27562ad 在 `/` 上轮询 is_logged_in() 永远 False（白等 15s 后仍误点）——本文件
按新语义重写：(a)(a2)(a3) 分支三态 + (b)(c)(d) 保留。

全部假 Playwright 替身，不启动浏览器、不碰 data/browser-profile/、不读真实 settings.yaml。
"""
from __future__ import annotations

import pytest
from playwright.sync_api import TimeoutError as PWTimeout

from bot import config as C

ENTITY = {
    "entity_id": "x1", "name": "示例物流有限公司", "tax_id": "91440400MADEMO0001",
    "username": "u", "password_key": "k", "is_default": True, "finance_open_ids": ["ou_fin"],
}
TPASS_URL = "https://tpass.guangdong.chinatax.gov.cn/login"
LOGINB_URL = "https://etax.guangdong.chinatax.gov.cn:8443/loginb/"


class _FakeKeyboard:
    def press(self, *a, **k):
        pass


class _FakeFirst:
    def __init__(self, page, selector):
        self._page, self._selector = page, selector

    @property
    def first(self):
        return self

    last = first

    def click(self, **kw):
        self._page.actions.append(f"click:{self._selector}")

    def fill(self, v):
        pass

    def type(self, t, delay=0):
        pass

    def wait_for(self, **k):
        pass

    def inner_text(self):
        return ""


class _FakeLocator:
    def __init__(self, page, selector):
        self._page, self._selector = page, selector

    def filter(self, **k):
        return self

    first = property(lambda self: _FakeFirst(self._page, self._selector))
    last = first

    def count(self):
        return 1


class _FakePage:
    def __init__(self, url="", wait_for_url_fail=False):
        self.actions: list = []
        self.url = url
        self.keyboard = _FakeKeyboard()
        self.wait_for_url_fail = wait_for_url_fail
        self.wait_for_url_calls: list = []
        self.gotos: list = []

    def goto(self, url, **kw):
        self.gotos.append(url)
        self.actions.append(f"goto:{url}")

    def locator(self, selector):
        return _FakeLocator(self, selector)

    def wait_for_timeout(self, ms):
        pass

    def wait_for_url(self, pattern, **kw):
        self.wait_for_url_calls.append((getattr(pattern, "pattern", str(pattern)), kw))
        self.actions.append("wait_for_url")
        if self.wait_for_url_fail:
            raise PWTimeout("Page.wait_for_url: Timeout exceeded")

    def wait_for_load_state(self, *a, **k):
        pass

    def content(self):
        return "<html></html>"


def _settings(tmp_path, **tax_over) -> dict:
    s = C._deep_merge(C.DEFAULTS, {
        "entities": [dict(ENTITY)],
        "feishu": {},
        "bitable": {"enabled": False},
    })
    s["paths"]["data_dir"] = str(tmp_path / "data")
    tax = dict(s["tax"])
    tax.update(tax_over)
    s["tax"] = tax
    return s


def _session(tmp_path, page, monkeypatch, settings=None):
    import bot.tax_session as ts

    s = settings if settings is not None else _settings(tmp_path)
    sess = ts.TaxSession(s, dict(ENTITY))
    sess.page = page
    shots: list = []
    sess.screenshot = lambda name: shots.append(name) or f"<shot:{name}>"
    sess.dismiss_notice = lambda: False
    monkeypatch.setattr(ts.secrets, "require_secret", lambda key: "fake-password")
    return sess, shots


# ---------------------------------------------------------------------------
# (a) 点「登录」→ 落 /loginb/（会话被认出）→ 直接确认，不填账密
# ---------------------------------------------------------------------------
def test_a_entry_click_lands_loginb_session_recognized(tmp_path, monkeypatch):
    page = _FakePage(url=LOGINB_URL)          # 点完入口后页面落在 /loginb/
    sess, _ = _session(tmp_path, page, monkeypatch)
    states = iter([False, False, True])       # 前置判 / goto 后判 / 落地后判
    sess.is_logged_in = lambda: next(states, True)
    fill_calls: list = []
    sess._fill_login_form = lambda *a, **k: fill_calls.append(a)

    res = sess.ensure_logged_in(code_provider=lambda e, m: "000000")

    assert res.ok is True and res.reason == "already logged in"
    assert any("session recognized" in s for s in res.steps), f"steps 缺 session recognized: {res.steps}"
    assert fill_calls == [], "会话被认出时绝不该填账密"
    assert any(a.startswith("click:") for a in page.actions), "应点过「登录」入口"


# ---------------------------------------------------------------------------
# (a2) 点「登录」→ 落 tpass（会话无效）→ 照旧填账密
# ---------------------------------------------------------------------------
def test_a2_entry_click_lands_tpass_fills_credentials(tmp_path, monkeypatch):
    page = _FakePage(url=TPASS_URL)
    sess, _ = _session(tmp_path, page, monkeypatch)
    sess.is_logged_in = lambda: False
    sess._solve_slider_if_present = lambda: False
    fill_calls: list = []
    sess._fill_login_form = lambda *a, **k: fill_calls.append(a)
    states = iter(["sms", "logged_in"])
    sess._classify_post_login = lambda: next(states, "logged_in")

    res = sess.ensure_logged_in(code_provider=lambda e, m: "487199")

    assert res.ok is True
    assert any("login page ready (tpass)" in s for s in res.steps), res.steps
    assert fill_calls, "tpass 路径应填账密"


# ---------------------------------------------------------------------------
# (a3) 点「登录」→ 落 /loginb/ 但确认不了登录态 → LoginError + 截图
# ---------------------------------------------------------------------------
def test_a3_entry_click_lands_loginb_but_not_confirmed(tmp_path, monkeypatch):
    page = _FakePage(url=LOGINB_URL)
    sess, shots = _session(tmp_path, page, monkeypatch)
    sess.is_logged_in = lambda: False          # 落地后也确认不了

    with pytest.raises(Exception) as ei:
        sess.ensure_logged_in(code_provider=lambda e, m: "000000")

    import bot.tax_session as ts
    assert isinstance(ei.value, ts.LoginError)
    assert "login-redirect-timeout" in str(ei.value)
    assert "login-redirect-timeout" in shots


# ---------------------------------------------------------------------------
# (c) wait_for_url 超时（两个结果都没来）→ LoginError，不裸抛
# ---------------------------------------------------------------------------
def test_c_wait_for_url_timeout_raises_login_error(tmp_path, monkeypatch):
    page = _FakePage(wait_for_url_fail=True)
    sess, shots = _session(tmp_path, page, monkeypatch)
    sess.is_logged_in = lambda: False

    with pytest.raises(Exception) as ei:
        sess.ensure_logged_in(code_provider=lambda e, m: "000000")

    import bot.tax_session as ts
    assert isinstance(ei.value, ts.LoginError)
    assert not isinstance(ei.value, PWTimeout)
    assert ei.value.__cause__ is not None and isinstance(ei.value.__cause__, PWTimeout)
    assert "login-redirect-timeout" in shots


# ---------------------------------------------------------------------------
# (d) portal_settle_timeout_sec 未配置 → 代码默认 30s，不崩；超时值落到 wait_for_url
# ---------------------------------------------------------------------------
def test_d_default_settle_timeout_30s(tmp_path, monkeypatch):
    s = _settings(tmp_path)
    assert s["tax"]["portal_settle_timeout_sec"] == 30, "DEFAULTS 应为 30"
    page = _FakePage(url=LOGINB_URL)
    sess, _ = _session(tmp_path, page, monkeypatch, settings=s)
    states = iter([False, False, True])
    sess.is_logged_in = lambda: next(states, True)

    res = sess.ensure_logged_in(code_provider=lambda e, m: "000000")

    assert res.ok is True
    assert page.wait_for_url_calls, "应调过 wait_for_url"
    pat, kw = page.wait_for_url_calls[0]
    assert kw.get("timeout") == 30000, f"默认超时应为 30s，实际 {kw}"
    assert "tpass" in pat and "loginb" in pat, f"应同时等两个结果之一，实际 pattern: {pat}"


# ---------------------------------------------------------------------------
# 前置检查：当前页已是登录后首页 → 不导航、不点入口
# ---------------------------------------------------------------------------
def test_precheck_already_logged_in_no_navigation(tmp_path, monkeypatch):
    page = _FakePage(url=LOGINB_URL)
    sess, _ = _session(tmp_path, page, monkeypatch)
    sess.is_logged_in = lambda: True          # 第一判就 True（CDP 标签停在 /loginb/）

    res = sess.ensure_logged_in(code_provider=lambda e, m: "000000")

    assert res.ok is True and res.reason == "already logged in"
    assert page.gotos == [], "前置命中不应 goto 门户"
    assert not any(a.startswith("click:") for a in page.actions), "不应点登录入口"
    assert page.wait_for_url_calls == []
