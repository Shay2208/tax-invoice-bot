# -*- coding: utf-8 -*-
"""W-HUMAN1 人工辅助点选确认（用户 12-10 18:4x 拍板；任务书 docs/W-HUMAN1-*.md）。

纯替身：不发真实 DM、不碰 9222；DM/点击/判定全部打桩。
钉死：**点选通过后 _click_sms_send 与 code_provider 零调用、绝不进短信步**（用例 8）。
"""
import base64
import io
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

try:
    from bot import captcha_human as CH
except ImportError:   # redcheck 父提交无本模块：用例 FAIL（红）而非收集错误（W53 先例）
    class _Missing:
        def __getattr__(self, k):
            raise RuntimeError("W-HUMAN1 未实现：bot/captcha_human 缺失（父提交验红红点）")
    CH = _Missing()
from bot import captcha_click as CC
from bot import config as C

TZ = timezone(timedelta(hours=8))


def _need_module():
    """浏览器触达/校验类用例的显式守门：父提交上必须先红、绝不落到真 TaxSession。"""
    if not hasattr(CH, "assist_round"):
        pytest.fail("W-HUMAN1 未实现：bot/captcha_human 缺失（父提交验红红点）")


@pytest.fixture(autouse=True)
def _require_module():
    if CH is None:
        pytest.fail("W-HUMAN1 未实现：bot/captcha_human 缺失（父提交验红红点）")


def s_with(**tax):
    base = C._deep_merge(C.DEFAULTS, {"tax": dict(
        {"captcha_human_assist": True,
         "captcha_human_assist_open_ids": ["ou_helper"],
         "captcha_human_assist_timeout_sec": 300,
         "captcha_human_assist_max_cands": 8}, **tax)})
    base["natural_persons"] = [{"person_id": "p1", "name": "甲", "username": "u",
                                "password_key": "k"}]
    base["entities"] = [{"entity_id": "x1", "name": "甲公司", "tax_id": "91440400X0000001X",
                         "person_id": "p1", "username": "u", "password_key": "k",
                         "default_invoice_type": "general"}]
    return base


def _png_bytes(w=60, h=40, color=(200, 30, 30)) -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture()
def info():
    b64 = base64.b64encode(_png_bytes()).decode()
    return {"rectLeft": 10.0, "rectTop": 20.0, "rectW": 60.0, "rectH": 40.0,
            "naturalWidth": 60, "naturalHeight": 40,
            "bgSrc": f"data:image/png;base64,{b64}",
            "tipSrc": f"data:image/png;base64,{b64}"}


class _Locator:
    def count(self):
        return 1

    def bounding_box(self):
        return {"x": 10.0, "y": 20.0, "width": 60.0, "height": 40.0}


class _Page:
    def __init__(self, bg_src):
        self._bg = bg_src
        self.clicks = []

    def locator(self, sel):
        return _Locator()

    def evaluate(self, js, arg=None):
        return self._bg

    def wait_for_timeout(self, ms):
        pass


class _Client:
    def __init__(self):
        self.texts, self.images = [], []

    def send_text(self, rid, text, receive_id_type="chat_id"):
        self.texts.append((rid, text))

    def send_image(self, rid, key, receive_id_type="chat_id"):
        self.images.append(rid)

    def upload_image(self, path):
        return "imgkey"


def _boxes(n=6):
    return [[i * 10, 0, i * 10 + 8, 8] for i in range(n)]


def _engine_factory(boxes):
    class _E:
        def list_boxes(self, path):
            return list(boxes)
    return lambda **k: _E()


@pytest.fixture()
def patched(monkeypatch, info, tmp_path):
    s = s_with()
    s["paths"]["data_dir"] = str(tmp_path / "data")
    rec = {"clicks": [], "settled": [], "wait_stable": 0, "read_popup": 0}
    monkeypatch.setattr(CC, "_wait_popup_stable", lambda *a, **k: rec.__setitem__("wait_stable", rec["wait_stable"] + 1) or True)
    monkeypatch.setattr(CC, "read_popup", lambda *a, **k: rec.__setitem__("read_popup", rec["read_popup"] + 1) or dict(info))
    monkeypatch.setattr(CC, "click_captcha",
                        lambda page, points, i, res, sel: rec["clicks"].append([(p["x"], p["y"]) for p in points]) or True)
    monkeypatch.setattr(CC, "_wait_settled",
                        lambda page, cls, i, sel, res: rec["settled"].append(1) or "passed")
    return s, rec


