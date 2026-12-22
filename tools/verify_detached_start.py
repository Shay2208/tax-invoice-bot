# -*- coding: utf-8 -*-
"""W-CAP13-A 必修 1 真启动验证：%TEMP% 下起无害 python 短命令，
验证 CREATE_NO_WINDOW 下日志有字、result 写出、created_at 核对。不碰浏览器。"""
import json
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bot.detached import start_detached, pid_alive, process_created_at  # noqa: E402

d = Path(tempfile.mkdtemp(prefix="cap13-verify-"))
logp = d / "logs" / "auto-relogin" / "verify-x1.log"      # 目录不建，靠 start_detached 自建
resultp = d / "run" / "auto-relogin-x1.json"
inner = ("print('验证行：脱离子进程 stdout 落盘 OK');"
         "import json,pathlib;pathlib.Path(r'%s').write_text("
         "json.dumps({'ok':True,'reason':''}),encoding='utf-8')" % resultp)
cmd = f'"{sys.executable}" -c "{inner}"'
pid, created = start_detached(cmd, str(d), str(logp), str(d / "run" / "auto-relogin-x1.pid"))
print("pid", pid, "created_at", round(created, 3),
      "pid_alive", pid_alive(pid),
      "created_match", abs((process_created_at(pid) or 0) - created) < 1)
time.sleep(3)
print("log size", logp.stat().st_size if logp.exists() else "MISSING")
print("log text:", logp.read_text(encoding="utf-8").strip() if logp.exists() else "")
print("result:", resultp.read_text(encoding="utf-8").strip() if resultp.exists() else "MISSING")
