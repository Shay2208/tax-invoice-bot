"""W10 回归：确认/取消支持短单号（docs/短单号方案-20261202.md，用户 12-02 11:57 需求）。

规则：短号 = 完整单号尾段流水，显示 3 位补零（001/002）；输入 \\d{1,4} 按整数匹配
（2/02/002 等价）；解析范围 = 同会话（chat_id）+ 状态集合（确认 {parsed}、取消非终态）
——跨天残留其他状态不误报撞车。完整单号照旧；归属校验/D-1 鉴权/transition 一行不改。
文案统一「申请单号 002（INV-…）」（「单号」一词是模板订单号 ref_no，不混用）。

T1–T8 修前验红；守门（完整单号/鉴权/不带单号唯一确认）由 S7 与 test_intake_feishu 继续覆盖。
"""
from __future__ import annotations

import pytest

from bot.intake_feishu import Incoming, Intake
from bot.ledger import Ledger

ENTITY = {"entity_id": "x1", "name": "示例物流有限公司",
          "tax_id": "91440400MADEMO0001", "username": "u", "password_key": "k",
          "is_default": True, "items": ["运输服务"], "finance_open_ids": ["ou_fin"],
          "aliases": ["示例物流"]}
SETTINGS = None   # 每用例用 DEFAULTS 合并（allow_real_issue 默认 False 即可）


class FakeClient:
    def __init__(self):
        self.sent: list = []

    def send_text(self, rid, text, receive_id_type="chat_id"):
        self.sent.append((receive_id_type, rid, text))

    def reply_text(self, mid, text):
        self.sent.append(("reply", mid, text))

    def send_image(self, *a, **k):
        pass

    def send_file(self, *a, **k):
        pass

    def bitable_upsert(self, *a, **k):
        raise AssertionError("bitable disabled, must not be called")


def _intake(tmp_path):
    from bot import config as C
    from bot.intake_feishu import Intake
    s = C._deep_merge(C.DEFAULTS, {
        "entities": [ENTITY],
        "feishu": {"allowed_users": ["ou_fin"], "approvers": ["ou_fin"],
                   # W-CONFIRM-REMOVE：本文件测的是短号解析/鉴权本身——确认环节的
                   # 短号路由只在回滚态（confirm_required=true）活着，故按回滚态搭环境
                   "confirm_required": True},
        "bitable": {"enabled": False},
    })
    led = Ledger(tmp_path / "ledger.jsonl")
    return Intake(s, led, FakeClient(), seen=None, on_confirmed=lambda rid: None), led


def _group(text, sender="ou_app", chat="oc_chat"):
    return Incoming("m-" + str(abs(hash((text, sender, chat)))), chat, "group",
                    text, sender, [("@_user_1", "ou_bot", "税务开票机器人")])


def _mk_request(intake, rid_seq, chat="oc_chat", status="parsed", day="20261202",
                applicant="ou_app"):
    """直接在 ledger 造一条指定流水号的申请（绕过 parser，聚焦解析/鉴权）。"""
    rid = f"INV-{day}-{rid_seq:04d}"
    intake.ledger.create({"request_id": rid, "entity_id": "x1", "invoice_type": "general",
                          "status": "pending",
                          "buyer": {"name": "示例商贸有限公司", "tax_id": "91110000MA01ABCD1X"},
                          "lines": [{"name": "运输服务", "qty": 1, "price": 100.0, "tax_rate": 0.09}],
                          "total_ex_tax": 100.0, "total_tax": 9.0, "total_with_tax": 109.0,
                          "chat_id": chat, "source": "群聊", "applicant_open_id": applicant})
    intake.ledger.transition(rid, "parsed")
    if status != "parsed":
        intake.ledger.transition(rid, status)
    return rid


def texts(replies):
    """handle 返回的 Reply 列表 → 文本拼接（Intake 不自行发送）。"""
    return "\n".join(r.text for r in replies)


# ---- T1 确认短号 ------------------------------------------------------------

def test_confirm_by_short_id(tmp_path):
    intake, led = _intake(tmp_path)
    rid = _mk_request(intake, 2)          # INV-20261202-0002 → 002
    confirmed: list = []
    intake.on_confirmed = confirmed.append
    replies = intake.handle(_group("@_user_1 确认 002", sender="ou_fin"))
    assert led.get(rid)["status"] == "confirmed", f"短号确认应落到 confirmed，实际 {texts(replies)}"
    assert confirmed == [rid], "on_confirmed 被调一次且带完整单号"
    assert "已确认" in texts(replies) and "002" in texts(replies)


# ---- T8 三种写法等价 ---------------------------------------------------------

@pytest.mark.parametrize("token", ["2", "02", "002"])
def test_short_id_integer_matching(tmp_path, token):
    intake, led = _intake(tmp_path)
    rid = _mk_request(intake, 2)
    intake.handle(_group(f"@_user_1 确认 {token}", sender="ou_fin"))
    assert led.get(rid)["status"] == "confirmed", f"确认 {token} 应与 002 等价"


# ---- T2 取消短号 --------------------------------------------------------------

def test_cancel_by_short_id(tmp_path):
    intake, led = _intake(tmp_path)
    rid = _mk_request(intake, 1)
    intake.handle(_group("@_user_1 取消 001", sender="ou_fin"))
    rec = led.get(rid)
    assert rec["status"] == "cancelled" and "用户取消" in (rec.get("note") or ""), \
        f"短号取消应 cancelled 且带操作人，实际 {rec.get('status')}/{rec.get('note')}"


