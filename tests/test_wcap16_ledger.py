# -*- coding: utf-8 -*-
"""W-CAP16：开票台账收尾——① issued_at/delivered_at 补录、② XML→开票人/税收分类、
③ 交付方式中文化（只动展示层）、④ bitable-check 只读核对、⑤ rederive 回填。
纯替身：fake client 零真实多维表写，XML 落 tmp；不碰 9222。"""
from __future__ import annotations

import io
import json
import zipfile
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace

import pytest

import runner
from runner import (bitable_check_one, cmd_bitable_check, cmd_bitable_rederive,
                    cmd_resolve)
from bot.bitable_sync import delivery_method_text, record_to_fields
from bot.invoice_xml import parse_invoice_xml
from bot.ledger import Ledger

ENTITY = {"entity_id": "x1", "name": "示例物流有限公司", "tax_id": "91440400MADEMO0001",
          "username": "u", "password_key": "k", "is_default": True, "finance_open_ids": ["ou_f"]}
INV = "26442000000000001234"

_XML = """<?xml version="1.0" encoding="utf-8"?>
<Invoice><Drawer>张敏</Drawer><RequestTime>2026-12-04 18:32:29</RequestTime>
<Items><Line><InventoryName>*生产生活服务*国际货物运输代理服务</InventoryName>
<TaxClassificationCode>3040802010200000000</TaxClassificationCode></Line>
<Line><InventoryName>*运输服务*公路货运</InventoryName>
<TaxClassificationCode>3010101010000000000</TaxClassificationCode></Line></Items></Invoice>"""


def _zip_xml(path: Path):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(f"{INV}.xml", _XML)
    path.write_bytes(buf.getvalue())


def _settings(tmp_path) -> dict:
    from bot import config as C
    s = C._deep_merge(C.DEFAULTS, {
        "entities": [dict(ENTITY)],
        "feishu": {"allowed_users": ["ou_f"]},
        "bitable": {"enabled": False},
        "paths": {"data_dir": str(tmp_path / "data"), "logs_dir": str(tmp_path / "logs")},
    })
    return s


def _mk(tmp_path, status="needs_manual_check", name="ledger.jsonl"):
    led = Ledger(tmp_path / name)
    rid = "INV-20261204-0001"
    led.create({"request_id": rid, "entity_id": "x1", "status": status,
                "buyer": {"name": "大疆", "tax_id": "91"}, "lines": [], "source": "feishu",
                "chat_id": "oc_x", "created_at": "2026-12-04T18:00:00",
                "updated_at": "2026-12-04T18:00:00"})
    return led, rid


def _args(**kw):
    base = {"request_id": None, "issued": None, "issued_at": None, "cancelled": False,
            "failed": False, "note": None, "settings": None, "all": False,
            "id": None, "dry_run": False, "action": "check"}
    base.update(kw)
    return Namespace(**base)


def _patch_sync(monkeypatch):
    from bot import feishu_client as FC
    monkeypatch.setattr(FC.FeishuClient, "__init__", lambda self, *a, **k: None)


# ---------------------------------------------------------------------------
# ② parse_invoice_xml
# ---------------------------------------------------------------------------
def test_16b_zip_and_raw_xml(tmp_path):
    z = tmp_path / f"{INV}.xml"
    _zip_xml(z)
    d = parse_invoice_xml(z)
    assert d["drawer"] == "张敏" and d["request_time"] == "2026-12-04 18:32:29"
    assert d["items"][0]["short"] == "生产生活服务"
    assert d["items"][0]["code"] == "3040802010200000000"
    raw = tmp_path / "raw.xml"
    raw.write_text(_XML, encoding="utf-8")
    d2 = parse_invoice_xml(raw)
    assert d2 and d2["drawer"] == "张敏"


