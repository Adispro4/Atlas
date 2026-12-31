"""Unit and property tests for execution-layer ranking engine (Feature 9.6).

Tests cover: RankingCycle Tier 1/Tier 2 ranking logic, capital estimation
via Decimal, tiebreaker determinism, disabled pass-through, single-signal
bypass, per-strategy parameter override fallback, and kill switch abort.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from src.core.config import RankingConfig


if TYPE_CHECKING:
    from pathlib import Path

from src.core.ranking import compute_composite_score
from src.execution.orchestration.capital import CapitalSummary
from src.execution.orders.ranking import (
    BatchEntry,
    RankedSignal,
    RankingCycle,
    SignalRanker,
    UniverseDeltaEntry,
)
from src.strategy.models import SignalMetadata, SignalOutput


# ─── Test helpers ────────────────────────────────────────────────────────────

_BAR_TIME = datetime(2024, 6, 15, 14, 30, 0, tzinfo=UTC)
_DEFAULT_WEIGHTS: dict[str, float] = {"momentum": 1.0, "strength": 0.0, "vol_adj_return": 0.0}
_DEFAULT_LOOKBACKS: dict[str, int] = {
    "momentum_period": 14,
    "strength_rsi_period": 14,
    "strength_adx_period": 14,
    "vol_adj_atr_period": 14,
    "vol_adj_return_period": 14,
}


@dataclass(frozen=True)
class _MockContract:
    """Minimal contract stub with a symbol attribute."""

    symbol: str = "AAPL"


def _make_signal(direction: int = 1, qty: float = 100.0) -> SignalOutput:
    """Build a valid SignalOutput for testing."""
    return SignalOutput(
        signal=direction,
        confidence=0.8,
        target_position_size=qty,
        metadata=SignalMetadata(stop_loss_price=90.0, take_profit_price=110.0),
    )


def _make_entry(
    strategy_name: str = "test_strat",
    symbol: str = "AAPL",
    last_price: float = 100.0,
    qty: float = 10.0,
    arrival_order: int = 0,
    last_close: float = 115.0,
    direction: int = 1,
) -> BatchEntry:
    """Build a BatchEntry with a controlled close array for predictable momentum scores.

    The close array is 50 elements of 100.0 with the last element set to
    ``last_close``.  With momentum weight=1.0 and period=14, the momentum
    score is ``(last_close - 100) / 100``.
    """
    close = np.full(50, 100.0, dtype=np.float64)
    close[-1] = last_close
    high = close + 1.0
    low = close - 1.0
    return BatchEntry(
        strategy_name=strategy_name,
        signal=_make_signal(direction, qty),
        contract=_MockContract(symbol),
        last_price=last_price,
        bar_close_time=_BAR_TIME,
        timeframe="5 mins",
        close=close,
        high=high,
        low=low,
        arrival_order=arrival_order,
        rebalance_id=f"test_{arrival_order}",
    )


def _make_summary(
    name: str = "test_strat",
    available: Decimal = Decimal("50000"),
    allocated: Decimal = Decimal("50000"),
) -> CapitalSummary:
    """Build a CapitalSummary for testing."""
    return CapitalSummary(
        strategy_name=name,
        weight=Decimal("0.5"),
        allocated=allocated,
        exposure=Decimal("0"),
        available=available,
    )


def _make_config(
    enabled: bool = True,
    cross_strategy: bool = False,
    weights: dict[str, float] | None = None,
    lookbacks: dict[str, int] | None = None,
    priority: list[str] | None = None,
) -> RankingConfig:
    """Build a RankingConfig with sensible defaults for testing."""
    return RankingConfig(
        enabled=enabled,
        cross_strategy_enabled=cross_strategy,
        weights=weights or _DEFAULT_WEIGHTS,
        lookback_periods=lookbacks or _DEFAULT_LOOKBACKS,
        strategy_priority=priority or [],
    )


def _run_cycle(
    entries: list[BatchEntry],
    config: RankingConfig | None = None,
    summaries: dict[str, CapitalSummary] | None = None,
    params: dict[str, dict[str, Any]] | None = None,
    kill_switch: bool = False,
    notifier: Any | None = None,
) -> tuple[list[BatchEntry], list[RankedSignal]]:
    """Convenience wrapper to run a full ranking cycle."""
    if config is None:
        config = _make_config()
    if summaries is None:
        names = {e.strategy_name for e in entries}
        summaries = {n: _make_summary(n) for n in names}
    cycle = RankingCycle(
        entries=entries,
        ranking_config=config,
        capital_summaries=summaries,
        strategy_parameters=params or {},
        kill_switch_active=kill_switch,
        cycle_id="test-cycle-001",
        notifier=notifier,
    )
    return cycle.execute()


# ═══════════════════════════════════════════════════════════════════════════════
# Property 3: Ranking order monotonicity
# ═══════════════════════════════════════════════════════════════════════════════


class TestProperty3RankingMonotonicity:
    """For any Signal_Batch with two or more signals having distinct
    Composite_Scores, the submission list is ordered such that each
    signal's score >= the next signal's score (strictly non-increasing).

    Validates: Requirements 1.2, 4.3.
    """

    @given(
        last_closes=st.lists(
            st.floats(min_value=80.0, max_value=200.0),
            min_size=2,
            max_size=8,
            unique=True,
        )
    )
    @settings(max_examples=100)
    def test_property_3_monotonic_score_order(self, last_closes: list[float]) -> None:
        entries = [
            _make_entry(
                strategy_name="strat_a",
                symbol=f"SYM_{i}",
                last_close=lc,
                arrival_order=i,
            )
            for i, lc in enumerate(last_closes)
        ]
        config = _make_config(weights=_DEFAULT_WEIGHTS)
        summaries = {"strat_a": _make_summary("strat_a", available=Decimal("9999999"))}

        submissions, audit = _run_cycle(entries, config, summaries)

        # Re-score submissions to verify monotonicity
        scores = [
            compute_composite_score(e.close, e.high, e.low, _DEFAULT_WEIGHTS, _DEFAULT_LOOKBACKS) for e in submissions
        ]
        for i in range(len(scores) - 1):
            assert scores[i] >= scores[i + 1], (
                f"Score at position {i} ({scores[i]}) < score at position {i + 1} ({scores[i + 1]})"
            )


# ═══════════════════════════════════════════════════════════════════════════════
# Property 4: Tiebreaker determinism
# ═══════════════════════════════════════════════════════════════════════════════


class TestProperty4TiebreakerDeterminism:
    """For any Signal_Batch where two or more signals share the same
    Composite_Score, the submission order among tied signals is
    deterministic: sorted by (strategy_name, symbol) ascending.

    Validates: Requirements 4.3.
    """

    def test_property_4_identical_scores_alphabetical_order(self) -> None:
        """Signals with same close arrays (same score) sorted by symbol."""
        entries = [
            _make_entry(strategy_name="strat_a", symbol="MSFT", arrival_order=0, last_close=120.0),
            _make_entry(strategy_name="strat_a", symbol="AAPL", arrival_order=1, last_close=120.0),
            _make_entry(strategy_name="strat_a", symbol="GOOG", arrival_order=2, last_close=120.0),
        ]
        summaries = {"strat_a": _make_summary("strat_a", available=Decimal("9999999"))}
        subs, _ = _run_cycle(entries, summaries=summaries)

        symbols = [getattr(e.contract, "symbol", "") for e in subs]
        assert symbols == ["AAPL", "GOOG", "MSFT"]

    def test_property_4_deterministic_across_runs(self) -> None:
        """Running the same inputs twice produces identical output order."""
        entries = [
            _make_entry(strategy_name="strat_a", symbol=f"S{i}", arrival_order=i, last_close=120.0) for i in range(5)
        ]
        summaries = {"strat_a": _make_summary("strat_a", available=Decimal("9999999"))}
        subs_a, _ = _run_cycle(entries, summaries=summaries)
        subs_b, _ = _run_cycle(entries, summaries=summaries)

        syms_a = [getattr(e.contract, "symbol", "") for e in subs_a]
        syms_b = [getattr(e.contract, "symbol", "") for e in subs_b]
        assert syms_a == syms_b


# ═══════════════════════════════════════════════════════════════════════════════
# Property 5: Capital estimation uses Decimal exclusively
# ═══════════════════════════════════════════════════════════════════════════════


class TestProperty5DecimalCapital:
    """For any RankingCycle execution, all intermediate values in the
    capital estimation chain are decimal.Decimal instances.

    Validates: Requirements 4.4.
    """

    @given(
        price=st.floats(min_value=1.0, max_value=5000.0),
        qty=st.floats(min_value=1.0, max_value=1000.0),
    )
    @settings(max_examples=50)
    def test_property_5_notional_matches_decimal_arithmetic(self, price: float, qty: float) -> None:
        """Submitted entries' notional is consistent with Decimal arithmetic."""
        from src.core.precision import to_execution_decimal

        entry = _make_entry(
            strategy_name="s", symbol="AAPL", last_price=price, qty=qty, arrival_order=0, last_close=115.0
        )
        entry2 = _make_entry(
            strategy_name="s", symbol="MSFT", last_price=price, qty=qty, arrival_order=1, last_close=110.0
        )
        summaries = {"s": _make_summary("s", available=Decimal("99999999"))}
        subs, audit = _run_cycle([entry, entry2], summaries=summaries)

        for record in audit:
            if record.outcome == "submitted":
                expected_notional = float(to_execution_decimal(qty) * to_execution_decimal(price))
                assert record.estimated_notional == pytest.approx(expected_notional, rel=1e-10)


# ═══════════════════════════════════════════════════════════════════════════════
# Property 6: Capital exhaustion is conservative
# ═══════════════════════════════════════════════════════════════════════════════


class TestProperty6CapitalConservation:
    """For any RankingCycle, the total estimated notional of signals marked
    outcome="submitted" does not exceed the strategy's available capital.

    Validates: Requirements 4.4, 4.5.
    """

    @given(
        available=st.integers(min_value=100, max_value=100000).map(Decimal),
        n_entries=st.integers(min_value=2, max_value=8),
    )
    @settings(max_examples=100)
    def test_property_6_total_notional_within_budget(self, available: Decimal, n_entries: int) -> None:
        entries = [
            _make_entry(
                strategy_name="strat_a",
                symbol=f"SYM_{i}",
                last_price=50.0,
                qty=float(i + 1) * 10.0,
                arrival_order=i,
                last_close=100.0 + float(i),
            )
            for i in range(n_entries)
        ]
        summaries = {"strat_a": _make_summary("strat_a", available=available)}
        subs, audit = _run_cycle(entries, summaries=summaries)

        total_submitted_notional = Decimal("0")
        for record in audit:
            if record.outcome == "submitted":
                total_submitted_notional += Decimal(str(record.estimated_notional))

        assert total_submitted_notional <= available


# ═══════════════════════════════════════════════════════════════════════════════
# Property 7: Disabled ranking preserves arrival order
# ═══════════════════════════════════════════════════════════════════════════════


class TestProperty7DisabledPassThrough:
    """For any Signal_Batch processed when ranking.enabled=False, the
    submission order is identical to the arrival_order field, with no
    reordering, no scoring, and no audit rows written.

    Validates: Requirements 1.1, 1.5.
    """

    @given(n=st.integers(min_value=2, max_value=10))
    @settings(max_examples=50)
    def test_property_7_arrival_order_preserved(self, n: int) -> None:
        entries = [
            _make_entry(
                strategy_name="strat_a",
                symbol=f"SYM_{i}",
                arrival_order=n - 1 - i,
                last_close=100.0 + float(i),
            )
            for i in range(n)
        ]
        config = _make_config(enabled=False)
        subs, audit = _run_cycle(entries, config)

        assert audit == []
        arrival_orders = [e.arrival_order for e in subs]
        assert arrival_orders == sorted(arrival_orders)


