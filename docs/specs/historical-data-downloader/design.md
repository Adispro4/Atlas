# Design Document — Historical Data Downloader

## Overview

The Historical Data Downloader is an offline OHLCV ingestion pipeline composed of three collaborating classes operating exclusively within the `research.py` entry point. It fetches chunked bar data from IBKR via the existing `ResearchClient`, writes to Parquet files with time-period metadata filenames, and tracks state in a SQLite metadata index. The system is fully synchronous (blocking), uses constructor injection for all dependencies, and produces Parquet files readable by downstream backtesting consumers.

---

## Architecture

```mermaid
graph TD
    subgraph research.py
        A[Operator CLI] -->|contract specs + date range| B[HistoricalDownloader]
    end

    B -->|fetch_historical_data| C[ResearchClient]
    C -->|bars| B
    B -->|canonical DataFrame| D[ParquetStore]
    B -->|state updates| E[MetadataIndex]
    D -->|read/write| F[Parquet Files]
    E -->|read/write| G[metadata.sqlite]

    subgraph "Downstream Consumers (Future)"
        H[VectorbtAdapter]
        I[ZiplineBundle]
    end
    F --> H
    F --> I
    G --> J[DataNormalizer - Feature 2.3]
```

---

## Global System Integration Matrix

### Upstream Dependencies (What feeds INTO this feature)

| Source Module | Data Type | Delivery Mechanism | Format |
|---|---|---|---|
| `src/data/research_client.py` | Raw OHLCV bar dicts | Direct method call (`fetch_historical_data`) | `list[dict]` with canonical keys |
| `src/core/request_ids.py` | Request IDs | Injected into ResearchClient at construction | `int` via `RequestIdDispenser.next()` |
| `src/core/config.py` | Storage path, IBKR config | Constructor injection (validated `SystemConfig`) | `pathlib.Path` resolved from config |
| `config/config.yaml` | `storage.historical_data_path` | Loaded by `load_and_validate_config()` | `str` → resolved to absolute `Path` |

### Downstream Dependencies (What CONSUMES this feature's output)

| Target Module | Data Type | Delivery Mechanism | Format |
|---|---|---|---|
| `src/backtest/vectorbt_screener.py` (Feature 3.1) | Parquet files | Direct `pd.read_parquet()` file read | Canonical OHLCV DataFrame |
| `src/backtest/zipline_bundle_ingest.py` (Feature 3.2) | Parquet files | Direct `pd.read_parquet()` file read | Canonical OHLCV DataFrame |
| `src/data/historical/normalizer.py` (Feature 2.3) | MetadataIndex + Parquet | Direct import of `MetadataIndex` and `ParquetStore` | SQLite queries + DataFrame |
| Future live gap-fill (Feature 4.1) | MetadataIndex schema | Schema reuse (same `download_gaps` table) | SQLite |

### State Mutation Map

| State Store | Table/Key | Mutation Type | Trigger |
|---|---|---|---|
| `metadata.sqlite` | `download_state` | UPSERT last_downloaded_ts | After each successful chunk write |
| `metadata.sqlite` | `download_gaps` | INSERT | On chunk failure (skip) or error 366 |
| `metadata.sqlite` | `contract_status` | UPDATE active flag | On error 354 or delisting detection |
| Parquet files | `{sec_type}/{symbol}/{bar_size}/` | CREATE/REPLACE (atomic) | After merge+dedup of new bars |

---

## Module Architecture

### File Layout

```
src/data/historical/
├── __init__.py          # Package exports: HistoricalDownloader, ParquetStore, MetadataIndex
├── downloader.py        # HistoricalDownloader orchestrator class
├── parquet_store.py     # ParquetStore read/write/append/rename logic
├── metadata.py          # MetadataIndex SQLite state tracker
└── models.py            # Pydantic ContractSpec discriminated union + BatchResult

src/core/
└── const.py             # MODIFIED: add MAX_DURATION_MAP, DURATION_STR_MAP, VALID_BAR_SIZES

tests/unit/data/historical/
├── __init__.py
├── test_downloader.py
├── test_parquet_store.py
├── test_metadata.py
└── test_models.py

tests/integration/data/historical/
├── __init__.py
└── test_live_download.py   # @pytest.mark.live_connection

tests/conftest.py           # MODIFIED: register live_connection marker, --run-live flag
```

