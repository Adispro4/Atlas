# Design Document — Zipline Bundle Ingest (Feature 3.2)

## Overview

This module (`src/backtest/zipline_bundle_ingest.py`) bridges the existing ParquetStore OHLCV data with Zipline's bcolz bundle format. It reads historical market data for each security type, transforms it into Zipline-compatible structures, and writes bundles that the downstream Zipline Portfolio Engine (Feature 3.3) consumes.

The design uses a streaming generator pattern to bound memory usage, a temporary-directory staging strategy for atomic writes, and deferred imports to ensure zero cost on the live trading path.

**Key Design Decisions:**

1. **Generator-driven ingestion** — yields `(sid, df)` tuples one at a time to Zipline's writer, never holding multiple symbols in memory simultaneously.
2. **Clean-slate rebuild** — every refresh purges and fully recompiles the bundle from ParquetStore. No incremental bcolz appends.
3. **Temporary staging + atomic move** — writes to a temp directory on the same volume, then `shutil.move()` (which resolves to `os.replace()` for same-volume operations) to the final location.
4. **Resilient calendar resolution** — tries `exchange_calendars` first (modern), falls back to `trading_calendars` (legacy Zipline dependency).
5. **Deferred Zipline imports** — all `zipline.*` imports are function-scoped, preventing heavy import chain execution during vectorbt-only screening runs.

---

## Global System Integration Matrix

### Upstream Dependencies (What feeds INTO this feature)

| Source Module | Data Type | Delivery Mechanism | Format |
|---|---|---|---|
| `src/data/historical/parquet_store.py` | OHLCV DataFrames | Direct method call (`ParquetStore.read()`, `ParquetStore.list_symbols()`) | `pd.DataFrame` (UTC DatetimeIndex, float64 OHLCV) |
| `src/core/config.py` | Storage paths, bar interval config | Constructor injection (`SystemConfig`) | Pydantic model fields |
| `src/core/errors.py` | Exception hierarchy | Import | `BundleIngestError`, `ZiplineCompatibilityError` |

### Downstream Dependencies (What CONSUMES this feature's output)

| Target Module | Data Type | Delivery Mechanism | Format |
|---|---|---|---|
| `src/backtest/zipline_portfolio_engine.py` (Feature 3.3) | bcolz bundle files | Filesystem read via Zipline's `BcolzDailyBarReader` / `BcolzMinuteBarReader` | bcolz directory format under `ZIPLINE_ROOT/data/{bundle_name}/` |
| `research.py` CLI | Refresh trigger, status reporting | Direct method call | Return values, exceptions, log output |

### State Mutation Map

| State Store | Table/Key | Mutation Type | Trigger |
|---|---|---|---|
| Filesystem: `data/zipline_bundles/` | Bundle directories (bcolz files) | CREATE/REPLACE (atomic) | `refresh()` or `ingest_bundle()` call |
| Filesystem: `data/zipline_bundles/zipline_compat_check.json` | Compat artifact | CREATE/REPLACE | First method invocation |
| Environment: `os.environ["ZIPLINE_ROOT"]` | Env var | SET (once per process) | Module initialization |

---

## Module Architecture

### Files Created

| File | Purpose |
|---|---|
| `src/backtest/zipline_bundle_ingest.py` | Main module — `ZiplineBundleIngest` class |
| `src/core/errors.py` (modified) | Add `BundleIngestError` and `ZiplineCompatibilityError` |
| `src/data/historical/parquet_store.py` (modified) | Add `list_symbols()` method |
| `src/backtest/__init__.py` (modified) | Export `ZiplineBundleIngest` |

### Class Hierarchy

```
Exception
└── BundleIngestError
    └── ZiplineCompatibilityError
```

No abstract classes. No inheritance beyond the exception hierarchy. `ZiplineBundleIngest` is a standalone class with injected dependencies.

---

## Components and Interfaces

### Function & Method Signatures

