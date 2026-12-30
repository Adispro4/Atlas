# Live path repair

Status: **approved by Adam on 29 December 2026**, with choice D changed: daily and weekly strategies first, on delayed data. Intraday strategies are deferred.
Critical work: Opus plans, implements and reviews. Written against commit `83ea55a`.

## 1. Goal and scope

`live.py` cannot trade today. It exits during startup, and once that is fixed several further faults stop orders or lose their results. Several others are harmless only because no order gets through, and become dangerous as soon as one does. This work makes the path **bar, signal, order, fill, P&L, risk checks, shutdown, restart** work for daily and weekly strategies, and proves it through `live.py`. They decide before the open, on the last completed close, and trade at that open. This matches the `NEXT_OPEN` backtests and the roadmap (9.9).

**In scope:** startup, daily and weekly single-symbol strategies, universe rebalances, fills, equity, risk gates, operator flatten and reduce, daily breaker, kill switch, restart recovery.

**Out of scope:**

- **Intraday strategies, deferred by Adam.** They send orders during trading hours and need a paid data subscription, which Adam will arrange later. They are refused at activation (R7). The existing code and tests stay. Faults F9 and the intraday part of F8 move to the backlog.
- Dashboard and Telegram alerts (Phase 6). Alerts here are CRITICAL logs plus a `risk_events` row, and use `notifier` when it exists.
- Futures, options and forex. The ledger has no contract multiplier or currency, so their P&L and size would be wrong. They are refused at activation (R5).
- Calling the drift monitor. Its flatten empties the ledger without sending an order, so connecting it now would be unsafe. It stays unconnected and goes in the backlog.
- Strategy logic. `sma_crossover` and `rsi_mean_reversion` both return a fixed 0 from `generate_signals()`, so they will still not trade. The tests use a purpose-built strategy.
- `pause` shutdown mode, which exits the process so `resume` cannot be reached (backlog).

## 2. Evidence

**P** = reproduced by running the real code against a simulated broker. **R** = found by reading the code.

