# -*- coding: utf-8 -*-
"""W-CAP13-A：自动重登接进保活。纯替身——fake start_detached/pid_alive/kill_tree、
假钟、result 文件，不碰真浏览器、不起真子进程（WMI 调用点全 stub）。"""
import json
import time
from pathlib import Path

import pytest

from bot import listener as LN
from bot.auto_relogin import AutoRelogin
from bot import config as C

ENTITY = {"entity_id": "x1", "name": "示例物流有限公司", "tax_id": "91440400MADEMO0001",
          "username": "u", "password_key": "k", "is_default": True,
          "finance_open_ids": ["ou_fin"], "items": [], "freight_items": []}


def _settings(tmp_path, **tax):
    s = C._deep_merge(C.DEFAULTS, {
        "entities": [ENTITY],
        "feishu": {"allowed_users": ["ou_fin"], "approvers": [],
                   "allowed_chats": ["oc_main"]},   # 14:04 口径：通知只发业务群
        "bitable": {"enabled": False},
        "login": {"code_chat_id": "oc_test"},
        "tax": dict({"keepalive_sec": 1, "auto_relogin": True,
                     "auto_relogin_min_gap_sec": 600,
                     "auto_relogin_max_per_hour": 2,
                     "auto_relogin_timeout_sec": 360}, **tax)})
    s["paths"]["data_dir"] = str(tmp_path / "data")
    s["paths"]["logs_dir"] = str(tmp_path / "logs")
    return s


class _Fakes:
    def __init__(self, alive=True, result=None):
        self.started = []          # (cmd, cwd, log, pid_path)
        self.killed = []
        self.alive = alive         # pid_alive 返回值
        self.next_pid = 1000
        self.result = result       # dict 或 None（进程结束读文件用）

    def start_detached(self, cmd, cwd, log_path, pid_path):
        self.started.append((cmd, cwd, log_path, pid_path))
        self.next_pid += 1
        self.created_at_value = T0 + 0.5
        return self.next_pid, self.created_at_value  # (pid, created_at)——与 detached 新签名一致

    def process_created_at(self, pid):
        return getattr(self, "created_at_value", None)

    def pid_alive(self, pid):
        return self.alive

    def kill_tree(self, pid):
        self.killed.append(pid)
        self.alive = False
        return True


@pytest.fixture(autouse=True)
def _no_sleep_in_start(monkeypatch):
    """start() 的 1s 自检不吃真等待。"""
    import bot.auto_relogin as AR
    monkeypatch.setattr(AR.time, "sleep", lambda s: None)


def _arl(tmp_path, fakes, **tax):
    return AutoRelogin(_settings(tmp_path, **tax),
                       start_detached_fn=fakes.start_detached,
                       pid_alive_fn=fakes.pid_alive, kill_tree_fn=fakes.kill_tree,
                       created_at_fn=fakes.process_created_at)


T0 = 100000.0


class _FakeFeishu:
    def __init__(self):
        self.sent: list = []
        self.bitable = {}

    def send_text(self, rid, text, receive_id_type="chat_id"):
        self.sent.append((receive_id_type, rid, text))

    def send_image(self, *a, **k): return None

    def send_file(self, *a, **k): return None

    def reply_text(self, *a, **k): return None

    def bitable_upsert(self, *a, **k): return None


def _bot(tmp_path, taxkw=None):
    """建 listener bot 并把 relogin 换成替身注入（复审二轮必修 5：绝不起真子进程）。"""
    from bot import listener as LN
    s = _settings(tmp_path, **(taxkw or {}))
    bot = LN.InvoiceBot(s, ledger=None, client=_FakeFeishu(), dry_run=True)
    f = _Fakes(alive=True)
    bot.relogin = AutoRelogin(s, start_detached_fn=f.start_detached,
                              pid_alive_fn=f.pid_alive, kill_tree_fn=f.kill_tree,
                              created_at_fn=f.process_created_at)
    bot._relogin_fakes = f
    return bot


