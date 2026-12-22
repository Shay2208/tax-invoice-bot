# -*- coding: utf-8 -*-
"""W32 独立验收补充用例（①~④）。全部落 tmp / 假客户端，零真实写入。"""
from __future__ import annotations

import json
from types import SimpleNamespace

from bot import config as C
from bot import ledger_purge as LP
from bot.bitable_fields import FieldNamer
from bot.bitable_provision import SpecError, apply_actions, load_spec
from bot.bitable_sync import BitableSync


def _rec(rid, status="cancelled", **kw):
    d = {"request_id": rid, "entity_id": "x1", "invoice_type": "general", "status": status,
         "buyer": {"name": "B", "tax_id": "T"}, "lines": [],
         "total_ex_tax": 1.0, "total_tax": 0.06, "total_with_tax": 1.06,
         "created_at": "2026-12-08T10:00:00+08:00"}
    d.update(kw)
    return d


# ① FieldNamer 新旧同在 → 按 naming 取并告警（每实例一次）
def test_fieldnamer_both_names_warns_once(caplog):
    import logging
    names = frozenset({"主体", "开票主体", "票类", "发票类型"})
    with caplog.at_level(logging.WARNING, logger="bot.bitable_fields"):
        legacy = FieldNamer(names, "legacy")
        finance = FieldNamer(names, "finance")
        assert legacy.col("开票主体") == "主体" and finance.col("开票主体") == "开票主体"
    msgs = [r.getMessage() for r in caplog.records if "同时存在新旧列名" in r.getMessage()]
    assert len(msgs) == 2, f"新旧同在必须告警（两个改名对各一次），实际 {len(msgs)}: {msgs}"
    assert "legacy" in msgs[0] and "主体" in msgs[0]
    # 同一实例第二次解析不再重复告警
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="bot.bitable_fields"):
        legacy.col("发票类型")
    assert not [r for r in caplog.records if "同时存在新旧列名" in r.getMessage()], \
        "同一实例同一改名对不重复告警"


# ② v3 首个 PUT 被拒（99991672）→ 余下 v3 动作转降级/未覆盖，已成功的保留
def test_v3_first_put_rejected_falls_back():
    calls = []
    class FakeClient:
        def bitable_fields(self):
            return []
        def bitable_update_view(self, vid, body):
            calls.append(("v1_view", vid, body))
            return {}
        def bitable_v3_put(self, path, body):
            calls.append(("v3", path, body))
            raise RuntimeError("99991672 Forbidden")
    # 两个动作：set_filter（v3 被拒→v1 兜底）+ set_group（转降级→未覆盖）
    actions = [
        {"op": "set_filter", "view_id": "v1", "view_name": "开票台账",
         "v3_body": {"logic": "or", "conditions": []},
         "v1_body": {"filter_info": {"conjunction": "or", "conditions": []}}},
        {"op": "set_group", "view_id": "v1", "view_name": "按月汇总",
         "body": {"group_config": [{"field": "开票月份", "desc": True}]}},
        {"op": "set_sort", "view_id": "v1", "view_name": "按月汇总",
         "body": {"sort_config": [{"field": "开票时间", "desc": True}]}},
    ]
    res = apply_actions(FakeClient(), actions, {}, out=lambda *_: None)
    assert not res["failed"], "被拒动作转兜底不算失败"
    assert len(res["uncovered"]) == 2, "group/sort 转「未覆盖」"
    assert res["done"] == 3, "set_filter(v1 兜底) + set_group/set_sort(未覆盖) 都计入 done"
    kinds = [c[0] for c in calls]
    assert "v3" in kinds and "v1_view" in kinds, "首个 v3 被拒后该动作走 v1 兜底"
    v3_after = [c for c in calls[kinds.index("v3") + 1:] if c[0] == "v3"]
    assert not v3_after, "v3 被拒后余下动作不再走 v3"


