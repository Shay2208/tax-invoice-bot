# -*- coding: utf-8 -*-
"""W-CAP22 收尾包 2：items scan 作用域 + worker SessionLocked（纯替身，不碰 9222）。
on_demand 顺序「拿锁 → ensure_session → scan → force 退出」+ 事件 reason=items-scan /
登录失败 abort+rc1 / persistent 逐字不变（不拿锁不退出）/ 在途单含 waiting_login 拒跑 /
worker 拿不到锁 5 分钟后回队。"""
from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace

import pytest

import runner as R
from bot import config as C
from bot import items_scan as IS
from bot import session_events as SE
from bot import tax_blue as tb


def settings(mode="on_demand"):
    s = C._deep_merge(C.DEFAULTS, {"entities": [{"entity_id": "x1", "name": "示例物流",
                                                 "person_id": "p1"}],
                                   "bitable": {"enabled": False},
                                   "tax": {"session_mode": mode}})
    return s


class FakeSess:
    def __init__(self, s, ent, login="ok", reused=False):
        self.settings, self.entity = s, ent
        self._login, self._reused = login, reused
        self.actions = []
        self.notify = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def ensure_session(self, provider=None):
        self.actions.append("ensure_session")
        self.provider = provider
        self._last_session_reused = self._reused
        if self._login == "raise":
            raise RuntimeError("boom")
        return SimpleNamespace(ok=self._login == "ok", reason="x" if self._login != "ok" else "",
                               steps=[])

    def abort_login(self):
        self.actions.append("abort_login")

    def logout(self):
        self.actions.append("logout")


@pytest.fixture
def env(tmp_path, monkeypatch):
    s = settings()
    s["paths"] = dict(s["paths"])
    s["paths"]["data_dir"] = str(tmp_path / "data")
    made: dict = {"locks": 0, "scans": 0, "finalized": [], "order": []}
    sess_holder: dict = {}

    @contextmanager
    def fake_lock(st, holder="", request_id=""):
        made["locks"] += 1
        made["order"].append("lock")
        yield SimpleNamespace()

    def fake_scan(sess, st, ent):
        made["scans"] += 1
        made["order"].append("scan")
        sess_holder["scan_sess"] = sess
        return []                                   # 0 行：compare_lines 免样本

    def fake_fin(sess, ledger, rid, *, settings=None, entity=None, force=False):
        made["finalized"].append(force)
        made["order"].append("logout")
        real_fin(sess, ledger, rid, settings=settings, entity=entity, force=force)
        if sess is not None and hasattr(sess, "logout"):
            sess.logout()

    monkeypatch.setattr("bot.session_lock.session_lock", fake_lock)
    monkeypatch.setattr("bot.items_scan.scan", fake_scan)
    monkeypatch.setattr("bot.items_scan.relogin_in_progress", lambda st, eid: False)
    monkeypatch.setattr("bot.items_scan.inflight_records", lambda led: [])
    real_fin = tb._finalize_session
    monkeypatch.setattr(tb, "_finalize_session", fake_fin)
    made["s"], made["ent"], made["sess_holder"] = s, s["entities"][0], sess_holder
    return made


def _args():
    return SimpleNamespace(settings=None, entity_id="x1", write=False, compare=False)


@pytest.fixture(autouse=True)
def _stub_scan_provider(monkeypatch):
    """W-CAP22 补：items scan 接 _scan_provider（缺省 feishu 取码）。本文件只测
    作用域/事件顺序，取码工厂一律替身（feishu 真工厂会自检退出）。"""
    monkeypatch.setattr(R, "_scan_provider", lambda args, s: None)


def test_1_on_demand_order_lock_login_scan_logout(env, monkeypatch):
    s = env["s"]
    monkeypatch.setattr(R.C, "load_settings", lambda p: s)
    monkeypatch.setattr(R.C, "get_entity", lambda st, eid: st["entities"][0])
    monkeypatch.setattr(R, "Ledger", lambda p: SimpleNamespace())
    fs = FakeSess(s, env["ent"], login="ok", reused=True)
    monkeypatch.setattr("bot.tax_session.TaxSession", lambda st, ent: fs)
    rc = R.cmd_items_scan(_args())
    assert rc == 0
    assert env["order"] == ["lock", "scan", "logout"]
    assert "ensure_session" in fs.actions                       # 登录在 scan 之前（fs 内部）
    assert env["finalized"] == [True]                          # force=True（无台账记录）


def test_2_scan_events_items_scan_no_request_id(env, monkeypatch, tmp_path):
    s = env["s"]
    s["paths"]["data_dir"] = str(tmp_path / "data")
    monkeypatch.setattr(R.C, "load_settings", lambda p: s)
    monkeypatch.setattr(R.C, "get_entity", lambda st, eid: st["entities"][0])
    monkeypatch.setattr(R, "Ledger", lambda p: SimpleNamespace())
    fs = FakeSess(s, env["ent"], login="ok", reused=True)
    monkeypatch.setattr("bot.tax_session.TaxSession", lambda st, ent: fs)
    R.cmd_items_scan(_args())
    ev = SE.read_all(s)
    kinds = [e["kind"] for e in ev]
    assert "reuse" in kinds and "logout_ok" in kinds
    for e in ev:
        if e["kind"] in ("reuse", "login_ok", "login_fail"):
            assert e.get("reason") == "items-scan"
        elif e["kind"] == "logout_ok":
            assert e["reason"].startswith("finalize")
        assert not e.get("request_id")                         # scan 无单号


