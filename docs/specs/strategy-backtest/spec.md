# Backtest that runs a strategy as it trades live

Status: **approved by Adam on 29 December 2026** with two changes: positions close by the strategy's own closing rules and not by a zero signal (C), and nothing trades that has not been tested in exactly the same form (D, R28 to R36). Walk-forward is required after a sweep, and paper trading always comes before live (F).
Written against commit `d43fac2` on `claude/fix-live-path`. The parts that change live trading are critical: Opus plans, implements and reviews them.

## 1. Goal and scope

Adam wants to test strategies in the dashboard first and then promote them to paper and live trading. That only works if the thing that was tested is the thing that trades. After this work, one command runs the strategy class itself over history, with the live rules for timing, orders, stops, sizes and capital, and saves the trades and the daily equity curve. The same class then trades with the same parameters, and Atlas refuses to trade anything else.

**In scope:** daily and weekly strategies, single-symbol and universe, one or many at once with their capital weights; saved results for the dashboard; what a promoted strategy needs to trade at all (section 2, B4 to B8); releases, the only form in which a strategy can trade.

**Out of scope:**

- Intraday strategies (deferred by Adam), futures and options.
- The strategy builder. Adam puts strategies together from components in the application and does not write code. The builder, the class that reads its definitions (`RuleStrategy`), and optimisation and walk-forward on this engine are in the dashboard plan (`docs/specs/dashboard/spec.md`, section 6). A definition is a set of parameters, so this backtest and the releases treat it like any other strategy.
- The promote button and its pages, which belong to the dashboard plan. The button calls the command of R28.
- Replacing any existing engine. The portfolio simulator stays for quick ideas written as config.

## 2. Evidence

All read in the code. B1 to B3: existing backtests differ from live. B4 to B8: what keeps a promoted strategy from trading as it was tested.

| # | Finding | Where |
|---|---|---|
| B1 | The Zipline engine ignores size, stop, target and entry price, and reads -1 as "exit". Live reads it as "short" | `zipline_portfolio_engine.py:622` |
| B2 | The pipeline's own backtest expands the signal of the last bar only, so it makes one trade at most | `pipeline.py:1207` |
| B3 | The universe backtest decides on the close of the first day of the week and trades a day later. Live decides on the last close of the week before and trades on the first day. It also buys fractions of shares and ignores entry prices | `universe_adapter.py:151, 545` |
| B4 | Parameter sweeps test the rules in `parameter_space`. Live calls `generate_signals()`. Nothing checks that they agree | `parameter_sweep.py`, `dispatcher.py:836` |
| B5 | A strategy promoted from the ad-hoc builder returns 0 from `generate_signals()`, so it never trades. So do both built-in strategies | `adhoc_builder.py:1266` |
| B6 | Live creates strategies without parameters. Optimised parameters never reach live trading | `dispatcher.py:1163`, `universe_scheduler.py:1228` |
| B7 | Sizes are a fixed number of shares. A strategy does not know its capital, so its size cannot follow the account | `SignalOutput`, `contracts.md` section 4 |
| B8 | A strategy does not know whether it holds a position or since when. "Sell after 10 days", which both built-in strategies and the ad-hoc builder use, cannot be expressed | `BaseStrategy` |

| B9 | Live trades whatever file has the configured name. It checks the file's form, but not whether it was tested, and logs a missing backtest at most. Any edit of the file or of `config.yaml` goes live at the next start | `dispatcher.py:1124`, `universe_scheduler.py:922, 1172` |
| B10 | The only way to close by a rule is a signal of 1 or -1 with a size of 0, which is easy to get wrong | `dispatcher.py:921`, `execution.py` step 7 |

## 3. Requirements

**Same behaviour as live**

- R1. The backtest SHALL call the same class, through the same methods, with the same number of bars as live: warm-up plus 50, ending at the last completed session.
- R2. Daily strategies SHALL run each session, weekly ones on the first session on or after `weekly_rebalance_day`, universe strategies by their own frequency. The decision uses the close before that session.
- R3. The wanted position SHALL be turned into orders by the live rules: nothing if already held; add, reduce, close; a reversal closes first and opens after the fill. Whole shares only.
- R4. Entries SHALL use the live prices: the strategy's own limit, good for the day; else a limit for the opening auction `risk.entry_collar_pct` from the last close, which is cancelled if it does not fill there. Exits SHALL trade at the open.
- R5. Each single-symbol entry SHALL carry its stop-loss and target from the open on, for exactly its shares.
- R6. Sizes, prices, capital and concentration SHALL pass the same limits as Gates 5 to 9. A refused or shortened order SHALL be recorded with the reason that live uses.
- R7. Universe rebalances SHALL sell before they buy, and buy with the money that is free, as live does.

