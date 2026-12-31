---
paths:
  - "src/**/*.py"
  - "tests/**/*.py"
  - "live.py"
  - "research.py"
  - "pyproject.toml"
---

# Architecture & Module Structure

## 1. Architectural Pattern — Hybrid Composed Monolith

Single codebase, three entry points that run as separate processes, unified strategy directory. No microservice decomposition.

| Entry Point | Role | Activates |
|-------------|------|-----------|
| `research.py` | Offline CLI — AI strategy generation, backtesting, parameter optimization, historical data ingestion, strategy registry queries, report generation. | `src/strategy/`, `src/indicators/`, `src/backtest/`, `src/data/historical/`, `src/core/` |
| `live.py` | Production — IBKR async gateway, live strategy execution, risk management, and a small API for the dashboard and its own commands. | `src/strategy/`, `src/indicators/`, `src/gateway/`, `src/execution/`, `src/data/live/`, `src/dashboard/live_api.py`, `src/notifications/`, `src/core/` |
| `dashboard.py` | The web pages (FastAPI + HTMX) on `127.0.0.1:8420`. It starts `research.py` and `live.py` as processes of their own, and closing it stops neither. | `src/dashboard/`, `src/notifications/`, `src/core/`, `src/strategy/` |

### Per-Mode Process Isolation (live, paper, dry_run)

| Process | Config File | TWS Port | Client ID | State and audit DB | Kill Switch Lockfile | Log | API Port |
|---------|-------------|----------|-----------|--------------------|----------------------|-----|----------|
| Paper | `config/config.yaml` | 7497 | 2 | `data/live_state.sqlite`, `data/audit.sqlite` | `data/KILLSWITCH_PAPER` | `logs/live_paper.jsonl` | 8421 |
| Live | `config/config_live.yaml` (template: `config_live.yaml.example`) | 7496 | 1 | `data/live/live_state.sqlite`, `data/live/audit.sqlite` | `data/KILLSWITCH_LIVE` | `logs/live_live.jsonl` | 8422 |
| Dry run | `config/config_dry_run.yaml` (template: `config_dry_run.yaml.example`) | as paper or live | 3 | `data/dry_run_state.sqlite`, `data/dry_run_audit.sqlite` | `data/KILLSWITCH_DRY_RUN` | `logs/dry_run/live_dry_run.jsonl` | 8423 |
| `research.py` | any | as configured | 4 | none | none | `logs/research.jsonl`, a second process `research-2.jsonl` | none |

- `src/execution/account_files.py` locks these files at the start of `live.py`. It refuses to start a second process of one mode, a database that another process uses or that belongs to another mode, and a port in use.
- Around the morning run of each market in use, a trading process holds `data/.run_window_{mode}.lock` (`src/core/run_window.py`). Downloads wait meanwhile, because IBKR's request limit counts for the whole TWS.
- Processes MUST be fully isolated from each other: separate state databases, separate audit logs, separate kill switch lockfiles.
- Kill switch activation on one process MUST NOT affect the other.
- All file paths (state DB, audit DB, lockfile) parameterized via config.
- Distinct `client_id` values per process to prevent IBKR connection conflicts.

### Shared Strategy Directory

- All strategy implementations in `src/strategy/implementations/`.
- Both entry points discover and load from this single directory.
- NEVER create separate strategy directories for research vs. live.
- NEVER duplicate strategy logic between entry points.

### Entry Point Isolation

- `research.py` MUST NOT establish live TWS connections, submit real orders, or import from `src/gateway/` or `src/execution/`.
- `live.py` MUST NOT run parameter sweeps, invoke backtest pipelines, or import from `src/backtest/`.

---

## 2. Project Layout

