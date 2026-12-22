"""W-CAP2 复核版：真实 DOM 形状（click-captcha.dom.json）下的旁路记录器。

- 根 #tpass-captcha / 题面 .click-tip img / 底图 #tpass-captcha-slider-bg-img（src=base64）；
- 坐标真值 = (clientX−rect.left)×naturalWidth/rect.width（数值例钉死）；
- 图走 src base64 解码，不走截图；
- 零注入约束源码断言；tax.captcha_record 默认 false。全替身，不附着 9222。
"""
from __future__ import annotations

import base64
import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from bot import captcha_record as CR
from bot import config as C

PNG1x1 = base64.b64encode(b"\x89PNG-FAKE").decode()


class _FakePage:
    """DOM 替身：按 click-captcha.dom.json 形状回答 evaluate/query_selector。"""

    def __init__(self, raw_clicks):
        self.raw_clicks = raw_clicks
        self.evaluated: list = []

    def evaluate(self, js, arg=None):
        self.evaluated.append((js, arg))
        if "__capClicks ||" in js:
            return list(self.raw_clicks)
        if "addEventListener" in js:
            return True   # INSTALL_JS（含 src 变更检查的 getAttribute，勿在此误配）
        if "getAttribute('src')" in js:
            sel = arg
            if sel == CR.TIP_SEL:
                return "data:image/png;base64," + PNG1x1
            if sel == CR.BG_SEL:
                return "data:image/png;base64," + PNG1x1
            return None
        if "#tpass-captcha" in js:
            return True
        return None


# 550×330 底图；DOM 显示 275×165（dpr=2）；clientX−rect.left=100 → 真值 x=200
RAW_CLICK = {"clientX": 138, "clientY": 88,
             "rectLeft": 38, "rectTop": 55, "rectW": 275, "rectH": 165,
             "naturalWidth": 550, "naturalHeight": 330, "dpr": 2,
             "x": (138 - 38) * 550 / 275, "y": (88 - 55) * 330 / 165}


def _settings(tmp_path, enabled=True):
    s = C._deep_merge(C.DEFAULTS, {"tax": {"captcha_record": enabled}})
    s["paths"]["data_dir"] = str(tmp_path / "data")
    return s


# ---- T1 开关 ----------------------------------------------------------------

def test_gate_default_false():
    assert CR.captcha_record_enabled({"tax": {}}) is False
    assert CR.captcha_record_enabled({}) is False
    assert CR.captcha_record_enabled({"tax": {"captcha_record": True}}) is True


# ---- W-CAP6 rev2 ④：inMask 过滤在 Python（JS 只记录） -------------------------

def test_collect_filters_confirm_click_via_inmask(tmp_path):
    """④「4 个底图点击 + 1 个确定（inMask=False）」→ 落盘 4 点，确定不计。"""
    four = [dict(RAW_CLICK, inMask=True)] * 4
    page = _FakePage([*four, dict(RAW_CLICK, inMask=False)])   # 第 5 点=确定
    out = CR.collect_and_save(page, _settings(tmp_path), images={})
    assert out["status"] == "saved" and out["clicks"] == 4
    rec = json.loads(Path(out["path"]).read_text(encoding="utf-8"))
    assert len(rec["clicks"]) == 4


def test_collect_discards_when_only_three_in_mask(tmp_path):
    """④「3 个底图点击」→ discarded N=3（哪怕另有若干确定点击）。"""
    three = [dict(RAW_CLICK, inMask=True)] * 3
    page = _FakePage([*three, dict(RAW_CLICK, inMask=False)])
    res = CR.collect_and_save(page, _settings(tmp_path), images={})
    assert res["status"] == "discarded" and res["clicks"] == 3


def test_install_retries_until_ready(tmp_path, monkeypatch):
    """④ install 未就绪：先 False 后 True → 装上（异常/False 都重试到超时）。"""
    flips = {"n": 0}

    class FlakyPage(_FakePage):
        def evaluate(self, js, arg=None):
            if "addEventListener" in js:
                flips["n"] += 1
                return flips["n"] >= 2   # 第一次 False，第二次 True
            return super().evaluate(js, arg)

    imgs = CR.install_click_recorder(FlakyPage([]), wait_sec=5)
    assert imgs is not None and imgs["tip_png"]


