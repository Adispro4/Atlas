# Implementation Plan: Entry Priority & Ranking System (Feature 9.6)

## Overview

Leaf-first implementation of the Entry Priority & Ranking System. Layer 0 contains pure-leaf modules with no internal dependencies (empty test files); Layer 1 builds the pure scoring function library in `src/core/ranking.py` (dependency-free, importable by backtest per Req 11); Layer 2 adds the `RankingConfig` Pydantic model to `src/core/config.py` with conditional validation; Layer 3 implements execution-layer data models (`BatchEntry`, `UniverseDeltaEntry`, `RankedSignal`, `_SignalBatch`) and the stateless `RankingCycle` class with Tier 1 per-strategy ranking and Tier 2 cross-strategy priority ordering; Layer 4 implements the async `SignalRanker` coordinator with batch lifecycle management, universe delta-order ranking, and `signal_rankings` audit persistence; Layer 5 integrates ranking into `StrategyDispatcher` (batch enqueue/skip API replacing direct `submit_signal()`); Layer 6 integrates ranking into `UniverseRebalanceScheduler` (exit-before-entry ordering by absolute target weight); Layer 7 updates public `__all__` exports. Property-based tests (Hypothesis) validate the 18 correctness properties from the design document.

## Tasks

- [x] 1. Layer 0 — Leaf modules (no internal dependencies)
  - [x] 1.1 Create empty test file `tests/unit/core/test_ranking.py`
    - Empty test module to establish test infrastructure for pure scoring functions
    - Add module docstring: `"""Unit and property tests for pure scoring functions (Feature 9.6)."""`
    - _Requirements: N/A (test infrastructure)_
    - **Files Modified**: `tests/unit/core/test_ranking.py`
    - **Dependencies**: None (leaf module)
    - **Testing Criteria**: `python -c "import tests.unit.core.test_ranking"`
    - **Estimated Complexity**: Low

  - [x] 1.2 Create empty test file `tests/unit/execution/test_ranking.py`
    - Empty test module to establish test infrastructure for execution-layer ranking (RankingCycle, SignalRanker)
    - Add module docstring: `"""Unit and property tests for execution-layer ranking engine (Feature 9.6)."""`
    - _Requirements: N/A (test infrastructure)_
    - **Files Modified**: `tests/unit/execution/test_ranking.py`
    - **Dependencies**: None (leaf module)
    - **Testing Criteria**: `python -c "import tests.unit.execution.test_ranking"`
    - **Estimated Complexity**: Low

- [x] 2. Verify Layer 0
  - Ensure both test modules import cleanly and `ruff check` passes on the new files.

- [x] 3. Layer 1 — Pure scoring functions (`src/core/ranking.py`)
  - [x] 3.1 Create `src/core/ranking.py` with module constants, `__all__`, and all four scoring functions
    - Create `src/core/ranking.py` with module docstring documenting import boundary (ALLOWED: numpy, src.indicators.core, stdlib; FORBIDDEN: src.execution, src.gateway, src.backtest, src.data, src.dashboard, src.notifications)
    - Define `__all__` exporting: `compute_composite_score`, `momentum_score`, `strength_score`, `vol_adj_return_score`
    - Import `rsi`, `adx`, `atr` from `src.indicators.core`
    - Implement `momentum_score(close, period)` — rate-of-change `(close[-1] - close[-1 - period]) / close[-1 - period]`, returns `np.float64(0.0)` on short array (`< period + 1`), zero denominator, or NaN result
    - Implement `strength_score(high, low, close, rsi_period, adx_period=None)` — `(rsi_value / 100.0 + adx_value / 100.0) / 2.0` evaluated at index -1, `adx_period` defaults to `rsi_period` when `None`, returns `np.float64(0.0)` on short array (`< max(rsi_period + 1, 2 * adx_period)`), or NaN result
    - Implement `vol_adj_return_score(high, low, close, atr_period, return_period=None)` — `(close[-1] - close[-1 - return_period]) / atr_value` at index -1, `return_period` defaults to `atr_period` when `None`, returns `np.float64(0.0)` on short array (`< max(atr_period, return_period) + 1`), zero ATR, or NaN result
    - Implement `compute_composite_score(close, high, low, weights, lookback_periods)` — weighted blend using weight keys `"momentum"`, `"strength"`, `"vol_adj_return"` (missing defaults to 0.0) and lookback keys `"momentum_period"`, `"strength_rsi_period"`, `"strength_adx_period"`, `"vol_adj_atr_period"`, `"vol_adj_return_period"` (missing defaults to 14). Passes both period parameters explicitly to each scoring function.
    - All functions accept only `NDArray[np.float64]` for OHLCV data and positive integers for period parameters — no pandas types
    - All functions are stateless pure functions with no I/O, no side effects
    - _Requirements: Req 2.1–2.9, 3.1, 11.1–11.4_
    - **Files Modified**: `src/core/ranking.py`
    - **Dependencies**: None (leaf module — depends only on `src/indicators/core.py` which is already built)
    - **Testing Criteria**: `ruff check src/core/ranking.py`
    - **Estimated Complexity**: Medium

  - [x]* 3.2 Write property tests for Properties 1 and 2 (NaN-safety, determinism)
    - **Property 1: Scoring function NaN-safety** — for any `numpy.float64` input arrays (including NaN values, arrays shorter than lookback period, zero values at critical denominators), every scoring function returns a finite `float64` value (never NaN, never Inf)
    - **Validates: Requirements 2.7, 2.8, 2.9**
    - **Property 2: Composite score determinism** — for any valid OHLCV arrays, weight dict, and lookback-period dict, calling `compute_composite_score` twice with identical inputs produces the exact same float result
    - **Validates: Requirements 2.6, 11.3**
    - Use Hypothesis strategies: OHLCV arrays via `st.lists(st.floats(min_value=0.01, max_value=10000.0, allow_nan=True, allow_infinity=False), min_size=1, max_size=500)` → `np.array(..., dtype=np.float64)`, periods via `st.integers(min_value=1, max_value=200)`, weights via `st.dictionaries(keys=st.sampled_from(["momentum", "strength", "vol_adj_return"]), values=st.floats(min_value=0.0, max_value=10.0, allow_nan=False, allow_infinity=False))`
    - _Requirements: Req 2.6, 2.7, 2.8, 2.9, 11.3_
    - **Files Modified**: `tests/unit/core/test_ranking.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/core/test_ranking.py -v -k "property_1 or property_2"`
    - **Estimated Complexity**: Medium

  - [x]* 3.3 Write property test for Property 16 (import isolation)
    - **Property 16: Scoring function import isolation** — for any import resolution of `src/core/ranking.py`, the transitive import closure contains zero modules from `src/execution/`, `src/gateway/`, `src/backtest/`, `src/data/`, `src/dashboard/`, or `src/notifications/`
    - **Validates: Requirements 11.1, 11.2**
    - Implement by importing `src.core.ranking`, then inspecting `sys.modules` for any forbidden prefix
    - _Requirements: Req 11.1, 11.2_
    - **Files Modified**: `tests/unit/core/test_ranking.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/core/test_ranking.py -v -k "property_16"`
    - **Estimated Complexity**: Low

  - [x]* 3.4 Write unit tests for scoring functions
    - Test `momentum_score` with hand-calculated expected value (known close array, period=5 → expected ROC)
    - Test `momentum_score` with array shorter than `period + 1` → returns `0.0`
    - Test `momentum_score` with zero at denominator position → returns `0.0`
    - Test `momentum_score` with NaN in input array → returns `0.0`
    - Test `strength_score` with known RSI/ADX values (verify against `src/indicators/core.rsi` and `adx` outputs)
    - Test `strength_score` with array shorter than `2 * period` (ADX warmup) → returns `0.0`
    - Test `strength_score` with separate `rsi_period` and `adx_period` parameters
    - Test `vol_adj_return_score` with known ATR output → expected ratio
    - Test `vol_adj_return_score` with ATR at index -1 equal to 0.0 → returns `0.0`
    - Test `vol_adj_return_score` with separate `atr_period` and `return_period` parameters
    - Test `compute_composite_score` with all-zero weights → returns `0.0`
    - Test `compute_composite_score` with single non-zero weight (e.g., momentum=1.0, others=0.0) → returns the momentum_score value
    - Test `compute_composite_score` with missing weight keys → defaults to `0.0` for missing
    - Test `compute_composite_score` with missing lookback keys → defaults to `14` for missing
    - Test `compute_composite_score` returns plain `float` (not `np.float64`) for JSON serialisation compatibility
    - _Requirements: Req 2.1–2.9, 3.1, 3.7, 11.3, 11.4_
    - **Files Modified**: `tests/unit/core/test_ranking.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/core/test_ranking.py -v -k "not property"`
    - **Estimated Complexity**: Medium