```
project-root/
├── src/
│   ├── core/              # Shared foundational utilities
│   ├── strategy/          # Pure strategy logic (BaseStrategy + implementations)
│   ├── indicators/        # Technical indicator library (stateless pure functions)
│   ├── gateway/           # TWS connection infrastructure: ibapi bridge, rate limiter, order IDs
│   ├── execution/         # Live trading domain: risk gates, capital, virtual ledger, drift, shutdown
│   │   ├── orders/       # Order lifecycle, risk gates, signal ranking
│   │   ├── state/        # Persistence, reconciliation, position utilities
│   │   ├── orchestration/ # Strategy dispatch, capital allocation, drift
│   │   ├── positions/    # Position monitoring, commands, portfolio risk
│   │   └── universe/     # Universe strategy scheduling
│   ├── backtest/          # Backtesting engine: adapters, parameter sweeps, reporting
│   ├── cli/               # CLI command handlers shared by research.py and live.py
│   ├── data/              # Data ingestion layer (historical + live feed management)
│   ├── dashboard/         # FastAPI + HTMX web UI
│   └── notifications/     # Telegram alerts
├── tests/
│   ├── unit/              # Mirrors src/ structure
│   ├── integration/       # Cross-module integration tests
│   └── conftest.py
├── config/
│   ├── config.yaml        # Primary configuration
│   ├── portfolio_paper.yaml # Strategies, weights and limits, written by the dashboard
│   ├── dashboard.yaml     # Accounts shown, port, time zone
│   └── .env.example       # Template for environment variables
├── data/                  # Runtime data directory (gitignored)
│   ├── historical/        # Single Parquet file per symbol per bar size
│   ├── backups/           # Rotating live_state.sqlite checkpoint copies (SR-07)
│   ├── live_state.sqlite
│   └── audit.sqlite
├── logs/                  # Rotating JSON log files (gitignored)
│   └── incidents/         # Permanent incident JSON files (LG-08, never rotated)
├── research/              # Strategy registry DB and backtest output artifacts (gitignored)
│   └── strategy_registry.sqlite
├── research.py
├── live.py
├── dashboard.py
├── tools/               # Development and diagnostic utilities (not part of production src/)
├── pyproject.toml
└── uv.lock
```

- Follow this layout. Propose new top-level directories to Adam before adding them.
- No executable scripts anywhere other than project root.
- No ad-hoc utility files at project root. All code lives under `src/`.

---

## 3. Module Responsibilities

### `src/core/`

| File | Responsibility |
|------|---------------|
| `config.py` | Pydantic config model, YAML loading, validation (CV-01, CV-02). `ExecutionConfig.listing()`, `market_of()` and `contract()` say where a symbol is listed |
| `portfolio.py` | The portfolio file of an account: strategies in order, weights and limits, merged into the config at load |
| `markets.py` | The stock markets (US, London): time zone, regular hours, calendar symbol, when a daily bar is final, order types at the open. Facts that no setting may change |
| `const.py` | System-wide constants, enums not tied to a specific module |
| `precision.py` | `to_execution_decimal()` and numeric boundary utilities |
| `order_rules.py` | Prices and price steps, size and currency limits, open or exit, and due days: the rules that live trading and the strategy backtest share. Change them here, never in one of the two |
| `rebalance.py` | Target weights of a universe strategy to orders, shared in the same way |
| `bar_checks.py` | Checks on daily bars before a strategy sees them: missing, impossible, large jump, split. Also `bars_hash()`, which tells whether prices are still those of a backtest. Shared by live trading and the strategy backtest |
| `currency.py` | Exchange rates by day, conversion, and profit split into price and currency. Shared by live trading and the backtest |
| `definitions.py` | Saved versions of built strategies, in the research database |
| `criteria.py` | The marks by which research judges a strategy, in words, and the record of when they changed (`research_criteria`). Nothing reads the record to decide |
| `research_store.py` | Steps of research (search, walk-forward, check) with their tries and daily returns, and the days of a strategy that are kept aside |
| `backtest_results.py` | Saved backtests, read by the commands and the dashboard |
| `backtest_compare.py` | What differs between two saved backtests |
| `backtest_references.py` | Reference runs and the results of their checks |
| `releases.py` | Releases: the exact tested form of each strategy, what changed since its test, which release each account uses, what it holds under that name, and `same_group()` for funds of one index |
| `position_sizes.py` | `PositionSizes`: the share of its full size that each open position has, for strategies at half size. Live trading and the daily comparison use the same one |
| `traded_past.py` | What a release did in an account, read for `research.py replay` |
| `live_compare.py`, `compare_rows.py` | What a release did in an account against a replay of the same days. The second reads the rows, the first only compares |
| `paper_step.py` | How far a release is with the paper step. It only counts |
| `paper_evidence.py` | Everything that paper trading must have shown before a release may go live, for the command and the pages |
| `drift.py`, `resampling.py` | Arithmetic of the drift check, and the likely range of a strategy from its own days |
| `performance.py`, `return_comparison.py` | Returns, drawdown and Sharpe of an account or strategy, and how alike two strategies are. Shared by the dashboard and research |
| `incident_checks.py` | The checks of the incident reports: rows in, findings out |
| `set_aside.py` | Versions of strategies that are not followed any further, with the reason |
| `alerts.py` | The events that reach the operator, and `alert()`, which marks a log line as one |
| `live_api.py` | Models and token of the API of `live.py`, for both of its ends |
| `file_lock.py`, `run_window.py` | Locks between processes: which account trades, and when downloads wait |
| `waiting.py` | Waiting for a clock time or a stop event |
| `db.py` | Opening `audit.sqlite` in one way |
| `contracts.py` | Unified contract model (Equity, Future, Option, FX) per CT-01 |
| `logging.py` | Structured logger setup, dual-storage routing (LG-01) |
| `errors.py` | Custom exception hierarchy, IBKR error classification table (GW-10) |
| `events.py` | Canonical Pydantic event models for all TWS callback event types |
| `types.py` | Shared type aliases, enums, protocol classes (`NotifierProtocol`, `SymbolPriceProvider`, etc.) |
| `bar.py` | `BarRecord` Pydantic model — canonical OHLCV bar at trust boundaries |
| `request_ids.py` | Thread-safe request ID dispenser |
| `context.py` | LiveContext frozen dataclass — shared Phase 4 infrastructure dependency container |
| `ranking.py` | Pure scoring functions for entry priority ranking (momentum, strength, vol-adj return) |
| `__init__.py` | Public API exports via `__all__` |

