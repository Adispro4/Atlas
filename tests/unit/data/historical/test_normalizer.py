"""Unit tests for DataNormalizer and NormalizationResult.

Coverage target per tasks.md Task 3.1:

  NormalizationResult (test_result_*)
  -------------------------------------
  * Positional construction matches field order (success, gaps_detected,
    placeholders_inserted, error_message)
  * error_message defaults to None when omitted
  * All fields accessible individually
  * Frozen -- mutation raises FrozenInstanceError on every field
  * Equality semantics -- two equal instances compare equal
  * Inequality -- different field values are not equal
  * is_dataclass() returns True
  * Exactly four fields defined

  DataNormalizer.__init__ (test_init_*)
  ----------------------------------------
  * Instantiates without error when given mock dependencies
  * Stores the injected ParquetStore as _store private attribute
  * Stores the injected MetadataIndex as _metadata private attribute
  * Works with real ParquetStore + MetadataIndex instances (tmp_path)
  * Two independent instances hold separate dependency references

Verify offline:
    pytest tests/unit/data/historical/test_normalizer.py -v -k "test_init or test_result"

Requirement Trace: Req 7.5, 7.6, 10.1
"""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pandas as pd
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from src.data.historical.metadata import MetadataIndex
from src.data.historical.normalizer import DataNormalizer, NormalizationResult
from src.data.historical.parquet_store import ParquetStore


if TYPE_CHECKING:
    from pathlib import Path


# ---------------------------------------------------------------------------
# TestNormalizationResult
# ---------------------------------------------------------------------------


class TestNormalizationResult:
    """Tests for the NormalizationResult frozen dataclass."""

    # ------------------------------------------------------------------
    # Construction
    # ------------------------------------------------------------------

    def test_result_positional_args_map_to_correct_fields(self) -> None:
        """Positional arg order: success, gaps_detected, placeholders_inserted."""
        r = NormalizationResult(True, 7, 3)

        assert r.success is True
        assert r.gaps_detected == 7
        assert r.placeholders_inserted == 3
        assert r.error_message is None

    def test_result_error_message_defaults_to_none(self) -> None:
        """Omitting the fourth argument leaves error_message as None."""
        r = NormalizationResult(True, 0, 0)

        assert r.error_message is None

    def test_result_all_fields_set_via_keyword_arguments(self) -> None:
        """All four fields are set correctly when using keyword syntax."""
        r = NormalizationResult(
            success=False,
            gaps_detected=42,
            placeholders_inserted=39,
            error_message="contiguity verification failed",
        )

        assert r.success is False
        assert r.gaps_detected == 42
        assert r.placeholders_inserted == 39
        assert r.error_message == "contiguity verification failed"

    def test_result_success_true_with_zero_counts(self) -> None:
        """Successful normalisation with no gaps detected."""
        r = NormalizationResult(success=True, gaps_detected=0, placeholders_inserted=0)

        assert r.success is True
        assert r.gaps_detected == 0
        assert r.placeholders_inserted == 0
        assert r.error_message is None

    def test_result_success_false_with_error_message(self) -> None:
        """Failure result carries an error_message."""
        msg = "RuntimeError: contiguous index could not be constructed"
        r = NormalizationResult(False, 10, 5, msg)

        assert r.success is False
        assert r.error_message == msg

    # ------------------------------------------------------------------
    # Immutability (frozen=True)
    # ------------------------------------------------------------------

    def test_result_is_frozen_raises_on_success_mutation(self) -> None:
        """Attempting to mutate 'success' raises FrozenInstanceError."""
        r = NormalizationResult(True, 0, 0)

        with pytest.raises(dataclasses.FrozenInstanceError):
            r.success = False  # type: ignore[misc]

    def test_result_is_frozen_raises_on_gaps_detected_mutation(self) -> None:
        """Attempting to mutate 'gaps_detected' raises FrozenInstanceError."""
        r = NormalizationResult(True, 5, 4)

        with pytest.raises(dataclasses.FrozenInstanceError):
            r.gaps_detected = 99  # type: ignore[misc]

    def test_result_is_frozen_raises_on_placeholders_inserted_mutation(self) -> None:
        """Attempting to mutate 'placeholders_inserted' raises FrozenInstanceError."""
        r = NormalizationResult(True, 5, 4)

        with pytest.raises(dataclasses.FrozenInstanceError):
            r.placeholders_inserted = 0  # type: ignore[misc]

    def test_result_is_frozen_raises_on_error_message_mutation(self) -> None:
        """Attempting to mutate 'error_message' raises FrozenInstanceError."""
        r = NormalizationResult(False, 3, 2, "original error")

        with pytest.raises(dataclasses.FrozenInstanceError):
            r.error_message = "replaced error"  # type: ignore[misc]

    # ------------------------------------------------------------------
    # Equality and inequality
    # ------------------------------------------------------------------

    def test_result_equality_two_identical_instances_compare_equal(self) -> None:
        """Two NormalizationResult instances with identical fields are equal."""
        r1 = NormalizationResult(True, 8, 8, None)
        r2 = NormalizationResult(True, 8, 8, None)

        assert r1 == r2

    def test_result_equality_identical_with_error_message(self) -> None:
        """Equality holds when both instances carry the same error_message."""
        msg = "some error"
        r1 = NormalizationResult(False, 1, 0, msg)
        r2 = NormalizationResult(False, 1, 0, msg)

        assert r1 == r2

    def test_result_inequality_different_success_flag(self) -> None:
        """Instances differing only in 'success' are not equal."""
        r1 = NormalizationResult(True, 0, 0)
        r2 = NormalizationResult(False, 0, 0)

        assert r1 != r2

    def test_result_inequality_different_gaps_detected(self) -> None:
        """Instances differing only in 'gaps_detected' are not equal."""
        r1 = NormalizationResult(True, 5, 5)
        r2 = NormalizationResult(True, 6, 5)

        assert r1 != r2

    def test_result_inequality_different_placeholders_inserted(self) -> None:
        """Instances differing only in 'placeholders_inserted' are not equal."""
        r1 = NormalizationResult(True, 5, 4)
        r2 = NormalizationResult(True, 5, 5)

        assert r1 != r2

    def test_result_inequality_different_error_message(self) -> None:
        """Instances differing only in 'error_message' are not equal."""
        r1 = NormalizationResult(False, 1, 0, "error A")
        r2 = NormalizationResult(False, 1, 0, "error B")

        assert r1 != r2

    # ------------------------------------------------------------------
    # Dataclass introspection
    # ------------------------------------------------------------------

    def test_result_is_a_dataclass(self) -> None:
        """dataclasses.is_dataclass() reports True for NormalizationResult."""
        assert dataclasses.is_dataclass(NormalizationResult)

    def test_result_has_exactly_four_fields(self) -> None:
        """NormalizationResult defines exactly four fields per spec (Req 7.5)."""
        fields = dataclasses.fields(NormalizationResult)

        assert len(fields) == 4

    def test_result_field_names_match_spec(self) -> None:
        """Field names are success, gaps_detected, placeholders_inserted, error_message."""
        field_names = {f.name for f in dataclasses.fields(NormalizationResult)}
        expected = {"success", "gaps_detected", "placeholders_inserted", "error_message"}

        assert field_names == expected

    def test_result_error_message_field_has_default_none(self) -> None:
        """The error_message field carries a default value of None."""
        error_message_field = next(f for f in dataclasses.fields(NormalizationResult) if f.name == "error_message")

        assert error_message_field.default is None


# ---------------------------------------------------------------------------
# TestDataNormalizerInit
# ---------------------------------------------------------------------------


class TestDataNormalizerInit:
    """Tests for DataNormalizer.__init__ dependency injection."""

    # ------------------------------------------------------------------
    # Smoke tests
    # ------------------------------------------------------------------

    def test_init_succeeds_with_mock_dependencies(self) -> None:
        """DataNormalizer instantiates without error given mock collaborators."""
        store = MagicMock(spec=ParquetStore)
        metadata = MagicMock(spec=MetadataIndex)

        normalizer = DataNormalizer(store=store, metadata=metadata)

        assert isinstance(normalizer, DataNormalizer)

    def test_init_returns_data_normalizer_instance(self) -> None:
        """The constructed object is an instance of DataNormalizer."""
        store = MagicMock(spec=ParquetStore)
        metadata = MagicMock(spec=MetadataIndex)

        result = DataNormalizer(store=store, metadata=metadata)

        assert type(result) is DataNormalizer

    # ------------------------------------------------------------------
    # Dependency storage
    # ------------------------------------------------------------------

    def test_init_stores_store_as_private_attribute(self) -> None:
        """Injected ParquetStore is stored as _store (verifying composition)."""
        store = MagicMock(spec=ParquetStore)
        metadata = MagicMock(spec=MetadataIndex)

        normalizer = DataNormalizer(store=store, metadata=metadata)

        assert normalizer._store is store

    def test_init_stores_metadata_as_private_attribute(self) -> None:
        """Injected MetadataIndex is stored as _metadata (verifying composition)."""
        store = MagicMock(spec=ParquetStore)
        metadata = MagicMock(spec=MetadataIndex)

        normalizer = DataNormalizer(store=store, metadata=metadata)

        assert normalizer._metadata is metadata

    def test_init_stores_exact_references_not_copies(self) -> None:
        """Private attributes hold the exact injected objects (identity, not equality)."""
        store = MagicMock(spec=ParquetStore)
        metadata = MagicMock(spec=MetadataIndex)

        normalizer = DataNormalizer(store=store, metadata=metadata)

        assert normalizer._store is store
        assert normalizer._metadata is metadata
        other_store = MagicMock(spec=ParquetStore)
        assert normalizer._store is not other_store

    # ------------------------------------------------------------------
    # Real instances
    # ------------------------------------------------------------------

    def test_init_with_real_parquet_store_and_metadata_index(self, tmp_path: Path) -> None:
        """DataNormalizer accepts real ParquetStore and MetadataIndex instances."""
        store = ParquetStore(storage_root=tmp_path)
        metadata = MetadataIndex(db_path=tmp_path / "metadata.sqlite")

        normalizer = DataNormalizer(store=store, metadata=metadata)

        assert isinstance(normalizer, DataNormalizer)
        metadata.close()

    def test_init_real_store_stored_correctly(self, tmp_path: Path) -> None:
        """Real ParquetStore reference is preserved as _store."""
        store = ParquetStore(storage_root=tmp_path)
        metadata = MetadataIndex(db_path=tmp_path / "metadata.sqlite")

        normalizer = DataNormalizer(store=store, metadata=metadata)

        assert normalizer._store is store
        metadata.close()

    def test_init_real_metadata_stored_correctly(self, tmp_path: Path) -> None:
        """Real MetadataIndex reference is preserved as _metadata."""
        store = ParquetStore(storage_root=tmp_path)
        metadata = MetadataIndex(db_path=tmp_path / "metadata.sqlite")

        normalizer = DataNormalizer(store=store, metadata=metadata)

        assert normalizer._metadata is metadata
        metadata.close()

    # ------------------------------------------------------------------
    # Instance independence
    # ------------------------------------------------------------------

    def test_init_two_instances_hold_independent_store_references(self) -> None:
        """Two DataNormalizer instances do not share _store state."""
        store_a = MagicMock(spec=ParquetStore)
        meta_a = MagicMock(spec=MetadataIndex)
        store_b = MagicMock(spec=ParquetStore)
        meta_b = MagicMock(spec=MetadataIndex)

        normalizer_a = DataNormalizer(store=store_a, metadata=meta_a)
        normalizer_b = DataNormalizer(store=store_b, metadata=meta_b)

        assert normalizer_a._store is store_a
        assert normalizer_b._store is store_b
        assert normalizer_a._store is not normalizer_b._store

    def test_init_two_instances_hold_independent_metadata_references(self) -> None:
        """Two DataNormalizer instances do not share _metadata state."""
        store_a = MagicMock(spec=ParquetStore)
        meta_a = MagicMock(spec=MetadataIndex)
        store_b = MagicMock(spec=ParquetStore)
        meta_b = MagicMock(spec=MetadataIndex)

        normalizer_a = DataNormalizer(store=store_a, metadata=meta_a)
        normalizer_b = DataNormalizer(store=store_b, metadata=meta_b)

        assert normalizer_a._metadata is meta_a
        assert normalizer_b._metadata is meta_b
        assert normalizer_a._metadata is not normalizer_b._metadata


# ---------------------------------------------------------------------------
# TestGenerateExpectedTimestamps
# ---------------------------------------------------------------------------


