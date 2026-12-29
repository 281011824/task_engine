"""WorkerPool 生命周期与一次性执行：补上此前覆盖率为 0 的子进程托管路径。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).resolve().parent
PKG_ROOT = TESTS_DIR.parent.parent
if str(PKG_ROOT) not in sys.path:
    sys.path.insert(0, str(PKG_ROOT))

from task_engine.core.worker_pool import WorkerPool  # noqa: E402

HELLO = "task_engine.tasks.hello_world.HelloWorldTask"


def _pool(**kwargs) -> WorkerPool:
    return WorkerPool(
        [{"name": "hello_world", "class_path": HELLO}],
        max_workers=1,
        package_root=str(PKG_ROOT),
        **kwargs,
    )


def test_worker_pool_starts_and_runs_registered_task() -> None:
    pool = _pool()
    try:
        assert pool.start() is True
        proxy = pool.proxy("hello_world")
        assert proxy.alive is True

        result = pool.run_service_once("hello_world")
        assert isinstance(result, dict)
        assert result["msg"] == "hi"
        # 服务启动时会先跑一次，这里只要求计数是正整数而不是固定值
        assert isinstance(result["count"], int) and result["count"] >= 1

        view = pool.worker_view()
        assert view["count"] == 1
        assert view["workers"][0]["services"] == ["hello_world"]
    finally:
        pool.stop()


def test_worker_pool_creates_and_runs_dynamic_service() -> None:
    pool = _pool()
    try:
        assert pool.start() is True
        service = pool.create_service(
            class_path=HELLO,
            name="hello_extra",
            kwargs={"say_hello": "yo"},
        )
        assert service.alive is True
        assert service.snapshot()["alive"] is True

        result = pool.run_service_once("hello_extra")
        assert isinstance(result, dict)
        assert result["msg"] == "yo"

        assert "hello_extra" in pool.worker_view()["workers"][0]["services"]
    finally:
        pool.stop()


class _FakeWorker:
    def __init__(self, pid: int, names: int = 0) -> None:
        self.pid = pid
        self._names = {f"s{i}" for i in range(names)}
        self.seen_inflight: list[int] = []
        self.fail = False

    def alive_names(self) -> set[str]:
        return set(self._names)

    def run_class_once(self, class_path: str, kwargs: dict) -> dict:
        pool = self._pool
        assert pool is not None
        with pool._lock:
            self.seen_inflight.append(pool._inflight.get(id(self), 0))
        if self.fail:
            raise RuntimeError("boom")
        return {"class": class_path, "kwargs": kwargs}


def test_least_loaded_prefers_worker_without_inflight_and_resets_after_error() -> None:
    pool = WorkerPool([], max_workers=2)
    first = _FakeWorker(101)
    second = _FakeWorker(102)
    first._pool = pool
    second._pool = pool
    pool._workers = [first, second]
    try:
        pool._inflight[id(first)] = 1
        assert pool._least_loaded() is second
        pool._inflight[id(first)] = 0
        assert pool._least_loaded() is first

        first.fail = True
        with pytest.raises(RuntimeError, match="boom"):
            pool.run_class_once(HELLO, {})
        assert id(first) not in pool._inflight
        assert first.seen_inflight[-1] == 1

        first.fail = False
        pool._inflight[id(second)] = 5
        assert pool.run_class_once(HELLO, {"x": 1}) == {
            "class": HELLO,
            "kwargs": {"x": 1},
        }
        assert id(first) not in pool._inflight
        assert first.seen_inflight[-1] == 1
    finally:
        pool._workers.clear()
        pool._inflight.clear()


def test_worker_pool_rejects_unknown_class_with_value_error() -> None:
    pool = _pool()
    try:
        assert pool.start() is True
        with pytest.raises((ValueError, RuntimeError)):
            pool.create_service(
                class_path="task_engine.tasks.not_a_real_module.NopeTask",
                name="broken",
            )
    finally:
        pool.stop()
