# Design Document — BaseStrategy Interface & Validation Gate

## Overview

This feature creates the `src/strategy/` package from scratch, delivering four modules that together define the polymorphic strategy contract and enforce structural correctness at load time. The design prioritizes:

1. **Zero runtime overhead** — all validation happens once at load time
2. **Fail-closed semantics** — any validation machinery failure rejects all strategies
3. **Adversarial AST scanning** — file-wide sweep blocks dangerous imports/calls before execution
4. **Uniform treatment** — no distinction between AI-generated and manual strategies

The feature produces:
- `src/strategy/base.py` — `BaseStrategy` ABC + `TimeframeLiteral`
- `src/strategy/models.py` — `SignalOutput`, `SignalMetadata` Pydantic models
- `src/strategy/validation_gate.py` — `ValidationResult`, `validate_strategy()`, `validate_strategy_module()`, AST scanner
- `src/strategy/__init__.py` — Public API with `__all__`

## Architecture

### Module Dependency Graph

```
src/core/ (config, errors, types, logging)
    ↑
src/strategy/base.py (BaseStrategy, TimeframeLiteral)
    ↑
src/strategy/models.py (SignalOutput, SignalMetadata)
    ↑
src/strategy/validation_gate.py (ValidationResult, validate_strategy, validate_strategy_module)
    ↑
src/strategy/__init__.py (public API surface)
```

### Validation Execution Flow

```mermaid
flowchart TD
    A[validate_strategy_module path] --> B{File exists?}
    B -->|No| C[Return is_valid=False, FileNotFoundError violation]
    B -->|Yes| D[Read source file]
    D --> E{AST parse succeeds?}
    E -->|No| F[Return is_valid=False, syntax error violation]
    E -->|Yes| G[Run AST security scan file-wide]
    G --> H{Security violations?}
    H -->|Yes| I[Collect ERROR violations]
    H -->|No| J[Dynamic import module]
    I --> J
    J --> K{Import succeeds?}
    K -->|No| L[Return is_valid=False, import failure violation]
    K -->|Yes| M[Discover BaseStrategy subclasses]
    M --> N[For each class: validate_strategy]
    N --> O[Return combined ValidationResult]
```

```mermaid
flowchart TD
    A[validate_strategy class] --> B{Attempt instantiation}
    B -->|Try no-args| C{Success?}
    C -->|No| D[Try empty dict arg]
    D -->|Success?| E{Yes}
    D -->|No| F[Return ERROR: instantiation failed, STOP]
    C -->|Yes| G[Inspect properties]
    E --> G
    G --> H[Check name: str, 1-64 chars, pattern]
    H --> I[Check timeframe: in TimeframeLiteral]
    I --> J[Check min_warmup_bars: int >= 1]
    J --> K[Check generate_signals signature]
    K --> L[Check on_fill signature]
    L --> M[Check parameter schema exists]
    M --> N[Combine all violations]
    N --> O[Return ValidationResult]
```

### Design Decisions

| Decision | Choice | Rationale |
|----------|--------|-----------|
| ValidationResult location | `validation_gate.py` | Co-located with validation functions; `models.py` reserved for signal-path schemas |
| AST clock detection scope | File-wide sweep | A strategy module has no business referencing the system clock anywhere |
| `on_fill()` return type | `None` | Informational only; execution manager owns bracket lifecycle |
| Validation uniformity | ALL strategies validated identically | No AI vs manual distinction |
| TimeframeLiteral enforcement | Strict structural check at validation time | Downstream modules rely on exact string matching |
| Parameter validation model | Mandatory Pydantic schema | Fail-fast at load time |
| Validation timing | Once at load time | Zero overhead on runtime path |
| Discovery failure mode | Fail-closed (reject ALL) | Safety over availability |
| Instantiation failure | Immediate early-exit | No cascading checks after failed instantiation |

## Components and Interfaces

### File: `src/strategy/base.py`

```python
"""BaseStrategy abstract base class and TimeframeLiteral type.

Defines the polymorphic interface that ALL trading strategies must implement.
Both AI-generated and manually-authored strategies inherit from BaseStrategy.
"""

import abc
import typing
from typing import Literal

import pandas as pd


__all__: list[str] = ["BaseStrategy", "TimeframeLiteral"]

TimeframeLiteral = Literal[
    "1 min",
    "5 mins",
    "15 mins",
    "1 hour",
    "4 hours",
    "1 day",
]
"""Valid timeframe values for strategy operating intervals."""

VALID_TIMEFRAMES: frozenset[str] = frozenset(typing.get_args(TimeframeLiteral))
"""Runtime-accessible set derived from TimeframeLiteral — single source of truth."""

import re

_NAME_PATTERN: re.Pattern[str] = re.compile(r"^[a-z][a-z0-9_]*$")
_NAME_MAX_LENGTH: int = 64


class BaseStrategy(abc.ABC):
    """Abstract base class for all trading strategies.

    All strategies MUST inherit from this class and implement every
    abstract method/property. Python's ABC mechanism raises TypeError
    at instantiation time if any abstract member is missing.

    Contract guarantees:
    - generate_signals() MUST be deterministic: given the same input
      DataFrame (identical row values and index), the method MUST
      return a byte-identical output dict.
    - generate_signals() MUST perform no I/O (network, disk, database)
      and MUST NOT access the system clock or environment variables.
    - on_fill() is informational only — returns None. The execution
      manager owns bracket lifecycle and virtual ledger updates.
    """

    @property
    @abc.abstractmethod
    def name(self) -> str:
        """Unique strategy identifier.

        Must be 1-64 characters matching pattern [a-z][a-z0-9_]*.
        """
        ...

    @property
    @abc.abstractmethod
    def timeframe(self) -> TimeframeLiteral:
        """Operating bar interval for this strategy.

        Must return one of the TimeframeLiteral values.
        """
        ...

    @property
    @abc.abstractmethod
    def min_warmup_bars(self) -> int:
        """Minimum historical bars required before signal generation.

        Must return an integer >= 1.
        """
        ...

    @abc.abstractmethod
    def generate_signals(self, data: pd.DataFrame) -> dict:
        """Compute trading signals from market data.

        Parameters
        ----------
        data : pd.DataFrame
            OHLCV DataFrame with columns: open, high, low, close, volume.
            Index is a DatetimeIndex (UTC). Contains at least
            min_warmup_bars rows.

        Returns
        -------
        dict
            Signal dictionary with keys:
            - "signal": int in {-1, 0, 1}
            - "confidence": float in [0.0, 1.0]
            - "target_position_size": float >= 0.0
            - "metadata": dict (must include stop_loss_price, take_profit_price)
        """
        ...

    @abc.abstractmethod
    def on_fill(self, fill_event: dict) -> None:
        """Handle a fill notification from the execution engine.

        Informational only — the execution manager retains exclusive
        control over order and bracket lifecycles. Strategies may use
        this for internal bookkeeping (e.g., adjusting next signal).

        Parameters
        ----------
        fill_event : dict
            Fill details: perm_id, avg_price, filled_qty, timestamp.
        """
        ...
```

