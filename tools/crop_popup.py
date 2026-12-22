# -*- coding: utf-8 -*-
"""从 scout 全屏截图裁验证码弹窗 → captcha-dataset 样本。

锚定：橙色「确定」按钮（RGB≈250,190,80）在弹窗底部居中，宽≈300。
版式（2026-12-04 实测，与 20261204-094911.json crop 元数据一致）：
  bg  = 按钮顶上方 300×180；tip = bg 顶上方 43px 高条；modal 包住三者。
用法：
  uv run --no-project --python 3.12 --with pillow python tools/crop_popup.py \
      <scout.png>... --dataset data/scout/captcha-dataset [--tip 甲|乙|丙|丁]
题面初读由命令行给（逗号分隔，缺失位用 _），标签待架构师转正认读后回写。
"""
import json
import sys
import unicodedata
from datetime import datetime
from pathlib import Path

from PIL import Image

ORANGE = (250, 185, 70)


def find_button(im):
    """扫描橙色像素 → 连续行段 → 筛「宽 280–330、高 22–50」的块（确定按钮）。
    多处命中（页头国徽也是橙色系）取页面最下方那个；找不到返回 None。"""
    px = im.convert("RGB").load()
    w, h = im.size
    rows = {}
    for y in range(0, h):
        xs = [x for x in range(0, w, 2)
              if (lambda p: abs(p[0] - ORANGE[0]) < 30 and abs(p[1] - ORANGE[1]) < 35
                  and abs(p[2] - ORANGE[2]) < 60)(px[x, y])]
        if len(xs) >= 50:            # 每行 ≥50 个采样命中（≈100px 连续橙）
            rows[y] = (min(xs), max(xs))
    if not rows:
        return None
    # 聚成连续行段
    segs, cur = [], None
    for y in sorted(rows):
        if cur and y - cur[1] <= 3:
            cur[1] = y
            cur[2].append(rows[y])
        else:
            cur = [y, y, [rows[y]]]
            segs.append(cur)
    cands = []
    for y0, y1, rl in segs:
        hh = y1 - y0 + 1
        x0 = min(a for a, b in rl)
        x1 = max(b for a, b in rl)
        ww = x1 - x0
        if 250 <= ww <= 340 and 20 <= hh <= 50:
            cands.append((x0, y0, x1, y1))
    if not cands:
        return None
    return max(cands, key=lambda c: c[3])   # 最下方


def crop_one(png: Path, dataset: Path, tip: list[str]):
    im = Image.open(png)
    btn = find_button(im)
    if btn is None:
        return None, "未找到橙色确定按钮"
    bx0, by0, bx1, by1 = btn
    bw = bx1 - bx0
    bg_x0 = bx0 - max(0, (bw - 300) // 2)      # 按钮与 bg 同宽同 x（≈300）
    bg_y1 = by0 - 2
    bg = (bg_x0, bg_y1 - 180, bg_x0 + 300, bg_y1)
    tip_box = (bg[0], bg[1] - 4 - 43, bg[0] + 300, bg[1] - 4)
    modal = (bg[0] - 8, tip_box[1] - 4, bg[0] + 300 + 8, by1 + 8)
    sid = png.name.split("-login-captcha")[0]
    crops = dataset / "crops"
    crops.mkdir(parents=True, exist_ok=True)
    im.crop(bg).save(crops / f"{sid}-bg.png")
    im.crop(tip_box).save(crops / f"{sid}-tip.png")
    im.crop(tip_box).resize((600, 86)).save(crops / f"{sid}-tip-big.png")
    meta = {
        "id": sid,
        "source_png": str(png),
        "annotator": "程序员",
        "annotated_at": datetime.now().isoformat(timespec="seconds"),
        "tip": tip,
        "tip_annotator": "程序员初读（花体，待架构师转正认读+渲染对照复核）",
        "tip_source": "scout 全屏截图题面条初读",
        "tip_uncertain": [i for i, c in enumerate(tip) if c == "_"],
        "eval_include": False,
        "eval_positions": [i for i, c in enumerate(tip) if c != "_"],
        "eval_note": "W-CAP10 样本扩充：标签待复核，复核后改 eval_include=true",
        "crop": {"method": "tools/crop_popup.py：橙色确定按钮锚定+版式常量",
                 "coord": "全屏截图像素坐标 [x,y,w,h]，左上角原点", "dpr": 1,
                 "modal": [modal[0], modal[1], modal[2] - modal[0], modal[3] - modal[1]],
                 "bg": [bg[0], bg[1], 300, 180],
                 "tip": [tip_box[0], tip_box[1], 300, 43],
                 "files": {"bg": f"crops/{sid}-bg.png", "tip": f"crops/{sid}-tip.png",
                           "tip_big": f"crops/{sid}-tip-big.png"}},
    }
    out = dataset / f"{sid}.json"
    if out.exists():
        return sid, "已存在，跳过"
    out.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    return sid, "ok"


def main(argv):
    args = [a for a in argv if not a.startswith("--")]
    kv = {a.split("=")[0]: a.split("=", 1)[1] for a in argv if a.startswith("--") and "=" in a}
    dataset = Path(kv.get("--dataset", "data/scout/captcha-dataset"))
    tips = kv.get("--tips", "").split(",")
    pngs = [Path(a) for a in args]
    for i, png in enumerate(pngs):
        tip_raw = tips[i].strip() if i < len(tips) else ""
        tip = [c if c != "_" else "_" for c in tip_raw]
        sid, msg = crop_one(png, dataset, tip)
        print(f"{png.name}: {sid} {msg} tip={'|'.join(tip)}")


if __name__ == "__main__":
    main([unicodedata.normalize("NFC", a) for a in sys.argv[1:]])
