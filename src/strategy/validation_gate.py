"""Validation Gate — structural inspection and AST security scanning.

Performs adversarial AST analysis on strategy source files and Pydantic-powered
structural inspection on strategy classes.  All validation happens ONCE at
load time — zero overhead on the runtime signal path.

Module build order
------------------
Task 5.1 — data structures (ViolationSeverity, Violation, ValidationResult) +
            banned-pattern constants + AST security visitor + _scan_ast_security.
Task 5.2 — structural validation helpers (_attempt_instantiation,
            _discover_parameter_schema, _check_method_signature,
            _validate_properties, _log_violations).
Task 5.3 — public API (validate_strategy, validate_strategy_module) + __all__.

Design notes
------------
* ``ValidationResult`` lives here (co-located with validation functions).
  ``models.py`` is reserved strictly for signal-path Pydantic schemas.
* The AST scan is file-wide — a strategy module has no business referencing
  dangerous APIs anywhere in the file, not just inside ``generate_signals()``.
* Fail-closed semantics: any internal machinery failure returns
  ``is_valid=False``.  The caller (``research.py`` / ``live.py``) never sees
  a raw exception from this module.
* ``_DENYLIST_VERSION`` is incremented whenever the banned-pattern sets change,
  giving the audit trail a forensic breadcrumb.

Requirements traced: 7.1-7.6, 8.1, 11.3, 11.4, 11.5, 12.2
"""

from __future__ import annotations

import ast
import importlib.abc
import importlib.machinery
import importlib.util
import logging
import typing
from dataclasses import dataclass, field
from pathlib import Path  # noqa: TC003  # used at runtime in function parameter types
from typing import TYPE_CHECKING

from pydantic import BaseModel


if TYPE_CHECKING:
    import types
    from collections.abc import Mapping

    import pandas as pd

from src.strategy.base import (
    NAME_MAX_LENGTH,
    NAME_PATTERN,
    VALID_TIMEFRAMES,
    BaseStrategy,
)
from src.strategy.base_universe import (
    MAX_UNIVERSE_SIZE,
    VALID_REBALANCE_FREQUENCIES,
    BaseUniverseStrategy,
)


logger = logging.getLogger(__name__)


# ── Violation severity constants ──────────────────────────────────────────────


class ViolationSeverity:
    """String constants for violation severity levels.

    Two levels only:
    - ERROR   — blocking; strategy is rejected and cannot be activated.
    - WARNING — advisory; strategy may still be activated but the issue is
                logged for operator review.
    """

    ERROR: str = "ERROR"
    WARNING: str = "WARNING"


# ── Core data structures ──────────────────────────────────────────────────────


@dataclass(frozen=True)
class Violation:
    """Immutable record of a single validation violation.

    Attributes
    ----------
    category:
        Broad class of the violation.  One of:
        ``"structural"``            — class shape, inheritance, or file I/O issue.
        ``"disallowed_import"``     — banned module, call, or attribute access.
        ``"interface_conformance"`` — method signature or property value mismatch.
    description:
        Human-readable explanation, max 500 characters.
    source_location:
        Where the violation was detected (e.g. ``"line 42"`` or
        ``"MyStrategy.generate_signals"``).
    severity:
        ``ViolationSeverity.ERROR`` or ``ViolationSeverity.WARNING``.
        Defaults to ERROR so that accidentally-unclassified violations are
        treated as blocking rather than silently permitting bad strategies.
    """

    category: str
    description: str
    source_location: str
    severity: str = ViolationSeverity.ERROR


# Forward-reference the constant so the dataclass default can reference it.
# _DENYLIST_VERSION is defined after the dataclass to keep the file readable,
# but the default_factory lambda captures it by name at call time (not at
# class-definition time), so the ordering is safe.


@dataclass
class ValidationResult:
    """Outcome of a full strategy validation run.

    Attributes
    ----------
    is_valid:
        ``True`` iff zero ERROR-severity violations were found.
        WARNING-only results are considered valid.
    strategy_name:
        The ``__name__`` of the strategy class, or the file path string when
        validating a whole module.
    violations:
        Ordered list of every violation found (may be empty).
    denylist_version:
        Snapshot of ``_DENYLIST_VERSION`` at the moment this result was
        created.  Stored in the audit trail so operators can detect whether
        a validation run used an outdated denylist.
    """

    is_valid: bool
    strategy_name: str
    violations: list[Violation] = field(default_factory=list)
    denylist_version: int = field(default_factory=lambda: _DENYLIST_VERSION)

    @property
    def has_errors(self) -> bool:
        """``True`` if at least one ERROR-severity violation exists."""
        return any(v.severity == ViolationSeverity.ERROR for v in self.violations)

    @property
    def has_warnings_only(self) -> bool:
        """``True`` if violations exist but every one is WARNING severity."""
        return bool(self.violations) and not self.has_errors


# ── Denylist version ──────────────────────────────────────────────────────────

_DENYLIST_VERSION: int = 2
"""Forensic version tag for the banned-pattern sets.

Increment this integer whenever any of the frozensets below
(BANNED_IMPORTS, BANNED_CALLS, BANNED_ATTR_CALLS, FORBIDDEN_IMPORT_PREFIXES,
CLOCK_CALLS, RANDOM_CALLS) are modified.  This value is embedded in every
``ValidationResult`` so that the audit DB can detect stale results produced
by an older version of the gate.
"""


# ── Banned-pattern constants ──────────────────────────────────────────────────

BANNED_IMPORTS: frozenset[str] = frozenset(
    {
        # Shell / process execution
        "os.system",
        "subprocess",
        # Raw networking
        "socket",
        # Unsafe memory / FFI
        "ctypes",
        # Process spawning
        "multiprocessing",
        # Uncontrolled external access
        "webbrowser",
        # Network exfiltration vectors
        "ftplib",
        "smtplib",
        "telnetlib",
        # Dynamic import bypass
        "importlib.import_module",
        # HTTP / async I/O libraries
        "requests",
        "httpx",
        "urllib",
        "aiohttp",
        "aiofiles",
    }
)
"""Modules whose mere import in a strategy file is an ERROR-level violation.

Checked against both ``import X`` and ``from X import ...`` statement forms.
"""

BANNED_CALLS: frozenset[str] = frozenset(
    {
        "eval",
        "exec",
        "__import__",
        "open",
    }
)
"""Built-in / global call names that must never appear in strategy code.

Detected as bare ``Name`` nodes (``eval(...)``) or as the final attribute
segment of a dotted call (``builtins.eval(...)``).
"""

BANNED_ATTR_CALLS: frozenset[str] = frozenset(
    {
        "os.system",
        "pathlib.Path.read_text",
        "pathlib.Path.write_text",
        "pathlib.Path.read_bytes",
        "pathlib.Path.write_bytes",
    }
)
"""Dotted ``object.method`` call patterns that constitute banned I/O operations.

Checked as fully-resolved attribute call chains.
"""

FORBIDDEN_IMPORT_PREFIXES: tuple[str, ...] = ("src.gateway", "src.execution", "src.backtest")
"""Module prefixes that strategies must never import from.

Enforces the architectural isolation boundary defined in ``architecture.md`` §4:
``src/strategy/`` must not import from ``src/gateway/``, ``src/execution/``, or ``src/backtest/``.
"""

