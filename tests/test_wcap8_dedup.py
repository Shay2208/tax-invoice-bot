# -*- coding: utf-8 -*-
"""W-CAP8：去重标记改到处理成功后打 + 失败必有回执。纯替身，不联网不碰 9222。

背景（2026-12-04 18:10 真单）：旧代码在处理前 seen.add，处理链一旦失败，
飞书重投/用户重发同 message_id 全被静默丢弃。"""
import json
from types import SimpleNamespace as NS

from bot import config as C
from bot.intake_feishu import FeishuDispatcher, Intake, SeenStore
from bot.listener import InvoiceBot
from bot.ledger import Ledger

ENTITY = {"entity_id": "x1", "name": "示例物流有限公司", "aliases": ["示例物流"],
          "tax_id": "91440400MADEMO0001", "username": "u", "password_key": "k", "is_default": True,
          "items": ["运输服务"], "freight_items": ["运输服务"]}
SETTINGS = C._deep_merge(C.DEFAULTS, {
    "entities": [ENTITY],
    "feishu": {"allowed_users": ["ou_fin"], "user_entity_defaults": {"ou_fin": "x1"},
               "approvers": ["ou_fin"]},
    "bitable": {"enabled": False},
})

REQ = ("@_user_1 开票\n购买方：示例商贸有限公司\n税号：91110000MA01ABCD1X\n"
       "明细：运输服务|1|10000|9%\n运输工具种类：公路运输\n车牌：粤C12345\n起运地：珠海\n到达地：深圳\n货物名称：日用品")


class FakeClient:
    def __init__(self):
        self.sent = []

    def send_text(self, rid, text, receive_id_type="chat_id"):
        self.sent.append(("send", rid, text))

    def reply_text(self, mid, text, *a, **k):
        self.sent.append(("reply", mid, text))

    def send_image(self, *a, **k):
        self.sent.append(("image", a, k))


def _ev(message_id="m1", text=REQ):
    """lark P2 事件替身（parse_event 只认这些属性）。"""
    mention = NS(key="@_user_1", id=NS(open_id="ou_bot"), name="税务开票机器人")
    return NS(event=NS(message=NS(message_id=message_id, chat_id="oc_chat", chat_type="group",
                                  message_type="text", content=json.dumps({"text": text}),
                                  mentions=[mention], root_id="", thread_id=""),
                       sender=NS(sender_id=NS(open_id="ou_fin", union_id="un_fin"))))


def _bot(tmp_path):
    led = Ledger(tmp_path / "ledger.jsonl")
    client = FakeClient()
    seen = SeenStore(tmp_path / "seen.json")
    intake = Intake(SETTINGS, led, client, seen=seen, on_confirmed=lambda rid: None)
    bot = InvoiceBot.__new__(InvoiceBot)   # 只借 on_event：不建连接、不建 session
    bot.s = SETTINGS
    bot.intake = intake
    bot.dispatcher = FeishuDispatcher(client)
    bot._seen_group_chats = set()
    return bot, intake, seen, led, client


def test_1_success_then_dedup(tmp_path):
    """① 同 message_id 处理成功后，第二次才被丢。"""
    bot, intake, seen, led, client = _bot(tmp_path)
    bot.on_event(_ev("m1"))
    assert len(led.list()) == 1 and len(client.sent) >= 1   # 处理成功 + 有回执
    assert seen.seen("m1")                                   # 成功后才打标记
    n_sent = len(client.sent)
    bot.on_event(_ev("m1"))                                  # 重投同 id
    assert len(led.list()) == 1 and len(client.sent) == n_sent  # 静默去重


def test_2_failure_then_retry(tmp_path):
    """② 处理失败不标记：失败有回执，第二次能重跑成功。"""
    bot, intake, seen, led, client = _bot(tmp_path)
    calls = {"n": 0}

    def flaky_send(r):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("发送失败")
        client.sent.append(("reply", r.reply_to, r.text))

    bot.dispatcher.send = flaky_send
    bot.on_event(_ev("m1"))
    assert not seen.seen("m1")                       # 失败 → 不标记
    assert any("出错" in s[2] for s in client.sent)  # 失败回执（重发提示）
    bot.on_event(_ev("m1"))                          # 重发/重投 → 能重跑
    assert len(led.list()) == 1 and seen.seen("m1")


def test_3_empty_parse_has_receipt(tmp_path):
    """③ 解析不过（空内容/缺字段）必须有回执，不只静默。"""
    bot, intake, seen, led, client = _bot(tmp_path)
    bot.on_event(_ev("m1", "@_user_1 开票"))   # 只有标题，无明细 → ParseError
    assert client.sent and "没通过校验" in client.sent[-1][2]
    bot.on_event(_ev("m2", "@_user_1"))        # @了但没文字 → 也回执
    assert any("没有文字内容" in s[2] for s in client.sent)
