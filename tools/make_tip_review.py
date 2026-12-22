"""Compose a review sheet: for each sample id, the tip strip (enlarged) + the bg image,
labelled with id, current tip labels and the architect's reading. Output PNG for the user.
Run: uv run --with pillow python tools/make_tip_review.py <out.png>
"""
import json
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
DS = ROOT / "data" / "scout" / "captcha-dataset"
CROPS = DS / "crops"

# id -> (architect reading of the tip chars, note)
ITEMS = [
    ("20261201-105438", ["彝", "门", "菊", "吉"], "当前标签第1字为空，架构师读「彝」"),
    ("20261203-180024", ["冬", "盛", "灯", "龘"], "当前标签第4字「鑣」，架构师读「龘」"),
    ("20261201-105021", ["校", "秋", "竹", "蠹"], "题面 4 字，架构师读数与标签一致（供核）"),
    ("20261202-092655", ["荷", "霞", "囊", "喜"], "题面 4 字，架构师读数与标签一致（供核）"),
]

FONT_CANDIDATES = [
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\msyhbd.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
    r"C:\Windows\Fonts\simsun.ttc",
]


def font(size: int):
    for p in FONT_CANDIDATES:
        if Path(p).exists():
            return ImageFont.truetype(p, size)
    return ImageFont.load_default()


def load(id_: str):
    p = DS / f"{id_}.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def main(out: str) -> int:
    f_title, f_lbl = font(26), font(22)
    row_h, pad = 260, 18
    W = 1100
    rows = []
    for id_, arch, note in ITEMS:
        rec = load(id_)
        cur = rec.get("tip") or []
        cur_s = " ".join((c if c else "∅") for c in cur) if cur else "（无记录）"
        tip = Image.open(CROPS / f"{id_}-tip-big.png").convert("RGB")
        bg = Image.open(CROPS / f"{id_}-bg.png").convert("RGB")
        # scale tip strip to ~56 px tall, bg to fit 300x180 box (x1.5 => 450x270 too tall; keep 240 tall)
        ts = 56 / tip.height
        tip = tip.resize((max(1, int(tip.width * ts)), 56), Image.LANCZOS)
        bs = min(440 / bg.width, 190 / bg.height)
        bg = bg.resize((int(bg.width * bs), int(bg.height * bs)), Image.LANCZOS)
        rows.append((id_, cur_s, " ".join(arch), note, tip, bg, rec.get("eval_include")))

    H = pad + 60 + len(rows) * (row_h + pad) + pad
    img = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(img)
    y = pad
    d.text((pad, y), "点选样本题面复核（4 张）— 题面条放大 + 底图", fill="black", font=f_title)
    y += 60
    for id_, cur_s, arch_s, note, tip, bg, inc in rows:
        d.rectangle([pad - 6, y - 6, W - pad + 6, y + row_h + 6], outline=(200, 200, 200), width=2)
        d.text((pad + 6, y + 4), f"{id_}", fill="black", font=f_lbl)
        d.text((pad + 6, y + 36), f"当前标签：{cur_s}", fill=(120, 60, 0), font=f_lbl)
        d.text((pad + 6, y + 68), f"架构师读数：{arch_s}", fill=(0, 90, 160), font=f_lbl)
        d.text((pad + 6, y + 100), note, fill=(90, 90, 90), font=font(18))
        if inc is False:
            d.text((pad + 6, y + 126), "（当前不计分 eval_include=false）", fill=(160, 0, 0), font=font(18))
        img.paste(tip, (pad + 6, y + 170))
        img.paste(bg, (W - pad - bg.width, y + 40))
        y += row_h + pad
    img.save(out)
    print(f"saved {out} {img.size}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