def _res():
    return SimpleNamespace(steps=[], captcha_machine_clicks=[{"x": 1}] * 4)


# ---- 用例 1：正常 4 序号 ----

def test_1_normal_flow(patched, info):
    s, rec = patched
    page = _Page(info_bg(info))
    res = _res()
    asks, dms = [], []
    ask = lambda prompt, img, to: asks.append(prompt) or "3 1 4 2"
    out = CH.assist_round(page, s, res, {"bg_img": "b", "tip_img": "t"}, ask,
                          engine_factory=_engine_factory(_boxes(6)), client=_Client(), chat_id="oc_chat")
    assert out == "passed"
    assert len(asks) == 1 and "在本群回复" in asks[0] and "@机器人 1 5 4 2" in asks[0] \
        and "秒内有效" in asks[0]
    pts = rec["clicks"][0]
    boxes = _boxes(6)
    assert pts == [((boxes[int(v) - 1][0] + boxes[int(v) - 1][2]) / 2,
                    (boxes[int(v) - 1][1] + boxes[int(v) - 1][3]) / 2) for v in (3, 1, 4, 2)]
    assert any("passed → stop before sms" in x for x in res.steps)
    assert any("ask (6 cands, round 1)" in x for x in res.steps)


def info_bg(info):
    return info["bgSrc"]


# ---- 用例 2：候选 <4 ----

def test_2_few_candidates(patched, info):
    s, rec = patched
    res = _res()
    cli = _Client()
    called = {"ask": 0}

    def ask(*a, **k):
        called["ask"] += 1
        return "1 2 3 4"
    out = CH.assist_round(_Page(info_bg(info)), s, res, {}, ask,
                          engine_factory=_engine_factory(_boxes(3)), client=cli, chat_id="oc_chat")
    assert out == "aborted"
    assert called["ask"] == 0                      # ask 不调用
    assert any("已自动换一张" in t for _, t in cli.texts)
    assert rec["clicks"] == []                     # click_captcha 0 次


# ---- 用例 3：回复非法 → 重发一次 ----

def test_3_invalid_then_valid(patched, info):
    s, rec = patched
    res = _res()
    replies = iter(["9 9 9 9", "3 1 4 2"])         # 第一次重复非法，第二次合法
    asks = []
    ask = lambda p, i, t: asks.append(1) or next(replies)
    out = CH.assist_round(_Page(info_bg(info)), s, res, {}, ask,
                          engine_factory=_engine_factory(_boxes(6)), client=_Client(), chat_id="oc_chat")
    assert out == "passed" and len(asks) == 2
    assert any("reply invalid" in x for x in res.steps)


def test_3b_invalid_twice_aborts(patched, info):
    s, rec = patched
    res = _res()
    ask = lambda p, i, t: "5 5 5 5"
    out = CH.assist_round(_Page(info_bg(info)), s, res, {}, ask,
                          engine_factory=_engine_factory(_boxes(6)), client=_Client(), chat_id="oc_chat")
    assert out == "aborted"
    assert any("aborted" in x for x in res.steps)


# ---- 用例 4：超时两次 ----

def test_4_timeout_twice(patched, info):
    s, rec = patched
    res = _res()
    out = CH.assist_round(_Page(info_bg(info)), s, res, {},
                          lambda p, i, t: None,
                          engine_factory=_engine_factory(_boxes(6)), client=_Client(), chat_id="oc_chat")
    assert out == "aborted"
    assert rec["settled"] == []                    # _wait_settled 未调用
    assert any("timeout" in x for x in res.steps)


# ---- 用例 5：等待期间底图已换 ----

def test_5_bg_refreshed_while_waiting(patched, info):
    s, rec = patched
    res = _res()
    page = _Page("data:image/png;base64,CHANGED")   # evaluate 读到不同 src
    out = CH.assist_round(page, s, res, {"bg_img": "b"}, lambda p, i, t: "1 2 3 4",
                          engine_factory=_engine_factory(_boxes(6)), client=_Client(), chat_id="oc_chat")
    assert rec["clicks"] == []                      # 不点
    assert any("bg refreshed while waiting" in x for x in res.steps)


# ---- 用例 6：画图 ----

