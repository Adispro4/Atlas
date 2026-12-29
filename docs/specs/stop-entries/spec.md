# Stop entries for breakout strategies (roadmap 9.10)

Status: **waiting for Adam's approval**. No code is written yet.
The live part is critical work: Opus plans, implements and reviews. Written against commit `d43fac2` on `claude/fix-live-path`.

## 1. Goal and scope

A breakout strategy buys only if the price rises to a level, or sells short only if it falls to one. After this work a daily or weekly strategy can name that level, Atlas places the order before the open with its stop-loss and target attached, and the portfolio simulator fills the same order by the same rule.

**In scope:** a stop entry price for single-symbol and universe strategies; the live order, risk gates and records; dry run; a `STOP` fill model in the portfolio simulator; highest-high and lowest-low indicators; faults in the simulator that would make breakout results wrong (section 2).

**Out of scope:**

- Buy-stop above and sell-stop below at the same time. A strategy asks for one position, long or short.
- Stop and reverse in one order. A reversal closes the old position at the open first, as approved in the live path repair, and then places the stop entry.
- Trailing stops (backlog), intraday strategies (deferred), stop entries that stay in the market for a whole week for universe strategies.
- Running a live strategy class in the simulator. See choice E.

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
| S8 | Simulator: a position is not checked on its entry bar, so a breakout that fails on the same day is never stopped out that day | P |
| S9 | Simulator, `LIMIT` model: a buy limit of 95 does not fill when the bar opens at 90 and stays below 95. A real order fills at 90 | P |
| S10 | No indicator gives the highest high or lowest low of N bars | R |
| S11 | No backtest runs a strategy class the way it trades live. Zipline ignores its size, stop, target and entry price and reads -1 as "exit", while live reads it as "short" | R |

S6 to S9 affect results of the existing fill models too. S6 was a documented simplification (EC-6 of the simulator spec), the others are faults.

