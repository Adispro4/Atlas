# IBKR Market Data Configuration Notes

Account-specific settings and implications for the live data pipeline and integration tests.
Last updated: 2026-12-30.

---

## Account Profile

| Field | Value |
|-------|-------|
| Account base | IBKR UK |
| Paid US consolidated NBBO | No |
| Free streaming package | US Real-Time Non-Consolidated Streaming Quotes (Cboe One + IEX) |
| Market Data API Acknowledgement | Signed in Client Portal (required for API streaming) |
| Account equity | Satisfies $500 USD market data minimum |

---

## reqMarketDataType Setting

| Type | Value | What it does | When to use |
|------|-------|-------------|-------------|
| Live | `1` | Streams real-time top-of-book quotes from Cboe One / IEX | **Requires paid API market data subscription** — error 10089 without it |
| Frozen | `2` | Last available price when market is closed | Post-market mark-to-market only |
| Delayed | `3` | 15-minute delayed periodic snapshots | **Default for this project** — works with the free non-consolidated feed via API |
| Frozen delayed | `4` | Delayed + frozen | Not useful for this project |

**Current setting across all integration tests: `reqMarketDataType(3)` (delayed).**

Discovery (2026-09-24): `reqMarketDataType(1)` (live) returns error 10089:
*"Requested market data requires additional subscription for API."*
The free Cboe One/IEX non-consolidated stream is available in the TWS GUI but
requires a separate paid API market data subscription to stream via the API.
Delayed data (type 3) works without the paid subscription and is sufficient
for integration test verification (proves the subscription pipeline works).

---

## Account currency and cash

Checked on paper TWS on 30 December 2026. The account's base currency is GBP. `reqAccountUpdates` sends
`NetLiquidation` in GBP only, and `CashBalance` for each currency held plus `BASE`, the total. `GBP.USD` comes from
IDEALPRO as `MIDPOINT` bars, free of charge and without the 15 minutes of delay.

## Funds listed in London

| Symbol | exchange | primaryExchange | Currency | Smallest commission quoted by TWS |
|--------|----------|-----------------|----------|-----------------------------------|
| CSPX | SMART | LSEETF | USD | 4.00 USD |
| VUAG | SMART | LSEETF | GBP | 3.00 GBP |
| VUSA | SMART | LSEETF | GBP | 3.00 GBP by the price list |

- SMART finds CSPX only with the listing exchange. VUSA is also listed in Amsterdam in EUR.
- Daily bars need no subscription. Two years of them were downloaded for each fund.
- Listings are set in `execution.listings`. Downloads, backtests and live trading all use them.
- IBKR's [fixed prices](https://www.interactivebrokers.co.uk/en/pricing/commissions-stocks.php) are 0.05% of the value,
  at least 3.00 GBP or 4.00 USD. They are the defaults of `backtest.london_costs`.

### Hours and calendar

- The regular session is 08:00 to 16:30 London time. IBKR reports the hours of these funds as 09:00 to 17:50 in time
  zone `MET`, so Atlas keeps only the part inside the regular session (`src/execution/orders/trading_hours.py`).
- London's holidays differ from New York's: London was closed on 28 December 2026. 31 December is a half day.
- Live trading takes London's hours and past sessions from CSPX. Backtests take `XLON` from `exchange_calendars`.

### Price steps

- `minTick` is not the price step (VUAG: `minTick` 0.0001, step 0.02 at 112). The steps depend on the price and come
  from a market rule. Contract details list `validExchanges` and `marketRuleIds` in the same order, and Atlas asks for
  the rule of `SMART` with `reqMarketRule`.
- Steps at the prices of 29 December 2026: CSPX 0.01, VUAG 0.02, VUSA 0.0025.

### Paper test at the London open, 31 December 2026

- The account may buy CSPX and VUAG. Each order cost what the table above says.
- `DAY` limit orders sent at 07:42 filled at 08:00:15 (VUAG, 111.80) and 08:00:24 (CSPX, 790.70), both at the first
  traded price of the day.
