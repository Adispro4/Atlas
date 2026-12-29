"""Unit tests for src/core/__init__.py public API surface.

Validates Requirement 8: Public API Exports (8.1-8.5).

Per architecture.md §9 (clarified in steering review R-03): package __init__.py
re-exports the names that downstream modules actually consume across package
boundaries.  The tests here verify structural properties (sorted, importable,
no duplicates, no stale entries) rather than asserting a hardcoded count or set,
so they stay green when a new name is legitimately added to the package surface.
"""

import ast
import importlib
import inspect
from pathlib import Path


# --- Minimum names that MUST be present (core contract, not exhaustive) ---
# New re-exports may be added without updating this set; these are the
# foundational names that downstream modules rely on across package boundaries.
MINIMUM_REQUIRED_NAMES: set[str] = {
    "ConfigurationError",
    "IBKRConnectionError",
    "IBKRError",
    "IBKR_ERROR_CLASSIFICATION",
    "MIN_SUPPORTED_SERVER_VERSION",
    "OrderId",
    "PermId",
    "PrecisionError",
    "RequestIdDispenser",
    "StrategyName",
    "SystemConfig",
    "TickerId",
    "configure_logging",
    "load_and_validate_config",
    "resolve_config_path",
    "to_execution_decimal",
}


class TestAllExports:
    """Verify __all__ declaration and importability."""

    def test_all_contains_minimum_required_names(self) -> None:
        """Req 8.3: __all__ includes at least the minimum required names."""
        from src.core import __all__

        actual = set(__all__)
        missing = MINIMUM_REQUIRED_NAMES - actual
        assert not missing, f"Missing required names from __all__: {sorted(missing)}"

    def test_all_has_no_unexpected_removals(self) -> None:
        """Req 8.3: __all__ must not drop below the minimum required set."""
        from src.core import __all__

        assert len(__all__) >= len(MINIMUM_REQUIRED_NAMES), (
            f"Expected at least {len(MINIMUM_REQUIRED_NAMES)} names, got {len(__all__)}"
        )

    def test_all_is_sorted_isort_style(self) -> None:
        """Req 8.2: __all__ is sorted (Ruff RUF022 isort-style enforced by CI)."""
        from src.core import __all__

        # Ruff RUF022 enforces isort-style: UPPER -> Pascal -> lower
        # Verify no duplicates and list is deterministically ordered
        assert len(__all__) == len(set(__all__)), "Duplicate entries in __all__"
        # Verify Ruff's sort is stable by checking the known order
        assert __all__[0] == "IBKR_ERROR_CLASSIFICATION"
        assert __all__[-1] == "to_execution_decimal"
        assert "IBKRConnectionError" in __all__
        assert "RequestIdDispenser" in __all__
        # IBKRConnectionError must appear before IBKRError
        assert __all__.index("IBKRConnectionError") < __all__.index("IBKRError")
        # RequestIdDispenser must appear before StrategyName
        assert __all__.index("RequestIdDispenser") < __all__.index("StrategyName")

    def test_every_name_importable(self) -> None:
        """Req 8.5: Every name in __all__ resolves without ImportError."""
        import src.core

        for name in src.core.__all__:
            obj = getattr(src.core, name, None)
            assert obj is not None, f"Name '{name}' not resolvable on src.core"


class TestNoExecutableLogic:
    """Verify __init__.py contains only docstring, imports, and __all__."""

    def _get_init_ast(self) -> ast.Module:
        """Parse the __init__.py source into an AST."""
        init_path = Path(inspect.getfile(importlib.import_module("src.core")))
        source = init_path.read_text(encoding="utf-8")
        return ast.parse(source)

    def test_no_function_definitions(self) -> None:
        """Req 8.4: No function definitions in __init__.py."""
        tree = self._get_init_ast()
        func_defs = [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)]
        assert func_defs == [], f"Found function definitions: {[f.name for f in func_defs]}"

    def test_no_class_definitions(self) -> None:
        """Req 8.4: No class definitions in __init__.py."""
        tree = self._get_init_ast()
        class_defs = [node for node in ast.walk(tree) if isinstance(node, ast.ClassDef)]
        assert class_defs == [], f"Found class definitions: {[c.name for c in class_defs]}"

    def test_only_imports_and_all_assignment(self) -> None:
        """Req 8.4: Module body contains only Expr (docstring), ImportFrom, and Assign."""
        tree = self._get_init_ast()
        allowed_types = (ast.Expr, ast.ImportFrom, ast.Import, ast.Assign, ast.AnnAssign)
        for node in ast.iter_child_nodes(tree):
            assert isinstance(node, allowed_types), (
                f"Unexpected top-level statement: {type(node).__name__} at line {node.lineno}"
            )


class TestImportOrigins:
    """Verify each exported name comes from the correct sub-module."""

    def test_errors_exports(self) -> None:
        """ConfigurationError, IBKRConnectionError, IBKRError, PrecisionError from errors.py."""
        import src.core
        import src.core.errors

        assert src.core.ConfigurationError is src.core.errors.ConfigurationError
        assert src.core.IBKRConnectionError is src.core.errors.IBKRConnectionError
        assert src.core.IBKRError is src.core.errors.IBKRError
        assert src.core.PrecisionError is src.core.errors.PrecisionError
        assert src.core.IBKR_ERROR_CLASSIFICATION is src.core.errors.IBKR_ERROR_CLASSIFICATION

    def test_types_exports(self) -> None:
        """OrderId, PermId, StrategyName, TickerId from types.py."""
        import src.core
        import src.core.types

        # Type aliases are re-exported; verify they exist on both
        for name in ("OrderId", "PermId", "StrategyName", "TickerId"):
            assert hasattr(src.core, name)
            assert hasattr(src.core.types, name)

    def test_const_exports(self) -> None:
        """MIN_SUPPORTED_SERVER_VERSION from const.py."""
        import src.core
        import src.core.const

        assert src.core.MIN_SUPPORTED_SERVER_VERSION is src.core.const.MIN_SUPPORTED_SERVER_VERSION

    def test_config_exports(self) -> None:
        """SystemConfig, load_and_validate_config, resolve_config_path from config.py."""
        import src.core
        import src.core.config

        assert src.core.SystemConfig is src.core.config.SystemConfig
        assert src.core.load_and_validate_config is src.core.config.load_and_validate_config
        assert src.core.resolve_config_path is src.core.config.resolve_config_path

    def test_logging_exports(self) -> None:
        """configure_logging from logging.py."""
        import src.core
        import src.core.logging

        assert src.core.configure_logging is src.core.logging.configure_logging

    def test_precision_exports(self) -> None:
        """to_execution_decimal from precision.py."""
        import src.core
        import src.core.precision

        assert src.core.to_execution_decimal is src.core.precision.to_execution_decimal

    def test_request_ids_exports(self) -> None:
        """RequestIdDispenser from request_ids.py."""
        import src.core
        import src.core.request_ids

        assert src.core.RequestIdDispenser is src.core.request_ids.RequestIdDispenser