CLOCK_CALLS: frozenset[str] = frozenset(
    {
        "datetime.now",
        "datetime.utcnow",
        "time.time",
        "time.perf_counter",
    }
)
"""Calls that access the system clock — an ERROR-level determinism violation.

``generate_signals()`` must be pure: same input → same output.  Any clock
access breaks this guarantee.
"""

RANDOM_CALLS: frozenset[str] = frozenset(
    {
        "random.random",
        "random.randint",
        "random.choice",
        "random.uniform",
    }
)
"""Random-number calls that produce a WARNING (not an ERROR).

These are not automatically forbidden — a strategy may legitimately use
randomness if it declares a ``random_seed`` parameter in its Pydantic schema.
The WARNING prompts the operator to verify that the schema includes that
parameter.  ``numpy.random`` calls are handled separately in the visitor.
"""


# ── AST security visitor ──────────────────────────────────────────────────────


class _ASTSecurityVisitor(ast.NodeVisitor):
    """AST visitor that performs a file-wide banned-pattern sweep.

    The sweep is intentionally file-wide — not scoped to individual
    functions.  A strategy module has no legitimate reason to reference
    dangerous APIs anywhere in the file.

    Usage::

        tree = ast.parse(source)
        visitor = _ASTSecurityVisitor()
        visitor.visit(tree)
        violations = visitor.violations

    Attributes
    ----------
    violations:
        Accumulated list of ``Violation`` instances detected during the walk.
    """

    def __init__(self) -> None:
        self.violations: list[Violation] = []
        # Maps local name → fully-qualified module name so that alias
        # resolution works: ``import subprocess as sp; sp.run(...)`` is
        # still caught.
        self._aliases: dict[str, str] = {}

    # ── Import visitors ───────────────────────────────────────────────────────

    def visit_Import(self, node: ast.Import) -> None:  # noqa: N802
        """Handle ``import X`` and ``import X as Y`` forms."""
        for alias in node.names:
            module_name = alias.name
            local_name = alias.asname if alias.asname else alias.name
            self._aliases[local_name] = module_name
            self._check_banned_import(module_name, node.lineno)
            self._check_forbidden_prefix(module_name, node.lineno)
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:  # noqa: N802
        """Handle ``from X import Y`` and ``from X import Y as Z`` forms."""
        module = node.module or ""
        for alias in node.names:
            full_name = f"{module}.{alias.name}" if module else alias.name
            local_name = alias.asname if alias.asname else alias.name
            self._aliases[local_name] = full_name
            # Check both the sub-name and the parent module independently
            # so ``from subprocess import run`` and ``from subprocess import *``
            # are both caught.
            self._check_banned_import(full_name, node.lineno)
            self._check_banned_import(module, node.lineno)
        self._check_forbidden_prefix(module, node.lineno)
        self.generic_visit(node)

    # ── Call visitor ─────────────────────────────────────────────────────────

    def visit_Call(self, node: ast.Call) -> None:  # noqa: N802
        """Handle function and method call nodes."""
        call_name = self._resolve_call_name(node.func)
        if call_name is not None:
            self._check_banned_call(call_name, node)
            self._check_banned_attr_call(call_name, node.lineno)
            self._check_clock_call(call_name, node.lineno)
            self._check_random_call(call_name, node.lineno)
            self._check_numpy_random_call(call_name, node.lineno)
            if call_name == "compile":
                self._check_compile_exec_mode(node)
        self.generic_visit(node)

    # ── Private helpers ───────────────────────────────────────────────────────

    def _resolve_call_name(self, node: ast.expr) -> str | None:
        """Recursively resolve a call target to a dotted name string.

        Returns ``None`` when the target is too dynamic to resolve
        (e.g. a subscript, a starred expression, or a nested call).
        """
        if isinstance(node, ast.Name):
            # Resolve through alias table: ``sp`` → ``subprocess``
            return self._aliases.get(node.id, node.id)
        if isinstance(node, ast.Attribute):
            value_name = self._resolve_call_name(node.value)
            if value_name is not None:
                return f"{value_name}.{node.attr}"
        return None

    def _check_banned_import(self, module_name: str, lineno: int) -> None:
        """Emit an ERROR violation if *module_name* matches a banned import."""
        if not module_name:
            return
        for banned in BANNED_IMPORTS:
            if module_name == banned or module_name.startswith(f"{banned}."):
                self.violations.append(
                    Violation(
                        category="disallowed_import",
                        description=f"Banned import '{module_name}' detected",
                        source_location=f"line {lineno}",
                        severity=ViolationSeverity.ERROR,
                    )
                )
                # Report once per import statement — stop scanning banned list.
                return

    def _check_forbidden_prefix(self, module_name: str, lineno: int) -> None:
        """Emit an ERROR violation if *module_name* violates isolation boundaries."""
        if not module_name:
            return
        for prefix in FORBIDDEN_IMPORT_PREFIXES:
            if module_name == prefix or module_name.startswith(f"{prefix}."):
                self.violations.append(
                    Violation(
                        category="disallowed_import",
                        description=f"Forbidden import from '{module_name}' (isolation boundary violation)",
                        source_location=f"line {lineno}",
                        severity=ViolationSeverity.ERROR,
                    )
                )
                return

    def _check_banned_call(self, call_name: str, node: ast.Call) -> None:
        """Emit an ERROR if the call is in BANNED_CALLS."""
        # Match the bare name (``eval``) or the final segment of a dotted
        # call (``builtins.eval``) — but NOT ``open`` inside ``pathlib.Path.open``
        # because that is already captured by BANNED_ATTR_CALLS.
        bare_name = call_name.split(".")[-1]
        if call_name in BANNED_CALLS or bare_name in BANNED_CALLS:
            self.violations.append(
                Violation(
                    category="disallowed_import",
                    description=f"Banned call '{call_name}' detected",
                    source_location=f"line {node.lineno}",
                    severity=ViolationSeverity.ERROR,
                )
            )

    def _check_banned_attr_call(self, call_name: str, lineno: int) -> None:
        """Emit an ERROR if the full dotted call name is in BANNED_ATTR_CALLS."""
        if call_name in BANNED_ATTR_CALLS:
            self.violations.append(
                Violation(
                    category="disallowed_import",
                    description=f"Banned I/O call '{call_name}' detected",
                    source_location=f"line {lineno}",
                    severity=ViolationSeverity.ERROR,
                )
            )

    def _check_clock_call(self, call_name: str, lineno: int) -> None:
        """Emit an ERROR if the call accesses the system clock."""
        if call_name in CLOCK_CALLS:
            self.violations.append(
                Violation(
                    category="disallowed_import",
                    description=f"Clock access '{call_name}' violates the determinism contract",
                    source_location=f"line {lineno}",
                    severity=ViolationSeverity.ERROR,
                )
            )

    def _check_random_call(self, call_name: str, lineno: int) -> None:
        """Emit a WARNING if the call uses ``random`` module functions."""
        if call_name in RANDOM_CALLS:
            self.violations.append(
                Violation(
                    category="interface_conformance",
                    description=(
                        f"Random call '{call_name}' may violate determinism — "
                        "verify that a 'random_seed' parameter exists in the parameter schema"
                    ),
                    source_location=f"line {lineno}",
                    severity=ViolationSeverity.WARNING,
                )
            )

    def _check_numpy_random_call(self, call_name: str, lineno: int) -> None:
        """Emit a WARNING if the call accesses ``numpy.random`` or ``np.random``."""
        if "np.random" in call_name or "numpy.random" in call_name:
            self.violations.append(
                Violation(
                    category="interface_conformance",
                    description=(
                        f"numpy.random call '{call_name}' may violate determinism — "
                        "verify that a 'random_seed' parameter exists in the parameter schema"
                    ),
                    source_location=f"line {lineno}",
                    severity=ViolationSeverity.WARNING,
                )
            )

    def _check_compile_exec_mode(self, node: ast.Call) -> None:
        """Emit an ERROR if ``compile()`` is invoked with ``mode='exec'``."""
        for kw in node.keywords:
            if kw.arg == "mode" and isinstance(kw.value, ast.Constant) and kw.value.value == "exec":
                self.violations.append(
                    Violation(
                        category="disallowed_import",
                        description="compile() with mode='exec' is a code-injection vector",
                        source_location=f"line {node.lineno}",
                        severity=ViolationSeverity.ERROR,
                    )
                )


