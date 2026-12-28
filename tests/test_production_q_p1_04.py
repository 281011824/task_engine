"""Q-P1-04（SEC-P1-01）生产安全基线回归：Secret 引用、轮换与强制 RBAC。"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from task_engine.config import ConfigError, ConfigStore
from task_engine.core.security import (
    SecretError,
    parse_token_ring,
    token_matches,
)
from task_engine.network.http.api_server import APIServer
from task_engine.network.http.health import HealthServer


def _free_port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _request(
    method: str, url: str, headers: dict[str, str] | None = None
) -> tuple[int, dict]:
    request = urllib.request.Request(url, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=3) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = {"raw": raw}
        return exc.code, payload


def _store_with_engine(tmp_path: Path, engine_patch: dict) -> tuple[ConfigStore, Path]:
    config_dir = tmp_path / "cfg"
    store = ConfigStore(config_dir)
    store.ensure_dirs()
    engine = store.load_engine_raw()
    engine["server"].update(engine_patch.get("server", {}))
    engine["coordination"].update(engine_patch.get("coordination", {}))
    engine_file = config_dir / "engine.json"
    engine_file.write_text(json.dumps(engine), encoding="utf-8")
    return store, engine_file


def test_engine_secret_refs_resolve_redact_and_write_preserves_ref(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TE_TEST_AUTH_TOKEN", "env-secret-token")
    monkeypatch.setenv("TE_TEST_REDIS_URL", "redis://:redis-secret@127.0.0.1:6379/0")
    store, engine_file = _store_with_engine(
        tmp_path,
        {
            "server": {"auth_token": "env:TE_TEST_AUTH_TOKEN"},
            "coordination": {"redis_url": "env:TE_TEST_REDIS_URL"},
        },
    )

    resolved = store.load_engine()
    assert resolved["server"]["auth_token"] == "env-secret-token"
    assert resolved["coordination"]["redis_url"] == (
        "redis://:redis-secret@127.0.0.1:6379/0"
    )
    defaults = store.parser_defaults()
    assert defaults["auth_token"] == "env-secret-token"
    assert defaults["redis_url"] == "redis://:redis-secret@127.0.0.1:6379/0"

    raw = store.load_engine_raw()
    assert raw["server"]["auth_token"] == "env:TE_TEST_AUTH_TOKEN"
    assert raw["coordination"]["redis_url"] == "env:TE_TEST_REDIS_URL"

    snapshot = store.snapshot()
    serialized = json.dumps(snapshot, ensure_ascii=False)
    assert "env-secret-token" not in serialized
    assert "redis-secret" not in serialized
    assert snapshot["engine"]["server"]["auth_token"] == "***"

    # delete/配置写回不得把解析后的 secret 覆盖回配置文件
    store.exclude_task("demo")
    saved = json.loads(engine_file.read_text(encoding="utf-8"))
    assert saved["server"]["auth_token"] == "env:TE_TEST_AUTH_TOKEN"
    assert saved["coordination"]["redis_url"] == "env:TE_TEST_REDIS_URL"


def test_engine_secret_ref_failures_are_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TE_TEST_MISSING", raising=False)
    store, _ = _store_with_engine(
        tmp_path, {"server": {"auth_token": "env:TE_TEST_MISSING"}}
    )
    with pytest.raises(ConfigError, match="not set"):
        store.load_engine()

    monkeypatch.setenv("TE_TEST_EMPTY", "   ")
    store, _ = _store_with_engine(
        tmp_path, {"server": {"auth_token": "env:TE_TEST_EMPTY"}}
    )
    with pytest.raises(ConfigError, match="empty"):
        store.load_engine()

    store, _ = _store_with_engine(
        tmp_path, {"server": {"auth_token": "vault:prod/token"}}
    )
    with pytest.raises(ConfigError, match="not configured"):
        store.load_engine()

    # 文件 secret：相对配置目录、权限校验、空文件拒绝
    config_dir = tmp_path / "filecfg"
    store = ConfigStore(config_dir)
    store.ensure_dirs()
    secrets_dir = config_dir / "secrets"
    secrets_dir.mkdir()
    secret_file = secrets_dir / "token"
    secret_file.write_text("file-secret-token\n", encoding="utf-8")
    secret_file.chmod(0o640)
    engine = store.load_engine_raw()
    engine["server"]["auth_token"] = "file:secrets/token"
    (config_dir / "engine.json").write_text(json.dumps(engine), encoding="utf-8")

    assert store.load_engine()["server"]["auth_token"] == "file-secret-token"

    secret_file.chmod(0o644)
    with pytest.raises(ConfigError, match="other-user"):
        store.load_engine()
    secret_file.chmod(0o620)
    with pytest.raises(ConfigError, match="group-writable"):
        store.load_engine()
    secret_file.chmod(0o640)
    secret_file.write_text("\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="empty"):
        store.load_engine()
    secret_file.unlink()
    with pytest.raises(ConfigError, match="not readable"):
        store.load_engine()


def test_token_ring_parsing_and_dual_token_http_auth() -> None:
    assert parse_token_ring("old-token\nnew-token\nold-token") == (
        "old-token",
        "new-token",
    )
    assert parse_token_ring("   ") == ()
    with pytest.raises(SecretError, match="maximum"):
        parse_token_ring("\n".join(f"tok-{index}" for index in range(9)))
    assert token_matches("old-token", ("old-token", "new-token"))
    assert not token_matches("bad-token", ("old-token", "new-token"))
    assert not token_matches("", ("old-token",))

    api = APIServer(
        services=[],
        host="127.0.0.1",
        port=_free_port(),
        auth_token="old-token\nnew-token",
    )
    api.start()
    try:
        assert api._httpd is not None
        port = api._actual_port
        url = f"http://127.0.0.1:{port}/api/v1/services"
        for token in ("old-token", "new-token"):
            status, _ = _request("GET", url, {"X-API-Token": token})
            assert status == 200
        status, _ = _request("GET", url, {"X-API-Token": "bad-token"})
        assert status == 401
    finally:
        api.stop()

    health = HealthServer(
        services=[],
        host="127.0.0.1",
        port=_free_port(),
        auth_token="old-token\nnew-token",
    )
    health.start()
    try:
        assert health._httpd is not None
        port = health._actual_port
        url = f"http://127.0.0.1:{port}/status"
        for token in ("old-token", "new-token"):
            status, _ = _request("GET", url, {"Authorization": f"Bearer {token}"})
            assert status == 200
        status, _ = _request("GET", url, {"X-Auth-Token": "new-token"})
        assert status == 200
        status, _ = _request("GET", url, {"X-Auth-Token": "bad-token"})
        assert status == 401
    finally:
        health.stop()


def test_rbac_secret_refs_dual_token_and_duplicate_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from task_engine.run import _build_security_gate, _EngineState

    monkeypatch.setenv("TE_RBAC_OLD", "rbac-old-token")
    monkeypatch.setenv("TE_RBAC_NEW", "rbac-new-token")
    config = tmp_path / "rbac.json"
    config.write_text(
        json.dumps(
            {
                "tokens": {
                    "env:TE_RBAC_OLD": {
                        "subject": "alice",
                        "roles": ["admin"],
                    },
                    "env:TE_RBAC_NEW": {
                        "subject": "alice",
                        "roles": ["admin"],
                    },
                    "tok-bob": {"subject": "bob", "roles": ["viewer"]},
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
        for token in ("rbac-old-token", "rbac-new-token"):
            decision = gate.evaluate(method="GET", path="/api/v1/services", token=token)
            assert decision.allowed is True
            assert decision.subject == "alice"
        assert gate.evaluate(
            method="GET", path="/api/v1/services", token="tok-bob"
        ).allowed
        assert not gate.evaluate(
            method="POST", path="/api/v1/run", token="tok-bob"
        ).allowed
    finally:
        gate.close()

    # 两个引用解析成同一 token → 重复凭据必须拒绝
    monkeypatch.setenv("TE_RBAC_NEW", "rbac-old-token")
    state_dup = _EngineState(
        rbac_config=str(config),
        audit_log=str(tmp_path / "audit2.db"),
        approvals_db=str(tmp_path / "approvals2.db"),
    )
    with pytest.raises(RuntimeError, match="duplicate token"):
        _build_security_gate(state_dup)

    # 缺失 secret 引用 → 启动期失败，且错误不泄露其他凭据值
    monkeypatch.delenv("TE_RBAC_NEW", raising=False)
    with pytest.raises(RuntimeError, match="resolution failed") as exc_info:
        _build_security_gate(state_dup)
    assert "rbac-old-token" not in str(exc_info.value)


def test_prepare_rejects_insecure_production_bindings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from task_engine.run import _EngineState, _prepare_config_and_modes

    monkeypatch.delenv("TE_TEST_CFG_TOKEN", raising=False)
    store = ConfigStore(tmp_path / "cfg")
    store.ensure_dirs()

    def make_state(**overrides: object) -> _EngineState:
        base: dict[str, object] = {
            "config_store": store,
            "job_db": str(tmp_path / "jobs.db"),
            "audit_log": str(tmp_path / "audit.db"),
            "approvals_db": str(tmp_path / "approvals.db"),
            "nng_ingest_journal": "off",
        }
        base.update(overrides)
        return _EngineState(**base)

    # 开发回环允许显式不配 RBAC（保持原有开发体验）
    assert _prepare_config_and_modes(make_state()) == 0

    # 非回环缺少 RBAC → fail-closed
    assert (
        _prepare_config_and_modes(
            make_state(http_host="0.0.0.0", auth_token="prod-token")
        )
        == 2
    )
    # 回环显式 --require-rbac 缺少 RBAC → fail-closed
    assert _prepare_config_and_modes(make_state(require_rbac=True)) == 2

    rbac = tmp_path / "rbac.json"
    rbac.write_text(
        json.dumps({"tokens": {"prod-token": {"subject": "ops", "roles": ["admin"]}}}),
        encoding="utf-8",
    )
    assert (
        _prepare_config_and_modes(make_state(require_rbac=True, rbac_config=str(rbac)))
        == 0
    )
    # 非回环有 RBAC 但无 token → fail-closed
    assert (
        _prepare_config_and_modes(
            make_state(
                http_host="0.0.0.0",
                rbac_config=str(rbac),
                auth_token="",
            )
        )
        == 2
    )
    assert (
        _prepare_config_and_modes(
            make_state(
                http_host="0.0.0.0",
                rbac_config=str(rbac),
                auth_token="prod-token",
            )
        )
        == 0
    )
    # secret 引用解析失败也在配置阶段拒绝
    broken_rbac = tmp_path / "rbac-missing-env.json"
    broken_rbac.write_text(
        json.dumps(
            {
                "tokens": {
                    "env:TE_TEST_CFG_TOKEN": {
                        "subject": "ops",
                        "roles": ["admin"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    assert (
        _prepare_config_and_modes(
            make_state(
                http_host="0.0.0.0",
                auth_token="prod-token",
                rbac_config=str(broken_rbac),
            )
        )
        == 2
    )
