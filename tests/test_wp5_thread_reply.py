"""WP5 话题回复：Reply.in_thread 必须透传到 FeishuClient.reply_text。

对应评审 §2②：
  feishu.reply_in_thread（config.py:25）此前**全项目无人读取**，
  Incoming.root_id/thread_id 只存进台账不用，Reply 无话题字段，
  feishu_client.reply_text 不带 reply_in_thread → 话题回复 = 纯占位。

纯逻辑：monkeypatch 飞书客户端，不联网。
"""
from __future__ import annotations

import pytest

from bot import config as C
from bot.intake_feishu import FeishuDispatcher, Incoming, Intake, Reply
from bot.ledger import Ledger

ENTITY = {
    "entity_id": "x1", "name": "示例物流有限公司", "tax_id": "91440400MADEMO0001",
    "username": "u", "password_key": "k", "is_default": True, "finance_open_ids": ["ou_fin"],
    "items": ["运输服务"], "freight_items": ["运输服务"],
}

REQ = ("@_user_1 开票\n主体：示例物流\n购买方：西安示例科技有限公司\n"
       "税号：91610131MADEMO002\n明细：运输服务|1|10000|9%")


def _settings(reply_in_thread=True) -> dict:
    return C._deep_merge(C.DEFAULTS, {
        "entities": [dict(ENTITY)],
        "feishu": {"allowed_users": ["ou_fin"], "reply_in_thread": reply_in_thread},
        "bitable": {"enabled": False},
    })


class _Client:
    """记录 reply_text 的调用参数（含 reply_in_thread）。"""

    def __init__(self):
        self.calls: list = []

    def reply_text(self, message_id, text, reply_in_thread=False):
        self.calls.append((message_id, reply_in_thread))
        return "mid"

    def send_text(self, *a, **k):
        self.calls.append(("send_text", a, k))

    def send_image(self, *a, **k): pass
    def send_file(self, *a, **k): pass
    def upload_image(self, path): return "img"
    def upload_file(self, path, file_type="pdf"): return "file"
    def bitable_upsert(self, *a, **k): raise AssertionError("bitable disabled")


def _group(text, sender="ou_app"):
    return Incoming("m1", "oc_chat", "group", text, sender,
                    [("@_user_1", "ou_bot", "税务开票机器人")])


# ---------------------------------------------------------------------------
# 1. Dispatcher 透传
# ---------------------------------------------------------------------------
def test_dispatcher_passes_in_thread_true():
    c = _Client()
    FeishuDispatcher(c).send(Reply("oc_chat", "hi", reply_to="m1", in_thread=True))
    assert c.calls == [("m1", True)], f"in_thread=True 未透传：{c.calls}"


def test_dispatcher_passes_in_thread_false():
    c = _Client()
    FeishuDispatcher(c).send(Reply("oc_chat", "hi", reply_to="m1", in_thread=False))
    assert c.calls == [("m1", False)], f"in_thread=False 未透传：{c.calls}"


def test_dispatcher_tolerates_legacy_client_without_kwarg():
    """不支持 reply_in_thread 参数的客户端不应因透传而发送失败。"""
    class Old:
        def __init__(self): self.got = []
        def reply_text(self, message_id, text): self.got.append(message_id)

    o = Old()
    FeishuDispatcher(o).send(Reply("oc_chat", "hi", reply_to="m1", in_thread=True))
    assert o.got == ["m1"], "旧客户端兼容分支失效"


# ---------------------------------------------------------------------------
# 2. Intake 按配置真正设置 in_thread（配置项生效）
# ---------------------------------------------------------------------------
def test_intake_sets_in_thread_for_group_replies(tmp_path):
    led = Ledger(tmp_path / "l.jsonl")
    intake = Intake(_settings(reply_in_thread=True), led, _Client(), seen=None)
    replies = intake.handle(_group(REQ))
    assert replies, "申请应被受理"
    assert replies[0].in_thread is True, "群内回复应标记走话题"


def test_intake_respects_reply_in_thread_false(tmp_path):
    led = Ledger(tmp_path / "l.jsonl")
    intake = Intake(_settings(reply_in_thread=False), led, _Client(), seen=None)
    replies = intake.handle(_group(REQ))
    assert replies[0].in_thread is False, "配置 false 时不应走话题"


def test_intake_private_chat_never_threads(tmp_path):
    """私聊没有话题概念，in_thread 必须为 False。"""
    led = Ledger(tmp_path / "l.jsonl")
    intake = Intake(_settings(reply_in_thread=True), led, _Client(), seen=None)
    msg = Incoming("m1", "oc_p2p", "p2p",
                   REQ.replace("@_user_1 ", ""), "ou_fin")
    replies = intake.handle(msg)
    if replies:
        assert replies[0].in_thread is False, "私聊不应标记话题回复"


# ---------------------------------------------------------------------------
# 3. 端到端：群 @ → 卡片 → dispatcher → reply_text(reply_in_thread=True)
# ---------------------------------------------------------------------------
def test_end_to_end_group_card_lands_in_thread(tmp_path):
    c = _Client()
    led = Ledger(tmp_path / "l.jsonl")
    intake = Intake(_settings(reply_in_thread=True), led, c, seen=None)
    for r in intake.handle(_group(REQ)):
        FeishuDispatcher(c).send(r)
    assert ("m1", True) in c.calls, f"确认卡片没有落在话题里：{c.calls}"


# ---------------------------------------------------------------------------
# 4. feishu_client.reply_text 的 payload 结构
# ---------------------------------------------------------------------------
def test_feishu_client_reply_text_payload():
    """reply_in_thread=True 时请求体必须带 reply_in_thread: true。"""
    from bot.feishu_client import FeishuClient

    captured = {}

    class FakeClient(FeishuClient):
        def __init__(self): pass
        def post(self, path, body):
            captured["path"] = path
            captured["body"] = body
            return {"message_id": "mid"}

    fc = FakeClient()
    fc.reply_text("m1", "hi", reply_in_thread=True)
    assert captured["path"] == "/im/v1/messages/m1/reply"
    assert captured["body"].get("reply_in_thread") is True, captured["body"]

    captured.clear()
    fc.reply_text("m1", "hi")
    assert "reply_in_thread" not in captured["body"], "默认不应带话题参数"
