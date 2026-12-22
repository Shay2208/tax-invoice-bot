"""Repeated end-to-end login test: clear tax cookies via CDP -> runner.py login -> alive.
Usage: .venv\\Scripts\\python.exe tools\\login_loop_test.py <rounds> [--keep-listener]
Writes a JSON summary to logs/login-loop-<ts>.json.
"""
import json
import subprocess
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY = ROOT / ".venv" / "Scripts" / "python.exe"
CDP = "http://127.0.0.1:9222"


def cdp_pages():
    with urllib.request.urlopen(f"{CDP}/json", timeout=5) as r:
        return json.load(r)


def clear_tax_cookies() -> int:
    """Clear cookies for chinatax domains via CDP Network.clearForCookies on a tax page."""
    import socket  # noqa: F401
    # Use Playwright's CDP session through the project's venv (already a dependency).
    from playwright.sync_api import sync_playwright
    cleared = 0
    with sync_playwright() as p:
        b = p.chromium.connect_over_cdp(CDP)
        ctx = b.contexts[0]
        cookies = ctx.cookies()
        keep = [c for c in cookies if "chinatax" not in c.get("domain", "")]
        cleared = len(cookies) - len(keep)
        ctx.clear_cookies()
        if keep:
            ctx.add_cookies(keep)
        # navigate the tax tab to the login page so the stale session page doesn't linger
        for pg in ctx.pages:
            if "chinatax" in pg.url:
                try:
                    pg.goto("https://etax.guangdong.chinatax.gov.cn:8443/loginb/", wait_until="domcontentloaded", timeout=20000)
                except Exception:
                    pass
                break
        b.close()
    return cleared


def alive() -> bool:
    r = subprocess.run([str(PY), "runner.py", "alive", "demo_logistics"], cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90)
    return "[OK]" in (r.stdout + r.stderr)


def login_round(i: int) -> dict:
    t0 = time.time()
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    log = ROOT / "logs" / f"login-loop-r{i}-{ts}.log"
    with open(log, "w", encoding="utf-8") as fh:
        r = subprocess.run([str(PY), "-u", "runner.py", "login", "demo_logistics", "--code-source", "feishu"], cwd=ROOT, stdout=fh, stderr=subprocess.STDOUT, text=True, encoding="utf-8", timeout=480)
    out = log.read_text(encoding="utf-8", errors="replace")
    dt = round(time.time() - t0, 1)
    steps = [ln.strip() for ln in out.splitlines() if ln.strip().startswith("·")]
    info = [ln for ln in out.splitlines() if "captcha ocr" in ln or "captcha recognize" in ln or "captcha click" in ln or "auto yield" in ln or "ocr bad" in ln or "recognize failed" in ln or "retry" in ln or "captcha" in ln]
    ok = "[OK] login" in out
    return {"round": i, "ok": ok, "rc": r.returncode, "seconds": dt, "log": str(log), "ocr": next((ln.split("captcha ocr", 1)[1].strip()[:30] for ln in info if "captcha ocr" in ln), None), "steps": steps, "info": info}


def main() -> int:
    rounds = int(sys.argv[1]) if len(sys.argv) > 1 else 3
    results = []
    for i in range(1, rounds + 1):
        print(f"\n=== round {i}/{rounds} {datetime.now():%H:%M:%S} ===")
        try:
            n = clear_tax_cookies()
            print(f"cookies cleared: {n}")
        except Exception as e:
            print(f"cookie clear failed: {type(e).__name__}: {e}")
        time.sleep(3)
        try:
            res = login_round(i)
        except subprocess.TimeoutExpired:
            res = {"round": i, "ok": False, "rc": -1, "seconds": 480, "log": f"logs/login-loop-r{i}-*.log", "steps": [], "info": ["TIMEOUT 480s"]}
        res["alive_after"] = alive()
        results.append(res)
        print(f"ok={res['ok']} rc={res['rc']} {res['seconds']}s alive={res['alive_after']} ocr={res['ocr']}")
        for ln in res["steps"]:
            print("  " + ln)
        if i < rounds:
            time.sleep(10)
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    out = ROOT / "logs" / f"login-loop-{ts}.json"
    out.write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
    okn = sum(1 for r in results if r["ok"] and r["alive_after"])
    print(f"\nSUMMARY {okn}/{len(results)} ok; avg {sum(r['seconds'] for r in results)/len(results):.0f}s; -> {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
