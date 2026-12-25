"""复核 20261203：W10/W10b 短号边界回归（ Chief 指定重点 1）。

钉住的边界：短号 0 / 1000 / 前导零等价 / 全角数字 / 连写与多空格 /
「确认一下」「取消 002 的」不得误吞 / 跨天同号多条走最简兜底 / 鉴权与转移不变。
纯逻辑，tmp_path 隔离 ledger。
"""
from __future__ import annotations

import pytest

from bot import config as C
from bot.intake_feishu import Intake, Incoming
from bot.ledger import Ledger

ENTITY = {
    "entity_id": "x1", "name": "示例物流有限公司", "tax_id": "91440400MADEMO0001",
    "username": "u", "password_key": "k", "is_default": True, "finance_open_ids": ["ou_fin"],
    "items": ["运输服务"], "freight_items": ["运输服务"],
}
SETTINGS = C._deep_merge(C.DEFAULTS, {
    "entities": [dict(ENTITY)],
    "feishu": {"allowed_users": ["ou_fin"], "user_entity_defaults": {"ou_fin": "x1"},
               # W-CONFIRM-REMOVE：本文件测短号解析边界——确认路由只在回滚态活着
               "confirm_required": True},
    "bitable": {"enabled": False},
})

REQ = ("@_user_1 开票\n主体：示例物流\n购买方：示例商贸有限公司\n"
       "税号：91110000MA01ABCD1X\n明细：运输服务|1|10000|9%\n"
       "运输工具种类：公路运输\n车牌：粤C12345\n起运地：珠海\n到达地：深圳\n货物名称：日用品")


class _FakeClient:
    def __init__(self):
        self.sent: list = []
    def send_text(self, rid, text, receive_id_type="chat_id"):
        self.sent.append((receive_id_type, rid, text))
    def reply_text(self, mid, text):
        self.sent.append(("reply", mid, text))
    def send_image(self, *a, **k): pass
    def send_file(self, *a, **k): pass
    def bitable_upsert(self, *a, **k):
        raise AssertionError("bitable disabled")


def _mk(tmp_path):
    led = Ledger(tmp_path / "ledger.jsonl")
    intake = Intake(SETTINGS, led, _FakeClient(), seen=None, on_confirmed=lambda rid: None)
    return intake, led


def _grp(text, sender="ou_app", mentions=(("@_user_1", "ou_bot", "机器人"),)):
    return Incoming("m-auto", "oc_chat", "group", text, sender, list(mentions))


def _seed_parsed(tmp_path, ledger_name="l.jsonl", chat="oc_chat") -> tuple[Intake, Ledger, str]:
    intake, led = _mk(tmp_path / ledger_name)
    intake.handle(_grp(REQ))
    rid = led.list(status="parsed")[0]["request_id"]
    return intake, led, rid


def test_W10_short_id_basic_and_equivalence(tmp_path):
    """短号基础：002 / 2 / 02 等价，均解析到同一完整单号并确认成功。"""
    for token in ("001", "1", "01"):
        intake, led, rid = _seed_parsed(tmp_path, f"eq-{token}.jsonl")
        r = intake.handle(_new_msg(intake, f"确认{token}", sender="ou_app"))
        assert led.get(rid)["status"] == "confirmed", f"token={token!r} 未确认"
        assert len(led.list()) == 1, f"token={token!r} 被当成新申请"


def _new_msg(intake, text, sender="ou_app", mentions=(("@_user_1", "ou_bot", "机器人"),)):
    from bot.intake_feishu import Incoming
    n = len(intake.ledger.list()) + len(text)
    return Incoming(f"m-{n}-{abs(hash(text))}", "oc_chat", "group", text, sender, list(mentions))


def test_W10_short_id_zero_and_1000(tmp_path):
    """短号 0 → 无匹配提示；1000 → 自然 4 位。"""
    intake, led, _ = _seed_parsed(tmp_path, "zero.jsonl")
    r = intake.handle(_new_msg(intake, "取消0", sender="ou_app"))
    assert "没有申请单号 000" in r[0].text, f"短号 0 应提示无匹配：{r[0].text}"
    assert led.list()[0]["status"] == "parsed"

    # 1000：当前只有 001，取消 1000 也应提示无匹配（不误删）
    r = intake.handle(_new_msg(intake, "取消1000", sender="ou_app"))
    assert "没有申请单号" in r[0].text


