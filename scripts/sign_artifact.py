#!/usr/bin/env python3
"""制品 detached 签名/验签（R-P1-01 / BATCH-33）。

签名消息为确定性 JSON（绑定制品字节与可选 SBOM 字节的 sha256）：

    {"artifact_sha256":"...","payload_version":1,"sbom_sha256":"..."|null}

通过 ``openssl dgst -sha256 -sign/verify`` 生成/校验 detached 签名
（``artifact.json.sig``）。私钥只能通过文件/环境/CI secrets 注入，文件权限
必须仅属主可读写（如 0600），禁止提交入库或打印密钥内容；篡改制品/SBOM、
错公钥、缺签名一律非零退出。

用法：
    python scripts/sign_artifact.py sign \
        --artifact task_io_logs/release/artifact.json \
        --sbom task_io_logs/release/sbom.cdx.json \
        --key "$RUNNER_TEMP/release_key.pem" \
        --output task_io_logs/release/artifact.json.sig
    python scripts/sign_artifact.py verify \
        --artifact task_io_logs/release/artifact.json \
        --sbom task_io_logs/release/sbom.cdx.json \
        --signature task_io_logs/release/artifact.json.sig \
        --public-key release_public_key.pem
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

PAYLOAD_VERSION = 1


class SignError(RuntimeError):
    """签名/验签前置条件或密码学校验失败；调用方必须非零退出。"""


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _openssl_binary() -> str:
    binary = shutil.which("openssl")
    if not binary:
        raise SignError("未找到 openssl 可执行文件")
    return binary


def _check_key_permissions(key_path: Path) -> None:
    if not key_path.is_file():
        raise SignError(f"签名私钥不存在: {key_path}")
    mode = key_path.stat().st_mode & 0o777
    if mode & 0o077:
        raise SignError(
            f"签名私钥权限过宽 {oct(mode)}，要求仅属主可访问（如 chmod 600）"
        )


def signing_payload(
    artifact_path: Path, sbom_path: Path | None = None
) -> tuple[bytes, dict[str, Any]]:
    if not artifact_path.is_file():
        raise SignError(f"制品清单不存在: {artifact_path}")
    payload: dict[str, Any] = {
        "payload_version": PAYLOAD_VERSION,
        "artifact_sha256": _sha256_file(artifact_path),
        "sbom_sha256": None,
    }
    if sbom_path is not None:
        if not sbom_path.is_file():
            raise SignError(f"SBOM 文件不存在: {sbom_path}")
        payload["sbom_sha256"] = _sha256_file(sbom_path)
    encoded = (
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        + "\n"
    ).encode("utf-8")
    return encoded, payload


def sign_artifact(
    artifact_path: Path,
    key_path: Path,
    output_path: Path,
    *,
    sbom_path: Path | None = None,
) -> dict[str, Any]:
    _check_key_permissions(key_path)
    payload_bytes, payload = signing_payload(artifact_path, sbom_path)
    openssl = _openssl_binary()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = output_path.with_name(f".{output_path.name}.tmp")
    try:
        proc = subprocess.run(
            [
                openssl,
                "dgst",
                "-sha256",
                "-sign",
                str(key_path),
                "-out",
                str(tmp_path),
            ],
            input=payload_bytes,
            capture_output=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise SignError(f"执行 openssl 签名失败: {exc}") from exc
    if proc.returncode != 0:
        tmp_path.unlink(missing_ok=True)
        detail = proc.stderr.decode("utf-8", errors="replace").strip()
        raise SignError(f"openssl 签名失败: {detail or 'unknown error'}")
    if not tmp_path.is_file() or tmp_path.stat().st_size == 0:
        tmp_path.unlink(missing_ok=True)
        raise SignError("openssl 生成的签名为空")
    os.chmod(tmp_path, 0o644)
    tmp_path.replace(output_path)
    return {
        "signed": True,
        "signature": str(output_path),
        "signature_bytes": output_path.stat().st_size,
        "artifact_sha256": payload["artifact_sha256"],
        "sbom_sha256": payload["sbom_sha256"],
    }


def verify_artifact(
    artifact_path: Path,
    signature_path: Path,
    public_key_path: Path,
    *,
    sbom_path: Path | None = None,
) -> dict[str, Any]:
    if not signature_path.is_file() or signature_path.stat().st_size == 0:
        raise SignError(f"签名文件不存在或为空: {signature_path}")
    if not public_key_path.is_file():
        raise SignError(f"公钥文件不存在: {public_key_path}")
    payload_bytes, payload = signing_payload(artifact_path, sbom_path)
    openssl = _openssl_binary()
    try:
        proc = subprocess.run(
            [
                openssl,
                "dgst",
                "-sha256",
                "-verify",
                str(public_key_path),
                "-signature",
                str(signature_path),
            ],
            input=payload_bytes,
            capture_output=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise SignError(f"执行 openssl 验签失败: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stdout + proc.stderr).decode("utf-8", errors="replace").strip()
        raise SignError(f"验签失败（制品/SBOM 被篡改或公钥不匹配）: {detail}")
    return {
        "verified": True,
        "signature": str(signature_path),
        "public_key": str(public_key_path),
        "artifact_sha256": payload["artifact_sha256"],
        "sbom_sha256": payload["sbom_sha256"],
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="制品 detached 签名/验签")
    sub = parser.add_subparsers(dest="command", required=True)

    sign_parser = sub.add_parser("sign", help="使用私钥签名制品")
    sign_parser.add_argument("--artifact", required=True)
    sign_parser.add_argument("--key", required=True)
    sign_parser.add_argument("--sbom", default=None)
    sign_parser.add_argument("--output", default=None)

    verify_parser = sub.add_parser("verify", help="使用公钥验签")
    verify_parser.add_argument("--artifact", required=True)
    verify_parser.add_argument("--signature", required=True)
    verify_parser.add_argument("--public-key", required=True)
    verify_parser.add_argument("--sbom", default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    artifact_path = Path(args.artifact)
    sbom_path = Path(args.sbom) if args.sbom else None
    try:
        if args.command == "sign":
            output_path = (
                Path(args.output) if args.output else Path(str(artifact_path) + ".sig")
            )
            result = sign_artifact(
                artifact_path,
                Path(args.key),
                output_path,
                sbom_path=sbom_path,
            )
        else:
            result = verify_artifact(
                artifact_path,
                Path(args.signature),
                Path(args.public_key),
                sbom_path=sbom_path,
            )
    except SignError as exc:
        print(f"{args.command} 失败：{exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
