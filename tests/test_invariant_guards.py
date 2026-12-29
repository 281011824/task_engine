from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

import run as run_module


def test_run_require_helpers_fail_loud_instead_of_assert() -> None:
    state = SimpleNamespace(config_store=None, health=None)
    with pytest.raises(RuntimeError, match="config_store missing"):
        run_module._require_config_store(state)  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match="health server missing"):
        run_module._require_health(state)  # type: ignore[arg-type]


def test_redis_consumer_missing_journal_raises_explicit_error() -> None:
    from task_engine.tasks.redis_consumer import RedisConsumerTask

    consumer = object.__new__(RedisConsumerTask)
    consumer._journal = None
    with pytest.raises(RuntimeError, match="inbox journal is not configured"):
        consumer._require_journal()


def test_timed_task_idle_seconds_fails_loud_if_schedule_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from task_engine.tasks.timed_task import TimedTask

    task = object.__new__(TimedTask)
    task._next_fire_at = None
    monkeypatch.setattr(task, "_now", lambda: __import__("datetime").datetime.now())
    monkeypatch.setattr(task, "_reset_schedule", lambda _now: None)
    with pytest.raises(RuntimeError, match="next window was not scheduled"):
        task.idle_seconds()


def test_runtime_modules_have_no_assert_statements() -> None:
    """生产运行时模块禁止 assert 保护不变量（-O 会移除）；drill 脚本除外。"""
    root = Path(__file__).resolve().parents[1]
    targets: list[Path] = []
    for rel in ("core", "network", "tasks", "business", "common"):
        targets.extend((root / rel).rglob("*.py"))
    targets.extend([root / "run.py", root / "cli.py"])
    found: list[str] = []
    for path in targets:
        if "__pycache__" in str(path):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Assert):
                found.append(f"{path.relative_to(root)}:{node.lineno}")
    assert found == []
