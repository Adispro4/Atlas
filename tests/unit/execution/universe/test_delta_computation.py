# Feature: universe-live-execution-path
# Task 5.4: Unit tests for _DeltaComputationEngine
"""Unit tests for ``_DeltaComputationEngine.compute(, rates={})``.

Tests verify: basic weight→share conversion, delta=target-current,
partial/full exit, exit with avg_entry_price fallback, floor-zero skip,
go-to-cash, zero-equity abort, sell-before-buy ordering, and Decimal
isolation.

Requirements traced: Req 7.1-7.6.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from decimal import Decimal

from src.execution.orders.execution import VirtualPosition
from src.execution.universe.universe_scheduler import _DeltaComputationEngine
from src.strategy.models import PortfolioTarget


# ── Helpers ──────────────────────────────────────────────────────────────────


def _make_position(
    symbol: str,
    quantity: Decimal,
    avg_entry: Decimal = Decimal("100"),
    strategy_name: str = "test_univ",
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
        strategy_name=strategy_name,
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


def _make_target(positions: dict[str, float], confidence: float = 0.9) -> PortfolioTarget:
    """Build a PortfolioTarget from a simple weight dict."""
    return PortfolioTarget(positions=positions, confidence=confidence, metadata={})


# ── Tests ────────────────────────────────────────────────────────────────────


class TestDeltaComputationBasicWeightToShares:
    """Test 1: basic weight→share with equity=100000, AAPL w=0.5, price=150."""

    def test_basic_conversion(self) -> None:
        target = _make_target({"AAPL": 0.5})
        prices = {"AAPL": 150.0}
        equity = Decimal("100000")
        result = _DeltaComputationEngine.compute(target, prices, equity, {}, "rb-1", rates={})

        assert len(result) == 1
        order = result[0]
        assert order.symbol == "AAPL"
        assert order.action == "BUY"
        # floor(0.5 * 100000 / 150) = floor(333.33) = 333
        assert order.quantity == Decimal("333")
        assert order.rebalance_id == "rb-1"


class TestDeltaComputationDelta:
    """Test 2: delta=target-current (200 long → BUY 133)."""

    def test_delta_target_minus_current(self) -> None:
        target = _make_target({"AAPL": 0.5})
        prices = {"AAPL": 150.0}
        equity = Decimal("100000")
        current = {"AAPL": _make_position("AAPL", Decimal("200"))}
        result = _DeltaComputationEngine.compute(target, prices, equity, current, "rb-2", rates={})

        assert len(result) == 1
        order = result[0]
        assert order.action == "BUY"
        assert order.quantity == Decimal("133")


class TestDeltaComputationPartialExit:
    """Test 3: partial exit (500 long, target 333 → SELL 167)."""

    def test_partial_exit(self) -> None:
        target = _make_target({"AAPL": 0.5})
        prices = {"AAPL": 150.0}
        equity = Decimal("100000")
        current = {"AAPL": _make_position("AAPL", Decimal("500"))}
        result = _DeltaComputationEngine.compute(target, prices, equity, current, "rb-3", rates={})

        assert len(result) == 1
        order = result[0]
        assert order.action == "SELL"
        assert order.quantity == Decimal("167")


class TestDeltaComputationFullExit:
    """Test 4: full exit (in ledger, not in target → SELL full)."""

    def test_full_exit_not_in_target(self) -> None:
        target = _make_target({"MSFT": 0.5})
        prices = {"MSFT": 400.0, "AAPL": 150.0}
        equity = Decimal("100000")
        current = {"AAPL": _make_position("AAPL", Decimal("200"))}
        result = _DeltaComputationEngine.compute(target, prices, equity, current, "rb-4", rates={})

        symbols_and_actions = [(o.symbol, o.action) for o in result]
        assert ("AAPL", "SELL") in symbols_and_actions
        aapl_order = next(o for o in result if o.symbol == "AAPL")
        assert aapl_order.quantity == Decimal("200")


class TestDeltaComputationExitNoSnapshot:
    """Test 5: exit with no snapshot price falls back to avg_entry_price + WARNING."""

    def test_exit_avg_entry_fallback(self, caplog: logging.LogCaptureFixture) -> None:
        target = _make_target({"MSFT": 0.5})
        prices = {"MSFT": 400.0}  # No AAPL price.
        equity = Decimal("100000")
        current = {"AAPL": _make_position("AAPL", Decimal("100"), avg_entry=Decimal("145"))}

        with caplog.at_level(logging.WARNING):
            result = _DeltaComputationEngine.compute(target, prices, equity, current, "rb-5", rates={})

        aapl_order = next(o for o in result if o.symbol == "AAPL")
        assert aapl_order.action == "SELL"
        assert aapl_order.quantity == Decimal("100")
        assert aapl_order.limit_price == Decimal("145")
        assert any("avg_entry_price" in r.message for r in caplog.records)


class TestDeltaComputationFloorZero:
    """Test 6: floor(0) skip when weight too small for whole shares."""

    def test_floor_zero_skip(self, caplog: logging.LogCaptureFixture) -> None:
        # weight=0.0001 * equity=1000 / price=500 = 0.0002 → floor = 0
        target = _make_target({"AAPL": 0.0001})
        prices = {"AAPL": 500.0}
        equity = Decimal("1000")

        with caplog.at_level(logging.WARNING):
            result = _DeltaComputationEngine.compute(target, prices, equity, {}, "rb-6", rates={})

        assert len(result) == 0


class TestDeltaComputationGoToCash:
    """Test 7: empty PortfolioTarget.positions produces SELL deltas for all held."""

    def test_go_to_cash(self) -> None:
        target = _make_target({})
        prices = {"AAPL": 150.0, "MSFT": 400.0}
        equity = Decimal("100000")
        current = {
            "AAPL": _make_position("AAPL", Decimal("200")),
            "MSFT": _make_position("MSFT", Decimal("50")),
        }
        result = _DeltaComputationEngine.compute(target, prices, equity, current, "rb-7", rates={})

        assert len(result) == 2
        assert all(o.action == "SELL" for o in result)
        symbols = {o.symbol for o in result}
        assert symbols == {"AAPL", "MSFT"}


class TestDeltaComputationZeroEquity:
    """Test 8: zero equity → [] + ERROR log."""

    def test_zero_equity(self, caplog: logging.LogCaptureFixture) -> None:
        target = _make_target({"AAPL": 0.5})
        prices = {"AAPL": 150.0}

        with caplog.at_level(logging.ERROR):
            result = _DeltaComputationEngine.compute(target, prices, Decimal("0"), {}, "rb-8", rates={})

        assert result == []
        assert any("non-positive" in r.message for r in caplog.records)


class TestDeltaComputationSellBeforeBuy:
    """Test 9: sell-before-buy ordering."""

    def test_sell_before_buy(self) -> None:
        target = _make_target({"AAPL": 0.5})
        prices = {"AAPL": 150.0, "MSFT": 400.0}
        equity = Decimal("100000")
        # MSFT in positions but not in target → SELL; AAPL target 333, no current → BUY.
        current = {"MSFT": _make_position("MSFT", Decimal("50"))}
        result = _DeltaComputationEngine.compute(target, prices, equity, current, "rb-9", rates={})

        actions = [o.action for o in result]
        # All SELLs must precede all BUYs.
        first_buy = next((i for i, a in enumerate(actions) if a == "BUY"), len(actions))
        last_sell = next(
            (len(actions) - 1 - i for i, a in enumerate(reversed(actions)) if a == "SELL"),
            -1,
        )
        assert last_sell < first_buy


class TestDeltaComputationDecimalIsolation:
    """Test 10: all quantity and limit_price in result are Decimal."""

    def test_decimal_types(self) -> None:
        target = _make_target({"AAPL": 0.5, "MSFT": 0.3})
        prices = {"AAPL": 150.0, "MSFT": 400.0, "GOOG": 170.0}
        equity = Decimal("100000")
        current = {"GOOG": _make_position("GOOG", Decimal("100"))}
        result = _DeltaComputationEngine.compute(target, prices, equity, current, "rb-10", rates={})

        for order in result:
            assert isinstance(order.quantity, Decimal), f"{order.symbol}.quantity is not Decimal"
            assert isinstance(order.limit_price, Decimal), f"{order.symbol}.limit_price is not Decimal"
