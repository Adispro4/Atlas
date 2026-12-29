"""Unit tests for src/indicators/adapter.py — DataFrameAdapter.

Covers Task 11.2:
  DataFrameAdapter.extract() — full unit test suite verifying every documented
  contract: dtype, contiguity, memory independence, NaN preservation,
  KeyError on missing column (with informative message), TypeError on
  non-numeric column, empty DataFrame, and single-row DataFrame.

Requirement trace: Req 2.1, Req 2.2, Req 2.3, Req 2.4, Req 2.5, Req 2.6
Task trace: Task 11.2
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from src.indicators.adapter import DataFrameAdapter


# ---------------------------------------------------------------------------
# Valid extraction — dtype, contiguity, value correctness (Req 2.1, Req 2.2)
# ---------------------------------------------------------------------------


class TestExtractValidColumn:
    """Tests for successful extraction from a well-formed numeric column."""

    def test_returns_float64_array(self) -> None:
        """Extracted array dtype must be float64 regardless of source dtype."""
        df = pd.DataFrame({"close": [1.0, 2.0, 3.0]})
        result = DataFrameAdapter.extract(df, "close")
        assert result.dtype == np.float64

    def test_values_match_source_column(self) -> None:
        """Extracted values must numerically equal the source column values."""
        data = [10.5, 20.0, 30.75, 40.0]
        df = pd.DataFrame({"price": data})
        result = DataFrameAdapter.extract(df, "price")
        np.testing.assert_array_equal(result, np.array(data, dtype=np.float64))

    def test_output_is_1d(self) -> None:
        """Result must be a 1-D array (ndim == 1)."""
        df = pd.DataFrame({"volume": [100.0, 200.0, 300.0]})
        result = DataFrameAdapter.extract(df, "volume")
        assert result.ndim == 1

    def test_output_length_equals_dataframe_length(self) -> None:
        """Output length must equal len(df)."""
        df = pd.DataFrame({"open": np.arange(50.0)})
        result = DataFrameAdapter.extract(df, "open")
        assert len(result) == len(df)

    def test_c_contiguous_memory_layout(self) -> None:
        """Returned array must be C-contiguous (flags['C_CONTIGUOUS'] == True)."""
        df = pd.DataFrame({"high": [1.0, 2.0, 3.0, 4.0, 5.0]})
        result = DataFrameAdapter.extract(df, "high")
        assert result.flags["C_CONTIGUOUS"] is True

    def test_integer_column_coerced_to_float64(self) -> None:
        """An integer-dtype column must be successfully coerced to float64."""
        df = pd.DataFrame({"count": pd.array([1, 2, 3, 4], dtype="int64")})
        result = DataFrameAdapter.extract(df, "count")
        assert result.dtype == np.float64
        np.testing.assert_array_equal(result, np.array([1.0, 2.0, 3.0, 4.0]))

    def test_returns_ndarray_instance(self) -> None:
        """Result must be an instance of np.ndarray."""
        df = pd.DataFrame({"low": [5.0, 6.0, 7.0]})
        result = DataFrameAdapter.extract(df, "low")
        assert isinstance(result, np.ndarray)

    def test_multicolumn_dataframe_extracts_correct_column(self) -> None:
        """Extraction must target only the requested column in a wide DataFrame."""
        df = pd.DataFrame(
            {
                "open": [1.0, 2.0, 3.0],
                "close": [4.0, 5.0, 6.0],
                "volume": [7.0, 8.0, 9.0],
            }
        )
        result = DataFrameAdapter.extract(df, "close")
        np.testing.assert_array_equal(result, np.array([4.0, 5.0, 6.0]))

    def test_extract_from_ohlcv_df_50(self, ohlcv_df_50: pd.DataFrame) -> None:
        """Extraction from the shared 50-bar fixture must produce correct output."""
        result = DataFrameAdapter.extract(ohlcv_df_50, "close")
        expected = ohlcv_df_50["close"].to_numpy(dtype=np.float64)
        assert result.dtype == np.float64
        assert result.flags["C_CONTIGUOUS"] is True
        np.testing.assert_array_equal(result, expected)

    def test_extract_from_ohlcv_df_200(self, ohlcv_df_200: pd.DataFrame) -> None:
        """Extraction from the shared 200-bar fixture must produce correct output."""
        result = DataFrameAdapter.extract(ohlcv_df_200, "volume")
        expected = ohlcv_df_200["volume"].to_numpy(dtype=np.float64)
        np.testing.assert_array_equal(result, expected)


# ---------------------------------------------------------------------------
# Memory independence (Req 2.4)
# ---------------------------------------------------------------------------


class TestMemoryIndependence:
    """Modifying the extracted array must NOT affect the source DataFrame."""

    def test_modification_does_not_affect_source_dataframe(self) -> None:
        """Writing to the extracted array must leave df unchanged."""
        original_value = 42.0
        df = pd.DataFrame({"close": [original_value, 2.0, 3.0]})
        result = DataFrameAdapter.extract(df, "close")

        # Overwrite the first element.
        result[0] = 999.0

        # Source DataFrame must be unaffected.
        assert float(df["close"].iloc[0]) == original_value

    def test_extracted_array_is_own_data(self) -> None:
        """The returned array must own its data (not be a view of df internals)."""
        df = pd.DataFrame({"high": [1.0, 2.0, 3.0]})
        result = DataFrameAdapter.extract(df, "high")
        assert result.base is None or result.flags["OWNDATA"] is True

    def test_second_extraction_is_independent_copy(self) -> None:
        """Two successive extractions must produce independent arrays."""
        df = pd.DataFrame({"low": [10.0, 20.0, 30.0]})
        arr_a = DataFrameAdapter.extract(df, "low")
        arr_b = DataFrameAdapter.extract(df, "low")

        arr_a[0] = 999.0

        # arr_b must not be affected by the mutation of arr_a.
        assert arr_b[0] == pytest.approx(10.0, abs=1e-10)


# ---------------------------------------------------------------------------
# NaN preservation (Req 2.5)
# ---------------------------------------------------------------------------


class TestNaNPreservation:
    """NaN values in the column must appear at the same positions in the output."""

    def test_single_nan_preserved(self) -> None:
        """A single NaN in the column appears at the same index in the output."""
        df = pd.DataFrame({"close": [1.0, np.nan, 3.0]})
        result = DataFrameAdapter.extract(df, "close")
        assert np.isnan(result[1])
        assert not np.isnan(result[0])
        assert not np.isnan(result[2])

    def test_all_nan_column_preserved(self) -> None:
        """A fully-NaN column must produce a fully-NaN output array."""
        df = pd.DataFrame({"close": [np.nan, np.nan, np.nan]})
        result = DataFrameAdapter.extract(df, "close")
        assert np.all(np.isnan(result))

    def test_nan_at_first_position(self) -> None:
        """NaN at index 0 must appear at index 0 in the output."""
        df = pd.DataFrame({"open": [np.nan, 2.0, 3.0, 4.0]})
        result = DataFrameAdapter.extract(df, "open")
        assert np.isnan(result[0])
        assert not np.isnan(result[1])

    def test_nan_at_last_position(self) -> None:
        """NaN at the last index must appear at the last position in the output."""
        df = pd.DataFrame({"volume": [100.0, 200.0, np.nan]})
        result = DataFrameAdapter.extract(df, "volume")
        assert not np.isnan(result[0])
        assert np.isnan(result[2])

    def test_mixed_nan_and_values_preserved(self) -> None:
        """NaN and valid values are preserved at their exact positions."""
        values = [1.0, np.nan, 3.0, np.nan, 5.0]
        df = pd.DataFrame({"price": values})
        result = DataFrameAdapter.extract(df, "price")

        assert not np.isnan(result[0])
        assert np.isnan(result[1])
        assert not np.isnan(result[2])
        assert np.isnan(result[3])
        assert not np.isnan(result[4])

    def test_nan_count_matches(self) -> None:
        """The count of NaN values must be identical before and after extraction."""
        data = [np.nan, 1.0, np.nan, 2.0, np.nan]
        df = pd.DataFrame({"x": data})
        result = DataFrameAdapter.extract(df, "x")
        assert np.sum(np.isnan(result)) == 3


# ---------------------------------------------------------------------------
# Missing column raises KeyError with informative message (Req 2.3)
# ---------------------------------------------------------------------------


class TestMissingColumnRaisesKeyError:
    """extract() must raise KeyError when the column does not exist."""

    def test_missing_column_raises_key_error(self) -> None:
        """A completely absent column name must raise KeyError."""
        df = pd.DataFrame({"close": [1.0, 2.0]})
        with pytest.raises(KeyError):
            DataFrameAdapter.extract(df, "nonexistent")

    def test_key_error_message_contains_requested_column(self) -> None:
        """The KeyError message must name the missing column."""
        df = pd.DataFrame({"open": [1.0], "close": [2.0]})
        with pytest.raises(KeyError, match="missing_col"):
            DataFrameAdapter.extract(df, "missing_col")

    def test_key_error_message_lists_available_columns(self) -> None:
        """The error message must list the columns that ARE available."""
        df = pd.DataFrame({"open": [1.0], "high": [2.0], "close": [3.0]})
        with pytest.raises(KeyError) as exc_info:
            DataFrameAdapter.extract(df, "volume")
        msg = str(exc_info.value)
        # At least one of the available column names must appear in the message.
        assert "open" in msg or "high" in msg or "close" in msg

    def test_key_error_message_contains_all_available_columns(self) -> None:
        """All available column names must be listed in the error message."""
        df = pd.DataFrame({"alpha": [1.0], "beta": [2.0], "gamma": [3.0]})
        with pytest.raises(KeyError) as exc_info:
            DataFrameAdapter.extract(df, "delta")
        msg = str(exc_info.value)
        assert "alpha" in msg
        assert "beta" in msg
        assert "gamma" in msg

    def test_case_sensitive_column_lookup(self) -> None:
        """Column lookup is case-sensitive: 'Close' != 'close'."""
        df = pd.DataFrame({"close": [1.0, 2.0]})
        with pytest.raises(KeyError):
            DataFrameAdapter.extract(df, "Close")

    def test_empty_string_column_not_found(self) -> None:
        """Requesting an empty-string column name on a non-empty DataFrame raises."""
        df = pd.DataFrame({"close": [1.0]})
        with pytest.raises(KeyError):
            DataFrameAdapter.extract(df, "")

    def test_raises_key_error_not_any_other_exception(self) -> None:
        """Only KeyError — not ValueError or AttributeError — must be raised."""
        df = pd.DataFrame({"open": [1.0]})
        with pytest.raises(KeyError):
            DataFrameAdapter.extract(df, "close")


# ---------------------------------------------------------------------------
# Non-numeric column raises TypeError exclusively (Req 2.6)
# ---------------------------------------------------------------------------


class TestNonNumericColumnRaisesTypeError:
    """extract() must raise TypeError (not ValueError or anything else) for
    columns that cannot be coerced to float64."""

    def test_string_column_raises_type_error(self) -> None:
        """A string-dtype column must raise TypeError."""
        df = pd.DataFrame({"label": ["a", "b", "c"]})
        with pytest.raises(TypeError):
            DataFrameAdapter.extract(df, "label")

    def test_type_error_message_contains_column_name(self) -> None:
        """The TypeError message must name the offending column."""
        df = pd.DataFrame({"ticker": ["AAPL", "MSFT", "GOOG"]})
        with pytest.raises(TypeError, match="ticker"):
            DataFrameAdapter.extract(df, "ticker")

    def test_type_error_message_contains_actual_dtype(self) -> None:
        """The TypeError message must include the column's actual dtype."""
        df = pd.DataFrame({"name": pd.array(["x", "y", "z"], dtype="object")})
        with pytest.raises(TypeError, match="object"):
            DataFrameAdapter.extract(df, "name")

    def test_only_type_error_escapes_not_value_error(self) -> None:
        """ValueError from internal coercion must be translated to TypeError."""
        df = pd.DataFrame({"label": ["x", "y", "z"]})
        try:
            DataFrameAdapter.extract(df, "label")
        except TypeError:
            pass  # Expected
        except ValueError as exc:
            pytest.fail(
                f"ValueError escaped from DataFrameAdapter.extract() — it must be translated to TypeError. Got: {exc}"
            )

    def test_boolean_column_coerced_successfully_to_float64(self) -> None:
        """Boolean columns ARE numeric-compatible: True→1.0, False→0.0."""
        df = pd.DataFrame({"flag": [True, False, True]})
        # NumPy/pandas can cast bool to float64 without error.
        result = DataFrameAdapter.extract(df, "flag")
        assert result.dtype == np.float64
        np.testing.assert_array_equal(result, np.array([1.0, 0.0, 1.0]))


