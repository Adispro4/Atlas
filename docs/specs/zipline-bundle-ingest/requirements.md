# Requirements Document — Zipline Bundle Ingest (Feature 3.2)

## Steering Documentation Map

| Steering File | Relevance | Key Constraints Referenced |
|---|---|---|
| spec_generation_framework.md | PRIMARY | §7 Backtesting Pipeline (single Parquet source, no Docker, file location locked), §9 Build Order |
| spec_phase_issues.md | PRIMARY | Issue #10 (Zipline Python 3.12+ compatibility — DIRECT BLOCKER) |
| product_requirements.md | PRIMARY | BF-01 (Zipline bundle ingest from Parquet), BF-02 (Bundle refresh on new data) |
| architecture.md | PRIMARY | Module placement (`src/backtest/zipline_bundle_ingest.py`), cross-contamination rules, entry point isolation (`research.py` ONLY) |
| data_pipeline.md | SECONDARY | Canonical DataFrame schema (OHLCV float64, UTC DatetimeIndex), Parquet filename metadata |
| tech_constraints.md | SECONDARY | Dependency management (uv with locked hashes), cross-platform pathlib, deferred imports |
| position_sizing_evaluation.md | SECONDARY | Strategy Registry DB extensions (downstream consumer) |
| contracts.md | NOT APPLICABLE | Strategy interface not exercised by this feature |
| execution_live.md | NOT APPLICABLE | Live execution path not touched |

## Spec Phase Issues Cross-Reference

| Issue # | Relevance | Resolution |
|---|---|---|
| #10 | **DIRECT BLOCKER** | This spec includes an installation verification requirement as the FIRST acceptance criterion. If `zipline-reloaded` cannot install cleanly on Python 3.12+, the spec defines a fallback path: skip Zipline bundle creation entirely and route portfolio simulation through vectorbt-only (Feature 3.3 must then adapt). The verification step produces a machine-readable artifact (`zipline_compat_check.json`) recording the outcome. |
| #1–#9, #11–#19 | NOT APPLICABLE | These issues concern live execution, capital allocation, rate limiting, state persistence, and other domains that do not intersect with offline bundle compilation. |

## Introduction

This feature creates `src/backtest/zipline_bundle_ingest.py` — a module that reads OHLCV data from the existing ParquetStore and registers it as Zipline-compatible bundles (daily + minute resolution, per security type) for use by the downstream Zipline Portfolio Engine (Feature 3.3). The module runs exclusively via `research.py` and never touches the live execution path.

## Glossary

- **Bundle_Ingest_Module**: The `ZiplineBundleIngest` class in `src/backtest/zipline_bundle_ingest.py` responsible for reading Parquet data and writing Zipline-compatible bcolz bundles.
- **ParquetStore**: The existing `src/data/historical/parquet_store.py` class providing `read(symbol, sec_type, bar_size) → pd.DataFrame | None`.
- **SystemConfig**: The Pydantic configuration model in `src/core/config.py` providing storage paths.
- **ZIPLINE_ROOT**: The project-local directory (`./data/zipline_bundles/`) where all Zipline bundle artifacts are stored. Set via environment variable override before any Zipline import.
- **BcolzDailyBarWriter**: Zipline's writer class that produces daily-resolution bcolz bundle files.
- **BcolzMinuteBarWriter**: Zipline's writer class that produces minute-resolution bcolz bundle files.
- **Bundle_Name**: A registered string identifier for a Zipline bundle. Per-security-type: `ibkr_stk`, `ibkr_opt`, `ibkr_fut`.
- **Exchange_Calendar**: A `trading_calendars` / `exchange_calendars` object providing trading sessions and minutes for a specific exchange (e.g., XNYS for NYSE, XCME for CME).
- **Clean_Slate_Rebuild**: The rebuild strategy: purge existing bundle folder, recompile entirely from ParquetStore on every refresh. No incremental appends.
- **Compatibility_Check**: A verification step that confirms `zipline-reloaded` can be imported on the current Python version, producing a pass/fail artifact.

