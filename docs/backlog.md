# Backlog

Open faults and follow-ups. Delete an item when it is resolved; git keeps the history.
Check this file before changing a module.

- **T1**: fix before merge. **T2**: fix soon after merge. **T3**: consider for later.
- Resolved items up to December 2026 are in git history: `git show 4352f44:.kiro/docs/review_backlog.md`.
- File paths in older entries predate the `src/execution/` split into subpackages.

## Tests that write into the real project folders (found 29 December 2026)

- [ ] `tests/integration/backtest_pipeline/test_pipeline_real_data.py` overwrites `research/optimized_params/EMAMomentum_STK/5 mins/AAPL.json` and `AAPL_full_grid.csv`. Point its output at `tmp_path`.
- [ ] Some tests write fake incident files to `logs/incidents/`, and test charts and reports to `research/adhoc`, `research/reports/test` and the `mock_strategy` results. The dashboard would show these as real. Point them at `tmp_path`.

## Data

- [ ] **Daily bars of options cannot be downloaded**, because IBKR has none (error 162). If options are to be researched on daily bars, download hourly ones and combine them.
- [ ] `parse_trading_hours()` only reads the old TWS hours format (`20261229:0930-1600`). TWS now sends `20261229:0930-20261229:1600`, so gap detection after downloads is always skipped with a warning, and the feed manager's hours check always fails. Fixing it will start inserting placeholder bars into stored history, so check the result on a copy first.
- [ ] `research.py ingest`: with an `Adj Close` column only the close is adjusted, so bars before a split fail the high/low check and are dropped. A file with several symbols is mixed into one series. Planned in `docs/specs/dashboard/spec.md`, R88 to R90.
- [ ] `research.py ingest` reads dates such as `01/02/2024` as month first (`ingest.py:702`, `dayfirst=False`) without a word. Dashboard plan R89.

## Old research commands (found 29 December 2026)

The dashboard plan replaces them by steps on the live rules (R84 to R86). Until then, do not rely on them one after the other.

- [ ] `research.py pipeline` needs a Zipline bundle (`ibkr_stk`) that no command creates, and `exchange_calendars` and Zipline are missing in `pyproject.toml`.
- [ ] The pipeline does not save the winner's parameters for the later commands, and picks the winner by figures that include the 30% kept aside.
- [ ] Sweep and pipeline store a strategy under its class name (`SMACrossover`). Walk-forward, stress test, Monte Carlo, correlation and evaluation accept lower-case names only.
- [ ] `research.py trade-analysis` calls `VectorbtAdapter.execute_vectorized()` with arguments that do not exist (TypeError).
- [ ] Walk-forward, sweep and stress windows start without warm-up bars, so indicators are empty at first.
- [ ] `src/backtest/sensitivity.py` passes the length of a bar in hours to `MetricsCalculator.compute_all()`, which expects minutes, so Sharpe and volatility of its own runs are about 7.7 times too high (square root of 60). Comparisons between settings are not affected.

## Tables that are never filled (found 29 December 2026)

- [ ] `drift_evaluations` (`DriftMonitor` is never evaluated) and `signal_rankings` (`live.py` passes no ranker). Dashboard plan R92.

- [ ] **`research.py update` can join bars from before and after a split.** It downloads new bars only. A large split shows as a jump in the backtest's findings, a small one not. Compare overlapping days with `scale_change()` (`src/core/bar_checks.py`), as the live scheduler does, and download the whole history again. T2.

## Live path faults (29 December 2026)

Repaired for daily and weekly US stock and ETF strategies: `docs/specs/live-path-wiring/spec.md`.

Left out of that work:

- [ ] **Isolated and disabled strategies.** After an error the strategy is deregistered, so its closing rule stops. The third isolation disables it, and no code can bring it back. Dashboard plan R97.
- [ ] **Position differences are handled in three ways**: at a start (only the first strategy with the symbol is corrected, trading goes on), after a reconnection (orders only) and every 30 seconds (shared by position, strategies paused). Dashboard plan R91.
- [ ] **Isolations of universe strategies** are counted in memory only, so a restart sets the count to zero.
- [ ] **Margin** (IBKR `ExcessLiquidity`, requirement RM-05) was never built. Dashboard plan task 23 shows it. A limit on it is needed before futures and short positions.

- [ ] **The API of `live.py` accepts requests from any website open in the browser**, because it checks neither origin nor a token. Planned: same, R41.
- [ ] **An older `audit.sqlite` still has the empty table `signal_audit`.** Atlas no longer creates it, and no migration drops it (`src/execution/state/state.py`). T3.
- [ ] **Missed mornings leave no signal row** if Atlas was not running or had no trading calendar. Rows exist only for runs that began. A page must report a trading day without rows as missed.
- [ ] **Intraday strategies, deferred by Adam (29 December 2026).** They need a paid IBKR API data subscription, which Adam will arrange. Then: call `reqMarketDataType` in `live.py`, read delayed tick types on paper, route historical-wake replies per request, prefill warm-up bars in tick mode, and run the end-to-end tests for both dispatch modes. Until then they are refused at activation.
- [ ] **A split before the open is not noticed until the bars of that day are there.** Orders on the morning of a split still use the old price and quantity, and the ledger, stop-loss and target of a held position stay on the old scale. Boot reconciliation finds the wrong quantity at the next start only. IBKR sends no notice of coming splits through the API that Atlas uses. T2.
- [ ] **Limits per position, sector and turnover have no effect live.** `live.py` creates neither `PortfolioRiskPolicy` (`risk.portfolio`) nor `SignalRanker` (`ranking`), so these settings are read and ignored. The strategy backtest ignores them too, as it follows live. Connect both in live and in the backtest, or refuse a config that sets them. T2.
- [ ] **Drift is never evaluated**, and `DriftMonitor._execute_flatten()` empties the ledger without sending an order. Do not connect it as it is. Dashboard plan R73 and R103 replace its calculation and its close step.
- [ ] **Futures, options and forex** need a contract multiplier in the ledger before they can trade live. It has a currency, GBP or USD only.
- [ ] **Built-in strategies cannot trade live.** `sma_crossover` and `rsi_mean_reversion` return a fixed 0 from `generate_signals()`.
- [ ] **`pause` shutdown mode** exits the process, so `resume` cannot be reached.
- [ ] **A position closed in TWS adds no profit or loss** to the ledger, because the price is not known. Equity is off by that amount until corrected.
- [ ] **Universe strategies with `atr_bracket`** get their stops once, with the entry. `restore_protection()` skips all universe strategies, so a stop lost later is not put back.
- [ ] **Splits.** Stored daily bars are only extended, so after a split the older bars are on another scale than the new ones. Download the whole history again when the overlap differs.
- [ ] **Small daily corrections.** A daily universe strategy trades every difference of one share. A minimum trade size per symbol would save commissions.
- [ ] **Universe ranking** (`ranking.universe_ranking_enabled`, not connected in `live.py`) skips buys that lack capital instead of waiting for the sells.
- [ ] **Alerts.** Several `send_alert()` calls do not match `NotifierProtocol` (no `event_type`, or an unknown severity), in `shutdown.py`, `drift.py`, `ranking.py`, `risk.py` and `dispatcher.py`. No notifier exists yet. Correct them when it is built.
- [ ] **Kill switch without a connection.** If TWS is disconnected at that moment, Atlas cannot liquidate: nothing is cancelled or sold. The stops and targets stay, the log says so, and Atlas exits. It could wait a short time for the connection instead.
- [ ] **Expiry of `time_bound` entries** marks the order `CANCELLED_EXPIRED` before IBKR confirms the cancel, so a fill in between looks like a fill of a cancelled order. Only intraday entries use it.
- [ ] **US ETFs cannot be bought on this account.** IBKR refuses SPY with error 201, because it has no Key Information Document for retail clients under MiFID. Expect the same for other US ETFs. Their data downloads normally, and SPY's trading hours still serve as the calendar. The refusal comes only with the first order, so a strategy on a US ETF activates and then never trades. Check for this at activation.
- [ ] **Account names and the handshake cross threads directly.** `nextValidId` sets an `asyncio.Event`, and `managedAccounts` an attribute, from the ibapi thread. The rules want janus for this, but its dispatcher starts only after `connect()`. The rules should name this exception, or `connect()` should read the queue itself.
- [ ] **Market data after code 1101.** TWS drops data requests then. Account updates are requested again, and tick subscriptions are not. Needed for intraday strategies.

