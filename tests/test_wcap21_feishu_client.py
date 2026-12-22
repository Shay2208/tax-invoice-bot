# -*- coding: utf-8 -*-
"""W-CAP21 步骤 1：FeishuClient 字段列表切 v1 + 翻页、薄封装、bitable test 默认不写 TEST 行。
monkeypatch get/post/put/patch 记录路径与请求体，不联网。"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from bot import bitable_sync as BS
from bot import config as C
from bot.feishu_client import FeishuClient


class RecordingClient(FeishuClient):
    """打空 __init__ 依赖，get/post/put/patch 走脚本化回包并记录调用。"""

    def __init__(self):
        self.s = C._deep_merge(C.DEFAULTS, {"bitable": {"enabled": True, "app_token": "APP", "table_id": "TBL"}})
        self.bitable = self.s["bitable"]
        self._tok = None
        self._tok_exp = 0.0
        self.app_id = "APP"
        self._secret = "x"
        self.calls: list[tuple[str, str]] = []
        self.bodies: list = []
        self.script: list[dict] = []       # 每次调用按顺序弹一个回包
        self.default = {}

    def token(self):
        return "tok-test"

    def _reply(self, method, path):
        self.calls.append((method, path))
        if self.script:
            item = self.script.pop(0)
            return item.get("body", self.default)
        return self.default

    def get(self, path, **kw):
        return self._reply("GET", path)

    def post(self, path, body=None, **kw):
        self.bodies.append(body)
        return self._reply("POST", path)

    def put(self, path, body=None, **kw):
        self.bodies.append(body)
        return self._reply("PUT", path)

    def patch(self, path, body=None, **kw):
        self.bodies.append(body)
        return self._reply("PATCH", path)


def test_v1_fields_pagination_two_pages_merged():
    c = RecordingClient()
    c.default = {"items": [], "has_more": False}
    c.script = [
        {"body": {"items": [{"field_name": "申请单号", "field_id": "f1", "type": 1}],
                  "has_more": True, "page_token": "p2"}},
        {"body": {"items": [{"field_name": "状态", "field_id": "f2", "type": 2}],
                  "has_more": False}},
    ]
    fields = c.bitable_fields()
    assert [f["field_name"] for f in fields] == ["申请单号", "状态"], "两页合并"
    v1_paths = [p for m, p in c.calls]
    assert all("/bitable/v1/apps/APP/tables/TBL/fields" in p for p in v1_paths), "走 v1 路径"
    assert "page_token=p2" in v1_paths[1], "第二页带 page_token"


def test_bitable_views_and_view_detail():
    c = RecordingClient()
    c.default = {"items": [{"view_id": "vew1", "view_name": "开票台账"}]}
    views = c.bitable_views()
    assert views[0]["view_name"] == "开票台账"
    c.script = [{"body": {"view": {"property": {"filter_info": {"conditions": []},
                                                "hidden_fields": ["f9"]}}}}]   # 首验实测形状
    v = c.bitable_view("vew1")
    assert v["hidden_fields"] == ["f9"]
    assert c.calls[-1] == ("GET", "/bitable/v1/apps/APP/tables/TBL/views/vew1")


def test_bitable_list_records_paginates():
    c = RecordingClient()
    c.script = [
        {"body": {"items": [{"record_id": "r1", "fields": {"申请单号": "INV-1"}}],
                  "has_more": True, "page_token": "tok2"}},
        {"body": {"items": [{"record_id": "r2", "fields": {"申请单号": "INV-2"}}],
                  "has_more": False}},
    ]
    recs = c.bitable_list_records()
    assert [r["record_id"] for r in recs] == ["r1", "r2"]
    assert "page_token=tok2" in c.calls[1][1], "第二页带 page_token"


def test_bitable_delete_records_body():
    c = RecordingClient()
    c.default = {}
    c.bitable_delete_records(["r1", "r2"])
    m, path = c.calls[0]
    assert m == "POST" and path.startswith("/bitable/v1/apps/APP/tables/TBL/records/batch_delete")
    assert c.bodies and c.bodies[-1] == {"records": ["r1", "r2"]}


def test_create_update_field_and_view_paths():
    c = RecordingClient()
    c.default = {}
    c.bitable_create_fields([{"field_name": "税率", "type": 2}])
    c.bitable_update_field("fldb", {"description": "x"})
    c.bitable_create_view("新视图")
    c.bitable_update_view("vew1", {"property": {}})
    methods = [m for m, _ in c.calls]
    assert methods == ["POST", "PUT", "POST", "PATCH"], "薄封装走对方法"


def test_select_multiples_eats_v1_shape():
    """v1 字段形状（field_name + property.multiple）直接吃；单选 v1 无 multiple 键按 False。"""
    defs = [{"field_name": "状态", "type": 2, "property": {}},
            {"field_name": "业务类型", "type": 2, "property": {"multiple": False}}]
    out = BS._select_multiples(defs)
    assert out["状态"] is False and out["业务类型"] is False
    multi = BS._select_multiples([{"field_name": "状态", "property": {"multiple": True}}])
    assert multi["状态"] is True


def test_bitable_test_default_no_write(monkeypatch, tmp_path, capsys):
    """`bitable test` 默认不写 TEST 行（W-CAP21 §0.7）。"""
    import runner
    s = C._deep_merge(C.DEFAULTS, {"feishu": {"app_id": "cli_x", "app_secret_key": "k"},
                                   "bitable": {"enabled": True, "app_token": "APP", "table_id": "TBL"}})
    s["_settings_path"] = str(tmp_path / "settings.yaml")

    class FakeClient:
        def __init__(self, settings):
            self.bitable = settings["bitable"]
            self.upserts: list = []
            self.deletes: list = []
        def token(self):
            return "tok123456"
        def get(self, path, **kw):
            return {"bot_name": "b", "open_id": "ou"}
        def bitable_fields(self):
            return [{"field_name": f} for f in ("申请单号", "状态")]
        def bitable_upsert(self, fields, record_id=None):
            self.upserts.append(fields)
            return "rid"
        def bitable_delete_records(self, ids):
            self.deletes.append(ids)

    fake = FakeClient(s)
    monkeypatch.setattr(C, "load_settings", lambda path=None: s)
    monkeypatch.setattr("bot.feishu_client.FeishuClient", FakeClient)
    args = SimpleNamespace(action="test", settings=str(tmp_path / "settings.yaml"), write_probe=False)
    rc = runner.cmd_bitable(args)
    out = capsys.readouterr().out
    assert rc == 0 and fake.upserts == [], "默认零写入"
    assert "未写测试行" in out
    assert "多维表字段 2 个" in out


def test_bitable_test_write_probe_writes_and_self_deletes(monkeypatch, tmp_path, capsys):
    import runner
    s = C._deep_merge(C.DEFAULTS, {"feishu": {"app_id": "cli_x", "app_secret_key": "k"},
                                   "bitable": {"enabled": True, "app_token": "APP", "table_id": "TBL"}})
    s["_settings_path"] = str(tmp_path / "settings.yaml")

    class FakeClient:
        def __init__(self, settings):
            self.bitable = settings["bitable"]
            self.upserts: list = []
            self.deletes: list = []
        def token(self):
            return "tok123456"
        def get(self, path, **kw):
            return {"bot_name": "b", "open_id": "ou"}
        def bitable_fields(self):
            return [{"field_name": "申请单号"}]
        def bitable_upsert(self, fields, record_id=None):
            self.upserts.append(fields)
            return "rid9"
        def bitable_delete_records(self, ids):
            self.deletes.append(ids)

    made: list = []

    class FakeClient:
        def __init__(self, settings):
            made.append(self)
            self.bitable = settings["bitable"]
            self.upserts: list = []
            self.deletes: list = []
        def token(self):
            return "tok123456"
        def get(self, path, **kw):
            return {"bot_name": "b", "open_id": "ou"}
        def bitable_fields(self):
            return [{"field_name": "申请单号"}]
        def bitable_upsert(self, fields, record_id=None):
            self.upserts.append(fields)
            return "rid9"
        def bitable_delete_records(self, ids):
            self.deletes.append(ids)

    monkeypatch.setattr(C, "load_settings", lambda path=None: s)
    monkeypatch.setattr("bot.feishu_client.FeishuClient", FakeClient)
    args = SimpleNamespace(action="test", settings=str(tmp_path / "settings.yaml"), write_probe=True)
    rc = runner.cmd_bitable(args)
    out = capsys.readouterr().out
    fake = made[-1]
    assert rc == 0 and fake.upserts and fake.deletes == [["rid9"]], f"write-probe 写完立即自删 out={out!r}"
    assert "已自删" in out