#### `src/core/errors.py` — New Exception Classes

```python
class BundleIngestError(Exception):
    """Raised for all non-recoverable bundle ingest failures."""

    def __init__(self, message: str) -> None:
        self.message: str = message
        super().__init__(message)


class ZiplineCompatibilityError(BundleIngestError):
    """Raised when zipline-reloaded cannot be imported on the current Python."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
```

#### `src/data/historical/parquet_store.py` — New Method

```python
def list_symbols(self, sec_type: str, bar_size: str) -> list[str]:
    """Discover all symbols with data for a given security type.

    Globs directory names under {root}/historical/{sec_type}/
    and returns sorted unique symbol names that have data for the
    specified bar_size.

    Args:
        sec_type: Asset-class string (e.g., "STK").
        bar_size: IBKR bar size string (e.g., "1 day", "5 mins").

    Returns:
        Sorted list of symbol names with available data.
    """
```

#### `src/backtest/zipline_bundle_ingest.py` — Main Class

```python
import logging
import re
from pathlib import Path
from typing import Any

import pandas as pd

logger = logging.getLogger(__name__)

# Module-level constants (no Zipline imports here)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}

_BUNDLE_CONFIG: dict[str, dict[str, str]] = {
    "ibkr_stk": {"sec_type": "STK", "calendar": "XNYS", "asset_type": "equity"},
    "ibkr_opt": {"sec_type": "OPT", "calendar": "XNYS", "asset_type": "option"},
    "ibkr_fut": {"sec_type": "FUT", "calendar": "XCME", "asset_type": "future"},
}

# Symbol validation — matches download_service.py constraints
_SYMBOL_MIN_LENGTH: int = 1
_SYMBOL_MAX_LENGTH: int = 10
_UNSAFE_SYMBOL_PATTERN: re.Pattern[str] = re.compile(r'[/\\<>:"|?*\x00]')


class ZiplineBundleIngest:
    """Converts ParquetStore OHLCV data into Zipline-compatible bcolz bundles.

    Manages ZIPLINE_ROOT environment variable, calendar resolution,
    compatibility verification, and streaming bundle compilation.

    All Zipline imports are deferred to method bodies. Importing this
    module does NOT trigger any Zipline code execution.

    The ZIPLINE_ROOT environment variable is set exactly once per process
    invocation, before any Zipline import, pointing to
    {project_root}/data/zipline_bundles/.

    Args:
        parquet_store: Initialized ParquetStore instance for reading OHLCV data.
        project_root: Absolute path to the project root directory.
        base_bar_interval: Configured base bar interval (default: "5 mins").
    """

    def __init__(
        self,
        parquet_store: "ParquetStore",
        project_root: Path,
        base_bar_interval: str = "5 mins",
    ) -> None: ...

    # --- Public API ---

    def refresh(self, sec_type: str | None = None) -> dict[str, Any]:
        """Rebuild all (or one) registered bundles from current ParquetStore.

        Args:
            sec_type: If provided, rebuild only bundles for this security type.
                      If None, rebuild all registered bundles.

        Returns:
            Summary dict with keys: bundles_rebuilt (int), total_symbols (int),
            total_bars (int), elapsed_seconds (float).

        Raises:
            BundleIngestError: On any non-recoverable failure during rebuild.
            ZiplineCompatibilityError: If Zipline cannot be imported.
        """

    def check_compatibility(self) -> dict[str, Any]:
        """Verify zipline-reloaded is importable. Write compat artifact.

        Returns:
            Dict with keys: python_version, zipline_version (str|None),
            timestamp, status ("pass"|"fail").

        Raises:
            ZiplineCompatibilityError: If zipline cannot be imported.
        """

    # --- Bundle Compilation ---

    def ingest_daily_bundle(self, bundle_name: str) -> dict[str, Any]:
        """Compile daily OHLCV bundle for one security type.

        Args:
            bundle_name: One of "ibkr_stk", "ibkr_opt", "ibkr_fut".

        Returns:
            Summary dict: symbols_processed (int), bars_written (int),
            date_range (tuple[str, str]), elapsed_seconds (float).

        Raises:
            BundleIngestError: On write failure, zero symbols, or read error.
        """

    def ingest_minute_bundle(self, bundle_name: str) -> dict[str, Any]:
        """Compile minute OHLCV bundle for one security type.

        Args:
            bundle_name: One of "ibkr_stk", "ibkr_opt", "ibkr_fut".

        Returns:
            Summary dict: symbols_processed (int), bars_written (int),
            date_range (tuple[str, str]), elapsed_seconds (float).

        Raises:
            BundleIngestError: On write failure, zero symbols, or read error.
        """

    # --- Private Helpers ---

    def _resolve_zipline_root(self) -> Path:
        """Resolve and set ZIPLINE_ROOT env var. Idempotent."""

    def _resolve_calendar_getter(self) -> "Callable[[str], Any]":
        """Try exchange_calendars, fall back to trading_calendars."""

    def _get_calendar(self, calendar_name: str) -> Any:
        """Get an exchange calendar instance by name."""

    def _check_zipline_imports(self) -> None:
        """Deferred import check. Raises ZiplineCompatibilityError on failure."""

    def _validate_symbol(self, symbol: str) -> bool:
        """Return True if symbol passes filesystem safety validation."""

    def _assign_sids(self, symbols: list[str]) -> dict[str, int]:
        """Deterministic SID assignment via alphabetical sort."""

    def _daily_data_generator(
        self, symbols: list[str], sec_type: str, sid_map: dict[str, int]
    ) -> "Generator[tuple[int, pd.DataFrame], None, None]":
        """Streaming generator yielding (sid, df) for daily bar writer."""

    def _minute_data_generator(
        self, symbols: list[str], sec_type: str, sid_map: dict[str, int],
        calendar: Any,
    ) -> "Generator[tuple[int, pd.DataFrame], None, None]":
        """Streaming generator yielding (sid, df) for minute bar writer."""

    def _write_compat_artifact(self, result: dict[str, Any]) -> None:
        """Write zipline_compat_check.json to ZIPLINE_ROOT."""

    def _atomic_bundle_write(
        self, bundle_name: str, write_fn: "Callable[[Path], None]"
    ) -> None:
        """Execute write_fn in temp dir, then atomic move to final location."""
```

