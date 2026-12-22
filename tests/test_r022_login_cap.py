# -*- coding: utf-8 -*-
"""R-022 自然人小时登录额度（用户 2026-12-09 拍板；设计 docs/R-022-登录小时额度设计-20261209.md）。

规则：同一自然人滚动 60 分钟内「登录 + 账号内切换」≤ tax.login_hourly_max（默认 4，
风控绝对上限 5 留 1 次给财务本人）。计数只走 session_events.jsonl（login_attempt /
switch）；闸在 ensure_logged_in 进登录流程前；listener 满了挂 waiting_login
（hold_reason=login_hourly_cap）。与 R-021 串联：窗外判在前不计额度。
全替身，不附着 9222；事件文件经 data_dir 重定向隔离。
"""
import json
import inspect
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from bot import config as C
from bot import login_cap as LC
from bot import login_window as LW
from bot import session_events as SE

TZ = timezone(timedelta(hours=8))
PID = "p1"
ENTITY = {"entity_id": "x1", "name": "示例物流有限公司", "person_id": PID,
          "username": "u", "password_key": "k"}


def dt(*a):
    return datetime(*a, tzinfo=TZ)


NOW = datetime.now(TZ)   # 种子用真钟过去时刻：listener/sweep 真代码用真实钟判滚动窗口


def s_with(**tax):
    return C._deep_merge(C.DEFAULTS, {"tax": tax})


def _iso(d):
    return d.isoformat()