| # | Fault | |
|---|---|---|
| F1 | Reconciliation waits for broker replies before the gateway dispatcher runs. Times out after 30 s, exit 1 | P |
| F2 | `CapitalAllocator.update_account_equity()` is never called. No strategy activates and Gate 7 rejects everything | P |
| F3 | Strategies have no instrument: the dispatcher reads `strategy.contract`, which `BaseStrategy` does not define | P |
| F4 | The feed needs an ibapi `Contract` with `conId`; `submit_signal` accepts only the project's contract models. No object satisfies both | P |
| F5 | The universe scheduler passes ibapi contracts to `submit_signal`, which rejects them | R, rejection P |
| F6 | Gate 6 divides by open positions including the new order, so the first order in an empty book is 100% and rejected | P |
| F7 | Nothing calls `on_order_status()` or `ExecutionManager.on_error()`. After a fill the ledger is empty and `order_audit` has no fill or `perm_id` | P |
| F8 | `StrategyDispatcher._gateway_queue` is never registered, so historical-wake strategies get no bars. One shared queue would also lose replies when two fetches overlap | R |
| F9 | `live.py` never calls `reqMarketDataType`, and only live tick types (4, 5) are read, not delayed ones (68, 71) | R |
| F10 | The universe scheduler passes the change in size, but `submit_signal` reads it as the target. Holding 50 and asked to buy 10, it sells 40. Asked to sell 50, it sells 100 and ends short | P |
| F11 | A strategy that closes, reduces or reverses gets a new bracket around the exit order. Closing a long of 10 leaves two working BUY orders that can reopen a position. The original stop and target also stay working | P |
| F12 | No check for an order already working: the next bar sends the same entry again | P |
| F13 | Gate 5 cuts and Gate 7 rejects the exit of a fully invested position | P |
| F14 | Operator flatten sends a limit at the average entry price, so it may never fill, and leaves the stop and target working | R |
| F15 | Equity adds full position value: buying 10,000 of stock turns 100,000 into 110,000 | P |
| F16 | Realised P&L of closed positions is lost on restart. After a 6,000 gain, equity restarts at about 100,000 against a stored peak of 106,001. That is a 5.66% drawdown, above the 5% kill switch, so **a restart after a good run would liquidate the account** | P |
| F17 | `unrealized_pnl` is always 0, so open losses are invisible to the daily breaker and kill switch | R |
| F18 | The daily breaker's `is_halted` is never read, so a halt does not stop new orders. The halt is also forgotten on restart | R |
| F19 | `get_cancellable_order_ids()` reads `order_audit` from the wrong database, and its `parent_id IS NULL` filter misses parents, which are stored with 0 | P |
| F20 | Gate 2 (regular hours) is off: no `rth_checker` is passed | R |
| F21 | The gateway has its own kill switch event, never the shared one, and nothing consumes `tws_fatal_disconnect` | R |
| F22 | Restart recovery applies executions without checking their ID, so a partial fill before a crash can be counted twice. Fills on orders still open are not applied | R |
| F23 | Recovered fills store the broker's `realizedPNL`, whose "not set" value is the largest float | R |
| F24 | Nothing re-checks orders or executions after a reconnection, though the rules require it | R |
| F25 | If the gateway dispatcher crashes it logs and returns. The process carries on without broker events | R |
| F26 | Request IDs (from 1000) and order IDs overlap, so an error event cannot be attributed safely | R |
| F27 | Kill switch liquidation of stocks uses `MKT PRT`, which IBKR describes for futures on Globex. Never tested on TWS | R |
| F28 | Daily strategies wake at 15:50 ET and use the day before's bar, so they trade more than six hours after the open their backtests assume. Universe strategies wake at 15:30 ET and add a made-up bar for today from a live snapshot | R |
| F29 | The daily loop drops bars dated today in UTC. Run after the close, it would drop the close it needs | R |
| F30 | Wake days skip weekends but not market holidays | R |
| F31 | Commissions never arrive: the gateway overrides `commissionReport`, but the vendored ibapi calls `commissionAndFeesReport`, with the amount in `commissionAndFees` | R |
| F32 | Gate 8 rejects a strategy's own entry price when it is more than 0.5% from the last price, even on the cheaper side | R |
| F33 | A clean shutdown marks strategies `paused`, and the universe scheduler skips paused strategies, so they never run again after a restart | R |
| F34 | A new universe strategy is registered as `discovered` and then moved to `active`, a change the state machine forbids | R |
| F35 | Stopping `live.py` hangs for up to 60 seconds, because two background tasks sleep a minute at a time without watching for the stop | R |

## 3. Requirements

**Startup and events**

- R1. WHEN the gateway connects, the system SHALL start its dispatcher before reconciliation and keep it running until teardown has finished.
- R2. IF the dispatcher stops before shutdown, THEN the system SHALL log CRITICAL and start a full shutdown with exit code 1. Stops and targets stay at the broker.
- R3. No order SHALL be sent before reconciliation passes.
- R4. The gateway SHALL use the shared kill switch event. WHEN `tws_fatal_disconnect` arrives, the system SHALL block new orders and shut down with exit code 1.

**Instruments and data**

- R5. Each strategy in `execution.strategies` SHALL have an entry in `execution.instruments`. IF it is missing, is not a US stock or ETF in USD, or does not resolve to exactly one IBKR contract, THEN that strategy SHALL NOT activate and the reason SHALL be logged.
- R6. Every historical or snapshot request SHALL receive only its own replies.
- R36. A restart SHALL reactivate strategies that shutdown paused, and SHALL NOT reactivate ones paused for any other reason.
- R7. A strategy with a timeframe other than `1 day` SHALL NOT activate, and the log SHALL say intraday trading is deferred. Daily and weekly strategies SHALL work without live quotes, in every mode.

**Daily and weekly schedule** (US Eastern time)

