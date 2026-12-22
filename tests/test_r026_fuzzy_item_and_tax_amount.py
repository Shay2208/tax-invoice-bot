# -*- coding: utf-8 -*-
"""R-026（用户 12-09 16:2x）：项目名模糊匹配 + 明细第 4 段填税额时自动换算税率。

真机样例（用户 16:12 发）：「明细：*生产生活服务*市场推广|1|8867.92|532.08」
  - 项目名带税收分类前缀「*生产生活服务*」→ 模糊匹配到库内「市场推广」；
  - 第 4 段 532.08 不是税率而是税额 → 8867.92×6% = 532.08 → 税率 6%，且说明单价是**不含税**。
"""
import pytest

from bot.config import load_settings
from bot.parser import ParseError, _fuzzy_item, parse_group_message

HEAD = ("@_user_1 开票\n主体：示例科技有限公司\n票类：专票\n"
        "购买方：示例支付技术有限公司\n税号：91440101MA59XXXXXX\n")


@pytest.fixture(scope="module")
def s():
    return load_settings()


def _parse(s, body):
    return parse_group_message(HEAD + body, s)


# ---------- 项目名模糊匹配 ----------

def test_fuzzy_strips_tax_category_prefix(s):
    r = _parse(s, "含税：否\n明细：*生产生活服务*市场推广|1|1000|6%")
    ln = r["lines"][0]
    assert ln["name"] == "市场推广"
    assert ln["name_raw"] == "*生产生活服务*市场推广"   # 摘要回显原话


def test_fuzzy_exact_name_untouched(s):
    r = _parse(s, "含税：否\n明细：市场推广|1|1000|6%")
    assert r["lines"][0]["name"] == "市场推广"
    assert "name_raw" not in r["lines"][0]


def test_fuzzy_suffix_and_contains(s):
    r = _parse(s, "含税：否\n明细：市场推广服务|1|1000|6%")
    assert r["lines"][0]["name"] == "市场推广"


def test_fuzzy_no_match_still_rejected(s):
    with pytest.raises(ParseError) as e:
        _parse(s, "含税：否\n明细：完全不存在的东西|1|1000|6%")
    assert any("项目信息维护库里没有" in x for x in e.value.errors)


def test_fuzzy_ambiguous_prefers_longest():
    items = ["国际货物运输服务", "国际货物运输代理服务"]
    assert _fuzzy_item("国际货物运输服务", items) == "国际货物运输服务"       # 规范化后完全相等优先
    assert _fuzzy_item("*运输服务*国际货物运输代理服务", items) == "国际货物运输代理服务"   # 去前缀后相等
    assert _fuzzy_item("国际货物运输", items) is None                         # 两条都不含它、也不是后缀 → 不猜


# ---------- 第 4 段填税额 → 自动换算 ----------

def test_tax_amount_ex_tax_basis(s):
    """用户原文：写「含税：是」但 8867.92×6% = 532.08 → 实际不含税；按税额反推口径并留痕。"""
    r = _parse(s, "含税：是\n明细：*生产生活服务*市场推广|1|8867.92|532.08")
    ln = r["lines"][0]
    assert ln["name"] == "市场推广"
    assert ln["tax_rate"] == 0.06
    assert ln["tax_rate_source"] == "from_tax_amount"
    assert r["price_includes_tax"] is False
    assert r["price_includes_tax_source"] == "from_tax_amount"
    assert r["_pit_declared"] is True            # 申请写的是「是」，卡片要提示
    assert ln["amount"] == 8867.92 and ln["tax"] == 532.08 and r["total_with_tax"] == 9400.0


def test_tax_amount_incl_tax_basis(s):
    """税额对应含税口径：8867.92 含税，税额 501.96。"""
    r = _parse(s, "明细：市场推广|1|8867.92|501.96")
    ln = r["lines"][0]
    assert ln["tax_rate"] == 0.06 and r["price_includes_tax"] is True
    assert r["total_with_tax"] == 8867.92 and ln["tax"] == 501.96


def test_tax_amount_declared_basis_kept(s):
    """税额与申请写明口径一致时，不改口径。"""
    r = _parse(s, "含税：否\n明细：市场推广|1|8867.92|532.08")
    assert r["price_includes_tax"] is False
    assert r["price_includes_tax_source"] == "explicit"
    assert "_pit_declared" not in r


def test_rate_written_normally_never_converted(s):
    """标准税率写法（6% / 6 / 0.06 / 免税）绝不被当成税额；非法税率仍由 schema 报错。"""
    for fourth, expect in (("6%", 0.06), ("6", 0.06), ("0.06", 0.06), ("免税", 0.0), ("13%", 0.13)):
        r = _parse(s, f"含税：否\n明细：市场推广|1|1000|{fourth}")
        assert r["lines"][0]["tax_rate"] == expect, fourth
        assert r["lines"][0].get("tax_rate_source") != "from_tax_amount", fourth
    with pytest.raises(ParseError):
        _parse(s, "含税：否\n明细：市场推广|1|1000|7%")      # 7% 是税率写法但非法 → 照旧报错


def test_tax_amount_no_unique_rate_rejected(s):
    """税额对不上任何合法税率 → 报错（绝不静默按免税开）。"""
    with pytest.raises(ParseError) as e:
        _parse(s, "含税：是\n明细：市场推广|1|1000|777")
    assert any("无法唯一换算成税额" in x for x in e.value.errors)


def test_tax_amount_conflicts_with_library_rate_rejected(s):
    """换算出的税率与项目库税率不一致 → 报错让申请人确认。"""
    with pytest.raises(ParseError) as e:
        _parse(s, "含税：是\n明细：技术服务费|1|1000|130")   # 1000×13% = 130，但技术服务费库内 6%
    assert any("对不上" in x for x in e.value.errors)