# ═══════════════════════════════════════════════════════════════════════════════
# Property 8: Single-signal bypass
# ═══════════════════════════════════════════════════════════════════════════════


class TestProperty8SingleSignalBypass:
    """For any Signal_Batch containing exactly one non-flat signal, that
    signal is forwarded without computing a Composite_Score and without
    writing any signal_rankings audit rows.

    Validates: Requirements 1.4.
    """

    @given(last_close=st.floats(min_value=80.0, max_value=200.0))
    @settings(max_examples=50)
    def test_property_8_single_signal_no_audit(self, last_close: float) -> None:
        entry = _make_entry(last_close=last_close)
        subs, audit = _run_cycle([entry])

        assert len(subs) == 1
        assert subs[0] is entry
        assert audit == []


# ═══════════════════════════════════════════════════════════════════════════════
# Property 17: Per-strategy parameter override fallback
# ═══════════════════════════════════════════════════════════════════════════════


class TestProperty17ParameterOverrideFallback:
    """For any strategy with a ranking_weights override containing a
    subset of the recognized keys, the missing keys resolve to the
    global config value.

    Validates: Requirements 3.3, 3.4, 3.7, 3.8, 3.9.
    """

    def test_property_17_partial_weight_override(self) -> None:
        """Override only 'momentum' -- others fall back to global."""
        entries = [
            _make_entry(strategy_name="strat_a", symbol="AAPL", arrival_order=0, last_close=120.0),
            _make_entry(strategy_name="strat_a", symbol="MSFT", arrival_order=1, last_close=130.0),
        ]
        config = _make_config(weights={"momentum": 0.4, "strength": 0.3, "vol_adj_return": 0.3})
        params = {
            "strat_a": {"ranking_weights": {"momentum": 0.9}},
        }
        summaries = {"strat_a": _make_summary("strat_a", available=Decimal("999999"))}

        cycle = RankingCycle(
            entries=entries,
            ranking_config=config,
            capital_summaries=summaries,
            strategy_parameters=params,
            kill_switch_active=False,
            cycle_id="test",
        )

        resolved = cycle._resolve_weights("strat_a")
        assert resolved["momentum"] == 0.9
        assert resolved["strength"] == 0.3
        assert resolved["vol_adj_return"] == 0.3

    def test_property_17_partial_lookback_override(self) -> None:
        """Override only one lookback key -- others fall back to global."""
        config = _make_config(
            lookbacks={
                "momentum_period": 10,
                "strength_rsi_period": 10,
                "strength_adx_period": 10,
                "vol_adj_atr_period": 10,
                "vol_adj_return_period": 10,
            }
        )
        params = {
            "strat_a": {"ranking_lookback_periods": {"momentum_period": 20}},
        }
        cycle = RankingCycle(
            entries=[],
            ranking_config=config,
            capital_summaries={},
            strategy_parameters=params,
            kill_switch_active=False,
            cycle_id="test",
        )
        resolved = cycle._resolve_lookbacks("strat_a")
        assert resolved["momentum_period"] == 20
        assert resolved["strength_rsi_period"] == 10

    def test_property_17_invalid_override_falls_back(self, caplog: pytest.LogCaptureFixture) -> None:
        """Invalid per-strategy weight (negative) falls back to global with WARNING."""
        config = _make_config(weights={"momentum": 0.4, "strength": 0.3, "vol_adj_return": 0.3})
        params = {"strat_a": {"ranking_weights": {"momentum": -1.0}}}

        cycle = RankingCycle(
            entries=[],
            ranking_config=config,
            capital_summaries={},
            strategy_parameters=params,
            kill_switch_active=False,
            cycle_id="test",
        )
        with caplog.at_level(logging.WARNING):
            resolved = cycle._resolve_weights("strat_a")

        assert resolved["momentum"] == 0.4
        assert "Invalid per-strategy" in caplog.text

    def test_property_17_unrecognised_key_warns(self, caplog: pytest.LogCaptureFixture) -> None:
        """Unrecognised per-strategy weight key produces WARNING."""
        config = _make_config()
        params = {"strat_a": {"ranking_weights": {"custom_key": 0.5}}}

        cycle = RankingCycle(
            entries=[],
            ranking_config=config,
            capital_summaries={},
            strategy_parameters=params,
            kill_switch_active=False,
            cycle_id="test",
        )
        with caplog.at_level(logging.WARNING):
            cycle._resolve_weights("strat_a")

        assert "Unrecognised" in caplog.text


# ═══════════════════════════════════════════════════════════════════════════════
# Property 18: Tier 2 per-strategy ceiling
# ═══════════════════════════════════════════════════════════════════════════════


class TestProperty18Tier2PerStrategyCeiling:
    """For any Tier 2 execution with cross_strategy_enabled=true, a
    single strategy's total submitted notional across all its accepted
    Tier 2 signals does not exceed that strategy's own allocated capital.

    Validates: Requirements 5.6.
    """

    def test_property_18_strategy_cap_respected(self) -> None:
        """Strategy A has allocated=500 but account has 999999 -- A's total capped at 500."""
        entries = [
            _make_entry(strategy_name="strat_a", symbol=f"S{i}", last_price=100.0, qty=3.0, arrival_order=i)
            for i in range(5)
        ]
        config = _make_config(cross_strategy=True, priority=["strat_a"])
        summaries = {
            "strat_a": CapitalSummary(
                strategy_name="strat_a",
                weight=Decimal("0.1"),
                allocated=Decimal("500"),
                exposure=Decimal("0"),
                available=Decimal("500"),
            ),
        }
        subs, audit = _run_cycle(entries, config, summaries)

        total_notional = Decimal("0")
        for record in audit:
            if record.outcome == "submitted":
                total_notional += Decimal(str(record.estimated_notional))

        assert total_notional <= Decimal("500")


# ═══════════════════════════════════════════════════════════════════════════════
# Unit tests: RankingCycle
# ═══════════════════════════════════════════════════════════════════════════════


class TestRankingCycleUnit:
    """Unit tests for RankingCycle covering specific scenarios."""

    def test_tier1_capital_fits_two_of_three(self) -> None:
        """3 signals, capital fits only 2 -- highest-scored 2 submitted."""
        entries = [
            _make_entry(strategy_name="s", symbol="A", last_price=100.0, qty=10.0, arrival_order=0, last_close=130.0),
            _make_entry(strategy_name="s", symbol="B", last_price=100.0, qty=10.0, arrival_order=1, last_close=120.0),
            _make_entry(strategy_name="s", symbol="C", last_price=100.0, qty=10.0, arrival_order=2, last_close=110.0),
        ]
        # Each signal costs 10 * 100 = 1000. Available = 2000 -> fits 2
        summaries = {"s": _make_summary("s", available=Decimal("2000"))}
        subs, audit = _run_cycle(entries, summaries=summaries)

        assert len(subs) == 2
        submitted_symbols = {getattr(e.contract, "symbol", "") for e in subs}
        assert "A" in submitted_symbols
        assert "B" in submitted_symbols

    def test_tier1_skip_and_continue(self) -> None:
        """Rank 2 too expensive, rank 3 fits (lower notional)."""
        entries = [
            _make_entry(strategy_name="s", symbol="A", last_price=100.0, qty=5.0, arrival_order=0, last_close=130.0),
            _make_entry(strategy_name="s", symbol="B", last_price=100.0, qty=20.0, arrival_order=1, last_close=120.0),
            _make_entry(strategy_name="s", symbol="C", last_price=100.0, qty=3.0, arrival_order=2, last_close=110.0),
        ]
        # A costs 500, B costs 2000, C costs 300. Available = 900 -> A(500) + C(300) = 800 fits
        summaries = {"s": _make_summary("s", available=Decimal("900"))}
        subs, audit = _run_cycle(entries, summaries=summaries)

        submitted_symbols = [getattr(e.contract, "symbol", "") for e in subs]
        assert "A" in submitted_symbols
        assert "C" in submitted_symbols
        assert "B" not in submitted_symbols

        # Verify B was capital_exhausted
        b_audit = [a for a in audit if a.symbol == "B"]
        assert len(b_audit) == 1
        assert b_audit[0].outcome == "capital_exhausted"

    def test_tier1_available_zero_all_skipped(self) -> None:
        """available <= 0 skips all signals with capital_exhausted (Req 4.10)."""
        entries = [
            _make_entry(strategy_name="s", symbol="A", arrival_order=0),
            _make_entry(strategy_name="s", symbol="B", arrival_order=1),
        ]
        summaries = {"s": _make_summary("s", available=Decimal("0"))}
        subs, audit = _run_cycle(entries, summaries=summaries)

        assert subs == []
        assert all(a.outcome == "capital_exhausted" for a in audit)

    def test_tier1_key_error_skips_all_and_logs_critical(self, caplog: pytest.LogCaptureFixture) -> None:
        """KeyError from CapitalAllocator -> CRITICAL log, all skipped (Req 4.11)."""
        entries = [
            _make_entry(strategy_name="unknown_strat", symbol="A", arrival_order=0),
            _make_entry(strategy_name="unknown_strat", symbol="B", arrival_order=1, last_close=120.0),
        ]
        # No summary for 'unknown_strat'
        summaries: dict[str, CapitalSummary] = {}
        with caplog.at_level(logging.CRITICAL):
            subs, audit = _run_cycle(entries, summaries=summaries)

        assert subs == []
        assert len(audit) == 2
        assert all(a.outcome == "capital_config_missing" for a in audit)
        assert "unknown_strat" in caplog.text

    def test_tier1_key_error_fires_notification(self) -> None:
        """KeyError fires HIGH-priority notification via notifier (Req 4.11)."""
        entries = [
            _make_entry(strategy_name="orphan", symbol="A", arrival_order=0),
            _make_entry(strategy_name="orphan", symbol="B", arrival_order=1, last_close=120.0),
        ]
        notifier = MagicMock()
        _run_cycle(entries, summaries={}, notifier=notifier)

        notifier.notify.assert_called_once()
        severity, event, text, strategy = notifier.notify.call_args.args
        assert (severity, event, strategy) == ("CRITICAL", "strategy_skipped", "orphan")
        assert "'orphan' has no weight" in text

    def test_tier1_price_unavailable_skipped(self) -> None:
        """last_price=0.0 -> signal skipped as price_unavailable (Req 4.9)."""
        entries = [
            _make_entry(strategy_name="s", symbol="A", last_price=0.0, arrival_order=0),
            _make_entry(strategy_name="s", symbol="B", last_price=100.0, arrival_order=1, last_close=120.0),
        ]
        summaries = {"s": _make_summary("s")}
        subs, audit = _run_cycle(entries, summaries=summaries)

        submitted_symbols = [getattr(e.contract, "symbol", "") for e in subs]
        assert "A" not in submitted_symbols
        assert "B" in submitted_symbols
        a_audit = [a for a in audit if a.symbol == "A"]
        assert a_audit[0].outcome == "price_unavailable"

    def test_tier2_strategy_priority_ordering(self) -> None:
        """Listed strategies get first claim on capital (Req 5.1, 5.3)."""
        entries = [
            _make_entry(strategy_name="strat_c", symbol="C1", last_price=100.0, qty=10.0, arrival_order=0),
            _make_entry(strategy_name="strat_a", symbol="A1", last_price=100.0, qty=10.0, arrival_order=1),
            _make_entry(strategy_name="strat_b", symbol="B1", last_price=100.0, qty=10.0, arrival_order=2),
        ]
        config = _make_config(cross_strategy=True, priority=["strat_b", "strat_a"])
        summaries = {
            "strat_a": _make_summary("strat_a", available=Decimal("5000"), allocated=Decimal("5000")),
            "strat_b": _make_summary("strat_b", available=Decimal("5000"), allocated=Decimal("5000")),
            "strat_c": _make_summary("strat_c", available=Decimal("5000"), allocated=Decimal("5000")),
        }
        subs, audit = _run_cycle(entries, config, summaries)

        strat_order = [e.strategy_name for e in subs]
        # strat_b first (priority), then strat_a (priority), then strat_c (unlisted)
        assert strat_order == ["strat_b", "strat_a", "strat_c"]

    def test_tier2_unlisted_strategies_alphabetical(self) -> None:
        """Unlisted strategies appended in alphabetical order (Req 5.4)."""
        entries = [
            _make_entry(strategy_name="zulu", symbol="Z1", last_price=100.0, qty=5.0, arrival_order=0),
            _make_entry(strategy_name="alpha", symbol="A1", last_price=100.0, qty=5.0, arrival_order=1),
            _make_entry(strategy_name="mike", symbol="M1", last_price=100.0, qty=5.0, arrival_order=2),
        ]
        config = _make_config(cross_strategy=True, priority=[])
        summaries = {
            "alpha": _make_summary("alpha", available=Decimal("5000"), allocated=Decimal("5000")),
            "mike": _make_summary("mike", available=Decimal("5000"), allocated=Decimal("5000")),
            "zulu": _make_summary("zulu", available=Decimal("5000"), allocated=Decimal("5000")),
        }
        subs, _ = _run_cycle(entries, config, summaries)

        strat_order = [e.strategy_name for e in subs]
        assert strat_order == ["alpha", "mike", "zulu"]

    def test_per_strategy_lookback_override_partial(self) -> None:
        """Partial lookback override fills missing keys from global."""
        config = _make_config(
            lookbacks={
                "momentum_period": 10,
                "strength_rsi_period": 10,
                "strength_adx_period": 10,
                "vol_adj_atr_period": 10,
                "vol_adj_return_period": 10,
            }
        )
        params = {"s": {"ranking_lookback_periods": {"momentum_period": 25}}}

        cycle = RankingCycle(
            entries=[],
            ranking_config=config,
            capital_summaries={},
            strategy_parameters=params,
            kill_switch_active=False,
            cycle_id="t",
        )
        resolved = cycle._resolve_lookbacks("s")
        assert resolved["momentum_period"] == 25
        assert resolved["strength_rsi_period"] == 10
        assert resolved["vol_adj_atr_period"] == 10

    def test_per_strategy_weight_unrecognised_key_warns(self, caplog: pytest.LogCaptureFixture) -> None:
        """Unrecognised per-strategy weight key logs WARNING (Req 3.9)."""
        params = {"s": {"ranking_weights": {"bad_key": 0.5}}}
        cycle = RankingCycle(
            entries=[],
            ranking_config=_make_config(),
            capital_summaries={},
            strategy_parameters=params,
            kill_switch_active=False,
            cycle_id="t",
        )
        with caplog.at_level(logging.WARNING):
            cycle._resolve_weights("s")
        assert "Unrecognised" in caplog.text

    def test_kill_switch_active_zero_submissions(self) -> None:
        """Kill switch active -> zero submissions, CRITICAL log (EC-5)."""
        entries = [_make_entry(arrival_order=0), _make_entry(arrival_order=1, symbol="B")]
        subs, audit = _run_cycle(entries, kill_switch=True)
        assert subs == []
        assert audit == []

    def test_empty_batch_no_processing(self) -> None:
        """Empty batch -> no processing, no audit (EC-1)."""
        subs, audit = _run_cycle([])
        assert subs == []
        assert audit == []

    def test_single_signal_forwarded_no_audit(self) -> None:
        """Single-signal batch forwarded without scoring or audit (Req 1.4 / EC-2)."""
        entry = _make_entry()
        subs, audit = _run_cycle([entry])
        assert len(subs) == 1
        assert subs[0] is entry
        assert audit == []

    def test_identical_scores_deterministic_tiebreaker(self) -> None:
        """Same scores produce (strategy_name, symbol) alphabetical order (EC-3)."""
        entries = [
            _make_entry(strategy_name="s", symbol="ZZZ", arrival_order=0, last_close=120.0),
            _make_entry(strategy_name="s", symbol="AAA", arrival_order=1, last_close=120.0),
            _make_entry(strategy_name="s", symbol="MMM", arrival_order=2, last_close=120.0),
        ]
        summaries = {"s": _make_summary("s", available=Decimal("999999"))}
        subs, _ = _run_cycle(entries, summaries=summaries)

        symbols = [getattr(e.contract, "symbol", "") for e in subs]
        assert symbols == ["AAA", "MMM", "ZZZ"]


