"""W-CAP5/W-CAP6：A 短信步自动发码 + B 收点时序 + C temperature 固定。

验收锚点（Chief/架构师 14:4x 派单 + W-CAP6 追加）：
- 时序：sms send clicked → code_provider → sms code received（id 尾 6 位步骤行）
  → filled → sms login clicked → state=logged_in；
- 无 provider 零点击；captcha→sms 序列 collect 先于 provider；
- VLM payload 固定 temperature=0 / top_p=1（同图重复调用不稳的头号嫌疑）；
- W-CAP6 B：填+提交后仍在 sms——有「码错/过期」提示才重发（等「重新获取」可见），
  无提示重点一次「登录」、再不动就退出且 provider 只调 1 次。

全替身，不碰浏览器/9222/真实飞书。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from bot import captcha_record as CR
from bot import config as C
from bot import tax_session as ts

ENTITY = {
    "entity_id": "x1", "name": "示例物流有限公司", "tax_id": "91440400MADEMO0001",
    "username": "u", "password_key": "k", "is_default": True, "finance_open_ids": ["ou_fin"],
}


class _ByText:
    def __init__(self, page, text):
        self.page, self.text = page, text
        self.first = self

    def click(self):
        self.page.by_text_calls.append(f"click:{self.text}")

    def is_visible(self):
        return self.text in self.page.visible_texts or self.page.by_text_result == "hit"

    def wait_for(self, state="visible", timeout=None):
        pass


class _NeutralLoc:
    """万能 locator 替身：所有动作 no-op、is_visible 可编程。"""

    def __init__(self, visible=False):
        self._visible = visible
        self.first = self

    def filter(self, *a, **k):
        return self

    def click(self, timeout=None, **k):
        pass

    def fill(self, *a, **k):
        pass

    def type(self, *a, **k):
        pass

    def press(self, *a, **k):
        pass

    def is_visible(self):
        return self._visible


class _SmsFakePage:
    """get_by_text 可编程；其余接口最小可用（url/wait_for_url/locator/screenshot）。"""

    url = "https://tpass.guangdong.chinatax.gov.cn/#/login"

    def __init__(self, by_text_result="hit", visible_texts=()):
        self.by_text_result = by_text_result
        self.visible_texts = list(visible_texts)
        self.by_text_calls: list[str] = []
        self.is_visible_results: list[bool] = []

    def get_by_text(self, text, exact=True):
        self.by_text_calls.append(text)
        if self.by_text_result == "hit":
            return _ByText(self, text)
        raise AssertionError(f"get_by_text 不应被调（结果模式={self.by_text_result}）")

    def inner_text(self, selector):
        # W-CAP6 rev2：_find_sms_error_hint 改读整页正文 + Python 正则搜。
        # visible_texts 里的文本就是「页面正文」——喂了「验证码错误」才命中提示，
        # 不喂就搜不到（never/hit 模式都不再碰 get_by_text）。
        return "\n".join(self.visible_texts)

    def wait_for_timeout(self, ms):
        pass

    def wait_for_url(self, *a, **k):
        pass

    def locator(self, *a, **k):
        return _NeutralLoc()

    def screenshot(self, *a, **k):
        return None


def _settings(tmp_path):
    s = C._deep_merge(C.DEFAULTS, {
        "entities": [ENTITY], "feishu": {"allowed_users": ["ou_fin"]},
        "bitable": {"enabled": False},
        "tax": {"sms_code_timeout_sec": 1, "face_scan_timeout_sec": 1,
                 "manual_wait_timeout_sec": 2},
    })
    s["paths"]["data_dir"] = str(tmp_path / "data")
    return s


def _sess(tmp_path, page, s=None):
    sess = ts.TaxSession(s or _settings(tmp_path), dict(ENTITY))
    sess.page = page
    sess.is_logged_in = lambda: False
    sess.goto_portal = lambda: None
    sess.dismiss_notice = lambda: False
    sess._login_entry = lambda page=None: type("C", (), {"first": type("F", (), {"click": lambda self: None})()})()
    return sess


def _stub_login_steps(sess, monkeypatch):
    monkeypatch.setattr(ts.secrets, "require_secret", lambda k: "stub")
    sess._fill_login_form = lambda **k: None
    sess._ensure_slider_before_submit = lambda res: None


def _stub_fill(sess, monkeypatch):
    sess._fill_sms_code = lambda code, res=None: None


# ---- A：先点获取验证码，再调 provider -----------------------------------------

def test_sms_provider_called_after_send_click(tmp_path, monkeypatch):
    """验收时序：sms send clicked → provider → sms code received 步骤行 → filled。"""
    page = _SmsFakePage("hit")
    sess = _sess(tmp_path, page)
    _stub_login_steps(sess, monkeypatch)
    _stub_fill(sess, monkeypatch)
    state = {"n": 0}

    def classify():
        state["n"] += 1
        return ["sms", "sms", "logged_in", "logged_in"][min(state["n"], 4) - 1] \
            if state["n"] <= 4 else "logged_in"

    sess._classify_post_login = classify
    order: list[str] = []

    class _Prov:
        last_match = {"message_id": "om_abcdef901234", "create_time": 1, "waited_sec": 7}

        def __call__(self, entity, message):
            order.append("provider")
            return "123456"

    def spy_click(self, retry, res):
        order.append("send_click")
        res.steps.append("sms send clicked (获取验证码)")

    monkeypatch.setattr(ts.TaxSession, "_click_sms_send", spy_click)
    res = sess.ensure_logged_in(code_provider=_Prov())
    assert order == ["send_click", "provider"], f"点击必须先于 provider，实际 {order}"
    assert res.ok is True
    steps = " | ".join(res.steps)
    assert "sms code received id=…901234 等待=7s" in steps, "取码步骤行必须含 id 尾 6 位"
    assert "123456" not in steps, "码值不进步骤（fixture 里 id 尾 6 位≠码值）"


def test_sms_no_provider_zero_click(tmp_path, monkeypatch):
    """无 provider（人工路径）：零 get_by_text 调用，直接返回 sms needed。"""
    page = _SmsFakePage("never")   # 被调即抛
    sess = _sess(tmp_path, page)
    _stub_login_steps(sess, monkeypatch)
    state = {"n": 0}

    def classify():
        state["n"] += 1
        return "sms" if state["n"] == 1 else "unknown"

    sess._classify_post_login = classify
    res = sess.ensure_logged_in(code_provider=None)
    assert res.ok is False and res.reason.startswith("sms code required")
    assert page.by_text_calls == [], "无 provider 不得点获取验证码（人工路径不变）"


def test_sms_retry_clicks_resend(tmp_path, monkeypatch):
    """W-CAP6 B：round 2 不再无条件重发——无「码错」提示时不点「重新获取」，
    只重点一次「登录」，provider 全程只调 1 次（重发路径由
    test_submitted_with_error_prompt_resends 单独覆盖）。"""
    page = _SmsFakePage("never")   # 正文无提示词 → inner_text 搜不到 → 走「重点登录」分支
    sess = _sess(tmp_path, page)
    _stub_login_steps(sess, monkeypatch)
    state = {"n": 0}

    def classify():
        state["n"] += 1
        return "sms"

    sess._classify_post_login = classify
    texts: list[str] = []

    def spy_click(self, retry, res):
        texts.append("重新获取" if retry else "获取验证码")

    monkeypatch.setattr(ts.TaxSession, "_click_sms_send", spy_click)
    _stub_fill(sess, monkeypatch)
    calls = {"provider": 0}

    def provider(e, m):
        calls["provider"] += 1
        return "123456"

    res = sess.ensure_logged_in(code_provider=provider, max_sms_rounds=2)
    assert texts == ["获取验证码"], f"无提示不得重发，实际 {texts}"
    assert calls["provider"] == 1
    assert res.ok is False


# ---- B：captcha→sms 序列先 collect 再 provider --------------------------------

def test_collect_before_provider_in_captcha_to_sms(tmp_path, monkeypatch):
    from tests.test_wss1_screenshot_fallback import _FakePage as _Wss1Page
    order: list[str] = []
    monkeypatch.setattr(CR, "captcha_record_enabled", lambda s: True)
    monkeypatch.setattr(CR, "install_click_recorder",
                        lambda page: order.append("install") or {"tip_png": b"t", "bg_png": b"b"})
    monkeypatch.setattr(CR, "collect_and_save",
                        lambda page, s, images=None: order.append("collect") or None)
    s = _settings(tmp_path)
    s["tax"]["captcha_record"] = True
    sess = _sess(tmp_path, _Wss1Page(), s)
    _stub_login_steps(sess, monkeypatch)
    _stub_fill(sess, monkeypatch)
    state = {"n": 0}

    def classify():
        state["n"] += 1
        return ["captcha", "sms", "sms", "unknown"][min(state["n"], 4) - 1]

    sess._classify_post_login = classify

    def provider(entity, message):
        order.append("provider")
        return None   # 等不到码 → abort，时序已核

    sess.ensure_logged_in(code_provider=provider)
    assert order.index("collect") < order.index("provider"), \
        f"collect 必须先于 provider（进 sms 阻塞前），实际 {order}"


# ---- W-CAP6 B：已提交仍在 sms 的轮次判定 ---------------------------------------

def test_submitted_with_error_prompt_resends(tmp_path, monkeypatch):
    """有「码错」提示 → 等「重新获取」→ 点重发 → provider 第 2 次取新码；
    第 2 次取码后清掉正文提示词（模拟新码生效、页面推进），round 2 提交后
    classify sms → 无提示 → 宽限 → logged_in → ok（复核缺陷1：第 2 个码有生效窗口）。"""
    page = _SmsFakePage("hit", visible_texts=["验证码错误"])
    sess = _sess(tmp_path, page)
    _stub_login_steps(sess, monkeypatch)
    _stub_fill(sess, monkeypatch)
    state = {"n": 0}

    def classify():
        state["n"] += 1
        # round 1：sms,sms；round 1 提交后命中提示：sms；重发取新码后：sms；
        # round 2 提交后（新码生效）：sms → logged_in（复核缺陷1 修复后第 2 个码有生效窗口）
        seq = ["sms", "sms", "sms", "sms", "sms", "logged_in"]
        return seq[min(state["n"], 6) - 1]

    sess._classify_post_login = classify
    texts: list[str] = []
    calls = {"provider": 0}

    def spy_click(self, retry, res):
        texts.append("重新获取" if retry else "获取验证码")

    monkeypatch.setattr(ts.TaxSession, "_click_sms_send", spy_click)

    def provider(e, m):
        calls["provider"] += 1
        if calls["provider"] == 2:
            page.visible_texts = []   # 新码生效：旧「验证码错误」提示随页面推进消失
        return "123456"

    res = sess.ensure_logged_in(code_provider=provider, max_sms_rounds=2)
    assert texts == ["获取验证码", "重新获取"], texts
    assert calls["provider"] == 2
    assert res.ok is True, f"round 2 的码应有生效窗口，实际 reason={res.reason}"
    steps = " | ".join(res.steps)
    assert "sms error prompt: 验证码错误" in steps


def test_submitted_without_prompt_reclicks_login_then_exits(tmp_path, monkeypatch):
    """无提示：重点一次「登录」；页面不动 → 退出，provider 只调 1 次、不重发。

    clicks 计数含账密步那次提交（be717ba 流程里先点过一次「登录」提交账密），
    所以断言总数 = 2（账密 1 + 短信步重点 1）。"""
    page = _SmsFakePage("never")   # 正文无提示词 → inner_text 搜不到 → 提示恒 None
    clicks: list[str] = []
    after_submit = {"v": False}

    class _CountingLoc(_NeutralLoc):
        def click(self, timeout=None, **k):
            if after_submit["v"]:
                clicks.append("login")

    page.locator = lambda *a, **k: _CountingLoc()
    sess = _sess(tmp_path, page)
    _stub_login_steps(sess, monkeypatch)
    _stub_fill(sess, monkeypatch)   # 填码不再点输入框/提交（提交计数单独由 re-click 承担）
    state = {"n": 0}

    def classify():
        state["n"] += 1
        return "sms"   # 永远 sms

    sess._classify_post_login = classify
    calls = {"provider": 0}

    def provider(e, m):
        calls["provider"] += 1
        after_submit["v"] = True
        return "123456"

    res = sess.ensure_logged_in(code_provider=provider, max_sms_rounds=2)
    assert calls["provider"] == 1, "无提示不得重发重取"
    assert len(clicks) == 1, f"提交后只重点一次「登录」，实际 {clicks}"
    assert res.ok is False and "sms submitted but page still at sms step" in res.reason


def test_submitted_then_captcha_then_resms_retries_code(tmp_path, monkeypatch):
    """rev3 边界：round 1 已提交后页面推进到 captcha（点选弹窗重出）再回 sms——
    captcha 入口必须复位 sms_submitted，回 sms 后重发重取新码（provider 2 次），
    否则会进已提交分支永不取码（rev2 复审抓到的边界）。"""
    page = _SmsFakePage("never")
    sess = _sess(tmp_path, page)
    _stub_login_steps(sess, monkeypatch)
    _stub_fill(sess, monkeypatch)
    state = {"n": 0}

    def classify():
        state["n"] += 1
        # ① 初次 sms 取码（取码后 :800 重判仍 sms）→ 填码提交 sms_submitted=True；
        # ② 主循环 classify=captcha 入口 → 复位；③ 回 sms 重发（retry 点「重新获取」）
        # → provider 第 2 次取新码（取码后 :800 重判仍 sms）→ 填码提交；
        # ④ 再 classify=logged_in → ok。共 6 次调用。
        seq = ["sms", "sms", "captcha", "sms", "sms", "logged_in"]
        return seq[min(state["n"], 6) - 1]

    sess._classify_post_login = classify
    texts: list[str] = []
    calls = {"provider": 0}

    def spy_click(self, retry, res):
        texts.append("重新获取" if retry else "获取验证码")

    monkeypatch.setattr(ts.TaxSession, "_click_sms_send", spy_click)

    def provider(e, m):
        calls["provider"] += 1
        return "123456"

    res = sess.ensure_logged_in(code_provider=provider, max_sms_rounds=2)
    assert calls["provider"] == 2, f"回 sms 后必须重新取码，实际 {calls['provider']} 次"
    assert texts == ["获取验证码", "重新获取"], f"回 sms 应按重试轮点「重新获取」，实际 {texts}"
    assert res.ok is True, f"第 2 个码填提交后应走完登录，实际 reason={res.reason}"
    steps = " | ".join(res.steps)
    assert "click captcha shown" in steps, "captcha 分支应留人工提示步骤行"
    assert sum(1 for s in res.steps if s.startswith("sms code filled (round")) == 2, "两次取码都应各自填提交"


# ---- C：temperature 固定 ------------------------------------------------------

def test_vlm_payload_pins_temperature_zero(tmp_path):
    from bot.captcha_eval import VlmExternalEngine
    ihdr = (b"\x89PNG\r\n\x1a\n" + (13).to_bytes(4, "big") + b"IHDR"
            + (300).to_bytes(4, "big") + (180).to_bytes(4, "big") + b"\x08\x02\x00\x00\x00")
    tip = tmp_path / "t.png"; tip.write_bytes(ihdr)
    bg = tmp_path / "b.png"; bg.write_bytes(ihdr)
    captured = {}

    def fake_post(url, headers, payload, timeout):
        captured.update(payload)
        return {"usage": {"total_tokens": 1},
                "choices": [{"message": {"content": '[{"char":"校","x":1,"y":2}]'}}]}

    eng = VlmExternalEngine(key="k", post_fn=fake_post, model="glm-5.4")
    eng.recognize(str(tip), str(bg), ["校"])
    assert captured.get("temperature") == 0, "同图重复调用不稳的头号嫌疑：temperature 未固定"
    assert captured.get("top_p") is not None, "top_p 也应显式固定"