def test_16b2_missing_asterisk_and_bad_file(tmp_path):
    p = tmp_path / "noasterisk.xml"
    p.write_text("<Invoice><Drawer>宋</Drawer><Items><Line>"
                 "<InventoryName>国际货运</InventoryName>"
                 "<TaxClassificationCode>304</TaxClassificationCode></Line></Items></Invoice>",
                 encoding="utf-8")
    d = parse_invoice_xml(p)
    assert d["items"][0]["short"] == "" and d["items"][0]["name"] == "国际货运"
    assert parse_invoice_xml(tmp_path / "nope.xml") is None
    bad = tmp_path / "bad.xml"
    bad.write_bytes(b"PK\x03\x04garbage-not-zip")
    assert parse_invoice_xml(bad) is None


# ---------------------------------------------------------------------------
# ① resolve/deliver 时间
# ---------------------------------------------------------------------------
def test_16a_resolve_issued_at_defaults_now(tmp_path, monkeypatch):
    led, rid = _mk(tmp_path)
    runner._ledger_and_settings = lambda a: (_settings(tmp_path), led)
    _patch_sync(monkeypatch)
    assert runner.cmd_resolve(_args(request_id=rid, issued=INV)) == 0
    rec = led.get(rid)
    assert rec.get("issued_at"), "① resolve 后 issued_at 必须非空"
    assert rec.get("invoice_no") == INV


def test_16a2_resolve_issued_at_explicit_and_invalid(tmp_path, monkeypatch):
    led, rid = _mk(tmp_path)
    runner._ledger_and_settings = lambda a: (_settings(tmp_path), led)
    _patch_sync(monkeypatch)
    assert runner.cmd_resolve(_args(request_id=rid, issued=INV,
                                    issued_at="2026-12-04T18:32:29")) == 0
    assert led.get(rid)["issued_at"] == "2026-12-04T18:32:29"
    led2, rid2 = _mk(tmp_path, name="ledger2.jsonl")
    runner._ledger_and_settings = lambda a: (_settings(tmp_path), led2)
    rc = runner.cmd_resolve(_args(request_id=rid2, issued=INV, issued_at="not-a-date"))
    assert rc == 2 and led2.get(rid2)["status"] != "issued", "非法 ISO 必须 rc=2 且不写台账"


# ---------------------------------------------------------------------------
# ③ 交付方式中文化（展示层）
# ---------------------------------------------------------------------------
def test_16c_delivery_method_text():
    assert delivery_method_text({"delivery_method": "pdf_download"}) == "飞书附件（PDF）"
    assert delivery_method_text({"delivery_method": "email"}) == "税局邮箱代发"
    assert delivery_method_text({"delivery_method": "税局邮箱代发+发票文件下载"}) == \
        "税局邮箱代发 + 飞书附件（PDF）"
    assert delivery_method_text({"delivery_method": "pdf_download+email"}) == \
        "飞书附件（PDF） + 税局邮箱代发"
    assert delivery_method_text({"delivery_method": "自定义渠道"}) == "自定义渠道"
    assert delivery_method_text({}) == ""


def test_16c2_ledger_keeps_code_value(tmp_path, monkeypatch):
    """ledger 原样存代码值，只映射展示层（单一事实来源不被破坏）。"""
    led, rid = _mk(tmp_path, status="filled")
    led.transition(rid, "issued", invoice_no=INV, issued_at="2026-12-04T18:32:29")
    led.transition(rid, "delivered", delivery_method="pdf_download")
    assert led.get(rid)["delivery_method"] == "pdf_download"
    fields = record_to_fields(led.get(rid), ENTITY)
    assert fields["交付方式"] == "飞书附件（PDF）"


# ---------------------------------------------------------------------------
# ② 多维表两列：有值写、无值不写键
# ---------------------------------------------------------------------------
def test_16b3_drawer_fields_in_sync(tmp_path):
    led, rid = _mk(tmp_path, status="filled")
    led.transition(rid, "issued", invoice_no=INV, issued_at="2026-12-04T18:32:29",
                   drawer="张敏",
                   tax_categories="生产生活服务（3040802010200000000）")
    fields = record_to_fields(led.get(rid), ENTITY)
    assert fields["开票人"] == "张敏"
    assert fields["税收分类"] == "生产生活服务（3040802010200000000）"
    led2, rid2 = _mk(tmp_path, status="filled", name="ledger-b.jsonl")
    led2.transition(rid2, "issued", invoice_no=INV)
    fields2 = record_to_fields(led2.get(rid2), ENTITY)
    assert "开票人" not in fields2 and "税收分类" not in fields2, "来源缺失不得写空串清列"