# ---- 1. 掉线 → 启动恰 1 次，命令行对 → ok 通知 ---------------------------------

def test_1_offline_start_once_then_ok(tmp_path):
    f = _Fakes(alive=True, result={"ok": True, "reason": "", "steps": ["captcha …", "sms …"]})
    rl = _arl(tmp_path, f)
    allow, _ = rl.should_start("x1", T0)
    assert allow
    pid = rl.start("x1", T0)
    assert pid == 1001 and len(f.started) == 1
    cmd, cwd, logp, pidp = f.started[0]
    assert f"login x1 --code-source feishu" in cmd and "--result-json" in cmd
    assert logp.endswith("-x1.log") and "auto-relogin" in logp and cwd.endswith("invoice-bot")
    assert rl.poll("x1", T0 + 1) == "running"       # 进程活着 → running
    f.alive = False                                  # 子进程结束并写出 result.json
    Path(rl.running["x1"]["result"]).write_text(
        json.dumps({"ok": True, "reason": "", "steps": []}), encoding="utf-8")
    assert rl.poll("x1", T0 + 5) == "ok"
    assert rl.running == {} and rl.reason_of("x1") == ""


def test_1b_listener_probe_triggers_and_skips_probe(tmp_path):
    """listener 接线（复审 E）→ W-CAP18 静默版：掉线 → start、零通知；
    settle 成功（无在途通知）→ 保持静默零通知并清 notified。"""
    bot = _bot(tmp_path)
    probes = {"n": 0}

    def fake_probe(eid):
        probes["n"] += 1
        return False
    bot._probe_once = fake_probe
    notified = bot._offline_notified
    bot._probe_and_notify("x1", notified, 1000.0)
    assert probes["n"] == 1
    assert len(bot.relogin.running) == 1
    assert len(bot.client.sent) == 0, "W-CAP18：静默重登，零通知"
    # 子进程结束并写 result → settle：复探在线 + 无在途通知 → 保持静默
    bot._probe_once = lambda eid: True
    st = bot.relogin.running["x1"]
    Path(st["result"]).write_text(json.dumps({"ok": True, "reason": "", "steps": []}), encoding="utf-8")
    bot.relogin._pid_alive = lambda pid: False
    bot._settle_relogin("x1", notified)
    assert len(bot.client.sent) == 0
    assert "x1" not in notified, "成功清 notified（下次掉线算新事件）"
    bot._settle_relogin("x1", notified)      # 已无进行中 → 不再发
    assert len(bot.client.sent) == 0


def test_1c_switch_off_plain_single(tmp_path):
    """复审 E：开关关 → 只发 plain 1 条（旧文案）。"""
    bot = _bot(tmp_path, {"auto_relogin": False})
    bot._probe_once = lambda eid: False
    bot._probe_and_notify("x1", bot._offline_notified, 1000.0)
    assert len(bot.client.sent) == 1 and "不会自动重登" in bot.client.sent[0][2]


def test_1d_relogin_loop_once_settles(monkeypatch, tmp_path):
    """复审 A：守护线程一圈——running 空 → 零 poll 空转；running 有 → ≤10s 内 settle。"""
    bot = _bot(tmp_path)
    polls = {"n": 0}
    bot.relogin.poll = lambda eid, now=None: polls.__setitem__("n", polls["n"] + 1) or "running"
    bot._relogin_loop_once()
    assert polls["n"] == 0, "running 为空线程空转，不调 poll"
    f = _Fakes(alive=True)
    bot.relogin = _arl(tmp_path, f)
    monkeypatch.setattr(LN.time, "sleep", lambda s: None)
    bot.relogin.start("x1", T0)
    polls["n"] = 0
    bot.relogin.poll = lambda eid, now=None: polls.__setitem__("n", polls["n"] + 1) or "running"
    bot._relogin_loop_once()
    assert polls["n"] == 1


