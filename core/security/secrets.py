"""Secret 引用解析与 token ring（BATCH-30 / Q-P1-04）。

目标（SEC-P1-01）：
- 配置/凭据文件不再要求保存明文：敏感字段可写 ``env:NAME`` 或 ``file:/path``，
  由独立 Provider 在加载时解析；原始配置与快照仍保留引用并在输出时脱敏；
- Provider 可注册扩展（如外部 Vault/KMS 适配器），未注册的显式 secret scheme
  必须失败而不是被当作普通字符串悄悄放行；
- 文件后端要求权限不向其他用户开放（禁止 world 读写执行与 group 写）；
- 支持换行分隔的多 token ring（灰度轮换期间同时接受旧/新 token），
  限额 8 个并恒时比较。

本模块只依赖标准库：core 不反向依赖 config/run。
"""

from __future__ import annotations

import hmac
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Final, Protocol, runtime_checkable

SECRET_FIELDS: Final[tuple[tuple[str, str], ...]] = (
    ("server", "auth_token"),
    ("coordination", "redis_url"),
)

# 明确像 secret 引用但未支持的 scheme：必须报错，避免误把 ``vault:...``
# 当明文 token 使用；普通 URL（redis://、https://）不在其中，保持兼容。
_UNSUPPORTED_SCHEMES: Final[frozenset[str]] = frozenset(
    {
        "vault",
        "secret",
        "kms",
        "aws-sm",
        "gcp-sm",
        "azure-kv",
        "hsm",
        "sops",
    }
)
_MAX_SECRET_BYTES: Final = 64 * 1024
_MAX_TOKEN_RING: Final = 8


class SecretError(RuntimeError):
    """Secret 引用非法、后端不可用或解析结果为空。"""


@runtime_checkable
class SecretProvider(Protocol):
    """自定义 secret 后端协议（例如 Vault/KMS）。"""

    scheme: str

    def resolve(self, name: str, *, base_dir: Path | None = None) -> str: ...


class EnvSecretProvider:
    """``env:NAME``：从进程环境读取；缺失/空白直接失败。"""

    scheme = "env"

    def resolve(self, name: str, *, base_dir: Path | None = None) -> str:
        del base_dir
        var_name = name.strip()
        if not var_name:
            raise SecretError("env secret reference requires a variable name")
        value = os.environ.get(var_name)
        if value is None:
            raise SecretError(f"secret environment variable {var_name!r} is not set")
        resolved = value.strip()
        if not resolved:
            raise SecretError(f"secret environment variable {var_name!r} is empty")
        return resolved


class FileSecretProvider:
    """``file:PATH``：从文件读取；相对路径以配置目录为基准，禁止过宽权限。"""

    scheme = "file"

    def resolve(self, name: str, *, base_dir: Path | None = None) -> str:
        raw = name.strip()
        if not raw:
            raise SecretError("file secret reference requires a path")
        path = Path(raw).expanduser()
        if not path.is_absolute():
            if base_dir is None:
                raise SecretError(f"relative secret file requires base_dir: {raw!r}")
            path = base_dir / path
        try:
            stat = path.stat()
        except OSError as exc:
            raise SecretError(f"secret file {path} is not readable: {exc}") from exc
        if not path.is_file():
            raise SecretError(f"secret path is not a regular file: {path}")
        if stat.st_size > _MAX_SECRET_BYTES:
            raise SecretError(
                f"secret file {path} exceeds {_MAX_SECRET_BYTES} bytes "
                f"({stat.st_size} bytes)"
            )
        mode = stat.st_mode & 0o777
        if mode & 0o007:
            raise SecretError(
                f"secret file {path} mode {mode:04o} allows other-user access; "
                "use 0600 or 0640"
            )
        if mode & 0o020:
            raise SecretError(
                f"secret file {path} mode {mode:04o} is group-writable; "
                "use 0600 or 0640"
            )
        try:
            value = path.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError) as exc:
            raise SecretError(f"secret file {path} cannot be read: {exc}") from exc
        if not value:
            raise SecretError(f"secret file {path} is empty")
        return value


