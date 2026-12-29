"""Unit tests for src/data/historical/progress.py — Tasks 1.3 and 1.4 (data-download-standalone).

Covers:
  Req 6.1 — ProgressEvent construction and field validation
  Req 6.5 — JSON serialization round-trip

Test structure:
  TestProgressEventConstruction  -- minimal + full construction, default values
  TestProgressEventEventTypes    -- all valid event_type variants
  TestProgressEventPercentage    -- ge/le boundary constraints
  TestProgressEventStrictMode    -- strict=True type enforcement
  TestProgressEventJSONRoundTrip -- model_dump_json / model_validate_json
  TestProgressEventModuleAll     -- __all__ shape
"""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from src.data.historical.progress import ProgressEvent, __all__


class TestProgressEventConstruction:
    """Tests for ProgressEvent construction and default field values."""

    def test_minimal_construction_with_required_fields(self) -> None:
        """Verifies the testing criterion from tasks.md Task 1.3."""
        ev = ProgressEvent(event_type="chunk_complete", symbol="AAPL")
        assert ev.event_type == "chunk_complete"
        assert ev.symbol == "AAPL"

    def test_default_symbols_completed_is_zero(self) -> None:
        ev = ProgressEvent(event_type="chunk_complete", symbol="AAPL")
        assert ev.symbols_completed == 0

    def test_default_symbols_total_is_zero(self) -> None:
        ev = ProgressEvent(event_type="chunk_complete", symbol="AAPL")
        assert ev.symbols_total == 0

    def test_default_bars_downloaded_is_zero(self) -> None:
        ev = ProgressEvent(event_type="chunk_complete", symbol="AAPL")
        assert ev.bars_downloaded == 0

    def test_default_percentage_is_zero(self) -> None:
        ev = ProgressEvent(event_type="chunk_complete", symbol="AAPL")
        assert ev.percentage == 0.0

    def test_default_eta_seconds_is_none(self) -> None:
        ev = ProgressEvent(event_type="chunk_complete", symbol="AAPL")
        assert ev.eta_seconds is None

    def test_default_error_message_is_none(self) -> None:
        ev = ProgressEvent(event_type="chunk_complete", symbol="AAPL")
        assert ev.error_message is None

    def test_default_status_is_in_progress(self) -> None:
        ev = ProgressEvent(event_type="chunk_complete", symbol="AAPL")
        assert ev.status == "in_progress"

    def test_full_construction_stores_all_fields(self) -> None:
        ev = ProgressEvent(
            event_type="symbol_complete",
            symbol="MSFT",
            symbols_completed=3,
            symbols_total=10,
            bars_downloaded=1170,
            percentage=30.0,
            eta_seconds=110.5,
            error_message=None,
            status="in_progress",
        )
        assert ev.event_type == "symbol_complete"
        assert ev.symbol == "MSFT"
        assert ev.symbols_completed == 3
        assert ev.symbols_total == 10
        assert ev.bars_downloaded == 1170
        assert ev.percentage == 30.0
        assert ev.eta_seconds == 110.5
        assert ev.error_message is None
        assert ev.status == "in_progress"

    def test_error_event_carries_message_and_failed_status(self) -> None:
        ev = ProgressEvent(
            event_type="error",
            symbol="GOOG",
            error_message="Market data subscription missing (code 354)",
            status="failed",
        )
        assert ev.event_type == "error"
        assert ev.error_message == "Market data subscription missing (code 354)"
        assert ev.status == "failed"

    def test_eta_seconds_accepts_float(self) -> None:
        ev = ProgressEvent(event_type="chunk_complete", symbol="AAPL", eta_seconds=45.3)
        assert ev.eta_seconds == 45.3

    def test_eta_seconds_accepts_explicit_none(self) -> None:
        ev = ProgressEvent(event_type="chunk_complete", symbol="AAPL", eta_seconds=None)
        assert ev.eta_seconds is None


class TestProgressEventEventTypes:
    """Tests for all documented event_type variants (Req 6.1)."""

    @pytest.mark.parametrize(
        "event_type",
        ["chunk_complete", "symbol_complete", "batch_complete", "error"],
    )
    def test_all_documented_event_types_are_valid(self, event_type: str) -> None:
        ev = ProgressEvent(event_type=event_type, symbol="SPY")
        assert ev.event_type == event_type


class TestProgressEventPercentage:
    """Tests for percentage field ge=0.0 le=100.0 constraints (Req 6.1)."""

    def test_percentage_exactly_zero_is_valid(self) -> None:
        ev = ProgressEvent(event_type="chunk_complete", symbol="AAPL", percentage=0.0)
        assert ev.percentage == 0.0

    def test_percentage_exactly_one_hundred_is_valid(self) -> None:
        ev = ProgressEvent(event_type="batch_complete", symbol="AAPL", percentage=100.0)
        assert ev.percentage == 100.0

    def test_percentage_midrange_is_valid(self) -> None:
        ev = ProgressEvent(event_type="chunk_complete", symbol="AAPL", percentage=50.5)
        assert ev.percentage == 50.5

    def test_percentage_just_below_zero_raises(self) -> None:
        """ge=0.0 — any float below zero must raise ValidationError."""
        with pytest.raises(ValidationError):
            ProgressEvent(event_type="chunk_complete", symbol="AAPL", percentage=-0.001)

    def test_percentage_just_above_one_hundred_raises(self) -> None:
        """le=100.0 — any float above 100 must raise ValidationError."""
        with pytest.raises(ValidationError):
            ProgressEvent(event_type="chunk_complete", symbol="AAPL", percentage=100.001)

    def test_percentage_negative_one_float_raises(self) -> None:
        """Mirrors the spec example of -1 (tested as float -1.0)."""
        with pytest.raises(ValidationError):
            ProgressEvent(event_type="chunk_complete", symbol="AAPL", percentage=-1.0)

    def test_percentage_one_hundred_one_float_raises(self) -> None:
        """Mirrors the spec example of 101 (tested as float 101.0)."""
        with pytest.raises(ValidationError):
            ProgressEvent(event_type="chunk_complete", symbol="AAPL", percentage=101.0)


