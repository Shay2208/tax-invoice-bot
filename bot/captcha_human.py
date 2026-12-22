# -*- coding: utf-8 -*-
"""W-HUMAN1：人工辅助点选确认（用户 12-10 18:4x 拍板）。

自动点选用尽后（try_auto_click False），把题面条 + 烙编号底图 DM 发给协助人
（默认王工，open_id 走独立配置键），对方回「1 5 4 2」式顺序，代码按序点击。
**点选通过即收口，绝不进短信步**：返回 passed → 调用方 _assist_stop（ok=False +
assist_stopped=True，三道保险见任务书 §2）。

- 机制整体配置开关 tax.captcha_human_assist（默认 false），关=现状逐字不变。
- open_id 用独立键 captcha_human_assist_open_ids，不复用 R-023 的
  natural_persons[].feishu_open_ids（那是申请人↔自然人映射，混用会干扰选人）。
- ask 双实现：listener=SequenceWaiter（继承 intake_feishu.Waiter，私聊+名单+正则）；
  CLI=DirectAsker（拉私聊历史，同取码群办法）。由调用方注入 assist_round。
- 红线：DM 只发名单内的人；样本记录器照常；编号由代码画，模型只列框。
"""
from __future__ import annotations

import json
import io
import logging
import queue
import re
import time
from datetime import datetime
from pathlib import Path

from . import config as C

log = logging.getLogger(__name__)

REPLY_RE = re.compile(r"^\s*(\d)\s*(\d)\s*(\d)\s*(\d)\s*$")

# W-CONFIRM-REMOVE 文案 + W-QueueLock 求助首行（带短号与申请人，其他人请勿回复）
HEAD_LINE = "【{short} · {applicant}的申请】需要你帮忙点验证码，其他人请勿回复。"
FIRST_TEXT = ("【需要你帮忙点验证码】机器人正在登录税局，验证码请你看图代点。\n"
              "图的上半是题面 4 个字，下半是底图，每个候选字带红框编号。\n"
              "请按题面顺序**在本群回复**：@机器人 1 5 4 2（4 个编号，空格可有可无）。"
              "{n} 秒内有效。")
INVALID_TEXT = "没看懂：请回复 4 个编号（1–{n}，不重复），格式如 @机器人 1 5 4 2。"
PASS_TEXT = "点选已通过，机器人继续登录。谢谢！"          # 生产口径（stop_after_pass=false）
PASS_TEXT_STOP = "已通过，本次测试到此停止（不发送验证码）。"   # 演练口径（stop_after_pass=true）
FEW_TEXT = "这张验证码识别不出足够的字，已自动换一张。"

# 列候选框提示词（任务书 §6 钉死；仓库内原本没有，勿与按字名定位提示词混用）
LIST_PROMPT = ("这张 {w}×{h} 像素的图是汉字点选验证码底图，上面有 5～7 个彩色书法字"
               "（含干扰字，可旋转、重叠），背景是照片。框出每个完整字形紧贴笔画的外接矩形 "
               "box=[x0,y0,x1,y1]，像素坐标原点左上。只输出 JSON 数组。")


# ---- listener 上下文（InvoiceBot 启动时注入；CLI 无事件流不用它） ----------------

_listener_ctx: dict | None = None


def set_listener_context(intake, client) -> None:
    """listener 启动时调用一次：提供 waiters 注册表与飞书客户端。"""
    global _listener_ctx
    _listener_ctx = {"intake": intake, "client": client}


def update_listener_context(chat_id: str | None = None, entity: dict | None = None,
                            short: str | None = None,
                            applicant_name: str | None = None) -> None:
    """W-HUMAN1 群通道（用户 12-11 02:0x 拍板：辅助点选不走私信，发申请所在群）——
    listener 每单开工时更新「来源群 chat_id + 申请主体 + 短号 + 申请人姓名」，
    求助文案（W-QueueLock：带短号与申请人）与 ask 发群/名单都从这里取。"""
    if _listener_ctx is not None:
        if chat_id:
            _listener_ctx["chat_id"] = chat_id
        if entity is not None:
            _listener_ctx["entity"] = entity
        if short:
            _listener_ctx["short"] = short
        if applicant_name:
            _listener_ctx["applicant_name"] = applicant_name


