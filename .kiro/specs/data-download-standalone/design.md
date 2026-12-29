# Design Document — Data Download Standalone

## Overview

This design implements three access paths to the existing Historical Data Downloader (Feature 2.2): a CLI subcommand in `research.py`, a `StandaloneDownloadService` orchestration class, and a `DownloadIfMissingResolver` for seamless backtest data sourcing. The Dashboard Download Panel is **deferred** to Phase 6.2 but its route interface and SSE contract are documented here for future integration.

The architecture is purely compositional — no new IBKR interaction patterns, no new storage formats. The service layer wraps existing `HistoricalDownloader`, `ParquetStore`, `MetadataIndex`, and `ResearchClient` with lifecycle management, market-hours enforcement, progress reporting, and batch orchestration.

**Key design decisions:**
- `StandaloneDownloadService` lives in `src/data/historical/` (module cohesion)
- Market hours enforcement via `zoneinfo.ZoneInfo("US/Eastern")` — no hardcoded UTC offsets
- Progress feedback via an optional `progress_callback` parameter on `HistoricalDownloader`
- `MarketHoursError` exception in `src/core/errors.py`
- Maximum 100 symbols per batch request

---

## Global System Integration Matrix

### Upstream Dependencies (What feeds INTO this feature)

| Source Module | Data Type | Delivery Mechanism | Format |
|--------------|-----------|-------------------|--------|
| `config/config.yaml` | System configuration | `load_and_validate_config()` | `SystemConfig` Pydantic model |
| `src/data/research_client.py` | TWS connection + historical bars | Constructor injection → context manager | `ResearchClient` instance |
| `src/data/historical/downloader.py` | Chunked bar retrieval | Direct method call (`download`, `download_batch`) | `ContractResult`, `BatchResult` |
| `src/data/historical/parquet_store.py` | OHLCV storage | Direct method call (`read`, `write`, `get_existing_range`) | `pd.DataFrame` / `Path` |
| `src/data/historical/metadata.py` | Download state tracking | Direct method call | `MetadataIndex` |
| `src/core/request_ids.py` | Request ID allocation | Constructor injection | `RequestIdDispenser` |

### Downstream Dependencies (What CONSUMES this feature's output)

| Target Module | Data Type | Delivery Mechanism | Format |
|--------------|-----------|-------------------|--------|
| `src/backtest/` (future) | Historical OHLCV data | `DownloadIfMissingResolver.resolve()` → `pd.DataFrame` | Canonical 5-column float64 DataFrame |
| `src/dashboard/` (deferred Phase 6.2) | Download status + progress | SSE endpoint (`/api/download/progress`) | `ProgressEvent` JSON |
| Terminal (operator) | Progress + completion logs | Structured logging at INFO level | `[SYSTEM.DATA]` domain-tagged JSON |
| `data/historical/` directory | Parquet files | `ParquetStore.write()` | `{symbol}_{barsize}_{start}_{end}.parquet` |

### State Mutation Map

| State Store | Table/Key | Mutation Type | Trigger |
|-------------|-----------|---------------|---------|
| `metadata.sqlite` | `download_state` | UPSERT `last_downloaded_ts` | Each successful contract download |
| `metadata.sqlite` | `download_gaps` | INSERT | Each chunk failure (no_data, server_error, network_error) |
| `metadata.sqlite` | `contract_status` | UPSERT `active=0` | Error 354 (subscription missing) |
| Parquet store | `{symbol}_{barsize}_*.parquet` | CREATE or REPLACE (atomic) | Successful download with bars |

### New Interfaces Introduced (Future Consumers)

| Interface | Consumer | Notes |
|-----------|----------|-------|
| `StandaloneDownloadService.run_batch()` | Dashboard Download Panel (Phase 6.2) | Called via `asyncio.to_thread()` from FastAPI background task |
| `GET /api/download/progress` (SSE) | Dashboard HTMX panel (Phase 6.2) | Documented here; implemented later |
| `POST /api/download/start` | Dashboard HTMX panel (Phase 6.2) | Documented here; implemented later |
| `DownloadIfMissingResolver.resolve()` | `src/backtest/vectorbt_screener.py` (Feature 3.1) | Replaces direct `ParquetStore.read()` where configured |

---

## Architecture

### File Map — New Files

| File Path | Responsibility | Lines (est.) |
|-----------|---------------|-------------|
| `research.py` (project root) | Entry point with `download` subcommand + stubs for `backtest`, `generate`, `registry` | ~120 |
| `src/data/historical/download_service.py` | `StandaloneDownloadService` — batch orchestration, lifecycle, market hours | ~200 |
| `src/data/historical/resolver.py` | `DownloadIfMissingResolver` — local-first data resolver for backtest pipeline | ~150 |
| `src/data/historical/progress.py` | `ProgressEvent` Pydantic model | ~80 |
| `src/data/historical/market_hours.py` | `check_market_hours()` + `MarketHoursError` reference (exception in errors.py) | ~50 |

### File Map — Modified Files

| File Path | Change | Reason |
|-----------|--------|--------|
| `src/core/errors.py` | Add `MarketHoursError(Exception)` | New domain exception for market hours block |
| `src/data/historical/__init__.py` | Export new public classes | Package API surface |
| `src/data/historical/downloader.py` | Add `progress_callback` parameter to `download()` and `download_batch()` | Progress reporting hook |

### Class Hierarchy (Composition, No Inheritance)

