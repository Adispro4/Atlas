# Design Document — Feature 2.4: Data Normalization & Gap Detection

## Overview

Feature 2.4 implements the data normalization and structural gap detection layer for the Historical Data Downloader pipeline. The primary deliverable is `src/data/historical/normalizer.py` containing the `DataNormalizer` class, supported by extensions to `MetadataIndex` (new tables: `data_gaps`, `trading_schedule`) and integration hooks in `download_service.py` and `research.py`.

The normalizer operates as a purely offline, single-contract-at-a-time processor that:
1. Parses IBKR trading hours strings into UTC session windows
2. Generates expected bar timestamps from those sessions
3. Detects structural gaps (missing bars/sessions) in stored Parquet data
4. Inserts forward-filled placeholder bars to ensure contiguous DatetimeIndex

All operations are fully offline — no network calls during normalization.

---

## Global System Integration Matrix

### Upstream Dependencies (What feeds INTO this feature)

| Source Module | Data Type | Delivery Mechanism | Format |
|---|---|---|---|
| `src/data/historical/parquet_store.py` | Stored OHLCV DataFrames | `ParquetStore.read()` direct call | `pd.DataFrame` with UTC DatetimeIndex, 5 float64 columns |
| `src/data/historical/metadata.py` | Trading schedule strings | `MetadataIndex.get_trading_schedule()` direct call | `tuple[str, str, str]` (trading_hours, liquid_hours, timezone_id) |
| `src/data/historical/download_service.py` | Normalization trigger | Direct method call post-download | `(symbol, sec_type, exchange, currency, bar_size)` parameters |
| IBKR ContractDetails (via download_service) | `tradingHours`, `liquidHours`, `timeZoneId` | Persisted to `trading_schedule` table during download | Raw IBKR strings |

### Downstream Dependencies (What CONSUMES this feature's output)

| Target Module | Data Type | Delivery Mechanism | Format |
|---|---|---|---|
| `src/data/historical/parquet_store.py` | Normalized DataFrame | `ParquetStore.write()` direct call | Canonical OHLCV DataFrame (atomic write-and-swap) |
| `src/data/historical/metadata.py` | Gap records | `MetadataIndex.record_data_gap()` direct call | Parameterised SQL INSERT |
| `research.py` | CLI output | Return value + structured logging | `NormalizationResult` dataclass |
| Future: `src/backtest/` consumers | Contiguous Parquet data | Read via `ParquetStore.read()` | Gap-free OHLCV DataFrame |

### State Mutation Map

| State Store | Table/Key | Mutation Type | Trigger |
|---|---|---|---|
| metadata.sqlite | `trading_schedule` | UPSERT | `download_service.py` persists ContractDetails on each download |
| metadata.sqlite | `data_gaps` | DELETE + INSERT (idempotent re-run) | `DataNormalizer.normalize()` execution |
| Parquet files | `{symbol}_{barsize}_{start}_{end}.parquet` | Atomic replace via `os.replace()` | Placeholder bar insertion (only when gaps exist) |
| metadata.sqlite | `download_state.use_rth` | UPDATE (per download) | `download_service.py` records useRTH flag used for each contract download |

---

## Architecture

### Module Architecture

**Files Created:**
- `src/data/historical/normalizer.py` — `DataNormalizer` class, `NormalizationResult` dataclass, `parse_trading_hours()` module-level function

**Files Modified:**
- `src/data/historical/metadata.py` — Add `trading_schedule` table, `data_gaps` table, new DDL/DML, new public methods
- `src/data/historical/download_service.py` — Add post-download normalizer invocation and trading schedule persistence
- `research.py` — Add `normalize` subcommand

**Files Consumed (read-only):**
- `src/data/historical/parquet_store.py` — `ParquetStore` (used as-is)
- `src/data/historical/models.py` — `ContractSpec`, `ContractResult` (used as-is)
- `src/core/const.py` — `VALID_BAR_SIZES`, `BAR_PERIOD_SECONDS`

### Class Hierarchy

```
DataNormalizer (composition — injected ParquetStore + MetadataIndex)
├── normalize(symbol, sec_type, exchange, currency, bar_size, start, end) → NormalizationResult
└── (private helpers for gap detection, placeholder insertion, contiguity check)

parse_trading_hours(trading_hours_str, timezone_id) → list[tuple[datetime, datetime]]
  (stateless pure function — module level)

NormalizationResult (frozen dataclass)
  success, gaps_detected, placeholders_inserted, error_message
```

