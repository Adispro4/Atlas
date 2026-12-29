# Feature: execution-manager-risk-gate, Property 4: Virtual Ledger Fill-Only Mutation
# Feature: execution-manager-risk-gate, Property 7: Idempotent Fill Processing
# Feature: execution-manager-risk-gate, Property 11: FIFO Cost Basis Consistency
"""Property-based tests for VirtualLedger correctness invariants.

Uses Hypothesis to generate random fill sequences and verify that
the VirtualLedger maintains its core correctness properties under
arbitrary input.

Properties tested:
  - Property 4: Only fill events (fill_qty != 0) mutate position state.
  - Property 7: Processing the same fill twice produces identical state.
  - Property 11: realized_pnl + unrealized_pnl == total economic PnL at every step.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from hypothesis import given
from hypothesis import strategies as st

from src.execution.orders.execution import VirtualLedger


# ── Shared Hypothesis strategies ─────────────────────────────────────────────

# Signed fill quantities: positive = BUY, negative = SELL.
# Avoid zero (a zero-qty fill is not a fill).
# Use moderate magnitudes to keep Decimal arithmetic tractable.
_fill_qty_strategy = st.integers(min_value=1, max_value=10000).map(Decimal).flatmap(lambda d: st.sampled_from([d, -d]))

# Prices: always positive, moderate range.
_price_strategy = st.integers(min_value=1, max_value=100000).map(lambda x: Decimal(x) / Decimal(100))

# Perm IDs: unique positive integers.
_perm_id_strategy = st.integers(min_value=1, max_value=2**31)

# Timestamps: increment by index to ensure ordering.
_BASE_TS = datetime(2024, 6, 15, 14, 0, 0, tzinfo=UTC)


def _ts_from_index(i: int) -> datetime:
    """Generate a deterministic UTC timestamp from an event index."""
    return datetime(2024, 6, 15, 14, i % 60, i // 60, tzinfo=UTC)


# A single fill event as a composite strategy.
_fill_event = st.fixed_dictionaries(
    {
        "fill_qty": _fill_qty_strategy,
        "fill_price": _price_strategy,
        "perm_id": _perm_id_strategy,
    }
)

# A list of 1-20 fill events.
_fill_sequence = st.lists(_fill_event, min_size=1, max_size=20)


# ══════════════════════════════════════════════════════════════════════════════
# Property 4: Virtual Ledger Fill-Only Mutation
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty4FillOnlyMutation:
    """Property 4: Virtual Ledger Fill-Only Mutation.

    For any state change in the virtual ledger's position records,
    the trigger SHALL be a confirmed fill from a broker callback
    with ``filled > 0``.  No other event type (submission,
    acknowledgment, cancellation, rejection) SHALL mutate virtual
    positions.

    Validates: Requirements 7.2
    """

    @given(fills=_fill_sequence)
    def test_only_on_fill_mutates_positions(self, fills: list[dict[str, Decimal | int]]) -> None:
        """Non-fill operations do not change position state.

        Strategy:
          1. Apply fill events and snapshot state after each.
          2. Between fills, call get_position() and get_all_positions()
             (read-only operations) and verify they don't mutate state.
          3. Verify that state only changes when on_fill() is called.
        """
        ledger = VirtualLedger()
        strategy = "prop4_strat"
        symbol = "TEST"

        previous_pos = ledger.get_position(strategy, symbol)

        for i, fill in enumerate(fills):
            # ── Read-only operations must NOT mutate state ────────────
            pos_before_reads = ledger.get_position(strategy, symbol)
            assert pos_before_reads.quantity == previous_pos.quantity
            assert pos_before_reads.realized_pnl == previous_pos.realized_pnl

            _ = ledger.get_all_positions()
            pos_after_reads = ledger.get_position(strategy, symbol)
            assert pos_after_reads.quantity == previous_pos.quantity
            assert pos_after_reads.realized_pnl == previous_pos.realized_pnl

            # ── Apply fill — this IS allowed to mutate ────────────────
            new_pos = ledger.on_fill(
                strategy_name=strategy,
                symbol=symbol,
                fill_qty=fill["fill_qty"],
                fill_price=fill["fill_price"],
                perm_id=fill["perm_id"],
                timestamp=_ts_from_index(i),
            )
            previous_pos = new_pos

    @given(fills=_fill_sequence)
    def test_get_position_is_read_only(self, fills: list[dict[str, Decimal | int]]) -> None:
        """Calling get_position() repeatedly returns the same state.

        After applying a sequence of fills, calling get_position() N
        times yields identical results — it's purely a read.
        """
        ledger = VirtualLedger()
        strategy = "prop4_ro"
        symbol = "RO"

        for i, fill in enumerate(fills):
            ledger.on_fill(
                strategy_name=strategy,
                symbol=symbol,
                fill_qty=fill["fill_qty"],
                fill_price=fill["fill_price"],
                perm_id=fill["perm_id"],
                timestamp=_ts_from_index(i),
            )

        pos1 = ledger.get_position(strategy, symbol)
        pos2 = ledger.get_position(strategy, symbol)
        pos3 = ledger.get_position(strategy, symbol)

        assert pos1.quantity == pos2.quantity == pos3.quantity
        assert pos1.realized_pnl == pos2.realized_pnl == pos3.realized_pnl
        assert pos1.side == pos2.side == pos3.side


# ══════════════════════════════════════════════════════════════════════════════
# Property 7: Idempotent Fill Processing
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty7IdempotentFillProcessing:
    """Property 7: Idempotent Fill Processing.

    For any fill callback, processing the same callback (identical
    ``perm_id``, ``filled``, ``remaining``, ``avg_fill_price``) twice
    SHALL produce identical virtual ledger state.  No double-counting
    of fills SHALL occur.

    NOTE: Idempotency at the VirtualLedger level means that applying
    the same fill event to an already-updated ledger results in a
    DIFFERENT state (the fill is additive).  True idempotency is
    enforced at the ExecutionManager level via the
    ``_last_seen_fills`` dedup dict (EC-5).  This property test
    verifies that applying a fill to TWO INDEPENDENT ledgers with
    identical prior state produces identical results.

    Validates: Requirements 7.2, EC-5
    """

    @given(
        fills=_fill_sequence,
        extra_fill=_fill_event,
    )
    def test_same_fill_on_identical_ledgers_produces_same_state(
        self,
        fills: list[dict[str, Decimal | int]],
        extra_fill: dict[str, Decimal | int],
    ) -> None:
        """Two ledgers with identical history produce identical results for the same fill."""
        strategy = "prop7_strat"
        symbol = "IDEM"

        # Build two identical ledgers with the same fill history
        ledger_a = VirtualLedger()
        ledger_b = VirtualLedger()

        for i, fill in enumerate(fills):
            ts = _ts_from_index(i)
            ledger_a.on_fill(
                strategy_name=strategy,
                symbol=symbol,
                fill_qty=fill["fill_qty"],
                fill_price=fill["fill_price"],
                perm_id=fill["perm_id"],
                timestamp=ts,
            )
            ledger_b.on_fill(
                strategy_name=strategy,
                symbol=symbol,
                fill_qty=fill["fill_qty"],
                fill_price=fill["fill_price"],
                perm_id=fill["perm_id"],
                timestamp=ts,
            )

        # Apply the same extra fill to both
        ts_extra = _ts_from_index(len(fills))
        pos_a = ledger_a.on_fill(
            strategy_name=strategy,
            symbol=symbol,
            fill_qty=extra_fill["fill_qty"],
            fill_price=extra_fill["fill_price"],
            perm_id=extra_fill["perm_id"],
            timestamp=ts_extra,
        )
        pos_b = ledger_b.on_fill(
            strategy_name=strategy,
            symbol=symbol,
            fill_qty=extra_fill["fill_qty"],
            fill_price=extra_fill["fill_price"],
            perm_id=extra_fill["perm_id"],
            timestamp=ts_extra,
        )

        # Both ledgers must produce identical state
        assert pos_a.side == pos_b.side
        assert pos_a.quantity == pos_b.quantity
        assert pos_a.avg_entry_price == pos_b.avg_entry_price
        assert pos_a.realized_pnl == pos_b.realized_pnl
        assert pos_a.perm_id == pos_b.perm_id

    @given(fill=_fill_event)
    def test_single_fill_deterministic(self, fill: dict[str, Decimal | int]) -> None:
        """A single fill on an empty ledger always produces deterministic state."""
        strategy = "prop7_det"
        symbol = "DET"
        ts = _ts_from_index(0)

        ledger_1 = VirtualLedger()
        ledger_2 = VirtualLedger()

        pos_1 = ledger_1.on_fill(
            strategy_name=strategy,
            symbol=symbol,
            fill_qty=fill["fill_qty"],
            fill_price=fill["fill_price"],
            perm_id=fill["perm_id"],
            timestamp=ts,
        )
        pos_2 = ledger_2.on_fill(
            strategy_name=strategy,
            symbol=symbol,
            fill_qty=fill["fill_qty"],
            fill_price=fill["fill_price"],
            perm_id=fill["perm_id"],
            timestamp=ts,
        )

        assert pos_1.side == pos_2.side
        assert pos_1.quantity == pos_2.quantity
        assert pos_1.avg_entry_price == pos_2.avg_entry_price
        assert pos_1.realized_pnl == pos_2.realized_pnl


# ══════════════════════════════════════════════════════════════════════════════
# Property 11: FIFO Cost Basis Consistency
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty11FIFOCostBasisConsistency:
    """Property 11: FIFO Cost Basis Consistency.

    For any sequence of fills on the same strategy+symbol, realized PnL
    SHALL be computed using FIFO cost basis.  The sum of realized PnL +
    unrealized PnL SHALL equal the true economic PnL computed from
    fill prices and quantities.

    Economic PnL = sum of all cash flows.  For each fill:
      cash_flow = -fill_qty * fill_price  (buy is cash outflow, sell is inflow).

    When the position is FLAT (quantity == 0), unrealized PnL == 0,
    so realized_pnl == total_economic_pnl (sum of all cash flows).

    For open positions, we compute unrealized PnL at a reference
    mark-to-market price as:
      unrealized = position_qty * (mark_price - avg_entry_price)
    and verify:
      realized_pnl + unrealized_at_mark == total_cash_flow + position_qty * mark_price

    Validates: Requirements 7.3
    """

    @given(fills=st.lists(_fill_event, min_size=2, max_size=20))
    def test_pnl_conservation_at_flat(
        self,
        fills: list[dict[str, Decimal | int]],
    ) -> None:
        """When position returns to FLAT, realized PnL == total economic PnL.

        Strategy: apply fills, then force-close by applying a final fill
        that exactly offsets the remaining position.  At FLAT:
          realized_pnl == sum(-fill_qty * fill_price) for ALL fills.
        """
        strategy = "prop11_flat"
        symbol = "PNL"

        ledger = VirtualLedger()
        total_cash_flow = Decimal("0")

        for i, fill in enumerate(fills):
            pos = ledger.on_fill(
                strategy_name=strategy,
                symbol=symbol,
                fill_qty=fill["fill_qty"],
                fill_price=fill["fill_price"],
                perm_id=fill["perm_id"],
                timestamp=_ts_from_index(i),
            )
            # Cash flow: buying costs money (negative), selling generates (positive)
            total_cash_flow += -fill["fill_qty"] * fill["fill_price"]

        # Force close the position to FLAT
        remaining_qty = pos.quantity
        if remaining_qty != Decimal("0"):
            close_price = fills[-1]["fill_price"]  # Use last fill's price
            close_fill_qty = -remaining_qty
            pos = ledger.on_fill(
                strategy_name=strategy,
                symbol=symbol,
                fill_qty=close_fill_qty,
                fill_price=close_price,
                perm_id=999999,
                timestamp=_ts_from_index(len(fills)),
            )
            total_cash_flow += -close_fill_qty * close_price

        # At FLAT: no open position, so realized == economic
        assert pos.quantity == Decimal("0")
        assert pos.side == "FLAT"
        assert pos.realized_pnl == total_cash_flow

    @given(fills=_fill_sequence)
    def test_pnl_conservation_with_mark_to_market(
        self,
        fills: list[dict[str, Decimal | int]],
    ) -> None:
        """At any point, realized PnL + cost of open position == total cash flow.

        The fundamental accounting identity (no mark-to-market needed):

          total_cash_flow = sum(-fill_qty_i * fill_price_i)  for all fills

        The cost of the open position is tracked independently by
        summing the cost of each FIFO lot still in the queue.  This
        avoids relying on ``avg_entry_price`` (which involves division
        and can produce non-terminating decimals).

        Identity: realized_pnl + open_cost == -total_cash_flow

        Where ``open_cost`` = sum(lot.price * lot.remaining) for all
        remaining FIFO lots (positive for long, represents capital
        still deployed).  For a long, open_cost is the money we paid
        for the shares we still hold.

        Actually, the cleanest formulation:
          realized_pnl == total_cash_flow + open_cost_signed

        Where open_cost_signed = qty * avg_entry (signed: positive for
        long = capital deployed, negative for short = capital received).

        Since avg_entry involves division that can produce repeating
        decimals, we compute open_cost directly from lots to avoid
        precision loss:
          open_cost_unsigned = sum(lot.price * lot.remaining)
          open_cost_signed = open_cost_unsigned if qty > 0 else -open_cost_unsigned

        Identity: realized_pnl == total_cash_flow + open_cost_signed
        """
        strategy = "prop11_mtm"
        symbol = "MTM"

        ledger = VirtualLedger()
        total_cash_flow = Decimal("0")

        for i, fill in enumerate(fills):
            pos = ledger.on_fill(
                strategy_name=strategy,
                symbol=symbol,
                fill_qty=fill["fill_qty"],
                fill_price=fill["fill_price"],
                perm_id=fill["perm_id"],
                timestamp=_ts_from_index(i),
            )
            total_cash_flow += -fill["fill_qty"] * fill["fill_price"]

            # Compute open cost directly from FIFO lots (exact, no division)
            lots = ledger._fill_lots[strategy][symbol]
            open_cost_unsigned = sum(lot.price * lot.remaining for lot in lots)

            # Sign convention: long position = cost is positive (cash spent),
            # short position = cost is negative (cash received)
            if pos.quantity > Decimal("0"):
                open_cost_signed = open_cost_unsigned
            elif pos.quantity < Decimal("0"):
                open_cost_signed = -open_cost_unsigned
            else:
                open_cost_signed = Decimal("0")

            expected_realized = total_cash_flow + open_cost_signed
            assert pos.realized_pnl == expected_realized, (
                f"PnL conservation failed after fill {i}: "
                f"realized={pos.realized_pnl} expected={expected_realized} "
                f"cash_flow={total_cash_flow} open_cost={open_cost_signed} "
                f"qty={pos.quantity}"
            )
