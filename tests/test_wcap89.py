# -*- coding: utf-8 -*-
"""W-CAP8/W-CAP9 用例（架构师验收口径）。纯替身：不联网、不碰 9222、不留真 DOM。"""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from bot import config as C
from bot.intake_feishu import ApproveWaiter, Incoming, Intake
from bot.ledger import Ledger

ENTITY = {"entity_id": "x1", "name": "示例物流有限公司", "aliases": ["示例物流"],
          "tax_id": "91440400MADEMO0001", "username": "u", "password_key": "k", "is_default": True,
          "items": ["运输服务"], "freight_items": ["运输服务"]}
SETTINGS = C._deep_merge(C.DEFAULTS, {
    "entities": [ENTITY],
    "feishu": {"allowed_users": ["ou_fin"], "approvers": ["ou_fin"]},
    "bitable": {"enabled": False},
})


class FakeClient:
    def __init__(self):
        self.sent = []

    def send_text(self, rid, text, receive_id_type="chat_id"):
        self.sent.append(("send", rid, text))

    def reply_text(self, mid, text, *a, **k):
        self.sent.append(("reply", mid, text))

    def send_image(self, *a, **k):
        self.sent.append(("image", a, k))

    def bitable_upsert(self, *a, **k):
        raise AssertionError("bitable disabled")


def _intake(tmp_path):
    led = Ledger(tmp_path / "ledger.jsonl")
    intake = Intake(SETTINGS, led, FakeClient(), seen=None)
    return intake, led


def _grp(text, mid="m1", sender="ou_fin"):
    return Incoming(mid, "oc_chat", "group", text, sender,
                    [("@_user_1", "ou_bot", "税务开票机器人")])


# ---- W-CAP8 ①：复核词匹配（剥 @ 机器人名 / 占位，大小写与空白） ----------------
@pytest.mark.parametrize("text", ["@_user_1 Y", "@自动开票机器人 Y", "Y", " y "])
def test_1_approve_keywords_hit(tmp_path, text):
    intake, led = _intake(tmp_path)
    w = ApproveWaiter("oc_chat", "Y", timeout_sec=60, allowed_open_ids=["ou_fin"])
    intake.waiters.append(w)
    replies = intake.handle(_grp(text))
    assert w.value == "yes" and w.approved_by == "ou_fin"
    assert any("已收到" in r.text for r in replies)          # 走了成功分支


def test_1b_reject_words(tmp_path):
    intake, _ = _intake(tmp_path)
    for word in ("N", "否"):
        w = ApproveWaiter("oc_chat", "Y", timeout_sec=60, allowed_open_ids=["ou_fin"])
        intake.waiters.append(w)
        intake.handle(_grp(word, mid=f"m-{word}"))
        assert w.value == "no"


def test_1c_untrusted_sender_not_matched(tmp_path):
    intake, _ = _intake(tmp_path)
    w = ApproveWaiter("oc_chat", "Y", timeout_sec=60, allowed_open_ids=["ou_fin"])
    intake.waiters.append(w)
    intake.handle(_grp("Y", sender="ou_stranger"))
    assert w.value != "yes" and w in intake.waiters          # 不命中、不移除


def test_1d_wait_period_other_text_hints(tmp_path):
    """等待 Y/N 期间同群无 @ 闲聊 → 回「正在等 Y/N」，等待器保留（有 @ 的命令/申请不受影响，见 r1）。"""
    intake, _ = _intake(tmp_path)
    w = ApproveWaiter("oc_chat", "Y", timeout_sec=60, allowed_open_ids=["ou_fin"])
    intake.waiters.append(w)
    replies = intake.handle(Incoming("m1", "oc_chat", "group", "顺便问下进度", "ou_fin", []))
    assert w in intake.waiters                                # 不被移除
    assert any("正在等财务复核" in r.text for r in replies)


# ---- W-CAP8 ②：登记卡片主群可见 ---------------------------------------------
def test_2_register_card_main_group_visible(tmp_path):
    intake, led = _intake(tmp_path)
    req = ("@_user_1 开票\n购买方：示例商贸有限公司\n税号：91110000MA01ABCD1X\n"
           "明细：运输服务|1|10000|9%\n运输工具种类：公路运输\n车牌：粤C12345\n起运地：珠海\n到达地：深圳\n货物名称：日用品")
    replies = intake.handle(_grp(req))
    assert replies[0].in_thread is False and replies[0].reply_to == "m1"


