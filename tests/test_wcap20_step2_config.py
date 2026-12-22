# -*- coding: utf-8 -*-
"""W-CAP20 步骤 2：新配置结构（natural_persons / items.<id>.yaml / buyers.yaml / exclude_words / config check）。
全部纯替身（tmp 目录 + 假 settings），不碰浏览器不碰 9222。"""
import textwrap
import warnings
from pathlib import Path

import pytest
import yaml

from bot import config as C
from bot.parser import parse_request, ParseError

ENTITY_OLD = {
    "entity_id": "x1", "name": "示例物流", "tax_id": "91A",
    "username": "13800000000", "password_key": "x1/password",
    "aliases": ["物流"], "exclude_words": ["别找物流公司"],
    "items": ["运输服务", "积木熊"], "item_aliases": {"运费": "运输服务"},
    "item_rates": {"运输服务": 0.09, "积木熊": 0.13}, "freight_items": ["运输服务"],
    "finance_open_ids": ["ou_f1", "ou_f2"], "is_default": True,
    "default_invoice_type": "general",
}


def _write_settings(tmp: Path, doc: dict) -> Path:
    p = tmp / "settings.yaml"
    p.write_text(yaml.safe_dump(doc, allow_unicode=True), encoding="utf-8")
    return p


def _load(tmp: Path, doc: dict) -> dict:
    return C.load_settings(_write_settings(tmp, doc))


def _doc(entities=None, **kw):
    d = {"feishu": {"app_id": "cli_x", "finance_open_ids": ["ou_g1"]},
         "entities": entities if entities is not None else [dict(ENTITY_OLD)]}
    d.update(kw)
    return d


# ---------- 1. 旧结构内存自动迁移（settings.yaml 文件不动，WARNING 恰一次） ----------
def test_legacy_migration_in_memory(tmp_path, caplog):
    p = _write_settings(tmp_path, _doc())
    before = p.read_text(encoding="utf-8")
    import logging
    with caplog.at_level(logging.WARNING, logger="bot.config"):
        s = C.load_settings(p)
    assert len([r for r in caplog.records if "旧版结构" in r.getMessage()]) == 1, "WARNING 恰一次"
    e = s["entities"][0]
    assert e["person_id"] == "x1"
    person = C._person_of(s, e)
    assert person["username"] == "13800000000" and person["password_key"] == "x1/password"
    assert "finance_open_ids" not in e, "旧主体值并入全局并从主体移除"
    assert s["feishu"]["finance_open_ids"] == ["ou_g1", "ou_f1", "ou_f2"]
    assert p.read_text(encoding="utf-8") == before, "settings.yaml 文件不动"
    # 转换后取数走自然人
    assert C.entity_username(s, e) == "13800000000"
    assert C.entity_password_key(s, e) == "x1/password"


def test_new_structure_person_accessors(tmp_path):
    person = {"person_id": "p1", "name": "张办税", "username": "13911111111",
              "password_key": "p1/password", "code_chat_id": "oc_person"}
    ent = {"entity_id": "x1", "name": "示例物流", "tax_id": "91A", "person_id": "p1",
           "aliases": ["物流"], "is_default": True, "default_invoice_type": "general"}
    s = _load(tmp_path, _doc([ent], natural_persons=[person], login={"code_chat_id": "oc_global"}))
    assert C.entity_username(s, ent) == "13911111111"
    assert C.entity_password_key(s, ent) == "p1/password"
    assert C.code_chat_id(s, ent) == "oc_person", "自然人 code_chat_id 优先"
    assert C.code_chat_id(s) == "oc_global", "不传主体回落 login.code_chat_id"
    p2 = dict(person, code_chat_id="")
    s["natural_persons"][0] = p2
    assert C.code_chat_id(s, ent) == "oc_global", "自然人未配回落"


def test_dangling_person_id_rejected(tmp_path):
    ent = {"entity_id": "x1", "name": "示例物流", "tax_id": "91A", "person_id": "ghost"}
    with pytest.raises(C.ConfigError, match="悬空"):
        _load(tmp_path, _doc([ent]))


def test_migration_dedup_person_and_warn_once_for_multi(tmp_path, caplog):
    e2 = dict(ENTITY_OLD, entity_id="x2", name="乙贸易", is_default=False, username="13722222222")
    import logging
    with caplog.at_level(logging.WARNING, logger="bot.config"):
        s = _load(tmp_path, _doc([dict(ENTITY_OLD), e2]))
    assert len([r for r in caplog.records if "旧版结构" in r.getMessage()]) == 1, "多主体也只 WARNING 一次"
    assert len(s["natural_persons"]) == 2