### File: `src/strategy/models.py`

```python
"""Signal-path Pydantic models for strategy output validation.

These models validate the return value of generate_signals() before
routing to the execution engine. They live here (not in validation_gate.py)
because they define the signal contract, not the validation machinery.
"""

from pydantic import BaseModel, Field


__all__: list[str] = ["SignalMetadata", "SignalOutput"]


class SignalMetadata(BaseModel):
    """Required metadata fields for bracket attachment and audit trail.

    Every signal MUST include stop_loss_price and take_profit_price
    to satisfy Risk Gate 9 (bracket attachment). Additional fields
    are permitted for strategy-specific diagnostics.
    """

    model_config = {"strict": True, "extra": "allow"}

    stop_loss_price: float = Field(gt=0)
    take_profit_price: float = Field(gt=0)


class SignalOutput(BaseModel):
    """Pydantic schema validating every strategy signal before execution routing.

    Strict mode rejects type coercion — signal must be int, not str "1".
    """

    model_config = {"strict": True}

    signal: int = Field(ge=-1, le=1)
    confidence: float = Field(ge=0.0, le=1.0)
    target_position_size: float = Field(ge=0.0)
    metadata: SignalMetadata
```

### File: `src/strategy/validation_gate.py`

```python
"""Validation Gate — structural inspection and AST security scanning.

Performs Pydantic-powered structural inspection and adversarial AST
analysis on strategy classes/modules. All validation happens ONCE at
load time — zero overhead on the runtime signal path.

ValidationResult lives here (co-located with validation functions).
models.py is reserved strictly for signal-path schemas.
"""

import ast
import importlib.util
import inspect
import logging
import re
import typing
from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd
from pydantic import BaseModel

from src.strategy.base import BaseStrategy, VALID_TIMEFRAMES, _NAME_PATTERN, _NAME_MAX_LENGTH


__all__: list[str] = ["ValidationResult", "validate_strategy", "validate_strategy_module"]

logger = logging.getLogger(__name__)


# ─── Violation Severity ──────────────────────────────────────────────────────

class ViolationSeverity:
    ERROR = "ERROR"      # Blocking — prevents instantiation/activation
    WARNING = "WARNING"  # Advisory — logged but does not prevent activation


# ─── Violation Data Class ────────────────────────────────────────────────────

@dataclass(frozen=True)
class Violation:
    """Single validation violation with category, severity, and location."""
    category: str          # "structural" | "disallowed_import" | "interface_conformance"
    description: str       # Max 500 characters
    source_location: str   # Class/method name and line number
    severity: str = ViolationSeverity.ERROR  # ERROR or WARNING


# ─── ValidationResult ────────────────────────────────────────────────────────

@dataclass
class ValidationResult:
    """Result of strategy validation — pass/fail with itemised violations."""
    is_valid: bool
    strategy_name: str
    violations: list[Violation] = field(default_factory=list)
    denylist_version: int = field(default_factory=lambda: _DENYLIST_VERSION)

    @property
    def has_errors(self) -> bool:
        """True if any ERROR-severity violations exist."""
        return any(v.severity == ViolationSeverity.ERROR for v in self.violations)

    @property
    def has_warnings_only(self) -> bool:
        """True if violations exist but all are WARNING severity."""
        return bool(self.violations) and not self.has_errors


# ─── AST Security Scanner ────────────────────────────────────────────────────

_DENYLIST_VERSION: int = 1
"""Increment on any change to banned imports/calls. Included in ValidationResult for forensic auditability."""

# Banned imports — detected as import statements or from...import
BANNED_IMPORTS: frozenset[str] = frozenset({
    "os.system",
    "subprocess",
    "socket",
    "ctypes",
    "multiprocessing",
    "webbrowser",
    "ftplib",
    "smtplib",
    "telnetlib",
    "importlib.import_module",
    "requests",
    "httpx",
    "urllib",
    "aiohttp",
    "aiofiles",
})

# Banned function calls — detected as Name or Attribute nodes in Call context
BANNED_CALLS: frozenset[str] = frozenset({
    "eval",
    "exec",
    "__import__",
    "open",
})

# Banned attribute calls (object.method patterns)
BANNED_ATTR_CALLS: frozenset[str] = frozenset({
    "os.system",
    "pathlib.Path.read_text",
    "pathlib.Path.write_text",
    "pathlib.Path.read_bytes",
    "pathlib.Path.write_bytes",
})

# Forbidden module prefixes for import statements
FORBIDDEN_IMPORT_PREFIXES: tuple[str, ...] = ("src.live", "src.backtest")

# Clock access calls — hard failure (determinism violation)
CLOCK_CALLS: frozenset[str] = frozenset({
    "datetime.now",
    "datetime.utcnow",
    "time.time",
    "time.perf_counter",
})

# Random calls — WARNING if no random_seed in parameter schema
RANDOM_CALLS: frozenset[str] = frozenset({
    "random.random",
    "random.randint",
    "random.choice",
    "random.uniform",
})


class _ASTSecurityVisitor(ast.NodeVisitor):
    """AST visitor that detects banned imports, calls, and clock access.

    Performs a FILE-WIDE sweep — not per-function. A strategy module
    has no business referencing dangerous APIs anywhere in the file.

    Collects violations into self.violations list.
    """

    def __init__(self) -> None:
        self.violations: list[Violation] = []
        self._aliases: dict[str, str] = {}  # alias → resolved module name

    def visit_Import(self, node: ast.Import) -> None:
        """Detect: import subprocess, import os"""
        for alias in node.names:
            module_name = alias.name
            # Track aliases for resolution
            local_name = alias.asname or alias.name
            self._aliases[local_name] = module_name
            # Check banned
            self._check_banned_import(module_name, node.lineno)
            # Check forbidden prefixes
            self._check_forbidden_prefix(module_name, node.lineno)
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        """Detect: from subprocess import run, from src.live import ..."""
        module = node.module or ""
        for alias in node.names:
            full_name = f"{module}.{alias.name}" if module else alias.name
            local_name = alias.asname or alias.name
            self._aliases[local_name] = full_name
            self._check_banned_import(full_name, node.lineno)
            self._check_banned_import(module, node.lineno)
        self._check_forbidden_prefix(module, node.lineno)
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        """Detect banned function/method calls: eval(), exec(), open(), etc."""
        call_name = self._resolve_call_name(node.func)
        if call_name:
            # Check direct banned calls
            if call_name in BANNED_CALLS or call_name.split(".")[-1] in BANNED_CALLS:
                self.violations.append(Violation(
                    category="disallowed_import",
                    description=f"Banned call '{call_name}' detected",
                    source_location=f"line {node.lineno}",
                    severity=ViolationSeverity.ERROR,
                ))
            # Check banned attribute calls
            if call_name in BANNED_ATTR_CALLS:
                self.violations.append(Violation(
                    category="disallowed_import",
                    description=f"Banned I/O call '{call_name}' detected",
                    source_location=f"line {node.lineno}",
                    severity=ViolationSeverity.ERROR,
                ))
            # Check clock access (hard failure)
            if call_name in CLOCK_CALLS:
                self.violations.append(Violation(
                    category="disallowed_import",
                    description=f"Clock access '{call_name}' violates determinism contract",
                    source_location=f"line {node.lineno}",
                    severity=ViolationSeverity.ERROR,
                ))
            # Check random calls (WARNING — checked later for random_seed)
            if call_name in RANDOM_CALLS:
                self.violations.append(Violation(
                    category="interface_conformance",
                    description=f"Random call '{call_name}' without verified random_seed parameter",
                    source_location=f"line {node.lineno}",
                    severity=ViolationSeverity.WARNING,
                ))
            # Check compile with exec mode
            if call_name == "compile":
                self._check_compile_exec_mode(node)
            # Check np.random namespace
            if "np.random" in call_name or "numpy.random" in call_name:
                self.violations.append(Violation(
                    category="interface_conformance",
                    description=f"numpy.random call '{call_name}' without verified random_seed",
                    source_location=f"line {node.lineno}",
                    severity=ViolationSeverity.WARNING,
                ))
        self.generic_visit(node)

    def _resolve_call_name(self, node: ast.expr) -> str | None:
        """Resolve a call target to a dotted name string."""
        if isinstance(node, ast.Name):
            # Resolve alias if known
            return self._aliases.get(node.id, node.id)
        if isinstance(node, ast.Attribute):
            value_name = self._resolve_call_name(node.value)
            if value_name:
                return f"{value_name}.{node.attr}"
        return None

    def _check_banned_import(self, module_name: str, lineno: int) -> None:
        """Check if a module name matches any banned import."""
        for banned in BANNED_IMPORTS:
            if module_name == banned or module_name.startswith(f"{banned}."):
                self.violations.append(Violation(
                    category="disallowed_import",
                    description=f"Banned import '{module_name}' detected",
                    source_location=f"line {lineno}",
                    severity=ViolationSeverity.ERROR,
                ))
                return

    def _check_forbidden_prefix(self, module_name: str, lineno: int) -> None:
        """Check if import targets src.live or src.backtest."""
        for prefix in FORBIDDEN_IMPORT_PREFIXES:
            if module_name == prefix or module_name.startswith(f"{prefix}."):
                self.violations.append(Violation(
                    category="disallowed_import",
                    description=f"Forbidden import from '{module_name}' (isolation boundary)",
                    source_location=f"line {lineno}",
                    severity=ViolationSeverity.ERROR,
                ))
                return

    def _check_compile_exec_mode(self, node: ast.Call) -> None:
        """Check if compile() is called with mode='exec'."""
        for kw in node.keywords:
            if kw.arg == "mode" and isinstance(kw.value, ast.Constant):
                if kw.value.value == "exec":
                    self.violations.append(Violation(
                        category="disallowed_import",
                        description="compile() with mode='exec' detected",
                        source_location=f"line {node.lineno}",
                        severity=ViolationSeverity.ERROR,
                    ))


def _scan_ast_security(source: str, file_path: str) -> list[Violation]:
    """Parse source and run the AST security visitor.

    Returns list of violations. If source has a syntax error,
    returns a single violation describing the parse failure.
    """
    try:
        tree = ast.parse(source, filename=file_path)
    except SyntaxError as exc:
        return [Violation(
            category="structural",
            description=f"Syntax error: {exc.msg} at line {exc.lineno}",
            source_location=f"file:{file_path} line {exc.lineno}",
            severity=ViolationSeverity.ERROR,
        )]

    visitor = _ASTSecurityVisitor()
    visitor.visit(tree)
    return visitor.violations


# ─── Structural Validation ───────────────────────────────────────────────────

def _attempt_instantiation(strategy_class: type) -> object | None:
    """Attempt to instantiate a strategy class.

    Tries no-args first, then empty dict as first positional argument.
    Returns instance on success, None on failure.
    """
    # Attempt 1: no arguments
    try:
        return strategy_class()
    except Exception:
        pass

    # Attempt 2: empty dict as first positional argument
    try:
        return strategy_class({})
    except Exception:
        return None


def _discover_parameter_schema(strategy_class: type) -> type | None:
    """Discover the companion Pydantic parameter schema.

    Checks in order:
    1. Nested class named 'Parameters' that is a BaseModel subclass
    2. Class attribute 'parameter_model' referencing a BaseModel subclass

    Returns the schema class or None if not found.
    """
    # Check nested class named Parameters
    nested = getattr(strategy_class, "Parameters", None)
    if nested is not None and isinstance(nested, type) and issubclass(nested, BaseModel):
        return nested

    # Check class attribute parameter_model
    param_model = getattr(strategy_class, "parameter_model", None)
    if param_model is not None and isinstance(param_model, type) and issubclass(param_model, BaseModel):
        return param_model

    return None


def _check_method_signature(
    strategy_class: type,
    method_name: str,
    expected_params: dict[str, type | None],
    expected_return: type | None,
) -> list[Violation]:
    """Verify method signature via inspect.signature and typing.get_type_hints."""
    violations: list[Violation] = []

    method = getattr(strategy_class, method_name, None)
    if method is None:
        violations.append(Violation(
            category="interface_conformance",
            description=f"Missing method '{method_name}'",
            source_location=f"{strategy_class.__name__}",
            severity=ViolationSeverity.ERROR,
        ))
        return violations

    try:
        hints = typing.get_type_hints(method)
    except Exception:
        hints = {}

    # Check parameter annotations
    for param_name, expected_type in expected_params.items():
        if expected_type is not None and param_name in hints:
            if hints[param_name] is not expected_type:
                violations.append(Violation(
                    category="interface_conformance",
                    description=(
                        f"Method '{method_name}' parameter '{param_name}' "
                        f"has type {hints.get(param_name)}, expected {expected_type}"
                    ),
                    source_location=f"{strategy_class.__name__}.{method_name}",
                    severity=ViolationSeverity.ERROR,
                ))

    # Check return annotation
    if expected_return is not None and "return" in hints:
        if hints["return"] is not expected_return:
            violations.append(Violation(
                category="interface_conformance",
                description=(
                    f"Method '{method_name}' return type is "
                    f"{hints.get('return')}, expected {expected_return}"
                ),
                source_location=f"{strategy_class.__name__}.{method_name}",
                severity=ViolationSeverity.ERROR,
            ))

    return violations


# ─── Public API ──────────────────────────────────────────────────────────────

def validate_strategy(strategy_class: type) -> ValidationResult:
    """Validate a strategy class against the BaseStrategy contract.

    Performs structural inspection: inheritance check, property value
    validation, method signature verification, and parameter schema
    discovery. Called from validate_strategy_module() or directly.

    Parameters
    ----------
    strategy_class : type
        The strategy class to validate.

    Returns
    -------
    ValidationResult
        Contains is_valid, strategy_name, and violations list.
    """
    violations: list[Violation] = []
    class_name = getattr(strategy_class, "__name__", "<unknown>")

    # Gate 1: Inheritance check
    if not issubclass(strategy_class, BaseStrategy):
        violations.append(Violation(
            category="structural",
            description=f"Class '{class_name}' does not inherit from BaseStrategy",
            source_location=class_name,
            severity=ViolationSeverity.ERROR,
        ))
        return ValidationResult(is_valid=False, strategy_name=class_name, violations=violations)

    # Gate 2: Instantiation attempt (early-exit on failure)
    instance = _attempt_instantiation(strategy_class)
    if instance is None:
        violations.append(Violation(
            category="structural",
            description=f"Cannot instantiate '{class_name}' (tried no-args and empty dict)",
            source_location=f"{class_name}.__init__",
            severity=ViolationSeverity.ERROR,
        ))
        # Log and return immediately — no further checks
        _log_violations(class_name, violations)
        return ValidationResult(is_valid=False, strategy_name=class_name, violations=violations)

    # Gate 3: Property value inspection
    violations.extend(_validate_properties(instance, class_name))

    # Gate 4: Method signature verification
    violations.extend(_check_method_signature(
        strategy_class, "generate_signals",
        expected_params={"data": pd.DataFrame},
        expected_return=dict,
    ))
    violations.extend(_check_method_signature(
        strategy_class, "on_fill",
        expected_params={"fill_event": dict},
        expected_return=type(None),  # canonical Python idiom for NoneType
    ))

    # Gate 5: Parameter schema discovery
    schema = _discover_parameter_schema(strategy_class)
    if schema is None:
        violations.append(Violation(
            category="structural",
            description="missing_parameter_schema: no Pydantic BaseModel found",
            source_location=class_name,
            severity=ViolationSeverity.ERROR,
        ))

    # Determine overall validity
    has_errors = any(v.severity == ViolationSeverity.ERROR for v in violations)
    _log_violations(class_name, violations)

    return ValidationResult(
        is_valid=not has_errors,
        strategy_name=class_name,
        violations=violations,
    )


def validate_strategy_module(module_path: Path) -> ValidationResult:
    """Validate a strategy module file: AST scan + class validation.

    Dynamically loads the Python file, discovers all BaseStrategy
    subclasses, and runs validate_strategy() on each.

    Parameters
    ----------
    module_path : Path
        Path to the .py strategy file.

    Returns
    -------
    ValidationResult
        Combined result for all discovered strategy classes.
        If the file cannot be loaded, returns is_valid=False with
        a single violation describing the failure.
    """
    file_path_str = str(module_path)

    # Gate 1: File existence
    if not module_path.exists():
        return ValidationResult(
            is_valid=False,
            strategy_name=file_path_str,
            violations=[Violation(
                category="structural",
                description=f"File not found: {file_path_str}",
                source_location=file_path_str,
                severity=ViolationSeverity.ERROR,
            )],
        )

    # Gate 2: Read source
    try:
        source = module_path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError) as exc:
        return ValidationResult(
            is_valid=False,
            strategy_name=file_path_str,
            violations=[Violation(
                category="structural",
                description=f"Cannot read file: {type(exc).__name__}: {exc}",
                source_location=file_path_str,
                severity=ViolationSeverity.ERROR,
            )],
        )

    # Gate 3: AST security scan (file-wide)
    ast_violations = _scan_ast_security(source, file_path_str)

    # Gate 4: Dynamic import
    try:
        spec = importlib.util.spec_from_file_location("_strategy_module", module_path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    except SyntaxError as exc:
        ast_violations.append(Violation(
            category="structural",
            description=f"SyntaxError during import: {exc.msg}",
            source_location=f"line {exc.lineno}",
            severity=ViolationSeverity.ERROR,
        ))
        return ValidationResult(
            is_valid=False, strategy_name=file_path_str, violations=ast_violations
        )
    except Exception as exc:
        ast_violations.append(Violation(
            category="structural",
            description=f"Import failed: {type(exc).__name__}: {exc}",
            source_location=file_path_str,
            severity=ViolationSeverity.ERROR,
        ))
        return ValidationResult(
            is_valid=False, strategy_name=file_path_str, violations=ast_violations
        )

    # Gate 5: Discover BaseStrategy subclasses
    strategy_classes = [
        obj for obj in vars(module).values()
        if isinstance(obj, type)
        and issubclass(obj, BaseStrategy)
        and obj is not BaseStrategy
    ]

    if not strategy_classes:
        ast_violations.append(Violation(
            category="structural",
            description="No BaseStrategy subclass found in module",
            source_location=file_path_str,
            severity=ViolationSeverity.ERROR,
        ))
        return ValidationResult(
            is_valid=False, strategy_name=file_path_str, violations=ast_violations
        )

    # Gate 6: Validate each discovered class
    all_violations = list(ast_violations)
    strategy_name = file_path_str

    for cls in strategy_classes:
        result = validate_strategy(cls)
        all_violations.extend(result.violations)
        strategy_name = result.strategy_name  # Use last class name

    has_errors = any(v.severity == ViolationSeverity.ERROR for v in all_violations)

    final_result = ValidationResult(
        is_valid=not has_errors,
        strategy_name=strategy_name,
        violations=all_violations,
    )

    # Log overall result
    logger.info(
        "[STRATEGY.EXEC] Validation %s for '%s': %d violation(s)",
        "PASSED" if final_result.is_valid else "FAILED",
        strategy_name,
        len(all_violations),
        extra={"domain": "[STRATEGY.EXEC]"},
    )

    return final_result


# ─── Private Helpers ─────────────────────────────────────────────────────────

def _validate_properties(instance: object, class_name: str) -> list[Violation]:
    """Validate property values on an instantiated strategy."""
    violations: list[Violation] = []

    # name property
    try:
        name_val = instance.name
    except Exception as exc:
        violations.append(Violation(
            category="structural",
            description=f"Property 'name' raised {type(exc).__name__}",
            source_location=f"{class_name}.name",
            severity=ViolationSeverity.ERROR,
        ))
        logger.error(
            "[STRATEGY.EXEC] Property 'name' raised exception on '%s': %s",
            class_name, exc,
            extra={"domain": "[STRATEGY.EXEC]"},
        )
    else:
        if not isinstance(name_val, str):
            violations.append(Violation(
                category="structural",
                description=f"Property 'name' returned {type(name_val).__name__}, expected str",
                source_location=f"{class_name}.name",
                severity=ViolationSeverity.ERROR,
            ))
        elif not (1 <= len(name_val) <= _NAME_MAX_LENGTH):
            violations.append(Violation(
                category="structural",
                description=f"Property 'name' length {len(name_val)} not in [1, 64]",
                source_location=f"{class_name}.name",
                severity=ViolationSeverity.ERROR,
            ))
        elif not _NAME_PATTERN.match(name_val):
            violations.append(Violation(
                category="structural",
                description=f"Property 'name' value '{name_val}' does not match [a-z][a-z0-9_]*",
                source_location=f"{class_name}.name",
                severity=ViolationSeverity.ERROR,
            ))

    # timeframe property
    try:
        tf_val = instance.timeframe
    except Exception as exc:
        violations.append(Violation(
            category="structural",
            description=f"Property 'timeframe' raised {type(exc).__name__}",
            source_location=f"{class_name}.timeframe",
            severity=ViolationSeverity.ERROR,
        ))
        logger.error(
            "[STRATEGY.EXEC] Property 'timeframe' raised exception on '%s': %s",
            class_name, exc,
            extra={"domain": "[STRATEGY.EXEC]"},
        )
    else:
        if tf_val not in VALID_TIMEFRAMES:
            violations.append(Violation(
                category="structural",
                description=f"Property 'timeframe' value '{tf_val}' not in TimeframeLiteral",
                source_location=f"{class_name}.timeframe",
                severity=ViolationSeverity.ERROR,
            ))

    # min_warmup_bars property
    try:
        warmup_val = instance.min_warmup_bars
    except Exception as exc:
        violations.append(Violation(
            category="structural",
            description=f"Property 'min_warmup_bars' raised {type(exc).__name__}",
            source_location=f"{class_name}.min_warmup_bars",
            severity=ViolationSeverity.ERROR,
        ))
        logger.error(
            "[STRATEGY.EXEC] Property 'min_warmup_bars' raised exception on '%s': %s",
            class_name, exc,
            extra={"domain": "[STRATEGY.EXEC]"},
        )
    else:
        if not isinstance(warmup_val, int):
            violations.append(Violation(
                category="structural",
                description=f"Property 'min_warmup_bars' returned {type(warmup_val).__name__}, expected int",
                source_location=f"{class_name}.min_warmup_bars",
                severity=ViolationSeverity.ERROR,
            ))
        elif warmup_val < 1:
            violations.append(Violation(
                category="structural",
                description=f"Property 'min_warmup_bars' value {warmup_val} < 1",
                source_location=f"{class_name}.min_warmup_bars",
                severity=ViolationSeverity.ERROR,
            ))

    return violations


def _log_violations(class_name: str, violations: list[Violation]) -> None:
    """Log each violation at appropriate level with [STRATEGY.EXEC] tag."""
    for v in violations:
        if v.severity == ViolationSeverity.ERROR:
            logger.warning(
                "[STRATEGY.EXEC] Violation [%s] %s: %s (%s)",
                v.severity, v.category, v.description, v.source_location,
                extra={"domain": "[STRATEGY.EXEC]"},
            )
        else:
            logger.warning(
                "[STRATEGY.EXEC] Violation [%s] %s: %s (%s)",
                v.severity, v.category, v.description, v.source_location,
                extra={"domain": "[STRATEGY.EXEC]"},
            )
```

