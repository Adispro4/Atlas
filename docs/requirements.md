# Product Requirements — IDs, Configuration, Logging

## 1. System Overview

| Attribute | Value |
|-----------|-------|
| Python | 3.12+ |
| Async | Native `asyncio` |
| UI | FastAPI + HTMX (127.0.0.1 only) |
| Broker | Interactive Brokers TWS API (raw `ibapi` — no `ib_insync`) |
| Data | Parquet (primary), SQLite (metadata/state) |
| GPU | Deferred (CPU-only at launch) |

---

## 2. Configuration Schema (config.yaml)

Immutable during live execution. Loaded by all three entry points. Validated via Pydantic at startup (fail-fast before any socket).

Amounts in `risk` are in `risk.base_currency`. `live.py` needs every one of them named in the file, and refuses the old names ending in `_usd`.

```yaml
ibkr:
  host: "127.0.0.1"
  port: 7497
  client_id_live: 1
  client_id_paper: 2
  client_id_dry_run: 3
  client_id_research: 4
  heartbeat_timeout_sec: 10
  outbound_msg_rate_limit: 50
  trading_mode: "paper"  # "live" | "paper" | "dry_run"

storage:
  historical_data_path: "${DATA_DIR}/historical"
  strategy_registry_db: "./research/strategy_registry.sqlite"
  live_state_db: "./data/live_state.sqlite"
  audit_db: "./data/audit.sqlite"
  log_dir: "./logs"
  portfolio_file: null  # Holds the strategies, weights and limits, see below. null: they stand in this file

risk:
  base_currency: "GBP"  # GBP | USD: the base currency of the IBKR account
  kill_switch_max_drawdown_pct: 5.0
  drawdown_reference: "high_water_mark"
  daily_drawdown_reference: "session_start"
  max_position_size: 50000
  daily_loss_limit: 10000
  per_strategy_max_notional: 25000
  per_strategy_max_contracts: 100
  concentration_limit_pct: 30.0
  max_currency_exposure_pct: null  # Per foreign currency, % of equity. null: shown, not limited
  margin_excess_liquidity_floor: 5000
  gap_scenario_action: "flatten_and_halt"
  reconciliation_policy: "auto_adopt"  # a position differs from IBKR: take over its figure and pause ("auto_adopt"), or change nothing and pause, and do not start ("halt_and_alert")
  initial_equity: 100000.0
  price_cap_pct: 0.5  # Max deviation of entry limit from market (0.1-5.0%)
  entry_collar_pct: 2.0  # Worst entry price for orders before the open, relative to the last close
  entry_stop_limit_pct: 2.0  # Entries that wait for a price: how far beyond it they may pay. null: the prices of the strategy only
  plain_stop_reserve_pct: 5.0  # Such entries without a price limit: set aside for a gap
  liquidation_limit_steps_pct: [1.0, 3.0, 5.0]  # Kill switch: distance through the latest price (1-5 steps, 0.1-20.0%)

capital:
  allocation_model: "weighted"
  strategy_weights: {}
  reservation_mode: "hard"

backtest:
  default_slippage_bps: 2
  transaction_cost_model: "tiered"
  oos_split_ratio: 0.3
  data_split_method: "temporal"
  london_costs:  # London listings, by currency
    GBP: { model: "basis_points", rate: 5, minimum: 3.00, maximum_pct: 0 }
    USD: { model: "basis_points", rate: 5, minimum: 4.00, maximum_pct: 0 }
  transaction_costs:  # equities: US stocks and ETFs
    equities: { model: "per_share", rate: 0.005, minimum: 1.00, maximum_pct: 0.5 }
    futures: { model: "per_contract", rate: 0.85 }
    options: { model: "per_contract", rate: 0.65, minimum: 1.00 }
    fx: { model: "basis_points", rate: 0.2 }

llm:
  provider: "generic"
  model: ""
  api_key_env_var: "LLM_API_KEY"
  max_refinement_iterations: 3

strategy:
  computation_time_budget_ms: 100
  budget_violation_warn_threshold: 1
  budget_violation_disable_threshold: 3

drift:
  look_share: 0.20  # first limit: the fall that 20 of 100 working strategies reach in a year
  act_share: 0.01   # second limit: the same for 1 of 100

promotion:  # what paper trading needs before a strategy may go live
  paper_trading_days: 30
  paper_months: 3             # as many trades as its backtest makes on average in these months
  paper_months_slow: 6        # the same for a strategy that decides weekly or less often
  paper_least_trades: 3
  paper_most_trades: 30
  allow_live: false          # counts in config_live.yaml only. Only Adam changes it
  live_start_share: 0.25     # of its weight, until the full weight is confirmed
  live_matching_trades: 10   # before the full weight is offered

logging:
  level: "INFO"
  retention_days: 90
  rotate_max_mb: 50

notifications:
  telegram_bot_token_env_var: "TELEGRAM_BOT_TOKEN"
  telegram_chat_id: ""  # empty: TELEGRAM_CHAT_ID in .env
  # muted_events stands in the portfolio file: names of src/core/alerts.py

shutdown:
  mode: "full"  # pause | full
  leave_orders_on_exchange: true

execution:
  lifecycle_policy: "market_close"  # market_close | indefinite | time_bound
  time_bound_default_seconds: 30
  strategies: []  # names of releases (research.py promote); each needs a weight in capital.strategy_weights
  markets:  # when daily, weekly and monthly strategies run, in each market's own time
    US: { run: "09:00", deadline: "09:20" }  # deadline at most 09:25
    LONDON: { run: "07:15", deadline: "07:45" }  # deadline at most 07:49
  listings:  # symbols that are not US stocks
    CSPX: { primary_exchange: LSEETF, currency: USD, market: LONDON, group: SP500 }
    VUAG: { primary_exchange: LSEETF, currency: GBP, market: LONDON, exposure: USD, group: SP500 }
  weekly_rebalance_day: 0  # 0 = Monday
  min_fresh_data_pct: 90.0  # universe strategies: symbols that must have the last close
  eod_refresh_enabled: true  # download universe bars after the close, to save time in the morning

data:
  base_bar_interval: "5 mins"
  aggregation_targets: ["5 mins", "15 mins", "1 hour", "4 hours", "1 day"]
  max_daily_move_pct: 25  # A daily bar further than this from the close before stops the strategies that use it
  max_daily_move_pct_by_symbol: {}  # For example {TSLA: 40}

stress_test:
  scenarios: []  # list of {name, start, end, fail_action} scenario objects

pipeline:
  max_zipline_candidates: 5
  stress_test_thresholds:
    max_drawdown_floor: -0.80
    min_trades_per_scenario: 1
    equity_survival_floor: 0.30
  winner_selection:
    mode: "weighted"  # "single" | "weighted" | "composite_score"
    metric: "sharpe"
    weights: { sharpe: 0.50, calmar: 0.30, max_drawdown: 0.20 }
  sqlite_retry_attempts: 3
  sqlite_retry_backoff_ms: 100

correlation:
  benchmark_symbols: []  # list of {name, symbol, sec_type} benchmark objects
  thresholds:
    redundancy_floor: 0.70
    diversification_ceiling: 0.20
  max_comparisons: 30
  mode: "both"  # "oos" | "full" | "both"
  classification_basis: "oos"  # "oos" | "full"

monitoring:
  position_poll_interval_sec: 30
  position_monitor_enabled: true
  api_port: 8421

ranking:
  enabled: false
  cross_strategy_enabled: false
  universe_ranking_enabled: false
  weights: { momentum: 0.4, strength: 0.3, vol_adj_return: 0.3 }
  lookback_periods:
    momentum_period: 14
    strength_rsi_period: 14
    strength_adx_period: 14
    vol_adj_atr_period: 14
    vol_adj_return_period: 14
  strategy_priority: []
```

