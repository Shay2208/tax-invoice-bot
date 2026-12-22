# -*- coding: utf-8 -*-
"""W-CAP12 复审：OCR 读题面离线验证——对数据集 20 张 tip 跑 ExternalVLM.read_chars，
和各 json 的 tip 标签比。不碰浏览器；Key 走 keyring（zai/api_key_vlm3）。

用法：.venv\\Scripts\\python.exe tools\\captcha_ocr_check.py [--limit N]
输出：逐张 对/错 + 整条读对 x/20。
"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from bot.captcha_eval import ENGINES                       # noqa: E402
from bot import secrets as BS                             # noqa: E402

CROPS = ROOT / "data" / "scout" / "captcha-dataset" / "crops"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    a = ap.parse_args()
    key = BS.get_secret("zai/api_key_vlm3")
    if not key:
        print("未配置 zai/api_key_vlm3，停"); return 2
    ds = ROOT / "data" / "scout" / "captcha-dataset"
    tips = sorted(CROPS.glob("*-tip.png"))
    metas = {}
    for p in sorted(ds.glob("*.json")):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if isinstance(d.get("tip"), list) and d.get("id"):
            metas[str(d["id"])] = d
    rows = []
    ok_all = 0
    ocr_map = {}          # 实验 3 用：{id: [4字]}，超时/字数≠4 记 null
    out_path = ROOT / "data" / "scout" / "ocr-tip-chars.json"
    eng = ENGINES["vlm-external"](key=key, model="glm-5.3-flash", timeout=10)
    for tip in tips:
        sid = tip.name.replace("-tip.png", "")
        meta = metas.get(sid)
        if meta is None:
            print(f"{sid}: 无标签 json，跳过")
            continue
        label = [str(c) for c in meta["tip"]]
        try:
            got = eng.read_chars(str(tip))
        except Exception as e:  # noqa: BLE001
            print(f"{sid}: OCR 异常 {type(e).__name__}（label={''.join(label)}）")
            rows.append((sid, False, "".join(label), f"<{type(e).__name__}>"))
            ocr_map[sid] = None
            continue
        hit = got == label
        ocr_map[sid] = [str(c) for c in got] if len(got) == 4 else None
        ok_all += hit
        mark = "OK " if hit else "MISS"
        print(f"{sid}: {mark} label={''.join(label)} got={''.join(got)} ({eng.last_usage.get('total',0)}tok)")
        rows.append((sid, hit, "".join(label), "".join(got)))
        if a.limit and len(rows) >= a.limit:
            break
    print(f"\n整条读对 {ok_all}/{len(rows)}")
    out_path.write_text(json.dumps(ocr_map, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"OCR 字映射已存 {out_path}（实验 3 --tip-chars-from 用）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