# ---- W-CAP8 ④：parsed 5 分钟提醒恰好一次 ------------------------------------
def test_4_remind_parsed_once(tmp_path):
    """W-CONFIRM-REMOVE：建单即 confirmed，parsed 超时提醒整体关闭（恒 0、零发送）。"""
    from bot.listener import InvoiceBot
    led = Ledger(tmp_path / "ledger.jsonl")
    rec = led.create({"request_id": "INV-20261204-0001", "status": "parsed",
                      "created_at": datetime.now(timezone(timedelta(hours=8))).isoformat(),
                      "chat_id": "oc_chat"})
    bot = InvoiceBot.__new__(InvoiceBot)
    bot.s = SETTINGS
    bot.ledger = led
    client = FakeClient()
    bot._send = None
    sent = []
    bot._safe_send = lambda rid, text, image=None, file=None: sent.append((rid, text))
    old = datetime.now(timezone(timedelta(hours=8))) - timedelta(seconds=301)
    led.update("INV-20261204-0001", created_at=old.isoformat())
    n1 = bot._remind_unconfirmed_parsed()
    assert n1 == 0 and sent == []                            # 提醒关闭
    n2 = bot._remind_unconfirmed_parsed()
    assert n2 == 0 and len(sent) == 0


# ---- W-CAP8 ③：resolve 接受硬闸停驻的 cancelled ------------------------------
def test_3_resolve_accepts_paused_before_issue(tmp_path, monkeypatch):
    import runner as R
    led = Ledger(tmp_path / "ledger.jsonl")
    led.create({"request_id": "INV-20261204-0001", "status": "parsed"})
    led.transition("INV-20261204-0001", "cancelled",
                   note="人工复核已通过；已停在「发票开具」前", paused_before_issue=True)
    monkeypatch.setattr(R, "_ledger_and_settings", lambda a: (SETTINGS, led))
    rc = R.cmd_resolve(NS(request_id="INV-20261204-0001", issued="26442000000000001234",
                          cancelled=False, failed=False, note=None, settings=None))
    assert rc == 0
    assert led.get("INV-20261204-0001")["status"] == "issued"


# ---- W-CAP7 ⑦：login_role 配置校验 + role_select 分类/选点 -------------------
def test_7_invalid_login_role_rejected():
    s = C._deep_merge(C.DEFAULTS, {"entities": [ENTITY], "feishu": {"confirm_keyword": "确认", "approve_keyword": "Y"}})
    s["tax"]["login_role"] = "管理员"
    with pytest.raises(C.ConfigError, match="login_role"):
        C.validate_settings(s)


class _Loc:
    def __init__(self, rec):
        self.rec = rec

    def filter(self, has_text=""):
        self.rec["filters"].append(has_text)
        return self

    def locator(self, sel):
        role = "option" if "el-radio" in sel else "other"
        return _Loc({"visible": self.rec["visible"], "filters": self.rec["filters"],
                     "clicks": self.rec["clicks"], "role": role})

    @property
    def first(self):
        return self

    def is_visible(self):
        return self.rec["visible"]

    def count(self):
        return self.rec.get("cnt", 1)

    def click(self, timeout=None):
        self.rec["clicks"].append(self.rec["role"])


class _Page:
    """最小替身：_vis/_classify_post_login/_select_role 需要的 locator 链。"""
    def __init__(self, visible=True):
        self.rec = {"visible": visible, "filters": [], "clicks": []}

    def locator(self, sel):
        role = "option" if "el-radio" in sel else "other"
        return _Loc({"visible": self.rec["visible"], "filters": self.rec["filters"],
                     "clicks": self.rec["clicks"], "role": role})


def _fake_sess(page):
    from bot.tax_session import TaxSession
    sess = TaxSession.__new__(TaxSession)
    sess.page = page
    sess.settings = SETTINGS
    sess.sel = {"login_page": {
        "role_select": {"dialog": "div.el-dialog__wrapper",
                        "title": {"text": "身份类型选择"},
                        "option": {"selector": "label.el-radio"},
                        "confirm": {"selector": ".el-dialog__footer button", "text": "确认"}},
        "sms_code": {"selector": "input.code"},
        "error_toast": {"selector": ".err"},
        "click_captcha": {}}}
    return sess


def test_7_classify_role_select_before_sms(monkeypatch):
    """弹窗在（短信框也在 DOM）→ 必须判 role_select 而不是 sms。"""
    from bot import tax_session as TS
    page = _Page(visible=True)
    sess = _fake_sess(page)
    # logged_in / toast / captcha 都判否
    monkeypatch.setattr(TS.TaxSession, "is_logged_in", lambda self: False)
    assert sess._classify_post_login() == "role_select"
    assert page.rec["clicks"] == []


