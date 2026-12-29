# Implementation Plan: Monte Carlo Simulation (Feature 9.3)

## Overview

Leaf-first implementation of the Monte Carlo simulation feature. Layer 0 contains pure-leaf modules with no internal dependencies (error class, empty test file); Layer 1 builds Pydantic result models and the NaN-to-None validator; Layer 2 implements the core `MonteCarloSimulator` class (input validation, four resampling methods, equity reconstruction, metric computation, chunked iteration loop); Layer 3 adds persistence, chart generation, and Markdown report output; Layer 4 implements the `_regenerate_trade_data()` module-level helper for registry-based trade regeneration; Layer 5 provides CLI integration and public exports. Property-based tests (Hypothesis) validate the 12 correctness properties from the design document.

## Tasks

- [x] 1. Layer 0 — Leaf modules (no internal dependencies)
  - [x] 1.1 Add `MonteCarloError` to `src/core/errors.py`
    - Add `MonteCarloError(Exception)` with `message: str` field and `__init__(self, message: str)` constructor, following the exact pattern of `StressTestError`
    - Docstring: covers strategy not found in Registry DB, invalid strategy name, trade data regeneration failures, and general MC orchestration errors
    - Update the module-level `__all__` list to include `MonteCarloError` (maintain alphabetical order)
    - _Requirements: Req 16.2, 16.3, 16.4_
    - **Files Modified**: `src/core/errors.py`
    - **Dependencies**: None (leaf module)
    - **Testing Criteria**: `ruff check src/core/errors.py`
    - **Estimated Complexity**: Low

  - [x] 1.2 Create empty test file `tests/unit/backtest/test_monte_carlo.py`
    - Empty test module to establish test infrastructure for Monte Carlo simulation
    - Add module docstring: `"""Unit and property tests for Monte Carlo simulation (Feature 9.3)."""`
    - _Requirements: N/A (test infrastructure)_
    - **Files Modified**: `tests/unit/backtest/test_monte_carlo.py`
    - **Dependencies**: None (leaf module)
    - **Testing Criteria**: `python -c "import tests.unit.backtest.test_monte_carlo"`
    - **Estimated Complexity**: Low

- [x] 2. Verify Layer 0
  - Ensure all tests pass: `ruff check src/core/errors.py` and verify zero violations.

- [x] 3. Layer 1 — Pydantic result models and NaN validator
  - [x] 3.1 Create `src/backtest/monte_carlo.py` with module constants, `_nan_to_none()` helper, and `RuinProbability` model
    - Create `src/backtest/monte_carlo.py` module with module docstring
    - Define `__all__` exporting: `DrawdownDistribution`, `MonteCarloResult`, `MonteCarloSimulator`, `RuinProbability`
    - Define module-level constants: `_STRATEGY_NAME_PATTERN`, `_DOMAIN`, `_MC_METRICS_TRADE`, `_MC_METRICS_DAILY`, `_MAX_ITERATIONS`, `_MIN_ITERATIONS`, `_MIN_TRADES`, `_MIN_DAILY_EQUITY`, `_CHUNK_MEMORY_LIMIT`, `_MAX_SAMPLED_CURVES`, `_MAX_RUIN_THRESHOLDS`, `_DEFAULT_PERCENTILES`, `_DEFAULT_RUIN_THRESHOLDS`
    - Implement `_nan_to_none(v: object) -> object` — converts `float('nan')` and `float('inf')` to `None`
    - Implement `RuinProbability(BaseModel)` with `model_config = {"frozen": True}`: `threshold_pct: float = Field(gt=0.0, le=100.0)`, `probability: float = Field(ge=0.0, le=1.0)`
    - Set up `logger = logging.getLogger(__name__)` at module level
    - _Requirements: Req 8.5, 15.1, 15.3, NFR-5_
    - **Files Modified**: `src/backtest/monte_carlo.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/monte_carlo.py`
    - **Estimated Complexity**: Medium

  - [x] 3.2 Implement `DrawdownDistribution` model in `src/backtest/monte_carlo.py`
    - Implement `DrawdownDistribution(BaseModel)` with `model_config = {"frozen": True}`: 7 fields (`mean`, `std`, `median`, `iqr_low`, `iqr_high`, `min_dd`, `max_dd`) all typed `float | None = None`
    - Add `@field_validator` (mode `"before"`) on all 7 fields calling `_nan_to_none()`
    - _Requirements: Req 8.5, 15.1, 15.3_
    - **Files Modified**: `src/backtest/monte_carlo.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/monte_carlo.py`
    - **Estimated Complexity**: Low

  - [x] 3.3 Implement `MonteCarloResult` model in `src/backtest/monte_carlo.py`
    - Implement `MonteCarloResult(BaseModel)` with `model_config = {"frozen": True}` and all fields per the design: `run_id`, `strategy_name`, `method` (Literal), `equity_mode` (Literal), `input_mode` (Literal), `n_iterations`, `n_trades`, `initial_capital`, `percentiles_config`, `ruin_thresholds_config`, `percentile_results`, `ruin_probabilities`, `drawdown_distribution`, `original_metrics`, `summary_stats`, `chart_paths`, `report_path`, `persisted`, `duration_seconds`, `created_at`
    - Add `@field_validator("percentile_results", mode="before")` for float-key coercion from JSON string keys
    - Add `@field_validator("original_metrics", "summary_stats", mode="before")` for NaN-to-None in nested dicts
    - Do NOT use `model_config = {"strict": True}` — JSON round-trip requires float-key coercion
    - _Requirements: Req 15.1, 15.2, 15.3, 15.4_
    - **Files Modified**: `src/backtest/monte_carlo.py`
    - **Dependencies**: Task 3.2 must be complete
    - **Testing Criteria**: `ruff check src/backtest/monte_carlo.py`
    - **Estimated Complexity**: Medium

  - [x]* 3.4 Write property tests for Properties 10 and 11 (JSON round-trip, NaN conversion)
    - **Property 10: MonteCarloResult JSON round-trip** — for any valid `MonteCarloResult` instance, `MonteCarloResult.model_validate_json(result.model_dump_json())` produces an equal model
    - **Validates: Requirements 15.4**
    - **Property 11: NaN-to-None conversion in DrawdownDistribution** — for any `DrawdownDistribution` constructed with `float('nan')` or `float('inf')` values, all 7 numeric fields are `None`
    - **Validates: Requirements 15.3**
    - Use Hypothesis strategies for generating random valid model instances
    - _Requirements: Req 15.3, 15.4_
    - **Files Modified**: `tests/unit/backtest/test_monte_carlo.py`
    - **Dependencies**: Tasks 3.2, 3.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_monte_carlo.py -v -k "property_10 or property_11"`
    - **Estimated Complexity**: Medium

  - [x]* 3.5 Write unit tests for model construction, validation, and frozen immutability
    - Test `RuinProbability` valid construction, invalid threshold (≤0, >100), invalid probability (<0, >1)
    - Test `DrawdownDistribution` NaN/Inf → None for each field, valid floats pass through
    - Test `MonteCarloResult` valid construction with all required fields
    - Test `MonteCarloResult` frozen (mutation raises error)
    - Test `MonteCarloResult` float-key coercion: string dict keys from JSON deserialized to float
    - Test `MonteCarloResult` strategy_name pattern validation rejects invalid names
    - Test `MonteCarloResult` method Literal constraint rejects invalid method strings
    - _Requirements: Req 15.1, 15.2, 15.3_
    - **Files Modified**: `tests/unit/backtest/test_monte_carlo.py`
    - **Dependencies**: Tasks 3.1, 3.2, 3.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_monte_carlo.py -v -k "not property"`
    - **Estimated Complexity**: Medium