# ---- T3 0 条兜底 --------------------------------------------------------------

def test_confirm_short_id_no_match(tmp_path):
    intake, led = _intake(tmp_path)
    _mk_request(intake, 1)                       # 001 存在，但确认的是 002
    replies = intake.handle(_group("@_user_1 确认 002", sender="ou_fin"))
    assert "没有申请单号 002" in texts(replies), texts(replies)
    assert led.list(status="parsed"), "不该误改记录"


# ---- T4 >1 条兜底（跨天同流水同状态复现）----------------------------------------

def test_confirm_short_id_ambiguous(tmp_path):
    intake, led = _intake(tmp_path)
    _mk_request(intake, 1, day="20261201")       # 昨天的 001（还是 parsed）
    _mk_request(intake, 1)                       # 今天的 001
    replies = intake.handle(_group("@_user_1 确认 001", sender="ou_fin"))
    assert "多个申请单号 001" in texts(replies) and "完整单号" in texts(replies), texts(replies)
    assert led.list(status="confirmed") == [], "撞车兜底不得误改任何记录"


# ---- T4' 取消撞车兜底（跨天 cancelled 不算撞车：解析范围带状态集合）---------------

def test_cancel_short_id_ignores_terminal_residue(tmp_path):
    intake, led = _intake(tmp_path)
    _mk_request(intake, 1, day="20261201", status="cancelled")   # 昨天已取消的 001
    rid = _mk_request(intake, 1)                                  # 今天待确认的 001
    intake.handle(_group("@_user_1 取消 001", sender="ou_fin"))
    assert led.get(rid)["status"] == "cancelled", "昨天的 cancelled 残留不应触发撞车兜底"


# ---- T5 卡片短号+完整 ---------------------------------------------------------

def test_card_shows_short_and_full_id(tmp_path):
    intake, led = _intake(tmp_path)
    replies = intake.handle(_group(
        "@_user_1 开票\n购买方：示例商贸有限公司\n税号：91110000MA01ABCD1X\n"
        "明细：运输服务|1|100|9%"))
    text = replies[0].text
    rid = led.list(status="parsed")[0]["request_id"]   # 日期取台账实际值（跨天不硬编码）
    assert f"申请单号：{Intake.short_id(rid)}（{rid}）" in text, f"卡片要短号+完整：{text}"
    assert f"取消 {Intake.short_id(rid)}" in text, "卡片撤销提示用短号"


# ---- T6 状态列表短号 ----------------------------------------------------------

def test_status_lists_short_id(tmp_path):
    intake, led = _intake(tmp_path)
    rid = _mk_request(intake, 3)
    replies = intake.handle(_group("@_user_1 状态"))
    text = texts(replies)
    assert f"{Intake.short_id(rid)}  {rid}" in text, f"状态列表要短号+完整：{text}"


# ---- T7 别群短号看不到（同会话过滤）---------------------------------------------

def test_short_id_from_other_chat_not_resolved(tmp_path):
    intake, led = _intake(tmp_path)
    _mk_request(intake, 2, chat="oc_other")      # 别群的 002
    replies = intake.handle(_group("@_user_1 确认 002", sender="ou_fin"))   # 本群没有 002
    assert "没有申请单号 002" in texts(replies), f"跨群短号必须不可见：{texts(replies)}"


# ---- 守门：完整单号照旧 --------------------------------------------------------

def test_full_id_still_works(tmp_path):
    intake, led = _intake(tmp_path)
    rid = _mk_request(intake, 2)
    intake.handle(_group(f"@_user_1 确认 {rid}", sender="ou_fin"))
    assert led.get(rid)["status"] == "confirmed", "完整单号路径必须照旧（A3）"


# ---- W10 真机首验（12-03 11:23）：「确认」与单号连写也要认 --------------------------

def test_confirm_short_id_no_space(tmp_path):
    """① 确认001 连写 → 确认成功（正则 \\s* 允许零空白）。"""
    intake, led = _intake(tmp_path)
    rid = _mk_request(intake, 1)
    intake.handle(_group("@_user_1 确认001", sender="ou_fin"))
    assert led.get(rid)["status"] == "confirmed", "连写「确认001」必须能确认"


def test_cancel_short_id_no_space(tmp_path):
    """② 取消002 连写 → 取消成功。"""
    intake, led = _intake(tmp_path)
    rid = _mk_request(intake, 2)
    intake.handle(_group("@_user_1 取消002", sender="ou_fin"))
    assert led.get(rid)["status"] == "cancelled", "连写「取消002」必须能取消"


def test_confirm_full_id_no_space(tmp_path):
    """③ 确认INV-20261203-0001 连写完整单号 → 确认成功。"""
    intake, led = _intake(tmp_path)
    rid = _mk_request(intake, 1)
    intake.handle(_group(f"@_user_1 确认{rid}", sender="ou_fin"))
    assert led.get(rid)["status"] == "confirmed", "连写完整单号也必须能确认"


def test_confirm_short_id_fullwidth_space(tmp_path):
    """④ 确认　001（全角空格 U+3000）→ 确认成功（Python \\s 对 str 匹配全角空白）。"""
    intake, led = _intake(tmp_path)
    rid = _mk_request(intake, 1)
    intake.handle(_group("@_user_1 确认\u3000001", sender="ou_fin"))
    assert led.get(rid)["status"] == "confirmed", "全角空格分隔也要能确认"