### Dependency Graph

```
research.py (normalize cmd)
       │
       ▼
DataNormalizer ──────► ParquetStore (read/write)
       │
       ├──────────────► MetadataIndex (schedule + gaps)
       │
       └──────────────► parse_trading_hours() (pure function)

download_service.py
       │
       ├── persist trading_schedule via MetadataIndex
       └── normalize() after ParquetStore.write()
```

---

## Components and Interfaces

### `normalizer.py` — Public API

```python
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

    import pandas as pd

    from src.data.historical.metadata import MetadataIndex
    from src.data.historical.parquet_store import ParquetStore


@dataclass(frozen=True)
class NormalizationResult:
    """Outcome of a single contract normalization run."""

    success: bool
    gaps_detected: int
    placeholders_inserted: int
    error_message: str | None = None


def parse_trading_hours(
    trading_hours_str: str,
    timezone_id: str,
) -> list[tuple[datetime, datetime]]:
    """Parse IBKR tradingHours string into UTC session tuples.

    Parameters
    ----------
    trading_hours_str : str
        IBKR format: "YYYYMMDD:HHMM-HHMM,HHMM-HHMM;YYYYMMDD:CLOSED;..."
    timezone_id : str
        IANA timezone identifier (e.g., "US/Eastern", "US/Central").

    Returns
    -------
    list[tuple[datetime, datetime]]
        Sorted list of (start_utc, end_utc) session tuples.
        Empty list if input is malformed or timezone is invalid.
    """
    ...


class DataNormalizer:
    """Detects gaps and inserts placeholder bars for contiguous index.

    Injected dependencies: ParquetStore (read/write data),
    MetadataIndex (schedule retrieval + gap recording).

    Parameters
    ----------
    store : ParquetStore
        Atomic Parquet read/write store.
    metadata : MetadataIndex
        SQLite metadata index with trading_schedule and data_gaps tables.
    """

    def __init__(self, store: ParquetStore, metadata: MetadataIndex) -> None: ...

    def normalize(
        self,
        symbol: str,
        sec_type: str,
        exchange: str,
        currency: str,
        bar_size: str,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> NormalizationResult:
        """Run full normalization: gap detect → placeholder insert → verify.

        Parameters
        ----------
        symbol : str
            Ticker symbol.
        sec_type : str
            Security type (e.g., "STK", "FUT").
        exchange : str
            IBKR exchange string (e.g., "SMART").
        currency : str
            ISO 4217 currency code (e.g., "USD").
        bar_size : str
            IBKR bar size string (e.g., "5 mins", "1 day").
        start : datetime | None
            Optional start bound (inclusive). If None, uses DataFrame min.
        end : datetime | None
            Optional end bound (inclusive). If None, uses DataFrame max.

        Returns
        -------
        NormalizationResult
            Structured outcome with counts and success flag.

        Raises
        ------
        RuntimeError
            If contiguity verification fails after placeholder insertion.

        Notes
        -----
        Session boundary selection:
        - STK/OPT: always uses liquidHours (RTH). Never generates placeholders
          for pre/post-market or extended hours.
        - FUT: uses liquidHours by default. If download metadata indicates useRTH=0,
          uses tradingHours to match the full overnight session scope.
        """
        ...
```

### `metadata.py` — New Public Methods

