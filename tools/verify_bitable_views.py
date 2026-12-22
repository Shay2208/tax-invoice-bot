# -*- coding: utf-8 -*-
"""W-CAP21 备用回读工具（设计 §3.5）：lark-cli 用户身份只读，逐视图读
筛选 / 隐藏列 / 分组 / 排序 / 列顺序，与 config/bitable_views.json 逐项比对。

仅在机器人无 base:view:read（bitable provision --dry-run 出「未覆盖」行）时使用；
有视图权限时 provision --dry-run 就是完整回读，不需要本工具。

用法：
  python tools/verify_bitable_views.py --base-token OUc… --table-id tbl…
rc：0=全部一致；1=有差异；2=调用失败。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
CLI = os.path.expandvars(r"%APPDATA%\npm\lark-cli.cmd")

from bot.bitable_fields import LEGACY_TO_FINANCE  # noqa: E402
from bot.bitable_provision import load_spec  # noqa: E402


def _run(cmd: list[str]) -> dict | list | None:
    r = subprocess.run([CLI, *cmd, "--as", "user"], capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    out = (r.stdout or "").strip()
    if not out:
        raise RuntimeError(f"lark-cli 无输出: {' '.join(cmd[:4])}… {r.stderr[:200]}")
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        i = out.find("{")
        if i < 0:
            i = out.find("[")
        return json.loads(out[i:]) if i >= 0 else None


def _fin(name: str) -> str:
    return LEGACY_TO_FINANCE.get(name, name)


def _norm_set(conds) -> set:
    """条件集合归一（字段/选项翻财务名；value JSON 串解析；单元素布尔数组拆包）。"""
    out = set()
    for c in conds or []:
        if isinstance(c, dict):
            f = c.get("field_name") or c.get("field_id") or ""
            op = {"is": "==", "isNotEmpty": "non_empty", "contains": "intersects"}.get(c.get("operator"), c.get("operator"))
            v = c.get("value")
        else:
            f, op, v = c[0], c[1], c[2]
        if isinstance(v, str) and v:
            try:
                v = json.loads(v)
            except (json.JSONDecodeError, ValueError):
                pass
        if isinstance(v, list) and len(v) == 1 and isinstance(v[0], bool):
            v = v[0]
        if v in (None, ""):
            v = None
        if isinstance(v, list):
            v = frozenset(_fin(x) for x in v)
        out.add((_fin(f), op, v))
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-token", required=True)
    ap.add_argument("--table-id", required=True)
    a = ap.parse_args()
    spec = load_spec(ROOT / "config")
    cfg_views = {v["name"]: v for v in spec["views"]}

    views = _run(["base", "+view-list", "--base-token", a.base_token, "--table-id", a.table_id])
    items = views.get("items") or views.get("data", {}).get("items") or []
    live = {v.get("view_name"): v.get("view_id") for v in items}
    diffs = 0
    for name, vid in live.items():
        spec_v = cfg_views.get(name)
        if spec_v is None:
            continue
        try:
            flt = _run(["base", "+view-get-filter", "--base-token", a.base_token,
                        "--table-id", a.table_id, "--view-id", vid]) or {}
            vis = _run(["base", "+view-get-visible-fields", "--base-token", a.base_token,
                        "--table-id", a.table_id, "--view-id", vid]) or {}
            grp = _run(["base", "+view-get-group", "--base-token", a.base_token,
                        "--table-id", a.table_id, "--view-id", vid]) or {}
            srt = _run(["base", "+view-get-sort", "--base-token", a.base_token,
                        "--table-id", a.table_id, "--view-id", vid]) or {}
        except Exception as e:  # noqa: BLE001
            print(f"[FAIL] {name}: {e}")
            return 2
        conds = flt.get("conditions") or (flt.get("filter_info") or {}).get("conditions") or []
        ok_f = _norm_set(conds) == _norm_set([[c[0], c[1], c[2]] for c in spec_v["filter"]["conditions"]])
        print(f"  {name}: 筛选 {'OK' if ok_f else 'DIFF'}", end="")
        diffs += 0 if ok_f else 1
        for label, got, want in (
                ("分组", grp.get("group_config") or grp.get("group"), spec_v["group"]),
                ("排序", srt.get("sort_config") or srt.get("sort"), spec_v["sort"]),
                ("列顺序", vis.get("visible_fields") or vis.get("visible_fields_order"), spec_v["visible"])):
            got_n = [(_fin(x.get("field")) if isinstance(x, dict) else _fin(x)) for x in (got or [])]
            want_n = [(_fin(x.get("field")) if isinstance(x, dict) else _fin(x)) for x in want]
            ok = got_n == want_n or (got_n and got_n[0] == "申请单号" and got_n[1:] == want_n)
            print(f" {label} {'OK' if ok else f'DIFF({got_n} != {want_n})'}", end="")
            diffs += 0 if ok else 1
        print()
    print(f"  → 差异 {diffs} 处")
    return 0 if diffs == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
