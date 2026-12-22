"""D1 / D4 / N3 回归测试（WP1–WP3 diff 评审需修项）。

对应 docs/测试计划-20261130.md 的「需修清单」：
- D1 `runner.py reset` 曾调 `transition()` 而非 `Ledger.reset()` → 对 failed/filled 抛裸 traceback
- D4 `needs_manual_check` 不在 STATUS_ORDER，回退检查失效 → 可岔到 parsed/filled 重开
- N3 `CODE_RE` 用 re.search → p2p 里「金额 10000 确认」被当短信码

纯逻辑：不启动浏览器、不联网、不读 settings.yaml。
"""
from __future__ import annotations

import pytest

from bot import config as C
from bot.intake_feishu import CodeWaiter, Incoming
from bot.ledger import STATUS_ORDER, Ledger, LedgerError

ENTITY = {
    "entity_id": "x1", "name": "示例物流有限公司", "tax_id": "91440400MADEMO0001",
    "username": "u", "password_key": "k", "is_default": True, "finance_open_ids": ["ou_fin"],
}


def _settings() -> dict:
    return C._deep_merge(C.DEFAULTS, {
        "entities": [dict(ENTITY)],
        "feishu": {"app_id": "cli_x", "allowed_users": ["ou_fin"]},
        "bitable": {"enabled": False},
    })


def _led(tmp_path, status: str, rid: str = "INV-20261130-0001") -> Ledger:
    led = Ledger(tmp_path / f"ledger-{status}.jsonl")
    led.create({"request_id": rid, "entity_id": "x1", "status": status,
                "buyer": {"name": "B", "tax_id": "91440000000000000X"}, "lines": []})
    return led


# ---------------------------------------------------------------------------
# D1 — reset 必须真的能回退（走 Ledger.reset，而不是被 transition 拦死）
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("status", ["failed", "filled", "needs_manual_check"])
def test_D1_reset_command_recovers_dead_states(tmp_path, monkeypatch, status):
    """D1 · transition 禁止回退，reset 必须走 Ledger.reset()。

    评审实测：对 failed/filled 抛裸 traceback、rc=1、状态不变；只有 needs_manual_check
    碰巧能过（stage_index=-1 跳过检查）。而四处文案都在教用户"先 reset"。
    """
    import runner

    led = _led(tmp_path, status)
    monkeypatch.setattr(C, "load_settings", lambda *a, **k: _settings())
    monkeypatch.setattr(runner, "_ledger_and_settings", lambda args: (_settings(), led))

    class Args:
        request_id = "INV-20261130-0001"

    rc = runner.cmd_reset(Args())
    assert rc == 0, f"reset 对 {status} 应成功返回 0，实际 rc={rc}"
    new_status = led.get(Args.request_id)["status"]
    # W-CONFIRM-REMOVE：新流程无确认环节——reset → parsed 后自动转 confirmed 续跑
    #（listener 孤儿清扫 60s 内捡起）；parsed 中间态仍会经过
    assert new_status in ("parsed", "confirmed"), \
        f"reset 后状态应回 parsed（或自动 confirmed 续跑），实际 {new_status}"


@pytest.mark.parametrize("status", ["issued", "delivered"])
def test_D1_reset_refuses_when_invoice_already_issued(tmp_path, monkeypatch, status):
    """D1 · 票已开出不能 reset，必须返回 rc=2 且状态不变。"""
    import runner

    led = _led(tmp_path, status)
    monkeypatch.setattr(runner, "_ledger_and_settings", lambda args: (_settings(), led))

    class Args:
        request_id = "INV-20261130-0001"

    rc = runner.cmd_reset(Args())
    assert rc == 2, f"reset {status} 应拒绝（rc=2），实际 rc={rc}"
    assert led.get(Args.request_id)["status"] == status


def test_D1_ledger_reset_is_the_only_backdoor(tmp_path):
    """D1 根因固化：transition 回退必被拒，Ledger.reset 才是唯一合法回退通道。"""
    led = _led(tmp_path, "failed")
    rid = "INV-20261130-0001"
    with pytest.raises(LedgerError):
        led.transition(rid, "parsed")
    assert led.reset(rid, note="t")["status"] == "parsed"