## London and currencies (found 30 December 2026)

- [ ] **A position that reconciliation adopts has entry price 0** (`_apply_adoption()` in `src/execution/state/reconciliation.py`, policy `auto_adopt`), so its full value counts as profit, or as loss if it is short. Equity and the equity peak are then wrong. T2.
- [ ] **`risk.margin_excess_liquidity_floor` is read by no code.** It is validated in `src/core/config.py`, and `live.py` requires it in the file. See RM-05 below.
- [ ] **The signal ranker does not convert its notionals** (`src/execution/orders/ranking.py`): quantity times price, in the listing's currency, is compared with capital in the base currency. It has no effect while `live.py` passes no ranker. Convert before connecting it.
- [ ] **Backtests round prices to cents**, not to the steps of a London fund (`src/backtest/strategy_backtest.py` calls `to_tick()` and `derived_entry_price()` without steps). The difference is below one step, at most 0.02%. T3.
- [ ] **In a backtest with both markets, London's day is complete before New York decides**, stops and targets of the whole London session included, although New York's run is during London's day. Each turn uses the exchange rate of the last session of its own market. T3.

## Parameter sweeps (found 31 December 2026)

- [ ] **Sweeps saved before the fills were corrected are not comparable** with later ones (`fill_rules` 2 in the sweep JSON). Old `*_full_grid.csv` files hold the old numbers, and the sensitivity analysis can read them. Delete them, or run the sweep again.
- [ ] **vectorbt does not run in the locked environment**: `vectorbt-rust` is not in `uv.lock`, and vectorbt 1.0.0 does not import with plotly 7. Sweeps use NumPy instead, with the same results. The path could be removed.
- [ ] **Sweeps charge London symbols the US costs**, and count a day as 390 minutes in London too. The strategy backtest is right in both.
- [ ] `src/cli/research/advanced_commands.py` (line 642) calls `VectorbtAdapter.execute_vectorized()` with parameters that it does not have, so that part of the trade analysis always fails.

## Portfolio simulator (found 31 December 2026)

- [ ] **`fixed_fractional` and `atr_scaled` sizes never trade unless the stop-loss or target uses the ATR too.** The ATR is worked out only for those, so the size is 0. No warning is shown.
- [ ] **An entry before the ATR has enough bars gets no stop-loss or target** if these are set by the ATR. Such a signal should not trade.
- [ ] An `absolute` stop-loss or target on the wrong side of the entry is mirrored to the right side (stop 115 for a long at 110 becomes 105). Only the `STOP` fill model refuses it.
- [ ] The simulator charges London symbols the US costs (`backtest.london_costs` is read only by the strategy backtest), and adds up amounts in different currencies.
- [ ] In a run with several exchanges, a symbol whose own last session comes before the last one of the run (a holiday) counts as one whose data ended.
- [ ] `docs/specs/realtest-portfolio-simulator/` describes the old fills (EC-6: a stop-loss fills at its price after a gap). `docs/specs/stop-entries/spec.md` replaces them.

## Live prices for London (deferred by Adam, 31 December 2026)

