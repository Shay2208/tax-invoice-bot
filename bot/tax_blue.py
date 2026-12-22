"""蓝字发票开具 RPA（参考文档"一"）。

流程：登录 → 直开数电票平台 蓝字发票开具 → 立即开票（选票类）→ 填票面（购买方 / 含税开关 / 明细从
项目信息维护库选行 / 特定信息-货物运输服务 / 备注）→ 勾稽价税合计 → 截图 → 人工复核 Y → 发票开具
→ 处理 扫脸认证 / 风险预警 / 提交成功 → 抓发票号 → 下载 PDF/OFD/XML → 邮箱交付（可选）。

选择器：config/selectors/blue_issue.json（2026-11-28 实勘固化，见 _meta.verified_at）。
红线：点"发票开具"后结果不明 → needs_manual_check + 截图，绝不二次点击。
"""
from __future__ import annotations

import logging
import re
import sys
import time
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Iterator

from . import config as C
from .code_relay import CodeProvider
from .ledger import NO_RETRY_FROM, Ledger, LedgerError
from .tax_session import LoginError, TaxSession

log = logging.getLogger(__name__)

ApproveFn = Callable[[dict, str], bool]

RATE_EXEMPT_TEXTS = {"免税", "0%", "0"}


class ScoutRequired(Exception):
    """缺少页面选择器，已导出勘察文件，等待固化。"""


class FillError(Exception):
    """票面填写/勾稽失败——发生在提交之前，可安全重跑（ledger 记 failed，不进 NO_RETRY）。

    注意 failed 是终态：重跑前需 `runner.py reset <id>` 回到 parsed，不能直接 `run`。
    """


class SubmitBlocked(Exception):
    """提交被平台明确阻断（风险预警 / 开票失败提示）——未开票。

    记录落 failed（终态）；要再开需先 `runner.py reset <id>` 回到 parsed 后重新确认。
    """


class SubmitUncertain(Exception):
    """提交后结果不明：禁止重试，需人工到"全量发票查询"核实。"""


def _exact_re(template: str, text: str) -> re.Pattern:
    """按 JSON 里的精确匹配模板生成正则（默认 ^\\s*{text}\\s*$），避免把子串命中当成目标。"""
    return re.compile(template.replace("{text}", re.escape(text)))


def _fmt_row(sel: str, i: int) -> str:
    """行选择器代入（D-R3-3）：`{i}` = 0 基行号，`{i1}` = 1 基（nth-child 用）。

    行锚点已从 `tr:has(input.hwhyslwfwmc_{i})` 改为主明细表
    `div.invoice-main-table tbody tr:nth-child({i1})`——旧 class 是库选择流程打的
    临时标记，点数量格重渲染即丢。
    """
    return sel.replace("{i1}", str(i + 1)).replace("{i}", str(i))


@contextmanager
def _step(session: TaxSession, name: str):
    """D-R3-3：标记当前填写步骤；期间任何 Playwright 异常都转成带步骤上下文的
    FillError（__cause__ 保留原异常）。FillError/LoginError 原样上抛不重复包装。
    """
    prev = getattr(session, "_step", "")
    session._step = name
    try:
        yield
    except (FillError, LoginError):
        raise
    except Exception as e:  # noqa: BLE001
        raise FillError(f"填票步骤 [{name}] {type(e).__name__}: {e}") from e
    finally:
        session._step = prev


def _default_approve(rec: dict, screenshot: str | None) -> bool:
    print("\n" + "=" * 64, file=sys.stderr)
    print(f"请核对票面（截图: {screenshot}）", file=sys.stderr)
    b = rec["buyer"]
    print(f"  主体   : {rec['entity_id']}   票类: {'专票' if rec['invoice_type']=='special' else '普票'}   "
          f"单价{'含税' if rec.get('price_includes_tax') else '不含税'}   业务: {rec.get('business_type') or '一般'}", file=sys.stderr)
    print(f"  购买方 : {b['name']}  {b['tax_id']}", file=sys.stderr)
    if b.get("email"):
        print(f"  邮箱   : {b['email']}", file=sys.stderr)
    for i, ln in enumerate(rec["lines"], 1):
        extra = f"  [{ln.get('spec') or ''} {ln.get('unit') or ''}]".rstrip()
        print(f"  行{i}    : {ln['name']}{extra}  ×{ln['qty']}  单价 {ln['price']}  税率 {ln['tax_rate']:.0%}  税额 {ln['tax']:.2f}", file=sys.stderr)
    print(f"  不含税 : {rec['total_ex_tax']:.2f}   税额: {rec['total_tax']:.2f}   价税合计: {rec['total_with_tax']:.2f}", file=sys.stderr)
    if rec.get("freight"):
        f = rec["freight"]
        print(f"  运输   : {f['vehicle_type']} {f['vehicle_no']}  {f['origin']} → {f['destination']}  货物: {f['cargo']}", file=sys.stderr)
    if rec.get("remark"):
        print(f"  备注   : {rec['remark']}", file=sys.stderr)
    print("=" * 64, file=sys.stderr)
    try:
        ans = input("确认开具？输入完整 Y 确认，其他任意键取消: ").strip()
    except EOFError:
        return False
    return ans == "Y"


# ---------- 入口 ----------
def goto_blue_entry(session: TaxSession) -> None:
    """（备用）首页 常用功能 → 蓝字发票开具。注意该链接会新开标签页；优先用 open_makeout_page 直开。"""
    page = session.page
    session.dismiss_notice()
    link = page.get_by_text(session.sel["home"]["quick_link_blue_issue"]["text"], exact=True).first
    link.wait_for(state="visible", timeout=20000)
    try:
        link.click(timeout=8000)
    except Exception:  # noqa: BLE001
        session.dismiss_notice()
        link.click(timeout=8000)
    page.wait_for_load_state("domcontentloaded")
    try:
        page.wait_for_load_state("networkidle", timeout=8000)
    except Exception:  # noqa: BLE001
        pass
    session.delay(1500, 3000)


class EntityMismatch(Exception):
    """W-ENT1：页面登录主体 ≠ 申请主体（零点击只读核对后抛；落 waiting_entity，非 failed）。"""
    def __init__(self, expect: str, found: str, title_raw: str):
        self.expect, self.found, self.title_raw = expect, found, title_raw
        super().__init__(f"登录主体「{found or '读不到'}」≠申请主体「{expect}」 title: {title_raw[:80]}")


def _check_entity(page, blue: dict, expect_entity: str | None) -> None:
    """W-ENT1：零点击只读核对 document.title 含申请主体名（入口页 + 票面页通用）。

    title 空 → 每 1s 重读 ≤3 次，仍空按不一致（附 title[:80]）；title 不含期望名时
    读正文首行兜底一次（命中放行但 WARNING——title 格式可能变了）。
    expect_entity=None 跳过（仅现有替身/单主体早期用例）。
    """
    if not expect_entity:
        return
    title = ""
    for _ in range(3):
        try:
            title = (page.title() or "").strip()
        except Exception:  # noqa: BLE001
            title = ""
        if title:
            break
        page.wait_for_timeout(1000)
    if expect_entity in title:
        return
    # W-CAP20 步骤 3：title 含 undefined/null（页面渲染异常）不走正文兜底——直接停，
    # 避免拿无关正文误放行。
    low = title.lower()
    if "undefined" in low or "null" in low:
        raise EntityMismatch(expect_entity, title.split("-")[-1].strip() if title else "", title[:80])
    body_first = ""
    try:
        body_first = (page.evaluate(
            "() => (document.body && document.body.innerText || '').split('\\n')[0].trim()"
        ) or "")
    except Exception:  # noqa: BLE001
        pass
    if expect_entity in body_first:
        log.warning("主体核对：title 未含申请主体，但正文首行命中（title 格式可能变了）: %s", title[:80])
        return
    raise EntityMismatch(expect_entity, title.split("-")[-1].strip() if title else "", title[:80])


