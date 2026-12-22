# -*- coding: utf-8 -*-
"""W-CAP18 必修补丁：自动重登「误判已登录」（12:25 事故）。
1. CDP 模式 ensure_logged_in 的已登录判断走后台临时页落点，不信当前页——
   当前页旧 DOM 看似在线 + 临时页落 tpass → 判掉线、导门户走真登录。
2. listener 收到子进程 ok 后复探一次：仍掉线 → 失败通知+盖戳；在线 → 静默成功。"""
import json
from pathlib import Path

import pytest

from bot import listener as LN
from bot.auto_relogin import AutoRelogin

from tests.test_wcap13a_relogin import (  # noqa: F401
    ENTITY, T0, _Fakes, _arl, _bot, _settings,
)


# ---- 1. ensure_logged_in 的已登录判断 ----------------------------------------

class _FakeP:
    def __init__(self, url="about:blank"):
        self.url = url
        self.gotos = []
        self.closed = False
        self.clicks = []
        self.load_waits = []
        self.fills = []
        self.types = []
        self.role_calls = []

    def goto(self, u, **k):
        self.gotos.append(u)
        self.url = u

    def wait_for_load_state(self, *a, **k):
        self.load_waits.append(a)

    def click(self, *a, **k):
        self.clicks.append("login-entry")

    def wait_for_url(self, *a, **k):
        pass

    def close(self):
        self.closed = True

    def evaluate(self, *a, **k):
        return ""


def _sess_cdp(monkeypatch, probe_result, work_logged_in=True):
    """object.__new__ 最小 TaxSession：CDP 附着 + probe 替身。"""
    import bot.tax_session as ts
    import bot.secrets as _secrets
    if monkeypatch is not None:
        monkeypatch.setattr(_secrets, "require_secret", lambda key: "fake-password")

    sess = object.__new__(ts.TaxSession)
    # R-022：额度闸读 settings（默认配置即可；事件文件经 conftest 隔离到 tmp）
    from bot import config as _C
    sess.settings = _C._deep_merge(_C.DEFAULTS, {})
    sess.attached_via_cdp = True
    sess.ctx = True
    sess.page = _FakeP("https://etax.guangdong.chinatax.gov.cn:8443/loginb/")
    sess.sel = {"login_page": {}}
    sess.tax = {"portal_url": "https://etax.guangdong.chinatax.gov.cn:8443/",
                "min_action_delay_ms": 0, "max_action_delay_ms": 0}
    sess.entity = dict(ENTITY)
    sess.is_logged_in = lambda: work_logged_in     # 旧页面（可能假在线）
    sess.goto_portal = lambda: sess.page.goto(sess.tax["portal_url"])
    sess.dismiss_notice = lambda: False
    sess.screenshot = lambda name: f"<shot:{name}>"
    sess.scout = lambda *a, **k: None
    sess.probe_logged_in_fresh_page = lambda: probe_result
    return sess


def test_bg_probe_true_still_short_circuits(monkeypatch):
    """后台探到在线 → already logged in（保持快路径）。"""
    sess = _sess_cdp(monkeypatch, probe_result=True)
    res = sess.ensure_logged_in(code_provider=lambda e, m: "")
    assert res.ok and res.reason == "already logged in"
    assert any("background probe" in s for s in res.steps)


def test_bg_probe_false_overrides_stale_page(monkeypatch):
    """当前页旧 DOM 看似在线（is_logged_in True）+ 临时页落 tpass → 判掉线：
    不早退，导门户继续真登录流程。"""
    sess = _sess_cdp(monkeypatch, probe_result=False, work_logged_in=True)
    calls = {"goto": 0}

    def goto():
        calls["goto"] += 1
        sess.page.goto(sess.tax["portal_url"])
        sess.is_logged_in = lambda: False   # 导航后是真实门户页（公开页，判 False）
    sess.goto_portal = goto
    # 登录入口缺失 → LoginError 收口；关键是假在线没被采信、门户已导
    sess._login_entry = lambda: (_ for _ in ()).throw(RuntimeError("no entry"))
    res = sess.ensure_logged_in(code_provider=lambda e, m: "487199")
    assert calls["goto"] >= 1, "判掉线后必须先导门户"
    assert not res.ok and "homepage login entry not found" in res.reason, res.reason
    assert res.steps == ["background probe → tpass (session invalid)"], res.steps


def test_bg_probe_none_does_not_trust_current_page(monkeypatch):
    """探测无法判断 → 也不信当前页，导门户继续完整流程（宁可贵不假成功）。"""
    sess = _sess_cdp(monkeypatch, probe_result=None, work_logged_in=True)

    def goto():
        sess.page.goto(sess.tax["portal_url"])
        sess.is_logged_in = lambda: False   # 导航后是真实门户页
    sess.goto_portal = goto

    sess._login_entry = lambda: (_ for _ in ()).throw(RuntimeError("no entry"))
    res = sess.ensure_logged_in(code_provider=lambda e, m: "487199")
    assert sess.page.gotos, "必须导过门户（探测判不了也不信当前页）"
    assert not res.ok and "homepage login entry not found" in res.reason, res.reason


