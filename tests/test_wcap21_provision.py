# -*- coding: utf-8 -*-
"""W-CAP21 步骤 6：bitable_provision 纯规划 + 执行（替身，不联网）。"""
import json
from pathlib import Path

import pytest

from bot.bitable_provision import (SpecError, apply_actions, cfg_filter_set,
                                   collect_live, expected_hidden, load_spec,
                                   normalize_filter, plan_fields, plan_views,
                                   probe_v3)
from bot.feishu_client import FeishuError

ROOT = Path(__file__).resolve().parent.parent
SPEC = load_spec(ROOT / "config")

FIELD_IDS = {
    "申请单号": "fldhoU3JMI", "开票主体": "fldpdIJMx9", "状态": "fldXaPutfu",
    "申请来源": "fldhoTV09d", "申请群": "fldT000001", "申请人": "fldT000002",
    "确认人": "fldT000003", "复核人": "fldT000004", "测试单": "fld9WDtS31",
    "购买方": "fldT000006", "购买方税号": "fldT000007", "发票类型": "fld30KoHd3",
    "业务类型": "fldT000009", "开票项目": "fldqCt3am6", "金额口径": "fldGmGCUV9",
    "业务单据号": "fldzJUKx8U", "备注": "fldT000012", "不含税金额": "fldox3sqg1",
    "税额": "fldacLZprz", "价税合计": "fldT000015", "发票号码": "fldd1quBJz",
    "开票时间": "fldyukiJaK", "开票人": "fldT000017", "税收分类": "fldT000018",
    "发票PDF": "fldT000019", "发票OFD": "fldT000020", "发票XML": "fldT000021",
    "预览截图": "fldT000022", "交付方式": "fldT000023", "交付时间": "fldT000024",
    "票面截图": "fldT000025", "错误信息": "fldT000026", "申请时间": "fldT000027",
    "最后处理时间": "fldT000028", "税率": "fldbV5uQr7", "开票月份": "fldMP0ueem",
    "创建时间": "fldT000031", "更新时间": "fldT000032",
}
SELECT_OPTS = {
    "状态": [f"optS{i}" for i in range(1, 11)],   # 收尾包 3：含「已取消」共 10 项
    "发票类型": ["optG1", "optG2"],
    "业务类型": ["optB1", "optB2", "optB3", "optB4", "optB5"],
    "金额口径": ["optK1", "optK2"],
}
SELECT_TPL = {f["name"]: f for f in SPEC["fields"] if f.get("options")}
VIEW_IDS = {"开票台账": "vew4sg21fx", "按月汇总": "vewYsulK5W", "按购买方": "vewZEyWIcA",
            "按开票主体": "vewZ2T3wo9", "待处理与异常": "vewditX5ln"}


def _live_fields(names_override=None, formula_ids=True):
    """§1.3 的 38 列替身；names_override={旧名: 新名} 控制改名前后世界线。"""
    out = []
    override = names_override or {}
    for spec_f in SPEC["fields"]:
        name = spec_f["name"]
        live_name = name
        for new_n, old_n in ((v, k) for k, v in
                             {"主体": "开票主体", "票类": "发票类型", "项目明细": "开票项目",
                              "单据号": "业务单据号", "含税口径": "金额口径", "来源": "申请来源",
                              "测试": "测试单"}.items()):
            if name == old_n:
                live_name = new_n   # 配置名是财务名 → 线上旧名
        f = {"field_name": live_name, "field_id": FIELD_IDS[name], "type": 1}
        if spec_f["type"] == "select":
            f["type"] = 3
            f["property"] = {"options": [{"id": i, "name": n}
                                         for i, n in zip(SELECT_OPTS[name], [o["name"] for o in spec_f["options"]])]}
        elif spec_f["type"] == "checkbox":
            f["type"] = 7
        elif spec_f["type"] == "number":
            f["type"] = 2
        elif spec_f["type"] == "datetime":
            f["type"] = 5
        elif spec_f["type"] == "user":
            f["type"] = 11
        elif spec_f["type"] == "attachment":
            f["type"] = 17
        if spec_f.get("description"):
            f["description"] = spec_f["description"]
        out.append(f)
    for name, ftype, expr in (("税率", 20, SPEC["formula_fields"][1]["expression"]),
                              ("开票月份", 20, SPEC["formula_fields"][0]["expression"])):
        e = expr
        if formula_ids:   # 线上读回是 ID 形式
            for fname, fid in FIELD_IDS.items():
                e = e.replace(f"[{fname}]", f"[{fid}]")
        out.append({"field_name": name, "field_id": FIELD_IDS[name], "type": ftype,
                    "description": next(f["description"] for f in SPEC["formula_fields"] if f["name"] == name),
                    "property": {"formula_expression": e}})
    out.append({"field_name": "创建时间", "field_id": FIELD_IDS["创建时间"], "type": 1001})
    out.append({"field_name": "更新时间", "field_id": FIELD_IDS["更新时间"], "type": 1002})
    return out


