"""D-R3-5 回归：明细行金额/税额 blur 后才计算——Tab 失焦 + 轮询等非空。

实勘（R3 dry-run 第七轮 + CDP 内联验证，2026-12-01 14:28–14:31）：数量/单价都填进去了，
但 1 分钟后金额/税额两格仍是空——不是时序，是税局 `t-input-number` 在 **blur/change**
时才算，`Locator.fill()` 不失焦所以页面永远收不到。内联验证：单价框 click → Tab →
等 1.5s → 金额 `''→"1.00"`、税额 `''→"0.06"`。

四条契约：
  (a) 两格一直空 → 轮询超时 → FillError（含「blur 后 10s 仍未计算」+ 步骤名 + page.url），
      经 run_blue_invoice 落 failed（D-R3-3 路径不回归）
  (b) Tab 后出现 → 回读通过，Tab 发生在 price.fill 之后、amount 读之前
  (c) Tab 后出现但与预期差 >0.05 → 原金额不符 FillError（勾稽不放水）
  (d) Tab 后先空、几轮后才出现 → 轮询等到，通过（时序容错）

全部假 Playwright 替身（照 test_r3_line_selectors 风格），不启动浏览器、不碰 data/。
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from playwright.sync_api import TimeoutError as PWTimeout

from bot import config as C
from bot.ledger import Ledger

ENTITY = {
    "entity_id": "x1", "name": "示例物流有限公司", "tax_id": "91440400MADEMO0001",
    "username": "u", "password_key": "k", "is_default": True, "finance_open_ids": ["ou_fin"],
}


class _FakeKeyboard:
    def __init__(self, page):
        self._page = page

    def press(self, key):
        self._page.actions.append(f"key:{key}")
        if key == "Tab":
            self._page.tab_presses += 1


class _FakeFirst:
    def __init__(self, page, selector):
        self._page, self._selector = page, selector

    @property
    def first(self):
        return self

    last = first

    def click(self, **kw):
        self._page.actions.append(f"click:{self._selector}")
        if self._page.fail_selector and self._page.fail_selector in self._selector:
            raise PWTimeout(f"Locator.click: Timeout 15000ms exceeded, waiting for {self._selector}")

    def fill(self, v):
        self._page.actions.append(f"fill:{self._selector}={v}")
        if self._page.fail_selector and self._page.fail_selector in self._selector:
            raise PWTimeout(f"Locator.fill: Timeout 15000ms exceeded, waiting for {self._selector}")

    def wait_for(self, **k):
        pass

    def input_value(self):
        self._page.actions.append(f"read:{self._selector}")
        # D-R3-5 模拟：金额(td8)/税额(td10) 在 Tab 之前恒空；Tab 后第 N 次读数才出现
        if "nth-child(8)" in self._selector or "nth-child(10)" in self._selector:
            if self._page.tab_presses >= 1:
                self._page.reads_since_tab += 1
                if self._page.reads_since_tab > self._page.appear_after_reads:
                    return self._page.amount_after_tab if "nth-child(8)" in self._selector else self._page.tax_after_tab
            return ""
        return ""

    def is_visible(self):
        return True

    def inner_text(self):
        # 合计区按 class 读（D-R3-6）：与本文件回读值一致的合计文本，让 _check_totals 通过
        if ".total-amount__form .lower" in self._selector:
            return "￥1.00"
        if ".total-amount__form .tax-lower" in self._selector:
            return "￥0.06"
        return ""

    def is_checked(self):
        return True


class _FakeLocator:
    def __init__(self, page, selector):
        self._page, self._selector = page, selector

    def filter(self, **k):
        return self

    first = property(lambda self: _FakeFirst(self._page, self._selector))
    last = first

    def count(self):
        return 1

    def nth(self, n):
        return _FakeFirst(self._page, self._selector)


def _page(fail_selector=None, amount="1.00", tax="0.06", appear_after_reads=0):
    """appear_after_reads：Tab 之后第 N 次金额/税额读数才出现值（模拟计算耗时）。"""
    page = SimpleNamespace(
        actions=[],
        fail_selector=fail_selector,
        tab_presses=0,
        reads_since_tab=0,
        appear_after_reads=appear_after_reads,
        amount_after_tab=amount,
        tax_after_tab=tax,
        url="https://dppt.guangdong.chinatax.gov.cn:8443/blue-invoice-makeout/invoice-makeout",
    )
    page.keyboard = _FakeKeyboard(page)
    page.locator = lambda selector: _FakeLocator(page, selector)
    page.wait_for_timeout = lambda ms: None          # 替身吞 sleep——靠迭代上限有界
    page.wait_for_url = lambda *a, **k: None
    page.wait_for_selector = lambda *a, **k: None
    page.wait_for_load_state = lambda *a, **k: None
    page.goto = lambda *a, **k: None
    page.evaluate = lambda *a, **k: "合计 ￥1.00 价税合计（小写）：1.06"
    page.content = lambda: "<html></html>"
    return page


def _settings(tmp_path) -> dict:
    s = C._deep_merge(C.DEFAULTS, {
        "entities": [dict(ENTITY, items=["运输服务"], freight_items=[])],
        "feishu": {},
        "bitable": {"enabled": False},
    })
    s["paths"]["data_dir"] = str(tmp_path / "data")
    return s


def _seed_confirmed(tmp_path, amount=1.0, tax=0.06) -> tuple[Ledger, str]:
    led = Ledger(tmp_path / "ledger.jsonl")
    rid = led.next_request_id()
    rec = {
        "request_id": rid, "entity_id": "x1", "invoice_type": "general",
        "buyer": {"name": "示例商贸有限公司", "tax_id": "91110000MA01ABCD1X"},
        "lines": [{"name": "运输服务", "qty": 1, "price": 1.0, "tax_rate": 0.06,
                   "amount": amount, "tax": tax}],
        "total_ex_tax": amount, "total_tax": tax, "total_with_tax": amount + tax,
        "status": "pending",
    }
    led.create(rec)
    led.transition(rid, "parsed")
    led.transition(rid, "confirmed")
    return led, rid


def _run(tmp_path, monkeypatch, page, amount=1.0, tax=0.06, dry_run=True):
    import bot.tax_blue as tb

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
            return f"<shot:{name}>"

    led, rid = _seed_confirmed(tmp_path, amount=amount, tax=tax)
    s = _settings(tmp_path)
    monkeypatch.setattr(tb, "TaxSession", _FakeSess)
    monkeypatch.setattr(tb, "open_makeout_page", lambda *a, **k: None)
    monkeypatch.setattr(tb, "_fill_buyer", lambda *a, **k: None)
    monkeypatch.setattr(tb, "_set_tax_mode", lambda *a, **k: None)
    monkeypatch.setattr(tb, "_select_item_from_library", lambda *a, **k: None)
    monkeypatch.setattr(tb, "_fill_freight_if_any", lambda *a, **k: None)
    monkeypatch.setattr(tb, "_fill_texts", lambda *a, **k: None)
    rec = tb.run_blue_invoice(s, led, rid, dry_run=dry_run, approve=lambda r, shot: True)
    return rec, led, rid


# ---------------------------------------------------------------------------
# (b) Tab → 金额/税额出现 → 回读通过；Tab 在 price.fill 之后、read 之前
# ---------------------------------------------------------------------------
def test_tab_triggers_computation_and_readback_passes(tmp_path, monkeypatch):
    page = _page(amount="1.00", tax="0.06", appear_after_reads=0)
    rec, led, rid = _run(tmp_path, monkeypatch, page)

    assert rec["status"] == "filled", f"应回读通过落 filled，实际 {rec['status']} / {rec.get('error')}"
    acts = page.actions
    price_fill = acts.index("fill:div.invoice-main-table tbody tr:nth-child(1) td:nth-child(7) input=1")
    first_amount_read = next(i for i, a in enumerate(acts) if a.startswith("read:") and "nth-child(8)" in a)
    tabs_between = [a for a in acts[price_fill + 1:first_amount_read] if a == "key:Tab"]
    assert tabs_between, f"price.fill 之后、金额读之前必须有 Tab 失焦，实际 {acts}"
    assert ("key:Tab" in acts[price_fill + 1:first_amount_read])


# ---------------------------------------------------------------------------
# (a) 两格一直空 → 轮询超时 → FillError + 台账 failed（D-R3-3 路径不回归）
# ---------------------------------------------------------------------------
def test_cells_never_computed_fills_error_and_lands_failed(tmp_path, monkeypatch):
    """(a) 两格一直空 → 轮询超时 → FillError；经 run_blue_invoice 落 failed（不回归）。"""
    page = _page(amount="", tax="", appear_after_reads=99999)   # 永远空

    import bot.tax_blue as tb
    from bot.tax_blue import FillError

    # 第一层：_fill_lines 直接抛 FillError（消息断言）
    sess = SimpleNamespace(page=page, settings=_settings(tmp_path),
                           entity=ENTITY, _step="", delay=lambda *a, **k: None)
    blue = {"lines": (Path("config/selectors/blue_issue.json")).exists() and
            __import__("json").loads(Path("config/selectors/blue_issue.json").read_text(encoding="utf-8"))["lines"]}
    rec_lines = [{"name": "运输服务", "qty": 1, "price": 1.0, "tax_rate": 0.06,
                  "amount": 1.0, "tax": 0.06}]

    def _noop(*a, **k):
        pass

    orig_select = tb._select_item_from_library
    monkeypatch.setattr(tb, "_select_item_from_library", _noop)
    with pytest.raises(FillError) as ei:
        tb._fill_lines(sess, blue, {"lines": rec_lines, "price_includes_tax": False}, ENTITY)
    monkeypatch.setattr(tb, "_select_item_from_library", orig_select)

    msg = str(ei.value)
    assert "blur 后 10s 仍未计算" in msg, f"消息要含超时说明，实际: {msg}"
    assert "lines[0].amount.readback" in msg, f"消息要含步骤名，实际: {msg}"
    assert "amount=''" in msg and "tax=''" in msg, f"消息要含实际读到的值，实际: {msg}"
    assert page.url in msg

    # 第二层：run_blue_invoice 兜底落 failed（D-R3-3 路径不回归）
    led2 = Ledger(tmp_path / "ledger2.jsonl")
    rid = led2.next_request_id()
    led2.create({"request_id": rid, "entity_id": "x1", "invoice_type": "general",
                 "status": "confirmed", "buyer": {"name": "B", "tax_id": "91440000000000000X"},
                 "lines": [{"name": "运输服务", "qty": 1, "price": 1.0, "tax_rate": 0.06,
                            "amount": 1.0, "tax": 0.06}],
                 "total_ex_tax": 1.0, "total_tax": 0.06, "total_with_tax": 1.06})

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
            return f"<shot:{name}>"

    monkeypatch.setattr(tb, "TaxSession", _FakeSess)
    monkeypatch.setattr(tb, "open_makeout_page", lambda *a, **k: None)
    monkeypatch.setattr(tb, "_fill_buyer", lambda *a, **k: None)
    monkeypatch.setattr(tb, "_set_tax_mode", lambda *a, **k: None)
    monkeypatch.setattr(tb, "_select_item_from_library", _noop)
    monkeypatch.setattr(tb, "_fill_freight_if_any", lambda *a, **k: None)
    monkeypatch.setattr(tb, "_fill_texts", lambda *a, **k: None)
    rec = tb.run_blue_invoice(_settings(tmp_path), led2, rid, dry_run=True)
    assert rec["status"] == "failed", f"必须落 failed，实际 {rec['status']}"
    assert "blur 后 10s 仍未计算" in (rec.get("error") or "")


# ---------------------------------------------------------------------------
# (c) Tab 后算出但与预期差 >0.05 → 原金额不符 FillError（不放水）
# ---------------------------------------------------------------------------
def test_computed_but_mismatched_still_raises_mismatch(tmp_path, monkeypatch):
    page = _page(amount="1.00", tax="0.06", appear_after_reads=0)
    # 预期金额 100（与页面 1.00 差远超 0.05）
    rec, led, rid = _run(tmp_path, monkeypatch, page, amount=100.0, tax=6.0)

    from bot.tax_blue import FillError

    assert rec["status"] == "failed"
    err = rec.get("error") or ""
    assert "第1行 页面金额" in err, f"应走原金额不符 FillError，实际: {err}"


# ---------------------------------------------------------------------------
# (d) Tab 后先空、几轮后才出现 → 轮询等到
# ---------------------------------------------------------------------------
def test_poll_waits_through_delayed_computation(tmp_path, monkeypatch):
    page = _page(amount="1.00", tax="0.06", appear_after_reads=4)   # 第 3 次 Tab 后才出现
    rec, led, rid = _run(tmp_path, monkeypatch, page)

    assert rec["status"] == "filled", f"时序容错应等到并通过，实际 {rec['status']} / {rec.get('error')}"
