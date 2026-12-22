# -*- coding: utf-8 -*-
"""W-CAP22 步骤 5 小包：点选验证码可靠性（纯替身，零网络不碰 9222）。
解析容错 parse_chars_text / 路由表 _routes / 读题面 3 次并发投票（按位多数、
难字不确定不点、传输类失败换路由）/ 样本三档标签 auto_source_label。"""
from __future__ import annotations

import pytest

from bot import config as C
from bot import captcha_click as cc
from bot import captcha_record as cr
from bot.captcha_eval import VLMTransportError, parse_chars_text


def settings(**tax):
    return {"tax": dict({"captcha_model": "m0", "captcha_key_ref": "k0",
                         "captcha_ocr_retries": 2,
                         "captcha_ocr_retry_gap_sec": 0}, **tax)}


# ---- ③ 解析容错 ----

def test_1_parse_plain_and_fenced():
    assert parse_chars_text('["甲","乙","丙","丁"]') == ["甲", "乙", "丙", "丁"]
    fenced = '```json\n["甲", "乙", "丙", "丁"]\n```'
    assert parse_chars_text(fenced) == ["甲", "乙", "丙", "丁"]


def test_2_parse_fullwidth_and_prose():
    t = '好的：（“甲”，“乙”，“丙”，“丁”）'
    assert parse_chars_text(t) == ["甲", "乙", "丙", "丁"]


def test_3_parse_garbage_is_transport_error():
    with pytest.raises(VLMTransportError):
        parse_chars_text("")                       # 今晚：200 空内容
    with pytest.raises(VLMTransportError):
        parse_chars_text("抱歉，我无法识别。")       # 今晚：200 非数组


# ---- ① 路由表 ----

def test_4_routes_default_single():
    assert cc._routes(settings()) == [("m0", "k0")]


def test_5_routes_custom():
    s = settings(captcha_routes=[{"model": "m1", "key_ref": "k1"},
                                 {"model": "m2", "key_ref": "k2"}])
    assert cc._routes(s) == [("m1", "k1"), ("m2", "k2")]


# ---- ② 读题面投票 ----

class FakeEng:
    def __init__(self, script, usage=10):
        self.script = list(script)
        self.last_usage = {"total": usage}

    def read_chars(self, path):
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


def test_6_vote_majority_wins_despite_one_wrong_read():
    scripted = [["尊", "璃", " A".strip(), "B"], ["尊", "瑾", "A", "B"], ["尊", "璃", "A", "B"]]
    made = []

    def factory(**k):
        made.append(k["model"])
        return FakeEng([scripted.pop(0)])

    s = settings()
    chars, attempts, usage = cc.ocr_tip_chars(s, "tip.png", engine_factory=factory)
    assert chars == ["尊", "璃", "A", "B"]        # 按位多数：第 2 位 2/1 取璃
    assert attempts == 1
    assert usage["total"] == 30


def test_7_high_uncertainty_no_click_early_exit():
    # 三次全不同 → 难字：不点、不进第二轮（attempts=1、直接 None）
    scripted = [["甲", "乙", "丙", "丁"], ["甲", "乙", "丙", "戊"],
                ["己", "庚", "辛", "壬"]]
    def factory(**k):
        return FakeEng([scripted.pop(0)])       # 每票一次读（各引擎一读）

    s = settings(captcha_ocr_retries=3)
    chars, attempts, _ = cc.ocr_tip_chars(s, "tip.png",
                                          engine_factory=factory)
    assert chars is None and attempts == 1


def test_8_transport_fail_rotates_route_next_round():
    mades = []

    def factory(key=None, model=None, **k):
        mades.append(model)
        if model == "m0":
            return FakeEng([VLMTransportError("HTTP 429"), VLMTransportError("t/o"),
                            VLMTransportError("429")])
        return FakeEng([["尊", "璃", "A", "B"], ["尊", "璃", "A", "B"], ["尊", "璃", "A", "B"]])

    s = settings(captcha_routes=[{"model": "m0", "key_ref": "k0"},
                                 {"model": "m1", "key_ref": "k1"}])
    chars, attempts, _ = cc.ocr_tip_chars(s, "tip.png", engine_factory=factory)
    assert chars == ["尊", "璃", "A", "B"]
    assert attempts == 2                          # 第一轮 m0 全传输失败
    assert "m1" in mades                          # 第二轮换下一条路由


def test_9_short_reads_counted_not_transport():
    # 200 但只出 3 字（今晚 17:12 形态）：合格票不足 → 重试，不误判传输
    calls = {"n": 0}

    def factory(**k):
        calls["n"] += 1
        if calls["n"] <= 3:
            return FakeEng([["尊", "璃", "A"]])   # 3 字
        return FakeEng([["尊", "璃", "A", "B"], ["尊", "璃", "A", "B"], ["尊", "璃", "A", "B"]])

    s = settings(captcha_ocr_retries=2)
    chars, attempts, _ = cc.ocr_tip_chars(s, "tip.png", engine_factory=factory)
    assert chars == ["尊", "璃", "A", "B"] and attempts == 2


# ---- ⑥ 样本三档标签 ----

def test_10_auto_source_label_mapping():
    assert cr.auto_source_label("sms") == "auto-accepted"
    assert cr.auto_source_label("logged_in") == "auto-accepted"
    assert cr.auto_source_label("role_select") == "auto-accepted"
    assert cr.auto_source_label("unknown") == "auto-unverified"
    assert cr.auto_source_label("captcha") == "auto-rejected"
    assert cr.auto_source_label("") == "auto-rejected"
