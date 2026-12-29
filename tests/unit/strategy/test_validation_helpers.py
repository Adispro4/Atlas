"""Unit tests for Task 5.2 — structural validation helpers.

Covers the five private helper functions introduced in Task 5.2:

    _attempt_instantiation
    _discover_parameter_schema
    _check_method_signature
    _validate_properties
    _log_violations

These functions are the internal machinery consumed by ``validate_strategy()``
(Task 5.3).  Testing them in isolation here means that 5.3 tests can focus
on the gate-level orchestration without re-verifying low-level property rules.

All helpers are accessed via their private names directly — they are internal
to the module and not part of the public API surface.

Requirements traced: 3.2, 6.1-6.10, 11.1, 11.2
"""

from __future__ import annotations

import logging

import pandas as pd
import pytest
from pydantic import BaseModel

from src.strategy.base import VALID_TIMEFRAMES, BaseStrategy
from src.strategy.validation_gate import (
    Violation,
    ViolationSeverity,
    _attempt_instantiation,
    _check_method_signature,
    _discover_parameter_schema,
    _log_violations,
    _validate_properties,
)


# Sentinel for NoneType — avoids B008 (function call in default argument)
_NONE_TYPE: type = type(None)


# ── Shared fixtures ───────────────────────────────────────────────────────────


class _Params(BaseModel):
    """Minimal valid parameter schema used across multiple tests."""

    fast_period: int = 10
    slow_period: int = 50


def _make_valid_strategy(
    name: str = "my_strategy",
    timeframe: str = "5 mins",
    min_warmup_bars: int = 20,
) -> type:
    """Dynamically build a fully-compliant BaseStrategy subclass."""

    class _Valid(BaseStrategy):
        class Parameters(_Params):
            pass

        @property
        def name(self) -> str:  # type: ignore[override]
            return name

        @property
        def timeframe(self) -> str:  # type: ignore[override]
            return timeframe

        @property
        def min_warmup_bars(self) -> int:
            return min_warmup_bars

        def generate_signals(self, data: pd.DataFrame) -> dict:
            return {
                "signal": 0,
                "confidence": 0.0,
                "target_position_size": 0.0,
                "metadata": {"stop_loss_price": 1.0, "take_profit_price": 2.0},
            }

        def on_fill(self, fill_event: dict) -> None:
            return None

    return _Valid


# ── _attempt_instantiation ────────────────────────────────────────────────────