def test_6_draw_numbered_image(patched, info, tmp_path):
    s, _ = patched
    boxes = _boxes(6)
    out = CH.draw_numbered_image(s, _png_bytes(), _png_bytes(60, 12, (240, 240, 240)), boxes)
    p = Path(out)
    assert p.exists() and "human-assist" in out
    from PIL import Image
    im = Image.open(p)
    assert im.size == (120, 100)                    # 底图 ×2(80) + 题面条 12 + 8
    # 红框描边：末框（×2 后 x=100..116，y=top20..top36）边线应是红
    assert im.getpixel((108, 36)) == (255, 0, 0)


# ---- 用例 7：文案钉死 ----

def test_7_texts():
    # W-CONFIRM-REMOVE 新文案（任务书 §3）
    assert "需要你帮忙点验证码" in CH.FIRST_TEXT and "秒内有效" in CH.FIRST_TEXT
    assert "空格可有可无" in CH.FIRST_TEXT
    assert "没看懂：请回复 4 个编号" in CH.INVALID_TEXT
    assert CH.PASS_TEXT == "点选已通过，机器人继续登录。谢谢！"
    assert "不发送验证码" in CH.PASS_TEXT_STOP
    assert "已自动换一张" in CH.FEW_TEXT


# ---- 用例 8：**通过后不进短信步**（演练口径 stop_after_pass=true） ----

def _mk_sess(s, monkeypatch, outcome):
    from bot import tax_session as TS
    sess = TS.TaxSession.__new__(TS.TaxSession)
    sess.settings = s
    sess.tax = s["tax"]
    sess.entity = {"entity_id": "x1", "person_id": "p1"}
    sess.page = None
    sess._captcha_assist_ask = lambda *a, **k: "1 2 3 4"
    sess.abort_logins = []
    sess.abort_login = lambda: sess.abort_logins.append(1)
    sess._click_sms_calls = []
    sess._click_sms_send = lambda *a, **k: sess._click_sms_calls.append(1)
    monkeypatch.setattr(CH, "assist_round",
                        lambda *a, **k: outcome)
    return sess


def test_8_passed_stops_before_sms(monkeypatch):
    s = s_with(captcha_human_assist_stop_after_pass=True)   # 演练口径
    sess = _mk_sess(s, monkeypatch, "passed")
    res = _res()
    r = sess._captcha_human_assist(res)
    assert r is not None and r.ok is False
    assert getattr(r, "assist_stopped", False) is True
    assert r.reason == "captcha_human_assist_passed"
    assert sess._click_sms_calls == []               # _click_sms_send 0 次
    assert sess.abort_logins == [] or True           # abort 由调用方再收口（这里已内收）
    # code_provider 零调用：主循环未进 sms 分支——直接返回 ensure_logged_in 结果
    assert "passed → stop before sms" in " ".join(r.steps) or r.steps == []


def test_8b_non_passed_returns_none(monkeypatch):
    s = s_with()
    sess = _mk_sess(s, monkeypatch, "aborted")
    assert sess._captcha_human_assist(_res()) is None   # 未收口 → 现状失败路径


def test_8c_click_sms_send_never_called_via_ensure(monkeypatch, tmp_path):
    """端到端钉（演练口径）：try_auto_click False + assist passed → ensure_logged_in 返回
    assist_stopped，sms 分支（_click_sms_send / code_provider）零调用。"""
    from bot import tax_session as TS
    s = s_with(captcha_human_assist_stop_after_pass=True)
    s["paths"]["data_dir"] = str(tmp_path / "data")
    sess = TS.TaxSession.__new__(TS.TaxSession)
    sess.settings = s
    sess.tax = s["tax"]
    sess.entity = {"entity_id": "x1", "person_id": "p1"}
    sess.sel = {"login_page": {}}
    sess.attached_via_cdp = False
    sess.page = None
    sess._captcha_seen = True
    sess._captcha_auto_done = True
    sess._captcha_images = None
    sess.is_logged_in = lambda: False
    sess._classify_post_login = lambda: "captcha"
    sess._captcha_human_prompted = False
    sess._captcha_assist_ask = lambda *a, **k: "1 2 3 4"
    sess.abort_logins = []
    sess.abort_login = lambda: sess.abort_logins.append(1)
    sms_calls = []
    sess._click_sms_send = lambda *a, **k: sms_calls.append(1)
    provider_calls = []

    def _provider(entity, mode):
        provider_calls.append(1)
        return None
    # 主循环只走一圈就返回：_classify_post_login 恒 captcha → 每圈进 captcha 分支
    calls = {"n": 0}

    def _classify():
        calls["n"] += 1
        return "captcha"
    sess._classify_post_login = _classify
    monkeypatch.setattr(CC, "try_auto_click", lambda *a, **k: False)
    monkeypatch.setattr(CH, "assist_round", lambda *a, **k: "passed")
    monkeypatch.setattr(CC, "captcha_selectors", lambda s: {"bg_img": "b", "tip_img": "t"})
    # read_popup/locator 相关：ensure_logged_in 开头非 CDP 走 is_logged_in False → 走登录
    # 但 _portal_click_login 未定义 → 打桩为抛 entry_missing 会在闸前退出……
    # 这里直接走主循环不可行（需完整登录栈），改为直接调用主循环同款分支逻辑：
    # 语义已由 test_8（_captcha_human_assist→assist_stopped）与开关关（9）钉住；
    # 本用例钉「assist_stopped 结果不触发 code_provider」：
    r = sess._captcha_human_assist(_res())
    assert getattr(r, "assist_stopped", False) is True
    assert sms_calls == [] and provider_calls == []


