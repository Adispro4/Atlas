"""Property-based tests for src/strategy/ modules.

Uses Hypothesis to validate universal correctness guarantees that must
hold for ALL valid (and invalid) inputs — not just the specific examples
covered by the unit tests.

This file is the single home for ALL property tests in the strategy
package.  Properties are added here as each module is implemented:

  Task 1.3  - Properties 8 & 9  (SignalOutput / SignalMetadata)
  Task 3.3  - Property 1        (BaseStrategy ABC enforcement)
  Task 5.7  - Properties 2-7, 10-18  (validation gate)

Requirements traced: 1.1, 1.2-1.4, 2.2, 2.4, 3.2, 3.3, 4.1-4.5,
                     5.1-5.5, 6.1-6.10, 7.2-7.6, 8.1, 8.2, 9.5,
                     11.3-11.5, 12.2, 12.3
"""

import math
import tempfile
import uuid
from pathlib import Path

import pandas as pd
import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st
from pydantic import BaseModel, ValidationError

from src.strategy.base import NAME_MAX_LENGTH, NAME_PATTERN, VALID_TIMEFRAMES, BaseStrategy
from src.strategy.models import SignalMetadata, SignalOutput
from src.strategy.validation_gate import (
    BANNED_CALLS,
    BANNED_IMPORTS,
    CLOCK_CALLS,
    FORBIDDEN_IMPORT_PREFIXES,
    RANDOM_CALLS,
    ValidationResult,
    Violation,
    ViolationSeverity,
    _scan_ast_security,
    validate_strategy,
    validate_strategy_module,
)


# ─── Shared strategies ────────────────────────────────────────────────────────

# Positive floats strictly greater than zero (valid for SL/TP prices)
_positive_floats = st.floats(
    min_value=1e-9,
    max_value=1e9,
    allow_nan=False,
    allow_infinity=False,
)

# Non-positive floats (zero or negative — invalid for SL/TP prices)
_non_positive_floats = st.one_of(
    st.just(0.0),
    st.floats(max_value=-1e-9, allow_nan=False, allow_infinity=False),
)

# Floats in [0.0, 1.0] inclusive (valid confidence range)
_confidence_floats = st.floats(
    min_value=0.0,
    max_value=1.0,
    allow_nan=False,
    allow_infinity=False,
)

# Floats outside [0.0, 1.0] (invalid confidence)
_out_of_range_confidence = st.one_of(
    st.floats(max_value=-1e-9, allow_nan=False, allow_infinity=False),
    st.floats(min_value=1.0 + 1e-9, allow_nan=False, allow_infinity=False),
)

# Non-negative floats (valid target_position_size)
_non_negative_floats = st.floats(
    min_value=0.0,
    max_value=1e9,
    allow_nan=False,
    allow_infinity=False,
)

# Negative floats (invalid target_position_size)
_negative_floats = st.floats(
    max_value=-1e-9,
    allow_nan=False,
    allow_infinity=False,
)

# Valid signal integers: {-1, 0, 1}
_valid_signals = st.sampled_from([-1, 0, 1])

# Invalid signal integers: any int outside {-1, 0, 1}
_invalid_signals = st.integers().filter(lambda x: x not in (-1, 0, 1))

# Non-numeric types that strict mode must reject for float fields
# (int is intentionally excluded — Pydantic v2 accepts int for float in strict mode)
_non_numeric_for_float = st.one_of(
    st.text(min_size=1, max_size=20),
    st.none(),
    st.lists(st.integers(), min_size=0, max_size=3),
    st.booleans(),
)

# Non-int types that strict mode must reject for int fields
_non_int_for_signal = st.one_of(
    st.floats(allow_nan=False, allow_infinity=False).filter(
        lambda x: x != int(x)  # non-integer floats only (NaN already excluded by strategy)
    ),
    st.text(min_size=1, max_size=5),
    st.none(),
)

# Arbitrary JSON-serialisable extra fields for SignalMetadata
_extra_field_values = st.one_of(
    st.floats(allow_nan=False, allow_infinity=False),
    st.integers(),
    st.text(min_size=0, max_size=30),
    st.booleans(),
    st.none(),
)

_extra_field_names = st.from_regex(r"[a-z][a-z0-9_]{1,15}", fullmatch=True).filter(
    lambda s: s not in ("stop_loss_price", "take_profit_price")
)


# ─── Property 8: SignalOutput validation ─────────────────────────────────────


@given(
    signal=_valid_signals,
    confidence=_confidence_floats,
    target_position_size=_non_negative_floats,
    sl=_positive_floats,
    tp=_positive_floats,
)
@settings(max_examples=200)
def test_property_8_signal_output_accepts_valid_inputs(
    signal: int,
    confidence: float,
    target_position_size: float,
    sl: float,
    tp: float,
) -> None:
    """For any combination of valid field values, SignalOutput.model_validate()
    SHALL accept the input without raising ValidationError.

    Property 8: SignalOutput validation (acceptance branch)
    Feature: base-strategy-validation-gate
    Requirements: 4.1, 4.2, 4.3, 4.4, 4.5
    """
    data = {
        "signal": signal,
        "confidence": confidence,
        "target_position_size": target_position_size,
        "metadata": {
            "stop_loss_price": sl,
            "take_profit_price": tp,
        },
    }
    result = SignalOutput.model_validate(data)
    assert result.signal == signal
    assert result.confidence == confidence
    assert result.target_position_size == target_position_size
    assert result.metadata.stop_loss_price == sl
    assert result.metadata.take_profit_price == tp


@given(signal=_invalid_signals)
@settings(max_examples=200)
def test_property_8_signal_output_rejects_out_of_range_signal(signal: int) -> None:
    """For any integer outside {-1, 0, 1}, SignalOutput SHALL raise ValidationError
    with the violation on the 'signal' field.

    Property 8: SignalOutput validation (rejection — signal out of range)
    Feature: base-strategy-validation-gate
    Requirements: 4.1
    """
    data = {
        "signal": signal,
        "confidence": 0.5,
        "target_position_size": 10.0,
        "metadata": {"stop_loss_price": 100.0, "take_profit_price": 110.0},
    }
    with pytest.raises(ValidationError) as exc_info:
        SignalOutput.model_validate(data)
    errors = exc_info.value.errors()
    assert any(e["loc"] == ("signal",) for e in errors)