### Class Hierarchy (Flat — Zero Inheritance)

```
HistoricalDownloader     → orchestrates chunked retrieval, pacing, error handling
ParquetStore             → Parquet read/write/append with atomic rename
MetadataIndex            → SQLite state tracking (download state, gaps, status)
ContractSpec             → Pydantic discriminated union (EquitySpec | OptionSpec | FutureSpec)
BatchResult              → Pydantic model for download_batch() return value
```

No inheritance relationships. All classes use composition via constructor injection.

---

## Components and Interfaces

### Pydantic Data Schemas (`src/data/historical/models.py`)

```python
from __future__ import annotations

import re
from datetime import date
from typing import Annotated, Literal

from pydantic import BaseModel, Field, field_validator


# Closed set of IBKR-supported bar sizes
VALID_BAR_SIZES = Literal[
    "1 sec", "5 secs", "15 secs", "30 secs",
    "1 min", "2 mins", "3 mins", "5 mins",
    "15 mins", "30 mins", "1 hour", "1 day",
]

# Path-unsafe characters (symbol sanitisation)
_UNSAFE_PATTERN = re.compile(r'[/\\<>:"|?*\x00]')


class EquitySpec(BaseModel):
    """Equity contract specification."""
    model_config = {"strict": True}

    sec_type: Literal["STK"] = "STK"
    symbol: str = Field(min_length=1, max_length=10)
    exchange: str = Field(min_length=1)
    primary_exchange: str = Field(min_length=1)
    currency: str = Field(min_length=3, max_length=3, pattern=r"^[A-Z]{3}$")

    @field_validator("symbol")
    @classmethod
    def _validate_symbol(cls, v: str) -> str:
        if _UNSAFE_PATTERN.search(v):
            raise ValueError(f"Symbol contains unsafe characters: {v!r}")
        return v


class OptionSpec(BaseModel):
    """Option contract specification."""
    model_config = {"strict": True}

    sec_type: Literal["OPT"] = "OPT"
    symbol: str = Field(min_length=1, max_length=10)
    exchange: str = Field(min_length=1)
    currency: str = Field(min_length=3, max_length=3, pattern=r"^[A-Z]{3}$")
    strike: float = Field(ge=0.01, le=99999.99)
    right: Literal["C", "P"]
    last_trade_date: str = Field(pattern=r"^\d{6}(\d{2})?$")
    multiplier: str = Field(pattern=r"^\d+$")
    allow_expired: bool = True  # True for research/archival downloads

    @field_validator("symbol")
    @classmethod
    def _validate_symbol(cls, v: str) -> str:
        if _UNSAFE_PATTERN.search(v):
            raise ValueError(f"Symbol contains unsafe characters: {v!r}")
        return v

    @field_validator("last_trade_date")
    @classmethod
    def _validate_expiry(cls, v: str, info) -> str:
        """Context-aware expiry validation. Rejects past dates unless allow_expired=True."""
        # Parsing and temporal check handled in implementation
        return v


class FutureSpec(BaseModel):
    """Futures contract specification."""
    model_config = {"strict": True}

    sec_type: Literal["FUT"] = "FUT"
    symbol: str = Field(min_length=1, max_length=10)
    exchange: str = Field(min_length=1)
    currency: str = Field(min_length=3, max_length=3, pattern=r"^[A-Z]{3}$")
    last_trade_date: str = Field(pattern=r"^\d{6}(\d{2})?$")
    multiplier: str = Field(pattern=r"^\d+$")
    allow_expired: bool = True  # True for research/archival downloads

    @field_validator("symbol")
    @classmethod
    def _validate_symbol(cls, v: str) -> str:
        if _UNSAFE_PATTERN.search(v):
            raise ValueError(f"Symbol contains unsafe characters: {v!r}")
        return v

    @field_validator("last_trade_date")
    @classmethod
    def _validate_expiry(cls, v: str, info) -> str:
        """Context-aware expiry validation. Rejects past dates unless allow_expired=True."""
        # Parsing and temporal check handled in implementation
        return v


# Discriminated union for contract specifications
ContractSpec = Annotated[
    EquitySpec | OptionSpec | FutureSpec,
    Field(discriminator="sec_type"),
]


class ContractResult(BaseModel):
    """Per-contract download result."""
    model_config = {"strict": True}

    symbol: str
    sec_type: str
    bar_size: str
    status: Literal["success", "partial", "failed", "skipped"]
    bars_downloaded: int = 0
    error_message: str | None = None


class BatchResult(BaseModel):
    """Summary result from download_batch()."""
    model_config = {"strict": True}

    total_contracts: int
    results: list[ContractResult]
```