- [x] 4. Verify Layer 1
  - Ensure all tests pass: `ruff check src/backtest/monte_carlo.py` & `pytest tests/unit/backtest/test_monte_carlo.py -v` and verify 100% pass rate.

- [x] 5. Checkpoint — Models and NaN validator complete
  - Ensure all tests pass, ask the user if questions arise.
  - `pytest tests/unit/backtest/test_monte_carlo.py -v`

- [x] 6. Layer 2 — Core simulation engine (MonteCarloSimulator)
  - [x] 6.1 Implement `MonteCarloSimulator.__init__()` and `_validate_inputs()` in `src/backtest/monte_carlo.py`
    - Constructor accepts: `registry_db_path: Path | None = None`, `output_dir: Path | None = None`
    - Store both as instance attributes for later use by persistence, charts, and report
    - Implement `_validate_inputs(trade_pnls, trade_records, daily_equity, equity_mode, n_iterations, initial_capital, percentiles, ruin_thresholds_pct, block_size)` returning `tuple[NDArray, str, NDArray | None]` — `(data_pool, input_mode, return_pcts)`
    - Validation sequence per design: input priority (trade > daily_equity), both arrays length match, PnL consistency within 1e-10, extract PnL from trade_records if only records provided, validate TRADE_RECORD_DTYPE, minimum trade count ≥ 5, non-finite value check, daily equity minimum ≥ 6, multiplicative prerequisites (trade_records with finite return_pct, no return_pct ≤ -1.0), initial_capital positive finite, daily_equity[0] positive finite, all-empty check last
    - Log WARNING when both trade data and daily_equity provided (trade mode takes priority per Req 1 AC 11)
    - Log WARNING on PnL mismatch between trade_pnls and trade_records["pnl"] (prefer trade_records per Req 1 AC 2)
    - _Requirements: Req 1.1–1.17, 6.1, 6.4–6.6, 9.1, 14.4_
    - **Files Modified**: `src/backtest/monte_carlo.py`
    - **Dependencies**: Task 3.3 must be complete
    - **Testing Criteria**: `ruff check src/backtest/monte_carlo.py`
    - **Estimated Complexity**: High

  - [x] 6.2 Implement four resampling methods in `src/backtest/monte_carlo.py`
    - Implement `_resample_permutation(data, rng)` — uniform random permutation without replacement via `rng.permutation(data)`, does NOT mutate original
    - Implement `_resample_bootstrap(data, rng)` — sampling with replacement via `rng.choice(data, size=len(data), replace=True)`
    - Implement `_resample_block_bootstrap(data, rng, block_size)` — circular block extraction, concatenate until length matches original, truncate final block. Clamp block_size to trade count with WARNING if it exceeds
    - Implement `_resample_parametric(data, rng, distribution)` — fit normal (np.mean/np.std(ddof=1)) or student_t (lazy import `scipy.stats.t.fit()`), sample N values. Handle zero-variance with WARNING (all samples = constant). Raise ImportError with install hint if scipy unavailable for student_t. Raise ValueError if distribution not in {"normal", "student_t"}
    - _Requirements: Req 2.1–2.4, 3.1–3.5, 4.1–4.4, 5.1–5.6_
    - **Files Modified**: `src/backtest/monte_carlo.py`
    - **Dependencies**: Task 6.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/monte_carlo.py`
    - **Estimated Complexity**: High

  - [x] 6.3 Implement equity reconstruction and metric computation in `src/backtest/monte_carlo.py`
    - Implement `_reconstruct_equity(shuffled, initial_capital, equity_mode)` → `NDArray` of length `len(shuffled) + 1`. Additive: `initial_capital + np.cumsum(shuffled)`. Multiplicative: `initial_capital * np.cumprod(1 + shuffled)`. Raise ValueError for invalid equity_mode
    - Implement `_compute_iteration_metrics(equity, pnls, bars_per_year, input_mode)` → `dict[str, float]` — calls 8 (trade mode) or 5 (daily equity mode) metric functions directly from `METRIC_REGISTRY` (NOT `MetricsCalculator.compute_all()`). Includes `_annualize_metric()` helper for bar-size-aware Sharpe/Sortino/Calmar computation
    - Implement `_compute_max_drawdown_from_peak(equity)` → `float` (percentage 0–100+) — single-pass running-peak computation using `np.maximum.accumulate()`. Handle zero-peak edge case (treat as 0.0% drawdown)
    - _Requirements: Req 6.2, 6.3, 6.7, 7.3, 8.3, 9.5, NFR-8_
    - **Files Modified**: `src/backtest/monte_carlo.py`
    - **Dependencies**: Task 6.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/monte_carlo.py`
    - **Estimated Complexity**: High

  - [x] 6.4 Implement main `run()` orchestration loop with chunked mode in `src/backtest/monte_carlo.py`
    - Implement `run()` method with full parameter list per design: `trade_pnls`, `trade_records`, `daily_equity`, `method`, `n_iterations`, `equity_mode`, `initial_capital`, `percentiles`, `ruin_thresholds_pct`, `block_size`, `distribution`, `random_seed`, `bar_size`, `strategy_name`, `show_best_worst`, `curve_sample_method`
    - Call `_validate_inputs()` first, then compute `bars_per_year` from `bar_size` via `BAR_SIZE_MINUTES`
    - Construct RNG: `np.random.default_rng(random_seed)` for deterministic seeding
    - Compute original baseline metrics via `MetricsCalculator.compute_all()` (single call for the original data)
    - Reconstruct original equity curve for fan chart overlay
    - Determine chunked vs non-chunked mode: if `n_iterations × (n_data_points + 1) × 8 > _CHUNK_MEMORY_LIMIT`, activate chunked processing with chunk_size per design formula. Log INFO when chunked mode activates
    - Main iteration loop: for each iteration (or chunk), resample data via selected method, reconstruct equity, compute per-iteration metrics via `_compute_iteration_metrics()` (NOT `MetricsCalculator.compute_all()`), compute per-iteration max drawdown, store metric values in pre-allocated 1-D arrays
    - Implement curve sampling: `_sample_curves_stride()` (default) and `_sample_curves_reservoir()` for selecting equity curves for fan chart rendering when in chunked mode
    - Log WARNING for timing estimate when `n_iterations > 50000` (first 10 iterations as benchmark)
    - Abort if >10% of iterations fail MetricsCalculator with RuntimeError per Req 9 AC 6
    - _Requirements: Req 9.1–9.6, 14.1–14.3, NFR-1, NFR-2, NFR-6, NFR-7_
    - **Files Modified**: `src/backtest/monte_carlo.py`
    - **Dependencies**: Tasks 6.2, 6.3 must be complete
    - **Testing Criteria**: `ruff check src/backtest/monte_carlo.py`
    - **Estimated Complexity**: High

  - [x] 6.5 Implement aggregation methods: percentiles, ruin probabilities, drawdown distribution, summary stats
    - Implement percentile computation: `np.percentile()` across per-iteration metric arrays for each configured percentile. Validate percentiles in (0, 100) exclusive and non-empty. Log WARNING if iteration count is low relative to extreme percentiles per Req 7 AC 6
    - Implement ruin probability computation: for each threshold, count iterations where max drawdown ≥ threshold, divide by n_iterations. Validate thresholds ≤ 100 and > 0, max 100 entries
    - Implement drawdown distribution computation: mean, std, median, IQR (25th/75th percentile), min, max of per-iteration max drawdown values. Build `DrawdownDistribution` model
    - Implement summary stats: mean and std across all iterations for each metric and for final equity value
    - Implement best/worst curve identification: sort iterations by final equity, select top-N and bottom-N. Clamp `show_best_worst` to `n_iterations / 2` with WARNING if exceeded
    - Build `MonteCarloResult` model, set `persisted=False` initially
    - _Requirements: Req 7.1–7.6, 8.1–8.5, 11.2, 17.1_
    - **Files Modified**: `src/backtest/monte_carlo.py`
    - **Dependencies**: Task 6.4 must be complete
    - **Testing Criteria**: `ruff check src/backtest/monte_carlo.py`
    - **Estimated Complexity**: High

  - [x]* 6.6 Write property tests for Properties 1–9 and 12 (core simulation invariants)
    - **Property 1: Permutation preserves exact trade values** — for any 1-D float64 array and any seed, sorted permuted array equals sorted original
    - **Validates: Requirements 2.1, 2.4**
    - **Property 2: Deterministic seeding produces identical results** — for any valid inputs and fixed seed, two `run()` calls produce equal `percentile_results`, `ruin_probabilities`, and `summary_stats`
    - **Validates: Requirements 2.2, 3.2, NFR-6**
    - **Property 3: Bootstrap produces valid resampled sequences** — length equals original, every element exists in original
    - **Validates: Requirements 3.1, 3.5**
    - **Property 4: Block bootstrap produces correct-length sequences with valid elements** — length equals exactly `n_trades`, every element exists in original
    - **Validates: Requirements 4.1, 4.3, 4.4**
    - **Property 5: Additive equity reconstruction identity** — `equity[i+1] == initial_capital + sum(pnls[0:i+1])`
    - **Validates: Requirements 6.2, 6.7**
    - **Property 6: Multiplicative equity reconstruction identity** — `equity[i+1] == initial_capital * product(1 + returns[0:i+1])`
    - **Validates: Requirements 6.3, 6.7**
    - **Property 7: 50th percentile equals median** — 50th percentile value equals `np.median()` within 1e-10
    - **Validates: Requirements 7.1, 7.3**
    - **Property 8: Ruin probability correctness for all-positive trades** — ruin probability is exactly 0.0 for every threshold
    - **Validates: Requirements 8.3, 8.4**
    - **Property 9: Daily equity mode excludes trade-level metrics** — `percentile_results` does not contain `win_rate`, `profit_factor`, or `num_trades`
    - **Validates: Requirements 1.15, 7.3**
    - **Property 12: Non-finite PnL values are rejected** — `run()` raises `ValueError` for arrays containing NaN or ±Inf
    - **Validates: Requirements 1.8, 1.13**
    - Use Hypothesis `st.floats()`, `st.integers()`, `st.lists()` for generating random trade arrays and seeds
    - Minimum 100 examples per property via `@settings(max_examples=100)`
    - _Requirements: Req 1.8, 1.13, 1.15, 2.1–2.4, 3.1–3.5, 4.1–4.4, 6.2–6.7, 7.1–7.3, 8.3–8.4, NFR-6_
    - **Files Modified**: `tests/unit/backtest/test_monte_carlo.py`
    - **Dependencies**: Tasks 6.1–6.5 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_monte_carlo.py -v -k "property_1 or property_2 or property_3 or property_4 or property_5 or property_6 or property_7 or property_8 or property_9 or property_12"`
    - **Estimated Complexity**: High

  - [x]* 6.7 Write unit tests for input validation and edge cases (E1–E19)
    - Test both inputs None → ValueError (E1, Req 1 AC 4/16)
    - Test 4 trades → ValueError, 5 trades → success (Req 1 AC 5)
    - Test daily_equity length 5 → ValueError, length 6 → success (Req 1 AC 12)
    - Test non-finite values in trade_pnls → ValueError with count (Req 1 AC 8)
    - Test non-finite values in daily_equity → ValueError with count (Req 1 AC 13)
    - Test TRADE_RECORD_DTYPE mismatch → TypeError (Req 1 AC 6)
    - Test PnL length mismatch between trade_pnls and trade_records → ValueError (Req 1 AC 2)
    - Test both trade data and daily_equity provided → trade mode with WARNING (Req 1 AC 11)
    - Test multiplicative without trade_records → ValueError (Req 6 AC 4)
    - Test return_pct ≤ -1.0 → ValueError (Req 6 AC 6)
    - Test daily_equity multiplicative with non-positive values → ValueError (Req 1 AC 14)
    - Test daily_equity multiplicative with pct_change ≤ -1.0 → ValueError (Req 6 AC 8)
    - Test initial_capital not positive finite → ValueError (Req 6 AC 5)
    - Test daily_equity[0] = 0 → ValueError (E21, Req 1 AC 17)
    - Test n_iterations outside [10, 1M] → ValueError (Req 9 AC 1)
    - Test invalid method string → ValueError
    - Test invalid equity_mode string → ValueError (Req 6 AC 1)
    - Test percentiles outside (0, 100) → ValueError (Req 7 AC 2)
    - Test empty percentiles list → ValueError (Req 7 AC 2)
    - Test ruin thresholds ≤ 0 or > 100 → ValueError (Req 8 AC 2)
    - Test ruin thresholds > 100 entries → ValueError (E14)
    - Test block_size < 2 → ValueError (Req 4 AC 2)
    - Test block_size > n_trades → clamp with WARNING (E6)
    - Test invalid distribution string → ValueError (Req 5 AC 4)
    - Test all identical PnL (zero variance) → collapsed CI (E1)
    - Test show_best_worst > n_iterations/2 → clamp with WARNING (E19)
    - Test all positive trades → ruin probability = 0.0 (AC-4)
    - Test all negative trades → monotonically decreasing equity (E5)
    - Test exactly 5 trades with many iterations → produces results (E3)
    - _Requirements: Req 1.1–1.17, 4.2, 5.4, 6.1–6.8, 7.2, 8.2, 9.1, 11.2_
    - **Files Modified**: `tests/unit/backtest/test_monte_carlo.py`
    - **Dependencies**: Tasks 6.1–6.5 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_monte_carlo.py -v -k "not property"`
    - **Estimated Complexity**: High

  - [x]* 6.8 Write unit tests for resampling methods and equity reconstruction
    - Test permutation preserves all values (sorted equality)
    - Test permutation does not mutate original array
    - Test bootstrap produces array of correct length with all elements from original
    - Test bootstrap can produce duplicate elements (statistical check with fixed seed)
    - Test block_bootstrap with block_size=2 produces correct length
    - Test block_bootstrap circular wrapping (start index near end of array)
    - Test parametric normal produces correct-length array with mean/std close to original
    - Test parametric student_t with mocked scipy (verify lazy import)
    - Test parametric with scipy unavailable → ImportError with install hint (E12)
    - Test additive equity reconstruction: verify cumsum identity at each index
    - Test multiplicative equity reconstruction: verify cumprod identity at each index
    - Test equity curve length = data_length + 1 (includes initial capital point)
    - Test annualization with different bar sizes (5 mins vs 1 day)
    - Test per-iteration max drawdown computation against known equity curve
    - Test bootstrap method is default when method not specified (AC-17)
    - Test reservoir sampling (`curve_sample_method="reservoir"`) retains exactly `_MAX_SAMPLED_CURVES` curves when iteration count exceeds the cap, and retains all curves when below the cap
    - _Requirements: Req 2.1–2.4, 3.1–3.5, 4.1–4.4, 5.1–5.6, 6.2–6.3, 6.7, 7.3, 8.3, NFR-8_
    - **Files Modified**: `tests/unit/backtest/test_monte_carlo.py`
    - **Dependencies**: Tasks 6.2, 6.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_monte_carlo.py -v -k "test_resample or test_equity or test_annualize or test_drawdown"`
    - **Estimated Complexity**: High

- [x] 7. Verify Layer 2
  - Ensure all tests pass: `ruff check src/backtest/monte_carlo.py` & `pytest tests/unit/backtest/test_monte_carlo.py -v` and verify 100% pass rate.

- [x] 8. Checkpoint — Core simulation engine complete
  - Ensure all tests pass, ask the user if questions arise.
  - `pytest tests/unit/backtest/test_monte_carlo.py -v`

- [x] 9. Layer 3 — Persistence, chart generation, report output
  - [x] 9.1 Implement `_persist_result()` method in `src/backtest/monte_carlo.py`
    - Create `monte_carlo_results` table via `CREATE TABLE IF NOT EXISTS` with schema per design: `run_id` (TEXT PRIMARY KEY), `strategy_name`, `method`, `equity_mode`, `input_mode`, `n_iterations`, `n_trades`, `initial_capital`, `percentile_config`, `ruin_thresholds_config`, `percentile_results`, `ruin_probabilities`, `drawdown_distribution`, `original_metrics`, `summary_stats`, `bar_size`, `created_at`. Plus index on `strategy_name`
    - Create index: `CREATE INDEX IF NOT EXISTS idx_mc_strategy ON monte_carlo_results(strategy_name)`
    - INSERT result within a single SQLite transaction using `with conn:` context manager
    - ALL dynamic values use `?` parameterized queries — no string formatting
    - JSON columns serialized via `json.dumps()`
    - On success: set `persisted=True` on the result model and return
    - On `sqlite3.Error`: log ERROR with `_DOMAIN`, set `persisted=False`, return without raising
    - Close connection in `finally` block
    - _Requirements: Req 10.1–10.6_
    - **Files Modified**: `src/backtest/monte_carlo.py`
    - **Dependencies**: Task 6.5 must be complete
    - **Testing Criteria**: `ruff check src/backtest/monte_carlo.py`
    - **Estimated Complexity**: Medium

  - [x] 9.2 Implement `_generate_charts()` method in `src/backtest/monte_carlo.py`
    - Lazy import `plotly.graph_objects` and `plotly.io` inside method body
    - Generate equity fan chart with 6 layers (back to front): (1) semi-transparent individual iteration curves (opacity ≤ 0.05, width ≤ 1px, capped at 200), (2) percentile band shaded fills between symmetric pairs (5th/95th, 25th/75th), (3) 50th percentile median line, (4) best N curves (green, opacity ≥ 0.6, width ≥ 1.5px, labelled "Best N"), (5) worst N curves (red, opacity ≥ 0.6, width ≥ 1.5px, labelled "Worst N"), (6) original curve (solid, opacity ≥ 0.9, width ≥ 2px, distinct colour, labelled "Original")
    - Generate drawdown distribution histogram with vertical lines for each ruin threshold
    - Save to `research/reports/{strategy_name}/monte_carlo/` — create directories with `mkdir(parents=True, exist_ok=True)`
    - Filenames: `mc_equity_fan_{strategy_name}.html`, `mc_equity_fan_{strategy_name}.png`, `mc_drawdown_dist_{strategy_name}.html`, `mc_drawdown_dist_{strategy_name}.png`
    - PNG via `write_image()` at 1200×700 pixels
    - Do NOT call `fig.show()`
    - If plotly unavailable → log WARNING, skip all charts
    - If `write_image()` fails (kaleido) → log WARNING, skip PNG only, HTML still attempted
    - If `show_best_worst=0` → skip best/worst curve overlay
    - When `n_iterations > 200` for line display, sample 200 uniformly
    - Return list of generated file paths (relative to output_dir)
    - _Requirements: Req 11.1–11.8, 17.3, NFR-4_
    - **Files Modified**: `src/backtest/monte_carlo.py`
    - **Dependencies**: Task 6.5 must be complete
    - **Testing Criteria**: `ruff check src/backtest/monte_carlo.py`
    - **Estimated Complexity**: High

  - [x] 9.3 Implement `_generate_report()` method in `src/backtest/monte_carlo.py`
    - Generate UTF-8 encoded Markdown file at `research/reports/{strategy_name}/monte_carlo/monte_carlo_report.md`
    - Headings start at H3 (`###`), max H5
    - Sections in order: (a) simulation config summary, (b) confidence interval table with "Original Backtest" column first, then percentile columns, (c) risk-of-ruin table, (d) drawdown distribution stats table, (e) PNG chart image links using bare filenames
    - Formatting: ratios to 4 decimal places, percentages to 2 decimals with `%`, monetary values to 2 decimals, NaN → "N/A"
    - Standard CommonMark only — no CSS, no JS, no HTML tags, no base64
    - When in daily equity mode: exclude win_rate, profit_factor rows from confidence interval table
    - When PNG unavailable: omit image links, add note "Chart images unavailable (headless renderer not installed)."
    - Overwrite any existing file at the path
    - Do NOT import from `src/backtest/reporting.py`
    - _Requirements: Req 12.1–12.8, 17.1–17.2_
    - **Files Modified**: `src/backtest/monte_carlo.py`
    - **Dependencies**: Task 9.2 must be complete (chart_paths needed for image links)
    - **Testing Criteria**: `ruff check src/backtest/monte_carlo.py`
    - **Estimated Complexity**: Medium

  - [x] 9.4 Wire persistence, charts, and report into the `run()` method tail
    - After aggregation and `MonteCarloResult` construction: call `_persist_result()` if `registry_db_path` is not None, call `_generate_charts()` if `output_dir` is not None, call `_generate_report()` if `output_dir` is not None
    - Update `chart_paths` and `report_path` on the result model
    - Log INFO at simulation completion with total wall-clock time and iterations completed
    - Return `MonteCarloResult`
    - _Requirements: Req 14.2–14.4_
    - **Files Modified**: `src/backtest/monte_carlo.py`
    - **Dependencies**: Tasks 9.1, 9.2, 9.3 must be complete
    - **Testing Criteria**: `ruff check src/backtest/monte_carlo.py`
    - **Estimated Complexity**: Medium

  - [x]* 9.5 Write unit tests for persistence
    - Test successful INSERT with in-memory SQLite → verify row exists with correct fields
    - Test parameterized SQL: inspect all SQL strings for `?` placeholders (AC-18)
    - Test read-only DB path → persisted=False, no exception raised (E11, AC-9)
    - Test table creation idempotent (call twice)
    - Test JSON serialization of all TEXT columns
    - _Requirements: Req 10.1–10.6_
    - **Files Modified**: `tests/unit/backtest/test_monte_carlo.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_monte_carlo.py -v -k "test_persist"`
    - **Estimated Complexity**: Medium

  - [x]* 9.6 Write unit tests for chart generation and report generation
    - Test chart generation with mock plotly unavailable → empty chart_paths, WARNING logged (E10, AC-8)
    - Test chart generation with mock write_image failure → PNG skipped, HTML attempted
    - Test show_best_worst=0 → no best/worst overlay traces
    - Test report generation produces valid Markdown with correct headings (H3–H5)
    - Test report formatting: NaN → "N/A", ratios to 4 decimals, percentages to 2 decimals with %
    - Test daily equity mode report excludes win_rate and profit_factor rows
    - Test report when PNG unavailable contains "Chart images unavailable" note
    - Test report overwrite (call twice, second overwrites first)
    - _Requirements: Req 11.1–11.8, 12.1–12.8_
    - **Files Modified**: `tests/unit/backtest/test_monte_carlo.py`
    - **Dependencies**: Tasks 9.2, 9.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_monte_carlo.py -v -k "test_chart or test_report"`
    - **Estimated Complexity**: Medium

- [x] 10. Verify Layer 3
  - Ensure all tests pass: `ruff check src/backtest/monte_carlo.py` & `pytest tests/unit/backtest/test_monte_carlo.py -v` and verify 100% pass rate.

- [x] 11. Checkpoint — Persistence, charts, and report complete
  - Ensure all tests pass, ask the user if questions arise.
  - `pytest tests/unit/backtest/test_monte_carlo.py -v`

- [x] 12. Layer 4 — Trade data regeneration helper
  - [x] 12.1 Implement `_regenerate_trade_data()` module-level function in `src/backtest/monte_carlo.py`
    - Module-level function (NOT a method on `MonteCarloSimulator`) — the simulator class has zero knowledge of registries, ParquetStore, or VectorbtAdapter
    - Accept: `strategy_name: str`, `system_config: SystemConfig`, `parquet_store: ParquetStore`, `registry_db_path: Path`, `implementations_dir: Path = Path("src/strategy/implementations")`
    - Return: `tuple[NDArray[np.float64], NDArray[np.float64] | None, NDArray[np.float64] | None, str]` — `(equity_curve, trade_pnls, trade_records, bar_size)`
    - Validate strategy_name against `_STRATEGY_NAME_PATTERN` BEFORE any DB query — raise `MonteCarloError` if invalid
    - Open SQLite connection, query `strategies` table for `optimized_parameters`, `metrics_json`, `source_hash`
    - If not found → raise `MonteCarloError` listing available strategy names
    - Parse `optimized_parameters` JSON → parameter dict
    - Extract `bar_size` from `metrics_json` (fallback `"5 mins"` with WARNING per Req 16 AC 5)
    - Resolve strategy class: `load_strategy_class()` from `src/strategy/validation_gate`
    - Load price data from `ParquetStore.read()`
    - Execute single-pass backtest via `VectorbtAdapter.execute_vectorized()`
    - If zero trades → raise `MonteCarloError` with remediation hint (Req 16 AC 4)
    - Close connection in `finally` block
    - Follow the same pattern as `StressTestRunner._load_strategy_params()` + `_execute_simulation()`
    - _Requirements: Req 16.1–16.6_
    - **Files Modified**: `src/backtest/monte_carlo.py`
    - **Dependencies**: Task 6.5 must be complete
    - **Testing Criteria**: `ruff check src/backtest/monte_carlo.py`
    - **Estimated Complexity**: High

  - [x]* 12.2 Write unit tests for trade data regeneration
    - Test strategy name validation rejects invalid patterns before DB access (E13, AC-13)
    - Test strategy not found in registry → MonteCarloError with available names (Req 16 AC 3)
    - Test zero trades after backtest → MonteCarloError (Req 16 AC 4)
    - Test bar_size extracted from metrics_json correctly
    - Test bar_size fallback to "5 mins" with WARNING when absent from metrics_json (Req 16 AC 5)
    - Test valid strategy → returns (equity, trade_pnls, trade_records, bar_size) tuple
    - _Requirements: Req 16.1–16.6_
    - **Files Modified**: `tests/unit/backtest/test_monte_carlo.py`
    - **Dependencies**: Task 12.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_monte_carlo.py -v -k "test_regenerate"`
    - **Estimated Complexity**: Medium

