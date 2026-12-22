# -*- coding: utf-8 -*-
"""W-CAP14 ③（架构师稿版）：人工在场监听——presence 计数 pointerdown/keydown
（机器点击 __capAuto 不计），回退人工后主循环每圈读计数：
- 计数有增加 → captcha human activity detected，等满人工窗口；
- presence_sec 内没有 → ok=False，原因 captcha no human within Ns，附截图。
替身链路仿 test_wss1；假钟 + wait_for_timeout 推进，无真等待、无真浏览器。
"""
from __future__ import annotations

import pytest

from bot import config as C
from bot import tax_session as ts

ENTITY = {
    "entity_id": "x1", "name": "示例物流有限公司", "tax_id": "91440400MADEMO0001",
    "username": "u", "password_key": "k", "is_default": True, "finance_open_ids": ["ou_fin"],
}


def _settings(tmp_path, tax_extra=None) -> dict:
    s = C._deep_merge(C.DEFAULTS, {
        "entities": [dict(ENTITY)],
        "feishu": {"allowed_users": ["ou_fin"]},
        "bitable": {"enabled": False},
        "tax": dict({"captcha_human_wait_sec": 900,
                     "captcha_human_presence_sec": 60}, **(tax_extra or {})),
    })
    s["paths"]["data_dir"] = str(tmp_path / "data")
    s["paths"]["logs_dir"] = str(tmp_path / "logs")
    return s


class _Chain:
    def __init__(self):
        self.first = self
        self.last = self

    def filter(self, *a, **k):
        return self

    def click(self):
        pass


class _Clock:
    t = 0.0

    @classmethod
    def time(cls):
        return cls.t

    @classmethod
    def sleep(cls, sec):
        cls.t += sec


class _FakePage:
    url = "https://tpass.guangdong.chinatax.gov.cn/#/login"

    def __init__(self, presence):
        self.presence = presence      # 每次读计数返回的值（可变）
        self.installed = 0

    def locator(self, *a, **k):
        return _Chain()

    def wait_for_url(self, *a, **k):
        pass

    def wait_for_timeout(self, ms):
        _Clock.t += ms / 1000         # 主循环节拍走假钟

    def screenshot(self, *a, **k):
        return b"<png>"

    def evaluate(self, js, arg=None):
        if "__capPresence === undefined" in js:
            self.installed += 1
            return self.presence
        if "__capPresence" in js:
            return self.presence
        return None                   # 弹窗读图 JS → None（自动路径失败）


def _session(tmp_path, monkeypatch, presence, tax_extra=None):
    from bot import captcha_click as cc
    _Clock.t = 0.0
    monkeypatch.setattr(ts, "time", _Clock)
    monkeypatch.setattr(cc, "time", _Clock)
    monkeypatch.setattr(cc, "try_auto_click",
                        lambda page, res, settings, classifier, engine_factory=None, recorder_install=None:
                        (res.steps.append("captcha recognize failed: RuntimeError"), False)[1])
    monkeypatch.setattr(ts.secrets, "require_secret", lambda key: "stub")
    s = _settings(tmp_path, tax_extra)
    sess = ts.TaxSession(s, dict(ENTITY))
    sess.page = _FakePage(presence)
    sess.is_logged_in = lambda: False
    sess.goto_portal = lambda: None
    sess.dismiss_notice = lambda: False
    sess._login_entry = lambda page=None: _Chain()
    sess._fill_login_form = lambda **k: None
    sess._ensure_slider_before_submit = lambda res: None
    sess._classify_post_login = lambda: "captcha"     # 永远点选验证码
    sess._human = lambda msg, shot=None: None
    sess.screenshot = lambda name: f"<shot:{name}>"
    return sess


