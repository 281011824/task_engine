"""type_gate 解析的跨平台回归守护（Windows 反斜杠路径）。"""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

import pytest

_GATE = Path(__file__).resolve().parent.parent / "scripts" / "type_gate.py"


def _load_gate():
    spec = importlib.util.spec_from_file_location("type_gate_under_test", _GATE)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_parse_counts_normalizes_windows_separators():
    gate = _load_gate()
    output = "\n".join(
        [
            r"core\base.py:12: error: Incompatible return value type  [return-value]",
            r"core\worker.py:149: error: Name 'os.sysconf' is not defined  [attr-defined]",
            r"core\worker.py:711: error: Function is missing a type annotation  [no-untyped-def]",
            "core/health.py:5: error: Something  [misc]",
            "Found 4 errors in 3 files (checked 42 source files)",
        ]
    )
    counts = gate._parse_counts(output)
    assert counts == {"core/base.py": 1, "core/worker.py": 2, "core/health.py": 1}


def test_parse_counts_matches_posix_output():
    gate = _load_gate()
    counts = gate._parse_counts("core/base.py:1: error: x  [misc]")
    assert counts == {"core/base.py": 1}


def _completed(returncode: int, stdout: str = "", stderr: str = ""):
    return subprocess.CompletedProcess(
        args=["python", "-m", "mypy", "core"],
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
    )


def test_missing_mypy_is_a_gate_error(monkeypatch, capsys):
    gate = _load_gate()
    monkeypatch.setattr(
        gate.subprocess,
        "run",
        lambda *args, **kwargs: _completed(1, stderr="No module named mypy"),
    )

    with pytest.raises(SystemExit) as exc_info:
        gate.run_mypy()

    assert exc_info.value.code == 2
    assert "禁止按 0 errors 通过" in capsys.readouterr().err


def test_empty_success_report_is_a_gate_error(monkeypatch, capsys):
    gate = _load_gate()
    monkeypatch.setattr(gate.subprocess, "run", lambda *args, **kwargs: _completed(0))

    with pytest.raises(SystemExit) as exc_info:
        gate.run_mypy()

    assert exc_info.value.code == 2
    assert "可解析" in capsys.readouterr().err


def test_unparseable_error_report_is_a_gate_error(monkeypatch):
    gate = _load_gate()
    monkeypatch.setattr(
        gate.subprocess,
        "run",
        lambda *args, **kwargs: _completed(1, stdout="unexpected mypy failure"),
    )

    with pytest.raises(SystemExit) as exc_info:
        gate.run_mypy()

    assert exc_info.value.code == 2


def test_new_type_regression_returns_nonzero(monkeypatch, capsys):
    gate = _load_gate()
    monkeypatch.setattr(gate, "run_mypy", lambda: {"core/base.py": 2})
    monkeypatch.setattr(gate, "load_baseline", lambda: {"core/base.py": 1})

    assert gate.main([]) == 1
    assert "core/base.py: 1 -> 2" in capsys.readouterr().out


def test_baseline_not_exceeded_returns_zero(monkeypatch):
    gate = _load_gate()
    monkeypatch.setattr(gate, "run_mypy", lambda: {"core/base.py": 1})
    monkeypatch.setattr(gate, "load_baseline", lambda: {"core/base.py": 1})
    assert gate.main([]) == 0
