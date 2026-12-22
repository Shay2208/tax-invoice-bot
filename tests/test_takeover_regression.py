r"""接管评审 WP-T1：S1–S8 回归测试。

断言目标是 `docs/接管评审-20261130.md` §1.2 描述的**正确行为**，不是断言当前实现。
所以：程序员合入 WP2 / WP3 / WP7 之前，这里会红；红就是缺陷存在的证明，不是测试写错。
合入后应转绿（S1–S5 ← WP2，S6–S7 ← WP3，S8 ← WP7）。

纪律：
- 纯逻辑。monkeypatch 掉 TaxSession / submit / 下载 / 邮箱，**不启动浏览器、不发请求、不读写 keyring**。
- ledger 一律落 pytest `tmp_path`，不碰项目 `ledger.jsonl`；不读写 `config/settings.yaml`、`data/browser-profile/`。
- 本文件只新增；不改 `bot/`、`runner.py`、现有 `tests/`、任何配置。
- **不加 skip**：评审要求今天就跑出红来证明缺陷。

`import bot.tax_blue / bot.intake_feishu` 都放在**函数内**延迟执行 —— 程序员改代码期间文件可能是改中状态
（语法/缩进都可能是坏的），顶层 import 会让整个文件 collection error，看不清逐条红绿。
"""
from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

import pytest

from bot import config as C
from bot.ledger import Ledger, LedgerError

# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------
ENTITY = {
    "entity_id": "x1",
    "name": "示例物流有限公司",
    "tax_id": "91440400MADEMO0001",
    "username": "u",
    "password_key": "k",
    "is_default": True,
    # D-1 = b：主体必须配财务 open_id，否则 validate_settings 报错（WP3）
    "finance_open_ids": ["ou_fin"],
    "items": ["运输服务"],
    "freight_items": ["运输服务"],
}

GROUP_REQ = (
    "@_user_1 开票\n"
    "主体：示例物流\n"
    "购买方：示例商贸有限公司\n"
    "税号：91110000MA01ABCD1X\n"
    "明细：运输服务|1|10000|9%\n"
    "运输工具种类：公路运输\n车牌：粤C12345\n起运地：珠海\n到达地：深圳\n货物名称：日用品"
)


def _settings(**over) -> dict:
    """合并默认值后的 settings（等同 load_settings 的产物，但不读磁盘）。

    本文件测的是**提交段语义**（S1–S5），需要策略闸放行：
    `allow_real_issue=True`（真开硬闸本身由 tests/test_allow_real_issue_gate.py 守）。
    """
    base = {
        "entities": [dict(ENTITY)],
        "feishu": {
            "allowed_users": ["ou_fin"],
            "user_entity_defaults": {"ou_fin": "x1"},
        },
        "bitable": {"enabled": False},
        "tax": {"allow_real_issue": True},
    }
    base.update(over)
    return C._deep_merge(C.DEFAULTS, base)


def _rec(**over) -> dict:
    """一条可直接入库的 confirmed 记录（金额与明细自洽）。"""
    d = {
        "request_id": "INV-20261130-0001",
        "entity_id": "x1",
        "invoice_type": "general",
        "status": "confirmed",
        "buyer": {"name": "示例商贸有限公司", "tax_id": "91110000MA01ABCD1X"},
        "lines": [{"name": "运输服务", "qty": 1, "price": 10000.0, "tax_rate": 0.09,
                   "amount": 10000.0, "tax": 900.0}],
        "total_ex_tax": 10000.0,
        "total_tax": 900.0,
        "total_with_tax": 10900.0,
    }
    d.update(over)
    return d


def _seed(led: Ledger, **over) -> str:
    rec = led.create(_rec(**over))
    return rec["request_id"]


def _tax_blue():
    """延迟 import：改中版本可能语法坏掉，只让依赖它的用例红，不拖垮整个文件。"""
    from bot import tax_blue
    return tax_blue


def _patch_rpa(monkeypatch, TB, fill=None):
    """把 run_blue_invoice 的外部依赖全部换成假件；返回 Fake 类以便断言"是否真的进了浏览器段"。"""

    class FakeSession:
        instances: list = []

        def __init__(self, *a, **k):
            self.notify = None
            self.page = None
            self.shots: list[str] = []
            FakeSession.instances.append(self)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def ensure_logged_in(self, code_provider=None):
            return SimpleNamespace(ok=True, reason="fake-logged-in", steps=[], screenshot=None)

        def screenshot(self, name: str, **kw) -> str:
            self.shots.append(name)
            return f"C:/fake/{name}.png"

        def delay(self, *a, **k) -> None:
            return None

    FakeSession.instances = []
    monkeypatch.setattr(TB, "TaxSession", FakeSession)
    monkeypatch.setattr(TB, "open_makeout_page", lambda *a, **k: None)
    monkeypatch.setattr(
        TB, "fill_blue_invoice",
        fill or (lambda *a, **k: {"total_with_tax": Decimal("10900.00"),
                                  "total_ex_tax": Decimal("10000.00")}),
    )
    monkeypatch.setattr(TB, "download_invoice_files", lambda *a, **k: {})
    monkeypatch.setattr(TB, "deliver_by_email", lambda *a, **k: {"email": None, "status": "skipped"})
    return FakeSession


