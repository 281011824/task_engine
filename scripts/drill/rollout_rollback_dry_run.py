#!/usr/bin/env python3
"""H-P1-01 本地干跑证据：渲染 K8s 清单、静态校验并记录回滚命令干跑。

边界：本地无 kubectl/真实集群，只生成可复核的静态/干跑证据，不声称完成
真实多 AZ 部署或回滚演练。证据默认写入 ``task_io_logs/release/``，避免改动
既有 ``task_io_logs/drill`` 证据清单快照。
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

ENGINE_ROOT = Path(__file__).resolve().parent.parent.parent
DEPLOY_SCRIPT = ENGINE_ROOT / "scripts" / "deploy" / "rollout_rollback.py"
DEFAULT_TEMPLATE = (
    ENGINE_ROOT / "scripts" / "deploy" / "k8s" / "task-engine.statefulset.template.json"
)
DEFAULT_RENDERED = Path("task_io_logs/release/k8s-manifest.json")
DEFAULT_EVIDENCE = Path("task_io_logs/release/rollout_rollback_dry_run.json")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _load_deploy_module() -> Any:
    spec = importlib.util.spec_from_file_location(
        "task_engine_rollout_rollback", DEPLOY_SCRIPT
    )
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载 {DEPLOY_SCRIPT}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="H-P1-01 K8s/回滚干跑证据")
    parser.add_argument("--template", default=str(DEFAULT_TEMPLATE))
    parser.add_argument("--rendered", default=str(DEFAULT_RENDERED))
    parser.add_argument("--evidence", default=str(DEFAULT_EVIDENCE))
    parser.add_argument(
        "--image-repository", default="registry.example.com/task-engine"
    )
    parser.add_argument("--image-digest", default=None)
    parser.add_argument("--storage-class", default="zone-aware-standard")
    parser.add_argument("--namespace", default="task-engine")
    parser.add_argument("--replicas", type=int, default=3)
    parser.add_argument("--zone", default="zone-a")
    args = parser.parse_args(argv)

    template = Path(args.template)
    if not template.is_file():
        print(f"模板不存在: {template}", file=sys.stderr)
        return 1
    module = _load_deploy_module()
    digest = args.image_digest or ("sha256:" + _sha256_file(template))
    rendered_path = Path(args.rendered)
    evidence_path = Path(args.evidence)
    try:
        manifest = module.render_manifest(
            template,
            namespace=args.namespace,
            replicas=args.replicas,
            image_repository=args.image_repository,
            image_digest=digest,
            storage_class=args.storage_class,
            zone=args.zone,
        )
        rendered_path.parent.mkdir(parents=True, exist_ok=True)
        rendered_path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        code = module.main(
            [
                "rollout",
                "--manifest",
                str(rendered_path),
                "--expected-digest",
                digest,
                "--dry-run",
                "--evidence",
                str(evidence_path),
            ]
        )
    except (RuntimeError, OSError) as exc:
        print(f"干跑失败: {exc}", file=sys.stderr)
        return 1
    if code != 0:
        return int(code)

    try:
        evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"干跑证据无法读取: {exc}", file=sys.stderr)
        return 1
    evidence["drill"] = {
        "batch": "BATCH-34",
        "task": "H-P1-01",
        "template": str(template),
        "template_sha256": _sha256_file(template),
        "rendered_manifest": str(rendered_path),
        "cluster_available": False,
        "real_cluster_validation": "not_performed",
        "digest_source": (
            "provided"
            if args.image_digest
            else "synthetic_sha256_of_template_for_static_dry_run_only"
        ),
        "note": (
            "本地无 kubectl/集群，仅完成模板渲染、静态字段校验与回滚命令干跑；"
            "不得据此声称完成真实多 AZ 或回滚演练。真实集群须执行 "
            "kubectl apply --dry-run=server 与 rollout/rollback 演练并留证据。"
        ),
    }
    evidence_path.write_text(
        json.dumps(evidence, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    print(
        f"干跑证据已生成: {evidence_path} outcome={evidence.get('outcome')} "
        f"steps={len(evidence.get('steps', []))}"
    )
    print("边界声明：无真实集群，仅静态校验/命令干跑；真实多 AZ 与回滚演练须在集群复核")
    return 0


if __name__ == "__main__":
    sys.exit(main())