### Portfolio file

`storage.portfolio_file` names a second file with what changes in daily use (`src/core/portfolio.py`). `config.yaml` uses `config/portfolio_paper.yaml`, the live template `config/portfolio_live.yaml`. The dashboard writes it (`src/dashboard/portfolio_file.py`).

```yaml
strategies:                # names of releases. Those further up get what is left of a shared limit first
  trend_ko: {weight: 0.10}
risk: {daily_loss_limit: 7800}
muted_events: []           # alerts that are not sent: names of src/core/alerts.py
```

- It becomes `execution.strategies`, `capital.strategy_weights`, `risk` and `notifications.muted_events` at load. Nothing else is allowed in it.
- Beside a weight, a strategy may have `drift_action: automatic` and `pause_at_fall_pct` (DR-05).
- `risk` may hold `initial_equity`, `daily_loss_limit`, `kill_switch_max_drawdown_pct`, `max_position_size`, `per_strategy_max_notional`, `per_strategy_max_contracts`, `concentration_limit_pct`, `max_currency_exposure_pct` and `entry_collar_pct`.
- IF a setting stands in both files, or a name stands in it twice, THEN nothing starts, with a message that names it.
- IF `live.py` starts and the weight or one of these limits changed for a strategy that was not paused, THEN it pauses that strategy and sends an alert (`strategy_terms` in `live_state.sqlite` holds the values of the last start).

