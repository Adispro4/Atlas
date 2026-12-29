"""Smoke tests for tests/unit/strategy/conftest.py fixtures.

Verifies that every shared fixture:
- Delivers an object of the expected type
- Produces the expected validation outcome when passed to validate_strategy()
  or inspected via ast scanning
- Does not raise during fixture construction

These tests guard the conftest against regressions when production modules
change and ensure no fixture silently returns the wrong type.

Task: 7.2 — test infrastructure (conftest.py)
Requirements traced: N/A (test infrastructure verification)
"""

from __future__ import annotations

import ast
from pathlib import Path  # noqa: TC003  # runtime use in test function bodies

import pytest

from src.strategy.base import BaseStrategy
from src.strategy.validation_gate import (
    ValidationResult,
    ViolationSeverity,
    _scan_ast_security,
    validate_strategy,
)


# ---------------------------------------------------------------------------
# Package-marker sanity check (Task 7.2 testing criterion)
# ---------------------------------------------------------------------------


def test_package_marker_import_succeeds() -> None:
    """``import tests.unit.strategy`` must succeed without error."""
    import tests.unit.strategy  # noqa: F401  # import is the assertion


# ---------------------------------------------------------------------------
# valid_strategy_class
# ---------------------------------------------------------------------------


class TestValidStrategyClass:
    def test_is_a_type(self, valid_strategy_class: type) -> None:
        assert isinstance(valid_strategy_class, type)

    def test_is_basestrategy_subclass(self, valid_strategy_class: type) -> None:
        assert issubclass(valid_strategy_class, BaseStrategy)

    def test_instantiates_without_error(self, valid_strategy_class: type) -> None:
        instance = valid_strategy_class()
        assert isinstance(instance, BaseStrategy)

    def test_passes_validate_strategy(self, valid_strategy_class: type) -> None:
        result = validate_strategy(valid_strategy_class)
        assert isinstance(result, ValidationResult)
        assert result.is_valid is True

    def test_has_no_error_violations(self, valid_strategy_class: type) -> None:
        result = validate_strategy(valid_strategy_class)
        errors = [v for v in result.violations if v.severity == ViolationSeverity.ERROR]
        assert errors == []

    def test_name_property_is_valid(self, valid_strategy_class: type) -> None:
        instance = valid_strategy_class()
        assert isinstance(instance.name, str)
        assert len(instance.name) >= 1

    def test_timeframe_property_is_valid(self, valid_strategy_class: type) -> None:
        from src.strategy.base import VALID_TIMEFRAMES

        instance = valid_strategy_class()
        assert instance.timeframe in VALID_TIMEFRAMES

    def test_has_parameters_schema(self, valid_strategy_class: type) -> None:
        from pydantic import BaseModel

        schema = getattr(valid_strategy_class, "Parameters", None)
        assert schema is not None
        assert issubclass(schema, BaseModel)


# ---------------------------------------------------------------------------
# minimal_strategy_class
# ---------------------------------------------------------------------------


class TestMinimalStrategyClass:
    def test_is_a_type(self, minimal_strategy_class: type) -> None:
        assert isinstance(minimal_strategy_class, type)

    def test_is_basestrategy_subclass(self, minimal_strategy_class: type) -> None:
        assert issubclass(minimal_strategy_class, BaseStrategy)

    def test_instantiates_without_error(self, minimal_strategy_class: type) -> None:
        instance = minimal_strategy_class()
        assert isinstance(instance, BaseStrategy)

    def test_name_is_single_char(self, minimal_strategy_class: type) -> None:
        instance = minimal_strategy_class()
        assert instance.name == "a"

    def test_warmup_is_one(self, minimal_strategy_class: type) -> None:
        instance = minimal_strategy_class()
        assert instance.min_warmup_bars == 1

    def test_passes_validate_strategy(self, minimal_strategy_class: type) -> None:
        result = validate_strategy(minimal_strategy_class)
        assert result.is_valid is True


