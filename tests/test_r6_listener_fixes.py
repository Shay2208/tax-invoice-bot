"""D-R6-1/2/3 回归：保活误报掉线 + 闸拦群消息附原因 + listener 可见性。

真机背景（R6 联调，2026-12-01 16:29/16:34）：listener 以 CDP 附着共享 Edge，用户税局标签
停在票面页（dppt 域），probe_alive 复用工作页调 is_logged_in → URL 前置条件（etax 域）
不命中 → 误判掉线。修法：CDP 模式在独立临时标签页探测（新开→导航门户→判→关闭），
不碰用户已有标签页。

契约：
  (D-R6-2a) probe_alive 注入会话时优先走 probe_logged_in_fresh_page（替身：临时门户页
            可见登录标识=已登录，而工作页判 False）——修前红（旧代码只会判 False）
  (D-R6-2b) probe_logged_in_fresh_page：判的是新门户页；用户原标签页 URL 不变、临时页
            已关（ctx 页数恢复）——修前红（方法不存在）
  (D-R6-2c) 临时门户页有「登录」入口 → False（真掉线照报）——修前红（同上，方法缺失）
  (D-R6-1)  cancelled 有 note → 群消息附 note；无 note → 文案与旧版逐字相同（守门）
  (D-R6-3i) cmd_listen 配 logging（INFO + lark_oapi 降噪）——修前红
  (D-R6-3ii) on_event 成功路径留 INFO：chat_id / sender / 文本前 40 字——修前红

不启动浏览器、不碰 data/。
"""
from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest
from playwright.sync_api import TimeoutError as PWTimeout

from bot import config as C
from bot.ledger import Ledger

ENTITY = {"entity_id": "x1", "name": "示例物流有限公司",
          "finance_open_ids": ["ou_fin"]}
PORTAL = "https://etax.guangdong.chinatax.gov.cn:8443/"
INVOICE_PAGE = "https://dppt.guangdong.chinatax.gov.cn:8443/blue-invoice-makeout/invoice-makeout"

# ---------------------------------------------------------------- 替身工具 ----

def _sel():
    return {
        "home": {"url_pattern": "etax.guangdong.chinatax.gov.cn:8443",
                 "login_button": {"text": "登录", "selector": "span"}},
        "login_page": {"url_pattern": "tpass.",
                       "notice_modal": {"selector": ".notice .mask.show"}},
        "logged_in_indicators": {"any_text": []},
    }


class _Visible:
    first = property(lambda self: SimpleNamespace(is_visible=lambda: True))


class _NotVisible:
    first = property(lambda self: SimpleNamespace(is_visible=lambda: False))


class _FakePage:
    """page 替身：可配置「点登录入口后的落点」（loginb / tpass / timeout）。"""

    def __init__(self, url, leads_to="loginb"):
        self.url = url
        self.leads_to = leads_to
        self.closed = False
        self.gotos: list = []
        self.load_waits: list = []
        self.role_calls: list = []
        self.clicks: list = []
        self.fills: list = []
        self.types: list = []

    def goto(self, url, **k):
        self.gotos.append(url)
        self.url = url            # 模拟 SPA 跳门户

    def wait_for_load_state(self, state="load", **k):
        self.load_waits.append(state)

    def wait_for_timeout(self, ms):
        pass

    def wait_for_url(self, pattern, **k):
        if self.leads_to == "timeout":
            raise PWTimeout("Page.wait_for_url: Timeout exceeded")
        # 落点已在 click 时写好 url

    def close(self):
        self.closed = True

    def locator(self, sel):
        return _FakeLoc(self)

    def get_by_text(self, t, **k):
        return _NotVisible()

    def get_by_role(self, role, name=None, **k):
        self.role_calls.append((role, name))
        return _ClickyLoc(self)

    def evaluate(self, js, *a, **k):
        # 遮罩检测（dismiss_notice/_mask_present）→ 无遮罩；其余（body 文本）→ 已渲染
        return "" if "mask" in str(js) else "x" * 120

    @property
    def keyboard(self):
        return SimpleNamespace(press=lambda k: None)


class _ClickyLoc:
    """「登录」入口：点击后按 leads_to 改变页面 URL（模拟税局会话检查分流）。"""

    def __init__(self, page):
        self._page = page

    first = property(lambda self: self)

    def click(self, **k):
        self._page.clicks.append("login-entry")
        if self._page.leads_to == "timeout":
            return   # 页面没跳，等 wait_for_url 超时
        self._page.url = ("https://etax.guangdong.chinatax.gov.cn:8443/loginb/"
                          if self._page.leads_to == "loginb"
                          else "https://tpass.guangdong.chinatax.gov.cn/tpassperson/login")