### Interaction Flow — `refresh()` Call Sequence

```mermaid
sequenceDiagram
    participant CLI as research.py
    participant ZBI as ZiplineBundleIngest
    participant PS as ParquetStore
    participant FS as Filesystem
    participant ZW as Zipline Writers

    CLI->>ZBI: refresh(sec_type=None)
    ZBI->>ZBI: _resolve_zipline_root()
    ZBI->>ZBI: _check_zipline_imports()
    ZBI->>ZBI: _write_compat_artifact(pass)
    
    loop For each bundle in _BUNDLE_CONFIG
        ZBI->>ZBI: ingest_daily_bundle(bundle_name)
        ZBI->>PS: list_symbols(sec_type, "1 day")
        PS-->>ZBI: ["AAPL", "MSFT", ...]
        ZBI->>ZBI: _validate_symbol() for each
        ZBI->>ZBI: _assign_sids(valid_symbols)
        ZBI->>ZBI: _atomic_bundle_write(bundle_name, write_fn)
        Note over ZBI,FS: write_fn creates temp dir
        ZBI->>ZBI: _daily_data_generator(...)
        loop For each symbol (streaming)
            ZBI->>PS: read(symbol, sec_type, "1 day")
            PS-->>ZBI: pd.DataFrame
            ZBI-->>ZW: yield (sid, transformed_df)
        end
        Note over ZBI,FS: shutil.move(temp → final)
        
        ZBI->>ZBI: ingest_minute_bundle(bundle_name)
        Note over ZBI: Same pattern with "5 mins" bar_size
    end
    
    ZBI-->>CLI: summary dict
```