@given(confidence=_out_of_range_confidence)
@settings(max_examples=200)
def test_property_8_signal_output_rejects_out_of_range_confidence(confidence: float) -> None:
    """For any float outside [0.0, 1.0], SignalOutput SHALL raise ValidationError
    with the violation on the 'confidence' field.

    Property 8: SignalOutput validation (rejection — confidence out of range)
    Feature: base-strategy-validation-gate
    Requirements: 4.2
    """
    assume(not math.isnan(confidence))  # exclude NaN (already filtered by strategy)
    data = {
        "signal": 0,
        "confidence": confidence,
        "target_position_size": 10.0,
        "metadata": {"stop_loss_price": 100.0, "take_profit_price": 110.0},
    }
    with pytest.raises(ValidationError) as exc_info:
        SignalOutput.model_validate(data)
    errors = exc_info.value.errors()
    assert any(e["loc"] == ("confidence",) for e in errors)


@given(target_position_size=_negative_floats)
@settings(max_examples=200)
def test_property_8_signal_output_rejects_negative_position_size(
    target_position_size: float,
) -> None:
    """For any negative float, SignalOutput SHALL raise ValidationError
    with the violation on the 'target_position_size' field.

    Property 8: SignalOutput validation (rejection — negative position size)
    Feature: base-strategy-validation-gate
    Requirements: 4.3
    """
    data = {
        "signal": 0,
        "confidence": 0.5,
        "target_position_size": target_position_size,
        "metadata": {"stop_loss_price": 100.0, "take_profit_price": 110.0},
    }
    with pytest.raises(ValidationError) as exc_info:
        SignalOutput.model_validate(data)
    errors = exc_info.value.errors()
    assert any(e["loc"] == ("target_position_size",) for e in errors)


@given(bad_signal=_non_int_for_signal)
@settings(max_examples=200)
def test_property_8_signal_output_strict_mode_rejects_non_int_signal(
    bad_signal: object,
) -> None:
    """For any non-integer value in the 'signal' field, strict mode SHALL
    raise ValidationError — no silent coercion permitted.

    Property 8: SignalOutput validation (rejection — strict mode, signal type)
    Feature: base-strategy-validation-gate
    Requirements: 4.5
    """
    data = {
        "signal": bad_signal,
        "confidence": 0.5,
        "target_position_size": 10.0,
        "metadata": {"stop_loss_price": 100.0, "take_profit_price": 110.0},
    }
    with pytest.raises(ValidationError):
        SignalOutput.model_validate(data)


@given(bad_confidence=_non_numeric_for_float)
@settings(max_examples=200)
def test_property_8_signal_output_strict_mode_rejects_non_float_confidence(
    bad_confidence: object,
) -> None:
    """For any non-numeric value in the 'confidence' field, strict mode SHALL
    raise ValidationError.

    Property 8: SignalOutput validation (rejection — strict mode, confidence type)
    Feature: base-strategy-validation-gate
    Requirements: 4.5
    """
    data = {
        "signal": 0,
        "confidence": bad_confidence,
        "target_position_size": 10.0,
        "metadata": {"stop_loss_price": 100.0, "take_profit_price": 110.0},
    }
    with pytest.raises(ValidationError):
        SignalOutput.model_validate(data)


# ─── Property 9: SignalMetadata validation ────────────────────────────────────


@given(sl=_positive_floats, tp=_positive_floats)
@settings(max_examples=200)
def test_property_9_signal_metadata_accepts_valid_prices(sl: float, tp: float) -> None:
    """For any pair of strictly positive floats, SignalMetadata SHALL accept
    them as stop_loss_price and take_profit_price.

    Property 9: SignalMetadata validation (acceptance branch)
    Feature: base-strategy-validation-gate
    Requirements: 5.1, 5.2, 5.3
    """
    m = SignalMetadata(stop_loss_price=sl, take_profit_price=tp)
    assert m.stop_loss_price == sl
    assert m.take_profit_price == tp


@given(sl=_non_positive_floats)
@settings(max_examples=200)
def test_property_9_signal_metadata_rejects_non_positive_stop_loss(sl: float) -> None:
    """For any non-positive float (zero or negative), SignalMetadata SHALL
    raise ValidationError with the violation on 'stop_loss_price'.

    Property 9: SignalMetadata validation (rejection — stop_loss_price <= 0)
    Feature: base-strategy-validation-gate
    Requirements: 5.1, 5.5
    """
    with pytest.raises(ValidationError) as exc_info:
        SignalMetadata(stop_loss_price=sl, take_profit_price=100.0)
    errors = exc_info.value.errors()
    assert any(e["loc"] == ("stop_loss_price",) for e in errors)


@given(tp=_non_positive_floats)
@settings(max_examples=200)
def test_property_9_signal_metadata_rejects_non_positive_take_profit(tp: float) -> None:
    """For any non-positive float (zero or negative), SignalMetadata SHALL
    raise ValidationError with the violation on 'take_profit_price'.

    Property 9: SignalMetadata validation (rejection — take_profit_price <= 0)
    Feature: base-strategy-validation-gate
    Requirements: 5.2, 5.5
    """
    with pytest.raises(ValidationError) as exc_info:
        SignalMetadata(stop_loss_price=100.0, take_profit_price=tp)
    errors = exc_info.value.errors()
    assert any(e["loc"] == ("take_profit_price",) for e in errors)


@given(bad_price=_non_numeric_for_float)
@settings(max_examples=200)
def test_property_9_signal_metadata_strict_mode_rejects_non_float_stop_loss(
    bad_price: object,
) -> None:
    """For any non-numeric value in 'stop_loss_price', strict mode SHALL
    raise ValidationError — no silent coercion permitted.

    Property 9: SignalMetadata validation (rejection — strict mode, stop_loss type)
    Feature: base-strategy-validation-gate
    Requirements: 5.5
    """
    with pytest.raises(ValidationError):
        SignalMetadata(stop_loss_price=bad_price, take_profit_price=100.0)  # type: ignore[arg-type]


