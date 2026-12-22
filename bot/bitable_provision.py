# -*- coding: utf-8 -*-
"""W-CAP21 ② 结构配置化：按 config/bitable_fields.json + bitable_views.json
规划并（--apply 时）应用多维表结构。规划全为纯函数（可单测），执行只有一个入口。

两档自适应（12-08 补充）：
- v3 档（有 base:view:read）：筛选/分组/排序/列顺序走 base/v3 PUT，请求体=配置（字段写名字）；
- 降级档（99991672）：筛选与隐藏列走 v1（名字翻 ID），分组/排序/列顺序打印「未覆盖」；
  运行中第一条 v3 PUT 被拒时，余下动作自动转降级档，末尾汇总未覆盖项。

字段：新建/改名/说明/公式永远走 v1；改名排在视图动作之前（v3 请求体的新名送出时表里已是新名）。
"""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path

from .bitable_fields import FINANCE_TO_LEGACY, LEGACY_TO_FINANCE

log = logging.getLogger(__name__)

PRIMARY_FIELD = "申请单号"

# v1 字段类型码（open api bitable v1）；模板 config 用逻辑名
TYPE_CODES = {"text": 1, "number": 2, "select": 3, "datetime": 5,
              "checkbox": 7, "user": 11, "attachment": 17, "formula": 20}
UI_TYPES = {"text": "Text", "number": "Number", "select": "SingleSelect",
            "datetime": "DateTime", "checkbox": "Checkbox", "user": "User",
            "attachment": "Attachment", "formula": "Formula"}
# v1 筛选算子映射（读回口径见设计 §1.3：is / isNotEmpty / contains）
OP_V1 = {"==": "is", "non_empty": "isNotEmpty", "intersects": "contains"}
OP_FROM_V1 = {v: k for k, v in OP_V1.items()}


class SpecError(ValueError):
    """配置校验失败（列名重复 / 引用不存在的列）。"""


# ---------- 配置装载与校验 ----------

def load_spec(config_dir) -> dict:
    d = Path(config_dir)
    fields = json.loads((d / "bitable_fields.json").read_text(encoding="utf-8"))
    views_doc = json.loads((d / "bitable_views.json").read_text(encoding="utf-8"))
    names = [f["name"] for f in fields]
    dup = sorted({n for n in names if names.count(n) > 1})
    if dup:
        raise SpecError(f"bitable_fields.json 列名重复: {dup}")
    formula = views_doc.get("formula_fields", [])
    known = set(names) | {f["name"] for f in formula}
    for f in formula:
        if not f.get("expression"):
            raise SpecError(f"公式列 {f['name']} 缺 expression")
    for v in views_doc["views"]:
        for n in v["visible"]:
            if n not in known:
                raise SpecError(f"视图 {v['name']} visible 引用不存在的列: {n}")
        flt = v["filter"]
        for cond in flt["conditions"]:
            if cond[0] not in known:
                raise SpecError(f"视图 {v['name']} filter 引用不存在的列: {cond[0]}")
        for g in v["group"] + v["sort"]:
            if g["field"] not in known:
                raise SpecError(f"视图 {v['name']} group/sort 引用不存在的列: {g['field']}")
    return {"fields": fields, "formula_fields": formula, "views": views_doc["views"]}


# ---------- 纯规划 ----------

def _live_index(live_fields: list[dict] | None) -> tuple[dict[str, dict], dict[str, str], dict[str, str], dict[str, str]]:
    """(按名索引, field_id→名, 选项 id→名, 选项 名→id)。"""
    by_name: dict[str, dict] = {}
    id_to_name: dict[str, str] = {}
    opt_id_to_name: dict[str, str] = {}
    opt_name_to_id: dict[str, str] = {}
    for f in live_fields or []:
        name = f.get("field_name") or f.get("name") or ""
        by_name[name] = f
        fid = f.get("field_id")
        if fid:
            id_to_name[fid] = name
        for o in (f.get("property") or {}).get("options") or []:
            if o.get("id"):
                opt_id_to_name[o["id"]] = o.get("name") or o["id"]
                opt_name_to_id[o.get("name") or o["id"]] = o["id"]
    return by_name, id_to_name, opt_id_to_name, opt_name_to_id


