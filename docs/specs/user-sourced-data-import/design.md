# Design Document — Feature 9.8: User-Sourced Data Import

## Overview

This design describes the implementation of `DataIngester` — a single-class composition layer in `src/data/historical/ingest.py` that parses external OHLCV files (CSV, TSV, Excel), validates them against the project's canonical schema, and writes them via the existing `ParquetStore` API. A CLI subcommand (`research.py ingest`) wraps the programmatic API. Metadata provenance is tracked via three new columns on the `download_state` table. Post-import normalization delegates to the existing `DataNormalizer`.

The module is purely offline (no TWS connection, no async) and additive — it creates one new file (`ingest.py`) and extends `MetadataIndex` with a migration and one new method. No existing module interfaces are modified.

---

## Global System Integration Matrix

### Upstream Dependencies (What feeds INTO this feature)

| Source Module | Data Type | Delivery Mechanism | Format | Verified Against Code |
|---|---|---|---|---|
| User-provided file (external) | CSV/TSV/Excel with OHLCV columns | `pathlib.Path` argument to `DataIngester.ingest()` | Raw text/binary file on disk | N/A — external input |
| `src/core/config.py` → `SystemConfig` | `StorageConfig.historical_data_path` | Constructor injection (CLI reads config, passes to `ParquetStore(Path(...).resolve())`) | `str` field on frozen Pydantic model | ✅ Verified: `StorageConfig.historical_data_path: str = "./data/historical"` (line ~122) |
| `src/core/const.py` → `VALID_BAR_SIZES` | Closed set of allowed bar-size strings | Direct import | `frozenset[str]` (21 members) | ✅ Verified: `VALID_BAR_SIZES: Final[frozenset[str]] = frozenset(MAX_DURATION_MAP.keys())` |
| `src/data/historical/models.py` → `_UNSAFE_PATTERN` / `_check_symbol_safety()` | Symbol safety regex | Direct import of `_UNSAFE_PATTERN` regex pattern | `re.Pattern[str]` matching `r'[/\\<>:"\|?*\x00]'` | ✅ Verified: used by `EquitySpec._validate_symbol()`, reusable standalone |

### Downstream Dependencies (What CONSUMES this feature's output)

| Target Module | Data Type | Delivery Mechanism | Format | Verified Against Code |
|---|---|---|---|---|
| `src/data/historical/parquet_store.py` → `ParquetStore.write()` | Validated OHLCV DataFrame | Direct method call: `store.write(df, symbol, sec_type, bar_size)` | `pd.DataFrame` with UTC `DatetimeIndex`, 5 float64 OHLCV cols | ✅ Verified: `write(self, df: pd.DataFrame, symbol: str, sec_type: str, bar_size: str) -> Path` — calls `_validate_schema()` internally |
| `src/data/historical/parquet_store.py` → `ParquetStore.read()` | Readback for overlap checking | Direct method call: `store.read(symbol, sec_type, bar_size)` | `pd.DataFrame | None` | ✅ Verified |
| `src/data/historical/parquet_store.py` → `ParquetStore.exists()` | Existence check for overlap policy | Direct method call | `bool` | ✅ Verified |
| `src/data/historical/metadata.py` → `MetadataIndex` | Provenance metadata write | New method: `metadata.upsert_import_metadata(...)` | SQL UPSERT with 8 fields | NEW METHOD — see §Database/Ledger Schemas |
| `src/data/historical/normalizer.py` → `DataNormalizer.normalize()` | Post-import gap detection | Direct method call: `normalizer.normalize(symbol, sec_type, exchange, currency, bar_size)` | Returns `NormalizationResult(success: bool, gaps_detected: int, placeholders_inserted: int, error_message: str\|None)` | ✅ Verified: signature and return type match. Internally calls `self._store.read()` and `self._metadata.get_trading_schedule()`. Returns success=True with 0/0 if no schedule found. |
| `src/backtest/vectorbt_screener.py` (downstream consumer) | Reads Parquet via `ParquetStore.read()` | Indirect — no import or call from this module | Standard OHLCV DataFrame | ✅ Consumed transparently — same Parquet format |
| `src/backtest/zipline_bundle_ingest.py` (downstream consumer) | Reads Parquet via `ParquetStore.read()` | Indirect — no import or call from this module | Drops `synthetic` column during compilation | ✅ Consumed transparently |
| `src/cli/research/commands.py` → `_cmd_ingest()` | CLI handler wrapping `DataIngester` API | argparse `Namespace` → `IngestConfig` → `DataIngester.ingest()` | Returns `int` exit code (0/1) | NEW FUNCTION |