def test_install_timeout_returns_none(tmp_path):
    """④ 恒 False → None（wait_sec 缩短防测试拖时）。

    独立替身：对 INSTALL_JS（就绪探测）恒 False——_FakePage 对它恒 True，
    到不了超时分支。"""
    class NeverReady:
        def evaluate(self, js, arg=None):
            return False
    assert CR.install_click_recorder(NeverReady(), wait_sec=1) is None


# ---- Z 约束：注入脚本形状 -----------------------------------------------------

def test_install_js_shape_and_selectors():
    page = _FakePage([])
    imgs = CR.install_click_recorder(page)
    assert isinstance(imgs, dict) and imgs["tip_png"] and imgs["bg_png"], \
        "install 必须当场读入题面/底图 bytes（W-CAP5 B：收点时节点可能已不在 DOM）"
    js = page.evaluated[0][0]
    assert "#tpass-captcha" in js
    assert "#tpass-captcha-slider-bg-img" in js
    assert "passive: true" in js and "capture: true" in js
    for forbidden in ("preventDefault", "stopPropagation", "createElement",
                      "appendChild", "removeEventListener"):
        assert forbidden not in js, f"注入脚本不得含 {forbidden}"


# ---- T2 坐标换算（数值例钉死） -------------------------------------------------

def test_coordinate_truth_math():
    """(clientX−rect.left)×naturalWidth/rect.width：100×550/275 = 200（真值基准）。"""
    assert RAW_CLICK["x"] == pytest.approx(200.0)
    assert RAW_CLICK["y"] == pytest.approx(66.0)


def test_collect_saves_with_bg_pixel_coords(tmp_path):
    page = _FakePage([RAW_CLICK] * 4)
    imgs = CR.install_click_recorder(page)
    out = CR.collect_and_save(page, _settings(tmp_path), images=imgs)
    assert out["status"] == "saved"
    rec = json.loads(Path(out["path"]).read_text(encoding="utf-8"))
    assert len(rec["clicks"]) == 4
    c0 = rec["clicks"][0]
    assert c0["x"] == pytest.approx(200.0) and c0["y"] == pytest.approx(66.0)
    assert c0["naturalSize"] == [550, 330] and c0["dpr"] == 2
    assert rec["source"] == "human-click" and rec["tip_chars"] is None
    # 两张图来自 install 时缓存的 src base64（W-CAP5 B），内容 = 原始字节
    assert Path(rec["bg_image"]).read_bytes() == base64.b64decode(PNG1x1)
    assert Path(rec["tip_image"]).read_bytes() == base64.b64decode(PNG1x1)
    assert "auto" in rec["bg_image"].replace("\\", "/")


# ---- T3 刷新/放弃丢弃 --------------------------------------------------------

# （用例并入下方新版：dict 返回 status/clicks）


# ---- T4 异常不阻断 -----------------------------------------------------------

def test_collect_failure_silent(tmp_path):
    class Boom:
        def evaluate(self, js, arg=None):
            raise RuntimeError("page closed")
    res = CR.collect_and_save(Boom(), _settings(tmp_path), images={})
    assert res["status"] == "error"
    assert CR.install_click_recorder(Boom(), wait_sec=0) is None


# ---- T5 接线（tax_session 点选分支，收点时机） ----------------------------------

ENTITY = {
    "entity_id": "x1", "name": "示例物流有限公司", "tax_id": "91440400MADEMO0001",
    "username": "u", "password_key": "k", "is_default": True, "finance_open_ids": ["ou_fin"],
}


def _settings4w(tmp_path):
    s = C._deep_merge(C.DEFAULTS, {
        "entities": [ENTITY], "feishu": {"allowed_users": ["ou_fin"]},
        "bitable": {"enabled": False},
        "tax": {"sms_code_timeout_sec": 1, "face_scan_timeout_sec": 1,
                 "manual_wait_timeout_sec": 2, "captcha_record": True},
    })
    s["paths"]["data_dir"] = str(tmp_path / "data")
    return s