def _fin(name: str) -> str:
    """线上现行名 → 财务名（改名规划前后口径一致）。"""
    return LEGACY_TO_FINANCE.get(name, name)


def plan_fields(live_fields: list[dict] | None, spec: dict) -> list[dict]:
    """字段动作：缺列→create；旧名在→rename；说明不同→update_description；
    公式列按 ID→名归一后比对，不同→update_formula。
    live_fields=None（字段接口失败）：无法比对，返回空并告警——绝不据配置全量新建。"""
    if live_fields is None:
        log.warning("线上字段表不可读，无法规划字段动作（按 field_naming 兜底的写入路径见 bitable_sync.FieldNamer）")
        return []
    by_name, _id2n, _o2n, _n2o = _live_index(live_fields)
    actions: list[dict] = []
    for spec_f in spec["fields"]:
        name = spec_f["name"]
        live = by_name.get(name)
        if live is None:
            for legacy in spec_f.get("legacy_names") or []:
                if legacy in by_name:
                    live = by_name[legacy]
                    break
        if live is None:
            actions.append({"op": "create_field", "spec": spec_f})
            continue
        if live.get("field_name") != name:
            actions.append({"op": "rename_field", "field_id": live["field_id"],
                            "name": name, "from": live.get("field_name")})
        want_desc = (spec_f.get("description") or "").strip()
        if want_desc and (live.get("description") or "").strip() != want_desc:
            actions.append({"op": "update_description", "field_id": live["field_id"],
                            "name": name, "description": want_desc})
        # W-CAP22 收尾包 3：单选选项比对——「配置有、线上缺」→ 补选项（只增不删不改色）
        if spec_f.get("options") and (live.get("property") or {}).get("options") is not None:
            live_opts = (live.get("property") or {}).get("options") or []
            live_names = {o.get("name") for o in live_opts}
            missing = [o for o in spec_f["options"] if o["name"] not in live_names]
            if missing:
                actions.append({"op": "add_options", "field_id": live["field_id"],
                                "name": name,
                                "existing": list(live_opts),        # 线上原样（带 id/color）
                                "add": [{"name": o["name"],
                                         **({"color": c} if (c := option_color(o)) is not None else {})}
                                        for o in missing]})
    _, id2n, _o2n, _n2o = _live_index(live_fields)
    for spec_f in spec["formula_fields"]:
        name = spec_f["name"]
        live = by_name.get(name)
        if live is None:
            actions.append({"op": "create_field", "spec": spec_f})
            continue
        live_expr = _norm_formula((live.get("property") or {}).get("formula_expression") or "",
                                  id2n)
        if live_expr != _norm_formula(spec_f["expression"], {}):
            actions.append({"op": "update_formula", "field_id": live["field_id"],
                            "name": name, "expression": spec_f["expression"]})
    return actions


def _norm_formula(expr: str, id_to_name: dict[str, str]) -> str:
    """公式表达式归一：字段 ID 换成名字，去空白。识别两种 ID 形式：
    [fldXXX] 与 bitable::$table[tblXXX].$field[fldXXX]。"""
    def repl(m: re.Match) -> str:
        fid = m.group(1) or m.group(2)
        return "[" + (id_to_name.get(fid, fid)) + "]"
    out = re.sub(r"bitable::\$table\[[^\]]+\]\.\$field\[(fld[A-Za-z0-9]+)\]|\[(fld[A-Za-z0-9]+)\]", repl, expr or "")
    return re.sub(r"\s+", "", out)


def _norm_value(v, opt_id_to_name: dict[str, str]):
    """筛选 value 归一：JSON 串解析；单元素布尔数组拆包（读回 "==false" 是 "[false]"）；
    空串/None → None（non_empty 条件）；数组→选项名 frozenset；其余原样。"""
    if v is None or v == "":
        return None
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except (json.JSONDecodeError, ValueError):
            return v
        if v is None or v == "":
            return None
    if isinstance(v, list) and len(v) == 1 and isinstance(v[0], bool):
        return v[0]
    if isinstance(v, list):
        return frozenset(_fin(opt_id_to_name.get(o, o)) if isinstance(o, str) else str(o) for o in v)
    return v


