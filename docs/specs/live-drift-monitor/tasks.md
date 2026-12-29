# Implementation Plan: Live Drift Monitor (Feature 5.3)

## Overview

Layered implementation of the `DriftMonitor` — the live drift analysis engine that compares real-time strategy execution performance against backtest baselines from the Strategy Registry DB — and its supporting infrastructure across four existing files. Layer 1 builds all leaf data structures and module skeleton: `DriftError` exception in `src/core/errors.py`, `PerStrategyDriftOverride` and extended `DriftConfig` (6 new fields + model_validator) in `src/core/config.py`, module-level constants (`_VALID_METRIC_NAMES`, `_HIGHER_IS_WORSE`, `_SEVERITY_MAP`, `_SUB_PERIOD_DAYS`, `_MIN_SUB_PERIODS`) and 5 frozen dataclasses (`SlippageStats`, `MetricDeviation`, `DriftEvaluation`, `DriftStrategyState`, `DriftAggregate`) in the new `src/execution/drift.py`. Layer 2 builds the 7 pure metric functions (`drift_sharpe_ratio`, `drift_sortino_ratio`, `drift_calmar_ratio`, `drift_max_drawdown`, `drift_win_rate`, `drift_profit_factor`, `drift_avg_return_per_trade`) plus 3 helpers (`_sample_std`, `_compute_bars_per_year`, `_compute_slippage_bps`) — all stateless numpy operations with no I/O. Layer 3 extends `StatePersistence`: adds `"drift_escalation"` to `_VALID_EVENT_TYPES`, adds optional `severity: str | None = None` parameter to `write_risk_event()`, creates the `drift_evaluations` DDL in `_init_audit_db()`, and implements `write_drift_evaluation()`, `get_drift_evaluations()`, and `get_last_evaluation_at()` methods. Layer 4 builds DriftMonitor core: constructor with full DI, `load_baseline()` with caching and observation-only fallback, `_resolve_config()` for per-strategy override merging, `_query_trades()`, `_build_equity_curve()`, `_compute_metrics()`, `_compute_sigma_deviation()`, `_compute_rolling_metric_variability()`, `_determine_escalation_tier()` with worst-tier-wins logic, and `record_slippage()`. Layer 5 builds evaluation orchestration: `evaluate_strategy()` for full single-strategy cycle (both windows), `_execute_flatten()` with 5s budget, `run_eod_evaluation()` with 30s grace period, `run_intraday_evaluation()` with skip-if-no-new-trades, and `run_startup_catchup()` for gap detection. Layer 6 builds the dashboard data API (`get_strategy_drift_state()`, `get_aggregate_drift_state()`, `get_drift_history()`) and updates `src/execution/__init__.py` exports. Layer 7 implements all 20 correctness property-based tests from the design document using Hypothesis. Layer 8 runs the full verification gate: complete test suite, ruff check, lint-imports, and 100% coverage target for `src/execution/drift.py`.

## Tasks

- [x] 1. Layer 1 — Leaf data structures and module skeleton
  - [x] 1.1 Add `DriftError` exception to `src/core/errors.py`
    - Add `DriftError` class inheriting from `Exception` with a `message: str` attribute and `__init__(self, message: str) -> None`.
    - Docstring: "Raised for drift monitor operational errors. Not used for σ threshold breaches (those are escalation actions, not errors). Used for: registry DB read failures, metric computation errors, configuration resolution failures."
    - Add `"DriftError"` to the module-level `__all__` list in alphabetical position (between `"DataNotAvailableError"` and `"ErrorPolicy"`).
    - _Requirements: 11.1, NFR-3_
    - **Files Modified**: `src/core/errors.py`
    - **Dependencies**: None (leaf modification, existing file)
    - **Testing Criteria**: `ruff check src/core/errors.py`
    - **Estimated Complexity**: Low

  - [x] 1.2 Add `PerStrategyDriftOverride` and extend `DriftConfig` in `src/core/config.py`
    - Add `PerStrategyDriftOverride` frozen strict Pydantic `BaseModel` with 6 optional fields: `sigma_warn: float | None = None`, `sigma_pause: float | None = None`, `sigma_flatten: float | None = None`, `escalation_metrics: list[str] | None = None`, `tracked_metrics: list[str] | None = None`, `absolute_thresholds: dict[str, dict[str, float]] | None = None`.
    - Verify `Literal` is already imported from `typing` in `config.py` (it is — no new import needed).
    - Extend existing `DriftConfig` with 6 new fields (after the existing 5): `intraday_evaluation_interval_minutes: int = Field(default=0, ge=0, le=480)`, `escalation_metrics: list[str] = Field(default=["sharpe", "max_drawdown"])`, `tracked_metrics: list[str]` (default all 9 metric names), `absolute_thresholds: dict[str, dict[str, float]] = Field(default_factory=dict)`, `per_strategy_overrides: dict[str, PerStrategyDriftOverride] = Field(default_factory=dict)`, `slippage_scalar: Literal["mean", "median"] = "mean"`.
    - Add `@model_validator(mode="after")` on `DriftConfig` implementing 8 validation rules: (a) each `tracked_metrics` entry must be in the valid set of 9 names, (b) `escalation_metrics` must be non-empty, (c) each `escalation_metrics` entry must be in `tracked_metrics`, (d) `sigma_warn < sigma_pause < sigma_flatten`, (e) each `absolute_thresholds` key must be in `tracked_metrics`, (f) per-strategy sigma ordering with resolved defaults, (g) per-strategy `escalation_metrics` subset of per-strategy or global `tracked_metrics`.
    - _Requirements: 10.1, 10.2, 10.3, 10.4, 10.5, 3.3_
    - **Files Modified**: `src/core/config.py`
    - **Dependencies**: None (leaf modification, existing file)
    - **Testing Criteria**: `ruff check src/core/config.py`
    - **Estimated Complexity**: Medium

  - [x] 1.3 Create `src/execution/drift.py` module skeleton with constants and frozen dataclasses
    - Create `src/execution/drift.py` with module docstring describing the live drift analysis engine (DR-01 through DR-08).
    - Add imports: `dataclasses`, `logging`, `numpy`, `typing` (for `TYPE_CHECKING`). Under `TYPE_CHECKING`: `src.core.config.SystemConfig`, `src.execution.state.StatePersistence`, `src.execution.execution.ExecutionManager`, `src.execution.capital.CapitalAllocator`.
    - Add module-level `logger = logging.getLogger(__name__)` and domain constant: `_STRATEGY_DOMAIN = {"domain": "[STRATEGY.EXEC]"}`.
    - Add module-level constant sets: `_VALID_METRIC_NAMES: frozenset[str]` (9 names: `sharpe`, `sortino`, `calmar`, `max_drawdown`, `win_rate`, `profit_factor`, `avg_return_per_trade`, `num_trades`, `slippage`), `_HIGHER_IS_WORSE: frozenset[str]` (`{"max_drawdown", "slippage"}`), `_SEVERITY_MAP: dict[str, str]` (`{"warn": "WARNING", "pause": "HIGH", "flatten": "CRITICAL"}`), `_SUB_PERIOD_DAYS: int = 5`, `_MIN_SUB_PERIODS: int = 4`.
    - Implement 5 frozen dataclasses per design: `SlippageStats` (mean_bps, median_bps, p95_bps, max_bps: float; count: int), `MetricDeviation` (metric_name: str, live_value: float, baseline_value: float, sigma_deviation: float | None, absolute_breach: str | None), `DriftEvaluation` (strategy_name: str, evaluation_timestamp: str, evaluation_type: str, window_type: str, metrics: dict[str, float], baseline: dict[str, float], deviations: list[MetricDeviation], escalation_tier: str, worst_metric: str, worst_sigma: float, slippage: SlippageStats, regime_context: str | None), `DriftStrategyState` (strategy_name: str, latest_evaluation: DriftEvaluation | None, current_tier: str, baseline_metrics: dict[str, float], rolling_metrics: dict[str, float], inception_metrics: dict[str, float], slippage: SlippageStats, last_evaluation_at: str | None), `DriftAggregate` (tier_counts: dict[str, int], warn_strategies: list[str], pause_strategies: list[str], flatten_strategies: list[str]).
    - Add `__all__: list[str]` listing all public names alphabetically: dataclasses + DriftMonitor (class stub placeholder).
    - _Requirements: 7.2, 9.1, 9.3, 9.5_
    - **Files Modified**: `src/execution/drift.py`
    - **Dependencies**: None (new file, leaf structures only)
    - **Testing Criteria**: `ruff check src/execution/drift.py`
    - **Estimated Complexity**: Medium

  - [x]* 1.4 Write unit tests for `DriftConfig` validation rules
    - Test valid config with all defaults → construction succeeds.
    - Test valid config with custom `escalation_metrics: ["sharpe"]` → succeeds.
    - Test valid config with `intraday_evaluation_interval_minutes: 60` → succeeds.
    - Test `escalation_metrics` empty → raises `ValidationError`.
    - Test `escalation_metrics` entry not in `tracked_metrics` → raises `ValidationError`.
    - Test `sigma_warn >= sigma_pause` → raises `ValidationError`.
    - Test `sigma_pause >= sigma_flatten` → raises `ValidationError`.
    - Test `absolute_thresholds` key not in `tracked_metrics` → raises `ValidationError`.
    - Test invalid `tracked_metrics` entry (not in valid 8) → raises `ValidationError`.
    - Test valid config with `slippage` in `escalation_metrics` → succeeds.
    - Test `intraday_evaluation_interval_minutes: 481` → Pydantic Field rejects.
    - Test `intraday_evaluation_interval_minutes: -1` → Pydantic Field rejects.
    - Test `slippage_scalar: "p99"` → Pydantic Literal rejects.
    - Test per-strategy override with valid sigma ordering → succeeds.
    - Test per-strategy override with invalid sigma ordering (using resolved global defaults) → raises `ValidationError`.
    - Test per-strategy override with `escalation_metrics` not subset of its `tracked_metrics` → raises `ValidationError`.
    - Test `PerStrategyDriftOverride` with all `None` fields → succeeds (empty override).
    - _Requirements: 10.2, 10.3, 10.4, 10.5_
    - **Files Modified**: `tests/unit/core/test_config.py`
    - **Dependencies**: Task 1.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/core/test_config.py -v -k "drift"`
    - **Estimated Complexity**: Medium

  - [x]* 1.5 Write unit tests for `DriftError` and frozen dataclasses
    - Test `DriftError` construction with message string, verify `exc.message` attribute.
    - Test `DriftError` is an `Exception` subclass.
    - Test `SlippageStats` is frozen: assigning to `mean_bps` raises `FrozenInstanceError`.
    - Test `MetricDeviation` construction with valid fields, including `sigma_deviation=None`.
    - Test `DriftEvaluation` construction with all fields, verify `regime_context` defaults to passed value.
    - Test `DriftStrategyState` construction with `latest_evaluation=None`.
    - Test `DriftAggregate` construction with tier_counts dict summing correctly.
    - Test all 5 dataclasses are frozen (assignment raises error).
    - _Requirements: 7.2, 9.1, 9.3, 9.5, 11.1_
    - **Files Modified**: `tests/unit/core/test_errors.py`, `tests/unit/execution/test_drift.py`
    - **Dependencies**: Tasks 1.1, 1.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/core/test_errors.py -v -k "drift_error" && pytest tests/unit/execution/test_drift.py -v -k "dataclass"`
    - **Estimated Complexity**: Low