# ---------------------------------------------------------------------------
# S1 — SubmitUncertain → needs_manual_check；再次 run 被入口守卫拒绝（WP2）
# ---------------------------------------------------------------------------
def test_S1_submit_uncertain_lands_needs_manual_check_and_blocks_rerun(tmp_path, monkeypatch):
    """S1 · §6-5 提交超时：结果不明必须落 needs_manual_check 且永不再点第二次。

    评审 §1.2(1)：超时 → SubmitUncertain（tax_blue.py:455）→ needs_manual_check（:577-580），
    NO_RETRY_FROM = {issued, delivered, needs_manual_check}（ledger.py:22）在入口拦截（:540-541）。
    """
    TB = _tax_blue()
    led = Ledger(tmp_path / "ledger.jsonl")
    rid = _seed(led)
    _patch_rpa(monkeypatch, TB)

    def boom(*a, **k):
        raise TB.SubmitUncertain("提交后 30000ms 未见 成功/阻断/扫脸 任何结果")

    monkeypatch.setattr(TB, "submit_blue_invoice", boom)

    rec = TB.run_blue_invoice(_settings(), led, rid, dry_run=False, approve=lambda r, s: True)
    assert rec["status"] == "needs_manual_check", f"实际 {rec['status']}（期望 needs_manual_check）"
    assert rec.get("error"), "needs_manual_check 必须带 error 说明"
    assert rec.get("screenshot"), "needs_manual_check 必须带截图路径，否则人工无从核实"

    # 再次 run：必须被入口守卫挡住，不得再碰税局页面（绝不二次点击）
    with pytest.raises(LedgerError):
        TB.run_blue_invoice(_settings(), led, rid, dry_run=False, approve=lambda r, s: True)
    assert led.get(rid)["status"] == "needs_manual_check"


# ---------------------------------------------------------------------------
# S2 — 提交阶段抛非 Submit* 异常（浏览器崩）→ needs_manual_check + 截图（WP2）
# ---------------------------------------------------------------------------
def test_S2_unexpected_exception_after_click_lands_needs_manual_check(tmp_path, monkeypatch):
    """S2 · §6-5 浏览器崩溃：点击后任何非 Submit* 异常都必须兜底成 needs_manual_check。

    评审 §1.2(1)"缺口"：:417 点击之后只有 SubmitBlocked / SubmitUncertain 被捕获，
    所以 `.click()` 超时、循环内 screenshot/_human/cont.click() 抛错、浏览器被关，
    都会让记录**停在 filled** —— 而这张票可能已经开出来了。
    修法①：点击前写 submit_attempted_at；修法②：:572-580 外包一层 except Exception → 尽力截图 → needs_manual_check。
    """
    TB = _tax_blue()
    led = Ledger(tmp_path / "ledger.jsonl")
    rid = _seed(led)
    _patch_rpa(monkeypatch, TB)

    def crash(*a, **k):
        raise RuntimeError("Target page, context or browser has been closed")

    monkeypatch.setattr(TB, "submit_blue_invoice", crash)

    rec = TB.run_blue_invoice(_settings(), led, rid, dry_run=False, approve=lambda r, s: True)
    assert rec["status"] == "needs_manual_check", (
        f"实际 {rec['status']}（期望 needs_manual_check）。落在 filled 意味着可能已开票却无标记/无截图/无恢复命令"
    )
    assert "screenshot" in rec and rec["screenshot"], "兜底路径必须尽力截图（评审修法②）"
    assert rec.get("error"), "needs_manual_check 必须记录异常信息"


# ---------------------------------------------------------------------------
# S3 — approve=False → cancelled 且 submit 调用 0 次；approve=True → 恰好 1 次（WP2 回归）
# ---------------------------------------------------------------------------
def test_S3_approve_gate_zero_or_exactly_one_submit(tmp_path, monkeypatch):
    """S3 · §2.3 提交永不自动重试 + §2.2 提交前强制人工复核。

    评审 §1.1#3：点击在 while 之外（tax_blue.py:417），只点一次 —— 这条行为不能被 WP2 改坏。
    """
    TB = _tax_blue()

    # --- approve=False：取消，且一次都不能提交 ---
    led = Ledger(tmp_path / "ledger-no.jsonl")
    rid = _seed(led)
    _patch_rpa(monkeypatch, TB)
    calls: list = []
    monkeypatch.setattr(TB, "submit_blue_invoice",
                        lambda *a, **k: calls.append(1) or {"invoice_no": "X", "dialog_text": "ok"})

    rec = TB.run_blue_invoice(_settings(), led, rid, dry_run=False, approve=lambda r, s: False)
    assert rec["status"] == "cancelled", f"实际 {rec['status']}（期望 cancelled）"
    assert calls == [], f"复核未通过却调用了 submit_blue_invoice {len(calls)} 次"

    # --- approve=True：恰好一次 ---
    led2 = Ledger(tmp_path / "ledger-yes.jsonl")
    rid2 = _seed(led2)
    calls2: list = []
    monkeypatch.setattr(TB, "submit_blue_invoice",
                        lambda *a, **k: calls2.append(1) or {"invoice_no": "26442000000000000001",
                                                             "dialog_text": "开票成功"})
    rec2 = TB.run_blue_invoice(_settings(), led2, rid2, dry_run=False, approve=lambda r, s: True)
    # W-CAP9 复审④A（确定性）：替身环境下载必失败（files 只含 *_error 键）、邮箱跳过
    # → 必须留 issued + delivery_note（虚记 delivered 会让 deliver 进不去）
    assert rec2["status"] == "issued", f"实际 {rec2['status']}（期望 issued：无真交付产物）"
    assert "交付未完成" in (rec2.get("delivery_note") or "")
    assert len(calls2) == 1, f"submit_blue_invoice 实际调用 {len(calls2)} 次（期望恰好 1 次，绝不重试）"
    assert len(calls2) == 1, f"submit_blue_invoice 实际调用 {len(calls2)} 次（期望恰好 1 次，绝不重试）"