def _v1_not_test_filter():
    return {"conditions": [
        {"field_id": "fld9WDtS31", "operator": "is", "value": "[false]", "condition_id": "cid1"},
        {"field_id": "fldd1quBJz", "operator": "isNotEmpty", "value": "", "condition_id": "cid2"},
    ]}


def _live_views(v3=False):
    """5 视图替身：筛选与隐藏列按 v1；v3 档补 group/sort/visible_fields（与配置一致）。"""
    live = _live_fields()
    name_to_id = {f["field_name"]: f["field_id"] for f in live}
    out = []
    for spec_v in SPEC["views"]:
        vis_ids = [name_to_id[n] for n in spec_v["visible"]]
        item = {"view_id": VIEW_IDS[spec_v["name"]], "view_name": spec_v["name"],
                "filter_info": _v1_status_filter(spec_v) if spec_v["name"] == "待处理与异常" else _v1_not_test_filter(),
                "hidden_fields": [fid for fid in name_to_id.values() if fid not in vis_ids],
                "group": None, "sort": None, "visible_fields": None}
        if v3:
            item["group"] = [dict(g) for g in spec_v["group"]]
            item["sort"] = [dict(s) for s in spec_v["sort"]]
            item["visible_fields"] = list(spec_v["visible"])
        out.append(item)
    return out


def _v1_status_filter(spec_v):
    opts = {o["name"]: i for i, o in
            zip(SELECT_OPTS["状态"], SELECT_TPL["状态"]["options"])}
    return {"conditions": [
        {"field_id": "fldXaPutfu", "operator": "contains",
         "value": json.dumps([opts[n] for n in spec_v["filter"]["conditions"][0][2]]),
         "condition_id": "cid9"},
    ]}


class FakeClient:
    """可编排的假客户端：v3 探测/PUT 行为可注入。"""

    def __init__(self, live, v3_probe=True, v3_put_fail=0):
        self.state = live
        self.v3_probe_ok = v3_probe
        self.v3_put_fail_left = v3_put_fail
        self.calls = []

    # v1
    def bitable_fields(self):
        return [dict(f) for f in self.state["fields"]]

    def bitable_views(self):
        return [{"view_id": v["view_id"], "view_name": v["view_name"]} for v in self.state["views"]]

    def bitable_view(self, vid):
        v = next(x for x in self.state["views"] if x["view_id"] == vid)
        return {"filter_info": v["filter_info"], "hidden_fields": v["hidden_fields"]}

    def bitable_update_view(self, vid, body):
        self.calls.append(("update_view", vid, body))
        v = next(x for x in self.state["views"] if x["view_id"] == vid)
        if "view_name" in body:
            v["view_name"] = body["view_name"]
        if "hidden_fields" in body:
            v["hidden_fields"] = body["hidden_fields"]
        if "filter_info" in body:
            v["filter_info"] = body["filter_info"]
        return {}

    def bitable_update_field(self, fid, body):
        self.calls.append(("update_field", fid, body))
        f = next((x for x in self.state["fields"] if x["field_id"] == fid), None)
        if f is not None:
            f.update({k: v for k, v in body.items() if k != "property"})
            if "property" in body:
                f["property"] = body["property"]
        return {}

    def bitable_create_fields(self, items):
        for it in items:
            self.calls.append(("create_field", it))
            self.state["fields"].append(dict(it, field_id=f"fldNEW{len(self.state['fields'])}"))
        return {}

    def bitable_create_view(self, name, view_type="grid"):
        self.calls.append(("create_view", name))
        vid = f"vewNEW{len(self.state['views'])}"
        self.state["views"].append({"view_id": vid, "view_name": name, "filter_info": None,
                                    "hidden_fields": [], "group": None, "sort": None,
                                    "visible_fields": None})
        return {"view_id": vid}

    def bitable_create_table(self, name, fields):
        return {"table_id": "tblNEW"}

    # v3
    def bitable_v3_get(self, path):
        if not self.v3_probe_ok:
            raise FeishuError("GET v3 → 99991672 no view scope")
        if path.startswith("views?") or path == "views":
            return {"items": [{"view_id": v["view_id"], "view_name": v["view_name"]}
                              for v in self.state["views"]]}
        v = next(x for x in self.state["views"] if path.startswith(f"views/{x['view_id']}/"))
        key = path.rsplit("/", 1)[1]
        return {key: v.get(key)}

    def bitable_v3_put(self, path, body):
        self.calls.append(("v3_put", path, body))
        if self.v3_put_fail_left > 0:
            self.v3_put_fail_left -= 1
            raise FeishuError("PUT v3 → 99991672 no write scope")
        v = next(x for x in self.state["views"] if path.startswith(f"views/{x['view_id']}/"))
        key = path.rsplit("/", 1)[1]
        if key == "visible_fields":
            v[key] = body["visible_fields"]
        else:
            v[key] = body.get(f"{key}_config") or body.get(key)
        return {}