```
StandaloneDownloadService
  ├── uses → ResearchClient (via factory callable)
  ├── uses → HistoricalDownloader
  ├── uses → ParquetStore
  ├── uses → MetadataIndex
  └── uses → check_market_hours()

DownloadIfMissingResolver
  ├── uses → StandaloneDownloadService
  └── uses → ParquetStore

research.py
  └── uses → StandaloneDownloadService (via argparse subcommand)
```

---

## Components and Interfaces

### 1. `MarketHoursError` — `src/core/errors.py`

```python
class MarketHoursError(Exception):
    """Raised when a standalone download is attempted during US market hours.

    Regular Trading Hours: 09:30:00–16:00:00 US/Eastern, Monday–Friday.
    Downloads are blocked during this window to avoid competing with
    live/paper trading sessions for TWS connectivity.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message: str = message
```

### 2. `check_download_safety()` — `src/data/historical/market_hours.py`

```python
from datetime import datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

from src.core.errors import MarketHoursError

_EASTERN: ZoneInfo = ZoneInfo("US/Eastern")
_MARKET_OPEN: time = time(9, 30, 0)
_MARKET_CLOSE: time = time(16, 0, 0)


def is_market_open(*, now: datetime | None = None) -> bool:
    """Return True if current time is within US equity RTH on a weekday.

    Args:
        now: Optional override for testability. If None, uses current UTC time.
    """
    ...


def has_live_positions(live_state_db_path: Path) -> bool:
    """Return True if live_state.sqlite contains any active position quantities.

    Queries the strategy_positions table directly (read-only, no TWS needed).
    Returns False if the DB does not exist or is inaccessible.

    Also checks the session_dirty flag — if set (session_dirty=1), this
    function cannot trust the position data and returns a sentinel that
    triggers automatic reconciliation at the caller level.

    Args:
        live_state_db_path: Absolute path to live_state.sqlite.
    """
    ...


def auto_reconcile_positions(
    live_state_db_path: Path,
    ibkr_config: "IBKRConfig",
    request_id_dispenser: "RequestIdDispenser",
) -> bool:
    """Perform lightweight position reconciliation when dirty flag is set.

    Connects to TWS via ResearchClient, calls fetch_contract_details-style
    position query, compares against local strategy_positions, updates the
    DB to match TWS reality, and clears session_dirty = 0.

    Returns True if reconciliation succeeded and positions are now trusted.
    Returns False if TWS cannot be reached (caller should block the download).

    Args:
        live_state_db_path: Path to live_state.sqlite.
        ibkr_config: TWS connection parameters.
        request_id_dispenser: ID allocator for the reconciliation connection.
    """
    ...


def check_download_safety(
    live_state_db_path: Path,
    *,
    ibkr_config: "IBKRConfig | None" = None,
    request_id_dispenser: "RequestIdDispenser | None" = None,
    now: datetime | None = None,
) -> None:
    """Raise MarketHoursError only if download is unsafe.

    Three-step gate:
    1. Check session_dirty flag — if set and TWS available, auto-reconcile
       (connects, queries positions, updates DB, clears flag). If set and TWS
       NOT available, raise MarketHoursError.
    2. Condition A: market is closed (outside 09:30–16:00 ET Mon–Fri, or weekend)
    3. Condition B: no live positions in live_state.sqlite

    Permits download if EITHER condition A or B is satisfied.
    Raises only when BOTH A and B are False (market open AND positions active).

    Args:
        live_state_db_path: Path to live_state.sqlite for position check.
        ibkr_config: Required for auto-reconciliation if dirty flag is set.
        request_id_dispenser: Required for auto-reconciliation TWS connection.
        now: Optional UTC datetime override for testability.

    Raises:
        MarketHoursError: If market open AND live positions exist, OR if
            dirty flag set and TWS unreachable for auto-reconciliation.
    """
    ...
```

### 3. `ProgressEvent` — `src/data/historical/progress.py`

```python
from pydantic import BaseModel, Field


class ProgressEvent(BaseModel):
    """Progress event emitted after each chunk or symbol completion.

    Designed to be serializable to JSON for SSE streaming (dashboard)
    and structured logging (CLI).
    """

    model_config = {"strict": True}

    event_type: str  # "chunk_complete" | "symbol_complete" | "batch_complete" | "error"
    symbol: str
    symbols_completed: int = 0
    symbols_total: int = 0
    bars_downloaded: int = 0
    percentage: float = Field(ge=0.0, le=100.0, default=0.0)
    eta_seconds: float | None = None
    error_message: str | None = None
    status: str = "in_progress"  # "in_progress" | "complete" | "failed"
```

### 4. `StandaloneDownloadService` — `src/data/historical/download_service.py`