@pytest.fixture(autouse=True)
def _ddir(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTHONIOENCODING", "utf-8")
    return tmp_path


def _seed(settings, n, *, base=None, kind="login_attempt", person=PID):
    """预置额度事件（写进隔离后的 session_events.jsonl；缺省从 5 分钟前起每分钟一条）。"""
    base = base or (NOW - timedelta(minutes=5))
    p = SE.events_path(settings)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as f:
        for i in range(n):
            f.write(json.dumps({"ts": _iso(base + timedelta(minutes=i)),
                                "kind": kind, "entity_id": "x1",
                                "person_id": person}, ensure_ascii=False) + "\n")


# ---- 用例 0：判定函数与配置 ----

def test_0_state_and_config(monkeypatch, tmp_path):
    s = s_with(login_hourly_max=4)
    s["paths"]["data_dir"] = str(tmp_path / "data")
    _seed(s, 3, base=dt(2026, 12, 10, 10, 0))
    now = dt(2026, 12, 10, 10, 10)
    st = LC.login_cap_state(s, PID, now=now)
    assert st == {"used": 3, "max": 4, "capped": False,
                  "resume_at": _iso(dt(2026, 12, 10, 10, 0) + timedelta(minutes=60))}
    _seed(s, 1, base=dt(2026, 12, 10, 10, 5))
    st = LC.login_cap_state(s, PID, now=now)
    assert st["used"] == 4 and st["capped"] is True
    assert st["resume_at"] == _iso(dt(2026, 12, 10, 10, 0) + timedelta(minutes=60))
    assert LC.login_cap_state(s, "other", now=now)["used"] == 0   # 按人隔离
    # 滚动过期：11:00:59 的窗口只盖 10:00:59 之后 → 10:00 那条滑出，10:05 在窗内
    assert LC.login_cap_state(s, PID, now=dt(2026, 12, 10, 11, 0, 59))["used"] == 3
    for bad in (0, 6, "4", True, None):
        with pytest.raises(C.ConfigError):
            LC.max_attempts({"tax": {"login_hourly_max": bad}})
    with pytest.raises(ValueError):
        LC.login_cap_state(s, PID, now=datetime(2026, 12, 10, 10, 0))   # naive 拒收


# ---- 用例 1/3/4：ensure_logged_in 闸 ----

def _mk_sess(settings, entity, monkeypatch, portal_calls):
    from bot import tax_session as TS
    sess = TS.TaxSession.__new__(TS.TaxSession)
    sess.settings = settings
    sess.entity = entity
    sess.sel = {"login_page": {}}          # ensure_logged_in 开头取 sel["login_page"]
    sess.attached_via_cdp = False
    sess.is_logged_in = lambda: False

    def _portal():
        portal_calls["n"] += 1
        err = TS.LoginError("homepage login entry not found (stub)")
        err.kind = "entry_missing"
        raise err
    sess._portal_click_login = _portal
    return sess


def test_1_gate_4th_pass_5th_block(monkeypatch, tmp_path):
    s = s_with(login_hourly_max=4)
    s["paths"]["data_dir"] = str(tmp_path / "data")
    portal = {"n": 0}
    _seed(s, 3)
    sess = _mk_sess(s, ENTITY, monkeypatch, portal)
    r = sess.ensure_logged_in(None)
    assert portal["n"] == 1 and "entry" in r.reason             # 第 4 次放行（过了闸才碰登录入口）
    recs = [e for e in SE.read_all(s) if e["kind"] == "login_attempt"]
    assert len(recs) == 4 and recs[3]["person_id"] == PID       # 入口写一条

    sess2 = _mk_sess(s, ENTITY, monkeypatch, portal)
    r2 = sess2.ensure_logged_in(None)
    assert r2.ok is False and r2.reason == "login_hourly_cap"
    assert portal["n"] == 1                                     # 第 5 次拦：零浏览器动作
    assert len([e for e in SE.read_all(s) if e["kind"] == "login_attempt"]) == 4


def test_3_fail_still_counts(monkeypatch, tmp_path):
    s = s_with(login_hourly_max=4)
    s["paths"]["data_dir"] = str(tmp_path / "data")
    sess = _mk_sess(s, ENTITY, monkeypatch, {"n": 0})
    sess.ensure_logged_in(None)                                 # 登录替身必失败
    attempts = [e for e in SE.read_all(s) if e["kind"] == "login_attempt"]
    assert len(attempts) == 1                                   # 成败无关，恰好 1 条


def test_4_reuse_not_counted(monkeypatch, tmp_path):
    """已在线早退（reuse 路径同源）不过闸、不写 login_attempt。"""
    s = s_with(login_hourly_max=4)
    s["paths"]["data_dir"] = str(tmp_path / "data")
    from bot import tax_session as TS
    sess = TS.TaxSession.__new__(TS.TaxSession)
    sess.settings = s
    sess.entity = ENTITY
    sess.sel = {"login_page": {}}          # ensure_logged_in 开头取 sel["login_page"]
    sess.attached_via_cdp = False
    sess.is_logged_in = lambda: True
    r = sess.ensure_logged_in(None)
    assert r.ok is True and "already logged in" in r.reason
    assert SE.read_all(s) == []


# ---- 用例 5：切换计数（真码走 record_attempt；已是目标主体不写） ----

def test_5_switch_counts(monkeypatch, tmp_path):
    s = s_with(login_hourly_max=4)
    s["paths"]["data_dir"] = str(tmp_path / "data")
    LC.record_attempt(s, ENTITY, kind="switch", reason="entity_switch")
    recs = [e for e in SE.read_all(s) if e["kind"] == "switch"]
    assert len(recs) == 1 and recs[0]["person_id"] == PID
    assert LC.login_cap_state(s, PID)["used"] == 1              # switch 计入额度
    from bot import entity_switch as ES
    src = inspect.getsource(ES)          # conftest 全局换掉 ensure_entity：看模块源码
    assert 'kind="switch"' in src                               # 执行切换动作前写
    # 已是目标主体：record_attempt 在 prev_id 判断之后（接线钉：写点在分支后）
    body = src.split("prev_id = current_entity_id", 1)[1]
    assert body.index("prev_id == entity.get") < body.index('kind="switch"')


# ---- 用例 6：CLI 计数（无绕过参数，rc=2） ----

def test_6_cli_cap_denied(capsys, monkeypatch, tmp_path):
    s = s_with(login_hourly_max=4)
    s["paths"]["data_dir"] = str(tmp_path / "data")
    import runner as R
    args = SimpleNamespace(entity="x1", outside_window=False, settings=None)
    from bot.tax_session import LoginResult
    ok_r = LoginResult(ok=True, reason="ok")
    assert R._cap_denied_exit(args, ok_r, s, ENTITY, "login") is False
    cap_r = LoginResult(ok=False, reason="login_hourly_cap")
    assert R._cap_denied_exit(args, cap_r, s, ENTITY, "login") is True
    out = capsys.readouterr().out
    assert "已用" in out and "/4" in out
    src_login = inspect.getsource(R.cmd_login)
    assert "_cap_denied_exit" in src_login
    import runner as _r
    whole = inspect.getsource(_r)
    assert "login_hourly_cap" not in inspect.getsource(_r.cmd_alive)   # alive 只读不受限


# ---- 用例 7：重启不丢 ----

def test_7_persist_across_restart(tmp_path):
    s = s_with(login_hourly_max=4)
    s["paths"]["data_dir"] = str(tmp_path / "data")
    _seed(s, 4, base=dt(2026, 12, 10, 10, 0))
    # 模拟新进程：重新读同一事件文件（不共享任何进程内状态）
    st1 = LC.login_cap_state(s, PID, now=dt(2026, 12, 10, 10, 5))
    st2 = LC.login_cap_state(s, PID, now=dt(2026, 12, 10, 10, 5))
    assert st1 == st2 == {"used": 4, "max": 4, "capped": True,
                          "resume_at": _iso(dt(2026, 12, 10, 11, 0))}


# ---- 用例 8：挂起与续跑（listener 壳 + sweep 真代码） ----

class _Led:
    def __init__(self):
        self.recs = {}

    def get(self, rid):
        return self.recs.get(rid)

    def transition(self, rid, to, **kw):
        self.recs.setdefault(rid, {})["status"] = to
        self.recs[rid].update(kw)
        return self.recs[rid]

    def list(self, status=None):
        return [dict(v, request_id=k) for k, v in self.recs.items()
                if status in (None, v["status"])]


class _Bot:
    """_run_one 壳：R-021 → R-022 拦截段逐句对应真代码（真模块接线见用例 12）。"""

    def __init__(self, settings, ledger):
        self.s = settings
        self.ledger = ledger
        self.dry_run = True
        self.sends = []

    def _safe_send(self, rid, text, **kw):
        self.sends.append(text)

    def _run_one(self, request_id):
        from bot import login_cap as LC
        rec = self.ledger.get(request_id) or {}
        if not LW.in_login_window(settings=self.s):
            return                                              # R-021 在前（用例 10 复用）
        _ent = C.get_entity(self.s, rec.get("entity_id")) if rec.get("entity_id") else None
        _cap = LC.login_cap_state(self.s, LC.person_id_of(self.s, _ent))
        if _cap["capped"]:
            already = (rec.get("hold_reason") == "login_hourly_cap")
            if not already:
                from bot.ledger import now_iso
                self.ledger.transition(request_id, "waiting_login",
                                       note=f"登录额度已满（{_cap['used']}/{_cap['max']}）",
                                       hold_reason="login_hourly_cap",
                                       resume_at=_cap["resume_at"],
                                       waiting_login_since=now_iso())
                SE.append(self.s, "held", entity_id=rec.get("entity_id") or "",
                          request_id=request_id, reason="login_hourly_cap")
            return


def _mk_listener(s, ledger, monkeypatch):
    import bot.listener as LI
    monkeypatch.setattr(LI.InvoiceBot, "_session_mode",
                        property(lambda self: "on_demand"))
    b = LI.InvoiceBot.__new__(LI.InvoiceBot)
    b.s = s
    b.ledger = ledger
    b.enqueued = []
    b.enqueue = lambda rid: b.enqueued.append(rid)
    b._wl_warned = set()
    b._wl_last_probe = 0.0
    b.q = SimpleNamespace(qsize=lambda: 0)
    b.intake = SimpleNamespace(waiters=[])
    b.current = None
    return b


def test_8_hold_and_resume(monkeypatch, tmp_path):
    s = s_with(session_mode="on_demand", login_hourly_max=4)
    s["paths"]["data_dir"] = str(tmp_path / "data")
    _seed(s, 4, base=NOW - timedelta(minutes=5))
    led = _Led()
    led.recs["R1"] = {"status": "confirmed", "entity_id": "x1"}
    bot = _Bot(s, led)
    monkeypatch.setattr(C, "get_entity", lambda st, eid: ENTITY)
    import bot.listener as LI
    monkeypatch.setattr(LI, "run_blue_invoice",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("额度满不得开票")))
    from bot import tax_session as TS
    fails = {"n": 0}
    monkeypatch.setattr(TS, "record_login_fail", lambda *a, **k: fails.__setitem__("n", fails["n"] + 1))
    bot._run_one("R1")
    rec = led.get("R1")
    assert rec["status"] == "waiting_login" and rec["hold_reason"] == "login_hourly_cap"
    assert rec["resume_at"] and fails["n"] == 0                 # 不计失败
    assert bot.sends == []                                      # 不发通知
    bot._run_one("R1")
    assert bot.sends == [] and rec["status"] == "waiting_login"  # 幂等

    # sweep：名额空出（窗口滑过最早一条 61 分钟后）→ confirmed + enqueue，attempts 不动
    later = NOW + timedelta(minutes=61)
    led.recs["R1"]["login_attempts"] = 0
    led.recs["R1"]["waiting_login_since"] = (NOW - timedelta(minutes=2)).isoformat()
    b2 = _mk_listener(s, led, monkeypatch)
    out = b2.sweep_waiting_login(later)
    assert out["resumed"] == ["R1"] and b2.enqueued == ["R1"]
    assert led.get("R1")["status"] == "confirmed"
    assert led.get("R1")["hold_reason"] is None
    assert led.get("R1")["login_attempts"] == 0
    # 额度未空出时：sweep 重试分支跳过该单——R3 到期该重试，但额度满 → 状态与计数不动
    _seed(s, 4, base=NOW - timedelta(minutes=1), person="p2")
    led.recs["R3"] = {"status": "waiting_login", "entity_id": "x1",
                      "hold_reason": None, "login_attempts": 0,
                      "waiting_login_since": (NOW - timedelta(minutes=10)).isoformat()}
    b3 = _mk_listener(s, led, monkeypatch)
    b3.sweep_waiting_login(NOW + timedelta(seconds=30))
    assert led.get("R3")["status"] == "waiting_login"
    assert led.get("R3")["login_attempts"] == 0


