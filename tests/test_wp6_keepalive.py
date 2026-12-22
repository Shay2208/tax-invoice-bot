"""WP6 会话保活 + profile 锁 + CDP 接管（评审 §2① 方案 C）。

三条核心行为（全部 monkeypatch，不启动任何真浏览器）：
  ① 锁存在时 login/run 给出明确提示，且**不调用 launch**
  ② CDP 接管：connect_over_cdp 被调用、launch 不被调用、退出时 close 不被调用
  ③ 保活探测掉线时通知财务（不自动重登）

不联网、不读 settings.yaml、不碰真实税局页面。
"""
from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

from bot import config as C

ENTITY = {
    "entity_id": "x1", "name": "示例物流有限公司", "tax_id": "91440400MADEMO0001",
    "username": "u", "password_key": "k", "is_default": True, "finance_open_ids": ["ou_fin"],
}


def _settings(tmp_path, **tax_over) -> dict:
    s = C._deep_merge(C.DEFAULTS, {
        "entities": [dict(ENTITY)],
        "feishu": {"allowed_users": ["ou_fin"], "notify_offline_p2p": True},
        "bitable": {"enabled": False},
    })
    # 全部落到 tmp_path，绝不碰仓库里的 data/
    s["paths"]["data_dir"] = str(tmp_path / "data")
    tax = dict(s["tax"])
    tax.update(tax_over)
    s["tax"] = tax
    return s


# ---------------------------------------------------------------------------
# 假 Playwright：记录 launch / connect_over_cdp / close 的调用
# ---------------------------------------------------------------------------
class _FakePage:
    url = ""                    # _pick_tax_page 会读 pg.url（CDP 选页用）

    def set_default_timeout(self, *a, **k): pass


class _FakeCtx:
    def __init__(self, calls):
        self.calls = calls
        self.pages = [_FakePage()]

    def set_default_timeout(self, *a, **k): pass

    def new_page(self):
        return _FakePage()

    def close(self):
        self.calls.append("ctx.close")


class _FakeBrowserReal:
    """connect_over_cdp 的**真实返回形状**：Browser，没有 set_default_timeout。

    事故：旧替身让 connect_over_cdp 直接返回 _FakeCtx（带 set_default_timeout），
    代码把 Browser 当 ctx 用没被抓到，WP6 CDP 首次真跑当场 AttributeError。
    """

    def __init__(self, calls):
        self.calls = calls
        self.ctx = _FakeCtx(calls)
        self.contexts = [self.ctx]
        self.close_called = False

    def new_context(self):
        return self.ctx

    def close(self):
        self.close_called = True
        self.calls.append("browser.close")


class _FakeChromium:
    def __init__(self, calls):
        self.calls = calls

    def launch_persistent_context(self, **kw):
        self.calls.append("launch")
        return _FakeCtx(self.calls)

    def connect_over_cdp(self, url):
        self.calls.append(("connect_over_cdp", url))
        return _FakeBrowserReal(self.calls)


class _FakePW:
    def __init__(self, calls):
        self.calls = calls
        self.chromium = _FakeChromium(calls)

    def stop(self):
        self.calls.append("pw.stop")


@pytest.fixture
def fake_pw(monkeypatch):
    """把 tax_session 里的 sync_playwright 换成假实现。

    本文件所有会调 TaxSession.start() 的测试都必须请求它 —— 这是"不启动真浏览器"的唯一保证。

    注意 `raising=True`：属性名写错时 setattr 会直接报错，而不是静默失败后
    真去启动浏览器。setattr 之后再断言一次，双重保险。
    """
    import bot.tax_session as ts

    calls: list = []
    pw = _FakePW(calls)
    fake_mod = types.SimpleNamespace(sync_playwright=lambda: types.SimpleNamespace(start=lambda: pw))
    monkeypatch.setattr(ts, "sync_playwright", fake_mod.sync_playwright, raising=True)
    assert ts.sync_playwright is fake_mod.sync_playwright, \
        "fake_pw 没能替换 tax_session.sync_playwright（属性名写错？）—— 会真启浏览器，必须修"
    return calls


# ---------------------------------------------------------------------------
# ① 锁存在 → 明确提示，且不调用 launch
# ---------------------------------------------------------------------------
def test_WP6_lock_blocks_launch(tmp_path, fake_pw, monkeypatch):
    """① profile 被活进程占用时，TaxSession.start 抛 ProfileLocked，绝不调用 launch。"""
    import os

    import bot.tax_session as ts

    s = _settings(tmp_path)
    lock = Path(s["paths"]["data_dir"]) / "browser-profile" / "x1.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text(str(os.getpid()), encoding="utf-8")  # 自己的 pid → 一定"活着"

    sess = ts.TaxSession(s, dict(ENTITY))
    with pytest.raises(ts.ProfileLocked) as ei:
        sess.start()
    msg = str(ei.value)
    assert "正被另一个进程/窗口占用" in msg
    assert "cdp_port" in msg, "提示里要给出 CDP 接管的出路"
    assert "launch" not in fake_pw, f"锁存在时不得启动浏览器，实际调用 {fake_pw}"