### State Mutation Map

| State Store | Table/Key | Mutation Type | Trigger |
|---|---|---|---|
| `{storage_root}/metadata.sqlite` | `download_state` | UPSERT (INSERT or UPDATE) | Successful `DataIngester.ingest()` — after Parquet write |
| `{storage_root}/{sec_type}/{symbol}/{bar_size}/` | Parquet file | CREATE or REPLACE | `ParquetStore.write()` call inside `DataIngester.ingest()` |
| `{storage_root}/{sec_type}/{symbol}/{bar_size}/` | `.bak` temp file | CREATE then DELETE | `--overwrite` policy: backup-restore atomicity pattern |

**No state stores outside `historical_data_path` are touched. No live_state.sqlite, no audit.sqlite, no strategy_registry.sqlite.**

---

## Architecture

### Module Layout

```
src/data/historical/
├── ingest.py          # NEW — DataIngester, IngestConfig, IngestResult, ALIAS_TABLE
├── parquet_store.py   # EXISTING — no modifications
├── metadata.py        # EXISTING — 3 new column migrations + upsert_import_metadata()
├── normalizer.py      # EXISTING — no modifications
├── models.py          # EXISTING — no modifications (reuse _UNSAFE_PATTERN, validate_symbols)
└── __init__.py        # EXISTING — add DataIngester, IngestConfig, IngestResult to __all__

src/cli/research/
├── commands.py        # EXISTING — add _cmd_ingest() handler + parser registration
```

### Class Hierarchy

```
DataIngester            (new, standalone class — no ABC, no inheritance)
├── Composes: ParquetStore          (constructor-injected)
├── Composes: MetadataIndex         (constructor-injected)
└── Composes: DataNormalizer | None (constructor-injected, optional)

IngestConfig            (new, Pydantic BaseModel, strict=True)
IngestResult            (new, frozen dataclass)
```

### Data Flow

```
Input File (.csv/.tsv/.xlsx)
    │
    ▼
┌─────────────────────────────────────────────────┐
│ DataIngester.ingest(config: IngestConfig)         │
│                                                   │
│  1. Validate file existence + extension            │
│  2. Parse file → raw DataFrame                     │
│  3. Resolve column names (alias table + overrides) │
│  4. Parse timestamps → UTC DatetimeIndex           │
│  5. Coerce OHLCV to float64                        │
│  6. Deduplicate by timestamp (keep last)           │
│  7. Row-level validation (NaN, Inf, OHLC, volume)  │
│  8. Sort ascending by timestamp                    │
│  9. Check overlap policy (reject/merge/overwrite)  │
│ 10. Write via ParquetStore.write()                 │
│ 11. UPSERT MetadataIndex                          │
│ 12. Post-import normalization (if applicable)      │
│                                                   │
│  Returns: IngestResult (frozen dataclass)          │
└─────────────────────────────────────────────────┘
    │
    ▼
Parquet file identical to IBKR-downloaded data
```

---

## Components and Interfaces

### IngestConfig — Pydantic Model (Trust Boundary)

