# -*- coding: utf-8 -*-
"""W-QueueLock 忙碌提示（用户 12-11 12:3x 拍板；任务书 docs/W-QueueLock-*.md）。

只加提示不改流程：忙碌登记卡片排队版、开工通知、点选/取码求助带短号与申请人、
开关 feishu.queue_notice（默认 true，关=现状文案）。串行/进程锁/取消/Y 门不动。
用户拍板：不做「进度」指令（§3 的 G/H/I 不实现）。
"""
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from bot import config as C
from bot import intake_feishu as IF
from bot import listener as LI
from bot import captcha_human as CH

REQ = ("@_user_1 开票\n主体：甲公司\n票类：普票\n"
       "购买方：珠海甲科技有限公司\n税号：91440400MA7FFFFFFF\n"
       "明细：运输服务|1|10000|6%\n含税：否")


def _mk_intake(tmp_path, monkeypatch, *, queue_info=None, queue_notice=True):
    s = C._deep_merge(C.DEFAULTS, {
        "feishu": {"allowed_users": ["ou_app"], "approvers": ["ou_fin"],
                   "queue_notice": queue_notice},
        "bitable": {"enabled": False}})
    s["entities"] = [{"entity_id": "x1", "name": "甲公司", "tax_id": "91440400X0000001X",
                      "person_id": "p1", "username": "u", "password_key": "k",
                      "default_invoice_type": "general"}]
    s["natural_persons"] = [{"person_id": "p1", "name": "甲", "username": "u",
                             "password_key": "k"}]
    s["paths"]["data_dir"] = str(tmp_path / "data")
    from bot.ledger import Ledger
    led = Ledger(tmp_path / "ledger.jsonl")

    class _C:
        def send_text(self, *a, **k): pass
        def reply_text(self, *a, **k): pass
        def send_image(self, *a, **k): pass
        def bitable_upsert(self, *a, **k): raise AssertionError("bitable disabled")
    enqueued = []
    intake = IF.Intake(s, led, _C(), seen=None,
                       on_confirmed=enqueued.append, queue_info=queue_info)
    monkeypatch.setattr(IF, "format_group_template", lambda s: "模板占位")
    return intake, led, enqueued


def _group(text):
    return IF.Incoming("m1", "oc_chat", "group", text, "ou_app",
                       [("@_user_1", "ou_bot", "王工")])


# ---- 1/2/3：登记卡片空闲/忙碌分版 ----

def test_1_idle_card(tmp_path, monkeypatch):
    qi = {"current": None, "ahead": 0}
    intake, led, _ = _mk_intake(tmp_path, monkeypatch, queue_info=lambda: qi)
    card = intake.handle(_group(REQ))[0].text
    assert "已受理，马上开始填票" in card
    assert "排队中" not in card


def test_2_busy_card(tmp_path, monkeypatch):
    qi = {"current": "0001", "ahead": 2}
    intake, led, _ = _mk_intake(tmp_path, monkeypatch, queue_info=lambda: qi)
    card = intake.handle(_group(REQ))[0].text
    assert "已受理，排队中" in card
    assert "正在处理 0001" in card
    assert "你前面还有 2 单" in card
    assert "不要重复发送" in card


def test_3_busy_no_ahead_omits_sentence(tmp_path, monkeypatch):
    qi = {"current": "0001", "ahead": 0}
    intake, led, _ = _mk_intake(tmp_path, monkeypatch, queue_info=lambda: qi)
    card = intake.handle(_group(REQ))[0].text
    assert "已受理，排队中。机器人正在处理 0001。" in card   # N=0 整句省略
    assert "前面还有" not in card


# ---- 4：开工通知 ----