- [x] 2. Verify Layer 1
  - Ensure all checks pass: `ruff check src/core/errors.py src/core/config.py src/execution/drift.py` (zero violations), `pytest tests/unit/core/test_config.py tests/unit/core/test_errors.py tests/unit/execution/test_drift.py -x --tb=short` (zero failures).

- [x] 3. Layer 2 — Pure metric functions (numpy-only, no I/O)
  - [x] 3.1 Implement `_sample_std` helper and 4 equity-curve-based metric functions in `src/execution/drift.py`
    - Implement `_sample_std(values: NDArray[np.float64]) -> float`: sample standard deviation with `ddof=1`, returns `NaN` for `< 2` observations.
    - Implement `drift_sharpe_ratio(equity_curve, trade_pnls, bars_per_year) -> float`: compute `pct_change` returns from equity curve, annualized `mean(returns) / std(returns) * sqrt(bars_per_year)`. Returns `NaN` if `< 2` points or `std == 0`.
    - Implement `drift_sortino_ratio(equity_curve, trade_pnls, bars_per_year) -> float`: same as Sharpe but denominator is downside deviation (std of negative returns only). Returns `NaN` if `< 2` points or no downside returns.
    - Implement `drift_calmar_ratio(equity_curve, trade_pnls, bars_per_year) -> float`: `annualized_return / abs(max_drawdown)`. Returns `NaN` if max_drawdown is 0 or `< 2` points.
    - Implement `drift_max_drawdown(equity_curve) -> float`: peak-to-trough percentage decline (non-positive value). Returns `NaN` if empty.
    - All functions accept `NDArray[np.float64]` and return `float`. Stateless, deterministic, no I/O.
    - `trade_pnls` parameter is accepted but unused by these 4 functions (present for signature uniformity with the dispatch dict).
    - _Requirements: 2.2, 11.2, AC-20, AC-21_
    - **Files Modified**: `src/execution/drift.py`
    - **Dependencies**: Task 1.3 must be complete
    - **Testing Criteria**: `ruff check src/execution/drift.py`
    - **Estimated Complexity**: Medium

  - [x] 3.2 Implement 3 trade-PnL-based metric functions in `src/execution/drift.py`
    - Implement `drift_win_rate(trade_pnls) -> float`: fraction of positive trades. Returns `NaN` if empty.
    - Implement `drift_profit_factor(trade_pnls) -> float`: `sum(profits) / abs(sum(losses))`. Returns `NaN` if no losers or empty.
    - Implement `drift_avg_return_per_trade(trade_pnls) -> float`: `mean(trade_pnls)`. Returns `NaN` if empty.
    - All functions accept `NDArray[np.float64]` and return `float`. Stateless, deterministic.
    - _Requirements: 2.2, 11.2, AC-20, AC-21_
    - **Files Modified**: `src/execution/drift.py`
    - **Dependencies**: Task 1.3 must be complete
    - **Testing Criteria**: `ruff check src/execution/drift.py`
    - **Estimated Complexity**: Low

  - [x] 3.3 Implement `_compute_bars_per_year` and `_compute_slippage_bps` helpers in `src/execution/drift.py`
    - Implement `_compute_bars_per_year(bar_size: str | None, strategy_timeframe: str, has_bar_size: bool) -> float`: uses `BAR_SIZE_MINUTES` from `src.core.const` for lookup. Formula: `(390.0 / bar_duration_minutes) × 252`. For `"1 day"`: returns `252.0`. If `has_bar_size` is `False`, falls back to `strategy_timeframe`.
    - Implement `_compute_slippage_bps(fill_price: float, signal_price: float) -> float | None`: computes `abs(fill_price - signal_price) / signal_price * 10000`. Returns `None` if `signal_price <= 0`. Note: this function also serves as the per-fill computation for the slippage metric, not just for the SlippageStats distribution.
    - _Requirements: 2.7, 2.8, 4.1, 4.7_
    - **Files Modified**: `src/execution/drift.py`
    - **Dependencies**: Task 1.3 must be complete
    - **Testing Criteria**: `ruff check src/execution/drift.py`
    - **Estimated Complexity**: Low

  - [x]* 3.4 Write unit tests for all 7 metric functions and 3 helpers
    - Test `_sample_std` with known values, verify `ddof=1`. Test with 0 and 1 elements → `NaN`.
    - Test `drift_sharpe_ratio` with a synthetic equity curve producing known Sharpe. Test `< 2` points → `NaN`. Test zero std → `NaN`. Test determinism: call 3 times, assert identical output.
    - Test `drift_sortino_ratio` with all-positive returns (no downside) → `NaN`. Test with mixed returns → known analytical value.
    - Test `drift_calmar_ratio` with known max drawdown curve. Test zero drawdown → `NaN`.
    - Test `drift_max_drawdown` with monotonically increasing curve → `0.0`. Test with known peak-trough → correct percentage.
    - Test `drift_win_rate` with 3 wins, 2 losses → `0.6`. Test empty → `NaN`.
    - Test `drift_profit_factor` with known profits/losses. Test all winners (no losers) → `NaN`. Test empty → `NaN`.
    - Test `drift_avg_return_per_trade` with known values. Test empty → `NaN`.
    - Test `_compute_bars_per_year` with `"5 mins"` → `(390/5) * 252 = 19656.0`. Test `"1 day"` → `252.0`. Test fallback to `strategy_timeframe` when `has_bar_size=False`.
    - Test `_compute_slippage_bps` with known fill/signal prices. Test `signal_price=0` → `None`. Test `signal_price=-1` → `None`.
    - _Requirements: 2.2, 2.7, 4.1, 11.2, AC-20, AC-21_
    - **Files Modified**: `tests/unit/execution/test_drift.py`
    - **Dependencies**: Tasks 3.1, 3.2, 3.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_drift.py -v -k "metric or helper or slippage_bps or bars_per_year"`
    - **Estimated Complexity**: Medium

- [x] 4. Verify Layer 2
  - Ensure all checks pass: `ruff check src/execution/drift.py` (zero violations), `pytest tests/unit/execution/test_drift.py -x --tb=short` (zero failures).

- [x] 5. Layer 3 — StatePersistence extensions (drift_evaluations + write_risk_event severity)
  - [x] 5.1 Extend `_VALID_EVENT_TYPES` and add `severity` parameter to `write_risk_event()` in `src/execution/state.py`
    - Extend `_VALID_EVENT_TYPES` class attribute from `frozenset({"risk_gate_rejection", "ibkr_rejection"})` to `frozenset({"risk_gate_rejection", "ibkr_rejection", "drift_escalation"})`.
    - Add `severity: str | None = None` keyword parameter to `write_risk_event()` after `gate_number`.
    - Modify severity derivation logic: when `severity` is explicitly provided (not `None`), use it directly instead of deriving from IBKR error codes. When `severity` is `None` (existing behavior), retain the current auto-derivation: `"CRITICAL"` for error codes 201/203, `"WARNING"` otherwise.
    - Update the docstring to document the new `severity` parameter and the `"drift_escalation"` event type.
    - Update the `write_risk_event()` docstring to list all 3 valid event types (`risk_gate_rejection`, `ibkr_rejection`, `drift_escalation`) and document the new `severity` parameter: when provided, overrides auto-derived severity; when `None`, retains existing IBKR error code derivation.
    - _Requirements: 7.3, AC-04_
    - **Files Modified**: `src/execution/state.py`
    - **Dependencies**: None (modifies existing file)
    - **Testing Criteria**: `ruff check src/execution/state.py`
    - **Estimated Complexity**: Low

  - [x] 5.2 Add `drift_evaluations` DDL and write/read methods to `StatePersistence` in `src/execution/state.py`
    - Add `_DDL_DRIFT_EVALUATIONS` module-level constant with the `CREATE TABLE IF NOT EXISTS drift_evaluations (...)` statement per design (16 columns + index).
    - In `_init_audit_db()`, add `audit_conn.execute(_DDL_DRIFT_EVALUATIONS)` alongside the existing `_DDL_STRATEGY_TRANSITIONS` execution.
    - Also add `CREATE INDEX IF NOT EXISTS idx_drift_eval_strategy_ts ON drift_evaluations (strategy_name, evaluation_timestamp)` in the same method.
    - Implement `write_drift_evaluation(self, *, strategy_name, evaluation_timestamp, evaluation_type, window_type, metrics_json, baseline_json, sigma_json, escalation_tier, worst_metric, worst_sigma, slippage_mean, slippage_median, slippage_p95, slippage_max, slippage_count, regime_context) -> None`: INSERT into `drift_evaluations` in audit.sqlite. Best-effort — logs WARNING on `sqlite3.Error`, does NOT raise.
    - Implement `get_drift_evaluations(self, strategy_name: str, limit: int = 100, offset: int = 0) -> list[dict[str, object]]`: SELECT from `drift_evaluations` ordered by `evaluation_timestamp DESC` with LIMIT/OFFSET. Returns list of dicts. Returns empty list on error.
    - Implement `get_last_evaluation_at(self, strategy_name: str) -> str | None`: `SELECT MAX(evaluation_timestamp) FROM drift_evaluations WHERE strategy_name = ?`. Returns `None` if no rows or on error.
    - Implement `get_strategy_trades(self, strategy_name: str, since: str | None = None, until: str | None = None) -> list[tuple[str, str, float, float]]`: SELECT from `strategy_trades` filtered by `strategy_name` and optional `trade_time` range `[since, until]`. Returns `list[(trade_time_iso, symbol, fill_price, realized_pnl_delta)]` ordered by `trade_time ASC`. Returns empty list on error.
    - All 4 new methods open/close a dedicated audit.sqlite connection per call (same pattern as `_write_audit_transition()`), since audit writes are infrequent.
    - _Requirements: 7.1, 7.2, 7.4, 7.5, 7.6, AC-09, AC-23_
    - **Files Modified**: `src/execution/state.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/state.py`
    - **Estimated Complexity**: Medium

  - [x]* 5.3 Write unit tests for StatePersistence drift extensions
    - Test `write_risk_event()` with `event_type="drift_escalation"` → accepted (no ValueError).
    - Test `write_risk_event()` with explicit `severity="HIGH"` → stored as `"HIGH"` (overrides auto-derivation).
    - Test `write_risk_event()` with `severity=None` and `error_code=201` → auto-derives `"CRITICAL"`.
    - Test `write_risk_event()` with `severity=None` and no error_code → auto-derives `"WARNING"`.
    - Test `drift_evaluations` table is created in audit.sqlite after `__aenter__`.
    - Test `write_drift_evaluation()` round-trip: write a record, read it back via `get_drift_evaluations()`, verify all 15 columns match.
    - Test `write_drift_evaluation()` with NULL `slippage_mean` (< 5 fills) → stores NULL.
    - Test `get_drift_evaluations()` ordering: write 3 records with different timestamps, verify DESC order.
    - Test `get_drift_evaluations()` pagination: `limit=2, offset=0` → 2 rows; `offset=2` → 1 row.
    - Test `get_last_evaluation_at()` returns the max timestamp.
    - Test `get_last_evaluation_at()` returns `None` for unknown strategy.
    - Test `write_drift_evaluation()` failure (simulate locked DB) → logs WARNING, does not raise.
    - Test backward compatibility: existing `write_risk_event()` calls without `severity` parameter still work (keyword-only with default `None`).
    - Test `get_strategy_trades()` returns trades filtered by strategy name and time range.
    - Test `get_strategy_trades()` returns empty list for unknown strategy.
    - _Requirements: 7.1, 7.3, 7.4, 7.5, AC-04, AC-09, AC-23_
    - **Files Modified**: `tests/unit/execution/test_state.py`
    - **Dependencies**: Tasks 5.1, 5.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_state.py -v -k "drift or severity"`
    - **Estimated Complexity**: Medium