# ── Public scanner function ───────────────────────────────────────────────────


def _scan_ast_security(source: str, file_path: str) -> list[Violation]:
    """Parse *source* and run the full AST banned-pattern sweep.

    This is the sole entry point for AST-level validation.  It is called by
    ``validate_strategy_module()`` (Task 5.3) before the module is imported
    dynamically.

    Parameters
    ----------
    source:
        Raw Python source text of the strategy file.
    file_path:
        Path string used for error messages and ``source_location`` fields.
        Does not need to exist on disk at call time.

    Returns
    -------
    list[Violation]
        Empty list if the source is clean.  A single structural ERROR violation
        if the source cannot be parsed.  Otherwise the full set of detected
        violations from the AST walk.
    """
    try:
        tree = ast.parse(source, filename=file_path)
    except SyntaxError as exc:
        # Unparseable source — return one structural violation and stop.
        lineno = exc.lineno if exc.lineno is not None else 0
        return [
            Violation(
                category="structural",
                description=f"Syntax error: {exc.msg} at line {lineno}",
                source_location=f"file:{file_path} line {lineno}",
                severity=ViolationSeverity.ERROR,
            )
        ]

    visitor = _ASTSecurityVisitor()
    visitor.visit(tree)
    return visitor.violations


# ── Structural validation helpers (Task 5.2) ──────────────────────────────────


def _attempt_instantiation(strategy_class: type, parameters: Mapping[str, object] | None = None) -> object | None:
    """Attempt to create an instance of *strategy_class*, with its *parameters* if they are known.

    Without them, two attempts are made in order:

    1. No-argument call — covers the common case where ``__init__`` takes
       only ``self`` or all parameters have defaults.
    2. Empty-dict positional argument — covers strategies whose ``__init__``
       accepts a ``params: dict`` argument with a ``{}`` default.

    Neither attempt is expected to succeed on the BaseStrategy ABC itself;
    this function is only called after the inheritance check (Gate 1) has
    confirmed the class is a concrete subclass.

    Parameters
    ----------
    strategy_class:
        The concrete ``BaseStrategy`` subclass to instantiate.

    Returns
    -------
    object | None
        The constructed instance, or ``None`` if both attempts raise.
    """
    if parameters:
        try:
            return strategy_class(dict(parameters))  # type: ignore[no-any-return]
        except Exception:  # reported by the caller
            return None

    # Attempt 1: no arguments
    try:
        return strategy_class()  # type: ignore[no-any-return]
    except Exception:  # noqa: S110  # intentional silent swallow — both attempts must not propagate
        pass

    # Attempt 2: empty dict as first positional argument
    try:
        return strategy_class({})  # type: ignore[no-any-return]
    except Exception:  # intentional silent swallow
        return None


def _discover_parameter_schema(strategy_class: type) -> type | None:
    """Locate the companion Pydantic parameter schema for *strategy_class*.

    Strategies must expose their tunable parameters as a Pydantic
    ``BaseModel`` subclass so that the gate can confirm one exists.
    Two locations are checked, in priority order:

    1. A **nested class** named ``Parameters`` that is a ``BaseModel``
       subclass::

           class MyStrategy(BaseStrategy):
               class Parameters(BaseModel):
                   fast_period: int = 10

    2. A **class-level attribute** named ``parameter_model`` that
       references a ``BaseModel`` subclass::

           class MyStrategy(BaseStrategy):
               parameter_model = MyStrategyParams

    Parameters
    ----------
    strategy_class:
        The strategy class whose parameter schema to discover.

    Returns
    -------
    type | None
        The ``BaseModel`` subclass if found, otherwise ``None``.
    """
    # Check 1: nested class named Parameters
    nested = getattr(strategy_class, "Parameters", None)
    if nested is not None and isinstance(nested, type) and issubclass(nested, BaseModel):
        return nested  # type: ignore[no-any-return]

    # Check 2: class attribute named parameter_model
    param_model = getattr(strategy_class, "parameter_model", None)
    if param_model is not None and isinstance(param_model, type) and issubclass(param_model, BaseModel):
        return param_model  # type: ignore[no-any-return]

    return None


def _check_method_signature(
    strategy_class: type,
    method_name: str,
    expected_params: dict[str, type | None],
    expected_return: type | None,
) -> list[Violation]:
    """Verify a method's type annotations match the BaseStrategy contract.

    Uses ``typing.get_type_hints()`` to resolve forward references and
    ``from __future__ import annotations`` strings.  If hint resolution
    fails for any reason the check degrades gracefully — an empty hints
    dict means the individual parameter/return checks simply do not fire,
    avoiding a false positive on unannotated but otherwise correct code.

    Only annotations that are *present* are compared.  A missing annotation
    is not itself a violation — that would penalise strategies that follow
    Python's type-hint-optional style.  The gate checks *wrong* annotations,
    not *absent* ones.

    Parameters
    ----------
    strategy_class:
        The class that owns the method under inspection.
    method_name:
        Name of the method to inspect (e.g. ``"generate_signals"``).
    expected_params:
        Mapping of ``param_name → expected_type``.  A ``None`` value means
        "skip the type check for this parameter".
    expected_return:
        Expected return type annotation, or ``None`` to skip the check.
        Use ``type(None)`` for methods that should return ``None``.

    Returns
    -------
    list[Violation]
        Empty list if all present annotations match.  One ERROR violation
        per mismatch or per missing method.
    """
    violations: list[Violation] = []

    method = getattr(strategy_class, method_name, None)
    if method is None:
        violations.append(
            Violation(
                category="interface_conformance",
                description=f"Missing method '{method_name}'",
                source_location=strategy_class.__name__,
                severity=ViolationSeverity.ERROR,
            )
        )
        return violations

    # Graceful degradation: if hint resolution fails, skip type checks.
    try:
        hints = typing.get_type_hints(method)
    except Exception:
        hints = {}

    # Validate annotated parameter types (only those present in hints).
    for param_name, expected_type in expected_params.items():
        if expected_type is None or param_name not in hints:
            continue
        actual_type = hints[param_name]
        if actual_type is not expected_type and actual_type != expected_type:
            violations.append(
                Violation(
                    category="interface_conformance",
                    description=(
                        f"Method '{method_name}' parameter '{param_name}' "
                        f"has type {actual_type!r}, expected {expected_type!r}"
                    ),
                    source_location=f"{strategy_class.__name__}.{method_name}",
                    severity=ViolationSeverity.ERROR,
                )
            )

    # Validate return type annotation (only if present in hints).
    if expected_return is not None and "return" in hints:
        actual_return = hints["return"]
        if actual_return is not expected_return:
            violations.append(
                Violation(
                    category="interface_conformance",
                    description=(
                        f"Method '{method_name}' return type is {actual_return!r}, expected {expected_return!r}"
                    ),
                    source_location=f"{strategy_class.__name__}.{method_name}",
                    severity=ViolationSeverity.ERROR,
                )
            )

    return violations


