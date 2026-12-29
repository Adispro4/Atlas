# Implementation Plan: BaseStrategy Interface & Validation Gate

## Overview

This plan implements the `src/strategy/` package from scratch using a leaf-first dependency order. Each module is built, tested, and verified before the next layer depends on it. The implementation delivers four production modules (`models.py`, `base.py`, `validation_gate.py`, `__init__.py`) with comprehensive unit and property-based test coverage.

## Tasks

- [x] 1. Implement SignalOutput & SignalMetadata models (`src/strategy/models.py`)
  - [x] 1.1 Create `src/strategy/models.py` with SignalMetadata and SignalOutput Pydantic models
    - Define `SignalMetadata` with `stop_loss_price: float = Field(gt=0)`, `take_profit_price: float = Field(gt=0)`, `model_config = {"strict": True, "extra": "allow"}`
    - Define `SignalOutput` with `signal: int = Field(ge=-1, le=1)`, `confidence: float = Field(ge=0.0, le=1.0)`, `target_position_size: float = Field(ge=0.0)`, `metadata: SignalMetadata`, `model_config = {"strict": True}`
    - Declare `__all__: list[str] = ["SignalMetadata", "SignalOutput"]`
    - **Requirement Trace**: Req 4.1, 4.2, 4.3, 4.4, 4.5, 5.1, 5.2, 5.3, 5.4, 5.5
    - **Files Modified**: `src/strategy/models.py`
    - **Dependencies**: None (leaf module — first task)
    - **Testing Criteria**: `python -c "from src.strategy.models import SignalOutput, SignalMetadata; SignalOutput(signal=1, confidence=0.8, target_position_size=100.0, metadata={'stop_loss_price': 150.0, 'take_profit_price': 180.0})"`
    - **Estimated Complexity**: Low

  - [x]* 1.2 Write unit tests for SignalOutput and SignalMetadata (`tests/unit/strategy/test_models.py`)
    - Test valid signal dicts are accepted (signal in {-1,0,1}, confidence in [0,1], target_position_size >= 0, valid metadata)
    - Test strict mode rejects type coercion (string "1" for signal, string "0.5" for confidence)
    - Test SignalMetadata rejects non-float, zero, and negative stop_loss_price / take_profit_price
    - Test SignalMetadata accepts additional fields beyond the two required ones
    - Test boundary values: signal=-1, signal=1, confidence=0.0, confidence=1.0, target_position_size=0.0
    - **Requirement Trace**: Req 4.1, 4.2, 4.3, 4.4, 4.5, 5.1, 5.2, 5.3, 5.4, 5.5
    - **Files Modified**: `tests/unit/strategy/test_models.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/strategy/test_models.py -v` passes 100%
    - **Estimated Complexity**: Low

  - [x]* 1.3 Write property tests for SignalOutput and SignalMetadata
    - **Property 8: SignalOutput validation** — generate random dicts and verify acceptance iff constraints met
    - **Property 9: SignalMetadata validation** — generate random metadata dicts and verify acceptance iff constraints met
    - **Requirement Trace**: Req 4.1–4.5, 5.1–5.5
    - **Files Modified**: `tests/unit/strategy/test_properties.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/strategy/test_properties.py::test_property_8 tests/unit/strategy/test_properties.py::test_property_9 -v` passes
    - **Estimated Complexity**: Medium

- [x] 2. Verify models module
  - Ensure all tests pass: `pytest tests/unit/strategy/test_models.py -v` and verify 100% pass rate. Ask the user if questions arise.

