"""飞书 intake：群 @机器人 / 财务私聊 → 解析开票申请 → 台账 → 回复。

纯逻辑（handle）与网络发送（dispatch）分离，方便测试。
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable

from . import config as C
from .bitable_sync import BitableSync
from .ledger import Ledger, LedgerError, TERMINAL, STATUS_ORDER
from .parser import GROUP_TEMPLATE, ParseError, format_group_template, parse_group_message

log = logging.getLogger(__name__)
MENTION_RE = re.compile(r"@_user_\d+")
# 短信验证码：必须**独占整行**（允许首尾空白）。历史写法用 re.search，
# p2p 里财务发「金额 10000 确认」里的 10000 也会被当验证码填进去 →
# 浪费一次登录、可能触发验证码锁定（评审 §1.2(3) N3）。
#
# W1：必须用 [0-9] 而不是 \d —— Python 的 \d 匹配 Unicode 数字，
# 全角「１２３４５６」会命中，且取出来仍是全角，填进税局登录框必失败。
# 取值前再做 NFKC 归一，把全角/数学字符统一成 ASCII（见 normalize_code）。
CODE_RE = re.compile(r"^\s*([0-9]{4,8})\s*$")
# 一个宽松的"里面像是有串数字"的探测，仅用于在格式不符时给人提示（不用于取值）
_CODE_LOOSE_RE = re.compile(r"(?<![0-9])([0-9]{4,8})(?![0-9])")


def normalize_code(text: str) -> str:
    """NFKC 归一后再抽 4–8 位 ASCII 验证码；不是"数字独占整行"就返回空串。

    全角数字（１２３４５６）经 NFKC 变成 123456 才会被接受；取出的值保证是 ASCII。
    """
    import unicodedata

    t = unicodedata.normalize("NFKC", text or "")
    m = CODE_RE.match(t)
    if not m:
        return ""
    return m.group(1)


@dataclass
class Incoming:
    message_id: str
    chat_id: str
    chat_type: str            # "p2p" | "group"
    text: str
    open_id: str              # 发信人
    mentions: list = field(default_factory=list)   # [(key, open_id, name)]
    root_id: str = ""
    thread_id: str = ""
    union_id: str = ""        # W3b：学习 known_open_ids 用（sender_id.union_id）

    @property
    def is_group(self) -> bool:
        return self.chat_type == "group"

    @property
    def clean_text(self) -> str:
        return MENTION_RE.sub("", self.text).strip()


@dataclass
class Reply:
    chat_id: str
    text: str
    reply_to: str = ""        # 回复哪条消息（message_id）
    open_id: str = ""         # 非空时按 open_id 发单聊
    image: str = ""           # 图片路径
    file: str = ""            # 文件路径
    in_thread: bool = False   # 群内回复走话题（不刷屏）；私聊无效（feishu.reply_in_thread）


def parse_event(ev) -> Incoming:
    """lark_oapi P2ImMessageReceiveV1 → Incoming（只认 text / post 两种消息）。"""
    msg = ev.event.message
    sender = ev.event.sender
    content = msg.content or "{}"
    try:
        body = json.loads(content)
    except Exception:
        body = {"text": content}
    if msg.message_type == "text":
        text = body.get("text", "")
    elif msg.message_type == "post":
        # 富文本：title + 内容。飞书实际有两种形状——{"zh_cn": [[el, ...], ...]}（语言包→段落）
        # 与直接 [[el, ...], ...]（段落列表，12-09 15:11 群里一条富文本即此形状，旧代码 .items() 抛
        # AttributeError → 整条事件被静默丢弃）。两种都认；其它形状返回空文本而不是抛异常。
        lines = []
        content = body.get("content")
        if isinstance(content, dict):
            paragraphs_iter = [p for paras in content.values() for p in (paras or [])]
        elif isinstance(content, list):
            paragraphs_iter = content
        else:
            paragraphs_iter = []
        for para in paragraphs_iter:
            if isinstance(para, dict):          # 个别形状段落本身是 {"content": [...]} / {"text": "..."}
                para = para.get("content") if isinstance(para.get("content"), list) else [para]
            if not isinstance(para, list):
                continue
            lines.append("".join(el.get("text", "") for el in para if isinstance(el, dict)))
        text = (body.get("title") or "") + ("\n" if body.get("title") else "") + "\n".join(lines)
    else:
        text = body.get("text") or ""
    mentions = []
    for m in msg.mentions or []:
        mid = getattr(m, "id", None)
        mentions.append((getattr(m, "key", ""), getattr(mid, "open_id", "") if mid else "", getattr(m, "name", "")))
    sid = sender.sender_id
    return Incoming(
        message_id=msg.message_id or "", chat_id=msg.chat_id or "", chat_type=msg.chat_type or "",
        text=text, open_id=getattr(sid, "open_id", "") if sid else "", mentions=mentions,
        root_id=msg.root_id or "", thread_id=msg.thread_id or "",
        union_id=getattr(sid, "union_id", "") if sid else "",
    )


class SeenStore:
    """message_id 去重（飞书事件可能重投），落盘到 data/seen.json，最多保留 max_n 条。"""

    def __init__(self, path: Path, max_n: int = 5000):
        self.path, self.max_n = Path(path), max_n
        try:
            self.ids: list[str] = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            self.ids = []
        self._set = set(self.ids)

    def seen(self, message_id: str) -> bool:
        return message_id in self._set

    def add(self, message_id: str) -> None:
        if message_id in self._set:
            return
        self.ids.append(message_id)
        self._set.add(message_id)
        if len(self.ids) > self.max_n:
            self._set -= set(self.ids[: len(self.ids) - self.max_n])
            self.ids = self.ids[-self.max_n:]
        try:
            self.path.write_text(json.dumps(self.ids), encoding="utf-8")
        except Exception:
            pass


# ---- 人工接力等待器：复核 Y / 验证码 ----
class Waiter:
    """allowed_open_ids 的三态语义（关键，别简化成 bool）：

    - ``None``  → 旧式"不限制"（只给交互测试/临时用；生产路径不得传 None）
    - ``[]``    → **fail-closed，拒绝所有人**
    - ``[id…]`` → 只认名单内的人

    历史上空列表等同"不限制"，导致 listener 拼不出财务名单时任何人（含申请人）
    都能过复核门。现在生产路径一律传列表，空列表即关死（评审 §1.2(3)）。
    """

    def __init__(self, kind: str, chat_id: str, timeout_sec: float, allowed_open_ids: list[str] | None = None):
        import threading
        self.kind, self.chat_id = kind, chat_id
        self.timeout = timeout_sec
        self.allowed: list[str] | None = (
            None if allowed_open_ids is None else [x for x in allowed_open_ids if x]
        )
        self.ev = threading.Event()
        self.value: str | None = None

    def matches(self, msg: Incoming) -> bool:
        if self.allowed is None:
            return True
        if not self.allowed:
            return False
        return msg.open_id in self.allowed

    def feed(self, msg: Incoming) -> bool:
        """返回 True 表示这条消息满足了等待。"""
        raise NotImplementedError

    def wait(self, timeout_sec: float | None = None) -> str | None:
        self.ev.wait(timeout_sec if timeout_sec is not None else 3600)
        return self.value

    def cancel(self) -> None:
        """W-CodeFirst ⑤：并行取码时另一路先到 → 取消本等待（wait 立即返回 None，
        持有线程自行从 intake.waiters 移出，不再吞后续私信）。"""
        self.value = None
        self.ev.set()


class ApproveWaiter(Waiter):
    """等待复核人在同一会话回复 approve_keyword（默认 Y）。"""

    def __init__(self, chat_id: str, keyword: str, timeout_sec: float, allowed_open_ids=None):
        super().__init__("approve", chat_id, timeout_sec, allowed_open_ids)
        self.keyword = keyword.strip()
        self.approved_by: str | None = None   # W-BIT2：回 Y/N 的 open_id（复核人列）

    def feed(self, msg: Incoming) -> bool:
        if msg.chat_id != self.chat_id or not self.matches(msg):
            return False
        t = msg.clean_text.strip().upper()
        if t == self.keyword.upper():
            self.approved_by = msg.open_id
            self.value, _ = "yes", self.ev.set()
            return True
        if t in {"N", "否", "不开", "取消"}:
            self.approved_by = msg.open_id
            self.value, _ = "no", self.ev.set()
            return True
        return False


class CodeWaiter(Waiter):
    """等待短信验证码。D-1=b 之后只收财务的码，且**只认私聊**（评审 §1.2(3)）。

    历史缺陷：不限会话 + 白名单含申请人 → 群里任何人发个 4–8 位数字（比如金额 10000）
    都会被当成短信码。现在：必须 p2p + 发信人在财务名单内。"""

    def __init__(self, timeout_sec: float, allowed_open_ids: list[str] | None = None, *, require_p2p: bool = True):
        super().__init__("code", "", timeout_sec, allowed_open_ids)
        self.require_p2p = require_p2p
        self.hits: list[str] = []

    def feed(self, msg: Incoming) -> bool:
        if self.require_p2p and msg.chat_type != "p2p":
            return False
        if not self.matches(msg):
            return False
        # W1：NFKC 归一后取值，保证交给税局的是 ASCII 数字
        code = normalize_code(msg.clean_text)
        if not code:
            return False
        self.value, _ = code, self.ev.set()
        return True

    def looks_like_code_attempt(self, msg: Incoming) -> bool:
        """消息里**含**一串 4–8 位数字但没独占整行 → 像在报码但格式不对。

        只用于给人回一句提示（"请只回复验证码数字"），绝不用于取值。
        """
        if self.require_p2p and msg.chat_type != "p2p":
            return False
        if not self.matches(msg):
            return False
        import unicodedata

        t = unicodedata.normalize("NFKC", msg.clean_text or "")
        return bool(_CODE_LOOSE_RE.search(t)) and not CODE_RE.match(t)


class Intake:
    def __init__(self, settings: dict, ledger: Ledger, client, seen: SeenStore | None = None,
                 on_confirmed: Callable[[str], None] | None = None,
                 queue_info: Callable[[], dict] | None = None):
        self.s = settings
        self.fs = settings["feishu"]
        self.ledger = ledger
        self.client = client
        self.bitable = BitableSync(client, ledger, settings)
        # W-CAP21 ①a：CLI 路径（inbox add 等经 Intake 构造）转 cancelled / reset 同步多维表
        from .bitable_sync import install_change_hook
        install_change_hook(ledger, client, settings)
        self.seen = seen
        self.on_confirmed = on_confirmed
        # W-QueueLock：只读队列回调（listener 注入）——忙碌登记卡片用，不碰队列本体
        self.queue_info = queue_info
        self.waiters: list[Waiter] = []

    # ---------- 主入口 ----------
    def _reply(self, msg: Incoming, text: str, **kw) -> Reply:
        """统一出口：按 feishu.reply_in_thread 与消息类型决定是否走话题（评审 §2②，WP5）。

        只有群消息 + 配置开启 + 确实是"回复某条消息"时才进话题；私聊/无 reply_to 时不算。
        """
        r = Reply(msg.chat_id, text, reply_to=kw.pop("reply_to", msg.message_id), **kw)
        # W-CAP8 ②：调用方显式传 in_thread=False → 主群时间线可见（登记卡片/确认回执用）
        if (msg.is_group and r.reply_to and self.fs.get("reply_in_thread", True)
                and kw.get("in_thread", None) is not False):
            r.in_thread = True
        return r

    def error_reply(self, msg: Incoming, err_type: str) -> Reply:
        """W-CAP8：处理链失败时的用户回执（去重标记在成功后才打，重发即可重跑）。"""
        return self._reply(msg, f"⚠️ 处理这条消息时出错（{err_type}）。可以**直接重发**一次；"
                          f"反复失败请联系管理员查日志。", reply_to=msg.message_id)

    def handle(self, msg: Incoming) -> list[Reply]:
        if not msg.message_id or not msg.chat_id:
            return []
        # W-CAP8：去重标记改在处理成功后由调用方（listener.on_event）打——
        # 此前在处理前 add，18:10 真单处理链一旦失败，重投/重发同 message_id 全被丢弃
        if self.seen and self.seen.seen(msg.message_id):
            return []
        text = msg.clean_text
        # W-CAP8 ①：手打「@机器人名 Y」不是真提及（18:26 真单实证）——把机器人名文字剥掉再匹配
        bot_name = C.bot_display_name(self.s)
        if bot_name and f"@{bot_name}" in msg.text:
            msg = replace(msg, text=msg.text.replace(f"@{bot_name}", ""))
            text = msg.clean_text
        if not text:
            # W-CAP8：@了机器人但无文字 → 也回执一句（此前静默，用户以为收到了）
            if msg.is_group and msg.mentions:
                return [self._reply(msg, "没看懂这条消息（没有文字内容）。请 @机器人 发「模板」，"
                              "按模板填写开票申请。", reply_to=msg.message_id)]
            return []
        # 1) 有人在等复核/验证码：先喂等待器
        for w in list(self.waiters):
            if w.feed(msg):
                self.waiters.remove(w)
                ack = "✅ 已收到，继续。" if w.kind == "approve" and w.value == "yes" else \
                      ("🛑 已取消开票。" if w.kind == "approve" else
                       ("✅ 已收到，马上点击。" if w.kind == "captcha-assist" else "✅ 验证码已收到。"))
                return [self._reply(msg, ack, reply_to=msg.message_id)]
        # 1b) 在等验证码、消息里也确实有数字，但没独占整行 → 别静默吞掉，告诉人格式不对
        for w in list(self.waiters):
            if w.kind == "code" and getattr(w, "looks_like_code_attempt", None) and w.looks_like_code_attempt(msg):
                return [self._reply(msg, "⚠️ 这不像验证码：请**只回复数字**（4–8 位，不要带其他文字），"
                              "否则会把金额/单号误当成验证码。",
                              reply_to=msg.message_id)]
        if text.startswith("/"):  # 以后放命令
            pass
        low = text.lower()
        # 2) 帮助 / 模板
        if low in {"帮助", "help", "模板", "?", "？"}:
            return [self._reply(msg, format_group_template(self.s), reply_to=msg.message_id)]
        # 3) 状态查询
        if low.startswith("状态"):
            return [self._reply(msg, self._status_text(msg), reply_to=msg.message_id)]
        # 4) 取消（W10：支持短单号 002 或完整单号；W10 真机首验：连写「取消001」也认，\s*）
        m = re.match(r"^取消\s*(INV-\d{8}-\d{4}|\d{1,4})$", text)
        if m:
            rid, hint = self._resolve_id(
                msg, m.group(1), (set(STATUS_ORDER) | {"needs_manual_check"}) - TERMINAL)
            if hint:
                return [self._reply(msg, hint, reply_to=msg.message_id)]
            return [self._reply(msg, self._cancel(rid, applicant_open_id=msg.open_id), reply_to=msg.message_id)]
        # 5) 确认：支持「确认」「确认 <申请单号>」「确认 <短号>」（多条待确认时后者才可选中）
        # W-CONFIRM-REMOVE：confirm_required=false（默认）时「确认」不再迁移状态——
        # 一律回引导语（handle 层短路，避免旧短号解析在 confirmed 单上先报「没有待确认申请」）
        ck = str(self.fs["confirm_keyword"]).strip()
        if m := re.match(rf"^{re.escape(ck)}(\s*(INV-\d{{8}}-\d{{4}}|\d{{1,4}}))?$", text):
            if not bool(self.fs.get("confirm_required", False)):
                # W-CONFIRM-REMOVE：默认回引导语，零迁移（连写「确认001」同样适用）
                return self._confirm(msg, request_id=m.group(2) or None)
            rid, hint = self._resolve_id(msg, m.group(2), {"parsed"})
            if hint:
                return [self._reply(msg, hint, reply_to=msg.message_id)]
            return self._confirm(msg, request_id=rid)
        # 5.5) 继续 <短号|完整单号>（W-ENT1）：waiting_entity → confirmed 重新入队
        m = re.match(r"^继续\s*(INV-\d{8}-\d{4}|\d{1,4})$", text)
        if m:
            rid, hint = self._resolve_id(msg, m.group(1), {"waiting_entity", "waiting_login"})
            if hint:
                return [self._reply(msg, f"没有申请单号 {m.group(1)} 的待切换主体申请。" if "没有" in hint else hint,
                                    reply_to=msg.message_id)]
            rec = self.ledger.get(rid)
            if rec.get("status") == "waiting_login":
                # W-CAP22 4b（用户硬原则）：登录失败流程内无人工介入——自动重试，不设「继续」出口
                return [self._reply(msg, f"ℹ️ {self._rid_label(rec)} 正在等待登录，机器人会自动重试"
                                         f"（5/15/30 分钟），无需人工继续；如持续失败会告警运维处理。",
                                    reply_to=msg.message_id)]
            ent = C.get_entity(self.s, rec.get("entity_id"))
            allowed = C.confirm_open_ids(self.s, ent, rec.get("applicant_open_id"))
            if msg.open_id not in allowed:
                return [self._reply(msg, f"⛔ {self._rid_label(rec)} 只有申请人或财务可以继续。", reply_to=msg.message_id)]
            rec = self.ledger.transition(rid, "confirmed", note="主体已切换，继续",
                                         waiting_entity_since=None)
            self.bitable.sync(rec)
            if self.on_confirmed:
                try:
                    self.on_confirmed(rec["request_id"])
                except Exception as e:
                    log.exception("on_confirmed 失败: %s", e)
            return [self._reply(msg, f"✅ {self._rid_label(rec)} 主体已切换，重新排队填票。这一步**不会开票**。",
                                reply_to=msg.message_id)]
        # 6) 复核词（没有等待器时提示）
        if text.strip().upper() == self.fs["approve_keyword"].upper():
            return [self._reply(msg, "当前没有等待复核的申请。复核词只在机器人发出票面截图后使用。", reply_to=msg.message_id)]
        # 7) 群里必须 @机器人；私聊必须在职白名单
        if msg.is_group:
            if not self.fs.get("allow_group_invoice", True):
                return []
            if not C.feishu_allowed_chat(self.s, msg.chat_id):
                return []
            if not msg.mentions:
                # W-CAP8 ①b（复审必修1）：只对本来会被静默丢弃的无 @ 群消息提示——
                # 命令与申请解析（上面各步）已照常走完，绝不拦「确认/取消/状态/申请」
                for w in list(self.waiters):
                    if w.kind == "approve" and getattr(w, "chat_id", None) == msg.chat_id:
                        return [self._reply(msg, "⏳ 我正在等财务复核：请回复 **Y**（通过，进入开具）或 "
                                      "**N**（拒绝）。（不用 @ 机器人，纯文字即可）",
                                      reply_to=msg.message_id)]
                return []  # 没被 @，不响应群消息
        else:
            if not C.feishu_allowed_user(self.s, msg.open_id):
                return [self._reply(msg, "你不在开票白名单里，请联系管理员在 settings.yaml feishu.allowed_users 添加。", reply_to=msg.message_id)]
        # 8) 当作开票申请解析
        return self._parse_and_create(msg)

    # ---------- 短单号（W10） ----------
    @staticmethod
    def short_id(request_id: str) -> str:
        """完整单号 → 短号：尾段流水 int，3 位补零（001/002…≥1000 自然 4 位）。"""
        m = re.search(r"-(\d{1,6})$", request_id or "")
        return f"{int(m.group(1)):03d}" if m else (request_id or "")

    @staticmethod
    def _rid_label(rec: dict) -> str:
        """统一显示口径：002（INV-20261202-0002）。注意「单号」一词在模板里是订单号
        （parser → ref_no），指申请单一律写「申请单号」。"""
        rid = rec.get("request_id", "")
        return f"{Intake.short_id(rid)}（{rid}）"

    def _resolve_id(self, msg: Incoming, token: str, statuses: set) -> tuple[str | None, str | None]:
        """W10：短号/完整单号 → (完整单号, 提示文案)。

        完整单号原样返回；短号按整数匹配 seq，解析范围 = 同会话（chat_id）+ 指定状态集合
        （确认 {parsed}；取消 = 非终态）——跨天残留的其他状态不会造成误报撞车。
        0 条/多条只回提示（最简兜底，不额外设计）。
        """
        if re.match(r"^INV-\d{8}-\d{4}$", token):
            return token, None
        try:
            seq = int(token)
        except ValueError:
            return None, f"申请单号 {token} 不合法"
        cands = []
        for r in self.ledger.list():
            if r.get("chat_id") != msg.chat_id or r.get("status") not in statuses:
                continue
            m = re.search(r"-(\d{1,6})$", r.get("request_id", ""))
            if m and int(m.group(1)) == seq:
                cands.append(r)
        if not cands:
            label = ("待切换主体申请" if statuses == {"waiting_entity"}
                     else "待确认申请" if statuses == {"parsed"} else "申请")
            return None, f"没有申请单号 {seq:03d} 的{label}。"
        if len(cands) > 1:
            return None, f"有多个申请单号 {seq:03d} 的待确认申请，请用完整单号（回复「状态」可查）。"
        return cands[0]["request_id"], None

    # ---------- 动作 ----------
    def _parse_and_create(self, msg: Incoming) -> list[Reply]:
        # W-CAP8：同 message_id 已建过单（上次处理到一半失败重发）→ 不重复建单，补发回执
        for r0 in self.ledger.list():
            if r0.get("message_id") == msg.message_id:
                return [self._register_reply(msg, r0)]
        default_ent = C.entity_for_user(self.s, msg.open_id) if not msg.is_group else None
        try:
            rec = parse_group_message(msg.text, self.s, default_entity_id=default_ent["entity_id"] if default_ent else None)
        except ParseError as e:
            errs = "\n".join(f"• {x}" for x in e.errors)
            tip = "" if msg.is_group else ("" if default_ent else f"\n（私聊不写主体时默认：{C.default_entity(self.s)['name']}）")
            return [self._reply(msg, f"❌ 申请没通过校验：\n{errs}{tip}\n\n按下面模板重发：\n" + format_group_template(self.s),
                          reply_to=msg.message_id)]
        rec.update({
            "status": "parsed", "source": "群聊" if msg.is_group else "私聊",
            "chat_id": msg.chat_id, "thread_id": msg.thread_id, "applicant_open_id": msg.open_id,
            "message_id": msg.message_id,
        })
        # W-QueueLock：申请人姓名（群消息 mention 里的名字；拿不到 = 后续文案写「申请人」）
        for _k, _oid, _name in msg.mentions or []:
            if _oid == msg.open_id and _name:
                rec["applicant_name"] = str(_name).strip()[:30]
                break
        rec = self.ledger.create(rec)
        # W-CONFIRM-REMOVE：建单即入队（feishu.confirm_required=false 默认）——
        # 「确认」环节取消，parsed→confirmed 由建单一气呵成（note=auto-confirmed，
        # confirmed_by 留空），随后直接调 on_confirmed 入队开跑。回滚开关 true = 回等确认。
        if not bool(self.fs.get("confirm_required", False)):
            rec = self.ledger.transition(rec["request_id"], "confirmed", note="auto-confirmed")
            self.bitable.sync(rec)
            if self.on_confirmed:
                try:
                    self.on_confirmed(rec["request_id"])
                except Exception as e:
                    log.exception("on_confirmed 失败: %s", e)
        else:
            self.bitable.sync(rec)
        # W-CAP8 ⑤：解析成功打一行 INFO（带完整单号+短号），不再只有日志里的原文
        log.info("开票申请已入库 %s（短号 %s）来源=%s 金额=%s",
                 rec["request_id"], Intake.short_id(rec["request_id"]),
                 rec.get("source"), rec.get("total_with_tax"))
        return [self._register_reply(msg, rec)]

    def _register_reply(self, msg: Incoming, rec: dict) -> Reply:
        """登记卡片（W-CONFIRM-REMOVE 新流程 + W-QueueLock 空闲/忙碌分版）。"""
        bot = C.bot_display_name(self.s)
        short = Intake.short_id(rec["request_id"])
        auto = not bool(self.fs.get("confirm_required", False))
        if bool(self.s.get("tax", {}).get("allow_real_issue", False)):
            gate_line = "当前策略允许真实开具：财务回「Y」后将**真实开具**发票。"
        else:
            gate_line = "当前策略禁止真开（硬闸关闭）：财务回「Y」后也会停在开具前，不真开。"
        if auto:
            notice_on = bool(self.fs.get("queue_notice", True))
            qi = None
            if notice_on and self.queue_info is not None:
                try:
                    qi = self.queue_info() or {}
                except Exception as e:  # noqa: BLE001
                    log.warning("queue_info 读取失败: %s", type(e).__name__)
                    qi = None
            busy = bool(qi and (qi.get("current") or (qi.get("ahead") or 0) > 0))
            if not notice_on:
                # 开关关 = 回到 W-CONFIRM-REMOVE 前现状文案
                next_line = "👉 已受理，开始自动填票（约 1–2 分钟，需要时会请你在私聊里帮忙点验证码）。\n"
                next_line += ("• 填好后发预览截图，**财务**回「@{bot} {yw}」才会真实开具；\n"
                              "• {gate}\n"
                              "回「@{bot} 取消 {short}」可撤销（填票开始前有效）。").format(
                                  bot=bot, yw=self.fs['approve_keyword'], gate=gate_line, short=short)
            elif busy:
                head = f"👉 已受理，排队中。机器人正在处理 {qi.get('current')}，"
                ahead = int(qi.get("ahead") or 0)
                if ahead > 0:
                    head += f"你前面还有 {ahead} 单。"
                else:
                    head = head.rstrip("，") + "。"
                next_line = (head + "\n"
                             "• 轮到时会在这里通知，请**不要重复发送**（重发会生成新单）；\n"
                             "• 填好后发预览截图，**财务**回「@{bot} {yw}」才会真实开具；\n"
                             "• {gate}\n"
                             "回「@{bot} 取消 {short}」可撤销（填票开始前有效）。").format(
                                 bot=bot, yw=self.fs['approve_keyword'], gate=gate_line, short=short)
            else:
                next_line = "👉 已受理，马上开始填票（约 2–3 分钟，需要时会在这里请你帮忙点验证码）。\n"
                next_line += ("• 填好后发预览截图，**财务**回「@{bot} {yw}」才会真实开具；\n"
                              "• {gate}\n"
                              "回「@{bot} 取消 {short}」可撤销（填票开始前有效）。").format(
                                  bot=bot, yw=self.fs['approve_keyword'], gate=gate_line, short=short)
        else:
            next_line = (f"👉 下一步：回复「@{bot} {self.fs['confirm_keyword']}」开始填票（群里不带 @ 我收不到）。\n"
                         f"   • 「{self.fs['confirm_keyword']}」只会让机器人去税局页面**填**发票，**不会开具**；\n"
                         f"   • 填好后发截图，需**财务**回复「@{bot} {self.fs['approve_keyword']}」；\n"
                         f"   • {gate_line}\n"
                         f"回「@{bot} 取消 {short}」可撤销（完整单号也可）。")
        return self._reply(msg, self._summary(rec) + "\n\n" + next_line,
                           reply_to=msg.message_id, in_thread=False)  # W-CAP8 ②：主群时间线可见

    def _confirm(self, msg: Incoming, request_id: str | None = None) -> list[Reply]:
        """「确认」——W-CONFIRM-REMOVE 后不再做状态迁移（feishu.confirm_required=true
        回滚态仍走原迁移，本函数开头即分流）。"""

        def _guide(short: str | None) -> list[Reply]:
            tip = f"现在申请后自动开始，不用回确认。要撤销请回「取消 {short}」。"
            return [self._reply(msg, tip, reply_to=msg.message_id)]

        if not bool(self.fs.get("confirm_required", False)):
            # 引导语：单号能对上就带短号，否则泛指
            short = None
            if request_id:
                short = Intake.short_id(request_id)
            else:
                for r in self.ledger.list(status="confirmed"):
                    if r.get("applicant_open_id") == msg.open_id or r.get("chat_id") == msg.chat_id:
                        short = Intake.short_id(r["request_id"])
                        break
            return _guide(short)
        if request_id:
            rec = self.ledger.get(request_id)
            if not rec:
                return [self._reply(msg, f"找不到申请单 {request_id}。", reply_to=msg.message_id)]
            if rec["status"] != "parsed":
                return [self._reply(msg, f"{self._rid_label(rec)} 当前状态 {rec['status']}，不是待确认状态。", reply_to=msg.message_id)]
            # 带单号时校验单号归属：不能跨单/跨会话确认别人的申请
            if msg.is_group and rec.get("chat_id") != msg.chat_id:
                return [self._reply(msg, f"{self._rid_label(rec)} 不属于本群，不能在这里确认。", reply_to=msg.message_id)]
            cands = [rec]
        else:
            cands = [r for r in self.ledger.list(status="parsed") if r.get("chat_id") == msg.chat_id]
            if not cands:
                cands = [r for r in self.ledger.list(status="parsed") if r.get("applicant_open_id") == msg.open_id]
        if not cands:
            return [self._reply(msg, "没有待确认的申请。先按模板发一条开票申请。", reply_to=msg.message_id)]
        if len(cands) > 1:
            ex = Intake.short_id(cands[0].get("request_id", ""))
            return [self._reply(msg, f"有多个待确认申请，请回复「状态」查看后用「确认 <申请单号>」指定，例如：确认 {ex}。", reply_to=msg.message_id)]
        rec = cands[0]
        # D-1 = b：确认门限申请人本人或财务（不再"群内任何人"）
        allowed_confirm = C.confirm_open_ids(self.s, C.get_entity(self.s, rec.get("entity_id")), rec.get("applicant_open_id"))
        if msg.open_id not in allowed_confirm:
            who = "申请人或财务"
            return [self._reply(msg, f"⛔ {self._rid_label(rec)} 只有{who}可以确认。", reply_to=msg.message_id)]
        rec = self.ledger.transition(rec["request_id"], "confirmed", confirmed_by=msg.open_id)
        self.bitable.sync(rec)
        if self.on_confirmed:
            try:
                self.on_confirmed(rec["request_id"])
            except Exception as e:
                log.exception("on_confirmed 失败: %s", e)
        # W2 ②：确认成功回复——明说这一步不开票、Y 只认财务
        bot = C.bot_display_name(self.s)
        return [self._reply(
            msg,
            f"✅ {self._rid_label(rec)} 已确认，排队填票（约 1 分钟）。这一步**不会开票**。\n"
            f"需要验证码时我会在这里喊财务；填好发截图，**财务**回「@{bot} {self.fs['approve_keyword']}」才进入开具。",
            reply_to=msg.message_id, in_thread=False)]  # W-CAP8 ②：主群可见

    def _cancel(self, request_id: str, applicant_open_id: str | None = None) -> str:
        """取消申请。D-1=b：只允许**申请人本人或财务**取消。"""
        try:
            rec = self.ledger.get(request_id)
            if not rec:
                return f"找不到 {request_id}"
            allowed = C.confirm_open_ids(self.s, C.get_entity(self.s, rec.get("entity_id")), rec.get("applicant_open_id"))
            if applicant_open_id is not None and applicant_open_id not in allowed:
                return f"⛔ {self._rid_label(rec)} 只有申请人或财务可以取消。"
            if rec["status"] in TERMINAL:
                return f"{self._rid_label(rec)} 已是 {rec['status']}，不能取消"
            rec = self.ledger.transition(request_id, "cancelled", note=f"用户取消（{applicant_open_id or '系统'}）")
            self.bitable.sync(rec)
            return f"🛑 已取消 {self._rid_label(rec)}"
        except LedgerError as e:
            return str(e)

    def _status_text(self, msg: Incoming) -> str:
        recs = [r for r in self.ledger.list() if r.get("chat_id") == msg.chat_id or r.get("applicant_open_id") == msg.open_id]
        recs = sorted(recs, key=lambda r: r.get("created_at", ""), reverse=True)[:5]
        if not recs:
            return "还没有申请记录。"
        lines = [f"{Intake.short_id(r['request_id'])}  {r['request_id']}  {r.get('status')}  {r.get('buyer', {}).get('name', '')}  ¥{r.get('total_with_tax', '')}"
                 + (f"  票号 {r['invoice_no']}" if r.get("invoice_no") else "") + (f"  ❗{r['error'][:60]}" if r.get("error") else "")
                 for r in recs]
        return "最近 5 条：\n" + "\n".join(lines)

    def _tax_basis_line(self, rec: dict) -> str:
        """确认卡片里的「含税口径」显式标注（D-3）。

        **只对部门「采购商品」格式**这条警告：那种消息本来就没有「含税」字段的位置，
        默认值最容易被当成事实（价税合计差 13%）。普通模板/JSON 申请有明确的键可填，
        不在这里重复打扰。

        W4：`_dept_format` 之前只写不读，导致非部门格式也弹同一条警告，字段名误导人。
        """
        if not rec.get("_dept_format"):
            return ""
        src = rec.get("price_includes_tax_source")
        incl = bool(rec.get("price_includes_tax"))
        if src == "explicit":
            # 部门格式里若显式写了「含税：是/否」，口径是明确的，不重复提示
            return ""
        if src == "entity_default":
            how = "按含税处理" if incl else "按不含税处理"
            return ("⚠️ 含税口径：消息里未写明，%s（主体默认）→ 不含税 %s，税额 %s，价税合计 %s"
                    % (how, rec.get("total_ex_tax"), rec.get("total_tax"), rec.get("total_with_tax")))
        if src == "fallback_false":
            return ("⚠️ 含税口径：未指定，按不含税处理 → 不含税 %s，税额 %s，价税合计 %s"
                    % (rec.get("total_ex_tax"), rec.get("total_tax"), rec.get("total_with_tax")))
        return ""

    def _summary(self, rec: dict) -> str:
        ent = C.get_entity(self.s, rec["entity_id"])
        b = rec["buyer"]
        lines = []
        aliased = False
        for ln in rec["lines"]:
            rate = "免税" if not ln.get("tax_rate") else "%g%%" % (float(ln["tax_rate"]) * 100)
            # 别名映射只用于查库；给用户看的摘要必须回显原话（name_raw）。
            # 若显示库内名，用户以为开的是"积木熊"，实际交易是"大疆…" —— 双方对不上账（评审 §2 发票内容失实风险）。
            shown = ln.get("name_raw") or ln["name"]
            if ln.get("name_raw") and ln.get("name_raw") != ln.get("name"):
                aliased = True
            # R-026：第 4 段填的是税额时换算出的税率，要在摘要里标出来，避免申请人以为是原话
            rate = ("%g%%（由税额 %.2f 换算）" % (float(ln["tax_rate"]) * 100, ln["_tax_amount_given"])
                    if ln.get("tax_rate_source") == "from_tax_amount" and ln.get("_tax_amount_given") is not None else rate)
            lines.append("%s × %s × %s @%s" % (shown, ln["qty"], ln["price"], rate))
        fr = rec.get("freight") or {}
        extra = ""
        if fr:
            extra = "\n运输：%s %s %s→%s 货物 %s" % (fr.get("vehicle_type"), fr.get("vehicle_no"), fr.get("origin"), fr.get("destination"), fr.get("cargo"))
        if aliased:
            extra += "\n（部分明细按主体配置映射到税局项目库开票，名称以上方申请原文为准）"
        # R-026：以税额反推的含税口径与申请写的不一致——必须显式标出，不能悄悄改
        if rec.get("_pit_declared") is not None:
            extra += ("\n⚠️ 含税口径已按税额反推：申请写「含税：%s」，但明细第 4 段是税额，"
                      "按该税额只有「%s」成立（%s）；如不对请取消后改写「含税」或直接写税率"
                      % ("是" if rec["_pit_declared"] else "否",
                         "含税" if rec.get("price_includes_tax") else "不含税",
                         "单价含税" if rec.get("price_includes_tax") else "单价不含税"))
        out = ("📝 已登记 申请单号：%s\n主体：%s\n票类：%s（单价%s）\n购买方：%s %s\n明细：\n- " % (
            self._rid_label(rec), ent["name"], "数电专票" if rec["invoice_type"] == "special" else "数电普票",
            "含税" if rec.get("price_includes_tax") else "不含税", b["name"], b["tax_id"]))
        out += "\n- ".join(lines) + extra
        out += "\n不含税 %s  税额 %s  价税合计 %s" % (rec.get("total_ex_tax"), rec.get("total_tax"), rec.get("total_with_tax"))
        line = self._tax_basis_line(rec)
        if line:
            out += "\n" + line
        if b.get("email"):
            out += "\n邮箱：" + str(b["email"])
        if rec.get("ref_no"):
            out += "\n单据号：" + str(rec["ref_no"])
        if rec.get("remark"):
            out += "\n备注：" + str(rec["remark"])
        return out


class FeishuDispatcher:
    """把 Reply 发出去。"""

    def __init__(self, client):
        self.c = client

    def _post_text(self, rid: str, text: str, *, receive_id_type: str = "chat_id",
                   reply_to: str | None = None, in_thread: bool = False) -> None:
        """R-027：文本分支统一走 post（富文本）；旧客户端无 post 方法 → 退回 text。"""
        if reply_to:
            if hasattr(self.c, "reply_post"):
                self.c.reply_post(reply_to, text, reply_in_thread=bool(in_thread))
            elif hasattr(self.c, "reply_text"):
                # 旧客户端（测试替身）兼容：先试带 in_thread，不支持再退化
                try:
                    self.c.reply_text(reply_to, text, reply_in_thread=bool(in_thread))
                except TypeError:
                    self.c.reply_text(reply_to, text)
        else:
            if hasattr(self.c, "send_post"):
                self.c.send_post(rid, text, receive_id_type=receive_id_type)
            elif hasattr(self.c, "send_text"):
                self.c.send_text(rid, text, receive_id_type=receive_id_type)

    def send(self, r: Reply) -> None:
        try:
            if r.open_id:
                if r.image:
                    self.c.send_image(r.open_id, self.c.upload_image(r.image), receive_id_type="open_id")
                elif r.file:
                    self.c.send_file(r.open_id, self.c.upload_file(r.file), receive_id_type="open_id")
                else:
                    self._post_text(r.open_id, r.text, receive_id_type="open_id")
            elif r.reply_to:
                if r.image:
                    self.c.send_image(r.chat_id, self.c.upload_image(r.image))
                elif r.file:
                    self.c.send_file(r.chat_id, self.c.upload_file(r.file))
                else:
                    self._post_text(r.chat_id, r.text, reply_to=r.reply_to, in_thread=r.in_thread)
            else:
                self._post_text(r.chat_id, r.text)
        except Exception as e:
            log.warning("飞书发送失败: %s", e)