# ---------------------------------------------------------------------------
# S4 — dry-run 从不调用 submit_blue_invoice，状态 filled（WP2 回归）
# ---------------------------------------------------------------------------
def test_S4_dry_run_never_submits_and_stays_filled(tmp_path, monkeypatch):
    """S4 · §6-3 dry-run 未点提交：票面填好即止，绝不触达 submit。

    评审 §1.1#9：dry-run 在 approve/submit 之前返回（tax_blue.py:566-568）。
    """
    TB = _tax_blue()
    led = Ledger(tmp_path / "ledger.jsonl")
    rid = _seed(led)
    _patch_rpa(monkeypatch, TB)
    calls: list = []
    monkeypatch.setattr(TB, "submit_blue_invoice",
                        lambda *a, **k: calls.append(1) or {"invoice_no": "X", "dialog_text": "ok"})

    rec = TB.run_blue_invoice(_settings(), led, rid, dry_run=True, approve=lambda r, s: True)
    assert rec["status"] == "filled", f"实际 {rec['status']}（期望 filled）"
    assert calls == [], f"dry-run 却调用了 submit_blue_invoice {len(calls)} 次"
    assert rec.get("screenshot"), "dry-run 也应留票面截图供人工核对"


# ---------------------------------------------------------------------------
# S5 — 状态机边界：failed / issued / needs_manual_check 各抛 LedgerError；filled 仅 last_dry_run 可重跑
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("status", ["failed", "issued", "needs_manual_check"])
def test_S5_run_rejects_states_that_must_not_touch_portal(tmp_path, monkeypatch, status):
    """S5 · §6-5 状态正确：这些状态重跑必须被入口守卫挡住。

    评审 §1.1#3 / §1.1#7：NO_RETRY_FROM={issued,delivered,needs_manual_check}（ledger.py:22）；
    failed 是终态（ledger.py:20），run 要求 confirmed（tax_blue.py:542-546）。
    """
    TB = _tax_blue()
    led = Ledger(tmp_path / f"ledger-{status}.jsonl")
    rid = _seed(led)
    if status != "confirmed":
        led.update(rid, status=status)
    _patch_rpa(monkeypatch, TB)
    monkeypatch.setattr(TB, "submit_blue_invoice",
                        lambda *a, **k: pytest.fail("不得进入提交段"))

    with pytest.raises(LedgerError):
        TB.run_blue_invoice(_settings(), led, rid, dry_run=False, approve=lambda r, s: True)


def test_S5_filled_reruns_only_with_last_dry_run_marker(tmp_path, monkeypatch):
    """S5 · §1.2(4) dry-run 毒化：filled 必须能重跑，但只有确认是 dry-run 留下的才放行。

    评审 §1.2(4)：dry-run 后停在 filled，同一单既不能再 dry-run 也不能真跑（tax_blue.py:542-546 拒绝），
    "同一单先 dry-run 核对再真开"这个最自然的生产流程走不通。WP2 修法：filled + last_dry_run=true 允许重跑。
    """
    TB = _tax_blue()

    # ① filled 但**没有** last_dry_run 标记（可能票已开出来）→ 必须拒绝
    led = Ledger(tmp_path / "ledger-nodry.jsonl")
    rid = _seed(led)
    led.update(rid, status="filled")
    _patch_rpa(monkeypatch, TB)
    with pytest.raises(LedgerError):
        TB.run_blue_invoice(_settings(), led, rid, dry_run=True, approve=lambda r, s: True)

    # ② filled + last_dry_run=true（明确只是试填过）→ 必须允许重跑
    led2 = Ledger(tmp_path / "ledger-dry.jsonl")
    rid2 = _seed(led2)
    led2.update(rid2, status="filled", last_dry_run=True)
    Fake = _patch_rpa(monkeypatch, TB)
    before = len(Fake.instances)
    out = TB.run_blue_invoice(_settings(), led2, rid2, dry_run=True, approve=lambda r, s: True)
    assert len(Fake.instances) == before + 1, (
        "filled + last_dry_run=true 应被允许重跑（进入会话），实际被入口守卫拒绝了"
    )
    assert out["status"] == "filled"