def open_makeout_page(session: TaxSession, blue: dict, invoice_type: str, *,
                      expect_entity: str | None = None) -> None:
    """直达 蓝字发票开具 页 → 立即开票 → 选票类 → 确定 → 进入票面。

    R3-1：从 goto 到进入票面的整段失败必截图（entry-failed）并抛 FillError
    （消息含失败步骤名 + 当前 page.url + 截图路径），不再让 Playwright 超时
    裸抛成 rc=1 关窗、无任何现场。
    """
    page = session.page
    kd = blue["kind_dialog"]
    opt_text = kd["invoice_type_option"][invoice_type]
    exact = kd.get("kind_option_exact") or {}
    step = "goto"
    try:
        page.goto(blue["entry"]["makeout_url"], wait_until="domcontentloaded")
        _soft_networkidle(page)
        session.delay(1200, 2500)
        url = (page.url or "")   # W-KEEP1：探测侧有 or "" 防护，blue 侧对称（None/空不崩）
        if not url or "tpass." in url or "/login" in url:
            # W6 真机（12-03 11:28）：统一登录（tpass）SSO 活着时，其 SPA `#/login` 会
            # 先落下来再自动跳回 dppt（实测 ~2.2s）——立刻抛是误报。先等 ≤8s 看是否
            # 自动跳回（等待期间零点击、零填账密：绝不自动重登），仍在登录页才抛。
            try:
                page.wait_for_url(
                    lambda u: "tpass." not in (u or "") and "/login" not in (u or ""),
                    timeout=8000)
            except Exception:  # noqa: BLE001   超时不算错，下面复查 URL 再下结论
                pass
            url = (page.url or "")
            if not url or "tpass." in url or "/login" in url:
                raise LoginError(f"打开开票页被重定向到登录或页面地址未知: {url or '(空)'}")
        # TDesign 是 JS 渲染，networkidle 不代表渲染完；等页面上出现可见按钮再往下点
        page.wait_for_selector("button", state="visible", timeout=30000)
        step = "entity_check"
        _check_entity(page, blue, expect_entity)   # W-ENT1：零点击只读核对（入口页）
        step = "issue_button"
        # OAuth 链刚跳完，SPA 首次渲染可能慢于默认 15s → 显式 30s
        page.locator(blue["entry"]["issue_button"]["selector"]).first.click(timeout=30000)
        step = "kind_select"
        kind_sel = page.locator(kd["kind_select"]["selector"]).first
        kind_sel.wait_for(state="visible", timeout=20000)
        session.delay()
        kind_sel.click()
        step = "kind_option"
        page.locator(kd["kind_option_prefix"]).filter(
            has_text=_exact_re(exact.get("template", r"^\s*{text}\s*$"), opt_text)).first.click()
        session.delay(600, 1200)
        step = "confirm"
        page.locator(kd["confirm"]["selector"] + ":visible").last.click()
        step = "form_url"
        page.wait_for_url(re.compile(kd["form_url_pattern"].replace(".", r"\.")), timeout=20000)
        try:
            page.wait_for_load_state("networkidle", timeout=8000)
        except Exception:  # noqa: BLE001
            pass
        session.delay(1200, 2500)
        step = "entity_check_form"
        _check_entity(page, blue, expect_entity)   # W-ENT1：二次核对（票面页，只读）
        step = "header"
        # D-R3-2：票面壳子（父容器类名就叫 makeOutLoading）先渲染，.invoice-tag 票类文案
        # 异步填充，未到时是 <!----> 占位 → inner_text() 为空串。所以读之前必须
        # 等「:visible 且包含预期票类」的票头出现（20s），而不是读一次就判。
        # 加 :visible 防预渲染隐藏副本（平台有 ~20 个隐藏 .t-dialog/_meta 已警告）。
        header_sel = kd["header_tag"]["selector"] + ":visible"
        header = ""
        try:
            page.locator(header_sel).filter(has_text=opt_text).first.wait_for(
                state="visible", timeout=20000)
            header = page.locator(header_sel).filter(has_text=opt_text).first.inner_text()
        except Exception as e:  # noqa: BLE001
            # 尽力读一次实际文本（可能 ''，说明票头 20s 内没渲染出票类），放进错误信息
            try:
                header = page.locator(header_sel).first.inner_text()
            except Exception:  # noqa: BLE001
                header = ""
            shot = _safe_screenshot(session, "entry-failed")
            raise FillError(
                f"票头 20s 内未渲染出预期票类（步骤 header）。"
                f"实际读到: {header!r}，预期含 {opt_text!r}。"
                f"当前页面: {page.url} 截图: {shot}"
            ) from e
        if opt_text not in header:
            shot = _safe_screenshot(session, "entry-failed")
            raise FillError(f"票面开票信息与预期不符: {header!r}，预期含 {opt_text!r}。"
                            f"当前页面: {page.url} 截图: {shot}")
    except EntityMismatch:
        raise          # W-ENT1：主体不一致走 waiting_entity（run 层），不落 failed
    except (LoginError, FillError):
        raise          # 重定向到登录 / 业务校验失败：语义已明确，按原样上抛
    except Exception as e:  # noqa: BLE001
        shot = _safe_screenshot(session, "entry-failed")
        summary = f"{type(e).__name__}: {e}"
        if len(summary) > 220:
            summary = summary[:220] + "…"
        raise FillError(
            f"进入蓝字开票页失败（步骤 {step}）: {summary}"
            f" 当前页面: {page.url} 截图: {shot}"
        ) from e


def _soft_networkidle(page, timeout_ms: int = 8000) -> None:
    try:
        page.wait_for_load_state("networkidle", timeout=timeout_ms)
    except Exception:  # noqa: BLE001
        pass


# ---------- 票面 ----------
def fill_blue_invoice(session: TaxSession, blue: dict, rec: dict, *, dry_run: bool) -> dict:
    """按 blue_issue.json 填票面并勾稽。返回 {"page_total_with_tax": Decimal, "page_total_ex_tax": Decimal|None}。
    任何不满足预期的情况抛 FillError（提交前，可安全重跑）——Playwright 异常也由各段
    _step 包装转成带步骤上下文的 FillError（D-R3-3），绝不裸抛。"""
    page = session.page
    entity = C.get_entity(session.settings, rec["entity_id"])
    with _step(session, "buyer"):
        _fill_buyer(session, blue, rec, entity)
    with _step(session, "tax_mode"):
        _set_tax_mode(session, blue, rec)
    _fill_lines(session, blue, rec, entity)
    with _step(session, "freight"):
        _fill_freight_if_any(session, blue, rec)
    with _step(session, "texts"):
        _fill_texts(session, blue, rec, entity)
    with _step(session, "totals.read"):
        totals = _read_totals_settled(session, blue, rec)
    _check_totals(rec, totals)
    session.delay(500, 1000)
    return totals


def _fill_input(session: TaxSession, selector: str, value: str, *, clear: bool = True) -> None:
    loc = session.page.locator(selector).first
    loc.wait_for(state="visible", timeout=15000)
    loc.click()
    if clear:
        loc.fill("")
    loc.fill(value)
    session.delay(200, 450)


def _expand_section(session: TaxSession, blue: dict, title: str) -> None:
    """TDesign 手风琴：标题行右侧 收起更多/展开更多 按钮。字段不可见时点一下。"""
    page = session.page
    acc = blue["accordion"]
    sel = acc["header"]["template"].replace("{title}", title)
    btn = page.locator(sel).filter(has_text=re.compile(acc["header_more_button"]["text_regex"])).first
    if btn.count() and btn.is_visible():
        btn.click()
        session.delay(400, 800)


def _ensure_checked(session: TaxSession, selector: str) -> None:
    page = session.page
    box = page.locator(selector).first
    if not box.count() or not box.is_visible():
        return
    if box.is_checked():
        return
    box.locator("xpath=..").click()  # 点 .t-checkbox 本体（原生 input 视觉隐藏）
    session.delay(200, 400)


def _fill_buyer(session: TaxSession, blue: dict, rec: dict, entity: dict) -> None:
    page = session.page
    B = blue["buyer"]
    b = rec["buyer"]
    for key in ("name", "tax_id", "address", "phone", "bank", "account"):
        val = (b.get(key) or "").strip()
        if not val:
            continue
        with _step(session, f"buyer.{key}"):
            loc = page.locator(B[key]["selector"]).first
            if not loc.is_visible():
                _expand_section(session, blue, "购买方信息")
            _fill_input(session, B[key]["selector"], val)
            cb = B[key].get("show_checkbox")
            if cb and entity.get("show_buyer_extras_on_invoice", True):
                _ensure_checked(session, cb)
    # 勾稽：税号回读
    with _step(session, "buyer.tax_id.readback"):
        got = page.locator(B["tax_id"]["selector"]).first.input_value().strip().upper()
        if got != b["tax_id"].strip().upper():
            raise FillError(f"购买方税号回读不一致: 页面 {got!r} ≠ 请求 {b['tax_id']!r}")


def _set_tax_mode(session: TaxSession, blue: dict, rec: dict) -> None:
    page = session.page
    T = blue["tax_mode_switch"]
    sw = page.locator(T["selector"]).first
    sw.wait_for(state="visible", timeout=15000)
    want = bool(rec.get("price_includes_tax"))
    for _ in range(2):
        cls = sw.get_attribute("class") or ""
        if (T["checked_class"] in cls) == want:
            break
        sw.click()
        session.delay(500, 900)
    cls = sw.get_attribute("class") or ""
    if (T["checked_class"] in cls) != want:
        raise FillError("含税开关切换失败")


def _rate_text(rate) -> str:
    r = Decimal(str(rate))
    if r == 0:
        return "免税"
    return f"{int((r * 100).normalize().to_integral_value())}%"


def _rate_eq(page_text: str, rate) -> bool:
    t = page_text.strip()
    if Decimal(str(rate)) == 0:
        return t in RATE_EXEMPT_TEXTS
    return t == _rate_text(rate)


