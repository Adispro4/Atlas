# Feature: execution-manager-risk-gate
# Task 5.2: Unit tests for VirtualLedger
"""Unit tests for the VirtualLedger class.

Tests verify:
  - ``get_position()`` returns FLAT default for unknown pairs.
  - ``on_fill()`` creates LONG and SHORT positions from FLAT.
  - Partial fill reduces position with correct avg_entry.
  - Full close results in FLAT with ``quantity=0`` and realized PnL.
  - Direction reversal realizes full existing position, opens new at fill price.
  - FIFO cost basis: two buys at different prices, partial sell realizes
    against first buy's price.
  - ``get_all_positions()`` returns a shallow copy.
  - Independent per-strategy tracking (no cross-contamination).
  - All arithmetic uses ``Decimal`` (no float comparisons).
  - Record retained after full close (FLAT, quantity=0, realized_pnl accumulated).
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from src.execution.orders.execution import VirtualLedger, VirtualPosition


# ── Helpers ───────────────────────────────────────────────────────────────────

_ZERO = Decimal("0")


def _ts(minute: int = 0) -> datetime:
    """Create a UTC timestamp with a given minute offset for determinism."""
    return datetime(2024, 6, 15, 14, minute, 0, tzinfo=UTC)


# ══════════════════════════════════════════════════════════════════════════════
# get_position() tests
# ══════════════════════════════════════════════════════════════════════════════


class TestGetPosition:
    """Tests for VirtualLedger.get_position()."""

    def test_unknown_strategy_returns_flat(self) -> None:
        """Unknown strategy+symbol returns FLAT default."""
        ledger = VirtualLedger()
        pos = ledger.get_position("unknown_strat", "AAPL")
        assert pos.strategy_name == "unknown_strat"
        assert pos.symbol == "AAPL"
        assert pos.side == "FLAT"
        assert pos.quantity == _ZERO
        assert pos.avg_entry_price == _ZERO
        assert pos.perm_id is None
        assert pos.unrealized_pnl == _ZERO
        assert pos.realized_pnl == _ZERO

    def test_unknown_symbol_returns_flat(self) -> None:
        """Known strategy but unknown symbol returns FLAT default."""
        ledger = VirtualLedger()
        # Create one position, then query a different symbol
        ledger.on_fill(
            strategy_name="strat_a",
            symbol="AAPL",
            fill_qty=Decimal("100"),
            fill_price=Decimal("150"),
            perm_id=1,
            timestamp=_ts(),
        )
        pos = ledger.get_position("strat_a", "MSFT")
        assert pos.side == "FLAT"
        assert pos.quantity == _ZERO

    def test_known_position_returned_correctly(self) -> None:
        """Known strategy+symbol returns the actual position."""
        ledger = VirtualLedger()
        ledger.on_fill(
            strategy_name="strat_a",
            symbol="AAPL",
            fill_qty=Decimal("100"),
            fill_price=Decimal("150"),
            perm_id=1,
            timestamp=_ts(),
        )
        pos = ledger.get_position("strat_a", "AAPL")
        assert pos.side == "LONG"
        assert pos.quantity == Decimal("100")

    def test_default_position_fields_are_decimal(self) -> None:
        """All monetary fields on default position are Decimal, not float."""
        ledger = VirtualLedger()
        pos = ledger.get_position("test", "SPY")
        assert isinstance(pos.quantity, Decimal)
        assert isinstance(pos.avg_entry_price, Decimal)
        assert isinstance(pos.unrealized_pnl, Decimal)
        assert isinstance(pos.realized_pnl, Decimal)


# ══════════════════════════════════════════════════════════════════════════════
# on_fill() — opening positions from FLAT
# ══════════════════════════════════════════════════════════════════════════════


class TestOnFillOpening:
    """Tests for on_fill() creating new positions from FLAT."""

    def test_buy_creates_long(self) -> None:
        """Positive fill_qty from FLAT creates a LONG position."""
        ledger = VirtualLedger()
        pos = ledger.on_fill(
            strategy_name="test_strat",
            symbol="AAPL",
            fill_qty=Decimal("100"),
            fill_price=Decimal("150.50"),
            perm_id=1001,
            timestamp=_ts(1),
        )
        assert pos.side == "LONG"
        assert pos.quantity == Decimal("100")
        assert pos.avg_entry_price == Decimal("150.50")
        assert pos.perm_id == 1001
        assert pos.entry_time == _ts(1)
        assert pos.last_update_time == _ts(1)
        assert pos.realized_pnl == _ZERO

    def test_sell_creates_short(self) -> None:
        """Negative fill_qty from FLAT creates a SHORT position."""
        ledger = VirtualLedger()
        pos = ledger.on_fill(
            strategy_name="test_strat",
            symbol="SPY",
            fill_qty=Decimal("-50"),
            fill_price=Decimal("450.00"),
            perm_id=2001,
            timestamp=_ts(2),
        )
        assert pos.side == "SHORT"
        assert pos.quantity == Decimal("-50")
        assert pos.avg_entry_price == Decimal("450.00")
        assert pos.perm_id == 2001
        assert pos.entry_time == _ts(2)

    def test_open_position_fields_are_decimal(self) -> None:
        """All monetary fields after opening are Decimal, not float."""
        ledger = VirtualLedger()
        pos = ledger.on_fill(
            strategy_name="test",
            symbol="MSFT",
            fill_qty=Decimal("10"),
            fill_price=Decimal("300"),
            perm_id=1,
            timestamp=_ts(),
        )
        assert isinstance(pos.quantity, Decimal)
        assert isinstance(pos.avg_entry_price, Decimal)
        assert isinstance(pos.unrealized_pnl, Decimal)
        assert isinstance(pos.realized_pnl, Decimal)


# ══════════════════════════════════════════════════════════════════════════════
# on_fill() — increasing position
# ══════════════════════════════════════════════════════════════════════════════


class TestOnFillIncreasing:
    """Tests for on_fill() adding to an existing position."""

    def test_add_to_long(self) -> None:
        """Second buy increases LONG position with weighted avg entry."""
        ledger = VirtualLedger()
        ledger.on_fill(
            strategy_name="strat",
            symbol="AAPL",
            fill_qty=Decimal("100"),
            fill_price=Decimal("150"),
            perm_id=1,
            timestamp=_ts(1),
        )
        pos = ledger.on_fill(
            strategy_name="strat",
            symbol="AAPL",
            fill_qty=Decimal("100"),
            fill_price=Decimal("160"),
            perm_id=2,
            timestamp=_ts(2),
        )
        assert pos.side == "LONG"
        assert pos.quantity == Decimal("200")
        # Avg entry: (100*150 + 100*160) / 200 = 31000/200 = 155
        assert pos.avg_entry_price == Decimal("155")
        assert pos.realized_pnl == _ZERO
        # entry_time stays at first fill
        assert pos.entry_time == _ts(1)
        # last_update_time advances
        assert pos.last_update_time == _ts(2)
        # perm_id updates to latest
        assert pos.perm_id == 2

    def test_add_to_short(self) -> None:
        """Second sell increases SHORT position."""
        ledger = VirtualLedger()
        ledger.on_fill(
            strategy_name="strat",
            symbol="SPY",
            fill_qty=Decimal("-50"),
            fill_price=Decimal("450"),
            perm_id=1,
            timestamp=_ts(1),
        )
        pos = ledger.on_fill(
            strategy_name="strat",
            symbol="SPY",
            fill_qty=Decimal("-50"),
            fill_price=Decimal("460"),
            perm_id=2,
            timestamp=_ts(2),
        )
        assert pos.side == "SHORT"
        assert pos.quantity == Decimal("-100")
        # Avg entry: (50*450 + 50*460) / 100 = 45500/100 = 455
        assert pos.avg_entry_price == Decimal("455")
        assert pos.realized_pnl == _ZERO


# ══════════════════════════════════════════════════════════════════════════════
# on_fill() — partial close
# ══════════════════════════════════════════════════════════════════════════════


class TestOnFillPartialClose:
    """Tests for partially closing a position."""

    def test_partial_sell_on_long(self) -> None:
        """LONG 100 at $150, sell 50 at $160 → LONG 50, realized = 50 * ($160 - $150) = $500."""
        ledger = VirtualLedger()
        ledger.on_fill(
            strategy_name="strat",
            symbol="AAPL",
            fill_qty=Decimal("100"),
            fill_price=Decimal("150"),
            perm_id=1,
            timestamp=_ts(1),
        )
        pos = ledger.on_fill(
            strategy_name="strat",
            symbol="AAPL",
            fill_qty=Decimal("-50"),
            fill_price=Decimal("160"),
            perm_id=2,
            timestamp=_ts(2),
        )
        assert pos.side == "LONG"
        assert pos.quantity == Decimal("50")
        assert pos.avg_entry_price == Decimal("150")
        assert pos.realized_pnl == Decimal("500")

    def test_partial_buy_on_short(self) -> None:
        """SHORT 100 at $450, buy 60 at $440 → SHORT 40, realized = 60 * ($450 - $440) = $600."""
        ledger = VirtualLedger()
        ledger.on_fill(
            strategy_name="strat",
            symbol="SPY",
            fill_qty=Decimal("-100"),
            fill_price=Decimal("450"),
            perm_id=1,
            timestamp=_ts(1),
        )
        pos = ledger.on_fill(
            strategy_name="strat",
            symbol="SPY",
            fill_qty=Decimal("60"),
            fill_price=Decimal("440"),
            perm_id=2,
            timestamp=_ts(2),
        )
        assert pos.side == "SHORT"
        assert pos.quantity == Decimal("-40")
        assert pos.avg_entry_price == Decimal("450")
        assert pos.realized_pnl == Decimal("600")


# ══════════════════════════════════════════════════════════════════════════════
# on_fill() — full close
# ══════════════════════════════════════════════════════════════════════════════


class TestOnFillFullClose:
    """Tests for fully closing a position to FLAT."""

    def test_full_close_long(self) -> None:
        """LONG 100 at $150, sell 100 at $155 → FLAT, realized = 100 * $5 = $500."""
        ledger = VirtualLedger()
        ledger.on_fill(
            strategy_name="strat",
            symbol="AAPL",
            fill_qty=Decimal("100"),
            fill_price=Decimal("150"),
            perm_id=1,
            timestamp=_ts(1),
        )
        pos = ledger.on_fill(
            strategy_name="strat",
            symbol="AAPL",
            fill_qty=Decimal("-100"),
            fill_price=Decimal("155"),
            perm_id=2,
            timestamp=_ts(2),
        )
        assert pos.side == "FLAT"
        assert pos.quantity == _ZERO
        assert pos.realized_pnl == Decimal("500")

    def test_full_close_short(self) -> None:
        """SHORT 50 at $450, buy 50 at $440 → FLAT, realized = 50 * $10 = $500."""
        ledger = VirtualLedger()
        ledger.on_fill(
            strategy_name="strat",
            symbol="SPY",
            fill_qty=Decimal("-50"),
            fill_price=Decimal("450"),
            perm_id=1,
            timestamp=_ts(1),
        )
        pos = ledger.on_fill(
            strategy_name="strat",
            symbol="SPY",
            fill_qty=Decimal("50"),
            fill_price=Decimal("440"),
            perm_id=2,
            timestamp=_ts(2),
        )
        assert pos.side == "FLAT"
        assert pos.quantity == _ZERO
        assert pos.realized_pnl == Decimal("500")

    def test_record_retained_after_full_close(self) -> None:
        """FLAT record retained with accumulated realized_pnl (Req 7 AC-9)."""
        ledger = VirtualLedger()
        ledger.on_fill(
            strategy_name="strat",
            symbol="AAPL",
            fill_qty=Decimal("100"),
            fill_price=Decimal("150"),
            perm_id=1,
            timestamp=_ts(1),
        )
        ledger.on_fill(
            strategy_name="strat",
            symbol="AAPL",
            fill_qty=Decimal("-100"),
            fill_price=Decimal("160"),
            perm_id=2,
            timestamp=_ts(2),
        )
        # Record still exists and is retrievable
        pos = ledger.get_position("strat", "AAPL")
        assert pos.side == "FLAT"
        assert pos.quantity == _ZERO
        assert pos.realized_pnl == Decimal("1000")

    def test_full_close_losing_trade(self) -> None:
        """LONG 100 at $150, sell 100 at $140 → FLAT, realized = -$1000."""
        ledger = VirtualLedger()
        ledger.on_fill(
            strategy_name="strat",
            symbol="AAPL",
            fill_qty=Decimal("100"),
            fill_price=Decimal("150"),
            perm_id=1,
            timestamp=_ts(1),
        )
        pos = ledger.on_fill(
            strategy_name="strat",
            symbol="AAPL",
            fill_qty=Decimal("-100"),
            fill_price=Decimal("140"),
            perm_id=2,
            timestamp=_ts(2),
        )
        assert pos.side == "FLAT"
        assert pos.realized_pnl == Decimal("-1000")


# ══════════════════════════════════════════════════════════════════════════════
# on_fill() — direction reversal
# ══════════════════════════════════════════════════════════════════════════════


class TestOnFillReversal:
    """Tests for direction reversal (fill exceeds current position)."""

    def test_long_to_short_reversal(self) -> None:
        """LONG 100 at $50, sell 150 at $55 → SHORT 50 at $55.

        Realized PnL on the closed 100 shares: 100 * ($55 - $50) = $500.
        New SHORT position of 50 at $55.
        """
        ledger = VirtualLedger()
        ledger.on_fill(
            strategy_name="strat",
            symbol="AAPL",
            fill_qty=Decimal("100"),
            fill_price=Decimal("50"),
            perm_id=1,
            timestamp=_ts(1),
        )
        pos = ledger.on_fill(
            strategy_name="strat",
            symbol="AAPL",
            fill_qty=Decimal("-150"),
            fill_price=Decimal("55"),
            perm_id=2,
            timestamp=_ts(2),
        )
        assert pos.side == "SHORT"
        assert pos.quantity == Decimal("-50")
        assert pos.avg_entry_price == Decimal("55")
        assert pos.realized_pnl == Decimal("500")

    def test_short_to_long_reversal(self) -> None:
        """SHORT 50 at $200, buy 80 at $190 → LONG 30 at $190.

        Realized PnL on the closed 50 shares: 50 * ($200 - $190) = $500.
        New LONG position of 30 at $190.
        """
        ledger = VirtualLedger()
        ledger.on_fill(
            strategy_name="strat",
            symbol="MSFT",
            fill_qty=Decimal("-50"),
            fill_price=Decimal("200"),
            perm_id=1,
            timestamp=_ts(1),
        )
        pos = ledger.on_fill(
            strategy_name="strat",
            symbol="MSFT",
            fill_qty=Decimal("80"),
            fill_price=Decimal("190"),
            perm_id=2,
            timestamp=_ts(2),
        )
        assert pos.side == "LONG"
        assert pos.quantity == Decimal("30")
        assert pos.avg_entry_price == Decimal("190")
        assert pos.realized_pnl == Decimal("500")


# ══════════════════════════════════════════════════════════════════════════════
# on_fill() — FIFO cost basis
# ══════════════════════════════════════════════════════════════════════════════


class TestOnFillFIFO:
    """Tests for FIFO cost basis on multi-lot positions."""

    def test_fifo_two_buys_partial_sell(self) -> None:
        """Two buys at different prices, partial sell realizes against first buy.

        Buy 60 at $100, buy 40 at $120 → LONG 100, avg $108.
        Sell 60 at $110 → realizes against first lot ($100):
          realized = 60 * ($110 - $100) = $600.
        Remaining: 40 at $120 → LONG 40, avg $120.
        """
        ledger = VirtualLedger()
        ledger.on_fill(
            strategy_name="strat",
            symbol="X",
            fill_qty=Decimal("60"),
            fill_price=Decimal("100"),
            perm_id=1,
            timestamp=_ts(1),
        )
        ledger.on_fill(
            strategy_name="strat",
            symbol="X",
            fill_qty=Decimal("40"),
            fill_price=Decimal("120"),
            perm_id=2,
            timestamp=_ts(2),
        )
        # Verify combined position
        pos_before = ledger.get_position("strat", "X")
        assert pos_before.quantity == Decimal("100")
        # avg = (60*100 + 40*120) / 100 = (6000+4800)/100 = 108
        assert pos_before.avg_entry_price == Decimal("108")

        # Partial sell — consumes first lot entirely
        pos = ledger.on_fill(
            strategy_name="strat",
            symbol="X",
            fill_qty=Decimal("-60"),
            fill_price=Decimal("110"),
            perm_id=3,
            timestamp=_ts(3),
        )
        assert pos.side == "LONG"
        assert pos.quantity == Decimal("40")
        assert pos.avg_entry_price == Decimal("120")
        assert pos.realized_pnl == Decimal("600")

    def test_fifo_two_buys_sell_spans_lots(self) -> None:
        """Sell spans two lots — first lot fully consumed, second partially.

        Buy 30 at $100, buy 70 at $110 → LONG 100.
        Sell 50 at $120:
          - First lot: 30 at $100 → realized = 30 * ($120 - $100) = $600
          - Second lot: 20 at $110 → realized = 20 * ($120 - $110) = $200
          - Total realized = $800
        Remaining: 50 at $110 → LONG 50.
        """
        ledger = VirtualLedger()
        ledger.on_fill(
            strategy_name="strat",
            symbol="Y",
            fill_qty=Decimal("30"),
            fill_price=Decimal("100"),
            perm_id=1,
            timestamp=_ts(1),
        )
        ledger.on_fill(
            strategy_name="strat",
            symbol="Y",
            fill_qty=Decimal("70"),
            fill_price=Decimal("110"),
            perm_id=2,
            timestamp=_ts(2),
        )
        pos = ledger.on_fill(
            strategy_name="strat",
            symbol="Y",
            fill_qty=Decimal("-50"),
            fill_price=Decimal("120"),
            perm_id=3,
            timestamp=_ts(3),
        )
        assert pos.side == "LONG"
        assert pos.quantity == Decimal("50")
        assert pos.avg_entry_price == Decimal("110")
        assert pos.realized_pnl == Decimal("800")

    def test_fifo_short_two_sells_partial_buy(self) -> None:
        """FIFO on short side: two sells, partial buy realizes against first sell.

        Sell 40 at $200, sell 60 at $210 → SHORT 100.
        Buy 40 at $190 → realizes against first lot ($200):
          realized = 40 * ($200 - $190) = $400.
        Remaining: 60 at $210 → SHORT 60.
        """
        ledger = VirtualLedger()
        ledger.on_fill(
            strategy_name="strat",
            symbol="Z",
            fill_qty=Decimal("-40"),
            fill_price=Decimal("200"),
            perm_id=1,
            timestamp=_ts(1),
        )
        ledger.on_fill(
            strategy_name="strat",
            symbol="Z",
            fill_qty=Decimal("-60"),
            fill_price=Decimal("210"),
            perm_id=2,
            timestamp=_ts(2),
        )
        pos = ledger.on_fill(
            strategy_name="strat",
            symbol="Z",
            fill_qty=Decimal("40"),
            fill_price=Decimal("190"),
            perm_id=3,
            timestamp=_ts(3),
        )
        assert pos.side == "SHORT"
        assert pos.quantity == Decimal("-60")
        assert pos.avg_entry_price == Decimal("210")
        assert pos.realized_pnl == Decimal("400")


# ══════════════════════════════════════════════════════════════════════════════
# get_all_positions() tests
# ══════════════════════════════════════════════════════════════════════════════


class TestGetAllPositions:
    """Tests for VirtualLedger.get_all_positions()."""

    def test_empty_ledger(self) -> None:
        ledger = VirtualLedger()
        assert ledger.get_all_positions() == {}

    def test_returns_shallow_copy(self) -> None:
        """Mutating the returned dict does not affect internal state."""
        ledger = VirtualLedger()
        ledger.on_fill(
            strategy_name="strat",
            symbol="AAPL",
            fill_qty=Decimal("100"),
            fill_price=Decimal("150"),
            perm_id=1,
            timestamp=_ts(),
        )
        all_pos = ledger.get_all_positions()

        # Mutate the outer dict
        all_pos.pop("strat")
        # Internal state should be unaffected
        pos = ledger.get_position("strat", "AAPL")
        assert pos.quantity == Decimal("100")

    def test_inner_dict_is_copied(self) -> None:
        """Mutating the inner dict does not affect internal state."""
        ledger = VirtualLedger()
        ledger.on_fill(
            strategy_name="strat",
            symbol="AAPL",
            fill_qty=Decimal("100"),
            fill_price=Decimal("150"),
            perm_id=1,
            timestamp=_ts(),
        )
        all_pos = ledger.get_all_positions()

        # Mutate the inner dict
        all_pos["strat"].pop("AAPL")
        # Internal state should be unaffected
        pos = ledger.get_position("strat", "AAPL")
        assert pos.quantity == Decimal("100")

    def test_multiple_strategies_and_symbols(self) -> None:
        """Multiple strategies with multiple symbols returned correctly."""
        ledger = VirtualLedger()
        ledger.on_fill(
            strategy_name="strat_a",
            symbol="AAPL",
            fill_qty=Decimal("100"),
            fill_price=Decimal("150"),
            perm_id=1,
            timestamp=_ts(),
        )
        ledger.on_fill(
            strategy_name="strat_a",
            symbol="MSFT",
            fill_qty=Decimal("50"),
            fill_price=Decimal("300"),
            perm_id=2,
            timestamp=_ts(),
        )
        ledger.on_fill(
            strategy_name="strat_b",
            symbol="AAPL",
            fill_qty=Decimal("-30"),
            fill_price=Decimal("155"),
            perm_id=3,
            timestamp=_ts(),
        )
        all_pos = ledger.get_all_positions()
        assert set(all_pos.keys()) == {"strat_a", "strat_b"}
        assert set(all_pos["strat_a"].keys()) == {"AAPL", "MSFT"}
        assert set(all_pos["strat_b"].keys()) == {"AAPL"}


# ══════════════════════════════════════════════════════════════════════════════
# Independent per-strategy tracking
# ══════════════════════════════════════════════════════════════════════════════


class TestStrategyIsolation:
    """Tests for independent per-strategy position tracking."""

    def test_opposing_positions_same_symbol(self) -> None:
        """Strategy A LONG 100, Strategy B SHORT 50 in same symbol — no netting."""
        ledger = VirtualLedger()
        ledger.on_fill(
            strategy_name="strat_a",
            symbol="AAPL",
            fill_qty=Decimal("100"),
            fill_price=Decimal("150"),
            perm_id=1,
            timestamp=_ts(1),
        )
        ledger.on_fill(
            strategy_name="strat_b",
            symbol="AAPL",
            fill_qty=Decimal("-50"),
            fill_price=Decimal("155"),
            perm_id=2,
            timestamp=_ts(2),
        )
        pos_a = ledger.get_position("strat_a", "AAPL")
        pos_b = ledger.get_position("strat_b", "AAPL")

        assert pos_a.side == "LONG"
        assert pos_a.quantity == Decimal("100")

        assert pos_b.side == "SHORT"
        assert pos_b.quantity == Decimal("-50")

    def test_fill_on_one_strategy_does_not_affect_other(self) -> None:
        """Closing strategy A does not touch strategy B."""
        ledger = VirtualLedger()
        ledger.on_fill(
            strategy_name="strat_a",
            symbol="AAPL",
            fill_qty=Decimal("100"),
            fill_price=Decimal("150"),
            perm_id=1,
            timestamp=_ts(1),
        )
        ledger.on_fill(
            strategy_name="strat_b",
            symbol="AAPL",
            fill_qty=Decimal("50"),
            fill_price=Decimal("155"),
            perm_id=2,
            timestamp=_ts(2),
        )
        # Close strategy A entirely
        ledger.on_fill(
            strategy_name="strat_a",
            symbol="AAPL",
            fill_qty=Decimal("-100"),
            fill_price=Decimal("160"),
            perm_id=3,
            timestamp=_ts(3),
        )
        pos_a = ledger.get_position("strat_a", "AAPL")
        pos_b = ledger.get_position("strat_b", "AAPL")

        assert pos_a.side == "FLAT"
        assert pos_a.quantity == _ZERO
        assert pos_a.realized_pnl == Decimal("1000")

        # strat_b completely unaffected
        assert pos_b.side == "LONG"
        assert pos_b.quantity == Decimal("50")
        assert pos_b.realized_pnl == _ZERO


# ══════════════════════════════════════════════════════════════════════════════
# Realized PnL accumulation across multiple trades
# ══════════════════════════════════════════════════════════════════════════════


class TestRealizedPnlAccumulation:
    """Tests for realized PnL accumulating across multiple round trips."""

    def test_two_round_trips(self) -> None:
        """Two full round trips accumulate realized PnL.

        Trip 1: buy 100 at $100, sell 100 at $110 → realized +$1000.
        Trip 2: buy 50 at $120, sell 50 at $115 → realized -$250.
        Total realized: $750.
        """
        ledger = VirtualLedger()
        # Trip 1
        ledger.on_fill(
            strategy_name="strat",
            symbol="X",
            fill_qty=Decimal("100"),
            fill_price=Decimal("100"),
            perm_id=1,
            timestamp=_ts(1),
        )
        ledger.on_fill(
            strategy_name="strat",
            symbol="X",
            fill_qty=Decimal("-100"),
            fill_price=Decimal("110"),
            perm_id=2,
            timestamp=_ts(2),
        )
        # Trip 2
        ledger.on_fill(
            strategy_name="strat",
            symbol="X",
            fill_qty=Decimal("50"),
            fill_price=Decimal("120"),
            perm_id=3,
            timestamp=_ts(3),
        )
        pos = ledger.on_fill(
            strategy_name="strat",
            symbol="X",
            fill_qty=Decimal("-50"),
            fill_price=Decimal("115"),
            perm_id=4,
            timestamp=_ts(4),
        )
        assert pos.side == "FLAT"
        assert pos.quantity == _ZERO
        assert pos.realized_pnl == Decimal("750")

    def test_entry_time_resets_on_new_position_after_flat(self) -> None:
        """entry_time resets when opening from FLAT after a full close."""
        ledger = VirtualLedger()
        ledger.on_fill(
            strategy_name="strat",
            symbol="X",
            fill_qty=Decimal("100"),
            fill_price=Decimal("100"),
            perm_id=1,
            timestamp=_ts(1),
        )
        ledger.on_fill(
            strategy_name="strat",
            symbol="X",
            fill_qty=Decimal("-100"),
            fill_price=Decimal("110"),
            perm_id=2,
            timestamp=_ts(2),
        )
        # Re-enter
        pos = ledger.on_fill(
            strategy_name="strat",
            symbol="X",
            fill_qty=Decimal("50"),
            fill_price=Decimal("120"),
            perm_id=3,
            timestamp=_ts(5),
        )
        assert pos.entry_time == _ts(5)
        assert pos.last_update_time == _ts(5)


# ══════════════════════════════════════════════════════════════════════════════
# restore_position() tests — Feature 4.5 (Task 3.2)
# ══════════════════════════════════════════════════════════════════════════════


class TestRestorePositionLong:
    """Tests for restoring LONG positions via restore_position()."""

    def test_restore_long_position_accessible_via_get_position(self) -> None:
        ledger = VirtualLedger()
        pos = VirtualPosition(
            strategy_name="my_strat",
            symbol="AAPL",
            side="LONG",
            quantity=Decimal("100"),
            avg_entry_price=Decimal("150.50"),
            entry_time=_ts(0),
            last_update_time=_ts(5),
            perm_id=42,
            unrealized_pnl=Decimal("200.00"),
            realized_pnl=Decimal("50.00"),
        )
        ledger.restore_position(pos)
        retrieved = ledger.get_position("my_strat", "AAPL")
        assert retrieved.strategy_name == "my_strat"
        assert retrieved.symbol == "AAPL"
        assert retrieved.side == "LONG"
        assert retrieved.quantity == Decimal("100")
        assert retrieved.avg_entry_price == Decimal("150.50")
        assert retrieved.entry_time == _ts(0)
        assert retrieved.last_update_time == _ts(5)
        assert retrieved.perm_id == 42
        assert retrieved.unrealized_pnl == Decimal("200.00")
        assert retrieved.realized_pnl == Decimal("50.00")

    def test_restore_long_creates_synthetic_fifo_lot(self) -> None:
        ledger = VirtualLedger()
        pos = VirtualPosition(
            strategy_name="s1",
            symbol="MSFT",
            side="LONG",
            quantity=Decimal("75"),
            avg_entry_price=Decimal("300.25"),
            entry_time=_ts(0),
            last_update_time=_ts(1),
            perm_id=10,
            unrealized_pnl=_ZERO,
            realized_pnl=_ZERO,
        )
        ledger.restore_position(pos)

        lots = ledger._fill_lots["s1"]["MSFT"]
        assert len(lots) == 1
        assert lots[0].price == Decimal("300.25")
        assert lots[0].remaining == Decimal("75")


class TestRestorePositionShort:
    """Tests for restoring SHORT positions via restore_position()."""

    def test_restore_short_position_fields(self) -> None:
        ledger = VirtualLedger()
        pos = VirtualPosition(
            strategy_name="short_strat",
            symbol="TSLA",
            side="SHORT",
            quantity=Decimal("-50"),
            avg_entry_price=Decimal("200.00"),
            entry_time=_ts(0),
            last_update_time=_ts(3),
            perm_id=99,
            unrealized_pnl=Decimal("-30.00"),
            realized_pnl=Decimal("100.00"),
        )
        ledger.restore_position(pos)
        retrieved = ledger.get_position("short_strat", "TSLA")
        assert retrieved.side == "SHORT"
        assert retrieved.quantity == Decimal("-50")

    def test_restore_short_lot_remaining_is_absolute(self) -> None:
        ledger = VirtualLedger()
        pos = VirtualPosition(
            strategy_name="s2",
            symbol="GOOG",
            side="SHORT",
            quantity=Decimal("-30"),
            avg_entry_price=Decimal("175.00"),
            entry_time=_ts(0),
            last_update_time=_ts(1),
            perm_id=20,
            unrealized_pnl=_ZERO,
            realized_pnl=_ZERO,
        )
        ledger.restore_position(pos)

        lots = ledger._fill_lots["s2"]["GOOG"]
        assert len(lots) == 1
        assert lots[0].remaining == Decimal("30")  # abs(-30)
        assert lots[0].price == Decimal("175.00")


class TestRestorePositionMultiple:
    """Tests for restoring multiple positions across strategies and symbols."""

    def test_restore_multiple_symbols_same_strategy(self) -> None:
        ledger = VirtualLedger()
        pos_aapl = VirtualPosition(
            strategy_name="multi_sym",
            symbol="AAPL",
            side="LONG",
            quantity=Decimal("100"),
            avg_entry_price=Decimal("150.00"),
            entry_time=_ts(0),
            last_update_time=_ts(1),
            perm_id=1,
            unrealized_pnl=_ZERO,
            realized_pnl=_ZERO,
        )
        pos_msft = VirtualPosition(
            strategy_name="multi_sym",
            symbol="MSFT",
            side="SHORT",
            quantity=Decimal("-50"),
            avg_entry_price=Decimal("300.00"),
            entry_time=_ts(0),
            last_update_time=_ts(2),
            perm_id=2,
            unrealized_pnl=_ZERO,
            realized_pnl=_ZERO,
        )
        ledger.restore_position(pos_aapl)
        ledger.restore_position(pos_msft)

        assert ledger.get_position("multi_sym", "AAPL").quantity == Decimal("100")
        assert ledger.get_position("multi_sym", "MSFT").quantity == Decimal("-50")

    def test_restore_different_strategies_isolated(self) -> None:
        ledger = VirtualLedger()
        pos_a = VirtualPosition(
            strategy_name="strat_a",
            symbol="AAPL",
            side="LONG",
            quantity=Decimal("100"),
            avg_entry_price=Decimal("150.00"),
            entry_time=_ts(0),
            last_update_time=_ts(1),
            perm_id=1,
            unrealized_pnl=_ZERO,
            realized_pnl=_ZERO,
        )
        pos_b = VirtualPosition(
            strategy_name="strat_b",
            symbol="AAPL",
            side="SHORT",
            quantity=Decimal("-60"),
            avg_entry_price=Decimal("155.00"),
            entry_time=_ts(0),
            last_update_time=_ts(2),
            perm_id=2,
            unrealized_pnl=_ZERO,
            realized_pnl=_ZERO,
        )
        ledger.restore_position(pos_a)
        ledger.restore_position(pos_b)

        assert ledger.get_position("strat_a", "AAPL").quantity == Decimal("100")
        assert ledger.get_position("strat_b", "AAPL").quantity == Decimal("-60")

    def test_restored_positions_in_get_all_positions(self) -> None:
        ledger = VirtualLedger()
        pos = VirtualPosition(
            strategy_name="vis_strat",
            symbol="SPY",
            side="LONG",
            quantity=Decimal("200"),
            avg_entry_price=Decimal("440.00"),
            entry_time=_ts(0),
            last_update_time=_ts(1),
            perm_id=5,
            unrealized_pnl=_ZERO,
            realized_pnl=_ZERO,
        )
        ledger.restore_position(pos)
        all_pos = ledger.get_all_positions()
        assert "vis_strat" in all_pos
        assert "SPY" in all_pos["vis_strat"]
        assert all_pos["vis_strat"]["SPY"].quantity == Decimal("200")


class TestRestorePositionThenFill:
    """Tests for on_fill() after restore — FIFO cost basis against synthetic lot."""

    def test_partial_close_after_restore_long_computes_correct_pnl(self) -> None:
        """Sell 50 of 100 restored at 150 → realized = (160-150)*50 = 500."""
        ledger = VirtualLedger()
        pos = VirtualPosition(
            strategy_name="fifo_strat",
            symbol="AAPL",
            side="LONG",
            quantity=Decimal("100"),
            avg_entry_price=Decimal("150.00"),
            entry_time=_ts(0),
            last_update_time=_ts(1),
            perm_id=1,
            unrealized_pnl=_ZERO,
            realized_pnl=_ZERO,
        )
        ledger.restore_position(pos)

        updated = ledger.on_fill(
            strategy_name="fifo_strat",
            symbol="AAPL",
            fill_qty=Decimal("-50"),
            fill_price=Decimal("160.00"),
            perm_id=2,
            timestamp=_ts(10),
        )
        assert updated.quantity == Decimal("50")
        assert updated.side == "LONG"
        assert updated.realized_pnl == Decimal("500.00")
        assert updated.avg_entry_price == Decimal("150.00")

    def test_full_close_after_restore_short_computes_correct_pnl(self) -> None:
        """Buy 30 to close short of -30 restored at 200 → realized = (200-190)*30 = 300."""
        ledger = VirtualLedger()
        pos = VirtualPosition(
            strategy_name="short_close",
            symbol="GOOG",
            side="SHORT",
            quantity=Decimal("-30"),
            avg_entry_price=Decimal("200.00"),
            entry_time=_ts(0),
            last_update_time=_ts(1),
            perm_id=10,
            unrealized_pnl=_ZERO,
            realized_pnl=_ZERO,
        )
        ledger.restore_position(pos)

        updated = ledger.on_fill(
            strategy_name="short_close",
            symbol="GOOG",
            fill_qty=Decimal("30"),
            fill_price=Decimal("190.00"),
            perm_id=11,
            timestamp=_ts(10),
        )
        assert updated.quantity == _ZERO
        assert updated.side == "FLAT"
        assert updated.realized_pnl == Decimal("300.00")

    def test_increase_after_restore_appends_second_lot(self) -> None:
        """Adding to a restored position creates a second FIFO lot."""
        ledger = VirtualLedger()
        pos = VirtualPosition(
            strategy_name="add_strat",
            symbol="MSFT",
            side="LONG",
            quantity=Decimal("100"),
            avg_entry_price=Decimal("300.00"),
            entry_time=_ts(0),
            last_update_time=_ts(1),
            perm_id=5,
            unrealized_pnl=_ZERO,
            realized_pnl=_ZERO,
        )
        ledger.restore_position(pos)

        ledger.on_fill(
            strategy_name="add_strat",
            symbol="MSFT",
            fill_qty=Decimal("50"),
            fill_price=Decimal("310.00"),
            perm_id=6,
            timestamp=_ts(10),
        )
        lots = ledger._fill_lots["add_strat"]["MSFT"]
        assert len(lots) == 2
        assert lots[0].price == Decimal("300.00")
        assert lots[0].remaining == Decimal("100")
        assert lots[1].price == Decimal("310.00")
        assert lots[1].remaining == Decimal("50")


# ══════════════════════════════════════════════════════════════════════════════
# close_reason on on_fill() (Feature 4.6, Task 1.4)
# ══════════════════════════════════════════════════════════════════════════════


class TestOnFillCloseReason:
    """Verify close_reason parameter on VirtualLedger.on_fill()."""

    def test_close_reason_applied_when_fill_zeroes_position(self) -> None:
        """close_reason set on FLAT position when fill fully closes."""
        ledger = VirtualLedger()
        # Open long 100
        ledger.on_fill(
            strategy_name="cr_strat",
            symbol="AAPL",
            fill_qty=Decimal("100"),
            fill_price=Decimal("150"),
            perm_id=1,
            timestamp=_ts(0),
        )
        # Close with close_reason
        pos = ledger.on_fill(
            strategy_name="cr_strat",
            symbol="AAPL",
            fill_qty=Decimal("-100"),
            fill_price=Decimal("155"),
            perm_id=2,
            timestamp=_ts(5),
            close_reason="kill_switch",
        )
        assert pos.quantity == _ZERO
        assert pos.side == "FLAT"
        assert pos.close_reason == "kill_switch"

    def test_close_reason_not_applied_when_fill_does_not_zero(self) -> None:
        """close_reason is ignored when the fill only partially closes."""
        ledger = VirtualLedger()
        ledger.on_fill(
            strategy_name="cr_strat",
            symbol="AAPL",
            fill_qty=Decimal("100"),
            fill_price=Decimal("150"),
            perm_id=1,
            timestamp=_ts(0),
        )
        # Partial close — still has 50 remaining
        pos = ledger.on_fill(
            strategy_name="cr_strat",
            symbol="AAPL",
            fill_qty=Decimal("-50"),
            fill_price=Decimal("155"),
            perm_id=2,
            timestamp=_ts(5),
            close_reason="strategy_exit",
        )
        assert pos.quantity == Decimal("50")
        assert pos.side == "LONG"
        assert pos.close_reason is None

    def test_close_reason_none_by_default_on_full_close(self) -> None:
        """Without close_reason param, a zeroing fill has close_reason=None."""
        ledger = VirtualLedger()
        ledger.on_fill(
            strategy_name="cr_strat",
            symbol="MSFT",
            fill_qty=Decimal("50"),
            fill_price=Decimal("300"),
            perm_id=1,
            timestamp=_ts(0),
        )
        pos = ledger.on_fill(
            strategy_name="cr_strat",
            symbol="MSFT",
            fill_qty=Decimal("-50"),
            fill_price=Decimal("310"),
            perm_id=2,
            timestamp=_ts(5),
        )
        assert pos.quantity == _ZERO
        assert pos.close_reason is None

    def test_close_reason_not_applied_on_opening_fill(self) -> None:
        """close_reason is ignored when opening a new position from FLAT."""
        ledger = VirtualLedger()
        pos = ledger.on_fill(
            strategy_name="cr_strat",
            symbol="SPY",
            fill_qty=Decimal("100"),
            fill_price=Decimal("400"),
            perm_id=1,
            timestamp=_ts(0),
            close_reason="strategy_exit",
        )
        assert pos.quantity == Decimal("100")
        assert pos.side == "LONG"
        assert pos.close_reason is None

    def test_close_reason_on_short_close(self) -> None:
        """close_reason works for closing a short position."""
        ledger = VirtualLedger()
        ledger.on_fill(
            strategy_name="short_cr",
            symbol="GOOG",
            fill_qty=Decimal("-30"),
            fill_price=Decimal("200"),
            perm_id=1,
            timestamp=_ts(0),
        )
        pos = ledger.on_fill(
            strategy_name="short_cr",
            symbol="GOOG",
            fill_qty=Decimal("30"),
            fill_price=Decimal("190"),
            perm_id=2,
            timestamp=_ts(5),
            close_reason="operator_flatten",
        )
        assert pos.quantity == _ZERO
        assert pos.side == "FLAT"
        assert pos.close_reason == "operator_flatten"


# ══════════════════════════════════════════════════════════════════════════════
# flatten_position() (Feature 4.6, Task 1.4)
# ══════════════════════════════════════════════════════════════════════════════


class TestFlattenPosition:
    """Verify VirtualLedger.flatten_position() for intentional close tracking."""

    def test_flatten_zeroes_position(self) -> None:
        """flatten_position sets quantity to zero and side to FLAT."""
        ledger = VirtualLedger()
        ledger.on_fill(
            strategy_name="flat_strat",
            symbol="AAPL",
            fill_qty=Decimal("100"),
            fill_price=Decimal("150"),
            perm_id=1,
            timestamp=_ts(0),
        )
        flat = ledger.flatten_position("flat_strat", "AAPL", "kill_switch")
        assert flat.quantity == _ZERO
        assert flat.side == "FLAT"
        assert flat.close_reason == "kill_switch"

    def test_flatten_preserves_realized_pnl(self) -> None:
        """Realized PnL accumulated before flatten is preserved."""
        ledger = VirtualLedger()
        ledger.on_fill(
            strategy_name="pnl_strat",
            symbol="MSFT",
            fill_qty=Decimal("100"),
            fill_price=Decimal("300"),
            perm_id=1,
            timestamp=_ts(0),
        )
        # Partial close to accumulate some realized PnL
        ledger.on_fill(
            strategy_name="pnl_strat",
            symbol="MSFT",
            fill_qty=Decimal("-50"),
            fill_price=Decimal("310"),
            perm_id=2,
            timestamp=_ts(5),
        )
        pos_before = ledger.get_position("pnl_strat", "MSFT")
        expected_pnl = pos_before.realized_pnl
        assert expected_pnl > _ZERO  # (310-300)*50 = 500

        flat = ledger.flatten_position("pnl_strat", "MSFT", "strategy_exit")
        assert flat.realized_pnl == expected_pnl
        assert flat.quantity == _ZERO

    def test_flatten_clears_fifo_lots(self) -> None:
        """FIFO lots are cleared after flatten."""
        ledger = VirtualLedger()
        ledger.on_fill(
            strategy_name="lot_strat",
            symbol="AAPL",
            fill_qty=Decimal("100"),
            fill_price=Decimal("150"),
            perm_id=1,
            timestamp=_ts(0),
        )
        assert len(ledger._fill_lots["lot_strat"]["AAPL"]) == 1
        ledger.flatten_position("lot_strat", "AAPL", "operator_flatten")
        assert len(ledger._fill_lots["lot_strat"]["AAPL"]) == 0

    def test_flatten_updates_internal_state(self) -> None:
        """After flatten, get_position() returns the flat position."""
        ledger = VirtualLedger()
        ledger.on_fill(
            strategy_name="state_strat",
            symbol="SPY",
            fill_qty=Decimal("200"),
            fill_price=Decimal("400"),
            perm_id=1,
            timestamp=_ts(0),
        )
        ledger.flatten_position("state_strat", "SPY", "reconciliation_adopt")
        pos = ledger.get_position("state_strat", "SPY")
        assert pos.quantity == _ZERO
        assert pos.side == "FLAT"
        assert pos.close_reason == "reconciliation_adopt"

    def test_flatten_unknown_strategy_raises_key_error(self) -> None:
        """flatten_position raises KeyError for unknown strategy."""
        ledger = VirtualLedger()
        with pytest.raises(KeyError, match="No position for strategy='unknown'"):
            ledger.flatten_position("unknown", "AAPL", "kill_switch")

    def test_flatten_unknown_symbol_raises_key_error(self) -> None:
        """flatten_position raises KeyError for known strategy but unknown symbol."""
        ledger = VirtualLedger()
        ledger.on_fill(
            strategy_name="known_strat",
            symbol="AAPL",
            fill_qty=Decimal("100"),
            fill_price=Decimal("150"),
            perm_id=1,
            timestamp=_ts(0),
        )
        with pytest.raises(KeyError, match="No position for strategy='known_strat', symbol='NOPE'"):
            ledger.flatten_position("known_strat", "NOPE", "kill_switch")

    def test_flatten_preserves_avg_entry_price(self) -> None:
        """The avg_entry_price from before flatten is preserved for audit."""
        ledger = VirtualLedger()
        ledger.on_fill(
            strategy_name="price_strat",
            symbol="TSLA",
            fill_qty=Decimal("50"),
            fill_price=Decimal("250"),
            perm_id=1,
            timestamp=_ts(0),
        )
        flat = ledger.flatten_position("price_strat", "TSLA", "strategy_exit")
        assert flat.avg_entry_price == Decimal("250")


# ══════════════════════════════════════════════════════════════════════════════
# VirtualPosition sec_type field (Feature 5.4, Task 1.2)
# ══════════════════════════════════════════════════════════════════════════════


class TestVirtualPositionSecType:
    """Tests for VirtualPosition.sec_type field and on_fill sec_type propagation."""

    def test_default_sec_type_is_stk(self) -> None:
        """VirtualPosition without explicit sec_type defaults to 'STK'."""
        vp = VirtualPosition(
            strategy_name="test",
            symbol="AAPL",
            side="LONG",
            quantity=Decimal("100"),
            avg_entry_price=Decimal("150"),
            entry_time=_ts(0),
            last_update_time=_ts(0),
            perm_id=1,
            unrealized_pnl=_ZERO,
            realized_pnl=_ZERO,
        )
        assert vp.sec_type == "STK"

    def test_explicit_sec_type_fut(self) -> None:
        """VirtualPosition accepts explicit sec_type='FUT'."""
        vp = VirtualPosition(
            strategy_name="test",
            symbol="ES",
            side="LONG",
            quantity=Decimal("1"),
            avg_entry_price=Decimal("5000"),
            entry_time=_ts(0),
            last_update_time=_ts(0),
            perm_id=1,
            unrealized_pnl=_ZERO,
            realized_pnl=_ZERO,
            sec_type="FUT",
        )
        assert vp.sec_type == "FUT"

    def test_explicit_sec_type_opt(self) -> None:
        """VirtualPosition accepts explicit sec_type='OPT'."""
        vp = VirtualPosition(
            strategy_name="test",
            symbol="AAPL",
            side="SHORT",
            quantity=Decimal("-10"),
            avg_entry_price=Decimal("5"),
            entry_time=_ts(0),
            last_update_time=_ts(0),
            perm_id=2,
            unrealized_pnl=_ZERO,
            realized_pnl=_ZERO,
            sec_type="OPT",
        )
        assert vp.sec_type == "OPT"

    def test_explicit_sec_type_cash(self) -> None:
        """VirtualPosition accepts explicit sec_type='CASH'."""
        vp = VirtualPosition(
            strategy_name="test",
            symbol="EUR",
            side="LONG",
            quantity=Decimal("100000"),
            avg_entry_price=Decimal("1.0850"),
            entry_time=_ts(0),
            last_update_time=_ts(0),
            perm_id=3,
            unrealized_pnl=_ZERO,
            realized_pnl=_ZERO,
            sec_type="CASH",
        )
        assert vp.sec_type == "CASH"

    def test_sec_type_is_frozen(self) -> None:
        """Assignment to sec_type on a frozen dataclass raises FrozenInstanceError."""
        vp = VirtualPosition(
            strategy_name="test",
            symbol="AAPL",
            side="LONG",
            quantity=Decimal("50"),
            avg_entry_price=Decimal("150"),
            entry_time=_ts(0),
            last_update_time=_ts(0),
            perm_id=1,
            unrealized_pnl=_ZERO,
            realized_pnl=_ZERO,
            sec_type="FUT",
        )
        with pytest.raises(AttributeError):
            vp.sec_type = "STK"  # type: ignore[misc]


# ══════════════════════════════════════════════════════════════════════════════
# on_fill() sec_type propagation (Feature 5.4, Task 1.4)
# ══════════════════════════════════════════════════════════════════════════════


class TestOnFillSecTypePropagation:
    """Tests for sec_type parameter in VirtualLedger.on_fill()."""

    def test_on_fill_sec_type_fut(self) -> None:
        """on_fill with sec_type='FUT' produces a VirtualPosition with sec_type='FUT'."""
        ledger = VirtualLedger()
        pos = ledger.on_fill(
            strategy_name="fut_strat",
            symbol="ES",
            fill_qty=Decimal("2"),
            fill_price=Decimal("5000"),
            perm_id=1,
            timestamp=_ts(0),
            sec_type="FUT",
        )
        assert pos.sec_type == "FUT"

    def test_on_fill_sec_type_opt(self) -> None:
        """on_fill with sec_type='OPT' propagates correctly."""
        ledger = VirtualLedger()
        pos = ledger.on_fill(
            strategy_name="opt_strat",
            symbol="AAPL",
            fill_qty=Decimal("10"),
            fill_price=Decimal("5"),
            perm_id=1,
            timestamp=_ts(0),
            sec_type="OPT",
        )
        assert pos.sec_type == "OPT"

    def test_on_fill_default_sec_type_stk(self) -> None:
        """on_fill without sec_type argument defaults to 'STK'."""
        ledger = VirtualLedger()
        pos = ledger.on_fill(
            strategy_name="stk_strat",
            symbol="AAPL",
            fill_qty=Decimal("100"),
            fill_price=Decimal("150"),
            perm_id=1,
            timestamp=_ts(0),
        )
        assert pos.sec_type == "STK"

    def test_on_fill_sec_type_preserved_on_additional_fill(self) -> None:
        """sec_type is preserved when adding to an existing position."""
        ledger = VirtualLedger()
        ledger.on_fill(
            strategy_name="add_strat",
            symbol="ES",
            fill_qty=Decimal("1"),
            fill_price=Decimal("5000"),
            perm_id=1,
            timestamp=_ts(0),
            sec_type="FUT",
        )
        pos = ledger.on_fill(
            strategy_name="add_strat",
            symbol="ES",
            fill_qty=Decimal("1"),
            fill_price=Decimal("5010"),
            perm_id=2,
            timestamp=_ts(1),
            sec_type="FUT",
        )
        assert pos.sec_type == "FUT"
        assert pos.quantity == Decimal("2")

    def test_flatten_preserves_sec_type(self) -> None:
        """flatten_position() carries the sec_type from the current position."""
        ledger = VirtualLedger()
        ledger.on_fill(
            strategy_name="flat_strat",
            symbol="ES",
            fill_qty=Decimal("3"),
            fill_price=Decimal("5000"),
            perm_id=1,
            timestamp=_ts(0),
            sec_type="FUT",
        )
        flat = ledger.flatten_position("flat_strat", "ES", "kill_switch")
        assert flat.sec_type == "FUT"
        assert flat.side == "FLAT"
        assert flat.quantity == _ZERO


# ── entry() and put_entry() ──────────────────────────────────────────────


def _fill(ledger: VirtualLedger, quantity: str, price: str, *, strategy: str = "s") -> None:
    ledger.on_fill(
        strategy_name=strategy,
        symbol="AAPL",
        fill_qty=Decimal(quantity),
        fill_price=Decimal(price),
        perm_id=1,
        timestamp=_ts(0),
    )


class TestEntry:
    def test_puts_back_position_lots_and_profit(self) -> None:
        ledger = VirtualLedger()
        _fill(ledger, "100", "10")
        _fill(ledger, "100", "20")
        _fill(ledger, "-50", "30")
        saved = ledger.entry("s", "AAPL")
        position, realised = ledger.get_position("s", "AAPL"), dict(ledger.realized("s", "AAPL"))

        _fill(ledger, "-100", "40")  # uses up lots that entry() must not share
        ledger.put_entry("s", "AAPL", saved)

        assert ledger.get_position("s", "AAPL") == position
        assert ledger.realized("s", "AAPL") == realised
        assert [(lot.price, lot.remaining) for lot in ledger.entry("s", "AAPL")[1]] == [(10, 50), (20, 100)]
        _fill(ledger, "-150", "30")
        assert ledger.get_position("s", "AAPL").realized_pnl == 50 * 20 + 50 * 20 + 100 * 10

    def test_an_entry_can_be_put_back_twice(self) -> None:
        ledger = VirtualLedger()
        _fill(ledger, "100", "10")
        saved = ledger.entry("s", "AAPL")
        for _ in range(2):
            ledger.put_entry("s", "AAPL", saved)
            _fill(ledger, "-60", "11")
            assert ledger.get_position("s", "AAPL").quantity == 40

    def test_of_a_position_that_does_not_exist(self) -> None:
        ledger = VirtualLedger()
        assert ledger.entry("s", "AAPL") == (None, (), None)
        _fill(ledger, "100", "10")
        _fill(ledger, "-10", "11")
        ledger.put_entry("s", "AAPL", (None, (), None))
        assert ledger.get_positions_for_strategy("s") == {}
        assert ledger.entry("s", "AAPL") == (None, (), None)

    def test_removing_what_was_never_there_does_nothing(self) -> None:
        ledger = VirtualLedger()
        ledger.put_entry("s", "AAPL", (None, (), None))
        assert ledger.get_all_positions() == {}

    def test_another_position_is_left_alone(self) -> None:
        ledger = VirtualLedger()
        _fill(ledger, "100", "10")
        _fill(ledger, "5", "10", strategy="t")
        ledger.put_entry("s", "AAPL", (None, (), None))
        assert ledger.get_position("t", "AAPL").quantity == 5
