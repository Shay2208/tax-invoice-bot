"""验证码接力：登录时向"持办税员手机的人"要短信验证码。

CodeProvider 接口：callable(entity, message) -> str | None
  - TerminalCodeProvider：终端 input()（Phase 1，本机操作者就是财务）
  - FeishuCodeRelay：向 entity.finance_open_ids 发飞书卡片并等回复（Phase 2 实现）
"""
from __future__ import annotations

import re
import sys
from typing import Callable

CodeProvider = Callable[[dict, str], "str | None"]

_CODE_RE = re.compile(r"\b(\d{4,8})\b")


def extract_code(text: str | None) -> str | None:
    """从回复文本里抽 4–8 位数字验证码。"""
    if not text:
        return None
    m = _CODE_RE.search(text)
    return m.group(1) if m else None


class TerminalCodeProvider:
    """终端索取：适合本机单主体试跑。回车/超时返回 None。"""

    def __call__(self, entity: dict, message: str) -> str | None:
        print("\n" + "=" * 60, file=sys.stderr)
        print(f"[验证码请求] 主体 {entity['entity_id']}（{entity.get('name','')}）", file=sys.stderr)
        print(message, file=sys.stderr)
        print("=" * 60, file=sys.stderr)
        try:
            raw = input("请输入收到的短信验证码（直接回车放弃）: ").strip()
        except EOFError:
            return None
        return extract_code(raw) or (raw if raw.isdigit() else None)


class FileCodeProvider:
    """文件接力（非交互/后台运行）：写 <code_file>.request 标记 → 轮询 <code_file> 出现 → 读码即删。
    与 Phase 2 飞书接力语义一致：向"持手机的人"发请求，等回复，超时返回 None。"""

    def __init__(self, code_file, timeout_sec: int = 300, poll_sec: float = 2.0):
        from pathlib import Path
        self.path = Path(code_file)
        self.timeout_sec = timeout_sec
        self.poll_sec = poll_sec

    def __call__(self, entity: dict, message: str) -> str | None:
        import time
        from datetime import datetime
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.unlink(missing_ok=True)
        req = self.path.with_suffix(self.path.suffix + ".request")
        req.write_text(f"{datetime.now():%Y-%m-%d %H:%M:%S}\n主体 {entity['entity_id']} {entity.get('name','')}\n{message}\n→ 把验证码写入: {self.path}\n",
                       encoding="utf-8")
        print(f"\n[验证码请求] {message}\n  已写标记 {req}\n  等待验证码文件出现（≤{self.timeout_sec}s）: {self.path}", flush=True)
        deadline = time.time() + self.timeout_sec
        while time.time() < deadline:
            if self.path.exists():
                try:
                    raw = self.path.read_text(encoding="utf-8").strip()
                except Exception:  # noqa: BLE001
                    raw = ""
                if raw:
                    self.path.unlink(missing_ok=True); req.unlink(missing_ok=True)
                    code = extract_code(raw)
                    if code:
                        print(f"  [OK] 已收到验证码（{len(code)} 位）", flush=True)
                    return code
            time.sleep(self.poll_sec)
        req.unlink(missing_ok=True)
        print("  [!] 未在限时内收到验证码", flush=True)
        return None


class FirstCodeProvider:
    """W-XXX：多路验证码来源并存、先到先用（如 文件接力 ∥ 飞书验证码群）。

    每路在自己的线程里跑（各自阻塞轮询互不干扰），任一路先返回非 None 码即采用；
    全部超时返回 None。整体时限 = max(各路 timeout_sec)。

    W-CodeFirst 修复（真单 INV-20261211-0001，用户 12-11 11:0x 批准）：先到先用不得
    被卡——旧实现 `return` 写在 `with ThreadPoolExecutor` 块内，with 退出
    shutdown(wait=True) 要等其余路跑满 timeout；改 executor 不进 with、
    shutdown(wait=False, cancel_futures=True) 后立即交码。"""

    def __init__(self, providers: list):
        self.providers = providers

    def __call__(self, entity: dict, message: str) -> str | None:
        import concurrent.futures as cf
        if len(self.providers) == 1:
            return self.providers[0](entity, message)
        overall = max(getattr(p, "timeout_sec", 300) for p in self.providers)
        ex = cf.ThreadPoolExecutor(max_workers=len(self.providers))
        futs = [ex.submit(p, entity, message) for p in self.providers]
        try:
            for fut in cf.as_completed(futs, timeout=overall + 30):
                code = fut.result()
                if code:
                    ex.shutdown(wait=False, cancel_futures=True)
                    return code                      # 立即交码，不等其余路
        except cf.TimeoutError:
            pass
        finally:
            ex.shutdown(wait=False)                  # 全超时收尾（不阻塞）
        return None