```python
from __future__ import annotations

import logging
import time as time_module
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import ValidationError

from src.core.config import IBKRConfig, StorageConfig
from src.core.errors import MarketHoursError
from src.core.request_ids import RequestIdDispenser
from src.data.historical.downloader import HistoricalDownloader
from src.data.historical.market_hours import check_market_hours
from src.data.historical.metadata import MetadataIndex
from src.data.historical.models import BatchResult, ContractSpec, EquitySpec
from src.data.historical.parquet_store import ParquetStore
from src.data.historical.progress import ProgressEvent

if TYPE_CHECKING:
    from src.data.research_client import ResearchClient


__all__: list[str] = ["StandaloneDownloadService"]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}

_MAX_BATCH_SIZE: int = 100


class StandaloneDownloadService:
    """Orchestrates standalone multi-symbol batch downloads.

    Manages the full TWS connect/download/disconnect lifecycle
    independently of any trading components. All dependencies are
    injected via constructor (DI pattern per system_standards.md §2).

    Args:
        ibkr_config: Validated IBKR connection configuration.
        storage_root: Absolute path to the historical data root directory.
        metadata_db_path: Absolute path to the metadata SQLite database.
        request_id_dispenser: Shared request ID allocator.
        progress_callback: Optional function called with ProgressEvent
            after each symbol completes. Used by CLI for logging and
            by dashboard (future) for SSE push.
    """

    def __init__(
        self,
        ibkr_config: IBKRConfig,
        storage_root: Path,
        metadata_db_path: Path,
        live_state_db_path: Path,
        request_id_dispenser: RequestIdDispenser,
        progress_callback: Callable[[ProgressEvent], None] | None = None,
    ) -> None:
        ...

    def run_batch(
        self,
        specs: list[ContractSpec],
        bar_size: str,
        start_date: datetime,
        end_date: datetime,
    ) -> BatchResult:
        """Execute a full connect → download → disconnect cycle.

        Steps:
        1. Validate batch size (≤ 100 symbols).
        2. Check download safety — raise MarketHoursError only if market open AND positions active.
        3. Instantiate ResearchClient and connect to TWS.
        4. Construct HistoricalDownloader with injected dependencies.
        5. Call download_batch() with progress_callback wired in.
        6. Disconnect ResearchClient (guaranteed via try/finally).
        7. Return BatchResult.

        Args:
            specs: List of validated ContractSpec instances.
            bar_size: IBKR barSizeSetting string.
            start_date: UTC start of requested range.
            end_date: UTC end of requested range.

        Returns:
            BatchResult with per-symbol results.

        Raises:
            MarketHoursError: If within US RTH window.
            ValueError: If batch exceeds 100 symbols.
            IBKRConnectionError: If TWS connection fails within 30s.
        """
        ...

    @staticmethod
    def validate_symbols(raw_symbols: str) -> list[str]:
        """Parse, strip, and validate a comma-separated symbol string.

        Steps:
        1. Split on comma.
        2. Strip leading/trailing whitespace from each token.
        3. Reject empty strings after stripping.
        4. Validate each token against ContractSpec symbol constraints
           (1-10 chars, no unsafe filesystem characters).

        Args:
            raw_symbols: Comma-separated string (e.g. "AAPL, MSFT, GOOG").

        Returns:
            List of validated symbol strings.

        Raises:
            ValueError: If any token fails validation, with details of
                the offending token(s).
        """
        ...
```

### 5. `DownloadIfMissingResolver` — `src/data/historical/resolver.py`

```python
from __future__ import annotations

import logging
from datetime import datetime
from typing import Literal

import pandas as pd

from src.data.historical.download_service import StandaloneDownloadService
from src.data.historical.models import ContractSpec
from src.data.historical.parquet_store import ParquetStore
from src.data.historical.progress import ProgressEvent


__all__: list[str] = ["DownloadIfMissingResolver", "ResolverResult"]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}


class ResolverResult:
    """Result of a resolve() call with data + status metadata."""

    def __init__(
        self,
        data: pd.DataFrame | None,
        status: str,
        message: str = "",
    ) -> None:
        self.data: pd.DataFrame | None = data
        self.status: str = status  # "full" | "partial_local_only" | "downloaded" | "not_found"
        self.message: str = message


class DownloadIfMissingResolver:
    """Local-first data resolver that downloads missing ranges on demand.

    Checks ParquetStore first. If data is missing or partial, connects
    to TWS and downloads only the gap. Supports three modes:
    - "local_only": Never connect to TWS.
    - "download_if_missing": Download gaps, fall back to local on TWS failure.
    - "force_download": Always re-download regardless of local state.

    Args:
        store: ParquetStore instance for local data access.
        download_service: StandaloneDownloadService for TWS downloads.
    """

    def __init__(
        self,
        store: ParquetStore,
        download_service: StandaloneDownloadService,
    ) -> None:
        self._store = store
        self._service = download_service

    def resolve(
        self,
        contract_spec: ContractSpec,
        bar_size: str,
        start_date: datetime,
        end_date: datetime,
        mode: Literal["local_only", "download_if_missing", "force_download"] = "download_if_missing",
    ) -> ResolverResult:
        """Resolve data for a contract, downloading if necessary.

        Args:
            contract_spec: The contract to resolve.
            bar_size: IBKR barSizeSetting string.
            start_date: UTC start of requested range.
            end_date: UTC end of requested range.
            mode: Resolution strategy.

        Returns:
            ResolverResult with data (DataFrame or None) and status.

        Raises:
            IBKRConnectionError: Only in "force_download" mode on TWS failure.
            MarketHoursError: If download needed during market hours.
        """
        ...
```

### 6. `research.py` — CLI Entry Point (project root)

