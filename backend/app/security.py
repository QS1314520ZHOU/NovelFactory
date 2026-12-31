"""密钥加密与脱敏。使用 Fernet 对称加密，密钥文件位于 data/.secret.key（已 gitignore）。"""
from __future__ import annotations

import os
from cryptography.fernet import Fernet, InvalidToken, MultiFernet

from . import config

_fernet: MultiFernet | None = None


def _parse_keys(raw: bytes | str) -> list[bytes]:
    """密钥串可为单个 Fernet key，或逗号/换行分隔多 key（轮换期新在前旧在后）。"""
    text = raw.decode() if isinstance(raw, bytes) else str(raw or "")
    keys = [k.strip().encode() for k in text.replace("\n", ",").split(",") if k.strip()]
    if not keys:
        raise ValueError("加密主密钥为空")
    for k in keys:
        Fernet(k)  # 校验格式，坏密钥启动即失败而非用到才炸
    return keys


def _load_keys() -> list[bytes]:
    env_key = os.environ.get("NF_SECRET_KEY")
    if env_key and env_key.strip():
        return _parse_keys(env_key)
    if config.SECRET_KEY_FILE.exists():
        return _parse_keys(config.SECRET_KEY_FILE.read_bytes())
    key = Fernet.generate_key()
    # O_EXCL 原子创建：并发首启只有一个胜出，败者读胜者密钥，不互相覆盖
    try:
        fd = os.open(config.SECRET_KEY_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return _parse_keys(config.SECRET_KEY_FILE.read_bytes())
    try:
        os.write(fd, key)
        os.fsync(fd)
    finally:
        os.close(fd)
    try:
        os.chmod(config.SECRET_KEY_FILE, 0o600)
    except OSError:
        pass
    return [key]


def fernet() -> MultiFernet:
    """MultiFernet：加密用第一把（新）密钥，解密依次尝试全部（轮换兼容）。"""
    global _fernet
    if _fernet is None:
        _fernet = MultiFernet([Fernet(k) for k in _load_keys()])
    return _fernet


def validate_secret_key() -> None:
    """启动校验：密钥可解析且能完成加解密往返，否则拒绝启动。"""
    f = fernet()
    probe = f.encrypt(b"novelfactory-key-check")
    if f.decrypt(probe) != b"novelfactory-key-check":
        raise RuntimeError("加密主密钥校验失败，拒绝启动")


def rotate_secret_value(token: str) -> str:
    """把旧密钥加密的值重加密为当前第一把密钥（MultiFernet.rotate）。"""
    if not token:
        return ""
    return fernet().rotate(token.encode()).decode()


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
    # 常见厂商密钥前缀（nvapi=NVIDIA、sk-ant/sk-proj、xai/gsk/pplx/hf 等）
    out = re.sub(
        r"(?i)\b(?:nvapi|sk-ant|sk-proj|sk|xai|gsk|pplx|hf|ghp|gho|ghu|"
        r"ghs|ghr|github_pat|AIza|AKIA|ASIA|glpat|dop_v1|sk_live|rk_live)"
        r"[-_][A-Za-z0-9_\-]{6,}",
        "***REDACTED***", out)
    out = re.sub(r"\bAIza[0-9A-Za-z_\-]{20,}", "***REDACTED***", out)
    out = re.sub(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b", "***REDACTED***", out)
    out = re.sub(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?"
                 r"(?:-----END [A-Z ]*PRIVATE KEY-----|$)",
                 "***REDACTED***", out)
    out = re.sub(r"(?i)(authorization\s*[:=]\s*(?:bearer|basic)\s+)\S+", r"\1***REDACTED***", out)
    out = re.sub(r"(?i)(\bbasic\s+)[A-Za-z0-9+/=]{8,}", r"\1***REDACTED***", out)
    out = re.sub(r"(?i)((?:cookie|set-cookie)\s*[:=]\s*)[^\r\n]+", r"\1***REDACTED***", out)
    # URI 内嵌凭据 scheme://user:pass@host
    out = re.sub(r"(?i)([a-z][a-z0-9+.-]*://)[^/@\s:]+:[^/@\s]+@", r"\1***REDACTED***@", out)
    # Fernet 密文（api_key_enc 等）整段遮蔽
    out = re.sub(r"gAAAAA[A-Za-z0-9_\-]{20,}={0,2}", "***REDACTED***", out)
    out = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._\-]{8,}", r"\1***REDACTED***", out)
    out = re.sub(
        r"(?i)((?:api[_-]?key(?:_enc)?|x-api-key|token|secret|password|passwd|authorization|cookie)"
        r"\s*[:=]\s*)[^\s,;\"']+", r"\1***REDACTED***", out)
    out = re.sub(
        r"(?i)(\"?(?:api[_-]?key(?:_enc)?|x-api-key|token|secret|password|cookie)\"?\s*:\s*\")"
        r"[^\"]+(\")", r"\1***REDACTED***\2", out)
    return out


_SENSITIVE_KEY = None


def redact_value(value, key: str = ""):
    """递归脱敏：dict/list 嵌套值、敏感键名整值遮蔽、字符串内 key 模式脱敏。"""
    global _SENSITIVE_KEY
    if _SENSITIVE_KEY is None:
        import re
        _SENSITIVE_KEY = re.compile(
            r"(?i)api[_-]?key|x-api-key|token|secret|password|passwd|"
            r"authorization|credential|cookie|execution_token|"
            r"(?:^|_)key$|private[_-]?key")
    if key and _SENSITIVE_KEY.search(key):
        return "***REDACTED***"
    if isinstance(value, dict):
        return {k: redact_value(v, str(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_value(v) for v in value]
    if isinstance(value, str):
        return redact(value)
    return value


class RedactingLogFilter:
    """全局日志脱敏 filter：msg/args/异常堆栈/stack_info 全脱敏。

    logger.exception 的堆栈由 Formatter 在 filter 之后才拼，异常消息里
    带的密钥（上游报错回显 key 等）若不处理会原样进日志文件：此处先
    格式化堆栈、脱敏后写入 exc_text 并清 exc_info，Formatter 直接用它。
    """

    def filter(self, record) -> bool:  # noqa: ANN001
        try:
            if isinstance(record.msg, str):
                record.msg = redact(record.msg)
            if record.args:
                if isinstance(record.args, dict):
                    record.args = {k: redact_value(v)
                                   for k, v in record.args.items()}
                else:
                    record.args = tuple(redact_value(a) for a in record.args)
            if getattr(record, "exc_info", None) and record.exc_info[0]:
                import traceback
                text = "".join(traceback.format_exception(
                    *record.exc_info))
                record.exc_text = redact(text)
                record.exc_info = None
            elif getattr(record, "exc_text", None):
                record.exc_text = redact(record.exc_text)
            if getattr(record, "stack_info", None):
                record.stack_info = redact(record.stack_info)
        except Exception:
            pass
        return True


def install_log_redaction() -> None:
    """给 root 与 novelfactory logger 的 handler 装脱敏 filter（幂等）。"""
    import logging
    filt = RedactingLogFilter()
    for name in (None, "novelfactory"):
        logger = logging.getLogger(name)
        for handler in logger.handlers:
            if not any(isinstance(f, RedactingLogFilter) for f in handler.filters):
                handler.addFilter(filt)
        if not any(isinstance(f, RedactingLogFilter) for f in logger.filters):
            logger.addFilter(filt)
