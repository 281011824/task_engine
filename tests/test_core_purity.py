"""架构守护：核心层不得出现具体业务标识或反向依赖业务包。"""

from __future__ import annotations

from pathlib import Path

_PKG = Path(__file__).resolve().parents[1]
_CORE = _PKG / "core"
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


def test_core_contains_no_business_tokens() -> None:
    files = list(_CORE.rglob("*.py"))
    assert files, "core 目录为空"
    violations = []
    for path in files:
        text = path.read_text(encoding="utf-8")
        for token in _BUSINESS_TOKENS:
            if token in text:
                violations.append(f"{path.relative_to(_PKG)} -> {token}")
    assert not violations, "core 出现业务硬编码:\n" + "\n".join(violations)


def test_core_does_not_import_business_layer() -> None:
    for path in _CORE.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "task_engine.business" not in text, f"{path} 反向依赖业务层"


def test_launcher_has_no_business_tokens() -> None:
    text = _RUN.read_text(encoding="utf-8")
    for token in _BUSINESS_TOKENS:
        assert token not in text, f"run.py 出现业务硬编码: {token}"
