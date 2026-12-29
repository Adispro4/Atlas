# London-listed ETFs

Status: **approved by Adam on 29 December 2026**, with one change: currency conversion for returns and risk, currency risk and currency P&L are part of this work and not a later step. The new parts are R19 to R25. **Open again:** the reporting currency (choice B) and the currency limit (R23), because Adam said afterwards that the account's base currency is GBP. Tasks 7 to 12 wait for the answer.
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

**Not known until tested (tasks 6 and 13):** whether the account may buy the funds, whether a day order sent before 08:00 takes part in the opening auction, how `AUC` fills, and the commission.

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
- R2. One ticker SHALL have one listing. At activation Atlas SHALL confirm with IBKR that exactly one contract matches, with the configured currency. Otherwise the strategy is not activated and the reason is logged.
- R3. Every contract SHALL be built from the listing, in every place of L4.
- R4. Each market SHALL have its own calendar, run time and deadline, given in its own time zone. Defaults: US 09:00 and 09:20 New York; London 07:15 and 07:45 London.
- R5. A strategy SHALL run on the mornings of its symbol's market, on the last completed session of that market. IF a universe strategy has symbols of two markets, THEN it SHALL NOT activate.
- R6. IF IBKR gives no calendar for one market, THEN only the strategies of that market are skipped.
- R7. A symbol of unknown hours SHALL count as closed, unless its market's calendar symbol has hours.

**Orders**

- R8. Prices SHALL be rounded to the step of IBKR's market rule at that price. IF the rule is unknown, THEN no entry SHALL be sent, and exits SHALL use the coarsest step known for that currency.
- R9. A London entry before the open SHALL be a limit order for the day, with the same price rules as in the US: the strategy's price, else 2% from the last close. Stops and targets are attached as today.
- R10. A London exit before the open SHALL trade at the open, with the order type that task 6 shows to fill. An exit that is not filled is retried as today.
- R11. The kill switch, flatten, reduce and restoring stops SHALL work for London positions, with hours, step and contract of the listing.

**Currency**

- R12. Prices, orders and positions SHALL stay in the currency of the listing. Equity, capital, limits and sizes SHALL be in the account currency of the config (choice B).
- R13. Rates SHALL come from IBKR (GBP.USD on IDEALPRO, free of charge), at startup, before each run and every hour.
- R14. IF there is no rate newer than four days, THEN no entry in that currency SHALL be sent. Exits SHALL go through, and equity SHALL use the last rate and log CRITICAL.
- R15. Conversion SHALL be by currency, not by market or product, so that futures and options can use it later. Commissions SHALL be stored with their currency and converted in the total.

**Currency P&L and currency risk** (added by Adam)

- R19. Each fill SHALL be stored with its currency and the exchange rate at that time. A position SHALL keep its average entry rate, weighted by cost.
- R20. P&L SHALL be reported in the reporting currency (`risk.reporting_currency`, choice B) and split into two parts that add up to it exactly: price, `quantity x (price now - entry price) x entry rate`, and currency, `quantity x price now x (rate now - entry rate)`. For a closed position the rate of the closing fill counts, and the result stays fixed.
- R21. The daily loss limit, the kill switch, capital, drawdown and all returns SHALL use the full P&L, currency included.
- R22. Atlas SHALL report its exposure to each currency, in the reporting currency and as a share of equity, and what a move of 1% and 5% in the rate would cost or bring. Exposure follows what a fund holds, not what it is priced in: `exposure` in the listing says so, and is the listing's currency if left out.
- R23. An entry that takes the exposure to one currency other than the reporting currency above `risk.max_currency_exposure_pct` of equity SHALL be refused, with a reason of its own. Exits always pass. The setting can be off, and is off if the reporting currency is GBP: nearly everything Atlas trades then counts as dollar risk, and a cap would block normal trading.
- R24. The net liquidation value SHALL be read in the account's own currency. Today only a value in USD is passed on, so with a GBP account the comparison between Atlas and IBKR stays silently empty. The cash of each currency SHALL be read from IBKR. IF it is negative, THEN Atlas SHALL log a warning, because IBKR charges interest on it. Atlas does not convert cash itself.
- R25. Backtests SHALL use the daily rate of each day, downloaded from IBKR, and report the same split. IF a rate is missing for a day, THEN the last one before it counts.

**Loss limit**

- R16. The day of the daily loss limit SHALL start at the first open of the day among the markets in use (choice C). With US strategies only, nothing changes.

**Research**

- R17. `research.py download` SHALL use the configured listing, so `--symbols CSPX` is enough.
- R18. Backtests SHALL use a cost model per market and report in the reporting currency.

## 5. Connections

