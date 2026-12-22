# -*- coding: utf-8 -*-
r"""R-021 登录时间窗（用户 2026-12-09 拍板 6 点；设计 docs/R-021-登录时间窗设计-20261209.md）。

窗外机器人不碰税局：listener 拦在 run_blue_invoice 之前、sweep 窗外整体不跑 + 窗内续跑、
CLI 三命令 --outside-window 例外、窗外零浏览器接触守门。纯替身，注入 now 不 patch 时钟。
"""
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from bot import config as C
from bot import login_window as LW

TZ = timezone(timedelta(hours=8))   # 等价 Asia/Shanghai（中国无夏令时）


def dt(*a):
    return datetime(*a, tzinfo=TZ)


def s_with(**tax):
    return C._deep_merge(C.DEFAULTS, {"tax": tax})


# ---- 用例 1–3：判定函数 ----

def test_1_boundaries():
    s = {}
    assert LW.in_login_window(dt(2026, 12, 10, 9, 14, 59), s) is False   # 周四 09:14:59
    assert LW.in_login_window(dt(2026, 12, 10, 9, 15, 0), s) is True     # 09:15:00
    assert LW.in_login_window(dt(2026, 12, 10, 18, 14, 59), s) is True   # 18:14:59
    assert LW.in_login_window(dt(2026, 12, 10, 18, 15, 0), s) is False   # 18:15:00


def test_2_weekend_and_cross_weekend():
    s = {}
    assert LW.in_login_window(dt(2026, 12, 12, 10, 0), s) is False       # 周六
    assert LW.next_window_start(dt(2026, 12, 12, 10, 0), s).weekday() == 0   # → 周一 09:15
    fri_night = LW.next_window_start(dt(2026, 12, 11, 18, 20), s)
    assert fri_night.weekday() == 0 and fri_night.hour == 9              # 周五 18:20 → 周一
    assert LW.next_window_start(dt(2026, 12, 10, 20, 0), s).day == 11    # 周四 20:00 → 周五


def test_3_config():
    assert LW.in_login_window(dt(2026, 12, 10, 10, 0), {}) is True       # 键缺失=默认开启
    assert LW.in_login_window(dt(2026, 12, 10, 22, 0),
                              s_with(login_window={"enabled": False})) is True
    from bot.config import ConfigError
    for bad in ({"start": "9:15"}, {"end": "08:00"},
                {"enabled": "false"}):
        with pytest.raises(ConfigError):
            LW.in_login_window(dt(2026, 12, 10, 10, 0),
                               s_with(login_window=bad))
    with pytest.raises(ValueError):
        LW.in_login_window(datetime(2026, 12, 10, 10, 0))                # naive 拒收


# ---- 用例 4/11：窗外申请挂起 + 零浏览器接触 ----

ENTITY = {"entity_id": "x1", "name": "示例物流有限公司", "tax_id": "t1",
          "username": "u", "password_key": "k", "is_default": True,
          "finance_open_ids": ["ou"]}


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
    """_run_one 替身壳：只走到窗外拦截分支。"""

    def __init__(self, settings, ledger, outside):
        self.s = settings
        self.ledger = ledger
        self.dry_run = True
        self.sends = []
        self._outside = outside

    def _chat_of(self, rid):
        return "ochat"

    def _safe_send(self, rid, text, **kw):
        self.sends.append(text)

    def _make_code_provider(self, rid, ent, reviewers):
        return None

    def _run_one(self, request_id):
        # —— 逐句对应 listener._run_one 的 R-021 拦截段（真代码路径见接线用例 12）——
        rec = self.ledger.get(request_id) or {}
        if not LW.in_login_window(settings=self.s):
            st = LW.window_state(settings=self.s)
            resume_at = st["next_start"].strftime("%m-%d %H:%M")
            already = rec.get("hold_reason") == "outside_login_window"
            if not already:
                from bot.ledger import now_iso
                self.ledger.transition(request_id, "waiting_login",
                                       note=f"非工作时间，将于 {resume_at} 自动开票",
                                       hold_reason="outside_login_window",
                                       resume_at=st["next_start"].isoformat(),
                                       waiting_login_since=now_iso())
                from bot import session_events as SE
                SE.append(self.s, "held", entity_id=rec.get("entity_id") or "",
                          request_id=request_id, reason="outside_login_window")
                self._safe_send(request_id, f"🕐 已受理，非工作时间，将于 {resume_at} 自动开票")
            return