## Requirements

### Requirement 1: Zipline Installation Compatibility Verification

**User Story:** As a researcher, I want to verify that zipline-reloaded is installable and importable on Python 3.12+ before attempting bundle operations, so that I receive a clear error path rather than cryptic import failures.

#### Acceptance Criteria

1. WHEN the Bundle_Ingest_Module is first invoked, THE Bundle_Ingest_Module SHALL attempt a deferred import of `zipline.data.bundles` and `zipline.data.bcolz_daily_bars`.
2. IF the deferred import raises `ImportError` or `ModuleNotFoundError`, THEN THE Bundle_Ingest_Module SHALL log a CRITICAL message with `[SYSTEM.DATA]` domain tag identifying the missing package and Python version, and raise a `ZiplineCompatibilityError`.
3. THE Bundle_Ingest_Module SHALL produce a `zipline_compat_check.json` artifact in the ZIPLINE_ROOT directory recording: Python version, zipline-reloaded version (or `null` on failure), timestamp, and pass/fail status.
4. IF compatibility check fails, THEN THE Bundle_Ingest_Module SHALL NOT attempt any bundle write operations.
5. THE Bundle_Ingest_Module SHALL ensure the ZIPLINE_ROOT directory exists (per Requirement 2) before writing the compatibility check artifact.

### Requirement 2: ZIPLINE_ROOT Path Configuration

**User Story:** As a researcher, I want Zipline bundles stored in a project-local directory controlled by SystemConfig, so that bundle artifacts do not pollute the user home directory and remain portable across machines.

#### Acceptance Criteria

1. THE Bundle_Ingest_Module SHALL resolve ZIPLINE_ROOT to `{project_root}/data/zipline_bundles/` using `pathlib.Path`.
2. THE Bundle_Ingest_Module SHALL set the `ZIPLINE_ROOT` environment variable to the resolved absolute path BEFORE any Zipline module is imported.
3. THE Bundle_Ingest_Module SHALL create the ZIPLINE_ROOT directory (including parents) if it does not exist.
4. THE Bundle_Ingest_Module SHALL use `pathlib.Path` for all path construction with no OS-specific string concatenation.
5. THE Bundle_Ingest_Module SHALL set `ZIPLINE_ROOT` via `os.environ` as a one-time process-scoped side-effect, documented in the module-level docstring. The env var MUST be set exactly once per process invocation, before any Zipline import.

### Requirement 3: Per-Security-Type Bundle Registration

**User Story:** As a researcher, I want separate registered bundles per asset class with appropriate exchange calendars, so that Zipline can correctly model trading sessions for different instruments.

#### Acceptance Criteria

1. THE Bundle_Ingest_Module SHALL register three distinct bundle names with Zipline's bundle registry: `ibkr_stk` (equities), `ibkr_opt` (options), `ibkr_fut` (futures).
2. THE Bundle_Ingest_Module SHALL map bundle names to exchange calendars: `ibkr_stk` → `"XNYS"`, `ibkr_opt` → `"XNYS"`, `ibkr_fut` → `"XCME"`.
3. THE Bundle_Ingest_Module SHALL use a hardcoded mapping dictionary for calendar assignment with no plugin or registry pattern.
4. WHEN a bundle is ingested, THE Bundle_Ingest_Module SHALL pass the corresponding exchange calendar to the Zipline writer.

### Requirement 4: Daily Bundle Compilation from ParquetStore

**User Story:** As a researcher, I want daily OHLCV data compiled into Zipline's bcolz daily bar format, so that the Zipline Portfolio Engine can run daily-resolution backtests.

#### Acceptance Criteria