### File: `src/strategy/__init__.py`

```python
"""Public API surface for the src.strategy package.

Re-exports all stable interfaces consumed by downstream modules.
Contains only imports and the __all__ declaration — no logic.
"""

from src.strategy.base import BaseStrategy, TimeframeLiteral
from src.strategy.models import SignalMetadata, SignalOutput
from src.strategy.validation_gate import (
    ValidationResult,
    validate_strategy,
    validate_strategy_module,
)


__all__: list[str] = [
    "BaseStrategy",
    "SignalMetadata",
    "SignalOutput",
    "TimeframeLiteral",
    "ValidationResult",
    "validate_strategy",
    "validate_strategy_module",
]
```

## Data Models

### SignalOutput Schema

| Field | Type | Constraint | Description |
|-------|------|-----------|-------------|
| `signal` | `int` | `ge=-1, le=1` | Trading direction: -1 (short), 0 (flat), 1 (long) |
| `confidence` | `float` | `ge=0.0, le=1.0` | Signal strength |
| `target_position_size` | `float` | `ge=0.0` | Desired position in absolute units |
| `metadata` | `SignalMetadata` | nested model | Required SL/TP + optional diagnostics |

### SignalMetadata Schema

| Field | Type | Constraint | Description |
|-------|------|-----------|-------------|
| `stop_loss_price` | `float` | `gt=0` | Protective stop-loss level |
| `take_profit_price` | `float` | `gt=0` | Take-profit target level |
| *(additional)* | `Any` | JSON-serializable | Strategy-specific diagnostics |

