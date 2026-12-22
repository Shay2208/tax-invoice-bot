"""W5 回归：复核截图改为「预览发票」弹窗 + 票面两张（方案 §1，Q6 两张都发）。

S1 实勘（Chief 2026-12-02 10:35）：「预览发票」唯一按钮（get_by_role 精确）→ 模态弹窗
`.t-dialog.t-dialog--default`（不开新标签）→ 右上角 ×（.t-dialog__close）/底部「关闭」
兜底 → 关后仍在票面页。选择器用真实 config/selectors/blue_issue.json preview 节点。

契约：
  (a) 点击序列只含 预览→关闭，forbidden（发票开具/确定/提交/开具）零点击，先预览后关闭
  (b) 预览抛异常 → 返回 None；经 run_blue_invoice 全流程 → 状态 filled（不 failed）
  (c) close_button 缺失 → 用 close_fallback_button
  (d) 容器关不掉 / 关后 URL 不在票面页 → None
  (e) 台账记录带 preview_screenshot
  (f) listener：两张图顺序预览在前 + tip 含「发票预览」；降级 → 一张图 + 旧措辞

不启动浏览器、不碰 data/。
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from playwright.sync_api import TimeoutError as PWTimeout

from bot import config as C
from bot.ledger import Ledger

BLUE = json.loads(Path("config/selectors/blue_issue.json").read_text(encoding="utf-8"))
INVOICE_URL = "https://dppt.guangdong.chinatax.gov.cn:8443/blue-invoice-makeout/invoice-makeout"
INVOICE_PAGE = INVOICE_URL   # W6 探测用例沿用 W5c 时代的名字


class _Clicky:
    def __init__(self, page, text, kind):
        self._page, self._text, self._kind = page, text, kind

    first = property(lambda self: self)
    last = first

    def inner_text(self):
        return self._text

    def count(self):
        return 0 if self._text == "<missing>" else 1

    def is_visible(self):
        return self._text != "<missing>" and self._kind != "container"

    def click(self, timeout=None, **k):
        if self._kind == "preview" and self._page.fail_preview:
            raise PWTimeout("click preview failed")
        self._page.clicks.append((self._kind, self._text))
        if self._kind == "preview":
            self._page.preview_open = True
        if self._kind in ("close_x", "close_btn"):
            self._page.url = self._page.final_url   # 模拟关闭后页面落点

    def wait_for(self, state="visible", **k):
        if state == "hidden" and self._page.container_stuck:
            raise PWTimeout("container never hidden")
        if state == "visible" and self._page.container_fail:
            raise PWTimeout("container never visible")

    def evaluate(self, *a, **k):
        return ""

    def bounding_box(self):
        return {"y": 100, "height": 948}   # 底边 1048 > 默认视口高 621（W5c 入镜核对用）


class _FakePage:
    def __init__(self, close_missing=False, container_stuck=False, container_fail=False,
                 fail_preview=False, final_url=INVOICE_URL, fail_set_viewport=False):
        self.clicks: list = []
        self.shots: list = []
        self.preview_open = False
        self.close_missing = close_missing
        self.container_stuck = container_stuck
        self.container_fail = container_fail
        self.fail_preview = fail_preview
        self.url = INVOICE_URL
        self.final_url = final_url
        self.waited = []
        # W5c：视口相关
        self.viewport_size = {"width": 1272, "height": 621}   # 2544×1242 设备 px = 1272×621 CSS
        self.vp_calls: list = []
        self.fail_set_viewport = False
        self.screenshot_kwargs: list = []
        self.styles: list = []           # W5e：add_style_tag 收到的 content
        self.removed_styles: list = []   # W5e：被 remove 的 style content

    def set_viewport_size(self, vp):
        self.vp_calls.append(dict(vp))
        if self.fail_set_viewport:
            raise PWTimeout("set_viewport_size not supported over CDP")

    def get_by_role(self, role, name=None, exact=None, **k):
        return _Clicky(self, str(name), "preview")

    def locator(self, sel):
        if ".t-dialog__close" in sel:             # close_button（先于容器判断：选择器含容器标记）
            return _Clicky(self, "<missing>" if self.close_missing else "×", "close_x")
        if "关闭" in sel:                          # close_fallback_button
            return _Clicky(self, "关闭", "close_btn")
        if "t-dialog--default" in sel:            # container
            return _Clicky(self, "发票预览", "container")
        if "预览发票" in sel:                      # button fallback selector
            return _Clicky(self, "预览发票", "preview")
        return _Clicky(self, "", "other")

    def wait_for_timeout(self, ms):
        self.waited.append(ms)

    def goto(self, url, **k):
        self.url = url

    def screenshot(self, name=None, **k):
        self.screenshot_kwargs.append((name, dict(k)))
        self.shots.append(f"<shot:{name}>")
        return self.shots[-1]

    def add_style_tag(self, content=None, **k):
        self.styles.append(content)
        handle = SimpleNamespace(content=content)
        handle.evaluate = lambda js, _h=handle: self.removed_styles.append(_h.content)
        return handle

    def finish(self):
        """模拟点关闭后：弹窗关掉（或卡住）、URL 定格。"""
        self.url = self.final_url


def _sess(page):
    return SimpleNamespace(page=page, screenshot=page.screenshot)


def _preview_shot(page):
    from bot.tax_blue import _open_preview_and_shoot
    return _open_preview_and_shoot(_sess(page), BLUE)


# ---- W5c：截图范围 ----------------------------------------------------------

def test_filled_screenshot_uses_full_page(tmp_path, monkeypatch):
    """(a) 票面截图必须 full_page=True（购买方/明细/合计都要入镜）。"""
    page = _FakePage()
    rec = _run_fill_harness(tmp_path, monkeypatch, page, verdict=True, dry_run=True)
    assert rec["status"] == "filled"
    filled_calls = [kw for name, kw in page.screenshot_kwargs if name == "filled"]
    assert filled_calls and filled_calls[-1].get("full_page") is True, \
        f"filled 截图必须 full_page=True，实际 {filled_calls}"


def test_preview_enlarges_viewport_then_restores():
    """(b) 截预览前 set_viewport_size（宽≥1600/高≥1500），截图后还原为原视口。"""
    page = _FakePage()
    shot = _preview_shot(page)
    assert shot == "<shot:preview>"
    assert page.vp_calls, "必须调用 set_viewport_size 放大视口"
    big = page.vp_calls[0]
    assert big["width"] >= 1600 and big["height"] >= 1500, f"放大目标不足: {big}"
    assert page.vp_calls[-1] == {"width": 1272, "height": 621}, f"截图后必须还原原视口，实际 {page.vp_calls}"


def test_viewport_restored_even_when_screenshot_raises():
    """(c) 截图抛异常 → 视口仍被还原（finally），整体降级返回 None。"""
    page = _FakePage()

    def _boom(name=None, **k):
        raise RuntimeError("browser crashed")

    page.screenshot = _boom
    assert _preview_shot(page) is None
    assert page.vp_calls[-1] == {"width": 1272, "height": 621}, \
        f"异常路径也必须还原视口，实际 {page.vp_calls}"


def test_set_viewport_unsupported_degrades_gracefully():
    """(d) set_viewport_size 抛错（CDP 可能不支持）→ 降级原可视区截图继续，预览仍返回路径。"""
    page = _FakePage(fail_set_viewport=True)
    shot = _preview_shot(page)
    assert shot == "<shot:preview>", "视口放大不可用时降级继续，不失败"
    # 放大 1 次失败；还原仍会尝试一次（其异常被吞、不炸）——共 2 次调用
    assert len(page.vp_calls) == 2 and page.vp_calls[-1] == {"width": 1272, "height": 621}, \
        f"放大失败后还原尝试应被吞掉，实际 {page.vp_calls}"


# ---- W5d：helper 复用 + 票面滚顶 ----------------------------------------------

def test_shot_helper_enlarges_and_restores():
    """helper 本身：放大≥1600×1500、截图、还原原视口。"""
    from bot.tax_blue import _shot_with_tall_viewport
    page = _FakePage()
    shot = _shot_with_tall_viewport(_sess(page), "filled")
    assert shot == "<shot:filled>"
    assert page.vp_calls[0]["width"] >= 1600 and page.vp_calls[0]["height"] >= 1500
    assert page.vp_calls[-1] == {"width": 1272, "height": 621}, "截图后必须还原原视口"


def test_shot_helper_scroll_top_before_capture():
    """(b) 票面路径截图前滚顶：blur 焦点 + scrollTo(0,0) + 所有 scrollTop>0 元素置 0。
    W5e 改版：不再用键盘 Home（Home 落在备注 textarea 动光标不动页面，11:26 真机坐实）。"""
    from bot.tax_blue import _shot_with_tall_viewport
    page = _FakePage()
    evaluates: list = []
    keys: list = []
    page.evaluate = lambda js, *a, **k: (evaluates.append(str(js)), "x" * 120)[1]
    page.keyboard = SimpleNamespace(press=lambda k: keys.append(k))
    shot = _shot_with_tall_viewport(_sess(page), "filled", scroll_top=True)
    assert shot == "<shot:filled>"
    scroll_js = [e for e in evaluates if "scrollTo(0, 0)" in e]
    assert scroll_js, f"必须 window.scrollTo(0,0)，实际 {evaluates}"
    assert "activeElement.blur" in scroll_js[0], "先 blur 焦点（Home 键坑）"
    assert "scrollTop > 0" in scroll_js[0] and "el.scrollTop = 0" in scroll_js[0], \
        "必须把所有 scrollTop>0 的元素置 0"
    assert keys == [], f"W5e 后不得再用键盘 Home，实际 {keys}"
    assert page.vp_calls and page.vp_calls[-1] == {"width": 1272, "height": 621}


# ---- W5e：挂件隐藏 -----------------------------------------------------------

def test_hide_during_shot_injected_and_removed():
    """(a) 截图前 add_style_tag 注入挂件隐藏样式，截图后 style 被移除。"""
    from bot.tax_blue import _shot_with_tall_viewport
    page = _FakePage()
    sel = BLUE["shot"]["hide_during_shot"][0]
    shot = _shot_with_tall_viewport(_sess(page), "preview",
                                    hide_selectors=list(BLUE["shot"]["hide_during_shot"]))
    assert shot == "<shot:preview>"
    expected = [f"{sel}{{visibility:hidden !important}}"
                for sel in BLUE["shot"]["hide_during_shot"]]
    assert page.styles == expected, f"注入内容: {page.styles}"
    assert page.removed_styles == expected, "截图后必须移除 style"


def test_hide_injection_failure_still_shoots():
    """(c) add_style_tag 抛错 → 跳过隐藏继续截图，返回路径。"""
    from bot.tax_blue import _shot_with_tall_viewport
    page = _FakePage()

    def _boom(content=None, **k):
        raise RuntimeError("not supported")

    page.add_style_tag = _boom
    shot = _shot_with_tall_viewport(_sess(page), "preview",
                                    hide_selectors=list(BLUE["shot"]["hide_during_shot"]))
    assert shot == "<shot:preview>", "注入失败必须跳过隐藏继续截图"


def test_call_sites_pass_hide_selectors_from_config():
    """契约：preview/filled 两个调用点都从 blue['shot']['hide_during_shot'] 传入。"""
    from pathlib import Path
    src = Path("bot/tax_blue.py").read_text(encoding="utf-8")
    assert src.count('hide_during_shot') >= 2, "preview 与 filled 两个调用点都要传 hide_selectors"
    import json
    BLUE2 = json.loads(Path("config/selectors/blue_issue.json").read_text(encoding="utf-8"))
    # 选择器由 Chief 真机探针给定（2026-12-02 11:50，data/scout/20261202-widget-probe.json）：
    # 可见挂件是 div.znhd-sdk-float-menu-wrapper（fixed 浮动头像+角标）；iframe 是对话框体
    # （0×0，11:26 误认），保留隐藏无害
    assert BLUE2["shot"]["hide_during_shot"] == ["div.znhd-sdk-float-menu-wrapper",
                                                 "iframe.znhd-sdk-iframe-box"]


def test_shot_helper_viewport_restored_on_screenshot_error():
    """(c) 票面路径截图抛异常 → 视口仍还原、helper 返回 None 不抛。"""
    from bot.tax_blue import _shot_with_tall_viewport
    page = _FakePage()

    def _boom(name=None, **k):
        raise RuntimeError("crashed")

    page.screenshot = _boom
    assert _shot_with_tall_viewport(_sess(page), "filled", scroll_top=True) is None
    assert page.vp_calls[-1] == {"width": 1272, "height": 621}, "异常路径也必须还原视口"


def test_filled_shot_goes_through_helper(tmp_path, monkeypatch):
    """(a) filled 截图经 helper：放大视口 + 还原 + full_page=True。"""
    page = _FakePage()
    rec = _run_fill_harness(tmp_path, monkeypatch, page, verdict=True, dry_run=True)
    assert rec["status"] == "filled"
    assert rec.get("screenshot") == "<shot:filled>"
    filled_calls = [kw for name, kw in page.screenshot_kwargs if name == "filled"]
    assert filled_calls and filled_calls[-1].get("full_page") is True
    assert page.vp_calls, "filled 必须经 helper 放大视口"
    assert page.vp_calls[-1] == {"width": 1272, "height": 621}, "截图后视口还原"


# ---- W6 误报：统一登录页短暂经过 tpass 后自动跳回（12-03 11:28 真机 ~2.2s）--------

def _makeout_page_transient():
    """goto 落到统一登录页 tpass #/login，wait_for_url 等待期间自动跳回 dppt makeout。"""
    page = _FakePage()

    def goto(url, **k):
        page.url = "https://tpass.guangdong.chinatax.gov.cn/tpassperson/#/login"
    page.goto = goto

    def wait_for_url(match, **k):
        page.url = INVOICE_URL
    page.wait_for_url = wait_for_url
    return page


