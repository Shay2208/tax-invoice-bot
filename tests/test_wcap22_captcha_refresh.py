# -*- coding: utf-8 -*-
r"""W-CAP22 真机 22:24 缺陷：点选点错后不判「已刷新」、on_demand 进人工窗挂 9 分钟。

架构师口径：
- passed 只认「弹窗不在 + 分类器 ∈ {sms, role_select, logged_in, face}」，unknown 永不通过。
- refreshed 证据任一：题面 src 变 / 底图 src 变 / 点击痕迹清零 / 弹窗在且 captcha 到轮询结束。
- unconfirmed（8s 轮询仍 unknown）：不点第二次。
- on_demand：自动失败即登录失败返回，60s/900s 人工窗只留给 persistent。
- 整轮硬上限 150s（替身时钟）。
纯替身：不联网、不碰 9222、不调真模型。
"""
import base64
from pathlib import Path

import pytest

from bot import captcha_click as cc
from bot import config as C
from bot import tax_session as TS

PNG_MAGIC = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8


def _src(tag):
    return "data:image/png;base64," + base64.b64encode(PNG_MAGIC + tag.encode()).decode()


INFO = {"rectLeft": 100.0, "rectTop": 200.0, "rectW": 150.0, "rectH": 90.0,
        "naturalWidth": 550, "naturalHeight": 330, "bgSrc": _src("bg1"), "tipSrc": _src("tip1")}
PTS = [{"x": 275, "y": 165}, {"x": 80, "y": 60}, {"x": 400, "y": 220}, {"x": 150, "y": 300}]


class _Mouse:
    def __init__(self):
        self.clicks = []

    def click(self, x, y):
        self.clicks.append((x, y))


class _Loc:
    def __init__(self, page, sel):
        self.page, self.sel = page, sel

    @property
    def first(self):
        return self

    def click(self, timeout=None, force=False):
        if self.sel == cc.REFRESH_BTN_SEL and self.page.refresh_btn_broken:
            raise RuntimeError("no such button")
        if self.sel != cc.REFRESH_BTN_SEL and getattr(self.page, "confirm_fails", 0) > 0:
            # 真机 10:45：换图后 confirm 重渲染——前 N 次点抛 TimeoutError，
            # 只有 force 重试路径成功
            self.page.confirm_fails -= 1
            if not force:
                raise RuntimeError("TimeoutError")
        self.page.confirms.append(self.sel)
        if self.sel == cc.REFRESH_BTN_SEL:
            # ↻ 生效：题面/底图同时换新（慢换图用例 refresh_instant=False 延迟到 slow_wait）
            self.page._refresh_t = _CLOCK["t"]
            self.page.refresh_count += 1
            if getattr(self.page, "refresh_instant", True):
                self.page.info["tipSrc"] = _src(f"tipR{self.page.refresh_count}")
                self.page.info["bgSrc"] = _src(f"bgR{self.page.refresh_count}")

    def count(self):
        return self.page.root_count

    def bounding_box(self):
        if getattr(self.page, "root_box_fn", None):
            return self.page.root_box_fn()   # 可注入漂移 box（滑动场景）
        return self.page.confirm_box