# ---------------------------------------------------------------------------
# missing_* strategy classes — all should raise TypeError on instantiation
# ---------------------------------------------------------------------------


class TestMissingMemberStrategies:
    def test_missing_name_raises_type_error(self, missing_name_strategy_class: type) -> None:
        with pytest.raises(TypeError):
            missing_name_strategy_class()

    def test_missing_timeframe_raises_type_error(self, missing_timeframe_strategy_class: type) -> None:
        with pytest.raises(TypeError):
            missing_timeframe_strategy_class()

    def test_missing_generate_signals_raises_type_error(self, missing_generate_signals_strategy_class: type) -> None:
        with pytest.raises(TypeError):
            missing_generate_signals_strategy_class()

    def test_missing_on_fill_raises_type_error(self, missing_on_fill_strategy_class: type) -> None:
        with pytest.raises(TypeError):
            missing_on_fill_strategy_class()

    def test_all_missing_classes_are_basestrategy_subclasses(
        self,
        missing_name_strategy_class: type,
        missing_timeframe_strategy_class: type,
        missing_generate_signals_strategy_class: type,
        missing_on_fill_strategy_class: type,
    ) -> None:
        """All are genuine BaseStrategy subclasses (just incomplete ones)."""
        for cls in (
            missing_name_strategy_class,
            missing_timeframe_strategy_class,
            missing_generate_signals_strategy_class,
            missing_on_fill_strategy_class,
        ):
            assert issubclass(cls, BaseStrategy), f"{cls.__name__} should be a BaseStrategy subclass"


# ---------------------------------------------------------------------------
# bad_name_strategy_class
# ---------------------------------------------------------------------------


class TestBadNameStrategyClass:
    def test_instantiates_without_error(self, bad_name_strategy_class: type) -> None:
        """The class itself is valid Python; only the property value is wrong."""
        instance = bad_name_strategy_class()
        assert isinstance(instance, BaseStrategy)

    def test_fails_validate_strategy(self, bad_name_strategy_class: type) -> None:
        result = validate_strategy(bad_name_strategy_class)
        assert result.is_valid is False

    def test_produces_name_error_violation(self, bad_name_strategy_class: type) -> None:
        result = validate_strategy(bad_name_strategy_class)
        name_errors = [
            v for v in result.violations if v.severity == ViolationSeverity.ERROR and "name" in v.description.lower()
        ]
        assert len(name_errors) >= 1


# ---------------------------------------------------------------------------
# bad_timeframe_strategy_class
# ---------------------------------------------------------------------------


class TestBadTimeframeStrategyClass:
    def test_instantiates_without_error(self, bad_timeframe_strategy_class: type) -> None:
        instance = bad_timeframe_strategy_class()
        assert isinstance(instance, BaseStrategy)

    def test_fails_validate_strategy(self, bad_timeframe_strategy_class: type) -> None:
        result = validate_strategy(bad_timeframe_strategy_class)
        assert result.is_valid is False

    def test_produces_timeframe_error_violation(self, bad_timeframe_strategy_class: type) -> None:
        result = validate_strategy(bad_timeframe_strategy_class)
        tf_errors = [
            v
            for v in result.violations
            if v.severity == ViolationSeverity.ERROR and "timeframe" in v.description.lower()
        ]
        assert len(tf_errors) >= 1


# ---------------------------------------------------------------------------
# bad_warmup_strategy_class
# ---------------------------------------------------------------------------


class TestBadWarmupStrategyClass:
    def test_instantiates_without_error(self, bad_warmup_strategy_class: type) -> None:
        instance = bad_warmup_strategy_class()
        assert isinstance(instance, BaseStrategy)

    def test_fails_validate_strategy(self, bad_warmup_strategy_class: type) -> None:
        result = validate_strategy(bad_warmup_strategy_class)
        assert result.is_valid is False

    def test_produces_warmup_error_violation(self, bad_warmup_strategy_class: type) -> None:
        result = validate_strategy(bad_warmup_strategy_class)
        wu_errors = [
            v
            for v in result.violations
            if v.severity == ViolationSeverity.ERROR and "min_warmup_bars" in v.description.lower()
        ]
        assert len(wu_errors) >= 1


