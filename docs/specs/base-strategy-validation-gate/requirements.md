# Requirements Document

## Steering Documentation Map

| Steering File | Relevance | Key Constraints Referenced |
|---|---|---|
| system_standards.md | PRIMARY | BaseStrategy contract (§2), OOP principles, Pydantic validation gates (§5), SignalOutput schema, encapsulation rules |
| strategy_generation.md | PRIMARY | Pure indicator isolation (§1), dynamic parameters (§1), determinism (§2), signal contract (§5) |
| spec_generation_framework.md | PRIMARY | Build order (§9 — Feature 1.2), three-file artifacts, anti-overengineering |
| structure.md | PRIMARY | src/strategy/ module responsibilities, naming conventions |
| tech.md | SECONDARY | Import security denylist (§3), Ruff enforcement, banned modules for VG-02 |
| product.md | SECONDARY | BT-01 (BaseStrategy interface), VG-01–VG-05 (validation gate requirements) |
| risk_management.md | NOT APPLICABLE | — |
| data_integrity.md | NOT APPLICABLE | — |
| ibkr_market_data.md | NOT APPLICABLE | — |
| execution_safety.md | NOT APPLICABLE | — |

## Spec Phase Issues Cross-Reference

| Issue # | Title | Relevance | Resolution |
|---|---|---|---|
| #7 | `on_fill()` responsibility boundary | DIRECTLY RELEVANT | RESOLVED — `on_fill()` is informational only, returns `None`. The execution manager owns bracket lifecycle and virtual ledger updates. Strategies may use it for internal bookkeeping (e.g., adjusting next signal) but cannot return instructions. |
| #11 | `_atr()` helper method | DIRECTLY RELEVANT | RESOLVED — Strategies call indicator library functions (`from src.indicators.core import atr`), not private helpers. No `_atr()` method on BaseStrategy. |
| #1 | `on_bar()`/`on_tick()` engine dispatch hooks | NOTED | These are engine-level dispatch hooks (NOT strategy-authored methods). BaseStrategy does NOT define `on_bar()` or `on_tick()`. The validation gate does NOT check for them on strategy classes (per BT-01, VG-03). |
| #2 | Capital weight binding | NOTED | Weights map by `BaseStrategy.name` property. This feature defines the `name` property; binding logic is in a downstream feature (5.2). |

## Introduction

This feature implements the `BaseStrategy` abstract base class and the Data Validation Gate — the two foundational components that define the polymorphic strategy interface and enforce structural correctness before any strategy enters the backtest or live pipeline.

The BaseStrategy ABC defines the contract that ALL strategies (AI-generated and manual) must implement. The Validation Gate performs Pydantic-powered structural inspection to verify compliance at load time, catching violations before runtime.

## Glossary

- **BaseStrategy**: Abstract base class (`abc.ABC`) defining the polymorphic interface for all trading strategies.
- **Validation_Gate**: Pydantic-powered structural inspector that verifies strategy class compliance with the BaseStrategy contract.
- **SignalOutput**: Pydantic model validating the return value of `generate_signals()`.
- **SignalMetadata**: Pydantic model enforcing required metadata fields (stop_loss_price, take_profit_price) in signal output.
- **TimeframeLiteral**: A `typing.Literal` type constraining valid timeframe strings.
- **Parameter_Schema**: A Pydantic `BaseModel` subclass that each strategy MUST provide to define its tunable parameters with type annotations and range constraints.
- **Strategy_Module**: A Python module (`.py` file) in `src/strategy/implementations/` containing exactly one `BaseStrategy` subclass.

## Requirements

### Requirement 1: BaseStrategy Abstract Base Class

**User Story:** As a strategy developer, I want a well-defined abstract interface for all strategies, so that both AI-generated and manually-authored strategies share a uniform contract that the engine can dispatch against.

#### Acceptance Criteria

