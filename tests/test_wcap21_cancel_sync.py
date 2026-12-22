# -*- coding: utf-8 -*-
"""W-CAP21 ①a：Ledger on_change 回调 + install_change_hook + 清扫抽函数（§2.1 七条用例）。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from bot import config as C
from bot.bitable_sync import install_change_hook
from bot.ledger import Ledger

ENTITY = {"entity_id": "x1", "name": "示例物流有限公司", "tax_id": "91A",
          "username": "u", "password_key": "k", "is_default": True}


def _led(tmp_path, **kw):
    return Ledger(tmp_path / "ledger.jsonl", **kw)


def _mk(led, rid="INV-20261208-0001"):
    led.create({"request_id": rid, "entity_id": "x1", "invoice_type": "general",
                "status": "pending", "buyer": {"name": "B", "tax_id": "T"},
                "lines": [], "total_ex_tax": 1.0, "total_tax": 0.06, "total_with_tax": 1.06})
    led.transition(rid, "parsed")
    led.transition(rid, "confirmed")
    return rid


# 1
def test_on_change_fires_on_cancelled(tmp_path):
    spy = []
    led = _led(tmp_path, on_change=lambda rec, kind, frm, to: spy.append((kind, frm, to)))
    rid = _mk(led)
    led.transition(rid, "cancelled")
    assert ("transition", "confirmed", "cancelled") in spy
    assert spy.count(("transition", "confirmed", "cancelled")) == 1


# 2
def test_callback_exception_does_not_break_transition(tmp_path):
    led = _led(tmp_path, on_change=lambda *a: (_ for _ in ()).throw(RuntimeError("boom")))
    rid = _mk(led)
    rec = led.transition(rid, "cancelled")
    assert rec["status"] == "cancelled", "回调抛异常不影响台账写入"


# 3
def test_same_status_not_fired_confirmed_fired(tmp_path):
    spy = []
    led = _led(tmp_path, on_change=lambda rec, kind, frm, to: spy.append((kind, frm, to)))
    rid = _mk(led)
    n0 = len(spy)
    led.transition(rid, "confirmed")   # 同状态
    assert len(spy) == n0, "同状态 transition 不触发"
    led.update(rid, note="x")          # update 不触发（只有 transition/reset）
    assert len(spy) == n0
    led.transition(rid, "confirmed", status_probe=False) if False else None
    # 转 confirmed 已在 _mk 里触发过；这里再造一次真实变化：confirmed → filled
    led.transition(rid, "filled")
    assert ("transition", "confirmed", "filled") in spy, "真实变化触发（过滤在钩子里，不在 Ledger）"


# 4
def test_reset_fires_kind_reset(tmp_path):
    spy = []
    led = _led(tmp_path, on_change=lambda rec, kind, frm, to: spy.append((kind, frm, to)))
    rid = _mk(led)
    led.transition(rid, "cancelled")
    spy.clear()
    led.reset(rid, note="test")
    assert spy == [("reset", "cancelled", "parsed")]


# 5
def test_install_change_hook_filters_statuses(tmp_path):
    class FakeClient:
        def __init__(self):
            self.upserts: list = []
        def bitable_find_record(self, rid):
            return None
        def bitable_upsert(self, fields, record_id=None):
            self.upserts.append(fields.get("状态"))
            return "rid"
        def bitable_fields(self):
            return None

    s = C._deep_merge(C.DEFAULTS, {"entities": [ENTITY], "bitable": {"enabled": True},
                                   "feishu": {}})
    client = FakeClient()
    led = _led(tmp_path)
    install_change_hook(led, client, s)
    rid = _mk(led)
    led.transition(rid, "cancelled")
    assert client.upserts == [["已取消"]] or client.upserts == ["已取消"], \
        f"钩子把 cancelled 同步为「已取消」: {client.upserts}"
    n = len(client.upserts)
    led.transition(rid, "confirmed", ) if False else None
    # cancelled 是死终态，转不回 confirmed——用另一张单验证 confirmed 不同步
    led.create({"request_id": "INV-20261208-0002", "entity_id": "x1", "invoice_type": "general",
                "status": "parsed", "buyer": {"name": "B", "tax_id": "T"},
                "lines": [], "total_ex_tax": 1.0, "total_tax": 0.06, "total_with_tax": 1.06})
    led.transition("INV-20261208-0002", "confirmed")
    assert len(client.upserts) == n, "转 confirmed 不在默认 statuses，不同步"
    led.reset("INV-20261208-0002")
    assert "待确认" in [x if isinstance(x, str) else x[0] for x in client.upserts], "reset 同步「待确认」"


# 6
def test_expire_waiting_entity_once(tmp_path):
    from bot.listener import InvoiceBot
    s = C._deep_merge(C.DEFAULTS, {"entities": [ENTITY], "feishu": {}, "bitable": {"enabled": False}})
    led = _led(tmp_path)
    sent: list = []

    class FakeClient:
        def send_text(self, *a, **k):
            pass
    bot = object.__new__(InvoiceBot)
    bot.s = s
    bot.ledger = led
    bot.client = FakeClient()
    bot._safe_send = lambda rid, text, **k: sent.append(rid)

    rid_old = _mk(led, "INV-20261208-0001")
    led.transition(rid_old, "waiting_entity",
                   waiting_entity_since=(datetime.now(timezone(timedelta(hours=8)))
                                         - timedelta(minutes=40)).isoformat(timespec="seconds"))
    rid_new = "INV-20261208-0002"
    led.create({"request_id": rid_new, "entity_id": "x1", "invoice_type": "general",
                "status": "confirmed", "buyer": {"name": "B", "tax_id": "T"},
                "lines": [], "total_ex_tax": 1.0, "total_tax": 0.06, "total_with_tax": 1.06})
    led.transition(rid_new, "waiting_entity",
                   waiting_entity_since=datetime.now(timezone(timedelta(hours=8)))
                   .isoformat(timespec="seconds"))
    expired = bot._expire_waiting_entity_once()
    assert expired == [rid_old], "只有超时的那张被清"
    assert led.get(rid_old)["status"] == "cancelled"
    assert led.get(rid_new)["status"] == "waiting_entity", "未超时不动"
    assert sent == [rid_old]


# 7
def test_cmd_reset_syncs_via_hook(tmp_path, monkeypatch, capsys):
    import runner
    s = C._deep_merge(C.DEFAULTS, {"entities": [ENTITY], "bitable": {"enabled": True}, "feishu": {}})
    s["_settings_path"] = str(tmp_path / "settings.yaml")
    led = _led(tmp_path)
    installed: list = []

    class FakeClient:
        upserts: list = []
        def bitable_find_record(self, rid):
            return None
        def bitable_upsert(self, fields, record_id=None):
            FakeClient.upserts.append(fields.get("状态"))
            return "rid"
        def bitable_fields(self):
            return None

    def fake_ledger_and_settings(args):
        install_change_hook(led, FakeClient(), s)
        installed.append(1)
        return s, led
    monkeypatch.setattr(runner, "_ledger_and_settings", fake_ledger_and_settings)
    rid = _mk(led)
    led.transition(rid, "cancelled")
    rc = runner.cmd_reset(SimpleNamespace(request_id=rid, note="test", settings=str(tmp_path / "settings.yaml")))
    out = capsys.readouterr().out
    assert rc == 0 and installed
    assert "待确认" in FakeClient.upserts, f"reset 走钩子同步「待确认」: {FakeClient.upserts}"