class TestAttemptInstantiation:
    def test_returns_instance_for_no_args_strategy(self) -> None:
        cls = _make_valid_strategy()
        result = _attempt_instantiation(cls)
        assert result is not None
        assert isinstance(result, BaseStrategy)

    def test_returns_instance_for_dict_arg_strategy(self) -> None:
        """Strategy whose __init__ accepts a dict."""

        class _DictInit(BaseStrategy):
            class Parameters(BaseModel):
                period: int = 5

            def __init__(self, params: dict | None = None) -> None:
                super().__init__()
                self._p = params or {}

            @property
            def name(self) -> str:  # type: ignore[override]
                return "dict_init"

            @property
            def timeframe(self) -> str:  # type: ignore[override]
                return "5 mins"

            @property
            def min_warmup_bars(self) -> int:
                return 10

            def generate_signals(self, data: pd.DataFrame) -> dict:
                return {
                    "signal": 0,
                    "confidence": 0.0,
                    "target_position_size": 0.0,
                    "metadata": {"stop_loss_price": 1.0, "take_profit_price": 2.0},
                }

            def on_fill(self, fill_event: dict) -> None:
                return None

        result = _attempt_instantiation(_DictInit)
        assert result is not None

    def test_returns_none_when_both_attempts_raise(self) -> None:
        """Strategy whose __init__ always raises regardless of args."""

        class _AlwaysRaises(BaseStrategy):
            class Parameters(BaseModel):
                pass

            def __init__(self, *args: object, **kwargs: object) -> None:
                raise RuntimeError("intentional failure")

            @property
            def name(self) -> str:  # type: ignore[override]
                return "always_raises"

            @property
            def timeframe(self) -> str:  # type: ignore[override]
                return "5 mins"

            @property
            def min_warmup_bars(self) -> int:
                return 1

            def generate_signals(self, data: pd.DataFrame) -> dict:
                return {}

            def on_fill(self, fill_event: dict) -> None:
                return None

        result = _attempt_instantiation(_AlwaysRaises)
        assert result is None

    def test_returns_none_when_only_no_args_fails(self) -> None:
        """Strategy that requires a specific non-dict positional arg."""

        class _RequiresString(BaseStrategy):
            class Parameters(BaseModel):
                pass

            def __init__(self, required: str) -> None:
                # no-args fails; dict arg also fails (dict != str)
                if not isinstance(required, str):
                    raise TypeError("requires str")
                self._r = required

            @property
            def name(self) -> str:  # type: ignore[override]
                return "requires_string"

            @property
            def timeframe(self) -> str:  # type: ignore[override]
                return "5 mins"

            @property
            def min_warmup_bars(self) -> int:
                return 1

            def generate_signals(self, data: pd.DataFrame) -> dict:
                return {}

            def on_fill(self, fill_event: dict) -> None:
                return None

        result = _attempt_instantiation(_RequiresString)
        assert result is None

    def test_does_not_propagate_exception_to_caller(self) -> None:
        """_attempt_instantiation must never raise — always returns instance or None."""

        class _Boom(BaseStrategy):
            class Parameters(BaseModel):
                pass

            def __init__(self, *a: object, **kw: object) -> None:
                raise ValueError("boom")

            @property
            def name(self) -> str:  # type: ignore[override]
                return "boom"

            @property
            def timeframe(self) -> str:  # type: ignore[override]
                return "5 mins"

            @property
            def min_warmup_bars(self) -> int:
                return 1

            def generate_signals(self, data: pd.DataFrame) -> dict:
                return {}

            def on_fill(self, fill_event: dict) -> None:
                return None

        # Must not raise
        result = _attempt_instantiation(_Boom)
        assert result is None


# ── _discover_parameter_schema ────────────────────────────────────────────────


class TestDiscoverParameterSchema:
    def test_finds_nested_parameters_class(self) -> None:
        class _S:
            class Parameters(BaseModel):
                period: int = 10

        result = _discover_parameter_schema(_S)
        assert result is _S.Parameters

    def test_finds_parameter_model_attribute(self) -> None:
        class _Schema(BaseModel):
            window: int = 5

        class _S:
            parameter_model = _Schema

        result = _discover_parameter_schema(_S)
        assert result is _Schema

    def test_prefers_nested_parameters_over_parameter_model(self) -> None:
        """Nested Parameters class takes priority over parameter_model attribute."""

        class _Nested(BaseModel):
            x: int = 1

        class _Attr(BaseModel):
            y: int = 2

        class _S:
            class Parameters(_Nested):
                pass

            parameter_model = _Attr

        result = _discover_parameter_schema(_S)
        assert result is _S.Parameters

    def test_returns_none_when_no_schema_present(self) -> None:
        class _NoSchema:
            pass

        assert _discover_parameter_schema(_NoSchema) is None

    def test_returns_none_when_parameters_is_not_basemodel(self) -> None:
        """A nested class named Parameters that is NOT a BaseModel is ignored."""

        class _S:
            class Parameters:  # plain class, not BaseModel
                pass

        assert _discover_parameter_schema(_S) is None

    def test_returns_none_when_parameter_model_is_not_basemodel(self) -> None:
        class _S:
            parameter_model = int  # not a BaseModel subclass

        assert _discover_parameter_schema(_S) is None

    def test_returns_none_when_parameter_model_is_not_a_type(self) -> None:
        class _S:
            parameter_model = "not_a_type"  # type: ignore[assignment]

        assert _discover_parameter_schema(_S) is None

    def test_returns_none_when_parameters_is_not_a_type(self) -> None:
        class _S:
            Parameters = "not_a_type"  # type: ignore[assignment]

        assert _discover_parameter_schema(_S) is None

    def test_accepts_basemodel_subclass_via_parameter_model(self) -> None:
        class _DeepSchema(BaseModel):
            alpha: float = 0.01

        class _Sub(_DeepSchema):
            beta: float = 0.02

        class _S:
            parameter_model = _Sub

        result = _discover_parameter_schema(_S)
        assert result is _Sub

    def test_valid_strategy_class_schema_discovered(self) -> None:
        cls = _make_valid_strategy()
        result = _discover_parameter_schema(cls)
        assert result is not None
        assert issubclass(result, BaseModel)


