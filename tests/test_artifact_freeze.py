"""运行配置/制品冻结脚本回归：干净工作树、确定性摘要、脱敏与验真。"""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "freeze_artifact.py"


def _load_freeze():
    spec = importlib.util.spec_from_file_location("freeze_artifact_under_test", _SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    )
    return completed.stdout


def _make_repo(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")

    (repo / "main.py").write_text("print('v1')\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text("[tool.sample]\n", encoding="utf-8")
    (repo / "requirements-optional.txt").write_text(
        "redis>=5.0,<7.0\n", encoding="utf-8"
    )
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
        json.dumps(
            {
                "name": "demo",
                "enabled": True,
                "params": {"api_token": "task-secret"},
            }
        ),
        encoding="utf-8",
    )
    # 运行期生成文件不属于冻结配置
    (config / "registry.json").write_text(
        json.dumps({"generated_at": "2026-12-27T00:00:00+00:00"}),
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial")
    return repo, config


def test_freeze_manifest_is_deterministic_and_redacted(tmp_path: Path) -> None:
    freeze = _load_freeze()
    repo, config = _make_repo(tmp_path)

    first = freeze.build_manifest(repo, config)
    second = freeze.build_manifest(repo, config)

    assert first == second
    assert first["artifact_digest"] == second["artifact_digest"]
    assert first["git_commit"] == _git(repo, "rev-parse", "HEAD").strip()
    assert first["git_tree"] == _git(repo, "rev-parse", "HEAD^{tree}").strip()
    config_paths = [entry["path"] for entry in first["config"]["files"]]
    assert config_paths == ["engine.json", "tasks/demo.json"]
    assert "registry.json" not in config_paths
    dependency_paths = {entry["path"] for entry in first["dependency_files"]}
    assert dependency_paths == {"pyproject.toml", "requirements-optional.txt"}

    serialized = json.dumps(first, ensure_ascii=False)
    assert "super-secret-token" not in serialized
    assert "url-secret" not in serialized
    assert "task-secret" not in serialized
    redacted = first["config"]["redacted"]
    assert redacted["engine.json"]["server"]["auth_token"] == "***"
    assert redacted["engine.json"]["coordination"]["redis_url"] == (
        "redis://:***@127.0.0.1:6379/0"
    )
    assert redacted["tasks/demo.json"]["params"]["api_token"] == "***"


def test_freeze_rejects_dirty_worktree(tmp_path: Path) -> None:
    freeze = _load_freeze()
    repo, config = _make_repo(tmp_path)
    (repo / "main.py").write_text("print('dirty')\n", encoding="utf-8")

    with pytest.raises(freeze.FreezeError, match="工作树不干净"):
        freeze.build_manifest(repo, config)


def test_freeze_cli_writes_and_verifies_manifest(tmp_path: Path) -> None:
    freeze = _load_freeze()
    repo, config = _make_repo(tmp_path)
    output = tmp_path / "out" / "artifact.json"

    assert (
        freeze.main(
            [
                "--repo-root",
                str(repo),
                "--config-dir",
                str(config),
                "--output",
                str(output),
            ]
        )
        == 0
    )
    assert output.is_file()
    assert (
        freeze.main(
            [
                "--repo-root",
                str(repo),
                "--config-dir",
                str(config),
                "--verify",
                str(output),
            ]
        )
        == 0
    )


def test_verify_detects_config_change_and_commit_drift(tmp_path: Path) -> None:
    freeze = _load_freeze()
    repo, config = _make_repo(tmp_path)
    manifest = freeze.build_manifest(repo, config)
    manifest_path = tmp_path / "artifact.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    (config / "tasks" / "demo.json").write_text(
        json.dumps(
            {"name": "demo", "enabled": False, "params": {"api_token": "task-secret"}}
        ),
        encoding="utf-8",
    )
    problems = freeze.verify_manifest(manifest_path, repo, config)
    assert any("工作树不干净" in item for item in problems)
    assert any("运行配置 内容变更: tasks/demo.json" in item for item in problems)

    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "config change")
    problems = freeze.verify_manifest(manifest_path, repo, config)
    assert any("git_commit 不一致" in item for item in problems)
    assert any("运行配置 内容变更: tasks/demo.json" in item for item in problems)


def test_verify_detects_tampered_manifest_digest(tmp_path: Path) -> None:
    freeze = _load_freeze()
    repo, config = _make_repo(tmp_path)
    manifest = freeze.build_manifest(repo, config)
    manifest["config"]["redacted"]["engine.json"]["server"]["auth_token"] = "hacked"
    manifest_path = tmp_path / "artifact.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    problems = freeze.verify_manifest(manifest_path, repo, config)

    assert any("artifact_digest" in item for item in problems)
