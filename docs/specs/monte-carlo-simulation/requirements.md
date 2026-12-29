# Requirements Document

## Feature 9.3: Monte Carlo Simulation

## Steering Documentation Map

| Steering File | Relevance | Key Constraints Referenced |
|---|---|---|
| architecture.md | PRIMARY | §2 project layout (`src/backtest/monte_carlo.py`), §3 module responsibilities (backtest package), §4 cross-contamination (`backtest` ↛ `gateway`/`execution`), §5 native host execution (no Docker), §9 `__all__` exports |
| contracts.md | PRIMARY | §1 OOP (composition, DI, SRP, no god interfaces), §8 polymorphic evaluation framework (result model patterns), §9 friction fidelity (MC must use post-friction trade data), §3 DataFrame-to-Array boundary (`np.ndarray` for indicators) |
| tech_constraints.md | SECONDARY | §1 numeric precision (float64 for research/signal layer), §3 import security (no banned imports), §4 dependency management (`uv`), §7 headless-capable (no `fig.show()`), §8 ruff compliance |
| product_requirements.md | SECONDARY | BT-03 (metrics — Sharpe, Sortino, MaxDD, Calmar, win rate, profit factor), RP-01/RP-02 (reporting integration), §5 canonical pipeline data flow |
| spec_generation_framework.md | PRIMARY | §9B locked decisions (additive, single Parquet source), §6 anti-overengineering, §9a forward-compatibility, §9B mandatory pre-spec investigation |
| data_pipeline.md | NOT APPLICABLE | MC operates on post-backtest trade results, not raw market data |
| execution_live.md | NOT APPLICABLE | Research-only feature invoked via `research.py` |

---

## Spec Phase Issues Cross-Reference

| Issue # | Relevance | Resolution |
|---|---|---|
| #19 | DIRECTLY RELEVANT | Pre-decided: MC charts use plotly (vectorbt uses plotly internally). Static HTML and PNG output via `write_html()`/`write_image()`. No `fig.show()`. Headless rendering via kaleido. |
| #16 | TANGENTIALLY RELEVANT | MC can consume trade data from sized or unsized backtests. No dependency on sizing rules. No action required. |
| #10 | NOT RELEVANT | MC does not invoke Zipline. Consumes trade arrays produced by any upstream engine. |
| #24 | AWARENESS ONLY | MC is standalone (V1), not embedded in `ResearchPipeline.run_full()`. Future pipeline integration possible via a thin flag — documented in design as forward-compatibility note. |
| All others | NOT APPLICABLE | No intersection with remaining deferred issues. |

---

## Audit & Backlog Cross-Reference

- `BAR_SIZE_MINUTES` consolidation (review_backlog Feature 3.9 T2): **Resolved**. MC uses `BAR_SIZE_MINUTES` from `src/core/const.py` for any bar-size-aware annualization passed to `MetricsCalculator`.
- mypy strict mode (review_backlog Track A/B T2): **Awareness only**. MC module will include full type annotations for all public APIs. Not blocking.
- No open T2 items require resolution for Feature 9.3.
- No friction log entries relevant to Feature 9.3.

---

## RealTest Documentation Investigation

Per §9B mandatory pre-spec investigation, the RealTest documentation was investigated. Initial web-based investigation (mhptrading.com) failed due to client-side JavaScript rendering preventing content extraction. Subsequently, the user obtained the RealTest User Guide PDF and extracted the Monte Carlo documentation directly.

**What was extracted from the RealTest User Guide PDF**:

RealTest implements Monte Carlo analysis with the following documented characteristics:

1. **Single resampling method — bootstrap with replacement**: "Put each trade or account change value in a bucket. Pick one, record it, put it back, shuffle the bucket. Repeat until you've picked the same number of values as the test had." This is standard bootstrap resampling where individual data points may appear multiple times or not at all in a given iteration.
2. **Two input modes**: (a) individual trades, or (b) daily percent changes in account value, controlled by the "MC Based On" setting. The daily-change mode captures portfolio-level serial correlation effects that trade-level shuffling loses.
3. **Best/Worst curve display**: Shows the N best and N worst curves from the MC iterations alongside the original backtest curve, controlled by the "MC Best/Worst" setting.
4. **Iteration count**: Configurable via "MC Samples" (hundreds or thousands of iterations).
5. **Scale handling**: Logarithmic scale for compounding tests, arithmetic for non-compounding. Percent values for compounding, dollar values for non-compounding.
6. **Reproducibility**: RandomSeed parameter for deterministic results.

**Divergences between RealTest and this implementation**:

| Aspect | RealTest | This Implementation | Rationale |
|---|---|---|---|
| Resampling methods | Bootstrap with replacement only | Four methods: bootstrap (default, matching RealTest), permutation, block bootstrap, parametric | Permutation provides the invariant that total PnL is preserved. Block bootstrap captures serial correlation. Parametric explores beyond observed trades. All are standard MC techniques in quantitative finance. |
| Percentile bands | Not documented in extracted content; shows best/worst N curves | Full percentile bands (5th/25th/50th/75th/95th) plus best/worst curve overlay | Percentile bands provide richer distributional insight. Best/worst curves added to match RealTest's visual approach. |
| Risk-of-ruin | Not documented as a distinct computation | Explicit risk-of-ruin probabilities at configurable drawdown thresholds | Standard addition in institutional MC analysis. |
| Confidence intervals | Not documented as tabular output | Per-metric confidence interval tables with configurable percentiles | Structured output for programmatic consumption and reporting. |
| Output channels | Integrated into RealTest's GUI results panel | Static HTML charts, PNG images, Markdown report, SQLite persistence | Adapted to this project's headless, CLI-first architecture. |
| Daily equity input | Supported via "MC Based On" setting | Supported via `daily_equity` parameter (matching RealTest's two-mode approach) | Faithful replication of RealTest's dual input mode. |

**Summary**: The default method (`bootstrap`) faithfully replicates RealTest's documented algorithm. The three additional methods (permutation, block bootstrap, parametric), risk-of-ruin computation, percentile bands, and structured output channels are additive enhancements that extend beyond RealTest's documented capabilities without contradicting them.

---

## Introduction

Feature 9.3 provides a `MonteCarloSimulator` class in `src/backtest/monte_carlo.py` that reshuffles trade sequences (or daily equity changes) from backtest results to generate probability distributions of outcomes. Given a set of historical trades (PnL values and optionally structured trade records) or a daily equity series, the simulator randomly reorders or resamples the data across N iterations, reconstructing equity curves for each iteration to produce confidence intervals for key performance metrics. The feature answers: "If my trades had arrived in a different order, what range of outcomes would I see?"

Two input modes are supported, matching RealTest's "MC Based On" setting: (a) individual trade PnLs (the default, providing trade-level metrics), and (b) daily equity values (capturing portfolio-level serial correlation effects, with trade-level metrics excluded).

Four reshuffling methods are supported: simple bootstrap with replacement (default — matching RealTest's documented algorithm), simple trade-order permutation (without replacement, preserving total PnL as an invariant), block bootstrap (preserves local serial correlation), and parametric simulation (samples from a fitted distribution). Output includes percentile-based confidence intervals, risk-of-ruin probabilities at configurable thresholds, full drawdown distribution statistics, best/worst curve identification, and per-iteration metric computation via the existing `MetricsCalculator`.

Results are persisted to a `monte_carlo_results` table in `strategy_registry.sqlite`, rendered as Plotly HTML charts (equity fan chart with best/worst curve overlay, drawdown histogram), and summarized as a portable Markdown sub-report for integration with `reporting.py`.

This is a standalone V1 module following the same pattern as `stress_test.py` and `sensitivity.py` — CLI entry point via `research.py monte-carlo`, programmatic API for downstream consumers, no embedding in `ResearchPipeline.run_full()`.

---

## Glossary

- **MonteCarloSimulator**: The orchestrator class in `src/backtest/monte_carlo.py` that coordinates all simulation, analysis, persistence, and reporting.
- **Iteration**: A single reshuffled (or resampled) data sequence and its reconstructed equity curve. One simulation run comprises N iterations.
- **Simple_Permutation**: Reshuffling method A. Randomly reorder the trade PnL sequence (or daily change sequence) using a uniform random permutation without replacement. Each value is preserved exactly once; only the order changes. Preserves the total sum as an invariant.
- **Bootstrap**: Reshuffling method B (default). Select N values from the data pool with replacement, where N equals the original count. Individual values may appear multiple times or not at all in a given iteration. The total sum is NOT preserved. This matches RealTest's documented Monte Carlo algorithm.
- **Block_Bootstrap**: Reshuffling method C. Reshuffle blocks of k consecutive values (preserving local serial correlation within blocks) and concatenate them to form a new sequence of the same total length. Samples blocks with replacement.
- **Parametric_Simulation**: Reshuffling method D. Fit a statistical distribution (normal or Student-t) to the observed values, then sample N synthetic sequences from it.
- **Equity_Reconstruction**: The process of building a cumulative equity curve from a shuffled sequence, starting from `initial_capital`. Additive mode: `equity = initial_capital + cumsum(pnls)`. Multiplicative mode: `equity = initial_capital × cumprod(1 + return_pcts)`.
- **Risk_of_Ruin**: The probability that, during any single iteration, the reconstructed equity drops by at least X% below its running peak (high-water mark). Computed independently for each configured threshold.
- **Confidence_Interval**: Percentile-based bounds across all iterations for a given metric. Default percentiles: 5th, 25th, 50th (median), 75th, 95th.
- **TRADE_RECORD_DTYPE**: Existing structured NumPy dtype in `src/backtest/_numpy_fallback.py` with fields: `entry_bar`, `exit_bar`, `entry_price`, `exit_price`, `pnl`, `return_pct`, `duration_bars`.
- **MetricsCalculator**: Existing class in `src/backtest/metrics.py` that computes Sharpe, Sortino, MaxDD, Calmar, win rate, profit factor, and other institutional metrics from equity curves and trade PnL arrays.
- **Fan_Chart**: A Plotly chart showing the original equity curve overlaid with shaded percentile bands (e.g., 5th–95th) aggregated across all MC iterations, plus optional best/worst curve highlights.
- **Drawdown_Distribution**: A histogram of the maximum drawdown observed in each iteration, showing the probability distribution of worst-case drawdowns.
- **Daily_Equity_Series**: An alternative input mode providing a 1-D `float64` array of daily equity values. The simulator computes day-over-day changes (dollar or percent, depending on equity mode) and reshuffles those changes instead of individual trade PnLs. Matches RealTest's "MC Based On: daily percent changes" mode.
- **Best_Worst_Curves**: The N iterations with the highest and lowest final equity values, displayed as distinct highlighted lines on the equity fan chart. Matches RealTest's "MC Best/Worst" display setting.

---

## Requirements

### Requirement 1: Accept Trade Data from Multiple Sources

**User Story:** As a researcher, I want the Monte Carlo simulator to accept trade data from any backtest engine in the project, so that I can run MC analysis regardless of which engine produced the results.

#### Acceptance Criteria

1. THE MonteCarloSimulator SHALL accept trade data in two formats: (a) a 1-D `np.ndarray` of `float64` per-trade PnL values (`trade_pnls`), and (b) a structured NumPy array matching `TRADE_RECORD_DTYPE` from `src/backtest/_numpy_fallback.py` (`trade_records`).
2. WHEN both `trade_pnls` and `trade_records` are provided, THE MonteCarloSimulator SHALL validate that both arrays have equal length and that `trade_records["pnl"]` matches `trade_pnls` elementwise within a tolerance of `1e-10`. IF the lengths differ, THEN THE MonteCarloSimulator SHALL raise a `ValueError` reporting both lengths. IF any PnL values diverge beyond the tolerance, THEN THE MonteCarloSimulator SHALL log a WARNING and prefer `trade_records["pnl"]` as authoritative. THE MonteCarloSimulator SHALL use `trade_records` for multiplicative-mode equity reconstruction (via `return_pct`) and trade-duration statistics (via `duration_bars`).
3. WHEN only `trade_pnls` is provided (no `trade_records`), THE MonteCarloSimulator SHALL operate in PnL-only mode: simple permutation and block bootstrap use dollar PnL values, multiplicative equity reconstruction is unavailable, and trade-duration statistics are omitted from the report.
4. IF both inputs are `None` or empty (zero-length arrays), THEN THE MonteCarloSimulator SHALL raise a `ValueError` stating that at least one non-empty trade data source is required.
5. IF the effective trade count — the length of `trade_pnls` when provided, or the length of `trade_records` when `trade_pnls` is absent — is fewer than 5, THEN THE MonteCarloSimulator SHALL raise a `ValueError` stating that Monte Carlo simulation requires a minimum of 5 trades, reporting the actual count.
6. THE MonteCarloSimulator SHALL import `TRADE_RECORD_DTYPE` from `src/backtest._numpy_fallback` for schema validation. IF a structured array is provided that does not match `TRADE_RECORD_DTYPE`, THEN THE MonteCarloSimulator SHALL raise a `TypeError` identifying the expected and actual dtypes.
7. WHEN only `trade_records` is provided (no `trade_pnls`), THE MonteCarloSimulator SHALL extract PnL values from `trade_records["pnl"]` and operate with full analysis capabilities including multiplicative-mode equity reconstruction (via `return_pct`) and trade-duration statistics (via `duration_bars`).
8. IF `trade_pnls` or `trade_records["pnl"]` (whichever is the effective PnL source) contains any non-finite value (`NaN` or `±Inf`), THEN THE MonteCarloSimulator SHALL raise a `ValueError` reporting the count of non-finite entries.
9. THE MonteCarloSimulator SHALL accept an alternative input: `daily_equity`, a 1-D `np.ndarray` of `float64` daily equity values (one value per trading day). WHEN `daily_equity` is provided without `trade_pnls` or `trade_records`, THE MonteCarloSimulator SHALL operate in daily equity mode: compute day-over-day changes from the series and reshuffle those changes (dollar changes for additive mode, percent changes for multiplicative mode) instead of individual trade PnLs.
10. WHEN `daily_equity` is provided, THE MonteCarloSimulator SHALL compute the change series as: (a) for additive equity mode: `dollar_changes = daily_equity[1:] - daily_equity[:-1]`, or (b) for multiplicative equity mode: `pct_changes = daily_equity[1:] / daily_equity[:-1] - 1.0`. The resulting change array (of length `len(daily_equity) - 1`) becomes the data pool for reshuffling. THE MonteCarloSimulator SHALL use `daily_equity[0]` as the `initial_capital` for equity reconstruction unless `initial_capital` is explicitly overridden.
11. IF `daily_equity` is provided AND `trade_pnls` or `trade_records` are also provided, THEN THE MonteCarloSimulator SHALL operate in trade mode (ignoring `daily_equity`) and log a WARNING that daily equity input was provided alongside trade data and will be ignored.
12. IF `daily_equity` is provided with fewer than 6 values (yielding fewer than 5 daily changes), THEN THE MonteCarloSimulator SHALL raise a `ValueError` stating that daily equity mode requires at least 6 equity values (5 daily change periods), reporting the actual count.
13. IF `daily_equity` contains any non-finite value (`NaN` or `±Inf`), THEN THE MonteCarloSimulator SHALL raise a `ValueError` reporting the count of non-finite entries.
14. IF `daily_equity` contains any non-positive value and `equity_mode="multiplicative"`, THEN THE MonteCarloSimulator SHALL raise a `ValueError` indicating that multiplicative mode requires all daily equity values to be strictly positive.
15. WHEN operating in daily equity mode, trade-level metrics (win rate, profit factor, number of trades) SHALL NOT be computed — they are excluded from confidence interval computation, the Markdown report, and the `percentile_results` in the result model. Equity-curve-derived metrics (total return, maximum drawdown, Sharpe ratio, Sortino ratio, Calmar ratio) and risk-of-ruin analysis SHALL remain fully functional.
16. IF all three inputs (`trade_pnls`, `trade_records`, `daily_equity`) are `None` or empty, THEN THE MonteCarloSimulator SHALL raise a `ValueError` stating that at least one non-empty data source (trade data or daily equity series) is required.
17. WHEN `daily_equity` is provided and `initial_capital` is NOT explicitly overridden, THE MonteCarloSimulator SHALL validate that `daily_equity[0]` is a positive finite value before using it as `initial_capital`. IF `daily_equity[0]` is zero, negative, or non-finite, THEN THE MonteCarloSimulator SHALL raise a `ValueError` stating that the first daily equity value must be positive when used as implicit initial capital, or that the user should provide an explicit `initial_capital` override.

---

### Requirement 2: Simple Trade-Order Permutation (Method A)

**User Story:** As a researcher, I want to randomly reorder my trade sequence across many iterations, so that I can see the distribution of outcomes that the same set of trades would produce under different orderings.

#### Acceptance Criteria

1. WHEN `method="permutation"`, THE MonteCarloSimulator SHALL generate each iteration by applying a uniform random permutation to the data array (trade PnLs or daily changes, depending on input mode) using `np.random.Generator.permutation()`, preserving each individual value while changing only the order. THE MonteCarloSimulator SHALL NOT mutate the original input array; each iteration SHALL operate on an independently permuted copy.
2. THE MonteCarloSimulator SHALL accept a `random_seed: int | None` parameter. WHEN a seed is provided, THE MonteCarloSimulator SHALL instantiate a fresh `np.random.Generator` from that seed at the start of each `run()` invocation, producing identical iteration sequences across repeated calls with the same inputs and seed. WHEN `None`, THE MonteCarloSimulator SHALL use entropy-based seeding via `np.random.default_rng()`.
3. THE MonteCarloSimulator SHALL reconstruct an equity curve for each iteration per the configured equity mode (Requirement 6).
4. FOR ALL iterations, the sum of all values in the permuted sequence SHALL equal the sum of the original values within a relative tolerance of 1e-9 (invariant: permutation preserves individual values; minor floating-point summation-order differences are permitted).

---

### Requirement 3: Simple Bootstrap with Replacement (Method B — Default)

**User Story:** As a researcher, I want to resample my trade sequence with replacement across many iterations (matching RealTest's documented MC algorithm), so that I can see the distribution of outcomes including the effects of individual trades appearing more or fewer times than they actually occurred.

#### Acceptance Criteria

1. WHEN `method="bootstrap"` (the default), THE MonteCarloSimulator SHALL generate each iteration by selecting N values from the data pool with replacement using `np.random.Generator.choice(data, size=n, replace=True)`, where N equals the number of values in the original data pool (trade PnLs, daily changes, or return percentages depending on input and equity mode). Individual values from the original pool may appear multiple times or not at all in a given iteration.
2. THE MonteCarloSimulator SHALL use the same `random_seed` mechanism as defined in Requirement 2, AC 2, ensuring deterministic results when a seed is provided.
3. THE MonteCarloSimulator SHALL reconstruct an equity curve for each iteration per the configured equity mode (Requirement 6).
4. THE total sum of values in a bootstrap-resampled sequence is NOT required to equal the total sum of the original sequence (unlike permutation). This is a fundamental property of sampling with replacement, not a defect.
5. THE MonteCarloSimulator SHALL NOT mutate the original input data array; each iteration SHALL operate on an independently resampled copy.

---

### Requirement 4: Block Bootstrap (Method C)

**User Story:** As a researcher, I want to reshuffle blocks of consecutive trades, so that I can preserve local serial correlation patterns (e.g., winning streaks or losing streaks) while still exploring alternate orderings.

#### Acceptance Criteria

1. WHEN `method="block_bootstrap"`, THE MonteCarloSimulator SHALL generate each iteration by: (a) selecting a starting index uniformly at random from 0 to `n_trades - 1` (inclusive) using the simulator's seeded `np.random.Generator`, (b) extracting `block_size` consecutive trades from that starting index using circular wrapping (per criterion 4), (c) repeating steps (a)–(b) and concatenating extracted blocks until the accumulated trade count reaches or exceeds `n_trades`, and (d) truncating the final block by keeping only its first `n_trades - accumulated_count` trades so the total equals exactly `n_trades`.
2. THE MonteCarloSimulator SHALL accept a `block_size: int` parameter (default: 10). IF `block_size` is less than 2, THEN THE MonteCarloSimulator SHALL raise a `ValueError` stating that block size must be at least 2. IF `block_size` exceeds the total trade count, THEN THE MonteCarloSimulator SHALL clamp it to the trade count and log a WARNING.
3. EACH iteration's resampled sequence SHALL contain exactly the same number of trades as the original sequence. Because blocks are selected with replacement, individual trades from the original sequence may appear more than once or not at all in a given iteration, and the total PnL sum of a resampled sequence is NOT required to equal the original total.
4. THE MonteCarloSimulator SHALL form the circular block pool with exactly `n_trades` blocks, one starting at each index from 0 to `n_trades - 1` (inclusive). WHEN a block starts at index `i` where `i + block_size > n_trades`, THE MonteCarloSimulator SHALL wrap around to the beginning of the trade sequence, collecting trade indices `i, i+1, ..., n_trades-1, 0, 1, ...` until `block_size` trades are gathered.

---

### Requirement 5: Parametric Simulation (Method D)

**User Story:** As a researcher, I want to fit a distribution to my trade returns and sample from it, so that I can generate synthetic trade sequences that explore outcomes beyond the observed historical trades.

#### Acceptance Criteria

1. WHEN `method="parametric"`, THE MonteCarloSimulator SHALL fit the selected distribution to the observed trade PnL values (or `return_pct` values when `trade_records` are available and multiplicative mode is active), then sample `n_trades` values from the fitted distribution for each iteration, using the simulator's random seed to ensure identical results across runs with the same inputs and seed.
2. THE MonteCarloSimulator SHALL accept a `distribution: str` parameter with values `"normal"` (default) or `"student_t"`. WHEN `"normal"`, fit mean and standard deviation via `np.mean()` and `np.std(ddof=1)`. WHEN `"student_t"`, fit degrees of freedom, location, and scale via `scipy.stats.t.fit()`. IF the number of observed trades is fewer than 2 for `"normal"` or fewer than 3 for `"student_t"`, THEN THE MonteCarloSimulator SHALL raise a `ValueError` indicating the minimum trade count required for the selected distribution.
3. IF all observed trades have identical PnL values (zero variance in the fitting input), THEN THE MonteCarloSimulator SHALL log a WARNING and produce iterations where every sampled trade equals that constant value, regardless of the selected distribution.
4. IF `distribution` is not one of `"normal"` or `"student_t"`, THEN THE MonteCarloSimulator SHALL raise a `ValueError` listing the valid options.
5. THE MonteCarloSimulator SHALL import `scipy.stats` lazily (inside the method body, not at module level) to avoid making scipy a hard dependency for methods A, B, and C. IF `distribution` is `"student_t"` and `scipy` is not installed, THEN THE MonteCarloSimulator SHALL raise an `ImportError` with a message indicating that scipy is required for Student-t distribution fitting.
6. WHEN operating in daily equity mode, THE parametric method SHALL fit the selected distribution to the computed daily change values (dollar changes for additive mode, percent changes for multiplicative mode) rather than trade PnL values. THE fitted distribution parameters, sampling, and iteration logic remain identical — only the input data pool changes. This extends the parametric method to work with both input modes.

---

### Requirement 6: Equity Reconstruction Modes

**User Story:** As a researcher, I want to choose between additive (dollar PnL) and multiplicative (return-based) equity reconstruction, so that I can model compounding effects accurately when return data is available.

#### Acceptance Criteria

1. THE MonteCarloSimulator SHALL accept an `equity_mode: str` parameter with values `"additive"` (default) or `"multiplicative"`. IF `equity_mode` is not one of `"additive"` or `"multiplicative"`, THEN THE MonteCarloSimulator SHALL raise a `ValueError`.
2. WHEN `equity_mode="additive"`, THE MonteCarloSimulator SHALL reconstruct equity as `initial_capital + np.cumsum(shuffled_pnls)` for each iteration.
3. WHEN `equity_mode="multiplicative"`, THE MonteCarloSimulator SHALL reconstruct equity as `initial_capital * np.cumprod(1 + shuffled_return_pcts)` for each iteration.
4. IF `equity_mode="multiplicative"` is requested and the input is trade-based (not daily equity mode), and either `trade_records` are not provided (PnL-only mode) or any trade record in `trade_records` lacks a finite `return_pct` value, THEN THE MonteCarloSimulator SHALL raise a `ValueError` indicating that multiplicative mode requires `trade_records` where every record contains a finite `return_pct`.
5. THE MonteCarloSimulator SHALL accept an `initial_capital: float` parameter (default: 100,000.0). IF `initial_capital` is not a positive finite value, THEN THE MonteCarloSimulator SHALL raise a `ValueError`.
6. IF `equity_mode="multiplicative"` and the input is trade-based (not daily equity mode), and any `return_pct` value in `trade_records` is less than or equal to -1.0, THEN THE MonteCarloSimulator SHALL raise a `ValueError` indicating that multiplicative mode requires all `return_pct` values to be strictly greater than -1.0.
7. WHEN operating in daily equity mode with `equity_mode="additive"`, THE MonteCarloSimulator SHALL reconstruct equity as `initial_capital + np.cumsum(shuffled_dollar_changes)` where `dollar_changes = daily_equity[1:] - daily_equity[:-1]`. WHEN operating in daily equity mode with `equity_mode="multiplicative"`, THE MonteCarloSimulator SHALL reconstruct equity as `initial_capital * np.cumprod(1 + shuffled_pct_changes)` where `pct_changes = daily_equity[1:] / daily_equity[:-1] - 1.0`.
8. IF operating in daily equity mode with `equity_mode="multiplicative"` and any computed daily percent change is less than or equal to -1.0, THEN THE MonteCarloSimulator SHALL raise a `ValueError` indicating that the daily equity series contains a day with 100%+ loss which is incompatible with multiplicative reconstruction.

---

### Requirement 7: Confidence Interval Computation

**User Story:** As a researcher, I want configurable percentile-based confidence intervals across all iterations, so that I can assess the range of probable outcomes for key metrics.

#### Acceptance Criteria

1. THE MonteCarloSimulator SHALL accept a `percentiles: list[float]` parameter (default: `[5.0, 25.0, 50.0, 75.0, 95.0]`). Each value SHALL be in the range (0, 100) exclusive and the list SHALL contain at least 1 element.
2. IF any percentile value is outside the range (0, 100) or the `percentiles` list is empty, THEN THE MonteCarloSimulator SHALL raise a `ValueError` identifying the invalid input.
3. THE MonteCarloSimulator SHALL compute the configured percentiles across all iterations for each of the following metrics: total return, maximum drawdown, Sharpe ratio, Sortino ratio, Calmar ratio, win rate, profit factor, and number of trades. Per-iteration metrics SHALL be computed via direct calls to the MC-relevant subset of `METRIC_REGISTRY` functions (per Requirement 9 AC 5). IF an iteration produces no trade records, THEN trade-dependent metrics (win rate, profit factor, number of trades) for that iteration SHALL be excluded from the cross-iteration percentile, mean, and standard deviation computations. WHEN operating in daily equity mode, trade-dependent metrics (win rate, profit factor, number of trades) SHALL be excluded entirely — only equity-curve-derived metrics (total return, maximum drawdown, Sharpe ratio, Sortino ratio, Calmar ratio) SHALL be computed.
4. THE MonteCarloSimulator SHALL compute the mean and standard deviation across all iterations for each metric specified in criterion 3 and for the final equity value.
5. THE MonteCarloSimulator SHALL compute the configured percentiles for the final equity value across all iterations and include them in the simulation result.
6. IF the number of completed iterations is fewer than `100 / min(percentiles)` (e.g., fewer than 20 for a 5th-percentile request), THEN THE MonteCarloSimulator SHALL log a WARNING that extreme percentile estimates may be unreliable at the current iteration count.

---

### Requirement 8: Risk of Ruin Analysis

**User Story:** As a researcher, I want to know the probability that my equity drops below configurable drawdown thresholds during trading, so that I can assess the likelihood of catastrophic loss.

#### Acceptance Criteria

1. THE MonteCarloSimulator SHALL accept a `ruin_thresholds_pct: list[float]` parameter (default: `[25.0, 50.0, 75.0]`). Each value represents the percentage drawdown from peak (high-water mark) that constitutes "ruin" for that threshold.
2. IF any threshold value is less than or equal to 0.0 or greater than 100.0, THEN THE MonteCarloSimulator SHALL raise a `ValueError`. IF the list contains more than 100 entries, THEN THE MonteCarloSimulator SHALL raise a `ValueError` indicating the maximum of 100 thresholds. IF the list is empty, THEN THE MonteCarloSimulator SHALL return an empty `ruin_probabilities` dict while still computing `drawdown_distribution` from the simulation iterations.
3. THE MonteCarloSimulator SHALL compute the maximum drawdown from peak for each simulation iteration as: `max_drawdown_pct = max((peak - equity[i]) / peak * 100)` where `peak` is the running high-water mark of the equity curve at each point. IF the running peak is zero at any point in an iteration, THEN THE MonteCarloSimulator SHALL treat that iteration's maximum drawdown as 0.0%.
4. THE MonteCarloSimulator SHALL compute, for each threshold in `ruin_thresholds_pct`, the ruin probability as: `count(iterations where max_drawdown_pct >= threshold) / n_iterations`.
5. THE MonteCarloSimulator SHALL return ruin analysis results containing: (a) a `ruin_probabilities` mapping from each unique threshold value in `ruin_thresholds_pct` (float) to its computed ruin probability (float in [0.0, 1.0]), and (b) a `drawdown_distribution` containing the keys `mean`, `std`, `median`, `percentile_25`, `percentile_75`, `min_dd`, and `max_dd`, each holding the corresponding statistic of the per-iteration maximum drawdown values as a float in percentage units.

---

### Requirement 9: Iteration Execution

**User Story:** As a researcher, I want to configure the number of MC iterations and receive warnings when requesting resource-intensive runs, so that I can balance statistical reliability with computation time.

#### Acceptance Criteria

1. THE MonteCarloSimulator SHALL accept an `n_iterations: int` parameter (default: 1000). IF `n_iterations` is less than 10 or greater than 1,000,000, THEN THE MonteCarloSimulator SHALL raise a `ValueError` stating the valid range (10 to 1,000,000 inclusive).
2. THE MonteCarloSimulator SHALL define a module-level constant `_ITERATION_WARNING_THRESHOLD: int = 50_000`. WHEN `n_iterations` exceeds this threshold, THE MonteCarloSimulator SHALL execute the first 10 iterations as a timing benchmark (counted toward the total `n_iterations`, not additional), compute the mean wall-clock time per iteration from those 10, and log a WARNING indicating the iteration count and the estimated total computation time extrapolated as `mean_per_iteration × n_iterations`, expressed in seconds.
3. THE MonteCarloSimulator SHALL execute all iterations sequentially within a single process (no multiprocessing, consistent with `tech_constraints.md` §3 ban on `multiprocessing` in backtest code).
4. THE MonteCarloSimulator SHALL log at INFO level at the start of simulation: method, iteration count, trade count (or daily change count in daily equity mode), input mode (`"trades"` or `"daily_equity"`), equity mode, and initial capital. THE MonteCarloSimulator SHALL log at INFO level upon completion: total wall-clock time in seconds and iterations completed (successful only, excluding failed iterations).
5. THE MonteCarloSimulator SHALL compute per-iteration metrics by calling the 8 MC-relevant functions directly from `METRIC_REGISTRY` in `src/backtest/metrics.py` (`total_return`, `max_drawdown`, `sharpe`, `sortino`, `calmar`, `win_rate`, `profit_factor`, `num_trades` in trade mode; the first 5 only in daily equity mode). Each function has the signature `(equity_curve: NDArray[np.float64], trade_pnls: NDArray[np.float64] | None) -> float`. For time-scaled metrics (Sharpe, Sortino, Calmar), THE MonteCarloSimulator SHALL apply bar-size-aware annualization using `bars_per_year = (390.0 / bar_duration_minutes) * 252` where `bar_duration_minutes` is derived from the caller-supplied `bar_size` via `BAR_SIZE_MINUTES` in `src/core/const.py`. WHEN operating in daily equity mode, THE MonteCarloSimulator SHALL use `bar_duration_minutes` corresponding to `"1 day"` (1440 minutes) for annualization. `MetricsCalculator.compute_all()` is NOT called per iteration — it is reserved for the single original-baseline computation in Requirement 17.
6. IF any per-iteration metric function call raises an exception for any single iteration, THEN THE MonteCarloSimulator SHALL log the exception at WARNING level with the iteration index, exclude that iteration from percentile and summary aggregation, and continue processing remaining iterations. IF more than 10% of total iterations fail (with a minimum failure count of 1), THEN THE MonteCarloSimulator SHALL abort the simulation and raise a `RuntimeError` reporting the failure count out of the total attempted. Per-iteration NaN values in individual metrics (e.g., undefined Sharpe for a flat equity curve) SHALL NOT count as failures.

---

### Requirement 10: Result Persistence to SQLite

**User Story:** As a researcher, I want MC results stored persistently in the strategy registry, so that I can query them later from the dashboard or compare across runs without re-executing.

#### Acceptance Criteria

1. THE MonteCarloSimulator SHALL store each simulation run as a row in a `monte_carlo_results` table in `strategy_registry.sqlite`.
2. THE `monte_carlo_results` table SHALL contain: `run_id` (TEXT, UUID4, PRIMARY KEY), `strategy_name` (TEXT, NOT NULL), `method` (TEXT, NOT NULL — `"bootstrap"`, `"permutation"`, `"block_bootstrap"`, or `"parametric"`), `equity_mode` (TEXT, NOT NULL — `"additive"` or `"multiplicative"`), `input_mode` (TEXT, NOT NULL — `"trades"` or `"daily_equity"`), `n_iterations` (INTEGER, NOT NULL), `n_trades` (INTEGER, NOT NULL — number of data points resampled: trade count in trade mode, daily change count in daily equity mode), `initial_capital` (REAL, NOT NULL), `percentile_config` (TEXT, NOT NULL — JSON array of percentile values used; `"[]"` when none configured), `ruin_thresholds_config` (TEXT, NOT NULL — JSON array of threshold values used; `"[]"` when none configured), `percentile_results` (TEXT, NOT NULL — JSON dict mapping `metric_name → {percentile_value → metric_at_percentile}`; `"{}"` when no percentiles computed), `ruin_probabilities` (TEXT, NOT NULL — JSON dict mapping `threshold → probability`; `"{}"` when no thresholds configured), `drawdown_distribution` (TEXT, NOT NULL — JSON dict with keys: mean, std, median, iqr_low, iqr_high, min, max), `original_metrics` (TEXT, NOT NULL — JSON dict of the original (unshuffled) backtest metrics), `summary_stats` (TEXT, NOT NULL — JSON dict mapping `metric_name → {mean, std}`), `bar_size` (TEXT, nullable — for `MetricsCalculator` annualization), `created_at` (TEXT, NOT NULL — ISO 8601 UTC timestamp recorded at the point of persistence).
3. THE MonteCarloSimulator SHALL create the table if it does not exist, using `CREATE TABLE IF NOT EXISTS` with the schema above.
4. THE MonteCarloSimulator SHALL insert each result within a single SQLite transaction and, WHEN the transaction commits successfully, set the `persisted` flag to `True` on the returned result model.
5. IF any step of the persistence operation fails (including JSON serialization of result fields or the SQLite INSERT), THEN THE MonteCarloSimulator SHALL log the failure at ERROR level with the exception type and message, set the `persisted` flag to `False` on the returned result model, and return the computed result to the caller so that metrics remain usable despite the persistence failure.
6. ALL SQL queries and INSERT statements executed by the MonteCarloSimulator SHALL use parameterized queries (`?` placeholders) for all dynamic values. THE MonteCarloSimulator SHALL NEVER construct SQL statements via string formatting or concatenation with user-provided or runtime-derived values. This applies to both the `monte_carlo_results` table operations and any `strategies` table queries in the trade data loading path.

---

### Requirement 11: Plotly Chart Generation

**User Story:** As a researcher, I want MC equity fan charts and drawdown histograms as static HTML files, so that I can visually assess the distribution of outcomes.

#### Acceptance Criteria

1. THE MonteCarloSimulator SHALL generate two chart types: (a) an equity fan chart showing the original equity curve as a visually distinct opaque line (full opacity, wider than iteration lines) overlaid with nested shaded percentile band regions computed from the simulation's configured `percentiles` parameter (default `[5.0, 25.0, 50.0, 75.0, 95.0]`), where symmetric pairs (5th/95th, 25th/75th) form shaded regions and the 50th percentile is rendered as a median line, and (b) a drawdown distribution histogram showing the frequency distribution of per-iteration maximum drawdowns with a vertical line for each entry in the simulation's configured `ruin_thresholds_pct` parameter (default `[25.0, 50.0, 75.0]`). Both charts SHALL include labeled axes and a title containing the strategy name.
2. THE MonteCarloSimulator SHALL accept a `show_best_worst: int` parameter (default: 5) controlling how many extreme-outcome iteration curves to highlight. On the equity fan chart, THE MonteCarloSimulator SHALL overlay the N iterations with the highest final equity values as distinct green-shaded lines (opacity ≥ 0.6, line width ≥ 1.5px, labelled "Best N" in the legend) and the N iterations with the lowest final equity values as distinct red-shaded lines (opacity ≥ 0.6, line width ≥ 1.5px, labelled "Worst N" in the legend), alongside the existing percentile bands and original curve. IF `show_best_worst` is 0, THEN best/worst curve overlay SHALL be skipped. IF `show_best_worst` exceeds `n_iterations / 2`, THEN THE MonteCarloSimulator SHALL clamp it to `n_iterations / 2` and log a WARNING.
3. THE MonteCarloSimulator SHALL render charts using `plotly.graph_objects` and save them as static HTML files via `write_html()` to the output directory with filenames: `mc_equity_fan_{strategy_name}.html` and `mc_drawdown_dist_{strategy_name}.html`.
4. THE MonteCarloSimulator SHALL additionally save PNG versions of both charts via plotly's `write_image()` (kaleido backend) for Markdown embedding, at 1200×700 pixels, with filenames: `mc_equity_fan_{strategy_name}.png` and `mc_drawdown_dist_{strategy_name}.png`.
5. THE MonteCarloSimulator SHALL NOT call `fig.show()` or display any interactive window during chart generation.
6. IF plotly or kaleido is unavailable or `write_image()` fails, THEN THE MonteCarloSimulator SHALL log a WARNING and skip PNG generation. HTML generation SHALL be attempted independently. IF both fail, THEN THE MonteCarloSimulator SHALL log a WARNING and continue without charts — the simulation results and SQLite persistence are still produced.
7. THE MonteCarloSimulator SHALL save chart files to `research/reports/{strategy_name}/monte_carlo/`, creating the directory and any parent directories if they do not already exist.
8. THE equity fan chart SHALL display individual iteration equity curves as semi-transparent lines (opacity ≤ 0.05, line width ≤ 1 px) behind the percentile bands, capped at 200 visible iteration lines to limit file size. WHEN `n_iterations` exceeds 200, THE MonteCarloSimulator SHALL sample 200 iterations uniformly for line display while computing percentile bands from all iterations.

---

### Requirement 12: Markdown Sub-Report

**User Story:** As a researcher, I want a portable Markdown summary of MC results, so that it integrates with the existing backtest reporting system.

#### Acceptance Criteria

1. THE MonteCarloSimulator SHALL generate a UTF-8 encoded Markdown file named `monte_carlo_report.md` at the path `research/reports/{strategy_name}/monte_carlo/monte_carlo_report.md`, creating parent directories if they do not exist and overwriting any previously existing file at that path.
2. THE report SHALL use heading levels starting at H3 (`###`) and not exceeding H5 (`#####`), to allow embedding within a parent report's appendix section without heading-level conflicts.
3. THE report SHALL include sections in this order: (a) a simulation configuration summary (method, iterations, equity mode, input mode, initial capital, trade count or daily change count), (b) a confidence interval table with one column per configured percentile and one row per metric (total return, max drawdown, Sharpe, Sortino, Calmar, and — when in trade mode only — win rate, profit factor), (c) a risk-of-ruin table with one row per threshold showing the probability as a percentage, (d) a drawdown distribution statistics table (mean, std, median, IQR, min, max), (e) image links to PNG charts using bare filenames relative to the report file's directory (e.g., `![Equity Fan](mc_equity_fan_{strategy_name}.png)`).
4. THE report SHALL use only standard CommonMark Markdown with no external CSS, JavaScript, HTML tags, or embedded base64 content.
5. WHEN PNG chart files were not generated (kaleido unavailable), THE report SHALL omit chart image references and include a note: "Chart images unavailable (headless renderer not installed)."
6. THE MonteCarloSimulator SHALL NOT import from or depend on `src/backtest/reporting.py`. The integration contract is filesystem-based: `reporting.py` detects the report at the predictable path and embeds it as an appendix section.
7. THE report SHALL format ratio metrics (Sharpe, Sortino, Calmar, profit factor) to 4 decimal places, percentage metrics (total return, max drawdown, win rate, ruin probability) to 2 decimal places with a `%` suffix, monetary values (initial capital) with 2 decimal places, and drawdown distribution statistics to 2 decimal places with a `%` suffix.
8. IF any metric value is non-finite (NaN or infinite), THEN THE report SHALL display `N/A` in that table cell.

---

### Requirement 13: CLI Entry Point

**User Story:** As a researcher, I want a CLI command to run Monte Carlo simulation from the terminal, so that I can integrate it into my research workflow alongside existing tools.

#### Acceptance Criteria

1. THE CLI SHALL expose the subcommand `research.py monte-carlo` with the following arguments:
   - `--strategy` (required): strategy name from the Registry DB.
   - `--method` (optional): `"bootstrap"` (default), `"permutation"`, `"block_bootstrap"`, or `"parametric"`.
   - `--n-iterations` (optional): integer in range [10, 1,000,000], default 1000.
   - `--initial-capital` (optional): float in range (0.0, 999,999,999.99], default 100000.0.
   - `--equity-mode` (optional): `"additive"` (default) or `"multiplicative"`.
   - `--percentiles` (optional): comma-separated floats each in range (0.0, 100.0) exclusive, maximum 20 values, default `"5,25,50,75,95"`.
   - `--ruin-thresholds` (optional): comma-separated floats each in range (0.0, 100.0) exclusive, maximum 20 values, default `"25,50,75"`.
   - `--block-size` (optional): integer >= 2, default 10 (used only with `block_bootstrap`).
   - `--distribution` (optional): `"normal"` (default) or `"student_t"` (used only with `parametric`).
   - `--seed` (optional): non-negative integer in range [0, 4,294,967,295] for reproducibility.
   - `--bar-size` (optional): bar size for metric annualization (default: loaded from registry).
   - `--daily-equity-file` (optional): path to a CSV or text file containing one daily equity value per line (header-less, single column of float64 values). WHEN provided, THE CLI SHALL load the file, parse values into a 1-D `float64` `np.ndarray`, and pass it as `daily_equity` to the simulator. Trade data loading from the registry is skipped. `--strategy` is still required for naming and output paths but does not need to exist in the Registry DB when `--daily-equity-file` is used.
   - `--show-best-worst` (optional): integer >= 0, default 5 (number of best/worst curves to highlight on the equity fan chart).
2. WHEN the simulation completes, THE CLI SHALL print a summary table to the structured logger at INFO level (domain `[SYSTEM.DATA]`) including: method, iteration count, median and 5th/95th percentile for total return and max drawdown, ruin probabilities per threshold, and the output directory path. THE CLI SHALL exit with code 0.
3. IF a required argument (`--strategy`) is missing, THEN THE CLI SHALL print a usage message (via argparse) and exit with code 2.
4. IF the `--strategy` name does not exist in the Registry DB (and `--daily-equity-file` is not provided), or the strategy has zero trade records in its stored results, THEN THE CLI SHALL log the error at ERROR level identifying which condition failed (unknown strategy name vs. no trade data) and exit with code 1. WHEN `--daily-equity-file` is provided, the strategy does NOT need to exist in the Registry DB.
5. THE CLI SHALL validate that `--strategy` matches the pattern `^[a-z][a-z0-9_]{0,63}$` BEFORE any DB query. IF the name does not match, THEN THE CLI SHALL log an error and exit with code 1.
6. THE CLI SHALL validate that `--method`, `--equity-mode`, and `--distribution` each match one of their defined valid values (`--method`: `"bootstrap"`, `"permutation"`, `"block_bootstrap"`, `"parametric"`). IF any is invalid, THEN THE CLI SHALL log an error listing the valid options for that argument and exit with code 1.
7. THE CLI SHALL validate that `--bar-size`, if provided, is in `VALID_BAR_SIZES` from `src/core/const.py`. IF invalid, THEN THE CLI SHALL log an error listing valid options and exit with code 1.
8. IF any numeric argument (`--n-iterations`, `--initial-capital`, `--block-size`, `--seed`) falls outside its defined valid range, or any value in `--percentiles` / `--ruin-thresholds` is outside (0.0, 100.0) or the list exceeds 20 entries, THEN THE CLI SHALL log an error indicating the argument name and the valid range, and exit with code 1.
9. IF the simulation engine raises an error during execution, THEN THE CLI SHALL log the error at ERROR level with the exception context and exit with code 1.
10. IF `--daily-equity-file` is provided, THE CLI SHALL validate: (a) the file exists and is readable (raise descriptive error and exit code 1 if not), (b) the file size does not exceed 100 MB (raise error if exceeded, stating the maximum file size), (c) the file contains one numeric value per line with no header row (raise error identifying the first non-parseable line number and content if parsing fails), (d) the parsed values produce a valid 1-D `float64` `np.ndarray` with no non-finite values. ALL validation failures SHALL log at ERROR level and exit with code 1.

---

### Requirement 14: Programmatic API

**User Story:** As a pipeline developer or AI agent, I want to invoke Monte Carlo simulation programmatically and receive structured results, so that automated workflows can assess outcome distributions without CLI parsing.

#### Acceptance Criteria

1. THE MonteCarloSimulator SHALL expose a `run()` method that accepts all configuration parameters (trade data, daily_equity, method, n_iterations, equity_mode, initial_capital, percentiles, ruin_thresholds, block_size, distribution, seed, bar_size, strategy_name, show_best_worst) and returns a `MonteCarloResult` Pydantic model.
2. THE `run()` method SHALL NOT print to stdout, call `sys.exit()`, or use interactive prompts.
3. THE `run()` method SHALL invoke chart generation and SQLite persistence as part of its execution. IF chart generation or SQLite persistence fails, THEN THE `run()` method SHALL log the failure at the severity level defined by the respective requirement (WARNING for charts per Requirement 11, ERROR for persistence per Requirement 10) and return the computed `MonteCarloResult` without raising. IF input validation fails (ValueError or TypeError per the validation rules in Requirements 1–9), THEN THE `run()` method SHALL raise the exception to the caller without returning a partial result.
4. THE MonteCarloSimulator SHALL accept `registry_db_path: Path | None` and `output_dir: Path | None` via constructor injection. WHEN `output_dir` is `None`, THE MonteCarloSimulator SHALL skip chart and Markdown report generation. WHEN `registry_db_path` is `None`, THE MonteCarloSimulator SHALL skip SQLite persistence and set the `persisted` field on the returned `MonteCarloResult` to `False`.
5. THE MonteCarloSimulator SHALL be importable from `src/backtest/monte_carlo` without triggering imports of `plotly`, `kaleido`, or `scipy` at module level. These SHALL be imported lazily within the methods that need them.

---

### Requirement 15: Pydantic Result Models

**User Story:** As a developer, I want typed, validated Pydantic models for all MC outputs, so that downstream consumers can parse and validate results reliably.

#### Acceptance Criteria

1. THE MonteCarloSimulator SHALL define the following frozen Pydantic models with `model_config = {"frozen": True}`:
   - `MonteCarloResult`: root model containing all simulation outputs (fields defined in criterion 2).
   - `RuinProbability`: containing `threshold_pct` (float, gt=0.0, le=100.0) and `probability` (float, ge=0.0, le=1.0).
   - `DrawdownDistribution`: containing `mean` (float | None), `std` (float | None), `median` (float | None), `iqr_low` (float | None — 25th percentile), `iqr_high` (float | None — 75th percentile), `min_dd` (float | None — smallest per-iteration max drawdown), `max_dd` (float | None — largest per-iteration max drawdown). All seven fields SHALL be subject to the NaN/infinity-to-None validator defined in criterion 3.
2. THE `MonteCarloResult` model SHALL contain the following fields with the specified types and constraints: `run_id` (str, UUID4), `strategy_name` (str, min_length=1, max_length=64, pattern `^[a-z][a-z0-9_]*$`), `method` (Literal["bootstrap", "permutation", "block_bootstrap", "parametric"]), `equity_mode` (Literal["additive", "multiplicative"]), `input_mode` (Literal["trades", "daily_equity"]), `n_iterations` (int, ge=10), `n_trades` (int, ge=5), `initial_capital` (float, gt=0), `percentiles_config` (list[float]), `ruin_thresholds_config` (list[float]), `percentile_results` (dict[str, dict[float, float | None]] — metric name to percentile-value mapping), `ruin_probabilities` (list[RuinProbability]), `drawdown_distribution` (DrawdownDistribution), `original_metrics` (dict[str, float | None]), `summary_stats` (dict[str, dict[str, float | None]] — metric name to {stat_name: value}), `chart_paths` (list[str] — relative file paths, empty if charts not generated), `report_path` (str | None), `persisted` (bool), `duration_seconds` (float, ge=0.0), `created_at` (str — ISO 8601 UTC).
3. THE Pydantic models SHALL use a field validator (mode="before") that converts `float('nan')` and `float('inf')` to `None` on all `float | None` typed fields within `DrawdownDistribution`, and on the dict values within `percentile_results`, `original_metrics`, and `summary_stats`. THE validator SHALL NOT apply to fields that are always computable and required to be finite: `initial_capital`, `duration_seconds`, `RuinProbability.threshold_pct`, and `RuinProbability.probability`.
4. WHEN a `MonteCarloResult` is serialized to JSON via `model_dump_json()` and deserialized back via `model_validate_json()`, THE resulting model instance SHALL be equal to the original (round-trip integrity). WHEN deserializing, THE models SHALL accept string-encoded float keys in `percentile_results` inner dicts (JSON converts float keys to strings) and coerce them back to `float`, so the models MUST NOT use `model_config = {"strict": True}`.
5. THE Pydantic models SHALL be importable from `src/backtest/monte_carlo` without triggering imports of plotly, kaleido, or scipy at module level.

---

### Requirement 16: Trade Data Loading from Registry

**User Story:** As a researcher using the CLI, I want MC to automatically regenerate trade data for a strategy from the registry's stored parameters and historical data, so that I do not need to manually run a backtest first.

#### Acceptance Criteria

1. WHEN a strategy name is provided (via CLI `--strategy` or programmatic `strategy_name` parameter) without explicit `trade_pnls`, `trade_records`, or `daily_equity` arrays, the module-level `_regenerate_trade_data()` helper function SHALL regenerate the strategy's trade data by: (a) loading the strategy's `optimized_parameters` and `source_hash` from the `strategies` table in `strategy_registry.sqlite`, (b) locating the strategy class file in `src/strategy/implementations/` via the registry's strategy name, (c) loading historical price data from `ParquetStore` for the strategy's configured symbol(s) and bar size (read from the `metrics_json` column's metadata), (d) executing a single-pass backtest via `VectorbtAdapter.execute_vectorized()` with the strategy's optimized parameters to regenerate `equity_curve`, `trade_pnls`, and `trade_records` arrays. This matches the pattern used by `StressTestRunner._execute_simulation()` in `src/backtest/stress_test.py`.
2. THE MonteCarloSimulator SHALL validate the strategy name against the pattern `^[a-z][a-z0-9_]{0,63}$` BEFORE executing any SQL query. IF the name does not match, THEN THE MonteCarloSimulator SHALL raise a `ValueError` without touching the database.
3. IF the strategy name does not exist in the `strategies` table of `strategy_registry.sqlite`, THEN THE MonteCarloSimulator SHALL raise a `ValueError` identifying the strategy name and stating that no registry entry was found.
4. IF the single-pass backtest regeneration produces zero trades (empty `trade_pnls` array), THEN THE MonteCarloSimulator SHALL raise a `ValueError` stating that the strategy produced no trades with its optimized parameters on the available data, and suggesting that the user verify the strategy's data availability and parameter configuration.
5. THE MonteCarloSimulator SHALL load the strategy's bar size from the `bar_size` key within the `metrics_json` column of the `strategies` table to use for `MetricsCalculator` annualization. IF `--bar-size` (CLI) or `bar_size` (programmatic parameter) is explicitly provided, THEN the explicit value SHALL override the registry value. IF the `bar_size` key is absent from `metrics_json` and no explicit override is provided, THEN THE MonteCarloSimulator SHALL log a WARNING and default to `"5 mins"` for annualization.
6. Trade data regeneration SHALL be performed by a module-level helper function `_regenerate_trade_data()` in `src/backtest/monte_carlo.py`, NOT by the `MonteCarloSimulator` class itself. The helper SHALL accept: `strategy_name: str`, `system_config: SystemConfig`, `parquet_store: ParquetStore`, `registry_db_path: Path`, `implementations_dir: Path = Path("src/strategy/implementations")`. The `MonteCarloSimulator` constructor SHALL accept only `registry_db_path: Path | None` and `output_dir: Path | None` — it has zero knowledge of `ParquetStore`, `SystemConfig`, `VectorbtAdapter`, or strategy class resolution. The CLI handler calls `_regenerate_trade_data()` and passes the resulting arrays to `MonteCarloSimulator.run()`. Programmatic callers may either pass arrays directly or call `_regenerate_trade_data()` themselves.

---

### Requirement 17: Original Metrics Baseline

**User Story:** As a researcher, I want the MC report to include the original (unshuffled) backtest metrics alongside the MC distribution, so that I can see where the original result falls within the simulated range.

#### Acceptance Criteria

1. THE MonteCarloSimulator SHALL reconstruct the original (unshuffled) equity curve using the same `equity_mode` and `initial_capital` as the MC iterations, compute metrics on it via `MetricsCalculator.compute_all()` with the same `bar_duration_minutes` used for per-iteration metrics, and include the result in `MonteCarloResult.original_metrics`. THE metric keys in `original_metrics` SHALL be the same set of keys present in `percentile_results` (total return, maximum drawdown, Sharpe ratio, Sortino ratio, Calmar ratio, and — when in trade mode — win rate, profit factor, and number of trades).
2. THE Markdown report SHALL include the original metrics as a distinct "Original Backtest" column positioned as the first data column to the left of the percentile columns in the confidence interval table. IF an original metric value is `None`, THEN the cell SHALL display "N/A".
3. THE equity fan chart SHALL display the original equity curve as a solid line with opacity ≥ 0.9 and line width ≥ 2px, using a colour visually distinct from the percentile band shading, labelled "Original" in the chart legend, overlaid on the MC iteration bands.

---

## Non-Functional Requirements

### NFR-1: Performance

1. THE MonteCarloSimulator SHALL complete 1000 iterations of simple permutation on a 500-trade sequence in under 30 seconds (excluding chart rendering and SQLite I/O).
2. THE MonteCarloSimulator SHALL pre-allocate a 2-D NumPy array of shape `(n_iterations, n_trades)` for equity reconstruction rather than appending to lists, to minimize memory allocation overhead.

### NFR-2: Memory

1. THE MonteCarloSimulator SHALL store per-iteration equity curves as a single 2-D `float64` array `(chunk_size, n_data_points + 1)` per chunk (including the initial capital point), where `chunk_size` is bounded by NFR-7. For the common case of 10,000 iterations × 500 data points, the full matrix (~38 MB) fits in a single chunk. For larger iteration counts, memory usage is bounded at approximately 4 GB per chunk.
2. WHEN `n_iterations` exceeds 50,000, THE MonteCarloSimulator SHALL log a WARNING about memory implications.

### NFR-3: Cross-Platform

THE MonteCarloSimulator SHALL use `pathlib.Path` for all file system operations and SHALL run correctly on both Windows and Linux without OS-specific code.

### NFR-4: Headless Operation

THE MonteCarloSimulator SHALL operate fully headless with no GUI dependencies, no interactive prompts, and no display requirements.

### NFR-5: Logging

THE MonteCarloSimulator SHALL use `logging.getLogger(__name__)` with domain extra `{"domain": "[SYSTEM.DATA]"}` for all log output. No `print()` statements.

### NFR-6: Determinism

WHEN a `random_seed` is provided, THE MonteCarloSimulator SHALL produce byte-identical results across repeated invocations with the same inputs, seed, and Python/NumPy version. THE MonteCarloSimulator SHALL use `np.random.default_rng(seed)` exclusively for all random operations (no `np.random.seed()` global state).

### NFR-7: Memory Safety

1. WHEN `n_iterations × (n_data_points + 1) × 8` exceeds 4 GB (approximately 500,000 iterations × 1000 data points), THE MonteCarloSimulator SHALL process iterations in chunks rather than pre-allocating the full equity matrix. Each chunk SHALL contain at most `max(1, floor(4_000_000_000 / ((n_data_points + 1) * 8)))` iterations. Per-iteration summary metrics (total return, max drawdown, Sharpe, etc.) and per-iteration max drawdown values SHALL be accumulated across chunks into 1-D arrays. Percentile bands and fan chart display curves SHALL be computed from a sample of at most 10,000 stored equity curves selected uniformly from across all chunks.
2. THE MonteCarloSimulator SHALL log at INFO level when chunked mode is activated, reporting the chunk size and estimated number of chunks.

### NFR-8: Metrics Computation Efficiency

1. THE design phase SHALL define whether per-iteration metric computation uses the full `MetricsCalculator.compute_all()` or a lightweight subset method that computes only the MC-relevant metrics (total return, maximum drawdown, Sharpe ratio, Sortino ratio, Calmar ratio, win rate, profit factor, number of trades). The choice is a design decision — the requirement is that per-iteration metric overhead SHALL NOT exceed 50% of the total per-iteration time budget (resampling + equity reconstruction + metric computation) for 1,000 iterations on a 500-trade sequence.
2. THE resampling and equity reconstruction step alone (excluding metric computation) SHALL complete 1,000 iterations on a 500-trade sequence in under 2 seconds.

---

## Edge Cases & Failure Modes

| # | Edge Case | Expected Behavior |
|---|---|---|
| E1 | All trades have identical PnL (zero variance) | Permutation and bootstrap: all iterations produce identical equity curves. Confidence intervals collapse to single values. Ruin probability is 0% or 100% depending on sign. Parametric: std=0, log WARNING, all samples equal to mean. |
| E2 | Single winning trade + many losing trades | Risk of ruin may approach 100% for high thresholds. Report accurately. |
| E3 | Very few trades (exactly 5, the minimum) | Permutation has limited unique orderings (`5! = 120`). Log INFO that iteration count exceeds unique permutations if `n_iterations > 120`. Bootstrap with replacement does NOT have this limitation — each iteration independently resamples from the pool, producing up to `5^5 = 3125` distinct sequences. Produce results normally in both cases — duplicate iterations are valid for statistical sampling. |
| E4 | Extremely large trade PnL outlier | Additive mode handles correctly (linear cumsum). Multiplicative mode may produce extreme equity values if a single `return_pct` is very large. Bootstrap may amplify this if the outlier is drawn multiple times. No special handling — this reflects reality. |
| E5 | All trades are losses | Equity curve monotonically decreases. Ruin probability = 100% for sufficiently small thresholds. Report accurately. |
| E6 | `block_size` larger than trade count | Clamp to trade count, log WARNING. Each iteration is a copy of the original sequence (degenerate). |
| E7 | `n_iterations` = 10 (minimum) | Produce results with WARNING about statistical reliability for extreme percentiles. |
| E8 | `equity_mode="multiplicative"` with a trade having `return_pct = -1.0` (100% loss) | Equity reaches zero. Subsequent trades have no effect. Ruin probability for that iteration is 100%. |
| E9 | Registry has no trade data for the strategy | Raise descriptive error with remediation guidance. |
| E10 | Plotly/kaleido not installed | Skip chart generation, produce results and report without images. |
| E11 | SQLite write failure (locked DB, permission error) | Log ERROR, return results with `persisted=False`. |
| E12 | Parametric method with scipy not installed | Raise `ImportError` with message: "scipy is required for parametric simulation. Install via `uv add scipy`." |
| E13 | Strategy name with invalid characters | Reject before DB query via regex validation. |
| E14 | `ruin_thresholds_pct` with more than 100 entries | Raise `ValueError` stating maximum 100 thresholds. |
| E15 | Daily equity series with only 6 values (minimum — 5 daily changes) | Produces valid results but with WARNING about limited statistical power. Bootstrap and permutation both operate on 5 data points. |
| E16 | Daily equity series with constant values (zero variance in daily changes) | All iterations produce identical flat equity curves. Confidence intervals collapse. Log WARNING. |
| E17 | Daily equity series in multiplicative mode with a day-over-day drop of 100%+ | Raise `ValueError` per Requirement 6 AC 8. The daily percent change ≤ -1.0 makes multiplicative reconstruction undefined. |
| E18 | `--daily-equity-file` provided with trade data also available | Trade mode takes priority per Requirement 1 AC 11. Log WARNING that daily equity input is ignored. |
| E19 | `show_best_worst` exceeds half the iteration count | Clamp to `n_iterations / 2`, log WARNING. |

---

## Acceptance Criteria Summary

| ID | Criterion | Validation Method |
|---|---|---|
| AC-1 | Running `research.py monte-carlo --strategy X` with default settings (bootstrap method) produces a `monte_carlo_results` row and chart files | Integration test with fixture trade data |
| AC-2 | All four methods (bootstrap, permutation, block_bootstrap, parametric) produce valid `MonteCarloResult` models with correct field types | Unit tests per method with synthetic trade arrays |
| AC-3 | `--seed 42` produces identical results on repeated runs | Determinism test: two invocations with same seed, assert byte-equal results |
| AC-4 | Risk-of-ruin probability for a 100% loss threshold is 0% when all trades are profitable | Unit test with all-positive PnL array |
| AC-5 | Permutation preserves total PnL across all iterations (invariant property) | Property-based test: `sum(shuffled) == sum(original)` for random trade arrays |
| AC-5b | Bootstrap does NOT preserve total PnL (sampling with replacement changes the sum) | Property-based test: verify iteration sums vary across bootstrap iterations for non-trivial trade arrays |
| AC-6 | Block bootstrap produces sequences of exactly `n_trades` length | Property-based test across random block sizes and trade counts |
| AC-7 | Multiplicative mode raises `ValueError` when `trade_records` not provided (trade mode) | Unit test asserting exception |
| AC-8 | Chart generation degrades gracefully when plotly/kaleido unavailable | Unit test with mocked import failure |
| AC-9 | SQLite persistence degrades gracefully on write failure | Unit test with read-only DB path |
| AC-10 | Round-trip serialization: `MonteCarloResult` → JSON → `MonteCarloResult` produces equal objects | Property-based test with random valid results |
| AC-11 | Confidence intervals computed correctly: 50th percentile equals median of per-iteration metric values | Unit test comparing against `np.median()` |
| AC-12 | Empty or insufficient trade data raises `ValueError` with descriptive message | Unit tests for 0, 1, and 4 trades |
| AC-13 | Strategy name validation rejects invalid patterns before DB access | Unit test with SQL-injection-style input |
| AC-14 | Daily equity mode produces valid results with trade-level metrics excluded | Unit test with synthetic daily equity array; verify win_rate, profit_factor absent from `percentile_results` |
| AC-15 | Daily equity mode with fewer than 6 values raises `ValueError` | Unit test asserting exception for arrays of length 1–5 |
| AC-16 | Best/worst curve overlay correctly identifies the N highest and N lowest final-equity iterations | Unit test comparing identified curves against sorted iteration final equity values |
| AC-17 | Bootstrap method is the default when no `--method` is specified on CLI | Integration test: invoke without `--method`, verify result model's `method` field is `"bootstrap"` |
| AC-18 | Parameterized SQL used for all SQLite queries (no string formatting) | Code review + unit test asserting `?` placeholders in all SQL |
| AC-19 | Trade data regeneration via VectorbtAdapter produces valid arrays for MC consumption | Integration test: register a strategy, invoke MC with `--strategy`, verify trade_pnls/trade_records arrays are regenerated and simulation completes |
| AC-20 | Memory safety: chunked mode activates for large iteration counts | Unit test: n_iterations=100000, n_trades=100, verify chunked processing produces identical percentile results vs non-chunked baseline |
| AC-21 | `daily_equity[0]` positivity validation raises ValueError for zero/negative first value | Unit test with daily_equity starting at 0.0 and -100.0 |
| AC-22 | `--daily-equity-file` rejects files exceeding 100 MB | Unit test with oversized mock file |
| AC-23 | Parametric method works with daily equity input | Unit test: method="parametric", daily_equity provided, verify distribution is fitted to daily changes |
| AC-24 | Reservoir sampling retains exactly `_MAX_SAMPLED_CURVES` equity curves for large iteration counts | Unit test: n_iterations > _MAX_SAMPLED_CURVES, curve_sample_method="reservoir", verify exactly 10,000 curves retained |
