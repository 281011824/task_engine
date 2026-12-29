"""任务引擎统一配置目录。

集中存放三类配置，避免参数散落在 CLI、环境变量与代码常量里：

* ``engine.json`` —— 引擎级参数（监听地址、任务包、执行形态、队列、协调、日志、面板）；
* ``tasks/<task>.json`` —— 单个任务的参数与开关（可手改，引擎启动/运行期读取）；
* ``registry.json`` —— 动态注册快照（自动生成，勿手改）。

优先级：命令行参数 > ``engine.json`` > 代码默认值；任务级 ``params`` 只作用于
对应任务，且必须能通过该任务构造器或 ``params_schema`` 校验，否则启动即报错。

所有写操作走「临时文件 + ``os.replace``」的原子替换，避免读到半截 JSON。
"""

from __future__ import annotations

import contextlib
import inspect
import json
import logging
import os
import sys
import tempfile
import threading
from dataclasses import MISSING, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from task_engine.core.security.redaction import REDACTED, redact
from task_engine.core.security.secrets import (
    SECRET_FIELDS,
    SecretError,
    SecretResolver,
    record_rotation_attempt,
    record_rotation_failure,
    record_rotation_success,
    resolve_secret_fields,
)

log = logging.getLogger(__name__)

#: 配置目录（默认就是仓库里的 task_engine/config/）
CONFIG_DIR = Path(__file__).resolve().parent
ENGINE_FILE = "engine.json"
TASKS_DIR = "tasks"
REGISTRY_FILE = "registry.json"

#: 引擎包根目录（默认 /opt/plugins/task_engine）；registry 用它区分内/外部任务
_ENGINE_ROOT = Path(__file__).resolve().parent.parent

#: 内置任务目录（/opt/plugins/task_engine/tasks）：此目录下才算内部任务
_TASKS_ROOT = _ENGINE_ROOT / "tasks"

#: 任务类型标识：只允许这两种取值，与 entry 归属严格对应
TASK_TYPE_INTERNAL = "内部任务"
TASK_TYPE_EXTERNAL = "外部任务"

#: 引擎参数默认值：engine.json 缺失或省略某个键时兜底。
#: 与 ``engine.json`` 保持一致（tests/test_config.py 会守护这一点）。
_ENGINE_DEFAULTS: dict[str, dict[str, Any]] = {
    "server": {
        "http_host": "127.0.0.1",
        "http_port": 8765,
        "api_port": 8766,
        "auth_token": "",
    },
    "runtime": {
        "tasks_package": ["task_engine.tasks"],
        "only": "",
        "excluded_tasks": [],
        "watch_dirs": [],
        "scan_interval": 2.0,
        "hot_registry": True,
        "auto_start_new": False,
    },
    "execution": {"isolation": False, "worker_process": False},
    "jobs": {
        "db": "task_io_logs/jobs.db",
        "concurrency": 8,
        "lease_seconds": 300.0,
        "max_attempts": 3,
        "max_pending": 32,
        "max_queue": 100_000,
    },
    "coordination": {
        "enabled": False,
        "redis_url": "",
        "instance_id": "",
        "zone": "default",
        "capacity": 10,
        "key_prefix": "te",
    },
    "logging": {
        "daemon": False,
        "log_file": "",
        "log_max_bytes": 10 * 1024 * 1024,
        "log_backups": 5,
    },
    "panel": {"enabled": True, "refresh_interval": 1.0, "allow_engine_control": True},
    "external": {
        "heartbeat_interval": 5.0,
        "lost_factor": 3.0,
        "command_ttl_seconds": 300.0,
    },
}

#: 引擎参数的唯一 schema：未知分组/未知键一律报错（防止拼写错误被静默忽略）
ENGINE_SCHEMA: dict[str, dict[str, type]] = {
    "server": {
        "http_host": str,
        "http_port": int,
        "api_port": int,
        "auth_token": str,
    },
    "runtime": {
        "tasks_package": list,
        "only": str,
        "excluded_tasks": list,
        "watch_dirs": list,
        "scan_interval": float,
        "hot_registry": bool,
        "auto_start_new": bool,
    },
    "execution": {
        "isolation": bool,
        "worker_process": bool,
    },
    "jobs": {
        "db": str,
        "concurrency": int,
        "lease_seconds": float,
        "max_attempts": int,
        "max_pending": int,
        "max_queue": int,
    },
    "coordination": {
        "enabled": bool,
        "redis_url": str,
        "instance_id": str,
        "zone": str,
        "capacity": int,
        "key_prefix": str,
    },
    "logging": {
        "daemon": bool,
        "log_file": str,
        "log_max_bytes": int,
        "log_backups": int,
    },
    "panel": {
        "enabled": bool,
        "refresh_interval": float,
        "allow_engine_control": bool,
    },
    "external": {
        "heartbeat_interval": float,
        "lost_factor": float,
        "command_ttl_seconds": float,
    },
}

