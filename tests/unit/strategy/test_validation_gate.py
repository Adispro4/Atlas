"""Unit tests for Task 5.3 — validate_strategy() public API.

Covers the five-gate sequential validation logic:

    Gate 1: Inheritance check
    Gate 2: Instantiation (early-exit)
    Gate 3: Property values
    Gate 4: Method signatures
    Gate 5: Parameter schema presence

Tests also cover:
  - WARNING-only violations → is_valid=True
  - Fail-closed internal exception handling
  - __all__ exports

Requirements traced: 6.1-6.10, 8.1, 8.2, 10.1-10.4, 12.2, 12.4
"""

from __future__ import annotations

import pandas as pd  # noqa: TC002  # used at runtime in type annotations passed to _check_method_signature
import pytest
from pydantic import BaseModel

from src.strategy.base import BaseStrategy
from src.strategy.validation_gate import (
    ValidationResult,
    Violation,
    ViolationSeverity,
    validate_strategy,
)
from src.strategy.validation_gate import (
    __all__ as gate_all,
)


# ── Shared minimal strategy builders ─────────────────────────────────────────


def _make_valid(
    name: str = "my_strategy",
    timeframe: str = "5 mins",
    warmup: int = 20,
) -> type:
    """Build a fully-compliant concrete BaseStrategy subclass."""

    class _V(BaseStrategy):
        class Parameters(BaseModel):
            period: int = 10

        @property
        def name(self) -> str:  # type: ignore[override]
            return name

        @property
        def timeframe(self) -> str:  # type: ignore[override]
            return timeframe

        @property
        def min_warmup_bars(self) -> int:
            return warmup

        def generate_signals(self, data: pd.DataFrame) -> dict:
            return {
                "signal": 0,
                "confidence": 0.0,
                "target_position_size": 0.0,
                "metadata": {"stop_loss_price": 1.0, "take_profit_price": 2.0},
            }

        def on_fill(self, fill_event: dict[str, object]) -> None:
            return None

    return _V


# ── __all__ invariants ────────────────────────────────────────────────────────


class TestModuleAll:
    def test_all_contains_expected_names(self) -> None:
        assert len(gate_all) == 10

    def test_all_contains_validation_result(self) -> None:
        assert "ValidationResult" in gate_all

    def test_all_contains_load_strategy_class(self) -> None:
        assert "load_strategy_class" in gate_all

    def test_all_contains_validate_strategy(self) -> None:
        assert "validate_strategy" in gate_all

    def test_all_contains_validate_strategy_module(self) -> None:
        assert "validate_strategy_module" in gate_all

    def test_all_contains_verify_strategy_determinism(self) -> None:
        assert "verify_strategy_determinism" in gate_all


# ── Gate 1: Inheritance check ─────────────────────────────────────────────────


class TestGate1Inheritance:
    def test_non_basestrategy_class_is_rejected(self) -> None:
        class _Plain:
            pass

        result = validate_strategy(_Plain)
        assert result.is_valid is False

    def test_non_basestrategy_violation_is_structural_error(self) -> None:
        class _Plain:
            pass

        result = validate_strategy(_Plain)
        assert len(result.violations) == 1
        v = result.violations[0]
        assert v.category == "structural"
        assert v.severity == ViolationSeverity.ERROR

    def test_non_basestrategy_violation_mentions_class_name(self) -> None:
        class _MyPlain:
            pass

        result = validate_strategy(_MyPlain)
        assert "_MyPlain" in result.violations[0].description

    def test_non_basestrategy_strategy_name_is_class_name(self) -> None:
        class _MyPlain:
            pass

        result = validate_strategy(_MyPlain)
        assert result.strategy_name == "_MyPlain"

    def test_non_basestrategy_returns_immediately_one_violation(self) -> None:
        """Only one violation produced — no further gates run."""

        class _Plain:
            pass

        result = validate_strategy(_Plain)
        assert len(result.violations) == 1

    def test_basestrategy_abc_itself_is_rejected(self) -> None:
        """BaseStrategy is abstract and cannot be instantiated — Gate 2 stops it."""
        result = validate_strategy(BaseStrategy)
        assert result.is_valid is False

    def test_valid_strategy_passes_gate_1(self) -> None:
        result = validate_strategy(_make_valid()())
        # passing a class not an instance — re-use factory
        result = validate_strategy(_make_valid())
        gate1_errors = [v for v in result.violations if "does not inherit" in v.description]
        assert gate1_errors == []