def test_1e_gate_waits_settles_externally(tmp_path, monkeypatch):
    """复审 A 用例 1：闸门只等状态清空；settle 发恰 1 条通知后 _run_one 执行。"""
    bot = _bot(tmp_path)
    runs = []
    monkeypatch.setattr(bot, "_run_one", lambda rid: runs.append(rid))
    monkeypatch.setattr(LN.time, "sleep", lambda s: None)
    f = _Fakes(alive=True)
    bot.relogin = _arl(tmp_path, f)
    bot.relogin.start("x1", T0)
    # settle 由守护线程收口（复审 A：闸门不自己 poll）——用 sleep stub 模拟
    # 「等待期间 relogin_loop 完成收口」，时序确定不吃线程竞态
    settled = {"n": 0}

    def _sleep_and_settle(sec):
        if settled["n"] == 0:
            settled["n"] += 1
            bot._probe_once = lambda eid: True   # 复探在线（W-CAP18 必修②）
            st = bot.relogin.running["x1"]
            Path(st["result"]).write_text(
                json.dumps({"ok": True, "reason": "", "steps": []}), encoding="utf-8")
            bot.relogin._pid_alive = lambda pid: False
            bot._settle_relogin("x1", bot._offline_notified)
    monkeypatch.setattr(LN.time, "sleep", _sleep_and_settle)
    bot._wait_relogin_gate()
    assert bot._relogin_gate_polls >= 1 and runs == []
    bot._run_one("r1")          # 闸门放行后才跑单
    assert runs == ["r1"]
    assert len(bot.client.sent) == 0, "W-CAP18：静默重登全程零通知"


# ---- 2. 失败：通知带原因，60 分钟内不二次触发 -----------------------------------

def test_2_failure_notifies_reason_and_dedups(tmp_path):
    f = _Fakes(alive=True)
    rl = _arl(tmp_path, f)
    rl.start("x1", T0)
    # 子进程退出且写了 result.json（runner --result-json）
    f.alive = False
    Path(rl.running["x1"]["result"]).write_text(
        json.dumps({"ok": False, "reason": "需人脸扫码", "steps": []}), encoding="utf-8")
    out = rl.poll("x1", T0 + 10)
    assert out == "failed:需人脸扫码" and rl.reason_of("x1") == "需人脸扫码"
    # settle 路径：失败通知带原因（复审 A）
    bot = _bot(tmp_path)
    bot.relogin = rl
    bot._settle_relogin = bot._settle_relogin      # 方法存在性自检
    bot.notify_offline("x1", reason=rl.reason_of("x1"), offline_stage="failed")
    assert any("自动重登失败（需人脸扫码）" in t for _, _, t in bot.client.sent)


# ---- 3. 防抖 -------------------------------------------------------------------

def test_3_debounce(tmp_path):
    f = _Fakes()
    rl = _arl(tmp_path, f)
    rl.last_done["x1"] = T0 - 300                      # 5 分钟前刚重登过
    allow, why = rl.should_start("x1", T0)
    assert not allow and "不足 10 分钟" in why and f.started == []
    allow, _ = rl.should_start("x1", T0 - 300 + 601)   # 过了 10 分钟
    assert allow


def test_3b_blocked_then_retries_next_round(tmp_path):
    """复审二轮必修 4 → W-CAP18 静默版：防抖不挡下一圈——>600s 后启动恰 1 次、
    全程零通知（防抖与 started 都不再发）。"""
    bot = _bot(tmp_path)
    bot._probe_once = lambda eid: False
    f = bot._relogin_fakes
    f.alive = True
    notified = bot._offline_notified
    bot._probe_and_notify("x1", notified, 1000.0)      # 首次：静默启动
    # 模拟一次成功完成（防抖基点）——复探在线（W-CAP18 必修②），之后探测恢复掉线
    probe_states = iter([True, False, False])
    bot._probe_once = lambda eid: next(probe_states, False)
    st = bot.relogin.running["x1"]
    Path(st["result"]).write_text(json.dumps({"ok": True, "reason": "", "steps": []}), encoding="utf-8")
    bot.relogin._pid_alive = lambda pid: False
    bot._settle_relogin("x1", notified)
    # 3 分钟后被顶号再掉线（撞防抖）→ 零通知
    bot._probe_and_notify("x1", notified, 1100.0)
    assert len(bot.client.sent) == 0, bot.client.sent
    # 防抖基点对齐测试时钟
    bot.relogin.last_done["x1"] = 1000.0
    # 还原 settle 时覆盖的 1s 自检（下次启动要能过）
    bot.relogin._pid_alive = bot._relogin_fakes.pid_alive
    f.alive = True
    # 11 分钟后掉线仍在 → 静默重试启动，仍零通知
    bot._probe_and_notify("x1", notified, 1000.0 + 660)
    assert len(bot.client.sent) == 0
    assert len(f.started) == 2