class _FakeLoc:
    def __init__(self, page):
        self._page = page

    def filter(self, **k):
        return self

    def count(self):
        return 0

    last = property(lambda self: _NotVisible())


def _taxsess(work_page, fresh_page_holder):
    """object.__new__ 构造 TaxSession 最小实例：CDP 附着 + 临时页工厂。"""
    from bot.tax_session import TaxSession

    ctx = SimpleNamespace(new_page=lambda: fresh_page_holder["page"])

    sess = object.__new__(TaxSession)
    sess.attached_via_cdp = True
    sess.ctx = ctx
    sess.page = work_page
    sess.sel = _sel()
    sess.tax = {"portal_url": PORTAL, "min_action_delay_ms": 0, "max_action_delay_ms": 0}
    return sess


# ---------------------------------------------------------------- D-R6-2 ----

def test_probe_alive_uses_fresh_page_not_stuck_tab():
    """(2a) 工作页停在票面页判 False，但临时门户页能看到登录标识 → probe_alive 必须判 True。"""
    from bot.listener import InvoiceBot

    class _FakeSess:
        def is_logged_in(self):
            return False   # 旧判据：被 dppt 工作页 URL 卡死

        def probe_logged_in_fresh_page(self):
            return True    # 新判据：独立门户页可见登录标识

    s = C._deep_merge(C.DEFAULTS, {"entities": [ENTITY], "feishu": {},
                                   "bitable": {"enabled": False}})
    s["paths"]["data_dir"] = "unused"
    bot = object.__new__(InvoiceBot)   # 只需要 self.s（get_entity 用），不跑 __init__
    bot.s = s
    result = InvoiceBot.probe_alive(bot, "x1", session=_FakeSess())
    assert result is True, "临时门户页判已登录 → probe_alive 应 True（旧代码判工作页会 False）"


def test_probe_logged_in_true_when_session_valid():
    """(D-R6-4a) 门户 `/` 有会话也显示「登录」入口（真机实勘）——正确判据：临时页点
    「登录」→ 落 /loginb/ → True；用户原标签页不动、临时页已关（保留 D-R6-2b 断言）。"""
    from bot.tax_session import TaxSession

    work = _FakePage(INVOICE_PAGE)                      # 用户停在票面页
    fresh = _FakePage("about:blank", leads_to="loginb")
    sess = _taxsess(work, {"page": fresh})

    assert sess.probe_logged_in_fresh_page() is True
    assert fresh.gotos == [PORTAL], f"临时页必须导航门户，实际 {fresh.gotos}"
    assert fresh.load_waits, "goto 后必须先沉降（wait_for_load_state）再点登录"
    assert "login-entry" in fresh.clicks, "必须在临时页上点「登录」入口触发会话分流"
    assert work.url == INVOICE_PAGE, "用户原标签页 URL 不得被改动"
    assert fresh.closed, "临时页必须关闭（标签页数恢复）"
    assert sess.page is work, "探测结束后 self.page 必须恢复为工作页"


# ---- W-CAP18 顺手项①：探测临时页不得抢窗口焦点（CDP background 标签）--------

def test_probe_page_created_background_no_focus_steal():
    """attached_via_cdp 时 _new_background_page 必须走 CDP createTarget(background:true)，
    不调 ctx.new_page()（用户 12:11 反馈：探测每 5 分钟把窗口切前台）。"""
    from bot.tax_session import TaxSession

    work = _FakePage(INVOICE_PAGE)
    fresh = _FakePage("about:blank", leads_to="loginb")
    TID = "tid-1"

    class _FakeCdp:
        calls = []

        def __init__(self, tid):
            self.tid = tid

        def send(self, method, params=None):
            _FakeCdp.calls.append(method)
            if method == "Target.createTarget":
                return {"targetId": TID}          # createTarget 返回统一 TID
            if method == "Target.getTargetInfo":
                return {"targetInfo": {"targetId": self.tid}}
            return {}

    class _Ctx:
        new_page_calls = []

        def __init__(self):
            self.pages = [work, fresh]

        def new_page(self):
            _Ctx.new_page_calls.append(1)
            raise AssertionError("CDP 可用时不得走 new_page（会抢焦点）")

        def new_cdp_session(self, page):
            # 工作页是另一个靶，只有 fresh 的 targetId 与 createTarget 返回的一致
            return _FakeCdp(TID if page is fresh else "tid-work")

    sess = object.__new__(TaxSession)
    sess.attached_via_cdp = True
    sess.ctx = _Ctx()
    sess.page = work
    pg = sess._new_background_page()
    assert pg is fresh, "应把 createTarget 的靶映射回 Playwright page"
    assert "Target.createTarget" in _FakeCdp.calls, "必须走 CDP 后台建靶"
    pg.close()
    assert fresh.closed and "Target.closeTarget" in _FakeCdp.calls, "close 须兜底 CDP 关靶"