# ── _check_method_signature ───────────────────────────────────────────────────


class TestCheckMethodSignature:
    def _cls_with_generate(
        self,
        param_type: type | None = pd.DataFrame,
        return_type: type | None = dict,
    ) -> type:
        """Build a class whose generate_signals has the given annotations."""
        annotations: dict[str, object] = {}
        if param_type is not None:
            annotations["data"] = param_type
        if return_type is not None:
            annotations["return"] = return_type

        def generate_signals(self: object, data: object) -> object:
            return {}

        generate_signals.__annotations__ = annotations
        return type("_C", (), {"generate_signals": generate_signals})

    def _cls_with_on_fill(
        self,
        param_type: type | None = dict,
        return_type: type | None = _NONE_TYPE,
    ) -> type:
        annotations: dict[str, object] = {}
        if param_type is not None:
            annotations["fill_event"] = param_type
        if return_type is not None:
            annotations["return"] = return_type

        def on_fill(self: object, fill_event: object) -> None:
            return None

        on_fill.__annotations__ = annotations
        return type("_C", (), {"on_fill": on_fill})

    # ── generate_signals ─────────────────────────────────────────────────────

    def test_no_violations_for_correct_generate_signals(self) -> None:
        cls = self._cls_with_generate(pd.DataFrame, dict)
        violations = _check_method_signature(cls, "generate_signals", {"data": pd.DataFrame}, dict)
        assert violations == []

    def test_error_for_wrong_data_param_type(self) -> None:
        cls = self._cls_with_generate(param_type=list, return_type=dict)
        violations = _check_method_signature(cls, "generate_signals", {"data": pd.DataFrame}, dict)
        errors = [v for v in violations if v.severity == ViolationSeverity.ERROR]
        assert len(errors) >= 1
        assert any("data" in v.description for v in errors)

    def test_error_for_wrong_return_type(self) -> None:
        cls = self._cls_with_generate(param_type=pd.DataFrame, return_type=list)
        violations = _check_method_signature(cls, "generate_signals", {"data": pd.DataFrame}, dict)
        errors = [v for v in violations if v.severity == ViolationSeverity.ERROR]
        assert len(errors) >= 1
        assert any("return" in v.description.lower() for v in errors)

    def test_no_violations_when_annotation_absent(self) -> None:
        """Missing annotation is not a violation — only wrong annotations are."""
        cls = self._cls_with_generate(param_type=None, return_type=None)
        violations = _check_method_signature(cls, "generate_signals", {"data": pd.DataFrame}, dict)
        assert violations == []

    def test_error_when_method_does_not_exist(self) -> None:
        cls = type("_Empty", (), {})
        violations = _check_method_signature(cls, "generate_signals", {"data": pd.DataFrame}, dict)
        assert len(violations) == 1
        assert violations[0].severity == ViolationSeverity.ERROR
        assert "Missing method" in violations[0].description

    def test_missing_method_source_location_is_class_name(self) -> None:
        cls = type("_MyClass", (), {})
        violations = _check_method_signature(cls, "generate_signals", {}, dict)
        assert violations[0].source_location == "_MyClass"

    # ── on_fill ──────────────────────────────────────────────────────────────

    def test_no_violations_for_correct_on_fill(self) -> None:
        cls = self._cls_with_on_fill(dict, type(None))
        violations = _check_method_signature(cls, "on_fill", {"fill_event": dict}, type(None))
        assert violations == []

    def test_error_for_wrong_on_fill_return_type(self) -> None:
        cls = self._cls_with_on_fill(param_type=dict, return_type=int)
        violations = _check_method_signature(cls, "on_fill", {"fill_event": dict}, type(None))
        errors = [v for v in violations if v.severity == ViolationSeverity.ERROR]
        assert len(errors) >= 1

    def test_error_for_wrong_fill_event_type(self) -> None:
        cls = self._cls_with_on_fill(param_type=str, return_type=type(None))
        violations = _check_method_signature(cls, "on_fill", {"fill_event": dict}, type(None))
        errors = [v for v in violations if v.severity == ViolationSeverity.ERROR]
        assert len(errors) >= 1
        assert any("fill_event" in v.description for v in errors)

    def test_source_location_includes_method_name(self) -> None:
        cls = self._cls_with_generate(param_type=list, return_type=dict)
        violations = _check_method_signature(cls, "generate_signals", {"data": pd.DataFrame}, dict)
        assert any("generate_signals" in v.source_location for v in violations)

    def test_violation_category_is_interface_conformance(self) -> None:
        cls = self._cls_with_generate(param_type=list, return_type=dict)
        violations = _check_method_signature(cls, "generate_signals", {"data": pd.DataFrame}, dict)
        assert all(v.category == "interface_conformance" for v in violations)