- [x] 4. Verify Layer 1
  - Ensure all tests pass: `ruff check src/core/ranking.py` & `pytest tests/unit/core/test_ranking.py -v` and verify 100% pass rate.

- [x] 5. Checkpoint — Scoring functions complete
  - Ensure all tests pass, ask the user if questions arise.
  - `pytest tests/unit/core/test_ranking.py -v`

- [x] 6. Layer 2 — Configuration model (`RankingConfig` in `src/core/config.py`)
  - [x] 6.1 Add `RankingConfig` Pydantic model to `src/core/config.py`
    - Implement `RankingConfig(BaseModel)` with `model_config = {"frozen": True}`
    - Fields: `enabled: bool = False`, `cross_strategy_enabled: bool = False`, `universe_ranking_enabled: bool = False`, `weights: dict[str, float]` with default `{"momentum": 0.4, "strength": 0.3, "vol_adj_return": 0.3}`, `lookback_periods: dict[str, int]` with default `{"momentum_period": 14, "strength_rsi_period": 14, "strength_adx_period": 14, "vol_adj_atr_period": 14, "vol_adj_return_period": 14}`, `strategy_priority: list[str] = []`
    - Define class-level `ClassVar` constants: `_VALID_WEIGHT_KEYS` (frozenset), `_VALID_LOOKBACK_KEYS` (frozenset), `_STRATEGY_NAME_RE` (compiled regex `^[a-z][a-z0-9_]*$`)
    - Implement `@model_validator(mode="after")` `_validate_when_enabled()` — only validates weights, lookbacks, and priority list when `enabled=True` (Req 10.3): reject unrecognised weight keys, negative weights, non-finite weights, unrecognised lookback keys, lookback values < 1 or > 500, non-integer lookback values, duplicate strategy_priority names, invalid strategy_priority name patterns
    - All validation failures raise `ConfigurationError` (imported from `src.core.errors`)
    - _Requirements: Req 10.1, 10.2, 10.3, 10.4_
    - **Files Modified**: `src/core/config.py`
    - **Dependencies**: None (extends existing config module)
    - **Testing Criteria**: `ruff check src/core/config.py`
    - **Estimated Complexity**: Medium

  - [x] 6.2 Add `ranking` field to `SystemConfig`
    - Add `ranking: RankingConfig = Field(default_factory=RankingConfig)` to `SystemConfig`
    - Verify that YAML configs without a `ranking` section parse successfully with defaults (ranking disabled)
    - Verify frozen immutability after validation (Req 10.4)
    - _Requirements: Req 10.1, 10.4_
    - **Files Modified**: `src/core/config.py`
    - **Dependencies**: Task 6.1 must be complete
    - **Testing Criteria**: `ruff check src/core/config.py`
    - **Estimated Complexity**: Low

  - [x]* 6.3 Write property test for Property 11 (config rejects invalid weights)
    - **Property 11: Config validation rejects invalid weights** — for any `RankingConfig` where `enabled=True` and any weight value is negative, NaN, or Inf, config validation raises `ConfigurationError`
    - **Validates: Requirements 10.2**
    - Use Hypothesis: generate weight dicts with at least one negative, NaN, or Inf value alongside valid entries
    - _Requirements: Req 10.2_
    - **Files Modified**: `tests/unit/core/test_config.py`
    - **Dependencies**: Tasks 6.1, 6.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/core/test_config.py -v -k "property_11"`
    - **Estimated Complexity**: Medium

  - [x]* 6.4 Write unit tests for `RankingConfig` validation
    - Test valid construction with `enabled=False` — no validation of weights/lookbacks
    - Test valid construction with `enabled=True` and default weights/lookbacks
    - Test `enabled=True` with custom valid weights (all three keys, non-negative, finite)
    - Test `enabled=True` with negative weight → `ConfigurationError`
    - Test `enabled=True` with `float('nan')` weight → `ConfigurationError`
    - Test `enabled=True` with `float('inf')` weight → `ConfigurationError`
    - Test `enabled=True` with unrecognised weight key → `ConfigurationError`
    - Test `enabled=True` with lookback period < 1 → `ConfigurationError`
    - Test `enabled=True` with lookback period > 500 → `ConfigurationError`
    - Test `enabled=True` with unrecognised lookback key → `ConfigurationError`
    - Test `enabled=True` with non-integer lookback value → `ConfigurationError`
    - Test `strategy_priority` with duplicate names → `ConfigurationError`
    - Test `strategy_priority` with invalid name pattern (uppercase, special chars) → `ConfigurationError`
    - Test `strategy_priority` with names that don't match active strategies → WARNING log but no error (Req 5.8)
    - Test frozen immutability after construction
    - Test `SystemConfig` with no `ranking` section in YAML → defaults to disabled
    - _Requirements: Req 5.8, 10.1, 10.2, 10.3, 10.4_
    - **Files Modified**: `tests/unit/core/test_config.py`
    - **Dependencies**: Tasks 6.1, 6.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/core/test_config.py -v -k "ranking"`
    - **Estimated Complexity**: Medium