class _Page:
    """22:458 场景替身：确定后先 unknown，1.5s 后弹窗回来 + 新题面/底图。"""

    def __init__(self):
        self.info = dict(INFO)
        self.mouse = _Mouse()
        self.confirms = []
        self.auto_flags = []
        self.human_clicks = []          # 记录器痕迹：非空 4 条
        self.waits = []
        self.root_count = 0             # 确定后弹窗消失（unknown 阶段）
        self.confirm_box = {"x": 485.0, "y": 407.0, "width": 288.0, "height": 26.0}
        self.refresh_btn_broken = False  # True=↻ 按钮点不到（走坐标兜底/失败路径）
        self.refresh_count = 0
        self._refresh_t = None           # ↻ 点击时的假钟时刻（慢换图用例锚定）
        self.confirm_fails = 0           # confirm 需 force 兜底的剩余失败次数（10:45）
        self.root_box_fn = None          # 漂移 box 注入（滑动场景用例）

    def evaluate(self, js, arg=None):
        if "__capClicks" in js:
            return self.human_clicks
        if "__capAuto" in js:
            self.auto_flags.append(arg)
            return None
        if "naturalWidth" in js:
            return dict(self.info)       # 拷贝：同真 DOM，每次读是独立快照
        if "return b ?" in js:
            return self.info["bgSrc"]
        if "return t ?" in js:
            return self.info["tipSrc"]
        raise AssertionError(f"意外 evaluate: {js[:60]}")

    def locator(self, sel):
        return _Loc(self, sel)

    def wait_for_timeout(self, ms):
        _CLOCK["t"] += ms / 1000.0
        self.waits.append(ms)
        # 22:24 场景：点完确定 1.5s 后税局换新题（弹窗重建 + src 变）
        if _CLOCK["t"] >= 1001.5 and self.root_count == 0:
            self.root_count = 1
            self.info["tipSrc"] = _src("tip2")
            self.info["bgSrc"] = _src("bg2")
        # 第二轮重试成功：3s 后税局接受，弹窗消失、页面推进
        if _CLOCK["t"] >= 1003.0:
            self.root_count = 0


class _Clock:
    def time(self):
        return _CLOCK["t"]


_CLOCK = {"t": 1000.0}


@pytest.fixture(autouse=True)
def _fake_clock(monkeypatch):
    monkeypatch.setattr(cc, "time", _Clock())
    monkeypatch.setattr(cc, "_now", _Clock().time)   # 时序判据（刷新/静止）与假钟同源
    _CLOCK["t"] = 1000.0
    yield


def _settings(**tax):
    return C._deep_merge(C.DEFAULTS, {"tax": tax})


def _res():
    return type("R", (), {"steps": [], "screenshot": None})()


def _patch_recognize(monkeypatch, tmp_path):
    """替身识别：第一轮用旧 src（未过期间刷新校验），第二轮读到的 info 是新题。"""
    def fake_rec(settings, page_, res_=None, sel=None, attempt=1, engine_factory=None):
        return PTS, dict(page_.info), tmp_path
    monkeypatch.setattr(cc, "recognize_points", fake_rec)


# ---- 用例 1：unknown→captcha+新 src 判 refreshed，用新题重试恰一次 ----------------

def test_1_popup_rebuild_with_new_tip_is_refreshed_and_retries(monkeypatch, tmp_path):
    page = _Page()
    res = _res()
    _patch_recognize(monkeypatch, tmp_path)

    def classifier():
        # <1002 unknown（22:24 形态）→ 1002–1003 captcha（新题）→ ≥1003 logged_in（第二轮过）
        if _CLOCK["t"] >= 1003.0:
            return "logged_in"
        return "captcha" if _CLOCK["t"] >= 1002.0 else "unknown"

    assert cc.try_auto_click(page, res, _settings(), classifier) is True
    assert any("captcha refreshed after attempt 1, retry once" in s for s in res.steps)
    assert len(page.mouse.clicks) == 8                     # 两轮各 4 点
    assert res.captcha_settle_outcome == "accepted"


# ---- 用例 2：unknown 持续到轮询结束 → unconfirmed，不点第二次 --------------------

def test_2_unknown_to_the_end_triggers_refresh_then_exhausts(monkeypatch, tmp_path):
    """8s 轮询仍 unknown → 点 ↻ 强制换图；连续 unknown 到 refresh_tries 耗尽 → 失败。"""
    page = _Page()
    page.root_count = 1
    page.wait_for_timeout = lambda ms: _CLOCK.__setitem__("t", _CLOCK["t"] + ms / 1000.0)
    res = _res()
    monkeypatch.setattr(cc, "recognize_points",
                        lambda s, p, r=None, sel=None, attempt=1, e=None: (PTS, dict(page.info), tmp_path))
    assert cc.try_auto_click(page, res, _settings(), lambda: "unknown") is False
    assert page.confirms.count(cc.REFRESH_BTN_SEL) == 3
    assert any("refresh tries exhausted" in s for s in res.steps)
    assert res.captcha_settle_outcome == "unconfirmed"


