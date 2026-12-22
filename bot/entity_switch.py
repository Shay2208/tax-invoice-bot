# -*- coding: utf-8 -*-
"""W-CAP20 步骤 3 rev2：开票主体身份切换（ensure_entity 单入口）。

调用点：tax_blue.run_blue_invoice 现有 try 块内（open_makeout_page 之前）；
EntitySwitchFailed → waiting_entity，其他异常走已有 failed+截图。

流程（架构师 rev2 契约，2026-12-07）：
0. 选择器逐个查 verified，有 false → WARNING + EntitySwitchFailed("未定标")，零动作
   （放在「已是目标主体直过」之后，单主体不受影响）；
1. URL 不含 /loginb/ → sess.goto_home() 回首页（落 tpass = 会话无效）；
2. 悬停右上角：JS 取 y<140、右侧 40%、文本匹配 ^\\*\\*\\S{1,2}$ 的 span，mouse.move 中心，
   等 span.grBtnTitle 可见 ≤5s（来源 w20_recon.py hover_menu，B1/B2 两次真机命中）；
3. 复核：正文轮询 ≤5s 等全名+税号同时出现；税号没出现 → 悬停读 .tdiv 卡，卡里两者都在才算成功；
4. 弹窗：先等 8s 再判有没有，复用 TaxSession._select_role；
5. 收尾：关多余 /loginb 标签，排除 sess.page。
不做自动切回。本模块只读页面文本 + 点流程内必须的控件；纯替身可测（不碰 9222）。
"""
from __future__ import annotations

import logging
import re
from typing import Any

from . import config as C

log = logging.getLogger(__name__)

_RELOGINB = re.compile(r"etax\.guangdong\.chinatax\.gov\.cn:8443/loginb")
_RETPASS = re.compile(r"tpass\.guangdong\.chinatax\.gov\.cn")

_BODY_TEXT_JS = "() => (document.body && document.body.innerText || '')"

# rev3 B：悬停候选正则（模块常量，JS 从它拼、Python 侧 re 直接测）。
# 真机候选 `**敏`（identity-switch-B1/B2 top_right_candidates）命中；「欢迎您，**敏」「*张敏*」不命中。
HOVER_NAME_RE = r"^\*{1,2}[^*\s]{1,2}$"

# rev2/rev3 第 2 步：右上角姓名候选（文本定位；正则由 HOVER_NAME_RE 经参数传入）
_HOVER_CAND_JS = r"""
(pat_src) => {
  const pat = new RegExp(pat_src);
  const vis = el => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const vw = window.innerWidth;
  const out = [];
  for (const el of document.querySelectorAll('span')) {
    if (!vis(el)) continue;
    const t = (el.textContent || '').trim();
    if (!t || !pat.test(t)) continue;
    const r = el.getBoundingClientRect();
    if (r.y >= 140 || (r.x + r.width) <= vw * 0.60) continue;
    out.push({ t, x: r.x, y: r.y, w: r.width, h: r.height,
               cx: r.x + r.width / 2, cy: r.y + r.height / 2 });
  }
  return out;
}
"""


class EntitySwitchFailed(Exception):
    """身份切换失败（未定标/超时/验证类文本/目标行不存在/切换后仍原主体）。调用方落 waiting_entity。"""

    def __init__(self, reason: str, screenshot: str | None = None, found: str = ""):
        self.reason, self.screenshot, self.found = reason, screenshot, found
        super().__init__(reason)


def current_entity_id(s: dict, body_text: str) -> str | None:
    """当前身份：用配置主体全名去正文匹配 → entity_id（实现上收 config.current_entity_id）。"""
    return C.current_entity_id(s, body_text)


_TAXID_RE = re.compile(r"(?<![0-9A-Za-z])([0-9A-Z]{15,20})(?![0-9A-Za-z])")


def current_person_id(s: dict, table_text: str) -> str | None:
    """R-023：身份切换表文本里的税号集合 → 与各自然人登记的主体税号集合唯一匹配。

    唯一命中一个自然人 → person_id；零命中或多个（二义）→ None（按「操作人不明」处理）。
    不用右上角脱敏姓名（「**敏」）识别：脱敏后重名分不开。"""
    tids = set(_TAXID_RE.findall(table_text or ""))
    if not tids:
        return None
    hit: set[str] = set()
    ents = {}
    for e in s.get("entities") or []:
        if e.get("person_id") and e.get("tax_id"):
            ents.setdefault(str(e["person_id"]), set()).add(str(e["tax_id"]))
    for pid, owned in ents.items():
        if owned & tids:
            hit.add(pid)
    return next(iter(hit)) if len(hit) == 1 else None


