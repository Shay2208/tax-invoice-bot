"""自动开票机器人 CLI。

  python runner.py probe [--full]              环境自检（默认不启浏览器、不联网，秒级）
  python runner.py secret set|get|delete|list <key>
  python runner.py inbox add <file.json> [--entity ID]   解析校验并入库为 parsed
  python runner.py confirm <request_id>       parsed → confirmed（财务确认）
  python runner.py login <entity_id> [--keep-open]
  python runner.py scout <home|blue|red> [--entity ID]   登录后导出 DOM/截图到 data/scout/
  python runner.py run <request_id|file.json> [--dry-run] [--entity ID] [--auto-confirm] [--code-file CODE_FILE]
  python runner.py status [request_id] [--status S]
  python runner.py probe-selectors <login|blue|red> [--strict] [--entity ID]
                                              校验选择器文件里 verified=true 的项是否命中
                                              （无登录态/无浏览器时干净跳过，返回 0）
  python runner.py resolve <request_id> --issued <发票号> | --cancelled | --failed --note <text>
                                              人工核实后处置 needs_manual_check / filled
  python runner.py reset <request_id>        人工确认未开票后，把 failed/filled/needs_manual_check 退回 parsed
  python runner.py listen [--dry-run]           飞书长连接：群 @机器人/私聊 → 开票 → 回结果
  python runner.py bitable test|sync            多维表台账自检 / 把本地台账全量同步
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import time
import traceback
from pathlib import Path

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass

from bot import config as C  # noqa: E402
from bot import secrets  # noqa: E402
from bot.ledger import Ledger  # noqa: E402
from bot.parser import ParseError, load_inbox_file  # noqa: E402


def cmd_preview_reply(args) -> int:
    """R-027：`preview-reply <文本或@文件>` 打印 Markdown→飞书 post JSON（不起 listener）。"""
    import json as _json
    from pathlib import Path as _Path
    from bot.feishu_md import markdown_to_post
    raw = args.text_or_file
    if raw.startswith("@") and _Path(raw[1:]).is_file():
        text = _Path(raw[1:]).read_text(encoding="utf-8")
    else:
        text = raw
    print(_json.dumps(markdown_to_post(text), ensure_ascii=False, indent=1))
    return 0


def _ok(msg: str) -> None:
    print(f"  [OK] {msg}")


def _fail(msg: str) -> None:
    print(f"  [XX] {msg}")


def cmd_probe(args) -> int:
    bad = 0

    def check(name: str, fn):
        nonlocal bad
        try:
            detail = fn()
            _ok(f"{name}: {detail}" if detail else name)
        except Exception as e:  # noqa: BLE001
            bad += 1
            _fail(f"{name}: {type(e).__name__}: {e}")

    print(f"root = {C.ROOT}")
    check("python", lambda: sys.version.split()[0])
    check("settings.yaml", lambda: (lambda s: f"{len(s['entities'])} 个主体, channel={s['tax']['browser_channel']}")(C.load_settings(args.settings)))
    check("selectors/login.json", lambda: (lambda d: f"{len(d)} 组")(C.load_selectors(C.load_settings(args.settings), "login")))
    check("keyring 写读删", lambda: (lambda r: r[1] if r[0] else (_ for _ in ()).throw(RuntimeError(r[1])))(secrets.probe()))
    s = C.load_settings(args.settings)
    C.ensure_dirs(s)
    check("目录 data/{inbox,issued,scout,browser-profile} logs", lambda: "ready")
    led = Ledger(C.ledger_path(s))
    check("ledger.jsonl 可读写", lambda: (led.path.exists() and f"{len(led.all())} 条") or "空文件（尚无记录）")

    if args.full:
        def browser():
            from playwright.sync_api import sync_playwright
            ch = s["tax"]["browser_channel"]
            with sync_playwright() as p:
                kw = {"channel": ch} if ch and ch != "bundled" else {}
                b = p.chromium.launch(headless=True, **kw)
                v = b.version
                b.close()
            return f"channel={ch} version={v}"
        check("浏览器启动", browser)

        def portal():
            import urllib.request
            req = urllib.request.Request(s["tax"]["portal_url"], headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=15) as r:
                return f"HTTP {r.status} {r.geturl()[:60]}"
        check("税局门户可达", portal)
    else:
        print("  [--] 跳过浏览器/联网检查（加 --full 执行）")
    print("probe:", "PASS" if bad == 0 else f"FAIL ({bad})")
    return 0 if bad == 0 else 1


def cmd_config_check(args) -> int:
    """W-CAP20 步骤 2：`runner.py config check`——逐主体配置一览，不打敏感值，缺必需项 rc=1。"""
    s = C.load_settings(args.settings)
    rows, problems = C.config_check(s)
    header = ["主体", "自然人", "账密来源", "取码群", "项目数", "已验证", "项目来源", "别名数", "默认"]
    widths = [max(len(str(r[i])) for r in [header] + rows) for i in range(len(header))]
    for r in [header] + rows:
        print("  " + "  ".join(str(cell).ljust(w) for cell, w in zip(r, widths)))
    for p in problems:
        _fail(f"problem: {p}")
    print("config check:", "PASS" if not problems else f"FAIL ({len(problems)})")
    return 0 if not problems else 1


def cmd_items_scan(args) -> int:
    """W-CAP20 步骤 4：`runner.py items scan <eid> [--compare|--write]`。

    前置：重登中拒跑、台账在途单拒跑；真机扫描由调用方（Chief）执行，本命令负责
    前置检查 + 页面扫描 + 对比/写盘。"""
    from datetime import datetime
    from bot.ledger import Ledger
    from bot import items_scan as IS
    s = C.load_settings(args.settings)
    # R-021：窗外守门（冷登录走 ensure_session；--outside-window 例外）
    rc = _outside_window_gate(args, s, "items scan")
    if rc is not None:
        return rc
    ent = C.get_entity(s, args.entity_id)
    # R-023：--person 选登录自然人（缺省主自然人；不在名单 rc=2 不碰浏览器）
    ent, perr = _resolve_cli_person(s, ent, getattr(args, "person", None))
    if perr is not None:
        _fail(perr)
        return 2
    mode = str((s.get("tax") or {}).get("session_mode") or "persistent")
    # 前置 1：重登中拒跑（仅 persistent；on_demand 下自动重登已关，并发保护走会话锁）
    if mode != "on_demand" and IS.relogin_in_progress(s, args.entity_id):
        _fail(f"该主体自动重登进行中（pid 文件在且进程活），拒跑 items scan；等重登结束再试")
        return 1
    # 前置 2：台账在途单拒跑（拒跑时列挡路单号；waiting_login 到期重试也会抢浏览器）
    led = Ledger(C.ledger_path(s))
    inflight = IS.inflight_records(led)
    if inflight:
        det = ", ".join(f"{r['request_id']}({r['status']})" for r in inflight[:6])
        _fail(f"台账有在途单 {len(inflight)} 条（{det}），拒跑 items scan；先处置完再试")
        return 1
    from bot.tax_session import TaxSession
    if mode != "on_demand":
        # persistent：现状逐字不变（裸作用域，扫完不退出）
        with TaxSession(s, ent) as sess:
            scanned = IS.scan(sess, s, ent)
    else:
        # W-CAP22 收尾包 2（设计 §4.2）：拿会话锁 → ensure_session → 扫描 → 收尾退出（force）
        # scan 没有单号：事件 request_id 留空、reason=items-scan；退出用 _finalize_session(force)
        import time as _t
        from bot import session_lock as SL
        from bot import session_events as SE
        from bot.tax_blue import _finalize_session
        with SL.session_lock(s, holder="items-scan"):
            with TaxSession(s, ent) as sess:
                t0 = _t.time()
                try:
                    res = sess.ensure_session(_scan_provider(args, s))
                except Exception as e:  # noqa: BLE001  含 LogoutFailed（退出别人会话失败）
                    _fail(f"items scan 开工登录失败: {e}")
                    return 1
                SE.append(s, "reuse" if getattr(sess, "_last_session_reused", False)
                          else ("login_ok" if res.ok else "login_fail"),
                          entity_id=ent["entity_id"],
                          person_id=str(ent.get("person_id") or ""),
                          reason="items-scan", elapsed_sec=_t.time() - t0)
                try:
                    if not res.ok:
                        sess.abort_login()
                        # R-022：额度命中 → rc=2（无绕过参数）
                        if _cap_denied_exit(args, res, s, ent, "items-scan"):
                            return 2
                        _fail(f"items scan 登录未完成: {res.reason}")
                        return 1
                    scanned = IS.scan(sess, s, ent)
                finally:
                    try:
                        _finalize_session(sess, None, "", settings=s, entity=ent, force=True)
                    except Exception as e:  # noqa: BLE001  退出失败只 WARNING
                        print(f"  [!] 收尾退出失败（不影响扫描结果）: {e}")
    scanned_at = datetime.now().astimezone().isoformat(timespec="seconds")
    entries = IS._existing_entries(s, ent)
    if args.write:
        merged, summary = IS.build_merged(entries, scanned, scanned_at)
        path = IS.write_merged(s, ent, merged)
        _ok(f"已写 {path}: 扫描 {summary['total_scanned']} 行 → 条目 {summary['entries']} "
            f"(verified {summary['verified']} / missing_in_bureau {summary['missing_in_bureau']} / "
            f"duplicates {summary['with_duplicates']})")
        for line in IS.compare_lines(entries, scanned):
            print(f"  {line}")
    else:
        _ok(f"扫描 {len(scanned)} 行（--compare 只读不写）")
        for line in IS.compare_lines(entries, scanned):
            print(f"  {line}")
    return 0


def cmd_ledger_purge(args) -> int:
    """W-CAP21 ①b：`ledger purge <ids...> [--cancelled] [--apply] [--force]`。

    rc：0=dry-run 完成 / 清理成功；2=目标不存在或不可清（零写入）；3=校验失败/表侧残留
    （PurgeError）；4=并发守卫拒（--force 放行）。"""
    from bot.ledger import Ledger
    from bot import ledger_purge as LP
    from bot.ledger_purge import (PurgeError, apply_purge, listener_running,
                                  purge_mirror, select_targets, write_manifest)
    s = C.load_settings(args.settings)
    led = Ledger(C.ledger_path(s))
    latest = led.all()
    requested = list(args.ids) if args.ids else None
    if not requested and not args.cancelled:
        _fail("给单号，或加 --cancelled 扫全部已取消单")
        return 2
    if args.apply and listener_running() and not getattr(args, "force", False):
        _fail("检测到 listener 正在运行，拒绝 --apply（先停 listener；确认无并发可加 --force）")
        return 4
    try:
        targets, skipped = select_targets(latest, requested, cancelled_only=args.cancelled)
    except PurgeError as e:
        _fail(str(e)); return 2
    for rid, why in sorted(skipped.items()):
        print(f"  [跳过] {rid}: {why}")
    if not targets:
        _fail("没有可清理的单")
        return 2
    print(f"  计划清理 {len(targets)} 条" + ("（dry-run，未写盘）" if not args.apply else "（--apply）"))
    for r in targets:
        print(f"  - {r['request_id']}  状态={r['status']}  发票号={r.get('invoice_no') or '—'}  "
              f"record_id={r.get('bitable_record_id') or '—'}  创建={r.get('created_at') or '—'}")
    if not args.apply:
        print("  [—] dry-run 结束：未备份、未改 ledger、未删表。确认后加 --apply 执行。")
        return 0

    from bot.feishu_client import FeishuClient
    try:
        client = FeishuClient(s)
    except Exception as e:  # noqa: BLE001   无凭据时本地照清，表侧留重试
        client = None
        print(f"  [WARN] 飞书客户端不可用（{e}），表侧行保留，可稍后重试")
    # 时序（设计 §2.2）：并发守卫 → 备份 → 改写本地 → 删表行 → 写清单
    try:
        manifest = apply_purge(C.ledger_path(s), [r["request_id"] for r in targets],
                               backup_dir=C.backup_dir(s))
    except PurgeError as e:
        _fail(f"清理中止（本地未替换/已回滚到改写前）：{e}")
        return 3
    deleted, failed = purge_mirror(client, targets)
    manifest["sha_after"] = LP._sha256(C.ledger_path(s).read_bytes())
    manifest["table_deleted"] = deleted
    manifest["table_failed"] = failed
    mp = write_manifest(C.backup_dir(s), manifest)
    print(f"  ✓ 本地已清理 {manifest['dropped_count']} 条（备份 {manifest['backup']}，清单 {mp}）")
    print(f"  ✓ 多维表已删 {len(deleted)} 行" + (f"；失败 {len(failed)}（可重试）" if failed else ""))
    for f_ in failed:
        print(f"  [WARN] 表侧删除失败: {f_}")
    return 0


def cmd_secret(args) -> int:
    if args.action == "set":
        value = None
        if getattr(args, "stdin", False):  # 非交互：从标准输入读（不给密码上命令行，避免进程列表/历史泄露）
            value = sys.stdin.readline().rstrip("\r\n")
        secrets.set_secret(args.key, value)
        _ok(f"已写入 keyring[{secrets.SERVICE}] {args.key}")
    elif args.action == "get":
        print(secrets.mask(secrets.get_secret(args.key)))
    elif args.action == "delete":
        print("deleted" if secrets.delete_secret(args.key) else "not found")
    elif args.action == "list":
        s = C.load_settings(args.settings)
        # W-CAP21 上线返修4：新结构实体账密挂在 natural_persons（entity 无 password_key
        # 会 KeyError）——按 entity_password_key 取，并列出全部自然人的 password_key（去重）
        keys: list[str] = []
        for e in s.get("entities") or []:
            k = C.entity_password_key(s, e)
            if k and k not in keys:
                keys.append(k)
        for p in s.get("natural_persons") or []:
            k = p.get("password_key") or ""
            if k and k not in keys:
                keys.append(k)
        if s["feishu"].get("app_secret_key"):
            keys.insert(0, s["feishu"]["app_secret_key"])
        if (s.get("deliver") or {}).get("email", {}).get("password_key"):
            keys.append(s["deliver"]["email"]["password_key"])
        for k in keys:
            print(f"  {k:40s} {secrets.mask(secrets.get_secret(k))}")
    return 0


def _ledger_and_settings(args):
    s = C.load_settings(args.settings)
    led = Ledger(C.ledger_path(s))
    # W-CAP21 ①a：CLI 命令路径转 cancelled / reset → 同步多维表（reset 原先不同步）
    try:
        from bot.bitable_sync import install_change_hook
        from bot.feishu_client import FeishuClient
        install_change_hook(led, FeishuClient(s), s)
    except Exception:  # noqa: BLE001   无 app_id/凭据的 CLI 场景钩子缺省即可，不挡命令
        pass
    return s, led


def cmd_inbox(args) -> int:
    s, led = _ledger_and_settings(args)
    try:
        rec = load_inbox_file(args.file, s)
        if args.entity:
            rec["entity_id"] = C.get_entity(s, args.entity)["entity_id"]
    except ParseError as e:
        for x in e.errors:
            _fail(x)
        return 2
    rec["source"] = "manual_json"
    rec["source_file"] = str(args.file)
    try:
        rec = led.create(rec)
    except Exception as e:  # noqa: BLE001
        _fail(str(e))
        return 2
    rec = led.transition(rec["request_id"], "parsed")
    print(f"  [OK] 入库 {rec['request_id']} status=parsed")
    print(f"       主体={rec['entity_id']} 票类={rec['invoice_type']} 购买方={rec['buyer']['name']}")
    print(f"       价税合计 {rec['total_with_tax']:.2f}（不含税 {rec['total_ex_tax']:.2f} + 税额 {rec['total_tax']:.2f}）")
    print(f"       下一步: python runner.py confirm {rec['request_id']}")
    return 0


def cmd_confirm(args) -> int:
    s, led = _ledger_and_settings(args)
    rec = led.get(args.request_id)
    if not rec:
        _fail("不存在"); return 2
    if rec["status"] != "parsed":
        _fail(f"状态 {rec['status']} 不是 parsed"); return 2
    rec = led.transition(args.request_id, "confirmed", confirmed_at=__import__("bot.ledger", fromlist=["now_iso"]).now_iso())
    _ok(f"{args.request_id} → confirmed，可执行 run")
    return 0


def cmd_resolve(args) -> int:
    """人工核实后处置 needs_manual_check / filled 死态（三选一，必填其一）。

      --issued <发票号>   税局里查到票已开出 → 记 issued（后续可人工下载/交付）
      --cancelled        税局里确认没开出来、这单作废 → 记 cancelled
      --failed --note T  没开出且要留痕说明原因 → 记 failed（终态）

    注意：failed 是终态，要重开必须再 `runner.py reset <id>` 回到 parsed 重新走确认。
    """
    s, led = _ledger_and_settings(args)
    rec = led.get(args.request_id)
    if not rec:
        _fail(f"{args.request_id} 不存在"); return 2
    chosen = [x for x in ("issued", "cancelled", "failed") if getattr(args, x, None) or (x == "cancelled" and args.cancelled)]
    if len(chosen) != 1:
        _fail("必须且只能指定一个：--issued <发票号> | --cancelled | --failed --note <text>"); return 2
    what = chosen[0]
    resolvable = rec["status"] in ("needs_manual_check", "filled") or (
        rec["status"] == "cancelled" and rec.get("paused_before_issue"))
    if not resolvable:
        _fail(f"状态 {rec['status']} 不需要 resolve（只有 needs_manual_check / filled / 硬闸停驻的 cancelled 可以）"); return 2
    if what == "issued":
        inv = str(args.issued).strip()
        if not inv:
            _fail("--issued 需要发票号码"); return 2
        # W-CAP16 ①：开票时间不再丢——默认 now，--issued-at <ISO> 可指定；
        # 非法 ISO 报 rc 2 不写台账（12-04 那张手动补录后多维表「开票时间」空过）
        issued_at = str(getattr(args, "issued_at", "") or "").strip()
        if issued_at:
            try:
                from datetime import datetime
                datetime.fromisoformat(issued_at)
            except ValueError:
                _fail(f"--issued-at 不是合法 ISO 时间: {issued_at}"); return 2
        else:
            issued_at = __import__("bot.ledger", fromlist=["now_iso"]).now_iso()
        rec = led.transition(args.request_id, "issued", invoice_no=inv, note="人工核实：税局已开票",
                             issued_at=issued_at,
                             resolved_at=__import__("bot.ledger", fromlist=["now_iso"]).now_iso())
        _ok(f"{args.request_id} → issued  发票号 {inv}  开票时间 {issued_at}")
    elif what == "cancelled":
        rec = led.transition(args.request_id, "cancelled", note="人工核实：未开票，作废")
        _ok(f"{args.request_id} → cancelled")
    else:
        note = (args.note or "").strip()
        if not note:
            _fail("--failed 必须带 --note 说明原因"); return 2
        rec = led.transition(args.request_id, "failed", error=f"人工 resolve: {note}", note=note)
        _ok(f"{args.request_id} → failed（终态，重开需 reset）")
    try:
        from bot.bitable_sync import BitableSync
        from bot.feishu_client import FeishuClient
        BitableSync(FeishuClient(s), led, s).sync(rec)
    except Exception as e:  # noqa: BLE001  多维表只是镜像，失败不影响台账
        print(f"  [--] 多维表同步跳过: {type(e).__name__}: {e}")
    return 0


def cmd_reset(args) -> int:
    """把 failed / filled / needs_manual_check 回退到 parsed，重新走确认流程。

    用途：人工到税局「全量发票查询」**确认这张票没有开出来**之后，把死态单退回待确认。
    issued / delivered 拒绝 reset（票已开出，只能走 resolve 或作废处理）。

    实现注意：必须用 `Ledger.reset()`（bot/ledger.py），不能用 `transition()` ——
    transition 明令禁止状态回退，对 failed/filled 会直接抛 LedgerError。
    needs_manual_check 也允许 reset：它虽是"结果不明"，但人工核实后若确认未开票，
    就是最需要整单重开的场景；`transition()` 对它的白名单只放行 resolve 三个结局，
    整单重开这条兜底通道就是 reset。
    """
    s, led = _ledger_and_settings(args)
    rec = led.get(args.request_id)
    if not rec:
        _fail(f"{args.request_id} 不存在"); return 2
    if rec["status"] in ("issued", "delivered"):
        _fail(f"{args.request_id} 已是 {rec['status']}，不能 reset（发票已开出，请用 resolve 或红冲）"); return 2
    if rec["status"] == "parsed":
        _ok(f"{args.request_id} 已是 parsed，无需 reset"); return 0
    frm = rec["status"]
    try:
        rec = led.reset(args.request_id, note=f"人工 reset（原状态 {frm}）")
    except LedgerError as e:
        _fail(str(e)); return 2
    # W-CONFIRM-REMOVE：新流程无确认环节——非回滚态（confirm_required 未开）时
    # reset 后直接自动转 confirmed，listener 的孤儿清扫（60s 内）会捡起入队重跑
    auto = not bool(s.get("feishu", {}).get("confirm_required", False))
    if auto and rec["status"] == "parsed":
        try:
            rec = led.transition(args.request_id, "confirmed", note="auto-confirmed (post-reset)")
        except LedgerError as e:
            _fail(f"自动续跑转 confirmed 失败: {e}；可手动 python runner.py confirm {args.request_id}")
            return 2
        _ok(f"{args.request_id} {frm} → parsed → confirmed（自动续跑，listener 60 秒内捡起重跑）")
        return 0
    _ok(f"{args.request_id} {frm} → parsed，可重新 python runner.py confirm {args.request_id}")
    return 0


SELECTOR_FILES = {"login": "login", "blue": "blue_issue", "red": "red_issue"}
PAGE_URL_HINTS = {"login": ("/login", "tpass", "etax"), "blue": ("blue-invoice-makeout",), "red": ("red", "invoice")}


def cmd_probe_selectors(args) -> int:
    """对 config/selectors/<name>.json 里 verified=true 的项做命中检查。

    **默认不启动浏览器**：只做静态清点（各文件多少 selector、verified 几项），然后说明
    "跳过：需要 --browser 且需登录态"，返回 0。加 --browser 才会真正打开页面逐项验证。
    这样 CI / 纯逻辑环境可安全反复调用，符合"无浏览器/无页面时干净跳过"。
    --strict 只在**真的跑过检查**且 verified 项未命中时返回非零。
    """
    s, led = _ledger_and_settings(args)
    key = SELECTOR_FILES.get(args.name, args.name)
    try:
        sel = C.load_selectors(s, key)
    except C.ConfigError as e:
        # red_issue.json 目前不存在（Phase 4 才做），属于"尚未固化"而非错误 → 干净跳过
        print(f"  [--] 跳过：{key}.json 尚未固化（{e}）")
        return 0

    def walk(node, path=""):
        if isinstance(node, dict):
            for k, v in node.items():
                if k.startswith("_"):
                    continue
                pp = f"{path}.{k}" if path else k
                if isinstance(v, dict):
                    if isinstance(v.get("selector"), str):
                        yield pp, v["selector"], bool(v.get("verified")), v
                    else:
                        yield from walk(v, pp)

    total = list(walk(sel))
    must = [(k, v) for k, v, ver, _ in total if ver]
    print(f"  {key}.json: 共 {len(total)} 个 selector，其中 verified=true {len(must)} 个")
    if not args.browser:
        print("  [--] 跳过：需要登录态与浏览器；加 --browser 才实际验证（当前只做静态清点）")
        return 0
    try:
        from bot.tax_session import TaxSession
        ent = C.get_entity(s, args.entity) if args.entity else C.default_entity(s)
    except Exception as e:  # noqa: BLE001
        print(f"  [--] 跳过：拿不到主体信息（{type(e).__name__}: {e}）")
        return 0
    try:
        with TaxSession(s, ent) as sess:
            url = (sess.page.url or "").lower()
            hints = PAGE_URL_HINTS.get(args.name, ())
            if hints and not any(h.lower() in url for h in hints):
                print(f"  [--] 跳过：当前页面不在 {args.name} 期望的页面（{url[:80]}）")
                return 0
            rep = sess.probe_selectors(sel)
    except Exception as e:  # noqa: BLE001
        print(f"  [--] 跳过：无法启动或操作浏览器（{type(e).__name__}: {e}）")
        return 0
    miss = [(k, sel_) for k, sel_, ver, n in rep if ver and n == 0]
    err = [(k, sel_) for k, sel_, ver, n in rep if ver and n < 0]
    print(f"  verified 项命中 {len(must) - len(miss) - len(err)}/{len(must)}")
    for k, sel_ in miss:
        print(f"  [!!] 未命中 {k}: {sel_}")
    for k, sel_ in err:
        print(f"  [!!] 选择器语法错误 {k}: {sel_}")
    if not miss and not err:
        _ok("全部 verified 选择器命中")
        return 0
    if args.strict:
        _fail(f"--strict：{len(miss)} 个 verified 选择器未命中")
        return 1
    print("  [--] 有未命中项；加 --strict 可让其返回非零")
    return 0


def cmd_status(args) -> int:
    s, led = _ledger_and_settings(args)
    if args.request_id:
        rec = led.get(args.request_id)
        if not rec:
            _fail("不存在"); return 2
        print(json.dumps(rec, ensure_ascii=False, indent=2))
        return 0
    recs = led.list(status=args.status, entity_id=args.entity)
    if not recs:
        print("（无记录）"); return 0
    print(f"{'request_id':22s} {'status':18s} {'entity':10s} {'type':8s} {'buyer':24s} {'total':>12s}  invoice_no")
    for r in recs:
        print(f"{r['request_id']:22s} {r['status']:18s} {r.get('entity_id',''):10s} {r.get('invoice_type',''):8s} "
              f"{(r.get('buyer') or {}).get('name','')[:24]:24s} {r.get('total_with_tax',0):>12.2f}  {r.get('invoice_no') or '-'}")
    return 0


def _write_login_result(args, ok: bool, reason: str, steps=None, elapsed: float = 0.0):
    """W-CAP13-A（复审 G）：--result-json 统一写出（含前置自检失败的早退路径），
    否则脱离子进程会被 listener 记成「进程异常退出」。
    复审二轮小项：写临时文件 + os.replace（防半截文件被 reader 判 failed）。"""
    path = getattr(args, "result_json", None)
    if not path:
        return
    import json as _json
    import os as _os
    from datetime import datetime as _dt
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(str(path) + ".tmp")
    tmp.write_text(_json.dumps(
        {"ok": bool(ok), "reason": reason or "", "steps": list(steps or []),
         "elapsed_sec": round(elapsed, 1),
         "ts": _dt.now().isoformat(timespec="seconds")},
        ensure_ascii=False, indent=1), encoding="utf-8")
    _os.replace(tmp, path)


def _cap_denied_exit(args, r, s, ent, cmd_name: str,
                     elapsed: float | None = None) -> bool:
    """R-022：CLI 命中小时额度 → 打印已用/上限与恢复时刻，rc=2（无绕过参数）。"""
    if getattr(r, "ok", True) or getattr(r, "reason", "") != "login_hourly_cap":
        return False
    from bot import login_cap as LC
    st = LC.login_cap_state(s, LC.person_id_of(s, ent))
    resume = (st["resume_at"] or "")[:16].replace("T", " ")
    print(f"  [!] 该自然人近 60 分钟登录已用 {st['used']}/{st['max']}"
          f"（风控上限 5，留 1 次给本人手动登录），{resume} 后名额自动空出再试")
    if elapsed is not None:
        _write_login_result(args, False, "login_hourly_cap", elapsed=elapsed)
    return True


def _resolve_cli_person(s, ent, person_id: str | None) -> tuple[dict | None, str | None]:
    """R-023：CLI --person 校验——不在 {主}∪also_person_ids → (None, 错误文本)；合法 → 有效主体。"""
    if not person_id:
        return ent, None
    allowed = C.allowed_person_ids(s, ent)
    if person_id not in allowed:
        return None, (f"自然人 {person_id} 未挂在主体 {ent['entity_id']}"
                      f"（允许：{'、'.join(allowed) or '（无）'}）")
    return C.effective_entity(s, ent, person_id), None


def _outside_window_gate(args, s, cmd_name: str) -> int | None:
    """R-021：CLI 会碰税局的命令（login/items scan/alive）窗外守门。

    窗内返回 None 照常；窗外无 --outside-window → 打印并返回 rc=2（不碰浏览器）；
    有 → WARNING + held 事件（reason=cli-outside-window）后返回 None 照常。"""
    from bot import login_window as LW
    from bot import session_events as SE
    if LW.in_login_window(settings=s):
        return None
    if getattr(args, "outside_window", False):
        import logging as _lg
        _lg.getLogger(__name__).warning(
            "%s 在登录时间窗外执行（--outside-window 维护验证）", cmd_name)
        SE.append(s, "held",
                  entity_id=getattr(args, "entity", None)
                  or getattr(args, "entity_id", "") or "",
                  reason="cli-outside-window")
        return None
    st = LW.window_state(settings=s)
    print(f"  [!] 当前在登录时间窗外（{st['start']}–{st['end']}，工作日）；"
          f"不碰税局。维护验证请加 --outside-window（下一窗口 {st['next_start'].strftime('%m-%d %H:%M')}）")
    return 2


def cmd_login(args) -> int:
    import time as _time
    # W-CAP14 ④：login 子进程的 INFO（captcha_click/feishu_code 步骤）上屏——
    # 之前 root logger 无 handler，log.info 全吞，日志只有 WARNING 裸格式
    import logging as _logging
    import sys as _sys
    if not _logging.getLogger().handlers:
        _logging.basicConfig(level=_logging.INFO, stream=_sys.stdout,
                             format="%(asctime)s %(levelname)s %(name)s %(message)s")
    _t0 = _time.time()
    s, led = _ledger_and_settings(args)
    # R-021：窗外守门（--outside-window 例外；rc=2 不构造 TaxSession 不碰浏览器）
    rc = _outside_window_gate(args, s, "login")
    if rc is not None:
        _write_login_result(args, False, "outside_login_window",
                            elapsed=_time.time() - _t0)
        return rc
    from bot import secrets as S
    from bot.tax_session import LoginError, TaxSession
    try:
        ent = C.get_entity(s, args.entity)
    except Exception as e:  # noqa: BLE001
        _write_login_result(args, False, f"{type(e).__name__}: {e}",
                            elapsed=_time.time() - _t0)
        raise
    # R-023：--person 选登录自然人（缺省主自然人；不在名单 rc=2 不碰浏览器）
    ent, perr = _resolve_cli_person(s, ent, getattr(args, "person", None))
    if perr is not None:
        _write_login_result(args, False, perr, elapsed=_time.time() - _t0)
        _fail(perr)
        return 2
    # W-HUMAN1：--assist 人工辅助点选测试（开关未开 rc=2 不碰浏览器）
    if getattr(args, "assist", False) and not bool((s.get("tax") or {}).get("captcha_human_assist")):
        msg = "先开 tax.captcha_human_assist（并配 captcha_human_assist_open_ids）再用 --assist"
        _write_login_result(args, False, msg, elapsed=_time.time() - _t0)
        _fail(msg)
        return 2
    print(f"主体 {ent['entity_id']}（{ent['name']}）登录自然人={ent.get('person_id')} "
          f"profile={C.profile_dir(s, ent['entity_id'])}"
          + ("（人工辅助点选测试模式）" if getattr(args, "assist", False) else ""))
    try:
        with TaxSession(s, ent) as sess:
            if getattr(args, "assist", False):
                # W-HUMAN1 v3：CLI 演练 → FileAsker（读 assist_ws_listen.py 落的本地 jsonl；
                # 长连接子进程由 Chief WMI 分离启动。历史消息接口同步延迟 >8 分钟，弃用）
                from bot import captcha_human as CH
                from bot.feishu_client import FeishuClient
                tax = s.get("tax") or {}
                sess._captcha_assist_ask = CH.FileAsker(
                    FeishuClient(s),
                    [str(x) for x in (tax.get("captcha_human_assist_open_ids") or [])],
                    C.data_dir(s) / "run" / "assist_replies.jsonl").ask
            # W-CAP22 4b 小补（Chief 17:30 F4）：on_demand 走 ensure_session（在线身份≠请求主体
            # 会先退出再按请求主体登录）；persistent 在线但身份 ≠ 请求主体 → 报错退出，
            # 绝不把别人的会话当「already logged in」
            mode = str((s.get("tax") or {}).get("session_mode") or "persistent")
            if mode == "on_demand":
                r = sess.ensure_session(_code_provider(args, s))
            else:
                r = sess.ensure_logged_in(_code_provider(args, s))
                if r.ok:
                    reader = getattr(sess, "_read_current_entity_id", None)  # 替身会话可能没有
                    cur = reader() if reader else None
                    if cur is not None and cur != ent["entity_id"]:
                        from bot.tax_session import LoginResult
                        r = LoginResult(ok=False, steps=list(r.steps),
                                        reason=(f"在线登录身份是 {cur}，不是请求主体 {ent['entity_id']}；"
                                                f"persistent 模式不自动顶号——请先 `runner.py logout {ent['entity_id']}` "
                                                f"或改 tax.session_mode=on_demand"))
    except (S.SecretError, LoginError) as e:
        _write_login_result(args, False, str(e), None, elapsed=_time.time() - _t0)
        _fail(str(e)); return 1
    except Exception as e:   # W-XXX：路 C 自检失败（FeishuCodeError）等，干净报错不堆栈
        from bot.feishu_code import FeishuCodeError
        if isinstance(e, FeishuCodeError):
            _write_login_result(args, False, f"login 前置自检失败: {e}",
                                None, elapsed=_time.time() - _t0)
            _fail(f"login 前置自检失败: {e}"); return 1
        raise
    for st in r.steps:
        print(f"  · {st}")
    # W-HUMAN1：人工辅助点选通过 → 已在 _assist_stop 内 abort_login；打印并 rc=0
    if getattr(r, "assist_stopped", False):
        print("  [OK] 点选通过，已停在短信步之前并退出登录（本次测试不发验证码）")
        _img = getattr(r, "captcha_assist_image", None)
        if _img:
            print(f"  说明图: {_img}")
        _write_login_result(args, False, r.reason or "", list(r.steps),
                            _time.time() - _t0)
        return 0
    # R-022：小时额度命中 → rc=2（无绕过参数；result-json 已带 reason）
    if _cap_denied_exit(args, r, s, ent, "login", elapsed=_time.time() - _t0):
        return 2
    if r.ok:
        # W-KEEP1：登录成功落 logged_in → 记 login_at（保活探测 INFO 对账用）
        from bot import login_state as LS
        LS.record(s, ent["entity_id"], "login_at")
    if r.screenshot:
        print(f"  截图: {r.screenshot}")
    if args.keep_open and r.ok:
        print("  已登录。回车关闭浏览器…")
        try:
            input()
        except EOFError:
            pass
    (_ok if r.ok else _fail)(f"login {'成功' if r.ok else '失败'}: {r.reason}")
    # W-CAP22 步骤 6：CLI 登录也留事件（reason=cli-login，带 request_id 前缀不计成功率口径内？
    # 架构师口径：人工命令各记三类，带 request_id 字段值写 cli-login 标识）
    from bot import session_events as SE
    SE.append(s, "login_ok" if r.ok else "login_fail",
              entity_id=ent["entity_id"],
              person_id=str(ent.get("person_id") or ""),
              request_id="cli-login", reason=r.reason or ("ok" if r.ok else ""),
              elapsed_sec=_time.time() - _t0)
    _write_login_result(args, bool(r.ok), r.reason or "", list(r.steps),
                        _time.time() - _t0)
    return 0 if r.ok else 1


def cmd_logout(args) -> int:
    """W-CAP22 步骤 2：人工/验收退出某主体（收尾保留会话、验收、异常兜底用）。"""
    import logging as _logging
    import sys as _sys
    if not _logging.getLogger().handlers:
        _logging.basicConfig(level=_logging.INFO, stream=_sys.stdout,
                             format="%(asctime)s %(levelname)s %(name)s %(message)s")
    s = C.load_settings(args.settings)
    ent = C.get_entity(s, args.entity)
    from bot.tax_session import LogoutFailed, TaxSession
    print(f"主体 {ent['entity_id']}（{ent['name']}）profile={C.profile_dir(s, ent['entity_id'])}")
    try:
        with TaxSession(s, ent) as sess:
            sess.logout()
    except LogoutFailed as e:
        from bot import session_events as SE
        SE.append(s, "logout_fail", entity_id=ent["entity_id"],
                  person_id=str(ent.get("person_id") or ""),
                  request_id="cli-logout", reason=str(e))
        _fail(f"logout 失败: {e}" + (f"（截图: {e.screenshot}）" if e.screenshot else ""))
        return 1
    from bot import session_events as SE
    SE.append(s, "logout_ok", entity_id=ent["entity_id"],
              person_id=str(ent.get("person_id") or ""), request_id="cli-logout",
              reason="cli-logout")
    _ok(f"logout 成功: {ent['entity_id']} 已退出并复核未登录")
    return 0


def cmd_health(args) -> int:
    """W-CAP22 步骤 6：只读健康检查（设计 §5，不碰浏览器，秒级）。rc=1 表示有 ⚠️ 告警。"""
    import json as _json
    s = C.load_settings(args.settings)
    from bot import session_events as SE
    summary = SE.summarize(s)
    if args.json:
        print(_json.dumps(summary, ensure_ascii=False, indent=1))
    else:
        print("== 在途单 ==")
        for r in summary["inflight"]:
            print(f"  {r['request_id']}  {r['status']}  {r['entity_id']}")
        if not summary["inflight"]:
            print("  （无）")
        ll = summary["last_login"]
        print("== 最近一次登录 ==")
        if ll:
            print(f"  {ll.get('ts')}  {ll.get('kind')}  {ll.get('entity_id')}  "
                  f"原因={ll.get('reason')}  耗时={ll.get('elapsed_sec')}s")
        else:
            print("  （无记录）")
        print(f"== 24h 登录成功率 ==  {summary['login_24h']['ok']}/{summary['login_24h']['samples']}"
              f"（{summary['login_24h']['rate'] if summary['login_24h']['rate'] is not None else 'n/a'}），"
              f"平均 {summary['login_24h']['avg_sec']}s")
        li = summary["last_issue"]
        print("== 最近一次开票 ==")
        if li:
            print(f"  {li.get('ts')}  {li.get('kind')}  {li.get('request_id')}  {li.get('reason')}")
        else:
            print("  （无记录）")
        # R-021：窗外挂起（不进告警，rc 不变）
        from bot import login_window as LW
        held = [r for r in summary["inflight"]
                if r["status"] == "waiting_login"]
        # 在途单不含台账字段明细；从 ledger 取 hold_reason 统计
        from bot.ledger import Ledger as _Led
        _led = _Led(C.ledger_path(s))
        held_n = sum(1 for r in held
                     if (_led.get(r["request_id"]) or {}).get("hold_reason")
                     == "outside_login_window")
        if held_n:
            nw = LW.window_state(settings=s)
            print(f"== 窗外挂起 ==  {held_n} 张（非工作时间自动续跑；下一窗口 "
                  f"{nw['next_start'].strftime('%m-%d %H:%M')}）——不算告警")
        # R-022：额度用量与额度挂起（不进告警，rc 不变）
        lcap = summary.get("login_cap") or {}
        if lcap:
            print("== 登录额度（近 60 分钟，每人）==")
            for pid, st in sorted(lcap.items()):
                print(f"  {pid}  已用 {st['used']}/{st['max']}"
                      + (f"，{st['resume_at'][:16].replace('T', ' ')} 空出名额" if st["used"] >= st["max"] else ""))
        cap_held = int(summary.get("cap_held") or 0)
        if cap_held:
            print(f"== 额度挂起 ==  {cap_held} 张（名额空出自动续跑）——不算告警")
        if summary["alerts"]:
            print("== 告警 ==")
            for a in summary["alerts"]:
                print(f"  ⚠️ {a}")
        else:
            print("== 告警 ==  无")
    return 1 if summary["alerts"] else 0


def cmd_alive(args) -> int:
    """D-R6-5：可复用登录态探测（探针收敛，替代一次性脚本）。

    与 keepalive 的 probe_alive 完全同一逻辑（CDP 附着=独立临时标签页点「登录」判双落点，
    非 CDP=is_logged_in）；只读，不重登、不填账密。
    输出 在线 / 掉线 / 无法判断: <原因>，rc 0 / 1 / 2。
    """
    s = C.load_settings(args.settings)
    # R-021：窗外守门（alive 附着浏览器开临时页也算碰税局；--outside-window 例外）
    rc = _outside_window_gate(args, s, "alive")
    if rc is not None:
        return rc
    ent = C.get_entity(s, args.entity)
    from bot.listener import InvoiceBot
    bot = InvoiceBot(s, dry_run=True)
    try:
        alive = bot.probe_alive(args.entity)
    except Exception as e:  # noqa: BLE001
        _fail(f"无法判断: {type(e).__name__}: {e}")
        return 2
    if alive is True:
        # R-023：末行显示当前操作自然人（读不到=未知，不影响 rc）
        op = None
        try:
            from bot.tax_session import TaxSession
            with TaxSession(s, ent) as sess:
                op = sess._current_person_id()
        except Exception:  # noqa: BLE001
            op = None
        _ok(f"{ent['entity_id']}（{ent['name']}）在线，当前操作人：{op or '未知'}")
        return 0
    if alive is False:
        # W-CAP22 步骤 6：按需登录模式下「未登录」是空闲常态，不再叫「掉线」；rc 语义不变
        _fail(f"{ent['entity_id']}（{ent['name']}）未登录（按需登录模式下空闲属正常；"
              f"persistent 模式即掉线）")
        return 1
    _fail(f"{ent['entity_id']}（{ent['name']}）无法判断（浏览器不可达 / 页面异常 / 探测超时，不代表掉线）")
    return 2


def cmd_probe_report(args) -> int:
    """W-PROBE-REPORT：解析 listener .err 日志 → 保活探测收线数据表（挂机实验收线用）。

    输出：探测总数、三态计数、间隔 min–max、首末「在线」、首条「掉线」落点、
    「跳过」行数、间隔空洞（>330s）。纯日志解析，不碰浏览器、不发请求。
    """
    p = Path(args.err_file)
    if not p.exists():
        _fail(f"日志文件不存在: {p}")
        return 2
    from bot.listener import parse_probe_log
    d = parse_probe_log(p.read_text(encoding="utf-8", errors="replace"))
    print(f"探测总数: {d['total']}")
    for k, v in sorted(d["states"].items()):
        print(f"  {k}: {v}")
    if d["interval_min"] is not None:
        print(f"间隔: {d['interval_min']:.0f}–{d['interval_max']:.0f}s")
    print(f"首条在线: {d['first_online']}" if d["first_online"] else "无在线行")
    print(f"末条在线: {d['last_online']}" if d["last_online"] else "无在线行")
    print(f"首条掉线: {d['first_offline']}" if d["first_offline"] else "无掉线行")
    print(f"跳过行: {d['skip_lines']}")
    for g in d["gaps"]:
        print(f"间隔空洞: {g[0]} → {g[1]}（{g[2]}s）")
    return 0


def _wait_file(path: str, timeout_s: int, prompt: str) -> bool:
    """等人把某个文件建出来（非交互场景的"回车"）；TTY 下也接受回车。"""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.unlink(missing_ok=True)
    print(f"  ➤ {prompt}\n     完成后创建标记文件继续（或终端回车）: {p}")
    if sys.stdin.isatty():
        try:
            input()
            return True
        except EOFError:
            pass
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if p.exists():
            return True
        time.sleep(2)
    print(f"  [!] 等待超时 {timeout_s}s：{p} 未出现")
    return False


# 蓝字票面勘察站点：名称（用作导出文件名）+ 给人看的到位提示
BLUE_CHECKPOINTS = [
    ("invoice-kind", "点【立即开票】，在弹出的'票类选择'窗口停住（先不要点确定）"),
    ("special-form", "票类选【专用发票】→ 确定，停在专票空白票面（购买方有 地址电话/开户行 账号）"),
    ("general-form", "返回票类选择改【普通发票】→ 确定，停在普票空白票面"),
    ("specific-business", "在明细区展开'特定业务'下拉（若开 货物运输服务/建筑服务 等就选中它，让额外字段全部显示）"),
    ("buyer-dialog", "点购买方名称输入框旁的'客户信息查询'（若有），停在查询弹窗"),
    ("item-dialog", "点明细'项目名称'的查询/选择入口，停在'项目信息维护库'弹窗"),
]


def _checkpoint(next_flag: Path, done_flag: Path, timeout_s: int, hint: str) -> str:
    """多站点勘察的"到位确认"。返回 export|skip|stop|timeout。
    TTY：回车=导出，s=跳过，q=结束；stdin 关闭/EOF → **stop**（D-CDP-4：后台/受限
    环境下 input() 立即 EOF，若当"回车"处理会六站各导一份当前页垃圾——每站内容相同
    且都没到位）；非 TTY：等 next_flag（导出）或 done_flag（结束），超时 timeout_s。"""
    for p in (next_flag, done_flag):
        Path(p).unlink(missing_ok=True)
    print(f"  ➤ {hint}")
    if sys.stdin.isatty():
        try:
            ans = input("     到位后回车导出（s=跳过 q=结束）> ").strip().lower()
        except EOFError:
            # stdin 关闭（后台任务/受限 shell）：没有人能"到位"，导出只会产出
            # N 份相同的当前页，所以直接停而不是当"回车=导出"。
            print("  [--] stdin 已关闭（无交互终端），勘察站点循环停止")
            return "stop"
        return {"s": "skip", "q": "stop"}.get(ans, "export")
    print(f"     到位后创建标记文件继续: {next_flag}（结束: {done_flag}）")
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if Path(done_flag).exists():
            Path(done_flag).unlink(missing_ok=True)
            return "stop"
        if Path(next_flag).exists():
            Path(next_flag).unlink(missing_ok=True)
            return "export"
        time.sleep(2)
    print(f"  [!] 等待超时 {timeout_s}s：{next_flag} 未出现")
    return "timeout"


def _wait_logged_in(sess, entity, timeout_s: int) -> bool:
    """人工在可见窗口登录：轮询登录态（门户域 + 无'登录'入口 + 页面已渲染），无需回车。"""
    print(f"  ➤ 请在浏览器窗口手动完成登录（主体 {entity['name']}：账密 + 短信/人脸）。检测到登录成功后自动继续（无需回车）…")
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            if sess.is_logged_in():
                # 连续两次一致才认定，避开跳转瞬态
                time.sleep(2)
                if sess.is_logged_in():
                    return True
        except Exception:  # noqa: BLE001
            pass
        time.sleep(2)
    print(f"  [!] {timeout_s}s 内未检测到登录态")
    return False


def _manual_login(sess, entity, timeout_s: int) -> bool:
    sess.goto_portal()
    sess.dismiss_notice()
    if sess.is_logged_in():
        return True
    try:
        sess._login_entry().first.click(timeout=8000)
        sess.page.wait_for_load_state("domcontentloaded")
    except Exception:  # noqa: BLE001
        pass
    if not _wait_logged_in(sess, entity, timeout_s):
        print("  [!] 未检测到登录态。若你确认已登录，可创建标记文件继续。")
        return False
    return True


def _scan_provider(args, s):
    """items scan 的取码工厂（W-CAP22 补，23:11 真机）：on_demand 冷登录需要短信码
    接力——缺省走 feishu 取码群（CLI 无 TTY，Terminal 兜底必失败「no provider」）；
    显式 --code-source / --code-file 优先。persistent 分支不进登录、不取码。"""
    args.entity = args.entity_id          # _code_provider 按主体（自然人）过滤取码群
    if getattr(args, "code_source", None) or getattr(args, "code_file", None):
        return _code_provider(args, s)
    args.code_source = "feishu"
    return _code_provider(args, s)


def _code_provider(args, s):
    """验证码来源工厂。--code-source feishu（W-XXX 路 C）读「验证码接收中心」群；
    与 --code-file 并存时先到先用。feishu 在此自检（token/读群失败直接退出，
    不进登录页——别让人白点一次验证码）。"""
    from bot.code_relay import FileCodeProvider, TerminalCodeProvider, FirstCodeProvider
    timeout = int(s["tax"]["sms_code_timeout_sec"])
    source = getattr(args, "code_source", None) or "auto"
    providers = []
    cf = getattr(args, "code_file", None)
    if cf and source != "feishu":
        providers.append(FileCodeProvider(cf, timeout_sec=timeout))
    if source == "feishu":
        from bot.feishu_code import build_provider
        # W-CAP22 步骤 4a：取码工厂抽到 bot/feishu_code.py 共用（listener 同款）：
        # 按主体（自然人）取群 + 发码机器人过滤；未指明主体的旧流程不过滤（None）；
        # 指明了主体但没登记 → check() 自检失败抛 FeishuCodeError，不进登录页
        ent = None
        if getattr(args, "entity", None):
            ent = C.get_entity(s, args.entity)
        providers.append(build_provider(s, ent, check=True))
    if not providers:
        return TerminalCodeProvider()
    if len(providers) == 1:
        return providers[0]   # 单路不包壳（旧守门断言 isinstance FileCodeProvider）
    return FirstCodeProvider(providers)


def _require_logged(sess, logged: bool, page: str) -> bool:
    if logged:
        return True
    if page == "home":          # 首页不需要登录态
        return True
    _fail(f"未登录，{page} 页面需要登录态。请在弹出的窗口完成登录后重跑，或用 --code-file 接力短信码。")
    return False


def cmd_scout(args) -> int:
    s, led = _ledger_and_settings(args)
    from bot import secrets as S
    from bot.tax_blue import _soft_networkidle, goto_blue_entry  # noqa: F401  goto_blue_entry 备用（首页快速链接路径），scout blue 已改直开
    from bot.tax_session import LoginError, TaxSession
    ent = C.get_entity(s, args.entity)
    C.ensure_dirs(s)
    wt = getattr(args, "wait_timeout", None) or int(s["tax"].get("manual_wait_timeout_sec", 900))
    with TaxSession(s, ent) as sess:
        logged = False
        if not args.manual:
            try:
                r = sess.ensure_logged_in(_code_provider(args, s))
                for st in r.steps:
                    print(f"  · {st}")
                if r.screenshot:
                    print(f"  截图: {r.screenshot}")
                logged = r.ok
                if not r.ok:
                    _fail(f"自动登录未成功: {r.reason} → 转人工登录")
            except (S.SecretError, LoginError) as e:
                print(f"  [--] 跳过自动登录: {e}")
        if not logged and not _manual_login(sess, ent, wt):
            if not _require_logged(sess, False, args.page):
                return 1
        _ok("进入勘察模式")
        out = None
        if args.page == "home":
            out = sess.scout("home")
        elif args.page == "blue":
            try:
                sess.dismiss_notice()
                # D-CDP-3：/loginb/ 登录后首页**没有**「蓝字发票开具」快速链接
                # （goto_blue_entry 走首页快速链接 → 15s 超时）。改为直开 makeout_url
                # （入口卡片页，与 open_makeout_page 的 goto 步骤一致）。
                blue_sel = C.load_selectors(s, "blue_issue")
                entry_url = blue_sel["entry"]["makeout_url"]

                def _goto_blue_entry_direct(p):
                    p.goto(entry_url, wait_until="domcontentloaded")
                    _soft_networkidle(p)

                out = sess.scout("blue-entry", navigate=_goto_blue_entry_direct)
            except Exception as e:  # noqa: BLE001
                out = sess.scout("blue-entry-failed")
                _fail(f"打开蓝字开票入口页失败: {type(e).__name__}: {e}（已导出当前页 {out['png']}）")
                return 1
            print(f"  [OK] 入口页已导出: {out['html']}")
            # 票面多站点留档：每个站点等人工到位（TTY 回车=导出 / 输入 s=跳过 / 输入 q=结束；非 TTY 等 .next/.done 标记）
            for idx, (cname, hint) in enumerate(BLUE_CHECKPOINTS, 1):
                act = _checkpoint(C.scout_dir(s) / "blue.next", C.scout_dir(s) / "blue.done", wt, f"[{idx}/{len(BLUE_CHECKPOINTS)}] {hint}")
                if act == "stop" or act == "timeout":
                    if act == "timeout":
                        return 1
                    break
                if act == "skip":
                    print(f"  [--] 跳过 {cname}"); continue
                o = sess.scout(f"blue-{idx}-{cname}")
                print(f"  [OK] {cname} 已导出: {o['html']}（{o['controls']} 个可见控件）")
                out = o
        elif args.page == "red":
            if not _wait_file(args.wait_file or C.scout_dir(s) / "red-entry.continue", wt,
                              "请在浏览器里手动进入 红字发票开具 页面"):
                return 1
            out = sess.scout("red-entry")
        else:
            _fail(f"未知页面 {args.page}"); return 2
        if args.keep_open:
            _wait_file(args.wait_file or C.scout_dir(s) / "close.continue", wt, "导出完成。查看完页面后")
        if out:
            print(f"  [OK] 导出 {out['url']}\n       html={out['html']}\n       png ={out['png']}\n       dom ={out['dom']}（{out['controls']} 个可见控件）")
        # 顺便在当前页校验 login.json 选择器
        rep = sess.probe_login_selectors()
        miss = [(k, sel) for k, sel, v, n in rep if v and n == 0]
        print(f"  login.json 已核验选择器: {len(rep)-len(miss)}/{len(rep)} 命中" + (f"；当前页未命中 {len(miss)} 项（正常，若已离开登录页）" if miss else ""))
        if args.keep_open:
            print("  回车关闭浏览器…")
            try:
                input()
            except EOFError:
                pass
        return 0


def cmd_run(args) -> int:
    s, led = _ledger_and_settings(args)
    from bot.tax_blue import ScoutRequired, run_blue_invoice
    target = args.target
    p = Path(target)
    if p.suffix.lower() == ".json" and p.exists():
        try:
            rec = load_inbox_file(p, s)
            if args.entity:
                rec["entity_id"] = C.get_entity(s, args.entity)["entity_id"]
        except ParseError as e:
            for x in e.errors:
                _fail(x)
            return 2
        rec["source"] = "manual_json"; rec["source_file"] = str(p)
        rec = led.create(rec); rec = led.transition(rec["request_id"], "parsed")
        if args.auto_confirm:
            rec = led.transition(rec["request_id"], "confirmed", note="auto-confirmed by --auto-confirm")
        else:
            print(f"  [OK] 已入库 {rec['request_id']} (parsed)。财务确认后执行: python runner.py confirm {rec['request_id']}")
            return 0
        rid = rec["request_id"]
    else:
        rid = target
        if led.get(rid) is None:
            _fail("找不到 request_id 也不是 json 文件"); return 2
        # 评审 §1.2(4)：dry-run 不再静默把 parsed 转 confirmed；显式 --auto-confirm 才自动确认
    try:
        # R2-1 缺陷3：登录态关窗即丢（实测），run 遇短信步骤也需要接力通道。
        # 复用 _code_provider 工厂：--code-file 给了走文件接力，否则终端索取（与 login 一致）。
        rec = run_blue_invoice(s, led, rid, dry_run=args.dry_run,
                               code_provider=_code_provider(args, s),
                               auto_confirm=bool(args.auto_confirm))
    except ScoutRequired as e:
        print(f"  [--] {e}"); return 3
    except Exception as e:  # noqa: BLE001
        _fail(f"{type(e).__name__}: {e}")
        if args.trace:
            traceback.print_exc()
        return 1
    print(f"  状态: {rec['status']}" + (f"  发票号: {rec.get('invoice_no')}" if rec.get("invoice_no") else "") + (f"  错误: {rec.get('error')}" if rec.get("error") else ""))
    return 0 if rec["status"] in ("filled", "issued", "delivered") else 1


def cmd_deliver(args) -> int:
    """W-CAP9 补交付：issued 未 delivered 的单 → 在浏览器当前成功页点「发票下载PDF」
    下载 → 发到申请所在群 → 台账 delivered。

    不导航不盲点：页面必须已显示「发票下载PDF」（成功页或全量发票查询结果页）；
    没有则留 DOM（data/scout/dumps）后退出，请人工先打开该票页面再重跑。
    选择器 verified:false（W-CAP9 整页布局 18:32 截图核实，DOM 待首跑留档）。"""
    s, led = _ledger_and_settings(args)
    rec = led.get(args.request_id)
    if not rec:
        _fail(f"找不到 {args.request_id}"); return 2
    if rec["status"] != "issued":
        _fail(f"状态 {rec['status']} 不是 issued（只有已开票未交付的单需要 deliver）"); return 2
    inv = rec.get("invoice_no")
    if not inv:
        _fail("记录里没有发票号码：先 `resolve <id> --issued <发票号>` 补号"); return 2
    ent = C.get_entity(s, rec.get("entity_id"))
    from bot.tax_session import TaxSession
    from bot.tax_blue import _dump_once, _SUBMIT_RESULT_DUMP_JS, download_invoice_files
    from bot.config import load_selectors
    blue = load_selectors(s, "blue_issue")
    files: dict = {}
    with TaxSession(s, ent) as sess:
        # 复审建议 b：只读遍历 ctx.pages，取 body 含「发票下载PDF」的税局页（不碰工作页）
        pages = list(getattr(sess.ctx, "pages", []) or [])
        target = None
        for p in pages:
            try:
                if "发票下载PDF" in p.inner_text("body"):
                    target = p
                    break
            except Exception:  # noqa: BLE001
                continue
        if target is None:
            _dump_once(sess.page, "deliver-page", _SUBMIT_RESULT_DUMP_JS, None, s)
            _fail("所有标签页都没有「发票下载PDF」。请人工在 Edge 打开这张票的成功页或查询结果页后重跑"
                  "（DOM 已留档 data/scout/dumps/）。"); return 3
        sess.page = target   # download_invoice_files 走 sess.page
        files = download_invoice_files(sess, blue, s, inv)
    pdf = files.get("pdf")
    if not pdf:
        _fail(f"PDF 下载失败：{files.get('pdf_error') or files}"); return 3
    # W-CAP16 ②：XML 下载完 → 解析开票人/税收分类补台账（人工 resolve 没文件留空，这里补）
    extra: dict = {}
    xml_path = files.get("xml")
    if xml_path:
        from bot.invoice_xml import parse_invoice_xml, ledger_fields
        parsed = parse_invoice_xml(xml_path)
        if parsed:
            extra = ledger_fields(parsed, rec)
    chat_id = rec.get("chat_id")
    if chat_id and bool(s.get("deliver", {}).get("feishu_reply_pdf", True)):
        from bot.feishu_client import FeishuClient
        client = FeishuClient(s)
        text = ("✅ 开票成功 %s\n发票号码：%s\n价税合计：%s\n（补交付 deliver）" %
                (args.request_id, inv, rec.get("total_with_tax")))
        client.send_text(chat_id, text)
        key = client.upload_file(pdf, file_type="pdf")
        client.send_file(chat_id, key)
    rec = led.transition(args.request_id, "delivered", delivery_method="pdf_download",
                         delivered_at=__import__("bot.ledger", fromlist=["now_iso"]).now_iso(),
                         **extra,
                         files=files, note=f"deliver 补交付 {Path(pdf).name}")
    try:
        from bot.feishu_client import FeishuClient
        from bot.bitable_sync import BitableSync
        BitableSync(FeishuClient(s), led, s).sync(rec, pdf=pdf)
    except Exception as e:  # noqa: BLE001
        print(f"  [WARN] 多维表同步失败: {type(e).__name__}: {e}")
    print(f"  [OK] {args.request_id} 已交付：{pdf}")
    return 0


def cmd_listen(args) -> int:
    """飞书长连接：群 @机器人 / 私聊 → 解析 → 确认 → 自动开票 → 回结果。"""
    # D-R6-3：此前无 logging 配置，bot.* 的 INFO 全被丢弃（listener 等于盲跑）。
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # lark SDK logger 名是 "Lark"（lark_oapi/core/log.py:4），自带 stdout handler（:5-7）；
    # 掐断向 root 的传播即可去掉重复行，SDK 的 [Lark] 连接行（ws/client.py:230 connected）保留。
    logging.getLogger("Lark").propagate = False
    s = C.load_settings(args.settings)
    from bot.listener import InvoiceBot
    bot = InvoiceBot(s, dry_run=args.dry_run)
    try:
        bot.run()
    except KeyboardInterrupt:
        print("\n[listen] 已停止")
    return 0


def cmd_bitable_dispatch(args) -> int:
    """bitable 子入口：sync/test 走原 cmd_bitable，check/rederive 各自处理。"""
    if args.action == "check":
        return cmd_bitable_check(args)
    if args.action == "rederive":
        return cmd_bitable_rederive(args)
    if args.action == "provision":
        return cmd_bitable_provision(args)
    return cmd_bitable(args)


def cmd_bitable_provision(args) -> int:
    """W-CAP21 ②：bitable provision [--dry-run 默认] [--apply] [--new-table 表名]。
    规划/应用多维表结构；默认 dry-run 只读。正式表 --apply 由 Chief 执行。"""
    from bot.bitable_provision import run as provision_run
    from bot.feishu_client import FeishuClient
    s = C.load_settings(args.settings)
    client = FeishuClient(s)
    dry = not getattr(args, "apply", False)
    if dry:
        print("  [—] dry-run（只读）；确认后加 --apply 执行")
    return provision_run(client, s, dry_run=dry, new_table=args.new_table)


def cmd_bitable(args) -> int:
    s = C.load_settings(args.settings)
    from bot.bitable_sync import (BitableSync, find_orphans as BS_find_orphans,
                                  delete_orphans as BS_delete_orphans, sync_all)
    from bot.feishu_client import FeishuClient
    client = FeishuClient(s)
    if args.action == "test":
        from bot.feishu_client import FeishuError
        try:
            tok = client.token()
            print(f"  tenant_access_token: 获取成功（{tok[:6]}…）")
            info = client.get("/bot/v3/info")
            print(f"  机器人: {info.get('bot_name')}  open_id={info.get('open_id')}")
            try:
                fields = client.bitable_fields()
                print(f"  多维表字段 {len(fields)} 个: " + ", ".join(f.get("field_name", "") for f in fields))
            except Exception as e:  # noqa: BLE001
                # v1 起字段列表一般可读；仍失败不挡写路径——字段形状由 bitable_sync 按模板兜底
                print(f"  [WARN] 列字段读取失败（{type(e).__name__}），跳过；字段形状按 config/bitable_fields.json 模板兜底")
            # W-CAP21 步骤 1：默认不再往正式表写 TEST 行（台账只留真实开票记录）。
            # 要验写路径加 --write-probe：写一行 TEST 立即自删。
            if getattr(args, "write_probe", False):
                rid = client.bitable_upsert({"申请单号": f"TEST-{time.strftime('%H%M%S')}", "状态": "待确认",
                                             "错误信息": "runner.py bitable test --write-probe 写入，可删除"})
                print(f"  写入测试记录 record_id={rid} ✓")
                try:
                    client.bitable_delete_records([rid])
                    print(f"  已自删 {rid} ✓")
                except Exception as e:  # noqa: BLE001
                    print(f"  [WARN] 自删失败（残留 {rid}，可清：bitable sync --prune-orphans --prefix TEST- --delete）: {e}")
            else:
                print("  [—] 未写测试行（默认；加 --write-probe 验写路径）")
            return 0
        except FeishuError as e:
            print(f"  [FAIL] {e}")
            print("  → 应用权限未开通或版本未发布：到 open.feishu.cn/app/%s/auth 开通 bitable:app 并发布后重试" % s["feishu"]["app_id"])
            return 1
    ledger = Ledger(C.ledger_path(s))
    if getattr(args, "prune_orphans", False):
        # W-CAP21 ①c：孤儿行模式（替代全量 sync）：默认只报告；--delete 才删；
        # 有发票号的孤儿视为本地疑似误删，永不删。--prefix 可重复（默认 INV）。
        prefixes = getattr(args, "prefix", None) or ["INV"]
        orphans: list = []
        protected: list = []
        scanned = 0
        for prefix in prefixes:
            o_, p_, s_ = BS_find_orphans(ledger, client, prefix=prefix)
            orphans.extend(o_)
            protected.extend(p_)
            scanned += s_
        print(f"  表内 {'/'.join(prefixes)}-* 行 {scanned} 条，孤儿 {len(orphans)}，疑似误删 {len(protected)}")
        for p_ in protected:
            print(f"  [!!] {p_['request_id']} 有发票号码 {p_['invoice_no']} 但本地没有——疑似本地误删，拒绝删除，请人工核对")
        for o_ in orphans:
            print(f"  - 孤儿: {o_['request_id']}  record_id={o_['record_id']}  发票号={o_['invoice_no'] or '—'}")
        if not getattr(args, "delete", False):
            print("  [—] 默认只报告不删；确认后加 --delete 执行（历史 TEST 行可用 --prefix TEST- 指定）")
            return 0
        if protected:
            print("  [WARN] 存在疑似误删行，--delete 只删无发票号的孤儿")
        deleted, failed = BS_delete_orphans(client, orphans)
        print(f"  ✓ 已删 {len(deleted)} 行" + (f"；失败 {len(failed)}" if failed else ""))
        for f_ in failed:
            print(f"  [WARN] 删除失败: {f_}")
        return 0
    n = sync_all(ledger, client, s)
    print(f"  已同步 {n} 条到多维表")
    return 0


def _norm_check(value) -> str:
    """表值归一成可比文本（④ 只读核对）：人员数组→open_id 串、单选→文本、
    附件→文件名串、时间戳→ISO、其余 str。type=text 段用 "" 连接（多段文本
    如「带链接的文本」拆段后拼接，用 "," 会误报）。"""
    if value is None:
        return ""
    if isinstance(value, list):
        if value and isinstance(value[0], dict):
            if all(set(item.keys()) <= {"type", "text", "link"} for item in value) \
                    and any(item.get("type") == "text" for item in value):
                return "".join(str(item.get("text") or "") for item in value
                               if item.get("type") == "text")
            keys = ("id", "name", "text", "file_token")
            vals = [str(next((v for k in keys if (v := item.get(k))), "")) for item in value]
            return ",".join(v for v in vals if v)
        return ",".join(str(v) for v in value)
    if isinstance(value, dict):
        return str(value.get("link") or value.get("text") or value)
    return str(value)


def _equal_check(want, have) -> bool:
    """比对口径（W-CAP18 顺带定稿版，架构师 10:01 稿）：
    ① 数值比须**至少一边是 int/float 真数值类型**且两边 float() 可转——表里回读
    字符串 "0"/"4093.81" 与本地数值走数值比；**两边都是字符串一律文本比**（20 位
    票号超 double 精度）；bool 不落数值比；
    ② 时间戳容差在 float 转换之后判：两边都 >1e12 且都是整数值（含数字字符串）
    用 ±2000ms，其余数值 1e-6；③ 其余文本比。"""
    if isinstance(want, bool) or isinstance(have, bool):
        return _norm_check(want).strip() == _norm_check(have).strip()
    numeric_side = isinstance(want, (int, float)) or isinstance(have, (int, float))
    if numeric_side:
        try:
            a, b = float(want), float(have)
        except (TypeError, ValueError):
            a = None
        if a is not None:
            if a > 10**12 and b > 10**12 and float(want).is_integer() and float(have).is_integer():
                return abs(a - b) < 2000      # 毫秒时间戳 ±2s（数字字符串也算）
            return abs(a - b) < 1e-6
    return _norm_check(want).strip() == _norm_check(have).strip()


# 备注是追加式过程记录（ledger note 追加、表里是旧值）——不是对账字段：
# 只报「表空本地非空」，内容不同不报（Chief 12-07 裁定）
_NOTE_ONLY_EMPTY = {"备注"}


def bitable_check_one(led, client, s, rec: dict, namer=None) -> tuple[int, list[str]]:
    """单条只读核对：本地期望 vs 表值，返回 (问题数, 问题行)。不写表。
    W-CAP21 ③：namer 由调用方建一次（字段表一次读取），核对按线上列名比。"""
    from bot.bitable_sync import record_to_fields
    ent = None
    try:
        ent = C.get_entity(s, rec.get("entity_id"))
    except Exception:  # noqa: BLE001
        pass
    expect = {k: v for k, v in record_to_fields(rec, ent, None, namer=namer).items()
              if v not in (None, "", [])}
    rid = rec.get("bitable_record_id") or client.bitable_find_record(rec["request_id"])
    if not rid:
        return 1, [f"  [!!] {rec['request_id']}：表里找不到记录"]
    got = client.bitable_get_record(rec["request_id"], rec.get("bitable_record_id")) or {}
    fields = got.get("fields") or {}
    problems: list[str] = []
    # 附件列：台账 files 里落了盘的产物，对应列在表里为空 → 报（小项）
    attach_expect = {"发票PDF": (rec.get("files") or {}).get("pdf"),
                     "发票OFD": (rec.get("files") or {}).get("ofd"),
                     "发票XML": (rec.get("files") or {}).get("xml")}
    for col, local_path in attach_expect.items():
        if local_path and not fields.get(col):
            problems.append(f"  [!!] {rec['request_id']} 表附件列为空：{col}（本地有 {Path(local_path).name}）")
    for name, want in expect.items():
        have = fields.get(name)
        if have in (None, "", []):
            problems.append(f"  [!!] {rec['request_id']} 表字段为空：{name}（本地期望 {_norm_check(want)[:40]}）")
        elif name in _NOTE_ONLY_EMPTY:
            continue                          # 备注：内容不同不报（过程记录，非对账字段）
        elif not _equal_check(want, have):
            problems.append(f"  [!!] {rec['request_id']} 不一致：{name}  本地={_norm_check(want)[:40]}  表={_norm_check(have)[:40]}")
    return len(problems), problems


def cmd_bitable_check(args) -> int:
    """W-CAP16 ④：`bitable check <request_id> [--all]`——只读核对，不写表。"""
    s = C.load_settings(args.settings)
    led = Ledger(C.ledger_path(s))
    from bot.feishu_client import FeishuClient
    client = FeishuClient(s)
    if getattr(args, "all", False):
        recs = [r for r in led.all().values() if r.get("invoice_no") or r.get("status") == "delivered"]
    else:
        rec = led.get(args.request_id)
        if not rec:
            _fail(f"{args.request_id} 不存在"); return 2
        recs = [rec]
    total = 0
    # W-CAP21 ③：字段表一次读取建 namer；读不到按 field_naming 兜底（默认旧名）
    namer = None
    defs = None
    try:
        from bot.bitable_fields import FieldNamer
        defs = client.bitable_fields()
        namer = FieldNamer(frozenset(f.get("field_name") for f in defs),
                           (s.get("bitable") or {}).get("field_naming") or "legacy")
    except Exception as e:  # noqa: BLE001
        print(f"  [WARN] 字段表读取失败，列名按 field_naming 兜底: {e}")
    # W-CAP22 收尾包 3：单选选项比对——「配置有、线上缺」记问题（rc=1）。
    # 调用面说明：bitable check 只由本 CLI 命令进入；listener 启动门与 bitable_sync
    # 同步路径不调用 check，缺选项只会在 provision plan 出 add_options 动作，不会阻断启动/同步。
    try:
        from bot.bitable_provision import load_spec, plan_fields
        from bot import config as BC
        spec_dir = BC._config_dir(s)
        spec = load_spec(spec_dir)
        live_defs = defs if defs is not None else None
        if live_defs is None:
            live_defs = client.bitable_fields()
        opt_actions = [a for a in plan_fields(live_defs, spec) if a.get("op") == "add_options"]
        for a in opt_actions:
            total += 1
            print(f"  [问题] 单选字段「{a['name']}」线上缺选项："
                  f"{'、'.join(o['name'] for o in a['add'])}（跑 bitable provision 补齐）")
    except Exception as e:  # noqa: BLE001  字段/规格读不到 → WARNING 不阻断逐条核对
        print(f"  [WARN] 选项比对跳过（{e}）")
    for rec in recs:
        n, lines = bitable_check_one(led, client, s, rec, namer=namer)
        total += n
        for line in lines:
            print(line)
    print(f"  → 核对 {len(recs)} 条，问题 {total} 处")
    return 1 if total else 0


def cmd_bitable_rederive(args) -> int:
    """W-CAP16 ⑤：`bitable rederive [--id <id>] [--dry-run]`——有发票号的记录找
    XML 解析，覆盖开票人/税收分类；issued_at 只在为空时用 RequestTime 补；再同步。"""
    s = C.load_settings(args.settings)
    led = Ledger(C.ledger_path(s))
    recs = [led.get(args.id)] if args.id else [
        r for r in led.all().values() if r.get("invoice_no")]
    recs = [r for r in recs if r]
    if not recs:
        print("  没有可回填的记录（无发票号）"); return 0
    from bot.invoice_xml import parse_invoice_xml
    issued_dir = C.issued_dir(s)
    changed = 0
    for rec in recs:
        inv = rec.get("invoice_no")
        cand = sorted(issued_dir.glob(f"{inv}.xml")) or \
            sorted(issued_dir.glob(f"*{inv}*.xml"))
        if not cand:
            continue
        parsed = parse_invoice_xml(cand[0])
        if not parsed:
            print(f"  [--] {rec['request_id']}：XML 解析失败 {cand[0].name}")
            continue
        from bot.invoice_xml import ledger_fields
        fields = ledger_fields(parsed, rec)
        if not fields:
            print(f"  [--] {rec['request_id']}：XML 无可回填字段")
            continue
        changed += 1
        print(f"  [OK] {rec['request_id']}：{fields}")
        if args.dry_run:
            continue
        rec2 = led.transition(rec["request_id"], rec["status"], **fields)
        try:
            from bot.bitable_sync import BitableSync
            from bot.feishu_client import FeishuClient
            BitableSync(FeishuClient(s), led, s).sync(rec2)
        except Exception as e:  # noqa: BLE001
            print(f"  [--] 多维表同步跳过: {type(e).__name__}: {e}")
    print(f"  → 回填 {changed}/{len(recs)} 条" + ("（dry-run 未写）" if args.dry_run else ""))
    return 0


def cmd_vlm_probe(args) -> int:
    """VLM 探针（纪律 3：一次性脚本收成可复用入口）。带图 1 次，打印 HTTP 码+耗时+是否 429。

    Key 纪律：--key-ref 指定 keyring 键名（如 zai/api_key_vlm）；缺省不传 key，
    由引擎按模型自动选（glm-4.6v-flash* / flash 类走 zai/api_key_vlm，其余 zai/api_key）。
    样本固定用数据集 20261201-105021 的裁图，Key 不落日志。
    """
    import time as _time
    import json as _json
    from pathlib import Path as _Path
    from bot.captcha_eval import VlmExternalEngine
    from bot import secrets as BS

    sid = "20261201-105021"
    d = _Path(__file__).resolve().parent / "data" / "scout" / "captcha-dataset"
    tip, bg = d / "crops" / f"{sid}-tip.png", d / "crops" / f"{sid}-bg.png"
    if not (tip.exists() and bg.exists()):
        print(f"[vlm-probe] 样本缺失: {tip} / {bg}")
        return 1
    tip_chars = _json.loads((d / f"{sid}.json").read_text(encoding="utf-8"))["tip"]
    key = BS.get_secret(args.key_ref) if args.key_ref else None
    eng = VlmExternalEngine(key=key, model=args.model)
    status = {"code": None}

    def _post(url, headers, payload, timeout):
        import requests
        resp = requests.post(url, headers=headers, json=payload, timeout=timeout)
        status["code"] = resp.status_code
        if resp.status_code != 200:
            raise RuntimeError(f"VLM 请求失败 HTTP {resp.status_code}")
        return resp.json()

    eng._post = _post  # 引擎 recognize 走 self._post（per-call post_fn 参数不生效），实例级注入抓状态码
    t0 = _time.time()
    tag = f"{args.model}" + (f"/{args.key_ref}" if args.key_ref else "")
    try:
        pts = eng.recognize(str(tip), str(bg), tip_chars)
        print(f"[vlm-probe {tag}] HTTP 200, {_time.time()-t0:.1f}s, is_429=False, "
              f"usage={eng.last_usage['total']}tok")
        print("  " + " ".join(f"{p['char']}({p['x']},{p['y']})" for p in pts))
        return 0
    except Exception as e:  # noqa: BLE001
        code = status["code"]
        print(f"[vlm-probe {tag}] HTTP {code if code is not None else '?'}, "
              f"{_time.time()-t0:.1f}s, is_429={code == 429}, {type(e).__name__}: {e}")
        return 1


def main(argv: list[str] | None = None) -> int:
    # W-CAP6：login/scout/run 路径此前无 logging handler，log.info 全部不可见
    # （14:59 真机实证「点选样本丢弃」等关键行上不了屏）。basicConfig 幂等，listen 再配也不重复。
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("urllib3").setLevel(logging.WARNING)   # 压掉连接池 INFO 刷屏（W-CAP6 小项）
    ap = argparse.ArgumentParser(prog="runner.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--settings", default=None, help="settings.yaml 路径（默认 config/settings.yaml）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("preview-reply", help="R-027：把文本 Markdown 转成飞书 post JSON 打印（@文件读文件）")
    p.add_argument("text_or_file", help="文本本身，或 @路径 读文件")
    p.set_defaults(fn=cmd_preview_reply)
    p = sub.add_parser("probe", help="环境自检"); p.add_argument("--full", action="store_true"); p.set_defaults(fn=cmd_probe)
    p = sub.add_parser("secret", help="keyring 凭据"); p.add_argument("action", choices=["set", "get", "delete", "list"]); p.add_argument("key", nargs="?"); p.add_argument("--stdin", action="store_true", help="set 时从标准输入读值（非交互）"); p.set_defaults(fn=cmd_secret)
    p = sub.add_parser("inbox", help="解析入库"); p.add_argument("action", choices=["add"]); p.add_argument("file"); p.add_argument("--entity"); p.set_defaults(fn=cmd_inbox)
    p = sub.add_parser("confirm", help="parsed → confirmed"); p.add_argument("request_id"); p.set_defaults(fn=cmd_confirm)
    p = sub.add_parser("probe-selectors", help="校验 config/selectors/<name>.json 的 verified 选择器（默认不启浏览器，只静态清点后跳过）")
    p.add_argument("name", choices=["login", "blue", "red"])
    p.add_argument("--strict", action="store_true", help="实际验证且 verified 项未命中时返回非零")
    p.add_argument("--browser", action="store_true", help="真正打开浏览器验证（需登录态；不加则只静态清点后跳过）")
    p.add_argument("--entity", help="登录态主体（blue/red 需要）")
    p.set_defaults(fn=cmd_probe_selectors)
    p = sub.add_parser("status", help="查看台账"); p.add_argument("request_id", nargs="?"); p.add_argument("--status"); p.add_argument("--entity"); p.set_defaults(fn=cmd_status)
    p = sub.add_parser("resolve", help="人工核实后处置 needs_manual_check / filled 死态（三选一）",
                       formatter_class=argparse.RawDescriptionHelpFormatter,
                       epilog=(
                           "三条路径：\n"
                           "  --issued <发票号>   税局「全量发票查询」里查到票已开出 → 记 issued\n"
                           "  --cancelled        确认没开出来、这单作废 → 记 cancelled\n"
                           "  --failed --note T  没开出且要留痕 → 记 failed（终态，重开需 reset）\n"
                           "例：python runner.py resolve INV-20261130-0001 --issued 26442000000000000001\n"
                           "    python runner.py resolve INV-20261130-0001 --cancelled\n"
                           "    python runner.py resolve INV-20261130-0001 --failed --note \"税局无此单，重填重开\"\n"
                       ))
    p.add_argument("request_id")
    p.add_argument("--issued", metavar="INVOICE_NO")
    p.add_argument("--issued-at", dest="issued_at", metavar="ISO",
                   help="W-CAP16 ①：开票时间（ISO，如 2026-12-04T18:32:29）；缺省=现在")
    p.add_argument("--cancelled", action="store_true")
    p.add_argument("--failed", action="store_true")
    p.add_argument("--note")
    p.set_defaults(fn=cmd_resolve)
    p = sub.add_parser("reset", help="人工确认未开票后，把 failed/filled/needs_manual_check 退回 parsed")
    p.add_argument("request_id"); p.set_defaults(fn=cmd_reset)
    p = sub.add_parser("login", help="登录某主体"); p.add_argument("entity"); p.add_argument("--keep-open", action="store_true"); p.add_argument("--person", default=None, help="R-023：用哪个自然人登录（缺省主体主自然人；须挂在该主体）"); p.add_argument("--assist", action="store_true", help="W-HUMAN1：人工辅助点选测试（点选通过即停，不发验证码；需 tax.captcha_human_assist 开）"); p.add_argument("--outside-window", action="store_true", help="R-021：窗外维护验证例外（记 WARNING + held 事件）"); p.add_argument("--code-file", help="短信码走文件接力（写 <file>.request，等 <file> 出现）"); p.add_argument("--code-source", choices=["auto", "file", "feishu"], default="auto", help="feishu=机器人轮询「验证码接收中心」群取码（需 settings login.code_chat_id + im:message.group_msg 权限）；与 --code-file 并存时先到先用"); p.add_argument("--result-json", default=None, help="W-CAP13-A：结束时写 {ok,reason,steps,elapsed_sec}（脱离子进程拿不到退出码，成败以本文件为准）"); p.set_defaults(fn=cmd_login)
    p = sub.add_parser("alive", help="只读探测某主体税局登录态（在线/掉线/无法判断，不重登）"); p.add_argument("entity"); p.add_argument("--outside-window", action="store_true", help="R-021：窗外维护验证例外"); p.set_defaults(fn=cmd_alive)
    p = sub.add_parser("logout", help="退出某主体税局会话并复核未登录（W-CAP22）"); p.add_argument("entity"); p.set_defaults(fn=cmd_logout)
    p = sub.add_parser("health", help="只读健康检查（在途单/最近登录/最近开票/告警，W-CAP22 §5）")
    p.add_argument("--json", action="store_true"); p.set_defaults(fn=cmd_health)
    p = sub.add_parser("probe-report", help="解析 listener .err 日志 → 保活探测收线数据表"); p.add_argument("err_file"); p.set_defaults(fn=cmd_probe_report)
    p = sub.add_parser("vlm-probe", help="VLM 探针：带图 1 次，打印 HTTP 码+耗时+是否 429（Key 不落日志）")
    p.add_argument("--model", required=True, help="模型 id，如 glm-5.3-flash / glm-4.6v-flash")
    p.add_argument("--key-ref", help="keyring 键名（如 zai/api_key_vlm / zai/api_key）；缺省由引擎按模型自动选")
    p.set_defaults(fn=cmd_vlm_probe)
    from bot.captcha_eval import register_subparser as _cap_reg
    _cap_reg(sub)
    from bot.captcha_eval import register_shadow_subparser as _shadow_reg
    _shadow_reg(sub)
    p = sub.add_parser("scout", help="导出页面 DOM（蓝字/红字票面选择器固化前必跑）"); p.add_argument("page", choices=["home", "blue", "red"]); p.add_argument("--entity", required=True); p.add_argument("--keep-open", action="store_true"); p.add_argument("--manual", action="store_true", help="跳过自动登录，在可见窗口人工登录，自动检测登录态后继续"); p.add_argument("--code-file", help="短信码走文件接力（写 <file>.request，等 <file> 出现）"); p.add_argument("--wait-file", help="人工步骤完成后创建此文件继续（默认 data/scout/<page>.continue）"); p.add_argument("--wait-timeout", type=int, help="等待人工步骤的秒数（默认 settings.tax.manual_wait_timeout_sec=900）"); p.set_defaults(fn=cmd_scout)
    p = sub.add_parser("run", help="开具蓝票"); p.add_argument("target", help="request_id 或 inbox json"); p.add_argument("--dry-run", action="store_true"); p.add_argument("--entity"); p.add_argument("--auto-confirm", action="store_true"); p.add_argument("--code-file", help="短信码走文件接力（写 <file>.request，等 <file> 出现）；登录态关窗即丢，遇短信步骤必须有接力通道"); p.add_argument("--trace", action="store_true"); p.set_defaults(fn=cmd_run)
    p = sub.add_parser("deliver", help="补交付：issued 未 delivered → 下载 PDF 发群 → delivered",
                       description="W-CAP9：对已开票未交付的单补交付。要求 Edge 当前页已显示该票的"
                                   "「发票下载PDF」（成功页或查询结果页），否则留 DOM 退出。")
    p.add_argument("request_id")
    p.add_argument("--settings", default=None)
    p.set_defaults(fn=cmd_deliver)
    p = sub.add_parser("listen", help="飞书长连接：群 @机器人/私聊 → 开票"); p.add_argument("--dry-run", action="store_true", help="只填票不提交（联调用）"); p.set_defaults(fn=cmd_listen)
    p = sub.add_parser("bitable", help="多维表台账 sync|test|check|rederive|provision")
    p.add_argument("action", choices=["sync", "test", "check", "rederive", "provision"])
    p.add_argument("request_id", nargs="?", help="check：按单号核对")
    p.add_argument("--all", action="store_true", help="check：核全部已开票记录")
    p.add_argument("--id", help="rederive：只回填这一单")
    p.add_argument("--dry-run", action="store_true", help="rederive：只打印不写")
    p.add_argument("--write-probe", action="store_true", help="test：写一行 TEST 记录并立即自删（默认不写）")
    p.add_argument("--prune-orphans", dest="prune_orphans", action="store_true", help="sync：孤儿行模式（表里有、本地没有的 <prefix>-* 行），默认只报告")
    p.add_argument("--delete", action="store_true", help="sync --prune-orphans：真删（有发票号的孤儿永不删）")
    p.add_argument("--prefix", dest="prefix", action="append", default=None,
                   help="sync --prune-orphans：单号前缀，可重复（默认 INV；清历史 TEST 行再加 --prefix TEST-）")
    p.add_argument("--apply", action="store_true", help="provision：执行规划动作（缺省 dry-run 只读）")
    p.add_argument("--new-table", dest="new_table", default=None, help="provision：按配置在同一个 Base 里建新表后继续规划视图")
    p.set_defaults(fn=cmd_bitable_dispatch)
    p = sub.add_parser("config", help="配置检查")
    cfg_sub = p.add_subparsers(dest="config_cmd", required=True)
    cp = cfg_sub.add_parser("check", help="逐主体配置一览（不打敏感值；缺必需项 rc=1）")
    cp.set_defaults(fn=cmd_config_check)
    p = sub.add_parser("items", help="项目信息维护库")
    items_sub = p.add_subparsers(dest="items_cmd", required=True)
    ip = items_sub.add_parser("scan", help="只读扫描税局项目库（真机，Chief 跑）；--compare 打差异（默认）/ --write 合并进 items.<id>.yaml")
    ip.add_argument("entity_id")
    ip.add_argument("--code-source", choices=["auto", "file", "feishu"], default=None,
                    help="短信码来源；on_demand 冷登录缺省 feishu（取码群），显式指定优先")
    ip.add_argument("--code-file", help="短信码走文件接力（与 login 同款）")
    ip.add_argument("--outside-window", action="store_true", help="R-021：窗外维护验证例外")
    ip.add_argument("--person", default=None, help="R-023：用哪个自然人登录（缺省主自然人；须挂在该主体）")
    mode = ip.add_mutually_exclusive_group()
    mode.add_argument("--compare", action="store_true", help="只打印差异，不写盘（默认）")
    mode.add_argument("--write", action="store_true", help="按名称+编码合并写 config/items.<id>.yaml")
    ip.set_defaults(fn=cmd_items_scan)

    p = sub.add_parser("ledger", help="台账维护（W-CAP21）")
    led_sub = p.add_subparsers(dest="ledger_cmd", required=True)
    lp = led_sub.add_parser("purge", help="清理终态且无发票产物/发票号的申请单（默认 dry-run）")
    lp.add_argument("ids", nargs="*", help="要清理的单号；与 --cancelled 二选一")
    lp.add_argument("--cancelled", action="store_true", help="扫全部已取消单挑可清的")
    lp.add_argument("--apply", action="store_true", help="真删（默认 dry-run；自动备份 + SHA256 复核 + 原子替换）")
    lp.add_argument("--force", action="store_true", help="并发守卫探到 listener 时仍放行（确认无并发才用）")
    lp.set_defaults(fn=cmd_ledger_purge)

    args = ap.parse_args(argv)
    try:
        return args.fn(args)
    except C.ConfigError as e:
        # 配置问题是最常见的失败，别甩 traceback（D-1=b 后"主体未配 finance_open_ids"就走这里）
        _fail(f"配置错误: {e}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
