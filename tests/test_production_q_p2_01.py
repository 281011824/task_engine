"""Q-P2-01（BATCH-36）生产配置模板、secret 权限与双 token 轮换演练回归。"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from task_engine.core.security import FileSecretProvider, SecretError

_ENGINE_ROOT = Path(__file__).resolve().parent.parent
_WORKSPACE_ROOT = _ENGINE_ROOT.parent
_CHECK_SCRIPT = _ENGINE_ROOT / "scripts" / "check_production_templates.py"
_DRILL_SCRIPT = _ENGINE_ROOT / "scripts" / "drill" / "token_rotation_drill.py"
_ENGINE_TEMPLATE = _ENGINE_ROOT / "config" / "engine.production.json"
_RBAC_TEMPLATE = _ENGINE_ROOT / "config" / "rbac.production.json"


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


checker = _load_module("check_production_templates_under_test", _CHECK_SCRIPT)
drill = _load_module("token_rotation_drill_under_test", _DRILL_SCRIPT)


def _read_json(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _write_json(path: Path, payload: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return path


def _engine_payload() -> dict[str, Any]:
    return _read_json(_ENGINE_TEMPLATE)


def _rbac_payload() -> dict[str, Any]:
    return _read_json(_RBAC_TEMPLATE)


def _subprocess_env() -> dict[str, str]:
    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        f"{_WORKSPACE_ROOT}{os.pathsep}{existing}" if existing else str(_WORKSPACE_ROOT)
    )
    return env


def _run_script(script: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(script), *args],
        cwd=str(_ENGINE_ROOT),
        env=_subprocess_env(),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def test_production_templates_pass_static_validation() -> None:
    assert _ENGINE_TEMPLATE.is_file()
    assert _RBAC_TEMPLATE.is_file()
    engine = _engine_payload()
    rbac = _rbac_payload()

    assert engine["server"]["http_host"] == "0.0.0.0"
    assert engine["server"]["auth_token"].startswith(("env:", "file:"))
    assert engine["coordination"]["redis_url"].startswith(("env:", "file:"))
    assert engine["coordination"]["enabled"] is True
    assert Path(engine["jobs"]["db"]).is_absolute()
    assert Path(engine["logging"]["log_file"]).is_absolute()

    assert checker.check_engine_template(_ENGINE_TEMPLATE) == []
    assert checker.check_rbac_template(_RBAC_TEMPLATE) == []
    assert checker.main([]) == 0

    tokens = rbac["tokens"]
    assert tokens
    assert all(ref.startswith(("env:", "file:")) for ref in tokens)
    by_subject: dict[str, list[str]] = {}
    for ref, spec in tokens.items():
        by_subject.setdefault(str(spec["subject"]), []).append(ref)
    # 同一主体 old/new 两个文件引用，体现双 token 灰度
    assert any(
        len(refs) >= 2 and all(ref.startswith("file:") for ref in refs)
        for refs in by_subject.values()
    )
    # 另一主体覆盖 viewer/auditor 权限引用
    assert any("viewer" in spec["roles"] for spec in tokens.values())
    assert any("approver" in spec["roles"] for spec in tokens.values())


def test_plaintext_or_invalid_secret_references_are_rejected(
    tmp_path: Path,
) -> None:
    engine = _engine_payload()
    engine["server"]["auth_token"] = "plaintext-token"
    issues = checker.check_engine_template(
        _write_json(tmp_path / "engine-plain.json", engine)
    )
    assert any("禁止明文" in issue for issue in issues)

    engine = _engine_payload()
    engine["coordination"]["redis_url"] = "redis://:pw@127.0.0.1:6379/0"
    issues = checker.check_engine_template(
        _write_json(tmp_path / "engine-redis-plain.json", engine)
    )
    assert any("禁止明文" in issue for issue in issues)

    engine = _engine_payload()
    engine["server"]["auth_token"] = ""
    issues = checker.check_engine_template(
        _write_json(tmp_path / "engine-empty.json", engine)
    )
    assert any("不能为空" in issue for issue in issues)

    engine = _engine_payload()
    engine["server"]["auth_token"] = "vault:prod/token"
    issues = checker.check_engine_template(
        _write_json(tmp_path / "engine-scheme.json", engine)
    )
    assert any("不支持的 secret scheme" in issue for issue in issues)

    rbac = _rbac_payload()
    rbac["tokens"] = {"plaintext-token": {"subject": "ops", "roles": ["admin"]}}
    issues = checker.check_rbac_template(
        _write_json(tmp_path / "rbac-plain.json", rbac)
    )
    assert any("禁止明文" in issue for issue in issues)

    rbac = _rbac_payload()
    rbac["tokens"] = {"file:": {"subject": "ops", "roles": ["admin"]}}
    issues = checker.check_rbac_template(
        _write_json(tmp_path / "rbac-empty-ref.json", rbac)
    )
    assert any("缺少变量名或文件路径" in issue for issue in issues)

    rbac = _rbac_payload()
    rbac["tokens"] = {}
    issues = checker.check_rbac_template(
        _write_json(tmp_path / "rbac-empty-tokens.json", rbac)
    )
    assert any("不能为空" in issue for issue in issues)

    duplicate = tmp_path / "rbac-duplicate.json"
    duplicate.write_text(
        '{"tokens": {'
        '"file:/etc/task-engine/secrets/a": {"subject": "a", "roles": ["admin"]}, '
        '"file:/etc/task-engine/secrets/a": {"subject": "b", "roles": ["viewer"]}'
        "}}",
        encoding="utf-8",
    )
    issues = checker.check_rbac_template(duplicate)
    assert any("重复键" in issue for issue in issues)


def test_relative_persistent_paths_rejected_for_non_loopback(
    tmp_path: Path,
) -> None:
    engine = _engine_payload()
    engine["jobs"]["db"] = "task_io_logs/jobs.db"
    engine["logging"]["log_file"] = "logs/engine.log"
    issues = checker.check_engine_template(
        _write_json(tmp_path / "engine-relative.json", engine)
    )
    assert any("jobs.db" in issue and "绝对路径" in issue for issue in issues)
    assert any("logging.log_file" in issue and "绝对路径" in issue for issue in issues)

    # 回环开发模式沿用 E-02/E-03 语义允许相对路径
    engine["server"]["http_host"] = "127.0.0.1"
    assert (
        checker.check_engine_template(
            _write_json(tmp_path / "engine-loopback.json", engine)
        )
        == []
    )


def test_engine_schema_missing_unknown_and_wrong_type_rejected(
    tmp_path: Path,
) -> None:
    engine = _engine_payload()
    del engine["jobs"]["db"]
    issues = checker.check_engine_template(
        _write_json(tmp_path / "engine-missing.json", engine)
    )
    assert any("缺失" in issue and "jobs.db" in issue for issue in issues)

    engine = _engine_payload()
    engine["server"]["http_prt"] = 9000
    issues = checker.check_engine_template(
        _write_json(tmp_path / "engine-unknown.json", engine)
    )
    assert any("未知配置项" in issue and "http_prt" in issue for issue in issues)

    engine = _engine_payload()
    engine["server"]["http_port"] = "8765"
    issues = checker.check_engine_template(
        _write_json(tmp_path / "engine-type.json", engine)
    )
    assert any("必须是 int" in issue for issue in issues)

    engine = _engine_payload()
    engine["logging"]["daemon"] = 1
    issues = checker.check_engine_template(
        _write_json(tmp_path / "engine-bool.json", engine)
    )
    assert any("必须是 bool" in issue for issue in issues)

    engine = _engine_payload()
    engine["extra"] = {}
    issues = checker.check_engine_template(
        _write_json(tmp_path / "engine-extra-section.json", engine)
    )
    assert any("未知分组" in issue for issue in issues)


def test_file_secret_provider_permission_matrix(tmp_path: Path) -> None:
    provider = FileSecretProvider()
    secret = tmp_path / "token"
    secret.write_text("provider-secret-token\n", encoding="utf-8")

    secret.chmod(0o600)
    assert provider.resolve(str(secret)) == "provider-secret-token"
    secret.chmod(0o640)
    assert provider.resolve(str(secret)) == "provider-secret-token"

    secret.chmod(0o644)
    with pytest.raises(SecretError, match="other-user"):
        provider.resolve(str(secret))
    secret.chmod(0o620)
    with pytest.raises(SecretError, match="group-writable"):
        provider.resolve(str(secret))

    secret.chmod(0o600)
    secret.write_text("\n", encoding="utf-8")
    with pytest.raises(SecretError, match="empty"):
        provider.resolve(str(secret))

    secret.unlink()
    with pytest.raises(SecretError, match="not readable"):
        provider.resolve(str(secret))


def test_check_production_templates_cli_exit_codes(tmp_path: Path) -> None:
    ok = _run_script(
        _CHECK_SCRIPT,
        "--engine-template",
        str(_ENGINE_TEMPLATE),
        "--rbac-template",
        str(_RBAC_TEMPLATE),
    )
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert "校验通过" in ok.stdout

    engine = _engine_payload()
    engine["server"]["auth_token"] = "plaintext-token"
    bad_engine = _write_json(tmp_path / "engine-bad.json", engine)
    bad = _run_script(
        _CHECK_SCRIPT,
        "--engine-template",
        str(bad_engine),
        "--rbac-template",
        str(_RBAC_TEMPLATE),
    )
    assert bad.returncode == 1
    assert "禁止明文" in bad.stderr

    # 显式 --check-secret-files：直接引用文件缺失必须失败，不得伪造可用
    missing_engine = _engine_payload()
    missing_engine["server"]["auth_token"] = f"file:{tmp_path / 'does-not-exist-token'}"
    missing_engine["coordination"]["redis_url"] = (
        f"file:{tmp_path / 'does-not-exist-redis'}"
    )
    missing_rbac = _rbac_payload()
    missing_rbac["tokens"] = {
        f"file:{tmp_path / 'does-not-exist-rbac'}": {
            "subject": "ops",
            "roles": ["admin"],
        }
    }
    missing = _run_script(
        _CHECK_SCRIPT,
        "--engine-template",
        str(_write_json(tmp_path / "engine-missing-file.json", missing_engine)),
        "--rbac-template",
        str(_write_json(tmp_path / "rbac-missing-file.json", missing_rbac)),
        "--check-secret-files",
    )
    assert missing.returncode == 1
    assert "文件检查失败" in missing.stderr

    # --secrets-root 映射生产模板的 /etc/... secret 文件名
    root = tmp_path / "secrets"
    root.mkdir()
    for name, mode in (
        ("engine-auth-token", 0o640),
        ("redis-url", 0o640),
        ("rbac-ops-old", 0o600),
        ("rbac-ops-new", 0o640),
    ):
        path = root / name
        path.write_text("synthetic-local-secret\n", encoding="utf-8")
        path.chmod(mode)
    mapped = _run_script(
        _CHECK_SCRIPT,
        "--check-secret-files",
        "--secrets-root",
        str(root),
    )
    assert mapped.returncode == 0, mapped.stdout + mapped.stderr

    (root / "redis-url").chmod(0o644)
    bad_mode = _run_script(
        _CHECK_SCRIPT,
        "--check-secret-files",
        "--secrets-root",
        str(root),
    )
    assert bad_mode.returncode == 1
    assert "other-user" in bad_mode.stderr


def test_token_rotation_drill_output_is_deterministic_and_redacted(
    tmp_path: Path,
) -> None:
    first = tmp_path / "first.json"
    second = tmp_path / "second.json"
    for output in (first, second):
        proc = _run_script(
            _DRILL_SCRIPT,
            "--output",
            str(output),
            "--drill-date",
            "2026-12-28",
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert output.is_file()

    raw_first = first.read_text(encoding="utf-8")
    assert raw_first == second.read_text(encoding="utf-8")
    data = json.loads(raw_first)

    assert data["outcome"] == "local_drill_passed"
    assert data["local_only"] is True
    assert data["real_cluster_validation"] == "not_performed"
    assert data["real_ci_validation"] == "not_performed"
    assert data["drill_date"] == "2026-12-28"

    stages = {stage["name"]: stage for stage in data["stages"]}
    assert set(stages) == {
        "stage1_old_only",
        "stage2_dual_token_gray",
        "stage3_new_only",
    }
    assert stages["stage1_old_only"]["old_token_allowed"] is True
    assert stages["stage1_old_only"]["new_token_allowed"] is False
    assert stages["stage1_old_only"]["rbac_old_token_allowed"] is True
    assert stages["stage1_old_only"]["rbac_new_token_allowed"] is False
    assert stages["stage2_dual_token_gray"]["old_token_allowed"] is True
    assert stages["stage2_dual_token_gray"]["new_token_allowed"] is True
    assert stages["stage2_dual_token_gray"]["rbac_old_token_allowed"] is True
    assert stages["stage2_dual_token_gray"]["rbac_new_token_allowed"] is True
    assert stages["stage2_dual_token_gray"]["rbac_gray_same_subject"] is True
    assert stages["stage3_new_only"]["old_token_allowed"] is False
    assert stages["stage3_new_only"]["new_token_allowed"] is True
    assert stages["stage3_new_only"]["rbac_old_token_allowed"] is False
    assert stages["stage3_new_only"]["rbac_new_token_allowed"] is True

    rbac_multi = data["rbac_multi_refs"]
    assert rbac_multi["subject"] == "ops-admin"
    assert rbac_multi["gray_file_references"] == 2
    assert rbac_multi["old_ref_allowed_in_gray"] is True
    assert rbac_multi["new_ref_allowed_in_gray"] is True
    assert rbac_multi["old_ref_allowed_after_retirement"] is False
    assert rbac_multi["new_ref_allowed_after_retirement"] is True
    assert rbac_multi["old_ref_revoked"] is True
    assert rbac_multi["viewer_env_ref_read_allowed"] is True
    assert rbac_multi["viewer_env_ref_write_denied"] is True
    assert rbac_multi["duplicate_reference_rejected"] is True
    assert rbac_multi["duplicate_error_leaked_plaintext"] is False

    permissions = {item["case"]: item for item in data["permission_checks"]}
    assert permissions["mode_0600"]["accepted"] is True
    assert permissions["mode_0640"]["accepted"] is True
    assert permissions["mode_0644"]["accepted"] is False
    assert permissions["mode_0620"]["accepted"] is False
    assert permissions["empty_file"]["accepted"] is False
    assert permissions["missing_file"]["accepted"] is False
    assert all(
        item["error_leaked_secret"] is False for item in data["permission_checks"]
    )

    assert data["redaction"]["evidence_contains_plaintext_secret"] is False
    assert data["redaction"]["error_messages_contain_plaintext_secret"] is False

    synthetic_secrets = [
        drill.ENGINE_OLD_TOKEN,
        drill.ENGINE_NEW_TOKEN,
        drill.RBAC_OLD_TOKEN,
        drill.RBAC_NEW_TOKEN,
        drill.RBAC_VIEWER_TOKEN,
        drill.PERMISSION_SECRET_VALUE,
        drill.DRILL_REDIS_URL,
    ]
    for secret in synthetic_secrets:
        assert secret not in raw_first
    assert "drill-redis-secret-2026" not in raw_first
