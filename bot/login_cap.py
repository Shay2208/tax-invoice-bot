# -*- coding: utf-8 -*-
"""R-022 自然人小时登录额度（唯一判定来源）。

规则（用户 2026-12-09 拍板）：同一自然人滚动 60 分钟内「登录 + 账号内切换」
不得超过 5 次（税局风控），代码上限 ``tax.login_hourly_max`` 默认 4——留 1 次
给财务本人手动登录。

- 计数只用 ``session_events.jsonl`` 一个账本：进入登录流程那一刻写一条
  ``login_attempt``（成败无关——中途崩溃两头都不写会少计），账号内切换写
  ``switch``。reuse / logout / health 不计。
- ``login_cap_state``：按 person_id 数滚动 60 分钟；capped = used ≥ max；
  resume_at = 窗口内最早一条 ts + 60 分钟（额度自动空出的时刻）。
- ``record_attempt``：封装写事件，任何失败只 warning（留痕不影响主流程）。
- 与 R-021 串联：窗外判定在前（窗外根本不计额度），额度判定在后。
- ``now`` 注入（aware datetime；naive ValueError），测试不 patch 时钟。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
    _TZ = ZoneInfo("Asia/Shanghai")
except Exception:  # noqa: BLE001  Windows 无 tzdata 包：中国无夏令时，固定 +8 等价
    _TZ = timezone(timedelta(hours=8), "Asia/Shanghai")

_COUNT_KINDS = ("login_attempt", "switch")
_WINDOW = timedelta(minutes=60)


def max_attempts(settings: dict | None) -> int:
    """tax.login_hourly_max，默认 4；整数 1–5，越界 ConfigError。"""
    from .config import ConfigError
    raw = (settings or {}).get("tax", {}).get("login_hourly_max", 4)
    if not isinstance(raw, int) or isinstance(raw, bool) or not (1 <= raw <= 5):
        raise ConfigError(f"tax.login_hourly_max 须整数 1–5"
                          f"（风控绝对上限 5，留 1 次给财务手动登录），当前 {raw!r}")
    return raw


def _aware(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(_TZ)
    if now.tzinfo is None:
        raise ValueError("R-022: now 必须带时区（naive datetime 不接受）")
    return now.astimezone(_TZ)


def _parse(ts) -> datetime | None:
    try:
        d = datetime.fromisoformat(str(ts))
    except Exception:  # noqa: BLE001
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=_TZ)
    return d


def person_id_of(settings: dict | None, entity: dict | None) -> str:
    """计数维度：person_id；配置缺 person 时退 entity_id（同一键一致即可）。"""
    from . import config as C
    ent = entity or {}
    p = C._person_of(settings or {}, ent)
    return str((p or {}).get("person_id") or ent.get("person_id")
               or ent.get("entity_id") or "")


def login_cap_state(settings: dict, person_id: str,
                    now: datetime | None = None) -> dict:
    """{"used","max","capped","resume_at"}——used=60 分钟内 login_attempt+switch 条数；
    resume_at=最早一条 +60 分钟（ISO，无记录 None）。只读，不写事件。"""
    from . import session_events as SE
    n = _aware(now)
    mx = max_attempts(settings)
    used, earliest = 0, None
    for e in SE.read_all(settings):
        if e.get("kind") not in _COUNT_KINDS:
            continue
        if str(e.get("person_id") or "") != str(person_id):
            continue
        ts = _parse(e.get("ts"))
        if ts is None or ts > n or ts <= n - _WINDOW:
            continue
        used += 1
        if earliest is None or ts < earliest:
            earliest = ts
    return {"used": used, "max": mx, "capped": used >= mx,
            "resume_at": (earliest + _WINDOW).isoformat() if earliest else None}


def record_attempt(settings: dict, entity: dict | None,
                   kind: str = "login_attempt", reason: str = "") -> None:
    """写一条额度计数事件（entity_id、person_id；留痕失败只 warning）。"""
    from . import session_events as SE
    if kind not in _COUNT_KINDS:
        raise ValueError(f"login_cap: 计数 kind 只能是 {_COUNT_KINDS}，收到 {kind!r}")
    ent = entity or {}
    SE.append(settings, kind,
              entity_id=str(ent.get("entity_id") or ""),
              person_id=person_id_of(settings, ent), reason=reason)