### Function & Method Signatures

#### `HistoricalDownloader` (`src/data/historical/downloader.py`)

```python
class HistoricalDownloader:
    def __init__(
        self,
        client: ResearchClient,
        store: ParquetStore,
        metadata: MetadataIndex,
    ) -> None: ...

    def download(
        self,
        contract_spec: ContractSpec,
        bar_size: VALID_BAR_SIZES,
        start_date: datetime,
        end_date: datetime,
    ) -> ContractResult: ...

    def download_batch(
        self,
        specs: list[tuple[ContractSpec, VALID_BAR_SIZES, datetime, datetime]],
    ) -> BatchResult: ...

    # Private helpers
    def _build_contract(self, spec: ContractSpec) -> Contract: ...
    def _generate_chunks(
        self, start: datetime, end: datetime, bar_size: str
    ) -> list[ChunkSpec]: ...
    def _execute_chunk(
        self, contract: Contract, chunk: ChunkSpec
    ) -> list[dict] | None: ...
    def _pace(self) -> None: ...
```

#### `ParquetStore` (`src/data/historical/parquet_store.py`)

```python
class ParquetStore:
    def __init__(self, storage_root: Path) -> None: ...

    def write(
        self,
        df: pd.DataFrame,
        symbol: str,
        sec_type: str,
        bar_size: str,
    ) -> Path: ...

    def read(
        self,
        symbol: str,
        sec_type: str,
        bar_size: str,
    ) -> pd.DataFrame | None: ...

    def get_existing_range(
        self,
        symbol: str,
        sec_type: str,
        bar_size: str,
    ) -> tuple[datetime, datetime] | None: ...

    # Private helpers
    def _resolve_dir(self, sec_type: str, symbol: str, bar_size: str) -> Path: ...
    def _find_existing_file(self, directory: Path, symbol: str, bar_size: str) -> Path | None: ...
    def _build_filename(self, symbol: str, bar_size: str, df: pd.DataFrame) -> str: ...
    def _validate_schema(self, df: pd.DataFrame) -> None: ...
    def _compact_bar_size(self, bar_size: str) -> str: ...
    def _temp_path(self, final_path: Path) -> Path: ...  # Returns {final_path}.tmp in same directory```

#### `MetadataIndex` (`src/data/historical/metadata.py`)

```python
class MetadataIndex:
    def __init__(self, db_path: Path) -> None: ...

    def get_last_downloaded(
        self, symbol: str, sec_type: str, exchange: str, currency: str, bar_size: str
    ) -> datetime | None: ...

    def update_last_downloaded(
        self, symbol: str, sec_type: str, exchange: str, currency: str,
        bar_size: str, timestamp: datetime,
    ) -> None: ...

    def record_gap(
        self, symbol: str, sec_type: str, bar_size: str,
        expected_start: datetime, expected_end: datetime, reason: str,
    ) -> None: ...

    def get_active_status(self, symbol: str, sec_type: str) -> bool: ...

    def set_active_status(self, symbol: str, sec_type: str, active: bool) -> None: ...

    def close(self) -> None: ...
```

---

## Data Models

### Constants Addition (`src/core/const.py`)