```python
"""Research CLI entry point — offline data management, backtesting, AI generation.

Subcommands:
  download   Download historical OHLCV data for specified symbols.
  backtest   (stub — deferred to Feature 3.1)
  generate   (stub — deferred to Feature 7.1)
  registry   (stub — deferred to Feature SV-04)
"""
from __future__ import annotations

import argparse
import logging
import sys
from datetime import UTC, datetime
from pathlib import Path

from src.core.config import SystemConfig, load_and_validate_config, resolve_config_path
from src.core.errors import MarketHoursError


logger = logging.getLogger(__name__)


def _build_parser() -> argparse.ArgumentParser:
    """Build the top-level argument parser with subcommands."""
    parser = argparse.ArgumentParser(
        prog="research",
        description="Research CLI — data downloads, backtesting, strategy generation.",
    )
    parser.add_argument(
        "--config",
        type=str,
        default=None,
        help="Path to config.yaml (default: config/config.yaml)",
    )
    subparsers = parser.add_subparsers(dest="command")

    # --- download subcommand ---
    dl = subparsers.add_parser("download", help="Download historical data from IBKR")
    dl.add_argument("--symbols", required=True, type=str, help="Comma-separated ticker symbols")
    dl.add_argument("--bar-size", default="1 day", type=str, help="IBKR bar size (default: '1 day')")
    dl.add_argument("--start", required=True, type=str, help="Start date (YYYYMMDD)")
    dl.add_argument("--end", default=None, type=str, help="End date (YYYYMMDD, default: today)")
    dl.add_argument("--sec-type", default="STK", type=str, help="Security type (default: STK)")
    dl.add_argument("--exchange", default="SMART", type=str, help="Exchange (default: SMART)")
    dl.add_argument("--currency", default="USD", type=str, help="Currency (default: USD)")

    # --- stubs for future subcommands ---
    subparsers.add_parser("backtest", help="(stub) Run backtests")
    subparsers.add_parser("generate", help="(stub) AI strategy generation")
    subparsers.add_parser("registry", help="(stub) Strategy registry queries")

    return parser


def _cmd_download(args: argparse.Namespace, config: SystemConfig) -> int:
    """Execute the download subcommand. Returns exit code."""
    ...


def main() -> None:
    """Entry point: parse args, validate config, dispatch subcommand."""
    parser = _build_parser()
    args = parser.parse_args()

    if args.command is None:
        parser.print_help()
        sys.exit(0)

    config_path = resolve_config_path(args.config)
    config = load_and_validate_config(config_path)

    # Configure logging after config validation
    # (simplified for research.py — full logging setup)

    if args.command == "download":
        sys.exit(_cmd_download(args, config))
    else:
        logger.info("Subcommand '%s' is not yet implemented.", args.command, extra={"domain": "[SYSTEM.DATA]"})
        sys.exit(0)


if __name__ == "__main__":
    main()
```

### 7. Modification to `HistoricalDownloader` — Progress Callback

```python
# In src/data/historical/downloader.py — modified signatures:

from collections.abc import Callable
from src.data.historical.progress import ProgressEvent

class HistoricalDownloader:
    def download(
        self,
        contract_spec: ContractSpec,
        bar_size: str,
        start_date: datetime,
        end_date: datetime,
        progress_callback: Callable[[ProgressEvent], None] | None = None,
    ) -> ContractResult:
        """Download historical bars for a single contract.

        Added: progress_callback parameter. If provided, called after each
        chunk completes with a ProgressEvent containing bars_downloaded count.
        """
        ...

    def download_batch(
        self,
        specs: list[tuple[ContractSpec, str, datetime, datetime]],
        progress_callback: Callable[[ProgressEvent], None] | None = None,
    ) -> BatchResult:
        """Download historical bars for a list of contracts.

        Added: progress_callback parameter. If provided, called after each
        symbol completes with overall batch progress.
        """
        ...
```

### 8. Dashboard Interface Specification (Deferred — Phase 6.2)

**These interfaces are documented for future integration but NOT implemented in this spec.**

#### Route: `POST /api/download/start`

```python
# Request body (JSON):
{
    "symbols": "AAPL,MSFT,GOOG",  # comma-separated
    "bar_size": "1 day",
    "start_date": "20230101",      # YYYYMMDD
    "end_date": "20240101",        # YYYYMMDD
    "sec_type": "STK",
    "exchange": "SMART",
    "currency": "USD"
}

# Response (JSON):
{
    "status": "accepted",
    "message": "Download started for 3 symbols"
}
# OR (if download already in progress):
{
    "status": "rejected",
    "message": "Download already in progress"
}
# OR (if cooldown active):
{
    "status": "rejected",
    "message": "Please wait before submitting another download"
}
```

#### Route: `GET /api/download/progress` (SSE)

```
event: progress
data: {"event_type": "chunk_complete", "symbol": "AAPL", "percentage": 33.3, "bars_downloaded": 252, "eta_seconds": 44.0}

event: progress
data: {"event_type": "symbol_complete", "symbol": "AAPL", "symbols_completed": 1, "symbols_total": 3, "status": "in_progress"}

event: progress
data: {"event_type": "batch_complete", "symbol": "", "symbols_completed": 3, "symbols_total": 3, "status": "complete", "percentage": 100.0}
```

#### Dashboard Integration Contract:
- Download runs in `asyncio.to_thread(service.run_batch, ...)` to avoid blocking FastAPI
- Single concurrent download enforced by a module-level `asyncio.Lock`
- 5-second cooldown between submissions tracked by last-submission timestamp
- SSE endpoint pushes `ProgressEvent` JSON to connected clients

---

## Data Models

### `ProgressEvent` (Pydantic)

