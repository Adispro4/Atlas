# Backtest that runs a strategy as it trades live

Status: **waiting for Adam's approval**. No code is written yet.
Written against commit `d43fac2` on `claude/fix-live-path`. The parts that change live trading are critical: Opus plans, implements and reviews them.

## 1. Goal and scope

Adam wants to test strategies in the dashboard first and then promote them to paper and live trading. That only works if the thing that was tested is the thing that trades. After this work, one command runs the strategy class itself over history, with the live rules for timing, orders, stops, sizes and capital, and saves the trades and the daily equity curve. The same class then trades live with the same parameters.

**In scope:** daily and weekly strategies, single-symbol and universe, one or many at once with their capital weights; saved results for the dashboard; what a promoted strategy needs to trade at all (section 2, B4 to B8).

**Out of scope:**

- Intraday strategies (deferred by Adam), futures and options.
- Parameter sweeps, walk-forward and Monte Carlo on this engine. They keep their own fast engines for now. Moving them here is the natural next step (choice D).
- The promote button and its pages, which belong to the dashboard plan.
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

**A trap to know about:** signal 0 means "no action", not "sell". A strategy closes its position with a signal of 1 or -1 and a size of 0. This stays, and the backtest does the same (choice C).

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

- R18. Parameters SHALL be given per strategy, checked by its `Parameters` model, and passed to the class both in the backtest and live. IF they are invalid, THEN the strategy is not started.
- R19. A signal SHALL be able to give its size as a share of the strategy's capital. The runner turns it into whole shares at the last close. While a position on the same side is held, it SHALL NOT be resized.
- R20. Before each call, the runner SHALL give the strategy a read-only view of its position: side, quantity, average entry price, and completed sessions held. Restarts SHALL not change it.
- R21. A strategy promoted from the ad-hoc builder SHALL trade by its rules, with a stop-loss and target that are chosen at promotion. IF a rule cannot be expressed, THEN promotion SHALL be refused.
- R22. `sma_crossover` and `rsi_mean_reversion` SHALL trade by their documented rules, as daily strategies, and serve as examples.
- R23. A check SHALL compare the trades of `parameter_space` with those of `generate_signals()` for the same parameters, and report the differences (B4).

## 4. Connections

| From | To | What | Status |
|---|---|---|---|
| `research.py strategy-backtest` and later the dashboard's research process | `StrategyBacktester.run()` | `StrategyBacktestRequest` | new |
| `ParquetStore.read()` | `StrategyBacktester` | daily bars, `float64`, UTC | exists |
| `StrategyBacktester` | `BaseStrategy.generate_signals()`, `BaseUniverseStrategy.generate_portfolio()` | the live inputs | exists |
| `src/core/order_rules.py` | `ExecutionManager`, `PositionChanger`, `RiskGate`, `MorningSchedule` and `StrategyBacktester` | the shared rules | new file, code moved out of the live modules |
| `StrategyBacktester` | `strategy_registry.sqlite` | tables of section 5 | new |
| `config.yaml` `execution.parameters` | dispatcher and universe scheduler | parameters by strategy | new |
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
| `backtest_equity` | day, strategy (empty for the portfolio), equity, cash used, exposure |
| `backtest_trades` | strategy, symbol, side, quantity, entry day and price, exit day, price and reason, P&L, commission |
| `backtest_signals` | day, strategy, symbol, signal, wanted size, order type and price, outcome, reason, filled quantity and price |

Results are written in one transaction at the end. `metrics` come from the existing `MetricsCalculator`. The word used for each outcome is the one live writes to `strategy_signals` in `audit.sqlite` (branch `claude/record-history`), so one page can show both.

**Contract changes for strategies**

- `SignalOutput.capital_share: float | None`, above 0 and up to 1. With it, `target_position_size` is only used to tell opening from closing. Live and backtest turn it into shares with the allocated capital of that morning.
- `BaseStrategy.position: PositionView | None`, set by the runner before the call. The result still depends only on its inputs, which now include the position. The determinism check covers it with and without a position.
- Existing strategies work unchanged.