#: 引擎参数 → run.py argparse dest 的映射（只映射 run.py 真实存在的参数）
_PARSER_MAP: dict[tuple[str, str], str] = {
    ("server", "http_host"): "http_host",
    ("server", "http_port"): "http_port",
    ("server", "api_port"): "api_port",
    ("server", "auth_token"): "auth_token",
    ("runtime", "tasks_package"): "tasks_package",
    ("runtime", "only"): "only",
    ("runtime", "watch_dirs"): "watch_dir",
    ("runtime", "scan_interval"): "scan_interval",
    ("runtime", "hot_registry"): "no_hot_registry",
    ("runtime", "auto_start_new"): "auto_start_new",
    ("execution", "isolation"): "isolation",
    ("execution", "worker_process"): "worker_process",
    ("jobs", "db"): "job_db",
    ("jobs", "concurrency"): "job_concurrency",
    ("jobs", "lease_seconds"): "job_lease_seconds",
    ("jobs", "max_attempts"): "job_max_attempts",
    ("jobs", "max_pending"): "max_pending_runs",
    ("jobs", "max_queue"): "job_max_queue",
    ("coordination", "enabled"): "coordination",
    ("coordination", "redis_url"): "redis_url",
    ("coordination", "instance_id"): "instance_id",
    ("coordination", "zone"): "zone",
    ("coordination", "capacity"): "capacity",
    ("coordination", "key_prefix"): "key_prefix",
    ("logging", "daemon"): "daemon",
    ("logging", "log_file"): "log_file",
    ("logging", "log_max_bytes"): "log_max_bytes",
    ("logging", "log_backups"): "log_backups",
}

#: 任务文件里允许出现的键（无法识别的键直接报错，避免手误）
_TASK_KEYS = frozenset(
    {
        "name",
        "enabled",
        "params",
        "note",
        "module",
        "class",
        "execution",
        "source",
        "created_at",
        "updated_at",
    }
)


class ConfigError(ValueError):
    """配置文件缺字段、类型错误或出现未知键。"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _atomic_write_json(path: Path, payload: Any, *, mode: int = 0o640) -> None:
    """同目录临时文件 + os.replace：进程崩溃也不会留下半截文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{path} 不是合法 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path} 顶层必须是对象，实际为 {type(data).__name__}")
    return data


def _require(value: Any, expected: type, where: str) -> Any:
    """严格类型校验：bool 是 int 子类，必须单独排除。"""
    if expected is float and isinstance(value, int) and not isinstance(value, bool):
        return float(value)
    if expected is int and isinstance(value, bool):
        raise ConfigError(f"{where} 必须是 int，实际为 bool")
    if not isinstance(value, expected):
        raise ConfigError(
            f"{where} 必须是 {expected.__name__}，实际为 {type(value).__name__}（{value!r}）"
        )
    return value


def _restore_redacted(payload: Any, current: Any) -> Any:
    """把「读-改-写」里的 ``***`` 占位还原成当前真实值。

    面板读取的是脱敏快照；用户只改别的字段就把整份 payload 写回时，不能因为
    占位符把真实 token/密码覆盖成 ``***``。仅当提交值恰好是脱敏标记且当前值
    是同类型字符串时才还原，其余情况以提交值为准（用户确实想改成 ``***``
    需要显式改配置文件）。
    """
    if payload == REDACTED and isinstance(current, str):
        return current
    if isinstance(payload, dict):
        dict_base = current if isinstance(current, dict) else {}
        return {
            key: _restore_redacted(value, dict_base.get(key))
            for key, value in payload.items()
        }
    if isinstance(payload, list):
        list_base = current if isinstance(current, list) else []
        return [
            _restore_redacted(
                value, list_base[index] if index < len(list_base) else None
            )
            for index, value in enumerate(payload)
        ]
    return payload


