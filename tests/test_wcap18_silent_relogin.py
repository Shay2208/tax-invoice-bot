# -*- coding: utf-8 -*-
"""W-CAP18：静默自动重登 + 通知口径。纯替身（复用 13-A 的 fakes/假钟）。
- 掉线+开 → 零通知、start 1 次（WARNING 日志）；成功静默；失败群 1 条带原因
  +「自动恢复」；失败后成功补「已恢复」；防抖/小时闸分类（decide 原因码）；
- notify_offline_p2p 默认 false + validate bool；开关关走原 plain 行为；
- 群次序：allowed_chats → code_chat_id → 见过的群。"""
import json
from pathlib import Path

import pytest

from bot import listener as LN
from bot.auto_relogin import AutoRelogin
from bot import config as C

# 复用 W-CAP13-A 的替身基建（fakes/settings/_bot）
from tests.test_wcap13a_relogin import (  # noqa: F401
    ENTITY, T0, _Fakes, _arl, _bot, _settings, _no_sleep_in_start,
)


# ---- A1：掉线+开 → 零通知、start 恰 1 次、WARNING 日志 -----------------------
def test_18a1_offline_silent_start(tmp_path, caplog):
    bot = _bot(tmp_path)
    bot._probe_once = lambda eid: False
    bot._probe_and_notify("x1", bot._offline_notified, 1000.0)
    assert len(bot.relogin.running) == 1 and len(bot._relogin_fakes.started) == 1
    assert len(bot.client.sent) == 0, "掉线+开：私聊/群通知都为 0"
    assert any("静默自动重登已启动" in r.message and r.levelname == "WARNING"
               for r in caplog.records), "只记一行 WARNING 日志"
    assert "x1" not in bot._offline_notified, "notified 不盖戳"


# ---- A2：成功 settle 无在途通知 → 静默 ---------------------------------------
def test_18a2_ok_silent(tmp_path, caplog):
    import logging
    caplog.set_level(logging.INFO)
    bot = _bot(tmp_path)
    bot._probe_once = lambda eid: False
    bot._probe_and_notify("x1", bot._offline_notified, 1000.0)
    bot._probe_once = lambda eid: True          # W-CAP18 必修②：settle ok 后复探在线
    st = bot.relogin.running["x1"]
    Path(st["result"]).write_text(json.dumps({"ok": True, "reason": "", "steps": []}), encoding="utf-8")
    bot.relogin._pid_alive = lambda pid: False
    bot._settle_relogin("x1", bot._offline_notified, now=1005.0)
    assert len(bot.client.sent) == 0
    assert any("静默自动重登成功" in r.getMessage() for r in caplog.records)


# ---- A3：失败 → 群恰 1 条含原因+自动恢复，私聊 0 ------------------------------
def test_18a3_failure_notifies_group_once(tmp_path):
    bot = _bot(tmp_path)
    bot.s["feishu"]["allowed_chats"] = ["oc_main"]   # 14:04 口径：业务群，不是验证码群
    bot._probe_once = lambda eid: False
    bot._probe_and_notify("x1", bot._offline_notified, 1000.0)   # 静默启动
    st = bot.relogin.running["x1"]
    Path(st["result"]).write_text(
        json.dumps({"ok": False, "reason": "需人脸扫码", "steps": []}), encoding="utf-8")
    bot.relogin._pid_alive = lambda pid: False
    bot._settle_relogin("x1", bot._offline_notified, now=1010.0)
    assert len(bot.client.sent) == 1
    rid = bot.client.sent[0][1]
    text = bot.client.sent[0][2]
    assert rid == "oc_main", "发业务群，验证码群不收通知"
    assert "自动重登失败" in text and "需人脸扫码" in text
    assert "自动恢复" in text and "不用回复" in text
    assert "x1" in bot._offline_notified, "失败盖戳（60 分钟窗口）"