def _validate_properties(instance: object, class_name: str) -> list[Violation]:
    """Validate the property values on an already-instantiated strategy.

    Each of the three mandatory properties is accessed inside its own
    try/except block so that an exception in one property does not
    prevent the others from being inspected.

    Checks (per property):

    * ``name`` — must be a ``str``, length 1-64, matching ``[a-z][a-z0-9_]*``.
    * ``timeframe`` — must be a value in ``VALID_TIMEFRAMES``.
    * ``min_warmup_bars`` — must be an ``int`` with value >= 1.
      Note: ``bool`` is a subclass of ``int`` in Python; a ``True``/``False``
      return is treated as the integer 1/0 by ``isinstance`` but is explicitly
      excluded because it is almost certainly an authoring error.

    Parameters
    ----------
    instance:
        A successfully-constructed strategy instance.
    class_name:
        The ``__name__`` of the strategy class, used in violation messages.

    Returns
    -------
    list[Violation]
        Zero or more ERROR violations.  An exception mid-property is itself
        recorded as an ERROR and counts toward ``has_errors``.
    """
    violations: list[Violation] = []

    # ── name ────────────────────────────────────────────────────────────────
    try:
        name_val = instance.name  # type: ignore[attr-defined]
    except Exception as exc:
        violations.append(
            Violation(
                category="structural",
                description=f"Property 'name' raised {type(exc).__name__}: {exc}",
                source_location=f"{class_name}.name",
                severity=ViolationSeverity.ERROR,
            )
        )
        logger.error(
            "[STRATEGY.EXEC] Property 'name' raised exception on '%s': %s",
            class_name,
            exc,
            extra={"domain": "[STRATEGY.EXEC]"},
        )
    else:
        if not isinstance(name_val, str):
            violations.append(
                Violation(
                    category="structural",
                    description=f"Property 'name' returned {type(name_val).__name__!r}, expected str",
                    source_location=f"{class_name}.name",
                    severity=ViolationSeverity.ERROR,
                )
            )
        elif not (1 <= len(name_val) <= NAME_MAX_LENGTH):
            violations.append(
                Violation(
                    category="structural",
                    description=(f"Property 'name' length {len(name_val)} is not in [1, {NAME_MAX_LENGTH}]"),
                    source_location=f"{class_name}.name",
                    severity=ViolationSeverity.ERROR,
                )
            )
        elif not NAME_PATTERN.match(name_val):
            violations.append(
                Violation(
                    category="structural",
                    description=(
                        f"Property 'name' value {name_val!r} does not match "
                        r"pattern [a-z][a-z0-9_]*"
                    ),
                    source_location=f"{class_name}.name",
                    severity=ViolationSeverity.ERROR,
                )
            )

    # ── timeframe ────────────────────────────────────────────────────────────
    try:
        tf_val = instance.timeframe  # type: ignore[attr-defined]
    except Exception as exc:
        violations.append(
            Violation(
                category="structural",
                description=f"Property 'timeframe' raised {type(exc).__name__}: {exc}",
                source_location=f"{class_name}.timeframe",
                severity=ViolationSeverity.ERROR,
            )
        )
        logger.error(
            "[STRATEGY.EXEC] Property 'timeframe' raised exception on '%s': %s",
            class_name,
            exc,
            extra={"domain": "[STRATEGY.EXEC]"},
        )
    else:
        if tf_val not in VALID_TIMEFRAMES:
            violations.append(
                Violation(
                    category="structural",
                    description=(
                        f"Property 'timeframe' value {tf_val!r} is not in TimeframeLiteral "
                        f"(valid: {sorted(VALID_TIMEFRAMES)!r})"
                    ),
                    source_location=f"{class_name}.timeframe",
                    severity=ViolationSeverity.ERROR,
                )
            )

    # ── min_warmup_bars ───────────────────────────────────────────────────────
    try:
        warmup_val = instance.min_warmup_bars  # type: ignore[attr-defined]
    except Exception as exc:
        violations.append(
            Violation(
                category="structural",
                description=f"Property 'min_warmup_bars' raised {type(exc).__name__}: {exc}",
                source_location=f"{class_name}.min_warmup_bars",
                severity=ViolationSeverity.ERROR,
            )
        )
        logger.error(
            "[STRATEGY.EXEC] Property 'min_warmup_bars' raised exception on '%s': %s",
            class_name,
            exc,
            extra={"domain": "[STRATEGY.EXEC]"},
        )
    else:
        # Explicitly exclude bool: True == 1 but returning True from
        # min_warmup_bars is almost certainly an authoring mistake.
        if not isinstance(warmup_val, int) or isinstance(warmup_val, bool):
            violations.append(
                Violation(
                    category="structural",
                    description=(f"Property 'min_warmup_bars' returned {type(warmup_val).__name__!r}, expected int"),
                    source_location=f"{class_name}.min_warmup_bars",
                    severity=ViolationSeverity.ERROR,
                )
            )
        elif warmup_val < 1:
            violations.append(
                Violation(
                    category="structural",
                    description=f"Property 'min_warmup_bars' value {warmup_val} is < 1",
                    source_location=f"{class_name}.min_warmup_bars",
                    severity=ViolationSeverity.ERROR,
                )
            )

    return violations


def _validate_universe_properties(instance: object, class_name: str) -> list[Violation]:
    """Validate property values for a ``BaseUniverseStrategy`` instance."""
    violations: list[Violation] = []
    violations.extend(_validate_universe_name_prop(instance, class_name))
    violations.extend(_validate_universe_symbols_prop(instance, class_name))
    violations.extend(_validate_universe_frequency_prop(instance, class_name))
    violations.extend(_validate_universe_warmup_prop(instance, class_name))
    return violations


def _validate_universe_name_prop(instance: object, class_name: str) -> list[Violation]:
    """Validate the ``name`` property on a universe strategy instance."""
    violations: list[Violation] = []
    try:
        name_val = instance.name  # type: ignore[attr-defined]
    except Exception as exc:
        violations.append(
            Violation(
                category="structural",
                description=f"Property 'name' raised {type(exc).__name__}: {exc}",
                source_location=f"{class_name}.name",
                severity=ViolationSeverity.ERROR,
            )
        )
        return violations

    if not isinstance(name_val, str):
        violations.append(
            Violation(
                category="structural",
                description=f"Property 'name' returned {type(name_val).__name__!r}, expected str",
                source_location=f"{class_name}.name",
                severity=ViolationSeverity.ERROR,
            )
        )
    elif not (1 <= len(name_val) <= NAME_MAX_LENGTH):
        violations.append(
            Violation(
                category="structural",
                description=f"Property 'name' length {len(name_val)} is not in [1, {NAME_MAX_LENGTH}]",
                source_location=f"{class_name}.name",
                severity=ViolationSeverity.ERROR,
            )
        )
    elif not NAME_PATTERN.match(name_val):
        violations.append(
            Violation(
                category="structural",
                description=f"Property 'name' value {name_val!r} does not match pattern [a-z][a-z0-9_]*",
                source_location=f"{class_name}.name",
                severity=ViolationSeverity.ERROR,
            )
        )
    return violations


