"""D-R3-3 回归：{i1} 行选择器 + 填票阶段异常必落台账 + probe 模板 + checkpoint EOF。

实勘（R3 dry-run 第六轮）：`hwhyslwfwmc_{i}` 是库选择的临时 class，点数量格重渲染
即丢 → `tr:has(input.hwhyslwfwmc_0)` 失效 → qty fill 裸 TimeoutError 穿出
run_blue_invoice → rc=1、无截图、台账停在 confirmed。行锚点已改
`div.invoice-main-table tbody tr:nth-child({i1})`（Chief 实勘 `2485dec`）。

四条契约：
  1. _fmt_row：{i1} 1 基、{i} 0 基
  2. 填票阶段 Playwright 异常 → FillError（含步骤上下文）→ 台账 failed + fill-failed 截图
  3. probe_selectors：{i1}/{i} 模板按第 1/0 行代入计数，不报 -1
  4. _checkpoint：stdin EOF → "stop"（不导出垃圾）

全部假 Playwright 替身，不启动浏览器、不碰 data/、不跑真机。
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


# ---------------------------------------------------------------------------
# 1. {i1} 支持
# ---------------------------------------------------------------------------
def test_fmt_row_i1_is_one_based():
    """{i1} 1 基：i=0 → nth-child(1)，i=2 → nth-child(3)。"""
    from bot.tax_blue import _fmt_row

    sel = "div.invoice-main-table tbody tr:nth-child({i1}) td:nth-child(6) input"
    assert _fmt_row(sel, 0) == "div.invoice-main-table tbody tr:nth-child(1) td:nth-child(6) input"
    assert _fmt_row(sel, 2) == "div.invoice-main-table tbody tr:nth-child(3) td:nth-child(6) input"


def test_fmt_row_i_remains_zero_based():
    """{i} 仍是 0 基（旧模板兼容），两者同串时互不干扰。"""
    from bot.tax_blue import _fmt_row

    assert _fmt_row("tr:has(input.hwhyslwfwmc_{i})", 3) == "tr:has(input.hwhyslwfwmc_3)"
    both = "{i1}|{i}"
    assert _fmt_row(both, 0) == "1|0"


def test_blue_issue_lines_use_i1_and_fmt_resolves():
    """真实 blue_issue.json 的 lines 模板全部经 _fmt_row 解析成功（i=0 → 第 1 行）。"""
    import json
    from bot.tax_blue import _fmt_row

    root = Path(__file__).resolve().parents[1]
    blue = json.loads((root / "config" / "selectors" / "blue_issue.json").read_text(encoding="utf-8"))
    L = blue["lines"]
    sel_strings = [L["row_template"], L["item_name"]["selector"], L["item_more_button"]["selector"],
                   L["rate_select"]["selector"]] + \
                  [c["selector"] for c in L["cells"].values() if isinstance(c, dict) and "selector" in c]
    for s in sel_strings:
        out = _fmt_row(s, 0)
        assert "{i1}" not in out and "{i}" not in out, f"模板未解析: {s} → {out}"
        assert "nth-child(1)" in out, f"i=0 应代成第 1 行: {s} → {out}"


# ---------------------------------------------------------------------------
# 2. D-R3-3：填票阶段 Playwright 异常 → 台账 failed + 截图，不裸抛
# ---------------------------------------------------------------------------
class _FakeKeyboard:
    def press(self, *a, **k):
        pass


class _FakeFirst:
    def __init__(self, page, selector):
        self._page, self._selector = page, selector

    @property
    def first(self):
        return self

    last = first

    def click(self, **kw):
        if self._page.fail_selector and self._page.fail_selector in self._selector:
            raise PWTimeout(f"Locator.click: Timeout 15000ms exceeded, waiting for {self._selector}")

    def fill(self, v):
        if self._page.fail_selector and self._page.fail_selector in self._selector:
            raise PWTimeout(f"Locator.fill: Timeout 15000ms exceeded, waiting for {self._selector}")

    def type(self, t, delay=0):
        pass

    def wait_for(self, **k):
        pass

    def input_value(self):
        if "nth-child(8)" in self._selector or "nth-child(10)" in self._selector:
            return "1.00"          # 金额/税额格返回错误值 → 触发金额不符 FillError
        return ""

    def inner_text(self):
        return ""

    def is_visible(self):
        return True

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


def _r3_page(fail_selector):
    page = SimpleNamespace(
        actions=[],
        fail_selector=fail_selector,
        keyboard=_FakeKeyboard(),
        url="https://dppt.guangdong.chinatax.gov.cn:8443/blue-invoice-makeout/invoice-makeout",
    )
    page.locator = lambda selector: _FakeLocator(page, selector)
    page.wait_for_timeout = lambda ms: None
    page.wait_for_url = lambda *a, **k: None
    page.wait_for_selector = lambda *a, **k: None
    page.wait_for_load_state = lambda *a, **k: None
    page.goto = lambda *a, **k: None
    page.evaluate = lambda *a, **k: ""
    page.content = lambda: "<html></html>"
    return page


def _r3_settings(tmp_path) -> dict:
    s = C._deep_merge(C.DEFAULTS, {
        "entities": [dict(ENTITY, items=["运输服务"], freight_items=[])],
        "feishu": {},
        "bitable": {"enabled": False},
    })
    s["paths"]["data_dir"] = str(tmp_path / "data")
    return s


def _seed_confirmed(tmp_path) -> tuple[Ledger, str]:
    led = Ledger(tmp_path / "ledger.jsonl")
    rid = led.next_request_id()
    rec = {
        "request_id": rid, "entity_id": "x1", "invoice_type": "general",
        "buyer": {"name": "示例商贸有限公司", "tax_id": "91110000MA01ABCD1X"},
        "lines": [{"name": "运输服务", "qty": 1, "price": 10000.0, "tax_rate": 0.09,
                    "amount": 10000.0, "tax": 900.0}],
        "total_ex_tax": 10000.0, "total_tax": 900.0, "total_with_tax": 10900.0,
        "status": "pending",
    }
    led.create(rec)
    led.transition(rid, "parsed")
    led.transition(rid, "confirmed")
    return led, rid


@pytest.fixture
def r3_env(tmp_path, monkeypatch):
    """run_blue_invoice 全假环境：不启浏览器；open_makeout_page/_fill_buyer/
    _set_tax_mode/_select_item_from_library 打桩，让 _fill_lines 真跑到 qty。"""
    import bot.tax_session as ts
    import bot.tax_blue as tb

    tb_blue = None  # 占位，实际 monkeypatch 在测试内完成

    class Env:
        pass

    env = Env()
    env.shots = []
    env.tb = tb
    env.ts = ts
    return env


def test_D_R33_qty_timeout_lands_failed_with_step_context(tmp_path, monkeypatch):
    """qty fill 抛 PWTimeout → 台账 failed、error 含 lines[0].qty 与 TimeoutError、
    fill-failed 截图被调、__cause__ 是原异常；台账不再停留 confirmed。"""
    import bot.tax_session as ts
    import bot.tax_blue as tb

    # 让 qty（td:nth-child(6)）fill/click 抛超时
    page = _r3_page(fail_selector="td:nth-child(6)")
    shots: list = []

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
            shots.append(name)
            return f"<shot:{name}>"

    led, rid = _seed_confirmed(tmp_path)
    s = _r3_settings(tmp_path)
    monkeypatch.setattr(tb, "TaxSession", _FakeSess)
    monkeypatch.setattr(tb, "open_makeout_page", lambda *a, **k: None)
    monkeypatch.setattr(tb, "_fill_buyer", lambda *a, **k: None)
    monkeypatch.setattr(tb, "_set_tax_mode", lambda *a, **k: None)
    monkeypatch.setattr(tb, "_select_item_from_library", lambda *a, **k: None)
    monkeypatch.setattr(tb, "_fill_freight_if_any", lambda *a, **k: None)
    monkeypatch.setattr(tb, "_fill_texts", lambda *a, **k: None)

    rec = tb.run_blue_invoice(s, led, rid, dry_run=True)

    assert rec["status"] == "failed", f"必须落 failed（提交前），实际 {rec['status']}"
    err = rec.get("error") or ""
    assert "lines[0].qty" in err, f"error 要含步骤上下文 lines[0].qty，实际: {err}"
    assert "TimeoutError" in err, f"error 要含原异常类型，实际: {err}"
    assert "fill-failed" in shots, "fill-failed 截图必须被调用"
    assert led.get(rid)["status"] == "failed"


def test_D_R33_amount_mismatch_still_fills_error_unchanged(tmp_path, monkeypatch):
    """原本就抛 FillError 的路径（金额不符）行为不回归：failed + 消息含行号。"""
    import bot.tax_blue as tb

    page = _r3_page(fail_selector=None)
    page.evaluate = lambda *a, **k: "价税合计（小写）：10,900.00 合计 ￥10,900.00"
    shots: list = []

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
            shots.append(name)
            return f"<shot:{name}>"

    led, rid = _seed_confirmed(tmp_path)
    s = _r3_settings(tmp_path)
    monkeypatch.setattr(tb, "TaxSession", _FakeSess)
    monkeypatch.setattr(tb, "open_makeout_page", lambda *a, **k: None)
    monkeypatch.setattr(tb, "_fill_buyer", lambda *a, **k: None)
    monkeypatch.setattr(tb, "_set_tax_mode", lambda *a, **k: None)
    # _select_item_from_library 不打桩也没用——真实函数会走库流程，打桩后回读值为空会
    # 在 readback FillError；为聚焦「金额不符」这条旧路径，直接改 rec 金额使其不符。
    monkeypatch.setattr(tb, "_select_item_from_library", lambda *a, **k: None)
    monkeypatch.setattr(tb, "_fill_freight_if_any", lambda *a, **k: None)
    monkeypatch.setattr(tb, "_fill_texts", lambda *a, **k: None)

    rec = tb.run_blue_invoice(s, led, rid, dry_run=True)

    assert rec["status"] == "failed"
    assert "第1行" in (rec.get("error") or ""), f"金额不符消息要含行号，实际: {rec.get('error')}"
    assert "fill-failed" in shots


# ---------------------------------------------------------------------------
# 3. probe_selectors 认 {i1}/{i} 模板
# ---------------------------------------------------------------------------
class _ProbePage:
    """按 selector 精确串计数：{i1} 代入后命中 1，hwhyslwfwmc 旧模板命中 0。"""

    def __init__(self):
        self.counts = {
            "div.invoice-main-table tbody tr:nth-child(1) td:nth-child(6) input": 1,
            "tr:has(input.hwhyslwfwmc_0)": 0,
        }

    def locator(self, selector):
        outer = self

        class _L:
            def count(self_inner):
                return outer.counts.get(selector, 1)

        return _L()


def test_probe_selectors_resolves_i1_template(tmp_path, monkeypatch):
    """{i1} 模板按 1 代入 → 命中数 1（而非 -1 语法错误）；{i} 同理按 0 代入。"""
    import bot.tax_session as ts

    sess = ts.TaxSession.__new__(ts.TaxSession)   # 跳过 __init__（不读配置/不建目录）
    sess.page = _ProbePage()

    sel = {"lines": {"qty": {
        "selector": "div.invoice-main-table tbody tr:nth-child({i1}) td:nth-child(6) input",
        "verified": True,
    }}}
    rep = sess.probe_selectors(sel)
    row = dict((k, (v, n)) for k, v, _ver, n in [(k, v, ver, n) for k, v, ver, n in rep])
    # 组装成 key → (verified, n)
    items = {k: n for k, _v, _ver, n in rep}
    assert items.get("lines.qty") == 1, f"{{i1}} 模板应按第 1 行代入命中 1，实际 {rep}"


def test_probe_selectors_resolves_i0_template_not_minus1(tmp_path, monkeypatch):
    """{i} 模板代入后命中 0 → 返回 0（合法的"未命中"），不是 -1（语法错误）。"""
    import bot.tax_session as ts

    sess = ts.TaxSession.__new__(ts.TaxSession)
    sess.page = _ProbePage()

    sel = {"lines": {"old_row": {"selector": "tr:has(input.hwhyslwfwmc_{i})", "verified": True}}}
    rep = sess.probe_selectors(sel)
    items = {k: n for k, _v, _ver, n in rep}
    assert items.get("lines.old_row") == 0, f"应命中 0 而非 -1，实际 {rep}"


# ---------------------------------------------------------------------------
# 4. _checkpoint：stdin EOF → stop
# ---------------------------------------------------------------------------
def test_checkpoint_eof_returns_stop(monkeypatch):
    """stdin 关闭（input() 立即 EOF）→ 返回 "stop"，不再六站各导一份垃圾。"""
    import runner

    class _DeadStdin:
        def isatty(self):
            return True          # 后台任务里 isatty 可能真返回 True，随后 input() 立即 EOF

    monkeypatch.setattr(runner.sys, "stdin", _DeadStdin())

    def _eof_input(prompt=""):
        raise EOFError

    import builtins
    monkeypatch.setattr(builtins, "input", _eof_input)

    rc = runner._checkpoint(Path("_t.next"), Path("_t.done"), 5, "hint")
    assert rc == "stop", f"EOF 应返回 stop，实际 {rc!r}"


def test_checkpoint_tty_still_supports_skip_and_stop(monkeypatch):
    """TTY 行为不回归：s=skip、q=stop、回车=export。"""
    import builtins
    import runner

    class _TtyStdin:
        def isatty(self):
            return True

    monkeypatch.setattr(runner.sys, "stdin", _TtyStdin())
    for ans, expect in (("s", "skip"), ("q", "stop"), ("", "export")):
        monkeypatch.setattr(builtins, "input", lambda prompt="", _a=ans: _a)
        rc = runner._checkpoint(Path("_t.next"), Path("_t.done"), 5, "hint")
        assert rc == expect, f"输入 {ans!r} 应得 {expect}，实际 {rc!r}"
