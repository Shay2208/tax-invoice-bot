# -*- coding: utf-8 -*-
"""W-CAP22 收尾包 3：provision 补选项 + check 拦缺选项（纯替身，不碰真实多维表）。
OPTION_COLOR_INDEX 取色规则 / plan_fields 缺选项规划 add_options（只增不删不改色）/
齐了不规划 / _field_body 新建列带色 / apply_actions v1 PUT 线上原样+追加 / _describe 文案。"""
from __future__ import annotations

from bot import config as C
from bot.bitable_provision import (OPTION_COLOR_INDEX, _describe, _field_body,
                                   apply_actions, option_color, plan_fields)

SPEC_SELECT = {"name": "状态", "type": "select",
               "options": [{"name": "待确认", "hue": "Orange", "lightness": "Light"},
                           {"name": "待切换主体", "hue": "Yellow", "lightness": "Light"},
                           {"name": "待登录", "hue": "Yellow", "lightness": "Dark"}]}
SPEC = {"fields": [SPEC_SELECT], "formula_fields": []}


def live(options):
    return [{"field_id": "fld1", "field_name": "状态",
             "description": "", "property": {"options": options}}]


def test_1_color_index_rules():
    assert option_color({"hue": "Yellow", "lightness": "Dark"}) == 42    # 线上实测锚
    assert option_color({"hue": "Red", "lightness": "Light"}) == 11
    assert option_color({"hue": "Green", "lightness": "Dark"}) == 37     # Dark = Light + 22
    assert OPTION_COLOR_INDEX[("Orange", "Light")] == 12
    assert OPTION_COLOR_INDEX[("Turquoise", "Dark")] == 38
    assert option_color({"hue": "Purple", "lightness": "Light"}) is None  # 未登记 → 不带色


def test_2_plan_adds_missing_options_only():
    acts = plan_fields(live([{"id": "optA", "name": "待确认", "color": 12},
                             {"id": "optB", "name": "待切换主体", "color": 20}]), SPEC)
    adds = [a for a in acts if a["op"] == "add_options"]
    assert len(adds) == 1
    a = adds[0]
    assert a["field_id"] == "fld1" and a["name"] == "状态"
    assert [o["name"] for o in a["add"]] == ["待登录"]
    assert a["add"][0] == {"name": "待登录", "color": 42}
    assert a["existing"] == [{"id": "optA", "name": "待确认", "color": 12},
                             {"id": "optB", "name": "待切换主体", "color": 20}]  # 原样带回


def test_3_no_action_when_options_complete():
    full = live([{"id": "a", "name": "待确认"}, {"id": "b", "name": "待切换主体"},
                 {"id": "c", "name": "待登录"}])
    assert [a for a in plan_fields(full, SPEC) if a["op"] == "add_options"] == []


def test_4_field_body_new_column_carries_color():
    b = _field_body(SPEC_SELECT)
    opts = {o["name"]: o for o in b["property"]["options"]}
    assert opts["待登录"]["color"] == 42 and opts["待确认"]["color"] == 12


def test_5_apply_put_merges_existing_plus_add():
    calls = []

    class FakeClient:
        def bitable_update_field(self, fid, body):
            calls.append((fid, body))

    apply_actions(FakeClient(),
                  [{"op": "add_options", "field_id": "fld1", "name": "状态",
                    "existing": [{"id": "optA", "name": "待确认", "color": 12}],
                    "add": [{"name": "待登录", "color": 42}]}], SPEC)
    fid, body = calls[0]
    assert fid == "fld1"
    opts = body["property"]["options"]
    assert opts[0] == {"id": "optA", "name": "待确认", "color": 12}   # 线上原样（id/color 不丢）
    assert opts[-1] == {"name": "待登录", "color": 42}                # 只增


def test_6_describe_mentions_added_names():
    d = _describe({"op": "add_options", "name": "状态",
                   "add": [{"name": "待登录"}]})
    assert "补选项" in d and "待登录" in d