# ---------------------------------------------------------------------------
# ④ bitable-check 只读
# ---------------------------------------------------------------------------
class _FakeClient:
    """只读替身：记调用、按字段名回错值/空值；断言零写调用。"""

    def __init__(self, table):
        self.table = table
        self.calls = []

    def bitable_find_record(self, request_id):
        self.calls.append(("find", request_id))
        return "rec1"

    def bitable_get_record(self, request_id, record_id=None):
        self.calls.append(("get", request_id))
        return {"record_id": "rec1", "fields": dict(self.table)}


def test_16d_check_lists_empty_and_mismatch(tmp_path, monkeypatch):
    led, rid = _mk(tmp_path, status="filled")
    led.transition(rid, "issued", invoice_no=INV, issued_at="2026-12-04T18:32:29",
                   drawer="张敏",
                   tax_categories="生产生活服务（3040802010200000000）")
    rec = led.get(rid)
    s = _settings(tmp_path)
    table = {k: v for k, v in record_to_fields(rec, ENTITY).items()
             if v not in (None, "", [])}
    table["主体"] = "别的公司"                              # 不一致
    table["发票号码"] = None                              # 空
    client = _FakeClient(table)
    n, lines = bitable_check_one(led, client, s, rec)
    assert n >= 2
    joined = "\n".join(lines)
    assert "主体" in joined and "发票号码" in joined, "空字段和不一致都要带字段名列出"
    assert not any(op in (c[0] for c in client.calls) for op in ("put", "post_write")), \
        "④ 只读：不允许写调用"


def test_16d3_check_tolerances(tmp_path):
    """Chief 真跑 3 处误报的口径钉点：数值等值比、毫秒差 ±2s 不报、
    备注内容不同不报（只报表空）。"""
    led, rid = _mk(tmp_path, status="filled")
    led.transition(rid, "issued", invoice_no=INV, issued_at="2026-12-04T18:32:29",
                   note="首次 note")
    rec = led.get(rid)
    s = _settings(tmp_path)
    full = {k: v for k, v in record_to_fields(rec, ENTITY).items()
            if v not in (None, "", [])}
    # ① 数字 0.0 vs 0；② 时间戳差 900ms；③ 备注 ledger 追加新值、表存旧值
    tweaked = dict(full)
    for k, v in list(tweaked.items()):
        if k in ("税额", "不含税金额") and isinstance(v, (int, float)):
            tweaked[k] = float(v)
    for k, v in list(tweaked.items()):
        if k in ("申请时间", "最后处理时间", "开票时间") and isinstance(v, int) and v > 10**12:
            tweaked[k] = v + 900
    if "备注" in tweaked:
        tweaked["备注"] = str(tweaked["备注"]) + "（Chief 12-07 追加）"
    client = _FakeClient(tweaked)
    n, lines = bitable_check_one(led, client, s, rec)
    assert n == 0, "\n".join(lines)
    # 反例：时间戳差 5s 仍要报
    tweaked2 = dict(full)
    for k, v in list(tweaked2.items()):
        if k == "最后处理时间":
            tweaked2[k] = v + 5000
    n2, _ = bitable_check_one(led, _FakeClient(tweaked2), s, rec)
    assert n2 >= 1, "时间戳差 5s 必须报"


def test_16d4_check_note_empty_only(tmp_path):
    """备注列：表空 → 报空字段；内容不同 → 不报（过程记录非对账字段）。"""
    led, rid = _mk(tmp_path, status="filled")
    led.transition(rid, "issued", invoice_no=INV, note="首次 note")
    rec = led.get(rid)
    s = _settings(tmp_path)
    full = {k: v for k, v in record_to_fields(rec, ENTITY).items()
            if v not in (None, "", [])}
    tweaked = dict(full, **{"备注": str(full["备注"]) + "（追加）"})
    n1, _ = bitable_check_one(led, _FakeClient(tweaked), s, rec)
    assert n1 == 0, "备注内容不同不报"
    missing = dict(full, **{"备注": None})
    n2, lines2 = bitable_check_one(led, _FakeClient(missing), s, rec)
    assert n2 >= 1 and any("备注" in ln for ln in lines2), "表空本地非空要报"