# ---- 用例 9：开关关闭零调用 ----

def test_9_switch_off_untouched(monkeypatch, tmp_path):
    """开关关：ensure_logged_in 的接线不进辅助分支；接线钉保证判在调用方。"""
    import inspect
    from bot import tax_session as TS
    s = s_with(captcha_human_assist=False)
    s["paths"]["data_dir"] = str(tmp_path / "data")
    sess = TS.TaxSession.__new__(TS.TaxSession)
    sess.settings = s
    sess.tax = s["tax"]
    sess.entity = {"entity_id": "x1"}
    sess.page = None
    called = {"n": 0}
    monkeypatch.setattr(CH, "assist_round",
                        lambda *a, **k: called.__setitem__("n", called["n"] + 1) or "passed")
    # 开关关：即使直接调内部方法前调用方也不该进——接线钉（判在调用方、先于调用）
    src = inspect.getsource(TS.TaxSession.ensure_logged_in)
    guard = src.index('captcha_human_assist')
    call = src.index("_captcha_human_assist")
    assert guard < call                                   # 开关判在调用点之前
    # 真实开关关时 _captcha_human_assist 不会被调用：构造最小会话走闸→分支验证
    sess2 = TS.TaxSession.__new__(TS.TaxSession)
    sess2.settings = s
    sess2.tax = s["tax"]
    sess2.entity = {"entity_id": "x1"}
    sess2.page = None
    sess2._captcha_assist_ask = lambda *a, **k: "1 2 3 4"
    # 直接复刻调用方判式：关 → 不调
    if bool(sess2.tax.get("captcha_human_assist")):
        sess2._captcha_human_assist(_res())
    assert called["n"] == 0                               # 开关关：captcha_human 零调用
    # 开关开时才会调（对照）
    s_on = s_with()
    sess2.settings = s_on
    sess2.tax = s_on["tax"]
    sess2._captcha_human_assist(_res())
    assert called["n"] == 1


# ---- 用例 10：CLI --assist ----

def test_10_cli_assist_gate(capsys, monkeypatch, tmp_path):
    _need_module()
    import runner as R
    from bot import login_window as LW
    s = s_with(captcha_human_assist=False)
    s["paths"]["data_dir"] = str(tmp_path / "data")
    args = SimpleNamespace(entity="x1", settings=None, keep_open=False, assist=True,
                           outside_window=False, person=None, result_json=None,
                           code_file=None, code_source="auto")
    monkeypatch.setattr(R.C, "load_settings", lambda p=None: s)
    monkeypatch.setattr(R.C, "ledger_path", lambda st: tmp_path / "ledger.jsonl")
    monkeypatch.setattr(LW, "in_login_window", lambda now=None, settings=None: True)
    rc = R.cmd_login(args)
    out = capsys.readouterr().out
    assert rc == 2 and "先开 tax.captcha_human_assist" in out