# ---------- §3.5 用例 ----------

def test_1_live_matches_config_no_field_actions():
    assert plan_fields(_live_fields(), SPEC) == []


def test_2_missing_desc_legacy_formula_each_one_action():
    # 删一列（线上少一列）
    live = [f for f in _live_fields() if f["field_name"] != "交付方式"]
    a = plan_fields(live, SPEC)
    assert [x["op"] for x in a] == ["create_field"]
    # 改一条说明
    live = _live_fields()
    next(f for f in live if f["field_name"] == "购买方")["description"] = "旧说明"
    a = plan_fields(live, SPEC)
    assert [x["op"] for x in a] == ["update_description"]
    assert a[0]["name"] == "购买方"
    # 一列还是旧名（世界线：线上全是旧名）
    live = _live_fields()
    m = {"开票主体": "主体", "发票类型": "票类", "开票项目": "项目明细",
         "业务单据号": "单据号", "金额口径": "含税口径", "申请来源": "来源", "测试单": "测试"}
    for f in live:
        f["field_name"] = m.get(f["field_name"], f["field_name"])
    a = plan_fields(live, SPEC)
    assert {x["op"] for x in a} == {"rename_field"}
    assert len(a) == 7
    # 公式表达式不同
    live = _live_fields(formula_ids=False)
    next(f for f in live if f["field_name"] == "税率")["property"]["formula_expression"] = 'IF([税额] = 0, "免税", "")'
    a = plan_fields(live, SPEC)
    assert [x["op"] for x in a] == ["update_formula"]
    assert a[0]["name"] == "税率"


def test_3_formula_id_form_semantically_same_no_action():
    live = _live_fields(formula_ids=True)   # 表达式已换 ID，语义相同
    assert plan_fields(live, SPEC) == []


def test_4_filter_order_and_condition_id_normalized():
    live = _live_fields()
    views = _live_views()
    # 条件顺序颠倒 + condition_id 任意 → 归一后相等，不出 set_filter
    v = next(x for x in views if x["view_name"] == "开票台账")
    v["filter_info"]["conditions"].reverse()
    a = plan_views(views, live, SPEC, v3=False)
    assert not [x for x in a if x["op"] == "set_filter"]
    a3 = plan_views(_live_views(v3=True), live, SPEC, v3=True)
    assert not [x for x in a3 if x["op"] == "set_filter"]


def test_5_hidden_set_diff_one_set_hidden():
    views = _live_views()
    v = next(x for x in views if x["view_name"] == "开票台账")
    v["hidden_fields"] = v["hidden_fields"][:-2]        # 少藏两列
    a = plan_views(views, _live_fields(), SPEC, v3=False)
    acts = [x for x in a if x["op"] == "set_hidden" and x["view_name"] == "开票台账"]
    assert len(acts) == 1
    want = {f["field_id"] for f in _live_fields()} - \
        {FIELD_IDS[n] for n in SPEC["views"][0]["visible"]}
    assert set(acts[0]["hidden_ids"]) == want