def test_probe_background_falls_back_to_new_page_when_cdp_fails():
    """createTarget 失败/CDP 不可用 → 回退 ctx.new_page()（旧行为），已建靶被清掉。"""
    from bot.tax_session import TaxSession

    work = _FakePage(INVOICE_PAGE)
    fallback = _FakePage("about:blank")
    closed_targets = []

    class _FakeCdp:
        def __init__(self, ok):
            self.ok = ok

        def send(self, method, params=None):
            if method == "Target.createTarget":
                if not self.ok:
                    raise RuntimeError("boom")
                tid = "tid-2"
                closed_targets.append(("created", tid))
                return {"targetId": tid}
            if method == "Target.closeTarget":
                closed_targets.append(("closed", params["targetId"]))
                return {}
            return {}

    class _Ctx:
        def __init__(self):
            self.pages = [work]
            self.cdp_ok = False

        def new_page(self):
            return fallback

        def new_cdp_session(self, page):
            return _FakeCdp(self.cdp_ok)

    # ① createTarget 直接抛 → new_page 回退，无靶残留
    ctx = _Ctx()
    sess = object.__new__(TaxSession)
    sess.attached_via_cdp = True
    sess.ctx = ctx
    sess.page = work
    assert sess._new_background_page() is fallback

    # ② 靶建了但 Playwright 没附着 → 清靶 + 回退
    ctx2 = _Ctx()
    ctx2.cdp_ok = True
    ctx2.pages = [work]
    sess2 = object.__new__(TaxSession)
    sess2.attached_via_cdp = True
    sess2.ctx = ctx2
    sess2.page = work
    assert sess2._new_background_page() is fallback
    assert ("created", "tid-2") in closed_targets and ("closed", "tid-2") in closed_targets, \
        "未附着的后台靶必须 closeTarget 清掉"


def test_probe_fresh_page_fallback_role_uses_probed_page():
    """_login_entry 的 role 兜底必须指向探测页（count()==0 时），不是工作页。"""
    work = _FakePage(INVOICE_PAGE)
    fresh = _FakePage("about:blank", leads_to="loginb")
    sess = _taxsess(work, {"page": fresh})

    assert sess.probe_logged_in_fresh_page() is True
    assert fresh.role_calls, "count()==0 时兜底 get_by_role 应发生在探测页（fresh）上"
    assert not work.role_calls, "兜底不得落在用户工作页上（会误读票面页）"


def test_probe_logged_in_false_on_tpass_and_never_fills_credentials():
    """(D-R6-4b) 点登录落 tpass 账密页 → False，且全程没有任何 fill/type（红线：探测绝不填账密）。"""
    work = _FakePage(INVOICE_PAGE)
    fresh = _FakePage("about:blank", leads_to="tpass")
    sess = _taxsess(work, {"page": fresh})

    assert sess.probe_logged_in_fresh_page() is False
    assert "tpass." in fresh.url
    assert fresh.fills == [] and fresh.types == [], f"探测绝不允许填账密，实际 fills={fresh.fills} types={fresh.types}"
    assert fresh.closed


def test_probe_logged_in_none_on_timeout_and_probe_alive_passes_through():
    """(D-R6-4c) 点登录后两个落点都没等到 → None（不是 False）；probe_alive 原样透传 None。"""
    from bot.listener import InvoiceBot

    work = _FakePage(INVOICE_PAGE)
    fresh = _FakePage("about:blank", leads_to="timeout")
    sess = _taxsess(work, {"page": fresh})

    assert sess.probe_logged_in_fresh_page() is None
    assert fresh.closed and sess.page is work


# ---- W6 误报：探测点登录后短暂经过 tpass 再落 /loginb（12-03 真机 ~2.2s）--------

