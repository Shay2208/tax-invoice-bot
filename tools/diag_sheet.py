# -*- coding: utf-8 -*-
"""临时（跑完即删）：20 张题面条拼一张对照图（带序号），供读图定真值。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from PIL import Image, ImageDraw  # noqa: E402

crops = Path("data/scout/captcha-dataset/crops")
tips = sorted(crops.glob("*-tip.png"))[:20]
CELL_W, CELL_H, LABEL = 620, 90, 34
sheet = Image.new("RGB", (CELL_W, CELL_H * len(tips)), "white")
d = ImageDraw.Draw(sheet)
for i, p in enumerate(tips):
    im = Image.open(p).convert("RGB")
    w, h = im.size
    scale = min((CELL_W - 90) / w, (CELL_H - 8) / h)
    im = im.resize((int(w * scale), int(h * scale)))
    y = i * CELL_H
    d.text((6, y + 8), f"{i:02d} {p.stem.replace('-tip','')}", fill="black")
    sheet.paste(im, (170, y + 4))
    d.line([(0, y), (CELL_W, y)], fill="red", width=2)
out = Path("%TEMP%") if False else Path.home() / "AppData" / "Local" / "Temp" / "cap14_tip_sheet.png"
sheet.save(out)
print(out)
print("\n".join(f"{i:02d} {p.stem.replace('-tip','')}" for i, p in enumerate(tips)))
