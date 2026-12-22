"""R2-1 实勘缺陷修复回归（2026-12-01）。

实勘现象（logs/r2-log.md）：财务在机器人等短信码期间直接在浏览器手动输码登录成功；
机器人拿到码文件后去点（已消失的）验证码输入框 → 15s TimeoutError 裸抛 traceback → rc=1 关窗。

三个缺陷：
  1. ensure_logged_in 拿到码后不重判状态 → 等码后 logged_in 应直接确认，不再填码
  2. _fill_sms_code 的 TimeoutError 裸抛 → 必须返回 LoginResult(ok=False) + 截图
  3. run 子命令没有 --code-file → argparse 能解析，且 provider 传到了内部登录

全部纯逻辑：不启动浏览器、不联网、不碰真实 profile（tmp_path 隔离）。
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from bot import config as C

ENTITY = {
    "entity_id": "x1", "name": "示例物流有限公司", "tax_id": "91440400MADEMO0001",
    "username": "u", "password_key": "k", "is_default": True, "finance_open_ids": ["ou_fin"],
}


def _settings(tmp_path) -> dict:
    s = C._deep_merge(C.DEFAULTS, {
        "entities": [dict(ENTITY)],
        "feishu": {"allowed_users": ["ou_fin"]},
        "bitable": {"enabled": False},
    })
    s["paths"]["data_dir"] = str(tmp_path / "data")   # 绝不碰真实 browser-profile
    return s


def _session(tmp_path):
    """不 start() 的 TaxSession：__init__ 只读选择器 + 建目录，不碰浏览器。"""
    import bot.tax_session as ts

    return ts.TaxSession(_settings(tmp_path), dict(ENTITY))


# ---- 极简 Playwright 替身：链式 locator ----
class _FakeFirst:
    def __init__(self, page, actions):
        self._page, self._actions = page, actions

    @property
    def first(self):
        return self

    last = first          # _login_entry() 返回 .last，调用方再 .first.click()

    def click(self, timeout=None, **k):
        # W-CAP6 复核修正：吃下 timeout 等关键字并记录，让「提交点击带 timeout=5000」
        # 可被断言钉住（旧签名不吃 kwargs → 新代码 TypeError 被 except 吞掉 → 绿但没钉住）
        self._actions.append(("click", timeout) if timeout is not None else "click")
        if self._page.fail_on_click:
            from playwright.sync_api import TimeoutError as PWTimeout
            raise PWTimeout("Timeout 15000ms exceeded")

    def fill(self, v):
        self._actions.append(("fill", v))

    def type(self, t, delay=0):
        self._actions.append(("type", t))

    def wait_for(self, **k):
        pass

    def inner_text(self):
        return ""

    def input_value(self):
        return ""


class _FakeLocator:
    def __init__(self, page, selector):
        self._page, self._selector = page, selector

    def filter(self, **k):
        return self

    @property
    def first(self):
        return _FakeFirst(self._page, self._page.actions)

    last = first          # _login_entry() 用 .last

    def count(self):
        return 1


class _FakeKeyboard:
    def press(self, *a, **k):
        pass


class _FakePage:
    # D-CDP-2 修正语义：点「登录」后按落点分支——这些用例都走 tpass 账密路径
    url = "https://tpass.guangdong.chinatax.gov.cn/login"

    def __init__(self, fail_on_click=False):
        self.actions: list = []
        self.fail_on_click = fail_on_click
        self.keyboard = _FakeKeyboard()

    def locator(self, selector):
        return _FakeLocator(self, selector)

    def wait_for_timeout(self, ms):
        pass

    def wait_for_url(self, *a, **k):
        pass

    def wait_for_load_state(self, *a, **k):
        pass

    def content(self):
        return "<html></html>"

    @property
    def keyboard_press(self):
        return lambda *a, **k: None


def _prime_session(sess, page, monkeypatch=None):
    """把实例的所有页面触点换成替身（ensure_logged_in 全链路可跑）。"""
    sess.page = page
    sess.goto_portal = lambda: None
    sess.dismiss_notice = lambda: False
    sess._solve_slider_if_present = lambda: False
    sess.screenshot = lambda name: f"<shot:{name}>"      # 不写真文件
    if monkeypatch is not None:
        import bot.tax_session as ts
        monkeypatch.setattr(ts.secrets, "require_secret", lambda key: "fake-password")
    return sess


# ---------------------------------------------------------------------------
# 缺陷 1：拿到码后先重判状态
# ---------------------------------------------------------------------------
def test_D1_code_wait_then_logged_in_skips_fill_and_confirms(tmp_path, monkeypatch):
    """等码期间财务手动输码登录 → 拿到 provider 的码后重判为 logged_in，
    必须直接确认成功，绝不再去填码（R2-1 缺陷1）。"""
    import bot.tax_session as ts

    page = _FakePage()
    sess = _prime_session(_session(tmp_path), page, monkeypatch)
    sess.is_logged_in = lambda: False          # 初始未登录
    # 状态机：提交前判定一次 sms；provider 返回码之后重判 logged_in
    states = iter(["sms", "logged_in"])

    def fake_classify():
        return next(states, "logged_in")

    sess._classify_post_login = fake_classify
    fill_calls: list = []
    sess._fill_sms_code = lambda code, res=None: fill_calls.append(code)

    provider_calls: list = []

    def provider(entity, msg):
        provider_calls.append(1)
        return "487199"     # 财务手动输码后，接力文件里还是留了一个码

    res = sess.ensure_logged_in(code_provider=provider)

    assert res.ok is True, f"应确认登录成功，实际 reason={res.reason}"
    assert any("code entered manually while waiting" in s for s in res.steps), \
        f"steps 里应有手动输码确认标记，实际: {res.steps}"
    assert provider_calls, "provider 应被调用一次"
    assert fill_calls == [], f"页面已登录还去填码就是缺陷1复发，实际填了 {fill_calls}"


def test_D1_code_wait_still_sms_fills_normally(tmp_path, monkeypatch):
    """等码后仍是 sms（正常场景）→ 照旧填码，行为不回归；填码提交后登录确认。"""
    page = _FakePage()
    sess = _prime_session(_session(tmp_path), page, monkeypatch)
    sess.is_logged_in = lambda: False
    # 轮次1：提交后判定 sms → 等 provider → 重判仍 sms（真实场景：码到了但页面还没跳）→ 填码
    # 轮次2：判定 logged_in → 确认成功
    states = iter(["sms", "sms", "logged_in"])
    sess._classify_post_login = lambda: next(states, "logged_in")
    fill_calls: list = []
    # W-CAP6 复核修正：不桩 _fill_sms_code——走真实现才能钉住「提交=点登录 timeout=5000」
    import bot.tax_session as _ts
    orig_fill = _ts.TaxSession._fill_sms_code
    sess._fill_sms_code = lambda code, res=None: orig_fill(sess, code, res=res)

    res = sess.ensure_logged_in(code_provider=lambda e, m: "487199")

    assert res.ok is True
    assert any("sms code filled" in s for s in res.steps)
    # 真实现：码被 type 进输入框、提交以 timeout=5000 点「登录」
    assert ("type", "487199") in page.actions, f"码应被填入输入框，actions={page.actions}"
    submit_clicks = [a for a in page.actions if isinstance(a, tuple) and a[0] == "click" and a[1] == 5000]
    assert submit_clicks, f"填码后必须以 timeout=5000 点一次提交（登录），actions={page.actions}"


def test_D1_code_wait_turns_captcha_continues_loop(tmp_path, monkeypatch):
    """等码后出现点选验证码（captcha）→ 不填码，交给主循环；主循环到 deadline 以超时结束。"""
    import bot.tax_session as ts

    page = _FakePage()
    sess = _prime_session(_session(tmp_path), page, monkeypatch)
    sess.is_logged_in = lambda: False
    seq = iter(["sms", "captcha", "captcha"])
    sess._classify_post_login = lambda: next(seq, "captcha")
    sess._captcha_seen = True                    # 已提示过人工，不再截图/延长
    fill_calls: list = []
    sess._fill_sms_code = lambda code, res=None: fill_calls.append(code)

    # 控制 time.time：主循环 deadline=c0=1000+300=1300；iter1=c1=1000（classify sms →
    # provider → 重判 captcha → 跳过填码 continue）；iter2=c2=1000（classify captcha →
    # continue）；iter3=c3=1000；iter4=c4=2000 ≥1300 → 超时退出（不真等待）。
    clock = iter([1000.0, 1000.0, 1000.0, 1000.0, 2000.0, 2000.0])
    monkeypatch.setattr(ts.time, "time", lambda: next(clock, 2000.0))

    res = sess.ensure_logged_in(code_provider=lambda e, m: "487199")

    assert res.ok is False and "timeout" in res.reason
    assert fill_calls == [], "captcha 状态不该填码"
    assert any("跳过填码" in s for s in res.steps)


# ---------------------------------------------------------------------------
# 缺陷 2：_fill_sms_code 的 TimeoutError 不裸抛
# ---------------------------------------------------------------------------
def test_D2_fill_sms_code_returns_login_result_on_timeout(tmp_path):
    """输入框不在（Playwright TimeoutError）→ 返回 LoginResult(ok=False)，
    reason 含 sms input not found，尽力截图；绝不抛异常。"""
    from playwright.sync_api import TimeoutError as PWTimeout

    page = _FakePage(fail_on_click=True)
    sess = _session(tmp_path)
    sess.page = page
    sess.screenshot = lambda name: f"<shot:{name}>"

    res = sess._fill_sms_code("487199")

    assert res is not None, "必须返回 LoginResult 而不是 None/抛异常"
    assert res.ok is False
    assert "sms input not found" in res.reason, f"reason 应可读，实际: {res.reason}"
    assert "TimeoutError" in res.reason
    assert res.screenshot == "<shot:login-sms-fill-fail>", "要尽力截图留证"
    assert res.sms_requested is True


def test_D2_fill_sms_code_success_returns_none(tmp_path):
    """正常填码 → None（调用方继续走原流程）。"""
    page = _FakePage()
    sess = _session(tmp_path)
    sess.page = page
    sess.delay = lambda *a, **k: None
    assert sess._fill_sms_code("487199") is None
    assert ("type", "487199") in page.actions


# ---------------------------------------------------------------------------
# 缺陷 3：run 子命令支持 --code-file 并传给内部登录
# ---------------------------------------------------------------------------
def test_D3_run_accepts_code_file_arg():
    """argparse 层：run --code-file 能解析。"""
    import runner

    recorded: dict = {}

    def fake_cmd_run(args):
        recorded["code_file"] = getattr(args, "code_file", None)
        recorded["target"] = args.target
        return 0

    orig = runner.cmd_run
    runner.cmd_run = fake_cmd_run
    try:
        rc = runner.main(["run", "INV-20261130-0001", "--code-file", "sms.txt", "--dry-run"])
    finally:
        runner.cmd_run = orig
    assert rc == 0
    assert recorded["code_file"] == "sms.txt", "--code-file 应被解析进 args"
    assert recorded["target"] == "INV-20261130-0001"


def test_D3_run_without_code_file_gets_terminal_provider(tmp_path, monkeypatch):
    """run 不带 --code-file → _code_provider 返回终端索取（原有行为）。"""
    import runner
    from bot.code_relay import TerminalCodeProvider

    monkeypatch.setattr(runner, "_ledger_and_settings", lambda args: (_settings(tmp_path), None))
    captured: dict = {}

    def fake_run_blue_invoice(s, led, rid, dry_run, code_provider, auto_confirm):
        captured["provider"] = code_provider
        return {"status": "filled"}

    monkeypatch.setattr("bot.tax_blue.run_blue_invoice", fake_run_blue_invoice)

    class Args:
        target = "INV-20261130-0001"
        dry_run = True
        entity = None
        auto_confirm = False
        code_file = None
        trace = False
        settings = None

    led = type("L", (), {"get": staticmethod(lambda rid: {"request_id": rid})})()
    monkeypatch.setattr(runner, "_ledger_and_settings",
                        lambda args: (_settings(tmp_path), led))
    rc = runner.cmd_run(Args())
    assert rc == 0
    assert isinstance(captured["provider"], TerminalCodeProvider)


def test_D3_run_with_code_file_gets_file_provider(tmp_path, monkeypatch):
    """run --code-file → FileCodeProvider 传到 run_blue_invoice（缺陷3 核心）。"""
    import runner
    from bot.code_relay import FileCodeProvider

    captured: dict = {}

    def fake_run_blue_invoice(s, led, rid, dry_run, code_provider, auto_confirm):
        captured["provider"] = code_provider
        return {"status": "filled"}

    monkeypatch.setattr("bot.tax_blue.run_blue_invoice", fake_run_blue_invoice)
    led = type("L", (), {"get": staticmethod(lambda rid: {"request_id": rid})})()
    monkeypatch.setattr(runner, "_ledger_and_settings",
                        lambda args: (_settings(tmp_path), led))

    class Args:
        target = "INV-20261130-0001"
        dry_run = True
        entity = None
        auto_confirm = False
        code_file = str(tmp_path / "sms.txt")
        trace = False
        settings = None

    rc = runner.cmd_run(Args())
    assert rc == 0
    assert isinstance(captured["provider"], FileCodeProvider), \
        f"--code-file 必须换成文件接力 provider，实际 {type(captured['provider']).__name__}"
    assert captured["provider"].path == Path(Args.code_file) or str(captured["provider"].path) == Args.code_file
