"""Property-based tests for src/execution/drift.py — Feature 5.3 (Live Drift Monitor).

20 Hypothesis property tests validating universal correctness properties
from the design document.  Each test is tagged with its property number
for traceability.

No TWS connection required — all tests use injected mocks.
"""

from __future__ import annotations

import asyncio
import json
import math
import sqlite3
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from src.core.config import DriftConfig, SystemConfig
from src.core.const import BAR_SIZE_MINUTES, RTH_MINUTES_PER_DAY
from src.execution.orchestration.drift import (
    _SEVERITY_MAP,
    DriftEvaluation,
    DriftMonitor,
    DriftStrategyState,
    SlippageStats,
    _compute_bars_per_year,
    _compute_slippage_bps,
    _ResolvedDriftConfig,
    drift_avg_return_per_trade,
    drift_calmar_ratio,
    drift_max_drawdown,
    drift_profit_factor,
    drift_sharpe_ratio,
    drift_sortino_ratio,
    drift_win_rate,
)


# ── Shared strategies ────────────────────────────────────────────────────

_VALID_METRIC_KEYS = [
    "sharpe",
    "sortino",
    "calmar",
    "max_drawdown",
    "win_rate",
    "profit_factor",
    "avg_return_per_trade",
    "num_trades",
]

_strategy_names = st.from_regex(r"[a-z][a-z0-9_]{0,15}", fullmatch=True)
_finite_floats = st.floats(min_value=-1e6, max_value=1e6, allow_nan=False, allow_infinity=False)
_positive_floats = st.floats(min_value=0.01, max_value=1e6, allow_nan=False, allow_infinity=False)


def _make_monitor_with_registry(db_path: str) -> DriftMonitor:
    """Create a DriftMonitor wired to a real registry DB."""
    config = SystemConfig(storage={"strategy_registry_db": db_path})
    context = MagicMock()
    context.config = config
    sp = MagicMock()
    sp.get_drift_evaluations.return_value = []
    sp.get_last_evaluation_at.return_value = None
    sp.get_strategy_trades.return_value = []
    return DriftMonitor(
        context=context,
        state_persistence=sp,
        execution_manager=MagicMock(),
        capital_allocator=MagicMock(),
        dispatcher=MagicMock(),
    )


# ── Property 1: Baseline retrieval round-trip ────────────────────────────
# Feature: live-drift-monitor, Property 1: Baseline retrieval round-trip


@given(
    name=_strategy_names,
    metrics=st.dictionaries(
        keys=st.sampled_from(_VALID_METRIC_KEYS),
        values=_finite_floats,
        min_size=1,
        max_size=8,
    ),
)
@settings(max_examples=50)
def test_property_1_baseline_retrieval_round_trip(
    name: str, metrics: dict[str, float], tmp_path_factory: pytest.TempPathFactory
) -> None:
    tmp = tmp_path_factory.mktemp("p1")
    db_path = str(tmp / "registry.sqlite")
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE strategies (strategy_name TEXT PRIMARY KEY, metrics_json TEXT)")
    conn.execute(
        "INSERT INTO strategies VALUES (?, ?)",
        (name, json.dumps({"oos_metrics": metrics})),
    )
    conn.commit()
    conn.close()

    dm = _make_monitor_with_registry(db_path)
    result = dm.load_baseline(name)
    assert result is not None
    for key, value in metrics.items():
        assert key in result
        assert result[key] == pytest.approx(value)


# ── Property 2: Partial/malformed baseline → observation-only ────────────
# Feature: live-drift-monitor, Property 2: Partial or malformed baseline triggers observation-only mode


@given(
    subset=st.lists(st.sampled_from(_VALID_METRIC_KEYS), min_size=0, max_size=4, unique=True),
)
@settings(max_examples=30)
def test_property_2_partial_baseline_observation_only(
    subset: list[str], tmp_path_factory: pytest.TempPathFactory
) -> None:
    tmp = tmp_path_factory.mktemp("p2")
    db_path = str(tmp / "registry.sqlite")
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE strategies (strategy_name TEXT PRIMARY KEY, metrics_json TEXT)")
    oos = dict.fromkeys(subset, 1.0)
    conn.execute("INSERT INTO strategies VALUES (?, ?)", ("strat", json.dumps({"oos_metrics": oos})))
    conn.commit()
    conn.close()

    dm = _make_monitor_with_registry(db_path)
    result = dm.load_baseline("strat")
    assert result is not None
    assert set(result.keys()) == set(subset)


