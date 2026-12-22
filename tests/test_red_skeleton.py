"""WP8 红字骨架契约测试（无需登录态）。

守住三件事：
  1. 骨架函数存在，且在未实勘时一律 raise ScoutRequired（不会误跑真页面）
  2. red_issue.json 全部 verified=false（未实勘的东西不许标成已验）
  3. run_red_invoice 的前置门：只允许对已 issued/delivered 的蓝票红冲（防重复/误红冲），
     缺 ref_invoice_no / red_reason 直接拒

纯逻辑：不启动浏览器、不联网、不读 settings.yaml。
"""
from __future__ import annotations

import inspect
import json
from pathlib import Path

import pytest

from bot import config as C
from bot import tax_red as R
from bot.ledger import Ledger, LedgerError
from bot.tax_blue import ScoutRequired

ROOT = Path(__file__).resolve().parents[1]
RED = json.loads((ROOT / "config" / "selectors" / "red_issue.json").read_text(encoding="utf-8"))

ENTITY = {
    "entity_id": "x1", "name": "示例物流有限公司", "tax_id": "91440400MADEMO0001",
    "username": "u", "password_key": "k", "is_default": True, "finance_open_ids": ["ou_fin"],
}
BLUE_NO = "26442000000000000001"


def _settings(tmp_path) -> dict:
    s = C._deep_merge(C.DEFAULTS, {
        "entities": [dict(ENTITY)],
        "feishu": {"allowed_users": ["ou_fin"]},
        "bitable": {"enabled": False},
    })
    s["paths"]["data_dir"] = str(tmp_path / "data")
    return s


def _led(tmp_path) -> Ledger:
    return Ledger(tmp_path / "ledger.jsonl")


def _seed_blue(led: Ledger, status: str = "issued") -> str:
    """种一张原蓝票（红冲的对象）。"""
    rid = "INV-20261130-0001"
    led.create({
        "request_id": rid, "entity_id": "x1", "invoice_type": "general",
        "status": "confirmed", "buyer": {"name": "B", "tax_id": "91440000000000000X"},
        "lines": [], "invoice_no": BLUE_NO,
    })
    if status != "confirmed":
        led.transition(rid, "filled")
        led.transition(rid, "issued", invoice_no=BLUE_NO)
        if status == "delivered":
            led.transition(rid, "delivered", files={}, delivery_method="test")
    return rid


def _seed_red(led: Ledger, **over) -> str:
    rid = "INV-20261130-0002"
    rec = {
        "request_id": rid, "entity_id": "x1", "request_type": "red",
        "status": "confirmed", "ref_invoice_no": BLUE_NO, "red_reason": "开票有误需红冲",
        "buyer": {"name": "B", "tax_id": "91440000000000000X"}, "lines": [],
    }
    rec.update(over)
    led.create(rec)
    return rid


# ---------------------------------------------------------------------------
# 1. 骨架函数存在 + 未实勘一律 ScoutRequired
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("fn_name", ["open_red_page", "fill_red_confirmation", "submit_red_invoice"])
def test_red_skeleton_functions_raise_scout_required(fn_name):
    """方案 §4.3 / WP8：未实勘前，任何页面操作函数都必须立刻 ScoutRequired，不许碰页面。"""
    fn = getattr(R, fn_name)
    with pytest.raises(ScoutRequired) as ei:
        if fn_name == "submit_red_invoice":
            fn(None, {}, {}, {})          # (session, red, settings, rec)
        else:
            fn(None, {}, {})              # (session, red, rec)
    assert "red_issue.json" in str(ei.value), "提示要明确指出缺哪个选择器文件"
    assert "scout red" in str(ei.value), "提示要给出下一步命令"


def test_red_run_invoice_raises_scout_required_after_gates(tmp_path):
    """前置门都过之后，仍未实勘 → ScoutRequired（而不是去启浏览器）。"""
    led = _led(tmp_path)
    _seed_blue(led, "issued")
    rid = _seed_red(led)
    with pytest.raises(ScoutRequired) as ei:
        R.run_red_invoice(_settings(tmp_path), led, rid, dry_run=True)
    assert "red_issue.json" in str(ei.value)