# ── _validate_properties ──────────────────────────────────────────────────────


class TestValidateProperties:
    # ── name ─────────────────────────────────────────────────────────────────

    def test_valid_strategy_has_no_violations(self) -> None:
        instance = _make_valid_strategy()()
        violations = _validate_properties(instance, "ValidStrategy")
        assert violations == []

    def test_name_too_long_produces_error(self) -> None:
        instance = _make_valid_strategy(name="a" * 65)()
        violations = _validate_properties(instance, "TooLong")
        errors = [v for v in violations if v.severity == ViolationSeverity.ERROR]
        assert len(errors) >= 1
        assert any("name" in v.description.lower() for v in errors)

    def test_empty_name_produces_error(self) -> None:
        instance = _make_valid_strategy(name="")()
        violations = _validate_properties(instance, "EmptyName")
        errors = [v for v in violations if v.severity == ViolationSeverity.ERROR]
        assert len(errors) >= 1

    def test_name_with_uppercase_produces_error(self) -> None:
        instance = _make_valid_strategy(name="MyStrategy")()
        violations = _validate_properties(instance, "Upper")
        errors = [v for v in violations if v.severity == ViolationSeverity.ERROR]
        assert len(errors) >= 1

    def test_name_starting_with_digit_produces_error(self) -> None:
        instance = _make_valid_strategy(name="1strategy")()
        violations = _validate_properties(instance, "StartsDigit")
        errors = [v for v in violations if v.severity == ViolationSeverity.ERROR]
        assert len(errors) >= 1

    def test_name_starting_with_underscore_produces_error(self) -> None:
        instance = _make_valid_strategy(name="_strategy")()
        violations = _validate_properties(instance, "StartsUnderscore")
        errors = [v for v in violations if v.severity == ViolationSeverity.ERROR]
        assert len(errors) >= 1

    def test_name_with_hyphens_produces_error(self) -> None:
        instance = _make_valid_strategy(name="my-strategy")()
        violations = _validate_properties(instance, "Hyphens")
        errors = [v for v in violations if v.severity == ViolationSeverity.ERROR]
        assert len(errors) >= 1

    def test_valid_name_with_underscores_passes(self) -> None:
        instance = _make_valid_strategy(name="my_strategy_v2")()
        violations = _validate_properties(instance, "WithUnderscores")
        assert violations == []

    def test_name_exactly_64_chars_passes(self) -> None:
        instance = _make_valid_strategy(name="a" * 64)()
        violations = _validate_properties(instance, "MaxLen")
        assert violations == []

    def test_name_65_chars_fails(self) -> None:
        instance = _make_valid_strategy(name="a" * 65)()
        violations = _validate_properties(instance, "OverMaxLen")
        assert len(violations) >= 1

    def test_name_exception_produces_error(self) -> None:
        class _BadName(BaseStrategy):
            class Parameters(BaseModel):
                pass

            @property
            def name(self) -> str:  # type: ignore[override]
                raise ValueError("name unavailable")

            @property
            def timeframe(self) -> str:  # type: ignore[override]
                return "5 mins"

            @property
            def min_warmup_bars(self) -> int:
                return 1

            def generate_signals(self, data: pd.DataFrame) -> dict:
                return {}

            def on_fill(self, fill_event: dict) -> None:
                return None

        instance = _BadName()
        violations = _validate_properties(instance, "_BadName")
        errors = [v for v in violations if v.severity == ViolationSeverity.ERROR]
        assert len(errors) >= 1
        assert any("name" in v.description.lower() for v in errors)
        assert any("ValueError" in v.description for v in errors)

    def test_name_non_string_produces_error(self) -> None:
        class _IntName(BaseStrategy):
            class Parameters(BaseModel):
                pass

            @property
            def name(self) -> str:  # type: ignore[override,return-value]
                return 42  # type: ignore[return-value]

            @property
            def timeframe(self) -> str:  # type: ignore[override]
                return "5 mins"

            @property
            def min_warmup_bars(self) -> int:
                return 1

            def generate_signals(self, data: pd.DataFrame) -> dict:
                return {}

            def on_fill(self, fill_event: dict) -> None:
                return None

        instance = _IntName()
        violations = _validate_properties(instance, "_IntName")
        errors = [v for v in violations if v.severity == ViolationSeverity.ERROR]
        assert len(errors) >= 1

    # ── timeframe ────────────────────────────────────────────────────────────

    def test_invalid_timeframe_produces_error(self) -> None:
        instance = _make_valid_strategy(timeframe="10 mins")()
        violations = _validate_properties(instance, "BadTF")
        errors = [v for v in violations if v.severity == ViolationSeverity.ERROR]
        assert len(errors) >= 1
        assert any("timeframe" in v.description.lower() for v in errors)

    @pytest.mark.parametrize("valid_tf", sorted(VALID_TIMEFRAMES))
    def test_all_valid_timeframes_pass(self, valid_tf: str) -> None:
        instance = _make_valid_strategy(timeframe=valid_tf)()
        violations = _validate_properties(instance, "TF")
        tf_errors = [v for v in violations if "timeframe" in v.description.lower()]
        assert tf_errors == []

    def test_timeframe_exception_produces_error(self) -> None:
        class _BadTF(BaseStrategy):
            class Parameters(BaseModel):
                pass

            @property
            def name(self) -> str:  # type: ignore[override]
                return "bad_tf"

            @property
            def timeframe(self) -> str:  # type: ignore[override]
                raise RuntimeError("tf exploded")

            @property
            def min_warmup_bars(self) -> int:
                return 1

            def generate_signals(self, data: pd.DataFrame) -> dict:
                return {}

            def on_fill(self, fill_event: dict) -> None:
                return None

        instance = _BadTF()
        violations = _validate_properties(instance, "_BadTF")
        errors = [v for v in violations if v.severity == ViolationSeverity.ERROR]
        assert any("timeframe" in v.description.lower() for v in errors)
        assert any("RuntimeError" in v.description for v in errors)

    # ── min_warmup_bars ───────────────────────────────────────────────────────

    def test_zero_warmup_bars_produces_error(self) -> None:
        instance = _make_valid_strategy(min_warmup_bars=0)()
        violations = _validate_properties(instance, "ZeroWarmup")
        errors = [v for v in violations if v.severity == ViolationSeverity.ERROR]
        assert len(errors) >= 1
        assert any("min_warmup_bars" in v.description.lower() for v in errors)

    def test_negative_warmup_bars_produces_error(self) -> None:
        instance = _make_valid_strategy(min_warmup_bars=-5)()
        violations = _validate_properties(instance, "NegWarmup")
        errors = [v for v in violations if v.severity == ViolationSeverity.ERROR]
        assert len(errors) >= 1

    def test_warmup_bars_of_one_passes(self) -> None:
        instance = _make_valid_strategy(min_warmup_bars=1)()
        violations = _validate_properties(instance, "OneWarmup")
        warmup_errors = [v for v in violations if "min_warmup_bars" in v.description.lower()]
        assert warmup_errors == []

    def test_warmup_bars_large_value_passes(self) -> None:
        instance = _make_valid_strategy(min_warmup_bars=10000)()
        violations = _validate_properties(instance, "LargeWarmup")
        assert violations == []

    def test_warmup_bars_bool_true_produces_error(self) -> None:
        """bool is a subclass of int; True == 1 but is an authoring mistake."""

        class _BoolWarmup(BaseStrategy):
            class Parameters(BaseModel):
                pass

            @property
            def name(self) -> str:  # type: ignore[override]
                return "bool_warmup"

            @property
            def timeframe(self) -> str:  # type: ignore[override]
                return "5 mins"

            @property
            def min_warmup_bars(self) -> int:  # type: ignore[override,return-value]
                return True  # type: ignore[return-value]

            def generate_signals(self, data: pd.DataFrame) -> dict:
                return {}

            def on_fill(self, fill_event: dict) -> None:
                return None

        instance = _BoolWarmup()
        violations = _validate_properties(instance, "_BoolWarmup")
        errors = [v for v in violations if v.severity == ViolationSeverity.ERROR]
        assert len(errors) >= 1
        assert any("min_warmup_bars" in v.description.lower() for v in errors)

    def test_warmup_bars_float_produces_error(self) -> None:
        class _FloatWarmup(BaseStrategy):
            class Parameters(BaseModel):
                pass

            @property
            def name(self) -> str:  # type: ignore[override]
                return "float_warmup"

            @property
            def timeframe(self) -> str:  # type: ignore[override]
                return "5 mins"

            @property
            def min_warmup_bars(self) -> int:  # type: ignore[override,return-value]
                return 20.0  # type: ignore[return-value]

            def generate_signals(self, data: pd.DataFrame) -> dict:
                return {}

            def on_fill(self, fill_event: dict) -> None:
                return None

        instance = _FloatWarmup()
        violations = _validate_properties(instance, "_FloatWarmup")
        errors = [v for v in violations if v.severity == ViolationSeverity.ERROR]
        assert any("min_warmup_bars" in v.description.lower() for v in errors)

    def test_warmup_bars_exception_produces_error(self) -> None:
        class _ExcWarmup(BaseStrategy):
            class Parameters(BaseModel):
                pass

            @property
            def name(self) -> str:  # type: ignore[override]
                return "exc_warmup"

            @property
            def timeframe(self) -> str:  # type: ignore[override]
                return "5 mins"

            @property
            def min_warmup_bars(self) -> int:
                raise AttributeError("no warmup defined")

            def generate_signals(self, data: pd.DataFrame) -> dict:
                return {}

            def on_fill(self, fill_event: dict) -> None:
                return None

        instance = _ExcWarmup()
        violations = _validate_properties(instance, "_ExcWarmup")
        errors = [v for v in violations if v.severity == ViolationSeverity.ERROR]
        assert any("min_warmup_bars" in v.description.lower() for v in errors)
        assert any("AttributeError" in v.description for v in errors)

    # ── independence of property checks ──────────────────────────────────────

    def test_all_three_properties_checked_independently(self) -> None:
        """If name is bad, timeframe and warmup checks still run."""

        class _AllBad(BaseStrategy):
            class Parameters(BaseModel):
                pass

            @property
            def name(self) -> str:  # type: ignore[override]
                return "BAD_NAME"  # uppercase — fails pattern

            @property
            def timeframe(self) -> str:  # type: ignore[override]
                return "99 hours"  # not in VALID_TIMEFRAMES

            @property
            def min_warmup_bars(self) -> int:
                return 0  # below minimum

            def generate_signals(self, data: pd.DataFrame) -> dict:
                return {}

            def on_fill(self, fill_event: dict) -> None:
                return None

        instance = _AllBad()
        violations = _validate_properties(instance, "_AllBad")
        error_descs = [v.description.lower() for v in violations if v.severity == ViolationSeverity.ERROR]
        assert any("name" in d for d in error_descs)
        assert any("timeframe" in d for d in error_descs)
        assert any("min_warmup_bars" in d for d in error_descs)

    def test_exception_in_name_does_not_prevent_timeframe_check(self) -> None:
        class _NameExcGoodTF(BaseStrategy):
            class Parameters(BaseModel):
                pass

            @property
            def name(self) -> str:  # type: ignore[override]
                raise RuntimeError("name boom")

            @property
            def timeframe(self) -> str:  # type: ignore[override]
                return "5 mins"  # valid

            @property
            def min_warmup_bars(self) -> int:
                return 1  # valid

            def generate_signals(self, data: pd.DataFrame) -> dict:
                return {}

            def on_fill(self, fill_event: dict) -> None:
                return None

        instance = _NameExcGoodTF()
        violations = _validate_properties(instance, "_NameExcGoodTF")
        # Must have exactly 1 error (name exception); no timeframe or warmup errors
        assert len(violations) == 1
        assert "name" in violations[0].description.lower()

    def test_violation_source_location_includes_property_name(self) -> None:
        instance = _make_valid_strategy(name="BAD_NAME")()
        violations = _validate_properties(instance, "MyClass")
        assert any("name" in v.source_location for v in violations)


