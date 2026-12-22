# -*- coding: utf-8 -*-
"""W-CAP12 三个离线实验的 smoke（纯文本/替身断言，不联网）：
实验 1 read_chars 放大；实验 2 --prompt-v5；实验 3 --tip-chars-from。"""
import json
from pathlib import Path

import pytest

from bot import config as C
from bot.captcha_eval import ENGINES, _upscale_tip_for_ocr

PNG1x1 = None  # placeholder, real bytes below


def _png_bytes(w=300, h=43):
    """最小合法 PNG（1×1 zlib 结构太麻烦，直接用项目里现成的 1x1 构造函数不可行，
    用 zlib 手拼一个灰度 PNG）。"""
    import struct
    import zlib

    def chunk(typ, data):
        return (struct.pack(">I", len(data)) + typ + data
                + struct.pack(">I", zlib.crc32(typ + data) & 0xFFFFFFFF))
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0)
    raw = b"".join(b"\x00" + b"\x80" * w for _ in range(h))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


# ---- 实验 1：OCR 前放大 -------------------------------------------------------

def test_e1_upscale_tip_4x(tmp_path):
    p = tmp_path / "tip.png"
    p.write_bytes(_png_bytes(300, 43))
    out = _upscale_tip_for_ocr(str(p))
    from bot.captcha_eval import _png_size
    import tempfile
    t2 = tmp_path / "out.png"
    t2.write_bytes(out)
    w, h = _png_size(str(t2))
    assert (w, h) == (1200, 172), "300×43 应放大到 ×4=1200×172（高 ≥160）"


def test_e1_upscale_skipped_for_big(tmp_path):
    p = tmp_path / "tip.png"
    p.write_bytes(_png_bytes(600, 200))
    out = _upscale_tip_for_ocr(str(p))
    assert out == p.read_bytes(), "已够大的题面不放大"


def test_e1_v5_mutual_exclusive():
    with pytest.raises(ValueError, match="prompt-v5"):
        ENGINES["vlm-external"](prompt_v2=True, prompt_v5=True)
    with pytest.raises(ValueError, match="prompt-v5"):
        ENGINES["vlm-external"](prompt_v4=True, prompt_v5=True)


# ---- 实验 2：prompt v5（selfread） --------------------------------------------

ENG = ENGINES["vlm-external"](prompt_v5=True)


def test_e2_v5_no_chars_placeholder():
    t = ENG._build_prompt(["棚", "仁", "需", "水"], (550, 330), v5=True)
    assert "按序为" not in t and "{chars}" not in t
    assert "「请依次点击：」后面有 4 个字" in t
    assert "请以第一张图为准" in t
    assert "照题面抄写的字（认不准写最像的）" in t


def test_e2_v5_middle_segment_identical_to_v2():
    """「每个字都必须给出 box 和中心点」到「严格按题面字序输出 JSON 数组」之间与 v2 逐字相等。"""
    v2 = ENGINES["vlm-external"](prompt_v2=True)._build_prompt(["棚", "仁", "需", "水"], (550, 330), v2=True)
    v5 = ENG._build_prompt(["棚", "仁", "需", "水"], (550, 330), v5=True)
    a, b = "每个字都必须给出 box 和中心点", "严格按题面字序输出 JSON 数组"
    seg = lambda t: t[t.index(a):t.index(b)]  # noqa: E731
    assert seg(v2) == seg(v5)


def test_e2_v5_sidecar_prompt(tmp_path):
    tip, bg = tmp_path / "a.png", tmp_path / "b.png"
    tip.write_bytes(_png_bytes(300, 43))
    bg.write_bytes(_png_bytes(60, 40))
    eng = ENGINES["vlm-external"](prompt_v5=True, key="k", post_fn=lambda *a, **k: {
        "usage": {"total_tokens": 1},
        "choices": [{"message": {"content": '[{"char":"棚","box":[1,1,2,2],"x":1,"y":1}]'}}]})
    pts = eng.recognize(str(tip), str(bg), ["棚"])
    assert eng.last_raw.get("prompt") == "v5"
    assert pts[0]["x"] == 1


# ---- 实验 3：--tip-chars-from -------------------------------------------------

def test_e3_tip_chars_from_replaces_labels(tmp_path, monkeypatch):
    from bot import captcha_eval as CE
    d = tmp_path / "ds"
    (d / "crops").mkdir(parents=True)
    tip_png = d / "crops" / "s1-tip.png"
    tip_png.write_bytes(_png_bytes(300, 43))
    (d / "crops" / "s1-bg.png").write_bytes(_png_bytes(60, 40))
    (d / "s1.json").write_text(json.dumps(
        {"id": "s1", "tip": ["棚", "仁", "需", "水"], "eval_include": True}), encoding="utf-8")
    calls = {}

    class FakeEng:
        _cfg = {"model": "m"}
        last_usage = {"total": 0}

        def recognize(self, tip, bg, chars):
            calls["chars"] = chars
            return [{"char": c, "x": 1, "y": 1} for c in chars]

    out = CE.run_vlm_eval(str(d), FakeEng(), draw_marks=False,
                          tip_chars_from={"s1": ["橱", "仁", "需", "水"]})
    assert calls["chars"] == ["橱", "仁", "需", "水"], "题面字应被 OCR 结果替换"
    assert out["samples"] == 1