# ═══════════════════════════════════════════════════════════════════════════════
# Dataclass construction sanity checks
# ═══════════════════════════════════════════════════════════════════════════════


class TestDataclassConstruction:
    """Basic construction and immutability checks for data models."""

    def test_batch_entry_frozen(self) -> None:
        entry = _make_entry()
        with pytest.raises(AttributeError):
            entry.strategy_name = "other"  # type: ignore[misc]

    def test_universe_delta_entry_frozen(self) -> None:
        ude = UniverseDeltaEntry(
            strategy_name="u",
            symbol="X",
            action="BUY",
            quantity=10.0,
            limit_price=50.0,
            target_weight=0.05,
            signal=_make_signal(),
            contract=_MockContract("X"),
            is_exit=False,
            bracket_policy=None,
            rebalance_id="r1",
        )
        with pytest.raises(AttributeError):
            ude.symbol = "Y"  # type: ignore[misc]

    def test_ranked_signal_frozen(self) -> None:
        rs = RankedSignal(
            ranking_cycle_id="c",
            bar_timestamp="t",
            timeframe="5 mins",
            strategy_name="s",
            strategy_type="single_symbol",
            symbol="X",
            signal_direction=1,
            raw_score=0.5,
            rank_position=1,
            outcome="submitted",
            estimated_notional=1000.0,
            available_capital=5000.0,
            tier=1,
            created_at="now",
        )
        with pytest.raises(AttributeError):
            rs.outcome = "other"  # type: ignore[misc]


# ═══════════════════════════════════════════════════════════════════════════════
# Property 9: Universe exit-before-entry ordering
# ═══════════════════════════════════════════════════════════════════════════════


class TestProperty9UniverseExitBeforeEntry:
    """Validates: Requirements 6.3."""

    def test_property_9_exits_before_entries(self) -> None:
        async def _run() -> None:
            submissions: list[str] = []

            async def _mock_submit(**kwargs: Any) -> None:
                submissions.append(kwargs.get("contract", _MockContract()).symbol)

            from src.core.config import SystemConfig

            sys_cfg = SystemConfig(ranking={"enabled": True, "universe_ranking_enabled": True})
            em = MagicMock()
            em.submit_signal = _mock_submit
            ranker = SignalRanker(
                config=sys_cfg,
                capital_allocator=MagicMock(),
                execution_manager=em,
                kill_switch_event=asyncio.Event(),
            )

            entries = [
                UniverseDeltaEntry(
                    strategy_name="u",
                    symbol="ENTRY_A",
                    action="BUY",
                    quantity=10.0,
                    limit_price=100.0,
                    target_weight=0.05,
                    signal=_make_signal(),
                    contract=_MockContract("ENTRY_A"),
                    is_exit=False,
                    bracket_policy=None,
                    rebalance_id="r1",
                ),
                UniverseDeltaEntry(
                    strategy_name="u",
                    symbol="EXIT_B",
                    action="SELL",
                    quantity=10.0,
                    limit_price=100.0,
                    target_weight=0.10,
                    signal=_make_signal(-1),
                    contract=_MockContract("EXIT_B"),
                    is_exit=True,
                    bracket_policy=None,
                    rebalance_id="r1",
                ),
                UniverseDeltaEntry(
                    strategy_name="u",
                    symbol="ENTRY_C",
                    action="BUY",
                    quantity=10.0,
                    limit_price=100.0,
                    target_weight=0.03,
                    signal=_make_signal(),
                    contract=_MockContract("ENTRY_C"),
                    is_exit=False,
                    bracket_policy=None,
                    rebalance_id="r1",
                ),
                UniverseDeltaEntry(
                    strategy_name="u",
                    symbol="EXIT_D",
                    action="SELL",
                    quantity=10.0,
                    limit_price=100.0,
                    target_weight=0.08,
                    signal=_make_signal(-1),
                    contract=_MockContract("EXIT_D"),
                    is_exit=True,
                    bracket_policy=None,
                    rebalance_id="r1",
                ),
            ]

            await ranker.rank_universe_orders("u", entries, _BAR_TIME)

            exit_idx = [i for i, s in enumerate(submissions) if s.startswith("EXIT")]
            entry_idx = [i for i, s in enumerate(submissions) if s.startswith("ENTRY")]
            assert max(exit_idx) < min(entry_idx)

        asyncio.run(_run())


# ═══════════════════════════════════════════════════════════════════════════════
# Property 10: Universe absolute-weight ranking
# ═══════════════════════════════════════════════════════════════════════════════


class TestProperty10UniverseWeightRanking:
    """Validates: Requirements 6.1."""

    def test_property_10_weight_descending_order(self) -> None:
        async def _run() -> None:
            submissions: list[str] = []

            async def _mock_submit(**kwargs: Any) -> None:
                submissions.append(kwargs.get("contract", _MockContract()).symbol)

            from src.core.config import SystemConfig

            sys_cfg = SystemConfig(ranking={"enabled": True, "universe_ranking_enabled": True})
            em = MagicMock()
            em.submit_signal = _mock_submit
            ranker = SignalRanker(
                config=sys_cfg,
                capital_allocator=MagicMock(),
                execution_manager=em,
                kill_switch_event=asyncio.Event(),
            )

            entries = [
                UniverseDeltaEntry(
                    strategy_name="u",
                    symbol="LOW",
                    action="BUY",
                    quantity=5.0,
                    limit_price=50.0,
                    target_weight=0.01,
                    signal=_make_signal(),
                    contract=_MockContract("LOW"),
                    is_exit=False,
                    bracket_policy=None,
                    rebalance_id="r",
                ),
                UniverseDeltaEntry(
                    strategy_name="u",
                    symbol="HIGH",
                    action="BUY",
                    quantity=5.0,
                    limit_price=50.0,
                    target_weight=0.10,
                    signal=_make_signal(),
                    contract=_MockContract("HIGH"),
                    is_exit=False,
                    bracket_policy=None,
                    rebalance_id="r",
                ),
                UniverseDeltaEntry(
                    strategy_name="u",
                    symbol="MID",
                    action="BUY",
                    quantity=5.0,
                    limit_price=50.0,
                    target_weight=0.05,
                    signal=_make_signal(),
                    contract=_MockContract("MID"),
                    is_exit=False,
                    bracket_policy=None,
                    rebalance_id="r",
                ),
            ]
            await ranker.rank_universe_orders("u", entries, _BAR_TIME)
            assert submissions == ["HIGH", "MID", "LOW"]

        asyncio.run(_run())


# ═══════════════════════════════════════════════════════════════════════════════
# Property 12: Audit completeness
# ═══════════════════════════════════════════════════════════════════════════════