- `src/core/` dependency-free from `src/gateway/`, `src/execution/`, `src/backtest/`, `src/dashboard/`.

### `src/strategy/`

| File | Responsibility |
|------|---------------|
| `base.py` | `BaseStrategy` abstract class (BT-01 interface) |
| `base_universe.py` | `BaseUniverseStrategy` ABC — universe/factor strategy interface (US-01) |
| `universe_rules.py` | Symbols allowed, and ATR brackets, of universe strategies. Shared by live trading and the strategy backtest |
| `models.py` | Signal output Pydantic models |
| `validation_gate.py` | Pydantic structural inspection (VG-01–VG-05) |
| `components.py` | The values and conditions that strategies are built from without code. Each is one class with its fields, limits, words and calculation |
| `definition.py` | A built strategy: entry, size, stop, target, closing rule, or a ranked list. Its checks, its description, and the list of components for a form |
| `rule_strategy.py` | The two classes that trade a definition, in the backtest and live |
| `building.py` | Checking and saving a definition, for the commands and the pages |
| `ranges.py` | The numbers of a definition that a search may try, and putting tried numbers into it |
| `changes.py` | What differs between two versions of a built strategy, in words |
| `parameters.py`, `decision.py` | Building a strategy with its parameters, and asking it for a decision, alike in the backtest and live |
| `signal_differences.py` | Days on which a rule is true on one provider's prices only |
| `implementations/` | Individual strategy `.py` files. `built_single.py` and `built_ranked.py` stand for every built strategy |
| `__init__.py` | Public API exports via `__all__` |

- No imports from `src/gateway/`, `src/execution/`, or `src/backtest/`.
- No I/O inside `generate_signals()` or `on_fill()`.

### `src/indicators/`

| File | Responsibility |
|------|---------------|
| `core.py` | SMA, EMA, RSI, MACD, Bollinger Bands, ATR, ADX, Stochastic, VWAP, OBV, highest, lowest |
| `adapter.py` | `DataFrameAdapter` for column extraction |
| `custom.py` | User-defined indicators following the same interface |
| `__init__.py` | Public API exports via `__all__` |

- Accept only `np.ndarray` (1-D float64) inputs. Stateless pure functions only.
- No imports from `src/gateway/`, `src/execution/`, `src/backtest/`, or `src/data/`.

### `src/cli/`