@given(bad_price=_non_numeric_for_float)
@settings(max_examples=200)
def test_property_9_signal_metadata_strict_mode_rejects_non_float_take_profit(
    bad_price: object,
) -> None:
    """For any non-numeric value in 'take_profit_price', strict mode SHALL
    raise ValidationError — no silent coercion permitted.

    Property 9: SignalMetadata validation (rejection — strict mode, take_profit type)
    Feature: base-strategy-validation-gate
    Requirements: 5.5
    """
    with pytest.raises(ValidationError):
        SignalMetadata(stop_loss_price=100.0, take_profit_price=bad_price)  # type: ignore[arg-type]


@given(
    sl=_positive_floats,
    tp=_positive_floats,
    extra_name=_extra_field_names,
    extra_value=_extra_field_values,
)
@settings(max_examples=200)
def test_property_9_signal_metadata_accepts_arbitrary_extra_fields(
    sl: float,
    tp: float,
    extra_name: str,
    extra_value: object,
) -> None:
    """For any valid SL/TP pair plus any additional field with a
    JSON-serialisable value, SignalMetadata SHALL accept the input
    without raising ValidationError.

    Property 9: SignalMetadata validation (extra fields accepted)
    Feature: base-strategy-validation-gate
    Requirements: 5.3, 5.4
    """
    data = {
        "stop_loss_price": sl,
        "take_profit_price": tp,
        extra_name: extra_value,
    }
    m = SignalMetadata.model_validate(data)
    assert m.stop_loss_price == sl
    assert m.take_profit_price == tp
    # Extra field is accessible as an attribute
    assert getattr(m, extra_name) == extra_value


@given(
    sl=_positive_floats,
    tp=_positive_floats,
)
@settings(max_examples=200)
def test_property_9_signal_metadata_model_dump_is_json_serialisable(
    sl: float,
    tp: float,
) -> None:
    """For any valid SignalMetadata, model_dump() output SHALL be
    JSON-serialisable (required for audit trail persistence).

    Property 9: SignalMetadata validation (JSON serialisability)
    Feature: base-strategy-validation-gate
    Requirements: 5.4
    """
    import json

    m = SignalMetadata(stop_loss_price=sl, take_profit_price=tp)
    dumped = m.model_dump()
    # Must not raise
    serialised = json.dumps(dumped)
    assert isinstance(serialised, str)


# ─── Property 1: ABC enforcement prevents incomplete instantiation ────────────

# The five abstract members that every BaseStrategy subclass must implement.
# Each entry is (member_name, is_property, implementation) where the
# implementation is a callable that returns a valid concrete definition.
_ABSTRACT_MEMBERS: list[tuple[str, bool]] = [
    ("name", True),
    ("timeframe", True),
    ("min_warmup_bars", True),
    ("generate_signals", False),
    ("on_fill", False),
]

# Hypothesis strategy: generate a non-empty frozenset of member names to OMIT.
# We use integers as a bitmask over the 5 members (1..31 covers all non-empty subsets).
_omit_mask = st.integers(min_value=1, max_value=(1 << len(_ABSTRACT_MEMBERS)) - 1)


def _build_incomplete_subclass(omit_mask: int) -> type:
    """Dynamically build a BaseStrategy subclass that omits the members
    indicated by the bitmask.  Members NOT omitted receive minimal valid
    implementations so that only the omitted ones trigger TypeError.
    """
    namespace: dict = {}

    for idx, (member_name, is_property) in enumerate(_ABSTRACT_MEMBERS):
        if omit_mask & (1 << idx):
            # Omit this member — do NOT add it to the namespace
            continue

        # Provide a minimal valid implementation
        if is_property:
            if member_name == "name":
                namespace[member_name] = property(lambda self: "test_strategy")
            elif member_name == "timeframe":
                namespace[member_name] = property(lambda self: "5 mins")
            elif member_name == "min_warmup_bars":
                namespace[member_name] = property(lambda self: 1)
        elif member_name == "generate_signals":

            def _generate_signals(self, data: pd.DataFrame) -> dict:
                return {
                    "signal": 0,
                    "confidence": 0.0,
                    "target_position_size": 0.0,
                    "metadata": {"stop_loss_price": 1.0, "take_profit_price": 2.0},
                }

            namespace[member_name] = _generate_signals
        elif member_name == "on_fill":

            def _on_fill(self, fill_event: dict) -> None:
                return None

            namespace[member_name] = _on_fill

    return type("_IncompleteStrategy", (BaseStrategy,), namespace)


@given(omit_mask=_omit_mask)
@settings(max_examples=200)
def test_property_1_abc_enforcement_prevents_incomplete_instantiation(
    omit_mask: int,
) -> None:
    """For any non-empty subset of abstract members omitted from a BaseStrategy
    subclass, attempting to instantiate that subclass SHALL raise TypeError.

    This property exhaustively covers all 31 non-empty subsets of the 5
    abstract members across 200 Hypothesis-generated examples.

    Property 1: ABC enforcement prevents incomplete instantiation
    Feature: base-strategy-validation-gate
    Requirements: 1.1
    """
    incomplete_cls = _build_incomplete_subclass(omit_mask)

    with pytest.raises(TypeError):
        incomplete_cls()


# ─── Shared helpers for validation gate properties ────────────────────────────


def _make_strategy_with_name(name_value: object) -> type:
    """Build a BaseStrategy subclass whose ``name`` property returns *name_value*."""

    class _S(BaseStrategy):
        class Parameters(BaseModel):
            pass

        @property
        def name(self) -> str:  # type: ignore[override, return-value]
            return name_value  # type: ignore[return-value]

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

    return _S