# ── _log_violations ───────────────────────────────────────────────────────────


class TestLogViolations:
    def test_emits_one_log_line_per_violation(self, caplog: pytest.LogCaptureFixture) -> None:
        violations = [
            Violation(category="structural", description="d1", source_location="l1"),
            Violation(category="structural", description="d2", source_location="l2"),
        ]
        with caplog.at_level(logging.WARNING, logger="src.strategy.validation_gate"):
            _log_violations("MyStrategy", violations)
        assert len(caplog.records) == 2

    def test_empty_violations_emits_no_logs(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.WARNING, logger="src.strategy.validation_gate"):
            _log_violations("MyStrategy", [])
        assert len(caplog.records) == 0

    def test_error_violation_logged_at_warning_level(self, caplog: pytest.LogCaptureFixture) -> None:
        violations = [
            Violation(
                category="structural",
                description="some error",
                source_location="here",
                severity=ViolationSeverity.ERROR,
            )
        ]
        with caplog.at_level(logging.WARNING, logger="src.strategy.validation_gate"):
            _log_violations("MyStrategy", violations)
        assert caplog.records[0].levelno == logging.WARNING

    def test_warning_violation_logged_at_warning_level(self, caplog: pytest.LogCaptureFixture) -> None:
        violations = [
            Violation(
                category="interface_conformance",
                description="some warning",
                source_location="here",
                severity=ViolationSeverity.WARNING,
            )
        ]
        with caplog.at_level(logging.WARNING, logger="src.strategy.validation_gate"):
            _log_violations("MyStrategy", violations)
        assert caplog.records[0].levelno == logging.WARNING

    def test_log_message_contains_severity(self, caplog: pytest.LogCaptureFixture) -> None:
        violations = [Violation(category="structural", description="desc", source_location="loc")]
        with caplog.at_level(logging.WARNING, logger="src.strategy.validation_gate"):
            _log_violations("MyStrategy", violations)
        assert "ERROR" in caplog.records[0].message

    def test_log_message_contains_category(self, caplog: pytest.LogCaptureFixture) -> None:
        violations = [Violation(category="structural", description="desc", source_location="loc")]
        with caplog.at_level(logging.WARNING, logger="src.strategy.validation_gate"):
            _log_violations("MyStrategy", violations)
        assert "structural" in caplog.records[0].message

    def test_log_message_contains_description(self, caplog: pytest.LogCaptureFixture) -> None:
        violations = [
            Violation(
                category="structural",
                description="unique_description_xyz",
                source_location="loc",
            )
        ]
        with caplog.at_level(logging.WARNING, logger="src.strategy.validation_gate"):
            _log_violations("MyStrategy", violations)
        assert "unique_description_xyz" in caplog.records[0].message

    def test_log_message_contains_source_location(self, caplog: pytest.LogCaptureFixture) -> None:
        violations = [
            Violation(
                category="structural",
                description="desc",
                source_location="MyStrategy.name",
            )
        ]
        with caplog.at_level(logging.WARNING, logger="src.strategy.validation_gate"):
            _log_violations("MyStrategy", violations)
        assert "MyStrategy.name" in caplog.records[0].message

    def test_does_not_raise_on_any_input(self) -> None:
        """_log_violations must never raise — it is a best-effort log helper."""
        mixed = [
            Violation(category="structural", description="e", source_location="l"),
            Violation(
                category="interface_conformance",
                description="w",
                source_location="l",
                severity=ViolationSeverity.WARNING,
            ),
        ]
        # Should not raise under any circumstance
        _log_violations("AnyStrategy", mixed)
        _log_violations("", [])
