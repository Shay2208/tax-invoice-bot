# -*- coding: utf-8 -*-
"""W-CAP22 步骤 3：会话模型核心（纯替身，不碰 9222）。

§2.2 开工身份检查 ensure_session 四分支（离线登录 / 在线身份对 reuse /
在线身份错先退出 / 读不到按不符）；§2.3 收尾退出矩阵逐状态；
waiting_login 悬置态（§3.5）台账流转与 reset 清字段；
run_blue_invoice 按 session_mode 分派（persistent 逐字不变 / on_demand 拿会话锁）。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from bot import config as C
from bot import tax_blue as tb
from bot import session_lock as SL
from bot.entity_switch import EntitySwitchFailed
from bot.ledger import Ledger, LedgerError
from bot.tax_session import LogoutFailed, TaxSession

ENTITY = {"entity_id": "x1", "name": "示例物流有限公司", "tax_id": "91440400MADEMO0001"}


class Rec:
    def __init__(self, label):
        self.label, self.calls = label, []

    def __call__(self, *a, **k):
        self.calls.append(a)
        return True


def make_sess(*, probe="offline", probe_entity="", read_cur="unset", cdp=True,
              login_ok=True, post_verify=(True, None)):
    """ensure_session 替身会话：probe ∈ offline|online|unknown。"""
    s = C._deep_merge(C.DEFAULTS, {"entities": [ENTITY], "bitable": {"enabled": False}})
    sess = SimpleNamespace(settings=s, entity=ENTITY, page=SimpleNamespace(url="/loginb/"),
                           attached_via_cdp=cdp, ctx=SimpleNamespace() if cdp else None,
                           notify=None)
    sess.actions = []
    if probe == "online":
        sess.probe_logged_in_fresh_page = lambda: sess.actions.append(("probe",)) or True
        sess.last_probe_entity = probe_entity
    elif probe == "unknown":
        sess.probe_logged_in_fresh_page = lambda: sess.actions.append(("probe",)) or None
        sess.last_probe_entity = ""
    else:
        sess.probe_logged_in_fresh_page = lambda: sess.actions.append(("probe",)) or False
        sess.last_probe_entity = ""
    sess._read_current_entity_id = lambda deadline_s=5: \
        sess.actions.append(("read_cur",)) or (None if read_cur == "unset" else read_cur)
    sess.is_logged_in = lambda: sess.actions.append(("is_logged_in",)) or False

    def ensure_logged_in(code_provider=None, max_sms_rounds=2):
        sess.actions.append(("login", login_ok))
        if login_ok:
            return SimpleNamespace(ok=True, reason="logged in", steps=["login ok"],
                                   screenshot=None)
        return SimpleNamespace(ok=False, reason="验证码错", steps=["sms err"], screenshot=None)

    sess.ensure_logged_in = ensure_logged_in
    sess.logout = Rec("logout") and (lambda: sess.actions.append(("logout",)))
    sess._post_login_verify = lambda: sess.actions.append(("post_verify",)) or post_verify
    for m in ("ensure_session",):
        setattr(sess, m, getattr(TaxSession, m).__get__(sess))
    return sess


def acts(sess, label):
    return [a for a in sess.actions if a[0] == label]


# ---- §2.2 ensure_session 四分支 ----

def test_1_offline_logs_in_no_logout():
    sess = make_sess(probe="offline")
    r = TaxSession.ensure_session(sess)
    assert r.ok and acts(sess, "login") == [("login", True)]
    assert acts(sess, "logout") == []


def test_2_online_identity_match_reuses_no_login():
    sess = make_sess(probe="online", probe_entity="x1")
    r = TaxSession.ensure_session(sess)
    assert r.ok and r.reason == "session reuse"
    assert acts(sess, "login") == [] and acts(sess, "logout") == []   # 不登录不发短信


def test_3_online_wrong_identity_logs_out_then_logs_in():
    sess = make_sess(probe="online", probe_entity="x2")
    r = TaxSession.ensure_session(sess)
    assert r.ok
    assert acts(sess, "logout") == [("logout",)]     # 先清别人的会话
    assert acts(sess, "login") == [("login", True)]


def test_4_online_unreadable_identity_treated_as_mismatch():
    sess = make_sess(probe="online", probe_entity="", read_cur=None)
    r = TaxSession.ensure_session(sess)
    assert r.ok
    assert acts(sess, "logout") == [("logout",)]     # 读不到按「不符」，绝不用不明身份开票
    assert acts(sess, "login") == [("login", True)]


def test_5_probe_unknown_falls_back_to_full_login():
    sess = make_sess(probe="unknown")
    r = TaxSession.ensure_session(sess)
    assert r.ok and acts(sess, "login") == [("login", True)]


def test_6_post_login_mismatch_raises_entity_switch_failed():
    sess = make_sess(probe="offline", post_verify=(False, EntitySwitchFailed("主体不符")))
    with pytest.raises(EntitySwitchFailed):
        TaxSession.ensure_session(sess)


# ---- §2.3 收尾退出矩阵 ----

class FakeLedger:
    def __init__(self, rec):
        self._rec = rec

    def get(self, rid):
        return self._rec


def make_fin_sess(status_ret=None):
    sess = SimpleNamespace(notify=None)
    sess.actions = []
    sess.logout = lambda: sess.actions.append(("logout",))
    sess.notify = lambda text, shot: sess.actions.append(("notify", text))
    return sess


@pytest.mark.parametrize("st", ["delivered", "issued", "failed", "cancelled",
                                "filled", "waiting_entity"])
def test_7_matrix_logout_statuses(st):
    sess = make_fin_sess()
    tb._finalize_session(sess, FakeLedger({"status": st}), "R1")
    assert acts(sess, "logout") == [("logout",)]


def test_8_needs_manual_check_holds_session():
    sess = make_fin_sess()
    tb._finalize_session(sess, FakeLedger({"status": "needs_manual_check"}), "R1")
    assert acts(sess, "logout") == []
    assert any(a[0] == "notify" and "logout" in a[1] for a in sess.actions)


def test_9_paused_before_issue_holds_session():
    sess = make_fin_sess()
    tb._finalize_session(sess, FakeLedger({"status": "cancelled",
                                           "paused_before_issue": True}), "R1")
    assert acts(sess, "logout") == []
    assert any(a[0] == "notify" for a in sess.actions)


def test_10_waiting_login_no_double_logout():
    sess = make_fin_sess()
    tb._finalize_session(sess, FakeLedger({"status": "waiting_login"}), "R1")
    assert sess.actions == []      # 清半登录态已由 abort_login 内联完成


def test_11_logout_fail_warns_not_raises():
    sess = SimpleNamespace(notify=None)
    sess.actions = []

    def boom():
        sess.actions.append(("logout",))
        raise LogoutFailed("复核仍在线", screenshot="<shot>")

    sess.logout = boom
    sess.notify = lambda text, shot: sess.actions.append(("notify", text))
    tb._finalize_session(sess, FakeLedger({"status": "delivered"}), "R1")
    assert any(a[0] == "notify" and "退出登录失败" in a[1] for a in sess.actions)


def test_12_exception_path_status_confirmed_logs_out():
    sess = make_fin_sess()
    tb._finalize_session(sess, FakeLedger({"status": "confirmed"}), "R1")
    assert acts(sess, "logout") == [("logout",)]


# ---- run_blue_invoice 分派与会话锁 ----

def test_13_persistent_mode_no_lock_same_path(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(tb, "_run_blue_invoice",
                        lambda *a, **k: calls.append(k.get("mode")) or {"status": "delivered"})
    monkeypatch.setattr(SL, "acquire",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("persistent 不应拿锁")))
    s = C._deep_merge(C.DEFAULTS, {"entities": [ENTITY], "bitable": {"enabled": False}})
    s["paths"]["data_dir"] = str(tmp_path / "data")
    assert tb.run_blue_invoice(s, None, "R1", dry_run=True) == {"status": "delivered"}
    assert calls == ["persistent"]


def test_14_on_demand_takes_session_lock(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(tb, "_run_blue_invoice",
                        lambda *a, **k: calls.append((k.get("mode"), a[2])) or {"ok": 1})
    s = C._deep_merge(C.DEFAULTS, {"entities": [ENTITY], "bitable": {"enabled": False},
                                   "tax": {"session_mode": "on_demand"}})
    s["paths"]["data_dir"] = str(tmp_path / "data")
    assert tb.run_blue_invoice(s, None, "R1", dry_run=True) == {"ok": 1}
    assert calls == [("on_demand", "R1")]
    assert SL.holder_of(s) == {}                     # 整单持有、退出释放


# ---- §3.5 waiting_login 台账流转 ----

def _confirmed_ledger(tmp_path):
    led = Ledger(tmp_path / "ledger.jsonl")
    rid = led.next_request_id()
    led.create({"request_id": rid, "entity_id": "x1", "invoice_type": "general",
                "status": "confirmed", "buyer": {"name": "B", "tax_id": "T"},
                "lines": [], "total_ex_tax": 1.0, "total_tax": 0.06, "total_with_tax": 1.06})
    return led, rid


def test_15_confirmed_to_waiting_login_and_back(tmp_path):
    led, rid = _confirmed_ledger(tmp_path)
    rec = led.transition(rid, "waiting_login", note="登录未完成：验证码错（第 1 次）",
                         login_attempts=1, waiting_login_since="2026-12-08T17:00:00")
    assert rec["status"] == "waiting_login" and rec["login_attempts"] == 1
    rec = led.transition(rid, "confirmed", note="自动重试")
    assert rec["status"] == "confirmed"


def test_16_waiting_login_to_failed_is_illegal(tmp_path):
    led, rid = _confirmed_ledger(tmp_path)
    led.transition(rid, "waiting_login", login_attempts=1)
    with pytest.raises(LedgerError):
        led.transition(rid, "failed", error="x")


def test_17_reset_clears_waiting_login_fields(tmp_path):
    led, rid = _confirmed_ledger(tmp_path)
    led.transition(rid, "waiting_login", login_attempts=3,
                   waiting_login_since="2026-12-08T17:00:00")
    rec = led.reset(rid, note="人工重置")
    assert rec["status"] == "parsed"
    assert rec["login_attempts"] is None and rec["waiting_login_since"] is None