def test_3e_start_failure_blocked_then_silent_retry_then_started(tmp_path):
    """三轮必修 A → W-CAP18：start 失败（自检判死）→ fresh 恰 1 条 blocked 含
    「没能启动」（需告知）；下一圈静默重试 0 新通知；成功后仍 0 新通知。"""
    bot = _bot(tmp_path)
    bot._probe_once = lambda eid: False
    f = bot._relogin_fakes
    f.alive = False                      # 1s 自检判死 → start 返回 None
    notified = bot._offline_notified
    bot._probe_and_notify("x1", notified, 1000.0)      # fresh + 启动失败 → blocked 恰 1
    texts = [t for _, _, t in bot.client.sent]
    assert len(texts) == 1 and "没能启动" in texts[0]
    f.alive = False
    bot._probe_and_notify("x1", notified, 1300.0)      # not fresh → 静默重试，0 新通知
    assert len(bot.client.sent) == 1
    f.alive = True                       # 重试成功
    bot.relogin._pid_alive = bot._relogin_fakes.pid_alive   # 还原自检
    bot._probe_and_notify("x1", notified, 1000.0 + 660)
    assert len(bot.client.sent) == 1, "启动成功保持静默（W-CAP18）"


def test_3c_half_result_json_keeps_running(tmp_path):
    """小项：半截 result.json + 进程活着 → 仍 running（继续存活/超时判断）。"""
    f = _Fakes(alive=True)
    rl = _arl(tmp_path, f)
    rl.start("x1", T0)
    Path(rl.running["x1"]["result"]).write_text('{"ok": ', encoding="utf-8")
    assert rl.poll("x1", T0 + 5) == "running"


def test_3c2_bad_result_paths(tmp_path):
    """三轮必修 B：坏 result 三分支——活着→running；退出→failed…无法解析；
    超时→kill_tree 恰 1 次 + failed:超时被终止。"""
    f = _Fakes(alive=True)
    rl = _arl(tmp_path, f)
    rl.start("x1", T0)
    Path(rl.running["x1"]["result"]).write_text('not-json{', encoding="utf-8")
    assert rl.poll("x1", T0 + 10) == "running"
    assert f.killed == []
    f.alive = False
    out = rl.poll("x1", T0 + 20)
    assert out.startswith("failed:进程异常退出（result.json 无法解析）") and rl.running == {}
    # 坏文件 + 过超时 → kill 恰 1 次
    f2 = _Fakes(alive=True)
    rl2 = _arl(tmp_path, f2)
    rl2.start("x1", T0)
    Path(rl2.running["x1"]["result"]).write_text('bad', encoding="utf-8")
    out2 = rl2.poll("x1", T0 + 361)
    assert out2 == "failed:超时被终止" and f2.killed == [1001]


def test_3d_loop_once_clears_running_on_error(tmp_path, monkeypatch):
    """小项：settle 抛异常 → 记日志、强制清 running、补 failed 通知。"""
    bot = _bot(tmp_path)
    f = bot._relogin_fakes
    bot.relogin.start("x1", T0)
    monkeypatch.setattr(bot.relogin, "poll",
                        lambda eid, now=None: (_ for _ in ()).throw(RuntimeError("boom")))
    before = len(bot.client.sent)
    bot._relogin_loop_once()
    assert bot.relogin.running == {}
    texts = [t for _, _, t in bot.client.sent][before:]
    assert any("自动重登内部异常: RuntimeError" in t for t in texts)


