# -*- coding: utf-8 -*-
"""W-CAP16 ②：数电票 XML 解析——开票人/税收分类/开票请求时间的稳定来源。

真票结构（架构师 12-07 稿）：data/issued/26442000000000001234.xml 是 zip，内含
数电票 XML：<Drawer>开票人</Drawer>、<RequestTime>YYYY-MM-DD HH:MI:SS</RequestTime>、
项目行 <InventoryName>/<ItemName>（带 *简称* 前缀）、<TaxClassificationCode>。
裸 XML 也认。文件不存在或解析失败返回 None，不抛（人工 resolve 没有文件是常态）。"""
from __future__ import annotations

import io
import re
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path

_zw = re.compile(r"[*＊]")


def _strip_short_name(name: str) -> tuple[str, str]:
    """「*生产生活服务*国际货物运输代理服务」→ (简称, 名称)。"""
    m = re.match(r"^\s*[*＊]([^*＊]+)[*＊]\s*(.*)$", name or "")
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return "", (name or "").strip()


def _parse_root(root) -> dict | None:
    def _text(tag: str) -> str:
        for el in root.iter():
            if el.tag.rsplit("}", 1)[-1] == tag:
                return (el.text or "").strip()
        return ""

    drawer = _text("Drawer")
    request_time = _text("RequestTime")
    items = []
    # 项目行：在含 TaxClassificationCode 的元素上取其项目名
    for el in root.iter():
        if el.tag.rsplit("}", 1)[-1] != "TaxClassificationCode":
            continue
        code = (el.text or "").strip()
        parent = None
        # ElementTree 无 parent 指针——遍历找包含该元素的祖先
        for anc in root.iter():
            for child in anc:
                if child is el:
                    parent = anc
                    break
            if parent is not None:
                break
        name = ""
        if parent is not None:
            for t in ("InventoryName", "ItemName", "ProjectName", "GoodsName"):
                v = ""
                for sub in parent.iter():
                    if sub.tag.rsplit("}", 1)[-1] == t and (sub.text or "").strip():
                        v = (sub.text or "").strip()
                        break
                if v:
                    name = v
                    break
        if code or name:
            short, plain = _strip_short_name(name)
            items.append({"short": short, "name": plain or name, "code": code})
    if not (drawer or request_time or items):
        return None
    return {"drawer": drawer, "request_time": request_time, "items": items}


def ledger_fields(parsed: dict, rec: dict | None = None) -> dict:
    """W-CAP16 ②：解析结果 → 台账字段（tax_blue 下载完 / runner deliver / rederive
    三处共用）。drawer / tax_categories「简称（编码）」多行「、」去重；没有简称用
    名称、没有编码只写简称。rec 给了且 issued_at 为空时带 RequestTime 候选。"""
    fields: dict = {}
    if parsed.get("drawer"):
        fields["drawer"] = parsed["drawer"]
    cats = []
    for it in parsed.get("items", []):
        label = it.get("short") or it.get("name") or ""
        code = it.get("code") or ""
        if not label and not code:
            continue
        cats.append(f"{label}（{code}）" if code else label)
    if cats:
        fields["tax_categories"] = "、".join(dict.fromkeys(cats))
    if rec is not None and not rec.get("issued_at") and parsed.get("request_time"):
        fields["issued_at"] = parsed["request_time"]
    return fields


def parse_invoice_xml(path) -> dict | None:
    """认 zip（数电票 XML 常态）和裸 XML；失败返回 None 不抛。"""
    try:
        raw = Path(path).read_bytes()
    except Exception:  # noqa: BLE001
        return None
    root = None
    if raw[:2] == b"PK":
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as z:
                for info in z.infolist():
                    if info.filename.lower().endswith((".xml",)):
                        root = ET.fromstring(z.read(info).decode("utf-8", "replace"))
                        break
        except Exception:  # noqa: BLE001
            return None
    else:
        try:
            root = ET.fromstring(raw.decode("utf-8", "replace"))
        except Exception:  # noqa: BLE001
            return None
    if root is None:
        return None
    try:
        return _parse_root(root)
    except Exception:  # noqa: BLE001
        return None
