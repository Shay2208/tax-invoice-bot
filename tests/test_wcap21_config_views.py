# -*- coding: utf-8 -*-
"""W-CAP21 步骤 5：config/bitable_views.json + bitable_fields.json 一致性校验。

纯读 config 模板（不联网、不碰真实 data/）；生产配置目录替身隔离（无 _settings_path
时按仓库根 config/ 读，仅这两个 JSON 文件、只读）。
"""
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FIELDS = json.loads((ROOT / "config" / "bitable_fields.json").read_text(encoding="utf-8"))
VIEWS = json.loads((ROOT / "config" / "bitable_views.json").read_text(encoding="utf-8"))

LEGACY = {"主体": "开票主体", "票类": "发票类型", "项目明细": "开票项目",
          "单据号": "业务单据号", "含税口径": "金额口径", "来源": "申请来源", "测试": "测试单"}

FIELD_NAMES = [f["name"] for f in FIELDS]
FORMULA_NAMES = [f["name"] for f in VIEWS["formula_fields"]]


def _all_names():
    return set(FIELD_NAMES) | set(FORMULA_NAMES)


def test_field_names_unique():
    assert len(FIELD_NAMES) == len(set(FIELD_NAMES))


def test_legacy_names_exact_seven_pairs():
    got = {ln: f["name"] for f in FIELDS for ln in (f.get("legacy_names") or [])}
    assert got == LEGACY


def test_formula_fields_present_with_expression():
    names = set(FORMULA_NAMES)
    assert {"开票月份", "税率"} <= names
    for f in VIEWS["formula_fields"]:
        assert f.get("expression"), f["name"]
        assert f.get("description"), f["name"]


def test_view_visible_fields_all_exist():
    for v in VIEWS["views"]:
        missing = [n for n in v["visible"] if n not in _all_names()]
        assert not missing, (v["name"], missing)


def test_view_filter_group_sort_reference_existing_fields():
    names = _all_names()
    for v in VIEWS["views"]:
        flt = v["filter"]
        for cond in flt["conditions"]:
            assert cond[0] in names, (v["name"], cond[0])
            if cond[1] == "intersects":
                for opt in cond[2]:
                    assert isinstance(opt, str)
        for g in v["group"]:
            assert g["field"] in names, (v["name"], g["field"])
        for so in v["sort"]:
            assert so["field"] in names, (v["name"], so["field"])


def test_visible_lists_match_restructure_baseline():
    """5 个视图可见列数与 12-08 重建脚本基线一致（24/11/12/10/13，隐藏 38 减可见）。"""
    counts = [len(v["visible"]) for v in VIEWS["views"]]
    assert counts == [24, 11, 12, 10, 13]


def test_five_views_named_and_grid():
    assert [v["name"] for v in VIEWS["views"]] == [
        "开票台账", "按月汇总", "按购买方", "按开票主体", "待处理与异常"]
    assert all(v["type"] == "grid" for v in VIEWS["views"])


def test_test_filter_never_hides_invoiced_rows():
    """红线：凡有发票号的单不能被筛掉——NOT_TEST 过滤两条或条件里必有发票号码 non_empty。"""
    for v in VIEWS["views"]:
        if v["name"] == "待处理与异常":
            continue
        ors = [c for c in v["filter"]["conditions"] if c[1] == "non_empty"]
        assert any(c[0] == "发票号码" for c in ors), v["name"]


def test_status_filter_options_exist():
    status = next(f for f in FIELDS if f["name"] == "状态")
    opts = {o["name"] for o in status["options"]}
    v = next(v for v in VIEWS["views"] if v["name"] == "待处理与异常")
    cond = v["filter"]["conditions"][0]
    assert set(cond[2]) <= opts


def test_select_fields_keep_multiple_false():
    """单选字段（record_to_fields SELECT_FIELDS 口径）未声明 multiple=true。"""
    for name in ("状态", "发票类型", "业务类型", "金额口径"):
        f = next(x for x in FIELDS if x["name"] == name)
        assert not f.get("multiple", False)


def test_load_spec_via_provision():
    """步骤 5 验收：load_spec 能吃这两个文件（模块存在后回归；步骤 6 落地前置保护）。"""
    try:
        from bot.bitable_provision import load_spec
    except ImportError:
        pytest.skip("bitable_provision 未落地（步骤 6）")
    spec = load_spec(ROOT / "config")
    assert spec["fields"] and len(spec["views"]) == 5
