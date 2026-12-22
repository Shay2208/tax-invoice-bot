"""红字发票开具 RPA 骨架（参考文档"二"，Phase 4 / WP8）。

流程（方案 §4.3）：
    红字发票开具 → 红字信息确认单录入 → 按原蓝字发票号码查询 → 预览 → 选择 → 提交

输入 = 原蓝字发票号（`ref_invoice_no`）+ 红冲原因（`red_reason`，自由文本）。
**提交前强制人工复核、提交永不自动重试** —— 与蓝字同一套门（方案 §2 决策 2/3）。

⚠ 当前状态：**全部未实勘**。`config/selectors/red_issue.json` 只有占位与预期键名，
所有函数一律 `raise ScoutRequired(...)`。等 R9（登录态 + 财务在场）跑
`python runner.py scout red` 导出 DOM 固化选择器后，这里只需按蓝字 `tax_blue.py`
的同样结构补实现，不需要改函数签名 / 状态机 / 调用方。

为什么先写骨架：签名、ledger 字段、notify 钩子、截图点、状态机语义先定下来，
R 阶段只填"怎么点页面"，不会牵动 caller。

红线（与蓝字一致）：
- 点"提交"后结果不明 → needs_manual_check + 尽力截图，**绝不二次点击**；
- 提交阶段的任何非预期异常同样落 needs_manual_check，不许停在中间态。
"""
from __future__ import annotations

import sys
from typing import Callable

from . import config as C
from .code_relay import CodeProvider
from .ledger import NO_RETRY_FROM, Ledger, LedgerError
from .tax_session import LoginError, TaxSession

ApproveFn = Callable[[dict, str], bool]

# 与 tax_blue 同源的异常语义，复用同一套（不在这里重复定义，避免两处语义漂移）
from .tax_blue import (  # noqa: E402  —— 放在常量之后，保持"红字依赖蓝字的门"这一顺序可读
    FillError,
    ScoutRequired,
    SubmitBlocked,
    SubmitUncertain,
    _safe_screenshot,
)

__all__ = [
    "ScoutRequired",
    "FillError",
    "SubmitBlocked",
    "SubmitUncertain",
    "open_red_page",
    "fill_red_confirmation",
    "submit_red_invoice",
    "run_red_invoice",
]

# 红字请求允许的 ledger 状态（沿用蓝字的主链 + 悬置态）
_RED_ALLOWED_FROM = {"confirmed", "parsed"}


def _scout_required(what: str) -> ScoutRequired:
    return ScoutRequired(
        f"red_issue.json 尚未实勘：{what} 缺选择器。请在有登录态的机器上运行 "
        f"`python runner.py scout red --entity <entity_id>`，按六站导览导出 DOM 后固化 "
        f"config/selectors/red_issue.json（可参照 blue_issue.json 的 _meta / verified 约定）。"
    )


def is_surveyed(red: dict) -> bool:
    """red_issue.json 是否已经实勘过。

    判据：`_meta.verified_at` 非空 **且** 至少有一个 selector 标了 verified=true。
    只看文件存在是不够的——WP8 先放了占位文件（全 false、verified_at=null），
    那种状态下绝不允许进入会话/启动浏览器，必须继续 ScoutRequired。
    """
    meta = red.get("_meta") or {}
    if not meta.get("verified_at"):
        return False
    for _path, node in _walk_selector_nodes(red):
        if node.get("verified") is True:
            return True
    return False


def _walk_selector_nodes(obj, path=""):
    if isinstance(obj, dict):
        if isinstance(obj.get("selector"), str):
            yield path, obj
        for k, v in obj.items():
            if not k.startswith("_"):
                yield from _walk_selector_nodes(v, f"{path}.{k}" if path else k)


def _require_surveyed(red: dict, what: str) -> None:
    """未实勘就立刻停，绝不进会话、绝不启动浏览器。"""
    if not is_surveyed(red):
        raise _scout_required(what)


def open_red_page(session: TaxSession, red: dict, rec: dict) -> None:
    """进入 红字发票开具 页并打开「红字信息确认单录入」。

    实勘后要做的事（照 blue 的 open_makeout_page）：goto 入口 → 点"红字发票开具"
    → 进入确认单录入页 → 校验页头，未到位抛 FillError。
    """
    _require_surveyed(red, "红字发票开具页入口 / 确认单录入页")