```python
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, field_validator

class IngestConfig(BaseModel):
    """Validated configuration for a single data import operation.

    Trust-boundary model: strict=True, all external CLI input validated here.
    """
    model_config = {"strict": True}

    file_path: Path
    symbol: str = Field(min_length=1, max_length=10)
    bar_size: str
    sec_type: str = Field(default="STK")
    exchange: str = Field(default="SMART", min_length=1)
    currency: str = Field(default="USD", min_length=3, max_length=3, pattern=r"^[A-Z]{3}$")
    timezone: str | None = None
    delimiter: str | None = None          # single char, or "auto", or None
    source_label: str | None = Field(default=None, max_length=128)
    overlap_policy: Literal["reject", "merge", "overwrite"] = "reject"
    skip_normalize: bool = False

    # Column overrides (None = use alias table)
    timestamp_col: str | None = None
    open_col: str | None = None
    high_col: str | None = None
    low_col: str | None = None
    close_col: str | None = None
    volume_col: str | None = None

    @field_validator("symbol")
    @classmethod
    def _validate_symbol(cls, v: str) -> str:
        """Reject filesystem-unsafe characters (reuse models._UNSAFE_PATTERN)."""
        from src.data.historical.models import _UNSAFE_PATTERN
        if _UNSAFE_PATTERN.search(v):
            raise ValueError(
                f"Symbol contains unsafe characters: {v!r}"
            )
        return v

    @field_validator("bar_size")
    @classmethod
    def _validate_bar_size(cls, v: str) -> str:
        from src.core.const import VALID_BAR_SIZES
        if v not in VALID_BAR_SIZES:
            raise ValueError(
                f"bar_size {v!r} not in VALID_BAR_SIZES. "
                f"Valid: {sorted(VALID_BAR_SIZES)}"
            )
        return v

    @field_validator("delimiter")
    @classmethod
    def _validate_delimiter(cls, v: str | None) -> str | None:
        if v is None:
            return v
        if v == "auto":
            return v
        if len(v) != 1:
            raise ValueError(
                f"delimiter must be a single character or 'auto', got {v!r}"
            )
        return v

    @field_validator("sec_type")
    @classmethod
    def _validate_sec_type(cls, v: str) -> str:
        allowed = {"STK", "OPT", "FUT", "CASH", "IDX"}
        if v not in allowed:
            raise ValueError(f"sec_type must be one of {sorted(allowed)}, got {v!r}")
        return v
```

### IngestResult — Frozen Dataclass (Output)

```python
from dataclasses import dataclass, field
from pathlib import Path

@dataclass(frozen=True)
class IngestResult:
    """Outcome of a single data import operation.

    Not a trust-boundary model — output only, hence dataclass not Pydantic.
    """
    success: bool
    rows_imported: int = 0
    rows_rejected: int = 0
    parquet_path: Path | None = None
    normalization_result: NormalizationResult | None = None
    warnings: list[str] = field(default_factory=list)
    error_message: str | None = None
```

### DataIngester — Main Class

```python
class DataIngester:
    """Parses, validates, and stores user-sourced OHLCV data.

    Composes ParquetStore, MetadataIndex, and optionally DataNormalizer.
    All dependencies injected via constructor — no global singletons.
    """

    def __init__(
        self,
        store: ParquetStore,
        metadata: MetadataIndex,
        normalizer: DataNormalizer | None = None,
    ) -> None: ...

    def ingest(self, config: IngestConfig) -> IngestResult:
        """Execute a complete import operation.

        Returns IngestResult on all outcomes (success, partial, failure).
        Only OSError/sqlite3.DatabaseError may propagate — all validation
        failures captured in IngestResult.
        """
        ...
```

#### Key Internal Methods

```python
    # --- File parsing ---
    def _parse_file(self, config: IngestConfig) -> pd.DataFrame:
        """Parse CSV/TSV/Excel into raw DataFrame. Handles encoding fallback."""

    def _detect_delimiter(self, file_path: Path) -> str:
        """Auto-detect delimiter from first 10 non-empty lines."""

    # --- Column resolution ---
    def _resolve_columns(
        self,
        df: pd.DataFrame,
        config: IngestConfig,
    ) -> pd.DataFrame:
        """Apply alias table + CLI overrides. Returns DataFrame with canonical names."""

    # --- Timestamp handling ---
    def _parse_timestamps(
        self,
        df: pd.DataFrame,
        config: IngestConfig,
    ) -> pd.DatetimeIndex:
        """Parse timestamp column → UTC DatetimeIndex. Handles all formats."""

    # --- Validation ---
    def _validate_ohlcv(
        self,
        df: pd.DataFrame,
    ) -> tuple[pd.DataFrame, list[str]]:
        """Row-level validation. Returns (valid_df, warning_list)."""

    # --- Overlap handling ---
    def _apply_overlap_policy(
        self,
        config: IngestConfig,
        incoming_df: pd.DataFrame,
    ) -> pd.DataFrame | None:
        """Check overlap, apply reject/merge/overwrite. Returns merged df or None on reject."""

    def _overwrite_with_backup(
        self,
        df: pd.DataFrame,
        symbol: str,
        sec_type: str,
        bar_size: str,
    ) -> Path:
        """Backup-restore atomic overwrite per Trade-off 1."""

    # --- Metadata ---
    def _update_metadata(
        self,
        config: IngestConfig,
        df: pd.DataFrame,
    ) -> None:
        """UPSERT provenance metadata via MetadataIndex.upsert_import_metadata()."""
```

