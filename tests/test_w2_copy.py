"""W2 回归：四条消息大白话文案 + @机器人 + 截止时刻 + 超时 note 可区分（方案 §2A/§3/h2/h5）。

依据《docs/人性化改进方案-20261202.md》§3.2 与 Chief 派单：
  ① 登记卡片 / ② 确认回复：明写「@bot 确认」且说明不带 @ 收不到；确认≠开票；硬闸两态动态
  ③ 等待复核：财务、@bot Y/N、截止 HH:MM:SS、硬闸两态、超时后果
  ④ 超时取消群消息 vs N 拒绝：note 可区分（h2），超时文案说清后果
  ⑤ 失败消息：不出现裸 runner.py 指引（只留管理员括号）
  h5 验证码消息：指明私聊【bot】+ 入口
"""
from __future__ import annotations

import re
from types import SimpleNamespace

from bot import config as C
from bot.intake_feishu import Incoming, Intake
from bot.ledger import Ledger

ENTITY = {"entity_id": "x1", "name": "示例物流有限公司",
          "tax_id": "91440400MADEMO0001", "username": "u", "password_key": "k",
          "is_default": True, "items": ["运输服务"], "finance_open_ids": ["ou_fin"]}
REQ = ("@_user_1 开票\n购买方：示例商贸有限公司\n税号：91110000MA01ABCD1X\n"
       "明细：运输服务|1|10000|9%")


class FakeClient:
    def __init__(self):
        self.sent = []

    def send_text(self, rid, text, receive_id_type="chat_id"):
        self.sent.append((receive_id_type, rid, text))

    def reply_text(self, mid, text):
        self.sent.append(("reply", mid, text))

    def send_image(self, *a, **k):
        pass

    def bitable_upsert(self, *a, **k):
        raise AssertionError("bitable disabled, must not be called")


def _mk(tmp_path, allow_real_issue=False):
    s = C._deep_merge(C.DEFAULTS, {
        "entities": [ENTITY],
        "feishu": {"allowed_users": ["ou_fin"], "approvers": ["ou_fin"],
                   "user_entity_defaults": {"ou_fin": "x1"}},
        "bitable": {"enabled": False},
        "tax": {"allow_real_issue": allow_real_issue},
    })
    ledger = Ledger(tmp_path / "ledger.jsonl")
    intake = Intake(s, ledger, FakeClient(), seen=None, on_confirmed=lambda rid: None)
    return intake, ledger, s


def _group(text):
    return Incoming("m1", "oc_chat", "group", text, "ou_app",
                    [("@_user_1", "ou_bot", "自动开票机器人")])


# ---- ① 登记卡片 ------------------------------------------------------------

def test_register_card_mentions_bot_and_safety(tmp_path):
    """W-CONFIRM-REMOVE：登记卡片改新流程文案——建单即开跑，Y 是唯一真开闸门。"""
    intake, ledger, s = _mk(tmp_path)
    replies = intake.handle(_group(REQ))
    text = replies[0].text
    assert "已受理，马上开始填票" in text, "新流程要写明自动开始"
    assert "@自动开票机器人 Y" in text, "Y 指令要明写带 @"
    assert "财务" in text, "Y 只认财务要写明"
    assert "真实开具" in text or "禁止真开" in text, "硬闸状态要写明"
    assert "取消" in text and "填票开始前有效" in text, "撤销窗口要写明"


def test_register_card_gate_open_wording_differs(tmp_path):
    intake, ledger, s = _mk(tmp_path, allow_real_issue=True)
    text = intake.handle(_group(REQ))[0].text
    assert "真实开具" in text, "硬闸开启态文案必须不同（V3）"
    assert "禁止真开" not in text


# ---- ② 回「确认」= 引导语（W-CONFIRM-REMOVE）------------------------------

def test_confirm_reply_says_no_invoice_and_financial_only(tmp_path):
    intake, ledger, s = _mk(tmp_path)
    intake.handle(_group(REQ))
    rid = ledger.list()[0]["request_id"]
    replies = intake.handle(_group("@_user_1 确认"))
    text = replies[0].text
    assert "自动开始，不用回确认" in text, "引导语要说明现在是自动流程"
    assert "取消" in text
    assert ledger.get(rid)["status"] == "confirmed"        # 引导语零迁移


# ---- ③ 等待复核（listener.approve 闭包）------------------------------------

def _mk_bot(tmp_path, allow_real_issue=False):
    from bot.listener import InvoiceBot

    s = C._deep_merge(C.DEFAULTS, {
        "entities": [ENTITY],
        "feishu": {"allowed_users": ["ou_fin"], "approvers": ["ou_fin"]},
        "bitable": {"enabled": False},
        "tax": {"allow_real_issue": allow_real_issue},
    })
    ledger = Ledger(tmp_path / "ledger.jsonl")
    return InvoiceBot(s, ledger=ledger, client=FakeClient())