1. THE BaseStrategy SHALL use `abc.ABC` as its base class such that instantiating any subclass that does not implement all abstract members raises `TypeError` at construction time.
2. THE BaseStrategy SHALL define an abstract read-only property `name` returning `str` that serves as the unique strategy identifier, constrained to 1–64 characters matching the pattern `[a-z][a-z0-9_]*`.
3. THE BaseStrategy SHALL define an abstract read-only property `timeframe` returning a value constrained to one of: `"1 min"`, `"5 mins"`, `"15 mins"`, `"1 hour"`, `"4 hours"`, `"1 day"`.
4. THE BaseStrategy SHALL define an abstract read-only property `min_warmup_bars` returning `int` with a minimum value of 1, representing the minimum number of historical bars required before signal generation.
5. THE BaseStrategy SHALL define an abstract method `generate_signals(self, data: pd.DataFrame) -> dict` that accepts an OHLCV DataFrame (columns: open, high, low, close, volume; DatetimeIndex in UTC) and returns a dict containing the keys `"signal"` (int in {-1, 0, 1}), `"confidence"` (float in [0.0, 1.0]), `"target_position_size"` (float, absolute units), and `"metadata"` (dict).
6. THE BaseStrategy SHALL define an abstract method `on_fill(self, fill_event: dict) -> None` that accepts a fill notification dict (containing keys: perm_id, avg_price, filled_qty, timestamp) and returns None without issuing order instructions or performing I/O. The strategy receives fill events purely for internal state tracking; the execution manager retains exclusive control over order and bracket lifecycles.
7. THE BaseStrategy SHALL NOT define `on_bar()` or `on_tick()` methods — these are engine-level dispatch hooks external to the strategy class.
8. THE BaseStrategy SHALL NOT import from `src/live/` or `src/backtest/`.

### Requirement 2: TimeframeLiteral Type Constraint

**User Story:** As a system architect, I want timeframe values strictly constrained to a known set of literals, so that downstream modules (risk gate, signal freshness, no-fly zones) can rely on exact string matching without defensive parsing.

#### Acceptance Criteria

1. THE Strategy_Module SHALL define `TimeframeLiteral` as a `typing.Literal` type alias accepting exactly: `"1 min"`, `"5 mins"`, `"15 mins"`, `"1 hour"`, `"4 hours"`, `"1 day"`.
2. WHEN a strategy class declares a `timeframe` property returning a value not in `TimeframeLiteral`, THE Validation_Gate SHALL reject the strategy with a structural violation entry that includes the strategy name and the invalid timeframe value, and SHALL block the strategy from proceeding to backtest or live activation. IF the blocking mechanism itself fails while validation still detects the error, THE system SHALL halt all strategy activation until the blocking mechanism is restored.
3. THE TimeframeLiteral SHALL be exported from `src/strategy/__init__.py` for use by downstream modules.
4. IF a strategy's `timeframe` property raises an exception during validation, THEN THE Validation_Gate SHALL treat the strategy as failing structural validation, log the exception at ERROR level with the `[STRATEGY.EXEC]` domain tag, and block the strategy from activation. THE Validation_Gate SHALL only log exceptions when the property actually raises — normal property access that returns an invalid value SHALL be reported as a violation without exception logging.

### Requirement 3: Mandatory Parameter Schema

**User Story:** As a system operator, I want every strategy to declare its tunable parameters via a structured Pydantic model, so that parameter validation happens at load time and parameter sweeps can introspect valid ranges.

#### Acceptance Criteria

1. THE BaseStrategy SHALL require subclasses to provide a class-level attribute `parameters` of type `dict` populated by calling `model_dump()` on a validated instance of the strategy's companion Pydantic `BaseModel` subclass during `__init__()`.
2. THE Validation_Gate SHALL verify that each strategy class defines a companion Pydantic `BaseModel` subclass for parameter validation, discovered by checking in order: (a) a nested class named `Parameters`, (b) a class attribute named `parameter_model` referencing a `BaseModel` subclass — and SHALL accept the first match found.
3. WHEN a strategy class does not provide a discoverable Pydantic parameter schema, THE Validation_Gate SHALL include a "missing_parameter_schema" entry in the itemised violation list and reject the strategy from further pipeline progression (backtest or live activation). A strategy that has a valid schema but fails other validation checks SHALL also be rejected — any validation failure at any step blocks pipeline progression. IF the validation gate's internal discovery machinery throws an unhandled error or fails to inspect a module, THE system SHALL fail-closed by rejecting ALL strategies from entering the pipeline until the discovery mechanism is restored.
4. THE Parameter_Schema SHALL use `model_config = {"strict": True}` for type enforcement.
5. THE Parameter_Schema SHALL declare `pydantic.Field` constraints (using `ge`, `le`, `gt`, `lt`, or `Annotated` metadata) on every numeric parameter so that the parameter sweep engine can programmatically extract valid min/max bounds without executing the strategy.
6. WHEN a strategy is instantiated with a parameter dict that fails Pydantic validation, THE BaseStrategy `__init__()` SHALL raise a `pydantic.ValidationError` and prevent the strategy instance from being created.