**Promoted ad-hoc strategies.** The generated class gets a real `generate_signals()`: compute the indicators on the window, open when the entry rule is true, close when the exit rule is true, else 0. The generated file stays readable Python that Adam can edit.

## 6. Safety

- Moving rules out of `RiskGate`, `ExecutionManager` and `PositionChanger` changes live files. Each move is one commit without a change in behaviour, and all their existing tests must pass unchanged.
- A share of capital passes the same gates as a number of shares.
- Parameters are checked before a strategy starts. The parameters and source hash of a live strategy are logged and can be compared with its backtest.
- The backtest writes only to the registry database, never to `live_state.sqlite` or `audit.sqlite`.

## 7. Tests

- **Same as live:** scripted strategies over about 40 sessions run through `live.py` with the simulated broker and through the backtester. Orders, fills, positions and daily equity must match: entries with and without a price, gaps, adds, reductions, reversals, stop-loss and target, two strategies that compete for capital, a weekly strategy with a holiday on Monday, a universe rebalance. The simulated broker trades each bar in the order open, worse extreme, better extreme, close, which matches R10.
- **Unit:** each fill rule against hand-made bars; each refusal; property tests: cash plus positions always equals equity, no position larger than its capital, no use of a bar before it is complete.
- **No look-ahead:** changing all bars after a day must not change anything up to that day.
- **End to end:** the command on a small data folder, then the rows it saved. A strategy promoted from the ad-hoc builder trades through `live.py`.
- **Speed:** ten years of one daily strategy in less than 30 seconds beside the strategy's own time.

## 8. Tasks

**Stage 1: the backtest**

- [ ] 1. `[opus]` Shared rules moved to `src/core/order_rules.py`. R3, R4, R6
- [ ] 2. `[opus]` Daily loop for single-symbol strategies. R1 to R6, R8 to R11, R15 to R17
- [ ] 3. `[opus]` Universe strategies and several strategies at once. R7
- [ ] 4. `[opus]` Same-as-live test through `live.py`
- [ ] 5. `[sonnet]` Tables, saving, progress, command. R12 to R14

**Stage 2: strategies that can be promoted**

- [ ] 6. `[opus]` Parameters, share of capital, position view, live and backtest. R18 to R20
- [ ] 7. `[sonnet]` Ad-hoc builder and the two built-in strategies. R21, R22
- [ ] 8. `[sonnet]` Check of `parameter_space` against `generate_signals()`. R23
- [ ] 9. `[opus]` End to end: build, backtest, promote, trade on the simulated broker, then one share on paper TWS. Full offline suite, rules, roadmap, review

Tasks 2 to 4 go to Opus although they are research code, because their purpose is to match live trading. The dashboard's research pages can start on the tables of section 5 once task 5 is done.

## 9. Choices for Adam

| # | Choice | Recommendation |
|---|---|---|
| A | Order of the work | This first, once the live repair is merged, because the research pages need it. Then CSPX, then buy-stop orders |
| B | When a backtest loses so much that live would hit the kill switch | Mark the day and go on, so that you see the whole history. The alternative ends the run there |
| C | What signal 0 means | Keep "no action". Closing needs a size of 0. Changing it would make a strategy sell whenever it has nothing to say |
| D | Sweeps and walk-forward on this engine | Later, as the next step. Until then every candidate from a sweep is run once through this backtest before it can be promoted |

## 10. Risks

- Daily bars hide the path within a day. R10 assumes the worse case, so results are somewhat pessimistic on such days.
- The backtest assumes that orders at the open fill in full at the official open. Large orders in thin funds will do worse.
- Prices come from IBKR's daily bars. Checks are needed on how they treat splits over long histories, because a strategy with fixed price levels would be misled.
- The buy-stop plan and the London plan change some of the same rules. Whichever comes later extends the shared functions, so both sides change together.
