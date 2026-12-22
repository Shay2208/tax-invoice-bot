# -*- coding: utf-8 -*-
"""W-CAP12 复审版：登录点选验证码自动点击。纯替身：不联网、不碰 9222、不调真模型。

编号对应架构师退回单【用例补充 1–9】+ 原 8 条的等价改造。
"""
import base64
from pathlib import Path

import pytest

from bot import captcha_click as cc
from bot import captcha_record as CR
from bot import config as C

SETTINGS = C.DEFAULTS
JPEG_MAGIC = b"\xff\xd8\xff\xe0" + b"\x00" * 20
WEBP_MAGIC = b"RIFF" + b"\x14\x00\x00\x00" + b"WEBP" + b"\x00" * 8
PNG_MAGIC = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8
# 数值例（架构师用例 9）：rect (100,200,150,90)、natural (550,330)、点 (275,165)
# → client (175,245)：100+275×150/550=175；200+165×90/330=245
INFO = {"rectLeft": 100.0, "rectTop": 200.0, "rectW": 150.0, "rectH": 90.0,
        "naturalWidth": 550, "naturalHeight": 330,
        "bgSrc": "data:image/png;base64," + base64.b64encode(PNG_MAGIC).decode(),
        "tipSrc": "data:image/png;base64," + base64.b64encode(PNG_MAGIC).decode()}
TIP_B64 = "aGk="
CHARS4 = ["棚", "仁", "需", "水"]


def _pts():
    return [{"x": 275, "y": 165}, {"x": 80, "y": 60}, {"x": 400, "y": 220}, {"x": 150, "y": 300}]


def _client(p):
    return (round(INFO["rectLeft"] + p["x"] * INFO["rectW"] / INFO["naturalWidth"], 1),
            round(INFO["rectTop"] + p["y"] * INFO["rectH"] / INFO["naturalHeight"], 1))


class _Mouse:
    """复审 D：签名不带 timeout——代码传了 timeout 即 TypeError（让用例红）。"""

    def __init__(self):
        self.clicks = []

    def click(self, x, y):
        self.clicks.append((round(x, 1), round(y, 1)))


class _ConfirmLoc:
    def __init__(self, rec, sel, page):
        self.rec = rec
        self.sel = sel
        self.page = page

    @property
    def first(self):
        return self

    def click(self, timeout=None):
        self.rec.append(self.sel)

    def count(self):
        # W-CAP22 判定重写：_wait_settled 用「弹窗是否还在 DOM」判 passed/refreshed
        return self.page.root_count

    def bounding_box(self):
        # W-CAP22 12-09：换图后 _wait_popup_stable 轮询根 box（替身恒稳）
        return {"x": 485.0, "y": 160.0, "width": 300.0, "height": 260.0}


class _FakePage:
    def __init__(self, info=INFO, bg_src=None):
        self.info = info
        self.bg_src = bg_src if bg_src is not None else info["bgSrc"]
        self.mouse = _Mouse()
        self.confirms = []
        self.auto_flags = []
        self.human_clicks = []
        self.waits = []
        self.root_count = 0        # 弹窗是否在 DOM（1=在）；测试按场景设置

    def evaluate(self, js, arg=None):
        if "__capClicks" in js:
            return self.human_clicks
        if "__capAuto" in js:
            self.auto_flags.append(arg)
            return None
        if "naturalWidth" in js:      # read_popup
            return self.info
        if "return b ?" in js:        # READ_BG_SRC_JS
            return self.bg_src
        if "return t ?" in js:        # READ_TIP_SRC_JS
            return self.info["tipSrc"]
        raise AssertionError(f"意外 evaluate: {js[:60]}")

    def locator(self, sel):
        return _ConfirmLoc(self.confirms, sel, self)

    def get_by_text(self, *a, **k):
        raise AssertionError("确认按钮应命中 confirm 选择器；兜底必须限 #tpass-captcha 内")

    def wait_for_timeout(self, ms):
        if _CLOCK["on"]:
            _CLOCK["t"] += ms / 1000.0
        self.waits.append(ms)


class _Engine:
    """替身引擎：记构造参数（model/timeout/prompt_v2/upscale_small）与调用。"""
    instances = []

    def __init__(self, key=None, model=None, prompt_v2=False, upscale_small=False,
                 timeout=90, post_fn=None, prompt_v3=False, prompt_v4=False, prompt_v5=False, base_url=None, thinking_off=False):
        self.model = model
        self.timeout = timeout
        self.prompt_v2 = prompt_v2
        self.upscale_small = upscale_small
        self.last_usage = {"total": 500}
        self.chars_result = list(CHARS4)
        self.points_result = _pts()
        self.recognize_chars = None
        self.ocr_calls = 0
        self.recognize_calls = 0
        _Engine.instances.append(self)

    def read_chars(self, path):
        self.ocr_calls += 1
        self.ocr_img = path
        if isinstance(self.chars_result, Exception):
            raise self.chars_result
        return self.chars_result

    def recognize(self, tip, bg, chars):
        self.recognize_calls += 1
        self.tip_img, self.bg_img, self.recognize_chars = tip, bg, chars
        return self.points_result


def _factory():
    _Engine.instances = []
    return _Engine


