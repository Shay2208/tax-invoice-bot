"""R3-1 回归：进入蓝字开票页失败必截图，不裸抛。

实勘现象（logs/r3-dryrun-2.log）：OAuth 重定向到 /blue-invoice-makeout?ruuid=… 后，
`button:has-text('立即开票')` 15s 默认超时 → Playwright TimeoutError 裸抛到 CLI
→ rc=1 关窗，无截图，无法判断是页面加载慢/弹窗遮挡/按钮变了。

修复后的契约：
  1. goto → 进入票面整段任何 Playwright 失败 → _safe_screenshot(session,"entry-failed")
     + FillError（消息含失败步骤名 + page.url + 截图路径，from e 保留原异常）
  2. 导航后先等页面上出现可见按钮（wait_for_selector）再点；点"立即开票"显式 timeout=30000
  3. 正常路径行为不变：不截图、按 goto→issue_button→kind_select→kind_option→confirm→
     form_url→header 顺序走完

全部假 Playwright 替身，不启动浏览器、不碰 data/browser-profile/。
"""
from __future__ import annotations

import re
from types import SimpleNamespace

import pytest
from playwright.sync_api import TimeoutError as PWTimeout

BLUE = {
    "entry": {
        "makeout_url": "https://dppt.guangdong.chinatax.gov.cn:8443/blue-invoice-makeout",
        "issue_button": {"selector": "button:has-text('立即开票')"},
    },
    "kind_dialog": {
        "kind_select": {"selector": ".t-dialog input[placeholder='请选择']:visible"},
        "kind_option_prefix": ".t-popup.t-select__dropdown:visible li.t-select-option",
        "invoice_type_option": {"special": "增值税专用发票", "general": "普通发票"},
        "confirm": {"selector": "button.t-button--theme-primary:has-text('确定')"},
        "form_url_pattern": "/blue-invoice-makeout/invoice-makeout",
        "header_tag": {"selector": ".invoice-header"},
    },
}
URL = "https://dppt.guangdong.chinatax.gov.cn:8443/blue-invoice-makeout?ruuid=1796090841568"


class _FakeNode:
    def __init__(self, page, selector):
        self._page, self._selector = page, selector

    @property
    def first(self):
        return self

    last = first

    def click(self, **kw):
        self._page.actions.append(("click", self._selector, kw))
        if self._page.fail_selector == self._selector:
            raise PWTimeout(f"Locator.click: Timeout 15000ms exceeded, waiting for {self._selector}")

    def filter(self, **k):
        self._page.actions.append(("filter", self._selector, dict(k)))
        return self

    def has_text(self, v):  # pragma: no cover - filter 用 kwargs，不直接调用
        return self

    def wait_for(self, **kw):
        self._page.actions.append(("wait_for", self._selector, kw))
        # D-R3-2：模拟票头异步填充（never 只作用于票头选择器，别误伤 kind_select 等）
        if self._page.header_wait_behavior == "never" and ".invoice-header" in self._selector:
            raise PWTimeout("locator.wait_for: Timeout 20000ms exceeded（票头一直未出现）")
        if (self._page.header_wait_behavior == "appear"
                and ".invoice-header" in self._selector):
            self._page.visible_header = self._page.full_header_text

    def inner_text(self):
        self._page.actions.append(("inner_text", self._selector))
        if ":visible" in self._selector:
            return self._page.visible_header
        return self._page.header_bare      # 裸 .invoice-header = 隐藏副本/未填充


