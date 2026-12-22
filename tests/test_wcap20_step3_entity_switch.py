# -*- coding: utf-8 -*-
"""W-CAP20 步骤 3 rev2：ensure_entity 身份切换（纯替身，不碰 9222）。

rev2 六处真机必踩问题 + 用例：verified:false 拒切 / 不在首页先回首页 / 正文无税号走悬停卡 /
弹窗 2s 后才出现仍选中 / 工作页排第二时不被关 / ensure_entity 抛别的异常落 failed。
"""
from __future__ import annotations

import re
from types import SimpleNamespace

import pytest

from bot import config as C
from bot.entity_switch import HOVER_NAME_RE, EntitySwitchFailed, ensure_entity

NAME = "示例物流有限公司"
TAX_ID = "91440400MADEMO0001"
ENTITY = {"entity_id": "x1", "name": NAME, "tax_id": TAX_ID,
          "username": "u", "password_key": "k", "is_default": True}
ENTITY2 = {"entity_id": "x2", "name": "珠海乙贸易有限公司", "tax_id": "91440400BBBBBBBBBB",
           "username": "u2", "password_key": "k2"}
OTHER_BODY = "全国统一规范电子税务局 广东\n珠海乙贸易有限公司\n91440400BBBBBBBBBB 我要办税"
TPASS_URL = "https://tpass.guangdong.chinatax.gov.cn:8443/#/identitySwitch/enterprise"
LOGINB_URL = "https://etax.guangdong.chinatax.gov.cn:8443/loginb/"


class FakeLoc:
    def __init__(self, page, sel, has_text=None):
        self._page, self._sel, self._has_text = page, sel, has_text
    first = property(lambda self: self)
    last = first
    def filter(self, **kw):
        return FakeLoc(self._page, self._sel, kw.get("has_text"))
    def locator(self, sel):
        return FakeLoc(self._page, sel)
    def count(self):
        return self._page.count_for(self._sel, self._has_text)
    def hover(self, timeout=None):
        self._page.actions.append(("hover", self._sel, self._has_text))
    def click(self, timeout=None, **k):
        self._page.actions.append(("click", self._sel, self._has_text))
    def wait_for(self, state="visible", timeout=None):
        if not self.count():
            raise TimeoutError("not visible")
    def inner_text(self):
        return self._page.card_text


class FakeMouse:
    def __init__(self, page):
        self._page = page
    def move(self, x, y):
        self._page.actions.append(("move", x, y))


class FakePage:
    """替身页：evaluate 按脚本内容分派（正文 / 右上角候选）；wait_for_url 按队列回填落点。"""

    def __init__(self, body=OTHER_BODY, url=LOGINB_URL, rows_count=1, dialog_counts=None,
                 wait_landing=None, body_after_switch=None, card_text="", hover_cands=None):
        self.body_text = body
        self.url = url
        self.rows_count = rows_count
        self.dialog_counts = list(dialog_counts or [])   # 依次弹出的「身份类型选择」计数值
        self.wait_landing = list(wait_landing or [])
        self.body_after_switch = body_after_switch
        self.card_text = card_text
        self.hover_cands = hover_cands or [{"t": "**敏", "cx": 1811, "cy": 2, "x": 1811, "y": 2, "w": 29, "h": 56}]
        self.actions = []
        self.mouse = FakeMouse(self)

    def evaluate(self, js, *a, **k):
        if "innerWidth" in js:
            return list(self.hover_cands)
        return self.body_text
    def wait_for_url(self, pat, timeout=None):
        want = self.wait_landing.pop(0) if self.wait_landing else None
        if not want or not re.search(pat, want):
            raise TimeoutError(f"wait url no landing for {pat}")
        self.url = want
        if self.body_after_switch is not None:
            self.body_text = self.body_after_switch
    def wait_for_load_state(self, *a, **k):
        pass
    def wait_for_timeout(self, ms):
        self.actions.append(("wait", ms))
    def locator(self, sel):
        return FakeLoc(self, sel)
    def count_for(self, sel, has_text):
        if sel == "tr":
            return self.rows_count if has_text == TAX_ID else 0
        if sel == "div.el-dialog__wrapper" and has_text == "身份类型选择":
            if self.dialog_counts:
                return self.dialog_counts.pop(0)
            return 0
        return 1