- [ ] **Subscribe to live LSE prices, then repeat the London paper tests.** Paper TWS leaves sells of London funds unfilled for minutes (`docs/ibkr-market-data.md`). The missing subscription is the likely cause, not a proven one. **Until then, paper results of London strategies do not count as a fair test before live trading.**
  1. Adam: subscribe to "LSE UK (L1)", [1.00 GBP a month](https://www.interactivebrokers.co.uk/en/pricing/research-news-marketdata.php) for private investors (price of 31 December 2026). Check in IBKR's Market Data Assistant that it covers CSPX, and share it with the paper account.
  2. Repeat `python -m tools.london_open run` at a London open. Sells should fill within seconds. If they do not, the cause is another one.
  3. A CSPX strategy through `live.py`: entry, and exit with a market order for the day sent before 08:00 (P3 of `docs/specs/london-etfs/spec.md`).
  4. The kill switch with a London position, in London hours (P4).
- [ ] **CSPX is paid in dollars.** Atlas does not convert cash, so buying it from pounds is a loan from IBKR with interest. For now Adam converts pounds to dollars (31 December 2026), and wants to see in the dashboard how much of each currency is in use, and to send conversion orders from there. `currency_exposure.cash` in `audit.sqlite` already has the cash of each currency. The orders need a plan of their own: they are not strategy trades, so the ledger, the gates and the kill switch must know them.

## Deferred by Adam (29 December 2026)

Agreed in principle, to be looked at again before live trading or the move to a server. Evidence: `docs/specs/dashboard/recommendations.md`.

- [ ] **Alert from outside the PC.** If the PC or Atlas is down, no alert can be sent. Ping an outside service after each morning run and in the evening. It alerts when a ping is missing.
- [ ] **Backups.** `live_state` copies are made every 30 seconds and the newest 5 are kept, so they reach back about two and a half minutes, on the same disk. `audit.sqlite` and `strategy_registry.sqlite` have none. Copy all three each day to a second place, keep them for weeks, and test a restore.
- [ ] **Direct price feed of another provider for live trading** (30 December 2026). Imported data is for research only for now, and trading uses IBKR's prices. Dashboard plan R90.
- [ ] **Dividends and delisted shares** in backtests, once there are better data feeds.
- [ ] **Move to a server (VPS)** for live trading. Needs a command that carries a release from one machine to the other, and an encrypted tunnel to the dashboard.

## Live test faults (29 December 2026)

From running the live tests that place no orders on paper TWS: 47 of 65 passed.

- [ ] `test_position_monitor_live.py` holds four placeholders that only skip. `tests/e2e/test_paper_tws.py` now covers them. Delete the file?
- [ ] Plain `pytest` runs live tests by default (`pytest_configure` in `tests/conftest.py`). Consider making them opt-in again.

## Rule questions for Adam

- [ ] May non-critical audit writes, made after the main state change has committed, catch every exception? The rules forbid a bare `except Exception` in the live path outside gateway callbacks.
- [ ] `DataIngester` reads private `ParquetStore` methods to find a file path. A public method would remove this breach of the encapsulation rule.

- [ ] The error table in `.claude/rules/execution-live.md` calls 10147 a used order ID that halts trading, and always rejects on 399. IBKR documents 10147 as "order to cancel not found", 103 as the duplicate order ID, and 399 is also used for notes on accepted orders. The code already ignores a late 10147 and notes with 399. Correct the rule, `errors.py` and `test_ibkr_errors.py`?

## Feature 3.8 — Research Pipeline Orchestrator (2026-09-01)

### T3: Consider for Future

- [ ] `src/backtest/pipeline.py` / `_build_evaluator_chain()` — Duplicates ~10 lines of evaluator instantiation from `EvaluationPipeline.__init__()` (Decision E1, Q15). Accepted per design with a unit test pinning equality. When Feature 7.1 lands and `evaluation.py` is back in scope, consider adding a public `EvaluationPipeline.build_evaluator_chain()` class method.
- [ ] `src/core/config.py` / `__all__` — `PipelineConfig`, `WinnerSelectionConfig`, `StressTestThresholdsConfig` are not exported. Currently no external consumer needs them directly (accessed through `SystemConfig.pipeline`). Consider adding them proactively if test or tooling imports emerge.


## Feature 3.3b — Structured IS/OOS Metrics Migration (2026-09-01)

### T3: Consider for Future

- [ ] `src/backtest/pipeline.py` / `_run_post_sweep()` IS/OOS computation (lines ~2057–2100) vs `src/backtest/zipline_portfolio_engine.py` / `_persist_to_registry()` IS/OOS computation (lines ~1388–1430) — Both independently implement the same `floor(N * (1.0 - oos_split_ratio))` split formula and the `>= 2 bars` guard. The pipeline version passes `None` for trade data (intentional per Req 7.3), while the writer version passes real trade arrays. This dual implementation is correct and documented, but if the split formula ever changes (e.g., a configurable min-bars threshold), both sites must be updated in lockstep. **Consider**: When a third consumer of this split logic appears, extract a shared `split_equity_curve(curve, oos_split_ratio, min_bars=2)` helper into `src/backtest/metrics.py` or a new `src/backtest/_split_utils.py`. Not worth extracting today with only two callers.


## Feature 3.9 — Correlation & Portfolio Fit Analysis (2026-09-02)

### T3: Consider for Future

- [ ] `src/backtest/correlation.py` / `_compute_benchmark_entry()` (line ~1100) — When `curve_mode == "oos"` but `is_bar_count is None`, the method passes `None` to `_derive_oos_equity_curve()` which returns the full curve with a WARNING. This fallback is correct and documented (Req 13.5), but the WARNING will fire once per benchmark × per mode when a caller neglects to pass `is_bar_count`. If the pipeline integration always passes it, this is benign; if the CLI path omits it (which it currently does), the user sees 5–10 repeated warnings. **Consider**: Suppress repeated warnings after the first one per `run_full()` call, or have the CLI resolve `is_bar_count` from the registry before calling the analyzer.
- [ ] `src/core/config.py` / `__all__` — `BenchmarkSymbolConfig`, `CorrelationThresholdsConfig`, `CorrelationConfig` are not exported from `src/core/__init__.py`. Currently accessed indirectly through `SystemConfig.correlation`. Consider adding if external test imports or tooling consumers emerge.
- [ ] `src/backtest/correlation.py` / `_derive_trading_days()` (line ~604) — Fallback branch generates `pd.bdate_range()` which uses a generic business-day calendar (excludes weekends but not exchange holidays). This is adequate for Pearson correlation alignment (a few extra/missing days won't meaningfully change the coefficient), but differs from the true trading calendar used by IBKR. **Consider**: When a shared trading-calendar utility exists (e.g., from Feature 4.3 or a `holidays` library), inject it here for precision.


## Track A/B Audit — Typing Follow-ups (2026-09-03)

### T2: Fix Soon After Merge

- [ ] `src/` (project-wide) / mypy strict mode — 371 errors across 27 files as of 2026-09-02 (Track A finding A-012 added mypy to dev deps). Errors are predominantly missing type annotations, untyped function signatures, and `Any` usage where specific types exist. **Estimated effort**: High — mechanical but touches most source files. Recommend tackling module-by-module starting with `src/core/` (smallest surface, imported by everything) then `src/strategy/`, `src/indicators/`, `src/data/`, `src/backtest/` in dependency order. Run `mypy src/{module} --strict` per module and fix before moving to the next. **Why it matters**: Strict mypy would have caught the B-009 issue (bare `dict` return type on `generate_signals()`) and similar type-honesty gaps at development time rather than during an audit.


## Track C Audit — Post-Extraction Cleanup (2026-09-03)

### T3: Consider for Future

- [ ] `research.py` / backward-compatibility re-exports — After the `src/cli/` extraction (spec_phase_issues #28), `research.py` will re-export names like `_build_parser`, `_parse_date`, `_validate_bar_size` so existing test imports don't break. These re-exports are zero-cost references (not code duplication), but the import paths are stale — tests should eventually import from `src/cli/` directly. **Improvement**: When any test file in `tests/unit/backtest/test_pipeline_cli.py` or similar is touched for other reasons, update its imports from `from research import X` to `from src.cli.research.parser import X` (or equivalent). Once all test consumers are migrated, remove the re-exports from `research.py`. **Why it matters**: Purely hygiene — re-exports work indefinitely but they obscure where code actually lives. No urgency.


## Feature 4.1 — Environment Migration: Anaconda → uv + venv (2026-09-04)

### T2: Fix Soon After Feature 4.1

- [ ] ⚠️ **REVIEW BEFORE LAUNCHING LIVE STRATEGIES** ⚠️ **Migrate from Anaconda base environment to `uv` + project venv** — The project currently runs against the system Anaconda installation (`C:\Users\...\anaconda3\python.exe`) with no virtual environment. `tech_constraints.md` §4 mandates `uv` with locked hashes (`uv.lock`) and pinned exact versions. `product_requirements.md` §1 specifies native Python 3.12+ venv (no Docker). The migration steps are:
  1. Install `uv`: `pip install uv` (or via standalone installer from https://docs.astral.sh/uv/getting-started/installation/).
  2. Create project venv: `uv venv .venv --python 3.12` (uses the project's `requires-python = ">=3.12"` from `pyproject.toml`).
  3. Activate: `.venv\Scripts\activate` (Windows) or `source .venv/bin/activate` (Linux).
  4. Sync dependencies: `uv pip install -e ".[dev]"` to install all production + dev dependencies from `pyproject.toml` into the venv.
  5. The vendored ibapi installs with `uv sync` (`[tool.uv.sources]` in `pyproject.toml` points at `pythonclient/`; ibapi is NOT from PyPI per `tech-constraints.md`).
  6. Generate lockfile: `uv lock` to produce `uv.lock` with pinned hashes.
  7. Verify: `python -m pytest tests/ -x --tb=short` — full suite should pass with the same results as the Anaconda environment.
  8. Update IDE interpreter path to `.venv\Scripts\python.exe`.
  **Why it matters**: The Anaconda base environment includes hundreds of packages not in the project's dependency list, which masks missing-dependency bugs. A clean venv ensures reproducibility and catches import errors early. The `uv.lock` file enables deterministic installs across machines (Windows dev + Linux VPS).
  **Risk**: Low — purely additive. The Anaconda install remains available as a fallback. If any package fails to install in the venv (e.g., vectorbt Rust engine, zipline-reloaded), investigate compatibility and document the workaround before committing to the migration.
  **Estimated effort**: Low (30 minutes if all packages install cleanly, 1–2 hours if vectorbt/zipline need troubleshooting).


## Feature 4.1 — TWS Gateway & Janus Bridge (2026-09-05)

### T3: Consider for Future

- [ ] `src/gateway/gateway.py` / `IBKRGateway._enqueue_kill_signal()` is unused: only tests call it. Remove it or connect it, and correct the exception in `.claude/rules/tech-constraints.md` §2 to match.
- [ ] `src/gateway/gateway.py` / `_enqueue_kill_signal()` — Uses `asyncio.get_event_loop()` which is deprecated in Python 3.12+ when no running loop exists. The fallback path handles `RuntimeError` and sets the event directly, which is correct, but `asyncio.get_running_loop()` would be more idiomatic when called from within async context. **Consider**: Replace with `asyncio.get_running_loop()` and keep the `RuntimeError` fallback for the cross-thread call path where no loop is running in the calling thread.
- [ ] `live.py` / `_signal_handler()` (line ~155) — Uses `sys.exit(0)` directly from a signal handler. In an asyncio context, this raises `SystemExit` which may not cleanly cancel the event loop or allow `__aexit__` to run the disconnect sequence. **Consider**: When Feature 5.5 (Graceful Shutdown) is specified, replace with a shutdown event pattern: set a `shutdown_event` from the signal handler, and have the main coroutine await it to initiate orderly teardown.


## Data Pipeline — Complete-Range Downloads & Metadata Reconciliation (2026-09-05)

### T3: Consider for Future

- [ ] `src/data/research_client.py` / `_collect_historical()` informational error fallback — Any unclassified IBKR error code `>= 2000` is treated as informational and continued through (bars kept collecting). This is correct for all known codes in that range (system messages, farm status), but a hypothetical future IBKR code `>= 2000` that requires aborting would be silently continued. **Consider**: On TWS version bumps, review IBKR's error code changelog and add any new actionable codes to `IBKR_ERROR_POLICIES` before deploying.


## Portfolio Construction & Optimization — Feature Gaps (2026-09-07)

### T3: Consider for Future

- [ ] **Portfolio Construction CLI** — No CLI command exists to select multiple registered strategies, assign allocation weights, and view combined portfolio metrics. The backend capability is built: `ZiplinePortfolioEngine.run()` accepts `list[BaseStrategy]` with `allocation_weights: dict[str, float]` and produces `PortfolioSimResult` with per-strategy and aggregate metrics (Sharpe, drawdown, Sortino, Calmar, etc.) via `_compute_aggregate_metrics()`. The `CorrelationAnalyzer` (Feature 3.9) provides pairwise correlation and diversification flags. What's missing is a CLI frontend — e.g. `research.py portfolio --strategies rsi_mean_reversion,sma_crossover --weights 0.5,0.5 --symbols AAPL --bar-size "5 mins" --start 20240101 --end 20251231` — that lets operators explore different strategy/weight combinations without writing ad-hoc scripts. **Context from smoke test (2026-09-07)**: An equal-weight RSI + SMA portfolio on AAPL produced a full-period Sharpe of 1.58 (vs 0.91 RSI / 1.52 SMA individually), OOS max drawdown of -2.1% (vs -6.0% RSI / -2.5% SMA), and 28% volatility reduction (6.4% portfolio vs 10.5% RSI / 7.3% SMA). These results required a one-off Python script — no repeatable CLI path exists. **Suggested scope**: (1) a `research.py portfolio` subcommand that accepts strategy names from the registry, weights, and date range; (2) runs `ZiplinePortfolioEngine` or `VectorbtAdapter` per-strategy, combines curves, computes aggregate metrics; (3) outputs a comparison table (per-strategy vs portfolio) like the smoke test produced. Could also accept `--from-registry` to auto-load optimized parameters. **Depends on**: Feature 3.3 (Zipline engine, built), Feature 3.9 (correlation, built), strategy registry populated by sweep/pipeline.
- [ ] **Portfolio Weight Optimizer** — No capability exists (built or planned) to suggest optimal allocation weights across a set of strategies. The current system supports manual weight assignment (`config.yaml → capital.strategy_weights` for live, `allocation_weights` dict for backtest) but has no optimization layer that would, for example, run mean-variance optimization, risk-parity weighting, or maximum-Sharpe allocation across a set of evaluated strategies. **Context**: With the correlation data now available (Feature 3.9 produces pairwise r-values) and per-strategy metrics in the registry, the inputs for a basic optimizer exist. A Markowitz-style optimizer could take `N` strategy equity curves, compute the covariance matrix, and output the weight vector that maximizes Sharpe ratio (or minimizes variance for a target return). **Suggested scope**: (1) `src/backtest/portfolio_optimizer.py` with a `PortfolioOptimizer` class accepting equity curves + constraints; (2) methods for `maximize_sharpe()`, `minimize_variance()`, `risk_parity()`; (3) CLI integration via `research.py portfolio --optimize sharpe --strategies a,b,c`; (4) constraints: min/max weight per strategy, max total allocation, sector caps (future). **Not urgent** — manual weight exploration via the Portfolio Construction CLI (above) is sufficient for initial use. The optimizer is a natural extension once the CLI exists and the operator has enough strategies to warrant automated allocation.


## Feature 4.2 — Order ID Dispenser & Rate Limiter (2026-09-08)

### T3: Consider for Future

- [ ] `src/gateway/rate_limiter.py` / `pending_count` property — O(n) scan over the heap on every call. Called from `acquire()` (for queue depth monitoring) and from `_wake_waiters()` (for hysteresis re-arm check). At max throughput with 50 waiters this is sub-microsecond, but the property is called twice per `acquire()` when a waiter is queued (once for the depth check, once for the re-arm in `_wake_waiters()`). **Consider**: When the system scales beyond 50 concurrent waiters, replace the scan with an atomic counter that increments on heap push and decrements on heap pop/cancel. The design document explicitly considered and rejected this for the current scale — revisit if scale increases.
- [ ] `src/gateway/order_ids.py` / `seed()` logging — When `seed()` is called with a value equal to `previous`, neither the INFO nor WARNING branch fires (both conditions are `>` and `<`, not `>=` or `<=`). This is correct behavior (no counter change, no log), but a DEBUG-level log confirming the no-op would aid diagnostics during reconnection sequences. **Consider**: Add `logger.debug("TWS seed %d matches current counter — no change", next_valid_id, extra=_DOMAIN)` in the else branch.
- [ ] `tests/unit/gateway/test_order_ids.py` / concurrent seed+allocate interleaving — Property 1 tests concurrent `allocate()` from multiple threads, and unit tests cover `seed()` from one thread. No test exercises concurrent `seed()` and `allocate()` interleaving (simulating the ibapi callback thread seeding while the asyncio thread allocates). The lock guarantees correctness, but an explicit interleaving test would serve as a regression guard. **Consider**: Add a test with 2 threads — one calling `seed()` repeatedly, the other calling `allocate()` — and verify monotonicity holds.


## Feature 4.3 — Live Market Data Feed & Bar Aggregator (2026-09-08)

### T3: Consider for Future

- [ ] `src/data/live/feed_manager.py` / `_parse_bar_timestamp()` — Falls back to `datetime.now(tz=UTC)` when it cannot parse the historical data bar's date string. This means a malformed bar date from `reqHistoricalData` would silently be assigned "now" as its timestamp, which would corrupt the cache ordering and break contiguity assertions downstream. **Consider**: Change the fallback to raise an exception or log ERROR + discard the bar rather than silently assigning a wrong timestamp. The silent fallback masks data corruption in the gap-fill path.
- [ ] `src/data/live/feed_manager.py` / `_default_rth_sessions()` — Hardcodes US equity RTH as 13:30–20:00 UTC (EDT approximation). This is incorrect during EST (November–March) when the correct hours are 14:30–21:00 UTC. The design acknowledges this as a fallback (Req 9.5), but the approximation means placeholder bars and staleness detection will fire at wrong times for ~5 months per year when contract details are unavailable. **Consider**: Use `zoneinfo.ZoneInfo("US/Eastern")` to compute the correct UTC boundaries dynamically, matching the approach used by `parse_trading_hours()` which already handles DST correctly.
- [ ] `src/data/live/feed_manager.py` / `_FeedSubscription.recovery_task` field — This field is not in the `design.md` spec's `_FeedSubscription` dataclass definition. It was added during implementation for staleness recovery timeout tracking. While it's correctly used and harmless, it represents a design drift that should be documented — either update `design.md` or add a code comment noting the addition.
- [ ] `src/data/live/bar_accumulator.py` / `on_tick_price()` `utc_now` parameter — The parameter is declared but only used to set `_last_tick_time` on the subscription (done by FeedManager, not the accumulator). The `noqa: ARG002` suppresses the unused-argument lint. **Consider**: If the parameter exists solely for FeedManager's tick timestamping, document this in the method docstring. If it's intended for future use (e.g., wall-clock-based bar assignment), keep it.


## Feature 4.4 — Execution Manager & Risk Gate (2026-09-09)

### T3: Consider for Future

- [ ] `src/execution/__init__.py` / `__all__` scope — Exports 9 names including `RTHChecker` and `CapitalReservationChecker` (Protocol classes). These are consumed only by tests and the RiskGate constructor type hints — no downstream module imports them from the package `__init__`. Per `architecture.md` §9 (R-03 clarification), package `__init__.py` re-exports names that downstream modules actually consume across package boundaries. **Consider**: Whether these protocols should remain in `__all__` or be accessed directly from `src.execution.risk` by consumers that need them.


## Feature 4.5 — Virtual Ledger & State Persistence (2026-09-15)

### T3: Consider for Future

- [ ] `src/execution/state.py` / `persist_fill()` SQL duplication — `persist_fill()` (lines 1435–1515) contains inline copies of both the `INSERT OR REPLACE INTO strategy_positions` and `INSERT INTO strategy_trades` SQL statements, duplicating the identical SQL in `persist_position()` (lines 1363–1392) and `persist_trade()` (lines 1394–1433). This is by design (the three-statement `BEGIN`/`COMMIT` transaction requires all statements within the same `self._conn.execute()` sequence), and the design doc explicitly mandates this pattern. However, if the DDL schema ever changes, three sites must be updated in lockstep. **Consider**: Extract the column lists and value tuples into private helper methods (e.g., `_position_row_tuple(position)` → tuple, `_trade_row_tuple(...)` → tuple) that all three methods share, keeping the SQL template strings in a single place. This would reduce the three-site lockstep update risk without changing the transaction boundary semantics.
- [ ] `src/execution/execution.py` / `_persist_fill_if_available()` captures `previous_realized` before `on_fill()` — Lines 1374–1377 call `self._ledger.get_position(strategy_name, symbol).realized_pnl` to capture the pre-fill PnL, but `get_position()` may raise `KeyError` for the first fill of an unknown strategy+symbol pair (before `on_fill()` creates the auto-FLAT entry). The code works because the `KeyError` is only possible on the very first fill for a pair, and `on_fill()` auto-creates a FLAT position with `realized_pnl=Decimal("0")` — but the `get_position()` call happens BEFORE `on_fill()`. **Consider**: Adding a `try/except KeyError: previous_realized = Decimal("0")` guard around the `get_position()` call, or restructuring to capture the delta from `on_fill()`'s return value (which has the new realized PnL) minus a pre-stored zero for new pairs.


## Feature 4.6 — Boot Reconciliation (2026-09-15)

### T3: Consider for Future

- [ ] `src/execution/reconciliation.py` / `_apply_adoption()` quantity_mismatch adjusts first matching strategy only — When multiple strategies hold the same symbol and a quantity mismatch is detected, the adoption logic applies the full delta to the first strategy found via `dict` iteration (arbitrary order). This is documented behavior ("Adjust first matching strategy only") and is correct for the auto-adopt use case (the operator reviews the result), but a future version could distribute the delta proportionally across strategies based on their individual position sizes. **Consider**: When multi-strategy same-symbol trading becomes common, evaluate whether proportional distribution produces more accurate reconciliation results.
- [ ] `src/execution/reconciliation.py` / `_OrderStatusEventModel` is an extra Pydantic model not in design.md — The design specifies three validation models (`_PositionEventModel`, `_OpenOrderEventModel`, `_ExecDetailsEventModel`). The implementation adds a fourth (`_OrderStatusEventModel`) because `perm_id` arrives on `order_status` events, not `open_order` events. This is architecturally correct (it matches the real ibapi callback separation), and the design's `perm_id` on `_OpenOrderEventModel` was an error. **Consider**: Update `design.md` to reflect the actual four-model structure if the spec is ever revisited for documentation accuracy.
- [ ] `src/execution/reconciliation.py` / Pydantic models use `strict=False` vs design's `strict=True` — The design specifies `strict=True` for all event validation models, but the implementation uses `strict=False`. This is a pragmatic choice — gateway events are plain dicts with mixed Python types (int/float/str), and strict mode would reject valid events due to type coercion (e.g., `int(100)` for a `float` field). The current behavior is correct. **Consider**: Document this deviation in the design if it's revisited.
- [ ] `src/execution/reconciliation.py` / `ReconciliationResult` enum values are uppercase (`"PASSED"`, `"ADOPTED"`, `"FAILED"`) — The design specifies lowercase values (`"passed"`, `"adopted"`, `"failed"`). The uppercase values are used consistently throughout the codebase (live.py, tests, integration). This is a cosmetic deviation with no correctness impact. **Consider**: Align design.md to match the implementation if the spec is revisited.


## Feature 5.1 — Strategy Dispatcher & Computation Budget (2026-09-21)

### T3: Consider for Future

- [ ] `src/execution/dispatcher.py` / `_cancel_strategy_orders()` opens a synchronous SQLite connection — The method opens a `sqlite3.connect()` call directly on the asyncio event loop thread (line ~1305). While SQLite reads are sub-ms and this is acceptable per the design doc, it is the only synchronous DB access in the dispatcher. If the audit DB file grows large or the disk is under I/O pressure, this could briefly block the event loop. **Consider**: Wrapping the audit DB query in `asyncio.to_thread()` for the isolation path (which is already an error-recovery path with relaxed latency requirements), or caching the strategy→order_id mapping in memory from fill events.
- [ ] `src/execution/dispatcher.py` / `_dispatch_bar()` passes `last_price=0.0` when `None` — At Step 16 (line ~891), the dispatcher coerces `None` last_price to `0.0` via `last_price if last_price is not None else 0.0`. The `ExecutionManager.submit_signal()` validates that `last_price` is finite and positive (Step 4, line ~858) and will return a `validation_error` OrderResult for `0.0`. This means a Mode B strategy that fails to get a snapshot price AND has no recent bar close would silently produce a rejected signal with "Invalid last_price: 0.0". The dispatcher does not check the OrderResult. **Consider**: Log a WARNING when falling back to `0.0` last_price, so the operator has visibility into the price data gap. Or propagate `None` and let `submit_signal()` handle the `None` case explicitly.
- [ ] `src/execution/dispatcher.py` / `_check_no_fly_zone()` uses wall-clock date for ET conversion — The function constructs `nfz_start` and `nfz_end` by replacing hour/minute on the converted `now_et` datetime. If `now_utc` is shortly after midnight UTC (early US morning), the ET time is the previous calendar day, and the no-fly zone boundaries are correctly placed on that day. However, the function doesn't account for the rare edge case where the ET date changes mid-check (i.e., `now_et` is computed at 23:59:59 ET and by the time the comparison runs it's 00:00:00 ET the next day). This is a sub-microsecond race and effectively impossible in practice. **No action needed** — documented for completeness.


## Feature 5.2 — Capital Allocation & Weight Binding (2026-09-22)

### T3: Consider for Future

- [ ] `src/execution/capital.py` / `CapitalAllocator` uses `CapitalAllocationError` not at all — `src/core/errors.py` defines `CapitalAllocationError(Exception)` (added in an earlier feature) with a rich message structure, but `CapitalAllocator` exclusively uses `ConfigurationError` for all its error paths. Both are correct — `ConfigurationError` is appropriate because all failures are config-validation errors (bad weights, missing equity, over-allocation). **Consider**: Whether `CapitalAllocationError` should be used for runtime capital failures (e.g., over-allocation detected during `validate_activation()` which is a runtime state issue, not a config-file issue) to distinguish config-parsing failures from runtime-state failures. This would be a minor semantic refinement — the current approach works correctly because the dispatcher catches `ConfigurationError` in Step 6.
- [ ] `src/execution/capital.py` / `log_orphaned_weights()` has no return value — The method logs warnings but does not return the set of orphaned keys. A future dashboard panel (Feature 6.2) that wants to display orphaned weights would need to re-derive this information. **Consider**: Adding `-> set[str]` return type that returns the orphaned key names, enabling callers to use the result without parsing log output. Zero-cost change — the iteration already identifies the orphans.
- [ ] `src/execution/__init__.py` / `__all__` scope — `CapitalReservationChecker` (Protocol class from risk.py) is exported from the package `__init__.py`. It is consumed only by `RiskGate.__init__` type hints and test assertions — no downstream module imports it from the package level. Per `architecture.md` §9 (R-03 clarification), package `__init__.py` re-exports names that downstream modules actually consume across package boundaries. This is a pre-existing observation from the Feature 4.4 review (T3 item, still open) and is not caused by Feature 5.2. Tracking here for cross-reference.


## Feature 5.3 — Live Drift Monitor (2026-09-23)

### T3: Consider for Future

- [ ] `src/execution/drift.py` / `_get_bars_per_year()` — Calls `_query_registry_metrics_json()` a second time (the first call happens in `load_baseline()` → `_fetch_oos_metrics()` → `_query_registry_metrics_json()`). This is a redundant SQLite read-only query per evaluation cycle. The fallback timeframe is hardcoded to `"5 mins"` rather than reading the strategy's actual `timeframe` property. **Consider**: Cache the parsed `metrics_json` dict (not just the `oos_metrics` sub-dict) in `load_baseline()` and read `bar_size` from the cache. Pass the strategy's actual timeframe as the fallback instead of the hardcoded default.
- [ ] `tests/unit/execution/test_drift.py` — No test coverage for EC-7 (rolling window spanning a system-down gap where some trading days have no trades) or EC-8 (daily strategy evaluation timing with the 30-second grace period). These edge cases are specified in `requirements.md` but not exercised by any test. **Consider**: Add targeted tests — EC-7 with trade data that has a multi-day gap in the middle of the rolling window, EC-8 with a mock that verifies the 30-second sleep occurs before evaluation.


## Feature 5.4 — Kill Switch & Circuit Breakers (2026-09-23)

### T3: Consider for Future

- [ ] `src/execution/risk.py` / `KillSwitchMonitor._activate()` Step 4 (line ~645) — The `_persist()` inner coroutine calls both `_write_kill_switch_incident()` and `write_risk_event()` inside a single `asyncio.wait_for(timeout=0.5)`. If the incident write succeeds but `write_risk_event()` times out, both artifacts appear. But if `_write_kill_switch_incident()` itself times out or raises, `write_risk_event()` is never attempted because both calls are sequential inside the same coroutine. The P17 (dual-channel audit) property test confirms this gap — `test_incident_failure_does_not_prevent_risk_event` verifies the event IS set but notes that both calls fail together because they share the same timeout wrapper. **Consider**: Separating the two calls into independent try/except blocks within the `_persist()` coroutine so each channel is attempted regardless of the other's outcome. This would strengthen the dual-channel audit guarantee.
- [ ] `src/execution/risk.py` / Protocol classes `DrawdownMonitor` and `KillSwitchTrigger` — Neither is decorated with `@runtime_checkable`. This means `isinstance()` checks against these protocols would always return `False`. Structural subtyping works for type checkers, but runtime validation (e.g., in constructor validation or test assertions) requires `@runtime_checkable`. The design doesn't mandate runtime checking, and the current tests verify structural compliance via function-level type acceptance. **Consider**: Adding `@runtime_checkable` if any future code needs to perform `isinstance(provider, DrawdownMonitor)` checks at runtime (e.g., for debug logging or defensive constructor validation).
- [ ] `src/execution/risk.py` / `_write_kill_switch_incident()` and `_write_daily_breaker_incident()` — Both methods inline their JSON serialization logic (~30 lines each) with very similar structure (timestamp, event_type, config snapshot). `StatePersistence._write_incident()` already exists as a generic incident writer. **Consider**: Whether the kill switch incident writers should delegate to `StatePersistence._write_incident()` (as originally considered in design T-2 decision) or whether keeping them independent is justified by the different schema requirements. The current approach is correct per the T-2 decision ("KillSwitchMonitor owns its own incident writing") but results in code that could be consolidated if the incident schemas converge.


## Feature 5.5 — Graceful Shutdown (2026-09-24)

### T3: Consider for Future

- [ ] `src/execution/shutdown.py` — The ~38 `except Exception:` blocks in the teardown orchestrator are individually logged with `exc_info=True`, which is correct for a shutdown orchestrator where each step must proceed regardless of prior failures. However, several blocks could be tightened to catch only the specific exceptions that are plausible for that operation (e.g., `except (sqlite3.Error, OSError)` for persistence calls, `except IBKRConnectionError` for gateway calls). **Consider**: Tightening exception types in a follow-up pass for defense-in-depth. The current broad catches are not wrong (teardown must never abort), but narrower types would make unexpected exceptions more visible in logs.
- [ ] `src/execution/shutdown.py` / `register_signal_handlers._handler()` — On Windows, the handler closure mutates `self._mode`, `self._trigger_source`, and `self._shutdown_in_progress` from the signal handler context (potentially a different thread). These are simple bool/str assignments that are atomic in CPython due to the GIL, and the values are only read after `shutdown_event.set()` propagates through the event loop. Formally this is a race condition under non-CPython interpreters. **Consider**: If cross-interpreter portability ever matters, wrapping these assignments in `loop.call_soon_threadsafe()` alongside the event set. For now, CPython-only is fine.
- [ ] `src/execution/shutdown.py` / `_build_snapshot()` — `self._config_path.read_bytes()` (line ~295) performs synchronous file I/O on the asyncio event loop. For a small config YAML during shutdown this is negligible, but it technically blocks the loop. **Consider**: Wrapping in `asyncio.to_thread()` if config files ever grow large enough to matter, or pre-computing the hash at boot time and caching it.


## Feature 8.1 — BaseUniverseStrategy Interface & Universe Backtest Adapter (2026-10-10)

### T3: Consider for Future

- [ ] `src/backtest/universe_adapter.py` / `compute_split_boundary()` — This is the third copy of the `floor(N * (1 - ratio))` split formula (also in `zipline_portfolio_engine.py` and `pipeline.py`). Already tracked in Feature 3.3b T3 backlog. When a fourth consumer appears, extract to shared utility.
- [ ] `src/strategy/validation_gate.py` / `verify_universe_strategy_determinism()` — The function generates `SYN_A` through `SYN_E` using the same base DataFrame (`base_df.copy()`), meaning all 5 "symbols" have identical OHLCV data. A more realistic synthetic universe would perturb each symbol's data. Not blocking (determinism check works correctly), but could miss edge cases where a strategy is non-deterministic only when symbols have different data.
- [ ] `src/strategy/base_universe.py` / `load_universe()` — Integer symbols in YAML files (e.g., `- 123`) are parsed as `int` by `yaml.safe_load()`, which would then fail the `isinstance(sym, str)` check with a somewhat opaque error. Adding explicit type coercion guidance in the error message (e.g., "quote numeric symbols in YAML") would improve operator experience.


## Feature 8.2 — Universe Live Execution Path (2026-10-10)

### T3: Consider for Future

- [ ] `src/execution/universe_scheduler.py` / `_get_universe_symbols()` in `EODRefreshTask` — Instantiates each strategy class (`cls()`) solely to access `universe_symbols`. If a strategy has required constructor parameters, this will fail. **Consider**: Extracting `universe_symbols` from the class definition without instantiation (e.g., class-level default or class method) would be more robust.
- [ ] `src/execution/universe_scheduler.py` / `_check_isolation()` isolation count tracking — Does not persist isolation count across process restarts. The `isolation_count` column exists in `StatePersistence` but is not read/incremented by the scheduler's isolation protocol. **Consider**: Reading and incrementing `isolation_count` via `StatePersistence` to enforce the "3rd isolation in same session → auto-disable" rule across restarts.


## Feature 9.8 — User-Sourced Data Import (2026-11-01)

### T3: Consider for Future

- [ ] `src/data/historical/ingest.py` / `_probe_awareness()` — Iterates every value in the timestamp column with `pd.Timestamp(str(val).strip())` per row. For 1M rows, this is O(n) Python-level iteration. A sampling approach (first 100–200 values) would suffice for mixed-aware/naive detection. **Consider**: When large-file performance becomes critical.
- [ ] `src/data/historical/ingest.py` / `_raise_unparseable_error()` — Makes two passes over the timestamp column (first: collect 10 failure samples; second: count total failures). These could be combined into a single pass. **Consider**: Minor efficiency improvement for large files.
- [ ] `src/data/historical/ingest.py` / `_probe_awareness()` skip behavior — No focused unit test verifying that unparseable values are silently skipped during probing. The comment says "they'll be caught by format detection later." Property tests exercise various formats indirectly, but a targeted test would add clarity. **Consider**: Adding when the timestamp parsing code is next modified.


## Feature 8.3 — Portfolio-Level Risk Policy (2026-10-11)

### T3: Consider for Future

- [ ] `src/execution/portfolio_risk.py` / `_check_position_weight_cap()`, `_check_sector_cap()`, `_check_turnover()`, `_check_max_new_positions()` — Policy string is passed to each check method and matched via `if policy == "reject"` / `"truncate"` / `"warn"`. If a fourth policy mode is ever added, all four methods must be updated. **Consider**: Extract policy dispatch to a common pattern only when a fourth policy appears. Not worth the abstraction for three values today.
- [ ] `src/execution/universe_scheduler.py` / `portfolio_risk_policy` constructor parameter — Typed as `Any`. **Consider**: Adding a `TYPE_CHECKING`-guarded import of `PortfolioRiskPolicy` and typing the parameter as `PortfolioRiskPolicy | None` for better IDE support.


## Feature 9.1 — Dry Run Mode (2026-09-04)

### T3: Consider for Future

- [ ] `src/execution/execution.py` / `_compute_simulated_fill_price()` — Creates `Decimal(str(slippage_bps))` and `Decimal("10000")` on every call. Could pre-compute `self._dry_run_slippage_factor = Decimal(str(self._dry_run_slippage_bps)) / Decimal("10000")` in `__init__`. **Why it matters**: Micro-optimization with no measurable impact at expected call frequency. Only worthwhile if dry run is used for high-frequency simulation.
- [ ] `src/core/config.py` / `default_slippage_bps` field — Uses `Field(ge=0)` with no upper bound. `slippage_bps >= 10000` (100% slippage) for SELL produces zero/negative fill price caught by the runtime guard. **Consider**: Adding `le=1000` (10% max) or similar reasonable upper bound so misconfiguration is rejected at config load instead of causing every SELL fill to be rejected at runtime.


## Feature 9.2 — Manual Position Close Detection (2026-10-25)

### T3: Consider for Future

- [ ] `src/execution/position_monitor.py` / `PrecisionError` not caught in `_poll_cycle()` — If broker sends `position: NaN` (never happens in practice), `to_execution_decimal()` raises `PrecisionError` which is not in `_poll_cycle()`'s exception catch list. Monitor task would terminate. **Consider**: Adding `PrecisionError` to the catch tuple, or adding `math.isfinite()` check in `validate_position_event()` for the `position` field. Extremely low probability — task termination is arguably correct for corrupt data.
- [ ] `src/execution/position_monitor.py` / `_notify()` 10-second timeout path untested — The notification timeout is not exercised by any test. **Consider**: Adding a test that mocks the notifier to exceed 10s and verifies graceful fallback to logging. Low priority — best-effort path by design.


## Feature 9.3 — Monte Carlo Simulation (2026-10-27)

### T3: Consider for Future

- [ ] `src/backtest/monte_carlo.py` / `_regenerate_trade_data()` (line ~1473) — `system_config` and `parquet_store` are typed as `object` to avoid module-level imports from `src/core/config` and `src/data/historical/parquet_store`. When mypy strict mode lands (T2 from Track A/B audit), these should be properly typed via `TYPE_CHECKING` guards (e.g., `if TYPE_CHECKING: from src.core.config import SystemConfig`). **Why it matters**: `object` typing defeats static analysis and IDE autocompletion for callers of this function.
- [ ] `src/backtest/monte_carlo.py` / coverage instrumentation — Module coverage reports 61% under `--cov` due to a known vectorbt/pytest-cov interaction (`_NoValueType` error). All 159 tests pass without `--cov`. When the vectorbt coverage conflict is resolved project-wide (potentially via a coverage plugin or vectorbt version bump), re-run coverage to get the true number. **Why it matters**: The 61% figure is misleading — real logical coverage is significantly higher but can't be accurately measured with the current toolchain.
- [ ] `src/backtest/monte_carlo.py` / `_annualize_metric()` (line ~626) — Implements Sharpe/Sortino/Calmar annualization independently from `MetricsCalculator`. If `MetricsCalculator` gains a bar-size-aware mode in the future, the MC module's copy would need manual sync. **Consider**: When a third consumer of bar-size-aware annualization appears, extract a shared `annualize_ratio(returns, bars_per_year, metric_type)` helper into `src/backtest/metrics.py`.


## Feature 9.4 — Walk-Forward Analysis (2026-10-28)

### T3: Consider for Future

- [ ] `src/backtest/walk_forward.py` / `run()` (lines ~1095–1180) — Creates two `WalkForwardResult` Pydantic model instances: a preliminary one for `_generate_report()`, then the final one with the report text. **Consider**: Using `model_copy(update={"report_markdown": text})` to avoid double construction, or passing individual fields to `_generate_report()` instead of a full model. Overhead is negligible at current scale.
- [ ] `src/backtest/pipeline.py` / Pipeline integration — `ResearchPipeline` has no `run_walk_forward()` method. WFA is only invocable via CLI or direct API. **Consider**: When the pipeline is extended for Feature 7.1 (AI agent), add a `run_walk_forward()` method delegating to `WalkForwardAnalyzer.run()`, following the `run_sensitivity()` / `run_stress_test_scenarios()` pattern.
- [ ] `tests/unit/backtest/test_walk_forward.py` / Mode (c) holdout integration — `test_mode_c_holdout` verifies `effective_total < total_bars` at the partitioning level. No integration-level test confirms holdout bars are excluded from all IS/OOS windows during a full `run()` invocation. **Consider**: Add when holdout-based validation (running best WFA params on holdout segment) is added in a future feature.


## Feature 9.5 — MAE/MFE Trade Analysis (2026-10-29)

### T2: Fix Soon After Merge

- [ ] `src/backtest/trade_analysis.py`, `src/backtest/monte_carlo.py` / pytest-cov + NumPy module reload — Coverage instrumentation (`--cov`) triggers a NumPy double-import (`UserWarning: The NumPy module was reloaded`) which corrupts `np.percentile()` internals (`TypeError: float() argument must be a string or a real number, not '_NoValueType'`). This causes 23 of 165 feature tests to fail under `--cov` while all 165 pass without it. The same issue was noted in the Feature 9.3 review backlog for `monte_carlo.py`. **Improvement**: Investigate the root cause in the project's pytest/coverage/vectorbt interaction. Possible fixes: (a) configure `pytest-cov` with `--cov-config` to exclude the vectorbt import chain, (b) upgrade to a numpy version that handles reload gracefully, (c) use `coverage run` directly instead of `pytest-cov`. **Why it matters**: The 85% coverage figure cannot be mechanically verified via `pytest-cov`; real coverage is likely higher but unmeasurable with the current toolchain.

### T3: Consider for Future

- [ ] `src/backtest/trade_analysis.py` / `_generate_charts()` line length — Several lines in the chart generation section exceed 120 characters after ruff formatting (e.g., the entry-factor sorting lambda, the `_build_histogram` calls). These are within ruff's tolerance (no lint violations) but hurt readability. **Consider**: Extracting the sorting logic into a named helper function and breaking long keyword arguments across multiple lines.
- [ ] `src/backtest/pipeline.py` / Pipeline integration — `ResearchPipeline` has no `run_trade_analysis()` method. MAE/MFE analysis is only invocable via CLI or direct `TradeAnalyzer` API. **Consider**: When the pipeline is extended for Feature 7.1 (AI agent), add a `run_trade_analysis()` method delegating to `TradeAnalyzer.analyze()`, following the `run_sensitivity()` / `run_stress_test_scenarios()` pattern.


## Feature 9.6 — Entry Priority Ranking System (2026-10-30)

### T3: Consider for Future

- [ ] `src/execution/ranking.py:173` / Extra `notifier` param on `RankingCycle.__init__` — Not in design.md. Used for the error handling matrix's HIGH-priority Telegram alert on `KeyError` capital-config-missing. Functionally correct, optional kwarg. **Consider**: Document the deviation in design.md if the spec is revisited.
- [ ] `src/core/config.py:938` / `lookback_periods` typed `dict[str, int | float]` vs design's `dict[str, int]` — The looser type hint allows YAML float values to reach the custom validator before Pydantic rejects them silently. Validator correctly enforces int. **Consider**: Tightening to `dict[str, int]` with a custom pre-validator that casts YAML floats to int when lossless (e.g., `14.0` → `14`) for better operator UX.


## Feature 9.7 — Portfolio Simulator (2026-11-02)

### T3: Consider for Future

- [ ] `src/backtest/portfolio_simulator.py` / lines ~1234–1244 — **EFF-03**: Per-strategy metrics loop iterates the entire trade array once per strategy with string comparison. O(N×M) for N strategies × M trades. **Consider**: Single-pass grouping into a `{strategy_name: [indices]}` dict for O(M) total.
- [ ] `src/backtest/portfolio_simulator.py` / lines 1060, 1099 — **EFF-04**: `import time` deferred inside `run()` and `_execute_simulation()` method bodies. `time` is stdlib with negligible import cost. **Consider**: Move to module-level imports for consistency with project style.
- [ ] `src/backtest/portfolio_simulator.py` / `_compute_ranking_score()` line ~848 — **DEV-02**: Parameter type is `indicator_cache: dict[str, dict[str, NDArray]]` instead of design's `symbol_data: dict[str, pd.DataFrame]`. Intentional performance optimization (O(1) numpy lookup vs O(N) DataFrame extraction per bar). The design's own §3 mandates this pattern. **Consider**: Update design.md to align with the implemented signature.
- [ ] `docs/specs/realtest-portfolio-simulator/design.md` / Property 15 — **DEV-04**: States `pnl = (exit_price - entry_price) * quantity - commission - slippage_cost` where prices are "post-slippage fill prices." Subtracting slippage_cost from already-post-slippage prices would double-count friction. The code correctly omits the separate slippage deduction. **Consider**: Update Property 15 to clarify that `slippage_cost` is an audit field, not a PnL deduction: `pnl = raw_pnl - total_commission`.


## Feature 9.9 — Execution Timing Choice (Research Only) (2026-11-06)

### T3: Consider for Future

- [ ] `src/backtest/pipeline.py` / `_run_close_fill_for_candidate()` signal generation model — When `generate_signals(df)` returns a scalar signal (for the last bar only), the method expands to a full-length array with the signal at the last position, producing at most one trade. This is correct for the pipeline's candidate-evaluation use case but differs from how vectorbt screening handles signals (vectorized across the entire DataFrame). **Consider**: Documenting this behavior in the method docstring for future maintainers.


## Phase 9B Cross-Feature Audit (2025-01-30)

### T3 Items (Nice to Have)

- [ ] `src/backtest/monte_carlo.py` / Compound annualization option for Calmar ratio.
- [ ] `src/backtest/monte_carlo.py` / Confidence interval for ruin probability itself (Wilson/Clopper-Pearson).
- [ ] `src/backtest/monte_carlo.py` / Progress callback for long simulations (>10000 iterations).
- [ ] `src/backtest/monte_carlo.py` / Summary statistics for final equity distribution.
- [ ] `src/backtest/monte_carlo.py` / Drawdown duration statistics across iterations.
- [ ] `src/backtest/walk_forward.py` / Pipeline integration — `run_walk_forward()` method in `ResearchPipeline`.
- [ ] `src/backtest/walk_forward.py` / Holdout validation support for mode (c) reserved data.
- [ ] `src/backtest/walk_forward.py` / Per-window equity curve storage in `WalkForwardResult`.
- [ ] `src/backtest/walk_forward.py` / Configurable minimum IS/OOS bar counts.
- [ ] `src/backtest/trade_analysis.py` / ETD (End-of-Trade Drawdown) metric: `mfe_price - (pnl / quantity)`.
- [ ] `src/backtest/trade_analysis.py` / MAE/MFE time-of-occurrence (bar index within holding period).
- [ ] `src/backtest/trade_analysis.py` / Efficiency ratio per trade: `actual_pnl / MFE`.
- [ ] `src/core/ranking.py` / Direction-aware scoring option for mixed long/short strategies.
- [ ] `src/core/ranking.py` / Weight normalization option (optional normalize to sum=1.0).
- [ ] `src/backtest/portfolio_simulator.py` / Trailing stop mode for `ExitStopConfig`.
- [ ] `src/backtest/portfolio_simulator.py` / Max weight per symbol portfolio constraint.
- [ ] `src/backtest/portfolio_simulator.py` / Verbose/debug mode logging entry/exit decisions.
- [ ] `src/data/historical/ingest.py` / Optional numeric string detection for epoch timestamps in string columns.
- [ ] `src/data/historical/ingest.py` / Optional preprocessing for comma-formatted numbers and currency symbols.
- [ ] `src/data/historical/ingest.py` / Progress logging for files with >10,000 rows.
- [ ] `src/data/historical/ingest.py` / `--dry-run` flag for validation without Parquet write.

## Stop entries (found 31 December 2026)

- [ ] **A dry run never fills stop-losses and targets.** A position of a dry run closes only by a signal or a closing rule, so its results are better or worse than paper trading. It has been so since dry run was built (`src/execution/orders/execution.py`, `submit_entry()`).
- [ ] **`strategy_signals` does not hold the level of a stop entry.** `order_audit.aux_price` does, but a refused entry has no order row. Add a column with the next schema version, after the dashboard's.
- [ ] **On one morning, entries of daily and universe strategies reach the risk gate in no fixed order live.** If a limit of the whole account has room for one of them only, live and the backtest may choose differently (`tests/e2e/test_backtest_matches_live.py`).
- [ ] **A weekly entry that IBKR refused is sent again on the next morning**, because nothing of it has filled. The backtest cannot know such refusals.