class _FakePage:
    def __init__(self, fail_selector=None, fail_wait_selector=False):
        self.actions: list = []
        self.fail_selector = fail_selector
        self.fail_wait_selector = fail_wait_selector
        self.url = URL
        self.header_bare = ""                  # 裸 .invoice-header：实勘读到空串
        self.visible_header = "开票信息 电子发票 普通发票"   # :visible 且已填充
        self.full_header_text = "开票信息 电子发票 普通发票"
        self.header_wait_behavior = "already"  # already | appear | never

    def goto(self, url, **kw):
        self.actions.append(("goto", url, kw))

    def wait_for_selector(self, selector, **kw):
        self.actions.append(("wait_for_selector", selector, kw))
        if self.fail_wait_selector:
            raise PWTimeout(f"wait_for_selector: Timeout {kw.get('timeout')}ms exceeded")

    def locator(self, selector):
        return _FakeNode(self, selector)

    def wait_for_url(self, pattern, **kw):
        self.actions.append(("wait_for_url", getattr(pattern, "pattern", str(pattern)), kw))
        if not re.search(pattern, self.url):
            # 模拟确认票类后 SPA 导航到票面页
            self.url = URL.rsplit("?", 1)[0] + "/invoice-makeout?ruuid=1"
        if not re.search(pattern, self.url):
            raise PWTimeout("wait_for_url timeout")

    def wait_for_load_state(self, *a, **k):
        pass


def _session(page):
    """open_makeout_page 只用 session.page / session.delay / session.screenshot。"""
    shots: list = []
    sess = SimpleNamespace(
        page=page,
        delay=lambda *a, **k: None,
        screenshot=lambda name: shots.append(name) or f"<shot:{name}>",
    )
    return sess, shots


def _run(page, invoice_type="general"):
    from bot.tax_blue import open_makeout_page

    sess, shots = _session(page)
    open_makeout_page(sess, BLUE, invoice_type)
    return sess, shots


# ---------------------------------------------------------------------------
# 缺陷场景 1：立即开票按钮 15s 超时（本次实勘的现场）
# ---------------------------------------------------------------------------
def test_issue_button_timeout_yields_fillerror_with_screenshot(tmp_path):
    page = _FakePage(fail_selector=BLUE["entry"]["issue_button"]["selector"])

    from bot.tax_blue import FillError

    with pytest.raises(FillError) as ei:
        _run(page)

    err = ei.value
    assert not isinstance(err, PWTimeout), "必须是项目 FillError，不是 Playwright TimeoutError 裸抛"
    assert "issue_button" in str(err), f"消息要含失败步骤名，实际: {err}"
    assert URL in str(err), "消息要含当前 page.url 便于判断导航到哪了"
    assert "entry-failed" in str(err) and "entry-failed" in "<shot>" + str(err)
    assert str(err).count("entry-failed") >= 1
    # from e 保留原异常
    assert err.__cause__ is not None and isinstance(err.__cause__, PWTimeout)


# ---------------------------------------------------------------------------
# 缺陷场景 2：导航后页面迟迟没有可见按钮（wait_for_selector 超时）
# ---------------------------------------------------------------------------
def test_wait_selector_timeout_step_is_goto(tmp_path):
    page = _FakePage(fail_wait_selector=True)

    from bot.tax_blue import FillError

    with pytest.raises(FillError) as ei:
        _run(page)

    assert "goto" in str(ei.value), f"失败步骤应记为 goto，实际: {ei.value}"
    assert "entry-failed" in str(ei.value)
    # goto 确实发生在了失败之前
    assert any(a[0] == "goto" for a in page.actions)


# ---------------------------------------------------------------------------
# 正常路径：行为不变，且超时预算落到 click 参数上
# ---------------------------------------------------------------------------
def test_happy_path_no_screenshot_and_30s_click_timeout(tmp_path):
    page = _FakePage()
    sess, shots = _run(page)

    assert shots == [], "正常路径不应截图"
    acts = page.actions
    # 顺序：goto → wait_for_selector(button) → click 立即开票(timeout=30000) →
    # kind_select wait/click → kind_option → confirm(.last) → wait_for_url → header
    seq = [a[0] if a[0] != "click" else f"click:{a[1]}" for a in acts]
    assert seq.index("goto") < seq.index("wait_for_selector") < seq.index("click:button:has-text('立即开票')")
    # 显式 30s 超时（TDesign SPA 首次渲染慢于默认 15s）
    click_btn = next(a for a in acts if a[0] == "click" and a[1] == BLUE["entry"]["issue_button"]["selector"])
    assert click_btn[2].get("timeout") == 30000, f"立即开票 click 必须显式 30s，实际 {click_btn[2]}"
    wait_sel = next(a for a in acts if a[0] == "wait_for_selector")
    assert wait_sel[1] == "button" and wait_sel[2].get("state") == "visible"
    assert wait_sel[2].get("timeout") == 30000
    # 走完全程：header 等待+读过（:visible 且 filter 含票类），form_url 校验过
    assert ("inner_text", ".invoice-header:visible") in acts
    assert ("filter", ".invoice-header:visible", {"has_text": "普通发票"}) in acts
    assert any(a[0] == "wait_for" and a[1] == ".invoice-header:visible" for a in acts)
    assert any(a[0] == "wait_for_url" and "/blue-invoice-makeout/invoice-makeout" in a[1] for a in acts)


