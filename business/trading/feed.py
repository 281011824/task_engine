"""Redis 行情入口：Pub/Sub 热路径 + 最新快照 key 恢复。"""
from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable, Iterable

from task_engine.core.events import utc_ms_now

from .models import Tick

log = logging.getLogger(__name__)


class RedisTickFeed:
    """订阅频道拿 tick；重连后先读快照再续订，避免价格空窗。"""

    def __init__(
        self,
        *,
        redis_url: str,
        channel: str,
        snapshot_prefix: str,
        symbols: Callable[[], Iterable[str]],
        on_tick: Callable[[Tick], None],
        on_status: Callable[[str], None] | None = None,
        poll_timeout: float = 0.5,
    ) -> None:
        self._redis_url = redis_url
        self._channel = channel
        self._snapshot_prefix = snapshot_prefix
        self._symbols = symbols
        self._on_tick = on_tick
        self._on_status = on_status
        self._poll_timeout = poll_timeout
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._status = "idle"
        self._status_lock = threading.Lock()
        self.messages = 0
        self.errors = 0

    @property
    def status(self) -> str:
        with self._status_lock:
            return self._status

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._run, name="tick-feed", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(2.0)

    # ------------------------------------------------------------ 内部
    def _set_status(self, status: str) -> None:
        with self._status_lock:
            self._status = status
        if self._on_status is not None:
            self._on_status(status)

    def _run(self) -> None:
        backoff = 0.5
        while not self._stop.is_set():
            client = None
            pubsub = None
            try:
                import redis  # 可选依赖：只在启用交易热路径时加载

                client = redis.Redis.from_url(
                    self._redis_url, decode_responses=True, socket_timeout=3.0
                )
                pubsub = client.pubsub(ignore_subscribe_messages=True)
                pubsub.subscribe(self._channel)
                self._set_status("connected")
                log.info("tick feed subscribed: %s", self._channel)
                backoff = 0.5
                self._recover_snapshots(client)
                while not self._stop.is_set():
                    message = pubsub.get_message(timeout=self._poll_timeout)
                    if message is not None:
                        self._handle(message.get("data"))
            except Exception as exc:  # noqa: BLE001 — 任何 Redis/网络错误都要走重连
                self.errors += 1
                self._set_status("reconnecting")
                log.warning("tick feed error (%s); retry in %.1fs", exc, backoff)
                self._stop.wait(backoff)
                backoff = min(backoff * 2, 5.0)
            finally:
                try:
                    if pubsub is not None:
                        pubsub.close()
                    if client is not None:
                        client.close()
                except Exception:
                    log.debug("close redis feed resources failed", exc_info=True)

    def _recover_snapshots(self, client) -> None:
        for symbol in self._symbols():
            try:
                raw = client.get(f"{self._snapshot_prefix}{symbol}")
            except Exception as exc:  # noqa: BLE001 — 单个快照失败不影响其他 symbol
                log.warning("snapshot read failed for %s: %s", symbol, exc)
                continue
            if raw:
                self._handle(raw, source="snapshot")

    def _handle(self, raw, source: str = "live") -> None:
        try:
            data = json.loads(raw)
            symbol = str(data.get("symbol") or data.get("s") or "").strip()
            price = data.get("price", data.get("last_price", data.get("last")))
            if not symbol or price is None:
                raise ValueError("missing symbol/price")
            price = float(price)
            if price <= 0:
                raise ValueError(f"bad price {price}")
            tick = Tick(
                symbol=symbol,
                price=price,
                ts_engine=data.get("ts_engine") or utc_ms_now(),
                ts_exchange=data.get("ts_exchange") or data.get("ts"),
                source=source,
            )
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self.errors += 1
            if self.errors <= 5 or self.errors % 100 == 0:
                log.warning("bad tick payload #%d: %s", self.errors, exc)
            return
        self.messages += 1
        self._on_tick(tick)