def test_W10_fullwidth_digits_resolve(tmp_path):
    r"""全角数字（\d 的 Unicode 语义 + int() 接受全角）→ 应解析（宽容方向，非缺陷）。"""
    intake, led, rid = _seed_parsed(tmp_path, "fw.jsonl")
    r = intake.handle(_new_msg(intake, "确认００１", sender="ou_app"))
    assert led.get(rid)["status"] == "confirmed", f"全角 ００１ 未解析：{r[0].text if r else '无回复'}"


def test_W10_confirm_xxx_not_swallowed(tmp_path):
    """「确认一下」「确认 1234 是对的」不得被当确认/取消——落回申请解析报错，单子不动。"""
    intake, led, rid = _seed_parsed(tmp_path, "swallow.jsonl")
    for text in ("确认一下", "确认 1234 是对的", "取消 002 的申请"):
        r = intake.handle(_new_msg(intake, text, sender="ou_app"))
        joined = "".join(x.text for x in r)
        assert led.get(rid)["status"] == "parsed", f"{text!r} 误动了单子"
        # 落回申请解析 → 校验失败/申请类回复，而不是确认成功文案
        assert "已确认" not in joined, f"{text!r} 被误确认"


def test_W10_multi_day_same_seq_falls_back_to_hint(tmp_path):
    """跨天同号多条（同 chat）：取消/确认走「多条 → 用完整单号」最简兜底，不误选。"""
    intake, led = _mk(tmp_path / "multi.jsonl")
    intake.handle(_grp(REQ))                                  # 今天 -0001
    rid_today = led.list(status="parsed")[0]["request_id"]
    # 昨天 -0001 残留（同 chat，非终态 filled）
    led.create(dict(led.get(rid_today), request_id="INV-20261202-0001",
                    status="filled", message_id="m-old"))
    led.update("INV-20261202-0001", status="filled")

    r = intake.handle(_new_msg(intake, "取消001", sender="ou_app"))
    assert "多个" in r[0].text and "完整单号" in r[0].text, f"应提示多条：{r[0].text}"
    # 两单都不动
    assert led.get(rid_today)["status"] == "parsed"
    assert led.get("INV-20261202-0001")["status"] == "filled"

    # 确认侧：状态集 {parsed} 只命中今天的 → 正常确认
    r = intake.handle(_new_msg(intake, "确认001", sender="ou_app"))
    assert led.get(rid_today)["status"] == "confirmed"
    assert led.get("INV-20261202-0001")["status"] == "filled"


def test_W10_multi_group_chat_isolation(tmp_path):
    """多群归属：A 群的短号在 B 群不可解析。"""
    intake, led, rid = _seed_parsed(tmp_path, "grp.jsonl")
    from bot.intake_feishu import Incoming
    other = Incoming("m-other", "oc_other", "group", "取消001", "ou_app",
                     [("@_user_1", "ou_bot", "机器人")])
    r = intake.handle(other)
    assert "没有申请单号" in r[0].text, f"B 群不应解析到 A 群的单：{r[0].text}"
    assert led.get(rid)["status"] == "parsed"


def test_W10_auth_and_transition_unchanged_after_resolve(tmp_path):
    """解析到唯一记录后：确认鉴权（D-1=b）与取消鉴权不变——非申请人非财务仍被拒。"""
    intake, led, rid = _seed_parsed(tmp_path, "auth.jsonl")
    r = intake.handle(_new_msg(intake, "确认001", sender="ou_other"))
    assert led.get(rid)["status"] == "parsed", "非申请人/财务确认被放行 = 鉴权失效"

    r = intake.handle(_new_msg(intake, "取消001", sender="ou_other"))
    assert led.get(rid)["status"] == "parsed", "非申请人/财务取消被放行 = 鉴权失效"

    r = intake.handle(_new_msg(intake, "取消001", sender="ou_app"))
    assert led.get(rid)["status"] == "cancelled", "申请人自己取消应成功"
