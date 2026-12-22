# -*- coding: utf-8 -*-
"""W-CAP13-A：自动重登——掉线后经脱离子进程跑 `runner.py login --code-source feishu`。

状态在内存，纯逻辑好替身（listener 接线四处见 bot/listener.py）：
  should_start(eid, now) -> (bool, reason)
  start(eid)             -> int pid（None=没启动）
  poll(eid, now)         -> "running" | "ok" | "failed:<原因>"（超时=failed:超时被终止）
启动条件（全满足）：开关开、无进行中、距上次 ≥min_gap（不论成败）、1 小时内次数
<max_per_hour（顶号互踢闸，Chief 12-06 定）、_should_skip_probe 为假、code_chat_id 已配。
结束判定：超 timeout_sec kill_tree；pid 没了读 result.json（runner --result-json）；
无文件记「进程异常退出」。成功清 notified；失败/超时记 notified 沿用 60 分钟去重。
"""
import json
import logging
import time
from pathlib import Path

from . import config as C
from . import detached
log = logging.getLogger(__name__)

RUNNING = "running"


class AutoRelogin:
    def __init__(self, settings: dict, *,
                 start_detached_fn=None, pid_alive_fn=None, kill_tree_fn=None,
                 created_at_fn=None):
        self.s = settings
        self._start_detached = start_detached_fn or detached.start_detached
        self._pid_alive = pid_alive_fn or detached.pid_alive
        self._kill_tree = kill_tree_fn or detached.kill_tree
        self._created_at = created_at_fn or detached.process_created_at
        # eid → {"pid", "started_at", "log"}：进行中
        self.running: dict[str, dict] = {}
        # eid → 上次重登结束时间戳（time.time()；防抖与小时限额共用）
        self.last_done: dict[str, float] = {}
        self.done_count_hour: dict[str, list] = {}   # eid → [结束时间戳…]（近 1 小时）

    # ---------- 启动条件 ----------
    def decide(self, eid: str, now: float, *, skip_probe: bool = False) -> tuple[bool, str, str]:
        """W-CAP18：返回（是否启动, 原因, 原因码）。listener 按码分类：
        瞬态静默（running/debounce/busy）不通知；需告知（hour_gate/no_code_chat/
        off/start_failed）发群。should_start 保持原签名（兼容旧调用）。"""
        tax = self.s.get("tax", {})
        if not bool(tax.get("auto_relogin", False)):
            return False, "switch off", "off"
        if eid in self.running:
            return False, "already running", "running"
        gap = float(tax.get("auto_relogin_min_gap_sec", 600))
        last = self.last_done.get(eid)
        if last is not None and (now - last) < gap:
            return False, f"距上次自动重登不足 {gap / 60:.0f} 分钟，到点会自动重试", "debounce"
        maxn = int(tax.get("auto_relogin_max_per_hour", 2))
        recent = [t for t in self.done_count_hour.get(eid, []) if now - t < 3600]
        self.done_count_hour[eid] = recent
        if len(recent) >= maxn:
            return False, (f"1 小时内已自动重登 {len(recent)} 次，可能有人在其他设备"
                           f"登录同一账号，已停止自动重登"), "hour_gate"
        if skip_probe:
            return False, "开票/复核进行中", "busy"
        try:
            ent = C.get_entity(self.s, eid)
        except Exception:  # noqa: BLE001   主体未知走全局回落（validate 会拦悬空）
            ent = None
        # W-CAP20 步骤 2 必补：按主体（自然人）取码群判断，未配回落 login.code_chat_id
        if not C.code_chat_id(self.s, ent).strip():
            return False, "未配 code_chat_id，无法自动取短信码", "no_code_chat"
        return True, "", "ok"

    def should_start(self, eid: str, now: float, *, skip_probe: bool = False) -> tuple[bool, str]:
        allow, why, _code = self.decide(eid, now, skip_probe=skip_probe)
        return allow, why

    # ---------- 启动 ----------
    def start(self, eid: str, now: float | None = None,
              skip_probe: bool = False) -> int | None:
        now = time.time() if now is None else now
        allow, why = self.should_start(eid, now, skip_probe=skip_probe)
        if not allow:
            log.info("auto relogin 不启动 eid=%s: %s", eid, why)
            return None
        venv_py = Path(C.ROOT) / ".venv" / "Scripts" / "python.exe"
        result_path = C.data_dir(self.s) / "run" / f"auto-relogin-{eid}.json"
        result_path.parent.mkdir(parents=True, exist_ok=True)
        # 复审 C：旧 result.json 在启动前清（启动后删有竞态——子进程可能已写出新文件）
        result_path.unlink(missing_ok=True)
        cmd = (f'"{venv_py}" runner.py login {eid} --code-source feishu '
               f'--result-json "{result_path}"')
        ts = time.strftime("%Y%m%d-%H%M%S")
        log_dir = Path(C.logs_dir(self.s)) / "auto-relogin"
        log_dir.mkdir(parents=True, exist_ok=True)   # 必修 1③：目录没建 >> 当场死
        log_path = log_dir / f"{ts}-{eid}.log"
        pid_path = C.data_dir(self.s) / "run" / f"auto-relogin-{eid}.pid"
        try:
            pid, created_at = self._start_detached(cmd, str(C.ROOT), str(log_path),
                                                   str(pid_path))
        except Exception as e:  # noqa: BLE001
            log.warning("auto relogin 启动失败 eid=%s: %s", eid, type(e).__name__)
            return None
        self.running[eid] = {"pid": pid, "created_at": created_at,
                             "started_at": now, "log": str(log_path),
                             "result": str(result_path)}
        # 必修 1④：1s 自检——起不来立刻按失败返回（走 blocked 通知），
        # 不拖到守护线程的「进程异常退出」
        time.sleep(1)
        if not self._pid_alive(pid):
            self.running.pop(eid, None)
            log.warning("auto relogin 启动失败 eid=%s（pid %s 1s 内退出）", eid, pid)
            return None
        log.info("auto relogin start eid=%s pid=%s log=%s", eid, pid, log_path)
        return pid

    # ---------- 轮询 ----------
    def poll(self, eid: str, now: float | None = None) -> str:
        now = time.time() if now is None else now
        st = self.running.get(eid)
        if st is None:
            return "idle"
        tax = self.s.get("tax", {})
        timeout = float(tax.get("auto_relogin_timeout_sec", 360))
        # 复审 C：先查 result.json（存在即按文件判，防 PID 复用误杀）……
        rf = Path(st["result"])
        bad_result = False
        if rf.exists():
            try:
                res = json.loads(rf.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                # 三轮必修 B：坏文件不再直接 running（会永久卡闸门）——记标记继续
                # 走存活/超时判断；进程退出时原因注明无法解析
                bad_result = True
            else:
                # 架构师非阻塞小项：合法 JSON 但不是对象（如 null）也按坏文件走
                if isinstance(res, dict) and res.get("ok"):
                    self._finish(eid, ok=True, reason="", now=now)
                    return "ok"
                if isinstance(res, dict):
                    reason = str(res.get("reason") or "unknown")
                    self._finish(eid, ok=False, reason=reason, now=now)
                    return f"failed:{reason}"
                bad_result = True
        alive = self._pid_alive(st["pid"])
        # 必修 3：PID 复用核对——现在占着该 pid 的进程创建时间与本次启动记录差 >1s
        # → 原进程已退出、pid 被复用（不看「早于 started_at」，那对启动前已存在的
        # 复用者不成立——实测坐实方向反了）
        if alive:
            cur = self._created_at(st["pid"])
            recorded = float(st.get("created_at") or 0.0)
            if cur is None:
                alive = False            # 查无此进程 → 已退出
            elif recorded > 0 and abs(cur - recorded) > 1:
                alive = False            # pid 被复用 → 原进程已退出
        if alive and (now - st["started_at"]) >= timeout:
            self._kill_tree(st["pid"])
            self._finish(eid, ok=False, reason="超时被终止", now=now)
            return "failed:超时被终止"     # 复审 F：通知文案不写成「失败（timeout）」
        if alive:
            return RUNNING
        reason = "进程异常退出（result.json 无法解析）" if bad_result else "进程异常退出"
        self._finish(eid, ok=False, reason=reason, now=now)
        return f"failed:{reason}（日志见 {st['log']}）"

    def _finish(self, eid: str, *, ok: bool, reason: str, now: float) -> None:
        st = self.running.pop(eid, None) or {}
        self.last_done[eid] = now
        self.done_count_hour.setdefault(eid, []).append(now)
        if reason:
            self._last_fail_reason = {**(getattr(self, "_last_fail_reason", {}) or {}),
                                      eid: reason}
        if ok:
            log.info("auto relogin ok eid=%s（%.0fs）", eid, now - st.get("started_at", now))
        else:
            log.warning("auto relogin failed eid=%s: %s", eid, reason)

    def reason_of(self, eid: str) -> str:
        """最近一次失败的收尾行（通知带原因用）。"""
        return (getattr(self, "_last_fail_reason", {}) or {}).get(eid, "")