def test_7_select_role_clicks_and_steps(monkeypatch):
    from bot import tax_session as TS
    monkeypatch.setattr(TS.TaxSession, "_dump_once", lambda self, *a, **k: None)
    page = _Page(visible=True)
    res = NS(steps=[])
    err = _fake_sess(page)._select_role(_fake_sess(page).sel["login_page"], res)
    assert err is None
    assert page.rec["clicks"] == ["option", "other"]          # 先选项后确认，共 2 次点击
    assert res.steps == ["role selected (开票员) confirmed"]


def test_7_select_role_failure_returns_type(monkeypatch):
    from bot import tax_session as TS
    monkeypatch.setattr(TS.TaxSession, "_dump_once", lambda self, *a, **k: None)

    class Boom(_Page):
        def click(self, timeout=None):
            raise TimeoutError("t")

        def locator(self, sel):
            return self

        def filter(self, has_text=""):
            return self

        @property
        def first(self):
            return self

    sess = _fake_sess(Boom(visible=True))
    err = sess._select_role(sess.sel["login_page"], NS(steps=[]))
    assert err == "TimeoutError"                              # 只报类型，不盲点


# ---- W-CAP9：提交结果整页成功识别 -------------------------------------------
def _blue():
    return {"submit_button": {"role_name": "x"}, "success_dialog": {
        "text_markers": ["发票号码"], "invoice_no_regex": r"发票号码[：:]\s*(\d{20})",
        "fallback_invoice_no_regex": r"\b(\d{20})\b"},
        "success_page": {"invoice_no_regex": r"数电发票号码\s*[：:]\s*(\d{20})"},
        "submit_timeout_ms": 30}


class _FakeSess:
    def __init__(self, page):
        self.page = page
        self.delay = lambda *a, **k: None
        self.screenshot = lambda *a, **k: "shot.png"
        self._human = lambda *a, **k: None


def test_9_page_success(tmp_path, monkeypatch):
    """① 整页成功 → issued 路径的返回：票号对、layout=page。（标题先到号后到 / 基线语义见 r2 组）"""
    from bot import tax_blue as tb
    monkeypatch.setattr(tb, "_dump_once", lambda *a, **k: None)
    page = _SeqPage(["开票成功", "开票成功\n发票简要信息 价税合计\n数电发票号码 ： 26442000000000001234"])
    out = tb.submit_blue_invoice(_FakeSess(page), _blue9(), SETTINGS, {})
    assert out["invoice_no"] == "26442000000000001234" and out["layout"] == "page"


# ①b（有标题无号 → 轮询到截止再 Uncertain）与基线语义已由 r2 三条覆盖，旧用例删除


def test_9_timeout_uncertain(tmp_path, monkeypatch):
    """④ 30s 无结果 → SubmitUncertain，且 _dump_once 留档 1 次。"""
    from bot import tax_blue as tb
    dumps = []
    monkeypatch.setattr(tb, "_dump_once", lambda *a, **k: dumps.append(a))

    class P:
        def __init__(self, body):
            self.body = body

        def inner_text(self, sel):
            return self.body

        def get_by_role(self, *a, **k):
            return _Loc({"visible": True, "filters": [], "clicks": [], "role": "submit"})

        def locator(self, sel):
            return _Loc({"visible": False, "filters": [], "clicks": [], "role": "x", "cnt": 0})

    page = P("填票中…")
    with pytest.raises(tb.SubmitUncertain, match="未见"):
        tb.submit_blue_invoice(_FakeSess(page), _blue(), SETTINGS, {})
    assert len(dumps) == 1


def test_9_regex_spacing_variants():
    """⑥ 冒号前有空格 / 无空格 / 无号。"""
    from bot import tax_blue as tb
    rx = r"数电发票号码\s*[：:]\s*(\d{20})"
    assert re.search(rx, "数电发票号码 ： 26442000000000001234").group(1) == "26442000000000001234"
    assert re.search(rx, "数电发票号码:26442000000000001234").group(1) == "26442000000000001234"
    assert not re.search(rx, "开票成功（无号）")


import re  # noqa: E402  （上面的 regex 用例用到）
import bot.tax_session as _ts_mod  # noqa: E402


def TS_mod():
    return _ts_mod


# ================= 复审必修 1：等待期提示不拦命令/申请 =========================
def test_r1_cancel_command_during_wait(tmp_path):
    """等 Y 期间「@取消 003」→ 走取消分支，等待器保留。"""
    intake, led = _intake(tmp_path)
    led.create({"request_id": "INV-20261204-0003", "status": "parsed", "chat_id": "oc_chat"})
    w = ApproveWaiter("oc_chat", "Y", timeout_sec=60, allowed_open_ids=["ou_fin"])
    intake.waiters.append(w)
    replies = intake.handle(_grp("@_user_1 取消 003"))
    assert led.get("INV-20261204-0003")["status"] == "cancelled"   # 走了取消分支
    assert w in intake.waiters                                      # 未被移除
    assert any("已取消" in r.text for r in replies)


