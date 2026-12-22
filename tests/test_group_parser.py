"""群消息解析（parse_group_message）纯逻辑测试：不碰浏览器、不碰飞书。"""
import pytest

from bot import parser as P

SETTINGS = {"entities": [
    {"entity_id": "demo_logistics", "name": "示例物流有限公司", "aliases": ["示例物流", "示例物流"],
     "tax_id": "91440400MADEMO0001", "username": "u", "password_key": "k", "default_invoice_type": "general", "is_default": True},
]}

TPL = """@_user_1 开票
主体：示例物流
票类：普票
购买方：珠海甲科技有限公司
税号：91440400MA7FFFFFFF
邮箱：ap@jia.com
明细：货物运输服务|1|10000|6%
明细：装卸费|2|500|3%
备注：11月运费"""


def test_template_two_lines_and_mentions_stripped():
    rec = P.parse_group_message(TPL, SETTINGS)
    assert rec["entity_id"] == "demo_logistics"
    assert rec["invoice_type"] == "general"
    assert rec["buyer"]["name"] == "珠海甲科技有限公司"
    assert rec["buyer"]["email"] == "ap@jia.com"
    assert [l["tax_rate"] for l in rec["lines"]] == [0.06, 0.03]
    assert rec["total_ex_tax"] == pytest.approx(11000)
    assert rec["total_tax"] == pytest.approx(600 + 30)
    assert rec["total_with_tax"] == pytest.approx(11630)
    assert rec["remark"] == "11月运费"


def test_special_buyer_bank_fields_optional():
    """R-024（用户 12-09 15:3x 税局实测四项非必选）：专票缺 地址/电话/开户行/账号 → 解析通过、字段留空；
    写了 → 仍带入请求（buyers.yaml 可选补全逻辑不变）。"""
    txt = TPL.replace("票类：普票", "票类：专票")
    rec = P.parse_group_message(txt, SETTINGS)                    # 缺四项：通过
    assert rec["invoice_type"] == "special"
    assert not rec["buyer"].get("address") and not rec["buyer"].get("bank")
    base = TPL.replace("票类：普票", "票类：专票").replace(
        "税号：91440400MA7FFFFFFF",
        "税号：91440400MA7FFFFFFF\n地址：珠海\n电话：0756\n开户行：中行\n账号：123")
    rec2 = P.parse_group_message(base, SETTINGS)                  # 写了：带入
    assert rec2["buyer"]["address"] == "珠海" and rec2["buyer"]["bank"] == "中行"
    assert rec2["buyer"]["phone"] == "0756" and rec2["buyer"]["account"] == "123"


def test_tax_rate_formats_and_type_words():
    base = TPL.replace("票类：普票", "票类：电子专用发票").replace("税号：91440400MA7FFFFFFF",
        "税号：91440400MA7FFFFFFF\n地址：珠海\n电话：0756\n开户行：中行\n账号：123")
    for rate, expect in [("13%", 0.13), ("13", 0.13), ("0.13", 0.13), ("1%", 0.01), ("0", 0.0), ("9％", 0.09)]:
        rec = P.parse_group_message(base.replace("6%", rate), SETTINGS)
        assert rec["invoice_type"] == "special"
        assert rec["lines"][0]["tax_rate"] == expect, rate


def test_bad_line_and_unknown_rate():
    with pytest.raises(P.ParseError) as ei:
        P.parse_group_message(TPL.replace("货物运输服务|1|10000|6%", "货物运输服务 数量1"), SETTINGS)
    assert any("明细行" in e for e in ei.value.errors)
    with pytest.raises(P.ParseError):
        P.parse_group_message(TPL.replace("6%", "7%"), SETTINGS)   # 7% 不在法定征收率枚举


def test_json_code_block_and_inline_json():
    js = '{"entity": "示例物流", "invoice_type": "general", "buyer": {"name": "乙", "tax_id": "91440400MA7FFFFFF1"}, "lines": [{"name": "x", "qty": 1, "price": 100, "tax_rate": 0.13}]}'
    rec = P.parse_group_message("```json\n" + js + "\n```", SETTINGS)
    assert rec["entity_id"] == "demo_logistics" and rec["total_with_tax"] == pytest.approx(113)
    rec2 = P.parse_group_message("帮忙开票 " + js, SETTINGS)
    assert rec2["buyer"]["name"] == "乙"


def test_template_help_lists_entities():
    t = P.format_group_template(SETTINGS)
    assert "示例物流有限公司" in t and "明细：项目名称|数量|单价|税率" in t