def current_head_line() -> str:
    """W-QueueLock 求助首行（D 文案）：【短号 · 申请人姓名的申请】。"""
    ctx = _listener_ctx or {}
    short = str(ctx.get("short") or "?")
    name = str(ctx.get("applicant_name") or "申请人")
    return f"【{short} · {name}的申请】"


def helper_open_ids(settings: dict, entity: dict | None = None) -> list[str]:
    """可协助点选的白名单（W-CONFIRM-REMOVE 02:0x 语义）：**复用 Y 门复核名单**
    （finance_open_ids ∪ approvers ∪ 主体 finance_open_ids——开票人即复核人，同一份
    名单语义一致）∪ captcha_human_assist_open_ids（补充名单，向后兼容；王工个人
    open_id 不再是常态配置）。"""
    from . import config as C
    s = settings or {}
    out: list[str] = []
    try:
        for oid in C.reviewer_open_ids(s, entity):
            if oid and oid not in out:
                out.append(str(oid))
    except Exception:  # noqa: BLE001  名单解析失败不致命，还有补充名单
        pass
    for oid in (s.get("tax") or {}).get("captcha_human_assist_open_ids") or []:
        oid = str(oid)
        if oid and oid not in out:
            out.append(oid)
    return out


class SequenceWaiter:
    """等协助人回 4 个编号。W-CONFIRM-REMOVE 群通道：收**来源群**里名单内发信人的
    「@机器人 1 5 4 2」（@ 占位符经 clean_text 剥掉）；私聊也认（兼容）。"""

    def __init__(self, timeout_sec: float, allowed_open_ids: list[str],
                 chat_id: str | None = None, require_p2p: bool = False):
        from .intake_feishu import Waiter
        self.kind = "captcha-assist"          # intake ack 分支读
        self._w = Waiter(self.kind, chat_id or "", timeout_sec, allowed_open_ids)
        self.require_p2p = require_p2p        # 群通道：False（收群消息）
        self.chat_id = chat_id or ""
        self.hits: list[str] = []

    def matches(self, msg) -> bool:
        return self._w.matches(msg)

    def feed(self, msg) -> bool:
        if self.require_p2p and msg.chat_type != "p2p":
            return False
        if self.chat_id and msg.chat_id != self.chat_id:
            return False                      # 只认来源群（别的群/私聊不代点）
        if not self.matches(msg):
            return False
        m = REPLY_RE.match(msg.clean_text or "")
        if not m:
            return False
        self.hits = [m.group(i) for i in range(1, 5)]
        self._w.value, _ = " ".join(self.hits), self._w.ev.set()
        return True

    def wait(self, timeout_sec=None):
        return self._w.wait(timeout_sec)

    @property
    def value(self):
        return self._w.value


def make_listener_ask(settings: dict):
    """listener 路径的 ask 工厂；无 listener 上下文返回 None（调用方走 DirectAsker 演练私聊）。"""
    if _listener_ctx is None:
        return None
    tax = settings.get("tax", {})
    timeout = int(tax.get("captcha_human_assist_timeout_sec", 300))
    intake = _listener_ctx["intake"]
    client = _listener_ctx["client"]
    chat_id = _listener_ctx.get("chat_id") or ""
    entity = _listener_ctx.get("entity")
    allowed = helper_open_ids(settings, entity)

    def ask(prompt_text: str, image_path: str | None, timeout_sec: float | None = None):
        w = SequenceWaiter(timeout_sec or timeout, allowed, chat_id=chat_id)
        intake.waiters.append(w)
        try:
            _send_help(client, settings, prompt_text, image_path,
                       chat_id=chat_id, open_ids=[] if chat_id else allowed)
            return w.wait(timeout_sec or timeout)
        finally:
            if w in intake.waiters:
                intake.waiters.remove(w)

    return ask