```python
class ProgressEvent(BaseModel):
    model_config = {"strict": True}

    event_type: str        # "chunk_complete" | "symbol_complete" | "batch_complete" | "error"
    symbol: str
    symbols_completed: int = 0
    symbols_total: int = 0
    bars_downloaded: int = 0
    percentage: float = Field(ge=0.0, le=100.0, default=0.0)
    eta_seconds: float | None = None
    error_message: str | None = None
    status: str = "in_progress"  # "in_progress" | "complete" | "failed"
```

### `DownloadRequest` (Pydantic — for dashboard form validation, Phase 6.2)

```python
class DownloadRequest(BaseModel):
    """Validates dashboard download form submission. Deferred to Phase 6.2."""
    model_config = {"strict": True}

    symbols: str = Field(min_length=1)
    bar_size: str = Field(default="1 day")
    start_date: str = Field(pattern=r"^\d{8}$")
    end_date: str = Field(pattern=r"^\d{8}$")
    sec_type: str = Field(default="STK")
    exchange: str = Field(default="SMART")
    currency: str = Field(default="USD", pattern=r"^[A-Z]{3}$")
```

### `ResolverResult` (Plain class — not Pydantic, internal use)

```python
class ResolverResult:
    data: pd.DataFrame | None   # The resolved DataFrame (or None)
    status: str                 # "full" | "partial_local_only" | "downloaded" | "not_found"
    message: str                # Human-readable description
```

---

## Thread Boundary Compliance

| Check | Status | Justification |
|-------|--------|---------------|
| Janus Inbound / Direct Outbound | **N/A** | This feature uses the synchronous `ResearchClient` (blocking `EClient` pattern). No asyncio event loop, no janus queue. The `ResearchClient` runs `EClient.run()` on its own daemon thread and blocks the calling thread via `queue.Queue.get()`. |
| No shared mutable state across threads | **PASS** | `StandaloneDownloadService.run_batch()` is fully synchronous and single-threaded. When called from the dashboard (Phase 6.2), it will be wrapped in `asyncio.to_thread()` with its own isolated state. |
| `RequestIdDispenser.threading.Lock` | **PASS (acknowledged exception)** | Per spec_phase_issues.md #13: `threading.Lock` is acceptable for atomic counter protection. The dispenser is shared but the lock protects only the ID allocation — not application state. |
| Dashboard non-blocking (NFR-5) | **PASS (deferred)** | Phase 6.2 will use `asyncio.to_thread(service.run_batch, ...)` to avoid blocking the FastAPI event loop. |

---

## Error Handling

| Error Condition | Classification | Source | Recovery Action |
|----------------|---------------|--------|----------------|
| Download attempted during market hours | Domain error | `check_market_hours()` | Raise `MarketHoursError`; log WARNING; no TWS connection attempted |
| Batch exceeds 100 symbols | Validation error | `StandaloneDownloadService.run_batch()` | Raise `ValueError` with descriptive message; no TWS connection |
| Empty symbol list | Soft warning | `StandaloneDownloadService.run_batch()` | Return empty `BatchResult`; log WARNING (CLI/dashboard) or INFO (programmatic) |
| Symbol token fails validation (empty, unsafe chars) | Validation error | `validate_symbols()` | Raise `ValueError` listing offending tokens; reject entire batch |
| Invalid bar_size | Validation error | CLI arg parsing | Exit code 1; log ERROR with valid options |
| start_date >= end_date | Validation error | CLI arg parsing | Exit code 1; log ERROR with descriptive message |
| Invalid date format (not YYYYMMDD) | Validation error | CLI arg parsing | Exit code 1; log ERROR |
| TWS not running / connection timeout | Fatal (per-batch) | `ResearchClient.__enter__()` | Raise `IBKRConnectionError`; log ERROR; clean exit |
| Error 354 (subscription missing) | Fatal (per-symbol) | `HistoricalDownloader._execute_chunk()` | Skip symbol; continue batch; report in result |
| Error 162/321 (pacing/server) | Transient | `ResearchClient` retry exhaustion | Record gap; continue to next chunk |
| Error 366 (no data) | Informational | `ResearchClient` returns `[]` | Record gap; continue |
| Network drop mid-download | Fatal (per-symbol) | `IBKRConnectionError` | Record gap; report failure; continue batch |
| TWS connection timeout in resolver | Mode-dependent | `DownloadIfMissingResolver.resolve()` | `download_if_missing`: fall back to local data with `partial_local_only` status. `force_download`: raise `IBKRConnectionError` |
| Pydantic ValidationError on ContractSpec | Validation error | Model construction | Reject entire batch with descriptive error |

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
- [x] asyncio for concurrency — N/A for this feature (synchronous CLI); dashboard integration (deferred) uses `asyncio.to_thread()`
- [x] Single-process architecture (no microservices, no service mesh)
- [x] Direct Python imports for module communication (no RPC, no gRPC, no REST between internal modules)
- [x] File-based logging (no ELK stack, no Datadog, no external log aggregation)
- [x] Telegram for notifications — N/A for this feature (no alerting)
- [x] Headless-capable (no GUI dependencies, no interactive prompts in production)

### Complexity Budget
- [x] No abstract factory patterns unless 3+ concrete implementations exist TODAY
- [x] No plugin discovery mechanisms unless 3+ plugins exist TODAY
- [x] No generic middleware chains — explicit, named function calls only
- [x] No event bus abstractions — direct method calls only
- [x] No ORM layers — raw SQLite with explicit SQL statements (via MetadataIndex)
- [x] No multi-broker abstractions — ibapi is the sole broker interface

