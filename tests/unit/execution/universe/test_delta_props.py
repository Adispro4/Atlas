# Feature: universe-live-execution-path
# Tasks 5.6-5.9: Property tests for _DeltaComputationEngine (P1, P2, P3, P18)
"""Hypothesis property tests for ``_DeltaComputationEngine.compute(, rates={})``.

P1:  Signed delta correctness — current + signed_delta == floor(weight*equity/price).
P2:  Sell-before-buy ordering.
P3:  Decimal money path isolation.
P18: Full exit delta for dropped symbols.

All use ``@settings(max_examples=200)``.

Requirements traced: Req 7.1-7.5.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime
from decimal import Decimal

from hypothesis import given, settings
from hypothesis import strategies as st
from hypothesis.strategies import composite

from src.execution.orders.execution import VirtualPosition
from src.execution.universe.universe_scheduler import _DeltaComputationEngine
from src.strategy.models import PortfolioTarget


# ── Hypothesis Composite Strategies ──────────────────────────────────────────


_SYMBOLS: list[str] = [
    "AAPL",
    "MSFT",
    "GOOG",
    "AMZN",
    "TSLA",
    "META",
    "NVDA",
    "JPM",
    "V",
    "JNJ",
]


def _make_position(
    symbol: str,
    quantity: Decimal,
    avg_entry: Decimal = Decimal("100"),
) -> VirtualPosition:
    """Build a minimal VirtualPosition for test fixtures."""
    now = datetime.now(UTC)
    side: str
    if quantity > 0:
        side = "LONG"
    elif quantity < 0:
        side = "SHORT"
    else:
        side = "FLAT"
    return VirtualPosition(
        strategy_name="test_univ",
        symbol=symbol,
        side=side,
        quantity=quantity,
        avg_entry_price=avg_entry,
        entry_time=now,
        last_update_time=now,
        perm_id=None,
        unrealized_pnl=Decimal("0"),
        realized_pnl=Decimal("0"),
    )


@composite
def valid_portfolio_targets(draw: st.DrawFn) -> tuple[PortfolioTarget, dict[str, float], Decimal]:
    """Generate a valid PortfolioTarget with snapshot prices and equity.

    Returns (portfolio_target, snapshot_prices, portfolio_equity).
    """
    n = draw(st.integers(min_value=1, max_value=min(10, len(_SYMBOLS))))
    symbols = _SYMBOLS[:n]

    # Generate raw weights and normalize so sum <= 1.0.
    raw_weights = draw(
        st.lists(
            st.floats(min_value=0.01, max_value=1.0, allow_nan=False, allow_infinity=False),
            min_size=n,
            max_size=n,
        )
    )
    total = sum(raw_weights)
    if total > 1.0:
        raw_weights = [w / total for w in raw_weights]

    positions = dict(zip(symbols, raw_weights, strict=True))

    # Snapshot prices — valid positive floats.
    prices = {}
    for sym in symbols:
        prices[sym] = draw(st.floats(min_value=1.0, max_value=10000.0, allow_nan=False, allow_infinity=False))

    equity = Decimal(str(draw(st.integers(min_value=1000, max_value=1_000_000))))

    target = PortfolioTarget(positions=positions, confidence=0.9, metadata={})
    return target, prices, equity


# ── Property 1: Signed delta correctness ─────────────────────────────────────


@settings(max_examples=200)
@given(data=valid_portfolio_targets())
def test_prop_1_signed_delta_correctness(data: tuple[PortfolioTarget, dict[str, float], Decimal]) -> None:
    """For every symbol, current + signed_delta == floor(weight * equity / price)."""
    target, prices, equity = data

    result = _DeltaComputationEngine.compute(target, prices, equity, {}, "prop1", rates={})

    # Build a map of signed deltas from the result.
    deltas: dict[str, Decimal] = {}
    for order in result:
        signed = order.quantity if order.action == "BUY" else -order.quantity
        deltas[order.symbol] = signed

    for symbol, weight in target.positions.items():
        if symbol not in prices:
            continue
        price = prices[symbol]
        expected_target = Decimal(str(math.floor(Decimal(str(weight)) * equity / Decimal(str(price)))))
        current = Decimal("0")
        signed_delta = deltas.get(symbol, Decimal("0"))
        actual = current + signed_delta

        assert actual == expected_target, (
            f"{symbol}: current({current}) + delta({signed_delta}) = {actual}, "
            f"expected floor(({weight} * {equity}) / {price}) = {expected_target}"
        )


# ── Property 2: Sell-before-buy ordering ─────────────────────────────────────


@settings(max_examples=200)
@given(data=valid_portfolio_targets())
def test_prop_2_sell_before_buy_ordering(data: tuple[PortfolioTarget, dict[str, float], Decimal]) -> None:
    """All SELL entries precede all BUY entries in the result list."""
    target, prices, equity = data

    # Create some existing positions to generate both BUYs and SELLs.
    current: dict[str, VirtualPosition] = {}
    for i, sym in enumerate(target.positions):
        if i % 2 == 0:
            # Give an existing position larger than target to produce a SELL.
            current[sym] = _make_position(sym, equity)

    result = _DeltaComputationEngine.compute(target, prices, equity, current, "prop2", rates={})

    if not result:
        return

    actions = [o.action for o in result]
    seen_buy = False
    for action in actions:
        if action == "BUY":
            seen_buy = True
        elif action == "SELL" and seen_buy:
            raise AssertionError(f"SELL found after BUY in order list: {actions}")


# ── Property 3: Decimal money path isolation ─────────────────────────────────


@settings(max_examples=200)
@given(data=valid_portfolio_targets())
def test_prop_3_decimal_isolation(data: tuple[PortfolioTarget, dict[str, float], Decimal]) -> None:
    """All quantity and limit_price on every _DeltaOrder are Decimal instances."""
    target, prices, equity = data

    result = _DeltaComputationEngine.compute(target, prices, equity, {}, "prop3", rates={})

    for order in result:
        assert isinstance(order.quantity, Decimal), (
            f"{order.symbol}.quantity is {type(order.quantity).__name__}, not Decimal"
        )
        assert isinstance(order.limit_price, Decimal), (
            f"{order.symbol}.limit_price is {type(order.limit_price).__name__}, not Decimal"
        )


# ── Property 18: Full exit delta for dropped symbols ─────────────────────────


@composite
def targets_with_dropped_symbols(
    draw: st.DrawFn,
) -> tuple[PortfolioTarget, dict[str, float], Decimal, dict[str, VirtualPosition]]:
    """Generate scenario where some symbols are in positions but not in target."""
    # Target symbols: subset.
    n_target = draw(st.integers(min_value=0, max_value=4))
    target_symbols = _SYMBOLS[:n_target]

    raw_weights = draw(
        st.lists(
            st.floats(min_value=0.01, max_value=1.0, allow_nan=False, allow_infinity=False),
            min_size=n_target,
            max_size=n_target,
        )
    )
    total = sum(raw_weights) if raw_weights else 0.0
    if total > 1.0:
        raw_weights = [w / total for w in raw_weights]

    positions_dict = dict(zip(target_symbols, raw_weights, strict=True))

    # Current positions: target symbols PLUS at least 1 extra "dropped" symbol.
    n_dropped = draw(st.integers(min_value=1, max_value=3))
    dropped_symbols = _SYMBOLS[n_target : n_target + n_dropped]

    current: dict[str, VirtualPosition] = {}
    prices: dict[str, float] = {}

    for sym in target_symbols:
        prices[sym] = draw(st.floats(min_value=1.0, max_value=10000.0, allow_nan=False, allow_infinity=False))
        qty = draw(st.integers(min_value=1, max_value=500))
        current[sym] = _make_position(sym, Decimal(str(qty)))

    for sym in dropped_symbols:
        prices[sym] = draw(st.floats(min_value=1.0, max_value=10000.0, allow_nan=False, allow_infinity=False))
        qty = draw(st.integers(min_value=1, max_value=500))
        current[sym] = _make_position(sym, Decimal(str(qty)))

    equity = Decimal(str(draw(st.integers(min_value=10000, max_value=1_000_000))))
    target = PortfolioTarget(positions=positions_dict, confidence=0.9, metadata={})

    return target, prices, equity, current


@settings(max_examples=200)
@given(data=targets_with_dropped_symbols())
def test_prop_18_full_exit_for_dropped_symbols(
    data: tuple[PortfolioTarget, dict[str, float], Decimal, dict[str, VirtualPosition]],
) -> None:
    """Symbols in current_positions but absent from target produce SELL equal to full qty."""
    target, prices, equity, current = data

    result = _DeltaComputationEngine.compute(target, prices, equity, current, "prop18", rates={})

    # Identify dropped symbols.
    dropped = {sym for sym in current if sym not in target.positions}

    sell_map: dict[str, Decimal] = {}
    for order in result:
        if order.action == "SELL" and order.symbol in dropped:
            sell_map[order.symbol] = order.quantity

    for sym in dropped:
        expected_qty = abs(current[sym].quantity)
        if expected_qty == Decimal("0"):
            continue
        assert sym in sell_map, f"Dropped symbol {sym} has no SELL order"
        assert sell_map[sym] == expected_qty, f"Dropped {sym}: expected SELL qty={expected_qty}, got {sell_map[sym]}"
