"""W-CAP1：captcha-eval 离线评测入口。

口径测试：真值=tip_split（无人工框标注，如实注明偏严）；整题全对=提示字序每字
在不同框读数中去重命中。引擎替身注入，不跑 uv、不碰浏览器。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from bot.bitable_sync import record_to_fields
from bot.captcha_eval import (BaseEngine, ENGINES, evaluate, load_samples,
                              score_sample)


def _png(w=300, h=180) -> bytes:
    """最小 PNG 头（含 chunk 长度字段）：IHDR 在字节 [12:16]，宽高在 [16:24]。"""
    return (b"\x89PNG\r\n\x1a\n" + (13).to_bytes(4, "big") + b"IHDR"
            + w.to_bytes(4, "big") + h.to_bytes(4, "big") + b"\x08\x02\x00\x00\x00")


def _sample(tmp_path, name, tip, ocr_reads):
    boxes = [{"box": [i * 10, 0, i * 10 + 8, 8], "center": [i * 10, 4], "ocr": r}
             for i, r in enumerate(ocr_reads)]
    (tmp_path / name).write_text(json.dumps({"tip_split": tip, "bg": boxes}, ensure_ascii=False),
                                 encoding="utf-8")
    (tmp_path / "0-tpass-captcha.png").write_bytes(b"\x89PNG fake")
    return name


class _FakeEngine(BaseEngine):
    """读数 = 每框预填的 ocr 字段（真值直读），无 ocr 为空。"""

    name = "fake"

    def __init__(self, mapping=None):
        self.m = mapping or {}

    def recognize(self, image_path, boxes):
        return [self.m.get(i, b.get("ocr") or "") for i, b in enumerate(boxes)]


# ---- 口径 -------------------------------------------------------------------

def test_score_perfect():
    hits, full = score_sample(["妞", "秘", "贵"], ["秘", "妞", "贵"])
    assert hits == 3 and full is True


def test_score_partial_and_wrong():
    hits, full = score_sample(["妞", "秘", "贵"], ["秘", "秘", ""])
    assert hits == 1 and full is False
    hits2, full2 = score_sample(["妞"], ["副"])   # 读错字
    assert hits2 == 0 and full2 is False


def test_score_duplicate_chars_distinct_boxes():
    """提示字有重复（两「秘」）须命中两个不同框，一个框读一次只算一个。"""
    hits, full = score_sample(["秘", "秘"], ["秘", "秘"])
    assert hits == 2 and full is True
    hits2, full2 = score_sample(["秘", "秘"], ["秘", ""])
    assert hits2 == 1 and full2 is False


def test_score_empty_tip_never_full():
    assert score_sample([], ["妞"])[1] is False


# ---- 数据集装载 ---------------------------------------------------------------

def test_load_samples_skips_no_truth(tmp_path):
    good = _sample(tmp_path, "0-result.json", ["妞", "秘"], ["妞", "秘"])
    (tmp_path / "0-tpass-captcha.png").write_bytes(b"\x89PNG fake")   # 背景图必须存在
    (tmp_path / "1-tpass-captcha.json").write_text(
        json.dumps({"bg": []}, ensure_ascii=False), encoding="utf-8")
    (tmp_path / "2-tpass-captcha.json").write_text("not json", encoding="utf-8")
    samples = load_samples(tmp_path)
    assert [s["name"] for s in samples] == [good]
    assert samples[0]["tip_chars"] == ["妞", "秘"]
    assert Path(samples[0]["image"]).exists()


# ---- 评测汇总 ------------------------------------------------------------------

def test_evaluate_uses_registered_engine(tmp_path, monkeypatch):
    _sample(tmp_path, "0-tpass-captcha.json", ["妞", "秘"], ["妞", "秘"])
    _sample(tmp_path, "1-tpass-captcha.json", ["贵"], ["贵"])
    monkeypatch.setitem(ENGINES, "fake", _FakeEngine)
    res = evaluate(tmp_path, ["fake"])
    assert res["samples"] == 2 and res["preliminary"] is True   # 2 < 20 → 初步
    e = res["engines"]["fake"]
    assert e["char_acc"] == 1.0 and e["all_correct"] == 1.0


def test_placeholder_engines_registered(monkeypatch):
    """vlm-local 占位 NotImplementedError；vlm-external 未配 Key → RuntimeError（构造期不碰 keyring）。"""
    assert "vlm-local" in ENGINES
    with pytest.raises(NotImplementedError):
        ENGINES["vlm-local"]().recognize("x.png", [])
    # 未配 Key 的分支（显式打桩为无 Key，真实 keyring 里 zai/api_key 已存在）
    import bot.secrets as BS
    monkeypatch.setattr(BS, "get_secret", lambda k: None)
    with pytest.raises(RuntimeError, match="zai/api_key"):
        ENGINES["vlm-external"]().recognize("t.png", "b.png", ["蠍", "禄", "叶", "冬"])


def test_vlm_external_payload_shape_and_no_key_leak(tmp_path):
    from bot.captcha_eval import VlmExternalEngine
    tip, bg = tmp_path / "tip.png", tmp_path / "bg.png"
    tip.write_bytes(b"\x89PNG tip")
    bg.write_bytes(b"\x89PNG bg")
    captured = {}

    def fake_post(url, headers, payload, timeout):
        captured["url"] = url
        captured["auth"] = headers.get("Authorization", "")
        captured["payload"] = payload
        return {"choices": [{"message": {"content":
            '[{"char":"蠍","x":47,"y":281},{"char":"禄","x":409,"y":171},'
            '{"char":"?","x":-1,"y":-1},{"char":"冬","x":135,"y":55}]'}}]}

    eng = VlmExternalEngine(base_url="https://api.z.ai/api/paas/v4",
                            key="sk-TEST", post_fn=fake_post)
    out = eng.recognize(str(tip), str(bg), ["蠍", "禄", "叶", "冬"])
    assert captured["url"].endswith("/chat/completions")
    assert captured["auth"] == "Bearer sk-TEST"
    content = captured["payload"]["messages"][0]["content"]
    assert len(content) == 3 and content[0]["image_url"]["url"].startswith("data:image/png;base64,")
    assert "题面（4 个字，按序）：蠍 禄 叶 冬" in content[2]["text"]
    assert [o["char"] for o in out] == ["蠍", "禄", "叶", "冬"]
    # W-CAP3 ③：按序解析——返回数组顺序与题面字序一一对应；W-CAP7：raw_char/raw_len 留痕
    assert out[0] == {"char": "蠍", "x": 47, "y": 281, "box": None, "raw_char": "蠍", "raw_len": 4}
    assert out[2]["char"] == "叶" and out[2]["x"] == -1   # 第 3 项按序取
    assert "sk-TEST" not in repr(out)


def test_vlm_external_null_chars_skipped_and_order_parsed(tmp_path):
    """W-CAP3 ①②：null 不喂模型；按序解析（题面重复字安全）；null 位回填占位。"""
    from bot.captcha_eval import VlmExternalEngine
    tip, bg = tmp_path / "tip.png", tmp_path / "bg.png"
    tip.write_bytes(_png(300, 180))
    bg.write_bytes(_png(500, 180))
    captured = {}

    def fake_post(url, headers, payload, timeout):
        captured["payload"] = payload
        # 模型按序回 3 项（有效字 3 个）
        return {"usage": {"total_tokens": 100},
                "choices": [{"message": {"content":
                    '[{"char":"石","x":233,"y":48},{"char":"路","x":221,"y":164},{"char":"霜","x":102,"y":43}]'}}]}

    eng = VlmExternalEngine(key="sk-TEST", post_fn=fake_post)
    out = eng.recognize(str(tip), str(bg), ["石", "路", "霜", None])
    text = captured["payload"]["messages"][0]["content"][2]["text"]
    assert "None" not in text and "3 个字" in text and "500×180" in text
    assert [o["char"] for o in out] == ["石", "路", "霜", None]
    assert out[2] == {"char": "霜", "x": 102, "y": 43, "box": None, "raw_char": "霜", "raw_len": 3}
    assert out[3] == {"char": None, "x": -1, "y": -1}   # None 占位位不带 raw 字段


def test_vlm_external_duplicate_chars_by_order(tmp_path):
    """重复字按序解析：题面 [荷,荷]，模型回两项不同坐标 → 逐位对应不串位。"""
    from bot.captcha_eval import VlmExternalEngine
    tip, bg = tmp_path / "tip.png", tmp_path / "bg.png"
    tip.write_bytes(_png(300, 180))
    bg.write_bytes(_png(300, 180))

    def fake_post(url, headers, payload, timeout):
        return {"choices": [{"message": {"content":
            '[{"char":"荷","x":10,"y":20},{"char":"荷","x":300,"y":150}]'}}]}

    eng = VlmExternalEngine(key="k", post_fn=fake_post)
    out = eng.recognize(str(tip), str(bg), ["荷", "荷"])
    assert out[0] == {"char": "荷", "x": 10, "y": 20, "box": None, "raw_char": "荷", "raw_len": 2}
    assert out[1] == {"char": "荷", "x": 300, "y": 150, "box": None, "raw_char": "荷", "raw_len": 2}  # 旧按字名回查会两处同值


def test_cli_entry_registered():
    """runner.py 有 captcha-eval 子命令（对账锚点：argparse 名字含 captcha-eval）。"""
    import argparse
    import runner as R
    import bot.captcha_eval as CE
    sub = argparse.ArgumentParser().add_subparsers(dest="cmd")
    CE.register_subparser(sub)
    assert "captcha-eval" in (sub.choices or {})


# ---- crops 评测流程（16 张路径，替身 post_fn，marks 绘制打桩） -----------------

def test_run_vlm_eval_skips_existing_marks(tmp_path, monkeypatch):
    """断点续跑：marks 已存在的样本不重复调用。"""
    import bot.captcha_eval as CE
    d = tmp_path / "captcha-dataset"
    (d / "crops").mkdir(parents=True)
    (d / "marks").mkdir(parents=True)
    ihdr = _png(300, 180)
    sid = "s1"
    (d / f"{sid}.json").write_text(json.dumps({"tip": ["良"]}, ensure_ascii=False), encoding="utf-8")
    (d / "crops" / f"{sid}-bg.png").write_bytes(ihdr)
    (d / "crops" / f"{sid}-tip.png").write_bytes(ihdr)
    calls = []

    def fake_post(url, headers, payload, timeout):
        calls.append(1)
        return {"usage": {"total_tokens": 5},
                "choices": [{"message": {"content": '[{"char":"良","x":1,"y":2}]'}}]}

    eng = CE.VlmExternalEngine(key="k", post_fn=fake_post)   # 默认模型 → marks/glm-4.6v-flash/
    monkeypatch.setattr(CE, "_draw_marks", lambda bg, result, out: True)
    CE.run_vlm_eval(d, eng, draw_marks=True)
    assert len(calls) == 1
    (d / "marks" / "glm-4.6v-flash" / f"{sid}-marks.png").write_bytes(b"done")   # 模拟已完成
    CE.run_vlm_eval(d, eng, draw_marks=True)
    assert len(calls) == 1, "marks 已存在 → 不重复调用"


# ---- W-CAP3 影子比对离线入口 ---------------------------------------------------

def test_captcha_shadow_writes_back_and_skips_done(tmp_path, monkeypatch):
    import bot.captcha_eval as CE
    d = tmp_path / "auto"
    d.mkdir()
    ihdr = _png(550, 330)
    bg = d / "t-bg.png"
    bg.write_bytes(ihdr)
    jf = d / "t.json"
    jf.write_text(json.dumps({
        "clicks": [{"x": 200, "y": 66}] * 4,
        "bg_image": str(bg), "tip_image": None,
        "tip_chars": ["石", "路", "霜", None]}, ensure_ascii=False), encoding="utf-8")

    def fake_post(url, headers, payload, timeout):
        return {"usage": {"total_tokens": 77},
                "choices": [{"message": {"content": '[{"char":"石","x":233,"y":48},{"char":"路","x":221,"y":164},{"char":"霜","x":102,"y":43}]'}}]}

    eng = CE.VlmExternalEngine(key="k", post_fn=fake_post)
    monkeypatch.setitem(CE.ENGINES, "vlm-external", lambda: eng)
    from types import SimpleNamespace
    rc = CE.cmd_captcha_shadow(SimpleNamespace(dir=str(d), force=False))
    assert rc == 0
    rec = json.loads(jf.read_text(encoding="utf-8"))
    sh = rec["vlm_shadow"]
    assert sh["points"][3]["char"] is None          # null 位不喂模型、回填占位
    assert len(sh["points"]) == 4
    assert sh["usage"]["total"] == 77
    # 已写 → 不带 --force 重跑不调模型
    calls = {"n": 0}
    def counting_post(url, headers, payload, timeout):
        calls["n"] += 1
        return fake_post(url, headers, payload, timeout)
    eng2 = CE.VlmExternalEngine(key="k", post_fn=counting_post)
    monkeypatch.setitem(CE.ENGINES, "vlm-external", lambda: eng2)
    CE.cmd_captcha_shadow(SimpleNamespace(dir=str(d), force=False))
    assert calls["n"] == 0


def test_shadow_subparser_registered():
    import argparse
    import bot.captcha_eval as CE
    sub = argparse.ArgumentParser().add_subparsers(dest="cmd")
    CE.register_shadow_subparser(sub)
    assert "captcha-shadow" in (sub.choices or {})

def test_run_vlm_eval_reads_crops_and_counts_tokens(tmp_path, monkeypatch):
    import bot.captcha_eval as CE
    d = tmp_path / "captcha-dataset"
    (d / "crops").mkdir(parents=True)
    sid, tip = "20261204-095532", ["良", "槐", "森", "湖"]
    (d / f"{sid}.json").write_text(json.dumps({"tip": tip}, ensure_ascii=False), encoding="utf-8")
    (d / "crops" / f"{sid}-bg.png").write_bytes(b"\x89PNG bg")
    (d / "crops" / f"{sid}-tip.png").write_bytes(b"\x89PNG tip")
    usage = {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110}

    def fake_post(url, headers, payload, timeout):
        return {"usage": usage,
                "choices": [{"message": {"content": "[{\"char\":\"良\",\"x\":10,\"y\":20},{\"char\":\"槐\",\"x\":30,\"y\":40},{\"char\":\"森\",\"x\":-1,\"y\":-1},{\"char\":\"湖\",\"x\":70,\"y\":80}]"}}]}

    eng = CE.VlmExternalEngine(base_url="https://api.z.ai/api/paas/v4",
                               key="sk-TEST", post_fn=fake_post, model="glm-5.4")
    monkeypatch.setattr(CE, "_draw_marks", lambda bg, result, out: True)
    res = CE.run_vlm_eval(d, eng, draw_marks=True)
    assert res["samples"] == 1
    assert res["total_token"] == 110
    p = res["per"][0]
    assert p["result"][0] == {"char": "良", "x": 10, "y": 20, "box": None, "raw_char": "良", "raw_len": 4}
    assert p["result"][2] == {"char": "森", "x": -1, "y": -1, "box": None, "raw_char": "森", "raw_len": 4}
    assert p["elapsed_sec"] >= 0
    # W-CAP7：模型原文 sidecar 落 marks/<model>/raw/
    raw_f = d / "marks" / "glm-5.4" / "raw" / f"{sid}.json"
    assert raw_f.exists()
    rawrec = json.loads(raw_f.read_text(encoding="utf-8"))
    assert rawrec["model"] == "glm-5.4" and "\"char\":\"良\"" in rawrec["raw_text"]
    assert p["raw"]["raw_text"] == rawrec["raw_text"]


def test_run_vlm_eval_skips_missing_tip(tmp_path):
    import bot.captcha_eval as CE
    d = tmp_path / "captcha-dataset"
    (d / "crops").mkdir(parents=True)
    (d / "no-tip.json").write_text(json.dumps({"bg": []}), encoding="utf-8")
    eng = CE.VlmExternalEngine(key="k", post_fn=lambda *a, **k: {"usage": {}, "choices": []})
    res = CE.run_vlm_eval(d, eng)
    assert res["samples"] == 0


def test_default_base_url_is_zai():
    from bot.captcha_eval import VlmExternalEngine
    assert VlmExternalEngine.DEFAULT_BASE_URL == "https://api.z.ai/api/paas/v4"


def test_default_model_is_flash_and_marks_per_model(tmp_path, monkeypatch):
    """W-CAP4：默认模型 glm-4.6v-flash；marks 按模型分目录。"""
    import bot.captcha_eval as CE
    assert CE.VlmExternalEngine.DEFAULT_MODEL == "glm-4.6v-flash"
    d = tmp_path / "captcha-dataset"
    (d / "crops").mkdir(parents=True)
    sid = "s1"
    (d / f"{sid}.json").write_text(json.dumps({"tip": ["良"]}, ensure_ascii=False), encoding="utf-8")
    (d / "crops" / f"{sid}-bg.png").write_bytes(_png(300, 180))
    (d / "crops" / f"{sid}-tip.png").write_bytes(_png(300, 180))

    def fake_post(url, headers, payload, timeout):
        assert payload["model"] == "glm-4.6v-flash"
        return {"usage": {"total_tokens": 3},
                "choices": [{"message": {"content": '[{"char":"良","x":1,"y":2}]'}}]}

    eng = CE.VlmExternalEngine(key="k", post_fn=fake_post)   # 不传 model → 默认 flash
    drawn = []
    monkeypatch.setattr(CE, "_draw_marks",
                        lambda bg, result, out: drawn.append(out) or True)
    CE.run_vlm_eval(d, eng, draw_marks=True)
    assert drawn == [str(d / "marks" / "glm-4.6v-flash" / f"{sid}-marks.png")], \
        "marks 必须按模型分目录"
