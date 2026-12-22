# -*- coding: utf-8 -*-
"""W-CAP22 步骤 4a 最小接线（纯替身，不碰 9222）：
取码工厂 build_provider（按自然人取群/过滤/自检）、listener._make_code_provider
（on_demand 群优先+私聊兜底 / 自检失败退私聊 / persistent 维持私聊）、
_session_mode 属性、run() 启动门（on_demand 不启保活线程）。"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from bot import config as C
from bot import listener as L
from bot.feishu_code import FeishuCodeError, build_provider

ENTITY = {"entity_id": "x1", "name": "示例物流有限公司", "person_id": "person_a"}
PERSON = {"person_id": "person_a", "name": "张敏",
          "code_chat_id": "oc_group1",
          "code_senders": [{"app_id": "cli_send1", "name": "张敏的手机"}]}


def settings(**tax):
    import copy
    s = C._deep_merge(C.DEFAULTS, {"entities": [copy.deepcopy(ENTITY)],
                                   "natural_persons": [copy.deepcopy(PERSON)],
                                   "bitable": {"enabled": False},
                                   "login": {"code_chat_id": "oc_login_default"},
                                   "tax": {"session_mode": "on_demand", **tax},
                                   "feishu": {"app_id": "a", "app_secret": "x"}})
    return s


class FakeClient:
    """FeishuClient 替身：check() 读群水位线用。"""
    calls = []

    def __init__(self, s):
        pass

    def get(self, path, params=None):
        FakeClient.calls.append(path)
        return {"items": [{"message_id": "om_1", "create_time": "1700000000000"}]}


@pytest.fixture(autouse=True)
def _fake_feishu(monkeypatch):
    import bot.feishu_client as FC
    monkeypatch.setattr(FC, "FeishuClient", FakeClient)
    FakeClient.calls = []


# ---- build_provider ----

def test_1_build_provider_wires_person_group_and_senders():
    s = settings()
    prov = build_provider(s, ENTITY, check=True)
    assert prov.chat_id == "oc_group1"
    assert prov.senders == ["cli_send1"]          # 只留 app_id
    assert prov.timeout_sec == int(s["tax"]["sms_code_timeout_sec"])
    assert prov.skew_ms == 2 * 1000
    assert prov.watermark_id == "om_1"            # check() 已打水位线


def test_2_unregistered_sender_fails_check():
    s = settings()
    s["natural_persons"][0]["code_senders"] = []
    with pytest.raises(FeishuCodeError):
        build_provider(s, ENTITY, check=True)     # 未登记 → 不进登录页


def test_3_entity_none_keeps_legacy_no_filter():
    s = settings()
    prov = build_provider(s, None, check=True)    # 旧流程：不指定主体 → 不过滤
    assert prov.senders is None


def test_4_missing_chat_id_raises():
    s = settings()
    s["natural_persons"][0]["code_chat_id"] = ""
    s["login"]["code_chat_id"] = ""
    with pytest.raises(FeishuCodeError):
        build_provider(s, ENTITY, check=True)


# ---- listener._make_code_provider / _session_mode ----

def make_bot(s):
    """InvoiceBot 只取需要的面：不 start()、不连飞书。"""
    bot = SimpleNamespace(s=s, intake=SimpleNamespace(waiters=[]), current="",
                          client=SimpleNamespace(send_text=lambda *a, **k: None),
                          _sent=[])
    bot._safe_send = lambda rid, text, **k: bot._sent.append(text)
    bot._session_mode = L.InvoiceBot._session_mode.__get__(bot)
    bot._make_code_provider = L.InvoiceBot._make_code_provider.__get__(bot)
    return bot


def test_5_session_mode_property():
    assert make_bot(settings())._session_mode == "on_demand"
    s2 = settings(session_mode="persistent")
    assert make_bot(s2)._session_mode == "persistent"
    s3 = C._deep_merge(C.DEFAULTS, {"entities": [ENTITY], "bitable": {"enabled": False}})
    assert make_bot(s3)._session_mode == "persistent"   # 缺省 persistent


def test_6_on_demand_provider_is_group_first_with_p2p_fallback():
    """W-CodeFirst 重写（12-11）：on_demand 返回 _combined 闭包（群优先窗口语义）。

    行为钉（替身群 provider）：
    a) 窗内拿到群码 → 私聊零发送（_p2p 未触发、intake.waiters 无残留）；
    b) 超窗仍无码 → 私聊求助发出，两路并行、群先到 → 私聊等待器被 cancel 并移出。"""
    import time
    from bot import config as C

    def settings_with(first_sec=1):
        s = settings()
        s["tax"]["sms_group_first_sec"] = first_sec
        return s

    bot = make_bot(settings_with())
    sent_texts = []
    bot.client.send_text = lambda *a, **k: sent_texts.append(a)
    bot.intake = SimpleNamespace(waiters=[])

    class _GroupFast:
        def __call__(self, entity, msg):
            return "487199"

    monkey = pytest.MonkeyPatch()
    try:
        import bot.feishu_code as FC
        monkey.setattr(FC, "build_provider", lambda s, ent, check=False: _GroupFast())
        bot2 = make_bot(settings_with())
        bot2.client = bot.client
        bot2.intake = bot.intake
        bot2._safe_send = bot._safe_send
        prov = bot2._make_code_provider("R1", ENTITY, ["ou_fin"])
        assert callable(prov) and not hasattr(prov, "providers")   # 不再包 FirstCodeProvider
        code = prov(ENTITY, "请输入验证码")
        assert code == "487199"
        assert sent_texts == []                                    # a) 私聊零发送
        assert bot2.intake.waiters == []                           # 无等待器残留
    finally:
        monkey.undo()

    # b) 超窗：群 provider 挂起到总时限外 → 私聊求助发出；群最终先到 → cancel
    class _GroupHang:
        def __call__(self, entity, msg):
            import time as _t
            _t.sleep(1.2)
            return "487199"

    monkey2 = pytest.MonkeyPatch()
    try:
        import bot.feishu_code as FC
        monkey2.setattr(FC, "build_provider", lambda s, ent, check=False: _GroupHang())
        bot3 = make_bot(settings_with(first_sec=0))   # 窗口 0：立即发私聊
        bot3.client = bot.client
        bot3.intake = bot.intake
        bot3._safe_send = bot._safe_send
        prov = bot3._make_code_provider("R1", ENTITY, ["ou_fin"])
        t0 = time.monotonic()
        # 私聊路：0.2s 后被 CodeWaiter.feed 喂码（模拟财务私聊回复）
        import threading as _th
        from bot.intake_feishu import Incoming

        def _feed():
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                for w in list(bot3.intake.waiters):
                    if w.feed(Incoming("m1", "c-p2p", "p2p", "487199", "ou_fin")):
                        return
                time.sleep(0.05)
        _th.Thread(target=_feed, daemon=True).start()
        code = prov(ENTITY, "请输入验证码")
        assert code == "487199"
        assert time.monotonic() - t0 < 1.0            # 私聊先到先用，不等群挂起路
        deadline = time.monotonic() + 1.0
        while bot3.intake.waiters and time.monotonic() < deadline:
            time.sleep(0.05)
        assert bot3.intake.waiters == []              # 等待器被取消并移出
    finally:
        monkey2.undo()


def test_7_group_check_fail_falls_back_to_p2p_with_notice():
    s = settings()
    s["natural_persons"][0]["code_senders"] = []       # 未登记 → 群自检必失败
    bot = make_bot(s)
    cp = bot._make_code_provider("R1", ENTITY, ["ou_fin"])
    assert not isinstance(cp, type(None))
    # 只剩私聊一路 → 不包 FirstCodeProvider（callable）
    assert callable(cp) and not hasattr(cp, "providers")
    assert any("群取码不可用" in t for t in bot._sent)


def test_8_persistent_mode_keeps_p2p_only():
    s = settings(session_mode="persistent")
    bot = make_bot(s)
    cp = bot._make_code_provider("R1", ENTITY, ["ou_fin"])
    assert callable(cp) and not hasattr(cp, "providers")   # 现状私聊通道，不建群 provider
    assert bot._sent == []                                 # 没有群取码告警