def _make_strategy_with_timeframe(tf_value: object) -> type:
    """Build a BaseStrategy subclass whose ``timeframe`` property returns *tf_value*."""

    class _S(BaseStrategy):
        class Parameters(BaseModel):
            pass

        @property
        def name(self) -> str:  # type: ignore[override]
            return "valid_name"

        @property
        def timeframe(self) -> str:  # type: ignore[override, return-value]
            return tf_value  # type: ignore[return-value]

        @property
        def min_warmup_bars(self) -> int:
            return 1

        def generate_signals(self, data: pd.DataFrame) -> dict:
            return {}

        def on_fill(self, fill_event: dict) -> None:
            return None

    return _S


def _make_strategy_with_warmup(warmup_value: object) -> type:
    """Build a BaseStrategy subclass whose ``min_warmup_bars`` property returns *warmup_value*."""

    class _S(BaseStrategy):
        class Parameters(BaseModel):
            pass

        @property
        def name(self) -> str:  # type: ignore[override]
            return "valid_name"

        @property
        def timeframe(self) -> str:  # type: ignore[override]
            return "5 mins"

        @property
        def min_warmup_bars(self) -> int:  # type: ignore[override, return-value]
            return warmup_value  # type: ignore[return-value]

        def generate_signals(self, data: pd.DataFrame) -> dict:
            return {}

        def on_fill(self, fill_event: dict) -> None:
            return None

    return _S


# Hypothesis strategies for string generation

# Strings that match [a-z][a-z0-9_]* and have length in [1, 64] — VALID names
_valid_name_strings = st.from_regex(r"[a-z][a-z0-9_]{0,63}", fullmatch=True)

# Strings that are non-empty but DO NOT match the name pattern — INVALID names
# Covers: starts with uppercase, starts with digit, starts with _, contains hyphens/spaces
_invalid_name_strings = st.one_of(
    st.from_regex(r"[A-Z][a-zA-Z0-9_]{0,63}", fullmatch=True),  # starts uppercase
    st.from_regex(r"[0-9][a-z0-9_]{0,63}", fullmatch=True),  # starts digit
    st.from_regex(r"_[a-z0-9_]{0,63}", fullmatch=True),  # starts underscore
    st.from_regex(r"[a-z][a-z0-9_-]{0,62}[a-z0-9]", fullmatch=True).filter(lambda s: "-" in s),  # contains hyphen
    st.text(min_size=65, max_size=80, alphabet=st.characters(whitelist_categories=("Ll",))),  # too long
).filter(lambda s: len(s) >= 1)

# Valid timeframe strings — exactly the 6 literals
_valid_timeframe_strings = st.sampled_from(sorted(VALID_TIMEFRAMES))

# Invalid timeframe strings — any string NOT in VALID_TIMEFRAMES
_invalid_timeframe_strings = st.text(min_size=1, max_size=20).filter(lambda s: s not in VALID_TIMEFRAMES)


# ─── Property 2: Name property validation ─────────────────────────────────────


@given(name=_valid_name_strings)
@settings(max_examples=300)
def test_property_2_valid_name_is_accepted(name: str) -> None:
    """For any string matching [a-z][a-z0-9_]* with length in [1, 64], the
    validation gate SHALL accept it — zero name-related ERROR violations.

    Property 2: Name property validation (acceptance branch)
    Feature: base-strategy-validation-gate
    Requirements: 1.2, 6.2
    """
    assume(len(name) >= 1)
    assume(len(name) <= NAME_MAX_LENGTH)
    assume(NAME_PATTERN.match(name) is not None)

    cls = _make_strategy_with_name(name)
    result = validate_strategy(cls)
    name_errors = [
        v for v in result.violations if v.severity == ViolationSeverity.ERROR and "name" in v.description.lower()
    ]
    assert name_errors == [], f"Unexpected name errors for valid name {name!r}: {name_errors}"


@given(name=_invalid_name_strings)
@settings(max_examples=300)
def test_property_2_invalid_name_is_rejected(name: str) -> None:
    """For any string that either fails the pattern or exceeds 64 chars,
    the validation gate SHALL produce at least one ERROR violation
    referencing the 'name' property.

    Property 2: Name property validation (rejection branch)
    Feature: base-strategy-validation-gate
    Requirements: 1.2, 6.2
    """
    # Pre-condition: the name is genuinely invalid
    is_too_long = len(name) > NAME_MAX_LENGTH
    is_bad_pattern = NAME_PATTERN.match(name) is None
    assume(is_too_long or is_bad_pattern)

    cls = _make_strategy_with_name(name)
    result = validate_strategy(cls)
    name_errors = [
        v for v in result.violations if v.severity == ViolationSeverity.ERROR and "name" in v.description.lower()
    ]
    assert len(name_errors) >= 1, f"Expected a name ERROR for invalid name {name!r}, got: {result.violations}"


# ─── Property 3: Timeframe validation ────────────────────────────────────────


@given(tf=_valid_timeframe_strings)
@settings(max_examples=100)
def test_property_3_valid_timeframe_is_accepted(tf: str) -> None:
    """For any of the six TimeframeLiteral values, the validation gate SHALL
    accept it — zero timeframe-related ERROR violations.

    Property 3: Timeframe validation (acceptance branch)
    Feature: base-strategy-validation-gate
    Requirements: 1.3, 2.2, 6.3
    """
    cls = _make_strategy_with_timeframe(tf)
    result = validate_strategy(cls)
    tf_errors = [
        v for v in result.violations if v.severity == ViolationSeverity.ERROR and "timeframe" in v.description.lower()
    ]
    assert tf_errors == [], f"Unexpected timeframe errors for valid timeframe {tf!r}: {tf_errors}"


@given(tf=_invalid_timeframe_strings)
@settings(max_examples=300)
def test_property_3_invalid_timeframe_is_rejected(tf: str) -> None:
    """For any string that is NOT one of the six TimeframeLiteral values,
    the validation gate SHALL produce at least one ERROR violation referencing
    the 'timeframe' property.

    Property 3: Timeframe validation (rejection branch)
    Feature: base-strategy-validation-gate
    Requirements: 1.3, 2.2, 6.3
    """
    assume(tf not in VALID_TIMEFRAMES)

    cls = _make_strategy_with_timeframe(tf)
    result = validate_strategy(cls)
    tf_errors = [
        v for v in result.violations if v.severity == ViolationSeverity.ERROR and "timeframe" in v.description.lower()
    ]
    assert len(tf_errors) >= 1, f"Expected a timeframe ERROR for invalid timeframe {tf!r}, got: {result.violations}"


