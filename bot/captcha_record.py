"""W-CAP2：人工点选验证码时的旁路样本记录器（免费攒真值标注）。

真实 DOM（data/scout/click-captcha.dom.json，复核 2026-12-04）：
- 根容器 `#tpass-captcha`（`tpass-captcha-word-click` 只是 class）；
- 题面图 `.click-tip img`（src 为 base64 data URL）；
- 底图 `#tpass-captcha-slider-bg-img`（src base64，原图 550×330），
  点击落在遮罩 `#bg-img-click-mask` 上。

设计（架构师 spike §五 + 测试零注入约束 + Chief 复核指令）：
- 只在 tax.captcha_record=true（默认 false，fail-safe）时启用；
- **零拦截**：passive click 监听只读 clientX/clientY，不 preventDefault、不
  stopPropagation、不加任何可见元素；同时读底图 getBoundingClientRect()、
  naturalWidth/Height、devicePixelRatio——真值坐标 = (clientX−rect.left)×
  naturalWidth/rect.width（底图像素坐标，与评测 marks 同基准）；
- **图不走截图**：直接解码 `src` 的 base64 落盘（题面/底图各一张 PNG）；
- 记满 4 次点击 + 弹窗消失 → 落盘 captcha-dataset/auto/<ts>.json（图 + 坐标 +
  坐标系元数据）；点击数 ≠4 或弹窗刷新 → 丢弃；
- 记录器任何失败只 warning，绝不影响登录主流程。单测全替身，不附着 9222。
"""
from __future__ import annotations

import base64
import json
import logging
from datetime import datetime
from pathlib import Path

from . import config as C

log = logging.getLogger(__name__)

INSTALL_JS = """
() => {
  const root = document.querySelector('#tpass-captcha');
  const mask = document.querySelector('#bg-img-click-mask');
  const bg = document.querySelector('#tpass-captcha-slider-bg-img');
  if (!root || !bg) return false;
  const listenOn = mask || root;   // W-CAP6 E：只数底图遮罩内的点击，确定按钮不计
  if (window.__capClicks === undefined) {
    window.__capClicks = [];
    window.__capBgSrc = bg.getAttribute('src');
    const handler = (e) => {
      const r = bg.getBoundingClientRect();
      const nw = bg.naturalWidth || r.width;
      const nh = bg.naturalHeight || r.height;
      window.__capClicks.push({
        clientX: e.clientX, clientY: e.clientY,
        rectLeft: r.left, rectTop: r.top, rectW: r.width, rectH: r.height,
        naturalWidth: nw, naturalHeight: nh,
        dpr: window.devicePixelRatio || 1,
        // W-CAP6 rev2：只记录不过滤——过滤策略挪到 Python（collect_and_save），
        // 「4 底图 + 1 确定」这类序列可以在单测里钉住
        inMask: mask ? mask.contains(e.target) : true,
        // W-CAP12 复审 C：机器点击前置 __capAuto=true，多记 auto 字段——
        // collect_and_save 人工真值只数 !auto 的点击
        auto: window.__capAuto === true,
        x: (e.clientX - r.left) * nw / r.width,   // 底图像素坐标（真值基准）
        y: (e.clientY - r.top) * nh / r.height,
      });
    };
    listenOn.addEventListener('click', handler, {capture: true, passive: true});
    // 底图刷新（src 变）→ 清零重数；只读检查，不碰 DOM 行为
    setInterval(() => {
      const b = document.querySelector('#tpass-captcha-slider-bg-img');
      if (b && b.getAttribute('src') !== window.__capBgSrc) {
        window.__capBgSrc = b.getAttribute('src');
        window.__capClicks = [];
      }
    }, 500);
  }
  return true;
}
"""

READ_CLICKS_JS = "() => window.__capClicks || []"

# src 是 "data:image/png;base64,...." —— 落盘前剥头部
_READ_SRC_JS = """
(sel) => {
  const el = document.querySelector(sel);
  if (!el) return null;
  const src = el.getAttribute('src') || '';
  return src.startsWith('data:') ? src.split(',', 2)[1] : null;
}
"""


TIP_SEL = "#tpass-captcha-tip-img"     # 复核（架构师 click-captcha.dom.json）：题面有独立 id
BG_SEL = "#tpass-captcha-slider-bg-img"


def install_click_recorder(page, wait_sec: float = 10.0) -> dict | None:
    """挂 passive 监听并**当场读入**题面/底图 src（bytes 缓存在返回值里）。

    W-CAP6 E：容器未就绪时轮询等待 ≤wait_sec（别静默返回——真机步骤汇总要能
    分清「记录器没开」vs「容器未就绪」）。
    返回 None = 超时未就绪；{"tip_png","bg_png"} = 装好。"""
    import time
    deadline = time.time() + wait_sec
    while True:
        try:
            ok = bool(page.evaluate(INSTALL_JS))
            if ok:
                return {"tip_png": _read_src_b64(page, TIP_SEL),
                        "bg_png": _read_src_b64(page, BG_SEL)}
        except Exception as e:  # noqa: BLE001
            log.warning("点选记录器安装异常（重试）: %s", e)   # W-CAP6 rev2：异常也重试到超时
        if time.time() >= deadline:
            return None
        time.sleep(1.0)


