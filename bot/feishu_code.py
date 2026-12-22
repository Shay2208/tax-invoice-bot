"""路 C（W-XXX）：机器人直接读飞书「验证码接收中心」群取登录短信码。

前提事实（2026-12-04）：
- 税局短信已自动汇集在飞书群「验证码接收中心」，格式恒定
  「【广东税务】您的验证码是：xxxxxx（有效期为5分钟）…」；
- 现有应用权限 im:message.group_at_msg 只收 @机器人 的推送——该群消息不会 @
  机器人，事件流一条都收不到，所以必须**拉**历史接口（GET /im/v1/messages）。

设计（架构师 2026-12-04「二、短信方案」）：
- T_start 水位线：构造后先取该群最新一条消息（message_id + create_time），
  只认其后的消息——防止首次拉取读到堆积的旧验证码（历史污染防线）；
- CodeProvider 接口与 FileCodeProvider 一致：callable(entity, message) -> code|None；
- 只读这一个群：chat_id 必须显式配在 settings `login.code_chat_id`，未配拒跑；
  不匹配的消息在内存丢弃，不写日志/台账/ledger；
- 日志只记 message_id / create_time / 等待秒数，验证码与其他短信正文一律打码不落盘；
- 码距其 create_time 超 5 分钟不采用（税局短信有效期 5 分钟）；
- check()：进登录页之前先自检（token/读群失败直接报错，别让人白点一次验证码）。

权限：读群历史按文档口径需 im:message:readonly 或 im:message（现有），报
99991672 时去开放平台补 scope。
"""
from __future__ import annotations

import json
import logging
import re
import time
import unicodedata
from typing import Any, Callable

log = logging.getLogger(__name__)

SMS_CODE_RE = re.compile(r"【广东税务】\s*您的验证码是\s*[：:]\s*(\d{6})(?!\d)")
CODE_TTL_MS = 5 * 60 * 1000          # 税局短信有效期 5 分钟
POLL_INTERVAL_SEC = 3.0
WATERMARK_BACKOFF_SEC = 120          # start_time 比 T_start 再往前留 2 分钟


class FeishuCodeError(Exception):
    """自检失败（未配群 / 无权限 / 读群失败）——应在进登录页**之前**抛出。"""


def build_provider(settings: dict, entity: dict | None = None, *, check: bool = True) -> "FeishuCodeProvider":
    """W-CAP22 步骤 4a：取码工厂（runner._code_provider 与 listener 共用）。
    按主体（自然人）取群与发码机器人登记构造 provider；check=True 时先自检
    （失败抛 FeishuCodeError，别让人白点一次验证码）。"""
    from . import config as C
    from .feishu_client import FeishuClient
    chat_id = C.code_chat_id(settings, entity)
    # 未指明主体的旧流程不过滤（None）；指明了主体但没登记 → 空表 → check() 自检失败
    senders = C.code_senders(settings, entity) if entity is not None else None
    skew = int((settings.get("tax") or {}).get("sms_click_skew_sec", 2))
    timeout = int(settings["tax"]["sms_code_timeout_sec"])
    prov = FeishuCodeProvider(FeishuClient(settings), chat_id=chat_id, timeout_sec=timeout,
                              senders=senders, skew_sec=skew)
    if check:
        prov.check()
    return prov


def _extract_text(item: dict) -> str | None:
    """text / post 消息的纯文本；其他类型返回 None（跳过，不抛异常）。"""
    mt = item.get("msg_type")
    if mt == "text":
        try:
            return json.loads((item.get("body") or {}).get("content") or "{}").get("text")
        except Exception:  # noqa: BLE001
            return None
    if mt == "post":
        try:
            content = json.loads((item.get("body") or {}).get("content") or "{}")
            parts: list[str] = []
            for block in content.get("content") or []:
                for el in block or []:
                    if el.get("tag") == "text" and el.get("content"):
                        parts.append(el["content"])
            return "\n".join(parts) if parts else None
        except Exception:  # noqa: BLE001
            return None
    return None


