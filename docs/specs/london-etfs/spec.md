# London-listed ETFs

Status: **approved by Adam on 29 December 2026**, with one change: currency conversion for returns and risk, currency risk and currency P&L are part of this work and not a later step. The new parts are R19 to R25. Later that day Adam set the main currency for totals and limits to **GBP**, the account's base currency, with a switch to see everything in USD (R26, R27).
Critical work: Opus plans, implements and reviews. Written against commit `d43fac2` on `claude/fix-live-path`.

## 1. Goal and scope

Adam's account cannot buy US ETFs such as SPY, because they have no Key Information Document. Atlas trades London-listed funds instead: CSPX, VUAG and VUSA for the S&P 500, and others later.

**Decided by Adam on 29 December 2026:** signals come from the prices of the fund that is traded, not from SPY or the index. Orders go in at the next open of the fund's own exchange, set by configuration. The account holds both GBP and USD, most trading stays in US shares, and 10 to 20 strategies run at once, with no fixed limit. Futures and options follow later.

**In scope:** daily and weekly strategies, single-symbol and universe, on ETFs and shares listed in London in USD or GBP, beside US stocks. Research downloads and backtests of the same funds. Conversion between currencies for returns, risk and limits, currency risk, and P&L split into price and currency.

**Out of scope:** other exchanges (the design allows adding one, but each needs its own check on TWS), one universe strategy across two markets, Zipline backtests of London funds, converting cash between currencies, intraday strategies, dividends in P&L.

## 2. What IBKR says

Checked read-only on paper TWS on 29 December 2026, without a paid subscription.

| | CSPX | VUAG | VUSA |
|---|---|---|---|
| Fund | iShares Core S&P 500 | Vanguard S&P 500, accumulating | Vanguard S&P 500, pays dividends |
| Listing | LSEETF | LSEETF | LSEETF |
| **Currency** | **USD** | **GBP** | **GBP** |
| Price that day | 800.75 | 112.20 | 109.75 |
| Price step at that price | 0.01 | 0.02 | 0.0025 |
| Daily bars downloaded | 506, two years | 506, two years | 506, two years |