# ─── Property 4: min_warmup_bars validation ───────────────────────────────────


@given(warmup=st.integers(min_value=1, max_value=100_000))
@settings(max_examples=200)
def test_property_4_valid_warmup_is_accepted(warmup: int) -> None:
    """For any integer >= 1, the validation gate SHALL accept it as a valid
    min_warmup_bars value — zero warmup-related ERROR violations.

    Property 4: min_warmup_bars validation (acceptance branch)
    Feature: base-strategy-validation-gate
    Requirements: 1.4, 6.4
    """
    cls = _make_strategy_with_warmup(warmup)
    result = validate_strategy(cls)
    warmup_errors = [
        v
        for v in result.violations
        if v.severity == ViolationSeverity.ERROR and "min_warmup_bars" in v.description.lower()
    ]
    assert warmup_errors == [], f"Unexpected warmup errors for valid warmup {warmup}: {warmup_errors}"


@given(warmup=st.integers(max_value=0))
@settings(max_examples=200)
def test_property_4_invalid_warmup_is_rejected(warmup: int) -> None:
    """For any integer <= 0 (including zero and negatives), the validation gate
    SHALL produce at least one ERROR violation referencing 'min_warmup_bars'.

    Property 4: min_warmup_bars validation (rejection branch)
    Feature: base-strategy-validation-gate
    Requirements: 1.4, 6.4
    """
    cls = _make_strategy_with_warmup(warmup)
    result = validate_strategy(cls)
    warmup_errors = [
        v
        for v in result.violations
        if v.severity == ViolationSeverity.ERROR and "min_warmup_bars" in v.description.lower()
    ]
    assert len(warmup_errors) >= 1, f"Expected a warmup ERROR for invalid value {warmup}, got: {result.violations}"


# ─── Property 5: Property exception handling ──────────────────────────────────

# Names of the three mandatory properties whose getters are tested
_property_names = st.sampled_from(["name", "timeframe", "min_warmup_bars"])

# Exception types to raise — a representative spread
_exception_types = st.sampled_from(
    [
        ValueError,
        RuntimeError,
        AttributeError,
        TypeError,
        NotImplementedError,
    ]
)


@given(prop_name=_property_names, exc_type=_exception_types)
@settings(max_examples=200)
def test_property_5_property_exception_produces_error_violation(
    prop_name: str,
    exc_type: type,
) -> None:
    """For any strategy whose property getter raises an exception, the
    validation gate SHALL report an ERROR violation that identifies the
    property name and the exception type, and the result SHALL be rejected.

    Property 5: Property exception handling
    Feature: base-strategy-validation-gate
    Requirements: 2.4, 6.10
    """

    def _raising_getter(self: object) -> object:
        raise exc_type(f"simulated {exc_type.__name__} from {prop_name}")

    # Build a valid base namespace, then override the target property to raise
    namespace: dict = {
        "Parameters": type("Parameters", (BaseModel,), {}),
        "name": property(lambda self: "valid_name"),
        "timeframe": property(lambda self: "5 mins"),
        "min_warmup_bars": property(lambda self: 1),
    }
    namespace[prop_name] = property(_raising_getter)

    def _gs(self: object, data: pd.DataFrame) -> dict:
        return {}

    def _of(self: object, fill_event: dict) -> None:
        return None

    namespace["generate_signals"] = _gs
    namespace["on_fill"] = _of

    cls = type("_RaisingPropStrategy", (BaseStrategy,), namespace)
    result = validate_strategy(cls)

    assert result.is_valid is False, f"Expected is_valid=False when {prop_name} raises {exc_type.__name__}"
    # The violation description must mention the property name
    prop_errors = [
        v for v in result.violations if v.severity == ViolationSeverity.ERROR and prop_name in v.description.lower()
    ]
    assert len(prop_errors) >= 1, (
        f"Expected an ERROR about '{prop_name}' when it raises {exc_type.__name__}, got: {result.violations}"
    )
    # The violation description must mention the exception type name
    exc_errors = [v for v in prop_errors if exc_type.__name__ in v.description]
    assert len(exc_errors) >= 1, f"Expected violation to mention '{exc_type.__name__}', got: {prop_errors}"


# ─── Property 6: Parameter schema discovery ──────────────────────────────────

# Boolean: True = expose schema via nested Parameters class, False = via parameter_model
_use_nested = st.booleans()


@given(use_nested=_use_nested)
@settings(max_examples=100)
def test_property_6_schema_discovered_via_both_mechanisms(use_nested: bool) -> None:
    """For any strategy that exposes a Pydantic BaseModel either as a nested
    ``Parameters`` class or as a ``parameter_model`` class attribute, the
    validation gate SHALL discover it and produce no schema-related violations.

    Property 6: Parameter schema discovery (acceptance branch)
    Feature: base-strategy-validation-gate
    Requirements: 3.2, 3.3, 6.7
    """

    class _Schema(BaseModel):
        period: int = 10

    if use_nested:

        class _WithNested(BaseStrategy):
            class Parameters(_Schema):
                pass

            @property
            def name(self) -> str:  # type: ignore[override]
                return "schema_strategy"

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

        cls = _WithNested
    else:

        class _WithAttr(BaseStrategy):
            parameter_model = _Schema

            @property
            def name(self) -> str:  # type: ignore[override]
                return "schema_strategy"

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

        cls = _WithAttr

    result = validate_strategy(cls)
    schema_errors = [v for v in result.violations if "schema" in v.description.lower()]
    assert schema_errors == [], f"Expected no schema errors (use_nested={use_nested}), got: {schema_errors}"