| From | To | What | Status |
|---|---|---|---|
| `config.yaml` `execution.listings` | `Listings` | symbol to exchange, currency, market | new |
| `Listings.contract(symbol)` | all places of L4 | `EquityContract` | new, one place that builds contracts |
| IBKR contract details, market rules | `TradingHours`, `PriceSteps` | hours, steps | hours exist, `reqMarketRule` is new in `broker_requests.py` and `gateway.py` |
| `MorningSchedule` (one per market) | `DailyRunner` and `UniverseRebalanceScheduler` (one per market in use) | day of the run | class changed, created in `live.py:297, 451, 472` |
| IBKR bars of GBP.USD | `ExchangeRates` | `Decimal` rate and its time | new |
| `ExchangeRates.to_account(symbol, amount)` | equity provider, Gates 5 to 7, pending exposure, `CapitalAllocator`, universe sizing, commission total | `Decimal` | new |
| `live_state.sqlite` | ledger, equity provider, commission total | `strategy_trades`: `currency`, `fx_rate`, `commission_currency`, `commission_fx_rate`, `realized_currency_pnl`. `strategy_positions`: `currency`, `avg_entry_fx_rate`, `realized_currency_pnl` | migration to version 3. Old rows are USD at rate 1 |
| IBKR account updates | `CurrencyRisk` | cash by currency. The gateway passes on only the USD net liquidation value today (`gateway.py:731`) | changed |
| `CurrencyRisk` | `RiskGate`, beside Gate 6, and the equity log | exposure by currency | new |
| Ledger and `CurrencyRisk` | daily records of the dashboard work | price P&L, currency P&L, exposure by currency | new in `audit.sqlite` version 3: columns `price_pnl` and `currency_pnl` in `strategy_equity`, and table `currency_exposure` (session date, strategy or empty for the account, currency, exposure, cash). Needs `claude/record-history` |

## 6. Design

**Config**

```yaml
execution:
  markets:
    US:     {time_zone: America/New_York, run: "09:00", deadline: "09:20"}
    LONDON: {time_zone: Europe/London,    run: "07:15", deadline: "07:45"}
  listings:
    CSPX: {primary_exchange: LSEETF, currency: USD, market: LONDON}
    VUAG: {primary_exchange: LSEETF, currency: GBP, market: LONDON, exposure: USD}
    VUSA: {primary_exchange: LSEETF, currency: GBP, market: LONDON, exposure: USD}
risk:
  max_currency_exposure_pct: 50.0
```

