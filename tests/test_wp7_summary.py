"""WP7 回归：确认卡片必须显式标出含税口径（D-3）。

D-3 决策：部门格式「合计开票金额」默认按**不含税**处理，但确认卡片要显式标出
"不含税，价税合计 X"，让申请人一眼看到口径，避免把默认值当成事实（差 13%）。

只测纯逻辑：不联网、不碰浏览器、不读 settings.yaml。
"""
from __future__ import annotations

from bot import config as C
from bot.intake_feishu import Incoming, Intake
from bot.ledger import Ledger

ENTITY_BASE = {
    "entity_id": "x1",
    "name": "示例物流有限公司",
    "tax_id": "91440400MADEMO0001",
    "username": "u",
    "password_key": "k",
    "is_default": True,
    "finance_open_ids": ["ou_fin"],
    "items": ["运输服务", "积木熊"],
    "item_rates": {"积木熊": 0.13},
}

# 部门格式：整条消息没有「含税：」字样，单价/合计都是部门原话
DEPT_MSG = (
    "@_user_1 开票\n"
    "主体：示例物流\n"
    "购买方：西安示例科技有限公司\n"
    "税号：91610131MADEMO002\n"
    "采购商品：\n"
    "1.积木熊，30台，单价2570，合计77100元；\n"
    "合计开票金额：77100"
)

# 显式写了「含税：否」的消息，不该再弹口径警告
EXPLICIT_MSG = (
    "@_user_1 开票\n"
    "主体：示例物流\n"
    "购买方：西安示例科技有限公司\n"
    "税号：91610131MADEMO002\n"
    "含税：否\n"
    "明细：运输服务|1|10000|9%"
)


class _FakeClient:
    def __init__(self):
        self.sent: list = []

    def send_text(self, rid, text, receive_id_type="chat_id"):
        self.sent.append((receive_id_type, rid, text))

    def reply_text(self, mid, text):
        self.sent.append(("reply", mid, text))

    def send_image(self, *a, **k):
        self.sent.append(("image", a, k))

    def bitable_upsert(self, *a, **k):  # bitable 关掉时不得被调用
        raise AssertionError("bitable disabled, must not be called")


def _settings(**ent_over) -> dict:
    ent = dict(ENTITY_BASE)
    ent.update(ent_over)
    return C._deep_merge(C.DEFAULTS, {
        "entities": [ent],
        "feishu": {"allowed_users": ["ou_fin"], "user_entity_defaults": {"ou_fin": "x1"}},
        "bitable": {"enabled": False},
    })


def _intake(tmp_path, settings):
    led = Ledger(tmp_path / "ledger.jsonl")
    return Intake(settings, led, _FakeClient(), seen=None, on_confirmed=lambda rid: None), led


def _group(text, sender="ou_app"):
    return Incoming("m1", "oc_chat", "group", text, sender,
                    [("@_user_1", "ou_bot", "税务开票机器人")])


def _card(tmp_path, settings, msg=DEPT_MSG) -> str:
    intake, _ = _intake(tmp_path, settings)
    replies = intake.handle(_group(msg))
    assert replies, "申请应被受理"
    return replies[0].text


def test_dept_format_defaults_to_ex_tax_and_is_flagged(tmp_path):
    """D-3：部门格式没写含税 + 主体无 default → 按不含税，且卡片显式标注。"""
    text = _card(tmp_path, _settings())
    assert "含税口径" in text, f"部门格式未标含税口径，申请人会误读：\n{text}"
    assert "按不含税处理" in text
    # 77100 不含税 → 税额 10023、价税合计 87123（若误按含税会差 13%）
    assert "不含税 77100" in text and "价税合计 87123" in text, text


def test_entity_default_includes_tax_is_flagged_as_inclusive(tmp_path):
    """主体 default_price_includes_tax=true → 卡片标注「按含税处理」。"""
    text = _card(tmp_path, _settings(default_price_includes_tax=True))
    assert "含税口径" in text, f"取主体默认值时必须标注：\n{text}"
    assert "按含税处理" in text
    # 含税 77100 → 不含税 68230.09、税额 8869.91
    assert "价税合计 77100" in text, text


def test_explicit_tax_flag_has_no_warning(tmp_path):
    """申请人显式写了「含税：否」→ 不弹口径警告（口径是明确的）。"""
    text = _card(tmp_path, _settings(), EXPLICIT_MSG)
    assert "含税口径" not in text, f"口径已显式给出，不该再警告：\n{text}"
    assert "不含税 10000" in text and "价税合计 10900" in text, text


def test_parser_records_tax_source(tmp_path):
    """parser 必须记录口径来源，卡片才能区分「明确指定」和「取默认」。"""
    from bot.parser import parse_group_message

    s = _settings()
    dept = parse_group_message(DEPT_MSG, s)
    assert dept["price_includes_tax"] is False
    assert dept["price_includes_tax_source"] == "fallback_false"
    assert dept["_dept_format"] is True

    s2 = _settings(default_price_includes_tax=True)
    dept2 = parse_group_message(DEPT_MSG, s2)
    assert dept2["price_includes_tax"] is True
    assert dept2["price_includes_tax_source"] == "entity_default"

    explicit = parse_group_message(EXPLICIT_MSG, s2)
    assert explicit["price_includes_tax"] is False
    assert explicit["price_includes_tax_source"] == "explicit"