- R29. Each trading day at `daily_wake_time_et` (09:00, which is normally 14:00 London), the system SHALL run the daily strategies on bars up to the last completed session. Weekly strategies SHALL run on the first trading day on or after `weekly_rebalance_day` in that week.
- R30. IF a symbol's latest bar is older than the last session, THEN the system SHALL retry until 09:15, and after that send no order for it and log CRITICAL. A bar for the current day SHALL never reach a strategy.
- R31. Orders SHALL be sent before `order_submission_deadline_et` (09:20) for that day's opening auction. IF the deadline has passed, THEN the run SHALL be skipped, logged CRITICAL, and not made up later in the day.
- R32. WHEN the process starts between the wake time and the deadline, it SHALL run that day's strategies at once. A second start SHALL NOT repeat orders.
- R33. Market holidays SHALL be skipped, and half days traded.
- R34. An entry SHALL be good for one day. If it has not filled by the close it SHALL lapse with its stop and target, and the strategy decides again at its next run.
- R35. WHEN a strategy gives an entry price (`metadata.limit_price`), the order SHALL use it unchanged. WHEN it gives none, the order SHALL use the last close plus or minus `entry_collar_pct`.

**Orders**

- R8. WHEN a strategy asks for a target, the system SHALL classify the change from the ledger as open, add, reduce, close or reverse. Callers do not decide this.
- R9. Open and add orders SHALL carry a stop and target. Universe strategies remain exempt.
- R10. WHEN closing or reducing, the system SHALL cancel the working orders for that strategy and symbol, wait for the broker to confirm, read the position again, and only then send one exit order no larger than the position. IF confirmation does not arrive in 5 s, THEN no exit SHALL be sent, and the failure SHALL be logged CRITICAL.
- R11. WHEN a single-symbol position remains after an exit attempt, for any reason, its stop and target SHALL be put back for the remaining size.
- R12. WHEN reversing, the system SHALL close first and open the new side only after the close is fully filled. The opening order passes every gate again. For a run before the open, that means the close fills in the auction and the new side follows straight after it.
- R13. WHILE an entry for the same strategy and symbol is working, an unchanged target SHALL send nothing. A changed target SHALL cancel that entry first.
- R14. The universe scheduler SHALL pass absolute signed targets, and SHALL send sells first. Buys that fit the capital already free go into the same auction. The rest wait until the sells have filled, then follow at once.
- R15. Order quantities SHALL be whole shares, rounded down.
- R16. Signal 0 SHALL mean "no change", as the code does today. A strategy closes with signal 1 or -1 and size 0.

**Risk**

- R17. Gate 6 SHALL compare the symbol's total exposure, including working entries and the new order, with account equity.
- R18. Reducing and closing orders SHALL skip Gates 5, 6 and 7, as well as 3, 8 and 9, which the code already waives for exits when told to. They SHALL still pass Gates 1, 2, 4 and 10.
- R19. Gate 7 SHALL count working entries as used capital.
- R20. Gate 2 SHALL be on, using the trading hours IBKR reports. IF hours are unknown, THEN orders SHALL be rejected. Orders for the opening auction are allowed before the open on a trading day. Any other order outside regular hours is refused, and an exit refused this way leaves its stop and target alone.
- R21. WHILE the daily breaker is halted, opening and adding SHALL be rejected and exits allowed. The halt and session-start equity SHALL survive a restart on the same day.

**Fills, equity and recovery**

- R22. Each broker execution SHALL change the ledger exactly once, however often it is reported and across restarts.
- R23. Order status SHALL update only the audit row. Broker rejections SHALL be recorded against the right order.
- R24. Equity SHALL be: configured starting equity + realised P&L since the start - commissions + unrealised P&L. It SHALL be the same just before and just after a restart at unchanged prices.
- R25. Equity checks SHALL NOT start until every held position has a price, or 60 s pass. The lockfile trigger works throughout. After 60 s the system SHALL log CRITICAL and use the best price it has.
- R26. After startup and every reconnection, the system SHALL ask for open orders and executions, apply missed fills, and check that each single-symbol position has a stop and target covering it. IF not, THEN it SHALL restore them, or pause the strategy and log CRITICAL if the prices are unknown.
- R27. Cancelling for the breaker and shutdown SHALL find every working entry and leave stops and targets alone.
- R28. Kill switch liquidation of stocks SHALL use an order type shown to fill on paper TWS.