# ---- 用例 3：passed 只认四个后继状态；弹窗在+captcha 到结束=refreshed ------------

def test_3_passed_only_for_known_next_states(monkeypatch, tmp_path):
    for state, expect in (("sms", True), ("role_select", True),
                          ("logged_in", True), ("face", True), ("unknown", False)):
        page = _Page()
        page.wait_for_timeout = lambda ms: _CLOCK.__setitem__("t", _CLOCK["t"] + ms / 1000.0)
        monkeypatch.setattr(cc, "recognize_points",
                            lambda s, p, r=None, sel=None, attempt=1, e=None: (PTS, dict(INFO), tmp_path))
        assert cc.try_auto_click(page, _res(), _settings(), lambda s=state: s) is expect, state

    # 弹窗在 + captcha 持续到轮询结束 → refreshed（证据 4），非 passed
    page = _Page()
    page.wait_for_timeout = lambda ms: _CLOCK.__setitem__("t", _CLOCK["t"] + ms / 1000.0)
    page.root_count = 1
    monkeypatch.setattr(cc, "recognize_points",
                        lambda s, p, r=None, sel=None, attempt=1, e=None: (PTS, dict(INFO), tmp_path))
    res = _res()
    assert cc.try_auto_click(page, res, _settings(), lambda: "captcha") is False
    assert res.captcha_settle_outcome == "refreshed"


# ---- 用例 4：点击痕迹清零判 refreshed（证据 3） -----------------------------------

def test_4_clicks_cleared_counts_as_refreshed(monkeypatch, tmp_path):
    page = _Page()
    page.root_count = 1
    page.human_clicks = [{"inMask": False}] * 4       # 点完时 4 条（非人工遮罩内，不触发让路）

    def wait(ms):                                     # 确定后的首次轮询起，税局清空痕迹
        _CLOCK["t"] += ms / 1000.0
        if getattr(page, "_confirmed", False):
            page.human_clicks = []
    page.wait_for_timeout = wait

    real_click = cc.click_captcha

    def click_and_mark(p, pts, inf, r, s):
        ok = real_click(p, pts, inf, r, s)
        page._confirmed = True
        return ok
    monkeypatch.setattr(cc, "click_captcha", click_and_mark)
    calls = {"n": 0}

    def fake_rec(settings, p, r=None, sel=None, attempt=1, e=None):
        calls["n"] += 1
        if calls["n"] == 1:
            return PTS, dict(INFO), tmp_path
        res.steps.append("captcha recognize failed (transport)")   # 非难字：走现有失败路径
        return None, None, None
    monkeypatch.setattr(cc, "recognize_points", fake_rec)
    res = _res()
    # 单次上限：refreshed 判定本身即断言对象，避免第二轮 pre_clicks=0 混入 unconfirmed
    assert cc.try_auto_click(page, res, _settings(captcha_auto_max_attempts=1),
                             lambda: "unknown") is False
    assert res.captcha_settle_outcome == "refreshed"


# ---- 用例 5：整轮硬上限 150s（替身时钟） ----------------------------------------

def test_5_round_timeout_hard_cap(monkeypatch, tmp_path):
    page = _Page()
    page.wait_for_timeout = lambda ms: _CLOCK.__setitem__("t", _CLOCK["t"] + ms / 1000.0)
    page.root_count = 1
    monkeypatch.setattr(cc, "recognize_points",
                        lambda s, p, r=None, sel=None, attempt=1, e=None:
                        (_CLOCK.__setitem__("t", _CLOCK["t"] + 80) or (PTS, dict(INFO), tmp_path)))
    res = _res()
    # 每轮识别耗时 80s：attempt3 开工前 1160 > 1150 → 整轮硬上限截断
    assert cc.try_auto_click(page, res, _settings(captcha_round_timeout_sec=150,
                                                  captcha_auto_max_attempts=4),
                             lambda: "captcha") is False
    assert any("captcha round timeout" in s for s in res.steps)
    assert len(page.mouse.clicks) <= 12               # 上限截断，不点满 4 轮


