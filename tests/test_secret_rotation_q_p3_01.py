"""Q-P3-01 滚动重启轮换：指标、审计、失败路径与旧 token 拒绝契约。"""

from __future__ import annotations

import json
import socket
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest
from task_engine.config import ConfigError, ConfigStore
from task_engine.core.security import (
    ROLE_ADMIN,
    ApprovalStore,
    AuditLog,
    Principal,
    SecurityGate,
    reset_rotation_metrics,
    rotation_metrics_prometheus,
    rotation_metrics_snapshot,
)
from task_engine.network.http.api_server import APIServer
from task_engine.network.http.health import HealthServer
from task_engine.run import _build_security_gate, _engine_metrics, _EngineState

METRIC_NAMES = (
    "task_secret_rotation_attempts_total",
    "task_secret_rotation_success_total",
    "task_secret_rotation_failures_total",
    "task_auth_old_token_rejected_total",
)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
) -> tuple[int, Any, dict[str, str]]:
    request = urllib.request.Request(url, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            body = response.read().decode("utf-8")
            return response.status, _parse(body), dict(response.headers)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8")
        return exc.code, _parse(body), dict(exc.headers)


def _parse(body: str) -> Any:
    try:
        return json.loads(body)
    except json.JSONDecodeError:
        return body


def _store_with_engine(root: Path, patch: dict[str, dict[str, Any]]) -> ConfigStore:
    store = ConfigStore(root)
    store.ensure_dirs()
    engine = store.load_engine_raw()
    engine["server"].update(patch.get("server", {}))
    engine["coordination"].update(patch.get("coordination", {}))
    (root / "engine.json").write_text(json.dumps(engine), encoding="utf-8")
    return store


def _metrics_text() -> str:
    return rotation_metrics_prometheus()


def _assert_four_metric_names(text: str) -> None:
    for name in METRIC_NAMES:
        assert name in text, name


def test_config_secret_rotation_metrics_and_no_plaintext(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reset_rotation_metrics()
    assert rotation_metrics_snapshot() == {
        "attempts": 0,
        "success": 0,
        "failures": 0,
        "old_token_rejections": 0,
    }
    _assert_four_metric_names(_metrics_text())

    # 明文开发配置不引用 secret：不计入轮换尝试
    dev_store = _store_with_engine(
        tmp_path / "dev", {"server": {"auth_token": "dev-plain-token"}}
    )
    assert dev_store.load_engine()["server"]["auth_token"] == "dev-plain-token"
    assert rotation_metrics_snapshot()["attempts"] == 0

    # env: 引用成功解析：attempt + success 各 1，指标不含明文值
    secret_value = "q-p3-env-secret-value"
    monkeypatch.setenv("Q_P3_AUTH_TOKEN", secret_value)
    env_store = _store_with_engine(
        tmp_path / "env", {"server": {"auth_token": "env:Q_P3_AUTH_TOKEN"}}
    )
    assert env_store.load_engine()["server"]["auth_token"] == secret_value
    snapshot = rotation_metrics_snapshot()
    assert snapshot["attempts"] == 1
    assert snapshot["success"] == 1
    assert snapshot["failures"] == 0
    text = _metrics_text()
    _assert_four_metric_names(text)
    assert "task_secret_rotation_attempts_total 1" in text
    assert "task_secret_rotation_success_total 1" in text
    assert "task_secret_rotation_failures_total 0" in text
    assert secret_value not in text


def test_config_secret_failure_paths_count_metrics_without_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reset_rotation_metrics()

    def _fail_and_count(
        root: Path,
        patch: dict[str, dict[str, Any]],
        match: str,
        forbidden: str = "",
    ) -> None:
        before = rotation_metrics_snapshot()
        store = _store_with_engine(root, patch)
        with pytest.raises(ConfigError, match=match) as excinfo:
            store.load_engine()
        after = rotation_metrics_snapshot()
        assert after["attempts"] == before["attempts"] + 1
        assert after["failures"] == before["failures"] + 1
        assert after["success"] == before["success"]
        text = _metrics_text()
        if forbidden:
            assert forbidden not in str(excinfo.value)
            assert forbidden not in text

    monkeypatch.delenv("Q_P3_MISSING", raising=False)
    _fail_and_count(
        tmp_path / "missing",
        {"server": {"auth_token": "env:Q_P3_MISSING"}},
        "not set",
    )

    monkeypatch.setenv("Q_P3_EMPTY", "   ")
    _fail_and_count(
        tmp_path / "empty-env",
        {"server": {"auth_token": "env:Q_P3_EMPTY"}},
        "empty",
    )

    _fail_and_count(
        tmp_path / "vault",
        {"server": {"auth_token": "vault:prod/token"}},
        "not configured",
    )

    config_dir = tmp_path / "filecfg"
    store = ConfigStore(config_dir)
    store.ensure_dirs()
    secrets_dir = config_dir / "secrets"
    secrets_dir.mkdir()
    secret_file = secrets_dir / "token"
    file_secret = "q-p3-file-secret-value"
    secret_file.write_text(file_secret + "\n", encoding="utf-8")
    secret_file.chmod(0o644)
    _fail_and_count(
        config_dir,
        {"server": {"auth_token": "file:secrets/token"}},
        "other-user",
        forbidden=file_secret,
    )
    secret_file.chmod(0o620)
    _fail_and_count(
        config_dir,
        {"server": {"auth_token": "file:secrets/token"}},
        "group-writable",
        forbidden=file_secret,
    )
    secret_file.chmod(0o640)
    secret_file.write_text("\n", encoding="utf-8")
    _fail_and_count(
        config_dir,
        {"server": {"auth_token": "file:secrets/token"}},
        "empty",
    )
    secret_file.unlink()
    _fail_and_count(
        config_dir,
        {"server": {"auth_token": "file:secrets/token"}},
        "not readable",
    )


def test_rbac_rotation_audit_and_metrics_success_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reset_rotation_metrics()
    old_token = "q-p3-rbac-old-value"
    new_token = "q-p3-rbac-new-value"
    monkeypatch.setenv("Q_P3_RBAC_OLD", old_token)
    monkeypatch.setenv("Q_P3_RBAC_NEW", new_token)
    config = tmp_path / "rbac.json"
    config.write_text(
        json.dumps(
            {
                "tokens": {
                    "env:Q_P3_RBAC_OLD": {
                        "subject": "alice",
                        "roles": ["admin"],
                    },
                    "env:Q_P3_RBAC_NEW": {
                        "subject": "bob",
                        "roles": ["viewer"],
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    state = _EngineState(
        rbac_config=str(config),
        audit_log=str(tmp_path / "audit.db"),
        approvals_db=str(tmp_path / "approvals.db"),
    )
    gate = _build_security_gate(state)
    assert gate is not None
    try:
        assert gate.principal_for(old_token) is not None
        assert gate.principal_for(new_token) is not None
        snapshot = rotation_metrics_snapshot()
        assert snapshot["attempts"] == 1
        assert snapshot["success"] == 1
        assert snapshot["failures"] == 0

        events = gate.audit_events(limit=20)
        rotation = [event for event in events if event["action"] == "secret:rotation"]
        assert rotation, events
        latest = rotation[-1]
        assert latest["outcome"] == "allowed"
        assert latest["actor"] == "system"
        assert latest["detail"]["scope"] == "rbac_tokens"
        assert latest["detail"]["result"] == "success"
        assert latest["detail"]["ring_size"] == 2
        assert latest["detail"]["principal_count"] == 2
        serialized = json.dumps(events, ensure_ascii=False)
        assert old_token not in serialized
        assert new_token not in serialized
    finally:
        gate.close()


def test_rbac_rotation_failure_audit_and_metrics_without_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reset_rotation_metrics()
    audit_path = tmp_path / "audit.db"
    approvals_path = tmp_path / "approvals.db"

    def _read_events() -> list[dict[str, Any]]:
        audit = AuditLog(audit_path)
        try:
            return audit.events(limit=50)
        finally:
            audit.close()

    monkeypatch.delenv("Q_P3_RBAC_MISSING", raising=False)
    missing = tmp_path / "missing.json"
    missing.write_text(
        json.dumps(
            {
                "tokens": {
                    "env:Q_P3_RBAC_MISSING": {
                        "subject": "alice",
                        "roles": ["admin"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    before = rotation_metrics_snapshot()
    state = _EngineState(
        rbac_config=str(missing),
        audit_log=str(audit_path),
        approvals_db=str(approvals_path),
    )
    with pytest.raises(RuntimeError):
        _build_security_gate(state)
    after = rotation_metrics_snapshot()
    assert after["attempts"] == before["attempts"] + 1
    assert after["failures"] == before["failures"] + 1
    assert after["success"] == before["success"]
    events = _read_events()
    denied = [
        event
        for event in events
        if event["action"] == "secret:rotation" and event["outcome"] == "denied"
    ]
    assert denied, events
    assert denied[-1]["detail"]["scope"] == "rbac_tokens"
    assert denied[-1]["detail"]["result"] == "failure"
    assert denied[-1]["detail"]["reason"] == "RuntimeError"
    assert "Q_P3_RBAC_MISSING" not in json.dumps(denied[-1], ensure_ascii=False)

    # 文件 secret 权限过宽 + 明文 token 配置失败（角色非法）：审计不含明文
    file_dir = tmp_path / "filecfg"
    file_dir.mkdir()
    secrets_dir = file_dir / "secrets"
    secrets_dir.mkdir()
    secret_file = secrets_dir / "token"
    file_secret = "q-p3-rbac-file-secret"
    secret_file.write_text(file_secret + "\n", encoding="utf-8")
    secret_file.chmod(0o644)
    file_config = file_dir / "rbac.json"
    file_config.write_text(
        json.dumps(
            {
                "tokens": {
                    "file:secrets/token": {
                        "subject": "alice",
                        "roles": ["admin"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    state = _EngineState(
        rbac_config=str(file_config),
        audit_log=str(audit_path),
        approvals_db=str(approvals_path),
    )
    with pytest.raises(RuntimeError) as excinfo:
        _build_security_gate(state)
    assert file_secret not in str(excinfo.value)
    events = _read_events()
    assert file_secret not in json.dumps(events, ensure_ascii=False)
    assert file_secret not in _metrics_text()

    plaintext_token = "q-p3-plaintext-token-key"
    invalid_roles = tmp_path / "invalid_roles.json"
    invalid_roles.write_text(
        json.dumps(
            {
                "tokens": {
                    plaintext_token: {
                        "subject": "alice",
                        "roles": ["not-a-role"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    state = _EngineState(
        rbac_config=str(invalid_roles),
        audit_log=str(audit_path),
        approvals_db=str(approvals_path),
    )
    with pytest.raises(RuntimeError):
        _build_security_gate(state)
    events = _read_events()
    serialized = json.dumps(events, ensure_ascii=False)
    assert plaintext_token not in serialized
    assert plaintext_token not in _metrics_text()


def test_rolling_restart_old_token_rejected_with_metric_and_audit(
    tmp_path: Path,
) -> None:
    reset_rotation_metrics()
    old_token = "q-p3-old-api-token"
    new_token = "q-p3-new-api-token"

    # 灰度窗口内：ring 同时接受旧/新 token
    gray_gate = SecurityGate(
        audit=AuditLog(tmp_path / "gray-audit.db"),
        approvals=ApprovalStore(tmp_path / "gray-approvals.db"),
        token_principals={
            old_token: Principal("alice", frozenset({ROLE_ADMIN})),
            new_token: Principal("alice", frozenset({ROLE_ADMIN})),
        },
        audit_reads=False,
    )
    gray_port = _free_port()
    gray = APIServer(
        services=[],
        host="127.0.0.1",
        port=gray_port,
        auth_token=f"{old_token}\n{new_token}",
        security=gray_gate,
    )
    gray.start()
    try:
        base = f"http://127.0.0.1:{gray_port}"
        status, _body, _headers = _request(
            "GET", f"{base}/api/v1/services", headers={"X-API-Token": old_token}
        )
        assert status == 200
        status, _body, _headers = _request(
            "GET", f"{base}/api/v1/services", headers={"X-API-Token": new_token}
        )
        assert status == 200
    finally:
        gray.stop()
        gray_gate.close()

    # 滚动重启完成：只用新 token；旧 token 窗口外被 401 拒绝并计入指标/审计
    new_gate = SecurityGate(
        audit=AuditLog(tmp_path / "new-audit.db"),
        approvals=ApprovalStore(tmp_path / "new-approvals.db"),
        token_principals={
            new_token: Principal("alice", frozenset({ROLE_ADMIN})),
        },
        audit_reads=False,
    )
    new_port = _free_port()
    restarted = APIServer(
        services=[],
        host="127.0.0.1",
        port=new_port,
        auth_token=new_token,
        security=new_gate,
    )
    restarted.start()
    try:
        before = rotation_metrics_snapshot()
        base = f"http://127.0.0.1:{new_port}"
        status, body, _headers = _request(
            "GET", f"{base}/api/v1/services", headers={"X-API-Token": old_token}
        )
        assert status == 401
        assert body == {"error": "authentication required"}
        after = rotation_metrics_snapshot()
        assert after["old_token_rejections"] == before["old_token_rejections"] + 1
        assert after["attempts"] == 2
        assert after["success"] == 2
        assert "task_auth_old_token_rejected_total 1" in _metrics_text()

        events = new_gate.audit_events(limit=20)
        rejected = [
            event
            for event in events
            if event["action"] == "auth:reject" and event["outcome"] == "denied"
        ]
        assert rejected, events
        serialized = json.dumps(events, ensure_ascii=False)
        assert old_token not in serialized
        assert new_token not in serialized

        status, _body, _headers = _request(
            "GET", f"{base}/api/v1/services", headers={"X-API-Token": new_token}
        )
        assert status == 200
    finally:
        restarted.stop()
        new_gate.close()


def test_health_old_token_rejection_metric_and_engine_metrics_output() -> None:
    reset_rotation_metrics()
    new_token = "q-p3-health-new-token"
    old_token = "q-p3-health-old-token"
    health = HealthServer(
        services=[],
        host="127.0.0.1",
        port=_free_port(),
        auth_token=new_token,
        metrics_provider=_metrics_text,
    )
    health.start()
    try:
        port = health._actual_port  # noqa: SLF001 - 读取实际监听端口
        base = f"http://127.0.0.1:{port}"
        status, _body, _headers = _request(
            "GET",
            f"{base}/status",
            headers={"X-Auth-Token": old_token},
        )
        assert status == 401
        snapshot = rotation_metrics_snapshot()
        assert snapshot["old_token_rejections"] == 1
        assert snapshot["attempts"] == 1
        assert snapshot["success"] == 1

        status, metrics_body, _headers = _request(
            "GET",
            f"{base}/metrics",
            headers={"X-Auth-Token": new_token},
        )
        assert status == 200
        _assert_four_metric_names(str(metrics_body))
        assert old_token not in str(metrics_body)
        assert new_token not in str(metrics_body)

        state = _EngineState()
        state.health = health
        engine_metrics = _engine_metrics(state)
        _assert_four_metric_names(engine_metrics)
        assert "task_secret_rotation_attempts_total 1" in engine_metrics
        assert "task_secret_rotation_success_total 1" in engine_metrics
        assert "task_auth_old_token_rejected_total 1" in engine_metrics
        assert new_token not in engine_metrics
        assert old_token not in engine_metrics
    finally:
        health.stop()