- [x] 3. Implement BaseStrategy ABC (`src/strategy/base.py`)
  - [x] 3.1 Create `src/strategy/base.py` with BaseStrategy abstract class and TimeframeLiteral
    - Define `TimeframeLiteral = Literal["1 min", "5 mins", "15 mins", "1 hour", "4 hours", "1 day"]`
    - Define `VALID_TIMEFRAMES: frozenset[str] = frozenset(typing.get_args(TimeframeLiteral))` — derived from Literal, single source of truth
    - Define `_NAME_PATTERN: re.Pattern[str]` and `_NAME_MAX_LENGTH: int = 64`
    - Implement `BaseStrategy(abc.ABC)` with abstract properties (`name`, `timeframe`, `min_warmup_bars`) and abstract methods (`generate_signals`, `on_fill`)
    - Include determinism and no-I/O contract in docstrings
    - Declare `__all__: list[str] = ["BaseStrategy", "TimeframeLiteral"]`
    - **Requirement Trace**: Req 1.1, 1.2, 1.3, 1.4, 1.5, 1.6, 1.7, 1.8, 2.1, 2.3, 11.1, 11.2
    - **Files Modified**: `src/strategy/base.py`
    - **Dependencies**: None (leaf module — no internal deps beyond stdlib + pandas)
    - **Testing Criteria**: `python -c "from src.strategy.base import BaseStrategy, TimeframeLiteral, VALID_TIMEFRAMES; assert len(VALID_TIMEFRAMES) == 6"`
    - **Estimated Complexity**: Medium

  - [x]* 3.2 Write unit tests for BaseStrategy ABC (`tests/unit/strategy/test_base.py`)
    - Test that instantiating a subclass missing any abstract member raises TypeError
    - Test that a fully-implemented subclass instantiates successfully
    - Test TimeframeLiteral contains exactly the six valid values
    - Test VALID_TIMEFRAMES frozenset matches TimeframeLiteral values (derived via `typing.get_args`)
    - Test _NAME_PATTERN accepts valid names and rejects invalid ones
    - **Requirement Trace**: Req 1.1, 1.2, 1.3, 1.4, 1.5, 1.6, 2.1
    - **Files Modified**: `tests/unit/strategy/test_base.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/strategy/test_base.py -v` passes 100%
    - **Estimated Complexity**: Low

  - [x]* 3.3 Write property test for ABC enforcement
    - **Property 1: ABC enforcement prevents incomplete instantiation** — generate subclasses with random subsets of abstract members omitted, verify TypeError on instantiation
    - **Requirement Trace**: Req 1.1
    - **Files Modified**: `tests/unit/strategy/test_properties.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/strategy/test_properties.py::test_property_1 -v` passes
    - **Estimated Complexity**: Medium

- [x] 4. Verify base module
  - Ensure all tests pass: `pytest tests/unit/strategy/test_base.py -v` and verify 100% pass rate. Ask the user if questions arise.

