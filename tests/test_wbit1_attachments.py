"""W-BIT1 回归：多维表附件同步三缺陷（台账管道方案-20261203 附件段 ①②③）。

修前（HEAD c20929f）：① PNG 也走 bitable_file 上传（图片列不认文件类型 token 的风险）；
② 每次 sync 都重传并覆盖（哪怕文件没变）；③ ledger 只记第一个 kind 的 token，第二个
kind 的 token 丢失。修复：① kind→parent_type 映射（截图=bitable_image）；② sha1 幂等
（一致且已记 token → 复用不重传）；③ 每 kind 一条 {kind, token, sha1, uploaded_at}，
旧「只记首 token」结构视为缺失、重传一次并升级。

守门：W1 单选/清格/字段缓存用例不改不红；bitable test 命令不受影响；绝不真调飞书接口。
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from bot.bitable_sync import BitableSync
from bot.ledger import Ledger


class _FakeClient:
    """只记录 upload_all 调用；不发任何真实请求。"""

    def __init__(self):
        self.uploads: list = []   # (parent_type, file_name)
        self._n = 0

    def post_multipart(self, path, data, files):
        self._n += 1
        self.uploads.append((data["parent_type"], files["file"][0]))
        return {"file_token": f"tok{self._n}"}

    def bitable_find_record(self, rid):
        return None

    def bitable_upsert(self, fields, record_id=None):
        return record_id or "rec_x"

    def bitable_fields(self):
        return None


def _bs(tmp_path):
    s = {"bitable": {"enabled": True, "app_token": "app1"}}
    led = Ledger(tmp_path / "ledger.jsonl")
    client = _FakeClient()
    bs = BitableSync(client, led, s, enabled=True)
    return bs, led, client


def _rec(rid="INV-1"):
    return {"request_id": rid, "status": "filled",
            "buyer": {"name": "B", "tax_id": "T"}, "lines": [],
            "total_ex_tax": 1.0, "total_tax": 0.06, "total_with_tax": 1.06}


def _file(tmp_path, name, content=b"png-bytes"):
    p = tmp_path / name
    p.write_bytes(content)
    return str(p)


# ---- ① PNG 走图片类型 ----------------------------------------------------------

def test_png_uploads_as_bitable_image(tmp_path):
    bs, led, client = _bs(tmp_path)
    rec = _rec()
    led.create(dict(rec))
    png = _file(tmp_path, "shot.png")
    bs._attachments(rec, png, None)
    assert client.uploads and client.uploads[0][0] == "bitable_image", \
        f"截图必须走 bitable_image，实际 {client.uploads}"


def test_pdf_still_bitable_file(tmp_path):
    """守门：PDF 仍走 bitable_file。"""
    bs, led, client = _bs(tmp_path)
    rec = _rec()
    led.create(dict(rec))
    pdf = _file(tmp_path, "inv.pdf", b"%PDF")
    bs._attachments(rec, None, pdf)
    assert client.uploads[0][0] == "bitable_file"


# ---- ② sha1 幂等 ---------------------------------------------------------------

def test_same_sha1_skips_reupload(tmp_path):
    """② 同文件二次 sync 不再上传（修前每次都重传）。"""
    bs, led, client = _bs(tmp_path)
    rec = _rec()
    led.create(dict(rec))
    png = _file(tmp_path, "shot.png")
    bs._attachments(rec, png, None)
    n_first = len(client.uploads)
    assert n_first == 1
    # 第二次 sync（记录已带 attachments，文件未变）
    rec2 = led.get(rec["request_id"])
    bs._attachments(rec2, png, None)
    assert len(client.uploads) == n_first, \
        f"同 sha1 不得重传，实际 {client.uploads}"


def test_changed_file_reuploads_and_upgrades_record(tmp_path):
    """文件变了 → 重传并覆盖该 kind 记录（不丢另一 kind）。"""
    bs, led, client = _bs(tmp_path)
    rec = _rec()
    led.create(dict(rec))
    png = _file(tmp_path, "shot.png", b"v1")
    pdf = _file(tmp_path, "inv.pdf", b"%PDF")
    bs._attachments(rec, png, pdf)
    rec2 = led.get(rec["request_id"])
    (tmp_path / "shot.png").write_bytes(b"v2")   # 截图重拍
    bs._attachments(rec2, str(tmp_path / "shot.png"), pdf)
    att = led.get(rec["request_id"])["attachments"]
    by_kind = {a["kind"]: a for a in att}
    assert by_kind["票面截图"]["sha1"] != by_kind["发票PDF"]["sha1"]
    assert len(client.uploads) == 3   # png+pdf 首轮 2 次 + png 变更 1 次


# ---- ③ 多 kind 全记 ------------------------------------------------------------

def test_all_kinds_recorded(tmp_path):
    """③ 两个 kind 的 token 都进 ledger（修前只记第一个）。"""
    bs, led, client = _bs(tmp_path)
    rec = _rec()
    led.create(dict(rec))
    png = _file(tmp_path, "shot.png")
    pdf = _file(tmp_path, "inv.pdf", b"%PDF")
    bs._attachments(rec, png, pdf)
    att = led.get(rec["request_id"])["attachments"]
    kinds = {a["kind"] for a in att}
    assert kinds == {"票面截图", "发票PDF"}, f"必须两个 kind 都记，实际 {kinds}"
    for a in att:
        assert a["file_token"] and a["sha1"] and a["uploaded_at"], f"新结构字段齐全: {a}"


# ---- 守门：旧结构兼容（升级重传）-----------------------------------------------

def test_legacy_attachment_record_upgrades(tmp_path):
    """旧「只记首 token」结构（无 sha1）→ 视为缺失，重传一次并升级为新结构。"""
    bs, led, client = _bs(tmp_path)
    rec = _rec()
    rid = rec["request_id"]
    led.create(dict(rec))
    led.update(rid, attachments=[{"kind": "票面截图", "name": "票面截图",
                                  "file_token": "tok_legacy"}])
    png = _file(tmp_path, "shot.png")
    bs._attachments(led.get(rid), png, None)
    att = led.get(rid)["attachments"]
    a = next(a for a in att if a["kind"] == "票面截图")
    assert a.get("sha1"), "旧结构应升级为带 sha1 的新结构"
    assert len(client.uploads) == 1   # 无 sha1 → 重传一次（升级语义）
