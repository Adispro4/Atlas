# Requirements Document

## Steering Documentation Map

| Steering File | Relevance | Key Constraints Referenced |
|---------------|-----------|--------------------------|
| system_standards.md | PRIMARY | Configuration validation (§4), Pydantic boundary (§5), Logging (§6), OOP principles (§2) |
| tech.md | PRIMARY | Numeric precision (§1), import security (§3), error handling (§6) |
| structure.md | PRIMARY | Module responsibilities for src/core/ (§2), naming conventions (§9), __all__ exports (§10) |
| product.md | SECONDARY | Cross-cutting config section, CV-01/CV-02/CV-03, LG-01 through LG-08 |
| spec_generation_framework.md | SECONDARY | Build order Phase 1, anti-overengineering compliance |
| risk_management.md | NOT APPLICABLE | No risk gates in this feature |
| execution_safety.md | NOT APPLICABLE | No order execution in this feature |
| data_integrity.md | NOT APPLICABLE | No market data in this feature |
| ibkr_market_data.md | NOT APPLICABLE | No IBKR data requests in this feature |
| strategy_generation.md | NOT APPLICABLE | No strategy logic in this feature |

## Spec Phase Issues Cross-Reference

| Issue # | Title | Relevance | Resolution |
|---------|-------|-----------|------------|
| #12 | Drawdown config key — dual-layer model | RESOLVED | Both `drawdown_reference: "high_water_mark"` and `daily_drawdown_reference: "session_start"` included as separate keys in the Pydantic model per recommended resolution. |
| #15 | Dependency Injection — Application Context Pattern | RESOLVED (DEFERRED) | `AppContext` is NOT introduced in 1.1. `SystemConfig` is a frozen Pydantic model passed via constructor injection. Decision revisited if later specs reveal excessive constructor boilerplate. |
| #1 | Engine dispatch hooks | NOT APPLICABLE | No engine dispatch in this feature. |
| #2 | Capital weight binding | NOT APPLICABLE | No strategy activation in this feature. |
| #3 | Rate limiter params | NOT APPLICABLE | No gateway in this feature. |
| #4 | Strategy state table | NOT APPLICABLE | No strategy state in this feature. |
| #5 | Synthetic flag | NOT APPLICABLE | No data layer in this feature. |
| #6 | regime_context | NOT APPLICABLE | No drift analysis in this feature. |
| #7 | on_fill() boundary | NOT APPLICABLE | No execution in this feature. |
| #8 | Gap-fill ordering | NOT APPLICABLE | No reconnection in this feature. |
| #9 | Multi-strategy netting | NOT APPLICABLE | No reconciliation in this feature. |
| #10 | Zipline compatibility | NOT APPLICABLE | No backtesting in this feature. |
| #11 | _atr() helper | NOT APPLICABLE | No strategy examples in this feature. |
| #13 | Lock in ID dispensers | NOT APPLICABLE | No ID dispensers in this feature. |
| #14 | Dual timing mechanism | NOT APPLICABLE | No computation budget in this feature. |

---

## Introduction

Feature 1.1 delivers the foundational `src/core/` package — the shared infrastructure layer imported by every other module in the system. It provides configuration loading with strict Pydantic validation, structured JSON logging with dual-storage routing, a custom exception hierarchy, the `to_execution_decimal()` precision boundary utility, semantic type aliases, system-wide constants, and a public API surface via `__init__.py`.

This is the first feature in the build order (Phase 1.1) and has zero upstream dependencies.

---

## Glossary

- **SystemConfig**: The root frozen Pydantic model representing the validated contents of `config.yaml`.
- **ConfigLoader**: The function `load_and_validate_config()` responsible for YAML parsing, .env loading, and Pydantic validation.
- **StructuredJSONFormatter**: A `logging.Formatter` subclass that emits each log record as a single JSON line with domain tag metadata.
- **configure_logging**: The sole function that sets up the centralized logging network (file handler + optional stderr handler).
- **ConfigurationError**: Custom exception raised for configuration-related failures.
- **IBKRError**: Custom exception for IBKR API errors, carrying error_code and severity classification.
- **PrecisionError**: Custom exception raised when `to_execution_decimal()` encounters an unconvertible value.
- **to_execution_decimal**: The sole float→Decimal boundary conversion utility in the system.
- **Domain_Tag**: A string prefix (e.g., `[SYSTEM.CORE]`) identifying the source subsystem of a log message.
- **TickerId**: Semantic type alias for `int`, representing IBKR request/ticker identifiers.
- **OrderId**: Semantic type alias for `int`, representing IBKR order identifiers.
- **MIN_SUPPORTED_SERVER_VERSION**: System-wide constant defining the minimum TWS server version the system will connect to.

