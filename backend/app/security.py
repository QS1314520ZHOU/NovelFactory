"""密钥加密与脱敏。使用 Fernet 对称加密，密钥文件位于 data/.secret.key（已 gitignore）。"""
from __future__ import annotations

import os
from cryptography.fernet import Fernet, InvalidToken

from . import config

_fernet: Fernet | None = None


def _load_key() -> bytes:
    env_key = os.environ.get("NF_SECRET_KEY")
    if env_key:
        return env_key.encode()
    if config.SECRET_KEY_FILE.exists():
        return config.SECRET_KEY_FILE.read_bytes().strip()
    key = Fernet.generate_key()
    config.SECRET_KEY_FILE.write_bytes(key)
    try:
        os.chmod(config.SECRET_KEY_FILE, 0o600)
    except OSError:
        pass
    return key


def fernet() -> Fernet:
    global _fernet
    if _fernet is None:
        _fernet = Fernet(_load_key())
    return _fernet


def encrypt_secret(value: str) -> str:
    if not value:
        return ""
    return fernet().encrypt(value.encode()).decode()


def decrypt_secret(token: str) -> str:
    if not token:
        return ""
    try:
        return fernet().decrypt(token.encode()).decode()
    except InvalidToken:
        raise ValueError("密钥无法解密：加密主密钥可能已变更")


def mask_key(api_key: str | None = None, token: str | None = None) -> str:
    """只返回掩码，任何接口都不得返回明文。"""
    raw = api_key or ""
    if not raw and token:
        try:
            raw = decrypt_secret(token)
        except ValueError:
            return "****"
    if not raw:
        return ""
    if len(raw) <= 8:
        return "****"
    return f"{raw[:3]}****{raw[-4:]}"


def redact(text: str, secrets: list[str] | None = None) -> str:
    """日志脱敏：替换任何疑似 key 与显式传入的密钥串。"""
    if not text or not isinstance(text, str):
        return text
    out = text
    for s in secrets or []:
        if s and len(s) >= 6:
            out = out.replace(s, "***REDACTED***")
    import re
    out = re.sub(r"sk-[A-Za-z0-9_\-]{6,}", "sk-***REDACTED***", out)
    out = re.sub(r"(?i)(authorization\s*[:=]\s*bearer\s+)\S+", r"\1***REDACTED***", out)
    out = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._\-]{8,}", r"\1***REDACTED***", out)
    out = re.sub(
        r"(?i)((?:api[_-]?key|x-api-key|token|secret|password|passwd|authorization)"
        r"\s*[:=]\s*)[^\s,;\"']+", r"\1***REDACTED***", out)
    out = re.sub(
        r"(?i)(\"?(?:api[_-]?key|x-api-key|token|secret|password)\"?\s*:\s*\")"
        r"[^\"]+(\")", r"\1***REDACTED***\2", out)
    return out


_SENSITIVE_KEY = None


def redact_value(value, key: str = ""):
    """递归脱敏：dict/list 嵌套值、敏感键名整值遮蔽、字符串内 key 模式脱敏。"""
    global _SENSITIVE_KEY
    if _SENSITIVE_KEY is None:
        import re
        _SENSITIVE_KEY = re.compile(
            r"(?i)api[_-]?key|x-api-key|token|secret|password|passwd|authorization|credential")
    if key and _SENSITIVE_KEY.search(key):
        return "***REDACTED***"
    if isinstance(value, dict):
        return {k: redact_value(v, str(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_value(v) for v in value]
    if isinstance(value, str):
        return redact(value)
    return value