# ---------------------------------------------------------------------------
# S6 — ApproveWaiter：只认财务，申请人不能自批；空白名单 fail-closed（WP3，D-1=b）
# ---------------------------------------------------------------------------
def test_S6_approve_waiter_only_accepts_finance(tmp_path):
    """S6 · §2.2 提交前强制人工复核（D-1 = b）。

    评审 §1.2(3)：listener.py:95 把 `applicant_open_id` 放进复核白名单 → 申请人自批；
    且 `allowed` 为空时 ApproveWaiter.matches 完全不限制（intake_feishu.py:122-125）→ 该群任何人。
    D-1=b：Y 只认 finance_open_ids（+ feishu.approvers）；主体未配财务 open_id 应在 validate_settings 直接报错。
    本用例固化等待器层面的 fail-closed：空列表 = 拒绝所有人。
    """
    from bot.intake_feishu import ApproveWaiter, Incoming

    finance = ["ou_fin"]
    w = ApproveWaiter("oc_chat", "Y", 10, allowed_open_ids=list(finance))
    assert not w.feed(Incoming("m1", "oc_chat", "group", "Y", "ou_applicant")), \
        "申请人回复 Y 被放行 —— 复核门对非财务失效"
    assert w.feed(Incoming("m2", "oc_chat", "group", "Y", "ou_fin")), "财务回复 Y 必须放行"

    # D-1=b：正常配置下 allowed 不可能为空（validate_settings 报错）。真为空时必须拒绝所有人，不能放行全群。
    w_empty = ApproveWaiter("oc_chat", "Y", 10, allowed_open_ids=[])
    assert not w_empty.feed(Incoming("m3", "oc_chat", "group", "Y", "ou_anyone")), \
        "空白名单放行了任何人的 Y —— 等于复核门不存在"


# ---------------------------------------------------------------------------
# S7 — 「确认」门限申请人或财务；「确认 <单号>」语法；_cancel 鉴权（WP3，D-1=b）
# ---------------------------------------------------------------------------
class _FakeClient:
    def __init__(self):
        self.sent: list = []

    def send_text(self, rid, text, receive_id_type="chat_id"):
        self.sent.append((receive_id_type, rid, text))

    def reply_text(self, mid, text):
        self.sent.append(("reply", mid, text))

    def send_image(self, *a, **k):
        self.sent.append(("image", a, k))

    def send_file(self, *a, **k):
        self.sent.append(("file", a, k))

    def bitable_upsert(self, *a, **k):
        raise AssertionError("bitable disabled, must not be called")


def _intake(tmp_path, monkeypatch):
    from bot.intake_feishu import Intake
    led = Ledger(tmp_path / "ledger.jsonl")
    intake = Intake(_settings(), led, _FakeClient(), seen=None, on_confirmed=lambda rid: None)
    return intake, led


def _group(text, sender="ou_app", mentions=(("@_user_1", "ou_bot", "税务开票机器人"),)):
    from bot.intake_feishu import Incoming
    return Incoming("m-auto", "oc_chat", "group", text, sender, list(mentions))


def _new_msg(text, sender="ou_app", mentions=(("@_user_1", "ou_bot", "税务开票机器人"),)):
    from bot.intake_feishu import Incoming
    return Incoming("m-" + str(abs(hash((text, sender)))), "oc_chat", "group", text, sender, list(mentions))


def test_S7_confirm_with_request_id_and_authorization(tmp_path, monkeypatch):
    """S7 · §6-6（W-CONFIRM-REMOVE 改写）：「确认」不再迁移状态——建单即 confirmed，
    回「确认」只回引导语；_cancel 鉴权不变（D-1=b 在取消路径继续生效）。"""
    intake, led = _intake(tmp_path, monkeypatch)

    replies = intake.handle(_group(GROUP_REQ, sender="ou_app"))
    assert replies, "开票申请应被受理"
    rid = led.list()[0]["request_id"]
    assert led.get(rid)["status"] == "confirmed", "建单即入队（自动 confirmed）"

    # ① 「确认 <单号>」→ 引导语，零迁移、不当新申请
    r2 = intake.handle(_new_msg(f"确认 {rid}", sender="ou_app"))
    assert led.get(rid)["status"] == "confirmed"
    assert len(led.list()) == 1, "「确认 <单号>」不应被当成新的开票申请"
    assert r2 and "不用回确认" in r2[0].text

    # ② 任何人的「确认」都只是引导语（没有状态可迁移，授权语义随迁移一起取消）
    led2 = Ledger(tmp_path / "ledger2.jsonl")
    from bot.intake_feishu import Intake
    intake2 = Intake(_settings(), led2, _FakeClient(), seen=None, on_confirmed=lambda rid: None)
    intake2.handle(_group(GROUP_REQ, sender="ou_app"))
    rid2 = led2.list()[0]["request_id"]
    intake2.handle(_new_msg("确认", sender="ou_other"))
    assert led2.get(rid2)["status"] == "confirmed", "建单即 confirmed，与谁回「确认」无关"

    # ③ _cancel 必须鉴权：非申请人且非财务不能取消
    led3 = Ledger(tmp_path / "ledger3.jsonl")
    intake3 = Intake(_settings(), led3, _FakeClient(), seen=None, on_confirmed=lambda rid: None)
    intake3.handle(_group(GROUP_REQ, sender="ou_app"))
    rid3 = led3.list()[0]["request_id"]
    intake3.handle(_new_msg(f"取消 {rid3}", sender="ou_other"))
    assert led3.get(rid3)["status"] != "cancelled", (
        "非申请人非财务把别人的单取消了 —— _cancel 不校验发起人（评审 §1.2(3)）"
    )
    # 申请人自己取消仍然可以
    intake3.handle(_new_msg(f"取消 {rid3}", sender="ou_app"))
    assert led3.get(rid3)["status"] == "cancelled", "申请人自己取消自己的单必须允许"