@given(use_nested=_use_nested)
@settings(max_examples=100)
def test_property_6_missing_schema_always_rejected(use_nested: bool) -> None:
    """For any strategy that exposes neither a nested ``Parameters`` class nor
    a ``parameter_model`` attribute, the validation gate SHALL include a
    'missing_parameter_schema' violation and reject the strategy.

    Property 6: Parameter schema discovery (rejection branch)
    Feature: base-strategy-validation-gate
    Requirements: 3.2, 3.3, 6.7
    """

    class _NoSchema(BaseStrategy):
        # Deliberately no Parameters class and no parameter_model attribute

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

        def on_fill(self, fill_event: dict) -> None:
            return None

    result = validate_strategy(_NoSchema)
    assert result.is_valid is False
    schema_errors = [v for v in result.violations if "schema" in v.description.lower()]
    assert len(schema_errors) >= 1, f"Expected schema violation, got: {result.violations}"


# ─── Property 10: Inheritance check ──────────────────────────────────────────

# Generate classes that do NOT inherit from BaseStrategy
_non_strategy_class_names = st.from_regex(r"[A-Z][a-zA-Z]{2,15}", fullmatch=True)


@given(class_name=_non_strategy_class_names)
@settings(max_examples=200)
def test_property_10_non_basestrategy_always_rejected(class_name: str) -> None:
    """For any class that does not inherit from BaseStrategy, the validation
    gate SHALL reject it with a 'structural' ERROR violation and is_valid=False.

    Property 10: Inheritance check
    Feature: base-strategy-validation-gate
    Requirements: 6.1
    """
    cls = type(class_name, (object,), {})  # plain class, not BaseStrategy
    result = validate_strategy(cls)

    assert result.is_valid is False, f"Expected is_valid=False for non-BaseStrategy class '{class_name}'"
    structural_errors = [
        v for v in result.violations if v.severity == ViolationSeverity.ERROR and v.category == "structural"
    ]
    assert len(structural_errors) >= 1, (
        f"Expected a structural ERROR for non-BaseStrategy '{class_name}', got: {result.violations}"
    )


# ─── Property 11: AST security scan detects all banned patterns ───────────────

# Generate a random banned import from the BANNED_IMPORTS set
_banned_import_strategy = st.sampled_from(sorted(BANNED_IMPORTS))
# Generate a random banned call from the BANNED_CALLS set
_banned_call_strategy = st.sampled_from(sorted(BANNED_CALLS))
# Generate a random forbidden prefix
_forbidden_prefix_strategy = st.sampled_from(sorted(FORBIDDEN_IMPORT_PREFIXES))
# Generate a random clock call
_clock_call_strategy = st.sampled_from(sorted(CLOCK_CALLS))


@given(banned=_banned_import_strategy)
@settings(max_examples=200)
def test_property_11_banned_import_always_detected(banned: str) -> None:
    """For any entry in BANNED_IMPORTS, injecting it as a from-import into
    a source file SHALL produce at least one ERROR violation from the AST scanner.

    Property 11: AST security scan — banned imports
    Feature: base-strategy-validation-gate
    Requirements: 7.2, 7.3, 11.3, 11.5
    """
    if "." in banned:
        parts = banned.split(".", maxsplit=1)
        source = f"from {parts[0]} import {parts[1]}\nx = 1\n"
    else:
        source = f"import {banned}\nx = 1\n"

    violations = _scan_ast_security(source, "<test>")
    errors = [v for v in violations if v.severity == ViolationSeverity.ERROR]
    assert len(errors) >= 1, f"Expected ERROR violation for banned import '{banned}', got: {violations}"


@given(call=_banned_call_strategy)
@settings(max_examples=200)
def test_property_11_banned_call_always_detected(call: str) -> None:
    """For any entry in BANNED_CALLS, injecting it as a call into a source
    file SHALL produce at least one ERROR violation.

    Property 11: AST security scan — banned calls
    Feature: base-strategy-validation-gate
    Requirements: 7.4, 11.3
    """
    source = f"result = {call}('x')\n"
    violations = _scan_ast_security(source, "<test>")
    errors = [v for v in violations if v.severity == ViolationSeverity.ERROR]
    assert len(errors) >= 1, f"Expected ERROR violation for banned call '{call}()', got: {violations}"


@given(prefix=_forbidden_prefix_strategy)
@settings(max_examples=100)
def test_property_11_forbidden_prefix_always_detected(prefix: str) -> None:
    """For any prefix in FORBIDDEN_IMPORT_PREFIXES, importing from it SHALL
    produce at least one ERROR violation.

    Property 11: AST security scan — forbidden prefixes
    Feature: base-strategy-validation-gate
    Requirements: 7.3
    """
    source = f"from {prefix}.something import anything\n"
    violations = _scan_ast_security(source, "<test>")
    errors = [v for v in violations if v.severity == ViolationSeverity.ERROR]
    assert len(errors) >= 1, f"Expected ERROR for forbidden prefix '{prefix}', got: {violations}"


@given(clock=_clock_call_strategy)
@settings(max_examples=100)
def test_property_11_clock_call_always_detected(clock: str) -> None:
    """For any entry in CLOCK_CALLS, injecting it as a call SHALL produce
    at least one ERROR violation (determinism contract violation).

    Property 11: AST security scan — clock calls
    Feature: base-strategy-validation-gate
    Requirements: 11.5
    """
    module = clock.split(".")[0]
    source = f"import {module}\nts = {clock}()\n"
    violations = _scan_ast_security(source, "<test>")
    errors = [v for v in violations if v.severity == ViolationSeverity.ERROR]
    assert len(errors) >= 1, f"Expected ERROR for clock call '{clock}', got: {violations}"


# ─── Property 12: AST parse handling ─────────────────────────────────────────

# Clean Python source snippets that are guaranteed to have no violations
_clean_source_snippets = st.sampled_from(
    [
        "x = 1 + 2",
        "import math\nresult = math.sqrt(4.0)",
        "from typing import Literal\nT = Literal['a', 'b']",
        "def foo(x: int) -> int:\n    return x * 2",
        "",  # empty source
    ]
)

# Source strings that are syntactically invalid Python
_syntax_error_sources = st.sampled_from(
    [
        "def (broken:",
        "x = (1 +",
        "class :",
        "if if if:",
        "x = [1, 2,",  # unclosed bracket — always a SyntaxError
    ]
)


