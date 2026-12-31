# Roadmap

What is built, what comes next, and what each feature depends on. Update this file when a feature is finished.

## Status (31 December 2026)

| Phase | State |
|---|---|
| 1 Foundation, 2 Data, 3 Backtesting | Built, except 3.4b position sizing evaluation (deferred, see `position-sizing-evaluation.md`) |
| 4 Gateway and execution, 5 Live strategies, 8 Universe strategies | Built. Daily and weekly strategies on US stocks and ETFs work end to end, against a simulated broker (`tests/e2e`) and on paper TWS, opening auction and universe rebalance included. London-listed funds too, except that their exits are not proven on paper yet (step 2 below). Intraday strategies are deferred |
| 9 Pre-dashboard enhancements | Built |
| 6 Operator interface | **Built for paper trading** on `claude/dashboard` (`docs/specs/dashboard/spec.md`, tasks 1 to 30), and proven end to end against a simulated broker. Left: the same on paper TWS (task 20), conversion orders on the Currency page, and paper and live side by side (tasks 31 and 32) |
| 7 AI generation | Not started, optional |

Also required by the rules but not built: named pipe or socket kill switch trigger (KS-03, only the lockfile exists), a limit on margin (RM-05, shown on the Risk page only), and per-instrument limits (`risk.strategy_limits`).

## Recommended order from here

The live path repair (`docs/specs/live-path-wiring/spec.md`) is done. Adam approved the plans for steps 1 to 4 on 29 and 30 December 2026. Each is on its own branch until it is built.

1. Strategy backtest: research runs the rules that trade, and only released strategies may trade. **Done**, merged on 30 December 2026.
2. London-listed ETFs, currencies, and GBP as the base currency (`docs/specs/london-etfs/spec.md`). **Done**, merged on 31 December 2026. Entries at the London open were tested on paper on 31 December 2026. Exits and the kill switch in London (P3 and P4) wait for a live LSE subscription, which Adam deferred (`docs/backlog.md`).
3. 9.10 stop entries for breakout strategies, and the simulator faults (`docs/specs/stop-entries/spec.md`). **Done**, merged on 31 December 2026.
4. 6.2 dashboard. Branch `claude/dashboard`, which contains steps 1 to 3. Built for paper trading. Before the merge: paper TWS, the last Windows tests, and Adam's yes.
5. 6.1 notifications. Built on `claude/dashboard` with the dashboard (tasks 18 and 19 of its spec).

A feature is specified only after its dependencies are built, unless Adam decides otherwise.

## Feature list

### Phase 1 — Foundation (No external dependencies)

| Order | Feature Spec | Key Deliverables | Depends On |
|-------|-------------|------------------|------------|
| 1.1 | **Core Configuration & Logging** | `src/core/config.py`, `src/core/logging.py`, `src/core/errors.py`, `src/core/precision.py` | Nothing (first) |
| 1.2 | **BaseStrategy Interface & Validation Gate** | `src/strategy/base.py`, `src/strategy/validation_gate.py`, `src/core/types.py` | 1.1 |
| 1.3 | **Technical Indicator Library** | `src/indicators/core.py`, `src/indicators/adapter.py` | 1.1 |

### Phase 2 — Data Layer (Requires foundation)

| Order | Feature Spec | Key Deliverables | Depends On |
|-------|-------------|------------------|------------|
| 2.1 | **Research Connection Client** | Minimal synchronous ibapi connection for `research.py` (connect, request, collect, disconnect). No janus, no async — simple blocking `EClient` usage. | 1.1 |
| 2.2 | **Historical Data Downloader** | `src/data/historical/downloader.py`, `src/data/historical/parquet_store.py`, `src/data/historical/metadata.py` | 1.1, 2.1 |
| 2.3 | **Data Download Standalone** | `research.py` CLI entry point, `src/data/historical/download_service.py`, `src/data/historical/resolver.py`, `src/data/historical/progress.py` | 2.2 |
| 2.4 | **Data Normalization & Gap Detection** | `src/data/historical/normalizer.py`, gap log schema | 2.2, 2.3 |

### Phase 3 — Backtesting Engine (Requires data + strategy interface)

