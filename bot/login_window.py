# -*- coding: utf-8 -*-
"""R-021 登录时间窗（唯一判定来源）。

规则（用户 2026-12-09 拍板）：上班时间以外机器人不碰税局。窗口
``tax.login_window: {enabled, start, end, weekdays_only}``，缺省即开启
（周一至周五 09:15:00–18:15:00，Asia/Shanghai；法定节假日暂不处理）。

- ``in_login_window``：窗内 True；enabled=false 恒 True。
- ``next_window_start``：下一窗口开始时刻（跨周末顺延到周一 09:15）。
- ``window_state``：一次算齐，调用方不自己拼。

时区固定 Asia/Shanghai；``now`` 一律要求带时区，naive 值 ValueError。
测试注入 ``now``，不 patch 时钟。
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, date, timezone

try:
    from zoneinfo import ZoneInfo
    _TZ = ZoneInfo("Asia/Shanghai")
except Exception:  # noqa: BLE001  Windows 无 tzdata 包：中国无夏令时，固定 +8 等价
    _TZ = timezone(timedelta(hours=8), "Asia/Shanghai")
_HM_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_DEFAULT = {"enabled": True, "start": "09:15", "end": "18:15",
            "weekdays_only": True}


def _cfg(settings: dict | None) -> dict:
    """合并缺省（键缺失 = 开启默认）；值不合法抛 ConfigError 语义的 ValueError。"""
    from .config import ConfigError
    raw = dict(_DEFAULT)
    raw.update((settings or {}).get("tax", {}).get("login_window") or {})
    for k in ("enabled", "weekdays_only"):
        if not isinstance(raw[k], bool):
            raise ConfigError(f"tax.login_window.{k} 必须 bool，当前 {raw[k]!r}")
    for k in ("start", "end"):
        if not isinstance(raw[k], str) or not _HM_RE.match(raw[k]):
            raise ConfigError(f"tax.login_window.{k} 须 HH:MM，当前 {raw[k]!r}")
    if raw["end"] <= raw["start"]:
        raise ConfigError(f"tax.login_window.end 必须晚于 start，当前 "
                          f"{raw['start']}–{raw['end']}")
    return raw


def _aware(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(_TZ)
    if now.tzinfo is None:
        raise ValueError("R-021: now 必须带时区（naive datetime 不接受）")
    return now.astimezone(_TZ)


def _hm(s: str) -> tuple[int, int]:
    h, m = s.split(":")
    return int(h), int(m)


def _start_of(d: date, cfg: dict) -> datetime:
    h, m = _hm(cfg["start"])
    return datetime(d.year, d.month, d.day, h, m, tzinfo=_TZ)


def _end_of(d: date, cfg: dict) -> datetime:
    h, m = _hm(cfg["end"])
    return datetime(d.year, d.month, d.day, h, m, tzinfo=_TZ)


def _is_workday(d: date, cfg: dict) -> bool:
    return (not cfg["weekdays_only"]) or d.weekday() <= 4


def in_login_window(now: datetime | None = None,
                    settings: dict | None = None) -> bool:
    """窗内 True；enabled=false 恒 True；周末一律窗外。"""
    cfg = _cfg(settings)
    if not cfg["enabled"]:
        return True
    n = _aware(now)
    d = n.date()
    if not _is_workday(d, cfg):
        return False
    return _start_of(d, cfg) <= n < _end_of(d, cfg)


def next_window_start(now: datetime | None = None,
                      settings: dict | None = None) -> datetime:
    """下一窗口开始时刻（带时区）：今天未到点且是工作日 → 今天；否则顺延到
    下一工作日的 start。enabled=false 时返回 now（永不等窗口）。"""
    cfg = _cfg(settings)
    n = _aware(now)
    if not cfg["enabled"]:
        return n
    d = n.date()
    if _is_workday(d, cfg) and n < _start_of(d, cfg):
        return _start_of(d, cfg)
    d += timedelta(days=1)
    while not _is_workday(d, cfg):
        d += timedelta(days=1)
    return _start_of(d, cfg)


def window_state(now: datetime | None = None,
                 settings: dict | None = None) -> dict:
    """一次算齐：{"in_window", "next_start", "start", "end"}。"""
    cfg = _cfg(settings)
    n = _aware(now)
    return {"in_window": in_login_window(n, settings),
            "next_start": next_window_start(n, settings),
            "start": cfg["start"], "end": cfg["end"]}
