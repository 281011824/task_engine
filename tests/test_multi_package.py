"""多任务包统一加载：归一化、合并、跨包重名必须报冲突。"""

from __future__ import annotations

import importlib
import sys
import uuid
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
ENGINE_ROOT = TESTS_DIR.parent
if str(ENGINE_ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ENGINE_ROOT.parent))

from task_engine.core.registry import discover_packages  # noqa: E402
from task_engine.run import normalize_packages  # noqa: E402


def make_package(root: Path, package: str, *, service: str) -> str:
    """造一个最小可发现包：<package>/tasks/demo_task.py。"""
    pkg = root / package
    (pkg / "tasks").mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "tasks" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "tasks" / "demo_task.py").write_text(
        "from task_engine import ThreadService\n\n\n"
        "class DemoTick(ThreadService):\n"
        f"    name = {service!r}\n\n"
        "    def run_once(self):\n"
        "        return {}\n",
        encoding="utf-8",
    )
    importlib.invalidate_caches()
    return package


def unique(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


def test_normalize_packages_accepts_three_styles() -> None:
    assert normalize_packages("a.tasks") == ["a.tasks"]
    assert normalize_packages(["a.tasks", "b.tasks"]) == ["a.tasks", "b.tasks"]
    assert normalize_packages(["a.tasks, b.tasks", "a.tasks"]) == ["a.tasks", "b.tasks"]
    assert normalize_packages(None) == []


def test_discover_packages_merges_two_packages(tmp_path: Path) -> None:
    suffix = uuid.uuid4().hex[:6]
    first = make_package(tmp_path, unique("mp_a"), service=f"alpha_{suffix}")
    second = make_package(tmp_path, unique("mp_b"), service=f"beta_{suffix}")
    if str(tmp_path) not in sys.path:
        sys.path.insert(0, str(tmp_path))

    merged, conflicts = discover_packages([f"{first}.tasks", f"{second}.tasks"])

    assert conflicts == []
    assert [d.name for d in merged] == [f"alpha_{suffix}", f"beta_{suffix}"]


def test_duplicate_service_name_is_reported(tmp_path: Path) -> None:
    suffix = uuid.uuid4().hex[:6]
    shared = f"shared_{suffix}"
    first = make_package(tmp_path, unique("dup_a"), service=shared)
    second = make_package(tmp_path, unique("dup_b"), service=shared)
    if str(tmp_path) not in sys.path:
        sys.path.insert(0, str(tmp_path))

    merged, conflicts = discover_packages([f"{first}.tasks", f"{second}.tasks"])

    assert [d.name for d in merged] == [shared]  # 不重复注册
    assert len(conflicts) == 1
    assert shared in conflicts[0]
    assert f"{first}.tasks" in conflicts[0] and f"{second}.tasks" in conflicts[0]
