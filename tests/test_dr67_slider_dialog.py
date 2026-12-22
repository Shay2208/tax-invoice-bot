"""D-R6-7 回归：登录滑块漏检导致盲点「登录」失败（2026-12-02 11:20 真机）。

现象：填完账密后滑块弹窗（div.el-dialog__wrapper.slide-verify-new）延迟弹出，
_solve_slider_if_present 等把手 2.5s 没等到 → 返回 False → 盲点「登录」被弹窗拦截，
Playwright 重试 28 次抛错退出，用户只能手拖。

契约：
  (a) 把手等待 timeout ≥4000（真弹窗可能比 2.5s 晚）
  (b) 弹窗可见 + 把手不存在 → 抛 LoginError（不点「登录」）、submit 零点击、
      DOM dump 文件被写
  (c) 弹窗不可见 → 照旧走原逻辑（守门：无弹窗时不拦）

全部替身（TaxSession 经 object.__new__ 最小构造），不启动浏览器。
"""
from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from playwright.sync_api import TimeoutError as PWTimeout

from bot import config as C
from bot import secrets  # noqa: F401  确保 import 链可用
from bot.tax_session import LoginError, TaxSession

SEL = json.loads(Path("config/selectors/login.json").read_text(encoding="utf-8"))["login_page"] if False else None
import json


def _sess(page):
    s = object.__new__(TaxSession)
    s.page = page
    s.settings = {"paths": {"data_dir": "unused", "logs_dir": "unused",
                            "scout_dir": "unused"}}
    s.sel = json.loads(Path("config/selectors/login.json").read_text(encoding="utf-8"))
    s.tax = {}
    s.entity = {"name": "E"}
    s._lock_held = False
    return s


class _SliderHandleLoc:
    def __init__(self, page, which="handle"):
        self._page, self._which = page, which

    first = property(lambda self: self)

    def evaluate(self, js, *a, **k):
        return "<div class='slide-verify-new'>dialog</div>"

    def is_visible(self):
        return self._page.dialog_visible

    def click(self, **k):
        self._page.clicks.append(self._which)

    def count(self):
        return 1


class _FakePage:
    def __init__(self, dialog_visible=False, handle_present=False):
        self.dialog_visible = dialog_visible
        self.handle_present = handle_present
        self.clicks: list = []
        self.wait_fn_args: list = []
        self.dumps: list = []
        self.shots: list = []

    def wait_for_function(self, js, arg=None, timeout=None):
        self.wait_fn_args.append(timeout)
        if not self.handle_present:
            raise PWTimeout("handle not present")

    def locator(self, sel):
        if "slide-verify-new" in sel:
            return _SliderHandleLoc(self, "dialog")
        if "handler" in sel:
            return _SliderHandleLoc(self, "handle")
        if "submit" in sel or "登" in sel:
            return _SliderHandleLoc(self, "submit")
        return _SliderHandleLoc(self, "other")

    def screenshot(self, name=None, **k):
        self.shots.append(name)
        return f"<shot:{name}>"

    def wait_for_timeout(self, ms):
        pass

    def delay(self, *a, **k):
        pass


def test_handle_wait_timeout_is_4000():
    """(a) 把手等待从 2.5s 提到 4s（弹窗可能延迟弹出）。"""
    page = _FakePage(handle_present=False)
    _sess(page)._solve_slider_if_present()
    assert page.wait_fn_args and page.wait_fn_args[0] >= 4000, \
        f"把手等待应 ≥4000ms，实际 {page.wait_fn_args}"


def test_dialog_visible_without_handle_raises_and_never_clicks_submit(tmp_path):
    """(b) 弹窗可见 + 把手没检出 → LoginError（不点「登录」）、submit 零点击、DOM dump 写入。"""
    page = _FakePage(dialog_visible=True, handle_present=False)
    s = _sess(page)
    s.settings = {"paths": {"data_dir": str(tmp_path / "d"),
                            "scout_dir": str(tmp_path / "scout"),
                            "logs_dir": str(tmp_path / "logs")}}
    res = SimpleNamespace(steps=[])
    with pytest.raises(LoginError) as ei:
        s._ensure_slider_before_submit(res)
    msg = str(ei.value)
    assert "滑块弹窗" in msg and "手动拖动" in msg, f"报错要指明人工接管，实际: {msg}"
    assert page.clicks == [], f"弹窗拦截时 submit 必须零点击，实际 {page.clicks}"
    dumps = list(Path(tmp_path / "d" / "scout").glob("*slider-dialog.html"))
    assert dumps, "必须把弹窗 outerHTML 存证"
    assert "slide-verify" in dumps[0].read_text(encoding="utf-8")


def test_dialog_visible_handle_dragged_proceeds(tmp_path):
    """弹窗可见且把手检出（自动拖成功）→ 不抛、记 slider dragged。"""
    page = _FakePage(dialog_visible=True, handle_present=True)
    page.mouse = SimpleNamespace(move=lambda *a, **k: None, down=lambda: None, up=lambda: None)
    page.locator = lambda sel: _FakeLoc2()
    s = _sess(page)
    res = SimpleNamespace(steps=[])
    s._ensure_slider_before_submit(res)
    assert res.steps == ["slider dragged"]


class _FakeLoc2:
    first = property(lambda self: self)

    def bounding_box(self):
        return {"x": 10, "y": 10, "width": 40, "height": 20}


def test_no_dialog_falls_through(tmp_path):
    """(c) 守门：弹窗不可见 → 不拦（照旧逻辑：把手无 → 不拖不点、不抛）。"""
    page = _FakePage(dialog_visible=False, handle_present=False)
    s = _sess(page)
    res = SimpleNamespace(steps=[])
    s._ensure_slider_before_submit(res)   # 不抛即可
    assert res.steps == []
    assert page.clicks == []
