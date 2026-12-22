# -*- coding: utf-8 -*-
"""W-CAP21 ①b：ledger purge（§2.2 九条用例）。全部落 tmp，不碰真实 data/。"""
from __future__ import annotations

import json
import os

import pytest

from bot import config as C
from bot import ledger_purge as LP
from bot.ledger import Ledger, LedgerError


def _rec(rid, status="cancelled", **kw):
    d = {"request_id": rid, "entity_id": "x1", "invoice_type": "general", "status": status,
         "buyer": {"name": "B", "tax_id": "T"}, "lines": [],
         "total_ex_tax": 1.0, "total_tax": 0.06, "total_with_tax": 1.06,
         "created_at": "2026-12-08T10:00:00+08:00"}
    d.update(kw)
    return d


def _file(tmp_path, recs):
    p = tmp_path / "ledger.jsonl"
    p.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in recs), encoding="utf-8")
    return p


# 1 只清三保险丝全过的单
def test_purgeable_rules():
    ok, _ = LP.purgeable(_rec("A", status="cancelled"))
    assert ok
    for rec, why in [(_rec("A", status="issued"), "状态"),
                     (_rec("A", status="cancelled", invoice_no="26"), "发票号码"),
                     (_rec("A", status="cancelled", files={"pdf": "x.pdf"}), "发票文件")]:
        ok, msg = LP.purgeable(rec)
        assert not ok and why in msg


# 2 指定单号不存在/不可清 → skipped
def test_select_targets_requested():
    latest = {"A": _rec("A", status="cancelled"), "B": _rec("B", status="issued")}
    targets, skipped = LP.select_targets(latest, ["A", "B", "C"])
    assert [t["request_id"] for t in targets] == ["A"]
    assert skipped["B"].startswith("状态") and skipped["C"] == "台账里没有这个单号"


# 3 --cancelled 扫已取消
def test_select_targets_cancelled_only():
    latest = {"A": _rec("A", status="cancelled"), "B": _rec("B", status="issued"),
              "C": _rec("C", status="failed")}
    targets, skipped = LP.select_targets(latest, None, cancelled_only=True)
    assert [t["request_id"] for t in targets] == ["A"]
    assert "B" not in skipped and "C" not in skipped, "非 cancelled 单不进 --cancelled 清单"


# 4 坏行拒绝重写
def test_plan_rewrite_bad_line(tmp_path):
    raw = json.dumps(_rec("A"), ensure_ascii=False).encode() + b"\nnot-json\n"
    with pytest.raises(LP.PurgeError, match="不是合法快照"):
        LP.plan_rewrite(raw, {"A"})


# 5 SHA 变了拒绝 os.replace（fake_mutate 注入并发追加）
def test_apply_purge_sha_guard(tmp_path):
    recs = [_rec("A"), _rec("B", status="cancelled")]
    p = _file(tmp_path, recs)
    sha = LP._sha256(p.read_bytes())
    def mutate():
        with p.open("ab") as f:
            f.write(json.dumps(_rec("C"), ensure_ascii=False).encode() + b"\n")
    with pytest.raises(LP.PurgeError, match="SHA256|并发"):
        LP.apply_purge(p, ["A"], backup_dir=tmp_path / "bak", sha_before=sha, fake_mutate=mutate)
    assert p.read_bytes().decode("utf-8").count('"A"') == 1, "源文件未被替换"


# 6 成功路径：备份复核 + 行数吻合 + 原子替换 + 清单（清单在表侧删除后由 write_manifest 写）
def test_apply_purge_success(tmp_path):
    recs = [_rec("A"), _rec("B", status="cancelled")]
    p = _file(tmp_path, recs)
    sha = LP._sha256(p.read_bytes())
    m = LP.apply_purge(p, ["A"], backup_dir=tmp_path / "bak", sha_before=sha)
    assert m["dropped"] == ["A"] and m["kept"] == 1
    lines = p.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1 and json.loads(lines[0])["request_id"] == "B"
    from pathlib import Path
    bak = Path(m["backup"])
    assert bak.exists() and bak.name.startswith("ledger-") and bak.name.endswith("-before-purge.jsonl"), \
        f"备份按设计命名: {bak.name}"
    bak_lines = bak.read_text(encoding="utf-8").strip().splitlines()
    assert len(bak_lines) == 2, "备份是删除前的完整快照"
    # 清单时序：apply_purge 不落清单；write_manifest 在删表行后写，含 sha_after 与表侧结果
    import json as _j
    before = sorted((tmp_path / "bak").iterdir())
    assert len(before) == 1, "apply_purge 阶段只写备份不写清单"
    m["sha_after"] = LP._sha256(p.read_bytes())
    m["table_deleted"] = ["rec_A"]
    m["table_failed"] = []
    mp = LP.write_manifest(tmp_path / "bak", m)
    man = _j.loads(Path(mp).read_text(encoding="utf-8"))
    assert mp.endswith(f"ledger-purge-{m['timestamp']}.json")
    assert man["sha_after"] and man["table_deleted"] == ["rec_A"]


