# -*- coding: utf-8 -*-
"""W28 独立验收补充用例（Chief 指定 ①~④）。全部落 tmp，零真实写入。"""
from __future__ import annotations

import json
from types import SimpleNamespace

from bot import config as C
from bot import ledger_purge as LP
from bot.bitable_sync import delete_orphans, find_orphans
from bot.ledger import Ledger


def _rec(rid, status="cancelled", **kw):
    d = {"request_id": rid, "entity_id": "x1", "invoice_type": "general", "status": status,
         "buyer": {"name": "B", "tax_id": "T"}, "lines": [],
         "total_ex_tax": 1.0, "total_tax": 0.06, "total_with_tax": 1.06,
         "created_at": "2026-12-08T10:00:00+08:00"}
    d.update(kw)
    return d


def _file(tmp_path, recs):
    p = tmp_path / "ledger.jsonl"
    p.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in recs), encoding="utf-8")
    return p


# ① 回调抛异常 → 台账写入不受影响（transition 仍成功且文件含新状态）
def test_on_change_exception_does_not_break_write(tmp_path, monkeypatch):
    import bot.ledger as L
    monkeypatch.setattr(L.log, "warning", lambda *a, **k: None)
    p = _file(tmp_path, [_rec("A", status="parsed")])
    led = Ledger(p, on_change=lambda *a: (_ for _ in ()).throw(RuntimeError("网络炸了")))
    rec = led.transition("A", "cancelled", note="x")
    assert rec["status"] == "cancelled"
    lines = p.read_text(encoding="utf-8").strip().splitlines()
    assert json.loads(lines[-1])["status"] == "cancelled", "回调抛异常后台账文件仍写入了新快照"


# ② 校验期间源文件被改 → PurgeError 且临时文件被清掉（apply_purge 层）
def test_sha_guard_cleans_tmp(tmp_path):
    p = _file(tmp_path, [_rec("A"), _rec("B", status="cancelled")])
    def mutate():
        with p.open("ab") as f:
            f.write(json.dumps(_rec("C"), ensure_ascii=False).encode() + b"\n")
    try:
        LP.apply_purge(p, ["A"], backup_dir=tmp_path / "bak", fake_mutate=mutate)
        raised = False
    except LP.PurgeError:
        raised = True
    assert raised, "源文件被并发修改必须拒替换"
    assert not (tmp_path / "ledger.jsonl.purge-tmp").exists(), "临时文件必须被清掉"
    assert p.read_text(encoding="utf-8").count('"request_id"') == 3, "源文件未被替换"


# ②b CLI 层：apply_purge 抛 PurgeError → cmd_ledger_purge 捕获、打印原因、rc=3，
# 异常不外溢（W30 修复后的行为；原缺陷存证见 git 历史）。
def test_cli_purge_rc_on_purgeerror(tmp_path, monkeypatch, capsys):
    import runner
    s = C._deep_merge(C.DEFAULTS, {"entities": [], "feishu": {}, "bitable": {"enabled": False}})
    s["_settings_path"] = str(tmp_path / "settings.yaml")
    monkeypatch.setattr(C, "load_settings", lambda path=None: s)
    monkeypatch.setattr(LP, "listener_running", lambda: False)
    p = _file(tmp_path, [_rec("INV-20261208-0001")])
    monkeypatch.setattr(C, "ledger_path", lambda s: p)
    monkeypatch.setattr(LP, "apply_purge", lambda *a, **k: (_ for _ in ()).throw(LP.PurgeError("SHA 不一致")))
    args = SimpleNamespace(ids=["INV-20261208-0001"], cancelled=False, apply=True,
                           force=False, settings=str(tmp_path / "settings.yaml"))
    rc = runner.cmd_ledger_purge(args)   # 不再抛异常
    out = capsys.readouterr().out
    assert rc == 3, f"校验失败必须 rc=3，实际 {rc}"
    assert "SHA 不一致" in out, "失败原因要打印给用户"


# ③ --cancelled 混有不可删单 → 跳过 + 原因，不中止
def test_cli_cancelled_skips_unpurgeable(tmp_path, monkeypatch, capsys):
    import runner
    s = C._deep_merge(C.DEFAULTS, {"entities": [], "feishu": {}, "bitable": {"enabled": False}})
    s["_settings_path"] = str(tmp_path / "settings.yaml")
    monkeypatch.setattr(C, "load_settings", lambda path=None: s)
    monkeypatch.setattr(LP, "listener_running", lambda: False)
    p = _file(tmp_path, [
        _rec("INV-20261208-0001", status="cancelled"),
        _rec("INV-20261208-0002", status="cancelled", invoice_no="26123456"),
        _rec("INV-20261208-0003", status="cancelled", files={"pdf": "x.pdf"}),
    ])
    monkeypatch.setattr(C, "ledger_path", lambda s: p)
    args = SimpleNamespace(ids=[], cancelled=True, apply=False,
                           settings=str(tmp_path / "settings.yaml"))
    rc = runner.cmd_ledger_purge(args)
    out = capsys.readouterr().out
    assert rc == 0 and "跳过" in out and "发票号码" in out and "发票文件" in out
    assert p.read_text(encoding="utf-8").count('"request_id"') == 3, "dry-run 零落盘"


# ④ prune-orphans：protected（带发票号孤儿）不产生删除调用
def test_prune_orphans_protected_never_deleted():
    class FakeClient:
        def __init__(self):
            self.deleted = []
        def bitable_list_records(self, field_names):
            f = lambda rid, inv: {"record_id": "rec_" + rid, "fields": {"申请单号": rid, "发票号码": inv}}
            return [f("INV-20261208-0001", ""),      # 本地有
                    f("INV-20261208-0002", ""),      # 孤儿可删
                    f("INV-20261208-0003", "26123"), # protected
                    f("TEST-123", "")]
        def bitable_delete_records(self, ids):
            self.deleted.extend(ids)
            return {"failed": []}
    fc = FakeClient()
    class FakeLedger:
        def all(self):
            return {"INV-20261208-0001": {}}
    orphans, protected, scanned = find_orphans(FakeLedger(), fc)
    assert scanned == 3, "scanned 只统计 INV-* 前缀行（TEST-123 不计入）"
    assert [x["request_id"] for x in protected] == ["INV-20261208-0003"]
    deleted, failed = delete_orphans(fc, orphans)
    assert deleted == ["rec_INV-20261208-0002"] and not failed
    assert "rec_INV-20261208-0003" not in fc.deleted and fc.deleted == ["rec_INV-20261208-0002"], \
        "protected 行绝不进删除调用"