def test_r1_new_application_during_wait(tmp_path):
    """等 Y 期间发完整新申请 → 正常入库 + 登记卡片，不被提示拦下。"""
    intake, led = _intake(tmp_path)
    w = ApproveWaiter("oc_chat", "Y", timeout_sec=60, allowed_open_ids=["ou_fin"])
    intake.waiters.append(w)
    req = ("@_user_1 开票\n购买方：示例商贸有限公司\n税号：91110000MA01ABCD1X\n"
           "明细：运输服务|1|10000|9%\n运输工具种类：公路运输\n车牌：粤C12345\n起运地：珠海\n到达地：深圳\n货物名称：日用品")
    replies = intake.handle(_grp(req, mid="m2"))
    assert len(led.list()) == 1 and replies[0].in_thread is False   # 新单 + 登记卡片
    assert w in intake.waiters


# ================= 复审必修 2：整页成功轮询与基线 ==============================
def _blue9(markers=("发票简要信息", "价税合计")):
    b = _blue()
    b["success_page"] = {"invoice_no_regex": r"数电发票号码\s*[：:]\s*(\d{20})",
                         "title": "开票成功", "markers": list(markers)}
    return b


class _SeqPage:
    """inner_text 按脚本出值（耗尽后停在最后一条）；get_by_role/locator 给最小替身。"""
    def __init__(self, bodies):
        self.bodies = list(bodies)

    def inner_text(self, sel):
        if len(self.bodies) > 1:
            return self.bodies.pop(0)
        return self.bodies[0]

    def get_by_role(self, *a, **k):
        return _Loc({"visible": True, "filters": [], "clicks": [], "role": "submit"})

    def locator(self, sel):
        return _Loc({"visible": False, "filters": [], "clicks": [], "role": "x", "cnt": 0})


def test_r2_title_first_number_second_poll(tmp_path, monkeypatch):
    """标题先到、号第 2 拍到 → 继续轮询并返回票号（不首拍放弃）。"""
    from bot import tax_blue as tb
    monkeypatch.setattr(tb, "_dump_once", lambda *a, **k: None)
    page = _SeqPage(["开票成功", "开票成功\n发票简要信息 价税合计\n数电发票号码 : 26442000000000001234"])
    out = tb.submit_blue_invoice(_FakeSess(page), _blue9(), SETTINGS, {})
    assert out["invoice_no"] == "26442000000000001234" and out["layout"] == "page"


def test_r2_baseline_title_without_markers_not_success(tmp_path, monkeypatch):
    """基线已含标题（上一单成功页未关）且 markers 不齐 → 不判成功，超时放弃。"""
    from bot import tax_blue as tb
    monkeypatch.setattr(tb, "_dump_once", lambda *a, **k: None)
    page = _SeqPage(["开票成功", "开票成功（这是上一单的页面残留，无 markers）"])
    with pytest.raises(tb.SubmitUncertain, match="未见"):
        tb.submit_blue_invoice(_FakeSess(page), _blue9(), SETTINGS, {})


def test_r2_baseline_title_with_markers_and_number(tmp_path, monkeypatch):
    """基线含标题但 markers 齐 + 号 → 照常判成功。"""
    from bot import tax_blue as tb
    monkeypatch.setattr(tb, "_dump_once", lambda *a, **k: None)
    page = _SeqPage(["开票成功", "开票成功\n发票简要信息 价税合计 数电发票号码 ： 26442000000000001234"])
    out = tb.submit_blue_invoice(_FakeSess(page), _blue9(), SETTINGS, {})
    assert out["invoice_no"] == "26442000000000001234"


def test_r9_dialog_zero_call_asserted(tmp_path, monkeypatch):
    """⑤ 弹窗零调用改为真 spy 断言。"""
    from bot import tax_blue as tb
    monkeypatch.setattr(tb, "_dump_once", lambda *a, **k: None)
    calls = []
    monkeypatch.setattr(tb, "_visible_dialog_with_text",
                        lambda *a, **k: calls.append(1))
    page = _SeqPage(["开票成功\n发票简要信息 价税合计 数电发票号码 : 26442000000000001234"])
    out = tb.submit_blue_invoice(_FakeSess(page), _blue9(), SETTINGS, {})
    assert out["layout"] == "page" and calls == []                # 弹窗分支零调用


