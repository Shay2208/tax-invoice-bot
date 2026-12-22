# -*- coding: utf-8 -*-
"""验红工具 redcheck（Chief 2026-12-10 直派，小改流程）。

验证一个 fix 提交的用例是否真的「钉住」了修复：把仓库切到 fix 的父提交
（修复前），只带入用例文件与显式声明的辅助文件，跑指定 pytest 目标——
有用例 FAIL = 验红成立（修复前确实红）；全 PASS = 用例没钉住修复；
收集错误/ImportError = 环境原因不成立。

用法：
  python tools/redcheck.py --fix <commit> [--also <路径>]... <pytest 目标>...

纯标准库；subprocess 一律参数列表、不开 shell（仓库路径含中文）；输出 utf-8
（errors=replace）。finally 里强制清理临时 worktree，主工作区零改动。
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
from pathlib import Path


def _run(cmd: list[str], *, cwd: Path | None = None) -> tuple[int, str]:
    # 仓库路径/文案含中文：强制子进程按 UTF-8 输出（PYTHONIOENCODING），避免 Windows
    # 默认 GBK 把结论行打码导致判定失效。
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    r = subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True, env=env)
    out = (r.stdout or b"").decode("utf-8", "replace") + (r.stderr or b"").decode("utf-8", "replace")
    return r.returncode, out


def _cleanup(repo: Path, tmp: Path) -> None:
    _run(["git", "worktree", "remove", "--force", str(tmp)], cwd=repo)
    _run(["git", "worktree", "prune"], cwd=repo)


def main(argv: list[str] | None = None) -> int:
    # Windows 控制台/管道编码不可控：强制本进程 stdout 按 UTF-8（避免中文结论被打码）
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass
    ap = argparse.ArgumentParser(description="验红：用例是否钉住修复（父提交上应红）")
    ap.add_argument("--fix", required=True, help="修复提交（取其父提交做验红基线；符号 ref 会先显式解析）")
    ap.add_argument("--also", action="append", default=[],
                    help="额外带入临时 worktree 的路径（conftest 等辅助文件），可重复")
    ap.add_argument("targets", nargs="+", help="pytest 目标（测试文件或节点）")
    args = ap.parse_args(argv)

    repo = Path.cwd()
    rc, fix_sha = _run(["git", "rev-parse", args.fix])
    if rc != 0:
        print(f"[redcheck] 解析 --fix 失败：{fix_sha.strip()[:200]}")
        return 2
    fix_sha = fix_sha.strip()
    # 语义坑修复（测试复核 2026-12-11 建议）：符号 ref（如 HEAD）必须先在**主仓**解析成
    # 显式 sha——否则后面在临时 worktree 里 `git checkout HEAD -- …` 会解析成 worktree
    # 自己的 detached HEAD（= 父提交），把「父版本的旧用例」checkout 进来，验红假绿。
    rc, parent = _run(["git", "rev-parse", fix_sha + "^"])
    if rc != 0:
        print(f"[redcheck] 取父提交失败：{parent.strip()[:200]}")
        return 2
    parent = parent.strip()
    tmp = Path(tempfile.mkdtemp(prefix="redcheck-"))
    wt = None
    try:
        rc, out = _run(["git", "worktree", "add", "--detach", str(tmp), parent], cwd=repo)
        if rc != 0:
            print(f"[redcheck] 建 worktree 失败：{out.strip()[:200]}")
            return 2
        wt = tmp
        # 带入用例文件（目标里的 ::节点 拆出文件路径）与 --also 辅助文件
        files: list[str] = []
        for t in args.targets:
            f = t.split("::", 1)[0]
            if f and f not in files:
                files.append(f)
        files.extend(a for a in args.also if a and a not in files)
        rc, out = _run(["git", "checkout", fix_sha, "--", *files], cwd=tmp)
        if rc != 0:
            print(f"[redcheck] checkout 用例文件失败：{out.strip()[:200]}")
            return 2
        rc, out = _run([sys.executable, "-X", "utf8", "-m", "pytest", *args.targets, "-q"], cwd=tmp)
        tail = "\n".join(out.strip().splitlines()[-15:])
        env_fail = (("ModuleNotFoundError" in out) or ("ImportError" in out)
                    or ("errors" in out.lower() and "error" in out.splitlines()[-1].lower()
                        if out.strip() else False))
        collected_err = ("no tests ran" in out) or ("ERROR" in out and "=" in out)
        if env_fail:
            print("[redcheck] 环境原因，验红不成立")
            print(tail)
            return 2
        if collected_err and rc != 0 and "failed" not in out:
            print("[redcheck] 环境原因，验红不成立")
            print(tail)
            return 2
        if rc != 0:
            print("[redcheck] 验红成立：父提交上用例 FAIL（修复前确实红）")
            print(tail)
            return 0
        print("[redcheck] 用例没有钉住修复：父提交上全 PASS")
        print(tail)
        return 1
    finally:
        if wt is not None:
            _cleanup(repo, tmp)


if __name__ == "__main__":
    sys.exit(main())
