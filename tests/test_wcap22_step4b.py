# -*- coding: utf-8 -*-
"""W-CAP22 4b：waiting_login 自动重试调度（纯替身，不碰 9222）。
5/15/30 自动回 confirmed 重入队（受自然人冷却）/ 3 次后挂起告警一次无人工出口 /
挂起期每小时试探 1 张 / waiting_entity on_demand 同出口 / persistent 不调度 /
「继续」对 waiting_login 只提示 / 表侧映射「待登录」。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from bot import config as C
from bot import listener as L
from bot import tax_session as TS
from bot.bitable_sync import STATUS_MAP

TZ8 = timezone(timedelta(hours=8))


def make_bot(s, ledger):
    q: list[str] = []
    bot = SimpleNamespace(s=s, ledger=ledger, _sent=[], intake=SimpleNamespace(waiters=[]),
                          current="")
    bot._enqueued = q
    bot._safe_send = lambda rid, text, **k: bot._sent.append(text)
    bot.enqueue = lambda rid: q.append(rid)
    bot._session_mode = L.InvoiceBot._session_mode.__get__(bot)
    bot.sweep_waiting_login = L.InvoiceBot.sweep_waiting_login.__get__(bot)
    if hasattr(bot, "_wl_warned"):
        del bot._wl_warned
    return bot


def settings(**tax):
    return C._deep_merge(C.DEFAULTS, {
        "entities": [{"entity_id": "x1", "name": "示例物流", "person_id": "p1"}],
        "bitable": {"enabled": False},
        "tax": dict({"session_mode": "on_demand"}, **tax)})


class FakeLedger:
    def __init__(self, recs):
        self.recs = recs
        self.transitions = []

    def list(self, status):
        return [r for r in self.recs if r["status"] == status]

    def transition(self, rid, to, **fields):
        self.transitions.append((rid, to, fields))
        rec = next(r for r in self.recs if r["request_id"] == rid)
        rec["status"] = to
        rec.update(fields)
        return rec


def rec(rid, *, status="waiting_login", attempts=1, since_min=10, **extra):
    r = {"request_id": rid, "status": status, "entity_id": "x1",
         "login_attempts": attempts, "waiting_login_since": _iso(since_min),
         "waiting_entity_since": None}
    r.update(extra)
    return r


def _iso(minutes_ago: float) -> str:
    return (datetime.now(TZ8) - timedelta(minutes=minutes_ago)).isoformat()


@pytest.fixture(autouse=True)
def _clean_cooldown():
    TS._LOGIN_FAIL_AT.clear()
    TS._LOGIN_COOLDOWN_UNTIL.clear()
    yield
    TS._LOGIN_FAIL_AT.clear()
    TS._LOGIN_COOLDOWN_UNTIL.clear()


# ---- 1. 自动重试 ----

def test_1_retry_after_schedule_minutes():
    led = FakeLedger([rec("R1", attempts=1, since_min=6)])   # 第 1 次失败后 ≥5 分钟
    bot = make_bot(settings(), led)
    out = bot.sweep_waiting_login()
    assert out["retried"] == ["R1"]
    assert led.transitions[0][1] == "confirmed"
    assert bot._enqueued == ["R1"]                          # 重新入队


def test_2_not_yet_due_no_retry():
    led = FakeLedger([rec("R1", attempts=2, since_min=3)])   # 第 2 次后要等 15 分钟
    bot = make_bot(settings(), led)
    assert bot.sweep_waiting_login()["retried"] == []
    assert bot._enqueued == []


def test_3_cooldown_blocks_retry():
    TS.record_login_fail({"person_id": "p1"}, max_per_hour=2)
    TS.record_login_fail({"person_id": "p1"}, max_per_hour=2)
    TS.record_login_fail({"person_id": "p1"}, max_per_hour=2)   # 第 3 次 → 冷却
    assert TS.login_cooldown_left({"person_id": "p1"}) > 0
    led = FakeLedger([rec("R1", attempts=1, since_min=30)])
    bot = make_bot(settings(), led)
    assert bot.sweep_waiting_login()["retried"] == []           # 冷却中不发起


# ---- 2. 挂起（无人工出口）----

def test_4_three_fails_suspended_no_action():
    led = FakeLedger([rec("R1", attempts=3, since_min=999)])
    bot = make_bot(settings(), led)
    out = bot.sweep_waiting_login()
    assert out["retried"] == [] and out["probed"] is None       # 挂起：不自动回队
    assert led.transitions == []


def test_5_suspended_warning_logged_once(caplog):
    import logging
    led = FakeLedger([rec("R1", attempts=3, since_min=999)])
    bot = make_bot(settings(), led)
    with caplog.at_level(logging.WARNING, logger="bot.listener"):
        bot.sweep_waiting_login()
        bot.sweep_waiting_login()
    warns = [r for r in caplog.records if "挂起" in r.getMessage()]
    assert len(warns) == 1                                      # 只告警一次


# ---- 3. 每小时试探 ----

def test_6_hourly_probe_one_suspended(monkeypatch):
    monkeypatch.setattr(L.time, "time", lambda: 100000.0)
    led = FakeLedger([rec("R1", attempts=3, since_min=999),
                      rec("R2", attempts=3, since_min=999)])
    bot = make_bot(settings(), led)
    bot.sweep_waiting_login()
    out = bot.sweep_waiting_login()                             # _wl_last_probe 已置
    assert out["probed"] is None
    # 时间推进 1 小时 → 试探 1 张（只 1 张）
    monkeypatch.setattr(L.time, "time", lambda: 100000.0 + 3601)
    out = bot.sweep_waiting_login()
    assert out["probed"] == "R1"                                # 挑第一张
    assert out["probed"] != "R2"


# ---- 5. waiting_entity on_demand 同出口 ----

def test_7_waiting_entity_auto_retry_on_demand():
    r = rec("R1", status="waiting_entity", attempts=1, since_min=999)
    r["entity_mismatch_count"] = 1
    r["waiting_login_since"] = None
    r["waiting_entity_since"] = _iso(999)
    led = FakeLedger([r])
    bot = make_bot(settings(), led)
    out = bot.sweep_waiting_login()
    assert out["retried"] == ["R1"]                             # 不再 30 分钟取消


def test_8_persistent_mode_no_scheduling():
    r = rec("R1", attempts=1, since_min=999)
    led = FakeLedger([r])
    bot = make_bot(settings(session_mode="persistent"), led)
    assert bot.sweep_waiting_login() == {"retried": [], "probed": None}
    assert led.transitions == []


# ---- 「继续」提示 + 表侧映射 ----

def test_9_status_map_has_waiting_login():
    assert STATUS_MAP["waiting_login"] == "待登录"


def test_10_record_login_fail_counts_window():
    e = {"person_id": "p9"}
    assert TS.record_login_fail(e, max_per_hour=2, now=1000.0) is False
    assert TS.record_login_fail(e, max_per_hour=2, now=1001.0) is False
    assert TS.record_login_fail(e, max_per_hour=2, now=1002.0) is True   # 超限 → 冷却
    assert TS.record_login_fail(e, max_per_hour=2, now=1003.0) is False  # 已在冷却窗内
    assert TS.login_cooldown_left(e, now=1005.0) > 0
    assert TS.login_cooldown_left(e, now=1005.0 + 3601) == 0.0