### Requirement 4: SignalOutput Pydantic Model

**User Story:** As an execution engine developer, I want every strategy signal validated against a strict schema before routing to the risk gate, so that malformed signals never reach the order submission path.

#### Acceptance Criteria

1. THE SignalOutput model SHALL validate `signal` as an `int` constrained to `{-1, 0, 1}`.
2. THE SignalOutput model SHALL validate `confidence` as a `float` in the range `[0.0, 1.0]`.
3. THE SignalOutput model SHALL validate `target_position_size` as a `float` with a minimum value of `0.0`.
4. THE SignalOutput model SHALL validate `metadata` as a `SignalMetadata` instance where `SignalMetadata` enforces `stop_loss_price` as a `float` greater than `0.0` and `take_profit_price` as a `float` greater than `0.0`, both with `strict` mode enabled.
5. THE SignalOutput model SHALL use `model_config = {"strict": True}` to reject type coercion.
6. WHEN `generate_signals()` returns a dict that fails SignalOutput validation, THE execution engine SHALL discard the signal without forwarding it to the risk gate, and SHALL log an ERROR with the strategy name, the validation error details, and the bar timestamp — signal discarding SHALL proceed even if the logging system itself fails.

### Requirement 5: SignalMetadata Pydantic Model

**User Story:** As a risk gate developer, I want every signal to include stop-loss and take-profit prices, so that bracket orders can always be constructed without missing protective levels.

#### Acceptance Criteria

1. THE SignalMetadata model SHALL require `stop_loss_price` as a `float` with constraint `gt=0`.
2. THE SignalMetadata model SHALL require `take_profit_price` as a `float` with constraint `gt=0`.
3. THE SignalMetadata model SHALL use `model_config = {"strict": True, "extra": "allow"}` to enforce type strictness while permitting additional fields.
4. THE SignalMetadata model SHALL accept additional fields beyond the two required ones for strategy-specific diagnostics, where all additional field values MUST be JSON-serializable so that the audit system can persist them to the `signal_audit` table payload. WHEN no additional fields are provided, THE model SHALL validate successfully regardless of JSON-serialization constraints.
5. IF a strategy provides a `stop_loss_price` or `take_profit_price` value that is not of type `float` or fails the `gt=0` constraint, THEN THE SignalMetadata model SHALL raise a `ValidationError` containing the field name and violation description.

### Requirement 6: Validation Gate — Structural Inspection (VG-01, VG-03)

**User Story:** As a pipeline operator, I want all strategy classes structurally inspected before entering the backtest or live pipeline, so that missing methods, wrong signatures, or missing properties are caught at load time rather than at runtime.

#### Acceptance Criteria

1. THE Validation_Gate SHALL verify that the strategy class inherits from `BaseStrategy`.
2. THE Validation_Gate SHALL verify that `name` is implemented as a property returning `str` with a length between 1 and 64 characters inclusive.
3. THE Validation_Gate SHALL verify that `timeframe` is implemented as a property returning a value in `TimeframeLiteral`.
4. THE Validation_Gate SHALL verify that `min_warmup_bars` is implemented as a property returning `int` with value `>= 1`.
5. THE Validation_Gate SHALL verify that `generate_signals` is implemented with the signature `(self, data: pd.DataFrame) -> dict` by inspecting type annotations via `inspect.signature` and `typing.get_type_hints`.
6. THE Validation_Gate SHALL verify that `on_fill` is implemented with the signature `(self, fill_event: dict) -> None` by inspecting type annotations via `inspect.signature` and `typing.get_type_hints`.
7. THE Validation_Gate SHALL verify that the strategy provides a Pydantic parameter schema (Requirement 3).
8. THE Validation_Gate SHALL treat ALL strategies uniformly — no distinction between AI-generated and manually authored.
9. IF the strategy class cannot be instantiated for property value inspection (e.g., `__init__` raises an exception), THEN THE Validation_Gate SHALL attempt instantiation with no arguments first, then with an empty dict as the first positional argument, and SHALL stop validation immediately and report an ERROR violation if both attempts fail — no further structural checks SHALL be performed for that strategy.
10. IF a property getter raises an exception during inspection, THEN THE Validation_Gate SHALL report an ERROR violation identifying the property name and the exception type. A strategy is only valid if it passes ALL validation criteria — if instance creation succeeds but subsequent property checks (invalid timeframe, malformed name, min_warmup_bars < 1) fail, THE strategy SHALL be strictly rejected.