def _capture_approve_tip(bot, monkeypatch, request_id="INV-X"):
    """跑 _run_one 捕获 approve 闭包并调用一次，返回已发文本拼接（照 gate 测试的套路）。"""
    import bot.listener as L

    class _StubWaiter:
        def __init__(self, *a, **k):
            pass

        def wait(self, timeout=None):
            return "yes"   # 只关心 wait 之前组装的 tip

    monkeypatch.setattr(L, "ApproveWaiter", _StubWaiter)
    captured: dict = {}

    def fake_run(s2, led2, rid2, dry_run, approve, code_provider=None, notify=None):
        captured["approve"] = approve
        return bot.ledger.get(rid2)

    monkeypatch.setattr(L, "run_blue_invoice", fake_run)
    bot.ledger.create({"request_id": request_id, "entity_id": "x1", "status": "confirmed",
                       "chat_id": "oc_chat", "buyer": {"name": "B", "tax_id": "T"},
                       "lines": [], "total_ex_tax": 1.0, "total_tax": 0.06,
                       "total_with_tax": 1.06})
    bot._run_one(request_id)
    captured["approve"]({"page_totals": {"total_with_tax": "1.06"}}, None)
    return "\n".join(t[2] for t in bot.client.sent if len(t) == 3)


def test_approve_tip_has_deadline_and_gate_states(tmp_path, monkeypatch):
    bot = _mk_bot(tmp_path)
    joined = _capture_approve_tip(bot, monkeypatch)
    assert "@自动开票机器人 Y" in joined and "@自动开票机器人 N" in joined
    assert "财务" in joined and "不带 @" in joined
    m = re.search(r"⏰ 截止 (\d{2}:\d{2}:\d{2})", joined)
    assert m, f"截止时刻必须 HH:MM:SS，实际: {joined}"
    assert "按当前策略停在开具前" in joined, "硬闸关闭态要写明"
    assert "超时自动按「取消」处理" in joined, "超时后果要写明"

    bot2 = _mk_bot(tmp_path / "b2", allow_real_issue=True)
    joined2 = _capture_approve_tip(bot2, monkeypatch)
    assert "真实开具" in joined2, "硬闸开启态文案不同"
    assert "停在开具前" not in joined2


# ---- h2 / ④ 超时 note 与群消息 ---------------------------------------------

def _run_to_approve(tmp_path, monkeypatch, verdict, allow_real_issue=False):
    """替身 harness：桩掉全部浏览器步骤，让流程走到 approve 门并返回台账记录。"""
    from playwright.sync_api import TimeoutError as PWTimeout  # noqa: F401
    import bot.tax_blue as tb

    class _FakeLoc:
        def __init__(self, sel):
            self._sel = sel
        def filter(self, **k):
            return self
        first = property(lambda self: self)
        last = first
        def wait_for(self, **k):
            pass
        def click(self, **k):
            pass
        def fill(self, v):
            pass
        def input_value(self):
            return "1.00" if "nth-child(8)" in self._sel else ("0.06" if "nth-child(10)" in self._sel else "1")
        def inner_text(self):
            return "￥1.00" if ".lower" in self._sel else ("￥0.06" if ".tax-lower" in self._sel else "开票信息")
        def count(self):
            return 1
        def is_visible(self):
            return True

    page = SimpleNamespace(url="https://etax.guangdong.chinatax.gov.cn:8443/x",
                           evaluate=lambda *a, **k: "合计 ￥1.00 ￥0.06 价税合计（小写）：1.06",
                           locator=lambda sel: _FakeLoc(sel),
                           keyboard=SimpleNamespace(press=lambda k: None),
                           wait_for_timeout=lambda ms: None)
    shot = {"n": 0}
    shot_names: list = []

    class _FakeSess:
        def __init__(self, settings, entity, headless=None):
            self.page = page
            self.settings = settings
            self.entity = entity
            self.notify = None
            self._step = ""
        def __enter__(self):
            return self
        def __exit__(self, *exc):
            return False
        def ensure_logged_in(self, provider):
            return SimpleNamespace(ok=True, reason="", steps=[], screenshot=None,
                                   sms_requested=False, face_scan=False)
        def delay(self, *a, **k):
            pass
        def screenshot(self, name):
            shot_names.append(name)
            return f"<shot:{name}>"

    monkeypatch.setattr(tb, "TaxSession", _FakeSess)
    monkeypatch.setattr(tb, "open_makeout_page", lambda *a, **k: None)
    monkeypatch.setattr(tb, "_fill_buyer", lambda *a, **k: None)
    monkeypatch.setattr(tb, "_set_tax_mode", lambda *a, **k: None)
    monkeypatch.setattr(tb, "_select_item_from_library", lambda *a, **k: None)
    monkeypatch.setattr(tb, "_fill_freight_if_any", lambda *a, **k: None)
    monkeypatch.setattr(tb, "_fill_texts", lambda *a, **k: None)

    s = C._deep_merge(C.DEFAULTS, {
        "entities": [ENTITY], "feishu": {}, "bitable": {"enabled": False},
        "tax": {"allow_real_issue": allow_real_issue}})
    s["paths"]["data_dir"] = str(tmp_path / "data")
    led = Ledger(tmp_path / "ledger.jsonl")
    rid = led.next_request_id()
    led.create({"request_id": rid, "entity_id": "x1", "invoice_type": "general",
                "status": "pending", "buyer": {"name": "B", "tax_id": "91110000MA01ABCD1X"},
                "lines": [{"name": "运输服务", "qty": 1, "price": 1.0, "tax_rate": 0.06,
                           "amount": 1.0, "tax": 0.06}],
                "total_ex_tax": 1.0, "total_tax": 0.06, "total_with_tax": 1.06})
    led.transition(rid, "parsed")
    led.transition(rid, "confirmed")
    rec = tb.run_blue_invoice(s, led, rid, dry_run=False, approve=lambda r, shot: verdict)
    return rec, led, rid


