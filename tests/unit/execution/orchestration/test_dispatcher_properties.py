# Feature: strategy-dispatcher-computation-budget
"""Property-based tests for the Strategy Dispatcher (Feature 5.1).

Each test is tagged with its property number from design.md.
Hypothesis generates random inputs to verify universal correctness
invariants hold for all possible states.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass as _dc
from dataclasses import field as _field
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from src.core.config import ExecutionConfig, SystemConfig
from src.core.const import BAR_PERIOD_SECONDS
from src.core.errors import StateTransitionError
from src.execution.orchestration.dispatcher import (
    _FRESHNESS_WINDOWS,
    _PACING_SECONDS,
    ComputationBudgetEnforcer,
    StrategyDispatcher,
    _ActiveStrategy,
    _bar_date,
    _check_signal_freshness,
    _compute_next_bar_boundary,
    _HistoricalBarFetcher,
    _is_trading_day,
    _resolve_dispatch_mode,
    _validate_bar,
)


# ── Property 3: Budget Escalation State Machine ──────────────────────────────
# Feature: strategy-dispatcher-computation-budget, Property 3: Budget Escalation State Machine
#
# For any sequence of generate_signals() invocations, if k consecutive
# invocations exceed the budget and the preceding invocation was within
# budget, then:
#   (a) after each over-budget invocation where counter >= warn_threshold,
#       the result is "warn_skip";
#   (b) when counter reaches disable_threshold, the result is "disable";
#   (c) any within-budget invocation resets the counter to zero.
#
# Validates: Requirements 3.4, 3.5, 3.6, 3.7


@settings(max_examples=200)
@given(
    budget_ms=st.integers(min_value=1, max_value=10_000),
    warn_threshold=st.integers(min_value=1, max_value=10),
    disable_threshold=st.integers(min_value=1, max_value=20),
    # Each element: (elapsed_ms, is_over_budget).
    # We generate elapsed as a fraction of budget and decide over/under.
    sequence=st.lists(
        st.tuples(
            st.floats(min_value=0.0, max_value=2.0, allow_nan=False, allow_infinity=False),
            st.booleans(),
        ),
        min_size=1,
        max_size=50,
    ),
)
def test_property_3_budget_escalation_state_machine(
    budget_ms: int,
    warn_threshold: int,
    disable_threshold: int,
    sequence: list[tuple[float, bool]],
) -> None:
    """The escalation counter tracks consecutive violations exactly."""
    # Ensure disable_threshold >= warn_threshold for meaningful test
    disable_threshold = max(disable_threshold, warn_threshold)

    enforcer = ComputationBudgetEnforcer(
        budget_ms=budget_ms,
        warn_threshold=warn_threshold,
        disable_threshold=disable_threshold,
    )

    expected_counter = 0

    for fraction, force_over in sequence:
        elapsed_ms = budget_ms + 0.001 + (fraction * budget_ms) if force_over else min(fraction * budget_ms, budget_ms)

        elapsed_ns = int(elapsed_ms * 1_000_000)
        result = enforcer.check(elapsed_ns)

        actual_elapsed_ms = elapsed_ns / 1_000_000
        is_within = actual_elapsed_ms <= budget_ms

        if is_within:
            # (c) within budget resets counter
            expected_counter = 0
            assert result == "ok", f"Expected 'ok' for elapsed_ms={actual_elapsed_ms} <= budget_ms={budget_ms}"
        else:
            # over budget — increment counter
            expected_counter += 1
            if expected_counter >= disable_threshold:
                # (b) disable threshold reached
                assert result == "disable", (
                    f"Expected 'disable' at counter={expected_counter} >= disable_threshold={disable_threshold}"
                )
            else:
                # (a) warn_skip for any over-budget below disable
                assert result == "warn_skip", (
                    f"Expected 'warn_skip' at counter={expected_counter} < disable_threshold={disable_threshold}"
                )

        assert enforcer.consecutive_violations == expected_counter, (
            f"Counter mismatch: expected {expected_counter}, got {enforcer.consecutive_violations}"
        )


# ── Property 18: Hard Timeout Kill is Terminal ───────────────────────────────
# Feature: strategy-dispatcher-computation-budget, Property 18: Hard Timeout Kill is Terminal
#
# For any strategy, if asyncio.wait_for() raises TimeoutError, the strategy
# SHALL be immediately disabled.  The escalation counter SHALL NOT be
# evaluated — the hard timeout bypasses the state machine entirely.
#
# This property verifies that regardless of the current counter state,
# the hard_kill_timeout_seconds is always positive and the counter value
# has no bearing on the "immediate disable" decision (that decision is
# made by the caller, not by check(); the enforcer only provides the
# timeout value).
#
# Validates: Requirements 3.8


@settings(max_examples=200)
@given(
    budget_ms=st.integers(min_value=1, max_value=10_000),
    hard_kill_multiplier=st.floats(min_value=0.01, max_value=10.0, allow_nan=False, allow_infinity=False),
    pre_violations=st.integers(min_value=0, max_value=50),
)
def test_property_18_hard_timeout_kill_is_terminal(
    budget_ms: int,
    hard_kill_multiplier: float,
    pre_violations: int,
) -> None:
    """Hard timeout always results in immediate disable regardless of counter state.

    The enforcer's ``hard_kill_timeout_seconds`` is always a positive value
    derived purely from ``budget_ms * hard_kill_multiplier``.  No matter how
    many violations have already been counted (0, 1, or 100), the hard
    timeout path produces the same result: the caller disables the strategy
    immediately without consulting ``check()``.

    We verify:
    1. ``hard_kill_timeout_seconds`` is always > 0.
    2. ``hard_kill_timeout_seconds`` equals ``budget_ms * multiplier / 1000``.
    3. The value is independent of the current counter state.
    """
    enforcer = ComputationBudgetEnforcer(
        budget_ms=budget_ms,
        hard_kill_multiplier=hard_kill_multiplier,
    )

    # Pump the counter to an arbitrary pre-existing state
    over_budget_ns = int((budget_ms + 1) * 1_000_000)
    for _ in range(pre_violations):
        enforcer.check(over_budget_ns)

    # The hard kill timeout is independent of counter state
    timeout = enforcer.hard_kill_timeout_seconds
    expected = budget_ms * hard_kill_multiplier / 1000.0

    assert timeout > 0, f"hard_kill_timeout_seconds must be > 0, got {timeout}"
    assert abs(timeout - expected) < 1e-9, (
        f"Expected {expected}, got {timeout} (budget_ms={budget_ms}, multiplier={hard_kill_multiplier})"
    )

    # Verify the value hasn't changed based on counter state —
    # create a fresh enforcer with same params and confirm identical timeout
    fresh = ComputationBudgetEnforcer(
        budget_ms=budget_ms,
        hard_kill_multiplier=hard_kill_multiplier,
    )
    assert fresh.hard_kill_timeout_seconds == timeout, "hard_kill_timeout_seconds must be independent of counter state"


# ── Property 10: OHLCV Fold Determinism ──────────────────────────────────────
# Feature: strategy-dispatcher-computation-budget, Property 10: OHLCV Fold Determinism
#
# For any list of N constituent bar dicts (N >= 1), fold_bars() SHALL produce:
#   open == constituents[0]["open"],
#   high == max(all highs),
#   low == min(all lows),
#   close == constituents[-1]["close"],
#   volume == sum(all volumes),
#   timestamp == constituents[0]["timestamp"].
#
# Validates: Requirements 7.6


_bar_strategy = st.fixed_dictionaries(
    {
        "timestamp": st.integers(min_value=0, max_value=2_000_000_000),
        "open": st.floats(min_value=0.01, max_value=1e6, allow_nan=False, allow_infinity=False),
        "high": st.floats(min_value=0.01, max_value=1e6, allow_nan=False, allow_infinity=False),
        "low": st.floats(min_value=0.01, max_value=1e6, allow_nan=False, allow_infinity=False),
        "close": st.floats(min_value=0.01, max_value=1e6, allow_nan=False, allow_infinity=False),
        "volume": st.floats(min_value=0.0, max_value=1e9, allow_nan=False, allow_infinity=False),
        "synthetic": st.booleans(),
    }
)


@settings(max_examples=200)
@given(
    constituents=st.lists(_bar_strategy, min_size=1, max_size=50),
)
def test_property_10_ohlcv_fold_determinism(
    constituents: list[dict],
) -> None:
    """fold_bars() produces deterministic OHLCV aggregation matching arithmetic invariants."""
    result = _HistoricalBarFetcher.fold_bars(constituents)

    # open == first bar's open
    assert result["open"] == constituents[0]["open"]

    # high == max of all highs
    assert result["high"] == max(b["high"] for b in constituents)

    # low == min of all lows
    assert result["low"] == min(b["low"] for b in constituents)

    # close == last bar's close
    assert result["close"] == constituents[-1]["close"]

    # volume == sum of all volumes
    expected_volume = sum(b["volume"] for b in constituents)
    assert result["volume"] == expected_volume

    # timestamp == first bar's timestamp
    assert result["timestamp"] == constituents[0]["timestamp"]

    # synthetic == True only if ALL constituents are synthetic
    expected_synthetic = all(b.get("synthetic", False) for b in constituents)
    assert result["synthetic"] == expected_synthetic


# ── Property 5: Signal Freshness and No-Fly Zone Filtering ──────────────────
# Feature: strategy-dispatcher-computation-budget, Property 5: Signal Freshness and No-Fly Zone Filtering
#
# For any non-flat signal, if elapsed exceeds the timeframe's freshness
# window the signal is discarded.  Daily timeframe is exempt from both
# freshness expiry and no-fly zone blocking.
#
# Validates: Requirements 10.1, 10.2, 10.3

_INTRADAY_TIMEFRAMES = ["1 min", "5 mins", "15 mins", "1 hour", "4 hours"]


@settings(max_examples=200)
@given(
    timeframe=st.sampled_from(_INTRADAY_TIMEFRAMES),
    extra_seconds=st.floats(min_value=0.001, max_value=3600.0, allow_nan=False, allow_infinity=False),
)
def test_property_5_signal_freshness_expired_is_discarded(
    timeframe: str,
    extra_seconds: float,
) -> None:
    """Signals beyond the freshness window are always stale for intraday timeframes."""
    window = _FRESHNESS_WINDOWS[timeframe]
    assert window is not None  # intraday always has a window

    bar_close = datetime(2026, 6, 15, 14, 0, 0, tzinfo=UTC)
    # Signal time is window + extra_seconds past bar close → always expired
    signal_time = bar_close + window + timedelta(seconds=extra_seconds)

    assert _check_signal_freshness(bar_close, signal_time, timeframe) is False


@settings(max_examples=200)
@given(
    fraction=st.floats(min_value=0.0, max_value=1.0, allow_nan=False, allow_infinity=False),
)
def test_property_5_daily_always_fresh(
    fraction: float,
) -> None:
    """Daily signals are always fresh regardless of elapsed time."""
    bar_close = datetime(2026, 6, 15, 14, 0, 0, tzinfo=UTC)
    signal_time = bar_close + timedelta(hours=fraction * 24)
    assert _check_signal_freshness(bar_close, signal_time, "1 day") is True


@settings(max_examples=200)
@given(
    timeframe=st.sampled_from(_INTRADAY_TIMEFRAMES),
    fraction=st.floats(min_value=0.0, max_value=1.0, allow_nan=False, allow_infinity=False),
)
def test_property_5_within_window_is_fresh(
    timeframe: str,
    fraction: float,
) -> None:
    """Signals within the freshness window are always fresh."""
    window = _FRESHNESS_WINDOWS[timeframe]
    assert window is not None

    bar_close = datetime(2026, 6, 15, 14, 0, 0, tzinfo=UTC)
    # fraction * window → always within (or exactly at) the boundary
    signal_time = bar_close + timedelta(seconds=window.total_seconds() * fraction)
    assert _check_signal_freshness(bar_close, signal_time, timeframe) is True


# ── Property 11: Mode B Bar Boundary Alignment ──────────────────────────────
# Feature: strategy-dispatcher-computation-budget, Property 11: Mode B Bar Boundary Alignment
#
# For any intraday timeframe and any UTC timestamp, _compute_next_bar_boundary()
# returns a timestamp aligned to the bar period and strictly in the future.
#
# Validates: Requirements 11.1, 11.4

_STANDARD_TIMEFRAMES = ["1 min", "5 mins", "15 mins", "1 hour", "4 hours"]


@settings(max_examples=200)
@given(
    timeframe=st.sampled_from(_STANDARD_TIMEFRAMES),
    hour=st.integers(min_value=0, max_value=23),
    minute=st.integers(min_value=0, max_value=59),
    second=st.integers(min_value=0, max_value=59),
)
def test_property_11_bar_boundary_alignment(
    timeframe: str,
    hour: int,
    minute: int,
    second: int,
) -> None:
    """Bar boundary is aligned to the period and strictly in the future."""
    now = datetime(2026, 6, 15, hour, minute, second, tzinfo=UTC)
    boundary = _compute_next_bar_boundary(timeframe, now)

    period_sec = BAR_PERIOD_SECONDS[timeframe]

    # Strictly in the future
    assert boundary > now, f"boundary {boundary} must be > now {now}"

    # Aligned: seconds since midnight must be divisible by period
    midnight = boundary.replace(hour=0, minute=0, second=0, microsecond=0)
    secs_since_midnight = (boundary - midnight).total_seconds()
    remainder = secs_since_midnight % period_sec
    assert remainder == 0.0, f"boundary {boundary} not aligned to {period_sec}s period (remainder={remainder})"

    # No sub-second components
    assert boundary.microsecond == 0


# ── Property 13: Dispatch Mode Resolution Priority ───────────────────────────
# Feature: strategy-dispatcher-computation-budget, Property 13: Dispatch Mode Resolution Priority
#
# For any strategy name and timeframe, the effective mode follows the
# priority: per-strategy override > daily auto-fallback > global default.
#
# Validates: Requirements 9.3


@settings(max_examples=200)
@given(
    strategy_name=st.text(
        min_size=1, max_size=20, alphabet=st.characters(whitelist_categories=("Ll", "Nd"), whitelist_characters="_")
    ),
    timeframe=st.sampled_from(["1 min", "5 mins", "15 mins", "1 hour", "4 hours", "1 day"]),
    global_mode=st.sampled_from(["tick", "historical_wake"]),
    has_override=st.booleans(),
    override_mode=st.sampled_from(["tick", "historical_wake"]),
)
def test_property_13_dispatch_mode_resolution_priority(
    strategy_name: str,
    timeframe: str,
    global_mode: str,
    has_override: bool,
    override_mode: str,
) -> None:
    """Dispatch mode resolution follows strict priority ordering."""
    cfg = MagicMock()
    cfg.dispatch_mode = global_mode
    cfg.strategy_dispatch_modes = {strategy_name: override_mode} if has_override else {}

    result = _resolve_dispatch_mode(strategy_name, timeframe, cfg)

    if has_override:
        # Priority 1: per-strategy override always wins
        assert result == override_mode
    elif timeframe == "1 day":
        # Priority 2: daily auto-fallback
        assert result == "historical_wake"
    else:
        # Priority 3: global default
        assert result == global_mode


# ── Property 14: Daily Strategy Single-Wake Per Trading Day ──────────────────
# Feature: strategy-dispatcher-computation-budget, Property 14: Daily Strategy Single-Wake Per Trading Day
#
# For any daily strategy, weekend days are skipped.
# Validated via _is_trading_day() returning False for Sat/Sun.
#
# Validates: Requirements 8.6, 8.8


@settings(max_examples=200)
@given(
    year=st.integers(min_value=2020, max_value=2030),
    month=st.integers(min_value=1, max_value=12),
    day=st.integers(min_value=1, max_value=28),  # safe for all months
)
def test_property_14_daily_strategy_weekend_skip(
    year: int,
    month: int,
    day: int,
) -> None:
    """_is_trading_day() returns False for Saturday/Sunday, True for weekdays."""
    dt = datetime(year, month, day, tzinfo=UTC)
    weekday = dt.weekday()

    result = _is_trading_day(dt)

    if weekday >= 5:
        assert result is False, f"{dt.date()} is weekday={weekday} (weekend) but returned True"
    else:
        assert result is True, f"{dt.date()} is weekday={weekday} (weekday) but returned False"


# ── Property 20: Config Validation — Invalid Dispatch Mode Rejection ─────────
# Feature: strategy-dispatcher-computation-budget, Property 20: Config Validation — Invalid Dispatch Mode Rejection
#
# For any invalid dispatch mode string, ExecutionConfig raises ValidationError.
#
# Validates: Requirements 15.5, 15.6

_VALID_MODES = {"tick", "historical_wake"}


@settings(max_examples=200)
@given(
    bad_mode=st.text(min_size=1, max_size=30).filter(lambda s: s not in _VALID_MODES),
)
def test_property_20_invalid_dispatch_mode_rejected(
    bad_mode: str,
) -> None:
    """Any string not in {'tick', 'historical_wake'} is rejected by ExecutionConfig."""
    # Test global dispatch_mode field
    try:
        ExecutionConfig(dispatch_mode=bad_mode)  # type: ignore[arg-type]
        # If Pydantic's Literal["tick", "historical_wake"] didn't reject it,
        # something is wrong
        raise AssertionError(f"Expected ValidationError for dispatch_mode={bad_mode!r}")
    except ValidationError:
        pass  # Expected

    # Test per-strategy dispatch mode override
    try:
        ExecutionConfig(strategy_dispatch_modes={"test_strategy": bad_mode})
        raise AssertionError(f"Expected ValidationError for strategy_dispatch_modes value={bad_mode!r}")
    except ValidationError:
        pass  # Expected


# ── Shared helpers for dispatch property tests ───────────────────────────────


def _prop_make_dispatcher(
    *,
    kill_switch: bool = False,
    strategy_state: str = "active",
) -> StrategyDispatcher:
    """Build a StrategyDispatcher with mocked dependencies for property tests."""
    config = SystemConfig()
    mock_context = MagicMock()
    mock_context.config = config

    mock_sp = MagicMock()
    mock_sp.get_state.return_value = strategy_state

    kill_event = asyncio.Event()
    if kill_switch:
        kill_event.set()

    return StrategyDispatcher(
        context=mock_context,
        feed_manager=MagicMock(),
        execution_manager=AsyncMock(),
        state_persistence=mock_sp,
        gateway=MagicMock(),
        kill_switch_event=kill_event,
    )


def _prop_make_active(
    *,
    bars_delivered: int = 20,
    min_warmup_bars: int = 20,
    signal_return: dict | None = None,
) -> _ActiveStrategy:
    """Build an _ActiveStrategy with a mock strategy instance for property tests."""
    mock_strategy = MagicMock()
    mock_strategy.name = "prop_strat"
    mock_strategy.timeframe = "5 mins"
    mock_strategy.min_warmup_bars = min_warmup_bars

    default_signal = {
        "signal": 1,
        "confidence": 0.8,
        "target_position_size": 100.0,
        "metadata": {"stop_loss_price": 145.0, "take_profit_price": 160.0},
    }
    mock_strategy.generate_signals.return_value = signal_return if signal_return is not None else default_signal

    mock_enforcer = MagicMock()
    mock_enforcer.check.return_value = "ok"
    mock_enforcer.hard_kill_timeout_seconds = 10.0

    return _ActiveStrategy(
        name="prop_strat",
        instance=mock_strategy,
        contract=MagicMock(),
        timeframe="5 mins",
        min_warmup_bars=min_warmup_bars,
        dispatch_mode="tick",
        budget_enforcer=mock_enforcer,
        bars_delivered=bars_delivered,
    )


def _prop_make_df() -> pd.DataFrame:
    """Build a minimal DataFrame for property dispatch tests."""
    return pd.DataFrame(
        {"close": [150.0, 151.0, 152.0]},
        index=pd.date_range("2026-01-05 14:00", periods=3, freq="5min", tz="UTC"),
    )


# ── Property 2: Dispatch Gating — State and Warmup ──────────────────────────
# Feature: strategy-dispatcher-computation-budget, Property 2: Dispatch Gating — State and Warmup
#
# For any strategy not in "active" state and any strategy with
# bars_delivered < min_warmup_bars, the dispatcher SHALL NOT invoke
# generate_signals().
#
# Validates: Requirements 2.1, 2.8

_NON_ACTIVE_STATES = [
    "promoted",
    "paused",
    "isolated",
    "disabled",
    "flattened",
    "discovered",
    "validated",
    "backtested",
]


@settings(max_examples=200)
@given(
    state=st.sampled_from(_NON_ACTIVE_STATES),
)
def test_property_2_non_active_state_blocks_dispatch(state: str) -> None:
    """For any non-active state, generate_signals() is never called."""
    dispatcher = _prop_make_dispatcher(strategy_state=state)
    active = _prop_make_active()
    bar_close = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)

    asyncio.run(dispatcher._dispatch_bar(active, bar_close, _prop_make_df(), 152.0))

    active.instance.generate_signals.assert_not_called()


@settings(max_examples=200)
@given(
    bars_delivered=st.integers(min_value=0, max_value=99),
    min_warmup=st.integers(min_value=1, max_value=100),
)
def test_property_2_warmup_gating_blocks_dispatch(
    bars_delivered: int,
    min_warmup: int,
) -> None:
    """When bars_delivered < min_warmup_bars, generate_signals() is never called."""
    # Only test cases where warmup is NOT met
    if bars_delivered >= min_warmup:
        return

    dispatcher = _prop_make_dispatcher()
    active = _prop_make_active(bars_delivered=bars_delivered, min_warmup_bars=min_warmup)
    bar_close = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)

    asyncio.run(dispatcher._dispatch_bar(active, bar_close, _prop_make_df(), 152.0))

    active.instance.generate_signals.assert_not_called()
    assert active.bars_delivered == bars_delivered + 1  # incremented


# ── Property 4: Signal Validation Routes Correctly Without Isolation ─────────
# Feature: strategy-dispatcher-computation-budget, Property 4: Signal Validation Routes Correctly Without Isolation
#
# If validation fails, signal is discarded but no isolation. If signal == 0,
# no submission. If signal != 0 and valid, submitted.
#
# Validates: Requirements 2.3, 2.5, 2.6


@settings(max_examples=100)
@given(
    signal_value=st.sampled_from([-1, 0, 1]),
    confidence=st.floats(min_value=0.0, max_value=1.0, allow_nan=False, allow_infinity=False),
    position_size=st.floats(min_value=0.0, max_value=10000.0, allow_nan=False, allow_infinity=False),
)
def test_property_4_valid_signal_routing(
    signal_value: int,
    confidence: float,
    position_size: float,
) -> None:
    """Valid signals route correctly: flat → no submit, non-flat → submitted."""
    from unittest.mock import patch

    signal_dict = {
        "signal": signal_value,
        "confidence": confidence,
        "target_position_size": position_size,
        "metadata": {"stop_loss_price": 145.0, "take_profit_price": 160.0},
    }

    dispatcher = _prop_make_dispatcher()
    active = _prop_make_active(signal_return=signal_dict)
    bar_close = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)

    with (
        patch("src.execution.orchestration.dispatcher._check_signal_freshness", return_value=True),
        patch("src.execution.orchestration.dispatcher._check_no_fly_zone", return_value=True),
    ):
        asyncio.run(dispatcher._dispatch_bar(active, bar_close, _prop_make_df(), 152.0))

    em = dispatcher._execution_manager
    if signal_value == 0:
        em.submit_signal.assert_not_awaited()
    else:
        em.submit_signal.assert_awaited_once()


@settings(max_examples=100)
@given(
    bad_signal=st.integers(min_value=2, max_value=100),
)
def test_property_4_invalid_signal_no_isolation(bad_signal: int) -> None:
    """Invalid signal value → discarded, but no isolation triggered."""
    from unittest.mock import patch

    signal_dict = {
        "signal": bad_signal,
        "confidence": 0.5,
        "target_position_size": 100.0,
        "metadata": {"stop_loss_price": 145.0, "take_profit_price": 160.0},
    }

    dispatcher = _prop_make_dispatcher()
    active = _prop_make_active(signal_return=signal_dict)
    bar_close = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)

    with patch.object(dispatcher, "_isolate_strategy", new_callable=AsyncMock) as mock_isolate:
        asyncio.run(dispatcher._dispatch_bar(active, bar_close, _prop_make_df(), 152.0))

    mock_isolate.assert_not_awaited()
    dispatcher._execution_manager.submit_signal.assert_not_awaited()


# ── Property 6: Kill Switch Halts All Signal Processing ──────────────────────
# Feature: strategy-dispatcher-computation-budget, Property 6: Kill Switch Halts All Signal Processing
#
# When kill_switch_event.is_set(), no generate_signals() invocations and
# no signal submissions occur.
#
# Validates: Requirements 14.1, 14.2, 14.3, 14.4


@settings(max_examples=200)
@given(
    bars_delivered=st.integers(min_value=0, max_value=100),
    min_warmup=st.integers(min_value=1, max_value=50),
)
def test_property_6_kill_switch_halts_all(
    bars_delivered: int,
    min_warmup: int,
) -> None:
    """With kill switch set, no generate_signals() and no submissions regardless of state."""
    dispatcher = _prop_make_dispatcher(kill_switch=True)
    active = _prop_make_active(bars_delivered=bars_delivered, min_warmup_bars=min_warmup)
    bar_close = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)

    asyncio.run(dispatcher._dispatch_bar(active, bar_close, _prop_make_df(), 152.0))

    active.instance.generate_signals.assert_not_called()
    dispatcher._execution_manager.submit_signal.assert_not_awaited()


# ── Property 7: Activation Gating — Weight, Security, and Uniqueness ─────────
# Feature: strategy-dispatcher-computation-budget, Property 7: Activation Gating — Weight, Security, and Uniqueness


def _mock_tg() -> MagicMock:
    """Mock TaskGroup that properly closes coroutines from create_task."""
    mock = MagicMock()

    def _consume(coro: object) -> MagicMock:
        if hasattr(coro, "close"):
            coro.close()  # type: ignore[union-attr]
        return MagicMock()

    mock.create_task = _consume
    return mock


#
# For any strategy: if not in weights -> rejected; if VG-02 fails -> rejected;
# if duplicate name -> rejected. No rejected strategy gets DB state "active".
#
# Validates: Requirements 5.2, 5.4


@_dc
class _MockVR:
    """Lightweight stand-in for ValidationResult."""

    is_valid: bool
    strategy_name: str
    violations: list = _field(default_factory=list)

    @property
    def has_errors(self) -> bool:
        return not self.is_valid


class _MockStrat:
    """Stand-in for a BaseStrategy subclass."""

    def __init__(self, name: str = "prop_s", timeframe: str = "5 mins") -> None:
        self._name = name
        self._timeframe = timeframe
        self.contract = MagicMock()
        self.contract.conId = 99

    @property
    def name(self) -> str:
        return self._name

    @property
    def timeframe(self) -> str:
        return self._timeframe

    @property
    def min_warmup_bars(self) -> int:
        return 20

    def generate_signals(self, df: pd.DataFrame) -> dict:
        return {
            "signal": 0,
            "confidence": 0.0,
            "target_position_size": 0.0,
            "metadata": {"stop_loss_price": 1.0, "take_profit_price": 2.0},
        }

    def on_fill(self, fill_event: dict) -> None:
        return


_REJECTION_CAUSES = ["no_weight", "vg02_fail", "duplicate"]


@settings(max_examples=100)
@given(
    cause=st.sampled_from(_REJECTION_CAUSES),
)
def test_property_7_rejected_strategy_never_active(cause: str) -> None:
    """A strategy rejected for weight/VG-02/duplicate never reaches 'active' state."""
    config = SystemConfig(
        execution={"strategies": ["test_s"]},
        capital={"strategy_weights": {"test_s": 0.5} if cause != "no_weight" else {}},
    )
    mock_ctx = MagicMock()
    mock_ctx.config = config
    mock_sp = MagicMock()
    mock_sp.get_state.side_effect = KeyError("not registered")

    dispatcher = StrategyDispatcher(
        context=mock_ctx,
        feed_manager=AsyncMock(),
        execution_manager=MagicMock(),
        state_persistence=mock_sp,
        gateway=MagicMock(),
        kill_switch_event=asyncio.Event(),
    )

    activated: set[str] = {"test_s"} if cause == "duplicate" else set()
    vr_valid = cause != "vg02_fail"

    with (
        patch("src.strategy.validation_gate.validate_strategy_module") as mock_vsm,
        patch("src.strategy.validation_gate.load_strategy_class") as mock_lsc,
    ):
        mock_vsm.return_value = _MockVR(is_valid=vr_valid, strategy_name="test_s")
        mock_lsc.return_value = lambda: _MockStrat(name="test_s")
        asyncio.run(dispatcher._activate_single_strategy("test_s", _mock_tg(), activated))

    # No strategy should be in the active dict
    assert "test_s" not in dispatcher._active_strategies
    # register_strategy should NOT have been called for no_weight
    if cause == "no_weight":
        mock_sp.register_strategy.assert_not_called()
    # transition_state to "active" should NOT have been called for any rejection cause
    active_transitions = [
        c for c in mock_sp.transition_state.call_args_list if len(c.args) >= 2 and c.args[1] == "active"
    ]
    assert active_transitions == []


# ── Property 19: Boot Phase Gating ──────────────────────────────────────────
# Feature: strategy-dispatcher-computation-budget, Property 19: Boot Phase Gating
#
# For any session phase other than "operational", no strategies are activated
# and no signals dispatched. This is enforced by _wait_for_operational() in
# Layer 9, but we validate the contract: the dispatcher only activates
# strategies when explicitly called (not automatically on construction).
#
# Validates: Requirements 1.5

_NON_OPERATIONAL_PHASES = ["booting", "reconciling", "gap_filling", "shutting_down", "stopped", "crashed"]


@settings(max_examples=100)
@given(
    phase=st.sampled_from(_NON_OPERATIONAL_PHASES),
)
def test_property_19_non_operational_no_activation(phase: str) -> None:
    """Dispatcher construction does not activate strategies — activation is explicit.

    This validates that the mere existence of a dispatcher in a non-operational
    phase does not cause any strategy activation. The _wait_for_operational()
    gate (Layer 9) is the enforcement mechanism; here we verify the precondition
    that construction is side-effect free.
    """
    config = SystemConfig(
        execution={"strategies": ["my_strat"]},
        capital={"strategy_weights": {"my_strat": 0.5}},
    )
    mock_ctx = MagicMock()
    mock_ctx.config = config
    mock_sp = MagicMock()
    mock_sp.get_session_state.return_value = {"phase": phase}

    dispatcher = StrategyDispatcher(
        context=mock_ctx,
        feed_manager=AsyncMock(),
        execution_manager=MagicMock(),
        state_persistence=mock_sp,
        gateway=MagicMock(),
        kill_switch_event=asyncio.Event(),
    )

    # Construction alone must not activate any strategies
    assert dispatcher._active_strategies == {}
    mock_sp.register_strategy.assert_not_called()
    mock_sp.transition_state.assert_not_called()


# ── Property 1: Fault Isolation Preserves Other Strategies ───────────────────
# Feature: strategy-dispatcher-computation-budget, Property 1: Fault Isolation Preserves Other Strategies
#
# For N strategies, if one raises Exception, the remaining N-1 continue
# unaffected in _active_strategies.
#
# Validates: Requirements 1.2


@settings(max_examples=100)
@given(
    n_strategies=st.integers(min_value=2, max_value=5),
    fault_index=st.integers(min_value=0, max_value=4),
)
def test_property_1_fault_isolation_preserves_others(
    n_strategies: int,
    fault_index: int,
) -> None:
    """Isolating one strategy leaves all others in _active_strategies."""
    fault_index = fault_index % n_strategies  # ensure valid index

    config = SystemConfig()
    mock_ctx = MagicMock()
    mock_ctx.config = config
    mock_ctx.audit_db_path = None

    dispatcher = StrategyDispatcher(
        context=mock_ctx,
        feed_manager=AsyncMock(),
        execution_manager=MagicMock(),
        state_persistence=MagicMock(),
        gateway=AsyncMock(),
        kill_switch_event=asyncio.Event(),
    )

    # Populate N strategies
    names = [f"strat_{i}" for i in range(n_strategies)]
    for name in names:
        mock_enforcer = MagicMock()
        mock_enforcer.hard_kill_timeout_seconds = 10.0
        mock_enforcer.check.return_value = "ok"
        active = _ActiveStrategy(
            name=name,
            instance=MagicMock(),
            contract=MagicMock(),
            timeframe="5 mins",
            min_warmup_bars=20,
            dispatch_mode="historical_wake",
            budget_enforcer=mock_enforcer,
        )
        dispatcher._active_strategies[name] = active

    # Isolate the faulting strategy
    faulting = dispatcher._active_strategies[names[fault_index]]
    asyncio.run(dispatcher._isolate_strategy(faulting, "test_fault"))

    # Faulting strategy removed
    assert names[fault_index] not in dispatcher._active_strategies

    # All others remain
    for i, name in enumerate(names):
        if i != fault_index:
            assert name in dispatcher._active_strategies, (
                f"Strategy '{name}' should still be active after isolating '{names[fault_index]}'"
            )


# ── Property 8: Isolation Protocol Completeness ─────────────────────────────
# Feature: strategy-dispatcher-computation-budget, Property 8: Isolation Protocol Completeness
#
# All steps execute in order. Step failure does not prevent subsequent steps.
# Virtual ledger positions are retained (not touched by isolation).
#
# Validates: Requirements 4.1, 4.7

_STEP_FAILURE_COMBOS = [
    (True, False, False, False),  # step (a) fails
    (False, True, False, False),  # step (b) fails
    (False, False, True, False),  # step (c) fails
    (False, False, False, True),  # step (f) fails
    (True, True, False, False),  # steps (a)+(b) fail
    (True, True, True, True),  # all optional steps fail
    (False, False, False, False),  # no failures
]


@settings(max_examples=100)
@given(
    combo_idx=st.integers(min_value=0, max_value=len(_STEP_FAILURE_COMBOS) - 1),
)
def test_property_8_isolation_protocol_completeness(combo_idx: int) -> None:
    """All isolation steps execute regardless of individual step failures."""
    fail_a, fail_b, fail_c, fail_f = _STEP_FAILURE_COMBOS[combo_idx]

    config = SystemConfig()
    mock_ctx = MagicMock()
    mock_ctx.config = config
    mock_ctx.audit_db_path = None

    mock_sp = MagicMock()
    if fail_a:
        mock_sp.transition_state.side_effect = StateTransitionError("bad transition")

    mock_em = MagicMock()
    mock_fm = AsyncMock()
    if fail_c:
        mock_fm.unsubscribe.side_effect = RuntimeError("fm crash")

    mock_notifier = AsyncMock()
    if fail_f:
        mock_notifier.send_alert.side_effect = RuntimeError("notify fail")

    dispatcher = StrategyDispatcher(
        context=mock_ctx,
        feed_manager=mock_fm,
        execution_manager=mock_em,
        state_persistence=mock_sp,
        gateway=AsyncMock(),
        kill_switch_event=asyncio.Event(),
        notifier=mock_notifier,
    )

    active = _ActiveStrategy(
        name="p8_strat",
        instance=MagicMock(),
        contract=MagicMock(),
        timeframe="5 mins",
        min_warmup_bars=20,
        dispatch_mode="tick",
        budget_enforcer=MagicMock(),
    )

    if fail_b:
        with patch.object(
            dispatcher, "cancel_strategy_orders", new_callable=AsyncMock, side_effect=RuntimeError("cancel fail")
        ):
            dispatcher._active_strategies["p8_strat"] = active
            asyncio.run(dispatcher._isolate_strategy(active, "test"))
    else:
        dispatcher._active_strategies["p8_strat"] = active
        asyncio.run(dispatcher._isolate_strategy(active, "test"))

    # Step (a): transition_state always called (even if it fails)
    mock_sp.transition_state.assert_called_once()

    # Step (d): EM deregister always called
    mock_em.deregister_strategy.assert_called_once_with("p8_strat")

    # Step (f): notifier always called (even if it fails)
    mock_notifier.send_alert.assert_awaited_once()

    # Strategy removed from active dict regardless of failures
    assert "p8_strat" not in dispatcher._active_strategies


# ── Property 9: Data Exception Threshold ─────────────────────────────────────
# Feature: strategy-dispatcher-computation-budget, Property 9: Data Exception Threshold
#
# Consecutive counter increments on failure, resets on success.
# At exactly 5, isolation triggers.
#
# Validates: Requirements 4.2

# Note: The data exception threshold is enforced at the dispatch loop level
# (Layers 7-8), not inside _dispatch_bar(). _dispatch_bar() only resets the
# counter to 0 on successful dispatch. The counter is incremented by the
# dispatch loop when it encounters empty DataFrames or fetch failures.
#
# For this property test, we verify the _ActiveStrategy counter mechanics:
# - Successful _dispatch_bar calls reset data_exception_counter to 0
# - The counter is a plain int field that can be externally incremented


@settings(max_examples=200)
@given(
    initial_counter=st.integers(min_value=0, max_value=10),
)
def test_property_9_data_exception_counter_reset_on_success(initial_counter: int) -> None:
    """Successful _dispatch_bar resets data_exception_counter to 0 from any starting value."""
    config = SystemConfig()
    mock_ctx = MagicMock()
    mock_ctx.config = config

    mock_sp = MagicMock()
    mock_sp.get_state.return_value = "active"

    dispatcher = StrategyDispatcher(
        context=mock_ctx,
        feed_manager=MagicMock(),
        execution_manager=AsyncMock(),
        state_persistence=mock_sp,
        gateway=MagicMock(),
        kill_switch_event=asyncio.Event(),
    )

    mock_enforcer = MagicMock()
    mock_enforcer.check.return_value = "ok"
    mock_enforcer.hard_kill_timeout_seconds = 10.0

    mock_instance = MagicMock()
    mock_instance.generate_signals.return_value = {
        "signal": 0,
        "confidence": 0.0,
        "target_position_size": 0.0,
        "metadata": {"stop_loss_price": 1.0, "take_profit_price": 2.0},
    }

    active = _ActiveStrategy(
        name="p9_strat",
        instance=mock_instance,
        contract=MagicMock(),
        timeframe="5 mins",
        min_warmup_bars=1,
        dispatch_mode="tick",
        budget_enforcer=mock_enforcer,
        bars_delivered=10,
        data_exception_counter=initial_counter,
    )

    bar_close = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)
    df = pd.DataFrame(
        {"close": [150.0]},
        index=pd.date_range("2026-01-05 14:05", periods=1, freq="5min", tz="UTC"),
    )

    asyncio.run(dispatcher._dispatch_bar(active, bar_close, df, 152.0))

    # Flat signal (signal=0) is a successful dispatch → counter reset
    assert active.data_exception_counter == 0


# ── Property 12: Per-Strategy Task and Queue Independence ────────────────────
# Feature: strategy-dispatcher-computation-budget, Property 12: Per-Strategy Task and Queue Independence
#
# For N strategies in Mode A, each has its own Task and Queue. Cancellation
# of one does not affect another.
#
# Validates: Requirements 1.1, 6.2, 9.5


@settings(max_examples=50)
@given(
    n_strategies=st.integers(min_value=2, max_value=5),
    cancel_index=st.integers(min_value=0, max_value=4),
)
def test_property_12_per_strategy_task_queue_independence(
    n_strategies: int,
    cancel_index: int,
) -> None:
    """Cancelling one strategy's Mode A task does not affect other strategies' tasks."""
    cancel_index = cancel_index % n_strategies

    config = SystemConfig()
    mock_ctx = MagicMock()
    mock_ctx.config = config
    mock_ctx.audit_db_path = None

    kill_event = asyncio.Event()

    dispatcher = StrategyDispatcher(
        context=mock_ctx,
        feed_manager=MagicMock(),
        execution_manager=MagicMock(),
        state_persistence=MagicMock(),
        gateway=AsyncMock(),
        kill_switch_event=kill_event,
    )

    # Create N strategies, each with its own queue and a mock task
    names = [f"strat_{i}" for i in range(n_strategies)]
    tasks: dict[str, asyncio.Future[None]] = {}

    async def _run() -> None:
        for name in names:
            queue: asyncio.Queue[dict] = asyncio.Queue()
            mock_enforcer = MagicMock()
            mock_enforcer.hard_kill_timeout_seconds = 10.0

            active = _ActiveStrategy(
                name=name,
                instance=MagicMock(),
                contract=MagicMock(),
                timeframe="5 mins",
                min_warmup_bars=20,
                dispatch_mode="tick",
                budget_enforcer=mock_enforcer,
                consumer_queue=queue,
                con_id=1000 + int(name.split("_")[1]),
            )
            dispatcher._active_strategies[name] = active

            # Create a future to simulate a running task
            future: asyncio.Future[None] = asyncio.get_event_loop().create_future()
            active.task = future  # type: ignore[assignment]
            tasks[name] = future

        # Cancel the target strategy's task
        target_name = names[cancel_index]
        target_task = tasks[target_name]
        target_task.cancel()

        # Verify cancelled strategy's task is cancelled
        assert target_task.cancelled()

        # Verify all OTHER strategies' tasks are NOT cancelled
        for i, name in enumerate(names):
            if i != cancel_index:
                assert not tasks[name].cancelled(), (
                    f"Strategy '{name}' task should NOT be cancelled when '{target_name}' is cancelled"
                )

        # Verify all OTHER strategies are still in _active_strategies
        for i, name in enumerate(names):
            if i != cancel_index:
                assert name in dispatcher._active_strategies

        # Verify each strategy has its own distinct queue
        queues = [
            dispatcher._active_strategies[name].consumer_queue
            for name in names
            if name in dispatcher._active_strategies
        ]
        assert len(queues) == len({id(q) for q in queues}), "Each strategy must have its own distinct queue instance"

    asyncio.run(_run())


# ── Property 15: Daily Strategy Lookahead Prevention ─────────────────────────
# Feature: strategy-dispatcher-computation-budget, Property 15: Daily Strategy Lookahead Prevention
#
# For any daily strategy at wake time, the DataFrame has yesterday's bar
# as the most recent row.  Today's bar is absent.
#
# Validates: Requirements 8.4


@settings(max_examples=100)
@given(
    days_ago=st.integers(min_value=1, max_value=10),
)
def test_property_15_daily_lookahead_prevention(days_ago: int) -> None:
    """Today's bar is always filtered out.  Only past bars survive."""
    today = datetime.now(UTC).date()
    past_date = today - timedelta(days=days_ago)
    today_bar = {
        "timestamp": datetime(today.year, today.month, today.day, 14, 0, tzinfo=UTC),
        "open": 100.0,
        "high": 110.0,
        "low": 95.0,
        "close": 105.0,
        "volume": 1000.0,
        "synthetic": False,
    }
    past_bar = {
        "timestamp": datetime(past_date.year, past_date.month, past_date.day, 14, 0, tzinfo=UTC),
        "open": 99.0,
        "high": 109.0,
        "low": 94.0,
        "close": 104.0,
        "volume": 900.0,
        "synthetic": False,
    }

    bars = [today_bar, past_bar]

    # Apply the same filter the daily loop uses: exclude today's date
    filtered = [b for b in bars if _validate_bar(b) and _bar_date(b) < today]

    # Today's bar must be excluded
    for b in filtered:
        assert _bar_date(b) < today, f"Bar dated {_bar_date(b)} should not appear (today={today})"

    # Past bar must be included
    assert len(filtered) == 1
    assert _bar_date(filtered[0]) == past_date


