# -*- coding: utf-8 -*-
"""W-CAP22 步骤 6：事件流水 + health（纯文件替身，零网络不碰 9222）。
事件追加顺序与字段 / 只读汇总 / 成功率只统计带 request_id / 4 条告警逐条触发与不触发 /
EntitySwitchFailed 落 waiting_entity（收尾包冲突 ③）。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from bot import config as C
from bot import session_events as SE
from bot import tax_blue as tb
from bot.entity_switch import EntitySwitchFailed

TZ8 = timezone(timedelta(hours=8))


def settings(tmp_path):
    s = C._deep_merge(C.DEFAULTS, {"entities": [{"entity_id": "x1", "name": "示例物流",
                                                 "person_id": "p1"}],
                                   "bitable": {"enabled": False}})
    s["paths"] = dict(s["paths"])
    s["paths"]["data_dir"] = str(tmp_path / "data")
    return s


# ---- 追加与字段 ----

def test_1_append_fields_and_order(tmp_path):
    s = settings(tmp_path)
    SE.append(s, "login_ok", entity_id="x1", person_id="p1", request_id="R1",
              reason="ok", elapsed_sec=84.2)
    SE.append(s, "logout_ok", entity_id="x1", person_id="p1", reason="finalize(issued)")
    ev = SE.read_all(s)
    assert [e["kind"] for e in ev] == ["login_ok", "logout_ok"]     # 只追加、按序
    assert ev[0]["request_id"] == "R1" and ev[0]["elapsed_sec"] == 84.2
    assert "request_id" not in ev[1]                                # 可选字段缺省不写
    datetime.fromisoformat(ev[0]["ts"])                             # ts 可解析


def test_2_append_swallows_errors(tmp_path, monkeypatch):
    s = settings(tmp_path)

    def boom(*a, **k):
        raise OSError("disk full")
    # 只 patch 写入口（write_text）；全局 patch open 会波及 conftest 守门 fixture
    # 的 read_bytes 快照（2026-12-08 守门上线后）。
    monkeypatch.setattr(SE.Path, "write_text", boom, raising=False)
    SE.append(s, "login_ok", entity_id="x1")                        # 不抛 = 主流程不受影响


# ---- 汇总与告警 ----

def _seed(s, rows):
    import json
    p = SE.events_path(s)
    p.parent.mkdir(parents=True, exist_ok=True)
    now = datetime.now(TZ8)
    with p.open("w", encoding="utf-8") as f:
        for kind, age_min, rid in rows:
            f.write(json.dumps({
                "ts": (now - timedelta(minutes=age_min)).isoformat(),
                "kind": kind, "entity_id": "x1", "person_id": "p1",
                **({"request_id": rid} if rid else {}), "reason": "x"}) + "\n")


def test_3_summary_counts_only_request_id_events(tmp_path):
    s = settings(tmp_path)
    _seed(s, [("login_ok", 10, "R1"), ("login_fail", 20, "R2"),
              ("login_ok", 5, "")])                                  # items-scan 不计
    sm = SE.summarize(s)
    assert sm["login_24h"]["samples"] == 2 and sm["login_24h"]["ok"] == 1
    assert sm["last_login"]["kind"] == "login_fail"


def test_4_alert_waiting_login(tmp_path):
    s = settings(tmp_path)
    from bot.ledger import Ledger
    led = Ledger(tmp_path / "ledger.jsonl")
    rid = led.next_request_id()
    led.create({"request_id": rid, "entity_id": "x1", "invoice_type": "general",
                "status": "waiting_login", "buyer": {"name": "B", "tax_id": "T"},
                "lines": [], "total_ex_tax": 1.0, "total_tax": 0.06, "total_with_tax": 1.06})
    assert any("待登录单" in a for a in SE.summarize(s)["alerts"])


def test_5_alert_login_fail_recent(tmp_path):
    s = settings(tmp_path)
    _seed(s, [("login_fail", 10, "R1")])
    assert any("60 分钟内没有成功" in a for a in SE.summarize(s)["alerts"])


def test_5b_no_alert_when_logout_ok_after_fail(tmp_path):
    s = settings(tmp_path)
    _seed(s, [("login_fail", 20, "R1"), ("logout_ok", 10, "R1")])
    assert not any("60 分钟内没有成功" in a for a in SE.summarize(s)["alerts"])


def test_6_alert_logout_fail_no_recovery(tmp_path):
    s = settings(tmp_path)
    _seed(s, [("logout_fail", 30, "R1")])
    assert any("仍在线" in a or "logout_fail" in a for a in SE.summarize(s)["alerts"])
    _seed(s, [("logout_fail", 30, "R1"), ("login_ok", 5, "R2")])
    assert not any("仍在线" in a or "logout_fail" in a for a in SE.summarize(s)["alerts"])


def test_7_alert_low_24h_rate(tmp_path):
    s = settings(tmp_path)
    rows = [("login_fail", 600, "R1"), ("login_fail", 500, "R2"),
            ("login_fail", 400, "R3"), ("login_ok", 300, "R4"),
            ("login_fail", 200, "R5")]                              # 1/5 = 20%
    _seed(s, rows)
    sm = SE.summarize(s)
    assert sm["login_24h"]["rate"] == 0.2
    assert any("成功率" in a for a in sm["alerts"])


def test_8_no_rate_alert_below_5_samples(tmp_path):
    s = settings(tmp_path)
    _seed(s, [("login_fail", 60, "R1"), ("login_fail", 50, "R2")])
    assert not any("成功率" in a for a in SE.summarize(s)["alerts"])


# ---- 冲突 ③：登录后身份核对不符 → waiting_entity ----

def test_9_post_login_mismatch_lands_waiting_entity(tmp_path, monkeypatch):
    s = C._deep_merge(C.DEFAULTS, {"entities": [{"entity_id": "x1", "name": "示例物流",
                                                 "person_id": "p1"}],
                                   "bitable": {"enabled": False},
                                   "tax": {"session_mode": "on_demand"}})
    s["paths"] = dict(s["paths"])
    s["paths"]["data_dir"] = str(tmp_path / "data")

    class FakeSess:
        def __init__(self):
            self.notify = None
            self.entity = s["entities"][0]
    from bot import ledger as LD
    led = LD.Ledger(tmp_path / "ledger.jsonl")
    rid = led.next_request_id()
    led.create({"request_id": rid, "entity_id": "x1", "invoice_type": "general",
                "status": "confirmed", "buyer": {"name": "B", "tax_id": "T"},
                "lines": [], "total_ex_tax": 1.0, "total_tax": 0.06, "total_with_tax": 1.06})
    monkeypatch.setattr(tb, "_session_scope",
                        lambda *a, **k: _null_scope())
    rec = tb.run_blue_invoice(s, led, rid, dry_run=True)
    assert rec["status"] == "waiting_entity", f"应落 waiting_entity，实际 {rec['status']}"
    assert "身份核对不符" in (rec.get("note") or "")


class _null_scope:
    def __call__(self, *a, **k):
        return self

    def __enter__(self):
        ns = SimpleNamespace(notify=None, page=None)
        ns.ensure_session = lambda provider=None: (_ for _ in ()).throw(
            EntitySwitchFailed("登录主体 ≠ 申请主体（只核对不切换）",
                               screenshot="<shot>", found="x2"))
        return ns

    def __exit__(self, *exc):
        return False