| File | Responsibility |
|------|---------------|
| `__init__.py` | Package exports — re-exports shared utilities |
| `shared.py` | Shared CLI utilities — date parsing, validation, pipeline construction, display formatters |
| `research/__init__.py` | Research subpackage exports |
| `research/commands.py` | Thin dispatcher: `main()`, `_build_parser()`, backward-compat re-exports |
| `research/data_commands.py` | Data management commands — download, update, normalize, ingest, reconcile |
| `research/sweep_commands.py` | Sweep, pipeline, and ad-hoc backtest commands |
| `research/analysis_commands.py` | Analysis commands — evaluate, report, sensitivity, stress-test, correlation |
| `research/registry_commands.py` | Registry commands — set-timing |
| `research/advanced_commands.py` | Advanced analysis commands — monte-carlo, walk-forward, trade-analysis, simulate |
| `research/universe_commands.py` | Universe strategy commands — universe-backtest |
| `research/strategy_backtest_commands.py` | `strategy-backtest`: arguments, output, stop signals and exit codes |
| `research/define_commands.py`, `step_commands.py`, `run_commands.py`, `release_commands.py`, `signal_commands.py`, `import_commands.py` | The commands behind the dashboard: build, test in steps, compare, promote, import. With `--json` each answers with one JSON object. A page adds no rule of its own |

- No imports from `src/gateway/` (enforced by import-linter).
- `src/execution/` import permitted only for the scoped exception documented in §1 (Feature 9A finalize-cycle/stale-cycle-repair).

### `src/gateway/` (Phase 4 — infrastructure layer)

| File | Responsibility |
|------|---------------|
| `gateway.py` | TWS socket connection, janus queue bridge, reconnection (GW-01–GW-11) |
| `rate_limiter.py` | Token-bucket rate limiter for outbound messages (GW-07) |
| `order_ids.py` | Centralised order ID dispenser with persistence (GW-08) |
| `__init__.py` | Public API exports via `__all__` |

- Knows about ibapi, janus, and TCP sockets. Knows nothing about trading logic.
- **CARDINAL RULE**: NEVER import from `src/backtest/` or `src/execution/`.
- Route all TWS communication through `gateway.py`.

### `src/execution/` (Phase 4 — domain layer)

Decomposed into 5 cohesive subpackages plus 2 cross-cutting root modules. The root `__init__.py` re-exports all 45 public names for backward-compatible `from src.execution import X` usage.

#### `src/execution/orders/` — Order lifecycle, risk gates, signal ranking

| File | Responsibility |
|------|---------------|
| `execution.py` | Execution manager, delta calculation, order construction (EM-01–EM-07) |
| `risk.py` | Risk gate, kill switch, drawdown monitoring (RM-01–RM-06, KS-01–KS-05) |
| `position_changes.py` | Moves one position from what it is to what it should be: entry with brackets, exit, reversal, repair of stops |
| `broker_events.py` | Carries fills and order events from the gateway to the execution manager |
| `liquidation.py` | What the kill switch does with open positions |
| `ranking.py` | Entry priority ranking engine — signal scoring and sorting (Phase 9B) |
| `rates.py` | `LiveRates`: the newest exchange rate from IBKR, kept through restarts |
| `price_steps.py` | `PriceRules`: the price steps of each symbol, from IBKR's market rules |
| `prices.py` | Latest price of each symbol, and the account's base currency, net value and cash from IBKR |
| `trading_hours.py` | Regular hours of each symbol and market |
| `__init__.py` | Subpackage exports |

#### `src/execution/state/` — Persistence, reconciliation, position utilities

| File | Responsibility |
|------|---------------|
| `state.py` | SQLite state persistence, virtual ledger (SR-06–SR-08) |
| `reconciliation.py` | Boot reconciliation gate — position and order verification (SR-01–SR-05) |
| `outside_changes.py` | Takes over what IBKR holds when it differs: books it, pauses the strategies with that symbol, reports it. Used by every position check |
| `trade_prices.py` | Trades whose price IBKR did not report, and what follows when the operator enters it |
| `drift_records.py` | Checks, prompts, answers, size changes and costs of fills of the drift check |
| `changed_terms.py` | At a start, pauses strategies whose weight or limits changed while they were not paused |
| `history.py` | Every strategy signal with its outcome, and daily equity and currency exposure in GBP and USD, for later analysis. Never blocks trading |
| `reconnection.py` | Catches up with orders, fills and positions after a lost connection |
| `connection.py` | Whether TWS is connected to IBKR and since when, for the API |
| `rate_history.py` | At a start, fills in exchange rates of trades that have none, from IBKR's daily rates |
| `_position_utils.py` | Position helper utilities |
| `__init__.py` | Subpackage exports |

#### `src/execution/orchestration/` — Strategy dispatch, capital allocation, drift