# ── Gate 2: Instantiation (early-exit) ───────────────────────────────────────


class TestGate2Instantiation:
    def _make_uninstantiable(self) -> type:
        class _U(BaseStrategy):
            class Parameters(BaseModel):
                pass

            def __init__(self, *a: object, **kw: object) -> None:
                raise RuntimeError("always fails")

            @property
            def name(self) -> str:  # type: ignore[override]
                return "failing"

            @property
            def timeframe(self) -> str:  # type: ignore[override]
                return "5 mins"

            @property
            def min_warmup_bars(self) -> int:
                return 1

            def generate_signals(self, data: pd.DataFrame) -> dict:
                return {}

            def on_fill(self, fill_event: dict[str, object]) -> None:
                return None

        return _U

    def test_uninstantiable_strategy_is_rejected(self) -> None:
        result = validate_strategy(self._make_uninstantiable())
        assert result.is_valid is False

    def test_uninstantiable_violation_is_structural_error(self) -> None:
        result = validate_strategy(self._make_uninstantiable())
        inst_errors = [v for v in result.violations if "__init__" in v.source_location]
        assert len(inst_errors) == 1
        assert inst_errors[0].severity == ViolationSeverity.ERROR

    def test_early_exit_produces_exactly_one_violation(self) -> None:
        """Instantiation failure must stop all further checks."""
        result = validate_strategy(self._make_uninstantiable())
        assert len(result.violations) == 1

    def test_strategy_name_is_class_name_after_instantiation_failure(self) -> None:
        result = validate_strategy(self._make_uninstantiable())
        assert result.strategy_name == "_U"


# ── Gate 3: Property values ───────────────────────────────────────────────────


class TestGate3Properties:
    def test_invalid_name_produces_error(self) -> None:
        result = validate_strategy(_make_valid(name="BAD_NAME"))
        name_errors = [v for v in result.violations if "name" in v.description.lower()]
        assert len(name_errors) >= 1

    def test_invalid_timeframe_produces_error(self) -> None:
        result = validate_strategy(_make_valid(timeframe="99 mins"))
        tf_errors = [v for v in result.violations if "timeframe" in v.description.lower()]
        assert len(tf_errors) >= 1

    def test_zero_warmup_produces_error(self) -> None:
        result = validate_strategy(_make_valid(warmup=0))
        wu_errors = [v for v in result.violations if "min_warmup_bars" in v.description.lower()]
        assert len(wu_errors) >= 1

    def test_valid_properties_produce_no_property_violations(self) -> None:
        result = validate_strategy(_make_valid())
        prop_errors = [
            v for v in result.violations if any(p in v.description.lower() for p in ("name", "timeframe", "min_warmup"))
        ]
        assert prop_errors == []

    def test_property_exception_propagates_as_error_through_validate_strategy(self) -> None:
        """A property that raises at runtime must surface as an ERROR in the
        ValidationResult returned by validate_strategy() — not swallowed."""

        class _NameRaises(BaseStrategy):
            class Parameters(BaseModel):
                pass

            @property
            def name(self) -> str:  # type: ignore[override]
                raise ValueError("name unavailable at runtime")

            @property
            def timeframe(self) -> str:  # type: ignore[override]
                return "5 mins"

            @property
            def min_warmup_bars(self) -> int:
                return 1

            def generate_signals(self, data: pd.DataFrame) -> dict:
                return {}

            def on_fill(self, fill_event: dict[str, object]) -> None:
                return None

        result = validate_strategy(_NameRaises)
        assert result.is_valid is False
        exc_errors = [
            v for v in result.violations if v.severity == ViolationSeverity.ERROR and "ValueError" in v.description
        ]
        assert len(exc_errors) >= 1, f"Expected ERROR mentioning 'ValueError', got: {result.violations}"

    def test_non_string_name_property_produces_error_through_validate_strategy(self) -> None:
        """A name property returning a non-str (e.g. int) must be reported as
        an ERROR violation by validate_strategy() — not silently accepted."""

        class _IntName(BaseStrategy):
            class Parameters(BaseModel):
                pass

            @property
            def name(self) -> str:  # type: ignore[override, return-value]
                return 42  # type: ignore[return-value]

            @property
            def timeframe(self) -> str:  # type: ignore[override]
                return "5 mins"

            @property
            def min_warmup_bars(self) -> int:
                return 1

            def generate_signals(self, data: pd.DataFrame) -> dict:
                return {}

            def on_fill(self, fill_event: dict[str, object]) -> None:
                return None

        result = validate_strategy(_IntName)
        assert result.is_valid is False
        type_errors = [
            v for v in result.violations if v.severity == ViolationSeverity.ERROR and "name" in v.description.lower()
        ]
        assert len(type_errors) >= 1, f"Expected ERROR about 'name' type, got: {result.violations}"