### ALIAS_TABLE — Static Column Name Mapping

```python
ALIAS_TABLE: dict[str, str] = {
    # timestamp aliases (case-insensitive matching applied externally)
    "date": "timestamp",
    "datetime": "timestamp",
    "time": "timestamp",
    "timestamp": "timestamp",
    # open aliases
    "open": "open",
    "o": "open",
    "open_price": "open",
    # high aliases
    "high": "high",
    "h": "high",
    "high_price": "high",
    # low aliases
    "low": "low",
    "l": "low",
    "low_price": "low",
    # close aliases (non-adjusted)
    "close": "close",
    "c": "close",
    "close_price": "close",
    # close aliases (adjusted — takes priority per Req 2 AC2)
    "adj close": "adj_close",
    "adj_close": "adj_close",
    "adjusted_close": "adj_close",
    # volume aliases
    "volume": "volume",
    "vol": "volume",
    "v": "volume",
}
```

The `"adj_close"` entries resolve to a sentinel that triggers the adjusted-close preference logic: if both `"close"` and `"adj_close"` mappings are found, `"adj_close"` wins and the raw close column is discarded.

### CLI Handler — `_cmd_ingest()`

```python
def _cmd_ingest(args: argparse.Namespace, config: SystemConfig) -> int:
    """Execute the ingest subcommand.

    1. Validate --file path (existence, is_file, readable) — FIRST.
    2. Build IngestConfig from argparse Namespace.
    3. Construct DataIngester with injected collaborators.
    4. Call ingest(), log structured summary, return exit code.
    """
```

Parser registration in `_build_parser()`:
```python
ing = subparsers.add_parser("ingest", help="Import external OHLCV data (CSV/TSV/Excel)")
ing.add_argument("--file", required=True, type=str, help="Path to input file")
ing.add_argument("--symbol", required=True, type=str, help="Ticker symbol (1-10 chars)")
ing.add_argument("--bar-size", required=True, type=str, help="IBKR bar size (e.g. '1 day')")
ing.add_argument("--sec-type", default="STK", type=str, help="Security type (default: STK)")
ing.add_argument("--exchange", default="SMART", type=str, help="Exchange (default: SMART)")
ing.add_argument("--currency", default="USD", type=str, help="Currency (default: USD)")
ing.add_argument("--timezone", default=None, type=str, help="IANA timezone (e.g. US/Eastern)")
ing.add_argument("--delimiter", default=None, type=str, help="Delimiter char or 'auto'")
ing.add_argument("--source-label", default=None, type=str, help="Data source label (max 128 chars)")
ing.add_argument("--timestamp-col", default=None, type=str, help="Override timestamp column name")
ing.add_argument("--open-col", default=None, type=str, help="Override open column name")
ing.add_argument("--high-col", default=None, type=str, help="Override high column name")
ing.add_argument("--low-col", default=None, type=str, help="Override low column name")
ing.add_argument("--close-col", default=None, type=str, help="Override close column name")
ing.add_argument("--volume-col", default=None, type=str, help="Override volume column name")
ing.add_argument("--merge", action="store_true", default=False, help="Merge with existing (disjoint only)")
ing.add_argument("--overwrite", action="store_true", default=False, help="Replace existing data entirely")
ing.add_argument("--skip-normalize", action="store_true", default=False, help="Skip post-import normalization")
```

