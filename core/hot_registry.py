"""热发现注册表：运行期扫描任务目录，加载新增/变更任务类（带版本）。

设计要点
--------
- **不 reload 旧模块**：文件内容变化时，以新版本别名加载一份全新的模块对象，
  旧版本记录标记为 ``superseded``，已运行实例继续使用旧代码；
  新实例通过 ``resolve()`` 拿到最新 ``active`` 版本，实现滚动升级。
- **只扫描显式配置的目录**：不扫描任意 sys.path；不执行 ``__init__.py``；
  跳过 ``_`` 开头文件与自身模块。
- **线程安全**：``refresh()`` 串行执行（import 不是线程安全的）；
  ``resolve()/list()/stats()`` 在锁内读取快照。
- **失败隔离**：单个文件 import/构造失败只记录到 ``errors``，不影响其他任务。
"""

from __future__ import annotations

import builtins
import hashlib
import importlib
import importlib.util
import inspect
import logging
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .base import ThreadService

logger = logging.getLogger(__name__)

_SKIP_FILES = {
    "__init__.py",
    "base.py",
    "registry.py",
    "health.py",
    "hot_registry.py",
    "registry_task.py",
}


@dataclass
class TaskTypeRecord:
    """一个已发现的任务类版本。"""

    name: str  # ThreadService.name（逻辑名）
    class_name: str
    class_path: str  # 该版本的唯一导入路径
    module: str
    file: str
    version: str  # 源码 sha256 前 12 位
    mtime: float
    remote_invocable: bool
    auto_start: bool
    status: str  # active | superseded | missing | conflict
    discovered_at: float
    updated_at: float
    cls: type[ThreadService] = field(repr=False)

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "class_name": self.class_name,
            "class_path": self.class_path,
            "module": self.module,
            "file": self.file,
            "version": self.version,
            "status": self.status,
            "remote_invocable": self.remote_invocable,
            "auto_start": self.auto_start,
            "discovered_at": self.discovered_at,
            "updated_at": self.updated_at,
        }


@dataclass
class _FileState:
    digest: str
    mtime: float
    records: builtins.list[str]  # class_path 列表