def normalize_filter(filter_info: dict | None, id_to_name: dict[str, str],
                     opt_id_to_name: dict[str, str]) -> frozenset:
    """v1/v3 读回的筛选 → {(财务列名, 算子, value)} 集合（去 condition_id，按集合比）。"""
    out: set[tuple] = set()
    if not filter_info:
        return frozenset(out)
    for c in filter_info.get("conditions") or []:
        if isinstance(c, dict):     # v1 filter_info
            fname = _fin(id_to_name.get(c.get("field_id") or "", c.get("field_id") or ""))
            op = OP_FROM_V1.get(c.get("operator"), c.get("operator"))
            val = _norm_value(c.get("value"), opt_id_to_name)
        else:                        # v3/配置元组形态 [name, op, value]
            fname, op, val = _fin(c[0]), c[1], _norm_value(c[2], opt_id_to_name)
        out.add((fname, op, val))
    return frozenset(out)


def cfg_filter_set(flt: dict) -> frozenset:
    return normalize_filter({"conditions": [[c[0], c[1], c[2]] for c in flt["conditions"]]}, {}, {})


def _norm_order(items: list | None, id_to_name: dict[str, str] | None = None) -> list[tuple[str, bool]]:
    """v3 读回 group/sort → [(财务列名, desc)]；字段是 ID 时翻名。"""
    out = []
    for it in items or []:
        if isinstance(it, dict):
            f = it.get("field") or it.get("field_name") or ""
        else:
            f = it[0]
        if id_to_name:
            f = id_to_name.get(f, f)
        out.append((_fin(f), bool(it.get("desc") if isinstance(it, dict) else it[1])))
    return out


def expected_hidden(live_fields: list[dict], visible_names: list[str]) -> set[str]:
    """全部字段（财务名口径，含系统列）− visible = 应隐藏集合。"""
    vis = set(_fin(n) for n in visible_names)
    return {_fin(f.get("field_name") or "") for f in live_fields} - vis


def _visible_equal(live: list[str], want: list[str], id_to_name: dict[str, str]) -> bool:
    """可见列表按顺序比（ID 翻名）；主字段被接口强制排首位属正常，不算差异。"""
    live_n = [_fin(id_to_name.get(x, x)) for x in live]
    if live_n == want:
        return True
    if live_n and live_n[0] == PRIMARY_FIELD and live_n[1:] == want:
        return True
    if want and want[0] == PRIMARY_FIELD and live_n[1:] == want[1:] and set(live_n) == set(want):
        return True
    return False