def _validate_universe_symbols_prop(instance: object, class_name: str) -> list[Violation]:
    """Validate the ``universe_symbols`` property on a universe strategy instance."""
    violations: list[Violation] = []
    try:
        symbols = instance.universe_symbols  # type: ignore[attr-defined]
    except Exception as exc:
        violations.append(
            Violation(
                category="structural",
                description=f"Property 'universe_symbols' raised {type(exc).__name__}: {exc}",
                source_location=f"{class_name}.universe_symbols",
                severity=ViolationSeverity.ERROR,
            )
        )
        return violations

    if not isinstance(symbols, list):
        violations.append(
            Violation(
                category="structural",
                description=f"Property 'universe_symbols' returned {type(symbols).__name__!r}, expected list",
                source_location=f"{class_name}.universe_symbols",
                severity=ViolationSeverity.ERROR,
            )
        )
    elif not (1 <= len(symbols) <= MAX_UNIVERSE_SIZE):
        violations.append(
            Violation(
                category="structural",
                description=f"Property 'universe_symbols' has {len(symbols)} elements, need 1-{MAX_UNIVERSE_SIZE}",
                source_location=f"{class_name}.universe_symbols",
                severity=ViolationSeverity.ERROR,
            )
        )
    elif not all(isinstance(s, str) and len(s) > 0 for s in symbols):
        violations.append(
            Violation(
                category="structural",
                description="Property 'universe_symbols' contains non-string or empty elements",
                source_location=f"{class_name}.universe_symbols",
                severity=ViolationSeverity.ERROR,
            )
        )
    return violations


def _validate_universe_frequency_prop(instance: object, class_name: str) -> list[Violation]:
    """Validate the ``rebalance_frequency`` property on a universe strategy instance."""
    violations: list[Violation] = []
    try:
        freq_val = instance.rebalance_frequency  # type: ignore[attr-defined]
    except Exception as exc:
        violations.append(
            Violation(
                category="structural",
                description=f"Property 'rebalance_frequency' raised {type(exc).__name__}: {exc}",
                source_location=f"{class_name}.rebalance_frequency",
                severity=ViolationSeverity.ERROR,
            )
        )
        return violations

    if freq_val not in VALID_REBALANCE_FREQUENCIES:
        violations.append(
            Violation(
                category="structural",
                description=(
                    f"Property 'rebalance_frequency' value {freq_val!r} is not in "
                    f"{sorted(VALID_REBALANCE_FREQUENCIES)!r}"
                ),
                source_location=f"{class_name}.rebalance_frequency",
                severity=ViolationSeverity.ERROR,
            )
        )
    return violations


def _validate_universe_warmup_prop(instance: object, class_name: str) -> list[Violation]:
    """Validate the ``min_warmup_bars`` property on a universe strategy instance."""
    violations: list[Violation] = []
    try:
        warmup_val = instance.min_warmup_bars  # type: ignore[attr-defined]
    except Exception as exc:
        violations.append(
            Violation(
                category="structural",
                description=f"Property 'min_warmup_bars' raised {type(exc).__name__}: {exc}",
                source_location=f"{class_name}.min_warmup_bars",
                severity=ViolationSeverity.ERROR,
            )
        )
        return violations

    if not isinstance(warmup_val, int) or isinstance(warmup_val, bool):
        violations.append(
            Violation(
                category="structural",
                description=f"Property 'min_warmup_bars' returned {type(warmup_val).__name__!r}, expected int",
                source_location=f"{class_name}.min_warmup_bars",
                severity=ViolationSeverity.ERROR,
            )
        )
    elif warmup_val < 1:
        violations.append(
            Violation(
                category="structural",
                description=f"Property 'min_warmup_bars' value {warmup_val} is < 1",
                source_location=f"{class_name}.min_warmup_bars",
                severity=ViolationSeverity.ERROR,
            )
        )
    return violations


def _log_violations(class_name: str, violations: list[Violation]) -> None:  # noqa: ARG001
    """Emit one structured log line per violation.

    All violations are logged at WARNING level regardless of severity so
    they surface in operator logs without crashing the process.  The
    severity string is included in the message body for filtering.

    Domain tag ``[STRATEGY.EXEC]`` is included on every log call per
    ``system_standards.md`` Section 6 (Domain Tag Registry).

    Parameters
    ----------
    class_name:
        The ``__name__`` of the strategy class being validated.
    violations:
        Violations accumulated so far for this class.
    """
    for v in violations:
        logger.warning(
            "[STRATEGY.EXEC] Violation [%s] %s: %s (%s)",
            v.severity,
            v.category,
            v.description,
            v.source_location,
            extra={"domain": "[STRATEGY.EXEC]"},
        )


# ── Public API (Task 5.3) ─────────────────────────────────────────────────────

__all__: list[str] = [
    "ValidationResult",
    "Violation",
    "ViolationSeverity",
    "load_strategy_class",
    "load_strategy_source",
    "validate_strategy",
    "validate_strategy_module",
    "validate_strategy_source",
    "verify_strategy_determinism",
    "verify_universe_strategy_determinism",
]


def load_strategy_class(module_path: Path) -> type:
    """Load a strategy module and return the first ``BaseStrategy`` subclass.

    Lightweight loader for contexts that need the strategy class without full
    validation (backtesting, correlation analysis, stress testing, CLI commands).
    For full AST security scanning and structural validation, use
    ``validate_strategy_module()`` instead.

    The three-step pattern (``spec_from_file_location`` → ``module_from_spec``
    → ``exec_module`` → class discovery) is consolidated here so that all
    consumers share a single code path.

    Parameters
    ----------
    module_path:
        ``pathlib.Path`` pointing at the ``.py`` file containing a
        ``BaseStrategy`` subclass.

    Returns
    -------
    type
        The first ``BaseStrategy`` subclass found in the module's namespace.

    Raises
    ------
    FileNotFoundError
        If ``module_path`` does not exist.
    ImportError
        If the module cannot be loaded (spec creation failure, syntax error,
        or any exception during ``exec_module``).
    TypeError
        If no ``BaseStrategy`` subclass is found in the loaded module.
    """
    if not module_path.exists():
        msg = f"Strategy file not found: {module_path}"
        raise FileNotFoundError(msg)
    try:
        source = module_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        msg = f"Failed to read strategy module '{module_path}': {type(exc).__name__}: {exc}"
        raise ImportError(msg) from exc
    return load_strategy_source(source, str(module_path))


class _TextLoader(importlib.abc.InspectLoader):
    """Loads a module from its text."""

    def __init__(self, source: str, origin: str) -> None:
        self._source, self._origin = source, origin

    def get_source(self, fullname: str) -> str:  # noqa: ARG002
        return self._source

    def get_filename(self, fullname: str) -> str:  # noqa: ARG002
        """Shown in tracebacks."""
        return self._origin

    def get_code(self, fullname: str) -> types.CodeType:  # noqa: ARG002
        return self.source_to_code(self._source, self._origin)


