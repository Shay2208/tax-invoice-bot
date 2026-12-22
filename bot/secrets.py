"""凭证分级：密码 / secret 存 Windows 凭据管理器（keyring），settings.yaml 只放 key 名。

用法（runner.py secret 子命令）：
    python runner.py secret set   zhuhai_a/password     # 隐藏输入
    python runner.py secret get   zhuhai_a/password     # 只显示末 2 位
    python runner.py secret delete zhuhai_a/password
    python runner.py secret list                      # 列出 settings 里声明过的 key 是否已录入
"""
from __future__ import annotations

import getpass
import sys

import keyring
from keyring.errors import KeyringError, NoKeyringError

SERVICE = "invoice-bot"


class SecretError(Exception):
    pass


def _backend() -> str:
    try:
        return type(keyring.get_keyring()).__name__
    except Exception as e:  # noqa: BLE001
        return f"<unavailable: {e}>"


def set_secret(key: str, value: str | None = None) -> None:
    if value is None:
        value = getpass.getpass(f"输入 {key} 的值（不回显）: ")
    if not value:
        raise SecretError("值为空，已取消。")
    keyring.set_password(SERVICE, key, value)


def get_secret(key: str) -> str | None:
    try:
        return keyring.get_password(SERVICE, key)
    except (NoKeyringError, KeyringError) as e:
        raise SecretError(f"keyring 不可用（{_backend()}）: {e}") from e


def require_secret(key: str) -> str:
    v = get_secret(key)
    if v is None:
        raise SecretError(f"凭据 {key!r} 未录入。执行: python runner.py secret set {key}")
    return v


def delete_secret(key: str) -> bool:
    try:
        keyring.delete_password(SERVICE, key)
        return True
    except keyring.errors.PasswordDeleteError:
        return False


def mask(v: str | None) -> str:
    if not v:
        return "<未录入>"
    if len(v) <= 4:
        return "*" * len(v)
    return "*" * (len(v) - 2) + v[-2:]


def probe() -> tuple[bool, str]:
    """写-读-删 一个探针 key，验证凭据管理器可用。"""
    k = "__probe__"
    try:
        keyring.set_password(SERVICE, k, "ok")
        ok = keyring.get_password(SERVICE, k) == "ok"
        try:
            keyring.delete_password(SERVICE, k)
        except Exception:  # noqa: BLE001
            pass
        return ok, f"backend={_backend()}"
    except Exception as e:  # noqa: BLE001
        return False, f"{type(e).__name__}: {e}"


if __name__ == "__main__":
    print("backend:", _backend(), file=sys.stderr)