def plan_views(live_views: list[dict], live_fields: list[dict] | None, spec: dict,
               v3: bool) -> list[dict]:
    """视图动作。v3 档：set_filter/set_group/set_sort/set_visible_order；
    降级档：set_filter（v1）+ set_hidden。视图缺失→create_view（先建后对齐）。"""
    by_name, id2n, opt_id2n, opt_name2id = _live_index(live_fields)
    spec_names = {v["name"] for v in spec["views"]}
    live_by_name = {v.get("view_name"): v for v in live_views}
    unmatched = [v for v in live_views if v.get("view_name") not in spec_names]
    actions: list[dict] = []
    for spec_v in spec["views"]:
        name = spec_v["name"]
        live = live_by_name.get(name)
        if live is None:
            if unmatched:     # 线上有配置里没有的旧名视图 → 改名对齐
                old = unmatched.pop(0)
                actions.append({"op": "rename_view", "view_id": old.get("view_id"),
                                "view_name": name, "from": old.get("view_name")})
                live = old
            else:
                actions.append({"op": "create_view", "view_name": name,
                                "view_type": spec_v.get("type", "grid")})
                live = {}
        vid = live.get("view_id")
        base = {"op": None, "view_id": vid, "view_name": name}

        # 筛选
        cfg_set = cfg_filter_set(spec_v["filter"])
        live_set = normalize_filter(live.get("filter_info"), id2n, opt_id2n)
        if live_set != cfg_set:
            a = dict(base, op="set_filter",
                     v3_body={"logic": spec_v["filter"]["logic"],
                              "conditions": [list(c) for c in spec_v["filter"]["conditions"]]},
                     v1_body=_v1_filter_body(spec_v["filter"], by_name, opt_name2id))
            actions.append(a)

        if v3:
            if _norm_order(live.get("group"), id2n) != _norm_order(spec_v["group"]):
                actions.append(dict(base, op="set_group",
                                    body={"group_config": [dict(f, desc=bool(f["desc"])) for f in spec_v["group"]]}))
            if _norm_order(live.get("sort"), id2n) != _norm_order(spec_v["sort"]):
                actions.append(dict(base, op="set_sort",
                                    body={"sort_config": [dict(f, desc=bool(f["desc"])) for f in spec_v["sort"]]}))
            live_vis = list(live.get("visible_fields") or [])
            if not _visible_equal(live_vis, spec_v["visible"], id2n):
                actions.append(dict(base, op="set_visible_order",
                                    body={"visible_fields": list(spec_v["visible"])},
                                    v1_hidden=sorted(expected_hidden(live_fields or [], spec_v["visible"]))))
        else:
            want_hidden = expected_hidden(live_fields or [], spec_v["visible"])
            live_hidden = {_fin(id2n.get(h, h)) for h in live.get("hidden_fields") or []}
            if live_hidden != want_hidden:
                ids = []
                for fname in sorted(want_hidden):
                    f = by_name.get(FINANCE_TO_LEGACY.get(fname, fname)) or by_name.get(fname)
                    if f and f.get("field_id"):
                        ids.append(f["field_id"])
                actions.append(dict(base, op="set_hidden", view_id=vid, view_name=name,
                                    hidden_ids=ids))
    return actions


def _v1_filter_body(flt: dict, by_name: dict[str, dict], opt_name_to_id: dict[str, str]) -> dict:
    """配置筛选 → v1 filter_info（字段/选项翻 ID；value 发 JSON 串形态，
    与读回一致——被拒时按 §3.3 对策改发数组）。"""
    conds = []
    for fname, op, val in flt["conditions"]:
        f = by_name.get(fname) or by_name.get(FINANCE_TO_LEGACY.get(fname, fname))
        c: dict = {"field_id": (f or {}).get("field_id", fname), "operator": OP_V1.get(op, op)}
        if op == "non_empty" or val is None:
            c["value"] = None
        elif isinstance(val, list):
            ids = [opt_name_to_id.get(o, o) for o in val]
            c["value"] = json.dumps(ids, ensure_ascii=False)
        else:
            c["value"] = json.dumps([val], ensure_ascii=False).replace('"', '') \
                if isinstance(val, bool) else json.dumps([val], ensure_ascii=False)
        conds.append(c)
    return {"filter_info": {"conjunction": flt.get("logic", "or"), "conditions": conds}}


# ---------- 线上状态收集 ----------

def collect_live(client, *, v3: bool) -> dict:
    fields = client.bitable_fields()
    views = []
    for v in client.bitable_views():
        item = {"view_id": v.get("view_id"), "view_name": v.get("view_name"),
                "filter_info": None, "hidden_fields": None,
                "group": None, "sort": None, "visible_fields": None}
        try:
            d = client.bitable_view(v["view_id"]) or {}
            item["filter_info"] = d.get("filter_info")
            item["hidden_fields"] = d.get("hidden_fields")
        except Exception as e:  # noqa: BLE001
            log.warning("读视图详情失败 %s: %s", v.get("view_name"), e)
        if v3:
            for key, path in (("group", f"views/{v['view_id']}/group"),
                              ("sort", f"views/{v['view_id']}/sort"),
                              ("visible_fields", f"views/{v['view_id']}/visible_fields")):
                try:
                    d = client.bitable_v3_get(path) or {}
                    # 首验实测（表副本）：GET 直接回数组（[{"field","desc"}] / [名字…]），
                    # 不带 {key: …} 包裹；两种都认
                    if isinstance(d, list):
                        item[key] = d
                    else:
                        item[key] = d.get(key) or d.get(f"{key}_config" if key != "visible_fields" else key)
                except Exception as e:  # noqa: BLE001
                    log.warning("读 v3 %s 失败 %s: %s", key, v.get("view_name"), e)
        views.append(item)
    return {"fields": fields, "views": views}


