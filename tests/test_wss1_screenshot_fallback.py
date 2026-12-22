"""W-SS1：TaxSession.screenshot 失败兜底（2026-12-04）。

实勘（10:11 第二次 login demo_logistics）：点选步等满 900s 超时后，ensure_logged_in
超时分支调 self.screenshot("login-timeout")，page.screenshot 在 fonts loaded 后卡死
抛 Playwright TimeoutError → 整个 cmd_login 以 traceback 退出，本应打印的
「login 失败: …」被吞。修复：screenshot 自身兜底（任何异常 → None + warning），
所有调用点受益，不只包登录路径。

全部替身（FakePage，page.screenshot 抛 TimeoutError），不启动浏览器、不碰 9222。
纪律（2026-12-04）：探测/CDP 类测试必须桩掉真实路径，这里从不调用 probe_alive。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest
from playwright.sync_api import TimeoutError as PWTimeout

from bot import config as C
from bot import tax_session as ts

ENTITY = {
    "entity_id": "x1", "name": "示例物流有限公司", "tax_id": "91440400MADEMO0001",
    "username": "u", "password_key": "k", "is_default": True, "finance_open_ids": ["ou_fin"],
}


def _settings(tmp_path) -> dict:
    s = C._deep_merge(C.DEFAULTS, {
        "entities": [dict(ENTITY)],
        "feishu": {"allowed_users": ["ou_fin"]},
        "bitable": {"enabled": False},
        # 让 ensure_logged_in 的主循环 deadline 极短，快速走到超时分支
        "tax": {"sms_code_timeout_sec": 1, "face_scan_timeout_sec": 1},
    })
    s["paths"]["data_dir"] = str(tmp_path / "data")
    return s


class _Chain:
    """locator().filter(...).first.click() 链替身。"""

    def __init__(self):
        self.first = self
        self.last = self

    def filter(self, *a, **k):
        return self

    def click(self):
        pass


class _FakePage:
    """url 停在 tpass（会话无效 → 走账密 → 主循环 → 超时）；screenshot 永远超时。"""

    url = "https://tpass.guangdong.chinatax.gov.cn/#/login"

    def locator(self, *a, **k):
        return _Chain()

    def wait_for_url(self, *a, **k):
        pass

    def wait_for_timeout(self, ms):
        pass

    def screenshot(self, *a, **k):
        raise PWTimeout("Page.screenshot: Timeout 15000ms exceeded")


def _session(tmp_path):
    s = _settings(tmp_path)
    sess = ts.TaxSession(s, dict(ENTITY))
    sess.page = _FakePage()
    return sess


def test_screenshot_timeout_returns_none(tmp_path, caplog):
    """① screenshot 自身兜底：任何异常 → None + warning，绝不向上抛。"""
    sess = _session(tmp_path)
    assert sess.screenshot("any") is None


def test_ensure_logged_in_timeout_path_survives(tmp_path, monkeypatch):
    """② 修前：ensure_logged_in 超时分支调 screenshot 抛 PWTimeout → cmd_login 崩溃；
    修后：返回 ok=False、screenshot is None、reason 含 timeout，无异常。"""
    sess = _session(tmp_path)
    monkeypatch.setattr(ts.secrets, "require_secret", lambda key: "stub")
    # 桩掉会碰真实路径/复杂 DOM 的方法，只保留「走到超时分支」的最小流程
    sess.is_logged_in = lambda: False
    sess.goto_portal = lambda: None
    sess.dismiss_notice = lambda: False
    sess._login_entry = lambda page=None: _Chain()
    sess._fill_login_form = lambda **k: None
    sess._ensure_slider_before_submit = lambda res: None
    sess._classify_post_login = lambda: "unknown"
    res = sess.ensure_logged_in(code_provider=None)
    assert res.ok is False
    assert "timeout" in res.reason
    assert res.screenshot is None
