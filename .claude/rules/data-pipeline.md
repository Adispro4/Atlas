---
paths:
  - "src/data/**"
  - "src/gateway/**"
  - "src/execution/orchestration/dispatcher.py"
  - "src/execution/universe/**"
  - "tests/**/data/**"
  - "tests/**/gateway/**"
---

# Data Pipeline — IBKR Market Data, Pacing, Schema, Aggregation & Integrity

## 1. Network Pacing — Mandatory Throttling

### 11-Second Delay (Absolute)
- Enforce **11-second minimum** between successive `reqHistoricalData` calls regardless of context.
- `research.py` (synchronous): `time.sleep(11)` after each request.
- `live.py` (async): `await asyncio.sleep(11)` — MUST NOT block the event loop.
- Insert delay AFTER each request completes (`historicalDataEnd` callback), not before.
- Max 6 concurrent `reqHistoricalData` requests (semaphore-gated).
- Historical backfill in `live.py` MUST NOT starve live tick processing.
- Log every pacing sleep at DEBUG with `[SYSTEM.DATA]`.

### IBKR Rate Limits (Context)
- Max 60 identical requests per 10-min window (Error 162).
- Max 6 same contract/exchange/tick type within 2 seconds (Error 162).
- Max 6 concurrent active requests (Error 321).

---

## 2. Date Formatting — Rigid IBKR Layout

Format: `YYYYMMDD HH:mm:ss {timezone}` where timezone is `US/Eastern`, `UTC`, or `""` (now).

- ALWAYS include explicit timezone. Empty string ONLY for current-moment queries.
- NEVER use ISO 8601, Unix timestamps, or alternative date formats.
- Validate via regex before passing to `reqHistoricalData`: `^\d{8}\s\d{2}:\d{2}:\d{2}\s(?:US/Eastern|UTC)$`

---

## 3. Data Chunking — Automatic Segmentation

### Duration/BarSize Maximum per Single Request

| barSizeSetting | Max durationStr | Chunk Window |
|----------------|----------------|--------------|
| `1 min` | `1 W` | 7-day windows |
| `5 mins` | `1 W` | 7-day windows |
| `15 mins` | `2 W` | 14-day windows |
| `30 mins` | `1 M` | 30-day windows |
| `1 hour` | `1 M` | 30-day windows |
| `1 day` | `1 Y` | 365-day windows |

- Auto-segment requests exceeding max duration into compliant chunks.
- Walk backwards from `endDateTime`, one chunk at a time with 11s pacing.
- Track last-downloaded timestamp per contract in SQLite metadata for resumable downloads.
- Deduplicate overlapping bars at chunk boundaries (timestamp as dedup key).

---

## 4. Survivorship & Bias Controls

- Request adjusted data by default (`whatToShow="TRADES"`).
- Apply split/dividend adjustment ratios before storage. Log adjustment factors.
- Retain delisted symbols with `active=False` flag — NEVER delete.
- Log `[SYSTEM.DATA] WARNING` when symbol transitions to delisted.

### Gap Detection & Logging
- Compare downloaded bar timestamps against contract's known trading schedule.
- Write gaps to `data_gaps` SQLite table: symbol, sec_type, expected_timestamp, gap_type (`missing_bar`|`missing_session`), bar_size, detected_at.
- NEVER silently interpolate or forward-fill missing bars in raw storage. Gaps flagged and left as-is until normalization.
- Log every detected gap at INFO with `[SYSTEM.DATA]`.

---

## 5. Canonical DataFrame Schema

All market data normalized to lowercase columns:

| Column | dtype | Source |
|--------|-------|--------|
| `timestamp` | `datetime64[ns, UTC]` | `bar.date` → DatetimeIndex |
| `open` | `float64` | `bar.open` |
| `high` | `float64` | `bar.high` |
| `low` | `float64` | `bar.low` |
| `close` | `float64` | `bar.close` |
| `volume` | `float64` | `float(bar.volume)` (Decimal→float at ingestion) |
| `synthetic` | `bool` (optional) | `True` for normalizer-inserted placeholder bars, `False` for real bars |

