---
inclusion: fileMatch
fileMatchPattern: ".kiro/specs/**"
---

# Spec Phase Issues — Deferred Implementation Details

This file tracks architectural questions and implementation gaps identified during the steering file audit that MUST be resolved during the spec/design phase. These items do not require steering file changes — they require concrete implementation decisions during spec creation.

---

## 1. `on_bar()` / `on_tick()` Engine Dispatch Hooks — Define Signatures

**Context**: `product.md` BT-01 states these are "engine-level dispatch hooks that invoke `generate_signals()`" but their exact class, signature, and behavior are undefined.

**Spec must define**:
- What class hosts these methods (e.g., `StrategyRunner`, `StrategyDispatcher`)?
- Signature: `on_bar(strategy: BaseStrategy, bar: dict) -> SignalOutput | None`?
- How does the engine wrap `generate_signals()` with timing, error handling, and signal validation?
- How does the engine decide whether to call the strategy (bar completeness, warmup check)?

---

## 2. Capital Weight Binding Mechanism

**Context**: `config.yaml` defines `capital.strategy_weights: { strategy_a: 0.40 }` but the binding between config keys and runtime strategy instances is undefined.

**Spec must define**:
- Are weights matched by `BaseStrategy.name` property?
- What happens if a strategy's `name` doesn't appear in the weights config? (Reject activation? Zero allocation?)
- What happens if a weight key exists but no matching strategy is active? (Ignore? Warn?)

**Pre-decided resolution**: Weights MUST map by `BaseStrategy.name` property. If a strategy's name doesn't appear in the weights config, it MUST be rejected from activation (fail-fast). If a weight key exists with no matching active strategy, log a WARNING but do not fail.

---

## 3. Rate Limiter Parameters

**Context**: `tech.md` mandates a "shared async token-bucket rate limiter" for 50 msg/sec but provides no implementation parameters.

**Spec must define**:
- Bucket size (burst capacity): e.g., 50 tokens max?
- Refill rate: 50 tokens/second (strict) or sliding window?
- Behavior when bucket is empty: block (queue) or reject?
- Per-strategy fairness: round-robin or first-come-first-served?

---

## 4. Strategy State Persistence Table Schema

**Context**: `product.md` SL-01 says "Strategy state persisted in `live_state.sqlite`" but no table schema is defined for the lifecycle state machine (active/paused/disabled/etc.).

**Spec must define**:
```sql
CREATE TABLE strategy_state (
    strategy_name TEXT PRIMARY KEY,
    current_state TEXT NOT NULL,  -- active | paused | isolated | disabled | flattened
    previous_state TEXT,
    transition_reason TEXT,
    last_transition_at TEXT NOT NULL,
    isolation_count INTEGER DEFAULT 0,
    -- ... additional fields TBD
);
```

---

## 5. `synthetic` Flag — Storage and Access Pattern

**Context**: Placeholder bars include `"synthetic": True` but this field is not in the canonical OHLCV column list.

**Spec must define**:
- Is `synthetic` stored as a separate boolean column in the DataFrame?
- Is it stripped before passing to `generate_signals()` (strategy sees only OHLCV)?
- Is it preserved in Parquet storage or only in the live cache?
- How does `DataFrameAdapter.extract()` handle the extra column?

**Pre-decided resolution (revised — Track C audit, 2026-09-03)**: `synthetic` is stored as a boolean column in BOTH the live cache AND Parquet storage. The canonical schema is OHLCV (5 mandatory columns) + `synthetic` (1 optional column). `ParquetStore._validate_schema()` accepts DataFrames with or without the `synthetic` column. `DataFrameAdapter.extract()` picks columns by name — it returns only the requested OHLCV column, ignoring `synthetic`. Strategies can optionally access `data["synthetic"]` if they need to filter placeholder bars. Zipline bundle ingest drops the column during compilation.

Original resolution (overridden): "NOT written to Parquet storage" — overridden because irreversible normalization made it impossible to distinguish synthetic bars from real bars on re-download, and data quality reporting required the flag.

---

## 6. `regime_context` Field — Type and Schema

**Context**: `product.md` DR-08 requires a `regime_context` field in all drift analysis records but provides no type definition.

**Spec must define**:
- Type: `str | None` (enum label)? `dict | None` (structured context)?
- Possible values (when implemented): e.g., "trending", "mean_reverting", "high_volatility", "low_volatility"?
- Storage: column in `risk_events` table? Separate table?

---

## 7. `on_fill()` Responsibility Boundary

**Context**: `on_fill()` is abstract on BaseStrategy, but the example shows it as `pass`. The virtual ledger is updated by the execution engine, not the strategy.

**Spec must define**:
- Is `on_fill()` for strategy-internal bookkeeping (e.g., updating internal state, adjusting next signal)?
- Or is it purely informational (notification that a fill occurred)?
- Should it receive the full fill event dict or a typed Pydantic model?
- Can a strategy return instructions from `on_fill()` (e.g., "cancel remaining bracket")?

---

## 8. Reconnection — Historical Gap-Fill Ordering

**Context**: `data_integrity.md` Section 5 says gap-fill requests respect 11-second pacing. With 10 instruments, gap-fill takes ~110 seconds minimum.

**Spec must define**:
- Priority ordering: which symbols get backfilled first? (By strategy importance? Alphabetical?)
- Can strategies resume on a per-symbol basis as each symbol's gap-fill completes?
- Or must ALL symbols complete before ANY strategy resumes?
- What if the gap exceeds the maximum `reqHistoricalData` duration for the base interval?

---

## 9. Multi-Strategy Same-Symbol — Order Netting at Broker

**Context**: Strategies may hold opposing positions. IBKR reports net physical position.

**Spec must define**:
- Reconciliation formula: `sum(virtual_qty[symbol] for all strategies) == physical_qty[symbol]`
- Edge case: Strategy A long 100, Strategy B short 50 → physical = +50. Reconciliation passes.
- Edge case: Strategy A wants to sell 100 (flatten), but physical is only +50 (because B is short 50). Does the execution manager submit sell 100 (creating a net short of -50 physically)? Or does it cap at the physical position?
- Answer: Submit the full delta. The physical position reflects the algebraic sum. Selling 100 from A's virtual +100 results in physical going from +50 to -50 (which is correct: A flat, B still short 50).

---

## 10. Zipline-Reloaded Python 3.12+ Compatibility

**Context**: Docker was stripped. Zipline-reloaded historically required Python 3.11.

**Spec must verify**:
- Does the latest `zipline-reloaded` release support Python 3.12+?
- If not, what's the fallback? (Pin to a compatible fork? Use vectorbt-only for portfolio backtests?)
- Test this during environment setup before writing backtest specs.

---

## 11. `_atr()` Helper Method — Not Defined in Example

**Context**: The MACrossoverStrategy example in `strategy_generation.md` calls `self._atr(data)` but this method is never defined.

**Spec must define**:
- Is `_atr()` a private helper on the strategy class?
- Or should it call the indicator library: `from src.indicators.core import atr`?
- The example should be self-contained or reference the indicator library explicitly.

---

## Priority for Spec Phase

| Priority | Issue | Blocks |
|----------|-------|--------|
| P0 | #1 Engine dispatch hooks | All live execution specs |
| P0 | #2 Capital weight binding | Strategy activation spec |
| P0 | #10 Zipline compatibility | Backtest engine spec |
| P1 | #3 Rate limiter params | Gateway spec |
| P1 | #4 Strategy state table | State management spec |
| P1 | #7 on_fill() boundary | Execution manager spec |
| P1 | #8 Gap-fill ordering | Reconnection spec |
| P1 | #12 Drawdown config key | Config schema spec |
| P1 | #14 Dual timing mechanism | Computation budget spec |
| P2 | #5 Synthetic flag | Data layer spec |
| P2 | #6 regime_context | Drift analysis spec |
| P2 | #9 Multi-strategy netting | Reconciliation spec |
| P2 | #11 _atr() helper | Strategy example cleanup |
| P2 | #13 Lock in ID dispensers | Gateway/execution spec |
| P2 | #15 DI application context | Core architecture spec |
| P2 | #21 Cross-dataset stress testing | Feature 3.6 spec |
| P2 | #22 Ad-hoc strategy builder | Feature 3.7 spec |
| P2 | #23 Parameter sensitivity analysis | Feature 3.5b spec |
| P1 | #24 Research pipeline orchestrator | Feature 3.8 spec |
| P1 | #25 Agent review queue | Feature 3.8 / 7.1 spec |
| P1 | #26 Agent decision report | Feature 7.1 spec |
| P2 | #27 Correlation & portfolio fit analysis | Feature 3.9 spec |
| P1 | #28 CLI module extraction (research.py → src/cli/) | First Phase 4 feature that creates live.py |
| P0 | #29 Dual dispatch mode (tick-based vs historical-wake) | Feature 5.1 Strategy Dispatcher |
| P2 | #30 Theoretical performance monitor | Feature 8.4 spec |

---

## 12. Drawdown Config Key — Dual-Layer Model Annotation

**Context**: `product.md` config YAML has `drawdown_reference: "high_water_mark"` which implies a single reference. But `risk_management.md` Section 3 defines TWO complementary layers: Daily Circuit Breaker (session-start equity) and Global Kill Switch (lifetime HWM).

**Spec must resolve**:
- Add a comment to the config YAML noting the dual-layer model explicitly.
- Consider splitting into two config keys: `risk.daily_circuit_breaker_reference: "session_start"` and `risk.kill_switch_drawdown_reference: "high_water_mark"`.
- Or keep the single key as the kill switch reference and document that the daily breaker always uses session-start (non-configurable).

**Recommended resolution**: Keep `drawdown_reference: "high_water_mark"` for the kill switch. Add `daily_drawdown_reference: "session_start"` as a separate key. Add YAML comments explaining the dual-layer model.

---

## 13. Lock in ID Dispensers — Threading Clarification

**Context**: Both `RequestIdDispenser` and `OrderIdDispenser` use `threading.Lock`. `tech.md` forbids `threading.Lock` for synchronization between the ibapi thread and asyncio coroutines. However, the dispensers ARE called from both threads (seeded from ibapi callback, allocated from asyncio).

**Resolution (pre-decided)**: This is ACCEPTABLE. The `threading.Lock` in the dispensers protects ID allocation state only — it does not synchronize application-level shared state (positions, orders, PnL). The tech.md rule targets application state corruption, not low-level atomic counters. The spec should document this exception explicitly with a code comment.

**Spec must include**: A comment in the dispenser implementation: `# threading.Lock acceptable here: protects atomic counter, not application state (see tech.md §2 exception)`

---

