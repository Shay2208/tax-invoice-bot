"""电子税务局会话：每主体独立持久化 profile；登录 = 账密自动填 + 滑块自动拖 + 验证码接力。

红线（见方案 §2）：
  - 非 headless，窗口可见；去掉 enable-automation 特征；操作间随机延时。
  - 本模块只负责"进入登录态"与"勘察(scout)"，不点任何开票提交按钮。
"""
from __future__ import annotations

import json
import logging
import random
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from playwright.sync_api import BrowserContext, Page, Playwright, TimeoutError as PWTimeout, sync_playwright

from . import config as C
from . import secrets
from . import captcha_record
from .code_relay import CodeProvider

log = logging.getLogger(__name__)

LAUNCH_ARGS = [
    "--disable-blink-features=AutomationControlled",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-infobars",
]


class LoginError(Exception):
    pass


class SelectorNotFound(Exception):
    pass


@dataclass
class LoginResult:
    ok: bool
    reason: str
    steps: list[str] = field(default_factory=list)
    sms_requested: bool = False
    face_scan: bool = False
    screenshot: str | None = None
    sms_remaining: int | None = None     # W-CAP22 步骤1：税局「还剩余 N 次」
    assist_stopped: bool = False         # W-HUMAN1：人工辅助点选通过，停在短信步之前


# W-CAP22 步骤1：每自然人「验证码错误」小时窗计数与冷却（进程内；键 = person_id 或 entity_id）
_SMS_WRONG_AT: dict[str, list[float]] = {}
_SMS_COOLDOWN_UNTIL: dict[str, float] = {}
SMS_COOLDOWN_SEC = 3600


def _sms_key(entity: dict | None) -> str:
    return str((entity or {}).get("person_id") or (entity or {}).get("entity_id") or "?")


def sms_cooldown_left(entity: dict | None, now: float | None = None) -> float:
    """该自然人验证码错误冷却剩余秒数（0 = 不在冷却）。"""
    import time as _t
    until = _SMS_COOLDOWN_UNTIL.get(_sms_key(entity), 0)
    return max(0.0, until - (now if now is not None else _t.time()))


def record_sms_wrong(entity: dict | None, *, max_per_hour: int, now: float | None = None) -> bool:
    """记一次验证码错误；返回 True = 已超小时上限并触发 60 分钟冷却（告警由调用方发）。"""
    import time as _t
    now = now if now is not None else _t.time()
    k = _sms_key(entity)
    window = [t for t in _SMS_WRONG_AT.get(k, []) if now - t < 3600]
    window.append(now)
    _SMS_WRONG_AT[k] = window
    if len(window) > max_per_hour:
        _SMS_COOLDOWN_UNTIL[k] = now + SMS_COOLDOWN_SEC
        return True
    return False


# W-CAP22 4b：每自然人「登录失败」小时窗计数与冷却（与验证码错误冷却同一模式）
_LOGIN_FAIL_AT: dict[str, list[float]] = {}
_LOGIN_COOLDOWN_UNTIL: dict[str, float] = {}


def login_cooldown_left(entity: dict | None, now: float | None = None) -> float:
    """该自然人登录失败冷却剩余秒数（0 = 不在冷却，可发起自动登录/试探）。"""
    import time as _t
    until = _LOGIN_COOLDOWN_UNTIL.get(_sms_key(entity), 0)
    return max(0.0, until - (now if now is not None else _t.time()))


def record_login_fail(entity: dict | None, *, max_per_hour: int, now: float | None = None) -> bool:
    """记一次登录失败；True = 本次触发进入 60 分钟冷却（已在冷却中的重复失败不重复告警）。"""
    import time as _t
    now = now if now is not None else _t.time()
    k = _sms_key(entity)
    was_cooling = now < _LOGIN_COOLDOWN_UNTIL.get(k, 0)
    window = [t for t in _LOGIN_FAIL_AT.get(k, []) if now - t < 3600]
    window.append(now)
    _LOGIN_FAIL_AT[k] = window
    if len(window) > max_per_hour:
        _LOGIN_COOLDOWN_UNTIL[k] = now + SMS_COOLDOWN_SEC
        return not was_cooling
    return False


class ProfileLocked(LoginError):
    """该主体的浏览器 profile 正被另一个进程/窗口占用（WP6）。"""


# ---------- profile 锁（WP6） ----------
# 同一 profile 只能被一个进程打开，否则 Playwright 抛原始异常、无从判断。
# 锁文件放 data/browser-profile/<entity>.lock，内容写 pid；持有者退出时删。
def _lock_path(settings: dict, entity_id: str) -> Path:
    return C.data_dir(settings) / "browser-profile" / f"{entity_id}.lock"


def read_profile_lock(settings: dict, entity_id: str) -> dict | None:
    """读锁文件；不存在/损坏返回 None。返回 {"pid": int|None, "raw": str}。"""
    p = _lock_path(settings, entity_id)
    try:
        if not p.exists():
            return None
        raw = p.read_text(encoding="utf-8").strip()
    except Exception:  # noqa: BLE001
        return None
    pid = None
    try:
        pid = int(raw.split()[0])
    except Exception:  # noqa: BLE001
        pass
    return {"pid": pid, "raw": raw}


def _pid_alive_windows(pid: int) -> bool:
    """Windows 下的非破坏性 pid 探测（**绝不能用 os.kill**）。

    为什么不能用 os.kill（勘误后的准确表述）：
    Windows 上 `signal.CTRL_C_EVENT == 0`，而 Python 的 `os.kill(pid, sig)` 在 Windows
    走的是 `GenerateConsoleCtrlEvent(sig, pid)` —— `os.kill(pid, 0)` 等于
    `GenerateConsoleCtrlEvent(CTRL_C_EVENT, pid)`，即**给目标进程组/共享控制台发 Ctrl+C**。

    实测（本机 Python 3.12.13，两个独立环境一致）：它**不会**杀掉目标进程，
    但会向共享控制台投递 Ctrl+C，导致同控制台的父 shell / pytest 被中断。
    这正是历史上"逐条跑 rc=0 假绿 / 一次跑多条被随机打断"的来源。

    结论不变：`os.kill(pid, 0)` 在 Windows **不是**存在性探测（语义是发控制台事件，
    且随 Python 版本实现可能变化），绝不可用于探测；改用 OpenProcess + GetExitCodeProcess：
      - OpenProcess 拿到非零句柄 → 用 GetExitCodeProcess 看是否 STILL_ACTIVE(259)
      - OpenProcess 返回 0 → 看 GetLastError：87(参数错误/不存在) → 死；5(拒绝访问) → 活（存在但不属于我们）
    """
    import ctypes
    from ctypes import wintypes

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259
    ERROR_INVALID_PARAMETER = 87
    ERROR_ACCESS_DENIED = 5

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        err = ctypes.get_last_error()
        if err == ERROR_ACCESS_DENIED:
            return True          # 进程存在，只是我们没有查询权限
        if err == ERROR_INVALID_PARAMETER:
            return False         # pid 不存在
        # 其他错误：判不了 → 保守当活着（宁可提示占用，也不要抢同一个 profile）
        return True
    try:
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return True          # 查不出来，保守
        return code.value == STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _pid_alive(pid: int | None) -> bool:
    """pid 还活着吗？判不了就当活着（保守：宁可提示占用，也不要和另一个进程抢同一个 profile）。

    平台差异（重要，别再"统一"回去）：
    - Windows：必须用 OpenProcess 探测。`os.kill(pid, 0)` 在 Windows 上等价于
      `GenerateConsoleCtrlEvent(CTRL_C_EVENT, pid)`（因为 `signal.CTRL_C_EVENT == 0`），
      即给目标进程组/共享控制台**发 Ctrl+C**，不是存在性探测；实测不杀目标进程，
      但会打断同控制台的 shell/pytest。绝不可用于探测。
    - POSIX：`os.kill(pid, 0)` 才是标准的非破坏性存在性检查。
    """
    if not pid:
        return True
    if sys.platform == "win32":
        try:
            return _pid_alive_windows(int(pid))
        except Exception:  # noqa: BLE001
            return True          # 探测手段本身失败 → 保守当活着
    try:
        import os
        os.kill(int(pid), 0)
        return True
    except PermissionError:
        return True          # 进程存在但不属于我们
    except ProcessLookupError:
        return False         # POSIX：进程不存在
    except Exception:  # noqa: BLE001
        return True


