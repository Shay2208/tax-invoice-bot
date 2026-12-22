"""D-R2-4 回归：登录页 el-autocomplete 下拉遮挡 + 表单填写超时不裸抛。

实勘现象（logs/r3-dryrun-1.log）：填完税号后税局页面弹历史税号下拉
（`.el-autocomplete-suggestion.el-popper`），遮住用户名输入框 → 点用户名框
15s TimeoutError → 裸抛到 CLI，无截图无步骤。前三轮没出现是时序碰巧：
下拉是输入后**异步**弹出的，旧的"type 后立刻按一次 Escape"会在下拉出现前按掉。

两条行为契约：
  1. 填完一个框后：检测到可见下拉 → 按 Escape → 等 → 复查；下拉消失后才点下一个框
  2. 填表单整体超时 → 抛项目自己的 LoginError（含截图路径），不是 Playwright 异常裸出

全部假 Playwright 替身，不启动浏览器、不碰 data/browser-profile/。
"""
from __future__ import annotations

import pytest
from playwright.sync_api import TimeoutError as PWTimeout

from bot import config as C

ENTITY = {
    "entity_id": "x1", "name": "示例物流有限公司", "tax_id": "91440400MADEMO0001",
    "username": "u", "password_key": "k", "is_default": True, "finance_open_ids": ["ou_fin"],
}

SEL_TAX = 'input.el-input__inner[placeholder="统一社会信用代码/纳税人识别号"]'
SEL_USER = 'input.el-input__inner[placeholder="居民身份证号码/手机号码/用户名"]'
SEL_DROPDOWN = ".el-autocomplete-suggestion:visible"


class _FakeKeyboard:
    def __init__(self, page):
        self._page = page

    def press(self, key):
        self._page.actions.append(f"key:{key}")
        if key == "Escape":
            self._page.dropdown_visible = False   # 模拟：Escape 关掉下拉


class _FakeFirst:
    def __init__(self, page, selector):
        self._page, self._selector = page, selector

    @property
    def first(self):
        return self

    last = first

    def click(self):
        self._page.actions.append(f"click:{self._selector}")
        if self._page.fail_selector == self._selector:
            raise PWTimeout(f"Locator.click: Timeout 15000ms exceeded, waiting for {self._selector}")

    def fill(self, v):
        self._page.actions.append(f"fill:{self._selector}")

    def type(self, t, delay=0):
        # 模拟 el-autocomplete：输入税号后异步弹下拉（弹在 type 返回之后）
        self._page.actions.append(f"type:{self._selector}")
        if self._selector == SEL_TAX and self._page.dropdown_after_tax_type:
            self._page.dropdown_visible = True


class _FakeLocator:
    def __init__(self, page, selector):
        self._page, self._selector = page, selector

    def filter(self, **k):
        return self

    first = property(lambda self: _FakeFirst(self._page, self._selector))
    last = first

    def count(self):
        if self._selector == SEL_DROPDOWN:
            return 1 if self._page.dropdown_visible else 0
        return 1


class _FakePage:
    def __init__(self, fail_selector=None, dropdown_after_tax_type=True):
        self.actions: list = []
        self.fail_selector = fail_selector
        self.dropdown_after_tax_type = dropdown_after_tax_type
        self.dropdown_visible = False
        self.keyboard = _FakeKeyboard(self)

    def locator(self, selector):
        return _FakeLocator(self, selector)

    def wait_for_timeout(self, ms):
        self.actions.append(f"wait:{ms}")

    def wait_for_url(self, *a, **k):
        pass

    def wait_for_load_state(self, *a, **k):
        pass

    def content(self):
        return "<html></html>"


def _session(tmp_path, page, monkeypatch):
    """不 start() 的 TaxSession，页面触点全部替换为替身。"""
    import bot.tax_session as ts

    s = C._deep_merge(C.DEFAULTS, {
        "entities": [dict(ENTITY)],
        "feishu": {},
        "bitable": {"enabled": False},
    })
    s["paths"]["data_dir"] = str(tmp_path / "data")
    sess = ts.TaxSession(s, dict(ENTITY))
    sess.page = page
    shots: list = []
    sess.screenshot = lambda name: shots.append(name) or f"<shot:{name}>"
    return sess, shots