- [x] 7. Verify Layer 2
  - Ensure all tests pass: `ruff check src/core/config.py` & `pytest tests/unit/core/test_config.py -v -k "ranking or property_11"` and verify 100% pass rate.

- [x] 8. Layer 3 — Execution-layer data models and `RankingCycle` (`src/execution/ranking.py`)
  - [x] 8.1 Create `src/execution/ranking.py` with module constants, `__all__`, and data model dataclasses
    - Create `src/execution/ranking.py` with module docstring
    - Define `__all__` exporting: `BatchEntry`, `RankedSignal`, `RankingCycle`, `SignalRanker`, `UniverseDeltaEntry`
    - Set up `logger = logging.getLogger(__name__)` at module level
    - Define module-level constant `_DOMAIN = "[ORDER.MGMT]"`
    - Implement `BatchEntry` frozen dataclass: `strategy_name: str`, `signal: SignalOutput`, `contract: Any`, `last_price: float`, `bar_close_time: datetime`, `timeframe: str`, `close: NDArray[np.float64]`, `high: NDArray[np.float64]`, `low: NDArray[np.float64]`, `arrival_order: int`, `rebalance_id: str`
    - Implement `UniverseDeltaEntry` frozen dataclass: `strategy_name: str`, `symbol: str`, `action: str`, `quantity: float`, `limit_price: float`, `target_weight: float`, `signal: SignalOutput`, `contract: Any`, `is_exit: bool`, `bracket_policy: Any`, `rebalance_id: str`
    - Implement `RankedSignal` frozen dataclass: `ranking_cycle_id: str`, `bar_timestamp: str`, `timeframe: str`, `strategy_name: str`, `strategy_type: str`, `symbol: str`, `signal_direction: int`, `raw_score: float`, `rank_position: int`, `outcome: str`, `estimated_notional: float`, `available_capital: float`, `tier: int`, `created_at: str`
    - Implement `_SignalBatch` mutable dataclass (not exported): `timeframe: str`, `bar_close_time: datetime`, `expected_count: int`, `received_count: int = 0`, `entries: list[BatchEntry]`, `done_event: asyncio.Event`, `executed: bool = False`
    - _Requirements: Req 7.3, 8.2_
    - **Files Modified**: `src/execution/ranking.py`
    - **Dependencies**: Tasks 3.1, 6.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/ranking.py`
    - **Estimated Complexity**: Medium

  - [x] 8.2 Implement `RankingCycle` class in `src/execution/ranking.py`
    - Implement `RankingCycle.__init__(entries, ranking_config, capital_summaries, strategy_parameters, kill_switch_active, cycle_id)` — accept frozen snapshot of batch state
    - Implement `execute()` → `tuple[list[BatchEntry], list[RankedSignal]]` — orchestrates scoring, Tier 1, optionally Tier 2; returns ordered submission list + complete audit records
    - Implement `_score_entry(entry)` → `float` — calls `compute_composite_score()` from `src/core/ranking.py` with resolved weights and lookback periods
    - Implement `_resolve_weights(strategy_name)` → `dict[str, float]` — per-strategy `ranking_weights` override → global config → `0.0` fallback. Validate overrides at boundary: reject non-finite, negative, or unrecognised keys with WARNING log + fallback to global (Req 3.9)
    - Implement `_resolve_lookbacks(strategy_name)` → `dict[str, int]` — per-strategy `ranking_lookback_periods` override → global config → `14` fallback. Same boundary validation as weights (Req 3.8, 3.9)
    - Implement `_tier1_rank(scored)` → `tuple[list[BatchEntry], list[RankedSignal]]` — group by strategy_name, query `capital_summaries[strategy_name].available`, skip group with `capital_exhausted` if `available <= 0` (Req 4.10), handle `KeyError` as CRITICAL with HIGH notification (Req 4.11). Sort within group by score descending with `(strategy_name, symbol)` alphabetical tiebreaker (EC-3). Iterate sorted group: convert `delta_qty` and `last_price` via `to_execution_decimal()`, compare `notional <= remaining`, submit or skip with `capital_exhausted` (skip-and-continue for lower-notional signals). Skip signals with `last_price` unavailable (0.0 or None) as `price_unavailable` (Req 4.9)
    - Implement `_tier2_rank(tier1_accepted, tier1_audit)` → `tuple[list[BatchEntry], list[RankedSignal]]` — build strategy ordering from `strategy_priority` list + alphabetical remainder (Req 5.4). Compute account-level remaining capital. Per-strategy ceiling: `min(account_remaining, strategy_allocated)` (Req 5.6). Replace Tier 1 audit records with Tier 2 records.
    - All capital comparisons use `decimal.Decimal` exclusively — all float→Decimal conversions via `to_execution_decimal()` (NFR-2)
    - Check `kill_switch_active` before and during processing — abort with zero submissions if set (EC-5)
    - _Requirements: Req 1.2, 3.1–3.9, 4.1–4.11, 5.1–5.8, EC-3, EC-4, EC-5, NFR-2_
    - **Files Modified**: `src/execution/ranking.py`
    - **Dependencies**: Task 8.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/ranking.py`
    - **Estimated Complexity**: High

  - [x]* 8.3 Write property tests for Properties 3, 4, 5, and 6 (ordering, tiebreaker, Decimal, capital conservation)
    - **Property 3: Ranking order monotonicity** — for any Signal_Batch with two or more signals having distinct Composite_Scores, the submission list is ordered such that each signal's score ≥ the next signal's score (strictly non-increasing)
    - **Validates: Requirements 1.2, 4.3**
    - **Property 4: Tiebreaker determinism** — for any Signal_Batch where two or more signals share the same Composite_Score, the submission order among tied signals is deterministic: sorted by `(strategy_name, symbol)` ascending within a strategy group
    - **Validates: Requirements 4.3**
    - **Property 5: Capital estimation uses Decimal exclusively** — for any RankingCycle execution, all intermediate values in the capital estimation chain (`remaining_capital`, `notional`, comparisons) are `decimal.Decimal` instances
    - **Validates: Requirements 4.4**
    - **Property 6: Capital exhaustion is conservative** — for any RankingCycle, the total estimated notional of signals marked `outcome="submitted"` does not exceed the strategy's `available` capital
    - **Validates: Requirements 4.4, 4.5**
    - Use Hypothesis composite strategies generating `BatchEntry` lists with random scores, strategy names, symbols, quantities, and prices. Use mock `CapitalSummary` objects with `Decimal` fields.
    - _Requirements: Req 1.2, 4.3, 4.4, 4.5_
    - **Files Modified**: `tests/unit/execution/test_ranking.py`
    - **Dependencies**: Tasks 8.1, 8.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_ranking.py -v -k "property_3 or property_4 or property_5 or property_6"`
    - **Estimated Complexity**: High

  - [x]* 8.4 Write property tests for Properties 7 and 8 (disabled pass-through, single-signal bypass)
    - **Property 7: Disabled ranking preserves arrival order** — for any Signal_Batch processed when `ranking.enabled=False`, the submission order is identical to the `arrival_order` field, with no reordering, no scoring, and no audit rows written
    - **Validates: Requirements 1.1, 1.5**
    - **Property 8: Single-signal bypass** — for any Signal_Batch containing exactly one non-flat signal, that signal is forwarded without computing a Composite_Score and without writing any `signal_rankings` audit rows
    - **Validates: Requirements 1.4**
    - _Requirements: Req 1.1, 1.4, 1.5_
    - **Files Modified**: `tests/unit/execution/test_ranking.py`
    - **Dependencies**: Tasks 8.1, 8.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_ranking.py -v -k "property_7 or property_8"`
    - **Estimated Complexity**: Medium

  - [x]* 8.5 Write property tests for Properties 17 and 18 (parameter override fallback, Tier 2 per-strategy ceiling)
    - **Property 17: Per-strategy parameter override fallback** — for any strategy with a `ranking_weights` or `ranking_lookback_periods` override containing a subset of the recognized keys, the missing keys resolve to the global config value, and the explicitly provided keys override the global values. Per-strategy lookback overrides respect bounds: each value ≥ 1 and ≤ 500. Invalid per-strategy overrides (non-finite, negative, unrecognised keys) are rejected with WARNING log and fall back to global (Req 3.9).
    - **Validates: Requirements 3.3, 3.4, 3.7, 3.8, 3.9**
    - **Property 18: Tier 2 per-strategy ceiling** — for any Tier 2 execution with `cross_strategy_enabled=true`, a single strategy's total submitted notional across all its accepted Tier 2 signals does not exceed that strategy's own `allocated` capital from `CapitalAllocator`, even if account-level capital remains
    - **Validates: Requirements 5.6**
    - Use Hypothesis: generate partial override dicts with random subsets of valid keys for P17; generate multi-strategy batches with varying capital allocations for P18
    - _Requirements: Req 3.3, 3.4, 3.7, 3.8, 3.9, 5.6_
    - **Files Modified**: `tests/unit/execution/test_ranking.py`
    - **Dependencies**: Tasks 8.1, 8.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_ranking.py -v -k "property_17 or property_18"`
    - **Estimated Complexity**: Medium

  - [x]* 8.6 Write unit tests for `RankingCycle`
    - Test Tier 1 capital estimation: 3 signals from same strategy, available capital fits only 2 → 2 submitted + 1 `capital_exhausted`
    - Test Tier 1 skip-and-continue: signal at rank 2 exceeds remaining capital, but signal at rank 3 fits (lower notional) → rank 3 submitted, rank 2 skipped
    - Test Tier 1 with `available <= 0` → all signals skipped with `capital_exhausted` (Req 4.10)
    - Test Tier 1 with `KeyError` from `CapitalAllocator` → CRITICAL log, all signals for that strategy skipped (Req 4.11)
    - Test Tier 1 with `KeyError` from `CapitalAllocator` fires HIGH-priority notification: verify mock `notifier.send_alert()` called with `severity="critical"` including `strategy_name` in the message (Req 4.11)
    - Test Tier 1 with `last_price` unavailable (0.0) → signal skipped as `price_unavailable` (Req 4.9)
    - Test Tier 2 strategy priority ordering: 3 strategies, 2 in priority list → listed strategies get first claim
    - Test Tier 2 per-strategy ceiling: strategy A's signals do NOT consume more than A's `allocated` capital even if account-level capital remains (design Property 18 / Req 5.6)
    - Test Tier 2 unlisted strategies appended alphabetically after all listed strategies (Req 5.4)
    - Test per-strategy weight override with partial keys (only `"momentum"` overridden) → others fall back to global
    - Test per-strategy weight override with invalid value (negative) → WARNING log + fallback to global (Req 3.9)
    - Test per-strategy weight override with unrecognised key → WARNING log + fallback to global (Req 3.9)
    - Test per-strategy lookback override with partial keys → others fall back to global
    - Test kill switch active at cycle start → zero submissions, CRITICAL log (EC-5)
    - Test empty batch (all signals flat) → no processing, no audit rows (EC-1)
    - Test single-signal batch → forwarded without scoring or audit (Req 1.4 / EC-2)
    - Test identical scores → deterministic `(strategy_name, symbol)` alphabetical tiebreaker (EC-3)
    - (Optional) Test NFR-1 timing budget: `RankingCycle.execute()` for 10 `BatchEntry` instances with 250-bar OHLCV arrays completes in under 10ms measured via `time.perf_counter_ns()`. Mark with `@pytest.mark.slow` if CI timing varies — serves as regression guard, not a hard gate.
    - _Requirements: Req 1.4, 3.3, 3.4, 3.7, 3.8, 3.9, 4.3, 4.5, 4.7, 4.9, 4.10, 4.11, 5.1, 5.3, 5.4, 5.6, EC-1 through EC-5_
    - **Files Modified**: `tests/unit/execution/test_ranking.py`
    - **Dependencies**: Tasks 8.1, 8.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_ranking.py -v -k "not property"`
    - **Estimated Complexity**: High