def acquire_profile_lock(settings: dict, entity_id: str) -> Path:
    """取得 profile 锁。已被**活进程**持有 → 抛 ProfileLocked；陈旧锁自动接管。"""
    p = _lock_path(settings, entity_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    held = read_profile_lock(settings, entity_id)
    if held:
        if _pid_alive(held["pid"]):
            raise ProfileLocked(
                f"主体 {entity_id} 的浏览器 profile 正被另一个进程/窗口占用"
                f"（锁 {p}，pid={held['pid']}）。\n"
                f"请先关掉那个窗口/进程，或配置 tax.cdp_port 用 CDP 接管已开的 Edge。"
            )
        log.warning("接管陈旧 profile 锁 %s（pid=%s 已不存在）", p, held["pid"])
    import os
    p.write_text(str(os.getpid()), encoding="utf-8")
    return p


def release_profile_lock(settings: dict, entity_id: str) -> None:
    """释放锁（只删自己的：pid 对得上才删，避免误删别人的锁）。"""
    p = _lock_path(settings, entity_id)
    held = read_profile_lock(settings, entity_id)
    import os
    if held and held["pid"] not in (None, os.getpid()):
        return
    try:
        p.unlink(missing_ok=True)
    except Exception as e:  # noqa: BLE001
        log.warning("释放 profile 锁失败 %s: %s", p, e)


class LogoutFailed(Exception):
    """退出登录复核不过（W-CAP22 §2.4 L7 尽头）：调用方群告警 + 记 logout_fail，不改台账状态。"""

    def __init__(self, reason: str, screenshot: str | None = None):
        self.reason, self.screenshot = reason, screenshot
        super().__init__(reason)


class TaxSession:
    def __init__(self, settings: dict, entity: dict, headless: bool | None = None):
        self.settings = settings
        self.entity = entity
        self.tax = settings["tax"]
        self.sel: dict = C.load_selectors(settings, "login")
        self.headless = self.tax["headless"] if headless is None else headless
        self.profile_dir = C.profile_dir(settings, entity["entity_id"])
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self._pw: Playwright | None = None
        self.ctx: BrowserContext | None = None
        self.page: Page | None = None
        self._last_screenshot: str | None = None
        # WP6：CDP 附着模式下浏览器是用户的窗口，退出时不能关
        self.attached_via_cdp: bool = False
        self._browser = None            # connect_over_cdp 返回的 Browser（CDP 模式）
        self._lock_held: bool = False
        # 需要人接力（点选/人脸）时的外部通知钩子：notify(text, screenshot_path|None)。listener 用来发飞书。
        self.notify: Callable[[str, "str | None"], None] | None = None

    def _human(self, text: str, screenshot: str | None = None) -> None:
        print(text, file=sys.stderr)
        if self.notify:
            try:
                self.notify(text, screenshot)
            except Exception as e:  # noqa: BLE001
                log.warning("notify 钩子失败: %s", e)

    # ---------- 生命周期 ----------
    def start(self) -> "TaxSession":
        cdp = str(self.tax.get("cdp_port") or "").strip()
        use_cdp = bool(cdp) and cdp != "0"
        # 先拿 profile 锁再启动 Playwright：反过来的话，锁冲突时 _pw 已经起来却没机会 stop，
        # 会泄漏一个 Playwright 驱动进程/连接（WP6 单测抓到过：两条测试连跑必卡）。
        if not use_cdp:
            acquire_profile_lock(self.settings, self.entity["entity_id"])
            self._lock_held = True
        try:
            self._pw = sync_playwright().start()
        except Exception:
            if self._lock_held:
                release_profile_lock(self.settings, self.entity["entity_id"])
                self._lock_held = False
            raise
        if use_cdp:
            # CDP 接管：附着到用户已开的 Edge，不 launch、不占 profile 锁
            try:
                browser = self._pw.chromium.connect_over_cdp(f"http://127.0.0.1:{cdp}")
            except Exception as e:  # noqa: BLE001
                self.stop()          # 清掉刚起的 _pw，避免泄漏
                raise LoginError(
                    f"CDP 附着失败（tax.cdp_port={cdp}）: {e}\n"
                    f"请确认 Edge 以 --remote-debugging-port={cdp} --user-data-dir=<独立目录> 启动"
                    f"（Edge/Chrome 136+ 禁止对默认 profile 开远程调试）。"
                ) from e
            # connect_over_cdp 返回的是 **Browser** 不是 BrowserContext（WP6 首次真跑踩坑）；
            # 工作上下文取 contexts[0]，没有才新建。
            self._browser = browser
            self.ctx = browser.contexts[0] if browser.contexts else browser.new_context()
            self.attached_via_cdp = True
            self.ctx.set_default_timeout(15000)
            self.page = self._pick_tax_page(self.ctx)
            log.info("已通过 CDP 附着到已开的浏览器（端口 %s），退出时不会关闭它", cdp)
            return self

        common: dict[str, Any] = dict(
            user_data_dir=str(self.profile_dir),
            headless=self.headless,
            args=LAUNCH_ARGS,
            ignore_default_args=["--enable-automation"],
            viewport=self.tax["viewport"],
            locale=self.tax["locale"],
            timezone_id="Asia/Shanghai",
        )
        channel = (self.tax.get("browser_channel") or "").strip()
        if channel and channel != "bundled":
            common["channel"] = channel
        try:
            self.ctx = self._pw.chromium.launch_persistent_context(**common)
        except Exception as e:  # noqa: BLE001
            release_profile_lock(self.settings, self.entity["entity_id"])
            self._lock_held = False
            raise LoginError(
                f"浏览器启动失败（channel={channel or 'bundled'}）: {e}\n"
                f"可在 settings.yaml tax.browser_channel 改为 msedge / chrome / bundled。"
            ) from e
        self.ctx.set_default_timeout(15000)
        self.page = self.ctx.pages[0] if self.ctx.pages else self.ctx.new_page()
        return self

    def _pick_tax_page(self, ctx):
        """CDP 附着后选工作页（WP6 首次真跑踩坑：不能盲取 pages[0]）。

        用户浏览器里混着扩展页/其他标签页。优先选 URL 含 "chinatax" 的税局页；
        没有就取最后一个普通页；pages 为空才 new_page 并导航到门户。
        """
        pages = list(ctx.pages or [])
        for pg in pages:
            if "chinatax" in (pg.url or ""):
                log.info("CDP 复用已打开的税局页: %s", (pg.url or "")[:90])
                return pg
        if pages:
            pg = pages[-1]
            log.info("CDP 未找到税局页，取最后一个 page: %s", (pg.url or "")[:90])
            return pg
        pg = ctx.new_page()
        try:
            pg.goto(self.tax["portal_url"], wait_until="domcontentloaded")
            log.info("CDP 浏览器无任何 page，已新开并导航到税局门户")
        except Exception as e:  # noqa: BLE001   导航失败不致命，交给后续登录流程报错
            log.warning("CDP 新开 page 导航门户失败: %s", e)
        return pg

    def stop(self) -> None:
        try:
            # CDP 接管的浏览器是用户的窗口，绝不能关（只断开连接）。
            # 对 connect_over_cdp 的 browser 调 close() 会清掉它创建的 context，可能误伤——
            # 所以 CDP 模式下 ctx.close 和 browser.close 都不碰，只靠 _pw.stop 断开连接。
            if self.ctx and not self.attached_via_cdp:
                self.ctx.close()
        finally:
            if self._pw:
                self._pw.stop()
            if self._lock_held:
                release_profile_lock(self.settings, self.entity["entity_id"])
                self._lock_held = False
            self.ctx = self.page = self._pw = self._browser = None

    def __enter__(self) -> "TaxSession":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()

    # ---------- 工具 ----------
    def delay(self, lo: int | None = None, hi: int | None = None) -> None:
        lo = self.tax["min_action_delay_ms"] if lo is None else lo
        hi = self.tax["max_action_delay_ms"] if hi is None else hi
        self.page.wait_for_timeout(random.randint(int(lo), int(hi)))

    def screenshot(self, name: str, *, full_page: bool = True) -> str | None:
        """截屏（W5c：full_page 可控）。注意页面滚动在内层容器时 full_page 等于可视区。

        W-SS1：截图失败（含 Playwright TimeoutError，fonts loaded 后卡死实测）一律
        返回 None + log.warning，绝不向上抛——10:11 login 超时分支的干净失败结果
        曾被截图超时吞成 traceback。所有调用点受益。"""
        try:
            C.ensure_dirs(self.settings)
            out = C.scout_dir(self.settings) / f"{datetime.now():%Y%m%d-%H%M%S}-{name}.png"
            self.page.screenshot(path=str(out), full_page=full_page, timeout=5000)
            self._last_screenshot = str(out)
            return str(out)
        except Exception as e:  # noqa: BLE001
            log.warning("截图失败（%s）: %s", name, type(e).__name__)
            return None

    @staticmethod
    def _vis(loc) -> bool:
        try:
            return loc.first.is_visible()
        except Exception:  # noqa: BLE001
            return False

    # ---------- 登录态 ----------
    def _login_entry(self, page=None):
        """首页 '登录' 入口 locator。实测是 TDesign header 里的 <span>登录</span>（非 button/a），
        所以用 JSON selector（含 span）过滤精确文本，取最内层元素点击；兜底 role=button。
        page 可传入替代页（保活探测判临时页，D-R6-2），缺省用工作页。"""
        page = page or self.page
        home = self.sel["home"]["login_button"]
        text = re.escape(home["text"].strip())
        loc = page.locator(home.get("selector") or "button, a, span").filter(has_text=re.compile(rf"^\s*{text}\s*$"))
        if loc.count():
            return loc.last
        return page.get_by_role("button", name=home["text"], exact=True).first

    def is_logged_in(self, page=None) -> bool:
        """主判据：在 etax 域、不在 tpass 域、且首页无 '登录' 入口 → 已登录。
        logged_in_indicators.any_text 只是辅助（verified=false，不作硬条件，否则人工登录后轮询永远检测不到）。
        page 可传入替代页（保活探测在独立临时标签页上判，D-R6-2），缺省用工作页。"""
        page = page or self.page
        url = page.url
        home = self.sel["home"]
        if home["url_pattern"] not in url:
            return False
        if self.sel["login_page"]["url_pattern"] in url:
            return False
        # 首页 '登录' 入口可见 → 未登录
        try:
            if self._vis(self._login_entry(page)):
                return False
            link = page.get_by_text(home["login_button"]["text"], exact=True)
            if self._vis(link):
                return False
        except Exception:  # noqa: BLE001
            pass
        for t in self.sel.get("logged_in_indicators", {}).get("any_text", []):
            if self._vis(page.get_by_text(t, exact=False)):
                return True
        # 页面需已渲染出内容（避免刚跳转、入口还没画出来的瞬间误判为已登录）
        try:
            return bool(page.evaluate("() => (document.body && document.body.innerText || '').trim().length > 50"))
        except Exception:  # noqa: BLE001
            return False

    def goto_portal(self) -> None:
        self.page.goto(self.tax["portal_url"], wait_until="domcontentloaded")
        self.delay(600, 1500)

    def probe_logged_in_fresh_page(self) -> "bool | None":
        """保活探测专用（D-R6-2，判据 D-R6-4 修正）：在**独立临时标签页**判登录态，
        不导航、不关用户已有标签。返回 True=在线 / False=掉线 / None=无法判断。

        背景：CDP 附着共享浏览器时，工作页可能停在票面页（dppt 域）；而门户 `/` 是
        公开首页，有会话也永远显示「登录」入口。所以判据与 ensure_logged_in 相同：
        临时页点「登录」→ 落 /loginb/ = 在线；落 tpass = 掉线（绝不填账密）；超时/异常
        = 无法判断。仅 CDP 附着模式有意义；非 CDP 会话由调用方走 is_logged_in() 原路径。
        """
        if not (self.attached_via_cdp and self.ctx):
            raise RuntimeError("probe_logged_in_fresh_page 仅用于 CDP 附着模式")
        # D-R6-4（2026-12-02 真机教训）：门户 `/` 是公开首页，有会话也永远显示「登录」
        # 入口（cdp-probe-portal-watch.json）——在 `/` 上调 is_logged_in 永远 False。
        # 正确判据与 ensure_logged_in 相同：临时页上点「登录」入口，等两个落点之一——
        # etax/loginb → 会话有效（True）；tpass 账密页 → 会话无效（False，绝不填账密）；
        # 超时/异常 → None（无法判断，不是 False）。
        old_page = self.page   # dismiss_notice/_login_entry/is_logged_in 都绑 self.page，探测期间换到临时页
        self.last_probe_entity = ""   # W-CAP20 步骤 3：每次探测重置，尽力读，读不到留空（不影响判定）
        pg = self._new_background_page()
        try:
            self.page = pg
            # W-1212②：开票/复核进行中共享浏览器压力大，12-03 12:22 探测临时页 goto
            # 15s 超时一次——探测 timeout 提到 30s（等不到 → None，无害）
            pg.goto(self.tax["portal_url"], wait_until="domcontentloaded", timeout=30000)
            pg.wait_for_load_state("load")   # D-R6-2b：「登录」入口未必立即渲染，沉降后再点
            self.delay(600, 1500)
            self.dismiss_notice()
            try:
                self._login_entry().first.click()
            except Exception as e:  # noqa: BLE001
                log.warning("保活探测：门户页点不了登录入口: %s", e)
                return None
            settle_sec = int(self.tax.get("portal_settle_timeout_sec", 30))
            try:
                pg.wait_for_url(
                    re.compile(r"tpass\.guangdong\.chinatax\.gov\.cn|etax\.guangdong\.chinatax\.gov\.cn:8443/loginb"),
                    timeout=settle_sec * 1000)
            except Exception as e:  # noqa: BLE001
                log.warning("保活探测：点登录后两个落点都没等到（无法判断）: %s", e)
                return None
            # D-W6：统一登录 SSO 活着时可能**短暂经过 tpass 再自动跳回 /loginb**（12-03
            # 真机 ~2.2s）——落 tpass 后再等 ≤8s 看是否跳走，别急着判掉线。
            if "tpass." in (pg.url or ""):
                try:
                    pg.wait_for_url(
                        re.compile(r"etax\.guangdong\.chinatax\.gov\.cn:8443/loginb"), timeout=8000)
                except Exception:  # noqa: BLE001
                    pass
            if "tpass." in (pg.url or ""):
                return False   # 等了仍在账密页 = 会话真无效；探测绝不填账密、绝不提交
            # W-CAP20 步骤 3：落 /loginb/ 后尽力读当前主体全名（保活 INFO「当前身份=」用）；
            # 读不到写空，不影响在线判定
            try:
                self.last_probe_entity = str(self._read_probe_entity(pg) or "")
            except Exception:  # noqa: BLE001
                self.last_probe_entity = ""
            return bool(self.is_logged_in())   # 落 /loginb/ → 在无登录入口的登录后首页复核
        finally:
            # W-KEEP1：留落点（去 query/fragment）供保活 INFO 对账
            self.last_probe_landed_url = re.sub(r"[?#].*$", "", pg.url or "")
            self.page = old_page
            try:
                pg.close()
            except Exception:  # noqa: BLE001   关临时页失败不影响判定结果
                pass

    def _read_probe_entity(self, pg) -> str:
        """W-CAP20 rev2：/loginb/ 首页尽力读当前身份（用配置主体全名匹配 → entity_id）。
        匹配不到返回空（保活 INFO 写「未知」）。零点击只读。"""
        try:
            text = str(pg.evaluate("() => (document.body && document.body.innerText || '')") or "")
        except Exception:  # noqa: BLE001
            return ""
        return str(C.current_entity_id(self.settings, text) or "")

    def _new_background_page(self):
        """W-CAP18③ 顺手项①（用户 12:11 反馈：探测每 5 分钟把窗口切前台）：
        ctx.new_page() 在 CDP 附着模式会把新标签切前台、抢走用户窗口焦点。
        改用 CDP Target.createTarget(background:true) 建后台标签，Playwright 自动
        附着后从 ctx.pages 里按 targetId 找到它；失败回退 new_page（旧行为，能用
        只是抢焦点）。CDP Target.closeTarget 在 finally 的 pg.close() 之外兜底关。"""
        if not (self.attached_via_cdp and self.ctx):
            return self.ctx.new_page()
        bg = {"cdp": None, "tid": None}
        try:
            cdp = self.ctx.new_cdp_session(self.page)
            r = cdp.send("Target.createTarget", {"url": "about:blank", "background": True})
            tid = r.get("targetId")
            if not tid:
                raise RuntimeError("createTarget 无 targetId")
            bg["cdp"], bg["tid"] = cdp, tid   # 先登记：未附着也要能在 except 里清靶
            pg = None
            for _ in range(50):          # Playwright 自动附着有延迟，轮询 5s
                for p in self.ctx.pages:
                    try:
                        info = self.ctx.new_cdp_session(p).send("Target.getTargetInfo")
                    except Exception:  # noqa: BLE001   页面可能正在关
                        continue
                    if info.get("targetInfo", {}).get("targetId") == tid:
                        pg = p
                        break
                if pg is not None:
                    break
                time.sleep(0.1)
            if pg is None:
                raise RuntimeError("后台标签未被 Playwright 附着")
            # 双保险收尾：pg.close() 失败时用 CDP 关（防后台标签残留）
            orig_close = pg.close

            def _close_also_target():
                try:
                    orig_close()
                finally:
                    try:
                        cdp.send("Target.closeTarget", {"targetId": tid})
                    except Exception:  # noqa: BLE001
                        pass
            pg.close = _close_also_target
            return pg
        except Exception as e:  # noqa: BLE001
            log.warning("后台标签创建失败，回退 new_page（可能抢一次焦点）: %s", e)
            # 已建未附着的后台靶要清掉
            if bg["cdp"] and bg["tid"]:
                try:
                    bg["cdp"].send("Target.closeTarget", {"targetId": bg["tid"]})
                except Exception:  # noqa: BLE001
                    pass
            return self.ctx.new_page()

    def dismiss_notice(self) -> bool:
        """关平台公告弹窗。门户首页是 TDesign 弹窗（div.notice.clearfix > div.mask.show），
        关闭按钮文本/位置未固化 → 多策略：文本 → TDesign 关闭选择器 → Escape → 兜底 JS 移除遮罩。
        首次遇到会把弹窗 DOM 存到 data/scout/notice-modal.dom.json 供固化。"""
        page = self.page
        sel = self.sel["login_page"]["notice_modal"]["selector"]
        candidates = [
            page.locator(sel),                               # text=我知道了
            page.locator(".t-dialog__close, .t-dialog .t-icon-close, .t-dialog__header-close"),
            page.locator(".t-dialog__footer button").last,   # 通常为 知道了/确定
        ]
        for loc in candidates:
            try:
                if self._vis(loc):
                    loc.first.click(timeout=3000)
                    self.delay(400, 900)
                    if not self._mask_present():
                        return True
            except Exception:  # noqa: BLE001
                continue
        if not self._mask_present():
            return False
        # 兜底：Escape
        try:
            page.keyboard.press("Escape"); self.delay(400, 900)
            if not self._mask_present():
                return True
        except Exception:  # noqa: BLE001
            pass
        # 最后兜底：JS 直接移除遮罩与弹窗（内容已渲染，仅去 UI 阻挡），并留档 DOM
        try:
            self._dump_once("notice-modal", """
                () => { const m = document.querySelector('div.mask.show'); if (!m) return null;
                        const root = m.closest('.t-dialog') || m.parentElement; return root ? root.outerHTML.slice(0, 20000) : null; }""")
            page.evaluate("""() => { document.querySelectorAll('div.mask.show').forEach(m => {
                  const d = m.closest('.t-dialog__ctx, .t-dialog, .t-popup'); (d || m).remove(); });
                document.querySelectorAll('.t-dialog__ctx, .t-dialog').forEach(d => d.remove()); }""")
            self.delay(300, 600)
            return not self._mask_present()
        except Exception:  # noqa: BLE001
            return False

    def _mask_present(self) -> bool:
        try:
            return self.page.evaluate("() => [...document.querySelectorAll('div.mask.show, .t-dialog__ctx .t-dialog')].some(e => e.getBoundingClientRect().width > 0)")  # type: ignore[no-any-return]
        except Exception:  # noqa: BLE001
            return False

    def _dump_once(self, name: str, js: str, arg: object = None) -> None:
        """一次性 DOM 留档（已存在则跳过），用于固化未勘察过的控件。arg 非空时作为 evaluate 的入参。"""
        try:
            C.ensure_dirs(self.settings)
            p = C.scout_dir(self.settings) / f"{name}.dom.json"
            if p.exists():
                return
            out = self.page.evaluate(js, arg) if arg is not None else self.page.evaluate(js)
            if out:
                p.write_text(json.dumps(out, ensure_ascii=False, indent=1) if not isinstance(out, str) else out, encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass

    # ---------- 登录流程（方案 4.1） ----------
    # W-CAP6 D：短信步留档——#tpass-captcha 已不在 DOM，回退 body 只会截到 SVG 雪碧图
    # （14:59 实证 0 控件）。改为：验证码输入框向上 4 层容器 outerHTML + 全页可见 button 清单。
    SMS_STEP_DUMP_JS = """
() => {
  const box = document.querySelector('input[placeholder*="验证码"]');
  let node = box, html = '';
  for (let i = 0; i < 4 && node; i++) { html = node.outerHTML.slice(0, 100000) + html; node = node.parentElement; }
  const buttons = [...document.querySelectorAll('button')]
    .filter(b => { const r = b.getBoundingClientRect(); return r.width > 0 && r.height > 0; })
    .map(b => ({ text: (b.innerText || '').trim().slice(0, 30), cls: (b.className || '').toString().slice(0, 80) }));
  return { input_ancestors_html: html, visible_buttons: buttons };
}
"""
    SMS_ERROR_DUMP_JS = (
        "(kw) => { const els = [...document.querySelectorAll('*')]"
        ".filter(e => e.children.length === 0 && (e.textContent || '').includes(kw));"
        " const el = els[0]; return el ? el.outerHTML.slice(0, 20000) : null; }"
    )

    # W-CAP6 rev2（架构师建议采纳）：错误提示判别不再走 get_by_text 定位器
    # （真实页匹配数不定、隐藏模板会干扰；替身页也无从模拟），改为一次取整页
    # inner_text("body")，在 Python 侧用预编译正则搜——命中即提示、不命中即 None，
    # 模式对象按 pattern 源缓存，只编译一次。
    _ERROR_PAT_CACHE: dict[str, "re.Pattern[str]"] = {}

    def _find_sms_error_hint(self, lp) -> str | None:
        """W-CAP6 rev2：正则匹配「码错/过期」提示（子串裸词会误中页面静态文案，
        变成无条件重取的变体）；inner_text("body") 整页正文 + Python 正则搜。"""
        import re
        pat_src = lp["sms_code"].get(
            "error_pattern",
            r"验证码.{0,12}(错误|有误|不正确|失效|过期)|(错误|有误|不正确|失效|过期).{0,8}验证码")
        pat = self._ERROR_PAT_CACHE.get(pat_src)
        if pat is None:
            pat = re.compile(pat_src)
            self._ERROR_PAT_CACHE[pat_src] = pat
        try:
            body = self.page.inner_text("body")
        except Exception:  # noqa: BLE001
            return None
        m = pat.search(body or "")
        if m:
            return (m.group(0) or "").strip()[:40]
        return None

    @staticmethod
    def _note_sms_provider_match(code_provider, res) -> None:
        """取码步骤行（对账用）：message_id 尾 6 位 + 等待秒数 + 码龄；码值不进步骤。"""
        m = getattr(code_provider, "last_match", None)
        if m:
            mid = str(m.get("message_id") or "")
            age = m.get("age_sec")
            extra = f" 年龄={age}s" if age not in (None, "-") else ""
            res.steps.append(f"sms code received id=…{mid[-6:]} 等待={m.get('waited_sec')}s{extra}")

    def _click_sms_send(self, retry: bool, res) -> None:
        """W-CAP5 A：点「获取验证码」（重试轮「重新获取」）。14:06 真机实证：
        进短信步 ≠ 短信已自动发，不点则验证码永远不出。倒计时期间按钮文本变化
        （如「Ns后重发」）→ exact 定位失败 → 只记 step 不阻塞等码。"""
        text = "重新获取" if retry else "获取验证码"
        try:
            self.page.get_by_text(text, exact=True).first.click()
            self.page.wait_for_timeout(random.randint(1500, 3000))   # 等倒计时/请求发出
            res.steps.append(f"sms send clicked ({text})")
            log.info("sms send clicked (%s)", text)
        except Exception as e:  # noqa: BLE001
            res.steps.append(f"sms send click failed ({text}): {type(e).__name__}（不阻塞，继续等码）")
            log.warning("「%s」点击失败（不阻塞）: %s", text, e)

    def _portal_click_login(self) -> str:
        """导门户 → 关公告 → 点「登录」入口 → 等两个落点之一。返回 "tpass" | "loginb"。

        W-CAP20 rev2：从 ensure_logged_in 抽出复用（entity_switch 第 1 步回首页也要这段）。
        两个落点都没等到 → LoginError（带当前 URL + 截图，同原路径）。"""
        self.goto_portal()
        if self.dismiss_notice():
            pass   # 原路径 res.steps 记录在 ensure_logged_in 保留
        settle_sec = int(self.tax.get("portal_settle_timeout_sec", 30))
        try:
            self._login_entry().first.click()
        except Exception as e:  # noqa: BLE001
            try:
                shot = self.screenshot("login-entry-missing")
            except Exception:  # noqa: BLE001
                shot = None
            err = LoginError(f"homepage login entry not found: {type(e).__name__}: {e} 截图: {shot}")
            err.kind = "entry_missing"
            raise err from e
        try:
            self.page.wait_for_url(
                re.compile(r"tpass\.guangdong\.chinatax\.gov\.cn|etax\.guangdong\.chinatax\.gov\.cn:8443/loginb"),
                timeout=settle_sec * 1000)
        except Exception as e:  # noqa: BLE001
            try:
                shot = self.screenshot("login-redirect-timeout")
            except Exception:  # noqa: BLE001   截图失败不能吞主错误
                shot = None
            summary = f"{type(e).__name__}: {e}"
            if len(summary) > 200:
                summary = summary[:200] + "…"
            err = LoginError(
                f"点「登录」入口后既没到 tpass 账密页也没落 /loginb/: {summary}"
                f" 当前页面: {self.page.url} 截图: {shot}。"
            )
            err.kind = "wait_timeout"
            raise err from e
        return "tpass" if "tpass." in self.page.url else "loginb"

    def goto_home(self) -> str:
        """回到登录后首页 /loginb/（W-CAP20 rev2 第 1 步，entity_switch 用）。

        URL 已含 /loginb/ → 直接返回 "loginb"（零动作）；否则导门户+点登录+等落点；
        落 tpass = 会话无效（调用方决定：ensure_logged_in 走账密流程，entity_switch 报失败）。
        返回 "loginb" | "tpass"。"""
        if "/loginb" in (self.page.url or ""):
            return "loginb"
        out = self._portal_click_login()
        if out == "loginb":
            try:
                self.page.wait_for_load_state("networkidle", timeout=8000)
            except Exception:  # noqa: BLE001
                pass
            self.delay(600, 1500)
        return out

    def _session_mode_on_demand(self) -> bool:
        """W-CAP22：tax.session_mode == on_demand（缺省 persistent）。"""
        return str((self.settings.get("tax") or {}).get("session_mode")
                   or "persistent") == "on_demand"

    def _captcha_human_assist(self, res) -> "LoginResult | None":
        """W-HUMAN1：人工辅助点选（开关已由调用方判 true）。

        W-CONFIRM-REMOVE：点选通过后的走向按 tax.captcha_human_assist_stop_after_pass——
        - true（演练口径）：_assist_stop 停在短信步之前（ok=False + assist_stopped）；
        - false（生产口径，默认）：打 res.captcha_human_passed=True 并返回 None，
          调用方按「点选已解决」继续主循环（等同 try_auto_click 返回 True 的走向，
          照常进 sms 取码登录），不 abort。
        返回 None = 未收口（走现状失败路径）；非 None = assist_stopped 结果。"""
        from . import captcha_human as CH
        from .captcha_click import captcha_selectors
        try:
            ask = CH.make_ask(self.settings, getattr(self, "_captcha_assist_ask", None))
            outcome = CH.assist_round(self.page, self.settings, res,
                                      captcha_selectors(self.settings), ask,
                                      classifier=self._classify_post_login,
                                      chat_id=CH.current_chat_id())
        except Exception as e:  # noqa: BLE001  辅助失败不影响登录失败路径
            log.warning("captcha human assist 异常: %s", type(e).__name__)
            res.steps.append(f"captcha human assist error ({type(e).__name__})")
            return None
        if outcome != "passed":
            return None
        if bool(self.tax.get("captcha_human_assist_stop_after_pass", False)):
            return self._assist_stop(res)
        # 生产口径：通过即继续登录——群内告知「继续」，主循环接手进 sms
        res.captcha_human_passed = True
        res.steps.append("captcha human assist: passed → continue to sms")
        self._assist_notify(CH.PASS_TEXT)
        return None

    def _assist_notify(self, text: str) -> None:
        """点选结果通知：群通道（来源群）优先，无群上下文走私聊名单兜底。吞异常。"""
        try:
            from . import captcha_human as CH
            chat_id = CH.current_chat_id()
            tax = self.settings.get("tax", {})
            open_ids = CH.helper_open_ids(self.settings, CH.current_entity()) \
                if not chat_id else []
            client = getattr(getattr(CH, "_listener_ctx", None) or {}, "client", None)
            if client is None:
                from .feishu_client import FeishuClient
                client = FeishuClient(self.settings)
            CH._send_help(client, self.settings, text, None,
                          chat_id=chat_id, open_ids=open_ids)
        except Exception as e:  # noqa: BLE001
            log.warning("assist 通过通知发失败: %s", type(e).__name__)

    def _assist_stop(self, res) -> "LoginResult":
        """W-HUMAN1（演练口径 stop_after_pass=true）：点选通过即停——ok=False 让调用方
        必然 abort_login；assist_stopped 让 CLI/调用方识别「通过且已停」。不发通知、
        不点获取验证码。"""
        try:
            self.abort_login()
        except Exception:  # noqa: BLE001
            pass
        from . import captcha_human as CH
        self._assist_notify(CH.PASS_TEXT_STOP)   # 演练停止版文案
        return LoginResult(ok=False, reason="captcha_human_assist_passed",
                           assist_stopped=True, steps=res.steps)

    def maybe_captcha_fail_fast(self, res) -> "LoginResult | None":
        """W-CAP22 真机 22:24 教训：on_demand 点选未自动解决 → 立即登录失败
        （上层落 waiting_login 自动重试），不进人工等待窗；persistent 返回 None
        走原人工窗。"""
        if not self._session_mode_on_demand():
            return None
        # 12-10 Chief（用户要求人工点选）：tax.captcha_manual_wait_sec > 0 时显式打开人工窗——
        # 不快速失败，交回主循环既有的「人工点选」分支（presence 窗内开点、窗口内点完）；
        # 到点没人点或没点完，主循环照常判登录失败（落 waiting_login）。缺省 0 = 现状不变。
        if self._captcha_manual_wait_sec() > 0:
            return None
        self._captcha_fail_fast_on_demand(res)
        return LoginResult(
            ok=False,
            reason=(f"点选验证码自动处理失败"
                    f"（{getattr(res, 'captcha_settle_outcome', 'unknown')}，按需登录不进人工等待）"),
            steps=res.steps, screenshot=res.screenshot)

    def _captcha_manual_wait_sec(self) -> int:
        """12-10：on_demand 下的人工点选窗秒数；缺省/非法/负数 = 0（关，保持快速失败）。"""
        try:
            return max(0, int((self.settings.get("tax") or {}).get("captcha_manual_wait_sec", 0) or 0))
        except (TypeError, ValueError):
            return 0

    def _captcha_fail_fast_on_demand(self, res) -> None:
        """on_demand 点选失败收尾：样本按 auto-rejected 落盘（记录开启时）+ 步骤行。"""
        if captcha_record.captcha_record_enabled(self.settings):
            try:
                outcome = captcha_record.collect_and_save(
                    self.page, self.settings,
                    getattr(self, "_captcha_images", None), auto_ok=True,
                    source_label="auto-rejected",
                    refresh_index=int(getattr(res, "captcha_refresh_index", 0) or 0),
                    machine_clicks=getattr(res, "captcha_machine_clicks", None))
                if outcome["status"] == "saved":
                    res.steps.append(
                        f"captcha sample saved {outcome['path']} (auto-rejected)")
            except Exception:  # noqa: BLE001
                pass
        res.steps.append("on_demand: captcha not solved automatically, "
                         "fail fast (no human wait)")

    def ensure_logged_in(self, code_provider: CodeProvider | None = None, max_sms_rounds: int = 2) -> LoginResult:
        """登录态确认 / 登录（D-CDP-2 修正语义，2026-12-01 实勘）。

        实勘结论（CDP 只读探针，data/scout/cdp-probe-portal-watch.json）：**门户 `/` 是公开
        首页，有有效会话也不会自动跳转**——停 30s URL 不动、「登录」一直可见。点「登录」
        入口时税局才检查会话：有效 → 直接落到 `/loginb/`（登录后首页，无「登录」字样）；
        无效 → 去 tpass 账密页。

        所以：
        1. 进函数先**不导航**判一次（CDP 模式下标签可能本来就停在 /loginb/）；
        2. goto 门户后 portal `/` 上**不做长轮询**（永远等不到 True，白等）；
        3. 点「登录」入口后 wait_for_url 等**两个结果之一**（tpass 账密页 | etax/loginb），
           按落点分支：tpass → 账密流程；/loginb/ → 会话被认出，确认已登录。
        """
        lp = self.sel["login_page"]
        res = LoginResult(ok=False, reason="")
        # W-CAP18 必修（12:25 误判事故）：CDP 附着模式下「不导航判当前页」不可信——
        # 服务端会话失效后工作页可能还停在未刷新的 /loginb/ 旧 DOM，被误判在线、
        # 2 秒假成功。改用后台临时页点登录看落点（_new_background_page，不抢焦点）：
        # True=在线直接返回；False=掉线 → 导门户走真登录；None=无法判断 → 导门户继续
        # （宁可贵一次点选也不假成功）。非 CDP（用户本机交互）保留旧判据。
        if self.attached_via_cdp and self.ctx:
            bg_ok = self.probe_logged_in_fresh_page()
            if bg_ok is True:
                res.steps.append("already logged in (background probe /loginb)")
                return LoginResult(ok=True, reason="already logged in", steps=res.steps)
            if bg_ok is False:
                res.steps.append("background probe → tpass (session invalid)")
            # None：判不了，继续导门户走完整流程
        elif self.is_logged_in():
            res.steps.append("already logged in")
            return LoginResult(ok=True, reason="already logged in", steps=res.steps)
        # W-CAP20 rev2：导门户+点登录+等落点抽成 _portal_click_login 复用。
        # 旧契约保留：入口缺失 → ok=False 返回（含 scout 留 DOM）；落点等待超时 → LoginError 抛出（不裸抛）
        # R-022：小时额度闸（唯一起点，所有登录路径汇到这；已在线早退不经过、不计）——
        # 进入登录流程即计数（成败无关），满则零动作返回，不碰浏览器
        from . import login_cap as _LC
        _pid = _LC.person_id_of(self.settings, self.entity)
        _cap = _LC.login_cap_state(self.settings, _pid)
        if _cap["capped"]:
            res.steps.append(f"login hourly cap reached ({_cap['used']}/{_cap['max']})")
            return LoginResult(ok=False, reason="login_hourly_cap", steps=res.steps)
        _LC.record_attempt(self.settings, self.entity, reason="login")
        try:
            landing = self._portal_click_login()
        except LoginError as e:
            if getattr(e, "kind", "") == "entry_missing":
                try:
                    self.scout("login-entry-missing", navigate=None)
                except Exception:  # noqa: BLE001
                    pass
                return LoginResult(ok=False, reason=str(e)[:200], steps=res.steps,
                                   screenshot=str(e).split("截图: ")[-1].rstrip("。") or None)
            raise
        if self.is_logged_in():
            res.steps.append("already logged in")
            return LoginResult(ok=True, reason="already logged in", steps=res.steps)
        # W-CAP22 步骤1：需要真登录时才查冷却（冷却中不进登录页，不白耗锁定次数）
        cd = sms_cooldown_left(self.entity)
        if cd > 0:
            return LoginResult(ok=False,
                               reason=f"验证码错误次数超限，冷却中（剩 {int(cd)} 秒）",
                               steps=[f"sms wrong-code cooldown active ({int(cd)}s left)"])
        if landing == "tpass":
            # 会话无效 → tpass 账密页，走原有账密流程
            res.steps.append("login page ready (tpass)")
        else:
            # 会话有效 → 直接落到 /loginb/（登录后首页）：确认后返回，**不需要账密**
            try:
                self.page.wait_for_load_state("networkidle", timeout=8000)
            except Exception:  # noqa: BLE001
                pass
            self.delay(600, 1500)
            if self.is_logged_in():
                res.steps.append("login entry clicked → session recognized → /loginb/")
                return LoginResult(ok=True, reason="already logged in", steps=res.steps)
            try:
                shot = self.screenshot("login-redirect-timeout")
            except Exception:  # noqa: BLE001
                shot = None
            raise LoginError(
                f"点「登录」后落在 {self.page.url} 但无法确认登录态（未见 我要办税/我要查询 等标识）。"
                f"截图: {shot}"
            )
        self.dismiss_notice()

        # 企业业务 页签（默认已选，仍点一次）
        try:
            self.page.locator(lp["tab_enterprise"]["selector"]).filter(has_text=lp["tab_enterprise"]["text"]).first.click()
            self.delay(200, 600)
        except Exception:  # noqa: BLE001
            pass

        # 填账密
        self._fill_login_form(
            tax_id=self.entity["tax_id"],
            username=C.entity_username(self.settings, self.entity),
            password=secrets.require_secret(C.entity_password_key(self.settings, self.entity)),
        )
        res.steps.append("credentials filled")

        # 滑块（D-R6-7：弹窗在但把手没检出 → 不点「登录」，存证报错交人工，绝不盲点）
        self._ensure_slider_before_submit(res)

        # 提交
        self.page.locator(lp["submit"]["selector"]).filter(has_text=lp["submit"]["text"]).first.click()
        res.steps.append("submitted")

        # 分支判定
        sms_rounds = 0
        slider_retry = 0
        role_attempts = 0   # W-CAP7 ⑦：身份类型弹窗处理轮次
        sms_submitted = False   # W-CAP6 B：填+提交后仍在 sms 的轮次判定标记
        was_captcha = False   # W-CAP2：点选结束（状态离开 captcha）时收一次样本
        deadline = time.time() + max(self.tax["sms_code_timeout_sec"], self.tax["face_scan_timeout_sec"])
        last = ""
        while time.time() < deadline:
            self.page.wait_for_timeout(800)
            state = self._classify_post_login()
            # W-CAP14 ③（架构师必修 C3）：状态离开 captcha → 重置在场窗口基线，
            # 之后点选重出（rev3）时开新窗计时，不吃旧窗口的「已超时」
            if state != "captcha":
                self._captcha_presence_base = None  # type: ignore[attr-defined]
                self._captcha_prompted_at = None  # type: ignore[attr-defined]
                self._captcha_human_seen = False  # type: ignore[attr-defined]
            if state != last:
                res.steps.append(f"state={state}")
                last = state
            # W-CAP5 B：点选→其他状态的切换点必须**先收样本**（在任何分支之前）——
            # 点选后必进 sms，旧位置排在 sms 阻塞之后永远走不到（14:06 真机实证）
            if was_captcha and state != "captcha":
                was_captcha = False
                if captcha_record.captcha_record_enabled(self.settings):
                    outcome = captcha_record.collect_and_save(
                        self.page, self.settings, getattr(self, "_captcha_images", None))
                    if outcome and outcome.get("status") == "saved":
                        res.steps.append(f"captcha sample saved {outcome['path']}")
                    elif outcome and outcome.get("status") == "error":
                        res.steps.append("captcha sample error（收集异常，样本未落盘）")
                    elif outcome:
                        res.steps.append(f"captcha sample discarded N={outcome.get('clicks')}")
            if state == "logged_in":
                res.steps.append("login confirmed")
                return LoginResult(ok=True, reason="ok", steps=res.steps, sms_requested=res.sms_requested, face_scan=res.face_scan)
            if state.startswith("error"):
                # 滑块可能是提交后才出现（"请拖动滑块"）：拖一次再提交，最多 2 轮
                if slider_retry < 2 and self._solve_slider_if_present():
                    slider_retry += 1
                    res.steps.append(f"slider appeared after submit (retry {slider_retry})")
                    self.page.locator(lp["submit"]["selector"]).filter(has_text=lp["submit"]["text"]).first.click()
                    continue
                # D-R6-7：滑块弹窗在但把手没检出 → 不再盲点「登录」，存证交人工
                if self._slider_dialog_visible():
                    dump = self._dump_slider_dialog()
                    raise LoginError(
                        "滑块弹窗出现但未识别把手（提交后重试轮），请在浏览器手动拖动滑块后"
                        f"重跑 login；已存 DOM: {dump}")
                res.screenshot = self.screenshot("login-error")
                return LoginResult(ok=False, reason=state, steps=res.steps, screenshot=res.screenshot, sms_requested=res.sms_requested)
            if state == "role_select":
                # W-CAP7 ⑦：选身份类型（tax.login_role，默认开票员）后点确认；
                # 3 次仍关不掉 → 存证退出。点击失败只记步骤行，不盲点别的控件。
                sms_submitted = False
                role_attempts += 1
                if role_attempts > 3:
                    res.screenshot = self.screenshot("login-role-select")
                    return LoginResult(ok=False, reason="role select dialog not dismissed",
                                       steps=res.steps, screenshot=res.screenshot)
                err = self._select_role(lp, res)
                if err:
                    res.steps.append(f"role select click failed: {err}")
                else:
                    # 复审建议 6：等弹窗关闭动画（1.5s）再重判，避免同帧重复进分支
                    self.page.wait_for_timeout(1500)
                continue
            if state == "sms":
                if code_provider is None:
                    res.screenshot = self.screenshot("login-sms-needed")
                    return LoginResult(ok=False, reason="sms code required but no provider", steps=res.steps,
                                       screenshot=res.screenshot, sms_requested=True)
                # W-CAP6 rev2：已提交仍在 sms 的重试轮——统一判定路径（单处填码）
                if sms_submitted:
                    hint = self._find_sms_error_hint(lp)
                    if hint is None:
                        # 复核缺陷2：码错提示可能 2–10s 才出现——8s 宽限后再查一次
                        self.page.wait_for_timeout(8000)
                        if self._classify_post_login() != "sms":
                            # rev3：页面自己推进（弹窗重出再回 sms 也不能走已提交分支）
                            sms_submitted = False
                            continue   # 页面自己推进了
                        hint = self._find_sms_error_hint(lp)
                    if hint is not None:
                        res.steps.append(f"sms error prompt: {hint}")
                        self._dump_once("sms-error", self.SMS_ERROR_DUMP_JS, hint)
                        # W-CAP22 步骤1：解析「还剩余 N 次」——记录到结果；N ≤ sms_stop_remaining
                        # → 本次不再重取立即失败（锁定防护：一次登录最多错 2 次）
                        import re as _re
                        mrem = _re.search(r"剩余\s*(\d+)\s*次", hint)
                        if mrem:
                            res.sms_remaining = int(mrem.group(1))
                        stop_n = int(self.tax.get("sms_stop_remaining", 3))
                        if res.sms_remaining is not None and res.sms_remaining <= stop_n:
                            res.screenshot = self.screenshot("login-sms-locked")
                            return LoginResult(ok=False,
                                               reason=f"验证码剩余 {res.sms_remaining} 次，已停止自动重试",
                                               steps=res.steps, screenshot=res.screenshot,
                                               sms_requested=True, sms_remaining=res.sms_remaining)
                        # 每自然人每小时「验证码错误」≤ sms_wrong_max_per_hour，超出冷却 60 分钟（告警一次）
                        if record_sms_wrong(self.entity, max_per_hour=int(self.tax.get("sms_wrong_max_per_hour", 2))):
                            log.warning("自然人 %s 一小时内验证码错误超过 %d 次，冷却 %d 分钟（告警一次）",
                                        _sms_key(self.entity), int(self.tax.get("sms_wrong_max_per_hour", 2)),
                                        SMS_COOLDOWN_SEC // 60)
                            res.steps.append("sms wrong-code cooldown triggered (60min)")
                        # 复核缺陷1：轮次上限只在「确认要开始新一次取码」时判；
                        # 提交后的 8s 宽限不判，给第 2 个码留生效窗口
                        if sms_rounds >= max_sms_rounds:
                            res.screenshot = self.screenshot("login-sms-needed")
                            return LoginResult(ok=False, reason="sms code required but exceeded rounds",
                                               steps=res.steps, screenshot=res.screenshot, sms_requested=True)
                        # 复核缺陷4：等「重新获取」可见 ≤130s（覆盖 ~120s 倒计时）；
                        # 超时直接退出，不点重发、不取一个不可能来的码
                        try:
                            self.page.get_by_text("重新获取", exact=True).first.wait_for(state="visible", timeout=130000)
                        except Exception as e:  # noqa: BLE001
                            res.screenshot = self.screenshot("login-sms-needed")
                            return LoginResult(ok=False, reason="sms resend button not visible",
                                               steps=res.steps + [f"sms resend wait failed: {type(e).__name__}"],
                                               screenshot=res.screenshot, sms_requested=True)
                        # 确认可见即可——点发码/取码/填码交给下方共用路径（retry=True 自动点「重新获取」）
                    else:
                        # 无提示（两查皆无）：重点一次「登录」；再不动就退出，不重发不重取
                        try:
                            self.page.locator(lp["submit"]["selector"]).filter(
                                has_text=lp["submit"]["text"]).first.click(timeout=5000)
                            res.steps.append("sms login clicked again（无错误提示，重点一次）")
                        except Exception as e:  # noqa: BLE001
                            log.warning("短信步重点「登录」失败: %s", e)
                            res.steps.append(f"sms login click failed: {type(e).__name__}")
                        self.page.wait_for_timeout(1500)
                        if self._classify_post_login() != "sms":
                            sms_submitted = False   # rev3：同上，推进即复位
                            continue
                        res.screenshot = self.screenshot("login-sms-needed")
                        return LoginResult(ok=False, reason="sms submitted but page still at sms step",
                                           steps=res.steps, screenshot=res.screenshot, sms_requested=True)
                # W-CAP5 A：短信不是自动发的——有 provider 时先点「获取验证码」
                # （重试轮点「重新获取」；倒计时中按钮文本变化 → 定位失败 → 只记 step 不阻塞）
                if sms_rounds == 0:
                    self._dump_once("sms-step", self.SMS_STEP_DUMP_JS)
                # W-CAP22 步骤1：点「获取验证码 / 重新获取」前打点击水位线（取码时间下界 +
                # 刷新群水位线，上一轮用过的码不再出现）；provider 没有 mark() 就跳过（旧口径）
                mark = getattr(code_provider, "mark", None)
                if callable(mark):
                    try:
                        mark()
                    except Exception as e:  # noqa: BLE001
                        res.steps.append(f"sms mark failed: {type(e).__name__}（不阻塞）")
                self._click_sms_send(retry=sms_rounds > 0, res=res)
                sms_rounds += 1
                res.sms_requested = True
                code = code_provider(self.entity, f"税局登录需要短信验证码（主体 {self.entity['name']}），请回复收到的验证码。")
                if code:
                    self._note_sms_provider_match(code_provider, res)
                if not code:
                    res.screenshot = self.screenshot("login-sms-abort")
                    return LoginResult(ok=False, reason="no sms code provided", steps=res.steps, screenshot=res.screenshot, sms_requested=True)
                # R2-1 缺陷1：等码可能阻塞 ≤300s，期间财务完全可能直接在浏览器里手动输码登录。
                # 拿到码后先重判状态，别拿着码去点一个（可能已经消失的）验证码输入框。
                state = self._classify_post_login()
                if state != "sms":
                    res.steps.append(f"state after sms wait = {state}（跳过填码）")
                    if state == "logged_in":
                        res.steps.append("login confirmed (code entered manually while waiting)")
                        return LoginResult(ok=True, reason="ok", steps=res.steps,
                                           sms_requested=res.sms_requested, face_scan=res.face_scan)
                    continue   # captcha / face / error → 交回主循环原有分支处理
                fill_fail = self._fill_sms_code(code, res=res)   # ← 唯一填码路径（复核：两段合一）
                if fill_fail is not None:      # R2-1 缺陷2：填码失败返回 LoginResult，不裸抛 TimeoutError
                    fill_fail.steps = res.steps + fill_fail.steps
                    res.steps.append("sms fill failed")
                    return fill_fail
                res.steps.append(f"sms code filled (round {sms_rounds})")
                sms_submitted = True
                continue
            if state == "captcha":
                # rev3：从 sms 提交后推进到 captcha（点选弹窗重出）再回 sms 时，
                # 不能带者已提交标记——复位，保证回 sms 后会重新取码
                sms_submitted = False
                # W-CAP14 ③（架构师稿）：首次进 captcha 挂 presence 监听（计数
                # pointerdown/keydown，机器点击期间 __capAuto 不计；不依赖
                # captcha_record 开关）。回退人工后每圈读计数：有增加 → 记活动行
                # 等满人工窗口；presence_sec 内没有 → ok=false 立即失败返回
                self._install_presence_listener()
                if getattr(self, "_captcha_presence_ok", True) is False and \
                        not res.steps.count("captcha presence listener not installed"):
                    res.steps.append("captcha presence listener not installed")
                if getattr(self, "_captcha_human_prompted", False) and \
                        not getattr(self, "_captcha_human_seen", False):
                    pres = float(self.tax.get("captcha_human_presence_sec", 60))
                    _pres_on = getattr(self, "_captcha_presence_ok", True)
                    cnt = self._read_presence_count() if _pres_on else None
                    base = getattr(self, "_captcha_presence_base", None)
                    if base is None:      # 状态曾离开 captcha（rev3 重出）→ 新窗口
                        base = cnt if cnt is not None else 0
                        # 计时起点也重设——属性存在但值可能是 None（离开时置 None），
                        # 直接相减会 TypeError 崩进程（架构师 rev3 复审必修）
                        self._captcha_presence_base = base  # type: ignore[attr-defined]
                        self._captcha_prompted_at = time.time()  # type: ignore[attr-defined]
                    if cnt is not None and cnt > base:
                        self._captcha_human_seen = True  # type: ignore[attr-defined]
                        res.steps.append("captcha human activity detected")
                        # 人在点 → 等满人工窗口（架构师稿），别让主循环 deadline
                        # 被前面的自动尝试期吃光
                        deadline = max(deadline, time.time() + _wh)
                        self._captcha_prompted_at = time.time()  # type: ignore[attr-defined]
                    elif (cnt is not None and _pres_on and pres > 0
                          and getattr(self, "_captcha_prompted_at", None) is not None
                          and time.time() - self._captcha_prompted_at >= pres):
                        res.steps.append(f"captcha no human within {pres:.0f}s")
                        res.screenshot = self.screenshot("login-captcha-noclick")
                        return LoginResult(
                            ok=False, reason=f"captcha no human within {pres:.0f}s",
                            steps=res.steps, screenshot=res.screenshot)
                if not getattr(self, "_captcha_seen", False):
                    self._captcha_seen = True  # type: ignore[attr-defined]
                    res.screenshot = self.screenshot("login-captcha")
                    # W-CAP12 复审 C：记录器先装（自动、人工都靠它）
                    if (captcha_record.captcha_record_enabled(self.settings)
                            and getattr(self, "_captcha_images", None) is None):
                        self._captcha_images = captcha_record.install_click_recorder(self.page)
                        res.steps.append("captcha recorder installed"
                                         if self._captcha_images is not None else
                                         "captcha recorder not installed（容器未就绪，等了 10s）")
                    # W-CAP12 复审 A：自动路径只跑一次（首次进入时）——自动失败回退
                    # 人工后，人在点，循环重入会让机器/人工点击交错、样本全毁
                    if (bool(self.tax.get("captcha_auto_click", True))
                            and not getattr(self, "_captcha_auto_done", False)):
                        self._captcha_auto_done = True  # type: ignore[attr-defined]
                        deadline = time.time() + int(self.tax.get("manual_wait_timeout_sec", 900))
                        self._human("[点选验证码] 出现点选验证码，正在自动识别（最多约 1 分钟），失败会提示你手动点", res.screenshot)
                        from .captcha_click import try_auto_click

                        def _reinstall_recorder():
                            # ↻ 换图后遮罩 DOM 被替换（10:45 真机）：重装记录器并
                            # 更新 _captcha_images（新图 src 重读，存档不再用旧图）
                            if not captcha_record.captcha_record_enabled(self.settings):
                                return False
                            self._captcha_images = captcha_record.install_click_recorder(self.page)
                            return self._captcha_images is not None
                        _auto_ok = try_auto_click(self.page, res, self.settings,
                                                  lambda: self._classify_post_login(),
                                                  recorder_install=_reinstall_recorder)
                        if not _auto_ok:
                            # W-CAP22 步骤1（Chief 12-08 16:10 实录）：confirm 点击
                            # TimeoutError ≠ 失败——点选可能已被税局接受、页面已推进。
                            # 转人工前先判：验证码弹窗已从 DOM 消失且页面推进（sms/登录后）
                            # → 当自动通过继续；弹窗还在 → 真失败，照旧转人工。
                            popup_gone = False
                            try:
                                popup_gone = self.page.locator("#tpass-captcha").count() == 0
                            except Exception:  # noqa: BLE001
                                popup_gone = False
                            confirm_timeout = any(
                                s.startswith("captcha confirm click failed: TimeoutError")
                                for s in res.steps)
                            cls = self._classify_post_login() if (popup_gone and confirm_timeout) else None
                            if popup_gone and confirm_timeout and cls in ("sms", "logged_in"):
                                res.steps.append(
                                    f"captcha confirm timeout but popup gone & page advanced ({cls}) → treat as passed")
                                was_captcha = False
                                continue
                        if _auto_ok:
                            was_captcha = False   # 自动收点走 auto_ok，不再经主循环收
                            if captcha_record.captcha_record_enabled(self.settings):
                                # W-CAP22 步骤 5 小包（改法 ⑥）：按点后页面状态落样本标签
                                try:
                                    _st = self._classify_post_login()
                                except Exception:  # noqa: BLE001
                                    _st = "unknown"
                                outcome = captcha_record.collect_and_save(
                                    self.page, self.settings,
                                    getattr(self, "_captcha_images", None), auto_ok=True,
                                    source_label=captcha_record.auto_source_label(_st),
                                    refresh_index=int(getattr(res, "captcha_refresh_index", 0) or 0),
                                    machine_clicks=getattr(res, "captcha_machine_clicks", None))
                                if outcome["status"] == "saved":
                                    res.steps.append(
                                        f"captcha sample saved {outcome['path']} ({outcome.get('source', 'auto-accepted')}, state={_st})")
                                else:
                                    res.steps.append(
                                        f"captcha auto sample discarded N={outcome.get('clicks')}")
                            continue
                        # 复审必修（样本污染）：自动失败、弹窗可能已刷新——重装记录器
                        # 刷新题面/底图缓存（INSTALL_JS 幂等，只重读 src），
                        # 否则人工解新图后 collect 会存「旧图 + 新坐标」
                        if captcha_record.captcha_record_enabled(self.settings):
                            self._captcha_images = captcha_record.install_click_recorder(self.page)
                            res.steps.append("captcha recorder refreshed")
                        #（原块内 fail_fast 已上移：assist 是公共路径，先于 on_demand
                        #  fail_fast——否则自动失败路径上 assist 不可达，Chief 演练实证）
                    # W-HUMAN1：人工辅助点选——公共路径（Chief 20:4x 演练退回修正），
                    # 覆盖两条路：①自动跑了且失败；②auto_click=false 自动根本没跑
                    #（真机演练第一轮实证：assist 在自动块内时 auto_click=false 不可达）。
                    # 顺序语义：assist 通过 → _assist_stop 收口；不可用/超时两次 →
                    # on_demand 仍走下面的 fail_fast（不上 60s 在场窗）。
                    if bool(self.tax.get("captcha_human_assist")):
                        _assist_res = self._captcha_human_assist(res)
                        if _assist_res is not None:
                            return _assist_res
                        if getattr(res, "captcha_human_passed", False):
                            # W-CONFIRM-REMOVE：生产口径（stop_after_pass=false）——
                            # 点选已通过，同 try_auto_click=True 的走向继续主循环进 sms；
                            # 不 abort、不取锁，样本已由 assist_round 落盘
                            was_captcha = False
                            continue
                    # 光笔点选验证码必须由人点：延长等待到人工窗口上限，提示一次
                    # （只在本首次进入分支提示；_captcha_seen 已置位，后续循环不再进）
                    _ff = self.maybe_captcha_fail_fast(res)
                    if _ff is not None:
                        return _ff
                    self._captcha_human_prompted = True  # type: ignore[attr-defined]
                    res.steps.append("click captcha shown (human step)")
                    # W-CAP14 ③：人工窗口——显式配 captcha_human_wait_sec 才用，
                    # 缺省回落 manual_wait_timeout_sec（900；旧配置/旧用例不破）
                    _wh = self._captcha_manual_wait_sec() or \
                        self.tax.get("captcha_human_wait_sec") or \
                        self.tax.get("manual_wait_timeout_sec", 900)
                    deadline = time.time() + int(_wh)
                    self._captcha_prompted_at = time.time()  # type: ignore[attr-defined]
                    self._captcha_presence_base = self._read_presence_count() or 0  # type: ignore[attr-defined]
                    pres = float(self.tax.get("captcha_human_presence_sec", 60))
                    self._human(f"[点选验证码] 请先在 {pres:.0f} 秒内点一下（之后照常有 "
                                f"{int(_wh)} 秒完成）；{pres:.0f} 秒内没人点，本次登录按失败退出", res.screenshot)
                    if (captcha_record.captcha_record_enabled(self.settings)
                            and getattr(self, "_captcha_images", None) is None):
                        # W-CAP2：攒真值样本——passive 旁路记录，零拦截（默认关）；
                        # W-CAP5 B：题面/底图在 install 当场读入内存（收点时节点可能已不在 DOM）
                        self._captcha_images = captcha_record.install_click_recorder(self.page)
                        # W-CAP6：结果进步骤汇总（CLI login 路径无 log handler）
                        if self._captcha_images is not None:
                            res.steps.append("captcha recorder installed")
                        else:
                            res.steps.append("captcha recorder not installed（容器未就绪，等了 10s）")
                was_captcha = True
                continue
            if state == "face":
                res.face_scan = True
                if not res.steps or res.steps[-1] != "waiting for face scan":
                    res.steps.append("waiting for face scan")
                    shot = self.screenshot("login-face-qr")
                    deadline = time.time() + int(self.tax.get("manual_wait_timeout_sec", 900))
                    self._human("[人脸核验] 无法自动化，请在浏览器窗口用 电子税务局APP/粤税通 扫码（≤%ds）" % int(deadline - time.time()), shot)
                continue
            # unknown → 继续轮询
        res.screenshot = self.screenshot("login-timeout")
        return LoginResult(ok=False, reason="timeout waiting for login state", steps=res.steps, screenshot=res.screenshot)

    def _dismiss_autocomplete(self) -> None:
        """关掉 Element Plus el-autocomplete 下拉（D-R2-4）。

        税局登录页填完税号后会弹历史税号下拉（`.el-autocomplete-suggestion.el-popper`），
        **遮住用户名输入框**，下一个框的 click 被拦到 15s 超时。下拉是输入后异步弹出的，
        所以光在 type 后立刻按一次 Escape 不够（会在下拉出现前按掉）——必须
        「检查可见下拉存在 → Escape → 等 150–250ms → 复查还在就再按一次」。

        不用 force=True：那会绕过可见性检查，把问题按住而不是解决。
        检测本身失败不致命（不弹下拉是常态），交给外层超时兜底。
        """
        try:
            for _ in range(2):
                if not self.page.locator(".el-autocomplete-suggestion:visible").count():
                    return
                self.page.keyboard.press("Escape")
                self.page.wait_for_timeout(random.randint(150, 250))
        except Exception:  # noqa: BLE001
            pass

    def _fill_login_form(self, tax_id: str, username: str, password: str) -> None:
        """填登录表单（税号/用户名/密码）。

        D-R2-4：每个框填完都尝试关 el-autocomplete 下拉，再点下一个框；
        整体捕获 Playwright 超时 → 截图 login-fill-fail → 抛项目自己的 LoginError
        （带截图路径），不让几十行 Playwright call log 裸抛到 CLI。
        """
        lp = self.sel["login_page"]
        p = self.page
        try:
            self._dismiss_autocomplete()
            ti = p.locator(lp["tax_id"]["selector"]).first
            ti.click(); ti.fill(""); ti.type(tax_id, delay=random.randint(60, 140))
            self._dismiss_autocomplete()      # 税号历史下拉必现（profile 持久化），关掉再点用户名
            un = p.locator(lp["username"]["selector"]).first
            un.click(); un.fill(""); un.type(username, delay=random.randint(60, 140))
            self._dismiss_autocomplete()
            pw = p.locator(lp["password"]["selector"]).first
            pw.click(); pw.fill(""); pw.type(password, delay=random.randint(60, 140))
            self._dismiss_autocomplete()
            self.delay(500, 1100)
        except Exception as e:  # noqa: BLE001
            shot = None
            try:
                shot = self.screenshot("login-fill-fail")
            except Exception:  # noqa: BLE001   截图失败不能吞掉主错误
                pass
            summary = f"{type(e).__name__}: {e}"
            if len(summary) > 200:
                summary = summary[:200] + "…"
            log.warning("登录表单填写失败（常见原因：el-autocomplete 下拉遮挡 / 选择器过期）: %s", summary)
            raise LoginError(
                f"登录表单填写失败: {summary}。"
                f"常见原因是税号历史下拉遮住了输入框（已自动尝试关闭）或选择器过期。截图: {shot}"
            ) from e

    def _ensure_slider_before_submit(self, res) -> None:
        """点「登录」前的滑块处理（D-R6-7）：弹窗可见但把手没检出 → 存证 + LoginError，
        绝不盲点「登录」；无弹窗时维持原「检出即拖」逻辑。"""
        if self._slider_dialog_visible():
            if not self._solve_slider_if_present():
                dump = self._dump_slider_dialog()
                raise LoginError(
                    "滑块弹窗出现但未识别把手，请在浏览器手动拖动滑块后重跑 login；"
                    f"已存 DOM: {dump}")
            res.steps.append("slider dragged")
        elif self._solve_slider_if_present():
            res.steps.append("slider dragged")

    def _slider_dialog_visible(self) -> bool:
        """D-R6-7：滑块弹窗（el-dialog 包裹层）是否可见。弹窗可能比把手晚出现——
        11:20 真机：填完账密 2.5s 没等到把手 → 盲点「登录」被弹窗拦截。"""
        sl = self.sel["login_page"]["slider"]
        sel = sl.get("dialog") or ".slide-verify-new"
        try:
            return bool(self._vis(self.page.locator(sel)))
        except Exception:  # noqa: BLE001
            return False

    def _dump_slider_dialog(self) -> str | None:
        """存证：滑块弹窗 outerHTML + 截图（人工接管时给固化用）。返回 HTML 路径或 None。"""
        sl = self.sel["login_page"]["slider"]
        sel = sl.get("dialog") or ".slide-verify-new"
        out = None
        try:
            C.ensure_dirs(self.settings)
            html = self.page.locator(sel).first.evaluate("el => el.outerHTML")
            out = C.scout_dir(self.settings) / f"{datetime.now():%Y%m%d-%H%M%S}-slider-dialog.html"
            out.write_text(html, encoding="utf-8")
            out = str(out)
        except Exception as e:  # noqa: BLE001
            log.warning("滑块弹窗 DOM 存证失败: %s", e)
        try:
            self.screenshot("slider-dialog")
        except Exception:  # noqa: BLE001
            pass
        return out

    def _solve_slider_if_present(self) -> bool:
        sl = self.sel["login_page"]["slider"]
        handle = self.page.locator(sl["handle"])
        try:
            self.page.wait_for_function(
                "sel => { const h = document.querySelector(sel); if(!h) return false; const r = h.getBoundingClientRect(); return r.width > 0 && r.height > 0; }",
                arg=sl["handle"], timeout=4000,   # D-R6-7：弹窗可能延迟弹出，2.5s 不够
            )
        except PWTimeout:
            return False
        hb = handle.first.bounding_box()
        cb = self.page.locator(sl["container"]).first.bounding_box()
        if not hb or not cb:
            return False
        sx, sy = hb["x"] + hb["width"] / 2, hb["y"] + hb["height"] / 2
        ex, ey = cb["x"] + cb["width"] - hb["width"] / 2 - 2, sy
        self.page.mouse.move(sx, sy)
        self.page.wait_for_timeout(random.randint(120, 260))
        self.page.mouse.down()
        steps = random.randint(18, 30)
        for i in range(1, steps + 1):
            t = i / steps
            ease = 1 - (1 - t) ** 3  # ease-out：先快后慢，像人手
            self.page.mouse.move(sx + (ex - sx) * ease, ey + random.uniform(-1.5, 1.5))
            self.page.wait_for_timeout(random.randint(8, 28))
        self.page.mouse.move(ex, ey)
        self.page.wait_for_timeout(random.randint(80, 220))
        self.page.mouse.up()
        self.delay(400, 900)
        return True

    # ---- W-CAP14 ③：人工在场监听（不依赖 captcha_record 开关） ---------------------

    PRESENCE_JS = """
() => {
  if (window.__capPresence === undefined) {
    window.__capPresence = 0;
    const bump = () => { if (!window.__capAuto) window.__capPresence += 1; };
    window.addEventListener('pointerdown', bump, true);
    window.addEventListener('keydown', bump, true);
  }
  return window.__capPresence;
}
"""

    def _install_presence_listener(self):
        """首次进 captcha 挂计数监听（幂等：JS 侧判 __capPresence 已定义即跳过）。
        机器点击（__capAuto=true）不计。装失败 → warning + 步骤行 + 关掉提前退出
        （监听没装上时人在点也看不见，判「无人」会冤枉人——rev3 复审小项）。"""
        if getattr(self, "_captcha_presence_ok", True) is False:
            return
        try:
            self.page.evaluate(self.PRESENCE_JS)
            self._captcha_presence_ok = True  # type: ignore[attr-defined]
        except Exception as e:  # noqa: BLE001
            self._captcha_presence_ok = False  # type: ignore[attr-defined]
            log.warning("presence listener install failed: %s", type(e).__name__)

    def _read_presence_count(self):
        try:
            return int(self.page.evaluate("() => window.__capPresence || 0") or 0)
        except Exception:  # noqa: BLE001
            return None

    def _classify_post_login(self) -> str:
        if self.is_logged_in():
            return "logged_in"
        lp = self.sel["login_page"]
        # 错误提示
        try:
            toast = self.page.locator(lp["error_toast"]["selector"])
            if self._vis(toast):
                txt = toast.first.inner_text().strip()
                if txt:
                    return f"error:{txt[:80]}"
        except Exception:  # noqa: BLE001
            pass
        # 光笔点选验证码（"请依次点击：…"）→ 人工环节，由 ensure_logged_in 延长等待并提示
        cap = lp.get("click_captcha", {})
        if cap and cap.get("selector"):
            loc = self.page.locator(cap["selector"])
            if self._vis(loc):
                self._dump_captcha_dom(cap)
                return "captcha"
        # 身份类型选择弹窗（W-CAP7 ⑦，用户定默认选开票员）——必须放短信框判定**之前**：
        # 弹窗期间短信框仍在 DOM，会被误判成 sms 走「重点登录」被遮罩挡 5s 超时
        rs = lp.get("role_select") or {}
        if rs.get("dialog"):
            try:
                dlg = self.page.locator(rs["dialog"]).filter(
                    has_text=(rs.get("title") or {}).get("text", "身份类型选择"))
                if self._vis(dlg):
                    return "role_select"
            except Exception:  # noqa: BLE001
                pass
        # 短信验证码框
        if self._vis(self.page.locator(lp["sms_code"]["selector"])):
            return "sms"
        # 人脸二维码
        if self._vis(self.page.locator(lp["face_qr"]["selector"])):
            return "face"
        return "unknown"

    def _dump_captcha_dom(self, cap: dict) -> None:
        """把点选验证码所在容器的 DOM 存一份（`_dump_once` 只存一次），供后续固化选择器。

        提示词与根节点候选都来自 login.json（`probe_text` / `dump_root_hint`），不在代码里写死。
        """
        probe = cap.get("probe_text") or ""
        hint = cap.get("dump_root_hint") or ""
        js = """
            (args) => {
              const [probe, hint] = args;
              const el = [...document.querySelectorAll('*')]
                .find(e => e.children.length === 0 && (e.textContent||'').includes(probe));
              if (!el) return null;
              const root = (hint && el.closest(hint)) || el.parentElement.parentElement;
              return root ? root.outerHTML.slice(0, 30000) : null;
            }"""
        try:
            self._dump_once("click-captcha", js, [probe, hint])
        except TypeError:
            # _dump_once 只接受 (name, js) 的旧签名
            self._dump_once("click-captcha", js)

    def _select_role(self, lp: dict, res=None, role: str | None = None) -> str | None:
        """W-CAP7 ⑦：身份类型选择弹窗——选身份角色点确认（W-CAP20 rev3：role 由调用方传，
        entity_switch 传 C.entity_login_role 主体级值；缺省回落 tax.login_role）。

        成功返回 None 并写步骤行 `role selected (开票员) confirmed`；失败返回异常类型串
        （主循环只记 `role select click failed: …`，不盲点别的控件）。选择器未真机核
        （verified:false），首跑 _dump_once 留 DOM 好修。"""
        rs = lp.get("role_select") or {}
        role = role or str(self.settings["tax"].get("login_role", "开票员"))
        try:
            self._dump_once("role-select", self.ROLE_SELECT_DUMP_JS, rs.get("dump_root_hint"))
        except TypeError:
            pass  # 旧签名 _dump_once(name, js) 兼容
        try:
            dlg = self.page.locator(rs["dialog"]).filter(
                has_text=(rs.get("title") or {}).get("text", "身份类型选择"))
            dlg.locator(rs["option"]["selector"]).filter(has_text=role).first.click(timeout=5000)
            self.page.locator(rs["confirm"]["selector"]).filter(
                has_text=(rs.get("confirm") or {}).get("text", "确认")).first.click(timeout=5000)
            if res is not None:
                res.steps.append(f"role selected ({role}) confirmed")
            return None
        except Exception as e:  # noqa: BLE001
            return type(e).__name__

    ROLE_SELECT_DUMP_JS = """
        (hint) => {
          const els = [...document.querySelectorAll('.el-dialog, .el-dialog__wrapper')];
          const el = els.find(e => (e.textContent || '').includes('身份类型选择')) || els[els.length - 1];
          return el ? el.outerHTML.slice(0, 30000) : null;
        }"""

    def _fill_sms_code(self, code: str, res=None) -> LoginResult | None:
        """填入短信验证码并提交（W-CAP6 A：提交=「登录」主按钮，不再用旧的
        el-button「确定」选择器——短信步没有确定按钮，15:0x 真机实证点了也白点）。

        成功返回 None；输入框不在等 Playwright 异常（R2-1 缺陷2）→ 返回 ok=False。
        提交点击 timeout=5s，失败记 step + warning 不再静默；Enter 只作末位兜底且记 step。
        res 传入时把提交动作写进步骤汇总。"""
        lp = self.sel["login_page"]

        def _step(msg: str) -> None:
            if res is not None:
                res.steps.append(msg)

        try:
            box = self.page.locator(lp["sms_code"]["selector"]).first
            box.click(); box.fill(""); box.type(code, delay=random.randint(80, 160))
            self.delay()
            try:
                self.page.locator(lp["submit"]["selector"]).filter(
                    has_text=lp["submit"]["text"]).first.click(timeout=5000)
                _step("sms login clicked")
                log.info("sms login clicked")
            except Exception as e:  # noqa: BLE001   不再静默：失败要留痕
                _step(f"sms login click failed: {type(e).__name__}（改按 Enter 兜底）")
                log.warning("短信步「登录」点击失败，改按 Enter 兜底: %s", e)
                self.page.keyboard.press("Enter")
                _step("sms Enter pressed（末位兜底）")
            self.delay(800, 1500)
        except Exception as e:  # noqa: BLE001
            shot = None
            try:
                shot = self.screenshot("login-sms-fill-fail")
            except Exception:  # noqa: BLE001   截图失败不能吞掉主错误
                pass
            summary = f"{type(e).__name__}: {e}"
            if len(summary) > 200:
                summary = summary[:200] + "…"
            log.warning("短信码填写失败（页面状态可能已变化，请人工核对登录态）: %s", summary)
            return LoginResult(ok=False, reason=f"sms input not found: {summary}",
                               steps=[f"sms fill failed: {summary}"],
                               screenshot=shot, sms_requested=True)
        return None

    # ---------- 勘察 ----------
    def scout(self, name: str, navigate: Callable[[Page], None] | None = None) -> dict:
        """导出当前页 DOM/截图/可见控件摘要到 data/scout/，供离线固化选择器。"""
        C.ensure_dirs(self.settings)
        ts = f"{datetime.now():%Y%m%d-%H%M%S}"
        base = C.scout_dir(self.settings) / f"{name}-{ts}"
        if navigate:
            navigate(self.page)
            self.page.wait_for_load_state("domcontentloaded")
        # 等 SPA 渲染稳定（networkidle 最多 8s，超时忽略），再随机停顿后导出
        try:
            self.page.wait_for_load_state("networkidle", timeout=8000)
        except PWTimeout:
            pass
        self.delay(1200, 2500)
        html_path = base.with_suffix(".html"); png_path = base.with_suffix(".png"); dom_path = base.with_suffix(".dom.json")
        html_path.write_text(self.page.content(), encoding="utf-8")
        self.page.screenshot(path=str(png_path), full_page=True)
        summary = self.summarize_dom()
        dom_path.write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
        return {"html": str(html_path), "png": str(png_path), "dom": str(dom_path), "url": summary["url"], "title": summary["title"], "controls": len(summary["controls"])}

    def summarize_dom(self) -> dict:
        js = """() => {
          const vis = el => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el);
            return r.width>0 && r.height>0 && s.visibility!=='hidden' && s.display!=='none'; };
          const pick = (el, i) => ({ i, tag: el.tagName.toLowerCase(), type: el.type||'', id: el.id||'',
            name: el.name||'', cls: (el.className||'').toString().slice(0,80),
            placeholder: el.placeholder||'', text: (el.innerText||el.value||'').trim().slice(0,40),
            role: el.getAttribute('role')||'' });
          const els = [...document.querySelectorAll('input,textarea,select,button,a,[role=button],[role=tab],[role=menuitem]')].filter(vis);
          return { url: location.href, title: document.title, frames: [...document.querySelectorAll('iframe')].map(f=>f.src),
                   controls: els.map(pick) };
        }"""
        return self.page.evaluate(js)

    def probe_selectors(self, sel: dict | None = None) -> list[tuple[str, str, bool, int]]:
        """在当前活页面上逐项检查 *任意* 选择器文件的 selector。

        返回 (key, selector, 声明verified, 命中数)；n=-1 表示该 selector 语法本身报错。
        `sel` 省略时用 login.json（默认 self.sel）。blue/red 等选择器文件同样可传进来。
        含 `{i}` / `{i1}` 行模板的 selector 按「第 1 行」代入后计数
        （{i1}→1、{i}→0，D-R3-3），不再把模板报成语法错误（-1）。
        """
        out: list[tuple[str, str, bool, int]] = []
        root = sel if sel is not None else self.sel

        def _probe(sel_str: str) -> int:
            real = sel_str.replace("{i1}", "1").replace("{i}", "0")
            try:
                return self.page.locator(real).count()
            except Exception:  # noqa: BLE001
                return -1

        def walk(node: dict, path: str = ""):
            for k, v in node.items():
                if k.startswith("_"):
                    continue
                pp = f"{path}.{k}" if path else k
                if isinstance(v, dict):
                    if "selector" in v and isinstance(v["selector"], str):
                        out.append((pp, v["selector"], bool(v.get("verified")), _probe(v["selector"])))
                    elif "handle" in v and isinstance(v["handle"], str):
                        for kk in ("container", "handle", "text"):
                            if kk in v:
                                out.append((f"{pp}.{kk}", v[kk], bool(v.get("verified")), _probe(v[kk])))
                    else:
                        walk(v, pp)

        walk(root)
        return out

    def probe_login_selectors(self) -> list[tuple[str, str, bool, int]]:
        """向后兼容别名：检查 login.json。新代码请用 probe_selectors()。"""
        return self.probe_selectors()

    # ---- W-CAP22 步骤 2：退出登录（设计 §2.4；定标 docs\定标-退出登录-W-CAP22-20261208.md）----

    def _verify_logged_out(self) -> "bool | None":
        """L6 复核。门户 `/` 是公开首页（有会话也显示「登录」），不能用落点页判：
        CDP 附着 → probe_logged_in_fresh_page()（临时页点「登录」看落点）；
        非 CDP → 同一判据：门户点「登录」，落 tpass=已登出 / 落 loginb=仍在线。
        返回 True=仍在线 / False=确已登出 / None=无法判断。"""
        if self.attached_via_cdp and self.ctx:
            return bool(self.probe_logged_in_fresh_page())
        return self._portal_click_login() != "tpass"

    def _close_new_tabs(self, before: set[int]) -> None:
        """L5：关本任务期间新开的标签（开工前后标签集合差集），不误伤工作页与既有标签。"""
        ctx = self.ctx
        if ctx is None:
            return
        for p in list(ctx.pages):
            if id(p) not in before and p is not self.page:
                try:
                    p.close()
                except Exception:  # noqa: BLE001
                    pass

    def _logout_once(self, lsel: dict, steps: list[str]) -> bool:
        """L1–L4 一趟：回首页 → 悬停点「退出登录」→ 确认框两态 → 等落点。返回 False=本趟失败。"""
        isel = self.sel.get("identity_switch") or {}
        page = self.page
        # L1 回首页；落 tpass = 会话已无效 = 已登出，跳复核
        if self.goto_home() == "tpass":
            steps.append("L1 goto_home → tpass (already logged out)")
            return True
        # L2 悬停右上角脱敏姓名 → 悬停卡 → 点「退出登录」（menu_logout 定标 verified:true；
        #    定标：点击即跳转 <1s，无确认框、无原生 dialog；C6 前靠 dialog→accept 兜底）
        menu = isel.get("menu_logout") or {}
        if not menu.get("verified"):
            raise LogoutFailed("identity_switch.menu_logout 未定标，拒绝退出（零动作）")
        from bot.entity_switch import HOVER_NAME_RE, _HOVER_CAND_JS  # 复用 rev2 文本定位
        cands = page.evaluate(_HOVER_CAND_JS, HOVER_NAME_RE) or []
        if not cands:
            steps.append("L2 右上角未找到脱敏姓名候选")
            return False
        tgt = cands[0]
        mouse = getattr(page, "mouse", None)
        if mouse is not None:
            mouse.move(tgt["cx"], tgt["cy"])
        page.wait_for_timeout(600)
        if mouse is not None:
            mouse.move(tgt["cx"] + 4, tgt["cy"] + 4)   # 微移触发悬停（recon 同款）
        page.wait_for_timeout(1400)
        btn = page.locator(str(menu.get("selector") or "span.grBtnTitle")).filter(
            has_text=str(menu.get("text") or "退出登录"))
        btn.first.wait_for(state="visible", timeout=5000)
        btn.first.click(timeout=5000)
        steps.append("L2 clicked menu_logout")
        # L3 确认框两态（真机不出现；出现了点主按钮；C6 未定标前原生 dialog 靠全局 accept）
        conf_t = int(self.tax.get("logout_confirm_timeout_sec", 2))
        csel = (lsel.get("confirm_box") or {}).get("selector") or ".el-message-box"
        bsel = (lsel.get("confirm_primary") or {}).get("selector") or ".el-message-box__btns .el-button--primary"
        try:
            box = page.locator(csel)
            box.first.wait_for(state="visible", timeout=conf_t * 1000)
            page.locator(bsel).first.click(timeout=3000)
            steps.append("L3 confirm box confirmed")
        except Exception:  # noqa: BLE001
            steps.append("L3 no confirm box")
        # L4 等落点 ≤logout_land_timeout_sec：门户 / 或 tpass；仍停 /loginb = 失败
        land_t = int(self.tax.get("logout_land_timeout_sec", 15))
        deadline = time.time() + land_t
        while True:
            if "/loginb" not in (page.url or ""):
                steps.append(f"L4 landed: {page.url}")
                return True
            if time.time() >= deadline:
                steps.append("L4 landing timeout, still /loginb")
                return False
            page.wait_for_timeout(500)

    def logout(self) -> bool:
        """退出并复核确已登出（L0–L7）。成功 True；两次复核不过且清 cookie 后仍在线 → LogoutFailed。"""
        lsel = self.sel.get("logout") or (self.sel.get("identity_switch") or {}).get("logout") or {}
        steps: list[str] = []
        ctx = self.ctx
        before = {id(p) for p in ctx.pages} if ctx else set()
        portal = self.tax.get("portal_url")
        for attempt in (1, 2):
            try:
                ok = self._logout_once(lsel, steps)
            except LogoutFailed:
                raise
            except Exception as e:  # noqa: BLE001
                steps.append(f"L1-L4 attempt {attempt}: {type(e).__name__}: {e}")
                ok = False
            if ok:
                # L5 关新开标签 + 工作页回门户 /（不误伤既有标签；默认不清 cookie）
                self._close_new_tabs(before)
                try:
                    if portal:
                        self.page.goto(portal, wait_until="domcontentloaded", timeout=15000)
                        steps.append("L5 work page → portal /")
                except Exception as e:  # noqa: BLE001
                    steps.append(f"L5 goto portal failed: {type(e).__name__}: {e}")
            # L6 复核：fresh page 必须判「未登录」
            still = self._verify_logged_out()
            if still is False:
                for st in steps:
                    log.info("logout: %s", st)
                log.info("logout ok (attempt %d)", attempt)
                return True
            steps.append(f"L6 verify attempt {attempt}: still={still}")
        # L7 两次不过：清本浏览器 cookie（专用实例）再复核；仍在线 → LogoutFailed
        if ctx is not None:
            try:
                ctx.clear_cookies()
                steps.append("L7 cleared cookies")
            except Exception as e:  # noqa: BLE001
                steps.append(f"L7 clear_cookies failed: {e}")
            if self._verify_logged_out() is False:
                log.warning("logout: 站点退出两次复核不过，清 cookie 后复核通过")
                return True
        shot = self.screenshot("logout-fail")
        for st in steps:
            log.warning("logout: %s", st)
        raise LogoutFailed("退出登录复核仍在线（两次站点退出" +
                           ("+清 cookie" if ctx is not None else "") + "均未生效）", screenshot=shot)

    def abort_login(self) -> None:
        """登录失败收尾：不留半登录态——复核仍在线就退出（失败本身不抛）。"""
        try:
            still = self._verify_logged_out()
        except Exception:  # noqa: BLE001
            return
        if still is True:
            try:
                self.logout()
            except LogoutFailed as e:
                # W-CAP22 步骤 6：abort_login 退出失败记 logout_fail（成功并入 login_fail 不重复）
                try:
                    from .session_events import append as _se
                    _se(self.settings, "logout_fail",
                        entity_id=str(self.entity.get("entity_id") or ""),
                        person_id=str(self.entity.get("person_id") or ""),
                        reason=f"abort-login: {e}")
                except Exception:  # noqa: BLE001
                    pass
                log.warning("abort_login: %s", e)

    def _read_current_entity_id(self, deadline_s: int = 5) -> "str | None":
        """读当前登录主体 entity_id；读不到回首页再轮询 5s（§2.2）。返回 None=读不到。"""
        from bot.entity_switch import _poll_current_entity, current_entity_id
        try:
            cur = current_entity_id(self.settings, self.page and (self.page.evaluate(
                "() => (document.body && document.body.innerText || '')") or "") or "")
        except Exception:  # noqa: BLE001
            cur = None
        if cur:
            return cur
        try:
            if self.goto_home() == "tpass":
                return None
        except Exception:  # noqa: BLE001
            return None
        return _poll_current_entity(self, self.page, self.entity, deadline_s=deadline_s)

    def ensure_session(self, code_provider: CodeProvider | None = None) -> LoginResult:
        """W-CAP22 §2.2 开工身份检查（仅 on_demand 调用；persistent 仍走 ensure_logged_in）。

        probe 判在线并尽力读当前主体：
          在线且 = 申请主体 → reuse 直过（不登录、不发短信）；
          在线但 ≠ 申请主体 → 先 logout 清掉别人的会话，再走完整登录；
          在线但读不到（回首页重读 5s 仍空）→ 按「不符」处理（logout → 登录），
            绝不用身份不明的会话开票；
          离线 → ensure_logged_in。
        登录后只核对不切换：entity_switch.ensure_entity(allow_switch=False)
        （主体不符 → EntitySwitchFailed → 调用方落 waiting_entity）。
        """
        res = LoginResult(ok=False, reason="")
        self._last_session_reused = False   # W-CAP22 步骤 6：事件 kind reuse/login_ok 区分用
        target = self.entity.get("entity_id")
        cur: "str | None" = None
        was_online = False
        if self.attached_via_cdp and self.ctx:
            bg_ok = self.probe_logged_in_fresh_page()
            if bg_ok is False:
                res.steps.append("probe → tpass (offline)")
            elif bg_ok is True:
                was_online = True
                cur = str(getattr(self, "last_probe_entity", "") or "") or None
                if cur:
                    res.steps.append(f"probe online, entity={cur}")
                else:
                    # 在线但没读到主体 → 回首页重读 5s，仍读不到按「不符」处理
                    cur = self._read_current_entity_id()
            # None（无法判断）→ 按现状兜底走完整 ensure_logged_in
            if bg_ok is None:
                r = self.ensure_logged_in(code_provider)
                res.steps.extend(r.steps)
                if not r.ok:
                    res.reason, res.screenshot = r.reason, r.screenshot
                    return res
                ensure_ok, err = self._post_login_verify()
                if not ensure_ok:
                    raise err
                # R-023：登录成功 → 进程内操作人缓存（复用判断零成本）
                self._login_person_id = str(self.entity.get("person_id") or "") or None
                res.ok, res.reason = True, "logged in (probe unknown)"
                return res
        else:
            # 非 CDP：登录态判定照旧，在线则回首页读主体
            if self.is_logged_in():
                was_online = True
                cur = self._read_current_entity_id()
        if cur == target and cur is not None:
            # R-023：主体相符还不够——当前操作自然人 ≠ 请求人也不能复用
            #（不能把李强的会话给王芳的单）。操作人读不到/不唯一 → 按不符先退再登，
            # 绝不用操作人不明的会话开票。主体无 person_id（旧结构）跳过人员维度。
            want_pid = str(self.entity.get("person_id") or "")
            if want_pid:
                cur_pid = self._current_person_id()
                if cur_pid != want_pid:
                    res.steps.append(f"operator mismatch (session={cur_pid or 'unknown'} "
                                     f"≠ requested {want_pid})")
                    cur = None          # 落到下面「先退再登」分支
                else:
                    res.steps.append("session reuse (identity+operator match)")
                    self._last_session_reused = True
                    return LoginResult(ok=True, reason="session reuse", steps=res.steps)
            else:
                res.steps.append("session reuse (identity match)")
                self._last_session_reused = True
                return LoginResult(ok=True, reason="session reuse", steps=res.steps)
        if cur is not None or was_online:
            # 别人的会话（或在线但读不到按不符处理）→ 先退出再登录
            log.info("ensure_session: 当前登录 %s ≠ 申请 %s，先退出", cur or "读不到", target)
            try:
                self.logout()
                from .session_events import append as _se
                _se(self.settings, "logout_ok", entity_id=target,
                    person_id=str(self.entity.get("person_id") or ""),
                    reason="pre-login (退出别人的会话)")
            except LogoutFailed as e:
                from .session_events import append as _se
                _se(self.settings, "logout_fail", entity_id=target,
                    person_id=str(self.entity.get("person_id") or ""),
                    reason=f"pre-login: {e}")
                raise
            res.steps.append(f"logged out other/unclear session ({cur or 'unreadable'})")
        r = self.ensure_logged_in(code_provider)
        res.steps.extend(r.steps)
        if not r.ok:
            res.reason, res.screenshot = r.reason, r.screenshot
            return res
        ensure_ok, err = self._post_login_verify()
        if not ensure_ok:
            raise err
        # R-023：登录成功 → 进程内操作人缓存（复用判断零成本）
        self._login_person_id = str(self.entity.get("person_id") or "") or None
        res.ok, res.reason = True, "logged in"
        return res

    def _post_login_verify(self) -> "tuple[bool, Exception | None]":
        """登录后只核对不切换（§2.2）：主体不符 → EntitySwitchFailed（调用方落 waiting_entity）。"""
        from bot.entity_switch import ensure_entity
        try:
            ensure_entity(self, self.entity, allow_switch=False)
            return True, None
        except Exception as e:  # noqa: BLE001
            return False, e

    def _current_person_id(self) -> "str | None":
        """R-023：当前操作自然人——① 进程内缓存（本进程刚登录成功的人，命中零成本）；
        ② 缓存 miss（listener 重启后 / CLI 换人登过）→ 后台标签页读身份切换表
        按税号集合唯一匹配；读不到或不唯一 → None（按操作人不明处理）。"""
        cached = getattr(self, "_login_person_id", None)
        if cached:
            return str(cached)
        try:
            from .entity_switch import read_current_person_id
            return read_current_person_id(self)
        except Exception:  # noqa: BLE001
            return None