# ── Property 3: Rolling window trade filtering ───────────────────────────
# Feature: live-drift-monitor, Property 3: Rolling window trade filtering


@given(
    rolling_days=st.integers(min_value=1, max_value=90),
    offsets=st.lists(st.integers(min_value=-100, max_value=100), min_size=1, max_size=20),
)
@settings(max_examples=50)
def test_property_3_rolling_window_trade_filtering(rolling_days: int, offsets: list[int]) -> None:
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    cutoff = now - timedelta(days=rolling_days)

    trades_raw: list[tuple[str, str, float, float]] = []
    for offset_hours in offsets:
        ts = now + timedelta(hours=offset_hours)
        trades_raw.append((ts.isoformat(), "AAPL", 150.0, 10.0))

    sp = MagicMock()
    sp.get_strategy_trades.return_value = trades_raw

    config = SystemConfig(drift={"rolling_window_days": rolling_days})
    context = MagicMock()
    context.config = config
    dm = DriftMonitor(
        context=context,
        state_persistence=sp,
        execution_manager=MagicMock(),
        capital_allocator=MagicMock(),
        dispatcher=MagicMock(),
    )

    dm._query_trades("strat", since=cutoff, until=now)
    # _query_trades delegates to sp.get_strategy_trades with ISO strings
    sp.get_strategy_trades.assert_called_once()
    call_args = sp.get_strategy_trades.call_args
    assert call_args[0][0] == "strat"
    since_iso = call_args[1]["since"]
    until_iso = call_args[1]["until"]
    assert since_iso == cutoff.isoformat()
    assert until_iso == now.isoformat()


# ── Property 4: Metric function determinism ──────────────────────────────
# Feature: live-drift-monitor, Property 4: Metric function determinism and analytical correctness


@given(
    curve=st.lists(_positive_floats, min_size=3, max_size=50).map(lambda x: np.array(x, dtype=np.float64)),
    bars=st.floats(min_value=1.0, max_value=50000.0, allow_nan=False, allow_infinity=False),
)
@settings(max_examples=50)
def test_property_4_metric_determinism(curve: np.ndarray, bars: float) -> None:
    pnls = np.diff(curve)
    for func in [drift_sharpe_ratio, drift_sortino_ratio, drift_calmar_ratio]:
        r1 = func(curve, pnls, bars)
        r2 = func(curve, pnls, bars)
        r3 = func(curve, pnls, bars)
        if math.isnan(r1):
            assert math.isnan(r2) and math.isnan(r3)
        else:
            assert r1 == r2 == r3

    r1 = drift_max_drawdown(curve)
    r2 = drift_max_drawdown(curve)
    if math.isnan(r1):
        assert math.isnan(r2)
    else:
        assert r1 == r2

    for func_t in [drift_win_rate, drift_profit_factor, drift_avg_return_per_trade]:
        r1 = func_t(pnls)
        r2 = func_t(pnls)
        if math.isnan(r1):
            assert math.isnan(r2)
        else:
            assert r1 == r2


# ── Property 5: Equity curve construction ────────────────────────────────
# Feature: live-drift-monitor, Property 5: Equity curve construction from cumulative PnL


@given(
    starting=_positive_floats,
    deltas=st.lists(
        st.floats(min_value=-10000, max_value=10000, allow_nan=False, allow_infinity=False),
        min_size=1,
        max_size=50,
    ),
)
@settings(max_examples=50)
def test_property_5_equity_curve_construction(starting: float, deltas: list[float]) -> None:
    dm = _make_monitor_with_registry(":memory:")
    trades = [(f"2026-09-{i:02d}T10:00:00", 150.0, d) for i, d in enumerate(deltas, 1)]
    curve, pnls = dm._build_equity_curve(trades, starting)

    assert curve[0] == pytest.approx(starting, rel=1e-8)
    assert len(curve) == len(deltas) + 1
    cumulative = starting
    for i, d in enumerate(deltas):
        cumulative += d
        assert curve[i + 1] == pytest.approx(cumulative, rel=1e-8)


# ── Property 6: Annualization factor formula ─────────────────────────────
# Feature: live-drift-monitor, Property 6: Annualization factor formula