def test_probe_waits_through_transient_tpass_before_false():
    """点登录后短暂经过 tpass 再落 /loginb → 应判在线（修前 False 误报掉线、假通知财务）。"""
    work = _FakePage(INVOICE_PAGE)
    fresh = _FakePage("about:blank", leads_to="tpass")
    sess = _taxsess(work, {"page": fresh})

    orig_wait = fresh.wait_for_url

    def wait_for_url(match, **kw):
        pat = getattr(match, "pattern", str(match))
        orig_wait(match, **kw)
        # 只在「仅 loginb」的第二次等待（落 tpass 后的观察窗）时才自动跳——
        # 组合正则（tpass|loginb）命中即返回是修前行为，此时 URL 还在 tpass
        if "loginb" in pat and "tpass" not in pat:
            fresh.url = "https://etax.guangdong.chinatax.gov.cn:8443/loginb/"
    fresh.wait_for_url = wait_for_url

    assert sess.probe_logged_in_fresh_page() is True


def test_probe_stuck_on_tpass_still_false():
    """守门：落 tpass 等 8s 仍不跳 → False（真掉线照报）。"""
    work = _FakePage(INVOICE_PAGE)
    fresh = _FakePage("about:blank", leads_to="tpass")
    sess = _taxsess(work, {"page": fresh})
    assert sess.probe_logged_in_fresh_page() is False


def test_probe_alive_passes_none_through():
    """probe_alive 透传：None 是「无法判断」，keepalive_loop 只对 False 通知——压成 False 就会假报掉线。"""
    class _FakeSess:
        def is_logged_in(self):
            return False   # 旧判据，若误回退会拿到 False

        def probe_logged_in_fresh_page(self):
            return None

    s = C._deep_merge(C.DEFAULTS, {"entities": [ENTITY], "feishu": {},
                                   "bitable": {"enabled": False}})
    s["paths"]["data_dir"] = "unused"
    from bot.listener import InvoiceBot
    bot = object.__new__(InvoiceBot)
    bot.s = s
    assert InvoiceBot.probe_alive(bot, "x1", session=_FakeSess()) is None, \
        "probe_alive 必须 None 原样透传（bool() 压制会把「无法判断」变成假掉线）"


# ---- W-1212 ②：开票/复核进行中跳过保活探测 ------------------------------------

def _idle_bot(tmp_path):
    s = C._deep_merge(C.DEFAULTS, {"entities": [ENTITY], "feishu": {},
                                   "bitable": {"enabled": False}})
    s["paths"]["data_dir"] = "unused"
    from bot.listener import InvoiceBot
    bot = object.__new__(InvoiceBot)
    bot.s = s
    bot.intake = SimpleNamespace(waiters=[])
    bot.q = SimpleNamespace(empty=lambda: True, qsize=lambda: 0)
    bot.current = None
    return bot


def test_keepalive_skipped_while_invoicing(tmp_path):
    """有等待器 / 队列非空 / 当前处理中 → 跳过本轮探测（临时页会和填票页抢共享浏览器）。"""
    from bot.listener import InvoiceBot
    bot = _idle_bot(tmp_path)

    bot.intake.waiters = [object()]   # 等复核
    assert InvoiceBot._should_skip_probe(bot) is True

    bot.intake.waiters = []
    bot.q = SimpleNamespace(empty=lambda: False, qsize=lambda: 1)   # 队列有单
    assert InvoiceBot._should_skip_probe(bot) is True

    bot.q = SimpleNamespace(empty=lambda: True, qsize=lambda: 0)
    bot.current = "INV-1"   # 正在开票
    assert InvoiceBot._should_skip_probe(bot) is True


def test_keepalive_runs_when_idle(tmp_path):
    """守门：空闲（无等待器、队列空、无当前单）→ 不跳过。"""
    from bot.listener import InvoiceBot
    bot = _idle_bot(tmp_path)
    assert InvoiceBot._should_skip_probe(bot) is False


def test_probe_logged_in_fresh_page_requires_cdp():
    """非 CDP 附着会话调用 → 显式报错（调用方走旧路径，不静默误判）。"""
    from bot.tax_session import TaxSession

    sess = object.__new__(TaxSession)
    sess.attached_via_cdp = False
    sess.ctx = None
    with pytest.raises(RuntimeError):
        sess.probe_logged_in_fresh_page()


# ---------------------------------------------------------------- D-R6-1 ----

