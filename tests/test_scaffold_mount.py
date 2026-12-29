"""挂载与控制集成测试：真正启动引擎，验证 /status 监控与 pause/resume/stop。

覆盖两类资源：
* module（inline + process 载体）：`scaffold.py mount` 起引擎 → 状态可见 → 暂停/恢复/终止；
* project（external）：`scaffold.py mount` 注册到已运行引擎 → 租约可见 → 暂停 → 停机。

用临时目录 + 随机端口 + 独立 `--config-dir`，不触碰真实引擎配置。
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).resolve().parent
ENGINE_ROOT = TESTS_DIR.parent
if str(ENGINE_ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ENGINE_ROOT.parent))

from task_engine.scaffold import cli as scaffold_cli  # noqa: E402
from task_engine.scaffold.cli import create_main  # noqa: E402


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def http_json(url: str, method: str = "GET") -> dict:
    request = urllib.request.Request(url, method=method)
    with urllib.request.urlopen(request, timeout=5) as response:
        return json.loads(response.read().decode("utf-8") or "{}")


def wait_for(check, *, timeout: float = 25.0, interval: float = 0.2):
    deadline = time.time() + timeout
    last: Exception | None = None
    while time.time() < deadline:
        try:
            value = check()
            if value:
                return value
        except (urllib.error.URLError, OSError, KeyError, ValueError) as exc:
            last = exc
        time.sleep(interval)
    raise AssertionError(f"等待超时：{last}")


def init_resource(root: Path) -> None:
    proc = subprocess.run(
        [sys.executable, "scaffold.py", "init"],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def mount(root: Path, *, extra: list[str], env_extra: dict[str, str] | None = None):
    env = os.environ.copy()
    env.update(env_extra or {})
    log_path = root.parent / f"{root.name}-mount.log"
    log_file = log_path.open("w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "scaffold.py", "mount", *extra],
        cwd=root,
        env=env,
        stdout=log_file,
        stderr=subprocess.STDOUT,
        text=True,
    )
    proc._scaffold_log = log_file  # type: ignore[attr-defined]
    proc._scaffold_log_path = log_path  # type: ignore[attr-defined]
    return proc


def stop_process(proc, *, timeout: float = 20.0) -> None:
    log_file = getattr(proc, "_scaffold_log", None)
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
    finally:
        if log_file is not None:
            log_file.close()
    return


@pytest.fixture()
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(scaffold_cli, "ENGINE_PARENT", tmp_path)
    return tmp_path


def test_module_mount_monitor_and_control(workspace: Path) -> None:
    name = f"mount_mod_{int(time.time()) % 100000}"
    http_port, api_port = free_port(), free_port()
    assert create_main(["module", "--name", name]) == 0
    root = workspace / "packages" / "modules" / name
    init_resource(root)

    proc = mount(
        root,
        extra=[
            f"--http-port={http_port}",
            f"--api-port={api_port}",
            f"--config-dir={workspace / 'cfg-mod'}",
        ],
    )
    base = f"http://127.0.0.1:{http_port}"
    api = f"http://127.0.0.1:{api_port}/api/v1"
    try:
        status = wait_for(
            lambda: http_json(f"{base}/status"),
            timeout=30,
        )
        service = name + "_demo"
        assert service in status["services"]

        wait_for(lambda: http_json(f"{base}/status")["services"][service]["runs"] >= 1)

        http_json(f"{api}/services/{service}/pause", method="POST")
        wait_for(lambda: http_json(f"{base}/status")["services"][service]["paused"])
        frozen = http_json(f"{base}/status")["services"][service]["runs"]
        time.sleep(1.2)
        assert http_json(f"{base}/status")["services"][service]["runs"] == frozen

        http_json(f"{api}/services/{service}/resume", method="POST")
        wait_for(lambda: not http_json(f"{base}/status")["services"][service]["paused"])

        http_json(f"{api}/services/{service}/terminate", method="POST")
        wait_for(lambda: service not in http_json(f"{base}/status")["services"])

        http_json(f"{api}/engine/stop", method="POST")
        stop_process(proc)
    finally:
        if proc.poll() is None:
            proc.terminate()
            stop_process(proc)


def test_external_project_registers_and_can_be_paused(workspace: Path) -> None:
    host = f"mount_host_{int(time.time()) % 100000}"
    ext = f"mount_ext_{int(time.time()) % 100000}"
    http_port, api_port = free_port(), free_port()
    assert create_main(["module", "--name", host]) == 0
    assert create_main(["project", "--name", ext]) == 0
    host_root = workspace / "packages" / "modules" / host
    ext_root = workspace / "packages" / "projects" / ext
    init_resource(host_root)
    init_resource(ext_root)

    engine = mount(
        host_root,
        extra=[
            f"--http-port={http_port}",
            f"--api-port={api_port}",
            f"--config-dir={workspace / 'cfg-ext'}",
        ],
    )
    base = f"http://127.0.0.1:{http_port}"
    api = f"http://127.0.0.1:{api_port}/api/v1"
    external = None
    try:
        wait_for(lambda: http_json(f"{base}/status"))
        external = mount(
            ext_root,
            extra=[],
            env_extra={f"{ext.upper()}_ENGINE_URL": api.removesuffix("/api/v1")},
        )
        payload = wait_for(
            lambda: http_json(f"{base}/status")["external"]["tasks"] or None,
            timeout=30,
        )
        tasks = payload
        assert [item["name"] for item in tasks] == [f"{ext}_demo"]

        task_id = tasks[0]["task_id"]
        generation = tasks[0]["generation"]
        # O-P1-01：真实 project 进程把数据面指标随心跳上报到租约（不新建旁路通道）
        detail = wait_for(
            lambda: (
                lambda record: (
                    record if (record.get("data_plane") or {}).get("channels") else None
                )
            )(http_json(f"{api}/external/tasks/{task_id}")),
            timeout=30,
        )
        assert detail["generation"] == generation
        assert detail["data_plane"]["contract_version"] == 1

        queued = http_json(f"{api}/external/tasks/{task_id}/pause", method="POST")
        command_id = queued["command"]["command_id"]
        wait_for(
            lambda: (
                http_json(f"{base}/status")["external"]["tasks"][0]["status"]
                == "paused"
            )
        )
        command = http_json(f"{api}/external/tasks/{task_id}/commands/{command_id}")
        assert command["status"] == "succeeded"

        http_json(f"{api}/external/tasks/{task_id}/stop", method="POST")
        stop_process(external)

        http_json(f"{api}/engine/stop", method="POST")
        stop_process(engine)
    finally:
        if external is not None and external.poll() is None:
            stop_process(external)
        if engine.poll() is None:
            engine.terminate()
            stop_process(engine)
