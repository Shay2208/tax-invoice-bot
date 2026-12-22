# -*- coding: utf-8 -*-
"""W-CAP20 步骤 4：items scan 纯替身用例（不碰 9222；真机扫描由 Chief 跑）。

覆盖：多页读取 / 同名多行合并 / 非目标主体拒 / 重登中拒跑 / 在途单拒跑 /
收尾身份漂移丢弃 / --write 保留人工 aliases+freight / parse_rate。
"""
from __future__ import annotations

import pytest
import yaml

from bot import items_scan as IS
from bot import tax_blue as TB
from bot import config as C

ENTITY = {"entity_id": "demo_logistics", "name": "示例物流有限公司",
          "tax_id": "91440400MADEMO0001", "username": "u", "password_key": "k",
          "is_default": True}
BODY_TARGET = "全国统一规范电子税务局 示例物流有限公司 91440400MADEMO0001 我要办税"
BODY_OTHER = "全国统一规范电子税务局 珠海乙贸易有限公司 我要办税"

# 留痕列序（columns）：idx0 name1 rate2 spec3 price4 tax_flag5 code6 short_name7 unit8
R1 = ["1", "国际货物运输服务", "免税", "", "", "是", "3010102020200000000", "交通运输服务", "行"]
R2 = ["2", "国际货物运输服务", "9%", "", "", "是", "3010102020100000000", "运输服务", "行"]
R3 = ["3", "代理报关服务", "6%", "", "", "是", "3040802020000000000", "现代服务", "行"]
R4 = ["4", "积木熊", "13%", "", "", "否", "1060408990000000000", "玩具", "行"]
R5 = ["5", "运输服务", "9%", "", "", "是", "3010102020110000000", "运输服务", "行"]


class _Clicky:
    first = property(lambda self: self)
    last = first
    def __init__(self, page, kind=""):
        self._page, self._kind = page, kind
    def click(self, timeout=None, **k):
        self._page.on_click(self._kind)
    def fill(self, v):
        pass
    def wait_for(self, **k):
        pass
    def get_attribute(self, name):
        return None


class _Td:
    def __init__(self, text):
        self._t = text
    def inner_text(self):
        return self._t


class _Row:
    def __init__(self, cells):
        self._cells = cells
    def locator(self, sel):
        return _TdList(self._cells)


class _TdList:
    def __init__(self, cells):
        self._cells = cells
        self.count = lambda: len(self._cells)
    def nth(self, i):
        return _Td(self._cells[i])


class _Rows:
    first = property(lambda self: self)
    last = first
    def __init__(self, page):
        self._page = page
    def count(self):
        return len(self._page.current_rows())
    def nth(self, i):
        return _Row(self._page.current_rows()[i])


class _NextBtn:
    first = property(lambda self: self)
    def __init__(self, page):
        self._page = page
    def get_attribute(self, name):
        if name == "class":
            return "t-pagination__item t-pagination--disabled" if not self._page.has_next() else ""
        return None   # disabled 等属性：无 → None
    def click(self, timeout=None, **k):
        self._page.page_index += 1


class _Loc:
    """分派器：按选择器片段返回对应替身。"""
    first = property(lambda self: self)
    last = first
    def __init__(self, page, sel):
        self._page, self._sel = page, sel
    def __getattr__(self, name):
        # click/fill/wait_for/get_attribute 落到 _Clicky 行为
        return getattr(_Clicky(self._page, self._sel), name)


class FakeScanPage:
    """替身扫描页：query 点击复位到第 1 页；next 有界翻页；body 可中途换（漂移用例）。"""

    def __init__(self, pages, body=BODY_TARGET):
        self.pages = pages                 # [[row1, row2...], [...]]
        self.page_index = 0
        self.body_text = body
        self.actions = []
    def current_rows(self):
        return self.pages[min(self.page_index, len(self.pages) - 1)]
    def has_next(self):
        return self.page_index < len(self.pages) - 1
    def on_click(self, sel):
        if "query_button" in sel or "查询" in sel:
            self.page_index = 0
        self.actions.append(("click", sel[:40]))
    def evaluate(self, js, *a, **k):
        return self.body_text
    def wait_for_url(self, *a, **k):
        pass
    def wait_for_load_state(self, *a, **k):
        pass
    def wait_for_timeout(self, ms):
        pass
    def screenshot(self, name=None, **k):
        return f"<shot:{name}>"
    def title(self):
        return "蓝字发票开具"
    def locator(self, sel):
        if ".t-pagination" in sel and "next" in sel:
            return _NextBtn(self)
        if "t-button--variant-outline" in sel or "invoice-main-table" in sel:
            return _Clicky(self, sel)
        if "tbody tr" in sel:
            return _Rows(self)
        return _Clicky(self, sel)