### Dashboard file

`config/dashboard.yaml` (`src/dashboard/settings.py`) names the accounts to show.

```yaml
port: 8420
time_zone: Europe/London
research_config: config/config.yaml
research_jobs: 1                    # research processes at once, 1 to 8. The others wait
accounts: [config/config.yaml]      # one config for each account, with its own mode, databases and port
allow_live_start: false             # only Adam sets this to true
```

---

## 3. Logging — Structured, Centralized, Domain-Tagged

### No `print()`. All output via `logging` framework.

Exception: CLI display functions in `src/cli/` and entry point pre-logging bootstrap messages are exempt from the `print()` prohibition.

### Dual Storage
- Rotating JSON text files, one for each process (`logs/live_{mode}.jsonl`, `logs/research.jsonl`, `logs/dashboard.jsonl`): 90-day rolling, structured JSON lines.
- SQLite audit table (`audit.sqlite`): indefinite retention, queryable signal/order history.

### Domain Tags (exhaustive)

| Tag | Source Modules |
|-----|----------------|
| `[SYSTEM.CORE]` | `src/core/*`, `src/gateway/gateway.py`, `src/execution/shutdown.py`, `src/gateway/rate_limiter.py`, `src/gateway/order_ids.py` |
| `[SYSTEM.DATA]` | `src/data/*`, `src/backtest/*` |
| `[STRATEGY.EXEC]` | `src/strategy/*`, `src/execution/orchestration/*`, `src/indicators/*` |
| `[ORDER.MGMT]` | `src/execution/orders/*`, `src/execution/state/*` |

### Rules
- `configure_logging()` called immediately after config validation in every entry point.
- `logging.getLogger(__name__)` in every module.
- Include `domain` extra field in every log call.
- No `logging.basicConfig()`. No stdout/stderr writes.
- Levels: DEBUG=tick-level, INFO=signals/orders/events, WARNING=thresholds, ERROR=recoverable, CRITICAL=fatal.

### Incident Journal (LG-08)
- On any critical event: write standalone JSON to `logs/incidents/` with timestamp, event type, state snapshot, context.
- NEVER rotated or deleted automatically. Permanent forensic record.

---

## 4. Requirement ID Registry

### Gateway (GW)
| ID | Summary |
|----|---------|
| GW-01 | Single persistent asyncio connection to TWS |
| GW-02 | Two-stage pipeline: ibapi queue → janus → asyncio fan-out |
| GW-03 | Outbound: market, limit, stop orders (single-leg) |
| GW-04 | Dual-process live/paper mode |
| GW-05 | Auto reconnection with exponential backoff |
| GW-06 | Runtime consumer registration/deregistration |
| GW-07 | 50 msg/sec outbound rate limiter |
| GW-08 | Centralised order ID dispenser with persistence |
| GW-09 | TWS daily restart survival (23:45 ET) |
| GW-10 | IBKR error code classification (fatal/transient/info) |
| GW-11 | Dead-man's switch (heartbeat timeout) |

