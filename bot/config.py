"""配置与路径加载：settings.yaml + config/selectors/*.json。

settings.yaml 只放非敏感元数据；密码/secret 走 keyring（bot/secrets.py）。
本模块零第三方浏览器依赖，probe 可秒级跑完。
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

import yaml

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SETTINGS_PATH = Path(os.environ.get("INVOICE_BOT_SETTINGS", ROOT / "config" / "settings.yaml"))

DEFAULTS: dict[str, Any] = {
    "feishu": {
        "confirm_keyword": "确认",      # 申请人回复 → parsed 进入 confirmed
        "approve_keyword": "Y",         # 复核人回复（截图后）→ 允许点"发票开具"
        "allowed_chats": [],            # 群白名单 oc_xxx；空 = 机器人所在所有群
        "allowed_users": [],            # 允许 **私聊** 开票的 open_id 白名单；空 = 可用范围内任何人（建议填财务）
        # 额外复核人（可空）：与各主体 finance_open_ids 一起组成「Y」复核白名单。
        # 注意 allowed_users 是「谁能申请」，不能复用为「谁能批」（评审 §1.2(3)）。
        "approvers": [],
        # W-CAP18：掉线通知私聊开关——默认 false（finance_open_ids 是别应用 open_id，
        # 私聊必报 99992361 cross app；掉线/重登通知只发群）
        "notify_offline_p2p": False,
        "user_entity_defaults": {},     # open_id → entity_id：私聊不写"主体"时按发信人默认
        "reply_in_thread": True,        # 群内回复走话题（不刷屏）；私聊无效
        # W-QueueLock（12-11）：忙碌提示开关——忙碌时新申请登记卡片改「排队版」、
        # 开工/点选/取码求助消息带短号与申请人；false = 回到现状文案
        "queue_notice": True,
        "allow_group_invoice": True,    # 群里 @机器人 也接受开票申请（关掉则只听私聊）
        "approve_timeout_sec": 600,     # 发出票面截图后等复核人回 approve_keyword 的秒数，超时视为拒绝
        # W2：机器人在群里的显示名（文案里 @ 它）。不调 /bot/v3/info（2026-12-02 实测返回为空，不可靠）
        "bot_name": "自动开票机器人",
        # W-ENT1：waiting_entity（待切换主体）超时秒数，到点自动取消
        "waiting_entity_timeout_sec": 1800,
    },
    "bitable": {
        "enabled": False,               # 台账同步到飞书多维表（本地 ledger.jsonl 仍是唯一事实来源，多维表只读镜像）
        "app_token": "",                # 多维表 URL https://xxx.feishu.cn/base/<app_token>?table=<table_id>&view=...
        "table_id": "",
    },
    "tax": {
        "portal_url": "https://etax.guangdong.chinatax.gov.cn:8443/",
        "headless": False,
        "browser_channel": "msedge",
        # WP6 会话保活：填端口号则 connect_over_cdp 附着到已开的 Edge（用户的窗口），
        # 不再 launch 新浏览器；留空/0 = 正常 launch。Edge 需以
        # --remote-debugging-port=<port> --user-data-dir=<独立目录> 启动（136+ 禁止对默认 profile 开调试）。
        "cdp_port": None,
        # WP6：listener 空闲时每隔这么多秒对已登录主体做一次轻量 is_logged_in 探测；
        # 掉线只通知财务、不自动重登（人工点选验证码红线不变）。0 = 关闭保活探测。
        "keepalive_sec": 300,
        # D-CDP-2：点「登录」入口后等两个结果之一（tpass 账密页 | etax/loginb 会话直落）
        # 的超时秒数；settings 不配则代码默认 30。
        "portal_settle_timeout_sec": 30,
        # 真实开具策略硬闸（用户硬约束，2026-12-01）：false = 人工复核 Y 通过后仍停在
        # 「发票开具」前，不提交（台账 cancelled，可 reset 重跑）；真实开票需求到来后改 true。
        # fail-safe：旧 settings.yaml 缺此键时按 False 处理。
        "allow_real_issue": False,
        # W-CAP12（用户 12-06 定）：登录点选验证码自动识别+自动点击（v2 识别、失败回退
        # 人工，记录器照装）；bool，写错类型 validate_settings 拦。
        "captcha_auto_click": True,
        # W-CAP12：自动点选用哪把 Key（keyring 键名）
        "captcha_key_ref": "zai/api_key_vlm3",
        # W-CAP12 复审（架构师裁定）：题面字来源模式。v2 的 15/16 是「给定题面字
        # 文本」测出的；"ocr"（默认）先 OCR 读题面 4 字再识别；"selfread"（空占位
        # 让模型自读题面）为未评测路径，保留但默认关。
        "captcha_tip_mode": "ocr",
        # W-CAP12 复审 B：识别模型必须是评测同款，不能落 ENGINES 默认
        "captcha_model": "glm-5.3-flash",
        # OCR 读题面短调用上限（秒） / v2 识别上限（秒）——W-CAP14 ①附关思考离线
        # 验证 9/20 且中位 1.7s，保持 10；若线上关思考变慢再评估放宽到 15
        #（003951 留痕 11.7s 曾撞旧 10s；开思考成功样本 3.6/7.1s）
        "captcha_ocr_timeout_sec": 10,
        "captcha_recognize_timeout_sec": 55,
        # 自动尝试硬上限（1–3）；点选重试恰 1 次 = 2
        "captcha_auto_max_attempts": 2,
        # W-CAP14 ①：OCR 失败/字数≠4 重试次数（架构师稿默认 1，Chief 裁定取 2）
        # 与重试间隔
        "captcha_ocr_retries": 2,
        "captcha_ocr_retry_gap_sec": 2,
        # W-CAP14 ③：人工在场判定窗（秒，0=关闭）——回退人工后 presence_sec 内
        # 无 pointerdown/keydown 计数增加 → captcha no human within Ns 立即失败
        "captcha_human_presence_sec": 60,
        # W-HUMAN1：人工辅助点选（默认关，关=现状逐字不变）——自动点选用尽后把
        # 烙编号底图 DM 发名单内协助人，回「1 5 4 2」式顺序代点；通过即停不进短信步
        "captcha_human_assist": False,
        "captcha_human_assist_open_ids": [],   # 协助人 open_id（独立键，不复用 R-023 映射）
        "captcha_human_assist_timeout_sec": 300,
        "captcha_human_assist_max_cands": 8,
        # W-CONFIRM-REMOVE：点选通过后的走向——true=演练口径（停在短信步之前并退出），
        # false=生产口径（默认；通过即继续取短信码登录）
        "captcha_human_assist_stop_after_pass": False,
        # 人工总上限：显式设置才生效，缺省回落 manual_wait_timeout_sec（900）
        # "captcha_human_wait_sec": 900,
        # 置信度：两点最小距离（底图像素，复审 H：默认 40，20px 拦不住重合）
        "captcha_min_dist_px": 40,
        # W-CAP13-C：识别请求是否关思考（on/off；off 时请求带 thinking.type=disabled）。
        # Chief 12-06 裁定默认 off：单次 14/20、重来约 91%；开思考单次 17/20 但约 10%
        # 超时回退人工；首跑单次 <70% 切回 on。
        "captcha_thinking": "off",
        # W-CAP13-A：掉线自动重登（脱离子进程 runner login --code-source feishu）
        "auto_relogin": False,
        "auto_relogin_min_gap_sec": 600,     # 同一主体两次重登最小间隔（防抖）
        "auto_relogin_max_per_hour": 2,      # 1 小时内最多次数（顶号互踢闸，超过只通知）
        "auto_relogin_timeout_sec": 360,     # 子进程上限，超时 kill_tree
        # W-CAP7 ⑦（用户 12-04 18:1x 定）：登录后「身份类型选择」弹窗默认选「开票员」；
        # 只能是 办税员 / 开票员，validate_settings 校验。
        "login_role": "开票员",
        "sms_code_timeout_sec": 300,
        # W-CodeFirst（12-11）：群通道先独占等待 N 秒（0=跳过独占立即私聊，回滚口径）；
        # 窗内拿到群码零私聊，超窗发私聊求助后两路并行先到先用
        "sms_group_first_sec": 60,
        # W-CAP22 步骤1（取码新鲜度 + 锁定防护）
        "sms_click_skew_sec": 2,         # 取码时间下界 = 点击时刻 − 容差（本机时钟偏差）
        "sms_stop_remaining": 3,         # 「还剩余 N 次」N ≤ 此值 → 不再重取立即失败
        "sms_wrong_max_per_hour": 2,     # 每自然人每小时验证码错误上限，超出冷却 60 分钟
        # W-CAP22 步骤 2（退出登录）：确认框两态等待 + 落点等待
        "logout_confirm_timeout_sec": 2,  # L3 点「退出登录」后等确认框 ≤N 秒（定标：真机不出现）
        "logout_land_timeout_sec": 15,    # L4 等落点（门户 / 或 tpass）秒数；仍停 /loginb = 失败
        # W-CAP22 步骤 5 小包（点选可靠性，架构师 2026-12-08 证据排序）：
        "captcha_routes": [],             # [{model, key_ref}, ...] 路由表；空 = 现状单路由
                                          # 推荐：vlm3、主凭据(api_key)、glm-5.4@vlm3；只认传输类失败换路
        "captcha_vote_rounds": 3,         # 读题面并发投票次数；按位取多数，任一位无多数=难字不点
        "captcha_vote_timeout_sec": 12,   # 投票单次调用超时（今晚 10s 超时教训）
        # W-CAP22 4b：waiting_login 自动重试与冷却（无人工出口，用户 12-08 17:5x 拍板）
        "login_retry_schedule_min": [5, 15, 30],  # 第 n 次失败后等 N 分钟自动重试；用尽即挂起
        "login_max_fail_per_hour": 2,     # 每自然人每小时登录失败上限，超出冷却 60 分钟
        "login_probe_interval_sec": 3600,  # 挂起期每 N 秒挑 1 张「待登录」单试探登录
        # R-021：登录时间窗（用户 12-09 拍板）——窗外禁止登录/碰税局；缺省即开启
        "login_window": {"enabled": True, "start": "09:15", "end": "18:15",
                         "weekdays_only": True},
        # R-022：自然人小时登录额度（用户 12-09 拍板）——滚动 60 分钟内登录+切换上限；
        # 风控绝对上限 5，代码取 4 留 1 次给财务本人手动登录
        "login_hourly_max": 4,
        # W-CAP22 步骤 3：会话模式总开关。persistent = 旧行为（常驻+保活+自动重登，缺省不变）；
        # on_demand = 每单「查身份 → 需要才登录 → 开票 → 退出复核」。与保活/自动重登同开 = 启动报错。
        "session_mode": "persistent",
        "face_scan_timeout_sec": 300,
        "manual_wait_timeout_sec": 900,
        "min_action_delay_ms": 300,
        "max_action_delay_ms": 1200,
        "locale": "zh-CN",
        "viewport": {"width": 1440, "height": 900},
    },
    "paths": {
        "selectors_dir": "config/selectors",
        "data_dir": "data",
        "logs_dir": "logs",
        "ledger_file": "ledger.jsonl",
        # taskctl 任务登记（W-CAP21 上线返修2）：purge 并发守卫优先读这里。
        # 置空字符串 = 跳过登记、只走命令行兜底探测。
        "taskctl_registry": r"C:\Users\NULL\AppData\Local\DSH-maintenance\taskctl\tasks.json",
    },
    "deliver": {"feishu_reply_pdf": True, "email": {"enabled": False}},
}


class ConfigError(Exception):
    """配置缺失或不合法。"""


def _deep_merge(base: dict, override: dict) -> dict:
    """合并默认值与用户配置；始终产出新 dict，避免调用方改动污染 DEFAULTS。"""
    out: dict[str, Any] = {}
    for k, v in base.items():
        out[k] = _deep_merge(v, {}) if isinstance(v, dict) else v
    for k, v in override.items():
        if isinstance(v, dict):
            cur = out.get(k)
            out[k] = _deep_merge(cur if isinstance(cur, dict) else {}, v)
        else:
            out[k] = v
    return out


def load_settings(path: Path | str | None = None) -> dict:
    """读取 settings.yaml 并补默认值；旧结构在内存自动转换一次（settings.yaml 文件不动）；校验。"""
    p = Path(path) if path else DEFAULT_SETTINGS_PATH
    if not p.exists():
        raise ConfigError(
            f"找不到配置 {p}。请复制 config/settings.example.yaml 为 config/settings.yaml 并填写，"
            f"密码用 `python runner.py secret set <entity_id>/password` 录入。"
        )
    raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    s = _deep_merge(DEFAULTS, raw)
    s["_settings_path"] = str(p)
    _migrate_legacy_settings(s)
    validate_settings(s)
    return s


# ---------- W-CAP20 步骤 2：旧结构 → 新结构（仅内存，settings.yaml 文件不动） ----------
# 新结构: natural_persons: [{person_id, name, username, password_key, code_chat_id}]
#         entities[]: 挂 person_id；finance_open_ids 上收全局 feishu.finance_open_ids。
# 旧结构自动转换提示（文案迁入 _migrate_legacy_settings 的 log.warning）



def _person_of(s: dict, entity: dict | None) -> dict | None:
    pid = (entity or {}).get("person_id")
    if not pid:
        return None
    for p in s.get("natural_persons") or []:
        if p.get("person_id") == pid:
            return p
    return None


def allowed_person_ids(s: dict, entity: dict | None) -> list[str]:
    """R-023：该主体允许的登录自然人 = {主} ∪ also_person_ids（只含已登记的）。"""
    ent = entity or {}
    pids = []
    if ent.get("person_id"):
        pids.append(str(ent["person_id"]))
    for pid in ent.get("also_person_ids") or []:
        pid = str(pid)
        if pid and pid not in pids and _person_of(s, {"person_id": pid}):
            pids.append(pid)
    return pids


def resolve_login_person(s: dict, entity: dict | None,
                         applicant_open_id: str | None) -> dict:
    """R-023 选人（唯一决策点）：申请人 open_id 映射到某自然人且挂在该主体上 → 该人
    （source=applicant）；映射命中但不在主体名单 → 主自然人（fallback_not_listed）；
    未命中 → 主自然人（primary）。"""
    ent = entity or {}
    primary = str(ent.get("person_id") or "")
    if not applicant_open_id:
        return {"person_id": primary, "source": "primary"}
    for p in s.get("natural_persons") or []:
        if applicant_open_id in (p.get("feishu_open_ids") or []):
            pid = str(p.get("person_id") or "")
            if pid and pid in allowed_person_ids(s, ent):
                return {"person_id": pid, "source": "applicant"}
            return {"person_id": primary, "source": "fallback_not_listed"}
    return {"person_id": primary, "source": "primary"}


def effective_entity(s: dict, entity: dict | None, person_id: str | None) -> dict:
    """R-023：有效主体 = 主体配置覆盖 person_id；之后 TaxSession/事件/冷却/额度/取码全跟随。"""
    ent = dict(entity or {})
    if person_id:
        ent["person_id"] = person_id
    return ent


_LEGACY_MIGRATE_WARNED: set[str] = set()


def _migrate_legacy_settings(s: dict) -> None:
    """旧结构自动转换，只改内存 dict；有转换动作时 log.warning 恰一次（每个 settings 路径一次/进程）。"""
    ents = s.get("entities") or []
    persons = s.get("natural_persons")
    if persons is None:
        persons = []
        s["natural_persons"] = persons
    by_id = {p.get("person_id"): p for p in persons}
    fs = s.setdefault("feishu", {})
    global_fins = [x for x in (fs.get("finance_open_ids") or []) if x]
    changed = False
    for e in ents:
        # 内联账密 → 自然人（同名自然人；已存在同名 person 不覆盖；name 留空待补）
        if (e.get("username") or e.get("password_key")) and not e.get("person_id"):
            pid = e.get("person_id") or str(e.get("entity_id"))
            if pid not in by_id:
                p = {"person_id": pid, "name": "",
                     "username": e.get("username") or "",
                     "password_key": e.get("password_key") or "",
                     "code_chat_id": ""}
                persons.append(p)
                by_id[pid] = p
            e["person_id"] = pid
            changed = True
        # 旧主体 finance_open_ids 并入全局
        fins = e.get("finance_open_ids")
        if fins:
            for x in fins:
                if x and x not in global_fins:
                    global_fins.append(x)
            e.pop("finance_open_ids", None)  # 仅内存
            changed = True
    if changed:
        fs["finance_open_ids"] = global_fins
        path = str(s.get("_settings_path") or "?")
        if path not in _LEGACY_MIGRATE_WARNED:
            _LEGACY_MIGRATE_WARNED.add(path)
            log.warning(
                "settings(%s) 为旧版结构：已在内存自动转换一次（entities 内联账密 → natural_persons、"
                "主体 finance_open_ids → 全局 feishu.finance_open_ids）。"
                "请尽快改写为新结构（natural_persons + entities.person_id），转换告警才会消失。", path)


def validate_settings(s: dict) -> None:
    ents = s.get("entities") or []
    if not ents:
        raise ConfigError("settings.yaml 里 entities 为空：至少配置一个开票主体。")
    ids = [e.get("entity_id") for e in ents]
    if any(not i for i in ids):
        raise ConfigError("每个主体必须有 entity_id。")
    if len(set(ids)) != len(ids):
        raise ConfigError(f"entity_id 重复：{ids}")
    for e in ents:
        for k in ("name", "tax_id"):
            if not e.get(k):
                raise ConfigError(f"主体 {e.get('entity_id')} 缺少字段 {k}。")
        # W-CAP20：账密走自然人（person_id）或旧结构内联字段，二者必有其一
        if not e.get("person_id") and not (e.get("username") and e.get("password_key")):
            raise ConfigError(
                f"主体 {e.get('entity_id')} 缺少登录凭据：应配 person_id 指向 natural_persons，"
                f"或（旧结构）内联 username/password_key。")
        if e.get("person_id") and not _person_of(s, e):
            raise ConfigError(
                f"主体 {e['entity_id']} 的 person_id {e['person_id']!r} 悬空：natural_persons 里没有这个 person_id。")
        if e.get("default_invoice_type", "general") not in ("special", "general"):
            raise ConfigError(f"主体 {e['entity_id']} default_invoice_type 必须是 special|general。")
    # W-CAP20：自然人校验
    pids = [p.get("person_id") for p in (s.get("natural_persons") or [])]
    if any(not i for i in pids):
        raise ConfigError("natural_persons 每项必须有 person_id。")
    if len(set(pids)) != len(pids):
        raise ConfigError(f"natural_persons person_id 重复：{pids}")
    for p in (s.get("natural_persons") or []):
        for k in ("username", "password_key"):
            if not p.get(k):
                raise ConfigError(f"自然人 {p.get('person_id')} 缺少字段 {k}。")
    # R-023：多自然人开票校验
    reg = {str(p.get("person_id")) for p in (s.get("natural_persons") or [])}
    for e in ents:
        also = e.get("also_person_ids") or []
        if len(set(also)) != len(also):
            raise ConfigError(f"主体 {e['entity_id']} also_person_ids 有重复：{also}")
        for pid in also:
            if str(pid) not in reg:
                raise ConfigError(
                    f"主体 {e['entity_id']} also_person_ids 含未登记自然人 {pid!r}。")
            if str(pid) == str(e.get("person_id")):
                raise ConfigError(
                    f"主体 {e['entity_id']} also_person_ids 含主自然人 {pid!r}（不必重复登记）。")
    _oid_map: dict[str, str] = {}
    for p in (s.get("natural_persons") or []):
        oids = p.get("feishu_open_ids") or []
        if len(set(oids)) != len(oids):
            raise ConfigError(f"自然人 {p.get('person_id')} feishu_open_ids 有重复。")
        for oid in oids:
            prev = _oid_map.get(oid)
            if prev and prev != str(p.get("person_id")):
                raise ConfigError(
                    f"feishu_open_id {oid} 同时映射到 {prev} 和 {p.get('person_id')}（一个申请人只能对应一个自然人）。")
            _oid_map[oid] = str(p.get("person_id"))
    # 操作人识别依赖「主体集合互不包含」：包含关系会让税号集合匹配出现二义。
    # 等集不拦（旧结构迁移可能出现两人同税号；此时匹配返回 None → 先退再登兜底）
    p_ents: dict[str, set] = {}
    for e in ents:
        if e.get("person_id") and e.get("tax_id"):
            p_ents.setdefault(str(e["person_id"]), set()).add(str(e["tax_id"]))
    _pids = sorted(p_ents)
    for i, a in enumerate(_pids):
        for b in _pids[i + 1:]:
            sa, sb = p_ents[a], p_ents[b]
            if sa < sb or sb < sa:
                raise ConfigError(
                    f"自然人 {a} 与 {b} 登记的主体税号集合存在包含关系"
                    f"（{sorted(sa)} vs {sorted(sb)}）：操作人按税号集合识别会出现二义，"
                    f"请调整主体挂靠。")
    defaults = [e for e in ents if e.get("is_default")]
    if len(defaults) > 1:
        raise ConfigError("只能有一个主体 is_default: true，当前：" + ", ".join(e["entity_id"] for e in defaults))
    fs = s["feishu"]
    for k in ("confirm_keyword", "approve_keyword"):
        if not str(fs.get(k) or "").strip():
            raise ConfigError(f"feishu.{k} 不能为空")
    # 真实开具策略硬闸：必须是 bool（防止写成 "false" 字符串导致真开）
    if not isinstance(s["tax"].get("allow_real_issue", False), bool):
        raise ConfigError(
            f"tax.allow_real_issue 必须是 true/false（bool），当前 {s['tax'].get('allow_real_issue')!r}。"
            f"这是真开硬闸，写错类型等于放开真开限制。")
    if str(fs["confirm_keyword"]).strip() == str(fs["approve_keyword"]).strip():
        raise ConfigError("feishu.confirm_keyword 与 feishu.approve_keyword 不能相同（否则一条回复会同时触发两步）")
    # R-021：登录时间窗值域校验（判定函数 login_window._cfg 同规则，启动即拦）
    _lw = s["tax"].get("login_window") or {}
    if _lw:
        from .login_window import _cfg as _lw_cfg
        _lw_cfg(s)  # 不合法直接 ConfigError
    # R-022：小时额度值域校验（login_cap.max_attempts 同规则，启动即拦）
    from .login_cap import max_attempts as _lc_max
    _lc_max(s)  # 不合法直接 ConfigError
    # W-CAP7 ⑦：登录身份类型只允许两种（写错会在弹窗里选不到任何选项）
    if str(s["tax"].get("login_role", "开票员")) not in ("办税员", "开票员"):
        raise ConfigError(
            f"tax.login_role 只能是 办税员 / 开票员，当前 {s['tax'].get('login_role')!r}。")
    # W-CAP12：自动点选开关必须 bool（字符串 "false" 会真值化导致关不掉）
    if not isinstance(s["tax"].get("captcha_auto_click", True), bool):
        raise ConfigError(
            f"tax.captcha_auto_click 必须是 true/false（bool），当前 {s['tax'].get('captcha_auto_click')!r}。")
    # W-CAP12 复审：新增配置的校验
    if str(s["tax"].get("captcha_tip_mode", "ocr")) not in ("ocr", "selfread"):
        raise ConfigError(
            f"tax.captcha_tip_mode 只能是 ocr/selfread，当前 {s['tax'].get('captcha_tip_mode')!r}。")
    if not isinstance(s["tax"].get("captcha_model", ""), str) or not s["tax"].get("captcha_model", "").strip():
        raise ConfigError("tax.captcha_model 必须是非空字符串。")
    if str(s["tax"].get("captcha_thinking", "off")) not in ("on", "off"):
        raise ConfigError(
            f"tax.captcha_thinking 只能是 on/off，当前 {s['tax'].get('captcha_thinking')!r}。")
    # W-HUMAN1：人工辅助点选配置校验（开关开时名单必须非空）
    if not isinstance(s["tax"].get("captcha_human_assist", False), bool):
        raise ConfigError(
            f"tax.captcha_human_assist 必须是 true/false（bool），当前 {s['tax'].get('captcha_human_assist')!r}。")
    _cha_ids = s["tax"].get("captcha_human_assist_open_ids", [])
    if not isinstance(_cha_ids, list) or any(not isinstance(x, str) or not x.strip() for x in _cha_ids):
        raise ConfigError("tax.captcha_human_assist_open_ids 必须是非空字符串列表。")
    # W-HUMAN1 群通道（12-11 02:0x）：求助发申请所在群、可协助人 = Y 门复核名单 ∪ 本键，
    # 故开关开启不再强制本键非空（复核名单兜底）。
    _cha_to = s["tax"].get("captcha_human_assist_timeout_sec", 300)
    if not isinstance(_cha_to, int) or isinstance(_cha_to, bool) or not (30 <= _cha_to <= 900):
        raise ConfigError("tax.captcha_human_assist_timeout_sec 必须是整数 30–900。")
    _cha_mc = s["tax"].get("captcha_human_assist_max_cands", 8)
    if not isinstance(_cha_mc, int) or isinstance(_cha_mc, bool) or not (4 <= _cha_mc <= 10):
        raise ConfigError("tax.captcha_human_assist_max_cands 必须是整数 4–10。")
    if not isinstance(s["tax"].get("captcha_human_assist_stop_after_pass", False), bool):
        raise ConfigError(
            f"tax.captcha_human_assist_stop_after_pass 必须是 true/false（bool），当前 {s['tax'].get('captcha_human_assist_stop_after_pass')!r}。")
    # W-CodeFirst：群优先窗口值域（0=跳过独占立即私聊）
    _sgf = s["tax"].get("sms_group_first_sec", 60)
    if not isinstance(_sgf, int) or isinstance(_sgf, bool) or not (0 <= _sgf <= 3600):
        raise ConfigError("tax.sms_group_first_sec 必须是整数 0–3600（0=跳过独占立即私聊）。")
    # W-CAP13-A：自动重登配置校验
    if not isinstance(s["tax"].get("auto_relogin", False), bool):
        raise ConfigError(
            f"tax.auto_relogin 必须是 true/false（bool），当前 {s['tax'].get('auto_relogin')!r}。")
    # W-CAP22 步骤 3：会话模式 + 冲突校验（两种模式不打架）
    _mode = str(s["tax"].get("session_mode") or "persistent")
    if _mode not in ("persistent", "on_demand"):
        raise ConfigError(
            f"tax.session_mode 只能是 persistent|on_demand，当前 {_mode!r}。")
    if _mode == "on_demand":
        if s["tax"].get("auto_relogin", False):
            raise ConfigError(
                "tax.session_mode=on_demand 与 tax.auto_relogin=true 冲突：按需登录模式下掉线由"
                "下一单开工时登录，静默自动重登必须关闭（tax.auto_relogin: false）。")
        if int(s["tax"].get("keepalive_sec") or 0) > 0:
            raise ConfigError(
                "tax.session_mode=on_demand 与保活探测冲突：任务后即退出，常驻探测没有意义，"
                "必须置 tax.keepalive_sec: 0 关闭。")
    for _k, _lo in (("auto_relogin_min_gap_sec", 0), ("auto_relogin_timeout_sec", 30)):
        if not isinstance(s["tax"].get(_k), (int, float)) or s["tax"].get(_k) < _lo:
            raise ConfigError(f"tax.{_k} 必须是 ≥{_lo} 的数，当前 {s['tax'].get(_k)!r}。")
    _mph = s["tax"].get("auto_relogin_max_per_hour", 2)
    if not isinstance(_mph, int) or _mph < 1:
        raise ConfigError(f"tax.auto_relogin_max_per_hour 必须是 ≥1 的整数，当前 {_mph!r}。")
    # W-CAP18：掉线通知私聊开关强制 bool（写成 "false" 字符串会被当真值）
    if not isinstance((s.get("feishu") or {}).get("notify_offline_p2p", False), bool):
        raise ConfigError("feishu.notify_offline_p2p 必须是 true/false（bool）。")
    if not isinstance(fs.get("queue_notice", True), bool):
        raise ConfigError("feishu.queue_notice 必须是 true/false（bool）。")
    for _k in ("captcha_ocr_timeout_sec", "captcha_recognize_timeout_sec", "captcha_min_dist_px"):
        if not isinstance(s["tax"].get(_k), (int, float)) or s["tax"].get(_k) <= 0:
            raise ConfigError(f"tax.{_k} 必须是正数，当前 {s['tax'].get(_k)!r}。")
    _mma = s["tax"].get("captcha_auto_max_attempts", 2)
    if not isinstance(_mma, int) or not (1 <= _mma <= 3):
        raise ConfigError(f"tax.captcha_auto_max_attempts 必须是 1–3 的整数，当前 {_mma!r}。")
    # W-CAP14：在场窗/OCR 重试（captcha_human_wait_sec 显式设置才校验）
    if s["tax"].get("captcha_human_wait_sec") is not None and (
            not isinstance(s["tax"]["captcha_human_wait_sec"], (int, float))
            or s["tax"]["captcha_human_wait_sec"] <= 0):
        raise ConfigError("tax.captcha_human_wait_sec 必须是正数。")
    _pres = s["tax"].get("captcha_human_presence_sec", 60)
    if not isinstance(_pres, (int, float)) or _pres < 0:
        raise ConfigError("tax.captcha_human_presence_sec 必须是非负数（0=关闭）。")
    _gap = s["tax"].get("captcha_ocr_retry_gap_sec", 2)
    if not isinstance(_gap, (int, float)) or _gap < 0:
        raise ConfigError("tax.captcha_ocr_retry_gap_sec 必须是非负数。")
    _ocr = s["tax"].get("captcha_ocr_retries", 2)
    if not isinstance(_ocr, int) or not (1 <= _ocr <= 3):
        raise ConfigError(f"tax.captcha_ocr_retries 必须是 1–3 的整数，当前 {_ocr!r}。")
    ids_set = set(ids)
    for oid, eid in (fs.get("user_entity_defaults") or {}).items():
        if eid not in ids_set:
            raise ConfigError(f"feishu.user_entity_defaults: {oid} → {eid} 不是 settings.yaml 里的主体")

    # D-1 = b：复核（Y → 提交开票）只认财务。W-CAP20：全局 feishu.finance_open_ids ∪ 各主体
    # （含旧结构内联值）并集非空即可，不再要求每个主体单独配；approvers 仍可作额外复核人。
    # 仅当本机确实用飞书流程（配了 app_id）时强制；纯 CLI/测试 fixture 不带 app_id 不受影响。
    if str(s["feishu"].get("app_id") or "").strip():
        extra = [x for x in (fs.get("approvers") or []) if x]
        union = {x for x in (fs.get("finance_open_ids") or []) if x}
        for e in ents:
            union |= {x for x in (e.get("finance_open_ids") or []) if x}
        if not union and not extra:
            raise ConfigError(
                "未配置任何财务 open_id（全局 feishu.finance_open_ids ∪ 主体 finance_open_ids 为空）："
                "复核（Y → 提交开票）只认财务，必须至少配一个财务 open_id（或全局 feishu.approvers）。"
            )

    bt = s.get("bitable") or {}
    if bt.get("enabled") and not (bt.get("app_token") and bt.get("table_id")):
        raise ConfigError("bitable.enabled=true 时必须填 app_token 与 table_id（从多维表 URL 复制）")
    # W-CAP21 ③：列名口径（字段接口读不到时的兜底）。表改名完成后置 finance。
    naming = bt.get("field_naming", "legacy")
    if naming not in ("legacy", "finance"):
        raise ConfigError(f"bitable.field_naming 只能是 legacy / finance，当前: {naming!r}")

    # W-CAP20 步骤 2 必补：启动即读一遍 items.<id>.yaml / buyers.yaml，
    # 未知字段/缺 name 等文件问题在这里就报（而不是等第一封申请才炸）。
    if s.get("_settings_path"):
        for e in ents:
            try:
                load_items_file(s, e["entity_id"])
            except ConfigError:
                raise
        load_buyers(s)


# ---------- 飞书会话规则（兼容未经 load_settings 补默认值的 dict） ----------
def feishu_allowed_chat(s: dict, chat_id: str) -> bool:
    allow = (s.get("feishu") or {}).get("allowed_chats") or []
    return not allow or chat_id in allow


def feishu_allowed_user(s: dict, open_id: str) -> bool:
    allow = (s.get("feishu") or {}).get("allowed_users") or []
    return not allow or open_id in allow


def entity_for_user(s: dict, open_id: str) -> dict | None:
    """私聊发信人的默认主体（user_entity_defaults），没有则 None。"""
    eid = ((s.get("feishu") or {}).get("user_entity_defaults") or {}).get(open_id)
    return get_entity(s, eid) if eid else None


# ---------- 复核 / 确认 的人员范围（D-1 = b） ----------
def bot_display_name(s: dict) -> str:
    """机器人群内显示名（W2 文案 @它 用）。缺省「自动开票机器人」。"""
    return str((s.get("feishu") or {}).get("bot_name") or "自动开票机器人")


def finance_open_ids(s: dict, entity: dict | None) -> list[str]:
    """某主体的财务 open_id 列表（去空、去重、保序）。

    W-CAP20 步骤 1：新增全局 `feishu.finance_open_ids`（旧结构转换时主体值并入），
    取数收口在这里——主体值 ∪ 全局值，行为不变（全局键缺省空）。
    """
    out: list[str] = []
    for x in ((entity or {}).get("finance_open_ids") or []):
        if x and x not in out:
            out.append(x)
    for x in ((s.get("feishu") or {}).get("finance_open_ids") or []):
        if x and x not in out:
            out.append(x)
    return out


# ---------- W-CAP20 步骤 1：主体数据取数函数（只重构不改行为） ----------
# 所有主体字段的读取点一律走这里；本步内部仍读旧字段，步骤 2 换新结构时只改这里。

def code_chat_id(s: dict, entity: dict | None = None) -> str:
    """短信码接收群（验证码接收中心）。

    W-CAP20：entity 挂了自然人且自然人配了 code_chat_id → 用之；否则回落旧位置 login.code_chat_id。
    entity 不传时 = 全局回落（历史调用点行为不变）。
    """
    p = _person_of(s, entity)
    if p and str(p.get("code_chat_id") or "").strip():
        return str(p["code_chat_id"])
    return (s.get("login") or {}).get("code_chat_id") or ""


def code_senders(s: dict, entity: dict | None = None) -> list[str]:
    """该自然人登记的发码机器人 app_id（W-CAP22 步骤1；不回落）。
    未登记 → 空列表（登录自检阶段失败，不进登录页）。"""
    p = _person_of(s, entity)
    if not p:
        return []
    return [str(c.get("app_id") or "") for c in (p.get("code_senders") or [])
            if str(c.get("app_id") or "").strip()]


def entity_username(s: dict, entity: dict) -> str:
    """税局登录账号：自然人 username 优先，旧结构内联回落。"""
    p = _person_of(s, entity)
    if p and p.get("username"):
        return str(p["username"])
    return str((entity or {}).get("username") or "")


def entity_password_key(s: dict, entity: dict) -> str:
    """税局密码 keyring 键名：自然人优先，旧结构内联回落。"""
    p = _person_of(s, entity)
    if p and p.get("password_key"):
        return str(p["password_key"])
    return str((entity or {}).get("password_key") or "")


def credential_source(s: dict, entity: dict) -> str:
    """账密来源（config check 用）：person / entity / 缺。"""
    if _person_of(s, entity) and _person_of(s, entity).get("username"):
        return "person"
    if (entity or {}).get("username"):
        return "entity"
    return "缺"


# ---------- W-CAP20 步骤 2：items.<entity_id>.yaml / buyers.yaml（config 目录随 settings 所在目录） ----------
_ITEM_FIELDS = {"name", "tax_category", "tax_code", "tax_rate", "aliases", "freight", "verified",
                "missing_in_bureau", "scanned_at", "duplicates"}
_BUYER_FIELDS = {"name", "aliases", "tax_id", "default_invoice_type", "address", "phone", "bank", "account"}


def _config_dir(s: dict) -> Path:
    if not s.get("_settings_path"):
        # W-CAP20 收尾：未落盘的 dict（测试替身世界）不摸真实 config/——生产 dict 由
        # load_settings 恒置 _settings_path，不受影响。
        raise ConfigError("settings 未落盘（无 _settings_path），无法定位 config 目录")
    return Path(s["_settings_path"]).parent


def items_file_path(s: dict, entity_id: str) -> Path:
    return _config_dir(s) / f"items.{entity_id}.yaml"


def load_items_file(s: dict, entity_id: str) -> list[dict] | None:
    """读 config/items.<entity_id>.yaml；文件不存在/替身世界（无 _settings_path）→ None（回落内联）。未知字段/缺 name 报错。"""
    try:
        f = items_file_path(s, entity_id)
    except ConfigError:
        return None
    if not f.exists():
        return None
    raw = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
    items = raw.get("items")
    if not isinstance(items, list) or not items:
        raise ConfigError(f"{f} 缺少 items 列表。")
    for it in items:
        unknown = set(it or {}) - _ITEM_FIELDS
        if unknown:
            raise ConfigError(f"{f} 项目 {it.get('name')!r} 有未知字段：{sorted(unknown)}（允许：{sorted(_ITEM_FIELDS)}）")
        if not str(it.get("name") or "").strip():
            raise ConfigError(f"{f} 某个项目缺 name。")
    return items


def entity_item_entries(s: dict, entity: dict) -> tuple[list[dict] | None, str]:
    """(items 结构化条目, 来源)；来源 = items.yaml | inline | 无。items.yaml 优先，缺失回落内联。"""
    entries = load_items_file(s, entity["entity_id"])
    if entries is not None:
        return entries, "items.yaml"
    if entity.get("items"):
        return None, "inline"
    return None, "无"


def entity_items(s: dict, entity: dict) -> list[str]:
    """项目信息维护库白名单（库内名称）。items.<id>.yaml 优先，缺失回落内联 entities[].items。"""
    entries, source = entity_item_entries(s, entity)
    if source == "items.yaml":
        return [str(it["name"]) for it in entries]
    return list((entity or {}).get("items") or [])


def entity_item_aliases(s: dict, entity: dict) -> dict:
    """群里习惯叫法 → 库内名称。items.yaml 时由各项目 aliases 汇出，否则内联 item_aliases。"""
    entries, source = entity_item_entries(s, entity)
    if source == "items.yaml":
        out: dict[str, str] = {}
        for it in entries:
            for a in (it.get("aliases") or []):
                if a:
                    out[str(a)] = str(it["name"])
        return out
    return dict((entity or {}).get("item_aliases") or {})


def entity_item_rates(s: dict, entity: dict) -> dict:
    """库内名称 → 税率。items.yaml 时取各项目 tax_rate（null=不补 → 不进表），否则内联 item_rates。"""
    entries, source = entity_item_entries(s, entity)
    if source == "items.yaml":
        out: dict[str, float] = {}
        for it in entries:
            if it.get("tax_rate") is not None:
                out[str(it["name"])] = float(it["tax_rate"])
        return out
    return dict((entity or {}).get("item_rates") or {})


def entity_freight_items(s: dict, entity: dict) -> list[str]:
    """运输类项目（触发货物运输特定信息）。items.yaml 时取 freight: true 的项目名。"""
    entries, source = entity_item_entries(s, entity)
    if source == "items.yaml":
        return [str(it["name"]) for it in entries if it.get("freight")]
    return list((entity or {}).get("freight_items") or [])


def entity_items_verified_count(s: dict, entity: dict) -> int:
    """已验证项目数（items.yaml 的 verified: true；内联来源没有该概念 → 0）。"""
    entries, source = entity_item_entries(s, entity)
    if source == "items.yaml":
        return sum(1 for it in entries if it.get("verified"))
    return 0


def item_pending_code(s: dict, entity_id: str, name: str) -> bool:
    """W-CAP20 收尾：该项目是否「税收分类编码待人工确定」（同名多行扫描折叠后 tax_code 空
    且带 duplicates）。True → 解析期直接拒（不让财务白确认一次 Y）。"""
    try:
        entries = load_items_file(s, entity_id)
    except ConfigError:
        return False
    if not entries:
        return False
    for e in entries:
        if e.get("name") == name and not str(e.get("tax_code") or "").strip() and e.get("duplicates"):
            return True
    return False


def entity_item_codes(s: dict, entity: dict) -> dict:
    """库内同名多条时 名称 → 消歧编码。items.yaml：只让 verified:true 的项目参与消歧
    （未核实的 tax_code 拿去点行有开错风险）；内联回落 entities[].item_codes。"""
    entries, source = entity_item_entries(s, entity)
    if source == "items.yaml":
        out: dict[str, str] = {}
        for it in entries:
            if it.get("tax_code") and it.get("verified"):
                out[str(it["name"])] = str(it["tax_code"])
        return out
    return dict((entity or {}).get("item_codes") or {})


def entity_default_tax_rate(s: dict, entity: dict):
    """整主体兜底税率；未配返回 None（parser 的缺税率报错语义不变）。"""
    v = (entity or {}).get("default_tax_rate")
    return None if v is None else float(v)


def current_entity_id(s: dict, body_text: str) -> str | None:
    """W-CAP20 rev2：当前身份 = 用配置主体全名去正文匹配 → entity_id；匹配不到 None（不猜）。"""
    for e in s.get("entities") or []:
        name = str(e.get("name") or "").strip()
        if name and name in (body_text or ""):
            return e.get("entity_id")
    return None


def all_code_chat_ids(s: dict) -> list[str]:
    """所有取码群（W-CAP20）：各自然人 code_chat_id ∪ 旧位置 login.code_chat_id。
    通知目标排除集合用——验证码群只读不写，一个都不能漏。"""
    out: list[str] = []
    for p in s.get("natural_persons") or []:
        cid = str(p.get("code_chat_id") or "").strip()
        if cid and cid not in out:
            out.append(cid)
    old = str((s.get("login") or {}).get("code_chat_id") or "").strip()
    if old and old not in out:
        out.append(old)
    return out


def entity_login_role(s: dict, entity: dict) -> str:
    """身份类型弹窗选的角色。现在 = tax.login_role 缺省「开票员」；
    步骤 3 起主体 login_role 优先、回落全局。"""
    return str((entity or {}).get("login_role")
               or (s.get("tax") or {}).get("login_role") or "开票员")


def entity_aliases(s: dict, entity: dict) -> list[str]:
    """主体别名（群里简称命中）。"""
    return list((entity or {}).get("aliases") or [])


def _masked_text(entity: dict, text: str) -> str:
    """W-CAP20 exclude_words 规则：先把文本里的排除词抹成占位符，再拿去匹配该主体的名称/别名，
    避免正文里无关词（如别家主体名）把别名命中污染。"""
    masked = text
    for w in (entity or {}).get("exclude_words") or []:
        if w:
            masked = masked.replace(str(w), "\x00")
    return masked


def reviewer_open_ids(s: dict, entity: dict | None) -> list[str]:
    """「Y」（→ 提交开票）的白名单：主体 finance_open_ids + 全局 feishu.approvers。

    **不含申请人**，也不复用 feishu.allowed_users（那是"谁能申请"，不是"谁能批"）。
    返回空列表时调用方必须 fail-closed（ApproveWaiter 空列表 = 拒绝所有人）。
    """
    out = finance_open_ids(s, entity)
    for x in ((s.get("feishu") or {}).get("approvers") or []):
        if x and x not in out:
            out.append(x)
    return out


def confirm_open_ids(s: dict, entity: dict | None, applicant_open_id: str | None) -> list[str]:
    """「确认」（parsed → confirmed）的白名单：申请人本人 + 财务 + approvers（D-1 = b）。"""
    out: list[str] = []
    if applicant_open_id:
        out.append(applicant_open_id)
    for x in reviewer_open_ids(s, entity):
        if x not in out:
            out.append(x)
    return out


# ---------- 选择器 ----------
def selectors_dir(s: dict) -> Path:
    return ROOT / s["paths"]["selectors_dir"]


def load_selectors(s: dict, name: str) -> dict:
    f = selectors_dir(s) / f"{name}.json"
    if not f.exists():
        raise ConfigError(
            f"缺少选择器文件 {f}。登录页选择器已随项目提供；蓝字/红字页需登录后运行 "
            f"`python runner.py scout blue` 导出 DOM 再固化（见方案 Phase 1b）。"
        )
    return json.loads(f.read_text(encoding="utf-8"))


# ---------- 路径 ----------
def data_dir(s: dict) -> Path:
    return ROOT / s["paths"]["data_dir"]


def backup_dir(s: dict) -> Path:
    """W-CAP21 ①b：ledger 备份目录（purge --apply 自动备份 + 清单 json）。"""
    return data_dir(s) / "backup"


def run_dir(s: dict) -> Path:
    """运行期文件目录（auto-relogin pid 等）。"""
    return data_dir(s) / "run"


def taskctl_registry(s: dict) -> Path | None:
    """taskctl 任务登记文件（W-CAP21 上线返修2：purge 并发守卫优先读）。
    settings paths.taskctl_registry 置空 = 跳过登记。"""
    v = (s.get("paths") or {}).get("taskctl_registry") or ""
    return Path(v) if v else None


def logs_dir(s: dict) -> Path:
    return ROOT / s["paths"]["logs_dir"]


def ledger_path(s: dict) -> Path:
    return ROOT / s["paths"]["ledger_file"]


def profile_dir(s: dict, entity_id: str) -> Path:
    return data_dir(s) / "browser-profile" / entity_id


def inbox_dir(s: dict) -> Path:
    return data_dir(s) / "inbox"


def issued_dir(s: dict) -> Path:
    return data_dir(s) / "issued"


def scout_dir(s: dict) -> Path:
    return data_dir(s) / "scout"


def ensure_dirs(s: dict) -> None:
    for d in (logs_dir(s), inbox_dir(s), issued_dir(s), scout_dir(s), data_dir(s) / "browser-profile",
              backup_dir(s), run_dir(s)):
        d.mkdir(parents=True, exist_ok=True)


# ---------- 主体 ----------
def get_entity(s: dict, entity_id: str | None) -> dict:
    if not entity_id:
        return default_entity(s)
    for e in s["entities"]:
        if e["entity_id"] == entity_id:
            return e
    raise ConfigError(f"未知主体 {entity_id!r}，可选：" + ", ".join(e["entity_id"] for e in s["entities"]))


def default_entity(s: dict) -> dict:
    for e in s["entities"]:
        if e.get("is_default"):
            return e
    raise ConfigError("未指定主体且没有 is_default 主体。请在命令行加 --entity 或在 settings.yaml 标记默认主体。")


def resolve_entity(s: dict, text: str) -> dict | None:
    """按 entity_id 精确 / 全名包含 / 文本是名称子串 / aliases 命中；命中多个返回 None（需人工指明）。

    群消息里的简称（如 "乙贸易"）要稳定命中，推荐在 settings.yaml 给主体配 aliases。
    """
    t = (text or "").strip()
    if not t:
        return None
    exact = [e for e in s["entities"] if e["entity_id"] == t]
    if exact:
        return exact[0]

    def hit(e: dict) -> bool:
        masked = _masked_text(e, t)
        name = e.get("name", "")
        if name and (name in masked or masked in name):
            return True
        return any(a and a in masked for a in entity_aliases(s, e))

    hits = [e for e in s["entities"] if hit(e)]
    return hits[0] if len(hits) == 1 else None


# ---------- W-CAP20 步骤 2：config/buyers.yaml（购买方库） ----------
def buyers_file_path(s: dict) -> Path:
    return _config_dir(s) / "buyers.yaml"


def load_buyers(s: dict) -> list[dict]:
    """读 config/buyers.yaml；文件不存在/替身世界（无 _settings_path）→ []（购买方信息全靠申请自带，行为同旧版）。未知字段报错。"""
    try:
        f = buyers_file_path(s)
    except ConfigError:
        return []
    if not f.exists():
        return []
    raw = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
    buyers = raw.get("buyers")
    if not isinstance(buyers, list):
        raise ConfigError(f"{f} 缺少 buyers 列表。")
    for b in buyers:
        unknown = set(b or {}) - _BUYER_FIELDS
        if unknown:
            raise ConfigError(f"{f} 购买方 {b.get('name')!r} 有未知字段：{sorted(unknown)}（允许：{sorted(_BUYER_FIELDS)}）")
        if not str(b.get("name") or "").strip():
            raise ConfigError(f"{f} 某个购买方缺 name。")
        if b.get("tax_id") and not str(b["tax_id"]).strip():
            raise ConfigError(f"{f} 购买方 {b['name']} 的 tax_id 是空白。")
        dit = b.get("default_invoice_type")
        if dit is not None and dit not in ("special", "general"):
            raise ConfigError(f"{f} 购买方 {b['name']} default_invoice_type 必须是 special|general。")
    return buyers


def buyer_lookup(s: dict, name: str) -> dict | None:
    """按购买方名称/别名匹配 buyers.yaml：精确相等优先，其次「申请里写了全名包含库名」；
    命中多个 → None（宁可让申请补税号，不猜）。"""
    t = (name or "").strip()
    if not t:
        return None
    buyers = load_buyers(s)
    exact: list[dict] = []
    contains: list[dict] = []
    for b in buyers:
        keys = [str(b.get("name") or "")] + [str(a) for a in (b.get("aliases") or []) if a]
        keys = [k for k in keys if k]
        if any(k == t for k in keys):
            exact.append(b)
        elif any(k in t for k in keys):
            contains.append(b)
    if len(exact) == 1:
        return exact[0]
    if not exact and len(contains) == 1:
        return contains[0]
    return None


def buyer_default_invoice_type(s: dict, buyer: dict | None) -> str | None:
    """购买方默认票种（buyers.yaml）；未配/非库内购买方 → None。"""
    dit = (buyer or {}).get("default_invoice_type")
    return dit if dit in ("special", "general") else None


# ---------- W-CAP20 步骤 2：runner config check 数据侧 ----------
def config_check(s: dict) -> tuple[list[list[str]], list[str]]:
    """逐主体检查行 + 问题清单（缺必需项进 problems，调用方 rc=1）。不打任何敏感值。

    列：主体/自然人/账密来源/取码群已配/项目数/已验证数/项目来源/别名数/默认
    """
    rows: list[list[str]] = []
    problems: list[str] = []
    ents = s.get("entities") or []
    for e in ents:
        eid = e.get("entity_id") or "?"
        p = _person_of(s, e)
        # 悬空 person_id 已由 validate 拦，这里再兜一层
        if e.get("person_id") and not p:
            problems.append(f"{eid}: person_id {e['person_id']!r} 悬空")
        src = credential_source(s, e)
        if src == "缺":
            problems.append(f"{eid}: 缺登录凭据（person_id 或 username/password_key）")
        try:
            entries, source = entity_item_entries(s, e)
            n_items = len(entity_items(s, e))
            n_verified = entity_items_verified_count(s, e)
        except ConfigError as err:
            problems.append(f"{eid}: {err}")
            entries, source, n_items, n_verified = None, "错误", 0, 0
        try:
            n_aliases = len(entity_aliases(s, e)) + len(entity_item_aliases(s, e))
        except ConfigError as err:
            problems.append(f"{eid}: {err}")
            n_aliases = 0
        rows.append([
            eid + (" ★" if e.get("is_default") else ""),
            str(p.get("person_id")) if p else "-",
            src,
            "是" if code_chat_id(s, e).strip() else "否",
            str(n_items),
            str(n_verified),
            source,
            str(n_aliases),
            "是" if e.get("is_default") else "",
        ])
    fins: set[str] = {x for x in ((s.get("feishu") or {}).get("finance_open_ids") or []) if x}
    for e in ents:
        fins |= {x for x in (e.get("finance_open_ids") or []) if x}
    # W-CAP22 步骤1：发码机器人登记（WARN 不挡 config check；登录自检阶段才硬失败）。
    # 放在「财务白名单」汇总行之前，保持末行 = 汇总（调用方按末行取数）。
    for p in s.get("natural_persons") or []:
        pid = p.get("person_id") or "?"
        senders = p.get("code_senders") or []
        if not senders:
            rows.append(["发码机器人", pid, "未登记（WARN：该自然人登录自检会失败）", "", "", "", "", "", ""])
            continue
        name = p.get("name") or ""
        tail = name[-2:] if len(name) >= 2 else name
        for c in senders:
            nm = str(c.get("name") or "")
            if nm and tail and tail not in nm:
                problems.append(f"自然人 {pid}: code_senders 登记名 {nm!r} 未包含姓名末两字 {tail!r}（请改成如「{tail}的手机」）")
        rows.append(["发码机器人", pid, f"{len(senders)} 个（已登记）", "", "", "", "", "", ""])
    rows.append(["财务白名单", f"{len(fins)} 人", "", "", "", "", "", "", ""])
    return rows, problems