class FakeSess:
    def __init__(self, page, settings, entity):
        self.settings = settings
        self.entity = entity
        self.page = page
        self.bg = FakeScanPage(page.pages, page.body_text)
        self.delay = lambda *a, **k: None
        self.screenshot = lambda name=None, **k: f"<shot:{name}>"
        self.restored = False
    def _new_background_page(self):
        return self.bg
    def goto_home(self):
        return "loginb"


@pytest.fixture(autouse=True)
def _stub_open_makeout(monkeypatch):
    """open_makeout_page 的替身世界直过（它自身的核对由 test_entity_check 钉住）。"""
    monkeypatch.setattr(TB, "open_makeout_page", lambda *a, **k: None)


def _settings(tmp_path):
    s = C._deep_merge(C.DEFAULTS, {"entities": [ENTITY], "feishu": {}, "bitable": {"enabled": False}})
    s["paths"]["data_dir"] = str(tmp_path / "data")
    return s


# ---------- 前置拒跑 ----------
def test_relogin_in_progress(tmp_path):
    s = _settings(tmp_path)
    pid_file = C.data_dir(s) / "run" / "auto-relogin-demo_logistics.pid"
    pid_file.parent.mkdir(parents=True, exist_ok=True)
    pid_file.write_text(str(__import__("os").getpid()), encoding="utf-8")   # 自己 pid 一定活
    assert IS.relogin_in_progress(s, "demo_logistics") is True
    pid_file.write_text("999999999", encoding="utf-8")                      # 几乎不存在的 pid
    assert IS.relogin_in_progress(s, "demo_logistics") is False
    pid_file.unlink()
    assert IS.relogin_in_progress(s, "demo_logistics") is False


def test_has_inflight(tmp_path):
    class L:
        def __init__(self, statuses):
            self.statuses = statuses
        def list(self):
            return [{"status": x} for x in self.statuses]
    assert IS.has_inflight(L(["issued", "confirmed"])) is True
    assert IS.has_inflight(L(["issued", "cancelled"])) is False
    class Broken:
        def list(self):
            raise RuntimeError("x")
    with pytest.raises(IS.ItemsScanError):
        IS.has_inflight(Broken())


# ---------- parse_rate ----------
def test_parse_rate():
    assert IS.parse_rate("免税") == 0.0
    assert IS.parse_rate("6%") == 0.06
    assert IS.parse_rate("13%") == 0.13
    assert IS.parse_rate("") is None
    assert IS.parse_rate("免") is None


# ---------- 扫描 ----------
def _run_scan(tmp_path, page, entity=ENTITY):
    s = _settings(tmp_path)
    sess = FakeSess(page, s, entity)
    rows = IS.scan(sess, s, entity)
    assert sess.page is page, "finally 必须还原工作页"
    return s, sess, rows


def test_scan_multi_page(tmp_path, monkeypatch):
    page = FakeScanPage([[R1, R2, R3], [R4, R5]])
    s, sess, rows = _run_scan(tmp_path, page)
    assert len(rows) == 5
    assert rows[0] == {"name": "国际货物运输服务", "raw_rate": "免税", "tax_rate": 0.0,
                       "tax_code": "3010102020200000000", "tax_category": "交通运输服务"}
    assert rows[4]["tax_code"] == "3010102020110000000"
    assert any("invoice-main-table" in a[1]
               for a in sess.bg.actions), "点第 1 行行尾 ⋯"


def test_scan_wrong_entity_refuses(tmp_path):
    page = FakeScanPage([[R1]], body=BODY_OTHER)
    s = _settings(tmp_path)
    sess = FakeSess(page, s, ENTITY)
    with pytest.raises(IS.ItemsScanError, match="当前身份不是"):
        IS.scan(sess, s, ENTITY)


def test_scan_identity_drift_discards(tmp_path):
    page = FakeScanPage([[R1]])
    orig = IS._scan_drawer
    def drift(sess, pg, blue):
        rows = orig(sess, pg, blue)
        pg.body_text = BODY_OTHER   # 扫到一半被切走
        return rows
    import bot.items_scan as Mod
    s = _settings(tmp_path)
    sess = FakeSess(page, s, ENTITY)
    monkey = pytest.MonkeyPatch()
    monkey.setattr(Mod, "_scan_drawer", drift)
    try:
        with pytest.raises(IS.ItemsScanError, match="身份漂移"):
            IS.scan(sess, s, ENTITY)
    finally:
        monkey.undo()