# ③ 配置引用不存在的列 → SpecError 且含列名（visible / filter / group 分別验证）
def _spec_dir(tmp_path, bad):
    (tmp_path / "bitable_fields.json").write_text(
        json.dumps([{"name": "申请单号", "type": "text"}], ensure_ascii=False), encoding="utf-8")
    v = {"name": "开票台账", "type": "grid",
         "visible": ["申请单号"], "filter": {"logic": "or", "conditions": []},
         "group": [], "sort": []}
    if bad == "visible":
        v["visible"].append("幽灵列A")
    elif bad == "filter":
        v["filter"]["conditions"] = [["幽灵列B", "==", False]]
    else:
        v["group"] = [{"field": "幽灵列C", "desc": False}]
    (tmp_path / "bitable_views.json").write_text(json.dumps(
        {"formula_fields": [], "views": [v]}, ensure_ascii=False), encoding="utf-8")


def test_load_spec_unknown_column(tmp_path):
    for bad, col in (("visible", "幽灵列A"), ("filter", "幽灵列B"), ("group", "幽灵列C")):
        d = tmp_path / bad
        d.mkdir()
        _spec_dir(d, bad)
        try:
            load_spec(d)
            raised = False
        except SpecError as e:
            raised = True
            assert col in str(e), f"报错须含列名 {col}，实际: {e}"
        assert raised, f"{bad} 引用不存在的列必须报错"


# ④ 两套列名下 BitableSync.sync 写出的字段键
def _sync_fields(live_names, naming):
    upserted = {}
    class FakeClient:
        def bitable_fields(self):
            return [{"field_name": n} for n in live_names]
        def bitable_find_record(self, rid):
            return "rec_1"
        def bitable_upsert(self, fields, rid):
            upserted.update(fields)
            return rid
    led = SimpleNamespace()
    s = {"bitable": {"enabled": True, "app_token": "a", "table_id": "t",
                     "field_naming": naming},
         "entities": [{"entity_id": "x1", "name": "E", "tax_id": "91", "is_default": True}]}
    bs = BitableSync(FakeClient(), led, s)
    bs.sync(_rec("INV-20261208-0001", status="cancelled"))
    return upserted


def test_sync_field_keys_both_namings():
    legacy_keys = _sync_fields({"主体", "票类", "测试"}, "legacy")
    finance_keys = _sync_fields({"开票主体", "发票类型", "测试单"}, "finance")
    assert "主体" in legacy_keys and "开票主体" not in legacy_keys, "旧名表 → 写旧名键"
    assert "开票主体" in finance_keys and "主体" not in finance_keys, "新名表 → 写新名键"
    for k in ("申请单号", "状态", "错误信息"):
        assert k in legacy_keys and k in finance_keys, "未改名列两套口径都原样"


# ⑤ CLI 级：--force 经真实 argparse 解析（runner.main），不报 unrecognized；dry-run 零写入
def test_cli_force_flag_reaches_cmd(tmp_path, monkeypatch, capsys):
    import runner
    s = C._deep_merge(C.DEFAULTS, {"entities": [], "feishu": {}, "bitable": {"enabled": False}})
    s["_settings_path"] = str(tmp_path / "settings.yaml")
    monkeypatch.setattr(C, "load_settings", lambda path=None: s)
    monkeypatch.setattr(LP, "listener_running", lambda: True)   # 模拟 listener 在跑
    p = tmp_path / "ledger.jsonl"
    p.write_text(json.dumps(_rec("INV-20261208-0001"), ensure_ascii=False) + "\n", encoding="utf-8")
    monkeypatch.setattr(C, "ledger_path", lambda s_: p)
    st = str(tmp_path / "settings.yaml")
    # dry-run + --force：argparse 收下、cmd 收到，零写入
    rc = runner.main(["--settings", st, "ledger", "purge", "INV-20261208-0001", "--force"])
    out = capsys.readouterr().out
    assert rc == 0, f"--force 必须被 argparse 接受（dry-run rc=0），实际 rc={rc}"
    assert "dry-run" in out
    assert "INV-20261208-0001" in p.read_text(encoding="utf-8"), "dry-run 零写入"
    # --apply --force：守卫放行走到 apply（listener_running=True 下没有 --force 会 rc=4）
    rc2 = runner.main(["--settings", st, "ledger", "purge", "INV-20261208-0001", "--apply", "--force"])
    assert rc2 == 0, f"--apply --force 应放行并成功，实际 rc={rc2}"
    assert "INV-20261208-0001" not in p.read_text(encoding="utf-8")