def load_strategy_source(source: str, origin: str) -> type:
    """The first strategy class in the text of a module. *origin* names it in messages.

    Raises ``ImportError`` if the text cannot be run, and ``TypeError`` if there is no strategy in it.
    """
    loader = _TextLoader(source, origin)
    module = importlib.util.module_from_spec(importlib.machinery.ModuleSpec("_strategy_loader", loader, origin=origin))
    module.__file__ = origin
    try:
        loader.exec_module(module)
    except Exception as exc:
        msg = f"Failed to import strategy module '{origin}': {type(exc).__name__}: {exc}"
        raise ImportError(msg) from exc

    strategy_classes: list[type] = [
        obj
        for obj in vars(module).values()
        if isinstance(obj, type)
        and (
            (issubclass(obj, BaseStrategy) and obj is not BaseStrategy)
            or (issubclass(obj, BaseUniverseStrategy) and obj is not BaseUniverseStrategy)
        )
    ]
    if not strategy_classes:
        msg = f"No BaseStrategy or BaseUniverseStrategy subclass found in {origin}"
        raise TypeError(msg)

    return strategy_classes[0]


def validate_strategy(strategy_class: type, parameters: Mapping[str, object] | None = None) -> ValidationResult:
    """Validate a single strategy class against the full BaseStrategy contract.

    Executes five sequential gates.  The first gate that produces an ERROR
    violation for a structural reason (inheritance, instantiation) causes an
    immediate return — subsequent gates would have nothing meaningful to
    inspect.  Property and signature checks continue independently even if
    one gate finds a violation, so operators see all issues in a single run.

    Gates
    -----
    1. **Inheritance** — class must be a ``BaseStrategy`` subclass.
    2. **Instantiation** — ``_attempt_instantiation`` must succeed; on failure
       the result is returned immediately (early-exit).
    3. **Property values** — ``_validate_properties`` checks name, timeframe,
       and min_warmup_bars independently.
    4. **Method signatures** — ``_check_method_signature`` for
       ``generate_signals`` and ``on_fill``.
    5. **Parameter schema** — ``_discover_parameter_schema`` must find a
       ``BaseModel`` subclass.

    Any internal exception inside this function is caught and returned as an
    ERROR violation — fail-closed semantics guaranteed.

    Parameters
    ----------
    strategy_class:
        The class object to validate.  Must be a type (not an instance).
    parameters:
        All parameters it will run with, if they are known.  Its properties
        may depend on them.

    Returns
    -------
    ValidationResult
        ``is_valid=True`` iff zero ERROR violations were produced across all
        gates.  ``strategy_name`` is the class ``__name__`` (or
        ``"<unknown>"`` if the class has no ``__name__``).
    """
    import pandas as pd  # local import — pandas is heavy; only load when validating

    violations: list[Violation] = []
    class_name: str = getattr(strategy_class, "__name__", "<unknown>")

    try:
        # ── Gate 1: Inheritance ───────────────────────────────────────────────
        is_base = isinstance(strategy_class, type) and issubclass(strategy_class, BaseStrategy)
        is_universe = isinstance(strategy_class, type) and issubclass(strategy_class, BaseUniverseStrategy)
        if not (is_base or is_universe):
            violations.append(
                Violation(
                    category="structural",
                    description=f"Class '{class_name}' does not inherit from BaseStrategy or BaseUniverseStrategy",
                    source_location=class_name,
                    severity=ViolationSeverity.ERROR,
                )
            )
            _log_violations(class_name, violations)
            return ValidationResult(
                is_valid=False,
                strategy_name=class_name,
                violations=violations,
            )

        # ── Gate 2: Instantiation (early-exit on failure) ────────────────────
        instance = _attempt_instantiation(strategy_class, parameters)
        if instance is None:
            violations.append(
                Violation(
                    category="structural",
                    description=(f"Cannot instantiate '{class_name}' (tried no-args and empty-dict; both raised)"),
                    source_location=f"{class_name}.__init__",
                    severity=ViolationSeverity.ERROR,
                )
            )
            _log_violations(class_name, violations)
            return ValidationResult(
                is_valid=False,
                strategy_name=class_name,
                violations=violations,
            )

        # ── Gate 3: Property value inspection ────────────────────────────────
        if is_universe:
            violations.extend(_validate_universe_properties(instance, class_name))
        else:
            violations.extend(_validate_properties(instance, class_name))

        # ── Gate 4: Method signature verification ────────────────────────────
        if is_universe:
            violations.extend(
                _check_method_signature(
                    strategy_class,
                    "generate_portfolio",
                    expected_params={"universe_data": dict},
                    expected_return=None,
                )
            )
        else:
            violations.extend(
                _check_method_signature(
                    strategy_class,
                    "generate_signals",
                    expected_params={"data": pd.DataFrame},
                    expected_return=dict,
                )
            )
        violations.extend(
            _check_method_signature(
                strategy_class,
                "on_fill",
                expected_params={"fill_event": dict[str, object]},
                expected_return=type(None),  # NoneType — canonical idiom
            )
        )

        # ── Gate 5: Parameter schema discovery ───────────────────────────────
        # Universe strategies use self.parameters dict directly — schema
        # discovery is only required for single-symbol BaseStrategy subclasses.
        if not is_universe:
            schema = _discover_parameter_schema(strategy_class)
            if schema is None:
                violations.append(
                    Violation(
                        category="structural",
                        description=(
                            "missing_parameter_schema: no Pydantic BaseModel subclass found "
                            "(checked 'Parameters' nested class and 'parameter_model' attribute)"
                        ),
                        source_location=class_name,
                        severity=ViolationSeverity.ERROR,
                    )
                )

    except Exception as exc:
        # Fail-closed: any unexpected gate machinery failure → ERROR violation.
        violations.append(
            Violation(
                category="structural",
                description=(f"Internal validation error: {type(exc).__name__}: {exc}"),
                source_location=class_name,
                severity=ViolationSeverity.ERROR,
            )
        )
        logger.critical(
            "[STRATEGY.EXEC] Validation gate internal failure for '%s': %s",
            class_name,
            exc,
            exc_info=True,
            extra={"domain": "[STRATEGY.EXEC]"},
        )

    has_errors = any(v.severity == ViolationSeverity.ERROR for v in violations)
    _log_violations(class_name, violations)

    return ValidationResult(
        is_valid=not has_errors,
        strategy_name=class_name,
        violations=violations,
    )


def validate_strategy_module(module_path: Path) -> ValidationResult:
    """Validate a strategy source file: AST scan then per-class validation.

    Executes six sequential gates.  Gates 1-4 deal with the file and module
    level; gates 5-6 descend into individual strategy classes.

    Gates
    -----
    1. **File existence** — ``module_path.exists()`` must be ``True``.
    2. **Source read** — UTF-8 text read must succeed.
    3. **AST security scan** — ``_scan_ast_security`` runs file-wide; any
       violations are collected but do NOT block the import attempt so that
       the caller receives a full picture.
    4. **Dynamic import** — ``importlib.util`` executes the module; import
       failures are fatal (``is_valid=False``).
    5. **Class discovery** — at least one ``BaseStrategy`` subclass (not
       ``BaseStrategy`` itself) must exist in the module's namespace.
    6. **Per-class validation** — ``validate_strategy()`` is called on each
       discovered class; all resulting violations are merged into the final
       ``ValidationResult``.

    Any internal exception inside this function is caught and returned as an
    ERROR violation — fail-closed semantics guaranteed.

    Parameters
    ----------
    module_path:
        ``pathlib.Path`` pointing at the ``.py`` file to validate.

    Returns
    -------
    ValidationResult
        ``is_valid=True`` iff zero ERROR violations exist across the AST scan
        and all per-class validation results.  ``strategy_name`` reflects the
        last discovered class name, or the file path string when no class is
        found / the file cannot be imported.
    """
    file_path_str: str = str(module_path)
    try:
        if not module_path.exists():
            problem = f"File not found: {file_path_str}"
        else:
            return validate_strategy_source(module_path.read_text(encoding="utf-8"), file_path_str)
    except (OSError, UnicodeDecodeError) as exc:
        problem = f"Cannot read file: {type(exc).__name__}: {exc}"
    return ValidationResult(
        is_valid=False,
        strategy_name=file_path_str,
        violations=[
            Violation(
                category="structural",
                description=problem,
                source_location=file_path_str,
                severity=ViolationSeverity.ERROR,
            )
        ],
    )