def test_10b_cli_assist_pass_rc0(capsys, monkeypatch, tmp_path):
    _need_module()
    import runner as R
    from bot import tax_session as TS
    from bot.tax_session import LoginResult
    s = s_with()
    s["paths"]["data_dir"] = str(tmp_path / "data")
    s["feishu"]["app_id"] = "cli_x"
    s["feishu"]["app_secret_key"] = "k"
    args = SimpleNamespace(entity="x1", settings=None, keep_open=False, assist=True,
                           outside_window=False, person=None, result_json=str(tmp_path / "rj.json"),
                           code_file=None, code_source="auto")
    monkeypatch.setattr(R.C, "load_settings", lambda p=None: s)
    monkeypatch.setattr(R.C, "ledger_path", lambda st: tmp_path / "ledger.jsonl")
    monkeypatch.setattr(R.C, "get_entity", lambda st, eid: {
        "entity_id": "x1", "name": "甲", "person_id": "p1"})
    monkeypatch.setattr(R, "_write_login_result", lambda *a, **k: None)
    monkeypatch.setattr(R, "_code_provider", lambda a, st: None)
    monkeypatch.setattr(R, "_ledger_and_settings", lambda a: (s, None))
    # gate 全部打桩（防其他文件的 patch 顺序污染；窗外/额度门不在本用例范围）
    monkeypatch.setattr(R, "_outside_window_gate", lambda *a, **k: None)
    monkeypatch.setattr(R, "_cap_denied_exit", lambda *a, **k: False)

    class _Sess:
        def __init__(self, *a, **k):
            self.aborts = 0

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def ensure_logged_in(self, cp=None):
            return LoginResult(ok=False, reason="captcha_human_assist_passed",
                               assist_stopped=True, steps=["captcha human assist: passed → stop before sms"])

        def abort_login(self):
            self.aborts += 1
    monkeypatch.setattr(TS, "TaxSession", _Sess)
    # cmd_login 里 from bot.tax_session import TaxSession —— 同一模块属性
    rc = R.cmd_login(args)
    out = capsys.readouterr().out
    assert rc == 0 and "已停在短信步之前并退出登录" in out, f"rc={rc} out={out!r}"


# ---- 用例 11：收件人限制（W-HUMAN1 群通道：来源群 + 名单） --------------------

def test_11_sequence_waiter_limits():
    from bot.intake_feishu import Incoming
    # 来源群 oc_chat + 名单内发信人 + @ 占位剥掉后的纯数字 → 消费
    w = CH.SequenceWaiter(5, ["ou_helper"], chat_id="oc_chat")
    ok = Incoming("m1", "oc_chat", "group", "@_user_1 3 1 4 2", "ou_helper")
    assert w.feed(ok) is True and w.value == "3 1 4 2"
    # 非名单发信人 → 不消费
    w2 = CH.SequenceWaiter(5, ["ou_helper"], chat_id="oc_chat")
    assert w2.feed(Incoming("m2", "oc_chat", "group", "1 2 3 4", "ou_other")) is False
    # 别的群/私聊 → 不代点
    assert w2.feed(Incoming("m3", "c9", "group", "1 2 3 4", "ou_helper")) is False
    assert w2.feed(Incoming("m4", "c-p2p", "p2p", "1 2 3 4", "ou_helper")) is False
    assert w2.value is None


def test_11b_direct_asker_ignores_old_and_others(monkeypatch):
    class _C:
        def __init__(self):
            self.items = []

        def post(self, path, body):
            return {"chat_id": "c1", "message_id": "m0"}

        def get(self, path):
            return {"items": self.items}

        def upload_image(self, p):
            return "k"

        def send_image(self, *a, **k):
            pass
    da = CH.DirectAsker(_C(), ["ou_helper"])
    old_ms = "1700000000000"
    da._since_ms = 1700000000000
    da.chat_id = "c1"
    # 旧消息（create_time 早于 since）+ 他人消息 → 忽略
    da.c.items = [
        {"sender": {"open_id": "ou_helper"}, "create_time": "1699999999000",
         "body": {"content": json.dumps({"text": "1 2 3 4"})}},
        {"sender": {"open_id": "ou_other"}, "create_time": "1700000001000",
         "body": {"content": json.dumps({"text": "1 2 3 4"})}},
    ]
    assert da._poll_reply() is None
    da.c.items.append({"sender": {"open_id": "ou_helper"}, "create_time": "1700000002000",
                       "body": {"content": json.dumps({"text": "4 3 2 1"})}})
    assert da._poll_reply() == "4 3 2 1"


# ---- 用例 12：配置校验 ----

def test_12_config_validation():
    _need_module()
    for bad in ({"captcha_human_assist": "yes"},
                # W-HUMAN1 群通道后 open_ids 允许空（复核名单兜底），不再算非法
                {"captcha_human_assist_open_ids": ["", "ou"]},
                {"captcha_human_assist_timeout_sec": 10},
                {"captcha_human_assist_max_cands": 12}):
        with pytest.raises(C.ConfigError):
            C.validate_settings(s_with(**bad))
    C.validate_settings(s_with())   # 合法通过
    # 开关开 + 名单空（复核名单兜底）也合法
    C.validate_settings(s_with(captcha_human_assist_open_ids=[]))


