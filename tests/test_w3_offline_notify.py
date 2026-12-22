"""W3 回归：掉线通知退回发群 + 从群内消息学本应用 open_id（方案 §6 路径 2/3，Q3 拍板）。

背景：settings 的 finance_open_ids 是别的应用发的（99992361 cross app），掉线通知
发不出去、没人收得到。Q3：不开通讯录权限——路径 2 从群内 @机器人 消息学发信人
（限 approvers/allowed_users）open_id；路径 3 私聊全失败/无收件人时退回发群。

契约：
  (a) finance 私聊全失败（cross app 场景）→ 退回发 allowed_chats，群消息含主体名与大白话
  (b) allowed_chats 也为空 → 只记 warning，不崩
  (c) known_open_ids 学习：群内 @ 且发信人受信任 → 写入 data/known_open_ids.json；
      非 @ 群消息 / 非受信任人 / 私聊 → 不写；重复事件去重
  (d) 收件人合并：finance ∪ known，去重
  (e) 日志/群消息不出现 open_id
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from bot import config as C
from bot.ledger import Ledger

ENTITY = {"entity_id": "x1", "name": "示例物流有限公司",
          "finance_open_ids": ["ou_cross_app_1", "ou_cross_app_2"]}


class FakeClient:
    """open_id 私聊一律抛错（模拟 cross app）；群消息记录成功。"""

    def __init__(self, fail_open_ids=True):
        self.fail_open_ids = fail_open_ids
        self.to_open_ids: list = []
        self.open_texts: list = []
        self.to_chats: list = []

    def send_text(self, rid, text, receive_id_type="chat_id"):
        if receive_id_type == "open_id":
            self.to_open_ids.append(rid)
            self.open_texts.append(text)
            if self.fail_open_ids:
                raise RuntimeError("99992361 open_id cross app")
        else:
            self.to_chats.append((rid, text))

    def send_image(self, *a, **k):
        pass

    def send_file(self, *a, **k):
        pass

    def upload_image(self, p):
        return "k"

    def upload_file(self, p, **k):
        return "k"

    def reply_text(self, *a, **k):
        pass

    def bitable_upsert(self, *a, **k):
        return None


def _settings(tmp_path, chats):
    s = C._deep_merge(C.DEFAULTS, {
        "entities": [ENTITY],
        "feishu": {"allowed_chats": chats, "approvers": ["ou_chief"],
                   "allowed_users": ["ou_chief"],
                   # W-CAP18：p2p 默认关；本文件专测 W3 私聊∪收件人语义，显式打开
                   "notify_offline_p2p": True},
        "bitable": {"enabled": False},
    })
    s["paths"]["data_dir"] = str(tmp_path / "data")
    return s


def _bot(tmp_path, chats=("oc_grp",), fail_open_ids=True):
    from bot.listener import InvoiceBot
    s = _settings(tmp_path, list(chats))
    return InvoiceBot(s, ledger=Ledger(tmp_path / "ledger.jsonl"),
                      client=FakeClient(fail_open_ids=fail_open_ids)), s


def _last_text(bot) -> str:
    return bot.client.open_texts[-1]


# ---- (a) 退回发群 -----------------------------------------------------------

def test_offline_falls_back_to_group_chat(tmp_path):
    bot, s = _bot(tmp_path)
    bot.notify_offline("x1")
    from bot.listener import known_open_ids  # noqa: F401
    assert bot.client.to_chats, "私聊全失败必须退回发群"
    cid, text = bot.client.to_chats[0]
    assert cid == "oc_grp"
    assert "示例物流有限公司" in text and "登录已过期" in text, "群消息要有主体名和大白话"
    for _, t in bot.client.to_chats:
        assert "ou_cross_app" not in t and "ou_chief" not in t, "消息不得带 open_id"


def test_offline_no_chats_only_warns(tmp_path):
    bot, s = _bot(tmp_path, chats=())
    bot.notify_offline("x1")   # 不抛即可
    assert not bot.client.to_chats


def test_offline_success_when_open_ids_work(tmp_path):
    """守门：open_id 可用时私聊成功，不退回发群。W-1212 后收件人=finance∪approvers。"""
    bot, s = _bot(tmp_path, fail_open_ids=False)
    bot.notify_offline("x1")
    assert len(bot.client.to_open_ids) == 3 and not bot.client.to_chats


# ---- W-1212 ①：收件人加 approvers + 文案大白话 --------------------------------

def test_offline_notifies_approvers(tmp_path):
    """approvers（管理员/复核人）也要收到私聊——12-02 11:15 真机：用户在 approvers
    里却没被私聊，掉线了没人知道。"""
    bot, s = _bot(tmp_path, fail_open_ids=False)
    bot.notify_offline("x1")
    assert "ou_chief" in bot.client.to_open_ids, \
        f"approvers 必须在收件人里，实际 {bot.client.to_open_ids}"


def test_offline_text_plain_language_no_runner_py(tmp_path):
    """文案改大白话：不再出现 runner.py/login 命令；指明在机器人浏览器重登。"""
    bot, s = _bot(tmp_path, fail_open_ids=False)
    bot.notify_offline("x1")
    text = bot.client.open_texts[-1]
    assert "runner.py" not in text and "login " not in text, f"命令行字样对财务无意义: {text}"
    assert "重新登录税局" in text and "自动填" in text


# ---- (c) 学习 ---------------------------------------------------------------

def test_learn_from_trusted_group_mention(tmp_path, monkeypatch):
    bot, s = _bot(tmp_path)
    msg = SimpleNamespace(chat_id="oc_grp", open_id="ou_chief", text="开票 …", is_group=True,
                          union_id="un_9")
    import bot.listener as L
    monkeypatch.setattr(L, "parse_event_safe", lambda ev: msg)
    monkeypatch.setattr(bot.intake, "handle", lambda m: [])
    bot.on_event(object())

    from bot.listener import known_open_ids
    assert known_open_ids(s) == ["ou_chief"], "受信任发信人的群 @ 消息要写入 known_open_ids"
    import json
    from bot.listener import _known_open_ids_path
    data = json.loads(_known_open_ids_path(s).read_text(encoding="utf-8"))
    assert data["ou_chief"]["union_id"] == "un_9"

    # 去重：再来一条不重复写
    bot.on_event(object())
    assert known_open_ids(s) == ["ou_chief"]


def test_learn_skips_untrusted_or_private(tmp_path, monkeypatch):
    bot, s = _bot(tmp_path)
    import bot.listener as L
    monkeypatch.setattr(bot.intake, "handle", lambda m: [])

    monkeypatch.setattr(L, "parse_event_safe",
                        lambda ev: SimpleNamespace(chat_id="oc_grp", open_id="ou_stranger",
                                                   text="x", is_group=True, union_id="un"))
    bot.on_event(object())
    from bot.listener import known_open_ids
    assert known_open_ids(s) == [], "非受信任人不学"

    monkeypatch.setattr(L, "parse_event_safe",
                        lambda ev: SimpleNamespace(chat_id="oc_dm", open_id="ou_chief",
                                                   text="x", is_group=False, union_id="un"))
    bot.on_event(object())
    from bot.listener import known_open_ids
    assert known_open_ids(s) == [], "私聊不学（私聊人本来就在白名单，无新增信息）"


# ---- (d) 收件人合并 ----------------------------------------------------------

def test_recipients_merge_dedup(tmp_path):
    bot, s = _bot(tmp_path, fail_open_ids=False)
    from bot.listener import learn_open_ids, known_open_ids
    learn_open_ids(s, {"ou_chief": "un_9"})
    bot.notify_offline("x1")
    assert sorted(bot.client.to_open_ids) == ["ou_chief", "ou_cross_app_1", "ou_cross_app_2"], \
        "收件人 = finance ∪ known 去重"


# ---- W3b 缺口 1：退回发群候选（allowed_chats 空 ≠ 没有群）--------------------

def test_fallback_uses_seen_groups_when_allowed_chats_empty(tmp_path):
    """(a) allowed_chats=[]（=所有群）时用实际见过的群：ledger 群聊记录 ∪ 运行期 on_event。"""
    bot, s = _bot(tmp_path, chats=())
    # ledger 见过的群
    rid = bot.ledger.next_request_id()
    bot.ledger.create({"request_id": rid, "entity_id": "x1", "status": "pending",
                       "chat_id": "oc_from_ledger", "source": "群聊",
                       "buyer": {"name": "B", "tax_id": "T"}, "lines": [],
                       "total_ex_tax": 1.0, "total_tax": 0.06, "total_with_tax": 1.06})
    # 运行期见过的群
    bot._seen_group_chats.add("oc_runtime")
    bot.notify_offline("x1")
    sent_to = {cid for cid, _ in bot.client.to_chats}
    assert sent_to == {"oc_from_ledger", "oc_runtime"}, f"应发到见过的所有群，实际 {sent_to}"


def test_fallback_prefers_allowed_chats(tmp_path):
    """(b) allowed_chats 非空 → 只发它，不用见过的群。"""
    bot, s = _bot(tmp_path, chats=("oc_only",))
    bot._seen_group_chats.add("oc_runtime")
    bot.ledger.create({"request_id": "R1", "entity_id": "x1", "status": "pending",
                       "chat_id": "oc_from_ledger", "source": "群聊",
                       "buyer": {"name": "B", "tax_id": "T"}, "lines": [],
                       "total_ex_tax": 1.0, "total_tax": 0.06, "total_with_tax": 1.06})
    bot.notify_offline("x1")
    assert [cid for cid, _ in bot.client.to_chats] == ["oc_only"]


def test_fallback_no_groups_only_warns(tmp_path):
    """(c) allowed_chats 空且没见过任何群 → warning 不崩、不发。"""
    bot, s = _bot(tmp_path, chats=())
    bot.notify_offline("x1")   # 不抛
    assert not bot.client.to_chats


# ---- W3b 缺口 2：Incoming.union_id -----------------------------------------

def test_incoming_union_id_from_parse_event():
    """(d) parse_event 把 sender_id.union_id 填进 Incoming.union_id。"""
    from bot.intake_feishu import Incoming, parse_event

    sid = SimpleNamespace(open_id="ou_u", union_id="un_9", user_id="")
    ev = SimpleNamespace(
        event=SimpleNamespace(
            sender=SimpleNamespace(sender_id=sid, sender_type="user", tenant_key="tk"),
            message=SimpleNamespace(message_id="om_1", chat_id="oc_1", chat_type="p2p",
                                    message_type="text", content='{"text":"hi"}',
                                    mentions=[], root_id="", thread_id=""),
        ))
    msg = parse_event(ev)
    assert isinstance(msg, Incoming)
    assert msg.union_id == "un_9", f"Incoming.union_id 应来自 sender_id.union_id，实际 {msg.union_id!r}"
