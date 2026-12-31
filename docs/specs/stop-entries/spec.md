# Stop entries for breakout strategies (roadmap 9.10)

Status: **approved by Adam on 29 December 2026** with two changes: the 2% price limit can be switched off (A), and every known fault in the simulators is corrected, on the conservative side where a daily bar leaves doubt (C). Built on 30 and 31 December 2026.
The live part is critical work: Opus plans, implements and reviews. Written against commit `d43fac2` on `claude/fix-live-path`.

## 1. Goal and scope

A breakout strategy buys only if the price rises to a level, or sells short only if it falls to one. After this work a daily or weekly strategy can name that level, Atlas places the order before the open with its stop-loss and target attached, and the portfolio simulator fills the same order by the same rule.

**In scope:** a stop entry price for single-symbol and universe strategies; the live order, risk gates and records; dry run; a `STOP` fill model in the portfolio simulator; highest-high and lowest-low indicators; all known faults in the portfolio simulator and the sweep engine (section 2).

**Out of scope:**

- Buy-stop above and sell-stop below at the same time. A strategy asks for one position, long or short.
- Stop and reverse in one order. A reversal closes the old position at the open first, as approved in the live path repair, and then places the stop entry.
- Trailing stops (backlog), intraday strategies (deferred), stop entries that stay in the market for a whole week for universe strategies.
- Running a live strategy class in the simulator, and the faults of the Zipline and universe engines. `docs/specs/strategy-backtest/spec.md` replaces both for this purpose. See choice E.

## 2. Evidence

**P** = reproduced by running the code. **R** = read in the code.

| # | Finding | |
|---|---|---|
| S1 | Every entry is a limit order. `SignalMetadata` allows unknown keys, so a strategy that sets a stop entry price today gets a normal limit order without a warning | R |
| S2 | Gate 8 refuses an entry more than 2% worse than the last close. A breakout level is on the worse side by design | R |
| S3 | Audit, pending exposure and the theoretical monitor take the order's price from `limit_price`, which is saved only for `LMT` orders | R |
| S4 | Dry run fills every entry at once. A stop entry would be recorded as bought although the price never got there | R |
| S5 | Simulator, `LIMIT` model: cash reserved for a waiting order is missing from the equity curve. A run with no trade at all ends with an equity of 0 instead of 100,000 | P |
| S6 | Simulator: a stop-loss fills at its own price even when the bar opens far beyond it. Stop 95, open 80, exit booked at 95 | P |
| S7 | Simulator: the ATR for size, stop and target is read on the entry bar itself, which is not known at the entry. The same trade was stopped out or kept depending only on how the entry bar ended | P |
| S8 | Simulator: a position is not handled correctly on its entry bar. In the `LIMIT` model a trade that fails on the same day is not stopped out that day. In the `NEXT_OPEN` model the whole run ends with an error (`entry_bar=3 >= exit_bar=3`) | P |
| S9 | Simulator, `LIMIT` model: a buy limit of 95 does not fill when the bar opens at 90 and stays below 95. A real order fills at 90 | P |
| S10 | No indicator gives the highest high or lowest low of N bars | R |
| S11 | No backtest runs a strategy class the way it trades live. Zipline ignores its size, stop, target and entry price and reads -1 as "exit", while live reads it as "short" | R |
| S12 | Simulator: an exit rule is judged on a close and sold at that same close, which nobody can do. Rule true at a close of 150, next open 110, exit booked at 150 | P |
| S13 | Simulator, `NEXT_OPEN`: the equity curve contains tomorrow's fill. With the next open 20% lower, equity jumps from 100,000 to 125,000 for one day. This distorts drawdown and Sharpe | P |
| S14 | Simulator: a stock without data on a day, or whose data has ended, still trades at its last price | P |
| S15 | Simulator: the metrics of each strategy use the equity of the whole portfolio. A strategy that lost 2,647 and one that made 2,655 both show the same Sharpe | P |
| S16 | Simulator: sizes are fractions of a share and use the next open, which is not known when the order is sent. Live sends whole shares, sized before the open | R |
| S17 | Simulator: a limit order counts as filled when the price only touches it. A profit target reached by a gap fills at its own price, although the open was better (target 105, open 120) | P |
| S18 | Simulator: short positions cost nothing to hold, and the final equity leaves out the cost of closing the last positions | R |
| S19 | Sweep engine: a signal on a close buys at that same close. This is the engine behind parameter sweeps, walk-forward, sensitivity and stress tests | P |
| S20 | Sweep engine with vectorbt: only the minimum commission is charged, 1 USD instead of 10 USD for 2,000 shares. The pipeline's close-fill run reads the rate per share of 0.005 as 0.5% of the value instead | R |
| S21 | Sensitivity analysis: its own runs give the bar length in hours where minutes are expected, so their Sharpe is about 7.7 times too high (`sensitivity.py:1000`) | R |