# ---------- 2. exclude_words 抹占位再匹配 ----------
def test_exclude_words_masked_before_alias_match(tmp_path):
    s = _load(tmp_path, _doc())
    # "别找物流公司" 含别名 "物流"（示例物流的 alias），但它是排除词 → 不得命中
    assert C.resolve_entity(s, "别找物流公司开票") is None
    assert C.resolve_entity(s, "找物流开发票") is not None, "无排除词时照常命中"


# ---------- 3. items.<entity_id>.yaml（未知字段报错，缺失回退内联） ----------
ITEMS_YAML = textwrap.dedent("""
    items:
      - name: 运输服务
        tax_category: 运输服务
        tax_code: "3010102020100000000"
        tax_rate: 0.09
        aliases: ["运费", "运输"]
        freight: true
        verified: true
      - name: 代理报关服务
        tax_rate: 0.06
        aliases: ["报关"]
        verified: false
      - name: 国际货物运输服务
        tax_rate: null
""").strip()


def test_items_file_preferred_and_derived(tmp_path):
    _write_settings(tmp_path, _doc())
    (tmp_path / "items.x1.yaml").write_text(ITEMS_YAML, encoding="utf-8")
    s = C.load_settings(tmp_path / "settings.yaml")
    e = s["entities"][0]
    assert C.entity_items(s, e) == ["运输服务", "代理报关服务", "国际货物运输服务"]
    assert C.entity_item_aliases(s, e) == {"运费": "运输服务", "运输": "运输服务", "报关": "代理报关服务"}
    assert C.entity_item_rates(s, e) == {"运输服务": 0.09, "代理报关服务": 0.06}, "tax_rate null=不补"
    assert C.entity_freight_items(s, e) == ["运输服务"]
    assert C.entity_items_verified_count(s, e) == 1
    assert C.entity_item_codes(s, e) == {"运输服务": "3010102020100000000"}


def test_items_file_missing_falls_back_inline(tmp_path):
    s = _load(tmp_path, _doc())
    e = s["entities"][0]
    assert C.entity_items(s, e) == ["运输服务", "积木熊"]
    assert C.entity_item_aliases(s, e) == {"运费": "运输服务"}
    assert C.entity_items_verified_count(s, e) == 0


def test_items_file_unknown_field_rejected(tmp_path):
    # 启动即报：load_settings 里 validate 读 items 文件，未知字段当场炸
    _write_settings(tmp_path, _doc())
    (tmp_path / "items.x1.yaml").write_text(
        "items:\n  - name: A\n    bogus: 1\n", encoding="utf-8")
    with pytest.raises(C.ConfigError, match="未知字段"):
        C.load_settings(tmp_path / "settings.yaml")
    # 文件后坏场景（load 时还没有）：entity_items / config check 收敛为 problem
    (tmp_path / "items.x1.yaml").unlink()
    s = C.load_settings(tmp_path / "settings.yaml")
    (tmp_path / "items.x1.yaml").write_text(
        "items:\n  - name: A\n    bogus: 1\n", encoding="utf-8")
    with pytest.raises(C.ConfigError, match="未知字段"):
        C.entity_items(s, s["entities"][0])
    rows, problems = C.config_check(s)
    assert problems and "未知字段" in problems[0], "config check 收敛为 problem（rc=1）"


# ---------- 4. buyers.yaml（税号补全 + 票种优先级） ----------
BUYERS_YAML = textwrap.dedent("""
    buyers:
      - name: 珠海甲科技有限公司
        aliases: ["甲科技"]
        tax_id: "91440400AAAAAAAAAA"
        default_invoice_type: special
        address: "珠海市香洲区1号"
        phone: "0756-1234567"
        bank: "工行珠海分行"
        account: "2002020202020202020"
      - name: 乙贸易
        tax_id: "91440400BBBBBBBBBB"
""").strip()


def _request(**kw):
    d = {"buyer": {"name": "珠海甲科技有限公司", "tax_id": "91440400AAAAAAAAAA"},
         "lines": [{"name": "积木熊", "qty": 1, "price": 100, "tax_rate": 0.13}]}
    d.update(kw)
    return d