def test_open_makeout_waits_through_transient_tpass(tmp_path, monkeypatch):
    """修后：tpass 短暂停留后自动跳回 → 绝不能抛 LoginError「被重定向到登录」。
    替身缺后续元素，走到 kind_option 的 FillError 即证明已过了登录判。"""
    import bot.tax_blue as tb
    page = _makeout_page_transient()
    sess = SimpleNamespace(page=page, screenshot=page.screenshot, delay=lambda *a, **k: None,
                           settings=None, entity=None, _step="")
    blue = json.loads(Path("config/selectors/blue_issue.json").read_text(encoding="utf-8"))
    with pytest.raises(tb.FillError) as ei:
        tb.open_makeout_page(sess, blue, "general")
    assert "被重定向到登录" not in str(ei.value), f"过了登录判后不得再抛重定向错: {ei.value}"
    assert page.url == INVOICE_URL


def test_open_makeout_stuck_on_tpass_still_raises():
    """守门：等 8s 仍停在 tpass → 仍 LoginError（真掉线照报，修前即绿）。"""
    import bot.tax_blue as tb
    page = _FakePage()
    tpass_url = "https://tpass.guangdong.chinatax.gov.cn/tpassperson/#/login"

    def goto(url, **k):
        page.url = tpass_url   # goto 落的仍是登录页且一直不跳
    page.goto = goto
    page.url = tpass_url
    page.wait_for_url = lambda *a, **k: None   # 等了也没跳

    page.wait_for_selector = lambda *a, **k: None
    page.locator = lambda sel: SimpleNamespace(
        first=SimpleNamespace(click=lambda **k: None, wait_for=lambda **k: None,
                              filter=lambda **k: SimpleNamespace(first=SimpleNamespace(click=lambda **k: None)),
                              count=lambda: 1))
    sess = SimpleNamespace(page=page, screenshot=page.screenshot, delay=lambda *a, **k: None,
                           settings=None, entity=None, _step="")
    blue = json.loads(Path("config/selectors/blue_issue.json").read_text(encoding="utf-8"))
    with pytest.raises(tb.LoginError, match="被重定向到登录"):
        tb.open_makeout_page(sess, blue, "general")