# ---------------------------------------------------------------------------
# Empty DataFrame (Req 2.1 — output length equals len(df))
# ---------------------------------------------------------------------------


class TestEmptyDataFrame:
    """Extraction from a DataFrame with zero rows must return a zero-length array."""

    def test_empty_dataframe_returns_empty_array(self) -> None:
        """An empty DataFrame produces an empty float64 output array."""
        df = pd.DataFrame({"close": pd.array([], dtype="float64")})
        result = DataFrameAdapter.extract(df, "close")
        assert len(result) == 0
        assert result.dtype == np.float64

    def test_empty_dataframe_output_is_ndarray(self) -> None:
        """Empty output must still be an np.ndarray instance."""
        df = pd.DataFrame({"volume": pd.array([], dtype="float64")})
        result = DataFrameAdapter.extract(df, "volume")
        assert isinstance(result, np.ndarray)

    def test_empty_dataframe_output_is_1d(self) -> None:
        """Empty output must be 1-D."""
        df = pd.DataFrame({"open": pd.array([], dtype="float64")})
        result = DataFrameAdapter.extract(df, "open")
        assert result.ndim == 1

    def test_empty_dataframe_missing_column_still_raises_key_error(self) -> None:
        """KeyError must be raised even when the DataFrame has zero rows."""
        df = pd.DataFrame({"close": pd.array([], dtype="float64")})
        with pytest.raises(KeyError):
            DataFrameAdapter.extract(df, "nonexistent")


