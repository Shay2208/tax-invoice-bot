# -*- coding: utf-8 -*-
"""W-CAP21 步骤 7：FieldNamer + record_to_fields / bitable_check_one 接线（§4.3 八条）。"""
import json
from pathlib import Path

import pytest

from bot.bitable_fields import FINANCE_TO_LEGACY, LEGACY_TO_FINANCE, FieldNamer
from bot.bitable_sync import record_to_fields
from bot import config as C

ROOT = Path(__file__).resolve().parent.parent

ENTITY = {"entity_id": "x1", "name": "示例物流有限公司", "tax_id": "91440400MADEMO0001"}

REC = {
    "request_id": "INV-20261208-0001", "entity_id": "x1", "status": "issued",
    "chat_id": "oc_grp1", "source": "群聊", "buyer": {"name": "客户甲", "tax_id": "9111"},
    "invoice_type": "general", "business_type": "freight",
    "lines": [{"name": "运输服务", "qty": 1, "price": 100, "tax_rate": 0.09, "amount_with_tax": 100}],
    "total_ex_tax": 100, "total_tax": 9, "total_with_tax": 109,
    "invoice_no": "26120001", "ref_no": "HT-01", "remark": "11月运费",
    "price_includes_tax": False, "price_includes_tax_source": "explicit",
    "created_at": "2026-12-08T10:00:00+08:00", "updated_at": "2026-12-08T11:00:00+08:00",
    "issued_at": "2026-12-08T11:30:00+08:00",
}


def _names(mode):
    finance = set(LEGACY_TO_FINANCE.values())
    legacy = set(LEGACY_TO_FINANCE)
    if mode == "legacy":
        return frozenset(legacy | (finance - set(LEGACY_TO_FINANCE.values())))
    if mode == "finance":
        return frozenset(finance | (legacy - set(LEGACY_TO_FINANCE)))
    if mode == "half":     # 新旧各一半（迁移中）：主体/票类 已改，其余旧名
        return frozenset({"开票主体", "发票类型"} | (legacy - {"主体", "票类"}))
    return frozenset(legacy | finance)   # both


# ---- 1/2/3/4：两套列名下的产出键 ----

def test_1_live_all_legacy_old_keys_and_select_shape():
    f = record_to_fields(REC, ENTITY, None, namer=FieldNamer(_names("legacy"), "legacy"))
    assert "主体" in f and "开票主体" not in f
    assert f["票类"] == "数电票（普通发票）"      # multiple=False → 裸字符串
    assert f["状态"] == "已开票"
    assert f["测试"] is False or f["测试"] == False


def test_2_live_all_finance_new_keys():
    f = record_to_fields(REC, ENTITY, None, namer=FieldNamer(_names("finance"), "legacy"))
    assert "开票主体" in f and "主体" not in f
    assert f["发票类型"] == "数电票（普通发票）"
    assert f["金额口径"] == "不含税"


def test_3_half_migrated_each_column_resolves_to_existing():
    f = record_to_fields(REC, ENTITY, None, namer=FieldNamer(_names("half"), "legacy"))
    assert "开票主体" in f and "发票类型" in f          # 线上已改的落新名
    assert "项目明细" in f and "开票项目" not in f      # 未改的落旧名


def test_4_both_present_uses_naming_with_one_warning(caplog):
    import logging
    with caplog.at_level(logging.WARNING, logger="bot.bitable_fields"):
        f1 = record_to_fields(REC, ENTITY, None, namer=FieldNamer(_names("both"), "legacy"))
    assert "主体" in f1 and "开票主体" not in f1
    assert sum("新旧列名" in r.message for r in caplog.records) == 1   # 告警一次（实例内去重）
    f2 = record_to_fields(REC, ENTITY, None, namer=FieldNamer(_names("both"), "finance"))
    assert "开票主体" in f2


def test_5_no_live_names_falls_back_to_setting():
    assert "主体" in record_to_fields(REC, ENTITY, None, namer=FieldNamer(None, "legacy"))
    assert "开票主体" in record_to_fields(REC, ENTITY, None, namer=FieldNamer(None, "finance"))


# ---- 6：bitable_check_one 两套列名 ----

class _FakeClient:
    def __init__(self, live_names_mode, fields_mode="ok"):
        self.mode = live_names_mode
        self.fields_mode = fields_mode

    def bitable_fields(self):
        if self.fields_mode == "fail":
            raise RuntimeError("no perm")
        return [{"field_name": n, "field_id": f"fld{n}"} for n in _names(self.mode)]

    def bitable_find_record(self, rid):
        return "rec1"

    def bitable_get_record(self, rid, record_id=None):
        # 表值用「线上列名」的同一套键存
        namer = FieldNamer(_names(self.mode), "legacy")
        expect = record_to_fields(REC, ENTITY, None, namer=namer)
        return {"record_id": "rec1", "fields": expect}


def test_6_check_one_zero_problems_both_modes_and_mismatch_detected():
    import runner as R
    led = None
    s = C._deep_merge(C.DEFAULTS, {
        "entities": [ENTITY],
        "bitable": {"enabled": True, "app_token": "a", "table_id": "t", "field_naming": "legacy"}})
    for mode in ("legacy", "finance", "half"):
        c = _FakeClient(mode)
        namer = FieldNamer(frozenset(f["field_name"] for f in c.bitable_fields()), "legacy")
        n, lines = R.bitable_check_one(led, c, s, REC, namer=namer)
        assert n == 0, (mode, lines)
    # 表值用错套列名 → 「表字段为空」
    c = _FakeClient("finance")
    namer = FieldNamer(_names("legacy"), "legacy")
    n, lines = R.bitable_check_one(led, c, s, REC, namer=namer)
    assert n > 0 and any("表字段为空" in ln for ln in lines)


# ---- 7：legacy_names 与常量一致 ----

def test_7_config_legacy_names_match_constant():
    fields = json.loads((ROOT / "config" / "bitable_fields.json").read_text(encoding="utf-8"))
    got = {ln: f["name"] for f in fields for ln in (f.get("legacy_names") or [])}
    assert got == LEGACY_TO_FINANCE
    assert FINANCE_TO_LEGACY == {v: k for k, v in got.items()}


# ---- 8：未传 namer 行为不变（旧名键，单选形态不变） ----

def test_8_no_namer_unchanged_legacy_behavior():
    f = record_to_fields(REC, ENTITY, None)
    assert "主体" in f and "票类" in f
    assert f["票类"] == "数电票（普通发票）"
    # 同步类也不炸：BitableSync._namer 在无 client 时兜底 legacy
    from bot.bitable_sync import BitableSync
    class _C:
        bitable = {}
    bs = BitableSync(_C(), None, {"bitable": {"enabled": True}})
    assert bs._namer().col("开票主体") == "主体"