---

## Data Models

### download_state Table — Schema Extension (Migration)

Three new columns added via `ALTER TABLE ADD COLUMN` (same pattern as `first_downloaded_ts` migration):

```sql
ALTER TABLE download_state ADD COLUMN source TEXT DEFAULT 'ibkr';
ALTER TABLE download_state ADD COLUMN import_source_label TEXT;
ALTER TABLE download_state ADD COLUMN import_filename TEXT;
```

**Migration logic** (in `MetadataIndex._initialise_schema()`): check `PRAGMA table_info(download_state)` for each column; if absent, execute the ALTER TABLE. Existing rows retain defaults (`source='ibkr'`, others `NULL`).

### upsert_import_metadata() — New Method on MetadataIndex

```python
_SQL_UPSERT_IMPORT_METADATA: str = """
INSERT INTO download_state
    (symbol, sec_type, exchange, currency, bar_size,
     first_downloaded_ts, last_downloaded_ts, updated_at,
     source, import_source_label, import_filename)
VALUES
    (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (symbol, sec_type, exchange, currency, bar_size)
DO UPDATE SET
    first_downloaded_ts = excluded.first_downloaded_ts,
    last_downloaded_ts  = excluded.last_downloaded_ts,
    updated_at          = excluded.updated_at,
    source              = excluded.source,
    import_source_label = excluded.import_source_label,
    import_filename     = excluded.import_filename;
"""

def upsert_import_metadata(
    self,
    symbol: str,
    sec_type: str,
    exchange: str,
    currency: str,
    bar_size: str,
    first_timestamp: datetime,
    last_timestamp: datetime,
    source: str,
    import_source_label: str | None,
    import_filename: str | None,
) -> None:
    """UPSERT download_state with full provenance metadata for user imports.

    Handles INSERT (new key) and UPDATE (existing key) atomically.
    Existing update_last_downloaded() is NOT modified — this is additive.
    """
```

For the `merge` overlap policy, the caller pre-computes the min/max of (existing range, imported range) before calling this method.

For the `overwrite` policy, the caller passes the imported data's extremes directly (overwriting any prior values).

---

## Thread Boundary Compliance

**N/A — justified.** This feature is purely offline CLI infrastructure. `DataIngester` is invoked from `research.py` which runs synchronously in a single thread. No asyncio event loop, no janus queue, no ibapi threads, no shared mutable state. All collaborators (`ParquetStore`, `MetadataIndex`, `DataNormalizer`) are single-threaded. No thread boundary concerns apply.

---

## Configuration Schema

**No new `config.yaml` keys.** All import parameters are provided via CLI arguments validated through `IngestConfig`. The only config value consumed is `storage.historical_data_path` (existing) for constructing `ParquetStore` and `MetadataIndex` paths.

**New dependency**: `openpyxl` added as optional extra in `pyproject.toml`:
```toml
[project.optional-dependencies]
excel = ["openpyxl>=3.1.0,<4.0"]
```

Lazy import in `_parse_file()`:
```python
if suffix == ".xlsx":
    try:
        import openpyxl  # noqa: F401 — presence check
    except ImportError:
        raise ValueError(
            "Excel support requires openpyxl. Install with: uv pip install openpyxl"
        ) from None
    df = pd.read_excel(file_path, engine="openpyxl", header=0)
```

---

## Error Handling Matrix

