# -*- coding: utf-8 -*-
"""R-025（Chief 12-09 16:0x 快速通道）：富文本（post）消息 content 两种形状都能解析。

真机事故：12-09 15:11 群里一条富文本消息，`body["content"]` 是**段落列表**（[[el, ...], ...]），
旧代码对它调 `.items()` 抛 AttributeError → parse_event_safe 记一条 WARNING 后返回 None →
整条事件被静默丢弃，财务会以为机器人没收到。修法：字典/列表都认，其它形状返回空文本不抛异常。
"""
import json
from types import SimpleNamespace

from bot.intake_feishu import parse_event


def _ev(message_type: str, content: dict):
    return SimpleNamespace(
        event=SimpleNamespace(
            sender=SimpleNamespace(sender_id=SimpleNamespace(open_id="ou_x", union_id="un_x", user_id=""),
                                   sender_type="user", tenant_key="tk"),
            message=SimpleNamespace(message_id="om_1", chat_id="oc_1", chat_type="group",
                                    message_type=message_type, content=json.dumps(content, ensure_ascii=False),
                                    mentions=[], root_id="", thread_id=""),
        ))


def test_post_content_as_dict_language_pack():
    """原口径：{"zh_cn": [[el...], ...]} 仍正常。"""
    msg = parse_event(_ev("post", {"title": "T", "content": {"zh_cn": [[{"tag": "text", "text": "主体：示例科技"}],
                                                                     [{"tag": "text", "text": "票类：专票"}]]}}))
    assert msg is not None
    assert msg.text == "T\n主体：示例科技\n票类：专票"


def test_post_content_as_paragraph_list():
    """12-09 15:11 真机形状：content 直接是段落列表——旧代码在此抛 AttributeError。"""
    msg = parse_event(_ev("post", {"title": "T", "content": [[{"tag": "text", "text": "主体：示例科技"}],
                                                              [{"tag": "text", "text": "票类：专票"}]]}))
    assert msg is not None
    assert msg.text == "T\n主体：示例科技\n票类：专票"


def test_post_content_list_without_title():
    msg = parse_event(_ev("post", {"content": [[{"tag": "text", "text": "购买方：甲公司"}]]}))
    assert msg is not None and msg.text == "购买方：甲公司"


def test_post_paragraph_as_dict_wrapper():
    """段落本身是 {"content": [...]} 的变体。"""
    msg = parse_event(_ev("post", {"content": {"zh_cn": [{"content": [{"text": "含税：否"}]}]}}))
    assert msg is not None and msg.text == "含税：否"


def test_post_unexpected_shape_returns_empty_not_raise():
    """非预期形状返回空文本而不是抛异常（事件不再被整条丢弃）。"""
    for content in ("weird", 123, None):
        msg = parse_event(_ev("post", {"content": content}))
        assert msg is not None and msg.text == ""


def test_text_message_unchanged():
    msg = parse_event(_ev("text", {"text": "主体：示例科技"}))
    assert msg is not None and msg.text == "主体：示例科技"