- [x] 9. Verify Layer 3
  - Ensure all tests pass: `ruff check src/execution/ranking.py` & `pytest tests/unit/execution/test_ranking.py -v` and verify 100% pass rate.

- [x] 10. Checkpoint — Core ranking logic complete
  - Ensure all tests pass, ask the user if questions arise.
  - `pytest tests/unit/core/test_ranking.py tests/unit/execution/test_ranking.py tests/unit/core/test_config.py -v`

- [x] 11. Layer 4 — `SignalRanker` async coordinator (`src/execution/ranking.py` continued)
  - [x] 11.1 Implement `SignalRanker` class public API in `src/execution/ranking.py`
    - Implement `SignalRanker.__init__(config, capital_allocator, execution_manager, kill_switch_event, shutdown_event=None, audit_db_path=None, notifier=None)` — store injected dependencies, initialise `_active_counts: dict[str, int]`, `_batches: dict[tuple[str, datetime], _SignalBatch]`, `_arrival_counter: int = 0`
    - Implement `set_active_count(timeframe, count)` — set expected strategy count for a timeframe (called by StrategyDispatcher during strategy activation/deactivation/isolation)
    - Implement `enqueue(entry)` — when `ranking.enabled=False`: pass-through directly to `execution_manager.submit_signal()`. When `ranking.enabled=True`: add to batch via `_get_or_create_batch()`, increment `received_count`, check if batch complete → trigger `_execute_ranking()`, then `await done_event` with timeout
    - Implement `notify_skip(timeframe, bar_close_time)` — when `ranking.enabled=False`: immediate return (no-op). When `ranking.enabled=True`: increment `received_count` on the batch, check completeness
    - Implement `rank_universe_orders(strategy_name, entries, bar_close_time)` — when `universe_ranking_enabled=False`: submit in original order. When `universe_ranking_enabled=True`: split into exit/entry groups, sort each by `abs(target_weight)` descending (symbol name ascending tiebreaker for equal weights), submit all exits first then entries with capital check (Req 6.1–6.5)
    - Timeout handling: `done_event.wait()` uses `asyncio.wait_for(timeout=...)` derived from timeframe's max computation budget × 2. Late arrivals after execution submitted individually as pass-through.
    - _Requirements: Req 1.1, 1.2, 1.4, 4.7, 4.8, 6.1–6.5, 7.1–7.7, 9.1–9.3, EC-7, EC-10_
    - **Files Modified**: `src/execution/ranking.py`
    - **Dependencies**: Task 8.2 must be complete
    - **Testing Criteria**: `ruff check src/execution/ranking.py`
    - **Estimated Complexity**: High

  - [x] 11.2 Implement `SignalRanker` audit persistence and batch lifecycle in `src/execution/ranking.py`
    - Implement `initialize_db()` — create `signal_rankings` table in `audit.sqlite` if not exists, using WAL journal mode. DDL per design: `id INTEGER PRIMARY KEY AUTOINCREMENT`, `ranking_cycle_id TEXT NOT NULL`, `bar_timestamp TEXT NOT NULL`, `timeframe TEXT NOT NULL`, `strategy_name TEXT NOT NULL`, `strategy_type TEXT NOT NULL`, `symbol TEXT NOT NULL`, `signal_direction INTEGER NOT NULL`, `raw_score REAL NOT NULL`, `rank_position INTEGER NOT NULL`, `outcome TEXT NOT NULL`, `estimated_notional REAL NOT NULL`, `available_capital REAL NOT NULL`, `tier INTEGER NOT NULL`, `created_at TEXT NOT NULL`. Create indexes: `idx_signal_rankings_cycle` on `(ranking_cycle_id)`, `idx_signal_rankings_strategy` on `(strategy_name, bar_timestamp)`. All SQL uses parameterized `?` placeholders.
    - Implement `_persist_audit(records)` — write all `RankedSignal` records in a single SQLite transaction. On failure: log WARNING with `[ORDER.MGMT]` domain tag and continue — audit failure must NOT block order flow (Req 8.4)
    - Implement `_get_audit_conn()` — open or reuse a WAL-mode connection to `audit.sqlite`
    - Implement `_get_or_create_batch(timeframe, bar_close_time)` — create `_SignalBatch` on first enqueue/skip for a given bar close, reuse if already exists
    - Implement `_execute_ranking(batch)` — guard against double execution via `batch.executed` flag. Instantiate `RankingCycle` with current snapshot, call `execute()`, iterate submission list calling `execution_manager.submit_signal()` for each (catch + log ERROR per signal, continue on failure). Check kill switch / shutdown event before each submission. Persist audit rows. Set `done_event`. Log cycle summary at INFO with `[ORDER.MGMT]`: cycle ID, batch size, accepted count, rejected count, total estimated notional (NFR-5). Log Tier 2 summary at INFO if enabled: strategies processed, signals accepted/rejected, total notional (Req 5.7).
    - _Requirements: Req 5.7, 8.1–8.4, NFR-5_
    - **Files Modified**: `src/execution/ranking.py`
    - **Dependencies**: Task 11.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/ranking.py`
    - **Estimated Complexity**: High

  - [x]* 11.3 Write property tests for Properties 9 and 10 (universe exit-before-entry, universe weight ranking)
    - **Property 9: Universe exit-before-entry ordering** — for any universe rebalance order set with `universe_ranking_enabled=True`, all exit orders (`is_exit=True`) appear before all entry orders in the submission sequence
    - **Validates: Requirements 6.3**
    - **Property 10: Universe absolute-weight ranking** — for any universe rebalance order set with `universe_ranking_enabled=True`, within each group (exits and entries separately), orders are sorted by `abs(target_weight)` descending
    - **Validates: Requirements 6.1**
    - Use Hypothesis: generate lists of `UniverseDeltaEntry` with random `is_exit`, `target_weight`, `symbol` values. Mock `ExecutionManager` to capture submission order.
    - _Requirements: Req 6.1, 6.3_
    - **Files Modified**: `tests/unit/execution/test_ranking.py`
    - **Dependencies**: Tasks 11.1, 11.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_ranking.py -v -k "property_9 or property_10"`
    - **Estimated Complexity**: Medium

  - [x]* 11.4 Write property tests for Properties 12 and 15 (audit completeness, kill switch abort)
    - **Property 12: Audit completeness** — for any RankingCycle with `ranking.enabled=True` and ≥ 2 signals in the batch, the number of `signal_rankings` audit rows written equals the number of signals in the batch — every signal gets exactly one row regardless of outcome
    - **Validates: Requirements 8.1, 8.2**
    - **Property 15: Kill switch aborts all submissions** — for any RankingCycle where the kill switch event is set (either before or during the cycle), zero signals are submitted to the execution manager after the flag is detected
    - **Validates: Requirements 4.7**
    - Use mock `ExecutionManager` and in-memory SQLite to inspect audit rows and submission calls.
    - _Requirements: Req 4.7, 8.1, 8.2_
    - **Files Modified**: `tests/unit/execution/test_ranking.py`
    - **Dependencies**: Tasks 11.1, 11.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_ranking.py -v -k "property_12 or property_15"`
    - **Estimated Complexity**: Medium

  - [x]* 11.5 Write unit tests for `SignalRanker`
    - Test batch coordination: 2 signals enqueued from different strategy tasks + 1 notify_skip → batch triggers when `received_count == expected_count`, done_event is set, both enqueue callers return
    - Test batch timeout: 1 of 3 expected strategies delayed → batch triggers on timeout with 2 entries, late arrival submitted as pass-through
    - Test `notify_skip` decrements batch counter correctly (no entry added, but received_count increments)
    - Test pass-through when `ranking.enabled=False`: `enqueue()` calls `submit_signal()` immediately, `notify_skip()` is a no-op
    - Test universe ranking disabled: `rank_universe_orders()` submits in original order
    - Test universe ranking enabled: exits before entries, weight-sorted within each group
    - Test universe ranking with equal weights: symbol name ascending tiebreaker (Req 6.1)
    - Test universe ranking capital exhaustion: skip remaining entry orders after capital depleted (Req 6.5)
    - Test audit DB write: verify rows inserted with correct column values matching `RankedSignal` fields
    - Test audit DB write failure: simulate SQLite error → WARNING log, signal submission proceeds (Req 8.4)
    - Test empty batch after exclusions → no ranking cycle, no audit rows (Req 7.7 / EC-1)
    - Test single-signal batch → forwarded without scoring or audit (Req 1.4 / EC-2)
    - Test concurrent bar close across timeframes: each batch processed independently (EC-7)
    - Test shutdown event during cycle: abort remaining submissions (EC-10)
    - Test dry-run mode: identical ranking behavior, audit rows written (Req 9.1, 9.2)
    - _Requirements: Req 1.1, 1.4, 4.7, 6.1–6.5, 7.1–7.7, 8.1–8.4, 9.1–9.3, EC-1, EC-2, EC-7, EC-10_
    - **Files Modified**: `tests/unit/execution/test_ranking.py`
    - **Dependencies**: Tasks 11.1, 11.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_ranking.py -v -k "test_signal_ranker"`
    - **Estimated Complexity**: High

