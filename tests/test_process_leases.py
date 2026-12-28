"""C-04/F-05：跨实例同名进程租约、daemon=False 与资源回收。"""

from __future__ import annotations

import errno
import logging
import os
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR.parent.parent) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR.parent.parent))

from task_engine.core.process_leases import (  # noqa: E402
    LEASE_DIR_ENV,
    ProcessLeaseError,
    acquire,
    lease_filename,
    resolve_lease_dir,
)
from task_engine.core.process_service import ProcessService  # noqa: E402

_HEADER = "from task_engine import ThreadService\n"


def _write_task(tmp_path: Path, filename: str, body: str) -> str:
    path = tmp_path / filename
    path.write_text(_HEADER + body, encoding="utf-8")
    return str(path)


def _wait(predicate, timeout: float = 10.0, interval: float = 0.1) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


def _proc_state(pid: int) -> str | None:
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            return None
        raise
    rparen = raw.rfind(")")
    if rparen < 0:
        raise AssertionError(f"malformed /proc/{pid}/stat: {raw!r}")
    fields = raw[rparen + 2 :].split()
    if not fields:
        raise AssertionError(f"missing state in /proc/{pid}/stat: {raw!r}")
    return fields[0]


def _child_pids(parent_pid: int) -> set[int]:
    children: set[int] = set()
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            raw = (entry / "stat").read_text(encoding="utf-8")
        except OSError as exc:
            if exc.errno in (errno.ENOENT, errno.EACCES):
                continue
            raise
        rparen = raw.rfind(")")
        if rparen < 0:
            continue
        fields = raw[rparen + 2 :].split()
        if len(fields) > 1 and int(fields[1]) == parent_pid:
            children.add(int(entry.name))
    return children


_HEALTHY_TASK = """
class LeaseTask(ThreadService):
    name = "lease_task_proc"

    def run_once(self):
        self.last_result = {"ok": True}
        return self.last_result

    def idle_seconds(self):
        return 0.05
"""


def _service(
    *,
    name: str,
    file_path: str,
    class_name: str = "LeaseTask",
    lease_dir: Path,
    **overrides: object,
) -> ProcessService:
    options: dict[str, object] = {
        "idle_seconds": 0.05,
        "start_timeout": 20.0,
        "heartbeat_timeout": 20.0,
        "stop_timeout": 2.0,
        "log_level": logging.WARNING,
    }
    options.update(overrides)
    return ProcessService(
        name=name,
        file_path=file_path,
        class_name=class_name,
        lease_dir=lease_dir,
        **options,  # type: ignore[arg-type]
    )


def test_lease_filename_safety_and_lease_error_metadata(tmp_path: Path) -> None:
    names = ["a/b", "a_b", "../escape", "中文 task", "task name"]
    filenames = {name: lease_filename(name) for name in names}
    assert len(set(filenames.values())) == len(names)
    for filename in filenames.values():
        assert Path(filename).name == filename
        assert "/" not in filename and "\\" not in filename
        assert ".." not in filename
        assert filename.endswith(".lock")
    with pytest.raises(ValueError, match="non-empty"):
        lease_filename("")

    lease_dir = tmp_path / "leases"
    lease = acquire("../escape", lease_dir)
    try:
        lock_path = Path(lease.lock_path)
        assert lock_path.parent == lease_dir.resolve()
        assert stat.S_IMODE(lock_path.stat().st_mode) == 0o640
        metadata = lock_path.read_text(encoding="utf-8")
        assert f"pid={os.getpid()}" in metadata
        with pytest.raises(ProcessLeaseError) as excinfo:
            acquire("../escape", lease_dir)
        err = excinfo.value
        assert err.name == "../escape"
        assert err.lock_path == str(lock_path)
        assert f"pid={os.getpid()}" in err.holder
        assert "租约" in str(err) and "lease" in str(err)
        # 失败方不得覆盖/删除持有者的锁文件
        assert lock_path.exists()
        assert f"pid={os.getpid()}" in lock_path.read_text(encoding="utf-8")
    finally:
        lease.release()
        lease.release()
    assert lease.held is False
    again = acquire("../escape", lease_dir)
    try:
        assert again.held is True
    finally:
        again.release()