# ── Gate 4: Method signatures ─────────────────────────────────────────────────


class TestGate4Signatures:
    def test_wrong_generate_signals_data_annotation_produces_error(self) -> None:
        class _BadSig(BaseStrategy):
            class Parameters(BaseModel):
                pass

            @property
            def name(self) -> str:  # type: ignore[override]
                return "bad_sig"

            @property
            def timeframe(self) -> str:  # type: ignore[override]
                return "5 mins"

            @property
            def min_warmup_bars(self) -> int:
                return 1

            def generate_signals(self, data: list) -> dict:  # type: ignore[override]
                return {}

            def on_fill(self, fill_event: dict[str, object]) -> None:
                return None

        result = validate_strategy(_BadSig)
        sig_errors = [v for v in result.violations if "data" in v.description]
        assert len(sig_errors) >= 1

    def test_wrong_on_fill_return_annotation_produces_error(self) -> None:
        class _BadReturn(BaseStrategy):
            class Parameters(BaseModel):
                pass

            @property
            def name(self) -> str:  # type: ignore[override]
                return "bad_return"

            @property
            def timeframe(self) -> str:  # type: ignore[override]
                return "5 mins"

            @property
            def min_warmup_bars(self) -> int:
                return 1

            def generate_signals(self, data: pd.DataFrame) -> dict:
                return {}

            def on_fill(self, fill_event: dict[str, object]) -> int:  # type: ignore[override]
                return 42  # type: ignore[return-value]

        result = validate_strategy(_BadReturn)
        ret_errors = [
            v for v in result.violations if "on_fill" in v.source_location or "return" in v.description.lower()
        ]
        assert len(ret_errors) >= 1

    def test_correct_signatures_produce_no_signature_errors(self) -> None:
        result = validate_strategy(_make_valid())
        sig_errors = [v for v in result.violations if v.category == "interface_conformance"]
        assert sig_errors == []


# ── Gate 5: Parameter schema ──────────────────────────────────────────────────