# 7 高水位：删号后 next_request_id 不重用
def test_highwater_blocks_reuse(tmp_path):
    recs = [_rec("INV-20261208-0003"), _rec("B", status="cancelled")]
    p = _file(tmp_path, recs)
    LP.apply_purge(p, ["INV-20261208-0003"], backup_dir=tmp_path / "bak")
    led = Ledger(p)
    rid = led.next_request_id()
    # 水位日期=旧单同日才跳号；跨日（真值按当天）序号归 1（日期前缀语义）
    from datetime import datetime as _dt
    today = _dt.now().strftime("%Y%m%d")
    expected = "INV-20261208-0004" if today == "20261208" else f"INV-{today}-0001"
    assert rid == expected, f"清掉 0003 后新单按水位/当日取号，实际 {rid}"


# 8 高水位文件损坏按 0 处理（容错）
def test_highwater_corrupt_file(tmp_path):
    p = _file(tmp_path, [_rec("INV-20261208-0003")])
    hw = p.parent / (p.name + ".highwater.json")
    hw.write_text("not-json", encoding="utf-8")
    led = Ledger(p)
    from datetime import datetime as _dt
    today = _dt.now().strftime("%Y%m%d")
    expected = "INV-20261208-0004" if today == "20261208" else f"INV-{today}-0001"
    assert led.next_request_id() == expected


# 9 镜像删除失败只告警
def test_purge_mirror_failure_listed():
    class BadClient:
        def bitable_find_record(self, rid):
            return "rec_" + rid
        def bitable_delete_records(self, ids):
            raise RuntimeError("perm")
    deleted, failed = LP.purge_mirror(BadClient(), [_rec("A"), _rec("B")])
    assert deleted == [] and failed, "表侧失败进 failed 列表，不抛异常"


# ---------- CLI rc 口径 ----------
def test_cli_rc_codes(tmp_path, monkeypatch, capsys):
    import runner
    s = C._deep_merge(C.DEFAULTS, {"entities": [{"entity_id": "x1", "name": "E", "tax_id": "91A",
                                                 "username": "u", "password_key": "k", "is_default": True}],
                                   "feishu": {}, "bitable": {"enabled": False}})
    s["_settings_path"] = str(tmp_path / "settings.yaml")
    monkeypatch.setattr(C, "load_settings", lambda path=None: s)
    monkeypatch.setattr(LP, "listener_running", lambda: False)
    recs = [_rec("INV-20261208-0001"), _rec("INV-20261208-0002", status="issued")]
    p = _file(tmp_path, recs)
    monkeypatch.setattr(C, "ledger_path", lambda s: p)
    # 不给目标 → rc=2
    assert runner.cmd_ledger_purge(_ns(tmp_path, [])) == 2
    # 含不可清单号 → rc=2 零写入
    assert runner.cmd_ledger_purge(_ns(tmp_path, ["INV-20261208-0002"])) == 2
    assert p.read_text(encoding="utf-8").count('"request_id"') == 2
    # dry-run → rc=0 不写盘
    assert runner.cmd_ledger_purge(_ns(tmp_path, ["INV-20261208-0001"])) == 0
    assert p.read_text(encoding="utf-8").count('"request_id"') == 2
    # --apply → rc=0 本地已删
    assert runner.cmd_ledger_purge(_ns(tmp_path, ["INV-20261208-0001"], apply=True)) == 0
    assert "INV-20261208-0001" not in p.read_text(encoding="utf-8")


# 10 并发守卫拒 → rc=4；--force 放行
def test_cli_rc4_guard_and_force(tmp_path, monkeypatch):
    import runner
    s = C._deep_merge(C.DEFAULTS, {"entities": [], "feishu": {}, "bitable": {"enabled": False}})
    s["_settings_path"] = str(tmp_path / "settings.yaml")
    monkeypatch.setattr(C, "load_settings", lambda path=None: s)
    monkeypatch.setattr(LP, "listener_running", lambda: True)   # 模拟 listener 在跑
    p = _file(tmp_path, [_rec("INV-20261208-0001", status="cancelled")])
    monkeypatch.setattr(C, "ledger_path", lambda s: p)
    assert runner.cmd_ledger_purge(_ns(tmp_path, ["INV-20261208-0001"], apply=True)) == 4, "守卫拒 → rc=4"
    assert "INV-20261208-0001" in p.read_text(encoding="utf-8"), "拒时零写入"
    assert runner.cmd_ledger_purge(_ns(tmp_path, ["INV-20261208-0001"], apply=True, force=True)) == 0
    assert "INV-20261208-0001" not in p.read_text(encoding="utf-8"), "--force 放行"


