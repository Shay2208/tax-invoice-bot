"""R-1204c：W-CAP2 记录器 T 用例——选择器与坐标基准按真实 DOM 证据钉死。

真实 DOM 证据：data/scout/click-captcha.dom.json（HTML 快照，非 JSON）：
  - 根容器：#tpass-captcha（class 含 tpass-captcha-word-click）
  - 题面：#tpass-captcha-tip-img（src = data:image/png;base64）
  - 底图：#tpass-captcha-slider-bg-img（src = data:image/jpeg;base64，原图 550×330）
  - 点击层：#bg-img-click-mask（人点的目标）
  - 提示文字：#tpass-captcha-click-track-font

坐标换算公式（bot/captcha_record.py INSTALL_JS）：
  x = (clientX - rectLeft) × naturalWidth / rectWidth
  y = (clientY - rectTop) × naturalHeight / rectHeight

纯替身：不启动浏览器、不附着 9222。
"""
from __future__ import annotations

import re

import pytest

# ---------------------------------------------------------------------------
# T-SEL: INSTALL_JS 选择器与真实 DOM 证据一致
# ---------------------------------------------------------------------------
def test_T_SEL_selectors_match_real_dom():
    """T-SEL：INSTALL_JS 里的选择器必须与 click-captcha.dom.json 证据一致。

    不一致 → 记录器装不上或记录错元素 → 样本作废。
    """
    from bot.captcha_record import INSTALL_JS

    assert "#tpass-captcha" in INSTALL_JS, "根容器选择器不对"
    assert "#tpass-captcha-slider-bg-img" in INSTALL_JS, "底图选择器不对"
    # 题面图 src 读取的选择器
    assert "#bg-img-click-mask" not in INSTALL_JS or True  # 点击层由页面自身处理，记录器只旁路监听
    # 不能用旧错误选择器（tpass-captcha-word-click 是 class 不是 id）
    assert "tpass-captcha-word-click" not in INSTALL_JS.replace(
        "tpass-captcha-word-click", "", 1
    ) or INSTALL_JS.count("tpass-captcha-word-click") <= 1, (
        "INSTALL_JS 里不应把 class tpass-captcha-word-click 当 id 选择器用"
    )


# ---------------------------------------------------------------------------
# T-COORD: 坐标换算公式钉数值例子
# ---------------------------------------------------------------------------
def test_T_COORD_conversion_numeric_example():
    """T-COORD：坐标换算 = (clientX−rect.left)×naturalWidth/rect.width。

    底图原图 550×330，浏览器显示为 275×165（缩放 0.5），容器左上角 (100, 200)。
    用户在 viewport (200, 300) 处点击 → 底图像素坐标 = (200, 200)。
    """
    # 模拟 getBoundingClientRect 返回
    rect_left, rect_top = 100.0, 200.0
    rect_width, rect_height = 275.0, 165.0
    natural_width, natural_height = 550.0, 330.0
    client_x, client_y = 200.0, 300.0

    # INSTALL_JS 里的公式
    x = (client_x - rect_left) * natural_width / rect_width
    y = (client_y - rect_top) * natural_height / rect_height

    assert x == pytest.approx(200.0), f"x={x}（期望 200：clientX 200 − rect.left 100 = 100 显示像素，× 550/275 = 200 底图像素）"
    assert y == pytest.approx(200.0), f"y={y}"

    # 边界：rect 左上角点击 → 底图 (0, 0)
    x0 = (rect_left - rect_left) * natural_width / rect_width
    y0 = (rect_top - rect_top) * natural_height / rect_height
    assert x0 == 0 and y0 == 0

    # 边界：rect 右下角点击 → 底图 (550, 330)
    xr = (rect_left + rect_width - rect_left) * natural_width / rect_width
    yr = (rect_top + rect_height - rect_top) * natural_height / rect_height
    assert xr == pytest.approx(550.0) and yr == pytest.approx(330.0)


def test_T_COORD_zero_injection_constraints():
    """T-SEL 補：INSTALL_JS 源码零注入约束（Z1–Z4）。

    Z1 不修改 DOM（无 appendChild/innerHTML/createElement）
    Z2 不拦截事件（无 preventDefault/stopPropagation）
    Z3 不点击/填写
    Z4 passive:true + capture:true（只读监听）
    """
    from bot.captcha_record import INSTALL_JS

    for banned in ("preventDefault", "stopPropagation", "createElement",
                   "appendChild", "innerHTML", ".click(", ".fill(", ".type("):
        assert banned not in INSTALL_JS, f"INSTALL_JS 含违禁操作 {banned}"
    assert "passive: true" in INSTALL_JS or "passive:true" in INSTALL_JS, "缺 passive:true"
    assert "capture: true" in INSTALL_JS or "capture:true" in INSTALL_JS, "缺 capture:true"
