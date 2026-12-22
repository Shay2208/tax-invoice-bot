# -*- coding: utf-8 -*-
"""W-CONFIRM-REMOVE 取消确认环节（用户 12-11 00:0x 拍板；任务书 docs/W-CONFIRM-REMOVE-*.md）。

三项：① 建单即入队（parsed→confirmed 一气呵成，on_confirmed 恰一次）；② 回「确认」= 引导语
零迁移；③ parsed 超时提醒关闭；④ 本地预检不过 → failed 不登录（run_blue_invoice 0 次）；
⑤ stop_after_pass 两态（true 停短信步前 / false 通过即继续登录）；⑥ 文案钉死。
全替身，不发真实 DM、不碰 9222。
"""
import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from bot import config as C
from bot import captcha_human as CH
from bot import intake_feishu as IF
from bot import listener as LI

REQ = """开票
主体：甲公司
票类：普票
购买方：珠海甲科技有限公司
税号：91440400MA7FFFFFFF
明细：运输服务|1|10000|6%
含税：否"""


def _mk_intake(tmp_path, monkeypatch, *, confirm_required=False, entries=None):
    s = C._deep_merge(C.DEFAULTS, {
        "feishu": {"allowed_users": ["ou_app"], "approvers": ["ou_fin"],
                   "confirm_required": confirm_required},
        "bitable": {"enabled": False},
    })
    s["entities"] = [{"entity_id": "x1", "name": "甲公司", "tax_id": "91440400X0000001X",
                      "person_id": "p1", "username": "u", "password_key": "k",
                      "default_invoice_type": "general"}]
    s["natural_persons"] = [{"person_id": "p1", "name": "甲", "username": "u",
                             "password_key": "k"}]
    s["paths"]["data_dir"] = str(tmp_path / "data")
    from bot.ledger import Ledger
    led = Ledger(tmp_path / "ledger.jsonl")

    class _C:
        def __init__(self):
            self.texts = []

        def send_text(self, rid, text, receive_id_type="chat_id"):
            self.texts.append((rid, text))

        def reply_text(self, mid, text, *a, **k):
            self.texts.append((mid, text))

        def send_image(self, *a, **k):
            pass

        def upload_image(self, p):
            return "i"

        def upload_file(self, p, file_type="pdf"):
            return "f"

        def bitable_upsert(self, *a, **k):
            raise AssertionError("bitable disabled")
    client = _C()
    enqueued = []
    intake = IF.Intake(s, led, client, seen=None, on_confirmed=enqueued.append)
    monkeypatch.setattr(IF, "format_group_template", lambda s: "模板占位")
    return intake, led, client, enqueued, s


def _group(text):
    return IF.Incoming("m1", "oc_chat", "group", text, "ou_app",
                       [("@_user_1", "ou_bot", "自动开票机器人")])


def _short(rid):
    return IF.Intake.short_id(rid)


# ---- ① 建单即入队 ----

def test_1_create_auto_confirms_and_enqueues(tmp_path, monkeypatch):
    intake, led, client, enqueued, s = _mk_intake(tmp_path, monkeypatch)
    replies = intake.handle(_group(REQ))
    recs = led.list()
    assert len(recs) == 1
    rec = recs[0]
    assert rec["status"] == "confirmed"                    # 不停在 parsed
    assert rec.get("note") == "auto-confirmed"
    assert not rec.get("confirmed_by")                     # confirmed_by 留空
    assert enqueued == [rec["request_id"]]                 # on_confirmed 恰一次
    # 登记卡片新文案：不再出现「确认」指引
    card = replies[0].text
    assert "已受理，马上开始填票" in card
    assert "confirm_keyword" not in card and "下一步：回复「@自动开票机器人 确认」" not in card
    assert "取消" in card and "填票开始前有效" in card


def test_1b_rollback_switch_keeps_old_flow(tmp_path, monkeypatch):
    """回滚开关 feishu.confirm_required=true → 回到「等确认」（parsed 不入队）。"""
    intake, led, client, enqueued, s = _mk_intake(tmp_path, monkeypatch,
                                                  confirm_required=True)
    intake.handle(_group(REQ))
    recs = led.list()
    assert recs[0]["status"] == "parsed" and enqueued == []


# ---- ② 回「确认」= 引导语零迁移 ----

def test_2_confirm_command_guide_only(tmp_path, monkeypatch):
    intake, led, client, enqueued, s = _mk_intake(tmp_path, monkeypatch)
    intake.handle(_group(REQ))
    rid = led.list()[0]["request_id"]
    short = _short(rid)
    before = led.get(rid)["status"]
    replies = intake.handle(_group(f"@_user_1 确认 {short}"))
    text = replies[0].text
    assert "自动开始，不用回确认" in text and f"取消 {short}" in text
    assert led.get(rid)["status"] == before                # 零迁移
    assert enqueued == [rid]                               # 没有二次入队


