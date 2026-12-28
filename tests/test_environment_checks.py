"""E-02/E-03：Redis 基线与 POSIX/cwd/路径启动校验。"""

from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from task_engine.core.environment_checks import (
    StartupEnvironmentError,
    is_loopback_bind,
    validate_startup_environment,
)
from task_engine.core.redis_compat import (
    REDIS_BASELINE,
    classify_redis_version,
    parse_redis_version,
    redis_version_note,
)
from task_engine.network.messaging.adapters.redis_stream import RedisStreamAdapter
from task_engine.network.messaging.errors import RouteUnavailable
from task_engine.network.messaging.policy import ChannelPolicy, Guarantee


@pytest.mark.parametrize("host", ["127.0.0.1", "127.0.1.2", "localhost", "::1"])
def test_loopback_hosts_are_detected(host: str) -> None:
    assert is_loopback_bind(host) is True


@pytest.mark.parametrize("host", ["0.0.0.0", "10.0.0.8", "prod.internal", ""])
def test_non_loopback_hosts_are_detected(host: str) -> None:
    assert is_loopback_bind(host) is False


def test_non_posix_platform_rejected() -> None:
    with pytest.raises(StartupEnvironmentError, match="POSIX"):
        validate_startup_environment(http_host="127.0.0.1", platform_name="nt")


def test_missing_cwd_rejected(tmp_path: Path) -> None:
    missing = tmp_path / "does-not-exist"
    with pytest.raises(StartupEnvironmentError, match="工作目录"):
        validate_startup_environment(http_host="127.0.0.1", cwd=str(missing))


def test_cwd_lookup_failure_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    def exploded() -> str:
        raise FileNotFoundError("cwd deleted")

    monkeypatch.setattr("task_engine.core.environment_checks.os.getcwd", exploded)
    with pytest.raises(StartupEnvironmentError, match="当前工作目录不可用"):
        validate_startup_environment(http_host="127.0.0.1")


def test_loopback_allows_relative_paths_and_resolves(tmp_path: Path) -> None:
    report = validate_startup_environment(
        http_host="127.0.0.1",
        cwd=str(tmp_path),
        paths={
            "jobs.db": "task_io_logs/jobs.db",
            "audit.db": "/var/lib/task-engine/audit.db",
            "log_file": "",
            "nng_ingest_journal": "off",
        },
    )
    assert report["cwd"] == str(tmp_path)
    assert report["paths"]["jobs.db"] == str(tmp_path / "task_io_logs/jobs.db")
    assert report["paths"]["audit.db"] == "/var/lib/task-engine/audit.db"
    assert "log_file" not in report["paths"]
    assert "nng_ingest_journal" not in report["paths"]
    assert any("jobs.db" in item and "解析为" in item for item in report["warnings"])


def test_production_rejects_relative_paths(tmp_path: Path) -> None:
    with pytest.raises(StartupEnvironmentError, match="绝对路径") as exc_info:
        validate_startup_environment(
            http_host="0.0.0.0",
            cwd=str(tmp_path),
            paths={"jobs.db": "task_io_logs/jobs.db"},
        )
    assert "jobs.db" in str(exc_info.value)
    assert "task_io_logs/jobs.db" in str(exc_info.value)


def test_production_accepts_absolute_paths(tmp_path: Path) -> None:
    db = str(tmp_path / "jobs.db")
    report = validate_startup_environment(
        http_host="10.0.0.8",
        cwd=str(tmp_path),
        paths={"jobs.db": db, "history_db": "off"},
    )
    assert report["paths"] == {"jobs.db": db}
    assert report["warnings"] == []


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("7.2.4", (7, 2)),
        ("6.0.16", (6, 0)),
        ("5.0", (5, 0)),
        ("not-a-version", None),
        ("", None),
    ],
)
def test_parse_redis_version(version: str, expected: tuple[int, int] | None) -> None:
    assert parse_redis_version(version) == expected


@pytest.mark.parametrize(
    ("version", "category"),
    [
        ("7.2.0", "baseline"),
        ("7.4.1", "baseline"),
        ("6.0.16", "legacy_fallback"),
        ("7.0.15", "legacy_fallback"),
        ("5.0.14", "unsupported"),
        ("", "unknown"),
    ],
)
def test_classify_redis_version(version: str, category: str) -> None:
    assert classify_redis_version(version) == category
    note = redis_version_note(version)
    assert f"{REDIS_BASELINE[0]}.{REDIS_BASELINE[1]}" in note


def test_redis_adapter_error_includes_baseline_note() -> None:
    client = MagicMock()
    client.ping.return_value = True
    client.info.return_value = {"redis_version": "6.0.16"}
    client.xautoclaim.side_effect = Exception(
        "unknown command `XAUTOCLAIM`, with args beginning with: `probe`"
    )
    adapter = RedisStreamAdapter(client=client, claim_interval=1000)
    try:
        with pytest.raises(RouteUnavailable, match="XAUTOCLAIM") as exc_info:
            adapter.subscribe(ChannelPolicy("trade.signal", Guarantee.RELIABLE))
        message = str(exc_info.value)
        assert "6.0.16" in message
        assert "7.2" in message
        assert "6.0 回退路径" in message
    finally:
        adapter.close()


def test_redis_consumer_logs_baseline_on_fallback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    import task_engine.tasks.redis_consumer as rc_mod

    fake = MagicMock()
    fake.info.return_value = {"redis_version": "6.0.16"}
    fake.xautoclaim.side_effect = Exception("unknown command `XAUTOCLAIM`")
    fake.xpending_range.return_value = []
    with (
        patch.object(rc_mod.redis.Redis, "from_url", return_value=fake),
        caplog.at_level(logging.WARNING, logger=rc_mod.__name__),
    ):
        task = rc_mod.RedisConsumerTask(
            redis_url="redis://localhost:6379/0",
            name="redis-baseline-test",
        )
    assert task._reclaim_mode == "xclaim"
    assert any("7.2" in record.message for record in caplog.records)
    assert any("6.0.16" in record.message for record in caplog.records)


def test_prepare_config_rejects_relative_path_in_production(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from task_engine.config import ConfigStore
    from task_engine.run import _EngineState, _prepare_config_and_modes

    monkeypatch.delenv("TASK_ENGINE_HISTORY_DB", raising=False)
    store = ConfigStore(tmp_path / "cfg")
    store.ensure_dirs()
    prod = _EngineState(
        config_store=store,
        http_host="0.0.0.0",
        auth_token="prod-token",
        job_db="task_io_logs/jobs.db",
        audit_log=str(tmp_path / "audit.db"),
        approvals_db=str(tmp_path / "approvals.db"),
        nng_ingest_journal="off",
    )
    assert _prepare_config_and_modes(prod) == 2

    dev = _EngineState(
        config_store=store,
        http_host="127.0.0.1",
        job_db="task_io_logs/jobs.db",
        audit_log=str(tmp_path / "audit.db"),
        approvals_db=str(tmp_path / "approvals.db"),
        nng_ingest_journal="off",
    )
    assert _prepare_config_and_modes(dev) == 0