## 4. Design

### 4.1 Startup order (`live.py`)

1. Connect. Pass the shared kill switch event with a new `IBKRGateway.set_kill_switch_event(event)`.
2. Start `gateway.run_dispatcher()` as a task (R1). It ends last, after `run_teardown()`, so late fills are recorded.
3. Load saved positions.
4. Register the new `BrokerEventProcessor` queue. Events wait in it.
5. Reconcile. On success, start the processor task.
6. Start prices, wait for marks (R25), set the allocator's equity, then start the kill switch monitor's equity checks.
7. Start the remaining tasks as today.

`run_dispatcher()` stays as it is; `live.py` watches its task and acts if it ends early (R2).

### 4.2 Fills: `src/execution/orders/broker_events.py` (new)

```python
class BrokerEventProcessor:
    def __init__(self, *, gateway, execution_manager, on_fatal_disconnect: Callable[[], None]) -> None
    async def run(self) -> None              # consumes order_status, exec_details, commission_report, error,
                                             # reconnected, tws_fatal_disconnect
    async def drain(self) -> int             # used by reconciliation and teardown
```

New on `ExecutionManager`:

```python
def apply_execution(self, event: ExecDetailsEvent) -> bool     # True if applied, False if already known or not ours
def apply_commission(self, exec_id: str, commission: Decimal) -> None
```

- **`exec_details` is the only source of ledger changes.** IBKR does not guarantee an `orderStatus` for every change, and recommends taking fills from `execDetails`. `order_status` carries no execution ID or commission, so it cannot be applied exactly once. The alternative, adding strategy and symbol to `order_status`, is a smaller change but keeps both weaknesses.
- Strategy, symbol and action come from `order_audit`, by `perm_id`, then by `order_id` with our client ID. `exec_details` gains a `client_id` field so another client's order cannot match. Unknown executions are left to the position monitor.
- `strategy_trades` gains a unique `exec_id`. The trade and position rows are written in one transaction, then the ledger is updated. A duplicate changes neither.
- IBKR sends a corrected execution with the same ID apart from the digits after the last full stop. Corrections are not applied automatically: they are logged CRITICAL with a `risk_events` row.
- Realised P&L always comes from the ledger's own FIFO calculation. Unset or non-finite commissions are ignored.
- `on_order_status()` keeps its interface. Its fill code moves to a shared helper, so events that already carry a strategy (dry run and existing tests) behave as before.
- Request IDs start at 1,000,000,000. An error below that is an order error if `order_audit` has the ID. The order ID dispenser refuses to reach that number.

Reconciliation calls the same `apply_execution()`. It applies executions before comparing positions, including those on orders still open. Broker events are ordered, so an execution queued before `position_end` is applied before the comparison and a later one after it.

### 4.3 Instruments

```yaml
execution:
  strategies: [my_strategy]
  instruments:
    my_strategy: {symbol: AAPL, primary_exchange: NASDAQ}   # exchange SMART and currency USD by default
```

A config map suits a strategy that is one set of rules run on a chosen symbol, and keeps strategies free of broker types. The alternative, a `contract` property on each strategy, fixes the symbol in code.

`src/execution/orchestration/instruments.py` (new) resolves each entry with `reqContractDetails` and returns:

```python
@dataclass(frozen=True)
class Instrument:
    model: EquityContract        # for submit_signal
    ib_contract: object          # ibapi Contract with conId, for history
    trading_hours: str           # liquidHours from IBKR
    time_zone: str
```

`_ActiveStrategy` holds the `Instrument`. `EquityContract` gains an optional `primary_exchange`, written to ibapi's `primaryExchange`. The universe scheduler passes the model instead of an ibapi contract.

