"""W-CAP1：点选验证码离线评测（本地引擎优先；外部 VLM 只留接口）。

数据集 = data/scout/poc-captcha/ 及后续样本目录：每样本一对
`<n>-tpass-captcha.png`（背景大图）+ `<n>-tpass-captcha.json`（tip_split 提示字序
+ bg 找字框）。**真值口径（如实说明）**：当前真值只有「提示字序 tip_split」；
框内字的真值没有人工标注，评分 = 提示字 ↔ 各框 OCR 读数的匹配。这意味着 OCR
读错但恰好匹配不上提示字时计错——口径偏严，不会把错的判成对。人工点选旁路
真值（点击坐标 = 框真值）由采集器逐步补，样本攒够前所有数字都标「初步」。

门槛（Chief 拍板）：整题全对率 ≥ 90% 且样本 ≥ 20 才接入登录；不足只报「初步」。
引擎可插拔：本地 OCR（ddddocr / rapidocr，经 uv 临时环境运行，不进项目 venv）、
本地 VLM / 外部 VLM（接口留空，未接）。不附着 9222、不发起真实登录。
"""
from __future__ import annotations

import json
import logging
import subprocess
import sys
import time
from pathlib import Path

log = logging.getLogger(__name__)

THRESHOLD_SAMPLE = 20
THRESHOLD_ALL_CORRECT = 0.90


# ---- 数据集 ------------------------------------------------------------------