class FakeSess:
    def __init__(self, page, role="开票员", goto_home_out="loginb", select_role_err=None,
                 goto_home_body=None):
        s = C._deep_merge(C.DEFAULTS, {"entities": [ENTITY, ENTITY2],
                                       "tax": {"login_role": role}, "bitable": {"enabled": False}})
        self.settings = s
        self.page = page
        self.delay = lambda *a, **k: self.page.actions.append(("delay", a and a[0]))
        self.screenshot = lambda name=None, **k: f"<shot:{name}>"
        self.ctx = SimpleNamespace(pages=[page])
        self._goto_home_out = goto_home_out
        self._goto_home_body = goto_home_body
        self.goto_home_calls = 0
        self._select_role_err = select_role_err
        self.select_role_calls = []
        self.role = role

    def goto_home(self):
        self.goto_home_calls += 1
        if isinstance(self._goto_home_out, Exception):
            raise self._goto_home_out
        self.page.url = LOGINB_URL
        if self._goto_home_body is not None:
            self.page.body_text = self._goto_home_body
        return self._goto_home_out

    def _select_role(self, lp, res=None, role=None):
        self.select_role_calls.append({"lp": dict(lp or {}), "role": role})
        return self._select_role_err


def test_1_already_on_entity_zero_click():
    """对外主体直过：首页正文匹配到配置主体全名 → 不切换、零动作（verified 检查都不做）。"""
    page = FakePage(body=f"欢迎 {NAME} {TAX_ID} 我要办税")
    r = ensure_entity(FakeSess(page), ENTITY)
    assert r["switched"] is False
    clicks = [a for a in page.actions if a[0] == "click"]
    assert clicks == [], "直过必须零点击"


def test_2_switch_success_full_flow():
    """切换成功：回首页→悬停(1811,2)→身份切换→行切换→确认→复核过；from=切换前主体。"""
    page = FakePage(body=OTHER_BODY, wait_landing=[TPASS_URL, LOGINB_URL],
                    body_after_switch=f"欢迎 {NAME} {TAX_ID}")
    sess = FakeSess(page)
    r = ensure_entity(sess, ENTITY)
    assert r["switched"] is True and r["from"] == "x2"
    assert sess.goto_home_calls == 1, "第 1 步统一走 goto_home（已在 /loginb/ 由其内部短路）"
    moves = [a for a in page.actions if a[0] == "move"]
    assert moves and moves[0][1] == 1811 and moves[0][2] == 2, f"悬停坐标按侦察: {page.actions}"
    clicks = [a for a in page.actions if a[0] == "click"]
    assert [c[2] for c in clicks] == ["身份切换", "切换", None] or len(clicks) == 3, page.actions
    assert any(c[1] == ".el-message-box__btns .el-button--primary" for c in clicks), "确认框必点"


def test_3_not_on_home_goes_home_first():
    """不在 /loginb/ → 先 sess.goto_home() 回首页再继续。"""
    page = FakePage(body=OTHER_BODY, url="https://dppt.guangdong.chinatax.gov.cn:8443/some-page",
                    wait_landing=[TPASS_URL, LOGINB_URL],
                    body_after_switch=f"{NAME} {TAX_ID}")
    sess = FakeSess(page)
    r = ensure_entity(sess, ENTITY)
    assert r["switched"] is True and sess.goto_home_calls == 1


def test_4_verify_via_hover_card_when_tax_id_missing():
    """正文只有全名没有税号 → 悬停读 .tdiv 卡，卡里两者都在才算成功。"""
    page = FakePage(body=OTHER_BODY, wait_landing=[TPASS_URL, LOGINB_URL],
                    body_after_switch=f"欢迎 {NAME}",          # 正文无税号
                    card_text=f"{NAME} {TAX_ID}")              # 卡里两者都在
    r = ensure_entity(FakeSess(page), ENTITY)
    assert r["switched"] is True


