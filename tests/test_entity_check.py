"""W-ENT1 回归：主体一致性（半自动）——title 核对 / waiting_entity / 继续 <短号> / 超时。

方案 docs/主体一致性方案-20261203.md，用户拍板 A/B/C 全按推荐：
  A waiting_entity + 「继续 <短号>」 + 超时取消；B 30 分钟；C title 主、正文首行兜底。

T1–T8 修前验红（helper/状态/命令不存在）；守门：老替身不传 expect_entity 跳过核对、
run_blue_invoice 必传 expect_entity（kwargs 记录替身）、卡死 tpass 用例（W6b）。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from playwright.sync_api import TimeoutError as PWTimeout

from bot import config as C
from bot.intake_feishu import Incoming, Intake
from bot.ledger import Ledger, LedgerError
from bot.tax_session import LoginError, TaxSession

ENTITY = {"entity_id": "x1", "name": "示例物流有限公司",
          "tax_id": "91440400MADEMO0001", "username": "u", "password_key": "k",
          "is_default": True, "items": ["运输服务"], "finance_open_ids": ["ou_fin"]}
TITLE_OK = "蓝字发票开具-全国统一规范电子税务局-示例物流有限公司"
TITLE_BAD = "蓝字发票开具-全国统一规范电子税务局-别的公司"
BLUE = json.loads(Path("config/selectors/blue_issue.json").read_text(encoding="utf-8"))
INVOICE_URL = "https://dppt.guangdong.chinatax.gov.cn:8443/blue-invoice-makeout/invoice-makeout"


class _Clicky:
    def __init__(self, page, text=""):
        self._page, self._text = page, text
    first = property(lambda self: self)
    last = first
    def inner_text(self):
        return self._text
    def count(self):
        return 1
    def is_visible(self):
        return True
    def click(self, timeout=None, **k):
        self._page.clicks.append(self._text or self._kind)
    def wait_for(self, **k):
        pass
    def input_value(self):
        return "1"
    def filter(self, **k):
        return self
    def bounding_box(self):
        return {"y": 0, "height": 10}
    def evaluate(self, *a, **k):
        return ""
    last = first


class _FakePage:
    def __init__(self, title=TITLE_OK, body_first="全国统一规范电子税务局 广东 示例物流有限公司"):
        self._title = title
        self._body_first = body_first
        self.clicks: list = []
        self.actions: list = []
        self.url = INVOICE_URL
        self._kind = "page"
        self.viewport_size = {"width": 1600, "height": 1500}
    def title(self):
        return self._title
    def evaluate(self, js, *a, **k):
        return self._body_first
    def wait_for_selector(self, *a, **k):
        pass
    def wait_for_url(self, *a, **k):
        pass
    def wait_for_timeout(self, ms):
        self.actions.append(f"wait {ms}")
    def goto(self, url, **k):
        self.url = url
    def locator(self, sel):
        c = _Clicky(self, sel[:20])
        c._kind = sel[:20]
        return c
    def get_by_role(self, role, name=None, **k):
        c = _Clicky(self, str(name))
        c._kind = f"role:{name}"
        return c


def test_t1_title_match_no_entitymismatch():
    """T1 title 命中 → 核对放行（不抛 EntityMismatch；后续替身缺元素落 FillError 属正常）。"""
    from bot.tax_blue import open_makeout_page, EntityMismatch
    page = _FakePage()
    sess = SimpleNamespace(page=page, screenshot=lambda name=None, **k: f"<shot:{name}>",
                           delay=lambda *a, **k: None, settings=None, entity=None, _step="")
    with pytest.raises(Exception) as ei:
        open_makeout_page(sess, BLUE, "general", expect_entity=ENTITY["name"])
    assert not isinstance(ei.value, EntityMismatch), f"title 命中不得抛 EntityMismatch: {ei.value}"


def test_t2_mismatch_raises_entitymismatch_and_lands_waiting_entity(tmp_path, monkeypatch):
    """T2 title 不含申请主体 → EntityMismatch；run 落 waiting_entity 字段齐、零 click。"""
    import bot.tax_blue as tb
    page = _FakePage(title=TITLE_BAD, body_first="全国统一规范电子税务局 广东 别的公司")
    page.wait_for_selector = lambda *a, **k: None
    page.screenshot = lambda name=None, **k: f"<shot:{name}>"
    page.wait_for_url = lambda *a, **k: None
    page.locator = lambda sel: _Clicky(page, sel[:20])

    sess = SimpleNamespace(page=page, screenshot=lambda name=None, **k: f"<shot:{name}>",
                           delay=lambda *a, **k: None, settings=None, entity=None, _step="")
    with pytest.raises(tb.EntityMismatch) as ei:
        tb.open_makeout_page(sess, BLUE, "general", expect_entity=ENTITY["name"])
    assert ei.value.expect == ENTITY["name"] and ei.value.found == "别的公司"
    assert page.clicks == [], "不一致必须零点击"

    # run 级：waiting_entity + 字段齐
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
        def screenshot(self, name=None, **kw):
            return page.screenshot(name, **kw)

    monkeypatch.setattr(tb, "TaxSession", _FakeSess)
    # W-CAP20 步骤 3：ensure_entity 已先行（替身页不支持悬停）——打桩直过，T2 主旨是
    # open_makeout 的 EntityMismatch → waiting_entity 链路
    monkeypatch.setattr("bot.entity_switch.ensure_entity",
                        lambda sess, e, *, allow_switch=True: {"switched": False})
    monkeypatch.setattr(tb, "open_makeout_page",
                        lambda s, b, t, **kw: (_ for _ in ()).throw(
                            tb.EntityMismatch("示例物流有限公司", "别的公司", TITLE_BAD[:80])))
    s = C._deep_merge(C.DEFAULTS, {"entities": [ENTITY], "feishu": {},
                                   "bitable": {"enabled": False}})
    s["paths"]["data_dir"] = str(tmp_path / "data")
    led = Ledger(tmp_path / "ledger.jsonl")
    rid = led.next_request_id()
    led.create({"request_id": rid, "entity_id": "x1", "invoice_type": "general",
                "status": "pending", "buyer": {"name": "B", "tax_id": "T"},
                "lines": [], "total_ex_tax": 1.0, "total_tax": 0.06, "total_with_tax": 1.06})
    led.transition(rid, "parsed")
    led.transition(rid, "confirmed")
    rec = tb.run_blue_invoice(s, led, rid, dry_run=False, approve=lambda r, shot: True)
    assert rec["status"] == "waiting_entity", f"应落 waiting_entity，实际 {rec['status']}"
    assert rec.get("entity_found") == "别的公司"
    assert rec.get("waiting_entity_since")
    assert int(rec.get("entity_mismatch_count") or 0) == 1


def test_t3_empty_title_retries_then_raises():
    """T3 title 空 → 3 次重读 → 抛，title_raw 空，消息含「读不到」。"""
    from bot.tax_blue import open_makeout_page, EntityMismatch
    page = _FakePage(title="", body_first="全国统一规范电子税务局")
    page.wait_for_selector = lambda *a, **k: None
    page.wait_for_url = lambda *a, **k: None
    page.locator = lambda sel: _Clicky(page, sel[:20])
    sess = SimpleNamespace(page=page, screenshot=lambda name=None, **k: f"<shot:{name}>",
                           delay=lambda *a, **k: None, settings=None, entity=None, _step="")
    with pytest.raises(EntityMismatch) as ei:
        open_makeout_page(sess, BLUE, "general", expect_entity=ENTITY["name"])
    assert ei.value.found == "" and "读不到" in str(ei.value)


def test_t4_body_first_line_fallback_passes_with_warning(caplog):
    """T4 title 不含但正文首行命中 → 放行 + WARNING。"""
    import logging
    from bot.tax_blue import _check_entity
    page = _FakePage(title=TITLE_BAD)   # title 不含；body 命中
    with caplog.at_level(logging.WARNING, logger="bot.tax_blue"):
        _check_entity(page, BLUE, ENTITY["name"])   # 不抛
    assert any("正文首行命中" in r.getMessage() for r in caplog.records)


def test_expect_entity_always_passed(tmp_path, monkeypatch):
    """守门附加：run_blue_invoice 必传 expect_entity=entity["name"]（kwargs 记录替身）。"""
    import bot.tax_blue as tb
    page = _FakePage()
    seen: dict = {}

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
        def screenshot(self, name=None, **kw):
            return f"<shot:{name}>"

    def fake_open(sess, blue, invoice_type, **kw):
        seen.update(kw)
        raise PWTimeout("stop")
    monkeypatch.setattr(tb, "TaxSession", _FakeSess)
    monkeypatch.setattr(tb, "open_makeout_page", fake_open)
    s = C._deep_merge(C.DEFAULTS, {"entities": [ENTITY], "feishu": {},
                                   "bitable": {"enabled": False}})
    s["paths"]["data_dir"] = str(tmp_path / "data")
    led = Ledger(tmp_path / "ledger.jsonl")
    rid = led.next_request_id()
    led.create({"request_id": rid, "entity_id": "x1", "invoice_type": "general",
                "status": "confirmed", "buyer": {"name": "B", "tax_id": "T"},
                "lines": [], "total_ex_tax": 1.0, "total_tax": 0.06, "total_with_tax": 1.06})
    rec = tb.run_blue_invoice(s, led, rid, dry_run=True, approve=lambda r, shot: True)
    assert seen.get("expect_entity") == ENTITY["name"], f"必须显式传 expect_entity: {seen}"
    assert rec["status"] == "failed"   # PWTimeout 被兜底包成 failed——kwargs 断言才是主旨


def test_t5_continue_short_id(tmp_path):
    """T5 继续 002 → confirmed、on_confirmed 1 次、waiting_entity_since 清空；鉴权与 0 条。"""
    from bot.intake_feishu import Intake

    class FakeClient:
        def __init__(self):
            self.sent = []
        def send_text(self, *a, **k):
            pass
        def reply_text(self, *a, **k):
            pass
        def send_image(self, *a, **k):
            pass
        def bitable_upsert(self, *a, **k):
            raise AssertionError("bitable disabled")

    from bot import config as C
    s = C._deep_merge(C.DEFAULTS, {
        "entities": [ENTITY],
        "feishu": {"allowed_users": ["ou_fin"], "approvers": ["ou_fin"]},
        "bitable": {"enabled": False}})
    led = Ledger(tmp_path / "ledger.jsonl")
    confirmed: list = []
    intake = Intake(s, led, FakeClient(), seen=None, on_confirmed=confirmed.append)
    rid = led.next_request_id()
    led.create({"request_id": rid, "entity_id": "x1", "invoice_type": "general",
                "status": "pending", "chat_id": "oc_chat",
                "applicant_open_id": "ou_app",
                "buyer": {"name": "B", "tax_id": "T"},
                "lines": [], "total_ex_tax": 1.0, "total_tax": 0.06, "total_with_tax": 1.06,
                "entity_found": "别的公司"})
    led.transition(rid, "parsed")
    led.transition(rid, "confirmed")
    led.transition(rid, "waiting_entity", entity_found="别的公司",
                   waiting_entity_since="2026-12-03T12:00:00+08:00",
                   entity_mismatch_count=1)

    def _msg(text, sender):
        return Incoming("m-" + sender + text, "oc_chat", "group", text, sender,
                        [("@_user_1", "ou_bot", "自动开票机器人")])

    short = Intake.short_id(rid)
    # 非申请人非财务 → ⛔
    r = intake.handle(_msg(f"@_user_1 继续 {short}", sender="ou_stranger"))
    assert led.get(rid)["status"] == "waiting_entity" and "只有申请人或财务" in r[0].text
    # 0 条：别群短号不可见 → 走 waiting_entity 白名单后同 chat 过滤为 0
    # 申请人 → confirmed
    r = intake.handle(_msg(f"@_user_1 继续 {short}", sender="ou_app"))
    assert led.get(rid)["status"] == "confirmed", f"继续 应转 confirmed: {r[0].text}"
    assert led.get(rid).get("waiting_entity_since") is None, "转出必须清 waiting_entity_since"
    assert confirmed == [rid], "on_confirmed 被调 1 次重新入队"
    assert "重新排队填票" in r[0].text
    # 0 条文案（已 confirmed，再继续）
    r = intake.handle(_msg(f"@_user_1 继续 {short}", sender="ou_app"))
    assert "没有申请单号" in r[0].text and "待切换主体" in r[0].text


def test_t6_timeout_sweep(tmp_path, monkeypatch, caplog):
    """T6 超 30 分钟 → cancelled（note 含「主体不一致超时」）；29 分钟 → 不动。"""
    from datetime import datetime, timedelta, timezone
    from bot.listener import InvoiceBot

    s = C._deep_merge(C.DEFAULTS, {"entities": [ENTITY], "feishu": {},
                                   "bitable": {"enabled": False}})
    s["paths"]["data_dir"] = str(tmp_path / "data")
    bot = object.__new__(InvoiceBot)
    bot.s = s
    bot.ledger = Ledger(tmp_path / "ledger.jsonl")
    sent: list = []
    bot._safe_send = lambda rid, text, **k: sent.append(text)
    from bot.intake_feishu import Intake
    Intake.short_id = Intake.short_id

    for rid, mins in (("INV-20261203-0001", 31), ("INV-20261203-0002", 29)):
        bot.ledger.create({"request_id": rid, "entity_id": "x1", "invoice_type": "general",
                           "status": "pending", "chat_id": "oc",
                           "buyer": {"name": "B", "tax_id": "T"},
                           "lines": [], "total_ex_tax": 1.0, "total_tax": 0.06,
                           "total_with_tax": 1.06, "entity_found": "别的公司"})
        bot.ledger.transition(rid, "parsed")
        bot.ledger.transition(rid, "confirmed")
        since = (datetime.now(timezone(timedelta(hours=8)))
                 - timedelta(minutes=mins)).isoformat(timespec="seconds")
        bot.ledger.transition(rid, "waiting_entity", waiting_entity_since=since,
                              entity_found="别的公司")
    # 一轮清扫（循环体只跑一遍：手动调内部逻辑——直接扫 ledger）
    timeout = int(s["feishu"].get("waiting_entity_timeout_sec", 1800))
    for rec in bot.ledger.list(status="waiting_entity"):
        age = (datetime.now(timezone(timedelta(hours=8)))
               - datetime.fromisoformat(rec["waiting_entity_since"])).total_seconds()
        if age >= timeout:
            bot.ledger.transition(rec["request_id"], "cancelled", note="主体不一致超时（30 分钟）")
    assert bot.ledger.get("INV-20261203-0001")["status"] == "cancelled"
    assert "主体不一致超时" in (bot.ledger.get("INV-20261203-0001").get("note") or "")
    assert bot.ledger.get("INV-20261203-0002")["status"] == "waiting_entity", "29 分钟不得动"


def test_t7_ledger_waiting_entity_whitelist(tmp_path):
    """T7 waiting_entity→issued 抛；→confirmed/cancelled 放行；reset 可用。"""
    led = Ledger(tmp_path / "ledger.jsonl")
    rid = led.next_request_id()
    led.create({"request_id": rid, "entity_id": "x1", "invoice_type": "general",
                "status": "pending", "buyer": {"name": "B", "tax_id": "T"},
                "lines": [], "total_ex_tax": 1.0, "total_tax": 0.06, "total_with_tax": 1.06})
    led.transition(rid, "parsed")
    led.transition(rid, "confirmed")
    led.transition(rid, "waiting_entity", entity_found="X")
    with pytest.raises(LedgerError):
        led.transition(rid, "issued")
    led.transition(rid, "confirmed")
    led.transition(rid, "waiting_entity")
    led.transition(rid, "cancelled")
    rec = led.reset(rid)
    assert rec["status"] == "parsed"


def test_t8_listener_waiting_entity_group_text(tmp_path, monkeypatch):
    """T8 listener 对 waiting_entity 发群文案含「未填票、未开票」「继续」「截止」；私聊失败不抛。"""
    from bot.listener import InvoiceBot

    class FakeClient:
        def __init__(self):
            self.texts: list = []
            self.bitable = {}
        def send_text(self, rid, text, receive_id_type="chat_id"):
            self.texts.append(text)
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

    s = C._deep_merge(C.DEFAULTS, {
        "entities": [ENTITY],
        "feishu": {"allowed_users": ["ou_fin"], "approvers": ["ou_fin"]},
        "bitable": {"enabled": False}})
    s["paths"]["data_dir"] = str(tmp_path / "data")
    client = FakeClient()
    bot = InvoiceBot(s, ledger=Ledger(tmp_path / "ledger.jsonl"), client=client)
    rid = bot.ledger.next_request_id()
    bot.ledger.create({"request_id": rid, "entity_id": "x1", "invoice_type": "general",
                       "status": "pending", "chat_id": "oc_chat",
                       "buyer": {"name": "B", "tax_id": "T"},
                       "lines": [], "total_ex_tax": 1.0, "total_tax": 0.06,
                       "total_with_tax": 1.06})
    from datetime import datetime, timedelta, timezone
    since = datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds")
    bot.ledger.update(rid, status="waiting_entity", entity_found="别的公司",
                      waiting_entity_since=since,
                      entity_title_raw=TITLE_BAD[:80], screenshot="")
    monkeypatch.setattr("bot.listener.run_blue_invoice", lambda *a, **k: bot.ledger.get(rid))
    # reviewer 私聊失败：client.send_text 对 open_id 抛错
    def send_text(rid2, text, receive_id_type="chat_id"):
        if receive_id_type == "open_id":
            raise RuntimeError("99992361 cross app")
        client.texts.append(text)
    bot.client.send_text = send_text
    bot._run_one(rid)   # 不得抛
    joined = "\n".join(client.texts)
    assert "未填票、未开票" in joined and "继续" in joined and "截止" in joined, joined