def test_WP6_stale_lock_is_taken_over(tmp_path, fake_pw):
    """①' 陈旧锁（pid 已不存在）应被接管，不阻塞。"""
    import bot.tax_session as ts

    s = _settings(tmp_path)
    lock = Path(s["paths"]["data_dir"]) / "browser-profile" / "x1.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text("999999", encoding="utf-8")  # 几乎不可能存在的 pid

    sess = ts.TaxSession(s, dict(ENTITY))
    sess.start()
    assert "launch" in fake_pw, "陈旧锁应被接管后正常启动"
    sess.stop()
    assert not lock.exists(), "stop 后应释放锁"


def test_WP6_lock_released_after_stop(tmp_path, fake_pw):
    """正常 launch → stop 后锁必须释放，否则下次就撞自己的锁。"""
    import bot.tax_session as ts

    s = _settings(tmp_path)
    sess = ts.TaxSession(s, dict(ENTITY))
    sess.start()
    lock = Path(s["paths"]["data_dir"]) / "browser-profile" / "x1.lock"
    assert lock.exists(), "运行期间应有锁"
    sess.stop()
    assert not lock.exists(), "stop 后锁应消失"


# ---------------------------------------------------------------------------
# ② CDP 接管
# ---------------------------------------------------------------------------
def test_WP6_cdp_attach_does_not_launch_or_close(tmp_path, fake_pw):
    """② 配 tax.cdp_port 时用 connect_over_cdp；退出不关用户的浏览器。"""
    import bot.tax_session as ts

    s = _settings(tmp_path, cdp_port=9222)
    sess = ts.TaxSession(s, dict(ENTITY))
    sess.start()
    assert ("connect_over_cdp", "http://127.0.0.1:9222") in fake_pw, f"未走 CDP 附着：{fake_pw}"
    assert "launch" not in fake_pw, "CDP 模式下不得 launch 新浏览器"
    assert sess.attached_via_cdp is True

    sess.stop()
    assert "ctx.close" not in fake_pw, "CDP 接管的浏览器是用户的窗口，退出时绝不能关"
    assert "pw.stop" in fake_pw, "连接本身要断开"


def test_WP6_cdp_failure_raises_login_error(tmp_path, monkeypatch):
    """②' CDP 连不上要给可读错误，而不是 Playwright 原始异常。"""
    import bot.tax_session as ts

    class _BadChromium:
        def connect_over_cdp(self, url):
            raise RuntimeError("ECONNREFUSED")

    class _BadPW:
        chromium = _BadChromium()
        def stop(self): pass

    monkeypatch.setattr(ts, "sync_playwright",
                        lambda: types.SimpleNamespace(start=lambda: _BadPW()), raising=False)
    s = _settings(tmp_path, cdp_port=9222)
    sess = ts.TaxSession(s, dict(ENTITY))
    with pytest.raises(ts.LoginError) as ei:
        sess.start()
    assert "CDP 附着失败" in str(ei.value)
    assert "remote-debugging-port" in str(ei.value)


def test_WP6_no_cdp_uses_launch(tmp_path, fake_pw):
    """②'' cdp_port 为空 → 正常 launch（不能误走 CDP）。"""
    import bot.tax_session as ts

    s = _settings(tmp_path, cdp_port=None)
    sess = ts.TaxSession(s, dict(ENTITY))
    sess.start()
    assert "launch" in fake_pw
    assert not any(isinstance(c, tuple) and c[0] == "connect_over_cdp" for c in fake_pw)


# ---------------------------------------------------------------------------
# ③ 保活探测掉线 → 通知财务
# ---------------------------------------------------------------------------
class _FakeFeishu:
    """最小飞书替身：只记录 send_text，其余属性返回可用默认值。

    注意：不能给 `bitable` 走 __getattr__（BitableSync 会 dict() 它并期望是字典）。
    """

    def __init__(self):
        self.sent: list = []
        self.bitable = {}          # BitableSync 需要 dict

    def send_text(self, rid, text, receive_id_type="chat_id"):
        self.sent.append((receive_id_type, rid, text))

    def send_image(self, *a, **k): return None
    def send_file(self, *a, **k): return None
    def reply_text(self, *a, **k): return None
    def bitable_upsert(self, *a, **k): return None


def _bot(tmp_path, client):
    from bot.listener import InvoiceBot

    s = _settings(tmp_path)
    return InvoiceBot(s, ledger=None, client=client)