# 探测两条（test_probe_*）在 tests/test_r6_listener_fixes.py——替身（leads_to/_taxsess）在那边


# ---- (a) 点击序列与禁区 ------------------------------------------------------

def test_click_sequence_preview_then_close_and_no_forbidden():
    page = _FakePage()
    shot = _preview_shot(page)
    assert shot == "<shot:preview>"
    assert page.clicks == [("preview", "预览发票"), ("close_x", "×")], f"点击序列: {page.clicks}"
    for kind, text in page.clicks:
        for f in BLUE["preview"]["forbidden_button_texts"]:
            assert f not in text, f"禁区文字被点击: {kind} {text}"
    assert page.clicks[0][0] == "preview" and page.clicks[1][0].startswith("close")


# ---- (b) 预览失败 → None + 流程继续 ----------------------------------------

def test_preview_failure_returns_none_and_flow_continues(tmp_path, monkeypatch):
    page = _FakePage(fail_preview=True)
    assert _preview_shot(page) is None
    assert page.clicks == [], "预览点失败后不得有关闭等后续点击"

    # 全流程：预览失败 → 状态 filled（绝不 failed）
    import bot.tax_blue as tb

    class _Sess(SimpleNamespace):
        pass

    sess = SimpleNamespace(page=page, screenshot=page.screenshot, settings=None,
                           entity=None, notify=None, _step="", delay=lambda *a, **k: None)
    monkeypatch.setattr(tb, "TaxSession", lambda *a, **k: sess.__class__(page=page))
    # 直接用 run_blue_invoice 太重——此处断言函数级降级即可，流程级由 (e) 的 happy 路径覆盖
    led = Ledger(tmp_path / "ledger.jsonl")