---

## Requirements

### Requirement 1: YAML Configuration Loading with Pydantic Validation

**User Story:** As a system operator, I want configuration loaded from a single YAML file and validated against a strict schema at startup, so that invalid configuration is caught before any network connections are established.

#### Acceptance Criteria

1. THE ConfigLoader SHALL parse `config.yaml` using `pyyaml` safe_load and validate the result via a Pydantic `SystemConfig` model with strict type enforcement (CV-01).
2. WHEN a `--config` CLI flag is provided, THE ConfigLoader SHALL use the specified path instead of the default `./config/config.yaml`.
3. WHEN a `CONFIG_PATH` environment variable is set and no `--config` flag is provided, THE ConfigLoader SHALL use the environment variable path.
4. IF neither `--config` nor `CONFIG_PATH` is provided, THEN THE ConfigLoader SHALL default to `./config/config.yaml` relative to the current working directory.
5. THE ConfigLoader SHALL load environment variables from a `.env` file located at the current working directory via `python-dotenv` before parsing `config.yaml`.
6. IF the `.env` file does not exist at the expected location, THEN THE ConfigLoader SHALL proceed without error and rely solely on pre-existing environment variables.
7. IF any field in `config.yaml` violates the Pydantic schema (invalid enum, negative limits, type mismatch, weights exceeding 1.0), THEN THE ConfigLoader SHALL log a `[SYSTEM.CORE] CRITICAL` error describing the validation failure and terminate the process with `sys.exit(1)` (CV-02).
8. IF the YAML file cannot be found or cannot be parsed as valid YAML, THEN THE ConfigLoader SHALL log a `[SYSTEM.CORE] CRITICAL` error identifying the file path and terminate with `sys.exit(1)`.
9. THE SystemConfig model SHALL be frozen (immutable) for the lifetime of the process after successful validation (CV-03).
10. THE SystemConfig model SHALL include both `drawdown_reference` and `daily_drawdown_reference` fields in the risk section, resolving spec_phase_issues #12.
11. THE ConfigLoader SHALL resolve `${ENV_VAR}` placeholders in string values by substituting the corresponding environment variable value.
12. IF a `${ENV_VAR}` placeholder references an environment variable that is not defined, THEN THE ConfigLoader SHALL log a `[SYSTEM.CORE] CRITICAL` error identifying the undefined variable name and terminate with `sys.exit(1)`.

### Requirement 2: Structured JSON Logging with Dual Storage

**User Story:** As a system operator, I want all system output routed through structured JSON logging with rotating file storage and optional console output, so that I have a queryable, machine-parseable audit trail.

#### Acceptance Criteria

