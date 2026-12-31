---
paths:
  - "live.py"
  - "src/execution/**"
  - "src/gateway/**"
  - "src/dashboard/**"
  - "src/notifications/**"
  - "config/**"
  - "tests/**/execution/**"
  - "tests/**/gateway/**"
---

# Execution & Risk — Order Lifecycle, Risk Gates, Kill Switch & Reconciliation

## 1. Order Sizing & Static Constraint Matrix

### Strategy-Owned Sizing
- Each strategy calculates its own `target_position_size` via dynamic volatility metrics (ATR, std dev). Execution manager does NOT auto-size.
- Stop-loss distances MUST be dynamic (volatility-based). NEVER hardcoded pip/point values.

### Pre-Trade Static Matrix (`risk` in the config and the portfolio file)
- Per-strategy per-instrument caps (`risk.strategy_limits`: `max_shares`, `max_notional_usd`, `max_contracts`) are planned; the config model does not have them yet.
- Global caps: `max_position_size`, `per_strategy_max_notional`, `concentration_limit_pct`. Amounts, equity and capital are in `risk.base_currency` (GBP); prices are converted at the rate of `LiveRates`. An entry is refused if that rate is older than four days.
- Loaded at startup, treated as immutable. IF a weight or limit changed for a strategy that was not paused, THEN the next start pauses it, with an alert (`state/changed_terms.py`).
- Strategies that share a limit send their morning orders in the order of the portfolio file, single-symbol and universe strategies alike (`orchestration/turns.py`). The strategy backtest does the same. A refusal by a shared limit names the strategies that use it up.

### Truncation Behavior
- If `requested_qty > max_allowed_qty` → truncate to ceiling + log `[ORDER.MGMT] WARNING`.
- Track cumulative open position per strategy+symbol — prevent bypass via split orders.
- Validate against BOTH per-strategy-per-instrument AND global limits. Most restrictive wins.

---

## 2. Strategy Isolation & Recovery

### Isolation Triggers
- Local risk threshold breach | Computation budget violation (3 consecutive) | 5 consecutive data exceptions | Unhandled exception in `generate_signals()`.

### Isolation Protocol (atomic sequence)
1. **Pause** → state = `isolated`. No new signals.
2. **Cancel** → `cancelOrder()` for the strategy's entry orders. Stops and targets stay: a position never goes without its stop, also while its strategy is isolated.
3. **Remove** → Unsubscribe strategy queue from dispatcher.
4. **Log** → `[STRATEGY.EXEC] CRITICAL` with reason, positions.
5. **Notify** → HIGH-priority alert.

### Recovery
1. Wait cooldown (60s default).
2. Flush data queue + bar cache.
3. Rebuild warmup from live cache (NOT `reqHistoricalData`).
4. Run determinism check on refreshed data.
5. Pass → `active`. Fail → `disabled` (operator required).

Not built: Atlas never starts a stopped strategy by itself. The operator does, with `python live.py resume --strategy NAME` or from the dashboard. If `live.py` runs, the strategy is built anew from its release and acts at its next run.

### Rules
- NEVER halt entire process for single strategy failure. Surgical isolation only.
- Other strategies continue unaffected.
- 3rd isolation in same session → auto-transition to `disabled`.
- Isolated strategy positions remain tracked in virtual ledger + risk-monitored.
- A restart activates only new strategies, strategies that a normal shutdown paused, and strategies that a crash left active. Any other paused strategy only closes, and an isolated one stays stopped, until the operator resumes it. A disabled one also needs the confirmation that the cause is solved (`--cause-solved`).
- A shutdown pauses active strategies only. One that is isolated or disabled stays so.
- The operator's pause withdraws working entries under the lock of each symbol, and waits until an order just being sent has been sent. What could not be withdrawn is withdrawn at the next connection or start.
- A strategy is removed only when it holds nothing and has no working orders.

---

## 3. Account-Level Circuit Breakers & Kill Switch

### Dual Drawdown Layers

| Layer | Reference | Scope | Trigger |
|-------|-----------|-------|---------|
| Daily Circuit Breaker | Session-start equity | Intraday loss | Halts all trading for the day |
| Global Kill Switch (KS-04) | Lifetime high-water mark | Multi-day preservation | Full liquidation + terminate |

- ALL PnL summation and threshold comparisons use `decimal.Decimal`, in `risk.base_currency`, with open positions at today's rate. A move of the exchange rate alone can trigger either breaker.
- Recalculate on every fill + periodic timer (10s default) using latest mark-to-market.