- London hours reach Atlas as 09:00 to 17:50 in time zone `MET`. The regular session is [08:00 to 16:30 London time](https://www.lseg.com/en/media-centre/press-releases/2026/london-stock-exchange-to-launch-lse-24). 31 December is a half day.
- London was closed on 28 December, when New York was open.
- **The `OPG` orders that the US run uses for the opening auction are not offered.** SMART lists `AUC`, IBKR's [at-auction order](https://interactivebrokers.github.io/tws-api/basic_orders.html): a market-to-limit order whose unfilled rest becomes a limit order at the opening price.
- `minTick` is not the price step. For VUAG it says 0.0001, but the step at 112 is 0.02. The steps come from IBKR's market rules.
- CSPX is found through SMART only when the listing exchange is given. VUSA is also listed in Amsterdam in EUR.
- The daily close can differ by route: on 23 December CSPX closed at 792.54 through SMART and 792.88 on LSEETF.

**Tested on 31 December (task 10):** the account may buy the funds, day orders sent before 08:00 fill at the first price of the day, `AUC` is refused on paper, and the commission is as assumed. Details are in `docs/ibkr-market-data.md`.

**Choice of the fund:** Adam confirmed CSPX as the substitute for SPY after seeing volume, spread and currency of all three (31 December).

## 3. What in Atlas assumes the US

All read in the code.

| # | Assumption | Where |
|---|---|---|
| L1 | Anything not in USD is refused | `instruments.py:50` |
| L2 | One calendar, SPY's, and one run at 09:00 with a deadline of 09:20, no later than 09:25, New York time | `schedule.py`, `config.py:580`, `config.py:679` |
| L3 | Hours outside 09:30 to 16:00 New York are cut off. A symbol without hours gets SPY's | `trading_hours.py` |
| L4 | Contracts are rebuilt from the ticker alone as SMART in USD: flatten, restoring stops, kill switch, universe orders and universe data | `execution.py:1693`, `execution.py:2869`, `position_changes.py:196`, `universe_scheduler.py:1024, 1412, 1828, 1888` |
| L5 | Prices are rounded to cents | `to_tick()`, `execution.py:642` |
| L6 | Orders before the open use `OPG` | `execution.py:1322`, `submit_exit()` |
| L7 | Position values, P&L, commissions, capital and all limits are added up as if in one currency | `risk.py` equity provider, Gates 5 to 7, `_pending_exposure()`, `capital.py`, `state.py` total commission, `universe_scheduler.py` sizing |
| L8 | The day of the daily loss limit starts at 09:30 New York | `risk.py:92`, `risk.py:635` |
| L9 | A bar of the current day is unfinished until 16:15 New York | `universe_scheduler.py:330` |
| L10 | Research downloads use the exchange as the listing exchange, so CSPX is not found. Files are named by ticker only | `data_commands.py:219`, `parquet_store.py` |
| L11 | Backtest costs are US rates in USD | `config.yaml`, `backtest.transaction_costs` |

**L4 is dangerous, not only missing:** a London position could not be closed by the kill switch, because the order would name a contract that does not exist. That is why L1 has to stay until everything below it is done.

## 4. Requirements

**Listings and markets**

- R1. Config SHALL say where each symbol is listed: listing exchange, currency and market. A symbol without an entry is a US stock in USD, as today.
- R2. One ticker SHALL have one listing. At activation Atlas SHALL confirm with IBKR that exactly one contract matches, with the configured currency. Otherwise the strategy is not activated and the reason is logged. Universe strategies in the US are the exception: with hundreds of US stocks IBKR confirms each contract when its order arrives.
- R3. Every contract SHALL be built from the listing, in every place of L4.
- R4. Each market SHALL have its own calendar, run time and deadline, given in its own time zone. Defaults: US 09:00 and 09:20 New York; London 07:15 and 07:45 London.
- R5. A strategy SHALL run on the mornings of its symbol's market, on the last completed session of that market. IF a universe strategy has symbols of two markets, THEN it SHALL NOT activate. Symbols that a strategy only reads may be of another market (R83 of the dashboard plan).
- R6. IF IBKR gives no calendar for one market, THEN only the strategies of that market are skipped.
- R7. A symbol of unknown hours SHALL count as closed, unless its market's calendar symbol has hours.

**Orders**

- R8. Prices SHALL be rounded to the step of IBKR's market rule at that price. IF the rule is unknown, THEN no entry SHALL be sent. Exits, stops and targets SHALL use a power of ten of at least 1/2,000 of the price, which fits every step of a liquid London fund.
- R9. A London entry before the open SHALL be a limit order for the day, with the same price rules as in the US: the strategy's price, else 2% from the last close. Stops and targets are attached as today.
- R10. A London exit before the open SHALL trade at the open, as a market order for the day. (Decided on 31 December: paper accounts refuse at-auction orders, and a strategy must trade on paper with the orders that it uses live.) An exit that is not filled is retried as today.
- R11. The kill switch, flatten, reduce and restoring stops SHALL work for London positions, with hours, step and contract of the listing.

**Currency**

- R12. Prices, orders and positions SHALL stay in the currency of the listing. Equity, capital, limits and sizes SHALL be in the base currency, `risk.base_currency: GBP` (choice B). At startup Atlas SHALL compare it with the account's own base currency at IBKR, and SHALL NOT start if they differ.
- R13. Rates SHALL come from IBKR (GBP.USD on IDEALPRO, free of charge), at startup, before each run and every hour.
- R14. IF there is no rate newer than four days, THEN no entry in that currency SHALL be sent. Exits SHALL go through, and equity SHALL use the last rate and log CRITICAL.
- R15. Conversion SHALL be by currency, not by market or product, so that futures and options can use it later. Commissions SHALL be stored with their currency and converted in the total.

**Currency P&L and currency risk** (added by Adam)

- R19. Each fill SHALL be stored with its currency and the exchange rate at that time. Each entry that is still open SHALL keep its own rate, and the position shows the average, weighted by cost.
- R20. P&L SHALL be reported in the base currency and split into two parts that add up to it exactly: price, `quantity x (price now - entry price) x entry rate`, and currency, `quantity x price now x (rate now - entry rate)`. A position with several entries is split entry by entry, first in first out, as in the backtest. For a closed position the rate of the closing fill counts, and the result stays fixed.
- R21. The daily loss limit, the kill switch, capital, drawdown and all returns SHALL use the full P&L, currency included.
- R22. Atlas SHALL report its exposure to each currency, in the base currency and as a share of equity, and what a move of 1% and 5% in the rate would cost or bring. Exposure follows what a fund holds, not what it is priced in: `exposure` in the listing says so, and is the listing's currency if left out. Cash in that currency stands beside it and is not added: a loan in dollars offsets the risk of US shares bought with it, but the loss limits do not see that gain.
- R23. Currency exposure SHALL be shown, not limited. A limit, `risk.max_currency_exposure_pct`, exists and is off by default, because nearly everything Atlas trades counts as dollar risk for an account in GBP. If Adam sets it, entries that would go beyond it are refused, an entry on the other side that lowers the exposure and every exit pass.
- R24. The net liquidation value SHALL be read in the account's own currency. Today only a value in USD is passed on, so with a GBP account the comparison between Atlas and IBKR stays silently empty. The cash of each currency SHALL be read from IBKR. IF it is negative, THEN Atlas SHALL log a warning, because IBKR charges interest on it. Atlas does not convert cash itself.
- R25. Backtests SHALL use the daily rate of each day, downloaded from IBKR, and report the same split. IF a rate is missing for a day, THEN the last one before it counts.
- R26. **Switch to USD:** every amount that is shown or reported SHALL be available in GBP and in USD, for past days with the rate of that day. The USD view SHALL be calculated as if USD were the base currency, so its returns, Sharpe, drawdown and split into price and currency are its own. A US stock shows no currency P&L there. Multiplying a total in GBP by today's rate would be wrong.
- R27. The switch SHALL only change what is shown. Limits, sizes, the daily loss limit and the kill switch always use GBP.

**One fund per index** (Adam: only one contract at a time for each instrument)

- R28. Listings that hold the same thing SHALL share a `group`, such as `SP500` for CSPX, VUAG and VUSA. An account trades one symbol of a group, and several strategies may share it. IF a promotion or a start would bring in a second symbol of the group, THEN the strategy SHALL be refused, naming the one that uses the other fund. A position still held in the other fund belongs to a release in use, which a promotion sees. At a start the gate of R29 holds back entries until it is closed.
- R29. As a second guard, the risk gate SHALL refuse an entry into a second symbol of a group. Working entries count like positions, so Gate 6 never has a second symbol of the group to add up. Exits always pass. Research may compare all funds of a group.

**Loss limit**

- R16. The day of the daily loss limit SHALL start at the first open of the day among the markets in use (choice C). With US strategies only, nothing changes.

**Research**

- R17. `research.py download` SHALL use the configured listing, so `--symbols CSPX` is enough.
- R18. Backtests SHALL use a cost model per market and report in GBP and in USD (R26).

## 5. Connections

| From | To | What | Status |
|---|---|---|---|
| `config.yaml` `execution.listings` | `Listings` | symbol to exchange, currency, market | new |
| `Listings.contract(symbol)` | all places of L4 | `EquityContract` | new, one place that builds contracts |
| IBKR contract details, market rules | `TradingHours`, `PriceSteps` | hours, steps | hours exist, `reqMarketRule` is new in `broker_requests.py` and `gateway.py` |
| `MorningSchedule` (one per market) | `DailyRunner` and `UniverseRebalanceScheduler` (one per market in use) | day of the run | class changed, created in `live.py:297, 451, 472` |
| IBKR bars of GBP.USD | `ExchangeRates` | `Decimal` rate and its time | new |
| `ExchangeRates.to_account(symbol, amount)` | equity provider, Gates 5 to 7, pending exposure, `CapitalAllocator`, universe sizing, commission total | `Decimal` | new |
| `live_state.sqlite` | ledger, equity provider, commission total | `strategy_trades`: `currency`, `commission_currency`, `fx_rate` and `commission_fx_rate` (to GBP), `usd_rate` (USD to GBP at that time). `strategy_positions`: `currency` and the average entry rate to GBP and to USD | migration to version 3. Old rows are USD, and their rates are filled in from IBKR's daily history before the first run |
| IBKR account updates | `CurrencyRisk` | cash by currency. The gateway passes on only a net liquidation value in USD today (`gateway.py:744`) | changed |
| `CurrencyRisk` | `RiskGate`, beside Gate 6, and the equity log | exposure by currency | new |
| Ledger and `CurrencyRisk` | daily records of the dashboard work | price P&L, currency P&L, exposure by currency | new in `audit.sqlite` version 3: `portfolio_equity` and `strategy_equity` get a column `currency`, with one row for GBP and one for USD each day, and `price_pnl` and `currency_pnl`; table `currency_exposure` (session date, strategy or empty for the account, currency, exposure, cash). Needs `claude/record-history` |

## 6. Design

**Config**

```yaml
execution:
  markets:
    US:     {run: "09:00", deadline: "09:20"}
    LONDON: {run: "07:15", deadline: "07:45"}
  listings:
    CSPX: {primary_exchange: LSEETF, currency: USD, market: LONDON, group: SP500}
    VUAG: {primary_exchange: LSEETF, currency: GBP, market: LONDON, exposure: USD, group: SP500}
    VUSA: {primary_exchange: LSEETF, currency: GBP, market: LONDON, exposure: USD, group: SP500}
risk:
  base_currency: GBP
  max_currency_exposure_pct: null    # off
```

`daily_wake_time_et` and `order_submission_deadline_et` move to `markets.US`. An old config with them is refused with a message that says where they went. The facts of a market that are not settings are constants in `src/core/markets.py`: time zone, regular hours, the calendar symbol (SPY, CSPX), when a daily bar is final, and the order type at the open. Latest deadline: 07:49 in London, because [IBKR takes at-auction orders](https://www.interactivebrokers.co.uk/en/index.php?f=15384) only before the market opens and the auction call comes just before 08:00.

**Where amounts are converted.** Two designs were compared.

| | Convert where amounts are added up (recommended) | Convert prices as they arrive |
|---|---|---|
| Ledger, orders, audit | in the fund's currency, equal to TWS | mixed: orders in GBP, ledger in USD |
| Moves of the exchange rate | show in equity at the current rate | need a correction of every stored price |
| Places to change | about six, each tested | fewer, but every order price has to be converted back |

**Closes** come through SMART, like the US ones, in live and research, so that both see the same numbers.

**Currency risk of an S&P 500 fund.** VUAG is priced in pounds but owns US shares. When the pound falls against the dollar, its price in pounds rises by about as much, so its value in dollars hardly changes. Measured in pounds, VUAG shows no currency P&L, because it is priced in pounds, but it carries the same dollar risk as CSPX and every US share: the exchange rate sits inside its price. `exposure: USD` says so, and the exposure report (R22) counts it as dollars. A fund of UK shares would carry none.

**GBP as the base currency.** Every US stock and CSPX need conversion, so the currency part comes before the first London trade. The settings that end in `_usd` (`initial_equity_usd`, `daily_loss_limit_usd`, `max_position_size_usd`, `per_strategy_max_notional_usd`, `margin_excess_liquidity_floor_usd`) lose that ending and count in GBP. An old config with them is refused with a message, because 10,000 USD must not silently become 10,000 GBP. Adam sets the new amounts. Buying in USD without USD cash creates a loan in USD at IBKR, which R24 reports.

**Order of the work.** `src/core/currency.py`, with the rates and the arithmetic of R20, is shared with the backtest and built there first, so that the backtest reports in GBP from its first day. Then come currencies, markets, CSPX, and VUAG with VUSA. The check L1 is loosened for USD in London and for GBP only after task 9.

## 7. Safety

- Nothing in another currency can be traded before conversion, currency P&L and currency risk are complete, because the check at activation stays.
- All ten gates and the audit record apply unchanged. Limits compare amounts in GBP.
- Schedules are per market, so a London fault cannot stop the US run, and the reverse. The kill switch and the loss limits stay account-wide.
- US strategies trade by the same rules as before, with amounts converted. The existing end-to-end tests run with an exchange rate of 1 and must pass unchanged, apart from the moved and renamed settings. New ones use a real rate.

## 8. Tests

- **Unit:** price steps at each boundary of the three rules; hours in `MET` with half days and both clock changes, including the weeks when the US and UK change on different dates; market schedules; conversion, including a missing and an old rate; migration from version 2; property tests that price and currency P&L always add up to the total, through adds, partial exits, reversals and restarts.
- **Simulated broker, through `live.py`:** it gets a London listing, market rules, a second calendar and exchange rates. E1 CSPX strategy enters at 08:00 with stop and target and exits the next day; E2 a US and a London strategy on one day; E3 London closed, US open, and the reverse; E4 kill switch with positions in both markets, one of them closed; E5 restart with a London position; E6 London universe rebalance; E7 USD and GBP positions in equity, capital, concentration and sizes; E8 no exchange rate; E9 the rate moves while a USD position is held: P&L split, loss limit and kill switch; E10 the currency limit, off and set; E11 the USD view of the same days; E12 a config with old names, and an account with another base currency; E13 a second fund of a group at start, as an order, and while the first is still held.
- **Paper TWS:** P1 one CSPX share round trip in the session, which also shows whether the account may buy it and the commission; P2 entry and exit at the London open, with a day order and with `AUC`; P3 the same with VUAG; P4 kill switch on a London position. P2 needs TWS on before 07:45.

## 9. Tasks

**Currencies**

- [x] 1. `[opus]` Listings, and every contract built from them. R1 to R3, R11. L4. `ExecutionConfig.contract()` is the one place. Until task 9 a release with a London symbol is refused at start (`release_loader.py`)
- [x] 2. `[opus]` Exchange rates in the live process (`src/execution/orders/rates.py`). R13, R14. (`src/core/currency.py` and the daily history come with the strategy backtest)
- [x] 3. `[opus]` Reconciliation matches broker positions by ticker and currency, not by ticker alone. Ledger with currencies, migration, commissions, P&L split. R12, R15, R19, R20
- [x] 4. `[opus]` Equity, gates, capital, sizes and loss limits in GBP, renamed settings, account check. R12, R21. L7. Adam chose on 30 December 2026 to convert the old amounts and round them down: at 1.2705 dollars to the pound (IBKR, 18:00 UTC that day) 50,000 became 39,000, 10,000 became 7,800, 25,000 became 19,500, 5,000 became 3,900 and 100,000 became 78,000
- [x] 5. `[opus]` Currency exposure, cash by currency, daily records in GBP and USD. R22 to R24, R26, R27
- [x] 6. `[sonnet]` E7 to E12, checked by Opus, in `tests/e2e/test_currencies.py`. The London shares of E7 follow with task 9

**London**

- [x] 7. `[opus]` Price steps from market rules. R8. L5
- [x] 8. `[opus]` Markets: hours, calendars, run times, one runner per market. Day of the loss limit. R4 to R7, R16. L2, L3, L8, L9
- [x] 8b. `[opus]` Groups at promotion, at start and in the gate. R28, R29. E13
- [x] 9. `[opus]` Simulated broker with a London market, E1 to E7 and E13, in `tests/e2e/test_london.py`. Releases of London symbols load since then
- [x] 10. `[opus]` Paper test of orders at the London open, then R9 and R10 with the order type that fills. L6. P1, P2. Entries filled at the open. Sells did not fill reliably on paper, so the exit order is tested against the simulated broker only

**Research and the end**

- [x] 11. `[sonnet]` Research downloads of London funds, costs per market, split and USD view in backtests. R17, R18, R25, R26. L10, L11. London trading days in the backtest come with task 8
- [x] 12. `[opus]` Full offline suite, rules, `docs/ibkr-market-data.md`, roadmap, review, and the five paper tests with US stocks (31 December). P3 and P4 need sells that fill, so they wait for the LSE subscription that Adam deferred on 31 December (`docs/backlog.md`)

Nothing here goes on `claude/fix-live-path` before its paper tests have passed.

## 10. Choices

Approved by Adam on 29 December 2026.

| # | Choice | Decision |
|---|---|---|
| A | Which fund first | CSPX, then VUAG and VUSA within the same change |
| B | The currency of equity and of the limits | GBP, the account's base currency, with a switch to see everything in USD |
| C | When the day of the daily loss limit starts | At the first open of the day, 08:00 London once a London strategy is active |
| D | PC and TWS on and logged in by 07:15 London on trading days | Yes |
| E | Currency conversion, currency risk and currency P&L | Part of this change (added by Adam) |

## 11. Risks

- Atlas counts capital in one currency, but the account holds cash in two. A GBP purchase larger than the GBP cash makes IBKR lend the difference or refuse the order, depending on the account type. See R24.
- The first minutes after 08:00 can have wide prices, because the US market that the funds follow is closed. Entries are limited to 2% from the last close, but exits at the open are not. P2 will show real fills.
- The fund's last close is from 16:30 London, and New York trades on until 21:00. The fund therefore often opens away from its last close. Atlas's backtests of the fund itself include that.
- VUSA drops by each dividend, so its traded prices show small falls that are not losses. Atlas does not record dividends. CSPX and VUAG reinvest them, so they do not have this problem.
- One CSPX share costs about 800 USD, which makes sizes coarse for a small strategy. VUAG costs about 112 GBP.
- London plans a separate [overnight venue for ETFs in 2027](https://www.lseg.com/en/media-centre/press-releases/2026/london-stock-exchange-to-launch-lse-24). Atlas only uses the regular session, so extra hours in IBKR's data must keep being cut off.
- P&L treats a purchase in another currency as if money were changed on that day and changed back at the sale. If the account pays from foreign cash it already holds, that cash carries currency risk of its own, which IBKR's account value shows and Atlas's strategy results do not.
