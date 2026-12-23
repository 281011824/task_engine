"""交易业务的 HTTP 入口：规则 CRUD、刹车、tick/订单 SSE。

所有路径都通过 RouteRegistry 挂载，核心层不感知这些业务语义。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qs, urlparse

from task_engine.core.events import EventBus
from task_engine.network.http import sse

from .runtime import TradingRuntime

TICK_TOPIC = "market.ticks"
ORDER_TOPIC = "trading.orders"


def _query(handler) -> dict[str, list[str]]:
    return parse_qs(urlparse(handler.path).query, keep_blank_values=True)


def _first(query: dict[str, list[str]], name: str) -> str:
    values = query.get(name) or [""]
    return values[0].strip()


def register_routes(
    routes,
    *,
    get_runtime: Callable[[], TradingRuntime | None],
    bus: EventBus,
    stop_event,
) -> None:
    routes.add(
        "GET", "/api/v1/stream/ticks", lambda h, _p: _stream_ticks(h, bus, stop_event)
    )
    routes.add(
        "GET", "/api/v1/stream/orders", lambda h, _p: _stream_orders(h, bus, stop_event)
    )
    routes.add("GET", "/api/v1/trading/state", lambda h, _p: _state(h, get_runtime()))
    routes.add(
        "GET", "/api/v1/trading/rules", lambda h, _p: _list_rules(h, get_runtime())
    )
    routes.add(
        "POST", "/api/v1/trading/rules", lambda h, _p: _add_rule(h, get_runtime())
    )
    routes.add("POST", "/api/v1/trading/halt", lambda h, _p: _halt(h, get_runtime()))
    routes.add(
        "POST", "/api/v1/trading/resume", lambda h, _p: _resume(h, get_runtime())
    )
    routes.add("POST", "/api/v1/trading/rearm", lambda h, _p: _rearm(h, get_runtime()))
    routes.add(
        "DELETE",
        "/api/v1/trading/rules",
        lambda h, p: _delete_rule(h, get_runtime(), p),
    )


def _runtime_or_error(handler, runtime: TradingRuntime | None) -> TradingRuntime | None:
    if runtime is None:
        handler._send_json(503, {"error": "trading extension is not started"})
        return None
    return runtime


def _state(handler, runtime: TradingRuntime | None) -> None:
    runtime = _runtime_or_error(handler, runtime)
    if runtime is not None:
        handler._send_json(200, runtime.state())


def _list_rules(handler, runtime: TradingRuntime | None) -> None:
    runtime = _runtime_or_error(handler, runtime)
    if runtime is None:
        return
    rules = runtime.list_rules()
    handler._send_json(200, {"rules": rules, "count": len(rules)})


def _add_rule(handler, runtime: TradingRuntime | None) -> None:
    runtime = _runtime_or_error(handler, runtime)
    if runtime is None:
        return
    ok, payload = handler._read_json()
    if not ok:
        handler._send_json(400, payload)
        return
    try:
        rule = runtime.add_rule(payload)
    except (TypeError, ValueError) as exc:
        handler._send_json(400, {"error": "bad rule", "detail": str(exc)})
        return
    handler._send_json(201, {"rule": rule.to_dict()})


def _delete_rule(handler, runtime: TradingRuntime | None, path: str) -> None:
    runtime = _runtime_or_error(handler, runtime)
    if runtime is None:
        return
    prefix = "/api/v1/trading/rules/"
    rule_id = path[len(prefix) :] if path.startswith(prefix) else ""
    if not rule_id:
        handler._send_json(400, {"error": "rule id required"})
        return
    if not runtime.delete_rule(rule_id):
        handler._send_json(404, {"error": "rule not found", "rule_id": rule_id})
        return
    handler._send_json(200, {"deleted": True, "rule_id": rule_id})


def _halt(handler, runtime: TradingRuntime | None) -> None:
    runtime = _runtime_or_error(handler, runtime)
    if runtime is None:
        return
    ok, payload = handler._read_json_optional()
    if not ok:
        handler._send_json(400, payload)
        return
    runtime.halt(str(payload.get("reason") or "operator halt")[:200])
    handler._send_json(200, runtime.state())


def _resume(handler, runtime: TradingRuntime | None) -> None:
    runtime = _runtime_or_error(handler, runtime)
    if runtime is None:
        return
    runtime.resume()
    handler._send_json(200, runtime.state())


def _rearm(handler, runtime: TradingRuntime | None) -> None:
    """运维显式复位触发过的规则：body `{"rule_id": "..."}`。"""
    runtime = _runtime_or_error(handler, runtime)
    if runtime is None:
        return
    ok, payload = handler._read_json()
    if not ok:
        handler._send_json(400, payload)
        return
    rule_id = str(payload.get("rule_id") or "").strip()
    if not rule_id:
        handler._send_json(400, {"error": "rule_id required"})
        return
    rule = runtime.rearm_rule(rule_id)
    if rule is None:
        handler._send_json(404, {"error": "rule not found", "rule_id": rule_id})
        return
    handler._send_json(200, {"rearmed": True, "rule": rule})


# ---------------------------------------------------------------- SSE
def _stream_ticks(handler, bus: EventBus, stop_event) -> None:
    query = _query(handler)
    symbols = {
        item.strip()
        for raw in query.get("symbols", [])
        for item in raw.split(",")
        if item.strip()
    }
    if not symbols:
        handler._send_json(
            400,
            {
                "error": "need 'symbols' (comma separated)",
                "example": "?symbols=AAA,BBB",
            },
        )
        return
    subscription = bus.subscribe(TICK_TOPIC, conflate_key="symbol", latest=True)
    if subscription is None:
        handler._send_json(
            429, {"error": "too many tick subscribers", "retry_after": 1}
        )
        return
    if not sse.start(handler):
        subscription.close()
        return
    idle = 0.0
    try:
        while not stop_event.is_set():
            batch = subscription.poll(1.0)
            if batch.gaps:
                gap = batch.gaps[0]
                if not sse.send(
                    handler,
                    "gap",
                    {
                        "from_seq": gap.from_seq,
                        "to_seq": gap.to_seq,
                    },
                    gap.to_seq,
                ):
                    return
            sent = False
            for event in batch.events:
                symbol = str(event.payload.get("symbol", ""))
                if symbol not in symbols:
                    continue
                data = {
                    **event.payload,
                    "seq": event.seq,
                    "kind": "tick",
                    "dropped": batch.dropped.get(symbol, 0),
                }
                if not sse.send(handler, "tick", data, event.seq):
                    return
                sent = True
            if sent:
                idle = 0.0
                continue
            idle += 1.0
            if idle >= 15.0:
                if not sse.ping(handler):
                    return
                idle = 0.0
    finally:
        subscription.close()


def _stream_orders(handler, bus: EventBus, stop_event) -> None:
    query = _query(handler)
    client_id = _first(query, "client_id")
    if not client_id:
        handler._send_json(400, {"error": "need 'client_id'"})
        return
    raw_last = _first(query, "last_event_id") or handler.headers.get("Last-Event-ID")
    last_event_id = None
    if raw_last:
        try:
            last_event_id = int(raw_last)
        except ValueError:
            handler._send_json(400, {"error": "bad last_event_id", "value": raw_last})
            return
    subscription = bus.subscribe(ORDER_TOPIC, last_event_id=last_event_id)
    if subscription is None:
        handler._send_json(
            429, {"error": "too many order subscribers", "retry_after": 1}
        )
        return
    if not sse.start(handler):
        subscription.close()
        return
    idle = 0.0
    try:
        while not stop_event.is_set():
            batch = subscription.poll(1.0)
            for gap in batch.gaps:
                if not sse.send(
                    handler,
                    "gap",
                    {
                        "client_id": client_id,
                        "from_seq": gap.from_seq,
                        "to_seq": gap.to_seq,
                        "seq": gap.to_seq,
                    },
                    gap.to_seq,
                ):
                    return
            sent = False
            for event in batch.events:
                payload: dict[str, Any] = event.payload
                if payload.get("account") != client_id:
                    continue
                data = {**payload, "seq": event.seq, "kind": "order"}
                if not sse.send(handler, "order", data, event.seq):
                    return
                sent = True
            if sent:
                idle = 0.0
                continue
            idle += 1.0
            if idle >= 15.0:
                if not sse.ping(handler):
                    return
                idle = 0.0
    finally:
        subscription.close()