class SecretResolver:
    """按 scheme 路由 secret 引用；无引用前缀的值原样返回（兼容明文/dev）。"""

    def __init__(self, providers: Mapping[str, SecretProvider] | None = None) -> None:
        self._providers: dict[str, SecretProvider] = {
            "env": EnvSecretProvider(),
            "file": FileSecretProvider(),
        }
        if providers:
            for scheme, provider in providers.items():
                key = scheme.strip().lower()
                if not key or ":" in key:
                    raise SecretError(f"invalid secret provider scheme: {scheme!r}")
                self._providers[key] = provider

    @property
    def schemes(self) -> tuple[str, ...]:
        return tuple(sorted(self._providers))

    @staticmethod
    def is_reference(value: Any) -> bool:
        if not isinstance(value, str) or ":" not in value:
            return False
        scheme, _, rest = value.partition(":")
        low = scheme.lower()
        return bool(rest) and (low in {"env", "file"} or low in _UNSUPPORTED_SCHEMES)

    def resolve(self, value: str, *, base_dir: Path | None = None) -> str:
        if not isinstance(value, str):
            raise SecretError(
                f"secret value must be a string, got {type(value).__name__}"
            )
        if not self.is_reference(value):
            return value
        scheme_raw, _, name = value.partition(":")
        scheme = scheme_raw.lower()
        provider = self._providers.get(scheme)
        if provider is None:
            if scheme in _UNSUPPORTED_SCHEMES:
                raise SecretError(
                    f"secret provider scheme {scheme!r} is not configured; "
                    f"available: {sorted(self._providers)}"
                )
            return value
        resolved = provider.resolve(name, base_dir=base_dir)
        if not isinstance(resolved, str) or not resolved.strip():
            raise SecretError(f"secret provider {scheme!r} returned an empty value")
        return resolved


def resolve_secret_fields(
    engine: Mapping[str, Mapping[str, Any]],
    *,
    resolver: SecretResolver | None = None,
    base_dir: Path | None = None,
) -> dict[str, dict[str, Any]]:
    """解析引擎配置里的敏感字段，返回副本（不改输入，不落盘解析值）。"""
    active = resolver or SecretResolver()
    result: dict[str, dict[str, Any]] = {
        section: dict(values) for section, values in engine.items()
    }
    for section, key in SECRET_FIELDS:
        values = result.get(section)
        if not isinstance(values, dict) or key not in values:
            continue
        raw = values[key]
        if isinstance(raw, str):
            values[key] = active.resolve(raw, base_dir=base_dir)
    return result


def parse_token_ring(value: str) -> tuple[str, ...]:
    """把单 token 或换行分隔的多 token 解析为去重 ring（最多 8 个）。"""
    if not isinstance(value, str):
        raise SecretError(f"auth token must be a string, got {type(value).__name__}")
    tokens: list[str] = []
    for part in value.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        token = part.strip()
        if token and token not in tokens:
            tokens.append(token)
    if len(tokens) > _MAX_TOKEN_RING:
        raise SecretError(
            f"auth token ring has {len(tokens)} tokens; maximum is {_MAX_TOKEN_RING}"
        )
    return tuple(tokens)


def token_matches(candidate: str, ring: Sequence[str]) -> bool:
    """恒时比较请求 token 与 ring 中任意一个；空 ring 返回 False。"""
    if not isinstance(candidate, str) or not candidate or not ring:
        return False
    matched = False
    for token in ring:
        matched = hmac.compare_digest(candidate, token) or matched
    return matched


__all__ = [
    "EnvSecretProvider",
    "FileSecretProvider",
    "SECRET_FIELDS",
    "SecretError",
    "SecretProvider",
    "SecretResolver",
    "parse_token_ring",
    "resolve_secret_fields",
    "token_matches",
]