def test_special_invoice_type_uses_special_option(tmp_path):
    """票类参数正确传到选项匹配（special 票类 + 页头含专票文案 → 全程通过）。"""
    page = _FakePage()
    page.visible_header = "开票信息 电子发票 增值税专用发票"
    page.full_header_text = page.visible_header
    _run(page, invoice_type="special")
    # 选项过滤的正则里应含「增值税专用发票」
    opt_filt = next(a for a in page.actions
                    if a[0] == "filter" and a[1] == BLUE["kind_dialog"]["kind_option_prefix"])
    assert "增值税专用发票" in str(opt_filt[2]), f"special 票类未传到选项匹配: {opt_filt}"


# ---------------------------------------------------------------------------
# D-R3-2：票头异步填充 —— (a) 延迟出现 (b) 20s 内始终空 (c) 隐藏空副本 + 可见已填
# ---------------------------------------------------------------------------
FULL = "开票信息 电子发票 普通发票"


def test_DR32_header_appears_late_passes(tmp_path):
    """(a) 票类文案延迟出现：wait_for 期间填充 → 不抛，校验通过（修前必红：读一次空串）。"""
    page = _FakePage()
    page.visible_header = ""                    # 初始未填充（makeOutLoading 壳）
    page.header_wait_behavior = "appear"        # wait_for 时填充完成
    page.full_header_text = FULL
    sess, shots = _run(page)
    assert shots == [], "延迟出现最终应通过，不该截图"
    assert any(a == ("inner_text", ".invoice-header:visible") for a in page.actions)


def test_DR32_header_never_appears_fills_error(tmp_path):
    """(b) 20s 内始终空 → FillError（步骤 header）+ 截图 + 消息含实际读到的 ''。"""
    page = _FakePage()
    page.visible_header = ""
    page.header_bare = ""
    page.header_wait_behavior = "never"         # 20s 内一直没渲染出票类

    from bot.tax_blue import FillError, open_makeout_page

    sess, shots = _session(page)
    with pytest.raises(FillError) as ei:
        open_makeout_page(sess, BLUE, "general")

    msg = str(ei.value)
    assert "header" in msg, f"步骤名要在消息里，实际: {msg}"
    assert "20s 内未渲染出预期票类" in msg
    assert "''" in msg, f"消息要含实际读到的空串，实际: {msg}"
    assert "普通发票" in msg
    assert URL.split("?")[0] in msg or page.url in msg, f"消息要含当前 page.url，实际: {msg}"
    assert "entry-failed" in msg and "entry-failed" in shots


def test_DR32_hidden_empty_copy_visible_filled_copy(tmp_path):
    """(c) DOM 里先有隐藏空的 .invoice-header、后有可见含票类的 → 取可见那个通过。

    修前必红：旧代码 `locator(".invoice-header").first.inner_text()` 命中隐藏副本读 ''。
    新代码用 `:visible` + filter(has_text)，inner_text 也读 :visible 节点。"""
    page = _FakePage()
    page.header_bare = ""                       # 隐藏副本：空
    page.visible_header = FULL                  # 可见副本：已填充
    page.header_wait_behavior = "already"       # 可见副本一直在，wait 立即通过
    sess, shots = _run(page)

    assert shots == []
    # inner_text 必须读的是 ":visible" 节点，而不是裸 .invoice-header
    reads = [a for a in page.actions if a[0] == "inner_text"]
    assert reads and all(r[1] == ".invoice-header:visible" for r in reads), \
        f"inner_text 应读 :visible 节点，实际 {reads}"