| File | Responsibility |
|------|---------------|
| `release_loader.py` | Loads the releases named in `execution.strategies`, refuses the rest, says why a strategy opens no positions |
| `dispatcher.py` | Strategy dispatcher & computation budget enforcement (Phase 5.1) |
| `schedule.py` | Calendar from IBKR and morning run times of one market (daily, weekly, monthly) |
| `summaries.py` | Message after each morning run and after each day. Reads only |
| `turns.py` | Lets strategies that share a limit send their morning orders in the order of the portfolio file |
| `stopped.py` | The alert of a strategy stopped after errors: the error, and what it holds |
| `daily_runner.py` | Morning run of daily and weekly single-symbol strategies, one task for each market |
| `instruments.py` | Confirms each contract with IBKR, and records its hours and price steps |
| `broker_requests.py` | One-off IBKR requests: contract details, market rules, daily bars, past sessions, exchange rates |
| `capital.py` | Capital allocation, weight validation (CA-01–CA-05) |
| `drift_check.py` | After each close: has a strategy fallen further than its backtest makes likely? Prompts, half size and pause (DR-01–DR-08). Arithmetic in `src/core/drift.py` |
| `bar_keeper.py` | After a morning run: stores the daily bars and exchange rates that it used, for replays. Nothing that fails here reaches trading |
| `__init__.py` | Subpackage exports |

#### `src/execution/positions/` — Position monitoring, commands, portfolio risk

| File | Responsibility |
|------|---------------|
| `position_monitor.py` | Compares positions with IBKR every 30 seconds and after each reconnection |
| `position_commands.py` | Operator position management commands — flatten/reduce (Phase 9A) |
| `portfolio_risk.py` | Portfolio-level risk policy — weight/sector/turnover limits (Phase 8.3, US-07) |
| `__init__.py` | Subpackage exports |

#### `src/execution/universe/` — Universe strategy scheduling

| File | Responsibility |
|------|---------------|
| `universe_scheduler.py` | Universe strategy scheduling, rebalance wake, delta orders (US-*) |
| `__init__.py` | Subpackage exports |

#### `src/execution/` root — Cross-cutting modules

| File | Responsibility |
|------|---------------|
| `shutdown.py` | Graceful shutdown logic (SD-01–SD-05) |
| `operator_control.py` | The operator's commands on a running process: state, pause, resume, remove, stop |
| `__init__.py` | Public API exports via `__all__` — re-exports all 44 names from subpackages |

- Knows about strategies, signals, and orders. Knows nothing about wire protocols.
- One-way dependency: `src/execution/` → `src/gateway/` (calls gateway to place orders), never the reverse.
- **CARDINAL RULE**: NEVER import from `src/backtest/`.
- Use `decimal.Decimal` for all monetary calculations.

### `src/backtest/`