### Requirement 7: Validation Gate — Import Security Pass (VG-02)

**User Story:** As a security-conscious operator, I want AI-generated strategy code inspected for disallowed imports before execution, so that malicious or dangerous code paths are blocked at load time.

#### Acceptance Criteria

1. THE Validation_Gate SHALL perform AST-based static analysis on the strategy module source file by parsing it with Python's `ast.parse()` and traversing all nodes in the resulting syntax tree.
2. THE Validation_Gate SHALL detect and reject any of the following when they appear as import statements (`import X`, `from X import Y`), function/method calls (e.g., `os.system(...)`), or name references resolved through aliasing (e.g., `import os; x = os.system`): `os.system`, `subprocess`, `socket`, `eval`, `exec`, `compile` invoked with `mode="exec"`, `importlib.import_module`, `ctypes`, `multiprocessing`, `webbrowser`, `ftplib`, `smtplib`, `telnetlib`, and the `__import__` builtin.
3. THE Validation_Gate SHALL detect and reject any `import` or `from ... import` AST node whose resolved module path begins with `src.live` or `src.backtest`.
4. WHEN a disallowed import or call is detected, THE Validation_Gate SHALL include the specific violation (module or function name, line number, and violation category) in the itemised violation list.
5. IF the strategy source file contains a syntax error that prevents AST parsing, THEN THE Validation_Gate SHALL reject the file immediately and return a single violation entry indicating the parse failure with the line number and error description reported by the parser.
6. WHEN the Validation_Gate completes analysis with zero violations detected AND the AST parsing and traversal completed successfully, THE Validation_Gate SHALL return a pass result containing the strategy file path and a confirmation that all import security checks succeeded.

### Requirement 8: Validation Gate — Output Report (VG-04)

**User Story:** As a developer, I want the validation gate to produce a clear pass/fail report with itemised violations, so that I can quickly identify and fix non-compliant strategy code.

#### Acceptance Criteria

1. THE Validation_Gate SHALL return a Pydantic-validated result containing: a boolean pass/fail status, the strategy class name, and a list of violations where each violation includes a category (one of: "structural", "disallowed_import", "interface_conformance"), a description (maximum 500 characters), and a source location specifying the class or method name and line number within the strategy file.
2. WHEN validation fails, THE Validation_Gate SHALL block the strategy from proceeding to backtest or live activation by returning the result with pass status set to False and a non-empty violations list.
3. IF the strategy file cannot be parsed due to a syntax error, import error, or any internal/environment-level analysis failure that prevents the validation gate from completing its verification (e.g., filesystem errors, file locks), THEN THE Validation_Gate SHALL return a failing result with a single violation of category "structural", a description indicating the failure reason, and source location set to the file-level scope — blocking the strategy completely.
4. THE Validation_Gate SHALL log each violation at WARNING level with the `[STRATEGY.EXEC]` domain tag, including the violation category, description, and source location in the log message.
5. THE Validation_Gate SHALL log the overall pass/fail result at INFO level with the `[STRATEGY.EXEC]` domain tag, including the strategy class name and total violation count.

### Requirement 9: Validation Gate — Integration Points (VG-05)

**User Story:** As a pipeline architect, I want the validation gate called automatically by both research.py and live.py, so that no strategy can bypass structural inspection regardless of entry point.

#### Acceptance Criteria

1. THE Validation_Gate SHALL expose a public function `validate_strategy(strategy_class: type) -> ValidationResult` callable from any entry point, where `ValidationResult` contains at minimum a boolean `is_valid` field and a `violations` list of human-readable strings describing each failed check.
2. THE Validation_Gate SHALL expose a public function `validate_strategy_module(module_path: Path) -> ValidationResult` that dynamically loads the Python file at `module_path`, discovers all classes inheriting from `BaseStrategy`, and runs `validate_strategy()` on each discovered class.
3. WHEN called from `research.py` before backtest, THE Validation_Gate SHALL return a `ValidationResult` with `is_valid=False` for non-compliant strategies, and `research.py` SHALL halt the parameter sweep pipeline for that strategy without affecting other queued strategies.
4. WHEN called from `live.py` before activation, THE Validation_Gate SHALL return a `ValidationResult` with `is_valid=False` for non-compliant strategies, and `live.py` SHALL refuse to transition that strategy to `active` state or subscribe it to market data feeds. As a secondary safety mechanism, the strategy dispatcher SHALL independently verify `is_valid` status before delivering any market data events to a strategy task.
5. IF `validate_strategy_module()` receives a `module_path` that does not exist, contains syntax errors, or raises an exception during import, THEN THE Validation_Gate SHALL return a `ValidationResult` with `is_valid=False` and a `violations` entry describing the load failure without propagating the exception to the caller. Structural validation of discovered classes happens separately via `validate_strategy()` after successful loading.

