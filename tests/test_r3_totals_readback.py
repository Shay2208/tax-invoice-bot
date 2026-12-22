"""D-R3-6 回归：合计勾稽读错格（税额当金额）+ `_read_totals` 支持按 selector 读。

实勘（R3 dry-run 第八轮 + CDP 探针，2026-12-01 14:37–14:42）：合计区不是表格行，是
`div.total-amount__form`（div.label「合计」/ div.tax-lower 税额 / div.lower 金额），
inner_text 顺序「合计 ￥0.06 ￥1.00 价税合计（小写）：1.06」——旧 `total_ex_tax` 正则
`合计\\s*￥` 在 body 文本第一个命中的是税额 0.06，勾稽误报「票面不含税合计 0.06 ≠ 请求 1.0」。
Chief `efc2cdf` 给 totals 加了 selector；本文件保证代码按 class 读、读不到不放过勾稽。

六条契约：
  (a) 今日 bug 复刻：body 顺序真实（税额在前）→ 按选择器读到 1.00，勾稽通过；
      修前旧代码 body 正则读到 0.06 必红
  (b) 无 selector 的 total_with_tax 仍走 body 正则 → 1.06（不回归）
  (c) 合计区异步渲染：读 .lower/.tax-lower 之前必须 wait_for(visible, 10000ms)，
      替身记录调用顺序与时参（Chief `efc2cdf` 方案：等待在 wait_for 内部完成，不重试）
  (d) .lower 一直不出现 → 严格 FillError「未读到票面 不含税合计」（修前静默跳过必红）
  (e) 页面税额 0.07 ≠ 请求 0.06 → 「票面税额合计 0.07 ≠ 请求 0.06」（修前无税额勾稽必红）
  (f) 价税合计不符的原 FillError 路径不回归

全部假 Playwright 替身 + 真实 config/selectors/blue_issue.json（防契约漂移），
不启动浏览器、不碰 data/。
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from playwright.sync_api import TimeoutError as PWTimeout

from bot import tax_blue as tb

BLUE = json.loads(Path("config/selectors/blue_issue.json").read_text(encoding="utf-8"))
REAL_URL = "https://dppt.guangdong.chinatax.gov.cn:8443/blue-invoice-makeout/invoice-makeout"

REC = {"total_ex_tax": 1.0, "total_tax": 0.06, "total_with_tax": 1.06}

LOWER = ".total-amount__form .lower"
TAX_LOWER = ".total-amount__form .tax-lower"


class _FakeFirst:
    """替身：按选择器返回文本；`hidden` 选择器恒抛超时；记录 wait_for 调用与读序。"""

    def __init__(self, page, selector):
        self._page, self._selector = page, selector

    @property
    def first(self):
        return self

    last = first

    def wait_for(self, **kw):
        if self._selector in self._page.hidden_selectors:
            raise PWTimeout(f"Locator.wait_for: Timeout {kw.get('timeout', 0)}ms exceeded, waiting for {self._selector}")
        page = self._page
        page.wait_calls[self._selector] = (kw.get("state"), kw.get("timeout"))
        page.read_order.append(f"wait:{self._selector}")

    def inner_text(self):
        self._page.read_order.append(f"read:{self._selector}")
        return self._page.texts.get(self._selector, "")


class _FakeLocator:
    def __init__(self, page, selector):
        self._page, self._selector = page, selector

    first = property(lambda self: _FakeFirst(self._page, self._selector))
    last = first


def _page(body_text="合计 ￥0.06 ￥1.00 价税合计（小写）：1.06", hidden_selectors=()):
    page = SimpleNamespace(
        texts={
            LOWER: "￥1.00",
            TAX_LOWER: "￥0.06",
        },
        hidden_selectors=set(hidden_selectors),
        wait_calls={},
        read_order=[],
        body_text=body_text,
        url=REAL_URL,
    )
    page.evaluate = lambda *a, **k: page.body_text
    page.locator = lambda selector: _FakeLocator(page, selector)
    return page


def _sess(page):
    return SimpleNamespace(page=page)


# ---------------------------------------------------------------------------
# (a) 今日 bug 复刻：body 顺序「合计 ￥0.06 ￥1.00 …」，按选择器读到 1.00、勾稽通过
# ---------------------------------------------------------------------------
def test_ex_tax_read_by_selector_not_first_yuan_in_body():
    page = _page()   # body 真实顺序：第一个 ￥ 是税额 0.06

    totals = tb._read_totals(_sess(page), BLUE)
    assert str(totals["total_ex_tax"]) == "1.00", (
        f"total_ex_tax 必须按 .lower 读到 1.00，实际 {totals['total_ex_tax']}（旧 body 正则会读成 0.06）"
    )
    assert str(totals["total_tax"]) == "0.06"
    tb._check_totals(REC, totals)   # 通过即不抛


# ---------------------------------------------------------------------------
# (b) 无 selector 的 total_with_tax 仍走 body 正则
# ---------------------------------------------------------------------------
def test_with_tax_still_reads_body_regex():
    page = _page()
    totals = tb._read_totals(_sess(page), BLUE)
    assert str(totals["total_with_tax"]) == "1.06", f"total_with_tax 应仍走 body 正则，实际 {totals.get('total_with_tax')}"
    assert "selector" not in BLUE["totals"]["total_with_tax"]   # 契约：该键无 selector


# ---------------------------------------------------------------------------
# (c) 合计区异步渲染：读之前必须 wait_for(visible, 10s)，且 wait 在 read 之前
# ---------------------------------------------------------------------------
def test_totals_wait_for_visible_before_read():
    page = _page()
    totals = tb._read_totals(_sess(page), BLUE)

    assert str(totals["total_ex_tax"]) == "1.00", f"延迟渲染由 wait_for 等，应读到 1.00，实际 {totals['total_ex_tax']}"
    for sel in (LOWER, TAX_LOWER):
        assert page.wait_calls.get(sel), f"读 {sel} 前必须 wait_for"
        state, timeout = page.wait_calls[sel]
        assert state == "visible" and timeout == 10000, f"wait_for 参数应为 visible/10000，实际 {page.wait_calls[sel]}"
        assert page.read_order.index(f"wait:{sel}") < page.read_order.index(f"read:{sel}")


# ---------------------------------------------------------------------------
# (d) .lower 一直不出现 → 严格 FillError（旧代码静默跳过）
# ---------------------------------------------------------------------------
def test_missing_lower_raises_strict():
    page = _page(hidden_selectors=(LOWER,))
    totals = tb._read_totals(_sess(page), BLUE)
    assert totals["total_ex_tax"] is None
    with pytest.raises(tb.FillError, match="未读到票面 不含税合计"):
        tb._check_totals(REC, totals)


# ---------------------------------------------------------------------------
# (e) 税额合计勾稽：0.66 ≠ 0.06（容差 0.05，差 0.60 必须拦）
# ---------------------------------------------------------------------------
def test_tax_total_mismatch_raises():
    page = _page()
    page.texts[TAX_LOWER] = "￥0.66"
    totals = tb._read_totals(_sess(page), BLUE)
    with pytest.raises(tb.FillError, match="票面税额合计 0.66 ≠ 请求 0.06"):
        tb._check_totals(REC, totals)


# ---------------------------------------------------------------------------
# (f) 价税合计不符的原 FillError 路径不回归
# ---------------------------------------------------------------------------
def test_with_tax_mismatch_unchanged():
    page = _page(body_text="合计 ￥0.06 ￥1.00 价税合计（小写）：2.06")
    totals = tb._read_totals(_sess(page), BLUE)
    with pytest.raises(tb.FillError, match="票面价税合计 2.06 ≠ 请求 1.06"):
        tb._check_totals(REC, totals)