def probe_v3(client) -> bool:
    """GET base/v3 …/views：成功→v3 档；99991672→降级档。"""
    try:
        client.bitable_v3_get("views?page_size=100")
        return True
    except Exception as e:  # noqa: BLE001
        msg = str(e)
        if "99991672" in msg:
            log.info("v3 视图接口无权限（99991672），走降级档")
            return False
        raise


# ---------- 执行 ----------

NO_PERM = "99991672"


# W-CAP22 收尾包 3：配置 (hue, lightness) → 平台调色板索引。已知锚点（Chief 18:30 线上读回）：
# Red 11/33、Green 15/37、Yellow 20/42，规则 Dark = Light + 22；Orange/Turquoise/Blue/Gray
# Light 值 12/16/18/21 为线上实测。映射表只放这里，平台调色板不进 config。
OPTION_COLOR_INDEX: dict[tuple[str, str], int] = {
    ("Red", "Light"): 11, ("Red", "Dark"): 33,
    ("Green", "Light"): 15, ("Green", "Dark"): 37,
    ("Yellow", "Light"): 20, ("Yellow", "Dark"): 42,
    ("Orange", "Light"): 12, ("Orange", "Dark"): 34,
    ("Turquoise", "Light"): 16, ("Turquoise", "Dark"): 38,
    ("Blue", "Light"): 18, ("Blue", "Dark"): 40,
    ("Gray", "Light"): 21, ("Gray", "Dark"): 43,
}


def option_color(opt: dict) -> "int | None":
    """配置选项 → 平台 color 索引；表里没有的（未登记组合）不带 color（平台自动分配）。"""
    idx = OPTION_COLOR_INDEX.get((str(opt.get("hue") or ""), str(opt.get("lightness") or "")))
    return None if idx is None else idx


def _field_body(spec_f: dict) -> dict:
    b: dict = {"field_name": spec_f["name"], "type": TYPE_CODES[spec_f["type"]]}
    ui = UI_TYPES.get(spec_f["type"])
    if ui:
        b["ui_type"] = ui
    prop: dict = {}
    if spec_f.get("options"):
        prop["options"] = [{"name": o["name"], **({"color": c} if (c := option_color(o)) is not None else {})}
                           for o in spec_f["options"]]
    if spec_f.get("type") == "select" and spec_f.get("multiple"):
        prop["multiple"] = True
    style = spec_f.get("style") or {}
    if spec_f["type"] == "number":
        prop["formatter"] = "0.00"
    if spec_f["type"] == "datetime":
        prop["date_formatter"] = (style.get("format") or "yyyy-MM-dd HH:mm")
    if spec_f["type"] == "formula":
        b["expression"] = spec_f["expression"]
    if prop:
        b["property"] = prop
    if spec_f.get("description"):
        b["description"] = {"text": spec_f["description"], "disable_sync": False}
    return b


def _describe(a: dict) -> str:
    op = a["op"]
    vn = a.get("view_name") or ""
    if op == "create_field":
        return f"新建列 {a['spec']['name']}"
    if op == "rename_field":
        return f"改名 {a['from']} → {a['name']}"
    if op == "update_description":
        return f"改说明 {a['name']}"
    if op == "update_formula":
        return f"改公式 {a['name']}"
    if op == "add_options":
        return f"补选项 {a['name']}: {'、'.join(o['name'] for o in a['add'])}"
    if op == "create_view":
        return f"新建视图 {vn}"
    if op == "rename_view":
        return f"视图改名 {a.get('from')} → {vn}"
    return f"{op} {vn}"


