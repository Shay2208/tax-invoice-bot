# -*- coding: utf-8 -*-
"""W-CAP22 §2.5 会话锁（纯文件替身，不碰 9222）：O_EXCL 原子创建 / 互斥拒绝 /
陈旧锁自动接管 / contextmanager 异常路径释放 / 只读 holder_of。"""
from __future__ import annotations

import pytest

from bot import session_lock as SL
from bot.config import DEFAULTS


def settings(tmp_path):
    s = dict(DEFAULTS)
    s["paths"] = dict(DEFAULTS["paths"])
    s["paths"]["data_dir"] = str(tmp_path / "data")
    return s


def test_1_acquire_release_roundtrip(tmp_path):
    s = settings(tmp_path)
    lock = SL.acquire(s, holder="worker", request_id="INV-1")
    assert lock.path.exists()
    info = SL.holder_of(s)
    assert info["holder"] == "worker" and info["request_id"] == "INV-1"
    assert info["pid"] > 0
    lock.release()
    assert SL.holder_of(s) == {}


def test_2_second_acquire_rejected_with_message(tmp_path):
    s = settings(tmp_path)
    with SL.session_lock(s, holder="worker", request_id="INV-1"):
        with pytest.raises(SL.SessionLocked) as ei:
            SL.acquire(s, holder="cli", request_id="INV-2")
        assert "机器人正在处理" in str(ei.value) and "INV-1" in str(ei.value)
    # 持有者退出后锁已释放，可再拿
    lock2 = SL.acquire(s, holder="cli", request_id="INV-2")
    lock2.release()


def test_3_stale_lock_taken_over(tmp_path, monkeypatch):
    s = settings(tmp_path)
    monkeypatch.setattr(SL, "_pid_alive_with_created", lambda pid, created: False)
    lock = SL.acquire(s, holder="dead-worker", request_id="INV-9")
    import json
    info = json.loads(lock.path.read_text(encoding="utf-8"))
    info["pid"] = 999999999
    info["created_at"] = 12345.0
    lock.path.write_text(json.dumps(info), encoding="utf-8")
    lock2 = SL.acquire(s, holder="worker", request_id="INV-10")   # 不抛 = 接管成功
    assert SL.holder_of(s)["holder"] == "worker"
    lock2.release()


def test_4_pid_reuse_treated_as_stale(tmp_path, monkeypatch):
    import os
    s = settings(tmp_path)
    # pid 存在（就是自己）但记录的创建时间 ≠ 实际创建时间 = pid 被复用 → 视为陈旧
    monkeypatch.setattr(SL, "_pid_alive_with_created",
                        lambda pid, created: pid == os.getpid() and created == 12345.0)
    lock = SL.acquire(s, holder="old", request_id="INV-1")
    import json
    info = json.loads(lock.path.read_text(encoding="utf-8"))
    info["pid"] = os.getpid()
    info["created_at"] = 1.0          # 哨兵：与真实创建时间不符 → 判 pid 复用
    lock.path.write_text(json.dumps(info), encoding="utf-8")
    lock2 = SL.acquire(s, holder="new", request_id="INV-2")
    lock2.release()


def test_5_contextmanager_releases_on_exception(tmp_path):
    s = settings(tmp_path)
    with pytest.raises(RuntimeError):
        with SL.session_lock(s, holder="worker", request_id="INV-1"):
            raise RuntimeError("填票炸了")
    assert SL.holder_of(s) == {}