def _send_help(client, settings: dict, text: str, image_path: str | None, *,
               chat_id: str | None = None, open_ids: list[str] | None = None) -> None:
    """求助图文发送。W-HUMAN1 群通道：chat_id 有值 → 发申请所在群（receive_id 默认
    chat_id 类型）；无 chat_id → 私聊兜底（CLI 演练/旧配置）。"""
    if chat_id:
        if image_path:
            try:
                key = client.upload_image(image_path)
                client.send_image(chat_id, key)
            except Exception as e:  # noqa: BLE001
                log.warning("assist 群图发失败: %s", type(e).__name__)
        client.send_text(chat_id, text)
        return
    for oid in (open_ids or []):
        if image_path:
            try:
                key = client.upload_image(image_path)
                client.send_image(oid, key, receive_id_type="open_id")
            except Exception as e:  # noqa: BLE001
                log.warning("assist DM 图发失败（%s）: %s", oid, type(e).__name__)
        client.send_text(oid, text, receive_id_type="open_id")


class DirectAsker:
    """CLI 路径：无事件流，主动发 DM 后拉私聊历史取新消息（同取码群办法）。

    首条 DM 的响应 chat_id 记下来，后续拉历史用。"""
    def __init__(self, client, open_ids: list[str]):
        self.c = client
        self.open_ids = [str(x) for x in open_ids if x]
        self.chat_id: str | None = None
        self._since_ms: int = 0

    def _send(self, text: str, image_path: str | None) -> None:
        for oid in self.open_ids:
            body = {"receive_id": oid, "msg_type": "text",
                    "content": json.dumps({"text": text}, ensure_ascii=False)}
            d = self.c.post("/im/v1/messages?receive_id_type=open_id", body)
            self.chat_id = d.get("chat_id") or self.chat_id
            if image_path:
                try:
                    key = self.c.upload_image(image_path)
                    self.c.send_image(oid, key, receive_id_type="open_id")
                except Exception as e:  # noqa: BLE001
                    log.warning("assist DM 图发失败: %s", type(e).__name__)

    def ask(self, prompt_text: str, image_path: str | None = None,
            timeout_sec: float | None = None) -> str | None:
        self._send(prompt_text, image_path)
        # 水位线 = 会话最新一条消息的服务器时间戳（与 create_time 同钟源，
        # 免疫本地/服务器时钟偏差——12-10 演练实测本地钟与飞书差约 8 天）
        try:
            d = self.c.get(f"/im/v1/messages?container_id_type=chat&container_id={self.chat_id}"
                           f"&sort_type=ByCreateTimeDesc&page_size=1")
            items = d.get("items") or []
            self._since_ms = int(float(items[0].get("create_time") or 0)) if items else 0
        except Exception:  # noqa: BLE001
            self._since_ms = 0
        deadline = time.time() + float(timeout_sec or 300)
        while time.time() < deadline:
            time.sleep(2.0)
            got = self._poll_reply()
            if got is not None:
                return got
        return None

    def _poll_reply(self) -> str | None:
        if not self.chat_id:
            return None
        try:
            d = self.c.get(f"/im/v1/messages?container_id_type=chat&container_id={self.chat_id}"
                           f"&sort_type=ByCreateTimeDesc&page_size=20")
        except Exception as e:  # noqa: BLE001
            log.warning("assist 拉私聊历史失败: %s", type(e).__name__)
            return None
        allowed = set(self.open_ids)
        newest = self._since_ms
        found = None
        for it in d.get("items") or []:
            sender = str(((it.get("sender") or {}).get("open_id")) or "")
            create_ms = int(float(it.get("create_time") or "0"))
            newest = max(newest, create_ms)
            if sender not in allowed or create_ms <= self._since_ms:
                continue
            body = {}
            try:
                body = json.loads(it.get("body", {}).get("content") or "{}")
            except Exception:  # noqa: BLE001
                pass
            text = str(body.get("text") or "")
            if REPLY_RE.match(text.strip()):
                found = text.strip()
                break
        self._since_ms = max(self._since_ms, newest)
        return found


def current_chat_id() -> str | None:
    """当前单的来源群 chat_id（listener 上下文；无则 None=走私聊兜底）。"""
    return (_listener_ctx or {}).get("chat_id")


def current_entity() -> dict | None:
    return (_listener_ctx or {}).get("entity")