def read_current_person_id(sess: Any) -> "str | None":
    """后台标签页开身份切换页读表格文本 → current_person_id（缓存 miss 时才调用，
    一次约 3–5 秒；任何异常返回 None，绝不影响主流程）。选择器 verified:false，
    真机定标后翻开；页面读不到 → None。"""
    try:
        sel = C.load_selectors(sess.settings, "login").get("identity_switch") or {}
        if sel.get("verified"):
            pass          # 定标后翻 true 也不影响本函数逻辑，留作口径提示
        pg = sess._new_background_page()
    except Exception:  # noqa: BLE001
        return None
    try:
        try:
            pg.goto("https://etax.guangdong.chinatax.gov.cn:8443/"
                    "tpass/#/identitySwitch/enterprise", wait_until="domcontentloaded",
                    timeout=15000)
            pg.wait_for_load_state("domcontentloaded", timeout=10000)
        except Exception:  # noqa: BLE001
            return None
        try:
            table_text = pg.locator("table").first.inner_text(timeout=8000)
        except Exception:  # noqa: BLE001
            table_text = ""
        return current_person_id(sess.settings, table_text)
    finally:
        try:
            pg.close()
        except Exception:  # noqa: BLE001
            pass


def ensure_entity(sess: Any, entity: dict, *, allow_switch: bool = True) -> dict:
    """确保税局当前身份 = 申请主体。返回 {"switched": bool, "from": entity_id|None}。

    identity_switch 段缺失或 entity 无 name → 跳过不切换（旧配置兼容）。
    """
    name = str((entity or {}).get("name") or "").strip()
    tax_id = str((entity or {}).get("tax_id") or "").strip()
    if not name:
        return {"switched": False, "reason": "entity 无 name，跳过"}
    try:
        sel = (C.load_selectors(sess.settings, "login").get("identity_switch") or {})
    except C.ConfigError:
        sel = {}
    if not sel:
        log.info("身份切换：login.json 无 identity_switch 段，跳过")
        return {"switched": False, "reason": "identity_switch 未配置"}

    page = sess.page
    body = _home_text(sess, page)
    prev_id = current_entity_id(sess.settings, body)
    if prev_id == entity.get("entity_id"):
        return {"switched": False}

    # W-CAP22 §2.2：on_demand 登录后只核对不切换（用户原话：换账号重新登录，不在页面里切）
    if not allow_switch:
        raise EntitySwitchFailed(
            f"登录主体 ≠ 申请主体（按需登录只核对不切换）：当前 {prev_id or '读不到'}，"
            f"申请 {entity.get('entity_id')}；应退出后按申请主体重新登录",
            screenshot=sess.screenshot("entity-not-switchable"),
            found=str(prev_id or ""))

    # R-022：账号内切换占小时额度（执行切换动作前写一条 switch；已是目标主体不写）
    from . import login_cap as _LC
    _LC.record_attempt(sess.settings, entity, kind="switch", reason="entity_switch")

    # ---- 第 0 步：选择器逐个查 verified（零动作门槛，单主体已在上一步直过） ----
    _check_verified(sel)

    # ---- 第 1 步：不在首页先回首页 ----
    try:
        landing = sess.goto_home()
    except Exception as e:  # noqa: BLE001
        raise _fail(sess, f"回首页失败: {type(e).__name__}: {e}") from e
    if landing == "tpass":
        raise _fail(sess, "回首页落到 tpass 账密页（会话无效）")
    page = sess.page
    # rev3 A：danger 守卫挪到回首页之后（非首页页面查无意义，工作页停 tpass 会误报风控）
    _guard_danger(sess, page, sel, stage="回首页后")

    # rev3 A：回首页后复核——轮询 5s 读正文，已是目标主体 → 直过（切换表只列非当前主体，
    # 不复核会对着空表报「没有税号的行」，重试原样失败不自愈）
    already = _poll_current_entity(sess, page, entity, deadline_s=5)
    if already == entity.get("entity_id"):
        log.info("身份切换：回首页后已是目标主体 %s，直过（零点击）", already)
        return {"switched": False, "reason": "回首页后已是目标主体"}

    # ---- 第 2 步：文本定位悬停右上角姓名 → 悬停卡「身份切换」 ----
    _hover_and_open_switch(sess, page, sel)

    # ---- 切换页：按 tax_id 选行 → 行内「切换」→ 确认框必点 ----
    try:
        page.wait_for_url(_RETPASS, timeout=15000)
        page.wait_for_load_state("domcontentloaded")
        sess.delay(800, 1600)
    except Exception as e:  # noqa: BLE001
        raise _fail(sess, f"未等到身份切换页: {type(e).__name__}") from e

    btn = sel["row_switch_button"]
    try:
        rows = page.locator("tr").filter(has_text=tax_id)
        if rows.count() == 0:
            raise EntitySwitchFailed(
                f"身份切换表里没有税号 {tax_id} 的行（当前账号可能未挂该主体；"
                f"切换表不列当前主体，出现这条先看是不是已经是它）",
                screenshot=sess.screenshot("identity-switch-no-row"))
        rows.first.locator(btn["selector"]).filter(has_text=btn.get("text", "切换")).first.click(timeout=5000)
        page.locator(sel["confirm"]["selector"]).first.click(timeout=5000)
    except EntitySwitchFailed:
        raise
    except Exception as e:  # noqa: BLE001
        raise _fail(sess, f"行内切换/确认失败: {type(e).__name__}: {e}") from e

    # ---- 等回 /loginb/ ----
    wait_back = int(sel.get("wait_back_timeout_sec", 20)) * 1000
    try:
        page.wait_for_url(_RELOGINB, timeout=wait_back)
        page.wait_for_load_state("domcontentloaded")
        sess.delay(600, 1200)
    except Exception as e:  # noqa: BLE001
        raise _fail(sess, f"切换后未回登录后首页（≤{wait_back // 1000}s）: {type(e).__name__}") from e

    # ---- 第 4 步：先等 8s 再判弹窗；复用 TaxSession._select_role ----
    sess.delay(8000, 8000)
    lp = C.load_selectors(sess.settings, "login").get("login_page") or {}
    dlg = page.locator((sel.get("role_dialog") or {}).get("selector") or "div.el-dialog__wrapper") \
        .filter(has_text=(sel.get("role_dialog") or {}).get("title_text") or "身份类型选择")
    if dlg.count() > 0:
        role = C.entity_login_role(sess.settings, entity)   # rev3 小项：主体级 login_role
        err = sess._select_role(lp, res=None, role=role)    # 复用登录流程同一段
        if err:
            raise _fail(sess, f"身份类型选择失败（_select_role → {err}）")

    # ---- 第 3 步：复核——正文轮询 ≤5s 等全名+税号；税号没出现 → 悬停读 .tdiv 卡 ----
    if not _verify_switched(sess, page, sel, name, tax_id):
        raise EntitySwitchFailed(
            "切换后首页未见目标主体（正文与 .tdiv 卡均未同时出现全名+税号）",
            screenshot=sess.screenshot("identity-switch-verify-fail"),
            found=current_entity_id(sess.settings, _home_text(sess, page)) or "")

    # ---- 第 5 步：关多余 /loginb 标签（排除工作页） ----
    _close_extra_home_tabs(sess, sel)
    log.info("身份切换完成：%s → %s", prev_id or "未知", entity.get("entity_id"))
    return {"switched": True, "from": prev_id}


