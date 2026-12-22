"""飞书 intake 纯逻辑测试：群 @ / 私聊 / 确认 / 等待器 / 多维表字段映射。不联网。"""
import pytest

from bot import config as C
from bot.bitable_sync import record_to_fields
from bot.intake_feishu import ApproveWaiter, CodeWaiter, Incoming, Intake, Reply
from bot.ledger import Ledger

ENTITY = {"entity_id": "x1", "name": "示例物流有限公司", "aliases": ["示例物流"],
          "tax_id": "91440400MADEMO0001", "username": "u", "password_key": "k", "is_default": True,
          "items": ["运输服务"], "freight_items": ["运输服务"]}
SETTINGS = C._deep_merge(C.DEFAULTS, {
    "entities": [ENTITY],
    "feishu": {"allowed_users": ["ou_fin"], "user_entity_defaults": {"ou_fin": "x1"}},
    "bitable": {"enabled": False},
})

REQ = ("@_user_1 开票\n购买方：示例商贸有限公司\n税号：91110000MA01ABCD1X\n"
       "明细：运输服务|1|10000|9%\n运输工具种类：公路运输\n车牌：粤C12345\n起运地：珠海\n到达地：深圳\n货物名称：日用品")


class FakeClient:
    def __init__(self):
        self.sent = []

    def send_text(self, rid, text, receive_id_type="chat_id"):
        self.sent.append((receive_id_type, rid, text))

    def reply_text(self, mid, text):
        self.sent.append(("reply", mid, text))

    def send_image(self, *a, **k):
        self.sent.append(("image", a, k))

    def bitable_upsert(self, *a, **k):
        raise AssertionError("bitable disabled, must not be called")


def _mk(tmp_path):
    ledger = Ledger(tmp_path / "ledger.jsonl")
    client = FakeClient()
    confirmed = []
    intake = Intake(SETTINGS, ledger, client, seen=None, on_confirmed=confirmed.append)
    return intake, ledger, client, confirmed


def _group(text, mentions=(("@_user_1", "ou_bot", "税务开票机器人"),)):
    return Incoming("m1", "oc_chat", "group", text, "ou_app", list(mentions))


def test_group_without_mention_is_ignored(tmp_path):
    intake, ledger, client, _ = _mk(tmp_path)
    assert intake.handle(Incoming("m1", "oc_chat", "group", REQ.replace("@_user_1 ", ""), "ou_app")) == []
    assert ledger.list() == []


def test_group_request_parsed_and_confirm_flow(tmp_path):
    """W-CONFIRM-REMOVE：建单即 confirmed + 入队（确认环节取消）。"""
    intake, ledger, client, confirmed = _mk(tmp_path)
    replies = intake.handle(_group(REQ))
    assert len(replies) == 1 and replies[0].reply_to == "m1"
    recs = ledger.list()
    assert len(recs) == 1 and recs[0]["source"] == "群聊" and recs[0]["freight"]["vehicle_no"] == "粤C12345"
    assert recs[0]["status"] == "confirmed" and recs[0].get("note") == "auto-confirmed"
    assert recs[0]["total_with_tax"] == 10900 and recs[0]["request_id"] in replies[0].text
    assert confirmed == [recs[0]["request_id"]]            # 建单即入队
    # 回「确认」= 引导语，零迁移、零二次入队
    r2 = intake.handle(Incoming("m2", "oc_chat", "group", "确认", "ou_app"))
    assert "自动开始，不用回确认" in r2[0].text
    assert ledger.get(recs[0]["request_id"])["status"] == "confirmed"
    assert confirmed == [recs[0]["request_id"]]


def test_private_chat_whitelist_and_default_entity(tmp_path):
    intake, ledger, client, _ = _mk(tmp_path)
    text = REQ.replace("@_user_1 ", "").replace("主体：示例物流\n", "")
    # 不在白名单
    r = intake.handle(Incoming("m1", "oc_p2p", "p2p", text, "ou_stranger"))
    assert "白名单" in r[0].text and ledger.list() == []
    # 白名单用户，不写主体 → user_entity_defaults
    r = intake.handle(Incoming("m2", "oc_p2p", "p2p", text, "ou_fin"))
    recs = ledger.list()
    assert len(recs) == 1 and recs[0]["entity_id"] == "x1" and recs[0]["source"] == "私聊"
    assert recs[0]["status"] == "confirmed"                # 建单即入队