def fill_red_confirmation(session: TaxSession, red: dict, rec: dict) -> dict:
    """填「红字信息确认单」：按原蓝字发票号查询 → 核对票面 → 预览 → 选择。

    实勘后要做的事：填 ref_invoice_no → 点查询 → 回读原票关键字段（发票号/金额/购买方）
    与 rec 对齐 → 填/选红冲原因 → 点预览 → 确认选择。任一步不符抛 FillError（提交前，可重跑）。

    返回（实勘后）：{"preview_page_total": Decimal|None, "reason_text": str}
    """
    _require_surveyed(red, "红字信息确认单录入 / 按发票号码查询 / 预览选择")
    return {}


def submit_red_invoice(session: TaxSession, red: dict, settings: dict, rec: dict) -> dict:
    """点「提交」→ 状态机：成功抓红字发票号 / 平台阻断 / 结果不明。

    实勘后照 blue 的 submit_blue_invoice：点击在 while 之外（只一次）；
    成功/阻断/扫脸三态识别；超时 → SubmitUncertain。返回 {"invoice_no", "dialog_text"}。
    """
    _require_surveyed(red, "红字提交按钮与提交后弹窗")
    return {}


def run_red_invoice(settings: dict, ledger: Ledger, request_id: str, *, dry_run: bool,
                    approve: ApproveFn | None = None,
                    code_provider: CodeProvider | None = None,
                    notify: Callable[[str, "str | None"], None] | None = None,
                    auto_confirm: bool = False) -> dict:
    """一张红票的完整编排。签名与 `tax_blue.run_blue_invoice` 对齐，便于 listener/job 复用。

    ledger 语义与蓝字一致：
        parsed → confirmed → filled → (dry_run 止) → issued → delivered
        SubmitBlocked / 提交前 FillError/LoginError → failed（终态，重开需 reset）
        SubmitUncertain 或提交阶段非预期异常 → needs_manual_check（进 NO_RETRY_FROM）

    额外的红字前置校验（本项目特有，防重复红冲）：
        - rec 必须带 `ref_invoice_no`（原蓝字发票号）与 `red_reason`；
        - **原蓝票必须已 issued/delivered**（在台账里查得到且已开票）——
          对没开出来的票做红冲是无意义且危险的。

    目前选择器未实勘 → 前置校验通过后即在 open_red_page 抛 ScoutRequired。
    """
    rec = ledger.get(request_id)
    if rec is None:
        raise LedgerError(f"{request_id} 不存在")

    # ---- 入参前置校验（不依赖页面，现在就能跑） ----
    ref_no = str(rec.get("ref_invoice_no") or "").strip()
    if not ref_no:
        raise LedgerError(f"{request_id} 缺 ref_invoice_no（原蓝字发票号），无法红冲")
    reason = str(rec.get("red_reason") or "").strip()
    if not reason:
        raise LedgerError(f"{request_id} 缺 red_reason（红冲原因），无法红冲")

    # 防重复红冲：原蓝票必须已在台账里且已开票
    blue_rec = next((r for r in ledger.list() if r.get("invoice_no") == ref_no), None)
    if blue_rec is None:
        raise LedgerError(
            f"{request_id} 的原蓝票 {ref_no} 不在台账里，无法确认它已开出，拒绝红冲")
    if blue_rec.get("status") not in ("issued", "delivered"):
        raise LedgerError(
            f"{request_id} 的原蓝票 {ref_no} 状态为 {blue_rec.get('status')}，"
            f"只有 issued/delivered 的票才能红冲（防重复红冲/误红冲）")

    # ---- 状态门（与蓝字同源） ----
    if rec["status"] in NO_RETRY_FROM:
        raise LedgerError(f"{request_id} 处于 {rec['status']}，禁止自动重开（请用 runner.py resolve 处置）")
    if rec["status"] == "filled":
        if not rec.get("last_dry_run"):
            raise LedgerError(
                f"{request_id} 处于 filled 且不是 dry-run 留下的，禁止自动重跑"
                f"（请用 runner.py resolve 处置，或 runner.py reset 回 parsed）")
    elif rec["status"] != "confirmed":
        if rec["status"] == "parsed":
            if not auto_confirm:
                raise LedgerError(
                    f"{request_id} 状态为 parsed，需先确认（python runner.py confirm {request_id}），"
                    f"或显式加 --auto-confirm")
            rec = ledger.transition(request_id, "confirmed",
                                    note="auto-confirmed by --auto-confirm (red)")
        else:
            raise LedgerError(f"{request_id} 状态为 {rec['status']}，需 confirmed 才能红冲")

    entity = C.get_entity(settings, rec["entity_id"])
    try:
        red = C.load_selectors(settings, "red_issue")
    except C.ConfigError as e:
        raise _scout_required("选择器文件 red_issue.json") from e
    # 占位文件存在 ≠ 已实勘。未实勘就在这里停：不进会话、不启浏览器、不读凭据。
    _require_surveyed(red, "红字流程全部页面")

    # ---- 下面是"实勘后填实现"的编排骨架 ----
    with TaxSession(settings, entity) as sess:
        sess.notify = notify
        res = sess.ensure_logged_in(code_provider)
        if not res.ok:
            return ledger.transition(request_id, "failed", error=f"登录未完成: {res.reason}",
                                     screenshot=res.screenshot, login_steps=res.steps)
        try:
            open_red_page(sess, red, rec)
            preview = fill_red_confirmation(sess, red, rec)
        except (FillError, LoginError) as e:
            shot = _safe_screenshot(sess, "red-fill-failed")
            return ledger.transition(request_id, "failed", error=f"{type(e).__name__}: {e}", screenshot=shot)
        shot = _safe_screenshot(sess, "red-filled")
        rec = ledger.transition(request_id, "filled", screenshot=shot,
                                preview=_jsonable(preview or {}), last_dry_run=bool(dry_run))
        if dry_run:
            print(f"  [--] dry-run：红字确认单已备好，未提交。截图 {shot}", file=sys.stderr)
            return rec
        ok_approve = (approve or _red_approve)(rec, shot)
        if not ok_approve:
            return ledger.transition(request_id, "cancelled", note="人工复核未通过（红字）")
        # 真实开具策略硬闸（与蓝票同构，读同一个 tax.allow_real_issue）
        if not bool(settings.get("tax", {}).get("allow_real_issue", False)):
            note = ("人工复核已通过；按策略停在红字提交前，未提交"
                    "（tax.allow_real_issue=false；真实开票需求到来后置 true 并 reset 重跑）")
            print(f"  [||] 策略硬闸：红字复核已通过，按 allow_real_issue=false 停在提交前，未提交。截图 {shot}",
                  file=sys.stderr)
            return ledger.transition(request_id, "cancelled", note=note, screenshot=shot)
        rec = ledger.update(request_id, submit_attempted_at=_now_iso())
        try:
            result = submit_red_invoice(sess, red, settings, rec)
        except SubmitBlocked as e:
            shot = _safe_screenshot(sess, "red-submit-blocked")
            return ledger.transition(request_id, "failed", error=f"平台阻断: {e}", screenshot=shot)
        except SubmitUncertain as e:
            shot = _safe_screenshot(sess, "red-submit-uncertain")
            print(f"  [!!] 红字提交结果不明：{e}\n      请到 全量发票查询 核实；已记 needs_manual_check。截图 {shot}",
                  file=sys.stderr)
            return ledger.transition(request_id, "needs_manual_check", error=str(e), screenshot=shot)
        except Exception as e:  # noqa: BLE001
            shot = _safe_screenshot(sess, "red-submit-crashed")
            err = f"红字提交阶段异常（结果不明，需人工核实）: {type(e).__name__}: {e}"
            print(f"  [!!] {err}\n      已记 needs_manual_check。截图 {shot}", file=sys.stderr)
            return ledger.transition(request_id, "needs_manual_check", error=err, screenshot=shot)
        shot = _safe_screenshot(sess, "red-issued")
        return ledger.transition(request_id, "issued", invoice_no=result["invoice_no"],
                                 dialog_text=result.get("dialog_text"), screenshot=shot,
                                 issued_at=_now_iso())


def _red_approve(rec: dict, screenshot: str | None) -> bool:
    """终端复核（CLI 路径用；listener 路径由 ApproveWaiter 提供同语义的门）。"""
    print("\n" + "=" * 64, file=sys.stderr)
    print(f"请核对【红字】确认单（截图: {screenshot}）", file=sys.stderr)
    print(f"  主体     : {rec['entity_id']}", file=sys.stderr)
    print(f"  原蓝票号 : {rec.get('ref_invoice_no')}", file=sys.stderr)
    print(f"  红冲原因 : {rec.get('red_reason')}", file=sys.stderr)
    print("=" * 64, file=sys.stderr)
    try:
        ans = input("确认提交红字？输入完整 Y 确认，其他任意键取消: ").strip()
    except EOFError:
        return False
    return ans == "Y"


def _jsonable(d: dict) -> dict:
    from decimal import Decimal
    return {k: (str(v) if isinstance(v, Decimal) else v) for k, v in d.items()}


def _now_iso() -> str:
    from .ledger import now_iso
    return now_iso()