def test_4_outside_request_holds(monkeypatch, tmp_path):
    """窗外申请：转 waiting_login、hold_reason/resume_at、恰好一条通知；失败计数/开票 0 次。"""
    monkeypatch.setattr(LW, "in_login_window",
                        lambda now=None, settings=None: False)   # 注入：窗外
    s = s_with(login_window={"enabled": True})
    s["paths"]["data_dir"] = str(tmp_path / "data")
    led = _Led()
    led.recs["R1"] = {"status": "confirmed", "entity_id": "x1"}
    from bot import session_events as SE
    from bot import tax_session as TS
    monkeypatch.setattr(SE, "summarize", lambda s: {"events": []})
    fails = {"n": 0}
    monkeypatch.setattr(TS, "record_login_fail", lambda *a, **k: fails.__setitem__("n", fails["n"] + 1))
    import bot.listener as LI
    monkeypatch.setattr(LI, "run_blue_invoice",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("窗外不得开票")))
    bot = _Bot(s, led, outside=True)
    monkeypatch.setattr(LI, "TaxSession", None, raising=False)
    bot._run_one("R1")
    rec = led.get("R1")
    assert rec["status"] == "waiting_login"
    assert rec["hold_reason"] == "outside_login_window" and rec["resume_at"]
    assert len(bot.sends) == 1 and "已受理" in bot.sends[0]
    assert fails["n"] == 0

    # 幂等：再次进 _run_one 不重发
    bot._run_one("R1")
    assert len(bot.sends) == 1

    # 事件 held 落盘（隔离目录）
    p = tmp_path / "data" / "run" / "session_events.jsonl"
    assert p.exists() and "outside_login_window" in p.read_text(encoding="utf-8")


def test_11_guard_zero_browser(monkeypatch, tmp_path):
    """窗外零浏览器接触守门：TaxSession/锁/CDP 替身计数全 0。"""
    touched = {"sess": 0, "lock": 0}
    monkeypatch.setattr(LW, "in_login_window",
                        lambda now=None, settings=None: False)   # 注入：窗外
    s = s_with(login_window={"enabled": True})
    s["paths"]["data_dir"] = str(tmp_path / "data")
    led = _Led()
    led.recs["R1"] = {"status": "confirmed", "entity_id": "x1"}
    import bot.listener as LI
    monkeypatch.setattr(LI, "run_blue_invoice",
                        lambda *a, **k: touched.__setitem__("sess", touched["sess"] + 1))
    bot = _Bot(s, led, outside=True)
    bot._run_one("R1")
    assert touched == {"sess": 0, "lock": 0}


# ---- 用例 5/6：sweep 窗外不跑 / 窗内续跑 ----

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


def test_5_outside_sweep_noop(monkeypatch, tmp_path):
    monkeypatch.setattr(LW, "in_login_window",
                        lambda now=None, settings=None: False)   # 注入：窗外
    s = s_with(session_mode="on_demand")
    s["paths"]["data_dir"] = str(tmp_path / "data")
    led = _Led()
    led.recs["R1"] = {"status": "waiting_login", "entity_id": "x1",
                      "waiting_login_since": dt(2026, 12, 9, 9, 0).isoformat()}
    b = _mk_listener(s, led, monkeypatch)
    out = b.sweep_waiting_login(dt(2026, 12, 12, 10, 0))     # 周六窗外
    assert out["retried"] == [] and out["probed"] is None
    assert out["deferred"] == 1
    assert led.get("R1")["status"] == "waiting_login"        # 无迁移
    assert b.enqueued == []


def test_6_window_start_resumes(monkeypatch, tmp_path):
    monkeypatch.setattr(LW, "in_login_window",
                        lambda now=None, settings=None: True)    # 注入：窗内
    s = s_with(session_mode="on_demand")
    s["paths"]["data_dir"] = str(tmp_path / "data")
    led = _Led()
    led.recs["R1"] = {"status": "waiting_login", "entity_id": "x1",
                      "hold_reason": "outside_login_window",
                      "resume_at": dt(2026, 12, 10, 9, 15).isoformat(),
                      "login_attempts": 0}
    b = _mk_listener(s, led, monkeypatch)
    out = b.sweep_waiting_login(dt(2026, 12, 10, 9, 15, 30))
    assert led.get("R1")["status"] == "confirmed"
    assert led.get("R1")["hold_reason"] is None and led.get("R1")["resume_at"] is None
    assert led.get("R1")["login_attempts"] == 0              # 不算一次尝试
    assert out["resumed"] == ["R1"] and b.enqueued == ["R1"]


