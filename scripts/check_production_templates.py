#!/usr/bin/env python3
"""Q-P2-01 生产配置模板校验 CLI（engine / RBAC）。

静态校验（默认，不要求真实 secret 文件存在）：
1. engine / RBAC 模板 JSON 可解析，且拒绝任意层级重复键；
2. engine 模板完整匹配 ``config/store.py`` 的 ``ENGINE_SCHEMA``（缺键/未知键/错类型均拒绝）；
3. ``server.auth_token`` 与 ``coordination.redis_url`` 必须是 ``env:``/``file:`` 引用，
   明文、空串与不支持的 scheme 一律失败；
4. 所有 RBAC ``tokens`` 键必须是 ``env:``/``file:`` 引用，空 tokens/重复键拒绝；
5. 非回环 ``http_host`` 下持久化路径（``jobs.db``、非空 ``logging.log_file``）必须为绝对路径；
   ``coordination`` 组按 ENGINE_SCHEMA 不含路径字段，未知键已由 schema 校验拦截。

可选 secret 文件权限检查（``--check-secret-files``）：
- 使用 ``core.security.secrets.FileSecretProvider`` 读取引用文件，0600/0640 允许，
  0644/0620/空文件/超限/缺失均失败；
- 给出 ``--secrets-root`` 时：绝对引用优先映射为 ``<root>/<basename>``（其次
  ``<root>/<去掉前导斜杠的相对路径>``），相对引用以 `<root>` 为基准目录；
  未给出时绝对引用按原路径、相对引用以模板所在目录为基准；
- 显式启用后文件缺失即失败，绝不允许“跳过”伪装为通过。

退出码：0 校验通过，1 校验失败。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Final

_WORKSPACE_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_WORKSPACE_ROOT) not in sys.path:
    sys.path.insert(0, str(_WORKSPACE_ROOT))

from task_engine.config.store import ENGINE_SCHEMA  # noqa: E402
from task_engine.core.environment_checks import is_loopback_bind  # noqa: E402
from task_engine.core.security.secrets import (  # noqa: E402
    FileSecretProvider,
    SecretError,
)

ENGINE_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ENGINE_TEMPLATE: Final = ENGINE_ROOT / "config" / "engine.production.json"
DEFAULT_RBAC_TEMPLATE: Final = ENGINE_ROOT / "config" / "rbac.production.json"
ALLOWED_SECRET_SCHEMES: Final[frozenset[str]] = frozenset({"env", "file"})
VALID_ROLES: Final[frozenset[str]] = frozenset(
    {"viewer", "operator", "approver", "admin"}
)


class _DuplicateKeyError(ValueError):
    """JSON 对象中出现重复键。"""


def _pairs_to_dict(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """拒绝 JSON 重复键，避免后者静默覆盖前者。"""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateKeyError(f"重复键 {key!r}")
        result[key] = value
    return result


def _load_json(path: Path, label: str) -> tuple[dict[str, Any] | None, list[str]]:
    """读取 JSON 对象；失败返回明确问题列表而不是抛异常。"""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        return None, [f"{label} 模板无法读取 {path}: {exc}"]
    try:
        data = json.loads(text, object_pairs_hook=_pairs_to_dict)
    except _DuplicateKeyError as exc:
        return None, [f"{label} 模板 {path} 含重复键：{exc}"]
    except json.JSONDecodeError as exc:
        return None, [f"{label} 模板 {path} 不是合法 JSON：{exc}"]
    if not isinstance(data, dict):
        return None, [
            f"{label} 模板 {path} 顶层必须是对象，实际为 {type(data).__name__}"
        ]
    return data, []


def secret_reference_error(value: Any, where: str) -> str | None:
    """校验敏感字段必须为 ``env:``/``file:`` 引用；返回问题或 None。"""
    if not isinstance(value, str):
        return f"{where} 必须是字符串 secret 引用，实际为 {type(value).__name__}"
    if not value:
        return f"{where} 不能为空，必须使用 env:/file: 引用"
    if value != value.strip():
        return f"{where} 引用不能包含首尾空白：{value!r}"
    scheme, separator, name = value.partition(":")
    if not separator:
        return f"{where} 必须使用 env:/file: secret 引用，禁止明文"
    scheme_lower = scheme.lower()
    if scheme_lower not in ALLOWED_SECRET_SCHEMES:
        return (
            f"{where} 使用不支持的 secret scheme {scheme!r}；"
            "仅支持 env:/file: 引用（禁止明文）"
        )
    if not name.strip():
        return f"{where} 的 {scheme_lower}: 引用缺少变量名或文件路径"
    if name != name.strip() or any(ch in name for ch in "\r\n"):
        return f"{where} 的 {scheme_lower}: 引用包含空白或换行"
    if scheme_lower == "env" and any(ch.isspace() for ch in name):
        return f"{where} 的 env: 变量名不能包含空白"
    return None


def _type_error(value: Any, expected: type, where: str) -> str | None:
    """与 config/store.py 同口径的严格类型检查（bool 不是 int）。"""
    if expected is float and isinstance(value, int) and not isinstance(value, bool):
        return None
    if expected is int and isinstance(value, bool):
        return f"{where} 必须是 int，实际为 bool"
    if not isinstance(value, expected):
        actual = type(value).__name__
        return f"{where} 必须是 {expected.__name__}，实际为 {actual}（{value!r}）"
    return None


def check_engine_template(path: Path) -> list[str]:
    """校验 engine 模板：JSON、ENGINE_SCHEMA、secret 引用与非回环绝对路径。"""
    data, issues = _load_json(path, "engine")
    if data is None:
        return issues

    unknown_sections = set(data) - set(ENGINE_SCHEMA)
    if unknown_sections:
        issues.append(
            f"engine 模板出现未知分组 {sorted(unknown_sections)}；"
            f"允许：{sorted(ENGINE_SCHEMA)}"
        )
    for section, schema in ENGINE_SCHEMA.items():
        if section not in data:
            issues.append(f"engine 模板缺少分组 [{section}]")
            continue
        values = data[section]
        if not isinstance(values, dict):
            issues.append(
                f"engine 模板 [{section}] 必须是对象，实际为 {type(values).__name__}"
            )
            continue
        unknown_keys = set(values) - set(schema)
        if unknown_keys:
            issues.append(
                f"engine 模板 [{section}] 出现未知配置项 {sorted(unknown_keys)}；"
                f"可选：{sorted(schema)}"
            )
        for key, expected in schema.items():
            where = f"engine 模板 {section}.{key}"
            if key not in values:
                issues.append(f"{where} 缺失（ENGINE_SCHEMA 要求键完整）")
                continue
            type_error = _type_error(values[key], expected, where)
            if type_error:
                issues.append(type_error)

    server = data.get("server")
    if isinstance(server, dict) and "auth_token" in server:
        error = secret_reference_error(
            server["auth_token"], "engine 模板 server.auth_token"
        )
        if error:
            issues.append(error)
    coordination = data.get("coordination")
    if isinstance(coordination, dict) and "redis_url" in coordination:
        error = secret_reference_error(
            coordination["redis_url"], "engine 模板 coordination.redis_url"
        )
        if error:
            issues.append(error)

    if isinstance(server, dict):
        host_value = server.get("http_host")
        host = host_value if isinstance(host_value, str) else ""
        if not is_loopback_bind(host):
            jobs = data.get("jobs")
            if isinstance(jobs, dict):
                db_value = jobs.get("db")
                if isinstance(db_value, str):
                    if not db_value.strip():
                        issues.append(
                            "engine 模板非回环监听下 jobs.db 不能为空，必须为绝对路径"
                        )
                    elif not Path(db_value).is_absolute():
                        issues.append(
                            "engine 模板非回环监听下 jobs.db 必须是绝对路径"
                            f"（当前 {db_value!r}）"
                        )
            logging_cfg = data.get("logging")
            if isinstance(logging_cfg, dict):
                log_file = logging_cfg.get("log_file")
                if isinstance(log_file, str) and log_file:
                    if not Path(log_file).is_absolute():
                        issues.append(
                            "engine 模板非回环监听下 logging.log_file 必须是绝对路径"
                            f"或空串（当前 {log_file!r}）"
                        )
    return issues


def check_rbac_template(path: Path) -> list[str]:
    """校验 RBAC 模板：非空 tokens、每项引用为 env:/file:、主体与角色合法。"""
    data, issues = _load_json(path, "rbac")
    if data is None:
        return issues

    tokens = data.get("tokens")
    if not isinstance(tokens, dict):
        return [f"rbac 模板 {path} 必须包含 tokens 对象"]
    if not tokens:
        return [f"rbac 模板 {path} tokens 不能为空"]

    for token_ref, spec in tokens.items():
        where = f"rbac 模板 tokens[{token_ref!r}]"
        error = secret_reference_error(token_ref, f"rbac 模板 tokens 键 {token_ref!r}")
        if error:
            issues.append(error)
        if not isinstance(spec, dict):
            issues.append(f"{where} 必须是对象，实际为 {type(spec).__name__}")
            continue
        subject = spec.get("subject")
        if not isinstance(subject, str) or not subject.strip():
            issues.append(f"{where}.subject 必须是非空字符串")
        roles = spec.get("roles")
        if not isinstance(roles, list) or not roles:
            issues.append(f"{where}.roles 必须是非空数组")
        elif any(
            not isinstance(role, str) or role not in VALID_ROLES for role in roles
        ):
            issues.append(f"{where}.roles 含非法角色（允许：{sorted(VALID_ROLES)}）")
    return issues


def _file_references(engine_path: Path, rbac_path: Path) -> list[tuple[str, str, Path]]:
    """提取模板中所有 ``file:`` 引用：(标签, 原引用, 模板所在目录)。"""
    refs: list[tuple[str, str, Path]] = []
    engine, _ = _load_json(engine_path, "engine")
    if engine is not None:
        server = engine.get("server")
        if isinstance(server, dict) and isinstance(server.get("auth_token"), str):
            ref = server["auth_token"]
            if ref.startswith("file:"):
                refs.append(("engine server.auth_token", ref, engine_path.parent))
        coordination = engine.get("coordination")
        if isinstance(coordination, dict) and isinstance(
            coordination.get("redis_url"), str
        ):
            ref = coordination["redis_url"]
            if ref.startswith("file:"):
                refs.append(("engine coordination.redis_url", ref, engine_path.parent))
    rbac, _ = _load_json(rbac_path, "rbac")
    if rbac is not None:
        tokens = rbac.get("tokens")
        if isinstance(tokens, dict):
            for ref in tokens:
                if isinstance(ref, str) and ref.startswith("file:"):
                    refs.append((f"rbac tokens 键 {ref!r}", ref, rbac_path.parent))
    return refs


def _resolve_secret_path(
    raw_path: str, template_dir: Path, secrets_root: Path | None
) -> Path:
    """定位 file: 引用的本地文件路径（支持 --secrets-root 映射）。"""
    raw = Path(raw_path).expanduser()
    if raw.is_absolute():
        if secrets_root is None:
            return raw
        by_basename = secrets_root / raw.name
        by_relative = secrets_root / str(raw).lstrip("/")
        if by_basename.exists():
            return by_basename
        if by_relative.exists():
            return by_relative
        return by_basename
    base = secrets_root if secrets_root is not None else template_dir
    return base / raw


def check_secret_files(
    engine_path: Path,
    rbac_path: Path,
    secrets_root: Path | None = None,
) -> list[str]:
    """显式检查所有 file: 引用的权限/内容；缺失或权限过宽即失败。"""
    provider = FileSecretProvider()
    issues: list[str] = []
    for label, reference, template_dir in _file_references(engine_path, rbac_path):
        raw_path = reference.partition(":")[2]
        candidate = _resolve_secret_path(raw_path, template_dir, secrets_root)
        try:
            provider.resolve(str(candidate))
        except SecretError as exc:
            issues.append(f"{label} 引用 {reference!r} 文件检查失败：{exc}")
    return issues


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Q-P2-01 生产配置模板校验")
    parser.add_argument(
        "--engine-template",
        default=str(DEFAULT_ENGINE_TEMPLATE),
        help="engine 生产模板路径（默认 config/engine.production.json）",
    )
    parser.add_argument(
        "--rbac-template",
        default=str(DEFAULT_RBAC_TEMPLATE),
        help="RBAC 生产模板路径（默认 config/rbac.production.json）",
    )
    parser.add_argument(
        "--check-secret-files",
        action="store_true",
        help="显式检查 file: 引用文件的权限与可读性；缺失即失败",
    )
    parser.add_argument(
        "--secrets-root",
        default=None,
        help="本地 secret 文件根目录（同时启用 --check-secret-files）",
    )
    args = parser.parse_args(argv)

    engine_path = Path(args.engine_template).expanduser()
    rbac_path = Path(args.rbac_template).expanduser()
    issues = check_engine_template(engine_path) + check_rbac_template(rbac_path)

    check_files = bool(args.check_secret_files or args.secrets_root)
    secrets_root: Path | None = None
    if check_files and not issues:
        if args.secrets_root:
            secrets_root = Path(args.secrets_root).expanduser()
            if not secrets_root.is_dir():
                issues.append(f"--secrets-root 不是目录：{secrets_root}")
        if not issues:
            issues.extend(check_secret_files(engine_path, rbac_path, secrets_root))

    if issues:
        print("生产配置模板校验失败：", file=sys.stderr)
        for issue in issues:
            print(f"  - {issue}", file=sys.stderr)
        return 1
    checked = "yes" if check_files else "no"
    print(
        f"生产配置模板校验通过：engine={engine_path} rbac={rbac_path} "
        f"secret_files_checked={checked}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