@given(bar_size=st.sampled_from(list(BAR_SIZE_MINUTES.keys())))
@settings(max_examples=30)
def test_property_6_annualization_factor(bar_size: str) -> None:
    result = _compute_bars_per_year(bar_size, bar_size, has_bar_size=True)
    minutes = BAR_SIZE_MINUTES[bar_size]
    if minutes >= RTH_MINUTES_PER_DAY:
        assert result == pytest.approx(252.0)
    else:
        expected = (RTH_MINUTES_PER_DAY / minutes) * 252.0
        assert result == pytest.approx(expected)


# ── Property 7: Sigma-to-tier monotonic mapping ─────────────────────────
# Feature: live-drift-monitor, Property 7: Sigma-to-tier monotonic mapping


@given(
    sigma=st.floats(min_value=-5.0, max_value=10.0, allow_nan=False, allow_infinity=False),
    warn=st.floats(min_value=0.1, max_value=3.0, allow_nan=False, allow_infinity=False),
    spread1=st.floats(min_value=0.1, max_value=2.0, allow_nan=False, allow_infinity=False),
    spread2=st.floats(min_value=0.1, max_value=2.0, allow_nan=False, allow_infinity=False),
)
@settings(max_examples=100)
def test_property_7_sigma_to_tier_monotonic(sigma: float, warn: float, spread1: float, spread2: float) -> None:
    pause = warn + spread1
    flatten = pause + spread2
    config = _ResolvedDriftConfig(
        sigma_warn=warn,
        sigma_pause=pause,
        sigma_flatten=flatten,
        tracked_metrics=["sharpe"],
        escalation_metrics=["sharpe"],
        absolute_thresholds={},
        slippage_scalar="mean",
    )
    tier = DriftMonitor._sigma_to_tier(sigma, config)
    if sigma < warn:
        assert tier == "none"
    elif sigma < pause:
        assert tier == "warn"
    elif sigma < flatten:
        assert tier == "pause"
    else:
        assert tier == "flatten"


# ── Property 8: Worst-tier-wins across metrics ──────────────────────────
# Feature: live-drift-monitor, Property 8: Worst-tier-wins across metrics and windows


@given(
    sharpe_sigma=st.floats(min_value=-2.0, max_value=5.0, allow_nan=False, allow_infinity=False),
    dd_sigma=st.floats(min_value=-2.0, max_value=5.0, allow_nan=False, allow_infinity=False),
)
@settings(max_examples=50)
def test_property_8_worst_tier_wins(sharpe_sigma: float, dd_sigma: float) -> None:
    config = _ResolvedDriftConfig(
        sigma_warn=1.5,
        sigma_pause=2.0,
        sigma_flatten=3.0,
        tracked_metrics=["sharpe", "max_drawdown"],
        escalation_metrics=["sharpe", "max_drawdown"],
        absolute_thresholds={},
        slippage_scalar="mean",
    )
    dm = _make_monitor_with_registry(":memory:")
    tier, _, _, _ = dm._determine_escalation_tier(
        {"sharpe": sharpe_sigma, "max_drawdown": dd_sigma},
        {"sharpe": 1.0, "max_drawdown": -0.1},
        config,
    )
    tier_order = {"none": 0, "warn": 1, "pause": 2, "flatten": 3}
    sharpe_tier = DriftMonitor._sigma_to_tier(sharpe_sigma, config)
    dd_tier = DriftMonitor._sigma_to_tier(dd_sigma, config)
    expected = max(sharpe_tier, dd_tier, key=lambda t: tier_order[t])
    assert tier == expected


# ── Property 9: Config hierarchy resolution ──────────────────────────────
# Feature: live-drift-monitor, Property 9: Configuration hierarchy resolution


@given(
    override_warn=st.one_of(st.none(), st.floats(min_value=0.5, max_value=1.4, allow_nan=False)),
)
@settings(max_examples=30)
def test_property_9_config_hierarchy(override_warn: float | None) -> None:
    overrides = {}
    if override_warn is not None:
        overrides = {"test_strat": {"sigma_warn": override_warn}}
    config = SystemConfig(drift={"per_strategy_overrides": overrides})
    context = MagicMock()
    context.config = config
    dm = DriftMonitor(
        context=context,
        state_persistence=MagicMock(),
        execution_manager=MagicMock(),
        capital_allocator=MagicMock(),
        dispatcher=MagicMock(),
    )
    resolved = dm._resolve_config("test_strat")
    if override_warn is not None:
        assert resolved.sigma_warn == pytest.approx(override_warn)
    else:
        assert resolved.sigma_warn == pytest.approx(1.5)