def test_buyer_tax_id_filled_from_yaml_when_missing(tmp_path):
    _write_settings(tmp_path, _doc())
    (tmp_path / "buyers.yaml").write_text(BUYERS_YAML, encoding="utf-8")
    s = C.load_settings(tmp_path / "settings.yaml")
    rec = parse_request(_request(buyer={"name": "珠海甲科技有限公司"}), s)
    assert rec["buyer"]["tax_id"] == "91440400AAAAAAAAAA"
    assert rec["buyer"]["address"] == "珠海市香洲区1号", "库内四件套只补申请缺失项"
    assert rec["invoice_type"] == "special", "票种：申请没写 → 购买方默认 special"
    # 别名也能匹配
    rec2 = parse_request(_request(buyer={"name": "甲科技的分公司"}), s)
    assert rec2["buyer"]["tax_id"] == "91440400AAAAAAAAAA"


def test_explicit_fields_win_over_buyers_yaml(tmp_path):
    _write_settings(tmp_path, _doc())
    (tmp_path / "buyers.yaml").write_text(BUYERS_YAML, encoding="utf-8")
    s = C.load_settings(tmp_path / "settings.yaml")
    rec = parse_request(_request(invoice_type="general"), s)
    assert rec["invoice_type"] == "general", "申请显式 > 购买方默认"
    b = dict(_request()["buyer"], tax_id="91440400cccccccccc")
    rec2 = parse_request(_request(buyer=b), s)
    assert rec2["buyer"]["tax_id"] == "91440400CCCCCCCCCC", "申请写了税号不覆盖（只规范化）"


def test_buyer_without_tax_id_and_not_in_yaml_rejected(tmp_path):
    s = _load(tmp_path, _doc())
    with pytest.raises(ParseError, match="没有匹配项"):
        parse_request(_request(buyer={"name": "来历不明公司"}), s)


def test_buyers_yaml_unknown_field_rejected(tmp_path):
    _write_settings(tmp_path, _doc())
    (tmp_path / "buyers.yaml").write_text("buyers:\n  - name: X\n    wat: 1\n", encoding="utf-8")
    # 启动即报（validate 读 buyers）；load_buyers 单独调也报
    with pytest.raises(C.ConfigError, match="未知字段"):
        C.load_settings(tmp_path / "settings.yaml")
    s = C._deep_merge(C.DEFAULTS, {"entities": [dict(ENTITY_OLD)]})
    s["_settings_path"] = str(tmp_path / "settings.yaml")
    with pytest.raises(C.ConfigError, match="未知字段"):
        C.load_buyers(s)


# ---------- 5. validate：全局∪主体并集非空 ----------
def test_finance_union_validation(tmp_path):
    ent = dict(ENTITY_OLD)
    del ent["finance_open_ids"]
    s1 = _load(tmp_path / "a" if False else tmp_path, _doc([ent], feishu={"app_id": "cli_x", "finance_open_ids": ["ou_g1"]}))
    assert s1, "全局有 → 通过（主体没配不再报错）"
    with pytest.raises(C.ConfigError, match="未配置任何财务"):
        doc = _doc([dict(ent)])
        doc["feishu"] = {"app_id": "cli_x"}
        _load(tmp_path, doc)


# ---------- 6. config check 数据侧（rc=1 口径） ----------
def test_config_check_rows_and_problems(tmp_path):
    _write_settings(tmp_path, _doc())
    (tmp_path / "items.x1.yaml").write_text(ITEMS_YAML, encoding="utf-8")
    s = C.load_settings(tmp_path / "settings.yaml")
    rows, problems = C.config_check(s)
    assert not problems
    head, *rest, fin = rows
    assert head[0] == "x1 ★" and head[1] == "x1" and head[2] == "person" and head[3] == "否", "fixture 未配取码群"
    assert head[4] == "3" and head[5] == "1" and head[6] == "items.yaml" and head[7] == "4" and head[8] == "是"
    assert "3 人" in fin[1]
    # 无敏感值泄漏
    flat = "\n".join(" ".join(r) for r in rows)
    assert "13800000000" not in flat and "x1/password" not in flat


def test_config_check_missing_credential_is_problem(tmp_path):
    ent = {"entity_id": "x1", "name": "示例物流", "tax_id": "91A", "is_default": True}
    # validate 直接拦（缺 person_id 且无内联账密）
    with pytest.raises(C.ConfigError, match="缺少登录凭据"):
        _load(tmp_path, _doc([ent]))
    # check 侧对「能过 validate 但文件有问题」的场景收敛为 problem（见 unknown field 用例）