class TestGenerateExpectedTimestamps:
    """Tests for DataNormalizer._generate_expected_timestamps private method.

    Verify offline:
        pytest tests/unit/data/historical/test_normalizer.py -v -k "expected_timestamps"

    Requirement Trace: Req 3.1, 3.2
    """

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _make_normalizer() -> DataNormalizer:
        """Create a DataNormalizer with mock dependencies (not exercised here)."""
        store = MagicMock(spec=ParquetStore)
        metadata = MagicMock(spec=MetadataIndex)
        return DataNormalizer(store=store, metadata=metadata)

    @staticmethod
    def _utc_dt(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> datetime:
        """Shorthand for creating a UTC-aware datetime."""
        return datetime(year, month, day, hour, minute, tzinfo=UTC)

    # ------------------------------------------------------------------
    # Basic intraday — 5-min bars
    # ------------------------------------------------------------------

    def test_expected_timestamps_5min_single_session_count(self) -> None:
        """5-min bars in a 6.5-hour RTH session (09:30-16:00 ET = 13:30-20:00 UTC).

        Expected: 78 bars (390 min / 5 min = 78).
        """
        normalizer = self._make_normalizer()
        # One session: 13:30 to 20:00 UTC (standard US equity RTH)
        session_start = self._utc_dt(2024, 1, 2, 13, 30)
        session_end = self._utc_dt(2024, 1, 2, 20, 0)
        sessions = [(session_start, session_end)]

        result = normalizer._generate_expected_timestamps(
            sessions=sessions,
            bar_size="5 mins",
            df_min=session_start,
            df_max=self._utc_dt(2024, 1, 2, 19, 55),
        )

        assert len(result) == 78

    def test_expected_timestamps_5min_first_and_last(self) -> None:
        """First timestamp is session start; last is end minus one period."""
        normalizer = self._make_normalizer()
        session_start = self._utc_dt(2024, 1, 2, 13, 30)
        session_end = self._utc_dt(2024, 1, 2, 20, 0)
        sessions = [(session_start, session_end)]

        result = normalizer._generate_expected_timestamps(
            sessions=sessions,
            bar_size="5 mins",
            df_min=session_start,
            df_max=session_end,
        )

        assert result[0] == pd.Timestamp("2024-01-02 13:30:00", tz="UTC")
        assert result[-1] == pd.Timestamp("2024-01-02 19:55:00", tz="UTC")

    # ------------------------------------------------------------------
    # Basic intraday — 1-hour bars
    # ------------------------------------------------------------------

    def test_expected_timestamps_1hour_single_session_count(self) -> None:
        """1-hour bars in a 6.5-hour session: 7 bars (step from 13:30 by 3600s)."""
        normalizer = self._make_normalizer()
        session_start = self._utc_dt(2024, 1, 2, 13, 30)
        session_end = self._utc_dt(2024, 1, 2, 20, 0)
        sessions = [(session_start, session_end)]

        result = normalizer._generate_expected_timestamps(
            sessions=sessions,
            bar_size="1 hour",
            df_min=session_start,
            df_max=session_end,
        )

        # 13:30, 14:30, 15:30, 16:30, 17:30, 18:30, 19:30 = 7
        assert len(result) == 7

    def test_expected_timestamps_1hour_first_and_last(self) -> None:
        """1-hour bar open times within session."""
        normalizer = self._make_normalizer()
        session_start = self._utc_dt(2024, 1, 2, 13, 30)
        session_end = self._utc_dt(2024, 1, 2, 20, 0)
        sessions = [(session_start, session_end)]

        result = normalizer._generate_expected_timestamps(
            sessions=sessions,
            bar_size="1 hour",
            df_min=session_start,
            df_max=session_end,
        )

        assert result[0] == pd.Timestamp("2024-01-02 13:30:00", tz="UTC")
        assert result[-1] == pd.Timestamp("2024-01-02 19:30:00", tz="UTC")

    # ------------------------------------------------------------------
    # Daily bars — one per session
    # ------------------------------------------------------------------

    def test_expected_timestamps_daily_one_per_session(self) -> None:
        """'1 day' bar_size produces exactly one timestamp per session (session start)."""
        normalizer = self._make_normalizer()
        sessions = [
            (self._utc_dt(2024, 1, 2, 13, 30), self._utc_dt(2024, 1, 2, 20, 0)),
            (self._utc_dt(2024, 1, 3, 13, 30), self._utc_dt(2024, 1, 3, 20, 0)),
            (self._utc_dt(2024, 1, 4, 13, 30), self._utc_dt(2024, 1, 4, 20, 0)),
        ]

        result = normalizer._generate_expected_timestamps(
            sessions=sessions,
            bar_size="1 day",
            df_min=self._utc_dt(2024, 1, 2, 13, 30),
            df_max=self._utc_dt(2024, 1, 4, 13, 30),
        )

        assert len(result) == 3
        assert result[0] == pd.Timestamp("2024-01-02 13:30:00", tz="UTC")
        assert result[1] == pd.Timestamp("2024-01-03 13:30:00", tz="UTC")
        assert result[2] == pd.Timestamp("2024-01-04 13:30:00", tz="UTC")

    def test_expected_timestamps_daily_single_session(self) -> None:
        """A single session with '1 day' produces exactly 1 timestamp."""
        normalizer = self._make_normalizer()
        sessions = [(self._utc_dt(2024, 6, 10, 13, 30), self._utc_dt(2024, 6, 10, 20, 0))]

        result = normalizer._generate_expected_timestamps(
            sessions=sessions,
            bar_size="1 day",
            df_min=self._utc_dt(2024, 6, 10, 13, 30),
            df_max=self._utc_dt(2024, 6, 10, 20, 0),
        )

        assert len(result) == 1
        assert result[0] == pd.Timestamp("2024-06-10 13:30:00", tz="UTC")

    # ------------------------------------------------------------------
    # Multiple sessions
    # ------------------------------------------------------------------

    def test_expected_timestamps_multiple_sessions_combined(self) -> None:
        """Timestamps from multiple sessions are merged and sorted."""
        normalizer = self._make_normalizer()
        # Two half-hour sessions, 15-min bars: 2 bars per session = 4 total
        sessions = [
            (self._utc_dt(2024, 1, 2, 14, 0), self._utc_dt(2024, 1, 2, 14, 30)),
            (self._utc_dt(2024, 1, 3, 14, 0), self._utc_dt(2024, 1, 3, 14, 30)),
        ]

        result = normalizer._generate_expected_timestamps(
            sessions=sessions,
            bar_size="15 mins",
            df_min=self._utc_dt(2024, 1, 2, 14, 0),
            df_max=self._utc_dt(2024, 1, 3, 14, 15),
        )

        assert len(result) == 4
        assert result[0] == pd.Timestamp("2024-01-02 14:00:00", tz="UTC")
        assert result[1] == pd.Timestamp("2024-01-02 14:15:00", tz="UTC")
        assert result[2] == pd.Timestamp("2024-01-03 14:00:00", tz="UTC")
        assert result[3] == pd.Timestamp("2024-01-03 14:15:00", tz="UTC")

    # ------------------------------------------------------------------
    # df_min / df_max filtering
    # ------------------------------------------------------------------

    def test_expected_timestamps_filter_excludes_before_df_min(self) -> None:
        """Timestamps before df_min are excluded from the result."""
        normalizer = self._make_normalizer()
        session_start = self._utc_dt(2024, 1, 2, 13, 30)
        session_end = self._utc_dt(2024, 1, 2, 20, 0)
        sessions = [(session_start, session_end)]
        # df_min halfway through session
        df_min = self._utc_dt(2024, 1, 2, 16, 0)

        result = normalizer._generate_expected_timestamps(
            sessions=sessions,
            bar_size="5 mins",
            df_min=df_min,
            df_max=self._utc_dt(2024, 1, 2, 19, 55),
        )

        # From 16:00 to 19:55 inclusive = (19:55 - 16:00) / 5min + 1 = 235/5 + 1 = 48
        assert len(result) == 48
        assert result[0] == pd.Timestamp("2024-01-02 16:00:00", tz="UTC")

    def test_expected_timestamps_filter_excludes_after_df_max(self) -> None:
        """Timestamps after df_max are excluded from the result."""
        normalizer = self._make_normalizer()
        session_start = self._utc_dt(2024, 1, 2, 13, 30)
        session_end = self._utc_dt(2024, 1, 2, 20, 0)
        sessions = [(session_start, session_end)]
        # df_max partway through session
        df_max = self._utc_dt(2024, 1, 2, 14, 55)

        result = normalizer._generate_expected_timestamps(
            sessions=sessions,
            bar_size="5 mins",
            df_min=session_start,
            df_max=df_max,
        )

        # From 13:30 to 14:55 inclusive = (14:55 - 13:30) / 5min + 1 = 85/5 + 1 = 18
        assert len(result) == 18
        assert result[-1] == pd.Timestamp("2024-01-02 14:55:00", tz="UTC")

    def test_expected_timestamps_filter_daily_excludes_outside_range(self) -> None:
        """Daily bar sessions outside [df_min, df_max] are excluded."""
        normalizer = self._make_normalizer()
        sessions = [
            (self._utc_dt(2024, 1, 2, 13, 30), self._utc_dt(2024, 1, 2, 20, 0)),
            (self._utc_dt(2024, 1, 3, 13, 30), self._utc_dt(2024, 1, 3, 20, 0)),
            (self._utc_dt(2024, 1, 4, 13, 30), self._utc_dt(2024, 1, 4, 20, 0)),
        ]
        # Only Jan 3 is within the range
        result = normalizer._generate_expected_timestamps(
            sessions=sessions,
            bar_size="1 day",
            df_min=self._utc_dt(2024, 1, 3, 0, 0),
            df_max=self._utc_dt(2024, 1, 3, 23, 59),
        )

        assert len(result) == 1
        assert result[0] == pd.Timestamp("2024-01-03 13:30:00", tz="UTC")

    # ------------------------------------------------------------------
    # Empty inputs
    # ------------------------------------------------------------------

    def test_expected_timestamps_empty_sessions_returns_empty_index(self) -> None:
        """An empty sessions list produces an empty DatetimeIndex."""
        normalizer = self._make_normalizer()

        result = normalizer._generate_expected_timestamps(
            sessions=[],
            bar_size="5 mins",
            df_min=self._utc_dt(2024, 1, 2, 13, 30),
            df_max=self._utc_dt(2024, 1, 2, 20, 0),
        )

        assert len(result) == 0
        assert isinstance(result, pd.DatetimeIndex)

    def test_expected_timestamps_no_overlap_returns_empty_index(self) -> None:
        """Sessions entirely outside [df_min, df_max] produce empty index."""
        normalizer = self._make_normalizer()
        sessions = [(self._utc_dt(2024, 1, 2, 13, 30), self._utc_dt(2024, 1, 2, 20, 0))]

        result = normalizer._generate_expected_timestamps(
            sessions=sessions,
            bar_size="5 mins",
            df_min=self._utc_dt(2024, 1, 5, 13, 30),
            df_max=self._utc_dt(2024, 1, 5, 20, 0),
        )

        assert len(result) == 0

    # ------------------------------------------------------------------
    # Invalid bar_size — fail-fast
    # ------------------------------------------------------------------

    def test_expected_timestamps_invalid_bar_size_raises_value_error(self) -> None:
        """An unrecognised bar_size raises ValueError immediately."""
        normalizer = self._make_normalizer()
        sessions = [(self._utc_dt(2024, 1, 2, 13, 30), self._utc_dt(2024, 1, 2, 20, 0))]

        with pytest.raises(ValueError, match="Invalid bar_size"):
            normalizer._generate_expected_timestamps(
                sessions=sessions,
                bar_size="7 mins",
                df_min=self._utc_dt(2024, 1, 2, 13, 30),
                df_max=self._utc_dt(2024, 1, 2, 20, 0),
            )

    def test_expected_timestamps_empty_string_bar_size_raises_value_error(self) -> None:
        """Empty string bar_size raises ValueError."""
        normalizer = self._make_normalizer()

        with pytest.raises(ValueError, match="Invalid bar_size"):
            normalizer._generate_expected_timestamps(
                sessions=[],
                bar_size="",
                df_min=self._utc_dt(2024, 1, 2, 13, 30),
                df_max=self._utc_dt(2024, 1, 2, 20, 0),
            )

    # ------------------------------------------------------------------
    # Output characteristics
    # ------------------------------------------------------------------

    def test_expected_timestamps_result_is_utc_aware(self) -> None:
        """All timestamps in the returned index are UTC-aware."""
        normalizer = self._make_normalizer()
        sessions = [(self._utc_dt(2024, 1, 2, 13, 30), self._utc_dt(2024, 1, 2, 14, 0))]

        result = normalizer._generate_expected_timestamps(
            sessions=sessions,
            bar_size="5 mins",
            df_min=self._utc_dt(2024, 1, 2, 13, 30),
            df_max=self._utc_dt(2024, 1, 2, 14, 0),
        )

        assert result.tz is not None
        assert str(result.tz) == "UTC"

    def test_expected_timestamps_result_is_sorted(self) -> None:
        """Returned index is strictly monotonically increasing."""
        normalizer = self._make_normalizer()
        # Two sessions in reverse order to stress sorting
        sessions = [
            (self._utc_dt(2024, 1, 3, 14, 0), self._utc_dt(2024, 1, 3, 14, 30)),
            (self._utc_dt(2024, 1, 2, 14, 0), self._utc_dt(2024, 1, 2, 14, 30)),
        ]

        result = normalizer._generate_expected_timestamps(
            sessions=sessions,
            bar_size="5 mins",
            df_min=self._utc_dt(2024, 1, 2, 14, 0),
            df_max=self._utc_dt(2024, 1, 3, 14, 25),
        )

        assert result.is_monotonic_increasing

    def test_expected_timestamps_result_is_datetimeindex(self) -> None:
        """Return type is pd.DatetimeIndex."""
        normalizer = self._make_normalizer()
        sessions = [(self._utc_dt(2024, 1, 2, 13, 30), self._utc_dt(2024, 1, 2, 14, 0))]

        result = normalizer._generate_expected_timestamps(
            sessions=sessions,
            bar_size="5 mins",
            df_min=self._utc_dt(2024, 1, 2, 13, 30),
            df_max=self._utc_dt(2024, 1, 2, 14, 0),
        )

        assert isinstance(result, pd.DatetimeIndex)

    def test_expected_timestamps_excludes_session_end(self) -> None:
        """The session end timestamp itself is never included (up to, not including)."""
        normalizer = self._make_normalizer()
        session_start = self._utc_dt(2024, 1, 2, 14, 0)
        session_end = self._utc_dt(2024, 1, 2, 14, 30)
        sessions = [(session_start, session_end)]

        result = normalizer._generate_expected_timestamps(
            sessions=sessions,
            bar_size="5 mins",
            df_min=session_start,
            df_max=session_end,
        )

        # 14:00, 14:05, 14:10, 14:15, 14:20, 14:25 = 6 bars
        # 14:30 (session end) must NOT be included
        assert pd.Timestamp("2024-01-02 14:30:00", tz="UTC") not in result
        assert len(result) == 6

    # ------------------------------------------------------------------
    # 30-min bars (different bar size for variety)
    # ------------------------------------------------------------------

    def test_expected_timestamps_30min_bars(self) -> None:
        """30-min bars in a 2-hour session: 4 bars."""
        normalizer = self._make_normalizer()
        session_start = self._utc_dt(2024, 1, 2, 14, 0)
        session_end = self._utc_dt(2024, 1, 2, 16, 0)
        sessions = [(session_start, session_end)]

        result = normalizer._generate_expected_timestamps(
            sessions=sessions,
            bar_size="30 mins",
            df_min=session_start,
            df_max=session_end,
        )

        assert len(result) == 4
        assert result[0] == pd.Timestamp("2024-01-02 14:00:00", tz="UTC")
        assert result[1] == pd.Timestamp("2024-01-02 14:30:00", tz="UTC")
        assert result[2] == pd.Timestamp("2024-01-02 15:00:00", tz="UTC")
        assert result[3] == pd.Timestamp("2024-01-02 15:30:00", tz="UTC")


# ---------------------------------------------------------------------------
# TestGapDetection
# ---------------------------------------------------------------------------


class TestGapDetection:
    """Tests for DataNormalizer.normalize() gap detection and classification.

    Verify offline:
        pytest tests/unit/data/historical/test_normalizer.py -v -k "gap_detection"

    Requirement Trace: Req 3.1, 3.2, 3.3, 3.4, 3.5, 3.7, 1.4, 9.5
    """

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _utc_dt(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> datetime:
        """Shorthand UTC-aware datetime constructor."""
        return datetime(year, month, day, hour, minute, tzinfo=UTC)

    @staticmethod
    def _build_df(timestamps: list[datetime]) -> pd.DataFrame:
        """Build a minimal OHLCV DataFrame with given UTC timestamps as index."""
        n = len(timestamps)
        idx = pd.DatetimeIndex(timestamps, tz=UTC)
        return pd.DataFrame(
            {
                "open": [100.0] * n,
                "high": [101.0] * n,
                "low": [99.0] * n,
                "close": [100.5] * n,
                "volume": [1000.0] * n,
            },
            index=idx,
        )

    @staticmethod
    def _make_normalizer(
        store: MagicMock | None = None,
        metadata: MagicMock | None = None,
    ) -> DataNormalizer:
        """Build a DataNormalizer with mock or provided dependencies."""
        if store is None:
            store = MagicMock(spec=ParquetStore)
        if metadata is None:
            metadata = MagicMock(spec=MetadataIndex)
        return DataNormalizer(store=store, metadata=metadata)

    # ------------------------------------------------------------------
    # No data — success with 0 gaps
    # ------------------------------------------------------------------

    def test_gap_detection_no_parquet_data_returns_zero_gaps(self) -> None:
        """If ParquetStore returns None, normalize succeeds with 0 gaps."""
        store = MagicMock(spec=ParquetStore)
        store.read.return_value = None
        metadata = MagicMock(spec=MetadataIndex)
        normalizer = DataNormalizer(store=store, metadata=metadata)

        result = normalizer.normalize("AAPL", "STK", "SMART", "USD", "5 mins")

        assert result.success is True
        assert result.gaps_detected == 0
        assert result.placeholders_inserted == 0
        metadata.get_trading_schedule.assert_not_called()

    def test_gap_detection_empty_dataframe_returns_zero_gaps(self) -> None:
        """If ParquetStore returns an empty DataFrame, normalize succeeds with 0 gaps."""
        store = MagicMock(spec=ParquetStore)
        store.read.return_value = pd.DataFrame()
        metadata = MagicMock(spec=MetadataIndex)
        normalizer = DataNormalizer(store=store, metadata=metadata)

        result = normalizer.normalize("AAPL", "STK", "SMART", "USD", "5 mins")

        assert result.success is True
        assert result.gaps_detected == 0

    # ------------------------------------------------------------------
    # No trading schedule — skip gap detection
    # ------------------------------------------------------------------

    def test_gap_detection_no_schedule_skips_detection(self) -> None:
        """If no trading schedule found, skip gap detection and log WARNING."""
        store = MagicMock(spec=ParquetStore)
        store.read.return_value = self._build_df([self._utc_dt(2024, 1, 2, 14, 0)])
        metadata = MagicMock(spec=MetadataIndex)
        metadata.get_trading_schedule.return_value = None
        normalizer = DataNormalizer(store=store, metadata=metadata)

        result = normalizer.normalize("AAPL", "STK", "SMART", "USD", "5 mins")

        assert result.success is True
        assert result.gaps_detected == 0
        metadata.delete_data_gaps.assert_not_called()

    # ------------------------------------------------------------------
    # Session source selection — STK always uses liquid_hours
    # ------------------------------------------------------------------

    def test_gap_detection_stk_uses_liquid_hours(self) -> None:
        """STK sec_type must parse liquid_hours, not trading_hours."""
        # Trading hours covers extended period, liquid_hours covers RTH only
        # 14:30-21:00 UTC = 09:30-16:00 ET (RTH). 13:00-21:00 = pre-market included.
        # We'll verify that the normalizer produces expected timestamps only
        # from liquid_hours (14:30-21:00), not trading_hours (13:00-21:00).
        session_start = self._utc_dt(2024, 1, 2, 14, 30)
        session_end = self._utc_dt(2024, 1, 2, 21, 0)

        # Build a complete DataFrame for the liquid_hours session (5-min bars)
        # 14:30 to 20:55 = (21:00 - 14:30) / 5min = 390/5 = 78 bars
        timestamps = []
        current = session_start
        while current < session_end:
            timestamps.append(current)
            current += timedelta(minutes=5)

        # Remove 3 bars to create gaps
        timestamps_with_gaps = timestamps[:10] + timestamps[13:]  # remove index 10,11,12

        store = MagicMock(spec=ParquetStore)
        store.read.return_value = self._build_df(timestamps_with_gaps)
        metadata = MagicMock(spec=MetadataIndex)
        # liquid_hours only covers RTH; trading_hours covers extended
        metadata.get_trading_schedule.return_value = (
            "20240102:0400-2000",  # trading_hours (extended)
            "20240102:0930-1600",  # liquid_hours (RTH)
            "US/Eastern",
        )
        normalizer = DataNormalizer(store=store, metadata=metadata)

        result = normalizer.normalize("AAPL", "STK", "SMART", "USD", "5 mins")

        # Should detect exactly 3 gaps (the ones we removed)
        assert result.success is True
        assert result.gaps_detected == 3

    # ------------------------------------------------------------------
    # Gap detection with known gaps
    # ------------------------------------------------------------------

    def test_gap_detection_detects_missing_bars(self) -> None:
        """Removing bars from a complete session produces correct gap count."""
        session_start = self._utc_dt(2024, 1, 2, 14, 30)
        # 30-min session with 5-min bars = 6 expected bars
        all_ts = [session_start + timedelta(minutes=5 * i) for i in range(6)]
        # Remove 2 bars (index 2 and 4)
        present_ts = [all_ts[0], all_ts[1], all_ts[3], all_ts[5]]

        store = MagicMock(spec=ParquetStore)
        store.read.return_value = self._build_df(present_ts)
        metadata = MagicMock(spec=MetadataIndex)
        metadata.get_trading_schedule.return_value = (
            "20240102:0930-1000",
            "20240102:0930-1000",
            "US/Eastern",
        )
        normalizer = DataNormalizer(store=store, metadata=metadata)

        result = normalizer.normalize("AAPL", "STK", "SMART", "USD", "5 mins")

        assert result.success is True
        assert result.gaps_detected == 2

    def test_gap_detection_classifies_missing_bar(self) -> None:
        """Partial session absence is classified as missing_bar."""
        session_start = self._utc_dt(2024, 1, 2, 14, 30)
        all_ts = [session_start + timedelta(minutes=5 * i) for i in range(6)]
        # Remove 1 bar only (partial absence)
        present_ts = all_ts[:3] + all_ts[4:]

        store = MagicMock(spec=ParquetStore)
        store.read.return_value = self._build_df(present_ts)
        metadata = MagicMock(spec=MetadataIndex)
        metadata.get_trading_schedule.return_value = (
            "20240102:0930-1000",
            "20240102:0930-1000",
            "US/Eastern",
        )
        normalizer = DataNormalizer(store=store, metadata=metadata)
        normalizer.normalize("AAPL", "STK", "SMART", "USD", "5 mins")

        # Verify record_data_gaps_batch called with missing_bar type
        call_args = metadata.record_data_gaps_batch.call_args
        gaps_written = call_args[0][3]  # 4th positional arg
        assert len(gaps_written) == 1
        assert gaps_written[0][1] == "missing_bar"

    def test_gap_detection_classifies_missing_session(self) -> None:
        """When ALL expected bars in a session are absent, classify as missing_session."""
        # Three sessions: first and third present, second fully missing
        session1_start = self._utc_dt(2024, 1, 2, 14, 30)
        session2_start = self._utc_dt(2024, 1, 3, 14, 30)
        session3_start = self._utc_dt(2024, 1, 4, 14, 30)

        # Data covers sessions 1 and 3 (so df_max spans past session 2)
        s1_ts = [session1_start + timedelta(minutes=5 * i) for i in range(6)]
        s3_ts = [session3_start + timedelta(minutes=5 * i) for i in range(6)]
        present_ts = s1_ts + s3_ts

        store = MagicMock(spec=ParquetStore)
        store.read.return_value = self._build_df(present_ts)
        metadata = MagicMock(spec=MetadataIndex)
        # Three sessions in the schedule
        metadata.get_trading_schedule.return_value = (
            "20240102:0930-1000;20240103:0930-1000;20240104:0930-1000",
            "20240102:0930-1000;20240103:0930-1000;20240104:0930-1000",
            "US/Eastern",
        )
        normalizer = DataNormalizer(store=store, metadata=metadata)

        normalizer.normalize("AAPL", "STK", "SMART", "USD", "5 mins")

        # Session 2 is entirely missing -> classified as missing_session
        call_args = metadata.record_data_gaps_batch.call_args
        gaps_written = call_args[0][3]
        missing_session_gaps = [g for g in gaps_written if g[1] == "missing_session"]
        assert len(missing_session_gaps) == 1
        # missing_session expected_timestamp = session start
        assert missing_session_gaps[0][0] == session2_start

    # ------------------------------------------------------------------
    # Idempotent re-run
    # ------------------------------------------------------------------

    def test_gap_detection_deletes_old_records_before_writing(self) -> None:
        """normalize() deletes existing gap records before writing new ones."""
        session_start = self._utc_dt(2024, 1, 2, 14, 30)
        all_ts = [session_start + timedelta(minutes=5 * i) for i in range(6)]
        # Remove a bar in the MIDDLE so the gap is within [df_min, df_max]
        present_ts = all_ts[:2] + all_ts[3:]  # missing bar at index 2

        store = MagicMock(spec=ParquetStore)
        store.read.return_value = self._build_df(present_ts)
        metadata = MagicMock(spec=MetadataIndex)
        metadata.get_trading_schedule.return_value = (
            "20240102:0930-1000",
            "20240102:0930-1000",
            "US/Eastern",
        )
        normalizer = DataNormalizer(store=store, metadata=metadata)
        normalizer.normalize("AAPL", "STK", "SMART", "USD", "5 mins")

        # delete_data_gaps called BEFORE record_data_gaps_batch
        metadata.delete_data_gaps.assert_called_once_with("AAPL", "STK", "5 mins")
        metadata.record_data_gaps_batch.assert_called_once()

    # ------------------------------------------------------------------
    # No gaps detected — no logging or writes
    # ------------------------------------------------------------------

    def test_gap_detection_no_gaps_no_delete_no_write(self) -> None:
        """When zero gaps detected, neither delete nor batch-write is called."""
        session_start = self._utc_dt(2024, 1, 2, 14, 30)
        # All 6 bars present (complete session)
        all_ts = [session_start + timedelta(minutes=5 * i) for i in range(6)]

        store = MagicMock(spec=ParquetStore)
        store.read.return_value = self._build_df(all_ts)
        metadata = MagicMock(spec=MetadataIndex)
        metadata.get_trading_schedule.return_value = (
            "20240102:0930-1000",
            "20240102:0930-1000",
            "US/Eastern",
        )
        normalizer = DataNormalizer(store=store, metadata=metadata)

        result = normalizer.normalize("AAPL", "STK", "SMART", "USD", "5 mins")

        assert result.gaps_detected == 0
        metadata.delete_data_gaps.assert_not_called()
        metadata.record_data_gaps_batch.assert_not_called()

    # ------------------------------------------------------------------
    # Daily bar handling
    # ------------------------------------------------------------------

    def test_gap_detection_daily_bars_one_per_session(self) -> None:
        """Daily bars produce one expected timestamp per session for gap detection."""
        # 3 sessions, only 2 have data
        s1 = self._utc_dt(2024, 1, 2, 14, 30)
        s2 = self._utc_dt(2024, 1, 3, 14, 30)
        s3 = self._utc_dt(2024, 1, 4, 14, 30)
        present_ts = [s1, s3]  # s2 is missing

        store = MagicMock(spec=ParquetStore)
        store.read.return_value = self._build_df(present_ts)
        metadata = MagicMock(spec=MetadataIndex)
        metadata.get_trading_schedule.return_value = (
            "20240102:0930-1600;20240103:0930-1600;20240104:0930-1600",
            "20240102:0930-1600;20240103:0930-1600;20240104:0930-1600",
            "US/Eastern",
        )
        normalizer = DataNormalizer(store=store, metadata=metadata)

        result = normalizer.normalize("AAPL", "STK", "SMART", "USD", "1 day")

        assert result.success is True
        assert result.gaps_detected == 1
        # The single gap should be classified as missing_session
        call_args = metadata.record_data_gaps_batch.call_args
        gaps_written = call_args[0][3]
        assert gaps_written[0][1] == "missing_session"
        assert gaps_written[0][0] == s2

    # ------------------------------------------------------------------
    # FUT sec_type defaults to liquid_hours
    # ------------------------------------------------------------------

    def test_gap_detection_fut_defaults_to_liquid_hours(self) -> None:
        """FUT sec_type uses liquid_hours by default (use_rth=1)."""
        session_start = self._utc_dt(2024, 1, 2, 14, 30)
        all_ts = [session_start + timedelta(minutes=5 * i) for i in range(6)]
        # Remove 2 bars in the middle so gaps are within [df_min, df_max]
        present_ts = [all_ts[0], all_ts[1], all_ts[4], all_ts[5]]  # missing index 2, 3

        store = MagicMock(spec=ParquetStore)
        store.read.return_value = self._build_df(present_ts)
        metadata = MagicMock(spec=MetadataIndex)
        metadata.get_trading_schedule.return_value = (
            "20240102:1800-1700",  # trading_hours (23hr futures session)
            "20240102:0930-1000",  # liquid_hours (RTH only)
            "US/Eastern",
        )
        normalizer = DataNormalizer(store=store, metadata=metadata)

        result = normalizer.normalize("ES", "FUT", "GLOBEX", "USD", "5 mins")

        # Should detect 2 gaps from the liquid_hours session, not the full 23hr
        assert result.success is True
        assert result.gaps_detected == 2

    # ------------------------------------------------------------------
    # Empty liquid_hours — skips gap detection
    # ------------------------------------------------------------------

    def test_gap_detection_empty_liquid_hours_skips(self) -> None:
        """If liquid_hours is empty/None, skip gap detection gracefully."""
        store = MagicMock(spec=ParquetStore)
        store.read.return_value = self._build_df([self._utc_dt(2024, 1, 2, 14, 0)])
        metadata = MagicMock(spec=MetadataIndex)
        metadata.get_trading_schedule.return_value = (
            "20240102:0930-1600",  # trading_hours present
            "",  # liquid_hours empty
            "US/Eastern",
        )
        normalizer = DataNormalizer(store=store, metadata=metadata)

        result = normalizer.normalize("AAPL", "STK", "SMART", "USD", "5 mins")

        assert result.success is True
        assert result.gaps_detected == 0
        metadata.delete_data_gaps.assert_not_called()

    # ------------------------------------------------------------------
    # NormalizationResult populated correctly
    # ------------------------------------------------------------------

    def test_gap_detection_result_has_correct_counts(self) -> None:
        """NormalizationResult reflects detected gap count and placeholders inserted."""
        session_start = self._utc_dt(2024, 1, 2, 14, 30)
        all_ts = [session_start + timedelta(minutes=5 * i) for i in range(6)]
        present_ts = all_ts[:2] + all_ts[5:]  # missing 3 bars (index 2,3,4)

        store = MagicMock(spec=ParquetStore)
        store.read.return_value = self._build_df(present_ts)
        metadata = MagicMock(spec=MetadataIndex)
        metadata.get_trading_schedule.return_value = (
            "20240102:0930-1000",
            "20240102:0930-1000",
            "US/Eastern",
        )
        normalizer = DataNormalizer(store=store, metadata=metadata)

        result = normalizer.normalize("AAPL", "STK", "SMART", "USD", "5 mins")

        assert result.success is True
        assert result.gaps_detected == 3
        assert result.placeholders_inserted == 3
        assert result.error_message is None

    # ------------------------------------------------------------------
    # Mixed classification across sessions
    # ------------------------------------------------------------------

    def test_gap_detection_mixed_classification(self) -> None:
        """One session partially missing (missing_bar), another fully missing (missing_session)."""
        s1_start = self._utc_dt(2024, 1, 2, 14, 30)
        s3_start = self._utc_dt(2024, 1, 4, 14, 30)

        # Session 1: 6 bars, 1 missing in middle -> missing_bar classification
        s1_all = [s1_start + timedelta(minutes=5 * i) for i in range(6)]
        s1_present = s1_all[:2] + s1_all[3:]  # missing bar at index 2

        # Session 2: entirely missing -> missing_session classification
        # Session 3: fully present (to push df_max past session 2)
        s3_ts = [s3_start + timedelta(minutes=5 * i) for i in range(6)]
        present_ts = s1_present + s3_ts

        store = MagicMock(spec=ParquetStore)
        store.read.return_value = self._build_df(present_ts)
        metadata = MagicMock(spec=MetadataIndex)
        metadata.get_trading_schedule.return_value = (
            "20240102:0930-1000;20240103:0930-1000;20240104:0930-1000",
            "20240102:0930-1000;20240103:0930-1000;20240104:0930-1000",
            "US/Eastern",
        )
        normalizer = DataNormalizer(store=store, metadata=metadata)

        result = normalizer.normalize("AAPL", "STK", "SMART", "USD", "5 mins")

        # 1 missing timestamp from session 1 + 6 missing timestamps from session 2 = 7
        assert result.gaps_detected == 7
        call_args = metadata.record_data_gaps_batch.call_args
        gaps_written = call_args[0][3]
        types = {g[1] for g in gaps_written}
        assert types == {"missing_bar", "missing_session"}


# ---------------------------------------------------------------------------
# TestProperty3GapDetectionCorrectness
# ---------------------------------------------------------------------------


class TestProperty3GapDetectionCorrectness:
    """Property-based test for gap detection correctness (Property 3).

    Validates:
    - detected gaps == set difference of expected minus actual timestamps
    - gaps where ALL expected bars in session absent classified as missing_session
    - gaps where some bars present classified as missing_bar

    Verify offline:
        pytest tests/unit/data/historical/test_normalizer.py -v -k "property_3"

    Requirement Trace: Req 3.1, 3.2, 3.4
    """

    # ------------------------------------------------------------------
    # Helpers — extracted to satisfy PLR0912/PLR0915 complexity limits
    # ------------------------------------------------------------------

    @staticmethod
    def _build_sessions(
        num_sessions: int,
        session_start_hour: int,
        session_duration_minutes: int,
    ) -> list[tuple[datetime, datetime]]:
        """Generate consecutive-day sessions in UTC."""
        base_date = datetime(2024, 3, 4, tzinfo=UTC)
        sessions: list[tuple[datetime, datetime]] = []
        for day_offset in range(num_sessions):
            start = base_date.replace(day=base_date.day + day_offset, hour=session_start_hour, minute=0)
            end = start + timedelta(minutes=session_duration_minutes)
            sessions.append((start, end))
        return sessions

    @staticmethod
    def _compute_all_expected(
        sessions: list[tuple[datetime, datetime]],
        period_seconds: int,
    ) -> list[datetime]:
        """Compute every expected timestamp across all sessions."""
        all_expected: list[datetime] = []
        for start_utc, end_utc in sessions:
            current = start_utc
            while current < end_utc:
                all_expected.append(current)
                current += timedelta(seconds=period_seconds)
        return all_expected

    @staticmethod
    def _remove_random_timestamps(
        all_expected: list[datetime],
        removal_seed: int,
        removal_fraction: float,
    ) -> tuple[list[datetime], set[datetime]]:
        """Remove a seeded random fraction; return (actual, removed) sets."""
        import random

        rng = random.Random(removal_seed)  # noqa: S311
        num_to_remove = max(1, int(len(all_expected) * removal_fraction))
        indices_to_remove = set(rng.sample(range(len(all_expected)), min(num_to_remove, len(all_expected) - 1)))
        actual = [ts for i, ts in enumerate(all_expected) if i not in indices_to_remove]
        removed = {ts for i, ts in enumerate(all_expected) if i in indices_to_remove}
        return actual, removed

    @staticmethod
    def _build_schedule_str(sessions: list[tuple[datetime, datetime]]) -> str:
        """Format sessions as IBKR-style 'YYYYMMDD:HHMM-HHMM;...' in UTC."""
        segments: list[str] = []
        for start_utc, end_utc in sessions:
            date_str = start_utc.strftime("%Y%m%d")
            start_time = start_utc.strftime("%H%M")
            end_time = end_utc.strftime("%H%M")
            segments.append(f"{date_str}:{start_time}-{end_time}")
        return ";".join(segments)

    @staticmethod
    def _assert_classification(
        gaps_written: list[tuple[datetime, str]],
        sessions: list[tuple[datetime, datetime]],
        period_seconds: int,
        actual_df_min: datetime,
        actual_df_max: datetime,
        true_gaps: set[datetime],
    ) -> None:
        """Assert that classification rules hold per session."""
        for start_utc, end_utc in sessions:
            session_expected: list[datetime] = []
            current = start_utc
            while current < end_utc:
                if actual_df_min <= current <= actual_df_max:
                    session_expected.append(current)
                current += timedelta(seconds=period_seconds)

            session_missing = [ts for ts in session_expected if ts in true_gaps]
            if not session_missing:
                continue

            if len(session_missing) == len(session_expected):
                session_gaps = [(ts, gt) for ts, gt in gaps_written if ts == start_utc and gt == "missing_session"]
                assert len(session_gaps) == 1, f"Session {start_utc}: all bars missing but not missing_session"
            else:
                bar_gaps = [(ts, gt) for ts, gt in gaps_written if ts in session_missing and gt == "missing_bar"]
                assert len(bar_gaps) == len(session_missing), (
                    f"Session {start_utc}: expected {len(session_missing)} missing_bar, got {len(bar_gaps)}"
                )

    # ------------------------------------------------------------------
    # Property test
    # ------------------------------------------------------------------

    @given(
        num_sessions=st.integers(min_value=1, max_value=3),
        session_start_hour=st.integers(min_value=9, max_value=14),
        session_duration_minutes=st.sampled_from([30, 60, 90, 120]),
        bar_size=st.sampled_from(["5 mins", "15 mins", "30 mins"]),
        removal_seed=st.integers(min_value=0, max_value=2**32 - 1),
        removal_fraction=st.floats(min_value=0.05, max_value=0.95),
    )
    @settings(max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property_3_gap_detection_correctness(
        self,
        num_sessions: int,
        session_start_hour: int,
        session_duration_minutes: int,
        bar_size: str,
        removal_seed: int,
        removal_fraction: float,
    ) -> None:
        """Property 3: Gap detection produces correct set difference and classification."""
        from src.core.const import BAR_PERIOD_SECONDS

        sessions = self._build_sessions(num_sessions, session_start_hour, session_duration_minutes)
        period_seconds = BAR_PERIOD_SECONDS[bar_size]
        all_expected = self._compute_all_expected(sessions, period_seconds)

        if len(all_expected) < 2:
            return

        actual_timestamps, _ = self._remove_random_timestamps(all_expected, removal_seed, removal_fraction)
        if not actual_timestamps:
            return

        # Build DataFrame
        n = len(actual_timestamps)
        df = pd.DataFrame(
            {"open": [100.0] * n, "high": [101.0] * n, "low": [99.0] * n, "close": [100.5] * n, "volume": [1000.0] * n},
            index=pd.DatetimeIndex(actual_timestamps, tz=UTC),
        )

        # Configure mocks
        schedule_str = self._build_schedule_str(sessions)
        store_mock = MagicMock(spec=ParquetStore)
        store_mock.read.return_value = df
        metadata_mock = MagicMock(spec=MetadataIndex)
        metadata_mock.get_trading_schedule.return_value = (schedule_str, schedule_str, "UTC")

        # Run normalize
        normalizer = DataNormalizer(store=store_mock, metadata=metadata_mock)
        result = normalizer.normalize("TEST", "STK", "SMART", "USD", bar_size)

        # Compute true gaps (within actual DataFrame range)
        actual_df_min = df.index.min().to_pydatetime()
        actual_df_max = df.index.max().to_pydatetime()
        expected_in_range = {ts for ts in all_expected if actual_df_min <= ts <= actual_df_max}
        true_gaps = expected_in_range - set(actual_timestamps)

        # Assert gap count correctness
        assert result.success is True
        assert result.gaps_detected == len(true_gaps)

        # Assert classification correctness
        if result.gaps_detected > 0:
            gaps_written: list[tuple[datetime, str]] = metadata_mock.record_data_gaps_batch.call_args[0][3]
            self._assert_classification(gaps_written, sessions, period_seconds, actual_df_min, actual_df_max, true_gaps)


# ---------------------------------------------------------------------------
# TestPlaceholderInsertion
# ---------------------------------------------------------------------------


class TestPlaceholderInsertion:
    """Tests for forward-fill placeholder bar insertion.

    Verify offline:
        pytest tests/unit/data/historical/test_normalizer.py -v -k "placeholder"

    Requirement Trace: Req 4.1, 4.2, 4.3, 4.4, 4.5, 4.9, 9.2, 9.3
    """

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _utc_dt(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> datetime:
        """Shorthand UTC-aware datetime constructor."""
        return datetime(year, month, day, hour, minute, tzinfo=UTC)

    @staticmethod
    def _build_df(timestamps: list[datetime], close_values: list[float] | None = None) -> pd.DataFrame:
        """Build OHLCV DataFrame with specific close values if provided."""
        n = len(timestamps)
        if close_values is None:
            close_values = [100.0 + i for i in range(n)]
        idx = pd.DatetimeIndex(timestamps, tz=UTC)
        return pd.DataFrame(
            {
                "open": [c - 0.5 for c in close_values],
                "high": [c + 1.0 for c in close_values],
                "low": [c - 1.0 for c in close_values],
                "close": close_values,
                "volume": [1000.0] * n,
            },
            index=idx,
        )

    def _run_normalize(
        self,
        present_ts: list[datetime],
        close_values: list[float] | None = None,
        schedule_str: str = "20240102:0930-1000",
        timezone_id: str = "US/Eastern",
    ) -> tuple[NormalizationResult, MagicMock, MagicMock]:
        """Run normalize with given timestamps and return (result, store_mock, metadata_mock)."""
        df = self._build_df(present_ts, close_values)
        store = MagicMock(spec=ParquetStore)
        store.read.return_value = df
        metadata = MagicMock(spec=MetadataIndex)
        metadata.get_trading_schedule.return_value = (schedule_str, schedule_str, timezone_id)
        normalizer = DataNormalizer(store=store, metadata=metadata)
        result = normalizer.normalize("AAPL", "STK", "SMART", "USD", "5 mins")
        return result, store, metadata

    # ------------------------------------------------------------------
    # Placeholder OHLCV correctness
    # ------------------------------------------------------------------

    def test_placeholder_ohlc_equals_previous_close(self) -> None:
        """Placeholder bar OHLC all equal the immediately preceding bar's close."""
        session_start = self._utc_dt(2024, 1, 2, 14, 30)
        # 6 expected bars, remove index 3 (14:45)
        all_ts = [session_start + timedelta(minutes=5 * i) for i in range(6)]
        # Close values: 100, 101, 102, ?, 104, 105
        present_ts = all_ts[:3] + all_ts[4:]
        close_vals = [100.0, 101.0, 102.0, 104.0, 105.0]

        df = self._build_df(present_ts, close_vals)
        store = MagicMock(spec=ParquetStore)
        store.read.return_value = df
        metadata = MagicMock(spec=MetadataIndex)
        metadata.get_trading_schedule.return_value = ("20240102:0930-1000", "20240102:0930-1000", "US/Eastern")
        normalizer = DataNormalizer(store=store, metadata=metadata)

        # Access the filled DataFrame via _insert_placeholders directly
        missing = pd.DatetimeIndex([all_ts[3]], tz=UTC)
        filled_df, count = normalizer._insert_placeholders(df, missing, "AAPL", "5 mins")

        assert count == 1
        placeholder_row = filled_df.loc[all_ts[3]]
        # Previous bar (index 2) has close=102.0
        assert placeholder_row["open"] == 102.0
        assert placeholder_row["high"] == 102.0
        assert placeholder_row["low"] == 102.0
        assert placeholder_row["close"] == 102.0

    def test_placeholder_volume_is_zero(self) -> None:
        """Placeholder bar volume is always 0.0."""
        session_start = self._utc_dt(2024, 1, 2, 14, 30)
        all_ts = [session_start + timedelta(minutes=5 * i) for i in range(6)]
        present_ts = all_ts[:3] + all_ts[4:]

        df = self._build_df(present_ts)
        store = MagicMock(spec=ParquetStore)
        store.read.return_value = df
        metadata = MagicMock(spec=MetadataIndex)
        normalizer = DataNormalizer(store=store, metadata=metadata)

        missing = pd.DatetimeIndex([all_ts[3]], tz=UTC)
        filled_df, _ = normalizer._insert_placeholders(df, missing, "AAPL", "5 mins")

        assert filled_df.loc[all_ts[3], "volume"] == 0.0

    def test_placeholder_consecutive_gaps_all_use_same_prev_close(self) -> None:
        """Multiple consecutive gaps all forward-fill from the same preceding bar's close."""
        session_start = self._utc_dt(2024, 1, 2, 14, 30)
        all_ts = [session_start + timedelta(minutes=5 * i) for i in range(6)]
        # Remove bars at index 2, 3, 4 — all consecutive
        present_ts = [all_ts[0], all_ts[1], all_ts[5]]
        close_vals = [100.0, 105.0, 110.0]

        df = self._build_df(present_ts, close_vals)
        store = MagicMock(spec=ParquetStore)
        store.read.return_value = df
        metadata = MagicMock(spec=MetadataIndex)
        normalizer = DataNormalizer(store=store, metadata=metadata)

        missing = pd.DatetimeIndex([all_ts[2], all_ts[3], all_ts[4]], tz=UTC)
        filled_df, count = normalizer._insert_placeholders(df, missing, "AAPL", "5 mins")

        assert count == 3
        # All 3 placeholders use prev bar (index 1) close = 105.0
        for gap_ts in [all_ts[2], all_ts[3], all_ts[4]]:
            assert filled_df.loc[gap_ts, "close"] == 105.0
            assert filled_df.loc[gap_ts, "open"] == 105.0
            assert filled_df.loc[gap_ts, "volume"] == 0.0

    # ------------------------------------------------------------------
    # Leading gap skip
    # ------------------------------------------------------------------

    def test_placeholder_leading_gaps_skipped(self) -> None:
        """Gaps before the first actual bar are skipped (no preceding close)."""
        session_start = self._utc_dt(2024, 1, 2, 14, 30)
        all_ts = [session_start + timedelta(minutes=5 * i) for i in range(6)]
        # Only have bars starting at index 2 — gaps at index 0, 1 are leading
        present_ts = all_ts[2:]

        df = self._build_df(present_ts)
        store = MagicMock(spec=ParquetStore)
        store.read.return_value = df
        metadata = MagicMock(spec=MetadataIndex)
        normalizer = DataNormalizer(store=store, metadata=metadata)

        missing = pd.DatetimeIndex([all_ts[0], all_ts[1]], tz=UTC)
        filled_df, count = normalizer._insert_placeholders(df, missing, "AAPL", "5 mins")

        # No placeholders inserted — both are leading
        assert count == 0
        assert len(filled_df) == len(present_ts)

    def test_placeholder_leading_gaps_logged_as_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        """Leading gap skip emits a WARNING log with symbol, bar_size, and count."""
        session_start = self._utc_dt(2024, 1, 2, 14, 30)
        all_ts = [session_start + timedelta(minutes=5 * i) for i in range(6)]
        present_ts = all_ts[3:]  # 3 leading gaps

        df = self._build_df(present_ts)
        store = MagicMock(spec=ParquetStore)
        store.read.return_value = df
        metadata = MagicMock(spec=MetadataIndex)
        normalizer = DataNormalizer(store=store, metadata=metadata)

        missing = pd.DatetimeIndex([all_ts[0], all_ts[1], all_ts[2]], tz=UTC)
        with caplog.at_level("WARNING"):
            normalizer._insert_placeholders(df, missing, "AAPL", "5 mins")

        warning_messages = [r.message for r in caplog.records if r.levelname == "WARNING"]
        assert any("3 leading gaps skipped" in m for m in warning_messages)
        assert any("AAPL" in m for m in warning_messages)
        assert any("5 mins" in m for m in warning_messages)

    def test_placeholder_mixed_leading_and_fillable(self) -> None:
        """Leading gaps are skipped but subsequent gaps are filled."""
        session_start = self._utc_dt(2024, 1, 2, 14, 30)
        all_ts = [session_start + timedelta(minutes=5 * i) for i in range(6)]
        # Gaps at index 0 (leading) and index 3 (fillable)
        present_ts = [all_ts[1], all_ts[2], all_ts[4], all_ts[5]]
        close_vals = [101.0, 102.0, 104.0, 105.0]

        df = self._build_df(present_ts, close_vals)
        store = MagicMock(spec=ParquetStore)
        store.read.return_value = df
        metadata = MagicMock(spec=MetadataIndex)
        normalizer = DataNormalizer(store=store, metadata=metadata)

        missing = pd.DatetimeIndex([all_ts[0], all_ts[3]], tz=UTC)
        filled_df, count = normalizer._insert_placeholders(df, missing, "AAPL", "5 mins")

        # Only index 3 gets a placeholder (index 0 is leading)
        assert count == 1
        assert all_ts[3] in filled_df.index
        assert all_ts[0] not in filled_df.index
        # Placeholder at index 3 uses prev bar (index 2) close = 102.0
        assert filled_df.loc[all_ts[3], "close"] == 102.0

    # ------------------------------------------------------------------
    # Original bars preserved unchanged
    # ------------------------------------------------------------------

    def test_placeholder_original_bars_unchanged(self) -> None:
        """Original non-placeholder bars retain exact OHLCV values."""
        session_start = self._utc_dt(2024, 1, 2, 14, 30)
        all_ts = [session_start + timedelta(minutes=5 * i) for i in range(6)]
        present_ts = all_ts[:3] + all_ts[4:]  # gap at index 3
        close_vals = [100.0, 101.0, 102.0, 104.0, 105.0]

        df = self._build_df(present_ts, close_vals)
        store = MagicMock(spec=ParquetStore)
        store.read.return_value = df
        metadata = MagicMock(spec=MetadataIndex)
        normalizer = DataNormalizer(store=store, metadata=metadata)

        missing = pd.DatetimeIndex([all_ts[3]], tz=UTC)
        filled_df, _ = normalizer._insert_placeholders(df, missing, "AAPL", "5 mins")

        # Every original bar should have identical values
        for ts in present_ts:
            original_row = df.loc[ts]
            filled_row = filled_df.loc[ts]
            assert filled_row["open"] == original_row["open"]
            assert filled_row["high"] == original_row["high"]
            assert filled_row["low"] == original_row["low"]
            assert filled_row["close"] == original_row["close"]
            assert filled_row["volume"] == original_row["volume"]

    # ------------------------------------------------------------------
    # No synthetic column
    # ------------------------------------------------------------------

    def test_placeholder_synthetic_column_added(self) -> None:
        """Filled DataFrame includes 'synthetic' bool column (C-14: provenance tracking)."""
        session_start = self._utc_dt(2024, 1, 2, 14, 30)
        all_ts = [session_start + timedelta(minutes=5 * i) for i in range(6)]
        present_ts = all_ts[:3] + all_ts[4:]

        df = self._build_df(present_ts)
        store = MagicMock(spec=ParquetStore)
        store.read.return_value = df
        metadata = MagicMock(spec=MetadataIndex)
        normalizer = DataNormalizer(store=store, metadata=metadata)

        missing = pd.DatetimeIndex([all_ts[3]], tz=UTC)
        filled_df, _ = normalizer._insert_placeholders(df, missing, "AAPL", "5 mins")

        assert list(filled_df.columns) == ["open", "high", "low", "close", "volume", "synthetic"]
        assert "synthetic" in filled_df.columns
        # Real bars are False, placeholder bar is True
        assert filled_df.loc[all_ts[3], "synthetic"] == True  # noqa: E712
        for ts in present_ts:
            assert filled_df.loc[ts, "synthetic"] == False  # noqa: E712

    # ------------------------------------------------------------------
    # Empty missing — no-op
    # ------------------------------------------------------------------

    def test_placeholder_empty_missing_returns_unchanged_df(self) -> None:
        """Zero gaps detected means no placeholders and DataFrame returned as-is."""
        session_start = self._utc_dt(2024, 1, 2, 14, 30)
        all_ts = [session_start + timedelta(minutes=5 * i) for i in range(6)]

        df = self._build_df(all_ts)
        store = MagicMock(spec=ParquetStore)
        store.read.return_value = df
        metadata = MagicMock(spec=MetadataIndex)
        normalizer = DataNormalizer(store=store, metadata=metadata)

        missing = pd.DatetimeIndex([], tz=UTC)
        filled_df, count = normalizer._insert_placeholders(df, missing, "AAPL", "5 mins")

        assert count == 0
        assert len(filled_df) == len(df)

    # ------------------------------------------------------------------
    # Integration via normalize() — placeholders_inserted count
    # ------------------------------------------------------------------

    def test_placeholder_count_in_normalization_result(self) -> None:
        """normalize() populates placeholders_inserted with correct count."""
        session_start = self._utc_dt(2024, 1, 2, 14, 30)
        all_ts = [session_start + timedelta(minutes=5 * i) for i in range(6)]
        # Remove 2 bars in the middle
        present_ts = [all_ts[0], all_ts[1], all_ts[4], all_ts[5]]

        result, _, _ = self._run_normalize(present_ts)

        assert result.success is True
        assert result.gaps_detected == 2
        assert result.placeholders_inserted == 2

    def test_placeholder_zero_when_no_gaps(self) -> None:
        """normalize() reports placeholders_inserted=0 when no gaps exist."""
        session_start = self._utc_dt(2024, 1, 2, 14, 30)
        all_ts = [session_start + timedelta(minutes=5 * i) for i in range(6)]

        result, _, _ = self._run_normalize(all_ts)

        assert result.placeholders_inserted == 0

    # ------------------------------------------------------------------
    # Sorted output
    # ------------------------------------------------------------------

    def test_placeholder_result_df_sorted_by_index(self) -> None:
        """Filled DataFrame has monotonically increasing DatetimeIndex."""
        session_start = self._utc_dt(2024, 1, 2, 14, 30)
        all_ts = [session_start + timedelta(minutes=5 * i) for i in range(6)]
        present_ts = [all_ts[0], all_ts[2], all_ts[5]]  # gaps at 1, 3, 4

        df = self._build_df(present_ts)
        store = MagicMock(spec=ParquetStore)
        store.read.return_value = df
        metadata = MagicMock(spec=MetadataIndex)
        normalizer = DataNormalizer(store=store, metadata=metadata)

        missing = pd.DatetimeIndex([all_ts[1], all_ts[3], all_ts[4]], tz=UTC)
        filled_df, _ = normalizer._insert_placeholders(df, missing, "AAPL", "5 mins")

        assert filled_df.index.is_monotonic_increasing


# ---------------------------------------------------------------------------
# TestProperty5PlaceholderConstruction
# ---------------------------------------------------------------------------


class TestProperty5PlaceholderConstruction:
    """Property 5: Placeholder bars use forward-fill construction.

    Verify offline:
        pytest tests/unit/data/historical/test_normalizer.py -v -k "property_5"

    Requirement Trace: Req 4.2, 4.4
    """

    @staticmethod
    def _utc_dt(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> datetime:
        return datetime(year, month, day, hour, minute, tzinfo=UTC)

    @given(
        num_bars=st.integers(min_value=4, max_value=20),
        removal_indices=st.lists(st.integers(min_value=1, max_value=18), min_size=1, max_size=5, unique=True),
        base_close=st.floats(min_value=10.0, max_value=500.0, allow_nan=False, allow_infinity=False),
    )
    @settings(max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property_5_placeholder_forward_fill(
        self,
        num_bars: int,
        removal_indices: list[int],
        base_close: float,
    ) -> None:
        """Each placeholder OHLC == immediately preceding bar's close, volume == 0.0."""
        session_start = self._utc_dt(2024, 1, 2, 14, 0)
        all_ts = [session_start + timedelta(minutes=5 * i) for i in range(num_bars)]

        # Filter removal indices to valid range (> 0, < num_bars)
        valid_removals = sorted({idx for idx in removal_indices if 0 < idx < num_bars})
        if not valid_removals:
            return

        # Build close values with distinct values per bar
        close_values = [base_close + i * 0.5 for i in range(num_bars)]

        # Build DataFrame without the removed bars
        present_indices = [i for i in range(num_bars) if i not in valid_removals]
        present_ts = [all_ts[i] for i in present_indices]
        present_closes = [close_values[i] for i in present_indices]
        n = len(present_ts)
        idx = pd.DatetimeIndex(present_ts, tz=UTC)
        df = pd.DataFrame(
            {
                "open": [c - 0.5 for c in present_closes],
                "high": [c + 1.0 for c in present_closes],
                "low": [c - 1.0 for c in present_closes],
                "close": present_closes,
                "volume": [1000.0] * n,
            },
            index=idx,
        )

        # Create missing index and insert placeholders
        missing = pd.DatetimeIndex([all_ts[i] for i in valid_removals], tz=UTC)
        normalizer = DataNormalizer(store=MagicMock(spec=ParquetStore), metadata=MagicMock(spec=MetadataIndex))
        filled_df, count = normalizer._insert_placeholders(df, missing, "TEST", "5 mins")

        # Verify each placeholder
        for removal_idx in valid_removals:
            gap_ts = all_ts[removal_idx]
            if gap_ts not in filled_df.index:
                # Leading gap — skipped correctly
                continue

            row = filled_df.loc[gap_ts]

            # Find the immediately preceding bar in the ORIGINAL DataFrame
            preceding_in_original = df.index[df.index < gap_ts]
            if preceding_in_original.empty:
                continue  # Leading gap

            prev_close = df.loc[preceding_in_original[-1], "close"]

            assert row["open"] == prev_close, f"Placeholder at {gap_ts}: open={row['open']} != prev_close={prev_close}"
            assert row["high"] == prev_close, f"Placeholder at {gap_ts}: high={row['high']} != prev_close={prev_close}"
            assert row["low"] == prev_close, f"Placeholder at {gap_ts}: low={row['low']} != prev_close={prev_close}"
            assert row["close"] == prev_close, (
                f"Placeholder at {gap_ts}: close={row['close']} != prev_close={prev_close}"
            )
            assert row["volume"] == 0.0, f"Placeholder at {gap_ts}: volume={row['volume']} != 0.0"


# ---------------------------------------------------------------------------
# TestProperty11OriginalBarsPreserved
# ---------------------------------------------------------------------------


class TestProperty11OriginalBarsPreserved:
    """Property 11: Original bars preserved unchanged after normalization.

    Verify offline:
        pytest tests/unit/data/historical/test_normalizer.py -v -k "property_11"

    Requirement Trace: Req 9.3
    """

    @staticmethod
    def _utc_dt(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> datetime:
        return datetime(year, month, day, hour, minute, tzinfo=UTC)

    @given(
        num_bars=st.integers(min_value=4, max_value=20),
        removal_indices=st.lists(st.integers(min_value=1, max_value=18), min_size=1, max_size=5, unique=True),
        base_close=st.floats(min_value=10.0, max_value=500.0, allow_nan=False, allow_infinity=False),
    )
    @settings(max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property_11_original_bars_preserved(
        self,
        num_bars: int,
        removal_indices: list[int],
        base_close: float,
    ) -> None:
        """All original bars retain exact OHLCV values; none removed or reordered."""
        session_start = self._utc_dt(2024, 1, 2, 14, 0)
        all_ts = [session_start + timedelta(minutes=5 * i) for i in range(num_bars)]

        valid_removals = sorted({idx for idx in removal_indices if 0 < idx < num_bars})
        if not valid_removals:
            return

        close_values = [base_close + i * 0.5 for i in range(num_bars)]
        present_indices = [i for i in range(num_bars) if i not in valid_removals]
        present_ts = [all_ts[i] for i in present_indices]
        present_closes = [close_values[i] for i in present_indices]
        n = len(present_ts)
        idx = pd.DatetimeIndex(present_ts, tz=UTC)
        df = pd.DataFrame(
            {
                "open": [c - 0.5 for c in present_closes],
                "high": [c + 1.0 for c in present_closes],
                "low": [c - 1.0 for c in present_closes],
                "close": present_closes,
                "volume": [1000.0] * n,
            },
            index=idx,
        )

        # Save a copy of original values for comparison
        original_copy = df.copy(deep=True)

        # Insert placeholders
        missing = pd.DatetimeIndex([all_ts[i] for i in valid_removals], tz=UTC)
        normalizer = DataNormalizer(store=MagicMock(spec=ParquetStore), metadata=MagicMock(spec=MetadataIndex))
        filled_df, _ = normalizer._insert_placeholders(df, missing, "TEST", "5 mins")

        # Assert every original timestamp is present in the filled DataFrame
        for ts in present_ts:
            assert ts in filled_df.index, f"Original bar at {ts} missing from filled DataFrame"

        # Assert every original bar has identical OHLCV values
        for ts in present_ts:
            orig_row = original_copy.loc[ts]
            filled_row = filled_df.loc[ts]
            assert filled_row["open"] == orig_row["open"], f"open changed at {ts}"
            assert filled_row["high"] == orig_row["high"], f"high changed at {ts}"
            assert filled_row["low"] == orig_row["low"], f"low changed at {ts}"
            assert filled_row["close"] == orig_row["close"], f"close changed at {ts}"
            assert filled_row["volume"] == orig_row["volume"], f"volume changed at {ts}"

        # Assert no original bars were removed (all present in filled)
        assert all(ts in filled_df.index for ts in present_ts)


# ---------------------------------------------------------------------------
# TestContiguityAndWrite
# ---------------------------------------------------------------------------


class TestContiguityAndWrite:
    """Tests for contiguity verification and conditional Parquet write (Task 3.7).

    Verify offline:
        pytest tests/unit/data/historical/test_normalizer.py -v -k "contiguity or write"

    Requirement Trace: Req 4.6, 4.7, 4.8, 4.9, 9.1, 9.4
    """

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _utc_dt(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> datetime:
        return datetime(year, month, day, hour, minute, tzinfo=UTC)

    @staticmethod
    def _build_df(timestamps: list[datetime], close_values: list[float] | None = None) -> pd.DataFrame:
        n = len(timestamps)
        if close_values is None:
            close_values = [100.0 + i for i in range(n)]
        idx = pd.DatetimeIndex(timestamps, tz=UTC)
        return pd.DataFrame(
            {
                "open": [c - 0.5 for c in close_values],
                "high": [c + 1.0 for c in close_values],
                "low": [c - 1.0 for c in close_values],
                "close": close_values,
                "volume": [1000.0] * n,
            },
            index=idx,
        )

    # ------------------------------------------------------------------
    # Contiguity passes — write to disk
    # ------------------------------------------------------------------

    def test_write_called_when_gaps_filled(self) -> None:
        """ParquetStore.write() called when placeholders successfully inserted."""
        session_start = self._utc_dt(2024, 1, 2, 14, 30)
        all_ts = [session_start + timedelta(minutes=5 * i) for i in range(6)]
        # Remove middle bar to create a gap
        present_ts = all_ts[:3] + all_ts[4:]

        store = MagicMock(spec=ParquetStore)
        store.read.return_value = self._build_df(present_ts)
        metadata = MagicMock(spec=MetadataIndex)
        metadata.get_trading_schedule.return_value = ("20240102:0930-1000", "20240102:0930-1000", "US/Eastern")
        normalizer = DataNormalizer(store=store, metadata=metadata)

        result = normalizer.normalize("AAPL", "STK", "SMART", "USD", "5 mins")

        assert result.success is True
        assert result.placeholders_inserted == 1
        store.write.assert_called_once()
        # Verify the DataFrame passed to write has 6 rows (5 original + 1 placeholder)
        written_df = store.write.call_args[0][0]
        assert len(written_df) == 6

    def test_write_receives_correct_args(self) -> None:
        """ParquetStore.write() called with correct (df, symbol, sec_type, bar_size)."""
        session_start = self._utc_dt(2024, 1, 2, 14, 30)
        all_ts = [session_start + timedelta(minutes=5 * i) for i in range(6)]
        present_ts = all_ts[:2] + all_ts[3:]  # gap at index 2

        store = MagicMock(spec=ParquetStore)
        store.read.return_value = self._build_df(present_ts)
        metadata = MagicMock(spec=MetadataIndex)
        metadata.get_trading_schedule.return_value = ("20240102:0930-1000", "20240102:0930-1000", "US/Eastern")
        normalizer = DataNormalizer(store=store, metadata=metadata)

        normalizer.normalize("AAPL", "STK", "SMART", "USD", "5 mins")

        call_args = store.write.call_args
        assert call_args[0][1] == "AAPL"  # symbol
        assert call_args[0][2] == "STK"  # sec_type
        assert call_args[0][3] == "5 mins"  # bar_size

    # ------------------------------------------------------------------
    # No gaps — no write (Req 4.9)
    # ------------------------------------------------------------------

    def test_write_not_called_when_no_gaps(self) -> None:
        """ParquetStore.write() NOT called when zero gaps detected."""
        session_start = self._utc_dt(2024, 1, 2, 14, 30)
        all_ts = [session_start + timedelta(minutes=5 * i) for i in range(6)]

        store = MagicMock(spec=ParquetStore)
        store.read.return_value = self._build_df(all_ts)
        metadata = MagicMock(spec=MetadataIndex)
        metadata.get_trading_schedule.return_value = ("20240102:0930-1000", "20240102:0930-1000", "US/Eastern")
        normalizer = DataNormalizer(store=store, metadata=metadata)

        result = normalizer.normalize("AAPL", "STK", "SMART", "USD", "5 mins")

        assert result.gaps_detected == 0
        assert result.placeholders_inserted == 0
        store.write.assert_not_called()

    def test_write_not_called_when_only_leading_gaps(self) -> None:
        """No write when DataFrame contains only trailing portion of session (no gaps within stored range)."""
        session_start = self._utc_dt(2024, 1, 2, 14, 30)
        all_ts = [session_start + timedelta(minutes=5 * i) for i in range(6)]
        # Only have the last 3 bars — timestamps before df_min are excluded from expected set
        present_ts = all_ts[3:]

        store = MagicMock(spec=ParquetStore)
        store.read.return_value = self._build_df(present_ts)
        metadata = MagicMock(spec=MetadataIndex)
        metadata.get_trading_schedule.return_value = ("20240102:0930-1000", "20240102:0930-1000", "US/Eastern")
        normalizer = DataNormalizer(store=store, metadata=metadata)

        result = normalizer.normalize("AAPL", "STK", "SMART", "USD", "5 mins")

        # No gaps detected within [df_min, df_max] — timestamps before first bar
        # are excluded by _generate_expected_timestamps filtering
        assert result.gaps_detected == 0
        assert result.placeholders_inserted == 0
        store.write.assert_not_called()

    # ------------------------------------------------------------------
    # Contiguity failure — RuntimeError raised
    # ------------------------------------------------------------------

    def test_contiguity_failure_raises_runtime_error(self) -> None:
        """RuntimeError raised when contiguity check fails after insertion."""
        session_start = self._utc_dt(2024, 1, 2, 14, 30)
        all_ts = [session_start + timedelta(minutes=5 * i) for i in range(6)]
        present_ts = all_ts[:3] + all_ts[4:]  # gap at index 3

        store = MagicMock(spec=ParquetStore)
        store.read.return_value = self._build_df(present_ts)
        metadata = MagicMock(spec=MetadataIndex)
        metadata.get_trading_schedule.return_value = ("20240102:0930-1000", "20240102:0930-1000", "US/Eastern")
        normalizer = DataNormalizer(store=store, metadata=metadata)

        # Sabotage _insert_placeholders to return a df that's missing a timestamp
        # by monkey-patching it to NOT actually insert the placeholder

        def broken_insert(
            df: pd.DataFrame,
            missing: pd.DatetimeIndex,
            symbol: str,
            bar_size: str,
        ) -> tuple[pd.DataFrame, int]:
            # Return the original df unchanged but claim 1 was inserted
            return df, 1

        normalizer._insert_placeholders = broken_insert  # type: ignore[assignment]

        with pytest.raises(RuntimeError, match="Contiguity verification failed"):
            normalizer.normalize("AAPL", "STK", "SMART", "USD", "5 mins")

    def test_contiguity_failure_does_not_write(self) -> None:
        """ParquetStore.write() NOT called when contiguity fails."""
        session_start = self._utc_dt(2024, 1, 2, 14, 30)
        all_ts = [session_start + timedelta(minutes=5 * i) for i in range(6)]
        present_ts = all_ts[:3] + all_ts[4:]

        store = MagicMock(spec=ParquetStore)
        store.read.return_value = self._build_df(present_ts)
        metadata = MagicMock(spec=MetadataIndex)
        metadata.get_trading_schedule.return_value = ("20240102:0930-1000", "20240102:0930-1000", "US/Eastern")
        normalizer = DataNormalizer(store=store, metadata=metadata)

        def broken_insert(
            df: pd.DataFrame,
            missing: pd.DatetimeIndex,
            symbol: str,
            bar_size: str,
        ) -> tuple[pd.DataFrame, int]:
            return df, 1

        normalizer._insert_placeholders = broken_insert  # type: ignore[assignment]

        with pytest.raises(RuntimeError):
            normalizer.normalize("AAPL", "STK", "SMART", "USD", "5 mins")

        store.write.assert_not_called()

    # ------------------------------------------------------------------
    # Contiguity verification helper directly
    # ------------------------------------------------------------------

    def test_verify_contiguity_returns_zero_for_complete_df(self) -> None:
        """_verify_contiguity returns 0 when all expected timestamps present."""
        session_start = self._utc_dt(2024, 1, 2, 14, 30)
        all_ts = [session_start + timedelta(minutes=5 * i) for i in range(6)]
        df = self._build_df(all_ts)

        sessions = [(session_start, self._utc_dt(2024, 1, 2, 15, 0))]
        normalizer = DataNormalizer(store=MagicMock(spec=ParquetStore), metadata=MagicMock(spec=MetadataIndex))

        result = normalizer._verify_contiguity(df, sessions, "5 mins")

        assert result == 0

    def test_verify_contiguity_returns_count_of_missing(self) -> None:
        """_verify_contiguity returns the number of still-missing timestamps."""
        session_start = self._utc_dt(2024, 1, 2, 14, 30)
        all_ts = [session_start + timedelta(minutes=5 * i) for i in range(6)]
        # Omit 2 bars
        present_ts = [all_ts[0], all_ts[1], all_ts[3], all_ts[5]]
        df = self._build_df(present_ts)

        sessions = [(session_start, self._utc_dt(2024, 1, 2, 15, 0))]
        normalizer = DataNormalizer(store=MagicMock(spec=ParquetStore), metadata=MagicMock(spec=MetadataIndex))

        result = normalizer._verify_contiguity(df, sessions, "5 mins")

        assert result == 2

    # ------------------------------------------------------------------
    # Written DataFrame has contiguous index
    # ------------------------------------------------------------------

    def test_write_df_has_contiguous_index(self) -> None:
        """DataFrame written to ParquetStore has fully contiguous DatetimeIndex."""
        session_start = self._utc_dt(2024, 1, 2, 14, 30)
        all_ts = [session_start + timedelta(minutes=5 * i) for i in range(6)]
        present_ts = [all_ts[0], all_ts[1], all_ts[4], all_ts[5]]  # gaps at 2, 3

        store = MagicMock(spec=ParquetStore)
        store.read.return_value = self._build_df(present_ts)
        metadata = MagicMock(spec=MetadataIndex)
        metadata.get_trading_schedule.return_value = ("20240102:0930-1000", "20240102:0930-1000", "US/Eastern")
        normalizer = DataNormalizer(store=store, metadata=metadata)

        normalizer.normalize("AAPL", "STK", "SMART", "USD", "5 mins")

        written_df = store.write.call_args[0][0]
        # All 6 expected timestamps should be present
        for ts in all_ts:
            assert ts in written_df.index
        assert written_df.index.is_monotonic_increasing


# ---------------------------------------------------------------------------
# TestProperty4ContiguousIndex
# ---------------------------------------------------------------------------


class TestProperty4ContiguousIndex:
    """Property 4: Normalization produces contiguous index.

    Verify offline:
        pytest tests/unit/data/historical/test_normalizer.py -v -k "property_4"

    Requirement Trace: Req 4.1, 4.7
    """

    @staticmethod
    def _utc_dt(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> datetime:
        return datetime(year, month, day, hour, minute, tzinfo=UTC)

    @staticmethod
    def _build_sessions(
        num_sessions: int,
        session_start_hour: int,
        session_duration_minutes: int,
    ) -> list[tuple[datetime, datetime]]:
        base_date = datetime(2024, 3, 4, tzinfo=UTC)
        sessions: list[tuple[datetime, datetime]] = []
        for day_offset in range(num_sessions):
            start = base_date.replace(day=base_date.day + day_offset, hour=session_start_hour, minute=0)
            end = start + timedelta(minutes=session_duration_minutes)
            sessions.append((start, end))
        return sessions

    @staticmethod
    def _compute_all_expected(
        sessions: list[tuple[datetime, datetime]],
        period_seconds: int,
    ) -> list[datetime]:
        all_expected: list[datetime] = []
        for start_utc, end_utc in sessions:
            current = start_utc
            while current < end_utc:
                all_expected.append(current)
                current += timedelta(seconds=period_seconds)
        return all_expected

    @staticmethod
    def _build_schedule_str(sessions: list[tuple[datetime, datetime]]) -> str:
        segments: list[str] = []
        for start_utc, end_utc in sessions:
            date_str = start_utc.strftime("%Y%m%d")
            start_time = start_utc.strftime("%H%M")
            end_time = end_utc.strftime("%H%M")
            segments.append(f"{date_str}:{start_time}-{end_time}")
        return ";".join(segments)

    @given(
        num_sessions=st.integers(min_value=1, max_value=3),
        session_start_hour=st.integers(min_value=9, max_value=14),
        session_duration_minutes=st.sampled_from([30, 60, 90, 120]),
        bar_size=st.sampled_from(["5 mins", "15 mins", "30 mins"]),
        removal_seed=st.integers(min_value=0, max_value=2**32 - 1),
        removal_fraction=st.floats(min_value=0.05, max_value=0.80),
    )
    @settings(max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property_4_contiguous_index_after_normalization(
        self,
        num_sessions: int,
        session_start_hour: int,
        session_duration_minutes: int,
        bar_size: str,
        removal_seed: int,
        removal_fraction: float,
    ) -> None:
        """After normalization, no expected timestamps are missing within [df_min, df_max]."""
        import random

        from src.core.const import BAR_PERIOD_SECONDS

        sessions = self._build_sessions(num_sessions, session_start_hour, session_duration_minutes)
        period_seconds = BAR_PERIOD_SECONDS[bar_size]
        all_expected = self._compute_all_expected(sessions, period_seconds)

        if len(all_expected) < 3:
            return

        # Randomly remove bars (but keep first and last to anchor df_min/df_max)
        rng = random.Random(removal_seed)  # noqa: S311
        middle_indices = list(range(1, len(all_expected) - 1))
        num_to_remove = max(1, int(len(middle_indices) * removal_fraction))
        indices_to_remove = set(rng.sample(middle_indices, min(num_to_remove, len(middle_indices))))

        actual_timestamps = [ts for i, ts in enumerate(all_expected) if i not in indices_to_remove]
        if len(actual_timestamps) < 2:
            return

        # Build DataFrame
        n = len(actual_timestamps)
        df = pd.DataFrame(
            {"open": [100.0] * n, "high": [101.0] * n, "low": [99.0] * n, "close": [100.5] * n, "volume": [1000.0] * n},
            index=pd.DatetimeIndex(actual_timestamps, tz=UTC),
        )

        # Configure mocks — capture the written DataFrame
        schedule_str = self._build_schedule_str(sessions)
        store_mock = MagicMock(spec=ParquetStore)
        store_mock.read.return_value = df
        metadata_mock = MagicMock(spec=MetadataIndex)
        metadata_mock.get_trading_schedule.return_value = (schedule_str, schedule_str, "UTC")

        normalizer = DataNormalizer(store=store_mock, metadata=metadata_mock)
        result = normalizer.normalize("TEST", "STK", "SMART", "USD", bar_size)

        assert result.success is True

        # Get the written DataFrame (the one passed to store.write)
        written_df = store_mock.write.call_args[0][0] if store_mock.write.called else df

        # Verify contiguity: all expected timestamps within [written_min, written_max] are present
        written_min = written_df.index.min().to_pydatetime()
        written_max = written_df.index.max().to_pydatetime()
        expected_in_range = {ts for ts in all_expected if written_min <= ts <= written_max}
        actual_set = set(written_df.index.to_pydatetime())

        missing_after_norm = expected_in_range - actual_set
        assert len(missing_after_norm) == 0, f"{len(missing_after_norm)} timestamps still missing after normalization"


# ---------------------------------------------------------------------------
# TestProperty10NormalizationIdempotency
# ---------------------------------------------------------------------------


class TestProperty10NormalizationIdempotency:
    """Property 10: Normalization idempotency.

    Verify offline:
        pytest tests/unit/data/historical/test_normalizer.py -v -k "property_10"

    Requirement Trace: Req 9.1, 9.2, 9.4
    """

    @staticmethod
    def _utc_dt(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> datetime:
        return datetime(year, month, day, hour, minute, tzinfo=UTC)

    @staticmethod
    def _build_sessions(
        num_sessions: int,
        session_start_hour: int,
        session_duration_minutes: int,
    ) -> list[tuple[datetime, datetime]]:
        base_date = datetime(2024, 3, 4, tzinfo=UTC)
        sessions: list[tuple[datetime, datetime]] = []
        for day_offset in range(num_sessions):
            start = base_date.replace(day=base_date.day + day_offset, hour=session_start_hour, minute=0)
            end = start + timedelta(minutes=session_duration_minutes)
            sessions.append((start, end))
        return sessions

    @staticmethod
    def _compute_all_expected(
        sessions: list[tuple[datetime, datetime]],
        period_seconds: int,
    ) -> list[datetime]:
        all_expected: list[datetime] = []
        for start_utc, end_utc in sessions:
            current = start_utc
            while current < end_utc:
                all_expected.append(current)
                current += timedelta(seconds=period_seconds)
        return all_expected

    @staticmethod
    def _build_schedule_str(sessions: list[tuple[datetime, datetime]]) -> str:
        segments: list[str] = []
        for start_utc, end_utc in sessions:
            date_str = start_utc.strftime("%Y%m%d")
            start_time = start_utc.strftime("%H%M")
            end_time = end_utc.strftime("%H%M")
            segments.append(f"{date_str}:{start_time}-{end_time}")
        return ";".join(segments)

    @given(
        num_sessions=st.integers(min_value=1, max_value=2),
        session_start_hour=st.integers(min_value=9, max_value=14),
        session_duration_minutes=st.sampled_from([30, 60]),
        bar_size=st.sampled_from(["5 mins", "15 mins"]),
        removal_seed=st.integers(min_value=0, max_value=2**32 - 1),
        removal_fraction=st.floats(min_value=0.1, max_value=0.7),
    )
    @settings(max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property_10_second_normalize_is_noop(
        self,
        num_sessions: int,
        session_start_hour: int,
        session_duration_minutes: int,
        bar_size: str,
        removal_seed: int,
        removal_fraction: float,
    ) -> None:
        """Second normalize() on already-normalised data produces 0 gaps and 0 placeholders."""
        import random

        from src.core.const import BAR_PERIOD_SECONDS

        sessions = self._build_sessions(num_sessions, session_start_hour, session_duration_minutes)
        period_seconds = BAR_PERIOD_SECONDS[bar_size]
        all_expected = self._compute_all_expected(sessions, period_seconds)

        if len(all_expected) < 3:
            return

        # Remove middle bars (keep first and last)
        rng = random.Random(removal_seed)  # noqa: S311
        middle_indices = list(range(1, len(all_expected) - 1))
        num_to_remove = max(1, int(len(middle_indices) * removal_fraction))
        indices_to_remove = set(rng.sample(middle_indices, min(num_to_remove, len(middle_indices))))

        actual_timestamps = [ts for i, ts in enumerate(all_expected) if i not in indices_to_remove]
        if len(actual_timestamps) < 2:
            return

        # Build initial DataFrame with gaps
        n = len(actual_timestamps)
        df = pd.DataFrame(
            {"open": [100.0] * n, "high": [101.0] * n, "low": [99.0] * n, "close": [100.5] * n, "volume": [1000.0] * n},
            index=pd.DatetimeIndex(actual_timestamps, tz=UTC),
        )

        schedule_str = self._build_schedule_str(sessions)

        # --- First normalize ---
        store_mock = MagicMock(spec=ParquetStore)
        store_mock.read.return_value = df
        metadata_mock = MagicMock(spec=MetadataIndex)
        metadata_mock.get_trading_schedule.return_value = (schedule_str, schedule_str, "UTC")

        normalizer = DataNormalizer(store=store_mock, metadata=metadata_mock)
        first_result = normalizer.normalize("TEST", "STK", "SMART", "USD", bar_size)
        assert first_result.success is True

        # Get the written (filled) DataFrame
        filled_df = store_mock.write.call_args[0][0] if store_mock.write.called else df

        # --- Second normalize (reading the filled DataFrame) ---
        store_mock2 = MagicMock(spec=ParquetStore)
        store_mock2.read.return_value = filled_df
        metadata_mock2 = MagicMock(spec=MetadataIndex)
        metadata_mock2.get_trading_schedule.return_value = (schedule_str, schedule_str, "UTC")

        normalizer2 = DataNormalizer(store=store_mock2, metadata=metadata_mock2)
        second_result = normalizer2.normalize("TEST", "STK", "SMART", "USD", bar_size)

        # Second pass must detect zero gaps and insert zero placeholders
        assert second_result.success is True
        assert second_result.gaps_detected == 0, f"Second pass detected {second_result.gaps_detected} gaps"
        assert second_result.placeholders_inserted == 0
        store_mock2.write.assert_not_called()


# ---------------------------------------------------------------------------
# TestNormalizerEdgeCases
# ---------------------------------------------------------------------------


class TestNormalizerEdgeCases:
    """Edge case tests for DataNormalizer.normalize().

    Verify offline:
        pytest tests/unit/data/historical/test_normalizer.py -v -k "edge"

    Requirement Trace: Req 1.4, 4.3, 4.8, 4.9, 8.4
    """

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _utc_dt(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> datetime:
        return datetime(year, month, day, hour, minute, tzinfo=UTC)

    @staticmethod
    def _build_df(timestamps: list[datetime]) -> pd.DataFrame:
        n = len(timestamps)
        idx = pd.DatetimeIndex(timestamps, tz=UTC)
        return pd.DataFrame(
            {"open": [100.0] * n, "high": [101.0] * n, "low": [99.0] * n, "close": [100.5] * n, "volume": [1000.0] * n},
            index=idx,
        )

    # ------------------------------------------------------------------
    # Req 8.4: No Parquet data returns success with 0 gaps
    # ------------------------------------------------------------------

    def test_edge_no_parquet_data_returns_success(self) -> None:
        """normalize() returns success with 0 gaps when no Parquet file exists."""
        store = MagicMock(spec=ParquetStore)
        store.read.return_value = None
        metadata = MagicMock(spec=MetadataIndex)
        normalizer = DataNormalizer(store=store, metadata=metadata)

        result = normalizer.normalize("AAPL", "STK", "SMART", "USD", "5 mins")

        assert result.success is True
        assert result.gaps_detected == 0
        assert result.placeholders_inserted == 0
        assert result.error_message is None

    # ------------------------------------------------------------------
    # Req 1.4: No trading schedule skips gap detection with WARNING
    # ------------------------------------------------------------------

    def test_edge_no_trading_schedule_logs_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        """normalize() logs WARNING and skips gap detection when no schedule found."""
        store = MagicMock(spec=ParquetStore)
        store.read.return_value = self._build_df([self._utc_dt(2024, 1, 2, 14, 30)])
        metadata = MagicMock(spec=MetadataIndex)
        metadata.get_trading_schedule.return_value = None
        normalizer = DataNormalizer(store=store, metadata=metadata)

        with caplog.at_level("WARNING"):
            result = normalizer.normalize("AAPL", "STK", "SMART", "USD", "5 mins")

        assert result.success is True
        assert result.gaps_detected == 0
        warning_msgs = [r.message for r in caplog.records if r.levelname == "WARNING"]
        assert any("no trading schedule" in m for m in warning_msgs)
        metadata.delete_data_gaps.assert_not_called()
        store.write.assert_not_called()

    # ------------------------------------------------------------------
    # Req 4.8: Contiguity failure raises RuntimeError without disk write
    # ------------------------------------------------------------------

    def test_edge_contiguity_failure_raises_without_write(self) -> None:
        """RuntimeError raised and no write when contiguity cannot be achieved."""
        session_start = self._utc_dt(2024, 1, 2, 14, 30)
        all_ts = [session_start + timedelta(minutes=5 * i) for i in range(6)]
        present_ts = all_ts[:3] + all_ts[4:]

        store = MagicMock(spec=ParquetStore)
        store.read.return_value = self._build_df(present_ts)
        metadata = MagicMock(spec=MetadataIndex)
        metadata.get_trading_schedule.return_value = ("20240102:0930-1000", "20240102:0930-1000", "US/Eastern")
        normalizer = DataNormalizer(store=store, metadata=metadata)

        # Sabotage insertion to not actually insert
        def broken_insert(
            df: pd.DataFrame,
            missing: pd.DatetimeIndex,
            symbol: str,
            bar_size: str,
        ) -> tuple[pd.DataFrame, int]:
            return df, 1  # Claims insertion but doesn't do it

        normalizer._insert_placeholders = broken_insert  # type: ignore[assignment]

        with pytest.raises(RuntimeError, match="Contiguity verification failed"):
            normalizer.normalize("AAPL", "STK", "SMART", "USD", "5 mins")

        store.write.assert_not_called()

    # ------------------------------------------------------------------
    # Req 4.9: No write when zero gaps detected
    # ------------------------------------------------------------------

    def test_edge_no_write_when_zero_gaps(self) -> None:
        """ParquetStore.write() is never called when the DataFrame is already complete."""
        session_start = self._utc_dt(2024, 1, 2, 14, 30)
        all_ts = [session_start + timedelta(minutes=5 * i) for i in range(6)]

        store = MagicMock(spec=ParquetStore)
        store.read.return_value = self._build_df(all_ts)
        metadata = MagicMock(spec=MetadataIndex)
        metadata.get_trading_schedule.return_value = ("20240102:0930-1000", "20240102:0930-1000", "US/Eastern")
        normalizer = DataNormalizer(store=store, metadata=metadata)

        result = normalizer.normalize("AAPL", "STK", "SMART", "USD", "5 mins")

        assert result.gaps_detected == 0
        assert result.placeholders_inserted == 0
        store.write.assert_not_called()

    # ------------------------------------------------------------------
    # Req 4.3: Leading gaps skipped with WARNING log
    # ------------------------------------------------------------------

    def test_edge_leading_gaps_warning_includes_symbol_barsize_count(self, caplog: pytest.LogCaptureFixture) -> None:
        """Leading gap skip WARNING includes symbol, bar_size, and count of skipped timestamps."""
        session_start = self._utc_dt(2024, 1, 2, 14, 30)
        all_ts = [session_start + timedelta(minutes=5 * i) for i in range(6)]

        # Build a DataFrame that has only bars 2-5, but also bar 0 missing (leading)
        # To trigger leading gaps via _insert_placeholders directly:
        present_ts = all_ts[2:]
        df = self._build_df(present_ts)

        normalizer = DataNormalizer(store=MagicMock(spec=ParquetStore), metadata=MagicMock(spec=MetadataIndex))
        missing = pd.DatetimeIndex([all_ts[0], all_ts[1]], tz=UTC)

        with caplog.at_level("WARNING"):
            _, count = normalizer._insert_placeholders(df, missing, "MSFT", "15 mins")

        assert count == 0
        warning_msgs = [r.message for r in caplog.records if r.levelname == "WARNING"]
        assert any("MSFT" in m and "15 mins" in m and "2 leading gaps" in m for m in warning_msgs)