- The 5 OHLCV columns are mandatory. The `synthetic` column is optional — present after normalization, absent in raw downloaded data.
- Timestamps normalized to UTC at ingestion boundary. NEVER store non-UTC or naive timestamps.
- Set `timestamp` as DatetimeIndex when passing to `generate_signals()`.
- Validate schema before writing to Parquet or passing to strategies.
- `DataFrameAdapter.extract()` picks columns by name — it returns only the requested OHLCV column, ignoring `synthetic`.
- Zipline bundle ingest drops the `synthetic` column during compilation (bcolz format needs only OHLCV).

### Parquet Storage
- Files are named by ticker, so one ticker has one currency. `currency_conflict()` in `metadata.py` refuses bars of a second one.
- `research.py download` takes exchange and currency from `execution.listings`. A London fund needs its `primaryExchange`, or IBKR may not find it.
- Daily exchange rates for backtests come from `research.py rates` (`CASH/GBP.USD`).
- Single file per symbol per bar size: `{symbol}_{barsize}_{YYYYMMDD_HHMMSS_start}_{YYYYMMDD_HHMMSS_end}.parquet`
- Rename file after every append to reflect new end timestamp.
- Deduplicate at chunk boundaries using timestamp key.
- `metadata.sqlite` index tracks per-symbol download state.

---

## 6. Request ID Management

- Single `RequestIdDispenser` instance per process (`src/core/request_ids.py`).
- NEVER hardcode `reqId` values. NEVER reuse within a process lifetime.
- Persist last-allocated ID to SQLite on shutdown; restore on startup.
- Convention (not enforced): historical=1000+, live market data=100000+, real-time bars=200000+.

---

## 7. Live Cache — Tick-to-Bar Construction

### Architecture
- Strategies NEVER call `reqHistoricalData` for real-time updates.
- Consume streaming ticks via `reqMktData`, build OHLCV bars in memory via `BarAccumulator`.
- One accumulator per (contract, bar_period) pair. Accessed only from asyncio thread (no locking).

### Bar Construction Rules
- Build from `tickPrice` (LAST=4) and `tickSize` (LAST_SIZE=5) — actual trade prints.
- NEVER use BID/ASK for OHLCV construction unless explicitly configured.
- Maintain rolling window of completed bars (depth: `min_warmup_bars + 50` per strategy).
- Fan out completed bars to per-strategy `asyncio.Queue` via dispatcher.
- Flush final partial bar on session close or strategy deactivation.
- NEVER write live-aggregated bars to historical Parquet without explicit normalization.

### reqMktData Pattern
```python
client.reqMktData(req_id, contract, "", False, False, [])
# Empty genericTickList = standard ticks, snapshot=False, regulatorySnapshot=False
```

---

## 8. Error Code Classification — Market Data

| Code | Name | Severity | Action |
|------|------|----------|--------|
| 162 | Pacing violation | Transient | Wait 60s, retry once. Second failure → skip chunk, record gap. |
| 321 | Server validation error | Transient | Release semaphore slot, wait 30s, retry (max 3). |
| 354 | Not subscribed | Fatal (per contract) | Mark `subscription_missing`. NEVER retry. Alert operator. |
| 366 | No data found | Info | Record as expected gap. Move to next chunk. |
| 2104/2106/2158 | Farm connected | Info | Log at INFO. No action. |

- Classify every error in the `error()` callback before taking action.
- NEVER crash the download loop on any single error. Handle per-request, batch continues.

---

## 9. Multi-Timeframe Aggregation

### Atomic Baseline
- Configurable base interval (default `"5 mins"`) in `config.yaml → data.base_bar_interval`.
- ALL higher timeframes aggregated from base via deterministic OHLCV fold. Single IBKR feed only.
- NEVER hardcode `300` or `"5 mins"` as structural constant. Use configured value everywhere.
- Architecture MUST support switching to 1-min base without structural refactoring.

