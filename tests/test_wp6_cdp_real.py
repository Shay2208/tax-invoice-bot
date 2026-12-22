"""WP6 CDP 附着真实形状回归（connect_over_cdp 返回 Browser 不是 BrowserContext）。

事故（WP6 CDP 首次真跑，2026-12-01）：`connect_over_cdp` 成功 →
`self.ctx.set_default_timeout(15000)` → AttributeError: 'Browser' object has no
attribute 'set_default_timeout' → rc=1。当时的假 Playwright 替身让 connect_over_cdp
返回了带 set_default_timeout 的假对象，形状错了所以没抓到。

修复后的契约：
  1. ctx = browser.contexts[0]（Browser 本身没有 set_default_timeout，绝不能当 ctx 用）
  2. 工作页优先选 URL 含 chinatax 的（pages 里混着扩展页，盲取 [0] 会选错）
  3. contexts 空 → browser.new_context()；无税局页 → 取最后一个；无任何 page → new_page + goto 门户
  4. stop() 在 CDP 模式只 _pw.stop() 断开连接，ctx.close / browser.close 都不调

替身刻意按**真实形状**构造：FakeBrowser 没有 set_default_timeout，
任何把它当 ctx 用的代码都会当场 AttributeError（修前的代码在这套替身上必炸）。
不启动浏览器、不碰 data/browser-profile/。
"""
from __future__ import annotations

from pathlib import Path

import pytest

from bot import config as C

ENTITY = {
    "entity_id": "x1", "name": "示例物流有限公司", "tax_id": "91440400MADEMO0001",
    "username": "u", "password_key": "k", "is_default": True, "finance_open_ids": ["ou_fin"],
}
PORTAL = "https://etax.guangdong.chinatax.gov.cn:8443/"
CHINATAX_PAGE_URL = "https://dppt.guangdong.chinatax.gov.cn:8443/blue-invoice-makeout?ruuid=1"
EXT_PAGE_URL = "chrome-extension://abcdef/background.html"
BLANK_PAGE_URL = "about:blank"


class _FakePage:
    def __init__(self, url="", owner=None):
        self.url = url
        self._owner = owner
        self.gotos: list = []
        self.closed = False

    def goto(self, url, **kw):
        self.gotos.append(url)
        self.url = url

    def close(self):
        self.closed = True


class _FakeContext:
    """按真实 BrowserContext 形状：有 set_default_timeout / pages / new_page / close。"""

    def __init__(self, pages=None):
        self.pages = list(pages or [])
        self.set_default_timeout_calls: list = []
        self.closed = False
        self.new_pages: list = []

    def set_default_timeout(self, ms):
        self.set_default_timeout_calls.append(ms)

    def new_page(self):
        p = _FakePage(owner=self)
        self.pages.append(p)
        self.new_pages.append(p)
        return p

    def close(self):
        self.closed = True


class _FakeBrowser:
    """按**真实 Browser 形状**：没有 set_default_timeout（这是本次事故的根因），
    有 contexts 列表和 new_context()。谁把它当 ctx 用就当场 AttributeError。"""

    def __init__(self, contexts):
        self.contexts = list(contexts)
        self.close_called = False
        self.new_context_called = False

    def new_context(self):
        self.new_context_called = True
        ctx = _FakeContext()
        self.contexts.append(ctx)
        return ctx

    def close(self):
        self.close_called = True


class _FakeChromium:
    def __init__(self, browser):
        self._browser = browser
        self.connect_urls: list = []

    def connect_over_cdp(self, url):
        self.connect_urls.append(url)
        return self._browser

    def launch_persistent_context(self, **kw):  # pragma: no cover - CDP 模式不应走到
        raise AssertionError("CDP 模式不得 launch")


class _FakePW:
    def __init__(self, browser):
        self.chromium = _FakeChromium(browser)
        self.stopped = False

    def stop(self):
        self.stopped = True


def _settings(tmp_path) -> dict:
    s = C._deep_merge(C.DEFAULTS, {
        "entities": [dict(ENTITY)],
        "feishu": {},
        "bitable": {"enabled": False},
    })
    s["paths"]["data_dir"] = str(tmp_path / "data")
    s["tax"]["cdp_port"] = 9222
    return s


def _make_session(tmp_path, browser, monkeypatch):
    import bot.tax_session as ts

    monkeypatch.setattr(ts, "sync_playwright",
                        lambda: types_start(_FakePW(browser)))
    return ts.TaxSession(_settings(tmp_path), dict(ENTITY))


class types_start:
    """simulate sync_playwright() -> .start() -> FakePW"""

    def __init__(self, pw):
        self._pw = pw

    def start(self):
        return self._pw


