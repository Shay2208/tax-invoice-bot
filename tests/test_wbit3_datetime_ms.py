"""W-BIT3：多维表日期列写毫秒时间戳（真机 1254064 DatetimeFieldConvFail 修复）。

实勘（2026-12-04 10:50 Chief 对真实「开票台账」跑 bitable sync）：6 条记录全部
`PUT → 1254064 DatetimeFieldConvFail`，0 条同步。根因：`_iso()` 把日期列写成
"YYYY-MM-DD HH:MM" 字符串；飞书日期字段要 **毫秒级 epoch 时间戳（int）**。
受影响列 = config/bitable_fields.json 全部 type=datetime：开票时间/交付时间/
申请时间/最后处理时间（v1 遗留 + W-BIT2 新增，从未真开票所以一直没触发）。

契约：_ts_ms(v) → epoch 毫秒 int（>10**12）；缺失 → 不写 key（与占位列同口径）。
全部替身/离线，conftest 已隔离 data/logs/ledger。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bot.bitable_sync import record_to_fields
from tests.test_wbit2_v2_mapping import ENTITY, _rec  # 复用 W-BIT2 的夹具

DATETIME_COLUMNS = ("开票时间", "交付时间", "申请时间", "最后处理时间")


def _fields(**over):
    rec = _rec(**over)
    rec.setdefault("issued_at", "2026-12-04T11:00:00+08:00")
    rec.setdefault("delivered_at", "2026-12-04T11:30:00+08:00")
    return record_to_fields(rec, ENTITY)


def test_datetime_columns_are_epoch_ms_int():
    """飞书日期字段契约：毫秒级 int。修前是 "YYYY-MM-DD HH:MM" 字符串 → 红。"""
    f = _fields()
    for col in DATETIME_COLUMNS:
        v = f.get(col)
        assert isinstance(v, int) and v > 10**12, f"{col} 必须是毫秒时间戳 int，实际 {v!r}"
    # 抽查数值正确性：created_at=2026-12-04T10:00+08（=02:00Z）→ 1796349600000 ms
    expected = 1796349600000
    assert abs(f["申请时间"] - expected) < 1000, f"申请时间毫秒值不对: {f['申请时间']}"


def test_datetime_missing_not_written():
    """缺失 → 不写 key（与占位列同口径），不得写 None/空串。"""
    rec = _rec()
    rec.pop("delivered_at", None)
    f = record_to_fields(rec, ENTITY)
    assert "交付时间" not in f


def test_datetime_accepts_datetime_object():
    """datetime 对象输入同样出毫秒 int。"""
    from datetime import datetime, timezone, timedelta
    f = _fields(issued_at=datetime(2026, 12, 4, 11, 0, tzinfo=timezone(timedelta(hours=8))))
    assert isinstance(f["开票时间"], int) and f["开票时间"] > 10**12