# ── Property 16: Mode B Initial Warmup Fill ──────────────────────────────────
# Feature: strategy-dispatcher-computation-budget, Property 16: Mode B Initial Warmup Fill
#
# For any Mode B strategy with min_warmup_bars = W, the initial fetch
# creates a rolling_window with maxlen = W + 50.
#
# Validates: Requirements 7.10


@settings(max_examples=200)
@given(
    warmup=st.integers(min_value=1, max_value=500),
)
def test_property_16_mode_b_warmup_fill_window_depth(warmup: int) -> None:
    """Rolling window maxlen is always min_warmup_bars + 50."""
    config = SystemConfig()
    mock_ctx = MagicMock()
    mock_ctx.config = config
    mock_ctx.audit_db_path = None

    dispatcher = StrategyDispatcher(
        context=mock_ctx,
        feed_manager=MagicMock(),
        execution_manager=MagicMock(),
        state_persistence=MagicMock(),
        gateway=AsyncMock(),
        kill_switch_event=asyncio.Event(),
    )

    mock_enforcer = MagicMock()
    mock_enforcer.hard_kill_timeout_seconds = 10.0

    active = _ActiveStrategy(
        name="p16_strat",
        instance=MagicMock(),
        contract=MagicMock(),
        timeframe="5 mins",
        min_warmup_bars=warmup,
        dispatch_mode="historical_wake",
        budget_enforcer=mock_enforcer,
        bars_delivered=0,
    )

    async def _run() -> None:
        await dispatcher._initial_warmup_fill(active)

    with patch.object(
        _HistoricalBarFetcher,
        "fetch_bars",
        new_callable=AsyncMock,
        return_value=[],
    ):
        asyncio.run(_run())

    assert active.rolling_window is not None
    assert active.rolling_window.maxlen == warmup + 50