def validate_strategy_source(
    source: str, origin: str, parameters: Mapping[str, object] | None = None
) -> ValidationResult:
    """Gates 3 to 6 of ``validate_strategy_module()`` for the text of a module.

    *origin* names it in messages, *parameters* are those it will run with.
    """
    file_path_str = origin
    accumulated: list[Violation] = []

    try:
        # ── Gate 3: AST security scan (file-wide) ────────────────────────────
        # Violations collected here are carried forward even when the import
        # succeeds — the caller sees the complete picture in one result.
        accumulated.extend(_scan_ast_security(source, file_path_str))

        # If the AST scan detected a syntax error we cannot import either;
        # return immediately with the parse violation.
        if any(v.category == "structural" and "syntax" in v.description.lower() for v in accumulated):
            return ValidationResult(
                is_valid=False,
                strategy_name=file_path_str,
                violations=accumulated,
            )

        # ── Gate 4+5: Dynamic import + class discovery ─────────────────────
        # Delegated to load_strategy_class() — the shared lightweight loader.
        # Errors are caught and translated to Violation records.
        try:
            strategy_classes = [load_strategy_source(source, origin)]
        except ImportError as exc:
            accumulated.append(
                Violation(
                    category="structural",
                    description=f"Import failed: {exc}",
                    source_location=file_path_str,
                    severity=ViolationSeverity.ERROR,
                )
            )
            return ValidationResult(
                is_valid=False,
                strategy_name=file_path_str,
                violations=accumulated,
            )
        except TypeError:
            accumulated.append(
                Violation(
                    category="structural",
                    description="No BaseStrategy or BaseUniverseStrategy subclass found in module",
                    source_location=file_path_str,
                    severity=ViolationSeverity.ERROR,
                )
            )
            return ValidationResult(
                is_valid=False,
                strategy_name=file_path_str,
                violations=accumulated,
            )

        # ── Gate 6: Per-class validation ─────────────────────────────────────
        strategy_name: str = file_path_str
        for cls in strategy_classes:
            result = validate_strategy(cls, parameters)
            accumulated.extend(result.violations)
            strategy_name = result.strategy_name  # last class name wins

    except Exception as exc:
        # Fail-closed: any unexpected machinery failure → ERROR violation.
        accumulated.append(
            Violation(
                category="structural",
                description=f"Internal validation error: {type(exc).__name__}: {exc}",
                source_location=file_path_str,
                severity=ViolationSeverity.ERROR,
            )
        )
        logger.critical(
            "[STRATEGY.EXEC] validate_strategy_source internal failure for '%s': %s",
            file_path_str,
            exc,
            exc_info=True,
            extra={"domain": "[STRATEGY.EXEC]"},
        )
        return ValidationResult(
            is_valid=False,
            strategy_name=file_path_str,
            violations=accumulated,
        )

    has_errors = any(v.severity == ViolationSeverity.ERROR for v in accumulated)
    final = ValidationResult(
        is_valid=not has_errors,
        strategy_name=strategy_name,
        violations=accumulated,
    )

    logger.info(
        "[STRATEGY.EXEC] Module validation %s for '%s': %d violation(s)",
        "PASSED" if final.is_valid else "FAILED",
        strategy_name,
        len(accumulated),
        extra={"domain": "[STRATEGY.EXEC]"},
    )

    return final


# ── Determinism verification (Task 1.5) ───────────────────────────────────────


def _generate_synthetic_ohlcv(n_bars: int = 100) -> pd.DataFrame:
    """Generate a reproducible synthetic OHLCV DataFrame for determinism checks.

    Uses a fixed seed so the test data is identical across invocations.
    The DataFrame has a UTC DatetimeIndex at 5-min intervals and float64
    OHLCV columns matching the canonical schema.

    Parameters
    ----------
    n_bars:
        Number of bars to generate. Default 100.

    Returns
    -------
    pd.DataFrame
        DataFrame with columns (open, high, low, close, volume) and a UTC
        DatetimeIndex.
    """
    import numpy as np
    import pandas as pd

    rng = np.random.default_rng(seed=42)

    # Generate a random walk for close prices starting at 100.0
    returns = rng.normal(loc=0.0, scale=0.01, size=n_bars)
    close = 100.0 * np.cumprod(1.0 + returns)

    # Derive OHLC from close with bounded noise
    noise = rng.uniform(0.001, 0.005, size=n_bars)
    high = close * (1.0 + noise)
    low = close * (1.0 - noise)
    open_ = close * (1.0 + rng.uniform(-0.003, 0.003, size=n_bars))

    # Ensure high >= max(open, close) and low <= min(open, close)
    high = np.maximum(high, np.maximum(open_, close))
    low = np.minimum(low, np.minimum(open_, close))

    volume = rng.integers(1000, 100000, size=n_bars).astype(np.float64)

    index = pd.date_range(
        start="2024-01-02 09:30:00",
        periods=n_bars,
        freq="5min",
        tz="UTC",
    )

    return pd.DataFrame(
        {
            "open": open_,
            "high": high,
            "low": low,
            "close": close,
            "volume": volume,
        },
        index=index,
    )


def verify_strategy_determinism(
    strategy_class: type,
    synthetic_data: pd.DataFrame | None = None,
    iterations: int = 3,
) -> bool:
    """Verify that a strategy's generate_signals() is deterministic.

    Instantiates the strategy and calls ``generate_signals()`` multiple times
    with identical input data, without a position and with one. With a
    position, ``exit_reason()`` is asked too. Returns True only if all
    iterations produce byte-identical answers.

    This is the FIRST validation step before smoke tests or parameter sweeps.
    A non-deterministic strategy is rejected from the sweep pipeline entirely.

    Parameters
    ----------
    strategy_class:
        The concrete ``BaseStrategy`` subclass to test. Must be instantiable
        via ``_attempt_instantiation()``.
    synthetic_data:
        Optional pre-built OHLCV DataFrame. If None, generates a default
        100-bar DataFrame with UTC DatetimeIndex and fixed random seed.
    iterations:
        Number of times to invoke ``generate_signals()`` for comparison.
        Default 3. Must be >= 2.

    Returns
    -------
    bool
        True if all iterations produce identical results. False if the
        strategy cannot be instantiated, raises during signal generation,
        or produces differing outputs across runs.

    Requirement Trace: Req 13.3, 13.4
    """
    import pandas as pd  # needed at runtime; TYPE_CHECKING import is for static analysis only

    if iterations < 2:  # noqa: PLR2004
        logger.warning(
            "[STRATEGY.EXEC] verify_strategy_determinism called with iterations=%d, minimum is 2",
            iterations,
            extra={"domain": "[STRATEGY.EXEC]"},
        )
        iterations = 2

    # Generate or validate synthetic data
    if synthetic_data is not None and not isinstance(synthetic_data, pd.DataFrame):
        logger.error(
            "[STRATEGY.EXEC] verify_strategy_determinism: synthetic_data is not a DataFrame",
            extra={"domain": "[STRATEGY.EXEC]"},
        )
        return False

    data = _generate_synthetic_ohlcv(n_bars=100) if synthetic_data is None else synthetic_data

    # Attempt instantiation
    instance = _attempt_instantiation(strategy_class)
    class_name = getattr(strategy_class, "__name__", "<unknown>")
    if instance is None:
        logger.error(
            "[STRATEGY.EXEC] Determinism check failed: cannot instantiate '%s'",
            class_name,
            extra={"domain": "[STRATEGY.EXEC]"},
        )
        return False

    # Collect serialized outputs from each iteration
    outputs: list[str] = []
    for i in range(iterations):
        serialized = _run_determinism_iteration(instance, data, class_name, i)
        if serialized is None:
            return False
        outputs.append(serialized)

    # Compare all outputs against the first
    reference = outputs[0]
    all_identical = all(output == reference for output in outputs[1:])
    if not all_identical:
        logger.error(
            "[STRATEGY.EXEC] Determinism check FAILED for '%s': outputs differ across iterations",
            class_name,
            extra={"domain": "[STRATEGY.EXEC]"},
        )
        return False

    logger.info(
        "[STRATEGY.EXEC] Determinism check PASSED for '%s' (%d identical iterations)",
        class_name,
        iterations,
        extra={"domain": "[STRATEGY.EXEC]"},
    )
    return True


