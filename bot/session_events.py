# -*- coding: utf-8 -*-
"""W-CAP22 步骤 6（设计 §5）：会话事件流水 + health 只读汇总。

事件文件 `data\\run\\session_events.jsonl`（只追加，一行一事件）：
`{ts, kind, entity_id, person_id, request_id?, reason?, elapsed_sec}`
kind = login_ok / login_fail / logout_ok / logout_fail / reuse / held /
       issue_ok / issue_fail（items scan 复用这几种，request_id 留空、reason=items-scan）。

写入全部吞异常（留痕失败绝不影响开票主流程）；
health 的成功率与告警**只统计带 request_id 的事件**（items-scan 成功不算登录成功）。
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

KINDS = ("login_ok", "login_fail", "logout_ok", "logout_fail",
         "reuse", "held", "issue_ok", "issue_fail",
         # R-022：额度计数——进登录流程即写 login_attempt（成败无关），切换写 switch
         "login_attempt", "switch")


def events_path(settings: dict) -> Path:
    # 经 C.data_dir 解析：测试的 conftest 重定向挂在该函数上，直读 settings 相对值
    # 会绕过隔离写进生产 data/run/session_events.jsonl（2026-12-08 污染事故）。
    from . import config as C
    return C.data_dir(settings) / "run" / "session_events.jsonl"


def append(settings: dict, kind: str, *, entity_id: str = "",
           person_id: str = "", request_id: str = "", reason: str = "",
           elapsed_sec: float | None = None) -> None:
    """追加一个事件；任何失败只 warning。"""
    if kind not in KINDS:
        log.warning("session_events: 未知 kind %r，仍记录", kind)
    rec = {"ts": datetime.now(timezone(timedelta(hours=8))).isoformat(),
           "kind": kind, "entity_id": entity_id, "person_id": person_id}
    if request_id:
        rec["request_id"] = request_id
    if reason:
        rec["reason"] = str(reason)[:200]
    if elapsed_sec is not None:
        rec["elapsed_sec"] = round(float(elapsed_sec), 1)
    try:
        p = events_path(settings)
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as e:  # noqa: BLE001
        log.warning("session_events 写入失败: %s", e)


def read_all(settings: dict) -> list[dict]:
    """只读：全部事件（坏行跳过）。"""
    try:
        lines = events_path(settings).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for ln in lines:
        ln = ln.strip()
        if not ln:
            continue
        try:
            out.append(json.loads(ln))
        except Exception:  # noqa: BLE001
            continue
    return out


def summarize(settings: dict, *, now: datetime | None = None) -> dict:
    """health 用只读汇总（设计 §5 四项 + 告警）。

    成功率与告警只统计带 request_id 的事件（items scan 等工具流量不计）。"""
    now = now or datetime.now(timezone(timedelta(hours=8)))
    events = read_all(settings)
    # 成功率与告警只统计**带单号**的事件；CLI 人工命令（request_id=cli-login/cli-logout）
    # 不计入——否则一次手工登录会稀释自动登录真实成功率（测试验收 2026-12-08 裁定项）
    with_req = [e for e in events
                if e.get("request_id") and not str(e["request_id"]).startswith("cli-")]
    logins = [e for e in with_req if e.get("kind") in ("login_ok", "login_fail")]
    last_login = logins[-1] if logins else None
    issues = [e for e in with_req if e.get("kind") in ("issue_ok", "issue_fail")]
    last_issue = issues[-1] if issues else None
    day_ago = now - timedelta(hours=24)
    recent = [e for e in logins
              if _parse_ts(e.get("ts")) and _parse_ts(e["ts"]) > day_ago]
    ok24 = [e for e in recent if e.get("kind") == "login_ok"]
    rate = {"samples": len(recent),
            "ok": len(ok24),
            "rate": round(len(ok24) / len(recent), 3) if recent else None,
            "avg_sec": (round(sum(e.get("elapsed_sec") or 0 for e in recent) / len(recent), 1)
                        if recent else None)}
    alerts = _alerts(settings, events, last_login, rate)
    # R-022：每人近 60 分钟登录额度用量（login_attempt+switch，滚动窗口）
    from .login_cap import max_attempts as _cap_max
    _mx = _cap_max(settings)
    _cap_win = now - timedelta(minutes=60)
    _cap_acc: dict[str, dict] = {}
    for e in events:
        if e.get("kind") not in ("login_attempt", "switch"):
            continue
        _ts = _parse_ts(e.get("ts"))
        if _ts is None or _ts > now or _ts <= _cap_win:
            continue
        _pid = str(e.get("person_id") or "?")
        _a = _cap_acc.setdefault(_pid, {"n": 0, "earliest": None})
        _a["n"] += 1
        if _a["earliest"] is None or _ts < _a["earliest"]:
            _a["earliest"] = _ts
    login_cap = {pid: {"used": a["n"], "max": _mx,
                       "resume_at": (a["earliest"] + timedelta(minutes=60)).isoformat()}
                 for pid, a in _cap_acc.items()}
    # 额度挂起张数（不进告警，rc 不变）
    try:
        from . import config as _C
        from .ledger import Ledger as _Led
        _led = _Led(_C.ledger_path(settings))
        cap_held = sum(1 for r in _led.list(status="waiting_login")
                       if r.get("hold_reason") == "login_hourly_cap")
    except Exception:  # noqa: BLE001  台账读不到不算健康检查失败
        cap_held = 0
    return {"inflight": _inflight(settings), "last_login": last_login,
            "last_issue": last_issue, "login_24h": rate, "alerts": alerts,
            "login_cap": login_cap, "cap_held": cap_held}


def _parse_ts(ts) -> "datetime | None":
    try:
        return datetime.fromisoformat(str(ts))
    except Exception:  # noqa: BLE001
        return None


def _inflight(settings: dict) -> list[dict]:
    """在途单清单：从台账读（confirmed / waiting_login / waiting_entity）。"""
    try:
        from . import config as C
        from .ledger import Ledger
        led = Ledger(C.ledger_path(settings))
        out = []
        for st in ("confirmed", "waiting_login", "waiting_entity"):
            for rec in led.list(status=st):
                out.append({"request_id": rec["request_id"], "status": st,
                            "entity_id": rec.get("entity_id")})
        return out
    except Exception as e:  # noqa: BLE001  台账读不到不算健康检查失败
        log.warning("health 在途单读取失败: %s", e)
        return []


def _alerts(settings: dict, events: list[dict], last_login, rate) -> list[str]:
    """设计 §5 四条告警（⚠️）。"""
    alerts: list[str] = []
    inflight = [r for r in _inflight(settings) if r["status"] == "waiting_login"]
    if inflight:
        alerts.append(f"存在待登录单：{'、'.join(r['request_id'] for r in inflight)}")
    if last_login and last_login.get("kind") == "login_fail":
        ts = _parse_ts(last_login.get("ts"))
        ok_after = [e for e in events
                    if e.get("request_id") and e.get("kind") in ("login_ok", "logout_ok")
                    and (_parse_ts(e.get("ts")) or _parse_ts(last_login["ts"])) > ts]
        if (ts and (datetime.now(timezone(timedelta(hours=8))) - ts).total_seconds() < 3600
                and not ok_after):
            alerts.append(f"最近一次登录失败且 60 分钟内没有成功：{last_login.get('request_id', '')}"
                          f" {str(last_login.get('reason'))[:80]}")
    lf = [e for e in events if e.get("kind") == "logout_fail"]
    if lf:
        ts = _parse_ts(lf[-1].get("ts"))
        ok_after = [e for e in events
                    if e.get("request_id") and e.get("kind") in ("login_ok", "logout_ok")
                    and ts and (_parse_ts(e.get("ts")) or ts) > ts]
        if not ok_after:
            alerts.append("存在 logout_fail 且其后没有 login_ok / logout_ok（可能仍在线）")
    if rate["samples"] >= 5 and rate["rate"] is not None and rate["rate"] < 0.8:
        alerts.append(f"24h 登录成功率 {rate['rate']:.0%}（样本 {rate['samples']}）< 80%")
    return alerts