def _res():
    return type("R", (), {"steps": []})()


# 假时钟：轮询等待不再跑真实 8 秒（等待有界是代码自己的事，测试里走假钟）
_CLOCK = {"t": 1000.0, "on": False}


class _FakeClock:
    def time(self):
        if _CLOCK["on"]:
            return _CLOCK["t"]
        import time as _t
        return _t.time()

    def sleep(self, sec):        # W-CAP14 ①：OCR 重试间隔不吃真等
        _CLOCK["t"] = _CLOCK.get("t", 0.0) + sec


@pytest.fixture(autouse=True)
def _fake_clock(monkeypatch):
    monkeypatch.setattr(cc, "time", _FakeClock())
    monkeypatch.setattr(cc, "_now", _FakeClock().time)   # 时序判据与假钟同源
    _CLOCK["t"] = 1000.0
    _CLOCK["on"] = True
    yield
    _CLOCK["on"] = False


def _settings(**tax):
    return C._deep_merge(C.DEFAULTS, {"tax": tax})


# ---- 1. 识别 ok：4 次 click（换算坐标逐一钉死）+ confirm 1 次（用例 9） -------

def test_1_ok_clicks_confirm_and_state_advances(monkeypatch, tmp_path):
    page = _FakePage()
    res = _res()
    monkeypatch.setattr(cc, "recognize_points",
                        lambda s, p, r=None, sel=None, attempt=1, engine_factory=None:
                        (_pts(), INFO, tmp_path))
    assert cc.try_auto_click(page, res, SETTINGS, lambda: "logged_in") is True
    expect = [_client(p) for p in _pts()]
    assert page.mouse.clicks == expect
    assert expect[0] == (175.0, 245.0)
    assert [s for s in res.steps if s.startswith("captcha click")] == [
        "captcha click 1/4 (275,165)", "captcha click 2/4 (80,60)",
        "captcha click 3/4 (400,220)", "captcha click 4/4 (150,300)"]
    assert res.steps.count("captcha confirm clicked") == 1
    assert any(s.startswith("state=") for s in res.steps)
    # 机器点击标记：置 True 点完还原 False（记录器 auto 字段依赖）
    assert page.auto_flags == [True, False]


def test_1b_mouse_click_has_no_timeout_kwarg(monkeypatch, tmp_path):
    """用例 4：mouse.click 不带 timeout 关键字——替身签名不带 timeout，传了即 TypeError。"""
    page = _FakePage()
    res = _res()
    monkeypatch.setattr(cc, "recognize_points",
                        lambda s, p, r=None, sel=None, attempt=1, engine_factory=None:
                        (_pts(), INFO, tmp_path))
    assert cc.try_auto_click(page, res, SETTINGS, lambda: "logged_in") is True
    assert len(page.mouse.clicks) == 4 and "captcha click 4/4 (150,300)" in res.steps
    assert not any("failed" in s for s in res.steps)


# ---- 2. 识别失败 → 零点击回退 ------------------------------------------------

def test_2_recognize_fail_zero_clicks_fallback(monkeypatch):
    page = _FakePage()
    monkeypatch.setattr(cc, "recognize_points",
                        lambda *a, **k: (None, None, None))
    assert cc.try_auto_click(page, _res(), SETTINGS, lambda: "captcha") is False
    assert page.mouse.clicks == [] and page.confirms == []


# ---- 3. 首轮失败弹窗刷新 → 第二次识别新图，重试恰 1 次 ------------------------

def test_3_still_captcha_retries_with_new_image(monkeypatch, tmp_path):
    page = _FakePage()
    page.root_count = 1        # 弹窗在：分类器 captcha 到轮询结束 = refreshed（已换图）
    res = _res()
    calls = {"n": 0, "imgs": []}

    def fake_rec(settings, page_, res_=None, sel=None, attempt=1, engine_factory=None):
        calls["n"] += 1
        calls["imgs"].append((page_, attempt))
        n["k"] = 0                      # 第二轮重置轮询序列
        src = f"data:image/png;base64,img{calls['n']}"
        page_.bg_src = src        # 识别期间未刷新：page 上的 bg src 与本次一致
        return _pts(), dict(INFO, bgSrc=src), tmp_path

    monkeypatch.setattr(cc, "recognize_points", fake_rec)
    n = {"k": 0}

    def classifier():
        # 第一轮（假钟 <1010）一直 captcha → refreshed；第二轮点完即推进
        if _CLOCK["t"] >= 1010.0:
            page.root_count = 0
            return "logged_in"
        return "captcha"

    assert cc.try_auto_click(page, res, SETTINGS, classifier) is True
    assert calls["n"] == 2 and calls["imgs"][1][1] == 2      # 第二次重新识别
    assert any("retry once" in s for s in res.steps)
    assert len(page.mouse.clicks) == 8      # 图1 两轮后假钟跨 1010 → 图1 第 2 轮即通过


# ---- 4. 两次失败 → 回退人工，尝试数不超上限 -----------------------------------