# 11 attachments 保险丝：含 发票PDF/OFD/XML 任一 → 拒删；无关附件不拦
def test_attachments_fuse(tmp_path):
    for kind in ("发票PDF", "发票OFD", "发票XML"):
        rec = _rec("INV-20261208-0009", status="cancelled",
                   attachments=[{"kind": kind, "file_token": "t"}])
        ok, why = LP.purgeable(rec)
        assert not ok and kind in why, f"{kind} 附件必须拒删"
    ok, why = LP.purgeable(_rec("A", status="cancelled", attachments=[{"kind": "预览截图"}]))
    assert ok, f"非发票附件不拦（{why}）"


# 12 临时文件 flush+fsync 后才进入校验/替换
def test_tmp_fsync(tmp_path, monkeypatch):
    fsynced = []
    real_fsync = LP.os.fsync
    monkeypatch.setattr(LP.os, "fsync", lambda fd: (fsynced.append(fd), real_fsync(fd))[1])
    p = _file(tmp_path, [_rec("A"), _rec("B", status="cancelled")])
    LP.apply_purge(p, ["A"], backup_dir=tmp_path / "bak")
    assert fsynced, "临时文件必须 flush+fsync 后才进入校验/替换"


# 14 并发守卫：taskctl 登记优先（running+pid 活→True / stopped→False）；命令行兜底排除自身链
def test_listener_running_registry_and_self_exclude(tmp_path):
    reg = tmp_path / "tasks.json"
    reg.write_text(json.dumps({"tasks": [
        {"id": "invoice-edge", "status": "running", "pid": 1},
        {"id": "invoice-listener", "status": "running", "pid": os.getpid()},  # 自身 pid 一定活
    ]}), encoding="utf-8")
    assert LP.listener_running(registry=reg) is True, "登记 running 且 pid 活 → True"
    reg.write_text(json.dumps({"tasks": [
        {"id": "invoice-listener", "status": "stopped", "pid": 999999},
    ]}), encoding="utf-8")
    assert LP.listener_running(registry=reg) is False, "登记 stopped → False"
    # 命令行兜底：含关键词的进程是自身/祖先 → 不算；他人进程命中 → True
    me = os.getpid()
    procs = [
        {"ProcessId": me, "ParentProcessId": None,
         "CommandLine": 'powershell Get-CimInstance … _r6_listen_debug.py runner.py listen'},  # 查询自己
        {"ProcessId": 111, "ParentProcessId": me,
         "CommandLine": "cmd /c echo hi"},                                                    # 祖先链
        {"ProcessId": 222, "ParentProcessId": 1,
         "CommandLine": '"…python.exe" -u logs\\_r6_listen_debug.py'},                        # 真监听器
    ]
    assert LP._match_processes(procs[:2], me) is False, "自身及其祖先链命中不算"
    assert LP._match_processes(procs, me) is True, "真实监听器命令行（_r6_listen_debug.py）命中"
    # 登记文件不存在 → None 兜底（函数返回不抛）
    assert LP.listener_running(registry=tmp_path / "nope.json") in (True, False)


def _ns(tmp_path, ids, apply=False, force=False):
    from types import SimpleNamespace
    return SimpleNamespace(ids=ids, cancelled=False, apply=apply, force=force,
                           settings=str(tmp_path / "settings.yaml"))


# 13 多快照行记录：一张单 3 行历史快照（建→parsed→cancelled）→ 按「单号找齐」校验，不按行数
def test_multi_snapshot_rows_purged(tmp_path):
    rid = "INV-20261208-0001"
    recs = [
        _rec(rid, status="parsed"),      # 建单时快照
        _rec(rid, status="parsed"),      # 状态变更快照
        _rec(rid, status="cancelled"),   # 取消快照
        _rec("INV-20261208-0002", status="cancelled"),
    ]
    p = _file(tmp_path, recs)
    sha = LP._sha256(p.read_bytes())
    m = LP.apply_purge(p, [rid], backup_dir=tmp_path / "bak", sha_before=sha)
    assert m["dropped_count"] == 3, "该单的全部 3 行历史快照都被清掉"
    assert m["kept"] == 1
    lines = p.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1 and json.loads(lines[0])["request_id"] == "INV-20261208-0002"
    # 单号行里不存在 → 拒绝（按单号找齐，不按行数）
    with pytest.raises(LP.PurgeError, match="没找到"):
        LP.apply_purge(p, ["INV-20261208-9999"], backup_dir=tmp_path / "bak")