def _read_src_b64(page, selector: str) -> bytes | None:
    try:
        raw = page.evaluate(_READ_SRC_JS, selector)
    except Exception as e:  # noqa: BLE001
        log.warning("读 %s src 失败: %s", selector, e)
        return None
    if not raw:
        return None
    if raw.startswith("data:"):
        raw = raw.split(",", 2)[1]   # 剥 "data:image/png;base64," 头
    try:
        return base64.b64decode(raw)
    except Exception as e:  # noqa: BLE001
        log.warning("src base64 解码失败（%s）: %s", selector, e)
        return None


def auto_source_label(state: str) -> str:
    """W-CAP22 步骤 5 小包（架构师改法 ⑥）：auto 样本按**点后页面状态**落三档标签——
    sms / logged_in / role_select = auto-accepted（真通过）；
    unknown = auto-unverified（结果不明，如 17:19 state=unknown 那张，不得当真值）；
    其余（仍停验证码页等）= auto-rejected（点错）。评测只认 auto-accepted。"""
    if state in ("sms", "logged_in", "role_select"):
        return "auto-accepted"
    if state == "unknown":
        return "auto-unverified"
    return "auto-rejected"


def collect_and_save(page, settings: dict, images: dict | None = None,
                     auto_ok: bool = False, source_label: str | None = None,
                     refresh_index: int = 0,
                     machine_clicks: list | None = None) -> dict:
    """收点：读坐标 + 用 install 时缓存的图。

    auto_ok=True（W-CAP12 复审 C）：自动点选通过的单子——只数 auto=True 的机器
    4 点、且无人机混合（混了就丢），落盘 source=auto-accepted；否则人工真值口径
    不变（只数 !auto）。
    machine_clicks（12-09 修复）：Python 侧直接登记的机器点击（click_captcha 写
    res.captcha_machine_clicks）——真机上 page.mouse.click 不触发遮罩 DOM 监听，
    不能只靠 window.__capClicks；有它时机器点以它为准，DOM 里只用来查人工混点
    （auto=False 且坐标不贴近任一机器点 = 人工）。"""
    try:
        # W-CAP6 rev2：过滤策略在 Python——只数 inMask=True 的底图点击（确定按钮 inMask=False 不计）
        in_mask = [c for c in (page.evaluate(READ_CLICKS_JS) or []) if c.get("inMask", True)]
        if auto_ok:
            if machine_clicks is not None:
                def _near(c, m, tol=2.0):
                    return (abs(float(c.get("clientX", 1e9)) - float(m["clientX"])) <= tol
                            and abs(float(c.get("clientY", 1e9)) - float(m["clientY"])) <= tol)
                manual = [c for c in in_mask
                          if not c.get("auto") and not any(_near(c, m) for m in machine_clicks)]
                counted = machine_clicks  # 机器点击不依赖 DOM 事件，直接采信
                if len(counted) != 4 or manual:
                    log.info("自动单子丢弃（机器点击 %d / 人工混点 %d ≠ 4 或有混点）",
                             len(counted), len(manual))
                    return {"status": "discarded", "path": None, "clicks": len(counted)}
            else:
                counted = [c for c in in_mask if c.get("auto")]
                if len(counted) != 4 or len(in_mask) != 4:
                    log.info("自动单子丢弃（机器点击 %d / 遮罩总点击 %d ≠ 4，或人工混点）",
                             len([c for c in in_mask if c.get("auto")]), len(in_mask))
                    return {"status": "discarded", "path": None, "clicks": len(in_mask)}
            source = ("auto-accepted" if not source_label else source_label)
        else:
            counted = [c for c in in_mask if not c.get("auto")]
            if len(counted) != 4:
                log.info("点选样本丢弃（人工底图点击 %d ≠ 4，弹窗刷新、机器混点或人工放弃）",
                         len(counted))
                return {"status": "discarded", "path": None, "clicks": len(counted)}
            source = "human-click"
        out_dir = Path(C.data_dir(settings)) / "scout" / "captcha-dataset" / "auto"
        out_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d-%H%M%S")
        clicks = []
        for c in counted:
            clicks.append({"x": round(float(c["x"]), 1), "y": round(float(c["y"]), 1),
                           "clientX": c.get("clientX"), "clientY": c.get("clientY"),
                           "rect": [c.get("rectLeft"), c.get("rectTop"),
                                    c.get("rectW"), c.get("rectH")],
                           "naturalSize": [c.get("naturalWidth"), c.get("naturalHeight")],
                           "dpr": c.get("dpr")})
        images = images or {}
        paths = {}
        for key in ("tip", "bg"):
            data = images.get(f"{key}_png")
            if data:
                p = out_dir / f"{ts}-{key}.png"
                p.write_bytes(data)
                paths[key] = str(p)
        rec = {"clicks": clicks,                # x/y = 底图像素坐标（真值）
               "tip_image": paths.get("tip"), "bg_image": paths.get("bg"),
               "tip_chars": None,               # 题面真值待人工核填
               "source": source,
               "refresh_index": int(refresh_index),   # W-CAP22 12-09：第几张图（0=原图）
               "recorded_at": datetime.now().isoformat()}
        out = out_dir / f"{ts}.json"
        out.write_text(json.dumps(rec, ensure_ascii=False, indent=1), encoding="utf-8")
        log.info("点选样本已存 %s（4 点，坐标=底图像素）", out.name)
        return {"status": "saved", "path": str(out), "clicks": 4, "source": source}
    except Exception as e:  # noqa: BLE001
        log.warning("点选样本收集失败（不影响登录）: %s", e)
        return {"status": "error", "path": None, "clicks": 0}


def captcha_record_enabled(settings: dict) -> bool:
    return bool((settings.get("tax") or {}).get("captcha_record", False))
