"""架构守护：core/ 与 network/ 不得出现业务标识或反向依赖业务包。"""

from __future__ import annotations

from pathlib import Path

_PKG = Path(__file__).resolve().parents[1]
_INFRA_DIRS = (_PKG / "core", _PKG / "network")
_RUN = _PKG / "run.py"

# 只列出足够具体、不会误伤通用英文词（如 order/ordering）的业务标识
_BUSINESS_TOKENS = (
    "stop_loss",
    "take_profit",
    "trailing_stop",
    "TradingRuntime",
    "market.ticks",
    "trading.orders",
    "client_order_id",
    "trading_runtime",
    "trading_state",
    "publish_tick",
    "publish_order",
    "md:last:",
    "600519",
    "broker",
    "止盈",
    "止损",
    "行情",
    "订单",
)


def test_infrastructure_contains_no_business_tokens() -> None:
    files = [path for d in _INFRA_DIRS for path in d.rglob("*.py")]
    assert files, "core/network 目录为空"
    violations = []
    for path in files:
        text = path.read_text(encoding="utf-8")
        for token in _BUSINESS_TOKENS:
            if token in text:
                violations.append(f"{path.relative_to(_PKG)} -> {token}")
    assert not violations, "core/network 出现业务硬编码:\n" + "\n".join(violations)


def test_infrastructure_does_not_import_business_layer() -> None:
    for d in _INFRA_DIRS:
        for path in d.rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            assert "task_engine.business" not in text, f"{path} 反向依赖业务层"


def test_launcher_has_no_business_tokens() -> None:
    text = _RUN.read_text(encoding="utf-8")
    for token in _BUSINESS_TOKENS:
        assert token not in text, f"run.py 出现业务硬编码: {token}"