def test_4_two_failures_fallback(monkeypatch, tmp_path):
    page = _FakePage()
    page.root_count = 1        # 弹窗在且一直 captcha：两轮均 refreshed → 回退
    monkeypatch.setattr(cc, "recognize_points",
                        lambda s, p, r=None, sel=None, attempt=1, engine_factory=None:
                        (_pts(), INFO, tmp_path))
    assert cc.try_auto_click(page, _res(), SETTINGS, lambda: "captcha") is False
    assert len(page.mouse.clicks) == 32     # 4 张图（refreshed 不点 ↻）× 每图 2 轮 × 4 点
    assert page.confirms == ["#tpass-captcha .click-confirm-btn"] * 8


def test_4b_attempt_cap_is_hard(monkeypatch, tmp_path):
    """重试 1 次是硬上限：captcha_auto_max_attempts=2 只点两轮。"""
    page = _FakePage()
    page.root_count = 1        # 弹窗在：refreshed 判据生效，仍只两轮
    calls = {"n": 0}
    monkeypatch.setattr(cc, "recognize_points",
                        lambda s, p, r=None, sel=None, attempt=1, engine_factory=None:
                        calls.__setitem__("n", calls["n"] + 1) or (_pts(), INFO, tmp_path))
    s = _settings(captcha_auto_max_attempts=2)
    assert cc.try_auto_click(page, _res(), s, lambda: "captcha") is False
    assert calls["n"] == 8 and len(page.mouse.clicks) == 32   # 4 张图 × 2 轮 × 4 点


# ---- 5. 开关关 → 不读弹窗不调模型 --------------------------------------------