def _fill_lines(session: TaxSession, blue: dict, rec: dict, entity: dict) -> None:
    page = session.page
    L = blue["lines"]
    for i, ln in enumerate(rec["lines"]):
        if i > 0:
            with _step(session, f"lines[{i}].add_row"):
                page.locator(_fmt_row(L["add_row"]["selector"], i)).first.click()
                session.delay(600, 1200)
        with _step(session, f"lines[{i}].item_name"):
            name_sel = _fmt_row(L["item_name"]["selector"], i)
            page.locator(name_sel).first.wait_for(state="visible", timeout=15000)
            _select_item_from_library(session, blue, ln, i, entity)
        cells = L["cells"]

        def cell(key: str):
            return page.locator(_fmt_row(cells[key]["selector"], i)).first
        if ln.get("spec"):
            with _step(session, f"lines[{i}].spec"):
                cell("spec").fill(str(ln["spec"]))
                session.delay(200, 400)
        if ln.get("unit"):
            with _step(session, f"lines[{i}].unit"):
                cell("unit").fill(str(ln["unit"]))
                session.delay(200, 400)
        with _step(session, f"lines[{i}].qty"):
            cell("qty").click()
            cell("qty").fill(_num_text(ln["qty"]))
            # D-R3-5：t-input-number 在 blur 时才计算；fill() 后焦点留在框内，
            # 按 Tab 失焦触发（真机已验证 Tab 可用，勿改 Locator.blur()）
            page.keyboard.press("Tab")
            session.delay(400, 800)
        with _step(session, f"lines[{i}].price"):
            cell("price").click()
            cell("price").fill(_num_text(ln["price"]))
            # blur 触发金额/税额计算；Tab 后焦点可能落在金额框（可编辑），不再往里输入
            page.keyboard.press("Tab")
            session.delay(300, 600)      # 有下面的轮询兜底，固定长延时不再必要
        # 回读金额/税额：blur 后异步计算，轮询等两格都非空（D-R3-5）
        with _step(session, f"lines[{i}].amount.readback"):
            amt_s, tax_s = _wait_cells_computed(session, cell, timeout_s=10)
            if not amt_s or not tax_s:
                raise FillError(
                    f"[lines[{i}].amount.readback] 第{i + 1}行 金额/税额 blur 后 10s 仍未计算"
                    f"（t-input-number 需失焦触发）。"
                    f"实际读到 amount={amt_s!r} tax={tax_s!r}。"
                    f"当前页面: {session.page.url}")
            amt = _parse_money(amt_s)
            tax = _parse_money(tax_s)
            # 含税行不再做行级校验（真单 INV-20261211-0001 用户实测）：勾选含税时税局
            # 异步拆分「金额+税额」（拆分时机不定、可能只完成一半），行「金额」字段
            # 在拆分完成前是过时值，任何行级比对都会误判。权威校验 = 票面级
            # 「价税合计（小写）」（_check_totals，含等待拆分完成的 settle 轮询，
            # 见 _read_totals_settled）；不含税行维持逐字段校验不回归。
            if not rec.get("price_includes_tax"):
                if amt is None or abs(amt - Decimal(str(ln["amount"]))) > Decimal("0.05"):
                    raise FillError(f"第{i + 1}行 页面金额 {amt} ≠ 预期 {ln['amount']}（单价含税=False）")
                if tax is None or abs(tax - Decimal(str(ln["tax"]))) > Decimal("0.05"):
                    raise FillError(f"第{i + 1}行 页面税额 {tax} ≠ 预期 {ln['tax']}")
        ln.setdefault("page_amount", float(amt))
        ln.setdefault("page_tax", float(tax))


def _wait_cells_computed(session: TaxSession, cell, timeout_s: int = 10) -> tuple[str, str]:
    """D-R3-5：金额/税额由 t-input-number 在 blur 时异步计算，读之前轮询等两格非空。

    返回 (amount_str, tax_str)——两格都非空才算成功；超时仍空时返回**最后读到的
    原始字符串**（可能 ''），由调用方判断并写进错误消息（实际读到的值要可见）。
    轮询有**次数上限**（300ms/轮，timeout_s 秒约 10/3 轮，留余量）防替身吞 sleep
    后热转空转——同 _wait_portal_settle 的教训（当时 400 万次热转）。
    """
    max_iters = max(int(timeout_s * 10 / 3) + 4, 8)
    amt_s = tax_s = ""
    for _ in range(max_iters):
        amt_s = (cell("amount").input_value() or "").strip()
        tax_s = (cell("tax").input_value() or "").strip()
        if amt_s and tax_s:
            return amt_s, tax_s
        session.page.wait_for_timeout(300)
    return amt_s, tax_s


def _num_text(v) -> str:
    d = Decimal(str(v)).normalize()
    s = format(d, "f")
    return s


def _parse_money(s: str) -> Decimal | None:
    s = (s or "").replace(",", "").replace("￥", "").strip()
    if not s:
        return None
    try:
        return Decimal(s)
    except Exception:  # noqa: BLE001
        return None


def _select_item_from_library(session: TaxSession, blue: dict, ln: dict, i: int, entity: dict) -> None:
    """点行尾 ⋯ → 项目信息查询 抽屉 → 按名称搜索 → 精确名匹配（同名按税率/编码消歧）→ 选择 →
    若弹 开票方式切换提醒（特定业务）点 继续添加 → 回读项目名与税率。"""
    page = session.page
    L = blue["lines"]
    d = L["item_drawer"]
    want_name = ln["name"].strip()
    with _step(session, f"lines[{i}].library.more_button"):
        page.locator(_fmt_row(L["item_more_button"]["selector"], i)).first.click()
    with _step(session, f"lines[{i}].library.drawer"):
        page.locator(d["container"]).first.wait_for(state="visible", timeout=15000)
    session.delay(500, 900)
    with _step(session, f"lines[{i}].library.search"):
        page.locator(d["search_input"]).first.fill(want_name)
        page.locator(d["query_button"]).first.click()
    session.delay(900, 1500)
    rows = page.locator(d["rows"])
    cols = d["columns"]
    cands: list[tuple[int, str, str]] = []
    for r in range(rows.count()):
        tds = rows.nth(r).locator("td")
        if tds.count() <= max(cols.values()):
            continue
        name = tds.nth(cols["name"]).inner_text().strip()
        if name == want_name:
            cands.append((r, tds.nth(cols["rate"]).inner_text().strip(), tds.nth(cols["code"]).inner_text().strip()))
    if not cands:
        raise FillError(f"项目信息维护库里没有「{want_name}」，请先在税局维护或改用库内名称")
    if len(cands) > 1:
        same_rate = [c for c in cands if _rate_eq(c[1], ln["tax_rate"])]
        cands = same_rate or cands
    codes = C.entity_item_codes(session.settings, entity)  # W-CAP20: items.<id>.yaml tax_code / 内联 item_codes
    if len(cands) > 1 and codes.get(want_name):
        cands = [c for c in cands if c[2] == str(codes[want_name])] or cands
    if len(cands) > 1:
        raise FillError(
            f"库内「{want_name}」有 {len(cands)} 条同名记录（税率/编码：{', '.join(f'{c[1]}/{c[2]}' for c in cands)}），"
            f"请在 items.{entity['entity_id']}.yaml 的 tax_code（或内联 item_codes）指定编码"
        )
    r, lib_rate, lib_code = cands[0]
    if not _rate_eq(lib_rate, ln["tax_rate"]):
        raise FillError(f"库内「{want_name}」税率 {lib_rate} ≠ 请求税率 {_rate_text(ln['tax_rate'])}，请核对请求或库配置")
    with _step(session, f"lines[{i}].library.select"):
        rows.nth(r).locator(d["select"]).click()
        session.delay(900, 1600)
        sb = L.get("specific_business_confirm") or {}
        if sb:
            btn = page.locator(sb["button"] + ":visible")
            try:
                btn.first.wait_for(state="visible", timeout=3000)
                btn.first.click()
                session.delay(900, 1600)
            except Exception:  # noqa: BLE001
                pass
    # 回读
    with _step(session, f"lines[{i}].library.readback"):
        got_name = page.locator(_fmt_row(L["item_name"]["selector"], i)).first.input_value().strip()
        got_rate = page.locator(_fmt_row(L["rate_select"]["selector"], i)).first.input_value().strip()
        if not got_name.endswith(want_name) or not got_name.startswith("*"):
            raise FillError(f"第{i + 1}行 项目名称回读异常: {got_name!r}（预期 *简称*{want_name}）")
        if not _rate_eq(got_rate, ln["tax_rate"]):
            raise FillError(f"第{i + 1}行 税率回读 {got_rate!r} ≠ 请求 {_rate_text(ln['tax_rate'])}")
    ln.setdefault("item_code", lib_code)
    ln.setdefault("item_full_name", got_name)
    if page.locator(d["container"]).first.is_visible():
        page.locator(d["close"]).first.click()


