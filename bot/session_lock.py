# -*- coding: utf-8 -*-
"""W-CAP22 §2.5 会话锁：同一时刻只允许一个进程往机器人浏览器写。

文件 `data\\run\\session.lock`（JSON：pid + 进程创建时间 + 持有者 + 单号），
`O_EXCL` 原子创建；持有者进程已死（含 pid 被复用：创建时间对不上）视为陈旧锁，
自动接管（判活口径同 auto_relogin）。worker 整单持有；runner login / logout /
items scan / run 拿不到锁就拒绝并提示「机器人正在处理 <单号>」。
纯文件操作，替身可测（不碰浏览器、不碰 9222）。
"""
from __future__ import annotations

import json
import logging
import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

log = logging.getLogger(__name__)


class SessionLocked(Exception):
    """拿不到会话锁：有人正在用机器人浏览器。"""

    def __init__(self, holder: str, request_id: str, path: Path):
        self.holder, self.request_id, self.path = holder, request_id, path
        req = f"（单号 {request_id}）" if request_id else ""
        super().__init__(f"机器人正在处理另一任务{req}（持有者 {holder}），请稍后再试")


def lock_path(settings: dict) -> Path:
    # 经 C.data_dir 解析：同 session_events，直读 settings 相对值会绕过测试隔离。
    from . import config as C
    return C.data_dir(settings) / "run" / "session.lock"


def _pid_alive_with_created(pid: int, recorded_created: float) -> bool:
    """持有者还活着吗？pid 不在 → 死；pid 在但创建时间对不上（pid 被复用）→ 原进程已死。"""
    from .tax_session import _pid_alive
    if not _pid_alive(pid):
        return False
    if not recorded_created:
        return True
    try:
        import psutil
        cur = psutil.Process(pid).create_time()
        return abs(cur - float(recorded_created)) <= 1
    except Exception:  # noqa: BLE001  psutil 缺席/进程刚好退出 → 按记录判活兜底
        return True


def _created_at(pid: int) -> float:
    try:
        import psutil
        return float(psutil.Process(pid).create_time())
    except Exception:  # noqa: BLE001
        return 0.0


def acquire(settings: dict, holder: str, request_id: str = "") -> "SessionLock":
    """拿锁；拿不到抛 SessionLocked。陈旧锁（持有者进程已死）自动接管。"""
    p = lock_path(settings)
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = {"pid": os.getpid(), "created_at": _created_at(os.getpid()),
               "holder": holder, "request_id": request_id,
               "acquired_at": time.time()}
    last: tuple[str, str] = ("", "")
    for _ in range(3):
        try:
            fd = os.open(str(p), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            info: dict = {}
            try:
                info = json.loads(p.read_text(encoding="utf-8") or "{}")
            except Exception:  # noqa: BLE001  半截文件按陈旧处理
                info = {}
            pid = info.get("pid")
            if isinstance(pid, int) and _pid_alive_with_created(
                    pid, float(info.get("created_at") or 0.0)):
                raise SessionLocked(str(info.get("holder") or "?"),
                                    str(info.get("request_id") or ""), p) from None
            last = (str(info.get("holder") or "?"), str(info.get("request_id") or ""))
            log.warning("会话锁陈旧（持有者 pid=%s 已退出），接管: %s", pid, p)
            try:
                p.unlink(missing_ok=True)      # 接管必须先删陈旧文件，否则重试仍 O_EXCL 失败
            except Exception as e:  # noqa: BLE001
                log.warning("删除陈旧会话锁失败 %s: %s", p, e)
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        return SessionLock(p, payload)
    raise SessionLocked(last[0] or "?", last[1], p)


class SessionLock:
    def __init__(self, path: Path, info: dict):
        self.path, self.info = path, info

    def release(self) -> None:
        try:
            cur = json.loads(self.path.read_text(encoding="utf-8") or "{}")
        except FileNotFoundError:
            return
        except Exception:  # noqa: BLE001
            cur = {}
        # 只释放自己持有的锁（被接管后不误删别人的）
        if cur.get("pid") == self.info.get("pid"):
            try:
                self.path.unlink(missing_ok=True)
            except Exception as e:  # noqa: BLE001
                log.warning("释放会话锁失败 %s: %s", self.path, e)

    def __enter__(self) -> "SessionLock":
        return self

    def __exit__(self, *exc) -> None:
        self.release()


@contextmanager
def session_lock(settings: dict, holder: str, request_id: str = "") -> Iterator[SessionLock]:
    """with session_lock(...): 拿不到锁抛 SessionLocked，退出自动释放。"""
    lock = acquire(settings, holder, request_id)
    try:
        yield lock
    finally:
        lock.release()


def holder_of(settings: dict) -> dict:
    """只读：当前锁内容（无人持锁返回 {}）。"""
    try:
        return json.loads(lock_path(settings).read_text(encoding="utf-8") or "{}")
    except Exception:  # noqa: BLE001
        return {}