| File | Responsibility |
|------|---------------|
| `vectorbt_screener.py` | Vectorized strategy screening, IS/OOS split, parameter grid execution (BT-02, BT-07) |
| `zipline_portfolio_engine.py` | Multi-strategy portfolio simulation via Zipline (BT-04) |
| `zipline_bundle_ingest.py` | Zipline bundle ingestion from Parquet store (BF-01, BF-02) |
| `parameter_sweep.py` | Grid/random search engine, parameter space models (BT-02) |
| `metrics.py` | Sharpe, Sortino, Calmar, drawdown, win rate, profit factor (BT-03) |
| `evaluation.py` | Polymorphic evaluation pipeline, discard engine (RP-03) |
| `reporting.py` | Markdown report generation with vectorbt charts (RP-01, RP-02) |
| `sensitivity.py` | Parameter sensitivity analysis, stability scoring, cliff detection |
| `stress_test.py` | Cross-dataset strategy stress testing |
| `adhoc_builder.py` | Declarative single-pass backtest without strategy class |
| `pipeline.py` | Research pipeline orchestrator — sweep→zipline→evaluate chaining |
| `correlation.py` | Benchmark & strategy-to-strategy correlation analysis |
| `sizing_rules.py` | Position sizing rule models (Fixed Fractional, ATR-Scaled, Vol Targeting, Kelly) |
| `_numpy_fallback.py` | NumPy-only portfolio simulation fallback when Zipline unavailable |
| `_types.py` | Internal type aliases for the backtest package |
| `monte_carlo.py` | Monte Carlo trade/equity simulation with ruin probability |
| `walk_forward.py` | Walk-forward optimization with sliding IS/OOS windows (BT-08) |
| `strategy_backtest.py` | Runs strategy classes over daily bars by the rules of live trading (`docs/specs/strategy-backtest/spec.md`) |
| `daily_fills.py` | Whether and at what price an order fills on a daily bar, and what it costs. Used by `strategy_backtest.py` |
| `simulated_account.py` | Positions, trades and equity of `strategy_backtest.py`, in each view currency |
| `strategy_runs.py` | Runs `strategy_backtest.py` on stored data and saves the run in `strategy_registry.sqlite` (tables `backtest_*`) |
| `research_rules.py` | Windows of walk-forward, the choice of a search with its overfitting flag, and the confidence score. It only calculates. No other place has such a rule |
| `research_steps.py` | Search, walk-forward and the check on unseen data for one saved version of a strategy |
| `step_base.py` | What all steps of research share: the request, the exact form, saving a step, and the unseen days |
| `robustness.py` | Doubled costs, stress periods, Monte Carlo and correlation, each from a saved run of the same form. No run is saved |
| `cycle.py` | The full cycle: runs the single steps in order and skips those that are done |
| `research_path.py` | Where each built strategy stands from idea to live, for `research.py path`. It only reads, and judges with the functions of the steps and of promotion |
| `tries.py` | Runs many combinations of numbers at once, in several processes |
| `references.py` | Repeats the reference runs |
| `holding.py` | What holding the same funds, or cash, would have been worth on the days of a backtest |
| `promotion_preview.py` | What a promotion would do. It writes nothing |
| `promotion.py` | What a strategy needs before it trades on paper, promotion, recheck and retirement of releases |
| `live_promotion.py` | The step from paper to the live account |
| `sessions.py` | Sessions of each market, from `exchange_calendars` |
| `portfolio_simulator.py` | RealTest-inspired bar-by-bar portfolio simulation with ranking |
| `trade_analysis.py` | MAE/MFE trade excursion analysis with entry-factor tagging |
| `universe_adapter.py` | Universe strategy backtest adapter with turnover tracking (US-10) |
| `__init__.py` | Public API exports via `__all__` |

- NEVER import from `src/gateway/` or `src/execution/`. No real orders. No TWS connections.

### `src/data/`

| File | Responsibility |
|------|---------------|
| `historical/downloader.py` | IBKR historical data fetcher with pacing (DI-01–DI-08) |
| `historical/normalizer.py` | Trading hours parsing, gap detection, placeholder insertion |
| `historical/parquet_store.py` | Parquet read/write, append-and-rename, one lock for each contract between processes |
| `historical/accepted_jumps.py` | Price jumps marked as real (`research.py accept-jump`), read by live trading and the backtest |
| `historical/exchange_rates.py` | Daily exchange rates from IBKR (`research.py rates`), stored under `CASH/GBP.USD` |
| `historical/metadata.py` | SQLite metadata index for download state |
| `historical/download_service.py` | Batch download orchestration |
| `historical/resolver.py` | Contract resolution |
| `historical/progress.py` | Progress tracking |
| `historical/models.py` | Pydantic contract specification models for download requests |
| `historical/importing.py`, `import_checks.py`, `import_validation.py`, `import_preview.py` | Import of price files of other providers: refuses instead of guessing |
| `historical/providers.py`, `compare_providers.py` | One folder for each provider, so prices never mix, and how two differ |
| `historical/ingest.py` | User-sourced OHLCV data import — CSV/TSV/Excel parsing, validation, Parquet storage |
| `historical/reconciliation.py` | Metadata reconciliation — detect and purge orphaned metadata entries |
| `live/feed_manager.py` | Live market data subscription management (CT-04, CT-05) |
| `live/aggregator.py` | TimeframeAggregator — multi-timeframe OHLCV fold with cross-timeframe verification |
| `live/bar_accumulator.py` | BarAccumulator — tick-to-bar construction with wall-clock aligned timers |
| `live/gap_fill.py` | GapFillCoordinator — reconnection gap-fill with 11s pacing and chunking |
| `research_client.py` | Synchronous ibapi connection for research.py |
| `mock_generator.py` | Synthetic OHLCV data for testing (TV-05) — planned, not yet built; current synthetic data generation is in `src/strategy/validation_gate.py:_generate_synthetic_ohlcv()` |

### `src/dashboard/` (Feature 6.2)

