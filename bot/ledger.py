"""ledger.jsonl：唯一事实来源。只追加，每行是某 request_id 在某时刻的完整快照。

状态机：
    pending → parsed → confirmed → filled → issued → delivered
    任一非终态可 → failed | needs_manual_check | cancelled
    终态：issued delivered failed cancelled
    needs_manual_check 非终态：人工到税局核实后，用 `runner.py resolve <id> --issued|--cancelled|--failed` 处置；
        要整单重开则 `runner.py reset <id>` 回到 parsed（唯一合法的状态回退通道）。
    filled：dry-run 留下的（last_dry_run=true）可直接再跑；正式流程留下的走 resolve / reset。
"""
from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timezone, timedelta
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Callable, Iterator

log = logging.getLogger(__name__)

TZ = timezone(timedelta(hours=8))

STATUS_ORDER = ["pending", "parsed", "confirmed", "filled", "issued", "delivered"]
TERMINAL = {"issued", "delivered", "failed", "cancelled"}
# 真正"不能再转出去"的状态。issued 不算：主链上 issued → delivered 是正常一步。
# 注：TERMINAL 仍用于"能不能取消"这类业务判断（已开票不能取消），两者语义不同，别合并。
DEAD_TERMINAL = {"delivered", "failed", "cancelled"}
# 到达这些状态后，重跑不得再碰税局页面
NO_RETRY_FROM = {"issued", "delivered", "needs_manual_check"}

# needs_manual_check 是"可能已经开票"的悬置态，不在主链上（stage_index=-1），
# 所以 stage_index 回退检查对它整条失效 —— 曾可岔到全部 9 个目标（含 parsed/filled），
# 等于把"可能已开票"的单悄悄改回待开票。这里给它一份显式目标白名单：
#   只允许 resolve 的三个结局（issued / cancelled / failed）。
# 要整单重开必须走 Ledger.reset()（人工兜底，需先到税局确认没开出）。
NEEDS_CHECK_TARGETS = {"issued", "cancelled", "failed"}

# W-ENT1：waiting_entity（待切换主体）——已确认、未填票、等人在机器人浏览器切换主体。
# 非终态、非主链（stage_index=-1），显式白名单：回 confirmed（人工切好主体后「继续」）
# 或 cancelled（超时/主动取消）。不进 NO_RETRY_FROM（「继续」后重跑必须被允许）。
WAITING_ENTITY_TARGETS = {"confirmed", "cancelled"}
# W-CAP22 §3.5：waiting_login（待登录）同为悬置态，合法去向只有 confirmed（自动重试/「继续」）和 cancelled
WAITING_LOGIN_TARGETS = {"confirmed", "cancelled"}

# RLock：transition()/update() 持锁期间会再调 _write()，非可重入锁会自锁死
_lock = threading.RLock()

# W-CAP21 ①b：单号高水位文件（ledger.jsonl 同目录 ledger.highwater.json）
# 结构 {"INV-20261208": 3}，键 = prefix-day，值 = 已用过的最大序号。容错：坏文件按空处理。


def _highwater_path(ledger_path: Path) -> Path:
    return ledger_path.parent / (ledger_path.name + ".highwater.json")


def _highwater_get(ledger_path: Path, prefix: str, day: str) -> int:
    p = _highwater_path(ledger_path)
    try:
        data = json.loads(p.read_text(encoding="utf-8") or "{}")
        return int(data.get(f"{prefix}-{day}", 0))
    except Exception:  # noqa: BLE001
        return 0


def _highwater_bump(ledger_path: Path, request_ids: list[str]) -> None:
    """把用过的单号序号记进高水位文件（purge 侧 bump_highwater 也用它）。"""
    updates: dict[str, int] = {}
    for rid in request_ids:
        parts = str(rid).rsplit("-", 1)
        if len(parts) != 2 or not parts[1].isdigit():
            continue
        updates[parts[0]] = max(updates.get(parts[0], 0), int(parts[1]))
    if not updates:
        return
    with _lock:
        p = _highwater_path(ledger_path)
        try:
            data = json.loads(p.read_text(encoding="utf-8") or "{}")
        except Exception:  # noqa: BLE001
            data = {}
        if not isinstance(data, dict):
            data = {}
        for k, v in updates.items():
            data[k] = max(int(data.get(k, 0)), v)
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, sort_keys=True), encoding="utf-8")
        tmp.replace(p)