```python
# --- trading_schedule API ---

def upsert_trading_schedule(
    self,
    symbol: str,
    sec_type: str,
    exchange: str,
    currency: str,
    trading_hours: str,
    liquid_hours: str,
    timezone_id: str,
) -> None:
    """UPSERT trading schedule for a contract.

    Uses ON CONFLICT ... DO UPDATE for atomic overwrite.
    Stores timezone_id alongside hours strings for parser use.
    """
    ...

def get_trading_schedule(
    self,
    symbol: str,
    sec_type: str,
    exchange: str,
    currency: str,
) -> tuple[str, str, str] | None:
    """Retrieve stored trading schedule.

    Returns
    -------
    tuple[str, str, str] | None
        (trading_hours, liquid_hours, timezone_id) or None if not found.
    """
    ...

# --- data_gaps API ---

def record_data_gap(
    self,
    symbol: str,
    sec_type: str,
    bar_size: str,
    expected_timestamp: datetime,
    gap_type: str,
) -> None:
    """Insert a data gap record (idempotent via INSERT OR IGNORE).

    Does not commit — caller must commit after batch insertion
    (use record_data_gaps_batch() for the typical normalizer flow).

    Parameters
    ----------
    gap_type : str
        One of: "missing_bar", "missing_session".

    Raises
    ------
    ValueError
        If gap_type is not in the valid set.
    """
    ...

def record_data_gaps_batch(
    self,
    symbol: str,
    sec_type: str,
    bar_size: str,
    gaps: list[tuple[datetime, str]],
) -> None:
    """Insert multiple data gap records in a single transaction (batch commit).

    Validates all gap_types upfront before any SQL. Executes INSERT OR IGNORE
    for each gap, then commits ONCE at the end. This provides performance
    compliance with NFR-1 for contracts with many gaps.

    Parameters
    ----------
    gaps : list[tuple[datetime, str]]
        List of (expected_timestamp, gap_type) tuples to insert.

    Raises
    ------
    ValueError
        If any gap_type is not in {"missing_bar", "missing_session"} (checked
        before any SQL execution).
    """
    ...

def delete_data_gaps(
    self,
    symbol: str,
    sec_type: str,
    bar_size: str,
) -> None:
    """Delete all data_gaps records for the given contract.

    Called before re-running gap detection for idempotent results.
    """
    ...

def get_data_gaps(
    self,
    symbol: str,
    sec_type: str,
    bar_size: str,
) -> list[sqlite3.Row]:
    """Query data gaps for a contract, ordered by expected_timestamp ASC.

    Returns empty list if no gaps exist.
    """
    ...
```

### `research.py` — `normalize` Subcommand

```
research.py normalize --symbols AAPL,MSFT --bar-size "5 mins" --sec-type STK
                      --exchange SMART --currency USD
                      [--start YYYYMMDD] [--end YYYYMMDD]
```

- `--symbols`: Comma-separated, required
- `--bar-size`: Required IBKR bar size string
- `--sec-type`: Default "STK"
- `--exchange`: Default "SMART"
- `--currency`: Default "USD"
- `--start`, `--end`: Optional date range filters
- Exit code 0: all symbols succeeded or gracefully skipped
- Exit code 1: one or more unrecoverable errors, or `--start > --end`

---

## Data Models

### Database Schema: `trading_schedule` Table

```sql
CREATE TABLE IF NOT EXISTS trading_schedule (
    symbol        TEXT NOT NULL,
    sec_type      TEXT NOT NULL,
    exchange      TEXT NOT NULL,
    currency      TEXT NOT NULL,
    trading_hours TEXT NOT NULL,
    liquid_hours  TEXT NOT NULL,
    timezone_id   TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    PRIMARY KEY (symbol, sec_type, exchange, currency)
);
```

**DML — Upsert:**
```sql
INSERT INTO trading_schedule
    (symbol, sec_type, exchange, currency, trading_hours, liquid_hours, timezone_id, updated_at)
VALUES (?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (symbol, sec_type, exchange, currency)
DO UPDATE SET
    trading_hours = excluded.trading_hours,
    liquid_hours  = excluded.liquid_hours,
    timezone_id   = excluded.timezone_id,
    updated_at    = excluded.updated_at;
```

**DML — Select:**
```sql
SELECT trading_hours, liquid_hours, timezone_id
FROM   trading_schedule
WHERE  symbol = ? AND sec_type = ? AND exchange = ? AND currency = ?
LIMIT  1;
```

### Database Schema: `data_gaps` Table

```sql
CREATE TABLE IF NOT EXISTS data_gaps (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol             TEXT NOT NULL,
    sec_type           TEXT NOT NULL,
    bar_size           TEXT NOT NULL,
    expected_timestamp TEXT NOT NULL,
    gap_type           TEXT NOT NULL,
    detected_at        TEXT NOT NULL,
    UNIQUE(symbol, sec_type, bar_size, expected_timestamp, gap_type)
);

CREATE INDEX IF NOT EXISTS idx_data_gaps_contract
    ON data_gaps(symbol, sec_type, bar_size);
```

**DML — Insert (idempotent, batch pattern):**
```sql
-- Called N times within a single transaction (no per-insert commit).
-- The normalizer calls record_data_gaps_batch() which commits ONCE after all inserts.
INSERT OR IGNORE INTO data_gaps
    (symbol, sec_type, bar_size, expected_timestamp, gap_type, detected_at)
VALUES (?, ?, ?, ?, ?, ?);
```