# ---- 4. 开票进行中 → 零启动 -----------------------------------------------------

def test_4_skip_when_busy(tmp_path):
    f = _Fakes()
    rl = _arl(tmp_path, f)
    allow, why = rl.should_start("x1", T0, skip_probe=True)
    assert not allow and "开票" in why and f.started == []


# ---- 5. 开关关 → 零启动 ---------------------------------------------------------

def test_5_switch_off(tmp_path):
    f = _Fakes()
    rl = _arl(tmp_path, f, auto_relogin=False)
    allow, why = rl.should_start("x1", T0)
    assert not allow and why == "switch off" and f.started == []


# ---- 6. 超时 → kill_tree 恰 1 次 ------------------------------------------------

def test_6_timeout_kills(tmp_path):
    f = _Fakes(alive=True, result=None)
    rl = _arl(tmp_path, f)
    rl.start("x1", T0)
    assert rl.poll("x1", T0 + 359) == "running"
    out = rl.poll("x1", T0 + 361)
    # 复审 F：超时按 failed 收口且文案含「超时被终止」（不再裸 "timeout"）
    assert out == "failed:超时被终止" and f.killed == [1001] and rl.running == {}


def test_6b_pid_reuse_result_file_wins(tmp_path):
    """复审 C 用例 3：result.json 已在但 pid_alive=True（PID 复用）→ 按文件判成功，
    kill_tree 零调用。"""
    f = _Fakes(alive=True)                     # pid 一直报活
    rl = _arl(tmp_path, f)
    rl.start("x1", T0)
    Path(rl.running["x1"]["result"]).write_text(
        json.dumps({"ok": True, "reason": "", "steps": []}), encoding="utf-8")
    assert rl.poll("x1", T0 + 20) == "ok"
    assert f.killed == [], "PID 复用时不得 taskkill 无关进程"


def test_6c_pid_reuse_creation_time_differs(tmp_path, monkeypatch):
    """复审二轮必修 3 用例 4：pid 活着但当前进程创建时间 ≠ 本次启动记录（差 >1s）
    → 原进程已退出、pid 被复用 → 记「进程异常退出」，不 kill 无关进程。"""
    f = _Fakes(alive=True)
    rl = _arl(tmp_path, f)
    rl.start("x1", T0)
    assert rl.running["x1"]["created_at"] == T0 + 0.5
    rl._created_at = lambda pid: T0 + 500            # 占着同一 pid 的是另一个进程
    out = rl.poll("x1", T0 + 10)
    assert out.startswith("failed:进程异常退出")
    assert f.killed == [] and rl.running == {}
    # 反例：创建时间一致（同一进程）→ 仍判活着
    f2 = _Fakes(alive=True)
    rl2 = _arl(tmp_path, f2)
    rl2.start("x1", T0)
    assert rl2.poll("x1", T0 + 10) == "running"      # 创建时间=记录值 → 正常运行


# ---- 8. 无 result.json 且 pid 消失 → 进程异常退出 --------------------------------

def test_8_crash_without_result(tmp_path):
    f = _Fakes(alive=True)
    rl = _arl(tmp_path, f)
    rl.start("x1", T0)
    f.alive = False                                  # 子进程随后崩了、无 result 文件
    out = rl.poll("x1", T0 + 5)
    assert out.startswith("failed:进程异常退出") and "日志" in out


# ---- 9. code_chat_id 未配 → 不启动 ----------------------------------------------

def test_9_no_code_chat_id(tmp_path):
    f = _Fakes()
    s = _settings(tmp_path)
    s["login"]["code_chat_id"] = ""
    rl = AutoRelogin(s, start_detached_fn=f.start_detached,
                     pid_alive_fn=f.pid_alive, kill_tree_fn=f.kill_tree)
    allow, why = rl.should_start("x1", T0)
    assert not allow and "code_chat_id" in why and f.started == []