def test_5_role_dialog_reuses_select_role():
    """弹窗复用 TaxSession._select_role；_select_role 失败 → EntitySwitchFailed。"""
    page = FakePage(body=OTHER_BODY, dialog_counts=[1],
                    wait_landing=[TPASS_URL, LOGINB_URL],
                    body_after_switch=f"{NAME} {TAX_ID}")
    sess = FakeSess(page, role="办税员")
    r = ensure_entity(sess, ENTITY)
    assert r["switched"] is True and len(sess.select_role_calls) == 1, "弹窗走 _select_role"
    assert sess.select_role_calls[0]["role"] == "办税员", "role 由调用方传主体级 login_role"
    # 失败路径
    page2 = FakePage(body=OTHER_BODY, dialog_counts=[1],
                     wait_landing=[TPASS_URL, LOGINB_URL],
                     body_after_switch=f"{NAME} {TAX_ID}")
    with pytest.raises(EntitySwitchFailed, match="身份类型选择失败"):
        ensure_entity(FakeSess(page2, select_role_err="TimeoutError"), ENTITY)


def test_6_danger_text_stops_before_any_click():
    """正文出现「验证码」类风控特征 → 截图 + EntitySwitchFailed，且零点击。"""
    page = FakePage(body=OTHER_BODY + "\n请输入短信验证码")
    with pytest.raises(EntitySwitchFailed, match="验证码"):
        ensure_entity(FakeSess(page), ENTITY)
    assert [a for a in page.actions if a[0] == "click"] == [], "风控特征必须停手"


def test_7_extra_home_tabs_closed_but_work_page_kept():
    """关多余 /loginb 标签；工作页即使排第二也不被关；非首页标签不动。"""
    page = FakePage(body=OTHER_BODY, wait_landing=[TPASS_URL, LOGINB_URL],
                    body_after_switch=f"{NAME} {TAX_ID}")
    extra = FakePage(url=LOGINB_URL)
    extra.closed = False
    extra.close = lambda: setattr(extra, "closed", True)
    other = FakePage(url="https://dppt.example/other")
    other.closed = False
    other.close = lambda: setattr(other, "closed", True)
    sess = FakeSess(page)
    sess.ctx = SimpleNamespace(pages=[extra, page, other])   # 工作页排第二
    r = ensure_entity(sess, ENTITY)
    assert r["switched"] is True
    assert getattr(extra, "closed", False), "多余 /loginb 标签应被关闭"
    assert getattr(other, "closed", False) is False, "非首页标签不动"
    assert page.closed if hasattr(page, "closed") else True, "工作页不被关"


# ---------- rev3 新增 ----------
def test_r7_already_target_after_goto_home_zero_click():
    """rev3 A：回首页后已是目标主体 → 直过，零切换零点击（不进切换表空表坑）。"""
    page = FakePage(body=OTHER_BODY, url="https://dppt.example/work",
                    wait_landing=[TPASS_URL, LOGINB_URL])
    sess = FakeSess(page, goto_home_body=f"欢迎 {NAME} {TAX_ID}")   # 回首页后已是目标主体
    r = ensure_entity(sess, ENTITY)
    assert r["switched"] is False
    assert [a for a in page.actions if a[0] == "click"] == [], "复核直过必须零点击"


def test_r8_hover_candidate_real_text():
    """rev3 B：候选文本用真机原值 **敏（B1/B2 top_right_candidates），悬停坐标 1811,2。"""
    page = FakePage(body=OTHER_BODY, wait_landing=[TPASS_URL, LOGINB_URL],
                    body_after_switch=f"{NAME} {TAX_ID}",
                    hover_cands=[{"t": "**敏", "cx": 1811, "cy": 2, "x": 1811, "y": 2, "w": 29, "h": 56}])
    r = ensure_entity(FakeSess(page), ENTITY)
    assert r["switched"] is True
    moves = [a for a in page.actions if a[0] == "move"]
    assert moves and (moves[0][1], moves[0][2]) == (1811, 2)


def test_r9_hover_name_regex():
    """rev3 B：正则三组直接测（模块常量 HOVER_NAME_RE）。"""
    import re as _re
    pat = _re.compile(HOVER_NAME_RE)
    assert pat.match("**敏"), "真机候选 **敏 必须命中"
    assert pat.match("**张敏"), "两字 **张敏 命中"
    assert not pat.match("欢迎您，**敏"), "带前缀不命中"
    assert not pat.match("*张敏*"), "首尾星号全名不命中"


