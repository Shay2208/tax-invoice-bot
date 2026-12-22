"""W-KEEP1 回归：保活探测可观测性 + 登录/活动时间戳 + page.url 防护。

架构师《保活重估-20261203》§2：区分 A 空闲 / B 绝对上限 / C 顶号需要每次探测留一行
可对账的 INFO（结果/落点/耗时/登录后/最后活动后）。现仓**没有**存 state=logged_in 的
状态文件（该字样只在日志行里）——按 Chief 指令②的新建偏离：新增 bot/login_state.py +
data/login_state.json（只记时间戳）。

契约：
  (a) 探测四态各留一行 INFO：结果/落点（去 query+fragment）/耗时/登录后/最后活动后；
      缺时间戳打「未知」；异常/无法判断也是 INFO 不是只 WARNING
  (b) login 成功 → 文件含 login_at；run_blue_invoice 开始填票 → 文件含 last_activity_at
  (c) blue 侧 page.url 为 None → 不崩、仍 LoginError（与探测侧 or "" 对称）

守门：W6b 既有用例（stuck tpass 仍 LoginError）、W3 notify 用例不改不红。
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
from playwright.sync_api import TimeoutError as PWTimeout

from bot import config as C
from bot import login_state as LS
from bot.ledger import Ledger

ENTITY = {"entity_id": "x1", "name": "示例物流有限公司",
          "finance_open_ids": ["ou_fin"]}
INVOICE_URL = "https://dppt.guangdong.chinatax.gov.cn:8443/blue-invoice-makeout/invoice-makeout"
TPASS_URL = "https://tpass.guangdong.chinatax.gov.cn/tpassperson/#/login"


class _FakeSess:
    def __init__(self, landed, result):
        self.last_probe_landed_url = landed
        self._result = result
        self.attached_via_cdp = True

    def probe_logged_in_fresh_page(self):
        return self._result

    def is_logged_in(self):
        return bool(self._result)


def _bot(tmp_path, monkeypatch, sess):
    from bot.listener import InvoiceBot
    s = C._deep_merge(C.DEFAULTS, {"entities": [ENTITY], "feishu": {},
                                   "bitable": {"enabled": False}})
    s["paths"]["data_dir"] = str(tmp_path / "data")
    bot = object.__new__(InvoiceBot)
    bot.s = s
    bot._last_probe_landed = ""
    from bot import tax_session as TS
    opened: list = []

    class _SessCls:
        def __init__(self, settings, entity, headless=None):
            opened.append(entity)
            self._sess = sess

        def __enter__(self):
            return self._sess

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(TS, "TaxSession", _SessCls)
    monkeypatch.setattr("bot.listener.TaxSession", _SessCls, raising=False)
    return bot, s


def test_probe_online_logs_info_line(tmp_path, monkeypatch, caplog):
    """(a) 在线：INFO 含 结果/落点/耗时/登录后/最后活动后。"""
    from bot.listener import InvoiceBot
    sess = _FakeSess("https://etax.guangdong.chinatax.gov.cn:8443/loginb/?token=x#f", True)
    bot, s = _bot(tmp_path, monkeypatch, sess)
    LS.record(s, "x1", "login_at")
    LS.record(s, "x1", "last_activity_at")

    with caplog.at_level(logging.INFO, logger="bot.listener"):
        alive = bot._probe_once("x1")
    assert alive is True
    rec = [r for r in caplog.records if "保活探测" in r.getMessage() and r.levelno == logging.INFO]
    assert rec, f"必须有一行 INFO，caplog: {[r.getMessage() for r in caplog.records]}"
    m = rec[-1].getMessage()
    assert "在线" in m
    assert "etax.guangdong.chinatax.gov.cn:8443/loginb/" in m, f"落点要去 query/fragment: {m}"
    assert "token" not in m and "#f" not in m, "落点必须去 query/fragment"
    assert "耗时=" in m and "登录后=0 分钟" in m and "最后活动后=0 分钟" in m, m


def test_probe_offline_and_unknown_states_logged(tmp_path, monkeypatch, caplog):
    """(a) 掉线/无法判断也各留 INFO；缺时间戳打「未知」。"""
    from bot.listener import InvoiceBot
    for landed, result, want in [
            (TPASS_URL, False, "掉线"),
            ("", None, "无法判断")]:
        caplog.clear()
        sess = _FakeSess(landed, result)
        bot, s = _bot(tmp_path / f"b-{want}", monkeypatch, sess)
        with caplog.at_level(logging.INFO, logger="bot.listener"):
            bot._probe_once("x1")
        rec = [r for r in caplog.records if "保活探测" in r.getMessage()]
        assert rec and want in rec[-1].getMessage(), f"{want} 必须是 INFO: {[r.getMessage() for r in caplog.records]}"
        assert "登录后=未知" in rec[-1].getMessage(), "缺时间戳要打「未知」"


def test_probe_exception_still_info(tmp_path, monkeypatch, caplog):
    """(a) probe 抛异常 → INFO「无法判断」+ 异常摘要，不只 WARNING。"""
    from bot.listener import InvoiceBot

    class _BoomSess:
        attached_via_cdp = True
        def probe_logged_in_fresh_page(self):
            raise RuntimeError("boom")

    bot, s = _bot(tmp_path, monkeypatch, _BoomSess())
    with caplog.at_level(logging.INFO, logger="bot.listener"):
        assert bot._probe_once("x1") is None
    rec = [r for r in caplog.records if "保活探测" in r.getMessage() and r.levelno == logging.INFO]
    assert rec and "无法判断" in rec[-1].getMessage(), "异常也要 INFO"


# ---- (b) 时间戳 ---------------------------------------------------------------

def test_login_at_written_on_login_success(tmp_path, monkeypatch):
    """runner.py login 成功 → login_state.json 含 login_at。"""
    import runner

    class _Ok:
        ok = True
        reason = "ok"
        steps: list = []
        screenshot = None

    class _SessCls:
        def __init__(self, s, ent):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *exc):
            return False
        def ensure_logged_in(self, provider):
            return _Ok()

    s = C._deep_merge(C.DEFAULTS, {"entities": [dict(ENTITY, password_key="k")],
                                   "feishu": {"app_id": "c", "app_secret_key": "k"},
                                   "bitable": {"enabled": False}})
    s["paths"]["data_dir"] = str(tmp_path / "data")
    s["tax"] = s.get("tax") or {}
    monkeypatch.setattr(runner, "_ledger_and_settings", lambda a: (s, Ledger(tmp_path / "l.jsonl")))
    monkeypatch.setattr("bot.tax_session.TaxSession", _SessCls)
    monkeypatch.setattr("bot.secrets.require_secret", lambda k: "pw")
    rc = runner.cmd_login(SimpleNamespace(entity="x1", keep_open=False, code_file=None,
                                          settings="x"))
    assert rc == 0
    state = LS.path(s)
    assert state.exists() and "login_at" in state.read_text(encoding="utf-8"), \
        "login 成功必须写 login_at"


def test_last_activity_at_written_on_fill_start(tmp_path, monkeypatch):
    """run_blue_invoice 开始填票 → login_state.json 含 last_activity_at。"""
    import bot.tax_blue as tb

    class _FakeLoc:
        def __init__(self, sel):
            self._sel = sel
        filter = lambda self, **k: self            # noqa: E731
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

    page = SimpleNamespace(url=INVOICE_URL, keyboard=SimpleNamespace(press=lambda k: None),
                           wait_for_timeout=lambda ms: None,
                           evaluate=lambda *a, **k: "合计 ￥1.00 ￥0.06 价税合计（小写）：1.06",
                           locator=lambda sel: _FakeLoc(sel))
    page.goto = lambda url, **k: None
    shots: list = []
    page.screenshot = lambda name=None, **k: (shots.append(name), f"<shot:{name}>")[1]
    page.wait_for_selector = lambda *a, **k: (_ for _ in ()).throw(PWTimeout("stop"))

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
        def screenshot(self, name, **kw):
            return page.screenshot(name, **kw)

    monkeypatch.setattr(tb, "TaxSession", _FakeSess)
    monkeypatch.setattr(tb, "open_makeout_page", lambda *a, **k: None)
    monkeypatch.setattr(tb, "_fill_buyer", lambda *a, **k: None)
    monkeypatch.setattr(tb, "_set_tax_mode", lambda *a, **k: None)
    monkeypatch.setattr(tb, "_select_item_from_library", lambda *a, **k: None)
    monkeypatch.setattr(tb, "_fill_freight_if_any", lambda *a, **k: None)
    monkeypatch.setattr(tb, "_fill_texts", lambda *a, **k: None)

    s = C._deep_merge(C.DEFAULTS, {"entities": [ENTITY], "feishu": {},
                                   "bitable": {"enabled": False}})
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
    rec = tb.run_blue_invoice(s, led, rid, dry_run=True, approve=lambda r, shot: True)
    assert rec["status"] == "filled"
    raw = LS.path(s).read_text(encoding="utf-8")
    assert "last_activity_at" in raw, "开始填票必须写 last_activity_at"


# ---- (c) page.url None 防护 ----------------------------------------------------

def test_open_makeout_none_url_still_loginerror():
    """blue 侧 page.url None → 不崩、仍 LoginError（与探测侧 or "" 对称）。"""
    import bot.tax_blue as tb
    page = SimpleNamespace(url=None)
    page.goto = lambda url, **k: None
    page.wait_for_url = lambda *a, **k: None
    _soft = lambda p, timeout_ms=8000: None
    page.wait_for_load_state = lambda *a, **k: None
    sess = SimpleNamespace(page=page, screenshot=lambda name=None, **k: f"<shot:{name}>",
                           delay=lambda *a, **k: None, settings=None, entity=None, _step="")
    blue = json.loads(Path("config/selectors/blue_issue.json").read_text(encoding="utf-8"))
    with pytest.raises(tb.LoginError, match="被重定向到登录"):
        tb.open_makeout_page(sess, blue, "general")


# ---- W-KEEP2：异常文本脱敏 + 原子写 --------------------------------------------

def test_probe_error_message_sanitized(tmp_path, monkeypatch, caplog):
    """① 异常文本里的 URL query/fragment 也要截掉（与落点同款 re.sub）。"""
    from bot.listener import InvoiceBot

    class _BoomSess:
        attached_via_cdp = True
        def probe_logged_in_fresh_page(self):
            raise RuntimeError("goto https://x/y?token=abc#f failed")

    bot, s = _bot(tmp_path, monkeypatch, _BoomSess())
    with caplog.at_level(logging.INFO, logger="bot.listener"):
        assert bot._probe_once("x1") is None
    # 泄露点在 probe_alive 注入分支的 WARNING（_probe_once 拿不到已抛异常）；两处都查
    logs = [r.getMessage() for r in caplog.records
            if ("保活探测" in r.getMessage() and "token=abc" in r.getMessage())]
    assert not logs, f"任何级别都不得出现未脱敏 query: {logs}"
    m = next(r.getMessage() for r in caplog.records
             if r.levelno == logging.INFO and "保活探测" in r.getMessage())
    assert "无法判断" in m


def test_record_atomic_no_tmp_left_and_content_complete(tmp_path, monkeypatch):
    """② 原子写：写后目录不留 .tmp、内容完整；写失败不得截断原文件。
    如实说明：tmp+os.replace 下「replace 失败时原文件被截断」结构性不可能，
    验红改为「monkeypatch os.replace 失败 → 原文件完好 + 无 .tmp 残留」的守门式验红。"""
    import os as _os
    from bot import login_state as LS
    s = {"paths": {"data_dir": str(tmp_path / "data")}}
    LS.record(s, "x1", "login_at")
    LS.record(s, "x1", "last_activity_at")
    d = LS.path(s).parent
    leftovers = [f for f in d.iterdir() if f.name != "login_state.json"]
    assert leftovers == [], f"原子写后不得留临时文件，实际 {leftovers}"
    data = json.loads(LS.path(s).read_text(encoding="utf-8"))
    assert set(data["x1"]) == {"login_at", "last_activity_at"}, "两次写入内容都完整"

    # 写失败（os.replace 抛错）→ 原文件不被截断/破坏
    LS.record(s, "x2", "login_at")
    good = LS.path(s).read_text(encoding="utf-8")
    real_replace = _os.replace

    def _boom_replace(src, dst):
        raise PermissionError("simulated failure between tmp and replace")
    monkeypatch.setattr(LS.os, "replace", _boom_replace)
    LS.record(s, "x3", "login_at")   # 失败被吞
    monkeypatch.setattr(LS.os, "replace", real_replace)
    assert LS.path(s).read_text(encoding="utf-8") == good, "写失败不得截断/破坏原文件"
    assert [f for f in d.iterdir() if f.name != "login_state.json"] == [], "失败也不留 .tmp"
