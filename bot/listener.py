"""飞书长连接监听 + 开票 worker。

流程：群 @机器人 / 私聊 → Intake.handle → 回复
      「确认」→ 入队 → worker 线程串行 run_blue_invoice
      登录缺验证码 → 私聊财务要码（CodeWaiter）
      点选/人脸 → 发截图到原会话（notify 钩子）
      票面填好 → 发截图 → 等「Y」（ApproveWaiter）→ 提交 → 发结果 + PDF

Playwright sync 对象只能在创建它的线程里用，所以所有浏览器操作都在 worker 线程，
飞书回调线程只做解析/回复/喂等待器。
"""
from __future__ import annotations

import json
import logging
import queue
import re
import threading
import time
import traceback
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from . import config as C
from . import login_window as LW
from . import session_events as SE
from .bitable_sync import BitableSync
from .feishu_client import FeishuClient
from .intake_feishu import ApproveWaiter, CodeWaiter, FeishuDispatcher, Incoming, Intake, SeenStore
from .ledger import Ledger
from .tax_blue import ScoutRequired, run_blue_invoice

log = logging.getLogger(__name__)


def _pdf_path(rec: dict) -> str | None:
    files = rec.get("files") or {}
    p = files.get("pdf") if isinstance(files, dict) else None
    return p if p and Path(p).exists() else None


def build_event_handler(on_message) -> "object":
    """组装飞书事件处理器（D-R6-6）。

    坑：`EventDispatcherHandler.builder(...).register_p2_…` 返回的是 **builder 自身**
    （lark_oapi/event/dispatcher_handler.py:2079），必须再 `.build()`（:2677）才得到
    EventDispatcherHandler——漏掉的话 SDK 收到帧调 `_do_without_validation`
    （ws/client.py:361，方法只在 handler 上）就 AttributeError → 回 500 → 飞书重投。
    """
    import lark_oapi as lark
    return (lark.EventDispatcherHandler.builder("", "")
            .register_p2_im_message_receive_v1(on_message)
            .build())


def parse_probe_log(err_text: str) -> dict:
    """W-PROBE-REPORT：解析 listener .err 日志里的保活探测行 → 收线结论数据表。

    返回 {total, states{在线/掉线/无法判断: n}, interval_min, interval_max,
    first_online, last_online, first_offline(含落点), skip_lines, gaps}。
    gaps = 相邻间隔 >330s 的 (from, to, 秒) 列表（正常 300s + 耗时波动）。"""
    import re as _re
    from datetime import datetime as _dt
    pat = _re.compile(
        r"(\S+ \S+) INFO bot\.listener: 保活探测 \S+: (\S+) 落点=(\S+) 耗时=([\d.]+)s")
    rows = []
    for line in err_text.splitlines():
        m = pat.search(line)
        if m:
            rows.append((_dt.strptime(m.group(1), "%Y-%m-%d %H:%M:%S,%f"),
                         m.group(2), m.group(3), float(m.group(4))))
    states: dict[str, int] = {}
    for _, st, _, _c in rows:
        states[st] = states.get(st, 0) + 1
    gaps = []
    prev = None
    for ts, _st, _l, _c in rows:
        if prev is not None:
            gap = (ts - prev).total_seconds()
            if gap > 330:
                gaps.append((prev.strftime("%H:%M:%S"), ts.strftime("%H:%M:%S"), int(gap)))
        prev = ts
    online = [r for r in rows if r[1] == "在线"]
    offline = [r for r in rows if r[1] == "掉线"]
    skips = [l for l in err_text.splitlines() if "保活探测跳过" in l]
    return {
        "total": len(rows),
        "states": states,
        "interval_min": min((rows[i + 1][0] - rows[i][0]).total_seconds()
                            for i in range(len(rows) - 1)) if len(rows) > 1 else None,
        "interval_max": max((rows[i + 1][0] - rows[i][0]).total_seconds()
                            for i in range(len(rows) - 1)) if len(rows) > 1 else None,
        "first_online": online[0][0].strftime("%m-%d %H:%M:%S") if online else None,
        "last_online": online[-1][0].strftime("%m-%d %H:%M:%S") if online else None,
        "first_offline": (offline[0][0].strftime("%m-%d %H:%M:%S") + " 落点=" + offline[0][2]
                          if offline else None),
        "skip_lines": len(skips),
        "gaps": gaps,
    }