- [x] 6. Verify Layer 3
  - Ensure all checks pass: `ruff check src/execution/state.py` (zero violations), `pytest tests/unit/execution/test_state.py -x --tb=short` (zero failures), `pytest tests/unit/execution/ -x --tb=short` (zero regressions across all execution tests).

- [x] 7. Layer 4 — DriftMonitor core (baseline retrieval, metrics computation, escalation logic)
  - [x] 7.1 Implement `DriftMonitor.__init__()` and `load_baseline()` in `src/execution/drift.py`
    - Implement `DriftMonitor.__init__(self, context, state_persistence, execution_manager, capital_allocator, dispatcher, notifier=None) -> None`: store all 6 injected dependencies as instance attributes. Initialize `self._baselines: dict[str, dict[str, float] | None] = {}` for caching, `self._slippage_observations: dict[str, list[tuple[str, float]]] = {}` for per-strategy slippage tracking, and `self._last_eval_tiers: dict[str, str] = {}` for dashboard state tracking. No I/O in constructor.
    - Implement `load_baseline(self, strategy_name: str) -> dict[str, float] | None`: open read-only connection to `strategy_registry.sqlite` (path from `self._context.config.storage.strategy_registry_db`), query `SELECT metrics_json FROM strategies WHERE strategy_name = ?`, parse JSON, extract `oos_metrics` dict, cache in `self._baselines`. Return `None` and log `[STRATEGY.EXEC] WARNING` if: no row, NULL `metrics_json`, malformed JSON, missing `oos_metrics` key. For partial metrics (some keys present, some absent), return the dict of available keys and log `[STRATEGY.EXEC] DEBUG` for each missing key. On reactivation (called again), refresh cache from DB.
    - _Requirements: 1.1, 1.2, 1.3, 1.4, 1.5, 1.6, AC-01, AC-18, EC-2_
    - **Files Modified**: `src/execution/drift.py`
    - **Dependencies**: Tasks 1.3, 5.2 must be complete
    - **Testing Criteria**: `ruff check src/execution/drift.py`
    - **Estimated Complexity**: Medium

  - [x] 7.2 Implement `_resolve_config()` and `_query_trades()` in `src/execution/drift.py`
    - Implement `_resolve_config(self, strategy_name: str) -> _ResolvedDriftConfig`: define `_ResolvedDriftConfig` as a private frozen dataclass with fields: `sigma_warn`, `sigma_pause`, `sigma_flatten` (float), `tracked_metrics`, `escalation_metrics` (list[str]), `absolute_thresholds` (dict), `slippage_scalar` (str). Resolution hierarchy: per-strategy override → global config → hardcoded defaults. Each field resolved independently.
    - Implement `_query_trades(self, strategy_name: str, since: datetime | None, until: datetime) -> list[tuple[str, float, float]]`: delegates to `self._state_persistence.get_strategy_trades()`, converting datetime params to ISO strings. Returns `list[(trade_time_iso, fill_price, realized_pnl_delta)]` ordered by `trade_time ASC`.
    - _Requirements: 2.1, 3.3, 3.4_
    - **Files Modified**: `src/execution/drift.py`
    - **Dependencies**: Task 7.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/drift.py`
    - **Estimated Complexity**: Medium

  - [x] 7.3 Implement `_build_equity_curve()`, `_compute_metrics()`, and `record_slippage()` in `src/execution/drift.py`
    - Implement `_build_equity_curve(self, trades, starting_equity) -> tuple[NDArray[np.float64], NDArray[np.float64]]`: build `equity_curve[0] = starting_equity`, `equity_curve[i] = starting_equity + sum(realized_pnl_delta[0:i])`. Also return `trade_pnls` array of `realized_pnl_delta` values. Use `to_execution_decimal()` for PnL summation boundary, then convert final curve to `np.float64`.
    - Implement `_compute_metrics(self, equity_curve, trade_pnls, bars_per_year, tracked_metrics) -> dict[str, float]`: dispatch to the 7 metric functions by name from a dict mapping. `num_trades` and `slippage` are handled as special cases: `num_trades = len(trade_pnls)`, `slippage = mean or median from SlippageStats (based on drift.slippage_scalar config)`. These are not dispatched through the 7 metric functions. Return `metric_name → float` dict.
    - Implement `record_slippage(self, strategy_name, fill_price, signal_price, trade_time) -> None`: compute slippage via `_compute_slippage_bps()`, skip if `None` (log WARNING), otherwise append `(trade_time, slippage_bps)` to `self._slippage_observations[strategy_name]`.
    - _Requirements: 2.5, 2.6, 4.1, 4.2, 4.7, AC-06, AC-17_
    - **Files Modified**: `src/execution/drift.py`
    - **Dependencies**: Tasks 3.1, 3.2, 3.3, 7.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/drift.py`
    - **Estimated Complexity**: Medium

  - [x] 7.4 Implement `_compute_sigma_deviation()`, `_compute_rolling_metric_variability()`, and `_determine_escalation_tier()` in `src/execution/drift.py`
    - Implement `_compute_sigma_deviation(self, metric_name, live_value, baseline_value, rolling_metric_std) -> float | None`: for lower-is-worse metrics: `(baseline - live) / std`. For `max_drawdown` (higher-abs-is-worse): `(abs(live) - abs(baseline)) / std`. For `slippage` (higher is worse): `(live_slippage - baseline_slippage) / rolling_slippage_std`. The slippage baseline is sourced from `config.yaml → backtest.default_slippage_bps` (default 2 bps), NOT from the Strategy Registry DB. Returns `None` if `std` is 0, NaN, or undefined.
    - Implement `_compute_rolling_metric_variability(self, trades, starting_equity, bars_per_year, metric_name) -> float`: split trades into non-overlapping 5-trading-day sub-periods, compute metric for each sub-period, return `_sample_std()` of sub-period metric values. Returns `NaN` if fewer than `_MIN_SUB_PERIODS` (4) sub-periods.
    - Implement `_determine_escalation_tier(self, sigma_deviations, live_metrics, config) -> tuple[str, str, float]`: iterate all escalation metrics across both σ and absolute thresholds. Highest tier wins. Returns `(tier, worst_metric_name, worst_deviation)`. For absolute thresholds: compare `live_value` against `floor`/`ceiling` per tier mapping.
    - _Requirements: 3.1, 3.2, 3.4, 3.5, AC-03, AC-05_
    - **Files Modified**: `src/execution/drift.py`
    - **Dependencies**: Tasks 3.1, 7.3 must be complete
    - **Testing Criteria**: `ruff check src/execution/drift.py`
    - **Estimated Complexity**: High

  - [x]* 7.5 Write unit tests for DriftMonitor core (baseline, equity curve, metrics, escalation)
    - Test `load_baseline()` with valid registry entry → returns dict matching `oos_metrics`.
    - Test `load_baseline()` with missing registry entry → returns `None`, logs WARNING.
    - Test `load_baseline()` with NULL `metrics_json` → returns `None`, logs WARNING.
    - Test `load_baseline()` with malformed JSON → returns `None`, logs WARNING.
    - Test `load_baseline()` with partial metrics (missing `calmar` key) → returns dict without `calmar`, logs DEBUG.
    - Test `load_baseline()` caching: second call for same strategy does NOT re-query DB.
    - Test `load_baseline()` cache refresh: after reactivation, re-queries DB.
    - Test `_resolve_config()` with global config only → uses global values.
    - Test `_resolve_config()` with per-strategy override → overridden fields take precedence.
    - Test `_resolve_config()` with partial override → unspecified fields fall back to global.
    - Test `_build_equity_curve()` with 3 trades → equity_curve has 4 points (starting + 3 cumulative). Verify `equity_curve[0] == starting_equity` and cumulative sums.
    - Test `_build_equity_curve()` with empty trades → equity_curve has 1 point.
    - Test `_compute_sigma_deviation()` for lower-is-worse: `(baseline - live) / std`.
    - Test `_compute_sigma_deviation()` for max_drawdown: `(abs(live) - abs(baseline)) / std`.
    - Test `_compute_sigma_deviation()` with `std=0` → returns `None`.
    - Test `_compute_sigma_deviation()` for slippage: `(live - baseline) / std` with baseline from `backtest.default_slippage_bps`.
    - Test `_compute_rolling_metric_variability()` with 20 trades (4 sub-periods of 5 days) → returns valid std.
    - Test `_compute_rolling_metric_variability()` with 15 trades (3 sub-periods) → returns `NaN` (< 4 sub-periods).
    - Test `_determine_escalation_tier()` with no breaches → `("none", ...)`.
    - Test `_determine_escalation_tier()` with 1.5σ breach → `("warn", ...)`.
    - Test `_determine_escalation_tier()` with both σ warn and absolute flatten → `("flatten", ...)` (worst wins).
    - Test `_determine_escalation_tier()` with multiple metrics at different tiers → worst tier wins.
    - Test `record_slippage()` with valid prices → adds observation.
    - Test `record_slippage()` with `signal_price=0` → skips, logs WARNING.
    - _Requirements: 1.1, 1.2, 1.3, 1.4, 1.5, 2.1, 2.5, 2.6, 3.1, 3.2, 3.3, 3.4, 3.5, 4.1, 4.7, AC-01, AC-03, AC-05, AC-17, AC-18, EC-2, EC-3_
    - **Files Modified**: `tests/unit/execution/test_drift.py`
    - **Dependencies**: Tasks 7.1, 7.2, 7.3, 7.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_drift.py -v -k "baseline or equity_curve or sigma or escalation_tier or resolve_config or slippage_record"`
    - **Estimated Complexity**: High

- [x] 8. Verify Layer 4
  - Ensure all checks pass: `ruff check src/execution/drift.py` (zero violations), `pytest tests/unit/execution/test_drift.py -x --tb=short` (zero failures).

- [x] 9. Layer 5 — DriftMonitor evaluation orchestration (evaluate, flatten, EOD, intraday, startup)
  - [x] 9.1 Implement `evaluate_strategy()` in `src/execution/drift.py`
    - Implement `evaluate_strategy(self, strategy_name: str) -> DriftEvaluation | None`: full evaluation cycle for one strategy.
    - Steps: (a) Check strategy state via `self._state_persistence.get_state()`. Compute metrics for any strategy in a recognized lifecycle state. Trigger escalation actions ONLY when `get_state() == 'active'`. (b) Load baseline via `load_baseline()`. (c) Get starting equity from `CapitalAllocator.get_capital_summary()` — on `KeyError`, use `Decimal("100000")` fallback with WARNING. (d) Query trades for rolling and inception windows. (e) Build equity curves for each window. (f) Compute metrics via `_compute_metrics()`. (g) Compute σ deviations via `_compute_sigma_deviation()` for each metric with baseline. (h) Determine escalation tier via `_determine_escalation_tier()`. (i) Compute slippage stats from `self._slippage_observations`. (j) Build `DriftEvaluation` dataclass. (k) Persist to `drift_evaluations` via `write_drift_evaluation()`. (l) If escalation ≥ warn and strategy is active: write risk event, trigger lifecycle transition.
    - Handle `insufficient_data` (< 2 trades) per window: skip σ comparison, log INFO.
    - Non-active strategies: compute and record metrics but skip escalation actions (Req 3.8, 12.3).
    - On any unexpected exception: log ERROR with traceback, return `None`, continue (NFR-3).
    - _Requirements: 2.1, 2.3, 2.4, 3.1, 3.2, 3.6, 3.7, 3.8, 5.1, 7.1, 12.3, 12.4, NFR-3, AC-02, AC-03, AC-17, EC-1, EC-7, EC-9_
    - **Files Modified**: `src/execution/drift.py`
    - **Dependencies**: Tasks 7.1, 7.2, 7.3, 7.4 must be complete
    - **Testing Criteria**: `ruff check src/execution/drift.py`
    - **Estimated Complexity**: High

  - [x] 9.2 Implement `_execute_flatten()` in `src/execution/drift.py`
    - Implement `async _execute_flatten(self, strategy_name: str, reason: str) -> None`: cancel orders → flatten positions → transition state, completing within 5 seconds.
    - Step 1: Call `self._dispatcher._cancel_strategy_orders(strategy_name)` wrapped in `try/except`. Log ERROR on failure, continue.
    - Step 2: Get all positions for strategy via `self._execution_manager.ledger.get_positions_for_strategy(strategy_name)` → `dict[str, VirtualPosition]`. For each position with `side != "FLAT"`: call `self._execution_manager.flatten_position(strategy_name, symbol, close_reason="drift_flatten")` wrapped in `try/except`. Log WARNING on `KeyError` (position may have been closed), continue.
    - Step 3: Call `self._state_persistence.transition_state(strategy_name, "flattened", reason=reason)` wrapped in `try/except`. Catch `StateTransitionError` → log INFO "transition already handled". Catch `KeyError` → log ERROR.
    - Step 4: If `self._notifier is not None`: `await self._notifier.send_alert(severity="CRITICAL", message=...)` wrapped in `try/except`.
    - Wrap entire sequence in `asyncio.wait_for(timeout=5.0)` as safety net.
    - _Requirements: 3.7, 12.1, 12.2, 12.5, AC-04, AC-15, EC-5_
    - **Files Modified**: `src/execution/drift.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/drift.py`
    - **Estimated Complexity**: Medium

  - [x] 9.3 Implement `run_eod_evaluation()`, `run_intraday_evaluation()`, and `run_startup_catchup()` in `src/execution/drift.py`
    - Implement `async run_eod_evaluation(self) -> list[DriftEvaluation]`: wait 30s grace period (`await asyncio.sleep(30)`), then evaluate ALL active strategies in alphabetical order by `strategy.name`. Offload heavy computation via `asyncio.to_thread()` when trade count exceeds configurable threshold (default 500). Returns list of `DriftEvaluation` results (excluding `None` from skipped/failed).
    - Implement `async run_intraday_evaluation(self) -> list[DriftEvaluation]`: for each active strategy, check `get_last_evaluation_at()` and skip if zero new trades since last eval (log DEBUG). Otherwise run `evaluate_strategy()`. Apply same computation offloading logic.
    - Implement `async run_startup_catchup(self) -> list[DriftEvaluation]`: for each active strategy, query `get_last_evaluation_at()`. If `None` or gap > 1 calendar day, run catch-up evaluation using all available fill history. Log INFO with strategy name, gap duration (hours), and trade count. Feed results into same escalation ladder.
    - _Requirements: 5.1, 5.2, 5.3, 5.5, 5.6, 5.7, 6.1, 6.2, 6.3, 6.4, 6.5, 6.6, 8.1, 8.2, 8.3, 8.4, 8.5, AC-07, AC-08, AC-10, AC-22, NFR-1, NFR-2, EC-6, EC-8_
    - **Files Modified**: `src/execution/drift.py`
    - **Dependencies**: Tasks 9.1, 9.2, 5.2 must be complete
    - **Testing Criteria**: `ruff check src/execution/drift.py`
    - **Estimated Complexity**: High

  - [x]* 9.4 Write unit tests for evaluation orchestration
    - Test `evaluate_strategy()` with active strategy, sufficient trades, valid baseline → returns `DriftEvaluation` with correct fields.
    - Test `evaluate_strategy()` with active strategy, < 2 trades → marks `insufficient_data`, returns evaluation with skip info.
    - Test `evaluate_strategy()` with non-active strategy (paused) → computes metrics but does NOT call `transition_state()`.
    - Test `evaluate_strategy()` with no baseline (observation-only) → computes and records metrics, skips σ comparison.
    - Test `evaluate_strategy()` with `CapitalAllocator.get_capital_summary()` raising `KeyError` → uses fallback equity `100000`, logs WARNING.
    - Test `evaluate_strategy()` with unexpected exception → returns `None`, logs ERROR, does not crash.
    - Test `_execute_flatten()` calls cancel → flatten → transition in order.
    - Test `_execute_flatten()` with `StateTransitionError` from `transition_state()` → catches, logs INFO, does not retry.
    - Test `_execute_flatten()` with `KeyError` from `flatten_position()` → logs WARNING, continues to next position.
    - Test `run_eod_evaluation()` evaluates all active strategies in alphabetical order.
    - Test `run_eod_evaluation()` includes non-active strategies (Req 5.1 says all active at trigger time, but EC-9 says deactivated mid-session still get final record).
    - Test `run_intraday_evaluation()` skips strategy with zero new trades since last eval.
    - Test `run_intraday_evaluation()` evaluates strategy with new trades.
    - Test `run_startup_catchup()` with gap > 1 day → runs catch-up, logs INFO with gap duration.
    - Test `run_startup_catchup()` with no gap (evaluation exists for today) → skips, logs DEBUG.
    - Test `run_startup_catchup()` with `None` last_evaluation_at → runs full history catch-up.
    - Test concurrent transition: another component transitions strategy to paused between eval and drift transition → `StateTransitionError` caught gracefully.
    - _Requirements: 2.4, 3.8, 5.1, 5.5, 5.7, 6.5, 8.1, 8.4, 8.5, 12.2, 12.3, 12.5, NFR-3, AC-02, AC-07, AC-10, AC-15, AC-22, EC-1, EC-5, EC-6, EC-8, EC-9_
    - **Files Modified**: `tests/unit/execution/test_drift.py`
    - **Dependencies**: Tasks 9.1, 9.2, 9.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_drift.py -v -k "evaluate_strategy or execute_flatten or run_eod or run_intraday or run_startup"`
    - **Estimated Complexity**: High