### ValidationResult Schema

| Field | Type | Description |
|-------|------|-------------|
| `is_valid` | `bool` | Overall pass/fail |
| `strategy_name` | `str` | Class name or file path |
| `violations` | `list[Violation]` | Itemised violation list |

### Violation Schema

| Field | Type | Values | Description |
|-------|------|--------|-------------|
| `category` | `str` | `"structural"`, `"disallowed_import"`, `"interface_conformance"` | Violation type |
| `description` | `str` | max 500 chars | Human-readable explanation |
| `source_location` | `str` | class/method + line | Where the violation was found |
| `severity` | `str` | `"ERROR"`, `"WARNING"` | Blocking vs advisory |

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system — essentially, a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*

### Property 1: ABC enforcement prevents incomplete instantiation

*For any* subclass of BaseStrategy that omits one or more abstract members (name, timeframe, min_warmup_bars, generate_signals, on_fill), attempting to instantiate it SHALL raise TypeError.

**Validates: Requirements 1.1**

### Property 2: Name property validation

*For any* string value returned by a strategy's `name` property, the validation gate SHALL accept it if and only if it matches the pattern `[a-z][a-z0-9_]*` and has length between 1 and 64 inclusive.

**Validates: Requirements 1.2, 6.2**

### Property 3: Timeframe validation