---

## MTF/Risk/Data Guardrails Checklist

### Timeline & Data Integrity Verification

| Check | Status | Justification |
|-------|--------|---------------|
| ☐ Closed Bars Only | **N/A** | This feature downloads historical data to storage. No strategy receives bars. |
| ☐ 1-Minute Atomic Baseline | **N/A** | No live aggregation. Downloads use IBKR's native `barSizeSetting`. |
| ☐ UTC Normalization | **PASS** | All timestamps from `ResearchClient` are normalized to UTC at ingestion (per Feature 2.2 design). `HistoricalDownloader._build_dataframe()` explicitly sets `utc=True`. |
| ☐ Contiguous Index | **N/A** | Contiguity is a concern for live-fed strategy DataFrames. Downloaded Parquet files contain whatever IBKR returns; gaps are recorded in `download_gaps` table. |
| ☐ Parquet Filename Metadata | **PASS** | `ParquetStore.write()` already generates `{symbol}_{barsize}_{start}_{end}.parquet` with auto-rename on append. No change needed. |
| ☐ Cross-Timeframe Verification | **N/A** | No MTF aggregation in this feature. |
| ☐ Staleness Guard | **N/A** | No live streaming data. Offline download only. |

### Risk & Execution Safety Verification

| Check | Status | Justification |
|-------|--------|---------------|
| ☐ Janus Inbound / Direct Outbound | **N/A** | Uses synchronous `ResearchClient`, not the async live gateway. |
| ☐ 3-Policy Order Lifecycle | **N/A** | No orders submitted. |
| ☐ GTC Bracket Children | **N/A** | No orders. |
| ☐ 10-Gate Risk Matrix | **N/A** | No orders, no risk gates activated. |
| ☐ Signal Freshness Windows | **N/A** | No signals generated. |
| ☐ No-Fly Zone (Close) | **N/A** | No trading activity. Market hours enforcement is a separate concern — blocks downloads during RTH to prevent client_id conflicts. |
| ☐ Daily Strategy Wake | **N/A** | No strategies activated. |
| ☐ Write-Ahead Order Audit | **N/A** | No orders. |
| ☐ PermId Tracking | **N/A** | No orders. |
| ☐ Decimal Money Path | **N/A** | No monetary calculations. Historical OHLCV uses float64 (indicator/data layer, per tech.md §1). |

---

## Market Hours Enforcement Mechanics

### Two-Condition Gate Algorithm (with Auto-Reconciliation)

The download safety gate operates in three steps:

**Step 0 — Dirty flag check:**
- If `session_state.session_dirty = 1` in `live_state.sqlite`: attempt auto-reconciliation
  - Connect to TWS via `ResearchClient`, call `reqPositions()` to get actual positions
  - Update `strategy_positions` in `live_state.sqlite` to match TWS reality
  - Set `session_dirty = 0` (flag cleared)
  - If TWS is unreachable: raise `MarketHoursError` (cannot verify position state)

**Step 1 — Condition A (Market Closed):**
- Current US/Eastern time is outside [09:30, 16:00) on Mon–Fri, or it is a weekend

**Step 2 — Condition B (No Live Positions):**
- `strategy_positions` table has zero rows with `ABS(quantity) > 0`

**Decision:** If **either** A **or** B is satisfied → permit download. If **both** are False → raise `MarketHoursError`.

```python
def check_download_safety(live_state_db_path: Path, *, now: datetime | None = None) -> None:
    """
    Logic:
    1. Convert current UTC time to US/Eastern.
    2. Condition A: weekday() > 4 (weekend) OR time outside [09:30, 16:00)
    3. Condition B: live_state.sqlite does not exist OR strategy_positions has
       no rows with abs(quantity) > 0
    4. If A OR B: return (permitted)
    5. If not A AND not B: raise MarketHoursError
    """
    ...
```

### Position Check SQL

```sql
SELECT COUNT(*) FROM strategy_positions WHERE ABS(quantity) > 0;
```

- If result > 0: live positions exist → Condition B is False
- If result == 0 OR DB does not exist: no live positions → Condition B is True

### Key Properties

- `zoneinfo.ZoneInfo("US/Eastern")` handles EDT/EST transitions automatically
- Weekend check: `weekday() > 4` (Saturday=5, Sunday=6)
- Market boundary: `[09:30, 16:00)` — 09:30:00 is within market hours, 16:00:00 is not
- DB inaccessible → treated as no positions (fail-open, log WARNING)
- Optional `now` parameter enables deterministic unit testing

---

## Batch Size Enforcement

- Maximum: 100 symbols per `run_batch()` call
- Checked BEFORE market hours check (fail-fast on trivially invalid requests)
- Raises `ValueError` with message: `"Batch size {N} exceeds maximum of 100 symbols"`

---

## Symbol Sanitization Flow

```
Input: "  AAPL , MSFT,  ,GOOG  , A/B "
                    │
                    ▼
Step 1: Split on comma → ["  AAPL ", " MSFT", "  ", "GOOG  ", " A/B "]
                    │
                    ▼
Step 2: Strip whitespace → ["AAPL", "MSFT", "", "GOOG", "A/B"]
                    │
                    ▼
Step 3: Reject empty strings → Error: "Empty symbol token at position 3"
        (If no empties, continue)
                    │
                    ▼
Step 4: Validate each token via _UNSAFE_PATTERN regex from models.py
        → "A/B" fails: contains "/" (filesystem-unsafe character)
        → Error: "Symbol 'A/B' contains unsafe characters"
                    │
                    ▼
Step 5: Validate length (1-10 chars per EquitySpec constraint)
                    │
                    ▼
Output: ["AAPL", "MSFT", "GOOG"] (validated, ready for ContractSpec construction)
```