# ---------------------------------------------------------------------------
# D4 — needs_manual_check 目标白名单
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("target", ["issued", "cancelled", "failed"])
def test_D4_needs_manual_check_allows_resolve_targets(tmp_path, target):
    """D4 · 只允许 resolve 的三个结局。"""
    led = _led(tmp_path, "needs_manual_check")
    rec = led.transition("INV-20261130-0001", target, note="resolve")
    assert rec["status"] == target


@pytest.mark.parametrize("target", ["parsed", "filled", "confirmed", "pending", "delivered"])
def test_D4_needs_manual_check_blocks_reopen_paths(tmp_path, target):
    """D4 · 不能把"可能已开票"的单悄悄改回待开票重开（评审 §5 首条高危）。"""
    led = _led(tmp_path, "needs_manual_check")
    with pytest.raises(LedgerError):
        led.transition("INV-20261130-0001", target)
    assert led.get("INV-20261130-0001")["status"] == "needs_manual_check", "被拒后状态不得变化"


def test_D4_needs_manual_check_reset_still_available(tmp_path):
    """D4 · transition 白名单之外，人工兜底 reset 仍可用（需先确认税局未开出）。"""
    led = _led(tmp_path, "needs_manual_check")
    assert led.reset("INV-20261130-0001", note="人工确认未开票")["status"] == "parsed"


def test_D4_no_status_is_reachable_from_needs_manual_check_beyond_whitelist(tmp_path):
    """D4 · 穷举所有目标，除白名单外一个都不可达（防止将来加状态又漏）。"""
    targets = STATUS_ORDER + ["failed", "cancelled", "needs_manual_check"]
    allowed = {"issued", "cancelled", "failed", "needs_manual_check"}  # 含幂等自转
    reached = []
    for tgt in targets:
        led = _led(tmp_path, "needs_manual_check", rid=f"INV-{abs(hash(tgt)) % 10000:04d}-0001")
        rid = f"INV-{abs(hash(tgt)) % 10000:04d}-0001"
        try:
            led.transition(rid, tgt)
            reached.append(tgt)
        except LedgerError:
            pass
    extra = set(reached) - allowed
    assert not extra, f"needs_manual_check 还能岔到: {sorted(extra)}"


# ---------------------------------------------------------------------------
# N3 — 验证码必须独占整行；像码但格式不对要给提示
# ---------------------------------------------------------------------------
def _msg(text, chat_type="p2p", open_id="ou_fin"):
    return Incoming("m1", "oc_p2p", chat_type, text, open_id)


def test_N3_code_must_occupy_whole_line():
    """N3 · p2p 里「金额 10000 确认」不得被当验证码。"""
    w = CodeWaiter(10, allowed_open_ids=["ou_fin"])
    assert not w.feed(_msg("金额 10000 确认")), "带文字的金额数字被当成了验证码"
    assert not w.feed(_msg("验证码 482913 收到"))
    assert w.feed(_msg(" 482913 ")), "纯数字（可带首尾空白）必须接受"


def test_N3_looks_like_code_attempt_detects_noise():
    """N3 · 像在报码但格式不对时能被识别（用于回提示，不取值）。"""
    w = CodeWaiter(10, allowed_open_ids=["ou_fin"])
    assert w.looks_like_code_attempt(_msg("金额 10000 确认"))
    assert not w.looks_like_code_attempt(_msg("482913"))
    assert not w.looks_like_code_attempt(_msg("还没有收到"))


def test_N3_intake_hints_instead_of_silent_return(tmp_path):
    """N3 · 等码期间收到"像码但格式不对"的消息，必须回提示而不是静默 return。"""
    from bot.intake_feishu import Intake

    class _Client:
        def send_text(self, *a, **k): pass
        def reply_text(self, *a, **k): pass
        def send_image(self, *a, **k): pass

    led = Ledger(tmp_path / "ledger.jsonl")
    intake = Intake(_settings(), led, _Client(), seen=None)
    w = CodeWaiter(10, allowed_open_ids=["ou_fin"])
    intake.waiters.append(w)

    replies = intake.handle(_msg("金额 10000 确认"))
    assert replies, "格式不对的数字消息应得到提示，不能静默丢弃"
    assert "不像验证码" in replies[0].text, f"提示文案不对：{replies[0].text}"
    assert w.wait(0) is None, "不得把金额当验证码取走"
    assert w in intake.waiters, "等待器应继续等待正确格式的验证码"