def test_16d5_check_numeric_and_multiseg_text(tmp_path):
    """税额 0.0 vs 0 一致；多段文本（带链接）按 text 拼接不误报。"""
    led, rid = _mk(tmp_path, status="filled")
    led.transition(rid, "issued", invoice_no=INV,
                   total_ex_tax=4093.81, total_tax=0.0, total_with_tax=4093.81)
    rec = led.get(rid)
    s = _settings(tmp_path)
    full = {k: v for k, v in record_to_fields(rec, ENTITY).items()
            if v not in (None, "", [])}
    tweaked = dict(full)
    for k, v in list(tweaked.items()):
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            tweaked[k] = float(v)          # 0.0 vs 0、4093.81 vs "4093.81" 形态
    client = _FakeClient(tweaked)
    n, _ = bitable_check_one(led, client, s, rec)
    assert n == 0
    seg = [{"type": "text", "text": "详情见"}, {"type": "url", "text": "链接占位",
            "link": "https://x"}, {"type": "text", "text": "结尾"}]
    n2, _ = bitable_check_one(led, _FakeClient(dict(tweaked, 备注=seg)), s, rec)
    assert n2 == 0, "多段文本按 text 拼接比对"


def test_16d6_check_attachment_empty(tmp_path):
    """台账 files 落了盘、表附件列为空 → 报（架构师复审小项）。"""
    led, rid = _mk(tmp_path, status="filled")
    led.transition(rid, "issued", invoice_no=INV, issued_at="2026-12-04T18:32:29")
    led.transition(rid, "delivered", delivery_method="pdf_download",
                   files={"pdf": str(tmp_path / "issued" / "x.pdf")})
    rec = led.get(rid)
    s = _settings(tmp_path)
    full = {k: v for k, v in record_to_fields(rec, ENTITY).items()
            if v not in (None, "", [])}
    n, lines = bitable_check_one(led, _FakeClient(dict(full)), s, rec)
    assert n >= 1 and any("附件列为空" in ln and "发票PDF" in ln for ln in lines)


def test_16d7_get_record_prefers_record_id(tmp_path, monkeypatch):
    """有 bitable_record_id 优先 GET /records/{id}，search 兜底。"""
    from bot.feishu_client import FeishuClient
    calls = []

    class _Stub(FeishuClient):
        def __init__(self, *a, **k):
            self.bitable = {"app_token": "a", "table_id": "t"}

        def get(self, path, *a, **k):
            calls.append(("get", path))
            if "/records/" in path and "rec_direct" in path:
                return {"record": {"record_id": "rec_direct", "fields": {"申请单号": "R1"}}}
            return {}   # rec_gone → 空记录（取不到）

        def post(self, path, *a, **k):
            calls.append(("post", path))
            return {"items": [{"record_id": "rec_search", "fields": {}}]}
    s = _settings(tmp_path)
    c = _Stub(s)
    r1 = c.bitable_get_record("R1", record_id="rec_direct")
    assert r1["record_id"] == "rec_direct" and calls[-1][0] == "get"
    r2 = c.bitable_get_record("R1")            # 无 record_id → search
    assert r2["record_id"] == "rec_search"
    r3 = c.bitable_get_record("R1", record_id="rec_gone")   # GET 失败退回 search
    assert r3["record_id"] == "rec_search"