def _fill_freight_if_any(session: TaxSession, blue: dict, rec: dict) -> None:
    page = session.page
    F = blue["freight_section"]
    title = page.locator(blue["accordion"]["title"]["selector"] + ":visible", has_text=F["title_text"])
    has_section = title.count() > 0
    fr = rec.get("freight")
    if has_section and not fr:
        raise FillError("票面出现「特定信息-货物运输服务」，但请求缺少 运输工具种类/车牌/起运地/到达地/货物名称")
    if fr and not has_section:
        # 可能还在渲染，再等一下
        try:
            title.first.wait_for(state="visible", timeout=6000)
        except Exception:  # noqa: BLE001
            raise FillError("请求标注货物运输服务，但票面未出现「特定信息-货物运输服务」（库内项目可能不是特定业务）")
    if not fr:
        return
    cols = F["columns"]
    row = page.locator(F["row"]).first
    row.wait_for(state="visible", timeout=15000)
    # 运输工具种类：下拉
    sel = row.locator(F["vehicle_type_input"]).first
    sel.click()
    session.delay(400, 800)
    exact = F.get("vehicle_type_option_exact") or {}
    page.locator(F["vehicle_type_options_prefix"]).filter(
        has_text=_exact_re(exact.get("template", r"^\s*{text}\s*$"), fr["vehicle_type"])).first.click()
    session.delay(300, 600)
    for key in ("vehicle_no", "origin", "destination", "cargo"):
        cell = row.locator("td").nth(cols[key]).locator("input").first
        cell.click()
        cell.fill(str(fr[key]))
        session.delay(200, 400)
    # 回读
    got = row.locator("td").nth(cols["vehicle_type_select"]).locator("input").first.input_value().strip()
    if got != fr["vehicle_type"]:
        raise FillError(f"运输工具种类回读 {got!r} ≠ {fr['vehicle_type']!r}")


def _fill_texts(session: TaxSession, blue: dict, rec: dict, entity: dict) -> None:
    # W-CAP20 步骤 2：payee/reviewer 填写删除——开票人不由机器人填（架构师定稿）。
    if rec.get("remark"):
        _fill_input(session, blue["remark"]["selector"], str(rec["remark"])[: blue["remark"].get("maxlength", 200)])


def _read_totals(session: TaxSession, blue: dict) -> dict:
    """读票面三个合计。spec 有 `selector`（如 total_ex_tax/total_tax， Chief `efc2cdf` 起）
    → 按 class 读对应节点（合计区顺序是税额在金额前，body 正则会读错格）；没有 → 维持
    body innerText 正则（total_with_tax）。选择器超时内没出现 → None（交给 _check_totals 判）。"""
    page = session.page
    out: dict = {}
    for key, spec in blue["totals"].items():
        text = None
        if spec.get("selector"):
            loc = page.locator(spec["selector"]).first
            try:
                loc.wait_for(state="visible", timeout=10000)  # 合计区随明细异步渲染（同 D-R3-2）
                text = loc.inner_text()
            except Exception:
                text = None
        else:
            text = page.evaluate("() => document.body.innerText")
        if text is None:
            out[key] = None
            continue
        m = re.search(spec["regex"], text)
        out[key] = _parse_money(m.group(1)) if m else None
    return out


def _read_totals_settled(session: TaxSession, blue: dict, rec: dict,
                         attempts: int = 6, gap_ms: int = 3000) -> dict:
    """读票面三个合计，含税行等待税局异步拆分完成（价税合计稳定 == 预期含税额）。

    用户 12-11 拍板：含税单权威校验 = 页面底部「价税合计（小写）」== 预期含税额；
    行「金额/税额」字段在拆分过程中是过时值（可能只完成一半），不做行级比对。
    轮询 attempts 次、间隔 gap_ms，读到预期即返回；超次返回最后一次读数。"""
    want = Decimal(str(rec["total_with_tax"]))
    totals: dict = {}
    for _ in range(attempts):
        totals = _read_totals(session, blue)
        wt = totals.get("total_with_tax")
        if wt is not None and abs(wt - want) <= Decimal("0.05"):
            return totals
        session.delay(gap_ms, gap_ms + 300)
    return totals


def _check_totals(rec: dict, totals: dict) -> None:
    page_wt = totals.get("total_with_tax")
    if page_wt is None:
        raise FillError("未读到票面 价税合计（小写）")
    if abs(page_wt - Decimal(str(rec["total_with_tax"]))) > Decimal("0.05"):
        raise FillError(f"票面价税合计 {page_wt} ≠ 请求 {rec['total_with_tax']}（请核对数量/单价/含税开关）")
    page_ex = totals.get("total_ex_tax")
    if page_ex is None:
        raise FillError("未读到票面 不含税合计（.total-amount__form .lower）")
    if abs(page_ex - Decimal(str(rec["total_ex_tax"]))) > Decimal("0.05"):
        raise FillError(f"票面不含税合计 {page_ex} ≠ 请求 {rec['total_ex_tax']}")
    page_tax = totals.get("total_tax")
    if page_tax is None:
        raise FillError("未读到票面 税额合计（.total-amount__form .tax-lower）")
    if abs(page_tax - Decimal(str(rec["total_tax"]))) > Decimal("0.05"):
        raise FillError(f"票面税额合计 {page_tax} ≠ 请求 {rec['total_tax']}")


# ---------- 提交与交付 ----------
def submit_blue_invoice(session: TaxSession, blue: dict, settings: dict, rec: dict) -> dict:
    """点"发票开具"（exact 匹配，避免命中导航栏"蓝字发票开具"）→ 状态机：
    扫脸认证（等人工扫码，超时 SubmitUncertain）/ 风险预警或错误提示（SubmitBlocked）/ 提交成功（抓发票号）。
    超时未见任何结果 → SubmitUncertain。返回 {"invoice_no", "dialog_text"}。"""
    page = session.page
    tax = settings["tax"]
    timeout_ms = int(blue.get("submit_timeout_ms", 30000))
    sb = blue["submit_button"]
    sp = blue.get("success_page") or {}
    page_title = sp.get("title") or "开票成功"
    page_markers = [m for m in (sp.get("markers") or []) if m]
    # W-CAP9（复审必修2）：点「发票开具」**之前**读基线——若页面文本已含标题
    # （上一单的成功页还开着），后续不能只凭标题判成功，须 markers ≥2
    baseline_hit = page_title in _safe_body_text(page)
    # 导航栏「蓝字发票开具」含子串，必须 role + exact（口径来自 JSON，不再硬编码）
    page.get_by_role("button", name=sb["role_name"], exact=bool(sb.get("role_exact", True))).first.click()
    face = blue.get("face_verify_dialog") or {}
    sdlg = blue.get("submit_dialog") or {}
    blocked_texts = list((sdlg.get("blocked_texts") or {}).get("values") or [])
    err_selector = (sdlg.get("error_toast") or {}).get("selector")
    sd = blue["success_dialog"]
    dlg_sel = (sdlg.get("container") or {}).get("selector") or None
    deadline = _now_ms() + timeout_ms
    face_started = None
    face_clicked = False
    saw_success_title = False
    while _now_ms() < deadline:
        session.delay(400, 800)
        # W-CAP9：整页「开票成功」优先于弹窗判定（18:32 真机实证：结果显示为整页非弹窗）
        page_text = _safe_body_text(page)
        if page_title in page_text:
            ok = (not baseline_hit) or sum(1 for m in page_markers if m in page_text) >= 2
            if ok:
                saw_success_title = True
                m = (re.search(sp.get("invoice_no_regex") or r"数电发票号码\s*[：:]\s*(\d{20})", page_text)
                     or re.search(r"\b(\d{20})\b", page_text))
                _dump_once(page, "submit-result", _SUBMIT_RESULT_DUMP_JS, None, settings)
                if m:
                    return {"invoice_no": m.group(1), "dialog_text": page_text[:800],
                            "layout": "page"}
                # 有标题无号：继续轮询到截止（号码可能后渲染），绝不提前放弃或重试
        # 成功（弹窗旧路径）
        dlg = _visible_dialog_with_text(page, sd["text_markers"], dlg_sel)
        if dlg is not None:
            text = dlg.inner_text()
            m = re.search(sd["invoice_no_regex"], text) or re.search(sd["fallback_invoice_no_regex"], text)
            if not m:
                raise SubmitUncertain("提交成功弹窗已出现但未抓到发票号码，请人工核实并补录")
            return {"invoice_no": m.group(1), "dialog_text": text[:800]}
        # 风险预警 / 错误提示
        risk = blue.get("risk_dialog") or {}
        markers = ([risk["text"]] if risk.get("text") else []) + blocked_texts
        blocked = _visible_dialog_with_text(page, markers, dlg_sel) if markers else None
        if blocked is not None:
            raise SubmitBlocked(blocked.inner_text()[:500])
        if err_selector:
            err = page.locator(err_selector)
            if err.count():
                raise SubmitBlocked("error_toast: " + " | ".join(err.all_inner_texts())[:400])
        # 扫脸认证
        if face:
            fd = _visible_dialog_with_text(page, [face["text"]], dlg_sel)
            if fd is not None:
                if face_started is None:
                    face_started = _now_ms()
                    shot = session.screenshot("face-verify")
                    session._human(f"[提示] 税局要求扫脸认证（{face['app_radio']['label']} / {face['national_radio']['label']}），"
                                   f"请在 {tax.get('face_scan_timeout_sec', 300)}s 内用手机扫码。截图: {shot}", shot)
                    deadline = max(deadline, _now_ms() + int(tax.get("face_scan_timeout_sec", 300)) * 1000)
                cb = face.get("continue_button_exact") or {}
                if cb:
                    cont = page.locator(cb["selector"]).filter(
                        has_text=_exact_re(cb.get("template", r"^\s*{text}\s*$"), cb.get("text") or "我已知晓，继续开票"))
                else:
                    cont = page.locator(face["continue_button"])
                if not face_clicked and cont.count() and cont.first.is_visible():
                    # 只点一次：该按钮是"确认已知晓"，重复点击可能重复触发开票请求
                    face_clicked = True
                    cont.first.click()
                    session.delay(800, 1500)
                continue
    _dump_once(page, "submit-result", _SUBMIT_RESULT_DUMP_JS, None, settings)  # W-CAP9：超时也留档
    if saw_success_title:
        # 整页标题已出现但到截止都没抓到号：票大概率已开出，绝不重试
        raise SubmitUncertain("整页已显示开票成功但未抓到发票号码")
    raise SubmitUncertain(f"提交后 {timeout_ms}ms 未见 成功/阻断/扫脸 任何结果")