# ---------------------------------------------------------------------------
# ① 真实形状：contexts 里有扩展页 + 税局页
# ---------------------------------------------------------------------------
def test_cdp_ctx_is_contexts0_and_page_is_chinatax(tmp_path, monkeypatch):
    """Browser 没有 set_default_timeout —— 修前代码在这里当场 AttributeError；
    修复后 ctx 取 contexts[0]，工作页选 chinatax 那个。"""
    chinatax = _FakePage(CHINATAX_PAGE_URL)
    ext = _FakePage(EXT_PAGE_URL)
    blank = _FakePage(BLANK_PAGE_URL)
    ctx = _FakeContext(pages=[blank, ext, chinatax])
    browser = _FakeBrowser(contexts=[ctx])
    sess = _make_session(tmp_path, browser, monkeypatch)

    sess.start()   # 修前这里抛 AttributeError: 'Browser' object has no attribute 'set_default_timeout'

    assert sess.ctx is ctx, "ctx 必须是 browser.contexts[0]"
    assert sess.page is chinatax, f"工作页必须选 chinatax 页，实际 {sess.page.url!r}"
    assert ctx.set_default_timeout_calls == [15000]
    assert browser.new_context_called is False
    sess.stop()


def test_browser_shape_is_dangerous(tmp_path):
    """防回归自证：FakeBrowser 确实没有 set_default_timeout（修前代码必炸的形状）。"""
    b = _FakeBrowser(contexts=[_FakeContext()])
    assert not hasattr(b, "set_default_timeout"), "替身失去真实形状，测试失去意义"


# ---------------------------------------------------------------------------
# ② contexts 为空 → new_context
# ---------------------------------------------------------------------------
def test_cdp_empty_contexts_creates_new_context(tmp_path, monkeypatch):
    browser = _FakeBrowser(contexts=[])
    sess = _make_session(tmp_path, browser, monkeypatch)

    sess.start()

    assert browser.new_context_called is True
    assert sess.ctx is browser.contexts[0]
    # 新 context 无 page → new_page + goto 门户
    assert sess.page is not None
    assert PORTAL in (sess.page.gotos or [""]), f"新开 page 应导航到门户，实际 gotos={sess.page.gotos}"
    sess.stop()


# ---------------------------------------------------------------------------
# ③ pages 里没有 chinatax → 取最后一个
# ---------------------------------------------------------------------------
def test_cdp_no_chinatax_page_takes_last(tmp_path, monkeypatch):
    p1 = _FakePage(BLANK_PAGE_URL)
    p2 = _FakePage(EXT_PAGE_URL)
    ctx = _FakeContext(pages=[p1, p2])
    browser = _FakeBrowser(contexts=[ctx])
    sess = _make_session(tmp_path, browser, monkeypatch)

    sess.start()

    assert sess.page is p2, f"无税局页时应取最后一个 page，实际 {sess.page.url!r}"
    assert sess.page.gotos == [], "已有 page 不应重新导航门户"
    sess.stop()


# ---------------------------------------------------------------------------
# ④ pages 为空 → new_page + goto 门户
# ---------------------------------------------------------------------------
def test_cdp_context_with_no_pages_goes_to_portal(tmp_path, monkeypatch):
    ctx = _FakeContext(pages=[])
    browser = _FakeBrowser(contexts=[ctx])
    sess = _make_session(tmp_path, browser, monkeypatch)

    sess.start()

    assert sess.page is ctx.new_pages[0], "应通过 ctx.new_page() 建 page"
    assert PORTAL in (sess.page.gotos or [""])
    sess.stop()


# ---------------------------------------------------------------------------
# ⑤ stop()：CDP 模式只断开连接，不关浏览器也不关 ctx
# ---------------------------------------------------------------------------
def test_cdp_stop_never_closes_browser_or_context(tmp_path, monkeypatch):
    chinatax = _FakePage(CHINATAX_PAGE_URL)
    ctx = _FakeContext(pages=[chinatax])
    browser = _FakeBrowser(contexts=[ctx])
    sess = _make_session(tmp_path, browser, monkeypatch)

    sess.start()
    pw = sess._pw          # start() 之后才拿引用（start 前是 None）
    sess.stop()

    assert ctx.closed is False, "CDP 模式绝不能 ctx.close（用户的窗口/标签页）"
    assert browser.close_called is False, "CDP 模式绝不能 browser.close（会清掉创建的 context）"
    assert pw.stopped is True, "连接本身要断开"
    for pg in ctx.pages:
        assert pg.closed is False, "任何 page 都不该被关"
    assert sess.ctx is None and sess.page is None and sess._pw is None


# ---------------------------------------------------------------------------
# ⑥ connect 失败仍给可读 LoginError（原行为保留）
# ---------------------------------------------------------------------------
def test_cdp_connect_failure_raises_login_error(tmp_path, monkeypatch):
    import bot.tax_session as ts

    class _BadChromium:
        def connect_over_cdp(self, url):
            raise RuntimeError("ECONNREFUSED")

    class _BadPW:
        chromium = _BadChromium()
        stopped = False

        def stop(self):
            self.stopped = True

    monkeypatch.setattr(ts, "sync_playwright", lambda: types_start(_BadPW()))
    sess = ts.TaxSession(_settings(tmp_path), dict(ENTITY))

    with pytest.raises(ts.LoginError) as ei:
        sess.start()
    assert "CDP 附着失败" in str(ei.value)
    assert "remote-debugging-port" in str(ei.value)
    # _pw 已被 stop 清理，无泄漏
    assert sess._pw is None