# ---------- 内部步骤 ----------

def _check_verified(sel: dict) -> None:
    """rev2 第 0 步：流程用到的选择器逐个查 verified，有 false → WARNING + 拒切零动作。"""
    required = ["hover_name", "menu_identity", "row_switch_button", "confirm",
                "role_dialog", "role_option", "role_confirm", "hover_card"]
    for key in required:
        item = sel.get(key)
        if not item:
            raise _unchecked(key, "缺项")
        if not item.get("verified"):
            raise _unchecked(key, "verified=false")


def _unchecked(key: str, why: str) -> EntitySwitchFailed:
    log.warning("身份切换拒绝：identity_switch.%s %s（未定标项不允许盲切，请先 scout 定标）", key, why)
    return EntitySwitchFailed(f"identity_switch.{key} 未定标（{why}）")


def _home_text(sess: Any, page: Any) -> str:
    try:
        return str(page.evaluate(_BODY_TEXT_JS) or "")
    except Exception:  # noqa: BLE001
        return ""


def _poll_current_entity(sess: Any, page: Any, entity: dict, deadline_s: int = 5) -> str | None:
    """rev3 A：回首页后轮询读正文 → current_entity_id；到点没读到返回 None。"""
    poll_ms = 500
    for _ in range(max(1, int(deadline_s * 1000 / poll_ms))):
        cid = current_entity_id(sess.settings, _home_text(sess, page))
        if cid:
            return cid
        try:
            page.wait_for_timeout(poll_ms)
        except Exception:  # noqa: BLE001
            break
    return None


