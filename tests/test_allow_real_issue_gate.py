"""真实开具策略硬闸回归（tax.allow_real_issue，用户硬约束 2026-12-01）。

约束原话：「开票部分不能随意开，当跑通到真实开具发票（点击发票开具）就停止，
等待有真实的开票需求做测试。」此前非 dry-run 只有「财务回 Y」一道门——手滑一个 Y
就真开。现在 Y 通过后、点「发票开具」之前还有一道默认 False 的策略闸。

七条契约（替身风格照 test_takeover_regression S3/S4）：
  1. 默认/缺省键 + Y → submit 零调用、cancelled、note 含四要素、submit_attempted_at 缺失
  2. allow_real_issue=true + Y → 照常提交（闸不误伤真实流程）
  3. allow_real_issue=false + N → cancelled「人工复核未通过」（N 先于闸）
  4. settings 缺键 → 行为同 1（fail-safe）
  5. 红票同构：闸后 submit_red_invoice 零调用
  6. cancelled 后 ledger.reset 能回 parsed（真实需求来了可重跑）
  7. validate_settings 拒绝非 bool

不启动浏览器、不碰 data/browser-profile/、不连 9222。
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from bot import config as C
from bot.ledger import Ledger

ENTITY = {
    "entity_id": "x1", "name": "示例物流有限公司", "tax_id": "91440400MADEMO0001",
    "username": "u", "password_key": "k", "is_default": True, "finance_open_ids": ["ou_fin"],
}


class _FakeKeyboard:
    def press(self, *a, **k):
        pass


class _FakeFirst:
    def __init__(self, page, selector):
        self._page, self._selector = page, selector

    @property
    def first(self):
        return self

    last = first

    def click(self, **kw):
        pass

    def fill(self, v):
        pass

    def type(self, t, delay=0):
        pass

    def wait_for(self, **k):
        pass

    def input_value(self):
        # 金额/税额格回读正确值（让 _fill_lines 勾稽通过，聚焦策略闸）
        if "nth-child(8)" in self._selector:
            return "10,000.00"
        if "nth-child(10)" in self._selector:
            return "900.00"
        return ""

    def inner_text(self):
        # 合计区按 class 读（D-R3-6）：.lower=不含税合计、.tax-lower=税额合计；
        # 其余选择器给票头文本（让 _fill 阶段通过，聚焦策略闸）
        if ".total-amount__form .lower" in self._selector:
            return "￥10,000.00"
        if ".total-amount__form .tax-lower" in self._selector:
            return "￥900.00"
        return "开票信息 电子发票 普通发票"

    def is_visible(self):
        return True

    def is_checked(self):
        return True


class _FakeLocator:
    def __init__(self, page, selector):
        self._page, self._selector = page, selector

    def filter(self, **k):
        return self

    first = property(lambda self: _FakeFirst(self._page, self._selector))
    last = first

    def count(self):
        return 1

    def nth(self, n):
        return _FakeFirst(self._page, self._selector)


def _page():
    page = SimpleNamespace(
        actions=[], keyboard=_FakeKeyboard(),
        url="https://dppt.guangdong.chinatax.gov.cn:8443/blue-invoice-makeout/invoice-makeout",
    )
    page.locator = lambda selector: _FakeLocator(page, selector)
    page.wait_for_timeout = lambda ms: None
    page.wait_for_url = lambda *a, **k: None
    page.wait_for_selector = lambda *a, **k: None
    page.wait_for_load_state = lambda *a, **k: None
    page.goto = lambda *a, **k: None
    page.evaluate = lambda *a, **k: "合计 ￥10,000.00 价税合计（小写）：10,900.00"
    page.content = lambda: "<html></html>"
    return page


def _settings(tmp_path, allow=None, delete_key=False) -> dict:
    s = C._deep_merge(C.DEFAULTS, {
        "entities": [dict(ENTITY, items=["运输服务"], freight_items=[])],
        "feishu": {},
        "bitable": {"enabled": False},
    })
    s["paths"]["data_dir"] = str(tmp_path / "data")
    if delete_key:
        del s["tax"]["allow_real_issue"]       # 模拟旧 settings.yaml 缺键
    elif allow is not None:
        s["tax"]["allow_real_issue"] = allow
    return s


class _FakeSess:
    def __init__(self, settings, entity, headless=None):
        self.page = _page()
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
        return f"<shot:{name}>"


def _seed_confirmed(tmp_path) -> tuple[Ledger, str]:
    led = Ledger(tmp_path / "ledger.jsonl")
    rid = led.next_request_id()
    rec = {
        "request_id": rid, "entity_id": "x1", "invoice_type": "general",
        "buyer": {"name": "示例商贸有限公司", "tax_id": "91110000MA01ABCD1X"},
        "lines": [{"name": "运输服务", "qty": 1, "price": 10000.0, "tax_rate": 0.09,
                   "amount": 10000.0, "tax": 900.0}],
        "total_ex_tax": 10000.0, "total_tax": 900.0, "total_with_tax": 10900.0,
        "status": "pending",
    }
    led.create(rec)
    led.transition(rid, "parsed")
    led.transition(rid, "confirmed")
    return led, rid


def _run_gate(tmp_path, monkeypatch, allow=None, delete_key=False, approve=True):
    """跑蓝票到 approve 之后的分支。返回 (rec, led, rid, submit_calls)。"""
    import bot.tax_blue as tb

    submit_calls: list = []
    fake_sess = _FakeSess(_settings(tmp_path, allow=allow, delete_key=delete_key), ENTITY)
    # 提交 spy 要看 settings 的真值（闸读的是 run 传入的 settings，不是 fake 内部）
    s = _settings(tmp_path, allow=allow, delete_key=delete_key)
    fake_sess.settings = s

    led, rid = _seed_confirmed(tmp_path)
    monkeypatch.setattr(tb, "TaxSession", lambda *a, **k: fake_sess)
    monkeypatch.setattr(tb, "open_makeout_page", lambda *a, **k: None)
    monkeypatch.setattr(tb, "_fill_buyer", lambda *a, **k: None)
    monkeypatch.setattr(tb, "_set_tax_mode", lambda *a, **k: None)
    monkeypatch.setattr(tb, "_select_item_from_library", lambda *a, **k: None)
    monkeypatch.setattr(tb, "_fill_freight_if_any", lambda *a, **k: None)
    monkeypatch.setattr(tb, "_fill_texts", lambda *a, **k: None)
    monkeypatch.setattr(tb, "download_invoice_files", lambda *a, **k: {})
    monkeypatch.setattr(tb, "deliver_by_email", lambda *a, **k: {})

    def _fake_submit(sess, blue, settings, rec):
        submit_calls.append(1)
        return {"invoice_no": "26442000000000000001", "dialog_text": "开票成功"}

    monkeypatch.setattr(tb, "submit_blue_invoice", _fake_submit)
    rec = tb.run_blue_invoice(s, led, rid, dry_run=False, approve=lambda r, shot: approve)
    return rec, led, rid, submit_calls


# ---------------------------------------------------------------------------
# 1. 默认（False）+ Y → 零提交、cancelled、四要素 note
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("allow", [None, False])
def test_gate_blocks_submit_by_default(tmp_path, monkeypatch, allow):
    rec, led, rid, submit_calls = _run_gate(tmp_path, monkeypatch, allow=allow, approve=True)

    assert rec["status"] == "cancelled", f"默认必须停在 cancelled（W-CAP8 ③字段区分），实际 {rec['status']}"
    assert rec.get("paused_before_issue") is True, "硬闸停驻必须带 paused_before_issue=true 字段"
    assert submit_calls == [], "策略闸后不得调用 submit_blue_invoice"
    note = rec.get("note") or ""
    assert "人工复核已通过" in note, note
    assert "已停在" in note and "发票开具" in note, note
    assert "allow_real_issue=false" in note, note
    assert "reset 重跑" in note, note
    assert not rec.get("submit_attempted_at"), "闸拦截时不得写 submit_attempted_at"
    assert rec.get("screenshot"), "cancelled 应保留截图"


# ---------------------------------------------------------------------------
# 4. settings 缺键 → 行为同 1（fail-safe）
# ---------------------------------------------------------------------------
def test_gate_fail_safe_when_key_missing(tmp_path, monkeypatch):
    rec, led, rid, submit_calls = _run_gate(tmp_path, monkeypatch, delete_key=True, approve=True)

    assert rec["status"] == "cancelled"
    assert submit_calls == []
    assert "allow_real_issue=false" in (rec.get("note") or "")


# ---------------------------------------------------------------------------
# 2. allow_real_issue=true + Y → 照常提交（闸不误伤）
# ---------------------------------------------------------------------------
def test_gate_open_allows_real_flow(tmp_path, monkeypatch):
    rec, led, rid, submit_calls = _run_gate(tmp_path, monkeypatch, allow=True, approve=True)

    assert submit_calls == [1], "true 时必须放行提交（否则真实需求来了开不了）"
    assert rec["status"] in ("issued", "delivered"), \
        f"放行后应走完主链（issued/delivered），实际 {rec['status']}"
    assert rec.get("submit_attempted_at"), "放行路径应写 submit_attempted_at"


# ---------------------------------------------------------------------------
# 3. allow_real_issue=false + N → cancelled「人工复核未通过」（N 先于闸）
# ---------------------------------------------------------------------------
def test_reject_n_before_gate(tmp_path, monkeypatch):
    rec, led, rid, submit_calls = _run_gate(tmp_path, monkeypatch, allow=False, approve=False)

    assert rec["status"] == "cancelled"
    # W2/h2 后 N 的 note 改为「财务回复 N 拒绝」（与超时可区分）——文案变更，语义仍先于闸
    assert (rec.get("note") or "") == "财务回复 N 拒绝", "N 的取消语义先于闸，note 不应含策略字样"
    assert "allow_real_issue" not in (rec.get("note") or "")
    assert submit_calls == []


# ---------------------------------------------------------------------------
# 6. cancelled 后 reset 能回 parsed（真实需求来了可重跑）
# ---------------------------------------------------------------------------
def test_cancelled_by_gate_is_resettable(tmp_path, monkeypatch):
    rec, led, rid, _ = _run_gate(tmp_path, monkeypatch, allow=False, approve=True)
    assert rec["status"] == "cancelled"

    rec2 = led.reset(rid, note="真实开票需求到来")
    assert rec2["status"] == "parsed", "被闸停下的单必须能 reset 重跑"


# ---------------------------------------------------------------------------
# 5. 红票同构：闸后 submit_red_invoice 零调用
# ---------------------------------------------------------------------------
def test_red_invoice_gate_blocks_submit(tmp_path, monkeypatch):
    import bot.tax_red as tr

    submit_calls: list = []
    s = _settings(tmp_path, allow=False)
    page = _page()
    fake_sess = _FakeSess(s, ENTITY)
    fake_sess.page = page

    led, _blue_rid = _seed_confirmed(tmp_path)
    # 红字请求：原蓝票已 issued（前置门要求）
    red_rid = "INV-20261130-0002"
    led.create({
        "request_id": red_rid, "entity_id": "x1", "request_type": "red",
        "status": "confirmed", "ref_invoice_no": "26442000000000000001",
        "red_reason": "开票有误需红冲",
        "buyer": {"name": "B", "tax_id": "91440000000000000X"}, "lines": [],
    })
    led.create({
        "request_id": "INV-20261130-0001", "entity_id": "x1", "invoice_type": "general",
        "status": "issued", "buyer": {"name": "B", "tax_id": "91440000000000000X"},
        "lines": [], "invoice_no": "26442000000000000001",
    })

    monkeypatch.setattr(tr, "TaxSession", lambda *a, **k: fake_sess)
    monkeypatch.setattr(tr, "_require_surveyed", lambda *a, **k: None)   # 骨架闸跳过，聚焦策略闸
    monkeypatch.setattr(tr, "open_red_page", lambda *a, **k: None)
    monkeypatch.setattr(tr, "fill_red_confirmation", lambda *a, **k: {"preview": {}})
    monkeypatch.setattr(tr, "submit_red_invoice",
                        lambda *a, **k: submit_calls.append(1) or {"invoice_no": "R1", "dialog_text": ""})

    rec = tr.run_red_invoice(s, led, red_rid, dry_run=False, approve=lambda r, shot: True)

    assert rec["status"] == "cancelled"
    assert submit_calls == [], "红票同样不得越过策略闸提交"
    assert "allow_real_issue=false" in (rec.get("note") or "")


# ---------------------------------------------------------------------------
# 7. validate_settings 拒绝非 bool
# ---------------------------------------------------------------------------
def test_validate_settings_rejects_non_bool_gate():
    s = C._deep_merge(C.DEFAULTS, {
        "entities": [dict(ENTITY)],
        "feishu": {},
        "bitable": {"enabled": False},
    })
    s["tax"]["allow_real_issue"] = "false"       # 字符串——最危险的写法
    with pytest.raises(C.ConfigError) as ei:
        C.validate_settings(s)
    assert "allow_real_issue" in str(ei.value)


# ---------------------------------------------------------------------------
# E（测试复核覆盖缺口）：listener 复核提示文案随闸开关变化
# ---------------------------------------------------------------------------
class _ListenerClient:
    """最小飞书替身：记录 send_text 文本；BitableSync 需要 client.bitable 为 dict。"""

    def __init__(self):
        self.texts: list = []
        self.bitable = {}

    def send_text(self, rid, text, receive_id_type="chat_id"):
        self.texts.append(text)

    def send_image(self, *a, **k):
        pass

    def send_file(self, *a, **k):
        pass

    def upload_image(self, p):
        return "img-key"

    def upload_file(self, p, file_type="pdf"):
        return "file-key"

    def reply_text(self, *a, **k):
        pass

    def bitable_upsert(self, *a, **k):
        return None


def _listener_tip(tmp_path, monkeypatch, allow) -> str:
    """建 InvoiceBot，从 _run_one 捕获 approve 闭包并调用一次，返回发出的复核提示文本。

    ApproveWaiter.wait 桩成立即 "yes"——生产里 approve 会阻塞等复核人（600s），
    测试只关心 wait **之前**组装好的 tip 文案。
    """
    from bot.listener import InvoiceBot

    class _StubWaiter:
        def __init__(self, *a, **k):
            pass

        def wait(self, timeout=None):
            return "yes"

    monkeypatch.setattr("bot.listener.ApproveWaiter", _StubWaiter)

    s = _settings(tmp_path / f"d-{allow}", allow=allow)
    led = Ledger(tmp_path / f"l-{allow}.jsonl")
    rid = led.next_request_id()
    led.create({
        "request_id": rid, "entity_id": "x1", "invoice_type": "general",
        "status": "confirmed", "chat_id": "oc_chat",
        "buyer": {"name": "示例商贸有限公司", "tax_id": "91110000MA01ABCD1X"},
        "lines": [{"name": "运输服务", "qty": 1, "price": 10000.0, "tax_rate": 0.09,
                   "amount": 10000.0, "tax": 900.0}],
        "total_ex_tax": 10000.0, "total_tax": 900.0, "total_with_tax": 10900.0,
        "applicant_open_id": "ou_fin",
    })
    client = _ListenerClient()
    bot = InvoiceBot(s, ledger=led, client=client)

    captured: dict = {}

    def _fake_run(s2, led2, rid2, dry_run, approve, code_provider=None, notify=None, auto_confirm=False):
        captured["approve"] = approve
        return led2.get(rid2)          # 状态 confirmed，走 _run_one 尾部通用分支

    monkeypatch.setattr("bot.listener.run_blue_invoice", _fake_run)
    bot._run_one(rid)
    captured["approve"]({"page_totals": {"total_with_tax": 10900}}, None)   # shot=None → 只发文本
    return "\n".join(client.texts)


def test_listener_tip_mentions_gate_when_blocked(tmp_path, monkeypatch):
    """E：闸关（默认 False）→ 复核提示 Y 行写明「停在开具前，不真开」。
    W2 ③ 改版：策略状态并入 Y 行（旧版是独立尾行「当前策略禁止真开…」）——文案变更。"""
    joined = _listener_tip(tmp_path, monkeypatch, allow=False)
    assert "按当前策略停在开具前，不真开" in joined, \
        f"闸关时复核提示应告知策略，实际: {joined}"
    assert "@自动开票机器人 Y" in joined, "基础复核指引仍在（含 @）"


def test_listener_tip_no_gate_mention_when_allowed(tmp_path, monkeypatch):
    """E'：闸开（true）→ Y 行写「真实开具」，不含「停在开具前」字样（不误导复核人）。
    W2 ③ 改版：两态文案不同（V3）。"""
    joined = _listener_tip(tmp_path, monkeypatch, allow=True)
    assert "真实开具" in joined and "停在开具前" not in joined, f"闸开文案应不同: {joined}"
    assert "@自动开票机器人 Y" in joined, "基础复核指引仍在（含 @）"