**DML — Delete for re-run:**
```sql
DELETE FROM data_gaps
WHERE symbol = ? AND sec_type = ? AND bar_size = ?;
```

**DML — Query:**
```sql
SELECT * FROM data_gaps
WHERE symbol = ? AND sec_type = ? AND bar_size = ?
ORDER BY expected_timestamp ASC;
```

### Valid `gap_type` Values

| Value | Meaning |
|---|---|
| `missing_bar` | Individual bars absent within a session that has at least one bar |
| `missing_session` | ALL expected bars within a session are absent |

### `NormalizationResult` Dataclass

```python
@dataclass(frozen=True)
class NormalizationResult:
    success: bool
    gaps_detected: int
    placeholders_inserted: int
    error_message: str | None = None
```

### Trading Hours Parser — Input/Output Format

**Input format** (from IBKR `ContractDetails.tradingHours`):
```
20090507:0700-1830,1830-2330;20090508:CLOSED;20090509:0700-1830
```

- Semicolon-delimited date segments
- Each segment: `YYYYMMDD:` followed by comma-delimited time ranges or `CLOSED`
- Time ranges: `HHMM-HHMM` (local exchange time)
- Overnight sessions: end < start means crosses midnight (e.g., `1800-1700`)

**Output format:**
```python
[
    (datetime(2009, 5, 7, 11, 0, tzinfo=UTC), datetime(2009, 5, 7, 22, 30, tzinfo=UTC)),
    (datetime(2009, 5, 7, 22, 30, tzinfo=UTC), datetime(2009, 5, 8, 3, 30, tzinfo=UTC)),
    (datetime(2009, 5, 9, 11, 0, tzinfo=UTC), datetime(2009, 5, 9, 22, 30, tzinfo=UTC)),
]
```

### Expected Timestamp Generation Algorithm

Given parsed sessions and a `bar_size`:
1. Determine session source based on sec_type and download metadata:
   - STK / OPT: always parse `liquid_hours` (RTH only — no pre/post-market placeholders)
   - FUT: check `use_rth` flag from download metadata:
     - If use_rth=1 (default): parse `liquid_hours`
     - If use_rth=0: parse `trading_hours` (full session including overnight)
   - If session source mismatches the downloaded data scope, log WARNING and skip gap detection
2. Look up `bar_period_seconds` from `BAR_PERIOD_SECONDS` constant in `src/core/const.py` (e.g., "5 mins" → 300s)
3. For each session `(start_utc, end_utc)`:
   - Generate timestamps at `bar_period_seconds` intervals from `start_utc` up to (but not including) `end_utc`
   - For "1 day" bar_size: one timestamp per trading day (the session start)
4. Filter to only timestamps within the DataFrame's stored date range (`df.index.min()` to `df.index.max()`)
5. Return as a sorted `pd.DatetimeIndex`

---

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system — essentially, a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*

#### Property Reflection Summary

After prework analysis, properties were consolidated:
- Requirements 2.1+2.2+2.3 merged into one parser correctness property (generator covers normal, CLOSED, and overnight inputs)
- Requirements 3.1+3.2+3.4 merged into one gap detection property (generation + detection + classification)
- Requirement 2.5 (UTC output) subsumed by Property 1
- Requirement 2.6 (determinism) dropped — trivially true for any pure function
- Requirement 4.5 (schema invariant) dropped — enforced by `ParquetStore._validate_schema()`
- Requirement 3.7 (re-run idempotency) subsumed by Properties 6 and 10
- Requirement 9.2/9.4 subsumed by Property 10

### Property 1: Trading hours parser produces valid UTC session tuples

*For any* valid IBKR trading hours string (including segments with normal sessions, CLOSED markers, and overnight sessions crossing midnight) and any valid IANA timezone_id, `parse_trading_hours()` SHALL return a sorted list of `(start_utc, end_utc)` tuples where every tuple satisfies `start_utc < end_utc` and both datetimes are UTC-aware. CLOSED segments contribute zero tuples. Overnight sessions (end time < start time in local time) produce a single tuple spanning two calendar days.

**Validates: Requirements 2.1, 2.2, 2.3, 2.5**

### Property 2: Malformed parser input returns empty list