# ---------------------------------------------------------------------------
# 复审 r16b：附件核对与同步口径对齐（补传 OFD/XML，方案 A）
# ---------------------------------------------------------------------------
class _AttachSync:
    """BitableSync 替身：只跑 _attachments，记录 upload 调用。"""

    def __init__(self, rec, tmp_path, pre_attachments=None):
        from bot.bitable_sync import BitableSync
        self.calls = []
        self.bt = {"app_token": "a"}
        self.rec = rec
        self._bs = BitableSync.__new__(BitableSync)
        self._bs.bt = self.bt
        self._bs.ledger = _LedgerStub()
        if pre_attachments:
            self._bs.ledger.rec_attachments = pre_attachments
        self._bs._PARENT_TYPE_BY_KIND = {"票面截图": "bitable_image", "预览截图": "bitable_image"}
        self._bs.c = SimpleNamespace(post_multipart=lambda *a, **k: self._mp(*a, **k))
        self._tokens = {"sha_default": "tok"}

    def _mp(self, *a, **k):
        self.calls.append(k.get("data", {}).get("file_name"))
        return {"file_token": f"tok{len(self.calls)}"}

    def run(self, **kw):
        return self._bs._attachments(self.rec, **kw)


class _LedgerStub:
    rec_attachments = None

    def get(self, rid):
        return {"attachments": self.rec_attachments or []}

    def update(self, rid, attachments):
        self.rec_attachments = attachments


def test_16d8_sync_uploads_ofd_xml_from_files(tmp_path):
    """台账 files 有 ofd/xml → 同步 out 里有「发票OFD」「发票XML」两个 token（含 PDF 回退）。"""
    d = tmp_path / "issued"
    d.mkdir()
    pdf = d / "a.pdf"; pdf.write_bytes(b"pdf")
    ofd = d / "a.ofd"; ofd.write_bytes(b"ofd")
    xml = d / "a.xml"; xml.write_bytes(b"xml")
    rec = {"request_id": "INV-1", "files": {"pdf": str(pdf), "ofd": str(ofd), "xml": str(xml)}}
    syn = _AttachSync(rec, tmp_path)
    out = syn.run(screenshot=None, pdf=None, preview=None)
    assert "发票PDF" in out and "发票OFD" in out and "发票XML" in out, out.keys()
    assert syn.calls == ["a.pdf", "a.ofd", "a.xml"], syn.calls


def test_16d9_sync_sha1_reuse_no_reupload(tmp_path):
    """已传过同 sha1 → 复用 token，不再调上传。"""
    import hashlib
    d = tmp_path / "issued"; d.mkdir()
    pdf = d / "a.pdf"; pdf.write_bytes(b"pdf")
    sha = hashlib.sha1(b"pdf").hexdigest()
    rec = {"request_id": "INV-1", "files": {"pdf": str(pdf)},
           "attachments": [{"kind": "发票PDF", "name": "发票PDF",
                            "file_token": "tok_old", "sha1": sha}]}
    syn = _AttachSync(rec, tmp_path, pre_attachments=rec["attachments"])
    out = syn.run(screenshot=None, pdf=None, preview=None)
    assert out["发票PDF"] == [{"file_token": "tok_old"}]
    assert syn.calls == [], "同 sha1 不得重传"


def test_16da_check_zero_problem_when_attachments_synced(tmp_path):
    """check 回归：三附件列都传过 → 不再报附件列（全对上 rc 口径 0 问题）。"""
    led, rid = _mk(tmp_path, status="filled")
    led.transition(rid, "issued", invoice_no=INV, issued_at="2026-12-04T18:32:29")
    led.transition(rid, "delivered", delivery_method="pdf_download",
                   files={"pdf": str(tmp_path / "x.pdf"), "ofd": str(tmp_path / "x.ofd"),
                          "xml": str(tmp_path / "x.xml")},
                   attachments=[{"kind": "发票PDF", "file_token": "t1", "sha1": "s1"},
                                {"kind": "发票OFD", "file_token": "t2", "sha1": "s2"},
                                {"kind": "发票XML", "file_token": "t3", "sha1": "s3"}])
    rec = led.get(rid)
    s = _settings(tmp_path)
    full = {k: v for k, v in record_to_fields(rec, ENTITY).items()
            if v not in (None, "", [])}
    table = dict(full, **{"发票PDF": [{"file_token": "t1"}],
                          "发票OFD": [{"file_token": "t2"}],
                          "发票XML": [{"file_token": "t3"}]})
    n, lines = bitable_check_one(led, _FakeClient(table), s, rec)
    assert n == 0, "\n".join(lines)