*For any* string value returned by a strategy's `timeframe` property, the validation gate SHALL accept it if and only if it is one of the six TimeframeLiteral values: "1 min", "5 mins", "15 mins", "1 hour", "4 hours", "1 day".

**Validates: Requirements 1.3, 2.2, 6.3**

### Property 4: min_warmup_bars validation

*For any* integer value returned by a strategy's `min_warmup_bars` property, the validation gate SHALL accept it if and only if it is an int with value >= 1.

**Validates: Requirements 1.4, 6.4**

### Property 5: Property exception handling

*For any* strategy whose property getter (name, timeframe, or min_warmup_bars) raises an exception during validation, the validation gate SHALL report an ERROR violation identifying the property name and exception type, and the strategy SHALL be rejected.

**Validates: Requirements 2.4, 6.10**

### Property 6: Parameter schema discovery

*For any* strategy class, the validation gate SHALL discover a Pydantic BaseModel subclass by checking (a) a nested class named `Parameters`, then (b) a class attribute named `parameter_model` — accepting the first match. If neither is found, the gate SHALL include a "missing_parameter_schema" violation and reject the strategy.

**Validates: Requirements 3.2, 3.3, 6.7**

### Property 7: Parameter validation enforcement

*For any* parameter dict that fails the strategy's companion Pydantic model validation, instantiating the strategy SHALL raise `pydantic.ValidationError` and prevent the instance from being created.