class _ListenerClient:
    def __init__(self):
        self.texts: list = []
        self.bitable = {}

    def send_text(self, rid, text, receive_id_type="chat_id"):
        self.texts.append(text)

    def send_image(self, *a, **k): pass
    def send_file(self, *a, **k): pass
    def upload_image(self, p): return "k"
    def upload_file(self, p, **k): return "k"
    def reply_text(self, *a, **k): pass
    def bitable_upsert(self, *a, **k): return None


def _settings(tmp_path):
    s = C._deep_merge(C.DEFAULTS, {"entities": [ENTITY], "feishu": {},
                                   "bitable": {"enabled": False}})
    s["paths"]["data_dir"] = str(tmp_path / "data")
    return s


def _cancelled_texts(tmp_path, monkeypatch, note):
    from bot.listener import InvoiceBot

    led = Ledger(tmp_path / "ledger.jsonl")
    rid = led.next_request_id()
    led.create({"request_id": rid, "entity_id": "x1", "invoice_type": "general",
                "status": "pending", "chat_id": "oc_chat",
                "buyer": {"name": "B", "tax_id": "91110000MA01ABCD1X"},
                "lines": [{"name": "运输服务", "qty": 1, "price": 1.0, "tax_rate": 0.06}],
                "total_ex_tax": 1.0, "total_tax": 0.06, "total_with_tax": 1.06})
    led.update(rid, status="cancelled", note=note)

    client = _ListenerClient()
    bot = InvoiceBot(_settings(tmp_path), ledger=led, client=client)
    monkeypatch.setattr("bot.listener.run_blue_invoice", lambda *a, **k: led.get(rid))
    bot._run_one(rid)
    return rid, client.texts


def test_cancelled_message_appends_note(tmp_path, monkeypatch):
    note = "人工复核已通过；按策略停在「发票开具」前，未提交（tax.allow_real_issue=false）；如需真开，置 true 并 reset 重跑"
    rid, texts = _cancelled_texts(tmp_path, monkeypatch, note)
    joined = "\n".join(texts)
    assert f"🛑 {rid} 已取消。" in joined
    assert note in joined, f"闸拦四要素 note 必须出现在群消息里，实际: {joined}"


def test_cancelled_message_without_note_unchanged(tmp_path, monkeypatch):
    """守门：无 note → 文案与旧版逐字相同（修前即绿，不验红）。"""
    rid, texts = _cancelled_texts(tmp_path, monkeypatch, "")
    assert texts[-1] == f"🛑 {rid} 已取消。", f"无 note 文案不得变化，实际: {texts!r}"


# ---------------------------------------------------------------- D-R6-3 ----

def test_on_event_logs_chat_sender_text(caplog, tmp_path):
    from bot.listener import InvoiceBot

    led = Ledger(tmp_path / "ledger.jsonl")
    bot = InvoiceBot(_settings(tmp_path), ledger=led, client=_ListenerClient())
    bot.intake.handle = lambda msg: []
    ev = object()
    msg = SimpleNamespace(chat_id="oc_x", open_id="ou_y",
                          text="开票 运输服务 数量1 单价100 税率9% " + "x" * 30)
    import bot.listener as L
    orig = L.parse_event_safe
    L.parse_event_safe = lambda e: msg
    try:
        with caplog.at_level(logging.INFO, logger="bot.listener"):
            bot.on_event(ev)
    finally:
        L.parse_event_safe = orig
    rec = [r for r in caplog.records if r.levelno == logging.INFO and "oc_x" in r.getMessage()]
    assert rec, f"on_event 成功路径必须留 INFO（chat_id/sender/文本前40字），caplog: {[r.getMessage() for r in caplog.records]}"
    m = rec[0].getMessage()
    assert "ou_y" in m and "开票" in m, f"日志要含发送者与文本片段，实际: {m}"
    assert len(m) < 200, "文本只取前 40 字，不整条打日志"