```python
from datetime import timedelta
from typing import Final

# Maximum duration per bar size for IBKR reqHistoricalData chunking
MAX_DURATION_MAP: Final[dict[str, timedelta]] = {
    "1 sec": timedelta(seconds=1800),
    "5 secs": timedelta(hours=1),
    "15 secs": timedelta(hours=4),
    "30 secs": timedelta(hours=8),
    "1 min": timedelta(weeks=1),
    "2 mins": timedelta(weeks=1),
    "3 mins": timedelta(weeks=1),
    "5 mins": timedelta(weeks=1),
    "15 mins": timedelta(weeks=2),
    "30 mins": timedelta(days=30),
    "1 hour": timedelta(days=30),
    "1 day": timedelta(days=365),
}

# IBKR durationStr format per bar size
DURATION_STR_MAP: Final[dict[str, str]] = {
    "1 sec": "1800 S",
    "5 secs": "3600 S",
    "15 secs": "14400 S",
    "30 secs": "28800 S",
    "1 min": "1 W",
    "2 mins": "1 W",
    "3 mins": "1 W",
    "5 mins": "1 W",
    "15 mins": "2 W",
    "30 mins": "1 M",
    "1 hour": "1 M",
    "1 day": "1 Y",
}

# Closed set of valid IBKR bar size settings
VALID_BAR_SIZES: Final[frozenset[str]] = frozenset(MAX_DURATION_MAP.keys())
```

### Parquet File Layout

```
{storage_root}/historical/{sec_type}/{symbol}/{bar_size}/{symbol}_{barsize}_{start}_{end}.parquet
```

Example:
```
data/historical/STK/AAPL/5mins/AAPL_5mins_20230101_093000_20240315_160000.parquet
```

### DataFrame Canonical Schema

| Column | dtype | Source |
|--------|-------|--------|
| timestamp (index) | `DatetimeIndex[ns, UTC]` | `bar["timestamp"]` |
| open | `float64` | `bar["open"]` |
| high | `float64` | `bar["high"]` |
| low | `float64` | `bar["low"]` |
| close | `float64` | `bar["close"]` |
| volume | `float64` | `bar["volume"]` |

---

## Database/Ledger Schemas

### `metadata.sqlite` — Download State Table

```sql
CREATE TABLE IF NOT EXISTS download_state (
    symbol TEXT NOT NULL,
    sec_type TEXT NOT NULL,
    exchange TEXT NOT NULL,
    currency TEXT NOT NULL,
    bar_size TEXT NOT NULL,
    last_downloaded_ts TEXT NOT NULL,  -- ISO 8601 UTC
    updated_at TEXT NOT NULL,          -- ISO 8601 UTC
    PRIMARY KEY (symbol, sec_type, exchange, currency, bar_size)
);
```

### `metadata.sqlite` — Download Gaps Table

```sql
CREATE TABLE IF NOT EXISTS download_gaps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol TEXT NOT NULL,
    sec_type TEXT NOT NULL,
    exchange TEXT NOT NULL,
    currency TEXT NOT NULL,
    bar_size TEXT NOT NULL,
    expected_start TEXT NOT NULL,      -- ISO 8601 UTC
    expected_end TEXT NOT NULL,        -- ISO 8601 UTC
    reason TEXT NOT NULL,              -- pacing_exhausted | no_data | server_error | network_error
    recorded_at TEXT NOT NULL          -- ISO 8601 UTC
);

CREATE INDEX IF NOT EXISTS idx_download_gaps_symbol
    ON download_gaps(symbol, sec_type, exchange, currency, bar_size);
```

### `metadata.sqlite` — Contract Status Table

```sql
CREATE TABLE IF NOT EXISTS contract_status (
    symbol TEXT NOT NULL,
    sec_type TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1, -- 1=active, 0=delisted/unsubscribed
    status_reason TEXT,                -- subscription_missing | delisted | NULL
    updated_at TEXT NOT NULL,          -- ISO 8601 UTC
    PRIMARY KEY (symbol, sec_type)
);
```

### SQLite Configuration (Applied on Connection)

```sql
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
```

---

## Thread Boundary Compliance

**N/A** — This feature operates exclusively within the `research.py` entry point using synchronous, blocking I/O. There is no asyncio event loop, no janus queue, and no cross-thread state sharing at the application level.