def _schema_defaults(cls: type) -> dict[str, Any]:
    """从 params_schema 的 dataclass 默认值推导任务初始 params。"""
    schema = getattr(cls, "params_schema", None)
    if schema is None:
        return {}
    defaults: dict[str, Any] = {}
    for item in fields(schema) if hasattr(schema, "__dataclass_fields__") else []:
        if item.default is not MISSING:
            value = item.default
        elif item.default_factory is not MISSING:  # type: ignore[comparison-overlap]
            value = item.default_factory()  # type: ignore[misc]
        else:
            continue
        if isinstance(value, (str, int, float, bool, list, dict)) or value is None:
            defaults[item.name] = value
    return defaults


def _declared_execution(cls: type) -> str:
    try:
        from task_engine.core.execution import resolve_execution

        return resolve_execution(cls)
    except Exception:  # 配置同步不应因单个类的声明问题而中断
        return "auto"


class TaskConfig:
    """单个任务的配置视图。"""

    def __init__(self, name: str, raw: dict[str, Any]) -> None:
        self.name = name
        self.raw = raw
        self.enabled = bool(raw.get("enabled", True))
        self.params: dict[str, Any] = dict(raw.get("params") or {})
        self.note = str(raw.get("note") or "")

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, **self.raw}


def _entry_path(cls: type) -> str:
    """任务类定义文件的绝对路径（registry 的 ``entry`` 字段）。

    取不到源码位置时返回空串——registry 的入口路径是"任务从哪来"的唯一凭据，
    空值会在 ``validate_registry`` 里被当作缺失报出来，而不是猜一个路径填上。
    """
    try:
        return str(Path(inspect.getfile(cls)).resolve())
    except (TypeError, OSError):
        module = sys.modules.get(getattr(cls, "__module__", ""))
        raw = getattr(module, "__file__", "") or ""
        return str(Path(raw).resolve()) if raw else ""


def _task_type(entry: str) -> str:
    """按入口路径归属判定任务类型。

    规则：定义在 ``task_engine/tasks/`` 下 = 内部任务；其余（如
    ``/opt/plugins/video_task/app.py``、测试里的任务类）= 外部任务。
    """
    if not entry:
        return TASK_TYPE_INTERNAL
    try:
        Path(entry).relative_to(_TASKS_ROOT)
    except ValueError:
        return TASK_TYPE_EXTERNAL
    return TASK_TYPE_INTERNAL


def validate_registry(path: str | Path) -> list[str]:
    """校验 registry.json 的格式、字段完整性与任务类型规则，返回问题列表。

    检查项：JSON 可解析 / count 一致 / 每条含 name+entry+task_type /
    ``entry`` 是绝对路径且文件存在 / ``task_type`` 取值合法且与路径归属一致。
    空列表表示通过。
    """
    target = Path(path)
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"{target}: 无法解析（{type(exc).__name__}: {exc}）"]
    if not isinstance(data, dict):
        return [f"{target}: 顶层必须是对象"]
    tasks = data.get("tasks")
    if not isinstance(tasks, list):
        return [f"{target}: tasks 必须是数组"]
    issues: list[str] = []
    if data.get("count") != len(tasks):
        issues.append(
            f"{target}: count={data.get('count')} 与 tasks 数量 {len(tasks)} 不一致"
        )
    for index, task in enumerate(tasks):
        where = f"tasks[{index}]"
        if not isinstance(task, dict):
            issues.append(f"{where}: 必须是对象")
            continue
        name = task.get("name")
        if not name:
            issues.append(f"{where}: 缺少 name")
        else:
            where = f"{where}({name})"
        entry = str(task.get("entry") or "")
        kind = task.get("task_type")
        if not entry:
            issues.append(f"{where}: 缺少入口路径 entry")
        elif not os.path.isabs(entry):
            issues.append(f"{where}: entry 必须是绝对路径（{entry}）")
        elif not Path(entry).is_file():
            issues.append(f"{where}: entry 指向的文件不存在（{entry}）")
        if kind not in (TASK_TYPE_INTERNAL, TASK_TYPE_EXTERNAL):
            issues.append(
                f"{where}: task_type 必须是「{TASK_TYPE_INTERNAL}」或"
                f"「{TASK_TYPE_EXTERNAL}」（当前 {kind!r}）"
            )
        elif entry and os.path.isabs(entry):
            expected = _task_type(entry)
            if kind != expected:
                issues.append(
                    f"{where}: task_type={kind} 与 entry 归属不一致（应为 {expected}）"
                )
    return issues