def load_samples(directory: str | Path) -> list[dict]:
    """扫描目录：任意 *.json 含 tip_split（提示字序）+ bg（找字框）即一样本。

    背景大图取目录内首个 `*tpass-captcha.png`（PoC 目录现状：ocr-result.json +
    0-tpass-captcha.png）。无 tip_split 的 json 跳过并告警（无真值不打分）。"""
    d = Path(directory)
    bg_images = sorted(d.glob("*tpass-captcha.png"))
    out: list[dict] = []
    for jf in sorted(d.glob("*.json")):
        try:
            meta = json.loads(jf.read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            log.warning("样本 %s 解析失败，跳过: %s", jf.name, e)
            continue
        tip = meta.get("tip_split") or []
        if not tip:
            log.warning("样本 %s 缺 tip_split（无真值），跳过", jf.name)
            continue
        img = meta.get("bg_image") or (str(bg_images[0]) if bg_images else "")
        if not img or not Path(img).exists():
            log.warning("样本 %s 找不到背景图，跳过", jf.name)
            continue
        out.append({"name": jf.name, "json": str(jf), "image": img,
                    "tip_chars": [str(c) for c in tip],
                    "boxes": meta.get("bg") or []})
    return out


# ---- 引擎 --------------------------------------------------------------------
# 适配器契约：recognize(image_path, boxes) -> [str, ...]（与 boxes 等长，每框读数，
# 读不出为 ""）。评分统一在这里做，引擎只管读字。

class BaseEngine:
    name = "base"

    def recognize(self, image_path: str, boxes: list[dict]) -> list[str]:  # pragma: no cover
        raise NotImplementedError


class DdddocrEngine(BaseEngine):
    """本地 OCR：ddddocr 经 uv 临时环境跑（不污染项目 venv；venv 无 pip）。"""

    name = "ddddocr"

    _INNER = r"""
import json, sys
import ddddocr
from PIL import Image
img_path, boxes = sys.argv[1], json.loads(sys.argv[2])
ocr = ddddocr.DdddOcr(show_ad=False)
im = Image.open(img_path)
out = []
for b in boxes:
    x1, y1, x2, y2 = b["box"]
    crop = im.crop((x1, y1, x2, y2))
    tmp = img_path + ".crop.tmp.png"
    crop.save(tmp)
    try:
        out.append(ocr.classification(tmp) or "")
    except Exception:
        out.append("")
print(json.dumps(out, ensure_ascii=False))
"""

    def recognize(self, image_path: str, boxes: list[dict]) -> list[str]:
        # --no-project：脱离项目环境，--with 才真正生效（PoC 已验证的模式）
        cmd = ["uv", "run", "--no-project", "--python", "3.12",
               "--with", "ddddocr", "--with", "pillow",
               "python", "-c", self._INNER, image_path, json.dumps(boxes)]
        r = subprocess.run(cmd, capture_output=True, text=True,
                           encoding="utf-8", timeout=120)
        if r.returncode != 0:
            log.warning("ddddocr 引擎失败: %s", (r.stderr or "")[-200:])
            return ["" for _ in boxes]
        return json.loads(r.stdout.strip().splitlines()[-1])


class RapidocrEngine(BaseEngine):
    """本地 OCR：rapidocr-onnxruntime，同样 uv 临时环境。"""

    name = "rapidocr"

    _INNER = r"""
import json, sys
from rapidocr_onnxruntime import RapidOCR
from PIL import Image
img_path, boxes = sys.argv[1], json.loads(sys.argv[2])
engine = RapidOCR()
im = Image.open(img_path)
out = []
for b in boxes:
    x1, y1, x2, y2 = b["box"]
    crop = im.crop((x1, y1, x2, y2))
    tmp = img_path + ".crop.tmp.png"
    crop.save(tmp)
    res, _ = engine(tmp)
    out.append("".join(t for _, t in (res or [])))
print(json.dumps(out, ensure_ascii=False))
"""

    def recognize(self, image_path: str, boxes: list[dict]) -> list[str]:
        cmd = ["uv", "run", "--no-project", "--python", "3.12",
               "--with", "rapidocr-onnxruntime", "--with", "pillow",
               "python", "-c", self._INNER, image_path, json.dumps(boxes)]
        r = subprocess.run(cmd, capture_output=True, text=True,
                           encoding="utf-8", timeout=180)
        if r.returncode != 0:
            log.warning("rapidocr 引擎失败: %s", (r.stderr or "")[-200:])
            return ["" for _ in boxes]
        return json.loads(r.stdout.strip().splitlines()[-1])


class VlmLocalEngine(BaseEngine):
    """本地 VLM（Ollama 等）——接口占位，未接（本机无 ollama、无 GPU）。"""

    name = "vlm-local"

    def recognize(self, image_path: str, boxes: list[dict]) -> list[str]:
        raise NotImplementedError("本地 VLM 未接入（先看本地 OCR 数字再定）")


def _upscale_tip_for_ocr(path: str, target_h: int = 160) -> bytes:
    """W-CAP12 实验 1：OCR 前题面条放大——max(w,h)<400 且高 <target_h 时反复 ×2
    （300×43 → ×4 = 1200×172）。放大失败回退原图（不因放大挂掉而阻断 OCR）。"""
    data = Path(path).read_bytes()
    size = _png_size(path)
    if not size or max(size) >= 400 or size[1] >= target_h:
        return data
    import tempfile
    w, h = size
    cur = data
    with tempfile.TemporaryDirectory(prefix="tipocr-") as td:
        src = Path(td) / "tip.png"
        for _ in range(3):
            src.write_bytes(cur)
            up = _png_upscale2(str(src))
            if up is None:
                break
            cur, w, h = up, w * 2, h * 2
            if h >= target_h:
                break
    return cur


def _png_size(path: str) -> tuple[int, int] | None:
    """纯 Python 读 PNG IHDR 宽高（venv 无 PIL）。非 PNG/解析失败 → None（提示词省略尺寸行）。"""
    try:
        with open(path, "rb") as fh:
            head = fh.read(24)
        if head[:8] != b"\x89PNG\r\n\x1a\n" or head[12:16] != b"IHDR":
            return None
        return int.from_bytes(head[16:20], "big"), int.from_bytes(head[20:24], "big")
    except Exception:  # noqa: BLE001
        return None


def _png_upscale2(path: str) -> bytes | None:
    """纯 Python PNG 最近邻 ×2 放大（venv 无 PIL）。W-CAP7b：给 VLM 更大底图。

    支持 8-bit 灰度/RGB/灰+A/RGBA（colortype 0/2/4/6）与 palette（3，按 PLTE 展开），
    非隔行。8-bit 以外位深 / 隔行 / 解析失败 → None（调用方回退原图不放大）。
    输出行 filter 全 0，zlib 重压缩，IHDR 宽高 ×2，其余 chunk（PLTE）原样保留。
    """
    import struct
    import zlib as _zlib

    try:
        with open(path, "rb") as fh:
            raw = fh.read()
        if raw[:8] != b"\x89PNG\r\n\x1a\n":
            return None
        pos, ihdr, plte, idat = 8, None, None, bytearray()
        while pos + 8 <= len(raw):
            ln = int.from_bytes(raw[pos:pos + 4], "big")
            ctype = raw[pos + 4:pos + 8]
            data = raw[pos + 8:pos + 8 + ln]
            if ctype == b"IHDR":
                ihdr = data
            elif ctype == b"PLTE":
                plte = data
            elif ctype == b"IDAT":
                idat += data
            pos += 12 + ln
        if ihdr is None or len(ihdr) < 13 or not idat:
            return None
        w, h, depth, ctype_, comp, filt, interlace = struct.unpack(">IIBBBBB", ihdr[:13])
        if depth != 8 or interlace != 0 or comp != 0 or filt != 0:
            return None
        if ctype_ == 0:
            ch = 1
        elif ctype_ == 2:
            ch = 3
        elif ctype_ == 3:
            ch = 1
        elif ctype_ == 4:
            ch = 2
        elif ctype_ == 6:
            ch = 4
        else:
            return None
        if ctype_ == 3 and (plte is None or len(plte) % 3 != 0):
            return None
        raw2 = _zlib.decompress(bytes(idat))
        stride = w * ch
        if len(raw2) != h * (stride + 1):
            return None
        # 逐行 unfilter → 原始像素行
        rows: list[bytes] = []
        prev = bytearray(stride)
        off = 0
        for _ in range(h):
            ft = raw2[off]
            line = bytearray(raw2[off + 1:off + 1 + stride])
            off += 1 + stride
            if ft == 1:  # Sub
                for i in range(ch, stride):
                    line[i] = (line[i] + line[i - ch]) & 0xFF
            elif ft == 2:  # Up
                for i in range(stride):
                    line[i] = (line[i] + prev[i]) & 0xFF
            elif ft == 3:  # Average
                for i in range(stride):
                    a = line[i - ch] if i >= ch else 0
                    line[i] = (line[i] + ((a + prev[i]) >> 1)) & 0xFF
            elif ft == 4:  # Paeth
                for i in range(stride):
                    a = line[i - ch] if i >= ch else 0
                    b = prev[i]
                    c = prev[i - ch] if i >= ch else 0
                    p = a + b - c
                    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                    pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                    line[i] = (line[i] + pr) & 0xFF
            elif ft != 0:
                return None
            prev = line
            rows.append(bytes(line))
        if ctype_ == 3:  # palette 展开 → RGBA
            prows = []
            for line in rows:
                out = bytearray(w * 4)
                for i, idx in enumerate(line):
                    out[i * 4:i * 4 + 3] = plte[idx * 3:idx * 3 + 3]
                    out[i * 4 + 3] = 255
                prows.append(bytes(out))
            ch = 4
            rows = prows
        # 最近邻 ×2：每像素横向重复 2 次，每行纵向重复 2 次
        out_w, out_h = w * 2, h * 2
        stride2 = out_w * ch
        packed_rows = []
        for line in rows:
            big = bytearray(stride2)
            for x in range(w):
                src = line[x * ch:(x + 1) * ch]
                big[x * 2 * ch:(x * 2 + 2) * ch] = src * 2
            packed_rows.extend([bytes(big)] * 2)
        body = bytearray()
        for line in packed_rows:
            body += b"\x00" + line  # filter 0
        comp2 = _zlib.compress(bytes(body), 6)

        def _chunk(t: bytes, d: bytes) -> bytes:
            return (len(d).to_bytes(4, "big") + t + d
                    + (_zlib.crc32(t + d) & 0xFFFFFFFF).to_bytes(4, "big"))

        ihdr2 = struct.pack(">IIBBBBB", out_w, out_h, 8, 6 if ctype_ == 3 else ctype_,
                            0, 0, 0)
        out = bytearray(raw[:8])
        out += _chunk(b"IHDR", ihdr2)
        if ctype_ == 3 and plte:
            pass  # palette 已展开为 RGBA，不再写 PLTE
        out += _chunk(b"IDAT", comp2)
        out += _chunk(b"IEND", b"")
        return bytes(out)
    except Exception:  # noqa: BLE001
        return None


class VLMTransportError(Exception):
    """W-CAP22 步骤 5 小包：传输类失败（HTTP 非 200 / 超时 / 连接类 / 200 但内容不是
    JSON 数组）——路由表按此换下一条线路；字读错不算传输失败。"""


def parse_chars_text(text: str) -> list[str]:
    """OCR 题面输出解析容错（架构师步骤 5 改法 ③）：剥代码围栏、全角括号/逗号转半角，
    再取首尾 [ ] 之间 JSON 数组。解析不出 → VLMTransportError（200 但格式错，可换路由重试），
    空内容同理。"""
    t = (text or "").strip()
    import re as _re
    t = _re.sub(r"^```[a-zA-Z]*\s*", "", t)
    t = _re.sub(r"```\s*$", "", t).strip()
    for a, b in (("（", "["), ("）", "]"), ("，", ","), ("“", '"'), ("”", '"'),
                 ("'", '"'), ("'", '"')):
        t = t.replace(a, b)
    if "[" in t and "]" in t:
        t = t[t.index("["):t.rindex("]") + 1]
    try:
        arr = json.loads(t)          # 空内容/无数组 → 解析失败
    except Exception as e:  # noqa: BLE001  200 但不是 JSON 数组 → 传输类失败（可换路由）
        raise VLMTransportError(f"OCR 输出无法解析为 JSON 数组（{type(e).__name__}）") from e
    if not isinstance(arr, list):
        raise VLMTransportError("OCR 输出不是数组")
    return [str(x) for x in arr if isinstance(x, str)]


class VlmExternalEngine(BaseEngine):
    """外部视觉模型：Z.ai glm-5.4（用户拍板 2026-12-04）。

    输入 = 题面小图 + 底图小图 + 题面 4 字（**只收裁后小图**，全屏截图一律不出本机
    ——裁图在评测入口完成，provider 签名只接受弹窗 crop 路径）；输出 = 按题面字序
    的 4 个 {char, x, y}（底图像素坐标，相对底图左上角）。单次调用，不重试
    （上游 429/超时由评测入口按纪律换路由，不在引擎内重试）。

    配置：Key 只从 keyring `zai/api_key` 读（`runner.py secret set zai/api_key`）；
    base_url 可经 keyring `zai/base_url` 覆盖，默认 Z.ai 开放平台 chat/completions
    端点（以一次最小请求 HTTP 200 为核实标准）。Key 永不落日志/异常/git：
    请求失败只报 status code，不携带 headers/response 原文。"""

    name = "vlm-external"
    # Chief 12:1x 实测 HTTP 200（最小请求 glm-5.4，usage 20 token）——以此为准
    DEFAULT_BASE_URL = "https://api.z.ai/api/paas/v4"

    # W-CAP4：默认 glm-4.6v-flash（用户 14:06 拍板，免费视觉模型，注意有 429 限流实测）；
    # glm-5.4 经 keyring zai/model 或参数可配
    DEFAULT_MODEL = "glm-4.6v-flash"

    def __init__(self, base_url: str | None = None, key: str | None = None,
                 model: str | None = None, post_fn=None,
                 prompt_v2: bool = False, upscale_small: bool = False,
                 timeout: int = 90, prompt_v3: bool = False, prompt_v4: bool = False,
                 prompt_v5: bool = False, thinking_off: bool = False):
        # 显式传入优先（测试用）；模型缺省取 DEFAULT_MODEL（构造期落定，marks 分目录要用）
        # W-CAP7：prompt_v2 = 架构师 17:4x 提示词 v2 稿；upscale_small = 小图 ×2 放大
        # （默认全关，W-CAP5 影子路径不变）；timeout 放大模式由入口放宽到 180
        # W-CAP10：prompt_v3 = 两步法（先列全 glyphs 再对号 answer），与 v2 互斥
        if prompt_v2 and prompt_v3:
            raise ValueError("--prompt-v2 与 --prompt-v3 互斥")
        if prompt_v4 and (prompt_v2 or prompt_v3):
            raise ValueError("--prompt-v4 与 --prompt-v2/--prompt-v3 互斥")
        if prompt_v5 and (prompt_v2 or prompt_v3 or prompt_v4):
            raise ValueError("--prompt-v5 与 --prompt-v2/--prompt-v3/--prompt-v4 互斥")
        self._cfg = {"base_url": base_url, "key": key,
                     "model": model or self.DEFAULT_MODEL,
                     "prompt_v2": bool(prompt_v2),
                     "upscale_small": bool(upscale_small),
                     "timeout": int(timeout),
                     "prompt_v3": bool(prompt_v3),
                     "prompt_v4": bool(prompt_v4),
                     "prompt_v5": bool(prompt_v5),
                     "thinking_off": bool(thinking_off)}
        self._post = post_fn or self._post_default
        self.last_usage = {"prompt": 0, "completion": 0, "total": 0}

    def _resolve(self) -> tuple[str, str, str]:
        from . import secrets as BS
        bu = self._cfg["base_url"] or BS.get_secret("zai/base_url") or self.DEFAULT_BASE_URL
        md = self._cfg["model"] or BS.get_secret("zai/model") or self.DEFAULT_MODEL
        # W-CAP7b：模型名可带 @tag 后缀（如 glm-5.3-flash@wcap7）——@前给 API，
        # @后缀只用于 marks 目录/键名区分轮次，不发给上游。
        md = md.split("@", 1)[0]
        # W-CAP4b：glm-4.6v-flash 用第二把 Key（用户 15:5x 提供，keyring zai/api_key_vlm
        # ——主 Key 对 flash 全程 429 配额不足）。显式 key 参数（测试）优先。
        ky = self._cfg["key"]
        if not ky and md.startswith("glm-4.6v-flash"):
            ky = BS.get_secret("zai/api_key_vlm") or BS.get_secret("zai/api_key") or ""
        if not ky:
            ky = BS.get_secret("zai/api_key") or ""
        return bu.rstrip("/"), ky, md

    def read_chars(self, image_path: str) -> list[str]:
        """W-CAP12：OCR 题面条——读「请依次点击：」后面的汉字，输出 JSON 字符串数组。

        单图短调用（线上无人工标签时先读题面字，再走 v2 recognize）。失败抛异常，
        由调用方转步骤行；字数校验也在调用方（≠4 视为 bad）。"""
        import base64
        base_url, key, model = self._resolve()
        if not key:
            raise RuntimeError("外部 VLM 未配置（keyring）")
        b64 = base64.b64encode(_upscale_tip_for_ocr(image_path)).decode()
        payload = {
            "model": model, "temperature": 0, "top_p": 1,
            # W-CAP14 ①附（Chief 裁定 12-07）：OCR 也关思考——离线验证 20 张题面
            # 9/20（基线开思考 7/20）、中位 1.7s、超时/空 0
            **({"thinking": {"type": "disabled"}} if self._cfg["thinking_off"] else {}),
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
                {"type": "text", "text": (
                    "这张图是验证码题面条。请读出『请依次点击：』后面的全部汉字，"
                    "按顺序只输出 JSON 字符串数组，如 [\"棚\",\"仁\",\"需\",\"水\"]，"
                    "不要其他文字。")}]}],
        }
        data = self._post(base_url + "/chat/completions",
                          {"Authorization": f"Bearer {key}"}, payload,
                          timeout=self._cfg["timeout"])
        u = data.get("usage") or {}
        self.last_usage = {"prompt": int(u.get("prompt_tokens") or 0),
                           "completion": int(u.get("completion_tokens") or 0),
                           "total": int(u.get("total_tokens") or 0)}
        text = (((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "")
        self.last_raw = {"raw_text": text, "model": model, "prompt": "ocr"}
        try:
            return parse_chars_text(text)
        except Exception as e:  # noqa: BLE001  200 但内容不是 JSON 数组 → 传输类失败（可换路由）
            raise VLMTransportError(f"OCR 输出无法解析为 JSON 数组（{e}；原文在 last_raw）") from e

    def list_boxes(self, image_path: str) -> list[list[int]]:
        """W-HUMAN1：人工辅助点选——AI 只列候选框（编号由代码画，不让模型标）。

        单图短调用，提示词与任务书 §6 逐字同源；返回 [[x0,y0,x1,y1], …] 像素坐标。
        解析不出 JSON 数组抛 VLMTransportError（传输类，可由调用方换路由）。"""
        import base64
        from pathlib import Path as _P
        base_url, key, model = self._resolve()
        if not key:
            raise RuntimeError("外部 VLM 未配置（keyring）")
        from .captcha_human import LIST_PROMPT   # 延迟导入避免环
        size = _png_size(image_path) if "_png_size" in globals() else None
        if size is None:
            from PIL import Image  # 尺寸兜底：提示词要写宽高
            with Image.open(image_path) as im:
                size = im.size
        b64 = base64.b64encode(_P(image_path).read_bytes()).decode()
        payload = {
            "model": model, "temperature": 0, "top_p": 1,
            **({"thinking": {"type": "disabled"}} if self._cfg["thinking_off"] else {}),
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
                {"type": "text", "text": LIST_PROMPT.format(w=size[0], h=size[1])}]}],
        }
        data = self._post(base_url + "/chat/completions",
                          {"Authorization": f"Bearer {key}"}, payload,
                          timeout=self._cfg["timeout"])
        u = data.get("usage") or {}
        self.last_usage = {"prompt": int(u.get("prompt_tokens") or 0),
                           "completion": int(u.get("completion_tokens") or 0),
                           "total": int(u.get("total_tokens") or 0)}
        text = (((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "")
        self.last_raw = {"raw_text": text, "model": model, "prompt": "list-boxes"}
        try:
            arr = json.loads(text[text.index("["):text.rindex("]") + 1])
        except Exception as e:  # noqa: BLE001
            raise VLMTransportError(f"list_boxes 输出无法解析为 JSON 数组（{e}；原文在 last_raw）") from e
        out = []
        for it in arr if isinstance(arr, list) else []:
            bb = it.get("box", it.get("bbox")) if isinstance(it, dict) else it
            if isinstance(bb, (list, tuple)) and len(bb) == 4:
                try:
                    out.append([int(bb[0]), int(bb[1]), int(bb[2]), int(bb[3])])
                except (TypeError, ValueError):
                    continue
        return out

    @staticmethod
    def _post_default(url, headers, payload, timeout):
        import requests
        try:
            resp = requests.post(url, headers=headers, json=payload, timeout=timeout)
        except requests.RequestException as e:  # 超时/连接类 → 传输类失败
            raise VLMTransportError(f"VLM 请求传输失败: {type(e).__name__}") from e
        # Key 纪律：失败只报 status，不带 headers/response 原文（防 traceback 泄 Key）
        if resp.status_code != 200:
            raise VLMTransportError(f"VLM 请求失败 HTTP {resp.status_code}")
        try:
            return resp.json()
        except ValueError as e:
            raise VLMTransportError(f"VLM 响应不是 JSON: {e}") from e

    def _build_prompt(self, tip_chars: list[str], bg_size: tuple[int, int] | None,
                      v2: bool = False, v5: bool = False) -> str:
        """W-CAP3：提示词写明底图宽高、按序输出 n 项（n = 有效字数，不写死 4）。
        W-CAP7 v2（架构师 17:4x 稿）：box 键、中心=包围盒几何中心、删 -1 放弃规则
        （每字必答，认不准找最像）、去掉误导性的「蓝色书法字」。"""
        n = len(tip_chars)
        chars = "、".join(tip_chars)
        # W-CAP12 实验 2：v5 = selfread——不写题面字名（线上没有标签），让模型
        # 自己读题面；首句和 char 说明改，其余与 v2 逐字相同
        if v5:
            first_line = (f"第一张图是验证码题面，「请依次点击：」后面有 {n} 个字。"
                          f"请以第一张图为准，按这些字在题面上出现的先后顺序作答。\n")
        else:
            first_line = f"第一张图是验证码题面，共 {n} 个字，按序为：{chars}。\n"
        if v2 or v5:
            size_line = (f"尺寸 {bg_size[0]}×{bg_size[1]} 像素，" if bg_size else "")
            char_desc = "照题面抄写的字（认不准写最像的）" if v5 else "题面字"
            return (
                first_line
                + f"第二张图是点选底图，{size_line}上面有 5～7 个颜色各异的书法字"
                f"（含干扰字，可能旋转、重叠）。\n"
                f"请在这张底图上找到题面这 {n} 个字。每个题面字都一定在底图上，"
                f"不同的题面字对应底图上不同的字。\n"
                f"对每个题面字：\n"
                f"① 先框出它全部可见笔画的外接矩形 box=[x0,y0,x1,y1]（紧贴笔画，不含背景）；\n"
                f"② 再给出中心点 x,y，即 box 的几何中心 ((x0+x1)/2,(y0+y1)/2)，"
                f"落在字的正中间——不是字的左下角、不是笔画起点，也不是字下方或旁边的空白。\n"
                f"坐标用第二张图的像素坐标：左上角为原点，x 向右，y 向下"
                + (f"，x 在 0～{bg_size[0]}，y 在 0～{bg_size[1]}。\n" if bg_size else "。\n")
                + f"每个字都必须给出 box 和中心点，不允许留空或填 -1；"
                  f"认不准就选最像的那个字的位置。\n"
                f"严格按题面字序输出 JSON 数组，共 {n} 项，每项："
                f"{{\"char\":\"{char_desc}\",\"box\":[x0,y0,x1,y1],\"x\":中心x,\"y\":中心y}}\n"
                f"只输出 JSON 数组，不要其他文字。"
            )
        size_line = (f"第二张图（点选底图）尺寸为 {bg_size[0]}×{bg_size[1]} 像素。" if bg_size
                     else "")
        return (
            f"第一张图是验证码题面（{n} 个字，按序）：{' '.join(tip_chars)}。"
            f"第二张图是点选底图（含 5-7 个蓝色书法字，可能有干扰字、旋转、重叠）。{size_line}"
            f"请在底图中定位题面 {n} 个字：先给出每个字的包围盒 [x0,y0,x1,y1]（字的外接矩形四角像素），"
            f"再给出中心坐标。中心必须是字的几何中心，即包围盒的正中点 ((x0+x1)/2,(y0+y1)/2)，"
            f"不是字的左下角、不是笔画起点、不是字框外空白。"
            f"严格按题面字序输出 JSON 数组 {n} 项："
            "[{\"char\":\"题面字\",\"bbox\":[x0,y0,x1,y1],\"x\":中心x,\"y\":中心y}, …]，"
            "x,y 为中心像素坐标（第二张图内，左上角原点）。"
            "找不到的字输出 {\"char\":\"?\",\"bbox\":null,\"x\":-1,\"y\":-1}。"
            "只输出 JSON 数组，不要其他文字。"
        )

    def _build_prompt_v3(self, tip_chars: list[str], bg_size: tuple[int, int] | None) -> str:
        """W-CAP10 两步法（架构师 12-06 稿）：第一步列全底图字 glyphs，第二步对号 answer。"""
        n = len(tip_chars)
        chars = "、".join(tip_chars)
        size_line = (f"尺寸 {bg_size[0]}×{bg_size[1]} 像素，" if bg_size else "")
        rng = (f"坐标用第二张图的像素坐标：左上角为原点，x 向右，y 向下，x 在 0～{bg_size[0]}，"
               f"y 在 0～{bg_size[1]}。" if bg_size else "坐标用第二张图的像素坐标：左上角为原点。")
        return (
            f"第一张图是验证码题面，共 {n} 个字，按序为：{chars}。\n"
            f"第二张图是点选底图，{size_line}上面有若干个颜色各异的书法字（含干扰字，可能旋转、重叠）。\n"
            f"分两步做：\n"
            f"第一步：把底图上所有能看到的字逐个找出来（包括干扰字，一般 4～8 个，不限于题面数量），"
            f"按从左到右、从上到下编号，写出每个字你看它是什么字（认不准就写最像的字）和它全部可见笔画的"
            f"外接矩形 box=[x0,y0,x1,y1]（紧贴笔画，不含背景）。\n"
            f"第二步：对题面这 {n} 个字，逐个在第一步的清单里找对应的字：字形相同就是它；"
            f"没有完全相同的，就选最像的那一个，并把 match 标成 closest。"
            f"每个底图字最多对应一个题面字，不要把两个题面字指到同一个字。\n"
            f"{rng}每个题面字都必须作答，不允许留空或填 -1。\n"
            f"只输出一个 JSON 对象：\n"
            f"{{\"glyphs\":[{{\"id\":1,\"char\":\"字\",\"box\":[x0,y0,x1,y1]}}, …],\n"
            f" \"answer\":[{{\"tip\":\"题面字\",\"glyph\":对应清单里的id,\"char\":\"该位置的字\","
            f"\"box\":[x0,y0,x1,y1],\"x\":中心x,\"y\":中心y,\"match\":\"exact 或 closest\"}}, …]}}\n"
            f"answer 必须正好 {n} 项、顺序与题面一致；x,y 是 box 的几何中心 ((x0+x1)/2,(y0+y1)/2)，"
            f"落在字的正中间。不要输出其他文字。"
        )

    def recognize(self, tip_image_path: str, bg_image_path: str,
                  tip_chars: list[str], post_fn=None) -> list[dict]:
        """题面+底图+题面字序 → 按序坐标。

        W-CAP3：① tip 里 None/缺失位不喂模型（105438 实证 "None" 被当字名）；
        ② 提示词写明底图宽高、按序输出 n 项；③ **按序解析**返回数组，不按字名回查
        （题面有重复字时按字回查必然错位）。返回数组与 tip_chars 等长，null 位为
        {char: None, x: -1, y: -1}。单次调用，无重试。"""
        import base64
        base_url, key, model = self._resolve()
        if not key:
            raise RuntimeError("外部 VLM 未配置（keyring zai/api_key）")
        # ① 剔 null：只喂有效字，记录原位次
        valid = [(i, str(c)) for i, c in enumerate(tip_chars) if c is not None]
        bg_size = _png_size(bg_image_path)
        b64_tip = base64.b64encode(Path(tip_image_path).read_bytes()).decode()
        # W-CAP7b：底图 ×2 放大（W-CAP7 改为开关 --upscale-small 门控，规则
        # max(w,h)<450 才放；300×180→2、600×360→1），失败回退原图 scale=1
        scale = 1
        up = None
        if self._cfg["upscale_small"] and bg_size and max(bg_size) < 450:
            up = _png_upscale2(bg_image_path)
            scale = 2 if up is not None else 1
        bg_bytes = up if up is not None else Path(bg_image_path).read_bytes()
        b64_bg = base64.b64encode(bg_bytes).decode()
        sent_size = tuple(s * scale for s in bg_size) if bg_size else None
        payload = {
            "model": model,
            # W-CAP5 C：同图重复调用不稳的头号嫌疑——显式固定采样参数（架构师 14:4x）
            "temperature": 0,
            "top_p": 1,
            # W-CAP13-C：关思考对照（zai GLM 惯例 thinking.type=disabled）；
            # 默认不发该字段，既有请求一字不动
            **({"thinking": {"type": "disabled"}} if self._cfg["thinking_off"] else {}),
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64_tip}"}},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64_bg}"}},
                {"type": "text", "text": (
                    self._build_prompt_v3([c for _, c in valid], sent_size)
                    if self._cfg["prompt_v3"] else
                    self._build_prompt_v4([c for _, c in valid], sent_size)
                    if self._cfg["prompt_v4"] else
                    self._build_prompt([c for _, c in valid], sent_size,
                                       v2=bool(self._cfg["prompt_v2"]),
                                       v5=bool(self._cfg["prompt_v5"])))},
            ]}],
        }
        headers = {"Authorization": f"Bearer {key}"}
        data = self._post(base_url + "/chat/completions", headers, payload,
                          timeout=self._cfg["timeout"])
        # token 用量记录（评测要报总 token；键名以实测为准，缺省 0）
        u = data.get("usage") or {}
        self.last_usage = {"prompt": int(u.get("prompt_tokens") or 0),
                           "completion": int(u.get("completion_tokens") or 0),
                           "total": int(u.get("total_tokens") or 0)}
        text = (((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "")
        # W-CAP7：留痕模型原文与模型名（不含凭据）+ scale/sent_size（架构师对账用）
        self.last_raw = {"raw_text": text, "model": model,
                         "scale": scale, "sent_size": list(sent_size) if sent_size else None}
        if self._cfg["prompt_v4"]:
            self.last_raw["prompt"] = "v4"   # W-CAP11：sidecar 区分 v4 轮
        if self._cfg["prompt_v5"]:
            self.last_raw["prompt"] = "v5"   # W-CAP12 实验 2：selfread 轮
        miss = {"x": -1, "y": -1}
        if not valid:
            return [{"char": None, **miss} for _ in tip_chars]
        if self._cfg["prompt_v3"]:
            return self._parse_v3(text, valid, tip_chars, scale)
        try:
            arr = json.loads(text[text.index("["):text.rindex("]") + 1])
        except Exception:  # noqa: BLE001
            log.warning("VLM 返回无法解析为 JSON 数组（原文在 last_raw 留痕）")
            out = [{"char": None, **miss} for _ in tip_chars]
            for i, c in valid:
                out[i] = {"char": c, **miss, "raw_char": None, "raw_len": None}
            return out
        # ③ 按序解析：数组第 k 项对应第 k 个有效字（不按字名回查，重复字安全）
        raw_len = len(arr) if isinstance(arr, list) else None
        out: list[dict] = [{"char": None, **miss} for _ in tip_chars]
        for k, (i, c) in enumerate(valid):
            it = arr[k] if isinstance(arr, list) and k < len(arr) and isinstance(arr[k], dict) else {}
            # W-CAP7b：模型回的是放大图坐标 → ÷scale 换回原图；box 优先算几何中心兜底
            # W-CAP7 v2 键名 box（沿用兼容 v1 的 bbox）；box 也 ÷scale 随结果输出（null=没给）
            bb = it.get("box", it.get("bbox"))
            box_out = None
            if isinstance(bb, (list, tuple)) and len(bb) == 4:
                try:
                    cx = (int(bb[0]) + int(bb[2])) // 2 // scale
                    cy = (int(bb[1]) + int(bb[3])) // 2 // scale
                    box_out = tuple(int(v) // scale for v in bb)
                except (TypeError, ValueError):
                    cx = cy = None
            else:
                cx = cy = None
            try:
                px = int(it.get("x")) // scale
                py = int(it.get("y")) // scale
            except (TypeError, ValueError):
                px, py = -1, -1
            if (px, py) == (-1, -1) and cx is not None:
                px, py = cx, cy  # 漏答中心但给了 bbox → 用 bbox 中点兜底
            out[i] = {"char": c, "x": px, "y": py, "box": box_out,
                      "raw_char": it.get("char"), "raw_len": raw_len}
        return out

    def _build_prompt_v4(self, tip_chars: list[str], bg_size: tuple[int, int] | None) -> str:
        """W-CAP11 v4（架构师 12-06 稿）：定向优化，输出格式与 v2 逐字相同，只改说明文字。"""
        n = len(tip_chars)
        chars = "、".join(tip_chars)
        size_line = (f"尺寸 {bg_size[0]}×{bg_size[1]} 像素，" if bg_size else "")
        rng_v4 = (f"坐标用第二张图的像素坐标：左上角为原点，x 向右，y 向下，x 在 0～{bg_size[0]}，"
                  f"y 在 0～{bg_size[1]}。\n" if bg_size else "坐标用第二张图的像素坐标：左上角为原点。\n")
        return (
            f"第一张图是验证码题面，共 {n} 个字，按序为：{chars}。\n"
            f"第二张图是点选底图，{size_line}上面有 5～7 个颜色各异的书法字（含干扰字，"
            f"可能旋转、重叠，个别倒置）。\n"
            f"底图上的字是艺术字（楷书、魏碑、行草等），外形和题面的标准字体差别很大："
            f"判断是不是同一个字，只看字形结构，也就是部首和部件的组合方式，"
            f"不要看外观像不像、笔画粗细或倾斜。\n"
            f"请在这张底图上找到题面这 {n} 个字。每个题面字都一定在底图上，"
            f"不同的题面字对应底图上不同的字。\n"
            f"对每个题面字逐个做：\n"
            f"⓪ 先想这个字由哪些部件组成（例如「想」是 木+目+心），再去底图上找部件组合相同的字；\n"
            f"① 把底图上可能像的几个字互相比较后排除，只留一个。注意近形干扰字："
            f"部件相近、只差一个部件或一两个笔画的字（如 冬/夂、电/椅、喜/嚚），"
            f"优先选与题面字部件相同的那个；同一个底图字不要分给两个题面字；"
            f"不要先列全底图的字再对号；\n"
            f"② 框出它全部可见笔画的外接矩形 box=[x0,y0,x1,y1]（紧贴笔画，不含背景）；\n"
            f"③ 给出中心点 x,y，即 box 的几何中心 ((x0+x1)/2,(y0+y1)/2)，落在字的正中间——"
            f"不是字的左下角、不是笔画起点，也不是字下方或旁边的空白。\n"
            f"{rng_v4}每个字都必须给出 box 和中心点，不允许留空或填 -1；认不准就选最像的那个字的位置。\n"
            f"严格按题面字序输出 JSON 数组，共 {n} 项，每项："
            f"{{\"char\":\"题面字\",\"box\":[x0,y0,x1,y1],\"x\":中心x,\"y\":中心y}}\n"
            f"只输出 JSON 数组，不要其他文字。"
        )

    def _parse_v3(self, text: str, valid: list, tip_chars: list[str],
                  scale: int) -> list[dict]:
        """W-CAP10 两步法解析（架构师 12-06 约定）：
        - 输出是对象 {glyphs, answer}：取首尾 { }（兼容 ```json 围栏）；
        - x,y 由 Python 取该位 box 中心 ÷scale（不信模型算术）；无 box 用其 x,y；
          再无 → (-1,-1) 且 match=missing；
        - answer 不足 n 按序补 missing，超出忽略；同一 glyph 被两个题面位引用 → 后者 dup_glyph；
        - sidecar 留 glyphs（÷scale）与 prompt=v3（判第一步列全率用）。"""
        miss = {"x": -1, "y": -1}
        out: list[dict] = [{"char": None, **miss} for _ in tip_chars]
        try:
            obj = json.loads(text[text.index("{"):text.rindex("}") + 1])
            if not isinstance(obj, dict):
                raise ValueError("not an object")
        except Exception:  # noqa: BLE001
            log.warning("VLM 返回无法解析为 JSON 对象（v3，原文在 last_raw 留痕）")
            for i, c in valid:
                out[i] = {"char": c, **miss, "box": None, "raw_char": None,
                          "raw_len": None, "glyph_id": None, "match": "missing",
                          "all_glyphs": 0, "dup_glyph": False}
            return out
        glyphs = obj.get("glyphs") if isinstance(obj.get("glyphs"), list) else []
        answer = obj.get("answer") if isinstance(obj.get("answer"), list) else []
        raw_len = len(answer)
        scaled_glyphs = []
        for g in glyphs:
            if not isinstance(g, dict):
                continue
            gi = {"id": g.get("id"), "char": g.get("char")}
            bb = g.get("box")
            gi["box"] = (tuple(int(v) // scale for v in bb)
                         if isinstance(bb, (list, tuple)) and len(bb) == 4 else None)
            scaled_glyphs.append(gi)
        seen_ids: set = set()
        for k, (i, c) in enumerate(valid):
            it = answer[k] if k < raw_len and isinstance(answer[k], dict) else {}
            bb = it.get("box")
            box_out, px, py = None, -1, -1
            if isinstance(bb, (list, tuple)) and len(bb) == 4:
                try:
                    px = (int(bb[0]) + int(bb[2])) // 2 // scale   # 中心由 Python 算
                    py = (int(bb[1]) + int(bb[3])) // 2 // scale
                    box_out = tuple(int(v) // scale for v in bb)
                except (TypeError, ValueError):
                    box_out = None
            if (px, py) == (-1, -1):   # 无合法 box → 用它给的 x,y
                try:
                    px, py = int(it.get("x")) // scale, int(it.get("y")) // scale
                except (TypeError, ValueError):
                    px, py = -1, -1
            if (px, py) == (-1, -1):
                match = "missing"
            else:
                match = it.get("match") if it.get("match") in ("exact", "closest") else "exact"
            gid = it.get("glyph")
            dup = gid is not None and gid in seen_ids
            if gid is not None:
                seen_ids.add(gid)
            out[i] = {"char": c, "x": px, "y": py, "box": box_out,
                      "raw_char": it.get("char"), "raw_len": raw_len,
                      "glyph_id": gid, "match": match,
                      "all_glyphs": len(scaled_glyphs), "dup_glyph": dup}
        self.last_raw["glyphs"] = scaled_glyphs
        self.last_raw["prompt"] = "v3"
        return out


ENGINES: dict[str, type[BaseEngine]] = {
    "ddddocr": DdddocrEngine,
    "rapidocr": RapidocrEngine,
    "vlm-local": VlmLocalEngine,
    "vlm-external": VlmExternalEngine,
}


# ---- 评分 --------------------------------------------------------------------

def score_sample(tip_chars: list[str], reads: list[str]) -> tuple[int, bool]:
    """单字命中数 + 整题是否全对。

    口径：提示字序的每个字，须在**不同框**的读数中各命中一次（去重分配）；
    全部命中 = 整题全对。口径偏严：OCR 读错字即错，不因「读错但相似」放宽。"""
    pool = [r for r in reads if r]
    hits = 0
    used: set[int] = set()
    for ch in tip_chars:
        for i, r in enumerate(pool):
            if i in used:
                continue
            if ch in r:          # 读数含该字即算命中（整串读出的情形）
                used.add(i)
                hits += 1
                break
    return hits, hits == len(tip_chars) and len(tip_chars) > 0


def evaluate(directory: str | Path, engines: list[str]) -> dict:
    samples = load_samples(directory)
    if not samples:
        return {"samples": 0, "engines": {}}
    out: dict = {"samples": len(samples), "engines": {}, "preliminary": len(samples) < THRESHOLD_SAMPLE}
    for name in engines:
        eng = ENGINES[name]()
        t0 = time.time()
        per = []
        for s in samples:
            try:
                reads = eng.recognize(s["image"], s["boxes"])
            except NotImplementedError:
                raise
            except Exception as e:  # noqa: BLE001   单样本引擎失败按全空读数计
                log.warning("引擎 %s 处理 %s 失败: %s", name, s["name"], e)
                reads = [""] * len(s["boxes"])
            hits, full = score_sample(s["tip_chars"], reads)
            per.append({"name": s["name"], "hits": hits, "chars": len(s["tip_chars"]), "full": full})
        chars = sum(p["chars"] for p in per) or 1
        out["engines"][name] = {
            "char_acc": sum(p["hits"] for p in per) / chars,
            "all_correct": sum(1 for p in per if p["full"]) / len(per),
            "elapsed_sec": round(time.time() - t0, 1),
            "per_sample": per,
        }
    return out


def run_vlm_eval(dataset_dir: str | Path, eng: "VlmExternalEngine",
                 draw_marks: bool = True, tag: str | None = None,
                 tip_chars_from: dict | None = None) -> dict:
    """16 张弹窗裁片评测（架构师 crops/ 几何约定）：
    - 读 <id>.json 的 tip（题面 4 字，**重标后的标签**）+ crops/<id>-tip.png / -bg.png；
    - 每张 1 次 VLM 调用（无重试），记耗时 + token usage；
    - 坐标真值为空 → **不出分**，只产叠加画圈 marks/<id>-marks.png（uv 临时环境画，
      项目 venv 无 PIL）；越界坐标照画（判「错」是架构师目视的事，画圈不崩溃）。
    返回汇总 {samples, total_token, elapsed, per:[...]}，不写 vlm_check（目视回写归架构师）。"""
    import time as _t
    d = Path(dataset_dir)
    crops = d / "crops"
    # W-CAP4：marks 按模型分目录（marks/<model>/），不覆盖其他轮次；
    # W-CAP7：同模型改提示词用 --tag 加后缀（marks/<model>@<tag>/），不覆盖旧轮
    marks_dir = d / "marks" / ((eng._cfg["model"] or "default")
                               + (f"@{tag}" if tag else ""))
    marks_dir.mkdir(parents=True, exist_ok=True)
    out = {"samples": 0, "total_token": 0, "elapsed_sec": 0.0, "per": []}
    for jf in sorted(d.glob("*.json")):
        try:
            meta = json.loads(jf.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        tip = meta.get("tip") or meta.get("tip_split") or []
        if not tip:
            continue
        if tip_chars_from is not None:
            # W-CAP12 实验 3：用 OCR 实测字替换标签题面字（null → 记缺跳过）
            repl = tip_chars_from.get(jf.stem)
            if repl is None:
                log.info("样本 %s 题面字 OCR 无结果，记缺跳过", jf.stem)
                continue
            tip = [str(c) for c in repl]
        if meta.get("eval_include") is False:
            log.info("样本 %s eval_include=false（标签待复核），跳过", jf.stem)
            continue
        sid = jf.stem
        bg = crops / f"{sid}-bg.png"
        tp = crops / f"{sid}-tip.png"
        if not (bg.exists() and tp.exists()):
            log.warning("样本 %s 缺 crops 裁片，跳过", sid)
            continue
        mark = marks_dir / f"{sid}-marks.png"
        if mark.exists():
            continue   # 断点续跑：已完成样本不重复调用
        t0 = _t.time()
        try:
            result = eng.recognize(str(tp), str(bg), [str(c) for c in tip])
        except Exception as e:  # noqa: BLE001   单张失败不中断整轮（纪律：不原地重试，缺的样本重跑补）
            log.warning("样本 %s 引擎失败: %s", sid, type(e).__name__)
            result = [{"char": c, "x": -1, "y": -1, "error": type(e).__name__} for c in tip]
            elapsed = round(_t.time() - t0, 1)
            out["samples"] += 1
            out["per"].append({"id": sid, "elapsed_sec": elapsed, "token": 0,
                               "result": result, "error": type(e).__name__})
            continue
        elapsed = round(_t.time() - t0, 1)
        out["samples"] += 1
        out["total_token"] += eng.last_usage.get("total", 0)
        out["elapsed_sec"] += elapsed
        out["per"].append({"id": sid, "elapsed_sec": elapsed,
                           "token": eng.last_usage.get("total", 0), "result": result})
        raw = getattr(eng, "last_raw", None)
        if raw:
            out["per"][-1]["raw"] = raw   # W-CAP7：模型原文留痕（归因用）
            raw_dir = marks_dir / "raw"
            raw_dir.mkdir(parents=True, exist_ok=True)
            (raw_dir / f"{sid}.json").write_text(json.dumps(
                {"id": sid, "model": eng._cfg["model"], "raw_text": raw["raw_text"],
                 "scale": raw.get("scale"), "sent_size": raw.get("sent_size"),
                 "prompt": raw.get("prompt"), "glyphs": raw.get("glyphs"),
                 "result": result}, ensure_ascii=False, indent=1), encoding="utf-8")
        if draw_marks:
            _draw_marks(str(bg), result, str(marks_dir / f"{sid}-marks.png"))
    return out


_MARK_DRAW_INNER = r"""
import json, sys
from PIL import Image, ImageDraw
bg_path, result_json, out_path = sys.argv[1], json.loads(sys.argv[2]), sys.argv[3]
im = Image.open(bg_path).convert("RGB")
dr = ImageDraw.Draw(im)
for i, it in enumerate(result_json):
    x, y = int(it.get("x", -1)), int(it.get("y", -1))
    if x < 0 or y < 0:
        continue
    r = 22
    dr.ellipse([x - r, y - r, x + r, y + r], outline=(255, 0, 0), width=3)
    dr.text((x - r, y - r - 14), str(i + 1), fill=(255, 0, 0))
im.save(out_path)
print("ok")
"""


def _draw_marks(bg_path: str, result: list[dict], out_path: str) -> bool:
    cmd = ["uv", "run", "--no-project", "--python", "3.12", "--with", "pillow",
           "python", "-c", _MARK_DRAW_INNER, bg_path,
           json.dumps(result, ensure_ascii=False), out_path]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=120)
        if r.returncode != 0:
            log.warning("marks 绘制失败 %s: %s", out_path, (r.stderr or "")[-200:])
            return False
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("marks 绘制异常 %s: %s", out_path, e)
        return False


def cmd_captcha_shadow(args) -> int:
    """W-CAP3 影子比对离线入口（不进登录关键路径）：

    读 W-CAP2 记录器落盘的 captcha-dataset/auto/<ts>.json（人工 4 点真值 +
    同目录 base64 原图）→ 调外部 VLM → 模型报点写回 json 的 `vlm_shadow` 字段
    （{model, points, recorded_usage, ts}）。自带单张超时与失败日志（error 字段），
    单张失败不中断；已写过 vlm_shadow 的样本跳过（重跑用 --force）。"""
    from datetime import datetime
    d = Path(args.dir)
    eng = ENGINES["vlm-external"]()
    n_ok = n_err = 0
    total_token = 0
    for jf in sorted(d.glob("*.json")):
        try:
            rec = json.loads(jf.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(rec.get("clicks"), list) or not rec.get("bg_image"):
            continue
        if "vlm_shadow" in rec and not args.force:
            continue
        tip = rec.get("tip_chars") or []
        bg_path = rec["bg_image"]
        tip_path = rec.get("tip_image") or bg_path   # 无题面图时以底图占位（提示词仍用 tip_chars）
        t0 = time.time()
        try:
            points = eng.recognize(tip_path, bg_path, tip)
            token = eng.last_usage.get("total", 0)
            rec["vlm_shadow"] = {"model": eng._cfg["model"], "points": points,
                                 "usage": dict(eng.last_usage),
                                 "elapsed_sec": round(time.time() - t0, 1),
                                 "ts": datetime.now().isoformat(timespec="seconds")}
            n_ok += 1
            total_token += token
            print(f"{jf.name}: {token}tok {round(time.time() - t0, 1)}s "
                  + " ".join(f"{p['char']}({p['x']},{p['y']})" for p in points))
        except Exception as e:  # noqa: BLE001   失败日志（不含响应原文）
            rec["vlm_shadow"] = {"model": eng._cfg["model"], "error": type(e).__name__,
                                 "ts": datetime.now().isoformat(timespec="seconds")}
            n_err += 1
            print(f"{jf.name}: 失败 {type(e).__name__}")
        jf.write_text(json.dumps(rec, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"影子比对完成：成功 {n_ok} / 失败 {n_err}，token 合计 {total_token}")
    return 0


def register_shadow_subparser(sub) -> None:
    p = sub.add_parser("captcha-shadow", help="影子比对（离线）：auto/ 样本 → VLM 报点回写 json")
    p.add_argument("dir", help="auto 样本目录（W-CAP2 记录器落盘）")
    p.add_argument("--force", action="store_true", help="已写过 vlm_shadow 的样本重跑")
    p.set_defaults(fn=cmd_captcha_shadow)


def cmd_captcha_eval(args) -> int:
    engines = [e.strip() for e in (args.engines or "").split(",") if e.strip()]
    if "vlm-external" in engines:
        # crops 流程：题面/底图小图 + marks 叠圈（不出分，坐标真值未攒）
        # --key-ref 指定 keyring 键名（与 vlm-probe 一致）；缺省不传 key，引擎按模型自动选
        from bot import secrets as BS
        key = BS.get_secret(args.key_ref) if getattr(args, "key_ref", None) else None
        eng = ENGINES["vlm-external"](
            key=key, model=getattr(args, "model", None),
            prompt_v2=getattr(args, "prompt_v2", False),
            upscale_small=getattr(args, "upscale_small", False),
            timeout=180 if getattr(args, "upscale_small", False) else 90,
            prompt_v3=getattr(args, "prompt_v3", False),
            prompt_v4=getattr(args, "prompt_v4", False),
            prompt_v5=getattr(args, "prompt_v5", False),
            thinking_off=getattr(args, "thinking_off", False))
        tip_map = None
        if getattr(args, "tip_chars_from", None):
            tip_map = {str(k): v for k, v in json.loads(
                Path(args.tip_chars_from).read_text(encoding="utf-8")).items()}
        t0 = time.time()
        res = run_vlm_eval(args.dir, eng, tag=getattr(args, "tag", None),
                           tip_chars_from=tip_map)
        if not res["samples"]:
            print(f"未在 {args.dir} 找到可用样本（<id>.json 含 tip + crops/<id>-*.png）")
            return 1
        print(f"VLM 评测 {res['samples']} 张：总 token {res['total_token']}，"
              f"VLM 耗时合计 {res['elapsed_sec']}s（评测总耗时 {time.time() - t0:.0f}s）")
        for p in res["per"]:
            xy = " ".join(f"{r['char']}({r['x']},{r['y']})" for r in p["result"])
            print(f"  {p['id']}: {p['elapsed_sec']}s {p['token']}tok  {xy}")
        print("坐标真值未攒 → 不出分；marks/ 画圈图待架构师目视回写 vlm_check。")
        return 0
    res = evaluate(args.dir, engines)
    if not res.get("samples"):
        print(f"未在 {args.dir} 找到可用样本（*tpass-captcha.json + tip_split）")
        return 1
    tag = "初步" if res.get("preliminary") else ""
    print(f"样本 {res['samples']} 份{('（' + tag + '：<' + str(THRESHOLD_SAMPLE) + '，不达接入门槛）') if tag else ''}")
    for name, e in res["engines"].items():
        print(f"[{name}] 单字准确率 {e['char_acc']:.0%}  整题全对 {e['all_correct']:.0%}  耗时 {e['elapsed_sec']}s")
        for p in e["per_sample"]:
            mark = "✓" if p["full"] else "✗"
            print(f"   {mark} {p['name']}: {p['hits']}/{p['chars']}")
        # W-CAP22 ④（12-09）：按刷新策略的端到端登录成功率估算——单张成功率 p、
        # 最多 N 张图（tax.captcha_refresh_tries 默认 3，即 4 张），各图独立假设下
        # 登录成功率 = 1 − (1 − p)^N（架构师口径）。
        try:
            from .config import load_settings as _ls
            _s = _ls(None)
            n_images = 1 + int((_s.get("tax") or {}).get("captcha_refresh_tries", 3))
        except Exception:  # noqa: BLE001
            n_images = 4
        p = e["all_correct"]
        est = 1 - (1 - p) ** n_images
        print(f"   ↻ 刷新策略端到端估算：单张 p={p:.0%} × 最多 {n_images} 张 → "
              f"登录成功率 ≈ {est:.1%}（各图独立假设）")
    gate = (not res.get("preliminary")) and any(
        e["all_correct"] >= THRESHOLD_ALL_CORRECT for e in res["engines"].values())
    print(f"接入门槛（≥{THRESHOLD_SAMPLE} 样本且整题全对 ≥{THRESHOLD_ALL_CORRECT:.0%}）：{'达成候选' if gate else '未达成'}")
    return 0


def register_subparser(sub) -> None:
    p = sub.add_parser("captcha-eval", help="点选验证码离线评测（本地引擎，不碰浏览器）")
    p.add_argument("dir", help="样本目录（含 *tpass-captcha.json + png）")
    p.add_argument("--engines", default="ddddocr,rapidocr",
                   help="逗号分隔引擎名（默认 ddddocr,rapidocr；vlm-* 为占位）")
    p.add_argument("--model", default=None, help="vlm-external 引擎的模型名（缺省用 DEFAULT_MODEL）")
    p.add_argument("--key-ref", default=None, help="keyring 键名（如 zai/api_key_vlm3）；缺省由引擎按模型自动选")
    grp = p.add_mutually_exclusive_group()
    grp.add_argument("--prompt-v2", action="store_true", help="W-CAP7：提示词 v2（box 键、每字必答、无 -1）")
    grp.add_argument("--prompt-v3", action="store_true", help="W-CAP10：两步法（先列全 glyphs 再对号 answer）")
    grp.add_argument("--prompt-v4", action="store_true", help="W-CAP11：定向优化（字体差异/逐字排除/近形部首），输出同 v2")
    grp.add_argument("--prompt-v5", action="store_true", help="W-CAP12 实验2：selfread（不写题面字名，模型自读题面），输出同 v2")
    p.add_argument("--tip-chars-from", default=None,
                   help="W-CAP12 实验3：{id: [4字]|null} JSON；用其替换标签题面字再走 v2（null 的样本记缺跳过）")
    p.add_argument("--thinking-off", action="store_true",
                   help="W-CAP13-C：请求带 thinking.type=disabled（关思考对照）")
    p.add_argument("--upscale-small", action="store_true", help="W-CAP7：小图（max<450px）×2 放大；单张超时放宽 180s")
    p.add_argument("--tag", default=None, help="marks 目录后缀（marks/<model>@<tag>/），不覆盖旧轮")
    p.set_defaults(fn=cmd_captcha_eval)