def test_e3_tip_chars_from_null_skips(tmp_path):
    from bot import captcha_eval as CE
    d = tmp_path / "ds"
    (d / "crops").mkdir(parents=True)
    (d / "crops" / "s1-tip.png").write_bytes(_png_bytes(300, 43))
    (d / "crops" / "s1-bg.png").write_bytes(_png_bytes(60, 40))
    (d / "s1.json").write_text(json.dumps(
        {"id": "s1", "tip": ["棚", "仁", "需", "水"], "eval_include": True}), encoding="utf-8")

    class FakeEng:
        _cfg = {"model": "m"}

        def recognize(self, *a):
            raise AssertionError("null 样本应记缺跳过")

    out = CE.run_vlm_eval(str(d), FakeEng(), draw_marks=False, tip_chars_from={"s1": None})
    assert out["samples"] == 0


# ---- W-CAP13-C：thinking off ---------------------------------------------------

def _capture_post(payloads):
    def post(url, headers, payload, timeout):
        payloads.append(payload)
        return {"usage": {"total_tokens": 1},
                "choices": [{"message": {"content": '[{"char":"棚","box":[1,1,2,2],"x":1,"y":1}]'}}]}
    return post


def test_c_thinking_off_in_payload(tmp_path):
    tip, bg = tmp_path / "a.png", tmp_path / "b.png"
    tip.write_bytes(_png_bytes(300, 43))
    bg.write_bytes(_png_bytes(60, 40))
    pl = []
    eng = ENGINES["vlm-external"](key="k", thinking_off=True,
                                  post_fn=_capture_post(pl))
    eng.recognize(str(tip), str(bg), ["棚"])
    assert pl[0].get("thinking") == {"type": "disabled"}


def test_c_thinking_default_absent(tmp_path):
    tip, bg = tmp_path / "a.png", tmp_path / "b.png"
    tip.write_bytes(_png_bytes(300, 43))
    bg.write_bytes(_png_bytes(60, 40))
    pl = []
    eng = ENGINES["vlm-external"](key="k", post_fn=_capture_post(pl))
    eng.recognize(str(tip), str(bg), ["棚"])
    assert "thinking" not in pl[0], "默认请求一字不动（不加 thinking 字段）"


def test_c_config_thinking_gate():
    ENTITY2 = {"entity_id": "x1", "name": "示例物流有限公司", "aliases": ["示例物流"],
               "tax_id": "91440400MADEMO0001", "username": "u", "password_key": "k",
               "is_default": True, "items": [], "freight_items": []}
    s = C._deep_merge(C.DEFAULTS, {"entities": [ENTITY2], "tax": {"captcha_thinking": "off"}})
    C.validate_settings(s)
    s2 = C._deep_merge(C.DEFAULTS, {"entities": [ENTITY2], "tax": {"captcha_thinking": "auto"}})
    with pytest.raises(C.ConfigError, match="captcha_thinking"):
        C.validate_settings(s2)


def test_c_click_engine_passes_thinking(monkeypatch, tmp_path):
    """captcha_click 构造引擎按 tax.captcha_thinking 传 thinking_off。"""
    import base64 as B64
    from bot import captcha_click as cc2
    seen = {}
    png_magic = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8
    info = {"rectLeft": 100.0, "rectTop": 200.0, "rectW": 150.0, "rectH": 90.0,
            "naturalWidth": 550, "naturalHeight": 330,
            "bgSrc": "data:image/png;base64," + B64.b64encode(png_magic).decode(),
            "tipSrc": "data:image/png;base64," + B64.b64encode(png_magic).decode()}

    def fake_factory(key=None, model=None, prompt_v2=False, upscale_small=False,
                     timeout=90, thinking_off=False, **k):
        seen.update(model=model, thinking_off=thinking_off)
        eng = _Engine()
        eng.chars_result = list(CHARS4)
        return eng

    s = C._deep_merge(C.DEFAULTS, {"tax": {"captcha_thinking": "off"}})
    from tests.test_wcap12_captcha_click import CHARS4, _Engine
    monkeypatch.setattr(cc2, "read_popup", lambda page, sel=None: info)
    tmp_path.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(cc2, "_art_dir", lambda st, a: tmp_path)
    monkeypatch.setattr(cc2, "convert_to_png", lambda src, dst: True)

    class _Page:
        def evaluate(self, js, arg=None):
            return None
    cc2.recognize_points(s, _Page(), None, None, 1, fake_factory)
    assert seen["thinking_off"] is True and seen["model"] == "glm-5.3-flash"