- [x] 5. Implement Validation Gate (`src/strategy/validation_gate.py`)
  - [x] 5.1 Create `src/strategy/validation_gate.py` — data structures and AST scanner
    - Define `ViolationSeverity` class with ERROR and WARNING constants
    - Define `_DENYLIST_VERSION: int = 1` constant for forensic auditability (increment on any banned list change)
    - Define `Violation` frozen dataclass (category, description, source_location, severity)
    - Define `ValidationResult` dataclass (is_valid, strategy_name, violations, denylist_version) with `has_errors` and `has_warnings_only` properties
    - Define all banned import/call/attribute frozensets (BANNED_IMPORTS, BANNED_CALLS, BANNED_ATTR_CALLS, FORBIDDEN_IMPORT_PREFIXES, CLOCK_CALLS, RANDOM_CALLS)
    - Implement `_ASTSecurityVisitor(ast.NodeVisitor)` with visit_Import, visit_ImportFrom, visit_Call methods and alias resolution
    - Implement `_scan_ast_security(source, file_path)` function
    - **Requirement Trace**: Req 7.1, 7.2, 7.3, 7.4, 7.5, 7.6, 8.1, 11.3, 11.4, 11.5, 12.2
    - **Files Modified**: `src/strategy/validation_gate.py`
    - **Dependencies**: Task 3.1 must be complete (imports `BaseStrategy`, `VALID_TIMEFRAMES`)
    - **Testing Criteria**: `python -c "from src.strategy.validation_gate import ValidationResult, _scan_ast_security; r = _scan_ast_security('x = 1', 'test.py'); assert r == []"`
    - **Estimated Complexity**: High

  - [x] 5.2 Create `src/strategy/validation_gate.py` — structural validation functions
    - Implement `_attempt_instantiation(strategy_class)` — try no-args, then empty dict
    - Implement `_discover_parameter_schema(strategy_class)` — check nested Parameters class, then parameter_model attribute
    - Implement `_check_method_signature(strategy_class, method_name, expected_params, expected_return)` — verify via inspect/typing, use `type(None)` for NoneType return annotation
    - Implement `_validate_properties(instance, class_name)` — check name, timeframe, min_warmup_bars values
    - Implement `_log_violations(class_name, violations)` helper
    - **Requirement Trace**: Req 3.2, 6.1, 6.2, 6.3, 6.4, 6.5, 6.6, 6.7, 6.9, 6.10
    - **Files Modified**: `src/strategy/validation_gate.py`
    - **Dependencies**: Task 5.1 must be complete (extends same file)
    - **Testing Criteria**: `python -c "from src.strategy.validation_gate import _attempt_instantiation, _discover_parameter_schema"`
    - **Estimated Complexity**: High

  - [x] 5.3 Create `src/strategy/validation_gate.py` — public API functions
    - Implement `validate_strategy(strategy_class: type) -> ValidationResult` with 5-gate sequential validation (inheritance → instantiation → properties → signatures → schema)
    - Implement `validate_strategy_module(module_path: Path) -> ValidationResult` with 6-gate sequential validation (file exists → read source → AST scan → dynamic import → discover classes → validate each)
    - Declare `__all__: list[str] = ["ValidationResult", "validate_strategy", "validate_strategy_module"]`
    - Ensure fail-closed semantics: any internal failure returns is_valid=False
    - Ensure early-exit on instantiation failure (no further checks)
    - **Requirement Trace**: Req 6.1–6.10, 7.1–7.6, 8.1–8.5, 9.1–9.5, 12.1–12.4
    - **Files Modified**: `src/strategy/validation_gate.py`
    - **Dependencies**: Tasks 5.1 and 5.2 must be complete (extends same file)
    - **Testing Criteria**: `python -c "from src.strategy.validation_gate import validate_strategy, validate_strategy_module, ValidationResult"`
    - **Estimated Complexity**: High

  - [x]* 5.4 Write unit tests for AST security scanner (`tests/unit/strategy/test_ast_scanner.py`)
    - Test detection of each banned import (subprocess, socket, ctypes, etc.)
    - Test detection of banned calls (eval, exec, open, __import__)
    - Test detection of forbidden prefixes (src.live, src.backtest)
    - Test detection of clock access calls (datetime.now, time.time, etc.)
    - Test detection of random calls produces WARNING severity
    - Test alias resolution (import os; os.system() detected)
    - Test compile with mode='exec' detection
    - Test clean source returns empty violations list
    - Test syntax error returns single structural violation
    - **Requirement Trace**: Req 7.1, 7.2, 7.3, 7.4, 7.5, 7.6, 11.3, 11.4, 11.5
    - **Files Modified**: `tests/unit/strategy/test_ast_scanner.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/strategy/test_ast_scanner.py -v` passes 100%
    - **Estimated Complexity**: Medium

  - [x]* 5.5 Write unit tests for validate_strategy() (`tests/unit/strategy/test_validation_gate.py`)
    - Test valid strategy passes all gates
    - Test non-BaseStrategy subclass is rejected
    - Test instantiation failure (both attempts) produces ERROR and stops further checks
    - Test invalid name (too long, wrong pattern, wrong type) produces ERROR
    - Test invalid timeframe produces ERROR
    - Test invalid min_warmup_bars (< 1, wrong type) produces ERROR
    - Test property exception produces ERROR with exception type
    - Test missing parameter schema produces ERROR
    - Test method signature mismatch produces ERROR
    - Test WARNING-only violations result in is_valid=True
    - **Requirement Trace**: Req 6.1–6.10, 8.1, 8.2, 12.2, 12.4
    - **Files Modified**: `tests/unit/strategy/test_validation_gate.py`
    - **Dependencies**: Tasks 5.1, 5.2, 5.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/strategy/test_validation_gate.py -v` passes 100%
    - **Estimated Complexity**: High

  - [x]* 5.6 Write unit tests for validate_strategy_module() (`tests/unit/strategy/test_validation_gate_module.py`)
    - Test non-existent file returns is_valid=False with FileNotFoundError violation
    - Test file with syntax error returns is_valid=False
    - Test file with banned imports returns violations with correct line numbers
    - Test file with valid strategy class returns is_valid=True
    - Test file with no BaseStrategy subclass returns is_valid=False
    - Test file with import failure returns is_valid=False
    - **Requirement Trace**: Req 9.1–9.5, 12.3
    - **Files Modified**: `tests/unit/strategy/test_validation_gate_module.py`
    - **Dependencies**: Tasks 5.1, 5.2, 5.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/strategy/test_validation_gate_module.py -v` passes 100%
    - **Estimated Complexity**: Medium

  - [x]* 5.7 Write property tests for validation gate (`tests/unit/strategy/test_properties.py`)
    - **Property 2: Name property validation** — generate random strings, verify acceptance iff pattern matches and length in [1,64]
    - **Property 3: Timeframe validation** — generate random strings, verify acceptance iff in TimeframeLiteral set
    - **Property 4: min_warmup_bars validation** — generate random integers, verify acceptance iff int >= 1
    - **Property 5: Property exception handling** — generate strategies with raising properties, verify ERROR violation
    - **Property 6: Parameter schema discovery** — generate classes with/without nested Parameters, verify discovery logic
    - **Property 10: Inheritance check** — generate non-BaseStrategy classes, verify rejection
    - **Property 11: AST security scan detects all banned patterns** — generate source with random banned patterns, verify detection
    - **Property 12: AST parse handling** — generate valid/invalid source, verify correct behavior
    - **Property 13: ValidationResult correctness** — verify is_valid=True iff zero ERROR violations
    - **Property 14: Non-existent path handling** — generate random non-existent paths, verify is_valid=False without exception
    - **Property 15: Random seed warning** — generate source with random calls, verify WARNING severity
    - **Property 16: Violation severity classification** — verify ERROR blocks, WARNING allows
    - **Property 17: Instantiation attempt pattern** — generate classes with various __init__ signatures, verify two-attempt logic
    - **Property 18: Method signature verification** — generate classes with correct/incorrect annotations, verify detection
    - **Requirement Trace**: Req 1.2–1.4, 2.2, 2.4, 3.2, 3.3, 6.1–6.10, 7.2–7.6, 8.1, 8.2, 9.5, 11.3–11.5, 12.2, 12.3
    - **Files Modified**: `tests/unit/strategy/test_properties.py`
    - **Dependencies**: Tasks 5.1, 5.2, 5.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/strategy/test_properties.py -v` passes 100%
    - **Estimated Complexity**: High

- [x] 6. Verify validation gate module
  - Ensure all tests pass: `pytest tests/unit/strategy/test_validation_gate.py tests/unit/strategy/test_validation_gate_module.py tests/unit/strategy/test_ast_scanner.py -v` and verify 100% pass rate. Ask the user if questions arise.

- [x] 7. Implement package public API and shared fixtures
  - [x] 7.1 Create `src/strategy/__init__.py` with public API exports
    - Import BaseStrategy, TimeframeLiteral from base
    - Import SignalMetadata, SignalOutput from models
    - Import ValidationResult, validate_strategy, validate_strategy_module from validation_gate
    - Declare `__all__` with alphabetically sorted exports (7 names)
    - Verify file contains only imports and `__all__` — no logic
    - **Requirement Trace**: Req 10.1, 10.2, 10.3, 10.4
    - **Files Modified**: `src/strategy/__init__.py`
    - **Dependencies**: Tasks 1.1, 3.1, 5.3 must be complete
    - **Testing Criteria**: `python -c "from src.strategy import __all__; assert len(__all__) == 7; assert __all__ == sorted(__all__)"`
    - **Estimated Complexity**: Low

  - [x] 7.2 Create test infrastructure (`tests/unit/strategy/__init__.py` and `tests/unit/strategy/conftest.py`)
    - Create `tests/unit/strategy/__init__.py` (empty package marker)
    - Create `conftest.py` with shared fixtures: valid strategy factory, invalid strategy factories (missing members, bad properties, no schema), sample source files for AST tests
    - **Requirement Trace**: N/A (test infrastructure)
    - **Files Modified**: `tests/unit/strategy/__init__.py`, `tests/unit/strategy/conftest.py`
    - **Dependencies**: None (can be created in parallel with implementation tasks)
    - **Testing Criteria**: `python -c "import tests.unit.strategy"` succeeds
    - **Estimated Complexity**: Medium

  - [x]* 7.3 Write smoke test for `src/strategy/__init__.py` imports
    - Verify `from src.strategy import X` resolves for each name in `__all__` without ImportError or AttributeError
    - Verify `__all__` is alphabetically sorted
    - Verify `__all__` contains exactly 7 items
    - **Requirement Trace**: Req 10.1, 10.3, 10.4
    - **Files Modified**: `tests/unit/strategy/test_init.py`
    - **Dependencies**: Task 7.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/strategy/test_init.py -v` passes 100%
    - **Estimated Complexity**: Low

