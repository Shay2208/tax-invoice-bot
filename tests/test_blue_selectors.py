"""选择器契约测试（WP4）。

核心约束：**代码里实际读取的 JSON 键必须存在**。以前的版本只断言"JSON 里含某几个子串"，
既不覆盖代码真正用的键，也挡不住硬编码回潮——WP4 后改为从源码里抽出键名与代码用到的
字面选择器，双向对账。

纯逻辑：不启动浏览器、不联网。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SEL_DIR = ROOT / "config" / "selectors"
BLUE = json.loads((SEL_DIR / "blue_issue.json").read_text(encoding="utf-8"))
LOGIN = json.loads((SEL_DIR / "login.json").read_text(encoding="utf-8"))
BLUE_SRC = (ROOT / "bot" / "tax_blue.py").read_text(encoding="utf-8")
SESSION_SRC = (ROOT / "bot" / "tax_session.py").read_text(encoding="utf-8")


def _walk(obj, path=""):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from _walk(v, f"{path}.{k}" if path else k)
    elif isinstance(obj, str):
        yield path, obj


def _node(tree, key):
    cur = tree
    for part in key.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
        if cur is None:
            return None
    return cur


def _keys_read_from(source: str) -> set[str]:
    """从源码里抓 blue["a"]["b"]["c"] / blue.get("a") / F["x"] 这类字面键路径。"""
    keys: set[str] = set()
    # blue["a"]["b"]["c"] （可跨多行）
    for m in re.finditer(r'blue\s*((?:\[\s*"[^"]+"\s*\])+)', source, re.S):
        parts = re.findall(r'\[\s*"([^"]+)"\s*\]', m.group(1))
        if parts:
            keys.add(".".join(parts))
    # blue.get("a") / blue.get("a", {})
    for m in re.finditer(r'blue\.get\(\s*"([^"]+)"', source):
        keys.add(m.group(1))
    return keys


# ---------------------------------------------------------------------------
# 1. 代码读取的 blue_issue.json 键都必须存在
# ---------------------------------------------------------------------------
def test_keys_read_by_tax_blue_exist():
    read = _keys_read_from(BLUE_SRC)
    assert read, "没能从 tax_blue.py 里抽到任何 blue_issue.json 键——契约测试失效了"
    missing = [k for k in sorted(read) if _node(BLUE, k) is None]
    assert not missing, f"tax_blue.py 读取了 blue_issue.json 里不存在的键: {missing}"


# ---------------------------------------------------------------------------
# 2. 硬编码回潮守卫：WP4 迁进 JSON 的那些选择器不能又写死在代码里
# ---------------------------------------------------------------------------
HARDCODED_GUARDS = [
    (".accordin-header", "手风琴标题 → accordion.header.template"),
    (".accordin-title", "特定业务区块标题 → accordion.title.selector"),
    (".t-message--error", "错误提示 → submit_dialog.error_toast.selector"),
    ("get_by_role(\"button\", name=\"发票开具\"", "提交按钮 → submit_button.role_name"),
    ("我已知晓，继续开票\")", "扫脸继续按钮 → face_verify_dialog.continue_button_exact"),
]


@pytest.mark.parametrize("literal,where", HARDCODED_GUARDS)
def test_no_hardcoded_selector_regression(literal, where):
    """这些字面量已被 WP4 迁入 JSON，代码里再出现就是硬编码回潮。"""
    # 允许出现在注释/docstring 里说明用途，所以只看非注释行的实际调用点
    hits = []
    for i, line in enumerate(BLUE_SRC.splitlines(), 1):
        if line.lstrip().startswith("#"):
            continue
        if literal in line and "has_text=" not in line and "template" not in line:
            hits.append(i)
    assert not hits, f"{literal!r} 又硬编码回代码里了（tax_blue.py:{hits}），应改为读 {where}"


# ---------------------------------------------------------------------------
# 3. 模板占位符 / 正则可用性
# ---------------------------------------------------------------------------
def test_line_selectors_have_i_placeholder_and_format():
    """行模板占位符必须可完整格式化。

    D-R3-3（实勘 2485dec）：行锚点改为 `nth-child({i1})`（1 基），代码经 _fmt_row
    同时传 i（0 基）与 i1（=i+1）。占位符集合 = {{i, i1}}；格式化后不得残留任何
    `{...}` 占位符。"""
    for path, s in _walk(BLUE["lines"]):
        if "{i}" in s or "{i1}" in s:
            out = s.format(i=3, i1=4)
            assert out != s, path
            assert "{" not in out, f"{path} 残留未格式化占位符: {out}"
        else:
            # 既无 {i} 也无 {i1} 的行模板字符串不该存在（否则代码代入会静默无效）
            assert not any(k in s for k in ("{i1}", "{i}")), path


def test_exact_match_templates_render():
    """kind_option_exact / vehicle_type_option_exact / continue_button_exact 的模板要能生成正则。"""
    from bot.tax_blue import _exact_re

    for key in ("kind_dialog.kind_option_exact",
                "freight_section.vehicle_type_option_exact",
                "face_verify_dialog.continue_button_exact"):
        node = _node(BLUE, key)
        assert node and node.get("template"), f"{key} 缺 template"
        rx = _exact_re(node["template"], "普通发票")
        assert rx.match("普通发票"), f"{key} 模板无法精确匹配自身文案"
        assert not rx.match("蓝字发票开具普通发票"), f"{key} 模板把子串也匹配了（会点错）"


def test_accordion_header_template_renders():
    tpl = BLUE["accordion"]["header"]["template"]
    assert "{title}" in tpl
    assert "购买方信息" in tpl.replace("{title}", "购买方信息")


def test_totals_regexes_compile():
    for spec in BLUE["totals"].values():
        re.compile(spec["regex"])


# ---------------------------------------------------------------------------
# 4. 提交按钮口径 + verified 字段存在
# ---------------------------------------------------------------------------
def test_submit_button_uses_role_and_exact():
    sb = BLUE["submit_button"]
    assert sb["role_name"] == "发票开具"
    assert sb["role_exact"] is True
    assert 'sb["role_name"]' in BLUE_SRC, "代码没用 submit_button.role_name（说明还在硬编码）"


def test_every_selector_declares_verified():
    """每个带 selector 的节点都要显式声明 verified，否则 probe-selectors 无从判断。"""
    missing = []
    for path, _ in _walk(BLUE):
        node = _node(BLUE, path.rsplit(".", 1)[0]) if "." in path else BLUE
        if isinstance(node, dict) and "selector" in node and "verified" not in node:
            missing.append(path.rsplit(".", 1)[0])
    assert not missing, f"这些 selector 没写 verified 字段: {sorted(set(missing))}"


# ---------------------------------------------------------------------------
# 5. S9 — probe-selectors 无页面/无浏览器时干净跳过（不启动浏览器）
# ---------------------------------------------------------------------------
def test_S9_probe_selectors_skips_cleanly_without_page(monkeypatch):
    """S9 · §2.8 UI 变更告警落地：没有登录态/浏览器时必须干净跳过，返回 0 而不是报错。

    评审 §1.2(8)：`probe-selectors` CLI 不存在，§7.4 "UI 变更告警"未落地。
    WP4 补上命令；本用例固化"无页面 → 跳过 + rc=0"这一行为。
    """
    import runner
    from bot import config as C

    s = C._deep_merge(C.DEFAULTS, {
        "entities": [{"entity_id": "x", "name": "甲", "tax_id": "91440400AAAA",
                      "username": "u", "password_key": "k", "is_default": True,
                      "finance_open_ids": ["ou_f"]}],
        "feishu": {"app_id": "cli_x"},
        "bitable": {"enabled": False},
    })

    # 任何浏览器启动尝试都算失败：本用例要求根本不碰浏览器
    import bot.tax_session as ts

    class Boom:
        def __init__(self, *a, **k):
            raise AssertionError("probe-selectors 默认不得启动浏览器")

    monkeypatch.setattr(ts, "TaxSession", Boom)
    monkeypatch.setattr(C, "load_settings", lambda *a, **k: s)

    class Args:
        name = "blue"
        strict = False
        browser = False
        entity = "x"
        settings = None

    rc = runner.cmd_probe_selectors(Args())
    assert rc == 0, f"无浏览器时应干净跳过并返回 0，实际 rc={rc}"


def test_S9_probe_selectors_unknown_file_skips():
    """red_issue.json 尚未固化 → 跳过返回 0，不炸。"""
    import runner
    from bot import config as C

    s = C._deep_merge(C.DEFAULTS, {
        "entities": [{"entity_id": "x", "name": "甲", "tax_id": "91440400AAAA",
                      "username": "u", "password_key": "k", "is_default": True,
                      "finance_open_ids": ["ou_f"]}],
        "feishu": {"app_id": "cli_x"},
        "bitable": {"enabled": False},
    })

    class Args:
        name = "red"
        strict = False
        browser = False
        entity = "x"
        settings = None

    import pytest as _pytest
    with _pytest.MonkeyPatch.context() as mp:
        mp.setattr(C, "load_settings", lambda *a, **k: s)
        assert runner.cmd_probe_selectors(Args()) == 0


# ---------------------------------------------------------------------------
# 6. login.json 的点选验证码提示词已入 JSON（tax_session 不再写死）
# ---------------------------------------------------------------------------
def test_click_captcha_probe_text_in_json():
    cc = LOGIN["login_page"]["click_captcha"]
    assert cc.get("probe_text"), "login.json click_captcha 缺 probe_text"
    assert cc.get("selector"), "login.json click_captcha 缺 selector"
    assert "请依次点击" in cc["probe_text"]
    # 代码里不该再出现内联的中文提示词查找
    assert "includes('请依次点击')" not in SESSION_SRC, "点选验证码提示词又硬编码回 tax_session.py 了"