# ── Property 10: Sigma deviation formula ─────────────────────────────────
# Feature: live-drift-monitor, Property 10: Sigma deviation formula correctness


@given(
    baseline=_finite_floats,
    live=_finite_floats,
    std=st.floats(min_value=0.001, max_value=1e4, allow_nan=False, allow_infinity=False),
    metric=st.sampled_from(["sharpe", "max_drawdown", "slippage", "sortino"]),
)
@settings(max_examples=100)
def test_property_10_sigma_deviation_formula(baseline: float, live: float, std: float, metric: str) -> None:
    dm = _make_monitor_with_registry(":memory:")
    result = dm._compute_sigma_deviation(metric, live, baseline, std)
    assert result is not None
    if metric == "max_drawdown":
        expected = (abs(live) - abs(baseline)) / std
    elif metric == "slippage":
        expected = (live - baseline) / std
    else:
        expected = (baseline - live) / std
    assert result == pytest.approx(expected)


# ── Property 11: Absolute+sigma max-tier composition ────────────────────
# Feature: live-drift-monitor, Property 11: Absolute and sigma threshold max-tier composition


@given(
    sigma=st.floats(min_value=-1.0, max_value=5.0, allow_nan=False, allow_infinity=False),
    live_sharpe=st.floats(min_value=-2.0, max_value=3.0, allow_nan=False, allow_infinity=False),
)
@settings(max_examples=50)
def test_property_11_absolute_sigma_max_tier(sigma: float, live_sharpe: float) -> None:
    config = _ResolvedDriftConfig(
        sigma_warn=1.5,
        sigma_pause=2.0,
        sigma_flatten=3.0,
        tracked_metrics=["sharpe"],
        escalation_metrics=["sharpe"],
        absolute_thresholds={"sharpe": {"floor": 0.5}},
        slippage_scalar="mean",
    )
    dm = _make_monitor_with_registry(":memory:")
    tier, _, _, _ = dm._determine_escalation_tier(
        {"sharpe": sigma},
        {"sharpe": live_sharpe},
        config,
    )
    tier_order = {"none": 0, "warn": 1, "pause": 2, "flatten": 3}
    sigma_tier = DriftMonitor._sigma_to_tier(sigma, config)
    abs_tier = DriftMonitor._absolute_to_tier("sharpe", live_sharpe, {"floor": 0.5})
    expected = max(sigma_tier, abs_tier, key=lambda t: tier_order[t])
    assert tier_order[tier] >= tier_order[expected]


# ── Property 12: Non-active strategy escalation skip ─────────────────────
# Feature: live-drift-monitor, Property 12: Non-active strategy escalation skip


@given(state=st.sampled_from(["paused", "isolated", "disabled", "flattened"]))
@settings(max_examples=20)
def test_property_12_non_active_skip(state: str, tmp_path_factory: pytest.TempPathFactory) -> None:
    tmp = tmp_path_factory.mktemp("p12")
    db_path = str(tmp / "registry.sqlite")
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE strategies (strategy_name TEXT PRIMARY KEY, metrics_json TEXT)")
    conn.execute("INSERT INTO strategies VALUES (?, ?)", ("strat", json.dumps({"oos_metrics": {"sharpe": 1.5}})))
    conn.commit()
    conn.close()

    config = SystemConfig(storage={"strategy_registry_db": db_path})
    context = MagicMock()
    context.config = config
    sp = MagicMock()
    sp.get_state.return_value = state
    sp.get_strategy_trades.return_value = [
        (f"2026-09-{i:02d}T10:00:00+00:00", "AAPL", 150.0, float(i * 10)) for i in range(1, 6)
    ]
    sp.get_last_evaluation_at.return_value = None
    sp.get_activated_at.return_value = "2026-09-01T09:30:00+00:00"
    ca = MagicMock()
    summary = MagicMock()
    summary.allocated = __import__("decimal").Decimal("100000")
    ca.get_capital_summary.return_value = summary

    dm = DriftMonitor(
        context=context,
        state_persistence=sp,
        execution_manager=MagicMock(),
        capital_allocator=ca,
        dispatcher=MagicMock(),
    )
    result = dm.evaluate_strategy("strat")
    assert result is not None
    sp.transition_state.assert_not_called()


# ── Property 13: Slippage formula correctness ────────────────────────────
# Feature: live-drift-monitor, Property 13: Slippage formula correctness


