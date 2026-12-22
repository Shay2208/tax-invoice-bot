# -*- coding: utf-8 -*-
"""W-CAP22 步骤 2：退出登录 logout() / abort_login()（纯替身，不碰 9222）。

按设计 §2.4 L0–L7 与定标（2026-12-08：无确认框、落点门户 /、SSO 已清）：
确认框两态 / 落点两态与超时 / L6 复核 probe / L6 不过重试一次 / L7 清 cookie 兜底 /
两次不过 LogoutFailed / menu_logout 未定标零动作 / L5 关新开标签不误伤 / abort_login 两态。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from bot import config as C
from bot.tax_session import LogoutFailed, TaxSession

PORTAL = "https://etax.guangdong.chinatax.gov.cn:8443/"
LOGINB = "https://etax.guangdong.chinatax.gov.cn:8443/loginb/"
HOVER_CAND = {"t": "**敏", "cx": 1811, "cy": 2, "x": 1811, "y": 2, "w": 29, "h": 56}


class FakeMouse:
    def __init__(self, page):
        self._page = page

    def move(self, x, y):
        self._page.actions.append(("move", x, y))


class FakeLoc:
    first = property(lambda self: self)

    def __init__(self, page, sel, has_text=None):
        self._page, self._sel, self._has_text = page, sel, has_text

    def filter(self, **kw):
        return FakeLoc(self._page, self._sel, kw.get("has_text"))

    def wait_for(self, state="visible", timeout=None):
        if self._sel == ".el-message-box" and not self._page.confirm_visible:
            raise TimeoutError("confirm box not visible")
        self._page.actions.append(("waitfor", self._sel, self._has_text))

    def click(self, timeout=None, **k):
        self._page.actions.append(("click", self._sel, self._has_text))
        # 定标：点「退出登录」即跳转（<1s）
        if self._sel == "span.grBtnTitle" and self._has_text == "退出登录":
            land = self._page.landing_urls.pop(0) if self._page.landing_urls else None
            if land is not None:
                self._page.url = land


class FakePage:
    def __init__(self, url=LOGINB, hover=True, confirm_visible=False,
                 landing_urls=None):
        self.url = url
        self.hover_cands = [HOVER_CAND] if hover else []
        self.confirm_visible = confirm_visible
        self.landing_urls = list(landing_urls if landing_urls is not None else [PORTAL])
        self.actions = []
        self.goto_urls = []
        self.closed = False
        self.mouse = FakeMouse(self)

    def evaluate(self, js, *a, **k):
        return list(self.hover_cands) if "innerWidth" in js else ""

    def wait_for_timeout(self, ms):
        self.actions.append(("wait", ms))

    def locator(self, sel):
        return FakeLoc(self, sel)

    def goto(self, url, **k):
        self.goto_urls.append(url)
        self.url = url

    def close(self):
        self.closed = True


def make_sess(page, *, goto_home_out="loginb", probe=(False,), extra_pages=(),
              cdp=True, sel=None):
    tax = {"portal_url": PORTAL, "logout_land_timeout_sec": 1}
    s = C._deep_merge(C.DEFAULTS, {"tax": tax, "bitable": {"enabled": False}})
    sess = SimpleNamespace(
        settings=s, tax=s["tax"], page=page,
        sel={"identity_switch": {"menu_logout": {"verified": True,
                                                 "selector": "span.grBtnTitle",
                                                 "text": "退出登录"}},
             "logout": {"confirm_box": {"selector": ".el-message-box"},
                        "confirm_primary": {"selector": ".el-message-box__btns .el-button--primary"}}},
        attached_via_cdp=cdp,
        ctx=SimpleNamespace(pages=[page, *extra_pages],
                            clear_cookies=lambda: page.actions.append(("clear_cookies",))),
        screenshot=lambda name=None, **k: f"<shot:{name}>",
        _goto_home_out=goto_home_out, _probe=list(probe))
    if sel is not None:
        sess.sel = sel
    sess.goto_home_calls = []

    def goto_home():
        sess.goto_home_calls.append(1)
        page.actions.append(("goto_home",))
        if goto_home_out == "loginb":
            page.url = LOGINB
        return goto_home_out

    def probe_fresh():
        page.actions.append(("probe",))
        return sess._probe.pop(0) if sess._probe else False

    sess.goto_home = goto_home
    sess.probe_logged_in_fresh_page = probe_fresh
    # SimpleNamespace 不走类 MRO：把 TaxSession 的内部方法绑回替身
    for m in ("_verify_logged_out", "_logout_once", "_close_new_tabs"):
        setattr(sess, m, getattr(TaxSession, m).__get__(sess))
    return sess


def clicks_logout(page):
    return [a for a in page.actions if a[0] == "click" and a[1] == "span.grBtnTitle"]


# ---- 正常路径 ----

def test_1_logout_ok_no_confirm_box():
    """L1–L6 全绿：悬停点退出 → 无确认框（两态）→ 落点门户 → probe=False。"""
    page = FakePage()
    sess = make_sess(page, probe=(False,))
    assert TaxSession.logout(sess) is True
    assert len(clicks_logout(page)) == 1
    assert ("click", ".el-message-box__btns .el-button--primary", None) not in page.actions
    assert ("waitfor", ".el-message-box__btns .el-button--primary", None) not in page.actions
    assert ("probe",) in page.actions
    assert page.goto_urls[-1] == PORTAL          # L5 工作页回门户 /


def test_2_confirm_box_two_states_confirmed():
    """L3 两态：确认框出现了就点主按钮。"""
    page = FakePage(confirm_visible=True)
    sess = make_sess(page, probe=(False,))
    assert TaxSession.logout(sess) is True
    assert ("click", ".el-message-box__btns .el-button--primary", None) in page.actions


def test_3_tpass_already_logged_out_zero_click():
    """L1 goto_home 落 tpass = 已登出：零点击，直接复核。"""
    page = FakePage()
    sess = make_sess(page, goto_home_out="tpass", probe=(False,))
    assert TaxSession.logout(sess) is True
    assert clicks_logout(page) == []


def test_4_landing_timeout_then_retry_ok():
    """L4 第一趟仍停 /loginb 失败 → L7 重试一趟成功（probe=False 收）。"""
    page = FakePage(landing_urls=[LOGINB, PORTAL])
    sess = make_sess(page, probe=(True, False))
    assert TaxSession.logout(sess) is True
    assert len(clicks_logout(page)) == 2         # 重试 L1–L4 一次
    assert ("clear_cookies",) not in page.actions  # 复核过了，不走清 cookie


# ---- 失败路径 ----

def test_5_two_fails_cookies_cleared_then_ok():
    """L7：两趟站点退出复核不过 → 清 cookie → 复核过 = 成功。"""
    page = FakePage(landing_urls=[])
    sess = make_sess(page, probe=(True, True, False))
    assert TaxSession.logout(sess) is True
    assert ("clear_cookies",) in page.actions
    assert len(clicks_logout(page)) == 2


def test_6_two_fails_cookies_still_online_logoutfailed():
    """L7 尽头：清 cookie 后复核仍在线 → LogoutFailed 带截图，零误报成功。"""
    page = FakePage(landing_urls=[])
    sess = make_sess(page, probe=(True, True, True))
    with pytest.raises(LogoutFailed):
        TaxSession.logout(sess)
    assert ("clear_cookies",) in page.actions


def test_7_menu_logout_unverified_zero_action():
    """选择器未定标（verified:false）→ 零动作 LogoutFailed，不碰页面。"""
    page = FakePage()
    sel = {"identity_switch": {"menu_logout": {"verified": False,
                                               "selector": "span.grBtnTitle",
                                               "text": "退出登录"}}}
    sess = make_sess(page, sel=sel)
    with pytest.raises(LogoutFailed):
        TaxSession.logout(sess)
    assert clicks_logout(page) == []
    assert page.actions == [("goto_home",)]      # L1 走了，L2 前拒绝


def test_8_hover_no_candidate_first_attempt_retry_second_ok():
    """L2 候选空 → 本趟失败；重试候选命中 → 成功（不抛）。"""
    page = FakePage(hover=False, landing_urls=[PORTAL, PORTAL])
    sess = make_sess(page, probe=(True, False))
    page.hover_cands = []                        # 第一趟候选空
    results = []

    real_once = TaxSession._logout_once

    def once(self, lsel, steps):
        ok = real_once(self, lsel, steps)
        results.append(ok)
        if not ok:
            page.hover_cands = [HOVER_CAND]      # 第二趟候选出现
        return ok

    sess._logout_once = once.__get__(sess)
    try:
        assert TaxSession.logout(sess) is True
    finally:
        pass
    assert results == [False, True]


# ---- L5 关新开标签 ----

def test_9_closes_only_new_tabs_keeps_work_page():
    page = FakePage()
    old = FakePage()                             # 既有标签
    new = FakePage()                             # 本任务新开
    sess = make_sess(page, probe=(False,), extra_pages=(old, new))
    sess.ctx.pages = [page, old, new]
    before = {id(page), id(old)}
    TaxSession._close_new_tabs(sess, before)
    assert new.closed is True
    assert page.closed is False and old.closed is False


# ---- abort_login ----

def test_10_abort_login_online_calls_logout():
    page = FakePage()
    sess = make_sess(page, probe=(False,))
    calls = []
    sess._verify_logged_out = lambda: calls.append(1) or True
    sess.logout = lambda: calls.append("logout")
    TaxSession.abort_login(sess)
    assert calls == [1, "logout"]


def test_11_abort_login_offline_noop():
    page = FakePage()
    sess = make_sess(page, probe=(False,))
    calls = []
    sess._verify_logged_out = lambda: calls.append(1) or False
    sess.logout = lambda: calls.append("logout")
    TaxSession.abort_login(sess)
    assert calls == [1]                          # 已登出：不调 logout


def test_12_verify_logged_out_non_cdp_falls_back_to_portal_click():
    """非 CDP：复核走门户点「登录」判落点（tpass=已登出）。"""
    page = FakePage()
    sess = make_sess(page, cdp=False)

    def portal_click():
        page.actions.append(("portal_click",))
        return "tpass"

    sess._portal_click_login = portal_click
    assert TaxSession._verify_logged_out(sess) is False
    assert ("portal_click",) in page.actions