**Validates: Requirements 3.6**

### Property 8: SignalOutput validation

*For any* dict, SignalOutput.model_validate() SHALL accept it if and only if: signal is an int in {-1, 0, 1}, confidence is a float in [0.0, 1.0], target_position_size is a float >= 0.0, and metadata is a valid SignalMetadata instance. Type coercion SHALL be rejected (strict mode).

**Validates: Requirements 4.1, 4.2, 4.3, 4.4, 4.5**

### Property 9: SignalMetadata validation

*For any* dict, SignalMetadata.model_validate() SHALL accept it if and only if: stop_loss_price is a float > 0 and take_profit_price is a float > 0. Additional fields with any JSON-serializable values SHALL be accepted without affecting validation of the required fields.

**Validates: Requirements 5.1, 5.2, 5.3, 5.4, 5.5**

### Property 10: Inheritance check

*For any* class that does not inherit from BaseStrategy, the validation gate SHALL reject it with a "structural" violation and is_valid=False.

**Validates: Requirements 6.1**

### Property 11: AST security scan detects all banned patterns

*For any* Python source file containing one or more banned imports (subprocess, socket, ctypes, etc.), banned calls (eval, exec, open, __import__), forbidden module prefixes (src.live, src.backtest), I/O calls (pathlib read/write methods, requests, httpx), or clock access calls (datetime.now, time.time), the AST scanner SHALL detect and report each occurrence as a violation with the correct line number and category.

