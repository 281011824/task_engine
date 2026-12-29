"""R-P1-01 供应链回归：依赖锁、SBOM、签名/验签、唯一制品标识与 CI 配置。"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_ENGINE_ROOT = Path(__file__).resolve().parent.parent
_SCRIPTS = _ENGINE_ROOT / "scripts"
_WORKFLOW = _ENGINE_ROOT / ".github" / "workflows" / "audit-gate.yml"
_REAL_LOCK = _ENGINE_ROOT / "requirements.lock"
_REAL_REQUIREMENTS = _ENGINE_ROOT / "requirements-optional.txt"

if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))


def _load(name: str, filename: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, _SCRIPTS / filename)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


dep_lock = _load("dependency_lock_under_test", "dependency_lock.py")
sbom_mod = _load("generate_sbom_under_test", "generate_sbom.py")
sign_mod = _load("sign_artifact_under_test", "sign_artifact.py")
freeze_mod = _load("freeze_artifact_under_test", "freeze_artifact.py")


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    )
    return completed.stdout


def _make_repo(tmp_path: Path, *, with_lock: bool = True) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "main.py").write_text("print('v1')\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text("[tool.sample]\n", encoding="utf-8")
    (repo / "requirements-optional.txt").write_text(
        "redis>=5.0,<9.0\n", encoding="utf-8"
    )
    if with_lock:
        shutil.copyfile(_REAL_LOCK, repo / "requirements.lock")
    config = repo / "config"
    tasks = config / "tasks"
    tasks.mkdir(parents=True)
    (config / "engine.json").write_text(
        json.dumps(
            {
                "server": {"auth_token": "super-secret-token"},
                "coordination": {"redis_url": "redis://:url-secret@127.0.0.1:6379/0"},
            }
        ),
        encoding="utf-8",
    )
    (tasks / "demo.json").write_text(
        json.dumps({"name": "demo", "enabled": True, "params": {}}),
        encoding="utf-8",
    )
    (config / "registry.json").write_text(
        json.dumps({"generated_at": "2026-12-27T00:00:00+00:00"}),
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial")
    return repo, config


def _generate_keypair(tmp_path: Path) -> tuple[Path, Path]:
    openssl = shutil.which("openssl")
    assert openssl, "需要真实 openssl 可执行文件"
    key_path = tmp_path / "release_key.pem"
    pub_path = tmp_path / "release_public_key.pem"
    completed = subprocess.run(
        [
            openssl,
            "genpkey",
            "-algorithm",
            "RSA",
            "-pkeyopt",
            "rsa_keygen_bits:2048",
            "-out",
            str(key_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    os.chmod(key_path, 0o600)
    derived = subprocess.run(
        [openssl, "pkey", "-in", str(key_path), "-pubout", "-out", str(pub_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert derived.returncode == 0, derived.stderr
    return key_path, pub_path


def _write_sample_sbom(
    path: Path, *, content: str = '{"bomFormat":"CycloneDX"}\n'
) -> Path:
    path.write_text(content, encoding="utf-8")
    return path


def test_requirements_lock_is_hash_pinned_and_matches_intent() -> None:
    problems = dep_lock.validate_lock(
        _REAL_LOCK, _REAL_REQUIREMENTS, check_installed=True
    )
    assert problems == []
    packages = dep_lock.parse_lock(_REAL_LOCK)
    assert len(packages) >= 20
    for required in ("redis", "pynng", "pytest", "mypy", "ruff"):
        assert required in packages
    for name, record in packages.items():
        assert name == record["name"]
        assert record["version"]
        assert record["hashes"]
        for digest in record["hashes"]:
            assert len(digest) == 64
            assert int(digest, 16) >= 0
    assert dep_lock.main(["--check", "--check-installed"]) == 0


def test_lock_rejects_unpinned_missing_hash_duplicate_and_out_of_range(
    tmp_path: Path,
) -> None:
    req = tmp_path / "req.txt"
    req.write_text("redis>=5.0,<9.0\npynng>=0.9,<1\n", encoding="utf-8")
    digest = "a" * 64

    unpinned = tmp_path / "unpinned.lock"
    unpinned.write_text("redis>=5.0\n", encoding="utf-8")
    with pytest.raises(dep_lock.LockError):
        dep_lock.parse_lock(unpinned)

    no_hash = tmp_path / "no_hash.lock"
    no_hash.write_text("redis==8.1.0\n", encoding="utf-8")
    with pytest.raises(dep_lock.LockError):
        dep_lock.parse_lock(no_hash)

    duplicate = tmp_path / "dup.lock"
    duplicate.write_text(
        f"redis==8.1.0 --hash=sha256:{digest}\nredis==8.1.0 --hash=sha256:{digest}\n",
        encoding="utf-8",
    )
    with pytest.raises(dep_lock.LockError):
        dep_lock.parse_lock(duplicate)

    unsorted = tmp_path / "unsorted.lock"
    unsorted.write_text(
        f"redis==8.1.0 --hash=sha256:{digest}\npynng==0.9.0 --hash=sha256:{digest}\n",
        encoding="utf-8",
    )
    with pytest.raises(dep_lock.LockError):
        dep_lock.parse_lock(unsorted)

    stale = tmp_path / "stale.lock"
    stale.write_text(
        f"pynng==0.9.0 --hash=sha256:{digest}\nredis==8.1.0 --hash=sha256:{digest}\n",
        encoding="utf-8",
    )
    strict_req = tmp_path / "strict_req.txt"
    strict_req.write_text("redis>=9.0\n", encoding="utf-8")
    problems = dep_lock.validate_lock(stale, strict_req)
    assert any("锁定版本不满足意图约束" in item for item in problems)
    assert any("缺少必需顶级包" in item for item in problems)
    assert dep_lock.main(["--lock", str(no_hash), "--requirements", str(req)]) == 1


def test_sbom_is_deterministic_complete_and_check_detects_tamper(
    tmp_path: Path,
) -> None:
    first = tmp_path / "sbom1.json"
    second = tmp_path / "sbom2.json"
    built = sbom_mod.write_sbom(_REAL_LOCK, first, commit="deadbeefcafe")
    sbom_mod.write_sbom(_REAL_LOCK, second, commit="deadbeefcafe")

    assert first.read_bytes() == second.read_bytes()
    assert built["bomFormat"] == "CycloneDX"
    assert built["specVersion"] == "1.5"
    assert built["serialNumber"].startswith("urn:uuid:")
    assert built["metadata"]["timestamp"] == "1970-01-01T00:00:00Z"
    assert built["metadata"]["component"]["version"] == "deadbeefcafe"

    packages = dep_lock.parse_lock(_REAL_LOCK)
    components = built["components"]
    assert [item["name"] for item in components] == sorted(packages)
    assert len(components) == len(packages)
    for item in components:
        record = packages[item["name"]]
        assert item["version"] == record["version"]
        assert item["purl"] == f"pkg:pypi/{item['name']}@{item['version']}"
        assert item["hashes"] == [
            {"alg": "SHA-256", "content": digest} for digest in record["hashes"]
        ]

    text = first.read_text(encoding="utf-8")
    assert "PRIVATE KEY" not in text
    assert "url-secret" not in text
    assert sbom_mod.check_sbom(_REAL_LOCK, first, commit="deadbeefcafe") == []
    assert sbom_mod.check_sbom(_REAL_LOCK, first, commit="different") != []

    tampered = tmp_path / "sbom_tampered.json"
    tampered.write_text(
        text.replace('"specVersion": "1.5"', '"specVersion": "1.4"'),
        encoding="utf-8",
    )
    problems = sbom_mod.check_sbom(_REAL_LOCK, tampered, commit="deadbeefcafe")
    assert problems
    assert (
        sbom_mod.main(["--check", "--output", str(first), "--commit", "deadbeefcafe"])
        == 0
    )
    assert (
        sbom_mod.main(
            ["--check", "--output", str(tampered), "--commit", "deadbeefcafe"]
        )
        == 1
    )


def test_sign_verify_real_openssl_and_rejects_tamper_wrong_key_missing(
    tmp_path: Path,
) -> None:
    key_path, pub_path = _generate_keypair(tmp_path)
    artifact = tmp_path / "artifact.json"
    artifact.write_text('{"artifact_id":"task-engine-test"}\n', encoding="utf-8")
    sbom = _write_sample_sbom(tmp_path / "sbom.cdx.json")
    signature = tmp_path / "artifact.json.sig"

    result = sign_mod.sign_artifact(artifact, key_path, signature, sbom_path=sbom)
    assert result["signed"] is True
    assert result["artifact_sha256"] == _sha256_file(artifact)
    assert result["sbom_sha256"] == _sha256_file(sbom)
    assert "PRIVATE KEY" not in json.dumps(result)
    verified = sign_mod.verify_artifact(artifact, signature, pub_path, sbom_path=sbom)
    assert verified["verified"] is True
    assert (
        sign_mod.main(
            [
                "verify",
                "--artifact",
                str(artifact),
                "--sbom",
                str(sbom),
                "--signature",
                str(signature),
                "--public-key",
                str(pub_path),
            ]
        )
        == 0
    )

    original_artifact = artifact.read_bytes()
    artifact.write_bytes(original_artifact + b"tampered\n")
    with pytest.raises(sign_mod.SignError, match="验签失败"):
        sign_mod.verify_artifact(artifact, signature, pub_path, sbom_path=sbom)
    assert (
        sign_mod.main(
            [
                "verify",
                "--artifact",
                str(artifact),
                "--sbom",
                str(sbom),
                "--signature",
                str(signature),
                "--public-key",
                str(pub_path),
            ]
        )
        == 1
    )
    artifact.write_bytes(original_artifact)

    original_sbom = sbom.read_bytes()
    sbom.write_bytes(original_sbom + b" ")
    with pytest.raises(sign_mod.SignError):
        sign_mod.verify_artifact(artifact, signature, pub_path, sbom_path=sbom)
    sbom.write_bytes(original_sbom)

    wrong_dir = tmp_path / "wrong_keys"
    wrong_dir.mkdir()
    wrong_key, wrong_pub = _generate_keypair(wrong_dir)
    assert wrong_key.is_file() and wrong_pub != pub_path
    with pytest.raises(sign_mod.SignError):
        sign_mod.verify_artifact(artifact, signature, wrong_pub, sbom_path=sbom)

    missing_sig = tmp_path / "missing.sig"
    with pytest.raises(sign_mod.SignError, match="签名文件不存在"):
        sign_mod.verify_artifact(artifact, missing_sig, pub_path, sbom_path=sbom)

    os.chmod(key_path, 0o644)
    with pytest.raises(sign_mod.SignError, match="权限过宽"):
        sign_mod.sign_artifact(artifact, key_path, signature, sbom_path=sbom)
    os.chmod(key_path, stat.S_IRUSR | stat.S_IWUSR)


def test_freeze_unique_artifact_id_and_sbom_binding(tmp_path: Path) -> None:
    repo, config = _make_repo(tmp_path)
    sbom = _write_sample_sbom(tmp_path / "sbom.cdx.json")
    first = freeze_mod.build_manifest(repo, config, sbom_path=sbom)
    second = freeze_mod.build_manifest(repo, config, sbom_path=sbom)

    assert first == second
    commit = first["git_commit"]
    digest = first["artifact_digest"]
    assert first["artifact_id"] == f"task-engine-{commit[:12]}-{digest[:12]}"
    assert first["artifact_id"] == freeze_mod.artifact_id_for(commit, digest)
    assert first["sbom_sha256"] == _sha256_file(sbom)
    dependency_paths = {entry["path"] for entry in first["dependency_files"]}
    assert {
        "pyproject.toml",
        "requirements-optional.txt",
        "requirements.lock",
    } <= dependency_paths

    manifest_path = tmp_path / "artifact.json"
    manifest_path.write_text(
        json.dumps(first, ensure_ascii=False, sort_keys=True), encoding="utf-8"
    )
    assert freeze_mod.verify_manifest(manifest_path, repo, config, sbom_path=sbom) == []

    other_sbom = _write_sample_sbom(
        tmp_path / "other_sbom.cdx.json", content='{"bomFormat":"CycloneDX","x":1}\n'
    )
    third = freeze_mod.build_manifest(repo, config, sbom_path=other_sbom)
    assert third["artifact_digest"] != digest
    assert third["artifact_id"] != first["artifact_id"]

    tampered_id = dict(first)
    tampered_id["artifact_id"] = "task-engine-000000000000-000000000000"
    tampered_path = tmp_path / "tampered_id.json"
    tampered_path.write_text(json.dumps(tampered_id), encoding="utf-8")
    problems = freeze_mod.verify_manifest(tampered_path, repo, config, sbom_path=sbom)
    assert any("artifact_id 不一致" in item for item in problems)

    tampered_sbom = _write_sample_sbom(
        tmp_path / "tampered_sbom.cdx.json", content='{"bomFormat":"CycloneDX"}\n'
    )
    tampered_sbom.write_text('{"bomFormat":"tampered"}\n', encoding="utf-8")
    problems = freeze_mod.verify_manifest(
        manifest_path, repo, config, sbom_path=tampered_sbom
    )
    assert any("SBOM 摘要不一致" in item for item in problems)

    output = tmp_path / "cli-artifact.json"
    assert (
        freeze_mod.main(
            [
                "--repo-root",
                str(repo),
                "--config-dir",
                str(config),
                "--sbom",
                str(sbom),
                "--output",
                str(output),
            ]
        )
        == 0
    )
    record = json.loads(output.read_text(encoding="utf-8"))
    assert record["artifact_id"] == first["artifact_id"]
    assert (
        freeze_mod.main(
            [
                "--repo-root",
                str(repo),
                "--config-dir",
                str(config),
                "--sbom",
                str(sbom),
                "--verify",
                str(output),
            ]
        )
        == 0
    )


def test_ci_workflow_has_locked_supply_chain_and_no_secret_material() -> None:
    workflow = _WORKFLOW.read_text(encoding="utf-8")

    assert (
        workflow.count("python -m pip install --require-hashes -r requirements.lock")
        == 4
    )
    assert "windows-latest" in workflow
    assert "tests/test_platform_locks.py" in workflow
    assert "python scripts/validate_alerts.py --require-promtool" in workflow
    assert "pip install --upgrade pip" not in workflow
    assert "redis>=5" not in workflow
    assert "scripts/dependency_lock.py --check --check-installed" in workflow
    assert "scripts/generate_sbom.py" in workflow
    assert "scripts/generate_sbom.py --check" in workflow
    assert "--sbom task_io_logs/release/sbom.cdx.json" in workflow
    assert "scripts/freeze_artifact.py --verify" in workflow
    assert "scripts/sign_artifact.py sign" in workflow
    assert "scripts/sign_artifact.py verify" in workflow
    assert "secrets.RELEASE_SIGNING_KEY" in workflow
    assert "os.chmod(key_path, 0o600)" in workflow
    assert "BEGIN PRIVATE KEY" not in workflow
    assert "release-artifact" in workflow
    assert "retention-days: 30" in workflow
    assert "permissions:" in workflow and "contents: read" in workflow
    assert "needs: [quality, windows_portable, gate_perf, supply_chain]" in workflow
    assert (
        '[[ "$QUALITY_RESULT" == "success" && "$PERF_RESULT" == "success"' in workflow
    )
    assert '"$WINDOWS_RESULT" == "success"' in workflow
    assert "supply_chain" in workflow


def test_financial_release_pipeline_end_to_end(tmp_path: Path) -> None:
    """干净提交 → SBOM → 冻结 → 签名 → 验签/验真 → 篡改拒绝（真实 git/openssl）。"""
    repo, config = _make_repo(tmp_path)
    commit = _git(repo, "rev-parse", "HEAD").strip()
    sbom = tmp_path / "sbom.cdx.json"
    sbom_mod.write_sbom(repo / "requirements.lock", sbom, commit=commit)
    assert sbom_mod.check_sbom(repo / "requirements.lock", sbom, commit=commit) == []

    artifact = tmp_path / "artifact.json"
    manifest = freeze_mod.build_manifest(repo, config, sbom_path=sbom)
    artifact.write_text(
        json.dumps(manifest, ensure_ascii=False, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    assert manifest["git_commit"] == commit
    assert manifest["artifact_id"].startswith(f"task-engine-{commit[:12]}-")
    assert "super-secret-token" not in artifact.read_text(encoding="utf-8")

    keys_dir = tmp_path / "keys"
    keys_dir.mkdir()
    key_path, pub_path = _generate_keypair(keys_dir)
    signature = tmp_path / "artifact.json.sig"
    sign_mod.sign_artifact(artifact, key_path, signature, sbom_path=sbom)
    assert sign_mod.verify_artifact(artifact, signature, pub_path, sbom_path=sbom)[
        "verified"
    ]
    assert freeze_mod.verify_manifest(artifact, repo, config, sbom_path=sbom) == []

    artifact.write_text(
        artifact.read_text(encoding="utf-8").replace(
            '"schema_version": 1', '"schema_version": 2'
        ),
        encoding="utf-8",
    )
    with pytest.raises(sign_mod.SignError):
        sign_mod.verify_artifact(artifact, signature, pub_path, sbom_path=sbom)
    problems = freeze_mod.verify_manifest(artifact, repo, config, sbom_path=sbom)
    assert any("artifact_digest" in item for item in problems)
