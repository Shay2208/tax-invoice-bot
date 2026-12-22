# VLM 探针子命令测试：mock requests.post，不碰真网络/真 Key。
# 样本文件缺失时跳过（探针依赖 data/scout/captcha-dataset 本地样本）。
import pytest
from pathlib import Path

SAMPLE = Path(__file__).resolve().parent.parent / "data" / "scout" / "captcha-dataset"
MISSING = not ((SAMPLE / "crops" / "20261201-105021-tip.png").exists()
               and (SAMPLE / "crops" / "20261201-105021-bg.png").exists())

pytestmark = pytest.mark.skipif(MISSING, reason="探针样本 data/scout/captcha-dataset 不在本地")


class _Resp:
    def __init__(self, code):
        self.status_code = code


@pytest.fixture
def fake_env(monkeypatch):
    from bot import secrets as BS
    monkeypatch.setattr(BS, "get_secret", lambda k: "test-key" if k.startswith("zai/api_key") else None)


def test_vlm_probe_429(fake_env, monkeypatch, capsys):
    import runner
    monkeypatch.setattr("requests.post", lambda *a, **k: _Resp(429))
    rc = runner.main(["vlm-probe", "--model", "glm-5.3-flash", "--key-ref", "zai/api_key_vlm"])
    out = capsys.readouterr().out
    assert rc == 1
    assert "HTTP 429" in out and "is_429=True" in out
    assert "test-key" not in out  # Key 纪律：不落日志


def test_vlm_probe_200(fake_env, monkeypatch, capsys):
    import runner
    import bot.captcha_eval as ce
    # 200 路径只验证探针输出分支（引擎解析细节由 test_wcap1 覆盖），mock 掉真实 HTTP
    monkeypatch.setattr(ce.VlmExternalEngine, "recognize",
                        lambda self, t, b, ch, post_fn=None: [{"char": "山", "x": 10, "y": 20}])
    rc = runner.main(["vlm-probe", "--model", "glm-5.3-flash"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "HTTP 200" in out and "is_429=False" in out