| Error | Classification | Recovery | User Message |
|---|---|---|---|
| File not found / not readable | Validation (pre-IO) | Return `IngestResult(success=False)` or exit code 1 (CLI) | "File not found: {resolved_path}" |
| Unsupported extension | Validation | Return failure | "Unsupported file extension '.{ext}'. Supported: .csv, .tsv, .xlsx" |
| Empty file / headers-only | Validation | Return failure | "Input file contains no data rows." |
| Encoding failure (UTF-8 + Latin-1) | Validation | Return failure | "Cannot decode file as UTF-8 or Latin-1: {path}" |
| openpyxl not installed | Validation | Return failure | "Excel support requires openpyxl. Install with: uv pip install openpyxl" |
| Invalid Excel file (wrong format) | Validation | Return failure | "Invalid Excel file: {original_error}" |
| Ragged CSV rows | Validation | Return failure | "CSV parsing error at line {n}: {detail}" |
| Unresolved columns | Validation | Return failure | "Cannot resolve columns: {missing}. Available: {headers}" |
| Ambiguous column mapping | Validation | Return failure | "Multiple columns map to '{canonical}': {columns}" |
| `--delimiter` with `.xlsx` | Validation | Return failure | "Delimiter configuration is not applicable to Excel files" |
| Auto-delimiter detection failure | Validation | Return failure | "No reliable delimiter detected from candidates: comma, tab, semicolon, pipe" |
| Override column not found | Validation | Return failure | "Override column '{name}' not found. Available: {headers}" |
| Timezone-naive without `--timezone` | Validation | Return failure | "Timestamps are timezone-naive. Provide --timezone flag." |
| Invalid IANA timezone | Validation | Return failure | "Invalid timezone: '{value}'" |
| DST ambiguity | Validation | Return failure | "Ambiguous timestamp at row {idx} during DST fall-back in {tz}" |
| Mixed tz-aware and tz-naive | Validation | Return failure | "Mixed timezone-aware and timezone-naive timestamps not supported" |
| Unparseable timestamps | Validation | Return failure | "{count} unparseable timestamps. First 10: {samples}" |
| All rows rejected (0 valid) | Validation | Return `success=False`, no Parquet write | "All {total} rows failed validation. No data imported." |
| Some rows rejected | Partial success | Import valid rows, report rejections in warnings | "{rejected} rows rejected, {imported} imported." |
| Overlap rejected (default policy) | Validation | Return failure | "Data already exists for {sym}/{sec_type}/{bar_size}. Range: {existing}. Use --merge or --overwrite." |
| Merge with overlapping timestamps | Validation | Return failure | "Overlapping timestamps in range [{start}, {end}]. Use --overwrite to replace entirely." |
| Both `--merge` and `--overwrite` | Validation | Return failure | "--merge and --overwrite are mutually exclusive." |
| `ParquetStore.write()` failure (`OSError`) | Infrastructure | Propagate (allowed per Req 10 AC4) | Propagated to caller |
| MetadataIndex UPSERT failure | Infrastructure | Delete orphaned Parquet, log CRITICAL | "Metadata update failed. Orphaned Parquet at: {path}" |
| Normalization exception | Warning (non-fatal) | Keep Parquet, log WARNING, `normalization_result=None` | "Normalization failed: {error}. Data imported but gaps may exist." |
| Normalization skipped (no schedule) | Warning (non-fatal) | Keep Parquet, log WARNING | "No trading schedule for {sym}. Normalization skipped." |

---

## Anti-Overengineering Compliance

### Scope Confirmation
- Initial target scope: 10 instruments (architecture MUST NOT preclude scaling to 100+ without structural refactoring)
- Maximum concurrent strategies: 10 (same scalability principle applies)
- Single operator (no multi-tenant)
- Single broker (IBKR only)
- Deployment targets: Windows local host AND headless Linux VPS (Ubuntu/Debian)

### Technology Constraints Verified
- [x] Native host Python venv (no Docker, no containers)
- [x] Cross-platform compatible (Windows + Linux VPS). No OS-specific code without `sys.platform` guards.
- [x] All paths use `pathlib.Path` (no hardcoded OS-specific strings)
- [x] SQLite for all persistence (no PostgreSQL, no Redis, no external DBs)
- [x] YAML for configuration (no etcd, no Consul, no config servers)
- [x] asyncio for concurrency — N/A (offline synchronous CLI; no async required)
- [x] Single-process architecture (no microservices, no service mesh)
- [x] Direct Python imports for module communication (no RPC, no gRPC, no REST between internal modules)
- [x] File-based logging (no ELK stack, no Datadog, no external log aggregation)
- [x] Telegram for notifications — N/A (offline import; no notifications)
- [x] Headless-capable (no GUI dependencies, no interactive prompts in production)