## 14. Dual Timing Mechanism — `perf_counter_ns()` + `asyncio.wait_for()`

**Context**: `strategy_generation.md` Section 8 uses `time.perf_counter_ns()` for precise measurement and escalation logic. `tech.md` mandates `asyncio.wait_for()` for computation budget enforcement. The relationship between these two mechanisms is unclear.

**Resolution (pre-decided)**: They serve complementary purposes:
- `time.perf_counter_ns()` — precise measurement AFTER execution completes. Used for the escalation state machine (consecutive violation counting, warn → disable progression).
- `asyncio.wait_for(timeout=budget_ms * 2 / 1000)` — hard kill at 2× budget. Prevents infinite loops or deadlocks from hanging the event loop entirely. This is the safety net, not the primary measurement.

**Spec must codify**:
```python
# Primary: measure actual execution time for escalation logic
start = time.perf_counter_ns()
try:
    result = await asyncio.wait_for(
        strategy_dispatch(strategy, data),
        timeout=budget_ms * 2 / 1000  # Hard kill at 2x budget (safety net)
    )
except asyncio.TimeoutError:
    # Hard kill triggered — immediate disable, no escalation needed
    ...
elapsed_ns = time.perf_counter_ns() - start
# Feed elapsed_ns to ComputationBudgetEnforcer for escalation logic
```


---

## 15. Dependency Injection — Application Context Pattern

**Context**: The OOP rules mandate constructor injection for all core logic classes. In practice, passing config, database connections, queue references, and notifiers through 4+ layers of constructors can become verbose and painful during initial development.

**Spec must evaluate**:
- If DI friction becomes excessive during the first feature spec, introduce a lightweight `AppContext` dataclass that bundles shared dependencies into a single injectable container.
- The `AppContext` is still injected via constructor (not a global singleton) — it just reduces parameter count.
- This is a spec-phase decision: only introduce if the first 2-3 specs reveal excessive constructor boilerplate.

**Proposed pattern (if needed)**:
```python
from dataclasses import dataclass
import sqlite3


@dataclass(frozen=True)
class AppContext:
    """Lightweight dependency container — injected, not global.

    Bundles shared infrastructure dependencies to reduce constructor
    parameter count without sacrificing testability.
    """
    config: SystemConfig
    live_state_db: sqlite3.Connection
    audit_db: sqlite3.Connection
    janus_queue: janus.Queue
    order_id_dispenser: OrderIdDispenser
    request_id_dispenser: RequestIdDispenser
    notifier: TelegramNotifier | None
```

**Decision criteria**: If any class constructor exceeds 6 parameters of shared infrastructure, consider bundling into `AppContext`. Strategy-specific dependencies (data queues, per-strategy config) remain as separate parameters.

**Resolved (Track C audit, 2026-09-03)**: Adopted for Phase 4 live path only. The research path's `ResearchPipeline` constructor (5 params) is manageable without bundling. The live path (Phase 4) will have ~12 shared dependencies (`config`, `janus_queue`, `order_id_dispenser`, `request_id_dispenser`, `audit_db_path`, `state_db_path`, `notifier`, etc.) — this triggers the 6-parameter criterion. The spec for Feature 4.1 SHOULD introduce a `LiveContext` frozen dataclass bundling these shared infrastructure dependencies. `LiveContext` is constructor-injected (not a global singleton), frozen (immutable), and mockable (construct a test context with mock fields). Strategy-specific dependencies remain separate parameters.


---

## 16. Position Sizing Evaluation — Strategy Registry Convergence

**Context**: Feature 3.1 produces `optimized_params.json` as interim parameter handoff. The Position Sizing Evaluation framework (`position_sizing_evaluation.md`) requires a unified Strategy Library in `strategy_registry.sqlite` with optimized parameters, sizing rule selection, and adjusted metrics stored per-strategy.

**Spec must resolve (during Features 3.3/3.4)**:
- Migrate `optimized_params.json` contents into the `strategies` table as a JSON column (`optimized_parameters`).
- Add schema extensions: `selected_sizing_rule`, `sizing_parameters`, `sizing_adjusted_metrics`, `oos_split_ratio`, `oos_bar_count`.
- Define the migration path: Feature 3.4 writes optimized params directly to the DB; `optimized_params.json` is no longer generated.
- Feature 3.4b implements the sizing evaluation engine reading from and writing back to the registry.

**Pre-decided resolution**: `optimized_params.json` is formally deprecated. The Strategy Registry DB is the single source of truth. Four sizing rules (Fixed Fractional, ATR-Scaled, Volatility Targeting, Fractional Kelly) are hardcoded — no plugin discovery. Sizing evaluation runs OOS-only using the same temporal split from the original screening run.

---

## 17. Position Sizing — OOS Data Access Pattern

**Context**: The sizing evaluator needs access to the OOS data slice for a previously-screened strategy. The screener stores the `oos_split_ratio` in metadata but does not persist the actual OOS DataFrame.

**Spec must resolve (during Feature 3.4b)**:
- The sizing evaluator reconstructs the OOS slice by: loading full data from ParquetStore + applying the same `floor(N * (1 - oos_split_ratio))` split.
- This requires the ParquetStore data to be unchanged between screening and sizing evaluation.
- If data was appended (new bars downloaded), the split index must be recomputed from the ORIGINAL bar count stored in the registry (`oos_bar_count` column preserves this).
- The evaluator MUST NOT use data beyond what was available at screening time.

---

## 18. Position Sizing — Stop-Loss Distance Requirement

**Context**: Fixed Fractional and ATR-Scaled sizing rules require a stop-loss distance per entry signal. The current screener's signal rules (CrossAbove, ThresholdAbove, TimeInBars) don't produce stop-loss information.

**Spec must resolve (during Feature 3.4b)**:
- Option A: Use ATR at entry bar as a synthetic stop distance (configurable multiplier).
- Option B: Require strategies to define a `stop_distance_atr_multiplier` parameter.
- Option C: The sizing evaluator computes ATR internally and uses it as the default stop distance for all rules that need it.

**Recommended resolution**: Option C. The sizing evaluator computes ATR(14) on the OOS price data and uses `entry_price - ATR * multiplier` as the implied stop distance. The ATR period and multiplier are configurable parameters of the sizing evaluation, not of the original strategy.


---

## 19. Backtest Report Visualization Engine — Vectorbt vs Matplotlib/Plotly

**Context**: `product_requirements.md` lists `matplotlib`/`plotly` as dependencies for "Report plots" (RP-01, RP-02). Feature 3.5 (`src/backtest/reporting.py`) generates Markdown reports. However, vectorbt (now installed with Rust engine) provides native plotly-based portfolio charts that are superior for this use case.

**Pre-decided resolution**: Use **vectorbt's built-in plotting** as the primary visualization engine for Feature 3.5. Rationale:

1. Vectorbt charts (`pf.plot_cum_returns()`, `pf.plot_drawdowns()`, `pf.plot_trades()`, `pf.plot_underwater()`) are already portfolio-aware — no manual data munging needed.
2. Vectorbt uses plotly internally, so plotly remains the rendering backend (consistent with the dependency list).
3. The Rust engine produces a `vbt.Portfolio` object directly, making chart generation a one-liner.
4. Parameter sweep heatmaps (`pf.total_return().vbt.heatmap()`) provide visual grid search results with zero custom code.
5. Zipline-reloaded has NO built-in reporting tools (historically relied on the unmaintained `pyfolio` library).

**Spec for Feature 3.5 must include**:
- Re-instantiate `vbt.Portfolio` from top-N parameters (use stored signals + close data).
- Generate static HTML charts via plotly's `write_html()` or `write_image()` (PNG for Markdown embedding).
- Standard chart set per candidate: equity curve, drawdowns, underwater plot, trade markers on price, parameter heatmap.
- Charts saved to `research/reports/{strategy_name}/{symbol}/` alongside the Markdown report.
- Headless rendering only — no `fig.show()` calls (tech constraint: fully headless system).
- `matplotlib` retained as fallback for environments where plotly is unavailable, but vectorbt/plotly is the default path.

**Additional vectorbt features to leverage in 3.5**:
- `pf.stats()` — cross-validate against our `MetricsCalculator` output in the report.
- `pf.trades.plot()` — individual trade visualization with entry/exit markers.
- `pf.drawdowns.plot()` — drawdown period highlighting.
- Multi-column portfolio plots for comparing parameter combinations side-by-side.
- `pf.plot_cum_returns()` — cumulative equity curve with benchmark overlay.
- `pf.plot_underwater()` — underwater equity plot (time spent in drawdown).
- `pf.plot_value()` — portfolio value over time.
- `pf.plot_cash_flow()` — cash in/out flow visualization.
- `pf.plot_orders()` — order markers on price chart (size, direction).
- `pf.plot_trade_pnl()` — per-trade PnL bar chart (winners vs losers).
- `pf.plot_position_pnl()` — position-level PnL breakdown.
- `pf.plot_gross_exposure()` / `pf.plot_net_exposure()` — exposure over time.
- `pf.total_return().vbt.heatmap()` — 2-D parameter grid heatmap (fast_period × slow_period).
- `pf.sharpe_ratio().vbt.heatmap()` — Sharpe ratio across parameter grid.
- `pf.max_drawdown().vbt.heatmap()` — drawdown heatmap for parameter sensitivity.
- `pf.plots()` — full tearsheet-style multi-panel figure (configurable subplots).
- Trade duration distribution histograms via `pf.trades.records_readable["Duration"]`.
- Return distribution plots (histogram + KDE of per-bar or per-trade returns).

**What NOT to use from vectorbt for reporting**:
- Don't replace our `MetricsCalculator` with `pf.stats()` — keep ours as the authoritative metrics source (bar-size-aware annualization, per-share commission model).
- Don't use vectorbt's parameter optimization workflow — keep our `ParameterSpace` → `build_param_grid` pipeline (more flexible, supports short rules, exact commission model).



---

## 20. Universe/Factor Strategy Support — Multi-Instrument Signal Generation

**Context**: The current `BaseStrategy` interface is designed for single-instrument signal generation: one symbol in → one signal out. Factor-based equity strategies (momentum, value, quality) require scanning a universe of 500+ instruments and outputting a target portfolio of ~20 positions. This is a fundamentally different signal generation pattern that coexists with, but does not replace, the single-symbol path.

**Key constraints**:
- Rebalance frequency: daily/weekly/monthly only (no real-time tick subscription needed for universe)
- Universe size: up to 500 instruments as input
- Output: target portfolio weights/positions for ~20 instruments
- Live execution: batch delta orders at scheduled times (no per-trade SL/TP brackets)
- Data source: EOD Parquet data (no live feed subscriptions for the full universe)
- Must coexist with single-symbol strategies in the same live process