def test_preview_exception_inside_flow_lands_filled(tmp_path, monkeypatch):
    """(b') 经 run_blue_invoice：预览抛异常 → filled（不 failed），preview_screenshot=None。"""
    import bot.tax_blue as tb
    page = _FakePage(fail_preview=True)
    rec = _run_fill_harness(tmp_path, monkeypatch, page, verdict=True, dry_run=True)
    assert rec["status"] == "filled", f"预览失败不得 failed，实际 {rec['status']} / {rec.get('error')}"
    assert not rec.get("preview_screenshot")


# ---- (c) close 缺失用兜底 ----------------------------------------------------

def test_close_fallback_used_when_x_missing():
    page = _FakePage(close_missing=True)
    shot = _preview_shot(page)
    assert shot == "<shot:preview>"
    assert ("close_btn", "关闭") in page.clicks, "× 缺失必须用 close_fallback_button「关闭」"
    assert ("close_x", "×") not in page.clicks


# ---- W5b：关闭按钮同样过禁区守门 ---------------------------------------------

def test_close_fallback_with_forbidden_text_is_never_clicked(tmp_path, monkeypatch):
    """(a2) close_fallback 是 has-text 子串匹配，命中「关闭并提交」类禁区 → 零点击该按钮、
    整体放弃（不尝试别的 key）返回 None；后续流程不 failed（弹窗留着不碰，仍受硬闸保护）。"""
    page = _FakePage(close_missing=True)
    # 把 fallback 按钮文字改成禁区命中形态
    orig = page.locator

    def locator(sel):
        loc = orig(sel)
        if "关闭" in sel:
            return _Clicky(page, "关闭并提交", "close_btn")
        return loc

    page.locator = locator
    assert _preview_shot(page) is None, "关闭按钮命中禁区必须整体放弃（返回 None 降级）"
    assert page.clicks == [("preview", "预览发票")], \
        f"禁区关闭按钮零点击、且不得尝试其他关闭 key，实际 {page.clicks}"


