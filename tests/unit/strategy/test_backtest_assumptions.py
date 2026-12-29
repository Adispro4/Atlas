"""Unit and property tests for BacktestAssumptions model (Feature 9.9).

Tests cover the 4 correctness properties from the design document
(round-trip serialization, invalid rejection, forward-compat,
backward-compat) plus deterministic unit tests for default construction,
immutability, and strict-mode enforcement.

Requirements traced: Req 1.1, 1.2, 1.3, 1.4, 1.5, 1.6
"""

from __future__ import annotations

import json

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from src.strategy.models import BacktestAssumptions


# ---------------------------------------------------------------------------
# Property 1 — round-trip serialization (Req 1.4)
# ---------------------------------------------------------------------------


@settings(max_examples=100)
@given(timing=st.sampled_from(["NEXT_OPEN", "SAME_CLOSE"]))
def test_property_1_round_trip_serialization(timing: str) -> None:
    """For any valid BacktestAssumptions, serialize→deserialize produces an equal object."""
    original = BacktestAssumptions(execution_timing=timing)
    blob = original.model_dump_json()
    restored = BacktestAssumptions.model_validate_json(blob)
    assert restored == original
    assert restored.execution_timing == timing


# ---------------------------------------------------------------------------
# Property 2 — invalid execution_timing rejection (Req 1.3)
# ---------------------------------------------------------------------------


@settings(max_examples=100)
@given(
    value=st.one_of(
        st.integers(),
        st.none(),
        st.booleans(),
        st.floats(allow_nan=False),
        st.text().filter(lambda s: s.upper() not in {"NEXT_OPEN", "SAME_CLOSE"}),
    )
)
def test_property_2_invalid_execution_timing_rejected(value: object) -> None:
    """Any value outside the valid Literal set raises ValidationError."""
    with pytest.raises(ValidationError):
        BacktestAssumptions(execution_timing=value)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Property 3 — forward-compatible deserialization (Req 1.5)
# ---------------------------------------------------------------------------


@settings(max_examples=100)
@given(
    timing=st.sampled_from(["NEXT_OPEN", "SAME_CLOSE"]),
    extra_fields=st.dictionaries(
        st.text(min_size=1, max_size=20).filter(lambda k: k != "execution_timing"),
        st.one_of(st.integers(), st.text(max_size=20), st.booleans()),
        max_size=5,
    ),
)
def test_property_3_forward_compatible_deserialization(
    timing: str,
    extra_fields: dict[str, object],
) -> None:
    """JSON with recognized + unrecognized keys deserializes successfully, ignoring extras."""
    payload = {"execution_timing": timing, **extra_fields}
    blob = json.dumps(payload)
    result = BacktestAssumptions.model_validate_json(blob)
    assert result.execution_timing == timing


# ---------------------------------------------------------------------------
# Property 4 — backward-compatible deserialization (Req 1.5)
# ---------------------------------------------------------------------------


@settings(max_examples=100)
@given(
    extra_fields=st.dictionaries(
        st.text(min_size=1, max_size=20).filter(lambda k: k != "execution_timing"),
        st.one_of(st.integers(), st.text(max_size=20)),
        max_size=5,
    ),
)
def test_property_4_backward_compatible_deserialization(
    extra_fields: dict[str, object],
) -> None:
    """JSON missing execution_timing deserializes to the NEXT_OPEN default."""
    blob = json.dumps(extra_fields)
    result = BacktestAssumptions.model_validate_json(blob)
    assert result.execution_timing == "NEXT_OPEN"


# ---------------------------------------------------------------------------
# Deterministic unit tests (Req 1.1, 1.2, 1.3, 1.6)
# ---------------------------------------------------------------------------


class TestBacktestAssumptionsUnit:
    """Deterministic unit tests for construction, immutability, and strict mode."""

    def test_default_construction(self) -> None:
        """BacktestAssumptions() defaults to NEXT_OPEN (AC-1.2)."""
        a = BacktestAssumptions()
        assert a.execution_timing == "NEXT_OPEN"

    def test_same_close_construction(self) -> None:
        """Explicit SAME_CLOSE is accepted."""
        a = BacktestAssumptions(execution_timing="SAME_CLOSE")
        assert a.execution_timing == "SAME_CLOSE"

    def test_frozen_immutability(self) -> None:
        """Attribute assignment after construction raises (AC-1.6)."""
        a = BacktestAssumptions()
        with pytest.raises(ValidationError):
            a.execution_timing = "SAME_CLOSE"  # type: ignore[misc]

    def test_strict_rejects_int(self) -> None:
        """Integer value raises ValidationError (AC-1.3, strict mode)."""
        with pytest.raises(ValidationError):
            BacktestAssumptions(execution_timing=1)  # type: ignore[arg-type]

    def test_strict_rejects_none(self) -> None:
        """None value raises ValidationError."""
        with pytest.raises(ValidationError):
            BacktestAssumptions(execution_timing=None)  # type: ignore[arg-type]

    def test_strict_rejects_lowercase(self) -> None:
        """Lowercase string not in Literal set raises ValidationError (strict Literal)."""
        with pytest.raises(ValidationError):
            BacktestAssumptions(execution_timing="next_open")  # type: ignore[arg-type]

    def test_extra_ignore_strips_unknown_fields(self) -> None:
        """extra='ignore' drops unrecognized keys (forward-compat, NFR-4)."""
        a = BacktestAssumptions.model_validate({"execution_timing": "NEXT_OPEN", "future_field": 42})
        assert a.execution_timing == "NEXT_OPEN"
        assert not hasattr(a, "future_field")

    def test_empty_json_object_defaults(self) -> None:
        """Parsing '{}' returns model defaults."""
        a = BacktestAssumptions.model_validate_json("{}")
        assert a.execution_timing == "NEXT_OPEN"

    def test_model_dump_json_round_trip(self) -> None:
        """model_dump_json produces parseable JSON with correct field."""
        a = BacktestAssumptions(execution_timing="SAME_CLOSE")
        blob = a.model_dump_json()
        parsed = json.loads(blob)
        assert parsed == {"execution_timing": "SAME_CLOSE"}