# ---------- 合并 / 对比 ----------
AT = "2026-12-07T18:00:00+08:00"

def test_merge_same_name_multi_row(tmp_path):
    """架构师 17:36 必改：同名两行编码不同且现有条目编码对不上 → 同名待定
    （tax_code/tax_category 留空、verified:false、税率组内不一致不写）。"""
    s = _settings(tmp_path)
    entries = IS._existing_entries(s, ENTITY)   # 内联种子（settings.yaml 真实内联字段）
    scanned = [IS._row_item(R1, C.load_selectors(s, "blue_issue")["lines"]["item_drawer"]["columns"]),
               IS._row_item(R2, C.load_selectors(s, "blue_issue")["lines"]["item_drawer"]["columns"]),
               IS._row_item(R3, C.load_selectors(s, "blue_issue")["lines"]["item_drawer"]["columns"])]
    merged, summary = IS.build_merged(entries, scanned, AT)
    dup = [e for e in merged if e["name"] == "国际货物运输服务"]
    assert len(dup) == 1, "同名只写一条"
    e = dup[0]
    assert e["tax_code"] == "" and e["tax_category"] == "", "编码不猜，留空"
    assert e["verified"] is False, "待定不标 verified（防消歧定死票面前缀）"
    assert e["tax_rate"] is None, "组内税率不一致（免税/9%）不写税率"
    assert {d["tax_code"] for d in e["duplicates"]} == {"3010102020200000000", "3010102020100000000"}
    assert e["scanned_at"] == AT
    byname = {x["name"]: x for x in merged}
    assert byname["代理报关服务"]["tax_rate"] == 0.06 and byname["代理报关服务"]["verified"] is True


def test_merge_same_name_same_rate_records_rate(tmp_path):
    """同名两行编码不同但税率相同 → 税率照写，编码仍待定。"""
    entries = [{"name": "国际货物运输服务", "tax_rate": None, "tax_code": "", "aliases": [], "freight": True}]
    scanned = [{"name": "国际货物运输服务", "raw_rate": "免税", "tax_rate": 0.0,
                "tax_code": "3010102020200000000", "tax_category": "交通运输服务"},
               {"name": "国际货物运输服务", "raw_rate": "免税", "tax_rate": 0.0,
                "tax_code": "3010102020100000000", "tax_category": "运输服务"}]
    merged, _ = IS.build_merged(entries, scanned, AT)
    e = merged[0]
    assert e["tax_rate"] == 0.0 and e["tax_code"] == "" and e["verified"] is False
    assert e["freight"] is True, "人工 freight 保留"


def test_merge_prefers_rate_matching_existing(tmp_path):
    """现有条目编码与组内某行相等 → 命中该行：更新税率、verified:true。"""
    entries = [{"name": "国际货物运输服务", "tax_rate": 0.0, "tax_code": "3010102020200000000",
                "aliases": [], "freight": True}]
    scanned = [{"name": "国际货物运输服务", "raw_rate": "免税", "tax_rate": 0.0,
                "tax_code": "3010102020200000000", "tax_category": "交通运输服务"},
               {"name": "国际货物运输服务", "raw_rate": "9%", "tax_rate": 0.09,
                "tax_code": "3010102020100000000", "tax_category": "运输服务"}]
    merged, _ = IS.build_merged(entries, scanned, AT)
    e = merged[0]
    assert e["tax_code"] == "3010102020200000000", "名称+编码精确命中"
    assert e["verified"] is True and e["freight"] is True and e.get("aliases") == []
    assert e["duplicates"][0]["tax_code"] == "3010102020100000000"
    assert e.get("missing_in_bureau") is None