# ---- tax_session：on_demand 不进人工窗；persistent 返回 None 走原人工窗 ----------
# 用真 TaxSession（profile/选择器落 tmp），测真方法 maybe_captcha_fail_fast。

ENTITY = {"entity_id": "x1", "name": "示例物流有限公司",
          "tax_id": "91440400MADEMO0001", "username": "u", "password_key": "k",
          "is_default": True, "finance_open_ids": ["ou_fin"]}


def _ts_settings(tmp_path, **tax):
    s = C._deep_merge(C.DEFAULTS, {
        "entities": [ENTITY], "feishu": {"allowed_users": ["ou_fin"]},
        "bitable": {"enabled": False},
        "tax": dict({"sms_code_timeout_sec": 1, "face_scan_timeout_sec": 1}, **tax)})
    s["paths"]["data_dir"] = str(tmp_path / "data")
    return s


def _real_sess(tmp_path, monkeypatch, mode):
    from bot import tax_session as ts
    monkeypatch.setattr(ts.secrets, "require_secret", lambda k: "stub")
    sess = ts.TaxSession(_ts_settings(tmp_path, session_mode=mode), dict(ENTITY))
    return sess


def test_6_on_demand_fail_fast_returns_login_result(monkeypatch, tmp_path):
    """on_demand：点选未自动解决 → ok=False 登录失败（上层落 waiting_login）。"""
    from bot import captcha_record as CR
    monkeypatch.setattr(CR, "captcha_record_enabled", lambda s: False)
    sess = _real_sess(tmp_path, monkeypatch, "on_demand")
    res = _res()
    res.captcha_settle_outcome = "unconfirmed"
    lr = sess.maybe_captcha_fail_fast(res)
    assert lr is not None and lr.ok is False
    assert "按需登录不进人工等待" in lr.reason and "unconfirmed" in lr.reason
    assert any("on_demand" in s for s in res.steps)


def test_7_persistent_returns_none_keeps_human_window(monkeypatch, tmp_path):
    """persistent：返回 None，人工窗原样保留（wcap14 集成用例钉旧路径）。"""
    from bot import captcha_record as CR
    monkeypatch.setattr(CR, "captcha_record_enabled", lambda s: False)
    sess = _real_sess(tmp_path, monkeypatch, "persistent")
    assert sess.maybe_captcha_fail_fast(_res()) is None


def test_8_ensure_logged_in_wires_fail_fast_both_call_sites():
    """接线钉：ensure_logged_in 的 fail-fast 落点（W-HUMAN1 退回修复 12dc905 后调整）。

    Chief 20:4x 演练退回：assist 钩子移到公共路径后，自动块内的 fail_fast 已删——
    否则 on_demand 自动失败时 fail_fast 抢在 assist 前触发（演练第二轮实证）。
    现语义：fail_fast 唯一落点 = 人工窗之前（assist 用尽后才轮到它），
    on_demand 快速失败语义由该落点承载，persistent 人工窗不受影响。"""
    import inspect
    from bot import tax_session as ts
    src = inspect.getsource(ts.TaxSession.ensure_logged_in)
    assert src.count("maybe_captcha_fail_fast") == 1
    assert "captcha_human_wait_sec" in src        # persistent 人工窗仍在
    # assist（开时）在 fail_fast 之前：不可用/超时两次才轮到快速失败
    assert src.index("_captcha_human_assist(res)") < src.index("maybe_captcha_fail_fast")