### Kill Switch Mechanisms

| Mechanism | Platform | Latency |
|-----------|----------|---------|
| Named Pipe / Unix Socket | Windows/Linux | Sub-ms |
| Filesystem lockfile `data/KILLSWITCH_{MODE}` | All | ≤1s (polled) |

Where `{MODE}` is `LIVE`, `PAPER`, or `DRY_RUN` matching `config.yaml → ibkr.trading_mode.upper()`. See `architecture.md` §1 for process isolation.

Only the lockfile is built today. The pipe and socket triggers are still planned.

The button of the dashboard creates the lockfile and nothing else, so it needs neither the API nor a database. After the protocol `live.py` ends. Only Adam deletes the file.

**Restart:** `live.py --wait-for-previous SECONDS` waits until the process before it has ended, then loads the config again and starts as usual, reconciliation included. The dashboard uses it to apply changes of the portfolio.

### Atomic Liquidation Protocol (on trigger from ANY source)
1. Set `kill_switch_active` flag and create the lockfile. All signal processing halts, and a crash from here on cannot restart trading.
2. `reqGlobalCancel()` — cancel ALL working orders.
3. Submit emergency liquidation for every open position and follow it until filled (see §5).
4. Persist final state to `audit.sqlite` + `logs/incidents/`.
5. CRITICAL Telegram alert with full position summary.
6. `sys.exit(1)`. Lockfile remains — prevents auto-restart.

Without a connection to TWS, steps 2 and 3 are skipped, so nothing is liquidated: the stops and targets keep working at the broker, and the operator closes the positions in TWS.

### Rules
- Monitor BOTH mechanisms concurrently as independent asyncio tasks.
- No order submission after kill switch flag set (even for arriving fills).
- Operator must manually delete lockfile to re-enable.
- Send every liquidation order within 5 seconds. If any step hangs, proceed regardless. Following the orders until they fill may take longer (`_LIQUIDATION_TIMEOUT_SECONDS`).
- Any code that sets the kill switch event gets the full protocol: `KillSwitchMonitor` waits for the event too.
- Gap scenario (KS-05): first tick already breaches threshold → immediate flatten, no grace.

### Dry Run Mode
- In `dry_run`, the daily breaker and kill switch thresholds are monitored but not enforced: a breach is logged and stored as a `dry_run_would_trigger` risk event, with no halt and no liquidation.
- Orders pass the risk gates and are logged, but order-changing gateway calls are blocked.
- A stop entry waits as `DRY_RUN_WAITING`. The next morning run fills or expires it by that day's bar, with the rule of the backtests (`src/core/entry_fills.py`).

---

## 4. Signal Freshness & No-Fly Zones

### Timeframe-Proportional Signal Freshness Windows

| Timeframe | Freshness Window (after bar close) |
|-----------|-----------------------------------|
| 1-min | 15 seconds |
| 5-min | 30 seconds |
| 15-min | 90 seconds |
| 1-hour | 5 minutes |
| 4-hour | 10 minutes |
| Daily | N/A (scheduled wake — always fresh) |

- Timestamp every signal at `generate_signals()` return.
- Compare `current_time - bar_close_time` against window. Expired → discard permanently.
- NEVER queue expired signals. Once dead, permanently dead.

### No-Fly Zones

| Zone | Time (US/Eastern, for intraday strategies) | Default | Blocked |
|------|-------------------|---------|---------|
| Session Open | 09:30–09:35 | OFF | None (configurable) |
| Session Close | 15:55–16:00 | ON | 1-min through 4-hour entries |

- Daily and weekly strategies are exempt: they run before the open.
- Intraday strategies are deferred until a real-time data subscription exists. The dispatcher refuses to activate them (`_INTRADAY_ENABLED`).
- Exit orders (stops, take-profits) always permitted through no-fly zones.
- Convert boundaries to UTC internally.