The entry also takes `schedule: daily` (default) or `weekly`. For R6, each fetch registers its own gateway consumer named after its request ID and removes it when done. No new routing layer is needed.

### 4.4 Position changes (`ExecutionManager.submit_signal`)

A lock per strategy and symbol covers the whole change.

| Held and target | Kind | Action |
|---|---|---|
| Flat, then a position | open | Bracket order through all gates |
| Same side, larger | add | Bracket order for the increase |
| Same side, smaller | reduce | Exit procedure, then restore stop and target for the rest |
| Zero | close | Exit procedure |
| Other side | reverse | Exit procedure, wait for the fill, then open |

**At the open.** For a run before the open the same procedure applies, with these differences:

- **Entries with the strategy's own price** are limit orders for the day (`LMT`, `tif=DAY`), sent before the open. They fill at the open if the opening price is as good or better, otherwise at their price if the market reaches it that day. This matches the `LIMIT` fill model in the portfolio simulator.
- **Entries without a price** are limit orders for the opening auction (`LMT`, `tif=OPG`) at the last close plus or minus `entry_collar_pct`. They fill at the opening price if it is inside the limit.
- The stop and target must lie on either side of the entry price, not the last close.
- `PortfolioTarget` gains an optional `limit_prices: dict[str, float]`, so universe strategies can give entry prices too. Buy-stop entries come next as their own feature (roadmap 9.10). The entry order type is decided in one function, so they can be added there.
- Exits are market orders for the auction (`MKT`, `tif=OPG`), so a large gap cannot trap a position. The rule against plain market orders covers emergencies only. Nothing is sent or cancelled in the last 5 minutes before the open, because exchanges stop taking changes for the auction.
- The stop and target are cancelled before the auction. They cannot trigger before 09:30, so the position loses no protection. If the exit has not filled by 09:35 it becomes a normal exit, below.
- An entry that has to wait for a sell (reversals, and universe buys short of capital) is a day limit order with the same collar, sent as soon as the sell fills.
- Stops and targets stay attached to the entry. If paper TWS refuses that with an opening order, they are sent on the first fill, by the routine that restores them (R11).

**Exit procedure** (`_exit_position`), shared by strategies, operator commands and universe sells:

1. Cancel working orders for the strategy and symbol. Wait up to 5 s for confirmation.
2. Read the position again, because a stop may have filled meanwhile. Stop if it is flat.
3. Send a limit order 1% beyond the latest price.
4. If unfilled after 10 s, cancel and resend at a fresh price, three attempts in total.
5. In a `finally` block, restore the stop and target for whatever remains (R11), as a one-cancels-other pair. Prices come from the signal if valid for that side, otherwise from the cancelled orders.

The position has no stop between steps 1 and 5, normally for a few seconds. Leaving the stop working instead could sell the position twice, which is worse. A crash inside that gap is covered by R26.

Working entries are read from `order_audit`, so there is no second record to keep in step. In dry run nothing reaches the broker: cancels are confirmed at once and fills are simulated as today, through the same position change code.

### 4.5 Prices and equity

`src/execution/orders/prices.py` (new) has `PriceBook`, which implements the existing `SymbolPriceProvider`:

- Held positions: the broker's own mark from `reqAccountUpdates` (`updatePortfolio`), which needs no feed. It refreshes about every three minutes, and may itself be delayed without a subscription. That is enough for daily strategies, whose stops sit at the broker. `reqPnLSingle` is faster but needs one subscription per holding.
- Otherwise: the last daily close.

The gateway gains `request_account_updates()` and `portfolio_update` and `account_value` events. The broker's net liquidation is logged beside Atlas's own equity as a cross-check and does not drive any decision, because deposits or manual trades would distort it.

`TickBasedEquityProvider.get_equity()` marks the ledger, then applies the R24 formula. Loading saved positions also restores realised P&L on flat rows; its return value still counts open positions only. `KillSwitchMonitor` passes each valid equity to the allocator.

### 4.6 Risk gate