# ---- ③ parsed 超时提醒关闭 ----

def test_3_parsed_remind_off(tmp_path, monkeypatch):
    from bot.listener import InvoiceBot
    s = C._deep_merge(C.DEFAULTS, {})
    s["paths"]["data_dir"] = str(tmp_path / "data")
    b = InvoiceBot.__new__(InvoiceBot)
    b.s = s
    b.ledger = SimpleNamespace(list=lambda status=None: [{
        "request_id": "INV-20261211-001", "status": "parsed",
        "created_at": "2020-01-01T00:00:00+08:00"}])
    b._safe_send = lambda rid, text, **k: (_ for _ in ()).throw(
        AssertionError("parsed 超时提醒应关闭"))
    assert b._remind_unconfirmed_parsed() == 0


# ---- ④ 本地预检 ----

def test_4_preflight_blocks_without_login(tmp_path, monkeypatch):
    s = C._deep_merge(C.DEFAULTS, {})
    s["paths"]["data_dir"] = str(tmp_path / "data")
    b = LI.InvoiceBot.__new__(LI.InvoiceBot)
    b.s = s
    b.dry_run = False
    sent = []
    rec = {"request_id": "INV-20261211-002", "status": "confirmed",
           "entity_id": "x1",
           "buyer": {"name": "", "tax_id": ""},
           "lines": [], "total_with_tax": 0}
    transitions = []

    class _Led:
        def transition(self, rid, to, **kw):
            transitions.append((rid, to, kw))
            return dict(rec, status=to)

        def get(self, rid):
            return dict(rec, status="failed")

    b.ledger = _Led()
    b._safe_send = lambda rid, text, **k: sent.append(text)
    errs = b._preflight_local(rec)
    assert errs and any("购买方名称" in e for e in errs)
    # 接线钉：预检在 run_blue_invoice 之前；未过 → 落 failed（不登录）+ 通知
    import inspect
    src = inspect.getsource(LI.InvoiceBot._run_one)
    assert "_preflight_local" in src
    p_pre = src.index("_preflight_local(rec)")
    p_run = src.index("run_blue_invoice(self.s")
    p_fail = src.index('self.ledger.transition(request_id, "failed"')
    assert p_pre < p_fail < p_run, "预检失败必须先落 failed、且都发生在 run_blue_invoice 之前"
    # 失败通知文案（不登录也要说清「没有登录税局」）
    assert "没有登录税局" in src


def test_4b_preflight_item_name(tmp_path, monkeypatch):
    """items 文件存在时：项目名对不上 → 预检报错（相近候选提示）。"""
    s = C._deep_merge(C.DEFAULTS, {})
    s["paths"]["data_dir"] = str(tmp_path / "data")
    b = LI.InvoiceBot.__new__(LI.InvoiceBot)
    b.s = s
    rec = {"request_id": "R", "entity_id": "x1",
           "buyer": {"name": "甲", "tax_id": "91440400X0000001X"},
           "lines": [{"name": "不存在的项目名"}], "total_with_tax": 100}
    monkeypatch.setattr(C, "get_entity", lambda st, eid: {
        "entity_id": "x1", "name": "甲公司"})
    from bot import items_scan as IS
    monkeypatch.setattr(IS, "_existing_entries",
                        lambda st, ent: [{"name": "运输服务"}])
    errs = b._preflight_local(rec)
    assert any("不存在的项目名" in e for e in errs)
    # 名称是子串命中 → 通过
    rec2 = dict(rec, lines=[{"name": "运输服务（市区）"}])
    assert b._preflight_local(rec2) == []


# ---- ⑤ stop_after_pass 两态 ----

def _mk_sess(monkeypatch, s, outcome):
    from bot import tax_session as TS
    sess = TS.TaxSession.__new__(TS.TaxSession)
    sess.settings = s
    sess.tax = s["tax"]
    sess.entity = {"entity_id": "x1", "person_id": "p1"}
    sess.page = None
    sess._captcha_assist_ask = lambda *a, **k: "1 2 3 4"
    sess.abort_logins = []
    sess.abort_login = lambda: sess.abort_logins.append(1)
    import bot.captcha_human as CH
    monkeypatch.setattr(CH, "assist_round", lambda *a, **k: outcome)
    from bot import captcha_click as CC
    monkeypatch.setattr(CC, "captcha_selectors", lambda st: {})
    return sess


