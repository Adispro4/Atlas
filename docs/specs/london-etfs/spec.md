# London-listed ETFs

Status: **waiting for Adam's approval**. No code is written yet.
Critical work: Opus plans, implements and reviews. Written against commit `d43fac2` on `claude/fix-live-path`.

## 1. Goal and scope

Adam's account cannot buy US ETFs such as SPY, because they have no Key Information Document. Atlas trades London-listed funds instead: CSPX, VUAG and VUSA for the S&P 500, and others later.

**Decided by Adam on 29 December 2026:** signals come from the prices of the fund that is traded, not from SPY or the index. Orders go in at the next open of the fund's own exchange, set by configuration. The account holds both GBP and USD, most trading stays in US shares, and 10 to 20 strategies run at once, with no fixed limit. Futures and options follow later.

**In scope:** daily and weekly strategies, single-symbol and universe, on ETFs and shares listed in London in USD or GBP, beside US stocks. Research downloads and simulator backtests of the same funds.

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

**Not known until tested (tasks 6 and 10):** whether the account may buy the funds, whether a day order sent before 08:00 takes part in the opening auction, how `AUC` fills, and the commission.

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

**Loss limit**

- R16. The day of the daily loss limit SHALL start at the first open of the day among the markets in use (choice C). With US strategies only, nothing changes.

**Research**

- R17. `research.py download` SHALL use the configured listing, so `--symbols CSPX` is enough.
- R18. The simulator SHALL use a cost model per market and convert to one currency only if a run mixes them. A run in one currency stays in that currency.

## 5. Connections

| From | To | What | Status |
|---|---|---|---|
| `config.yaml` `execution.listings` | `Listings` | symbol to exchange, currency, market | new |
| `Listings.contract(symbol)` | all places of L4 | `EquityContract` | new, one place that builds contracts |
| IBKR contract details, market rules | `TradingHours`, `PriceSteps` | hours, steps | hours exist, `reqMarketRule` is new in `broker_requests.py` and `gateway.py` |
| `MorningSchedule` (one per market) | `DailyRunner` and `UniverseRebalanceScheduler` (one per market in use) | day of the run | class changed, created in `live.py:297, 451, 472` |
| IBKR bars of GBP.USD | `ExchangeRates` | `Decimal` rate and its time | new |
| `ExchangeRates.to_account(symbol, amount)` | equity provider, Gates 5 to 7, pending exposure, `CapitalAllocator`, universe sizing, commission total | `Decimal` | new |
| `strategy_trades` | commission total | column `commission_currency` | migration to version 3, default USD |

## 6. Design

**Config**

```yaml
execution:
  markets:
    US:     {time_zone: America/New_York, run: "09:00", deadline: "09:20"}
    LONDON: {time_zone: Europe/London,    run: "07:15", deadline: "07:45"}
  listings:
    CSPX: {primary_exchange: LSEETF, currency: USD, market: LONDON}
    VUAG: {primary_exchange: LSEETF, currency: GBP, market: LONDON}
    VUSA: {primary_exchange: LSEETF, currency: GBP, market: LONDON}
```

