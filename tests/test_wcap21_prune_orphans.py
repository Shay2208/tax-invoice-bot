# -*- coding: utf-8 -*-
"""W-CAP21 ①c：bitable sync --prune-orphans（孤儿只报不删 / 有发票号永不删 / prefix / --delete）。"""
from __future__ import annotations

from types import SimpleNamespace

from bot import config as C
from bot.bitable_sync import delete_orphans, find_orphans
from bot.ledger import Ledger

ROW = lambda rid, inv="": {"record_id": "rec_" + rid, "fields": {"申请单号": rid, "发票号码": inv}}


class FakeClient:
    def __init__(self, rows):
        self.rows = rows
        self.deleted: list = []
    def bitable_list_records(self, field_names=None):
        return self.rows
    def bitable_delete_records(self, ids):
        self.deleted.extend(ids)


def _led(tmp_path, local_ids):
    led = Ledger(tmp_path / "ledger.jsonl")
    for rid in local_ids:
        led.create({"request_id": rid, "entity_id": "x1", "invoice_type": "general",
                    "status": "pending", "buyer": {"name": "B", "tax_id": "T"},
                    "lines": [], "total_ex_tax": 1.0, "total_tax": 0.06, "total_with_tax": 1.06})
    return led


def test_orphans_found_local_rows_kept(tmp_path):
    led = _led(tmp_path, ["INV-20261208-0001"])
    client = FakeClient([ROW("INV-20261208-0001"), ROW("INV-20261208-0099"), ROW("INV-20261208-0088")])
    orphans, protected, scanned = find_orphans(led, client)
    assert scanned == 3
    assert sorted(o["request_id"] for o in orphans) == ["INV-20261208-0088", "INV-20261208-0099"]
    assert protected == []


def test_orphan_with_invoice_no_protected(tmp_path):
    led = _led(tmp_path, ["INV-20261208-0001"])
    client = FakeClient([ROW("INV-20261208-0099", inv="26442000000000000001")])
    orphans, protected, _ = find_orphans(led, client)
    assert orphans == [] and len(protected) == 1, "有发票号的孤儿永不删（疑似本地误删）"
    assert protected[0]["invoice_no"] == "26442000000000000001"


def test_prefix_filter_and_text_segments(tmp_path):
    led = _led(tmp_path, [])
    # text 段数组形态（飞书 text 字段回读是 [{type:text,text:...}]）
    row = {"record_id": "r0", "fields": {"申请单号": [{"type": "text", "text": "TEST-120000"}]}}
    client = FakeClient([row, ROW("OTHER-1")])
    orphans, _, scanned = find_orphans(led, client, prefix="TEST")
    assert scanned == 1 and orphans[0]["request_id"] == "TEST-120000", "prefix 过滤 + text 段拼接"
    assert all(not o["request_id"].startswith("OTHER") for o in orphans)


def test_delete_orphans_batches(tmp_path):
    led = _led(tmp_path, [])
    orphans = [{"request_id": f"TEST-{i:06d}", "record_id": f"r{i}"} for i in range(3)]
    client = FakeClient([])
    deleted, failed = delete_orphans(client, orphans)
    assert deleted == ["r0", "r1", "r2"] and failed == []


def test_cli_prune_report_then_delete(tmp_path, monkeypatch, capsys):
    import runner
    s = C._deep_merge(C.DEFAULTS, {"entities": [], "feishu": {"app_id": "cli_x"},
                                   "bitable": {"enabled": True, "app_token": "APP", "table_id": "TBL"}})
    s["_settings_path"] = str(tmp_path / "settings.yaml")
    led = _led(tmp_path, ["INV-20261208-0001"])
    rows = [ROW("INV-20261208-0001"), ROW("INV-20261208-0099"),
            ROW("INV-20261208-0077", inv="26442000000000000009")]

    FakeClient_base = FakeClient   # CLI 用真 FakeClient（实例属性 rows）
    instances: list = []
    orig_init = FakeClient.__init__

    def _init(self, rws):
        instances.append(self)
        orig_init(self, rws)
    FakeClient.__init__ = _init
    monkeypatch.setattr(C, "load_settings", lambda path=None: s)
    monkeypatch.setattr("bot.feishu_client.FeishuClient", lambda settings: FakeClient(rows))
    # 默认只报告
    rc = runner.cmd_bitable(SimpleNamespace(action="sync", settings="x", prune_orphans=True,
                                            delete=False, prefix=["INV"]))
    out = capsys.readouterr().out
    assert rc == 0 and not instances[0].deleted, "默认零删除"
    assert "疑似误删" in out and "INV-20261208-0077" in out and "孤儿: INV-20261208-0099" in out
    # --delete：只删无发票号孤儿
    rc = runner.cmd_bitable(SimpleNamespace(action="sync", settings="x", prune_orphans=True,
                                            delete=True, prefix=["INV"]))
    out = capsys.readouterr().out
    assert rc == 0 and instances[1].deleted == ["rec_INV-20261208-0099"], \
        f"只删可删孤儿，实际 {[i.deleted for i in instances]}"
    assert "已删 1 行" in out
