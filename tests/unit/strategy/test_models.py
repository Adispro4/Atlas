"""Unit tests for src/strategy/models.py.

Covers SignalMetadata and SignalOutput Pydantic models.

Test strategy
-------------
* Valid inputs — confirm acceptance at all boundary values.
* Invalid inputs — confirm ValidationError is raised with the correct
  field name in the error detail.
* Strict-mode enforcement — confirm that type coercion is rejected
  (e.g. string "1" for an int field).
* Extra-field behaviour — SignalMetadata must accept additional fields;
  SignalOutput must reject them (strict, no extra).

Requirements traced: 4.1, 4.2, 4.3, 4.4, 4.5, 5.1, 5.2, 5.3, 5.4, 5.5
"""

import pytest
from pydantic import ValidationError

from src.strategy.models import SignalMetadata, SignalOutput


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _valid_metadata(**overrides) -> dict:
    """Return a minimal valid metadata dict, optionally overriding fields."""
    base = {"stop_loss_price": 150.0, "take_profit_price": 180.0}
    base.update(overrides)
    return base


def _valid_signal(**overrides) -> dict:
    """Return a minimal valid SignalOutput dict, optionally overriding fields."""
    base = {
        "signal": 1,
        "confidence": 0.8,
        "target_position_size": 100.0,
        "metadata": _valid_metadata(),
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# SignalMetadata — valid inputs
# ---------------------------------------------------------------------------


class TestSignalMetadataValid:
    """SignalMetadata accepts all valid inputs."""

    def test_minimal_valid_metadata(self):
        m = SignalMetadata(stop_loss_price=150.0, take_profit_price=180.0)
        assert m.stop_loss_price == 150.0
        assert m.take_profit_price == 180.0

    def test_small_positive_prices(self):
        m = SignalMetadata(stop_loss_price=0.01, take_profit_price=0.02)
        assert m.stop_loss_price == 0.01

    def test_large_prices(self):
        m = SignalMetadata(stop_loss_price=99999.99, take_profit_price=100000.0)
        assert m.take_profit_price == 100000.0

    def test_extra_fields_are_accepted(self):
        """Req 5.3 / 5.4 — extra fields must be allowed."""
        m = SignalMetadata(
            stop_loss_price=150.0,
            take_profit_price=180.0,
            atr=2.5,
            rsi=55.0,
            label="breakout",
        )
        assert m.atr == 2.5  # type: ignore[attr-defined]
        assert m.rsi == 55.0  # type: ignore[attr-defined]
        assert m.label == "breakout"  # type: ignore[attr-defined]

    def test_extra_field_json_serialisable(self):
        """Extra fields must survive model_dump() for audit persistence."""
        m = SignalMetadata(
            stop_loss_price=150.0,
            take_profit_price=180.0,
            custom_flag=True,
        )
        dumped = m.model_dump()
        assert dumped["custom_flag"] is True

    def test_from_dict_via_model_validate(self):
        m = SignalMetadata.model_validate({"stop_loss_price": 100.0, "take_profit_price": 110.0})
        assert m.stop_loss_price == 100.0


# ---------------------------------------------------------------------------
# SignalMetadata — invalid inputs (fail-fast)
# ---------------------------------------------------------------------------


class TestSignalMetadataInvalid:
    """SignalMetadata raises ValidationError on constraint violations."""

    def test_stop_loss_zero_raises(self):
        """Req 5.1 — stop_loss_price must be > 0."""
        with pytest.raises(ValidationError) as exc_info:
            SignalMetadata(stop_loss_price=0.0, take_profit_price=180.0)
        errors = exc_info.value.errors()
        assert any(e["loc"] == ("stop_loss_price",) for e in errors)

    def test_stop_loss_negative_raises(self):
        with pytest.raises(ValidationError) as exc_info:
            SignalMetadata(stop_loss_price=-1.0, take_profit_price=180.0)
        errors = exc_info.value.errors()
        assert any(e["loc"] == ("stop_loss_price",) for e in errors)

    def test_take_profit_zero_raises(self):
        """Req 5.2 — take_profit_price must be > 0."""
        with pytest.raises(ValidationError) as exc_info:
            SignalMetadata(stop_loss_price=150.0, take_profit_price=0.0)
        errors = exc_info.value.errors()
        assert any(e["loc"] == ("take_profit_price",) for e in errors)

    def test_take_profit_negative_raises(self):
        with pytest.raises(ValidationError) as exc_info:
            SignalMetadata(stop_loss_price=150.0, take_profit_price=-5.0)
        errors = exc_info.value.errors()
        assert any(e["loc"] == ("take_profit_price",) for e in errors)

    def test_stop_loss_string_raises_strict_mode(self):
        """Req 5.5 — strict mode: string must not coerce to float."""
        with pytest.raises(ValidationError) as exc_info:
            SignalMetadata(stop_loss_price="150.0", take_profit_price=180.0)  # type: ignore[arg-type]
        errors = exc_info.value.errors()
        assert any(e["loc"] == ("stop_loss_price",) for e in errors)

    def test_take_profit_bool_raises_strict_mode(self):
        """Req 5.5 — strict mode: bool must not coerce to float.

        Note: Pydantic v2 explicitly accepts int for float fields even in
        strict mode (int is a numeric subtype of float in Python's type
        system — see Pydantic v2 docs §strict-mode).  The meaningful
        strict-mode rejection for float fields is non-numeric types such
        as bool, str, None, and list.
        """
        with pytest.raises(ValidationError) as exc_info:
            SignalMetadata(stop_loss_price=150.0, take_profit_price=True)  # type: ignore[arg-type]
        errors = exc_info.value.errors()
        assert any(e["loc"] == ("take_profit_price",) for e in errors)

    def test_stop_loss_none_raises(self):
        with pytest.raises(ValidationError):
            SignalMetadata(stop_loss_price=None, take_profit_price=180.0)  # type: ignore[arg-type]

    def test_missing_required_field_raises(self):
        with pytest.raises(ValidationError):
            SignalMetadata(stop_loss_price=150.0)  # type: ignore[call-arg]


# ---------------------------------------------------------------------------
# SignalOutput — valid inputs (boundary values)
# ---------------------------------------------------------------------------


class TestSignalOutputValid:
    """SignalOutput accepts all valid inputs including boundary values."""

    @pytest.mark.parametrize("signal", [-1, 0, 1])
    def test_all_valid_signal_values(self, signal):
        """Req 4.1 — signal must be int in {-1, 0, 1}."""
        so = SignalOutput(**_valid_signal(signal=signal))
        assert so.signal == signal

    @pytest.mark.parametrize("confidence", [0.0, 0.5, 1.0])
    def test_confidence_boundary_values(self, confidence):
        """Req 4.2 — confidence in [0.0, 1.0] inclusive."""
        so = SignalOutput(**_valid_signal(confidence=confidence))
        assert so.confidence == confidence

    def test_target_position_size_zero(self):
        """Req 4.3 — target_position_size >= 0.0; zero is valid."""
        so = SignalOutput(**_valid_signal(target_position_size=0.0))
        assert so.target_position_size == 0.0

    def test_target_position_size_large(self):
        so = SignalOutput(**_valid_signal(target_position_size=1_000_000.0))
        assert so.target_position_size == 1_000_000.0

    def test_metadata_nested_model_accepted(self):
        """Req 4.4 — metadata must be a valid SignalMetadata."""
        meta = SignalMetadata(stop_loss_price=100.0, take_profit_price=120.0)
        so = SignalOutput(
            signal=0,
            confidence=0.5,
            target_position_size=50.0,
            metadata=meta,
        )
        assert so.metadata.stop_loss_price == 100.0

    def test_metadata_from_dict_accepted(self):
        """SignalOutput accepts a raw dict for metadata (Pydantic coerces it)."""
        so = SignalOutput(**_valid_signal())
        assert isinstance(so.metadata, SignalMetadata)

    def test_signal_minus_one_boundary(self):
        so = SignalOutput(**_valid_signal(signal=-1))
        assert so.signal == -1

    def test_signal_plus_one_boundary(self):
        so = SignalOutput(**_valid_signal(signal=1))
        assert so.signal == 1


# ---------------------------------------------------------------------------
# SignalOutput — invalid inputs (fail-fast)
# ---------------------------------------------------------------------------


class TestSignalOutputInvalid:
    """SignalOutput raises ValidationError on constraint violations."""

    def test_signal_out_of_range_high(self):
        """Req 4.1 — signal > 1 must be rejected."""
        with pytest.raises(ValidationError) as exc_info:
            SignalOutput(**_valid_signal(signal=2))
        errors = exc_info.value.errors()
        assert any(e["loc"] == ("signal",) for e in errors)

    def test_signal_out_of_range_low(self):
        """Req 4.1 — signal < -1 must be rejected."""
        with pytest.raises(ValidationError) as exc_info:
            SignalOutput(**_valid_signal(signal=-2))
        errors = exc_info.value.errors()
        assert any(e["loc"] == ("signal",) for e in errors)

    def test_signal_string_rejected_strict_mode(self):
        """Req 4.5 — strict mode: string "1" must not coerce to int."""
        with pytest.raises(ValidationError) as exc_info:
            SignalOutput(**_valid_signal(signal="1"))  # type: ignore[arg-type]
        errors = exc_info.value.errors()
        assert any(e["loc"] == ("signal",) for e in errors)

    def test_confidence_above_one_rejected(self):
        """Req 4.2 — confidence > 1.0 must be rejected."""
        with pytest.raises(ValidationError) as exc_info:
            SignalOutput(**_valid_signal(confidence=1.001))
        errors = exc_info.value.errors()
        assert any(e["loc"] == ("confidence",) for e in errors)

    def test_confidence_below_zero_rejected(self):
        with pytest.raises(ValidationError) as exc_info:
            SignalOutput(**_valid_signal(confidence=-0.001))
        errors = exc_info.value.errors()
        assert any(e["loc"] == ("confidence",) for e in errors)

    def test_confidence_string_rejected_strict_mode(self):
        """Req 4.5 — strict mode: string "0.5" must not coerce to float."""
        with pytest.raises(ValidationError) as exc_info:
            SignalOutput(**_valid_signal(confidence="0.5"))  # type: ignore[arg-type]
        errors = exc_info.value.errors()
        assert any(e["loc"] == ("confidence",) for e in errors)

    def test_target_position_size_negative_rejected(self):
        """Req 4.3 — target_position_size < 0 must be rejected."""
        with pytest.raises(ValidationError) as exc_info:
            SignalOutput(**_valid_signal(target_position_size=-1.0))
        errors = exc_info.value.errors()
        assert any(e["loc"] == ("target_position_size",) for e in errors)

    def test_target_position_size_string_rejected_strict_mode(self):
        with pytest.raises(ValidationError) as exc_info:
            SignalOutput(**_valid_signal(target_position_size="100.0"))  # type: ignore[arg-type]
        errors = exc_info.value.errors()
        assert any(e["loc"] == ("target_position_size",) for e in errors)

    def test_invalid_metadata_propagates_error(self):
        """Req 4.4 — invalid nested metadata must cause ValidationError."""
        with pytest.raises(ValidationError):
            SignalOutput(**_valid_signal(metadata={"stop_loss_price": -1.0, "take_profit_price": 180.0}))

    def test_missing_metadata_raises(self):
        with pytest.raises(ValidationError):
            SignalOutput(signal=1, confidence=0.5, target_position_size=10.0)  # type: ignore[call-arg]

    def test_signal_float_rejected_strict_mode(self):
        """Req 4.5 — strict mode: float 1.0 must not coerce to int signal."""
        with pytest.raises(ValidationError) as exc_info:
            SignalOutput(**_valid_signal(signal=1.0))  # type: ignore[arg-type]
        errors = exc_info.value.errors()
        assert any(e["loc"] == ("signal",) for e in errors)


# ---------------------------------------------------------------------------
# Module __all__ exports
# ---------------------------------------------------------------------------


class TestModuleAll:
    """Verify __all__ is correct and sorted."""

    def test_all_contains_exactly_seven_names(self):
        from src.strategy import models as m

        assert len(m.__all__) == 7

    def test_all_contains_expected_names(self):
        from src.strategy import models as m

        assert set(m.__all__) == {
            "BacktestAssumptions",
            "PortfolioTarget",
            "PortfolioTargetDict",
            "PositionView",
            "SignalDict",
            "SignalMetadata",
            "SignalOutput",
        }

    def test_all_is_sorted(self):
        from src.strategy import models as m

        assert m.__all__ == sorted(m.__all__)


# ── Entry stop price ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(("side", "limit"), [(1, None), (1, 100.0), (1, 102.0), (-1, None), (-1, 100.0), (-1, 98.0)])
def test_an_entry_stop_with_a_limit_at_or_beyond_it(side: int, limit: float | None) -> None:
    metadata = _valid_metadata(entry_stop_price=100.0, limit_price=limit)
    assert SignalOutput.model_validate(_valid_signal(signal=side, metadata=metadata)).metadata.limit_price == limit


@pytest.mark.parametrize(("side", "limit"), [(1, 99.99), (-1, 100.01)])
def test_a_limit_better_than_the_entry_stop_is_refused(side: int, limit: float) -> None:
    metadata = _valid_metadata(entry_stop_price=100.0, limit_price=limit)
    with pytest.raises(ValidationError, match="better than entry_stop_price"):
        SignalOutput.model_validate(_valid_signal(signal=side, metadata=metadata))


@pytest.mark.parametrize("name", ["entry_stop_price", "limit_price"])
@pytest.mark.parametrize("price", [0.0, -1.0, float("nan"), float("inf")])
def test_an_entry_price_that_is_not_positive_and_finite_is_refused(name: str, price: float) -> None:
    with pytest.raises(ValidationError, match=name):
        SignalMetadata.model_validate(_valid_metadata(**{name: price}))