### Requirement 10: Strategy Module Public API

**User Story:** As a downstream module developer, I want a clean public API from `src/strategy/__init__.py`, so that I can import BaseStrategy, SignalOutput, SignalMetadata, and validation functions from a single stable interface.

#### Acceptance Criteria

1. THE `src/strategy/__init__.py` SHALL declare `__all__` exporting exactly: `BaseStrategy`, `SignalOutput`, `SignalMetadata`, `TimeframeLiteral`, `validate_strategy`, `validate_strategy_module`, `ValidationResult`.
2. THE `src/strategy/__init__.py` SHALL contain only module-level import statements and the `__all__` list assignment — no function definitions, class definitions, conditional logic, or executable statements beyond imports and `__all__`.
3. THE exports SHALL be alphabetically sorted in `__all__`.
4. WHEN a consumer executes `from src.strategy import X` for each name in `__all__`, THE import SHALL resolve without raising `ImportError` or `AttributeError`.

### Requirement 11: Determinism Contract Enforcement

**User Story:** As a backtest engineer, I want the BaseStrategy contract to explicitly document and the validation gate to structurally verify that generate_signals() contains no I/O or non-deterministic operations, so that determinism testing (TV-03) has a structural foundation.

#### Acceptance Criteria

1. THE BaseStrategy docstring SHALL explicitly state that `generate_signals()` must be deterministic: given the same input DataFrame (identical row values and index), the method must return a byte-identical output dict.
2. THE BaseStrategy docstring SHALL explicitly state that `generate_signals()` must perform no I/O (network, disk, database) and must not access the system clock or environment variables.
3. THE Validation_Gate import security pass (VG-02) SHALL use AST inspection of the strategy source file to detect calls to `open()`, `pathlib.Path.read_text()`, `pathlib.Path.write_text()`, `pathlib.Path.read_bytes()`, `pathlib.Path.write_bytes()`, and imports of `requests`, `httpx`, `urllib`, `aiohttp`, `aiofiles`, or `socket` as violations of the no-I/O contract, and SHALL report each violation as a hard ERROR that blocks strategy activation.
4. IF a strategy source file contains calls to `random.random()`, `random.randint()`, `random.choice()`, `random.uniform()`, or any function under the `np.random` namespace without a key named `random_seed` present in the strategy's Pydantic parameter schema, THEN THE Validation_Gate SHALL report a WARNING (not a hard failure) noting potential non-determinism and identifying the offending call site by line number.
5. IF a strategy source file contains calls to `datetime.now()`, `datetime.utcnow()`, `time.time()`, or `time.perf_counter()` within the body of `generate_signals()`, THEN THE Validation_Gate SHALL report a hard failure indicating that system clock access violates the determinism contract.

### Requirement 12: Fail-Fast at Load Time

**User Story:** As a system operator, I want validation failures to prevent strategy instantiation entirely, so that partially-valid strategies never enter any pipeline stage.

#### Acceptance Criteria

1. WHEN the Validation_Gate reports any violation with severity ERROR, THE calling module SHALL NOT instantiate or activate the strategy and SHALL log a `[STRATEGY.EXEC]` ERROR entry listing the strategy name and violation count.
2. THE Validation_Gate SHALL classify violations into ERROR (blocking — prevents instantiation) and WARNING (advisory — logged but does not prevent instantiation) severities.
3. IF the strategy module file cannot be loaded due to SyntaxError, FileNotFoundError, or UnicodeDecodeError, THEN THE Validation_Gate SHALL report an ERROR violation identifying the exception type and return immediately without further inspection.
4. WHEN the Validation_Gate reports only WARNING violations and zero ERROR violations, THE calling module SHALL proceed with strategy instantiation and log each WARNING at WARNING level with the `[STRATEGY.EXEC]` domain tag.