*For any* trading hours string that does not conform to the semicolon-delimited IBKR format, OR any timezone_id that is empty, None, or not resolvable to a valid IANA timezone, `parse_trading_hours()` SHALL return an empty list without raising an exception.

**Validates: Requirements 2.4**

### Property 3: Gap detection correctness

*For any* stored DataFrame and parsed trading sessions, the set of detected gaps SHALL equal the set difference of expected timestamps (generated at bar-period intervals within session windows, bounded by the DataFrame's min/max index) minus actual timestamps present in the DataFrame index. Gaps where ALL expected bars in a session are absent SHALL be classified as `missing_session`; gaps where some bars are present SHALL be classified as `missing_bar`.

**Validates: Requirements 3.1, 3.2, 3.4**

### Property 4: Normalization produces contiguous index

*For any* DataFrame with structural gaps (missing expected timestamps within the first-to-last actual bar range), after normalization ALL expected timestamps within that range SHALL be present in the output DataFrame's index.

**Validates: Requirements 4.1, 4.7**

### Property 5: Placeholder bars use forward-fill construction

*For any* placeholder bar inserted during normalization, the bar's open, high, low, and close values SHALL all equal the immediately preceding bar's close price, and volume SHALL equal 0.0.

**Validates: Requirements 4.2, 4.4**

### Property 6: data_gaps insert idempotency

*For any* valid data gap record (symbol, sec_type, bar_size, expected_timestamp, gap_type), inserting the same record twice via `record_data_gap()` SHALL result in exactly one row in the `data_gaps` table for that composite key.

**Validates: Requirements 5.4, 9.5**

### Property 7: data_gaps query ordering

*For any* set of data gap records inserted with arbitrary expected_timestamp values, `get_data_gaps()` SHALL return them ordered by `expected_timestamp` ascending.

**Validates: Requirements 5.5**

### Property 8: Invalid gap_type rejection

*For any* string value not in the set `{"missing_bar", "missing_session"}`, calling `record_data_gap()` with that value as `gap_type` SHALL raise `ValueError` before any SQL is executed.

**Validates: Requirements 5.6**

### Property 9: Trading schedule upsert round-trip

*For any* valid trading schedule data (symbol, sec_type, exchange, currency, trading_hours, liquid_hours, timezone_id), calling `upsert_trading_schedule()` followed by `get_trading_schedule()` with the same key SHALL return a tuple containing the identical trading_hours, liquid_hours, and timezone_id values that were stored.

**Validates: Requirements 6.3, 6.4**

### Property 10: Normalization idempotency

*For any* DataFrame, applying the normalizer twice consecutively SHALL produce a DataFrame with identical row count, identical index values, and identical OHLCV cell values (within float64 representation) as applying it once.

**Validates: Requirements 9.1, 9.2, 9.4**

### Property 11: Original bars preserved unchanged

*For any* normalization run, all timestamps that existed in the original input DataFrame SHALL retain their exact open, high, low, close, and volume values in the normalized output DataFrame — no original bar is removed, reordered, or altered.

**Validates: Requirements 9.3**

---

## Error Handling

### Error Handling Matrix

| Error Condition | Classification | Source | Recovery Action |
|---|---|---|---|
| Trading schedule not found for contract | WARNING | `DataNormalizer.normalize()` | Skip gap detection/placeholder insertion; return `NormalizationResult(success=True, gaps_detected=0, ...)` |
| `tradingHours` string malformed/unparseable | WARNING | `parse_trading_hours()` | Return empty session list; normalizer skips gap detection |
| `timezone_id` invalid (not resolvable) | WARNING | `parse_trading_hours()` | Return empty session list; normalizer skips gap detection |
| No stored Parquet data for contract | WARNING | `DataNormalizer.normalize()` | Return `NormalizationResult(success=True, gaps_detected=0, ...)` |
| Gap before first actual bar (no preceding bar for forward-fill) | WARNING | `DataNormalizer.normalize()` | Skip placeholder insertion for leading gaps; continue with remaining gaps |
| Contiguity verification fails post-insertion | ERROR → Exception | `DataNormalizer.normalize()` | Do NOT write to disk; raise `RuntimeError`; caller catches and logs |
| Invalid `gap_type` passed to `record_data_gap()` | ValueError (immediate) | `MetadataIndex.record_data_gap()` | Raise before SQL execution |
| SQLite database error during gap insert | Propagate immediately | `MetadataIndex.record_data_gap()` | Re-raise the database exception (Req 6.4) |
| `ParquetStore.write()` fails (OSError, ValueError) | Propagate | `DataNormalizer.normalize()` | Exception propagates to caller |
| Normalizer exception during post-download hook | WARNING (caught) | `download_service.py` | Catch, log, continue batch; normalization failure is non-fatal |
| `--start` after `--end` in CLI | ERROR → exit(1) | `research.py normalize` | Reject immediately before processing |
| No Parquet data for symbol in CLI batch | WARNING | `research.py normalize` | Log, skip symbol, continue remaining |

### Exception Hierarchy

```
RuntimeError
  └── raised by DataNormalizer when contiguity verification fails

ValueError
  └── raised by MetadataIndex.record_data_gap() for invalid gap_type
  └── raised by ParquetStore._validate_schema() if DataFrame is malformed

sqlite3.Error (propagated)
  └── database locked, I/O error during gap recording

OSError (propagated)
  └── Parquet write failure (disk full, permissions)
```

---

## Testing Strategy

### Property-Based Testing

**Library:** `hypothesis` (already present in the project — `.hypothesis/` directory exists)

**Configuration:** Minimum 100 examples per property test (`@settings(max_examples=100)`)

**Tag format:** Each test tagged with `# Feature: data-normalization-gap-detection, Property N: <text>`

**Properties to implement as Hypothesis tests:**

| Property | Generator Strategy | Key Assertions |
|---|---|---|
| 1: Parser correctness | Generate valid IBKR format strings with random dates, times, CLOSED markers, overnight ranges; pick from known IANA timezones | Output sorted, start < end, all UTC |
| 2: Malformed parser input | Generate strings missing colons, invalid dates, random garbage; generate invalid timezone strings | Output is empty list |
| 3: Gap detection | Generate random sessions + bar_size, build DataFrames with random rows removed | Detected gaps == expected - actual; classification correct |
| 4: Contiguous index | Generate DataFrames with random gaps within trading sessions | Post-normalization index has no missing expected timestamps |
| 5: Forward-fill construction | Generate DataFrames with gaps preceded by known bars | Each placeholder: OHLC == prev close, volume == 0.0 |
| 6: Insert idempotency | Generate random gap records, insert each twice | Count per composite key is always 1 |
| 7: Query ordering | Insert gaps with random timestamps | Query result is sorted ascending |
| 8: Invalid gap_type | Generate random strings excluding the 2 valid values | ValueError raised |
| 9: Schedule round-trip | Generate random strings for schedule fields | get() returns exact values from upsert() |
| 10: Idempotency | Generate random DataFrames with gaps, normalize twice | Second output identical to first |
| 11: Originals preserved | Generate DataFrames, normalize | All original index+values unchanged |

### Unit Tests (Example-Based)

| Test | Validates | Key Cases |
|---|---|---|
| `test_upsert_schedule_with_none_fields` | Req 1.2 | None/empty trading_hours stored as NULL |
| `test_get_schedule_not_found` | Req 7.5 | Returns None for non-existent key |
| `test_normalize_no_parquet_data` | Req 9.4 | Returns success with 0 gaps, logs WARNING |
| `test_normalize_no_schedule` | Req 1.4 | Skips gap detection, logs WARNING |
| `test_leading_gaps_skipped` | Req 4.3 | No placeholders before first actual bar |
| `test_no_write_when_no_gaps` | Req 4.9 | ParquetStore.write() not called |
| `test_contiguity_failure_raises` | Req 4.8 | RuntimeError raised, no disk write |
| `test_cli_start_after_end` | Req 8.6 | Exit code 1 |
| `test_cli_normalize_basic` | Req 8.1 | Arguments parsed correctly |
| `test_download_service_calls_normalizer` | Req 7.1 | Called on success/partial |
| `test_download_service_skips_normalizer` | Req 7.2 | Not called on failed/skipped |
| `test_normalizer_exception_non_fatal` | Req 7.3 | Download continues after normalizer error |

### Integration Tests

| Test | Validates | Description |
|---|---|---|
| `test_end_to_end_normalization` | Reqs 3, 4 | Store data with known gaps → normalize → read back → verify contiguous |
| `test_manual_normalize_cli` | Req 8 | Invoke `research.py normalize` via subprocess, verify output |
| `test_post_download_normalization` | Req 7 | Mock TWS download → verify normalizer called + result propagated |

### Test File Locations

```
tests/unit/data/historical/test_normalizer.py       — Property + unit tests for DataNormalizer
tests/unit/data/historical/test_schedule_parser.py  — Property + unit tests for parse_trading_hours
tests/unit/data/historical/test_metadata_gaps.py    — Property + unit tests for data_gaps/trading_schedule
tests/integration/data_pipeline/test_normalization_pipeline.py — Integration tests
```

---

## Anti-Overengineering Compliance

### Scope Confirmation
- Initial target scope: 10 instruments (architecture does not preclude scaling to 100+)
- Maximum concurrent strategies: N/A (offline processing)
- Single operator (no multi-tenant)
- Single broker (IBKR only)
- Deployment targets: Windows local host AND headless Linux VPS

### Technology Constraints Verified
- [x] Native host Python venv (no Docker, no containers)
- [x] Cross-platform compatible (Windows + Linux VPS). `pathlib.Path` for all paths.
- [x] All paths use `pathlib.Path` (no hardcoded OS-specific strings)
- [x] SQLite for all persistence (no PostgreSQL, no Redis)
- [x] YAML for configuration (no etcd, no config servers)
- [x] asyncio for concurrency — N/A (synchronous offline processing)
- [x] Single-process architecture (no microservices)
- [x] Direct Python imports for module communication (no RPC)
- [x] File-based logging (no ELK stack)
- [x] Headless-capable (no GUI dependencies)

### Complexity Budget
- [x] No abstract factory patterns — single `DataNormalizer` class
- [x] No plugin discovery mechanisms
- [x] No generic middleware chains — explicit function calls
- [x] No event bus abstractions — direct method calls
- [x] No ORM layers — raw SQLite with parameterised SQL
- [x] No multi-broker abstractions

---

## MTF/Risk/Data Guardrails Checklist

| Check | Status | Notes |
|---|---|---|
| UTC Normalization | ✅ PASS | All timestamps stored and processed in UTC. `parse_trading_hours()` converts local → UTC at parse boundary. |
| Contiguous Index | ✅ PASS | Primary purpose of this feature. Placeholder bars ensure no gaps in DatetimeIndex. |
| Parquet Filename Metadata | ✅ PASS | Uses existing `ParquetStore.write()` which auto-renames files with time range. |
| Closed Bars Only | ✅ N/A | Feature operates on offline stored data, not live streaming bars. |
| Cross-Timeframe Verification | ✅ N/A | Single bar_size per normalization run; no multi-timeframe aggregation. |
| Staleness Guard | ✅ N/A | Offline processing; no live data staleness concern. |
| Janus Inbound / Direct Outbound | ✅ N/A | No TWS connection during normalization (NFR-4: offline isolation). |
| Decimal Money Path | ✅ N/A | No monetary calculations in normalizer. |
| Write-Ahead Order Audit | ✅ N/A | No orders submitted. |

---

## Design Decisions & Rationale

| Decision | Rationale |
|---|---|
| `parse_trading_hours()` as module-level function (not a class) | Stateless pure function; no state to encapsulate. Single responsibility met without class overhead. |
| `DataNormalizer` receives injected `ParquetStore` + `MetadataIndex` | Composition over inheritance; testable in isolation with mocks. |
| `trading_schedule` as separate table (not in `download_state`) | Avoids redundancy: one schedule per (symbol, sec_type, exchange, currency) vs. N rows per bar_size in download_state. |
| `timezone_id` stored in `trading_schedule` | Required for the parser to convert local exchange times to UTC. Not available at normalization time otherwise. |
| DELETE + INSERT pattern for re-runs (instead of UPSERT per gap) | Simpler idempotency: wipe slate clean, re-detect. UNIQUE constraint as safety net for any edge cases. |
| `NormalizationResult` as frozen dataclass | Immutable value object; no Pydantic needed (internal data flow, not trust boundary). |
| Single contract at a time (NFR-2) | Memory efficiency; no parallel DataFrame loading. |
| `bar_period_seconds` derived from `bar_size` string | Uses `BAR_PERIOD_SECONDS` constant from `src/core/const.py` for bar_size → seconds mapping. Avoids fragile string parsing; single source of truth shared with other modules. |
| `liquidHours` as default session source (not `tradingHours`) | Prevents spurious placeholder generation for pre/post-market periods. Downloads use `useRTH=1` by default; gap detection scope must match download scope. Futures allow override for overnight session coverage. |