def test_3_login_fail_aborts_and_rc1(env, monkeypatch):
    s = env["s"]
    monkeypatch.setattr(R.C, "load_settings", lambda p: s)
    monkeypatch.setattr(R.C, "get_entity", lambda st, eid: st["entities"][0])
    monkeypatch.setattr(R, "Ledger", lambda p: SimpleNamespace())
    fs = FakeSess(s, env["ent"], login="bad")
    monkeypatch.setattr("bot.tax_session.TaxSession", lambda st, ent: fs)
    assert R.cmd_items_scan(_args()) == 1
    assert "abort_login" in fs.actions                          # 清半登录态
    kinds = [e["kind"] for e in SE.read_all(s)]
    assert "login_fail" in kinds


def test_4_persistent_unchanged_no_lock_no_logout(env, monkeypatch, tmp_path):
    s = settings("persistent")
    s["paths"] = dict(s["paths"])
    s["paths"]["data_dir"] = str(tmp_path / "data")
    monkeypatch.setattr(R.C, "load_settings", lambda p: s)
    monkeypatch.setattr(R.C, "get_entity", lambda st, eid: st["entities"][0])
    monkeypatch.setattr(R, "Ledger", lambda p: SimpleNamespace())
    fs = FakeSess(s, env["ent"])
    made = env
    monkeypatch.setattr("bot.tax_session.TaxSession", lambda st, ent: fs)
    assert R.cmd_items_scan(_args()) == 0
    assert made["locks"] == 0                                   # 不拿会话锁
    assert made["finalized"] == []                              # 不退出
    assert made["order"] == ["scan"]
    assert fs.actions == []                                     # 不 ensure_session 不 abort


def test_5_inflight_includes_waiting_login(tmp_path, monkeypatch):
    s = settings()
    s["paths"] = dict(s["paths"])
    s["paths"]["data_dir"] = str(tmp_path / "data")
    from bot.ledger import Ledger
    led = Ledger(tmp_path / "ledger.jsonl")
    rid = led.next_request_id()
    led.create({"request_id": rid, "entity_id": "x1", "invoice_type": "general",
                "status": "waiting_login", "buyer": {"name": "B", "tax_id": "T"},
                "lines": [], "total_ex_tax": 1.0, "total_tax": 0.06, "total_with_tax": 1.06})
    monkeypatch.setattr(R.C, "load_settings", lambda p: s)
    monkeypatch.setattr(R.C, "get_entity", lambda st, eid: st["entities"][0])
    monkeypatch.setattr(R, "Ledger", lambda p: led)
    monkeypatch.setattr("bot.session_lock.session_lock",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("拒跑不该拿锁")))
    assert R.cmd_items_scan(_args()) == 1                       # 在途含 waiting_login → 拒跑


def test_6_worker_session_locked_requeues_in_5min(monkeypatch):
    """worker 拿不到锁：不发群、不计登录失败，5 分钟后回队。"""
    from bot.listener import InvoiceBot
    from bot.session_lock import SessionLocked
    timers = {}

    class FakeTimer:
        def __init__(self, sec, fn):
            timers["sec"], timers["fn"] = sec, fn

        def start(self):
            timers["started"] = True
    monkeypatch.setattr("bot.listener.threading.Timer", FakeTimer)
    sent = []
    bot = SimpleNamespace(_sent=sent, current="R1",
                          ledger=SimpleNamespace(),
                          q=SimpleNamespace(task_done=lambda: None),
                          intake=SimpleNamespace(waiters=[]))
    bot._safe_send = lambda rid, text, **k: sent.append(text)
    bot.enqueue = lambda rid: bot._enqueued.append(rid) if hasattr(bot, "_enqueued") else None
    bot._enqueued = []

    def run_one(rid):
        bot.current = rid
        raise SessionLocked("worker", "INV-9", None)

    bot._run_one = run_one
    loop = InvoiceBot._worker_loop.__get__(bot)
    # 只跑一轮：q.get 一次后抛 SessionLocked，进入 Timer 分支后 return（FakeQ 抛 Stop）
    class Q1:
        def __init__(self):
            self.n = 0

        def get(self):
            self.n += 1
            if self.n > 1:
                raise KeyboardInterrupt
            return "R1"

    bot.q = Q1()
    bot.q.task_done = lambda: None
    bot._wait_relogin_gate = lambda: None
    with pytest.raises(KeyboardInterrupt):
        loop()
    assert timers["sec"] == 300.0 and timers["started"] is True
    timers["fn"]()
    assert bot._enqueued == ["R1"]                              # 回队
    assert sent == []                                           # 不发群


def test_9_provider_wired_into_ensure_session(env, monkeypatch):
    """接线钉（验收退回 12-08）：cmd_items_scan 全链把 _scan_provider 的返回传给
    ensure_session——回退 ensure_session(None) 本条必红。"""
    s = env["s"]
    monkeypatch.setattr(R.C, "load_settings", lambda p: s)
    monkeypatch.setattr(R.C, "get_entity", lambda st, eid: st["entities"][0])
    monkeypatch.setattr(R, "Ledger", lambda p: SimpleNamespace())
    fs = FakeSess(s, env["ent"], login="ok", reused=True)
    monkeypatch.setattr("bot.tax_session.TaxSession", lambda st, ent: fs)
    sentinel = object()
    monkeypatch.setattr(R, "_scan_provider", lambda args, sv: sentinel)  # 覆盖 autouse 桩
    assert R.cmd_items_scan(_args()) == 0
    assert getattr(fs, "provider", None) is sentinel