### Complexity Budget
- [x] No abstract factory patterns unless 3+ concrete implementations exist TODAY — `DataIngester` is a single concrete class.
- [x] No plugin discovery mechanisms unless 3+ plugins exist TODAY — ALIAS_TABLE is a static dict.
- [x] No generic middleware chains — explicit, named function calls only.
- [x] No event bus abstractions — direct method calls only.
- [x] No ORM layers — raw SQLite with explicit SQL statements (MetadataIndex pattern).
- [x] No multi-broker abstractions — ibapi is the sole broker interface (this feature doesn't touch ibapi at all).

---

## Timeline & Data Integrity Verification Checklist

| Check | Status | Justification |
|---|---|---|
| ☑ Closed Bars Only | N/A | DataIngester imports offline file data into Parquet. No bar construction or streaming. Strategies consume the output via ParquetStore.read() (same as IBKR data). |
| ☑ 1-Minute Atomic Baseline | N/A | No aggregation performed. Imported data stored at the bar_size specified by the user. Post-import normalization (DataNormalizer) handles trading-schedule alignment. |
| ☑ UTC Normalization | PASS | Requirement 3 mandates UTC conversion at parse boundary. All stored timestamps are `DatetimeIndex(tz=UTC)`. Verified: `ParquetStore._validate_schema()` rejects non-UTC indexes. |
| ☑ Contiguous Index | PASS (deferred to normalizer) | Raw import does NOT guarantee contiguity — gaps in source data are permitted. Post-import normalization inserts placeholder bars to produce a contiguous index. Requirement 8 covers this path. |
| ☑ Parquet Filename Metadata | PASS | Output written via `ParquetStore.write()` which constructs `{symbol}_{barsize}_{start}_{end}.parquet` filenames. No custom filename logic in DataIngester. |
| ☑ Cross-Timeframe Verification | N/A | No aggregation. Single bar_size per import. |
| ☑ Staleness Guard | N/A | No live data feed. Offline import only. |

## Risk & Execution Safety Verification Checklist

| Check | Status | Justification |
|---|---|---|
| ☑ Janus Inbound / Direct Outbound | N/A | Offline CLI feature. No TWS connection, no janus queue. |
| ☑ 3-Policy Order Lifecycle | N/A | No orders. Data import only. |
| ☑ GTC Bracket Children | N/A | No orders. |
| ☑ 10-Gate Risk Matrix | N/A | No orders. |
| ☑ Signal Freshness Windows | N/A | No signals. |
| ☑ No-Fly Zone (Close) | N/A | No order submission. |
| ☑ Daily Strategy Wake | N/A | No strategy dispatch. |
| ☑ Write-Ahead Order Audit | N/A | No orders. |
| ☑ PermId Tracking | N/A | No orders. |
| ☑ Decimal Money Path | N/A | Data import layer uses float64 for OHLCV per `data_pipeline.md` §5. No monetary calculations. |

---

## Test Boundary Design

**No external dependencies to mock.** DataIngester is purely file I/O + pandas + SQLite. All tests are unit tests that:
- Create temporary CSV/TSV/Excel files on disk
- Construct `ParquetStore` and `MetadataIndex` with temp directories/databases
- Optionally inject `DataNormalizer` with those same temp collaborators
- Assert on `IngestResult` fields and readback via `ParquetStore.read()`

No `@pytest.mark.requires_tws` tests needed. All tests run in the default `pytest` run.

---

## Forward-Compatibility Check (§9a)

| Later Feature | Dependency on 9.8 | How Current Design Accommodates |
|---|---|---|
| **6.2b — Backtest Assumptions Configuration Page** | Listed as depending on 9.8 (`spec_generation_framework.md` §9). Needs a programmatic API for dashboard-triggered imports. | `DataIngester` class with `IngestConfig` + `IngestResult` provides a clean programmatic API. The dashboard upload handler will construct an `IngestConfig` from form data and call `DataIngester.ingest()`. No subprocess, no CLI parsing required. The `IngestResult` dataclass gives the dashboard all fields needed to render success/failure feedback. **No gap.** |

No other feature in the §9 build order table lists 9.8 as a dependency.

---

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system — essentially, a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*

### Property 1: Alias Resolution Determinism

*For any* valid permutation of known alias names for the six required fields, the alias resolution logic SHALL produce identical canonical column mappings regardless of column ordering in the input file.

**Validates: Requirements 2.6**

### Property 2: UTC Normalization Invariance

*For any* valid timezone-aware input timestamps (with explicit UTC offsets or localized via `--timezone`), every stored timestamp SHALL be in UTC regardless of the input timezone.

**Validates: Requirements 3.7**

### Property 3: Schema Invariance

*For any* valid input file accepted by the DataIngester, the output DataFrame SHALL contain exactly the five canonical columns (`open`, `high`, `low`, `close`, `volume`) with `float64` dtype and a UTC-aware `DatetimeIndex`, and SHALL pass `ParquetStore._validate_schema()` without error.

**Validates: Requirements 4.7**

### Property 4: Round-Trip Fidelity (No Silent Data Loss)

*For any* successfully imported dataset, `ParquetStore.read(symbol, sec_type, bar_size)` after import SHALL return a DataFrame where the row count equals the input row count minus rows removed by deduplication and validation rejection — no silent data loss.

**Validates: Requirements 5.3**

### Property 5: Idempotent Overwrite

*For any* successfully imported dataset, importing the same file twice with the `overwrite` overlap policy SHALL produce Parquet files with identical row count, identical OHLCV values, and identical UTC timestamps at every row position.

**Validates: Requirements 5.4**

### Property 6: Metadata-Parquet Consistency

*For any* successful import, `MetadataIndex.get_download_range(symbol, sec_type, exchange, currency, bar_size)` SHALL return a `(first, last)` tuple where both values are non-None UTC-aware datetimes matching the Parquet file's index extremes, and `ParquetStore.exists(symbol, sec_type, bar_size)` SHALL return `True`.

**Validates: Requirements 6.5**

---

## Testing Strategy

### Dual Testing Approach

- **Unit tests** (example-based): Specific scenarios from the Edge Cases table in requirements.md (EC-01 through EC-31). Each edge case becomes one or more focused test functions. Target: 100% line coverage for `src/data/historical/ingest.py` per `tech_constraints.md` §5.
- **Property-based tests** (Hypothesis): The six correctness properties above, each implemented as a Hypothesis test with `@settings(max_examples=100)`. Generators produce random OHLCV DataFrames with valid values, random column name permutations, random timezones, and random overlap scenarios.

### Property-Based Test Library

**Hypothesis** — already a project dependency (`.hypothesis/` directory exists in project root with 699 constant files and 61 example directories). No new dependency needed.

### Test Configuration
- Minimum 100 iterations per property test (`@settings(max_examples=100)`)
- Each property test tagged with: `# Feature: user-sourced-data-import, Property {N}: {title}`
- Test file: `tests/unit/data/historical/test_ingest.py` (mirrors `src/` structure)
- Additional property test file: `tests/unit/data/historical/test_ingest_properties.py`

### What Unit Tests Cover (example-based)
- File format parsing: all extensions, encoding fallback, BOM handling, ragged rows
- Column resolution: alias table, overrides, adjusted-close preference, ambiguity detection
- Timestamp parsing: all formats, timezone handling, DST, mixed offsets, epoch seconds
- Data validation: NaN/Inf rejection, OHLC relationship, negative prices, zero volume
- Overlap policies: reject, merge (disjoint), merge (overlapping), overwrite, both flags
- Metadata: provenance columns, migration, merge/overwrite update semantics
- Normalization: success, skip, failure, no schedule
- CLI: argument parsing, file-not-found early exit, structured log output
- Error handling: orphan cleanup, metadata failure after Parquet write

### What Property Tests Cover (Hypothesis-generated)
- Property 1: Random column name orderings → deterministic mapping
- Property 2: Random timezones + timestamps → all output in UTC
- Property 3: Random valid OHLCV data → output passes `_validate_schema()`
- Property 4: Random valid files → row count arithmetic holds
- Property 5: Same file imported twice with overwrite → identical output
- Property 6: After import → metadata range matches Parquet index extremes
