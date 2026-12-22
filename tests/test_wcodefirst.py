# -*- coding: utf-8 -*-
"""W-CodeFirst：群取码先到先用 + 群优先窗口（用户 12-11 11:0x 批准，真单 INV-20261211-0001）。

行为验收点（全部假 provider / 假 waiter，纯替身）：
① 先到先用立即交码（父提交上红：旧实现 with 块内 return 被 shutdown(wait=True) 卡满）；
② 群通道独占 tax.sms_group_first_sec 窗口，窗内拿到群码一条私聊都不发；超窗才发私聊求助；
③ 群自检失败退回私聊（现状）；④ 私聊先回码仍采用；⑤ 群先到时私聊等待器被取消并移出。
"""
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from bot.code_relay import FirstCodeProvider
from bot.intake_feishu import CodeWaiter
from bot import listener as LI


class _Slow:
    """timeout_sec 后返回 None（模拟等满窗口的私聊路）。"""

    timeout_sec = 0.6

    def __init__(self):
        self.done = threading.Event()

    def __call__(self, entity, message):
        self.done.wait(self.timeout_sec)
        return None


class _Code:
    """delay 秒后返回码。"""

    def __init__(self, delay, code="487199"):
        self.timeout_sec = delay + 0.4
        self.delay = delay
        self.code = code
        self.called = False

    def __call__(self, entity, message):
        self.called = True
        self.done = threading.Event()
        self.done.wait(self.delay)
        return self.code


# ---- ① 先到先用立即交码（父提交红：旧实现等满慢路 timeout） --------------------

def test_1_first_wins_returns_immediately():
    slow = _Slow()                       # 0.6s 私聊路
    fast = _Code(0.1)                    # 0.1s 群路先到
    fp = FirstCodeProvider([slow, fast])
    t0 = time.monotonic()
    code = fp({"entity_id": "x1"}, "请输入验证码")
    elapsed = time.monotonic() - t0
    assert code == "487199"
    assert elapsed < 0.55, f"先到先用应立即交码，实际耗时 {elapsed:.2f}s（父提交会等满 0.6s）"


# ---- ② listener._make_code_provider：群优先窗口 ----

def _mk_bot(s, tmp_path):
    b = LI.InvoiceBot.__new__(LI.InvoiceBot)
    b.s = s
    b.intake = SimpleNamespace(waiters=[])
    b.client = SimpleNamespace(send_text=lambda *a, **k: None)
    b._safe_send = lambda *a, **k: None
    return b


def _settings(tmp_path, first_sec):
    from bot import config as C
    s = C._deep_merge(C.DEFAULTS, {
        "tax": {"session_mode": "on_demand", "sms_code_timeout_sec": 5,
                "sms_group_first_sec": first_sec},
        "bitable": {"enabled": False}})
    s["paths"]["data_dir"] = str(tmp_path / "data")
    return s


class _GroupP:
    """群取码假 provider：delay 秒后返回码（timeout_sec 为自身上限）。"""

    def __init__(self, delay, code="487199"):
        self.timeout_sec = 5
        self.delay = delay
        self.code = code

    def __call__(self, entity, message):
        self.done = threading.Event()
        self.done.wait(self.delay)
        return self.code


def _patch_build(monkeypatch, gp):
    import bot.feishu_code as FC
    monkeypatch.setattr(FC, "build_provider", lambda s, ent, check=False: gp)


def test_2_group_first_window_no_private(tmp_path, monkeypatch):
    """窗内拿到群码：一条私聊都不发（_p2p 未被调用 → intake.waiters 空、无 client 发送）。"""
    from bot import config as C
    s = _settings(tmp_path, first_sec=1)
    s["tax"]["session_mode"] = "on_demand"
    b = _mk_bot(s, tmp_path)
    sent_holder = []
    b.client = SimpleNamespace(
        send_text=lambda *a, **k: sent_holder.append(a),
        upload_image=lambda p: "k")
    gp = _GroupP(delay=0.2)                      # 0.2s < 窗口 1s
    _patch_build(monkeypatch, gp)
    ent = {"entity_id": "x1", "name": "甲", "person_id": "p1"}
    prov = b._make_code_provider("R1", ent, reviewers=["ou_fin"])
    t0 = time.monotonic()
    code = prov(ent, "请输入验证码")
    elapsed = time.monotonic() - t0
    assert code == "487199"
    assert sent_holder == []                     # 零私聊
    assert elapsed < 1.0                         # 没等满窗口/总时限