# ---------------------------------------------------------------------------
# 真表首跑必修（Chief 12-07）
# ---------------------------------------------------------------------------
def test_16db_sync_no_explicit_args_uses_files(tmp_path, monkeypatch):
    """必修 A：sync(rec) 无显式参数但 rec["files"] 有产物 → 附件分支照走，
    三列 token 都在（rederive 首跑真机暴露：旧条件把整个分支跳过了）。"""
    from bot.bitable_sync import BitableSync
    d = tmp_path / "issued"; d.mkdir()
    for ext, body in (("pdf", b"p"), ("ofd", b"o"), ("xml", b"x")):
        (d / f"a.{ext}").write_bytes(body)
    rec = {"request_id": "INV-1", "entity_id": "x1",
           "files": {"pdf": str(d / "a.pdf"), "ofd": str(d / "a.ofd"),
                     "xml": str(d / "a.xml")}}
    uploads = []

    class _C:
        def bitable_find_record(self, rid):
            return "rec1"

        def bitable_upsert(self, fields, rid=None):
            uploads.append(fields)
            return "rec1"

        def post_multipart(self, *a, **k):
            return {"file_token": f"tok{len(uploads) + 1}"}

    s = _settings(tmp_path)
    s["bitable"]["enabled"] = True
    bs = BitableSync.__new__(BitableSync)
    bs.enabled = True
    bs.c = _C()
    bs.bt = {"app_token": "a"}
    bs.ledger = _LedgerStub()
    bs.sync(rec)          # 关键：无显式参数
    fields = uploads[-1]
    assert all(k in fields for k in ("发票PDF", "发票OFD", "发票XML")), fields.keys()


def test_16db2_sync_no_files_no_attachment_keys(tmp_path):
    """无 files 的记录（开票前状态）→ upsert 不出现附件键，行为不变。"""
    from bot.bitable_sync import BitableSync
    rec = {"request_id": "INV-2", "entity_id": "x1", "status": "parsed"}
    uploads = []

    class _C:
        def bitable_find_record(self, rid):
            return "rec2"

        def bitable_upsert(self, fields, rid=None):
            uploads.append(fields)
            return "rec2"

        def post_multipart(self, *a, **k):
            return {"file_token": "tok"}

    s = _settings(tmp_path)
    s["bitable"]["enabled"] = True
    bs = BitableSync.__new__(BitableSync)
    bs.enabled = True
    bs.c = _C()
    bs.bt = {"app_token": "a"}
    bs.ledger = _LedgerStub()
    bs.sync(rec, screenshot=None, pdf=None, preview=None)
    assert uploads and not ({"发票PDF", "发票OFD", "发票XML"} & uploads[-1].keys())


def test_16db3_rederive_end_to_end_upsert_has_ofd_xml(tmp_path, monkeypatch, capsys):
    """rederive 端到端（fake client）：sync 后 upsert 字段里带 发票OFD/发票XML。"""
    from bot.bitable_sync import BitableSync
    upserts = []

    class _Sync:
        def __init__(self, *a, **k):
            pass

        def sync(self, rec2, **kw):
            ent = ENTITY
            fields = record_to_fields(rec2, ent)
            files = rec2.get("files") or {}
            for col, key in (("发票PDF", "pdf"), ("发票OFD", "ofd"), ("发票XML", "xml")):
                if files.get(key):
                    fields[col] = [{"file_token": f"tok_{key}"}]
            upserts.append(fields)
            return "rec1"
    monkeypatch.setattr("bot.bitable_sync.BitableSync", _Sync)
    import bot.feishu_client as FC
    monkeypatch.setattr(FC, "FeishuClient", lambda s_: object())  # 实参先求值，须 stub
    led, rid = _mk_issued_with_xml(tmp_path)
    s = _settings(tmp_path)
    led.update(rid, files={"pdf": "a.pdf", "ofd": "a.ofd", "xml": f"{INV}.xml"})
    monkeypatch.setattr(runner.C, "load_settings", lambda p=None: s)
    monkeypatch.setattr(runner, "Ledger", lambda p: led)
    rc = runner.cmd_bitable_rederive(_args(id=rid))
    assert rc == 0
    assert upserts and "发票OFD" in upserts[-1] and "发票XML" in upserts[-1]