def test_cmd_listen_configures_logging(monkeypatch):
    """cmd_listen 必须配置 INFO logging 且把 lark_oapi 降噪到 WARNING。"""
    import runner

    calls: list = []

    def _fake_basic(*a, **k):
        calls.append(k)

    monkeypatch.setattr(logging, "basicConfig", _fake_basic)
    monkeypatch.setattr(runner.C, "load_settings", lambda *a, **k: {})
    captured: dict = {}

    class _StubBot:
        def __init__(self, s, dry_run=False):
            captured["dry_run"] = dry_run

        def run(self):
            pass

    monkeypatch.setattr("bot.listener.InvoiceBot", _StubBot)
    rc = runner.cmd_listen(SimpleNamespace(dry_run=True, settings="ignored"))
    assert rc == 0
    assert calls, "cmd_listen 必须调 logging.basicConfig（修前 bot.* INFO 全被丢弃）"
    assert calls[0].get("level") == logging.INFO
    assert logging.getLogger("Lark").propagate is False, (
        "SDK logger 名是 Lark（lark_oapi/core/log.py:4，自带 stdout handler）——"
        "propagate=False 去重且保留 [Lark] connected 行；降级会压掉连接证据")
    assert captured["dry_run"] is True


# ---------------------------------------------------------------- D-R6-5 ----

@pytest.mark.parametrize("alive,expect_rc,expect_text", [
    (True, 0, "在线"),
    (False, 1, "掉线"),
    (None, 2, "无法判断"),
])
def test_cmd_alive_outputs_and_rc(monkeypatch, capsys, alive, expect_rc, expect_text):
    """alive 子命令三种结果：在线/掉线/无法判断，rc 0/1/2；不重登（probe_alive 只读）。"""
    import runner

    monkeypatch.setattr(runner.C, "load_settings", lambda *a, **k: {})
    monkeypatch.setattr(runner.C, "get_entity", lambda s, eid: {"entity_id": eid, "name": "示例物流有限公司"})

    probes: list = []

    class _StubBot:
        def __init__(self, s, dry_run=False):
            assert dry_run is True, "alive 只读探测，必须 dry_run 构造（不触发 worker 语义）"

        def probe_alive(self, eid):
            probes.append(eid)
            return alive

    monkeypatch.setattr("bot.listener.InvoiceBot", _StubBot)
    rc = runner.cmd_alive(SimpleNamespace(entity="x1", settings="ignored"))
    out = capsys.readouterr().out + capsys.readouterr().err
    assert rc == expect_rc, f"rc 应 {expect_rc}，实际 {rc}"
    assert expect_text in out, f"输出应含「{expect_text}」，实际: {out}"
    assert probes == ["x1"]


# ---------------------------------------------------------------- D-R6-6 ----

def _im_receive_payload() -> dict:
    """最小真形状 im.message.receive_v1（schema 2.0）。字段按 lark P2ImMessageReceiveV1 模型。"""
    return {
        "schema": "2.0",
        "header": {"event_id": "ev_1", "event_type": "im.message.receive_v1",
                   "create_time": "1700000000000", "token": "t",
                   "app_id": "cli_test", "tenant_key": "tk"},
        "event": {
            "sender": {"sender_id": {"open_id": "ou_u", "union_id": "", "user_id": ""},
                       "sender_type": "user", "tenant_key": "tk"},
            "message": {"message_id": "om_1", "root_id": "", "parent_id": "",
                        "create_time": "1700000000000", "chat_id": "oc_c",
                        "chat_type": "p2p", "message_type": "text",
                        "content": "{\"text\":\"测试\"}", "mentions": []},
        },
    }


def test_build_event_handler_returns_built_handler_with_do_without_validation():
    """(a) builder 必须已 .build()：返回 EventDispatcherHandler 且有 _do_without_validation。"""
    import lark_oapi as lark
    from bot.listener import build_event_handler

    handler = build_event_handler(lambda ev: None)
    assert isinstance(handler, lark.EventDispatcherHandler), (
        "register_* 返回的是 builder 自身，漏 .build() 就是这个类型——真机 500 的直接原因")
    assert hasattr(handler, "_do_without_validation")


def test_built_handler_dispatches_real_payload_to_on_message():
    """(b) 真集成守门：handler._do_without_validation(真形状 payload bytes) → on_message
    被调一次，收到对象可读出 message_id。修前红（builder 无该方法 → AttributeError）。"""
    import json

    from bot.listener import build_event_handler

    got: list = []
    handler = build_event_handler(got.append)
    payload = json.dumps(_im_receive_payload(), ensure_ascii=False).encode("utf-8")
    handler._do_without_validation(payload)   # SDK 收到帧时走的就是这个方法

    assert len(got) == 1, f"on_message 必须被调用一次，实际 {len(got)} 次"
    ev = got[0]
    assert getattr(ev.header, "event_type", "") == "im.message.receive_v1"
    assert getattr(ev.event.message, "message_id", "") == "om_1", (
        f"反序列化结果必须可读 message_id，实际 {ev.event.message}")