class FeishuCodeProvider:
    """从指定飞书群拉历史消息取【广东税务】登录验证码。"""

    def __init__(self, client, chat_id: str, timeout_sec: int,
                 poll_sec: float = POLL_INTERVAL_SEC,
                 now_ms_fn: Callable[[], int] | None = None,
                 senders: list[str] | None = None,
                 skew_sec: int = 2):
        if not chat_id:
            raise FeishuCodeError("settings login.code_chat_id 未配置（验证码接收中心的 chat_id）")
        self.client = client
        self.chat_id = chat_id
        self.timeout_sec = int(timeout_sec)
        self.poll_sec = poll_sec
        self.now_ms = now_ms_fn or (lambda: int(time.time() * 1000))
        self.watermark_id: str | None = None
        self.watermark_ms = 0
        self.poll_start_ms = 0
        self.last_match: dict | None = None
        # W-CAP22 步骤1：发码机器人过滤 + 点击水位线
        # senders=None → 不过滤（旧结构/旧用例兼容）；=[] → 登录自检失败（未登记）
        self.senders = list(senders) if senders is not None else None
        self.skew_ms = int(skew_sec) * 1000
        self.clicked_ms: int | None = None   # 最近一次点「获取验证码」的时刻

    # ---- 自检 + 水位线（进登录页前调用） ------------------------------------
    def check(self) -> None:
        if self.senders is not None and not self.senders:
            raise FeishuCodeError(
                "本自然人未登记发码机器人（natural_persons[].code_senders），"
                "无法安全取码——登录自检失败，不进登录页")
        if self.watermark_id is not None:
            return
        since_sec = (self.now_ms() - WATERMARK_BACKOFF_SEC * 1000) // 1000
        try:
            data = self.client.get(
                "/im/v1/messages",
                params={"container_id_type": "chat", "container_id": self.chat_id,
                        "sort_type": "ByCreateTimeDesc", "page_size": 1,
                        "start_time": str(since_sec)},
            )
        except Exception as e:  # noqa: BLE001
            raise FeishuCodeError(f"验证码群读取失败（自检）：{e}") from e
        items = data.get("items") or []
        if items:
            latest = items[0]
            self.watermark_id = latest.get("message_id")
            self.watermark_ms = int(latest.get("create_time") or 0)
        else:
            self.watermark_id = "(none)"      # 群里暂无消息：其后所有消息都算新
            self.watermark_ms = 0
        log.info("验证码群自检 OK：水位线 message_id=%s create_time=%s",
                 self.watermark_id, self.watermark_ms)

    # ---- W-CAP22 步骤1：点击水位线 ------------------------------------------
    def mark(self) -> None:
        """点「获取验证码 / 重新获取」前调用：记点击时刻（取码时间下界），
        并尽力刷新水位线到群里最新一条（防上一轮用过的码复用）。"""
        self.clicked_ms = self.now_ms()
        try:
            self.watermark_id = None      # 强制重读最新水位线
            self.check()
        except Exception as e:  # noqa: BLE001   尽力而为：自检在进登录页前已过，这里失败不阻塞点击
            log.warning("mark() 刷新水位线失败（继续用旧水位线）: %s", e)

    # ---- CodeProvider 接口 ---------------------------------------------------
    def __call__(self, entity: dict, message: str) -> str | None:
        self.check()
        self.poll_start_ms = self.now_ms()
        self.last_match = None   # 每次调用重置（架构师接口约定）
        start_sec = max(0, (self.poll_start_ms - WATERMARK_BACKOFF_SEC * 1000) // 1000)
        deadline = time.time() + self.timeout_sec
        while time.time() < deadline:
            try:
                data = self.client.get(
                    "/im/v1/messages",
                    params={"container_id_type": "chat", "container_id": self.chat_id,
                            "sort_type": "ByCreateTimeAsc", "page_size": 50,
                            "start_time": str(start_sec)},
                )
            except Exception as e:  # noqa: BLE001   单轮失败不退出，下一轮再试
                log.warning("验证码群轮询失败（本轮跳过）: %s", e)
                data = {}
            # W-CAP22：一轮内可能有多条合格码（11:53 场景）——取 create_time 最新的一条
            best: tuple[dict, str] | None = None
            for item in data.get("items") or []:
                code = self._match(item)
                if code:
                    ct = int(item.get("create_time") or 0)
                    if best is None or ct >= int(best[0].get("create_time") or 0):
                        best = (item, code)
            if best is not None:
                item, code = best
                waited = int((self.now_ms() - self.poll_start_ms) / 1000)
                ct = int(item.get("create_time") or 0)
                # 消费该消息——水位线推进到它，同一轮外的旧码不再给（round 重取缺陷实证）
                self.watermark_id = item.get("message_id")
                self.watermark_ms = ct
                age = f"{max(0, (ct - (self.clicked_ms or ct)) / 1000):.0f}" if self.clicked_ms else "-"
                self.last_match = {"message_id": self.watermark_id,
                                   "create_time": ct,
                                   "waited_sec": waited,
                                   "age_sec": age}
                # 打码纪律：只记 id/时间/等待/年龄，验证码与短信正文不落日志
                log.info("收到验证码 message_id=%s create_time=%s 等待=%ss 年龄=%ss（内容已打码）",
                         item.get("message_id"), ct, waited, age)
                return code
            time.sleep(self.poll_sec)
        log.info("验证码群 %ss 内未出现新验证码（内容不落盘）", self.timeout_sec)
        return None

    def _match(self, item: dict) -> str | None:
        """四条才采用（W-CAP22 步骤1）：① 发送者是登记的发码机器人 ② create_time ≥
        点击时刻 − skew 容差（且在水位线后）③ 未超 5 分钟 ④ 格式命中。"""
        mid = item.get("message_id")
        try:
            ct = int(item.get("create_time") or 0)
        except (TypeError, ValueError):
            return None
        # ① 发送者过滤（sender.id_type=app_id；未登记/别人的只记 INFO 不采用）
        if self.senders is not None:
            sender = item.get("sender") or {}
            sid = str(sender.get("id") or "")
            if sender.get("id_type") != "app_id" or sid not in self.senders:
                log.info("忽略非登记发码机器人的消息 message_id=%s sender=%s…（id_type=%s）",
                         mid, sid[:6], sender.get("id_type"))
                return None
        # ② 时间下界：max(水位线, 点击时刻 − skew)；水位线之后 + 点击前(−容差)的旧码绝不采用
        lower = self.watermark_ms
        if self.clicked_ms is not None:
            lower = max(lower, self.clicked_ms - self.skew_ms)
        if mid == self.watermark_id or ct <= self.watermark_ms:
            return None                       # 早于 T_start 的历史污染，绝不采用
        if self.clicked_ms is not None and ct < self.clicked_ms - self.skew_ms:
            log.info("忽略点击之前的旧验证码 message_id=%s（早于点击时刻−容差）", mid)
            return None
        if lower > self.watermark_ms and ct < lower:
            return None
        # ③ 有效期
        if self.now_ms() - ct > CODE_TTL_MS:
            log.info("跳过过期验证码 message_id=%s（超 5 分钟）", mid)
            return None
        # ④ 格式
        text = _extract_text(item)
        if not text:
            return None                       # 非 text/post 或无正文：静默丢弃
        normalized = unicodedata.normalize("NFKC", text)
        m = SMS_CODE_RE.search(normalized)
        return m.group(1) if m else None