def test_14c2_no_human_within_60s(tmp_path, monkeypatch):
    """无人、假钟过 60s → ok=False、原因 captcha no human within 60s、步骤行在。"""
    sess = _session(tmp_path, monkeypatch, presence=0)   # 计数恒 0 = 无人
    out = sess.ensure_logged_in(code_provider=None)
    assert out.ok is False and out.reason == "captcha no human within 60s"
    assert any("captcha no human within 60s" in st for st in out.steps)
    assert out.screenshot  # 附截图
    assert _Clock.t < 300, f"应 ~60s 量级退出，实际假钟 {_Clock.t}s"


def test_14c2b_activity_detected_keeps_waiting(tmp_path, monkeypatch):
    """第 30s 有点击（计数增加）→ 记 activity 行、不提前退，走满 900s 等待。"""
    sess = _session(tmp_path, monkeypatch, presence=0)

    # 主循环第 3 圈起计数涨到 5（模拟人开始点）
    orig_eval = sess.page.evaluate

    def eval2(js, arg=None):
        if "__capPresence === undefined" in js:
            sess.page.installed += 1
            return sess.page.presence
        if "__capPresence" in js:
            return 5 if _Clock.t > 2 else sess.page.presence
        return None
    sess.page.evaluate = eval2
    out = sess.ensure_logged_in(code_provider=None)
    assert out.reason != "captcha no human within 60s"
    assert any("captcha human activity detected" in st for st in out.steps)
    assert _Clock.t >= 900


def test_14c2c_presence_zero_disables(tmp_path, monkeypatch):
    """presence_sec=0 → 功能关，不提前退。"""
    sess = _session(tmp_path, monkeypatch, presence=0,
                    tax_extra={"captcha_human_presence_sec": 0})
    out = sess.ensure_logged_in(code_provider=None)
    assert out.reason != "captcha no human within 60s"


def test_14c2d_listener_installed_without_recorder(tmp_path, monkeypatch):
    """captcha_record=false 时监听照样装（架构师稿 ⑤：不依赖记录器开关）。"""
    from bot import captcha_record as CR
    monkeypatch.setattr(CR, "captcha_record_enabled", lambda s: False)
    sess = _session(tmp_path, monkeypatch, presence=0)
    out = sess.ensure_logged_in(code_provider=None)
    assert sess.page.installed >= 1
    assert out.reason == "captcha no human within 60s"


def test_14c2e_config_gates(tmp_path):
    """配置校验：presence/gap 负数报 ConfigError。"""
    from bot.config import ConfigError
    for key, val in (("captcha_human_presence_sec", -1),
                     ("captcha_ocr_retry_gap_sec", -2)):
        s = C._deep_merge(C.DEFAULTS, {"tax": {key: val}})
        with pytest.raises(ConfigError):
            C.validate_settings(s)


class _Chain:
    def __init__(self):
        self.first = self
        self.last = self

    def filter(self, *a, **k):
        return self

    def click(self):
        pass


def _rev3_session(tmp_path, monkeypatch, seq, presence_at):
    """rev3 链路：classify 按序列走（captcha→…→unknown→captcha），presence 计数
    按读次序给（首读=基线）。仿 _session 但 classify 可变。"""
    _Clock.t = 0.0
    monkeypatch.setattr(ts, "time", _Clock)
    monkeypatch.setattr(__import__("bot.captcha_click", fromlist=["cc"]), "time", _Clock)
    from bot import captcha_click as cc
    monkeypatch.setattr(cc, "try_auto_click",
                        lambda page, res, settings, classifier, engine_factory=None, recorder_install=None:
                        (res.steps.append("captcha recognize failed: RuntimeError"), False)[1])
    monkeypatch.setattr(ts.secrets, "require_secret", lambda key: "stub")
    s = _settings(tmp_path)
    sess = ts.TaxSession(s, dict(ENTITY))
    page = _FakePage(presence=1)
    reads = {"n": 0}

    def evaluate(js, arg=None):
        if "__capPresence === undefined" in js:
            page.installed += 1
            return 1
        if "__capPresence" in js:
            reads["n"] += 1
            return presence_at(reads["n"], _Clock.t)
        return None
    page.evaluate = evaluate

    state = {"n": 0}

    def classify():
        state["n"] += 1
        return seq[min(state["n"], len(seq)) - 1]
    sess.page = page
    sess.is_logged_in = lambda: False
    sess.goto_portal = lambda: None
    sess.dismiss_notice = lambda: False
    sess._login_entry = lambda page=None: _Chain()
    sess._fill_login_form = lambda **k: None
    sess._ensure_slider_before_submit = lambda res: None
    sess._classify_post_login = classify
    sess._human = lambda msg, shot=None: None
    sess.screenshot = lambda name: f"<shot:{name}>"
    return sess