class TestProperty12AuditCompleteness:
    """Validates: Requirements 8.1, 8.2."""

    def test_property_12_audit_row_per_signal(self, tmp_path: Path) -> None:
        async def _run() -> None:
            import sqlite3

            db_path = tmp_path / "audit.sqlite"
            from src.core.config import SystemConfig

            sys_cfg = SystemConfig(ranking={"enabled": True})
            em = MagicMock()
            em.submit_signal = AsyncMock()
            allocator = MagicMock()
            allocator.get_all_summaries.return_value = {
                "s": _make_summary("s", available=Decimal("999999")),
            }
            ranker = SignalRanker(
                config=sys_cfg,
                capital_allocator=allocator,
                execution_manager=em,
                kill_switch_event=asyncio.Event(),
                audit_db_path=db_path,
            )
            ranker.initialize_db()
            ranker.set_active_count("5 mins", 3)

            entries_p12 = [
                _make_entry(strategy_name="s", symbol=f"S{i}", arrival_order=i, last_close=100.0 + i) for i in range(3)
            ]
            await asyncio.gather(*(ranker.enqueue(e) for e in entries_p12))

            conn = sqlite3.connect(str(db_path))
            row_count = conn.execute("SELECT COUNT(*) FROM signal_rankings").fetchone()[0]
            conn.close()
            assert row_count == 3

        asyncio.run(_run())


# ═══════════════════════════════════════════════════════════════════════════════
# Property 15: Kill switch aborts all submissions
# ═══════════════════════════════════════════════════════════════════════════════


class TestProperty15KillSwitchAbort:
    """Validates: Requirements 4.7."""

    def test_property_15_kill_switch_zero_submissions(self) -> None:
        async def _run() -> None:
            from src.core.config import SystemConfig

            sys_cfg = SystemConfig(ranking={"enabled": True})
            em = MagicMock()
            em.submit_signal = AsyncMock()
            allocator = MagicMock()
            allocator.get_all_summaries.return_value = {
                "s": _make_summary("s", available=Decimal("999999")),
            }
            kill = asyncio.Event()
            kill.set()
            ranker = SignalRanker(
                config=sys_cfg,
                capital_allocator=allocator,
                execution_manager=em,
                kill_switch_event=kill,
            )
            ranker.set_active_count("5 mins", 2)

            await asyncio.gather(
                ranker.enqueue(_make_entry(strategy_name="s", symbol="A", arrival_order=0)),
                ranker.enqueue(_make_entry(strategy_name="s", symbol="B", arrival_order=1, last_close=120.0)),
            )

            em.submit_signal.assert_not_called()

        asyncio.run(_run())


# ═══════════════════════════════════════════════════════════════════════════════
# Unit tests: SignalRanker
# ═══════════════════════════════════════════════════════════════════════════════