### OHLCV Fold Rules

| Field | Operation |
|-------|-----------|
| `timestamp` | First bar's timestamp |
| `open` | First bar's open |
| `high` | Max(all highs) |
| `low` | Min(all lows) |
| `close` | Last bar's close |
| `volume` | Sum(all volumes) |

### Fold Table (5-min base)

| Target | Base Bars Required |
|--------|-------------------|
| 15 mins | 3 |
| 1 hour | 12 |
| 4 hours | 48 |
| 1 day (RTH) | 78 (6.5h × 12) |

### Aggregation Rules
- Higher-timeframe bar NEVER visible until FINAL constituent base bar has closed.
- One aggregation buffer per (symbol, target_timeframe).
- Emit the instant final base bar closes. Reset buffer.
- Strategies CANNOT access aggregation buffer directly — only completed bars.

---

## 10. Bar Completeness & Placeholder Generation

### Completeness Gate
- NEVER expose partial/in-progress bars to strategies. Only fully closed bars visible.
- Wall-clock timer (aligned to bar boundaries) triggers closure — NOT reliant on incoming ticks alone.
- Periodic `asyncio` callback at bar period intervals forces closure even with zero ticks.
- Latest visible bar = most recently CLOSED bar. No "peeking" at current bar.
- Support bar periods as low as 60 seconds.

### Zero-Volume Placeholder Bars
When zero ticks received during a complete bar period:
- Generate synthetic bar: OHLC = previous bar's close, volume = 0.0, `synthetic = True` flag.
- Ensures perfectly sequential DatetimeIndex with no gaps.
- `synthetic` flag is auxiliary metadata — NOT passed to indicator functions via `DataFrameAdapter.extract()`.
- Log at DEBUG: `[SYSTEM.DATA] Synthetic bar generated for {symbol} at {timestamp}`.
- NEVER generate placeholders outside RTH (unless `allow_outside_rth = true`).
- NEVER use interpolation or averaging — forward-fill previous close ONLY.

### Contiguity Assertion (before passing to strategy)
```python
expected = pd.date_range(start=df.index[0], end=df.index[-1], freq=freq, tz="UTC")
missing = expected.difference(df.index)
assert len(missing) == 0
```

---

## 11. Cross-Timeframe Alignment Verification

Run on EVERY higher-timeframe bar emission:
- Verify aggregated OHLCV matches deterministic fold of constituent base bars (via `math.isclose(rel_tol=1e-10)`).
- Failure → CRITICAL log, discard corrupted bar, attempt re-aggregation, pause strategies on instrument if re-agg fails.
- Retain constituent base bars in memory until aggregated bar passes verification.
- NEVER skip for performance. Mandatory integrity gate.

---

## 12. Lookahead Prevention

### Live + Backtest
- Strategies receive ONLY completely closed bars. No partial bar access.
- Signals at bar close `t` reference data `[0..t]`. Signal APPLIED at bar `t+1` open.
- Default: backtest fills at NEXT bar's open (not same bar's close). Exception: `SAME_CLOSE` fill model (opt-in via SimulationConfig.fill_model or pipeline --execution-timing) fills at the signal bar's close price with slippage. Users should be aware this introduces look-ahead when signals are computed from the same bar's close. NEXT_OPEN remains the recommended default for unbiased backtesting.
- Indicator warmup: first valid signal at bar index N (needing N bars warmup).

### Cross-Timeframe Alignment

| Timeframe | Visibility Rule |
|-----------|----------------|
| 5-min through 4-hour | Most recent fully closed bar for that timeframe |
| Daily | Yesterday's (prior trading day's) completed bar. Today's NOT visible during session. |

---

## 13. Data Freshness & Staleness Guard