# ---- 12. 顶号互踢：1 小时内第 3 次 → 零启动 + 限额文案 ---------------------------

def _finish_fail(rl, f, t):
    f.alive = False
    Path(rl.running["x1"]["result"]).write_text(
        json.dumps({"ok": False, "reason": "x", "steps": []}), encoding="utf-8")
    rl.poll("x1", t)


def test_12_max_per_hour(tmp_path):
    f = _Fakes(alive=True)
    rl = _arl(tmp_path, f)
    rl.start("x1", T0); _finish_fail(rl, f, T0 + 60)
    f.alive = True                                   # 第 2 次启动的 1s 自检要过
    rl.start("x1", T0 + 700); _finish_fail(rl, f, T0 + 760)   # 第 2 次（间隔>600s）
    allow, why = rl.should_start("x1", T0 + 1400)              # 防抖过后撞限额
    assert not allow and "1 小时内已自动重登 2 次" in why and len(f.started) == 2
    allow, _ = rl.should_start("x1", T0 + 4400)                # 1 小时过后恢复
    assert allow


# ---- 10. start_detached 命令行/重定向/pid 文件 -----------------------------------

# conftest autouse 会把 D.start_detached 换成守门替身；拼命令行用例在收集期
# 留住原函数，用例内显式还原（复审二轮必修 5 约定）
_ORIG_START_DETACHED = None


def _orig_start_detached(monkeypatch):
    from bot import detached as D
    global _ORIG_START_DETACHED
    if _ORIG_START_DETACHED is None:
        # 收集期已运行过本模块 → 顶层保存；这里兜底用「守门替身之外」的还原法：
        # stub 只在 conftest fixture 里 setattr，直接重建真实引用不可靠，改为
        # 通过 __wrapped__ 不存在时的显式 allow fixture。实测约定：用例内先还原。
        raise AssertionError("顶层未捕获原函数")
    monkeypatch.setattr(D, "start_detached", _ORIG_START_DETACHED)


# 顶层保存（import 发生在 conftest fixture 生效前）
from bot import detached as _D  # noqa: E402
_ORIG_START_DETACHED = _D.start_detached
D = _D


def test_10_start_detached_command_shape(monkeypatch, tmp_path):
    calls = {}

    class _K32:
        def CreateProcessW(self, *a):
            calls["cmdline"] = a[1]; calls["cwd"] = a[8]; calls["flags"] = a[5]
            return False        # 走失败路径即可，断言拼串
        def GetLastError(self):
            return 0
        def CloseHandle(self, *a):
            pass
    import ctypes as _ct
    monkeypatch.setattr(_ct, "get_last_error", lambda: 5)
    import bot.detached as D
    monkeypatch.setattr(D, "_k32", None)
    monkeypatch.setattr(D, "start_detached", _ORIG_START_DETACHED)
    monkeypatch.setattr(D, "_kernel32", lambda: _K32())
    with pytest.raises(OSError):
        _ORIG_START_DETACHED("python runner.py", "D:/x", "D:/x/log.txt",
                             str(tmp_path / "a.pid"))
    cmd = calls["cmdline"]
    assert 'cd /d "D:/x"' in cmd and '>> "D:/x/log.txt" 2>&1 < NUL"' in cmd
    assert calls["flags"] & 0x08000000 and not (calls["flags"] & 0x8), \
        "CREATE_NO_WINDOW，不得再带 DETACHED_PROCESS"
    assert (tmp_path / "a.pid").exists() is False   # 失败路径不写 pid


def test_10b_log_dir_created(tmp_path, monkeypatch):
    """必修 1③：日志目录不存在时调用后必须存在（不起进程——用抛错路径也建目录）。"""
    import bot.detached as D
    log_path = tmp_path / "deep" / "auto-relogin" / "x.log"

    class _K32:
        def CreateProcessW(self, *a):
            return False
    import ctypes as _ct
    monkeypatch.setattr(_ct, "get_last_error", lambda: 5)
    monkeypatch.setattr(D, "_kernel32", lambda: _K32())
    with pytest.raises(OSError):
        _ORIG_START_DETACHED("python -c pass", str(tmp_path), str(log_path),
                             str(tmp_path / "a.pid"))
    assert log_path.parent.exists()