class TestProgressEventStrictMode:
    """Tests for strict=True type enforcement (Req 6.1)."""

    def test_strict_mode_rejects_int_for_symbol(self) -> None:
        """Core strict-mode test mandated by Task 1.4 spec."""
        with pytest.raises(ValidationError):
            ProgressEvent(event_type="chunk_complete", symbol=123)  # type: ignore[arg-type]

    def test_strict_mode_rejects_int_for_event_type(self) -> None:
        with pytest.raises(ValidationError):
            ProgressEvent(event_type=99, symbol="AAPL")  # type: ignore[arg-type]

    def test_strict_mode_rejects_string_for_symbols_completed(self) -> None:
        with pytest.raises(ValidationError):
            ProgressEvent(  # type: ignore[call-overload]
                event_type="chunk_complete", symbol="AAPL", symbols_completed="3"
            )

    def test_strict_mode_rejects_string_for_bars_downloaded(self) -> None:
        with pytest.raises(ValidationError):
            ProgressEvent(  # type: ignore[call-overload]
                event_type="chunk_complete", symbol="AAPL", bars_downloaded="100"
            )

    def test_strict_mode_rejects_int_for_percentage(self) -> None:
        """In strict mode, float fields do not accept int values."""
        with pytest.raises(ValidationError):
            ProgressEvent(  # type: ignore[call-overload]
                event_type="chunk_complete", symbol="AAPL", percentage=50
            )

    def test_strict_mode_rejects_float_for_symbols_total(self) -> None:
        """int fields must not accept float in strict mode."""
        with pytest.raises(ValidationError):
            ProgressEvent(  # type: ignore[call-overload]
                event_type="chunk_complete", symbol="AAPL", symbols_total=5.0
            )


class TestProgressEventJSONRoundTrip:
    """Tests for JSON serialization/deserialization round-trip (Req 6.5)."""

    def test_roundtrip_minimal_event(self) -> None:
        original = ProgressEvent(event_type="chunk_complete", symbol="AAPL")
        json_str = original.model_dump_json()
        restored = ProgressEvent.model_validate_json(json_str)
        assert restored.event_type == original.event_type
        assert restored.symbol == original.symbol
        assert restored.symbols_completed == original.symbols_completed
        assert restored.symbols_total == original.symbols_total
        assert restored.bars_downloaded == original.bars_downloaded
        assert restored.percentage == original.percentage
        assert restored.eta_seconds == original.eta_seconds
        assert restored.error_message == original.error_message
        assert restored.status == original.status

    def test_roundtrip_full_event_equals_original(self) -> None:
        original = ProgressEvent(
            event_type="symbol_complete",
            symbol="TSLA",
            symbols_completed=5,
            symbols_total=20,
            bars_downloaded=1950,
            percentage=25.0,
            eta_seconds=300.0,
            error_message=None,
            status="in_progress",
        )
        json_str = original.model_dump_json()
        restored = ProgressEvent.model_validate_json(json_str)
        assert restored == original

    def test_roundtrip_error_event_preserves_message(self) -> None:
        original = ProgressEvent(
            event_type="error",
            symbol="GOOG",
            error_message="Market data subscription missing (code 354)",
            status="failed",
        )
        json_str = original.model_dump_json()
        restored = ProgressEvent.model_validate_json(json_str)
        assert restored.error_message == original.error_message
        assert restored.status == original.status

    def test_roundtrip_with_eta_seconds(self) -> None:
        original = ProgressEvent(
            event_type="chunk_complete",
            symbol="NVDA",
            percentage=42.5,
            eta_seconds=87.3,
        )
        json_str = original.model_dump_json()
        restored = ProgressEvent.model_validate_json(json_str)
        assert restored.eta_seconds == original.eta_seconds
        assert restored.percentage == original.percentage

    def test_json_string_contains_correct_field_values(self) -> None:
        ev = ProgressEvent(event_type="chunk_complete", symbol="AMZN", percentage=10.0)
        json_str = ev.model_dump_json()
        parsed = json.loads(json_str)
        assert parsed["event_type"] == "chunk_complete"
        assert parsed["symbol"] == "AMZN"
        assert parsed["percentage"] == 10.0


class TestProgressEventModuleAll:
    """Tests for __all__ exports."""

    def test_contains_exactly_one_name(self) -> None:
        assert len(__all__) == 1

    def test_contains_progress_event(self) -> None:
        assert "ProgressEvent" in __all__

    def test_is_a_list(self) -> None:
        assert isinstance(__all__, list)
