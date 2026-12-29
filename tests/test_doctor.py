"""doctor 单命令环境自检（M-02）成功与失败路径测试。"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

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


doctor = _load_script("doctor_under_test", "doctor.py")


def _write_engine(config_dir: Path, payload: dict) -> None:
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "engine.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )


def _write_registry(config_dir: Path) -> None:
    (config_dir / "registry.json").write_text(
        json.dumps({"count": 0, "tasks": []}, ensure_ascii=False), encoding="utf-8"
    )


def _healthy_args(tmp_path: Path) -> dict:
    config_dir = tmp_path / "config"
    _write_engine(
        config_dir,
        {
            "server": {
                "http_host": "127.0.0.1",
                "http_port": 0,
                "api_port": 0,
            }
        },
    )
    _write_registry(config_dir)
    return {
        "config_dir": config_dir,
        "workspace_root": tmp_path,
        "check_installed": False,
        "check_ports": False,
        "min_free_mb": 1,
        "dependency_probe": lambda _: [],
        "disk_probe": lambda _: 10 * 1024 * 1024 * 1024,
    }


def _by_name(results) -> dict:
    return {item.name: item for item in results}


def test_doctor_healthy_config_passes(tmp_path: Path) -> None:
    results = doctor.run_doctor(**_healthy_args(tmp_path))

    assert doctor.report_is_ok(results) is True
    names = [item.name for item in results]
    assert names[:4] == ["python", "dependencies", "config", "secrets"]
    assert "disk" in names and "redis" in names
    assert _by_name(results)["config"].status == "ok"
    assert _by_name(results)["secrets"].status == "ok"
    assert _by_name(results)["registry"].status == "ok"


def test_doctor_missing_config_dir_fails_with_suggestion(tmp_path: Path) -> None:
    results = doctor.run_doctor(
        tmp_path / "missing-config",
        workspace_root=tmp_path,
        check_installed=False,
        check_ports=False,
        min_free_mb=1,
        dependency_probe=lambda _: [],
        disk_probe=lambda _: 10 * 1024 * 1024 * 1024,
    )
    config = _by_name(results)["config"]
    assert config.status == "fail"
    assert config.suggestion
    assert doctor.report_is_ok(results) is False


def test_doctor_reports_unresolved_secret_reference(tmp_path: Path) -> None:
    args = _healthy_args(tmp_path)
    _write_engine(
        args["config_dir"],
        {
            "server": {
                "http_host": "127.0.0.1",
                "http_port": 0,
                "api_port": 0,
                "auth_token": "env:TASK_ENGINE_TEST_MISSING_SECRET_FOR_DOCTOR",
            }
        },
    )
    results = doctor.run_doctor(**args)
    secrets = _by_name(results)["secrets"]
    assert secrets.status == "fail"
    assert "Secret 引用解析失败" in secrets.detail
    assert secrets.suggestion
    assert doctor.report_is_ok(results) is False


def test_doctor_reports_invalid_config_key(tmp_path: Path) -> None:
    args = _healthy_args(tmp_path)
    _write_engine(
        args["config_dir"],
        {
            "server": {"http_port": 0},
            "unknown_section": {"x": 1},
        },
    )
    results = doctor.run_doctor(**args)
    config = _by_name(results)["config"]
    assert config.status == "fail"
    assert "schema" in config.detail
    assert config.suggestion


def test_doctor_reports_port_conflict(tmp_path: Path) -> None:
    args = _healthy_args(tmp_path)
    _write_engine(
        args["config_dir"],
        {
            "server": {
                "http_host": "127.0.0.1",
                "http_port": 18765,
                "api_port": 18766,
            }
        },
    )
    args["check_ports"] = True
    args["port_probe"] = lambda host, port: False
    results = doctor.run_doctor(**args)
    by_name = _by_name(results)
    assert by_name["port-http"].status == "fail"
    assert by_name["port-api"].status == "fail"
    assert "18765" in by_name["port-http"].detail
    assert by_name["port-http"].suggestion


def test_doctor_reports_low_disk(tmp_path: Path) -> None:
    args = _healthy_args(tmp_path)
    args["min_free_mb"] = 1024
    args["disk_probe"] = lambda _: 10 * 1024 * 1024  # 10 MB
    results = doctor.run_doctor(**args)
    disk = _by_name(results)["disk"]
    assert disk.status == "fail"
    assert "低于阈值" in disk.detail
    assert disk.suggestion


def test_doctor_reports_redis_failure_without_leaking_url(tmp_path: Path) -> None:
    args = _healthy_args(tmp_path)
    secret_url = "redis://user:super-secret-pw@127.0.0.1:6379/2"
    _write_engine(
        args["config_dir"],
        {
            "server": {"http_port": 0, "api_port": 0},
            "coordination": {"enabled": True, "redis_url": secret_url},
        },
    )
    args["redis_probe"] = lambda url: (False, "Redis 连接失败（ConnectionError）")
    results = doctor.run_doctor(**args)
    redis_result = _by_name(results)["redis"]
    assert redis_result.status == "fail"
    assert redis_result.suggestion
    assert "super-secret-pw" not in redis_result.detail
    assert "super-secret-pw" not in redis_result.suggestion


def test_doctor_coordination_enabled_without_url_fails(tmp_path: Path) -> None:
    args = _healthy_args(tmp_path)
    _write_engine(
        args["config_dir"],
        {
            "server": {"http_port": 0, "api_port": 0},
            "coordination": {"enabled": True, "redis_url": ""},
        },
    )
    results = doctor.run_doctor(**args)
    redis_result = _by_name(results)["redis"]
    assert redis_result.status == "fail"
    assert "未配置 redis_url" in redis_result.detail


def test_doctor_dependency_failure_is_reported(tmp_path: Path) -> None:
    args = _healthy_args(tmp_path)
    args["dependency_probe"] = lambda _: ["环境未安装锁定依赖: pynng==1.7.2"]
    results = doctor.run_doctor(**args)
    dep = _by_name(results)["dependencies"]
    assert dep.status == "fail"
    assert "pynng" in dep.detail
    assert "pip install" in dep.suggestion


def test_doctor_main_exit_codes_and_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args = _healthy_args(tmp_path)
    rc = doctor.main(
        [
            "--config-dir",
            str(args["config_dir"]),
            "--workspace-root",
            str(tmp_path),
            "--skip-installed",
            "--skip-ports",
            "--min-free-mb",
            "1",
            "--json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert [item["name"] for item in payload["checks"]][:2] == [
        "python",
        "dependencies",
    ]

    bad_rc = doctor.main(
        [
            "--config-dir",
            str(tmp_path / "does-not-exist"),
            "--workspace-root",
            str(tmp_path),
            "--skip-installed",
            "--skip-ports",
            "--min-free-mb",
            "1",
        ]
    )
    assert bad_rc == 1


def test_cli_routes_doctor_without_running_engine(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from task_engine.cli import main as cli_main

    args = _healthy_args(tmp_path)
    rc = cli_main(
        [
            "doctor",
            "--config-dir",
            str(args["config_dir"]),
            "--workspace-root",
            str(tmp_path),
            "--skip-installed",
            "--skip-ports",
            "--min-free-mb",
            "1",
        ]
    )
    output = capsys.readouterr().out
    assert rc == 0
    assert "自检通过" in output