def test_5_stop_after_pass_true_stops(monkeypatch, tmp_path):
    s = C._deep_merge(C.DEFAULTS, {"tax": {
        "captcha_human_assist_stop_after_pass": True}})
    s["feishu"] = dict(s.get("feishu") or {}, app_id="cli", app_secret_key="k")
    from bot import tax_session as TS
    sess = _mk_sess(monkeypatch, s, "passed")
    r = sess._captcha_human_assist(_res5())
    assert r is not None and r.ok is False and r.assist_stopped is True
    assert sess.abort_logins == [1]                        # 演练口径：收口退出


def test_5b_stop_after_pass_false_continues(monkeypatch, tmp_path):
    """生产口径（默认 false）：通过 → captcha_human_passed=True 返回 None，
    不 abort——调用方继续主循环进 sms 分支。"""
    s = C._deep_merge(C.DEFAULTS, {})                      # stop_after_pass 缺省 false
    s["feishu"] = dict(s.get("feishu") or {}, app_id="cli", app_secret_key="k")
    from bot import tax_session as TS
    sess = _mk_sess(monkeypatch, s, "passed")
    res = _res5()
    r = sess._captcha_human_assist(res)
    assert r is None                                       # 未收口
    assert getattr(res, "captcha_human_passed", False) is True
    assert sess.abort_logins == []                         # 绝不 abort
    assert any("continue to sms" in x for x in res.steps)
    src_ok = True


def _res5():
    return SimpleNamespace(steps=[], captcha_machine_clicks=[{"x": 1}] * 4,
                           captcha_refresh_index=0)


# ---- ⑥ 文案钉死（任务书 §3） ----

def test_6_captcha_texts():
    assert "需要你帮忙点验证码" in CH.FIRST_TEXT
    assert "图的上半是题面 4 个字" in CH.FIRST_TEXT
    assert "空格可有可无" in CH.FIRST_TEXT and "{n} 秒内有效" in CH.FIRST_TEXT
    assert CH.INVALID_TEXT.startswith("没看懂：请回复 4 个编号")
    assert CH.PASS_TEXT == "点选已通过，机器人继续登录。谢谢！"
    assert "不发送验证码" in CH.PASS_TEXT_STOP
    assert "已自动换一张" in CH.FEW_TEXT


def test_6b_listener_texts():
    import inspect
    src = inspect.getsource(LI.InvoiceBot._run_one)
    assert "票面已填好，请**财务**核对" in src
    assert "这张单没有开出来，可修正后重新申请" in src
    src_card = inspect.getsource(IF.Intake._register_reply)
    assert "已受理，马上开始填票" in src_card
    src_confirm = inspect.getsource(IF.Intake._confirm)
    assert "不用回确认" in src_confirm


# ---- ⑧ intake 端到端钉：assist 等待期数字群消息不触发申请解析（复核 ⚠2） ----

def test_8_waiter_consumes_digits_before_parse(tmp_path, monkeypatch):
    """端到端：SequenceWaiter 挂 intake.waiters 后，等待期群里来「@机器人 1 5 4 2」
    → 等待器消费（intake 先喂等待器），不触发申请解析（ledger 不新增、
    无「申请没通过校验」误报）；非等待期同形数字消息照旧按申请解析报错。"""
    intake, led, client, enqueued, s = _mk_intake(tmp_path, monkeypatch)
    w = CH.SequenceWaiter(60, ["ou_app"], chat_id="oc_chat")
    intake.waiters.append(w)
    n_before = len(led.list())
    replies = intake.handle(IF.Incoming(
        "m-wait", "oc_chat", "group", "@_user_1 1 5 4 2", "ou_app",
        [("@_user_1", "ou_bot", "自动开票机器人")]))
    assert w.value == "1 5 4 2"                            # 等待器消费
    assert w not in intake.waiters                         # 消费后移出
    assert len(led.list()) == n_before                     # 不建新单（没触发解析）
    assert not any("没通过校验" in t for _, t in client.texts)   # 无误报
    # 等待器已移出：同形数字消息回到申请解析路径（报「没通过校验」而非静默）
    replies2 = intake.handle(IF.Incoming(
        "m-after", "oc_chat", "group", "@_user_1 9 9 9 9", "ou_app",
        [("@_user_1", "ou_bot", "自动开票机器人")]))
    assert any("没通过校验" in r.text for r in replies2)


# ---- ⑨ reset 重跑路径（含税单紧急修复配套） ----