| File | Responsibility |
|------|---------------|
| `app.py`, `settings.py`, `security.py`, `navigation.py`, `rendering.py`, `formatting.py` | The application, its accounts, the check of every request, and what all pages share. A route module adds its pages by `PAGES` |
| `actions.py` | The only door for changes: who asks, what is allowed, confirmation, record |
| `store.py` | Reads the trading databases, read-only. `signals.py`, `performance.py`, `activity.py` and `drift_data.py` read theirs in the same way |
| `own_db.py` | `data/dashboard.sqlite`: jobs, actions, wishes, comparisons, incident reports |
| `trading_process.py` | Starts, stops and restarts `live.py`. The only source of an account's state |
| `live_client.py` | The only caller of the API of `live.py` |
| `portfolio_file.py`, `portfolio_change.py` | The only writer of a portfolio file, and what has to be so before a change is saved |
| `live_start.py` | The smaller size at the start of live trading, and whether the full one is offered |
| `live_api.py` | The API inside `live.py`. It answers only requests with the token of this start, and `OperatorControl` carries them out |
| `jobs.py`, `job_process.py`, `preview_process.py` | The queue of `research.py` processes, which go on when the dashboard is closed |
| `watcher.py`, `comparer.py`, `incidents.py` | Threads: trading that died or hangs, the daily comparison with the backtest, the daily incident report |
| `*_routes.py` | The pages and their parts |
| `*_view.py`, `*_words.py`, `figures.py`, `step_pages.py` | What a page shows, in words. No HTML and no writing |

- Pages never guess. What is not known is `None` and shown as "not known", never as zero. A command without an answer raises `ActionFailed` ("nobody knows"), not `ActionRefused`.
- A page judges nothing: marks, flags and passes come from `research.py` or `src/core/`.
- FastAPI + HTMX, bound exclusively to `127.0.0.1`.
- No imports from `src/backtest/`, `src/gateway/` or `src/execution/` (`lint-imports`).
- No order submission from the dashboard: a command goes to `live.py`, which sends it through the risk gate.

### `src/notifications/` (Telegram alerts)

- `telegram.py` sends from a thread of its own, so nothing that trades waits. `setup.py` is `python live.py telegram`.
- Only `live.py` and `src/dashboard/` create a notifier. `src/execution/` knows `NotifierProtocol` and `src/core/alerts.py`, not this package.
- May import only `src/core/` (`lint-imports`). Rules: `execution-live.md`, section 14.

---

## 4. Cross-Contamination Prevention

### Bidirectional Isolation (enforced by `import-linter` in CI)

| Source Module | CANNOT Import From |
|---------------|-------------------|
| `src/gateway/` | `src/backtest/`, `src/execution/` |
| `src/execution/` | `src/backtest/` |
| `src/backtest/` | `src/gateway/`, `src/execution/` |
| `src/strategy/` | `src/gateway/`, `src/execution/`, `src/backtest/` |
| `src/indicators/` | `src/gateway/`, `src/execution/`, `src/backtest/`, `src/data/` |
| `src/core/` | `src/gateway/`, `src/execution/`, `src/backtest/`, `src/dashboard/` |
| `src/cli/research/` | `src/gateway/` |
| `src/dashboard/` | `src/gateway/`, `src/execution/`, `src/backtest/` |
| `src/notifications/` | everything but `src/core/` |

### Permitted Dependency DAG

```
src/core/          ← imported by everything
src/indicators/    ← imported by strategy, backtest, gateway, execution
src/strategy/      ← imported by backtest, execution
src/data/          ← imported by backtest, execution
src/gateway/       ← imported by execution and `live.py` only
src/execution/     ← imported by `live.py` only
src/backtest/      ← imported by nothing (invoked via research.py directly)
src/notifications/ ← imported by dashboard (and `live.py`)
```

- No circular dependencies. No relative imports crossing module boundaries.
- Intra-execution subpackage imports are permitted (e.g. `src.execution.orders.risk` may import from `src.execution.state.state` via TYPE_CHECKING guards). The subpackages are internal to `src/execution/` and do not introduce new cross-package boundaries.

---

## 5. Backtest Execution — Native Host

- All Vectorbt/Zipline runs natively in host Python 3.12+ venv via `uv`.
- Invoked from `research.py` via direct Python imports — no subprocess, no Docker.
- Results written to `research/` output directory.
- NEVER import `vectorbt` or `zipline` in `src/gateway/` or `src/execution/`.