def test_WP6_keepalive_notifies_when_offline(tmp_path):
    """③ 探测到掉线 → 私聊通知财务，且文案明确"不自动重登"。"""
    fc = _FakeFeishu()
    bot = _bot(tmp_path, fc)

    class _Dead:
        def is_logged_in(self):
            return False

    assert bot.probe_alive("x1", session=_Dead()) is False
    bot.notify_offline("x1")
    assert fc.sent, "掉线必须通知财务"
    typ, rid, text = fc.sent[0]
    assert typ == "open_id" and rid == "ou_fin"
    # W3 改版文案：「登录态已失效」→「税务网站登录已过期…（大白话）」——文案变更，语义不变
    assert "登录已过期" in text
    assert "不会自动重登" in text or "避免触发验证码锁定" in text


def test_WP6_keepalive_quiet_when_online(tmp_path):
    """③' 在线时不打扰。"""
    fc = _FakeFeishu()
    bot = _bot(tmp_path, fc)

    class _Alive:
        def is_logged_in(self):
            return True

    assert bot.probe_alive("x1", session=_Alive()) is True
    assert fc.sent == [], "在线时不应发任何通知"


def test_WP6_keepalive_undecidable_does_not_notify(tmp_path):
    """③'' 探测不了（profile 被占/异常）时返回 None，不误报掉线。"""
    fc = _FakeFeishu()
    bot = _bot(tmp_path, fc)

    class _Boom:
        def is_logged_in(self):
            raise RuntimeError("页面崩了")

    assert bot.probe_alive("x1", session=_Boom()) is None
    assert fc.sent == []


def test_WP6_keepalive_disabled_when_zero(tmp_path):
    """③''' keepalive_sec<=0 → 不启动保活线程。"""
    from bot.listener import InvoiceBot

    s = _settings(tmp_path, keepalive_sec=0)
    bot = InvoiceBot(s, ledger=None, client=_FakeFeishu())
    # 直接调 keepalive_loop 应立即返回（不 sleep 轮询）
    bot.keepalive_loop(["x1"])
    assert True  # 没抛出、没阻塞即为通过


# ---------------------------------------------------------------------------
# ④ pid 存活探测必须是**非破坏性**的（阻断级回归）
#
# 事故背景（1e79303）：_pid_alive 用 os.kill(pid, 0)。Windows 上 os.kill 是
# TerminateProcess(handle, sig)，sig=0 照样杀进程。测试把自己 pid 写进锁 →
# 探测自己 → pytest 自杀（退出码 0），"逐条跑全绿"是假绿。
# 这四条测试守住"探测不得杀死被测进程"。
# ---------------------------------------------------------------------------
def test_WP6_pid_alive_self_is_true_and_does_not_kill_self():
    """④-1 探测自己的 pid 返回 True，且本进程存活（能跑完这条即证明没被杀）。"""
    import os

    from bot.tax_session import _pid_alive

    assert _pid_alive(os.getpid()) is True, "当前进程必须被判为存活"
    # 走到这里说明进程没被"探测"杀掉
    assert os.getpid() > 0


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 专用：os.kill 语义差异")
def test_WP6_windows_pid_alive_never_calls_os_kill(monkeypatch):
    """④-2 Windows 分支绝不允许调用 os.kill（那是 TerminateProcess）。"""
    import os

    from bot.tax_session import _pid_alive

    def _boom(*a, **k):
        raise AssertionError("_pid_alive 在 Windows 上调用了 os.kill —— 会杀掉被探测的进程")

    monkeypatch.setattr(os, "kill", _boom, raising=True)
    assert _pid_alive(os.getpid()) is True
    assert _pid_alive(999999) is False


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 专用")
def test_WP6_pid_alive_real_child_stays_alive():
    """④-3 真实子进程：探测判活，且子进程**仍然活着**（poll() is None）。"""
    import subprocess

    from bot.tax_session import _pid_alive

    # 不用 pipe 捕获（受限模式 EPERM），输出丢 DEVNULL
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        assert _pid_alive(p.pid) is True, "运行中的子进程应判为存活"
        assert p.poll() is None, "探测把子进程杀掉了 —— _pid_alive 必须是只读的"
    finally:
        p.kill()
        p.wait(timeout=10)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 专用")
def test_WP6_pid_alive_exited_child_is_false():
    """④-4 已退出的子进程判为死（陈旧锁要能被接管）。"""
    import subprocess

    from bot.tax_session import _pid_alive

    p = subprocess.Popen([sys.executable, "-c", "pass"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    p.wait(timeout=30)
    assert _pid_alive(p.pid) is False, "已退出的 pid 必须判为死，否则陈旧锁永远接管不了"


def test_WP6_pid_alive_none_is_treated_as_alive():
    """④-5 pid 缺失（锁文件损坏）→ 保守当活着，不误接管别人的 profile。"""
    from bot.tax_session import _pid_alive

    assert _pid_alive(None) is True