def test_merge_pending_then_human_fills_code(tmp_path):
    """待定条目：编码唯一（税局单行，无歧义）→ 直接落码 verified:true；
    两行编码不同才待定；人填码后按名称+编码命中翻 verified。"""
    pending = [{"name": "国际货物运输服务", "tax_rate": 0.0, "tax_code": "",
                "tax_category": "", "aliases": ["货代"], "freight": True, "verified": False}]
    scanned1 = [{"name": "国际货物运输服务", "raw_rate": "免税", "tax_rate": 0.0,
                 "tax_code": "3010102020100000000", "tax_category": "运输服务"}]
    merged, _ = IS.build_merged(pending, scanned1, AT)
    assert merged[0]["verified"] is True and merged[0]["tax_code"] == "3010102020100000000", \
        "编码唯一不算猜，照税局原值落"
    scanned2 = [{"name": "国际货物运输服务", "raw_rate": "免税", "tax_rate": 0.0,
                 "tax_code": "3010102020200000000", "tax_category": "交通运输服务"},
                {"name": "国际货物运输服务", "raw_rate": "免税", "tax_rate": 0.0,
                 "tax_code": "3010102020100000000", "tax_category": "运输服务"}]
    merged, _ = IS.build_merged(pending, scanned2, AT)
    assert merged[0]["verified"] is False and merged[0]["tax_code"] == "", "两行歧义 → 待定"
    # 人把编码填进去 → 名称+编码命中翻 verified
    pending[0]["tax_code"] = "3010102020100000000"
    merged, _ = IS.build_merged(pending, scanned2, AT)
    assert merged[0]["verified"] is True and merged[0]["tax_category"] == "运输服务"


def test_merge_missing_in_bureau(tmp_path):
    entries = [{"name": "已下架项目", "tax_rate": 0.06, "tax_code": "X1", "aliases": [], "freight": False}]
    scanned = [{"name": "新项目", "raw_rate": "6%", "tax_rate": 0.06,
                "tax_code": "X2", "tax_category": "现代服务"}]
    merged, summary = IS.build_merged(entries, scanned, AT)
    assert merged[0].get("missing_in_bureau") is True, "税局已没有的标 missing_in_bureau 不删"
    assert merged[1]["name"] == "新项目"
    assert summary["missing_in_bureau"] == 1


def test_compare_lines(tmp_path):
    entries = [{"name": "已下架项目", "tax_rate": 0.06, "tax_code": "X1", "missing_in_bureau": True}]
    scanned = [{"name": "新项目", "raw_rate": "6%", "tax_rate": 0.06, "tax_code": "X2", "tax_category": "现代服务"},
               {"name": "新项目", "raw_rate": "9%", "tax_rate": 0.09, "tax_code": "X3", "tax_category": "运输服务"}]
    lines = "\n".join(IS.compare_lines(entries, scanned))
    assert "[税局已无] 已下架项目" in lines
    assert "[新增] 新项目" in lines
    assert "[同名待定] 新项目" in lines and "人工定" in lines, "歧义组必须提示人工定编码"


def test_write_merged_roundtrip(tmp_path):
    s = _settings(tmp_path)
    s["_settings_path"] = str(tmp_path / "settings.yaml")   # 必须指到 tmp，防误写真实 config/
    ent = dict(ENTITY)
    merged = [{"name": "运输服务", "tax_rate": 0.09, "tax_code": "3010102020110000000",
               "tax_category": "运输服务", "aliases": ["运费"], "freight": True,
               "verified": True, "scanned_at": AT}]
    path = IS.write_merged(s, ent, merged)
    loaded = C.load_items_file(s, "demo_logistics")
    assert loaded[0]["name"] == "运输服务" and loaded[0]["freight"] is True
    # 三个新字段允许（未知字段校验不被误伤）
    merged[0]["missing_in_bureau"] = False
    merged[0]["duplicates"] = [{"tax_code": "x", "tax_rate": 0.0, "tax_category": ""}]
    path2 = IS.write_merged(s, ent, merged)
    assert C.load_items_file(s, "demo_logistics")[0]["duplicates"]


# ---------- 必改三条小项（架构师 17:36） ----------

def test_compare_pending_line(tmp_path):
    entries = [{"name": "已下架项目", "tax_rate": 0.06, "tax_code": "X1", "missing_in_bureau": True}]
    scanned = [{"name": "新项目", "raw_rate": "6%", "tax_rate": 0.06, "tax_code": "X2", "tax_category": "现代服务"},
               {"name": "新项目", "raw_rate": "9%", "tax_rate": 0.09, "tax_code": "X3", "tax_category": "运输服务"}]
    lines = "\n".join(IS.compare_lines(entries, scanned))
    assert "[同名待定] 新项目" in lines and "X2" in lines and "X3" in lines, lines
    assert "人工定" in lines


def test_inflight_narrowed_and_lists_ids(tmp_path):
    """INFLIGHT 收窄到 confirmed/filled/waiting_entity；inflight_records 列单号。"""
    class L:
        def __init__(self, recs):
            self.recs = recs
        def list(self):
            return self.recs
    recs = [{"request_id": "INV-20261207-0001", "status": "parsed"},
            {"request_id": "INV-20261207-0002", "status": "confirmed"}]
    assert IS.has_inflight(L(recs)) is True
    ids = IS.inflight_records(L(recs))
    assert [r["request_id"] for r in ids] == ["INV-20261207-0002"], "parsed 不再挡"
    assert IS.has_inflight(L([{"request_id": "a", "status": "issued"}])) is False


