#!/usr/bin/env python3
"""K8s 多 AZ 清单渲染/静态校验与有超时滚动回滚脚本（H-P1-01 / BATCH-34）。

目的：
- 提供可静态校验的 K8s 清单：zone/hostname 反亲和、readiness 门禁、
  maxUnavailable 有界、镜像 digest 固定、PodDisruptionBudget、本地单写者 PVC；
- 提供带明确超时上限的滚动与自动回滚执行器：滚动失败/超时/镜像摘要不符时
  自动 ``rollout undo`` 并在回滚超时内验证；回滚也失败时显式非零退出；
- 无真实集群时只允许 ``--dry-run`` 静态校验与命令干跑，不伪造集群/多 AZ 演练证据。

退出码：
- 0：校验/干跑通过，或真实滚动成功；
- 1：参数/清单校验/apply/kubectl/证据写入失败；
- 2：真实滚动失败但自动回滚成功；
- 3：回滚也失败或超时（需人工介入）。

用法：
    python scripts/deploy/rollout_rollback.py render \
        --image-repository registry.example.com/task-engine \
        --image-digest sha256:<64位小写hex> \
        --storage-class zone-aware-standard \
        --output task_io_logs/release/k8s-manifest.json
    python scripts/deploy/rollout_rollback.py validate \
        --manifest task_io_logs/release/k8s-manifest.json
    python scripts/deploy/rollout_rollback.py rollout \
        --manifest task_io_logs/release/k8s-manifest.json --dry-run \
        --evidence task_io_logs/release/rollout_rollback_dry_run.json
    python scripts/deploy/rollout_rollback.py rollback \
        --namespace task-engine --kind statefulset --name task-engine \
        --timeout 180 --dry-run
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ENGINE_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_TEMPLATE = (
    ENGINE_ROOT / "scripts" / "deploy" / "k8s" / "task-engine.statefulset.template.json"
)

EXIT_OK = 0
EXIT_VALIDATION = 1
EXIT_ROLLED_BACK = 2
EXIT_ROLLBACK_FAILED = 3

APPLY_TIMEOUT_SECONDS = 60
GET_TIMEOUT_SECONDS = 30
SUBPROCESS_TIMEOUT_GRACE_SECONDS = 10

DNS_LABEL_RE = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")
STORAGE_CLASS_RE = re.compile(r"^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$")
ZONE_RE = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
IMAGE_RE = re.compile(r"^[^\s@]+@sha256:[0-9a-f]{64}$")
REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]*$")
STORAGE_RE = re.compile(r"^[0-9]+(Mi|Gi|Ti)$")
PLACEHOLDER_RE = re.compile(r"__[A-Z0-9_]+__")

SECRET_ENV_TOKENS = ("TOKEN", "SECRET", "PASSWORD", "KEY", "REDIS_URL")


class ManifestError(RuntimeError):
    """清单渲染或静态校验失败；调用方必须非零退出。"""


class RolloutError(RuntimeError):
    """滚动/回滚执行环境或 kubectl 调用失败；调用方必须非零退出。"""


@dataclass
class KubectlResult:
    argv: list[str]
    returncode: int
    timed_out: bool
    stdout: str
    stderr: str


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list_items(manifest: Any) -> list[dict[str, Any]]:
    if not isinstance(manifest, dict):
        return []
    if manifest.get("kind") == "List":
        raw_items = manifest.get("items")
        if isinstance(raw_items, list):
            return [item for item in raw_items if isinstance(item, dict)]
        return []
    return [manifest]


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _short(text: str, limit: int = 2000) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[:limit] + f"...(truncated {len(text) - limit} chars)"


def _int_value(
    value: Any,
    label: str,
    problems: list[str],
    *,
    minimum: int,
) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        problems.append(f"{label} 必须是整数，实际为 {value!r}")
        return None
    if value < minimum:
        problems.append(f"{label} 必须 >= {minimum}，实际为 {value}")
        return None
    return value


def _annotation_int(
    annotations: dict[str, Any], key: str, problems: list[str]
) -> int | None:
    raw = annotations.get(key)
    if raw is None:
        problems.append(f"Workload 缺少必需注解 {key}")
        return None
    if isinstance(raw, bool):
        problems.append(f"注解 {key} 必须是正整数秒数字符串，实际为 {raw!r}")
        return None
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, str) and raw.isdigit():
        value = int(raw)
    else:
        problems.append(f"注解 {key} 必须是正整数秒数字符串，实际为 {raw!r}")
        return None
    if value <= 0:
        problems.append(f"注解 {key} 必须 > 0，实际为 {value}")
        return None
    return value


def _valid_percent(value: str) -> bool:
    return value.endswith("%") and value[:-1].isdigit()


def _concurrency_value(
    value: Any,
    label: str,
    problems: list[str],
    *,
    replicas: int | None,
    allow_zero: bool,
) -> None:
    if isinstance(value, bool):
        problems.append(f"{label} 不能是布尔值")
        return
    if isinstance(value, int):
        lower = 0 if allow_zero else 1
        if value < lower:
            problems.append(f"{label} 必须 >= {lower}，实际为 {value}")
        if replicas is not None and value >= replicas:
            problems.append(f"{label} 必须小于副本数 {replicas}，实际为 {value}")
        return
    if isinstance(value, str) and _valid_percent(value):
        pct = int(value[:-1])
        lower = 0 if allow_zero else 1
        if lower <= pct < 100:
            return
        problems.append(f"{label} 百分比必须为 {lower}-99%，实际为 {value}")
        return
    problems.append(f"{label} 必须是整数或百分比字符串，实际为 {value!r}")


def _labels_cover(
    selector: Any, pod_labels: dict[str, Any], label: str, problems: list[str]
) -> None:
    match_labels = _as_dict(selector).get("matchLabels")
    if not isinstance(match_labels, dict) or not match_labels:
        problems.append(f"{label} 缺少非空 matchLabels")
        return
    for key, value in match_labels.items():
        if pod_labels.get(key) != value:
            problems.append(
                f"{label} 的 matchLabels[{key!r}]={value!r} 与 Pod 标签 {pod_labels.get(key)!r} 不一致"
            )


def _mount_at(container: dict[str, Any], volume_name: str, mount_path: str) -> bool:
    mounts = container.get("volumeMounts")
    if not isinstance(mounts, list):
        return False
    for raw in mounts:
        if not isinstance(raw, dict):
            continue
        if raw.get("name") == volume_name and raw.get("mountPath") == mount_path:
            return True
    return False


def _probe_ok(
    container: dict[str, Any],
    key: str,
    expected_paths: set[str],
    port_names: dict[str, int],
    problems: list[str],
    *,
    required: bool,
) -> None:
    probe = container.get(key)
    if probe is None and not required:
        return
    if not isinstance(probe, dict):
        problems.append(f"缺少 {key} 探针或类型错误")
        return
    http_get = probe.get("httpGet")
    if not isinstance(http_get, dict):
        problems.append(f"{key} 必须是 httpGet 探针")
        return
    path = http_get.get("path")
    if path not in expected_paths:
        problems.append(
            f"{key}.httpGet.path 必须为 {'/'.join(sorted(expected_paths))} 之一，实际为 {path!r}"
        )
    port = http_get.get("port")
    port_ok = port == 8765 or (isinstance(port, str) and port_names.get(port) == 8765)
    if not port_ok:
        problems.append(f"{key}.httpGet.port 必须指向 8765 端口，实际为 {port!r}")
    for field_name in ("periodSeconds", "timeoutSeconds", "failureThreshold"):
        _int_value(probe.get(field_name), f"{key}.{field_name}", problems, minimum=1)
    _int_value(
        probe.get("initialDelaySeconds", 0),
        f"{key}.initialDelaySeconds",
        problems,
        minimum=0,
    )


def _is_secret_ref(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    value_from = entry.get("valueFrom")
    if not isinstance(value_from, dict):
        return False
    secret_key_ref = value_from.get("secretKeyRef")
    return (
        isinstance(secret_key_ref, dict)
        and bool(secret_key_ref.get("name"))
        and bool(secret_key_ref.get("key"))
    )


def validate_manifest(manifest: Any) -> list[str]:
    """静态校验 K8s 清单；返回问题列表，空列表表示通过。"""
    problems: list[str] = []
    if not isinstance(manifest, dict):
        return ["清单顶层必须是 JSON object"]
    try:
        serialized = json.dumps(manifest, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError) as exc:
        return [f"清单不可序列化: {exc}"]
    placeholder = PLACEHOLDER_RE.search(serialized)
    if placeholder:
        problems.append(f"存在未替换占位符: {placeholder.group(0)}")
    items = _list_items(manifest)
    if not items:
        return problems + ["清单不包含任何 K8s 资源"]
    if any(item.get("kind") == "Secret" for item in items):
        problems.append(
            "清单不得内嵌 Secret 对象；敏感值必须由外部 Secret/密钥管理系统注入"
        )

    workloads = [
        item for item in items if item.get("kind") in ("StatefulSet", "Deployment")
    ]
    if len(workloads) != 1:
        problems.append(
            f"清单必须且只能包含一个 StatefulSet/Deployment，实际 {len(workloads)} 个"
        )
        return problems
    workload = workloads[0]
    kind = str(workload.get("kind"))
    annotations, spec, replicas = _validate_workload_metadata(workload, kind, problems)
    selector_labels = _validate_selector_and_pod_labels(spec, problems)

    template = _as_dict(spec.get("template"))
    pod_labels = _as_dict(_as_dict(template.get("metadata")).get("labels"))
    pod_spec = _as_dict(template.get("spec"))
    _validate_pod_spreading(pod_spec, pod_labels, problems)
    volume_list, config_map_refs = _validate_pod_security_and_volumes(
        pod_spec, problems
    )
    container = _select_container(pod_spec, problems)
    if container is None:
        return problems
    env_map, container_digest = _validate_container(container, annotations, problems)
    _validate_statefulset_claims(kind, spec, container, problems)
    if container_digest is None and "task-engine/image-digest" not in annotations:
        problems.append("缺少 task-engine/image-digest 注解")
    _validate_services(items, kind, selector_labels, spec, problems)
    _validate_pdb(items, pod_labels, replicas, problems)
    _validate_config_maps(
        items,
        volume_list,
        config_map_refs,
        container,
        env_map,
        problems,
    )
    return problems


def _validate_workload_metadata(
    workload: dict[str, Any], kind: str, problems: list[str]
) -> tuple[dict[str, Any], dict[str, Any], int | None]:
    if workload.get("apiVersion") != "apps/v1":
        problems.append(f"{kind} apiVersion 必须为 apps/v1")
    meta = _as_dict(workload.get("metadata"))
    name = meta.get("name")
    namespace = meta.get("namespace")
    if not isinstance(name, str) or not DNS_LABEL_RE.match(name):
        problems.append(f"Workload metadata.name 非法: {name!r}")
    if not isinstance(namespace, str) or not DNS_LABEL_RE.match(namespace):
        problems.append(f"Workload metadata.namespace 非法: {namespace!r}")
    annotations = _as_dict(meta.get("annotations"))
    _annotation_int(annotations, "task-engine/rollout-timeout-seconds", problems)
    _annotation_int(annotations, "task-engine/rollback-timeout-seconds", problems)

    spec = _as_dict(workload.get("spec"))
    replicas = _int_value(spec.get("replicas"), "spec.replicas", problems, minimum=2)
    if kind == "StatefulSet":
        _validate_statefulset_update_policy(spec, replicas, problems)
    else:
        _validate_deployment_update_policy(spec, replicas, problems)
    return annotations, spec, replicas


def _validate_statefulset_update_policy(
    spec: dict[str, Any], replicas: int | None, problems: list[str]
) -> None:
    _int_value(spec.get("minReadySeconds"), "spec.minReadySeconds", problems, minimum=1)
    _int_value(
        spec.get("revisionHistoryLimit"),
        "spec.revisionHistoryLimit",
        problems,
        minimum=2,
    )
    service_name = spec.get("serviceName")
    if not isinstance(service_name, str) or not service_name:
        problems.append("StatefulSet 必须设置非空 spec.serviceName")
    update = _as_dict(spec.get("updateStrategy"))
    if update.get("type") != "RollingUpdate":
        problems.append("StatefulSet updateStrategy.type 必须为 RollingUpdate")
    rolling = _as_dict(update.get("rollingUpdate"))
    if "maxUnavailable" not in rolling:
        problems.append("StatefulSet 缺少 updateStrategy.rollingUpdate.maxUnavailable")
    else:
        _concurrency_value(
            rolling.get("maxUnavailable"),
            "statefulset maxUnavailable",
            problems,
            replicas=replicas,
            allow_zero=False,
        )
    if "partition" not in rolling:
        problems.append("StatefulSet 缺少 updateStrategy.rollingUpdate.partition")


def _validate_deployment_update_policy(
    spec: dict[str, Any], replicas: int | None, problems: list[str]
) -> None:
    progress = spec.get("progressDeadlineSeconds")
    if isinstance(progress, bool) or not isinstance(progress, int) or progress <= 0:
        problems.append("Deployment 必须设置正整数 progressDeadlineSeconds")
    strategy = _as_dict(spec.get("strategy"))
    if strategy.get("type") != "RollingUpdate":
        problems.append("Deployment strategy.type 必须为 RollingUpdate")
    rolling = _as_dict(strategy.get("rollingUpdate"))
    if "maxUnavailable" not in rolling:
        problems.append("Deployment 缺少 strategy.rollingUpdate.maxUnavailable")
    else:
        _concurrency_value(
            rolling.get("maxUnavailable"),
            "deployment maxUnavailable",
            problems,
            replicas=replicas,
            allow_zero=True,
        )
    if "maxSurge" not in rolling:
        problems.append("Deployment 缺少 strategy.rollingUpdate.maxSurge")
    else:
        _concurrency_value(
            rolling.get("maxSurge"),
            "deployment maxSurge",
            problems,
            replicas=None,
            allow_zero=False,
        )


def _validate_selector_and_pod_labels(
    spec: dict[str, Any], problems: list[str]
) -> dict[str, Any]:
    selector = _as_dict(spec.get("selector"))
    selector_labels = _as_dict(selector.get("matchLabels"))
    if not selector_labels:
        problems.append("Workload 缺少 spec.selector.matchLabels")
    pod_labels = _as_dict(
        _as_dict(_as_dict(spec.get("template")).get("metadata")).get("labels")
    )
    if selector_labels and not all(
        pod_labels.get(key) == value for key, value in selector_labels.items()
    ):
        problems.append("template.metadata.labels 与 spec.selector.matchLabels 不一致")
    return selector_labels


def _validate_pod_spreading(
    pod_spec: dict[str, Any], pod_labels: dict[str, Any], problems: list[str]
) -> None:
    spreads = pod_spec.get("topologySpreadConstraints")
    if not isinstance(spreads, list) or not spreads:
        problems.append("缺少 topologySpreadConstraints（跨可用区/节点打散）")
    else:
        zone_ok = False
        host_ok = False
        for index, raw in enumerate(spreads):
            if not isinstance(raw, dict):
                problems.append(f"topologySpreadConstraints[{index}] 必须是 object")
                continue
            label = f"topologySpreadConstraints[{index}]"
            _labels_cover(raw.get("labelSelector"), pod_labels, label, problems)
            if raw.get("maxSkew") != 1:
                problems.append(f"{label}.maxSkew 必须为 1")
            if raw.get("whenUnsatisfiable") != "DoNotSchedule":
                problems.append(f"{label}.whenUnsatisfiable 必须为 DoNotSchedule")
            topology_key = raw.get("topologyKey")
            if topology_key == "topology.kubernetes.io/zone":
                zone_ok = True
            elif topology_key == "kubernetes.io/hostname":
                host_ok = True
        if not zone_ok:
            problems.append(
                "topologySpreadConstraints 缺少 topology.kubernetes.io/zone 约束"
            )
        if not host_ok:
            problems.append(
                "topologySpreadConstraints 缺少 kubernetes.io/hostname 约束"
            )

    anti = _as_dict(_as_dict(pod_spec.get("affinity")).get("podAntiAffinity"))
    required_terms = anti.get("requiredDuringSchedulingIgnoredDuringExecution")
    host_anti_ok = False
    if not isinstance(required_terms, list) or not required_terms:
        problems.append(
            "缺少 podAntiAffinity.requiredDuringSchedulingIgnoredDuringExecution"
        )
    else:
        for index, raw in enumerate(required_terms):
            if not isinstance(raw, dict):
                problems.append(f"podAntiAffinity 项[{index}] 必须是 object")
                continue
            label = f"podAntiAffinity[{index}]"
            _labels_cover(raw.get("labelSelector"), pod_labels, label, problems)
            if raw.get("topologyKey") != "kubernetes.io/hostname":
                problems.append(f"{label}.topologyKey 必须为 kubernetes.io/hostname")
            else:
                host_anti_ok = True
        if not host_anti_ok:
            problems.append("podAntiAffinity 缺少 hostname 拓扑约束")


def _validate_pod_security_and_volumes(
    pod_spec: dict[str, Any], problems: list[str]
) -> tuple[list[Any], set[str]]:
    _int_value(
        pod_spec.get("terminationGracePeriodSeconds"),
        "terminationGracePeriodSeconds",
        problems,
        minimum=1,
    )
    if pod_spec.get("automountServiceAccountToken") is not False:
        problems.append("必须设置 automountServiceAccountToken: false")
    for forbidden in ("hostNetwork", "hostPID", "hostIPC"):
        if pod_spec.get(forbidden) is True:
            problems.append(f"禁止启用 {forbidden}")
    pod_security = _as_dict(pod_spec.get("securityContext"))
    if pod_security.get("runAsNonRoot") is not True:
        problems.append("pod securityContext.runAsNonRoot 必须为 true")

    volumes = pod_spec.get("volumes")
    volume_list = volumes if isinstance(volumes, list) else []
    config_map_refs: set[str] = set()
    for raw in volume_list:
        if not isinstance(raw, dict):
            continue
        if "hostPath" in raw:
            problems.append("禁止使用 hostPath 卷")
        config_map_ref = _as_dict(raw.get("configMap"))
        if isinstance(config_map_ref.get("name"), str):
            config_map_refs.add(str(config_map_ref["name"]))
    return volume_list, config_map_refs


def _select_container(
    pod_spec: dict[str, Any], problems: list[str]
) -> dict[str, Any] | None:
    containers = pod_spec.get("containers")
    if not isinstance(containers, list) or not containers:
        problems.append("Pod 缺少 containers")
        return None
    container: dict[str, Any] = {}
    for raw in containers:
        if isinstance(raw, dict) and raw.get("name") == "task-engine":
            container = raw
            break
    if not container:
        first = containers[0]
        if isinstance(first, dict):
            container = first
    if not container:
        problems.append("Pod containers[0] 类型非法")
        return None
    return container


def _validate_container(
    container: dict[str, Any], annotations: dict[str, Any], problems: list[str]
) -> tuple[dict[str, dict[str, Any]], str | None]:
    port_names: dict[str, int] = {}
    ports = container.get("ports")
    if isinstance(ports, list):
        for raw in ports:
            if isinstance(raw, dict):
                p_name = raw.get("name")
                p_port = raw.get("containerPort")
                if isinstance(p_name, str) and isinstance(p_port, int):
                    port_names[p_name] = p_port
    if 8765 not in port_names.values():
        problems.append("容器必须暴露 http 8765 端口")

    _probe_ok(
        container, "readinessProbe", {"/ready"}, port_names, problems, required=True
    )
    _probe_ok(
        container,
        "livenessProbe",
        {"/health", "/ready"},
        port_names,
        problems,
        required=True,
    )
    _probe_ok(
        container,
        "startupProbe",
        {"/health", "/ready"},
        port_names,
        problems,
        required=False,
    )

    _validate_container_security(container, problems)
    container_digest = _validate_container_image(container, annotations, problems)
    env_map = _validate_container_env(container, problems)
    return env_map, container_digest


def _validate_container_security(
    container: dict[str, Any], problems: list[str]
) -> None:
    container_security = _as_dict(container.get("securityContext"))
    if container_security.get("allowPrivilegeEscalation") is not False:
        problems.append("容器 securityContext.allowPrivilegeEscalation 必须为 false")
    if container_security.get("readOnlyRootFilesystem") is not True:
        problems.append("容器 securityContext.readOnlyRootFilesystem 必须为 true")
    drop_caps = _as_dict(container_security.get("capabilities")).get("drop")
    if not isinstance(drop_caps, list) or "ALL" not in drop_caps:
        problems.append("容器 capabilities.drop 必须包含 ALL")


def _validate_container_image(
    container: dict[str, Any], annotations: dict[str, Any], problems: list[str]
) -> str | None:
    image = container.get("image")
    container_digest: str | None = None
    if not isinstance(image, str) or not IMAGE_RE.match(image):
        problems.append(
            "容器镜像必须固定为 <repository>@sha256:<64位小写十六进制>，禁止可变 tag"
        )
    else:
        container_digest = image.split("@", 1)[1]
        annotation_digest = annotations.get("task-engine/image-digest")
        if annotation_digest != container_digest:
            problems.append(
                "注解 task-engine/image-digest 必须与容器镜像 digest 一致（代码/镜像摘要绑定）"
            )
    return container_digest


def _validate_container_env(
    container: dict[str, Any], problems: list[str]
) -> dict[str, dict[str, Any]]:
    env_entries = container.get("env")
    env_map: dict[str, dict[str, Any]] = {}
    if isinstance(env_entries, list):
        for raw in env_entries:
            if not isinstance(raw, dict):
                continue
            env_name = raw.get("name")
            if not isinstance(env_name, str):
                continue
            env_map[env_name] = raw
            upper = env_name.upper()
            if any(token in upper for token in SECRET_ENV_TOKENS):
                if "value" in raw:
                    problems.append(
                        f"环境变量 {env_name} 禁止明文 value，必须通过 secretKeyRef 注入"
                    )
                if not _is_secret_ref(raw):
                    problems.append(f"环境变量 {env_name} 必须通过 secretKeyRef 注入")
    if "TASK_ENGINE_AUTH_TOKEN" in env_map and not _is_secret_ref(
        env_map["TASK_ENGINE_AUTH_TOKEN"]
    ):
        problems.append("TASK_ENGINE_AUTH_TOKEN 必须通过 secretKeyRef 注入")
    return env_map


def _validate_statefulset_claims(
    kind: str,
    spec: dict[str, Any],
    container: dict[str, Any],
    problems: list[str],
) -> None:
    if kind != "StatefulSet":
        return
    claim_templates = spec.get("volumeClaimTemplates")
    if not isinstance(claim_templates, list) or not claim_templates:
        problems.append(
            "StatefulSet 必须提供 volumeClaimTemplates（每 Pod 本地独立 SQLite PVC）"
        )
        return
    for index, raw in enumerate(claim_templates):
        if not isinstance(raw, dict):
            problems.append(f"volumeClaimTemplates[{index}] 必须是 object")
            continue
        claim_name = _as_dict(raw.get("metadata")).get("name")
        if not isinstance(claim_name, str) or not claim_name:
            problems.append(f"volumeClaimTemplates[{index}] 缺少 metadata.name")
            continue
        claim_spec = _as_dict(raw.get("spec"))
        _validate_claim_access_modes(claim_name, claim_spec, problems)
        storage_class = claim_spec.get("storageClassName")
        if (
            not isinstance(storage_class, str)
            or not STORAGE_CLASS_RE.match(storage_class)
            or PLACEHOLDER_RE.search(storage_class)
        ):
            problems.append(
                f"volumeClaimTemplates[{claim_name}] 必须显式指定可用区感知 storageClassName"
            )
        storage = _as_dict(_as_dict(claim_spec.get("resources")).get("requests")).get(
            "storage"
        )
        if not isinstance(storage, str) or not STORAGE_RE.match(storage):
            problems.append(
                f"volumeClaimTemplates[{claim_name}].storage 非法: {storage!r}"
            )
        if not _mount_at(container, claim_name, "/var/lib/task-engine"):
            problems.append(
                f"必须将 PVC {claim_name} 挂载到 /var/lib/task-engine（单写者本地 SQLite）"
            )


def _validate_claim_access_modes(
    claim_name: str, claim_spec: dict[str, Any], problems: list[str]
) -> None:
    access_modes = claim_spec.get("accessModes")
    if not isinstance(access_modes, list) or not access_modes:
        problems.append(f"volumeClaimTemplates[{claim_name}] 缺少 accessModes")
        return
    for mode in access_modes:
        if mode == "ReadWriteMany":
            problems.append("SQLite 单写者禁止 ReadWriteMany 共享卷（含 NFS/CIFS）")
        elif mode not in ("ReadWriteOnce", "ReadWriteOncePod"):
            problems.append(
                f"不支持的 accessMode: {mode!r}（仅允许 ReadWriteOnce/ReadWriteOncePod）"
            )


def _validate_services(
    items: list[dict[str, Any]],
    kind: str,
    selector_labels: dict[str, Any],
    spec: dict[str, Any],
    problems: list[str],
) -> None:
    services = [item for item in items if item.get("kind") == "Service"]
    service_ok = False
    headless_ok = kind != "StatefulSet"
    service_name_required = spec.get("serviceName")
    for service in services:
        service_spec = _as_dict(service.get("spec"))
        svc_selector = _as_dict(service_spec.get("selector"))
        if not selector_labels or not all(
            svc_selector.get(key) == value for key, value in selector_labels.items()
        ):
            continue
        service_ports = service_spec.get("ports")
        if isinstance(service_ports, list) and any(
            isinstance(port, dict)
            and (port.get("port") == 8765 or port.get("name") == "http")
            for port in service_ports
        ):
            service_ok = True
        service_meta_name = _as_dict(service.get("metadata")).get("name")
        if service_spec.get("clusterIP") == "None" and (
            kind != "StatefulSet" or service_meta_name == service_name_required
        ):
            headless_ok = True
    if not service_ok:
        problems.append("缺少选择 task-engine Pod 且暴露 8765 端口的 Service")
    if kind == "StatefulSet" and not headless_ok:
        problems.append("StatefulSet 需要与 serviceName 匹配的 headless Service")


def _validate_pdb(
    items: list[dict[str, Any]],
    pod_labels: dict[str, Any],
    replicas: int | None,
    problems: list[str],
) -> None:
    pdbs = [item for item in items if item.get("kind") == "PodDisruptionBudget"]
    if not pdbs:
        problems.append("缺少 PodDisruptionBudget（节点排空/自愿驱逐保护）")
    for pdb in pdbs:
        pdb_spec = _as_dict(pdb.get("spec"))
        _labels_cover(
            pdb_spec.get("selector"), pod_labels, "PodDisruptionBudget", problems
        )
        _validate_pdb_availability(pdb_spec, replicas, problems)


def _validate_pdb_availability(
    pdb_spec: dict[str, Any], replicas: int | None, problems: list[str]
) -> None:
    max_unavailable = pdb_spec.get("maxUnavailable")
    min_available = pdb_spec.get("minAvailable")
    if max_unavailable is not None:
        if isinstance(max_unavailable, int) and not isinstance(max_unavailable, bool):
            if max_unavailable < 1:
                problems.append("PodDisruptionBudget.maxUnavailable 必须 >= 1")
        elif isinstance(max_unavailable, str) and _valid_percent(max_unavailable):
            if not 1 <= int(max_unavailable[:-1]) <= 99:
                problems.append("PodDisruptionBudget.maxUnavailable 百分比必须为 1-99%")
        else:
            problems.append("PodDisruptionBudget.maxUnavailable 类型非法")
    elif min_available is not None:
        if isinstance(min_available, int) and not isinstance(min_available, bool):
            if replicas is None or not 1 <= min_available < replicas:
                problems.append(
                    "PodDisruptionBudget.minAvailable 必须 >=1 且小于副本数（允许至少一个副本被驱逐）"
                )
        elif isinstance(min_available, str) and _valid_percent(min_available):
            if not 1 <= int(min_available[:-1]) <= 99:
                problems.append("PodDisruptionBudget.minAvailable 百分比必须为 1-99%")
        else:
            problems.append("PodDisruptionBudget.minAvailable 类型非法")
    else:
        problems.append("PodDisruptionBudget 必须设置 maxUnavailable 或 minAvailable")


def _validate_config_maps(
    items: list[dict[str, Any]],
    volume_list: list[Any],
    config_map_refs: set[str],
    container: dict[str, Any],
    env_map: dict[str, dict[str, Any]],
    problems: list[str],
) -> None:
    config_maps = [item for item in items if item.get("kind") == "ConfigMap"]
    engine_config, config_map_name = _find_engine_config(config_maps, problems)
    if engine_config is None:
        problems.append("缺少包含合法 engine.json 的 ConfigMap")
        return
    _validate_engine_config(engine_config, env_map, problems)
    config_map_mounted = False
    for raw in volume_list:
        if not isinstance(raw, dict):
            continue
        config_map_ref = _as_dict(raw.get("configMap"))
        vol_name = raw.get("name")
        if (
            isinstance(vol_name, str)
            and config_map_ref.get("name") == config_map_name
            and _mount_at(
                container, vol_name, "/var/lib/task-engine/config/engine.json"
            )
        ):
            config_map_mounted = True
            break
    if config_map_name is not None and config_map_name not in config_map_refs:
        problems.append("ConfigMap 未作为卷引用")
    if not config_map_mounted:
        problems.append("ConfigMap 必须挂载到 /var/lib/task-engine/config/engine.json")


def _find_engine_config(
    config_maps: list[dict[str, Any]], problems: list[str]
) -> tuple[dict[str, Any] | None, str | None]:
    for config_map in config_maps:
        data = _as_dict(config_map.get("data"))
        raw_engine = data.get("engine.json")
        if not isinstance(raw_engine, str):
            continue
        try:
            parsed = json.loads(raw_engine)
        except json.JSONDecodeError as exc:
            problems.append(f"ConfigMap engine.json 不是合法 JSON: {exc}")
            continue
        if isinstance(parsed, dict):
            raw_name = _as_dict(config_map.get("metadata")).get("name")
            config_map_name = raw_name if isinstance(raw_name, str) else None
            return parsed, config_map_name
    return None, None


def _validate_engine_config(
    engine_config: dict[str, Any],
    env_map: dict[str, dict[str, Any]],
    problems: list[str],
) -> None:
    server = _as_dict(engine_config.get("server"))
    auth_token = server.get("auth_token")
    if not isinstance(auth_token, str) or not auth_token.startswith(("env:", "file:")):
        problems.append(
            "engine.json server.auth_token 必须是 env:/file: 引用（禁止明文）"
        )
    coordination = _as_dict(engine_config.get("coordination"))
    if coordination.get("enabled") is not True:
        problems.append("多实例多 AZ 模板必须启用 coordination.enabled=true")
    redis_url = coordination.get("redis_url")
    if not isinstance(redis_url, str) or not redis_url.startswith(("env:", "file:")):
        problems.append(
            "engine.json coordination.redis_url 必须是 env:/file: 引用（禁止明文）"
        )
    for field_label, raw_ref in (
        ("auth_token", auth_token),
        ("redis_url", redis_url),
    ):
        if isinstance(raw_ref, str) and raw_ref.startswith("env:"):
            env_name = raw_ref.split(":", 1)[1].strip()
            entry = env_map.get(env_name)
            if entry is None:
                problems.append(
                    f"engine.json {field_label} 引用的环境变量 {env_name} 未在容器 env 中定义"
                )
            elif not _is_secret_ref(entry):
                problems.append(
                    f"engine.json {field_label} 引用的环境变量 {env_name} 必须通过 secretKeyRef 注入"
                )


def _validate_render_inputs(
    *,
    namespace: str,
    replicas: int,
    image_repository: str,
    image_digest: str,
    storage_class: str,
    secret_name: str,
    config_map_name: str,
    zone: str,
    data_size: str,
) -> None:
    errors: list[str] = []
    for label, value in (
        ("namespace", namespace),
        ("secret_name", secret_name),
        ("config_map_name", config_map_name),
    ):
        if not DNS_LABEL_RE.match(value):
            errors.append(f"{label} 非法（需为 DNS label）: {value!r}")
    if not ZONE_RE.match(zone):
        errors.append(f"zone 非法: {zone!r}")
    if not STORAGE_CLASS_RE.match(storage_class):
        errors.append(f"storage_class 非法: {storage_class!r}")
    if not STORAGE_RE.match(data_size):
        errors.append(f"data_size 非法（如 20Gi）: {data_size!r}")
    if isinstance(replicas, bool) or replicas < 2:
        errors.append(f"replicas 必须 >= 2 以支持 AZ 打散与 PDB，实际为 {replicas!r}")
    if not REPO_RE.match(image_repository) or "@" in image_repository:
        errors.append(f"image_repository 非法: {image_repository!r}")
    else:
        last_segment = image_repository.rsplit("/", 1)[-1]
        if ":" in last_segment:
            errors.append(
                f"image_repository 不得带 tag（请用 --image-digest 固定摘要）: {image_repository!r}"
            )
    if not DIGEST_RE.match(image_digest):
        errors.append(f"image_digest 必须为 sha256:<64位小写hex>: {image_digest!r}")
    elif image_digest == "sha256:" + "0" * 64:
        errors.append("image_digest 不得为全零占位摘要")
    if errors:
        raise ManifestError("；".join(errors))


def _deep_substitute(value: Any, replacements: dict[str, Any]) -> Any:
    if isinstance(value, dict):
        return {
            key: _deep_substitute(item, replacements) for key, item in value.items()
        }
    if isinstance(value, list):
        return [_deep_substitute(item, replacements) for item in value]
    if isinstance(value, str):
        if value in replacements and not isinstance(replacements[value], str):
            return replacements[value]
        rendered = value
        for token, replacement in replacements.items():
            rendered = rendered.replace(token, str(replacement))
        return rendered
    return value


def render_manifest(
    template_path: Path,
    *,
    namespace: str,
    replicas: int,
    image_repository: str,
    image_digest: str,
    storage_class: str,
    secret_name: str = "task-engine-secrets",
    config_map_name: str = "task-engine-config",
    zone: str = "default",
    data_size: str = "20Gi",
) -> dict[str, Any]:
    """渲染模板并立即静态校验；任一问题抛 ManifestError（fail-closed）。"""
    _validate_render_inputs(
        namespace=namespace,
        replicas=replicas,
        image_repository=image_repository,
        image_digest=image_digest,
        storage_class=storage_class,
        secret_name=secret_name,
        config_map_name=config_map_name,
        zone=zone,
        data_size=data_size,
    )
    if not template_path.is_file():
        raise ManifestError(f"模板不存在: {template_path}")
    try:
        raw = json.loads(template_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ManifestError(f"模板无法解析: {exc}") from exc
    manifest = _deep_substitute(
        raw,
        {
            "__NAMESPACE__": namespace,
            "__REPLICAS__": replicas,
            "__IMAGE_REPOSITORY__": image_repository,
            "__IMAGE_DIGEST__": image_digest,
            "__SECRET_NAME__": secret_name,
            "__CONFIG_MAP_NAME__": config_map_name,
            "__STORAGE_CLASS__": storage_class,
            "__ZONE__": zone,
            "__DATA_SIZE__": data_size,
        },
    )
    problems = validate_manifest(manifest)
    if problems:
        raise ManifestError("渲染结果未通过静态校验: " + "；".join(problems))
    return manifest if isinstance(manifest, dict) else {}


def _load_manifest(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise ManifestError(f"清单不存在: {path}")
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ManifestError(f"清单无法解析: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ManifestError("清单顶层必须是 JSON object")
    return parsed


def _workload_target(manifest: dict[str, Any]) -> dict[str, Any]:
    items = _list_items(manifest)
    workload = next(
        item for item in items if item.get("kind") in ("StatefulSet", "Deployment")
    )
    kind = str(workload.get("kind"))
    meta = _as_dict(workload.get("metadata"))
    spec = _as_dict(workload.get("spec"))
    pod_spec = _as_dict(_as_dict(spec.get("template")).get("spec"))
    containers = pod_spec.get("containers")
    container: dict[str, Any] = {}
    if isinstance(containers, list):
        for raw in containers:
            if isinstance(raw, dict) and raw.get("name") == "task-engine":
                container = raw
                break
        if not container and containers and isinstance(containers[0], dict):
            container = containers[0]
    image = str(container.get("image", ""))
    digest = image.split("@", 1)[1] if "@" in image else ""
    annotations = _as_dict(meta.get("annotations"))
    return {
        "kind": kind,
        "name": str(meta.get("name", "")),
        "namespace": str(meta.get("namespace", "")),
        "container": str(container.get("name", "task-engine")),
        "image": image,
        "image_digest": digest,
        "rollout_timeout": int(
            str(annotations.get("task-engine/rollout-timeout-seconds"))
        ),
        "rollback_timeout": int(
            str(annotations.get("task-engine/rollback-timeout-seconds"))
        ),
    }


def _resolve_kubectl(kubectl: str) -> str:
    if os.sep in kubectl:
        path = Path(kubectl)
        if not path.is_file() or not os.access(path, os.X_OK):
            raise RolloutError(f"kubectl 不存在或不可执行: {kubectl}")
        return kubectl
    resolved = shutil.which(kubectl)
    if not resolved:
        raise RolloutError(
            f"未找到 kubectl（{kubectl!r}）；真实集群执行不可用，无集群时仅可使用 --dry-run 静态校验"
        )
    return resolved


def run_kubectl(
    kubectl: str, args: list[str], *, timeout_seconds: int
) -> KubectlResult:
    argv = [kubectl, *args]
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout_seconds + SUBPROCESS_TIMEOUT_GRACE_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raw_out = exc.stdout
        raw_err = exc.stderr
        stdout = (
            raw_out.decode("utf-8", "replace")
            if isinstance(raw_out, bytes)
            else (raw_out or "")
        )
        stderr = (
            raw_err.decode("utf-8", "replace")
            if isinstance(raw_err, bytes)
            else (raw_err or "")
        )
        return KubectlResult(argv, 124, True, stdout, stderr)
    except OSError as exc:
        raise RolloutError(f"无法执行 kubectl: {exc}") from exc
    return KubectlResult(argv, proc.returncode, False, proc.stdout, proc.stderr)


def _step_record(
    step: str, result: KubectlResult, timeout_seconds: int
) -> dict[str, Any]:
    return {
        "step": step,
        "argv": result.argv,
        "executed": True,
        "timeout_seconds": timeout_seconds,
        "returncode": result.returncode,
        "timed_out": result.timed_out,
        "stdout": _short(result.stdout),
        "stderr": _short(result.stderr),
    }


def _planned_step(
    step: str, kubectl: str, args: list[str], timeout_seconds: int
) -> dict[str, Any]:
    return {
        "step": step,
        "argv": [kubectl, *args],
        "executed": False,
        "timeout_seconds": timeout_seconds,
    }


def _emit_evidence(evidence: dict[str, Any], evidence_path: Path | None) -> None:
    text = json.dumps(evidence, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if evidence_path is not None:
        evidence_path.parent.mkdir(parents=True, exist_ok=True)
        evidence_path.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)


def _positive_timeout(value: int, label: str) -> int:
    if isinstance(value, bool) or value <= 0:
        raise ManifestError(f"{label} 必须为正整数秒，实际为 {value!r}")
    return value


def execute_rollout(
    manifest_path: Path,
    *,
    expected_digest: str | None,
    rollout_timeout: int | None,
    rollback_timeout: int | None,
    to_revision: int | None,
    dry_run: bool,
    kubectl: str,
    evidence_path: Path | None,
) -> int:
    manifest = _load_manifest(manifest_path)
    problems = validate_manifest(manifest)
    if problems:
        raise ManifestError("清单静态校验失败: " + "；".join(problems))
    target = _workload_target(manifest)
    digest = str(target["image_digest"])
    if expected_digest is not None:
        if not DIGEST_RE.match(expected_digest):
            raise ManifestError(
                f"--expected-digest 必须为 sha256:<64位hex>: {expected_digest!r}"
            )
        if expected_digest != digest:
            raise ManifestError(
                f"清单镜像摘要 {digest} 与 --expected-digest {expected_digest} 不一致"
            )
    rollout_timeout_s = _positive_timeout(
        rollout_timeout
        if rollout_timeout is not None
        else int(target["rollout_timeout"]),
        "rollout_timeout",
    )
    rollback_timeout_s = _positive_timeout(
        rollback_timeout
        if rollback_timeout is not None
        else int(target["rollback_timeout"]),
        "rollback_timeout",
    )
    kind = str(target["kind"]).lower()
    name = str(target["name"])
    namespace = str(target["namespace"])
    container_name = str(target["container"])
    target_ref = f"{kind}/{name}"

    apply_args = ["apply", "-f", str(manifest_path)]
    status_args = [
        "-n",
        namespace,
        "rollout",
        "status",
        target_ref,
        f"--timeout={rollout_timeout_s}s",
    ]
    digest_args = [
        "-n",
        namespace,
        "get",
        target_ref,
        "-o",
        f'jsonpath={{.spec.template.spec.containers[?(@.name=="{container_name}")].image}}',
    ]
    undo_args = ["-n", namespace, "rollout", "undo", target_ref]
    if to_revision is not None:
        undo_args.append(f"--to-revision={to_revision}")
    rollback_status_args = [
        "-n",
        namespace,
        "rollout",
        "status",
        target_ref,
        f"--timeout={rollback_timeout_s}s",
    ]

    evidence: dict[str, Any] = {
        "schema_version": 1,
        "task": "H-P1-01",
        "mode": "dry-run" if dry_run else "execute",
        "cluster_touched": not dry_run,
        "manifest_path": str(manifest_path),
        "manifest_sha256": _sha256_file(manifest_path),
        "workload": {
            "kind": str(target["kind"]),
            "name": name,
            "namespace": namespace,
            "container": container_name,
            "image": str(target["image"]),
            "image_digest": digest,
        },
        "expected_digest": digest,
        "timeouts_seconds": {
            "rollout": rollout_timeout_s,
            "rollback": rollback_timeout_s,
        },
        "validation": {"passed": True, "problems": []},
        "steps": [],
        "outcome": "",
        "exit_code": EXIT_OK,
        "boundary_note": (
            "无真实集群时仅静态校验/干跑证据，不构成多 AZ 演练"
            if dry_run
            else "真实集群执行；多 AZ 效果取决于集群拓扑与存储类实际配置，须结合现场证据复核"
        ),
    }

    if dry_run:
        evidence["steps"] = [
            _planned_step("apply", kubectl, apply_args, APPLY_TIMEOUT_SECONDS),
            _planned_step("rollout_status", kubectl, status_args, rollout_timeout_s),
            _planned_step(
                "verify_image_digest", kubectl, digest_args, GET_TIMEOUT_SECONDS
            ),
            _planned_step("rollback_undo", kubectl, undo_args, rollback_timeout_s),
            _planned_step(
                "rollback_status", kubectl, rollback_status_args, rollback_timeout_s
            ),
        ]
        evidence["outcome"] = "dry_run_only"
        _emit_evidence(evidence, evidence_path)
        return EXIT_OK

    resolved = _resolve_kubectl(kubectl)

    def run_step(step: str, args: list[str], timeout_seconds: int) -> KubectlResult:
        result = run_kubectl(resolved, args, timeout_seconds=timeout_seconds)
        evidence["steps"].append(_step_record(step, result, timeout_seconds))
        return result

    def rollback(reason: str) -> int:
        evidence["failure_reason"] = reason
        undo_result = run_step("rollback_undo", undo_args, rollback_timeout_s)
        status_result = run_step(
            "rollback_status", rollback_status_args, rollback_timeout_s
        )
        rollback_ok = (
            not undo_result.timed_out
            and undo_result.returncode == 0
            and not status_result.timed_out
            and status_result.returncode == 0
        )
        evidence["rollback_ok"] = rollback_ok
        if rollback_ok:
            evidence["outcome"] = "rolled_back"
            evidence["exit_code"] = EXIT_ROLLED_BACK
        else:
            evidence["outcome"] = "rollback_failed"
            evidence["exit_code"] = EXIT_ROLLBACK_FAILED
        _emit_evidence(evidence, evidence_path)
        return int(evidence["exit_code"])

    apply_result = run_step("apply", apply_args, APPLY_TIMEOUT_SECONDS)
    if apply_result.timed_out or apply_result.returncode != 0:
        evidence["outcome"] = "apply_failed"
        evidence["exit_code"] = EXIT_VALIDATION
        evidence["rollback_ok"] = False
        _emit_evidence(evidence, evidence_path)
        return EXIT_VALIDATION

    status_result = run_step("rollout_status", status_args, rollout_timeout_s)
    if status_result.timed_out or status_result.returncode != 0:
        reason = (
            "rollout_timeout" if status_result.timed_out else "rollout_status_failed"
        )
        return rollback(reason)

    digest_result = run_step("verify_image_digest", digest_args, GET_TIMEOUT_SECONDS)
    deployed_image = digest_result.stdout.strip()
    if (
        digest_result.timed_out
        or digest_result.returncode != 0
        or deployed_image != str(target["image"])
    ):
        return rollback("image_digest_mismatch")

    evidence["rollback_ok"] = None
    evidence["outcome"] = "succeeded"
    evidence["exit_code"] = EXIT_OK
    _emit_evidence(evidence, evidence_path)
    return EXIT_OK


def execute_rollback(
    *,
    namespace: str,
    kind: str,
    name: str,
    timeout_seconds: int,
    to_revision: int | None,
    dry_run: bool,
    kubectl: str,
    evidence_path: Path | None,
) -> int:
    if not DNS_LABEL_RE.match(namespace):
        raise ManifestError(f"namespace 非法: {namespace!r}")
    if not DNS_LABEL_RE.match(name):
        raise ManifestError(f"name 非法: {name!r}")
    if kind not in ("deployment", "statefulset"):
        raise ManifestError(f"kind 仅支持 deployment/statefulset，实际为 {kind!r}")
    timeout_s = _positive_timeout(timeout_seconds, "timeout")
    target_ref = f"{kind}/{name}"
    undo_args = ["-n", namespace, "rollout", "undo", target_ref]
    if to_revision is not None:
        undo_args.append(f"--to-revision={to_revision}")
    status_args = [
        "-n",
        namespace,
        "rollout",
        "status",
        target_ref,
        f"--timeout={timeout_s}s",
    ]
    evidence: dict[str, Any] = {
        "schema_version": 1,
        "task": "H-P1-01",
        "mode": "dry-run" if dry_run else "execute",
        "cluster_touched": not dry_run,
        "workload": {"kind": kind, "name": name, "namespace": namespace},
        "timeouts_seconds": {"rollback": timeout_s},
        "validation": {"passed": True, "problems": []},
        "steps": [],
        "outcome": "",
        "exit_code": EXIT_OK,
        "boundary_note": (
            "无真实集群时仅命令干跑证据，不构成多 AZ/回滚演练"
            if dry_run
            else "真实集群回滚；失败或超时必须以非零退出并人工介入"
        ),
    }
    if dry_run:
        evidence["steps"] = [
            _planned_step("rollback_undo", kubectl, undo_args, timeout_s),
            _planned_step("rollback_status", kubectl, status_args, timeout_s),
        ]
        evidence["outcome"] = "dry_run_only"
        _emit_evidence(evidence, evidence_path)
        return EXIT_OK
    resolved = _resolve_kubectl(kubectl)
    undo_result = run_kubectl(resolved, undo_args, timeout_seconds=timeout_s)
    evidence["steps"].append(_step_record("rollback_undo", undo_result, timeout_s))
    status_result = run_kubectl(resolved, status_args, timeout_seconds=timeout_s)
    evidence["steps"].append(_step_record("rollback_status", status_result, timeout_s))
    ok = (
        not undo_result.timed_out
        and undo_result.returncode == 0
        and not status_result.timed_out
        and status_result.returncode == 0
    )
    evidence["rollback_ok"] = ok
    if ok:
        evidence["outcome"] = "rolled_back"
        evidence["exit_code"] = EXIT_OK
    else:
        evidence["outcome"] = "rollback_failed"
        evidence["exit_code"] = EXIT_ROLLBACK_FAILED
    _emit_evidence(evidence, evidence_path)
    return int(evidence["exit_code"])


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="K8s 多 AZ 清单渲染/静态校验与有超时滚动回滚（H-P1-01）"
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    render = subparsers.add_parser("render", help="渲染带镜像摘要的 K8s 清单")
    render.add_argument("--template", default=str(DEFAULT_TEMPLATE))
    render.add_argument("--output", required=True)
    render.add_argument("--image-repository", required=True)
    render.add_argument("--image-digest", required=True)
    render.add_argument("--storage-class", required=True)
    render.add_argument("--namespace", default="task-engine")
    render.add_argument("--replicas", type=int, default=3)
    render.add_argument("--secret-name", default="task-engine-secrets")
    render.add_argument("--config-map-name", default="task-engine-config")
    render.add_argument("--zone", default="default")
    render.add_argument("--data-size", default="20Gi")

    validate = subparsers.add_parser("validate", help="静态校验已渲染清单")
    validate.add_argument("--manifest", required=True)

    rollout = subparsers.add_parser("rollout", help="滚动发布，失败/超时自动回滚")
    rollout.add_argument("--manifest", required=True)
    rollout.add_argument("--expected-digest", default=None)
    rollout.add_argument("--rollout-timeout", type=int, default=None)
    rollout.add_argument("--rollback-timeout", type=int, default=None)
    rollout.add_argument("--to-revision", type=int, default=None)
    rollout.add_argument("--dry-run", action="store_true")
    rollout.add_argument("--kubectl", default=os.environ.get("KUBECTL_BIN", "kubectl"))
    rollout.add_argument("--evidence", default=None)

    rollback = subparsers.add_parser("rollback", help="有超时上限的手动/自动回滚")
    rollback.add_argument("--namespace", required=True)
    rollback.add_argument(
        "--kind", choices=["deployment", "statefulset"], default="statefulset"
    )
    rollback.add_argument("--name", default="task-engine")
    rollback.add_argument("--timeout", type=int, required=True)
    rollback.add_argument("--to-revision", type=int, default=None)
    rollback.add_argument("--dry-run", action="store_true")
    rollback.add_argument("--kubectl", default=os.environ.get("KUBECTL_BIN", "kubectl"))
    rollback.add_argument("--evidence", default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "render":
            manifest = render_manifest(
                Path(args.template),
                namespace=args.namespace,
                replicas=args.replicas,
                image_repository=args.image_repository,
                image_digest=args.image_digest,
                storage_class=args.storage_class,
                secret_name=args.secret_name,
                config_map_name=args.config_map_name,
                zone=args.zone,
                data_size=args.data_size,
            )
            output = Path(args.output)
            output.parent.mkdir(parents=True, exist_ok=True)
            text = (
                json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True)
                + "\n"
            )
            output.write_text(text, encoding="utf-8")
            print(
                f"K8s 清单已渲染并通过静态校验: {output} "
                f"sha256={_sha256_file(output)[:16]}… replicas={args.replicas}"
            )
            return EXIT_OK
        if args.command == "validate":
            manifest = _load_manifest(Path(args.manifest))
            problems = validate_manifest(manifest)
            if problems:
                print("K8s 清单静态校验失败：", file=sys.stderr)
                for item in problems:
                    print(f"  - {item}", file=sys.stderr)
                return EXIT_VALIDATION
            target = _workload_target(manifest)
            print(
                "K8s 清单静态校验通过："
                f"{target['kind']}/{target['name']} namespace={target['namespace']} "
                f"image_digest={target['image_digest']} "
                f"rollout_timeout={target['rollout_timeout']}s "
                f"rollback_timeout={target['rollback_timeout']}s"
            )
            return EXIT_OK
        if args.command == "rollout":
            return execute_rollout(
                Path(args.manifest),
                expected_digest=args.expected_digest,
                rollout_timeout=args.rollout_timeout,
                rollback_timeout=args.rollback_timeout,
                to_revision=args.to_revision,
                dry_run=bool(args.dry_run),
                kubectl=str(args.kubectl),
                evidence_path=Path(args.evidence) if args.evidence else None,
            )
        return execute_rollback(
            namespace=str(args.namespace),
            kind=str(args.kind),
            name=str(args.name),
            timeout_seconds=int(args.timeout),
            to_revision=args.to_revision,
            dry_run=bool(args.dry_run),
            kubectl=str(args.kubectl),
            evidence_path=Path(args.evidence) if args.evidence else None,
        )
    except (ManifestError, RolloutError, OSError, json.JSONDecodeError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return EXIT_VALIDATION


if __name__ == "__main__":
    sys.exit(main())