def test_14c3_rev3_reenter_captcha_no_human_no_crash(tmp_path, monkeypatch):
    """架构师 rev3 必修：提示过人工 → 状态离开 captcha（unknown）→ 回 captcha，
    无人 → 约 60s 判 captcha no human within 60s，不抛 TypeError。"""
    sess = _rev3_session(tmp_path, monkeypatch, ["captcha", "captcha", "captcha",
                                                 "unknown", "captcha"],
                         lambda n, t: 1)     # 计数恒 = 基线（无人）
    out = sess.ensure_logged_in(code_provider=None)
    assert out.ok is False
    assert out.reason == "captcha no human within 60s", out.reason
    assert _Clock.t < 300


def test_14c3b_rev3_reenter_activity_second_window(tmp_path, monkeypatch):
    """同序列，第二个窗口（重入 captcha 后）计数才增加 → activity 行，不抛。"""
    sess = _rev3_session(tmp_path, monkeypatch, ["captcha", "captcha", "captcha",
                                                 "unknown", "captcha"],
                         lambda n, t: 9 if n >= 5 else 1)   # 重入后新基线先立，计数再涨
    out = sess.ensure_logged_in(code_provider=None)
    assert out.reason != "captcha no human within 60s"
    assert any("captcha human activity detected" in st for st in out.steps)


def test_14c3c_read_fail_no_judge(tmp_path, monkeypatch):
    """读计数失败（evaluate 抛）→ 不判无人（架构师 rev3 小项 1）。"""
    sess = _rev3_session(tmp_path, monkeypatch, ["captcha"],
                         lambda n, t: (_ for _ in ()).throw(RuntimeError("x")))
    out = sess.ensure_logged_in(code_provider=None)
    assert out.reason != "captcha no human within 60s"


def test_14c3d_install_fail_disables_noclick(tmp_path, monkeypatch):
    """监听装失败（evaluate 抛）→ 步骤行 captcha presence listener not installed、
    本次会话不判「无人」（架构师 rev3 小项 2）。"""
    from bot import captcha_click as cc
    _Clock.t = 0.0
    monkeypatch.setattr(ts, "time", _Clock)
    monkeypatch.setattr(cc, "time", _Clock)
    monkeypatch.setattr(cc, "try_auto_click",
                        lambda page, res, settings, classifier, engine_factory=None, recorder_install=None:
                        (res.steps.append("captcha recognize failed: RuntimeError"), False)[1])
    monkeypatch.setattr(ts.secrets, "require_secret", lambda key: "stub")
    s = _settings(tmp_path)
    sess = ts.TaxSession(s, dict(ENTITY))
    page = _FakePage(presence=0)

    def evaluate(js, arg=None):
        if "__capPresence === undefined" in js:
            raise RuntimeError("page closed")
        return None
    page.evaluate = evaluate

    def classify():
        return "captcha"
    sess.page = page
    sess.is_logged_in = lambda: False
    sess.goto_portal = lambda: None
    sess.dismiss_notice = lambda: False
    sess._login_entry = lambda page=None: _Chain()
    sess._fill_login_form = lambda **k: None
    sess._ensure_slider_before_submit = lambda res: None
    sess._classify_post_login = classify
    sess._human = lambda msg, shot=None: None
    sess.screenshot = lambda name: f"<shot:{name}>"
    out = sess.ensure_logged_in(code_provider=None)
    assert out.reason != "captcha no human within 60s"
    assert "captcha presence listener not installed" in out.steps