### Kill Switch (KS)
| ID | Summary |
|----|---------|
| KS-01 | Cancel all + liquidate open positions, and follow the orders until they fill |
| KS-02 | HTMX dashboard button trigger |
| KS-03 | Platform-conditional IPC (pipe/socket) + filesystem lockfile |
| KS-04 | Auto-trigger on `kill_switch_max_drawdown_pct` breach (from HWM), in the base currency, exchange rates included |
| KS-05 | Gap scenario: first tick breaches → immediate flatten |

### Data Ingestion (DI)
| ID | Summary |
|----|---------|
| DI-01 | Equities, options, futures (extensible); London listings by `execution.listings`; daily exchange rates |
| DI-02 | Strict IB pacing compliance (60 req/10min, 6 concurrent) |
| DI-03 | Chunked downloads with resumable state |
| DI-04 | OHLCV Parquet output with filename metadata |
| DI-05 | Configurable storage path |
| DI-06 | Corporate action adjustments |
| DI-07 | Gap detection and logging |
| DI-08 | Survivorship bias mitigation (delisted retention) |

### Risk Management (RM)
| ID | Summary |
|----|---------|
| RM-01 | High-water mark drawdown reference, in the base currency |
| RM-02 | Pre-market gap risk evaluation |
| RM-03 | Per-strategy position limits (in the base currency, and in contracts) |
| RM-04 | Portfolio concentration limit (30% default); one fund per `group`; optional limit per foreign currency |
| RM-05 | Margin monitoring. IBKR's figures are shown on the Risk page. The floor `margin_excess_liquidity_floor` has no effect yet |
| RM-06 | Computation time budget enforcement (100ms) |

### Execution Manager (EM)
| ID | Summary |
|----|---------|
| EM-01 | Strategy-owned sizing |
| EM-02 | Risk gate interception (truncate to safe threshold) |
| EM-03 | Delta-based execution (target vs current) |
| EM-04 | Independent strategy accounting (virtual ledger) |
| EM-05 | Conflicting signals permitted (opposing positions) |
| EM-06 | Order type construction (market/limit/stop) |
| EM-07 | Capital reservation enforcement |

### Capital Allocation (CA)
| ID | Summary |
|----|---------|
| CA-01 | Weighted fractional allocation |
| CA-02 | Weight sum ≤ 1.0 validation |
| CA-03 | Hard reservation (no cross-strategy borrowing) |
| CA-04 | Available = (equity × weight) - exposure, in the base currency |
| CA-05 | Dynamic rebalancing deferred |

### State & Reconciliation (SR)
| ID | Summary |
|----|---------|
| SR-01 | Position reconciliation on startup, by ticker and currency |
| SR-02 | Order deduplication via PermId |
| SR-03 | Discrepancy handling, alike at a start, after a reconnection and every 30 seconds: take over IBKR's figure, pause the strategies concerned, alert (`outside_changes.py`) |
| SR-04 | PermId tracking (not session-scoped OrderId) |
| SR-05 | Order lifecycle state machine |
| SR-06 | WAL journal mode + synchronous=NORMAL |
| SR-07 | Periodic state backup (5 min + on fill) |
| SR-08 | Corruption recovery (integrity check → fallback to backup) |

### Drift Analysis (DR)
| ID | Summary |
|----|---------|
| DR-01 | The daily returns of each strategy are strung together from the start of its release, and measured after each close. The fall is the distance to the highest point of the last 365 days |
| DR-02 | What to expect comes from the release: the unseen days of its backtest, saved by `promote`. A release without them is shown as not measured |
| DR-03 | Two limits, `drift.look_share` and `drift.act_share`: how many of 100 strategies that still work would fall this far in a year |
| DR-04 | At each limit one prompt on the dashboard and one alert. The operator answers: keep trading, pause, or change |
| DR-05 | Per strategy, `drift_action: automatic` in the portfolio file: new positions at half size from the first limit, a pause at the second or at `pause_at_fall_pct`. The default is `alert` |
| DR-06 | Further signs, reported and never acted on: number of closings, slippage against the backtest |
| DR-07 | The check closes nothing. A paused strategy keeps its stops, targets and closing rules |
| DR-08 | A check that fails never stops trading, and is reported |