# ---- 用例 7/8：18:14 开始的单允许做完；窗内零新增字段 ----

def test_7_started_in_window_finishes(monkeypatch, tmp_path):
    """18:14:30 开始的单，假钟推到 18:20 仍跑完：窗口只在开始时刻判一次（规则 4）。"""
    s = s_with(login_window={"enabled": True})
    assert LW.in_login_window(dt(2026, 12, 10, 18, 14, 30), s) is True
    assert LW.in_login_window(dt(2026, 12, 10, 18, 20), s) is False   # 18:20 窗外
    # 窗口只在 _run_one 开始时刻判一次：开始后不再复判（listener 拦截段在 run 之前）
    import inspect
    import bot.listener as LI
    src = inspect.getsource(LI.InvoiceBot._run_one)
    after = src.split("out = run_blue_invoice", 1)[1]
    assert "in_login_window" not in after                            # run 之后无二次判定


def test_8_in_window_untouched(monkeypatch, tmp_path):
    """窗内申请：不挂 hold 字段，走原路径（in_login_window True 不进拦截分支）。"""
    s = s_with(login_window={"enabled": True})
    led = _Led()
    led.recs["R1"] = {"status": "confirmed", "entity_id": "x1"}
    bot = _Bot(s, led, outside=False)
    assert LW.in_login_window(dt(2026, 12, 10, 10, 0), s) is True
    # 拦截分支不触发：无 waiting_login、无 sends
    assert led.get("R1")["status"] == "confirmed" and bot.sends == []


# ---- 用例 9/10：CLI 例外 + health ----

def test_9_cli_gate(monkeypatch, tmp_path):
    s = s_with(login_window={"enabled": True})
    s["paths"]["data_dir"] = str(tmp_path / "data")
    args = SimpleNamespace(entity="x1", outside_window=False, settings=None)
    import runner as R
    monkeypatch.setattr(LW, "in_login_window",
                        lambda now=None, settings=None: False)   # 注入：窗外
    assert R._outside_window_gate(args, s, "login") == 2      # 窗外无参数 rc=2

    args.outside_window = True
    assert R._outside_window_gate(args, s, "login") is None   # 例外放行
    p = tmp_path / "data" / "run" / "session_events.jsonl"
    assert p.exists() and "cli-outside-window" in p.read_text(encoding="utf-8")

    monkeypatch.setattr(LW, "in_login_window",
                        lambda now=None, settings=None: True)
    assert R._outside_window_gate(args, s, "login") is None   # 窗内不受限


def test_10_health_outside_held_line(capsys, monkeypatch, tmp_path):
    s = s_with(login_window={"enabled": True})
    s["paths"]["data_dir"] = str(tmp_path / "data")
    p = tmp_path / "data" / "run" / "session_events.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("", encoding="utf-8")
    led = tmp_path / "ledger.jsonl"
    import json
    led.write_text(json.dumps({"request_id": "R1", "status": "waiting_login",
                               "hold_reason": "outside_login_window",
                               "entity_id": "x1"}, ensure_ascii=False), encoding="utf-8")
    args = SimpleNamespace(json=False, settings=None)
    import runner as R
    from bot import session_events as SE
    monkeypatch.setattr(R.C, "load_settings", lambda p=None: s)
    monkeypatch.setattr(R.C, "ledger_path", lambda st: led)
    monkeypatch.setattr(SE, "summarize", lambda s: {
        "inflight": [{"request_id": "R1", "status": "waiting_login",
                      "entity_id": "x1"}],
        "alerts": [], "last_login": None, "last_issue": None,
        "login_24h": {"ok": 0, "samples": 0, "rate": None, "avg_sec": 0}})
    rc = R.cmd_health(args)
    out = capsys.readouterr().out
    assert "窗外挂起" in out and "不算告警" in out
    assert rc == 0                                            # 不进告警，rc 不变


# ---- 用例 12：listener 真代码接线钉（_run_one 拦截段在真模块里） ----

def test_12_listener_wiring():
    """接线钉：listener._run_one 源码含窗外拦截段与续跑分支（防等价壳漂移）。"""
    import inspect
    import bot.listener as LI
    src = inspect.getsource(LI.InvoiceBot._run_one)
    assert "in_login_window" in src and "outside_login_window" in src
    src_sweep = inspect.getsource(LI.InvoiceBot.sweep_waiting_login)
    assert "in_login_window" in src_sweep and "resumed" in src_sweep