def test_5_switch_off_no_model_no_evaluate(monkeypatch):
    page = _FakePage()
    s = _settings(captcha_auto_click=False)
    monkeypatch.setattr(cc, "read_popup",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应读弹窗")))
    monkeypatch.setattr(cc, "recognize_points",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应调模型")))
    assert cc.try_auto_click(page, _res(), s, lambda: "captcha") is False
    assert page.mouse.clicks == []


# ---- 6. 坐标越界 / 两点距离 <40 → bad 零点击 ----------------------------------

def test_6_bad_points_fallback(monkeypatch, tmp_path):
    page = _FakePage()
    res = _res()
    bad_far = [{"x": 275, "y": 165}, {"x": 80, "y": 60}, {"x": 400, "y": 220},
               {"x": 600, "y": 300}]        # 600 超出 naturalWidth 550
    monkeypatch.setattr(cc, "recognize_points",
                        lambda s, p, r=None, sel=None, attempt=1, engine_factory=None:
                        (bad_far, INFO, tmp_path))
    assert cc.try_auto_click(page, res, SETTINGS, lambda: "captcha") is False
    assert any("out of range" in s for s in res.steps) and page.mouse.clicks == []

    page2 = _FakePage()
    res2 = _res()
    dup = [{"x": 275, "y": 165}, {"x": 277, "y": 167}, {"x": 400, "y": 220}, {"x": 80, "y": 60}]
    monkeypatch.setattr(cc, "recognize_points",
                        lambda s, p, r=None, sel=None, attempt=1, engine_factory=None:
                        (dup, INFO, tmp_path))
    assert cc.try_auto_click(page2, res2, SETTINGS, lambda: "captcha") is False
    assert any("too close" in s for s in res2.steps) and page2.mouse.clicks == []


def test_7_points_ok_unit():
    ok, why = cc.points_ok(_pts(), INFO)
    assert ok and why == "ok"
    assert not cc.points_ok(None, INFO)[0]
    assert not cc.points_ok(_pts(), INFO, min_gap=10000)[0]


# ---- 7. ocr 模式：chars 传给 recognize；OCR 失败/字数≠4 → 零调用零点击（用例 2）--

def _patch_full(monkeypatch, tmp_path):
    monkeypatch.setattr(cc, "read_popup", lambda page, sel=None: dict(INFO))
    tmp_path.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(cc, "_art_dir", lambda settings, attempt: tmp_path)
    return None


def test_9_ocr_chars_passed_to_recognize(monkeypatch, tmp_path):
    """用例 2/3：ocr 模式下 recognize 收到的 chars 就是 OCR 读出的 4 字；模型钉
    glm-5.3-flash；OCR ≤10s、识别 ≤55s、prompt_v2+upscale_small。"""
    _patch_full(monkeypatch, tmp_path)
    f = _factory()
    points, info, art = cc.recognize_points(SETTINGS, _FakePage(), None, None, 1, _Engine)
    eng_ocr, eng_rec = _Engine.instances[-2:]
    assert eng_ocr.model == "glm-5.3-flash" and eng_ocr.timeout == 12   # 步骤 5：投票单次 12s
    assert eng_rec.model == "glm-5.3-flash" and eng_rec.timeout == 55
    assert eng_rec.prompt_v2 is True and eng_rec.upscale_small is True
    assert eng_rec.recognize_chars == CHARS4
    assert eng_rec.tip_img.endswith("tip.png") and eng_rec.bg_img.endswith("bg.png")
    assert all(p["x"] >= 0 for p in points)


def test_9b_ocr_bad_len_zero_recognize(monkeypatch, tmp_path):
    """OCR 字数 ≠4 → recognize 零调用、零点击，步骤行含 ocr bad。"""
    _patch_full(monkeypatch, tmp_path)
    f = _factory()
    eng = f()
    eng.chars_result = ["棚", "仁", "需"]
    page = _FakePage()
    res = _res()
    assert cc.recognize_points(SETTINGS, page, res, None, 1, lambda **kw: eng) == (None, None, None)
    assert eng.recognize_calls == 0 and page.mouse.clicks == []
    assert any("captcha ocr bad after 2 tries: got 3 chars" in s for s in res.steps)


def test_9c_ocr_exception_step_line(monkeypatch, tmp_path):
    _patch_full(monkeypatch, tmp_path)
    eng = _Engine()
    eng.chars_result = TimeoutError("t")
    res = _res()
    assert cc.recognize_points(SETTINGS, _FakePage(), res, None, 1, lambda **kw: eng) == (None, None, None)
    assert any("captcha ocr bad after 2 tries: TimeoutError" in s for s in res.steps)


def test_9d_recognize_exception_step_line(monkeypatch, tmp_path):
    """复审 L：识别超时/429 也必须有步骤行（CLI 无 log handler）。"""
    _patch_full(monkeypatch, tmp_path)
    eng = _Engine()
    eng.points_result = None
    original = eng.recognize

    def boom(*a, **k):
        raise RuntimeError("VLM 请求失败 HTTP 429")
    eng.recognize = boom
    res = _res()
    assert cc.recognize_points(SETTINGS, _FakePage(), res, None, 1, lambda **kw: eng) == (None, None, None)
    assert any("captcha recognize failed: RuntimeError" in s for s in res.steps)


def test_9e_selfread_mode_placeholder(monkeypatch, tmp_path):
    """selfread 保留模式：传 4 空占位，不调 OCR。"""
    _patch_full(monkeypatch, tmp_path)
    eng = _Engine()
    s = _settings(captcha_tip_mode="selfread")
    cc.recognize_points(s, _FakePage(), None, None, 1, lambda **kw: eng)
    assert eng.ocr_calls == 0 and eng.recognize_chars == ["", "", "", ""]


def test_9i_ocr_empty_then_retry_success(monkeypatch, tmp_path):
    """W-CAP14 ①：首次空返回（HTTP 非 200/choices 空）→ 重试 1 次成功 → 走识别，
    步骤行含 captcha ocr retry。"""
    _patch_full(monkeypatch, tmp_path)
    eng = _Engine()
    calls = {"n": 0}

    def read_chars(path):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("VLM 请求失败 HTTP 500")   # 003951 空返回形态
        return list(CHARS4)
    eng.read_chars = read_chars
    monkeypatch.setattr(cc.time, "sleep", lambda s: None)
    res = _res()
    points, _, _ = cc.recognize_points(SETTINGS, _FakePage(), res, None, 1,
                                       lambda **kw: eng)
    assert calls["n"] == 3 and eng.recognize_calls == 1          # 步骤 5：一轮 3 票
    assert any(s.startswith("captcha ocr ok ") and "tok" in s for s in res.steps)
    assert points and all(p["x"] >= 0 for p in points)


def test_9j_ocr_twice_fail_bad(monkeypatch, tmp_path):
    """两次都空 → ocr bad、recognize 零调用、重试步骤行恰 1 条。"""
    _patch_full(monkeypatch, tmp_path)
    eng = _Engine()
    calls = {"n": 0}

    def read_chars(path):
        calls["n"] += 1
        raise RuntimeError("VLM 请求失败 HTTP 500")
    eng.read_chars = read_chars
    monkeypatch.setattr(cc.time, "sleep", lambda s: None)
    res = _res()
    assert cc.recognize_points(SETTINGS, _FakePage(), res, None, 1,
                               lambda **kw: eng) == (None, None, None)
    assert calls["n"] == 6 and eng.recognize_calls == 0          # 2 轮 × 3 票
    assert sum(1 for s in res.steps if s.startswith("captcha ocr retry (")) == 1
    assert any(s.startswith("captcha ocr bad after 2 tries: RuntimeError") for s in res.steps)


def test_9k_ocr_retries_cap_configurable(monkeypatch, tmp_path):
    """captcha_ocr_retries=1 → 不重试，一次即 bad。"""
    _patch_full(monkeypatch, tmp_path)
    eng = _Engine()
    eng.chars_result = ["棚", "仁", "需"]
    monkeypatch.setattr(cc.time, "sleep", lambda s: None)
    s = _settings(captcha_ocr_retries=1)
    res = _res()
    assert cc.recognize_points(s, _FakePage(), res, None, 1,
                               lambda **kw: eng) == (None, None, None)
    assert eng.ocr_calls == 3 and not any("retry (" in s for s in res.steps)  # 1 轮 3 票
    assert any(s.startswith("captcha ocr bad after 1 tries: got 3 chars") for s in res.steps)


def test_9l_points_iou_overlap_bad(monkeypatch, tmp_path):
    """W-CAP14 ②（Chief 裁定）：两两 box IoU > 0.5 → points bad 不点；正常图
    （IoU 0，实测 ≤0.03）零误伤。"""
    info = {"naturalWidth": 550, "naturalHeight": 330}
    pts_dup = [{"x": 100, "y": 100, "box": (0, 0, 200, 200)},
               {"x": 160, "y": 100, "box": (60, 0, 260, 200)},   # 偏移 60 → IoU≈0.54
               {"x": 400, "y": 100, "box": (300, 60, 500, 260)},
               {"x": 160, "y": 300, "box": (60, 200, 260, 400)}]
    ok, why = cc.points_ok(pts_dup, info)
    assert not ok and "IoU" in why, why
    pts_ok = [{"x": 100, "y": 100, "box": (0, 0, 200, 200)},
              {"x": 400, "y": 100, "box": (300, 60, 500, 260)},
              {"x": 160, "y": 300, "box": (60, 200, 260, 400)},
              {"x": 430, "y": 300, "box": (330, 200, 530, 400)}]
    ok2, why2 = cc.points_ok(pts_ok, info)
    assert ok2, why2
    # 无 box → 兜底放行（模型漏给 box 不误杀）
    ok3, _ = cc.points_ok([{"x": 10, "y": 10}, {"x": 100, "y": 10},
                           {"x": 10, "y": 100}, {"x": 100, "y": 100}], info)
    assert ok3


def test_14c2_placeholder_removed():
    """W-CAP14 ③ 真用例在 tests/test_wcap14_stability.py（架构师必修 B：不留空壳）。"""
    import tests.test_wcap14_stability as st
    assert hasattr(st, "test_14c2_no_human_within_60s")


def test_9f_bg_refreshed_during_recognize_no_click(monkeypatch, tmp_path):
    """用例 6（复审 F）：识别期间 bg src 变 → 不点，作废本次。"""
    _patch_full(monkeypatch, tmp_path)
    eng = _Engine()
    page = _FakePage()
    page.bg_src = "data:image/png;base64,REFRESHED"
    res = _res()
    assert cc.try_auto_click(page, res, SETTINGS, lambda: "captcha", engine_factory=_Engine) is False
    assert page.mouse.clicks == []
    assert any("bg refreshed" in s for s in res.steps)


def test_9g_settled_poll_late_pass_no_second_round(monkeypatch, tmp_path):
    """用例 5：确认后 1.2s 仍 captcha、第 3s 才离开 → 判通过，不跑第二轮。"""
    _patch_full(monkeypatch, tmp_path)
    eng = _Engine()
    page = _FakePage()
    page.bg_src = INFO["bgSrc"]
    n = {"k": 0}

    def classifier():
        n["k"] += 1
        return "captcha" if n["k"] <= 2 else "logged_in"   # 第 3 次轮询才离开

    res = _res()
    assert cc.try_auto_click(page, res, SETTINGS, classifier, engine_factory=_Engine) is True
    assert _Engine.instances[-1].recognize_calls == 1          # 没有第二轮
    assert page.waits and sum(page.waits) >= 1000   # 确实轮询等待过，不是 1.2s 一锤子
    assert any(s.startswith("state=logged_in") for s in res.steps)


def test_9h_yield_to_human_zero_machine_clicks(monkeypatch, tmp_path):
    """用例 7：人工已点 1 下 → 让路，零机器点击。"""
    _patch_full(monkeypatch, tmp_path)
    eng = _Engine()
    page = _FakePage()
    page.human_clicks = [{"inMask": True, "auto": False}]
    res = _res()
    assert cc.try_auto_click(page, res, SETTINGS, lambda: "captcha", engine_factory=_Engine) is False
    assert page.mouse.clicks == []
    assert any("captcha auto yield to human" in s for s in res.steps)


# ---- 8. 记录器：auto 标记 / auto-accepted / 人工混合丢弃（用例 8） --------------

class _ClicksPage:
    def __init__(self, clicks):
        self.clicks = clicks

    def evaluate(self, js, arg=None):
        return self.clicks


def _mk_click(x, y, auto=False):
    return {"x": x, "y": y, "clientX": 0, "clientY": 0, "rect": [0, 0, 100, 100],
            "naturalSize": [550, 330], "dpr": 1, "inMask": True, "auto": auto}


def test_10_collect_auto_ok(tmp_path):
    s = {"paths": {"data_dir": str(tmp_path)}}
    # 机器 4 点通过 → auto-accepted
    pg = _ClicksPage([_mk_click(1, 1, True) for _ in range(4)])
    out = CR.collect_and_save(pg, s, images={}, auto_ok=True)
    assert out["status"] == "saved" and out["clicks"] == 4
    import json as J
    rec = J.loads(Path(out["path"]).read_text(encoding="utf-8"))
    assert rec["source"] == "auto-accepted" and len(rec["clicks"]) == 4
    # 人工混点（3 机器 + 1 人工）→ 丢弃
    pg2 = _ClicksPage([_mk_click(1, 1, True)] * 3 + [_mk_click(2, 2, False)])
    assert CR.collect_and_save(pg2, s, images={}, auto_ok=True)["status"] == "discarded"


def test_10b_collect_human_counts_only_non_auto(tmp_path):
    """人工真值只数 !auto 的点击：4 机器 + 4 人工 → 存的是 4 个人工点。"""
    s = {"paths": {"data_dir": str(tmp_path)}}
    pg = _ClicksPage([_mk_click(9, 9, True)] * 4 + [_mk_click(i, i + 1) for i in range(4)])
    out = CR.collect_and_save(pg, s, images={})
    assert out["status"] == "saved"
    import json as J
    rec = J.loads(Path(out["path"]).read_text(encoding="utf-8"))
    assert rec["source"] == "human-click" and len(rec["clicks"]) == 4
    assert all(c["x"] != 9 for c in rec["clicks"])


def test_10c_install_js_tags_auto():
    """机器点击置 __capAuto 后，监听记录的点击带 auto 字段。"""
    assert "auto: window.__capAuto === true" in CR.INSTALL_JS


# ---- 11. 坐标换算数值例钉死（用例 9，纯函数） -----------------------------------

def test_11_conversion_formula():
    assert cc.read_popup is not None
    p = {"x": 275, "y": 165}
    assert _client(p) == (175.0, 245.0)


# ---- 12. config 校验 ----------------------------------------------------------

ENTITY = {"entity_id": "x1", "name": "示例物流有限公司", "aliases": ["示例物流"],
          "tax_id": "91440400MADEMO0001", "username": "u", "password_key": "k",
          "is_default": True, "items": [], "freight_items": []}


@pytest.mark.parametrize("taxkw,match", [
    ({"captcha_tip_mode": "auto"}, "captcha_tip_mode"),
    ({"captcha_model": ""}, "captcha_model"),
    ({"captcha_model": 123}, "captcha_model"),
    ({"captcha_min_dist_px": 0}, "captcha_min_dist_px"),
    ({"captcha_ocr_timeout_sec": -1}, "captcha_ocr_timeout_sec"),
    ({"captcha_recognize_timeout_sec": 0}, "captcha_recognize_timeout_sec"),
    ({"captcha_auto_max_attempts": 4}, "captcha_auto_max_attempts"),
    ({"captcha_auto_max_attempts": "2"}, "captcha_auto_max_attempts"),
])
def test_12_config_gates(taxkw, match):
    s = C._deep_merge(C.DEFAULTS, {"entities": [ENTITY], "tax": taxkw})
    with pytest.raises(C.ConfigError, match=match):
        C.validate_settings(s)


def test_12b_defaults_valid():
    s = C._deep_merge(C.DEFAULTS, {"entities": [ENTITY]})
    C.validate_settings(s)
    assert s["tax"]["captcha_tip_mode"] == "ocr"
    assert s["tax"]["captcha_model"] == "glm-5.3-flash"
    assert s["tax"]["captcha_min_dist_px"] == 40


# ---- 13. 选择器从 login.json 读（复审 J） --------------------------------------

def test_13_selectors_from_login_json():
    sel = cc.captcha_selectors(SETTINGS)
    blk = C.load_selectors(SETTINGS, "login")["login_page"]["click_captcha"]
    assert sel["tip_img"] == blk["tip_img"]["selector"] == "#tpass-captcha-tip-img"
    assert sel["bg_img"] == blk["bg_img"]["selector"] == "#tpass-captcha-slider-bg-img"
    assert sel["confirm"] == blk["confirm"]["selector"] == "#tpass-captcha .click-confirm-btn"
    assert blk["tip_img"]["verified"] is False   # 未实勘，不虚标 verified


# ---- 15. 首跑实勘：底图 dataURL 是 JPEG/WebP → 转 PNG 再喂引擎（Chief 19:0x） ----


def _info_with(bg_bytes, bg_mime, tip_bytes=PNG_MAGIC, tip_mime="image/png"):
    import base64 as B64
    return {"rectLeft": 100.0, "rectTop": 200.0, "rectW": 150.0, "rectH": 90.0,
            "naturalWidth": 550, "naturalHeight": 330,
            "bgSrc": f"data:{bg_mime};base64,{B64.b64encode(bg_bytes).decode()}",
            "tipSrc": f"data:{tip_mime};base64,{B64.b64encode(tip_bytes).decode()}"}


def _patch_recognize_jpg(monkeypatch, tmp_path, engine_calls):
    """走真实 recognize_points：read_popup 返回 JPEG info，转换函数替换为写 PNG 魔数。"""
    monkeypatch.setattr(cc, "read_popup",
                        lambda page, sel=None: _info_with(JPEG_MAGIC, "image/jpeg"))
    monkeypatch.setattr(cc, "_art_dir", lambda s, a: tmp_path)
    monkeypatch.setattr(cc, "convert_to_png",
                        lambda src, dst: Path(dst).write_bytes(PNG_MAGIC) or True)
    eng = _Engine()
    orig = eng.recognize

    def rec(tip, bg, chars):
        engine_calls["tip_bytes"] = Path(tip).read_bytes()[:8]
        engine_calls["bg_bytes"] = Path(bg).read_bytes()[:8]
        return orig(tip, bg, chars)
    eng.recognize = rec
    return eng


def test_15_jpeg_bg_converted_to_png(monkeypatch, tmp_path):
    """① JPEG dataURL → 转 PNG → 识别收到 PNG 魔数；落盘原始件为 bg.jpg。"""
    calls = {}
    eng = _patch_recognize_jpg(monkeypatch, tmp_path, calls)
    points, info, art = cc.recognize_points(SETTINGS, _FakePage(), None, None, 1, lambda **kw: eng)
    assert calls["bg_bytes"].startswith(b"\x89PNG"), "引擎必须拿到 PNG"
    assert calls["tip_bytes"].startswith(b"\x89PNG")
    assert (tmp_path / "bg.jpg").exists(), "原始 JPEG 按真实扩展名留痕"
    assert all(p["x"] >= 0 for p in points)


def test_15b_webp_bg_converted(monkeypatch, tmp_path):
    """② WebP dataURL 同样转 PNG；sidecar 记 src_mime。"""
    calls = {}
    monkeypatch.setattr(cc, "read_popup",
                        lambda page, sel=None: _info_with(WEBP_MAGIC, "image/webp"))
    monkeypatch.setattr(cc, "_art_dir", lambda s, a: tmp_path)
    monkeypatch.setattr(cc, "convert_to_png",
                        lambda src, dst: Path(dst).write_bytes(PNG_MAGIC) or True)
    eng = _Engine()
    points, info, art = cc.recognize_points(SETTINGS, _FakePage(), None, None, 1, lambda **kw: eng)
    import json as J
    rec = J.loads((tmp_path / "result.json").read_text(encoding="utf-8"))
    assert rec["src_mime"]["bg"] == "image/webp"
    assert points is not None


def test_15c_convert_failed_fallback(monkeypatch, tmp_path):
    """③ 转换失败 → 步骤行 captcha image convert failed，零点击回退人工。"""
    page = _FakePage()
    res = _res()
    monkeypatch.setattr(cc, "read_popup",
                        lambda p, sel=None: _info_with(JPEG_MAGIC, "image/jpeg"))
    monkeypatch.setattr(cc, "_art_dir", lambda s, a: tmp_path)
    monkeypatch.setattr(cc, "convert_to_png", lambda src, dst: False)
    assert cc.recognize_points(SETTINGS, page, res, None, 1, _Engine()) == (None, None, None)
    assert any("captcha image convert failed" in s for s in res.steps)
    assert page.mouse.clicks == []


def test_15d_real_png_no_convert(monkeypatch, tmp_path):
    """④ 真 PNG 不走转换。"""
    calls = {"convert": 0}
    monkeypatch.setattr(cc, "read_popup",
                        lambda p, sel=None: _info_with(PNG_MAGIC, "image/png"))
    monkeypatch.setattr(cc, "_art_dir", lambda s, a: tmp_path)
    monkeypatch.setattr(cc, "convert_to_png",
                        lambda src, dst: calls.__setitem__("convert", calls["convert"] + 1) or True)
    eng = _Engine()
    cc.recognize_points(SETTINGS, _FakePage(), None, None, 1, lambda **kw: eng)
    assert calls["convert"] == 0
    assert (tmp_path / "bg.png").exists()


def test_15e_img_ext_detection():
    assert cc._img_ext(JPEG_MAGIC, "data:image/jpeg;base64,x") == "jpg"
    assert cc._img_ext(WEBP_MAGIC, "data:image/webp;base64,x") == "webp"
    assert cc._img_ext(PNG_MAGIC, "data:image/png;base64,x") == "png"
    assert cc._img_ext(JPEG_MAGIC, "") == "jpg"          # 无 MIME 看魔数


# ---- 14. TaxSession 集成（用例 1）：passed 不发人工提示、第二圈不再识别；
#          失败 → 人工提示恰一次、记录器已装、后续循环不再调识别 ------------------

ENTITY_I = {"entity_id": "x1", "name": "示例物流有限公司",
            "tax_id": "91440400MADEMO0001", "username": "u", "password_key": "k",
            "is_default": True, "finance_open_ids": ["ou_fin"]}


def _settings_i(tmp_path, **tax):
    s = C._deep_merge(C.DEFAULTS, {
        "entities": [ENTITY_I], "feishu": {"allowed_users": ["ou_fin"]},
        "bitable": {"enabled": False},
        "tax": dict({"sms_code_timeout_sec": 1, "face_scan_timeout_sec": 1,
                     "manual_wait_timeout_sec": 2, "captcha_record": True}, **tax)})
    s["paths"]["data_dir"] = str(tmp_path / "data")
    return s


def _wired_session(tmp_path, monkeypatch, classify):
    from bot import tax_session as ts
    from tests.test_wss1_screenshot_fallback import _FakePage as _Wss1Page
    # W-CAP14 ③：noclick 60s 守望用假钟（不吃真等待；sleep 推进时钟）
    class _Clk:
        t = 0.0

        @classmethod
        def time(cls):
            return cls.t

        @classmethod
        def sleep(cls, sec):
            cls.t += sec
    monkeypatch.setattr(ts, "time", _Clk)
    monkeypatch.setattr(CR, "captcha_record_enabled", lambda s: True)
    monkeypatch.setattr(CR, "install_click_recorder",
                        lambda page, wait_sec=10.0: {"tip_png": b"t", "bg_png": b"b"})
    monkeypatch.setattr(CR, "collect_and_save", lambda *a, **k: {"status": "saved", "path": "p", "clicks": 4})
    monkeypatch.setattr(ts.secrets, "require_secret", lambda k: "stub")
    sess = ts.TaxSession(_settings_i(tmp_path), dict(ENTITY_I))
    sess.page = _Wss1Page()
    # W-CAP14 ③：守望改主循环读 presence 后，主循环节拍仍要推假钟（否则时间
    # 冻结、deadline 永不超时死循环）；OCR 重试间隔走 _Clk.sleep
    sess.page.wait_for_timeout = lambda ms, _c=_Clk: setattr(_c, "t", _c.t + ms / 1000)
    sess.is_logged_in = lambda: False
    sess.goto_portal = lambda: None
    sess.dismiss_notice = lambda: False
    sess._login_entry = lambda page=None: type("C", (), {"first": type("F", (), {"click": lambda self: None})()})()
    sess._fill_login_form = lambda **k: None
    sess._ensure_slider_before_submit = lambda res: None
    sess._classify_post_login = classify
    prompts = []
    sess._human = lambda msg, shot=None: prompts.append(msg)
    return sess, prompts


def test_14_integration_auto_pass_no_human_prompt(tmp_path, monkeypatch):
    from bot import captcha_click as cc2
    calls = {"n": 0}

    def fake_auto(page, res, settings, classifier, engine_factory=None, recorder_install=None):
        calls["n"] += 1
        return True

    monkeypatch.setattr(cc2, "try_auto_click", fake_auto)
    n = {"k": 0}

    def classify():
        n["k"] += 1
        return "captcha" if n["k"] == 1 else "logged_in"   # 自动通过后状态即推进

    sess, prompts = _wired_session(tmp_path, monkeypatch, classify)
    res = sess.ensure_logged_in(code_provider=None)
    assert calls["n"] == 1, "自动路径只跑一次（复审 A：循环重入）"
    assert not any("请在浏览器窗口按提示依次点击" in p for p in prompts), \
        "自动通过不得发点选人工提示（「正在自动识别」提示除外）"
    assert res.ok
    assert not any("(human step)" in s for s in res.steps)


def test_14b_integration_auto_fail_prompt_once_no_reentry(tmp_path, monkeypatch):
    from bot import captcha_click as cc2
    calls = {"n": 0}

    def fake_auto(page, res, settings, classifier, engine_factory=None, recorder_install=None):
        calls["n"] += 1
        res.steps.append("captcha recognize failed: RuntimeError")
        return False

    monkeypatch.setattr(cc2, "try_auto_click", fake_auto)
    n = {"k": 0}

    def classify():
        n["k"] += 1
        return "captcha" if n["k"] <= 5 else "unknown"

    sess, prompts = _wired_session(tmp_path, monkeypatch, classify)
    res = sess.ensure_logged_in(code_provider=None)
    assert calls["n"] == 1, "自动失败后循环不得再次进入自动路径（复审 A）"
    assert len(prompts) == 2, "「正在自动识别」+ 人工提示各一次"
    assert any("human step" in s for s in res.steps)
    assert any("captcha recorder refreshed" in s for s in res.steps)


def test_14c_integration_recorder_refreshed_new_image_on_collect(tmp_path, monkeypatch):
    """复审必修（样本污染）：自动失败且弹窗刷新 → 记录器缓存换成新 src；人工解完
    离开 captcha 时 collect_and_save 拿到的是新图。"""
    from bot import captcha_click as cc2
    from bot import captcha_record as CR

    def fake_auto(page, res, settings, classifier, engine_factory=None, recorder_install=None):
        res.steps.append("captcha recognize failed: RuntimeError")
        return False

    monkeypatch.setattr(cc2, "try_auto_click", fake_auto)
    n = {"k": 0}

    def classify():
        n["k"] += 1
        return "captcha" if n["k"] <= 5 else "logged_in"

    sess, prompts = _wired_session(tmp_path, monkeypatch, classify)
    # W-CAP14 ③：presence 计数要见人工活动（>基线），否则 60s 判无人提前退；
    # __capClicks 读图 JS 返回 None 走原自动失败路径。装监听回 1（=基线），
    # 之后每圈读回 7（人开始点了）
    _cnt = {"installed": False, "reads": 0}

    def _eval14c(js, arg=None):
        if "__capPresence === undefined" in js:
            _cnt["installed"] = True
            return 1
        if "__capPresence" in js:
            _cnt["reads"] += 1
            return 1 if _cnt["reads"] == 1 else 7    # 首读=基线，之后人开始点
        return None
    sess.page.evaluate = _eval14c
    # W-CAP14 ③：人工在场 → 等满人工窗口；显式给 900（不再受 manual=2 钉的旧上限）
    sess.settings["tax"]["captcha_human_wait_sec"] = 900
    # 覆盖 _wired_session 里的记录器替身：第一次装旧图、重装新图
    installs = {"n": 0}

    def fake_install(page, wait_sec=10.0):
        installs["n"] += 1
        return {"tip_png": b"t", "bg_png": f"img{installs['n']}".encode()}

    monkeypatch.setattr(CR, "install_click_recorder", fake_install)
    collected = {"images": None}
    monkeypatch.setattr(CR, "collect_and_save",
                        lambda page, s, images=None, auto_ok=False:
                        collected.update(images=images) or {"status": "saved", "path": "p", "clicks": 4})
    sess.ensure_logged_in(code_provider=None)
    assert installs["n"] == 2, "自动失败后重装一次刷新缓存"
    assert collected["images"] == {"tip_png": b"t", "bg_png": b"img2"}, \
        "人工收点必须用刷新后的新图，不能是首次进入的旧图"