The entire batch is rejected if ANY symbol fails validation. This prevents partial downloads that would leave the operator uncertain about what succeeded.

---

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system — essentially, a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*

### Property 1: Market hours enforcement correctness

*For any* datetime that falls within [09:30:00, 16:00:00) US/Eastern on a Monday–Friday, `check_market_hours()` SHALL raise `MarketHoursError`. *For any* datetime on a Saturday or Sunday (regardless of time), or on a weekday outside that window, `check_market_hours()` SHALL NOT raise.

**Validates: Requirements 11.1, 11.2, 11.4**

### Property 2: Symbol validation rejects all invalid tokens

*For any* comma-separated input string where at least one token (after stripping whitespace) is empty, contains filesystem-unsafe characters (`/\\<>:"|?*\x00`), or exceeds 10 characters, `validate_symbols()` SHALL raise a `ValueError` and the offending token(s) SHALL be identified in the error message.

**Validates: Requirements 4.2, 2.6**

### Property 3: Batch size enforcement

*For any* list of contract specs with length greater than 100, `run_batch()` SHALL raise a `ValueError` without establishing a TWS connection.

**Validates: Requirements 4.3**

### Property 4: Guaranteed disconnect on all exit paths

*For any* batch input (valid or invalid specs, causing success or errors), after `run_batch()` returns (normally or via exception), the `ResearchClient` SHALL have been disconnected exactly once if it was connected.

**Validates: Requirements 1.4**

### Property 5: Result count equals input count

*For any* valid batch of N contract specs passed to `run_batch()`, the returned `BatchResult.results` list SHALL have exactly N entries, and `BatchResult.total_contracts` SHALL equal N.

**Validates: Requirements 4.4, 4.5**

### Property 6: Per-symbol failure isolation

*For any* batch where a subset of symbols are configured to fail (connection error, error 354, server error), the results for non-failing symbols SHALL have `status != "failed"` (they proceed independently).

**Validates: Requirements 4.4**

### Property 7: Full local coverage skips TWS

*For any* `(symbol, bar_size, start_date, end_date)` request where `ParquetStore.get_existing_range()` returns a range that fully contains `[start_date, end_date]`, `DownloadIfMissingResolver.resolve()` in `"download_if_missing"` mode SHALL return local data without invoking `StandaloneDownloadService.run_batch()`.

**Validates: Requirements 5.2**

### Property 8: Partial coverage downloads only gaps

*For any* `(symbol, bar_size, start_date, end_date)` request where local data covers `[local_start, local_end]` with `local_start <= start_date` and `local_end < end_date`, the resolver SHALL request a download only for the range `(local_end, end_date]` — not the full `[start_date, end_date]`.

**Validates: Requirements 5.3**

### Property 9: Date validation rejects start >= end

*For any* pair of dates where `start_date >= end_date`, the CLI argument validation SHALL reject the input with a descriptive error and exit code 1.

**Validates: Requirements 2.8**

### Property 10: Bar-size validation rejects unknown values

*For any* string that is NOT a member of `VALID_BAR_SIZES`, the CLI argument validation SHALL reject it with a descriptive error listing valid options.

**Validates: Requirements 2.7**

### Property 11: Progress percentage is monotonically non-decreasing

*For any* sequence of `ProgressEvent` emissions during a batch download, the `percentage` field SHALL be monotonically non-decreasing across successive events within the same batch.

**Validates: Requirements 6.1, 6.4**

---

## Testing Strategy

### Property-Based Testing Configuration