**Architecture decisions (pre-decided)**:
1. **Additive, not replacement**: New `BaseUniverseStrategy` ABC alongside existing `BaseStrategy`. Both active in the same system.
2. **Strategy interface**: `generate_portfolio(universe_data: dict[str, pd.DataFrame]) -> PortfolioTarget` where `PortfolioTarget` contains `positions: dict[str, float]` (symbol → target weight).
3. **Scheduled wake model**: Same pattern as Daily strategies (scheduled single-wake at configured time). No continuous event loop for universe strategies.
4. **No live feed requirement**: Universe strategies read from ParquetStore (historical EOD data refreshed daily via download). Avoids the 100 concurrent market data line cap (CT-04).
5. **Batch delta execution**: Compare target weights vs current positions (virtual ledger), compute net deltas, submit orders through existing rate limiter. No bracket enforcement for universe strategies.
6. **Portfolio-level risk** (not per-trade): Max position weight, max sector concentration, existing account-level kill switch. Per-trade SL/TP exempted for factor strategies.
7. **Computation budget**: Relaxed for universe strategies (10-30s acceptable) vs 100ms for single-symbol bar-by-bar strategies.
8. **Backtest path**: New `UniverseBacktestAdapter` feeds full universe DataFrames to `generate_portfolio()`, simulates periodic rebalances, tracks turnover and transaction costs.

**Impact on existing features (guard rails for Phase 4-5 specs)**:
- Feature 5.1 (Strategy Dispatcher): MUST allow "no market data feed subscription" as valid config for universe strategies. Dispatch triggered by scheduler, not by bar close.
- Feature 4.4 (Execution Manager): MUST NOT hardcode bracket requirement as universal. Policy should be configurable per strategy type.
- Feature 4.5 (Virtual Ledger): Already supports multiple symbols per strategy — no change needed.
- `strategy_symbols: dict[str, str]` pattern in backtest: Universe strategies map to a list, not a single symbol.

**Spec targets**: Phase 8 (after Phase 7). Three feature specs:
- 8.1: `BaseUniverseStrategy` interface + `UniverseBacktestAdapter` + registry integration
- 8.2: Universe live execution path (scheduled wake, delta computation, batch orders)
- 8.3: Portfolio-level risk policy (weight limits, sector caps, rebalance constraints)

**Priority**: P1 — Must be considered during Features 4.x and 5.x design to avoid hardcoding single-symbol assumptions.


---

## 21. Cross-Dataset Strategy Stress Testing — Multi-Environment Validation

> **Superseded**: The authoritative contract is `.kiro/specs/cross-dataset-stress-testing/`.
> Treat the text below as historical planning context, not a live contract.

**Context**: After a strategy passes evaluation (status `"evaluated"` in the Registry DB), the operator may want to stress-test it against different market environments before promoting to live. This means running the same strategy with its optimized parameters against alternate datasets: different time periods, different bar sizes, different symbols, or different market regimes (e.g., 2020 crash, 2022 bear market).

**Current state**: The `SweepEngine` and `VectorbtAdapter` already support arbitrary `symbols`, `bar_size`, `start_date`, `end_date` arguments. However, there is no first-class workflow for "take an evaluated strategy from the registry and re-run it on a completely new dataset." The current pipeline assumes a linear screen → evaluate → promote flow.

**What's needed (Feature 3.6)**:
- A `StressTestRunner` class that: loads a strategy's optimized parameters from the Registry DB, instantiates the strategy, runs it against user-specified alternate data (symbol/bar_size/date_range), computes full metrics via `MetricsCalculator`, and stores results in a new `stress_test_results` table (linked to strategy by name).
- CLI entry point: `research.py stress-test --strategy <name> --symbol <sym> --bar-size <size> --start <date> --end <date>`
- Registry schema extension: `stress_test_results` table storing N test runs per strategy (not overwriting the original OOS metrics).
- Dashboard integration (Feature 6.2): panel to select a strategy + dataset parameters and trigger a stress test, view comparison table of results across environments.

**Architecture decisions (pre-decided)**:
- Reuses existing `VectorbtAdapter` for simulation (no new engine).
- Results stored in a SEPARATE table (`stress_test_results`), not merged into the main `strategies` row. One strategy may have 0-N stress test records.
- Does NOT affect the evaluation pipeline outcome. A strategy can pass evaluation but fail stress tests — the operator decides whether to promote.
- No automatic promotion/demotion based on stress test results (operator judgment only).
- Dashboard route: `GET /stress-test/{strategy_name}` (form) + `POST /stress-test/{strategy_name}/run` (trigger).

**Spec target**: Feature 3.6 (after 3.5 Backtest Reporting). Depends on 3.4 (knows which strategies passed evaluation) and reuses 3.1 infrastructure (VectorbtAdapter, MetricsCalculator).

**Priority**: P2 — Not blocking any other feature. Can be built anytime after Feature 3.4 is complete. Dashboard panel deferred to Feature 6.2.

**Impact on Feature 3.4**: None. Feature 3.4's `EvaluationResult` with `status="evaluated"` is the trigger point for stress testing eligibility. No code change needed in 3.4.


---

## 22. Ad-Hoc Strategy Builder — Declarative Backtest Composition Without Strategy Class

> **Superseded**: The authoritative contract is `.kiro/specs/adhoc-strategy-builder/`.
> Treat the text below as historical planning context, not a live contract.

**Context**: The current backtesting pipeline requires a Python strategy class (`BaseStrategy` subclass in `src/strategy/implementations/`) to exist before any backtest can run. This creates friction for exploratory research: the operator must write and validate a `.py` file just to test a simple SMA crossover idea with specific parameters.

**User workflow (target)**:
1. From the dashboard: select indicators (SMA, EMA, RSI, etc.) from the indicator library
2. Configure parameters (periods, thresholds) via form inputs
3. Define entry/exit rules (cross_above, threshold_below, etc.) via dropdowns
4. Select dataset (symbol, bar size, date range)
5. Click "Run Backtest" → see full metrics + equity curve + trade list
6. If satisfied → "Save as Strategy" generates the `.py` file and optionally triggers a sweep

**Architecture decisions (pre-decided)**:
1. **Single module**: `src/backtest/adhoc_builder.py` — contains `AdhocBacktestRunner` class.
2. **Reuses existing infrastructure**: Constructs a `ParameterSpace` (from Feature 3.1) with single-value ranges, feeds it to `VectorbtAdapter.execute_vectorized()`, then runs `MetricsCalculator.compute_all()`.
3. **YAML input format**: The declarative strategy definition uses the same schema as `ParameterSpace` (indicators list, entry/exit rules, parameters dict) but with fixed scalar values instead of ranges. A YAML file or dashboard form produces this structure.
4. **No new ABC or interface**: `AdhocBacktestRunner` is a standalone orchestrator class, not a `BaseStrategy` subclass. It composes existing components.
5. **Optional strategy generation**: After a successful ad-hoc run, the operator can invoke a "promote to strategy class" function that generates a `.py` file from the declarative config (code template + parameter injection). This places the file in `src/strategy/implementations/` ready for `research.py sweep`.
6. **Results storage**: Ad-hoc results stored in a `adhoc_backtest_results` table in `strategy_registry.sqlite` (separate from the `strategies` table and `stress_test_results` table). Each run is a row with: config YAML hash, parameters, metrics, timestamp, symbol, bar_size, date_range.
7. **CLI entry point**: `research.py backtest --config research/my_idea.yaml --symbols AAPL --bar-size "5 mins" --start 20220101 --end 20241231`
8. **Dashboard integration (Feature 6.2)**: Form-based builder that POSTs a declarative config → triggers the runner → SSE streams progress → renders results.

**Key differences from Feature 3.1 (SweepEngine)**:
- No grid search — single fixed parameter combination only
- No IS/OOS split — runs on the full specified date range (exploratory, not evaluative)
- No ranking or pruning — just raw metrics for one configuration
- No strategy class required — declarative YAML/form input only
- No registry entry — results stored in a separate `adhoc_backtest_results` table

**Key differences from Feature 3.6 (Stress Testing)**:
- No prior strategy registration required — tests ideas that don't have a registry entry
- No comparison against baseline — this IS the baseline exploration
- Different table for results (`adhoc_backtest_results` vs `stress_test_results`)
- The output of a successful ad-hoc run can be PROMOTED to a strategy → sweep → evaluate flow

**Spec target**: Feature 3.7. Depends on 1.3 (indicators), 3.1 (VectorbtAdapter + ParameterSpace models), 2.2 (ParquetStore).

**Priority**: P2 — Enhances research workflow ergonomics. Not blocking any other feature. Can be built anytime after Feature 3.1.

**Impact on existing features**:
- Feature 3.1: No changes. AdhocBacktestRunner reuses `VectorbtAdapter` and `ParameterSpace` as-is.
- Feature 6.2 (Dashboard): Will consume this as a backend API for the strategy builder panel.
- Feature 7.1 (AI Generation): May use this as a "quick test" step before committing AI-generated strategies to the full pipeline.

---

## 23. Parameter Sensitivity Analysis — Quantified Parameter Surface Exploration

> **Superseded**: The authoritative contract is `.kiro/specs/parameter-sensitivity-analysis/`.
> Treat the text below as historical planning context, not a live contract.

**Context**: After a parameter sweep (Feature 3.1), the operator has a ranked list of top-N candidates but no structured analysis of HOW SENSITIVE performance is to parameter perturbation. A strategy with Sharpe=2.0 at `fast_period=10, slow_period=30` that drops to Sharpe=0.5 at `fast_period=11, slow_period=30` is dangerously fragile — this is a cliff-edge. Conversely, a strategy where Sharpe stays between 1.5-2.0 across `fast_period=[8,12]` has a robust parameter corridor.

**Current state**: The `SweepEngine --verbose` flag already exports the full parameter grid CSV with IS metrics for every combination. The infrastructure to compute this analysis exists (grid data + metrics); what's missing is the analytical layer that interprets the grid surface.

**Feature scope (3.5b)**:
- **Heatmap generation**: For 2-parameter strategies, produce 2-D heatmaps of each key metric (Sharpe, Sortino, max drawdown, profit factor) across the parameter grid. For 3+ parameter strategies, produce pairwise 2-D slices holding other params at their optimal values.
- **Stability scoring**: For each top-N candidate, compute metric variance within a ±N% neighborhood of its parameter values. A "stability score" (0-1) quantifies how flat the performance surface is around the optimum.
- **Cliff-edge detection**: Identify parameter values where a small perturbation causes a disproportionate metric drop (gradient exceeds configurable threshold). Flag these as warnings in the analysis output.
- **Parameter corridor identification**: For each parameter, compute the range over which the key metric stays above a configurable floor (e.g., "Sharpe > 1.0 for fast_period in [8, 14]"). Wider corridors = more robust.
- **Structured output**: Results stored as JSON in `research/sensitivity/{strategy_name}/{symbol}/` alongside heatmap images. Queryable from dashboard.

