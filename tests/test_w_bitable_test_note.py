"""W-20261202-1106 三小修回归：bitable test 列字段可选 + _field_defs 缓存 + reset 清 note。

真机（2026-12-02 11:05）：
  ① bitable test 第一步 client.bitable_fields() 撞 99991672（应用无 base:field:read），
    写路径验不了——列字段改可选（失败 WARN 继续 upsert，只有 upsert 失败才 FAIL）
  ② BitableSync._field_defs() 每次 sync 都调一次（无权限时白打失败请求）——实例内缓存
    （成功/失败都记，本进程不再重试），record_to_fields 照旧按模板兜底
  ③ ledger reset 不清 note：cancelled（note「人工复核未通过」）→ reset→confirm→filled
    后旧拒绝备注挂在成功记录上误导财务——reset 回 parsed 时与 error/login_steps 并列清
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from bot import config as C
from bot.ledger import Ledger


# ---- ① bitable test：列字段失败不挡写路径 ------------------------------------

def test_bitable_test_fields_optional_then_upsert(tmp_path, monkeypatch, capsys):
    """W-CAP21 步骤 1 改版：默认不写 TEST 行——列字段失败只 WARN，不写、rc=0。
    旧契约（失败继续 upsert）已由设计 §0.7 明确废弃。"""
    import runner

    calls: list = []

    class _StubClient:
        def __init__(self, settings):
            pass
        def token(self):
            return "tok123"
        def get(self, path):
            return {"bot_name": "bot", "open_id": "ou"}
        def bitable_fields(self):
            calls.append("fields")
            raise RuntimeError("99991672 FieldHasNoPermission")
        def bitable_upsert(self, fields):
            calls.append("upsert")
            return "rec1"

    monkeypatch.setattr(runner.C, "load_settings", lambda *a, **k: {"feishu": {"app_id": "cli_x"}})
    import bot.feishu_client as fc_mod
    monkeypatch.setattr(fc_mod, "FeishuClient", _StubClient)
    rc = runner.cmd_bitable(SimpleNamespace(action="test", settings="x", write_probe=False))
    out = capsys.readouterr().out
    assert rc == 0, f"列字段失败不应 FAIL，rc={rc}，输出: {out}"
    assert calls == ["fields"], f"默认不写 TEST 行，实际 {calls}"
    assert "WARN" in out, f"应有跳过说明: {out}"


def test_bitable_test_fails_only_when_upsert_fails(tmp_path, monkeypatch, capsys):
    """守门：--write-probe 下 upsert 失败仍 FAIL（只放宽列字段一步）。"""
    import runner
    import bot.feishu_client as fc_mod
    assert fc_mod.FeishuError is not None

    class _StubClient:
        def __init__(self, settings):
            pass
        def token(self):
            return "tok123"
        def get(self, path):
            return {"bot_name": "bot", "open_id": "ou"}
        def bitable_fields(self):
            raise fc_mod.FeishuError("99991672")
        def bitable_upsert(self, fields):
            raise fc_mod.FeishuError("perm denied")

    monkeypatch.setattr(runner.C, "load_settings", lambda *a, **k: {"feishu": {"app_id": "cli_x"}})
    monkeypatch.setattr(fc_mod, "FeishuClient", _StubClient)
    rc = runner.cmd_bitable(SimpleNamespace(action="test", settings="x", write_probe=True))
    assert rc == 1, "upsert 失败必须 FAIL"


# ---- ② _field_defs 缓存 -------------------------------------------------------

def test_field_defs_cached_across_syncs(tmp_path, monkeypatch):
    from bot.bitable_sync import BitableSync
    from bot.feishu_client import FeishuClient

    counts = {"fields": 0}

    class _StubClient(FeishuClient):
        def bitable_fields(self):
            counts["fields"] += 1
            raise RuntimeError("99991672")
        def bitable_find_record(self, rid):
            return "rec_x"
        def bitable_upsert(self, fields, record_id=None):
            return record_id or "rec_x"

    s = {"bitable": {"enabled": True}, "entities": [{"entity_id": "x1", "name": "E"}]}
    led = Ledger(tmp_path / "ledger.jsonl")
    bs = BitableSync(_StubClient.__new__(_StubClient), led, s, enabled=True)
    bs.c = _StubClient.__new__(_StubClient)
    bs.c.bitable = lambda: None  # 占位，防误用

    rec = {"request_id": "INV-1", "status": "pending", "buyer": {"name": "B", "tax_id": "T"},
           "lines": [], "total_ex_tax": 1.0, "total_tax": 0.06, "total_with_tax": 1.06}
    bs.sync(rec)
    bs.sync(rec)
    assert counts["fields"] == 1, f"失败定义必须缓存（本进程不再重试），实际调用 {counts['fields']} 次"

    # 成功路径同样缓存
    counts["fields"] = 0

    class _OkClient(_StubClient):
        def bitable_fields(self):
            counts["fields"] += 1
            return [{"field_name": "状态", "property": {"multiple": False}}]

    bs2 = BitableSync(_OkClient.__new__(_OkClient), led, s, enabled=True)
    bs2.c = _OkClient.__new__(_OkClient)
    bs2.sync(rec)
    bs2.sync(rec)
    assert counts["fields"] == 1, f"成功定义同样只取一次，实际 {counts['fields']} 次"


# ---- ③ reset 清 note ----------------------------------------------------------

def test_reset_clears_stale_note(tmp_path):
    led = Ledger(tmp_path / "ledger.jsonl")
    rid = led.next_request_id()
    led.create({"request_id": rid, "entity_id": "x1", "invoice_type": "general",
                "status": "pending", "buyer": {"name": "B", "tax_id": "T"},
                "lines": [], "total_ex_tax": 1.0, "total_tax": 0.06, "total_with_tax": 1.06})
    led.transition(rid, "parsed")
    led.transition(rid, "confirmed")
    led.transition(rid, "cancelled", note="人工复核未通过")
    rec = led.reset(rid)
    assert not rec.get("note"), f"reset 必须清旧 note（过时拒绝备注会误导财务），实际 {rec.get('note')!r}"
    led.transition(rid, "confirmed")
    led.transition(rid, "filled")
    rec = led.get(rid)
    assert not rec.get("note"), "filled 后 note 仍须为空（无新 note 时）"

    # 守门：新 note 正常写入不受影响
    rec = led.transition(rid, "cancelled", note="财务回复 N 拒绝")
    assert rec["note"] == "财务回复 N 拒绝"