# ---- A4：失败后重试成功 → 补「已恢复」；无在途成功 → 0 条 --------------------
def test_18a4_recovered_after_failure(tmp_path):
    bot = _bot(tmp_path)
    bot._probe_once = lambda eid: False
    f = bot._relogin_fakes
    # 第一次：失败 → 群 1 条
    f.alive = False
    bot._probe_and_notify("x1", bot._offline_notified, 1000.0)   # 启动失败 → blocked 1 条
    assert len(bot.client.sent) == 1
    notified = bot._offline_notified
    # 失败路径直接造一个失败 settle（走 _settle 的 failed 分支）
    bot.relogin.running["x1"] = {"pid": 1, "result": str(tmp_path / "r.json"), "started_at": 999.0}
    Path(bot.relogin.running["x1"]["result"]).write_text(
        json.dumps({"ok": False, "reason": "x", "steps": []}), encoding="utf-8")
    bot._settle_relogin("x1", notified, now=1010.0)
    assert len(bot.client.sent) == 2
    # 第二次：成功 → 复探在线 → 补「已恢复」恰 1 条
    bot._probe_once = lambda eid: True
    bot.relogin.running["x1"] = {"pid": 2, "result": str(tmp_path / "r2.json"), "started_at": 1020.0}
    Path(bot.relogin.running["x1"]["result"]).write_text(
        json.dumps({"ok": True, "reason": "", "steps": []}), encoding="utf-8")
    bot._settle_relogin("x1", notified, now=1030.0)
    assert len(bot.client.sent) == 3 and "已自动重登成功" in bot.client.sent[2][2]
    assert "x1" not in notified


def test_18a4b_ok_without_pending_stays_silent(tmp_path):
    bot = _bot(tmp_path)
    bot._probe_once = lambda eid: True           # 复探在线
    notified = bot._offline_notified          # 无任何在途通知
    bot.relogin.running["x1"] = {"pid": 3, "result": str(tmp_path / "r3.json"), "started_at": 900.0}
    Path(bot.relogin.running["x1"]["result"]).write_text(
        json.dumps({"ok": True, "reason": "", "steps": []}), encoding="utf-8")
    bot._settle_relogin("x1", notified, now=1000.0)
    assert len(bot.client.sent) == 0


# ---- A5：配置开关 ------------------------------------------------------------
def test_18a5_notify_p2p_default_false_and_bool_gate():
    assert C.DEFAULTS["feishu"]["notify_offline_p2p"] is False
    with pytest.raises(C.ConfigError):
        C.validate_settings(C._deep_merge(C.DEFAULTS, {"entities": [ENTITY],
                                                       "feishu": {"notify_offline_p2p": "false"}}))
    C.validate_settings(C._deep_merge(C.DEFAULTS, {"entities": [ENTITY],
                                                   "feishu": {"notify_offline_p2p": True}}))  # 不抛


def test_18a5b_switch_off_keeps_plain(tmp_path):
    bot = _bot(tmp_path, {"auto_relogin": False})
    bot._probe_once = lambda eid: False
    bot._probe_and_notify("x1", bot._offline_notified, 1000.0)
    assert len(bot.client.sent) == 1 and "不会自动重登" in bot.client.sent[0][2]


# ---- A6：原因码 decide() ------------------------------------------------------
def test_18a6_decide_codes(tmp_path):
    f = _Fakes(alive=True)
    rl = _arl(tmp_path, f)
    assert rl.decide("x1", T0)[:2] == (True, "") and rl.decide("x1", T0)[2] == "ok"
    rl2 = _arl(tmp_path, _Fakes(), auto_relogin=False)
    assert rl2.decide("x1", T0)[2] == "off"
    rl3 = _arl(tmp_path, _Fakes())
    rl3.last_done["x1"] = T0 - 300
    assert rl3.decide("x1", T0)[2] == "debounce"      # 瞬态
    rl4 = _arl(tmp_path, _Fakes())
    rl4.done_count_hour["x1"] = [T0 - 60, T0 - 120]
    allow, why, code = rl4.decide("x1", T0)
    assert code == "hour_gate" and not allow          # 需告知
    rl4b = _arl(tmp_path, _Fakes())
    allow, why, code = rl4b.decide("x1", T0, skip_probe=True)
    assert code == "busy"                              # 瞬态
    rl5 = _arl(tmp_path, _Fakes())
    import copy
    s5 = copy.deepcopy(rl5.s)
    s5["login"]["code_chat_id"] = ""
    rl5.s = s5
    assert rl5.decide("x1", T0)[2] == "no_code_chat"   # 需告知