# ---------------------------------------------------------------------------
# Single-row DataFrame (Req 2.1 — output length equals len(df))
# ---------------------------------------------------------------------------


class TestSingleRowDataFrame:
    """Extraction from a single-row DataFrame must produce a length-1 array."""

    def test_single_row_returns_length_one_array(self) -> None:
        """Single-row DataFrame must produce a 1-element output array."""
        df = pd.DataFrame({"close": [99.5]})
        result = DataFrameAdapter.extract(df, "close")
        assert len(result) == 1

    def test_single_row_value_is_correct(self) -> None:
        """The single extracted value must match the source."""
        df = pd.DataFrame({"open": [123.456]})
        result = DataFrameAdapter.extract(df, "open")
        assert result[0] == pytest.approx(123.456, abs=1e-10)

    def test_single_row_dtype_is_float64(self) -> None:
        df = pd.DataFrame({"high": [50.0]})
        result = DataFrameAdapter.extract(df, "high")
        assert result.dtype == np.float64

    def test_single_row_is_c_contiguous(self) -> None:
        df = pd.DataFrame({"low": [25.0]})
        result = DataFrameAdapter.extract(df, "low")
        assert result.flags["C_CONTIGUOUS"] is True

    def test_single_row_nan_preserved(self) -> None:
        """A single NaN row must produce a length-1 NaN array."""
        df = pd.DataFrame({"close": [np.nan]})
        result = DataFrameAdapter.extract(df, "close")
        assert len(result) == 1
        assert np.isnan(result[0])

    def test_single_row_memory_independence(self) -> None:
        """Mutating the single-element output must not affect the source."""
        df = pd.DataFrame({"price": [77.0]})
        result = DataFrameAdapter.extract(df, "price")
        result[0] = 0.0
        assert float(df["price"].iloc[0]) == pytest.approx(77.0, abs=1e-10)
