"""W1 回归：多维表单选字段写法（方案《人性化改进方案-20261202》§4，修 1254062）。

真机错误 1254062 SingleSelectFieldConvFail：record_to_fields 把「状态」「票类」「业务类型」
写成数组 `["待确认"]`，而飞书**单选**字段要裸字符串、**多选**才要数组；
bitable_fields.json 声明三者 `type:"select"`（multiple 缺省=false）。
runner.py bitable test 载荷同样写错，R8 之前从未真写通过所以未暴露。

契约：
  (a) 默认（无 field_defs，按 JSON 模板兜底 multiple=false）→ 三字段输出裸字符串——修前红
  (b) field_defs 声明 multiple=true（真实多选表）→ 保持数组
  (c) field_defs 以飞书实际定义为准（field_name + property.multiple）；取不到 defs → 模板兜底
  (d) 错误信息豁免（D-LEDGER-1b）与既有字段不回归（守门）

不真写多维表（R8 再验）。
"""
from __future__ import annotations

from bot.bitable_sync import record_to_fields

ENTITY = {"entity_id": "x1", "name": "示例物流有限公司"}
REC = {"request_id": "INV-X", "status": "filled", "buyer": {"name": "B", "tax_id": "T"},
       "lines": [{"name": "运输服务", "qty": 1, "price": 1.0, "tax_rate": 0.06}],
       "total_ex_tax": 1.0, "total_tax": 0.06, "total_with_tax": 1.06}


def test_single_select_fields_are_plain_strings_by_default():
    """(a) 单选 → 裸字符串（修前是数组 → 飞书 1254062）。"""
    fields = record_to_fields(REC, ENTITY)
    assert fields["状态"] == "已填写", f"单选「状态」应为字符串，实际 {fields['状态']!r}"
    assert fields["票类"] == "数电票（普通发票）", f"单选「票类」应为字符串，实际 {fields['票类']!r}"
    assert fields["业务类型"] == "无", f"单选「业务类型」应为字符串，实际 {fields['业务类型']!r}"
    assert not isinstance(fields["状态"], list)


def test_multi_select_def_keeps_list():
    """(b) 字段定义声明 multiple=true → 保持数组。"""
    defs = [{"field_name": "状态", "property": {"multiple": True}}]
    fields = record_to_fields(REC, ENTITY, field_defs=defs)
    assert fields["状态"] == ["已填写"], f"多选定义应保持数组，实际 {fields['状态']!r}"
    assert fields["票类"] == "数电票（普通发票）", "未声明的仍按单选"


def test_field_defs_take_priority_and_fallback():
    """(c) 有 defs 按 defs（field_name/property.multiple）；defs=None 按模板兜底。"""
    defs = [{"field_name": "业务类型", "property": {"multiple": True}},
            {"field_name": "状态", "property": {}}]   # multiple 缺省 = false
    fields = record_to_fields(REC, ENTITY, field_defs=defs)
    assert fields["状态"] == "已填写"
    assert fields["业务类型"] == ["无"]

    fallback = record_to_fields(REC, ENTITY, field_defs=None)
    assert fallback["状态"] == "已填写" and fallback["业务类型"] == "无"


def test_error_exempt_and_other_fields_unchanged():
    """(d) 守门：错误信息豁免、文本/数字字段不变。"""
    rec = dict(REC, error=None)
    fields = record_to_fields(rec, ENTITY)
    assert fields["错误信息"] == ""
    assert fields["申请单号"] == "INV-X"
    assert fields["价税合计"] == 1.06