def test_10b_pid_alive_uses_openprocess(monkeypatch):
    """pid_alive 走 OpenProcess（不是 os.kill——Windows 上那是发 Ctrl+C）。"""
    from bot import detached as D
    class _K32:
        def OpenProcess(self, *a):
            return 0
        def WaitForSingleObject(self, *a):
            return 0
        def CloseHandle(self, *a):
            pass
    monkeypatch.setattr(D, "_kernel32", lambda: _K32())
    assert D.pid_alive(12345) is False


# ---- 11. login --result-json 写出内容 -------------------------------------------

def test_11_result_json_written(tmp_path, monkeypatch):
    """runner.cmd_login 的 --result-json 落盘内容（session 替身）。"""
    import runner
    s = _settings(tmp_path)
    (tmp_path / "settings.yaml").write_text("entities: []", encoding="utf-8")

    class _R:
        ok = True; reason = ""; steps = ["a", "b"]; screenshot = None

    class _Sess:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def ensure_logged_in(self, provider):
            return _R()
    monkeypatch.setattr(runner.C, "load_settings", lambda p: s)
    monkeypatch.setattr(runner.C, "get_entity", lambda s, e: dict(ENTITY))
    monkeypatch.setattr("bot.tax_session.TaxSession", lambda *a, **k: _Sess())
    monkeypatch.setattr(runner, "_code_provider", lambda a, s: None)
    import bot.login_state as LS
    monkeypatch.setattr(LS, "record", lambda *a, **k: None)
    out = tmp_path / "res.json"

    class _A:
        entity = "x1"; keep_open = False; code_file = None; code_source = "feishu"
        settings = str(tmp_path / "settings.yaml"); result_json = str(out)
    rc = runner.cmd_login(_A())
    assert rc == 0 and out.exists()
    rec = json.loads(out.read_text(encoding="utf-8"))
    assert rec["ok"] is True and rec["steps"] == ["a", "b"] and rec["elapsed_sec"] >= 0


def test_11b_early_exit_writes_result(tmp_path, monkeypatch):
    """复审 G 用例 6：前置自检失败早退路径也写 result（ok=false + 原因）。"""
    import runner
    s = _settings(tmp_path)

    class _Sess:
        def __enter__(self):
            raise __import__("bot.tax_session", fromlist=["LoginError"]).LoginError("需人脸扫码")

        def __exit__(self, *a):
            return False
    monkeypatch.setattr(runner.C, "load_settings", lambda p: s)
    monkeypatch.setattr(runner.C, "get_entity", lambda s, e: dict(ENTITY))
    monkeypatch.setattr("bot.tax_session.TaxSession", lambda *a, **k: _Sess())
    monkeypatch.setattr(runner, "_code_provider", lambda a, s: None)
    out = tmp_path / "res.json"

    class _A:
        entity = "x1"; keep_open = False; code_file = None; code_source = "feishu"
        settings = str(tmp_path / "settings.yaml"); result_json = str(out)
    rc = runner.cmd_login(_A())
    assert rc == 1 and out.exists()
    rec = json.loads(out.read_text(encoding="utf-8"))
    assert rec["ok"] is False and "需人脸扫码" in rec["reason"]


# ---- 13. 附加钉点 ----------------------------------------------------------------

def test_13_defaults_thinking_off():
    assert C.DEFAULTS["tax"]["captcha_thinking"] == "off", "Chief C 裁定默认 off"
    ENT2 = dict(ENTITY)
    s = C._deep_merge(C.DEFAULTS, {"entities": [ENT2], "tax": {"captcha_thinking": "auto"}})
    with pytest.raises(C.ConfigError, match="captcha_thinking"):
        C.validate_settings(s)