- [x] 13. Verify Layer 4
  - Ensure all tests pass: `ruff check src/backtest/monte_carlo.py` & `pytest tests/unit/backtest/test_monte_carlo.py -v` and verify 100% pass rate.

- [x] 14. Layer 5 — CLI integration and public exports
  - [x] 14.1 Add `_cmd_monte_carlo()` handler and parser entries to `src/cli/research/commands.py`
    - Add `monte-carlo` subparser with arguments per Req 13: `--strategy` (required), `--method` (default "bootstrap"), `--n-iterations` (default 1000), `--initial-capital` (default 100000.0), `--equity-mode` (default "additive"), `--percentiles` (default "5,25,50,75,95"), `--ruin-thresholds` (default "25,50,75"), `--block-size` (default 10), `--distribution` (default "normal"), `--seed` (optional), `--bar-size` (optional), `--daily-equity-file` (optional), `--show-best-worst` (default 5)
    - Validate `--strategy` against `^[a-z][a-z0-9_]{0,63}$` BEFORE any DB query — exit code 1 if invalid
    - Validate `--method` in {"bootstrap", "permutation", "block_bootstrap", "parametric"} — exit code 1 if invalid
    - Validate `--equity-mode` in {"additive", "multiplicative"} — exit code 1 if invalid
    - Validate `--distribution` in {"normal", "student_t"} — exit code 1 if invalid
    - Validate `--bar-size` (if provided) in `VALID_BAR_SIZES` — exit code 1 with valid options if invalid
    - Validate numeric ranges: `--n-iterations` in [10, 1000000], `--initial-capital` in (0, 999999999.99], `--block-size` ≥ 2, `--seed` in [0, 4294967295], each `--percentiles` value in (0, 100) max 20 entries, each `--ruin-thresholds` value in (0, 100) max 20 entries — exit code 1 with error if invalid
    - When `--daily-equity-file` provided: validate file exists and readable, file size ≤ 100 MB, parse one float per line (no header), reject non-parseable lines with line number, create 1-D float64 ndarray. Trade data loading from registry skipped. `--strategy` still required for naming but does not need to exist in Registry DB
    - When `--daily-equity-file` NOT provided: call `_regenerate_trade_data()` to load trade data from registry
    - Construct `MonteCarloSimulator` with `registry_db_path` and `output_dir`
    - Call `simulator.run()` with all parsed parameters
    - On success: log INFO summary (method, iterations, median/5th/95th total return and max drawdown, ruin probabilities, output dir) with `_DOMAIN`, exit code 0
    - On `MonteCarloError` or `ValueError` or `TypeError`: log ERROR with context, exit code 1
    - On `ImportError` (scipy): log ERROR with install hint, exit code 1
    - Wire handler into dispatcher in `main()` function
    - _Requirements: Req 13.1–13.10_
    - **Files Modified**: `src/cli/research/commands.py`
    - **Dependencies**: Tasks 9.4, 12.1 must be complete
    - **Testing Criteria**: `ruff check src/cli/research/commands.py`
    - **Estimated Complexity**: High

  - [x] 14.2 Update `src/backtest/__init__.py` with new public exports
    - Add imports from `src.backtest.monte_carlo`: `DrawdownDistribution`, `MonteCarloResult`, `MonteCarloSimulator`, `RuinProbability`
    - Add all four names to `__all__` list (maintain alphabetical order)
    - _Requirements: Req 14.5_
    - **Files Modified**: `src/backtest/__init__.py`
    - **Dependencies**: Task 9.4 must be complete
    - **Testing Criteria**: `python -c "from src.backtest import __all__; assert __all__ == sorted(__all__); from src.backtest import MonteCarloSimulator, MonteCarloResult, RuinProbability, DrawdownDistribution"`
    - **Estimated Complexity**: Low

  - [x]* 14.3 Write CLI unit tests
    - Test missing `--strategy` → argparse usage error, exit code 2 (Req 13 AC 3)
    - Test invalid strategy name pattern → exit code 1 (Req 13 AC 5)
    - Test invalid `--method` → exit code 1 with valid options (Req 13 AC 6)
    - Test invalid `--equity-mode` → exit code 1 (Req 13 AC 6)
    - Test invalid `--distribution` → exit code 1 (Req 13 AC 6)
    - Test invalid `--bar-size` → exit code 1 with valid options (Req 13 AC 7)
    - Test `--n-iterations` outside range → exit code 1 (Req 13 AC 8)
    - Test `--initial-capital` ≤ 0 → exit code 1 (Req 13 AC 8)
    - Test `--percentiles` value outside (0, 100) or >20 entries → exit code 1 (Req 13 AC 8)
    - Test `--ruin-thresholds` value outside (0, 100) or >20 entries → exit code 1 (Req 13 AC 8)
    - Test `--block-size` < 2 → exit code 1 (Req 13 AC 8)
    - Test `--seed` outside [0, 4294967295] → exit code 1 (Req 13 AC 8)
    - Test `--daily-equity-file` with non-existent file → exit code 1 (Req 13 AC 10a)
    - Test `--daily-equity-file` with oversized file → exit code 1 (E22, Req 13 AC 10b)
    - Test `--daily-equity-file` with non-numeric line → exit code 1 with line number (Req 13 AC 10c)
    - Test bootstrap method is default when `--method` not specified (AC-17)
    - _Requirements: Req 13.1–13.10_
    - **Files Modified**: `tests/unit/backtest/test_monte_carlo.py`
    - **Dependencies**: Task 14.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_monte_carlo.py -v -k "test_cli"`
    - **Estimated Complexity**: Medium

  - [x]* 14.4 Write integration test: full CLI flow with fixture trade data
    - Create synthetic trade data fixture (known equity curve, trade PnLs, trade records)
    - Register a mock strategy in a temporary strategy_registry.sqlite
    - Invoke `_cmd_monte_carlo` with fixture args (seed=42, n_iterations=50, method=bootstrap)
    - Verify: exit code 0, `monte_carlo_results` row exists in DB, chart files created, report file created, result model fields correct
    - Verify determinism: second call with same seed produces identical percentile_results
    - _Requirements: AC-1, AC-3, AC-19_
    - **Files Modified**: `tests/integration/backtest_pipeline/test_monte_carlo_integration.py`
    - **Dependencies**: Tasks 14.1, 14.2 must be complete
    - **Testing Criteria**: `pytest tests/integration/backtest_pipeline/test_monte_carlo_integration.py -v`
    - **Estimated Complexity**: High

- [x] 15. Verify Layer 5
  - Ensure all tests pass: `ruff check src/backtest/monte_carlo.py src/backtest/__init__.py src/cli/research/commands.py` & `pytest tests/unit/backtest/test_monte_carlo.py tests/integration/backtest_pipeline/test_monte_carlo_integration.py -v` and verify 100% pass rate.

- [x] 16. Final checkpoint — Full lint and test suite
  - Ensure all tests pass: `ruff check src/backtest/ src/core/errors.py src/cli/research/commands.py` & `pytest tests/unit/backtest/test_monte_carlo.py tests/integration/backtest_pipeline/test_monte_carlo_integration.py -v`
  - Verify all 12 correctness properties pass
  - Ask the user if questions arise.

## Notes

- Tasks marked with `*` are optional and can be skipped for faster MVP
- Each task references specific requirements for traceability
- Checkpoints ensure incremental validation
- Property tests validate the 12 universal correctness properties from the design document
- Unit tests validate specific examples and edge cases
- All logging uses `logging.getLogger(__name__)` with domain extra `{"domain": "[SYSTEM.DATA]"}`
- `MonteCarloSimulator` is a plain class — no ABC, no inheritance, no plugin discovery
- `MonteCarloSimulator` has ZERO knowledge of VectorbtAdapter, ParquetStore, SystemConfig, or strategy registries. Those are confined to `_regenerate_trade_data()`
- Per-iteration metrics use direct `METRIC_REGISTRY` function calls, NOT `MetricsCalculator.compute_all()` — this is a deliberate performance optimization (design decision D2). Original baseline metrics use `MetricsCalculator.compute_all()` once
- ALL SQL uses `?` parameterized queries — no string formatting or concatenation (Req 10 AC 6)
- `plotly`, `kaleido`, and `scipy` are LAZY imports only — never at module level (Req 14 AC 5)
- `curve_sample_method` parameter accepts `"stride"` (default, deterministic) or `"reservoir"` (Vitter's Algorithm R)
- Chunked mode activates automatically when `n_iterations × (n_data_points + 1) × 8 > 4 GB` — splits into chunks bounded at ~4 GB each
- Sampled equity curves for fan chart display capped at `_MAX_SAMPLED_CURVES = 10,000`
- Individual equity curve lines on fan chart capped at 200 for file size
- SQLite persistence failures are non-fatal: log ERROR, set `persisted=False`, return result (Req 10 AC 5)
- Chart and report generation failures are non-fatal: log WARNING, skip gracefully (Req 11 AC 6)
- Registry DB connection opened and closed per-operation (not held open)
- `_regenerate_trade_data()` follows the same pattern as `StressTestRunner._load_strategy_params()` + `_execute_simulation()`
- Zero-variance PnL (parametric mode) produces all-constant samples with WARNING (E1)
- `show_best_worst` clamped to `n_iterations / 2` with WARNING when exceeded (E19)
- `block_size` clamped to trade count with WARNING when exceeded (E6)
- >10% iteration failure rate triggers RuntimeError abort (Req 9 AC 6)
- NaN metric values per-iteration do NOT count as failures — only MetricsCalculator exceptions do
- The `_nan_to_none()` validator ensures non-finite floats in model fields become `None` for JSON safety

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1", "1.2"] },
    { "id": 1, "tasks": ["3.1"] },
    { "id": 2, "tasks": ["3.2"] },
    { "id": 3, "tasks": ["3.3"] },
    { "id": 4, "tasks": ["3.4", "3.5"] },
    { "id": 5, "tasks": ["6.1"] },
    { "id": 6, "tasks": ["6.2", "6.3"] },
    { "id": 7, "tasks": ["6.4"] },
    { "id": 8, "tasks": ["6.5"] },
    { "id": 9, "tasks": ["6.6", "6.7", "6.8"] },
    { "id": 10, "tasks": ["9.1", "9.2", "9.3", "12.1"] },
    { "id": 11, "tasks": ["9.4"] },
    { "id": 12, "tasks": ["9.5", "9.6", "12.2"] },
    { "id": 13, "tasks": ["14.1", "14.2"] },
    { "id": 14, "tasks": ["14.3"] },
    { "id": 15, "tasks": ["14.4"] }
  ]
}
```