S6 was a documented simplification (EC-6 of the simulator spec), the others are faults. Most of them flatter the results. S9, the gap part of S17, and the 0.5% of S20 make them worse than they should be.

**What others do.** RealTest calls this [EntryStop](https://mhptrading.com/docs/topics/idh-topic1840.htm): a one-day order that fills at the open if the bar opens beyond the stop, otherwise at the stop. With an EntryLimit it becomes a stop-limit order, mainly to avoid very large gaps. Its [page on daily bars](https://mhptrading.com/docs/topics/idh-topic1110.htm) sets the rule for entry and exit on the same day (choice B). IBKR's [stop-limit order](https://interactivebrokers.github.io/tws-api/basic_orders.html) becomes a limit order once the stop price trades.

**Inferred, to be tested on paper TWS (task 9):** that a stop-limit parent accepts an attached stop and target when sent before the open, that it stays asleep until regular hours, and that a buy stop already below the market behaves as a limit order.

## 3. Requirements

**Signal**

- R1. A strategy SHALL be able to give `metadata.entry_stop_price`, and a universe strategy `entry_stop_prices` by symbol. Without one, nothing changes.
- R2. With a stop entry price, `limit_price` means the worst price the strategy accepts. For a buy it SHALL be at or above the stop price, for a short sale at or below. Otherwise the signal is refused as invalid.
- R3. IF a universe strategy names a stop price for a symbol that is not in its target, or a price that is not positive and finite, THEN the target SHALL be refused.

**Live order**

- R4. The entry SHALL be good for the day, in regular hours only. Its price limit SHALL be, in this order: the strategy's `limit_price`; else the stop price plus (buy) or minus (short sale) `risk.entry_stop_limit_pct`, rounded towards the stop price; else, with that setting off (`null`), none. With a limit it is a stop-limit order, without one a plain stop order that buys at any price after the level trades.
- R5. Single-symbol entries SHALL carry their stop-loss and target. The order SHALL be refused unless, for a buy, stop-loss < entry stop and limit < target, and the reverse for a short sale. Without a limit, the entry stop takes its place.
- R6. Gate 8 SHALL refuse a stop entry whose limit is more than `risk.entry_stop_limit_pct` worse than its stop price. With the setting off, the strategy's prices are used as they are. The distance from the last close is not checked: a level far away does not fill, and one already passed is a limit order below the market.
- R7. Gates 5, 6 and 7 and the pending exposure SHALL value a stop entry at its limit, the most it can cost. Without a limit, they SHALL use the stop price plus `risk.plain_stop_reserve_pct`. A short sale counts with its stop price. WHEN it fills above that, Atlas SHALL log a warning with the difference.
- R8. The audit row SHALL hold order type, stop price and limit price before the order is sent.
- R9. WHEN a stop entry does not trigger, it SHALL expire at the close, free its capital, and be reported as not triggered, not as a failed order.
- R10. While a position is held at its target size, a repeated signal with a stop entry price SHALL change nothing, as today.
- R11. A weekly strategy's stop entry SHALL be sent again on each later session of that week, from the same bars as the weekly run, until it fills or the next weekly run. IF any part of it has filled, THEN it SHALL NOT be sent again, even if the position has been closed since (choice D). Nor is it while the strategy holds a position, so an entry that would add to one is sent only once.
- R12. Kill switch, daily loss halt, shutdown, restart and reconnection SHALL treat a stop entry as an entry: cancelled where entries are cancelled, never taken for a stop-loss.
- R13. In dry run, a stop entry SHALL wait, and be filled or expired at the next morning run from the day's bar, by the rule of R14.

**Backtest**

- R14. One function SHALL decide whether and where a stop entry fills on a bar. For a buy with stop S and limit L: opens between S and L, fill at the open; opens above L, fill at L only if the low goes below L (R21); opens below S, fill at S if the high reaches S; otherwise no fill. Without a limit, an open above S fills at the open. Short sales mirror this. Slippage is added, but the price never passes L.
- R15. The simulator SHALL offer `fill_model: "STOP"`. The stop price comes from a percentage or an ATR multiple from the close, or from an indicator such as the highest high of 20 bars, all read on the signal bar.
- R16. Orders are valid for the next bar only. Size is fixed on the signal bar at the limit price, and cash is reserved, as live does. When several fill on one bar and positions are capped, those that fill at the open come first, then the others in rank order.
- R17. A position SHALL be checked against its stop-loss and target on its entry bar (choice B).
- R19. WHEN a strategy gives a stop entry price to an engine that cannot honour it (Zipline, universe adapter), the run SHALL stop with an error that says so. The close-fill run of the pipeline does the same.
- R20. `highest` and `lowest` SHALL be available as indicators with a `period` and any price column.

**Realistic and rather conservative fills** (choice C, all fill models)

- R18. A stop-loss SHALL fill at the open when the bar opens beyond it, a profit target likewise at the better open. S6, S17
- R21. A limit order, a profit target included, SHALL fill during the day only when the price goes beyond it by the slippage setting. A touch is not enough, because others may be ahead in the queue. S17
- R22. An exit rule SHALL sell at the next open. Only the `SAME_CLOSE` model may trade at the close of the signal, and its results SHALL say that this assumes an order at the close. S12
- R23. Everything known only later SHALL stay out of a decision: ATR, volatility and equity from the signal bar, size from its close. Sizes SHALL be whole shares. S7, S16
- R24. The equity of a day SHALL hold only what was owned that day, plus reserved cash. The final equity SHALL include the cost of closing. S5, S13, S18
- R25. Nothing SHALL trade on a day without a bar. A position whose data ends SHALL close at the last price less `backtest.end_of_data_haircut_pct`, default 0, and be marked. S14
- R26. Each strategy SHALL have its own equity curve, and its metrics SHALL come from that. S15
- R27. Short positions SHALL pay `backtest.short_borrow_pct` a year, default 1%. S18
- R28. The sweep engine SHALL fill at the open after the signal, and charge the commission of the cost settings on both of its paths. The pipeline's close-fill run likewise charges it per share. Annualised figures SHALL use the true bar length. S19, S20, S21
- R29. IF one bar allows more than one order of events, THEN the worst one counts by default. No default setting SHALL be more optimistic than live trading.

## 4. Connections

| From | To | What | Status |
|---|---|---|---|
| Strategy `generate_signals()` | `ExecutionManager.submit_signal()` via the dispatcher | `SignalMetadata.entry_stop_price: float or None` | new field |
| Strategy `generate_portfolio()` | `UniverseRebalanceScheduler._build_signal()` | `PortfolioTarget.entry_stop_prices: dict[str, float]` | new field, also copied where the target is rebuilt: `universe_scheduler.py:1506`, `portfolio_risk.py:750` |
| `submit_signal()` | `PositionChanger._open()` | `PositionChange.entry_stop: Decimal or None` | new field |
| `PositionChanger._open()` | `ExecutionManager.entry_price()`, `check_risk()`, `submit_entry()` | stop and limit as `Decimal` | changed |
| `submit_entry()` | `_construct_bracket_order()`, `_construct_single_order()`, `_submit()` | parent `STP LMT`, `auxPrice`, `lmtPrice` | changed |
| `order_audit` | `_pending_exposure()`, `TheoreticalMonitor` | `order_type`, `aux_price`, `limit_price` | existing columns, no migration |
| `DailyRunner._to_send_again()` | `ExecutionManager.is_unfilled_stop_entry()` | whether a weekly entry is sent again | new, called before every morning run |
| `settle_dry_run_entries()`, called by `DailyRunner` and `UniverseRebalanceScheduler` | `ExecutionManager.settle_dry_run_entry()` | the bar of the day on which the entry waited | new, dry run only |
| `research.py strategy-backtest` | `StrategyBacktester` | the same signals, limits, resends and fills as live | changed |
| `read_traded_past()` | `StrategyBacktester` | `TradedPast.stop_entries`: which weekly entries still waited | new field |
| `trade_settings()` | releases | both settings belong to the tested form, so a release has to be checked again when they change, and once after this change | changed |
| `research.py simulate` | `PortfolioSimulator.run()` | `SimulationConfig` with `fill_model: STOP` | changed |
| `src/core/entry_fills.py` | simulator and dry run | `stop_entry_fill()` | new, shared, pure |

## 5. Design

**Order type.** Both are built. The setting decides, and a strategy that names its own limit always gets a stop-limit order.

| | Stop-limit (default, 2%) | Plain stop (setting off, no limit from the strategy) |
|---|---|---|
| Buy stop 100, next open 101 | buys at 101 | buys at 101 |
| Buy stop 100, next open 109 | no buy unless the price comes back to 102 | buys at 109 |
| Worst price | known before the order is sent, so size, capital and the risk gates are exact | unknown, so the gates add a reserve |
| Cost | misses the largest gaps, which are sometimes the best trades | overpays on them |

**Shared fill rule**, `src/core/entry_fills.py`, no I/O. In `Decimal`, because the strategy backtest, which came after this plan, fills in `Decimal`:

```python
def stop_entry_fill(action: str, stop: Decimal, limit: Decimal | None, *, opens: Decimal, high: Decimal, low: Decimal, slippage: Decimal) -> EntryFill | None:
    """Price and when in the bar it filled, or None."""
```

The moment is `open`, `trigger` (the price rose to a buy stop, so the high came after it) or `return` (it fell back to the limit, so only the close is known to come after it). `FillRule` uses it for the stop-loss and target of the entry day. Limit entries that fill after the open are `return` too.

**Live.** `entry_price()` returns the limit in all cases. Without a limit the parent is a `STP` order. The parent order gets its type and `auxPrice` in the two construction functions, so there stays one place that builds entries. `_submit()` saves `limit_price` for `STP LMT` too. `check_risk()` passes `entry_stop` to the gate, which uses the limit in Gates 5 to 7 when it is set. `PriceBook` values stay as they are for everything else.

**Weekly orders.** A good-till-date order was considered. It would have to survive shutdowns, which cancel entries if `leave_orders_on_exchange` is off, and Atlas would have to know the last session of the week. Sending a day order again each morning survives restarts, uses the existing path, and needs no new kind of order. `is_unfilled_stop_entry(strategy, symbol, since)` reads the audit rows since the weekly run.

**Strategy backtest.** It decides, sizes and checks a stop entry with the functions of live trading (`StopEntryRule` in `src/core/order_rules.py`) and fills it with the shared fill rule. A repeated weekly entry sees the bars of the weekly run, as live does. After a changed limit setting, `research.py recheck` ignores the new limit prices, and reports a difference if a fill or a size changes.

**Dry run.** The entry is saved as `DRY_RUN_WAITING`. At the next morning run `settle_dry_run_entry()` applies `stop_entry_fill()` to the session's bar and records a fill or an expiry.

**Simulator.** New pieces beside the existing ones:

```python
class StopPriceConfig(BaseModel):
    mode: Literal["offset_pct", "atr", "indicator"]
    offset_pct: float | None    # beyond the close
    multiplier: float | None    # of ATR, beyond the close
    indicator: IndicatorRef | None

class SimulationConfig(BaseModel):
    fill_model: Literal["NEXT_OPEN", "SAME_CLOSE", "LIMIT", "STOP"]
    stop_price: StopPriceConfig | None = None
    stop_limit_pct: float | None = 2.0    # None: plain stop
    same_bar_exit: Literal["worst_case", "bar_direction"] = "worst_case"
```

Orders are filled after the exits of older positions at the open and before new signals. `direction: both` is refused, because a strategy has one level. A trade may now start and end on the same bar, so the rule `entry_bar < exit_bar` becomes `<=` in `_assert_trade_invariants()` and in `trade_analysis.py` (lines 139, 1198, 1297), where a same-bar trade has a duration of 0 bars.

**Entry and exit on one bar**, for a long position with a stop-loss and a target:

| | `worst_case` | `bar_direction` (RealTest's default) |
|---|---|---|
| Filled at the open, low reaches the stop-loss | stopped out | stopped out |
| Filled during the day, low reaches the stop-loss | stopped out | stopped out only if the low came after the entry: the close is below the open, or at or below the stop-loss |
| High reaches the target, stop-loss not reached | target. After an entry at `return` only if the close reaches it | the same |
| Both | stopped out | by the order of high and low |

**Sweep engine.** Entries and exits move one bar later and fill at that bar's open, through the `price` argument of vectorbt and an `open` array in the NumPy version. Commission per share is passed as an array of fees per order.

**Config:** `risk.entry_stop_limit_pct`, default 2.0, range 0.1 to 20, or `null` for off, live. `risk.plain_stop_reserve_pct`, default 5.0. The simulator has its own `stop_limit_pct` because `src/backtest` tests many values.

## 6. Safety

- Every stop entry passes all ten gates and is in `audit.sqlite` before it is sent. Entries of single-symbol strategies carry a stop-loss and target.
- With a price limit, the most an entry can cost is known when it is sent. With the limit switched off it is not: after a large gap a position can cost more than its reserve, and its stop-loss is then further away than planned. Atlas says so in the log at startup and for each such fill. `.claude/rules/execution-live.md` records that Adam chose to allow this.
- Prices are `Decimal`, and the simulator's are `float64`.
- `src/core/entry_fills.py` is imported by both sides, so `src/backtest` and `src/execution` still do not import each other.
- Saved runs keep their numbers. Runs before this change are not comparable with later ones (choice C), so the result records a `fill_rules` version.

## 7. Tests

- **Unit:** `stop_entry_fill` in every zone and both directions, with property tests (never worse than the limit, never better than the bar); signal validation; the limit price and its rounding; Gate 8 and the value used by Gates 5 to 7; indicators against a plain Python version; each fault S5 to S9 and S12 to S21 as a test that fails first.
- **Simulated broker, through `live.py`:** `STP LMT` support, then E1 triggers during the day, with stop-loss and target active; E2 opens beyond the stop and within the limit; E3 opens beyond the limit, no fill, expires, capital is free again; E4 already held, no order; E5 restart, kill switch and daily halt with a waiting entry; E6 weekly entry sent again on Tuesday, and not after a fill and a stop-out; E7 universe entry; E8 dry run; E9 reversal closes first; E10 setting off: plain stop fills after a gap beyond the reserve, and is reported.
- **Same result both ways:** the same bars and orders through the simulator and through `live.py` in dry run give the same fills.
- **Paper TWS:** L1 stop-limit with stop-loss and target that triggers in the session; L2 one below the market; L3 one far above that is cancelled; L4 one sent before the open, once a day; L5 a plain stop with stop-loss and target.

## 8. Tasks

- [x] 1. `[opus]` Stop-limit orders in the simulated broker. `tests/e2e/sim_broker.py`
- [x] 2. `[opus]` `stop_entry_fill()`. R14. `src/core/entry_fills.py`
- [x] 3. `[opus]` Signal fields, order, gates, audit. R1 to R10, R12. `models.py`, `execution.py`, `position_changes.py`, `risk.py`, `portfolio_risk.py`, `universe_scheduler.py`. E1 to E5, E7, E9
- [x] 4. `[opus]` Weekly entries sent again. R11. `daily_runner.py`, `execution.py`. E6
- [x] 5. `[opus]` Dry run and theoretical monitor. R9, R13. E8
- [x] 6. `[sonnet]` `highest` and `lowest`. R20. `src/indicators/core.py`
- [x] 7a. `[sonnet]` Simulator, fills: S6, S8, S9, S12, S14, S17. R17, R18, R21, R22, R25. `portfolio_simulator.py`
- [x] 7b. `[sonnet]` Simulator, sizes, equity and metrics: S5, S7, S13, S15, S16, S18. R23, R24, R26, R27. `portfolio_simulator.py`
- [x] 7c. `[sonnet]` Sweep engine and sensitivity: S19 to S21. R28. `vectorbt_screener.py`, `_numpy_fallback.py`, `pipeline.py`, `sensitivity.py`
- [x] 8a. `[sonnet]` `STOP` fill model, same-bar exits. R15 to R17, R29. `portfolio_simulator.py`
- [x] 8b. `[sonnet]` Refusal in the other engines, after task 3 has added the fields. R19. `zipline_portfolio_engine.py`, `universe_adapter.py`
- [x] 8c. `[opus]` Strategy backtest, equal to live. `strategy_backtest.py`, `strategy_runs.py`, `traded_past.py`. `tests/e2e/test_backtest_matches_live.py`
- [x] 9. `[opus]` Paper TWS tests L1 to L5
- [x] 10. `[opus]` Same-result test through both entry points, full offline suite, rules, `docs/design-notes.md`, roadmap, review

Tasks 6 to 8 touch only research code. Nothing here goes on `claude/fix-live-path` before its paper tests have passed.

## 9. Choices

| # | Choice | Decision |
|---|---|---|
| A | Order type | Stop-limit, 2% beyond the stop price as a setting, which can be switched off. Then only the strategy's own prices count (Adam) |
| B | A daily bar touches both the entry and the stop-loss | Assume the stop-loss was hit. RealTest's own rule is a setting |
| C | Faults of the simulators | Correct all of them for every fill model, conservative where in doubt (Adam) |
| D | A weekly strategy's stop entry | Works all week, until it fills |
| E | A backtest that runs the strategy class itself, exactly as it trades live | Its own plan, `docs/specs/strategy-backtest/spec.md`, which Adam decides on separately |

B and D were recommended and not changed by Adam.

## 10. Risks

- A daily bar does not show the path of the price. Live results will differ from any backtest rule on days that touch both prices.
- IBKR triggers stops on the last trade by default. One odd trade can trigger an entry. The limit, if there is one, bounds the price paid.
- Stop entries tie up capital from the morning until they fill or expire, so many waiting orders can block other strategies. Live and simulator do the same.
- All earlier results change, sweeps included, and mostly for the worse. Parameters chosen by earlier sweeps should be chosen again.
- Downloaded prices are adjusted for splits but hold no dividends. Backtests understate long positions in stocks that pay them, and overstate short ones.