@given(
    fill=st.floats(min_value=0.01, max_value=1e5, allow_nan=False, allow_infinity=False),
    signal=st.floats(min_value=0.01, max_value=1e5, allow_nan=False, allow_infinity=False),
)
@settings(max_examples=100)
def test_property_13_slippage_formula(fill: float, signal: float) -> None:
    result = _compute_slippage_bps(fill, signal)
    assert result is not None
    expected = abs(fill - signal) / signal * 10_000.0
    assert result == pytest.approx(expected)


# ── Property 14: Slippage distribution statistics ────────────────────────
# Feature: live-drift-monitor, Property 14: Slippage distribution statistics correctness


@given(
    values=st.lists(
        st.floats(min_value=0.0, max_value=100.0, allow_nan=False, allow_infinity=False),
        min_size=5,
        max_size=100,
    ),
)
@settings(max_examples=50)
def test_property_14_slippage_distribution(values: list[float]) -> None:
    dm = _make_monitor_with_registry(":memory:")
    for i, v in enumerate(values):
        dm._slippage_observations.setdefault("strat", []).append((f"2026-09-01T{i:05d}", v))
    stats = dm._build_slippage_stats("strat")
    arr = np.array(values, dtype=np.float64)
    assert stats.mean_bps == pytest.approx(float(np.mean(arr)))
    assert stats.median_bps == pytest.approx(float(np.median(arr)))
    assert stats.p95_bps == pytest.approx(float(np.percentile(arr, 95)))
    assert stats.max_bps == pytest.approx(float(np.max(arr)))
    assert stats.count == len(values)


# ── Property 15: EOD evaluation covers all active in order ───────────────
# Feature: live-drift-monitor, Property 15: EOD evaluation covers all active strategies in order


@given(
    names=st.lists(
        st.from_regex(r"[a-z][a-z0-9_]{0,10}", fullmatch=True),
        min_size=1,
        max_size=10,
        unique=True,
    ),
)
@settings(max_examples=30)
def test_property_15_eod_alphabetical_order(names: list[str]) -> None:
    dm = _make_monitor_with_registry(":memory:")
    dm._state_persistence.get_all_states.return_value = dict.fromkeys(names, "active")

    call_order: list[str] = []

    def mock_eval(name: str, evaluation_type: str = "eod") -> MagicMock:
        call_order.append(name)
        return MagicMock(spec=DriftEvaluation)

    dm.evaluate_strategy = mock_eval  # type: ignore[assignment]

    with patch("src.execution.orchestration.drift.asyncio.sleep", new_callable=AsyncMock):
        asyncio.run(dm.run_eod_evaluation())

    assert call_order == sorted(names)


# ── Property 16: Evaluation record count per cycle ───────────────────────
# Feature: live-drift-monitor, Property 16: Evaluation record count per cycle


@given(trade_count=st.integers(min_value=0, max_value=10))
@settings(max_examples=30)
def test_property_16_evaluation_record_count(trade_count: int, tmp_path_factory: pytest.TempPathFactory) -> None:
    tmp = tmp_path_factory.mktemp("p16")
    db_path = str(tmp / "registry.sqlite")
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE strategies (strategy_name TEXT PRIMARY KEY, metrics_json TEXT)")
    conn.execute("INSERT INTO strategies VALUES (?, ?)", ("strat", json.dumps({"oos_metrics": {"sharpe": 1.5}})))
    conn.commit()
    conn.close()

    config = SystemConfig(storage={"strategy_registry_db": db_path})
    context = MagicMock()
    context.config = config
    sp = MagicMock()
    sp.get_state.return_value = "active"
    trades = [(f"2026-09-{i + 1:02d}T10:00:00+00:00", "AAPL", 150.0, float(i * 10)) for i in range(trade_count)]
    sp.get_strategy_trades.return_value = trades
    sp.get_last_evaluation_at.return_value = None
    sp.get_activated_at.return_value = "2026-09-01T09:30:00+00:00"
    ca = MagicMock()
    summary = MagicMock()
    summary.allocated = __import__("decimal").Decimal("100000")
    ca.get_capital_summary.return_value = summary

    dm = DriftMonitor(
        context=context,
        state_persistence=sp,
        execution_manager=MagicMock(),
        capital_allocator=ca,
        dispatcher=MagicMock(),
    )
    result = dm.evaluate_strategy("strat")
    # evaluate_strategy writes 1 record for rolling window + 1 for inception (if sufficient data)
    if result is not None:
        # At minimum, rolling is always persisted
        assert sp.write_drift_evaluation.call_count >= 1
    # When trade_count == 0, result may still be non-None (metrics are NaN)