# ---------------------------------------------------------------------------
# no_schema_strategy_class
# ---------------------------------------------------------------------------


class TestNoSchemaStrategyClass:
    def test_instantiates_without_error(self, no_schema_strategy_class: type) -> None:
        instance = no_schema_strategy_class()
        assert isinstance(instance, BaseStrategy)

    def test_fails_validate_strategy(self, no_schema_strategy_class: type) -> None:
        result = validate_strategy(no_schema_strategy_class)
        assert result.is_valid is False

    def test_produces_schema_error_violation(self, no_schema_strategy_class: type) -> None:
        result = validate_strategy(no_schema_strategy_class)
        schema_errors = [
            v for v in result.violations if v.severity == ViolationSeverity.ERROR and "schema" in v.description.lower()
        ]
        assert len(schema_errors) >= 1


# ---------------------------------------------------------------------------
# uninstantiable_strategy_class
# ---------------------------------------------------------------------------


class TestUninstantiableStrategyClass:
    def test_always_raises_runtime_error(self, uninstantiable_strategy_class: type) -> None:
        with pytest.raises(RuntimeError):
            uninstantiable_strategy_class()

    def test_fails_validate_strategy_at_gate_2(self, uninstantiable_strategy_class: type) -> None:
        result = validate_strategy(uninstantiable_strategy_class)
        assert result.is_valid is False

    def test_produces_exactly_one_violation(self, uninstantiable_strategy_class: type) -> None:
        """Gate 2 early-exit: only one violation produced."""
        result = validate_strategy(uninstantiable_strategy_class)
        assert len(result.violations) == 1

    def test_violation_is_structural_error(self, uninstantiable_strategy_class: type) -> None:
        result = validate_strategy(uninstantiable_strategy_class)
        v = result.violations[0]
        assert v.severity == ViolationSeverity.ERROR
        assert v.category == "structural"


# ---------------------------------------------------------------------------
# Source-file string fixtures
# ---------------------------------------------------------------------------


class TestSourceFixtureTypes:
    """All source fixtures must return non-empty strings."""

    def test_valid_strategy_source_is_str(self, valid_strategy_source: str) -> None:
        assert isinstance(valid_strategy_source, str)
        assert len(valid_strategy_source) > 0

    def test_banned_import_source_is_str(self, banned_import_source: str) -> None:
        assert isinstance(banned_import_source, str)
        assert len(banned_import_source) > 0

    def test_forbidden_prefix_source_is_str(self, forbidden_prefix_source: str) -> None:
        assert isinstance(forbidden_prefix_source, str)
        assert len(forbidden_prefix_source) > 0

    def test_syntax_error_source_is_str(self, syntax_error_source: str) -> None:
        assert isinstance(syntax_error_source, str)
        assert len(syntax_error_source) > 0

    def test_no_strategy_class_source_is_str(self, no_strategy_class_source: str) -> None:
        assert isinstance(no_strategy_class_source, str)
        assert len(no_strategy_class_source) > 0

    def test_clock_call_source_is_str(self, clock_call_source: str) -> None:
        assert isinstance(clock_call_source, str)
        assert len(clock_call_source) > 0

    def test_random_call_source_is_str(self, random_call_source: str) -> None:
        assert isinstance(random_call_source, str)
        assert len(random_call_source) > 0