def test_item_aliases_and_catalog_whitelist():
    s = {"entities": [dict(SETTINGS["entities"][0],
                           item_aliases={"运费": "*运输服务*货物运输", "装卸": "*装卸搬运服务*装卸费"},
                           items=["*运输服务*货物运输", "*装卸搬运服务*装卸费"])]}
    rec = P.parse_group_message(TPL.replace("货物运输服务", "运费").replace("装卸费|2", "装卸|2"), s)
    assert [l["name"] for l in rec["lines"]] == ["*运输服务*货物运输", "*装卸搬运服务*装卸费"]
    assert rec["lines"][0]["name_raw"] == "运费"
    with pytest.raises(P.ParseError) as ei:
        P.parse_group_message(TPL.replace("装卸费", "仓储服务"), s)
    assert any("项目信息维护库里没有「仓储服务」" in e for e in ei.value.errors)


def test_price_includes_tax_and_exempt_rate():
    msg = ("开票\n主体：示例物流\n含税：是\n"
           "购买方：珠海甲科技有限公司\n税号：91440400MA4TEST001\n邮箱：ap@jia.com\n"
           "明细：运输服务|1|10000|9%\n明细：国际货物运输|1|10000|免税\n备注：11月运费")
    rec = P.parse_group_message(msg, SETTINGS)
    assert rec["price_includes_tax"] is True
    a, b = rec["lines"]
    assert (a["amount"], a["tax"], a["amount_with_tax"]) == (9174.31, 825.69, 10000.0)
    assert (b["tax_rate"], b["amount"], b["tax"]) == (0.0, 10000.0, 0.0)
    assert (rec["total_ex_tax"], rec["total_tax"], rec["total_with_tax"]) == (19174.31, 825.69, 20000.0)
    # 不写含税 → 主体默认（测试主体未配 → False，单价按不含税）
    rec2 = P.parse_group_message(msg.replace("含税：是\n", ""), SETTINGS)
    assert rec2["price_includes_tax"] is False and rec2["lines"][0]["tax"] == 900.0
    with pytest.raises(P.ParseError):
        P.parse_group_message(msg.replace("含税：是", "含税：看情况"), SETTINGS)

DEPT_MSG = """开票信息：
公司名称：西安示例科技有限公司
统一社会信用代码：91610131MADEMO002
地址：陕西省西安市高新区文八一...路汇鑫IBC-C座1912室
电话：029-81151242

采购商品：
1.大疆Osmo Pocket4 标准套装，30台，单价2570，合计77100元；
2.大疆Osmo Action6 标准套装+挂脖支架，20台，单价2630，合计52600元。
合计开票金额：129700

开票前麻烦先截图预览，我发给客户确认，谢谢"""


def test_dept_format_message():
    """部门发给财务的"开票信息"实样（2026-11-30）：购买方四项 + 采购商品行无税率 + 合计开票金额。"""
    s = {"entities": [dict(SETTINGS["entities"][0],
                           item_aliases={"大疆Osmo Pocket4 标准套装": "积木熊", "大疆Osmo Action6 标准套装+挂脖支架": "积木熊"},
                           item_rates={"积木熊": 0.13})]}
    rec = P.parse_group_message(DEPT_MSG, s)
    b = rec["buyer"]
    assert (b["name"], b["tax_id"], b["phone"]) == ("西安示例科技有限公司", "91610131MADEMO002", "029-81151242")
    assert b["address"].startswith("陕西省西安市")
    assert len(rec["lines"]) == 2
    a, c = rec["lines"]
    assert (a["name"], a["name_raw"], a["qty"], a["unit"], a["price"], a["amount"]) == ("积木熊", "大疆Osmo Pocket4 标准套装", 30.0, "台", 2570.0, 77100.0)
    assert (a["tax_rate"], a["tax"]) == (0.13, 10023.0)
    assert (c["qty"], c["price"], c["amount"]) == (20.0, 2630.0, 52600.0)
    assert (rec["total_ex_tax"], rec["total_with_tax"]) == (129700.0, 146561.0)
    assert "total_stated" not in rec


def test_dept_format_without_rates_and_total_mismatch():
    # 主体没配 item_rates/default_tax_rate 且行里没税率 → 明确报错，而不是猜
    with pytest.raises(P.ParseError) as ei:
        P.parse_group_message(DEPT_MSG, SETTINGS)
    assert any("没写税率" in e for e in ei.value.errors)
    # 合计开票金额与明细不符 → 勾稽报错
    s = {"entities": [dict(SETTINGS["entities"][0], default_tax_rate=0.13)]}
    with pytest.raises(P.ParseError) as ei:
        P.parse_group_message(DEPT_MSG.replace("129700", "129000"), s)
    assert any("合计开票金额 129000" in e for e in ei.value.errors)
    # 合计正确时按 default_tax_rate 补税率
    rec = P.parse_group_message(DEPT_MSG, s)
    assert all(l["tax_rate"] == 0.13 for l in rec["lines"])