def test_9_on_demand_manual_wait_keeps_human_window(monkeypatch, tmp_path):
    """12-10：on_demand + tax.captcha_manual_wait_sec>0 → 不快速失败（返回 None），
    交回既有人工窗；步骤行不记快速失败。"""
    from bot import captcha_record as CR
    monkeypatch.setattr(CR, "captcha_record_enabled", lambda s: False)
    sess = _real_sess(tmp_path, monkeypatch, "on_demand")
    sess.settings["tax"]["captcha_manual_wait_sec"] = 180
    res = _res()
    assert sess.maybe_captcha_fail_fast(res) is None
    assert not any("on_demand" in s for s in res.steps)


def test_10_manual_wait_bad_value_falls_back_to_fail_fast(monkeypatch, tmp_path):
    """非法值（非数字/负数/空）按 0 处理：仍是快速失败，不能因为配置写坏就把人工窗悄悄打开。"""
    from bot import captcha_record as CR
    monkeypatch.setattr(CR, "captcha_record_enabled", lambda s: False)
    sess = _real_sess(tmp_path, monkeypatch, "on_demand")
    for bad in ("abc", -5, None):
        sess.settings["tax"]["captcha_manual_wait_sec"] = bad
        assert sess._captcha_manual_wait_sec() == 0, bad
        assert sess.maybe_captcha_fail_fast(_res()) is not None, bad


def test_11_human_window_prefers_manual_wait_sec():
    """人工窗时长：captcha_manual_wait_sec 优先于 captcha_human_wait_sec / manual_wait_timeout_sec。"""
    import inspect
    src = inspect.getsource(TS.TaxSession.ensure_logged_in)
    assert "self._captcha_manual_wait_sec() or" in src
    assert src.index("self._captcha_manual_wait_sec()") < src.index('self.tax.get("captcha_human_wait_sec")')


# ---- ↻ 刷新换图（Chief 10:20 定标 #tpass-captcha-slider-refresh-btn）--------------

def test_9_difficult_then_refresh_then_pass(monkeypatch, tmp_path):
    """用例 1：难字不点 → 点 ↻ 换图 → 第二张识别通过（真机 10:10-10:19 的目标行为）。"""
    page = _Page()
    page.root_count = 1
    res = _res()
    calls = {"n": 0}

    def fake_rec(settings, page_, r=None, sel=None, attempt=1, e=None):
        calls["n"] += 1
        if calls["n"] == 1:
            res.steps.append("captcha ocr uncertain after 1 vote round(s): 难字，不点")
            return None, None, None
        return PTS, dict(page_.info), tmp_path
    monkeypatch.setattr(cc, "recognize_points", fake_rec)

    def classifier():
        if _CLOCK["t"] >= 1011.0:
            page.root_count = 0      # 第二张被接受：弹窗消失
            return "logged_in"
        return "captcha" if _CLOCK["t"] >= 1002.0 else "unknown"
    assert cc.try_auto_click(page, res, _settings(), classifier) is True
    assert page.confirms.count(cc.REFRESH_BTN_SEL) == 1
    assert calls["n"] == 3   # 图2 第一轮 refreshed（假钟内税局未再换图）→ 第二轮通过
    assert any("captcha image ready (tip …" in s for s in res.steps)  # ③ 留痕钉（图2 起）
    assert any("refresh button clicked" in s for s in res.steps)
    assert res.captcha_refresh_index == 1 and res.captcha_settle_outcome == "accepted"


def test_10_refresh_tries_exhausted_login_fail(monkeypatch, tmp_path):
    """用例 2：4 张图全是难字 → 3 次 ↻ 耗尽 → False（login_fail 落 waiting_login）。"""
    page = _Page()
    page.root_count = 1
    res = _res()
    calls = {"n": 0}

    def fake_rec(settings, page_, r=None, sel=None, attempt=1, e=None):
        calls["n"] += 1
        res.steps.append("captcha ocr uncertain after 1 vote round(s): 难字，不点")
        return None, None, None
    monkeypatch.setattr(cc, "recognize_points", fake_rec)
    assert cc.try_auto_click(page, res, _settings(), lambda: "captcha") is False
    assert page.confirms.count(cc.REFRESH_BTN_SEL) == 3      # refresh_tries 默认 3
    assert calls["n"] == 4                                    # 4 张图各读一次
    assert any("refresh tries exhausted" in s for s in res.steps)