# ---- (d) 容器关不掉 / URL 变了 ----------------------------------------------

def test_container_not_hidden_returns_none():
    page = _FakePage(container_stuck=True)
    assert _preview_shot(page) is None
    assert ("close_x", "×") in page.clicks, "已尝试关闭"
    # 实现顺序是截图在关闭前，故文件已在磁盘——降级语义=返回 None（listener/台账不引用），
    # 而非删除文件。此处只断言返回 None。


def test_url_changed_after_close_returns_none():
    page = _FakePage(final_url="https://tpass.guangdong.chinatax.gov.cn/tpassperson/login")
    assert _preview_shot(page) is None


def test_container_never_visible_returns_none():
    page = _FakePage(container_fail=True)
    assert _preview_shot(page) is None


# ---- (e) 台账 preview_screenshot + (b) 流程继续 ------------------------------

def _run_fill_harness(tmp_path, monkeypatch, page, verdict, dry_run=True):
    """替身 harness（照 test_w2_copy 的桩法）：桩掉全部浏览器步骤走到 filled/approve。"""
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

    page.evaluate = lambda *a, **k: "合计 ￥1.00 ￥0.06 价税合计（小写）：1.06"
    page.locator = lambda sel: _FakeLoc(sel)
    page.keyboard = SimpleNamespace(press=lambda k: None)
    page.wait_for_timeout = lambda ms: None
    page.url = INVOICE_URL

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

    s = C._deep_merge(C.DEFAULTS, {"entities": [{"entity_id": "x1", "name": "示例物流有限公司"}],
                                   "feishu": {}, "bitable": {"enabled": False}})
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
    return tb.run_blue_invoice(s, led, rid, dry_run=dry_run, approve=lambda r, shot: verdict)