def test_parse_error_returns_template(tmp_path):
    intake, ledger, client, _ = _mk(tmp_path)
    bad = "@_user_1 开票\n购买方：某公司\n明细：运输服务|1|10000"
    r = intake.handle(_group(bad))
    assert "没通过校验" in r[0].text and "明细：项目名称|数量|单价|税率" in r[0].text
    assert ledger.list() == []


def test_help_and_cancel(tmp_path):
    intake, ledger, client, _ = _mk(tmp_path)
    assert "购买方：客户全称" in intake.handle(_group("@_user_1 帮助"))[0].text
    intake.handle(_group(REQ))
    rid = ledger.list()[0]["request_id"]
    r = intake.handle(_group(f"@_user_1 取消 {rid}"))
    assert "已取消" in r[0].text and ledger.get(rid)["status"] == "cancelled"


def test_waiters():
    aw = ApproveWaiter("oc_1", "Y", 10, allowed_open_ids=["ou_a"])
    assert not aw.feed(Incoming("m", "oc_1", "group", "y", "ou_b"))      # 非允许的人
    assert not aw.feed(Incoming("m", "oc_2", "group", "Y", "ou_a"))      # 别的会话
    assert aw.feed(Incoming("m", "oc_1", "group", " y ", "ou_a")) and aw.wait(0) == "yes"
    aw2 = ApproveWaiter("oc_1", "Y", 10)
    assert aw2.feed(Incoming("m", "oc_1", "group", "不开", "ou_a")) and aw2.wait(0) == "no"
    cw = CodeWaiter(10)
    # N3（评审 §1.2(3)）：验证码必须独占整行。带其他文字不再被接受，
    # 否则 p2p 里"金额 10000 确认"会把金额当验证码填进去。
    assert cw.feed(Incoming("m", "oc_9", "p2p", " 482913 ", "ou_a")) and cw.wait(0) == "482913"
    cw_noise = CodeWaiter(10)
    assert not cw_noise.feed(Incoming("m", "oc_9", "p2p", "验证码 482913 收到", "ou_a"))
    assert cw_noise.looks_like_code_attempt(Incoming("m", "oc_9", "p2p", "验证码 482913 收到", "ou_a"))
    cw2 = CodeWaiter(10)
    assert not cw2.feed(Incoming("m", "oc_9", "p2p", "还没有收到", "ou_a"))
    # N3：p2p 里带金额的消息不再被当验证码
    cw3 = CodeWaiter(10)
    assert not cw3.feed(Incoming("m", "oc_9", "p2p", "金额 10000 确认", "ou_a"))


def test_record_to_fields_mapping():
    rec = {"request_id": "INV-20261128-0001", "entity_id": "x1", "status": "issued", "invoice_type": "general",
           "buyer": {"name": "示例商贸有限公司", "tax_id": "91110000MA01ABCD1X"},
           "lines": [{"name": "运输服务", "qty": 1, "price": 10000, "amount": 10000, "tax_rate": 0.09, "tax": 900}],
           "business_type": "freight", "freight": {"vehicle_type": "公路运输", "origin": "珠海", "destination": "深圳", "cargo": "日用品"},
           "total_ex_tax": 10000, "total_tax": 900, "total_with_tax": 10900, "invoice_no": "26442000000000000001",
           "issued_at": "2026-11-28T16:30:00+08:00", "applicant_open_id": "ou_fin", "source": "私聊", "ref_no": "YD001"}
    f = record_to_fields(rec, ENTITY)
    # W1（8af2d3b）后单选字段为裸字符串（飞书单选要 str，数组曾致 1254062）——文案/形状变更，非放宽
    assert f["申请单号"] == "INV-20261128-0001" and f["状态"] == "已开票" and f["票类"] == "数电票（普通发票）"
    assert f["业务类型"] == "货物运输服务" and f["价税合计"] == 10900 and f["发票号码"] == "26442000000000000001"
    # W-BIT3：日期列契约改毫秒 int（1254064 DatetimeFieldConvFail 实勘）——16:30+08 = 08:30Z = 1795854600000
    assert f["开票时间"] == 1795854600000 and f["申请人"] == [{"id": "ou_fin"}] and "运输服务" in f["项目明细"]
    assert "公路运输" in f["项目明细"] and f["单据号"] == "YD001" and "发票PDF" not in f