def test_11_refresh_unavailable_falls_back(monkeypatch, tmp_path):
    """用例 3：↻ 按钮点不到 + 坐标兜底也失败 → 走现有失败路径，不挂住。"""
    page = _Page()
    page.root_count = 1
    page.refresh_btn_broken = True
    page.confirm_box = None          # 兜底也无 confirm box
    res = _res()

    def fake_rec(settings, page_, r=None, sel=None, attempt=1, e=None):
        res.steps.append("captcha ocr uncertain after 1 vote round(s): 难字，不点")
        return None, None, None
    monkeypatch.setattr(cc, "recognize_points", fake_rec)
    assert cc.try_auto_click(page, res, _settings(), lambda: "captcha") is False
    assert any("refresh button not found" in s for s in res.steps)


def test_12_rejected_refreshed_never_clicks_refresh_button(monkeypatch, tmp_path):
    """架构师口径：被拒后 refreshed = 税局已换图，不点 ↻（对照 test_1 的 22:458 场景）。"""
    page = _Page()
    res = _res()
    _patch_recognize(monkeypatch, tmp_path)

    def classifier():
        if _CLOCK["t"] >= 1003.0:
            return "logged_in"
        return "captcha" if _CLOCK["t"] >= 1002.0 else "unknown"
    assert cc.try_auto_click(page, res, _settings(), classifier) is True
    assert page.confirms.count(cc.REFRESH_BTN_SEL) == 0


def test_13_refresh_waits_for_image_change(monkeypatch, tmp_path):
    """刷新不可用口径：点后 3s 题面/底图 src 没变 → 刷新不可用走失败路径。"""
    page = _Page()
    page.root_count = 1
    page.refresh_btn_broken = True   # ↻ 不可点
    res = _res()

    def fake_rec(settings, page_, r=None, sel=None, attempt=1, e=None):
        res.steps.append("captcha ocr uncertain after 1 vote round(s): 难字，不点")
        return None, None, None
    monkeypatch.setattr(cc, "recognize_points", fake_rec)
    assert cc.try_auto_click(page, res, _settings(), lambda: "captcha") is False
    assert any("no image change" in s for s in res.steps)   # 刷新不可用口径


# ---- 真机 10:45 缺陷：↻ 后记录器脱节 + confirm 失效 --------------------------------

def test_14_refresh_reinstalls_recorder(monkeypatch, tmp_path):
    """↻ 成功后必须重装记录器（10:45：4 点全落在旧监听外，统计 0 点击）。"""
    page = _Page()
    page.root_count = 1
    res = _res()
    calls = {"n": 0, "reinstall": 0}

    def fake_rec(settings, page_, r=None, sel=None, attempt=1, e=None):
        calls["n"] += 1
        if calls["n"] == 1:
            res.steps.append("captcha ocr uncertain after 1 vote round(s): 难字，不点")
            return None, None, None
        return PTS, dict(page_.info), tmp_path
    monkeypatch.setattr(cc, "recognize_points", fake_rec)

    def classifier():
        if _CLOCK["t"] >= 1011.0:
            page.root_count = 0
            return "logged_in"
        return "captcha" if _CLOCK["t"] >= 1002.0 else "unknown"

    def reinstall():
        calls["reinstall"] += 1
        return True
    assert cc.try_auto_click(page, res, _settings(), classifier,
                             recorder_install=reinstall) is True
    assert calls["reinstall"] == 1
    assert any("recorder reinstalled after refresh" in s for s in res.steps)


def test_15_confirm_stale_force_retry_succeeds(monkeypatch, tmp_path):
    """10:45：换图后 confirm TimeoutError → 等 1s 重定位 + force 点一次成功。"""
    page = _Page()
    page.root_count = 1
    page.confirm_fails = 2        # 普通点击与容器兜底各失效一次
    res = _res()
    _patch_recognize(monkeypatch, tmp_path)

    def classifier():
        if _CLOCK["t"] >= 1011.0:
            page.root_count = 0
            return "logged_in"
        return "unknown"
    assert cc.try_auto_click(page, res, _settings(), classifier) is True
    # 本测聚焦 force 兜底：confirm 失效两连后全部成功落点（后续轮次按假钟自然收敛）
    assert len(page.confirms) >= 2 and len(page.mouse.clicks) >= 8
    assert not any("confirm click failed" in s for s in res.steps)