1. WHEN daily bundle ingest is triggered for a security type, THE Bundle_Ingest_Module SHALL read all available symbols from ParquetStore for that security type with bar_size `"1 day"`.
2. THE Bundle_Ingest_Module SHALL transform each DataFrame's UTC DatetimeIndex and OHLCV columns into the format expected by `BcolzDailyBarWriter`.
3. THE Bundle_Ingest_Module SHALL write the daily data using Zipline's `BcolzDailyBarWriter` API with the correct exchange calendar and session boundaries.
4. IF ParquetStore returns `None` for a symbol (no data available), THEN THE Bundle_Ingest_Module SHALL skip that symbol and log a WARNING with `[SYSTEM.DATA]` domain tag.
5. THE Bundle_Ingest_Module SHALL assign unique integer SIDs (Security Identifiers) to each symbol within a bundle, maintaining a stable SID mapping across rebuilds via a deterministic assignment scheme.
6. THE Bundle_Ingest_Module SHALL validate each symbol string against the project's established filesystem safety pattern (1-10 characters, no path separators, no null bytes, no OS-reserved characters) before passing it to Zipline's writer or using it in path construction. Symbols failing validation SHALL be skipped with an ERROR log.
7. IF `ParquetStore.read()` raises an exception (e.g., `OSError`, `pyarrow.ArrowInvalid`) for any symbol, THEN THE Bundle_Ingest_Module SHALL abort the current bundle rebuild entirely and raise `BundleIngestError` — partial bundles are not acceptable under the clean-slate rebuild strategy.
8. IF ALL symbols for a security type return `None` from ParquetStore (zero available data), THEN THE Bundle_Ingest_Module SHALL raise a `BundleIngestError` rather than creating an empty bundle.

### Requirement 5: Minute Bundle Compilation from ParquetStore

**User Story:** As a researcher, I want intraday OHLCV data compiled into Zipline's bcolz minute bar format, so that the Zipline Portfolio Engine can run intraday-resolution backtests.

#### Acceptance Criteria

1. WHEN minute bundle ingest is triggered for a security type, THE Bundle_Ingest_Module SHALL read all available symbols from ParquetStore for that security type with the configured base bar interval (default: `"5 mins"`).
2. THE Bundle_Ingest_Module SHALL transform each DataFrame's UTC DatetimeIndex and OHLCV columns into the format expected by `BcolzMinuteBarWriter`.
3. THE Bundle_Ingest_Module SHALL write the minute data using Zipline's `BcolzMinuteBarWriter` API with the correct exchange calendar and minute boundaries.
4. IF ParquetStore returns `None` for a symbol (no data available), THEN THE Bundle_Ingest_Module SHALL skip that symbol and log a WARNING with `[SYSTEM.DATA]` domain tag.
5. THE Bundle_Ingest_Module SHALL align minute data timestamps to the exchange calendar's valid trading minutes, discarding bars that fall outside calendar-defined sessions.
6. THE Bundle_Ingest_Module SHALL process minute data using a streaming per-symbol pattern: load one symbol's DataFrame at a time, write it to the minute bar writer, then release the DataFrame from memory before loading the next symbol. This bounds peak memory usage to approximately one symbol's full minute history regardless of total symbol count.
7. THE Bundle_Ingest_Module SHALL validate each symbol string against the project's established filesystem safety pattern (1-10 characters, no path separators, no null bytes, no OS-reserved characters) before passing it to Zipline's writer or using it in path construction. Symbols failing validation SHALL be skipped with an ERROR log.
8. IF `ParquetStore.read()` raises an exception (e.g., `OSError`, `pyarrow.ArrowInvalid`) for any symbol, THEN THE Bundle_Ingest_Module SHALL abort the current bundle rebuild entirely and raise `BundleIngestError` — partial bundles are not acceptable under the clean-slate rebuild strategy.
9. IF ALL symbols for a security type return `None` from ParquetStore (zero available data), THEN THE Bundle_Ingest_Module SHALL raise a `BundleIngestError` rather than creating an empty bundle.

### Requirement 6: Clean-Slate Atomic Rebuild Strategy

**User Story:** As a researcher, I want bundles fully rebuilt from scratch on every refresh rather than incrementally appended, so that data consistency is guaranteed and stale artifacts cannot corrupt backtests.

#### Acceptance Criteria

