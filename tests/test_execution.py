"""执行载体声明与解析：auto 决策、声明与实现不一致必须启动期报错。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR.parent.parent) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR.parent.parent))

from task_engine import ThreadService  # noqa: E402
from task_engine.core.execution import (  # noqa: E402
    ASYNC,
    PROCESS,
    THREAD,
    ExecutionError,
    describe,
    resolve_execution,
)


class SyncTask(ThreadService):
    name = "sync_task"

    def run_once(self) -> None:
        self.last_result = {"ok": True}


class CoroTask(ThreadService):
    name = "coro_task"

    async def run_once(self) -> None:
        self.last_result = {"ok": True}


class DeclaredThreadCoro(CoroTask):
    name = "declared_thread_coro"
    execution = "thread"


class DeclaredAsyncSync(SyncTask):
    name = "declared_async_sync"
    execution = "async"


class DeclaredProcess(SyncTask):
    name = "declared_process"
    execution = "process"


class BadMode(SyncTask):
    name = "bad_mode"
    execution = "worker"


def test_auto_picks_thread_for_sync_task() -> None:
    assert resolve_execution(SyncTask) == THREAD


def test_auto_picks_async_for_coroutine_task() -> None:
    assert resolve_execution(CoroTask) == ASYNC


def test_explicit_thread_keeps_thread_for_coroutine() -> None:
    # 协程任务也能在线程内跑独立事件循环；显式声明 thread 时尊重声明
    assert resolve_execution(DeclaredThreadCoro) == THREAD


def test_explicit_process_is_honoured() -> None:
    assert resolve_execution(DeclaredProcess) == PROCESS


def test_async_declaration_requires_coroutine_run_once() -> None:
    with pytest.raises(ExecutionError, match="协程"):
        resolve_execution(DeclaredAsyncSync)


def test_unknown_execution_mode_is_rejected() -> None:
    with pytest.raises(ExecutionError, match="非法"):
        resolve_execution(BadMode)


def test_describe_reports_declared_and_resolved() -> None:
    assert describe(SyncTask) == "thread(declared=auto)"
    assert describe(DeclaredProcess) == "process(declared=process)"