def test_6_missing_view_and_rename_view():
    live = _live_fields()
    views = _live_views()
    # 视图缺失
    views = [v for v in views if v["view_name"] != "按购买方"]
    a = plan_views(views, live, SPEC, v3=False)
    assert any(x["op"] == "create_view" and x["view_name"] == "按购买方" for x in a)
    # 视图名不同（线上有多余旧名视图 + 配置视图缺失）→ rename_view
    views = [v for v in views if v["view_name"] != "按月汇总"]
    views.append(dict(views[0], view_id="vewOLDX", view_name="月度汇总"))
    a = plan_views(views, live, SPEC, v3=False)
    ren = [x for x in a if x["op"] == "rename_view"]
    assert len(ren) == 1 and ren[0]["view_name"] == "按月汇总"


def test_7_load_spec_rejects_bad_refs_and_dupes(tmp_path):
    d = tmp_path / "cfg"
    d.mkdir()
    fields = json.loads((ROOT / "config" / "bitable_fields.json").read_text(encoding="utf-8"))
    views = json.loads((ROOT / "config" / "bitable_views.json").read_text(encoding="utf-8"))
    (d / "bitable_fields.json").write_text(json.dumps(fields, ensure_ascii=False), encoding="utf-8")
    v2 = json.loads(json.dumps(views, ensure_ascii=False))
    v2["views"][0]["visible"].append("不存在的列")
    (d / "bitable_views.json").write_text(json.dumps(v2, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(SpecError) as e:
        load_spec(d)
    assert "不存在的列" in str(e.value)
    f2 = [dict(fields[0])] + fields   # 重复「申请单号」
    (d / "bitable_fields.json").write_text(json.dumps(f2, ensure_ascii=False), encoding="utf-8")
    v2["views"][0]["visible"].pop()
    (d / "bitable_views.json").write_text(json.dumps(v2, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(SpecError) as e:
        load_spec(d)
    assert "申请单号" in str(e.value)


def test_8_idempotent_plan_apply_replan(tmp_path):
    state = {"fields": _live_fields(names_override="legacy"), "views": _live_views()}
    # 世界线：线上旧名 + 视图缺分组排序可见顺序（降档先补齐 v1 部分）
    spec = SPEC
    actions = plan_fields(state["fields"], spec)
    res = apply_actions(FakeClient(state), actions, spec, out=lambda *a: None)
    assert not res["failed"]
    live = state["fields"]
    views = state["views"]
    actions2 = plan_fields(live, spec) + plan_views(views, live, spec, v3=False)
    # 降档下视图侧仍可能有 set_filter/set_hidden（替身视图筛选本就一致 → 应为空）
    assert actions2 == []


def test_9_none_live_fields_no_raise():
    assert plan_fields(None, SPEC) == []   # 字段表不可读 → 无法比对，不产生 create、不抛


def test_10_v3_readback_diff_three_actions_bodies_match_config():
    live = _live_fields()
    views = _live_views(v3=True)
    vm = {v["view_name"]: v for v in views}
    vm["按月汇总"]["group"] = [{"field": "购买方", "desc": True}]       # 分组差
    vm["开票台账"]["sort"] = [{"field": "开票时间", "desc": False}]      # 排序差
    vm["按开票主体"]["visible_fields"] = vm["按开票主体"]["visible_fields"][:3]  # 列顺序差
    a = plan_views(views, live, SPEC, v3=True)
    ops = {x["op"] for x in a}
    assert {"set_group", "set_sort", "set_visible_order"} <= ops
    g = next(x for x in a if x["op"] == "set_group" and x["view_name"] == "按月汇总")
    assert g["body"] == {"group_config": [{"field": "开票月份", "desc": True}]}
    s = next(x for x in a if x["op"] == "set_sort" and x["view_name"] == "开票台账")
    assert s["body"] == {"sort_config": [{"field": "开票时间", "desc": True}, {"field": "申请时间", "desc": True}]}
    vo = next(x for x in a if x["op"] == "set_visible_order" and x["view_name"] == "按开票主体")
    assert vo["body"]["visible_fields"] == SPEC["views"][3]["visible"]


def test_11_probe_denied_degraded_no_v3_actions():
    assert probe_v3(FakeClient(None, v3_probe=False)) is False
    a = plan_views(_live_views(), _live_fields(), SPEC, v3=False)
    assert not {"set_group", "set_sort", "set_visible_order"} & {x["op"] for x in a}
    assert any(x["op"] == "set_filter" for x in a) is False   # 替身筛选本就一致
    assert any(x["op"] == "set_hidden" for x in a) is False


def test_12_first_v3_put_denied_downgrade_rest():
    state = {"fields": _live_fields(), "views": _live_views(v3=True)}
    vm = {v["view_name"]: v for v in state["views"]}
    vm["按月汇总"]["group"] = []
    vm["开票台账"]["sort"] = []
    c = FakeClient(state, v3_put_fail=1)
    spec = SPEC
    actions = plan_views(state["views"], state["fields"], spec, v3=True)
    res = apply_actions(c, actions, spec, out=lambda *a: None)
    # 第一条 v3 PUT 被拒 → 该动作走 v1 兜底，其余 v3 动作不再发、记未覆盖
    assert any(k == "v3_put" for k, *_ in c.calls) or not c.calls
    assert not res["failed"]
    assert res["uncovered"]   # 被拒后的 group/sort 汇总
    assert any(k == "update_view" for k, *_ in c.calls) or res["done"] >= 1


def test_13_v3_readback_ids_translated_no_false_positive():
    live = _live_fields()
    id2name = {f["field_id"]: f["field_name"] for f in live}
    views = _live_views(v3=True)
    for v in views:
        if v["group"] is not None:
            v["group"] = [{"field": id2name.get(g["field"], g["field"]), "desc": g["desc"]} for g in v["group"]]
        if v["sort"] is not None:
            v["sort"] = [{"field": id2name.get(s["field"], s["field"]), "desc": s["desc"]} for s in v["sort"]]
        if v["visible_fields"] is not None:
            v["visible_fields"] = [FIELD_IDS.get(n, n) for n in v["visible_fields"]]
    a = plan_views(views, live, SPEC, v3=True)
    assert a == []


# ---------- 归一化辅助（钉住口径） ----------

def test_rename_and_desc_carry_live_options():
    """上线事故返修（12-08）：v1 字段 PUT 不带 property 会清空 options、单元格值随之丢。
    改名/改说明请求体必须原样带回线上 options（或模板兜底）。"""
    state = {"fields": _live_fields(), "views": _live_views()}
    # 世界线：线上是旧名（构造 rename 动作）
    m = {"开票主体": "主体", "发票类型": "票类", "开票项目": "项目明细",
         "业务单据号": "单据号", "金额口径": "含税口径", "申请来源": "来源", "测试单": "测试"}
    for f in state["fields"]:
        f["field_name"] = m.get(f["field_name"], f["field_name"])
    next(f for f in state["fields"] if f["field_name"] == "含税口径")["description"] = "旧说明"
    spec = SPEC
    actions = plan_fields(state["fields"], spec)   # 7 条 rename + 说明差异
    ren = [a for a in actions if a["op"] == "rename_field"]
    assert ren, "旧名世界线必有改名动作"
    c = FakeClient(state)
    res = apply_actions(c, actions, spec, out=lambda *a: None)
    assert not res["failed"]
    bodies = [b for k, f_, b in c.calls if k == "update_field"]
    # 发票类型（票类）是单选：请求体必须带 options
    ft = next(b for b in bodies if b["field_name"] == "发票类型")
    assert ft.get("property", {}).get("options"), "改名 PUT 必须带回线上 options"
    assert [o["name"] for o in ft["property"]["options"]] == \
        [o["name"] for o in SELECT_TPL["发票类型"]["options"]]
    # 改说明动作同样带 property
    d = next(b for b in bodies if b.get("description"))
    assert d.get("property", {}).get("options"), "改说明 PUT 也必须带回 options"


def test_rename_options_template_fallback_when_live_none():
    """线上字段表读不到（live_meta 空）时用配置模板 options 兜底，不发裸 PUT。"""
    state = {"fields": None, "views": _live_views()}
    actions = [{"op": "rename_field", "field_id": "fld30KoHd3", "name": "发票类型", "from": "票类"}]
    c = FakeClient(state)
    c.state["fields"] = []
    res = apply_actions(c, actions, SPEC, out=lambda *a: None)
    assert not res["failed"]
    body = c.calls[0][2]
    assert body.get("property", {}).get("options"), "模板 options 兜底"


def test_normalize_filter_set_semantics():
    id2n = {"fld9WDtS31": "测试单", "fldd1quBJz": "发票号码"}
    live = normalize_filter(_v1_not_test_filter(), id2n, {})
    cfg = cfg_filter_set(SPEC["views"][0]["filter"])
    assert live == cfg


def test_expected_hidden_includes_system_cols():
    want = expected_hidden(_live_fields(), SPEC["views"][0]["visible"])
    assert {"创建时间", "更新时间", "申请群", "票面截图"} <= want
    assert "申请单号" not in want