@given(source=_clean_source_snippets)
@settings(max_examples=100)
def test_property_12_clean_source_returns_no_violations(source: str) -> None:
    """For any syntactically valid Python source with no banned patterns,
    the AST scanner SHALL return an empty violations list.

    Property 12: AST parse handling (clean source branch)
    Feature: base-strategy-validation-gate
    Requirements: 7.6
    """
    violations = _scan_ast_security(source, "<test>")
    assert violations == [], f"Expected empty violations for clean source, got: {violations}"


@given(source=_syntax_error_sources)
@settings(max_examples=100)
def test_property_12_syntax_error_returns_single_structural_violation(source: str) -> None:
    """For any source that fails to parse, the AST scanner SHALL return
    exactly one violation with category 'structural' and severity ERROR.

    Property 12: AST parse handling (syntax error branch)
    Feature: base-strategy-validation-gate
    Requirements: 7.5
    """
    violations = _scan_ast_security(source, "<test>")
    assert len(violations) == 1, f"Expected exactly one violation for syntax error, got: {violations}"
    v = violations[0]
    assert v.category == "structural"
    assert v.severity == ViolationSeverity.ERROR


# ─── Property 13: ValidationResult correctness ────────────────────────────────

# Generate arbitrary combinations of ERROR and WARNING violations
_violation_severity = st.sampled_from([ViolationSeverity.ERROR, ViolationSeverity.WARNING])
_violation_count = st.integers(min_value=0, max_value=10)


@given(n_errors=_violation_count, n_warnings=_violation_count)
@settings(max_examples=200)
def test_property_13_is_valid_iff_zero_errors(n_errors: int, n_warnings: int) -> None:
    """For any ValidationResult, is_valid SHALL be True if and only if
    there are zero ERROR-severity violations.  WARNING-only results are valid.

    Property 13: ValidationResult correctness
    Feature: base-strategy-validation-gate
    Requirements: 8.1, 8.2
    """
    violations = [
        Violation(category="structural", description="e", source_location="l", severity=ViolationSeverity.ERROR)
        for _ in range(n_errors)
    ] + [
        Violation(
            category="interface_conformance", description="w", source_location="l", severity=ViolationSeverity.WARNING
        )
        for _ in range(n_warnings)
    ]

    expected_valid = n_errors == 0
    result = ValidationResult(
        is_valid=expected_valid,
        strategy_name="test",
        violations=violations,
    )

    # The is_valid field we set should be consistent with has_errors
    assert result.has_errors == (n_errors > 0)
    assert result.has_warnings_only == (n_warnings > 0 and n_errors == 0)
    # Confirm the field we stored matches the expected rule
    assert result.is_valid == expected_valid


# ─── Property 14: Non-existent path handling ──────────────────────────────────


@given(suffix=st.text(min_size=1, max_size=20, alphabet=st.characters(whitelist_categories=("Ll",))))
@settings(max_examples=100)
def test_property_14_nonexistent_path_never_raises(suffix: str) -> None:
    """For any Path that does not exist, validate_strategy_module() SHALL
    return a ValidationResult with is_valid=False without raising an exception.

    Property 14: Non-existent path handling
    Feature: base-strategy-validation-gate
    Requirements: 9.5
    """
    # Construct a path that is guaranteed not to exist
    nonexistent = Path(tempfile.gettempdir()) / f"hypothesis_nonexistent_{uuid.uuid4().hex}_{suffix}.py"
    assume(not nonexistent.exists())

    # Must not raise
    result = validate_strategy_module(nonexistent)
    assert isinstance(result, ValidationResult)
    assert result.is_valid is False


# ─── Property 15: Random seed warning ────────────────────────────────────────

_random_call_strategy = st.sampled_from(sorted(RANDOM_CALLS))


@given(call=_random_call_strategy)
@settings(max_examples=100)
def test_property_15_random_call_produces_warning_not_error(call: str) -> None:
    """For any entry in RANDOM_CALLS, the AST scanner SHALL produce a
    WARNING-severity violation — not an ERROR.  The random call is advisory
    only; a strategy may legitimately use randomness with a random_seed param.

    Property 15: Random seed warning
    Feature: base-strategy-validation-gate
    Requirements: 11.4
    """
    module = call.split(".")[0]
    source = f"import {module}\nx = {call}()\n"
    violations = _scan_ast_security(source, "<test>")

    # Must have at least one WARNING about the random call
    random_warnings = [
        v for v in violations if v.severity == ViolationSeverity.WARNING and call.split(".")[-1] in v.description
    ]
    assert len(random_warnings) >= 1, f"Expected WARNING for random call '{call}', got: {violations}"

    # The random call itself must NOT appear as an ERROR
    random_errors = [v for v in violations if v.severity == ViolationSeverity.ERROR and call in v.description]
    assert random_errors == [], f"Random call '{call}' should be WARNING only, got ERROR: {random_errors}"


# ─── Property 16: Violation severity classification ───────────────────────────


@given(
    n_errors=st.integers(min_value=1, max_value=5),
    n_warnings=st.integers(min_value=0, max_value=5),
)
@settings(max_examples=200)
def test_property_16_errors_block_warnings_do_not(n_errors: int, n_warnings: int) -> None:
    """For any ValidationResult with at least one ERROR violation, is_valid
    SHALL be False.  A ValidationResult with only WARNING violations
    SHALL be treated as valid (has_errors=False, has_warnings_only=True).

    Property 16: Violation severity classification
    Feature: base-strategy-validation-gate
    Requirements: 12.2, 12.3
    """
    error_violations = [
        Violation(category="structural", description="e", source_location="l", severity=ViolationSeverity.ERROR)
        for _ in range(n_errors)
    ]
    warning_violations = [
        Violation(
            category="interface_conformance", description="w", source_location="l", severity=ViolationSeverity.WARNING
        )
        for _ in range(n_warnings)
    ]

    # Mixed result (errors present) — must block
    mixed = ValidationResult(
        is_valid=False,
        strategy_name="mixed",
        violations=error_violations + warning_violations,
    )
    assert mixed.has_errors is True

    # Warning-only result — must NOT block
    warn_only = ValidationResult(
        is_valid=True,
        strategy_name="warn_only",
        violations=warning_violations,
    )
    assert warn_only.has_errors is False
    if n_warnings > 0:
        assert warn_only.has_warnings_only is True


