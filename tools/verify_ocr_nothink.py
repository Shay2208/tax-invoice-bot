# -*- coding: utf-8 -*-
"""W-CAP14 ①附：OCR 关思考离线验证（Chief 00:48 派）。

拿 auto/ 留痕的题面真值跑 read_chars 请求（payload 加 thinking.type=disabled），
报：整条读对 x/20（基线开思考 7/20）、中位耗时、超时/空返回数。
Key 走 keyring（zai/api_key_vlm3），不落日志。连绕 2 次 429/超时停手。
"""
import base64
import json
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bot import config as C  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
s = C.load_settings()
tax = s.get("tax", {})


def _resolve():
    from bot import secrets as BS
    base_url = (tax.get("vlm_base_url") or BS.get_secret("zai/base_url")
                or "https://api.z.ai/api/paas/v4")   # 与线上引擎 DEFAULT_BASE_URL 同源
    # Key 与线上引擎同源（bot.secrets，服务名 invoice-bot）：OCR 走的主 Key
    key = (BS.get_secret("zai/api_key") or BS.get_secret("zai/api_key_vlm") or "")
    model = tax.get("captcha_model") or "glm-5.3-flash"
    return base_url.rstrip("/"), key, model.split("@", 1)[0]


def _upscale(p: Path) -> bytes:
    # tip-big 已是放大图直接用；tip.png 走线上同款 3x 放大
    if "big" in p.stem:
        return p.read_bytes()
    from bot.captcha_eval import _upscale_tip_for_ocr
    tmp = _upscale_tip_for_ocr(str(p))
    return Path(tmp).read_bytes()


def main():
    import requests
    base_url, key, model = _resolve()
    if not key:
        print("no key")
        return
    # 真值表：程序员 12-07 02:2x 读对照图 %TEMP%\cap14_tip_sheet2.png 誊录
    #（非架构师判分口径，仅本次验证的比对基准；序号=sorted(crops) 顺序）
    TRUTH = ["椅墨秋赉", "电正魅辰", "道路襄黜", "毳云松叶", "槐辰桥鑫",
             "竹波橱劦", "璟昌波禾", "校秋竹蠹", "葬门菊吉", "白海龠鑫",
             "荷霞囊喜", "石路霜鬻", "冬盛灯龘", "多鱼黇黯", "良槐森湖",
             "鳜禄旪冬", "橱仁需水", "尉饕祥真", "李少勤禧", "黚福秋油"]
    crops = ROOT / "data" / "scout" / "captcha-dataset" / "crops"
    tips = sorted(crops.glob("*-tip-big.png"))[:20]
    if len(tips) < 20:
        tips = sorted(crops.glob("*-tip.png"))[:20]
    cases = [(p.stem.replace("-tip-big", "").replace("-tip", ""), p, TRUTH[i])
             for i, p in enumerate(tips)]
    print(f"cases {len(cases)}")
    ok = 0
    times = []
    timeouts = empties = 0
    fails = 0
    for stem, tip, truth in cases:
        b64 = base64.b64encode(_upscale(tip)).decode()
        payload = {
            "model": model, "temperature": 0, "top_p": 1,
            "thinking": {"type": "disabled"},          # 本次验证的开关
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
                {"type": "text", "text": (
                    "这张图是验证码题面条。请读出『请依次点击：』后面的全部汉字，"
                    "按顺序只输出 JSON 字符串数组，如 [\"棚\",\"仁\",\"需\",\"水\"]，"
                    "不要其他文字。")}]}],
        }
        t0 = time.time()
        try:
            r = requests.post(base_url + "/chat/completions",
                              headers={"Authorization": f"Bearer {key}"}, json=payload,
                              timeout=15)
            dt = time.time() - t0
            if r.status_code != 200:
                times.append(dt)
                empties += 1
                print(f"{stem} HTTP {r.status_code} {dt:.1f}s")
                fails += 1
                if fails >= 2:
                    print("连续 2 次失败，停手")
                    break
                continue
            data = r.json()
            text = (((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "")
            dt = time.time() - t0
            times.append(dt)
            if not text:
                empties += 1
                print(f"{stem} EMPTY {dt:.1f}s")
                continue
            arr = json.loads(text[text.index("["):text.rindex("]") + 1])
            got = "".join(str(x) for x in arr)
            hit = got == truth
            ok += hit
            print(f"{stem} {'OK ' if hit else 'MISS'} got={got} truth={truth} {dt:.1f}s")
        except Exception as e:  # noqa: BLE001
            dt = time.time() - t0
            times.append(dt)
            timeouts += 1
            fails += 1
            print(f"{stem} EXC {type(e).__name__} {dt:.1f}s")
            if fails >= 2 and timeouts >= 2:
                print("连续 2 次超时，停手")
                break
    if times:
        times.sort()
        print(f"\nresult: {ok}/{len(cases)} 整条对（基线开思考 7/20）")
        print(f"median {statistics.median(times):.1f}s  max {max(times):.1f}s  "
              f"timeout {timeouts}  empty {empties}")


if __name__ == "__main__":
    main()