| Order | Feature Spec | Key Deliverables | Depends On |
|-------|-------------|------------------|------------|
| 3.1 | **Vectorbt Screener & Parameter Sweep** | `src/backtest/vectorbt_screener.py`, `VectorbtAdapter`, `optimized_params.json` output | 1.2, 1.3, 2.2, 2.3 |
| 3.2 | **Zipline Bundle Ingest** | `src/backtest/zipline_bundle_ingest.py` | 2.2 |
| 3.3 | **Zipline Portfolio Engine** | `src/backtest/zipline_portfolio_engine.py`, `ZiplineAdapter`, Strategy Registry DB | 1.2, 3.1, 3.2 |
| 3.3b | **Structured IS/OOS Metrics Migration** | Migrate `metrics_json` from flat to structured `{"is_metrics": {...}, "oos_metrics": {...}}` format. Modifies writer (`zipline_portfolio_engine.py`), 3 readers (`evaluation.py`, `stress_test.py`, `pipeline.py`), and 9 test files. Correctness fix: enables SharpeRatioEvaluator overfitting detection. | 3.3, 3.4, 3.6, 3.8 |
| 3.4 | **Evaluation Pipeline & Discard Engine** | `AbstractStrategyEvaluator`, `SharpeRatioEvaluator`, `MaxDrawdownEvaluator`, `.failed_strategies/` archival | 3.1, 3.3 |
| 3.5 | **Backtest Reporting** | `src/backtest/reporting.py`, Markdown report generation | 3.3, 3.4 |
| 3.5b | **Parameter Sensitivity Analysis** | `src/backtest/sensitivity.py`, `SensitivityAnalyzer`, heatmap generation, stability scoring, cliff-edge detection, CLI `research.py sensitivity` | 3.1 |
| 3.6 | **Cross-Dataset Strategy Stress Testing** | `src/backtest/stress_test.py`, `StressTestRunner`, `stress_test_results` table, CLI `research.py stress-test` | 3.4, 3.1 |
| 3.7 | **Ad-Hoc Strategy Builder & Single-Pass Backtest** | `src/backtest/adhoc_builder.py`, `AdhocBacktestRunner`, YAML-based declarative strategy composition, CLI `research.py backtest`, optional strategy file generation for sweep promotion | 1.3, 3.1, 2.2 |
| 3.8 | **Research Pipeline Orchestrator** | `src/backtest/pipeline.py`, `ResearchPipeline` class, `PipelineResult` model, `pipeline_runs` table, CLI `research.py pipeline`, agent-compatible programmatic API for autonomous sweep→zipline→evaluate chaining | 3.1, 3.3, 3.4 |
| 3.9 | **Correlation & Portfolio Fit Analysis** | `src/backtest/correlation.py`, `CorrelationAnalyzer`, benchmark correlation, strategy-to-strategy correlation, redundancy detection, replacement suggestions, CLI `research.py correlation` | 3.1, 3.3b, 3.6, 2.2 |

### Phase 4 — Live Gateway & Execution (Requires foundation + strategy interface)

| Order | Feature Spec | Key Deliverables | Depends On |
|-------|-------------|------------------|------------|
| 4.1 | **TWS Gateway & Janus Bridge** | `src/gateway/gateway.py`, `EWrapper` overrides, janus queue, reconnection logic | 1.1 |
| 4.2 | **Order ID Dispenser & Rate Limiter** | `src/gateway/order_ids.py`, `src/gateway/rate_limiter.py` | 4.1 |
| 4.3 | **Live Market Data Feed & Bar Aggregator** | `src/data/live/feed_manager.py`, `BarAccumulator`, MTF aggregation | 4.1, 1.3 |
| 4.4 | **Execution Manager & Risk Gate** | `src/execution/orders/execution.py`, `src/execution/orders/risk.py`, 10-gate validation, bracket enforcement | 4.1, 4.2, 1.2 |
| 4.5 | **Virtual Ledger & State Persistence** | `src/execution/state/state.py`, `strategy_positions` table, `strategy_trades` table | 4.4 |
| 4.6 | **Boot Reconciliation** | Position + order reconciliation (SR-01, SR-02), PermId mapping, `session_state` dirty-flag schema (crash detection via `logs/incidents/`) | 4.1, 4.5 |