- [x] 10. Checkpoint — Ensure all tests pass
  - Ensure all tests pass, ask the user if questions arise.

- [x] 11. Layer 6 — Dashboard data API and package integration
  - [x] 11.1 Implement `get_strategy_drift_state()`, `get_aggregate_drift_state()`, and `get_drift_history()` in `src/execution/drift.py`
    - Implement `get_strategy_drift_state(self, strategy_name: str) -> DriftStrategyState | None`: return current drift state from in-memory caches (`self._last_eval_tiers`, latest evaluation record, baseline, rolling/inception metrics, slippage stats, `get_last_evaluation_at()`). Return `None` if never evaluated or not registered.
    - Implement `get_aggregate_drift_state(self) -> DriftAggregate`: iterate all monitored strategies, count per-tier, build lists of warn/pause/flatten strategy names. `tier_counts` sum MUST equal total monitored strategies.
    - Implement `get_drift_history(self, strategy_name: str, limit: int = 100, offset: int = 0) -> list[dict[str, object]]`: delegate to `self._state_persistence.get_drift_evaluations()`. Validate `limit` in range 1–10000 and `offset >= 0`.
    - All 3 methods return plain frozen dataclasses or dicts (not Pydantic models) per Req 9.5.
    - _Requirements: 9.1, 9.2, 9.3, 9.4, 9.5, AC-11_
    - **Files Modified**: `src/execution/drift.py`
    - **Dependencies**: Tasks 9.1, 9.3 must be complete
    - **Testing Criteria**: `ruff check src/execution/drift.py`
    - **Estimated Complexity**: Medium

  - [x] 11.2 Update `src/execution/__init__.py` with DriftMonitor and dataclass exports
    - Add imports: `from src.execution.drift import DriftMonitor, DriftAggregate, DriftEvaluation, DriftStrategyState, MetricDeviation, SlippageStats`.
    - Add all 6 names to the `__all__` list in alphabetical position.
    - _Requirements: NFR-3_
    - **Files Modified**: `src/execution/__init__.py`
    - **Dependencies**: Task 11.1 must be complete (all public names finalized)
    - **Testing Criteria**: `ruff check src/execution/__init__.py`
    - **Estimated Complexity**: Low

  - [x]* 11.3 Write unit tests for dashboard API methods
    - Test `get_strategy_drift_state()` with evaluated strategy → returns `DriftStrategyState` with non-null fields.
    - Test `get_strategy_drift_state()` with never-evaluated strategy → returns `None`.
    - Test `get_aggregate_drift_state()` with 3 strategies (1 warn, 1 pause, 1 none) → `tier_counts` sums to 3, correct lists.
    - Test `get_aggregate_drift_state()` with no strategies → all tier_counts are 0.
    - Test `get_drift_history()` returns records ordered by timestamp DESC.
    - Test `get_drift_history()` with `limit=2` → returns at most 2 records.
    - Test `get_drift_history()` with unknown strategy → returns empty list.
    - Test all return types are frozen dataclasses or plain dicts (not Pydantic models).
    - _Requirements: 9.1, 9.2, 9.3, 9.4, 9.5, AC-11_
    - **Files Modified**: `tests/unit/execution/test_drift.py`
    - **Dependencies**: Tasks 11.1, 11.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_drift.py -v -k "dashboard or drift_state or aggregate or drift_history"`
    - **Estimated Complexity**: Medium

- [x] 12. Verify Layer 6
  - Ensure all checks pass: `ruff check src/execution/drift.py src/execution/__init__.py` (zero violations), `pytest tests/unit/execution/ -x --tb=short` (zero regressions across all execution tests), `lint-imports` (all import contracts pass).

- [x] 13. Layer 7 — Property-based tests (Hypothesis)
  - [x]* 13.1 Write property test for baseline retrieval round-trip (Property 1)
    - **Property 1: Baseline retrieval round-trip** — for any valid `oos_metrics` dict stored in `strategy_registry.sqlite` and any strategy name, loading the baseline via `load_baseline()` SHALL return a dict whose keys and float values exactly match the stored `oos_metrics` keys and values.
    - Use Hypothesis to generate: random strategy names matching `[a-z][a-z0-9_]*`, random `oos_metrics` dicts with 1–8 keys from the valid metric set and finite float values. Create a temp `strategy_registry.sqlite`, populate, call `load_baseline()`, assert exact match.
    - Tag: `# Feature: live-drift-monitor, Property 1: Baseline retrieval round-trip`
    - **Validates: Requirements 1.1, 1.5**
    - _Requirements: 1.1, 1.5_
    - **Files Modified**: `tests/unit/execution/test_drift_properties.py`
    - **Dependencies**: Task 7.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_drift_properties.py -v -k "property_1"`
    - **Estimated Complexity**: Medium

  - [x]* 13.2 Write property test for partial/malformed baseline triggers observation-only (Property 2)
    - **Property 2: Partial or malformed baseline triggers observation-only mode** — for any `metrics_json` that is NULL, malformed JSON, missing the `oos_metrics` key, or contains a valid `oos_metrics` dict with a subset of the 8 expected metric keys, `load_baseline()` SHALL return a dict containing only the valid keys present (or `None` when completely invalid), and σ-based escalation SHALL be skipped for exactly the metrics whose baseline values are absent.
    - Use Hypothesis to generate: NULL, random non-JSON strings, valid JSON missing `oos_metrics`, valid `oos_metrics` with random subsets of keys. Assert return type and key set.
    - Tag: `# Feature: live-drift-monitor, Property 2: Partial or malformed baseline triggers observation-only mode`
    - **Validates: Requirements 1.2, 1.3, 1.4**
    - _Requirements: 1.2, 1.3, 1.4_
    - **Files Modified**: `tests/unit/execution/test_drift_properties.py`
    - **Dependencies**: Task 7.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_drift_properties.py -v -k "property_2"`
    - **Estimated Complexity**: Medium

  - [x]* 13.3 Write property test for rolling window trade filtering (Property 3)
    - **Property 3: Rolling window trade filtering** — for any set of `strategy_trades` rows with varying `trade_time` values and a configured `rolling_window_days`, the rolling window computation SHALL include exactly the trades whose `trade_time` falls within `(now − rolling_window_days calendar days, now]` and exclude all others.
    - Use Hypothesis to generate: random trade timestamps spanning 60+ days, random `rolling_window_days` in [1, 90]. Assert the filtered set matches `(now - window, now]`.
    - Tag: `# Feature: live-drift-monitor, Property 3: Rolling window trade filtering`
    - **Validates: Requirement 2.1**
    - _Requirements: 2.1_
    - **Files Modified**: `tests/unit/execution/test_drift_properties.py`
    - **Dependencies**: Task 7.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_drift_properties.py -v -k "property_3"`
    - **Estimated Complexity**: Medium

  - [x]* 13.4 Write property test for metric function determinism and analytical correctness (Property 4)
    - **Property 4: Metric function determinism and analytical correctness** — for any valid `numpy.float64` equity curve array with 2+ points and any valid `bars_per_year > 0`, each of the 7 drift metric functions SHALL (a) produce an identical result on repeated calls with the same input, and (b) match the expected analytical result within `1e-10` relative tolerance for known synthetic curves.
    - Use Hypothesis to generate: random positive equity curves (2–100 points, monotonic or non-monotonic), random `bars_per_year` in (0, 50000]. Assert determinism (3 calls identical) and known-curve analytical match.
    - Tag: `# Feature: live-drift-monitor, Property 4: Metric function determinism and analytical correctness`
    - **Validates: Requirements 2.2, 11.2, AC-20, AC-21**
    - _Requirements: 2.2, 11.2_
    - **Files Modified**: `tests/unit/execution/test_drift_properties.py`
    - **Dependencies**: Tasks 3.1, 3.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_drift_properties.py -v -k "property_4"`
    - **Estimated Complexity**: Medium

  - [x]* 13.5 Write property test for equity curve construction (Property 5)
    - **Property 5: Equity curve construction from cumulative PnL** — for any sequence of `realized_pnl_delta` values and a positive starting equity value, the constructed equity curve SHALL satisfy: `equity_curve[0] == starting_equity` and `equity_curve[i] == starting_equity + sum(realized_pnl_delta[0:i])` for all valid indices.
    - Use Hypothesis to generate: random positive starting equity, random `realized_pnl_delta` sequences (1–50 elements, values in [-10000, 10000]).
    - Tag: `# Feature: live-drift-monitor, Property 5: Equity curve construction from cumulative PnL`
    - **Validates: Requirement 2.6**
    - _Requirements: 2.6_
    - **Files Modified**: `tests/unit/execution/test_drift_properties.py`
    - **Dependencies**: Task 7.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_drift_properties.py -v -k "property_5"`
    - **Estimated Complexity**: Low

  - [x]* 13.6 Write property test for annualization factor formula (Property 6)
    - **Property 6: Annualization factor formula** — for any valid bar size string in `BAR_SIZE_MINUTES`, `_compute_bars_per_year(bar_size, ...)` SHALL return exactly `(390.0 / bar_duration_minutes) × 252`, and for `"1 day"` it SHALL return `252.0`.
    - Use Hypothesis to sample from `BAR_SIZE_MINUTES` keys. Assert formula.
    - Tag: `# Feature: live-drift-monitor, Property 6: Annualization factor formula`
    - **Validates: Requirement 2.7**
    - _Requirements: 2.7_
    - **Files Modified**: `tests/unit/execution/test_drift_properties.py`
    - **Dependencies**: Task 3.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_drift_properties.py -v -k "property_6"`
    - **Estimated Complexity**: Low

  - [x]* 13.7 Write property test for sigma-to-tier monotonic mapping (Property 7)
    - **Property 7: Sigma-to-tier monotonic mapping** — for any computed σ deviation value and any triple of strictly-ordered thresholds `(warn_σ < pause_σ < flatten_σ)`, the escalation tier SHALL be: `"none"` if `σ < warn_σ`, `"warn"` if `warn_σ ≤ σ < pause_σ`, `"pause"` if `pause_σ ≤ σ < flatten_σ`, `"flatten"` if `σ ≥ flatten_σ`.
    - Use Hypothesis to generate: random σ values in [-5, 10], random strictly-ordered threshold triples.
    - Tag: `# Feature: live-drift-monitor, Property 7: Sigma-to-tier monotonic mapping`
    - **Validates: Requirement 3.1**
    - _Requirements: 3.1_
    - **Files Modified**: `tests/unit/execution/test_drift_properties.py`
    - **Dependencies**: Task 7.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_drift_properties.py -v -k "property_7"`
    - **Estimated Complexity**: Low

  - [x]* 13.8 Write property test for worst-tier-wins across metrics and windows (Property 8)
    - **Property 8: Worst-tier-wins across metrics and windows** — for any evaluation producing per-metric σ deviations across both rolling and inception windows, the final escalation tier SHALL equal the maximum tier triggered by any single metric in any single window.
    - Use Hypothesis to generate: random per-metric deviation dicts for 2 windows. Assert final tier is the max.
    - Tag: `# Feature: live-drift-monitor, Property 8: Worst-tier-wins across metrics and windows`
    - **Validates: Requirements 3.2, AC-03**
    - _Requirements: 3.2_
    - **Files Modified**: `tests/unit/execution/test_drift_properties.py`
    - **Dependencies**: Task 7.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_drift_properties.py -v -k "property_8"`
    - **Estimated Complexity**: Medium

  - [x]* 13.9 Write property test for configuration hierarchy resolution (Property 9)
    - **Property 9: Configuration hierarchy resolution** — for any configuration with global defaults and per-strategy overrides, the resolved configuration for a strategy SHALL use per-strategy values where present, falling back to global values for unspecified fields.
    - Use Hypothesis to generate: random global configs, random per-strategy overrides with some fields `None`.
    - Tag: `# Feature: live-drift-monitor, Property 9: Configuration hierarchy resolution`
    - **Validates: Requirement 3.3**
    - _Requirements: 3.3_
    - **Files Modified**: `tests/unit/execution/test_drift_properties.py`
    - **Dependencies**: Task 7.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_drift_properties.py -v -k "property_9"`
    - **Estimated Complexity**: Low

  - [x]* 13.10 Write property test for sigma deviation formula correctness (Property 10)
    - **Property 10: Sigma deviation formula correctness** — for any baseline value, live value, and rolling_metric_std > 0, the σ deviation SHALL equal `(baseline - live) / std` for lower-is-worse metrics and `(abs(live) - abs(baseline)) / std` for `max_drawdown`.
    - Use Hypothesis to generate: random (baseline, live, std > 0) tuples, random metric name choices.
    - Tag: `# Feature: live-drift-monitor, Property 10: Sigma deviation formula correctness`
    - **Validates: Requirement 3.4**
    - _Requirements: 3.4_
    - **Files Modified**: `tests/unit/execution/test_drift_properties.py`
    - **Dependencies**: Task 7.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_drift_properties.py -v -k "property_10"`
    - **Estimated Complexity**: Low

  - [x]* 13.11 Write property test for absolute and sigma threshold max-tier composition (Property 11)
    - **Property 11: Absolute and sigma threshold max-tier composition** — for any metric with both σ-based and absolute threshold configurations, the escalation tier for that metric SHALL be the higher of the two independent evaluations.
    - Use Hypothesis to generate: random σ tiers and absolute tiers per metric. Assert final is max.
    - Tag: `# Feature: live-drift-monitor, Property 11: Absolute and sigma threshold max-tier composition`
    - **Validates: Requirements 3.5, AC-05**
    - _Requirements: 3.5_
    - **Files Modified**: `tests/unit/execution/test_drift_properties.py`
    - **Dependencies**: Task 7.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_drift_properties.py -v -k "property_11"`
    - **Estimated Complexity**: Low

  - [x]* 13.12 Write property test for non-active strategy escalation skip (Property 12)
    - **Property 12: Non-active strategy escalation skip** — for any strategy whose lifecycle state is `"paused"`, `"isolated"`, `"disabled"`, or `"flattened"`, the drift evaluation SHALL compute and record metrics but SHALL NOT call `transition_state()`.
    - Use Hypothesis to sample from non-active states. Mock `transition_state()`, assert never called.
    - Tag: `# Feature: live-drift-monitor, Property 12: Non-active strategy escalation skip`
    - **Validates: Requirements 3.8, 12.3**
    - _Requirements: 3.8, 12.3_
    - **Files Modified**: `tests/unit/execution/test_drift_properties.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_drift_properties.py -v -k "property_12"`
    - **Estimated Complexity**: Medium

  - [x]* 13.13 Write property test for slippage formula correctness (Property 13)
    - **Property 13: Slippage formula correctness** — for any `fill_price > 0` and `signal_price > 0`, the computed slippage SHALL equal `abs(fill_price - signal_price) / signal_price × 10000` basis points.
    - Use Hypothesis to generate: random positive (fill_price, signal_price) pairs. Assert formula.
    - Tag: `# Feature: live-drift-monitor, Property 13: Slippage formula correctness`
    - **Validates: Requirement 4.1**
    - _Requirements: 4.1_
    - **Files Modified**: `tests/unit/execution/test_drift_properties.py`
    - **Dependencies**: Task 3.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_drift_properties.py -v -k "property_13"`
    - **Estimated Complexity**: Low

  - [x]* 13.14 Write property test for slippage distribution statistics (Property 14)
    - **Property 14: Slippage distribution statistics correctness** — for any non-empty array of slippage basis point values, the computed `SlippageStats` SHALL have `mean_bps == np.mean(values)`, `median_bps == np.median(values)`, `p95_bps == np.percentile(values, 95)`, `max_bps == np.max(values)`, and `count == len(values)`.
    - Use Hypothesis to generate: random arrays of 5–100 positive floats. Assert stats match numpy.
    - Tag: `# Feature: live-drift-monitor, Property 14: Slippage distribution statistics correctness`
    - **Validates: Requirement 4.2**
    - _Requirements: 4.2_
    - **Files Modified**: `tests/unit/execution/test_drift_properties.py`
    - **Dependencies**: Task 7.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_drift_properties.py -v -k "property_14"`
    - **Estimated Complexity**: Low

  - [x]* 13.15 Write property test for EOD evaluation covering all active strategies in order (Property 15)
    - **Property 15: EOD evaluation covers all active strategies in order** — for any set of strategies with lifecycle state `"active"` at EOD trigger time, the EOD evaluation SHALL produce results for every active strategy, processed in lexicographic order by `strategy.name`.
    - Use Hypothesis to generate: random sets of 1–10 strategy names. Mock states, assert order.
    - Tag: `# Feature: live-drift-monitor, Property 15: EOD evaluation covers all active strategies in order`
    - **Validates: Requirements 5.1, 5.5**
    - _Requirements: 5.1, 5.5_
    - **Files Modified**: `tests/unit/execution/test_drift_properties.py`
    - **Dependencies**: Task 9.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_drift_properties.py -v -k "property_15"`
    - **Estimated Complexity**: Medium

  - [x]* 13.16 Write property test for evaluation record count per cycle (Property 16)
    - **Property 16: Evaluation record count per cycle** — for any evaluation of a strategy where both rolling and inception windows have sufficient data (≥ 2 trades), exactly 2 `drift_evaluations` records SHALL be written. Where only one window qualifies, exactly 1 record SHALL be written.
    - Use Hypothesis to generate: trade sets partitioned across window boundaries. Assert record count.
    - Tag: `# Feature: live-drift-monitor, Property 16: Evaluation record count per cycle`
    - **Validates: Requirement 7.1**
    - _Requirements: 7.1_
    - **Files Modified**: `tests/unit/execution/test_drift_properties.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_drift_properties.py -v -k "property_16"`
    - **Estimated Complexity**: Medium

  - [x]* 13.17 Write property test for escalation severity mapping (Property 17)
    - **Property 17: Escalation severity mapping** — for any drift escalation event written to `risk_events`, the severity SHALL be `"WARNING"` for `warn` tier, `"HIGH"` for `pause` tier, and `"CRITICAL"` for `flatten` tier.
    - Use Hypothesis to sample from `{"warn", "pause", "flatten"}`. Assert `_SEVERITY_MAP` mapping.
    - Tag: `# Feature: live-drift-monitor, Property 17: Escalation severity mapping`
    - **Validates: Requirements 7.3, AC-04**
    - _Requirements: 7.3_
    - **Files Modified**: `tests/unit/execution/test_drift_properties.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_drift_properties.py -v -k "property_17"`
    - **Estimated Complexity**: Low

  - [x]* 13.18 Write property test for dashboard API completeness (Property 18)
    - **Property 18: Dashboard API completeness** — for any strategy with at least one completed drift evaluation, `get_strategy_drift_state()` SHALL return a `DriftStrategyState` containing non-null `latest_evaluation`, `baseline_metrics`, `rolling_metrics`, `inception_metrics`, `slippage`, and `last_evaluation_at` fields.
    - Use Hypothesis to generate: random valid evaluation cycles. Assert all fields non-null.
    - Tag: `# Feature: live-drift-monitor, Property 18: Dashboard API completeness`
    - **Validates: Requirement 9.1**
    - _Requirements: 9.1_
    - **Files Modified**: `tests/unit/execution/test_drift_properties.py`
    - **Dependencies**: Task 11.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_drift_properties.py -v -k "property_18"`
    - **Estimated Complexity**: Medium

  - [x]* 13.19 Write property test for aggregate tier counts sum (Property 19)
    - **Property 19: Aggregate tier counts sum to total monitored strategies** — for any call to `get_aggregate_drift_state()`, the sum of all values in `tier_counts` SHALL equal the total number of monitored strategies.
    - Use Hypothesis to generate: random sets of strategies with random tiers. Assert sum equals total.
    - Tag: `# Feature: live-drift-monitor, Property 19: Aggregate tier counts sum to total monitored strategies`
    - **Validates: Requirement 9.3**
    - _Requirements: 9.3_
    - **Files Modified**: `tests/unit/execution/test_drift_properties.py`
    - **Dependencies**: Task 11.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_drift_properties.py -v -k "property_19"`
    - **Estimated Complexity**: Low

  - [x]* 13.20 Write property test for configuration validation rejects invalid drift config (Property 20)
    - **Property 20: Configuration validation rejects invalid drift config** — for any `DriftConfig` where `escalation_metrics` is empty, or contains a metric not in `tracked_metrics`, or sigma thresholds are not strictly ordered, or `absolute_thresholds` references a metric not in `tracked_metrics`, the Pydantic model constructor SHALL raise `ValidationError`.
    - Use Hypothesis to generate: random invalid config permutations across the 4 failure modes. Assert `ValidationError` raised.
    - Tag: `# Feature: live-drift-monitor, Property 20: Configuration validation rejects invalid drift config`
    - **Validates: Requirements 10.2, 10.3, 10.4, 10.5**
    - _Requirements: 10.2, 10.3, 10.4, 10.5_
    - **Files Modified**: `tests/unit/execution/test_drift_properties.py`
    - **Dependencies**: Task 1.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_drift_properties.py -v -k "property_20"`
    - **Estimated Complexity**: Medium

- [x] 14. Checkpoint — Ensure all tests pass
  - Ensure all tests pass, ask the user if questions arise.

- [x] 15. Layer 8 — Final verification
  - [x] 15.1 Full test suite, ruff, lint-imports, coverage verification
    - Run `ruff check src/execution/drift.py src/execution/state.py src/execution/__init__.py src/core/config.py src/core/errors.py` — zero violations.
    - Run `ruff format --check src/execution/drift.py` — already formatted.
    - Run `pytest tests/unit/execution/test_drift.py tests/unit/execution/test_drift_properties.py -x --tb=short` — zero failures.
    - Run `pytest tests/unit/execution/ -x --tb=short` — zero regressions across all execution package tests.
    - Run `pytest tests/unit/core/test_config.py tests/unit/core/test_errors.py -x --tb=short` — zero regressions across core tests.
    - Run `lint-imports` — all import contracts pass (drift.py MUST NOT import from `src.backtest`).
    - Run `pytest tests/unit/execution/test_drift.py tests/unit/execution/test_drift_properties.py --cov=src/execution/drift --cov-report=term-missing --cov-fail-under=100` — 100% line coverage for `src/execution/drift.py`.
    - _Requirements: NFR-5, AC-13_
    - **Files Modified**: None (verification only)
    - **Dependencies**: All prior tasks must be complete
    - **Testing Criteria**: All commands above must pass with zero failures and zero uncovered lines
    - **Estimated Complexity**: Low

## Notes

- Tasks marked with `*` are optional and can be skipped for faster MVP
- Each task references specific requirements for traceability
- Checkpoints ensure incremental validation
- Property tests validate universal correctness properties from design.md
- Unit tests validate specific examples and edge cases
- Coverage target is 100% for `src/execution/drift.py` (critical path — live execution path per tech_constraints.md §5)
- No TWS connection required for any test — all tests use injected dependencies with mocked `ExecutionManager`, `CapitalAllocator`, `StrategyDispatcher`, and real `StatePersistence` backed by temporary SQLite files
- The `strategy_registry.sqlite` is a temporary per-test file with synthetic rows — no real research data needed
- `LiveContext.notifier` is `None` for all tests (Feature 6.1 not yet built)
- `src/execution/drift.py` MUST NOT contain any import from `src.backtest` — enforced by `lint-imports` CI contract

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1", "1.2", "1.3"] },
    { "id": 1, "tasks": ["1.4", "1.5", "3.1", "3.2", "3.3", "5.1"] },
    { "id": 2, "tasks": ["3.4", "5.2"] },
    { "id": 3, "tasks": ["5.3", "7.1"] },
    { "id": 4, "tasks": ["7.2", "7.3"] },
    { "id": 5, "tasks": ["7.4"] },
    { "id": 6, "tasks": ["7.5", "9.1", "13.1", "13.2", "13.6", "13.13", "13.17", "13.20"] },
    { "id": 7, "tasks": ["9.2", "13.3", "13.4", "13.5", "13.7", "13.9", "13.10", "13.11"] },
    { "id": 8, "tasks": ["9.3", "13.8"] },
    { "id": 9, "tasks": ["9.4", "11.1", "13.12", "13.15", "13.16"] },
    { "id": 10, "tasks": ["11.2", "11.3", "13.14", "13.18", "13.19"] },
    { "id": 11, "tasks": ["15.1"] }
  ]
}
```