def apply_actions(client, actions: list[dict], spec: dict, *, out=print) -> dict:
    """执行动作；v3 PUT 被拒（99991672）时该动作转 v1 兜底/记未覆盖，
    后续 v3 动作直接走降级。视图引用 view_id=None 的（本轮新建）按名解析。"""
    res = {"done": 0, "failed": [], "uncovered": []}
    v3_ok = True
    view_ids: dict[str, str] = {}
    spec_by_name = {f["name"]: f for f in spec.get("fields") or []}
    # 首验实测（副本表 99992402/1254001）：v1 字段 PUT 必须带 field_name+type+ui_type；
    # 说明要对象形 {"text","disable_sync"}；公式走 property.formula_expression（字段名引用可接受）。
    live_meta: dict[str, dict] = {}
    try:
        for f in client.bitable_fields():
            live_meta[f.get("field_id")] = {"type": f.get("type"), "ui_type": f.get("ui_type"),
                                            "property": f.get("property")}
    except Exception:  # noqa: BLE001
        pass

    def field_update_body(fid: str, name: str, **extra) -> dict:
        meta = live_meta.get(fid) or {}
        b = {"field_name": name, "type": meta.get("type", 1), "ui_type": meta.get("ui_type", "Text")}
        # 上线事故返修（12-08）：v1 字段 PUT 不带 property 时服务端会清空 options、
        # 单元格值随之丢。改名/改说明必须原样带回线上现有 property（select 的
        # options、number/datetime 的 formatter 等）；线上读不到时用配置模板 options 兜底。
        if meta.get("property") is not None:
            b["property"] = meta["property"]
        elif name in spec_by_name:
            tpl = _field_body(spec_by_name[name])
            if tpl.get("property"):
                b["property"] = tpl["property"]
        b.update(extra)
        return b

    def vid(a: dict) -> str | None:
        if a.get("view_id"):
            return a["view_id"]
        return view_ids.get(a.get("view_name") or "")

    for a in actions:
        op = a["op"]
        try:
            if op == "create_field":
                client.bitable_create_fields([_field_body(a["spec"])])
            elif op == "add_options":
                # v1 PUT 整个 property.options：线上现有原样带回（带 id/color）+ 追加新项
                client.bitable_update_field(a["field_id"], field_update_body(
                    a["field_id"], a["name"],
                    property={"options": list(a["existing"]) + list(a["add"])}))
            elif op == "rename_field":
                client.bitable_update_field(a["field_id"], field_update_body(a["field_id"], a["name"]))
            elif op == "update_description":
                client.bitable_update_field(a["field_id"], field_update_body(
                    a["field_id"], a["name"],
                    description={"text": a["description"], "disable_sync": False}))
            elif op == "update_formula":
                client.bitable_update_field(a["field_id"], field_update_body(
                    a["field_id"], a["name"],
                    ui_type="Formula",
                    property={"formula_expression": a["expression"]}))
            elif op == "create_view":
                d = client.bitable_create_view(a["view_name"], a.get("view_type", "grid"))
                new_id = d.get("view_id") or (d.get("view") or {}).get("view_id")
                if new_id:
                    view_ids[a["view_name"]] = new_id
            elif op == "set_filter":
                if v3_ok:
                    try:
                        client.bitable_v3_put(f"views/{vid(a)}/filter", a["v3_body"])
                    except Exception as e:  # noqa: BLE001
                        if NO_PERM not in str(e):
                            raise
                        v3_ok = False
                        client.bitable_update_view(vid(a), {"property": a["v1_body"]})
                else:
                    client.bitable_update_view(vid(a), {"property": a["v1_body"]})
            elif op == "set_hidden":
                client.bitable_update_view(vid(a), {"property": {"hidden_fields": a["hidden_ids"]}})
            elif op == "set_group":
                if v3_ok:
                    try:
                        client.bitable_v3_put(f"views/{vid(a)}/group", a["body"])
                    except Exception as e:  # noqa: BLE001
                        if NO_PERM not in str(e):
                            raise
                        v3_ok = False
                        res["uncovered"].append(f"分组 {a['view_name']}（需 base:view:write_only；lark-cli 手工命令见设计 §3.4）")
                else:
                    res["uncovered"].append(f"分组 {a['view_name']}（需 base:view:write_only）")
            elif op == "set_sort":
                if v3_ok:
                    try:
                        client.bitable_v3_put(f"views/{vid(a)}/sort", a["body"])
                    except Exception as e:  # noqa: BLE001
                        if NO_PERM not in str(e):
                            raise
                        v3_ok = False
                        res["uncovered"].append(f"排序 {a['view_name']}（需 base:view:write_only；lark-cli 手工命令见设计 §3.4）")
                else:
                    res["uncovered"].append(f"排序 {a['view_name']}（需 base:view:write_only）")
            elif op == "set_visible_order":
                if v3_ok:
                    try:
                        client.bitable_v3_put(f"views/{vid(a)}/visible_fields", a["body"])
                    except Exception as e:  # noqa: BLE001
                        if NO_PERM not in str(e):
                            raise
                        v3_ok = False
                        client.bitable_update_view(vid(a), {"property": {"hidden_fields": a.get("v1_hidden") or []}})
                else:
                    client.bitable_update_view(vid(a), {"property": {"hidden_fields": a.get("v1_hidden") or []}})
            elif op == "rename_view":
                client.bitable_update_view(a["view_id"], {"view_name": a["view_name"]})
            else:
                res["failed"].append(f"未知动作 {op}")
                continue
            res["done"] += 1
            out(f"  ✓ {_describe(a)}")
        except Exception as e:  # noqa: BLE001
            res["failed"].append(f"{_describe(a)}: {e}")
            out(f"  [FAIL] {_describe(a)}: {e}")
    return res


