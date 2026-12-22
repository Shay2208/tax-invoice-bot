# -*- coding: utf-8 -*-
r"""W-CAP22 补（Chief 23:11 真机）：items scan on_demand 冷启动拿不到短信码——
CLI 无 TTY，_code_provider 兜底 Terminal 必失败「sms code required but no provider」。

钉：_scan_provider 缺省走 feishu 取码群（按主体过滤）、显式 --code-file 优先。
纯替身，不联网不碰 9222。
"""
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import runner as R
from bot import config as C
from bot.code_relay import FileCodeProvider

SENTINEL = object()


ENTITY = {"entity_id": "x1", "name": "示例物流有限公司", "tax_id": "t1",
          "username": "u", "password_key": "k", "is_default": True,
          "finance_open_ids": ["ou"]}


def _s(tmp_path):
    s = C._deep_merge(C.DEFAULTS, {"entities": [ENTITY],
                                   "tax": {"sms_code_timeout_sec": 60}})
    s["paths"]["data_dir"] = str(tmp_path / "data")
    return s


def _args(**kw):
    base = {"entity_id": "x1", "code_source": None, "code_file": None}
    base.update(kw)
    return SimpleNamespace(**base)


def test_default_on_demand_uses_feishu_group(tmp_path, monkeypatch):
    """缺省：feishu 取码群工厂按主体过滤（entity=x1），check 自检打开。"""
    import runner
    seen = {}

    def fake_build(s, ent, check):
        seen["entity"] = ent
        seen["check"] = check
        return SENTINEL
    monkeypatch.setattr("bot.feishu_code.build_provider", fake_build)
    prov = R._scan_provider(_args(), _s(tmp_path))
    assert prov is SENTINEL
    assert seen["entity"]["entity_id"] == "x1" and seen["check"] is True


def test_explicit_code_file_wins(tmp_path):
    """显式 --code-file 优先，不走 feishu。"""
    cf = tmp_path / "code.txt"
    prov = R._scan_provider(_args(code_source="file", code_file=str(cf)),
                            _s(tmp_path))
    assert isinstance(prov, FileCodeProvider)
