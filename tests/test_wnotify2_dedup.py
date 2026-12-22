"""W-NOTIFY2 回归：掉线通知去重——同一掉线事件只发一次（12-03 16:20/16:26 两连发）。

规则：False 且距上次通知 <60 分钟 → 只 INFO 不发；≥60 分钟 → 再发并刷新；
True → 清除状态（下次掉线算新事件）；None → 不通知不清状态；异常分支不纳入。
monkeypatch 控制时间，不 sleep。守门：False→True→False 修前修后都 2 次。
"""
from __future__ import annotations

from types import SimpleNamespace

from bot import config as C
from bot.listener import InvoiceBot

ENTITY = {"entity_id": "x1", "name": "示例物流有限公司"}


def _bot(tmp_path):
    s = C._deep_merge(C.DEFAULTS, {"entities": [ENTITY], "feishu": {},
                                   "bitable": {"enabled": False}})
    s["paths"]["data_dir"] = str(tmp_path / "data")
    bot = object.__new__(InvoiceBot)
    bot.s = s
    sent: list = []

    def notify_offline(eid, text=None, *a, reason=None, **k):
        sent.append(eid)

    bot.notify_offline = notify_offline
    return bot, sent


def _drive(tmp_path, results, step=300):
    """逐条驱动 _probe_and_notify；t 每轮 +step 秒（默认 300=keepalive 间隔，
    3 轮共 600s < 60 分钟窗口；60 分钟场景用专用用例的显式时间）。"""
    bot, sent = _bot(tmp_path)
    notified: dict = {}
    it = iter(results)
    bot._probe_once = lambda eid: next(it)
    t = 0
    for _ in results:
        bot._probe_and_notify("x1", notified, t)
        t += step
    return sent, notified


def test_three_false_notify_once(tmp_path):
    """连续 3 次 False → 只发 1 次（修前发 3 次，红）。"""
    sent, _ = _drive(tmp_path, [False, False, False])
    assert sent == ["x1"], f"同一掉线事件只发一次，实际 {len(sent)} 次"


def test_false_true_false_sends_twice(tmp_path):
    """守门：False→True→False = 两次事件，发 2 次（修前修后一致）。"""
    sent, notified = _drive(tmp_path, [False, True, False])
    assert sent == ["x1", "x1"]


def test_false_none_false_still_once(tmp_path):
    """守门：False→None→False → None 不清状态，仍只 1 次。"""
    sent, _ = _drive(tmp_path, [False, None, False])
    assert sent == ["x1"]


def test_false_after_60min_notifies_again(tmp_path):
    """False 后 ≥60 分钟仍 False → 再发第 2 次。"""
    bot, sent = _bot(tmp_path)
    notified: dict = {}
    it = iter([False, False, False])
    bot._probe_once = lambda eid: next(it)
    bot._probe_and_notify("x1", notified, 0)          # 第 1 次：发
    bot._probe_and_notify("x1", notified, 300)        # 5 分钟后：不发
    assert sent == ["x1"]
    bot._probe_and_notify("x1", notified, 3600 + 1)   # >60 分钟：再发
    assert sent == ["x1", "x1"], "≥60 分钟应再发第 2 次"
