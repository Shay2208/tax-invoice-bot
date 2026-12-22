# -*- coding: utf-8 -*-
"""W-CAP21 上线返修4：runner secret list 在新结构（natural_persons 挂账密）下不 KeyError，
列出实体账密 + 全部自然人 password_key（去重）。不打真实 keyring（monkeypatch）。"""
from types import SimpleNamespace

from bot import config as C
from bot import secrets as SECRETS


def test_secret_list_new_structure(monkeypatch, capsys):
    import runner
    s = C._deep_merge(C.DEFAULTS, {
        "natural_persons": [
            {"person_id": "person_a", "name": "张敏", "username": "u1", "password_key": "TAX_PW_SONG"},
            {"person_id": "person_b", "name": "李强", "username": "u2", "password_key": "TAX_PW_YAN"},
            {"person_id": "song2", "name": "张敏", "username": "u1", "password_key": "TAX_PW_SONG"},  # 去重
        ],
        "entities": [
            {"entity_id": "x1", "name": "示例物流", "tax_id": "91A", "person_id": "person_a",
             "is_default": True},   # 新结构：实体无 password_key
        ],
        "feishu": {"app_secret_key": "FEISHU_SECRET"},
    })
    monkeypatch.setattr(C, "load_settings", lambda path=None: s)
    monkeypatch.setattr(SECRETS, "get_secret", lambda k: f"value-of-{k}")
    rc = runner.cmd_secret(SimpleNamespace(action="list", settings=None))
    out = capsys.readouterr().out
    assert rc == 0
    for k in ("FEISHU_SECRET", "TAX_PW_SONG", "TAX_PW_YAN"):
        assert k in out, f"必须列出 {k}"
    assert out.count("TAX_PW_SONG") == 1, "重复 password_key 去重"


def test_secret_list_old_structure_still_works(monkeypatch, capsys):
    import runner
    s = C._deep_merge(C.DEFAULTS, {
        "entities": [{"entity_id": "x1", "name": "E", "tax_id": "91A", "username": "u",
                      "password_key": "TAX_PW_INLINE", "is_default": True}],
        "feishu": {},
    })
    monkeypatch.setattr(C, "load_settings", lambda path=None: s)
    monkeypatch.setattr(SECRETS, "get_secret", lambda k: "v")
    rc = runner.cmd_secret(SimpleNamespace(action="list", settings=None))
    assert rc == 0 and "TAX_PW_INLINE" in capsys.readouterr().out