# ---------------------------------------------------------------------------
# 1. 下拉消失后才点下一个框
# ---------------------------------------------------------------------------
def test_autocomplete_dismissed_before_clicking_username(tmp_path, monkeypatch):
    """税号输入后下拉弹出 → 必须 Escape 关掉、确认消失，然后才点用户名框。"""
    page = _FakePage(dropdown_after_tax_type=True)
    sess, _ = _session(tmp_path, page, monkeypatch)

    sess._fill_login_form(ENTITY["tax_id"], "u", "pw")

    acts = page.actions
    tax_type_idx = acts.index("type:" + SEL_TAX)
    user_click_idx = acts.index("click:" + SEL_USER)
    between = acts[tax_type_idx + 1:user_click_idx]

    assert "key:Escape" in between, f"点用户名前必须按 Escape 关下拉，实际 {between}"
    # Escape 之后下拉必须已消失（替身语义：Escape → dropdown_visible=False）
    assert page.dropdown_visible is False
    # Escape 必须发生在 type 税号之后、click 用户名之前
    assert acts.index("key:Escape") > tax_type_idx
    assert acts.index("key:Escape") < user_click_idx


def test_no_dropdown_no_escape_needed(tmp_path, monkeypatch):
    """没弹下拉（首轮登录、无历史记录）→ 不应多余按 Escape（行为不回归）。"""
    page = _FakePage(dropdown_after_tax_type=False)
    sess, _ = _session(tmp_path, page, monkeypatch)

    sess._fill_login_form(ENTITY["tax_id"], "u", "pw")

    assert "key:Escape" not in page.actions, "没有下拉时不该按 Escape"


def test_dropdown_reopening_gets_second_escape(tmp_path, monkeypatch):
    """Escape 后下拉又弹开（异步重开）→ 第二次 Escape 兜底。"""
    page = _FakePage(dropdown_after_tax_type=True)
    sess, _ = _session(tmp_path, page, monkeypatch)

    # 模拟"Escape 关了又立刻重开"：第一次 Escape 时关，随后 wait 后重新可见
    orig_press = page.keyboard.press

    def press_reopen(key):
        page.dropdown_visible = False
        page.actions.append(f"key:{key}")
        # Escape 后、下一次 count() 前 重开（模拟平台异步重弹）
        page.dropdown_visible = True

    page.keyboard.press = press_reopen
    page._orig_press = orig_press

    sess._fill_login_form(ENTITY["tax_id"], "u", "pw")

    escapes = [a for a in page.actions if a == "key:Escape"]
    assert len(escapes) >= 2, f"下拉重开时必须再次 Escape 兜底，实际按了 {len(escapes)} 次"
    assert page.actions.index("click:" + SEL_USER) > page.actions.index("key:Escape")


# ---------------------------------------------------------------------------
# 2. 填表单超时 → 项目异常 + 截图，不裸抛
# ---------------------------------------------------------------------------
def test_fill_form_timeout_raises_login_error_with_screenshot(tmp_path, monkeypatch):
    """用户名框被拦（Playwright TimeoutError）→ 必须抛 LoginError（含截图路径），
    绝不让 PWTimeout 裸出。"""
    page = _FakePage(fail_selector=SEL_USER)      # 模拟下拉遮住用户名框 → click 超时
    sess, shots = _session(tmp_path, page, monkeypatch)

    with pytest.raises(Exception) as ei:
        sess._fill_login_form(ENTITY["tax_id"], "u", "pw")

    # 必须是项目自己的 LoginError（tax_session 里定义），不是 Playwright 的 TimeoutError
    import bot.tax_session as ts
    assert isinstance(ei.value, ts.LoginError), \
        f"必须抛 LoginError 让 CLI 打出可读错误，实际 {type(ei.value).__name__}"
    assert not isinstance(ei.value, PWTimeout)
    assert "登录表单填写失败" in str(ei.value)
    assert "login-fill-fail" in str(ei.value), "错误信息要带截图路径"
    assert "login-fill-fail" in shots, "要真的调用截图留证"


def test_fill_form_success_path_reaches_password(tmp_path, monkeypatch):
    """无遮挡时三个框都要被填到（行为不回归）。"""
    page = _FakePage(dropdown_after_tax_type=False)
    sess, _ = _session(tmp_path, page, monkeypatch)

    sess._fill_login_form(ENTITY["tax_id"], "u", "pw")

    acts = page.actions
    assert "type:" + SEL_TAX in acts
    assert "type:" + SEL_USER in acts
    assert "fill:" + SEL_USER in acts
    # 密码框选择器来自 login.json；只要确认有第三个 type 动作即可
    types = [a for a in acts if a.startswith("type:")]
    assert len(types) == 3, f"税号/用户名/密码都应各 type 一次，实际 {types}"
