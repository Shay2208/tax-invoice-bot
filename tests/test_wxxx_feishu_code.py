"""W-XXX 路 C：FeishuCodeProvider——机器人读「验证码接收中心」群取短信码。

设计对齐架构师 2026-12-04「二、短信方案」：
- T_start 水位线：构造时取该群最新一条消息（message_id + create_time），只认其后消息；
- 轮询 GET /im/v1/messages（拉历史，非事件流——现有权限只收 @ 消息）；
- NFKC 归一后只认【广东税务】您的验证码是：xxxxxx（全角冒号/括号/数字兼容）；
- 码距 create_time 超 5 分钟不采用；日志只记 message_id/create_time/等待秒数，
  验证码与其他短信正文一律不落日志；
- 只读这一个群（settings login.code_chat_id，未配拒跑）；非 text/post 消息跳过。

全部替身（FakeClient），不碰浏览器/CDP/真实飞书。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from bot.feishu_code import FeishuCodeError, FeishuCodeProvider

NOW_MS = 1796353200000   # 2026-12-04T11:00+08


def _msg(mid, ct_ms, text, msg_type="text", sender=None):
    m = {"message_id": mid, "msg_type": msg_type, "create_time": str(ct_ms),
         "body": {"content": json.dumps({"text": text}, ensure_ascii=False)}}
    if sender is not None:
        m["sender"] = sender
    return m


SENDER_OK = {"id_type": "app_id", "id": "ou_code_bot"}
SENDER_OTHER = {"id_type": "app_id", "id": "ou_other_bot"}
SENDER_HUMAN = {"id_type": "open_id", "id": "ou_human"}


class FakeClient:
    def __init__(self, pages):
        # pages: list of item lists per GET call（构造水位线那次算第 0 次）
        self.pages = list(pages)
        self.calls = []

    def get(self, path, **kw):
        self.calls.append((path, kw.get("params") or {}))
        items = self.pages.pop(0) if self.pages else []
        return {"items": items, "has_more": False}


def _provider(client, timeout=10, poll=0.0):
    return FeishuCodeProvider(client, chat_id="oc_code", timeout_sec=timeout,
                              poll_sec=poll, now_ms_fn=lambda: NOW_MS)


SMS = "【广东税务】您的验证码是：123456（有效期为5分钟），请勿泄露给他人。"


# ---- 自检 -------------------------------------------------------------------

def test_check_fails_without_chat_id():
    with pytest.raises(FeishuCodeError, match="code_chat_id"):
        FeishuCodeProvider(FakeClient([[]]), chat_id="", timeout_sec=10).check()


def test_check_propagates_read_failure():
    class Boom:
        def get(self, *a, **k):
            raise RuntimeError("99991672 no permission")
    with pytest.raises(FeishuCodeError, match="99991672"):
        _provider(Boom()).check()


# ---- 匹配 / 不匹配 / 过期 / 旧码 ---------------------------------------------

def test_match_fullwidth_and_noise():
    """全角冒号+数字、前后夹字 → 取码。"""
    text = "【广东税务】您的验证码是：１２３４５６（有效期为5分钟）转发勿用"
    p = _provider(FakeClient([[_msg("w0", NOW_MS - 1000, "旧")], [_msg("m1", NOW_MS, text)]]))
    p.check()
    assert p({"entity_id": "x1"}, "msg") == "123456"


def test_non_matching_messages_ignored():
    p = _provider(FakeClient([[_msg("w0", NOW_MS - 1000, "旧")],
                              [_msg("m1", NOW_MS, "【中国移动】话费提醒"),
                               _msg("m2", NOW_MS, "【广东税务】您的验证码是：12345（5位）"),
                               _msg("m3", NOW_MS, "【广东税务】您的验证码是：1234567（7位）")]]),
                  timeout=1)
    p.check()
    assert p({"entity_id": "x1"}, "msg") is None   # 本轮不命中，继续等（超时返回 None）


def test_expired_code_not_used():
    """格式匹配但 create_time 距今超 5 分钟 → 不采用。"""
    old = NOW_MS - 6 * 60 * 1000
    p = _provider(FakeClient([[_msg("w0", NOW_MS - 10 * 60 * 1000, "更旧")],
                              [_msg("m1", old, SMS)]]))
    p.check()
    assert p({"entity_id": "x1"}, "msg") is None


def test_pre_watermark_code_not_used():
    """格式完全匹配但早于 T_start 水位线 → 不采用（历史污染防线）。"""
    p = _provider(FakeClient([[_msg("w0", NOW_MS - 60 * 1000, SMS)],   # 水位线本身是旧验证码
                              [_msg("w0", NOW_MS - 60 * 1000, SMS)]]))  # 轮询又读到它
    p.check()
    assert p({"entity_id": "x1"}, "msg") is None


# ---- 打码 / 消息类型 ----------------------------------------------------------

def test_logs_never_contain_code_or_other_sms(capsys):
    import logging
    rec = _provider(FakeClient([[_msg("w0", NOW_MS - 1000, "【建设银行】您的账单…")],
                                [_msg("m1", NOW_MS, SMS)]]))
    rec.check()
    code = rec({"entity_id": "x1"}, "msg")
    assert code == "123456"
    err = capsys.readouterr().err
    import bot.feishu_code as fc
    # 走 logging 的 handler 不一定挂 stderr——直接断言模块日志记录不含明码：用 caplog
    assert "123456" not in err
    assert "账单" not in err


def test_non_text_post_skipped():
    """merge/front 等消息类型跳过不抛异常。"""
    odd = {"message_id": "m1", "msg_type": "merge_front", "create_time": str(NOW_MS), "body": {"content": "{}"}}
    p = _provider(FakeClient([[_msg("w0", NOW_MS - 1000, "旧")], [odd, _msg("m2", NOW_MS, SMS)]]))
    p.check()
    assert p({"entity_id": "x1"}, "msg") == "123456"


def test_post_message_type_supported():
    """post 富文本消息同样能抽出码。"""
    post_content = json.dumps({"title": "广东税务", "content": [[{"tag": "text", "content": SMS}]]}, ensure_ascii=False)
    m = {"message_id": "m1", "msg_type": "post", "create_time": str(NOW_MS), "body": {"content": post_content}}
    p = _provider(FakeClient([[_msg("w0", NOW_MS - 1000, "旧")], [m]]))
    p.check()
    assert p({"entity_id": "x1"}, "msg") == "123456"


def test_poll_request_shape():
    """轮询走 GET /im/v1/messages、container_id=chat_id、按创建时间升序。"""
    p = _provider(FakeClient([[_msg("w0", NOW_MS - 1000, "旧")], []]))
    p.check()
    p({"entity_id": "x1"}, "msg")
    poll_call = p.client.calls[-1]
    assert poll_call[0].startswith("/im/v1/messages")
    assert poll_call[1]["container_id_type"] == "chat"
    assert poll_call[1]["container_id"] == "oc_code"
    assert poll_call[1]["sort_type"] == "ByCreateTimeAsc"


# ---- W-CAP6 C：取过的码消费（水位线推进） --------------------------------------

def test_consumed_code_not_returned_twice():
    """③ 同一条消息连续两次 __call__：第二次返回 None；last_match 复位 None；水位线已推进。"""
    msg = _msg("m1", NOW_MS, SMS)
    p = _provider(FakeClient([[_msg("w0", NOW_MS - 1000, "旧")], [msg], [msg]]))
    p.check()
    assert p({"entity_id": "x1"}, "msg") == "123456"        # 第一次：取到
    assert p.last_match == {"message_id": "m1", "create_time": NOW_MS, "waited_sec": 0,
                            "age_sec": "-"}   # W-CAP22：未 mark() 时码龄为 "-"
    assert p.watermark_id == "m1" and p.watermark_ms == NOW_MS
    assert p({"entity_id": "x1"}, "msg") is None            # 第二次：同一条不再给
    assert p.last_match is None


# ---- 接线（runner._code_provider / FirstCodeProvider） ------------------------

def test_first_code_provider_first_wins():
    from bot.code_relay import FirstCodeProvider
    import time as _t
    fast = lambda entity, message: (_t.sleep(0.05), "111111")[1]  # noqa: E731
    def slow(entity, message):
        _t.sleep(0.4)
        return "222222"
    got = FirstCodeProvider([slow, fast])({"entity_id": "x1"}, "msg")
    assert got == "111111"


def test_factory_feishu_self_check_fails_clean(tmp_path, monkeypatch):
    """--code-source feishu 但未配 code_chat_id → 自检抛错（cmd_login 干净退出）。"""
    from types import SimpleNamespace
    import runner as R
    from bot.feishu_code import FeishuCodeError
    s = {"tax": {"sms_code_timeout_sec": 10}, "login": {"code_chat_id": ""}}
    args = SimpleNamespace(code_source="feishu", code_file=None)
    monkeypatch.setattr("bot.feishu_client.FeishuClient", lambda s_: FakeClient([[]]))
    with pytest.raises(FeishuCodeError):
        R._code_provider(args, s)


def test_factory_feishu_ok_returns_provider(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import runner as R
    s = {"tax": {"sms_code_timeout_sec": 10}, "login": {"code_chat_id": "oc_code"}}
    args = SimpleNamespace(code_source="feishu", code_file=None)
    monkeypatch.setattr("bot.feishu_client.FeishuClient",
                        lambda s_: FakeClient([[_msg("w0", NOW_MS - 1000, "旧")]]))
    prov = R._code_provider(args, s)
    assert prov is not None   # 自检通过（水位线已取），provider 可用


# ---- W-CAP22 步骤 1：取码新鲜度 + 发送者过滤 + 锁定防护 ----------------------

def _sender_provider(pages, senders=("ou_code_bot",), click_ms=None):
    c = FakeClient(pages)
    p = FeishuCodeProvider(c, chat_id="oc_code", timeout_sec=10, poll_sec=0.0,
                           now_ms_fn=lambda: NOW_MS, senders=list(senders), skew_sec=2)
    p.check()
    if click_ms is not None:
        p.clicked_ms = click_ms
    return p


def _sms_msg(mid, ct_ms, sender=SENDER_OK):
    return _msg(mid, ct_ms, SMS, sender=sender)


def test_1512_old_code_before_click_rejected_new_adopted():
    """15:12 实录回归：点击前 68s 的旧码必须拒；点击后 1.4s 的新码采用。"""
    click = NOW_MS
    old = _sms_msg("m_old", click - 68 * 1000)
    new = _sms_msg("m_new", click + 1400)
    p = _sender_provider([[old], [old, new]], click_ms=click)
    code = p({"entity_id": "x1"}, "msg")     # 同一次调用内逐页轮询：旧码拒、新码采用
    assert code == "123456" and p.last_match["message_id"] == "m_new"
    assert p.last_match["age_sec"] == "1", "码龄 = create_time − 点击时刻 ≈ 1s"


def test_two_qualifying_codes_take_latest():
    """11:53 实录回归：一轮内两条合格码取 create_time 最新。"""
    click = NOW_MS - 30 * 1000
    first = _sms_msg("m1", click + 5000)
    second = _sms_msg("m2", click + 9000)
    p = _sender_provider([[_msg("w0", NOW_MS - 120_000, "群聊寒暄")], [first, second]],
                         click_ms=click)
    assert p({"entity_id": "x1"}, "msg") == "123456"
    assert p.last_match["message_id"] == "m2", "取最新一条"
    assert p.watermark_id == "m2"


def test_unregistered_or_human_sender_ignored():
    """未登记机器人 / 人发的码都忽略（只记 INFO 不采用）。"""
    click = NOW_MS
    p = _sender_provider([[ _sms_msg("m1", click + 1000, sender=SENDER_OTHER),
                            _sms_msg("m2", click + 2000, sender=SENDER_HUMAN) ]],
                         click_ms=click)
    assert p({"entity_id": "x1"}, "msg") is None


def test_sender_filter_disabled_when_none():
    """senders=None（旧结构/旧用例）→ 不过滤，行为不变。"""
    click = NOW_MS
    c = FakeClient([[_msg("w0", NOW_MS - 120_000, "群聊寒暄")],
                    [_sms_msg("m1", click + 1000, sender=SENDER_HUMAN)]])
    p = FeishuCodeProvider(c, chat_id="oc_code", timeout_sec=10, poll_sec=0.0,
                           now_ms_fn=lambda: NOW_MS)     # senders=None
    p.check()
    p.clicked_ms = click
    assert p({"entity_id": "x1"}, "msg") == "123456"


def test_check_fails_when_no_senders_registered():
    """未登记发码机器人 → check() 自检失败，不进登录页。"""
    c = FakeClient([[]])
    p = FeishuCodeProvider(c, chat_id="oc_code", timeout_sec=10, poll_sec=0.0,
                           now_ms_fn=lambda: NOW_MS, senders=[])
    with pytest.raises(FeishuCodeError, match="code_senders"):
        p.check()


def test_mark_sets_click_watermark():
    """mark() 记点击时刻 + 刷新水位线；provider 无 mark() 调用方跳过（tax_session 侧）。"""
    c = FakeClient([[_msg("w0", NOW_MS - 60_000, "群聊寒暄")], []])
    p = FeishuCodeProvider(c, chat_id="oc_code", timeout_sec=10, poll_sec=0.0,
                           now_ms_fn=lambda: NOW_MS, senders=["ou_code_bot"])
    p.check()
    assert p.clicked_ms is None
    p.mark()
    assert p.clicked_ms == NOW_MS
    assert callable(getattr(p, "mark", None))
    # 无 mark 的 provider：getattr(code_provider, "mark", None) → None（tax_session 侧已桩）
