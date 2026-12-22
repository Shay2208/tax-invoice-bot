"""W1 / W2 / W4 回归（测试 Bot diff 评审的需修项）。

- W1 低｜`\\d` 匹配 Unicode 数字，全角「１２３４５６」命中且取出全角值 → 填税局必失败
- W2 中｜`submit_dialog.container` 标 verified=true 但 note 自认预渲染，与 _meta.legend 矛盾
- W4 低｜`_dept_format` 只写不读，非部门格式也触发同一条含税口径警告

纯逻辑：不启动浏览器、不联网、不读 settings.yaml。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from bot import config as C
from bot.intake_feishu import CodeWaiter, Incoming, Intake, normalize_code
from bot.ledger import Ledger

ROOT = Path(__file__).resolve().parents[1]
BLUE = json.loads((ROOT / "config" / "selectors" / "blue_issue.json").read_text(encoding="utf-8"))

ENTITY = {
    "entity_id": "x1", "name": "示例物流有限公司", "tax_id": "91440400MADEMO0001",
    "username": "u", "password_key": "k", "is_default": True, "finance_open_ids": ["ou_fin"],
    "items": ["运输服务", "积木熊"], "item_rates": {"积木熊": 0.13},
}

# W4 用例另建一个"只开积木熊"的主体，避免触发货物运输服务的必填校验
ENTITY_NO_FREIGHT = {
    "entity_id": "x2", "name": "示例物流二号", "tax_id": "91440400MADEMO0005",
    "username": "u2", "password_key": "k2", "is_default": True, "finance_open_ids": ["ou_fin"],
    "items": ["积木熊", "运输服务"], "item_rates": {"积木熊": 0.13, "运输服务": 0.09},
}

# 部门「采购商品」格式：整条没有「含税」字段
DEPT_MSG = (
    "@_user_1 开票\n主体：示例物流\n购买方：西安示例科技有限公司\n"
    "税号：91610131MADEMO002\n采购商品：\n1.积木熊，30台，单价2570，合计77100元；\n"
    "合计开票金额：77100"
)
# 普通模板格式：有明确的「明细：名称|数量|单价|税率」，没写含税
PLAIN_MSG = (
    "@_user_1 开票\n主体：示例物流\n购买方：西安示例科技有限公司\n"
    "税号：91610131MADEMO002\n明细：运输服务|1|10000|9%"
)


def _settings(**over) -> dict:
    ent = dict(ENTITY)
    ent.update(over)
    return C._deep_merge(C.DEFAULTS, {
        "entities": [ent],
        "feishu": {"allowed_users": ["ou_fin"], "reply_in_thread": True},
        "bitable": {"enabled": False},
    })


def _settings_no_freight(**over) -> dict:
    """只开积木熊的主体：部门格式用例走这个，避免触发运输服务的必填校验。"""
    ent = dict(ENTITY_NO_FREIGHT)
    ent.update(over)
    return C._deep_merge(C.DEFAULTS, {
        "entities": [ent],
        "feishu": {"allowed_users": ["ou_fin"], "reply_in_thread": True},
        "bitable": {"enabled": False},
    })


class _Client:
    def send_text(self, *a, **k): pass
    def reply_text(self, *a, **k): pass
    def send_image(self, *a, **k): pass
    def send_file(self, *a, **k): pass
    def bitable_upsert(self, *a, **k): raise AssertionError("bitable disabled")


def _msg(text, chat_type="p2p", open_id="ou_fin"):
    mentions = [("@_user_1", "ou_bot", "税务开票机器人")] if chat_type == "group" else []
    return Incoming("m1", "oc", chat_type, text, open_id, mentions)


# ---------------------------------------------------------------------------
# W1 — 全角数字必须归一成 ASCII
# ---------------------------------------------------------------------------
def test_W1_fullwidth_digits_normalized_to_ascii():
    """W1 · 全角「１２３４５６」应被接受但取出的必须是 ASCII 123456。"""
    assert normalize_code("１２３４５６") == "123456"
    w = CodeWaiter(10, allowed_open_ids=["ou_fin"])
    assert w.feed(_msg("１２３４５６")), "全角数字应可接受（NFKC 归一后）"
    assert w.value == "123456", f"取出的值必须是 ASCII，实际 {w.value!r}"
    assert w.value.isascii(), "全角值填进税局登录框必失败"


def test_W1_ascii_digits_unchanged():
    assert normalize_code("482913") == "482913"
    assert normalize_code(" 482913 ") == "482913"


def test_W1_still_rejects_noise_and_unicode_non_digits():
    """W1 · 归一后仍需"数字独占整行"；中文数字/带文字的金额都不算。"""
    assert normalize_code("金额 10000 确认") == ""
    assert normalize_code("一二三四") == ""
    w = CodeWaiter(10, allowed_open_ids=["ou_fin"])
    assert not w.feed(_msg("金额 10000 确认"))


# ---------------------------------------------------------------------------
# W2 — 自认为预渲染/未实测的选择器不得标 verified=true
# ---------------------------------------------------------------------------
SPECULATIVE_WORDS = ["预渲染", "推断", "从未", "未在", "待实勘", "首次", "未实测"]


def test_W2_no_verified_true_with_speculative_note():
    """W2 · _meta.legend 明写"false=按预渲染弹窗推断"，标注必须自洽。"""
    bad = []

    def walk(node, path=""):
        if isinstance(node, dict):
            note = str(node.get("note") or "")
            sel = node.get("selector") or node.get("template") or node.get("text")
            if sel is not None and node.get("verified") is True:
                if any(w in note for w in SPECULATIVE_WORDS):
                    bad.append((path, note[:70]))
            for k, v in node.items():
                if not k.startswith("_"):
                    walk(v, f"{path}.{k}" if path else k)

    walk(BLUE)
    assert not bad, f"这些项标了 verified=true 但 note 自认推断/未实测: {bad}"


def test_W2_submit_dialog_container_is_false():
    """W2 · .t-dialog:visible 是 WP2 提交状态机的核心依赖，从未在活页面验过 → 必须 false。"""
    sd = BLUE["submit_dialog"]
    assert sd["container"]["verified"] is False, \
        "submit_dialog.container 标 true，但 note 自认预渲染、从未活页验证"
    assert "R3" in sd["container"]["note"] or "R5" in sd["container"]["note"], \
        "note 应写明由哪次真实验证核对"
    assert sd["error_toast"]["verified"] is False, \
        "error_toast 只在提交后出现，同样从未验证"


def test_W2_selector_values_not_touched():
    """W2 · 只翻 verified/note，selector 值不许动。"""
    assert BLUE["submit_dialog"]["container"]["selector"] == ".t-dialog:visible"
    assert BLUE["submit_dialog"]["error_toast"]["selector"] == \
        ".t-message--error:visible, .t-notification--error:visible"


# ---------------------------------------------------------------------------
# W4 — _dept_format 必须被读：只对部门格式警告
# ---------------------------------------------------------------------------
def _card(tmp_path, settings, msg) -> str:
    led = Ledger(tmp_path / "l.jsonl")
    intake = Intake(settings, led, _Client(), seen=None)
    replies = intake.handle(msg)
    assert replies, "申请应被受理"
    return replies[0].text


def test_W4_dept_format_triggers_tax_basis_warning(tmp_path):
    """W4 · 部门「采购商品」格式没有含税字段的位置 → 必须警告。"""
    text = _card(tmp_path, _settings_no_freight(), _msg(DEPT_MSG, "group", "ou_app"))
    assert "含税口径" in text, f"部门格式应标注含税口径：\n{text}"


def test_W4_plain_template_does_not_warn(tmp_path):
    """W4 · 普通模板/JSON 有明确的键可填，不在这里重复打扰。"""
    text = _card(tmp_path, _settings_no_freight(), _msg(PLAIN_MSG, "group", "ou_app"))
    assert "含税口径" not in text, f"非部门格式不该弹含税口径警告（_dept_format 未被读取）：\n{text}"


def test_W4_dept_format_field_is_actually_read(tmp_path):
    """W4 根因固化：rec 里 _dept_format 必须影响输出，而不是只写不读。"""
    from bot.parser import parse_group_message

    s = _settings_no_freight()
    dept = parse_group_message(DEPT_MSG, s)
    plain = parse_group_message(PLAIN_MSG, s)
    assert dept["_dept_format"] is True
    assert plain["_dept_format"] is False