**Fills on daily bars**

- R8. Orders at the open fill at the open. A limit buy fills at the open if that is at or below the limit, else at the limit if the low goes below it by the slippage setting. A touch is not enough.
- R9. A stop-loss fills at its price, or at the open if the bar opens beyond it. A target fills at the open if that is better, else when the price goes beyond it, as in R8.
- R10. IF one bar reaches both the stop-loss and the target, or an entry and its stop-loss, THEN the worse outcome SHALL be assumed.
- R11. Slippage SHALL be added to fills at the open and at stop-losses. Commission SHALL follow the cost settings.

**Results**

- R12. Each run SHALL be saved with strategy, hash of its source, parameters, symbols, dates, settings, start and end time, status and error.
- R13. It SHALL save per strategy and for the whole portfolio: daily equity, cash used and exposure; every trade with entry, exit and reason; and every signal with the order and fill that came of it, or why there was none.
- R14. A run SHALL report its progress, so that a page can show it, and be stoppable. A failed or stopped run SHALL be marked as such and keep no half-written results.
- R15. The run SHALL report the first day on which live would have hit the daily loss limit or the kill switch, judged on daily closes, and go on (choice B).
- R16. The same input SHALL give the same result, byte for byte.
- R17. IF data is missing for a symbol or a needed day, THEN the run SHALL say so and not trade that symbol then.

**Strategies that can be promoted**

- R18. Parameters SHALL be given per strategy as JSON, nested if needed, checked by its `Parameters` model, and passed to the class both in the backtest and live. The warm-up MAY depend on them and is read after the parameters are set. IF they are invalid, THEN the strategy is not started.
- R19. A signal SHALL be able to give its size as a share of the strategy's capital. The runner turns it into whole shares at the last close. While a position on the same side is held, it SHALL NOT be resized.
- R20. Before each call, the runner SHALL give the strategy a read-only view of its position: side, quantity, average entry price, and completed sessions held. Restarts SHALL not change it.
- R21. Generated strategy files of the ad-hoc builder SHALL NOT be promoted. The strategy builder replaces them.
- R22. IF a run made no trade, THEN it SHALL NOT be promoted. This covers `sma_crossover` and `rsi_mean_reversion`, which always return 0. Templates in the strategy builder take their place.
- R23. Each run SHALL save which days were unseen during development. The number of parameter combinations that were tried for a strategy SHALL be saved with its run and its release.