def _run_determinism_iteration(
    instance: object,
    data: pd.DataFrame,
    class_name: str,
    iteration: int,
) -> str | None:
    """Execute one iteration of the determinism check.

    Returns the JSON-serialized output string on success, or None on failure.
    """
    import json

    try:
        result = instance.generate_signals(data.copy())  # type: ignore[attr-defined]
    except Exception as exc:
        logger.error(
            "[STRATEGY.EXEC] Determinism check failed: '%s' raised %s on iteration %d: %s",
            class_name,
            type(exc).__name__,
            iteration,
            exc,
            extra={"domain": "[STRATEGY.EXEC]"},
        )
        return None

    if not isinstance(result, dict):
        logger.error(
            "[STRATEGY.EXEC] Determinism check failed: '%s' returned %s, expected dict",
            class_name,
            type(result).__name__,
            extra={"domain": "[STRATEGY.EXEC]"},
        )
        return None

    if isinstance(instance, BaseStrategy):
        try:
            result = {"flat": result, "held": _answers_with_position(instance, data)}
        except Exception as exc:
            logger.error(
                "[STRATEGY.EXEC] Determinism check failed: '%s' raised %s with a position on iteration %d: %s",
                class_name,
                type(exc).__name__,
                iteration,
                exc,
                extra={"domain": "[STRATEGY.EXEC]"},
            )
            return None

    # Serialize to JSON for byte-identical comparison.
    # sort_keys ensures consistent key ordering.
    try:
        return json.dumps(result, sort_keys=True, default=str)
    except (TypeError, ValueError) as exc:
        logger.error(
            "[STRATEGY.EXEC] Determinism check failed: '%s' output not JSON-serializable: %s",
            class_name,
            exc,
            extra={"domain": "[STRATEGY.EXEC]"},
        )
        return None


def _answers_with_position(strategy: BaseStrategy, data: pd.DataFrame) -> list[object]:
    """The closing rule and the signal while a long and then a short position is held."""
    from src.strategy.models import PositionView

    price = float(data["close"].iloc[len(data) // 2])
    answers: list[object] = []
    try:
        for held in (PositionView("long", 100.0, price, 5), PositionView("short", 100.0, price, 5)):
            strategy.position = held
            answers += [strategy.exit_reason(data.copy()), strategy.generate_signals(data.copy())]
    finally:
        strategy.position = None
    return answers


# ── Universe strategy determinism verification (Task 5.3) ─────────────────────


def verify_universe_strategy_determinism(
    strategy_class: type,
    synthetic_universe_data: dict[str, pd.DataFrame] | None = None,
    iterations: int = 3,
) -> bool:
    """Verify that a universe strategy's ``generate_portfolio()`` is deterministic.

    Follows the same pattern as ``verify_strategy_determinism()``:
    instantiate, call N times with deep-copied data, compare serialized output.

    Parameters
    ----------
    strategy_class:
        Concrete ``BaseUniverseStrategy`` subclass to test.
    synthetic_universe_data:
        Optional pre-built universe data.  If None, generates synthetic
        DataFrames for 5 symbols (SYN_A through SYN_E) with 100 bars each.
    iterations:
        Number of calls to compare.  Minimum 2.

    Returns
    -------
    bool
        True if all iterations produce byte-identical serialized output.
    """
    import json
    from copy import deepcopy

    from src.strategy.models import PortfolioTarget

    if iterations < 2:  # noqa: PLR2004
        logger.warning(
            "[STRATEGY.EXEC] verify_universe_strategy_determinism called with iterations=%d, minimum is 2",
            iterations,
            extra={"domain": "[STRATEGY.EXEC]"},
        )
        iterations = 2

    # Generate synthetic data if not provided
    if synthetic_universe_data is None:
        base_df = _generate_synthetic_ohlcv(n_bars=100)
        synthetic_universe_data = {f"SYN_{chr(65 + i)}": base_df.copy() for i in range(5)}

    # Attempt instantiation
    class_name = getattr(strategy_class, "__name__", "<unknown>")
    instance = _attempt_instantiation(strategy_class)
    if instance is None:
        logger.error(
            "[STRATEGY.EXEC] Universe determinism check failed: cannot instantiate '%s'",
            class_name,
            extra={"domain": "[STRATEGY.EXEC]"},
        )
        return False

    # Collect serialized outputs
    outputs: list[str] = []
    for i in range(iterations):
        try:
            result = instance.generate_portfolio(deepcopy(synthetic_universe_data))  # type: ignore[attr-defined]
        except Exception as exc:
            logger.error(
                "[STRATEGY.EXEC] Universe determinism check failed: '%s' raised %s on iteration %d: %s",
                class_name,
                type(exc).__name__,
                i,
                exc,
                extra={"domain": "[STRATEGY.EXEC]"},
            )
            return False

        # Normalize to dict for serialization
        if isinstance(result, PortfolioTarget):
            result_dict = result.model_dump()
        elif isinstance(result, dict):
            result_dict = result
        else:
            logger.error(
                "[STRATEGY.EXEC] Universe determinism check failed: '%s' returned %s on iteration %d",
                class_name,
                type(result).__name__,
                i,
                extra={"domain": "[STRATEGY.EXEC]"},
            )
            return False

        try:
            serialized = json.dumps(result_dict, sort_keys=True, default=str)
        except (TypeError, ValueError) as exc:
            logger.error(
                "[STRATEGY.EXEC] Universe determinism check failed: '%s' output not JSON-serializable: %s",
                class_name,
                exc,
                extra={"domain": "[STRATEGY.EXEC]"},
            )
            return False

        outputs.append(serialized)

    reference = outputs[0]
    all_identical = all(output == reference for output in outputs[1:])
    if not all_identical:
        logger.error(
            "[STRATEGY.EXEC] Universe determinism check FAILED for '%s': outputs differ across iterations",
            class_name,
            extra={"domain": "[STRATEGY.EXEC]"},
        )
        return False

    logger.info(
        "[STRATEGY.EXEC] Universe determinism check PASSED for '%s' (%d identical iterations)",
        class_name,
        iterations,
        extra={"domain": "[STRATEGY.EXEC]"},
    )
    return True