class HotTaskRegistry:
    """任务目录热发现 + 版本化注册表。"""

    def __init__(
        self,
        roots: builtins.list[str | Path],
        *,
        package: str = "task_engine.tasks",
        on_change: Callable[[dict], None] | None = None,
    ) -> None:
        self._roots: builtins.list[Path] = []
        for r in roots:
            p = Path(r).expanduser().resolve()
            if p.is_dir() and p not in self._roots:
                self._roots.append(p)
        self._package = package
        self._package_root = self._resolve_package_root(package)
        self.on_change = on_change

        self._lock = threading.RLock()
        self._records: dict[str, TaskTypeRecord] = {}  # class_path → record
        self._active: dict[str, TaskTypeRecord] = {}  # name → active record
        self._files: dict[str, _FileState] = {}  # file → state
        self._errors: dict[str, dict] = {}
        self._failed_digest: dict[str, str] = {}
        self._generation = 0
        self._last_scan = 0.0
        self._last_change = 0.0

    # ------------------------------------------------------------------ public
    @property
    def roots(self) -> builtins.list[str]:
        return [str(p) for p in self._roots]

    def refresh(self) -> dict:
        """扫描所有根目录，加载新增/变更文件，返回本次差异。"""
        diff: dict[str, Any] = {
            "added": [],
            "updated": [],
            "missing": [],
            "errors": [],
            "scanned": 0,
        }
        changed = False
        now = time.time()

        with self._lock:
            self._last_scan = now
            seen: dict[str, str] = {}

            for root in self._roots:
                for path in sorted(root.glob("*.py")):
                    if path.name.startswith("_") or path.name in _SKIP_FILES:
                        continue
                    if not self._within_roots(path):
                        continue
                    key = str(path)
                    diff["scanned"] += 1
                    try:
                        raw = path.read_bytes()
                    except OSError as exc:
                        self._record_error(key, f"read failed: {exc}", diff)
                        continue
                    digest = hashlib.sha256(raw).hexdigest()
                    seen[key] = digest

                    state = self._files.get(key)
                    if state is not None and state.digest == digest:
                        continue
                    if self._failed_digest.get(key) == digest:
                        continue  # 同一份坏文件不重复重试

                    try:
                        new_records = self._load_file(path, digest)
                    except Exception as exc:
                        self._failed_digest[key] = digest
                        self._record_error(
                            key,
                            f"{type(exc).__name__}: {exc}",
                            diff,
                        )
                        logger.exception("hot_registry: load %s failed", path)
                        continue

                    self._errors.pop(key, None)
                    self._failed_digest.pop(key, None)

                    previous_version: str | None = None
                    if state is not None:
                        previous_version = state.digest[:12]
                        # 旧版本退居历史，运行中的实例不受影响
                        for cp in state.records:
                            old = self._records.get(cp)
                            if old is not None and old.status == "active":
                                old.status = "superseded"
                                old.updated_at = now
                                self._active.pop(old.name, None)

                    accepted: builtins.list[str] = []
                    for rec in new_records:
                        cur = self._active.get(rec.name)
                        if cur is not None and cur.file != key:
                            rec.status = "conflict"
                            diff["errors"].append(
                                {
                                    "file": key,
                                    "error": f"duplicate task name {rec.name!r} "
                                    f"(already active from {cur.file})",
                                }
                            )
                            logger.warning(
                                "hot_registry: duplicate name %s in %s (active: %s)",
                                rec.name,
                                key,
                                cur.file,
                            )
                            continue
                        self._records[rec.class_path] = rec
                        self._active[rec.name] = rec
                        accepted.append(rec.class_path)
                        item = rec.to_dict()
                        if state is None:
                            diff["added"].append(item)
                        else:
                            item["previous_version"] = previous_version
                            diff["updated"].append(item)

                    self._files[key] = _FileState(
                        digest, path.stat().st_mtime, accepted
                    )
                    changed = changed or bool(accepted)

            # 文件消失 → 标记 missing（不自动停止已运行实例）
            for key, state in list(self._files.items()):
                if key in seen:
                    continue
                for cp in state.records:
                    missing_rec = self._records.get(cp)
                    if missing_rec is not None and missing_rec.status == "active":
                        missing_rec.status = "missing"
                        missing_rec.updated_at = now
                        self._active.pop(missing_rec.name, None)
                        diff["missing"].append(missing_rec.to_dict())
                del self._files[key]
                self._failed_digest.pop(key, None)
                changed = True

            if diff["added"] or diff["updated"] or diff["missing"] or diff["errors"]:
                changed = True
            if changed:
                self._generation += 1
                self._last_change = now
            diff["generation"] = self._generation
            diff["scanned_at"] = now

        if diff["added"] or diff["updated"] or diff["missing"]:
            logger.info(
                "hot_registry: +%d ~%d -%d (generation=%d)",
                len(diff["added"]),
                len(diff["updated"]),
                len(diff["missing"]),
                diff["generation"],
            )
            if self.on_change is not None:
                try:
                    self.on_change(diff)
                except Exception:
                    logger.exception("hot_registry: on_change callback failed")
        return diff

    def resolve(
        self,
        key: str,
        version: str | None = None,
    ) -> TaskTypeRecord | None:
        """按逻辑名或 class_path 解析 active 记录（可指定版本）。"""
        with self._lock:
            rec = self._records.get(key)
            if (
                rec is not None
                and rec.status == "active"
                and (version is None or rec.version == version)
            ):
                return rec
            rec = self._active.get(key)
            if rec is not None and (version is None or rec.version == version):
                return rec
            for r in self._records.values():
                if (
                    r.name == key
                    and r.status == "active"
                    and (version is None or r.version == version)
                ):
                    return r
            return None

    def active_records(self) -> builtins.list[TaskTypeRecord]:
        with self._lock:
            return sorted(self._active.values(), key=lambda r: r.name)

    def list(self, *, include_history: bool = True) -> builtins.list[dict]:
        with self._lock:
            records = list(self._records.values())
        if not include_history:
            records = [r for r in records if r.status == "active"]
        return [
            r.to_dict()
            for r in sorted(records, key=lambda r: (r.name, r.discovered_at))
        ]

    def stats(self) -> dict:
        with self._lock:
            statuses: dict[str, int] = {}
            for r in self._records.values():
                statuses[r.status] = statuses.get(r.status, 0) + 1
            return {
                "generation": self._generation,
                "roots": [str(p) for p in self._roots],
                "files": len(self._files),
                "active_types": len(self._active),
                "records": len(self._records),
                "statuses": statuses,
                "errors": len(self._errors),
                "last_errors": list(self._errors.values())[-10:],
                "last_scan": self._last_scan,
                "last_change": self._last_change,
            }

    # ----------------------------------------------------------------- internal
    def _resolve_package_root(self, package: str) -> Path | None:
        try:
            pkg = importlib.import_module(package)
            if pkg.__file__ is None:
                logger.warning(
                    "hot_registry: package %s has no file path; skip root resolution",
                    package,
                )
                return None
            return Path(pkg.__file__).resolve().parent
        except Exception as exc:
            logger.warning(
                "hot_registry: cannot resolve package root %r: %s", package, exc
            )
            return None

    def _within_roots(self, path: Path) -> bool:
        try:
            resolved = path.resolve()
        except OSError:
            return False
        return any(resolved.is_relative_to(root) for root in self._roots)

    def _record_error(self, file: str, message: str, diff: dict) -> None:
        item = {"file": file, "error": message, "at": time.time()}
        self._errors[file] = item
        diff["errors"].append(item)
        logger.error("hot_registry: %s: %s", file, message)

    def _load_file(self, path: Path, digest: str) -> builtins.list[TaskTypeRecord]:
        """以版本化别名加载文件，返回其中定义的 ThreadService 子类。"""
        stem = path.stem
        version = digest[:12]
        if self._package_root is not None and path.parent == self._package_root:
            alias = f"{self._package}.{stem}__v{version[:8]}"
        else:
            alias = f"_hot_{stem}_{version[:8]}"

        spec = importlib.util.spec_from_file_location(alias, str(path))
        if spec is None or spec.loader is None:
            raise ImportError(f"cannot create import spec for {path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[alias] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop(alias, None)
            raise

        now = time.time()
        mtime = path.stat().st_mtime
        records: builtins.list[TaskTypeRecord] = []
        seen_names: set[str] = set()
        for attr_name in dir(module):
            if attr_name.startswith("_"):
                continue
            obj = getattr(module, attr_name, None)
            if not (
                inspect.isclass(obj)
                and issubclass(obj, ThreadService)
                and obj is not ThreadService
                and obj.__module__ == alias
            ):
                continue
            svc_name = getattr(obj, "name", "")
            if not svc_name or svc_name in seen_names:
                if svc_name in seen_names:
                    logger.warning(
                        "hot_registry: duplicate class name %r in %s, skipped",
                        svc_name,
                        path,
                    )
                continue
            seen_names.add(svc_name)
            records.append(
                TaskTypeRecord(
                    name=svc_name,
                    class_name=obj.__name__,
                    class_path=f"{alias}.{obj.__name__}",
                    module=alias,
                    file=str(path),
                    version=version,
                    mtime=mtime,
                    remote_invocable=bool(getattr(obj, "remote_invocable", False)),
                    auto_start=bool(getattr(obj, "auto_start", False)),
                    status="active",
                    discovered_at=now,
                    updated_at=now,
                    cls=obj,
                )
            )

        if not records:
            sys.modules.pop(alias, None)
        return records
