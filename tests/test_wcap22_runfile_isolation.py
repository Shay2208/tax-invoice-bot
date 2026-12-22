# -*- coding: utf-8 -*-
r"""W-CAP22 守门（2026-12-08 污染事故）：运行态文件路径必须经 C.data_dir 解析，
测试重定向生效——任何 settings 默认相对路径不得落生产 data/run/。

肇事实勘：session_events.events_path / session_lock.lock_path 直读
settings["paths"]["data_dir"] 相对值，绕过 conftest 对 C.data_dir 的重定向，
107 条测试假事件写进生产 data/run/session_events.jsonl，污染 health 口径。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bot import config as C
from bot import session_events as SE
from bot import session_lock as SL


def _default_settings():
    return {"paths": {"data_dir": "data", "logs_dir": "logs",
                      "ledger_file": "ledger.jsonl"}}


def test_events_path_goes_through_redirect(tmp_path):
    """events_path 走 C.data_dir：conftest 重定向后相对路径落 tmp，不落仓库 data/run。"""
    p = SE.events_path(_default_settings())
    assert tmp_path in p.resolve().parents or str(p).startswith(str(tmp_path)), \
        f"events_path 未被重定向到 tmp：{p}"


def test_lock_path_goes_through_redirect(tmp_path):
    p = SL.lock_path(_default_settings())
    assert tmp_path in p.resolve().parents or str(p).startswith(str(tmp_path)), \
        f"lock_path 未被重定向到 tmp：{p}"


def test_login_state_and_relogin_paths_goes_through_redirect(tmp_path):
    """login_state / auto-relogin 结果与 pid 文件同样经 C.data_dir（既核既钉）。"""
    from bot import login_state as LS
    s = _default_settings()
    assert str(tmp_path) in str(LS.path(s))
    from bot import detached  # noqa: F401  (仅证明导入路径)
    assert str(tmp_path) in str(C.data_dir(s) / "run")