class TestSourceFixtureASTBehaviour:
    """Confirm each source fixture produces the expected AST scan result."""

    def test_valid_strategy_source_parses_cleanly(self, valid_strategy_source: str) -> None:
        """Must parse without SyntaxError and produce no violations."""
        tree = ast.parse(valid_strategy_source)
        assert isinstance(tree, ast.Module)
        violations = _scan_ast_security(valid_strategy_source, "<fixture>")
        error_violations = [v for v in violations if v.severity == ViolationSeverity.ERROR]
        assert error_violations == []

    def test_banned_import_source_detects_subprocess(self, banned_import_source: str) -> None:
        violations = _scan_ast_security(banned_import_source, "<fixture>")
        assert any("subprocess" in v.description for v in violations if v.severity == ViolationSeverity.ERROR)

    def test_forbidden_prefix_source_detects_src_gateway(self, forbidden_prefix_source: str) -> None:
        violations = _scan_ast_security(forbidden_prefix_source, "<fixture>")
        assert any("src.gateway" in v.description for v in violations if v.severity == ViolationSeverity.ERROR)

    def test_syntax_error_source_cannot_be_parsed(self, syntax_error_source: str) -> None:
        with pytest.raises(SyntaxError):
            ast.parse(syntax_error_source)

    def test_syntax_error_source_scan_returns_one_structural_error(self, syntax_error_source: str) -> None:
        violations = _scan_ast_security(syntax_error_source, "<fixture>")
        assert len(violations) == 1
        assert violations[0].severity == ViolationSeverity.ERROR
        assert violations[0].category == "structural"

    def test_no_strategy_class_source_parses_cleanly(self, no_strategy_class_source: str) -> None:
        tree = ast.parse(no_strategy_class_source)
        assert isinstance(tree, ast.Module)

    def test_no_strategy_class_source_has_no_ast_violations(self, no_strategy_class_source: str) -> None:
        """No banned imports — the issue is discovered at the class-discovery gate."""
        violations = _scan_ast_security(no_strategy_class_source, "<fixture>")
        assert violations == []

    def test_clock_call_source_detects_error(self, clock_call_source: str) -> None:
        violations = _scan_ast_security(clock_call_source, "<fixture>")
        clock_errors = [
            v for v in violations if v.severity == ViolationSeverity.ERROR and "time" in v.description.lower()
        ]
        assert len(clock_errors) >= 1

    def test_random_call_source_detects_warning(self, random_call_source: str) -> None:
        violations = _scan_ast_security(random_call_source, "<fixture>")
        random_warnings = [v for v in violations if v.severity == ViolationSeverity.WARNING]
        assert len(random_warnings) >= 1

    def test_random_call_source_has_no_errors(self, random_call_source: str) -> None:
        violations = _scan_ast_security(random_call_source, "<fixture>")
        error_violations = [v for v in violations if v.severity == ViolationSeverity.ERROR]
        assert error_violations == []


# ---------------------------------------------------------------------------
# validate_strategy_module integration via source fixtures (end-to-end)
# ---------------------------------------------------------------------------


class TestSourceFixtureModuleValidation:
    """Write each source fixture to a tmp file and run validate_strategy_module()."""

    def test_valid_source_module_returns_is_valid_true(self, valid_strategy_source: str, tmp_path: Path) -> None:
        from src.strategy.validation_gate import validate_strategy_module

        f = tmp_path / "valid.py"
        f.write_text(valid_strategy_source, encoding="utf-8")
        result = validate_strategy_module(f)
        assert result.is_valid is True

    def test_banned_import_module_returns_is_valid_false(self, banned_import_source: str, tmp_path: Path) -> None:
        from src.strategy.validation_gate import validate_strategy_module

        f = tmp_path / "banned.py"
        f.write_text(banned_import_source, encoding="utf-8")
        result = validate_strategy_module(f)
        assert result.is_valid is False

    def test_syntax_error_module_returns_is_valid_false(self, syntax_error_source: str, tmp_path: Path) -> None:
        from src.strategy.validation_gate import validate_strategy_module

        f = tmp_path / "syntax.py"
        f.write_text(syntax_error_source, encoding="utf-8")
        result = validate_strategy_module(f)
        assert result.is_valid is False

    def test_no_strategy_class_module_returns_is_valid_false(
        self, no_strategy_class_source: str, tmp_path: Path
    ) -> None:
        from src.strategy.validation_gate import validate_strategy_module

        f = tmp_path / "empty.py"
        f.write_text(no_strategy_class_source, encoding="utf-8")
        result = validate_strategy_module(f)
        assert result.is_valid is False