# ---------------------------------------------------------------------------
# S8 — 别名映射后摘要显示 name_raw 而非库内名（WP7，尚未开始）
# ---------------------------------------------------------------------------
def test_S8_summary_shows_name_raw_after_alias_mapping(tmp_path, monkeypatch):
    """S8 · 发票内容失实风险：别名映射只用于查库，给用户看的摘要必须回显**原话**。

    评审 §1.2(4)/§2：parser.py:118-126 把 `name` 换成库内名、原话存 `name_raw`；
    但 intake_feishu.py:304 `_summary` 用的是 `ln["name"]` → 用户会看到"积木熊"而不是"大疆Osmo…"，
    而实际入库/开票的项目名是库内名，双方对不上账。

    ⚠ 本用例的别名是**合成数据**，只为验证展示逻辑；评审 §2 明确大疆商品应走税局项目库维护，
      不得用 item_aliases 做异物映射（发票内容失实）。
    """
    from bot.intake_feishu import Intake

    ent = dict(ENTITY)
    ent["item_aliases"] = {"大疆Osmo Pocket4 标准套装": "积木熊"}
    ent["items"] = ["积木熊"]
    ent["item_rates"] = {"积木熊": 0.13}
    s = _settings(entities=[ent])

    led = Ledger(tmp_path / "ledger.jsonl")
    intake = Intake(s, led, _FakeClient(), seen=None, on_confirmed=lambda rid: None)
    msg = ("@_user_1 开票\n主体：示例物流\n购买方：西安示例科技有限公司\n"
           "税号：91610131MADEMO002\n明细：大疆Osmo Pocket4 标准套装|30|2570|13%")
    replies = intake.handle(_group(msg))
    assert replies, "应受理"
    text = replies[0].text
    assert "大疆Osmo Pocket4 标准套装" in text, (
        f"摘要没回显原话（name_raw）。实际摘要里出现的是库内名，双方对不上账：\n{text}"
    )
    # 库内名只应出现在"查库"这一层，不该出现在给人看的摘要里
    assert "积木熊" not in text, f"摘要显示了库内名（发票内容失实风险）：\n{text}"


# ===========================================================================
# S11–S14：D1 / D4 / N3 修复的回归（第三轮）
# ---------------------------------------------------------------------------
# 这三条缺陷是**测试 Bot 在 WP1–WP3 diff 评审里手工验出来的**（见
# docs/测试计划-20261130.md "WP1–WP3 diff 评审" §B），本组用例把手工复核固化成自动化：
#
#   S11 ← D1  runner.py:218 cmd_reset 调 transition()，对 failed/filled 必崩
#   S12 ← D2  cmd_resolve 三路径 + 非法输入，此前零覆盖
#   S13 ← D4  needs_manual_check 不在 STATUS_ORDER，stage_index=-1 使回退检查失效
#   S14 ← N3  CODE_RE 用 re.search，p2p 里"金额 10000 确认"被当短信码
#
# 断言的是**修后正确行为**，所以修复合入前会红 —— 红即缺陷存在的证明。
# 纯逻辑：tmp_path 隔离 ledger，monkeypatch 掉 keyring / 飞书 / 浏览器 / 多维表。
# ===========================================================================


def _cli_args(**kw):
    """伪造 argparse.Namespace，喂给 runner.cmd_resolve / cmd_reset。"""
    base = {"request_id": None, "issued": None, "cancelled": False,
            "failed": False, "note": None, "settings": None}
    base.update(kw)
    return SimpleNamespace(**base)


def _patch_runner(monkeypatch, led, settings=None):
    """把 runner 的 `_ledger_and_settings` 换成返回 tmp_path 台账的假件。

    这样能直接调真实的 cmd_reset / cmd_resolve 实现，而完全不碰
    config/settings.yaml、不连飞书、不写 keyring。
    """
    import runner

    def fake_ledger_and_settings(args):
        return (settings or _settings()), led

    monkeypatch.setattr(runner, "_ledger_and_settings", fake_ledger_and_settings)
    return runner


def _patch_bitable(monkeypatch):
    """cmd_resolve 末尾会尝试同步多维表；这里让它静默跳过（不是被测行为）。"""
    import bot.bitable_sync as BS
    import bot.feishu_client as FC

    class _NoClient:
        def __init__(self, *a, **k):
            raise RuntimeError("feishu client disabled in test")

    monkeypatch.setattr(FC, "FeishuClient", _NoClient)
    monkeypatch.setattr(BS, "BitableSync", lambda *a, **k: SimpleNamespace(sync=lambda *x, **y: None))


def _mk_status(tmp_path, status: str, name: str = "ledger.jsonl") -> tuple[Ledger, str]:
    """造一条处于指定状态的台账记录（绕开 transition 的合法性检查，只为摆状态）。"""
    led = Ledger(tmp_path / name)
    rid = "INV-20261130-0001"
    led.create(_rec(request_id=rid))
    if status == "filled":
        led.transition(rid, "filled")
    elif status != "confirmed":
        led.update(rid, status=status)
    return led, rid