def test_4_start_notice(tmp_path, monkeypatch, capsys):
    s = C._deep_merge(C.DEFAULTS, {"bitable": {"enabled": False}})
    s["paths"]["data_dir"] = str(tmp_path / "data")
    s["entities"] = [{"entity_id": "x1", "name": "甲公司", "tax_id": "91440400X0000001X",
                      "person_id": "p1", "username": "u", "password_key": "k"}]
    s["natural_persons"] = [{"person_id": "p1", "username": "u", "password_key": "k"}]
    led_rec = {"request_id": "INV-20261211-0001", "status": "confirmed",
               "entity_id": "x1", "applicant_name": "王工"}
    b = LI.InvoiceBot.__new__(LI.InvoiceBot)
    b.s = s
    b.dry_run = False

    class _Led:
        def get(self, rid):
            return dict(led_rec)
    b.ledger = _Led()
    sent = []
    b._safe_send = lambda rid, text, **k: sent.append(text)
    monkeypatch.setattr(C, "get_entity", lambda st, eid: {"entity_id": "x1", "name": "甲公司"})
    monkeypatch.setattr(LI, "run_blue_invoice", lambda *a, **k: dict(led_rec, status="failed"))
    b.intake = SimpleNamespace(waiters=[])
    b.client = SimpleNamespace(send_text=lambda *a, **k: None)
    try:
        b._run_one("INV-20261211-0001")
    except Exception:
        pass  # 走到 run 之后的任意收尾都行，只钉开工通知
    assert any("开始处理 001（王工的申请），填好发预览。" in t for t in sent)


# ---- 5：点选求助首行带短号与申请人 ----

def test_5_captcha_head_line():
    line = CH.current_head_line.__doc__ and None
    ctx = {"short": "0002", "applicant_name": "王工"}
    old = CH._listener_ctx
    CH._listener_ctx = dict(old or {}, **ctx)
    try:
        assert CH.current_head_line() == "【0002 · 王工的申请】"
    finally:
        CH._listener_ctx = old
    src = CH.FIRST_TEXT
    assert "需要你帮忙点验证码" in src and "空格可有可无" in src
    import inspect
    from bot import captcha_human as CHm
    src_r = inspect.getsource(CHm.assist_round)
    assert "current_head_line()" in src_r        # ask 的 prompt 首行 = D 文案


# ---- 6：取码求助带短号/申请人/主体名 ----

def test_6_sms_texts():
    import inspect
    from bot import listener as LI
    src = inspect.getsource(LI.InvoiceBot._make_code_provider)
    assert "applicant_name" in src and "的申请 ·" in src      # E 文案头
    assert "群取码不可用" in src


# ---- 8：开关关 = 现状文案 ----

def test_8_switch_off_uses_old_text(tmp_path, monkeypatch):
    qi = {"current": "0001", "ahead": 2}
    intake, led, _ = _mk_intake(tmp_path, monkeypatch,
                                queue_info=lambda: qi, queue_notice=False)
    card = intake.handle(_group(REQ))[0].text
    assert "已受理，开始自动填票（约 1–2 分钟" in card          # 现状文案逐字
    assert "排队中" not in card


# ---- 9/10：串行与取消不变（回归钉） ----

def test_9_queue_info_reads_queue(tmp_path):
    """queue_info 只读 q.queue，长度随入队变化（锁内读取钉在实现里）。"""
    import queue as Q
    b = LI.InvoiceBot.__new__(LI.InvoiceBot)
    b.current = "INV-20261211-0001"
    b.q = Q.Queue()
    st = b.queue_info()
    assert st == {"current": "001", "ahead": 0}
    b.q.put("INV-20261211-0002")
    b.q.put("INV-20261211-0003")
    st = b.queue_info()
    assert st["ahead"] == 2 and st["current"] == "001"
    src = inspect_src()
    assert "self.q.mutex" in src              # 读内部属性持 mutex


def inspect_src():
    import inspect
    from bot import listener as LI
    return inspect.getsource(LI.InvoiceBot.queue_info)


# ---- 接线钉：Intake 注入 queue_info + 申请落 applicant_name ----

def test_wiring_pins():
    import inspect
    src_init = inspect.getsource(IF.Intake.__init__)
    assert "queue_info" in src_init
    src_create = inspect.getsource(IF.Intake._parse_and_create)
    assert "applicant_name" in src_create
    src_bot = inspect.getsource(LI.InvoiceBot.__init__)
    assert "queue_info=lambda: self.queue_info()" in src_bot
    src_run = inspect.getsource(LI.InvoiceBot._run_one)
    assert src_run.index("update_listener_context") < src_run.index("_preflight_local(rec)")
    assert "开始处理" in src_run