1. THE configure_logging function SHALL be the sole setup path for the logging network — no `logging.basicConfig()` or `print()` permitted (system_standards.md §6).
2. THE configure_logging function SHALL create a `TimedRotatingFileHandler` writing to `{log_dir}/system.jsonl` with midnight rotation, UTF-8 encoding, and `backupCount` set to the `retention_days` parameter.
3. THE StructuredJSONFormatter SHALL emit each log record as a single JSON line containing: `timestamp` (ISO 8601 UTC), `level`, `domain`, `module`, `function`, `line`, `message`, and when `record.exc_info` is not None, an `exception` field with the formatted traceback string.
4. WHEN `DEV_MODE=true` is set in the environment, THE configure_logging function SHALL add a `StreamHandler` to stderr with the same JSON formatter for development visibility.
5. WHEN the configured `log_dir` does not exist, THE configure_logging function SHALL attempt to create it (including parent directories).
6. IF the `log_dir` cannot be created due to filesystem permissions, THEN THE configure_logging function SHALL raise a `ConfigurationError` with a message indicating the target path that could not be created and the underlying OS error.
7. THE configure_logging function SHALL accept parameters: `log_dir` (Path), `level` (str, one of "DEBUG", "INFO", "WARNING", "ERROR"), `max_mb` (int, range 1 to 1000), and `retention_days` (int, range 1 to 365).
8. THE logging system SHALL support domain tags via the `extra={"domain": "[SYSTEM.CORE]"}` pattern on every log call, and IF a log record does not include a `domain` key in its extra fields, THEN THE StructuredJSONFormatter SHALL default the `domain` field to `"[SYSTEM.CORE]"`.
9. WHEN configure_logging is invoked, THE configure_logging function SHALL remove all existing handlers from the root logger before attaching new handlers, ensuring idempotent configuration regardless of prior logger state.

### Requirement 3: SQLite Audit Table Initialization

**User Story:** As a system operator, I want the audit database schema created at startup, so that signal history, order fills, and risk events can be persisted from the first moment of operation.

#### Acceptance Criteria

1. THE configure_logging function SHALL accept an optional `audit_db_path` parameter (Path or None).
2. WHEN `audit_db_path` is provided, THE configure_logging function SHALL create the `signal_audit` table with columns (`id INTEGER PRIMARY KEY AUTOINCREMENT`, `timestamp TEXT NOT NULL`, `strategy_name TEXT NOT NULL`, `domain_tag TEXT NOT NULL`, `event_type TEXT NOT NULL`, `payload TEXT NOT NULL`) and indexes (`idx_signal_audit_strategy` on `strategy_name, timestamp`; `idx_signal_audit_event_type` on `event_type, timestamp`) using `CREATE TABLE IF NOT EXISTS` and `CREATE INDEX IF NOT EXISTS` for idempotent re-runs (per system_standards.md §6).
3. THE audit database SHALL use WAL journal mode and `PRAGMA synchronous = NORMAL` (SR-06).
4. WHEN `audit_db_path` is None, THE configure_logging function SHALL skip audit DB initialization and return None as the audit database connection.
5. WHEN `audit_db_path` is provided and the configure_logging function successfully initializes the audit database, THE configure_logging function SHALL return the open `sqlite3.Connection` object for injection into downstream modules.
6. IF audit database creation fails due to an invalid path or a filesystem error, THEN THE configure_logging function SHALL log a CRITICAL message with domain tag `[SYSTEM.CORE]` and terminate the process via `sys.exit(1)`.

### Requirement 4: Custom Exception Hierarchy

**User Story:** As a developer, I want a minimal, well-defined exception hierarchy for the core module, so that error handling is consistent and classifiable across the system.

#### Acceptance Criteria

1. THE errors module SHALL define `ConfigurationError` as a subclass of `Exception` for all configuration-related failures.
2. THE errors module SHALL define `IBKRError` as a subclass of `Exception` with attributes: `error_code` (int), `severity` (str — one of "fatal", "transient", "informational"), and `message` (str).
3. IF an `IBKRError` is instantiated with a `severity` value not in the set {"fatal", "transient", "informational"}, THEN THE errors module SHALL raise a `ValueError` indicating the invalid severity value and the allowed values.
4. THE errors module SHALL define `PrecisionError` as a subclass of `ValueError` for unconvertible numeric values in `to_execution_decimal()`, storing the offending `value` as an attribute accessible via `self.value`.
5. THE errors module SHALL define an `IBKR_ERROR_CLASSIFICATION` dictionary of type `dict[int, str]` (initially empty, `{}`), mapping integer error codes to severity level strings ("fatal", "transient", or "informational"), ready for population in Feature 4.1 (GW-10).
6. THE `IBKRError.__str__` method SHALL return a string in the format `"[{error_code}] ({severity}) {message}"` — for example, `"[162] (transient) Historical data pacing violation"`.
7. THE errors module SHALL expose all public names via an `__all__` list containing `ConfigurationError`, `IBKRError`, `PrecisionError`, and `IBKR_ERROR_CLASSIFICATION`.