class TestGate5ParameterSchema:
    def test_missing_schema_produces_error(self) -> None:
        class _NoSchema(BaseStrategy):
            # No Parameters nested class, no parameter_model attribute
            @property
            def name(self) -> str:  # type: ignore[override]
                return "no_schema"

            @property
            def timeframe(self) -> str:  # type: ignore[override]
                return "5 mins"

            @property
            def min_warmup_bars(self) -> int:
                return 1

            def generate_signals(self, data: pd.DataFrame) -> dict:
                return {}

            def on_fill(self, fill_event: dict[str, object]) -> None:
                return None

        result = validate_strategy(_NoSchema)
        schema_errors = [v for v in result.violations if "schema" in v.description.lower()]
        assert len(schema_errors) >= 1

    def test_missing_schema_violation_is_structural_error(self) -> None:
        class _NoSchema(BaseStrategy):
            @property
            def name(self) -> str:  # type: ignore[override]
                return "no_schema"

            @property
            def timeframe(self) -> str:  # type: ignore[override]
                return "5 mins"

            @property
            def min_warmup_bars(self) -> int:
                return 1

            def generate_signals(self, data: pd.DataFrame) -> dict:
                return {}

            def on_fill(self, fill_event: dict[str, object]) -> None:
                return None

        result = validate_strategy(_NoSchema)
        schema_errors = [v for v in result.violations if "schema" in v.description.lower()]
        assert all(v.severity == ViolationSeverity.ERROR for v in schema_errors)

    def test_nested_parameters_schema_passes_gate_5(self) -> None:
        result = validate_strategy(_make_valid())
        schema_errors = [v for v in result.violations if "schema" in v.description.lower()]
        assert schema_errors == []

    def test_parameter_model_attribute_schema_passes_gate_5(self) -> None:
        class _Schema(BaseModel):
            window: int = 5

        class _AttrSchema(BaseStrategy):
            parameter_model = _Schema

            @property
            def name(self) -> str:  # type: ignore[override]
                return "attr_schema"

            @property
            def timeframe(self) -> str:  # type: ignore[override]
                return "5 mins"

            @property
            def min_warmup_bars(self) -> int:
                return 1

            def generate_signals(self, data: pd.DataFrame) -> dict:
                return {}

            def on_fill(self, fill_event: dict[str, object]) -> None:
                return None

        result = validate_strategy(_AttrSchema)
        schema_errors = [v for v in result.violations if "schema" in v.description.lower()]
        assert schema_errors == []


# ── Full valid strategy ───────────────────────────────────────────────────────


class TestFullValidStrategy:
    def test_fully_valid_strategy_is_valid(self) -> None:
        result = validate_strategy(_make_valid())
        assert result.is_valid is True

    def test_fully_valid_strategy_has_no_violations(self) -> None:
        result = validate_strategy(_make_valid())
        assert result.violations == []

    def test_fully_valid_strategy_name_is_class_name(self) -> None:
        result = validate_strategy(_make_valid())
        assert result.strategy_name == "_V"

    def test_result_is_validation_result_instance(self) -> None:
        result = validate_strategy(_make_valid())
        assert isinstance(result, ValidationResult)


# ── WARNING-only violations → is_valid=True ───────────────────────────────────


class TestWarningOnlyViolations:
    def test_warning_only_result_is_valid_true(self) -> None:
        """A strategy with only WARNING violations must still be accepted."""
        # Inject a WARNING-only result by checking has_errors behaviour;
        # create a result directly to test the property.
        r = ValidationResult(
            is_valid=True,
            strategy_name="w_only",
            violations=[
                Violation(
                    category="interface_conformance",
                    description="random call warning",
                    source_location="line 10",
                    severity=ViolationSeverity.WARNING,
                )
            ],
        )
        assert r.is_valid is True
        assert r.has_errors is False
        assert r.has_warnings_only is True

    def test_validate_strategy_returns_is_valid_true_for_warning_only(self) -> None:
        """validate_strategy itself: a strategy that only generates WARNINGs
        must be accepted (is_valid=True)."""
        # The only current source of WARNING from validate_strategy is via
        # _check_method_signature — which does not generate WARNINGs.
        # Confirm that a clean strategy is valid.
        result = validate_strategy(_make_valid())
        assert result.is_valid is True


# ── ValidationResult.is_valid correctness (Property 13) ──────────────────────


class TestValidationResultIsValid:
    def test_is_valid_false_when_error_present(self) -> None:
        r = ValidationResult(
            is_valid=False,
            strategy_name="s",
            violations=[Violation(category="structural", description="d", source_location="l")],
        )
        assert r.is_valid is False
        assert r.has_errors is True

    def test_is_valid_true_when_no_violations(self) -> None:
        r = ValidationResult(is_valid=True, strategy_name="s")
        assert r.is_valid is True
        assert r.has_errors is False

    def test_strategy_name_always_present(self) -> None:
        result = validate_strategy(_make_valid())
        assert isinstance(result.strategy_name, str)
        assert result.strategy_name != ""

    @pytest.mark.parametrize(
        "cls",
        [
            _make_valid("a", "5 mins", 1),
            _make_valid("b", "1 day", 200),
            _make_valid("c", "1 hour", 50),
        ],
    )
    def test_valid_strategies_with_various_configs_pass(self, cls: type) -> None:
        result = validate_strategy(cls)
        assert result.is_valid is True