- `MTL` with `AUC` was refused with code 202, "No auction exchange available and not able to simulate". Paper accounts
  [do not support auction orders](https://www.interactivebrokers.co.uk/support/faq/content/limitations-paper-trading-account-35807733),
  so this says nothing about a live account.
- **Paper TWS fills London orders badly without live data.** Sells of CSPX 1% to 5% below the market did not fill in 37
  minutes, and a market order took 14 and a half, while buyers were bidding all the time. A VUAG sell filled after 26 seconds,
  after two others had waited a minute each. IBKR names a missing live subscription as one reason for
  [delays on paper](https://www.interactivebrokers.co.uk/support/faq/content/there-delays-paper-trading-execution-730713281).
- For a sell 5% below the market IBKR sent code 2161: it first caps such a limit about 2% from the market.

### Trading activity

60 sessions to 30 December 2026. Spreads are the median of five days around Christmas.

| | CSPX | VUAG | VUSA |
|---|---|---|---|
| Median value traded in a day | 43.7 million USD | 5.4 million GBP | 1.5 million GBP |
| Spread | 0.013% | 0.036% | 0.027% |
| Price history from | January 2017 | May 2019 | May 2012 |

CSPX is the substitute for SPY (Adam, 31 December 2026), because of its volume and its spread. It trades in dollars, so
an account that holds only pounds borrows them from IBKR and pays interest until the money is converted. VUAG trades in
pounds, and its lower price allows more exact sizes.

### Still open

- A market order for the day sent before 08:00 (`Market.opening_exit` in `src/core/markets.py`).
- Both this and the sells wait for a live LSE subscription, which Adam deferred (`docs/backlog.md`).
- `python -m tools.london_open check --log check.jsonl` asks TWS what each order would cost and places none.
  `run --log run.jsonl` trades on a paper account, and starts between 07:00 and 07:47 in London.

---

## Orders that wait for a level, 31 December 2026

Paper TWS, sent at 08:56 New York time as `STP LMT` day orders with stop-loss and target attached:

- AAPL with a level 3% below the last price waited through the time before the open and filled at 339.82 at 09:30:04.
- MSFT with a level 10% above the last price was still waiting at 09:32 with its stop-loss and target.
- During trading, `STP LMT` and plain `STP` entries were accepted with stop-loss and target. Levels below the market filled at once, two of three levels 0.03% above it filled within three minutes (KO 93.75 for a level of 93.74, CSCO 137.13 for 137.08), and a level 10% above waited.
- The entries that still waited were cancelled when Atlas ended with `leave_orders_on_exchange: false`. With the default they stay at IBKR until the close.
- So a stop order sent before the open sleeps until regular hours, as `docs/specs/stop-entries/spec.md` assumes.

## Contract Configuration: `primaryExch` Field

### What it does

When `exchange="SMART"`, IBKR's smart router selects the best execution venue. Setting `primaryExchange` tells SMART which listing exchange the instrument belongs to. Without it, SMART may route to a venue that doesn't carry the non-consolidated free stream, or may resolve the wrong instrument for symbols that exist on multiple exchanges.

**IMPORTANT**: The ibapi `Contract` attribute is `primaryExchange` (camelCase), NOT `primaryExch`. Setting `c.primaryExch = "NASDAQ"` silently creates a new Python attribute that ibapi ignores — the contract's `primaryExchange` field remains empty. This bug was discovered 2026-09-24 and affected all integration tests.

### Current settings

| Symbol | secType | exchange | primaryExch | Rationale |
|--------|---------|----------|-------------|-----------|
| AAPL | STK | SMART | NASDAQ | AAPL is listed on NASDAQ. SMART routes to Cboe One / IEX for price discovery. |
| MSFT | STK | SMART | NASDAQ | MSFT is listed on NASDAQ. Same routing. |
| GOOG | STK | SMART | NASDAQ | Alphabet Class C listed on NASDAQ. |
| SPY | STK | SMART | ARCA | SPY ETF listed on NYSE Arca. |
| EUR.USD | CASH | IDEALPRO | *(not set)* | FX contracts don't use primaryExch — IDEALPRO is the direct venue. |

### Implications of omitting `primaryExch`

- **Ambiguous symbol resolution**: Some symbols exist on multiple exchanges (e.g., "VALE" could be NYSE or BVMF). Without `primaryExch`, IBKR may return contract details for the wrong listing or reject the request with error 200 ("No security definition has been found").
- **Suboptimal routing**: SMART without `primaryExch` still works for unambiguous US symbols like AAPL, but ibapi samples consistently recommend setting it for clarity.
- **No impact on data quality**: The free Cboe One / IEX stream delivers the same top-of-book quotes regardless of `primaryExch`. The field affects order routing, not data feed selection.

### Recommendation

Always set `primaryExch` for US equities. The ibapi sample `USStockWithPrimaryExch()` in `pythonclient/Testbed/ContractSamples.py` demonstrates this as the canonical pattern for SMART-routed stocks.

---

## Free Data Feed Characteristics

### What you get (Cboe One + IEX)

- **Real-time** top-of-book bid/ask/last from Cboe One and IEX venues.
- **Tick types received**: `tickPrice` (1=bid, 2=ask, 4=last), `tickSize` (0=bid_size, 3=ask_size, 5=last_size).
- **Streaming**: Continuous during market hours (not periodic snapshots).
- **Coverage**: US-listed stocks and ETFs.
- **Spread**: May be wider than consolidated NBBO since only two venues contribute.

### What you don't get

- **Consolidated NBBO**: The best bid across ALL exchanges. Requires a paid subscription.
- **Level 2 / depth of book**: Requires exchange-specific subscriptions.
- **Options data**: Requires OPRA subscription.
- **Futures data**: Requires exchange-specific subscriptions (CME, CBOT, etc.).

### FX data (EUR.USD etc.)

- **Free on all IBKR accounts** — no subscription needed.
- **Streams 24/5**: Sunday 17:00 ET to Friday 17:00 ET.
- Uses `exchange="IDEALPRO"` (not SMART).
- No `primaryExch` needed.

---

## Historical Data

`reqHistoricalData` works independently of the streaming subscription. Historical bar data is available for any instrument the account can trade, subject to IBKR pacing limits (11-second delay between requests, 6 concurrent max). The `whatToShow="TRADES"` parameter returns trade-based OHLCV regardless of whether you have a live streaming subscription for that instrument.

Options (checked on paper TWS, 29 December 2026):

- **IBKR has no daily bars of option contracts.** It answers with error 162, "No data of type EODChart". Hourly bars work, so build daily bars from those.
- **Implied volatility history** (`whatToShow="OPTION_IMPLIED_VOLATILITY"`) works for the underlying stock.

London-listed ETFs (checked on paper TWS, 29 December 2026): two years of daily bars of CSPX (USD), VUAG and VUSA (both GBP) download without a subscription. CSPX is found through SMART only with `primaryExchange="LSEETF"`. `minTick` is not their price step, which comes from `reqMarketRule`. `OPG` orders are not offered. Details: `docs/specs/london-etfs/spec.md`.

---

## Error Codes to Watch

| Code | Meaning | Action |
|------|---------|--------|
| 354 | "Not subscribed to streaming market data" | Check `reqMarketDataType` setting — you may be requesting live data for an instrument you don't have a subscription for. |
| 200 | "No security definition has been found" | Add `primaryExch` to the contract or check symbol/secType/currency. |
| 504 | "Not connected" | Socket died. Gateway reconnection loop handles this. |
| 162 | "Historical market data pacing violation" | Respect the 11-second delay between `reqHistoricalData` calls. |
| 162 | "No data of type ..." | IBKR does not offer this data. Asking again does not help. |
| 2104/2106/2158 | "Market data farm connected" | Informational — no action needed. |