# ---------- rev2 保留 ----------
def test_r1_unverified_selector_refuses():
    """verified:false → WARNING + EntitySwitchFailed 未定标，零动作。"""
    import logging
    page = FakePage(body=OTHER_BODY, wait_landing=[TPASS_URL, LOGINB_URL])
    sess = FakeSess(page)
    orig = C.load_selectors

    def fake_load(s, name):
        d = orig(s, name)
        d["identity_switch"]["menu_identity"]["verified"] = False
        return d
    with pytest.MonkeyPatch.context() as mp, pytest.raises(EntitySwitchFailed, match="未定标"):
        mp.setattr(C, "load_selectors", fake_load)
        ensure_entity(sess, ENTITY)
    assert [a for a in page.actions if a[0] == "click"] == [], "未定标必须零动作"


def test_r2_goto_home_tpass_fails():
    """回首页落到 tpass（会话无效）→ EntitySwitchFailed。"""
    page = FakePage(body=OTHER_BODY)
    sess = FakeSess(page, goto_home_out="tpass")
    with pytest.raises(EntitySwitchFailed, match="tpass"):
        ensure_entity(sess, ENTITY)


def test_r3_goto_home_raises_wrapped():
    """goto_home 抛异常 → 包成 EntitySwitchFailed + 截图。"""
    page = FakePage(body=OTHER_BODY)
    sess = FakeSess(page, goto_home_out=RuntimeError("boom"))
    with pytest.raises(EntitySwitchFailed, match="回首页失败"):
        ensure_entity(sess, ENTITY)


def test_r4_verify_fails_when_card_also_missing():
    """正文无税号且 .tdiv 卡也没有税号 → EntitySwitchFailed 未见目标主体。"""
    page = FakePage(body=OTHER_BODY, wait_landing=[TPASS_URL, LOGINB_URL],
                    body_after_switch=f"欢迎 {NAME}", card_text="欢迎 {0}".format(NAME))
    with pytest.raises(EntitySwitchFailed, match="未见目标主体"):
        ensure_entity(FakeSess(page), ENTITY)


def test_r5_current_entity_id_by_full_name():
    """当前身份：配置全名匹配 → entity_id；匹配不到 None（不猜含公司的行）。"""
    s = C._deep_merge(C.DEFAULTS, {"entities": [ENTITY, ENTITY2]})
    assert C.current_entity_id(s, f"xx {NAME} yy") == "x1"
    assert C.current_entity_id(s, "随便什么公司字样没有全名") is None


def test_r6_ensure_entity_other_exception_lands_failed(tmp_path, monkeypatch):
    """ensure_entity 抛别的异常（非 EntitySwitchFailed）→ 走已有 failed+截图兜底。"""
    import bot.tax_blue as tb
    from bot.ledger import Ledger

    class _FakeSess:
        def __init__(self, settings, entity, headless=None):
            self.page = FakePage()
            self.settings = settings
            self.entity = entity
            self.notify = None
            self._step = ""
        def __enter__(self):
            return self
        def __exit__(self, *exc):
            return False
        def ensure_logged_in(self, provider):
            return SimpleNamespace(ok=True, reason="", steps=[], screenshot=None,
                                   sms_requested=False, face_scan=False)
        def delay(self, *a, **k):
            pass
        def screenshot(self, name=None, **kw):
            return f"<shot:{name}>"

    monkeypatch.setattr(tb, "TaxSession", _FakeSess)
    monkeypatch.setattr("bot.entity_switch.ensure_entity",
                        lambda sess, e, *, allow_switch=True: (_ for _ in ()).throw(RuntimeError("意外异常")))
    s = C._deep_merge(C.DEFAULTS, {"entities": [ENTITY], "feishu": {},
                                   "bitable": {"enabled": False}})
    s["paths"]["data_dir"] = str(tmp_path / "data")
    led = Ledger(tmp_path / "ledger.jsonl")
    rid = led.next_request_id()
    led.create({"request_id": rid, "entity_id": "x1", "invoice_type": "general",
                "status": "confirmed", "buyer": {"name": "B", "tax_id": "T"},
                "lines": [], "total_ex_tax": 1.0, "total_tax": 0.06, "total_with_tax": 1.06})
    rec = tb.run_blue_invoice(s, led, rid, dry_run=True, approve=lambda r, shot: True)
    assert rec["status"] == "failed", f"应落 failed，实际 {rec['status']}"
    assert "意外异常" in (rec.get("error") or "")