The underlying `ResearchClient` internally manages ibapi's EReader and EClient.run() threads, but this complexity is fully encapsulated within that class. The `HistoricalDownloader` interacts with `ResearchClient` through a simple blocking interface (`fetch_historical_data()`) that returns data synchronously.

**Justification**: Per `ibkr_market_data.md` §1, the offline downloader context uses `time.sleep(11)` for pacing — blocking is acceptable here.

**Concurrency Throttle Note**: The 6-slot counting semaphore (Req 2.3) is fully implemented to protect IBKR pacing rules. Under the current linear, single-process execution pattern it operates as a transparent pass-through (only 1 slot is ever occupied). This retains immediate forward-compatibility for multi-threaded scheduling upgrades without requiring architectural changes.

**Atomic Write Pattern**: The `ParquetStore` uses a same-directory temp file pattern (`{filename}.parquet.tmp`) followed by `os.replace()` to ensure atomic writes. The temp file is always created in the same leaf subdirectory as the target file, guaranteeing zero-copy pointer swaps on the same filesystem volume.

---

## Configuration Schema

### Existing Keys Used (No New Config Keys Required)

| Key | Type | Source | Usage |
|-----|------|--------|-------|
| `storage.historical_data_path` | `str` | `config.yaml` | Resolved to `Path` for ParquetStore/MetadataIndex root |
| `ibkr.host` | `str` | `config.yaml` | ResearchClient connection |
| `ibkr.port` | `int` | `config.yaml` | ResearchClient connection |
| `ibkr.trading_mode` | `str` | `config.yaml` | ResearchClient client_id selection |

The storage path is resolved by `research.py` at startup (expanding `${DATA_DIR}` from `.env`) and passed as an absolute `pathlib.Path` to the downloader constructor.

---

## Error Handling Matrix

| Error Source | Error | Classification | Recovery Action |
|---|---|---|---|
| IBKR (162) | Pacing violation | Transient | Wait 60s → retry once → skip chunk + record gap |
| IBKR (321) | Server validation error | Transient | Wait 30s → retry up to 3× → skip chunk + record gap |
| IBKR (354) | Not subscribed | Fatal (per symbol) | Mark `subscription_missing` → skip symbol entirely |
| IBKR (366) | No data found | Informational | Record expected gap → continue to next chunk |
| IBKR (other) | Unclassified | Per severity table | Log WARNING → skip chunk → continue |
| Network | Socket error / timeout | Fatal (per contract) | Log ERROR → abort current contract → continue batch |
| Pydantic | ValidationError | Fatal (immediate) | Raise to caller — no Contract object constructed |
| ParquetStore | Schema validation fail | Fatal (per write) | Raise exception — do not write corrupted data |
| ParquetStore | Permission / disk error | Fatal | Propagate immediately — halt operations |
| MetadataIndex | SQLite error | Fatal | Propagate immediately |

### Error Flow Diagram

```mermaid
graph TD
    A[reqHistoricalData call] --> B{Response?}
    B -->|Bars + End| C[Merge into DataFrame]
    B -->|Error 162| D[Wait 60s, retry once]
    B -->|Error 321| E[Wait 30s, retry up to 3x]
    B -->|Error 354| F[Mark subscription_missing, skip symbol]
    B -->|Error 366| G[Record expected gap, next chunk]
    B -->|Network error| H[Abort contract, next in batch]
    D -->|Still fails| I[Record gap, next chunk]
    E -->|Still fails| I
    C --> J[Write to ParquetStore]
    J --> K[Update MetadataIndex]
```

---

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system — essentially, a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*

### Property 1: Contract construction correctness

*For any* valid `ContractSpec` (Equity, Option, or Future), calling `_build_contract()` SHALL produce an ibapi `Contract` object where every field required by that asset class is populated with the exact value from the spec, and `secType` matches the spec's `sec_type`.

**Validates: Requirements 1.1, 1.2, 1.3**

### Property 2: Symbol sanitization rejection

*For any* string containing at least one path separator (`/`, `\\`), null byte (`\x00`), or OS-reserved character (`<`, `>`, `:`, `"`, `|`, `?`, `*`), constructing a `ContractSpec` with that string as the symbol SHALL raise a `ValidationError`.

**Validates: Requirements 1.7**