---

## Data Models

This feature is primarily imperative (no new Pydantic models needed for validation gates). Data flows are:

### Input: ParquetStore DataFrame Schema

```
Index: DatetimeIndex (UTC, tz-aware)
Columns: open (float64), high (float64), low (float64), close (float64), volume (float64)
```

### Output: Zipline Writer Expected Format

**Daily Bar Writer** expects an iterable of `(sid: int, df: pd.DataFrame)` where `df` has:
```
Index: DatetimeIndex (UTC)
Columns: open, high, low, close, volume (float64)
```

**Minute Bar Writer** expects an iterable of `(sid: int, df: pd.DataFrame)` where `df` has:
```
Index: DatetimeIndex (UTC, aligned to exchange calendar trading minutes)
Columns: open, high, low, close, volume (float64)
```

### Compatibility Artifact Schema (`zipline_compat_check.json`)

```json
{
    "python_version": "3.12.4",
    "zipline_version": "3.0.1",
    "timestamp": "2024-01-15T10:30:00Z",
    "status": "pass"
}
```

On failure, `zipline_version` is `null` and `status` is `"fail"`.

### SID Assignment

Deterministic mapping: sort symbols alphabetically, assign sequential integers starting at 0.

```python
# For symbols ["MSFT", "AAPL", "GOOG"]:
# Sorted: ["AAPL", "GOOG", "MSFT"]
# SIDs:   {AAPL: 0, GOOG: 1, MSFT: 2}
```

---

## Configuration Schema

No new `config.yaml` keys. The module derives paths from existing config:

| Parameter | Source | Value |
|---|---|---|
| `ZIPLINE_ROOT` | Derived | `{project_root}/data/zipline_bundles/` |
| `base_bar_interval` | `config.yaml → data.base_bar_interval` | `"5 mins"` (default) |
| `historical_data_path` | `config.yaml → storage.historical_data_path` | `"./data/historical"` |

---

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system — essentially, a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*

### Property 1: Deterministic SID Assignment

*For any* list of unique symbol strings, sorting them alphabetically and assigning sequential integer SIDs from 0 must always produce the same mapping, and all SIDs within a bundle must be unique.

**Validates: Requirements 4.5, 9.2**

### Property 2: Symbol Validation Correctness

*For any* string containing characters matching the unsafe pattern (`/\<>:"|?*\x00`) or exceeding length bounds (outside 1-10 characters), the validation function must reject it. *For any* string of 1-10 characters containing none of these unsafe characters, the validation function must accept it.

**Validates: Requirements 4.6, 5.7**

### Property 3: Compatibility Artifact Completeness

*For any* Python version string and zipline version (string or null), the produced JSON artifact must contain exactly the keys `python_version`, `zipline_version`, `timestamp`, and `status`, with `status` being one of `"pass"` or `"fail"`.

**Validates: Requirements 1.3**

### Property 4: Atomic Rebuild Preserves Previous on Failure

*For any* bundle name with an existing valid bundle directory, if the write operation raises an exception, the original bundle directory must remain unchanged (identical content to before the operation), and no temporary directory must remain on the filesystem.

**Validates: Requirements 6.2, 6.3**

### Property 5: Minute Data Calendar Alignment

*For any* DataFrame with UTC minute timestamps and any valid exchange calendar, after alignment filtering, all remaining timestamps must correspond to valid trading minutes on that calendar (no bars outside sessions).

**Validates: Requirements 5.5**

### Property 6: Streaming Generator Memory Bound

*For any* list of N symbols, the data generator must yield `(sid, df)` tuples one at a time, and at any point during iteration, at most one symbol's DataFrame is held in memory (the currently-yielded one). The generator must never accumulate all DataFrames simultaneously.

**Validates: Requirements 14.2, 14.3, 5.6**

### Property 7: Asset Metadata Date Range Accuracy