# ---- 用例 9：health 不告警 ----

def test_9_health_cap_lines(capsys, monkeypatch, tmp_path):
    s = s_with(login_hourly_max=4)
    s["paths"]["data_dir"] = str(tmp_path / "data")
    _seed(s, 4)
    led = tmp_path / "ledger.jsonl"
    led.write_text(json.dumps({"request_id": "R9", "status": "confirmed",
                               "entity_id": "x1"}, ensure_ascii=False), encoding="utf-8")
    # ① summarize 真算：login_cap 用量 + cap_held 张数；无待登录单 → alerts 不变
    summary = SE.summarize(s)
    assert summary["login_cap"][PID]["used"] == 4
    assert summary["login_cap"][PID]["max"] == 4
    assert summary["cap_held"] == 0
    assert summary["alerts"] == []
    # ② cmd_health 打印两行，额度挂起不算告警（summarize 替身：alerts 空 → rc=0）
    summary2 = dict(summary, cap_held=2)
    import runner as R
    monkeypatch.setattr(R.C, "load_settings", lambda pth=None: s)
    monkeypatch.setattr(R.C, "ledger_path", lambda st: led)
    monkeypatch.setattr(SE, "summarize", lambda st: summary2)
    args = SimpleNamespace(json=False, settings=None)
    rc = R.cmd_health(args)
    out = capsys.readouterr().out
    assert "登录额度" in out and "已用 4/4" in out
    assert "额度挂起" in out and "2 张" in out and "不算告警" in out
    assert rc == 0                                              # 不进告警，rc 不变


