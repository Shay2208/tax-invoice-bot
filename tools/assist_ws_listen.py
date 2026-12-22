# -*- coding: utf-8 -*-
"""W-HUMAN1 演练辅助：长连接收「协助人发给机器人的单聊消息」，逐条追加到 jsonl。

用法：python tools/assist_ws_listen.py <输出jsonl路径>
每行：{"chat_id": ..., "sender": ..., "text": ..., "ts": 毫秒}
事件推送秒级到达（与 listener 同通道）；主线程跑 client.start()（Windows 线程内
跑 lark ws 会有 asyncio 事件循环冲突，勿改线程）。
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bot import config as C  # noqa: E402

import lark_oapi as lark  # noqa: E402

OUT = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("data/run/assist_replies.jsonl")
OUT.parent.mkdir(parents=True, exist_ok=True)
seen: set[str] = set()


def on_msg(data) -> None:
    try:
        ev = data.event
        chat = ev.message.chat_id
        mt = ev.message.message_type
        sender = ((ev.sender or None) and ev.sender.sender_id.open_id) or ""
        if mt != "text":
            return
        text = str((json.loads(ev.message.content or "{}") or {}).get("text") or "")
        msg_id = ev.message.message_id
        if msg_id in seen:
            return
        seen.add(msg_id)
        line = json.dumps({"chat_id": chat, "sender": sender, "text": text,
                           "ts": int(ev.message.create_time or 0)}, ensure_ascii=False)
        with OUT.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
        print("got:", sender[:10] + "***", text[:40], flush=True)
    except Exception as e:  # noqa: BLE001
        print("handler error:", type(e).__name__, e, flush=True)


def main() -> int:
    settings = C.load_settings(C.DEFAULT_SETTINGS_PATH)
    fs = settings.get("feishu") or {}
    handler = lark.EventDispatcherHandler.builder("", "").register_p2_im_message_receive_v1(on_msg).build()
    client = lark.ws.Client(fs["app_id"], C.get_secret(fs["app_secret_key"]),
                            event_handler=handler, log_level=lark.LogLevel.WARN)
    print("assist ws listening...", flush=True)
    client.start()
    return 0


if __name__ == "__main__":
    sys.exit(main())
