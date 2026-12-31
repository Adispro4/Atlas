# Currency conversion from the dashboard

Status: waiting for Adam's approval. Written 31 December 2026, on top of `claude/dashboard`.

## 1. Goal and scope

Adam converts pounds to dollars by hand in TWS, so that CSPX and US stocks are paid with dollars he has and not with a loan. He wants to do that from the Currency page of the dashboard, which already shows how much of each currency is in use, what is there and what is missing (dashboard plan, task 24a).

This plan covers the order: check, preview, send, follow, record. The page is built in the dashboard thread.

**Left out:**

- Conversions that Atlas makes by itself. Only Adam's click starts one.
- Other currencies than pounds and dollars.
- Leveraged currency trading. A conversion never spends more of a currency than the account has.
- Conversions while `live.py` is not running. The page then says so.

**What was looked up** (IBKR's pages, 31 December 2026)

| Fact | Source |
|---|---|
| Commission 0.002% of the value (0.20 basis points), at least 2.00 USD per order | [Spot currency commissions](https://www.interactivebrokers.co.uk/en/pricing/commissions-spot-currencies.php) |
| Orders below about 25,000 USD are "odd lots". They fill about 0.01% to 0.02% worse than the IDEALPRO price, and IBKR routes them by itself | [Odd lot FX](https://www.interactivebrokers.co.uk/support/faq/content/odd-lot-fx-transactions-1163260635) |
| Only TWS itself can use the destination `FXCONV`. Other programs send to `IDEALPRO`. Both convert the money. The difference is that TWS shows a "virtual currency position" for IDEALPRO, which is display only | [FXCONV](https://www.interactivebrokers.co.uk/support/faq/content/would-submit-fx-transaction-fxconv-35803026) |
| IBKR refuses a conversion that would create a loan, unless the account has permission for leveraged currency trading | [Insufficient margin message](https://www.interactivebrokers.co.uk/support/faq/content/did-receive-message-insufficient-margin-34494144) |
| `GBP.USD` prices come free of charge and without delay as `MIDPOINT` bars | `docs/ibkr-market-data.md`, checked on paper TWS |

## 2. Requirements

**Preview**

- C1. WHEN Adam enters a direction (pounds to dollars, or dollars to pounds) and an amount in either currency, the system SHALL show: the rate now and its time, what is sold and what is bought, the worst rate that the order accepts, the estimated commission, and the cash of both currencies afterwards.
- C2. The order SHALL be in whole pounds, because IBKR counts `GBP.USD` in pounds. An amount in dollars is turned into pounds and rounded so that a purchase of dollars gives at least that amount, and a sale of dollars sells no more than that amount.
- C3. WHEN orders that are waiting at IBKR may still use the currency that is sold, the preview SHALL say how much, as a warning.
- C4. WHEN the newest price is older than 5 minutes, the system SHALL refuse with "currencies do not trade now, or IBKR sends no price". That covers weekends, holidays and the daily break without a calendar. TWS sent unusable trading hours for a currency pair before.

**Sending**

- C5. An order SHALL be sent only for a preview that Adam confirmed. A preview counts for 60 seconds and once, so a double click or a reloaded page cannot send a second order.
- C6. The order SHALL be a limit order that fills at once, with any rest cancelled (`IOC`), at most `execution.conversion_limit_pct` (0.1%) worse than the middle price of the preview. Nothing is left waiting at IBKR.
- C7. The system SHALL refuse, with the reason in plain English, WHEN: the kill switch fired, Atlas is stopping, the connection is down, another conversion is not settled, the amount is below 1 pound, or the exchange rate or the cash is not known.
- C8. The system SHALL refuse an amount above the cash that IBKR reports in the currency that is sold. The commission is kept back as well if it is paid from that currency. After a conversion the next one waits until IBKR has sent newer cash figures, which takes up to about 3 minutes.
- C9. The order SHALL be written to `audit.sqlite` before it is sent. If that fails, it is not sent.
- C10. In `dry_run` mode nothing SHALL be sent. The answer says so.

**Following**

- C11. Fills and commissions SHALL be recorded once each, by IBKR's execution number, also when they arrive after a reconnection or a restart.
- C12. WHEN an order has no end state after 15 seconds, the system SHALL cancel it and ask IBKR for open orders and today's executions. Until it is settled, the page says "not known yet" and no other conversion starts.
- C13. WHEN Atlas starts and a conversion of before has no end state, the system SHALL settle it from IBKR's open orders and executions: cancel it if it still waits, take over its fills, or mark it as "not known, look in TWS" if IBKR reports nothing of it. It SHALL NOT stop Atlas from starting, and it SHALL NOT count as an unknown order.
- C14. WHEN the kill switch fires, a conversion that is on its way SHALL be cancelled with every other order (`reqGlobalCancel` does that today). The kill switch never converts money itself.

**Not a trade**

- C15. A conversion SHALL never appear in the ledger, in `order_audit`, in `strategy_trades`, or as a position, and SHALL never change a strategy's capital, figures, or its comparison with the backtest.
- C16. Its cost (commission, and the difference between the filled rate and the middle price of the preview) SHALL be recorded and shown on the Currency page. It does not count towards the daily loss limit and the kill switch limit (choice D).
- C17. The page SHALL list past conversions with time, amounts, rate, cost and state.

## 3. Connections

| From | To | What |
|---|---|---|
| `src/dashboard/currency_view.py` and its template (dashboard thread) | `LiveClient.preview_conversion()`, `LiveClient.convert()` (new) | direction, amount as text, currency of the amount; then the number of the preview |
| `LiveClient` | `POST /api/conversions/preview`, `POST /api/conversions` in `src/dashboard/live_api.py` (new) | JSON with the token, amounts as text |
| `live_api.py` | `OperatorControl.preview_conversion()`, `.convert()` (new) | `Decimal` amounts. Runs under the lock "one command at a time" |
| `OperatorControl` | `CurrencyConverter` in `src/execution/orders/conversions.py` (new), made in `live.py` before boot reconciliation | |
| `CurrencyConverter` | `BrokerRequests.newest_rate()`, with 1 minute bars (new argument) | `NewestRate` |
| | `PriceBook.cash`, and the time of each figure (new) | `Decimal` by currency |
| | `ExecutionManager.is_killed`, `.is_shutting_down`, `.is_dry_run`, `.working_orders()` | |
| | `OrderIdDispenser.allocate()` | the same numbers as all other orders |
| | `IBKRGateway.place_order()`, `.cancel_order()` | refuses by itself in a dry run, without a connection, and after the kill switch |
| Gateway events `order_status`, `exec_details`, `commission_report`, `error`, `open_order` | `CurrencyConverter`, as a consumer of its own | matched by order number and client, or by permanent number |
| `CurrencyConverter` | `audit.sqlite`: `currency_conversions`, `conversion_fills` (new) | |
| `BootReconciler._log_unknown_broker_orders()` | `CurrencyConverter.knows()` (new) | leaves out conversions |
| `BrokerEventProcessor._handle_error()` | `CurrencyConverter.knows()` | leaves out conversions |
| `OperatorControl.state()` | `LiveState.conversion` (new, may be missing) | state of the newest conversion |

Already there: a currency balance that IBKR reports as a position is not taken for one (`_position_utils.py`, 31 December), and executions of orders that Atlas's `order_audit` does not know are ignored by the ledger.

## 4. Design

**Two designs were compared.**

1. *Send it through `ExecutionManager` as an order of a strategy called "currency".* It would reuse the audit, the gates and the fills. But the ledger would then hold a position in GBP, the position check would find a difference, exposure and equity would count it, and each place that goes through strategies would need an exception. One missed exception changes what is traded.
2. *A small part of its own* with its own table and its own checks, sharing the gateway, the order numbers and the kill switch. **Chosen.** Strategies and the ledger never see it.

**`src/core/conversion.py`** (no I/O): `pounds_for()`, `worst_rate()`, `estimated_commission()`, `Conversion` (frozen dataclass). `Decimal` only. The rate is rounded to the step of the pair (0.00005 at IDEALPRO, taken from the contract details at the first preview), never beyond the accepted limit.

**`src/execution/orders/conversions.py`**: `CurrencyConverter` with `preview()`, `send(preview_id)`, `run()` (events), `settle_old()` (after boot reconciliation), `knows()`, `status()`. The checks of C7 and C8 run for the preview and again for the sending. The kill switch is checked once more after the write to the database, as `_submit()` does.

**Order**: `SELL` or `BUY` of `GBP.USD`, `CASH`, `IDEALPRO`, `LMT`, `IOC`. If paper TWS refuses `IOC` for small amounts, it becomes a day order that is cancelled after 15 seconds. C12 has that path anyway. Paper test P1 decides.

**Tables** (audit schema: the next free version when this is built)

```sql
CREATE TABLE currency_conversions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id INTEGER NOT NULL UNIQUE, perm_id INTEGER, client_id INTEGER NOT NULL,
    sold TEXT NOT NULL, bought TEXT NOT NULL,      -- currencies
    pounds TEXT NOT NULL,                          -- quantity of the order
    middle_rate TEXT NOT NULL, worst_rate TEXT NOT NULL,
    status TEXT NOT NULL,                          -- as in order_audit, and UNKNOWN
    reason TEXT, created_at TEXT NOT NULL, finished_at TEXT
);
CREATE TABLE conversion_fills (
    exec_id TEXT PRIMARY KEY, order_id INTEGER NOT NULL,
    pounds TEXT NOT NULL, rate TEXT NOT NULL,
    commission TEXT, commission_currency TEXT, at TEXT NOT NULL
);
```

**Settings**: `execution.conversion_limit_pct: 0.1`, above 0 and at most 1. Changeable like other settings of `execution`.

**Threads**: everything in the asyncio thread. The API calls `OperatorControl`, as all commands do. SQLite writes are short and use the audit connection of that thread.

**Shutdown**: a conversion lasts at most about 15 seconds. The orderly end waits for it up to that time. What is then still open is settled at the next start (C13).

## 5. Safety

- **Rules that need Adam's yes**, because they say "every order":
  - "Every order passes the risk gate": a conversion passes the checks C4, C5, C7 and C8. The ten gates check strategies, positions and stops, of which a conversion has none.
  - "Entry orders carry stop-loss and take-profit brackets. Universe strategies are the only exception": a conversion is no entry and has none.
  - After approval both sentences get this exception in `CLAUDE.md` and in `.claude/rules/execution-live.md`.
- Recorded before sent, never before boot reconciliation, never after the kill switch: unchanged and tested.
- The API listens on `127.0.0.1` and needs the token. In `live` mode only Adam can start a conversion. Claude tests on paper only.
- Amounts are `Decimal`, times are UTC.

**What Adam should know: holding dollars.** Bought with a loan, a dollar fund moves with the pound only by its profit, because the loan moves the other way. With converted dollars the whole amount moves with the pound, also while no strategy holds anything. The Currency page shows the cash. Atlas's equity, profit and loss limits count positions and not idle cash, so the account value at IBKR can move without them. That is so today with a conversion made in TWS, and the Risk page already shows the difference between both figures.

## 6. Tests

**Unit**: amounts and rounding in both directions (hypothesis: never more is sold than asked for or than there is), worst rate, commission, each refusal, a preview used twice or too late, fills reported twice, commission before and after the fill.

**End to end with the simulated broker** (`tests/e2e/test_conversions.py`, through `live.py` and its API):

- E1. Pounds to dollars: written before sent, filled, cash and page state right. Ledger, `order_audit`, equity and the position check unchanged.
- E2. Dollars to pounds, partly filled: the rest is cancelled and the state says how much was converted.
- E3. Too much, stale price, no cash figure, disconnected, second one at the same time: nothing reaches the broker.
- E4. Kill switch before, and between the write and the sending: nothing is sent. Kill switch while it waits: cancelled.
- E5. Process ends after the sending. The next start takes over the fill and starts normally. The same with an order that still waits, and with one that IBKR no longer knows.
- E6. A morning run with entries right after a conversion trades as without it.
- E7. Dry run: nothing is sent.

**Paper TWS** (`requires_tws`, once each):

- P1. 100 pounds to dollars: `IOC` accepted, rate, commission, how `reqPositions` and `CashBalance` report it.
- P2. Back to pounds in one order, and a restart of Atlas directly after it.

## 7. Tasks

Order: after the London build, the buy-stop build and the dashboard are together on one branch.

- [ ] 1. `[opus]` Simulated broker: `GBP.USD` orders, `IOC`, cash by currency. `tests/e2e/sim_broker.py`
- [ ] 2. `[sonnet]` Amounts, rounding, cost. C1, C2. `src/core/conversion.py` and unit tests
- [ ] 3. `[opus]` Tables, `CurrencyConverter`, settings, wiring in `live.py`. C3 to C16. E1 to E7
- [ ] 4. `[opus]` Commands and state in `operator_control.py`, `src/core/live_api.py`, `src/dashboard/live_api.py`. C1, C5, C7
- [ ] 5. `[sonnet]` The part "Convert" of the Currency page, list of past conversions. C1, C3, C17. Dashboard thread
- [ ] 6. `[opus]` Paper tests P1 and P2, rules, `docs/ibkr-market-data.md`, review

## 8. Choices

| | Choice | Recommendation |
|---|---|---|
| A | Who starts a conversion | Only Adam, with a preview and one confirmation. Atlas converts nothing by itself |
| B | How it is priced | A limit 0.1% worse than the middle price, filled at once, the rest cancelled. On 10,000 pounds that is at most 10 pounds; about 0.01% to 0.02% is usual, plus 2 dollars commission |
| C | Loans | Never sell more of a currency than is there. Repaying a loan from IBKR is possible |
| D | Its cost | Recorded and shown, but in no strategy's result and in no loss limit |
| E | The two rules above | Add the exception for conversions |