class InvoiceBot:
    def __init__(self, settings: dict, ledger: Ledger | None = None, client=None, dry_run: bool = False):
        self.s = settings
        self.ledger = ledger or Ledger(C.ledger_path(settings))
        C.ensure_dirs(settings)
        self.client = client or FeishuClient(settings)
        self.dispatcher = FeishuDispatcher(self.client)
        self.bitable = BitableSync(self.client, self.ledger, settings)
        # W-CAP21 ①a：转 cancelled / reset → 同步多维表（超时自动取消、人工 reset 不再漏同步）
        from .bitable_sync import install_change_hook
        install_change_hook(self.ledger, self.client, settings)
        self.seen = SeenStore(C.data_dir(settings) / "seen.json")
        self.intake = Intake(settings, self.ledger, self.client, seen=self.seen,
                             on_confirmed=self.enqueue,
                             queue_info=lambda: self.queue_info())
        # W-HUMAN1：人工辅助点选 ask（listener 事件流路径）——登记 waiters+client
        from . import captcha_human as _CH
        _CH.set_listener_context(self.intake, self.client)
        self.dry_run = dry_run
        self.q: "queue.Queue[str]" = queue.Queue()
        self._seen_group_chats: set[str] = set()   # W3b：运行期见过的群（退回发群候选）
        self.worker = threading.Thread(target=self._worker_loop, name="invoice-worker", daemon=True)
        self.current: str | None = None
        self._offline_notified: dict[str, float] = {}   # eid → 上次掉线通知（共享给 settle）
        self._relogin_fail_notify: dict[str, list[float]] = {}   # W-CAP18：失败通知 2 条/小时/主体
        # W-CAP18 必修：复探与保活探测串行化（两个后台临时页不能同时打门户）
        self._probe_lock = threading.Lock()
        # W-CAP18 必修：settle（含 5–8s 复探）进行中 → worker 闸门继续阻塞
        self._relogin_settling = False
        # W-CAP13-A：自动重登（tax.auto_relogin 开关在 AutoRelogin.should_start 里判）
        from .auto_relogin import AutoRelogin
        self.relogin = AutoRelogin(settings)

    # ---------- 入队 / worker ----------
    def queue_info(self) -> dict:
        """W-QueueLock：忙碌登记卡片用的只读快照 {"current","ahead"}（不碰队列本体，
        仅在 queue_info 一处读 q.queue 内部属性，读时持 mutex）。"""
        current_short = None
        if self.current:
            current_short = Intake.short_id(self.current)
        ahead = 0
        try:
            with self.q.mutex:
                ahead = len(self.q.queue)
        except Exception:  # noqa: BLE001
            ahead = 0
        return {"current": current_short, "ahead": ahead}

    def enqueue(self, request_id: str) -> None:
        try:
            self.ledger.update(request_id, queued_once=True)   # 孤儿清扫的「已入队」标记
        except Exception as e:  # noqa: BLE001
            log.warning("queued_once 标记失败 %s: %s", request_id, e)
        self.q.put(request_id)
        log.info("入队 %s（队列 %d）", request_id, self.q.qsize())

    def _worker_loop(self) -> None:
        while True:
            request_id = self.q.get()
            # W-CAP13-A：重登进行中不开票——队列照收，闸门只等状态清空（settle 在
            # relogin_loop 守护线程，复审 A：闸门不再自己 poll）
            self._wait_relogin_gate()
            self.current = request_id
            try:
                self._run_one(request_id)
            except Exception as e:  # noqa: BLE001
                from bot.session_lock import SessionLocked
                if isinstance(e, SessionLocked):
                    # W-CAP22 收尾包 2：会话被 items scan 等持有——不发群、不计登录失败，
                    # 5 分钟后自动回队（设计 §4.3 F：锁释放后下一单照常）
                    log.warning("%s 拿不到会话锁（%s），5 分钟后回队", request_id, e)
                    t = threading.Timer(300.0, lambda: self.enqueue(request_id))
                    t.daemon = True
                    t.start()
                else:
                    log.error("worker 处理 %s 异常: %s\n%s", request_id, e, traceback.format_exc())
                    self._safe_send(request_id, f"❌ {request_id} 处理异常：{type(e).__name__}: {e}")
            finally:
                self.current = None
                self.q.task_done()

    def _chat_of(self, request_id: str) -> str:
        rec = self.ledger.get(request_id) or {}
        return rec.get("chat_id") or ""

    def _safe_send(self, request_id: str, text: str, image: str | None = None,
                   file: str | None = None, images: list[str] | None = None) -> None:
        chat_id = self._chat_of(request_id)
        if not chat_id:
            return
        try:
            for img in (images or []):
                if img and Path(img).exists():
                    self.client.send_image(chat_id, self.client.upload_image(img))
            if image and Path(image).exists():
                self.client.send_image(chat_id, self.client.upload_image(image))
            if file and Path(file).exists():
                self.client.send_file(chat_id, self.client.upload_file(file))
            if text:
                self.client.send_text(chat_id, text)
        except Exception as e:  # noqa: BLE001
            log.warning("发送结果失败: %s", e)

    @property
    def _session_mode(self) -> str:
        """W-CAP22：tax.session_mode（缺省 persistent = 旧行为）。"""
        return str((self.s.get("tax") or {}).get("session_mode") or "persistent")

    def _make_code_provider(self, request_id: str, ent: dict, reviewers: list[str],
                            applicant_name: str | None = None):
        """W-CAP22 步骤 4a：取码 provider 工厂。
        on_demand：优先「验证码接收中心」群（按自然人 code_chat_id/code_senders 自动取，
        不用财务私聊回）；自检失败退回私聊。persistent：维持现状私聊通道。

        W-CodeFirst（用户 12-11 11:0x 批准）：群通道先**独占**等待
        tax.sms_group_first_sec（默认 60s）——窗内拿到群码一条私聊都不发；
        超窗仍无码才发私聊求助，之后两路并行、先到先用，总时限仍是
        sms_code_timeout_sec（自进入取码起算）。"""
        timeout = int(self.s["tax"].get("sms_code_timeout_sec", 300))
        gp = None
        if self._session_mode == "on_demand":
            try:
                from bot.feishu_code import build_provider
                gp = build_provider(self.s, ent, check=True)
            except Exception as e:  # noqa: BLE001  FeishuCodeError/配置缺失 → 私聊兜底
                log.warning("%s 群取码自检失败，退回私聊: %s", request_id, e)
                self._safe_send(request_id,
                                f"⚠️ {Intake.short_id(request_id)}：群取码不可用（{e}），本单验证码退回私聊索取。")

        # 私聊 CodeWaiter 兜底（现状不动：只认财务、只认私聊）。
        # holder：供并行期「群先到 → 取消私聊等待器」（W-CodeFirst ⑤）。
        def _p2p(entity: dict, msg: str, holder: dict | None = None) -> str | None:
            waiter = CodeWaiter(timeout, allowed_open_ids=reviewers)
            if holder is not None:
                holder["waiter"] = waiter
            self.intake.waiters.append(waiter)
            bot = C.bot_display_name(self.s)
            # W-QueueLock（E 文案）：带短号与申请人，写明只认私聊
            head = (f"【{Intake.short_id(request_id)} · "
                    f"{str(applicant_name or '申请人')}的申请 · "
                    f"{entity.get('name', '')}】")
            text = (f"{head}{msg}\n"
                    f"请**私聊**【{bot}】回复验证码数字（点机器人头像 → 发消息；{timeout // 60} 分钟内有效）。")
            sent = 0
            for oid in reviewers:
                try:
                    self.client.send_text(oid, text, receive_id_type="open_id")
                    sent += 1
                except Exception as e:  # noqa: BLE001
                    log.warning("私聊 %s 失败: %s", oid, e)
            if not sent:
                self._safe_send(request_id, "⚠️ 没有可用的财务 open_id，无法索要验证码。请检查 settings.yaml 的 finance_open_ids。")
            log.info("等待验证码（%ds）", timeout)
            code = waiter.wait(timeout)
            if waiter in self.intake.waiters:
                self.intake.waiters.remove(waiter)
            return code

        if gp is None:
            return _p2p

        # W-CodeFirst：群优先窗口 + 两路并行先到先用（不再在 with 块内 return）
        import concurrent.futures as cf
        import time as _t
        first_sec = max(0, int((self.s["tax"] or {}).get("sms_group_first_sec", 60)))

        def _combined(entity: dict, msg: str) -> str | None:
            t0 = _t.monotonic()
            ex = cf.ThreadPoolExecutor(max_workers=2)
            holder: dict = {}
            try:
                f_gp = ex.submit(gp, entity, msg)
                # —— 阶段 1：群通道独占 first_sec（0=跳过，立即发私聊；边界⑥回滚口径）——
                code = None
                if first_sec > 0:
                    try:
                        code = f_gp.result(timeout=first_sec)
                    except cf.TimeoutError:
                        pass
                    except Exception as e:  # noqa: BLE001  群运行期异常 → 私聊兜底
                        log.warning("%s 群取码运行期异常，退回私聊: %s", request_id, type(e).__name__)
                else:
                    try:
                        code = f_gp.result(timeout=0)   # 已完成才有值（0 秒独占窗）
                    except cf.TimeoutError:
                        pass
                    except Exception:  # noqa: BLE001
                        code = None
                # —— 阶段 2：超窗仍无码 → 发私聊求助，两路并行先到先用 ——
                f_p2p = ex.submit(_p2p, entity, msg, holder)
                remaining = max(5.0, timeout - (_t.monotonic() - t0))
                for fut in cf.as_completed([f_gp, f_p2p], timeout=remaining):
                    try:
                        c = fut.result()
                    except Exception:  # noqa: BLE001
                        c = None
                    if c:
                        w = holder.get("waiter")
                        if w is not None and hasattr(w, "cancel"):
                            w.cancel()               # 私聊等待器取消（线程自行移出）
                        return c
            finally:
                ex.shutdown(wait=False, cancel_futures=True)
            return None

        return _combined

    def _run_one(self, request_id: str) -> None:
        rec = self.ledger.get(request_id) or {}
        ent = C.get_entity(self.s, rec.get("entity_id")) if rec.get("entity_id") else C.default_entity(self.s)
        # R-023：选人只在这里决定一次——申请人映射命中且挂在该主体 → 其账号，否则主自然人；
        # 之后本单用「有效主体」（覆盖 person_id），TaxSession/事件/冷却/额度/取码全跟随
        _rp = C.resolve_login_person(self.s, ent, rec.get("applicant_open_id"))
        _pid = str(_rp["person_id"] or "")
        if _pid and _pid != str(ent.get("person_id") or ""):
            ent = C.effective_entity(self.s, ent, _pid)
        if _pid:
            try:
                self.ledger.update(request_id, login_person_id=_pid,
                                   login_person_source=_rp["source"])
            except Exception as e:  # noqa: BLE001
                log.warning("login_person 落台账失败 %s: %s", request_id, e)
        chat_id = self._chat_of(request_id)
        fs = self.s["feishu"]
        # D-1 = b：复核（Y → 提交开票）白名单 = 财务 + 全局 approvers，**绝不含申请人**。
        # 也不复用 allowed_users（那是"谁能申请"）。空列表时 ApproveWaiter 会 fail-closed。
        reviewers = C.reviewer_open_ids(self.s, ent)
        if not reviewers:
            log.error("%s 主体 %s 没有复核人（finance_open_ids/approvers 皆空），复核门将拒绝所有人",
                      request_id, ent.get("entity_id"))

        def notify(text: str, shot: str | None = None) -> None:
            self._safe_send(request_id, f"🙋 需要人工接力（{ent['name']}）：\n{text}", image=shot)

        code_provider = self._make_code_provider(request_id, ent, reviewers,
                                                 applicant_name=rec.get("applicant_name"))

        def approve(r: dict, screenshot: str | None) -> object:
            """三态：True=财务回 Y；"no"=财务回 N；"timeout"=超时（h2：note 可区分）。"""
            timeout = int(fs.get("approve_timeout_sec", 600))
            waiter = ApproveWaiter(chat_id, fs["approve_keyword"], timeout, allowed_open_ids=reviewers)
            self.intake.waiters.append(waiter)
            bot = C.bot_display_name(self.s)
            gate_line = ("按当前策略停在开具前，不真开"
                         if not bool(self.s.get("tax", {}).get("allow_real_issue", False))
                         else "进入开具环节，将真实开具")
            # W2 ③：截止时刻写 HH:MM:SS，超时后果明说
            deadline = (datetime.now() + timedelta(seconds=timeout)).strftime("%H:%M:%S")
            # W5：两张图——预览在前、票面在后；预览降级（None/文件丢失）→ 一张票面 + 旧措辞
            preview = r.get("preview_screenshot")
            have_prev = bool(preview) and Path(preview).exists()
            if have_prev:
                tip = (f"🧾 {request_id} 票面已填好，请**财务**核对（{'试填 dry-run' if self.dry_run else '未提交'}）。\n"
                       f"第一张：**发票预览**（开出来长这样；发票号码「-」表示尚未开具）。\n"
                       f"第二张：填好的票面（填了什么）。价税合计 "
                       f"{r.get('page_totals', {}).get('total_with_tax')}。\n")
            else:
                tip = (f"🧾 {request_id} 票面已填好，请**财务**核对（{'试填 dry-run' if self.dry_run else '未提交'}）。"
                       f"截图是填好的票面，请核对。\n"
                       f"价税合计 {r.get('page_totals', {}).get('total_with_tax')}。\n")
            tip += (f"请**财务**核对后回复（群里不带 @ 我收不到）：\n"
                    f"• 「@{bot} {fs['approve_keyword']}」→ {gate_line}\n"
                    f"• 「@{bot} N」→ 取消本单\n"
                    f"⏰ 截止 {deadline}（{timeout // 60} 分钟内有效，超时自动按「取消」处理）")
            self._safe_send(request_id, tip,
                            images=[preview, screenshot] if have_prev else [screenshot])
            log.info("等待复核（%ds），复核人=%s", timeout, reviewers)
            val = waiter.wait(timeout)
            if waiter in self.intake.waiters:
                self.intake.waiters.remove(waiter)
            # W-BIT2：复核人采集——Y 和 N 都记（超时不记，没有复核人）
            if val in ("yes", "no") and getattr(waiter, "approved_by", None):
                try:
                    self.ledger.update(request_id, approved_by=waiter.approved_by)
                except Exception as e:  # noqa: BLE001   台账采集失败不影响复核流程
                    log.warning("approved_by 写入失败 %s: %s", request_id, e)
            if val == "yes":
                return True
            return "timeout" if val is None else "no"

        # R-021：窗外零浏览器接触——拦在 run_blue_invoice 之前，转 waiting_login 挂起
        if not LW.in_login_window(settings=self.s):
            st = LW.window_state(settings=self.s)
            resume_at = st["next_start"].strftime("%m-%d %H:%M")
            already = (rec.get("hold_reason") == "outside_login_window")
            if not already:
                from .ledger import now_iso as _held_iso
                self.ledger.transition(
                    request_id, "waiting_login",
                    note=f"非工作时间，将于 {resume_at} 自动开票",
                    hold_reason="outside_login_window",
                    resume_at=st["next_start"].isoformat(),
                    waiting_login_since=_held_iso())
                SE.append(self.s, "held", entity_id=rec.get("entity_id") or "",
                          request_id=request_id, reason="outside_login_window")
                self._safe_send(request_id,
                                f"🕐 {request_id} 已受理，非工作时间，"
                                f"将于 {resume_at} 自动开票")
            return
        # R-022：窗内才计额度（窗外上一分支已拦，不计）——满了挂 waiting_login，
        # 不发消息、不计失败、不冷却、不取锁、不建 TaxSession
        from . import login_cap as LC
        _cap_pid = str(rec.get("login_person_id") or (rec.get("entity_id") and ent.get("person_id")) or "")
        _cap = LC.login_cap_state(self.s, _cap_pid)
        if _cap["capped"]:
            already = (rec.get("hold_reason") == "login_hourly_cap")
            if not already:
                from .ledger import now_iso as _held_iso2
                self.ledger.transition(
                    request_id, "waiting_login",
                    note=f"登录额度已满（{_cap['used']}/{_cap['max']}），"
                         f"将于 {_cap['resume_at'][:16].replace('T', ' ')} 自动续跑",
                    hold_reason="login_hourly_cap",
                    resume_at=_cap["resume_at"],
                    waiting_login_since=_held_iso2())
                SE.append(self.s, "held", entity_id=rec.get("entity_id") or "",
                          request_id=request_id, reason="login_hourly_cap")
            return
        # W-QueueLock：轮到开工通知（C 文案；开关关=不发）。带短号与申请人。
        _app = str(rec.get("applicant_name") or "申请人")
        if bool(self.s.get("feishu", {}).get("queue_notice", True)):
            self._safe_send(request_id,
                            f"开始处理 {Intake.short_id(request_id)}"
                            f"（{_app}的申请），填好发预览。")
        # W-HUMAN1 群通道：把来源群与申请主体登记给辅助点选（发求助图到本群、
        # 可协助人 = Y 门复核名单 ∪ captcha_human_assist_open_ids）
        from . import captcha_human as _CH
        _CH.update_listener_context(chat_id=chat_id, entity=ent,
                                    short=Intake.short_id(request_id),
                                    applicant_name=_app)
        _pre_errs = self._preflight_local(rec)
        if _pre_errs:
            det = "；".join(_pre_errs)
            self.ledger.transition(request_id, "failed",
                                   error=f"本地预检未过：{det}", note="本地预检（未登录税局）")
            self._safe_send(request_id,
                            f"❌ {request_id} 申请要素有问题，未开始（也没有登录税局）：\n"
                            f"• " + "\n• ".join(_pre_errs) +
                            f"\n修正后请重新发一条申请。")
            return
        self._safe_send(request_id, f"🚀 开始处理 {request_id}（{'dry-run' if self.dry_run else '正式开票'}）…")
        try:
            out = run_blue_invoice(self.s, self.ledger, request_id, dry_run=self.dry_run,
                                   approve=approve, code_provider=code_provider, notify=notify)
        except ScoutRequired as e:
            self._safe_send(request_id, f"❌ 页面选择器未固化，无法自动开票：{e}")
            return
        rec = self.ledger.get(request_id) or out
        status = rec.get("status")
        shot = rec.get("screenshot")
        pdf = _pdf_path(rec)
        try:
            # W-BIT2：终态把预览截图一并进「预览截图」列（W5 已生成，此前无列）
            preview = rec.get("preview_screenshot") if status in {"failed", "needs_manual_check", "filled"} else None
            self.bitable.sync(rec, screenshot=shot if status in {"failed", "needs_manual_check", "filled"} else None,
                              pdf=pdf, preview=preview)
        except Exception as e:  # noqa: BLE001
            log.warning("bitable 同步失败: %s", e)
        if status == "waiting_entity":
            self._notify_waiting_entity(rec)
        if status == "delivered":
            from .bitable_sync import delivery_method_text   # W-CAP16 ③：人读文本
            files = rec.get("files") or {}
            em = rec.get("email_delivery") or {}
            text = "✅ 开票成功 %s\n发票号码：%s\n价税合计：%s\n交付：%s" % (
                request_id, rec.get("invoice_no"), rec.get("total_with_tax"),
                delivery_method_text(rec) or rec.get("delivery_method"))
            if em.get("email"):
                text += "（邮箱 %s，状态 %s）" % (em.get("email"), em.get("status"))
            if files:
                text += "\n附件：" + "、".join(Path(p).name for p in files.values() if p)
            self._safe_send(request_id, text, file=pdf)
        elif status == "issued":
            self._safe_send(request_id, f"✅ 已开票 {request_id} 发票号码 {rec.get('invoice_no')}，交付未完成，请人工交付。", file=pdf)
        elif status == "filled":
            self._safe_send(request_id, f"🧾 dry-run 完成 {request_id}：票面已填好未提交（价税合计 {rec.get('page_totals', {}).get('total_with_tax')}）。", image=shot)
        elif status == "failed":
            # W2 ⑤：大白话失败消息——runner.py 只留管理员括号小字
            self._safe_send(request_id,
                            f"❌ {request_id} 开票失败：{rec.get('error')}\n"
                            f"这张单没有开出来，可修正后重新申请。未开票；如需重用本单请联系管理员。\n"
                            f"（管理员：runner.py reset {request_id} 后可重跑）",
                            image=shot)
        elif status == "needs_manual_check":
            self._safe_send(request_id, f"⚠️ {request_id} 提交结果不明：{rec.get('error')}\n已停止自动重试。请到税局「全量发票查询」核实，然后用 `runner.py resolve {request_id} --issued <发票号>` / `--cancelled` / `--failed --note <原因>` 处置。", image=shot)
        elif status == "cancelled":
            note = rec.get("note") or ""   # D-R6-1：闸拦四要素 note 财务在群里也要看得到
            if rec.get("paused_before_issue"):
                # W-CAP8 ③：硬闸停驻不再说「已取消」——票面已填好，等人工点「发票开具」
                self._safe_send(request_id, f"⏸ {Intake.short_id(request_id)} 已停在开具前：复核已通过、"
                                f"票面已填好在浏览器标签页里，请人工核对后点「发票开具」。")
            elif "超时" in note:
                # W2 ④：超时取消——大白话说清后果
                text = f"🛑 {request_id} 已取消：{note}。未开票。要重新开票请重新发申请。"
            else:
                text = f"🛑 {request_id} 已取消。{note}".rstrip()
            if not rec.get("paused_before_issue"):
                self._safe_send(request_id, text)
        else:
            self._safe_send(request_id, f"{request_id} 状态：{status}")

    # ---------- 事件入口 ----------
    def on_event(self, ev) -> None:
        # W-CAP8：去重标记挪到处理成功后打（handle 不再预标记）——处理链失败时
        # 飞书重投/用户重发同 message_id 才能重跑；失败必须有 log.error + 用户回执
        msg = None
        ok = False
        try:
            msg = parse_event_safe(ev)
            if msg is None:
                return
            # D-R6-3：成功路径留一行可见日志（此前完全静默，联调时无法对账消息是否到达）
            log.info("收到消息 chat_id=%s sender=%s text=%r",
                     msg.chat_id, msg.open_id, (msg.text or "")[:40])
            if msg.is_group and msg.chat_id:
                self._seen_group_chats.add(msg.chat_id)   # W3b：退回发群候选
            # W3 路径 2（Q3）：群内 @机器人 且发信人在 approvers/allowed_users →
            # 学习其本应用 open_id（掉线通知等私聊的收件人）
            if msg.is_group and msg.open_id:
                trusted = set((self.s.get("feishu") or {}).get("approvers") or []) | \
                          set((self.s.get("feishu") or {}).get("allowed_users") or [])
                if msg.open_id in trusted:
                    learn_open_ids(self.s, {msg.open_id: getattr(msg, "union_id", "") or ""})
            for r in self.intake.handle(msg):
                self.dispatcher.send(r)
            ok = True
        except Exception as e:  # noqa: BLE001
            log.error("处理飞书事件异常: %s\n%s", e, traceback.format_exc())
            try:  # W-CAP8：失败也要回执用户（可重发重跑），不留静默黑洞
                if msg is not None and getattr(msg, "message_id", None):
                    self.dispatcher.send(self.intake.error_reply(msg, type(e).__name__))
            except Exception:  # noqa: BLE001
                log.error("失败回执发送也失败", exc_info=True)
        finally:
            if (ok and msg is not None and getattr(self.intake, "seen", None)
                    and getattr(msg, "message_id", None)):
                self.intake.seen.add(msg.message_id)

    # ---------- 保活（WP6） ----------
    def _direct_reachable(self) -> bool:
        """W-PROXY：主机侧直连自检——socket 到税局门户 host:8443，不经浏览器/系统代理。
        探测「无法判断」且异常带 ERR_CONNECTION_CLOSED/ERR_PROXY 时用它分辨
        「本机代理故障」（直连通）vs「税局/网络不可达」（直连也不通）。"""
        import socket
        from urllib.parse import urlparse
        host = urlparse(self.s.get("tax", {}).get("portal_url", "")).hostname or ""
        try:
            conn = socket.create_connection((host, 8443), timeout=5)
            conn.close()
            return True
        except Exception:  # noqa: BLE001
            return False

    def _proxy_failure_reason(self) -> str | None:
        """探测无法判断时：异常含连接类错误且主机直连可达 → 判「本机代理故障」。
        返回原因文案或 None。"""
        err = getattr(self, "_last_probe_error", "") or ""
        marks = ("ERR_CONNECTION_CLOSED", "ERR_PROXY", "ERR_TUNNEL_CONNECTION_FAILED",
                 "ERR_CONNECTION_RESET")
        if not any(m in err for m in marks):
            return None
        if self._direct_reachable():
            return "本机代理故障（直连可达，浏览器/SDK 经代理出网失败）"
        return "税局/网络不可达（直连也不通）"

    def _probe_once(self, entity_id: str) -> bool | None:
        """探测一次并留一行可对账的 INFO（W-KEEP1，架构师保活重估 §2）：
        结果 / 落点（URL 去 query+fragment）/ 耗时 / 登录后 N 分钟 / 最后活动后 N 分钟。
        异常也打 INFO「无法判断」而不是只 WARNING。返回值语义同 probe_alive。"""
        from . import login_state as LS
        t0 = time.monotonic()
        err = ""
        try:
            # W-CAP18 必修：复探（settle）与保活探测共用一把锁——两个线程同时开
            # 后台临时页打门户会互相干扰（落点错乱/并发登录嫌疑）。锁只包探测本体。
            lock = getattr(self, "_probe_lock", None)
            if lock is not None:
                with lock:
                    alive = self.probe_alive(entity_id)
            else:
                alive = self.probe_alive(entity_id)
        except Exception as e:  # noqa: BLE001   probe_alive 已兜底，这里防御
            alive, err = None, f"（{type(e).__name__}: {re.sub(r'[?#].*$', '', str(e))}）"
        cost = time.monotonic() - t0
        result = {True: "在线", False: "掉线", None: "无法判断"}[alive]
        landed = re.sub(r"[?#].*$", "", getattr(self, "_last_probe_landed", "") or "")
        if alive is None:
            reason = self._proxy_failure_reason()
            if reason:
                result += f"（{reason}）"
        login_min = LS.minutes_since(self.s, entity_id, "login_at")
        act_min = LS.minutes_since(self.s, entity_id, "last_activity_at")
        cur_entity = getattr(self, "_last_probe_entity", "") or "未知"
        log.info("保活探测 %s: %s 当前身份=%s 落点=%s 耗时=%.1fs 登录后=%s 最后活动后=%s%s",
                 entity_id, result, cur_entity, landed or "未知", cost,
                 f"{login_min} 分钟" if login_min is not None else "未知",
                 f"{act_min} 分钟" if act_min is not None else "未知", err)
        return alive

    def probe_alive(self, entity_id: str, session=None) -> bool | None:
        """对一个主体做轻量登录态探测。返回 True=在线 / False=掉线 / None=无法判断。

        只读 `is_logged_in()`，不重登（人工点选验证码红线不变）。
        session 可注入（测试用），省略时临时开一个 TaxSession。
        """
        ent = C.get_entity(self.s, entity_id)
        landed = ""
        self._last_probe_error = ""
        self._last_probe_entity = ""   # W-CAP20 步骤 3：本次探测读到的当前身份（尽力读）
        if session is not None:
            try:
                # D-R6-2：优先走独立临时标签页探测（注入的替身没实现时回退旧判据）
                probe = getattr(session, "probe_logged_in_fresh_page", None)
                out = probe() if probe else bool(session.is_logged_in())  # None=无法判断，原样透传（D-R6-4）
                landed = getattr(session, "last_probe_landed_url", "")
                self._last_probe_landed = landed
                self._last_probe_entity = str(getattr(session, "last_probe_entity", "") or "")
                return out
            except Exception as e:  # noqa: BLE001
                # W-KEEP2：异常文本也可能带 URL query/fragment，同款脱敏后再入日志
                # W-PROXY：留存原始串供「本机代理故障」直连自检分类
                self._last_probe_error = str(e)
                log.warning("保活探测 %s 失败: %s",
                            entity_id, re.sub(r"[?#].*$", "", str(e)))
                self._last_probe_landed = ""
                return None
        try:
            from .tax_session import ProfileLocked, TaxSession
            with TaxSession(self.s, ent, headless=True) as sess:
                # D-R6-2：CDP 附着（共享浏览器，工作页可能停在票面页 dppt 域）→ 用临时
                # 标签页探测，避免把页面位置误判成掉线；自启浏览器路径行为不变。
                if sess.attached_via_cdp:
                    out = sess.probe_logged_in_fresh_page()   # True/False/None 原样透传（D-R6-4）
                else:
                    out = bool(sess.is_logged_in())
                landed = getattr(sess, "last_probe_landed_url", "")
                self._last_probe_landed = landed
                self._last_probe_entity = str(getattr(sess, "last_probe_entity", "") or "")
                return out
        except ProfileLocked as e:
            # profile 被占用说明浏览器正开着，判不了但也不代表掉线
            log.info("保活探测跳过 %s: %s", entity_id, e)
            self._last_probe_landed = ""
            return None
        except Exception as e:  # noqa: BLE001
            # W-KEEP2 + W-PROXY：异常文本脱敏，并留存原始串供「本机代理故障」分类
            self._last_probe_error = str(e)
            log.warning("保活探测 %s 异常: %s",
                        entity_id, re.sub(r"[?#].*$", "", str(e)))
            self._last_probe_landed = ""
            return None

    def notify_offline(self, entity_id: str, *, reason: str | None = None,
                       offline_stage: str = "plain") -> None:
        """登录态掉线 → 通知财务/复核人。W3：私聊全失败/无收件人时退回发群。
        W-CAP13-A 文案三态：detected=掉线已发现；started=已开始自动重登；
        ok=已自动重登；failed/blocked=自动重登未成/未启动（带原因）；plain=旧行为。"""
        ent = C.get_entity(self.s, entity_id)
        cause = f"（{reason}）" if reason else ""
        heads = {
            "detected": f"⚠️ 【{ent['name']}】税务网站登录已过期{cause}（保活探测发现）。",
            "started": f"🔁 【{ent['name']}】掉线，已开始自动重登（≤6 分钟，完成后另行通知）。",
            "ok": f"✅ 【{ent['name']}】已自动重登成功，机器人恢复可用。",
            "failed": f"❌ 【{ent['name']}】自动重登失败{cause}。",            "blocked": f"⚠️ 【{ent['name']}】登录已过期，未启动自动重登{cause}。",
            "plain": f"⚠️ 【{ent['name']}】税务网站登录已过期{cause}（保活探测发现），机器人暂时无法开票。",
        }
        tail = {
            "detected": "\n正在尝试自动重登（自动识别点选验证码+飞书取短信码），完成后另行通知。",
            "started": "",
            "ok": "",
            "failed": ("\n请检查后人工在机器人浏览器重登（账密自动填，验证码/短信按提示）。\n"
                       "原因见步骤行与日志：logs/auto-relogin/。\n"
                       f"登录成功后不用回复，约 {int(self.s['tax'].get('keepalive_sec') or 300) // 60} 分钟内自动恢复。"),
            "blocked": ("\n请在机器人浏览器重新登录税局（账密会自动填，按提示完成验证码/短信即可）。\n"
                        f"登录成功后不用回复，约 {int(self.s['tax'].get('keepalive_sec') or 300) // 60} 分钟内自动恢复。"),
            "plain": ("\n请在机器人浏览器重新登录税局（账密会自动填，按提示完成验证码/短信即可）。\n"
                      "（机器人不会自动重登，避免触发验证码锁定）"),
        }
        text = heads.get(offline_stage, heads["plain"]) + tail.get(offline_stage, tail["plain"])
        # W-CAP18：私聊路径默认关（finance_open_ids 是别应用 open_id，私聊必 99992361
        # cross app 报错）——notify_offline_p2p=false 时跳过私聊直接发群；开时保留旧行为。
        p2p_on = bool((self.s.get("feishu") or {}).get("notify_offline_p2p", False))
        sent = 0
        if p2p_on:
            recipients = list(C.finance_open_ids(self.s, ent))
            for oid in ((self.s.get("feishu") or {}).get("approvers") or []):
                if oid and oid not in recipients:
                    recipients.append(oid)
            for oid in known_open_ids(self.s):
                if oid not in recipients:
                    recipients.append(oid)
            for oid in recipients:
                try:
                    self.client.send_text(oid, text, receive_id_type="open_id")
                    sent += 1
                except Exception as e:  # noqa: BLE001
                    log.warning("掉线通知私聊失败: %s", e)   # 不打印 open_id
        if sent == 0:
            # W-CAP18 群次序（用户 12-07 14:04 改定）：allowed_chats 非空用它 →
            # 否则机器人见过的业务群 → 都没有才放弃。
            # W-CAP20 步骤 2 必补：排除集合 = 所有自然人取码群 ∪ 旧位置 login.code_chat_id
            # （验证码群只读不写，永不作为通知目标——红线，防取码群挪到自然人后漏排）。
            excluded = set(C.all_code_chat_ids(self.s))
            chats = [c for c in (self.s.get("feishu") or {}).get("allowed_chats") or []
                     if c and c not in excluded]
            if not chats:
                chats = [c for c in self._known_group_chats() if c and c not in excluded]
            for cid in chats:
                try:
                    self.client.send_text(cid, text)
                    sent += 1
                except Exception as e:  # noqa: BLE001
                    log.warning("掉线通知发群失败 %s: %s", cid[:8], e)
            if sent:
                log.warning("掉线通知已发群（%d 群）", sent)
            else:
                log.warning("掉线通知无群可发（allowed_chats 空、未见过业务群）——请检查配置")
        log.warning("主体 %s 登录态掉线，已通知 %d 处", entity_id, sent)

    def _known_group_chats(self) -> list[str]:
        """机器人实际见过的群：ledger 里 source=群聊 的 chat_id ∪ 运行期 on_event 记下的群。"""
        out: list[str] = []
        for cid in getattr(self, "_seen_group_chats", set()):
            if cid and cid not in out:
                out.append(cid)
        try:
            for rec in self.ledger.list():
                cid = rec.get("chat_id") or ""
                if cid and rec.get("source") == "群聊" and cid not in out:
                    out.append(cid)
        except Exception as e:  # noqa: BLE001
            log.warning("读 ledger 群记录失败: %s", e)
        return out

    def keepalive_loop(self, entity_ids: list[str] | None = None) -> None:
        """后台线程：每隔 tax.keepalive_sec 探测一次，掉线就通知。

        keepalive_sec<=0 时整个功能关闭。默认探测所有主体一次。
        W-NOTIFY2：同一掉线事件只通知一次——False 且距上次通知 <60 分钟只打 INFO；
        True 清除已通知状态；None 不通知不清状态。状态在实例内存（不落盘）。
        W-CAP13-A：某主体重登进行中跳过它的探测（CDP 临时页会和登录子进程抢浏览器）。
        """
        interval = int(self.s["tax"].get("keepalive_sec") or 0)
        if interval <= 0:
            log.info("tax.keepalive_sec<=0，保活探测未启用")
            return
        ids = entity_ids if entity_ids is not None else [e["entity_id"] for e in self.s["entities"]]
        notified_offline = self._offline_notified   # W-CAP13-A：与 relogin_loop 共享
        while True:
            time.sleep(interval)
            # R-021：窗外不碰税局——保活探测跳过本轮（persistent 模式；on_demand 无此线程）
            if not LW.in_login_window(settings=self.s):
                log.info("保活探测跳过：登录时间窗外")
                continue
            # W-1212②：开票/复核进行中跳过本轮探测——临时页 goto 会与填票页抢共享浏览器
            # （12-03 12:22:38 等复核期间探测 goto 15s 超时一次），且掉线也不该此刻打扰。
            if self._should_skip_probe():
                log.info("保活探测跳过：开票进行中（等待器 %d / 队列 %d / 当前 %s）",
                         len(self.intake.waiters), self.q.qsize(), self.current)
                continue
            for eid in ids:
                if getattr(self, "relogin", None) is not None and eid in self.relogin.running:
                    log.info("保活探测跳过 %s：自动重登进行中", eid)
                    continue
                self._probe_and_notify(eid, notified_offline, time.monotonic())
            # settle 由 relogin_loop 守护线程负责（复审 A）；notified 字典共享

    def _probe_and_notify(self, eid: str, notified: dict[str, float], now: float) -> None:
        """探测一轮 + W-NOTIFY2 去重：同一掉线事件（<60 分钟）只发一次通知；
        恢复在线清除状态；None 不通知不清状态。
        W-CAP13-A：alive=False 且允许重登 → 先发「掉线，已开始自动重登」→ start；
        之后的轮询（poll）在 keepalive 每圈对进行中主体执行，成败各发一次通知。"""
        alive = self._probe_once(eid)
        reason = None
        if alive is None:
            reason = self._proxy_failure_reason()
        if alive is False:
            last = notified.get(eid)
            fresh = last is None or (now - last) >= 3600
            # 复审二轮必修 4：not fresh 只挡通知，不挡重登尝试——重登成功 3 分钟后
            # 被顶号，撞防抖若也 return 会 60 分钟内不再尝试（回归实测坐实）
            if getattr(self, "relogin", None) is not None and \
                    bool(self.s.get("tax", {}).get("auto_relogin", False)) and \
                    eid not in self.relogin.running:
                skip = self._should_skip_probe()
                allow, why, code = self.relogin.decide(eid, time.time(), skip_probe=skip)
                if allow:
                    pid = self.relogin.start(eid, time.time(), skip_probe=skip)
                    if pid is not None:
                        # W-CAP18：静默重登——零通知（私聊/群都不发），只记一行日志；
                        # notified 不盖戳（没通知就不算通知过）
                        log.warning("主体 %s 登录态掉线，静默自动重登已启动", eid)
                        return
                    code = "start_failed"      # 起不来 → 需告知
                    why = "自动重登子进程没能启动（详见 logs/auto-relogin/）"
                # W-CAP18：瞬态（防抖/开票中/已在跑）→ 静默 INFO，不发通知；
                # 需告知（小时闸/无码群/开关没开跑到这/起不来）→ 发群 1 条（60 分钟去重）
                if code in ("debounce", "busy", "running"):
                    log.info("主体 %s 掉线，自动重登暂不启动（%s）——静默，到点自动重试", eid, why)
                    return
                if fresh:
                    notified[eid] = now
                    self.notify_offline(eid, reason=why or reason, offline_stage="blocked")
                return
            if not fresh:
                log.info("掉线持续中，%d 分钟前已通知（%s）", int((now - last) // 60), eid)
                return                      # W-NOTIFY2：同一事件不再通知（开关关路径）
            notified[eid] = now
            # W-CAP13-A（复审 E）：只发一条——开关关/无重登模块走 plain（旧文案）
            self.notify_offline(eid, reason=reason, offline_stage="plain")
        elif alive is True:
            notified.pop(eid, None)   # 恢复在线 → 下次掉线算新事件
        # None（无法判断）：不通知、不清状态

    def _notify_waiting_entity(self, rec: dict) -> None:
        """W-ENT1：主体不一致 → 群话题 + 私聊 reviewers（全失败退回发群，复用 W3 逻辑）。"""
        from datetime import datetime, timedelta as _td
        rid = rec["request_id"]
        ent = C.get_entity(self.s, rec.get("entity_id"))
        bot = C.bot_display_name(self.s)
        timeout = int(self.s.get("feishu", {}).get("waiting_entity_timeout_sec", 1800))
        since = rec.get("waiting_entity_since")
        deadline = ""
        try:
            from datetime import datetime as _dt
            deadline = (_dt.fromisoformat(since) + _td(seconds=timeout)).strftime("%H:%M:%S")
        except Exception:  # noqa: BLE001
            pass
        found = rec.get("entity_found") or f"读不到（title: {rec.get('entity_title_raw', '')}）"
        short = Intake.short_id(rid)
        text = (f"⛔ 申请单号 {short}（{rid}）已停下，**未填票、未开票**。\n"
                f"当前登录主体：{found}\n申请主体：{ent['name']}\n"
                f"请在**机器人浏览器**切换到「{ent['name']}」后，回「@{bot} 继续 {short}」继续；"
                f"不开了回「@{bot} 取消 {short}」。\n"
                f"⏰ 截止 {deadline}（{timeout // 60} 分钟内不处理自动取消，需重新发申请）")
        self._safe_send(rid, text)
        dm = (f"⚠️【{ent['name']}】申请单号 {short} 主体不一致已停下"
              f"（登录：{found} / 申请：{ent['name']}），"
              f"请在机器人浏览器切换后回「@{bot} 继续 {short}」。{deadline} 前不处理自动取消。")
        ok = 0
        for oid in C.reviewer_open_ids(self.s, ent):
            try:
                self.client.send_text(oid, dm, receive_id_type="open_id")
                ok += 1
            except Exception as e:  # noqa: BLE001
                log.warning("主体不一致私聊失败: %s", e)   # 不打印 open_id
        if not ok:
            log.warning("主体不一致私聊全部失败，群话题已兜底")

    def sweep_waiting_login(self, now=None) -> dict:
        """W-CAP22 4b（用户 17:5x 硬原则：流程内无人工介入）：
        - waiting_login：第 n 次失败后等 login_retry_schedule_min[n-1] 分钟自动回 confirmed
          重新入队（受自然人登录冷却约束）；3 次仍失败 → 挂起（不发财务提示、无「继续」出口），
          告警只 log WARNING 一次（单号/主体/原因），health ⚠️ 归步骤 5；
        - 挂起期每小时挑 1 张试探登录（login_probe_interval_sec，受冷却）；
        - waiting_entity（on_demand）：同样按 schedule 自动回 confirmed 重开——开工身份检查
          会先退出别人会话再登录，不需要人工「继续」。
        返回 {"retried": [rid], "probed": rid|None}。"""
        from datetime import datetime as _dt, timezone as _tz, timedelta as _td
        if self._session_mode != "on_demand":
            return {"retried": [], "probed": None}
        if now is None:
            now = _dt.now(_tz(_td(hours=8)))
        # R-021：窗外 sweep 整体不跑——5/15/30 与试探自然顺延，尝试次数不加
        if not LW.in_login_window(now, self.s):
            deferred = len(self.ledger.list(status="waiting_login")) + \
                len(self.ledger.list(status="waiting_entity"))
            return {"retried": [], "probed": None, "deferred": deferred, "resumed": []}
        # R-021：窗内开头先续跑窗外挂起的单（hold_reason=outside_login_window → confirmed）
        resumed: list[str] = []
        for rec in self.ledger.list(status="waiting_login"):
            if rec.get("hold_reason") == "outside_login_window":
                self.ledger.transition(rec["request_id"], "confirmed",
                                       note="进入登录时间窗，自动续跑",
                                       hold_reason=None, resume_at=None)
                self.enqueue(rec["request_id"])
                resumed.append(rec["request_id"])
        # R-022：额度挂起的单——名额空出（滚动 60 分钟滑出）即续跑，60 秒内跟上
        from . import login_cap as _LC
        for rec in self.ledger.list(status="waiting_login"):
            if rec.get("hold_reason") == "login_hourly_cap":
                _ent = C.get_entity(self.s, rec.get("entity_id")) if rec.get("entity_id") else None
                if _ent is not None and rec.get("login_person_id"):
                    _ent = dict(_ent, person_id=str(rec["login_person_id"]))
                if not _LC.login_cap_state(self.s, _LC.person_id_of(self.s, _ent),
                                           now=now)["capped"]:
                    self.ledger.transition(rec["request_id"], "confirmed",
                                           note="登录额度已空出，自动续跑",
                                           hold_reason=None, resume_at=None)
                    self.enqueue(rec["request_id"])
                    resumed.append(rec["request_id"])
        sched = [int(x) for x in (self.s.get("tax", {}).get("login_retry_schedule_min")
                                  or [5, 15, 30])]
        probe_interval = int(self.s.get("tax", {}).get("login_probe_interval_sec", 3600))
        from .tax_session import login_cooldown_left
        retried: list[str] = []
        probe_rid = None
        suspended: list[dict] = []
        candidates = (self.ledger.list(status="waiting_login")
                      + self.ledger.list(status="waiting_entity"))
        for rec in candidates:
            rid = rec["request_id"]
            n = int(rec.get("login_attempts") or rec.get("entity_mismatch_count") or 0)
            since = rec.get("waiting_login_since") or rec.get("waiting_entity_since")
            if not since:
                continue
            age_min = (now - _dt.fromisoformat(since)).total_seconds() / 60
            if n < len(sched):
                if age_min >= sched[max(0, n - 1 if n else 0)]:
                    ent = C.get_entity(self.s, rec.get("entity_id"))
                    if login_cooldown_left(ent) > 0:
                        continue                     # 冷却中：不发起自动登录
                    # R-022：额度满 → 本轮跳过该单（状态与计数不动，下轮再判）
                    # R-023：额度按本单选定的自然人分桶（rec.login_person_id 优先）
                    _ent = dict(ent)
                    if rec.get("login_person_id"):
                        _ent["person_id"] = str(rec["login_person_id"])
                    if _LC.login_cap_state(self.s, _LC.person_id_of(self.s, _ent),
                                           now=now)["capped"]:
                        continue
                    field = ("waiting_login_since" if rec["status"] == "waiting_login"
                             else "waiting_entity_since")
                    self.ledger.transition(rid, "confirmed",
                                           note=f"登录/身份未就绪，自动重试（第 {n + 1} 次）",
                                           **{field: None})
                    self.enqueue(rid)
                    retried.append(rid)
            else:
                suspended.append(rec)
        if suspended:
            self._wl_warned = getattr(self, "_wl_warned", set())
            for rec in suspended:
                rid = rec["request_id"]
                if rid not in self._wl_warned:
                    self._wl_warned.add(rid)
                    ent_name = str(rec.get("entity_id") or "?")
                    log.warning("待登录单挂起：%s（主体 %s）已自动重试 %d 次仍失败，原因：%s；"
                                "将每小时试探一次，可 runner.py health 查看（无人工出口）",
                                rid, ent_name, int(rec.get("login_attempts") or 0),
                                str(rec.get("note") or rec.get("error") or "")[:120])
            self._wl_last_probe = getattr(self, "_wl_last_probe", None)
            import time as _t
            if self._wl_last_probe is None:
                self._wl_last_probe = _t.time()      # 首轮只挂起不试探
            elif _t.time() - self._wl_last_probe >= probe_interval:
                for rec in suspended:
                    rid = rec["request_id"]
                    ent = C.get_entity(self.s, rec.get("entity_id"))
                    if login_cooldown_left(ent) > 0:
                        continue
                    field = ("waiting_login_since" if rec["status"] == "waiting_login"
                             else "waiting_entity_since")
                    self.ledger.transition(rid, "confirmed",
                                           note="挂起期定时试探登录", **{field: None})
                    self.enqueue(rid)
                    probe_rid = rid
                    self._wl_last_probe = _t.time()
                    break
        return {"retried": retried, "probed": probe_rid, "resumed": resumed}

    def _waiting_entity_loop(self) -> None:
        """W-ENT1 超时清扫：每 60s 扫 waiting_entity，超时 → cancelled + 群通知。
        独立守护线程（不挂 keepalive_loop——那个在 keepalive_sec<=0 时整体退出）。"""
        while True:
            time.sleep(60)
            try:
                if self._session_mode == "on_demand":
                    # W-CAP22 4b：on_demand 无人工出口——不超时取消，改自动重试调度
                    self.sweep_waiting_login()
                else:
                    self._expire_waiting_entity_once()
            except Exception as e:  # noqa: BLE001
                log.warning("waiting_entity 清扫异常: %s", e)
            # W-CAP8 ④：parsed 超 5 分钟无人确认 → 主群提醒恰好一次（内存记已提醒单号）
            try:
                self._remind_unconfirmed_parsed()
            except Exception as e:  # noqa: BLE001
                log.warning("parsed 未确认提醒异常: %s", e)
            # W-CONFIRM-REMOVE：孤儿 confirmed 清扫——CLI `reset`/`confirm`（跨进程）
            # 落下的 confirmed 单没有经过本进程 on_confirmed，60s 内捡起入队，
            # 用户「reset 重跑」路径在新流程下保持畅通
            try:
                self._enqueue_orphan_confirmed()
            except Exception as e:  # noqa: BLE001
                log.warning("孤儿 confirmed 清扫异常: %s", e)

    def _enqueue_orphan_confirmed(self) -> list[str]:
        """扫 confirmed 且从未入队（无 queued_once 标记）的单 → 入队。返回本次入队单号。"""
        out: list[str] = []
        for rec in self.ledger.list(status="confirmed"):
            if rec.get("queued_once"):
                continue
            rid = rec["request_id"]
            log.info("孤儿 confirmed 入队 %s", rid)
            self.enqueue(rid)
            out.append(rid)
        return out

    def _expire_waiting_entity_once(self, now=None) -> list[str]:
        """W-CAP21 ①a：扫一遍 waiting_entity，超时的转 cancelled + 群通知。
        抽成可单测函数（照 _remind_unconfirmed_parsed 的写法）；now 可注入。
        返回本次转 cancelled 的单号列表。"""
        from datetime import datetime as _dt, timezone as _tz, timedelta as _td
        if now is None:
            now = _dt.now(_tz(_td(hours=8)))   # waiting_entity_since 是 +08:00 aware，必须同口径
        timeout = int(self.s.get("feishu", {}).get("waiting_entity_timeout_sec", 1800))
        expired: list[str] = []
        for rec in self.ledger.list(status="waiting_entity"):
            since = rec.get("waiting_entity_since")
            if not since:
                continue
            age = (now - _dt.fromisoformat(since)).total_seconds()
            if age < timeout:
                continue
            ent = C.get_entity(self.s, rec.get("entity_id"))
            short = Intake.short_id(rec["request_id"])
            note = (f"主体不一致超时（{timeout // 60} 分钟）："
                    f"登录主体「{rec.get('entity_found') or '读不到'}」≠"
                    f"申请主体「{ent['name']}」，未填票未开票")
            self.ledger.transition(rec["request_id"], "cancelled", note=note)
            self._safe_send(rec["request_id"], f"⏰ {short} 主体不一致超时已自动取消，未开票。要开请重新发申请。")
            expired.append(rec["request_id"])
        return expired

    def _preflight_local(self, rec: dict) -> list[str]:
        """W-CONFIRM-REMOVE §5：入队后、登录前的本地预检（零浏览器，任务书 §0 额度浪费堵口）。

        只做「不碰浏览器就能提前发现」的一层：购买方名/税号、金额、明细行、
        项目名能否对上主体的项目库文件（文件不存在=未维护，跳过该项）。
        返回错误列表；空 = 通过。"""
        errs: list[str] = []
        buyer = rec.get("buyer") or {}
        if not str(buyer.get("name") or "").strip():
            errs.append("购买方名称为空")
        tax_id = str(buyer.get("tax_id") or "").strip().upper()
        if not tax_id:
            errs.append("购买方税号为空")
        lines = rec.get("lines") or []
        if not lines:
            errs.append("没有开票明细行")
        for l in lines:
            if not str(l.get("name") or "").strip():
                errs.append("存在名称为空的明细行")
                break
        try:
            total = float(rec.get("total_with_tax") or 0)
        except (TypeError, ValueError):
            total = 0.0
        if total <= 0:
            errs.append("价税合计必须大于 0")
        # 项目名对主体项目库（items 文件存在才查；未维护主体的单不在此拦）
        ent_id = rec.get("entity_id")
        if ent_id and lines:
            try:
                ent = C.get_entity(self.s, ent_id)
                from . import items_scan as _IS
                entries = _IS._existing_entries(self.s, ent)
                if entries:
                    names = {str(e.get("name") or "").strip() for e in entries}
                    names.discard("")
                    for l in lines:
                        nm = str(l.get("name") or "").strip()
                        if not nm:
                            continue
                        hit = any(nm == n or nm in n or n in nm for n in names)
                        if not hit:
                            cands = sorted(n for n in names if nm[:2] in n)[:3]
                            errs.append(f"项目「{nm}」不在主体 {ent_id} 的项目库里"
                                        + (f"（相近：{'、'.join(cands)}）" if cands else ""))
            except Exception as e:  # noqa: BLE001  预检自身失败不拦单
                log.warning("本地预检项目名跳过: %s", type(e).__name__)
        return errs

    def _remind_unconfirmed_parsed(self, now=None) -> int:
        """W-CAP8 ④：parsed 超时提醒。

        W-CONFIRM-REMOVE：建单即 confirmed，新流程下 parsed 只在「建单→转 confirmed」
        一瞬间与 `runner.py reset` 之后出现——前者不需要提醒，后者由 `runner.py confirm`
        （人工兜底）接手。提醒整体关掉：恒返回 0（保留方法体以防旧调用方/回滚）。"""
        return 0

    def _should_skip_probe(self) -> bool:
        """开票/复核进行中（有 Approve/Code 等待器、队列非空、当前有单）→ 跳过本轮探测。"""
        return bool(self.intake.waiters) or not self.q.empty() or bool(self.current)

    def _wait_relogin_gate(self) -> None:
        """W-CAP13-A worker 闸门：重登进行中阻塞（5s 一轮），只等状态清空——
        settle/通知由 relogin_loop 守护线程负责（复审 A）。
        W-CAP18 必修：poll() 返回即清 running，但 settle 的复探还要 5–8s——
        复探期间 settling=True，闸门继续阻塞，复探结束才放行（否则 worker 冲进
        开票时复探正在占用页面，判掉线会把开票页搅了）。
        有状态可断言：调用前后 running 由非空变空、期间 _run_one 不执行。"""
        polls = {"n": 0}
        while getattr(self, "relogin", None) is not None and \
                (self.relogin.running or getattr(self, "_relogin_settling", False)):
            log.info("worker 等待自动重登收口（running=%s settling=%s）…",
                     ",".join(self.relogin.running), getattr(self, "_relogin_settling", False))
            time.sleep(5)
            polls["n"] += 1
        self._relogin_gate_polls = polls["n"]   # 状态留痕（用例断言）

    def relogin_loop(self) -> None:
        """W-CAP13-A（复审 A）：守护线程 5s 一圈，running 非空才 settle——
        保证重登结束后 ≤10s 内出「已自动重登/失败」通知（不依赖 keepalive 300s 周期）。"""
        while True:
            time.sleep(5)
            self._relogin_loop_once()

    def _relogin_loop_once(self) -> None:
        if getattr(self, "relogin", None) is None or not self.relogin.running:
            return
        for eid in list(self.relogin.running):
            try:
                self._settle_relogin(eid, self._offline_notified)
            except Exception as e:  # noqa: BLE001
                # 小项：settle 抛异常必须强制清 running（否则 worker 闸门永久阻塞），
                # 且补一条 failed 通知——人只收到过「已开始自动重登」不能没下文
                log.error("auto relogin settle 异常 eid=%s: %s", eid, e)
                self.relogin.running.pop(eid, None)
                try:
                    self.notify_offline(eid, reason=f"自动重登内部异常: {type(e).__name__}",
                                        offline_stage="failed")
                except Exception:  # noqa: BLE001
                    pass

    def _settle_relogin(self, eid: str, notified: dict[str, float],
                        now: float | None = None) -> None:
        """复审 A：poll + 发通知 + 维护 notified 收口在一个方法——闸门/守护线程/
        keepalive 都只调它，重登结果通知不再丢。
        W-CAP18：成功默认静默（只记日志）；但 60 分钟内发过失败/拦截通知 → 补一条
        「已自动重登成功」，否则群里会一直以为机器人还掉着。失败每次都发群，
        受 _relogin_fail_notify 2 条/小时/主体上限。"""
        now = time.monotonic() if now is None else now
        self._relogin_settling = True   # W-CAP18 必修：复探 5–8s 期间闸门不放行
        try:
            self._settle_relogin_locked(eid, notified, now)
        finally:
            self._relogin_settling = False

    def _settle_relogin_locked(self, eid: str, notified: dict[str, float],
                               now: float) -> None:
        outcome = self.relogin.poll(eid, time.time())
        if outcome in ("running", "idle"):
            return
        if outcome == "ok":
            # W-CAP18 必修②（12:25 误判事故）：子进程报成功后**复探一次**——
            # 旧页面可能让子进程假成功。复探仍掉线 → 按失败处理（走失败通知 +
            # notified 盖戳；防抖/小时闸由 AutoRelogin 自身计数管）。
            alive = self._probe_once(eid)
            if alive is False:
                log.warning("主体 %s 自动重登子进程报成功，但复探仍掉线——按失败处理", eid)
                stamps = [t for t in self._relogin_fail_notify.get(eid, []) if now - t < 3600]
                if len(stamps) >= 2:
                    log.warning("主体 %s 复探失败（1 小时内已通知 %d 次，本次不再发）", eid, len(stamps))
                else:
                    stamps.append(now)
                    self._relogin_fail_notify[eid] = stamps
                    self.notify_offline(eid,
                        reason="重登子进程报成功但复探仍掉线（页面假象，已再发起重登）",
                        offline_stage="failed")
                notified[eid] = now
                return
            last = notified.get(eid)
            if last is not None and (now - last) < 3600:
                self.notify_offline(eid, offline_stage="ok")   # 补「已恢复」
            else:
                log.info("主体 %s 静默自动重登成功（无在途通知，保持静默）", eid)
            notified.pop(eid, None)   # 成功 → 下次掉线算新事件
            self._relogin_fail_notify.pop(eid, None)
        else:
            reason = outcome.split(":", 1)[1] if ":" in outcome else outcome
            stamps = [t for t in self._relogin_fail_notify.get(eid, []) if now - t < 3600]
            if len(stamps) >= 2:
                log.warning("主体 %s 自动重登失败（1 小时内已通知 %d 次，本次不再发）", eid, len(stamps))
            else:
                stamps.append(now)
                self._relogin_fail_notify[eid] = stamps
                self.notify_offline(eid, reason=reason, offline_stage="failed")
            notified[eid] = now

    # ---------- 启动 ----------
    def run(self) -> None:
        import lark_oapi as lark

        self.worker.start()
        if self._session_mode == "on_demand":
            # W-CAP22 步骤 4a：按需登录模式下保活探测与静默自动重登一律不启动
            # （validate_settings 已强制 keepalive_sec=0 / auto_relogin=false，这里双保险）；
            # 改为每小时一行心跳，巡检看进程活性不看「在线/掉线」
            def _heartbeat() -> None:
                while True:
                    time.sleep(3600)
                    log.info("heartbeat idle (mode=on_demand) 心跳：队列 %d / 在途等待器 %d / 当前 %s / 保活与自动重登已关闭",
                             self.q.qsize(), len(self.intake.waiters), self.current or "空闲")
            threading.Thread(target=_heartbeat, name="on-demand-heartbeat", daemon=True).start()
            log.info("session_mode=on_demand：按需登录已启用，保活探测与静默自动重登不启动")
        elif int(self.s["tax"].get("keepalive_sec") or 0) > 0:
            threading.Thread(target=self.keepalive_loop, name="invoice-keepalive", daemon=True).start()
            # W-CAP13-A（复审 A）：重登收口守护线程——重登结束后 ≤10s 内出通知
            threading.Thread(target=self.relogin_loop, name="auto-relogin-loop", daemon=True).start()
            log.info("保活探测已启动（每 %ss）", self.s["tax"]["keepalive_sec"])
        # W-ENT1：waiting_entity 超时清扫（独立守护线程，随进程退出）
        threading.Thread(target=self._waiting_entity_loop, name="waiting-entity-sweeper",
                         daemon=True).start()

        def _on_message(ev) -> None:
            self.on_event(ev)

        handler = build_event_handler(_on_message)
        client = lark.ws.Client(self.s["feishu"]["app_id"], self.client._secret,  # noqa: SLF001
                                event_handler=handler, log_level=lark.LogLevel.INFO)
        log.info("飞书长连接启动，等待消息…")
        client.start()


def parse_event_safe(ev) -> Incoming | None:
    try:
        from .intake_feishu import parse_event
        return parse_event(ev)
    except Exception as e:  # noqa: BLE001
        log.warning("解析事件失败: %s", e)
        return None


# ---------- W3：本应用 open_id 学习 + 掉线通知退回发群 ----------
def _known_open_ids_path(settings) -> Path:
    return Path(C.data_dir(settings)) / "known_open_ids.json"


def learn_open_ids(settings, entries: dict[str, str]) -> None:
    """群内 @机器人 消息里学到发信人在本应用下的 open_id（→union_id），去重追加。

    背景：settings 里的 finance_open_ids 是别的应用发的（99992361 cross app），
    掉线通知/验证码索要发不出。Q3 拍板：不开通讯录权限，从群内消息学习。
    失败只记日志，绝不影响消息处理主流程。open_id 不打印到日志。
    """
    try:
        p = _known_open_ids_path(settings)
        cur: dict[str, dict] = {}
        if p.exists():
            cur = json.loads(p.read_text(encoding="utf-8"))
        changed = False
        for oid, uid in (entries or {}).items():
            if not oid or oid in cur:
                continue
            cur[oid] = {"union_id": uid or "", "learned_at": time.strftime("%Y-%m-%d %H:%M:%S")}
            changed = True
        if changed:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(cur, ensure_ascii=False), encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        log.warning("known_open_ids 学习失败: %s", e)


def known_open_ids(settings) -> list[str]:
    try:
        p = _known_open_ids_path(settings)
        if not p.exists():
            return []
        return list(json.loads(p.read_text(encoding="utf-8")).keys())
    except Exception as e:  # noqa: BLE001
        log.warning("known_open_ids 读取失败: %s", e)
        return []