1. WHEN a bundle rebuild is initiated, THE Bundle_Ingest_Module SHALL purge the existing bundle directory for that specific bundle name before writing new data.
2. THE Bundle_Ingest_Module SHALL write bundle data to a temporary directory first, then atomically replace the target bundle directory only after the write completes successfully.
3. IF the write operation fails partway through, THEN THE Bundle_Ingest_Module SHALL preserve the previous bundle directory unchanged, log an ERROR with `[SYSTEM.DATA]` domain tag, AND raise a `BundleIngestError` exception to propagate failure to the calling CLI (ensuring a non-zero exit code).
4. THE Bundle_Ingest_Module SHALL NOT perform incremental bcolz appends under any circumstance.

### Requirement 7: Bundle Refresh on New Data

**User Story:** As a researcher, I want to refresh bundles after downloading new historical data, so that backtests always use the latest available market data.

#### Acceptance Criteria

1. WHEN `refresh()` is called on the Bundle_Ingest_Module, THE Bundle_Ingest_Module SHALL rebuild all registered bundles (all security types, both daily and minute resolutions) from the current ParquetStore contents.
2. THE Bundle_Ingest_Module SHALL log the start and completion of each bundle rebuild at INFO level with `[SYSTEM.DATA]` domain tag, including symbol count and time range covered.
3. THE Bundle_Ingest_Module SHALL support refreshing a single security type via a `sec_type` parameter to avoid unnecessary rebuilds.
4. WHEN refresh completes successfully, THE Bundle_Ingest_Module SHALL log a summary at INFO level listing: bundles rebuilt, total symbols processed, total bars written, and elapsed wall-clock time.
5. THE Bundle_Ingest_Module SHALL log per-symbol progress during rebuild operations at DEBUG level (e.g., `Processing symbol 15/47: AAPL`) to support diagnosis of long-running ingests.

### Requirement 8: Deferred Zipline Imports

**User Story:** As a system architect, I want all Zipline imports to be function-scoped (deferred), so that importing `src/backtest/` modules does not trigger Zipline's heavy import chain in contexts where it is not needed (e.g., vectorbt-only screening runs).

#### Acceptance Criteria

1. THE Bundle_Ingest_Module SHALL NOT have any module-level `import zipline` or `from zipline import ...` statements.
2. THE Bundle_Ingest_Module SHALL import Zipline dependencies inside the method bodies that require them.
3. WHEN the module file is imported (e.g., `from src.backtest.zipline_bundle_ingest import ZiplineBundleIngest`), THE import SHALL NOT trigger any Zipline code execution.

### Requirement 9: Asset Metadata and Symbol-SID Mapping

**User Story:** As a researcher, I want a stable symbol-to-SID mapping persisted alongside bundles, so that Zipline can resolve asset identifiers consistently across sessions and rebuilds.

#### Acceptance Criteria

1. THE Bundle_Ingest_Module SHALL write an asset metadata table via Zipline's `AssetDBWriter` for each bundle, mapping symbols to integer SIDs with exchange, currency, and asset type metadata.
2. THE Bundle_Ingest_Module SHALL assign SIDs using alphabetical sort order of symbols within each bundle (deterministic across identical inputs).
3. THE Bundle_Ingest_Module SHALL populate the `start_date` and `end_date` fields of each asset using the actual data range from ParquetStore for that symbol.
4. THE Bundle_Ingest_Module SHALL set the asset `exchange` field to the exchange code matching the bundle's calendar (e.g., `"XNYS"` for `ibkr_stk`).

### Requirement 10: Structured Logging and Error Reporting

**User Story:** As an operator, I want all bundle ingest operations logged with structured domain tags, so that I can diagnose failures in the research pipeline without inspecting source code.

#### Acceptance Criteria