def make_ask(settings: dict, injected=None):
    """ask 三级来源：调用方注入 > listener 上下文 > EventAsker（CLI 演练，事件推送收回复）。"""
    if injected is not None:
        return injected
    lask = make_listener_ask(settings)
    if lask is not None:
        return lask
    from .feishu_client import FeishuClient
    tax = settings.get("tax", {})
    open_ids = [str(x) for x in (tax.get("captcha_human_assist_open_ids") or []) if x]
    return EventAsker(FeishuClient(settings), open_ids).ask


class FileAsker(DirectAsker):
    """CLI 演练路径 v3：回复经 assist_ws_listen.py（长连接子进程）落本地 jsonl，
    这里读文件。历史消息接口同步延迟实测 >8 分钟（三轮演练超时根因），
    事件推送落文件秒级到达；WS 子进程由 Chief 用 WMI 分离启动（防演练中断）。"""

    def __init__(self, client, open_ids: list[str], reply_file):
        super().__init__(client, open_ids)
        self.reply_file = Path(reply_file)
        self._offset = 0

    def ask(self, prompt_text: str, image_path: str | None = None,
            timeout_sec: float | None = None) -> str | None:
        self._offset = self.reply_file.stat().st_size if self.reply_file.exists() else 0
        self._send(prompt_text, image_path)
        deadline = time.time() + float(timeout_sec or 600)
        while time.time() < deadline:
            time.sleep(2.0)
            try:
                if not self.reply_file.exists():
                    continue
                data = self.reply_file.read_bytes()
            except Exception:  # noqa: BLE001
                continue
            chunk = data[self._offset:]
            self._offset = self._offset + len(chunk)
            for ln in chunk.decode("utf-8", errors="replace").splitlines():
                if not ln.strip():
                    continue
                try:
                    rec = json.loads(ln)
                except Exception:  # noqa: BLE001
                    continue
                if rec.get("sender") not in self.open_ids:
                    continue
                text = str(rec.get("text") or "").strip()
                if REPLY_RE.match(text):
                    return text
        return None


# ---- 列候选框 ------------------------------------------------------------------

def list_boxes(settings: dict, bg_png_path: str, engine_factory=None,
               max_cands: int = 8) -> list[list[int]]:
    """AI 列候选框（模型只列框，编号由代码画）。4–max_cands 个；超出按面积取前 N。"""
    from .captcha_click import _make_engine
    engine = _make_engine(settings, 60, engine_factory=engine_factory)
    boxes = engine.list_boxes(bg_png_path)
    out = []
    for b in boxes or []:
        try:
            x0, y0, x1, y1 = (int(v) for v in b)
        except (TypeError, ValueError):
            continue
        if x1 <= x0 or y1 <= y0:
            continue
        out.append([x0, y0, x1, y1])
    out.sort(key=lambda b: (b[2] - b[0]) * (b[3] - b[1]), reverse=True)
    return out[:max(4, int(max_cands))]


# ---- 画编号图 ------------------------------------------------------------------

def draw_numbered_image(settings: dict, bg_png: bytes, tip_png: bytes | None,
                        boxes: list[list[int]]) -> str:
    """底图放大 2 倍，候选框画 4px 红框，左上角外侧黄底红字编号（字号 ≥40）；
    题面条贴在上方。落 human-assist 目录，返回路径。"""
    from PIL import Image, ImageDraw, ImageFont
    import io
    d = C.data_dir(settings) / "scout" / "human-assist"
    d.mkdir(parents=True, exist_ok=True)
    bg = Image.open(io.BytesIO(bg_png)).convert("RGB")
    scale = 2
    bg = bg.resize((bg.width * scale, bg.height * scale), Image.LANCZOS)
    tip_img = None
    if tip_png:
        try:
            tip_img = Image.open(io.BytesIO(tip_png)).convert("RGB")
            if tip_img.width > bg.width:
                tip_img = tip_img.resize((bg.width, int(tip_img.height * bg.width / tip_img.width)))
        except Exception:  # noqa: BLE001
            tip_img = None
    top = (tip_img.height + 8) if tip_img else 0
    canvas = Image.new("RGB", (bg.width, top + bg.height), "white")
    if tip_img is not None:
        canvas.paste(tip_img, (0, 0))
    canvas.paste(bg, (0, top))
    draw = ImageDraw.Draw(canvas)
    font = None
    for size in (48, 40):
        try:
            font = ImageFont.truetype("arial.ttf", size)
            break
        except Exception:  # noqa: BLE001
            continue
    if font is None:
        font = ImageFont.load_default()
    for i, (x0, y0, x1, y1) in enumerate(boxes, 1):
        rx0, ry0, rx1, ry1 = x0 * scale, top + y0 * scale, x1 * scale, top + y1 * scale
        draw.rectangle([rx0, ry0, rx1, ry1], outline="red", width=4)
        label = str(i)
        bw = draw.textlength(label, font=font)
        bh = font.size
        lx, ly = max(0, int(rx0)), max(0, int(ry0) - bh - 4)   # 框左上角外侧，防遮挡字形
        draw.rectangle([lx, ly, lx + bw + 6, ly + bh + 4], fill="yellow")
        draw.text((lx + 3, ly + 2), label, fill="red", font=font)
    out = d / f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-cands.png"
    canvas.save(out)
    return str(out)