- `RiskGate` gains `equity_provider: Callable[[], Decimal | None]`, `halt_checker: Callable[[], bool]` and the change kind. Missing equity rejects opening orders.
- The halt check sits beside Gate 1. Gate numbers do not change.
- The hours checker reads today's `liquidHours`, refreshed each morning, and keeps only the part between 09:30 and 16:00. TWS also lists overnight sessions there: on 29 December 2026 SPY showed one for the evening of 31 December and one spanning 3 to 4 January. A day with no regular part is a holiday. SPY's hours give the market calendar, and SPY's past sessions (`whatToShow="SCHEDULE"`) give the date of the last completed session. (Changed while building: the plan was SPY's last daily bar, but if IBKR were late with that bar, every strategy would have run on an old close without noticing.) No calendar library is needed.
- Gate 8 for entries sent before the open limits only how much worse than the last close the price may be: at most `entry_collar_pct` above it for a buy, or below it for a sell. A better price is allowed at any distance, because it cannot overpay. Other orders keep `price_cap_pct`. The reasons are in `docs/design-notes.md` #30.

### 4.7 Emergency order type

Test both on paper TWS during US hours before choosing: `MKT PRT`, and a limit 1% through the latest price. The rules allow both and forbid plain `MKT`. I expect to recommend the limit, because its behaviour for stocks is documented. If no price is known, use the average entry price as today.

Built with the limit. Tested on paper TWS on 29 December 2026: IBKR refuses `MKT PRT` for stocks (error 387, `Unsupported order type for this exchange and security type.`), so the old liquidation would have closed nothing. A limit 1% below the market filled in under a second, and changing a working order's limit with the same order ID filled it once.

Added while building:

- The latest price can be 15 minutes old without a paid subscription, so 1% may miss in a fast market, and the stops are already cancelled by then. The limit of the same order therefore widens every 5 seconds: 1%, 3%, 5% (`risk.liquidation_limit_steps_pct`). `[1.0]` keeps the old behaviour. While the market is closed the order starts at the last step.
- The kill switch waits up to 2 seconds for the cancels to be confirmed, so a stop that just filled is not sold twice. It waits for the liquidation fills before it exits, so they reach the ledger.
- The lockfile is created before the liquidation, not after it.
- An event set by other code now runs the full protocol. Before, the process stopped without closing anything.
- An error while checking the loss limits no longer ends the monitoring.

### 4.8 Database changes

`live_state.sqlite`, version 1 to 2:

- `strategy_trades.exec_id TEXT`, with a unique index where not null.
- `session_state`: `daily_halt_date`, `daily_session_start_equity`.
- Clear the stored equity peak once, with a WARNING log. It was calculated with the wrong formula (F15) and could cause a false liquidation.

`audit.sqlite` is unchanged. `get_cancellable_order_ids()` and `monitor_query_order_audit()` read from it, and treat `parent_id` 0 and null alike. The migration copies the database file first.

### 4.9 New config

| Key | Default | Meaning |
|---|---|---|
| `execution.instruments` | `{}` | Strategy to instrument |
| `execution.daily_wake_time_et` | `09:00` (was `15:30`) | Now used by single-symbol strategies too |
| `execution.order_submission_deadline_et` | `09:20` (was `15:55`) | Must be after the wake time and no later than `09:25` |
| `risk.entry_collar_pct` | `2.0` | Furthest an opening entry may fill from the last close |
| `risk.liquidation_limit_steps_pct` | `[1.0, 3.0, 5.0]` | How far through the latest price the kill switch sells, widened every 5 seconds until filled |

Timeouts in this spec are constants in `src/core/const.py`.

## 5. Connections