def test_relogin_uses_detached_pid_alive(tmp_path, monkeypatch):
    import bot.detached as D
    s = _settings(tmp_path)
    pid_file = C.data_dir(s) / "run" / "auto-relogin-demo_logistics.pid"
    pid_file.parent.mkdir(parents=True, exist_ok=True)
    pid_file.write_text("4242", encoding="utf-8")
    monkeypatch.setattr(D, "pid_alive", lambda pid: pid == 4242)
    assert IS.relogin_in_progress(s, "demo_logistics") is True
    monkeypatch.setattr(D, "pid_alive", lambda pid: False)
    assert IS.relogin_in_progress(s, "demo_logistics") is False


def test_scan_tpass_reports_session_dead(tmp_path):
    """goto_home 后落 tpass → 报「会话已失效」，不是「请先人工切换」。"""
    s = _settings(tmp_path)
    page = FakeScanPage([[R1]])
    sess = FakeSess(page, s, ENTITY)

    def fake_goto_home():
        sess.bg.url = "https://tpass.guangdong.chinatax.gov.cn/"   # 后台页落 tpass
    sess.goto_home = fake_goto_home
    with pytest.raises(IS.ItemsScanError, match="会话已失效"):
        IS.scan(sess, s, ENTITY)

# ---------- W-CAP20 收尾小补（rev4） ----------
def test_merge_keep_manual_rate_when_row_rate_none():
    """组内税率不同、现有条目已有人手填税率 → 不覆盖成空，差异进 duplicates。"""
    entries = [{"name": "X 项目", "tax_rate": 0.0, "tax_code": "OLD", "verified": True}]
    scanned = [{"name": "X 项目", "raw_rate": "", "tax_rate": None, "tax_code": "NEW1", "tax_category": ""},
               {"name": "X 项目", "raw_rate": "9%", "tax_rate": 0.09, "tax_code": "NEW2", "tax_category": ""}]
    merged, _ = IS.build_merged(entries, scanned, "2026-12-07T19:00:00+08:00")
    e = merged[0]
    assert e["tax_rate"] == 0.0, "手填税率不覆盖成空"
    assert any(d["tax_rate"] == 0.09 for d in e["duplicates"]), "组内税率差异记录在 duplicates"


def test_item_pending_code(tmp_path):
    s = _settings(tmp_path)
    s["_settings_path"] = str(tmp_path / "settings.yaml")
    (tmp_path / "items.demo_logistics.yaml").write_text(yaml.safe_dump({
        "items": [
            {"name": "国际货物运输服务", "tax_code": "", "verified": False,
             "duplicates": [{"tax_code": "3010102020200000000", "tax_rate": 0.0, "tax_category": ""},
                            {"tax_code": "3010102020100000000", "tax_rate": 0.09, "tax_category": ""}]},
            {"name": "运输服务", "tax_code": "3010102020110000000", "verified": True},
        ]}, allow_unicode=True), encoding="utf-8")
    assert C.item_pending_code(s, "demo_logistics", "国际货物运输服务") is True
    assert C.item_pending_code(s, "demo_logistics", "运输服务") is False
    assert C.item_pending_code(s, "demo_logistics", "没这项目") is False


def test_parser_blocks_pending_code_item(tmp_path):
    """同名待定项目申请 → 解析期拒（零开票动作，台账进不了 confirmed）。"""
    from bot.parser import parse_request, ParseError
    s = _settings(tmp_path)
    s["_settings_path"] = str(tmp_path / "settings.yaml")
    (tmp_path / "items.demo_logistics.yaml").write_text(yaml.safe_dump({
        "items": [{"name": "积木熊", "tax_code": "", "verified": False,
                   "duplicates": [{"tax_code": "A", "tax_rate": 0.13, "tax_category": ""},
                                  {"tax_code": "B", "tax_rate": 0.13, "tax_category": ""}]}]
    }, allow_unicode=True), encoding="utf-8")
    data = {"entity_id": "demo_logistics",
            "buyer": {"name": "B", "tax_id": "91440400AAAAAAAAAA"},
            "lines": [{"name": "积木熊", "qty": 1, "price": 100, "tax_rate": 0.13}]}
    with pytest.raises(ParseError, match="税收分类编码待人工确定"):
        parse_request(data, s)