- Feed STALE if no tick received for 2× base bar interval during RTH.
- Periodic staleness check every base interval period.
- On stale detection: WARNING log → pause strategies on instrument → cancel/re-subscribe feed → if no recovery in 30s → escalate to reconnection protocol.
- NEVER allow signal generation on stale data.

---

## 14. Disconnect Recovery — 30-Second Budget

### Reconnection Sequence
1. **Immediate**: Set DISCONNECTED, pause ALL signal generation, preserve positions.
2. **Backoff**: 1s → 2s → 4s → 8s → 15s (cumulative 30s budget). Use `asyncio.to_thread()` for connect.
3. **On success**: Gap-fill via `reqHistoricalData` (11s pacing per symbol), stitch into cache.
4. **Cascading recalculation**: Re-fold ALL higher timeframes from recovered base bars. Verify cross-timeframe integrity.
5. **Resume**: Unpause strategies only after gap-fill + recalculation complete.
6. **On budget exhausted**: Escalate to global safety pause. CRITICAL Telegram alert.

---

## 15. Daily Strategy Scheduling

- Daily (`"1 day"`) strategies run once per trading day of their symbol's market, before its open, on bars up to its last completed session. No event loop, no live quotes, and never a bar of the current day.
- `execution.markets` gives `run` and `deadline` for each market, in its own time zone. Defaults: US 09:00 and 09:20 New York (deadline at most 09:25), London 07:15 and 07:45 London (at most 07:49).
- The release of each strategy gives its symbol and its `schedule`: `daily` or `weekly`. Weekly means the first session on or after `weekly_rebalance_day` of that week.
- The calendar comes from IBKR: the hours of the market's calendar symbol (SPY for the US, CSPX for London) say whether today is a trading day, and its past sessions (`whatToShow="SCHEDULE"`) say which daily bar must be the newest. No bar for that session: ask again until 5 minutes before the deadline, then send nothing and log CRITICAL.
- A start between the run time and the deadline runs at once. After the deadline the run is skipped and reported, never made up later in the day.
- Each market has its own `MorningSchedule` and task. A missing calendar or a fault in one must not stop the other.
- Symbols that a strategy only reads (`extra_symbols`) follow the calendar of their own market. Sessions of earlier dates had closed when a strategy decides, those of the same date had not. Which of their bars are checked is `new_sessions_of_other()` in `src/core/order_rules.py`, live and in the backtest. A missing or doubtful bar skips the day.
- A daily bar of the current day is unfinished until the market's `bar_final` (US 16:15, London 16:45).
- Every historical and contract request has its own request ID and its own event queue (`broker_requests.py`), so answers cannot be mixed up. A market rule answer names the rule, not the request.

---

## 16. reqHistoricalData Reference

```python
client.reqHistoricalData(
    reqId=req_id,              # From RequestIdDispenser
    contract=contract,
    endDateTime=end_dt,        # "YYYYMMDD HH:mm:ss TZ" or ""
    durationStr=duration,      # "1 Y", "1 W", "1 D", "3600 S"
    barSizeSetting=bar_size,   # "1 day", "1 min", "5 mins"
    whatToShow="TRADES",
    useRTH=1,                  # 1=regular hours, 0=all hours
    formatDate=2,              # 2=unix epoch seconds
    keepUpToDate=False,        # False for offline, True for streaming
    chartOptions=[],
)
```

### historicalData Callback
- `BarData` attributes: `date` (str), `open`/`high`/`low`/`close` (float), `volume`/`wap` (Decimal), `barCount` (int).
- Convert to canonical dict: `float(bar.volume)` at ingestion boundary.
- Collect bars until `historicalDataEnd(reqId)` fires, then assemble DataFrame.

### ibapi EWrapper Signatures (preserve exactly)
- `error(self, reqId, errorTime, errorCode, errorString, advancedOrderRejectJson="")`
- `tickPrice(self, reqId, tickType, price, attrib)` — price is float
- `tickSize(self, reqId, tickType, size)` — size is Decimal
- `historicalData(self, reqId, bar)` — bar is BarData
