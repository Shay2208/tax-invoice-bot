"""W-BIT2：台账 v2 映射 + 采集补齐（2026-12-04）。

基线 docs/台账管道方案-20261203.md 33 列映射表；Chief 已在真实表加好 13 列
（本任务只改代码，不写真实多维表）。全部替身/离线：conftest 已把 data/logs
隔离到 tmp，不碰浏览器、不碰 9222、不碰 listener。

验红点（修前红 → 修后绿）：
① v2 新列在 bitable_fields.json 不存在（红）
② confirmed_by/approved_by 修前不采集/不映射（红）
③ 预览截图修前无列、sync 不传 preview（红）
④ 申请时间/最后处理时间修前不写（红）
⑤ dry-run 修前进表行为——现状守门（filled 状态即 sync，本测试锁定该行为）
守门：waiting_entity→待切换主体、W-BIT1 附件幂等不红、含税口径两值按 Chief
实际表（含税/不含税；方案四值未建，偏离如实报）。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from bot import config as C
from bot.bitable_sync import STATUS_MAP, BitableSync, record_to_fields
from bot.intake_feishu import ApproveWaiter, Incoming
from bot.ledger import Ledger

ENTITY = {
    "entity_id": "x1", "name": "示例物流有限公司", "tax_id": "91440400MADEMO0001",
    "username": "u", "password_key": "k", "is_default": True, "finance_open_ids": ["ou_fin"],
}

V2_NEW_FIELDS = [
    "申请群", "确认人", "复核人", "测试单",
    "金额口径", "备注",
    "开票人", "税收分类", "发票OFD", "发票XML", "预览截图",
    "申请时间", "最后处理时间",
]


# ---- ① v2 字段模板 ----------------------------------------------------------

def test_fields_v2_has_new_columns():
    cfg = json.loads((Path(C.ROOT) / "config" / "bitable_fields.json").read_text(encoding="utf-8"))
    names = [f["name"] for f in cfg]
    missing = [n for n in V2_NEW_FIELDS if n not in names]
    assert not missing, f"v2 缺列: {missing}"
    status = next(f for f in cfg if f["name"] == "状态")
    opts = [o["name"] if isinstance(o, dict) else o for o in status["options"]]
    assert "待切换主体" in opts


# ---- ②④ 映射 ---------------------------------------------------------------

def _rec(**over) -> dict:
    base = {
        "request_id": "R-20261204-0001", "entity_id": "x1", "status": "confirmed",
        "chat_id": "oc_grp1", "source": "群聊", "applicant_open_id": "ou_applicant",
        "confirmed_by": "ou_confirmer", "approved_by": "ou_reviewer",
        "buyer": {"name": "示例商贸有限公司", "tax_id": "91110000MA01ABCD1X"},
        "invoice_type": "general", "business_type": "freight",
        "lines": [{"name": "运输服务", "qty": 1, "price": 10000, "tax_rate": 0.09,
                   "amount_with_tax": 10000}],
        "total_with_tax": 10000, "remark": "11月运费",
        "price_includes_tax": False, "price_includes_tax_source": "explicit",
        "created_at": "2026-12-04T10:00:00+08:00",
        "updated_at": "2026-12-04T10:05:00+08:00",
    }
    base.update(over)
    return base


def test_record_to_fields_v2_identity_columns():
    f = record_to_fields(_rec(), ENTITY)
    assert f["申请群"] == "oc_grp1"
    assert f["确认人"] == [{"id": "ou_confirmer"}]
    assert f["复核人"] == [{"id": "ou_reviewer"}]
    # W-BIT3 改契约：飞书日期字段要毫秒 int（1254064 实勘），不再是 ISO 字符串
    assert isinstance(f["申请时间"], int) and f["申请时间"] > 10**12
    assert isinstance(f["最后处理时间"], int) and f["最后处理时间"] > 10**12
    assert f["最后处理时间"] - f["申请时间"] == 5 * 60 * 1000   # created→updated 差 5 分钟


def test_record_to_fields_remark_prefers_remark_over_note():
    f = record_to_fields(_rec(note="财务回复 N 拒绝"), ENTITY)
    assert f["备注"] == "11月运费"
    f2 = record_to_fields(_rec(remark=None, note="复核超时：600s 未收到财务回复"), ENTITY)
    assert f2["备注"] == "复核超时：600s 未收到财务回复"


# ---- 测试标 -----------------------------------------------------------------

def test_is_test_true_for_dry_run():
    f = record_to_fields(_rec(last_dry_run=True), ENTITY)
    assert f["测试"] is True


def test_is_test_true_for_marked_remark():
    f = record_to_fields(_rec(remark="测试：验证新模板", last_dry_run=False), ENTITY)
    assert f["测试"] is True


def test_is_test_false_for_formal():
    f = record_to_fields(_rec(last_dry_run=False), ENTITY)
    assert f["测试"] is False


# ---- 含税口径（Chief 实际表两值；未注明按 D-3 默认不含税） --------------------

def test_tax_basis_explicit():
    assert record_to_fields(_rec(), ENTITY)["含税口径"] == "不含税"
    assert record_to_fields(_rec(price_includes_tax=True), ENTITY)["含税口径"] == "含税"


def test_tax_basis_unnoted_defaults_ex_tax():
    rec = _rec()
    rec.pop("price_includes_tax_source")
    rec.pop("price_includes_tax")
    assert record_to_fields(rec, ENTITY)["含税口径"] == "不含税"   # D-3 默认


# ---- 守门 -------------------------------------------------------------------

def test_waiting_entity_maps_to_pending_switch():
    assert STATUS_MAP["waiting_entity"] == "待切换主体"


def test_formal_columns_not_written_when_empty():
    """开票人/税收分类/OFD/XML 占位列不写值（等真开第一张固化）。"""
    f = record_to_fields(_rec(), ENTITY)
    for k in ("开票人", "税收分类", "发票OFD", "发票XML"):
        assert k not in f


# ---- ② approved_by 采集（ApproveWaiter.feed 记 open_id） ----------------------

def _msg(open_id="ou_reviewer", text="Y") -> Incoming:
    return Incoming(message_id="m1", chat_id="oc_grp1", chat_type="p2p",
                    text=text, open_id=open_id)


def test_approve_waiter_records_yes_open_id():
    w = ApproveWaiter("oc_grp1", "Y", 600, allowed_open_ids=["ou_reviewer"])
    assert w.feed(_msg(text="Y")) is True
    assert w.value == "yes"
    assert w.approved_by == "ou_reviewer"


def test_approve_waiter_records_no_open_id():
    w = ApproveWaiter("oc_grp1", "Y", 600, allowed_open_ids=["ou_reviewer"])
    assert w.feed(_msg(text="N")) is True
    assert w.value == "no"
    assert w.approved_by == "ou_reviewer"


def test_approve_waiter_timeout_keeps_none():
    w = ApproveWaiter("oc_grp1", "Y", 600, allowed_open_ids=["ou_reviewer"])
    assert w.approved_by is None   # feed 未命中 → 没有复核人


# ---- ③ 预览截图 / 附件列 ------------------------------------------------------

class _FakeLedger:
    def __init__(self):
        self.recs = {}

    def get(self, rid):
        return self.recs.get(rid)

    def update(self, rid, **kw):
        self.recs.setdefault(rid, {}).update(kw)
        return self.recs[rid]


class _FakeClient:
    def __init__(self):
        self.uploads = []
        self.fields = None

    def bitable_find_record(self, rid):
        return None

    def bitable_fields(self):
        return None

    def post_multipart(self, path, data, files):
        self.uploads.append(data)
        return {"file_token": f"tok-{len(self.uploads)}"}

    def bitable_upsert(self, fields, rid=None):
        self.fields = fields
        return "rec1"


def _sync(tmp_path, rec):
    from bot import config as CC
    s = CC._deep_merge(CC.DEFAULTS, {
        "entities": [ENTITY], "feishu": {"allowed_users": ["ou_fin"]},
        "bitable": {"enabled": True, "app_token": "appT", "table_id": "tblT"},
    })
    s["paths"]["data_dir"] = str(tmp_path / "data")
    led = _FakeLedger()
    led.update(rec["request_id"])
    client = _FakeClient()
    bs = BitableSync(client, led, s)
    return bs, client, led


def test_sync_uploads_preview_attachment(tmp_path):
    prev = tmp_path / "preview.png"
    prev.write_bytes(b"\x89PNG fake")
    rec = _rec(preview_screenshot=str(prev))
    bs, client, led = _sync(tmp_path, rec)
    assert bs.sync(rec, preview=str(prev)) == "rec1"
    assert client.fields.get("预览截图") == [{"file_token": "tok-1"}]
    img_uploads = [u for u in client.uploads if u["parent_type"] == "bitable_image"]
    assert img_uploads, "PNG（预览截图）必须走 bitable_image"
    att = led.recs[rec["request_id"]]["attachments"]
    kinds = {a["kind"] for a in att}
    assert "预览截图" in kinds


def test_sync_placeholder_file_columns_absent(tmp_path):
    """发票OFD/XML 无文件时不写键（不传空附件数组）。"""
    rec = _rec()
    bs, client, led = _sync(tmp_path, rec)
    bs.sync(rec)
    assert "发票OFD" not in client.fields and "发票XML" not in client.fields
    assert "发票PDF" not in client.fields   # 无 pdf 路径参数 → 不写


# ---- ⑤ dry-run 进表守门（现状锁定） -----------------------------------------

def test_listener_syncs_dry_run_record(tmp_path, monkeypatch):
    from bot.listener import InvoiceBot
    from tests.test_w3_offline_notify import FakeClient  # 现成替身

    s = C._deep_merge(C.DEFAULTS, {
        "entities": [ENTITY], "feishu": {"allowed_chats": ["oc_grp"], "approvers": ["ou_fin"],
                                          "allowed_users": ["ou_fin"]},
        "bitable": {"enabled": True, "app_token": "appT", "table_id": "tblT"},
    })
    s["paths"]["data_dir"] = str(tmp_path / "data")
    led = Ledger(tmp_path / "ledger.jsonl")
    led.create(_rec(request_id="R-1", status="confirmed"))
    bot = InvoiceBot(s, ledger=led, client=FakeClient(fail_open_ids=False), dry_run=True)
    calls = []
    class _Spy:
        def sync(self, rec, **kw):
            calls.append((rec.get("status"), rec.get("last_dry_run")))
            return "rec1"
    bot.bitable = _Spy()
    monkeypatch.setattr("bot.listener.run_blue_invoice",
                        lambda *a, **k: SimpleNamespace(status="filled"))
    led.update("R-1", status="filled", last_dry_run=True)
    bot._run_one("R-1")
    assert ("filled", True) in calls, "dry-run（filled）必须进表（守门：现状行为）"
    # 打标在 sync 内由 record_to_fields 派生，这里锁定调用发生即可