def test_red_signatures_align_with_blue():
    """签名与蓝字对齐，便于 listener/job 复用（WP8 明确要求）。"""
    from bot import tax_blue as B

    red_sig = set(inspect.signature(R.run_red_invoice).parameters)
    blue_sig = set(inspect.signature(B.run_blue_invoice).parameters)
    assert red_sig == blue_sig, f"红字/蓝字 run_* 签名不一致: {red_sig ^ blue_sig}"


# ---------------------------------------------------------------------------
# 2. red_issue.json 全部 verified=false
# ---------------------------------------------------------------------------
def test_red_issue_all_selectors_unverified():
    """未实勘的选择器一律 false —— 否则 probe-selectors --strict 会有虚假信心。"""
    vs = []
    for path, node in _walk_nodes(RED):
        if isinstance(node.get("selector"), str):
            vs.append((path, node.get("verified")))
    assert vs, "red_issue.json 应包含预期键名占位"
    bad = [p for p, v in vs if v is not False]
    assert not bad, f"这些 red_issue 选择器没标 false（未实勘不许标已验）: {bad}"


def _walk_nodes(obj, path=""):
    if isinstance(obj, dict):
        yield path, obj
        for k, v in obj.items():
            if not k.startswith("_"):
                yield from _walk_nodes(v, f"{path}.{k}" if path else k)


def test_red_issue_meta_declares_unsurveyed():
    meta = RED["_meta"]
    assert meta.get("verified_at") is None
    assert "未实勘" in str(meta.get("status") or "") or "UNSURVEYED" in str(meta.get("status") or "")


# ---------------------------------------------------------------------------
# 3. run_red_invoice 前置门：防重复红冲 / 误红冲
# ---------------------------------------------------------------------------
def test_red_requires_ref_invoice_no(tmp_path):
    led = _led(tmp_path)
    _seed_blue(led, "issued")
    rid = _seed_red(led, ref_invoice_no="")
    with pytest.raises(LedgerError) as ei:
        R.run_red_invoice(_settings(tmp_path), led, rid, dry_run=True)
    assert "ref_invoice_no" in str(ei.value)


def test_red_requires_red_reason(tmp_path):
    led = _led(tmp_path)
    _seed_blue(led, "issued")
    rid = _seed_red(led, red_reason="  ")
    with pytest.raises(LedgerError) as ei:
        R.run_red_invoice(_settings(tmp_path), led, rid, dry_run=True)
    assert "red_reason" in str(ei.value)


def test_red_refuses_when_blue_invoice_not_in_ledger(tmp_path):
    """原票不在台账里 → 无法确认已开出 → 拒绝（防误红冲）。"""
    led = _led(tmp_path)
    rid = _seed_red(led, ref_invoice_no="26999999999999999999")
    with pytest.raises(LedgerError) as ei:
        R.run_red_invoice(_settings(tmp_path), led, rid, dry_run=True)
    assert "不在台账里" in str(ei.value)


@pytest.mark.parametrize("blue_status", ["filled", "confirmed", "failed", "cancelled"])
def test_red_refuses_when_blue_invoice_not_issued(tmp_path, blue_status):
    """只有 issued/delivered 的蓝票能红冲（防重复红冲/误红冲）。"""
    led = _led(tmp_path)
    rid_blue = _seed_blue(led, "confirmed")
    if blue_status != "confirmed":
        led.update(rid_blue, status=blue_status)
    rid = _seed_red(led)
    with pytest.raises(LedgerError) as ei:
        R.run_red_invoice(_settings(tmp_path), led, rid, dry_run=True)
    msg = str(ei.value)
    assert "issued/delivered" in msg, f"提示应说明只有已开票的票能红冲，实际: {msg}"