def test_13b_detached_quotes_and_breakaway(monkeypatch, tmp_path):
    """复审 B 用例 9（二轮更新）：cwd/log 带引号、`< NUL` 结尾、flags 含
    NO_WINDOW|BREAKAWAY|NEW_PROCESS_GROUP 且不含 DETACHED、句柄关闭、
    返回 (pid, created_at) 且 created_at 来自 GetProcessTimes。"""
    import struct as _struct
    captured = {}
    closed = {"n": 0}

    class _K32:
        def CreateProcessW(self, app, cmdline, *rest):
            captured["cmdline"] = cmdline
            captured["flags"] = rest[3]     # dwCreationFlags（第 6 参）
            si, pi = rest[-2], rest[-1]
            _struct.pack_into("<Q", pi, 0, 0xDEAD)     # hProcess
            _struct.pack_into("<Q", pi, 8, 0xBEEF)     # hThread（断言被关）
            _struct.pack_into("<I", pi, 16, 4321)      # dwProcessId
            return True
        def GetProcessTimes(self, h, p1, p2, p3, p4):
            return False        # 取不到 → created_at=0.0（断言口径）
        def CloseHandle(self, h):
            closed["n"] += 1
            return True
    monkeypatch.setattr(D, "_kernel32", lambda: _K32())
    monkeypatch.setattr(D, "start_detached", _ORIG_START_DETACHED)
    pid, created_at = _ORIG_START_DETACHED("python runner.py login",
                                           "D:/some dir/invoice-bot",
                                           "D:/logs dir/a.log", str(tmp_path / "p.pid"))
    assert pid == 4321 and created_at == 0.0
    assert closed["n"] >= 2, "hProcess/hThread 都要 CloseHandle"
    cmd = captured["cmdline"]
    assert 'cd /d "D:/some dir/invoice-bot"' in cmd and '>> "D:/logs dir/a.log" 2>&1 < NUL"' in cmd
    assert captured["flags"] & 0x01000000, "CREATE_BREAKAWAY_FROM_JOB 必须带"
    assert captured["flags"] & 0x00000200, "CREATE_NEW_PROCESS_GROUP 必须带"
    assert captured["flags"] & 0x08000000, "CREATE_NO_WINDOW 必须带（DETACHED 下日志全空）"
    assert not (captured["flags"] & 0x8), "不得再带 DETACHED_PROCESS"
    pidfile = json.loads((tmp_path / "p.pid").read_text(encoding="utf-8"))
    assert pidfile["pid"] == 4321 and "created_at" in pidfile


# ---- 7. worker 闸门：重登中 → _wait_relogin_gate 阻塞，结束后放行 ----------------

def test_7_worker_gate(tmp_path, monkeypatch):
    s = _settings(tmp_path)
    bot = _bot(tmp_path)
    runs = []
    monkeypatch.setattr(bot, "_run_one", lambda rid: runs.append(rid))
    f = _Fakes(alive=True)
    bot.relogin = _arl(tmp_path, f)
    bot.relogin.start("x1", T0)
    assert bot.relogin.running, "前置：重登进行中"
    # 复审 A：闸门不自己 poll——settle 由 relogin_loop 完成，stub sleep 模拟时序
    settled = {"n": 0}

    def _sleep_and_settle(sec):
        if settled["n"] == 0:
            settled["n"] += 1
            bot._probe_once = lambda eid: True   # 复探在线（W-CAP18 必修②）
            st = bot.relogin.running["x1"]
            Path(st["result"]).write_text(
                json.dumps({"ok": True, "reason": "", "steps": []}), encoding="utf-8")
            bot.relogin._pid_alive = lambda pid: False
            bot._settle_relogin("x1", bot._offline_notified)
    monkeypatch.setattr(LN.time, "sleep", _sleep_and_settle)
    bot._wait_relogin_gate()
    assert runs == [], "重登期间 _run_one 不执行（闸门生效）"
    assert bot.relogin.running == {} and getattr(bot, "_relogin_gate_polls", 0) >= 1
    bot._wait_relogin_gate()                                  # 已无重登 → 立即放行
    assert bot._relogin_gate_polls == 0
