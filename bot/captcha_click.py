# -*- coding: utf-8 -*-
"""W-CAP12：登录点选验证码自动识别 + 自动点击（复审 4c8955a 退回后的重写版）。

流程（state=captcha 分支调用 try_auto_click，只在首次进入时跑一次——循环重入会
与人工点击交错）：
  裁题面/底图（live DOM src，选择器来自 login.json click_captcha）→
  ocr 模式（tax.captcha_tip_mode 默认 "ocr"）：先 OCR 读题面 4 字（短调用 ≤10s），
    失败/字数≠4 → 回退人工；selfread 模式保留（空占位，未评测，默认关）→
  v2 识别（模型 tax.captcha_model 默认 glm-5.3-flash，upscale_small，≤55s）→
  置信度（4 点都在底图内、两两距离 ≥ tax.captcha_min_dist_px 默认 40）→
  让路检查（遮罩里已有人工点击 → 零机器点击回退）→ 识别前后 bg src 一致才点 →
  换算页面坐标（clientX = bg.rect.left + x×rect.width/naturalWidth，与记录器
  真值换算同源，统一用底图 img rect）→ 依次点击 4 点（mouse.click 无 timeout
  形参，Playwright 该方法本就没有）→ 点「确定」（限 #tpass-captcha 内）→
  轮询 ≤8s：离开 captcha = 通过；bg src 变了 = 本次失败 → 重试 1 次；两次失败
  / 识别超时 429 / 坐标 bad / OCR bad → 返回 False 回退人工（记录器仍在）。

每次尝试留痕 data/scout/captcha-live/<ts>-attempt<k>/（tip/bg/OCR/模型原文/
坐标/token/耗时），离线复盘线上每一单。
"""
import json
import logging
import time
from datetime import datetime
from pathlib import Path

from . import config as C

_now = time.time   # 可注入时钟（测试假钟统一打桩；时序判据单一来源）

log = logging.getLogger(__name__)

# 兜底常量；真实值在 config/selectors/login.json 的 login_page.click_captcha 块
# （来源 12-04 click-captcha.dom.json，verified:false）
_DEF_SEL = {
    "root": "#tpass-captcha",
    "tip_img": "#tpass-captcha-tip-img",
    "bg_img": "#tpass-captcha-slider-bg-img",
    "mask": "#bg-img-click-mask",
    "confirm": "#tpass-captcha .click-confirm-btn",
}


def captcha_selectors(settings: dict) -> dict:
    """点选弹窗选择器：login.json click_captcha 块，缺键用兜底常量。"""
    try:
        blk = (C.load_selectors(settings, "login").get("login_page") or {}).get(
            "click_captcha", {})
    except Exception:  # noqa: BLE001
        blk = {}
    out = dict(_DEF_SEL)
    for k in _DEF_SEL:
        v = blk.get(k)
        if isinstance(v, dict) and v.get("selector"):
            out[k] = v["selector"]
        elif isinstance(v, str) and v:
            out[k] = v
    return out


def read_popup(page, sel: dict | None = None) -> dict | None:
    """读弹窗数据（题面/底图 data URL + 底图 img rect）。弹窗不在 → None。

    复审 I：rect 统一用底图 img 的 getBoundingClientRect（与记录器真值同源），
    不再用遮罩 rect。"""
    sel = sel or _DEF_SEL
    js = r"""
([tipSel, bgSel]) => {
  const bg = document.querySelector(bgSel);
  const tip = document.querySelector(tipSel);
  if (!bg) return null;
  const r = bg.getBoundingClientRect();
  return {rectLeft: r.left, rectTop: r.top, rectW: r.width, rectH: r.height,
          naturalWidth: bg.naturalWidth || 550, naturalHeight: bg.naturalHeight || 330,
          bgSrc: bg.src || '', tipSrc: tip ? (tip.src || '') : ''};
}"""
    try:
        info = page.evaluate(js, [sel["tip_img"], sel["bg_img"]])
    except Exception as e:  # noqa: BLE001
        log.warning("read_popup evaluate 失败: %s", type(e).__name__)
        return None
    if not info or not info.get("bgSrc"):
        return None
    return info


READ_BG_SRC_JS = r"""
(bgSel) => { const b = document.querySelector(bgSel); return b ? (b.src || '') : ''; }
"""

READ_TIP_SRC_JS = r"""
(tipSel) => { const t = document.querySelector(tipSel); return t ? (t.src || '') : ''; }
"""