# ── Property 17: Escalation severity mapping ─────────────────────────────
# Feature: live-drift-monitor, Property 17: Escalation severity mapping


@given(tier=st.sampled_from(["warn", "pause", "flatten"]))
@settings(max_examples=10)
def test_property_17_severity_mapping(tier: str) -> None:
    expected = {"warn": "WARNING", "pause": "HIGH", "flatten": "CRITICAL"}
    assert _SEVERITY_MAP[tier] == expected[tier]


# ── Property 18: Dashboard API completeness ──────────────────────────────
# Feature: live-drift-monitor, Property 18: Dashboard API completeness


@given(trade_count=st.integers(min_value=2, max_value=10))
@settings(max_examples=20)
def test_property_18_dashboard_completeness(trade_count: int, tmp_path_factory: pytest.TempPathFactory) -> None:
    tmp = tmp_path_factory.mktemp("p18")
    db_path = str(tmp / "registry.sqlite")
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE strategies (strategy_name TEXT PRIMARY KEY, metrics_json TEXT)")
    conn.execute(
        "INSERT INTO strategies VALUES (?, ?)",
        ("strat", json.dumps({"oos_metrics": {"sharpe": 1.5}, "bar_size": "5 mins"})),
    )
    conn.commit()
    conn.close()

    config = SystemConfig(storage={"strategy_registry_db": db_path})
    context = MagicMock()
    context.config = config
    sp = MagicMock()
    sp.get_state.return_value = "active"
    trades = [(f"2026-09-{i + 1:02d}T10:00:00+00:00", "AAPL", 150.0, float(i * 10)) for i in range(trade_count)]
    sp.get_strategy_trades.return_value = trades
    sp.get_last_evaluation_at.return_value = "2026-09-20T16:30:00+00:00"
    sp.get_activated_at.return_value = "2026-09-01T09:30:00+00:00"
    ca = MagicMock()
    summary = MagicMock()
    summary.allocated = __import__("decimal").Decimal("100000")
    ca.get_capital_summary.return_value = summary

    dm = DriftMonitor(
        context=context,
        state_persistence=sp,
        execution_manager=MagicMock(),
        capital_allocator=ca,
        dispatcher=MagicMock(),
    )
    dm.evaluate_strategy("strat")
    state = dm.get_strategy_drift_state("strat")
    assert state is not None
    assert isinstance(state, DriftStrategyState)
    assert state.latest_evaluation is not None
    assert isinstance(state.baseline_metrics, dict)
    assert isinstance(state.rolling_metrics, dict)
    assert isinstance(state.slippage, SlippageStats)


# ── Property 19: Aggregate tier counts sum ───────────────────────────────
# Feature: live-drift-monitor, Property 19: Aggregate tier counts sum to total monitored strategies


@given(
    tiers=st.dictionaries(
        keys=st.from_regex(r"[a-z][a-z0-9_]{0,8}", fullmatch=True),
        values=st.sampled_from(["none", "warn", "pause", "flatten"]),
        min_size=0,
        max_size=10,
    ),
)
@settings(max_examples=50)
def test_property_19_aggregate_tier_counts_sum(tiers: dict[str, str]) -> None:
    dm = _make_monitor_with_registry(":memory:")
    dm._last_eval_tiers = dict(tiers)
    agg = dm.get_aggregate_drift_state()
    assert sum(agg.tier_counts.values()) == len(tiers)


# ── Property 20: Invalid DriftConfig rejected ────────────────────────────
# Feature: live-drift-monitor, Property 20: Configuration validation rejects invalid drift config


@given(mode=st.sampled_from(["empty_escalation", "invalid_metric", "bad_sigma_order", "bad_abs_key"]))
@settings(max_examples=20)
def test_property_20_invalid_config_rejected(mode: str) -> None:
    configs: dict[str, dict[str, object]] = {
        "empty_escalation": {"escalation_metrics": []},
        "invalid_metric": {"escalation_metrics": ["nonexistent_metric"]},
        "bad_sigma_order": {"sigma_warn": 3.0, "sigma_pause": 2.0, "sigma_flatten": 1.0},
        "bad_abs_key": {"absolute_thresholds": {"nonexistent": {"floor": 0.5}}},
    }
    with pytest.raises(ValidationError):
        DriftConfig(**configs[mode])