### Property 3: ContractSpec discriminated union validation

*For any* dict with a `sec_type` field set to one of `"STK"`, `"OPT"`, `"FUT"`, parsing it as a `ContractSpec` SHALL either succeed (producing the correctly-typed model with all constraints satisfied) or raise a `ValidationError` indicating the exact field(s) that failed — never silently passing invalid data.

**Validates: Requirements 1.4, 1.5, 1.6, 1.8, 1.9**

### Property 4: Chunk generation respects duration limits

*For any* `(start_date, end_date, bar_size)` triple where `start_date < end_date` and `bar_size` is a valid IBKR bar size, every `ChunkSpec` generated by `_generate_chunks()` SHALL have a duration that does not exceed `MAX_DURATION_MAP[bar_size]`.

**Validates: Requirements 3.1, 3.3**

### Property 5: Chunks cover full requested date range

*For any* `(start_date, end_date, bar_size)` triple, the union of time ranges covered by all chunks generated by `_generate_chunks()` SHALL cover the entire `[start_date, end_date]` interval with no uncovered gaps.

**Validates: Requirements 3.2**

### Property 6: Bar merge produces sorted, deduplicated output

*For any* collection of bar lists (possibly with overlapping timestamps), merging them SHALL produce a DataFrame that is (a) sorted by timestamp ascending and (b) contains no duplicate timestamps, with the bar from the latest-issued chunk retained for each duplicate.

**Validates: Requirements 3.5, 3.6**

### Property 7: MetadataIndex state persistence round-trip

*For any* valid ContractKey and timestamp, writing the timestamp to `MetadataIndex` via `update_last_downloaded()` and then reading it back via `get_last_downloaded()` SHALL return the identical timestamp value.

**Validates: Requirements 4.1**

### Property 8: ParquetStore single-file invariant

*For any* sequence of write operations to the same `(symbol, asset_class, bar_size)` combination, exactly one Parquet file SHALL exist in the target directory, and its filename SHALL encode timestamps matching the first and last row of the stored data.

**Validates: Requirements 5.1, 5.2, 5.4**

### Property 9: ParquetStore append produces deduplicated sorted result

*For any* existing Parquet file and new DataFrame with potential timestamp overlaps, the resulting file after append SHALL contain all unique timestamps from both sources, sorted ascending, with the newer data's bar retained for any duplicate timestamp.

**Validates: Requirements 5.3**

### Property 10: Schema validation rejects non-canonical DataFrames

*For any* DataFrame that is missing one or more canonical columns, has extra columns, or has incorrect dtypes (non-float64 for OHLCV, non-UTC-datetime for timestamp), the `ParquetStore._validate_schema()` method SHALL raise an exception and no file SHALL be written.

**Validates: Requirements 5.8, 5.9**

### Property 11: Batch resilience — errors never abort processing

*For any* batch of N contract specifications where K contracts (0 ≤ K ≤ N) encounter errors during download, the `download_batch()` method SHALL still attempt all N contracts and return a `BatchResult` containing exactly N `ContractResult` entries.

**Validates: Requirements 7.7, 9.3**

---

## Error Handling

See the **Error Handling Matrix** section above for the complete error classification and recovery action table. Key design decisions:

1. **Per-request isolation**: Errors never propagate to abort the batch loop. Each contract is processed in a try/except boundary.
2. **Retry budget**: Transient errors (162, 321) get limited retries with backoff. Fatal errors (354) never retry.
3. **Gap recording**: All skipped chunks are recorded in `download_gaps` for Feature 2.3 consumption.
4. **ResearchClient delegation**: The `ResearchClient` handles internal retry logic for its own error codes. The Downloader adds an additional layer for orchestration-level retries (exponential backoff across chunks).
5. **Atomic writes**: `os.replace()` ensures no partial Parquet files on crash. Metadata is updated only after successful `os.replace()`.

---

## Testing Strategy

### Property-Based Testing (Hypothesis)

The project already uses `hypothesis` (visible from `.hypothesis/` directory). Property tests will use the existing framework.

- **Library**: `hypothesis` (Python)
- **Minimum iterations**: 100 per property (configured via `@settings(max_examples=100)`)
- **Tag format**: `# Feature: historical-data-downloader, Property {N}: {title}`