`daily_wake_time_et` and `order_submission_deadline_et` move to `markets.US`. An old config with them is refused with a message that says where they went. The facts of a market that are not settings are constants in code: regular hours, the calendar symbol (SPY, CSPX), when a daily bar is final, and the order type at the open. Latest deadline: 07:49 in London, because [IBKR takes at-auction orders](https://www.interactivebrokers.co.uk/en/index.php?f=15384) only before the market opens and the auction call comes just before 08:00.

**Where amounts are converted.** Two designs were compared.

| | Convert where amounts are added up (recommended) | Convert prices as they arrive |
|---|---|---|
| Ledger, orders, audit | in the fund's currency, equal to TWS | mixed: orders in GBP, ledger in USD |
| Moves of the exchange rate | show in equity at the current rate | need a correction of every stored price |
| Places to change | about six, each tested | fewer, but every order price has to be converted back |

**Closes** come through SMART, like the US ones, in live and research, so that both see the same numbers.

**Currency risk of an S&P 500 fund.** VUAG is priced in pounds but owns US shares. When the pound falls against the dollar, its price in pounds rises by about as much, so its value in dollars hardly changes. The split of R20 will show a currency loss with a price gain of about the same size. Measured in dollars, VUAG therefore carries no real pound risk, and `exposure: USD` says so. A fund of UK shares would carry it. The reverse holds for a view in pounds: then CSPX, VUAG and every US share carry dollar risk.

**If the reporting currency is GBP**, every US stock needs conversion too, not only VUAG and VUSA. The formulas stay the same with GBP and USD exchanged. CSPX then needs conversion as well, so tasks 7 to 11 come before the first London trade. `risk.initial_equity_usd` and the limits in USD get names without a currency, and their amounts have to be set again by Adam. Buying in USD without USD cash creates a loan in USD at IBKR, which R24 reports.

**Order of the work.** CSPX first, because it needs no conversion, then currencies with VUAG and VUSA. All of it is one change that is finished together. The check L1 is loosened for USD after task 6 and for GBP after task 11.

## 7. Safety

- Nothing in another currency can be traded before conversion, currency P&L and currency risk are complete, because the check at activation stays.
- All ten gates and the audit record apply unchanged. Limits compare amounts in the account currency.
- Schedules are per market, so a London fault cannot stop the US run, and the reverse. The kill switch and the loss limits stay account-wide.
- Positions of US strategies behave exactly as before. The existing end-to-end tests must pass unchanged, apart from the two moved settings.

## 8. Tests

- **Unit:** price steps at each boundary of the three rules; hours in `MET` with half days and both clock changes, including the weeks when the US and UK change on different dates; market schedules; conversion, including a missing and an old rate; migration from version 2; property tests that price and currency P&L always add up to the total, through adds, partial exits, reversals and restarts.
- **Simulated broker, through `live.py`:** it gets a London listing, market rules, a second calendar and exchange rates. E1 CSPX strategy enters at 08:00 with stop and target and exits the next day; E2 a US and a London strategy on one day; E3 London closed, US open, and the reverse; E4 kill switch with positions in both markets, one of them closed; E5 restart with a London position; E6 London universe rebalance; E7 GBP position in equity, capital and concentration; E8 no exchange rate; E9 the rate moves while a GBP position is held: P&L split, loss limit and kill switch; E10 an entry above the currency limit.
- **Paper TWS:** P1 one CSPX share round trip in the session, which also shows whether the account may buy it and the commission; P2 entry and exit at the London open, with a day order and with `AUC`; P3 the same with VUAG; P4 kill switch on a London position. P2 needs TWS on before 07:45.

## 9. Tasks

**London, in USD**

- [ ] 1. `[opus]` Listings, and every contract built from them. R1 to R3, R11. L4
- [ ] 2. `[opus]` Price steps from market rules. R8. L5
- [ ] 3. `[opus]` Markets: hours, calendars, run times, one runner per market. R4 to R7. L2, L3, L9
- [ ] 4. `[opus]` Day of the loss limit. R16. L8
- [ ] 5. `[opus]` Simulated broker with a London market, E1 to E6
- [ ] 6. `[opus]` Paper test of orders at the London open, then R9 and R10 with the order type that fills. L6. P1, P2

**Currencies**

- [ ] 7. `[opus]` Exchange rates, live and as daily history. R13, R14
- [ ] 8. `[opus]` Ledger with currencies, migration, commissions, P&L split. R12, R15, R19, R20
- [ ] 9. `[opus]` Equity, gates, capital, sizes and loss limits in the reporting currency. R12, R21. L7
- [ ] 10. `[opus]` Currency exposure, its limit, cash by currency. R22 to R24
- [ ] 11. `[opus]` E7 to E10

**Research and the end**

- [ ] 12. `[sonnet]` Research downloads, daily rates, costs per market, split in backtests. R17, R18, R25. L10, L11
- [ ] 13. `[opus]` P3, P4, full offline suite, rules, `docs/ibkr-market-data.md`, roadmap, review

Nothing here goes on `claude/fix-live-path` before its paper tests have passed.

## 10. Choices

Approved by Adam on 29 December 2026 as recommended.

| # | Choice | Decision |
|---|---|---|
| A | Which fund first | CSPX, then VUAG and VUSA within the same change |
| B | The currency of equity and of the limits | **Open.** USD was approved before it was known that the account is in GBP. Recommendation: GBP, so that Atlas shows the same profit and loss as the account |
| C | When the day of the daily loss limit starts | At the first open of the day, 08:00 London once a London strategy is active |
| D | PC and TWS on and logged in by 07:15 London on trading days | Yes |
| E | Currency conversion, currency risk and currency P&L | Part of this change (added by Adam) |

Set by me, easy to change: `risk.max_currency_exposure_pct` starts at 50% of equity.

## 11. Risks

- Atlas counts capital in one currency, but the account holds cash in two. A GBP purchase larger than the GBP cash makes IBKR lend the difference or refuse the order, depending on the account type. See R24.
- The first minutes after 08:00 can have wide prices, because the US market that the funds follow is closed. Entries are limited to 2% from the last close, but exits at the open are not. P2 will show real fills.
- The fund's last close is from 16:30 London, and New York trades on until 21:00. The fund therefore often opens away from its last close. Atlas's backtests of the fund itself include that.
- VUSA drops by each dividend, so its traded prices show small falls that are not losses. Atlas does not record dividends. CSPX and VUAG reinvest them, so they do not have this problem.
- One CSPX share costs about 800 USD, which makes sizes coarse for a small strategy. VUAG costs about 112 GBP.
- London plans a separate [overnight venue for ETFs in 2027](https://www.lseg.com/en/media-centre/press-releases/2026/london-stock-exchange-to-launch-lse-24). Atlas only uses the regular session, so extra hours in IBKR's data must keep being cut off.
- P&L treats a purchase in another currency as if money were changed on that day and changed back at the sale. If the account pays from foreign cash it already holds, that cash carries currency risk of their own, which IBKR's account value shows and Atlas's strategy results do not.
