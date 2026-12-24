"""type_gate 解析的跨平台回归守护（Windows 反斜杠路径）。"""

from __future__ import annotations

import importlib.util
from pathlib import Path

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
