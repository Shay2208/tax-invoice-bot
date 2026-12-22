"""W-LS2：conftest 补 ledger_path 重定向（测试判定 R-1204 低缺陷闭环）。

缺口：config.ledger_path 直挂 ROOT（config.py:243），不经 data_dir/logs_dir，
tests/conftest.py 的两个 redirect 管不到——用 DEFAULTS 路径构造 Ledger 的用例
会写真实 data/ledger.jsonl。

验红：修前本用例经 DEFAULTS 相对路径写到真实 ROOT/ledger.jsonl（哨兵变化即红）；
修后 ledger_path 相对路径重定向 tmp，哨兵不变。
（验红会向真实 ledger.jsonl 追加一条 LS2-VERIFY 记录——Chief 授权的红法，条目由
Chief 清理；修后本用例永不触碰真实文件。）
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bot import config as C
from bot.ledger import Ledger

REAL_LEDGER = C.ROOT / C.DEFAULTS["paths"]["ledger_file"]


def _sentinel() -> tuple[int, bytes]:
    st = REAL_LEDGER.stat()
    return st.st_mtime_ns, REAL_LEDGER.read_bytes()


def test_ledger_via_defaults_paths_lands_in_tmp(tmp_path):
    """DEFAULTS 路径构造 Ledger 并 create → 文件必须落 tmp，不碰真实 ledger.jsonl。"""
    before = _sentinel()
    s = C._deep_merge(C.DEFAULTS, {})   # 不覆盖任何 paths 键 = 走默认相对路径
    p = C.ledger_path(s)
    assert p != REAL_LEDGER, f"ledger_path 必须被 conftest 重定向，实际仍指真实文件 {p}"
    led = Ledger(p)
    led.create({"request_id": "LS2-VERIFY", "status": "parsed", "entity_id": "x1"})
    assert Path(p).exists() and "LS2-VERIFY" in Path(p).read_text(encoding="utf-8")
    assert not REAL_LEDGER.exists() or _sentinel() == before, "真实 ledger.jsonl 不得被测试触碰"


def test_ledger_path_absolute_still_respected(tmp_path):
    """绝对路径语义保持（与 data_dir/logs_dir 同规则）。"""
    s = C._deep_merge(C.DEFAULTS, {"paths": {"ledger_file": str(tmp_path / "my.jsonl")}})
    assert C.ledger_path(s) == tmp_path / "my.jsonl"