# ---- 真机 11:03 时序：刷新慢于判据 / 换图后弹窗滑动 -------------------------------

def test_16_refresh_slow_still_accepted(monkeypatch, tmp_path):
    """11:04 真机：↻ 后 5s 新图才到（弹窗先消失）→ 10s 判据内算刷新成功；
    3s 判据对照组必判不可用（验红锚：回退 timeout_sec=3 → 本条红）。"""
    page = _Page()
    page.root_count = 1
    page.refresh_instant = False   # 慢换图：src 由 slow_wait 在第 11 次轮询才变
    main_page = page
    res = _res()
    calls = {"n": 0}

    def fake_rec(settings, p, r=None, sel=None, attempt=1, e=None):
        calls["n"] += 1
        if calls["n"] == 1:
            res.steps.append("captcha ocr uncertain after 1 vote round(s): 难字，不点")
            return None, None, None
        return PTS, dict(page.info), tmp_path
    monkeypatch.setattr(cc, "recognize_points", fake_rec)

    orig_wait = page.wait_for_timeout

    def slow_wait(ms):        # 第 11 次轮询起换图（≈5s：超旧 3s 判据，10s 内）——钉 10s 判据
        _CLOCK["t"] += ms / 1000.0
        slow_wait.n += 1
        if slow_wait.n >= 11 and page is main_page \
                and page.info["tipSrc"] == _src("tip1"):
            page.info["tipSrc"] = _src("tipRslow")
            page.info["bgSrc"] = _src("bgRslow")
    slow_wait.n = 0
    page.wait_for_timeout = slow_wait

    # 直测 _refresh_image（确定性：换图延迟相对点击 +5s；3s 回退必红、10s 必过）
    sel = cc.captcha_selectors(_settings())
    info = dict(page.info)
    assert cc._refresh_image(page, info, sel, res, timeout_sec=10) is True
    assert page.refresh_count == 1
    assert any("refresh button clicked" in s for s in res.steps)
    assert not any("no image change" in s for s in res.steps)

    # 回退口径对照：3s 判据下同一慢换图 → 判不可用（验红锚）
    page2 = _Page()
    page2.refresh_instant = False   # 永不换图：3s 判据下应判不可用
    page2.wait_for_timeout = page.wait_for_timeout   # 同款慢换图
    res2 = _res()
    assert cc._refresh_image(page2, dict(page2.info), sel, res2,
                             timeout_sec=3) is False
    assert any("no image change" in s for s in res2.steps)


def test_17_wait_popup_stable_before_geometry(monkeypatch, tmp_path):
    """换图后必须等根 box 连续 ≥600ms 不变才读几何（10:59 4 点偏移根因）。
    上半：_wait_popup_stable 单元直测（漂移 box 永不静止→超时 False）；下半：全链
    断言换图后读几何前有「captcha image ready」留痕（③ Chief 核对口径）。"""
    page = _Page()
    page.root_count = 1
    res = _res()
    boxes = {"n": 0}

    def drifting_box():
        boxes["n"] += 1
        return {"x": 219.0 + boxes["n"] * 80.0, "y": 160.0,   # 一直滑：永不静止
                "width": 300.0, "height": 260.0}
    page.root_box_fn = drifting_box
    sel = cc.captcha_selectors(_settings())
    assert cc._wait_popup_stable(page, sel, res) is False
    assert any("popup not settled" in s for s in res.steps)
    assert boxes["n"] > 1                                       # 确实轮询了

    # 静止 box → True
    page2 = _Page()
    res2 = _res()
    assert cc._wait_popup_stable(page2, sel, res2) is True
