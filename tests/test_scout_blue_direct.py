"""D-CDP-3 回归：scout blue 直开 makeout_url，不再走首页快速链接。

实勘（2026-12-01，CDP 模式）：`/loginb/` 登录后首页**没有**「蓝字发票开具」快速链接，
`goto_blue_entry`（首页点快速链接）15s 超时 → blue-entry-failed。scout blue 改为直开
`blue_issue.json entry.makeout_url`（入口卡片页「立即开票」所在页），与 open_makeout_page
的 goto 步骤一致。goto_blue_entry 保留标「备用」。

用假 TaxSession 验证 cmd_scout blue 的 navigate 落点是 makeout_url，
且 goto_blue_entry 一旦被调用就炸（防回潮）。不启动浏览器、不读真实 settings.yaml。
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from bot import config as C

ENTITY = {
    "entity_id": "x1", "name": "示例物流有限公司", "tax_id": "91440400MADEMO0001",
    "username": "u", "password_key": "k", "is_default": True, "finance_open_ids": ["ou_fin"],
}


class _FakePage:
    def __init__(self):
        self.actions: list = []
        self.url = ""

    def goto(self, url, **kw):
        self.actions.append(("goto", url, kw))
        self.url = url


def _fake_sess(tmp_path, page):
    """假 TaxSession：scout() 会调用 navigate(page) 并返回伪导出结果。"""
    res = SimpleNamespace(
        ok=True, reason="", steps=[], screenshot=None, sms_requested=False, face_scan=False)

    def scout(name, navigate=None):
        if navigate:
            navigate(page)
        out = {"html": f"<{name}.html>", "png": f"<{name}.png>", "dom": f"<{name}.dom>",
               "url": page.url, "title": "t", "controls": 1}
        return out

    sess = SimpleNamespace(
        page=page,
        entity=ENTITY,
        ensure_logged_in=lambda cp: res,
        dismiss_notice=lambda: False,
        scout=scout,
        probe_login_selectors=lambda: [],
    )
    return sess, res


def test_scout_blue_opens_makeout_url_directly(tmp_path, monkeypatch):
    """cmd_scout blue：navigate 应直开 entry.makeout_url；goto_blue_entry 被调用即失败。"""
    import bot.tax_blue
    import runner

    # 红线守卫：scout blue 一旦走回首页快速链接路径就当场失败
    def _boom(*a, **k):
        raise AssertionError("scout blue 不应再走 goto_blue_entry（/loginb/ 没有快速链接）")

    monkeypatch.setattr(bot.tax_blue, "goto_blue_entry", _boom)

    s = C._deep_merge(C.DEFAULTS, {
        "entities": [dict(ENTITY)],
        "feishu": {},
        "bitable": {"enabled": False},
    })
    s["paths"]["data_dir"] = str(tmp_path / "data")
    makeout_url = C._deep_merge({}, {})  # placeholder, real URL read from selectors below

    import json
    blue_sel = json.loads((Path("config/selectors/blue_issue.json")).read_text(encoding="utf-8"))
    expected_url = blue_sel["entry"]["makeout_url"]

    page = _FakePage()
    fake_sess, _res = _fake_sess(tmp_path, page)

    class _FakeTaxSession:
        def __init__(self, s, ent, headless=None):
            self.page = page

        def __enter__(self):
            return fake_sess

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(runner.C, "load_settings", lambda *a, **k: s)
    monkeypatch.setattr(runner, "_ledger_and_settings", lambda args: (s, None))
    monkeypatch.setattr(bot.tax_blue, "TaxSession", _FakeTaxSession)
    # cmd_scout 里 from bot.tax_session import ... → patch 源头
    import bot.tax_session as ts
    monkeypatch.setattr(ts, "TaxSession", _FakeTaxSession)
    # 勘察 checkpoint 循环立即结束（真 checkpoint 会先删标记文件，预创建无效）
    monkeypatch.setattr(runner, "_checkpoint", lambda *a, **k: "stop")

    class Args:
        page = "blue"
        entity = "x1"
        manual = False
        code_file = None
        keep_open = False
        wait_file = None
        wait_timeout = 1

    rc = runner.cmd_scout(Args())

    assert rc == 0, f"scout blue 应成功返回 0，实际 {rc}"
    gotos = [a for a in page.actions if a[0] == "goto"]
    assert gotos, "应发生直开导航"
    assert gotos[0][1] == expected_url, f"应直开 makeout_url，实际 {gotos[0][1]!r}"
    # 与 open_makeout_page 的 goto 步骤一致：domcontentloaded + soft networkidle
    assert gotos[0][2].get("wait_until") == "domcontentloaded"
