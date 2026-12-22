# -*- coding: utf-8 -*-
"""R 12-09 修复：机器点击 Python 侧登记，不依赖遮罩 DOM 监听。

真机 12:02 示例科技（login-demo_a-20261209-1202.log）：page.mouse.click 的 4 点
不被 #bg-img-click-mask 的 DOM click 监听捕获 → 自动样本全被丢弃
（机器点击 0 / 遮罩总点击 0）。修法：
- click_captcha 把每点登记进 res.captcha_machine_clicks（底图像素坐标 + 页面坐标）；
- collect_and_save(auto_ok) 机器点击以 Python 侧为准，DOM 只用来查人工混点；
- 人工口径（machine_clicks=None）不变；混点仍丢弃。
全替身，不附着 9222。
"""
import json

import pytest

from bot import captcha_click as cc
from bot import captcha_record as CR


INFO = {"rectLeft": 120.0, "rectTop": 180.0, "rectW": 550.0, "rectH": 330.0,
        "naturalWidth": 550, "naturalHeight": 330, "dpr": 1,
        "tipSrc": "data:image/png;base64,tip", "bgSrc": "data:image/png;base64,bg"}


def _pts():
    return [{"x": 100.0, "y": 50.0}, {"x": 200.0, "y": 60.0},
            {"x": 300.0, "y": 70.0}, {"x": 400.0, "y": 80.0}]


def _mc(n=4):
    out = []
    for i in range(n):
        p = _pts()[i]
        out.append({"x": p["x"], "y": p["y"],
                    "clientX": INFO["rectLeft"] + p["x"],
                    "clientY": INFO["rectTop"] + p["y"],
                    "rect": [INFO["rectLeft"], INFO["rectTop"], INFO["rectW"], INFO["rectH"]],
                    "naturalSize": [INFO["naturalWidth"], INFO["naturalHeight"]],
                    "dpr": 1, "auto": True})
    return out


class _Mouse:
    def __init__(self):
        self.clicks = []

    def click(self, x, y):
        self.clicks.append((x, y))


class _ConfirmLoc:
    def __init__(self, rec, page):
        self.rec, self.page = rec, page

    @property
    def first(self):
        return self

    def click(self, timeout=None):
        self.rec.append("confirm")

    def count(self):
        return self.page.root_count


class _FakePage:
    """evaluate 按 js 片段分流：__capClicks → DOM 点击（可注入）。"""

    def __init__(self, dom_clicks=None):
        self.mouse = _Mouse()
        self.confirms = []
        self.dom_clicks = dom_clicks or []
        self.root_count = 0

    def evaluate(self, js, arg=None):
        if "__capClicks" in js:
            return self.dom_clicks
        if "naturalWidth" in js:
            return dict(INFO)
        if "return b" in js:      # READ_BG_SRC_JS
            return INFO["bgSrc"]
        if "return t" in js:      # READ_TIP_SRC_JS
            return INFO["tipSrc"]
        return None

    def locator(self, sel):
        return _ConfirmLoc(self.confirms, self)

    def wait_for_timeout(self, ms):
        pass


def _res():
    return type("R", (), {"steps": [], "captcha_machine_clicks": None})()


@pytest.fixture(autouse=True)
def _ddir(monkeypatch, tmp_path):
    monkeypatch.setattr(CR.C, "data_dir", lambda s: tmp_path)
    return tmp_path


_SETTINGS = {"tax": {"captcha_record": True}}


# ---- 1. click_captcha 登记机器点击 -------------------------------------------

def test_1_click_captcha_records_machine_clicks():
    page, res = _FakePage(), _res()
    assert cc.click_captcha(page, _pts(), dict(INFO), res) is True
    mc = res.captcha_machine_clicks
    assert len(mc) == 4 and len(page.mouse.clicks) == 4
    assert mc[0]["x"] == 100.0 and mc[0]["y"] == 50.0            # 底图像素坐标
    assert mc[0]["clientX"] == pytest.approx(220.0)              # 120 + 100
    assert mc[0]["naturalSize"] == [550, 330] and mc[0]["auto"] is True
    assert page.confirms == ["confirm"]


# ---- 2. collect_and_save：DOM 0 点击，机器点仍保存 ---------------------------

def test_2_save_with_machine_clicks_dom_empty(tmp_path):
    page = _FakePage(dom_clicks=[])      # 真机现象：遮罩监听 0 点击
    out = CR.collect_and_save(page, _SETTINGS, None, auto_ok=True,
                              machine_clicks=_mc())
    assert out["status"] == "saved" and out["clicks"] == 4
    rec = json.loads(open(out["path"], encoding="utf-8").read())
    assert [c["x"] for c in rec["clicks"]] == [100.0, 200.0, 300.0, 400.0]
    assert rec["source"] == "auto-accepted"


def test_2b_machine_clicks_count_not_4_discarded():
    page = _FakePage(dom_clicks=[])
    out = CR.collect_and_save(page, _SETTINGS, None, auto_ok=True,
                              machine_clicks=_mc(3))
    assert out["status"] == "discarded"


# ---- 3. 人工混点仍丢弃 --------------------------------------------------------

def test_3_human_mixed_click_discarded():
    page = _FakePage(dom_clicks=[
        {"inMask": True, "auto": False, "clientX": 10.0, "clientY": 10.0}])
    out = CR.collect_and_save(page, _SETTINGS, None, auto_ok=True,
                              machine_clicks=_mc())
    assert out["status"] == "discarded"


def test_3b_dom_auto_near_machine_not_manual():
    """DOM 捕到机器点（auto=True，坐标贴近）不算人工，不重复计数。"""
    dom = [{"inMask": True, "auto": True, "clientX": 220.0, "clientY": 230.0}]
    page = _FakePage(dom_clicks=dom)
    out = CR.collect_and_save(page, _SETTINGS, None, auto_ok=True,
                              machine_clicks=_mc())
    assert out["status"] == "saved"


# ---- 4. 旧口径（无 machine_clicks）不回归 ------------------------------------

def test_4_legacy_dom_only_path_unchanged():
    dom = [{"inMask": True, "auto": True, "clientX": i * 10.0, "clientY": 0.0,
            "x": float(i), "y": float(i)} for i in range(4)]
    page = _FakePage(dom_clicks=dom)
    assert CR.collect_and_save(page, _SETTINGS, None, auto_ok=True,
                               machine_clicks=None)["status"] == "saved"
    page2 = _FakePage(dom_clicks=dom[:2])
    assert CR.collect_and_save(page2, _SETTINGS, None, auto_ok=True,
                               machine_clicks=None)["status"] == "discarded"


# ---- 5. 端到端：try_auto_click 成功后 res 带机器点击，刷新存档用它 ----------

def test_5_try_auto_click_end_to_end(monkeypatch, tmp_path):
    page, res = _FakePage(), _res()
    monkeypatch.setattr(cc, "recognize_points",
                        lambda s, p, r=None, sel=None, attempt=1, engine_factory=None:
                        (_pts(), dict(INFO), tmp_path))
    assert cc.try_auto_click(page, res, _SETTINGS, lambda: "logged_in") is True
    assert len(res.captcha_machine_clicks) == 4
    # 换图前存档（_save_refresh_sample）走同一来源：人工 0 + 机器 4 → saved
    out = CR.collect_and_save(page, _SETTINGS, None, auto_ok=True,
                              source_label="auto-unverified", refresh_index=1,
                              machine_clicks=res.captcha_machine_clicks)
    assert out["status"] == "saved"
    rec = json.loads(open(out["path"], encoding="utf-8").read())
    assert rec["refresh_index"] == 1 and rec["source"] == "auto-unverified"