---

## 6. Database File Isolation

| Database | Location | Accessed By | Purpose |
|----------|----------|-------------|---------|
| `strategy_registry.sqlite` | `./research/` | `research.py`, `src/backtest/`. Live trading only reads the releases and the accepted jumps | Strategy lineage, backtest metrics, releases, accepted price jumps |
| `live_state.sqlite` | `./data/` | `live.py`, `src/execution/` | Positions, orders, PnL, PermIds |
| `audit.sqlite` | `./data/` | `live.py`, `src/execution/` | Signal history, fills, risk events |
| `dashboard.sqlite` | `./data/` | `dashboard.py` | Display settings, jobs, the record of actions, comparisons and incident reports. Nothing that trades reads it |

- NEVER access `live_state.sqlite` or `audit.sqlite` from backtest code. Commands of `research.py` read them only through `src/core/releases.py` and `src/core/traded_past.py`, which cannot change them.
- NEVER share SQLite connections across threads. A transaction belongs to the connection, so a second thread commits or rolls back the first one's writes. Every write to `live_state.sqlite` happens on the event loop, heartbeat and backup included.
- `order_audit`, `strategy_signals`, `portfolio_equity`, `strategy_equity` and `currency_exposure` are in `audit.sqlite`; positions, trades, session state and the last exchange rate are in `live_state.sqlite`.
- `portfolio_equity` and `strategy_equity` have one row for GBP and one for USD each day. A query must filter on `currency`, or it counts everything twice.
- New or changed tables need a migration step in `StatePersistence` and an increase of `CURRENT_SCHEMA_VERSION` or `CURRENT_AUDIT_SCHEMA_VERSION`.
- `src/core/events.py` is the single source of TWS event models. Do not define private copies.

---

## 7. Configuration File Placement

| File | Location | Purpose |
|------|----------|---------|
| `config.yaml` | `config/` | Primary system configuration |
| `portfolio_paper.yaml` | `config/` | Strategies, weights and limits of the paper account. Nothing in it may also stand in `config.yaml` |
| `config_live.yaml`, `portfolio_live.yaml` | `config/` | The same two for the live account. Only templates (`.example`) are in the repository |
| `dashboard.yaml` | `config/` | Accounts, port and time zone of the dashboard, and whether it may start live trading (off) |
| `.env` | project root | Secrets (gitignored) |
| `.env.example` | `config/` | Template (committed) |
| `pyproject.toml` | project root | Dependencies, Ruff, import-linter |
| `uv.lock` | project root | Locked dependency hashes |

---

## 8. Naming Conventions

- Files/modules: `snake_case`. Descriptive names indicating single responsibility. No `utils.py` or `helpers.py`.
- Classes: `PascalCase`. Abstract bases prefixed with `Base`. Protocols suffixed with `Protocol`.
- Functions/methods: `snake_case`.
- Constants: `UPPER_SNAKE_CASE`. All magic numbers as named constants.

---

## 9. `__all__` Exports

Required in `__init__.py` of: `src/core/`, `src/strategy/`, `src/indicators/`, `src/gateway/`, `src/execution/`, `src/data/`, `src/dashboard/`, `src/cli/`.
Keep alphabetically sorted. Package `__init__.py` re-exports the names that downstream modules actually consume across package boundaries; it is not required to mirror every public name in every sub-module. Module-level `__all__` (e.g. `src/core/errors.__all__`) MUST list every public name in that module. When a new public name is added to a module, update the module's own `__all__`; add it to the package `__init__.py` only if it will be imported as `from src.core import X` by external consumers.

---

## 10. Test Directory Structure

```
tests/
├── unit/              # Mirrors src/ structure exactly
│   ├── execution/
│   │   ├── orders/        # Tests for src/execution/orders/
│   │   ├── state/         # Tests for src/execution/state/
│   │   ├── orchestration/ # Tests for src/execution/orchestration/
│   │   ├── positions/     # Tests for src/execution/positions/
│   │   └── universe/      # Tests for src/execution/universe/
├── integration/
│   ├── live_pipeline/
│   ├── data_pipeline/
│   └── backtest_pipeline/
└── conftest.py
```

- No test files inside `src/`. No imports from `src/gateway/` or `src/execution/` in `tests/unit/backtest/` or vice versa.