# ---------- CLI 编排 ----------

def run(client, settings: dict, *, dry_run: bool = True, new_table: str | None = None,
        config_dir: str | Path | None = None, out=print) -> int:
    """bitable provision 主入口。返回 rc：0=无差异/应用成功；1=仍有差异；2=失败。"""
    import sys
    root = Path(config_dir) if config_dir else Path(__file__).resolve().parent.parent / "config"
    spec = load_spec(root)
    if new_table:
        bodies = [_field_body(f) for f in spec["fields"]]
        for f in spec["formula_fields"]:
            bodies.append(_field_body(f))
        d = client.bitable_create_table(new_table, bodies)
        out(f"  ✓ 已建表 {new_table}（table_id={d.get('table_id')}），继续按配置规划视图…")
    v3 = probe_v3(client)
    out(f"  视图接口档位: {'v3（分组/排序/列顺序可写）' if v3 else '降级（99991672 无 base:view:read）'}")
    if not v3 and not dry_run:
        out("  [WARN] 降级档下分组、排序、列顺序不做， apply 后会汇总未覆盖项（手工命令见设计 §3.4）")
    live = collect_live(client, v3=v3)
    actions = plan_fields(live["fields"], spec) + plan_views(live["views"], live["fields"], spec, v3)
    n = len(actions)
    for a in actions:
        out(f"  - {_describe(a)}")
    if not v3:
        g = sum(1 for v in spec["views"] if v["group"])
        so = sum(1 for v in spec["views"] if v["sort"])
        vo = sum(1 for v in spec["views"] if len(v["visible"]))
        out(f"  未覆盖（需 base:view:read）：分组 {g} 个视图、排序 {so} 个视图、列顺序 {vo} 个视图，见设计 §3.4")
    if dry_run:
        out(f"  → 差异 {n} 处（dry-run，未写）")
        return 0 if n == 0 else 1
    if n == 0:
        out("  无差异，无需 apply")
        return 0
    res = apply_actions(client, actions, spec, out=out)
    if res["uncovered"]:
        out("  未覆盖项:")
        for u in res["uncovered"]:
            out(f"    - {u}")
    # 统一重读，报残留差异
    live2 = collect_live(client, v3=v3)
    actions2 = plan_fields(live2["fields"], spec) + plan_views(live2["views"], live2["fields"], spec, v3)
    out(f"  → 执行 {res['done']} 条动作，失败 {len(res['failed'])}，残留差异 {len(actions2)} 处")
    if res["failed"]:
        return 2
    return 0 if not actions2 else 1
