"""订单流安全保留、归档与容量监控（BATCH-31 / M-P1-04）。

订单流是资金链路的外发通道，默认禁止 MAXLEN 盲裁：只有被**所有消费组**
确认（没有更早的未确认 PENDING 消息）的条目才允许先归档到独立 Stream，再
从订单流删除。任何消费组状态无法判定、归档写入失败都 fail-closed（不删除
原消息）。同时暴露长度、最老消息年龄、PENDING、内存水位与 Redis 驱逐策略
告警，供 ``/api/v1/trading/state`` 与 ``/metrics`` 采集。
"""

from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass
from typing import Any

log = logging.getLogger(__name__)

_ARCHIVE_FIELD = "original_id"
_XRANGE_BATCH = 500
_XDEL_BATCH = 200


class OrderStreamError(RuntimeError):
    """订单流探测/归档/裁剪失败；调用方必须保留原消息并告警。"""


@dataclass(frozen=True)
class OrderStreamPolicy:
    """订单流保留与容量告警策略（阈值均要求 >0，warn < critical）。"""

    stream: str = "trading:orders"
    archive_stream: str | None = None
    enabled: bool = True
    warn_entries: int = 100_000
    critical_entries: int = 500_000
    warn_pending: int = 1_000
    critical_pending: int = 10_000
    warn_age_seconds: float = 3600.0
    critical_age_seconds: float = 21600.0
    warn_memory_bytes: int = 256 * 1024 * 1024
    critical_memory_bytes: int = 1024 * 1024 * 1024
    warn_redis_ratio: float = 0.75
    critical_redis_ratio: float = 0.90
    sample_interval_seconds: float = 10.0
    archive_maxlen: int | None = None
    max_entries_per_run: int = 10_000
    probe_timeout_seconds: float = 1.0

    def __post_init__(self) -> None:
        stream = self.stream.strip()
        if not stream:
            raise ValueError("order stream name must not be empty")
        archive = (
            stream + ":archive" if self.archive_stream is None else self.archive_stream
        ).strip()
        if not archive:
            raise ValueError("order archive stream name must not be empty")
        if archive == stream:
            raise ValueError("order archive stream must differ from order stream")
        if self.archive_maxlen is not None and (
            isinstance(self.archive_maxlen, bool) or self.archive_maxlen < 1
        ):
            raise ValueError("archive_maxlen must be a positive int or None")
        if self.max_entries_per_run < 1:
            raise ValueError("max_entries_per_run must be >= 1")
        if not math.isfinite(self.sample_interval_seconds) or (
            self.sample_interval_seconds <= 0
        ):
            raise ValueError("sample_interval_seconds must be > 0")
        if not math.isfinite(self.probe_timeout_seconds) or (
            self.probe_timeout_seconds <= 0
        ):
            raise ValueError("probe_timeout_seconds must be > 0")
        for name, warn, critical in (
            ("entries", self.warn_entries, self.critical_entries),
            ("pending", self.warn_pending, self.critical_pending),
            ("age_seconds", self.warn_age_seconds, self.critical_age_seconds),
            ("memory_bytes", self.warn_memory_bytes, self.critical_memory_bytes),
            ("redis_ratio", self.warn_redis_ratio, self.critical_redis_ratio),
        ):
            if warn <= 0 or critical <= 0:
                raise ValueError(f"order stream {name} thresholds must be > 0")
            if warn >= critical:
                raise ValueError(
                    f"order stream {name} warn threshold must be < critical"
                )
        if self.critical_redis_ratio > 1:
            raise ValueError("critical_redis_ratio must be <= 1")
        object.__setattr__(self, "stream", stream)
        object.__setattr__(self, "archive_stream", archive)

    @property
    def archive_name(self) -> str:
        # __post_init__ 已把 archive_stream 规范化为字符串
        return str(self.archive_stream)