1. THE Bundle_Ingest_Module SHALL use `logging.getLogger(__name__)` and include `domain="[SYSTEM.DATA]"` in the `extra` dict of every log call.
2. THE Bundle_Ingest_Module SHALL log at INFO level: ingest start, per-bundle completion summary (symbols, bars, elapsed time), and overall completion.
3. THE Bundle_Ingest_Module SHALL log at WARNING level: symbols skipped due to missing data, calendar alignment warnings.
4. THE Bundle_Ingest_Module SHALL log at ERROR level: write failures, filesystem errors, partial rebuild failures.
5. THE Bundle_Ingest_Module SHALL log at CRITICAL level: Zipline import failure (compatibility check failure).
6. THE Bundle_Ingest_Module SHALL NOT use `print()` statements.

### Requirement 11: Cross-Platform Path Handling

**User Story:** As a developer deploying on both Windows and Linux VPS, I want all bundle paths constructed via pathlib with no OS-specific assumptions, so that bundles work identically on both platforms.

#### Acceptance Criteria

1. THE Bundle_Ingest_Module SHALL construct all file paths using `pathlib.Path` exclusively.
2. THE Bundle_Ingest_Module SHALL NOT contain hardcoded forward-slash or backslash path separators.
3. THE Bundle_Ingest_Module SHALL resolve ZIPLINE_ROOT as an absolute path via `Path.resolve()` before passing to Zipline.
4. THE Bundle_Ingest_Module SHALL handle the case where ZIPLINE_ROOT is on a different drive letter (Windows) gracefully.

### Requirement 12: No Live Path Contamination

**User Story:** As a system architect, I want the bundle ingest module completely isolated from live execution, so that importing it in research mode can never affect the live trading process.

#### Acceptance Criteria

1. THE Bundle_Ingest_Module SHALL NOT import any module from `src/live/`.
2. THE Bundle_Ingest_Module SHALL NOT import any module from `src/dashboard/` or `src/notifications/`.
3. THE Bundle_Ingest_Module SHALL NOT establish any network connections.
4. THE Bundle_Ingest_Module SHALL operate synchronously (no asyncio, no threading beyond what Zipline internally uses).
5. THE Bundle_Ingest_Module SHALL only be invoked from the `research.py` entry point.

### Requirement 13: BundleIngestError Exception Type

**User Story:** As a system architect, I want a dedicated typed exception for bundle ingest failures, so that the calling CLI can distinguish ingest failures from other error types and report appropriate exit codes.

#### Acceptance Criteria

1. THE Bundle_Ingest_Module SHALL define a `BundleIngestError` exception class in `src/core/errors.py` (alongside existing project exceptions) for all non-recoverable ingest failures.
2. `BundleIngestError` SHALL accept a `message: str` constructor parameter and store it as an instance attribute.
3. THE Bundle_Ingest_Module SHALL raise `BundleIngestError` (not bare `Exception` or generic `RuntimeError`) for: Zipline write failures, zero-symbol bundles, ParquetStore read errors during ingest, and atomic rebuild failures.
4. THE Bundle_Ingest_Module SHALL NOT catch `BundleIngestError` internally — it MUST propagate to the calling CLI for exit code reporting.
5. `ZiplineCompatibilityError` (from Requirement 1) SHALL be a subclass of `BundleIngestError` to maintain a single exception hierarchy for this module.

### Requirement 14: Streaming Memory Management

**User Story:** As a researcher with large symbol universes, I want the bundle ingest to process any number of symbols without exhausting system memory, so that I am never artificially limited in how many instruments I can backtest.

#### Acceptance Criteria

1. THE Bundle_Ingest_Module SHALL impose no artificial limit on the number of symbols processed in a single ingest operation.
2. THE Bundle_Ingest_Module SHALL use a streaming per-symbol processing pattern for both daily and minute bundles: load one symbol's data from ParquetStore, transform and write to the Zipline writer, then release the DataFrame from memory before proceeding to the next symbol.
3. THE Bundle_Ingest_Module SHALL NOT accumulate all symbol DataFrames in memory simultaneously.
4. Peak memory usage SHALL be bounded by the size of the largest single-symbol DataFrame plus Zipline's internal writer buffers, regardless of total symbol count.