*For any* symbol's DataFrame with a UTC DatetimeIndex, the `start_date` recorded in asset metadata must equal the DataFrame's index minimum, and the `end_date` must equal the index maximum.

**Validates: Requirements 9.3**

### Property 8: Deferred Import Isolation

*For any* Python environment (with or without `zipline` installed), importing `src.backtest.zipline_bundle_ingest` at module level must succeed without triggering any Zipline code execution or raising `ImportError`.

**Validates: Requirements 8.1, 8.2, 8.3**

---

## Error Handling Matrix

| Error Condition | Classification | Recovery Action | Log Level |
|---|---|---|---|
| `zipline` import fails (`ImportError`, `ModuleNotFoundError`) | Fatal (feature-level) | Write fail artifact, raise `ZiplineCompatibilityError` | CRITICAL |
| `ParquetStore.read()` raises `OSError` / `ArrowInvalid` | Fatal (bundle-level) | Abort current bundle, clean temp, raise `BundleIngestError` | ERROR |
| Symbol fails validation | Skip | Skip symbol, continue with next | ERROR |
| `ParquetStore.read()` returns `None` for a symbol | Skip | Skip symbol, continue with next | WARNING |
| ALL symbols return `None` (zero data) | Fatal (bundle-level) | Raise `BundleIngestError` | ERROR |
| Atomic write `shutil.move()` fails | Fatal (bundle-level) | Preserve original, clean temp, raise `BundleIngestError` | ERROR |
| `exchange_calendars` import fails | Fallback | Try `trading_calendars` | INFO |
| Both calendar libraries unavailable | Fatal (feature-level) | Raise `ZiplineCompatibilityError` | CRITICAL |
| Minute bars fall outside trading session | Filter | Discard out-of-session bars | WARNING (aggregate count) |
| Temp directory creation fails | Fatal (bundle-level) | Raise `BundleIngestError` | ERROR |

### Exception Propagation Rules

- `BundleIngestError` and `ZiplineCompatibilityError` are NEVER caught internally — they propagate to `research.py` CLI for exit code reporting.
- Individual symbol failures (validation, None data) do NOT abort the bundle — only `ParquetStore.read()` exceptions abort.
- The atomic write pattern ensures partial bundles are never visible to consumers.

---

## Testing Strategy

### Property-Based Tests (Hypothesis)

The feature contains pure logic suitable for property-based testing: SID assignment, symbol validation, artifact schema, calendar alignment, and atomic write semantics.

**Library**: `hypothesis` (already present in the project — see `.hypothesis/` directory)
**Minimum iterations**: 100 per property test
**Tag format**: `# Feature: zipline-bundle-ingest, Property N: {property_text}`

Each correctness property above maps to one property-based test:

| Property | Test Focus | Generator Strategy |
|---|---|---|
| 1 (SID assignment) | Determinism + uniqueness | `st.lists(st.text(alphabet=ascii_uppercase+digits, min_size=1, max_size=10), unique=True)` |
| 2 (Symbol validation) | Accept/reject boundary | `st.text()` with both safe and unsafe character strategies |
| 3 (Compat artifact) | Schema completeness | `st.tuples(version_strings, st.one_of(version_strings, st.none()))` |
| 4 (Atomic rebuild) | Failure preservation | Parameterized exception injection during write |
| 5 (Calendar alignment) | Session membership | Random minute timestamps + real calendar instances |
| 6 (Streaming generator) | Memory bound | Variable-length symbol lists with mock ParquetStore |
| 7 (Metadata dates) | Index min/max accuracy | Random OHLCV DataFrames with varying date ranges |
| 8 (Deferred import) | Module isolation | Tested without zipline in sys.modules |

### Unit Tests (pytest)

Example-based tests for:
- Compatibility check pass/fail paths
- `list_symbols()` with empty/populated directories
- `refresh()` with single sec_type filter
- Error propagation (ParquetStore exceptions → BundleIngestError)
- Calendar fallback resolution (exchange_calendars → trading_calendars)
- Logging output verification (domain tags, levels)
- ZIPLINE_ROOT env var set exactly once