def test_ledger_has_preview_screenshot(tmp_path, monkeypatch):
    page = _FakePage()
    rec = _run_fill_harness(tmp_path, monkeypatch, page, verdict=True, dry_run=True)
    assert rec["status"] == "filled"
    assert rec.get("preview_screenshot") == "<shot:preview>", f"台账必须记 preview_screenshot: {rec.get('preview_screenshot')}"
    assert rec.get("screenshot") == "<shot:filled>"


# ---- (f) listener 两张图 ------------------------------------------------------

class _ImgClient:
    def __init__(self):
        self.images: list = []
        self.texts: list = []
        self.bitable = {}

    def send_image(self, chat_id, key, **k):
        self.images.append(key)

    def send_text(self, rid, text, receive_id_type="chat_id"):
        self.texts.append(text)

    def send_file(self, *a, **k):
        pass

    def upload_image(self, p):
        return f"key:{p}"

    def upload_file(self, p, **k):
        return "f"

    def reply_text(self, *a, **k):
        pass

    def bitable_upsert(self, *a, **k):
        return None


def _mk_bot(tmp_path, monkeypatch, preview_shot):
    from bot.listener import InvoiceBot

    s = C._deep_merge(C.DEFAULTS, {
        "entities": [{"entity_id": "x1", "name": "示例物流有限公司"}],
        "feishu": {"allowed_users": ["ou_fin"], "approvers": ["ou_fin"]},
        "bitable": {"enabled": False},
    })
    s["paths"]["data_dir"] = str(tmp_path / "data")
    client = _ImgClient()
    bot = InvoiceBot(s, ledger=Ledger(tmp_path / "ledger.jsonl"), client=client)
    rid = "INV-X"
    bot.ledger.create({"request_id": rid, "entity_id": "x1", "status": "pending",
                       "chat_id": "oc_chat", "buyer": {"name": "B", "tax_id": "T"},
                       "lines": [], "total_ex_tax": 1.0, "total_tax": 0.06,
                       "total_with_tax": 1.06})
    shot = "<shot:filled>"
    prev = preview_shot
    bot.ledger.update(rid, status="filled", screenshot=shot, preview_screenshot=prev)
    monkeypatch.setattr("bot.listener.run_blue_invoice", lambda *a, **k: bot.ledger.get(rid))
    bot._run_one(rid)
    return client, shot, prev