Each correctness property above maps to exactly one `@given(...)` test function. Generators produce:
- Random valid/invalid `ContractSpec` instances via `st.builds()`
- Random `(start_date, end_date, bar_size)` triples
- Random DataFrames with OHLCV-like data (valid and invalid schemas)
- Random bar lists with controlled overlaps for merge testing

### Unit Tests (pytest)

Example-based tests cover:
- Specific error code handling (162, 321, 354, 366, unknown)
- Pacing delay enforcement (mock `time.sleep`)
- Resumability (mock existing metadata state)
- Edge cases: empty batch, pre-IPO date range, already-complete download
- Logging output verification

### Integration Tests (Live)

Tests marked with `@pytest.mark.live_connection`:
- End-to-end download of 1 day of AAPL daily bars
- Verify pacing compliance under real TWS conditions
- Verify correct handling of actual error responses

### Test Commands

```bash
# Offline unit + property tests
pytest tests/unit/data/historical/ -v

# Live integration tests (requires TWS connection)
pytest tests/integration/data/historical/ -m live_connection --run-live
```

---

## Anti-Overengineering Compliance

### Scope Confirmation
- Initial target scope: 10 instruments (architecture supports 100+ via sequential batch processing — no structural limit)
- Single operator (no multi-tenant)
- Single broker (IBKR only)
- Deployment targets: Windows local host AND headless Linux VPS (Ubuntu/Debian)

### Technology Constraints Verified
- [x] Native host Python venv (no Docker, no containers)
- [x] Cross-platform compatible (Windows + Linux VPS). `pathlib.Path` for all paths. `os.replace()` is cross-platform.
- [x] All paths use `pathlib.Path` (no hardcoded OS-specific strings)
- [x] SQLite for all persistence (no PostgreSQL, no Redis, no external DBs)
- [x] YAML for configuration (no etcd, no Consul, no config servers)
- [x] No asyncio needed (synchronous `research.py` context with `time.sleep`)
- [x] Single-process architecture (no microservices, no service mesh)
- [x] Direct Python imports for module communication (no RPC, no gRPC)
- [x] File-based logging via stdlib `logging` (no ELK stack)
- [x] Headless-capable (no GUI dependencies, no interactive prompts)

### Complexity Budget
- [x] No abstract factory patterns — direct class instantiation
- [x] No plugin discovery mechanisms — explicit class composition
- [x] No generic middleware chains — explicit function calls
- [x] No event bus abstractions — synchronous sequential processing
- [x] No ORM layers — raw SQLite with explicit SQL statements
- [x] No multi-broker abstractions — ibapi is the sole broker interface
- [x] No interfaces with single implementation — all classes are concrete

---

## MTF/Risk/Data Guardrails Checklist

| Check | Status | Justification |
|-------|--------|---------------|
| ☑ UTC Normalization | PASS | All timestamps converted to UTC at ingestion boundary (ResearchClient returns UTC datetimes; ParquetStore enforces UTC before write) |
| ☑ Parquet Filename Metadata | PASS | `{symbol}_{barsize}_{start}_{end}.parquet` with auto-rename on append |
| ☐ Closed Bars Only | N/A | Offline downloader — no live bar stream. Historical bars are always complete. |
| ☐ 1-Minute Atomic Baseline | N/A | This feature stores raw bars at the requested resolution. MTF aggregation is Feature 4.3. |
| ☐ Contiguous Index | N/A | Gap-filling is Feature 2.3's responsibility. This feature records gaps for 2.3 to consume. |
| ☐ Cross-Timeframe Verification | N/A | No aggregation performed in this feature. |
| ☐ Staleness Guard | N/A | Offline tool — no live feed staleness concern. |
| ☐ Janus Inbound / Direct Outbound | N/A | No asyncio, no janus — synchronous research.py context. |
| ☐ All Risk & Execution Safety items | N/A | This feature submits no orders. No risk gate, no brackets, no signal freshness. |
| ☑ Decimal Money Path | N/A | No monetary calculations in this feature (OHLCV is signal-layer float64). |

