"""审计留存：按月归档 + 只读封存（WORM 的本地模拟）+ 异地副本校验。

为什么不直接在台账里删老数据：审计的价值在于「事后仍能复算」。所以先把
事件导出成按月 NDJSON 文件（一次写成、之后只读），再把台账里已归档的行裁掉，
并把链起点固定到归档链尾 —— 台账与归档合起来仍是一条可复算的哈希链。

WORM：真实部署应放对象锁/合规桶（不可覆盖、不可删除、保留期锁定）。本地用
``chmod 0444`` + 尽力 ``chattr +i`` 模拟，真正的防篡改证据是每份文件的 sha256
与逐行哈希链 —— 即使有人改了文件（或有权限绕过只读），``verify()`` 也会失败。

诚实边界：``index.json`` 是清单本身，必须可更新（新增月份），因此它不在 WORM
保护范围内；对抗「改文件 + 改清单」需要把清单哈希同步进独立证据清单（演练脚本
与 ``task_io_logs/drill/manifest.json`` 就是这么做的）。
"""

from __future__ import annotations

import calendar
import hashlib
import json
import logging
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Final

from task_engine.core.security.audit import GENESIS_HASH, AuditLog, hash_event

logger = logging.getLogger(__name__)

SCHEMA_VERSION: Final = 1
INDEX_NAME: Final = "index.json"


def _month_key(ts: float) -> str:
    """UTC 月份 → 归档文件名（按月分片，跨月不混写）。"""
    broken = time.gmtime(float(ts))
    return f"audit-{broken.tm_year:04d}{broken.tm_mon:02d}.jsonl"