def _safe_body_text(page) -> str:
    """整页可见文本（取不到/异常返回空串，不抛）。W-CAP9 整页成功判定用。"""
    try:
        return page.inner_text("body")
    except Exception:  # noqa: BLE001
        return ""


# W-CAP9：提交结果留档（成功/超时两条路共用）——body.innerText + 含「发票下载PDF」的
# 最小祖先 outerHTML（别取 body.outerHTML：前 20 万字符是 SVG 雪碧图）
_SUBMIT_RESULT_DUMP_JS = """
    (marker) => {
      const text = (document.body.innerText || '').slice(0, 12000);
      const el = [...document.querySelectorAll('*')]
        .find(e => (e.textContent || '').includes('发票下载PDF'));
      const root = el ? (el.closest('div[class*=card], div[class*=result], section') || el.parentElement) : null;
      return JSON.stringify({href: location.href, body_text: text,
                             frag: root ? root.outerHTML.slice(0, 40000) : null});
    }"""


def _dump_once(page, name: str, js: str, arg=None, settings: dict | None = None) -> None:
    """W-CAP9：结果页 DOM/文本留档一次（<scout_dir>/dumps/<name>-*.txt），失败不抛。
    settings 传入时走 C.scout_dir（settings 派生，测试可重定向）；缺省退回 data/scout/dumps。"""
    try:
        out_dir = (C.scout_dir(settings) / "dumps") if settings else Path("data") / "scout" / "dumps"
        out_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        val = page.evaluate(js, arg) if arg is not None else page.evaluate(js)
        (out_dir / f"{stamp}-{name}.txt").write_text(str(val), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def _shot_with_tall_viewport(session: TaxSession, label: str, *, scroll_top: bool = False,
                             hide_selectors: list[str] | None = None) -> str | None:
    """W5d/W5e：临时放大视口截图（弹窗/长表单全入镜），截完还原；失败返回 None 不抛。

    页面滚动在内层容器时 full_page=可视区（11:02 真机图坐实），所以靠视口放大；
    scroll_top=True 时截图前滚回顶部：blur 焦点（Home 键会落在备注 textarea 动光标
    而不动页面）→ window.scrollTo(0,0) → 把所有 scrollTop>0 的元素置 0（只改滚动位置）。
    hide_selectors：截图期间临时 visibility:hidden 的元素（税局「征纳互动」挂件会压住
    弹窗右上角的「发票号码」和票面表头）——add_style_tag 注入、finally 移除，零点击；
    注入失败跳过隐藏继续截图。
    """
    page = session.page
    try:
        orig_vp = dict(page.viewport_size or {})
    except Exception:  # noqa: BLE001
        orig_vp = {}
    style_handles: list = []
    try:
        if scroll_top:
            try:
                page.evaluate(
                    "() => { if (document.activeElement) document.activeElement.blur();"
                    " window.scrollTo(0, 0);"
                    " document.querySelectorAll('*').forEach(el => { if (el.scrollTop > 0) el.scrollTop = 0; }); }")
            except Exception:  # noqa: BLE001
                pass
            page.wait_for_timeout(300)
        try:
            vp = {"width": max(int(orig_vp.get("width") or 0), 1600),
                  "height": max(int(orig_vp.get("height") or 0), 1500)}
            try:
                page.set_viewport_size(vp)
                page.wait_for_timeout(300)
                try:
                    box = page.evaluate(
                        "() => { const el = document.querySelector('.invoice-main-table');"
                        " if (!el) return null; const r = el.getBoundingClientRect();"
                        " return {y: r.y, h: r.height}; }")
                    if box and box.get("y") is not None and \
                            (box["y"] < 0 or box["y"] + box.get("h", 0) > vp["height"]):
                        log.warning("票面主表容器 %.0f~%.0f 超出视口 0~%d，截图可能不完整",
                                    box["y"], box["y"] + box.get("h", 0), vp["height"])
                except Exception:  # noqa: BLE001
                    pass
            except Exception as e:  # noqa: BLE001
                log.warning("视口放大不可用（CDP 附着可能不支持 set_viewport_size），"
                            "降级原可视区截图: %s: %s", type(e).__name__, e)
            # W5e：截图期间隐藏干扰元素（挂件），注入失败跳过继续
            for sel in (hide_selectors or []):
                try:
                    style_handles.append(
                        page.add_style_tag(content=f"{sel}{{visibility:hidden !important}}"))
                except Exception as e:  # noqa: BLE001
                    log.warning("隐藏 %s 失败（不影响截图）: %s", sel, e)
            try:
                return session.screenshot(label, full_page=True)
            except Exception as e:  # noqa: BLE001
                log.warning("视口放大不可用（CDP 附着可能不支持 set_viewport_size），"
                            "降级原可视区截图: %s: %s", type(e).__name__, e)
                return session.screenshot(label, full_page=True)
        finally:
            for h in style_handles:
                try:
                    h.evaluate("el => el.remove()")
                except Exception:  # noqa: BLE001
                    pass
            if orig_vp:
                try:
                    page.set_viewport_size(orig_vp)
                except Exception as e:  # noqa: BLE001
                    log.warning("还原视口失败（不影响主流程）: %s", e)
    except Exception as e:  # noqa: BLE001
        # page 不可用/异常（替身、浏览器已崩等）→ 回退裸截图；仍失败才 None
        log.warning("截图 %s 视口/隐藏流程失败（%s: %s），回退裸截图", label, type(e).__name__, e)
        try:
            return session.screenshot(label, full_page=True)
        except Exception:  # noqa: BLE001
            return None


def _open_preview_and_shoot(session: TaxSession, blue: dict) -> str | None:
    """W5：点「预览发票」→ 截预览弹窗 → 关闭 → 核对仍在票面页。失败一律返回 None（降级
    只发票面截图，绝不让申请单 failed）。

    红线：只允许点 preview.button / close_button / close_fallback_button 三类目标；
    白名单按钮点击前核对文字，命中 forbidden_button_texts（发票开具/确定/提交/开具）
    立即放弃。选择器为 2026-12-02 10:35 真机实勘（blue_issue.json preview 节点）。
    """
    pv = blue.get("preview") or {}
    if not (pv.get("button") and pv.get("container")):
        return None   # 未固化 preview 节点 → 直接降级
    page = session.page
    forbidden = [str(x) for x in (pv.get("forbidden_button_texts") or [])]

    def _guard(loc, label: str) -> None:
        """点击前核对按钮文字不命中禁区（读不到文字时跳过——目标本身来自白名单 selector）。"""
        try:
            txt = (loc.inner_text() or "").strip()
        except Exception:  # noqa: BLE001
            return
        for f in forbidden:
            if f and f in txt:
                raise RuntimeError(f"{label} 按钮文字命中禁区「{f}」（{txt[:20]}…），不点击")

    try:
        b = pv["button"]
        loc = None
        if b.get("role_name"):
            loc = page.get_by_role("button", name=b["role_name"],
                                   exact=bool(b.get("role_exact", True))).first
        if loc is None or loc.count() == 0:
            loc = page.locator(b["selector"]).first
        _guard(loc, "preview")
        loc.click(timeout=10000)
        cont = page.locator(pv["container"]["selector"]).first
        cont.wait_for(state="visible", timeout=int(pv.get("container_wait_ms", 15000)))
        page.wait_for_timeout(int(pv.get("settle_ms", 1500)))
        shot = _shot_with_tall_viewport(
            session, "preview",
            hide_selectors=list((blue.get("shot") or {}).get("hide_during_shot") or []))   # W5d/W5e
        closed = False
        for key in ("close_button", "close_fallback_button"):
            sel = (pv.get(key) or {}).get("selector")
            if not sel:
                continue
            c = page.locator(sel).first
            # W5b：关闭按钮同样过禁区守门（close_fallback 是 has-text('关闭') 子串匹配，
            # 可能命中「关闭并提交」类按钮）。守门 raise 落到外层 → 整体放弃（不尝试
            # 下一个 key），弹窗留着不碰，降级只发票面截图。
            _guard(c, key)
            try:
                if c.count() == 0 or not c.is_visible():
                    continue
                c.click(timeout=5000)
                closed = True
                break
            except Exception:  # noqa: BLE001
                continue
        if not closed:
            raise RuntimeError("预览弹窗关不掉（close/close_fallback 都失败）")
        cont.wait_for(state="hidden", timeout=10000)
        if "invoice-makeout" not in (page.url or ""):
            raise RuntimeError(f"关预览后页面不在票面页: {page.url}")
        log.info("预览截图完成: %s", shot)
        return shot
    except Exception as e:  # noqa: BLE001
        # 降级：预览任何失败都只发票面截图，绝不 failed、绝不影响后续复核
        log.warning("预览截图失败，降级只发票面截图: %s: %s", type(e).__name__, e)
        return None


def _safe_screenshot(session: TaxSession, name: str, **kw) -> str | None:
    """尽力截图：浏览器已崩/页面被关时 screenshot 本身会抛错，绝不能因它丢了台账状态。"""
    try:
        return session.screenshot(name, **kw)
    except Exception as e:  # noqa: BLE001
        print(f"  [--] 截图 {name} 失败（{type(e).__name__}: {e}），继续落台账", file=sys.stderr)
        return None


def _visible_dialog_with_text(page, markers: list[str], container: str | None = None):
    # 容器选择器由调用方从 blue["submit_dialog"]["container"]["selector"] 传入；
    # 兜底值保持与 JSON 一致，仅防止旧调用点漏传。
    dlgs = page.locator(container or ".t-dialog:visible")
    n = dlgs.count()
    for k in range(n):
        d = dlgs.nth(k)
        try:
            t = d.inner_text()
        except Exception:  # noqa: BLE001
            continue
        if any(m in t for m in markers):
            return d
    return None


def _now_ms() -> int:
    import time
    return int(time.time() * 1000)


def download_invoice_files(session: TaxSession, blue: dict, settings: dict, inv_no: str) -> dict:
    """提交成功弹窗内下载 PDF/OFD/XML 到 data/issued/<发票号>.<kind>。失败不影响已开票事实。"""
    out: Path = C.issued_dir(settings)
    out.mkdir(parents=True, exist_ok=True)
    files: dict = {}
    for kind in ("pdf", "ofd", "xml"):
        sel = (blue.get("download") or {}).get(kind)
        if not sel:
            continue
        try:
            with session.page.expect_download(timeout=30000) as dl:
                # W-CAP9：整页成功页上是链接样式非 button → 优先按文本定位，selector 兜底
                if sel.get("text"):
                    loc = session.page.get_by_text(sel["text"], exact=True).first
                    if not loc.count():
                        loc = session.page.locator(sel["selector"] + ":visible").first
                else:
                    loc = session.page.locator(sel["selector"] + ":visible").first
                loc.click()
            dst = out / f"{inv_no}.{kind}"
            dl.value.save_as(str(dst))
            files[kind] = str(dst)
            session.delay(500, 1000)
        except Exception as e:  # noqa: BLE001
            files[f"{kind}_error"] = f"{type(e).__name__}: {e}"
    return files


def deliver_by_email(session: TaxSession, blue: dict, settings: dict, rec: dict) -> dict:
    """邮箱交付（税局平台代发，无需本地 SMTP）。成功弹窗内有 邮箱交付 按钮 → 填收件箱 → 确定 → 等 邮件发送已成功。
    任何失败只记录，不影响已开票事实。"""
    page = session.page
    email = (rec["buyer"].get("email") or "").strip()
    if not email:
        return {"email": None, "status": "skipped"}
    E = blue.get("email_delivery") or {}
    if not E.get("entry_button"):
        return {"email": email, "status": "not_configured"}
    try:
        eb = E["entry_button"]
        if eb.get("text"):  # W-CAP9：整页成功页优先按文本定位
            btn = page.get_by_text(eb["text"], exact=True).first
            if not btn.count():
                btn = page.locator(eb["selector"] + ":visible").first
        else:
            btn = page.locator(eb["selector"] + ":visible").first
        if not btn.count():
            return {"email": email, "status": "no_button"}
        btn.click()
        inp = page.locator(E["email_input"]).first
        inp.wait_for(state="visible", timeout=10000)
        inp.fill(email)
        session.delay(400, 800)
        page.locator(E["confirm"]["selector"]).last.click()
        try:
            page.get_by_text(E["success_text"]).first.wait_for(state="visible", timeout=20000)
            status = "sent"
        except Exception:  # noqa: BLE001
            status = "unknown_after_confirm"
        return {"email": email, "status": status}
    except Exception as e:  # noqa: BLE001
        return {"email": email, "status": f"error: {type(e).__name__}: {e}"}


# ---------- 编排 ----------
# ---- W-CAP22 §2.3/§2.5：on_demand 会话作用域（收尾退出矩阵）----
# 退出的收尾状态（§2.3 矩阵）；paused_before_issue / needs_manual_check 保留会话；
# waiting_login 的清半登录态（abort_login）在登录失败分支内联完成，不在这里。
_LOGOUT_ON_EXIT = {"delivered", "issued", "failed", "cancelled", "filled",
                   "waiting_entity", "confirmed"}
_HELD_NOTE = "税局会话已保留供核实，核实后可 runner.py logout <主体>"


def _ev(settings: dict, kind: str, entity: dict | None = None, *,
        request_id: str = "", reason: str = "", elapsed_sec: float | None = None) -> None:
    """W-CAP22 步骤 6：会话事件留痕（吞异常，不影响主流程）。"""
    try:
        from .session_events import append as _se_append
        _se_append(settings, kind, entity_id=str((entity or {}).get("entity_id") or ""),
                   person_id=str((entity or {}).get("person_id") or ""),
                   request_id=request_id, reason=reason, elapsed_sec=elapsed_sec)
    except Exception as e:  # noqa: BLE001
        log.warning("session event 写入异常: %s", e)


def _finalize_session(sess: Any, ledger: Any, request_id: str, *,
                      settings: dict | None = None, entity: dict | None = None,
                      force: bool = False) -> None:
    """收尾退出矩阵（仅 on_demand）：按台账终态决定 logout / 保留会话。logout 失败只告警。
    force=True（items scan 等无台账记录的场景）：无论状态一律退出。"""
    try:
        rec = ledger.get(request_id) or {}
    except Exception:  # noqa: BLE001
        rec = {}
    st = str(rec.get("status") or "")
    paused = st == "cancelled" and bool(rec.get("paused_before_issue"))
    if not force and (st == "needs_manual_check" or paused):
        log.info("收尾保留会话（%s）：%s", st, _HELD_NOTE)
        _ev(settings, "held", entity, request_id=request_id, reason=_HELD_NOTE)
        if sess.notify:
            try:
                sess.notify(_HELD_NOTE, None)
            except Exception:  # noqa: BLE001
                pass
        return
    if force or st in _LOGOUT_ON_EXIT:
        from .tax_session import LogoutFailed
        t0 = time.time()
        try:
            sess.logout()
            log.info("收尾退出完成（%s）", st or "无状态（异常路径）")
            _ev(settings, "logout_ok", entity, request_id=request_id,
                reason=f"finalize({st or 'no-status'})", elapsed_sec=time.time() - t0)
        except LogoutFailed as e:
            log.warning("logout_fail（收尾 %s）: %s", st or "?", e)
            _ev(settings, "logout_fail", entity, request_id=request_id,
                reason=str(e), elapsed_sec=time.time() - t0)
            if sess.notify:
                try:
                    sess.notify(f"⚠️ 退出登录失败：{e}；{_HELD_NOTE}", e.screenshot)
                except Exception:  # noqa: BLE001
                    pass


@contextmanager
def _session_scope(settings: dict, entity: dict, ledger: Any, request_id: str,
                   mode: str, notify: "Callable | None") -> Iterator[TaxSession]:
    """TaxSession 作用域：on_demand 下离开作用域时按矩阵退出（返回和抛错都走到）。"""
    with TaxSession(settings, entity) as sess:  # __enter__ 已 start()
        sess.notify = notify
        try:
            yield sess
        finally:
            if mode == "on_demand":
                try:
                    _finalize_session(sess, ledger, request_id,
                                      settings=settings, entity=entity)
                except Exception as e:  # noqa: BLE001  收尾失败不影响主流程结果
                    log.warning("收尾退出矩阵异常: %s: %s", type(e).__name__, e)


def run_blue_invoice(settings: dict, ledger: Ledger, request_id: str, *, dry_run: bool,
                     approve: ApproveFn | None = None, code_provider: CodeProvider | None = None,
                     notify: Callable[[str, "str | None"], None] | None = None,
                     auto_confirm: bool = False) -> dict:
    """公开入口：按 tax.session_mode 分派（缺省 persistent = 旧行为，逐字不变）。
    on_demand：整单持会话锁（拿不到抛 SessionLocked）；收尾按 §2.3 矩阵退出。"""
    mode = str((settings.get("tax") or {}).get("session_mode") or "persistent")
    if mode != "on_demand":
        return _run_blue_invoice(settings, ledger, request_id, dry_run=dry_run, approve=approve,
                                 code_provider=code_provider, notify=notify,
                                 auto_confirm=auto_confirm, mode="persistent")
    from . import session_lock as SL
    with SL.session_lock(settings, holder="worker", request_id=request_id):
        return _run_blue_invoice(settings, ledger, request_id, dry_run=dry_run, approve=approve,
                                 code_provider=code_provider, notify=notify,
                                 auto_confirm=auto_confirm, mode="on_demand")


def _run_blue_invoice(settings: dict, ledger: Ledger, request_id: str, *, dry_run: bool,
                      approve: ApproveFn | None = None, code_provider: CodeProvider | None = None,
                      notify: Callable[[str, "str | None"], None] | None = None,
                      auto_confirm: bool = False,
                      mode: str = "persistent") -> dict:
    """一张蓝票的完整编排。ledger 状态：
    confirmed → filled → (dry_run 止) → issued → delivered
    任一步 FillError/LoginError/SubmitBlocked → failed（提交前或平台明确未开票；**failed 是终态**，
        要再开必须先 `runner.py reset <id>` 回到 parsed 重新确认）
    SubmitUncertain 或提交阶段任何非预期异常 → needs_manual_check（进 NO_RETRY_FROM，永不自动重试；
        核实后用 `runner.py resolve <id> --issued|--cancelled|--failed` 处置）
    仅 dry-run 结束的 filled（记录 last_dry_run=true）允许直接再跑，其余 filled 走 resolve。
    notify(text, screenshot)：需要人接力（点选验证码/人脸）时回调，listener 用来发飞书。"""
    rec = ledger.get(request_id)
    if rec is None:
        raise LedgerError(f"{request_id} 不存在")
    if rec["status"] in NO_RETRY_FROM:
        raise LedgerError(f"{request_id} 处于 {rec['status']}，禁止自动重开（请用 runner.py resolve 处置）")
    if rec["status"] == "filled":
        # dry-run 毒化修复：只有"上一次是 dry-run"的 filled 才允许重跑；正式流程留下的 filled 需 resolve
        if not rec.get("last_dry_run"):
            raise LedgerError(
                f"{request_id} 处于 filled 且不是 dry-run 留下的，禁止自动重跑"
                f"（请用 runner.py resolve 处置，或 runner.py reset 回 parsed）")
    elif rec["status"] != "confirmed":
        if rec["status"] == "parsed":
            # 评审 §1.2(4)：过去这里无条件自动转 confirmed，"确认"这一步在 CLI 路径被静默跳过。
            # 现在必须显式 auto_confirm=True（对应 runner.py --auto-confirm）才自动确认。
            if not auto_confirm:
                raise LedgerError(
                    f"{request_id} 状态为 parsed，需先确认（python runner.py confirm {request_id}），"
                    f"或显式加 --auto-confirm")
            rec = ledger.transition(request_id, "confirmed", note="auto-confirmed by --auto-confirm")
        else:
            raise LedgerError(f"{request_id} 状态为 {rec['status']}，需 confirmed 才能开票")
    entity = C.get_entity(settings, rec["entity_id"])
    # R-023：本单选定的登录自然人（listener _run_one 落台账）→ 有效主体覆盖 person_id，
    # TaxSession/事件/冷却/小时额度/取码通道全从这里读人
    if rec.get("login_person_id"):
        entity = C.effective_entity(settings, entity, str(rec["login_person_id"]))
    # W-KEEP1：开始填票 = 最后活动时间戳（保活探测 INFO 对账用；失败静默）
    try:
        from . import login_state as LS
        LS.record(settings, rec["entity_id"], "last_activity_at")
    except Exception:  # noqa: BLE001
        pass
    try:
        blue = C.load_selectors(settings, "blue_issue")
    except C.ConfigError as e:
        raise ScoutRequired(str(e)) from e
    with _session_scope(settings, entity, ledger, request_id, mode, notify) as sess:
        # W-CAP22 §2.2：on_demand 走开工身份检查（复用/退出别人的/按需登录）；
        # persistent 走原 ensure_logged_in，行为逐字不变。
        if mode == "on_demand":
            from .entity_switch import EntitySwitchFailed as _ESF
            try:
                res = sess.ensure_session(code_provider)
            except _ESF as pre_es:
                # 收尾包冲突 ③：登录后身份核对不符（EntitySwitchFailed）穿出到这里——
                # 按设计落 waiting_entity（4b 自动重试），不走「处理异常」兜底
                from .ledger import now_iso as _pre_now_iso
                return ledger.transition(
                    request_id, "waiting_entity",
                    note=f"登录后身份核对不符：{pre_es.reason}，未填票未开票（自动重试会先退出再登录）",
                    entity_found=getattr(pre_es, "found", "") or "",
                    waiting_entity_since=_pre_now_iso(),
                    screenshot=getattr(pre_es, "screenshot", None))
        else:
            res = sess.ensure_logged_in(code_provider)
        # W-CAP22 步骤 6：登录结果事件（架构师写入点清单：reuse / login_ok / login_fail）
        _ev(settings, "reuse" if (res.ok and getattr(sess, "_last_session_reused", False))
            else ("login_ok" if res.ok else "login_fail"),
            entity, request_id=request_id,
            reason=res.reason or ("ok" if res.ok else "登录失败"),
            elapsed_sec=getattr(res, "elapsed_sec", None))
        if not res.ok:
            # R-022：额度挂起单列分支——不 record_login_fail、不加 login_attempts、
            # 不触发冷却；等滚动窗口滑出后 sweep 自动续跑
            if res.reason == "login_hourly_cap":
                from . import login_cap as _LC
                from .ledger import now_iso as _cap_now
                _cst = _LC.login_cap_state(
                    settings, _LC.person_id_of(settings, entity))
                _resume = _cst["resume_at"] or ""
                _ev(settings, "held", entity,
                    request_id=request_id, reason="login_hourly_cap")
                return ledger.transition(
                    request_id, "waiting_login",
                    note=f"登录额度已满（{_cst['used']}/{_cst['max']}），"
                         f"将于 {_resume[:16].replace('T', ' ')} 自动续跑",
                    hold_reason="login_hourly_cap", resume_at=_resume,
                    waiting_login_since=_cap_now(),
                    login_steps=res.steps, screenshot=res.screenshot)
            if mode == "on_demand":
                # §3.5：登录失败落悬置态 waiting_login（不进终态 failed），清半登录态；
                # 4b：记自然人级登录失败（小时窗 ≤2，超出冷却 60 分钟），自动重试由 listener 调度
                from .ledger import now_iso as _wl_now_iso
                from .tax_session import record_login_fail
                sess.abort_login()
                try:
                    if record_login_fail(entity, max_per_hour=int(
                            (settings.get("tax") or {}).get("login_max_fail_per_hour", 2))):
                        log.warning("主体 %s（自然人 %s）登录失败超小时上限，冷却 60 分钟",
                                    entity.get("entity_id"),
                                    entity.get("person_id") or entity.get("entity_id"))
                except Exception:  # noqa: BLE001
                    pass
                prev_cnt = int(rec.get("login_attempts") or 0)
                return ledger.transition(
                    request_id, "waiting_login",
                    note=f"登录未完成：{res.reason}（第 {prev_cnt + 1} 次）",
                    login_steps=res.steps, screenshot=res.screenshot,
                    login_attempts=prev_cnt + 1, waiting_login_since=_wl_now_iso())
            return ledger.transition(request_id, "failed", error=f"登录未完成: {res.reason}",
                                     screenshot=res.screenshot, login_steps=res.steps)
        try:
            # W-CAP20 rev2：ensure_entity 挪进本 try 块——EntitySwitchFailed 落 waiting_entity，
            # 其他异常走已有 failed+截图 兜底。
            # W-CAP22 §2.2：on_demand 登录后只核对不切换（allow_switch=False）
            from .entity_switch import ensure_entity, EntitySwitchFailed
            switched = ensure_entity(sess, entity, allow_switch=(mode != "on_demand"))
            open_makeout_page(sess, blue, rec["invoice_type"], expect_entity=entity["name"])
            totals = fill_blue_invoice(sess, blue, rec, dry_run=dry_run)
        except EntityMismatch as e:
            # W-ENT1：登录主体 ≠ 申请主体 → waiting_entity（可恢复：切主体后「继续 <短号>」）
            # W-CAP20 步骤 3：刚切换成功但开票页标题不含主体名 → 文案区分（架构师定稿）
            from .ledger import now_iso as _we_now_iso
            shot = _shot_with_tall_viewport(sess, "entity-mismatch")
            prev_cnt = int(rec.get("entity_mismatch_count") or 0)
            if switched.get("switched"):
                note = (f"已切到「{entity['name']}」，开票页标题不含主体名（title={e.title_raw[:60]}），"
                        f"未填票未开票")
            else:
                note = f"登录主体「{e.found or '读不到'}」≠申请主体「{e.expect}」，未填票未开票"
            return ledger.transition(
                request_id, "waiting_entity",
                note=note,
                entity_found=e.found, entity_title_raw=e.title_raw[:80],
                waiting_entity_since=_we_now_iso(), entity_mismatch_count=prev_cnt + 1,
                screenshot=shot)
        except EntitySwitchFailed as es_err:
            # W-CAP20 rev2：切换失败（含未定标拒切）→ waiting_entity（未填票未开票）
            from .ledger import now_iso as _es_now_iso
            return ledger.transition(
                request_id, "waiting_entity",
                note=f"身份切换失败：{es_err.reason}，未填票未开票（需人工切换后「继续」）",
                entity_found=getattr(es_err, "found", "") or "",
                waiting_entity_since=_es_now_iso(), screenshot=es_err.screenshot)
        except (FillError, LoginError) as e:
            shot = _safe_screenshot(sess, "fill-failed")
            return ledger.transition(request_id, "failed", error=f"{type(e).__name__}: {e}", screenshot=shot)
        except Exception as e:  # noqa: BLE001
            # D-R3-3：填票阶段（提交之前）任何异常都落 failed + 截图，绝不让裸异常
            # 穿出去让台账停在 confirmed。此刻绝未点「发票开具」，failed 是正确终态
            # （没开票，可 runner.py reset 重跑）。
            shot = _safe_screenshot(sess, "fill-failed")
            step = getattr(sess, "_step", "") or "unknown"
            return ledger.transition(
                request_id, "failed",
                error=f"FillError: 填票阶段异常（提交前，未提交）[{step}] {type(e).__name__}: {e}",
                screenshot=shot)
        shot = _shot_with_tall_viewport(
            sess, "filled", scroll_top=True,
            hide_selectors=list((blue.get("shot") or {}).get("hide_during_shot") or []))
        prev = _open_preview_and_shoot(sess, blue)   # W5：失败返回 None，降级只发票面截图
        rec = ledger.transition(request_id, "filled", screenshot=shot,
                                preview_screenshot=prev, page_totals=_jsonable(totals),
                                last_dry_run=bool(dry_run))
        if dry_run:
            print(f"  [--] dry-run：票面已填好并勾稽（价税合计 {totals.get('total_with_tax')}），未提交。"
                  f"截图 {shot}" + (f"；预览 {prev}" if prev else "（预览降级，无）"), file=sys.stderr)
            return rec
        verdict = (approve or _default_approve)(rec, shot)
        # h2：approve 三态（True/"no"/"timeout"），note 可区分「财务拒绝」与「超时」
        if verdict is not True:
            if verdict == "timeout":
                wait = int(settings.get("feishu", {}).get("approve_timeout_sec", 600))
                return ledger.transition(request_id, "cancelled",
                                         note=f"复核超时：{wait}s 未收到财务回复，自动取消")
            return ledger.transition(request_id, "cancelled", note="财务回复 N 拒绝")
        # 真实开具策略硬闸（用户硬约束 2026-12-01）：Y 通过≠可以真开。
        # 默认 False：停在这里（cancelled），绝不设 submit_attempted_at、绝不点「发票开具」；
        # 真实开票需求到来后把 tax.allow_real_issue 改 true 再 reset 重跑。
        if not bool(settings.get("tax", {}).get("allow_real_issue", False)):
            note = ("人工复核已通过；已停在「发票开具」前，票面在浏览器等人工确认"
                    "（tax.allow_real_issue=false；真实开票需求到来后置 true 并 reset 重跑）")
            print(f"  [||] 策略硬闸：复核 Y 已通过，按 allow_real_issue=false 停在「发票开具」前，未提交。截图 {shot}",
                  file=sys.stderr)
            # W-CAP8 ③（架构师最小改法）：状态仍 cancelled，加字段 paused_before_issue 区分
            return ledger.transition(request_id, "cancelled",
                                     note=note, screenshot=shot, paused_before_issue=True)
        # 提交前审计：不管后面发生什么，台账都能看出"这张单已经尝试点过提交"
        rec = ledger.update(request_id, submit_attempted_at=_now_iso())
        try:
            result = submit_blue_invoice(sess, blue, settings, rec)
        except SubmitBlocked as e:
            shot = _safe_screenshot(sess, "submit-blocked")
            _ev(settings, "issue_fail", entity, request_id=request_id, reason=f"SubmitBlocked: {e}")
            return ledger.transition(request_id, "failed", error=f"平台阻断: {e}", screenshot=shot)
        except SubmitUncertain as e:
            shot = _safe_screenshot(sess, "submit-uncertain")
            _ev(settings, "issue_fail", entity, request_id=request_id, reason=f"SubmitUncertain: {e}")
            print(f"  [!!] 提交结果不明：{e}\n      请到 全量发票查询 核实；已记 needs_manual_check，不会自动重试。截图 {shot}", file=sys.stderr)
            return ledger.transition(request_id, "needs_manual_check", error=str(e), screenshot=shot)
        except Exception as e:  # noqa: BLE001
            # 点击"发票开具"之后的任何非预期异常（浏览器崩/页面被关/截图或人工回调抛错）：
            # 票可能已经开出来了，绝不能让记录停在 filled。尽力留证 → needs_manual_check（进 NO_RETRY_FROM）。
            shot = _safe_screenshot(sess, "submit-crashed")
            err = f"提交阶段异常（结果不明，需人工核实）: {type(e).__name__}: {e}"
            _ev(settings, "issue_fail", entity, request_id=request_id, reason=err)
            print(f"  [!!] {err}\n      已记 needs_manual_check，不会自动重试。截图 {shot}", file=sys.stderr)
            return ledger.transition(request_id, "needs_manual_check", error=err, screenshot=shot)
        _ev(settings, "issue_ok", entity, request_id=request_id,
            reason=f"invoice_no={result.get('invoice_no')}")
        shot = _safe_screenshot(sess, "issued")
        rec = ledger.transition(request_id, "issued", invoice_no=result["invoice_no"],
                                dialog_text=result.get("dialog_text"), screenshot=shot, issued_at=_now_iso())
        files = download_invoice_files(sess, blue, settings, result["invoice_no"])
        # W-CAP16 ②：XML 下载完 → 解析开票人/税收分类落台账（票面是事实来源）
        xml_fields = {}
        xml_path = files.get("xml")
        if xml_path:
            from .invoice_xml import parse_invoice_xml, ledger_fields
            parsed = parse_invoice_xml(xml_path)
            if parsed:
                xml_fields = ledger_fields(parsed, rec)
        if xml_fields:
            rec = ledger.transition(request_id, "issued", **xml_fields)
        email = deliver_by_email(sess, blue, settings, rec)
        # 复审必修 A：按「有没有 pdf/ofd/xml 真文件」判——失败时 files 里是 *_error 键，
        # dict 非空但无真文件；真没交付成 → 留 issued（deliver 可补），不虚记 delivered
        has_file = any(files.get(k) for k in ("pdf", "ofd", "xml"))
        if not has_file and email.get("status") != "sent":
            note = (f"已开票，交付未完成：下载 {files.get('pdf_error') or files or '无产物'}；"
                    f"邮箱 {email.get('status')}")
            return ledger.transition(request_id, "issued", delivery_note=note,
                                     files=files, email_delivery=email)
        parts = []
        if email.get("status") == "sent":
            parts.append("税局邮箱代发")
        if has_file:
            parts.append("发票文件下载")
        method = " + ".join(parts) or "飞书附件"
        return ledger.transition(request_id, "delivered", files=files, email_delivery=email,
                                 delivery_method=method, delivered_at=_now_iso())


def _jsonable(d: dict) -> dict:
    return {k: (str(v) if isinstance(v, Decimal) else v) for k, v in d.items()}


def _now_iso() -> str:
    from .ledger import now_iso
    return now_iso()