### Backtesting (BT, BF, RP)
| ID | Summary |
|----|---------|
| BT-01 | BaseStrategy interface with on_bar()/on_tick() engine hooks |
| BT-02 | Parameter sweep (grid/random) |
| BT-03 | Metrics: Sharpe, Sortino, max DD, Calmar, win rate, profit factor |
| BT-04 | Multi-asset portfolio backtests |
| BT-05 | Configurable slippage and transaction costs, per market |
| BT-06 | (Reserved — ID retired) |
| BT-07 | Mandatory IS/OOS temporal split (70/30 default) |
| BT-08 | Walk-forward optimisation |
| BF-01 | Zipline bundle ingest from Parquet |
| BF-02 | Bundle refresh on new data |
| RP-01 | Sensitivity analysis |
| RP-02 | Markdown report output |
| RP-03 | Action conclusion: Test Further vs Discard |

### Validation Gate (VG)
| ID | Summary |
|----|---------|
| VG-01 | Pydantic schema for BaseStrategy structure |
| VG-02 | Disallowed import detection (AST) |
| VG-03 | Method/property signature validation |
| VG-04 | Pass/fail with violation list |
| VG-05 | Called by both entry points |

### Notifications (NT)
| ID | Summary |
|----|---------|
| NT-01 | Local: structured log, and the Logs and Incidents pages of the dashboard |
| NT-02 | Remote: Telegram, sent from a thread of its own |
| NT-03 | The events of `src/core/alerts.py`. `muted_events` in the portfolio file switches some off, never the kill switch, a failed start or an end after an error |
| NT-04 | Graceful degradation (never block trading) |
| NT-05 | More of the same event within 60 s are sent together, none is dropped |
| NT-06 | A summary after each morning run and after each day (`summaries.py`) |
| NT-07 | The dashboard reports a trading process that died or hangs (`watcher.py`) |

### Shutdown (SD)
| ID | Summary |
|----|---------|
| SD-01 | Pause mode: stop signals, keep positions + stops |
| SD-02 | Full shutdown: persist state, disconnect, terminate |
| SD-03 | Dashboard + CLI triggers |
| SD-04 | Startup recovery via reconciliation |
| SD-05 | Timestamped state snapshot to audit DB |

### Dashboard (DB)
| ID | Summary |
|----|---------|
| DB-01 | Positions, orders and profit of each account, per strategy and together. Pages ask again every 5 seconds (HTMX), no push |
| DB-02 | What is not known is shown as such, with its age. Never an old figure as if it were new |
| DB-03 | Commands: start, stop, pause, resume, take out, close, reduce, weights and limits, kill switch. Each is confirmed and recorded. The API of `live.py` needs the token that each start writes beside `live_state.sqlite` |
| DB-04 | Kill switch: one click and one confirmation, also while the trading process hangs. Only Adam deletes the lockfile, by hand |
| DB-05 | Signals and orders: wanted, sent, filled, refused, with the reason in words and the log lines around it |
| DB-06 | Connection, heartbeat and next runs of each account, logs, databases, clean-up |
| DB-07 | Risk and capital page: use of each limit, margin, cash. Currency page: use of GBP and USD |
| DB-08 | Incident report for each trading day, with a note, "solved", and a text file for an investigation |
| DB-09 | Everything of research, from the idea to the promotion, through commands of `research.py` |
| DB-10 | `GET /api/state` of the API of `live.py` |
| DB-11 | Daily comparison of every release with a replay of its backtest, and the Drift page |
| DB-12 | Weights and limits change only while the strategies that they affect are paused |
| DB-13 | Listens on `127.0.0.1` only, refuses foreign `Host` and `Origin`, and every change needs the token of its page |
| DB-14 | A release goes from paper to live on its own page, once paper has shown enough, and starts with a part of its weight |

The full list with its reasons: R1 to R105 in `docs/specs/dashboard/spec.md`.

### Contract Layer (CT)
| ID | Summary |
|----|---------|
| CT-01 | Multi-asset contract model (Equity, Future, Option, FX) |
| CT-02 | Continuous front-month futures (no roll at launch) |
| CT-03 | Option expiry force-close/roll |
| CT-04 | Market data line budget (100 concurrent max) |
| CT-05 | Feed deduplication (reference counting) |