### Requirement 5: Float-to-Decimal Precision Boundary

**User Story:** As a developer, I want a single auditable utility for converting signal-layer floats to execution-layer Decimals, so that all monetary calculations use strict decimal arithmetic without scattered conversion logic.

#### Acceptance Criteria

1. THE to_execution_decimal function SHALL accept `float | numpy.floating` and return `decimal.Decimal` via the `Decimal(str(value))` conversion path (tech.md §1).
2. IF the input value is NaN, THEN THE to_execution_decimal function SHALL raise `PrecisionError` with a message indicating the input was NaN and including the caller context.
3. IF the input value is positive or negative infinity, THEN THE to_execution_decimal function SHALL raise `PrecisionError` with a message indicating the input was infinite and including the caller context.
4. IF the input value is negative zero (`-0.0`), THEN THE to_execution_decimal function SHALL return `Decimal("0")` (normalized to positive zero).
5. IF the input value is a subnormal float, THEN THE to_execution_decimal function SHALL convert it normally via the `Decimal(str(value))` path and log a `[SYSTEM.CORE] DEBUG` message that includes the symbol "subnormal" and the original float value.
6. THE to_execution_decimal function SHALL accept an optional `quantize` parameter of type `str` representing a valid `decimal.Decimal` quantization specifier (e.g., "0.01", "1", "0.0001") to apply rounding after conversion.
7. IF `quantize` is provided and is not a valid `decimal.Decimal` string representation, THEN THE to_execution_decimal function SHALL raise `PrecisionError` with a message indicating the invalid quantize value.
8. WHEN `quantize` is provided with a valid specifier, THE to_execution_decimal function SHALL round the result using `ROUND_HALF_UP` and return the quantized `Decimal`.
9. IF the absolute difference between the original float value and the resulting Decimal exceeds a configurable epsilon threshold (default: `1e-10`), THEN THE to_execution_decimal function SHALL log a `[SYSTEM.CORE] WARNING` message that includes the original float value and the converted Decimal value.
10. THE to_execution_decimal function SHALL be the sole float→Decimal conversion point in the codebase — no scattered `Decimal(str(x))` calls elsewhere.

### Requirement 6: Shared Semantic Type Aliases

**User Story:** As a developer, I want semantic type aliases for common identifiers, so that function signatures are self-documenting and type checkers can catch misuse.

#### Acceptance Criteria

1. THE types module SHALL define `TickerId` as a `typing.TypeAlias` assignment equal to `int`.
2. THE types module SHALL define `OrderId` as a `typing.TypeAlias` assignment equal to `int`.
3. THE types module SHALL define `PermId` as a `typing.TypeAlias` assignment equal to `int`.
4. THE types module SHALL define `StrategyName` as a `typing.TypeAlias` assignment equal to `str`.
5. THE types module SHALL contain zero import statements referencing any other module under `src/`, ensuring that `src/core/config.py` and `src/core/errors.py` can import from it without circular dependencies.
6. THE types module SHALL declare an `__all__` list containing exactly the four exported aliases: `TickerId`, `OrderId`, `PermId`, and `StrategyName`.

### Requirement 7: System-Wide Constants

**User Story:** As a developer, I want system-wide constants defined in a single location, so that magic numbers are eliminated and version compatibility is enforced.

#### Acceptance Criteria

1. THE const module SHALL define `MIN_SUPPORTED_SERVER_VERSION` as a module-level constant annotated with `typing.Final[int]` and assigned a concrete integer value representing the minimum TWS server version the system supports (tech.md §5).
2. THE const module SHALL use `UPPER_SNAKE_CASE` naming for all module-level assignments annotated with `typing.Final` (structure.md §9).
3. THE const module SHALL include a docstring for `MIN_SUPPORTED_SERVER_VERSION` that states the corresponding TWS build number and the date it was verified against.
4. THE const module SHALL be located at `src/core/const.py` and SHALL NOT import from `src/live/`, `src/backtest/`, or `src/dashboard/` (structure.md §2).

### Requirement 8: Public API Exports