def _hover_and_open_switch(sess: Any, page: Any, sel: dict) -> None:
    """rev2 第 2 步：文本定位右上角脱敏姓名 span → mouse.move 中心 → 等 grBtnTitle 可见 → 点。"""
    menu = sel["menu_identity"]
    try:
        cands = page.evaluate(_HOVER_CAND_JS, HOVER_NAME_RE) or []
        if not cands:
            raise RuntimeError(f"右上角未找到脱敏姓名候选（正则 {HOVER_NAME_RE}）")
        tgt = cands[0]
        mouse = getattr(page, "mouse", None)
        if mouse is None:
            raise RuntimeError("page.mouse 不可用")
        mouse.move(tgt["cx"], tgt["cy"])
        page.wait_for_timeout(600)
        mouse.move(tgt["cx"] + 4, tgt["cy"] + 4)   # 微移触发悬停事件（recon 同款）
        page.wait_for_timeout(1400)
        gr = page.locator(menu["selector"]).filter(has_text=menu.get("text", "身份切换"))
        gr.first.wait_for(state="visible", timeout=5000)
        gr.first.click(timeout=5000)
    except EntitySwitchFailed:
        raise
    except Exception as e:  # noqa: BLE001
        raise _fail(sess, f"悬停/点身份切换入口失败: {type(e).__name__}: {e}") from e


def _verify_switched(sess: Any, page: Any, sel: dict, name: str, tax_id: str,
                     deadline_s: int = 5) -> bool:
    """rev2 第 3 步：正文轮询等全名+税号；税号没出现 → 悬停读 .tdiv 卡复核。"""
    poll_ms = 500
    for _ in range(int(deadline_s * 1000 / poll_ms)):
        body = _home_text(sess, page)
        if name in body and tax_id in body:
            return True
        page.wait_for_timeout(poll_ms)
    # 正文没有税号 → 悬停右上角读 .tdiv 卡
    card_sel = (sel.get("hover_card") or {}).get("selector") or ".tdiv"
    try:
        cands = page.evaluate(_HOVER_CAND_JS, HOVER_NAME_RE) or []
        if cands:
            mouse = getattr(page, "mouse", None)
            tgt = cands[0]
            if mouse is not None:
                mouse.move(tgt["cx"], tgt["cy"])
                page.wait_for_timeout(1000)
        card = page.locator(card_sel).first
        card.wait_for(state="visible", timeout=3000)
        text = str(card.inner_text() or "")
        return bool(name in text and tax_id in text)
    except Exception:  # noqa: BLE001
        return False


def _guard_danger(sess: Any, page: Any, sel: dict, *, stage: str) -> None:
    """正文出现验证码/短信/滑块类文本 → 截图 + 立即停（绝不停手硬闯）。
    rev2：这组词是侦察验证过首页正文零命中的。"""
    danger = [t for t in (sel.get("danger_texts") or []) if t]
    if not danger:
        return
    text = _home_text(sess, page)
    for t in danger:
        if t in text:
            raise EntitySwitchFailed(
                f"{stage}页面出现「{t}」类风控特征，停止身份切换（需人工处理）",
                screenshot=sess.screenshot("identity-switch-danger"), found=t)


def _close_extra_home_tabs(sess: Any, sel: dict) -> None:
    """rev2 第 5 步：关多余的 /loginb 首页标签，排除工作页 sess.page。"""
    ctx = getattr(sess, "ctx", None)
    if ctx is None:
        return
    pat = re.compile(sel.get("home_url_pat") or r"/loginb")
    work = getattr(sess, "page", None)
    try:
        pages = [p for p in ctx.pages if p is not work and pat.search(p.url or "")]
    except Exception:  # noqa: BLE001
        return
    for p in pages:
        try:
            p.close()
            log.info("身份切换：已关多余首页标签")
        except Exception:  # noqa: BLE001
            pass


def _fail(sess: Any, reason: str) -> EntitySwitchFailed:
    shot = None
    try:
        shot = sess.screenshot("identity-switch-failed")
    except Exception:  # noqa: BLE001
        pass
    log.warning("身份切换失败: %s", reason)
    return EntitySwitchFailed(reason, screenshot=shot)