def test_16dc_equal_check_numeric_strings():
    """必修 B：表回读字符串数字 → 数值比；非数字落回文本比。"""
    from runner import _equal_check
    assert _equal_check(0.0, "0")
    assert _equal_check(4093.81, "4093.81")
    assert _equal_check("4093.81", 4093.81)
    assert _equal_check("abc", "abc")
    assert not _equal_check("4093.81", "4093.82")
    assert not _equal_check(True, 1.0), "bool 不落数值比"
    # 复验退回：双字符串一律文本比（20 位票号超 double 精度，差 1 不许被 float 吞）
    assert not _equal_check("26442000000000001234", "26442000000000001235")
    assert _equal_check("26442000000000001234", "26442000000000001234")
    # 本地 int 大整数 vs 表字符串：一侧真数值 → 数值比（同值 True，钉住该行为）
    assert _equal_check(26442000000000001234, "26442000000000001234")
    # W-CAP18 顺带（架构师盲组）：时间戳 int 对数字字符串差 1000ms → 一致
    assert _equal_check(1796607472000, "1796607472900")
    assert _equal_check("1796607472000", 1796607472900)
    assert not _equal_check(1796607472000, "1796607478000"), "差 6s 必须报"


def test_16dd_check_all_mixed_and_empty(tmp_path, monkeypatch, capsys):
    """必修 C：`check --all` 对多条记录（有/无发票号混合）核对数正确不抛；
    空台账 → 零条不抛（真机暴露：Ledger.all() 返回 dict，当 list 迭代会崩）。"""
    led, rid = _mk(tmp_path, status="filled")
    led.transition(rid, "issued", invoice_no=INV, issued_at="2026-12-04T18:32:29")
    led.create({"request_id": "INV-20261207-0002", "entity_id": "x1", "status": "parsed",
                "buyer": {"name": "大疆"}, "lines": [], "chat_id": "oc", "source": "feishu",
                "created_at": "2026-12-07T09:00:00", "updated_at": "2026-12-07T09:00:00"})
    s = _settings(tmp_path)
    monkeypatch.setattr(runner.C, "load_settings", lambda p=None: s)
    monkeypatch.setattr(runner, "Ledger", lambda p: led)
    import bot.feishu_client as FC
    full = {k: v for k, v in record_to_fields(led.get(rid), ENTITY).items()
            if v not in (None, "", [])}
    monkeypatch.setattr(FC, "FeishuClient", lambda s_: _FakeClient(full))
    rc = runner.cmd_bitable_check(_args(all=True))
    out = capsys.readouterr().out
    assert rc == 0 and "核对 1 条" in out, out          # 只核有发票号/delivered 的 1 条
    empty = Ledger(tmp_path / "empty.jsonl")
    monkeypatch.setattr(runner, "Ledger", lambda p: empty)
    rc = runner.cmd_bitable_check(_args(all=True))
    out = capsys.readouterr().out
    assert rc == 0 and "核对 0 条" in out


def test_16b4_ledger_fields_edge_cases(tmp_path):
    """无简称行用名称；无编码只写简称（架构师复审：不整行丢）。"""
    from bot.invoice_xml import ledger_fields
    parsed = {"drawer": "张敏", "request_time": "2026-12-04 18:32:29", "items": [
        {"short": "运输服务", "name": "公路货运", "code": ""},
        {"short": "", "name": "仓储服务", "code": "3040"},
        {"short": "生产生活服务", "name": "国际货运", "code": "3040802010200000000"},
        {"short": "", "name": "", "code": ""},
    ]}
    fields = ledger_fields(parsed, rec={"issued_at": "2026-12-01"})   # issued_at 非空不覆盖
    assert fields["tax_categories"] == "运输服务、仓储服务（3040）、生产生活服务（3040802010200000000）"
    assert "issued_at" not in fields
    fields2 = ledger_fields(parsed, rec={"issued_at": None})
    assert fields2.get("issued_at") == "2026-12-04 18:32:29"


