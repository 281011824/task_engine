"""H-P1-01 部署清单与滚动回滚回归：静态校验、镜像摘要、超时自动回滚。"""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import os
import stat
import sys
from pathlib import Path
from typing import Any

import pytest

_ENGINE_ROOT = Path(__file__).resolve().parent.parent
_DEPLOY_SCRIPT = _ENGINE_ROOT / "scripts" / "deploy" / "rollout_rollback.py"
_DRILL_SCRIPT = _ENGINE_ROOT / "scripts" / "drill" / "rollout_rollback_dry_run.py"
_TEMPLATE = (
    _ENGINE_ROOT
    / "scripts"
    / "deploy"
    / "k8s"
    / "task-engine.statefulset.template.json"
)


def _load(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


deploy = _load("deploy_rollout_rollback_under_test", _DEPLOY_SCRIPT)
drill = _load("drill_rollout_dry_run_under_test", _DRILL_SCRIPT)


def _digest(seed: str = "task-engine-image-v1") -> str:
    return "sha256:" + hashlib.sha256(seed.encode("utf-8")).hexdigest()


def _manifest(
    *,
    digest: str | None = None,
    replicas: int = 3,
    storage_class: str = "zone-aware-standard",
) -> dict[str, Any]:
    manifest = deploy.render_manifest(
        _TEMPLATE,
        namespace="task-engine",
        replicas=replicas,
        image_repository="registry.example.com/task-engine",
        image_digest=digest or _digest(),
        storage_class=storage_class,
        secret_name="task-engine-secrets",
        config_map_name="task-engine-config",
        zone="zone-a",
        data_size="20Gi",
    )
    assert isinstance(manifest, dict)
    return manifest


def _write_manifest(tmp_path: Path, manifest: dict[str, Any]) -> Path:
    path = tmp_path / "k8s-manifest.json"
    path.write_text(
        json.dumps(manifest, ensure_ascii=False, sort_keys=True), encoding="utf-8"
    )
    return path


def _workload(manifest: dict[str, Any]) -> dict[str, Any]:
    return next(
        item
        for item in manifest["items"]
        if item["kind"] in ("StatefulSet", "Deployment")
    )


def _make_fake_kubectl(tmp_path: Path) -> Path:
    script = tmp_path / "fake-kubectl"
    script.write_text(
        """#!/usr/bin/env python3
import json
import os
import sys
import time
from pathlib import Path

args = sys.argv[1:]
log = Path(os.environ["FAKE_KUBECTL_LOG"])
lines = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
with log.open("a", encoding="utf-8") as handle:
    handle.write(json.dumps(args, ensure_ascii=False) + "\\n")
behavior = os.environ.get("FAKE_KUBECTL_BEHAVIOR", "success")
status_seen = sum(1 for line in lines if "rollout" in line and "status" in line)

if args and args[0] == "apply":
    print("configured")
    sys.exit(0)
if "rollout" in args and "status" in args:
    if behavior == "rollout_fail" and status_seen == 0:
        print("error: rollout failed", file=sys.stderr)
        sys.exit(1)
    if behavior == "rollback_fail":
        print("error: rollback failed", file=sys.stderr)
        sys.exit(1)
    if behavior == "timeout_first_status" and status_seen == 0:
        time.sleep(2)
        print("timed out", file=sys.stderr)
        sys.exit(124)
    print("rollout status ok")
    sys.exit(0)
if "undo" in args:
    print("rolled back")
    sys.exit(0)
if "get" in args:
    if behavior == "digest_mismatch":
        print(os.environ.get("FAKE_KUBECTL_WRONG_IMAGE", "wrong-image"))
    else:
        print(os.environ["FAKE_KUBECTL_IMAGE"])
    sys.exit(0)
print("unexpected args: " + " ".join(args), file=sys.stderr)
sys.exit(2)
""",
        encoding="utf-8",
    )
    os.chmod(script, stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
    return script


def _run_fake(
    tmp_path: Path,
    manifest_path: Path,
    *,
    behavior: str,
    image: str,
    extra_args: list[str] | None = None,
) -> tuple[int, Any, list[list[str]]]:
    fake = _make_fake_kubectl(tmp_path)
    log = tmp_path / "kubectl.log"
    evidence = tmp_path / "rollout-evidence.json"
    env = {
        "FAKE_KUBECTL_LOG": str(log),
        "FAKE_KUBECTL_BEHAVIOR": behavior,
        "FAKE_KUBECTL_IMAGE": image,
        "FAKE_KUBECTL_WRONG_IMAGE": "registry.example.com/task-engine@sha256:"
        + "f" * 64,
    }
    saved = {key: os.environ.get(key) for key in env}
    try:
        os.environ.update(env)
        argv = [
            "rollout",
            "--manifest",
            str(manifest_path),
            "--kubectl",
            str(fake),
            "--evidence",
            str(evidence),
        ]
        if extra_args:
            argv.extend(extra_args)
        code = deploy.main(argv)
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    payload = (
        json.loads(evidence.read_text(encoding="utf-8")) if evidence.exists() else None
    )
    calls = (
        [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        if log.exists()
        else []
    )
    return int(code), payload, calls


def test_render_pins_digest_and_validates_required_manifest_fields(
    tmp_path: Path,
) -> None:
    digest = _digest()
    manifest = _manifest(digest=digest)
    assert deploy.validate_manifest(manifest) == []
    workload = _workload(manifest)
    assert workload["kind"] == "StatefulSet"
    assert workload["spec"]["replicas"] == 3
    assert workload["spec"]["updateStrategy"]["rollingUpdate"]["maxUnavailable"] == 1
    annotations = workload["metadata"]["annotations"]
    assert annotations["task-engine/image-digest"] == digest
    assert annotations["task-engine/rollout-timeout-seconds"] == "300"
    assert annotations["task-engine/rollback-timeout-seconds"] == "180"
    pod_spec = workload["spec"]["template"]["spec"]
    spreads = pod_spec["topologySpreadConstraints"]
    assert {item["topologyKey"] for item in spreads} == {
        "topology.kubernetes.io/zone",
        "kubernetes.io/hostname",
    }
    assert all(item["whenUnsatisfiable"] == "DoNotSchedule" for item in spreads)
    assert pod_spec["affinity"]["podAntiAffinity"][
        "requiredDuringSchedulingIgnoredDuringExecution"
    ]
    container = pod_spec["containers"][0]
    assert container["image"] == f"registry.example.com/task-engine@{digest}"
    assert container["readinessProbe"]["httpGet"]["path"] == "/ready"
    assert "hostPath" not in json.dumps(manifest)
    assert "super-secret" not in json.dumps(manifest)

    output = tmp_path / "rendered.json"
    assert (
        deploy.main(
            [
                "render",
                "--template",
                str(_TEMPLATE),
                "--output",
                str(output),
                "--image-repository",
                "registry.example.com/task-engine",
                "--image-digest",
                digest,
                "--storage-class",
                "zone-aware-standard",
            ]
        )
        == 0
    )
    assert deploy.main(["validate", "--manifest", str(output)]) == 0
    rendered = json.loads(output.read_text(encoding="utf-8"))
    assert _workload(rendered)["spec"]["replicas"] == 3


@pytest.mark.parametrize(
    "overrides, expected",
    [
        ({"image_digest": "latest"}, "image_digest"),
        ({"image_digest": "sha256:abcd"}, "image_digest"),
        ({"image_digest": "sha256:" + "0" * 64}, "全零"),
        ({"image_repository": "registry.example.com/task-engine:latest"}, "不得带 tag"),
        ({"replicas": 1}, "replicas"),
        ({"storage_class": ""}, "storage_class"),
        ({"zone": "BAD_ZONE"}, "zone"),
        ({"data_size": "20GB"}, "data_size"),
    ],
)
def test_render_rejects_tag_low_replicas_bad_storage_and_bad_inputs(
    tmp_path: Path, overrides: dict[str, Any], expected: str
) -> None:
    kwargs: dict[str, Any] = {
        "namespace": "task-engine",
        "replicas": 3,
        "image_repository": "registry.example.com/task-engine",
        "image_digest": _digest(),
        "storage_class": "zone-aware-standard",
        "secret_name": "task-engine-secrets",
        "config_map_name": "task-engine-config",
        "zone": "zone-a",
        "data_size": "20Gi",
    }
    kwargs.update(overrides)
    with pytest.raises(deploy.ManifestError, match=expected):
        deploy.render_manifest(_TEMPLATE, **kwargs)


def test_validate_rejects_missing_zone_spread_anti_affinity_max_unavailable_readiness_digest_pdb() -> (
    None
):
    base = _manifest()

    def mutated(mutator: Any) -> list[str]:
        candidate = copy.deepcopy(base)
        mutator(candidate)
        return deploy.validate_manifest(candidate)

    def drop_zone_spread(m: dict[str, Any]) -> None:
        workload = _workload(m)
        spreads = workload["spec"]["template"]["spec"]["topologySpreadConstraints"]
        workload["spec"]["template"]["spec"]["topologySpreadConstraints"] = [
            item
            for item in spreads
            if item["topologyKey"] != "topology.kubernetes.io/zone"
        ]

    assert any(
        "topology.kubernetes.io/zone" in problem
        for problem in mutated(drop_zone_spread)
    )

    def drop_anti_affinity(m: dict[str, Any]) -> None:
        pod_spec = _workload(m)["spec"]["template"]["spec"]
        pod_spec["affinity"]["podAntiAffinity"] = {}

    assert any("podAntiAffinity" in problem for problem in mutated(drop_anti_affinity))

    def bad_max_unavailable(m: dict[str, Any]) -> None:
        workload = _workload(m)
        workload["spec"]["updateStrategy"]["rollingUpdate"]["maxUnavailable"] = 3

    assert any("maxUnavailable" in problem for problem in mutated(bad_max_unavailable))

    def bad_readiness_path(m: dict[str, Any]) -> None:
        container = _workload(m)["spec"]["template"]["spec"]["containers"][0]
        container["readinessProbe"]["httpGet"]["path"] = "/health"

    assert any("readinessProbe" in problem for problem in mutated(bad_readiness_path))

    def mutable_tag(m: dict[str, Any]) -> None:
        container = _workload(m)["spec"]["template"]["spec"]["containers"][0]
        container["image"] = "registry.example.com/task-engine:latest"

    assert any("镜像必须固定" in problem for problem in mutated(mutable_tag))

    def digest_annotation_mismatch(m: dict[str, Any]) -> None:
        workload = _workload(m)
        workload["metadata"]["annotations"]["task-engine/image-digest"] = (
            "sha256:" + "e" * 64
        )

    assert any(
        "task-engine/image-digest" in problem
        for problem in mutated(digest_annotation_mismatch)
    )

    def remove_pdb(m: dict[str, Any]) -> None:
        m["items"] = [
            item for item in m["items"] if item["kind"] != "PodDisruptionBudget"
        ]

    assert any("PodDisruptionBudget" in problem for problem in mutated(remove_pdb))

    def rwx_volume(m: dict[str, Any]) -> None:
        workload = _workload(m)
        workload["spec"]["volumeClaimTemplates"][0]["spec"]["accessModes"] = [
            "ReadWriteMany"
        ]

    assert any("ReadWriteMany" in problem for problem in mutated(rwx_volume))

    def embed_secret(m: dict[str, Any]) -> None:
        m["items"].append(
            {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "bad"}}
        )

    assert any("Secret" in problem for problem in mutated(embed_secret))

    def plaintext_auth(m: dict[str, Any]) -> None:
        for item in m["items"]:
            if item["kind"] == "ConfigMap":
                config = json.loads(item["data"]["engine.json"])
                config["server"]["auth_token"] = "plain-token"
                item["data"]["engine.json"] = json.dumps(config)

    assert any("auth_token" in problem for problem in mutated(plaintext_auth))

    def plaintext_env(m: dict[str, Any]) -> None:
        container = _workload(m)["spec"]["template"]["spec"]["containers"][0]
        for env in container["env"]:
            if env["name"] == "TASK_ENGINE_AUTH_TOKEN":
                env.pop("valueFrom", None)
                env["value"] = "plain-token"

    problems = mutated(plaintext_env)
    assert any("禁止明文 value" in problem for problem in problems)
    assert any("secretKeyRef" in problem for problem in problems)

    def one_replica(m: dict[str, Any]) -> None:
        _workload(m)["spec"]["replicas"] = 1

    assert any("replicas" in problem for problem in mutated(one_replica))


def test_validate_rejects_placeholders_and_deployment_requires_progress_deadline() -> (
    None
):
    raw_template = json.loads(_TEMPLATE.read_text(encoding="utf-8"))
    problems = deploy.validate_manifest(raw_template)
    assert any("未替换占位符" in problem for problem in problems)

    deployment = _manifest()
    workload = _workload(deployment)
    workload["kind"] = "Deployment"
    workload["spec"].pop("serviceName", None)
    workload["spec"].pop("updateStrategy", None)
    workload["spec"].pop("volumeClaimTemplates", None)
    workload["spec"]["strategy"] = {
        "type": "RollingUpdate",
        "rollingUpdate": {"maxUnavailable": 0, "maxSurge": 1},
    }
    problems = deploy.validate_manifest(deployment)
    assert any("progressDeadlineSeconds" in item for item in problems)
    workload["spec"]["progressDeadlineSeconds"] = 300
    assert deploy.validate_manifest(deployment) == []


def test_rollout_dry_run_emits_planned_steps_without_cluster(tmp_path: Path) -> None:
    manifest_path = _write_manifest(tmp_path, _manifest())
    evidence = tmp_path / "dry-run.json"
    code = deploy.main(
        [
            "rollout",
            "--manifest",
            str(manifest_path),
            "--dry-run",
            "--kubectl",
            "kubectl-must-not-exist",
            "--evidence",
            str(evidence),
        ]
    )
    assert code == 0
    payload = json.loads(evidence.read_text(encoding="utf-8"))
    assert payload["mode"] == "dry-run"
    assert payload["cluster_touched"] is False
    assert payload["outcome"] == "dry_run_only"
    assert payload["validation"] == {"passed": True, "problems": []}
    assert payload["timeouts_seconds"] == {"rollout": 300, "rollback": 180}
    assert len(payload["steps"]) == 5
    assert all(step["executed"] is False for step in payload["steps"])
    status_step = next(
        step for step in payload["steps"] if step["step"] == "rollout_status"
    )
    assert "--timeout=300s" in status_step["argv"]
    rollback_status = next(
        step for step in payload["steps"] if step["step"] == "rollback_status"
    )
    assert "--timeout=180s" in rollback_status["argv"]
    assert "不构成多 AZ 演练" in payload["boundary_note"]


def test_rollout_real_success_path_and_commands(tmp_path: Path) -> None:
    digest = _digest()
    manifest = _manifest(digest=digest)
    manifest_path = _write_manifest(tmp_path, manifest)
    image = f"registry.example.com/task-engine@{digest}"
    code, payload, calls = _run_fake(
        tmp_path, manifest_path, behavior="success", image=image
    )
    assert code == 0
    assert payload["outcome"] == "succeeded"
    assert payload["cluster_touched"] is True
    assert payload["exit_code"] == 0
    assert payload["rollback_ok"] is None
    assert payload["expected_digest"] == digest
    assert all(step["executed"] is True for step in payload["steps"])
    assert calls[0][0] == "apply"
    assert any("--timeout=300s" in args for args in calls)
    assert any(
        "jsonpath" in " ".join(args) and "containers" in " ".join(args)
        for args in calls
    )
    assert not any("undo" in args for args in calls)


def test_rollout_failure_auto_rolls_back_with_bounded_timeout(
    tmp_path: Path,
) -> None:
    digest = _digest()
    manifest_path = _write_manifest(tmp_path, _manifest(digest=digest))
    image = f"registry.example.com/task-engine@{digest}"
    code, payload, calls = _run_fake(
        tmp_path, manifest_path, behavior="rollout_fail", image=image
    )
    assert code == deploy.EXIT_ROLLED_BACK == 2
    assert payload["outcome"] == "rolled_back"
    assert payload["rollback_ok"] is True
    assert payload["failure_reason"] == "rollout_status_failed"
    assert payload["exit_code"] == 2
    undo_call = next(args for args in calls if "undo" in args)
    assert "statefulset/task-engine" in undo_call
    rollback_status_calls = [
        args for args in calls if "rollout" in args and "status" in args
    ]
    assert any("--timeout=180s" in args for args in rollback_status_calls)
    steps = {step["step"] for step in payload["steps"]}
    assert {"rollback_undo", "rollback_status"} <= steps


def test_rollout_digest_mismatch_triggers_rollback(tmp_path: Path) -> None:
    digest = _digest()
    manifest_path = _write_manifest(tmp_path, _manifest(digest=digest))
    image = f"registry.example.com/task-engine@{digest}"
    code, payload, calls = _run_fake(
        tmp_path, manifest_path, behavior="digest_mismatch", image=image
    )
    assert code == deploy.EXIT_ROLLED_BACK
    assert payload["outcome"] == "rolled_back"
    assert payload["failure_reason"] == "image_digest_mismatch"
    assert payload["rollback_ok"] is True
    assert any("undo" in args for args in calls)


def test_rollout_rollback_failure_returns_fail_loud_exit_code(
    tmp_path: Path,
) -> None:
    digest = _digest()
    manifest_path = _write_manifest(tmp_path, _manifest(digest=digest))
    image = f"registry.example.com/task-engine@{digest}"
    code, payload, calls = _run_fake(
        tmp_path, manifest_path, behavior="rollback_fail", image=image
    )
    assert code == deploy.EXIT_ROLLBACK_FAILED == 3
    assert payload["outcome"] == "rollback_failed"
    assert payload["rollback_ok"] is False
    assert payload["exit_code"] == 3
    assert any("undo" in args for args in calls)


def test_rollout_timeout_is_bounded_and_triggers_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(deploy, "SUBPROCESS_TIMEOUT_GRACE_SECONDS", 0)
    digest = _digest()
    manifest_path = _write_manifest(tmp_path, _manifest(digest=digest))
    image = f"registry.example.com/task-engine@{digest}"
    code, payload, _ = _run_fake(
        tmp_path,
        manifest_path,
        behavior="timeout_first_status",
        image=image,
        extra_args=["--rollout-timeout", "1", "--rollback-timeout", "1"],
    )
    assert code == deploy.EXIT_ROLLED_BACK
    assert payload["failure_reason"] == "rollout_timeout"
    assert payload["timeouts_seconds"] == {"rollout": 1, "rollback": 1}
    first_status = next(
        step for step in payload["steps"] if step["step"] == "rollout_status"
    )
    assert first_status["timed_out"] is True
    assert first_status["returncode"] == 124
    assert payload["rollback_ok"] is True


def test_expected_digest_mismatch_rejected_before_any_kubectl_call(
    tmp_path: Path,
) -> None:
    manifest_path = _write_manifest(tmp_path, _manifest())
    fake = _make_fake_kubectl(tmp_path)
    log = tmp_path / "kubectl.log"
    evidence = tmp_path / "unused.json"
    saved = os.environ.get("FAKE_KUBECTL_LOG")
    os.environ["FAKE_KUBECTL_LOG"] = str(log)
    try:
        code = deploy.main(
            [
                "rollout",
                "--manifest",
                str(manifest_path),
                "--expected-digest",
                _digest("different-image"),
                "--kubectl",
                str(fake),
                "--evidence",
                str(evidence),
            ]
        )
    finally:
        if saved is None:
            os.environ.pop("FAKE_KUBECTL_LOG", None)
        else:
            os.environ["FAKE_KUBECTL_LOG"] = saved
    assert code == 1
    assert not log.exists()
    assert not evidence.exists()


def test_standalone_rollback_dry_run_and_failure_fail_loud(
    tmp_path: Path,
) -> None:
    evidence = tmp_path / "rollback-dry.json"
    assert (
        deploy.main(
            [
                "rollback",
                "--namespace",
                "task-engine",
                "--kind",
                "statefulset",
                "--name",
                "task-engine",
                "--timeout",
                "180",
                "--dry-run",
                "--evidence",
                str(evidence),
            ]
        )
        == 0
    )
    payload = json.loads(evidence.read_text(encoding="utf-8"))
    assert payload["outcome"] == "dry_run_only"
    assert payload["cluster_touched"] is False
    assert len(payload["steps"]) == 2
    assert all(step["executed"] is False for step in payload["steps"])
    assert "--timeout=180s" in payload["steps"][1]["argv"]

    fake = _make_fake_kubectl(tmp_path)
    log = tmp_path / "standalone.log"
    failure_evidence = tmp_path / "rollback-fail.json"
    saved = {
        key: os.environ.get(key)
        for key in ("FAKE_KUBECTL_LOG", "FAKE_KUBECTL_BEHAVIOR")
    }
    try:
        os.environ["FAKE_KUBECTL_LOG"] = str(log)
        os.environ["FAKE_KUBECTL_BEHAVIOR"] = "rollback_fail"
        code = deploy.main(
            [
                "rollback",
                "--namespace",
                "task-engine",
                "--kind",
                "statefulset",
                "--name",
                "task-engine",
                "--timeout",
                "1",
                "--kubectl",
                str(fake),
                "--evidence",
                str(failure_evidence),
            ]
        )
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    assert code == deploy.EXIT_ROLLBACK_FAILED
    failed = json.loads(failure_evidence.read_text(encoding="utf-8"))
    assert failed["outcome"] == "rollback_failed"
    assert failed["rollback_ok"] is False


def test_kubectl_missing_fails_loud_for_real_execution(tmp_path: Path) -> None:
    manifest_path = _write_manifest(tmp_path, _manifest())
    evidence = tmp_path / "missing-kubectl.json"
    code = deploy.main(
        [
            "rollout",
            "--manifest",
            str(manifest_path),
            "--kubectl",
            str(tmp_path / "no-such-kubectl"),
            "--evidence",
            str(evidence),
        ]
    )
    assert code == 1
    assert not evidence.exists()


def test_drill_script_produces_honest_dry_run_evidence(tmp_path: Path) -> None:
    rendered = tmp_path / "rendered.json"
    evidence = tmp_path / "dry-run-evidence.json"
    code = drill.main(
        [
            "--template",
            str(_TEMPLATE),
            "--rendered",
            str(rendered),
            "--evidence",
            str(evidence),
            "--replicas",
            "3",
        ]
    )
    assert code == 0
    payload = json.loads(evidence.read_text(encoding="utf-8"))
    assert payload["mode"] == "dry-run"
    assert payload["cluster_touched"] is False
    assert payload["outcome"] == "dry_run_only"
    assert payload["validation"]["passed"] is True
    assert payload["drill"]["batch"] == "BATCH-34"
    assert payload["drill"]["task"] == "H-P1-01"
    assert payload["drill"]["cluster_available"] is False
    assert payload["drill"]["real_cluster_validation"] == "not_performed"
    assert (
        payload["drill"]["digest_source"]
        == "synthetic_sha256_of_template_for_static_dry_run_only"
    )
    assert "不得据此声称完成真实多 AZ" in payload["drill"]["note"]
    assert rendered.is_file()
    assert deploy.main(["validate", "--manifest", str(rendered)]) == 0
    rendered_manifest = json.loads(rendered.read_text(encoding="utf-8"))
    digest = payload["expected_digest"]
    assert (
        _workload(rendered_manifest)["metadata"]["annotations"][
            "task-engine/image-digest"
        ]
        == digest
    )
    assert (
        payload["drill"]["template_sha256"]
        == hashlib.sha256(_TEMPLATE.read_bytes()).hexdigest()
    )
    assert sys.version_info >= (3, 10)