@pytest.mark.parametrize("blue_status", ["issued", "delivered"])
@pytest.mark.parametrize("auto_confirm", [True])
def test_red_allows_issued_and_delivered_blue(tmp_path, blue_status, auto_confirm):
    """正例：原票 issued/delivered → 前置门放行，继续走到 ScoutRequired（未实勘）。"""
    led = _led(tmp_path)
    _seed_blue(led, blue_status)
    rid = _seed_red(led)
    with pytest.raises(ScoutRequired):
        R.run_red_invoice(_settings(tmp_path), led, rid, dry_run=True, auto_confirm=auto_confirm)


def test_red_parsed_requires_auto_confirm(tmp_path):
    """红字也遵守"不静默 auto-confirm"（与蓝字同源）。"""
    led = _led(tmp_path)
    _seed_blue(led, "issued")
    rid = _seed_red(led, status="parsed")
    with pytest.raises(LedgerError) as ei:
        R.run_red_invoice(_settings(tmp_path), led, rid, dry_run=True)
    assert "parsed" in str(ei.value) and "--auto-confirm" in str(ei.value)


@pytest.mark.parametrize("status", ["issued", "delivered", "needs_manual_check"])
def test_red_respects_no_retry_from(tmp_path, status):
    """红字同样遵守 NO_RETRY_FROM（已开票/结果不明不许重跑）。"""
    led = _led(tmp_path)
    _seed_blue(led, "issued")
    rid = _seed_red(led, status=status)
    with pytest.raises(LedgerError):
        R.run_red_invoice(_settings(tmp_path), led, rid, dry_run=True)


# ---------------------------------------------------------------------------
# 4. parser 红字字段（自由文本原因，不硬编码枚举）
# ---------------------------------------------------------------------------
def test_parser_red_requires_ref_no_and_reason():
    """红字请求必须带原票号 + 原因；原因为自由文本（D-4 未定枚举）。"""
    from bot.parser import ParseError, parse_request

    base = {"request_type": "red", "entity_id": "x1",
            "buyer": {"name": "B", "tax_id": "91440000000000000X"}, "lines": []}
    s = _settings_for_parse()

    with pytest.raises(ParseError) as ei:
        parse_request({**base, "red_reason": "开票有误"}, s)
    assert any("ref_invoice_no" in e for e in ei.value.errors)

    with pytest.raises(ParseError) as ei:
        parse_request({**base, "ref_invoice_no": BLUE_NO}, s)
    assert any("red_reason" in e for e in ei.value.errors)


def test_parser_red_reason_accepts_free_text():
    """原因不做枚举校验：财务说"客户退货"、"金额开错"都应通过。"""
    from bot.parser import parse_request

    s = _settings_for_parse()
    for reason in ("客户退货", "税号开错，需重开", "开票金额有误 13% 多开了"):
        rec = parse_request({
            "request_type": "red", "entity_id": "x1", "ref_invoice_no": BLUE_NO,
            "red_reason": reason,
            "buyer": {"name": "B", "tax_id": "91440000000000000X"}, "lines": [],
        }, s)
        assert rec["red_reason"] == reason
        assert rec["request_type"] == "red"


def test_parser_blue_request_unaffected_by_red_fields():
    """加红字字段不能影响蓝字解析（蓝字请求照旧）。"""
    from bot.parser import parse_request

    rec = parse_request({
        "buyer": {"name": "B", "tax_id": "91440000000000000X"},
        "lines": [{"name": "运输服务", "qty": 1, "price": 100, "tax_rate": 0.09}],
    }, _settings_for_parse())
    assert rec.get("request_type") in (None, "blue")
    assert "ref_invoice_no" not in rec


def _settings_for_parse() -> dict:
    s = C._deep_merge(C.DEFAULTS, {
        "entities": [dict(ENTITY, items=["运输服务"], item_rates={"运输服务": 0.09},
                          freight_items=[])],
        "feishu": {},
        "bitable": {"enabled": False},
    })
    return s
