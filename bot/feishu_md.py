# -*- coding: utf-8 -*-
"""R-027 飞书富文本转换：Markdown 子集 → 飞书 post content（zh_cn）。

只做发送层格式转换，不改任何文案内容：
- `**x**` → text 元素 + style ["bold"]
- `` `x` `` → 普通 text 元素（剥反引号；飞书 post 无 code 样式，按 Chief 口径退化为普通文本）
- `[文字](url)` → a 元素
- `- ` / `• ` 列表 → 每项独立一段（保留原前缀符号，不改文案）
- `\\n` → 新段落；空行 → 空段落（保留视觉间隔）
- `@某人` 不转 at 元素（避免误 @），原样文本
- emoji 与中文标点原样保留
"""
from __future__ import annotations

import re

_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")


def markdown_line_to_elements(line: str) -> list[dict]:
    """把一行 Markdown 转成飞书 post _INLINE 元素列表。"""
    elems: list[dict] = []
    buf = ""

    def flush() -> None:
        nonlocal buf
        if buf:
            elems.append({"tag": "text", "text": buf})
            buf = ""

    i = 0
    while i < len(line):
        # 加粗 **x**
        if line.startswith("**", i):
            end = line.find("**", i + 2)
            if end > i + 2:
                flush()
                elems.append({"tag": "text", "text": line[i + 2:end], "style": ["bold"]})
                i = end + 2
                continue
        # 行内代码 `x` —— 飞书 post 无 code 样式，退化为普通文本
        if line[i] == "`":
            end = line.find("`", i + 1)
            if end > i + 1:
                flush()
                elems.append({"tag": "text", "text": line[i + 1:end]})
                i = end + 1
                continue
        # 链接 [文字](url)
        if line[i] == "[":
            m = _LINK_RE.match(line, i)
            if m:
                flush()
                elems.append({"tag": "a", "text": m.group(1), "href": m.group(2)})
                i = m.end()
                continue
        buf += line[i]
        i += 1
    flush()
    return elems or [{"tag": "text", "text": ""}]


def markdown_to_post(text: str | None) -> dict:
    """整段文本 → 飞书 post content dict（可直接放进 msg_type=post 的 content 字段）。

    返回 {"zh_cn": {"title": "", "content": [[element, ...], ...]}}。"""
    lines = str(text if text is not None else "").split("\n")
    content = [markdown_line_to_elements(ln) for ln in lines]
    return {"zh_cn": {"title": "", "content": content}}