**User Story:** As a developer, I want a clean public API surface for `src/core/`, so that downstream modules import only stable, documented interfaces.

#### Acceptance Criteria

1. THE `src/core/__init__.py` SHALL declare an `__all__` list exporting the public API (structure.md §10).
2. THE `__all__` list SHALL be sorted in ascending ASCII order (uppercase letters before lowercase, matching Python's default `sorted()` behavior).
3. THE `__all__` list SHALL include exactly these names: `ConfigurationError`, `IBKRError`, `IBKR_ERROR_CLASSIFICATION`, `MIN_SUPPORTED_SERVER_VERSION`, `OrderId`, `PermId`, `PrecisionError`, `StrategyName`, `SystemConfig`, `TickerId`, `configure_logging`, `load_and_validate_config`, `resolve_config_path`, `to_execution_decimal`.
4. THE `__init__.py` SHALL contain only a module-level docstring, `from` import statements that make each `__all__` entry importable, and the `__all__` assignment — no function definitions, class definitions, or executable logic beyond imports.
5. WHEN Python imports `src.core`, THE runtime SHALL resolve every name listed in `__all__` without raising `ImportError` or `AttributeError`.

### Requirement 9: Configuration Immutability

**User Story:** As a system operator, I want the configuration to be immutable after validation, so that no runtime code can accidentally mutate settings during a live execution run.

#### Acceptance Criteria

1. THE SystemConfig Pydantic model SHALL use `model_config = {"frozen": True}` to prevent attribute mutation after instantiation.
2. THE SystemConfig model's nested sub-models (IBKRConfig, StorageConfig, RiskConfig, and all other section models) SHALL each declare `model_config = {"frozen": True}` to prevent mutation of nested fields.
3. IF any code attempts to assign or delete an attribute on the validated SystemConfig instance or any of its nested sub-model instances, THEN the Pydantic runtime SHALL raise a `ValidationError`.
4. THE SystemConfig model SHALL be passed to downstream modules via constructor injection — never as a mutable global.

### Requirement 10: Log Directory Creation with Fail-Fast

**User Story:** As a system operator, I want the system to create the log directory at startup if it doesn't exist, but fail immediately if the filesystem is unwritable, so that I'm alerted to permission issues before trading begins.

#### Acceptance Criteria

1. WHEN the `log_dir` path does not exist, THE configure_logging function SHALL call `Path.mkdir(parents=True, exist_ok=True)`.
2. IF `Path.mkdir()` raises `PermissionError` or `OSError`, THEN THE configure_logging function SHALL raise `ConfigurationError` with the original exception context attached via `from` chaining.
3. THE configure_logging function SHALL verify write access by attempting to create a temporary file (named `.write_test_{pid}`) in `log_dir` and immediately deleting it.
4. IF the write-access verification file cannot be created or deleted, THEN THE configure_logging function SHALL raise `ConfigurationError` indicating the directory exists but is not writable.

---

## Non-Functional Requirements

### NFR-1: Cross-Platform Compatibility

THE core module SHALL use `pathlib.Path` for all file path construction and SHALL NOT contain OS-specific path separators or platform-dependent logic (tech.md §9).

### NFR-2: Zero External State Dependencies

THE core module SHALL have no import dependencies on `src/live/`, `src/backtest/`, `src/dashboard/`, or any module outside `src/core/` (structure.md §2).

### NFR-3: Python 3.12+ Compatibility

THE core module SHALL use only Python 3.12+ language features and standard library modules, plus the declared dependencies: `pydantic`, `pyyaml`, `python-dotenv`.

### NFR-4: No Print Statements

THE core module SHALL NOT contain any `print()` calls. All output routes through the `logging` framework (system_standards.md §6).

### NFR-5: Testability via Dependency Injection

THE `load_and_validate_config()` function SHALL accept a `config_path: Path` parameter (not read from a global). THE `configure_logging()` function SHALL accept all configuration as explicit parameters. This enables unit testing without filesystem side effects.

### NFR-6: Startup Performance

THE configuration loading and validation process SHALL complete within 500ms on standard hardware, ensuring fast fail-fast behavior.