# ---------------------------------------------------------------------------
# S11 — reset 三条路径（D1）
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("status", ["failed", "filled", "needs_manual_check"])
def test_S11_reset_reaches_parsed_from_dead_states(tmp_path, monkeypatch, status):
    """S11 · D1：`runner.py reset` 必须能把 failed / filled / needs_manual_check 退回 parsed。

    评审 §5 首条高危项要求"有恢复命令"。原实现 runner.py:218 调 `led.transition(..., "parsed")`，
    而 transition 禁止回退（failed 命中 DEAD_TERMINAL、filled 命中 stage_index 检查）
    → 抛裸 traceback、rc=1、状态不变。专为此写的 `Ledger.reset()`（bot/ledger.py:170）
    当时全仓库 0 个调用方。

    对应：方案 §6-5（故障后"状态正确"）、评审 §5 高危"提交后无恢复命令"。
    """
    led, rid = _mk_status(tmp_path, status, f"ledger-{status}.jsonl")
    runner = _patch_runner(monkeypatch, led)
    _patch_bitable(monkeypatch)

    rc = runner.cmd_reset(_cli_args(request_id=rid))
    assert rc == 0, f"reset 从 {status} 返回 rc={rc}（期望 0）"
    new_status = led.get(rid)["status"]
    # W-CONFIRM-REMOVE：reset → parsed 后自动转 confirmed 续跑（无确认环节）
    assert new_status in ("parsed", "confirmed"), \
        f"reset 后状态是 {new_status}（期望 parsed 或自动 confirmed）"


def test_S11_reset_is_idempotent_on_parsed(tmp_path, monkeypatch):
    """S11 · D1：对已是 parsed 的单重复 reset 应幂等成功（rc=0），而不是报错。

    幂等性要求见方案 §2.7（台账幂等）与 AGENTS.md「环境幂等」：健康的就别动。
    """
    led, rid = _mk_status(tmp_path, "parsed")
    runner = _patch_runner(monkeypatch, led)
    _patch_bitable(monkeypatch)

    assert runner.cmd_reset(_cli_args(request_id=rid)) == 0
    assert led.get(rid)["status"] == "parsed"
    # 再来一次也必须 0
    assert runner.cmd_reset(_cli_args(request_id=rid)) == 0


def test_S11_reset_refuses_issued_or_delivered(tmp_path, monkeypatch):
    """S11 · D1：票已开出（issued/delivered）绝不允许 reset —— 只能红冲，不能当没开过。

    对应方案 §2.3（票已生效）、§4.3（红冲），评审 §5。
    """
    for status in ("issued", "delivered"):
        led, rid = _mk_status(tmp_path, status, f"ledger-{status}.jsonl")
        runner = _patch_runner(monkeypatch, led)
        _patch_bitable(monkeypatch)
        rc = runner.cmd_reset(_cli_args(request_id=rid))
        assert rc != 0, f"{status} 竟然被 reset 成功了（rc={rc}）"
        assert led.get(rid)["status"] == status, f"{status} 的状态被改成了 {led.get(rid)['status']}"


# ---------------------------------------------------------------------------
# S12 — resolve 三条路径 + 非法输入（D2：此前零测试）
# ---------------------------------------------------------------------------
def test_S12_resolve_issued_sets_invoice_no(tmp_path, monkeypatch):
    """S12 · D2：`resolve --issued <号>` → issued 且记录 invoice_no。

    这是 needs_manual_check 的**主路径**：人工到税局「全量发票查询」查到票已开出。
    对应方案 §6-5。原实现行为正确但零测试守护。
    """
    led, rid = _mk_status(tmp_path, "needs_manual_check")
    runner = _patch_runner(monkeypatch, led)
    _patch_bitable(monkeypatch)

    inv = "26442000000000000001"
    assert runner.cmd_resolve(_cli_args(request_id=rid, issued=inv)) == 0
    rec = led.get(rid)
    assert rec["status"] == "issued", f"实际 {rec['status']}"
    assert rec.get("invoice_no") == inv, f"invoice_no 实际 {rec.get('invoice_no')!r}"


def test_S12_resolve_cancelled_and_failed(tmp_path, monkeypatch):
    """S12 · D2：`--cancelled` → cancelled；`--failed --note` → failed 且 error 含 note。

    三条路径对应三种真实结论：已开出 / 未开出作废 / 未开出留痕。
    """
    # --cancelled
    led, rid = _mk_status(tmp_path, "needs_manual_check", "l1.jsonl")
    runner = _patch_runner(monkeypatch, led)
    _patch_bitable(monkeypatch)
    assert runner.cmd_resolve(_cli_args(request_id=rid, cancelled=True)) == 0
    assert led.get(rid)["status"] == "cancelled"

    # --failed --note
    led2, rid2 = _mk_status(tmp_path, "needs_manual_check", "l2.jsonl")
    runner2 = _patch_runner(monkeypatch, led2)
    _patch_bitable(monkeypatch)
    note = "税局无此单，重填重开"
    assert runner2.cmd_resolve(_cli_args(request_id=rid2, failed=True, note=note)) == 0
    rec = led2.get(rid2)
    assert rec["status"] == "failed"
    assert note in (rec.get("error") or ""), f"error 没含 note：{rec.get('error')!r}"