- [x] 12. Verify Layer 4
  - Ensure all tests pass: `ruff check src/execution/ranking.py` & `pytest tests/unit/execution/test_ranking.py -v` and verify 100% pass rate.

- [x] 13. Checkpoint — Ranking engine complete
  - Ensure all tests pass, ask the user if questions arise.
  - `pytest tests/unit/core/test_ranking.py tests/unit/execution/test_ranking.py tests/unit/core/test_config.py -v`

- [x] 14. Layer 5 — Dispatcher integration (`src/execution/dispatcher.py` modifications)
  - [x] 14.1 Modify `StrategyDispatcher` to accept and use `SignalRanker`
    - Add `signal_ranker: SignalRanker | None = None` parameter to `StrategyDispatcher.__init__()`
    - Store as `self._signal_ranker`
    - Add `_next_arrival_order()` method returning a monotonically increasing counter per dispatch cycle
    - Modify `_dispatch_bar()` Step 16 (submission path): when `self._signal_ranker is not None`, construct a `BatchEntry` from validated `SignalOutput` + contract + last_price + bar_close_time + timeframe + pre-extracted OHLCV arrays (`df["close"].values`, `df["high"].values`, `df["low"].values`) + arrival_order + rebalance_id, then `await self._signal_ranker.enqueue(entry)`. When `self._signal_ranker is None`, call `submit_signal()` directly (existing behaviour)
    - Add `notify_skip()` calls to ALL 12 early-return paths in `_dispatch_bar()` when `self._signal_ranker is not None`. Each path calls `await self._signal_ranker.notify_skip(active.timeframe, bar_close_time)`. Exhaustive enumeration: Step 1 (state check — 2 returns), Step 2 (kill switch), Step 3 (warmup gating), Steps 4–7 (generate_signals timeout + unhandled exception — 2 returns triggering isolation), Steps 8–10 (budget disable + warn_skip — 2 returns), Step 11 (SignalOutput validation error), Step 12 (flat signal), Step 13 (kill switch re-check race guard), Step 14 (signal freshness rejection), Step 15 (no-fly zone rejection)
    - After strategy activation/deactivation/isolation, call `self._signal_ranker.set_active_count(timeframe, count)` where `count` is the number of active strategies for that timeframe
    - OHLCV arrays extracted from the dispatcher's rolling window DataFrame — bounded by `max(ranking.lookback_periods.values())` bars at minimum (the DataFrame already contains `min_warmup_bars + 50` bars per strategy, which exceeds any reasonable lookback)
    - _Requirements: Req 7.1–7.7_
    - **Files Modified**: `src/execution/dispatcher.py`
    - **Dependencies**: Tasks 11.1, 11.2 must be complete
    - **Testing Criteria**: `ruff check src/execution/dispatcher.py`
    - **Estimated Complexity**: High

  - [x]* 14.2 Write property test for Property 13 (Tier 2 strategy priority in end-to-end flow)
    - **Property 13: Tier 2 respects strategy priority order** — for any dispatch cycle with `cross_strategy_enabled=True` and multiple strategy groups producing signals, the submission order across strategy groups follows the `strategy_priority` list ordering — strategies listed earlier get first claim on account-level capital
    - **Validates: Requirements 5.1, 5.3**
    - Set up mock StrategyDispatcher with 3 strategies subscribed to the same timeframe, mock ExecutionManager to capture submission order. Configure `strategy_priority = ["strat_b", "strat_a"]`. Verify strat_b signals submitted before strat_a before strat_c (unlisted).
    - _Requirements: Req 5.1, 5.3_
    - **Files Modified**: `tests/unit/execution/test_dispatcher.py`
    - **Dependencies**: Task 14.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_dispatcher.py -v -k "property_13"`
    - **Estimated Complexity**: Medium

  - [x]* 14.3 Write integration tests for dispatcher + ranking
    - Test dispatcher with ranking enabled: 2 strategies produce non-flat signals for same bar close → both enqueued, batch triggers, signals submitted in score order via mock ExecutionManager
    - Test dispatcher with ranking disabled: signals submitted immediately in arrival order, no batch collection
    - Test dispatcher notifies skip on flat signal: strategy produces `signal=0` → `notify_skip()` called
    - Test dispatcher notifies skip on strategy failure (timeout/exception): `notify_skip()` called, remaining strategies still ranked and submitted
    - Test dispatcher `set_active_count` called on strategy activation
    - Test `_next_arrival_order()` produces monotonically increasing values across calls
    - _Requirements: Req 1.1, 7.1, 7.2, 7.4, 7.5, 7.6_
    - **Files Modified**: `tests/unit/execution/test_dispatcher.py`
    - **Dependencies**: Task 14.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_dispatcher.py -v -k "ranking"`
    - **Estimated Complexity**: Medium