`daily_wake_time_et` and `order_submission_deadline_et` move to `markets.US`. An old config with them is refused with a message that says where they went. The facts of a market that are not settings are constants in code: regular hours, the calendar symbol (SPY, CSPX), when a daily bar is final, and the order type at the open. Latest deadline: 07:49 in London, because [IBKR takes at-auction orders](https://www.interactivebrokers.co.uk/en/index.php?f=15384) only before the market opens and the auction call comes just before 08:00.

**Where amounts are converted.** Two designs were compared.

| | Convert where amounts are added up (recommended) | Convert prices as they arrive |
|---|---|---|
| Ledger, orders, audit | in the fund's currency, equal to TWS | mixed: orders in GBP, ledger in USD |
| Moves of the exchange rate | show in equity at the current rate | need a correction of every stored price |
| Places to change | about six, each tested | fewer, but every order price has to be converted back |

**Closes** come through SMART, like the US ones, in live and research, so that both see the same numbers.

**Two stages.** Stage 1 is the London market with funds in USD, which means CSPX. It needs everything except R12 to R15. Stage 2 adds currencies, and with them VUAG and VUSA. L1 is loosened only at the end of each stage.

## 7. Safety

- Nothing in another currency can be traded before stage 2 is complete, because the check at activation stays.
- All ten gates and the audit record apply unchanged. Limits compare amounts in the account currency.
- Schedules are per market, so a London fault cannot stop the US run, and the reverse. The kill switch and the loss limits stay account-wide.
- Positions of US strategies behave exactly as before. The existing end-to-end tests must pass unchanged, apart from the two moved settings.

## 8. Tests

- **Unit:** price steps at each boundary of the three rules; hours in `MET` with half days and both clock changes, including the weeks when the US and UK change on different dates; market schedules; conversion, including a missing and an old rate; migration from version 2.
- **Simulated broker, through `live.py`:** it gets a London listing, market rules, a second calendar and exchange rates. E1 CSPX strategy enters at 08:00 with stop and target and exits the next day; E2 a US and a London strategy on one day; E3 London closed, US open, and the reverse; E4 kill switch with positions in both markets, one of them closed; E5 restart with a London position; E6 London universe rebalance; E7 GBP position in equity, capital and concentration; E8 no exchange rate.
- **Paper TWS:** P1 one CSPX share round trip in the session, which also shows whether the account may buy it and the commission; P2 entry and exit at the London open, with a day order and with `AUC`; P3 the same with VUAG; P4 kill switch on a London position. P2 needs TWS on before 07:45.

## 9. Tasks

**Stage 1: London in USD**

- [ ] 1. `[opus]` Listings, and every contract built from them. R1 to R3, R11. L4
- [ ] 2. `[opus]` Price steps from market rules. R8. L5
- [ ] 3. `[opus]` Markets: hours, calendars, run times, one runner per market. R4 to R7. L2, L3, L9
- [ ] 4. `[opus]` Day of the loss limit. R16. L8
- [ ] 5. `[opus]` Simulated broker with a London market, E1 to E6
- [ ] 6. `[opus]` Paper test of orders at the London open, then R9 and R10 with the order type that fills. L6. P1, P2
- [ ] 7. `[sonnet]` Research downloads and costs per market. R17, R18. L10, L11

**Stage 2: other currencies**

- [ ] 8. `[opus]` Exchange rates and conversion. R12 to R14. L7
- [ ] 9. `[opus]` Commission currency, migration. R15
- [ ] 10. `[opus]` E7, E8, P3, P4, full offline suite, rules, `docs/ibkr-market-data.md`, roadmap, review

Nothing here goes on `claude/fix-live-path` before its paper tests have passed.

## 10. Choices for Adam

| # | Choice | Recommendation |
|---|---|---|
| A | Which fund first | CSPX. It trades in dollars, so it works after stage 1. VUAG and VUSA track the same index and follow in stage 2 |
| B | The currency of equity and of the limits (daily loss, largest position) | Keep USD, because the limits and all US stocks are in USD. The alternative is GBP, if the account is kept in pounds and you think of the limits in pounds |
| C | When the day of the daily loss limit starts | At the first open of the day, so 08:00 London once a London strategy is active. London and New York losses of one day then count together |
| D | PC and TWS must be on and logged in by 07:15 London on trading days, for funds that trade at 08:00 | Needed for orders at the open. A run that is missed is skipped until the next day, as in the US |

## 11. Risks

- Atlas counts capital in one currency, but the account holds cash in two. A GBP purchase larger than the GBP cash makes IBKR lend the difference or refuse the order, depending on the account type. Atlas will log a warning when purchases in a currency exceed its cash there, and will not convert cash itself.
- The first minutes after 08:00 can have wide prices, because the US market that the funds follow is closed. Entries are limited to 2% from the last close, but exits at the open are not. P2 will show real fills.
- The fund's last close is from 16:30 London, and New York trades on until 21:00. The fund therefore often opens away from its last close. Atlas's backtests of the fund itself include that.
- VUSA drops by each dividend, so its traded prices show small falls that are not losses. Atlas does not record dividends. CSPX and VUAG reinvest them, so they do not have this problem.
- One CSPX share costs about 800 USD, which makes sizes coarse for a small strategy. VUAG costs about 112 GBP.
- London plans a separate [overnight venue for ETFs in 2027](https://www.lseg.com/en/media-centre/press-releases/2026/london-stock-exchange-to-launch-lse-24). Atlas only uses the regular session, so extra hours in IBKR's data must keep being cut off.