def test_S12_resolve_rejects_bad_input_without_raising(tmp_path, monkeypatch):
    """S12 · D2：非法输入必须返回非零 rc 并给出提示，**不能抛裸异常**。

    非法输入四种：无来源状态（parsed 不需要 resolve）、一个都没给、给了两个、--issued 空号。
    裸 traceback 对操作员等于不可用（评审 §1.2 反复强调的"体验"问题）。
    """
    # ① 源状态不是 needs_manual_check / filled
    led, rid = _mk_status(tmp_path, "parsed", "l1.jsonl")
    runner = _patch_runner(monkeypatch, led)
    _patch_bitable(monkeypatch)
    rc = runner.cmd_resolve(_cli_args(request_id=rid, cancelled=True))
    assert rc != 0, "parsed 状态不该被 resolve"
    assert led.get(rid)["status"] == "parsed"

    # ② 一个都没指定
    led2, rid2 = _mk_status(tmp_path, "needs_manual_check", "l2.jsonl")
    runner2 = _patch_runner(monkeypatch, led2)
    _patch_bitable(monkeypatch)
    assert runner2.cmd_resolve(_cli_args(request_id=rid2)) != 0
    assert led2.get(rid2)["status"] == "needs_manual_check"

    # ③ 同时给两个（互斥）
    led3, rid3 = _mk_status(tmp_path, "needs_manual_check", "l3.jsonl")
    runner3 = _patch_runner(monkeypatch, led3)
    _patch_bitable(monkeypatch)
    assert runner3.cmd_resolve(_cli_args(request_id=rid3, issued="123", cancelled=True)) != 0
    assert led3.get(rid3)["status"] == "needs_manual_check"

    # ④ --issued 空号
    led4, rid4 = _mk_status(tmp_path, "needs_manual_check", "l4.jsonl")
    runner4 = _patch_runner(monkeypatch, led4)
    _patch_bitable(monkeypatch)
    assert runner4.cmd_resolve(_cli_args(request_id=rid4, issued="   ")) != 0
    assert led4.get(rid4)["status"] == "needs_manual_check"


def test_S12_resolve_works_from_filled(tmp_path, monkeypatch):
    """S12 · D2：filled 也是 resolve 的合法源状态（dry-run 后的常态 + 正式流程异常残留）。"""
    led, rid = _mk_status(tmp_path, "filled")
    runner = _patch_runner(monkeypatch, led)
    _patch_bitable(monkeypatch)
    assert runner.cmd_resolve(_cli_args(request_id=rid, issued="26442000000000000002")) == 0
    assert led.get(rid)["status"] == "issued"


# ---------------------------------------------------------------------------
# S13 — needs_manual_check 转移白名单（D4）
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("target", ["pending", "parsed", "confirmed", "filled", "delivered"])
def test_S13_needs_manual_check_rejects_main_chain_targets(tmp_path, target):
    """S13 · D4：`needs_manual_check` 只能去 issued / cancelled / failed，不能回主链。

    缺陷：`needs_manual_check` 不在 `STATUS_ORDER`，`stage_index()` 返回 -1，
    于是 bot/ledger.py 的回退检查 `stage_index(frm) >= 0` 整条失效 —— 实测可岔到全部 8 个状态。
    危险面：一张"可能已开票"的单被悄悄改回 parsed 重开，正是评审 §5 首条高危场景
    （票已开出但台账以为没开）。方案 §2.3「结果不明 → 绝不重试」要求这条路径关死。

    今天这里会红（全部 ALLOWED）。
    """
    led, rid = _mk_status(tmp_path, "needs_manual_check", f"l-{target}.jsonl")
    with pytest.raises(LedgerError):
        led.transition(rid, target, invoice_no="26442000000000000001" if target == "delivered" else None)


@pytest.mark.parametrize("target", ["issued", "cancelled", "failed"])
def test_S13_needs_manual_check_allows_resolve_targets(tmp_path, target):
    """S13 · D4：人工核实后的三条出口必须放行 —— 这是 `runner.py resolve` 的底层依赖，
    堵过头会把 D1/D2 的恢复通道一起堵死。

    对应方案 §6-5、§4.2 步骤 6「结果不明即停 → 人工核实后再续跑或红冲」。
    """
    led, rid = _mk_status(tmp_path, "needs_manual_check", f"l-ok-{target}.jsonl")
    kw = {"invoice_no": "26442000000000000001"} if target == "issued" else (
        {"error": "人工 resolve: x"} if target == "failed" else {})
    rec = led.transition(rid, target, **kw)
    assert rec["status"] == target


def test_S13_main_chain_still_protected(tmp_path):
    """S13 · D4 回归：给 needs_manual_check 加白名单，不能顺带放松主链回退。

    filled → parsed/confirmed/pending 必须继续被拦（原 stage_index 检查的职责）。
    """
    led, rid = _mk_status(tmp_path, "filled")
    for target in ("pending", "parsed", "confirmed"):
        with pytest.raises(LedgerError):
            led.transition(rid, target)


# ---------------------------------------------------------------------------
# S14 — CodeWaiter 格式门（N3）
# ---------------------------------------------------------------------------
def test_S14_code_waiter_requires_bare_digits(tmp_path):
    """S14 · N3：验证码必须**独占整行**，聊天里带金额的句子不能被当成码。

    缺陷：`CODE_RE`（bot/intake_feishu.py:21）用 `re.search`，p2p 里财务回
    「金额 10000 确认」会被抓成验证码 10000 → 拿错码去登录，浪费一次机会、
    可能触发验证码锁定（评审 §1.2(3) 低危项）。

    注意 CodeWaiter 已限 p2p（WP3），本用例只针对**格式**这一半。
    """
    from bot.intake_feishu import CodeWaiter, Incoming

    def feed(text: str, sender: str = "ou_fin") -> bool:
        w = CodeWaiter(10, allowed_open_ids=["ou_fin"])
        return w.feed(Incoming("m", "oc_p2p", "p2p", text, sender))

    # 不该命中：数字嵌在句子里
    assert not feed("金额 10000 确认"), "「金额 10000 确认」被当成了验证码"
    assert not feed("验证码是 123456 收到"), "带前后文的验证码不该命中（应由 system-msg 说明后单独回）"
    assert not feed("确认")
    assert not feed("还没有收到")

    # 该命中：纯数字（允许首尾空白）
    for ok in ("123456", " 123456 ", "1234", "12345678", "\t123456\n"):
        assert feed(ok), f"{ok!r} 应被识别为验证码"


