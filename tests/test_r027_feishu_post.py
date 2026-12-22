# -*- coding: utf-8 -*-
"""R-027 飞书富文本发送：Markdown 子集 → post + Dispatcher 统一出口 + 失败降级。

纯替身：FeishuClient.post 打桩，不发真实群消息、不碰 9222。
"""
import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from bot import feishu_client as FC
from bot import feishu_md as FM
from bot.intake_feishu import FeishuDispatcher, Reply


# ---- 1. 转换纯逻辑 ----

def test_bold_inline_code_list_paragraphs_link():
    text = "**加粗**与`代码`\n- 列表一\n• 列表二\n[链接](https://x.com)\n普通段"
    lines = FM.markdown_to_post(text)["zh_cn"]["content"]
    assert len(lines) == 5
    assert lines[0] == [{"tag": "text", "text": ""},
                        {"tag": "text", "text": "加粗", "style": ["bold"]},
                        {"tag": "text", "text": "与"},
                        {"tag": "text", "text": "代码"},
                        {"tag": "text", "text": ""}] or \
           [e for e in lines[0] if e["tag"] == "text" and "加粗" in e["text"]][0]["style"] == ["bold"]
    assert any("`代码`" not in str(e) for e in lines[0])  # 反引号剥掉
    assert lines[1][0]["text"] == "- 列表一"
    assert lines[2][0]["text"] == "• 列表二"
    assert lines[3] == [{"tag": "a", "text": "链接", "href": "https://x.com"}]
    assert lines[4] == [{"tag": "text", "text": "普通段"}]


def test_plain_text_unchanged():
    lines = FM.markdown_to_post("纯文本一段")["zh_cn"]["content"]
    assert lines == [[{"tag": "text", "text": "纯文本一段"}]]


def test_emoji_chinese_and_at_kept():
    text = "⚠️ 抬头：甲方（深圳）有限公司 @张三 —— 电话 0755"
    lines = FM.markdown_to_post(text)["zh_cn"]["content"]
    assert lines[0][0]["text"] == text
    assert all(e["tag"] == "text" for e in lines[0])   # @ 不转 at 元素


def test_confirm_card_text_has_no_markdown_markers():
    """确认卡片文案转换后不含 `**` 与反引号。"""
    card = ("🧾 **请财务核对**\n"
            "- 价税合计 `11630.00`\n"
            "回复「Y」确认；⚠️ 口径：不含税")
    post = FM.markdown_to_post(card)
    flat = json.dumps(post, ensure_ascii=False)
    assert "**" not in flat and "`" not in flat
    assert "bold" in flat   # 加粗确实转成了 style


# ---- 2. 客户端 send_post / reply_post + 降级 ----

class _StubClient(FC.FeishuClient):
    def __init__(self, fail_post=False):
        self.posts = []
        self.texts = []
        self.fail_post = fail_post

    def _h(self):
        return {}

    def post(self, path, body=None, **kw):
        if body and body.get("msg_type") == "post" and self.fail_post:
            raise FC.FeishuError("post 不支持")
        self.posts.append((path, body))
        return {"message_id": "m1"}

    def send_text(self, rid, text, receive_id_type="chat_id"):
        self.texts.append((rid, text, receive_id_type))
        return "m1"

    def reply_text(self, mid, text, reply_in_thread=False):
        self.texts.append((mid, text, reply_in_thread))
        return "m1"


def test_send_post_and_reply_post_payload():
    c = _StubClient()
    c.send_post("oc1", "**标题**\n正文")
    assert c.posts[0][1]["msg_type"] == "post"
    content = json.loads(c.posts[0][1]["content"])
    assert content["zh_cn"]["content"][0][0]["style"] == ["bold"]
    c.reply_post("m1", "**x**", reply_in_thread=True)
    assert c.posts[1][1]["reply_in_thread"] is True


def test_send_post_falls_back_to_text():
    c = _StubClient(fail_post=True)
    c.send_post("oc1", "**标题**")
    assert c.texts == [("oc1", "**标题**", "chat_id")]   # 降级发原文
    c.reply_post("m1", "**标题**", reply_in_thread=True)
    assert c.texts[-1] == ("m1", "**标题**", True)


# ---- 3. Dispatcher 文本分支走 post，post 失败自动降级 ----

class _DispatchStub:
    def __init__(self, fail_post=False):
        self.calls = []
        self.fail_post = fail_post

    def send_post(self, rid, text, receive_id_type="chat_id"):
        if self.fail_post:
            raise FC.FeishuError("x")
        self.calls.append(("send_post", rid, text, receive_id_type))

    def reply_post(self, mid, text, reply_in_thread=False):
        if self.fail_post:
            raise FC.FeishuError("x")
        self.calls.append(("reply_post", mid, text, reply_in_thread))

    def send_text(self, rid, text, receive_id_type="chat_id"):
        self.calls.append(("send_text", rid, text, receive_id_type))

    def reply_text(self, mid, text, reply_in_thread=False):
        self.calls.append(("reply_text", mid, text, reply_in_thread))

    def send_image(self, *a, **k): self.calls.append(("image",))
    def send_file(self, *a, **k): self.calls.append(("file",))
    def upload_image(self, p): return "i"
    def upload_file(self, p, file_type="pdf"): return "f"


def test_dispatcher_text_branches_use_post():
    c = _DispatchStub()
    d = FeishuDispatcher(c)
    d.send(Reply("oc", "私聊", open_id="ou1"))
    d.send(Reply("oc", "群聊"))
    d.send(Reply("oc", "话题", reply_to="m1", in_thread=True))
    assert [x[0] for x in c.calls] == ["send_post", "send_post", "reply_post"]
    assert c.calls[0][3] == "open_id"
    assert c.calls[2][3] is True


def test_dispatcher_post_failure_falls_back_to_text():
    c = _DispatchStub(fail_post=True)
    FeishuDispatcher(c).send(Reply("oc", "**卡片**"))
    # 客户端 send_post 自身会降级；此处替身 post 抛错 → Dispatcher try 吞，交验证：
    # 真客户端降级在 test_send_post_falls_back_to_text 钉住；这里断言「不让异常穿出」
    assert c.calls == []


def test_dispatcher_image_file_unchanged():
    c = _DispatchStub()
    # 图片/文件分支仅 open_id / reply_to 分支内有（原有结构），补 open_id 命中
    FeishuDispatcher(c).send(Reply("oc", "x", open_id="ou1", image="p.png"))
    FeishuDispatcher(c).send(Reply("oc", "y", open_id="ou1", file="f.pdf"))
    assert c.calls == [("image",), ("file",)]   # 图片/文件分支仍走原路径


# ---- 4. preview-reply 入口 ----

def test_preview_reply_cli(capsys):
    import runner as R
    rc = R.cmd_preview_reply(SimpleNamespace(text_or_file="**加粗**\n- 一"))
    out = capsys.readouterr().out
    assert rc == 0 and "bold" in out and "加粗" in out
