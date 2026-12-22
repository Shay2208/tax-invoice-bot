# -*- coding: utf-8 -*-
"""W-CAP21 ①b：台账清理（purge）——只清「终态 ∧ 无发票号 ∧ 无发票文件」的申请单。

`runner.py ledger purge <单号...> [--apply]` / `ledger purge --cancelled [--apply]`
默认 dry-run；--apply：并发守卫 → 自动备份 → 临时文件复核通过且源 SHA256 未变才 os.replace；
单号删除前记高水位（防当日重用）；镜像删除失败只告警并留重试入口。
本地 ledger.jsonl 是唯一事实来源，purge 会清审计痕迹——清单 json 与备份是仅留凭据。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from . import config as C
from .ledger import DEAD_TERMINAL, Ledger

log = logging.getLogger(__name__)


class PurgeError(Exception):
    """purge 失败（可读消息；不抛则 runner 无法给 rc）。"""


# ---------- 前置谓词 ----------

def purgeable(rec: dict) -> tuple[bool, str]:
    """§2.2 只清四保险丝全过的单：终态 ∧ 无发票号 ∧ 无发票文件落盘 ∧ 无发票附件。"""
    if rec.get("status") not in DEAD_TERMINAL:
        return False, f"状态 {rec.get('status')} 非终态"
    if rec.get("invoice_no"):
        return False, "有发票号码（真实开票记录，永不清理）"
    files = rec.get("files") or {}
    for k in ("pdf", "ofd", "xml"):
        if files.get(k):
            return False, f"有发票文件 {k}"
    for a in rec.get("attachments") or []:
        kind = a.get("kind") or a.get("name") or ""
        if kind in ("发票PDF", "发票OFD", "发票XML"):
            return False, f"attachments 里有 {kind}（发票附件，永不清理）"
    return True, ""


def select_targets(latest: dict[str, dict], requested: list[str] | None, *,
                   cancelled_only: bool = False) -> tuple[list[dict], dict[str, str]]:
    """按规格筛目标。返回 (targets, skipped{单号: 原因})。
    requested 非空：只看这些单号（不存在/不可清进 skipped）；cancelled_only：全部已取消单里挑可清的。"""
    targets: list[dict] = []
    skipped: dict[str, str] = {}
    if requested:
        for rid in requested:
            rec = latest.get(rid)
            if not rec:
                skipped[rid] = "台账里没有这个单号"
                continue
            ok, why = purgeable(rec)
            if ok:
                targets.append(rec)
            else:
                skipped[rid] = why
        return targets, skipped
    pool = [r for r in latest.values()
            if (r.get("status") == "cancelled" if cancelled_only else True)]
    for rec in sorted(pool, key=lambda r: r["request_id"]):
        ok, why = purgeable(rec)
        if ok:
            targets.append(rec)
        elif cancelled_only:
            skipped[rec["request_id"]] = why
    return targets, skipped


# ---------- 重写计划 / 校验 ----------

def plan_rewrite(raw: bytes, drop_ids: set[str]) -> tuple[list[bytes], int]:
    """逐行解析，丢掉 request_id ∈ drop_ids 的行（一张单可有多行历史快照，全丢）。
    任何一行解析失败 → PurgeError（宁可不清）。"""
    kept: list[bytes] = []
    dropped = 0
    for i, line in enumerate(raw.splitlines(), 1):
        if not line.strip():
            continue
        try:
            rid = json.loads(line)["request_id"]
        except Exception as e:  # noqa: BLE001
            raise PurgeError(f"第 {i} 行不是合法快照（{e}），拒绝重写") from e
        if rid in drop_ids:
            dropped += 1
        else:
            kept.append(line)
    return kept, dropped


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def apply_purge(ledger_path: Path, drop_ids: list[str], *, backup_dir: Path,
                sha_before: str | None = None, fake_mutate=None) -> dict:
    """§2.2 --apply 本地改写（可单测；fake_mutate 在二次读 SHA 前注入改动，模拟并发追加）。

    四道保险丝：① 自动备份（ledger-<ts>-before-purge.jsonl）+ SHA256 复核；② 临时文件
    flush+fsync 后行级复核（全行可解析、行数吻合、每个保留行与源文件某行字节相同）；
    ③ 源文件 SHA256 未变才 os.replace。任一不过 → 清理临时文件并抛错，源文件绝不被碰。
    返回 {timestamp, dropped, dropped_count, kept, sha_before, backup}——清单 json 由
    write_manifest 在表侧删除完成后写（时序：守卫→备份→改写→删表行→写清单）。"""
    ledger_path = Path(ledger_path)
    backup_dir = Path(backup_dir)
    backup_dir.mkdir(parents=True, exist_ok=True)
    raw = ledger_path.read_bytes()
    src_sha = _sha256(raw)
    if sha_before is not None and sha_before != src_sha:
        raise PurgeError("源文件在 dry-run 后发生了变化，请重新 dry-run 再 --apply")

    kept, dropped = plan_rewrite(raw, set(drop_ids))
    # 校验按「单号是否都找到」比，不按行数比（一张单可有多行历史快照，行数必然 > 单数）
    found: set[str] = set()
    for line in raw.splitlines():
        if not line.strip():
            continue
        rid = json.loads(line)["request_id"]
        if rid in set(drop_ids):
            found.add(rid)
    missing = sorted(set(drop_ids) - found)
    if missing:
        raise PurgeError(f"这些单号在台账行里没找到: {missing}，拒绝重写")

    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = backup_dir / f"ledger-{ts}-before-purge.jsonl"
    backup.write_bytes(raw)
    if _sha256(backup.read_bytes()) != src_sha:
        raise PurgeError("备份文件 SHA256 复核不通过，中止（源文件未动）")

    kept.append(b"")   # 收尾换行
    new_content = b"\n".join(kept)
    tmp = ledger_path.with_name(ledger_path.name + ".purge-tmp")
    with open(tmp, "wb") as fh:
        fh.write(new_content)
        fh.flush()
        os.fsync(fh.fileno())
    src_lines = set(raw.splitlines())
    # 复核：临时文件每一行仍可解析、行数吻合、每个保留行与源文件某一行字节相同
    try:
        check_kept, _ = plan_rewrite(tmp.read_bytes(), set())
        if len(check_kept) != len(kept) - 1:
            raise PurgeError("临时文件行数复核不通过")
        unknown = [ln[:40] for ln in check_kept if ln not in src_lines]
        if unknown:
            raise PurgeError(f"临时文件出现源文件里没有的行: {unknown}")
    except PurgeError:
        tmp.unlink(missing_ok=True)
        raise
    # 二次读源 SHA：与备份前一致才原子替换（fake_mutate 供并发用例注入）
    if fake_mutate is not None:
        fake_mutate()
    if _sha256(ledger_path.read_bytes()) != src_sha:
        tmp.unlink(missing_ok=True)
        raise PurgeError("源文件在备份后被并发修改（SHA256 变了），中止——请重新 dry-run")

    from .ledger import bump_highwater
    bump_highwater(ledger_path, drop_ids)   # 单号高水位：清掉的号不许当日重用
    os.replace(tmp, ledger_path)

    return {
        "at": datetime.now().isoformat(timespec="seconds"),
        "timestamp": ts,
        "dropped": sorted(drop_ids),
        "dropped_count": dropped,
        "kept": len(kept) - 1,
        "sha_before": src_sha,
        "backup": str(backup),
    }


def write_manifest(backup_dir: Path, manifest: dict) -> str:
    """清单落盘：ledger-purge-<同一时间戳>.json（在表侧删除完成后调用，含 sha_after 与表侧结果）。"""
    mp = Path(backup_dir) / f"ledger-purge-{manifest['timestamp']}.json"
    mp.write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    return str(mp)


# ---------- 镜像 ----------

def purge_mirror(client: Any, targets: list[dict]) -> tuple[list[str], list[str]]:
    """多维表侧删除对应行。返回 (deleted_record_ids, failed[{rid, err}])。
    失败只告警留重试入口，不回滚本地（本地是事实来源）。"""
    deleted: list[str] = []
    failed: list[str] = []
    if not targets or client is None:
        return deleted, failed
    ids: list[str] = []
    for rec in targets:
        rid = rec.get("bitable_record_id")
        if rid:
            ids.append(rid)
            continue
        try:
            rid = client.bitable_find_record(rec["request_id"])
        except Exception as e:  # noqa: BLE001
            failed.append(f"{rec['request_id']}: 查找失败 {e}")
            continue
        if rid:
            ids.append(rid)
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        try:
            client.bitable_delete_records(chunk)
            deleted.extend(chunk)
        except Exception as e:  # noqa: BLE001
            failed.append(f"batch_delete {chunk[:3]}…: {e}")
    return deleted, failed


# ---------- 并发守卫 ----------

def _pid_alive(pid: int) -> bool:
    """pid 是否存活（Windows OpenProcess / POSIX kill 0）。"""
    if not pid:
        return False
    try:
        if os.name == "nt":
            import ctypes
            k = ctypes.windll.kernel32
            h = k.OpenProcess(0x1000, False, int(pid))   # PROCESS_QUERY_LIMITED_INFORMATION
            if not h:
                return False
            k.CloseHandle(h)
            return True
        os.kill(int(pid), 0)
        return True
    except Exception:  # noqa: BLE001
        return False


def _registry_says_running(registry: Path | None) -> bool | None:
    """读 taskctl 登记里 invoice-listener 条目：running 且 pid 活 → True；
    明确 stopped/failed 等非运行态 → False；没有登记/读不到 → None（走兜底）。"""
    if registry is None:
        return None
    try:
        data = json.loads(Path(registry).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None
    tasks = data.get("tasks") if isinstance(data, dict) else None
    if tasks is None and isinstance(data, dict):
        tasks = [data] if data.get("id") else []
    entry = None
    for t in tasks or []:
        if isinstance(t, dict) and t.get("id") == "invoice-listener":
            entry = t
            break
    if entry is None:
        return None
    if _pid_alive(entry.get("pid")) and entry.get("status") in ("running", "active", "started"):
        return True
    if entry.get("status") not in ("running", "active", "started"):
        return False
    return None   # 状态 running 但 pid 已死 → 视为登记陈旧，走兜底


_LISTEN_RE = re.compile(r"_r6_listen_debug\.py|runner\.py\s+listen")


def _match_processes(procs: list[dict], me: int) -> bool:
    """命令行兜底匹配：命中 _LISTEN_RE 且不在自身 PID 及祖先链上才算。"""
    by_pid = {p.get("ProcessId") or p.get("pid"): p for p in procs}
    ancestors: set[int] = set()
    cur = by_pid.get(me)
    seen: set[int] = set()
    while cur is not None:
        ppid = cur.get("ParentProcessId") or cur.get("ppid")
        if not ppid or ppid in seen:
            break
        seen.add(ppid)
        ancestors.add(ppid)
        cur = by_pid.get(ppid)
    for p in procs:
        pid = p.get("ProcessId") or p.get("pid")
        if pid == me or pid in ancestors:
            continue
        cmd = p.get("CommandLine") or p.get("cmdline") or ""
        if _LISTEN_RE.search(cmd):
            return True
    return False


def _procs_windows() -> list[dict]:
    out = os.popen(
        'powershell -NoProfile -Command "Get-CimInstance Win32_Process | '
        'Select-Object ProcessId,ParentProcessId,CommandLine | ConvertTo-Json -Compress"').read()
    try:
        data = json.loads(out)
    except Exception:  # noqa: BLE001
        return []
    return data if isinstance(data, list) else [data]


def listener_running(registry: Path | str | None = "default") -> bool:
    """并发守卫：① 优先读 taskctl 登记（invoice-listener 条目 status/pid）；
    ② 兜底命令行匹配 _r6_listen_debug.py / runner.py listen，排除自身 PID 及祖先链
    （旧版查询命令自身命令行含关键词恒真——已修）。registry 传 None 跳过登记；
    默认按 config paths.taskctl_registry（惰性读，避免循环 import）。"""
    if registry == "default":
        try:
            from . import config as C
            registry = C.taskctl_registry(C.load_settings(None))
        except Exception:  # noqa: BLE001
            registry = None
    reg = _registry_says_running(Path(registry) if registry else None)
    if reg is not None:
        return reg
    me = os.getpid()
    try:
        if os.name == "nt":
            return _match_processes(_procs_windows(), me)
        procs = []
        for p in Path("/proc").glob("[0-9]*/cmdline"):
            try:
                pid = int(p.parent.name)
                procs.append({"ProcessId": pid,
                              "ParentProcessId": None,
                              "CommandLine": p.read_bytes().decode("utf-8", "ignore")})
            except Exception:  # noqa: BLE001
                continue
        # Linux 祖先链从 /proc/<pid>/stat 第 4 字段取
        ppid_map = {}
        for st in Path("/proc").glob("[0-9]*/stat"):
            try:
                parts = st.read_text().rsplit(")", 1)[1].split()
                ppid_map[int(st.parent.name)] = int(parts[1])
            except Exception:  # noqa: BLE001
                continue
        for pr in procs:
            pr["ParentProcessId"] = ppid_map.get(pr["ProcessId"])
        return _match_processes(procs, me)
    except Exception:  # noqa: BLE001
        return False