- [x] 15. Verify Layer 5
  - Ensure all tests pass: `ruff check src/execution/dispatcher.py` & `pytest tests/unit/execution/test_dispatcher.py -v` and verify 100% pass rate.

- [x] 16. Layer 6 — Universe scheduler integration (`src/execution/universe_scheduler.py` modifications)
  - [x] 16.1 Modify `UniverseRebalanceScheduler` to route through `SignalRanker`
    - Add `signal_ranker: SignalRanker | None = None` parameter to `UniverseRebalanceScheduler.__init__()`
    - Store as `self._signal_ranker`
    - Modify `_submit_rebalance_orders()`: when `self._signal_ranker is not None`, construct `list[UniverseDeltaEntry]` from the prepared delta orders — `target_weight` is `abs(portfolio_target.positions.get(symbol, 0.0))`, `is_exit` is `True` when the delta reduces the position (action SELL with positive quantity or action BUY with negative quantity), include `bracket_policy` and `rebalance_id`. Call `await self._signal_ranker.rank_universe_orders(strategy_name, entries, bar_close_time)`. When `self._signal_ranker is None`, use existing sequential `submit_signal()` loop (unchanged).
    - _Requirements: Req 6.1–6.5_
    - **Files Modified**: `src/execution/universe_scheduler.py`
    - **Dependencies**: Tasks 11.1, 11.2 must be complete
    - **Testing Criteria**: `ruff check src/execution/universe_scheduler.py`
    - **Estimated Complexity**: Medium

  - [x]* 16.2 Write property test for Property 14 (unlisted strategies come last in Tier 2)
    - **Property 14: Unlisted strategies come last in Tier 2** — for any RankingCycle with `cross_strategy_enabled=True`, strategies NOT present in `strategy_priority` appear after all listed strategies in the submission order, in alphabetical order
    - **Validates: Requirements 5.4**
    - Set up a Tier 2 ranking cycle through SignalRanker with 4 strategies, 2 listed in priority, 2 unlisted. Verify listed strategies' signals are submitted before unlisted, and unlisted are in alphabetical order.
    - _Requirements: Req 5.4_
    - **Files Modified**: `tests/unit/execution/test_universe_scheduler.py`
    - **Dependencies**: Task 16.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_universe_scheduler.py -v -k "property_14"`
    - **Estimated Complexity**: Medium

  - [x]* 16.3 Write integration tests for universe scheduler + ranking
    - Test universe scheduler with ranking enabled: 5 delta orders (2 exits + 3 entries) → exits submitted first, then entries sorted by absolute target weight descending
    - Test universe scheduler with ranking disabled: delta orders submitted in original dict iteration order
    - Test universe scheduler with `signal_ranker=None`: existing sequential behaviour (no crash, no import)
    - _Requirements: Req 6.1–6.5_
    - **Files Modified**: `tests/unit/execution/test_universe_scheduler.py`
    - **Dependencies**: Task 16.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_universe_scheduler.py -v -k "ranking"`
    - **Estimated Complexity**: Medium