def test_16d2_cmd_bitable_check_rc(tmp_path, monkeypatch, capsys):
    led, rid = _mk(tmp_path, status="filled")
    led.transition(rid, "issued", invoice_no=INV, issued_at="2026-12-04T18:32:29",
                   drawer="张敏",
                   tax_categories="生产生活服务（3040802010200000000）")
    s = _settings(tmp_path)
    monkeypatch.setattr(runner.C, "load_settings", lambda p=None: s)
    monkeypatch.setattr(runner, "Ledger", lambda p: led)
    rec_full = {k: v for k, v in record_to_fields(led.get(rid), ENTITY).items()
                if v not in (None, "", [])}
    table = dict(rec_full)                                   # 全对上 → rc 0
    import bot.feishu_client as FC
    monkeypatch.setattr(FC, "FeishuClient", lambda s_: _FakeClient(table))
    rc = runner.cmd_bitable_check(_args(request_id=rid))
    assert rc == 0
    table2 = dict(rec_full, **{"开票人": "别人"})
    monkeypatch.setattr(FC, "FeishuClient", lambda s_: _FakeClient(table2))
    assert runner.cmd_bitable_check(_args(request_id=rid)) == 1, "有不一致 rc=1"


# ---------------------------------------------------------------------------
# ⑤ rederive 回填
# ---------------------------------------------------------------------------
def _mk_issued_with_xml(tmp_path):
    led, rid = _mk(tmp_path, status="filled", name="ledger-r.jsonl")
    led.transition(rid, "issued", invoice_no=INV)      # 无 drawer/tax/issued_at
    d = __import__("bot.config", fromlist=["issued_dir"]).issued_dir(_settings(tmp_path))
    d.mkdir(parents=True, exist_ok=True)
    _zip_xml(d / f"{INV}.xml")
    return led, rid


def test_16e_rederive_backfills(tmp_path, monkeypatch, capsys):
    led, rid = _mk_issued_with_xml(tmp_path)
    s = _settings(tmp_path)
    monkeypatch.setattr(runner.C, "load_settings", lambda p=None: s)
    monkeypatch.setattr(runner, "Ledger", lambda p: led)

    class _Client:
        def __init__(self, *a, **k):
            self.writes = []

        def bitable_upsert(self, *a, **k):
            self.writes.append(a)
            return "rec1"

    import bot.feishu_client as FC
    monkeypatch.setattr(FC, "FeishuClient", lambda s_: _Client())
    rc = runner.cmd_bitable_rederive(_args(id=rid, dry_run=True))
    out = capsys.readouterr().out
    assert rc == 0 and "张敏" in out and "生产生活服务（3040802010200000000）" in out
    assert led.get(rid).get("drawer") is None, "dry-run 不写"
    rc = runner.cmd_bitable_rederive(_args(id=rid))
    rec = led.get(rid)
    assert rec.get("drawer") == "张敏"
    assert rec.get("tax_categories") == \
        "生产生活服务（3040802010200000000）、运输服务（3010101010000000000）"
    assert rec.get("issued_at") == "2026-12-04 18:32:29", "issued_at 空时用 RequestTime 补"


def test_16e2_chief_real_ticket_shape(tmp_path, monkeypatch):
    """真票 INV-20261204-0002 的 ledger 形态：回填应补出 开票人 张敏、
    税收分类 生产生活服务（3040802010200000000）（⑤ 验收口径）。"""
    led, rid = _mk(tmp_path, status="issued", name="ledger-t.jsonl")
    led.transition(rid, "issued", invoice_no=INV)
    s = _settings(tmp_path)
    d = __import__("bot.config", fromlist=["issued_dir"]).issued_dir(s)
    d.mkdir(parents=True, exist_ok=True)
    _zip_xml(d / f"{INV}.xml")
    monkeypatch.setattr(runner.C, "load_settings", lambda p=None: s)
    monkeypatch.setattr(runner, "Ledger", lambda p: led)
    runner.cmd_bitable_rederive(_args(id=rid))
    rec = led.get(rid)
    assert rec.get("drawer") == "张敏"
    assert "生产生活服务（3040802010200000000）" in (rec.get("tax_categories") or "")