**Validates: Requirements 7.2, 7.3, 7.4, 11.3, 11.5**

### Property 12: AST parse handling

*For any* source file, if it contains a syntax error the AST scanner SHALL return a single violation with category "structural" describing the parse failure. If it parses successfully with zero violations, the scanner SHALL return an empty violations list.

**Validates: Requirements 7.5, 7.6**

### Property 13: ValidationResult correctness

*For any* strategy validation run, the returned ValidationResult SHALL have is_valid=True if and only if zero ERROR-severity violations exist. The result SHALL always contain the strategy class name and a (possibly empty) violations list.

**Validates: Requirements 8.1, 8.2**

### Property 14: Non-existent path handling

*For any* Path that does not exist on the filesystem, validate_strategy_module() SHALL return a ValidationResult with is_valid=False and a violation describing the file-not-found error, without raising an exception to the caller.

**Validates: Requirements 9.5**

### Property 15: Random seed warning

*For any* strategy source file containing calls to random.random(), random.randint(), random.choice(), random.uniform(), or np.random functions, the AST scanner SHALL report a WARNING-severity violation (not a hard failure) noting potential non-determinism.

**Validates: Requirements 11.4**

### Property 16: Violation severity classification

*For any* validation violation, the gate SHALL classify it as ERROR (blocking — prevents activation) or WARNING (advisory — logged but does not prevent activation). File load failures (SyntaxError, FileNotFoundError, UnicodeDecodeError) SHALL always be classified as ERROR with immediate return.

**Validates: Requirements 12.2, 12.3**

### Property 17: Instantiation attempt pattern

*For any* strategy class that cannot be instantiated with no arguments, the validation gate SHALL attempt instantiation with an empty dict as the first positional argument. If both attempts fail, the gate SHALL report an ERROR violation and stop all further validation for that strategy.

**Validates: Requirements 6.9**

### Property 18: Method signature verification

*For any* strategy class, the validation gate SHALL verify that generate_signals has a `data` parameter annotated as `pd.DataFrame` with return type `dict`, and on_fill has a `fill_event` parameter annotated as `dict` with return type `None`.

**Validates: Requirements 6.5, 6.6**

## Error Handling

### Error Classification Matrix

| Error Condition | Severity | Recovery Action | Propagation |
|----------------|----------|-----------------|-------------|
| File not found | ERROR | Return is_valid=False immediately | No exception to caller |
| Syntax error in source | ERROR | Return is_valid=False with parse error details | No exception to caller |
| UnicodeDecodeError | ERROR | Return is_valid=False immediately | No exception to caller |
| Import failure (any exception) | ERROR | Return is_valid=False with exception details | No exception to caller |
| Instantiation failure (both attempts) | ERROR | Stop validation for this class, return violations | No exception to caller |
| Property raises exception | ERROR | Record violation, continue checking other properties | No exception to caller |
| Invalid property value | ERROR | Record violation, continue checking | No exception to caller |
| Missing parameter schema | ERROR | Record violation, continue checking | No exception to caller |
| Banned import detected | ERROR | Record violation, continue AST scan | No exception to caller |
| Clock access detected | ERROR | Record violation, continue AST scan | No exception to caller |
| Random call without seed | WARNING | Record violation, continue | No exception to caller |
| Validation gate internal failure | ERROR | Fail-closed: reject ALL strategies | Log CRITICAL |

### Fail-Closed Semantics

If the validation gate's internal machinery fails (e.g., `importlib.util.spec_from_file_location` raises an unexpected error, or the AST visitor crashes), the system MUST fail-closed:

1. Catch the internal error
2. Log at CRITICAL level with `[STRATEGY.EXEC]` domain tag
3. Return `ValidationResult(is_valid=False)` with a violation describing the internal failure
4. The calling module (research.py or live.py) sees is_valid=False and blocks the strategy