def _text(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if value is None:
        return ""
    return str(value)


def _text_dict(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    return {_text(key): value for key, value in raw.items()}


def _fields_dict(raw: Any) -> dict[str, str]:
    data = _text_dict(raw)
    return {key: _text(value) for key, value in data.items()}


def _parse_id(stream_id: str) -> tuple[int, int]:
    raw = _text(stream_id).strip()
    ms_text, sep, seq_text = raw.partition("-")
    if not sep:
        raise ValueError(f"invalid stream id: {raw!r}")
    try:
        return int(ms_text), int(seq_text)
    except ValueError as exc:
        raise ValueError(f"invalid stream id: {raw!r}") from exc


def _format_id(value: tuple[int, int]) -> str:
    return f"{value[0]}-{value[1]}"


def _increment_id(value: tuple[int, int]) -> str:
    return f"{value[0]}-{value[1] + 1}"


def _id_ms(stream_id: str) -> int | None:
    try:
        return _parse_id(stream_id)[0]
    except (TypeError, ValueError):
        return None


def _entry_id(entry: Any) -> str | None:
    if entry is None:
        return None
    if isinstance(entry, (list, tuple)) and entry:
        return _text(entry[0])
    if isinstance(entry, dict):
        data = _text_dict(entry)
        for key in ("id", "entry_id"):
            if key in data:
                return _text(data[key])
    return None


def _alert(code: str, level: str, message: str) -> dict[str, str]:
    return {"code": code, "level": level, "message": message}


def _worst_level(alerts: list[dict[str, str]]) -> str:
    levels = {item.get("level", "") for item in alerts}
    if "critical" in levels:
        return "critical"
    if "warning" in levels:
        return "warning"
    return "ok"


def _age_seconds(stream_id: str | None, now_ms: int) -> float | None:
    ms = _id_ms(stream_id or "")
    if ms is None:
        return None
    return max(0.0, (now_ms - ms) / 1000.0)


def _prom_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


class OrderStreamRetention:
    """订单流探测与安全裁剪；客户端懒连接，失败一律抛出 OrderStreamError。"""

    def __init__(
        self,
        policy: OrderStreamPolicy | None = None,
        *,
        redis_url: str | None = None,
        client: Any | None = None,
    ) -> None:
        self.policy = policy or OrderStreamPolicy()
        self._redis_url = redis_url or "redis://127.0.0.1:6379/0"
        self._client = client
        self._owns_client = False

    def close(self) -> None:
        client = self._client
        self._client = None
        if client is not None and self._owns_client:
            try:
                client.close()
            except Exception:
                log.exception("order stream redis client close failed")

    def _connect(self) -> Any:
        if self._client is None:
            import redis  # 可选依赖：与 OrderExecutor 一致，仅在探测/裁剪时加载

            timeout = self.policy.probe_timeout_seconds
            self._client = redis.Redis.from_url(
                self._redis_url,
                decode_responses=True,
                socket_connect_timeout=timeout,
                socket_timeout=max(2.0, timeout * 5.0),
            )
            self._owns_client = True
        return self._client

    def _policy_view(self) -> dict[str, Any]:
        policy = self.policy
        return {
            "stream": policy.stream,
            "archive_stream": policy.archive_name,
            "warn_entries": policy.warn_entries,
            "critical_entries": policy.critical_entries,
            "warn_pending": policy.warn_pending,
            "critical_pending": policy.critical_pending,
            "warn_age_seconds": policy.warn_age_seconds,
            "critical_age_seconds": policy.critical_age_seconds,
            "warn_memory_bytes": policy.warn_memory_bytes,
            "critical_memory_bytes": policy.critical_memory_bytes,
            "warn_redis_ratio": policy.warn_redis_ratio,
            "critical_redis_ratio": policy.critical_redis_ratio,
            "sample_interval_seconds": policy.sample_interval_seconds,
            "archive_maxlen": policy.archive_maxlen,
            "max_entries_per_run": policy.max_entries_per_run,
        }

    def inspect(self, *, now: float | None = None) -> dict[str, Any]:
        """采集订单流、消费组、PENDING 与内存水位快照；失败抛异常（不假绿）。"""
        client = self._connect()
        policy = self.policy
        stream = policy.stream
        archive = policy.archive_name
        alerts: list[dict[str, str]] = []
        try:
            exists = bool(int(client.exists(stream)))
            archive_length = int(client.xlen(archive))
            length = 0
            oldest_id: str | None = None
            last_id: str | None = None
            groups_raw: list[Any] = []
            if exists:
                info = _text_dict(client.xinfo_stream(stream))
                length = int(info.get("length") or 0)
                oldest_id = _entry_id(info.get("first-entry"))
                last_id = _entry_id(info.get("last-entry"))
                groups_raw = list(client.xinfo_groups(stream) or [])
            group_summaries, boundary = self._groups_and_boundary(
                client, stream, groups_raw, now
            )
            now_ms = int((now if now is not None else time.time()) * 1000)
            oldest_age = _age_seconds(oldest_id, now_ms)
            total_pending = sum(
                int(group.get("pending") or 0) for group in group_summaries
            )
            memory_bytes = self._memory_usage(client, stream, alerts)
            used_memory, maxmemory, ratio = self._redis_memory(client, alerts)
            eviction_policy = self._eviction_policy(client, alerts)
        except OrderStreamError:
            raise
        except Exception as exc:
            raise OrderStreamError(
                f"inspect order stream failed: {type(exc).__name__}: {exc}"
            ) from exc

        self._collect_capacity_alerts(
            alerts,
            length=length,
            total_pending=total_pending,
            oldest_age=oldest_age,
            memory_bytes=memory_bytes,
            redis_ratio=ratio,
        )
        if eviction_policy is not None and eviction_policy != "noeviction":
            alerts.append(
                _alert(
                    "redis_eviction_policy",
                    "critical",
                    "maxmemory-policy="
                    f"{eviction_policy!r} 可能驱逐未确认订单，必须设为 noeviction",
                )
            )
        payload: dict[str, Any] = {
            "available": True,
            "stream": stream,
            "archive_stream": archive,
            "exists": exists,
            "length": length,
            "archive_length": archive_length,
            "oldest_id": oldest_id,
            "oldest_age_seconds": oldest_age,
            "last_id": last_id,
            "groups": group_summaries,
            "total_pending": total_pending,
            "safe_trim_boundary": boundary,
            "memory_bytes": memory_bytes,
            "redis_used_memory_bytes": used_memory,
            "redis_maxmemory_bytes": maxmemory,
            "redis_memory_ratio": ratio,
            "redis_maxmemory_policy": eviction_policy,
            "alerts": alerts,
            "level": _worst_level(alerts),
            "sampled_at": now if now is not None else time.time(),
            "policy": self._policy_view(),
        }
        return payload

    def _groups_and_boundary(
        self,
        client: Any,
        stream: str,
        groups_raw: list[Any],
        now: float | None,
    ) -> tuple[list[dict[str, Any]], str | None]:
        summaries: list[dict[str, Any]] = []
        anchors: list[tuple[int, int]] = []
        now_ms = int((now if now is not None else time.time()) * 1000)
        for raw in groups_raw:
            group = _text_dict(raw)
            name = _text(group.get("name"))
            if not name:
                raise OrderStreamError("consumer group without name")
            pending = int(group.get("pending") or 0)
            last_delivered = _text(group.get("last-delivered-id") or "0-0")
            lag_raw = group.get("lag")
            lag = int(lag_raw) if lag_raw is not None else None
            oldest_pending_id: str | None = None
            oldest_pending_age: float | None = None
            if pending > 0:
                try:
                    summary = _text_dict(client.xpending(stream, name))
                except Exception as exc:
                    raise OrderStreamError(
                        f"xpending {stream}/{name} failed: {type(exc).__name__}: {exc}"
                    ) from exc
                oldest_pending_id = _text(summary.get("min"))
                if not oldest_pending_id:
                    raise OrderStreamError(
                        f"xpending {stream}/{name} returned no min id while "
                        f"pending={pending}"
                    )
                anchor_id = oldest_pending_id
                oldest_pending_age = _age_seconds(oldest_pending_id, now_ms)
            else:
                anchor_id = last_delivered
            try:
                anchor = _parse_id(anchor_id)
            except ValueError as exc:
                raise OrderStreamError(
                    f"consumer group {name!r} has invalid anchor id {anchor_id!r}"
                ) from exc
            anchors.append(anchor)
            summaries.append(
                {
                    "name": name,
                    "consumers": int(group.get("consumers") or 0),
                    "pending": pending,
                    "lag": lag,
                    "last_delivered_id": last_delivered,
                    "oldest_pending_id": oldest_pending_id,
                    "oldest_pending_age_seconds": oldest_pending_age,
                    "safe_anchor_id": anchor_id,
                }
            )
        boundary = _format_id(min(anchors)) if anchors else None
        return summaries, boundary

    @staticmethod
    def _memory_usage(
        client: Any, stream: str, alerts: list[dict[str, str]]
    ) -> int | None:
        try:
            value = client.memory_usage(stream)
            return None if value is None else int(value)
        except Exception as exc:
            alerts.append(
                _alert(
                    "stream_memory_unknown",
                    "warning",
                    f"MEMORY USAGE 不可用：{type(exc).__name__}: {exc}",
                )
            )
            return None

    @staticmethod
    def _redis_memory(
        client: Any, alerts: list[dict[str, str]]
    ) -> tuple[int | None, int | None, float | None]:
        try:
            info = _text_dict(client.info("memory"))
            used = int(info.get("used_memory") or 0)
            maxmemory = int(info.get("maxmemory") or 0)
        except Exception as exc:
            alerts.append(
                _alert(
                    "redis_memory_unknown",
                    "warning",
                    f"INFO memory 不可用：{type(exc).__name__}: {exc}",
                )
            )
            return None, None, None
        ratio = (used / maxmemory) if maxmemory > 0 else None
        return used, maxmemory, ratio

    @staticmethod
    def _eviction_policy(client: Any, alerts: list[dict[str, str]]) -> str | None:
        try:
            config = _text_dict(client.config_get("maxmemory-policy"))
            value = _text(config.get("maxmemory-policy")).strip()
        except Exception as exc:
            alerts.append(
                _alert(
                    "redis_policy_unknown",
                    "warning",
                    f"CONFIG GET maxmemory-policy 不可用：{type(exc).__name__}: {exc}",
                )
            )
            return None
        if not value:
            alerts.append(
                _alert(
                    "redis_policy_unknown",
                    "warning",
                    "CONFIG GET maxmemory-policy 返回空值",
                )
            )
            return None
        return value

    def _collect_capacity_alerts(
        self,
        alerts: list[dict[str, str]],
        *,
        length: int,
        total_pending: int,
        oldest_age: float | None,
        memory_bytes: int | None,
        redis_ratio: float | None,
    ) -> None:
        policy = self.policy
        for value, warn, critical, code in (
            (length, policy.warn_entries, policy.critical_entries, "stream_entries"),
            (
                total_pending,
                policy.warn_pending,
                policy.critical_pending,
                "stream_pending",
            ),
        ):
            if value >= critical:
                alerts.append(
                    _alert(
                        f"{code}_critical",
                        "critical",
                        f"{code}={value} >= critical({critical})",
                    )
                )
            elif value >= warn:
                alerts.append(
                    _alert(
                        f"{code}_warning",
                        "warning",
                        f"{code}={value} >= warn({warn})",
                    )
                )
        if oldest_age is not None:
            if oldest_age >= policy.critical_age_seconds:
                alerts.append(
                    _alert(
                        "stream_oldest_age_critical",
                        "critical",
                        f"oldest_age_seconds={oldest_age:.1f} >= "
                        f"critical({policy.critical_age_seconds})",
                    )
                )
            elif oldest_age >= policy.warn_age_seconds:
                alerts.append(
                    _alert(
                        "stream_oldest_age_warning",
                        "warning",
                        f"oldest_age_seconds={oldest_age:.1f} >= "
                        f"warn({policy.warn_age_seconds})",
                    )
                )
        if memory_bytes is not None:
            if memory_bytes >= policy.critical_memory_bytes:
                alerts.append(
                    _alert(
                        "stream_memory_critical",
                        "critical",
                        f"memory_bytes={memory_bytes} >= "
                        f"critical({policy.critical_memory_bytes})",
                    )
                )
            elif memory_bytes >= policy.warn_memory_bytes:
                alerts.append(
                    _alert(
                        "stream_memory_warning",
                        "warning",
                        f"memory_bytes={memory_bytes} >= "
                        f"warn({policy.warn_memory_bytes})",
                    )
                )
        if redis_ratio is not None:
            if redis_ratio >= policy.critical_redis_ratio:
                alerts.append(
                    _alert(
                        "redis_memory_ratio_critical",
                        "critical",
                        f"redis_memory_ratio={redis_ratio:.3f} >= "
                        f"critical({policy.critical_redis_ratio})",
                    )
                )
            elif redis_ratio >= policy.warn_redis_ratio:
                alerts.append(
                    _alert(
                        "redis_memory_ratio_warning",
                        "warning",
                        f"redis_memory_ratio={redis_ratio:.3f} >= "
                        f"warn({policy.warn_redis_ratio})",
                    )
                )

    def prune(self, *, dry_run: bool = False) -> dict[str, Any]:
        """归档并删除所有消费组均已确认的旧条目；任何异常不删除原消息。

        边界取所有消费组的「最早 PENDING id，若 PENDING=0 则取
        last-delivered-id」的最小值；只处理严格小于边界的条目。最后一个已
        投递条目会保守保留一轮，等待消费组继续推进 last-delivered-id。
        """
        client = self._connect()
        policy = self.policy
        stream = policy.stream
        archive = policy.archive_name
        base: dict[str, Any] = {
            "stream": stream,
            "archive_stream": archive,
            "dry_run": dry_run,
            "boundary": None,
            "candidate_entries": 0,
            "archived": 0,
            "pruned": 0,
            "skipped_reason": None,
            "truncated": False,
            "archive_length_after": None,
            "remaining_length": None,
        }
        try:
            if not int(client.exists(stream)):
                base["skipped_reason"] = "stream does not exist"
                base["remaining_length"] = 0
                base["archive_length_after"] = int(client.xlen(archive))
                return base
            groups_raw = list(client.xinfo_groups(stream) or [])
            if not groups_raw:
                base["skipped_reason"] = "no consumer groups"
                base["remaining_length"] = int(client.xlen(stream))
                base["archive_length_after"] = int(client.xlen(archive))
                return base
            summaries, boundary_text = self._groups_and_boundary(
                client, stream, groups_raw, None
            )
            base["groups"] = [
                {
                    "name": item["name"],
                    "pending": item["pending"],
                    "last_delivered_id": item["last_delivered_id"],
                    "safe_anchor_id": item["safe_anchor_id"],
                }
                for item in summaries
            ]
            base["boundary"] = boundary_text
            if boundary_text is None:
                base["skipped_reason"] = "no safe trim boundary"
                base["remaining_length"] = int(client.xlen(stream))
                base["archive_length_after"] = int(client.xlen(archive))
                return base
            boundary = _parse_id(boundary_text)
            if boundary == (0, 0):
                base["skipped_reason"] = "safe boundary is 0-0"
                base["remaining_length"] = int(client.xlen(stream))
                base["archive_length_after"] = int(client.xlen(archive))
                return base

            entries = self._collect_entries(client, stream, boundary, policy)
            base["candidate_entries"] = len(entries)
            base["truncated"] = len(entries) >= policy.max_entries_per_run
            if not entries:
                base["skipped_reason"] = "no entries older than safe boundary"
                base["remaining_length"] = int(client.xlen(stream))
                base["archive_length_after"] = int(client.xlen(archive))
                return base
            if dry_run:
                base["archived"] = 0
                base["pruned"] = 0
                base["would_archive"] = len(entries)
                base["would_prune"] = len(entries)
                base["remaining_length"] = int(client.xlen(stream))
                base["archive_length_after"] = int(client.xlen(archive))
                return base

            # 先全部归档，任何一条失败都不能进入删除阶段（fail-closed）
            archived = 0
            xadd_kwargs: dict[str, Any] = {}
            if policy.archive_maxlen is not None:
                xadd_kwargs["maxlen"] = policy.archive_maxlen
                xadd_kwargs["approximate"] = False
            try:
                for entry_id, fields in entries:
                    archive_fields = dict(fields)
                    archive_fields[_ARCHIVE_FIELD] = entry_id
                    client.xadd(archive, archive_fields, **xadd_kwargs)
                    archived += 1
            except Exception as exc:
                raise OrderStreamError(
                    f"archive order stream failed after {archived} entries "
                    f"(order stream 未删除): {type(exc).__name__}: {exc}"
                ) from exc
            base["archived"] = archived

            deleted = 0
            ids = [entry_id for entry_id, _fields in entries]
            for start in range(0, len(ids), _XDEL_BATCH):
                chunk = ids[start : start + _XDEL_BATCH]
                try:
                    deleted += int(client.xdel(stream, *chunk))
                except Exception as exc:
                    raise OrderStreamError(
                        f"xdel order stream failed after deleting {deleted} entries "
                        f"(已归档 {archived} 条): {type(exc).__name__}: {exc}"
                    ) from exc
            if deleted != len(ids):
                log.warning(
                    "order stream prune deleted %d of %d archived entries "
                    "(stream=%s, concurrent deletes possible)",
                    deleted,
                    len(ids),
                    stream,
                )
            base["pruned"] = deleted
            base["remaining_length"] = int(client.xlen(stream))
            base["archive_length_after"] = int(client.xlen(archive))
            return base
        except OrderStreamError:
            raise
        except Exception as exc:
            raise OrderStreamError(
                f"prune order stream failed: {type(exc).__name__}: {exc}"
            ) from exc

    @staticmethod
    def _collect_entries(
        client: Any,
        stream: str,
        boundary: tuple[int, int],
        policy: OrderStreamPolicy,
    ) -> list[tuple[str, dict[str, str]]]:
        entries: list[tuple[str, dict[str, str]]] = []
        start = "-"
        while len(entries) < policy.max_entries_per_run:
            remaining = policy.max_entries_per_run - len(entries)
            count = max(1, min(_XRANGE_BATCH, remaining))
            rows = list(client.xrange(stream, min=start, max="+", count=count) or [])
            if not rows:
                break
            reached_boundary = False
            for row in rows:
                if not isinstance(row, (list, tuple)) or len(row) < 2:
                    raise OrderStreamError("xrange returned malformed entry")
                entry_id = _text(row[0])
                try:
                    parsed = _parse_id(entry_id)
                except ValueError as exc:
                    raise OrderStreamError(
                        f"xrange returned invalid id {entry_id!r}"
                    ) from exc
                if parsed >= boundary:
                    reached_boundary = True
                    break
                entries.append((entry_id, _fields_dict(row[1])))
                if len(entries) >= policy.max_entries_per_run:
                    break
            if reached_boundary:
                break
            last_id = _parse_id(_text(rows[-1][0]))
            next_start = _increment_id(last_id)
            if next_start == start:
                break
            start = next_start
        return entries


def render_order_stream_metrics(snapshot: dict[str, Any] | None) -> str:
    """把订单流快照转成 Prometheus exposition；未采样/不可用只输出 up=0。"""
    if not snapshot:
        return ""
    stream = _text(snapshot.get("stream"))
    label = _prom_label(stream)
    available = bool(snapshot.get("available"))
    lines = [
        "# HELP task_trading_order_stream_up Order stream monitor availability",
        "# TYPE task_trading_order_stream_up gauge",
        f'task_trading_order_stream_up{{stream="{label}"}} {1 if available else 0}',
    ]
    if not available:
        return "\n".join(lines)

    def _gauge(name: str, help_text: str, value: Any) -> None:
        if value is None or isinstance(value, bool):
            return
        if not isinstance(value, (int, float)):
            return
        lines.append(f"# HELP {name} {help_text}")
        lines.append(f"# TYPE {name} gauge")
        lines.append(f'{name}{{stream="{label}"}} {value}')

    _gauge(
        "task_trading_order_stream_length",
        "Order stream length",
        snapshot.get("length"),
    )
    _gauge(
        "task_trading_order_stream_oldest_age_seconds",
        "Age of oldest order stream entry in seconds",
        snapshot.get("oldest_age_seconds"),
    )
    _gauge(
        "task_trading_order_stream_pending",
        "Total pending entries across consumer groups",
        snapshot.get("total_pending"),
    )
    _gauge(
        "task_trading_order_stream_memory_bytes",
        "Redis memory usage of order stream in bytes",
        snapshot.get("memory_bytes"),
    )
    _gauge(
        "task_trading_order_stream_archive_length",
        "Archive stream length",
        snapshot.get("archive_length"),
    )
    alerts = snapshot.get("alerts") or []
    if isinstance(alerts, list) and alerts:
        lines.append(
            "# HELP task_trading_order_stream_alert Active order stream alerts"
        )
        lines.append("# TYPE task_trading_order_stream_alert gauge")
        for item in sorted(
            (a for a in alerts if isinstance(a, dict)),
            key=lambda a: (_text(a.get("level")), _text(a.get("code"))),
        ):
            code = _prom_label(_text(item.get("code")))
            level = _prom_label(_text(item.get("level")))
            lines.append(
                f'task_trading_order_stream_alert{{stream="{label}",'
                f'code="{code}",level="{level}"}} 1'
            )
    return "\n".join(lines)