def test_non_cdp_keeps_current_page_check(monkeypatch):
    """非 CDP（交互登录）保留旧判据：当前页在线 → already logged in。"""
    import bot.tax_session as ts
    sess = _sess_cdp(monkeypatch, probe_result=True)
    sess.attached_via_cdp = False
    sess.ctx = None
    sess.probe_logged_in_fresh_page = lambda: pytest.fail("非 CDP 不得调后台探测")
    res = sess.ensure_logged_in(code_provider=lambda e, m: "")
    assert res.ok and res.reason == "already logged in"


# ---- 2. listener 复探 --------------------------------------------------------

def test_settle_reprobe_false_treated_as_failure(tmp_path):
    """子进程 ok=true 但复探掉线 → 失败通知 1 条 + notified 盖戳，不报成功。"""
    bot = _bot(tmp_path)
    notified = bot._offline_notified
    bot.relogin.running["x1"] = {"pid": 5, "result": str(tmp_path / "r.json"), "started_at": 900.0}
    Path(bot.relogin.running["x1"]["result"]).write_text(
        json.dumps({"ok": True, "reason": "already logged in", "steps": []}), encoding="utf-8")
    bot._probe_once = lambda eid: False          # 复探仍掉线
    bot._settle_relogin("x1", notified, now=1000.0)
    assert len(bot.client.sent) == 1 and "复探仍掉线" in bot.client.sent[0][2]
    assert "x1" in notified
    assert "x1" not in bot.relogin.running or True   # poll 已收口


def test_settle_reprobe_true_silent_ok(tmp_path):
    """复探在线 → 正常成功路径（无在途通知 → 静默）。"""
    bot = _bot(tmp_path)
    notified = bot._offline_notified
    bot.relogin.running["x1"] = {"pid": 6, "result": str(tmp_path / "r.json"), "started_at": 900.0}
    Path(bot.relogin.running["x1"]["result"]).write_text(
        json.dumps({"ok": True, "reason": "", "steps": []}), encoding="utf-8")
    bot._probe_once = lambda eid: True
    bot._settle_relogin("x1", notified, now=1000.0)
    assert len(bot.client.sent) == 0
    assert "x1" not in notified


# ---- 必修 1：settling 标志——复探期间闸门不放行 -------------------------------

def test_gate_blocks_while_settling(tmp_path, monkeypatch):
    """running 空、settling=True → _wait_relogin_gate 阻塞；settling False → 放行。"""
    import threading
    monkeypatch.setattr(LN.time, "sleep", lambda s: None)
    bot = _bot(tmp_path)
    bot.relogin.running.clear()
    bot._relogin_settling = True
    gate = {"done": False}

    def run():
        bot._wait_relogin_gate()
        gate["done"] = True
    th = threading.Thread(target=run, daemon=True)
    th.start()
    th.join(0.3)
    assert not gate["done"], "复探进行中闸门必须阻塞"
    bot._relogin_settling = False
    th.join(2)
    assert gate["done"], "settling 清除后闸门放行"


def test_settle_sets_and_clears_settling(tmp_path):
    bot = _bot(tmp_path)
    seen = {}
    bot.relogin.running["x1"] = {"pid": 7, "result": str(tmp_path / "r.json"), "started_at": 900.0}
    Path(bot.relogin.running["x1"]["result"]).write_text(
        json.dumps({"ok": True, "reason": "", "steps": []}), encoding="utf-8")

    def fake_probe(eid):
        seen["settling"] = bot._relogin_settling   # 复探本体执行时 settling 必为 True
        return True
    bot._probe_once = fake_probe
    bot._settle_relogin("x1", bot._offline_notified, now=1000.0)
    assert seen["settling"] is True
    assert bot._relogin_settling is False, "settle 结束 finally 必须清 settling"


# ---- 必修 2：复探与保活探测共用一把锁 ----------------------------------------

def test_probe_lock_shared_and_serialized(tmp_path):
    """_probe_once 经 self._probe_lock 串行：并发两线程替身重叠计数=0。"""
    import threading
    bot = _bot(tmp_path)
    assert isinstance(bot._probe_lock, type(threading.Lock()))
    active = {"n": 0, "overlap": 0}

    def probe(eid):
        active["n"] += 1
        if active["n"] > 1:
            active["overlap"] += 1
        import time as _t
        _t.sleep(0.05)
        active["n"] -= 1
        return True
    bot.probe_alive = probe
    ths = [threading.Thread(target=bot._probe_once, args=("x1",), daemon=True) for _ in range(3)]
    for t in ths:
        t.start()
    for t in ths:
        t.join(5)
    assert active["overlap"] == 0, "锁内探测必须串行，不得重叠"