def test_lease_dir_env_and_explicit_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_dir = tmp_path / "env_leases"
    monkeypatch.setenv(LEASE_DIR_ENV, str(env_dir))
    assert resolve_lease_dir() == env_dir.resolve()
    svc = ProcessService(
        name="env-lease",
        class_path="task_engine.tasks.demo_task.DemoTask",
        lease_dir=None,
    )
    assert Path(svc.snapshot()["lease_path"]).parent == env_dir.resolve()
    assert svc.snapshot()["lease_held"] is False

    explicit_dir = tmp_path / "explicit_leases"
    svc2 = ProcessService(
        name="explicit-lease",
        class_path="task_engine.tasks.demo_task.DemoTask",
        lease_dir=explicit_dir,
    )
    assert Path(svc2.snapshot()["lease_path"]).parent == explicit_dir.resolve()

    monkeypatch.delenv(LEASE_DIR_ENV, raising=False)
    monkeypatch.chdir(tmp_path)
    assert resolve_lease_dir() == (tmp_path / "task_io_logs" / "process_leases")


def test_same_process_same_name_lease_blocks_and_releases(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    task_file = _write_task(tmp_path, "lease_task.py", _HEALTHY_TASK)
    lease_dir = tmp_path / "leases"
    first = _service(name="lease-same", file_path=task_file, lease_dir=lease_dir)
    second = _service(name="lease-same", file_path=task_file, lease_dir=lease_dir)
    try:
        assert first.start() is True
        first_snapshot = first.snapshot()
        assert first_snapshot["lease_held"] is True
        lock_path = Path(first_snapshot["lease_path"])
        assert lock_path.exists()
        assert lock_path.parent == lease_dir.resolve()
        assert stat.S_IMODE(lock_path.stat().st_mode) == 0o640

        # 同一 ProcessService 重复 start：由 supervisor_alive 拒绝，租约不误释放
        assert first.start() is False
        assert first.snapshot()["lease_held"] is True

        with caplog.at_level(logging.ERROR, logger="task_engine.core.process_service"):
            assert second.start() is False
        assert second.alive is False
        assert second.pid is None
        assert second.snapshot()["lease_held"] is False
        last_error = second.snapshot()["last_error"] or ""
        assert "租约" in last_error and "lease" in last_error
        assert str(lock_path) in last_error
        assert any(
            "租约" in record.message and "lease" in record.message.lower()
            for record in caplog.records
        )
        # 被拒绝的第二个实例不得影响原持有者
        assert first.snapshot()["lease_held"] is True
        assert first.alive is True
        assert _wait(lambda: first.snapshot()["runs"] >= 1), first.snapshot()

        first.stop()
        assert first.snapshot()["lease_held"] is False
        assert _wait(lambda: not first.alive), first.snapshot()

        assert second.start() is True
        assert second.snapshot()["lease_held"] is True
        assert _wait(lambda: second.snapshot()["runs"] >= 1), second.snapshot()
        second.stop()
        second.stop()
        assert second.snapshot()["lease_held"] is False
    finally:
        first.stop()
        second.stop()


def test_different_names_can_start_in_parallel(tmp_path: Path) -> None:
    task_file = _write_task(tmp_path, "lease_parallel_task.py", _HEALTHY_TASK)
    lease_dir = tmp_path / "leases"
    first = _service(name="lease-parallel-a", file_path=task_file, lease_dir=lease_dir)
    second = _service(name="lease-parallel-b", file_path=task_file, lease_dir=lease_dir)
    try:
        assert first.start() is True
        assert second.start() is True
        paths = {
            first.snapshot()["lease_path"],
            second.snapshot()["lease_path"],
        }
        assert len(paths) == 2
        assert first.pid != second.pid
    finally:
        first.stop()
        second.stop()


def test_cross_process_lease_blocks_start_until_holder_exits(tmp_path: Path) -> None:
    task_file = _write_task(tmp_path, "lease_cross_task.py", _HEALTHY_TASK)
    lease_dir = tmp_path / "leases"
    holder_code = (
        "import sys, time\n"
        "from task_engine.core.process_leases import acquire\n"
        "lease = acquire(sys.argv[1], sys.argv[2])\n"
        "print('READY', flush=True)\n"
        "time.sleep(60)\n"
        "_ = lease\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[2])
    holder = subprocess.Popen(
        [sys.executable, "-c", holder_code, "cross-lease", str(lease_dir)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    svc = _service(name="cross-lease", file_path=task_file, lease_dir=lease_dir)
    svc_after = _service(name="cross-lease", file_path=task_file, lease_dir=lease_dir)
    try:
        assert holder.stdout is not None
        line = holder.stdout.readline()
        if line.strip() != "READY":
            out, err = holder.communicate(timeout=5)
            raise AssertionError(
                f"lease holder failed: stdout={line!r}{out!r} stderr={err!r}"
            )

        assert svc.start() is False
        last_error = svc.snapshot()["last_error"] or ""
        assert "租约" in last_error and "lease" in last_error
        assert svc.alive is False and svc.pid is None
        assert svc.snapshot()["lease_held"] is False

        holder.terminate()
        holder.wait(timeout=10)
        assert holder.returncode is not None

        assert svc_after.start() is True
        assert svc_after.snapshot()["lease_held"] is True
        assert _wait(lambda: svc_after.snapshot()["runs"] >= 1), svc_after.snapshot()
    finally:
        if holder.poll() is None:
            holder.kill()
            holder.wait(timeout=5)
        if holder.stdout is not None:
            holder.stdout.close()
        if holder.stderr is not None:
            holder.stderr.close()
        svc.stop()
        svc_after.stop()


def test_child_process_can_spawn_children_after_daemon_false(tmp_path: Path) -> None:
    task_file = _write_task(
        tmp_path,
        "spawn_child_task.py",
        """
import multiprocessing as mp
import subprocess
import sys


def _mp_worker(out_path):
    with open(out_path, "w", encoding="utf-8") as fh:
        fh.write("mp-ok")


class SpawnChildTask(ThreadService):
    name = "spawn_child_proc"

    def __init__(self, *, mp_out, **kwargs):
        super().__init__(**kwargs)
        self._mp_out = mp_out

    def run_once(self):
        done = subprocess.run(
            [sys.executable, "-c", "print('child-ok')"],
            capture_output=True,
            text=True,
            check=True,
        )
        ctx = mp.get_context("fork")
        child = ctx.Process(target=_mp_worker, args=(self._mp_out,))
        child.start()
        child.join(5.0)
        mp_exitcode = child.exitcode
        child.close()
        if mp_exitcode != 0:
            raise RuntimeError(f"mp child failed: {mp_exitcode}")
        with open(self._mp_out, encoding="utf-8") as fh:
            mp_text = fh.read()
        self.last_result = {
            "stdout": done.stdout.strip(),
            "returncode": done.returncode,
            "mp_text": mp_text,
            "mp_exitcode": mp_exitcode,
        }
        return self.last_result

    def idle_seconds(self):
        return 0.05
""",
    )
    lease_dir = tmp_path / "leases"
    mp_out = tmp_path / "mp-child.txt"
    svc = _service(
        name="spawn-child",
        file_path=task_file,
        class_name="SpawnChildTask",
        lease_dir=lease_dir,
        kwargs={"mp_out": str(mp_out)},
    )
    try:
        assert svc.start() is True
        assert _wait(lambda: svc.snapshot()["last_result"] is not None, timeout=15.0), (
            svc.snapshot()
        )
        result = svc.snapshot()["last_result"]
        assert result == {
            "stdout": "child-ok",
            "returncode": 0,
            "mp_text": "mp-ok",
            "mp_exitcode": 0,
        }
        assert mp_out.read_text(encoding="utf-8") == "mp-ok"
    finally:
        svc.stop()


def test_stop_reaps_child_and_repeated_cycles_do_not_accumulate(
    tmp_path: Path,
) -> None:
    task_file = _write_task(tmp_path, "reap_task.py", _HEALTHY_TASK)
    lease_dir = tmp_path / "leases"
    baseline_children = _child_pids(os.getpid())
    svc = _service(name="reap-cycle", file_path=task_file, lease_dir=lease_dir)
    try:
        for _ in range(3):
            assert svc.start() is True
            pid = svc.pid
            assert isinstance(pid, int)
            assert svc.snapshot()["pid"] == pid
            state = _proc_state(pid)
            assert state is not None and state != "Z", state

            svc.stop()
            assert svc.alive is False
            assert svc.pid is None
            assert svc.snapshot()["lease_held"] is False
            stopped_state = _proc_state(pid)
            assert stopped_state != "Z"
            assert _wait(lambda target=pid: _proc_state(target) is None, timeout=5.0), (
                _proc_state(pid)
            )
            svc.stop()
    finally:
        svc.stop()
    assert _wait(
        lambda: not (_child_pids(os.getpid()) - baseline_children), timeout=5.0
    ), _child_pids(os.getpid()) - baseline_children


def test_halted_error_budget_releases_lease_for_other_instance(
    tmp_path: Path,
) -> None:
    boom_file = _write_task(
        tmp_path,
        "halt_boom_task.py",
        """
class AlwaysBoom(ThreadService):
    name = "halt_boom_proc"

    def run_once(self):
        raise RuntimeError("always failing task")

    def idle_seconds(self):
        return 0.05
""",
    )
    healthy_file = _write_task(tmp_path, "halt_healthy_task.py", _HEALTHY_TASK)
    lease_dir = tmp_path / "leases"
    first = _service(
        name="halt-lease",
        file_path=boom_file,
        class_name="AlwaysBoom",
        lease_dir=lease_dir,
        max_restarts=10,
        error_window_seconds=10.0,
        max_errors_per_window=1,
        max_total_errors=5,
    )
    second = _service(name="halt-lease", file_path=healthy_file, lease_dir=lease_dir)
    try:
        assert first.start() is True
        assert _wait(lambda: first.snapshot()["halted"], timeout=15.0), first.snapshot()
        assert _wait(lambda: not first.alive, timeout=5.0), first.snapshot()
        assert _wait(lambda: first.snapshot()["lease_held"] is False, timeout=5.0), (
            first.snapshot()
        )
        assert "error budget exhausted" in (first.snapshot()["last_error"] or "")

        assert second.start() is True
        assert second.snapshot()["lease_held"] is True
        assert _wait(lambda: second.snapshot()["runs"] >= 1), second.snapshot()
        assert second.snapshot()["last_result"] == {"ok": True}
    finally:
        first.stop()
        second.stop()


def test_start_timeout_stop_releases_lease(tmp_path: Path) -> None:
    slow_file = _write_task(
        tmp_path,
        "slow_init_task.py",
        """
import time


class SlowInitTask(ThreadService):
    name = "slow_init_proc"

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        time.sleep(10)

    def run_once(self):
        self.last_result = {"ok": True}
        return self.last_result

    def idle_seconds(self):
        return 0.05
""",
    )
    healthy_file = _write_task(tmp_path, "timeout_healthy_task.py", _HEALTHY_TASK)
    lease_dir = tmp_path / "leases"
    slow = _service(
        name="timeout-lease",
        file_path=slow_file,
        class_name="SlowInitTask",
        lease_dir=lease_dir,
        start_timeout=0.4,
        stop_timeout=0.2,
    )
    replacement = _service(
        name="timeout-lease", file_path=healthy_file, lease_dir=lease_dir
    )
    try:
        assert slow.start() is False
        assert slow.alive is False
        assert slow.pid is None
        assert slow.snapshot()["lease_held"] is False
        assert replacement.start() is True
        assert _wait(lambda: replacement.snapshot()["runs"] >= 1), (
            replacement.snapshot()
        )
    finally:
        slow.stop()
        replacement.stop()
