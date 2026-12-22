"""台账镜像：把本地 ledger.jsonl 的记录单向同步到飞书多维表。

设计：本地 ledger 是唯一事实来源；多维表只是看板。任何同步失败都只记日志，
绝不阻塞开票流程。record_id 缓存在 ledger 记录的 bitable_record_id 字段里。
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from .feishu_client import FeishuClient, FeishuError

log = logging.getLogger(__name__)
TZ8 = timezone(timedelta(hours=8))

STATUS_MAP = {
    "pending": "待确认",
    "parsed": "待确认",
    "confirmed": "已确认",
    "filled": "已填写",
    "issued": "已开票",
    "delivered": "已交付",
    "failed": "失败",
    "needs_manual_check": "待人工核实",
    "cancelled": "已取消",
    "waiting_entity": "待切换主体",
    "waiting_login": "待登录",
}
INVOICE_TYPE_MAP = {"general": "数电票（普通发票）", "special": "数电票（增值税专用发票）"}
BUSINESS_TYPE_MAP = {
    None: "无", "": "无", "none": "无",
    "freight": "货物运输服务", "construction": "建筑服务",
    "lease": "不动产经营租赁服务", "passenger": "旅客运输服务",
}


def _num(v: Any) -> float | None:
    if v is None or v == "":
        return None
    try:
        return float(Decimal(str(v)))
    except Exception:
        return None


def _ts_ms(v: Any) -> int | None:
    """datetime / ISO 字符串 → epoch 毫秒 int（W-BIT3）。

    实勘（1254064 DatetimeFieldConvFail，10:50 真机 sync 6 条全拒）：飞书多维表
    日期字段要毫秒时间戳，不是 "YYYY-MM-DD HH:MM" 字符串。显示格式由飞书字段
    样式决定；缺失 → None（调用处不写 key，与占位列同口径）。"""
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        dt = v
    else:
        try:
            dt = datetime.fromisoformat(str(v))
        except Exception:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ8)
    return int(dt.timestamp() * 1000)


def _lines_text(rec: dict) -> str:
    out = []
    for ln in rec.get("lines") or []:
        rate = ln.get("tax_rate")
        rate_s = "免税" if rate in (0, 0.0, "0") else f"{float(rate) * 100:g}%"
        out.append(
            f"{ln.get('name', '')} × {ln.get('qty', '')} × {ln.get('price', '')} @{rate_s} = {ln.get('amount_with_tax', '')}"
        )
    fr = rec.get("freight") or {}
    if fr:
        out.append(f"运输：{fr.get('vehicle_type', '')} {fr.get('vehicle_no', '')} {fr.get('origin', '')}→{fr.get('destination', '')} 货物 {fr.get('cargo', '')}")
    return "\n".join(out)


SELECT_FIELDS = ("状态", "票类", "业务类型", "含税口径")   # 单选字段（bitable_fields.json: type=select, multiple 缺省=false）


def _select_multiples(field_defs: list[dict] | None) -> dict[str, bool]:
    """从飞书字段定义取各单选字段的 multiple（飞书单选要 str、多选要 list——
    1254062 SingleSelectFieldConvFail 的根因是写成了数组）。无定义时按
    config/bitable_fields.json 兜底（其 select 均未声明 multiple → False）。"""
    out: dict[str, bool] = {k: False for k in SELECT_FIELDS}
    if field_defs:
        for f in field_defs:
            name = f.get("field_name") or f.get("name")
            if name in out:
                out[name] = bool((f.get("property") or {}).get("multiple", False))
        return out
    try:
        cfg = json.loads((Path(__file__).resolve().parent.parent / "config" / "bitable_fields.json")
                         .read_text(encoding="utf-8"))
        for f in cfg:
            name = f.get("name") or f.get("field_name")
            if name in out:
                out[name] = bool(f.get("multiple", f.get("property", {}).get("multiple", False)))
    except Exception:  # noqa: BLE001   读不到模板就维持单选默认（与现有表结构一致）
        pass
    return out


def _tax_basis(rec: dict) -> str:
    """含税口径（W-BIT2，按 Chief 实际表两值；方案四值未建——偏离如实报）。
    申请显式注明（price_includes_tax_source=explicit）按申请；未注明按 D-3
    默认「不含税」（默认决策：部门「合计」默认不含税并在卡片标出）。"""
    src = rec.get("price_includes_tax_source")
    if src in (None, "", "fallback_false"):
        return "不含税"
    return "含税" if bool(rec.get("price_includes_tax")) else "不含税"


def _is_test(rec: dict) -> bool:
    """测试标（方案 §5）：备注含「测试」∨ last_dry_run=true。dry-run 进表打标用。"""
    if rec.get("last_dry_run"):
        return True
    return "测试" in str(rec.get("remark") or "")


_DELIVERY_MAP = {
    # W-CAP16 ③：展示层映射（ledger 仍存代码值/中文段原样——单一事实来源不变）
    "pdf_download": "飞书附件（PDF）",
    "发票文件下载": "飞书附件（PDF）",
    "飞书附件": "飞书附件（PDF）",
    "email": "税局邮箱代发",
    "税局邮箱代发": "税局邮箱代发",
}


def delivery_method_text(rec: dict) -> str:
    """交付方式 → 人读文本：按 + , ， 拆段各自映射，去重「 + 」连接；不认识的
    值原样保留（自动流程存中文段、deliver 存代码值，两种都认）。"""
    raw = str(rec.get("delivery_method") or "")
    if not raw:
        return ""
    parts, seen = [], set()
    for seg in re_split_delivery(raw):
        txt = _DELIVERY_MAP.get(seg, seg)
        if txt and txt not in seen:
            seen.add(txt)
            parts.append(txt)
    return " + ".join(parts)


def re_split_delivery(raw: str) -> list[str]:
    import re as _re
    return [s.strip() for s in _re.split(r"[+,，]", raw) if s.strip()]


def record_to_fields(rec: dict, entity: dict | None, field_defs: list[dict] | None = None,
                     namer=None) -> dict[str, Any]:
    """ledger 记录 → 多维表字段（字段名与 config/bitable_fields.json 一致）。

    W-CAP21 ③：传 namer（bot.bitable_fields.FieldNamer）时按线上实际列名输出
    （新旧名都认）；不传时行为与历史版本完全一致（旧名键）。"""
    buyer = rec.get("buyer") or {}
    applicant = rec.get("applicant_open_id")
    confirmed_by = rec.get("confirmed_by")
    approved_by = rec.get("approved_by")
    f: dict[str, Any] = {
        "申请单号": rec.get("request_id"),
        "主体": (entity or {}).get("name") or rec.get("entity_id"),
        "状态": [STATUS_MAP.get(rec.get("status"), rec.get("status"))],
        "来源": rec.get("source"),
        "申请群": rec.get("chat_id"),   # Q4：先存 chat_id 文本，零权限
        "测试": _is_test(rec),
        "购买方": buyer.get("name"),
        "购买方税号": buyer.get("tax_id"),
        "票类": [INVOICE_TYPE_MAP.get(rec.get("invoice_type", "general"), "数电票（普通发票）")],
        "业务类型": [BUSINESS_TYPE_MAP.get(rec.get("business_type"), "无")],
        "项目明细": _lines_text(rec),
        "含税口径": [_tax_basis(rec)],
        "单据号": rec.get("ref_no"),
        "备注": rec.get("remark") or rec.get("note"),
        "不含税金额": _num(rec.get("total_ex_tax")),
        "税额": _num(rec.get("total_tax")),
        "价税合计": _num(rec.get("total_with_tax")),
        "发票号码": rec.get("invoice_no"),
        "开票时间": _ts_ms(rec.get("issued_at")),
        "开票人": rec.get("drawer"),
        "税收分类": rec.get("tax_categories"),
        # W-CAP16 ②：开票人/税收分类来自票面 XML（真票固化：Drawer 人名、
        # 「简称（编码）」多行「、」连接）；没有值不写键（占位语义保持）
        "交付时间": _ts_ms(rec.get("delivered_at")),
        "交付方式": delivery_method_text(rec),
        "申请时间": _ts_ms(rec.get("created_at")),     # W-BIT2：申请时刻，非同步时刻
        "最后处理时间": _ts_ms(rec.get("updated_at")),  # W-BIT2：ledger 行更新时刻
        "错误信息": rec.get("error"),
    }
    if applicant:
        f["申请人"] = [{"id": applicant}]
    if confirmed_by:
        f["确认人"] = [{"id": confirmed_by}]
    if approved_by:
        f["复核人"] = [{"id": approved_by}]
    fields = {k: v for k, v in f.items() if v not in (None, "")}
    # D-LEDGER-1b：「错误信息」豁免空值过滤——PUT /records/{id} 增量语义下缺键=旧错误残留，
    # None/空时显式发 "" 清格；其余字段维持过滤不空写。
    # W1：单选字段按定义写 str/list（multiple=false → 裸字符串，true → 数组，修 1254062）
    mult = _select_multiples(field_defs)
    for name in SELECT_FIELDS:
        if name in fields:
            fields[name] = fields[name] if mult[name] else fields[name][0]
    err = f.get("错误信息")
    fields["错误信息"] = err if err else ""
    if namer is not None:
        # W-CAP21 ③：逻辑列名（财务名）→ 线上列名；未改名列原样
        from .bitable_fields import LEGACY_TO_FINANCE
        fields = {namer.col(LEGACY_TO_FINANCE.get(k, k)): v for k, v in fields.items()}
    return fields


def find_orphans(ledger, client, *, prefix: str = "INV") -> tuple[list[dict], list[dict], int]:
    """W-CAP21 ①c：孤儿行 = 表里有、本地台账没有的 <prefix>-* 行。

    返回 (orphans, protected, scanned_rows)：
    - orphans：可删（无发票号码）；
    - protected：孤儿但有发票号码 → 疑似本地误删，永不删、必须告警；
    - scanned_rows：表里该前缀总行数（对账用）。"""
    local_ids = set(ledger.all().keys())
    orphans: list[dict] = []
    protected: list[dict] = []
    scanned = 0
    for row in client.bitable_list_records(("申请单号", "发票号码")):
        rid = _norm_check_field(row.get("fields", {}).get("申请单号"))
        if not rid or not rid.startswith(prefix + "-"):
            continue
        scanned += 1
        if rid in local_ids:
            continue
        inv = _norm_check_field(row.get("fields", {}).get("发票号码"))
        item = {"request_id": rid, "record_id": row.get("record_id"), "invoice_no": inv or ""}
        (protected if inv else orphans).append(item)
    return orphans, protected, scanned


def _norm_check_field(v) -> str:
    """表字段值 → 单号文本（text 段拼接；数组/字符串都认）。"""
    if v is None:
        return ""
    if isinstance(v, list):
        parts = []
        for it in v:
            if isinstance(it, dict):
                parts.append(str(it.get("text") or ""))
            else:
                parts.append(str(it))
        return "".join(parts).strip()
    return str(v).strip()


def delete_orphans(client, orphans: list[dict]) -> tuple[list[str], list[str]]:
    """batch_delete 可删孤儿（一次 ≤500）。返回 (deleted_record_ids, failed)。"""
    deleted: list[str] = []
    failed: list[str] = []
    ids = [o["record_id"] for o in orphans if o.get("record_id")]
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        try:
            client.bitable_delete_records(chunk)
            deleted.extend(chunk)
        except Exception as e:  # noqa: BLE001
            failed.append(f"{chunk[:3]}…: {e}")
    return deleted, failed


def install_change_hook(ledger, client, settings: dict, *, statuses: tuple[str, ...] = ("cancelled",)) -> None:
    """W-CAP21 ①a：给 Ledger 装 on_change 钩子——转 cancelled（或 reset 回待确认）时
    同步多维表。多维表未启用时 sync 直接返回不产生请求；既有显式同步保留（多一次幂等 PUT）。"""
    def _on_change(rec: dict, kind: str, frm: str, to: str) -> None:
        if kind == "reset" or to in statuses:
            BitableSync(client, ledger, settings).sync(rec)
    ledger.on_change = _on_change


class BitableSync:
    def __init__(self, client: FeishuClient, ledger, settings: dict, enabled: bool | None = None):
        self.c = client
        self.ledger = ledger
        self.s = settings
        # 以 settings.bitable 为准（client.bitable 是同一份配置的旧副本）；enabled 可显式覆盖
        self.bt = dict(getattr(client, "bitable", {}) or {})
        self.bt.update(settings.get("bitable") or {})
        self.enabled = bool(self.bt.get("enabled")) if enabled is None else enabled

    def _namer(self):
        """W-CAP21 ③：字段定义 → FieldNamer（实例内复用；字段表读不到按
        settings.bitable.field_naming 兜底，默认旧名）。"""
        if getattr(self, "_namer_cached", False):
            return self._namer_value
        self._namer_cached = True
        from .bitable_fields import FieldNamer
        defs = self._field_defs()
        names = frozenset(f.get("field_name") for f in defs) if defs else None
        naming = (self.bt.get("field_naming") or "legacy")
        self._namer_value = FieldNamer(names, naming)
        return self._namer_value

    def sync(self, rec: dict, *, screenshot: str | Path | None = None,
             pdf: str | Path | None = None, preview: str | Path | None = None) -> str | None:
        """新增或更新一条镜像；返回 record_id，失败返回 None（只记日志）。
        W-BIT2：preview（preview_screenshot）→「预览截图」列，bitable_image 上传。"""
        if not self.enabled:
            return None
        try:
            rid = rec.get("bitable_record_id") or self.c.bitable_find_record(rec["request_id"])
            fields = record_to_fields(rec, self._entity(rec), self._field_defs(), namer=self._namer())
            # W-CAP16 真表首跑必修 A：rederive/sync 无显式参数但台账 files 有产物
            # → 也要走附件分支（补传三列），否则 files 兜底永远跑不到
            if screenshot or pdf or preview or (rec.get("files") or {}):
                fields.update(self._attachments(rec, screenshot, pdf, preview))
            rid = self.c.bitable_upsert(fields, rid)
            if rid and rid != rec.get("bitable_record_id"):
                self.ledger.update(rec["request_id"], bitable_record_id=rid)
            return rid
        except Exception as e:  # 镜像失败不影响主流程
            log.warning("多维表同步失败 %s: %s", rec.get("request_id"), e)
            return None

    def _entity(self, rec: dict) -> dict | None:
        from . import config as C
        try:
            return C.get_entity(self.s, rec.get("entity_id"))
        except Exception:
            return None

    def _field_defs(self) -> list[dict] | None:
        """飞书侧真实字段定义（W1）。失败返回 None（record_to_fields 按 JSON 模板兜底）。
        实例内缓存（成功/失败都记）——没 base:field:read 权限时每条 sync 不再白打失败请求。"""
        if getattr(self, "_field_defs_cached", False):
            return self._field_defs_value
        self._field_defs_cached = True
        try:
            self._field_defs_value = self.c.bitable_fields()
        except Exception as e:  # noqa: BLE001
            log.debug("取多维表字段定义失败，按模板兜底（本进程不再重试）: %s", e)
            self._field_defs_value = None
        return self._field_defs_value

    # W-BIT1 ①：截图（.png/.jpg 类）走图片类型上传，其余（PDF/OFD/XML）走文件类型
    _PARENT_TYPE_BY_KIND = {
        "票面截图": "bitable_image",
        "预览截图": "bitable_image",
    }

    def _attachments(self, rec: dict, screenshot, pdf, preview=None,
                     ofd=None, xml=None) -> dict:
        """上传附件并返回 {列名: [{file_token}]}。

        W-BIT1：① PNG 走 bitable_image、PDF/OFD/XML 走 bitable_file；② 幂等——按本地
        sha1 与 ledger 已记 (request_id, kind) 的 sha1 比对，一致且已有 token 则跳过上传；
        ③ ledger 记全部 kind（每 kind 一条 {kind, token, sha1, uploaded_at}，
        旧「只记首个 token」结构视为缺失，重传一次并升级）。
        W-BIT2：preview 参数 → kind「预览截图」（bitable_image）；kind 口径沿用
        W-BIT1 的中文列名（票面截图/预览截图/发票PDF）。
        W-CAP16：补传 发票OFD/发票XML（表结构 12-03 定的三列分开，此前一直空）；
        显式参数没有时回退 rec["files"]（pdf/ofd/xml 键）——rederive/`bitable sync`
        对存量票也能补传三列，已传过的按 sha1 复用 token 不重传。
        """
        import hashlib
        files = rec.get("files") or {}
        pdf = pdf or files.get("pdf")
        ofd = ofd or files.get("ofd")
        xml = xml or files.get("xml")
        out: dict[str, Any] = {}
        bt = self.bt
        # kind → 已记录的附件条目（新旧结构统一读；旧结构无 sha1 → 视为缺失走重传）
        prev: dict[str, dict] = {}
        for a in (rec.get("attachments") or []):
            k = a.get("kind") or a.get("name")
            if k and a.get("file_token"):
                prev[k] = a

        def upload(path, kind):
            p = Path(path)
            if not p.exists():
                return None
            sha1 = hashlib.sha1(p.read_bytes()).hexdigest()
            old = prev.get(kind) or {}
            if old.get("sha1") == sha1 and old.get("file_token"):
                return old["file_token"]   # ② 文件没变且已传过 → 复用 token，不重传
            parent_type = self._PARENT_TYPE_BY_KIND.get(kind, "bitable_file")
            with open(p, "rb") as fh:
                r = self.c.post_multipart(
                    "/drive/v1/medias/upload_all",
                    data={"parent_type": parent_type, "parent_node": bt["app_token"], "file_name": p.name, "size": str(p.stat().st_size)},
                    files={"file": (p.name, fh, "application/octet-stream")},
                )
            tok = r.get("file_token")
            if tok:
                # ③ 全部 kind 都记（同 kind 原地替换；从 ledger 读最新，避免用陈旧 rec
                # 覆盖掉刚记的另一个 kind）
                kept = [a for a in ((self.ledger.get(rec["request_id"]) or {}).get("attachments")
                                    or rec.get("attachments") or [])
                        if (a.get("kind") or a.get("name")) != kind]
                from datetime import datetime, timedelta, timezone
                stamp = datetime.now(timezone(timedelta(hours=8))).isoformat()
                self.ledger.update(rec["request_id"], attachments=[
                    *kept, {"kind": kind, "name": kind, "file_token": tok,
                            "sha1": sha1, "uploaded_at": stamp}])
            return tok
        tok = upload(screenshot, "票面截图") if screenshot else None
        if tok:
            out["票面截图"] = [{"file_token": tok}]
        tok = upload(pdf, "发票PDF") if pdf else None
        if tok:
            out["发票PDF"] = [{"file_token": tok}]
        tok = upload(ofd, "发票OFD") if ofd else None
        if tok:
            out["发票OFD"] = [{"file_token": tok}]
        tok = upload(xml, "发票XML") if xml else None
        if tok:
            out["发票XML"] = [{"file_token": tok}]
        tok = upload(preview, "预览截图") if preview else None
        if tok:
            out["预览截图"] = [{"file_token": tok}]
        return out


def sync_all(ledger, client: FeishuClient, settings: dict, statuses: set[str] | None = None) -> int:
    """补齐：把本地所有（或指定状态的）记录同步一遍；返回成功条数。"""
    bs = BitableSync(client, ledger, settings)
    if not bs.enabled:
        return 0
    n = 0
    for rec in ledger.list():
        if statuses and rec.get("status") not in statuses:
            continue
        if bs.sync(rec):
            n += 1
    return n
