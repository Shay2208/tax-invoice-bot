r"""秒级纯逻辑 smoke：不碰浏览器、不联网、不碰真数据。  运行: .venv\Scripts\python.exe -m pytest -q"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from bot import config as C
from bot.ledger import Ledger, LedgerError
from bot.parser import ParseError, load_inbox_file, parse_request

SETTINGS = {
    "entities": [
        {"entity_id": "a", "name": "珠海甲科技有限公司", "tax_id": "91440400AAAA", "username": "u1", "password_key": "a/p",
         "default_invoice_type": "general", "is_default": True},
        {"entity_id": "b", "name": "珠海乙贸易有限公司", "tax_id": "91440400BBBB", "username": "u2", "password_key": "b/p",
         "default_invoice_type": "special", "is_default": False, "aliases": ["乙公司"]},
    ]
}


@pytest.fixture
def ledger(tmp_path: Path) -> Ledger:
    return Ledger(tmp_path / "ledger.jsonl")


def _req(**over):
    d = {
        "buyer": {"name": "深圳丙有限公司", "tax_id": "91440300CCCCCCCCCC", "email": "ap@cc.com",
                  "address": "深圳市南山区XX路1号", "phone": "0755-12345678", "bank": "招行深圳分行", "account": "123456789012"},
        "lines": [{"name": "技术服务费", "qty": 1, "price": 10000.00, "tax_rate": 0.06}],
        "remark": "测试",
    }
    d.update(over)
    return d


# ---------- ledger ----------
def test_ledger_lifecycle(ledger: Ledger):
    rid = ledger.next_request_id()
    assert rid.startswith("INV-") and rid.endswith("-0001")
    rec = ledger.create({"request_id": rid, "entity_id": "a", "status": "pending", "lines": []})
    assert rec["status"] == "pending" and rec["history"][0]["to"] == "pending"
    ledger.transition(rid, "parsed"); ledger.transition(rid, "confirmed")
    assert ledger.get(rid)["status"] == "confirmed"
    assert ledger.next_request_id().endswith("-0002")
    # 回退非法
    with pytest.raises(LedgerError):
        ledger.transition(rid, "parsed")
    # 终态后不可再转
    ledger.transition(rid, "issued", invoice_no="25442000000123456789")
    with pytest.raises(LedgerError):
        ledger.transition(rid, "failed")


def test_ledger_amounts_reconcile(ledger: Ledger):
    rec = {"lines": [
        {"name": "A", "qty": 3, "price": 333.33, "tax_rate": 0.13},
        {"name": "B", "qty": 1, "price": 1000, "tax_rate": 0.06},
    ]}
    errs = ledger.validate_amounts(rec)
    assert errs == [], errs
    assert rec["lines"][0]["amount"] == 999.99 and rec["lines"][0]["tax"] == 130.0
    assert rec["lines"][1]["tax"] == 60.0
    assert rec["total_ex_tax"] == 1999.99 and rec["total_tax"] == 190.0 and rec["total_with_tax"] == 2189.99
    # 合计不一致要报错
    rec2 = {"lines": [{"name": "A", "qty": 1, "price": 100, "tax_rate": 0.06}], "total_with_tax": 999}
    assert any("价税合计" in e for e in ledger.validate_amounts(rec2))
    assert ledger.validate_amounts({"lines": []}) == ["明细为空"]


# ---------- parser ----------
def test_parse_general_ok_and_defaults():
    rec = parse_request(_req(), SETTINGS)
    assert rec["entity_id"] == "a" and rec["invoice_type"] == "general"
    assert rec["total_with_tax"] == 10600.0 and rec["lines"][0]["tax"] == 600.0


def test_parse_resolve_entity_by_name_and_special_fields_optional():
    rec = parse_request(_req(entity="乙贸易"), SETTINGS)  # 文本是名称子串
    assert rec["entity_id"] == "b" and rec["invoice_type"] == "special"
    assert parse_request(_req(entity="给乙公司开票"), SETTINGS)["entity_id"] == "b"  # alias
    # R-024：专票购买方 地址/电话/开户行/账号 四项非必选（税局页面无 *）——缺了不报错
    b = _req(entity="乙贸易"); del b["buyer"]["bank"]
    rec2 = parse_request(b, SETTINGS)
    assert rec2["invoice_type"] == "special" and not rec2["buyer"].get("bank")
    with pytest.raises(ParseError):
        parse_request(_req(entity="珠海"), SETTINGS)  # 匹配两个 → 歧义


def test_parse_rejects_bad_tax_id_email_and_amount():
    with pytest.raises(ParseError) as ei:
        parse_request(_req(buyer={"name": "x", "tax_id": "abc", "email": "bad"}), SETTINGS)
    msgs = " ".join(ei.value.errors)
    assert "税号" in msgs and "邮箱" in msgs
    with pytest.raises(ParseError) as ei:
        parse_request(_req(total_with_tax=1), SETTINGS)
    assert any("价税合计" in e for e in ei.value.errors)
    with pytest.raises(ParseError):
        parse_request({"buyer": {"name": "x", "tax_id": "91440300CCCCCCCCCC"}, "lines": []}, SETTINGS)


def test_load_inbox_file(tmp_path: Path):
    f = tmp_path / "r.json"; f.write_text(json.dumps(_req()), encoding="utf-8")
    assert load_inbox_file(f, SETTINGS)["entity_id"] == "a"
    f.write_text("{bad", encoding="utf-8")
    with pytest.raises(ParseError):
        load_inbox_file(f, SETTINGS)


# ---------- config ----------
def test_resolve_entity():
    assert C.resolve_entity(SETTINGS, "a")["entity_id"] == "a"
    assert C.resolve_entity(SETTINGS, "乙贸易")["entity_id"] == "b"       # 文本是名称子串
    assert C.resolve_entity(SETTINGS, "给乙公司开票")["entity_id"] == "b"  # alias
    assert C.resolve_entity(SETTINGS, "珠海乙贸易有限公司开票")["entity_id"] == "b"  # 全名包含
    assert C.resolve_entity(SETTINGS, "珠海") is None                       # 歧义
    assert C.resolve_entity(SETTINGS, "不存在的公司") is None
    assert C.default_entity(SETTINGS)["entity_id"] == "a"


def test_validate_settings_rejects_two_defaults():
    s = json.loads(json.dumps(SETTINGS)); s["entities"][1]["is_default"] = True
    with pytest.raises(C.ConfigError):
        C.validate_settings(s)


def _fs_settings() -> dict:
    s = json.loads(json.dumps(SETTINGS))
    return C._deep_merge(C.DEFAULTS, s)


def test_feishu_rules_and_user_defaults():
    s = _fs_settings()
    s["feishu"]["user_entity_defaults"] = {"ou_fin": "b"}
    s["feishu"]["allowed_users"] = ["ou_fin"]
    s["feishu"]["allowed_chats"] = ["oc_1"]
    C.validate_settings(s)
    assert C.entity_for_user(s, "ou_fin")["entity_id"] == "b"
    assert C.entity_for_user(s, "ou_other") is None
    assert C.feishu_allowed_user(s, "ou_fin") and not C.feishu_allowed_user(s, "ou_other")
    assert C.feishu_allowed_chat(s, "oc_1") and not C.feishu_allowed_chat(s, "oc_2")
    # 白名单留空 = 全放行
    assert C.feishu_allowed_user(SETTINGS, "anyone") and C.feishu_allowed_chat(SETTINGS, "oc_x")


def test_feishu_keyword_and_bitable_validation():
    s = _fs_settings(); s["feishu"]["approve_keyword"] = "确认"
    with pytest.raises(C.ConfigError, match="不能相同"):
        C.validate_settings(s)
    s = _fs_settings(); s["feishu"]["user_entity_defaults"] = {"ou_x": "nope"}
    with pytest.raises(C.ConfigError, match="不是 settings.yaml 里的主体"):
        C.validate_settings(s)
    s = _fs_settings(); s["bitable"] = {"enabled": True, "app_token": "bascn1", "table_id": ""}
    with pytest.raises(C.ConfigError, match="app_token 与 table_id"):
        C.validate_settings(s)
    s["bitable"]["table_id"] = "tbl1"
    C.validate_settings(s)