def test_2b_window_expired_sends_private_then_group_wins(tmp_path, monkeypatch):
    """超窗仍无码 → 私聊求助发出、两路并行；群先到 → 采用群码并取消私聊等待器
    （等待器从 intake.waiters 移出，不留等满 300s 的线程）。"""
    s = _settings(tmp_path, first_sec=1)
    s["tax"]["session_mode"] = "on_demand"
    b = _mk_bot(s, tmp_path)
    gp = _GroupP(delay=1.6)                      # 窗口 1s 内不来，总时限 5s 内到
    _patch_build(monkeypatch, gp)
    ent = {"entity_id": "x1", "name": "甲", "person_id": "p1"}
    prov = b._make_code_provider("R1", ent, reviewers=["ou_fin"])
    t0 = time.monotonic()
    code = prov(ent, "请输入验证码")
    elapsed = time.monotonic() - t0
    assert code == "487199"
    assert elapsed < 5.0                         # 两路并行，不是 1.6+5 串行
    # 私聊等待器取消后由其线程自行移出（非立即），轮询等它移出（⑤）
    deadline = time.monotonic() + 1.0
    while b.intake.waiters and time.monotonic() < deadline:
        time.sleep(0.05)
    assert len(b.intake.waiters) == 0            # 已移出


def test_2c_private_wins_still_adopted(tmp_path, monkeypatch):
    """私聊先回码仍采用（④现状保留）：群路 delay 更长。"""
    s = _settings(tmp_path, first_sec=1)
    s["tax"]["session_mode"] = "on_demand"
    b = _mk_bot(s, tmp_path)
    gp = _GroupP(delay=3.0)                      # 群比私聊慢
    _patch_build(monkeypatch, gp)
    ent = {"entity_id": "x1", "name": "甲", "person_id": "p1"}
    prov = b._make_code_provider("R1", ent, reviewers=["ou_fin"])
    # 私聊等待器在 _p2p 内创建；让它在 0.3s 后被「财务私聊回复」喂码
    import threading as _th

    def _feed():
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            for w in list(b.intake.waiters):
                if w.feed(SimpleNamespace(clean_text="487199", open_id="ou_fin",
                                          chat_id="c", chat_type="p2p")):
                    return
            time.sleep(0.05)
    _th.Thread(target=_feed, daemon=True).start()
    code = prov(ent, "请输入验证码")
    assert code == "487199"                      # 私聊先到先用


# ---- ③ 群自检失败 → 立即退回私聊（现状不变） ----------------------------------

def test_3_group_build_fail_falls_back(tmp_path, monkeypatch):
    import bot.feishu_code as FC
    s = _settings(tmp_path, first_sec=1)
    s["tax"]["session_mode"] = "on_demand"
    b = _mk_bot(s, tmp_path)
    notified = []
    b._safe_send = lambda rid, text, **k: notified.append(text)

    def _boom(*a, **k):
        raise RuntimeError("配置缺失")

    monkeypatch.setattr(FC, "build_provider", _boom)
    ent = {"entity_id": "x1", "name": "甲", "person_id": "p1"}
    prov = b._make_code_provider("R1", ent, reviewers=["ou_fin"])
    assert any("群取码不可用" in t for t in notified)
    # 返回的 provider 应是私聊路（无群路并行）：调用后只等私聊路
    import threading as _th

    def _feed():
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            for w in list(b.intake.waiters):
                if w.feed(SimpleNamespace(clean_text="487199", open_id="ou_fin",
                                          chat_id="c", chat_type="p2p")):
                    return
            time.sleep(0.05)
    _th.Thread(target=_feed, daemon=True).start()
    assert prov(ent, "请输入验证码") == "487199"


# ---- ⑤ CodeWaiter.cancel 钩子 ----

def test_5_code_waiter_cancel():
    w = CodeWaiter(30, allowed_open_ids=["ou_fin"])
    th = threading.Thread(target=lambda: w.wait(30), daemon=True)
    th.start()
    time.sleep(0.05)
    w.cancel()
    th.join(1.0)
    assert not th.is_alive() and w.value is None        # wait 立即返回 None


# ---- ⑥ FirstCodeProvider 全超时仍返回 None（现状） ----------------------------

def test_6_all_timeout_returns_none():
    slow1, slow2 = _Slow(), _Slow()
    fp = FirstCodeProvider([slow1, slow2])
    t0 = time.monotonic()
    assert fp({"entity_id": "x1"}, "请输入验证码") is None
    assert time.monotonic() - t0 < 1.2                  # 0.6s 上限 + 收尾