def test_tax_session_wiring_calls_recorder(tmp_path, monkeypatch):
    from bot import tax_session as ts
    from tests.test_wss1_screenshot_fallback import _FakePage as _Wss1Page
    calls = {"install": 0, "collect": 0, "collect_images": None}
    monkeypatch.setattr(CR, "captcha_record_enabled", lambda s: True)
    monkeypatch.setattr(CR, "install_click_recorder",
                        lambda page: calls.__setitem__("install", calls["install"] + 1)
                        or {"tip_png": b"t", "bg_png": b"b"})
    monkeypatch.setattr(CR, "collect_and_save",
                        lambda page, s, images=None: calls.update(
                            collect=calls["collect"] + 1, collect_images=images) or None)
    sess = ts.TaxSession(_settings4w(tmp_path), dict(ENTITY))
    sess.page = _Wss1Page()
    # W-CAP14 ③：守望期要见到人工点击（__capClicks 返回点击；弹窗读图 JS 返回 None
    # 走原自动失败路径）
    sess.page.evaluate = lambda js, arg=None: (
        [{"inMask": True, "auto": False, "x": 1, "y": 2}] if "__capClicks" in js else None)
    sess.is_logged_in = lambda: False
    sess.goto_portal = lambda: None
    sess.dismiss_notice = lambda: False
    sess._login_entry = lambda page=None: type("C", (), {"first": type("F", (), {"click": lambda self: None})()})()
    monkeypatch.setattr(ts.secrets, "require_secret", lambda k: "stub")
    sess._fill_login_form = lambda **k: None
    sess._ensure_slider_before_submit = lambda res: None
    state = {"n": 0}

    def classify():
        state["n"] += 1
        return "captcha" if state["n"] <= 2 else "unknown"

    sess._classify_post_login = classify
    sess.ensure_logged_in(code_provider=None)   # 超时收场（deadline=1s），只核接线
    # W-CAP12 复审必修：自动失败回退后重装一次刷新缓存（旧图+新坐标防污染）→ 2 次
    assert calls["install"] == 2 and calls["collect"] == 1
    assert calls["collect_images"] == {"tip_png": b"t", "bg_png": b"b"}, \
        "collect 必须拿到 install 当场读入的图（W-CAP5 B）"


def test_tax_session_wiring_disabled_no_calls(tmp_path, monkeypatch):
    """开关关 → 记录器一行不执行（fail-safe）。"""
    from bot import tax_session as ts
    from tests.test_wss1_screenshot_fallback import _FakePage as _Wss1Page
    calls = {"install": 0, "collect": 0}
    monkeypatch.setattr(CR, "captcha_record_enabled", lambda s: False)
    monkeypatch.setattr(CR, "install_click_recorder",
                        lambda page: calls.__setitem__("install", calls["install"] + 1) or True)
    monkeypatch.setattr(CR, "collect_and_save",
                        lambda page, s: calls.__setitem__("collect", calls["collect"] + 1) or None)
    s = _settings4w(tmp_path)
    s["tax"]["captcha_record"] = False
    sess = ts.TaxSession(s, dict(ENTITY))
    sess.page = _Wss1Page()
    sess.is_logged_in = lambda: False
    sess.goto_portal = lambda: None
    sess.dismiss_notice = lambda: False
    sess._login_entry = lambda page=None: type("C", (), {"first": type("F", (), {"click": lambda self: None})()})()
    monkeypatch.setattr(ts.secrets, "require_secret", lambda k: "stub")
    sess._fill_login_form = lambda **k: None
    sess._ensure_slider_before_submit = lambda res: None
    state = {"n": 0}

    def classify():
        state["n"] += 1
        return "captcha" if state["n"] <= 2 else "unknown"

    sess._classify_post_login = classify
    sess.ensure_logged_in(code_provider=None)
    assert calls == {"install": 0, "collect": 0}


# ---- 示例文件契约 -----------------------------------------------------------

def test_settings_example_documents_captcha_record():
    p = Path(C.ROOT) / "config" / "settings.example.yaml"
    text = p.read_text(encoding="utf-8")
    assert "captcha_record" in text, "示例文件必须文档化 tax.captcha_record"