### Integration Tests

- End-to-end ingest with synthetic Parquet data → verify bcolz files readable by Zipline
- Full refresh cycle with multiple security types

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
- [x] SQLite for all persistence (no PostgreSQL, no Redis, no external DBs) — N/A: this feature writes filesystem artifacts only
- [x] YAML for configuration (no etcd, no Consul, no config servers)
- [x] asyncio for concurrency (no Celery, no RabbitMQ) — N/A: synchronous module
- [x] Single-process architecture (no microservices, no service mesh)
- [x] Direct Python imports for module communication (no RPC, no gRPC)
- [x] File-based logging (no ELK stack, no Datadog)
- [x] Telegram for notifications (no PagerDuty) — N/A: no notifications from this module
- [x] Headless-capable (no GUI dependencies, no interactive prompts in production)

### Complexity Budget
- [x] No abstract factory patterns unless 3+ concrete implementations exist TODAY
- [x] No plugin discovery mechanisms unless 3+ plugins exist TODAY
- [x] No generic middleware chains — explicit, named function calls only
- [x] No event bus abstractions — direct asyncio.Queue fan-out only — N/A: synchronous
- [x] No ORM layers — raw SQLite with explicit SQL statements — N/A: no SQLite in this module
- [x] No multi-broker abstractions — ibapi is the sole broker interface — N/A: no broker interaction

---

## Timeline & Data Integrity Verification Checklist

| Check | Rule | Status | Justification |
|---|---|---|---|
| ☐ Closed Bars Only | Strategies receive ONLY completely closed bars | N/A | This module reads from ParquetStore (already complete historical bars). No live bar construction. |
| ☐ 1-Minute Atomic Baseline | Uses configurable base bar interval | PASS | Reads `data.base_bar_interval` from config for minute bundles. |
| ☐ UTC Normalization | All timestamps normalized to UTC | PASS | ParquetStore enforces UTC DatetimeIndex. Module preserves UTC throughout. |
| ☐ Contiguous Index | No gaps in DataFrame index | N/A | Gaps in historical data are the downloader's responsibility. Bundle ingest passes data as-is to Zipline writers (which handle their own gap representation). |
| ☐ Parquet Filename Metadata | Historical files use canonical naming | PASS | Reads via `ParquetStore.read()` which handles filename resolution internally. |
| ☐ Cross-Timeframe Verification | Aggregated bars verified | N/A | No bar aggregation performed. Data read at native resolution. |
| ☐ Staleness Guard | 2× base interval threshold | N/A | Offline batch operation, no real-time data. |

---

## Risk & Execution Safety Verification Checklist

| Check | Rule | Status | Justification |
|---|---|---|---|
| ☐ Janus Inbound / Direct Outbound | Janus queue for inbound data | N/A | No live broker connection. Pure filesystem read/write. |
| ☐ 3-Policy Order Lifecycle | Configurable TIF | N/A | No order submission. |
| ☐ GTC Bracket Children | Brackets use GTC | N/A | No order submission. |
| ☐ 10-Gate Risk Matrix | Sequential validation | N/A | No order submission. |
| ☐ Signal Freshness Windows | Signals rejected if stale | N/A | No signal generation. |
| ☐ No-Fly Zone (Close) | Intraday entries blocked 15:55–16:00 | N/A | No trading. |
| ☐ Daily Strategy Wake | 15:50 EST wake | N/A | Not a strategy. |
| ☐ Write-Ahead Order Audit | Persist before placeOrder | N/A | No orders. |
| ☐ PermId Tracking | Use PermId post-submission | N/A | No orders. |
| ☐ Decimal Money Path | All PnL/capital in Decimal | N/A | No monetary calculations. All data is float64 OHLCV for Zipline consumption. |
