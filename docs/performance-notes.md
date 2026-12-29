# Development Notes — Performance Observations & Future Optimization Targets

This document captures runtime efficiency observations, structural patterns, and
optimization recommendations identified during feature implementation and code review.
Items are categorized by feature slice, impact level, and actionable recommendation.

Use this as a reference when profiling reveals bottlenecks or when revisiting modules
for structural improvement.

---

## Feature 3.1 — Vectorbt Screener & Parameter Sweep

Audit date: 2025-07-28

### Performance Observations

| # | Module | Item | Impact | Recommendation |
|---|--------|------|--------|----------------|
| 1 | `vectorbt_screener.py` `_compute_indicators()` | Per-column Python loop for parameterized indicators (iterates over each combo calling the indicator function with a different period value) | Low–Medium for large grids (10K+ combos) | **Acceptable.** Vectorizing across varying period values is mathematically impossible without homogeneous periods. The memory batching system bounds the inner loop size per batch. If profiling reveals this as a bottleneck, consider grouping combos by period value and computing once per unique period, then scattering results. |
| 2 | `vectorbt_screener.py` `_apply_time_in_bars()` | Python double-loop (bars x combos) for TimeInBars exit rule with entry suppression and forced exit placement | Medium for large grids with time-based exits | **Acceptable for research workload.** The sequential entry-state tracking requires per-bar decision logic that cannot be trivially vectorized. Could be accelerated via Cython or numba `@njit` in a future pass if profiling shows it dominates runtime on grids > 50K combos with TimeInBars rules. |
| 3 | `_numpy_fallback.py` `_run_numpy_fallback()` | Per-column loop calling `_simulate_single()` for each parameter combination | Expected — state-machine position tracking | **Acceptable.** This is the fallback path when vectorbt is unavailable. The state machine (FLAT/LONG/SHORT transitions with commission/slippage) requires sequential evaluation. When vectorbt IS available, its Rust engine handles this natively. The fallback exists for environments without numba/vectorbt. |
| 4 | `vectorbt_screener.py` `_sanitize_metrics()` | Originally used function-local `import math` on every call | Negligible (microseconds) | **Fixed** in audit follow-up. Now uses module-level `from math import isnan`. |
| 5 | `vectorbt_screener.py` `_prune_candidates()` | Originally used `win_rate` NaN as proxy for zero-trade detection | Negligible — functionally equivalent | **Fixed** in audit follow-up. Now checks `num_trades` directly for clearer intent and stricter semantics. |

### Structural Patterns

| # | Pattern | Location | Rationale |
|---|---------|----------|-----------|
| 1 | Two-layer metric architecture | `metrics.py` | METRIC_REGISTRY contains pure `(equity_curve, trade_pnls) -> float` functions. Metrics requiring structured trade records (durations, return %, time-in-market) are registered as NaN-returning stubs. MetricsCalculator overrides these stubs with actual values computed from the `trade_records` structured array. This keeps the registry interface uniform for polarity/weight lookups while supporting richer computation in the calculator. |
| 2 | Deferred vectorbt import | `vectorbt_screener.py` | All `import vectorbt` calls are function-scoped inside `_is_vectorbt_available()` and `_run_vectorbt_simulation()`. This ensures the module loads cleanly in environments without vectorbt installed (e.g., the live execution path never imports `src/backtest/` but this provides defense-in-depth). |
| 3 | Memory batching with 3x safety multiplier | `vectorbt_screener.py` `_partition_grid()` | Estimated memory = `(5 + n_indicators + 3) * grid_size * bar_count * 8 bytes * 3`. The 3x accounts for intermediate allocations during vectorbt's JIT compilation and Python object overhead. Grid is partitioned into batches where each fits within `max_memory_mb`. |
| 4 | Bar-size-aware annualization | `metrics.py` `MetricsCalculator._compute_annualized_metrics()` | Registry functions assume 252 bars/year (daily). The calculator overrides Sharpe, Sortino, Calmar, CAGR with correct scaling: `bars_per_year = (390 min/day / bar_duration_minutes) * 252`. This avoids systematic over/under-estimation of risk-adjusted returns for intraday bars. |
| 5 | Broadcast for non-parameterized indicators | `vectorbt_screener.py` `_compute_indicators()` | When an indicator has `param_key=""` (e.g., VWAP, OBV), it is computed once and `np.broadcast_to()` expands it across all combos — avoids redundant computation for indicators that don't vary with the parameter grid. |

### Scaling Boundaries (Current Architecture)

| Dimension | Comfortable Range | Stress Range | Breaking Point |
|-----------|------------------|--------------|----------------|
| Grid size (combos) | 1–50,000 | 50K–100K | >100K (config hard-cap) |
| Symbols per sweep | 1–20 | 20–50 | Memory-bound (per-symbol iteration) |
| Bar count (IS segment) | 100–10,000 | 10K–50K | RAM for 2-D arrays |
| Indicators per strategy | 1–5 | 5–10 | Linear memory growth |
| Concurrent sweeps | 1 (single-process CLI) | N/A | Architecture is single-sweep |

### Future Optimization Candidates (Not Yet Warranted)

These are deferred until profiling demonstrates need:

1. **Period-grouped indicator computation** — Group combos by unique period value, compute once per unique period, scatter results to columns. Reduces `_compute_indicators()` from O(combos) to O(unique_periods).

2. **Numba JIT for `_apply_time_in_bars()`** — Annotate the inner loop with `@numba.njit` for compiled execution. Requires numba as a dependency (already indirect via vectorbt when installed).

3. **Parallel symbol processing** — Use `concurrent.futures.ProcessPoolExecutor` to run multiple symbols concurrently in `research.py`. Currently sequential per-symbol. Would require ensuring ParquetStore reads are process-safe (they are — read-only file access).

4. **Streaming metric computation** — Instead of storing all equity curves in memory across batches, compute metrics immediately after each batch and discard curves. Would reduce peak memory for very large grids at the cost of inability to recompute.

---

## Conventions for Adding Entries

When adding observations from future feature audits:

```markdown
## Feature X.Y — [Feature Name]

Audit date: YYYY-MM-DD

### Performance Observations

| # | Module | Item | Impact | Recommendation |
|---|--------|------|--------|----------------|
| N | `file.py` `method()` | Description | Low/Medium/High | Acceptable / Fixed / Deferred |
```

- **Impact levels**: Low = <5% runtime contribution. Medium = 5–20%. High = >20% or memory-bound.
- **Recommendations**: "Acceptable" = known cost, architecturally correct. "Fixed" = resolved. "Deferred" = optimization candidate for future profiling pass.