# ---- 主流程 ------------------------------------------------------------------

def _parse_reply(text: str | None, n: int) -> list[int] | None:
    """「1 5 4 2」→ 4 个互不相同、1..n 的编号；非法 None。"""
    if not text:
        return None
    m = REPLY_RE.match(text.strip())
    if not m:
        return None
    nums = [int(m.group(i)) for i in range(1, 5)]
    if len(set(nums)) != 4 or any(not (1 <= v <= n) for v in nums):
        return None
    return nums


def assist_round(page, settings: dict, res, sel: dict, ask, *,
                 engine_factory=None, client=None, classifier=None,
                 chat_id: str | None = None) -> str:
    """人工辅助点选一轮（含最多 2 次问答机会）。返回 passed/refreshed/unconfirmed/aborted。

    W-HUMAN1 群通道（用户 12-11 02:0x）：chat_id 有值 → 求助图文发申请所在群
    （FEW/INVALID 提示同群）；无 → 私聊兜底（CLI 演练）。"""
    from . import captcha_click as CC
    from .captcha_record import collect_and_save, captcha_record_enabled
    tax = settings.get("tax", {})
    timeout = int(tax.get("captcha_human_assist_timeout_sec", 300))
    max_cands = int(tax.get("captcha_human_assist_max_cands", 8))
    rounds_max = max(1, int(tax.get("captcha_human_assist_rounds", 1)))
    if client is None:
        from .feishu_client import FeishuClient
        client = FeishuClient(settings)
    sel = sel or CC._DEF_SEL
    rounds_done = 0

    for round_k in range(1, rounds_max + 1):
        CC._wait_popup_stable(page, sel, res)
        info = CC.read_popup(page, sel)
        if info is None:
            _step(res, "captcha human assist: popup gone")
            return "aborted"
        bg_b = CC._src_bytes(info.get("bgSrc") or "")
        tip_b = CC._src_bytes(info.get("tipSrc") or "")
        if not bg_b:
            _step(res, "captcha human assist: no bg image")
            return "aborted"
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            bg_path = str(Path(td) / "bg.png")
            Path(bg_path).write_bytes(bg_b)
            try:
                boxes = list_boxes(settings, bg_path, engine_factory=engine_factory,
                                   max_cands=max_cands)
            except Exception as e:  # noqa: BLE001  列框失败=本轮跳过，不阻塞
                _step(res, f"captcha human assist: list boxes failed ({type(e).__name__})")
                boxes = []
        if len(boxes) < 4:
            try:
                _send_help(client, settings, FEW_TEXT, None, chat_id=chat_id)
            except Exception as e:  # noqa: BLE001
                log.warning("assist DM 失败: %s", type(e).__name__)
            _step(res, "captcha human assist: aborted (few cands)")
            return "aborted"
        img_path = draw_numbered_image(settings, bg_b, tip_b, boxes)
        res.captcha_assist_image = img_path
        res.captcha_assist_rounds = round_k
        _step(res, f"captcha human assist: ask ({len(boxes)} cands, round {round_k})")

        img_path = draw_numbered_image(settings, bg_b, tip_b, boxes)
        res.captcha_assist_image = img_path
        res.captcha_assist_rounds = round_k
        _step(res, f"captcha human assist: ask ({len(boxes)} cands, round {round_k})")

        reply = None
        for attempt in (1, 2):
            try:
                prompt = current_head_line() + "\n" + FIRST_TEXT.format(n=timeout)
                reply = ask(prompt, img_path, timeout)
            except Exception as e:  # noqa: BLE001
                log.warning("assist ask 失败: %s", type(e).__name__)
                reply = None
            if reply is None:
                _step(res, "captcha human assist: timeout")
                continue
            nums = _parse_reply(reply, len(boxes))
            if nums is None:
                _step(res, "captcha human assist: reply invalid")
                try:
                    _send_help(client, settings, INVALID_TEXT.format(n=len(boxes)),
                               None, chat_id=chat_id)
                except Exception as e:  # noqa: BLE001
                    log.warning("assist DM 失败: %s", type(e).__name__)
                continue
            res.captcha_assist_replies = nums
            _step(res, f"captcha human assist: reply ok {' '.join(str(v) for v in nums)}")
            break
        else:
            _step(res, "captcha human assist: aborted")
            return "aborted"

        # 点击前复核：底图 src 未变才点（等待期间税局换图 → 按 refreshed 处理）
        try:
            cur = page.evaluate(CC.READ_BG_SRC_JS, sel["bg_img"])
        except Exception:  # noqa: BLE001
            cur = info.get("bgSrc")
        if cur != info.get("bgSrc"):
            _step(res, "captcha human assist: bg refreshed while waiting")
            rounds_done = round_k
            continue
        # 点击前重取弹窗几何——info 是发问时刻的快照，等待期间窗口移动/缩放/页面
        # 缩放都会让 rect 失效，点击落到弹窗之外（演练实测：用户视角「没有点选」，
        # 税局收不到答案判超时换图）。boxes 是图片像素坐标，同一张图不受影响。
        info2 = CC.read_popup(page, sel)
        if info2 is None:
            _step(res, "captcha human assist: popup gone before click")
            rounds_done = round_k
            continue
        if info2.get("bgSrc") != info.get("bgSrc"):
            _step(res, "captcha human assist: bg refreshed while waiting (re-read)")
            rounds_done = round_k
            continue
        points = []
        for v in (res.captcha_assist_replies or []):
            x0, y0, x1, y1 = boxes[v - 1]
            points.append({"x": (x0 + x1) / 2.0, "y": (y0 + y1) / 2.0})
        if not CC.click_captcha(page, points, info2, res, sel):
            return "aborted"
        outcome = CC._wait_settled(page, classifier or (lambda: "captcha"), info, sel, res)
        if outcome != "passed":
            # 复用 try_auto_click 同款判据（W-CAP22 真机）：确认已点击且弹窗消失、
            # 页面推进（sms/登录后）= 税局已接受，只是分类慢——判通过，不判换图
            try:
                popup_gone = page.locator("#tpass-captcha").count() == 0
            except Exception:  # noqa: BLE001
                popup_gone = False
            cls = None
            if popup_gone and classifier is not None:
                try:
                    cls = classifier()
                except Exception:  # noqa: BLE001
                    cls = None
            if popup_gone and cls in ("sms", "logged_in"):
                _step(res, f"captcha human assist: confirm clicked & popup gone & page advanced ({cls}) → passed")
                outcome = "passed"
            elif popup_gone and cls == "captcha":
                _step(res, "captcha human assist: popup still captcha → treated as rejected")
        rounds_done = round_k
        if outcome == "passed":
            _step(res, "captcha human assist: passed → stop before sms")
            try:
                if captcha_record_enabled(settings):
                    outcome2 = collect_and_save(
                        page, settings, None, auto_ok=True,
                        source_label="human-assist-accepted",
                        machine_clicks=getattr(res, "captcha_machine_clicks", None))
                    if outcome2.get("status") == "saved":
                        _step(res, f"captcha sample saved {outcome2['path']} (human-assist-accepted)")
            except Exception as e:  # noqa: BLE001
                log.warning("assist 样本落盘失败: %s", type(e).__name__)
            return "passed"
        _step(res, f"captcha human assist: {outcome}")

    _step(res, "captcha human assist: aborted")
    return "aborted"


def _step(res, text):
    if res is not None:
        res.steps.append(text)
    log.info("%s", text)