# ================= 复审建议 5：提醒年龄上限 ====================================
def test_r5_remind_max_age(tmp_path):
    from bot.listener import InvoiceBot
    led = Ledger(tmp_path / "ledger.jsonl")
    old = datetime.now(timezone(timedelta(hours=8))) - timedelta(hours=25)
    led.create({"request_id": "INV-20261204-0009", "status": "parsed",
                "created_at": old.isoformat(), "chat_id": "oc_chat"})
    bot = InvoiceBot.__new__(InvoiceBot)
    bot.s = SETTINGS
    bot.ledger = led
    sent = []
    bot._safe_send = lambda rid, text, image=None, file=None: sent.append((rid, text))
    assert bot._remind_unconfirmed_parsed() == 0 and sent == []   # 超龄不提醒


# ================= 复审建议 3：deliver 三条 ===================================
class _FakeTS:
    calls = {"clicks": 0}

    def __init__(self, s, ent):
        good = NS(inner_text=lambda sel: "开票成功 发票下载PDF")
        bad = NS(inner_text=lambda sel: "表单页")
        self.ctx = NS(pages=[bad, good])
        self.page = bad
        self.entered = True

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _deliver_env(tmp_path, monkeypatch, status="issued"):
    import bot.config as C
    import bot.tax_blue as tb
    import bot.tax_session as TS
    import bot.feishu_client as FC
    import runner as R
    led = Ledger(tmp_path / "ledger.jsonl")
    led.create({"request_id": "INV-20261204-0002", "status": "parsed",
                "entity_id": "x1", "chat_id": "oc_chat"})
    led.transition("INV-20261204-0002", status, invoice_no="26442000000000001234")
    monkeypatch.setattr(R, "_ledger_and_settings", lambda a: (SETTINGS, led))
    monkeypatch.setattr(C, "load_selectors", lambda s, name: {})
    monkeypatch.setattr(TS, "TaxSession", _FakeTS)
    monkeypatch.setattr(tb, "_dump_once", lambda *a, **k: None)
    sent = {"n": 0}

    class FakeFC:
        def __init__(self, s):
            pass

        def send_text(self, rid, text, receive_id_type="chat_id"):
            sent["n"] += 1
            return "id"

        def upload_file(self, path, file_type="pdf"):
            return "key"

        def send_file(self, rid, key, receive_id_type="chat_id"):
            sent["n"] += 1
            return "id2"

    monkeypatch.setattr(FC, "FeishuClient", FakeFC)
    return R, led, sent, tb


def test_r3_deliver_non_issued_rejected(tmp_path, monkeypatch):
    R, led, sent, tb = _deliver_env(tmp_path, monkeypatch, status="filled")
    rc = R.cmd_deliver(NS(request_id="INV-20261204-0002", settings=None))
    assert rc == 2


def test_r3_deliver_no_download_link_rc3_zero_clicks(tmp_path, monkeypatch):
    R, led, sent, tb = _deliver_env(tmp_path, monkeypatch)

    class EmptyTS:
        def __init__(self, s, ent):
            empty = NS(inner_text=lambda sel: "表单页")
            self.ctx = NS(pages=[empty])
            self.page = empty

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(TS_mod(), "TaxSession", EmptyTS)
    clicks = []
    monkeypatch.setattr(tb, "download_invoice_files", lambda *a, **k: clicks.append(1) or {})
    rc = R.cmd_deliver(NS(request_id="INV-20261204-0002", settings=None))
    assert rc == 3 and clicks == [] and led.get("INV-20261204-0002")["status"] == "issued"


def test_r3_deliver_success_sends_once_and_delivered(tmp_path, monkeypatch):
    R, led, sent, tb = _deliver_env(tmp_path, monkeypatch)
    downloads = []
    monkeypatch.setattr(tb, "download_invoice_files",
                        lambda sess, blue, s, inv: downloads.append(inv) or {"pdf": "data/issued/x.pdf"})
    rc = R.cmd_deliver(NS(request_id="INV-20261204-0002", settings=None))
    assert rc == 0 and downloads == ["26442000000000001234"]
    assert sent["n"] == 2                                          # 文案 + PDF 各一次
    assert led.get("INV-20261204-0002")["status"] == "delivered"


# ================= W-CAP10：--prompt-v3 两步法（架构师 smoke ①–⑧） ============
import bot.captcha_eval as ce  # noqa: E402

V3_OBJ = {
    "glyphs": [
        {"id": 1, "char": "棚", "box": [40, 20, 100, 80]},
        {"id": 2, "char": "仁", "box": [120, 20, 180, 80]},
        {"id": 3, "char": "需", "box": [200, 20, 260, 80]},
        {"id": 4, "char": "水", "box": [40, 100, 100, 160]},
        {"id": 5, "char": "依", "box": [120, 100, 180, 160]},
        {"id": 6, "char": "道", "box": [200, 100, 260, 160]},
    ],
    "answer": [
        {"tip": "棚", "glyph": 1, "char": "棚", "box": [40, 20, 100, 80], "match": "exact"},
        {"tip": "仁", "glyph": 2, "char": "仁", "box": [120, 20, 180, 80], "match": "exact"},
        {"tip": "需", "glyph": 3, "char": "需", "box": [200, 20, 260, 80], "match": "exact"},
        {"tip": "水", "glyph": 5, "char": "依", "box": [120, 100, 180, 160], "match": "closest"},
    ],
}


