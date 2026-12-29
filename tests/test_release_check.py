"""release_check 单命令发布前检查（REL-AUTO-01）测试。"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ENGINE_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = ENGINE_ROOT / "scripts"


def _load_script(name: str, filename: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS_DIR / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


rc = _load_script("release_check_under_test", "release_check.py")


class FakeRunner:
    """记录子进程命令并按脚本名返回预设退出码。"""

    def __init__(self, failures: dict[str, int] | None = None) -> None:
        self.failures = failures or {}
        self.commands: list[list[str]] = []

    def __call__(self, command: list[str]) -> tuple[int, str]:
        self.commands.append(list(command))
        script = Path(command[1]).name if len(command) > 1 else ""
        code = self.failures.get(script, 0)
        return code, "ok" if code == 0 else f"{script} 校验失败明细"


def _make_inputs(tmp_path: Path, commit: str = "abc123") -> dict[str, Any]:
    artifact = tmp_path / "artifact.json"
    artifact.write_text(json.dumps({"git_commit": commit}), encoding="utf-8")
    sbom = tmp_path / "sbom.cdx.json"
    sbom.write_text("{}", encoding="utf-8")
    signature = Path(str(artifact) + ".sig")
    signature.write_text("sig", encoding="utf-8")
    public_key = tmp_path / "public.pem"
    public_key.write_text("pub", encoding="utf-8")
    evidence_dir = tmp_path / "drill"
    evidence_dir.mkdir()
    (evidence_dir / "sample.json").write_text("{}", encoding="utf-8")
    return {
        "workspace_root": tmp_path,
        "artifact": artifact,
        "sbom": sbom,
        "signature": signature,
        "public_key": public_key,
        "evidence_dir": evidence_dir,
    }


def _by_name(results) -> dict:
    return {item.name: item for item in results}


def _step_names() -> list[str]:
    return [
        "dependency_lock",
        "sbom_check",
        "artifact_verify",
        "signature_verify",
        "evidence_manifest",
        "alerts_validate",
        "production_templates",
        "security_defaults",
        "go_readiness_material",
    ]


def test_release_check_happy_path_orders_and_commands(tmp_path: Path) -> None:
    inputs = _make_inputs(tmp_path)
    runner = FakeRunner()
    results = rc.run_release_checks(**inputs, runner=runner)

    assert [item.name for item in results] == _step_names()
    assert rc.report_is_ok(results) is True
    by_name = _by_name(results)
    assert "--check-installed" in by_name["dependency_lock"].command
    assert "--commit" in by_name["sbom_check"].command
    assert "abc123" in by_name["sbom_check"].command
    assert "--verify" in by_name["artifact_verify"].command
    assert "--sbom" in by_name["artifact_verify"].command
    assert "verify" in by_name["signature_verify"].command
    assert "--verify" in by_name["evidence_manifest"].command
    assert len(runner.commands) == 8  # security_defaults 是本地文件检查


def test_release_check_skip_flags_change_commands(tmp_path: Path) -> None:
    inputs = _make_inputs(tmp_path)
    runner = FakeRunner()
    results = rc.run_release_checks(
        **inputs,
        skip_installed=True,
        skip_signature=True,
        require_promtool=True,
        runner=runner,
    )
    by_name = _by_name(results)
    assert "--check-installed" not in by_name["dependency_lock"].command
    assert "--require-promtool" in by_name["alerts_validate"].command
    assert by_name["signature_verify"].ok is True
    assert "跳过" in by_name["signature_verify"].detail


def test_release_check_aggregates_failures(tmp_path: Path) -> None:
    inputs = _make_inputs(tmp_path)
    runner = FakeRunner(
        failures={"dependency_lock.py": 1, "go_readiness.py": 1},
    )
    results = rc.run_release_checks(**inputs, runner=runner)

    by_name = _by_name(results)
    assert rc.report_is_ok(results) is False
    assert by_name["dependency_lock"].ok is False
    assert by_name["dependency_lock"].suggestion
    assert "dependency_lock.py 校验失败明细" in by_name["dependency_lock"].detail
    assert by_name["go_readiness_material"].ok is False
    assert by_name["go_readiness_material"].suggestion
    assert by_name["artifact_verify"].ok is True
    assert len(results) == 9


def test_release_check_missing_inputs_all_reported(tmp_path: Path) -> None:
    runner = FakeRunner()
    results = rc.run_release_checks(
        workspace_root=tmp_path,
        artifact=tmp_path / "missing-artifact.json",
        sbom=tmp_path / "missing-sbom.json",
        signature=tmp_path / "missing.sig",
        public_key=tmp_path / "missing-pub.pem",
        evidence_dir=tmp_path / "missing-evidence",
        runner=runner,
    )
    by_name = _by_name(results)
    for name in (
        "sbom_check",
        "artifact_verify",
        "signature_verify",
        "evidence_manifest",
    ):
        assert by_name[name].ok is False
        assert by_name[name].suggestion
        assert "不存在" in by_name[name].detail
    assert len(results) == 9


def test_release_check_invalid_artifact_commit_blocks_sbom(tmp_path: Path) -> None:
    inputs = _make_inputs(tmp_path)
    inputs["artifact"].write_text("not-json", encoding="utf-8")
    runner = FakeRunner()
    results = rc.run_release_checks(**inputs, runner=runner)
    sbom = _by_name(results)["sbom_check"]
    assert sbom.ok is False
    assert "无法确定 SBOM 校验 commit" in sbom.detail


def test_release_check_security_defaults_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inputs = _make_inputs(tmp_path)
    prod = tmp_path / "engine.production.json"
    prod.write_text(json.dumps({"panel": {"allow_engine_control": True}}))
    k8s = tmp_path / "k8s.json"
    engine_json = json.dumps({"panel": {"allow_engine_control": True}})
    k8s.write_text(
        json.dumps(
            {
                "items": [
                    {
                        "kind": "ConfigMap",
                        "data": {"engine.json": engine_json},
                    }
                ]
            }
        )
    )
    systemd = tmp_path / "service.example"
    systemd.write_text("[Unit]\nDescription=test\n", encoding="utf-8")
    monkeypatch.setattr(rc, "PRODUCTION_ENGINE", prod)
    monkeypatch.setattr(rc, "K8S_TEMPLATE", k8s)
    monkeypatch.setattr(rc, "SYSTEMD_TEMPLATE", systemd)

    results = rc.run_release_checks(**inputs, runner=FakeRunner())
    defaults = _by_name(results)["security_defaults"]
    assert defaults.ok is False
    assert "allow_engine_control" in defaults.detail
    assert "StartLimitIntervalSec" in defaults.detail
    assert defaults.suggestion


def test_release_check_main_json_with_runner_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    inputs = _make_inputs(tmp_path)
    monkeypatch.setattr(rc, "_default_runner", lambda command: (0, "ok"))
    code = rc.main(
        [
            "--workspace-root",
            str(inputs["workspace_root"]),
            "--artifact",
            str(inputs["artifact"]),
            "--sbom",
            str(inputs["sbom"]),
            "--signature",
            str(inputs["signature"]),
            "--public-key",
            str(inputs["public_key"]),
            "--evidence-dir",
            str(inputs["evidence_dir"]),
            "--skip-installed",
            "--json",
        ]
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert [step["name"] for step in payload["steps"]] == _step_names()