- [x] 17. Verify Layer 6
  - Ensure all tests pass: `ruff check src/execution/universe_scheduler.py` & `pytest tests/unit/execution/test_universe_scheduler.py -v` and verify 100% pass rate.

- [x] 18. Layer 7 — Public exports and `__all__` updates
  - [x] 18.1 Update `src/execution/__init__.py` with ranking exports, verify `src/core/ranking.py` `__all__`
    - Add `BatchEntry`, `RankedSignal`, `RankingCycle`, `SignalRanker`, `UniverseDeltaEntry` to `src/execution/__init__.py` `__all__` list (maintain alphabetical order). Add corresponding imports from `src.execution.ranking`.
    - Verify `src/core/ranking.py` `__all__` is already correct from Task 3.1 (contains `compute_composite_score`, `momentum_score`, `strength_score`, `vol_adj_return_score`). Scoring functions are imported directly via `from src.core.ranking import ...` by consumers — no re-export from `src/core/__init__.py` needed per `architecture.md` §9 (package init re-exports only names consumed cross-boundary via the package path; scoring functions are consumed via the module path).
    - _Requirements: Req 11.1, 11.2_
    - **Files Modified**: `src/execution/__init__.py`
    - **Dependencies**: Tasks 11.2, 3.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/__init__.py` & `pytest tests/unit/execution/test_init.py -v`
    - **Estimated Complexity**: Low

- [x] 19. Verify Layer 7
  - Ensure all tests pass: `ruff check src/core/ranking.py src/execution/__init__.py` & `pytest tests/unit/core/test_init.py tests/unit/execution/test_init.py -v` and verify 100% pass rate.

- [x] 20. Final checkpoint — Full test suite verification
  - Full test suite: `pytest tests/ -v --tb=short`
  - Ruff check: `ruff check src/core/ranking.py src/core/config.py src/execution/ranking.py src/execution/dispatcher.py src/execution/universe_scheduler.py src/execution/__init__.py`
  - Ruff format: `ruff format --check src/core/ranking.py src/execution/ranking.py`
  - Import-linter: `lint-imports` (verify `src/core/ranking.py` has no forbidden imports, no circular dependencies introduced)
  - Ensure all tests pass, ask the user if questions arise.

## Notes

- Tasks marked with `*` are optional and can be skipped for faster MVP
- Each task references specific requirements for traceability
- Checkpoints ensure incremental validation
- Property tests validate universal correctness properties from the design document
- Unit tests validate specific examples and edge cases
- All SQL in audit persistence uses parameterized `?` placeholders (no string interpolation)
- DataFrame passed to scoring functions is bounded by the dispatcher's rolling window depth (already `min_warmup_bars + 50` per strategy — exceeds any reasonable `ranking.lookback_periods` value)
- Batch collection introduces minor latency (all strategies must report before ranking proceeds) — this is within the computation budget for all timeframes ≥ 5 mins and documented as acceptable
- `to_execution_decimal()` from `src/core/precision.py` is the sole float→Decimal conversion point in the capital estimation chain — no direct `Decimal(str(value))` calls permitted in ranking code
- `signal_rankings` DDL includes two indexes: `idx_signal_rankings_cycle` on `(ranking_cycle_id)` and `idx_signal_rankings_strategy` on `(strategy_name, bar_timestamp)` for query performance
- Test file layout consolidates all execution-layer ranking tests into `tests/unit/execution/test_ranking.py` (not split into separate `test_ranking_audit.py` per the design's initial file layout suggestion). This follows the Monte Carlo and Walk-Forward pattern of one test file per source module. Dispatcher integration tests go in `tests/unit/execution/test_dispatcher.py` and universe scheduler integration tests in `tests/unit/execution/test_universe_scheduler.py`.

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1", "1.2"] },
    { "id": 1, "tasks": ["3.1", "6.1"] },
    { "id": 2, "tasks": ["3.2", "3.3", "3.4", "6.2"] },
    { "id": 3, "tasks": ["6.3", "6.4", "8.1"] },
    { "id": 4, "tasks": ["8.2"] },
    { "id": 5, "tasks": ["8.3", "8.4", "8.5", "8.6"] },
    { "id": 6, "tasks": ["11.1"] },
    { "id": 7, "tasks": ["11.2"] },
    { "id": 8, "tasks": ["11.3", "11.4", "11.5"] },
    { "id": 9, "tasks": ["14.1", "16.1"] },
    { "id": 10, "tasks": ["14.2", "14.3", "16.2", "16.3"] },
    { "id": 11, "tasks": ["18.1"] }
  ]
}
```