# ── Property 17: Mode B Pacing Feasibility Check ────────────────────────────
# Feature: strategy-dispatcher-computation-budget, Property 17: Mode B Pacing Feasibility Check
#
# For any set of Mode B strategies, if total pacing (count x 11s) exceeds
# the bar period, activation is rejected.
#
# Validates: Requirements 7.11


@settings(max_examples=200)
@given(
    existing_count=st.integers(min_value=0, max_value=50),
    timeframe=st.sampled_from(["1 min", "5 mins", "15 mins", "1 hour", "4 hours"]),
)
def test_property_17_pacing_feasibility(existing_count: int, timeframe: str) -> None:
    """If total pacing > bar period, check_pacing_feasibility returns False."""
    config = SystemConfig()
    mock_ctx = MagicMock()
    mock_ctx.config = config

    dispatcher = StrategyDispatcher(
        context=mock_ctx,
        feed_manager=MagicMock(),
        execution_manager=MagicMock(),
        state_persistence=MagicMock(),
        gateway=MagicMock(),
        kill_switch_event=asyncio.Event(),
    )

    # Populate existing Mode B strategies
    for i in range(existing_count):
        dispatcher._active_strategies[f"mb_{i}"] = _ActiveStrategy(
            name=f"mb_{i}",
            instance=MagicMock(),
            contract=MagicMock(),
            timeframe=timeframe,
            min_warmup_bars=20,
            dispatch_mode="historical_wake",
        )

    result = dispatcher.check_pacing_feasibility(timeframe)

    period_sec = BAR_PERIOD_SECONDS[timeframe]
    total_pacing = (existing_count + 1) * _PACING_SECONDS

    if total_pacing > period_sec:
        assert result is False, (
            f"Expected False: {existing_count + 1} strategies x {_PACING_SECONDS}s "
            f"= {total_pacing}s > {period_sec}s bar period"
        )
    else:
        assert result is True, (
            f"Expected True: {existing_count + 1} strategies x {_PACING_SECONDS}s "
            f"= {total_pacing}s <= {period_sec}s bar period"
        )