### Strategy Lifecycle (SL)
| ID | Summary |
|----|---------|
| SL-01 | State persisted in live_state.sqlite |
| SL-02 | Transitions logged to audit DB |
| SL-03 | Dashboard displays current state |
| SL-04 | Invalid transitions rejected |

### Strategy Registry (SV)
| ID | Summary |
|----|---------|
| SV-01 | Dedicated SQLite at strategy_registry_db |
| SV-02 | Fields: name, source hash, timestamp, LLM, metrics, status |
| SV-03 | Duplicate detection by source hash |
| SV-04 | CLI query interface in research.py |
| SV-05 | Promotion flag for live approval |

### Universe Strategy (US)
| ID | Summary |
|----|---------|
| US-01 | BaseUniverseStrategy ABC: generate_portfolio(universe_data) → PortfolioTarget |
| US-02 | Universe of up to 500 instruments as input, ~20 output positions |
| US-03 | Rebalance frequency: daily, weekly, or monthly (configurable) |
| US-04 | Scheduled-wake execution model (no continuous event loop) |
| US-05 | EOD data from ParquetStore (no live feed for full universe) |
| US-06 | Batch delta order submission (target vs current positions) |
| US-07 | Portfolio-level risk (weight limits, sector caps) instead of per-trade SL/TP |
| US-08 | Bracket enforcement exempted for universe strategy orders |
| US-09 | Coexists with single-symbol BaseStrategy in same live process |
| US-10 | UniverseBacktestAdapter for research.py simulation path |

---

## 5. Backtesting Pipeline — Canonical Flow

Every step runs the rules that trade (`strategy_backtest.py`) on one exact form of a strategy, and saves what it tested. `research.py` or the dashboard starts them, one at a time or as a full cycle.

```
Definition or strategy file → backtest on the first 70% → search and walk-forward, if numbers were tried
    → check on the unseen 30%, confidence score → stress periods, doubled costs, Monte Carlo (shown, not required)
    → research.py promote → release with its expected returns → paper (paper_evidence.py)
    → research.py go-live → live, with a part of the weight until enough trades match
    → drift check in live.py, and the daily comparison on the dashboard
```

`docs/specs/dashboard/spec.md`, section 7, has the criteria of each step. The older engines (vectorbt sweep, Zipline, `pipeline`) remain for screening only: a result of theirs cannot be promoted.

### Locked Decisions
- No Docker. Native host Python 3.12+ venv.
- JSON param handoff interim (migrates to Registry DB later).
- Single Parquet source for both Vectorbt and Zipline.
- The drift check is live-side (`src/execution/orchestration/drift_check.py`, arithmetic in `src/core/drift.py`), not research.
- Its baseline is stored in the release (`strategy_releases.expected`).

---

## 6. Feature Build Order

See `roadmap.md`.

---

## 7. Dependency Summary

| Package | Role |
|---------|------|
| `ibapi` | Raw TWS API (bundled with TWS, not PyPI) |
| `numpy` | Numeric computation |
| `pandas` | Data manipulation |
| `pyarrow` | Parquet I/O |
| `pydantic` | Schema validation |
| `pytest` | Test harness |
| `fastapi` + `uvicorn` | Dashboard |
| `httpx` | HTTP (Telegram, API of `live.py`) |
| `janus` | Dual sync/async queue (ibapi bridge) |
| `pywin32` | Kill switch named pipe (Windows only, conditional) |
| `pyyaml` | Config parsing |
| `python-dotenv` | .env loading |
| `vectorbt` | Vectorized strategy screening |
| `zipline-reloaded` | Event-driven portfolio simulation |
| `matplotlib`/`plotly` | Report plots |

---

## 8. Future Development (Deferred)

- Multi-leg/combo orders | Futures rolling | GPU backtesting | Market replay
- PDF reports | Additional asset classes
- Config hot-reload | Extended notifications (Email, Discord, Slack)
- Market regime classification (`regime_context`) | DB schema migration tooling
- AI generation module (`src/ai_generation/`) | UI capital allocation panel
- Tick-level data storage | Docker containerization
- Universe strategy sector classification data source | Dynamic capital rebalancing across universe strategies
