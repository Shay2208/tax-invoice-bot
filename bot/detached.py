# -*- coding: utf-8 -*-
"""W-CAP13-A：系统级脱离启动/进程查活/杀树，可复用（AGENTS.md 纪律 9）。

- start_detached：CreateProcessW + CREATE_NO_WINDOW|CREATE_NEW_PROCESS_GROUP|
  CREATE_BREAKAWAY_FROM_JOB（复审二轮必修 1：DETACHED_PROCESS 下子进程 stdout
  无效，print 静默丢弃、日志 0 字节——实验 10 次全空，CREATE_NO_WINDOW 6 次全有字）。
  BREAKAWAY 使 listener 自身退出/被 Job 回收时不带走登录子进程；注意 taskkill /T
  按父子树杀仍会连带（实验坐实），进行中的登录靠自身 timeout 收尾。
  命令尾加 `< NUL`：隐藏控制台下任何 input() 立即 EOF，不会卡到超时。
  返回 (pid, created_at)——created_at 来自进程句柄的 GetProcessTimes（关句柄前取），
  供 AutoRelogin.poll 核对 PID 是否被复用（复审二轮必修 3）。
- pid_alive：ctypes OpenProcess + WaitForSingleObject 0ms（纯标准库；
  Windows 上 os.kill(pid,0) 是发 Ctrl+C 不是探测，禁用）。
- kill_tree：taskkill /T /F。
单测全 stub/只断言拼出的命令行与文件，不起真进程；conftest 有 autouse 守护。
"""
import json
import logging
import subprocess
from pathlib import Path

log = logging.getLogger(__name__)

# kernel32 with use_last_error（复审二轮小项：windll 不保留 last error）
_k32 = None


def _kernel32():
    global _k32
    if _k32 is None:
        import ctypes
        _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    return _k32


def start_detached(cmd: str, cwd: str, log_path: str, pid_path: str) -> tuple[int, float]:
    """脱离启动 cmd（先 cd 到 cwd），stdout/stderr 追加落 log_path，pid 写 pid_path。
    返回 (pid, created_at_epoch_sec)。"""
    Path(log_path).parent.mkdir(parents=True, exist_ok=True)   # 必修 1③：>> 打不开就当场死
    full = f'cmd /c "cd /d "{cwd}" && {cmd} >> "{log_path}" 2>&1 < NUL"'
    import struct
    k32 = _kernel32()
    # CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP | CREATE_BREAKAWAY_FROM_JOB
    creation_flags = 0x08000000 | 0x00000200 | 0x01000000
    si_buf = __import__("ctypes").create_string_buffer(104)   # STARTUPINFOA
    struct.pack_into("<I", si_buf, 0, 104)                    # cb = sizeof(STARTUPINFOA)
    pi = __import__("ctypes").create_string_buffer(24)        # PROCESS_INFORMATION
    ok = k32.CreateProcessW(None, full, None, None, False,
                            creation_flags, None, cwd, si_buf, pi)
    if not ok:
        import ctypes
        raise OSError(f"CreateProcessW 失败 error={ctypes.get_last_error()}: {full[:120]}")
    h_process = struct.unpack_from("<Q", pi, 0)[0]
    h_thread = struct.unpack_from("<Q", pi, 8)[0]
    pid = struct.unpack_from("<I", pi, 16)[0]
    created_at = _created_at_from_handle(k32, h_process)      # 关句柄前取创建时间
    if h_process:
        k32.CloseHandle(h_process)
    if h_thread:
        k32.CloseHandle(h_thread)
    Path(pid_path).parent.mkdir(parents=True, exist_ok=True)
    Path(pid_path).write_text(json.dumps({"pid": pid, "cmd": cmd, "log": log_path,
                                          "created_at": created_at}),
                              encoding="utf-8")
    log.info("detached pid=%s created_at=%.3f cmd=%s", pid, created_at, cmd[:120])
    return pid, created_at


def _created_at_from_handle(k32, h_process) -> float:
    """进程创建时间（epoch 秒）；取不到返回 0.0（调用方按「核对失败」处理）。"""
    import ctypes
    class FT(ctypes.Structure):
        _fields_ = [("lo", ctypes.c_uint32), ("hi", ctypes.c_uint32)]
    ct, et, kt, ut = FT(), FT(), FT(), FT()
    if not h_process or not k32.GetProcessTimes(h_process, ctypes.byref(ct),
                                                ctypes.byref(et), ctypes.byref(kt),
                                                ctypes.byref(ut)):
        return 0.0
    return ((ct.hi << 32) | ct.lo) / 10_000_000 - 11644473600


def process_created_at(pid: int) -> float | None:
    """按 pid 查进程创建时间（epoch 秒）；进程不存在/无权 → None。"""
    import ctypes
    k32 = _kernel32()
    h = k32.OpenProcess(0x0400, False, int(pid))   # PROCESS_QUERY_INFORMATION
    if not h:
        return None
    try:
        return _created_at_from_handle(k32, h) or None
    finally:
        k32.CloseHandle(h)


def pid_alive(pid: int) -> bool:
    """进程是否还活着（OpenProcess + WaitForSingleObject 0ms）。"""
    import ctypes
    SYNCHRONIZE = 0x00100000
    k32 = _kernel32()
    h = k32.OpenProcess(SYNCHRONIZE, False, int(pid))
    if not h:
        return False
    try:
        WAIT_OBJECT_0 = 0
        return k32.WaitForSingleObject(h, 0) != WAIT_OBJECT_0
    finally:
        k32.CloseHandle(h)


def kill_tree(pid: int) -> bool:
    """taskkill /PID n /T /F。返回是否成功。"""
    try:
        r = subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           capture_output=True, text=True, timeout=30)
        ok = r.returncode == 0
        log.info("kill_tree pid=%s ok=%s", pid, ok)
        return ok
    except Exception as e:  # noqa: BLE001
        log.warning("kill_tree pid=%s 异常: %s", pid, type(e).__name__)
        return False