**Architecture decisions (pre-decided)**:
1. **Single module**: `src/backtest/sensitivity.py` — contains `SensitivityAnalyzer` class.
2. **Reuses grid data**: Reads the full-grid CSV from `--verbose` output OR re-runs the sweep grid on demand (via `VectorbtAdapter`). Does NOT require a new sweep — operates on cached results.
3. **vectorbt heatmaps**: Uses `pf.total_return().vbt.heatmap()`, `pf.sharpe_ratio().vbt.heatmap()` for 2-D visualizations (pre-decided in spec_phase_issues #19).
4. **NumPy gradient computation**: Cliff detection uses `np.gradient()` on the metric surface. No external optimization library.
5. **No new ABC**: `SensitivityAnalyzer` is a standalone orchestrator, not a polymorphic interface.
6. **Configurable thresholds**: Cliff-edge gradient threshold, stability neighborhood size (%), metric floor for corridor computation — all via config YAML or CLI args.

**CLI entry point**:
```
research.py sensitivity --strategy <name> --symbol <sym> --bar-size <size>
    [--metric sharpe]           # Which metric to analyze (default: sharpe)
    [--neighborhood-pct 10]     # % perturbation for stability scoring
    [--cliff-threshold 0.5]     # Gradient threshold for cliff detection
    [--corridor-floor 1.0]      # Metric floor for corridor identification
```

**Dashboard integration (Feature 6.2)**:
- Interactive parameter surface plot (3-D or contour) with hover tooltips
- Stability score badges on each evaluated strategy card
- Cliff-edge warnings highlighted in orange/red on the strategy detail panel
- Parameter corridor visualization (slider with "safe zone" highlighted)

**Deliverables**:
- `src/backtest/sensitivity.py` — `SensitivityAnalyzer` class
- Pydantic result models: `SensitivityResult`, `StabilityScore`, `CliffEdgeWarning`, `ParameterCorridor`
- CLI subcommand: `research.py sensitivity`
- Output storage: `research/sensitivity/{strategy_name}/{symbol}/` (JSON + PNG heatmaps)
- Integration with existing `MetricsCalculator` for metric computation

**Spec target**: Feature 3.5b. Depends on 3.1 (sweep grid data available).

**Priority**: P2 — Research workflow enhancement. Not blocking live execution or evaluation. Can be built after Feature 3.1 is complete (already done).

**Impact on existing features**:
- Feature 3.1: No changes. Reads its output (verbose CSV or SweepOutput JSON).
- Feature 3.5 (Reporting): Reports may optionally include a "sensitivity summary" section referencing 3.5b output.
- Feature 6.2 (Dashboard): Consumes sensitivity results for interactive parameter exploration panel.

---

## 24. Research Pipeline Orchestrator — Autonomous Agent-Compatible Pipeline Chaining

> **Superseded**: The API sketch, DDL, and architecture decisions below were pre-design intent.
> The authoritative contract is `.kiro/specs/research-pipeline-orchestrator/` (requirements.md,
> design.md, tasks.md — approved 2026-08). Key divergences: insert-only `pipeline_runs` rows
> (not overwrite), `llm.max_refinement_iterations` (not `agent.*`), expanded `PipelineResult`
> model with `candidate_results`. Treat the text below as historical context, not a live contract.

**Context**: The research workflow currently requires manual CLI invocations for each step: `sweep` → `portfolio` → `evaluate`. For AI agent operation (Feature 7.1) and operator convenience, a unified pipeline orchestrator is needed that chains these steps programmatically with configurable stop conditions, retry logic, and structured result reporting.

**The problem**: Each engine (`SweepEngine`, `ZiplinePortfolioEngine`, `EvaluationPipeline`) is correctly decoupled — they don't import each other. But there's no composition layer that connects them into an end-to-end automated workflow. An AI agent generating strategies needs to call a single function and get back a structured result indicating whether the strategy passed all quality gates.

**Feature scope (3.8)**:

### ResearchPipeline Class
- **Single module**: `src/backtest/pipeline.py`
- **Composition over inheritance**: Orchestrator that owns instances of `SweepEngine`, `ZiplinePortfolioEngine`, `EvaluationPipeline`. Does NOT subclass any of them.
- **Stateless per-invocation**: Each method call is a complete pipeline run. No mutable state carried between runs.
- **Agent-compatible**: Returns structured `PipelineResult` Pydantic model. No interactive prompts, no stdout printing, no sys.exit(). Errors raised as exceptions with full diagnostic context.

### API Surface
```python
class ResearchPipeline:
    def __init__(self, system_config, parquet_store, sweep_config, bundle_ingest): ...
    
    def run_full(
        self,
        strategy_class: type,
        symbols: list[str],
        bar_size: str,
        sec_type: str = "STK",
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        # Note: allocation_weights not used in pipeline mode — each candidate
        # runs with weight=1.0 (full capital, isolated simulation)
        initial_capital: float = 100_000.0,
    ) -> PipelineResult:
        """Full pipeline: sweep → zipline → evaluate. Returns structured result."""
    
    def run_screen_only(self, strategy_class, symbols, ...) -> SweepOutput:
        """Sweep only. For fast exploration / ad-hoc testing."""
    
    def run_from_sweep(self, sweep_output: SweepOutput, ...) -> PipelineResult:
        """Zipline + evaluate starting from existing sweep results."""
    
    def run_evaluate_only(self, strategy_name: str) -> EvaluationResult:
        """Re-evaluate a registered strategy with current config."""
    
    def run_adhoc(
        self,
        parameter_space: ParameterSpace,
        symbols: list[str],
        bar_size: str,
        sec_type: str = "STK",
        start_date: datetime | None = None,
        end_date: datetime | None = None,
    ) -> dict[str, float]:
        """Single-pass backtest with fixed params. Returns metrics dict.
        Used by AI agent for iterative refinement before sweep."""
    
    def run_sweep_with_reference(
        self,
        strategy_class: type,
        symbols: list[str],
        bar_size: str,
        reference_params: dict[str, float],
        **kwargs,
    ) -> SweepOutput:
        """Sweep that guarantees reference_params are included in the grid.
        Returns full SweepOutput with reference params marked."""
    
    def run_sensitivity(
        self,
        sweep_output: SweepOutput,
        metric: str = "sharpe",
    ) -> SensitivityResult:
        """Run parameter sensitivity analysis on completed sweep results."""
    
    def run_stress_test_scenarios(
        self,
        strategy_class: type,
        params: dict[str, float],
        scenarios: list[StressScenario],
    ) -> list[StressTestResult]:
        """Run stress tests across predefined scenarios for a single param set."""
```

### PipelineResult Model
```python
class PipelineResult(BaseModel):
    model_config = {"frozen": True}
    
    strategy_name: str
    pipeline_id: str                    # UUID for this run
    status: str                         # "approved" | "discarded" | "error"
    
    # Step results (None if step was skipped)
    sweep_result: SweepOutput | None
    zipline_metrics: dict[str, float | None] | None
    evaluation_result: EvaluationResult | None
    
    # Timing
    started_at: str                     # ISO 8601 UTC
    completed_at: str                   # ISO 8601 UTC
    total_duration_seconds: float
    
    # Agent feedback (why did it pass/fail?)
    summary: str                        # One-line human-readable verdict
    discard_reason: str | None          # If discarded, which evaluator triggered
```

### pipeline_runs Table (strategy_registry.sqlite)
```sql
CREATE TABLE IF NOT EXISTS pipeline_runs (
    pipeline_id TEXT PRIMARY KEY,
    strategy_name TEXT NOT NULL,
    status TEXT NOT NULL,               -- "approved" | "discarded" | "error"
    started_at TEXT NOT NULL,
    completed_at TEXT NOT NULL,
    duration_seconds REAL NOT NULL,
    config_snapshot TEXT NOT NULL,       -- JSON: evaluation thresholds, sweep config used
    sweep_metadata TEXT,                -- JSON: SweepMetadata from the sweep step
    evaluation_json TEXT,               -- JSON: full EvaluationResult
    error_message TEXT,                 -- Non-null only when status="error"
    FOREIGN KEY (strategy_name) REFERENCES strategies(strategy_name)
);
```

### CLI Entry Point
```bash
# Full autonomous pipeline — processes ALL top-N candidates from sweep through zipline + evaluate
research.py pipeline --strategy my_sma --symbols AAPL,MSFT --bar-size "5 mins" \
    --start 20210101 --end 20241231

# Override top-N for this run (default comes from sweep_config.yaml → selection.top_n)
research.py pipeline --strategy my_sma --symbols AAPL --top-n 3

# Resume from existing sweep (skip re-sweeping, run zipline + evaluate on stored top-N)
research.py pipeline --from-sweep research/optimized_params/my_sma_STK/5 mins/AAPL.json

# Full pipeline flag on sweep command (convenience alias for operators)
research.py sweep --strategy my_sma --symbols AAPL --full-pipeline

# Operator can also run each step manually (existing commands):
research.py sweep --strategy my_sma --symbols AAPL          # step 1: sweep only
research.py evaluate --strategy my_sma                       # step 3: evaluate only
```

### Multi-Candidate Flow
- The sweep produces `top_n` candidates (configurable via `sweep_config.yaml → selection.top_n`, default: 5)
- Each candidate is run through `ZiplinePortfolioEngine.run()` INDEPENDENTLY — one Zipline simulation per candidate with `allocation_weights={strategy_name: 1.0}` and full `initial_capital`
- Candidates are NOT simulated together as a portfolio. Each gets the full capital allocation as if it were the only strategy running. This produces standalone metrics reflecting real deployment conditions.
- Each candidate gets its own registry entry with authoritative Zipline metrics computed at 100% capital exposure
- The evaluation pipeline evaluates ALL candidates — some pass, some get discarded
- `PipelineResult` contains a `list[EvaluationResult]` (one per candidate) plus aggregate counts
- The `--top-n` CLI flag overrides the config value for a single run without modifying the YAML file
- Agent code can also override: `pipeline.run_full(..., top_n=3)`
- Performance note: N sequential Zipline simulations (one per candidate). For top_n=5, this is ~5× the single-strategy runtime. Acceptable for research path — no hard performance budget.

### Agent Integration (Feature 7.1 consumer)
```python
# How an AI agent uses this:
pipeline = ResearchPipeline(config, parquet_store, sweep_config, bundle_ingest)
result = pipeline.run_full(
    strategy_class=generated_strategy_class,
    symbols=["AAPL", "MSFT"],
    bar_size="5 mins",
    start_date=datetime(2021, 1, 1),
    end_date=datetime(2024, 12, 31),
)

if result.status == "approved":
    # Strategy passed all gates — stored in registry as "evaluated"
    # Operator can review on dashboard
    pass
elif result.status == "discarded":
    # Agent can read result.discard_reason and refine
    pass
```

**Architecture decisions (pre-decided)**:
1. **Composition only**: `ResearchPipeline` composes existing engines. It does NOT duplicate their logic. Each step delegates to the canonical engine class.
2. **No circular imports**: `pipeline.py` imports from `vectorbt_screener`, `zipline_portfolio_engine`, and `evaluation`. None of those import `pipeline.py`.
3. **Transaction boundary**: Each step commits its own results independently. A failure in step 3 (evaluate) does NOT rollback step 2 (zipline) — the registry has intermediate state that's still useful.
4. **Configurable step skipping**: If `allocation_weights` is None, the zipline step uses equal weights. If `--skip-zipline` is specified, the pipeline evaluates directly from sweep metrics (quick-path).
5. **Idempotent re-runs**: Running the pipeline twice on the same strategy overwrites the previous `pipeline_runs` row (same `strategy_name`). The registry `strategies` row is updated in-place per existing behavior.
6. **Error isolation per step**: If sweep succeeds but zipline fails, the sweep results are still persisted. The `PipelineResult` has `status="error"` with the error details.
7. **Stress test BEFORE Zipline**: Stress tests run on vectorbt metrics (fast, cheap) before the expensive Zipline step. Strategies that fail critical stress scenarios are abandoned before consuming Zipline compute. This is valid because stress tests assess regime survival (signal logic), not fill quality (execution mechanics). The <1% vectorbt-Zipline tracking error is irrelevant at the macro "does this survive a crash" level.
8. **Early abandonment with reporting**: The agent can abandon a strategy at any stage (refinement not converging, no stable params found, stress test failures). Every abandonment produces a structured report explaining what was tested and why it failed. Abandoned strategies are logged and placed in the review queue with `status="abandoned"` flag.
9. **Configurable iteration limit**: `config.yaml → agent.max_refinement_iterations` controls the maximum ad-hoc refinement cycles (default: 5, not hardcoded). The agent checks this budget before each iteration.

**Spec target**: Feature 3.8. Depends on 3.1 (SweepEngine), 3.3 (ZiplinePortfolioEngine), 3.4 (EvaluationPipeline).

**Priority**: P1 — Required for Feature 7.1 (AI Strategy Generation) to function autonomously. The AI generation loop needs a single function call to test a generated strategy end-to-end.

**Impact on existing features**:
- Feature 3.1: No changes. `SweepEngine` is consumed as-is.
- Feature 3.3: No changes. `ZiplinePortfolioEngine` is consumed as-is.
- Feature 3.4: No changes. `EvaluationPipeline` is consumed as-is (Task 11.2 auto-evaluate hook becomes a thin wrapper around `ResearchPipeline.run_full()`).
- Feature 7.1 (AI Generation): Primary consumer. The LLM refinement loop calls `ResearchPipeline.run_full()` and reads `PipelineResult.status` to decide whether to iterate.
- Feature 6.2 (Dashboard): Can display `pipeline_runs` table as "Recent Pipeline Runs" panel with status badges.


---

## 25. Agent Review Queue — Separation of Agent-Generated vs Operator-Authored Strategies

**Context**: Feature 7.1 (AI Strategy Generation) will produce strategies autonomously via the `ResearchPipeline` (Feature 3.8). When an agent-generated strategy passes all quality gates (sweep → zipline → evaluation), it should NOT automatically be treated the same as an operator-approved strategy. The operator must explicitly review and approve agent-generated strategies before they can be promoted to live execution.

**The problem**: The current `strategies.status` lifecycle is: `screened → evaluated → discarded`. There is no distinction between a strategy that an operator screened manually and one that an AI agent produced. Without separation, agent-generated strategies that pass evaluation could theoretically be promoted to live without human review — violating the safety principle that no strategy runs live without operator sign-off.

**Required changes (guard rails for current features)**:

### 1. Strategy Registry — Source Tagging
- Add a `source` field to the `strategies` table: `"manual"` | `"agent"` | `"adhoc"`
- All current features (3.1, 3.3, 3.4) default to `source="manual"` when writing to the registry
- Feature 3.8 (pipeline orchestrator) sets `source="agent"` when invoked programmatically by the AI generation loop
- Feature 3.7 (ad-hoc builder) sets `source="adhoc"` for exploratory runs

### 2. Agent-Specific Status: `"agent_review"`
- When the evaluation pipeline is invoked via the agent path (Feature 3.8 with agent context), passing strategies get `status="agent_review"` instead of `status="evaluated"`
- `"agent_review"` is a holding state: the strategy passed all quality gates but awaits operator sign-off
- Operator promotion: `agent_review → evaluated` (explicit dashboard button or CLI command)
- The evaluation pipeline itself doesn't need to change — the orchestrator (Feature 3.8) controls which status to write based on the invocation context
- **Abandoned status**: `"abandoned"` — agent determined the strategy is not worth pursuing. Placed in review queue with an abandonment flag and a short report explaining why.
- Abandoned strategies appear in the Agent Review Queue with a distinct visual indicator (grey/muted badge: "ABANDONED") so the operator can review the agent's reasoning but knows no promotion is expected.
- Operator can optionally "Resurrect" an abandoned strategy (reset status to `"screened"` for manual re-evaluation) or dismiss it permanently.

### 3. Dashboard Integration (Feature 6.2)
- "Agent Review Queue" panel: lists all strategies with `status="agent_review"`
- **Sortable metric columns**: Sharpe, Sortino, Max Drawdown, Calmar, Win Rate, Profit Factor, Num Trades, Stability Score (from sensitivity analysis). Operator can click column headers to sort.
- **Agent Decision Report** attached to each card: expandable section showing the agent's narrative summary (see spec_phase_issues #26)
- Each card shows: strategy name, source ("agent"), pipeline_id, key metrics, sensitivity stability score, stress test pass/fail indicators, complexity assessment badge
- Two action buttons per card: "Approve" (→ `status="evaluated"`, promotable to live) or "Reject" (→ `status="discarded"`, archived)
- Filtering: separate tabs for "My Strategies" (`source="manual"`) vs "Agent Suggestions" (`source="agent"`)
- Sorting: click any metric column to sort ascending/descending across all queued strategies
- Detail view: click a strategy card to see full metrics, equity curve chart, sensitivity heatmap, stress test scenario results, and the complete agent decision narrative

### 4. Live Promotion Guard
- Feature 5.x (Strategy Dispatcher / Capital Allocation): MUST check `status == "evaluated"` before activation
- Strategies with `status="agent_review"` are BLOCKED from live activation — same as `"screened"`
- This guard already exists implicitly (only `"evaluated"` → `"promoted"` → `"active"` in the lifecycle) but must be explicitly enforced when the agent path is added

**Impact on current features being built:**

| Feature | Impact | Action Required |
|---|---|---|
| 3.4 (Evaluation Pipeline) | None for now. The pipeline writes `status="evaluated"` or `"discarded"`. The distinction to `"agent_review"` is made by the CALLER (Feature 3.8), not the pipeline itself. | No code change. Document that the pipeline's status output is overridable by the orchestrator. |
| 3.8 (Pipeline Orchestrator) | Must accept a `source: str` parameter and pass the appropriate status to the evaluation step. | Add `source` parameter to `ResearchPipeline.run_full()` |
| 6.2 (Dashboard) | Must render the agent review queue panel. | Add route + template for agent review list |
| 7.1 (AI Generation) | Primary producer of `source="agent"` strategies. | Invoke pipeline with `source="agent"` |

**Schema change (deferred to Feature 3.8 or 7.1 — not needed in 3.4):**
```sql
-- Add source column to existing strategies table
ALTER TABLE strategies ADD COLUMN source TEXT NOT NULL DEFAULT 'manual';
-- Values: 'manual' | 'agent' | 'adhoc'

-- Status field extended values:
-- Existing: 'screened' | 'evaluated' | 'discarded'
-- New agent statuses: 'agent_review' | 'abandoned'
```

**Pre-decided resolution**: The `source` column and `"agent_review"` status are DEFERRED to Feature 3.8's spec. Feature 3.4 does not need to implement them. However, Feature 3.4's design must NOT hardcode `"evaluated"` as the only passing status — the status string should be parameterizable (passed via the orchestrator's calling context, not baked into the evaluation logic).

**Priority**: P1 — Must be considered during Features 3.8 and 7.1 design. Feature 3.4 needs awareness only (no code change, just architectural note).

---

## 26. AI Agent Decision Report — Structured Summary of Agent Research Decisions

**Context**: When an AI agent (Feature 7.1) produces a strategy from an academic paper, the operator needs to understand WHY the agent made specific decisions: what was changed from the paper, why certain parameters were chosen over others, what risks were identified, and how the strategy performed under stress. This report is the agent's "reasoning trace" that accompanies every strategy submitted to the review queue.

**Report structure (generated by the agent, stored as JSON + rendered as Markdown)**:

### 1. Source Attribution
- Paper title, authors, publication date (if from academic source)
- Core idea summary (1-2 sentences describing the paper's trading thesis)
- Link to source document (if available)

### 2. Implementation Decisions
- Original strategy from paper: indicators used, entry/exit rules, parameter values
- Modifications made by the agent and WHY each was made:
  - Entry rule changes (e.g., "added RSI filter because paper's raw crossover produced too many false signals in ranging markets")
  - Exit rule changes (e.g., "replaced fixed stop with ATR-based stop for volatility adaptation")
  - Filter additions (e.g., "added ADX > 20 regime filter to avoid trading in low-volatility consolidation")
  - Parameter adjustments from paper's original values with justification

### 3. Iteration History
- Number of refinement iterations before sweep
- Baseline metrics at each iteration (showing improvement trajectory)
- What was changed at each step and the metric impact

### 4. Parameter Sensitivity Assessment
- Stability score of the selected parameter set (from Feature 3.5b)
- Whether the selected params are in a stable corridor or near a cliff-edge
- Overfitting risk verdict: LOW / MEDIUM / HIGH with justification
  - LOW: broad stable corridor, metrics degrade gracefully
  - MEDIUM: moderate corridor width, some cliff-edges nearby
  - HIGH: narrow optimum, sharp degradation on perturbation
- Comparison: selected params vs. paper's original params (if different)

### 5. Complexity Assessment
- Number of indicators used (more = higher complexity)
- Number of entry/exit rules (more = higher overfitting risk)
- Number of filters added beyond the paper's original (0 = faithful reproduction)
- Complexity verdict: SIMPLE / MODERATE / COMPLEX with justification
- Warning flag if complexity exceeds configurable threshold (e.g., >3 filters added)

### 6. Stress Test Results & Regime Characterization

**Philosophy**: Stress tests are a CHARACTERIZATION tool, not a binary pass/fail gate. A strategy is NOT expected to maintain identical performance across all market regimes. The purpose is to understand behaviour — where it excels, where it underperforms, and whether it catastrophically collapses.

**Pass/Fail criteria (catastrophic collapse only)**:
- FAIL (auto-abandon): max drawdown exceeds configurable floor (e.g., >80%), OR zero signals generated for entire scenario period, OR equity drops below configurable survival threshold
- PASS (continue): everything else — underperformance, reduced Sharpe, wider drawdowns are acceptable IF the strategy doesn't collapse
- Thresholds configured via `config.yaml → agent.stress_test_thresholds`:
  ```yaml
  agent:
    stress_test_thresholds:
      max_drawdown_floor: -0.80      # collapse if exceeded (80% loss)
      min_trades_per_scenario: 1      # must generate at least 1 trade
      equity_survival_floor: 0.30     # collapse if equity drops below 30% of initial
  ```

**Performance commentary (agent-generated narrative per scenario)**:
- Table of scenarios with key metrics:
  | Scenario | Period | Sharpe | MaxDD | Avg DD Duration | Num Trades | Commentary |
  |----------|--------|--------|-------|-----------------|------------|------------|
  | COVID crash | 2020-02 to 2020-04 | 0.5 | -18% | 12 days | 8 | "Underperforms but survives. Entry frequency drops 40% — strategy becomes cautious in high-vol regime." |
  | 2022 bear | 2022-01 to 2022-12 | -0.2 | -30% | 45 days | 22 | "⚠️ Extended drawdown (45 days). Negative Sharpe but max DD within tolerance. Strategy continues trading but mean-reversion signals misfire in trending bear." |
  | Bull run | 2023-01 to 2024-06 | 1.8 | -8% | 4 days | 35 | "✓ Strong outperformance. Low drawdown, fast recovery. Strategy excels in low-vol trending conditions." |

**Agent commentary guidelines (encoded in agent prompt)**:
- **Flag extended drawdown duration**: If avg drawdown duration in any scenario exceeds 2× the primary evaluation period's avg drawdown duration → flag as "⚠️ Extended drawdown risk in [regime]"
- **Flag Sharpe degradation**: If scenario Sharpe drops below 0 → comment on why (signal logic breakdown in that regime)
- **Highlight outperformance**: If scenario Sharpe exceeds primary evaluation by >50% → comment positively ("Strategy excels in [conditions]")
- **Flag trade frequency collapse**: If num_trades drops below 25% of primary evaluation trade count → flag as "⚠️ Low signal generation in [regime] — strategy may become inactive"
- **Flag high correlation with regime**: If the strategy performs identically across all scenarios (±10% Sharpe variance) → comment that it may be regime-agnostic (positive) or that stress tests are not providing differentiation (neutral)
- **Comment on recovery speed**: If max drawdown recovery takes >2× the primary evaluation period's max DD duration → flag as "⚠️ Slow recovery — strategy may not suit operators with low drawdown tolerance"

**Aggregate stress characterization (bottom of section)**:
- "Best regime: [scenario name] — [why]"
- "Worst regime: [scenario name] — [why, but whether it's still within tolerance]"
- "Overall regime robustness: HIGH / MEDIUM / LOW" (based on variance of Sharpe across scenarios — low variance = regime-agnostic = HIGH robustness)
- "Minimum requirement check: PASS / FAIL" (only fails on catastrophic collapse thresholds above)

### 7. Final Verdict & Risks
- Agent's confidence level (LOW / MEDIUM / HIGH) in the strategy's live viability
- Top 3 risks identified (e.g., "sensitive to fast_period, narrow corridor", "poor performance in bear markets", "high complexity with 4 filters may indicate overfitting")
- Recommended next steps for the operator (e.g., "review stress test failures in 2022 bear market", "consider removing the volume filter to reduce complexity")

### 8. Abandonment Report (variant — produced when agent stops early)
- Trigger: agent decides to abandon after ANY stage (refinement, sweep, sensitivity, or stress test)
- Contains: which stage failed, metrics at time of abandonment, what was tried (iteration history), specific reason for stopping (e.g., "Sharpe never exceeded 0.3 after 5 refinement iterations", "all top-5 candidates showed HIGH overfitting risk on sensitivity", "failed 3/4 stress test scenarios")
- Shorter than a full decision report — sections 4-7 may be partially filled or absent depending on how far the agent got before abandoning
- Same Pydantic model (`AgentDecisionReport`) with a `status: "abandoned"` field and nullable sections

**Storage**:
- JSON blob stored in `pipeline_runs.agent_report_json` column (new column on the `pipeline_runs` table from Feature 3.8)
- Markdown rendering for dashboard display via Jinja2 template
- Also written to `research/reports/{strategy_name}/agent_decision_report.md` for offline reading

**Architecture decisions**:
1. The report is generated by the AI agent (Feature 7.1) AFTER the pipeline completes — it's the agent's output, not the pipeline's.
2. The pipeline provides all raw data (metrics, sensitivity results, stress test results, iteration history). The agent composes the narrative.
3. Report schema validated via Pydantic model (`AgentDecisionReport`) before storage.
4. The `pipeline_runs` table gets a new column: `agent_report_json TEXT` (NULL for manual pipeline runs).
5. Predefined stress test scenarios stored in `config.yaml → agent.stress_test_scenarios` (list of {name, start_date, end_date} objects). The operator configures which periods to test before launching the agent.

**Config for stress test scenarios (in config.yaml)**:

> **Note**: The `agent` config section shown below does not yet exist in `SystemConfig`.
> `max_refinement_iterations` is currently at `llm.max_refinement_iterations` (default: 3).
> The `agent` section keys below are proposed for Feature 7.1's spec phase —
> they will need to be added to `SystemConfig` and `product_requirements.md` config schema
> when that feature is specified.

```yaml
agent:
  stress_test_scenarios:
    - name: "COVID crash"
      start: "20200201"
      end: "20200430"
    - name: "2022 bear market"
      start: "20220101"
      end: "20221231"
    - name: "2023-2024 bull run"
      start: "20230101"
      end: "20240630"
  max_refinement_iterations: 5         # Configurable — agent checks this budget before each iteration
  complexity_warning_threshold: 3  # filters added beyond paper's original
  overfitting_stability_floor: 0.5  # stability score below this = HIGH risk
```

**Spec target**: Feature 7.1 (AI Strategy Generation). The report is produced by the agent, not by the pipeline infrastructure.

**Priority**: P1 — Integral part of the agent review workflow. Without the report, the operator has no way to understand agent decisions.

**Impact on current features**:
- Feature 3.4 (Evaluation Pipeline): No change. Produces `EvaluationResult` consumed by the report.
- Feature 3.5b (Sensitivity Analysis): Produces `SensitivityResult` consumed by the report.
- Feature 3.6 (Stress Testing): Produces `StressTestResult` consumed by the report.
- Feature 3.8 (Pipeline Orchestrator): Provides iteration history and raw pipeline data. Adds `agent_report_json` column to `pipeline_runs` table.
- Feature 6.2 (Dashboard): Renders the report as an expandable card section in the agent review queue.


---

## 27. Correlation & Portfolio Fit Analysis — Benchmark Regime Profiling & Strategy Redundancy Detection

**Context**: After a strategy is evaluated and stress-tested, the final question before promotion is: "How does this strategy fit into my existing portfolio?" A strategy with high correlation to an already-deployed live strategy provides no diversification benefit — it may be redundant. Conversely, a strategy with low/negative correlation to existing positions is highly valuable for portfolio construction. Additionally, correlating against benchmark indices reveals what market factors the strategy is exposed to.

**Two analysis modes**:

### Mode 1: Benchmark Correlation (Regime Profiling)
- Correlate the strategy's daily equity curve returns against benchmark indices
- Benchmarks: S&P 500, NASDAQ, Russell World Index, Bond Index, Gold
- Benchmark data stored in ParquetStore (same format as strategy data — downloaded via `research.py download`)
- Output: correlation coefficient per benchmark + interpretation (e.g., "moderate equity beta", "uncorrelated to safe-haven")
- Purpose: understand WHAT market factors drive the strategy's returns

### Mode 2: Strategy-to-Strategy Correlation (Portfolio Fit)
- Correlate the new strategy's daily equity curve returns against ALL existing strategies:
  - `status="active"` (live portfolio) — highest priority comparison
  - `status="agent_review"` or `status="evaluated"` (paper portfolio / candidates) — secondary comparison
- Requires same-period equity curves: if an existing strategy hasn't been backtested on the same period as the new candidate, a backtest is run for that period first (using stored optimized params from the registry)
- Output:
  - Pairwise correlation matrix (new strategy vs each existing)
  - Redundancy flag: r > 0.70 → "⚠️ HIGH correlation with [strategy] — potential redundancy"
  - Diversification flag: r < 0.20 → "✓ LOW correlation — good portfolio diversification"
  - Replacement suggestion: if r > 0.70 AND new strategy outperforms the correlated existing strategy on key metrics → "Consider replacing [old_strategy] with [new_strategy]"

### Same-Period Backtest Requirement
- To compute valid correlations, ALL strategies must have equity curves for the SAME time period
- The `CorrelationAnalyzer` checks if stored equity curves overlap with the new strategy's evaluation period
- If an existing strategy doesn't have a backtest for the required period: the analyzer runs a single-pass backtest (via `VectorbtAdapter`) with that strategy's stored optimal params on the same date range
- These comparison backtests are cached in a `correlation_backtests` table to avoid re-running
- The new candidate's equity curve comes from its most recent evaluation (already computed)

**Architecture decisions (pre-decided)**:
1. **Single module**: `src/backtest/correlation.py` — contains `CorrelationAnalyzer` class
2. **Correlation method**: Pearson correlation on daily log-returns of equity curves (`np.corrcoef` on daily returns series). Log-returns preferred over simple returns for statistical properties.
3. **Benchmark data**: Stored in ParquetStore under a dedicated `benchmarks` sec_type or prefixed symbols (e.g., `_SPX`, `_NDX`, `_RUA`, `_AGG`, `_GLD`). Downloaded via the existing `research.py download` infrastructure.
4. **Result storage**: `correlation_results` table in `strategy_registry.sqlite` — one row per (new_strategy, compared_strategy/benchmark) pair with: correlation coefficient, period, timestamp.
5. **Reuses VectorbtAdapter**: For same-period comparison backtests of existing strategies.
6. **No new ABC**: `CorrelationAnalyzer` is a standalone class composing existing components.
7. **Caching**: Comparison backtests cached per (strategy_name, symbol, bar_size, start_date, end_date) to avoid redundant computation.

**CLI entry point**:
```bash
# Full correlation analysis for a strategy
research.py correlation --strategy my_new_sma --symbols AAPL --bar-size "5 mins" \
    --start 20220101 --end 20241231

# Benchmark-only correlation
research.py correlation --strategy my_new_sma --benchmarks-only

# Strategy-to-strategy only (skip benchmarks)
research.py correlation --strategy my_new_sma --strategies-only

# Compare against a specific subset of existing strategies
research.py correlation --strategy my_new_sma --compare-to "live_rsi,live_macd"
```

**Programmatic API (consumed by ResearchPipeline and AI agent)**:
```python
class CorrelationAnalyzer:
    def __init__(self, parquet_store, registry_db_path, config): ...
    
    def run_benchmark_correlation(
        self,
        equity_curve: np.ndarray,
        period_start: datetime,
        period_end: datetime,
        bar_size: str = "1 day",
    ) -> BenchmarkCorrelationResult:
        """Correlate against all configured benchmark indices."""
    
    def run_strategy_correlation(
        self,
        strategy_name: str,
        equity_curve: np.ndarray,
        period_start: datetime,
        period_end: datetime,
        compare_statuses: list[str] = ["active", "evaluated", "agent_review"],
    ) -> StrategyCorrelationResult:
        """Correlate against existing strategies. Re-runs backtests if needed."""
    
    def run_full(
        self,
        strategy_name: str,
        equity_curve: np.ndarray,
        period_start: datetime,
        period_end: datetime,
    ) -> FullCorrelationResult:
        """Both benchmark + strategy correlation in one call."""
```

**Result models**:
```python
class BenchmarkCorrelation(BaseModel):
    model_config = {"frozen": True}
    benchmark_name: str          # "S&P 500", "NASDAQ", "Gold", etc.
    correlation: float           # Pearson r [-1.0, 1.0]
    interpretation: str          # Agent-generated one-liner

class StrategyCorrelation(BaseModel):
    model_config = {"frozen": True}
    strategy_name: str
    status: str                  # "active", "evaluated", "agent_review"
    correlation: float
    is_redundant: bool           # r > 0.70
    is_diversifying: bool        # r < 0.20
    replacement_candidate: bool  # redundant AND new outperforms old
    
class FullCorrelationResult(BaseModel):
    model_config = {"frozen": True}
    benchmark_correlations: list[BenchmarkCorrelation]
    strategy_correlations: list[StrategyCorrelation]
    highest_correlation: StrategyCorrelation | None  # most correlated existing strategy
    best_diversifier: bool       # True if no existing strategy has r > 0.50
    replacement_suggestions: list[str]  # strategy names that could be replaced
```

**Agent report integration (added to issue #26 section 6 or new section 6b)**:
- Benchmark correlation table with interpretations
- Strategy correlation matrix with redundancy/diversification flags
- Replacement suggestions with metric comparison
- Portfolio impact statement: "Adding this strategy would [increase/decrease] portfolio diversification because..."

**Pipeline ordering**: Correlation analysis runs LAST (after stress testing, after evaluation). It does not affect pass/discard decisions — it provides portfolio context for the operator's final promotion decision.

**Agent workflow step (updated)**:
```
... → stress test → zipline → evaluate → CORRELATION ANALYSIS → final report → agent_review queue
```

**Dashboard integration (Feature 6.2)**:
- Strategy detail view: "Portfolio Fit" tab showing benchmark correlation bars + strategy correlation matrix
- Redundancy warnings in the review queue card (badge: "⚠️ Redundant with [live_strategy]")
- Replacement suggestions panel: side-by-side metric comparison of new vs correlated existing strategy

**Config for benchmark symbols (in config.yaml)**:
```yaml
agent:
  benchmark_symbols:
    - name: "S&P 500"
      symbol: "_SPX"
      sec_type: "IDX"
    - name: "NASDAQ"
      symbol: "_NDX"
      sec_type: "IDX"
    - name: "Russell World"
      symbol: "_RUA"
      sec_type: "IDX"
    - name: "Bond Index"
      symbol: "_AGG"
      sec_type: "ETF"
    - name: "Gold"
      symbol: "_GLD"
      sec_type: "ETF"
  correlation_thresholds:
    redundancy_floor: 0.70       # r above this = redundant
    diversification_ceiling: 0.20 # r below this = good diversification
```

**Spec target**: Feature 3.9. Depends on 3.1 (VectorbtAdapter for comparison backtests), 3.6 (StressTestRunner integration), 2.2 (ParquetStore for benchmark data).

**Priority**: P2 — Research workflow enhancement. Required for complete agent reports (Feature 7.1) but does not block evaluation, stress testing, or pipeline orchestration.

**Impact on existing features**:
- Feature 3.4 (Evaluation Pipeline): No change. Correlation runs after evaluation.
- Feature 3.6 (Stress Testing): No change. Correlation runs after stress testing.
- Feature 3.8 (Pipeline Orchestrator): Adds `run_correlation()` method to `ResearchPipeline` API.
- Feature 7.1 (AI Generation): Agent invokes correlation analysis as the final step before report generation.
- Feature 6.2 (Dashboard): "Portfolio Fit" panel on strategy detail view.

---

## 28. CLI Module Extraction — `research.py` Refactor into `src/cli/`

**Context**: `research.py` is a 2,470-line monolith containing the argument parser (`_build_parser`, ~250 lines), 13 `_cmd_*` handler functions (50-150 lines each), and shared utilities (`_parse_date`, `_validate_bar_size`, `_build_pipeline`, `_auto_evaluate_after_sweep`, `_auto_report_after_sweep`, `_compute_default_sweep_dates`, etc.). When `live.py` is built (Phase 4), it will need several of the same utilities — date parsing, bar-size validation, config loading, possibly the pipeline builder.

**Resolution (pre-decided, Track C audit 2026-09-03)**: When the FIRST Phase 4 feature that creates `live.py` is specified (likely Feature 4.1), the spec MUST include a pre-task that extracts ALL CLI infrastructure from `research.py` into `src/cli/` — not just the subset `live.py` needs immediately:

1. **`src/cli/shared.py`** — ALL shared utilities: `_parse_date()`, `_validate_bar_size()`, `_compute_default_sweep_dates()`, `_build_pipeline()`, `_auto_evaluate_after_sweep()`, `_auto_report_after_sweep()`, `_print_pipeline_summary()`, and any other helper that is not specific to a single subcommand.
2. **`src/cli/research/`** — ALL command handlers moved from `research.py` (one module per subcommand or grouped logically): `_cmd_download`, `_cmd_update`, `_cmd_sweep`, `_cmd_evaluate`, `_cmd_report`, `_cmd_normalize`, `_cmd_sensitivity`, `_cmd_stress_test`, `_cmd_backtest`, `_cmd_pipeline`, `_cmd_correlation`, and the parser construction (`_build_parser`).
3. **`research.py`** — reduced to a thin entry point that imports `main` from `src/cli/research/` and calls it. For backward compatibility, `research.py` MUST re-export any names that existing tests import directly (e.g., `from research import _build_parser` must continue to work via re-export). This ensures zero test breakage.
4. **`live.py`** — built as a parallel thin entry point importing shared utilities from `src/cli/shared.py`.

**Backward compatibility rule (non-negotiable)**: The extraction MUST NOT break any existing test. If tests import names from `research.py` (e.g., `from research import _build_parser`, `from research import _parse_date`), `research.py` MUST re-export those names after the move so the import paths remain valid. The spec agent MUST run the full test suite after the extraction pre-task and before writing any new Phase 4 code. Zero failures is the gate.

`architecture.md` §2 already lists `src/cli/` in the project layout tree (added in Track C C-02).

**Why not do it now**: `research.py` works and is stable. The refactor is only justified when `live.py` needs the shared code — doing it now would be refactoring for its own sake.

**Spec agent instructions**: When specifying any Phase 4 feature that introduces `live.py`, check this issue and include the extraction as Task 0 (pre-task before any new code). The extraction is mechanical (move functions, update imports) and should not change any behavior. Verify with `python -m pytest tests/` after the extraction, before writing new Phase 4 code.

**Priority**: P1 — blocks on the first Phase 4 feature that creates `live.py`. The agent MUST NOT create `live.py` with duplicated utilities from `research.py`.



---

## 29. Dual Dispatch Mode — Tick-Based vs Historical-Wake Strategy Execution

**Context**: Feature 4.3 built the tick-based live data pipeline (`FeedManager` → `BarAccumulator` → `TimeframeAggregator`) which requires a continuous TWS connection during RTH to accumulate ticks into bars. This works on a dedicated server but is impractical for a personal-PC workflow where the operator starts the system near end-of-day, processes signals, submits orders, and shuts down. The operator needs both modes to coexist: tick-based for server deployment, and a lighter historical-wake mode for personal-PC use.

**The two modes**:

### Mode A: Tick-Based (Continuous Connection)
- System runs during RTH, connected to TWS.
- `reqMktData` streams ticks → `BarAccumulator` builds bars in real time → `TimeframeAggregator` folds to higher timeframes.
- Bars available ~0ms after bar close. Lowest latency.
- Staleness detection, placeholder generation, contiguity assertion all active.
- Required infrastructure: full `FeedManager` pipeline (Feature 4.3).
- Market data line slots consumed (100 concurrent cap, CT-04).

### Mode B: Historical-Wake (On-Demand Connection)
- Operator starts the system at any point during or after RTH.
- System connects, calls `reqHistoricalData` for each subscribed contract to fetch completed bars since last known bar.
- Downloaded bars fed directly into the strategy's rolling window — same `pd.DataFrame` schema, same `generate_signals()` interface.
- Higher timeframes aggregated from downloaded base bars using the same `TimeframeAggregator._fold()` logic (batch, not streaming).
- No `reqMktData` subscription needed — no market data line usage.
- After signal processing + order submission, system can disconnect.
- Pacing: 11-second delay per `reqHistoricalData` call per contract.

### Applicability by bar size

| Bar Size | Tick Mode (A) | Historical-Wake Mode (B) | Notes |
|----------|--------------|-------------------------|-------|
| 1 min | Recommended | Workable but tight — 11s pacing per contract eats into 60s bar budget | Mode B latency may cause missed execution windows |
| 5 mins | Ideal | Good — 11s pacing negligible vs 300s bar period | Mode B is practical for polling every 5 min |
| 15 mins+ | Works | Excellent — minimal overhead | Mode B polling every 15-60 min is trivial |
| 1 day | Overkill (78 bars of tick accumulation) | Ideal — one `reqHistoricalData` call | Mode B is the natural fit |

### Strategy code is mode-agnostic
The strategy receives the same `pd.DataFrame` with the same UTC DatetimeIndex and OHLCV + synthetic schema regardless of mode. `generate_signals()` cannot distinguish whether the bars came from live tick accumulation or a historical data request. This is by design — the strategy interface (`BaseStrategy`) is pure computation with no I/O awareness.

**Spec must define (during Feature 5.1 — Strategy Dispatcher)**:

1. **Config key**: `execution.dispatch_mode: "tick" | "historical_wake"` — selects which data acquisition path the dispatcher uses.
2. **Historical-wake dispatcher flow**: Connect → `reqHistoricalData` per contract (reuse `GapFillCoordinator` infrastructure or a simpler one-shot wrapper) → build rolling window DataFrame → call `generate_signals()` once per strategy → submit orders → optionally disconnect.
3. **Polling variant for intraday Mode B**: If `dispatch_mode == "historical_wake"` and strategy timeframe is intraday (5 min, 15 min, etc.), the dispatcher runs a periodic loop: sleep until next bar boundary → `reqHistoricalData` for latest bar → process signal → repeat. Sleep intervals aligned to bar period boundaries.
4. **Daily variant for Mode B**: Single-shot — fetch yesterday's daily bar (or aggregate from today's 5-min bars if after market close), invoke strategy once, done.
5. **Mixed mode**: If some strategies need tick-based (1-min scalper) and others need historical-wake (daily swing), the dispatcher should support per-strategy mode overrides. Default comes from config, but a strategy could declare its preferred mode. This avoids forcing the operator to run the full `FeedManager` pipeline when only daily strategies are active.
6. **Last-price for risk gates**: Mode B needs a mechanism for Gate 8 (price cap guard) — either fetch the latest quote via a snapshot `reqMktData(snapshot=True)` (one-shot, doesn't consume a market data line), or use the most recent bar's close as an approximation. Design trade-off to resolve in the spec.
7. **Mark-to-market for drawdown monitoring**: In Mode A, `get_last_price()` provides continuous MtM. In Mode B, MtM is only updated when historical bars are fetched. The spec must define whether kill-switch drawdown monitoring (KS-04) is relaxed in Mode B (checked only at bar fetch time) or whether a background `reqMktData` subscription is maintained for critical risk instruments even in Mode B.
8. **Graceful degradation**: If Mode B `reqHistoricalData` fails (pacing violation, IBKR outage), the dispatcher should log the failure and skip signal generation for that cycle rather than crashing. Strategies remain in their current state.

**Interaction with existing features**:
- **Feature 4.3 (this feature)**: Mode A uses the full pipeline. Mode B bypasses `FeedManager`/`BarAccumulator` entirely — uses `reqHistoricalData` directly (gateway method already exists from Task 0) + `TimeframeAggregator._fold()` as a batch utility.
- **Feature 4.4 (Execution Manager)**: Gate 8 price cap check needs a price source in both modes.
- **Feature 5.4 (Kill Switch)**: Drawdown monitoring in Mode B has reduced MtM frequency.
- **Phase 8 (Universe Strategy)**: Mode B for daily strategies is architecturally identical to the Universe Strategy scheduled-wake model (US-04, US-05). Consider sharing infrastructure.

**Pre-decided resolutions**:
- Both modes MUST be available in the same binary. No separate builds or entry points.
- The strategy interface is mode-agnostic — no `if dispatch_mode == ...` in strategy code.
- Mode B can reuse the `GapFillCoordinator`'s `reqHistoricalData` + pacing infrastructure where feasible, but the spec may choose a simpler one-shot wrapper if the gap-fill coordinator's reconnection-specific logic adds unnecessary complexity.

**Priority**: P0 — Must be resolved during Feature 5.1 (Strategy Dispatcher) spec. The dispatcher's entire design depends on which data acquisition mode is active.

**Impact on existing features**:
- Feature 4.3: No retroactive changes. Mode A uses it as-is. Mode B bypasses it.
- Feature 5.1: Primary consumer. The dispatcher must implement both paths.
- Feature 4.4: Must handle price-source differences between modes.
- Feature 5.4: Must handle reduced MtM frequency in Mode B.


---

## 30. Theoretical Performance Monitor — System-Wide Execution Quality Tracking

**Context**: During the Feature 8.2 specification session, the user requested a system-wide theoretical performance monitor that compares target orders (submitted limit prices and quantities) against actual fills (real fill prices and quantities) to measure execution quality, slippage, and the gap between theoretical and actual PnL. This was originally scoped within Feature 8.2 but was separated into its own feature because: (a) it applies to ALL strategy types (single-symbol and universe), not just universe strategies, and (b) it introduces its own SQLite table, CLI report, and dashboard panel that are independent of the universe execution path.

**What Feature 8.2 provides as foundation**: Feature 8.2 produces `rebalance_id`-tagged audit data in the existing `order_audit` table (every universe rebalance order is tagged with a UUID linking it to a specific rebalance cycle). This tagging mechanism is the data source that the performance monitor will consume.

**Feature scope (8.4)**:

### TheoreticalPerformanceMonitor Class
- **Module**: `src/execution/theoretical_monitor.py`
- **Composition**: Standalone class, receives `StatePersistence` (SQLite access) and `LiveContext` via constructor injection.
- **System-wide**: Invoked by both `UniverseRebalanceScheduler` (for universe strategies) and `StrategyDispatcher` (for single-symbol strategies).

### rebalance_cycles Table (live_state.sqlite)
`sql
CREATE TABLE IF NOT EXISTS rebalance_cycles (
    rebalance_id TEXT PRIMARY KEY,
    strategy_name TEXT NOT NULL,
    strategy_type TEXT NOT NULL,          -- "single_symbol" | "universe"
    timestamp TEXT NOT NULL,              -- ISO 8601 UTC
    target_portfolio_json TEXT,           -- JSON: PortfolioTarget.model_dump() for universe, SignalOutput.model_dump() for single-symbol
    submitted_orders_json TEXT,           -- JSON array: [{symbol, action, quantity, limit_price, order_id}]
    actual_fills_json TEXT,               -- JSON array: [{symbol, action, filled_qty, avg_fill_price, perm_id}]
    end_prices_json TEXT,                 -- JSON dict: {symbol: close_price} for PnL computation
    theoretical_pnl REAL,                -- Populated by finalize_day_pnl()
    actual_pnl REAL,                     -- Populated by finalize_day_pnl()
    slippage_bps REAL,                   -- ((theoretical_pnl - actual_pnl) / theoretical_notional) * 10000
    status TEXT NOT NULL DEFAULT 'pending' -- "pending" | "complete" | "partial" | "aborted"
);
`

### Data Capture Flow
1. On rebalance/signal cycle start: insert row with `status="pending"` and `target_portfolio_json`.
2. After order submission: update `submitted_orders_json` with full order set.
3. As fills arrive: incrementally update `actual_fills_json`.
4. When all orders reach terminal state (filled, cancelled, expired): set `status` to `"complete"` / `"partial"` / `"aborted"`.
5. After EOD data refresh: call `finalize_day_pnl(trading_date, close_prices)` to compute direction-aware theoretical/actual PnL and slippage.

### PnL Computation (finalize_day_pnl)
- **Theoretical PnL**: `+quantity * (close_price - limit_price)` for BUY, `+quantity * (limit_price - close_price)` for SELL.
- **Actual PnL**: `+filled_qty * (close_price - avg_fill_price)` for BUY, `+filled_qty * (avg_fill_price - close_price)` for SELL.
- **Slippage**: `((theoretical_pnl - actual_pnl) / theoretical_notional) * 10000` in bps. Zero if theoretical_notional is zero.
- Close prices sourced from ParquetStore after EOD refresh.

### Single-Symbol Strategy Integration
- For single-symbol strategies, one cycle = each `generate_signals()` invocation that produces a non-flat signal (`signal != 0`) and results in at least one order submission.
- `StrategyDispatcher` generates a `rebalance_id` (UUID4) at signal dispatch for single-symbol cycles.

### CLI Report (research.py execution-report)
- Subcommand: `research.py execution-report --strategy <name> [--start YYYYMMDD] [--end YYYYMMDD] [--summary]`
- Default: per-cycle table with date, strategy, type, orders, fills, theoretical PnL, actual PnL, slippage (bps), status.
- `--summary`: aggregate statistics across filtered cycles.
- Handler in `src/cli/research/commands.py`. Does NOT import from `src/execution/`.

### Dashboard Panel (Feature 6.2 integration)
- "Execution Quality" tab on the dashboard showing:
  - Running slippage per strategy (rolling average bps)
  - Fill rate per rebalance cycle (% of orders fully filled)
  - Theoretical vs actual equity curves side by side
  - Per-symbol slippage breakdown

### Architecture decisions (pre-decided)
1. **Append-only table**: `rebalance_cycles` rows are never deleted after insertion.
2. **Non-blocking**: If SQLite write fails, log WARNING and continue trading. The monitor is observational — it must never block the order path.
3. **Decimal PnL**: PnL computations use `decimal.Decimal` internally. Stored as REAL in SQLite (conversion at storage boundary).
4. **No backtest imports**: `src/execution/theoretical_monitor.py` does NOT import from `src/backtest/`.

**Spec target**: Feature 8.4 (after Feature 8.2 + 8.3). Depends on 8.2 (`rebalance_id` tagging in `order_audit`), 4.4 (ExecutionManager), 4.5 (VirtualLedger), 5.1 (StrategyDispatcher — for single-symbol integration).

**Priority**: P2 — Execution quality analysis. Not blocking live trading. Can be built any time after Feature 8.2 provides the `rebalance_id`-tagged audit data.

**Impact on existing features**:
- Feature 8.2: No changes. Produces `rebalance_id`-tagged `order_audit` rows consumed by this feature.
- Feature 5.1 (StrategyDispatcher): Will need a minor hook to generate `rebalance_id` per signal cycle and call the monitor. This is a small integration point, not a rearchitecture.
- Feature 6.2 (Dashboard): Consumes `rebalance_cycles` table for the Execution Quality panel.
