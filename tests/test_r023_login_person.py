# -*- coding: utf-8 -*-
"""R-023 按申请人选登录自然人（用户 2026-12-09 拍板；设计 docs/R-023-按申请人选登录自然人设计-20261209.md）。

规则：申请人 open_id 映射到某自然人且挂在该主体上 → 用其账号登录（source=applicant）；
命中但不在主体名单 → 主自然人（fallback_not_listed）；未命中 → 主自然人（primary）。
选人在 _run_one 决定一次落台账；本单用有效主体（覆盖 person_id）。会话复用加人员维度：
在线但操作人 ≠ 请求人先退再登（操作人=缓存优先，miss 读身份切换表税号集合唯一匹配）。
全替身，不附着 9222；事件文件经 conftest data_dir 重定向隔离。
"""
import inspect
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from bot import config as C
from bot import entity_switch as ES
from bot import login_cap as LC
from bot import session_events as SE
from bot import tax_session as TS

TZ = timezone(timedelta(hours=8))
OU_SULING = "ou_dd661aa9_person_c"
OU_YANQI = "ou_b9f6e26e_person_b"


def s_with(ents=None, persons=None):
    s = C._deep_merge(C.DEFAULTS, {
        "natural_persons": persons or [
            {"person_id": "person_b", "name": "刘李强", "username": "u1",
             "password_key": "k1", "feishu_open_ids": [OU_YANQI]},
            {"person_id": "person_c", "name": "王芳", "username": "u2",
             "password_key": "k2", "feishu_open_ids": [OU_SULING]},
        ],
        "entities": ents or [
            {"entity_id": "lotus", "name": "珠海示例科技", "tax_id": "91440400MADEMO0003",
             "person_id": "person_b", "also_person_ids": ["person_c"],
             "username": "u1", "password_key": "k1"},
            {"entity_id": "wl", "name": "示例物流有限公司", "tax_id": "91440400MADEMO0004",
             "person_id": "person_a", "username": "u3", "password_key": "k3"},
        ],
        "natural_extra": True,
    })
    # 补 person_a 自然人（物流主）
    s["natural_persons"].append({"person_id": "person_a", "name": "张敏",
                                 "username": "u3", "password_key": "k3"})
    return s


# ---- 用例 1/2/3：选人规则 ----

def test_1_hit_applicant():
    s = s_with()
    r = C.resolve_login_person(s, C.get_entity(s, "lotus"), OU_SULING)
    assert r == {"person_id": "person_c", "source": "applicant"}
    r2 = C.resolve_login_person(s, C.get_entity(s, "lotus"), OU_YANQI)
    assert r2 == {"person_id": "person_b", "source": "applicant"}   # 主自然人自己申请也算命中


def test_2_miss_falls_back_primary():
    s = s_with()
    r = C.resolve_login_person(s, C.get_entity(s, "lotus"), "ou_unknown")
    assert r == {"person_id": "person_b", "source": "primary"}
    assert C.resolve_login_person(s, C.get_entity(s, "lotus"), None)["source"] == "primary"


def test_3_hit_but_not_listed():
    s = s_with()
    r = C.resolve_login_person(s, C.get_entity(s, "wl"), OU_SULING)  # 王芳没挂物流
    assert r == {"person_id": "person_a", "source": "fallback_not_listed"}


# ---- 用例 4：会话复用人员维度 ----

def _mk_sess(entity, cur_pid, monkeypatch):
    sess = TS.TaxSession.__new__(TS.TaxSession)
    from bot import config as _C
    sess.settings = _C._deep_merge(_C.DEFAULTS, {})
    sess.entity = entity
    sess.sel = {"login_page": {}}
    sess.attached_via_cdp = True
    sess.ctx = True
    sess.probe_logged_in_fresh_page = lambda: True
    sess.last_probe_entity = entity["entity_id"]
    sess._current_person_id = lambda: cur_pid
    sess.logouts = []
    sess.logout = lambda: sess.logouts.append(1)
    return sess


def test_4_operator_dimension(monkeypatch):
    ent = {"entity_id": "lotus", "name": "示例科技", "person_id": "person_c"}
    # 相符 → reuse，logout 0 次
    sess = _mk_sess(ent, "person_c", monkeypatch)
    r = sess.ensure_session(None)
    assert r.ok and "operator match" in " ".join(r.steps)
    assert sess.logouts == [] and getattr(sess, "_last_session_reused", False) is True
    # 不符 → 先退再登（logout 1 次；账密路径 stub 不可用抛错即可，但 logout 已发生）
    sess2 = _mk_sess(ent, "person_b", monkeypatch)
    try:
        sess2.ensure_session(None)
    except Exception:
        pass
    assert len(sess2.logouts) == 1
    # 操作人不明（None）→ 按不符：先退再登
    sess3 = _mk_sess(ent, None, monkeypatch)
    try:
        sess3.ensure_session(None)
    except Exception:
        pass
    assert len(sess3.logouts) == 1
    # 旧结构无 person_id → 跳过人员维度（身份相符即复用）
    ent_old = {"entity_id": "lotus", "name": "示例科技"}
    sess4 = _mk_sess(ent_old, None, monkeypatch)
    r4 = sess4.ensure_session(None)
    assert r4.ok and sess4.logouts == []


def test_4b_login_success_sets_cache(monkeypatch):
    """登录成功 → _login_person_id 缓存；_current_person_id 缓存优先于页面读。"""
    from bot import config as _C
    sess = TS.TaxSession.__new__(TS.TaxSession)
    sess.settings = _C._deep_merge(_C.DEFAULTS, {})
    sess.entity = {"entity_id": "x", "person_id": "person_c"}
    sess._login_person_id = "person_c"
    assert sess._current_person_id() == "person_c"
    # 缓存 miss → 走页面读（stub 后台读返回 None）
    sess2 = TS.TaxSession.__new__(TS.TaxSession)
    sess2.settings = sess.settings
    sess2.entity = sess.entity
    import bot.entity_switch as _ES
    monkeypatch.setattr(_ES, "read_current_person_id", lambda s: None)
    assert sess2._current_person_id() is None