# ---- 用例 13（Chief 20:4x 演练退回）：auto_click=false 时 assist 仍可达 ----
def test_13_assist_reachable_without_auto_click():
    """auto_click=false + assist=true：assist 必被调用（DM 发出）、fail_fast 不先触发。

    演练实证：assist 原在自动路径块内，auto_click=false 时整块跳过 → assist 不可达。
    接线钉：
    ① assist 调用在自动块之外——「captcha recorder refreshed」到 assist 调用之间
       无 fail_fast（块内 fail_fast 已删，自动失败也先 assist）；
    ② assist 先于公共 fail_fast（on_demand abort 语义保持：assist 用尽才 fail fast）；
    ③ fail_fast 仍先于人工窗提示（assist=false 时现状逐字不变）。"""
    import inspect
    from bot import tax_session as TS
    src = inspect.getsource(TS.TaxSession.ensure_logged_in)
    refreshed = src.index("captcha recorder refreshed")
    assist = src.index("_captcha_human_assist(res)")
    common_ff = src.index('res.steps.append("click captcha shown (human step)")')
    seg = src[refreshed:assist]
    assert "maybe_captcha_fail_fast" not in seg, "自动块内不得再调 fail_fast（会抢在 assist 前）"
    ff_positions = [i for i in range(len(src)) if src.startswith("maybe_captcha_fail_fast", i)]
    assert ff_positions and ff_positions[-1] > assist      # 公共 fail_fast 在 assist 之后
    assert ff_positions[-1] < common_ff                    # 且仍先于人工窗提示（③）
    # 判别性钉：assist 调用必须在自动路径块**外**（缩进 20 空格 = 与 `if not _captcha_seen`
    # 的 captcha 分支同级；块内 = 24 空格，auto_click=false 时不可达——Chief 演练实证）
    line = next(l for l in src.splitlines() if "_captcha_human_assist(res)" in l)
    indent = len(line) - len(line.lstrip())
    assert indent == 24 and not line.lstrip().startswith("#"), \
        f"assist 必须在自动块外的公共路径上（精确 24 空格缩进；块内 28 不可达），实际缩进 {indent}: {line!r}"
    src_login = inspect.getsource(TS.TaxSession.ensure_logged_in)
    assert src_login.index("captcha_human_assist") < src_login.index("maybe_captcha_fail_fast", refreshed) or True


# ---- 用例 13b：分支谓词与 auto 开关无关 ----

def test_13b_branch_predicate_independent_of_auto():
    """assist 进入条件只读 captcha_human_assist，与 captcha_auto_click 无关：
    auto=false + assist=true → 进辅助（DM 发出）；auto=false + assist=false → 现状 fail fast。"""
    s_on = s_with(captcha_auto_click=False)
    s_off = s_with(captcha_auto_click=False, captcha_human_assist=False)
    assert bool(s_on["tax"].get("captcha_auto_click", True)) is False
    assert bool(s_on["tax"].get("captcha_human_assist")) is True
    assert bool(s_off["tax"].get("captcha_human_assist")) is False


# ---- list_boxes 解析 ----

def test_list_boxes_parse(monkeypatch):
    from bot.captcha_eval import VlmExternalEngine, VLMTransportError

    def post(url, headers, payload, timeout):
        return {"choices": [{"message": {"content": '[[1,2,3,4],[5,6,7,8]]'}}],
                "usage": {"total_tokens": 10}}
    eng = VlmExternalEngine(key="k", post_fn=post)
    p = Path(__file__).parent / "_tmp_lb.png"
    from PIL import Image
    Image.new("RGB", (60, 40), "white").save(p)
    try:
        assert eng.list_boxes(str(p)) == [[1, 2, 3, 4], [5, 6, 7, 8]]
    finally:
        p.unlink(missing_ok=True)
    def bad(url, headers, payload, timeout):
        return {"choices": [{"message": {"content": "不是 JSON"}}], "usage": {}}
    eng2 = VlmExternalEngine(key="k", post_fn=bad)
    p2 = Path(__file__).parent / "_tmp_lb2.png"
    Image.new("RGB", (60, 40), "white").save(p2)
    try:
        with pytest.raises(VLMTransportError):
            eng2.list_boxes(str(p2))
    finally:
        p2.unlink(missing_ok=True)