def _v3_eng(tmp_path, raw_text):
    eng = ce.VlmExternalEngine(model="glm-5.3-flash", key="x",
                               prompt_v3=True, upscale_small=True, timeout=180)
    eng._post = lambda *a, **k: {"usage": {}, "choices": [{"message": {"content": raw_text}}]}
    ce._png_size = lambda p: (300, 200)
    ce._png_upscale2 = lambda p: b"x" * 8
    Path(tmp_path / "t.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    Path(tmp_path / "b.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    return eng


def test_v3_1_parse_center_match_glyphs(tmp_path):
    """① 6 字清单 + 4 答案（含 closest）→ 中心 ÷scale、match、sidecar glyphs。"""
    eng = _v3_eng(tmp_path, json.dumps(V3_OBJ, ensure_ascii=False))
    out = eng.recognize(str(tmp_path / "t.png"), str(tmp_path / "b.png"), ["棚", "仁", "需", "水"])
    assert (out[0]["x"], out[0]["y"]) == (35, 25)              # box 中心 (70,50) ÷2，Python 算
    assert out[3]["match"] == "closest" and out[0]["match"] == "exact"
    assert out[0]["glyph_id"] == 1 and out[3]["glyph_id"] == 5
    assert out[0]["all_glyphs"] == 6 and out[0]["dup_glyph"] is False
    assert eng.last_raw["prompt"] == "v3" and len(eng.last_raw["glyphs"]) == 6


def test_v3_2_code_fence_ok(tmp_path):
    """② ```json 围栏输出可解析。"""
    raw = "```json\n" + json.dumps(V3_OBJ, ensure_ascii=False) + "\n```"
    eng = _v3_eng(tmp_path, raw)
    out = eng.recognize(str(tmp_path / "t.png"), str(tmp_path / "b.png"), ["棚", "仁", "需", "水"])
    assert out[0]["x"] == 35


def test_v3_3_answer_short_fills_missing(tmp_path):
    """③ answer 少一位 → 按序补 missing。"""
    obj = dict(V3_OBJ)
    obj["answer"] = V3_OBJ["answer"][:3]
    eng = _v3_eng(tmp_path, json.dumps(obj, ensure_ascii=False))
    out = eng.recognize(str(tmp_path / "t.png"), str(tmp_path / "b.png"), ["棚", "仁", "需", "水"])
    assert (out[3]["x"], out[3]["y"]) == (-1, -1) and out[3]["match"] == "missing"


def test_v3_4_answer_extra_ignored(tmp_path):
    """④ 多一位 → 忽略。"""
    obj = dict(V3_OBJ)
    obj["answer"] = V3_OBJ["answer"] + [{"tip": "多", "glyph": 6}]
    eng = _v3_eng(tmp_path, json.dumps(obj, ensure_ascii=False))
    out = eng.recognize(str(tmp_path / "t.png"), str(tmp_path / "b.png"), ["棚", "仁", "需", "水"])
    assert len(out) == 4 and out[0]["raw_len"] == 5


def test_v3_5_no_box_uses_xy(tmp_path):
    """⑤ 无 box 有 x,y → 用它给的 x,y（÷scale）。"""
    obj = json.loads(json.dumps(V3_OBJ, ensure_ascii=False))
    obj["answer"][0].pop("box")
    obj["answer"][0]["x"], obj["answer"][0]["y"] = 140, 100
    eng = _v3_eng(tmp_path, json.dumps(obj, ensure_ascii=False))
    out = eng.recognize(str(tmp_path / "t.png"), str(tmp_path / "b.png"), ["棚", "仁", "需", "水"])
    assert (out[0]["x"], out[0]["y"]) == (70, 50) and out[0]["box"] is None


def test_v3_6_empty_glyphs_still_parses(tmp_path):
    """⑥ glyphs 为空 → 仍解析（all_glyphs=0）。"""
    obj = dict(V3_OBJ)
    obj["glyphs"] = []
    eng = _v3_eng(tmp_path, json.dumps(obj, ensure_ascii=False))
    out = eng.recognize(str(tmp_path / "t.png"), str(tmp_path / "b.png"), ["棚", "仁", "需", "水"])
    assert out[0]["all_glyphs"] == 0 and out[0]["x"] != -1     # answer 有 box → 仍出中心


def test_v3_7_dup_glyph_flagged(tmp_path):
    """⑦ 同一 glyph 用两次 → 后者 dup_glyph=true。"""
    obj = json.loads(json.dumps(V3_OBJ, ensure_ascii=False))
    obj["answer"][1]["glyph"] = 1
    eng = _v3_eng(tmp_path, json.dumps(obj, ensure_ascii=False))
    out = eng.recognize(str(tmp_path / "t.png"), str(tmp_path / "b.png"), ["棚", "仁", "需", "水"])
    assert out[0]["dup_glyph"] is False and out[1]["dup_glyph"] is True


def test_v3_8_v2_unaffected_and_mutex():
    """⑧ v1/v2 老路径不变；v2+v3 同给报错。"""
    eng = ce.VlmExternalEngine(model="glm-5.3-flash", key="x")
    p1 = eng._build_prompt(["秋"], (300, 180), v2=False)
    p2 = eng._build_prompt(["秋"], (300, 180), v2=True)
    assert '"bbox"' in p1 and '"box"' in p2 and "glyphs" not in p2
    with pytest.raises(ValueError, match="互斥"):
        ce.VlmExternalEngine(model="m", key="k", prompt_v2=True, prompt_v3=True)


# ================= W-CAP11：--prompt-v4 定向优化（架构师 smoke ①–⑧） =========
def test_v4_1_keywords_and_output_tail(tmp_path):
    """①⑧ 关键句 + 从「严格按题面字序」起与 v2 逐字相等（解析不动）。"""
    eng = ce.VlmExternalEngine(model="m", key="k", prompt_v4=True)
    p4 = eng._build_prompt_v4(["秋", "季", "竹", "叶"], (600, 360))
    p2 = eng._build_prompt(["秋", "季", "竹", "叶"], (600, 360), v2=True)
    for kw in ("字形结构", "部件", "近形干扰字", "倒置", "不要先列全底图的字再对号",
               "box=[x0,y0,x1,y1]", "几何中心", "不允许留空或填 -1", "只输出 JSON 数组"):
        assert kw in p4, kw
    tail = "严格按题面字序输出 JSON 数组"
    assert p4[p4.index(tail):] == p2[p2.index(tail):]


def test_v4_2_no_v3_words():
    """② 不含 v3 指令词。"""
    eng = ce.VlmExternalEngine(model="m", key="k", prompt_v4=True)
    p4 = eng._build_prompt_v4(["秋"], (300, 180))
    for kw in ("glyphs", '"answer"', "清单"):
        assert kw not in p4, kw


def test_v4_4_placeholders():
    """④ n=4 出现「共 4 个字」「共 4 项」；无尺寸不出尺寸句。"""
    eng = ce.VlmExternalEngine(model="m", key="k", prompt_v4=True)
    p = eng._build_prompt_v4(["秋", "季", "竹", "叶"], None)
    assert "共 4 个字" in p and "共 4 项" in p
    assert "尺寸" not in p and "0～" not in p
    p600 = eng._build_prompt_v4(["秋", "季", "竹", "叶"], (600, 360))
    assert "600×360" in p600 and "0～600" in p600


def test_v4_5_parse_same_shape_as_v2(tmp_path):
    """⑤ v4 解析与 v2 同构：box/x/y 都在。"""
    eng = ce.VlmExternalEngine(model="glm-5.3-flash", key="x",
                               prompt_v4=True, upscale_small=True, timeout=180)
    eng._post = lambda *a, **k: {"usage": {}, "choices": [{"message": {"content": json.dumps(
        [{"char": "秋", "box": [200, 100, 260, 160], "x": 230, "y": 130}], ensure_ascii=False)}}]}
    ce._png_size = lambda p: (300, 200)
    ce._png_upscale2 = lambda p: b"x" * 8
    Path(tmp_path / "t.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    Path(tmp_path / "b.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    out = eng.recognize(str(tmp_path / "t.png"), str(tmp_path / "b.png"), ["秋"])
    assert (out[0]["x"], out[0]["y"]) == (115, 65) and out[0]["box"] == (100, 50, 130, 80)
    assert eng.last_raw["prompt"] == "v4"


def test_v4_6_mutex():
    """⑥ v4 与 v2/v3 同给报错。"""
    with pytest.raises(ValueError, match="互斥"):
        ce.VlmExternalEngine(model="m", key="k", prompt_v2=True, prompt_v4=True)
    with pytest.raises(ValueError, match="互斥"):
        ce.VlmExternalEngine(model="m", key="k", prompt_v3=True, prompt_v4=True)


# ================= 复审必修 A：交付判定按真文件 ===============================
def _run_issue(tmp_path, monkeypatch, files):
    """复用 S3 替身底座：submit 成功 → 按给定 download 产物走交付段。"""
    from tests.test_takeover_regression import _tax_blue, _seed, _patch_rpa, _settings
    TB = _tax_blue()
    led = Ledger(tmp_path / "ledger.jsonl")
    rid = _seed(led)
    _patch_rpa(monkeypatch, TB)
    monkeypatch.setattr(TB, "submit_blue_invoice",
                        lambda *a, **k: {"invoice_no": "26442000000000001234", "dialog_text": "开票成功"})
    monkeypatch.setattr(TB, "download_invoice_files", lambda *a, **k: dict(files))
    rec = TB.run_blue_invoice(_settings(), led, rid, dry_run=False, approve=lambda r, s: True)
    return rec, led


def test_rA_download_all_error_stays_issued(tmp_path, monkeypatch):
    """下载只写 *_error 键（dict 非空但无真文件）、邮箱关 → 仍 issued + 交付未完成 note。"""
    rec, _ = _run_issue(tmp_path, monkeypatch,
                        {"pdf_error": "TimeoutError", "ofd_error": "TimeoutError",
                         "xml_error": "TimeoutError"})
    assert rec["status"] == "issued", f"实际 {rec['status']}（期望 issued，不得虚记 delivered）"
    assert "交付未完成" in (rec.get("delivery_note") or "")


def test_rA_pdf_downloaded_delivered(tmp_path, monkeypatch):
    """有真 pdf 产物 → delivered。"""
    p = tmp_path / "x.pdf"
    p.write_bytes(b"%PDF-")
    rec, _ = _run_issue(tmp_path, monkeypatch, {"pdf": str(p)})
    assert rec["status"] == "delivered"
class _LoopPage:
    url = "https://tpass.guangdong.chinatax.gov.cn/xyz"

    def wait_for_url(self, *a, **k):
        pass

    def wait_for_timeout(self, ms):
        pass

    def locator(self, sel):
        return _Loc({"visible": True, "filters": [], "clicks": [], "role": "ui"})


def test_r6_role_select_three_attempts_then_exit(monkeypatch):
    """弹窗关不掉：选项点 3 次后退出，reason=role select dialog not dismissed，无「重点登录」。"""
    import bot.secrets as secrets_mod
    from bot import tax_session as TS
    sess = TS.TaxSession.__new__(TS.TaxSession)
    sess.page = _LoopPage()
    sess.attached_via_cdp = False   # W-CAP18 必修：非 CDP 才走旧「判当前页」路径
    sess.ctx = None
    sess.settings = SETTINGS
    sess.tax = dict(SETTINGS["tax"])
    sess.entity = ENTITY
    sess.sel = {"login_page": {
        "tab_enterprise": {"selector": ".tab", "text": "企业业务"},
        "submit": {"selector": ".btn", "text": "登录"},
        "role_select": {"dialog": ".dlg", "title": {"text": "身份类型选择"},
                        "option": {"selector": "label.el-radio"},
                        "confirm": {"selector": ".foot", "text": "确认"}},
        "sms_code": {"selector": "input.code"}, "error_toast": {"selector": ".err"},
        "click_captcha": {}}}
    sel_calls = []
    monkeypatch.setattr(TS.TaxSession, "is_logged_in", lambda self: False)
    monkeypatch.setattr(TS.TaxSession, "goto_portal", lambda self: None)
    monkeypatch.setattr(TS.TaxSession, "dismiss_notice", lambda self, *a, **k: False)
    monkeypatch.setattr(TS.TaxSession, "_login_entry", lambda self: _Loc(
        {"visible": True, "filters": [], "clicks": [], "role": "entry"}))
    monkeypatch.setattr(TS.TaxSession, "_fill_login_form", lambda self, **k: None)
    monkeypatch.setattr(TS.TaxSession, "_ensure_slider_before_submit", lambda self, res: None)
    monkeypatch.setattr(secrets_mod, "require_secret", lambda k: "x")
    monkeypatch.setattr(TS.TaxSession, "_classify_post_login", lambda self: "role_select")
    monkeypatch.setattr(TS.TaxSession, "_select_role",
                        lambda self, lp, res=None: sel_calls.append(1) or None)
    monkeypatch.setattr(TS.TaxSession, "screenshot", lambda self, name: "s.png")
    r = sess.ensure_logged_in(code_provider=None)
    assert r.ok is False and r.reason == "role select dialog not dismissed"
    assert len(sel_calls) == 3                                     # 选项点 3 次
    assert not any("sms login clicked again" in s for s in r.steps)  # 没再点「登录」