SET_AUTO_FLAG_JS = "(v) => { window.__capAuto = v; }"
READ_CLICKS_JS = "() => window.__capClicks || []"
READ_BG_COMPLETE_JS = """
(bgSel) => { const b = document.querySelector(bgSel); return b ? !!b.complete : null; }
"""

# 点完「确定」后判定「已通过」的唯一后继状态（W-CAP22 真机 22:24 教训：unknown 永不通过）
_PASS_STATES = ("sms", "role_select", "logged_in", "face")


def _src_bytes(data_url: str) -> bytes | None:
    if not data_url or "base64," not in data_url:
        return None
    import base64
    try:
        return base64.b64decode(data_url.split("base64,", 1)[1])
    except Exception:  # noqa: BLE001
        return None


def _img_ext(data: bytes, data_url: str = "") -> str:
    """真实图片格式：先看 dataURL MIME，再看魔数。首跑实勘（12-06 19:02）：税局底图
    src 是 JPEG dataURL——固定 .png 落盘会让引擎按 PNG 解码失败。"""
    mime = data_url[5:].split(";", 1)[0].lower() if data_url.startswith("data:") else ""
    m = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}
    if mime in m:
        return m[mime]
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return "png"


_CONVERT_PNG_JS = r"""
import sys
from PIL import Image
Image.open(sys.argv[1]).convert("RGB").save(sys.argv[2], "PNG")
"""


def convert_to_png(src_path: str, dst_path: str) -> bool:
    """非 PNG（JPEG/WebP）→ PNG，uv+pillow 子进程（同 _draw_marks 模式；
    项目 venv 无 PIL，纯 Python 解 JPEG 不值当）。失败 False，调用方回退人工。"""
    import subprocess
    cmd = ["uv", "run", "--no-project", "--python", "3.12", "--with", "pillow",
           "python", "-c", _CONVERT_PNG_JS, src_path, dst_path]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True,
                           encoding="utf-8", timeout=60)
        return r.returncode == 0
    except Exception as e:  # noqa: BLE001
        log.warning("图片转 PNG 异常: %s", type(e).__name__)
        return False


def _ensure_png(path: Path) -> Path | None:
    """PNG 原样返回；非 PNG 转 PNG（写 <stem>.png）。失败 None。"""
    data = path.read_bytes()[:12]
    if data.startswith(b"\x89PNG"):
        return path
    dst = path.with_suffix(".png")
    if convert_to_png(str(path), str(dst)) and dst.exists():
        return dst
    return None


def _routes(settings: dict) -> list[tuple[str, str]]:
    """W-CAP22 步骤 5 小包：识别路由表。tax.captcha_routes = [{model, key_ref}, ...]，
    缺省/为空 = 单路由（captcha_model + captcha_key_ref，现状不变）。
    只认传输类失败才换下一条（429/5xx/超时/内容非 JSON）；字读错不换路由。"""
    tax = settings.get("tax", {})
    routes = [(str(r.get("model")), str(r.get("key_ref")))
              for r in (tax.get("captcha_routes") or [])
              if r.get("model") and r.get("key_ref")]
    if routes:
        return routes
    return [(str(tax.get("captcha_model", "glm-5.3-flash")),
             str(tax.get("captcha_key_ref", "zai/api_key_vlm3")))]


def _make_engine(settings: dict, timeout: int, engine_factory=None, prompt_v2=False,
                 route_idx: int = 0):
    """构造识别引擎。复审 B：模型必须取 tax.captcha_model（默认 glm-5.3-flash），
    不能落 ENGINES 默认的 glm-4.6v-flash。route_idx 按路由表取条目（越界回绕）。"""
    from bot.captcha_eval import ENGINES
    from bot import secrets as BS
    tax = settings.get("tax", {})
    model, key_ref = _routes(settings)[route_idx % len(_routes(settings))]
    key = BS.get_secret(key_ref)
    factory = engine_factory or ENGINES["vlm-external"]
    return factory(key=key, model=model, prompt_v2=prompt_v2,
                   upscale_small=True, timeout=int(timeout),
                   thinking_off=str(tax.get("captcha_thinking", "off")) == "off")