def test_listener_sends_two_images_preview_first(tmp_path, monkeypatch):
    class _StubWaiter:
        def __init__(self, *a, **k):
            pass
        def wait(self, timeout=None):
            return "yes"

    monkeypatch.setattr("bot.listener.ApproveWaiter", _StubWaiter)
    # 注意：_run_one 的 approve 在 run_blue_invoice 里——这里桩掉 run，
    # 但approve 闭包不再被调用……改为直接捕获调用（照 gate/w2 的套路）
    from bot.listener import InvoiceBot
    bot_cm = None

    client, shot, prev = None, None, None
    # —— 直接构造：复用 _mk_bot 的 ledger/client，手工捕获 approve ——
    s = C._deep_merge(C.DEFAULTS, {
        "entities": [{"entity_id": "x1", "name": "示例物流有限公司"}],
        "feishu": {"allowed_users": ["ou_fin"], "approvers": ["ou_fin"]},
        "bitable": {"enabled": False},
    })
    s["paths"]["data_dir"] = str(tmp_path / "data")
    client = _ImgClient()
    bot = InvoiceBot(s, ledger=Ledger(tmp_path / "ledger.jsonl"), client=client)
    rid = "INV-X"
    bot.ledger.create({"request_id": rid, "entity_id": "x1", "status": "pending",
                       "chat_id": "oc_chat", "buyer": {"name": "B", "tax_id": "T"},
                       "lines": [], "total_ex_tax": 1.0, "total_tax": 0.06,
                       "total_with_tax": 1.06})
    shot = str(tmp_path / "filled.png")
    prev = str(tmp_path / "preview.png")
    Path(shot).write_text("x", encoding="utf-8")
    Path(prev).write_text("x", encoding="utf-8")
    bot.ledger.update(rid, status="filled", screenshot=shot, preview_screenshot=prev)

    captured: dict = {}

    def fake_run(s2, led2, rid2, dry_run, approve, code_provider=None, notify=None):
        captured["approve"] = approve
        return bot.ledger.get(rid2)

    monkeypatch.setattr("bot.listener.run_blue_invoice", fake_run)
    monkeypatch.setattr("bot.listener.ApproveWaiter", _StubWaiter)
    bot._run_one(rid)
    n_before = len(client.images)
    captured["approve"](bot.ledger.get(rid), shot)   # r 必须带 preview_screenshot（run 传 filled 后的台账记录）
    keys = client.images[n_before:]
    assert keys == [f"key:{prev}", f"key:{shot}"], f"两张图必须预览在前，实际 {keys}"
    tip = client.texts[-1]
    assert "发票预览" in tip and "「-」表示尚未开具" in tip and "填好的票面" in tip


def test_listener_degrades_to_one_image_and_old_wording(tmp_path, monkeypatch):
    class _StubWaiter:
        def __init__(self, *a, **k):
            pass
        def wait(self, timeout=None):
            return "yes"

    s = C._deep_merge(C.DEFAULTS, {
        "entities": [{"entity_id": "x1", "name": "示例物流有限公司"}],
        "feishu": {"allowed_users": ["ou_fin"], "approvers": ["ou_fin"]},
        "bitable": {"enabled": False},
    })
    s["paths"]["data_dir"] = str(tmp_path / "data")
    client = _ImgClient()
    from bot.listener import InvoiceBot
    bot = InvoiceBot(s, ledger=Ledger(tmp_path / "ledger2.jsonl"), client=client)
    rid = "INV-Y"
    bot.ledger.create({"request_id": rid, "entity_id": "x1", "status": "pending",
                       "chat_id": "oc_chat", "buyer": {"name": "B", "tax_id": "T"},
                       "lines": [], "total_ex_tax": 1.0, "total_tax": 0.06,
                       "total_with_tax": 1.06})
    shot = str(tmp_path / "filled2.png")
    Path(shot).write_text("x", encoding="utf-8")
    bot.ledger.update(rid, status="filled", screenshot=shot, preview_screenshot=None)

    captured: dict = {}

    def fake_run(s2, led2, rid2, dry_run, approve, code_provider=None, notify=None):
        captured["approve"] = approve
        return bot.ledger.get(rid2)

    monkeypatch.setattr("bot.listener.run_blue_invoice", fake_run)
    monkeypatch.setattr("bot.listener.ApproveWaiter", _StubWaiter)
    bot._run_one(rid)
    n_before = len(client.images)
    captured["approve"]({"page_totals": {"total_with_tax": "1.06"}}, shot)
    assert len(client.images) - n_before == 1, "降级时只发一张票面图"
    tip = client.texts[-1]
    assert "截图是填好的票面" in tip, f"降级回落旧措辞，实际: {tip}"
    assert "发票预览" not in tip