### Phase 5 — Live Strategy Execution (Requires gateway + execution + data)

| Order | Feature Spec | Key Deliverables | Depends On |
|-------|-------------|------------------|------------|
| 5.1 | **Strategy Dispatcher & Computation Budget** | Engine dispatch hooks (`on_bar`), `ComputationBudgetEnforcer`, strategy isolation | 1.2, 4.3, 4.4 |
| 5.2 | **Capital Allocation & Weight Binding** | `src/execution/orchestration/capital.py`, weight validation, available capital calculation | 4.4, 4.5 |
| 5.3 | **Live Drift Monitor** | Replaced by the drift check of the dashboard plan (task 19a): `src/execution/orchestration/drift_check.py`, `src/core/drift.py`. The first version was never connected | 4.5, 3.3 |
| 5.4 | **Kill Switch & Circuit Breakers** | Kill switch (pipe + lockfile), daily drawdown breaker, gap scenario handling | 4.1, 4.4, 4.5 |
| 5.5 | **Graceful Shutdown** | `src/execution/shutdown.py`, pause/full modes, state snapshot | 4.5, 5.4 |

### Phase 6 — Operator Interface (NEXT)

| Order | Feature Spec | Key Deliverables | Depends On |
|-------|-------------|------------------|------------|
| 6.1 | **Telegram Notification Service** | Built, not merged. `src/notifications/telegram.py`, `src/core/alerts.py`, `src/execution/orchestration/summaries.py`, `src/dashboard/watcher.py` | 1.1 |
| 6.2 | **FastAPI + HTMX Dashboard** | Built, not merged. `dashboard.py` and `src/dashboard/`: builder, research pages, promotion, Overview, account pages, kill switch, settings. Pages ask for news every 5 seconds instead of SSE. Charts: Plotly.js for figures, TradingView Lightweight Charts for prices, both served locally | 4.5, 5.1, 5.3, 2.3, 9.* |
| 6.2a | **Signal Visualisation & Trade Plots** | Built with 6.2. Chart markers for signal triggers (entry/exit, color-coded by strategy), strategy select/deselect overlays, order placement status per signal with rejection reason links, equity curves, profit distribution, cumulative P&L. Research charts via Plotly.js, live monitoring via Lightweight Charts. | 6.2, 9.2, 9.5 |
| 6.2b | **Backtest Assumptions Configuration Page** | Replaced: every backtest uses the costs and fill rules of live trading, so there is nothing to set per strategy. The idea was: Per-strategy research config UI: execution timing (close vs next open), transaction cost model, slippage, fill model. Strategy-specific, stored in strategy registry. Accessible from research section of dashboard. | 6.2, 9.8 |
| 6.2c | **DB Content Viewer** | Built with 6.2 (Databases page). Browse strategy_registry.sqlite, live_state.sqlite, audit.sqlite. Table viewer with filtering, sorting, search. Quick views for recent orders, fills, signals, drift evaluations. Read-only — no write access from UI. | 6.2 |
| 6.2d | **Signal-to-Execution Tracker** | Built with 6.2 (Signals page). Track signal trigger timestamps independent of order submission. Compare theoretical vs actual execution. Signal → order → fill pipeline visualisation with timing and rejection reasons. Fill quality metrics panel (slippage, timing gap). | 6.2, 8.4 |
| 6.2e | **DB Maintenance & Retention Policy** | Built with 6.2 (Databases page, `src/dashboard/cleanup.py`). Retention policies per table: permanent (fills, audit events, incidents), configurable retention (tick debug logs, old gap records). CLI command and/or scheduled task for cleanup. Dashboard shows DB size and last cleanup timestamp. | 6.2 |

### Phase 7 — AI Generation (Optional, lower priority)

| Order | Feature Spec | Key Deliverables | Depends On |
|-------|-------------|------------------|------------|
| 7.1 | **AI Strategy Generation & Refinement** | Agents that write strategies from components, test them through `research.py`, and hand the promising ones to Adam for review (`docs/design-notes.md`, section 25) | 6.2 (builder, full cycle) |

