"""BATCH-46 特征测试：锁定 run.main 与 worker._worker_main 的既有行为。"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

TESTS_DIR = Path(__file__).resolve().parent
PKG_ROOT = TESTS_DIR.parent.parent
if str(PKG_ROOT) not in sys.path:
    sys.path.insert(0, str(PKG_ROOT))

from task_engine.core import worker as worker_mod  # noqa: E402

import run as run_module  # noqa: E402


def _run_main_capture(
    monkeypatch: pytest.MonkeyPatch, argv: list[str]
) -> dict[str, Any]:
    captured: dict[str, Any] = {}

    def fake_run_engine(**kwargs: Any) -> int:
        captured.update(kwargs)
        return 17

    monkeypatch.setattr(run_module, "run_engine", fake_run_engine)
    assert run_module.main(argv) == 17
    return captured


def test_run_main_cli_overrides_config_defaults(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "engine.json").write_text(
        json.dumps(
            {
                "server": {"http_host": "0.0.0.0", "http_port": 8999},
                "runtime": {"tasks_package": ["pkg.from.config"], "only": "a,b"},
                "jobs": {"db": "off", "concurrency": 3},
                "logging": {"daemon": False},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("TASK_ENGINE_HISTORY_DB", "preexisting")
    captured = _run_main_capture(
        monkeypatch,
        [
            "--config-dir",
            str(tmp_path),
            "--http-port",
            "9100",
            "--only",
            "b",
            "--history-db",
            "off",
            "--api-port",
            "0",
            "--worker-max",
            "2",
        ],
    )
    assert captured["http_host"] == "0.0.0.0"
    assert captured["http_port"] == 9100
    assert captured["only"] == "b"
    assert captured["tasks_package"] == ["pkg.from.config"]
    assert captured["job_db"] == "off"
    assert captured["job_concurrency"] == 3
    assert captured["worker_options"]["max_workers"] == 2
    assert captured["extension_args"].http_port == 9100
    assert "TASK_ENGINE_HISTORY_DB" not in __import__("os").environ


def test_run_main_sets_history_db_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import os

    monkeypatch.setenv("TASK_ENGINE_HISTORY_DB", "preexisting")
    history_path = tmp_path / "history.db"
    captured = _run_main_capture(
        monkeypatch,
        [
            "--config-dir",
            str(tmp_path),
            "--history-db",
            str(history_path),
        ],
    )
    assert captured["config_store"].root == tmp_path.resolve()
    assert os.environ["TASK_ENGINE_HISTORY_DB"] == str(history_path.resolve())


def test_run_main_list_services_outputs_json_and_conflict_exit_code(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: list[list[str]] = []

    def fake_discover(packages: list[str]) -> tuple[list[Any], list[str]]:
        calls.append(packages)
        descriptors = [
            SimpleNamespace(name="alpha", module_path="pkg.alpha"),
            SimpleNamespace(name="beta", module_path="pkg.beta"),
        ]
        return descriptors, ["conflict: alpha"]

    monkeypatch.setenv("TASK_ENGINE_HISTORY_DB", "preexisting")
    monkeypatch.setattr(run_module, "discover_packages", fake_discover)
    monkeypatch.setattr(
        run_module, "run_engine", lambda **_: pytest.fail("should not run")
    )
    rc = run_module.main(
        [
            "--config-dir",
            str(tmp_path),
            "--tasks-package",
            "pkg_a,pkg_b",
            "--history-db",
            "off",
            "--list-services",
        ]
    )
    assert rc == 2
    assert calls == [["pkg_a", "pkg_b"]]
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert lines == [
        {"name": "alpha", "module": "pkg.alpha"},
        {"name": "beta", "module": "pkg.beta"},
        {"error": "conflict: alpha"},
    ]


def test_run_main_extension_and_config_failures_return_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert (
        run_module.main(["--config-dir", str(tmp_path), "--extension", "no_such_mod"])
        == 2
    )
    assert "extension load failed:" in capsys.readouterr().err

    (tmp_path / "engine.json").write_text("{invalid", encoding="utf-8")
    assert run_module.main(["--config-dir", str(tmp_path)]) == 2
    assert "config load failed:" in capsys.readouterr().err


class _FakeConn:
    def __init__(self, messages: list[dict[str, Any]]) -> None:
        self.messages = list(messages)
        self.sent: list[dict[str, Any]] = []
        self.closed = False

    def poll(self, timeout: float) -> bool:
        return bool(self.messages)

    def recv(self) -> dict[str, Any]:
        return self.messages.pop(0)

    def send(self, message: dict[str, Any]) -> None:
        self.sent.append(message)

    def close(self) -> None:
        self.closed = True


class _FakeService:
    def __init__(self, name: str) -> None:
        self.name = name
        self.alive = True
        self.paused = False
        self.stopped = False

    def start(self) -> bool:
        self.alive = True
        return True

    def pause(self) -> None:
        self.paused = True

    def resume(self) -> None:
        self.paused = False

    def stop(self) -> None:
        self.stopped = True
        self.alive = False

    def snapshot(self) -> dict[str, Any]:
        return {"runs": 0, "paused": self.paused}

    def execute_once(self) -> dict[str, Any]:
        return {"ran": self.name}


def test_worker_main_initial_start_failure_sends_fatal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(worker_mod, "_build_deps", lambda: {})

    def fail_build(spec: dict[str, Any], deps: dict[str, Any]) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setattr(worker_mod, "_build_service", fail_build)
    conn = _FakeConn([])
    worker_mod._worker_main(conn, [{"name": "bad"}], "INFO", str(PKG_ROOT))
    assert conn.sent == [{"type": "fatal", "error": "RuntimeError: boom"}]
    assert conn.closed is False


def test_worker_main_dispatches_messages_heartbeat_and_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(worker_mod, "_build_deps", lambda: {})
    conn = _FakeConn(
        [
            {"cmd": "snapshot", "req_id": "r1"},
            {"cmd": "unknown", "req_id": "r2"},
            {"cmd": "pause_service", "name": "ghost", "req_id": "r3"},
            {"cmd": "shutdown"},
        ]
    )
    worker_mod._worker_main(conn, [], "INFO", str(PKG_ROOT))
    responses = [m for m in conn.sent if m["type"] == "response"]
    assert responses == [
        {"type": "response", "req_id": "r1", "ok": True, "services": {}},
        {
            "type": "response",
            "req_id": "r2",
            "ok": False,
            "error": "unknown command: unknown",
        },
        {
            "type": "response",
            "req_id": "r3",
            "ok": False,
            "error": "service not found: ghost",
        },
    ]
    assert any(m["type"] == "heartbeat" for m in conn.sent)
    assert conn.sent[-1] == {"type": "stopped"}
    assert conn.closed is True


def test_worker_main_service_control_and_run_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(worker_mod, "_build_deps", lambda: {})
    created: list[_FakeService] = []

    def fake_build(spec: dict[str, Any], deps: dict[str, Any]) -> _FakeService:
        svc = _FakeService(str(spec["name"]))
        created.append(svc)
        return svc

    calls: list[tuple[Any, str]] = []

    def fake_run_async(send: Any, req_id: str, func: Any, request_id: str = "") -> None:
        calls.append((func, request_id))
        send({"type": "response", "req_id": req_id, "ok": True, "result": func()})

    monkeypatch.setattr(worker_mod, "_build_service", fake_build)
    monkeypatch.setattr(worker_mod, "_run_async", fake_run_async)
    conn = _FakeConn(
        [
            {
                "cmd": "create_service",
                "req_id": "c1",
                "name": "svc1",
                "class_path": "x",
            },
            {
                "cmd": "create_service",
                "req_id": "c2",
                "name": "svc1",
                "class_path": "x",
            },
            {"cmd": "pause_service", "req_id": "c3", "name": "svc1"},
            {"cmd": "resume_service", "req_id": "c4", "name": "svc1"},
            {
                "cmd": "run_service_once",
                "req_id": "c5",
                "name": "svc1",
                "request_id": "rid",
            },
            {"cmd": "stop_service", "req_id": "c6", "name": "svc1"},
            {"cmd": "snapshot", "req_id": "c7"},
            {"cmd": "shutdown"},
        ]
    )
    worker_mod._worker_main(conn, [], "INFO", str(PKG_ROOT))
    responses = [m for m in conn.sent if m["type"] == "response"]
    assert responses[0] == {
        "type": "response",
        "req_id": "c1",
        "ok": True,
        "snapshot": {"runs": 0, "paused": False, "alive": True},
    }
    assert responses[1]["ok"] is False
    assert responses[1]["error"] == "service already exists: svc1"
    assert responses[1]["error_type"] == "ValueError"
    assert responses[2]["snapshot"]["paused"] is True
    assert responses[3]["snapshot"]["paused"] is False
    assert responses[4] == {
        "type": "response",
        "req_id": "c5",
        "ok": True,
        "result": {"ran": "svc1"},
    }
    assert calls and calls[0][1] == "rid"
    assert responses[5]["snapshot"]["alive"] is False
    assert responses[6]["services"] == {}
    assert created[0].stopped is True
    assert conn.sent[-1] == {"type": "stopped"}
    assert conn.closed is True