- [x] 8. Final checkpoint
  - Ensure all tests pass: `pytest tests/unit/strategy/ -v` and verify 100% pass rate.
  - Run `ruff check src/strategy/` and verify zero violations.
  - Run `ruff format --check src/strategy/` and verify zero formatting issues.
  - Ask the user if questions arise.

## Notes

- Tasks marked with `*` are optional and can be skipped for faster MVP
- Each task references specific requirements for traceability
- Checkpoints ensure incremental validation
- Property tests validate universal correctness properties (18 properties from design.md)
- Unit tests validate specific examples and edge cases
- Module build order is leaf-first: models.py → base.py → validation_gate.py → __init__.py
- The design uses Python explicitly — no language selection was needed
- All validation is synchronous (no asyncio) and stateless (no DB writes)
- Test fixtures in conftest.py provide reusable strategy factories for both unit and property tests
- No `print()` statements anywhere — all output via `logging` framework

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1", "3.1", "7.2"] },
    { "id": 1, "tasks": ["1.2", "1.3", "3.2", "3.3"] },
    { "id": 2, "tasks": ["5.1"] },
    { "id": 3, "tasks": ["5.2"] },
    { "id": 4, "tasks": ["5.3"] },
    { "id": 5, "tasks": ["5.4", "5.5", "5.6", "5.7"] },
    { "id": 6, "tasks": ["7.1"] },
    { "id": 7, "tasks": ["7.3"] }
  ]
}
```