### Phase 8 — Universe/Factor Strategy Support (Requires backtest + live execution)

| Order | Feature Spec | Key Deliverables | Depends On |
|-------|-------------|------------------|------------|
| 8.1 | **BaseUniverseStrategy Interface & Universe Backtest Adapter** | `src/strategy/base_universe.py`, `PortfolioTarget` model, `UniverseBacktestAdapter`, registry integration for universe strategies | 1.2, 3.3, 2.2 |
| 8.2 | **Universe Live Execution Path** | Scheduled-wake rebalance dispatcher, delta computation engine, batch order submission (no brackets), EOD data refresh trigger | 4.4, 4.5, 5.1 |
| 8.3 | **Portfolio-Level Risk Policy** | Weight-limit risk gate, sector concentration caps, rebalance constraint enforcement, bracket exemption policy | 4.4, 8.2 |
| 8.4 | **Theoretical Performance Monitor** | Removed on 30 December 2026: it was never connected and compared fills with the price limit. The nightly comparison of the dashboard plan (R50, R94) takes its place | 8.2, 4.4, 5.1 |

### Phase 9 — Pre-Dashboard Enhancements (built before Phase 6 so the dashboard can show them)

#### Phase 9A — Execution Enhancements

| Order | Feature Spec | Key Deliverables | Depends On |
|-------|-------------|------------------|------------|
| 9.1 | **Dry Run Mode** | New `trading_mode` value: `"dry_run"` alongside `"live"` and `"paper"`. Full signal generation pipeline runs with live data. Orders constructed, logged, and passed through risk gates but never transmitted to IBKR. Dashboard shows "DRY RUN" banner. Blotter shows signals as `DRY_RUN_SIGNAL`. | 4.4, 5.1 |
| 9.2 | **Manual Position Close Detection** | Monitor `reqPositions()` periodically during live operation. Detect when a position is closed externally (via TWS or IBKR mobile). Update virtual ledger. Do NOT re-open the position even if the signal is still valid. Log at WARNING, alert via dashboard + Telegram. Strategy sees position change via virtual ledger on next cycle. | 4.5, 4.6 |

#### Phase 9B — RealTest-Inspired Research & Analysis Enhancements

