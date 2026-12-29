# Implementation Plan: Core Configuration & Logging

## Overview

This plan implements the foundational `src/core/` package following the internal dependency graph: leaf modules first (`types.py`, `const.py`, `errors.py`), then modules with internal dependencies (`precision.py`, `config.py`, `logging.py`), and finally the public API surface (`__init__.py`). Tests are written alongside or immediately after each module to catch errors early. Property-based tests validate universal correctness guarantees from the design document.

## Tasks

- [x] 1. Project scaffolding and tooling setup
  - [x] 1.1 Create pyproject.toml with dependencies and Ruff configuration
    - Create `pyproject.toml` with project metadata, pinned dependencies (`pydantic`, `pyyaml`, `python-dotenv`, `numpy`), dev dependencies (`pytest`, `hypothesis`, `pytest-cov`), and the full Ruff configuration from tech.md §7
    - Include `[tool.pytest.ini_options]` with `testpaths = ["tests"]` and `pythonpath = ["."]`
    - **Requirement Trace**: NFR-3, NFR-2
    - **Files Modified**: `pyproject.toml`
    - **Dependencies**: None (first task)
    - **Testing Criteria**: `uv sync` or `pip install -e ".[dev]"` completes without errors
    - **Estimated Complexity**: Medium

  - [x] 1.2 Create directory structure and package markers
    - Create `src/__init__.py`, `src/core/__init__.py` (placeholder), `tests/__init__.py`, `tests/unit/__init__.py`, `tests/unit/core/__init__.py`, `tests/integration/__init__.py`, `tests/integration/core/__init__.py`, `tests/conftest.py`
    - All `__init__.py` files are empty package markers except `src/core/__init__.py` which will be populated later
    - `tests/conftest.py` provides shared fixtures: `tmp_config_dir`, `valid_config_yaml`, `tmp_log_dir`
    - **Requirement Trace**: Req 8 (public API exports), NFR-5 (testability)
    - **Files Modified**: `src/__init__.py`, `src/core/__init__.py`, `tests/__init__.py`, `tests/unit/__init__.py`, `tests/unit/core/__init__.py`, `tests/integration/__init__.py`, `tests/integration/core/__init__.py`, `tests/conftest.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `python -c "import src; import src.core"` succeeds
    - **Estimated Complexity**: Low

- [x] 2. Leaf modules with zero internal dependencies
  - [x] 2.1 Implement `src/core/types.py`
    - Define `TickerId`, `OrderId`, `PermId`, `StrategyName` as `typing.TypeAlias` assignments
    - Declare `__all__` list with exactly the four exported aliases sorted alphabetically
    - Include module docstring explaining zero-import leaf status
    - **Requirement Trace**: Req 6.1, 6.2, 6.3, 6.4, 6.5, 6.6
    - **Files Modified**: `src/core/types.py`
    - **Dependencies**: Task 1.2 must be complete
    - **Testing Criteria**: `python -c "from src.core.types import TickerId, OrderId, PermId, StrategyName"`
    - **Estimated Complexity**: Low

  - [x]* 2.2 Write unit tests for `src/core/types.py`
    - Verify all four aliases exist and resolve to correct base types
    - Verify `__all__` contains exactly the four names
    - Verify zero imports from `src/` (inspect module source)
    - **Requirement Trace**: Req 6.1–6.6
    - **Files Modified**: `tests/unit/core/test_types.py`
    - **Dependencies**: Task 2.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/core/test_types.py -v` passes 100%
    - **Estimated Complexity**: Low

  - [x] 2.3 Implement `src/core/const.py`
    - Define `MIN_SUPPORTED_SERVER_VERSION` as `typing.Final[int]` with value `176`
    - Include docstring with TWS build number and verification date
    - Declare `__all__` list
    - **Requirement Trace**: Req 7.1, 7.2, 7.3, 7.4
    - **Files Modified**: `src/core/const.py`
    - **Dependencies**: Task 1.2 must be complete
    - **Testing Criteria**: `python -c "from src.core.const import MIN_SUPPORTED_SERVER_VERSION; assert isinstance(MIN_SUPPORTED_SERVER_VERSION, int)"`
    - **Estimated Complexity**: Low

  - [x]* 2.4 Write unit tests for `src/core/const.py`
    - Verify `MIN_SUPPORTED_SERVER_VERSION` is `int` and equals `176`
    - Verify `typing.Final` annotation via `typing.get_type_hints()`
    - Verify no imports from `src/live/`, `src/backtest/`, or `src/dashboard/`
    - **Requirement Trace**: Req 7.1–7.4
    - **Files Modified**: `tests/unit/core/test_const.py`
    - **Dependencies**: Task 2.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/core/test_const.py -v` passes 100%
    - **Estimated Complexity**: Low

  - [x] 2.5 Implement `src/core/errors.py`
    - Define `ConfigurationError(Exception)`, `IBKRError(Exception)` with `error_code`, `severity`, `message` attributes and `__str__` formatting, `PrecisionError(ValueError)` with `value` attribute
    - Define `_VALID_SEVERITIES` frozenset and validation in `IBKRError.__init__`
    - Define `IBKR_ERROR_CLASSIFICATION: dict[int, str] = {}`
    - Declare `__all__` with all four public names
    - **Requirement Trace**: Req 4.1, 4.2, 4.3, 4.4, 4.5, 4.6, 4.7
    - **Files Modified**: `src/core/errors.py`
    - **Dependencies**: Task 1.2 must be complete
    - **Testing Criteria**: `python -c "from src.core.errors import ConfigurationError, IBKRError, PrecisionError, IBKR_ERROR_CLASSIFICATION"`
    - **Estimated Complexity**: Low

  - [x]* 2.6 Write unit tests for `src/core/errors.py`
    - Test `ConfigurationError` is subclass of `Exception`
    - Test `IBKRError` with valid severities: verify `error_code`, `severity`, `message` attributes and `__str__` format `"[{code}] ({severity}) {message}"`
    - Test `IBKRError` with invalid severity raises `ValueError`
    - Test `PrecisionError` is subclass of `ValueError` and stores `value` attribute
    - Test `IBKR_ERROR_CLASSIFICATION` is an empty dict
    - Test `__all__` contains exactly the four expected names
    - **Requirement Trace**: Req 4.1–4.7
    - **Files Modified**: `tests/unit/core/test_errors.py`
    - **Dependencies**: Task 2.5 must be complete
    - **Testing Criteria**: `pytest tests/unit/core/test_errors.py -v` passes 100%
    - **Estimated Complexity**: Low

- [x] 3. Checkpoint — Verify leaf modules
  - Ensure all tests pass: `pytest tests/unit/core/test_types.py tests/unit/core/test_const.py tests/unit/core/test_errors.py -v`
  - Ask the user if questions arise.

- [x] 4. Precision module (depends on errors.py)
  - [x] 4.1 Implement `src/core/precision.py`
    - Implement `to_execution_decimal()` accepting `float | np.floating` with optional `quantize` and `epsilon` parameters
    - Handle edge cases: NaN → `PrecisionError`, Inf → `PrecisionError`, -0.0 → `Decimal("0")`, subnormal → DEBUG log
    - Core conversion via `Decimal(str(value))` path
    - Precision loss warning when `|float - Decimal| > epsilon`
    - Quantization via `ROUND_HALF_UP` with invalid quantize → `PrecisionError`
    - Declare `__all__` with `to_execution_decimal`
    - **Requirement Trace**: Req 5.1, 5.2, 5.3, 5.4, 5.5, 5.6, 5.7, 5.8, 5.9, 5.10
    - **Files Modified**: `src/core/precision.py`
    - **Dependencies**: Task 2.5 must be complete (imports `PrecisionError`)
    - **Testing Criteria**: `python -c "from src.core.precision import to_execution_decimal; from decimal import Decimal; assert to_execution_decimal(3.14) == Decimal('3.14')"`
    - **Estimated Complexity**: Medium

  - [x]* 4.2 Write unit tests for `src/core/precision.py`
    - Test normal float conversion: `3.14` → `Decimal("3.14")`
    - Test numpy float64 conversion: `np.float64(2.5)` → `Decimal("2.5")`
    - Test numpy float32 conversion: `np.float32(1.5)` → `Decimal("1.5")` (verifies `isinstance(value, np.floating)` works across scalar types)
    - Test NaN raises `PrecisionError` with `value!r` in message
    - Test positive/negative infinity raises `PrecisionError` with `value!r` in message
    - Test negative zero returns `Decimal("0")`
    - Test subnormal float converts correctly and logs DEBUG with "subnormal" in message
    - Test valid quantize: `to_execution_decimal(3.14159, quantize="0.01")` → `Decimal("3.14")`
    - Test invalid quantize raises `PrecisionError`
    - Test precision loss warning logged when delta > epsilon
    - **Requirement Trace**: Req 5.1–5.9
    - **Files Modified**: `tests/unit/core/test_precision.py`
    - **Dependencies**: Task 4.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/core/test_precision.py -v` passes 100%
    - **Estimated Complexity**: Medium

  - [x]* 4.3 Write property test for to_execution_decimal conversion correctness
    - **Property 7: to_execution_decimal conversion correctness**
    - For any finite, non-NaN, non-infinite float value, verify `to_execution_decimal(v)` equals `Decimal(str(v))` (with -0.0 normalized)
    - For any valid quantize specifier, verify result has correct decimal places with ROUND_HALF_UP
    - **Validates: Requirements 5.1, 5.4, 5.6, 5.8**
    - **Files Modified**: `tests/unit/core/test_properties.py`
    - **Dependencies**: Task 4.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/core/test_properties.py::test_property_7 -v` passes
    - **Estimated Complexity**: Medium

- [x] 5. Configuration module (depends on errors.py)
  - [x] 5.1 Implement Pydantic sub-models in `src/core/config.py`
    - Implement all frozen sub-models: `IBKRConfig`, `StorageConfig`, `RiskConfig`, `CapitalConfig`, `TransactionCostConfig`, `BacktestConfig`, `LLMConfig`, `StrategyConfig`, `DriftConfig`, `LoggingConfig`, `NotificationsConfig`, `ShutdownConfig`, `ExecutionConfig`, `DataConfig`
    - Each sub-model uses `model_config = {"frozen": True}`
    - Include field validators for enums and range constraints
    - Include `CapitalConfig._validate_weights_sum` model validator
    - **Requirement Trace**: Req 1.1, 1.9, 1.10, 9.1, 9.2
    - **Files Modified**: `src/core/config.py`
    - **Dependencies**: Task 2.5 must be complete (imports `ConfigurationError`)
    - **Testing Criteria**: `python -c "from src.core.config import IBKRConfig; c = IBKRConfig(); assert c.port == 7497"`
    - **Estimated Complexity**: High

  - [x] 5.2 Implement `SystemConfig` root model, `resolve_config_path()`, and `load_and_validate_config()`
    - Implement `SystemConfig` root model composing all sub-models with `model_config = {"frozen": True}`
    - Implement `resolve_config_path(cli_path: str | None = None) -> Path` implementing the 3-tier hierarchy: `--config` CLI arg > `CONFIG_PATH` env var > `./config/config.yaml` default
    - Implement `_resolve_env_vars()` for `${ENV_VAR}` placeholder resolution (recursive over dicts, lists, and strings)
    - Implement `load_and_validate_config(config_path: Path)` with: `.env` loading via `python-dotenv`, YAML parsing, env var resolution, Pydantic validation, `sys.exit(1)` on any failure
    - Declare `__all__` with `SystemConfig`, `load_and_validate_config`, and `resolve_config_path`
    - **Requirement Trace**: Req 1.1–1.12, 9.1–9.4, NFR-5
    - **Files Modified**: `src/core/config.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: Create a minimal valid `config.yaml` in a temp dir and verify `load_and_validate_config()` returns a `SystemConfig` instance
    - **Estimated Complexity**: High

  - [x]* 5.3 Write unit tests for `src/core/config.py`
    - Test `resolve_config_path()` with explicit cli_path returns that path
    - Test `resolve_config_path()` with CONFIG_PATH env var (no cli_path) returns env var path
    - Test `resolve_config_path()` with neither cli_path nor CONFIG_PATH returns `./config/config.yaml`
    - Test `resolve_config_path()` priority: cli_path wins over CONFIG_PATH env var
    - Test valid minimal config loads successfully
    - Test missing config file triggers `sys.exit(1)`
    - Test malformed YAML triggers `sys.exit(1)`
    - Test Pydantic validation failure (e.g., `port: -1`) triggers `sys.exit(1)`
    - Test `${ENV_VAR}` resolution with defined variable in a simple string
    - Test `${ENV_VAR}` resolution in nested dict values (recursive resolution)
    - Test `${ENV_VAR}` resolution in list items (recursive resolution)
    - Test `${ENV_VAR}` resolution with undefined variable triggers `sys.exit(1)`
    - Test `.env` file loading (create temp `.env`)
    - Test missing `.env` proceeds without error
    - Test `SystemConfig` is frozen (attribute assignment raises)
    - Test nested sub-models are frozen
    - Test `strategy_weights` sum > 1.0 raises validation error
    - Test `drawdown_reference` and `daily_drawdown_reference` fields exist (spec_phase_issues #12)
    - **Requirement Trace**: Req 1.1–1.12, 9.1–9.4
    - **Files Modified**: `tests/unit/core/test_config.py`
    - **Dependencies**: Task 5.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/core/test_config.py -v` passes 100%
    - **Estimated Complexity**: High

  - [x]* 5.4 Write property tests for configuration validation
    - **Property 1: Configuration round-trip preserves data**
    - Generate valid config dicts with hypothesis strategies, write to YAML, load via `load_and_validate_config()`, verify field values match
    - **Validates: Requirements 1.1**
    - **Files Modified**: `tests/unit/core/test_properties.py`
    - **Dependencies**: Task 5.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/core/test_properties.py::test_property_1 -v` passes
    - **Estimated Complexity**: High

  - [x]* 5.5 Write property test for invalid configuration rejection
    - **Property 2: Invalid configurations are always rejected**
    - Generate config dicts with at least one invalid field (negative where positive required, out-of-enum, wrong type), verify `sys.exit(1)` is triggered
    - **Validates: Requirements 1.7**
    - **Files Modified**: `tests/unit/core/test_properties.py`
    - **Dependencies**: Task 5.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/core/test_properties.py::test_property_2 -v` passes
    - **Estimated Complexity**: Medium

  - [x]* 5.6 Write property test for frozen configuration
    - **Property 3: Frozen configuration prevents mutation**
    - For any validated `SystemConfig` instance, verify attribute assignment raises `ValidationError` on root and all nested sub-models
    - **Validates: Requirements 1.9, 9.1, 9.2, 9.3**
    - **Files Modified**: `tests/unit/core/test_properties.py`
    - **Dependencies**: Task 5.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/core/test_properties.py::test_property_3 -v` passes
    - **Estimated Complexity**: Low

  - [x]* 5.7 Write property test for environment variable resolution
    - **Property 4: Environment variable placeholder resolution**
    - For any string containing `${VAR_NAME}` where the var is defined, verify `_resolve_env_vars()` replaces the placeholder correctly
    - For nested dicts and lists containing `${VAR_NAME}` placeholders, verify recursive resolution produces correct values at all nesting levels
    - **Validates: Requirements 1.11**
    - **Files Modified**: `tests/unit/core/test_properties.py`
    - **Dependencies**: Task 5.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/core/test_properties.py::test_property_4 -v` passes
    - **Estimated Complexity**: Medium

- [x] 6. Checkpoint — Verify precision and config modules
  - Ensure all tests pass: `pytest tests/unit/core/ -v`
  - Ask the user if questions arise.

- [x] 7. Logging module (depends on errors.py)
  - [x] 7.1 Implement `src/core/logging.py`
    - Implement `StructuredJSONFormatter` emitting JSON lines with: `timestamp` (ISO 8601 UTC), `level`, `domain`, `module`, `function`, `line`, `message`, optional `exception`
    - Default `domain` to `"[SYSTEM.CORE]"` when not in record extras
    - Implement `_init_audit_db()` creating `signal_audit` table with WAL mode and indexes
    - Implement `configure_logging()` with: log dir creation + write-access verification, root logger handler reset (idempotent), `TimedRotatingFileHandler` for `system.jsonl`, optional stderr handler when `DEV_MODE=true`, audit DB initialization
    - Raise `ConfigurationError` on permission failures
    - Declare `__all__` with `configure_logging`
    - **Requirement Trace**: Req 2.1–2.9, 3.1–3.6, 10.1–10.4
    - **Files Modified**: `src/core/logging.py`
    - **Dependencies**: Task 2.5 must be complete (imports `ConfigurationError`)
    - **Testing Criteria**: `python -c "from src.core.logging import configure_logging"` succeeds
    - **Estimated Complexity**: High

  - [x]* 7.2 Write unit tests for `src/core/logging.py`
    - Test `StructuredJSONFormatter` produces valid JSON with all required fields
    - Test default domain is `"[SYSTEM.CORE]"` when no extra provided
    - Test exception field included when `exc_info` is set
    - Test `configure_logging()` raises `ConfigurationError` for invalid level (e.g., "TRACE")
    - Test `configure_logging()` raises `ConfigurationError` for max_mb=0 and max_mb=1001
    - Test `configure_logging()` raises `ConfigurationError` for retention_days=0 and retention_days=366
    - Test `configure_logging()` creates log directory if missing
    - Test `configure_logging()` raises `ConfigurationError` on unwritable directory
    - Test `configure_logging()` removes existing handlers (idempotent)
    - Test `configure_logging()` creates `system.jsonl` file handler
    - Test `DEV_MODE=true` adds stderr handler
    - Test `configure_logging()` with `audit_db_path` creates `signal_audit` table
    - Test `configure_logging()` with `audit_db_path=None` returns `None`
    - Test audit DB uses WAL mode and `synchronous = NORMAL`
    - Test write-access verification (`.write_test_{pid}` file)
    - **Requirement Trace**: Req 2.1–2.9, 3.1–3.6, 10.1–10.4
    - **Files Modified**: `tests/unit/core/test_logging.py`
    - **Dependencies**: Task 7.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/core/test_logging.py -v` passes 100%
    - **Estimated Complexity**: High

  - [x]* 7.3 Write property test for StructuredJSONFormatter
    - **Property 5: StructuredJSONFormatter produces valid JSON with all required fields**
    - For any log record with arbitrary message, level, module, and optional domain, verify output is valid JSON with exactly the required keys
    - **Validates: Requirements 2.3, 2.8**
    - **Files Modified**: `tests/unit/core/test_properties.py`
    - **Dependencies**: Task 7.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/core/test_properties.py::test_property_5 -v` passes
    - **Estimated Complexity**: Medium

  - [x]* 7.4 Write property test for IBKRError validation and formatting
    - **Property 6: IBKRError rejects invalid severity and formats correctly**
    - For any string not in `{"fatal", "transient", "informational"}`, verify `ValueError` raised
    - For any valid tuple, verify `str()` format matches `"[{code}] ({severity}) {message}"`
    - **Validates: Requirements 4.3, 4.6**
    - **Files Modified**: `tests/unit/core/test_properties.py`
    - **Dependencies**: Task 2.5 must be complete
    - **Testing Criteria**: `pytest tests/unit/core/test_properties.py::test_property_6 -v` passes
    - **Estimated Complexity**: Low

- [x] 8. Public API surface and example config
  - [x] 8.1 Implement `src/core/__init__.py` with full `__all__` exports
    - Import all public names from sub-modules (including `resolve_config_path`)
    - Declare `__all__` in sorted ASCII order with exactly 14 names per updated Requirement 8.3
    - Module contains only docstring, imports, and `__all__` — no logic
    - **Requirement Trace**: Req 8.1, 8.2, 8.3, 8.4, 8.5
    - **Files Modified**: `src/core/__init__.py`
    - **Dependencies**: Tasks 2.1, 2.3, 2.5, 4.1, 5.2, 7.1 must be complete
    - **Testing Criteria**: `python -c "from src.core import *; from src.core import __all__; assert len(__all__) == 14"`
    - **Estimated Complexity**: Low

  - [x]* 8.2 Write unit tests for `src/core/__init__.py`
    - Verify every name in `__all__` is importable without error
    - Verify `__all__` is sorted in ASCII order
    - Verify `__all__` contains exactly the 14 specified names (including `resolve_config_path`)
    - Verify no function definitions or executable logic in `__init__.py`
    - **Requirement Trace**: Req 8.1–8.5
    - **Files Modified**: `tests/unit/core/test_init.py`
    - **Dependencies**: Task 8.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/core/test_init.py -v` passes 100%
    - **Estimated Complexity**: Low

  - [x] 8.3 Create example `config/config.yaml`
    - Create `config/config.yaml` with all sections matching the `SystemConfig` schema
    - Include safe defaults (paper trading mode, standard paths)
    - Include YAML comments explaining each section
    - Use `${ENV_VAR}` placeholders for secrets (e.g., `${DATA_DIR}`)
    - **Requirement Trace**: Req 1.1, 1.2, 1.4, 1.11
    - **Files Modified**: `config/config.yaml`
    - **Dependencies**: Task 5.2 must be complete (schema defines valid structure)
    - **Testing Criteria**: Load with `yaml.safe_load()` and validate against `SystemConfig` (with env vars set)
    - **Estimated Complexity**: Medium

- [x] 9. Integration test — full startup flow
  - [x]* 9.1 Write integration test for complete startup sequence
    - Test the full flow: create temp `.env` → write valid `config.yaml` → call `load_and_validate_config()` → call `configure_logging()` with audit DB → verify logging works → verify audit table exists
    - Test idempotent re-invocation of `configure_logging()`
    - Test failure scenarios: missing config, invalid config, unwritable log dir
    - **Requirement Trace**: Req 1.1–1.12, 2.1–2.9, 3.1–3.6, NFR-5, NFR-6
    - **Files Modified**: `tests/integration/core/test_startup_flow.py`
    - **Dependencies**: Tasks 5.2, 7.1, 8.1 must be complete
    - **Testing Criteria**: `pytest tests/integration/core/test_startup_flow.py -v` passes 100%
    - **Estimated Complexity**: Medium

- [x] 10. Final checkpoint — Full test suite verification
  - Run `pytest tests/ -v --tb=short` and verify 100% pass rate across all unit and integration tests
  - Run `ruff check src/core/` and verify zero violations
  - Run `ruff format --check src/core/` and verify zero formatting issues
  - Ensure all tests pass, ask the user if questions arise.

## Notes

- Tasks marked with `*` are optional and can be skipped for faster MVP
- Each task references specific requirements for traceability
- Checkpoints ensure incremental validation
- Property tests validate universal correctness properties from the design document
- Unit tests validate specific examples and edge cases
- The build order follows the internal dependency graph: leaves first, then dependents
- All modules use `pathlib.Path` for cross-platform compatibility (NFR-1)
- No `print()` statements anywhere — all output via `logging` framework (NFR-4)

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1"] },
    { "id": 1, "tasks": ["1.2"] },
    { "id": 2, "tasks": ["2.1", "2.3", "2.5"] },
    { "id": 3, "tasks": ["2.2", "2.4", "2.6", "4.1", "5.1"] },
    { "id": 4, "tasks": ["4.2", "4.3", "5.2", "7.1", "7.4"] },
    { "id": 5, "tasks": ["5.3", "5.4", "5.5", "5.6", "5.7", "7.2", "7.3"] },
    { "id": 6, "tasks": ["8.1", "8.3"] },
    { "id": 7, "tasks": ["8.2", "9.1"] }
  ]
}
```