def month_start(ts: float | None = None) -> float:
    """当月起点（UTC）；归档边界默认取它，保证只封存已经走完的月份。"""
    broken = time.gmtime(time.time() if ts is None else float(ts))
    return float(calendar.timegm((broken.tm_year, broken.tm_mon, 1, 0, 0, 0, 0, 0, 0)))


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class AuditArchive:
    """按月归档的审计留存目录；``verify()`` 可离线跨文件复算哈希链。"""

    def __init__(self, directory: str | Path, *, immutable: bool = True) -> None:
        self._dir = Path(directory).expanduser().resolve()
        self._dir.mkdir(parents=True, exist_ok=True)
        self._immutable = immutable

    # ------------------------------------------------------------- 目录
    @property
    def directory(self) -> Path:
        return self._dir

    @property
    def files(self) -> list[Path]:
        return sorted(self._dir.glob("audit-*.jsonl"))

    def _index_path(self) -> Path:
        return self._dir / INDEX_NAME

    def _read_index(self) -> dict[str, Any]:
        path = self._index_path()
        if not path.exists():
            return {"schema": SCHEMA_VERSION, "updated_at": None, "files": {}}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"archive index {path} is not valid JSON: {exc}") from exc
        if data.get("schema") != SCHEMA_VERSION:
            raise ValueError(
                f"archive index schema {data.get('schema')!r} != {SCHEMA_VERSION}"
            )
        return data

    def _write_index(self, index: dict[str, Any], now: float | None) -> None:
        index["schema"] = SCHEMA_VERSION
        index["updated_at"] = time.time() if now is None else float(now)
        body = json.dumps(index, ensure_ascii=False, sort_keys=True, indent=2)
        tmp = self._index_path().with_suffix(".tmp")
        tmp.write_text(body + "\n", encoding="utf-8")
        os.replace(tmp, self._index_path())

    def _seal(self, path: Path) -> str:
        """把归档文件设为只读；返回实际生效的封存方式（写进清单）。"""
        mode = "chmod"
        if not self._immutable:
            return "none"
        path.chmod(0o444)
        try:
            result = subprocess.run(
                ["chattr", "+i", str(path)],
                capture_output=True,
                check=False,
                timeout=5,
            )
            if result.returncode == 0:
                mode = "chmod+chattr"
            else:
                logger.debug(
                    "chattr +i unavailable for %s: %s",
                    path,
                    result.stderr.decode("utf-8", "replace").strip(),
                )
        except (OSError, subprocess.SubprocessError) as exc:
            logger.debug("chattr +i failed for %s: %s", path, exc)
        return mode

    # ------------------------------------------------------------- 归档
    def archive(
        self,
        log: AuditLog,
        *,
        until_ts: float | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """把 ``ts < until_ts`` 的事件写成按月的只读文件。

        默认边界是「当月起点」，即只封存已经走完的月份；封存后的文件不允许再
        追加（回溯写入历史时间戳会直接失败，而不是悄悄改写 WORM 文件）。
        """
        boundary = month_start(now) if until_ts is None else float(until_ts)
        rows = log.rows_before(boundary)
        index = self._read_index()
        entries: dict[str, dict[str, Any]] = index.setdefault("files", {})
        groups: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            groups.setdefault(_month_key(row["ts"]), []).append(row)

        written: list[str] = []
        for name in sorted(groups):
            group = groups[name]
            sealed = entries.get(name)
            last_seq = int(group[-1]["seq"])
            if sealed is not None:
                if last_seq <= int(sealed["last_seq"]):
                    continue  # 已经封存过，幂等跳过
                raise RuntimeError(
                    f"archive file {name} is sealed at seq {sealed['last_seq']}; "
                    f"refusing to append back-dated seq {last_seq}"
                )
            body = "".join(
                json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n"
                for row in group
            ).encode("utf-8")
            path = self._dir / name
            tmp = path.with_suffix(".tmp")
            tmp.write_bytes(body)
            os.replace(tmp, path)
            mode = self._seal(path)
            entries[name] = {
                "records": len(group),
                "first_seq": int(group[0]["seq"]),
                "last_seq": last_seq,
                "first_prev_hash": str(group[0]["prev_hash"]),
                "last_hash": str(group[-1]["hash"]),
                "sha256": _sha256(body),
                "bytes": len(body),
                "sealed_at": time.time() if now is None else float(now),
                "immutable": mode,
            }
            written.append(name)

        if written:
            self._write_index(index, now)
        ordered = [entries[name] for name in sorted(entries)]
        return {
            "dir": str(self._dir),
            "boundary_ts": boundary,
            "written": written,
            "files": len(entries),
            "records": sum(int(entry["records"]) for entry in ordered),
            "last_seq": int(ordered[-1]["last_seq"]) if ordered else 0,
            "last_hash": str(ordered[-1]["last_hash"]) if ordered else GENESIS_HASH,
        }

    # ------------------------------------------------------------- 校验
    def verify(self, *, anchor_hash: str = GENESIS_HASH) -> dict[str, Any]:
        """跨文件复算哈希链；返回是否完整、首个损坏位置与原因。"""
        try:
            index = self._read_index()
        except ValueError as exc:
            return {
                "ok": False,
                "files": 0,
                "records": 0,
                "first_bad": None,
                "reason": str(exc),
            }
        entries = index.get("files") or {}
        on_disk = {path.name for path in self.files}
        unexpected = sorted(on_disk - set(entries))
        if unexpected:
            return {
                "ok": False,
                "files": len(entries),
                "records": 0,
                "first_bad": unexpected[0],
                "reason": f"unexpected archive file(s): {', '.join(unexpected)}",
            }
        missing = sorted(set(entries) - on_disk)
        if missing:
            return {
                "ok": False,
                "files": len(entries),
                "records": 0,
                "first_bad": missing[0],
                "reason": f"missing archive file(s): {', '.join(missing)}",
            }

        expected_prev = anchor_hash
        records = 0
        for name in sorted(entries):
            entry = entries[name]
            body = (self._dir / name).read_bytes()
            if _sha256(body) != str(entry["sha256"]):
                return {
                    "ok": False,
                    "files": len(entries),
                    "records": records,
                    "first_bad": name,
                    "reason": "sha256 mismatch (file was modified after sealing)",
                }
            for line in body.decode("utf-8").splitlines():
                row = json.loads(line)
                if str(row["prev_hash"]) != expected_prev:
                    return {
                        "ok": False,
                        "files": len(entries),
                        "records": records,
                        "first_bad": f"{name}#{row['seq']}",
                        "reason": "prev_hash does not link to the previous record",
                    }
                digest = hash_event(
                    ts=float(row["ts"]),
                    actor=str(row["actor"]),
                    roles=str(row["roles"]),
                    action=str(row["action"]),
                    target=str(row["target"]),
                    outcome=str(row["outcome"]),
                    detail_json=str(row["detail_json"]),
                    prev_hash=expected_prev,
                )
                if digest != str(row["hash"]):
                    return {
                        "ok": False,
                        "files": len(entries),
                        "records": records,
                        "first_bad": f"{name}#{row['seq']}",
                        "reason": "record hash mismatch",
                    }
                expected_prev = digest
                records += 1
        return {
            "ok": True,
            "files": len(entries),
            "records": records,
            "first_bad": None,
            "reason": None,
        }

    # ------------------------------------------------------------- 异地留存
    def replicate(
        self, destination: str | Path, *, now: float | None = None
    ) -> dict[str, Any]:
        """把归档目录整体复制到独立目录/主机，并对副本独立复算校验。"""
        dest = Path(destination).expanduser().resolve()
        dest.mkdir(parents=True, exist_ok=True)
        index = self._read_index()
        names = sorted((index.get("files") or {}).keys())
        hashes: dict[str, str] = {}
        for name in [*names, INDEX_NAME]:
            source = self._dir / name
            if not source.exists():
                raise FileNotFoundError(f"archive file missing: {source}")
            target = dest / name
            shutil.copy2(source, target)
            hashes[name] = _sha256(target.read_bytes())
            target.chmod(0o444)
        replica = AuditArchive(dest, immutable=False)
        report = replica.verify()
        report.update(
            {
                "dir": str(dest),
                "sha256": hashes,
                "replicated_at": time.time() if now is None else float(now),
            }
        )
        return report

    # ------------------------------------------------------------- 汇总
    def stats(self) -> dict[str, Any]:
        index = self._read_index()
        entries = index.get("files") or {}
        return {
            "dir": str(self._dir),
            "files": len(entries),
            "records": sum(int(entry["records"]) for entry in entries.values()),
            "immutable_modes": sorted(
                {str(entry.get("immutable")) for entry in entries.values()}
            ),
            "index_sha256": _sha256(self._index_path().read_bytes())
            if self._index_path().exists()
            else None,
            "updated_at": index.get("updated_at"),
        }


# ---------------------------------------------------------------- 纠删码冗余
class ErasureStore:
    """归档文件的 XOR 纠删码存储：k 份数据分片 + 1 份校验分片（RAID-5 式）。

    为什么不用整份副本：整份副本的冗余开销是 100%，而 k=4 时只多 25% 空间，
    却能容忍任意**一片**丢失或损坏；超过一片丢失必须显式报错（不假装可恢复）。
    校验分片 = 各数据分片按字节异或，因此任一单片都可由其余分片异或还原。
    """

    MANIFEST: Final = "shards.json"

    def __init__(self, directory: str | Path, *, data_shards: int = 4) -> None:
        if isinstance(data_shards, bool) or not isinstance(data_shards, int):
            raise ValueError(f"data_shards must be an int, got {data_shards!r}")
        if data_shards < 2:
            raise ValueError(f"data_shards must be >= 2, got {data_shards}")
        self._dir = Path(directory).expanduser().resolve()
        self._dir.mkdir(parents=True, exist_ok=True)
        self._k = data_shards

    @property
    def directory(self) -> Path:
        return self._dir

    def _manifest_path(self) -> Path:
        return self._dir / self.MANIFEST

    def _read_manifest(self) -> dict[str, Any]:
        path = self._manifest_path()
        if not path.exists():
            return {"schema": SCHEMA_VERSION, "data_shards": self._k, "files": {}}
        return json.loads(path.read_text(encoding="utf-8"))

    def _write_manifest(self, manifest: dict[str, Any]) -> None:
        manifest["schema"] = SCHEMA_VERSION
        manifest["data_shards"] = self._k
        tmp = self._manifest_path().with_suffix(".tmp")
        tmp.write_text(
            json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp, self._manifest_path())

    def _shard_path(self, name: str, index: int | str) -> Path:
        suffix = "p" if index == "p" else f"d{index}"
        return self._dir / f"{name}.{suffix}"

    def _shard_indexes(self) -> list[int | str]:
        return [*range(self._k), "p"]

    @staticmethod
    def _xor(acc: int, chunk: bytes) -> int:
        return acc ^ int.from_bytes(chunk, "big")

    def seal(self, source: str | Path) -> dict[str, Any]:
        """把归档文件 ``source`` 切成 k+1 片写入本目录（分片同样只读）。"""
        path = Path(source)
        if not path.is_file():
            raise FileNotFoundError(f"archive file not found: {path}")
        name = path.name
        body = path.read_bytes()
        shard_len = -(-len(body) // self._k)  # 向上取整
        padded = body.ljust(shard_len * self._k, b"\x00")
        chunks = [padded[i * shard_len : (i + 1) * shard_len] for i in range(self._k)]
        parity = 0
        for chunk in chunks:
            parity = self._xor(parity, chunk)
        hashes: dict[str, str] = {}
        for index, chunk in enumerate(chunks):
            path = self._shard_path(name, index)
            path.write_bytes(chunk)
            path.chmod(0o444)
            hashes[str(index)] = _sha256(chunk)
        parity_bytes = parity.to_bytes(shard_len, "big")
        parity_path = self._shard_path(name, "p")
        parity_path.write_bytes(parity_bytes)
        parity_path.chmod(0o444)
        hashes["p"] = _sha256(parity_bytes)

        manifest = self._read_manifest()
        manifest.setdefault("files", {})[name] = {
            "length": len(body),
            "shard_len": shard_len,
            "data_shards": self._k,
            "sha256": _sha256(body),
            "shards": hashes,
        }
        self._write_manifest(manifest)
        return manifest["files"][name]

    def verify(self) -> dict[str, Any]:
        """检查每份归档的分片是否齐全且未损坏；报告不可恢复项。"""
        manifest = self._read_manifest()
        bad: list[str] = []
        degraded: list[str] = []
        unrecoverable: list[str] = []
        for name, entry in sorted((manifest.get("files") or {}).items()):
            missing = 0
            for index in self._shard_indexes():
                path = self._shard_path(name, index)
                expected = str(entry["shards"][str(index)])
                if not path.exists():
                    missing += 1
                    bad.append(f"{name}.{index}: missing")
                    continue
                if _sha256(path.read_bytes()) != expected:
                    missing += 1
                    bad.append(f"{name}.{index}: hash mismatch")
            if missing == 1:
                degraded.append(name)
            elif missing > 1:
                unrecoverable.append(name)
        return {
            "ok": not bad,
            "files": len(manifest.get("files") or {}),
            "bad_shards": bad,
            "degraded": degraded,
            "unrecoverable": unrecoverable,
        }

    def _gather(self, name: str, entry: dict[str, Any]) -> dict[int | str, bytes]:
        present: dict[int | str, bytes] = {}
        shard_len = int(entry["shard_len"])
        for index in self._shard_indexes():
            path = self._shard_path(name, index)
            if not path.exists():
                continue
            data = path.read_bytes()
            if len(data) != shard_len:
                continue
            if _sha256(data) != str(entry["shards"][str(index)]):
                continue
            present[index] = data
        return present

    def recover(self, name: str) -> bytes:
        """用现存分片还原归档文件原始字节（单片丢失/损坏可恢复，多片丢失报错）。"""
        manifest = self._read_manifest()
        files = manifest.get("files") or {}
        if name not in files:
            raise KeyError(f"{name} is not protected by this store")
        entry = files[name]
        shard_len = int(entry["shard_len"])
        present = self._gather(name, entry)
        lost = [index for index in self._shard_indexes() if index not in present]
        if len(lost) > 1:
            raise RuntimeError(
                f"{name}: {len(lost)} shards lost ({lost}); XOR 4+1 cannot recover"
            )
        if lost:
            acc = 0
            for chunk in present.values():
                acc = self._xor(acc, chunk)
            present[lost[0]] = acc.to_bytes(shard_len, "big")
        body = b"".join(present[index] for index in range(self._k))[
            : int(entry["length"])
        ]
        if _sha256(body) != str(entry["sha256"]):
            raise RuntimeError(
                f"{name}: recovered bytes do not match the sealed sha256"
            )
        return body

    def repair(self, name: str) -> dict[str, Any]:
        """用可恢复的分片重写丢失/损坏的分片，使冗余恢复完整。"""
        manifest = self._read_manifest()
        entry = (manifest.get("files") or {})[name]
        body = self.recover(name)
        shard_len = int(entry["shard_len"])
        padded = body.ljust(shard_len * self._k, b"\x00")
        chunks = [padded[i * shard_len : (i + 1) * shard_len] for i in range(self._k)]
        parity = 0
        for chunk in chunks:
            parity = self._xor(parity, chunk)
        repaired: list[str] = []
        for index, chunk in enumerate(chunks):
            path = self._shard_path(name, index)
            if not path.exists() or _sha256(path.read_bytes()) != str(
                entry["shards"][str(index)]
            ):
                if path.exists():
                    path.chmod(0o644)
                path.write_bytes(chunk)
                path.chmod(0o444)
                repaired.append(str(index))
        parity_path = self._shard_path(name, "p")
        parity_bytes = parity.to_bytes(shard_len, "big")
        if not parity_path.exists() or _sha256(parity_path.read_bytes()) != str(
            entry["shards"]["p"]
        ):
            if parity_path.exists():
                parity_path.chmod(0o644)
            parity_path.write_bytes(parity_bytes)
            parity_path.chmod(0o444)
            repaired.append("p")
        return {"name": name, "repaired": repaired, "verify": self.verify()}

    def stats(self) -> dict[str, Any]:
        manifest = self._read_manifest()
        files = manifest.get("files") or {}
        logical = sum(int(entry["length"]) for entry in files.values())
        physical = sum(
            len(entry["shards"]) * int(entry["shard_len"]) for entry in files.values()
        )
        return {
            "dir": str(self._dir),
            "files": len(files),
            "data_shards": self._k,
            "parity_shards": 1,
            "logical_bytes": logical,
            "physical_bytes": physical,
            "overhead_ratio": round(physical / logical, 4) if logical else 0.0,
            "full_copy_ratio": 2.0,
        }
