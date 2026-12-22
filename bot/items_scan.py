# -*- coding: utf-8 -*-
"""W-CAP20 步骤 4：税局「项目信息维护库」只读扫描 + 与 config/items.<id>.yaml 对比/合并。

用法：runner.py items scan <entity_id> [--compare|--write]
- 前置拒跑（runner 侧调用这里的谓词）：重登中（auto-relogin-<eid>.pid 且 pid 活）、台账有在途单。
- 扫描全程只读：点行尾 ⋯ 开抽屉、空查询、逐页读；不填购买方/金额、不点「发票开具」。
- 后台标签页（sess._new_background_page，照 probe_logged_in_fresh_page 写法临时换 sess.page，finally 还原+关页）。
- 当前身份 sess.goto_home() + C.current_entity_id 核对；收尾再核一次，不一致丢弃结果（防中途被切主体）。
- 同名多行不互相覆盖：--write 每个名称只写一条（税率与现有配置对得上的优先，否则第一行），
  其余折叠进该条 duplicates 字段。

真机扫描由 Chief 跑；本模块纯替身可测（不碰 9222）。
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from . import config as C
from . import tax_blue as TB

log = logging.getLogger(__name__)

# 台账在途单状态（架构师 17:36 收窄）：confirmed/filled 才拒跑——parsed 等确认
# 不占开票页，不必拦；拒跑时把挡路单号列出来（inflight_records）。
INFLIGHT_STATUSES = ("confirmed", "filled", "waiting_entity",
                     "waiting_login")   # W-CAP22 收尾包 2：待登录单重试到期会抢浏览器


class ItemsScanError(Exception):
    """items scan 失败（可读消息，runner 打印后 rc=1）。"""


def relogin_in_progress(settings: dict, entity_id: str) -> bool:
    """重登中拒跑判据：data/run/auto-relogin-<eid>.pid 存在且 pid 活（复用 detached.pid_alive）。"""
    pid_file = C.data_dir(settings) / "run" / f"auto-relogin-{entity_id}.pid"
    if not pid_file.exists():
        return False
    try:
        pid = int(pid_file.read_text(encoding="utf-8").strip() or "0")
    except ValueError:
        return False
    if not pid:
        return False
    from . import detached
    return bool(detached.pid_alive(pid))


def inflight_records(ledger: Any) -> list[dict]:
    """在途单明细（单号+状态），拒跑时给 runner 列挡路单号。"""
    out: list[dict] = []
    try:
        for rec in ledger.list():
            if (rec.get("status") or "") in INFLIGHT_STATUSES:
                out.append({"request_id": rec.get("request_id") or "?",
                            "status": rec.get("status")})
    except Exception as e:  # noqa: BLE001
        raise ItemsScanError(f"台账读不了，宁可不扫: {e}") from e
    return out


def has_inflight(ledger: Any) -> bool:
    """台账有在途单 → 拒跑。"""
    try:
        for rec in ledger.list():
            if (rec.get("status") or "") in INFLIGHT_STATUSES:
                return True
    except Exception as e:  # noqa: BLE001
        raise ItemsScanError(f"台账读不了，宁可不扫: {e}") from e
    return False


_RATE_PCT = re.compile(r"^(\d+(?:\.\d+)?)\s*%$")


def parse_rate(text: str) -> float | None:
    """税率单元格 → 小数（免税=0；6%→0.06）；解析不了返回 None。"""
    t = (text or "").strip()
    if not t:
        return None
    if "免税" in t:
        return 0.0
    m = _RATE_PCT.match(t)
    return round(float(m.group(1)) / 100, 6) if m else None


# ---------- 扫描（页面动作） ----------

def scan(sess: Any, settings: dict, entity: dict) -> list[dict]:
    """进票面 → 开抽屉 → 空查询逐页读。返回 [{name, tax_rate, tax_code, tax_category, raw_rate}]。

    非目标主体 / 收尾身份漂移 → ItemsScanError（丢弃，不写盘）。"""
    from .entity_switch import current_entity_id
    name = str(entity.get("name") or "")
    tax_id = str(entity.get("tax_id") or "")
    blue = C.load_selectors(settings, "blue_issue")
    old_page = sess.page
    pg = sess._new_background_page()
    sess.page = pg
    try:
        # 当前身份核对（本轮不自动切）
        sess.goto_home()
        if "tpass." in (getattr(pg, "url", "") or ""):
            raise ItemsScanError("会话已失效（回首页落到 tpass 登录页），请先登录再扫")
        cid = current_entity_id(settings, _body(pg))
        if cid != entity.get("entity_id"):
            raise ItemsScanError(
                f"当前身份不是 {entity.get('entity_id')}（读到 {cid or '未知'}），本轮不自动切，请先人工切换")
        try:
            TB.open_makeout_page(sess, blue, "general", expect_entity=name)
        except TB.EntityMismatch as e:
            _shot(pg, "entity-mismatch")
            raise ItemsScanError(f"进票面主体核对失败: {e}") from e

        rows = _scan_drawer(sess, pg, blue)
        log.info("items scan：%d 行（%s）", len(rows), entity.get("entity_id"))

        # 收尾校验：回首页再读一次身份，不一致丢弃
        sess.goto_home()
        cid2 = current_entity_id(settings, _body(pg))
        if cid2 != entity.get("entity_id"):
            _shot(pg, "identity-drift")
            raise ItemsScanError(f"扫描结束后身份漂移（读到 {cid2 or '未知'}），本次结果丢弃")
        return rows
    finally:
        sess.page = old_page
        try:
            pg.close()
        except Exception:  # noqa: BLE001
            pass


def _body(pg: Any) -> str:
    try:
        return str(pg.evaluate("() => (document.body && document.body.innerText || '')") or "")
    except Exception:  # noqa: BLE001
        return ""


def _shot(pg: Any, name: str) -> str | None:
    try:
        return pg.screenshot()
    except Exception:  # noqa: BLE001
        return None


def _scan_drawer(sess: Any, pg: Any, blue: dict) -> list[dict]:
    """点第 1 行行尾 ⋯ → 抽屉空查询 → 逐页读（≤20 页，首页重复即停）。"""
    L = blue["lines"]
    d = L["item_drawer"]
    cols = d["columns"]
    more_sel = TB._fmt_row(L["item_more_button"]["selector"], 0)   # 行号 0 基（_fmt_row 内部 +1）
    pg.locator(more_sel).first.click()
    pg.locator(d["container"]).first.wait_for(state="visible", timeout=15000)
    sess.delay(1500, 2000)

    def rows_now() -> list[dict]:
        rows = pg.locator(f"{d['rows'] if d.get('rows') else d['container'] + ' tbody tr'}")
        n = rows.count()
        out = []
        for r in range(n):
            tds = rows.nth(r).locator("td")
            cells = [tds.nth(k).inner_text().strip() for k in range(tds.count())]
            out.append(_row_item(cells, cols))
        return out

    # 空查询
    pg.locator(d["search_input"]).first.fill("")
    pg.locator(d["query_button"]).first.click()
    sess.delay(1800, 2400)
    all_rows = rows_now()

    pages = 1
    while pages < 20:
        nxt = pg.locator(f"{d['container']} .t-pagination [class*='next']").first
        try:
            cls = nxt.get_attribute("class") or ""
            if "disabled" in cls or nxt.get_attribute("disabled") is not None:
                break
        except Exception:  # noqa: BLE001
            break
        prev_first = all_rows[0]["name"] if all_rows else None
        try:
            nxt.click()
        except Exception:  # noqa: BLE001
            break
        sess.delay(1600, 2200)
        new_rows = rows_now()
        if not new_rows or (new_rows[0]["name"] == prev_first):
            break
        pages += 1
        all_rows.extend(new_rows)

    try:
        pg.locator(d["close"]).first.click()
        sess.delay(600, 900)
    except Exception:  # noqa: BLE001   关抽屉失败不影响已读到的数据
        pass
    return all_rows


def _row_item(cells: list[str], cols: dict) -> dict:
    """按 columns 映射取 项目名称/税率/编码/分类简称。"""
    def cell(key: str) -> str:
        i = int(cols.get(key, -1))
        return cells[i] if 0 <= i < len(cells) else ""
    raw_rate = cell("rate")
    return {
        "name": cell("name"),
        "raw_rate": raw_rate,
        "tax_rate": parse_rate(raw_rate),
        "tax_code": cell("code"),
        "tax_category": cell("short_name"),
    }


# ---------- 对比 / 合并写 ----------

def _existing_entries(settings: dict, entity: dict) -> list[dict]:
    """现配置条目：items.<id>.yaml 优先；缺失则从内联字段拼一份（首次 --write 的种子）。"""
    entries = C.load_items_file(settings, entity["entity_id"])
    if entries is not None:
        return [dict(e) for e in entries]
    names = C.entity_items(settings, entity)
    rates = C.entity_item_rates(settings, entity)
    aliases = C.entity_item_aliases(settings, entity)
    freight = set(C.entity_freight_items(settings, entity))
    codes = C.entity_item_codes(settings, entity)
    return [{"name": n,
             "tax_rate": rates.get(n),
             "tax_code": codes.get(n, ""),
             "aliases": [a for a, tgt in aliases.items() if tgt == n],
             "freight": n in freight,
             "verified": False}
            for n in names]


def _norm_rate(v) -> float | None:
    if v is None:
        return None
    try:
        return round(float(v), 6)
    except (TypeError, ValueError):
        return None


def build_merged(entries: list[dict], scanned: list[dict], scanned_at: str) -> tuple[list[dict], dict]:
    """扫描结果合并进现有条目（纯函数）。

    规则（架构师补充①）：同名多行不互相覆盖——每个名称只落一条（税率与现有配置对得上的
    优先，否则第一行），其余折叠进 duplicates；税局已没有的标 missing_in_bureau 不删；
    更新过/新建的标 verified: true + scanned_at。
    返回 (merged_entries, summary)。
    """
    out = [dict(e) for e in entries]
    used_scanned: set[int] = set()
    matched_existing: set[int] = set()
    matched_names: set[str] = set()      # 步骤 1 已精确命中的名称，步骤 2 跳过

    # 1) 名称+编码 精确命中 → 更新税率/简称/verified
    for si, row in enumerate(scanned):
        for ei, e in enumerate(out):
            if e.get("name") == row["name"] and str(e.get("tax_code") or "") == str(row["tax_code"]):
                e["tax_rate"] = row["tax_rate"]
                if row.get("tax_category"):
                    e["tax_category"] = row["tax_category"]
                e["verified"] = True
                e["scanned_at"] = scanned_at
                e.pop("missing_in_bureau", None)
                used_scanned.add(si)
                matched_existing.add(ei)
                matched_names.add(row["name"])
                break

    # 2) 剩余扫描行：按名称分组，每组只落一条
    by_name: dict[str, list[int]] = {}
    for si, row in enumerate(scanned):
        if si in used_scanned:
            continue
        by_name.setdefault(row["name"], []).append(si)

    for name, sis in by_name.items():
        if name in matched_names:
            # 步骤 1 已按名称+编码命中：剩余同名行折叠进该条目 duplicates
            target = next(e for e in out if e.get("name") == name)
            dups = [{"tax_code": scanned[si]["tax_code"], "tax_rate": scanned[si]["tax_rate"],
                     "tax_category": scanned[si].get("tax_category") or ""} for si in sis]
            if dups:
                target["duplicates"] = dups
            continue
        group = [scanned[si] for si in sis]
        existing = next((e for e in out if e.get("name") == name), None)
        # 架构师 17:36 必改：同名组编码不能猜。组内编码唯一 → 照旧落码 verified:true；
        # 编码多个且没有一行等于现有条目编码（同名待定）→ tax_code/tax_category 留空、
        # verified:false，tax_rate 只在组内税率一致时才写，duplicates 全记。
        codes = {str(r["tax_code"]) for r in group}
        code_matched = bool(existing) and any(
            str(r["tax_code"]) == str((existing or {}).get("tax_code") or "") for r in group)
        if len(codes) > 1 and not code_matched:
            same_rate = len({_norm_rate(r["tax_rate"]) for r in group}) == 1
            if existing is not None:
                target = existing
                target_i = out.index(target)
            else:
                out.append({"name": name, "tax_rate": None, "tax_code": "",
                            "tax_category": "", "aliases": [], "freight": False,
                            "verified": False})
                target_i = len(out) - 1
                target = out[target_i]
            if same_rate:
                target["tax_rate"] = group[0]["tax_rate"]
            elif _norm_rate(target.get("tax_rate")) is None:
                target["tax_rate"] = None   # 本来就没有才置空
            # else：现有条目已有人手填税率 → 保留现值，组内税率差异由 duplicates 记录
            target["tax_code"] = ""
            target["tax_category"] = ""
            target["verified"] = False
            target["scanned_at"] = scanned_at
            target.pop("missing_in_bureau", None)
            target["duplicates"] = [
                {"tax_code": r["tax_code"], "tax_rate": r["tax_rate"],
                 "tax_category": r.get("tax_category") or ""} for r in group]
            matched_existing.add(target_i)
            continue
        # 优先选税率与现有配置对得上的那条
        pick_si = sis[0]
        for si in sis:
            row = scanned[si]
            for ei, e in enumerate(out):
                if e.get("name") == name and _norm_rate(e.get("tax_rate")) == _norm_rate(row["tax_rate"]):
                    pick_si = si
                    break
            else:
                continue
            break
        row = scanned[pick_si]
        used_scanned.add(pick_si)
        # 找同名现有条目
        target_i = next((i for i, e in enumerate(out) if e.get("name") == name), None)
        if target_i is not None:
            target = out[target_i]
            # rev 收尾小项：现有条目已有人手填税率、本行税率解析为空时，保留现值不覆盖成空
            #（组内税率差异已由 duplicates 记录）
            if _norm_rate(row["tax_rate"]) is not None or _norm_rate(target.get("tax_rate")) is None:
                target["tax_rate"] = row["tax_rate"]
            target["tax_code"] = row["tax_code"]
            if row.get("tax_category"):
                target["tax_category"] = row["tax_category"]
            target["verified"] = True
            target["scanned_at"] = scanned_at
            target.pop("missing_in_bureau", None)
            matched_existing.add(target_i)
        else:
            out.append({"name": name, "tax_rate": row["tax_rate"], "tax_code": row["tax_code"],
                        "tax_category": row.get("tax_category") or "", "aliases": [], "freight": False,
                        "verified": True, "scanned_at": scanned_at})
            target_i = len(out) - 1
            matched_existing.add(target_i)
        dups = [{"tax_code": scanned[si]["tax_code"], "tax_rate": scanned[si]["tax_rate"],
                 "tax_category": scanned[si].get("tax_category") or ""}
                for si in sis if si != pick_si]
        if dups:
            out[target_i]["duplicates"] = dups
        else:
            out[target_i].pop("duplicates", None)   # 上轮「同名待定」的残留清掉

    # 3) 没被扫描命中的现有条目 → missing_in_bureau（不删）。
    #    verified is False 的内联种子不标（首次写盘前无从比对「税局已没有」）。
    for ei, e in enumerate(out):
        if ei not in matched_existing and e.get("verified") is not False:
            e["missing_in_bureau"] = True

    summary = {"total_scanned": len(scanned), "entries": len(out),
               "verified": sum(1 for e in out if e.get("verified")),
               "missing_in_bureau": sum(1 for e in out if e.get("missing_in_bureau")),
               "with_duplicates": sum(1 for e in out if e.get("duplicates"))}
    return out, summary


def write_merged(settings: dict, entity: dict, merged: list[dict]) -> Path:
    """写 config/items.<entity_id>.yaml（保留人工 aliases/freight——它们就在条目上，未动）。
    settings 无 _settings_path → 拒写（防测试/异常调用把文件写进真实 config/）。"""
    if not settings.get("_settings_path"):
        raise ItemsScanError("settings 缺 _settings_path，拒绝写 items 文件（防误写真实配置）")
    path = C.items_file_path(settings, entity["entity_id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"items": merged}
    path.write_text(yaml.safe_dump(payload, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return path


def compare_lines(entries: list[dict], scanned: list[dict]) -> list[str]:
    """--compare：只打印差异（人读的行）。"""
    lines: list[str] = []
    scanned_keys = {(r["name"], str(r["tax_code"])) for r in scanned}
    for e in entries:
        key = (e.get("name"), str(e.get("tax_code") or ""))
        if e.get("missing_in_bureau"):
            lines.append(f"- [税局已无] {e.get('name')} code={e.get('tax_code')}")
        elif key not in scanned_keys and not e.get("verified"):
            lines.append(f"- [待核对] {e.get('name')} 未在扫描结果按名称+编码命中")
    for r in scanned:
        if (r["name"], str(r["tax_code"])) not in {(e.get("name"), str(e.get("tax_code") or "")) for e in entries}:
            lines.append(f"+ [新增] {r['name']} rate={r['raw_rate']} code={r['tax_code']} 简称={r.get('tax_category')}")
    dup_names = {r["name"] for r in scanned if sum(1 for x in scanned if x["name"] == r["name"]) > 1}
    for n in sorted(dup_names):
        rows = [x for x in scanned if x["name"] == n]
        codes = {str(x["tax_code"]) for x in rows}
        existing = next((e for e in entries if e.get("name") == n), None)
        if len(codes) > 1 and not (existing and str(existing.get("tax_code") or "") in codes):
            det = "; ".join(f"{x['tax_code']}/{x['raw_rate']}" for x in rows)
            lines.append(f"= [同名待定] {n}: {det} —— 编码需人工定（填进 items 文件后下次 --write 自动翻 verified）")
        else:
            rows_s = "; ".join(f"{x['tax_code']}/{x['raw_rate']}" for x in rows)
            lines.append(f"= [同名多行] {n}: {rows_s}（写一条，其余折叠 duplicates）")
    if not lines:
        lines.append("（无差异）")
    return lines