- **Library**: [Hypothesis](https://hypothesis.readthedocs.io/) (Python)
- **Minimum iterations**: 100 per property test
- **Tag format**: `# Feature: data-download-standalone, Property {N}: {title}`

### Unit Tests (Example-Based)

| Test | Target | Verification |
|------|--------|-------------|
| CLI parses valid download args | `_build_parser()` | Verify namespace has correct attributes |
| CLI rejects missing --symbols | `_build_parser()` | SystemExit raised |
| CLI dispatches to download service | `_cmd_download()` | Mock service called with correct args |
| Empty batch returns immediately | `StandaloneDownloadService.run_batch()` | Empty BatchResult, no TWS connection |
| Connection timeout propagates | `StandaloneDownloadService.run_batch()` | IBKRConnectionError raised |
| Resolver local_only mode never connects | `DownloadIfMissingResolver.resolve()` | Service not called |
| Resolver force_download raises on failure | `DownloadIfMissingResolver.resolve()` | IBKRConnectionError raised |
| Progress ETA calculation | `ProgressReporter._compute_eta()` | Known timing inputs → expected ETA |
| Weekend at any hour passes market check | `check_market_hours()` | No exception for Saturday 12:00 ET |
| Weekday 09:29:59 ET passes | `check_market_hours()` | No exception |
| Weekday 16:00:00 ET passes | `check_market_hours()` | No exception (boundary is exclusive) |
| DST transition date correct | `check_market_hours()` | March/November edge cases |

### Property Tests (Universal)

| Property | Generator Strategy |
|----------|--------------------|
| P1: Market hours | Random datetimes (2020–2030), classify by weekday + time |
| P2: Symbol validation | Random strings with injected unsafe chars, empties, long strings |
| P3: Batch size | Random lists of length 101–500 |
| P4: Guaranteed disconnect | Random batches with mock failures injected |
| P5: Result count | Random valid batches of length 1–100 |
| P6: Failure isolation | Random batches with random failure injection pattern |
| P7: Full coverage skip | Random date ranges with full-coverage local mock |
| P8: Partial coverage gaps | Random date ranges with partial-overlap local data |
| P9: Date validation | Random date pairs where start >= end |
| P10: Bar-size validation | Random non-VALID_BAR_SIZES strings |
| P11: Progress monotonic | Random sequences of chunk completion events |

### Integration Tests

| Test | Scope | Marker |
|------|-------|--------|
| Full CLI → Service → MockTWS pipeline | End-to-end with mocked ResearchClient | `@pytest.mark.integration` |
| ResearchClient connect/disconnect lifecycle | Real connection (rare) | `@pytest.mark.live_connection` |
| Parquet round-trip via resolver | Store → Resolve → Verify | `@pytest.mark.integration` |

---

## Sequence Diagrams

### CLI Download Flow

```mermaid
sequenceDiagram
    participant Op as Operator
    participant CLI as research.py
    participant Svc as StandaloneDownloadService
    participant MH as check_market_hours()
    participant RC as ResearchClient
    participant DL as HistoricalDownloader
    participant PS as ParquetStore
    participant MI as MetadataIndex

    Op->>CLI: python research.py download --symbols AAPL,MSFT --start 20230101 --bar-size "1 day"
    CLI->>CLI: Parse args, validate dates, validate bar_size
    CLI->>CLI: load_and_validate_config()
    CLI->>Svc: validate_symbols("AAPL,MSFT")
    Svc-->>CLI: ["AAPL", "MSFT"]
    CLI->>Svc: run_batch(specs, bar_size, start, end)
    Svc->>Svc: Check batch size ≤ 100
    Svc->>MH: check_market_hours()
    MH-->>Svc: (no exception — outside RTH)
    Svc->>RC: __enter__() [connect to TWS]
    RC-->>Svc: Connected
    Svc->>DL: download_batch(specs, progress_callback)
    DL->>DL: download(AAPL, ...) [chunked with 11s pacing]
    DL->>PS: write(df, "AAPL", "STK", "1 day")
    DL->>MI: update_last_downloaded(...)
    DL->>DL: download(MSFT, ...) [chunked with 11s pacing]
    DL->>PS: write(df, "MSFT", "STK", "1 day")
    DL->>MI: update_last_downloaded(...)
    DL-->>Svc: BatchResult
    Svc->>RC: __exit__() [disconnect from TWS]
    Svc-->>CLI: BatchResult
    CLI->>CLI: Log summary, exit(0)
```

### Download-If-Missing Resolver Flow

```mermaid
sequenceDiagram
    participant BT as Backtest Pipeline
    participant Res as DownloadIfMissingResolver
    participant PS as ParquetStore
    participant Svc as StandaloneDownloadService

    BT->>Res: resolve(spec, "1 day", 2023-01-01, 2024-01-01, mode="download_if_missing")
    Res->>PS: get_existing_range("AAPL", "STK", "1 day")
    PS-->>Res: (2023-01-01, 2023-09-30) [partial coverage]
    Res->>Res: Calculate gap: 2023-10-01 → 2024-01-01
    Res->>Svc: run_batch([AAPL_spec], "1 day", 2023-10-01, 2024-01-01)
    Svc-->>Res: BatchResult (success)
    Res->>PS: read("AAPL", "STK", "1 day")
    PS-->>Res: Full DataFrame (2023-01-01 → 2024-01-01)
    Res-->>BT: ResolverResult(data=df, status="downloaded")
```

---

## Configuration Schema

No new `config.yaml` keys are required. This feature uses exclusively existing configuration:

| Key | Type | Used For |
|-----|------|----------|
| `ibkr.host` | `str` | TWS connection host |
| `ibkr.port` | `int` | TWS connection port |
| `ibkr.client_id_paper` | `int` | Client ID for download connections |
| `storage.historical_data_path` | `str` | Root directory for Parquet files |

The `metadata.sqlite` database path is derived as `{storage.historical_data_path}/metadata.sqlite` (established by Feature 2.2).

---

## Dependency Changes

No new external dependencies required. All libraries used are already in the project:
- `argparse` (stdlib)
- `zoneinfo` (stdlib, Python 3.9+)
- `pathlib` (stdlib)
- `pydantic` (existing)
- `logging` (stdlib)

---

## Summary of Deferred Items

| Item | Deferred To | Interface Documented |
|------|-------------|---------------------|
| Dashboard Download Panel | Phase 6.2 | Yes — routes, SSE contract, concurrency model |
| Scheduled/cron downloads | Future iteration | No — requirement explicitly defers |
| Concurrent connection coexistence | Future iteration | No — downloads assume off-market hours |
| Market holiday calendar | Future iteration | No — weekday window always applies |
| `DownloadRequest` Pydantic model implementation | Phase 6.2 | Schema documented above |
| CLI OPT/FUT download support | Fast follow-up | `--sec-type OPT/FUT` accepted at parse time but raises "Not yet implemented" in this release. The service layer already handles OPT/FUT — only CLI arg wiring (--strike, --right, --last-trade-date, --multiplier) is missing. |
