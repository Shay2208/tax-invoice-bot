"""开票请求解析与校验。

Phase 1 输入 = data/inbox/*.json（人工按模板写）。Phase 2 = 群消息文本（parse_group_message，待实现）。
校验通过后回填 amount/tax/合计，供 ledger 入库。
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
TAX_ID_RE = re.compile(r"^[0-9A-Z]{15,20}$")  # 15/18/20 位 统一社会信用代码/纳税人识别号

REQUEST_SCHEMA = {
    "type": "object",
    "required": ["buyer", "lines"],
    "properties": {
        "request_id": {"type": "string"},
        "entity_id": {"type": "string"},
        "entity": {"type": "string", "description": "主体名称，用于 resolve_entity"},
        "invoice_type": {"enum": ["special", "general"]},
        "buyer": {
            "type": "object",
            "required": ["name"],
            "properties": {
                "name": {"type": "string", "minLength": 1},
                "tax_id": {"type": "string"},
                "address": {"type": "string"},
                "phone": {"type": "string"},
                "bank": {"type": "string"},
                "account": {"type": "string"},
                "email": {"type": "string"},
            },
        },
        "lines": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "required": ["name", "qty", "price", "tax_rate"],
                "properties": {
                    "name": {"type": "string", "minLength": 1},
                    "spec": {"type": "string"},
                    "unit": {"type": "string"},
                    "qty": {"type": "number", "exclusiveMinimum": 0},
                    "price": {"type": "number"},
                    "tax_rate": {"enum": [0, 0.01, 0.03, 0.05, 0.06, 0.09, 0.13]},
                    "amount": {"type": "number"},
                    "tax": {"type": "number"},
                },
            },
        },
        "remark": {"type": "string"},
        "price_includes_tax": {"type": "boolean"},
        "business_type": {"enum": ["none", "freight", "construction", "lease", "passenger"]},
        "freight": {
            "type": "object",
            "description": "货物运输服务特定信息（票面 特定信息-货物运输服务 表）",
            "properties": {
                "vehicle_type": {"type": "string"},
                "vehicle_no": {"type": "string"},
                "origin": {"type": "string"},
                "destination": {"type": "string"},
                "cargo": {"type": "string"},
            },
        },
        "ref_no": {"type": "string"},
        # ---- 红字（WP8 骨架；红字请求与蓝字共用本 schema，蓝字忽略这两项）----
        "request_type": {
            "enum": ["blue", "red"],
            "description": "blue=蓝字开具（默认），red=红字冲销",
        },
        "ref_invoice_no": {
            "type": "string",
            "description": "红字必填：原蓝字发票号码（20 位数字）",
        },
        "red_reason": {
            "type": "string",
            "description": "红字必填：红冲原因，**自由文本**。D-4 财务未答复原因枚举，不在此硬编码",
        },
        "total_ex_tax": {"type": "number"},
        "total_tax": {"type": "number"},
        "total_with_tax": {"type": "number"},
        "note": {"type": "string"},
    },
}

_validator = Draft202012Validator(REQUEST_SCHEMA)

# 红字请求（WP8）：不需要 buyer / lines，只要原蓝票号 + 红冲原因 + 主体。
# 单独一份 schema 做条件校验，避免把 REQUEST_SCHEMA 的 required 放宽后
# 让蓝字请求也漏掉 buyer/lines（那样会静默放过坏数据）。
RED_REQUEST_SCHEMA = {
    "type": "object",
    "required": ["ref_invoice_no", "red_reason"],
    "properties": {
        "request_id": {"type": "string"},
        "entity_id": {"type": "string"},
        "entity": {"type": "string"},
        "request_type": {"enum": ["red"]},
        "ref_invoice_no": {"type": "string", "minLength": 1},
        "red_reason": {"type": "string", "minLength": 1},
        "buyer": {"type": "object"},
        "lines": {"type": "array"},
        "remark": {"type": "string"},
        "ref_no": {"type": "string"},
    },
}
_red_validator = Draft202012Validator(RED_REQUEST_SCHEMA)


class ParseError(Exception):
    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("; ".join(errors))


def parse_request(data: dict[str, Any], settings: dict) -> dict:
    """校验一份开票请求 dict，返回规范化后的记录（未入库）。

    会：按 entity/entity_id 解析主体；缺 invoice_type 用主体默认；专票强制补全地址电话开户行账号；
    校验收票邮箱；回填每行 amount/tax 与三项合计。
    """
    # 部门"开票信息"格式（采购商品行不带税率）：税率按主体 item_rates[库内名] > default_tax_rate 补齐；仍缺则报错
    _fill_missing_rates(data, settings)
    is_red = str(data.get("request_type") or "blue") == "red"
    # 红字走独立 schema：只要原票号 + 原因（WP8）。蓝字仍走 REQUEST_SCHEMA（buyer/lines 必填）。
    validator = _red_validator if is_red else _validator
    lines0 = data.get("lines") if isinstance(data.get("lines"), list) else []
    # R-026（用户 12-09 16:2x）：明细第 4 段填的不是税率而是**税额**时，自动换算成税率。
    # 判据：① 该值不是合法税率写法（非 0/1/3/5/6/9/13、非「x%」、非「免税」）——由 _parse_kv_lines 标记 _fourth_is_tax_amount；
    #      ② 存在唯一一个合法税率 r，使「按 r 算出的税额」与该值相差 ≤ 0.02 元。
    # 口径：税额既可能对应「含税」也可能对应「不含税」两种算法，两种都试：
    #   - 只有一种口径能唯一换算 → 采用它；若与申请写的「含税：是/否」相反，**以税额为准**反推口径
    #     （真机样例：写「含税：是」但 8867.92×6%=532.08、合计 9400 整 → 实际是不含税），并在确认卡片显式标出。
    #   - 两种口径都能换算、或都换算不出 → 报错（绝不静默按免税开）。
    # 放在 schema 校验之前：第 ① 步若成立，tax_rate 暂置合法值让 schema 过，换算在这里完成。
    incl_declared = bool(data.get("price_includes_tax"))
    fourth_unknown: list[str] = []
    for ln in lines0:
        if not isinstance(ln, dict) or ln.get("_fourth_is_tax_amount") is None:
            continue
        given = float(ln.pop("_fourth_is_tax_amount"))
        try:
            base = float(ln["qty"]) * float(ln["price"])   # 含税口径：价税合计；不含税口径：不含税金额
        except Exception:  # noqa: BLE001  数字问题交给 schema 校验报错
            continue

        def _tax_of(r: float, incl: bool) -> float:
            return (base - round(base / (1 + r), 2)) if incl else round(base * r, 2)

        hits = {incl: [r for r in _LEGAL_RATES if abs(_tax_of(r, incl) - given) <= 0.02] for incl in (True, False)}
        same = hits[True] == hits[False] and len(hits[True]) == 1      # 两种口径结果相同（只有税率 0 会这样）
        if same:
            chosen_incl, r = incl_declared, hits[True][0]
        elif len(hits[incl_declared]) == 1:
            chosen_incl, r = incl_declared, hits[incl_declared][0]
        elif len(hits[not incl_declared]) == 1:
            chosen_incl, r = (not incl_declared), hits[not incl_declared][0]
        else:
            fourth_unknown.append(
                f"明细「{ln.get('name')}」第 4 段 {given:g} 既不是合法税率（0/1%/3%/5%/6%/9%/13%/免税）"
                f"也无法唯一换算成税额（含税口径各税率税额：{'、'.join('%.2f' % _tax_of(r, True) for r in _LEGAL_RATES)}；"
                f"不含税口径：{'、'.join('%.2f' % _tax_of(r, False) for r in _LEGAL_RATES)}），请写税率")
            ln["tax_rate"] = 0.06   # 仅用于过 schema；本行必然报错，不会被使用
            continue
        ln["tax_rate"] = r
        ln["tax_rate_source"] = "from_tax_amount"
        ln["_tax_amount_given"] = given
        if chosen_incl != incl_declared:
            data["price_includes_tax"] = chosen_incl
            data["_pit_from_tax_amount"] = True
            data["_pit_declared"] = incl_declared
    errors = [f"{'/'.join(map(str, e.path)) or '<root>'}: {e.message}" for e in validator.iter_errors(data)]
    errors += [f"明细「{ln['name']}」没写税率，且主体未配置 item_rates / default_tax_rate（消息里写成 名称|数量|单价|税率 即可）"
               for ln in lines0 if isinstance(ln, dict) and ln.pop("_rate_missing", False)]
    errors += fourth_unknown
    if errors:
        raise ParseError(errors)

    from . import config as C
    from .ledger import Ledger

    rec: dict[str, Any] = {k: v for k, v in data.items() if k != "entity"}
    if data.get("entity_id"):
        ent = C.get_entity(settings, data["entity_id"])
    elif data.get("entity"):
        ent = C.resolve_entity(settings, data["entity"])
        if ent is None:
            raise ParseError([f"无法按名称 {data['entity']!r} 唯一匹配主体"])
    else:
        ent = C.default_entity(settings)
    rec["entity_id"] = ent["entity_id"]

    # ---- 红字请求（WP8）：最小记录，不复用蓝字的明细/金额/发票类型那一整套 ----
    # 红字只需要"冲哪张票、为什么冲"，票面字段由平台按原蓝票带出。
    if is_red:
        rec["request_type"] = "red"
        rec["ref_invoice_no"] = str(rec["ref_invoice_no"]).strip()
        rec["red_reason"] = str(rec["red_reason"]).strip()
        rec.setdefault("invoice_type", ent.get("default_invoice_type", "general"))
        if errors:
            raise ParseError(errors)
        return rec

    # 项目信息维护库：明细名称优先按主体别名映射到库内名称；若配置了 items（库内清单），不在清单里的直接报错
    # R-026（用户 12-09 16:2x）：项目名支持模糊匹配——税局/ERP 复制来的名字常带税收分类前缀
    #（如「*生产生活服务*市场推广」），按「去前缀后与库内名互相包含」匹配；多条命中且无法唯一确定 → 报错列出候选，不猜。
    aliases = C.entity_item_aliases(settings, ent)
    items = C.entity_items(settings, ent)
    for ln in rec["lines"]:
        nm = str(ln["name"]).strip()
        if nm in aliases:
            ln["name_raw"] = nm
            ln["name"] = str(aliases[nm]).strip()
        elif items and ln["name"] not in items:
            hit = _fuzzy_item(nm, items)
            if hit is None:
                errors.append(f"项目信息维护库里没有「{ln['name']}」，请先在税局维护或改用库内名称（可用：{'、'.join(items[:8])}{'…' if len(items) > 8 else ''}）")
            elif isinstance(hit, list):
                errors.append(f"项目「{nm}」模糊匹配到多个库内项目，请写更完整的名称：{'、'.join(hit)}")
            else:
                ln["name_raw"] = nm
                ln["name"] = hit
                ln["name_fuzzy"] = True
        # W-CAP20 收尾：同名待定（扫描折叠后编码空）项目在解析期拦截，别让财务白确认一次 Y
        if C.item_pending_code(settings, ent["entity_id"], ln["name"]):
            errors.append(f"项目「{ln['name']}」税收分类编码待人工确定，暂不能开票（请财务在税局确认后告知）")

    # 购买方库（W-CAP20）：申请没写税号才按 config/buyers.yaml 补（名称/别名匹配）；
    # 库里可选 address/phone/bank/account 只补申请缺失的项。票种优先级：申请显式 > 购买方默认 > 主体默认。
    buyer = rec["buyer"]
    buyer_lookup = C.buyer_lookup(settings, str(buyer.get("name") or ""))
    if buyer_lookup:
        # 税号：申请没写才补；四件套（地址/电话/开户行/账号）：只补申请缺失的项
        if not str(buyer.get("tax_id") or "").strip() and buyer_lookup.get("tax_id"):
            buyer["tax_id"] = str(buyer_lookup["tax_id"])
        for k in ("address", "phone", "bank", "account"):
            if not str(buyer.get(k) or "").strip() and buyer_lookup.get(k):
                buyer[k] = str(buyer_lookup[k])
    itype = (data.get("invoice_type")
             or C.buyer_default_invoice_type(settings, buyer_lookup)
             or ent.get("default_invoice_type", "general"))
    rec["invoice_type"] = itype
    # 单价含税/不含税：请求显式给 > 主体默认 > False（不含税）。票面上对应"含税"开关
    # 记录来源，供确认卡片显式标注口径（D-3：部门格式常没写"含税"，默认值可能被误当成事实）
    if "price_includes_tax" in data and data.get("price_includes_tax") is not None:
        rec["price_includes_tax"] = bool(data["price_includes_tax"])
        if data.pop("_pit_from_tax_amount", False):
            rec["price_includes_tax_source"] = "from_tax_amount"
            rec["_pit_declared"] = bool(data.pop("_pit_declared", False))
        else:
            rec["price_includes_tax_source"] = "explicit"
    elif "default_price_includes_tax" in ent:
        rec["price_includes_tax"] = bool(ent["default_price_includes_tax"])
        rec["price_includes_tax_source"] = "entity_default"
    else:
        rec["price_includes_tax"] = False
        rec["price_includes_tax_source"] = "fallback_false"

    # R-026（用户 12-09 16:2x）：明细第 4 段是**税额**换算出的税率，必须与项目库税率一致，否则报错（不猜）。
    for ln in rec.get("lines") or []:
        if not isinstance(ln, dict) or ln.get("tax_rate_source") != "from_tax_amount":
            continue
        r = float(ln["tax_rate"])
        lib = C.entity_item_rates(settings, ent).get(ln["name"])
        if lib is not None and abs(float(lib) - r) > 1e-9:
            errors.append(f"明细「{ln['name']}」第 4 段 {ln.get('_tax_amount_given', 0):g} 换算出税率 {r:g}，"
                          f"但项目库税率是 {float(lib):g}，对不上，请确认")
    if errors:
        raise ParseError(errors)
    # 部门格式来源标记：这类消息常常整条都没写「含税：是/否」，含税口径只是取了默认值，
    # 确认卡片必须显式标出（D-3），不能让人以为申请人明确说了。
    rec["_dept_format"] = any(ln.pop("_dept_format", False) for ln in rec["lines"])
    buyer["tax_id"] = str(buyer.get("tax_id") or "").strip().upper().replace(" ", "")
    if not buyer["tax_id"]:
        errors.append(f"购买方 {buyer.get('name')!r} 没写税号，且 config/buyers.yaml 里没有匹配项（name/aliases），请补税号")
    elif not TAX_ID_RE.match(buyer["tax_id"]):
        errors.append(f"购买方税号格式不合法（15/18/20 位数字大写字母）: {buyer['tax_id']}")
    # R-024（用户 12-09 15:3x 税局实测）：专票购买方 地址/电话/开户行/账号 四项为非必选
    #（页面无 *），不再强制——写了就填进票面，没写留空；buyers.yaml 可选补全逻辑不变
    email = (buyer.get("email") or "").strip()
    if email and not EMAIL_RE.match(email):
        errors.append(f"邮箱格式不合法: {email}")
    # 货物运输服务（特定业务）：票面会多出 特定信息-货物运输服务 表，5 项全部必填
    freight_items = set(C.entity_freight_items(settings, ent))
    is_freight = (data.get("business_type") == "freight") or any(ln["name"] in freight_items for ln in rec["lines"])
    if is_freight:
        rec["business_type"] = "freight"
        fr = data.get("freight") or {}
        fr = {k: str(v).strip() for k, v in fr.items()}
        if fr.get("vehicle_type"):
            fr["vehicle_type"] = _VEHICLE_TYPE_WORDS.get(fr["vehicle_type"], fr["vehicle_type"])
        for k, label in FREIGHT_FIELDS.items():
            if not fr.get(k):
                errors.append(f"货物运输服务必须提供特定信息「{label}」")
        if fr.get("vehicle_type") and fr["vehicle_type"] not in VEHICLE_TYPES:
            errors.append(f"运输工具种类只认：{' / '.join(VEHICLE_TYPES)}，收到: {fr['vehicle_type']!r}")
        rec["freight"] = fr
    elif rec.get("freight"):
        rec.pop("freight", None)
    if errors:
        raise ParseError(errors)

    errs = Ledger.validate_amounts(rec)
    # 部门格式给了"合计开票金额"：与按明细算出的合计勾稽（含税模式对价税合计，不含税对不含税金额）
    total_stated = rec.pop("total_stated", None)
    if total_stated is not None:
        target = rec["total_with_tax"] if rec["price_includes_tax"] else rec["total_ex_tax"]
        if abs(float(total_stated) - float(target)) > 0.05:
            errs.append(f"消息里的合计开票金额 {total_stated} ≠ 按明细算出的{'价税合计' if rec['price_includes_tax'] else '不含税金额'} {target}")
    if errs:
        raise ParseError(errs)
    return rec


def _fill_missing_rates(data: dict, settings: dict) -> None:
    """部门格式"采购商品"行没有税率：按主体 item_rates[库内名] > default_tax_rate 补；补不上标记 _rate_missing。"""
    lines = data.get("lines") if isinstance(data.get("lines"), list) else []
    if not lines or not any(isinstance(ln, dict) and ln.get("tax_rate") is None for ln in lines):
        return
    from . import config as C
    try:
        if data.get("entity_id"):
            ent = C.get_entity(settings, data["entity_id"])
        elif data.get("entity"):
            ent = C.resolve_entity(settings, data["entity"]) or C.default_entity(settings)
        else:
            ent = C.default_entity(settings)
    except Exception:  # noqa: BLE001  主体问题交给后面的校验报错
        return
    if not ent:
        return
    item_rates = C.entity_item_rates(settings, ent)
    aliases = C.entity_item_aliases(settings, ent)
    for ln in lines:
        if not isinstance(ln, dict) or ln.get("tax_rate") is not None:
            continue
        lib_name = aliases.get(str(ln.get("name", "")).strip(), ln.get("name"))
        rate = item_rates.get(lib_name)
        if rate is None:
            rate = C.entity_default_tax_rate(settings, ent)
        if rate is None:
            ln["_rate_missing"] = True
            ln["tax_rate"] = 0
        else:
            ln["tax_rate"] = rate


def load_inbox_file(path: Path | str, settings: dict) -> dict:
    p = Path(path)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise ParseError([f"{p.name}: JSON 解析失败 {e}"]) from e
    return _parse_request_reply_safe(data, settings)


def _parse_request_reply_safe(data: dict, settings: dict) -> dict:
    """W-CAP20 必补建议①：配置类 ConfigError（未知主体/items/buyers 文件问题等）
    转 ParseError，让 listener 走回复通道回给申请人，而不是静默进错误日志。"""
    from . import config as _C
    try:
        return parse_request(data, settings)
    except _C.ConfigError as e:
        raise ParseError([str(e)]) from e


def parse_group_message(text: str, settings: dict, default_entity_id: str | None = None) -> dict:
    """群/私聊消息文本 → 请求（Phase 2）。两种输入都认：
    ① 消息里带 JSON（```json 代码块 或 直接一个 {…} 含 buyer+lines）→ 直接走 parse_request；
    ② 逐行 key：value 模板（见 GROUP_TEMPLATE）。解析失败的错误信息用于让机器人回模板。
    default_entity_id：消息里没写主体时用它（私聊按发信人默认），再没有才用 settings 的 is_default。
    """
    raw = (text or "").replace("\r\n", "\n")
    # 飞书 @ 占位（@_user_1）与 "开票/申请开票" 引导词不参与解析
    raw = re.sub(r"@_user_\d+", "", raw)
    data = _try_json_block(raw)
    if data is None:
        data = _parse_kv_lines(raw)
    if default_entity_id and not data.get("entity") and not data.get("entity_id"):
        data["entity_id"] = default_entity_id
    return _parse_request_reply_safe(data, settings)


def _try_json_block(text: str) -> dict | None:
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    cand = m.group(1) if m else None
    if cand is None:
        s = text.find("{")
        e = text.rfind("}")
        if s != -1 and e > s:
            cand = text[s:e + 1]
    if not cand:
        return None
    try:
        obj = json.loads(cand)
    except json.JSONDecodeError:
        return None
    return obj if isinstance(obj, dict) and "buyer" in obj and "lines" in obj else None


_KEY_ALIASES = {
    "主体": "entity", "公司": "entity", "开票方": "entity", "单位": "entity", "主体名称": "entity",
    "票类": "invoice_type", "类型": "invoice_type", "发票类型": "invoice_type", "票种": "invoice_type",
    "购买方": "buyer.name", "购买方名称": "buyer.name", "客户": "buyer.name", "客户名称": "buyer.name", "购方": "buyer.name", "购方名称": "buyer.name",
    "公司名称": "buyer.name", "购方公司": "buyer.name", "客户公司": "buyer.name",
    "税号": "buyer.tax_id", "纳税人识别号": "buyer.tax_id", "信用代码": "buyer.tax_id", "统一社会信用代码": "buyer.tax_id",
    "地址": "buyer.address", "地址电话": "buyer.address", "电话": "buyer.phone", "联系电话": "buyer.phone",
    "开户行": "buyer.bank", "银行": "buyer.bank", "开户银行": "buyer.bank",
    "账号": "buyer.account", "账户": "buyer.account", "银行账号": "buyer.account", "卡号": "buyer.account",
    "邮箱": "buyer.email", "邮箱地址": "buyer.email", "邮箱号": "buyer.email",
    "明细": "line", "项目": "line", "行": "line", "明细行": "line", "发票明细": "line",
    # 部门"开票信息"格式（2026-11-30 实样）："采购商品：" 后跟 编号.商品名，数量单位，单价X，合计Y元；
    "采购商品": "line", "商品": "line", "商品明细": "line", "开票内容": "line", "采购明细": "line", "产品": "line",
    "合计开票金额": "total_stated", "合计金额": "total_stated", "开票金额": "total_stated", "总金额": "total_stated", "合计": "total_stated",
    "备注": "remark", "发票备注": "remark", "说明": "remark",
    "单据号": "ref_no", "订单号": "ref_no", "单号": "ref_no", "运单号": "ref_no",
    "业务类型": "business_type", "特定业务": "business_type",
    "含税": "price_includes_tax", "单价含税": "price_includes_tax", "是否含税": "price_includes_tax",
    # 货物运输服务特定信息（票面 特定信息-货物运输服务）
    "运输工具种类": "freight.vehicle_type", "运输工具": "freight.vehicle_type", "车辆类型": "freight.vehicle_type", "工具种类": "freight.vehicle_type",
    "车牌": "freight.vehicle_no", "车牌号": "freight.vehicle_no", "运输工具牌号": "freight.vehicle_no", "牌号": "freight.vehicle_no",
    "起运地": "freight.origin", "起始地": "freight.origin", "出发地": "freight.origin",
    "到达地": "freight.destination", "目的地": "freight.destination",
    "货物名称": "freight.cargo", "运输货物名称": "freight.cargo", "货物": "freight.cargo", "运输货物": "freight.cargo",
}
FREIGHT_FIELDS = {"vehicle_type": "运输工具种类", "vehicle_no": "运输工具牌号", "origin": "起运地", "destination": "到达地", "cargo": "运输货物名称"}
VEHICLE_TYPES = ["铁路运输", "公路运输", "水路运输", "航空运输", "管道运输", "其他运输工具"]  # 票面下拉实勘 2026-11-28
_VEHICLE_TYPE_WORDS = {"公路": "公路运输", "汽车": "公路运输", "货车": "公路运输", "铁路": "铁路运输", "火车": "铁路运输",
                       "水路": "水路运输", "船": "水路运输", "船舶": "水路运输", "航空": "航空运输", "飞机": "航空运输",
                       "管道": "管道运输", "其他": "其他运输工具"}
_YES = {"是", "含税", "y", "yes", "true", "1"}
_NO = {"否", "不含税", "n", "no", "false", "0"}
_INVOICE_TYPE_WORDS = {"普票": "general", "普通发票": "general", "普通": "general", "电子普通发票": "general",
                       "专票": "special", "专用发票": "special", "专用": "special", "电子专用发票": "special"}
_BUSINESS_TYPE_WORDS = {"无": "none", "货物运输服务": "freight", "运输服务": "freight", "货物运输": "freight",
                        "建筑服务": "construction", "不动产经营租赁": "lease", "旅客运输服务": "passenger", "旅客运输": "passenger"}


def _fuzzy_item(name: str, items: list[str]) -> str | list[str] | None:
    """R-026：项目名模糊匹配库内清单。返回库内名（唯一命中）/ 候选列表（多条命中）/ None（无命中）。

    规则（从严到宽）：
    1. 去「*…*」税收分类前缀、去空白与常见分隔符后，与库内名规范化后完全相等 → 命中；
    2. 库内名规范化后是输入的**后缀**（「*生产生活服务*市场推广」→ 市场推广）或输入是库内名的后缀
       （「市场推广服务」→ 市场推广）→ 候选；候选唯一才命中，多条返回列表让申请人写全。
    """
    def norm(s: str) -> str:
        s = re.sub(r"\*[^*]*\*", "", s)                    # *生产生活服务*
        s = re.sub(r"[\s　()（）\[\]【】·・\-—_/\\,，。.、]+", "", s)
        return s.lower()

    n = norm(name)
    if not n:
        return None
    exact = [it for it in items if norm(it) == n]
    if len(exact) == 1:
        return exact[0]
    suffix = [it for it in items if (ni := norm(it)) and (n.endswith(ni) or ni.endswith(n)) and min(len(n), len(ni)) >= 2]
    if len(suffix) == 1:
        return suffix[0]
    if len(suffix) > 1:
        # 有更长的命中（如「国际货物运输代理服务」优先于「运输服务」）→ 取最长者
        longest = max(len(norm(it)) for it in suffix)
        top = [it for it in suffix if len(norm(it)) == longest]
        return top[0] if len(top) == 1 else top
    # 3. 包含匹配：库内名出现在输入里（前后可有前缀/后缀，如「市场推广服务」「国际货物运输」）
    contains = [it for it in items if (ni := norm(it)) and len(ni) >= 2 and ni in n]
    if len(contains) == 1:
        return contains[0]
    if len(contains) > 1:
        longest = max(len(norm(it)) for it in contains)
        top = [it for it in contains if len(norm(it)) == longest]
        return top[0] if len(top) == 1 else top
    return None


def _num(s: str) -> float:
    s = s.strip().replace(",", "").replace("，", "")
    return float(s)


# 哪些 key 单独成行时，后续行按部门格式明细解析
_ITEM_HEADER_KEYS = {"明细", "项目", "行", "明细行", "发票明细", "采购商品", "商品", "商品明细", "开票内容", "采购明细", "产品"}
_DEPT_ITEM_RES = (
    # 1.大疆Osmo Pocket4 标准套装，30台，单价2570，合计77100元；   （编号/单位/元/分号/句号 都可省）
    re.compile(r"^(?:\d+[.、．)]\s*)?(?P<name>.+?)[，,]\s*(?P<qty>\d+(?:\.\d+)?)\s*(?P<unit>[^0-9，,;；.。\s]{0,4})?\s*[，,]\s*"
               r"单价\s*(?P<price>\d+(?:\.\d+)?)\s*[，,]\s*(?:合计|金额|小计|共计)\s*(?P<amount>\d+(?:\.\d+)?)\s*元?\s*[;；。.]?\s*$"),
    # 名称，30台，单价2570（没写合计）
    re.compile(r"^(?:\d+[.、．)]\s*)?(?P<name>.+?)[，,]\s*(?P<qty>\d+(?:\.\d+)?)\s*(?P<unit>[^0-9，,;；.。\s]{0,4})?\s*[，,]\s*"
               r"单价\s*(?P<price>\d+(?:\.\d+)?)\s*元?\s*[;；。.]?\s*$"),
    # 名称|数量|单价（模板格式的三段式，税率靠主体配置补）
    re.compile(r"^(?P<name>[^|｜]+)[|｜]\s*(?P<qty>\d+(?:\.\d+)?)\s*[|｜]\s*(?P<price>\d+(?:\.\d+)?)\s*[|｜]?\s*$"),
)


def _parse_dept_item(s: str) -> dict | None:
    """部门格式明细行 → {name, qty, unit, price, amount, tax_rate: None}；认不出返回 None。

    `_dept_format=True` 标记"这是部门『采购商品』那种行"——这种来源本就常没写「含税」，
    确认卡片要据此显式标出含税口径（D-3）。第三段式（名称|数量|单价）不算部门格式。
    """
    s = s.strip().rstrip(";；。.").strip()
    for idx, rx in enumerate(_DEPT_ITEM_RES):
        m = rx.match(s)
        if not m:
            continue
        g = m.groupdict()
        item: dict[str, Any] = {"name": g["name"].strip(" ：:"), "qty": _num(g["qty"]), "price": _num(g["price"]), "tax_rate": None}
        if g.get("unit"):
            item["unit"] = g["unit"].strip()
        if g.get("amount"):
            item["amount"] = _num(g["amount"])
        if idx < 2:
            item["_dept_format"] = True
        return item
    return None


def _tax_rate(s: str) -> float:
    s = s.strip().replace("％", "%")
    if s in ("免税", "免", "0%", "0"):
        return 0.0
    if s.endswith("%"):
        v = _num(s[:-1]) / 100
    else:
        v = _num(s)
        if v > 1:          # "6" 当作 6%
            v = v / 100
    return round(v, 4)


_LEGAL_RATES = (0.0, 0.01, 0.03, 0.05, 0.06, 0.09, 0.13)


def _is_legal_rate_value(s: str) -> bool:
    """第 4 段是不是「税率写法」：0/免税/x%（任意百分数，非法值交给 schema 报错）/或恰好等于某档合法税率的裸数（6 → 6%）。

    带 % 一律视为税率写法（不做税额换算）；只有**不带 % 的纯数字**才可能是税额。
    """
    t = s.strip().replace("％", "%")
    if t in ("免税", "免"):
        return True
    if t.endswith("%"):
        return True
    try:
        v = _num(t)
    except Exception:  # noqa: BLE001
        return False
    return any(abs(v - r) < 1e-9 for r in _LEGAL_RATES) or any(abs(v / 100 - r) < 1e-9 for r in _LEGAL_RATES if r > 0)


def _parse_fourth(s: str) -> tuple[float | None, float | None]:
    """明细第 4 段 → (tax_rate, 疑似税额)。税率写法 → (值, None)（非法税率原样返回，交给 schema 报错）；
    否则 → (None, 该数值) 交给 R-026 换算。"""
    if _is_legal_rate_value(s):
        return _tax_rate(s), None
    try:
        return None, _num(s)
    except Exception:  # noqa: BLE001  非数字：返回 (None, None)，由 _parse_kv_lines 记为坏行
        return None, None


def _parse_kv_lines(text: str) -> dict:
    """逐行 key：value → 请求 dict（不校验，校验交给 parse_request）。明细行用 | 或 、/ 空格分隔 名称|数量|单价|税率。"""
    data: dict[str, Any] = {"buyer": {}, "lines": []}
    first = True
    in_items = False   # 部门格式："采购商品：" 之后跟若干 "1.商品名，30台，单价2570，合计77100元；" 行
    for ln in text.split("\n"):
        s = ln.strip().lstrip("-*•").strip()
        if not s:
            continue
        if first:  # 首行允许只有引导词
            first = False
            if re.fullmatch(r"(申请)?开票(申请)?[!！。]?", s):
                continue
        m = re.match(r"^([^:：]{1,12})[:：]\s*(.*)$", s)
        if in_items and not (m and m.group(1).strip() in _KEY_ALIASES):
            # 部门格式明细行（可能跨行：上一行以"；"结尾才算一条）
            item = _parse_dept_item(s)
            if item:
                data["lines"].append(item)
            elif "单价" in s or re.match(r"^\d+[.、．)]\s*\S", s):   # 像明细但认不出 → 报错；寒暄忽略
                data.setdefault("_bad_lines", []).append(s)
            continue
        if not m:
            continue  # 自由文本行忽略（模板外的寒暄）
        key, val = m.group(1).strip(), m.group(2).strip()
        if key in _KEY_ALIASES and not val:   # "明细：" 单独一行，内容在下一行
            in_items = (key in _ITEM_HEADER_KEYS)
            continue
        k = _KEY_ALIASES.get(key)
        if k is None:
            continue
        in_items = False
        if k == "total_stated":
            v = re.sub(r"[^\d.]", "", val)
            if v:
                data["total_stated"] = _num(v)
            continue
        if k == "line":
            item = _parse_dept_item(val)
            if item:
                data["lines"].append(item)
                in_items = True
                continue
            parts = [p.strip() for p in re.split(r"[|｜]", val)]
            if len(parts) < 4:
                parts = [p.strip() for p in re.split(r"[\s、,，]+", val) if p.strip()] if len(re.split(r"[\s、,，]+", val)) >= 4 else parts
            if len(parts) >= 4:
                rate, maybe_tax = _parse_fourth(parts[3])
                if rate is None and maybe_tax is None:
                    data.setdefault("_bad_lines", []).append(val)      # 第 4 段非数字：按坏行报错
                    continue
                line = {"name": parts[0], "qty": _num(parts[1]), "price": _num(parts[2]), "tax_rate": rate if rate is not None else 0.06}
                if maybe_tax is not None:
                    line["_fourth_is_tax_amount"] = maybe_tax
                data["lines"].append(line)
            elif parts and parts[0]:
                data.setdefault("_bad_lines", []).append(val)
            continue
        if k == "invoice_type":
            data[k] = _INVOICE_TYPE_WORDS.get(val, val)
            continue
        if k == "business_type":
            data[k] = _BUSINESS_TYPE_WORDS.get(val, val)
            continue
        if k == "price_includes_tax":
            v = val.lower().replace("价", "")
            if v in _YES:
                data[k] = True
            elif v in _NO:
                data[k] = False
            else:
                raise ParseError([f"含税一栏只认 是/否（含税/不含税），收到: {val!r}"])
            continue
        if k.startswith("buyer."):
            data["buyer"][k.split(".", 1)[1]] = val
        elif k.startswith("freight."):
            data.setdefault("freight", {})[k.split(".", 1)[1]] = val
        else:
            data[k] = val
    if data.get("_bad_lines"):
        raise ParseError([f"明细行无法识别，请按 名称|数量|单价|税率（如 运输服务|1|10000|9%）或 名称，数量单位，单价X，合计Y（如 大疆Osmo，30台，单价2570，合计77100元）填写。无法识别: {'; '.join(data['_bad_lines'])}"])
    return data


GROUP_TEMPLATE = """开票
主体：{entities}
票类：普票/专票
购买方：客户全称
税号：91440400XXXXXXXXXX
地址：xxx（选填）
电话：xxx（选填）
开户行：xxx（选填）
账号：xxx（选填）
邮箱：xxx@xx.com（选填，收票）
含税：是/否（单价是否含税；不写按主体默认）
明细：项目名称|数量|单价|税率（如：运输服务|1|10000|9%，多行就写多行"明细："；国际货物运输写 免税）
备注：xxx
—— 项目为 运输服务（货物运输服务）时必填以下 5 行 ——
运输工具种类：公路运输（可选：铁路运输/公路运输/水路运输/航空运输/管道运输/其他运输工具）
车牌：粤CXXXXX
起运地：珠海
到达地：上海
货物名称：xxx"""


def format_group_template(settings: dict) -> str:
    """机器人回复用的填写模板，主体一栏列出可选名称。"""
    from . import config as C
    names = " / ".join(e["name"] for e in settings.get("entities", [])) or "（settings.yaml 未配置主体）"
    return GROUP_TEMPLATE.format(entities=names)