This ensures no strategy can bypass validation by triggering an edge case in the gate itself.

## Testing Strategy

### Dual Testing Approach

This feature uses both unit tests and property-based tests for comprehensive coverage:

- **Property-based tests (Hypothesis)**: Verify universal properties across generated inputs — strategy names, timeframe values, signal dicts, AST patterns
- **Unit tests (pytest)**: Verify specific examples, edge cases, integration points, and logging behavior

### Property-Based Testing Configuration

- **Library**: Hypothesis (already present in project — see `.hypothesis/` directory)
- **Minimum iterations**: 100 per property test
- **Tag format**: `Feature: base-strategy-validation-gate, Property {N}: {description}`

### Test File Structure

```
tests/unit/strategy/
├── test_base.py                    # BaseStrategy ABC tests
├── test_models.py                  # SignalOutput/SignalMetadata tests
├── test_validation_gate.py         # validate_strategy() tests
├── test_validation_gate_module.py  # validate_strategy_module() tests
├── test_ast_scanner.py             # AST security scanner tests
└── conftest.py                     # Shared fixtures (strategy factories)
```

### Property Test Mapping

| Property | Test File | What Varies |
|----------|-----------|-------------|
| P1: ABC enforcement | test_base.py | Subsets of abstract members omitted |
| P2: Name validation | test_validation_gate.py | Random strings (valid/invalid patterns) |
| P3: Timeframe validation | test_validation_gate.py | Random strings vs valid literals |
| P4: min_warmup_bars | test_validation_gate.py | Random integers (positive/negative/zero) |
| P5: Property exceptions | test_validation_gate.py | Random exception types |
| P6: Schema discovery | test_validation_gate.py | Classes with/without nested Parameters |
| P7: Parameter validation | test_base.py | Random invalid parameter dicts |
| P8: SignalOutput | test_models.py | Random signal dicts (valid/invalid) |
| P9: SignalMetadata | test_models.py | Random metadata dicts |
| P10: Inheritance check | test_validation_gate.py | Random non-BaseStrategy classes |
| P11: AST security scan | test_ast_scanner.py | Source files with banned patterns |
| P12: AST parse handling | test_ast_scanner.py | Valid/invalid Python source |
| P13: ValidationResult | test_validation_gate.py | Various validation scenarios |
| P14: Non-existent path | test_validation_gate_module.py | Random non-existent paths |
| P15: Random seed warning | test_ast_scanner.py | Source with random calls |
| P16: Severity classification | test_validation_gate.py | Various violation types |
| P17: Instantiation pattern | test_validation_gate.py | Classes with various __init__ signatures |
| P18: Method signatures | test_validation_gate.py | Classes with correct/incorrect annotations |

### Unit Test Coverage Targets

- `src/strategy/base.py` — 100% line coverage
- `src/strategy/models.py` — 100% line coverage
- `src/strategy/validation_gate.py` — 100% line and branch coverage
- `src/strategy/__init__.py` — import smoke test

## Global System Integration Matrix

### Upstream Dependencies (What feeds INTO this feature)

| Source Module | Data Type | Delivery Mechanism | Format |
|--------------|-----------|-------------------|--------|
| `src/core/errors.py` | Exception types | Direct import | Python classes |
| `src/core/types.py` | `StrategyName` type alias | Direct import | Type alias |
| `src/core/logging.py` | Logger configuration | `logging.getLogger(__name__)` | stdlib logging |
| Strategy `.py` files | Source code | File read via `pathlib.Path` | Python source text |

### Downstream Dependencies (What CONSUMES this feature's output)

| Target Module | Data Type | Delivery Mechanism | Format |
|--------------|-----------|-------------------|--------|
| `research.py` | `ValidationResult` | Direct function call | Dataclass |
| `live.py` | `ValidationResult` | Direct function call | Dataclass |
| `src/live/execution.py` (future) | `SignalOutput` | Pydantic model_validate | Pydantic model |
| `src/backtest/` (future) | `BaseStrategy` subclasses | Polymorphic dispatch | ABC interface |
| `src/live/drift.py` (future) | Strategy `name` property | Property access | str |

### State Mutation Map

| State Store | Table/Key | Mutation Type | Trigger |
|-------------|-----------|---------------|---------|
| None | — | — | This feature is stateless — no DB writes |

This feature performs read-only validation. It does not persist state, write to databases, or mutate any external state. All results are returned as in-memory dataclass instances to the caller.

## Anti-Overengineering Compliance

### Scope Confirmation
- Initial target scope: 10 instruments (architecture does not preclude scaling)
- Maximum concurrent strategies: 10
- Single operator (no multi-tenant)
- Single broker (IBKR only)
- Deployment targets: Windows local host AND headless Linux VPS

### Technology Constraints Verified
- [x] Native host Python venv (no Docker, no containers)
- [x] Cross-platform compatible (no OS-specific code in this feature)
- [x] All paths use `pathlib.Path`
- [x] SQLite for persistence — N/A (this feature is stateless)
- [x] YAML for configuration — N/A (no config keys added)
- [x] asyncio for concurrency — N/A (validation is synchronous)
- [x] Single-process architecture
- [x] Direct Python imports for module communication
- [x] File-based logging via stdlib `logging`
- [x] Headless-capable (no GUI dependencies)

### Complexity Budget
- [x] No abstract factory patterns (single `validate_strategy` function)
- [x] No plugin discovery mechanisms (explicit function calls)
- [x] No generic middleware chains
- [x] No event bus abstractions
- [x] No ORM layers — N/A
- [x] No multi-broker abstractions
- [x] `BaseStrategy` ABC is architecturally mandated (exempt from single-implementation rule)