These features are inspired by the capabilities of [RealTest](https://mhptrading.com/docs/topics/idh-topic10.htm) backtesting software. The goal is to implement equivalent functionality within the existing Python architecture, with a config-driven UI approach (no scripting) so users configure strategies through dashboard inputs and toggles. Source: systematic documentation-based feature extraction from RealTest's public user guide.

| Order | Feature Spec | Key Deliverables | Depends On |
|-------|-------------|------------------|------------|
| 9.3 | **Monte Carlo Simulation** | `src/backtest/monte_carlo.py`. Reshuffle trade sequences from backtest results (N=1000+ iterations). Generate probability distributions: equity curves, max drawdown, risk of ruin. Output confidence intervals (5th/25th/50th/75th/95th percentile). Plot types: MC Equity curves, MC Drawdown distribution. CLI `research.py monte-carlo`. Integrates into `reporting.py` and dashboard. | 3.4, 3.1 |
| 9.4 | **Walk-Forward Analysis (BT-08)** | `src/backtest/walk_forward.py`. Rolling optimise-on-window → test-on-next-window cycle. Anchored and rolling modes. Validate parameter stability across windows. Output: per-window optimal params, OOS performance, degradation metrics. CLI `research.py walk-forward`. Ties into sensitivity analysis for robustness confirmation. | 3.1, 3.5b |
| 9.5 | **MAE/MFE Trade Analysis** | `src/backtest/trade_analysis.py`. For each historical trade: compute Maximum Adverse Excursion (worst drawdown during trade) and Maximum Favorable Excursion (best unrealised profit during trade). Scatter plots for stop-loss and take-profit calibration. Distribution plots. CLI `research.py trade-analysis`. Integrates into `reporting.py` and dashboard. | 3.4, 3.1 |
| 9.6 | **Entry Priority & Ranking System** | Ranking engine for capital-constrained signal selection. When more signals fire than available capital supports, rank entries by configurable scoring formula (momentum, composite strength, volatility-adjusted return, custom). Built into execution layer as pre-submission priority queue. Applies to both the new Portfolio Simulator (9.7) and live execution (modifies risk gate pipeline). CLI configuration via strategy parameters. | 3.1, 4.4 |
| 9.7 | **RealTest-Style Portfolio Simulator** | `src/backtest/portfolio_simulator.py`. Single-pass, bar-by-bar, portfolio-level simulation engine. Reads directly from Parquet. Key differentiators vs existing engines: (a) cross-symbol ranking at each bar for signal prioritisation, (b) integrated position sizing at setup time, (c) configurable fill models (next-open, same-bar close, limit), (d) portfolio-level capital constraints during simulation, (e) trade-by-trade output for downstream analysis (Monte Carlo, MAE/MFE). Additive — does NOT replace vectorbt or Zipline. Designed for config-driven strategies (dashboard UI configuration, no Python class required). CLI `research.py simulate`. | 3.1, 9.6, 2.2 |
| 9.8 | **User-Sourced Data Import** | CLI `research.py ingest --file data.csv --symbol AAPL --bar-size "1 day"`. Dashboard upload page (Phase 6). Validation: check required columns (timestamp, OHLCV), validate dtypes, normalise to UTC, ensure no gaps, convert to canonical Parquet format identical to IBKR-downloaded data. Metadata entry in `metadata.sqlite`. Output indistinguishable from IBKR data when used downstream. | 2.2, 2.4 |
| 9.9 | **Execution Timing Choice (Research Only)** | Per-strategy backtest configuration: execute at bar close vs next bar open. Research pipeline only — live execution always uses next-open for inter-day strategies. Config stored in backtest assumptions alongside strategy in registry. Modifies `portfolio_simulator.py` and `zipline_portfolio_engine.py` fill logic. | 3.3, 9.7 |
| 9.10 | **Stop Entries for Breakouts** | Buy-stop and sell-stop entries, asked for by Adam on 29 December 2026. A stop entry price in the signal and in `PortfolioTarget`, live stop orders with brackets, a Gate 8 rule for them, and the same fill model in the portfolio simulator, including gaps through the stop. Critical: Opus plans and implements the live part. | Live path repair, 9.7 |

#### Phase 9 Architectural Decisions (Locked)

| Decision | Rule | Rationale |
|----------|------|-----------|
| **All Phase 9B features are additive** | Every Phase 9B feature is a NEW capability that coexists with existing modules. No Phase 9B feature replaces, modifies the default behaviour of, or removes any existing research pipeline component (vectorbt_screener, zipline_portfolio_engine, parameter_sweep, evaluation, sensitivity, stress_test, correlation, pipeline, reporting, adhoc_builder). Existing workflows must continue to function identically. Phase 9B features may integrate with existing modules (e.g., Monte Carlo consumes backtest trade output, walk-forward calls parameter_sweep internally) but must not alter their existing interfaces or behaviour. | Avoid regression risk; the existing pipeline is tested and working. Users choose which tools to use. |
| **Additive simulation engine** | The Portfolio Simulator (9.7) is a NEW module that coexists with vectorbt and Zipline. It does NOT replace either. Users choose which engine to use. | Each engine has distinct strengths: vectorbt for fast screening, Zipline for event-driven simulation, Portfolio Simulator for ranking-based bar-by-bar simulation |
| **Config-driven strategies** | The Portfolio Simulator accepts strategy rules as configuration objects (not Python classes). This enables dashboard-based strategy configuration without coding. | Removes scripting barrier; enables UI-first strategy design |
| **Portable strategy configs (deferred)** | Strategy configuration files will be designed to be exportable/importable so users can share configs with LLMs or replicate strategies in external tools (e.g. RealTest). Implementation deferred. | Future interoperability |
| **Single Parquet source** | The Portfolio Simulator reads from the SAME Parquet files as vectorbt and Zipline. No separate data pipeline. | Consistent with §7 Pre-Decided Architectural Decisions |
| **Documentation-based feature extraction** | RealTest features are derived from public documentation at mhptrading.com/docs, not binary reverse engineering. | Legal clarity; documentation provides the right abstraction level for Python reimplementation |
