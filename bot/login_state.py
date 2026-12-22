"""W-KEEP1：税局登录状态时间戳（保活探测可观测性用）。

只记时间戳，不改任何状态机/transition；文件 data/login_state.json：
{entity_id: {"login_at": iso, "last_activity_at": iso}}。读写失败一律静默降级
（探测 INFO 里显示「未知」），绝不影响主流程。
W-KEEP2：写入原子化（临时文件 + os.replace）+ 模块级锁包住 read-modify-write
（探测线程读、worker 线程写）。
"""
from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import config as C

log = logging.getLogger(__name__)
TZ8 = timezone(timedelta(hours=8))
_LOCK = threading.Lock()


def path(settings: dict) -> Path:
    return Path(C.data_dir(settings)) / "login_state.json"


def _load(settings: dict) -> dict:
    p = path(settings)
    try:
        if p.exists():
            return json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        log.warning("login_state 读取失败: %s", e)
    return {}


def record(settings: dict, entity_id: str, key: str) -> None:
    """记录一个时间戳（login_at / last_activity_at）。原子写（tmp + os.replace）+
    模块锁；失败只告警。"""
    try:
        with _LOCK:
            p = path(settings)
            cur = _load(settings)
            ent = cur.get(entity_id) or {}
            ent[key] = datetime.now(TZ8).isoformat()
            cur[entity_id] = ent
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps(cur, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, p)
    except Exception as e:  # noqa: BLE001
        # 失败也清理残留临时文件，不留垃圾
        try:
            path(settings).with_suffix(".tmp").unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            pass
        log.warning("login_state 写入失败（%s/%s）: %s", entity_id, key, e)


def minutes_since(settings: dict, entity_id: str, key: str) -> int | None:
    """距 key 时间戳的分钟数；缺文件/缺键/解析失败 → None（显示「未知」）。"""
    ent = _load(settings).get(entity_id) or {}
    raw = ent.get(key)
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=TZ8)
        return max(0, int((datetime.now(TZ8) - dt).total_seconds() // 60))
    except Exception:  # noqa: BLE001
        return None
