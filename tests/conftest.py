r"""W-LS1：测试全局隔离——任何用例不得写真实 data/、logs/。

肇事实勘（2026-12-04）：真实 data/login_state.json 被 tests 改写为
    {"x1": {"last_activity_at": "2026-12-04T09:42:55.651678+08:00"}}
—— 09:42:55 正是当天跑全套 pytest 的时刻，`x1` 是测试实体；真实 demo_logistics
的 login_at 被覆盖丢失。肇事者：tests/test_takeover_regression.py 的 `_settings()`
（:52-68）合并 C.DEFAULTS 但没把 paths.data_dir 指到 tmp_path，其 8 处
run_blue_invoice 调用走到 bot/tax_blue.py:973 LS.record(..., "last_activity_at")。
（该 x1 污染条目由 Chief 处理，测试不删真实文件。）

根治：autouse fixture 把路径函数重定向到 tmp_path。全仓对 config 路径函数都走
`C.xxx(s)` 属性访问（无 from-import），monkeypatch C 模块即可覆盖所有用例；
已有用例自己设的 tmp 路径不冲突（同在 tmp）。

W-LS2（R-1204 复核判的低）：补 `ledger_path` 第三 redirect。**已核清单**
（config.DEFAULTS["paths"] 4 键逐一核过）：
- data_dir / logs_dir / ledger_file → 全部 redirect（会写盘）；
- selectors_dir → **不 redirect**：只读（load_selectors 读 JSON，测试依赖真实
  选择器构造替身行为），无写盘风险；
- 已核无其他绕过：known_open_ids 走 `C.data_dir`（listener.py:617）、
  DEFAULT_SETTINGS_PATH 只读（测试显式传路径）、inbox/issued/scout/profile 均
  经 data_dir 派生。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bot import config as C  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate_disk_paths(tmp_path, monkeypatch):
    """所有用例的 data/、logs/ 一律落 tmp，任何用例都碰不到真实目录。

    保持原语义（config.py:235/239 的 ROOT / 相对值；settings 里设了绝对路径则
    绝对路径生效，如 test_dr67_slider_dialog.py 的用例自设 tmp 路径），只把
    相对值（含默认的 "data"/"logs"）重定向到 tmp_path 下。"""
    def _redirect(key):
        def resolve(s):
            p = Path(s["paths"][key])
            return p if p.is_absolute() else tmp_path / p
        return resolve
    monkeypatch.setattr(C, "data_dir", _redirect("data_dir"))
    monkeypatch.setattr(C, "logs_dir", _redirect("logs_dir"))
    # W-LS2（R-1204 低）：ledger_path 直挂 ROOT、不经 data_dir/logs_dir，同样重定向
    monkeypatch.setattr(C, "ledger_path", _redirect("ledger_file"))
    yield


@pytest.fixture(autouse=True)
def _default_ensure_entity_passthrough(monkeypatch):
    """W-CAP20 步骤 3：run 级替身世界默认「已是目标主体直过」——ensure_entity
    不在替身页上执行（旧替身没实现 hover，会误落 waiting_entity）。
    需要 exercise 切换流程的用例（test_wcap20_step3_entity_switch.py 等）自行
    monkeypatch 覆盖本默认。"""
    from bot import entity_switch as ES
    monkeypatch.setattr(ES, "ensure_entity",
                        lambda sess, entity, *, allow_switch=True: {"switched": False, "reason": "test default"})


@pytest.fixture(autouse=True)
def _no_real_detached(monkeypatch):
    """W-CAP13-A 复审二轮必修 5：默认禁起真脱离进程——任何用例调用
    bot.detached.start_detached 直接 AssertionError（漏 stub 的接线用例当场红，
    不会真起 `runner.py login` 实体）。需要拼命令行断言的用例显式还原原函数。"""
    from bot import detached as D
    original = D.start_detached

    def _forbid(*a, **k):
        raise AssertionError("测试不得起真脱离进程（漏 stub start_detached）")
    monkeypatch.setattr(D, "start_detached", _forbid)
    yield
    monkeypatch.setattr(D, "start_detached", original)


@pytest.fixture(autouse=True)
def _reset_sms_wrong_state():
    """W-CAP22 步骤1：tax_session 的验证码错误计数/冷却是模块级状态——
    每条用例前清空，避免跨用例串味（前面用例的错误累计把后面用例顶进冷却）。"""
    from bot import tax_session as TS
    TS._SMS_WRONG_AT.clear()
    TS._SMS_COOLDOWN_UNTIL.clear()
    yield
    TS._SMS_WRONG_AT.clear()
    TS._SMS_COOLDOWN_UNTIL.clear()

@pytest.fixture(autouse=True)
def _guard_production_run_files():
    """W-CAP22 守门（2026-12-08 污染事故）：每条用例前后对生产运行态文件快照
    比对——data/run/*（session_events.jsonl、session.lock、auto-relogin-*）与
    data/login_state.json。任何用例写/删/建了真实文件，该用例当场红，指名道姓。"""
    import hashlib
    root = Path(__file__).resolve().parents[1] / "data"
    run = root / "run"

    def _snap():
        """每次调用现列目录（含 run/）：用例执行期间新建的文件也要咬住。"""
        targets = [root / "login_state.json"]
        if run.is_dir():
            targets += sorted(p for p in run.iterdir() if p.is_file())
        out = {}
        for p in targets:
            out[str(p)] = hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else None
        return out

    before = _snap()
    yield
    after = _snap()
    if before != after:
        changed = [k for k in set(before) | set(after)
                   if after.get(k) != before.get(k)]
        raise AssertionError(f"测试写/删了生产运行态文件（须隔离到 tmp）：{changed}")