| Producer | Consumer | Data | Called from |
|---|---|---|---|
| Gateway `exec_details`, `commission_report` | `BrokerEventProcessor`, then `apply_execution` | `ExecDetailsEvent`; shares and price become `Decimal` | processor task in `live.py` |
| Gateway `order_status`, `error` | same, then `on_order_status`, `on_error` | existing event models | same |
| Gateway `portfolio_update`, last daily close | `PriceBook` | price as `Decimal`, UTC time | task in `live.py` |
| `PriceBook` | equity provider, exit procedure, emergency orders | `Decimal` or `None` | direct |
| Equity provider | `KillSwitchMonitor`, `CapitalAllocator`, `RiskGate` | `Decimal` USD | monitor loop, every 10 s |
| `DailyCircuitBreaker.is_halted` | `RiskGate` | `bool` | `submit_signal` |
| Instrument resolver | dispatcher, hours checker | `Instrument` | `_activate_single_strategy` |
| `apply_execution` | ledger, `strategy_trades`, `strategy_positions`, strategy `on_fill` | signed `Decimal` quantity | processor and reconciler |

## 6. Safety

- No existing gate is removed. Exits skip the size, concentration and capital gates because those exist to limit risk, and exits lower it.
- Every order, including restored stops and exits, is written to `order_audit` before it is sent, and is blocked by the kill switch.
- Money stays `Decimal`. New timestamps are UTC.
- `src/backtest` is untouched.
- Rule changes Adam approved: the Gate 6 formula, the exit exemptions, and "ledger updates only from `orderStatus`" becoming "only from `execDetails`", and daily runs moving from 15:50 to before the open. Gate 8 uses the wider collar for opening entries only. `.claude/rules/` is updated in the same commits.
- Existing tests expected to change because they assert the old behaviour: Gate 6 formula, equity including position value, and `test_phase5_live.py` creating its own `order_audit` table. Each will be listed with its reason. No other test will be altered to pass.

## 7. Tests

**Simulated broker** (`tests/e2e/`, new). A fake replaces only the ibapi `EClient` calls, so all Atlas code runs, including `live._run_gateway`. It holds orders, brackets, positions and executions, and can delay, reject, partly fill, repeat or drop events, disconnect, and survive an Atlas restart. Databases, logs and the lockfile folder are temporary.

| # | Scenario | Proves |
|---|---|---|
| E1 | Start, last close, signal, opening order with bracket, fill, target hit, shutdown | R1, R5, R8, R9, R22, R29, R31 |
| E2 | Restart with an open position and earlier gains | R24, R25, R26 |
| E3 | Crash after a partial fill, rest fills while down, restart | R22, R26 |
| E4 | Close, reduce and reverse, with a stop filling during the cancel | R10, R11, R12 |
| E5 | Entry misses the open, next day's run, then target changes | R13, R34 |
| E6 | Universe rebalance from holdings, fully invested | R14, R17, R19 |
| E7 | Loss reaches the daily limit, then restart | R21, R27 |
| E8 | Loss reaches the kill switch: cancel, liquidate, lockfile, exit | R4, R28 |
| E9 | Disconnect with a missed fill, reconnect; then a fatal disconnect | R4, R26 |
| E10 | Repeated events, `order_status` missing, broker rejection | R22, R23 |
| E11 | Two daily strategies fetching at once; an intraday strategy refused | R6, R7 |
| E12 | Operator flatten and reduce through the API; outside regular hours | R10, R18, R20 |
| E13 | Late bar, holiday, Monday holiday for a weekly strategy, clock change, start at 09:10, start at 09:30 | R29 to R33 |

The harness controls the clock, so a trading day runs in seconds.

After every scenario the harness checks that the Atlas ledger equals the fake broker's positions and that no working order could open an unwanted position.

**Unit and property tests:** execution replay in any order with repeats gives one ledger; the position change table; each gate with each kind; hours parsing including half days; the migration from a version 1 file.

**Paper TWS** (`requires_tws`, US hours, one file at a time): L1 one-share round trip through `live.py`; L2 restart with a position; L3 emergency order types, then kill switch liquidation; L4 a two-stock universe rebalance; L5 the four placeholder position monitor tests; L6 opening auction entries and exits, and whether a stop and target may be attached to one; L7 when the day's own bar becomes final after the close. L6 needs a market open, so one attempt a day.

