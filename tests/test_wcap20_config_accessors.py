# -*- coding: utf-8 -*-
"""W-CAP20 步骤 1：config 取数函数契约（只重构不改行为）。
钉住：finance_open_ids 主体∪全局、code_chat_id 收口、主体字段访问器读旧字段、
login_role 主体优先回落全局。"""
from bot import config as C

ENTITY = {"entity_id": "x1", "name": "示例物流", "tax_id": "91A", "username": "u",
          "password_key": "k", "is_default": True,
          "items": ["运输服务"], "item_aliases": {"运费": "运输服务"},
          "item_rates": {"运输服务": 0.09}, "freight_items": ["运输服务"],
          "aliases": ["物流"], "finance_open_ids": ["ou_f1", "ou_f1", "ou_f2", ""]}


def _s():
    return C._deep_merge(C.DEFAULTS, {"entities": [ENTITY], "bitable": {"enabled": False},
                                      "login": {"code_chat_id": "oc_code"}})


def test_finance_union_entity_and_global():
    s = _s()
    assert C.finance_open_ids(s, ENTITY) == ["ou_f1", "ou_f2"], "去空去重保序"
    s["feishu"]["finance_open_ids"] = ["ou_f2", "ou_g1"]
    assert C.finance_open_ids(s, ENTITY) == ["ou_f1", "ou_f2", "ou_g1"], "主体∪全局"


def test_code_chat_id_accessor():
    assert C.code_chat_id(_s()) == "oc_code"
    s = _s()
    s["login"]["code_chat_id"] = ""
    assert C.code_chat_id(s) == ""


def test_entity_accessors_read_old_fields():
    s = _s()
    assert C.entity_username(s, ENTITY) == "u"
    assert C.entity_password_key(s, ENTITY) == "k"
    assert C.entity_items(s, ENTITY) == ["运输服务"]
    assert C.entity_item_aliases(s, ENTITY) == {"运费": "运输服务"}
    assert C.entity_item_rates(s, ENTITY) == {"运输服务": 0.09}
    assert C.entity_freight_items(s, ENTITY) == ["运输服务"]
    assert C.entity_aliases(s, ENTITY) == ["物流"]
    assert C.entity_default_tax_rate(s, ENTITY) is None
    e2 = dict(ENTITY, default_tax_rate=0.13)
    assert C.entity_default_tax_rate(s, e2) == 0.13
    # 返回副本，改返回值不污染 settings
    C.entity_items(s, ENTITY).append("x")
    assert ENTITY["items"] == ["运输服务"]


def test_login_role_entity_overrides_tax():
    s = _s()
    assert C.entity_login_role(s, ENTITY) == "开票员"
    s["tax"]["login_role"] = "办税员"
    assert C.entity_login_role(s, ENTITY) == "办税员", "主体缺省回落 tax.login_role"
    e2 = dict(ENTITY, login_role="开票员")
    assert C.entity_login_role(s, e2) == "开票员", "主体显式优先"