**Other symbols, test windows and data** (from Adam's comments on the dashboard plan)

- R43. A strategy SHALL be able to read closed bars of symbols it does not trade. It names them in `extra_symbols`, and the runner sets `self.other_bars` before each call, as it does with the position. For each symbol only sessions that were complete at the time of the run count: a London strategy that runs at 07:15 sees the US close of the evening before. Bar checks and the fingerprint cover these symbols. They do not count for the rule of one fund per index.
- R44. A run SHALL take a start date from which it trades, and load the bars before it that the warm-up needs. IF they are missing, THEN it SHALL say so and start later.
- R45. Each run SHALL store the provider of its prices for every symbol. A run on other than IBKR's prices is allowed, but SHALL NOT be the one behind a release.
- R46. Each run SHALL store the fingerprint of the exact strategy it tested. `promote` SHALL refuse if a required stage was done on another one.

**Checks on daily bars**

- R40. Before a strategy sees them, daily bars SHALL be checked by one function in `src/core/bar_checks.py`, live and in the backtest: a session is missing; high is below low, or open or close lies outside them; the price changes by more than a limit that can be set per symbol (default 25%) in a day; new bars differ from the stored history in a way that points to a split.
- R41. On a finding, live SHALL skip that day for each strategy that uses the symbol, keep its position with stop and target, and alert with the reason. The backtest SHALL do the same and list the findings. A jump that Adam has marked as real counts as correct in both.

**Comparing paper with the backtest**

- R42. The backtester SHALL be able to run a release over the days it has traded, starting from its position, capital and entry prices on the first day, with the changes of weight and size that were made meanwhile, such as a halving after a large fall. It takes them from the stored events and does not work them out again. It SHALL give signals, orders and trades that can be matched with `strategy_signals`, `order_audit` and `strategy_trades`.

**Currency**

- R37. Capital, sizes, limits, equity and P&L SHALL be in GBP, the account's base currency, using IBKR's daily exchange rate of each day. Prices and orders stay in the currency of the stock or fund. P&L SHALL be split into price and currency. IF a rate is missing for a day, THEN the last one before it counts, and a run without any rate SHALL fail.
- R38. Each run SHALL also save its daily equity and figures as seen in USD, for the switch in the dashboard. The trades are the same in both views.

**Closing positions** (choice C)

- R24. A position SHALL be closed by its stop-loss, its target, or the strategy's closing rule, `exit_reason()`. The runner calls it for each held position before it asks for a new signal, live and in the backtest. A text means "close at the next open, for this reason", and `None` means hold.
- R25. A signal of 0 SHALL never close a position that has a stop-loss, a target or a closing rule. Every single-symbol strategy has the first two, because entries without them are refused, so for them 0 always means "no action".
- R26. A universe strategy has no such orders. A symbol that is missing from its target or has a weight of 0 SHALL be sold, as today. No target at all, or an error, SHALL change nothing.
- R27. The reason SHALL be saved with the order and the trade, so that each close shows why it happened: stop-loss, target, the rule's text, target weight, reversal, or kill switch.

**Only tested strategies trade** (choice D)

- R28. `research.py promote --run RUN_ID --strategy NAME [--as RELEASE_NAME]` SHALL create a release: a fixed copy of the source, parameters, symbols, schedule and the trading settings of that backtest, with their fingerprint. It SHALL refuse a run that failed, was stopped, or lacks a required stage (choice F: this backtest always, walk-forward if the parameters come from a sweep), and a strategy that imports another strategy's file. The release name, by default the strategy's, SHALL be the strategy name in weights, ledger, orders and records, so that one strategy can trade several symbols or settings side by side. Promoting under a name in use replaces that release and takes over its open position.
- R29. Live, paper and dry run SHALL trade releases only. Source, parameters, symbols and schedule come from the release. The configuration (`execution.strategies`, `capital.strategy_weights`) names the releases to run and their capital weights, and nothing else about them. IF it still holds parameters or symbols of a strategy, THEN Atlas SHALL refuse to start and say what to remove.
- R30. The fingerprint SHALL cover the strategy's source, all Atlas code that decides its trades (indicators, strategy base classes, `order_rules.py`), the versions of numpy and pandas, parameters, symbols, schedule, and the settings that change its trades, such as `risk.entry_collar_pct` and the weekly run day. Line endings do not count.
- R31. WHEN the shared code or a setting has changed since the release, the strategy SHALL not open positions. Its stop-losses and targets stay in the market and its closing rule still runs. Atlas SHALL alert with the reason.
- R32. `research.py recheck` SHALL run the test of each release again with the current code. IF all trades and daily equity are identical, THEN the release SHALL be confirmed for the new code, with a record of it. Otherwise the strategy has to be promoted again. With `--dry-run --json` it SHALL only list which releases would open no positions with the current code and settings, and why, without running or saving anything.
- R33. Editing a strategy file SHALL not change what trades. The release keeps trading until a new version is tested and promoted, or the old one is retired.
- R47. `research.py retire` SHALL refuse a release that holds a position or has working orders in an account, read from that account's state database without changing it. IF the database cannot be read, THEN it SHALL refuse too.
- R48. IF capital or a limit is enough for only some orders of a morning, THEN the order of the strategies in the configuration decides, live and in the backtest.
- R34. A new release SHALL take effect at the next start. Orders, signals and trades SHALL be stored with the release they came from.
- R35. There SHALL be no setting, mode or option that skips these checks. A release SHALL trade on paper first. Adam promotes that same release to live by a separate command that asks for confirmation and refuses a release that has not traded on paper (choice F).
- R39. All marks SHALL be checked in one function, `src/backtest/promotion.py`, which returns for each stage its name, value, mark and result. The marks are settings, so that Adam can change them. Each release SHALL keep the marks that applied, the values it reached, and whether it passed. A stage itself cannot be switched off.
- R36. WHEN Atlas starts, it SHALL log each strategy's release, date, fingerprint and backtest run, and the dashboard can show the same.

## 4. Connections

| From | To | What | Status |
|---|---|---|---|
| `research.py strategy-backtest` and later the dashboard's research process | `StrategyBacktester.run()` | `StrategyBacktestRequest` | new |
| `ParquetStore.read()` | `StrategyBacktester` | daily bars, `float64`, UTC | exists |
| `StrategyBacktester` | `BaseStrategy.generate_signals()`, `BaseUniverseStrategy.generate_portfolio()` | the live inputs | exists |
| `src/core/order_rules.py` | `ExecutionManager`, `PositionChanger`, `RiskGate`, `MorningSchedule` and `StrategyBacktester` | the shared rules | new file, code moved out of the live modules |
| `StrategyBacktester` | `strategy_registry.sqlite` | tables of section 5 | new |
| `research.py promote`, `recheck`, `retire`; later the promote button | `ReleaseStore` | `strategy_releases` | new |
| `ReleaseStore.load(name, mode)` | `StrategyDispatcher._activate_single_strategy()`, `UniverseRebalanceScheduler` discovery and activation | `Release`: class, parameters, symbols, schedule | new, replaces the three places that load files by name (B9) |
| `BaseStrategy.exit_reason()` | `DailyRunner`, `StrategyBacktester` | `str or None`, sent through the existing close | new |
| Release ID | `strategy_signals`, `order_audit`, `strategy_trades` | text | new column, in the next version of each database |
| `VirtualLedger` | dispatcher and universe scheduler | `PositionView` before each call | new |

## 5. Design

**How to stay equal to live.** Three designs were compared.

| | Speed | Stays equal |
|---|---|---|
| A. Run `live.py` itself over history with the simulated broker | Slow: every day goes through databases, queues and waiting | Exact |
| B. Write the live rules a second time for the backtest | Fast | Drifts apart with every change |
| **C. Move the rules that are pure arithmetic into shared functions, write a small daily loop around them, and prove it against A (recommended)** | Fast | Shared where it matters, and tested |

Shared in `src/core/order_rules.py`, moved without changing them: entry price, whole shares, bracket check, the arithmetic of Gates 5 to 8, what a wanted position means for a held one, and which day a strategy is due. `src/backtest` and `src/execution` both import `src/core`, so the import rule holds.

**The daily loop**, `src/backtest/strategy_backtest.py`, for each session:

1. Decide with the bars up to the session before, in config order, as the morning run does.
2. Fill at the open: exits, then entries, then the buys that waited for sells.
3. Fill during the day: limits, stop-losses, targets.
4. Value everything at the close and save the day.

```python
class StrategyBacktestRequest(BaseModel):
    strategies: list[StrategyRun]        # name, symbol(s), schedule, weight, parameters
    start: date
    end: date
    initial_equity: float
    label: str | None = None

class StrategyBacktester:
    def run(self, request: StrategyBacktestRequest, on_progress: Callable[[date], bool] | None = None) -> str:
        """Run and save. Returns the run ID. Stops when *on_progress* returns False."""
```

**Command:** `research.py strategy-backtest --strategy NAME --symbols KO --start 20200101 --end 20251231 [--params JSON] [--config FILE]`. It prints the run ID and progress lines, so that a page can start it as a process. The dashboard may not import `src/backtest`, and this keeps it so.

**Tables** in `strategy_registry.sqlite`, all with `run_id`:

| Table | Columns |
|---|---|
| `backtest_runs` | label, status, error, progress day, started, finished, code version, request (JSON), metrics (JSON), first loss limit day, first kill switch day |
| `backtest_strategies` | strategy, source hash, parameters (JSON), symbols, schedule, weight, metrics (JSON) |
| `backtest_equity` | day, strategy (empty for the portfolio), currency of the view (GBP or USD), equity, cash used, exposure |
| `backtest_trades` | strategy, symbol, side, quantity, entry day and price, exit day, price and reason, exchange rates at entry and exit, P&L from price and from currency, commission |
| `backtest_signals` | day, strategy, symbol, signal, wanted size, order type and price, outcome, reason, filled quantity and price |

| `strategy_releases` | release, release name, strategy, kind, source (text), fingerprints of source, shared code and settings, parameters, symbols, schedule, settings (JSON), run ID, stages passed (JSON), likely falls (JSON, worked out at promotion for the check in `live.py`), level (`paper` or `live`), created, retired |
| `release_checks` | release, time, fingerprint of the shared code, identical or not, difference |

Results are written in one transaction at the end. `metrics` come from the existing `MetricsCalculator`. The word used for each outcome is the one live writes to `strategy_signals` in `audit.sqlite` (branch `claude/record-history`), so one page can show both.

### 5b. Running and saving (task 5)

**`src/backtest/sessions.py`**: `us_sessions(start: date, end: date) -> list[date]`, from the `XNYS` calendar of `exchange_calendars` (extra `research`). Without the package it raises `StrategyBacktestError` that names the command to install it.

**`src/backtest/strategy_runs.py`**

```python
class StrategyRun(BaseModel):          # frozen, extra fields forbidden, as is the request
    name: str                          # file in src/strategy/implementations, without .py
    symbol: str = ""                   # empty for a universe strategy, which names its own symbols
    schedule: Literal["daily", "weekly"] = "daily"   # single-symbol strategies only
    weight: float = Field(default=1.0, gt=0, le=1)
    parameters: dict[str, Any] = {}    # checked by the strategy's Parameters model

class StrategyBacktestRequest(BaseModel):
    strategies: list[StrategyRun]      # at least one
    start: date
    end: date | None = None            # None: up to the newest stored bar
    initial_equity: float | None = None   # in GBP. None: risk.initial_equity_usd at the rate of the first day
    label: str | None = None

class RunStore:                        # the tables below
    def __init__(self, database: Path) -> None
    def begin(self, request, settings) -> str         # run ID, status "running"
    def progress(self, run_id: str, day: date) -> None
    def finish(self, run_id: str, plan: RunPlan, result: StrategyBacktestResult) -> None  # one transaction
    def close(self, run_id: str, status: Literal["failed", "stopped"], error: str | None = None) -> None

def run_backtest(request, config, *, implementations: Path, on_event: Callable[[RunEvent], None],
                 stop_requested: Callable[[], bool]) -> str
```

`run_backtest` begins the run first, so that every failure after that is saved with it. Then it loads the strategies with `load_strategy_class()`, the bars, rates and accepted jumps, works out the plan, runs `StrategyBacktester`, and saves. `StrategyBacktestError`, `MissingRateError` and any other `Exception` end the run as `failed` with the text. The last kind is logged with its traceback.

**Which days.** Sessions come from the calendar. The run ends at the earlier of `end` and the last session before today for which any symbol has a bar. It starts at the first session from `start` on that has enough bars before it: `min_warmup_bars` usable bars for each single-symbol strategy, and for a universe strategy the same for `execution.min_fresh_data_pct` of its symbols. A later start or an earlier end than asked for is a notice, shown and saved with the run. Bars handed to the engine begin `warm-up + EXTRA_BARS` sessions before the first day, so findings are about bars that matter. A symbol without any stored bars is an error that names the download command.

**Views.** GBP first, then USD, as the engine does. Without stored rates the run fails and names `research.py rates`.

**Progress.** `RunEvent` has `kind` (`started`, `notice`, `progress`, `finished`, `failed`, `stopped`), `run_id`, `text`, and for progress `day` and `share` (0 to 1). Progress goes to the callback and to the row at most once a second.

**Command.** `research.py strategy-backtest --strategy NAME [--symbol KO] [--schedule daily|weekly] --start YYYYMMDD [--end YYYYMMDD] [--initial-equity N] [--label TEXT]`, or `--request FILE` with the request as JSON for several strategies. With `--json` each event is one JSON object per line on stdout, else plain text. Ctrl+C, and on Windows Ctrl+Break, stop the run after the current day. Exit codes: 0 finished, 1 failed, 3 stopped. It lives in `src/cli/research/strategy_backtest_commands.py`. `--params` takes a JSON object or a file with one.

**Tables**, in `strategy_registry.sqlite`. Amounts are `REAL`, days `YYYY-MM-DD`, times UTC with offset. Rows other than `backtest_runs` exist only for finished runs.

| Table | Columns |
|---|---|
| `backtest_runs` | `run_id` TEXT key (12 hex digits), `label`, `status`, `error`, `notices` (JSON list), `created_at`, `finished_at`, `progress_day`, `first_day`, `last_day`, `code_version` (git commit, with `+changes` if files differ, or null), `request` (JSON), `settings` (JSON: `risk`, `execution`, `backtest`, `data`), `initial_equity` (GBP), `metrics` (JSON by view currency), `loss_limit_day`, `kill_switch_day` |
| `backtest_strategies` | `run_id`, `position` (order in the request), `strategy`, `kind` (`single`, `universe`), `source_hash` (SHA-256 of the text with `\n` line ends), `parameters` (JSON, with the defaults filled in), `symbols` (JSON), `extra_symbols` (JSON), `schedule`, `weight`, `metrics` (JSON by view currency) |
| `backtest_symbols` | `run_id`, `symbol`, `provider` (from the download metadata: `ibkr`, or the import label, or `unknown`), `first_bar`, `last_bar`, `data_hash` (SHA-256 of the bars used) |
| `backtest_equity` | `run_id`, `day`, `strategy` (empty for the portfolio), `currency`, `equity`, `cost`, `exposure`, `price_pnl`, `currency_pnl`, `commission` |
| `backtest_trades` | `run_id`, `number`, `strategy`, `symbol`, `side`, `quantity`, `price_currency`, `entry_day`, `entry_price`, `exit_day`, `exit_price`, `exit_reason`, `commission` (price currency), then for each view `price_pnl_gbp`, `currency_pnl_gbp`, `commission_gbp`, and the same with `_usd` |
| `backtest_signals` | `run_id`, `number`, `day`, `strategy`, `symbol`, `signal`, `wanted`, `last_close`, `outcome`, `reason` |
| `backtest_orders` | `run_id`, `signal_number`, `number`, `action`, `order_type`, `good_for`, `quantity`, `limit_price`, `stop_price`, `target_price`, `exit_reason`, `refused`, `filled_quantity`, `fill_price` |
| `backtest_positions` | open positions at the end: `run_id`, `strategy`, `symbol`, `quantity`, `entry_price` |
| `backtest_findings` | `run_id`, `symbol`, `day`, `kind`, `text` |

Equity of a strategy is its weight of the initial equity plus its profit. Metrics come from `MetricsCalculator.compute_all()`, with the initial equity in front of the daily values, trade results after commission in the view currency, and one bar per day (390 minutes). Values that are not finite are stored as null.

**Releases.** Two designs were compared: comparing the hash of the strategy file at each start, or keeping a copy. With a hash alone, editing a file for the next experiment would stop the version that is trading. With a copy, Adam can work on version 2 while version 1 trades, and the exact code of each past trade can always be read. The class is built from the text in the release, after the same validation as today and after its fingerprint is recomputed. `ReleaseStore` lives in `src/core/releases.py`, because research writes it and live reads it.

Capital weights are not part of a release. They change how large the trades are, and adding one strategy changes the weights of all others. The weight in use is logged beside the weight that was tested. The same holds for `drift_action`, which says whether Atlas only alerts or acts by itself after a large fall.

**Contract changes for strategies**

- `BaseStrategy.extra_symbols: list[str]`, default empty, and `other_bars`, set by the runner.
- `BaseStrategy.exit_reason(df) -> str | None`, default `None`. It may use `self.position`.

- `SignalOutput.capital_share: float | None`, above 0 and up to 1. With it, `target_position_size` is only used to tell opening from closing. Live and backtest turn it into shares with the allocated capital of that morning.
- `BaseStrategy.position: PositionView | None`, set by the runner before the call. The result still depends only on its inputs, which now include the position. The determinism check covers it with and without a position.
- Existing strategies keep working in code, but have to be tested and promoted like any other.

### 5c. Parameters, position and closing rules (task 6)

The contract is in `.claude/rules/contracts.md`, sections 2, 4 and 6. Choices made while building:

- `ask_strategy()` in `src/strategy/decision.py` runs a strategy live and in the backtest, so the order of the calls cannot differ.
- After a closing rule closes, the strategy is not asked for a new signal that morning. A strategy that wants to turn around sends the opposite signal instead.
- A position on the side of a new signal with `capital_share` keeps its size. Without this, a price change would add or sell a few shares every day.
- `sessions_held` counts the sessions since the entry, with the day of the entry as the first. IF live cannot get the sessions of an old position from IBKR, THEN the strategy skips that day with an alert, and its stop-loss and target stay.
- `exit_reason` is in `strategy_trades` (live_state version 3) and `order_audit` (added at the start if it is missing). Task 9 added the release ID to both, in the same version. The London plan therefore starts at live_state version 4.
- At a restart the FIFO lots come back from `strategy_trades`. Before, one lot at the average price took their place, so the average price after a partial sale depended on whether Atlas had been restarted.
- Live refused a strategy with `extra_symbols` until task 4 of the dashboard plan built the live side. Now it reads them as the backtest does, also from another market.

### 5d. Trading releases only (task 9)

`load_releases()` in `src/execution/orchestration/release_loader.py` is the first step of `live.py` after the configuration. Choices made while building:

- `execution.strategies` lists names of releases, single-symbol and universe alike. `live.py` does not start if `instruments`, `universe_strategies` or `strategy_dispatch_modes` are set in the file. The loader fills them from the releases, so the rest of live trading reads them as before.
- A release that cannot trade is refused with its reason, in the log and as an alert. The others trade. Its positions keep their stop-loss and target.
- Entries are blocked in one place, gate 1 of `RiskGate`: for a refused name, for a release whose shared code or settings changed, and for a strategy that is not `active`. Closing orders pass.
- A paused strategy is run like an active one, so its closing rule works, and gate 1 stops its entries. The same holds after a restart. An isolated or disabled strategy is not run (dashboard plan, R97).
- `strategy_signals`, `order_audit` and `strategy_trades` have a `release_id`. A trade takes the ID of its order, so a stop-loss placed under an older release keeps that one.
- The validation gate builds a strategy with the parameters of its release. Before, it used none, and refused a strategy whose warm-up depends on a parameter.
- `research.py download --universe all` and `update --universe all` take the symbols from the releases that trade.
- Removed: the theoretical monitor with `execution-report` and `rebalance_cycles` (dashboard plan, R92), and the warning about the timing of old backtests.

### 5e. A release over the days it has traded (task 7b)

`research.py replay NAME [--start YYYYMMDD]` runs the release that is in use under that name, in the account of the given configuration. The result is saved like a backtest, under the name of the release, with its ID in `backtest_runs.release_id`. Such a run cannot be promoted, and lists of backtests should leave it out.

- **What it takes from the account:** each row of `strategy_signals` has the strategy's capital, the equity of the account, and why entries were blocked at that moment (`capital`, `account_equity`, `entry_block`, all in audit version 3). So a change of weight, a halving or a pause needs no list of events of its own. The position, its lots and its working stop-loss and target on the first day come from `strategy_trades` and `order_audit`. Closings by the operator or the kill switch are booked at the price they had.
- `src/core/traded_past.py` reads this, without changing the databases. Code in `src/backtest` gets the result and never opens them.
- **A day without a run:** if Atlas was off, or the strategy gave no usable answer, the strategy is asked, but nothing is sent. The signal says what it wanted, with the reason `not run live: …`. So one missed day shows as one difference, and not as another position on all days after it.
- **To compare:** `backtest_signals` with `strategy_signals` by day, strategy and symbol, `backtest_orders` with `order_audit`, `backtest_trades` with `strategy_trades`. `tests/e2e/test_backtest_matches_live.py` does it for every strategy, also from later days.
- **Limits:** it does not see the other strategies. If two trade the same symbol, a refusal because of the concentration limit is a difference without a fault. Risk limits are those of the configuration now, so a changed limit shows as a difference on the days before the change.

## 6. Safety

- Moving rules out of `RiskGate`, `ExecutionManager` and `PositionChanger` changes live files. Each move is one commit without a change in behaviour, and all their existing tests must pass unchanged.
- A share of capital passes the same gates as a number of shares.
- Parameters are checked before a strategy starts.
- An unknown, changed or damaged release means no new positions, never a guess. Positions that exist keep their stop-loss and target.
- Only Adam promotes to live. Rule 1 of `CLAUDE.md` gets this case.
- Tests create releases in their own temporary database, through the same store. No test switch exists in `live.py`.
- The backtest writes only to the registry database, never to `live_state.sqlite` or `audit.sqlite`.

## 7. Tests

- **Same as live:** scripted strategies over about 40 sessions run through `live.py` with the simulated broker and through the backtester. Orders, fills, positions and daily equity must match: entries with and without a price, gaps, adds, reductions, reversals, stop-loss and target, two strategies that compete for capital, a weekly strategy with a holiday on Monday, a universe rebalance. The simulated broker trades each bar in the order open, worse extreme, better extreme, close, which matches R10.
- **Unit:** each fill rule against hand-made bars; each refusal; property tests: cash plus positions always equals equity, no position larger than its capital, no use of a bar before it is complete.
- **No look-ahead:** changing all bars after a day must not change anything up to that day.
- **End to end:** the command on a small data folder, then the rows it saved. A strategy with nested parameters trades through `live.py`.
- **Closing:** a zero signal with a held position changes nothing, live and in the backtest; a closing rule sells at the next open with its reason; a universe symbol that leaves the target is sold.
- **Releases, through `live.py`:** no release, no order; file edited after promotion, old version trades on; parameters in `config.yaml`, no start; shared code or setting changed, no entry, but stop-loss and closing rule work; `recheck` with the same and with another result; paper release in live mode refused; damaged source in the database refused; the same signals from the release as in its backtest.
- **Bars:** each finding of R40 made by hand, live and in the backtest: day skipped, stops still in the market, alert sent, next good day trades again.
- **Speed:** ten years of one daily strategy in less than 30 seconds beside the strategy's own time.

## 8. Tasks

**Stage 1: the backtest**

- [x] 1. `[opus]` Shared rules moved to `src/core/order_rules.py`. R3, R4, R6. Rebalance orders are in `src/core/rebalance.py`
- [x] 1b. `[opus]` `src/core/currency.py`: rates, conversion, P&L split, shared with live. Download of the daily rate GBP.USD. R37 With `research.py rates`
- [x] 2. `[opus]` Daily loop for single-symbol strategies. R1 to R6, R8 to R11, R15 to R17
- [x] 3. `[opus]` Universe strategies and several strategies at once. R7, R48
- [x] 4. `[opus]` Same-as-live test through `live.py`: `tests/e2e/test_backtest_matches_live.py`, random markets instead of scripted ones
- [x] 4b. `[opus]` Checks on daily bars, live and backtest. R40, R41. As built:
  - A bar counts on the first run that sees it: the last session for a daily strategy, all since the previous run for a weekly or monthly one. After that the strategy trades again.
  - The move of a day is measured from the last close to the high and the low. Limits: `data.max_daily_move_pct` and `data.max_daily_move_pct_by_symbol`.
  - `research.py accept-jump SYMBOL DAY` marks a jump as real, `--withdraw` takes it back.
  - A finding in one symbol stops the whole universe strategy for the day. Symbols without the last close still count under `execution.min_fresh_data_pct`.
  - After a split the live scheduler downloads the whole history again by itself, and still skips that day.
- [x] 5. `[sonnet]` Tables, saving, progress, command. R12 to R14, R44, R45. Design: section 5b. The full fingerprint of R46 comes with task 8

**Stage 2: strategies that can be promoted**

- [x] 6. `[opus]` Parameters, share of capital, position view, closing rule, live and backtest. R18 to R20, R24 to R27. The interface of R43; the dashboard plan builds the live side of it. Design: section 5c
- [x] 7. Refuse old ad-hoc files and runs without trades. R21, R22. Two checks of `promote`, so built with task 8

**Stage 3: only tested strategies trade**

- [x] 7b. `[opus]` Run a release over the days it has traded. R42. Design: section 5e
- [x] 8. `[opus]` `ReleaseStore`, fingerprints, tables, commands `promote`, `recheck`, `retire`. R23, R28, R30, R32, R39, R47
- [x] 9. `[opus]` Live side: load releases only, refuse the rest, release ID in the records. R29, R31, R33 to R36. Design: section 5d
- [x] 10. `[opus]` End to end: backtest, promote, trade on the simulated broker, then one share on paper TWS. Full offline suite, rules, roadmap, review

Tasks 2 to 4 go to Opus although they are research code, because their purpose is to match live trading. The dashboard's research pages can start on the tables of section 5 once task 5 is done.

## 9. Choices

| # | Choice | Decision |
|---|---|---|
| A | Order of the work | This first, once the live repair is merged. Then London ETFs, then buy-stop orders |
| B | When a backtest loses so much that live would hit the kill switch | Mark the day and go on |
| C | What closes a position | The stop-loss, target or closing rule of the strategy. A zero signal does not, unless there is no closing logic at all (Adam) |
| D | What may trade | Only what was tested in exactly the same form, with no way around it (Adam) |
| E | Capital weights | Not part of the tested form, because adding a strategy changes all of them. Set by me |
| F | Stages before a strategy trades | Order (Adam): this backtest, always; walk-forward, if ranges of parameters were tried; paper trading, always before live. The marks are defined in the dashboard plan, section 7 (its R69 to R77). To paper: the confidence score on days the strategy was not developed on, and no overfitting flag. To live: 30 trading days, a number of complete trades that comes from the strategy's own backtest and is stored in the release, and no unexplained difference from the backtest over the same days. Profit on paper is not a mark |

A and B were recommended and not changed by Adam.

## 10. Risks

- Daily bars hide the path within a day. R10 assumes the worse case, so results are somewhat pessimistic on such days.
- The backtest assumes that orders at the open fill in full at the official open. Large orders in thin funds will do worse.
- Prices come from IBKR's daily bars. Checks are needed on how they treat splits over long histories, because a strategy with fixed price levels would be misled.
- The buy-stop plan and the London plan change some of the same rules. Whichever comes later extends the shared functions, so both sides change together.
- The same code and settings can still trade differently from the backtest, because live fills, prices and data differ from daily bars. The dashboard's comparison of live and backtest is there to show that.
- The check protects against mistakes and forgotten edits. Somebody who edits the database and recomputes the fingerprint by hand could still get past it.
