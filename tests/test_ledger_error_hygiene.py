"""D-LEDGER-1 回归：台账 error 残留卫生。

真机现象（R3 第九轮 dry-run 成功后）：状态行「状态: filled  错误: FillError: 票面不含税合计
0.06 ≠ 请求 1.0」——错误是**第八轮**的残留。`Ledger.reset()` 与 `transition(..., "filled")`
都不清 `error`，成功记录顶上挂着上一轮的旧错误，财务看台账/多维表镜像会被误导。

契约（修复 commit 内）：
  (a) failed(error=X) → reset → error 为空；→ confirm → 仍为空
  (b) failed(error=X) → transition(filled, screenshot=S) → error 为空、screenshot=S
      （screenshot 新值覆盖，与 `tax_blue.py:783-784` filled 路径传 screenshot 一致）
  (c) transition(failed, error=Y) → 保留 Y；transition(needs_manual_check, error=Z) → 保留 Z；
      cancelled（无 error 传入）→ 清；cancelled(error=W) → 保留 W
  (d) resolve 路径走 transition（`runner.py cmd_resolve` :184/:188/:194），同被覆盖，单测 transition 即可

不碰 data/，临时 ledger 文件放 pytest tmp_path。
"""
from __future__ import annotations

import pytest

from bot.ledger import Ledger


def _mk_failed(tmp_path, error="FillError: 票面不含税合计 0.06 ≠ 请求 1.0"):
    led = Ledger(tmp_path / "ledger.jsonl")
    rid = led.next_request_id()
    led.create({"request_id": rid, "entity_id": "x1", "invoice_type": "general",
                "status": "pending",
                "buyer": {"name": "示例商贸有限公司", "tax_id": "91110000MA01ABCD1X"},
                "lines": [{"name": "运输服务", "qty": 1, "price": 1.0, "tax_rate": 0.06}],
                "total_ex_tax": 1.0, "total_tax": 0.06, "total_with_tax": 1.06})
    led.transition(rid, "parsed")
    led.transition(rid, "confirmed")
    led.transition(rid, "failed", error=error, screenshot="<shot:fill-failed>")
    return led, rid


# ---------------------------------------------------------------------------
# (a) reset 清 error；后续 confirm 不复活
# ---------------------------------------------------------------------------
def test_reset_and_confirm_clear_stale_error(tmp_path):
    led, rid = _mk_failed(tmp_path)
    rec = led.reset(rid)
    assert rec["status"] == "parsed"
    assert not rec.get("error"), f"reset 后 error 必须清空，实际 {rec.get('error')}"

    rec = led.transition(rid, "confirmed")
    assert not rec.get("error"), f"confirm 后 error 仍须为空，实际 {rec.get('error')}"


# ---------------------------------------------------------------------------
# (b) failed → filled：error 清空、screenshot 被新值覆盖
# ---------------------------------------------------------------------------
def test_filled_transition_clears_error_and_overwrites_screenshot(tmp_path):
    led, rid = _mk_failed(tmp_path)
    rec = led.reset(rid)
    rec = led.transition(rid, "confirmed")
    rec = led.transition(rid, "filled", screenshot="<shot:filled>")
    assert not rec.get("error"), f"filled 后 error 必须清空，实际 {rec.get('error')}"
    assert rec["screenshot"] == "<shot:filled>", "screenshot 应被新值覆盖"


# ---------------------------------------------------------------------------
# (c) failed / needs_manual_check 保留传入 error；cancelled 分「传了/没传」
# ---------------------------------------------------------------------------
def test_error_states_keep_their_error(tmp_path):
    led, rid = _mk_failed(tmp_path)
    rec = led.reset(rid)
    rec = led.transition(rid, "confirmed")

    rec = led.transition(rid, "failed", error="Y: 新失败")
    assert rec["error"] == "Y: 新失败", "failed 的 error 由调用方传入，不得清掉"

    rec = led.reset(rid)
    rec = led.transition(rid, "confirmed")
    rec = led.transition(rid, "needs_manual_check", error="Z: 提交后结果未知")
    assert rec["error"] == "Z: 提交后结果未知", "needs_manual_check 的 error 必须保留"

    # cancelled：没传 error → 清残留；传了 → 保留（failed 是死终态，先 reset 重走）
    led2, rid2 = _mk_failed(tmp_path / "l2")
    led2.reset(rid2)
    led2.transition(rid2, "confirmed")
    rec = led2.transition(rid2, "cancelled", note="人工核实：未开票，作废")
    assert not rec.get("error"), f"cancelled（无 error）应清残留，实际 {rec.get('error')}"

    led3, rid3 = _mk_failed(tmp_path / "l3")
    led3.reset(rid3)
    led3.transition(rid3, "confirmed")
    rec = led3.transition(rid3, "cancelled", note="作废", error="W: 财务拒绝")
    assert rec["error"] == "W: 财务拒绝", "cancelled 传入的 error 必须保留"


# ---------------------------------------------------------------------------
# D-LEDGER-1b（测试 d05e4f9 退回的两处）
# ---------------------------------------------------------------------------

ENTITY = {"entity_id": "x1", "name": "示例物流有限公司"}


def test_bitable_fields_include_error_key_when_cleared():
    """镜像清格：error=None 时载荷必须含「错误信息」=""（PUT 增量语义下缺键=旧值残留）。"""
    from bot.bitable_sync import record_to_fields

    rec = {"request_id": "INV-X", "status": "filled", "buyer": {"name": "B", "tax_id": "T"},
           "lines": [{"name": "运输服务", "qty": 1, "price": 1.0, "tax_rate": 0.06}],
           "total_ex_tax": 1.0, "total_tax": 0.06, "total_with_tax": 1.06,
           "error": None}

    fields = record_to_fields(rec, ENTITY)
    assert "错误信息" in fields, "error=None 时「错误信息」被过滤掉 → PUT 增量语义下旧错误残留"
    assert fields["错误信息"] == "", f"应显式发空串清格，实际 {fields['错误信息']!r}"

    # 对照：有错误时正常写入（不被豁免逻辑改坏）
    rec["error"] = "FillError: 票面不含税合计 0.06 ≠ 请求 1.0"
    fields = record_to_fields(rec, ENTITY)
    assert fields["错误信息"] == "FillError: 票面不含税合计 0.06 ≠ 请求 1.0"


def test_reset_clears_login_steps(tmp_path):
    """failed 轮的 login_steps 在 reset 后不得残留在成功记录上（d05e4f9 (c) 项发现）。"""
    led, rid = _mk_failed(tmp_path / "ls")
    led.update(rid, login_steps=["step1", "step2"])   # 模拟 failed 轮写入的登录步骤
    led.reset(rid)
    led.transition(rid, "confirmed")
    rec = led.transition(rid, "filled")
    assert not rec.get("login_steps"), f"reset 后 login_steps 必须清空，实际 {rec.get('login_steps')}"