class TestSignalRankerUnit:
    """Unit tests for SignalRanker async coordinator."""

    def test_batch_completes_on_expected_count(self) -> None:
        """2 signals + 1 skip -> batch triggers when received == expected."""

        async def _run() -> None:
            from src.core.config import SystemConfig

            sys_cfg = SystemConfig(ranking={"enabled": True})
            em = MagicMock()
            em.submit_signal = AsyncMock()
            allocator = MagicMock()
            allocator.get_all_summaries.return_value = {
                "s": _make_summary("s", available=Decimal("999999")),
            }
            ranker = SignalRanker(
                config=sys_cfg,
                capital_allocator=allocator,
                execution_manager=em,
                kill_switch_event=asyncio.Event(),
            )
            ranker.set_active_count("5 mins", 3)

            await asyncio.gather(
                ranker.enqueue(_make_entry(strategy_name="s", symbol="A", arrival_order=0, last_close=130.0)),
                ranker.enqueue(_make_entry(strategy_name="s", symbol="B", arrival_order=1, last_close=120.0)),
                ranker.notify_skip("5 mins", _BAR_TIME),
            )

            assert em.submit_signal.call_count == 2

        asyncio.run(_run())

    def test_pass_through_when_disabled(self) -> None:
        """ranking.enabled=False -> submit_signal called immediately."""

        async def _run() -> None:
            from src.core.config import SystemConfig

            sys_cfg = SystemConfig(ranking={"enabled": False})
            em = MagicMock()
            em.submit_signal = AsyncMock()
            ranker = SignalRanker(
                config=sys_cfg,
                capital_allocator=MagicMock(),
                execution_manager=em,
                kill_switch_event=asyncio.Event(),
            )
            await ranker.enqueue(_make_entry())
            em.submit_signal.assert_called_once()

        asyncio.run(_run())

    def test_notify_skip_noop_when_disabled(self) -> None:
        """ranking.enabled=False -> notify_skip is a no-op."""

        async def _run() -> None:
            from src.core.config import SystemConfig

            sys_cfg = SystemConfig(ranking={"enabled": False})
            ranker = SignalRanker(
                config=sys_cfg,
                capital_allocator=MagicMock(),
                execution_manager=MagicMock(),
                kill_switch_event=asyncio.Event(),
            )
            await ranker.notify_skip("5 mins", _BAR_TIME)
            assert ranker._batches == {}

        asyncio.run(_run())

    def test_universe_ranking_disabled_original_order(self) -> None:
        """universe_ranking_enabled=False -> submit in original order."""

        async def _run() -> None:
            submissions: list[str] = []

            async def _mock_submit(**kwargs: Any) -> None:
                submissions.append(kwargs.get("contract", _MockContract()).symbol)

            from src.core.config import SystemConfig

            sys_cfg = SystemConfig(ranking={"enabled": True, "universe_ranking_enabled": False})
            em = MagicMock()
            em.submit_signal = _mock_submit
            ranker = SignalRanker(
                config=sys_cfg,
                capital_allocator=MagicMock(),
                execution_manager=em,
                kill_switch_event=asyncio.Event(),
            )
            entries = [
                UniverseDeltaEntry(
                    strategy_name="u",
                    symbol="C",
                    action="BUY",
                    quantity=5.0,
                    limit_price=50.0,
                    target_weight=0.01,
                    signal=_make_signal(),
                    contract=_MockContract("C"),
                    is_exit=False,
                    bracket_policy=None,
                    rebalance_id="r",
                ),
                UniverseDeltaEntry(
                    strategy_name="u",
                    symbol="A",
                    action="BUY",
                    quantity=5.0,
                    limit_price=50.0,
                    target_weight=0.10,
                    signal=_make_signal(),
                    contract=_MockContract("A"),
                    is_exit=False,
                    bracket_policy=None,
                    rebalance_id="r",
                ),
            ]
            await ranker.rank_universe_orders("u", entries, _BAR_TIME)
            assert submissions == ["C", "A"]

        asyncio.run(_run())

    def test_universe_equal_weights_symbol_tiebreaker(self) -> None:
        """Equal target_weight -> symbol name ascending tiebreaker (Req 6.1)."""

        async def _run() -> None:
            submissions: list[str] = []

            async def _mock_submit(**kwargs: Any) -> None:
                submissions.append(kwargs.get("contract", _MockContract()).symbol)

            from src.core.config import SystemConfig

            sys_cfg = SystemConfig(ranking={"enabled": True, "universe_ranking_enabled": True})
            em = MagicMock()
            em.submit_signal = _mock_submit
            ranker = SignalRanker(
                config=sys_cfg,
                capital_allocator=MagicMock(),
                execution_manager=em,
                kill_switch_event=asyncio.Event(),
            )
            entries = [
                UniverseDeltaEntry(
                    strategy_name="u",
                    symbol="ZZZ",
                    action="BUY",
                    quantity=5.0,
                    limit_price=50.0,
                    target_weight=0.05,
                    signal=_make_signal(),
                    contract=_MockContract("ZZZ"),
                    is_exit=False,
                    bracket_policy=None,
                    rebalance_id="r",
                ),
                UniverseDeltaEntry(
                    strategy_name="u",
                    symbol="AAA",
                    action="BUY",
                    quantity=5.0,
                    limit_price=50.0,
                    target_weight=0.05,
                    signal=_make_signal(),
                    contract=_MockContract("AAA"),
                    is_exit=False,
                    bracket_policy=None,
                    rebalance_id="r",
                ),
            ]
            await ranker.rank_universe_orders("u", entries, _BAR_TIME)
            assert submissions == ["AAA", "ZZZ"]

        asyncio.run(_run())

    def test_audit_db_write_and_columns(self, tmp_path: Path) -> None:
        """Verify rows inserted with correct column values."""

        async def _run() -> None:
            import sqlite3

            db_path = tmp_path / "audit.sqlite"
            from src.core.config import SystemConfig

            sys_cfg = SystemConfig(ranking={"enabled": True})
            em = MagicMock()
            em.submit_signal = AsyncMock()
            allocator = MagicMock()
            allocator.get_all_summaries.return_value = {
                "s": _make_summary("s", available=Decimal("999999")),
            }
            ranker = SignalRanker(
                config=sys_cfg,
                capital_allocator=allocator,
                execution_manager=em,
                kill_switch_event=asyncio.Event(),
                audit_db_path=db_path,
            )
            ranker.initialize_db()
            ranker.set_active_count("5 mins", 2)

            await asyncio.gather(
                ranker.enqueue(_make_entry(strategy_name="s", symbol="AAPL", arrival_order=0, last_close=130.0)),
                ranker.enqueue(_make_entry(strategy_name="s", symbol="MSFT", arrival_order=1, last_close=120.0)),
            )

            conn = sqlite3.connect(str(db_path))
            rows = conn.execute(
                "SELECT strategy_name, symbol, tier, outcome FROM signal_rankings ORDER BY rank_position"
            ).fetchall()
            conn.close()
            assert len(rows) == 2
            assert all(r[0] == "s" for r in rows)
            assert {r[1] for r in rows} == {"AAPL", "MSFT"}
            assert all(r[2] == 1 for r in rows)

        asyncio.run(_run())

    def test_audit_db_failure_does_not_block_submission(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """SQLite error -> WARNING log, signal submission proceeds (Req 8.4)."""

        async def _run() -> None:
            db_path = tmp_path / "audit.sqlite"
            from src.core.config import SystemConfig

            sys_cfg = SystemConfig(ranking={"enabled": True})
            em = MagicMock()
            em.submit_signal = AsyncMock()
            allocator = MagicMock()
            allocator.get_all_summaries.return_value = {
                "s": _make_summary("s", available=Decimal("999999")),
            }
            ranker = SignalRanker(
                config=sys_cfg,
                capital_allocator=allocator,
                execution_manager=em,
                kill_switch_event=asyncio.Event(),
                audit_db_path=db_path,
            )
            # Do NOT call initialize_db -- forces sqlite error
            ranker.set_active_count("5 mins", 2)

            with caplog.at_level(logging.WARNING):
                await asyncio.gather(
                    ranker.enqueue(_make_entry(strategy_name="s", symbol="A", arrival_order=0, last_close=130.0)),
                    ranker.enqueue(_make_entry(strategy_name="s", symbol="B", arrival_order=1, last_close=120.0)),
                )

            assert em.submit_signal.call_count == 2
            assert "Audit write failed" in caplog.text

        asyncio.run(_run())

    def test_empty_batch_after_all_skips(self) -> None:
        """All strategies skip -> no ranking cycle, no audit (EC-1 / Req 7.7)."""

        async def _run() -> None:
            from src.core.config import SystemConfig

            sys_cfg = SystemConfig(ranking={"enabled": True})
            em = MagicMock()
            em.submit_signal = AsyncMock()
            allocator = MagicMock()
            allocator.get_all_summaries.return_value = {}
            ranker = SignalRanker(
                config=sys_cfg,
                capital_allocator=allocator,
                execution_manager=em,
                kill_switch_event=asyncio.Event(),
            )
            ranker.set_active_count("5 mins", 3)

            await ranker.notify_skip("5 mins", _BAR_TIME)
            await ranker.notify_skip("5 mins", _BAR_TIME)
            await ranker.notify_skip("5 mins", _BAR_TIME)

            em.submit_signal.assert_not_called()

        asyncio.run(_run())

    def test_single_signal_batch_forwarded(self) -> None:
        """Single-signal batch -> forwarded without scoring or audit (Req 1.4 / EC-2)."""

        async def _run() -> None:
            from src.core.config import SystemConfig

            sys_cfg = SystemConfig(ranking={"enabled": True})
            em = MagicMock()
            em.submit_signal = AsyncMock()
            allocator = MagicMock()
            allocator.get_all_summaries.return_value = {"s": _make_summary("s")}
            ranker = SignalRanker(
                config=sys_cfg,
                capital_allocator=allocator,
                execution_manager=em,
                kill_switch_event=asyncio.Event(),
            )
            ranker.set_active_count("5 mins", 2)

            await asyncio.gather(
                ranker.enqueue(_make_entry(strategy_name="s", symbol="A", arrival_order=0)),
                ranker.notify_skip("5 mins", _BAR_TIME),
            )

            em.submit_signal.assert_called_once()

        asyncio.run(_run())

    def test_shutdown_event_aborts_submissions(self) -> None:
        """Shutdown event during cycle aborts remaining submissions (EC-10)."""

        async def _run() -> None:
            from src.core.config import SystemConfig

            sys_cfg = SystemConfig(ranking={"enabled": True})
            submit_count = 0
            shutdown = asyncio.Event()

            async def _mock_submit(**_kw: Any) -> None:
                nonlocal submit_count
                submit_count += 1
                if submit_count == 1:
                    shutdown.set()

            em = MagicMock()
            em.submit_signal = _mock_submit
            allocator = MagicMock()
            allocator.get_all_summaries.return_value = {
                "s": _make_summary("s", available=Decimal("999999")),
            }
            ranker = SignalRanker(
                config=sys_cfg,
                capital_allocator=allocator,
                execution_manager=em,
                kill_switch_event=asyncio.Event(),
                shutdown_event=shutdown,
            )
            ranker.set_active_count("5 mins", 3)

            entries = [
                _make_entry(strategy_name="s", symbol=f"S{i}", arrival_order=i, last_close=100.0 + i) for i in range(3)
            ]
            await asyncio.gather(*(ranker.enqueue(e) for e in entries))

            assert submit_count == 1

        asyncio.run(_run())

    def test_dry_run_mode_identical_behavior(self) -> None:
        """Dry run mode: ranking + audit identical to live mode (Req 9.1, 9.2)."""

        async def _run() -> None:
            from src.core.config import SystemConfig

            sys_cfg = SystemConfig(
                ibkr={"trading_mode": "dry_run", "port": 4002, "client_id_dry_run": 3},
                storage={
                    "live_state_db": "./data/dry_run_state.sqlite",
                    "audit_db": "./data/dry_run_audit.sqlite",
                },
                ranking={"enabled": True},
            )
            em = MagicMock()
            em.submit_signal = AsyncMock()
            allocator = MagicMock()
            allocator.get_all_summaries.return_value = {
                "s": _make_summary("s", available=Decimal("999999")),
            }
            ranker = SignalRanker(
                config=sys_cfg,
                capital_allocator=allocator,
                execution_manager=em,
                kill_switch_event=asyncio.Event(),
            )
            ranker.set_active_count("5 mins", 2)

            await asyncio.gather(
                ranker.enqueue(_make_entry(strategy_name="s", symbol="A", arrival_order=0, last_close=130.0)),
                ranker.enqueue(_make_entry(strategy_name="s", symbol="B", arrival_order=1, last_close=120.0)),
            )

            assert em.submit_signal.call_count == 2

        asyncio.run(_run())


# ═══════════════════════════════════════════════════════════════════════════════
# Property 14: Unlisted strategies ordered alphabetically after listed
# ═══════════════════════════════════════════════════════════════════════════════


class TestProperty14UnlistedStrategiesLast:
    """For any Tier 2 execution with ``cross_strategy_enabled=true`` and a
    non-empty ``strategy_priority`` list, strategies NOT present in the
    list are submitted AFTER all listed strategies, ordered alphabetically.

    Validates: Tier 2 cross-strategy priority ordering — listed first
    (in priority order), unlisted second (alphabetical).
    """

    def test_property_14_unlisted_after_listed_alphabetical(self) -> None:
        """4 strategies: 2 in priority list, 2 unlisted.

        Priority list: ["strat_beta", "strat_alpha"]
        Unlisted: "strat_delta", "strat_gamma" (alphabetical order)
        Expected submission order: strat_beta, strat_alpha, strat_delta, strat_gamma
        """
        entries = [
            _make_entry(
                strategy_name="strat_gamma",
                symbol="SYM_G",
                last_price=100.0,
                qty=1.0,
                arrival_order=0,
                last_close=115.0,
            ),
            _make_entry(
                strategy_name="strat_alpha",
                symbol="SYM_A",
                last_price=100.0,
                qty=1.0,
                arrival_order=1,
                last_close=115.0,
            ),
            _make_entry(
                strategy_name="strat_delta",
                symbol="SYM_D",
                last_price=100.0,
                qty=1.0,
                arrival_order=2,
                last_close=115.0,
            ),
            _make_entry(
                strategy_name="strat_beta",
                symbol="SYM_B",
                last_price=100.0,
                qty=1.0,
                arrival_order=3,
                last_close=115.0,
            ),
        ]

        config = _make_config(
            cross_strategy=True,
            priority=["strat_beta", "strat_alpha"],
        )
        summaries = {
            "strat_alpha": _make_summary("strat_alpha", available=Decimal("999999")),
            "strat_beta": _make_summary("strat_beta", available=Decimal("999999")),
            "strat_gamma": _make_summary("strat_gamma", available=Decimal("999999")),
            "strat_delta": _make_summary("strat_delta", available=Decimal("999999")),
        }

        subs, audit = _run_cycle(entries, config, summaries)

        strategy_order = [e.strategy_name for e in subs]
        # Listed strategies first in priority order, then unlisted alphabetically.
        assert strategy_order == ["strat_beta", "strat_alpha", "strat_delta", "strat_gamma"]

    def test_property_14_all_unlisted_alphabetical(self) -> None:
        """When priority list is empty, all strategies ordered alphabetically."""
        entries = [
            _make_entry(strategy_name="zebra", symbol="Z", last_price=100.0, qty=1.0, arrival_order=0),
            _make_entry(strategy_name="alpha", symbol="A", last_price=100.0, qty=1.0, arrival_order=1),
            _make_entry(strategy_name="middle", symbol="M", last_price=100.0, qty=1.0, arrival_order=2),
        ]

        config = _make_config(cross_strategy=True, priority=[])
        summaries = {
            "zebra": _make_summary("zebra", available=Decimal("999999")),
            "alpha": _make_summary("alpha", available=Decimal("999999")),
            "middle": _make_summary("middle", available=Decimal("999999")),
        }

        subs, audit = _run_cycle(entries, config, summaries)

        strategy_order = [e.strategy_name for e in subs]
        assert strategy_order == ["alpha", "middle", "zebra"]

    def test_property_14_listed_not_present_skipped(self) -> None:
        """Priority list entries not in the batch are simply skipped."""
        entries = [
            _make_entry(strategy_name="strat_b", symbol="B", last_price=100.0, qty=1.0, arrival_order=0),
            _make_entry(strategy_name="strat_a", symbol="A", last_price=100.0, qty=1.0, arrival_order=1),
        ]

        config = _make_config(
            cross_strategy=True,
            priority=["strat_missing", "strat_b", "strat_also_missing"],
        )
        summaries = {
            "strat_a": _make_summary("strat_a", available=Decimal("999999")),
            "strat_b": _make_summary("strat_b", available=Decimal("999999")),
        }

        subs, audit = _run_cycle(entries, config, summaries)

        strategy_order = [e.strategy_name for e in subs]
        # strat_b is listed (and present), strat_a is unlisted
        assert strategy_order == ["strat_b", "strat_a"]


# ═══════════════════════════════════════════════════════════════════════════════
# T1-4: End-to-end test for per-strategy overrides via SignalRanker.enqueue()
# ═══════════════════════════════════════════════════════════════════════════════


class TestPerStrategyOverridesEndToEnd:
    """Verify per-strategy ranking_weights and ranking_lookback_periods
    overrides flow through SignalRanker.enqueue() → _execute_ranking() →
    RankingCycle._resolve_weights()/_resolve_lookbacks() correctly.

    This exercises the T1-1 wiring fix: ExecutionManager.get_strategy_ranking_params()
    is called (not the non-existent _strategy_params attribute).
    """

    def test_per_strategy_weight_override_via_enqueue(self) -> None:
        """Signals enqueued through SignalRanker use per-strategy weight overrides
        from the strategy instance's parameters dict."""

        async def _run() -> None:
            from src.core.config import SystemConfig

            sys_cfg = SystemConfig(
                ranking={
                    "enabled": True,
                    "weights": {"momentum": 0.5, "strength": 0.5, "vol_adj_return": 0.0},
                },
            )

            # Build a mock strategy instance with per-strategy ranking overrides
            mock_strategy = MagicMock()
            mock_strategy.parameters = {
                "ranking_weights": {"momentum": 1.0, "strength": 0.0, "vol_adj_return": 0.0},
            }

            # Build an ExecutionManager mock that returns strategy params via the public method
            em = MagicMock()
            em.submit_signal = AsyncMock()
            em.get_strategy_ranking_params.return_value = mock_strategy.parameters

            allocator = MagicMock()
            allocator.get_all_summaries.return_value = {
                "s": _make_summary("s", available=Decimal("999999")),
            }

            ranker = SignalRanker(
                config=sys_cfg,
                capital_allocator=allocator,
                execution_manager=em,
                kill_switch_event=asyncio.Event(),
            )
            ranker.set_active_count("5 mins", 2)

            # Two entries: same strategy, different momentum scores (controlled via last_close).
            # With momentum-only weights (override), the entry with higher momentum wins.
            # With equal weights, strength might reorder.
            await asyncio.gather(
                ranker.enqueue(_make_entry(strategy_name="s", symbol="HIGH_MOM", arrival_order=0, last_close=140.0)),
                ranker.enqueue(_make_entry(strategy_name="s", symbol="LOW_MOM", arrival_order=1, last_close=105.0)),
            )

            # Verify get_strategy_ranking_params was called (the wiring is live)
            em.get_strategy_ranking_params.assert_called()
            assert em.submit_signal.call_count == 2

            # Verify the first submitted signal is the higher-momentum one
            first_call = em.submit_signal.call_args_list[0]
            assert first_call.kwargs.get("contract").symbol == "HIGH_MOM"

        asyncio.run(_run())


# ═══════════════════════════════════════════════════════════════════════════════
# T1-5: Batch timeout path test
# ═══════════════════════════════════════════════════════════════════════════════


class TestBatchTimeoutPath:
    """Verify the asyncio.wait_for timeout handling in SignalRanker.enqueue().

    Exercises the code path where expected_count > enqueued signals,
    the timeout fires, and ranking executes. Also verifies the T1-2
    fix: no double-submission when batch is already executed.
    """

    def test_timeout_triggers_ranking_when_not_all_signals_arrive(self) -> None:
        """Set expected_count=3 but only enqueue 1 signal. Timeout fires,
        ranking executes, and the signal is submitted."""

        async def _run() -> None:
            from src.core.config import SystemConfig

            # Use very short computation budget so timeout fires quickly
            sys_cfg = SystemConfig(
                ranking={"enabled": True},
                strategy={"computation_time_budget_ms": 10},
            )
            em = MagicMock()
            em.submit_signal = AsyncMock()
            em.get_strategy_ranking_params.return_value = {}
            allocator = MagicMock()
            allocator.get_all_summaries.return_value = {
                "s": _make_summary("s", available=Decimal("999999")),
            }

            ranker = SignalRanker(
                config=sys_cfg,
                capital_allocator=allocator,
                execution_manager=em,
                kill_switch_event=asyncio.Event(),
            )
            # Expect 3 but only send 1 — timeout must fire
            ranker.set_active_count("5 mins", 3)

            await ranker.enqueue(_make_entry(strategy_name="s", symbol="ONLY_ONE", arrival_order=0, last_close=120.0))

            # The signal should still be submitted after timeout-triggered ranking
            assert em.submit_signal.call_count == 1

        asyncio.run(_run())

    def test_timeout_no_double_submission_when_batch_already_executed(self, caplog: pytest.LogCaptureFixture) -> None:
        """When batch is already executed before timeout fires, the entry
        must NOT be submitted a second time (T1-2 fix)."""

        async def _run() -> None:
            from src.core.config import SystemConfig

            sys_cfg = SystemConfig(
                ranking={"enabled": True},
                strategy={"computation_time_budget_ms": 10},
            )
            em = MagicMock()
            em.submit_signal = AsyncMock()
            em.get_strategy_ranking_params.return_value = {}
            allocator = MagicMock()
            allocator.get_all_summaries.return_value = {
                "s": _make_summary("s", available=Decimal("999999")),
            }

            ranker = SignalRanker(
                config=sys_cfg,
                capital_allocator=allocator,
                execution_manager=em,
                kill_switch_event=asyncio.Event(),
            )
            # Set expected to 2, send 2 — batch should fire immediately
            # Then the timeout in the second enqueue should find batch already executed
            ranker.set_active_count("5 mins", 2)

            with caplog.at_level(logging.WARNING):
                await asyncio.gather(
                    ranker.enqueue(_make_entry(strategy_name="s", symbol="A", arrival_order=0, last_close=130.0)),
                    ranker.enqueue(_make_entry(strategy_name="s", symbol="B", arrival_order=1, last_close=120.0)),
                )

            # Both signals submitted exactly once (2 total, not 3 or 4)
            assert em.submit_signal.call_count == 2

        asyncio.run(_run())


# ═══════════════════════════════════════════════════════════════════════════════
# T2-5: Edge-case / error-path coverage for src/execution/ranking.py
# ═══════════════════════════════════════════════════════════════════════════════


class TestEdgeCoverage:
    """Covers ~27 uncovered edge/error lines across src/execution/ranking.py.

    Each test targets specific missing lines identified by pytest-cov.
    """

    # ── RankingCycle mid-cycle kill switch (lines 217-222) ───────

    def test_kill_switch_mid_cycle_abort(self, caplog: pytest.LogCaptureFixture) -> None:
        """Kill switch activated between Tier 1 and Tier 2 aborts with audit preserved."""
        entries = [
            _make_entry(strategy_name="strat_a", symbol="A", arrival_order=0, last_close=120.0),
            _make_entry(strategy_name="strat_b", symbol="B", arrival_order=1, last_close=130.0),
        ]
        config = _make_config(cross_strategy=True)
        summaries = {
            "strat_a": _make_summary("strat_a", available=Decimal("999999")),
            "strat_b": _make_summary("strat_b", available=Decimal("999999")),
        }
        cycle = RankingCycle(
            entries=entries,
            ranking_config=config,
            capital_summaries=summaries,
            strategy_parameters={},
            kill_switch_active=False,
            cycle_id="test-mid-kill",
        )
        # Flip kill switch after tier1 finishes but before tier2 starts
        original_tier1 = cycle._tier1_rank

        def _tier1_then_kill(
            scored: list[tuple[BatchEntry, float]],
        ) -> tuple[list[tuple[BatchEntry, float]], list[RankedSignal]]:
            result = original_tier1(scored)
            cycle._kill_switch_active = True
            return result

        cycle._tier1_rank = _tier1_then_kill  # type: ignore[assignment]

        with caplog.at_level(logging.CRITICAL):
            subs, audit = cycle.execute()

        assert subs == []
        assert len(audit) > 0
        assert "aborted mid-cycle" in caplog.text

    # ── Invalid lookback overrides (lines 302-309) ──────────────

    def test_invalid_lookback_bool_falls_back(self, caplog: pytest.LogCaptureFixture) -> None:
        """Bool value in lookback override is rejected (isinstance(True, int) but caught by bool check)."""
        config = _make_config(lookbacks=_DEFAULT_LOOKBACKS)
        params: dict[str, dict[str, Any]] = {"s": {"ranking_lookback_periods": {"momentum_period": True}}}
        cycle = RankingCycle(
            entries=[],
            ranking_config=config,
            capital_summaries={},
            strategy_parameters=params,
            kill_switch_active=False,
            cycle_id="t",
        )
        with caplog.at_level(logging.WARNING):
            resolved = cycle._resolve_lookbacks("s")
        assert resolved["momentum_period"] == 14
        assert "Invalid per-strategy" in caplog.text

    def test_invalid_lookback_zero_falls_back(self, caplog: pytest.LogCaptureFixture) -> None:
        """Lookback value 0 is below range [1, 500], falls back to global."""
        config = _make_config(lookbacks=_DEFAULT_LOOKBACKS)
        params: dict[str, dict[str, Any]] = {"s": {"ranking_lookback_periods": {"momentum_period": 0}}}
        cycle = RankingCycle(
            entries=[],
            ranking_config=config,
            capital_summaries={},
            strategy_parameters=params,
            kill_switch_active=False,
            cycle_id="t",
        )
        with caplog.at_level(logging.WARNING):
            resolved = cycle._resolve_lookbacks("s")
        assert resolved["momentum_period"] == 14
        assert "Invalid per-strategy" in caplog.text

    def test_invalid_lookback_501_falls_back(self, caplog: pytest.LogCaptureFixture) -> None:
        """Lookback value 501 is above range [1, 500], falls back to global."""
        config = _make_config(lookbacks=_DEFAULT_LOOKBACKS)
        params: dict[str, dict[str, Any]] = {"s": {"ranking_lookback_periods": {"momentum_period": 501}}}
        cycle = RankingCycle(
            entries=[],
            ranking_config=config,
            capital_summaries={},
            strategy_parameters=params,
            kill_switch_active=False,
            cycle_id="t",
        )
        with caplog.at_level(logging.WARNING):
            resolved = cycle._resolve_lookbacks("s")
        assert resolved["momentum_period"] == 14
        assert "Invalid per-strategy" in caplog.text

    def test_invalid_lookback_float_falls_back(self, caplog: pytest.LogCaptureFixture) -> None:
        """Float value in lookback override is rejected (not isinstance int)."""
        config = _make_config(lookbacks=_DEFAULT_LOOKBACKS)
        params: dict[str, dict[str, Any]] = {"s": {"ranking_lookback_periods": {"momentum_period": 14.5}}}
        cycle = RankingCycle(
            entries=[],
            ranking_config=config,
            capital_summaries={},
            strategy_parameters=params,
            kill_switch_active=False,
            cycle_id="t",
        )
        with caplog.at_level(logging.WARNING):
            resolved = cycle._resolve_lookbacks("s")
        assert resolved["momentum_period"] == 14
        assert "Invalid per-strategy" in caplog.text

    # ── Unrecognised lookback key (line 316) ─────────────────────

    def test_unrecognised_lookback_key_warns(self, caplog: pytest.LogCaptureFixture) -> None:
        """Unrecognised lookback key produces WARNING and is ignored."""
        config = _make_config()
        params: dict[str, dict[str, Any]] = {"s": {"ranking_lookback_periods": {"custom_lookback": 10}}}
        cycle = RankingCycle(
            entries=[],
            ranking_config=config,
            capital_summaries={},
            strategy_parameters=params,
            kill_switch_active=False,
            cycle_id="t",
        )
        with caplog.at_level(logging.WARNING):
            cycle._resolve_lookbacks("s")
        assert "Unrecognised per-strategy ranking_lookback_periods key" in caplog.text

    # ── Tier 2: strategy not in capital_summaries (line 477) ─────

    def test_tier2_strategy_not_in_capital_summaries(self) -> None:
        """Tier 2: strategy missing from capital_summaries gets zero ceiling, capital exhausted."""
        entry = _make_entry(strategy_name="orphan", symbol="A", last_price=100.0, qty=10.0, arrival_order=0)
        config = _make_config(cross_strategy=True)
        cycle = RankingCycle(
            entries=[entry],
            ranking_config=config,
            capital_summaries={},
            strategy_parameters={},
            kill_switch_active=False,
            cycle_id="test-t2-missing",
        )
        tier1_accepted: list[tuple[str, list[tuple[BatchEntry, float]]]] = [("orphan", [(entry, 0.5)])]
        subs, audit = cycle._tier2_rank(tier1_accepted, [])
        assert subs == []
        assert len(audit) == 1
        assert audit[0].outcome == "cross_strategy_capital_exhausted"

    def test_tier2_empty_strategy_group_skipped(self) -> None:
        """Tier 2: strategy with empty entries list is skipped via continue."""
        entry = _make_entry(
            strategy_name="strat_a", symbol="A", last_price=100.0, qty=5.0, arrival_order=0, last_close=120.0
        )
        config = _make_config(cross_strategy=True)
        summaries = {"strat_a": _make_summary("strat_a", available=Decimal("999999"))}
        cycle = RankingCycle(
            entries=[entry],
            ranking_config=config,
            capital_summaries=summaries,
            strategy_parameters={},
            kill_switch_active=False,
            cycle_id="test-t2-empty",
        )
        # Include an empty group alongside a valid group
        tier1_accepted: list[tuple[str, list[tuple[BatchEntry, float]]]] = [
            ("strat_a", [(entry, 0.5)]),
            ("strat_empty", []),
        ]
        subs, audit = cycle._tier2_rank(tier1_accepted, [])
        assert len(subs) == 1
        assert subs[0].strategy_name == "strat_a"

    # ── Tier 2: price unavailable (lines 489-493) ───────────────

    def test_tier2_price_unavailable(self) -> None:
        """Tier 2: entry with last_price=0.0 is marked price_unavailable."""
        entry = _make_entry(strategy_name="strat_a", symbol="A", last_price=0.0, arrival_order=0)
        config = _make_config(cross_strategy=True)
        summaries = {"strat_a": _make_summary("strat_a", available=Decimal("999999"))}
        cycle = RankingCycle(
            entries=[entry],
            ranking_config=config,
            capital_summaries=summaries,
            strategy_parameters={},
            kill_switch_active=False,
            cycle_id="test-t2-price",
        )
        tier1_accepted: list[tuple[str, list[tuple[BatchEntry, float]]]] = [("strat_a", [(entry, 0.5)])]
        subs, audit = cycle._tier2_rank(tier1_accepted, [])
        assert subs == []
        assert len(audit) == 1
        assert audit[0].outcome == "price_unavailable"
        assert audit[0].tier == 2

    # ── Tier 2: capital exhausted (lines 509-518) ───────────────

    def test_tier2_capital_exhausted(self, caplog: pytest.LogCaptureFixture) -> None:
        """Tier 2: entry exceeding strategy ceiling is rejected."""
        entry = _make_entry(
            strategy_name="strat_a", symbol="A", last_price=100.0, qty=60.0, arrival_order=0, last_close=120.0
        )
        config = _make_config(cross_strategy=True)
        summaries = {"strat_a": _make_summary("strat_a", available=Decimal("500"), allocated=Decimal("500"))}
        cycle = RankingCycle(
            entries=[entry],
            ranking_config=config,
            capital_summaries=summaries,
            strategy_parameters={},
            kill_switch_active=False,
            cycle_id="test-t2-cap",
        )
        # Entry costs 60 * 100 = 6000 > 500 ceiling
        tier1_accepted: list[tuple[str, list[tuple[BatchEntry, float]]]] = [("strat_a", [(entry, 0.5)])]
        with caplog.at_level(logging.WARNING):
            subs, audit = cycle._tier2_rank(tier1_accepted, [])
        assert subs == []
        assert len(audit) == 1
        assert audit[0].outcome == "cross_strategy_capital_exhausted"
        assert "cross_strategy_capital_exhausted" in caplog.text

    # ── SignalRanker: universe kill switch abort (lines 768-773) ─

    def test_universe_kill_switch_aborts_entries(self, caplog: pytest.LogCaptureFixture) -> None:
        """Kill switch set before universe entry loop aborts all entries."""

        async def _run() -> None:
            from src.core.config import SystemConfig

            sys_cfg = SystemConfig(ranking={"enabled": True, "universe_ranking_enabled": True})
            em = MagicMock()
            em.submit_signal = AsyncMock()
            kill = asyncio.Event()
            kill.set()
            ranker = SignalRanker(
                config=sys_cfg,
                capital_allocator=MagicMock(),
                execution_manager=em,
                kill_switch_event=kill,
            )
            entries = [
                UniverseDeltaEntry(
                    strategy_name="u",
                    symbol="A",
                    action="BUY",
                    quantity=10.0,
                    limit_price=100.0,
                    target_weight=0.05,
                    signal=_make_signal(),
                    contract=_MockContract("A"),
                    is_exit=False,
                    bracket_policy=None,
                    rebalance_id="r1",
                ),
            ]
            with caplog.at_level(logging.CRITICAL):
                await ranker.rank_universe_orders("u", entries, _BAR_TIME)
            em.submit_signal.assert_not_called()
            assert "Universe ranking aborted" in caplog.text

        asyncio.run(_run())

    # ── SignalRanker: initialize_db with None path (line 779) ────

    def test_initialize_db_none_path(self) -> None:
        """initialize_db with audit_db_path=None returns immediately without error."""
        from src.core.config import SystemConfig

        sys_cfg = SystemConfig(ranking={"enabled": True})
        ranker = SignalRanker(
            config=sys_cfg,
            capital_allocator=MagicMock(),
            execution_manager=MagicMock(),
            kill_switch_event=asyncio.Event(),
            audit_db_path=None,
        )
        ranker.initialize_db()  # Should not raise

    # ── SignalRanker: _execute_ranking already executed (line 807)

    def test_execute_ranking_already_executed_guard(self) -> None:
        """Calling _execute_ranking on an already-executed batch is a no-op."""

        async def _run() -> None:
            from src.core.config import SystemConfig
            from src.execution.orders.ranking import _SignalBatch

            sys_cfg = SystemConfig(ranking={"enabled": True})
            em = MagicMock()
            em.submit_signal = AsyncMock()
            em.get_strategy_ranking_params.return_value = {}
            allocator = MagicMock()
            allocator.get_all_summaries.return_value = {"s": _make_summary("s", available=Decimal("999999"))}
            ranker = SignalRanker(
                config=sys_cfg,
                capital_allocator=allocator,
                execution_manager=em,
                kill_switch_event=asyncio.Event(),
            )

            batch = _SignalBatch(timeframe="5 mins", bar_close_time=_BAR_TIME, expected_count=1)
            batch.entries.append(_make_entry(strategy_name="s", symbol="A", arrival_order=0))
            batch.received_count = 1
            batch.executed = True  # Already ran

            await ranker._execute_ranking(batch)
            em.submit_signal.assert_not_called()

        asyncio.run(_run())

    # ── SignalRanker: kill switch mid-submission (lines 838-843) ─

    def test_kill_switch_mid_submission_abort(self, caplog: pytest.LogCaptureFixture) -> None:
        """Kill switch set during submission loop aborts remaining entries."""

        async def _run() -> None:
            from src.core.config import SystemConfig

            sys_cfg = SystemConfig(ranking={"enabled": True})
            submit_count = 0
            kill = asyncio.Event()

            async def _mock_submit(**_kw: Any) -> None:
                nonlocal submit_count
                submit_count += 1
                if submit_count == 1:
                    kill.set()

            em = MagicMock()
            em.submit_signal = _mock_submit
            em.get_strategy_ranking_params.return_value = {}
            allocator = MagicMock()
            allocator.get_all_summaries.return_value = {
                "s": _make_summary("s", available=Decimal("999999")),
            }
            ranker = SignalRanker(
                config=sys_cfg,
                capital_allocator=allocator,
                execution_manager=em,
                kill_switch_event=kill,
            )
            ranker.set_active_count("5 mins", 3)

            entries = [
                _make_entry(strategy_name="s", symbol=f"S{i}", arrival_order=i, last_close=100.0 + i) for i in range(3)
            ]
            with caplog.at_level(logging.CRITICAL):
                await asyncio.gather(*(ranker.enqueue(e) for e in entries))
            assert submit_count == 1
            assert "Ranking submission aborted mid-cycle -- kill switch" in caplog.text

        asyncio.run(_run())

    # ── SignalRanker: submit_signal exception (lines 864-872) ────

    def test_submit_signal_exception_continues(self, caplog: pytest.LogCaptureFixture) -> None:
        """Exception in submit_signal is logged and remaining entries are still attempted."""

        async def _run() -> None:
            from src.core.config import SystemConfig

            sys_cfg = SystemConfig(ranking={"enabled": True})
            call_count = 0

            async def _failing_submit(**_kw: Any) -> None:
                nonlocal call_count
                call_count += 1
                msg = "submission error"
                raise RuntimeError(msg)

            em = MagicMock()
            em.submit_signal = _failing_submit
            em.get_strategy_ranking_params.return_value = {}
            allocator = MagicMock()
            allocator.get_all_summaries.return_value = {
                "s": _make_summary("s", available=Decimal("999999")),
            }
            ranker = SignalRanker(
                config=sys_cfg,
                capital_allocator=allocator,
                execution_manager=em,
                kill_switch_event=asyncio.Event(),
            )
            ranker.set_active_count("5 mins", 2)

            with caplog.at_level(logging.WARNING):
                await asyncio.gather(
                    ranker.enqueue(_make_entry(strategy_name="s", symbol="A", arrival_order=0, last_close=130.0)),
                    ranker.enqueue(_make_entry(strategy_name="s", symbol="B", arrival_order=1, last_close=120.0)),
                )
            assert call_count == 2
            assert "Failed to submit signal" in caplog.text

        asyncio.run(_run())

    # ── SignalRanker: _get_audit_conn RuntimeError (lines 938-939)

    def test_get_audit_conn_runtime_error(self) -> None:
        """_get_audit_conn with _audit_db_path=None raises RuntimeError."""
        from src.core.config import SystemConfig

        sys_cfg = SystemConfig(ranking={"enabled": True})
        ranker = SignalRanker(
            config=sys_cfg,
            capital_allocator=MagicMock(),
            execution_manager=MagicMock(),
            kill_switch_event=asyncio.Event(),
            audit_db_path=None,
        )
        with pytest.raises(RuntimeError, match="audit_db_path is None"):
            ranker._get_audit_conn()

    # ── SignalRanker: pass-through submit failure (lines 957-958)

    def test_pass_through_submit_fails(self, caplog: pytest.LogCaptureFixture) -> None:
        """Pass-through submission failure is logged and does not raise."""

        async def _run() -> None:
            from src.core.config import SystemConfig

            sys_cfg = SystemConfig(ranking={"enabled": False})
            em = MagicMock()
            em.submit_signal = AsyncMock(side_effect=RuntimeError("submit error"))
            ranker = SignalRanker(
                config=sys_cfg,
                capital_allocator=MagicMock(),
                execution_manager=em,
                kill_switch_event=asyncio.Event(),
            )
            with caplog.at_level(logging.ERROR):
                await ranker.enqueue(_make_entry())
            assert "Pass-through submit failed" in caplog.text

        asyncio.run(_run())

    # ── SignalRanker: universe submit failure (lines 985-986) ────

    def test_universe_submit_fails(self, caplog: pytest.LogCaptureFixture) -> None:
        """Universe order submission failure is logged and does not raise."""

        async def _run() -> None:
            from src.core.config import SystemConfig

            sys_cfg = SystemConfig(ranking={"enabled": True, "universe_ranking_enabled": False})
            em = MagicMock()
            em.submit_signal = AsyncMock(side_effect=RuntimeError("submit error"))
            ranker = SignalRanker(
                config=sys_cfg,
                capital_allocator=MagicMock(),
                execution_manager=em,
                kill_switch_event=asyncio.Event(),
            )
            entries = [
                UniverseDeltaEntry(
                    strategy_name="u",
                    symbol="A",
                    action="BUY",
                    quantity=10.0,
                    limit_price=100.0,
                    target_weight=0.05,
                    signal=_make_signal(),
                    contract=_MockContract("A"),
                    is_exit=False,
                    bracket_policy=None,
                    rebalance_id="r1",
                ),
            ]
            with caplog.at_level(logging.ERROR):
                await ranker.rank_universe_orders("u", entries, _BAR_TIME)
            assert "Universe order submission failed" in caplog.text

        asyncio.run(_run())

    # ── SignalRanker: batch timeout already-executed (line 714) ──

    def test_timeout_already_executed_logs_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        """Timeout fires after batch already executed, logs warning without double-submit."""

        async def _run() -> None:
            from src.core.config import SystemConfig
            from src.execution.orders.ranking import _SignalBatch

            sys_cfg = SystemConfig(
                ranking={"enabled": True},
                strategy={"computation_time_budget_ms": 10},
            )
            em = MagicMock()
            em.submit_signal = AsyncMock()
            ranker = SignalRanker(
                config=sys_cfg,
                capital_allocator=MagicMock(),
                execution_manager=em,
                kill_switch_event=asyncio.Event(),
            )
            ranker.set_active_count("5 mins", 5)

            # Pre-populate a batch that's already executed but done_event not set
            batch = _SignalBatch(timeframe="5 mins", bar_close_time=_BAR_TIME, expected_count=5)
            batch.executed = True
            ranker._batches[("5 mins", _BAR_TIME)] = batch

            entry = _make_entry(strategy_name="s", symbol="A", arrival_order=0)
            with caplog.at_level(logging.WARNING):
                await ranker.enqueue(entry)

            assert "Batch timeout fired but ranking already executed" in caplog.text
            em.submit_signal.assert_not_called()

        asyncio.run(_run())


# ═══════════════════════════════════════════════════════════════════════════════
# T2 Batch 1 — Item 9: Tier 2 audit completeness test (Property 12 regression)
# ═══════════════════════════════════════════════════════════════════════════════


class TestTier2AuditCompleteness:
    """When cross_strategy_enabled=true, the Tier 2 audit output contains
    ALL signals — both those that passed Tier 1 and those rejected by Tier 1.
    Every signal has exactly one audit row (Property 12).

    This is a regression test for bug S-01 where Tier 1 rejection records
    were lost when Tier 2 produced its own audit.
    """

    def test_tier2_audit_completeness_all_signals_present(self) -> None:
        """3 strategies, one entirely capital-exhausted in Tier 1.
        Tier 2 audit must include ALL 5 signals — 4 accepted + 1 rejected.
        """
        entries = [
            _make_entry(strategy_name="strat_a", symbol="A1", last_price=100.0, qty=5.0, arrival_order=0),
            _make_entry(
                strategy_name="strat_a", symbol="A2", last_price=100.0, qty=5.0, arrival_order=1, last_close=110.0
            ),
            _make_entry(strategy_name="strat_b", symbol="B1", last_price=100.0, qty=5.0, arrival_order=2),
            _make_entry(
                strategy_name="strat_b", symbol="B2", last_price=100.0, qty=5.0, arrival_order=3, last_close=110.0
            ),
            # strat_c has zero capital → all signals rejected in Tier 1
            _make_entry(strategy_name="strat_c", symbol="C1", last_price=100.0, qty=5.0, arrival_order=4),
        ]
        config = _make_config(cross_strategy=True, priority=["strat_a", "strat_b", "strat_c"])
        summaries = {
            "strat_a": _make_summary("strat_a", available=Decimal("999999"), allocated=Decimal("999999")),
            "strat_b": _make_summary("strat_b", available=Decimal("999999"), allocated=Decimal("999999")),
            "strat_c": _make_summary("strat_c", available=Decimal("0"), allocated=Decimal("0")),
        }

        subs, audit = _run_cycle(entries, config, summaries)

        # strat_a: 2 submitted, strat_b: 2 submitted, strat_c: 1 rejected in Tier 1
        assert len(subs) == 4

        # Property 12: every signal gets exactly one audit row
        all_symbols_in_audit = [a.symbol for a in audit]
        assert "C1" in all_symbols_in_audit, "Tier 1 rejection for strat_c not present in Tier 2 audit"
        assert len(audit) == 5, f"Expected 5 audit rows (one per signal), got {len(audit)}"

        # Verify strat_c's entry was marked capital_exhausted
        c1_rows = [a for a in audit if a.symbol == "C1"]
        assert len(c1_rows) == 1, "strat_c signal should have exactly 1 audit row"
        assert c1_rows[0].outcome == "capital_exhausted"


# ═══════════════════════════════════════════════════════════════════════════════
# T2 Batch 1 — Item 10: Universe capital exhaustion test
# ═══════════════════════════════════════════════════════════════════════════════


class TestUniverseCapitalExhaustion:
    """rank_universe_orders() correctly skips entry orders when capital
    is exhausted. Exit orders still submitted. This is a regression test
    for bug S-02 in the universe ranking path.

    Validates: Req 6.5 capital check in rank_universe_orders.
    """

    def test_universe_capital_exhaustion_skips_entries(self, caplog: pytest.LogCaptureFixture) -> None:
        """Multiple entry orders but capital only fits first. Rest are skipped."""

        async def _run() -> None:
            from src.core.config import SystemConfig

            sys_cfg = SystemConfig(ranking={"enabled": True, "universe_ranking_enabled": True})

            em = MagicMock()
            submitted: list[str] = []

            async def _track_submit(**kw: Any) -> None:
                submitted.append(kw.get("contract", _MockContract("?")).symbol)

            em.submit_signal = _track_submit
            em.get_strategy_ranking_params.return_value = {}

            # Capital allocator returns limited capital
            allocator = MagicMock()
            allocator.get_all_summaries.return_value = {
                "u_strat": _make_summary("u_strat", available=Decimal("500"), allocated=Decimal("500")),
            }

            ranker = SignalRanker(
                config=sys_cfg,
                capital_allocator=allocator,
                execution_manager=em,
                kill_switch_event=asyncio.Event(),
            )

            # 1 exit order (always submitted) + 3 entry orders
            # Each entry costs qty * limit_price = 10 * 100 = 1000
            # Available capital = 500, so NO entries should fit
            entries = [
                UniverseDeltaEntry(
                    strategy_name="u_strat",
                    symbol="EXIT_A",
                    action="SELL",
                    quantity=5.0,
                    limit_price=100.0,
                    target_weight=0.0,
                    signal=_make_signal(direction=-1, qty=5.0),
                    contract=_MockContract("EXIT_A"),
                    is_exit=True,
                    bracket_policy=None,
                    rebalance_id="r1",
                ),
                UniverseDeltaEntry(
                    strategy_name="u_strat",
                    symbol="ENTRY_B",
                    action="BUY",
                    quantity=10.0,
                    limit_price=100.0,
                    target_weight=0.05,
                    signal=_make_signal(qty=10.0),
                    contract=_MockContract("ENTRY_B"),
                    is_exit=False,
                    bracket_policy=None,
                    rebalance_id="r1",
                ),
                UniverseDeltaEntry(
                    strategy_name="u_strat",
                    symbol="ENTRY_C",
                    action="BUY",
                    quantity=10.0,
                    limit_price=100.0,
                    target_weight=0.03,
                    signal=_make_signal(qty=10.0),
                    contract=_MockContract("ENTRY_C"),
                    is_exit=False,
                    bracket_policy=None,
                    rebalance_id="r1",
                ),
            ]
            with caplog.at_level(logging.WARNING):
                await ranker.rank_universe_orders("u_strat", entries, _BAR_TIME)

            # Exit order should always be submitted
            assert "EXIT_A" in submitted

            # Entry orders should be skipped due to capital exhaustion
            assert "ENTRY_B" not in submitted
            assert "ENTRY_C" not in submitted

            # Verify the capital exhaustion was logged
            assert "capital_exhausted" in caplog.text

        asyncio.run(_run())


# ═══════════════════════════════════════════════════════════════════════════════
# Universe ranking audit row persistence (Req 6.4)
# ═══════════════════════════════════════════════════════════════════════════════


class TestUniverseRankingAuditRows:
    """Verify that ``rank_universe_orders()`` persists audit rows
    to the ``signal_rankings`` table with ``strategy_type='universe'``
    for every processed order.

    Validates: Requirements 6.4.
    """

    def test_audit_rows_written_for_all_universe_orders(self, tmp_path: Path) -> None:
        """Each exit and entry order produces one audit row in signal_rankings."""

        async def _run() -> None:
            import sqlite3

            db_path = tmp_path / "audit.sqlite"
            from src.core.config import SystemConfig

            sys_cfg = SystemConfig(ranking={"enabled": True, "universe_ranking_enabled": True})
            em = MagicMock()
            em.submit_signal = AsyncMock()
            ranker = SignalRanker(
                config=sys_cfg,
                capital_allocator=MagicMock(),
                execution_manager=em,
                kill_switch_event=asyncio.Event(),
                audit_db_path=db_path,
            )
            ranker.initialize_db()

            entries = [
                UniverseDeltaEntry(
                    strategy_name="u",
                    symbol="EXIT_A",
                    action="SELL",
                    quantity=10.0,
                    limit_price=100.0,
                    target_weight=0.10,
                    signal=_make_signal(-1, qty=10.0),
                    contract=_MockContract("EXIT_A"),
                    is_exit=True,
                    bracket_policy=None,
                    rebalance_id="r1",
                ),
                UniverseDeltaEntry(
                    strategy_name="u",
                    symbol="ENTRY_B",
                    action="BUY",
                    quantity=5.0,
                    limit_price=50.0,
                    target_weight=0.05,
                    signal=_make_signal(1, qty=5.0),
                    contract=_MockContract("ENTRY_B"),
                    is_exit=False,
                    bracket_policy=None,
                    rebalance_id="r1",
                ),
                UniverseDeltaEntry(
                    strategy_name="u",
                    symbol="ENTRY_C",
                    action="BUY",
                    quantity=3.0,
                    limit_price=30.0,
                    target_weight=0.03,
                    signal=_make_signal(1, qty=3.0),
                    contract=_MockContract("ENTRY_C"),
                    is_exit=False,
                    bracket_policy=None,
                    rebalance_id="r1",
                ),
            ]
            await ranker.rank_universe_orders("u", entries, _BAR_TIME)

            conn = sqlite3.connect(str(db_path))
            rows = conn.execute(
                "SELECT strategy_name, strategy_type, symbol, outcome, raw_score, rank_position "
                "FROM signal_rankings ORDER BY rank_position"
            ).fetchall()
            conn.close()

            # 3 orders → 3 audit rows
            assert len(rows) == 3

            # All rows should have strategy_type='universe'
            assert all(r[1] == "universe" for r in rows)

            # All submitted (no capital constraint in this test)
            assert all(r[3] == "submitted" for r in rows)

            # raw_score = abs(target_weight)
            symbols_scores = {r[2]: r[4] for r in rows}
            assert symbols_scores["EXIT_A"] == pytest.approx(0.10)
            assert symbols_scores["ENTRY_B"] == pytest.approx(0.05)
            assert symbols_scores["ENTRY_C"] == pytest.approx(0.03)

            # Exits before entries in rank_position order
            rank_by_symbol = {r[2]: r[5] for r in rows}
            assert rank_by_symbol["EXIT_A"] < rank_by_symbol["ENTRY_B"]
            assert rank_by_symbol["EXIT_A"] < rank_by_symbol["ENTRY_C"]

        asyncio.run(_run())

    def test_audit_rows_for_disabled_universe_ranking(self, tmp_path: Path) -> None:
        """Even with ``universe_ranking_enabled=False``, audit rows are written."""

        async def _run() -> None:
            import sqlite3

            db_path = tmp_path / "audit.sqlite"
            from src.core.config import SystemConfig

            sys_cfg = SystemConfig(ranking={"enabled": True, "universe_ranking_enabled": False})
            em = MagicMock()
            em.submit_signal = AsyncMock()
            ranker = SignalRanker(
                config=sys_cfg,
                capital_allocator=MagicMock(),
                execution_manager=em,
                kill_switch_event=asyncio.Event(),
                audit_db_path=db_path,
            )
            ranker.initialize_db()

            entries = [
                UniverseDeltaEntry(
                    strategy_name="u",
                    symbol="SYM_A",
                    action="BUY",
                    quantity=10.0,
                    limit_price=100.0,
                    target_weight=0.05,
                    signal=_make_signal(1, qty=10.0),
                    contract=_MockContract("SYM_A"),
                    is_exit=False,
                    bracket_policy=None,
                    rebalance_id="r1",
                ),
                UniverseDeltaEntry(
                    strategy_name="u",
                    symbol="SYM_B",
                    action="BUY",
                    quantity=5.0,
                    limit_price=50.0,
                    target_weight=0.03,
                    signal=_make_signal(1, qty=5.0),
                    contract=_MockContract("SYM_B"),
                    is_exit=False,
                    bracket_policy=None,
                    rebalance_id="r1",
                ),
            ]
            await ranker.rank_universe_orders("u", entries, _BAR_TIME)

            conn = sqlite3.connect(str(db_path))
            row_count = conn.execute("SELECT COUNT(*) FROM signal_rankings").fetchone()[0]
            types = conn.execute("SELECT DISTINCT strategy_type FROM signal_rankings").fetchall()
            conn.close()

            assert row_count == 2
            assert types[0][0] == "universe"

        asyncio.run(_run())
