"""敏感信息脱敏：日志、审计 detail、快照共用一套规则。

设计取舍：
- 脱敏**永不抛异常**（它在记录路径上，抛异常会连带丢审计），但也不做“看起来成功”的猜测：
  认不出的类型原样返回，不做字符串化，避免把对象内存地址误当数据。
- 键名匹配优先于值匹配：命中 ``token/password/secret`` 等键，整值替换，不尝试解析结构。
- 值匹配只处理明确的凭据形态（``Bearer xxx``、``token=xxx``），避免误伤普通业务字段。
"""

from __future__ import annotations

import re
from typing import Any, Final

REDACTED: Final = "***"

# 键名包含即脱敏（小写比较，子串匹配）
SENSITIVE_KEY_PARTS: Final[tuple[str, ...]] = (
    "token",
    "password",
    "passwd",
    "secret",
    "api_key",
    "apikey",
    "private_key",
    "passphrase",
    "credential",
    "authorization",
    "cookie",
    "session_id",
)

# 值形态：Bearer <token> / token=xxx / "password": "xxx"
_BEARER_RE = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._\-+/=]{4,}")
_KV_RE = re.compile(
    r"(?i)\b(token|password|passwd|secret|api_key|apikey|passphrase)\s*[=:]\s*"
    r"(\"[^\"]*\"|'[^']*'|[^\s,;&]+)"
)
# 连接串里的 userinfo 密码段：redis://:pw@host / postgres://user:pw@host
# 键名不含 token/password 时（如 redis_url）也能拦住，保留协议与主机便于排障。
# 密码段允许包含 ``@``（贪婪匹配到最后一个 ``@``），不含 ``/``。
_URL_CREDS_RE = re.compile(r"(?i)\b([a-z][a-z0-9+.\-]*://)([^/@\s:]*):([^/\s]+)@")

_MAX_DEPTH: Final = 6


def is_sensitive_key(key: str) -> bool:
    """键名是否为敏感字段（子串匹配，大小写不敏感）。"""
    low = key.lower()
    return any(part in low for part in SENSITIVE_KEY_PARTS)


def redact_text(text: str) -> str:
    """脱敏自由文本（日志行、错误消息、连接串）。"""
    if not isinstance(text, str) or not text:
        return text
    out = _BEARER_RE.sub(lambda m: f"{m.group(1)} {REDACTED}", text)
    out = _URL_CREDS_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}:{REDACTED}@", out)
    return _KV_RE.sub(lambda m: f"{m.group(1)}={REDACTED}", out)


def redact(value: Any, *, _depth: int = 0) -> Any:
    """递归脱敏：dict 按键名、list 逐项、str 走文本规则；其他类型原样返回。"""
    if _depth > _MAX_DEPTH:
        # 超深结构不展开（防御自引用/超深嵌套），显式标记而不是静默截断
        return "<max-depth>"
    if isinstance(value, dict):
        result: dict[Any, Any] = {}
        for key, item in value.items():
            if isinstance(key, str) and is_sensitive_key(key):
                result[key] = REDACTED
            else:
                result[key] = redact(item, _depth=_depth + 1)
        return result
    if isinstance(value, (list, tuple)):
        return [redact(item, _depth=_depth + 1) for item in value]
    if isinstance(value, str):
        return redact_text(value)
    return value


def redact_headers(headers: dict[str, str]) -> dict[str, str]:
    """脱敏 HTTP 头（Authorization/X-API-Token/Cookie 等）。"""
    return {
        k: (REDACTED if is_sensitive_key(k) else redact_text(v))
        for k, v in headers.items()
    }


__all__ = [
    "REDACTED",
    "SENSITIVE_KEY_PARTS",
    "is_sensitive_key",
    "redact",
    "redact_headers",
    "redact_text",
]