class ConfigStore:
    """配置目录的读写与同步（线程安全）。"""

    def __init__(self, root: Path | str | None = None) -> None:
        self._root = Path(root).expanduser().resolve() if root else CONFIG_DIR
        self._tasks_dir = self._root / TASKS_DIR
        self._registry_path = self._root / REGISTRY_FILE
        self._lock = threading.RLock()
        self._last_registry: dict[str, Any] | None = None

    @property
    def root(self) -> Path:
        return self._root

    @property
    def tasks_dir(self) -> Path:
        return self._tasks_dir

    def ensure_dirs(self) -> None:
        self._root.mkdir(parents=True, exist_ok=True)
        self._tasks_dir.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------ 引擎参数
    def load_engine_raw(self) -> dict[str, dict[str, Any]]:
        """读取 engine.json 原文（保留 ``env:``/``file:`` 引用，不解析 secret）。"""
        return self._load_engine(resolve_secrets=False)

    def load_engine(self) -> dict[str, dict[str, Any]]:
        """读取 engine.json 并解析敏感字段引用；缺失的键用内置默认值补齐。"""
        return self._load_engine(resolve_secrets=True)

    def _load_engine(self, *, resolve_secrets: bool) -> dict[str, dict[str, Any]]:
        """读取 engine.json，缺失的键用内置默认值补齐；未知键直接报错。"""
        path = self._root / ENGINE_FILE
        raw: dict[str, Any] = {}
        if path.exists():
            raw = _read_json(path)
        # 深拷贝默认值，避免调用方修改污染全局
        result: dict[str, dict[str, Any]] = {
            section: dict(values) for section, values in _ENGINE_DEFAULTS.items()
        }
        unknown_sections = set(raw) - set(ENGINE_SCHEMA)
        if unknown_sections:
            raise ConfigError(
                f"{path} 出现未知分组 {sorted(unknown_sections)}；"
                f"可选分组：{sorted(ENGINE_SCHEMA)}"
            )
        for section, schema in ENGINE_SCHEMA.items():
            values = raw.get(section, {})
            if not isinstance(values, dict):
                raise ConfigError(f"{path} 的 [{section}] 必须是对象")
            unknown = set(values) - set(schema)
            if unknown:
                raise ConfigError(
                    f"{path} 的 [{section}] 出现未知配置项 {sorted(unknown)}；"
                    f"可选：{sorted(schema)}"
                )
            for key, expected in schema.items():
                if key in values:
                    result[section][key] = _require(
                        values[key], expected, f"{path}:{section}.{key}"
                    )
        if resolve_secrets:
            has_ref = any(
                isinstance(result.get(section), dict)
                and SecretResolver.is_reference(result[section].get(key))
                for section, key in SECRET_FIELDS
            )
            if has_ref:
                record_rotation_attempt()
            try:
                result = resolve_secret_fields(result, base_dir=self._root)
            except SecretError as exc:
                if has_ref:
                    record_rotation_failure()
                raise ConfigError(f"{path}: {exc}") from exc
            if has_ref:
                record_rotation_success()
        return result

    def parser_defaults(self) -> dict[str, Any]:
        """转换成 run.py argparse 的默认值（命令行显式传参仍优先）。"""
        engine = self.load_engine()
        out: dict[str, Any] = {}
        for (section, key), dest in _PARSER_MAP.items():
            value = engine.get(section, {}).get(key)
            if value is None:
                continue
            if dest == "no_hot_registry":
                out[dest] = not bool(value)
            elif dest == "only":
                out[dest] = value or None
            elif dest == "redis_url":
                out[dest] = value or None
            elif dest == "instance_id":
                out[dest] = value or None
            elif dest == "watch_dir":
                out[dest] = list(value)
            elif dest == "tasks_package":
                out[dest] = list(value) or None
            else:
                out[dest] = value
        return out

    def panel_settings(self) -> dict[str, Any]:
        cfg = self.load_engine_raw().get("panel", {})
        return {
            "enabled": cfg.get("enabled", True),
            "refresh_interval": cfg.get("refresh_interval", 1.0),
            "allow_engine_control": cfg.get("allow_engine_control", True),
        }

    def external_settings(self) -> dict[str, float]:
        cfg = self.load_engine_raw().get("external", {})
        return {
            "heartbeat_interval": float(cfg.get("heartbeat_interval", 5.0)),
            "lost_factor": float(cfg.get("lost_factor", 3.0)),
            "command_ttl_seconds": float(cfg.get("command_ttl_seconds", 300.0)),
        }

    # ------------------------------------------------------------------ 任务参数
    def _task_path(self, name: str) -> Path:
        if not name or "/" in name or "\\" in name or name in (".", ".."):
            raise ConfigError(f"非法任务名：{name!r}")
        return self._tasks_dir / f"{name}.json"

    def load_task_raw(
        self, name: str, *, redact_sensitive: bool = False
    ) -> dict[str, Any] | None:
        """读取任务配置原文；``redact_sensitive=True`` 时返回脱敏视图（对外接口用）。"""
        path = self._task_path(name)
        with self._lock:
            if not path.exists():
                return None
            raw = _read_json(path)
        self._validate_task(raw, str(path))
        return redact(raw) if redact_sensitive else raw

    def get_task(self, name: str) -> TaskConfig:
        raw = self.load_task_raw(name) or {"name": name, "enabled": True, "params": {}}
        return TaskConfig(name, raw)

    def save_task(self, name: str, payload: dict[str, Any]) -> dict[str, Any]:
        """合并保存任务配置；只允许已知键，防止手误写进无效字段。"""
        if not isinstance(payload, dict):
            raise ConfigError("payload 必须是对象")
        with self._lock:
            current = self.load_task_raw(name) or {"name": name}
            payload = _restore_redacted(payload, current)
            merged = dict(current)
            unknown = set(payload) - _TASK_KEYS
            if unknown:
                raise ConfigError(
                    f"未知配置项 {sorted(unknown)}；可选：{sorted(_TASK_KEYS)}"
                )
            merged.update(payload)
            merged["name"] = name
            merged["updated_at"] = _now()
            self._validate_task(merged, str(self._task_path(name)))
            _atomic_write_json(self._task_path(name), merged)
            return merged

    def _validate_task(self, raw: dict[str, Any], where: str) -> None:
        unknown = set(raw) - _TASK_KEYS
        if unknown:
            raise ConfigError(f"{where} 出现未知键 {sorted(unknown)}")
        if "enabled" in raw:
            _require(raw["enabled"], bool, f"{where}:enabled")
        if "params" in raw:
            _require(raw["params"], dict, f"{where}:params")
        if "note" in raw:
            _require(raw["note"], str, f"{where}:note")

    # ------------------------------------------------------------------ 动态注册同步
    def sync(
        self,
        services: list[Any] | None = None,
        *,
        descriptors: list[Any] | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """把当前发现/运行中的任务写入配置目录，并刷新 registry.json。

        * 新任务：创建 ``tasks/<name>.json``，``params`` 取 params_schema 默认值；
        * 已存在：只更新元数据（module/class/execution），**保留**用户改过的
          ``enabled`` / ``params`` / ``note``；
        * 容器内服务变化通过 ``services`` 反映到 registry 的 status/runs/errors。
        """
        with self._lock:
            self.ensure_dirs()
            desc_by = {getattr(d, "name", ""): d for d in (descriptors or [])}
            live = {getattr(s, "name", ""): s for s in (services or [])}
            excluded = self.excluded_tasks()
            names = sorted(
                name
                for name in set(desc_by) | set(live)
                if name and name not in excluded
            )
            entries: list[dict[str, Any]] = []

            for name in names:
                service = live.get(name)
                descriptor = desc_by.get(name)
                if service is not None:
                    cls = type(service)
                elif descriptor is not None:
                    cls = descriptor.cls
                else:
                    continue
                module = getattr(cls, "__module__", "")
                execution = _declared_execution(cls)
                source = (
                    "dynamic"
                    if service is not None and descriptor is None
                    else "discovered"
                )
                path = self._task_path(name)
                existing = None
                if path.exists():
                    existing = _read_json(path)
                    self._validate_task(existing, str(path))

                if existing is None:
                    data: dict[str, Any] = {
                        "name": name,
                        "enabled": True,
                        "params": _schema_defaults(cls),
                        "note": "",
                        "module": module,
                        "class": getattr(cls, "__name__", ""),
                        "execution": execution,
                        "source": source,
                        "created_at": _now(),
                        "updated_at": _now(),
                    }
                else:
                    data = dict(existing)
                    for key, value in (
                        ("module", module),
                        ("class", getattr(cls, "__name__", "")),
                        ("execution", execution),
                        ("source", source),
                    ):
                        if data.get(key) != value:
                            data[key] = value
                            data["updated_at"] = _now()

                if data != existing:
                    _atomic_write_json(path, data)

                entry_path = _entry_path(cls)
                entry: dict[str, Any] = {
                    "name": name,
                    "module": module,
                    "class": getattr(cls, "__name__", ""),
                    "entry": entry_path,
                    "task_type": _task_type(entry_path),
                    "execution": execution,
                    "source": data.get("source", source),
                    "enabled": bool(data.get("enabled", True)),
                    "params": data.get("params") or {},
                }
                if service is not None:
                    snapshot = service.snapshot()
                    entry.update(
                        {
                            "status": "running" if service.alive else "stopped",
                            "paused": snapshot.get("paused", False),
                            "runs": snapshot.get("runs", 0),
                            "errors": snapshot.get("errors", 0),
                            "interval_seconds": snapshot.get("interval_seconds"),
                        }
                    )
                else:
                    entry["status"] = "registered"
                entries.append(entry)

            registry = {
                "generated_at": _now(),
                "count": len(entries),
                "tasks": entries,
            }
            if force or self._registry_changed(registry):
                _atomic_write_json(self._registry_path, registry)
                self._last_registry = registry
            return registry

    def _registry_changed(self, registry: dict[str, Any]) -> bool:
        previous = self._last_registry
        if previous is None:
            return True
        return {
            "count": previous.get("count"),
            "tasks": previous.get("tasks"),
        } != {"count": registry.get("count"), "tasks": registry.get("tasks")}

    def read_registry(self) -> dict[str, Any]:
        with self._lock:
            if not self._registry_path.exists():
                return {"count": 0, "tasks": []}
            return _read_json(self._registry_path)

    def task_names(self) -> list[str]:
        with self._lock:
            if not self._tasks_dir.exists():
                return []
            return sorted(p.stem for p in self._tasks_dir.glob("*.json"))

    def excluded_tasks(self) -> set[str]:
        """``runtime.excluded_tasks``：被 delete 从注册表移除的任务名。"""
        return set(self.load_engine_raw()["runtime"].get("excluded_tasks") or [])

    def exclude_task(self, name: str) -> dict[str, Any]:
        """把任务从注册表删除：写入排除名单并删除 ``tasks/<name>.json``。

        排除名单落在 engine.json，重启与热发现都不会再把它加回来；
        恢复方式是手动从 ``runtime.excluded_tasks`` 删掉该名字后重启。
        """
        with self._lock:
            # 必须写回原文：解析后的 token/连接串密码绝不能落盘覆盖 secret 引用
            engine = self.load_engine_raw()
            excluded = [
                str(item) for item in engine["runtime"].get("excluded_tasks") or []
            ]
            if name not in excluded:
                excluded.append(name)
            engine["runtime"]["excluded_tasks"] = excluded
            _atomic_write_json(self._root / ENGINE_FILE, engine)
            path = self._task_path(name)
            if path.exists():
                path.unlink()
        return {"name": name, "excluded_tasks": excluded}

    def snapshot(self, *, redact_sensitive: bool = True) -> dict[str, Any]:
        """面板 / CLI 用的只读聚合：引擎参数 + 任务配置 + 注册快照。

        ``redact_sensitive=True``（默认）返回**脱敏视图**：``server.auth_token``、
        连接串（``coordination.redis_url`` 的密码段）、任务 ``params`` 里的
        token/password 统一替换为 ``***``。用例见 ``test_config.py`` 的泄露测试；
        写回时 ``save_task`` 会把 ``***`` 还原成当前值，面板「读-改-写」不会
        把真实密钥覆盖掉。
        """
        payload = {
            "root": str(self._root),
            "engine_file": str(self._root / ENGINE_FILE),
            # 对外只读快照保留引用/脱敏，不解析也不回显真实 secret
            "engine": self.load_engine_raw(),
            "tasks": [self.get_task(name).to_dict() for name in self.task_names()],
            "registry": self.read_registry(),
        }
        return redact(payload) if redact_sensitive else payload


__all__ = [
    "CONFIG_DIR",
    "ENGINE_SCHEMA",
    "ConfigError",
    "ConfigStore",
    "TaskConfig",
]