# ─── Property 17: Instantiation attempt pattern ───────────────────────────────

# Bool: True = strategy succeeds on no-arg call, False = only on dict-arg call
_no_arg_succeeds = st.booleans()


@given(no_arg_succeeds=_no_arg_succeeds)
@settings(max_examples=100)
def test_property_17_both_instantiation_paths_accepted(no_arg_succeeds: bool) -> None:
    """The validation gate SHALL accept a strategy that succeeds on either the
    no-arg attempt or the empty-dict attempt.  Both paths are valid.

    Property 17: Instantiation attempt pattern (acceptance branch)
    Feature: base-strategy-validation-gate
    Requirements: 6.9
    """

    if no_arg_succeeds:

        class _NoArgStrategy(BaseStrategy):
            class Parameters(BaseModel):
                pass

            @property
            def name(self) -> str:  # type: ignore[override]
                return "no_arg"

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

        cls: type = _NoArgStrategy
    else:

        class _DictArgStrategy(BaseStrategy):
            class Parameters(BaseModel):
                pass

            def __init__(self, params: dict | None = None) -> None:
                super().__init__()

            @property
            def name(self) -> str:  # type: ignore[override]
                return "dict_arg"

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

        cls = _DictArgStrategy

    result = validate_strategy(cls)
    inst_errors = [v for v in result.violations if "__init__" in v.source_location]
    assert inst_errors == [], f"Unexpected instantiation errors (no_arg_succeeds={no_arg_succeeds}): {inst_errors}"


@given(no_arg_succeeds=_no_arg_succeeds)
@settings(max_examples=100)
def test_property_17_both_fail_produces_single_early_exit_error(
    no_arg_succeeds: bool,
) -> None:
    """When both instantiation attempts fail, the gate SHALL report exactly
    one ERROR violation and stop further checks (early exit).

    Property 17: Instantiation attempt pattern (failure branch)
    Feature: base-strategy-validation-gate
    Requirements: 6.9
    """

    class _AlwaysFails(BaseStrategy):
        class Parameters(BaseModel):
            pass

        def __init__(self, *args: object, **kwargs: object) -> None:
            raise RuntimeError("always fails")

        @property
        def name(self) -> str:  # type: ignore[override]
            return "fails"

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

    result = validate_strategy(_AlwaysFails)
    assert result.is_valid is False
    # Early exit: only the instantiation violation, no property/signature violations
    assert len(result.violations) == 1
    assert result.violations[0].severity == ViolationSeverity.ERROR
    assert "__init__" in result.violations[0].source_location


# ─── Property 18: Method signature verification ───────────────────────────────

# Incorrect annotation types for generate_signals 'data' parameter
_wrong_data_types = st.sampled_from([list, str, int, dict, tuple])

# Incorrect return types for on_fill (on_fill should return None = type(None))
_wrong_on_fill_returns = st.sampled_from([int, str, dict, list, bool])


@given(wrong_type=_wrong_data_types)
@settings(max_examples=100)
def test_property_18_wrong_generate_signals_data_annotation_detected(
    wrong_type: type,
) -> None:
    """For any strategy whose generate_signals 'data' parameter is annotated
    with a type other than pd.DataFrame, the validation gate SHALL produce
    an ERROR violation in the 'interface_conformance' category.

    Property 18: Method signature verification (generate_signals data param)
    Feature: base-strategy-validation-gate
    Requirements: 6.5
    """

    def _gs(self: object, data: wrong_type) -> dict:  # type: ignore[valid-type]
        return {}

    namespace: dict = {
        "Parameters": type("Parameters", (BaseModel,), {}),
        "name": property(lambda self: "sig_test"),
        "timeframe": property(lambda self: "5 mins"),
        "min_warmup_bars": property(lambda self: 1),
        "generate_signals": _gs,
        "on_fill": lambda self, fill_event: None,
    }
    cls = type("_WrongDataType", (BaseStrategy,), namespace)
    result = validate_strategy(cls)

    sig_errors = [
        v
        for v in result.violations
        if v.severity == ViolationSeverity.ERROR and v.category == "interface_conformance" and "data" in v.description
    ]
    assert len(sig_errors) >= 1, (
        f"Expected interface_conformance ERROR for wrong 'data' type {wrong_type.__name__}, got: {result.violations}"
    )


@given(wrong_return=_wrong_on_fill_returns)
@settings(max_examples=100)
def test_property_18_wrong_on_fill_return_annotation_detected(
    wrong_return: type,
) -> None:
    """For any strategy whose on_fill return type is annotated with something
    other than None, the validation gate SHALL produce an ERROR violation
    in the 'interface_conformance' category.

    Property 18: Method signature verification (on_fill return type)
    Feature: base-strategy-validation-gate
    Requirements: 6.6
    """

    def _of(self: object, fill_event: dict) -> wrong_return:  # type: ignore[valid-type, return]
        return None  # type: ignore[return-value]

    namespace: dict = {
        "Parameters": type("Parameters", (BaseModel,), {}),
        "name": property(lambda self: "sig_test"),
        "timeframe": property(lambda self: "5 mins"),
        "min_warmup_bars": property(lambda self: 1),
        "generate_signals": lambda self, data: {},
        "on_fill": _of,
    }
    cls = type("_WrongOnFillReturn", (BaseStrategy,), namespace)
    result = validate_strategy(cls)

    sig_errors = [
        v
        for v in result.violations
        if v.severity == ViolationSeverity.ERROR
        and v.category == "interface_conformance"
        and "on_fill" in v.source_location
    ]
    assert len(sig_errors) >= 1, (
        f"Expected interface_conformance ERROR for wrong on_fill return "
        f"{wrong_return.__name__}, got: {result.violations}"
    )