def test_18a6b_hour_gate_notifies_once_per_hour(tmp_path, caplog):
    """小时闸拦截 → 群 1 条；60 分钟内不重发。"""
    import logging
    caplog.set_level(logging.INFO)
    bot = _bot(tmp_path, {"auto_relogin_max_per_hour": 1})
    import time as _t
    bot.relogin.done_count_hour["x1"] = [_t.time() - 60, _t.time() - 120]   # 已 2 次/小时（闸住）
    bot._probe_once = lambda eid: False
    bot._probe_and_notify("x1", bot._offline_notified, 1000.0)
    assert len(bot.client.sent) == 1 and "未启动自动重登" in bot.client.sent[0][2], \
        bot.client.sent
    bot._probe_and_notify("x1", bot._offline_notified, 1000.0 + 600)   # not fresh 静默
    assert len(bot.client.sent) == 1


# ---- A7：通知群次序 ----------------------------------------------------------
def test_18a7_chat_order_allowed_chats_first(tmp_path):
    s = _settings(tmp_path)
    s["feishu"]["allowed_chats"] = ["oc_allowed"]
    bot = LN.InvoiceBot(s, ledger=None, client=_FakeFeishu18(), dry_run=True)
    bot.notify_offline("x1", reason="r", offline_stage="failed")
    assert [c[1] for c in bot.client.sent] == ["oc_allowed"]


def test_18a7b_seen_groups_exclude_code_chat(tmp_path):
    """用户 12-07 14:04：验证码接收中心只读——allowed_chats 空 → 发见过的业务群，
    排除 code_chat_id，code_chat_id 不再兜底。"""
    s = _settings(tmp_path)
    s["feishu"]["allowed_chats"] = []
    s["login"]["code_chat_id"] = "oc_code"          # 旧口径会拿它兜底——必须不发
    bot = LN.InvoiceBot(s, ledger=None, client=_FakeFeishu18(), dry_run=True)
    bot._seen_group_chats = {"oc_code", "oc_biz1", "oc_biz2"}
    bot.notify_offline("x1", reason="r", offline_stage="failed")
    got = sorted(c[1] for c in bot.client.sent)
    assert got == ["oc_biz1", "oc_biz2"], f"必须排除验证码群: {got}"
    assert "oc_code" not in got


def test_18a7c_only_code_chat_known_means_zero_send(tmp_path):
    """硬红线：_known_group_chats 只含 code_chat_id → 零发送、零异常。"""
    s = _settings(tmp_path)
    s["feishu"]["allowed_chats"] = []
    s["login"]["code_chat_id"] = "oc_code"
    bot = LN.InvoiceBot(s, ledger=None, client=_FakeFeishu18(), dry_run=True)
    bot._seen_group_chats = {"oc_code"}
    bot.notify_offline("x1", reason="r", offline_stage="plain")   # 不抛
    assert bot.client.sent == [], "验证码群永不被通知"


def test_18a7d_allowed_chats_filtered_by_code_chat(tmp_path):
    """循环内也跳过：allowed_chats 里混进 code_chat_id → 跳过不发。"""
    s = _settings(tmp_path)
    s["feishu"]["allowed_chats"] = ["oc_code", "oc_main"]
    s["login"]["code_chat_id"] = "oc_code"
    bot = LN.InvoiceBot(s, ledger=None, client=_FakeFeishu18(), dry_run=True)
    bot.notify_offline("x1", reason="r", offline_stage="plain")
    assert [c[1] for c in bot.client.sent] == ["oc_main"]


class _FakeFeishu18:
    def __init__(self):
        self.sent = []
        self.bitable = {}

    def send_text(self, rid, text, receive_id_type="chat_id"):
        self.sent.append((receive_id_type, rid, text))

    def send_image(self, *a, **k): return None

    def send_file(self, *a, **k): return None

    def reply_text(self, *a, **k): return None

    def bitable_upsert(self, *a, **k): return None