def bump_highwater(ledger_path: Path, request_ids: list[str]) -> None:
    """purge 专用公开入口：删除单号前把它们的序号记进高水位，防止当日单号重用。"""
    _highwater_bump(ledger_path, request_ids)


def now_iso() -> str:
    return datetime.now(TZ).isoformat(timespec="seconds")


def is_terminal(status: str) -> bool:
    return status in TERMINAL


def stage_index(status: str) -> int:
    """主链上的序号；非主链状态返回 -1。"""
    return STATUS_ORDER.index(status) if status in STATUS_ORDER else -1


class LedgerError(Exception):
    pass


_CENT = Decimal("0.01")


def _to_money(x: Any) -> Decimal:
    return Decimal(str(x)).quantize(_CENT, rounding=ROUND_HALF_UP)


class Ledger:
    def __init__(self, path: Path, *, on_change: Callable[[dict, str, str, str], None] | None = None):
        """W-CAP21 ①a：可选变更回调 on_change(rec, kind, frm, to)。
        kind ∈ {"transition", "reset"}；同状态 transition 不触发；回调异常只记日志。
        默认 None，所有既有用法行为不变。"""
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.on_change = on_change

    def _fire(self, rec: dict, kind: str, frm: str, to: str) -> None:
        if self.on_change is None:
            return
        try:
            self.on_change(rec, kind, frm, to)
        except Exception as e:  # noqa: BLE001   回调失败绝不影响台账写入
            log.warning("ledger on_change 回调失败 %s: %s", rec.get("request_id"), e)

    # ---------- 读 ----------
    def _iter_lines(self) -> Iterator[dict]:
        if not self.path.exists():
            return
        with self.path.open("r", encoding="utf-8") as f:
            for ln, line in enumerate(f, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    yield json.loads(line)
                except json.JSONDecodeError as e:
                    raise LedgerError(f"{self.path}:{ln} 不是合法 JSON: {e}") from e

    def all(self) -> dict[str, dict]:
        """request_id → 最新快照。"""
        out: dict[str, dict] = {}
        for rec in self._iter_lines():
            out[rec["request_id"]] = rec
        return out

    def get(self, request_id: str) -> dict | None:
        return self.all().get(request_id)

    def list(self, status: str | None = None, entity_id: str | None = None) -> list[dict]:
        recs = list(self.all().values())
        if status:
            recs = [r for r in recs if r["status"] == status]
        if entity_id:
            recs = [r for r in recs if r["entity_id"] == entity_id]
        return sorted(recs, key=lambda r: r["request_id"])

    def next_request_id(self, prefix: str = "INV") -> str:
        day = datetime.now(TZ).strftime("%Y%m%d")
        same_day = [r for r in self.all().values() if r["request_id"].startswith(f"{prefix}-{day}-")]
        local_max = max((int(r["request_id"].rsplit("-", 1)[1]) for r in same_day), default=0)
        # W-CAP21 ①b：单号高水位——purge 清掉当天最大号后，下一张真票不得重用该号
        n = max(local_max, _highwater_get(self.path, prefix, day)) + 1
        return f"{prefix}-{day}-{n:04d}"

    # ---------- 写 ----------
    def _write(self, rec: dict) -> None:
        with _lock, self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def create(self, rec: dict) -> dict:
        if "request_id" not in rec:
            rec["request_id"] = self.next_request_id()
        if self.get(rec["request_id"]):
            raise LedgerError(f"{rec['request_id']} 已存在")
        rec.setdefault("status", "pending")
        rec.setdefault("created_at", now_iso())
        rec.setdefault("history", [])
        rec["history"].append({"at": now_iso(), "to": rec["status"]})
        self._write(rec)
        _highwater_bump(self.path, [rec["request_id"]])   # W-CAP21 ①b：占用即记高水位
        return rec

    def update(self, request_id: str, **fields: Any) -> dict:
        """原地更新字段，不改状态。"""
        with _lock:
            rec = self.get(request_id)
            if not rec:
                raise LedgerError(f"{request_id} 不存在")
            rec.update(fields)
            rec["updated_at"] = now_iso()
            self._write(rec)
            return rec

    def transition(self, request_id: str, to: str, **fields: Any) -> dict:
        """状态流转：校验合法迁移，追加 history，写新快照。状态确实变化 → 锁外触发 on_change。"""
        fired: tuple[str, str] | None = None
        rec: dict = {}
        with _lock:
            rec = self.get(request_id)
            if not rec:
                raise LedgerError(f"{request_id} 不存在")
            frm = rec["status"]
            if frm == to:
                rec.update(fields)
                self._write(rec)
                return rec
            # 只有 failed / cancelled 是"死终态"；issued 仍是主链上的一步（issued → delivered 合法）。
            # 主链回退由下面的 stage_index 检查统一拦住，所以这里不能把 issued 当死终态。
            # W-CAP8 ③：硬闸停驻（cancelled + paused_before_issue）是"等人工点开具"的悬置，
            # 允许 resolve 到 issued（人工补录）/ failed；其余仍拦。
            paused = frm == "cancelled" and bool(rec.get("paused_before_issue"))
            if frm in DEAD_TERMINAL and not (paused and to in ("issued", "failed")):
                raise LedgerError(f"{request_id} 已是终态 {frm}，不能转到 {to}")
            # issued 只能继续沿主链走到 delivered；不允许岔到 failed/cancelled/needs_manual_check
            if frm in TERMINAL and to not in STATUS_ORDER:
                raise LedgerError(f"{request_id} 已开票（{frm}），不能转到 {to}")
            # needs_manual_check 不在主链（stage_index=-1），下面的回退检查对它无效，必须显式白名单。
            # 否则它能岔到 parsed/filled —— 把"可能已开票"的单改回待开票重开（评审 §5 首条高危）。
            if frm == "needs_manual_check" and to not in NEEDS_CHECK_TARGETS:
                raise LedgerError(
                    f"{request_id} 处于 needs_manual_check，只能转到 "
                    f"{sorted(NEEDS_CHECK_TARGETS)}；要整单重开请用 runner.py reset（需先确认税局未开出）")
            # W-ENT1：waiting_entity 同为悬置态（stage_index=-1），显式白名单
            if frm == "waiting_entity" and to not in WAITING_ENTITY_TARGETS:
                raise LedgerError(
                    f"{request_id} 处于 waiting_entity（待切换主体），只能转到 "
                    f"{sorted(WAITING_ENTITY_TARGETS)}；要整单重开请用 runner.py reset")
            # W-CAP22 §3.5：waiting_login（待登录）同白名单；→ failed 非法（登录失败不是业务失败）
            if frm == "waiting_login" and to not in WAITING_LOGIN_TARGETS:
                raise LedgerError(
                    f"{request_id} 处于 waiting_login（待登录），只能转到 "
                    f"{sorted(WAITING_LOGIN_TARGETS)}；要整单重开请用 runner.py reset")
            if to in STATUS_ORDER and stage_index(to) <= stage_index(frm) and stage_index(frm) >= 0:
                raise LedgerError(f"{request_id} 不能从 {frm} 回退到 {to}")
            rec.update(fields)
            rec["status"] = to
            # D-LEDGER-1 台账卫生：离开失败态时清残留 error，防止成功记录挂着上一轮的旧错误。
            # failed / needs_manual_check 的 error 由调用方传入（此处 fields 里已有，不覆盖）。
            if to not in ("failed", "needs_manual_check") and "error" not in fields:
                rec["error"] = None
            rec.setdefault("history", []).append({"at": now_iso(), "from": frm, "to": to,
                                                  "note": fields.get("note") or fields.get("error")})
            rec["updated_at"] = now_iso()
            self._write(rec)
            fired = (frm, to)
        # W-CAP21 ①a：回调放锁外（回调里有网络请求，不能占台账锁）
        if fired:
            self._fire(rec, "transition", fired[0], fired[1])
        return rec

    def reset(self, request_id: str, note: str = "") -> dict:
        """人工授权的回退到 parsed。**只给 `runner.py reset` 用**。

        普通 transition 禁止回退（:134-137）；此处是唯一的例外通道，前提是操作员已到税局
        "全量发票查询"确认这张票没有开出来。issued/delivered 不允许 reset（票已开出）。
        """
        with _lock:
            rec = self.get(request_id)
            if not rec:
                raise LedgerError(f"{request_id} 不存在")
            frm = rec["status"]
            if frm in ("issued", "delivered"):
                raise LedgerError(f"{request_id} 已是 {frm}，不能 reset（发票已开出）")
            rec.update({k: v for k, v in {"last_dry_run": False, "submit_attempted_at": None,
                                          "error": None, "login_steps": None,
                                          "note": None, "entity_found": None,
                                          "entity_title_raw": None,
                                          "waiting_entity_since": None,
                                          "entity_mismatch_count": None,
                                          # W-CAP22 §3.5：reset 清登录悬置字段
                                          "waiting_login_since": None,
                                          # R-021：窗外挂起字段一并清
                                          "hold_reason": None,
                                          "resume_at": None,
                                          "login_attempts": None}.items()})
            # error/note/login_steps 清残留（D-LEDGER-1 / W-note / 测试 d05e4f9；
            # note 过期的「拒绝/取消备注」挂在后续 filled 记录上会误导财务）
            rec["status"] = "parsed"
            rec.setdefault("history", []).append({"at": now_iso(), "from": frm, "to": "parsed",
                                                  "note": note or "manual reset"})
            rec["updated_at"] = now_iso()
            self._write(rec)
        # W-CAP21 ①a：锁外触发 kind="reset"
        self._fire(rec, "reset", frm, "parsed")
        return rec

    # ---------- 金额勾稽 ----------
    @staticmethod
    def validate_amounts(rec: dict) -> list[str]:
        """返回错误列表；空列表 = 通过。全部用 Decimal 分级计算。"""
        errs: list[str] = []
        lines = rec.get("lines") or []
        if not lines:
            return ["明细为空"]
        sum_amt = Decimal("0")
        sum_tax = Decimal("0")
        # price_includes_tax=True：单价/amount 为含税价（税局票面"含税"开关打开）
        # 含税金额 = qty×price；不含税金额 = 含税/(1+rate) 四舍五入到分；税额 = 含税 − 不含税（税局页面算法，待实勘核对）
        incl = bool(rec.get("price_includes_tax"))
        for i, ln in enumerate(lines, 1):
            try:
                qty = Decimal(str(ln["qty"]))
                price = _to_money(ln["price"])
                rate = Decimal(str(ln.get("tax_rate", 0)))
            except Exception as e:  # noqa: BLE001
                errs.append(f"第{i}行 数字不合法: {e}")
                continue
            if incl:
                gross = _to_money(qty * price)
                amt = (gross / (Decimal("1") + rate)).quantize(_CENT, rounding=ROUND_HALF_UP)
                tax = gross - amt
            else:
                gross = None
                amt = _to_money(qty * price)
                tax = _to_money(amt * rate)
            given = _to_money(ln["amount"]) if ln.get("amount") is not None else None
            if given is not None and given != (gross if incl else amt):
                errs.append(f"第{i}行 amount={ln['amount']} ≠ qty×price={'含税' if incl else ''}{gross if incl else amt}")
            if ln.get("tax") is not None and _to_money(ln["tax"]) != tax:
                errs.append(f"第{i}行 tax={ln['tax']} ≠ 应算税额={tax}")
            ln["amount"], ln["tax"] = float(amt), float(tax)
            ln["amount_with_tax"] = float(amt + tax)
            sum_amt += amt
            sum_tax += tax
        total_ex = _to_money(rec.get("total_ex_tax", sum_amt))
        total_tax = _to_money(rec.get("total_tax", sum_tax))
        total_wt = _to_money(rec.get("total_with_tax", total_ex + total_tax))
        if total_ex != sum_amt:
            errs.append(f"不含税合计 {total_ex} ≠ Σ明细 {sum_amt}")
        if total_tax != sum_tax:
            errs.append(f"税额合计 {total_tax} ≠ Σ明细税额 {sum_tax}")
        if total_wt != _to_money(total_ex + total_tax):
            errs.append(f"价税合计 {total_wt} ≠ 不含税+税额 {total_ex + total_tax}")
        rec["total_ex_tax"], rec["total_tax"], rec["total_with_tax"] = float(total_ex), float(total_tax), float(total_wt)
        return errs