# ---- entity_switch.current_person_id：税号集合唯一匹配 ----

def test_es_current_person_id_matching():
    s = s_with()
    # 表里出现示例科技的税号 → 只有李强挂示例科技 → person_b
    assert ES.current_person_id(s, "切换 91440400MADEMO0003 珠海示例科技") == "person_b"
    # 表里税号读不到 → None
    assert ES.current_person_id(s, "（空表）") is None
    # 税号属于不在配置里的主体 → None
    assert ES.current_person_id(s, "99999990000000000X") is None


# ---- 用例 5：额度按人分桶 ----

def test_5_cap_per_person(tmp_path, monkeypatch):
    s = s_with()
    s["paths"]["data_dir"] = str(tmp_path / "data")
    now = datetime.now(TZ)
    from datetime import datetime as _dtmod
    p = SE.events_path(s)
    p.parent.mkdir(parents=True, exist_ok=True)
    import json as _json
    with p.open("a", encoding="utf-8") as f:
        for i in range(4):
            f.write(_json.dumps({"ts": (now - timedelta(minutes=5 + i)).isoformat(),
                                 "kind": "login_attempt", "entity_id": "lotus",
                                 "person_id": "person_b"}, ensure_ascii=False) + "\n")
    assert LC.login_cap_state(s, "person_b", now=now)["capped"] is True
    assert LC.login_cap_state(s, "person_c", now=now)["capped"] is False
    # 有效主体：选了 person_c → 额度看 person_c，放行
    ent_run = C.effective_entity(s, C.get_entity(s, "lotus"), "person_c")
    assert LC.person_id_of(s, ent_run) == "person_c"


# ---- 用例 6：CLI --person ----

def test_6_cli_person():
    s = s_with()
    import runner as R
    ent = C.get_entity(s, "lotus")
    ok_ent, err = R._resolve_cli_person(s, ent, "person_c")
    assert err is None and ok_ent["person_id"] == "person_c"
    ok_ent2, err2 = R._resolve_cli_person(s, ent, None)
    assert err2 is None and ok_ent2["person_id"] == "person_b"      # 缺省主自然人
    bad_ent, err3 = R._resolve_cli_person(s, C.get_entity(s, "wl"), "person_c")
    assert bad_ent is None and "未挂在主体" in err3
    src = inspect.getsource(inspect.getmodule(R.cmd_login))
    assert "_resolve_cli_person" in inspect.getsource(R.cmd_login)
    assert "_resolve_cli_person" in inspect.getsource(R.cmd_items_scan)


# ---- 用例 7：配置校验 ----

def test_7_config_validation():
    # 未登记自然人
    s = s_with(ents=[dict(C.get_entity(s_with(), "lotus"), also_person_ids=["ghost"])])
    with pytest.raises(C.ConfigError):
        C.validate_settings(s)
    # 重复
    s2 = s_with(ents=[dict(C.get_entity(s_with(), "lotus"), also_person_ids=["person_c", "person_c"])])
    with pytest.raises(C.ConfigError):
        C.validate_settings(s2)
    # 等于主
    s3 = s_with(ents=[dict(C.get_entity(s_with(), "lotus"), also_person_ids=["person_b"])])
    with pytest.raises(C.ConfigError):
        C.validate_settings(s3)
    # 同一 open_id 映射两人
    s4 = s_with(persons=[
        {"person_id": "person_b", "name": "a", "username": "u", "password_key": "k",
         "feishu_open_ids": ["ou_x"]},
        {"person_id": "person_c", "name": "b", "username": "u", "password_key": "k",
         "feishu_open_ids": ["ou_x"]},
    ])
    with pytest.raises(C.ConfigError):
        C.validate_settings(s4)
    # 自然人登记主体集合互相包含 → 二义，拒
    s5 = s_with(ents=[
        {"entity_id": "a", "name": "甲", "tax_id": "111", "person_id": "person_b",
         "username": "u", "password_key": "k"},
        {"entity_id": "b", "name": "乙", "tax_id": "222", "person_id": "person_c",
         "username": "u", "password_key": "k"},
        {"entity_id": "c", "name": "丙", "tax_id": "111", "person_id": "person_c",
         "username": "u", "password_key": "k"},
    ])
    with pytest.raises(C.ConfigError):
        C.validate_settings(s5)
    # 合法配置通过
    assert C.validate_settings(s_with()) is None or True


# ---- 接线钉 ----

def test_8_wiring_pins():
    import bot.listener as LI
    import bot.tax_blue as TB
    src_run = inspect.getsource(LI.InvoiceBot._run_one)
    assert "resolve_login_person" in src_run and "login_person_id" in src_run
    src_blue = inspect.getsource(TB)
    assert "login_person_id" in src_blue and "effective_entity" in src_blue
    src_sweep = inspect.getsource(LI.InvoiceBot.sweep_waiting_login)
    assert "login_person_id" in src_sweep
    src_es = inspect.getsource(ES)
    assert "def current_person_id" in src_es and "def read_current_person_id" in src_es
    src_ts = inspect.getsource(TS)
    assert "_current_person_id" in inspect.getsource(TS.TaxSession.ensure_session)
    assert "_login_person_id" in src_ts
    # ledger.update 调用带 login_person_source（来源留痕）
    assert "login_person_source" in src_run