## 8. Tasks

All are `[opus]`, because all of them can change what is traded. Each task writes its scenario first, sees it fail for the expected reason, then fixes the code, and ends with its tests and the offline suite passing. Until task 9 the harness hands the test strategy its instrument; from then on it comes from config.

- [x] 1. `[opus]` Simulated broker, with tests of its own. `tests/e2e/`
- [x] 2. `[opus]` Startup order, shared kill event, fatal disconnect, dispatcher watch. R1 to R4. `live.py`, `gateway.py`
- [x] 3. `[opus]` Audit database queries, migration, request ID range. R27. `state.py`, `request_ids.py`, `order_ids.py`
- [x] 4. `[opus]` Broker event processor and `apply_execution`. R22, R23. E10
- [x] 5. `[opus]` Prices and equity, allocator feed. R24, R25. `prices.py`, `risk.py`, `gateway.py`
- [x] 6. `[opus]` Risk gate: Gate 6, exits, working entries, hours, daily halt. R17 to R21. E7. The hours check is connected in task 9, which reads the hours from IBKR
- [x] 7. `[opus]` Position changes and exit procedure, operator commands. R8 to R13, R15, R16. E4, E5, E12
- [x] 8. `[opus]` Reconciliation, reconnection and protection check. R26. E2, E3, E9
- [x] 9. `[opus]` Instruments, per-request replies, refusal of intraday strategies. R5 to R7, R36. E11. Also `live.py resume --strategy NAME`, because nothing could bring back a strategy that Atlas had paused
- [x] 10. `[opus]` Daily and weekly schedule, opening orders. R29 to R34. `dispatcher.py`, `execution.py`. E1, E13
- [x] 11. `[opus]` Universe schedule, targets, and sells before buys. R14. E6
- [x] 12. `[opus]` Kill switch liquidation with the proven order type. R28. E8
- [x] 13. `[opus]` Rules, roadmap and backlog updated. Full offline suite, then the `review-feature` skill
- [x] 14. `[opus]` Paper TWS tests L1 to L7. L6 and L4 ran on 30 December 2026: the exit, the entries and the rebalance all filled in the opening auction

Orders stay impossible until task 9 supplies instruments, so the dangerous faults are fixed before anything can trade.

## 9. Choices

| # | Choice | Decision |
|---|---|---|
| A | Gate 6 formula, and exits skipping Gates 5, 6 and 7 | Approved: measure against account equity, and let exits through |
| B | Reversing | Approved: close, wait for the fill, then open |
| C | Where a strategy's symbol is set | Approved: in `config.yaml` |
| D | Market data | Adam's change: delayed data is fine for daily and weekly strategies. Intraday is deferred until there is a subscription |
| E | Products | Approved: US stocks and ETFs only for now |
| F | Entry order at the open | Approved: a limit 2% from the last close, as a setting. Exits use a market order at the open |

Checked on paper TWS on 29 December 2026, before the open and without a paid subscription: daily bars for AAPL, MSFT, JPM, KO, SPY and IWM download, including the previous day's close and 500 bars (two years) of history. IBKR warns (2188) that data is 15 minutes behind, which does not affect a completed day.

Adam allows the run either after the close or before the next open. This plan uses before the open: the closing bar is final, overnight splits are already in it, and no order has to survive the nightly TWS restart.

## 10. Risks

- The simulated broker reflects my understanding of TWS. The paper tests check it, chiefly: what happens to stop and target orders when an entry is partly filled and then cancelled, how fast cancels are confirmed, and emergency order types.
- The PC, TWS and Atlas must be running by 09:20 ET, normally 14:20 London, or that day's run is missed.
- Marks during the day may be 15 minutes old or more, so the daily breaker and kill switch react late. Stops at the broker do not depend on them.
- US exchanges set their own cutoffs for opening orders. 09:20 leaves a margin, and L6 checks how IBKR routes them.
- This touches most of `src/execution`. Working task by task with the end-to-end tests running from task 1 limits the chance of an unnoticed break.