def test_timeout_note_differs_from_reject(tmp_path, monkeypatch):
    rec, led, rid = _run_to_approve(tmp_path, monkeypatch, "timeout")
    assert rec["status"] == "cancelled"
    assert str(rec.get("note", "")).startswith("复核超时") and "未收到财务回复" in rec["note"], \
        f"超时 note 必须可与 N 区分，实际 {rec.get('note')}"

    rec2, led2, rid2 = _run_to_approve(tmp_path / "b2", monkeypatch, "no")
    assert rec2["status"] == "cancelled"
    assert rec2["note"] == "财务回复 N 拒绝", f"N 拒绝 note，实际 {rec2.get('note')}"


def test_timeout_cancel_group_message(tmp_path, monkeypatch):
    from bot.listener import InvoiceBot

    bot = _mk_bot(tmp_path)
    rid = "INV-20261202-9999"
    bot.ledger.create({"request_id": rid, "entity_id": "x1", "status": "pending",
                       "chat_id": "oc_chat", "buyer": {"name": "B", "tax_id": "T"},
                       "lines": [], "total_ex_tax": 1.0, "total_tax": 0.06, "total_with_tax": 1.06})
    bot.ledger.update(rid, status="cancelled", note="复核超时：600s 未收到财务回复，自动取消")
    monkeypatch.setattr("bot.listener.run_blue_invoice", lambda *a, **k: bot.ledger.get(rid))
    bot._run_one(rid)
    texts = [t[2] for t in bot.client.sent if len(t) == 3]
    assert any("已取消" in t and "未开票" in t and "重新发申请" in t for t in texts), \
        f"超时取消群消息要说清后果，实际: {texts}"


# ---- ⑤ 失败消息与 h5 -------------------------------------------------------

def test_failed_message_no_bare_runner_py(tmp_path, monkeypatch):
    from bot.listener import InvoiceBot

    bot = _mk_bot(tmp_path)
    rid = "INV-20261202-8888"
    bot.ledger.create({"request_id": rid, "entity_id": "x1", "status": "pending",
                       "chat_id": "oc_chat", "buyer": {"name": "B", "tax_id": "T"},
                       "lines": [], "total_ex_tax": 1.0, "total_tax": 0.06, "total_with_tax": 1.06})
    bot.ledger.update(rid, status="failed", error="FillError: x")
    monkeypatch.setattr("bot.listener.run_blue_invoice", lambda *a, **k: bot.ledger.get(rid))
    bot._run_one(rid)
    texts = [t[2] for t in bot.client.sent if len(t) == 3]
    failed = [t for t in texts if "开票失败" in t]
    assert failed, f"应有失败消息，实际: {texts}"
    body = failed[-1].split("（管理员")[0]
    assert "runner.py" not in body, "用户可见正文不得出现 runner.py"
    assert "重新发一条" in failed[-1]


def test_code_request_mentions_bot_dm(tmp_path, monkeypatch):
    from bot.listener import InvoiceBot

    bot = _mk_bot(tmp_path)
    rid = "INV-20261202-7777"
    bot.ledger.create({"request_id": rid, "entity_id": "x1", "status": "confirmed",
                       "chat_id": "oc_chat", "buyer": {"name": "B", "tax_id": "T"},
                       "lines": [], "total_ex_tax": 1.0, "total_tax": 0.06, "total_with_tax": 1.06})

    captured: dict = {}

    def fake_run(s2, led2, rid2, dry_run, approve, code_provider=None, notify=None):
        code_provider(ENTITY, "需要短信验证码")
        return bot.ledger.get(rid2)

    import bot.listener as L
    monkeypatch.setattr(L, "run_blue_invoice", fake_run)

    class _StubWaiter:
        def __init__(self, *a, **k):
            pass

        def wait(self, timeout=None):
            return None

    monkeypatch.setattr(L, "CodeWaiter", _StubWaiter)
    bot._run_one(rid)
    texts = [t[2] for t in bot.client.sent if len(t) == 3]
    assert any("私聊" in t and "自动开票机器人" in t and "头像" in t for t in texts), \
        f"验证码消息要写明私聊【bot】+入口，实际: {texts}"