def test_9_enqueue_marks_and_orphan_sweep(tmp_path, monkeypatch):
    """enqueue 打 queued_once 标记；孤儿 confirmed（跨进程 reset/confirm 落下的）
    由清扫捡起入队；已标记的不重复入队。"""
    s = C._deep_merge(C.DEFAULTS, {})
    s["paths"]["data_dir"] = str(tmp_path / "data")
    from bot.ledger import Ledger
    led = Ledger(tmp_path / "ledger.jsonl")
    led.create({"request_id": "INV-20261211-0009", "status": "confirmed",
                "entity_id": "x1", "chat_id": "oc"})
    b = LI.InvoiceBot.__new__(LI.InvoiceBot)
    b.s = s
    b.ledger = led
    b.q = __import__("queue").Queue()
    b.enqueued = []
    b.enqueue = lambda rid: (b.enqueued.append(rid),
                             led.update(rid, queued_once=True))
    out = b._enqueue_orphan_confirmed()
    assert out == ["INV-20261211-0009"]
    assert led.get("INV-20261211-0009").get("queued_once") is True
    assert b._enqueue_orphan_confirmed() == []             # 已标记不重复入队


def test_9b_cmd_reset_auto_requeues(tmp_path, monkeypatch, capsys):
    """新流程：reset 后自动转 confirmed（auto-confirmed (post-reset)），孤儿清扫会捡起；
    回滚态（confirm_required=true）保持旧行为（停 parsed 等人工 confirm）。"""
    import runner as R
    from bot.ledger import Ledger, LedgerError
    for confirm_required in (False, True):
        tt = tmp_path / f"d-{int(confirm_required)}"
        s = C._deep_merge(C.DEFAULTS, {
            "feishu": {"confirm_required": confirm_required},
            "bitable": {"enabled": False}})
        s["paths"]["data_dir"] = str(tt / "data")
        led = Ledger(tt / "ledger.jsonl")
        led.create({"request_id": "INV-20261211-0010", "entity_id": "x1",
                    "status": "confirmed"})
        led.transition("INV-20261211-0010", "failed")
        monkeypatch.setattr(R.C, "load_settings", lambda p=None, _s=s: _s)
        monkeypatch.setattr(R.C, "ledger_path", lambda st: tt / "ledger.jsonl")
        monkeypatch.setattr(R, "_ledger_and_settings", lambda a: (s, led))
        args = SimpleNamespace(request_id="INV-20261211-0010", settings=None)
        rc = R.cmd_reset(args)
        out = capsys.readouterr().out
        rec = led.get("INV-20261211-0010")
        if not confirm_required:
            assert rc == 0 and rec["status"] == "confirmed"
            assert "自动续跑" in out
            assert rec.get("note") == "auto-confirmed (post-reset)"
        else:
            assert rc == 0 and rec["status"] == "parsed"
            assert "confirm" in out


# ---- ⑩ 含税行金额读回改监控行价税合计（真单 INV-20261211-0001 紧急修复） ----

def test_10_incl_tax_amount_readback():
    """含税单（单价含税=True）：税局把填入金额异步拆分为金额+税额、拆分时机不定且
    可能只完成一半——含税行**不做行级比对**（行字段是过时值）；权威校验 =
    票面级「价税合计（小写）」，且读回走 _read_totals_settled 轮询等拆分完成。
    （行为级：对 _fill_lines 的行校验段难以脱离浏览器驱动，用源码钉 + 口径函数式复算。）"""
    import inspect
    from decimal import Decimal
    from bot import tax_blue as TB
    src = inspect.getsource(TB)
    assert "页面价税合计（金额" not in src              # 含税行级比对已删除
    assert "_read_totals_settled" in src                # 权威读回走 settle 轮询
    seg = src[src.index('def _read_totals_settled'):]
    assert "total_with_tax" in seg and "return totals" in seg
    # 不含税分支仍在（回归保护）
    assert "单价含税=False" in src
    # 口径复算（真单 INV-20261211-0001 数字，6% 含税 9400 → 拆分 8867.92 + 532.08）：
    # 拆分后「金额+税额」== 预期含税额（settle 后票面合计应为 9400 → 通过）
    from decimal import Decimal as D
    want = D("9400.00")
    assert abs((D("8867.92") + D("532.08")) - want) <= D("0.05")
    # 拆分前的过时显示形态（金额 9400 + 税额 532.08 = 9932.08）正是被修的误判来源
    assert abs((D("9400.00") + D("532.08")) - want) > D("0.05")


# ---- 配置校验 ----

def test_7_stop_after_pass_config():
    from bot.config import ConfigError
    with pytest.raises(ConfigError):
        C.validate_settings(C._deep_merge(C.DEFAULTS, {
            "tax": {"captcha_human_assist_stop_after_pass": "false"},
            "entities": [{"entity_id": "x", "name": "甲", "tax_id": "91440400X0000001X",
                          "person_id": "p1", "username": "u", "password_key": "k"}],
            "natural_persons": [{"person_id": "p1", "username": "u", "password_key": "k"}]}))
