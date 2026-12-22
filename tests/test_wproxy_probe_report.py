"""W-PROXY + W-PROBE-REPORT 回归：探测直连自检分类 + probe-report 收线子命令。

背景（Arm 1，2026-12-04 05:00–09:25）：本机代理（127.0.0.1:7890 FlClashCore）故障 4.5h，
探测 51 轮「无法判断」被埋没——真实原因（本机代理故障 vs 税局不可达）被藏了 4.5 小时。

契约：
  ① 探测异常含 ERR_CONNECTION_CLOSED / ERR_PROXY 等 + 主机直连可达 → 判「本机代理故障」；
     直连也不通 → 判「税局/网络不可达」；异常不含连接类标记 → 不分类
  ② probe-report：三态计数 / 间隔 min–max / 首末在线 / 首条掉线落点 / 跳过行 / 空洞；
     日志不存在 rc=2
纯替身，不碰浏览器、不发真实请求。
"""
from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from bot import config as C
from bot.listener import InvoiceBot, parse_probe_log

ENTITY = {"entity_id": "x1", "name": "示例物流有限公司"}


def _bot(tmp_path, monkeypatch, direct=True, probe_error=None):
    s = C._deep_merge(C.DEFAULTS, {"entities": [ENTITY], "feishu": {},
                                   "bitable": {"enabled": False}})
    s["paths"]["data_dir"] = str(tmp_path / "data")
    from bot.listener import InvoiceBot
    bot = object.__new__(InvoiceBot)
    bot.s = s
    bot.intake = SimpleNamespace(waiters=[])
    bot.q = SimpleNamespace(empty=lambda: True, qsize=lambda: 0)
    bot.current = None
    bot._last_probe_error = probe_error or ""

    def _direct():
        return direct
    monkeypatch.setattr(InvoiceBot, "_direct_reachable", lambda self, d=direct: d)

    # 探测走替身：_probe_once 的分类逻辑只依赖 self._last_probe_error 与 _direct_reachable，
    # probe_alive 直接桩掉——绝不附着真实浏览器（12-04 事故教训）
    bot.probe_alive = lambda eid: (None if bot._last_probe_error else True)
    return bot


class _BoomSess:
    attached_via_cdp = True

    def __init__(self, msg):
        self._msg = msg
        self.last_probe_landed_url = ""

    def probe_logged_in_fresh_page(self):
        raise RuntimeError(self._msg)


# ---- ① 直连自检分类 ----------------------------------------------------------

def test_proxy_failure_classified_when_direct_ok(tmp_path, monkeypatch, caplog):
    """连接类错误 + 直连可达 → INFO 判「本机代理故障」（修前只写「无法判断」）。"""
    from bot.listener import InvoiceBot
    bot = _bot(tmp_path, monkeypatch, direct=True,
               probe_error="Page.goto: ERR_CONNECTION_CLOSED at portal")
    with caplog.at_level(logging.INFO, logger="bot.listener"):
        assert bot._probe_once("x1") is None
    m = [r.getMessage() for r in caplog.records if "保活探测" in r.getMessage()][-1]
    assert "本机代理故障" in m, f"应分类为代理故障，实际: {m}"


def test_direct_also_down_classified_as_network(tmp_path, monkeypatch, caplog):
    """直连也不通 → 判「税局/网络不可达」，不误怪代理。"""
    from bot.listener import InvoiceBot
    bot = _bot(tmp_path, monkeypatch, direct=False,
               probe_error="Page.goto: ERR_CONNECTION_CLOSED")
    with caplog.at_level(logging.INFO, logger="bot.listener"):
        bot._probe_once("x1")
    m = [r.getMessage() for r in caplog.records if "保活探测" in r.getMessage()][-1]
    assert "税局/网络不可达" in m, m


def test_no_connection_marks_no_classification(tmp_path, monkeypatch, caplog):
    """异常不含连接类标记 → 不做代理分类（照旧「无法判断」）。"""
    from bot.listener import InvoiceBot
    bot = _bot(tmp_path, monkeypatch, direct=True,
               probe_error="TypeError: something else")
    with caplog.at_level(logging.INFO, logger="bot.listener"):
        bot._probe_once("x1")
    m = [r.getMessage() for r in caplog.records if "保活探测" in r.getMessage()][-1]
    assert "本机代理故障" not in m and "税局/网络不可达" not in m


# ---- ② probe-report ----------------------------------------------------------

SAMPLE = """2026-12-03 18:06:32,945 INFO bot.listener: 保活探测已启动（每 300s）
2026-12-03 18:26:26,653 INFO bot.listener: 保活探测 x: 在线 落点=https://etax…/loginb/ 耗时=3.4s 登录后=未知 最后活动后=未知
2026-12-03 18:31:30,685 INFO bot.listener: 保活探测 x: 在线 落点=https://etax…/loginb/ 耗时=4.0s 登录后=未知 最后活动后=未知
2026-12-03 19:40:00,000 INFO bot.listener: 保活探测 x: 掉线 落点=https://tpass.guangdong.chinatax.gov.cn:8443/ 耗时=15.1s 登录后=未知 最后活动后=未知
2026-12-03 19:41:00,000 WARNING bot.listener: 保活探测跳过：开票进行中
"""


def test_probe_report_counts_and_gaps(tmp_path, capsys):
    import runner
    log = tmp_path / "l.err"
    log.write_text(SAMPLE, encoding="utf-8")
    rc = runner.cmd_probe_report(SimpleNamespace(err_file=str(log)))
    out = capsys.readouterr().out
    assert rc == 0
    assert "探测总数: 3" in out
    assert "在线: 2" in out and "掉线: 1" in out
    assert "首条掉线" in out and "tpass" in out
    assert "间隔空洞" in out   # 18:31 → 19:40 ≈ 4100s 的空洞要被点名


def test_probe_report_missing_file(tmp_path, capsys):
    import runner
    rc = runner.cmd_probe_report(SimpleNamespace(err_file=str(tmp_path / "no.err")))
    assert rc == 2