**What others do.** RealTest calls this [EntryStop](https://mhptrading.com/docs/topics/idh-topic1840.htm): a one-day order that fills at the open if the bar opens beyond the stop, otherwise at the stop. With an EntryLimit it becomes a stop-limit order, mainly to avoid very large gaps. Its [page on daily bars](https://mhptrading.com/docs/topics/idh-topic1110.htm) sets the rule for entry and exit on the same day (choice B). IBKR's [stop-limit order](https://interactivebrokers.github.io/tws-api/basic_orders.html) becomes a limit order once the stop price trades.

**Inferred, to be tested on paper TWS (task 9):** that a stop-limit parent accepts an attached stop and target when sent before the open, that it stays asleep until regular hours, and that a buy stop already below the market behaves as a limit order.

## 3. Requirements

**Signal**

- R1. A strategy SHALL be able to give `metadata.entry_stop_price`, and a universe strategy `entry_stop_prices` by symbol. Without one, nothing changes.
- R2. With a stop entry price, `limit_price` means the worst price the strategy accepts. For a buy it SHALL be at or above the stop price, for a short sale at or below. Otherwise the signal is refused as invalid.
- R3. IF a universe strategy names a stop price for a symbol that is not in its target, or a price that is not positive and finite, THEN the target SHALL be refused.

**Live order**

- R4. The entry SHALL be a stop-limit order, good for the day, in regular hours only. Its limit SHALL be the strategy's `limit_price`, else the stop price plus (buy) or minus (short sale) `risk.entry_stop_limit_pct`, rounded towards the stop price.
- R5. Single-symbol entries SHALL carry their stop-loss and target. The order SHALL be refused unless, for a buy, stop-loss < entry stop and limit < target, and the reverse for a short sale.
- R6. Gate 8 SHALL refuse a stop entry whose limit is more than `risk.entry_stop_limit_pct` worse than its stop price. The distance from the last close is not checked: a level far away does not fill, and one already passed is a limit order below the market.
- R7. Gates 5, 6 and 7 and the pending exposure SHALL value a stop entry at its limit, the most it can cost.
- R8. The audit row SHALL hold order type, stop price and limit price before the order is sent.
- R9. WHEN a stop entry does not trigger, it SHALL expire at the close, free its capital, and be reported as not triggered, not as a failed order.
- R10. While a position is held at its target size, a repeated signal with a stop entry price SHALL change nothing, as today.
- R11. A weekly strategy's stop entry SHALL be sent again on each later session of that week, from the same bars as the weekly run, until it fills or the next weekly run. IF any part of it has filled, THEN it SHALL NOT be sent again, even if the position has been closed since (choice D).
- R12. Kill switch, daily loss halt, shutdown, restart and reconnection SHALL treat a stop entry as an entry: cancelled where entries are cancelled, never taken for a stop-loss.
- R13. In dry run, a stop entry SHALL wait, and be filled or expired at the next morning run from the day's bar, by the rule of R14.

**Backtest**

- R14. One function SHALL decide whether and where a stop entry fills on a bar. For a buy with stop S and limit L: opens between S and L, fill at the open; opens above L, fill at L only if the low reaches L; opens below S, fill at S if the high reaches S; otherwise no fill. Short sales mirror this. Slippage is added, but the price never passes L.
- R15. The simulator SHALL offer `fill_model: "STOP"`. The stop price comes from a percentage or an ATR multiple from the close, or from an indicator such as the highest high of 20 bars, all read on the signal bar.
- R16. Orders are valid for the next bar only. Size is fixed on the signal bar at the limit price, and cash is reserved, as live does. When several fill on one bar and positions are capped, those that fill at the open come first, then the others in rank order.
- R17. A position SHALL be checked against its stop-loss and target on its entry bar (choice B).
- R18. A stop-loss SHALL fill at the open when the bar opens beyond it. Reserved cash SHALL count as equity. ATR values SHALL come from the signal bar (choice C).
- R19. WHEN a strategy gives a stop entry price to an engine that cannot honour it (Zipline, universe adapter), the run SHALL stop with an error that says so.
- R20. `highest` and `lowest` SHALL be available as indicators with a `period` and any price column.

## 4. Connections

| From | To | What | Status |
|---|---|---|---|
| Strategy `generate_signals()` | `ExecutionManager.submit_signal()` via the dispatcher | `SignalMetadata.entry_stop_price: float or None` | new field |
| Strategy `generate_portfolio()` | `UniverseRebalanceScheduler._build_signal()` | `PortfolioTarget.entry_stop_prices: dict[str, float]` | new field, also copied where the target is rebuilt: `universe_scheduler.py:1506`, `portfolio_risk.py:750` |
| `submit_signal()` | `PositionChanger._open()` | `PositionChange.entry_stop: Decimal or None` | new field |
| `PositionChanger._open()` | `ExecutionManager.entry_price()`, `check_risk()`, `submit_entry()` | stop and limit as `Decimal` | changed |
| `submit_entry()` | `_construct_bracket_order()`, `_construct_single_order()`, `_submit()` | parent `STP LMT`, `auxPrice`, `lmtPrice` | changed |
| `order_audit` | `_pending_exposure()`, `TheoreticalMonitor` | `order_type`, `aux_price`, `limit_price` | existing columns, no migration |
| `DailyRunner._run_morning()` | `ExecutionManager.unfilled_stop_entry()` | whether a weekly entry is sent again | new, called on every morning run |
| `DailyRunner._run_strategy()` | `ExecutionManager.settle_dry_run_entries()` | the last session's bar | new, dry run only |
| `research.py simulate` | `PortfolioSimulator.run()` | `SimulationConfig` with `fill_model: STOP` | changed |
| `src/core/entry_fills.py` | simulator and dry run | `stop_entry_fill()` | new, shared, pure |

## 5. Design

**Order type.** Two designs were compared.

| | Stop-limit (recommended) | Plain stop |
|---|---|---|
| Buy stop 100, next open 101 | buys at 101 | buys at 101 |
| Buy stop 100, next open 109 | no buy unless the price comes back to 102 | buys at 109 |
| Worst price | known before the order is sent, so size, capital and the risk gates are exact | unknown |
| Cost | misses the largest gaps, which are sometimes the best trades | overpays on them |

**Shared fill rule**, `src/core/entry_fills.py`, `float64`, no I/O:

```python
def stop_entry_fill(side: Literal["LONG", "SHORT"], stop: float, limit: float, bar: Bar) -> EntryFill | None:
    """Price and whether it was the open, or None."""
```

**Live.** `entry_price()` returns the limit in all cases. The parent order gets its type and `auxPrice` in the two construction functions, so there stays one place that builds entries. `_submit()` saves `limit_price` for `STP LMT` too. `check_risk()` passes `entry_stop` to the gate, which uses the limit in Gates 5 to 7 when it is set. `PriceBook` values stay as they are for everything else.

**Weekly orders.** A good-till-date order was considered. It would have to survive shutdowns, which cancel entries, and Atlas would have to know the last session of the week. Sending a day order again each morning survives restarts, uses the existing path, and needs no new kind of order. `unfilled_stop_entry(strategy, symbol, since)` reads the audit rows since the weekly run.

**Dry run.** The entry is saved as working. At the next morning run `settle_dry_run_entries()` applies `stop_entry_fill()` to the session's bar and records a fill or an expiry.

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
    stop_limit_pct: float = 2.0
    same_bar_exit: Literal["worst_case", "bar_direction"] = "worst_case"
```

`_process_pending_stops()` handles them after the exits of older positions and before new signals. A trade may now start and end on the same bar, so the rule `entry_bar < exit_bar` becomes `<=` in `_assert_trade_invariants()` and in `trade_analysis.py` (lines 139, 1198, 1297), where a same-bar trade has a duration of 0 bars.

**Entry and exit on one bar**, for a long position with a stop-loss and a target:

| | `worst_case` | `bar_direction` (RealTest's default) |
|---|---|---|
| Filled at the open, low reaches the stop-loss | stopped out | stopped out |
| Filled during the day, low reaches the stop-loss | stopped out | stopped out only if the low came after the entry: the close is below the open, or at or below the stop-loss |
| High reaches the target, stop-loss not reached | target | target |
| Both | stopped out | by the order of high and low |

**Config:** `risk.entry_stop_limit_pct`, default 2.0, range 0.1 to 20, live. The simulator has its own `stop_limit_pct` because `src/backtest` tests many values.

## 6. Safety

- Every stop entry passes all ten gates and is in `audit.sqlite` before it is sent. Entries of single-symbol strategies carry a stop-loss and target.
- The most an entry can cost is known when it is sent. Prices are `Decimal`, and the simulator's are `float64`.
- `src/core/entry_fills.py` is imported by both sides, so `src/backtest` and `src/execution` still do not import each other.
- Saved simulator runs keep their numbers. Runs before this change are not comparable with later ones (choice C), so the result records a `fill_rules` version.

## 7. Tests

- **Unit:** `stop_entry_fill` in every zone and both directions, with property tests (never worse than the limit, never better than the bar); signal validation; the limit price and its rounding; Gate 8 and the value used by Gates 5 to 7; indicators against a plain Python version; each fault S5 to S9 as a test that fails first.
- **Simulated broker, through `live.py`:** `STP LMT` support, then E1 triggers during the day, with stop-loss and target active; E2 opens beyond the stop and within the limit; E3 opens beyond the limit, no fill, expires, capital is free again; E4 already held, no order; E5 restart, kill switch and daily halt with a waiting entry; E6 weekly entry sent again on Tuesday, and not after a fill and a stop-out; E7 universe entry; E8 dry run; E9 reversal closes first.
- **Same result both ways:** the same bars and orders through the simulator and through `live.py` in dry run give the same fills.
- **Paper TWS:** L1 stop-limit with stop-loss and target that triggers in the session; L2 one below the market; L3 one far above that is cancelled; L4 one sent before the open, once a day.

## 8. Tasks

- [ ] 1. `[opus]` Stop-limit orders in the simulated broker. `tests/e2e/sim_broker.py`
- [ ] 2. `[opus]` `stop_entry_fill()`. R14. `src/core/entry_fills.py`
- [ ] 3. `[opus]` Signal fields, order, gates, audit. R1 to R10, R12. `models.py`, `execution.py`, `position_changes.py`, `risk.py`, `portfolio_risk.py`, `universe_scheduler.py`. E1 to E5, E7, E9
- [ ] 4. `[opus]` Weekly entries sent again. R11. `daily_runner.py`, `execution.py`. E6
- [ ] 5. `[opus]` Dry run and theoretical monitor. R9, R13. E8
- [ ] 6. `[sonnet]` `highest` and `lowest`. R20. `src/indicators/core.py`
- [ ] 7. `[sonnet]` Simulator faults S5 to S9. R18. `portfolio_simulator.py`
- [ ] 8. `[sonnet]` `STOP` fill model, same-bar exits, CLI config example, refusal in the other engines. R15 to R17, R19. `portfolio_simulator.py`, `trade_analysis.py`, `zipline_engine.py`, `universe_adapter.py`
- [ ] 9. `[opus]` Paper TWS tests L1 to L4
- [ ] 10. `[opus]` Same-result test through both entry points, full offline suite, rules, `docs/design-notes.md`, roadmap, review

Tasks 6 to 8 touch only research code. Nothing here goes on `claude/fix-live-path` before its paper tests have passed.

## 9. Choices for Adam

| # | Choice | Recommendation |
|---|---|---|
| A | Order type: stop-limit, or plain stop that buys at any price after a gap | Stop-limit, with the limit 2% beyond the stop price as a setting. A strategy can give its own limit |
| B | A daily bar touches both the entry and the stop-loss: which came first is unknown | Assume the stop-loss was hit. RealTest's own rule stays available as a setting, to compare results |
| C | The simulator's optimistic fills (S5 to S9): correct them for every fill model, or only for stop entries | Every fill model. Earlier results will change, mostly for the worse, and have to be run again |
| D | A weekly strategy's stop entry works all week, or only in the first session | All week, until it fills. Most weekly breakouts do not happen on Monday |
| E | A backtest that runs the strategy class itself, exactly as it trades live | The next feature after this one. Today a breakout has to be described twice: as a simulator config, and as a class for live trading |

## 10. Risks

- A daily bar does not show the path of the price. Live results will differ from any backtest rule on days that touch both prices.
- IBKR triggers stops on the last trade by default. One odd trade can trigger an entry. The limit bounds the price paid.
- Stop entries tie up capital from the morning until they fill or expire, so many waiting orders can block other strategies. Live and simulator do the same.