def test_S14_handle_hints_instead_of_silent_return(tmp_path, monkeypatch):
    """S14 · N3：命中等待器但格式不对时，必须给提示，不能静默吞掉用户消息。

    缺陷：`Intake.handle` 命中 waiter 就 `return`（bot/intake_feishu.py:219-224），
    财务发的句子既没被当码、也没收到任何反馈 —— 用户以为机器人死了。
    """
    from bot.intake_feishu import CodeWaiter, Incoming

    intake, led = _intake(tmp_path, monkeypatch)
    w = CodeWaiter(10, allowed_open_ids=["ou_fin"])
    intake.waiters.append(w)

    replies = intake.handle(Incoming("m-1", "oc_p2p", "p2p", "金额 10000 确认", "ou_fin"))
    assert replies, "带数字的 p2p 消息被静默吞掉了，用户收不到任何反馈"
    text = "".join(r.text for r in replies)
    assert "验证码" in text, f"提示里应说明验证码格式，实际：{text!r}"
    # 等待器仍在等（没被错码消费掉）
    assert w in intake.waiters, "等待器被错误地消费了"


# ===========================================================================
# S15 — 进程探测绝不能杀掉被探测的进程（2026-11-30 严重缺陷）
# ---------------------------------------------------------------------------
# 背景：`bot/tax_session.py::_pid_alive` 原用 `os.kill(pid, 0)` 做存在性探测。
# 但 **Windows 上 `os.kill(pid, sig)` 对任何非 CTRL_C_EVENT/CTRL_BREAK_EVENT 的 sig
# 都是 `TerminateProcess`，退出码 = sig**。所以 `os.kill(pid, 0)` 不是探测，
# 是把目标进程杀掉并返回。
#
# 后果链：
#   1. `tests/test_wp6_keepalive.py:111` 把 pytest 自己的 pid 写进锁
#      → `acquire_profile_lock` → `_pid_alive(自己的 pid)` → **pytest 自杀，退出码 0**
#      → 程序员报的"WP6 123 条逐条跑全绿"是假绿（进程在第 2 条就被杀）
#   2. 生产：另一实例持锁时，`acquire_profile_lock` 会**杀掉那个实例**，
#      然后返回"活着"——比"误判占用"严重得多
#
# 对应：评审 §5 首条（多进程/多窗口安全）、§2① 方案 C 的 profile 锁设计。
#
# ⚠ 这条测试**必须能跑完**：若 `_pid_alive` 仍在杀进程，跑它可以自杀（这是缺陷的证明）。
#    修复前只跑这一条：pytest tests/test_takeover_regression.py -k S15 -v
# ===========================================================================


def test_S15_pid_alive_never_kills_probed_process(tmp_path):
    """S15 · 评审 §5：`_pid_alive` 必须**非破坏性**地探测，绝不能杀掉被探测的进程。

    Windows 上 `os.kill(pid, 0)` = `TerminateProcess(pid, 0)`。用它探测一个活进程
    等于杀掉它 —— 本用例用一个真实子进程当靶子，探测后必须**仍然活着**。

    靶子用 `subprocess.DEVNULL` 而不是 pipe：受限模式下管道捕获会 EPERM。
    """
    import subprocess
    import sys

    from bot.tax_session import _pid_alive

    # 起一个真实子进程（不捕获其输出，避免受限模式 EPERM）
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        # 等它真的起来（避免 pid 尚未就绪的竞态）
        import time as _t
        deadline = _t.time() + 5
        while child.poll() is not None and _t.time() < deadline:
            _t.sleep(0.05)
        assert child.poll() is None, "靶子进程没起来，测试前提不成立"

        alive = _pid_alive(child.pid)
        assert alive is True, f"_pid_alive({child.pid}) 返回 {alive}（期望 True，子进程应存活）"

        # 核心断言：探测之后子进程必须还活着
        still = child.poll()
        assert still is None, (
            f"探测后子进程已退出（returncode={still}）—— `_pid_alive` 把被探测的进程杀掉了。"
            f"Windows 上 os.kill(pid, 0) 是 TerminateProcess，不是存在性探测"
        )
    finally:
        child.kill()
        child.wait(timeout=10)


def test_S15_pid_alive_windows_path_never_calls_os_kill(monkeypatch):
    """S15 · 评审 §5：Windows 分支绝不能调用 `os.kill`。

    用 monkeypatch 把 `os.kill` 换成"一调用就 fail"，再探测**当前进程自己**：
    非破坏性实现会走 `OpenProcess` 并返回 True；破坏性实现会触发 fail（或直接自杀）。
    探自己是最强靶子——若实现仍在杀，这条测试会杀死 pytest 自身，红得不能再红。
    """
    import os
    import sys

    from bot.tax_session import _pid_alive

    def _boom(*a, **k):
        raise AssertionError(
            "`_pid_alive` 调用了 os.kill —— 在 Windows 上这是 TerminateProcess，会把被探测的进程杀掉"
        )

    if sys.platform == "win32":
        monkeypatch.setattr(os, "kill", _boom)

    assert _pid_alive(os.getpid()) is True, "探测当前进程应返回 True（本进程显然活着）"
    # 能走到这一行就证明：既没触发 _boom，也没把自己杀掉