def _art_dir(settings: dict, attempt: int) -> Path:
    """复审 K：留痕目录 data/scout/captcha-live/<ts>-attempt<k>/。"""
    d = C.data_dir(settings) / "scout" / "captcha-live" / (
        f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-attempt{attempt}")
    d.mkdir(parents=True, exist_ok=True)
    return d


def _save_artifacts(d: Path, info: dict, ocr_chars, usage, seconds, extra=None):
    try:
        tip_b = _src_bytes(info.get("tipSrc") or "")
        bg_b = _src_bytes(info.get("bgSrc") or "")
        if tip_b:
            (d / f"tip.{_img_ext(tip_b, info.get('tipSrc') or '')}").write_bytes(tip_b)
        if bg_b:
            (d / f"bg.{_img_ext(bg_b, info.get('bgSrc') or '')}").write_bytes(bg_b)
        rec = {"ocr_chars": ocr_chars, "usage": usage, "seconds": round(seconds, 1),
               "recorded_at": datetime.now().isoformat()}
        if extra:
            rec.update(extra)
        (d / "result.json").write_text(
            json.dumps(rec, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception as e:  # noqa: BLE001   留痕失败不影响主流程
        log.warning("captcha-live 留痕失败: %s", type(e).__name__)


def _step(res, text):
    """步骤行：进 res.steps（收尾汇总）+ 同步 log.info（W-CAP14 ④——子进程被
    360s 超时杀掉时，步骤行也已实时落在 auto-relogin 日志里，不是一行全无）。"""
    if res is not None:
        res.steps.append(text)
    log.info("%s", text)


def ocr_tip_chars(settings: dict, tip_path: str, res=None,
                  engine_factory=None):
    """OCR 模式：读题面 4 字。W-CAP22 步骤 5 小包（架构师 2026-12-08 改法 ②③④）：
    - 每轮 = 3 次并发投票（captcha_vote_rounds，单次 captcha_vote_timeout_sec=12s），
      按位取多数；任一位无多数（三次全不同）= 高不确定 → 难字早转，不再重试不识别不点；
    - 合格票（4 字）不足 2 → 本轮失败；传输类失败（VLMTransportError：HTTP/超时/内容非
      JSON）下一轮换路由表下一条（captcha_routes），字读错不换路由原路由重采。
    返回 (chars|None, attempts)；步骤行沿用 `captcha ocr retry/ok/bad` 口径。"""
    tax = settings.get("tax", {})
    retries = max(1, int(tax.get("captcha_ocr_retries", 2)))
    gap = float(tax.get("captcha_ocr_retry_gap_sec", 2))
    rounds = max(1, int(tax.get("captcha_vote_rounds", 3)))
    vtimeout = int(tax.get("captcha_vote_timeout_sec", 12))
    n_routes = len(_routes(settings))
    t0 = time.time()
    last_err = ""
    attempts = 0
    usage_total = 0
    chars = None
    import concurrent.futures as cf
    from bot.captcha_eval import VLMTransportError
    for attempt in range(1, retries + 1):
        attempts = attempt
        route_idx = (attempt - 1) % n_routes

        def _one_vote(i: int):
            nonlocal usage_total
            eng = _make_engine(settings, vtimeout, engine_factory, route_idx=route_idx)
            try:
                return eng.read_chars(tip_path)
            finally:
                usage_total += getattr(eng, "last_usage", {}).get("total", 0)

        with cf.ThreadPoolExecutor(max_workers=rounds) as ex:
            futs = [ex.submit(_one_vote, i) for i in range(rounds)]
            outcomes = []
            for f in futs:
                try:
                    outcomes.append(f.result(timeout=vtimeout + 10))
                except Exception as e:  # noqa: BLE001
                    outcomes.append(e)
        good = [o for o in outcomes if isinstance(o, list) and len(o) == 4]
        if good:
            uncertain = False
            final = []
            from collections import Counter as _Counter
            for pos in range(4):
                votes = [cs[pos] for cs in good]
                top, cnt = _Counter(votes).most_common(1)[0]
                if cnt < 2:               # 该位无多数（三次全不同）→ 难字
                    uncertain = True
                final.append(top)
            if uncertain or len(good) < 2:
                # 改法 ④：高不确定 → 早转（判失败，不识别不点，不浪费下一轮）
                last_err = "high uncertainty (no majority)"
                _step(res, f"captcha ocr uncertain after {attempts} vote round(s): 难字，不点")
                return None, attempts, {"total": usage_total}
            chars = final
            break
        errs = [type(o).__name__ if isinstance(o, BaseException) else f"got {len(o)} chars"
                for o in outcomes]
        transport = any(isinstance(o, VLMTransportError) for o in outcomes)
        last_err = "; ".join(errs[:3])
        if attempt < retries:
            _step(res, f"captcha ocr retry ({last_err})"
                       + ("，换下一条路由" if transport and n_routes > 1 else ""))
            try:
                time.sleep(gap)
            except Exception:  # noqa: BLE001
                pass
    secs = time.time() - t0
    if chars is not None:
        _step(res, f"captcha ocr ok {''.join(chars)} ({secs:.1f}s {usage_total}tok)")
        log.info("captcha ocr %s (%.1fs %stok)", "".join(chars), secs, usage_total)
        return chars, attempts, {"total": usage_total}
    _step(res, f"captcha ocr bad after {attempts} tries: {last_err}")
    return None, attempts, {"total": usage_total}


def recognize_points(settings: dict, page, res=None, sel: dict | None = None,
                     attempt: int = 1, engine_factory=None):
    """裁图 → （ocr 模式先读题面字）→ v2 识别。

    返回 (points, info, art_dir)；失败返回 (None, None, None)，原因在步骤行。"""
    tax = settings.get("tax", {})
    sel = sel or captcha_selectors(settings)
    info = read_popup(page, sel)
    if info is None:
        _step(res, "captcha popup not found")
        return None, None, None
    tip_b = _src_bytes(info.get("tipSrc") or "")
    bg_b = _src_bytes(info.get("bgSrc") or "")
    if not bg_b:
        _step(res, "captcha popup not found")
        return None, None, None
    t0 = time.time()
    art = _art_dir(settings, attempt)
    # 首跑实勘：底图 src 可能是 JPEG/WebP dataURL——按真实格式落盘，非 PNG 转 PNG
    # 后再喂引擎（_png_size/_png_upscale2 只吃 PNG）；转换失败 → 回退人工
    bg_ext = _img_ext(bg_b, info.get("bgSrc") or "")
    tip_ext = _img_ext(tip_b or b"", info.get("tipSrc") or "")
    mimes = {"bg": f"image/{'jpeg' if bg_ext == 'jpg' else bg_ext}",
             "tip": f"image/{'jpeg' if tip_ext == 'jpg' else tip_ext}"}
    (art / f"bg.{bg_ext}").write_bytes(bg_b)
    if tip_b:
        (art / f"tip.{tip_ext}").write_bytes(tip_b)
    bg_png = _ensure_png(art / f"bg.{bg_ext}")
    if bg_png is None:
        _step(res, "captcha image convert failed")
        _save_artifacts(art, info, None, {}, time.time() - t0,
                        {"error": "image convert failed", "src_mime": mimes})
        return None, None, None
    bg_path = str(bg_png)
    if tip_b:
        tip_png = _ensure_png(art / f"tip.{tip_ext}")
        tip_path = str(tip_png) if tip_png else bg_path   # tip 转换失败以底图占位
    else:
        tip_path = bg_path
    mode = str(tax.get("captcha_tip_mode", "ocr"))
    usage = {}
    if mode == "ocr":
        chars, ocr_attempts, ocr_usage = ocr_tip_chars(settings, tip_path, res,
                                                       engine_factory)
        if chars is None:
            _save_artifacts(art, info, None, ocr_usage, time.time() - t0,
                            {"error": "ocr bad", "src_mime": mimes,
                             "ocr_attempts": ocr_attempts})
            return None, None, None
    else:   # selfread：未评测路径，默认关（复审裁定）
        chars = ["", "", "", ""]
    eng = _make_engine(settings, int(tax.get("captcha_recognize_timeout_sec", 55)),
                       engine_factory, prompt_v2=True,
                       route_idx=max(0, attempt - 1))   # 步骤 5：重试换路由表下一条
    try:
        points = eng.recognize(tip_path, bg_path, chars)
    except Exception as e:  # noqa: BLE001   复审 L：超时/429 也要步骤行（CLI 无 handler）
        _step(res, f"captcha recognize failed: {type(e).__name__}")
        _save_artifacts(art, info, chars, dict(getattr(eng, "last_usage", {})),
                        time.time() - t0, {"error": type(e).__name__, "src_mime": mimes})
        return None, None, None
    usage = dict(getattr(eng, "last_usage", {}))
    _save_artifacts(art, info, chars, usage, time.time() - t0,
                    {"points": points, "src_mime": mimes, "model_raw": getattr(eng, "last_raw", None)})
    ok = bool(points) and all(p.get("x", -1) >= 0 for p in points)
    _step(res, f"captcha recognize {'ok' if ok else 'bad'} ({usage.get('total', 0)}tok)")
    if not ok:
        return None, None, None
    return points, info, art


def points_ok(points: list[dict] | None, info: dict,
              min_gap: float = 40.0) -> tuple[bool, str]:
    """置信度检查：4 点、都在底图范围内、两两距离 ≥ min_gap（复审 H：默认 40，
    原图 550×330 字约 70px，20px 拦不住重合）。"""
    if not points or len(points) != 4:
        return False, "not 4 points"
    nw, nh = info.get("naturalWidth", 550), info.get("naturalHeight", 330)
    pts = []
    for p in points:
        x, y = p.get("x"), p.get("y")
        if not isinstance(x, (int, float)) or not isinstance(y, (int, float)) or x < 0 or y < 0:
            return False, "missing/invalid coordinate"
        if not (0 <= x <= nw and 0 <= y <= nh):
            return False, f"out of range ({x},{y})"
        pts.append((float(x), float(y)))
    for i in range(len(pts)):
        for j in range(i + 1, len(pts)):
            d = ((pts[i][0] - pts[j][0]) ** 2 + (pts[i][1] - pts[j][1]) ** 2) ** 0.5
            if d < min_gap:
                return False, f"points too close ({d:.0f}px < {min_gap}px)"
    # W-CAP14 ②（Chief 裁定）：两两 box IoU > 0.5 判 bad（同一处被指两次）——
    # 实测正常图两两 IoU ≤0.03，该阈值零误伤（架构师 %TEMP%\capgeo\iou_check.out）
    for i in range(len(points)):
        for j in range(i + 1, len(points)):
            b1, b2 = points[i].get("box"), points[j].get("box")
            if not (isinstance(b1, (tuple, list)) and len(b1) == 4
                    and isinstance(b2, (tuple, list)) and len(b2) == 4):
                continue      # 无 box 不判（模型漏给 box 时兜底放行）
            ax0, ay0, ax1, ay1 = (float(v) for v in b1)
            bx0, by0, bx1, by1 = (float(v) for v in b2)
            iw = min(ax1, bx1) - max(ax0, bx0)
            ih = min(ay1, by1) - max(ay0, by0)
            if iw <= 0 or ih <= 0:
                continue
            inter = iw * ih
            union = ((ax1 - ax0) * (ay1 - ay0)) + ((bx1 - bx0) * (by1 - by0)) - inter
            if union > 0 and inter / union > 0.5:
                return False, f"boxes overlap (IoU {inter / union:.2f} > 0.5)"
    return True, "ok"


def click_captcha(page, points: list[dict], info: dict, res=None,
                  sel: dict | None = None) -> bool:
    """换算页面坐标依次点击 4 点 → 点「确定」。

    复审 D：page.mouse.click 没有 timeout 形参，真机传了必抛 TypeError——直接
    不传；「点击 ≤30s 有界」用总时限判断。复审 G：「确定」兜底限 #tpass-captcha 内。
    机器点击置 window.__capAuto=true（记录器记 auto 字段），finally 还原。
    12-09 真机：page.mouse.click 的点击不被遮罩 DOM 监听捕获（机器点击 0）→
    每点一张同时登记进 res.captcha_machine_clicks（底图像素坐标 + 页面坐标），
    collect_and_save 不再只依赖 DOM 事件。"""
    sel = sel or _DEF_SEL
    t0 = time.time()
    if res is not None:
        res.captcha_machine_clicks = []
    try:
        page.evaluate(SET_AUTO_FLAG_JS, True)
    except Exception:  # noqa: BLE001
        pass
    try:
        for k, p in enumerate(points, 1):
            cx = info["rectLeft"] + p["x"] * info["rectW"] / info["naturalWidth"]
            cy = info["rectTop"] + p["y"] * info["rectH"] / info["naturalHeight"]
            if time.time() - t0 > 30:
                _step(res, f"captcha click timeout at {k}/4")
                return False
            try:
                page.mouse.click(cx, cy)
            except Exception as e:  # noqa: BLE001
                _step(res, f"captcha click {k}/4 failed: {type(e).__name__}")
                return False
            if res is not None:
                res.captcha_machine_clicks.append({
                    "x": float(p["x"]), "y": float(p["y"]),   # 底图像素坐标（真值基准）
                    "clientX": cx, "clientY": cy,
                    "rect": [info["rectLeft"], info["rectTop"],
                             info["rectW"], info["rectH"]],
                    "naturalSize": [info["naturalWidth"], info["naturalHeight"]],
                    "dpr": info.get("dpr"), "auto": True})
            _step(res, f"captcha click {k}/4 ({p['x']:.0f},{p['y']:.0f})")
            try:
                page.wait_for_timeout(250)
            except Exception:  # noqa: BLE001
                pass
        try:
            page.locator(sel["confirm"]).first.click(timeout=5000)
        except Exception:  # noqa: BLE001
            # 复审 G：兜底限定在 #tpass-captcha 容器内，不点全页同名文本
            try:
                root = page.locator(sel["root"])
                root.get_by_text("确定", exact=True).first.click(timeout=5000)
            except Exception:  # noqa: BLE001
                # W-CAP22 真机 10:45：↻ 换图后 confirm 可能重渲染失效——等 1s
                # 重定位，再 force 点一次（绕 actionability 检查）
                page.wait_for_timeout(1000)
                page.locator(sel["confirm"]).first.click(timeout=5000, force=True)
        _step(res, "captcha confirm clicked")
        return True
    except Exception as e:  # noqa: BLE001
        _step(res, f"captcha confirm click failed: {type(e).__name__}")
        return False
    finally:
        try:
            page.evaluate(SET_AUTO_FLAG_JS, False)
        except Exception:  # noqa: BLE001
            pass


def _wait_settled(page, classifier, info, sel, res) -> str:
    """点完「确定」后轮询 ≤8s 判定结果（W-CAP22 真机 22:24 教训重写）。

    返回 "passed" | "refreshed" | "unconfirmed"。
    - passed 仅一种：弹窗不在 DOM 且分类器命中 _PASS_STATES（unknown 永不通过——
      22:24 被拒重建瞬间分类器读到 unknown，旧判法当 passed，新题出来后直接进人工窗）。
    - refreshed 任一证据成立：题面图 src 变 / 底图 src 变 / 点击痕迹被清零 /
      弹窗仍在且分类器为 captcha 直到轮询结束（税局已给新题）。
    - 轮询结束仍 unknown：unconfirmed（图可能换过，不点第二次）。"""
    pre_clicks = None
    try:
        pre_clicks = len(page.evaluate(READ_CLICKS_JS) or [])
    except Exception:  # noqa: BLE001
        pass
    deadline = time.time() + 8
    saw_captcha_popup = False
    last_cls, last_cnt = None, None
    while _now() < deadline:
        try:
            page.wait_for_timeout(500)
        except Exception:  # noqa: BLE001
            pass
        try:
            last_cnt = page.locator(sel["root"]).count()
        except Exception:  # noqa: BLE001
            last_cnt = None
        try:
            last_cls = classifier()
        except Exception:  # noqa: BLE001
            last_cls = None
        if last_cnt == 0 and last_cls in _PASS_STATES:
            return "passed"
        if last_cnt and last_cnt > 0 and last_cls == "captcha":
            saw_captcha_popup = True
        # 刷新证据 1/2：题面图或底图 src 变化（新根必须在：旧弹窗滑出瞬间的
        # src 读数不作数——架构师 11:1x 更正，与 ↻ 同一判据）
        try:
            root_gone = page.locator(sel["root"]).count() == 0
        except Exception:  # noqa: BLE001
            root_gone = False
        if not root_gone:
            for js, key, sel_key in ((READ_TIP_SRC_JS, "tipSrc", "tip_img"),
                                     (READ_BG_SRC_JS, "bgSrc", "bg_img")):
                try:
                    cur = page.evaluate(js, sel[sel_key])
                    if cur and cur != info[key]:
                        return "refreshed"
                except Exception:  # noqa: BLE001
                    pass
        # 刷新证据 3：点击痕迹被清零（被拒后税局清空遮罩标记）
        if pre_clicks:
            try:
                if len(page.evaluate(READ_CLICKS_JS) or []) == 0:
                    return "refreshed"
            except Exception:  # noqa: BLE001
                pass
    # 收尾：弹窗在且分类器仍 captcha（税局已给新题）→ refreshed；否则 unconfirmed
    if saw_captcha_popup and last_cls == "captcha":
        return "refreshed"
    if last_cnt == 0 and last_cls in _PASS_STATES:
        return "passed"
    return "unconfirmed"


REFRESH_BTN_SEL = "#tpass-captcha-slider-refresh-btn"
CLOSE_BTN_SEL = "#tpass-captcha-slider-close-btn"   # 不要点：关闭可能中断登录


def _refresh_image(page, info, sel, res, timeout_sec=10) -> bool:
    """点 ↻ 换图（W-CAP22 真机 12-09 定标：#tpass-captcha-slider-refresh-btn）。

    成功判据（真机 11:03 时间线修正）：等新弹窗 + 题面/底图 src 变化，上限 10s——
    弹窗消失 = 刷新动画进行中（旧弹窗滑出/新弹窗滑入要 2–5s），不是不可用；到期
    src 仍没变才算不可用。找不到按钮退坐标兜底。⊗ 不要点。"""
    try:
        page.locator(REFRESH_BTN_SEL).first.click(timeout=5000)
        _step(res, "captcha refresh button clicked")
    except Exception:  # noqa: BLE001
        try:
            box = page.locator(sel["confirm"]).first.bounding_box()
            if not box:
                _step(res, "captcha refresh button not found (no confirm box)")
                return False
            page.mouse.click(box["x"] + box["width"] - 38,
                             box["y"] + box["height"] + 13)
            _step(res, "captcha refresh clicked (coordinate fallback)")
        except Exception as e:  # noqa: BLE001
            _step(res, f"captcha refresh click failed: {type(e).__name__}")
            return False
    deadline = _now() + timeout_sec
    while _now() < deadline:
        try:
            page.wait_for_timeout(500)
        except Exception:  # noqa: BLE001
            pass
        try:
            tip = page.evaluate(READ_TIP_SRC_JS, sel["tip_img"])
            if tip and tip != info["tipSrc"]:
                return True
            bg = page.evaluate(READ_BG_SRC_JS, sel["bg_img"])
            if bg and bg != info["bgSrc"]:
                return True
        except Exception:  # noqa: BLE001
            pass    # 弹窗滑出中（读不到 src）= 刷新进行中，继续等
    _step(res, "captcha refresh no image change (unavailable)")
    return False


def _wait_popup_stable(page, sel, res, cap_sec=6) -> bool:
    """换图后等弹窗滑入动画结束：根 bounding box 连续 ≥600ms 不变再读几何。

    真机 11:03 时间线：滑入约 0.6s 内 confirm/题面 x 从 219→485，立刻 read_popup
    的 4 点整体偏移（10:59 第二张 0 命中的根因）。"""
    deadline = _now() + cap_sec
    last, stable_since = None, None
    while _now() < deadline:
        try:
            box = page.locator(sel["root"]).first.bounding_box()
        except Exception:  # noqa: BLE001
            box = None
        if box is None:
            stable_since = None
        elif last == box:
            # 静止还需底图加载完成（src 已换但绘制未完成时几何仍会动）
            complete = None
            try:
                complete = page.evaluate(READ_BG_COMPLETE_JS, sel["bg_img"])
            except Exception:  # noqa: BLE001
                complete = None
            if complete is False:
                stable_since = None
            elif stable_since is None:
                stable_since = _now()
            if stable_since is not None and time.time() - stable_since >= 0.6:
                return True
        else:
            stable_since = None
            last = box
        try:
            page.wait_for_timeout(200)
        except Exception:  # noqa: BLE001
            pass
    _step(res, "captcha popup not settled in time")
    return False


def _difficult_image(res) -> bool:
    """难字早转标记（ocr_tip_chars 步骤行）：这张图解不了，值得点 ↻ 换一张。"""
    return any("难字，不点" in s for s in getattr(res, "steps", []))


def _save_refresh_sample(page, settings, index, label, res=None) -> None:
    """换图前把当前这张的收点存档（带 refresh_index；刷新不算失败）。"""
    try:
        from . import captcha_record as CR
        if not CR.captcha_record_enabled(settings):
            return
        outcome = CR.collect_and_save(page, settings, None, auto_ok=True,
                                      source_label=label, refresh_index=index,
                                      machine_clicks=getattr(res, "captcha_machine_clicks", None))
        if outcome.get("status") == "saved":
            _step(None, f"captcha sample saved (refresh_index={index}, {label})")
    except Exception:  # noqa: BLE001
        pass


def try_auto_click(page, res, settings: dict, classifier,
                   engine_factory=None, recorder_install=None) -> bool:
    """captcha 分支入口（调用方保证只跑一次）。True=自动处理完，False=回退人工。

    W-CAP22 真机 12-09：同一张图解不了（难字早转 / 坐标 bad / unconfirmed）→ 点 ↻
    换图再读，上限 tax.captcha_refresh_tries（默认 3，即最多 4 张图）；被拒后的
    refreshed 不点 ↻（税局已换图，直接读新的）。整轮硬上限 tax.captcha_round_timeout_sec
    （默认 200s）。settled 结果记 res.captcha_settle_outcome，图序号记
    res.captcha_refresh_index。
    recorder_install：可选回调，↻ 换图成功后调用——记录器监听挂的遮罩 DOM 会随
    换图重渲染一起被替换（10:45 真机：4 点全落在旧监听外，统计 0 点击），须重装。"""
    tax = settings.get("tax", {})
    if not bool(tax.get("captcha_auto_click", True)):
        return False
    sel = captcha_selectors(settings)
    attempts = max(1, int(tax.get("captcha_auto_max_attempts", 2)))
    refresh_tries = max(0, int(tax.get("captcha_refresh_tries", 3)))
    min_gap = float(tax.get("captcha_min_dist_px", 40))
    round_deadline = time.time() + float(tax.get("captcha_round_timeout_sec", 200))
    settle_outcome = "unconfirmed"
    refresh_index = 0
    try:
        for image_i in range(refresh_tries + 1):
            if image_i:
                if res is not None:
                    res.captcha_refresh_index = image_i
                # 真机 11:03 时间线：换图后弹窗滑动 ~0.6s，立刻读几何 4 点整体偏移
                _wait_popup_stable(page, sel, res)
                try:    # ③ Chief：留痕「点的是哪张图」（tip src 尾巴）
                    _tip_now = page.evaluate(READ_TIP_SRC_JS, sel["tip_img"]) or ""
                    _step(res, f"captcha image ready (tip …{_tip_now[-12:]})")
                except Exception:  # noqa: BLE001
                    pass
            refresh_needed = False
            server_fresh = False     # 被拒后税局已换图：不点 ↻，直接读新的
            for attempt in range(1, attempts + 1):
                if time.time() > round_deadline:
                    _step(res, f"captcha round timeout (image {image_i + 1}, "
                               f"attempt {attempt - 1}), give up")
                    return False
                n_steps = len(getattr(res, "steps", []))
                points, info, art = recognize_points(settings, page, res, sel, attempt,
                                                     engine_factory)
                if points is None:
                    if any("难字，不点" in s for s in getattr(res, "steps", [])[n_steps:]):
                        # 难字早转：这张图解不了 → 点 ↻ 换一张（12-09 真机 4/4 难字全败的出口）
                        refresh_needed = True
                        break
                    return False        # 传输类失败等 → 现有失败路径，不阻塞
                # 复审 F：识别期间底图刷新（bg src 变）→ 本次作废不点
                try:
                    cur = page.evaluate(READ_BG_SRC_JS, sel["bg_img"])
                except Exception:  # noqa: BLE001
                    cur = info["bgSrc"]
                if cur != info["bgSrc"]:
                    _step(res, "captcha bg refreshed during recognize, abort attempt")
                    continue
                # 复审 M：让路——遮罩里已有人工点击，零机器点击
                try:
                    clicks = page.evaluate(READ_CLICKS_JS) or []
                except Exception:  # noqa: BLE001
                    clicks = []
                if any(c.get("inMask", True) for c in clicks):
                    _step(res, "captcha auto yield to human")
                    return False
                ok, why = points_ok(points, info, min_gap)
                if not ok:
                    _step(res, f"captcha recognize bad: {why}")
                    refresh_needed = True   # 坐标 bad：这张图解不了 → 换一张
                    break
                if not click_captcha(page, points, info, res, sel):
                    return False
                outcome = _wait_settled(page, classifier, info, sel, res)
                if outcome == "passed":
                    settle_outcome = "accepted"
                    _step(res, f"state={classifier()} after captcha auto click")
                    return True
                settle_outcome = outcome
                if outcome == "unconfirmed":
                    # 8s 轮询仍 unknown：这张图状态不明 → 点 ↻ 强制换一张
                    refresh_needed = True
                    break
                if attempt >= attempts:
                    # refreshed 且尝试用尽：税局已给新题（未点击过），不点 ↻ 直接读
                    _step(res, f"captcha refreshed after attempt {attempt}, new image ready")
                    server_fresh = True
                    break
                _step(res, f"captcha {outcome} after attempt {attempt}, retry once")
            if refresh_needed:
                _save_refresh_sample(page, settings, refresh_index, "auto-unverified", res)
                if image_i >= refresh_tries:
                    _step(res, f"captcha refresh tries exhausted ({refresh_tries})")
                    return False
                if info is None:                    # 难字早转路径 recognize 未读到 info
                    info = read_popup(page, sel)
                    if info is None:
                        _step(res, "captcha popup gone before refresh")
                        return False
                if not _refresh_image(page, info, sel, res):
                    return False            # 刷新不可用 → 现有失败路径
                # 真机 10:45 教训：换图后遮罩 DOM 被替换，记录器须重装（否则
                # 机器 4 点全在旧监听外，样本统计 0 点击）
                if recorder_install is not None:
                    try:
                        if recorder_install():
                            _step(res, "captcha recorder reinstalled after refresh")
                    except Exception:  # noqa: BLE001
                        pass
                refresh_index += 1
                settle_outcome = "unconfirmed"
            elif server_fresh:
                continue                    # 新图已就绪，直接进入下一张的识别
        return False
    finally:
        if res is not None:
            try:
                res.captcha_settle_outcome = settle_outcome
                res.captcha_refresh_index = refresh_index
            except Exception:  # noqa: BLE001
                pass