### Universe Strategy Scheduling (Phase 8)
- Universe strategies run on the same mornings and times as daily strategies (`data-pipeline.md` §15), daily, weekly or monthly. There is one `UniverseRebalanceScheduler` for each market in use.
- `generate_portfolio()` gets bars up to the last completed session. Share targets use those closes and the equity of that moment.
- Missing daily bars are downloaded before the run. A symbol without the last close is neither bought nor sold that day. Below `execution.min_fresh_data_pct` complete symbols (default 90%) there is no rebalance (CRITICAL).
- A held symbol that is no longer in the target is sold.
- Each order carries the wanted position in shares, not the difference. Repeating a rebalance therefore changes nothing.
- Sells go first. Buys that fit the free capital go into the same auction. The others wait until the sells have filled, then follow at once as `DAY` limits priced from the last close, shrunk to the capital that is really there.
- A strategy that is paused or a process that stops before those buys does not send them (WARNING with the symbols).
- Session-close no-fly zone: universe strategy rebalance orders EXEMPT (same as Daily strategies).
- No live market data feed required: the bars come from ParquetStore and historical requests.

### Price Cap Guard (entries only)
- Entry limit orders must be within a configurable threshold of current market (ask for BUY, bid for SELL). Default: 0.5% (`config.yaml → risk.price_cap_pct`, range 0.1–5.0%).
- Orders sent before the open have their own cap: the price may be at most `risk.entry_collar_pct` (default 2%) worse than the last close, and any amount better (`docs/design-notes.md` #30).
- An entry that waits for a level (`metadata.entry_stop_price`) is checked against that level instead: its limit may be at most `risk.entry_stop_limit_pct` (default 2%) worse. How far the level is from the last close does not matter.
- `risk.entry_stop_limit_pct: null` switches that check off, and an entry without its own limit then buys at any price beyond its level. Adam chose to allow this. Atlas warns at startup, and for each fill above the reserve (`risk.plain_stop_reserve_pct`).
- Exempt: stop-loss, take-profit, market orders.
- Refresh quote immediately before check.

---

## 5. Bracket Enforcement & Emergency Orders

### Mandatory Brackets
- EVERY entry order MUST attach stop-loss AND take-profit brackets.
- Bracket distances calculated dynamically (ATR/volatility). NEVER hardcoded.
- `transmit=False` on parent + first child, `transmit=True` on last child (atomic submission).
- Children linked via `parentId`.
- Bracket children ALWAYS `tif="GTC"` regardless of parent policy (survive overnight).
- NEVER modify bracket prices without cancel + resubmit of entire group.

### Position Changes (`src/execution/orders/position_changes.py`)
- The ledger decides whether a wanted position means open, add, reduce, close or reverse. Callers do not.
- Quantities are whole shares, rounded down. Every order price goes through `ExecutionManager.round_price()`, which knows the steps of the listing. Never round to cents.
- Signal 0 means "no change". A strategy closes with signal 1 or -1 and size 0.
- While an entry works, the same target sends nothing. A different target cancels the entry first.
- Exit procedure: check the risk gate, cancel every order working on the position, wait up to 5 s for confirmation, read the position again, then send one limit order 1% through the latest price and no larger than the position. Retry unfilled exits three times in total.
- NEVER send an exit while a stop or target may still be working: both could fill.
- Whatever remains gets its stop and target back, as a pair in which a fill of one reduces the other. In `order_audit` they carry the entry's ID as `parent_id`.
- Every order that makes a position smaller is saved with `exit_reason` before it is sent, and its trade gets the same: `stop_loss`, `take_profit`, `signal`, `target_weight`, `reversal`, `kill_switch`, `operator`, or the text of the strategy's closing rule. An entry has none.
- A closing rule closes through `close_position()`, with a market order for the next open.
- A reversal closes first. The other side opens only after the close has filled, and passes every gate.
- After the kill switch fires, an exit under way stops at once and leaves the position to the liquidation.

### Drift Check (`src/execution/orchestration/drift_check.py`)
- Runs after each close, and once more before a morning run if the last session is missing. It places no orders and closes nothing.
- It may only halve new positions and pause a strategy, and only with `drift_action: automatic` in the portfolio file. Otherwise it asks.
- Half size is applied in `PositionChanger` alone, before the risk gate. A position keeps its share until it is closed (`src/core/position_sizes.py`, which the daily comparison with the backtest uses too). Strategies are told the full size as their position. Never halve anywhere else, or it is halved twice.
- A fault in the check never stops trading: it is logged, and reported as `limits_unchecked`.
- Its pause has a reason that begins with `DRIFT_PAUSE`. Resuming after it starts the measuring anew.

### Bracket Exemption — Universe/Factor Strategies (Phase 8)
- Orders submitted by `BaseUniverseStrategy` execution path are EXEMPT from mandatory bracket attachment.
- Universe strategies manage risk at the portfolio level (weight limits, sector caps, account drawdown) — not per-trade SL/TP.
- The execution layer MUST determine bracket policy based on strategy type: `BaseStrategy` → brackets mandatory, `BaseUniverseStrategy` → brackets exempted.
- Universe strategy orders never persist overnight: they are good for the opening auction or the day, as described below.
- Kill switch and account-level circuit breakers still apply universally to both strategy types.

### Orders Before the Open (daily, weekly and universe strategies)

The market of the symbol decides (`src/core/markets.py`).

| | US | London |
|---|---|---|
| Entry with the strategy's own price (`metadata.limit_price`) | `LMT`, `DAY` | `LMT`, `DAY` |
| Entry without one: last close plus or minus `risk.entry_collar_pct` | `LMT`, `OPG`: lapses if the auction does not fill it | `LMT`, `DAY`: IBKR offers no `OPG` there |
| Entry that waits for a level (`metadata.entry_stop_price`) | `STP LMT`, `DAY`; `STP`, `DAY` without any limit | the same |
| Exit | `MKT`, `OPG` | `MKT`, `DAY`: paper accounts refuse `AUC` |

- `entry_price()` and `_entry_tif()` in `execution.py` decide entries, and nothing else does. Every entry of a `1 day` strategy is good for one day, whatever the lifecycle policy.
- An exit has no price, so a gap cannot trap the position. The stop and target are cancelled first; they cannot trigger before the open. An exit that has not filled 5 minutes after the open becomes a normal exit.
- A stop entry that does not trigger ends with the day, is saved as `not_triggered`, and is no failure. It is an entry everywhere: the kill switch and the daily halt cancel it, a shutdown only with `shutdown.leave_orders_on_exchange: false` (the default leaves it working until the close), and it never counts as a stop-loss (that is a `STP` with a `parent_id`).
- A weekly strategy's stop entry is sent again each morning by asking the strategy again on the bars of the weekly run, until any of it fills, the strategy holds a position, or the next weekly run (`DailyRunner._to_send_again()`).
- A reversal closes at the open. The new side follows after that fill as a `DAY` limit, still priced from the last close.
- In the last 5 minutes before the open nothing is sent or cancelled (`too_close_to_the_open`).
- London entries filled at the open on paper TWS on 31 December 2026. The exit has run against the simulated broker only (`docs/ibkr-market-data.md`).

### Emergency Liquidation — Tiered Slippage Collar
1. **Aggressive limit** for stocks: 1% through the latest price, or through the average entry price if no price is known. IBKR refuses `MKT PRT` for stocks (error 387, tested on paper TWS).
2. While it does not fill, the limit of the same order moves every 5 seconds through `risk.liquidation_limit_steps_pct` (default 1%, 3%, 5%). A wide limit still fills at the market price. The reasons are in `docs/design-notes.md` #31.
3. While the market is closed nobody moves the limit, so the order starts at the last step, good till cancelled.
- NEVER submit raw uncollared `MKT` orders for emergencies.
- Cancel all working orders BEFORE submitting liquidation orders, and wait up to 2 seconds for the cancels, so that a stop that just filled is not sold twice.
- Orders that have not filled at the end keep working at the broker. The log names the open positions.
- Log every emergency order at CRITICAL with collar price and order type.

---

## 6. Order ID Allocation — Write-Ahead Guarantee

### OrderIdDispenser
- Seeded from ibapi's `nextValidId()` callback on connection.
- Sole source of order IDs. No strategy/module may generate its own.
- `threading.Lock` for atomic counter (acceptable per `docs/design-notes.md` #13).
- On startup: `max(persisted_last_id + 1, nextValidId_from_TWS)`.
- Allocate 3 consecutive IDs for bracket orders (parent + TP + SL) atomically.
- NEVER reuse or recycle IDs.

### Write-Ahead Sequence
1. `order_id = OrderIdDispenser.allocate()`
2. `INSERT INTO order_audit ... status='PENDING_SUBMIT'` — **COMMIT TO DISK**
3. `client.placeOrder(order_id, contract, order)`
4. Await `orderStatus()` callback → UPDATE status + `perm_id`

- If crash between step 2 and 3: ID burned (safe). No orphan order on exchange.
- Synchronous SQLite commit before network transmission. No buffering.

---

## 7. Configurable Order Lifecycle — 3-Policy TIF Model

| Policy | TIF | Engine Behavior | Auto-Cancel |
|--------|-----|-----------------|-------------|
| `market_close` (default) | `DAY` | Trust exchange clearing. No engine intervention intraday. | NO |
| `indefinite` | `GTC` | Until filled, manual revoke, or risk event. | NO |
| `time_bound` | `DAY` | Engine cancels after strategy-defined `expiry_seconds`. | YES (after duration) |

- Read from `config.yaml → execution.lifecycle_policy`.
- Expiry monitor ONLY for `time_bound` policy.
- NEVER auto-cancel under `market_close` or `indefinite`.
- NEVER extend/reset expiry timer on partial fills.
- Cancel expiry monitor immediately on full fill (`remaining == 0`).

### Partial Fill Handling
- Update virtual ledger for filled portion only (confirmed via `execDetails`).
- Log unfilled remainder at WARNING.
- Deliver partial fill to strategy via `on_fill()` with `remaining_qty > 0`.

---

## 8. Boot Reconciliation — Order-Specific (PermId Mapping)

### Sequence (BEFORE position reconciliation)
1. Connect. The gateway compares the account TWS is logged in to with the trading mode: `paper` needs paper accounts (`DU`, `DF`), `live` needs others. IF they do not fit, or TWS names no account, THEN Atlas stops before anything is sent. The same check runs on every reconnection. The port alone proves nothing.
   Then receive `nextValidId()` → seed OrderIdDispenser.
2. `reqAllOpenOrders()` → wait for `openOrderEnd()`, then until every event received is in `order_audit`.
3. Only now burn orders that have no `PermId`: they never reached IBKR.
4. Match working rows of `order_audit` by `PermId`. Log an unknown order at the broker as a warning and leave it alone.
5. `reqExecutions()`, always, without a time filter. Apply every execution that is not in the ledger yet. IBKR reports only today's.
6. Mark orders that are gone and did not fill as `CANCELLED`.
7. After positions are reconciled, check stops and targets (below).

### After a lost connection
Repeat steps 2 and 4 to 7, positions included, after every reconnection, and after codes 1101 and 1102 (TWS regained its own link to IBKR). If the daily halt is active, cancel entries again.

### Stops and targets
- Every single-symbol position SHALL have stops and targets for exactly its size. This is checked after startup, after a reconnection, and after a position changed outside Atlas.
- Stops for more than the position, and exits left over from a crash, are cancelled and replaced. The prices come from the newest stop and target on record.
- IF the prices are not known, or the orders cannot be placed, THEN the strategy is paused and a CRITICAL is logged.
- A position whose entry is still working is left alone unless a stop is missing.

### The position monitor
It compares positions every 30 seconds and after each reconnection. A difference counts only if it is the same after all executions of the day were applied and the positions were read again two seconds later. What happens then is in `contracts.md` (reconciliation), the same as at a start. No order starts in the symbol meanwhile.

After a difference: withdraw entries of the paused strategies, repair stops and targets, alert. Three failed checks in a row raise an alert, and Atlas goes on trying.

- Block ALL new submissions until reconciliation passes.
- Handle case where local records exist for orders filled/cancelled during downtime → update local status.
- NEVER allow new orders while reconciliation in progress.

---

## 9. Risk Gate Decision Matrix — 10 Sequential Gates

Every order passes through in strict order. First failure = immediate reject (no subsequent gates evaluated).

| Gate | Check | On Fail |
|------|-------|---------|
| 1 | Kill switch active? (REJECT ALL) Daily loss limit reached, strategy not `active`, or its release changed? (these reject opening and adding only) | REJECT |
| 2 | Within the regular hours of the symbol's market, as reported by IBKR? Unknown hours count as closed. Orders for today's open are allowed before it on a trading day | REJECT |
| 3 | No-fly zone? (blocked timeframe in window) | REJECT |
| 4 | Signal fresh? (within timeframe's window) | REJECT |
| 5 | Static size cap? (per-strategy per-instrument) | TRUNCATE + WARNING |
| 6 | A second symbol of a `group` that is held or has a working entry? Portfolio concentration: the symbol's positions, working entries and this order against account equity (30%), unknown equity rejects. Then `risk.max_currency_exposure_pct`, if set (off by default) | REJECT |
| 7 | Capital reservation? (sufficient allocated capital, counting working entries as used) | REJECT |
| 8 | Price cap? Entry limit within `price_cap_pct` (0.5%) of market. Orders for the open: at most `entry_collar_pct` (2%) worse than the last close, any better price allowed. Stop entries: at most `entry_stop_limit_pct` (2%) worse than their level | REJECT |
| 9 | Bracket attached? (SL+TP in metadata) | REJECT |
| 10 | Rate limiter? (token bucket has capacity) | QUEUE (wait, don't reject) |

- Beside Gate 1, an entry is also refused if the exchange rate is older than four days (`exchange_rate_too_old`), or if IBKR's price steps of the symbol are unknown (`price_steps_unknown`).
- Gates 5 to 7 and the currency limit compare amounts in the base currency. Gate 8 compares prices as quoted.
- Gates 5 to 7 count a stop entry with the most it can cost: its limit, or its level plus `plain_stop_reserve_pct` without one. A short sale counts with its level.
- Gate 5 is the ONLY gate that truncates rather than rejects.
- Gate 10 is the ONLY gate that queues rather than rejects.
- Log every rejection with gate number, reason, strategy, symbol.
- Orders that only reduce or close a position skip the daily halt, the check of the release and Gates 3, 5, 6, 7, 8 and 9, because those limit new risk. They still pass Gates 1, 2, 4 and 10.
- The day of the daily loss limit begins at the open of the market that opens first, among those in use at the start of the process. The halt lasts for the rest of that day there and survives a restart. The loss is measured from the first equity check after that open.

### Universe Strategy Gate Modifications (Phase 8)
- Gate 3 (No-fly zone): Universe strategies use scheduled rebalance times — no-fly zone applies to the rebalance window, not per-bar.
- Gate 4 (Signal freshness): SKIPPED for universe strategies. Rebalance signals are generated at wake time and executed immediately.
- Gate 5 (Static size cap): Applies per-instrument within the universe portfolio (max position weight).
- Gate 6 (Portfolio concentration): Applies — universe strategies must respect the 30% single-name cap.
- Gate 8 (Price cap): Applies — as in the table above.
- Gate 9 (Bracket attached): SKIPPED for universe strategies (bracket exemption per §5 above).
- Gates 1, 2, 7, 10: Apply unchanged to universe strategy orders.

---

## 10. Order State Synchronization

- Broker is absolute source of truth for all order lifecycle states.
- NEVER update virtual ledger based on submission. Only `execDetails` changes it, exactly once per execution ID, because IBKR does not guarantee an `orderStatus` for every change.
- `orderStatus` and errors update only the order's row in `order_audit`.
- An order is done when it is no longer working AND its executions are in the ledger.
- Track by `PermId` (persistent), NOT `OrderId` (session-scoped). All internal refs use PermId post-acknowledgement.
- Reconcile order states on every reconnection (§8).
- Strategies see only confirmed positions (from fills) via virtual ledger — no "pending" peek.

### Order Lifecycle State Machine
```
submitted → acknowledged → [partial_fill]* → filled
                        → cancelled
                        → rejected (immediate, never auto-retried)
```

---

## 11. Multi-Channel Rejection Auditing

### Order Audit Schema

```sql
CREATE TABLE IF NOT EXISTS order_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id INTEGER NOT NULL,
    perm_id INTEGER,
    strategy_name TEXT NOT NULL,
    symbol TEXT NOT NULL,
    action TEXT NOT NULL,
    order_type TEXT NOT NULL,
    quantity REAL NOT NULL,
    limit_price REAL,
    aux_price REAL,
    status TEXT NOT NULL,
    filled_qty REAL NOT NULL DEFAULT 0.0,
    remaining_qty REAL NOT NULL,
    avg_fill_price REAL,
    last_fill_price REAL,
    parent_id INTEGER,
    timeframe TEXT NOT NULL,
    error_code INTEGER,
    rejection_reason TEXT,
    created_at TEXT NOT NULL,
    submitted_at TEXT,
    last_updated_at TEXT NOT NULL,
    exit_reason TEXT,
    release_id TEXT,                 -- the tested form behind the order
    UNIQUE(order_id)
);
```

- Write on EVERY status transition. Initial `PENDING_SUBMIT` BEFORE `placeOrder()`.
- Update `perm_id` on first callback. Dual-channel: SQLite + JSON log on every event.
- Immediate synchronous commit. No buffering.

### Rejection Escalation

| Code | Name | Action | Alert |
|------|------|--------|-------|
| 110 | Price exceeds cap | Reject, warn strategy | YES |
| 201 | Order rejected | Mark REJECTED, notify | YES |
| 202 | Cancelled by broker | Update CANCELLED | YES (if unexpected) |
| 203 | Security unavailable | Mark untradeable, pause | YES |
| 399 | Order message error | Log, reject | YES |
| 404 | Shares not available for short | Reject short, skip | YES |
| 434 | Size exceeds max | Truncate, resubmit reduced | YES |
| 10147 | OrderId in use | HALT — dispenser failure | YES |

- An alert `order_refused` for every refused order (section 14).
- NEVER auto-retry rejected orders. Strategy receives notification, decides next cycle.
- Every rejection also logged to `risk_events` table.

---

## 12. RTH Enforcement & Broker Compliance

- If `allow_outside_rth = false` → reject ANY order outside Regular Trading Hours.
- `TradingHours` reads `ContractDetails.liquidHours` and keeps only the part inside the market's regular session, because TWS lists early and late trading there too. A symbol without hours of its own has those of its market's calendar symbol.
- If `allow_outside_rth = true` → set `order.outsideRth = True` on ibapi Order object.
- Convert all RTH boundaries to UTC for comparison.

---

## 13. Margin Monitoring (required, not yet built)

- Track IBKR-reported `ExcessLiquidity` in real-time.
- Below `risk.margin_excess_liquidity_floor` → alert (Telegram + dashboard) + begin orderly position reduction before broker liquidation.

---

## 14. Alerts (`src/notifications/`, Telegram)

### What is reported

- `AlertEvent` in `src/core/types.py` lists every event, and `src/core/alerts.py` has its title. Add a new event in both.
- Code that has the notifier calls `notify(severity, event, message, strategy)`, or awaits `send_alert()`. Other code marks the line that it logs anyway: `extra=_DOMAIN | alert("position_without_stop", strategy)`. Never both for one event.
- CRITICAL: trading halted, or money is at risk without Atlas acting. HIGH: something did not run or needs a look. INFO: summaries, and a connection that is back.
- An order that Atlas itself refuses goes into the summary, not into an alert. IBKR's refusals are alerts.
- The message is a sentence for the operator, with what happened and what to do, not the log line.

### Rules

- `notify()` returns at once. A thread of `TelegramNotifier` sends, so no order ever waits. A failed alert is logged and trading goes on.
- One message of an event goes at once. More of it within 60 seconds are sent together, never dropped. The events in `ALWAYS_SENT` go at once and cannot be switched off. `notifications.muted_events` names what is not sent.
- Without a network a message waits up to 12 hours, then says when the event happened.
- Plain text, no Markdown: it swallows the underscores in names.
- The token is in `.env` (`TELEGRAM_BOT_TOKEN`) and is part of Telegram's address. Never log an address or an `httpx` error with one.
- A lost connection is reported after 3 minutes, because TWS restarts every night, and its return only after that report.
- `Summaries` (`orchestration/summaries.py`) only reads. No fault in it may reach the TaskGroup of `live.py`.
- `live.py` cannot report its own death. The dashboard does (`src/dashboard/watcher.py`), from the line "The trading process ends" that every end must log.

---

## 15. Listings, Markets and Currencies

- A symbol in `execution.listings` has its exchange, currency, market, `exposure` and `group` there. Any other symbol is a US stock in USD. One ticker has one listing.
- Build contracts only with `ExecutionConfig.contract()` (`ExecutionManager.contract()`). A contract made from the ticker alone names a London fund that does not exist, and the order to close it fails.
- Hours, dates and times of a symbol come from `ExecutionConfig.market_of()`. Never assume New York. Facts about a market belong in `src/core/markets.py`, run times in `execution.markets`.
- Limits, equity, capital and sizes are in `risk.base_currency`. Prices, orders, the ledger's positions and `order_audit` stay in the listing's currency.
- Add amounts of different currencies only after converting them with `LiveRates` (live) or `ExchangeRates` (backtest). GBP and USD are the only listing currencies and base currencies, and GBP.USD the only rate.
- `live.py` does not start if the account's base currency differs from `risk.base_currency`, if the config leaves out an amount of `risk`, or if no exchange rate is known at all.
- A GBP total times a rate is not the USD total. Each view counts entries, commissions and the starting equity at the rates of their own days, so `history.py` works each one out by itself.
- `exposure` is what a fund holds: VUAG is priced in GBP and counts as dollar exposure.