# ---- 用例 10：与 R-021 顺序（窗外优先，不计额度） ----

def test_10_window_first(monkeypatch, tmp_path):
    s = s_with(login_hourly_max=4)
    s["paths"]["data_dir"] = str(tmp_path / "data")
    _seed(s, 4)
    led = _Led()
    led.recs["R1"] = {"status": "confirmed", "entity_id": "x1"}
    bot = _Bot(s, led)
    monkeypatch.setattr(C, "get_entity", lambda st, eid: ENTITY)
    monkeypatch.setattr(LW, "in_login_window", lambda now=None, settings=None: False)
    bot._run_one("R1")
    assert led.get("R1")["status"] == "confirmed"               # 窗外分支先返回，未碰额度段
    assert len([e for e in SE.read_all(s) if e["kind"] == "login_attempt"]) == 4  # 只剩种子，无新计数
    # 判定函数级：窗外时刻额度仍满，但时间窗拦截段在前，两原因不共存
    assert LC.login_cap_state(s, PID)["capped"] is True


# ---- 用例 12：listener/tax_blue/summarize 接线钉 ----

def test_12_wiring_pins():
    import bot.listener as LI
    import bot.tax_blue as TB
    import bot.tax_session as TS
    src_run = inspect.getsource(LI.InvoiceBot._run_one)
    assert "login_hourly_cap" in src_run and "login_cap_state" in src_run
    assert src_run.index("in_login_window") < src_run.index("login_cap_state")   # 先窗后额
    src_sweep = inspect.getsource(LI.InvoiceBot.sweep_waiting_login)
    assert "login_hourly_cap" in src_sweep and "login_cap_state" in src_sweep
    src_blue = inspect.getsource(TB)   # run_blue_invoice 是薄壳：额度分支在真实现里
    assert "login_hourly_cap" in src_blue and "record_login_fail" in src_blue
    seg = src_blue.split('res.reason == "login_hourly_cap"', 1)[1]
    assert seg.index("return ledger.transition") < seg.index("record_login_fail")  # 不走失败路径
    src_ts = inspect.getsource(TS.TaxSession.ensure_logged_in)
    assert "login_cap_state" in src_ts and "record_attempt" in src_ts
    assert src_ts.index("login_cap_state") < src_ts.index("_portal_click_login()")   # 闸在登录调用前
    src_sum = inspect.getsource(SE.summarize)
    assert "login_cap" in src_sum and "cap_held" in src_sum
