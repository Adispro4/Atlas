"""Unit tests for src/indicators/custom.py.

Covers Task 13.2:
  - ``IndicatorProtocol``: structural protocol, ``@runtime_checkable``
    isinstance checks, conforming and non-conforming callable detection.
  - ``validate_custom_indicator()``: all five runtime contracts verified
    independently via carefully crafted callables.

Contract matrix tested
-----------------------
Contract 1 — Invocability:     fn raising during execution → TypeError
Contract 2 — Return type:      returning non-ndarray (list, int, None) → TypeError
Contract 3 — Return dtype:     returning wrong dtype (int32, float32) → TypeError
Contract 4 — Return length:    returning shorter/longer array → TypeError
Contract 5 — Non-mutation:     mutating the input array → TypeError

Each failure path is isolated in its own test so the exact violation is
unambiguous when a test fails.

Requirement trace: Req 14.1, Req 14.2, Req 14.3, Req 14.4, Req 14.5
Task trace: Task 13.2
"""

from __future__ import annotations

import numpy as np
import pytest

from src.indicators.custom import IndicatorProtocol, validate_custom_indicator


# ---------------------------------------------------------------------------
# Helpers — canonical conforming and non-conforming callables
# ---------------------------------------------------------------------------


def _valid_indicator(data: np.ndarray, **kwargs: object) -> np.ndarray:
    """Fully conforming indicator: returns all-NaN float64 array, no mutation."""
    return np.full_like(data, np.nan, dtype=np.float64)


def _identity_indicator(data: np.ndarray, **kwargs: object) -> np.ndarray:
    """Conforming indicator: returns a copy of input (float64, same length)."""
    return data.copy()


def _all_zeros_indicator(data: np.ndarray, **kwargs: object) -> np.ndarray:
    """Conforming indicator: returns a zero float64 array of same length."""
    return np.zeros_like(data, dtype=np.float64)


# ---------------------------------------------------------------------------
# IndicatorProtocol — structural subtyping and isinstance checks
# ---------------------------------------------------------------------------


class TestIndicatorProtocol:
    """Tests for IndicatorProtocol: runtime_checkable isinstance behaviour
    and structural matching semantics."""

    def test_valid_function_is_instance(self) -> None:
        """A conforming function must pass isinstance check at runtime."""
        # @runtime_checkable only checks for __call__, not signature.
        # Any callable satisfies the Protocol's isinstance check.
        assert isinstance(_valid_indicator, IndicatorProtocol)

    def test_lambda_is_instance(self) -> None:
        """A lambda (callable) must satisfy isinstance(fn, IndicatorProtocol)."""
        fn = lambda d: np.full_like(d, np.nan, dtype=np.float64)  # noqa: E731
        assert isinstance(fn, IndicatorProtocol)

    def test_non_callable_is_not_instance(self) -> None:
        """A plain integer (not callable) must NOT satisfy the protocol."""
        assert not isinstance(42, IndicatorProtocol)

    def test_string_is_not_instance(self) -> None:
        """A string (not callable) must NOT satisfy the protocol."""
        assert not isinstance("indicator", IndicatorProtocol)

    def test_none_is_not_instance(self) -> None:
        """None must NOT satisfy the protocol."""
        assert not isinstance(None, IndicatorProtocol)

    def test_callable_class_instance_is_protocol_instance(self) -> None:
        """An instance of a class implementing __call__ satisfies the protocol."""

        class MyIndicator:
            def __call__(self, data: np.ndarray, **kwargs: object) -> np.ndarray:
                return np.full_like(data, np.nan, dtype=np.float64)

        obj = MyIndicator()
        assert isinstance(obj, IndicatorProtocol)

    def test_protocol_is_runtime_checkable(self) -> None:
        """IndicatorProtocol must be decorated with @runtime_checkable."""
        # If @runtime_checkable is missing, isinstance(x, IndicatorProtocol)
        # raises TypeError.  A successful isinstance call confirms the decorator.
        try:
            isinstance(_valid_indicator, IndicatorProtocol)
        except TypeError as exc:
            pytest.fail(f"IndicatorProtocol is not @runtime_checkable: {exc}")


# ---------------------------------------------------------------------------
# validate_custom_indicator — Contract 1: invocability
# ---------------------------------------------------------------------------


class TestValidateContract1Invocability:
    """validate_custom_indicator must wrap any exception from fn in TypeError."""

    def test_valid_indicator_passes_silently(self) -> None:
        """A fully conforming indicator must return without raising."""
        validate_custom_indicator(_valid_indicator)  # must not raise

    def test_indicator_that_raises_wraps_in_type_error(self) -> None:
        """Any exception raised by fn during execution becomes TypeError."""

        def _raises_runtime_error(data: np.ndarray, **kwargs: object) -> np.ndarray:
            msg = "internal computation error"
            raise RuntimeError(msg)

        with pytest.raises(TypeError, match="RuntimeError"):
            validate_custom_indicator(_raises_runtime_error)

    def test_indicator_that_raises_value_error_wraps_in_type_error(self) -> None:
        """ValueError from fn must be wrapped in TypeError, not propagated."""

        def _raises_value_error(data: np.ndarray, **kwargs: object) -> np.ndarray:
            msg = "bad value"
            raise ValueError(msg)

        with pytest.raises(TypeError):
            validate_custom_indicator(_raises_value_error)

    def test_type_error_from_fn_is_also_wrapped(self) -> None:
        """TypeError from fn must also be wrapped — not accidentally caught by the
        outer contract check and re-raised as a different message."""

        def _raises_type_error(data: np.ndarray, **kwargs: object) -> np.ndarray:
            msg = "internal type issue"
            raise TypeError(msg)

        # The outer TypeError must still be raised (wrapped TypeError is fine).
        with pytest.raises(TypeError):
            validate_custom_indicator(_raises_type_error)

    def test_chained_exception_preserves_original(self) -> None:
        """The wrapped TypeError must chain to the original exception via __cause__."""
        original_message = "original failure"

        def _raises_with_message(data: np.ndarray, **kwargs: object) -> np.ndarray:
            raise ValueError(original_message)

        with pytest.raises(TypeError) as exc_info:
            validate_custom_indicator(_raises_with_message)

        # The original exception must appear in the chain.
        assert exc_info.value.__cause__ is not None
        assert isinstance(exc_info.value.__cause__, ValueError)

    def test_non_callable_raises_type_error(self) -> None:
        """Passing a non-callable (e.g., an integer) must raise TypeError."""
        with pytest.raises(TypeError):
            validate_custom_indicator(42)  # type: ignore[arg-type]

    def test_none_raises_type_error(self) -> None:
        """Passing None must raise TypeError."""
        with pytest.raises(TypeError):
            validate_custom_indicator(None)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# validate_custom_indicator — Contract 2: return type
# ---------------------------------------------------------------------------


class TestValidateContract2ReturnType:
    """fn must return np.ndarray; any other type raises TypeError."""

    def test_returns_list_raises_type_error(self) -> None:
        """Returning a Python list must raise TypeError."""

        def _returns_list(data: np.ndarray, **kwargs: object) -> list[float]:  # type: ignore[return]
            return [0.0] * len(data)

        with pytest.raises(TypeError, match="np.ndarray"):
            validate_custom_indicator(_returns_list)

    def test_returns_none_raises_type_error(self) -> None:
        """Returning None must raise TypeError."""

        def _returns_none(data: np.ndarray, **kwargs: object) -> None:  # type: ignore[return]
            return None  # type: ignore[return-value]

        with pytest.raises(TypeError, match="np.ndarray"):
            validate_custom_indicator(_returns_none)

    def test_returns_int_raises_type_error(self) -> None:
        """Returning a plain int must raise TypeError."""

        def _returns_int(data: np.ndarray, **kwargs: object) -> int:  # type: ignore[return]
            return 42  # type: ignore[return-value]

        with pytest.raises(TypeError, match="np.ndarray"):
            validate_custom_indicator(_returns_int)

    def test_returns_tuple_raises_type_error(self) -> None:
        """Returning a tuple of arrays must raise TypeError (not ndarray)."""

        def _returns_tuple(data: np.ndarray, **kwargs: object) -> tuple[np.ndarray, np.ndarray]:  # type: ignore[return]
            out = np.full_like(data, np.nan, dtype=np.float64)
            return (out, out)  # type: ignore[return-value]

        with pytest.raises(TypeError, match="np.ndarray"):
            validate_custom_indicator(_returns_tuple)

    def test_returns_pandas_series_raises_type_error(self) -> None:
        """Returning a pandas Series must raise TypeError — not ndarray."""
        import pandas as pd

        def _returns_series(data: np.ndarray, **kwargs: object) -> pd.Series:  # type: ignore[return]
            return pd.Series(data)  # type: ignore[return-value]

        with pytest.raises(TypeError, match="np.ndarray"):
            validate_custom_indicator(_returns_series)

    def test_error_message_names_actual_type(self) -> None:
        """The error message must include the name of the actual returned type."""

        def _returns_list(data: np.ndarray, **kwargs: object) -> list[float]:  # type: ignore[return]
            return list(data)

        with pytest.raises(TypeError) as exc_info:
            validate_custom_indicator(_returns_list)

        # "list" must appear in the error message.
        assert "list" in str(exc_info.value)


# ---------------------------------------------------------------------------
# validate_custom_indicator — Contract 3: return dtype
# ---------------------------------------------------------------------------


class TestValidateContract3ReturnDtype:
    """fn must return an ndarray with dtype float64; other dtypes raise TypeError."""

    def test_returns_int32_array_raises_type_error(self) -> None:
        """Returning an int32 ndarray must raise TypeError."""

        def _returns_int32(data: np.ndarray, **kwargs: object) -> np.ndarray:
            return np.zeros(len(data), dtype=np.int32)

        with pytest.raises(TypeError, match="float64"):
            validate_custom_indicator(_returns_int32)

    def test_returns_float32_array_raises_type_error(self) -> None:
        """Returning a float32 ndarray must raise TypeError (not float64)."""

        def _returns_float32(data: np.ndarray, **kwargs: object) -> np.ndarray:
            return np.full_like(data, np.nan, dtype=np.float32)

        with pytest.raises(TypeError, match="float64"):
            validate_custom_indicator(_returns_float32)

    def test_returns_bool_array_raises_type_error(self) -> None:
        """Returning a boolean ndarray must raise TypeError."""

        def _returns_bool(data: np.ndarray, **kwargs: object) -> np.ndarray:
            return np.ones(len(data), dtype=bool)

        with pytest.raises(TypeError, match="float64"):
            validate_custom_indicator(_returns_bool)

    def test_returns_complex128_array_raises_type_error(self) -> None:
        """Returning a complex128 ndarray must raise TypeError."""

        def _returns_complex(data: np.ndarray, **kwargs: object) -> np.ndarray:
            return np.zeros(len(data), dtype=np.complex128)

        with pytest.raises(TypeError, match="float64"):
            validate_custom_indicator(_returns_complex)

    def test_returns_float64_array_passes(self) -> None:
        """Returning a correct float64 ndarray must not raise."""
        validate_custom_indicator(_valid_indicator)  # all-NaN float64 → passes

    def test_error_message_names_actual_dtype(self) -> None:
        """The error message must include the name of the returned dtype."""

        def _returns_int32(data: np.ndarray, **kwargs: object) -> np.ndarray:
            return np.zeros(len(data), dtype=np.int32)

        with pytest.raises(TypeError) as exc_info:
            validate_custom_indicator(_returns_int32)

        assert "int32" in str(exc_info.value)


# ---------------------------------------------------------------------------
# validate_custom_indicator — Contract 4: return length
# ---------------------------------------------------------------------------


class TestValidateContract4ReturnLength:
    """fn must return an array of the same length as the 100-element probe."""

    def test_returns_shorter_array_raises_type_error(self) -> None:
        """Returning an array shorter than the probe must raise TypeError."""

        def _returns_shorter(data: np.ndarray, **kwargs: object) -> np.ndarray:
            # Return only the first 50 elements.
            return np.full(50, np.nan, dtype=np.float64)

        with pytest.raises(TypeError, match="length"):
            validate_custom_indicator(_returns_shorter)

    def test_returns_longer_array_raises_type_error(self) -> None:
        """Returning an array longer than the probe must raise TypeError."""

        def _returns_longer(data: np.ndarray, **kwargs: object) -> np.ndarray:
            # Return 101 elements when probe has 100.
            return np.full(101, np.nan, dtype=np.float64)

        with pytest.raises(TypeError, match="length"):
            validate_custom_indicator(_returns_longer)

    def test_returns_empty_array_raises_type_error(self) -> None:
        """Returning a zero-length array must raise TypeError."""

        def _returns_empty(data: np.ndarray, **kwargs: object) -> np.ndarray:
            return np.empty(0, dtype=np.float64)

        with pytest.raises(TypeError, match="length"):
            validate_custom_indicator(_returns_empty)

    def test_returns_correct_length_passes(self) -> None:
        """Returning exactly 100 elements (probe length) must not raise."""
        validate_custom_indicator(_identity_indicator)

    def test_error_message_contains_expected_and_actual_lengths(self) -> None:
        """The error message must include both the expected and actual lengths."""

        def _returns_shorter(data: np.ndarray, **kwargs: object) -> np.ndarray:
            return np.full(10, np.nan, dtype=np.float64)

        with pytest.raises(TypeError) as exc_info:
            validate_custom_indicator(_returns_shorter)

        msg = str(exc_info.value)
        # Expected length (100) must appear.
        assert "100" in msg
        # Actual length (10) must appear.
        assert "10" in msg


# ---------------------------------------------------------------------------
# validate_custom_indicator — Contract 5: input non-mutation
# ---------------------------------------------------------------------------


class TestValidateContract5NonMutation:
    """fn must not mutate the input array; violations raise TypeError."""

    def test_indicator_that_mutates_input_raises_type_error(self) -> None:
        """Writing to the input array must raise TypeError."""

        def _mutates_input(data: np.ndarray, **kwargs: object) -> np.ndarray:
            data[0] = 0.0  # in-place mutation
            return np.full_like(data, np.nan, dtype=np.float64)

        with pytest.raises(TypeError, match="mutated"):
            validate_custom_indicator(_mutates_input)

    def test_indicator_that_zeros_input_raises_type_error(self) -> None:
        """Setting all input elements to zero must raise TypeError."""

        def _zeros_input(data: np.ndarray, **kwargs: object) -> np.ndarray:
            data[:] = 0.0  # zero out the entire input
            return np.full_like(data, np.nan, dtype=np.float64)

        with pytest.raises(TypeError, match="mutated"):
            validate_custom_indicator(_zeros_input)

    def test_indicator_using_copy_passes(self) -> None:
        """Indicator that works on a copy must pass the non-mutation check."""

        def _uses_copy(data: np.ndarray, **kwargs: object) -> np.ndarray:
            working_copy = data.copy()
            working_copy[0] = 999.0  # mutates the copy, not the original
            return np.full_like(data, np.nan, dtype=np.float64)

        validate_custom_indicator(_uses_copy)  # must not raise

    def test_indicator_that_sorts_in_place_raises_type_error(self) -> None:
        """In-place sorting of the input array must raise TypeError."""

        def _sorts_input(data: np.ndarray, **kwargs: object) -> np.ndarray:
            data.sort()  # sort() modifies in place
            return np.full_like(data, np.nan, dtype=np.float64)

        with pytest.raises(TypeError, match="mutated"):
            validate_custom_indicator(_sorts_input)

    def test_error_message_mentions_mutation(self) -> None:
        """The TypeError message for mutation must clearly describe the issue."""

        def _mutates(data: np.ndarray, **kwargs: object) -> np.ndarray:
            data[0] = -1.0
            return np.full_like(data, np.nan, dtype=np.float64)

        with pytest.raises(TypeError) as exc_info:
            validate_custom_indicator(_mutates)

        msg = str(exc_info.value).lower()
        assert "mut" in msg  # "mutated" or "mutation"


# ---------------------------------------------------------------------------
# validate_custom_indicator — determinism of probe
# ---------------------------------------------------------------------------


class TestValidateProbeDeterminism:
    """The probe array is identical across calls (fixed seed = 0xDEAD_BEEF)."""

    def test_probe_is_deterministic_across_two_calls(self) -> None:
        """Two independent calls must probe with the same byte-identical array."""
        captured_inputs: list[np.ndarray] = []

        def _capture_input(data: np.ndarray, **kwargs: object) -> np.ndarray:
            captured_inputs.append(data.copy())  # snapshot probe without mutating
            return np.full_like(data, np.nan, dtype=np.float64)

        validate_custom_indicator(_capture_input)
        validate_custom_indicator(_capture_input)

        assert len(captured_inputs) == 2
        assert np.array_equal(captured_inputs[0], captured_inputs[1])

    def test_probe_has_correct_length(self) -> None:
        """The probe must have exactly 100 elements."""
        captured_length: list[int] = []

        def _capture_length(data: np.ndarray, **kwargs: object) -> np.ndarray:
            captured_length.append(len(data))
            return np.full_like(data, np.nan, dtype=np.float64)

        validate_custom_indicator(_capture_length)
        assert captured_length[0] == 100

    def test_probe_dtype_is_float64(self) -> None:
        """The probe passed to fn must have dtype float64."""
        captured_dtype: list[np.dtype] = []

        def _capture_dtype(data: np.ndarray, **kwargs: object) -> np.ndarray:
            captured_dtype.append(data.dtype)
            return np.full_like(data, np.nan, dtype=np.float64)

        validate_custom_indicator(_capture_dtype)
        assert captured_dtype[0] == np.float64

    def test_probe_values_are_finite_and_in_unit_interval(self) -> None:
        """All probe values must be finite floats in (0.0, 1.0) — no NaN/Inf."""
        captured_probe: list[np.ndarray] = []

        def _capture(data: np.ndarray, **kwargs: object) -> np.ndarray:
            captured_probe.append(data.copy())
            return np.full_like(data, np.nan, dtype=np.float64)

        validate_custom_indicator(_capture)
        probe = captured_probe[0]
        assert np.all(np.isfinite(probe)), "Probe contains non-finite values"
        assert np.all(probe > 0.0), "Probe values must be > 0.0"
        assert np.all(probe < 1.0), "Probe values must be < 1.0"


# ---------------------------------------------------------------------------
# validate_custom_indicator — callable class integration
# ---------------------------------------------------------------------------


class TestValidateCallableClass:
    """validate_custom_indicator must accept callable class instances."""

    def test_conforming_callable_class_passes(self) -> None:
        """A callable class returning the correct output must pass validation."""

        class GoodIndicator:
            def __call__(self, data: np.ndarray, **kwargs: object) -> np.ndarray:
                return np.full_like(data, np.nan, dtype=np.float64)

        validate_custom_indicator(GoodIndicator())  # must not raise

    def test_callable_class_returning_wrong_dtype_raises_type_error(self) -> None:
        """A callable class returning wrong dtype must raise TypeError."""

        class BadDtypeIndicator:
            def __call__(self, data: np.ndarray, **kwargs: object) -> np.ndarray:
                return np.zeros(len(data), dtype=np.int32)

        with pytest.raises(TypeError):
            validate_custom_indicator(BadDtypeIndicator())

    def test_callable_class_mutating_input_raises_type_error(self) -> None:
        """A callable class that mutates the input must raise TypeError."""

        class MutatingIndicator:
            def __call__(self, data: np.ndarray, **kwargs: object) -> np.ndarray:
                data[0] = -999.0
                return np.full_like(data, np.nan, dtype=np.float64)

        with pytest.raises(TypeError, match="mutated"):
            validate_custom_indicator(MutatingIndicator())

    def test_callable_class_raising_passes_contract_1_check(self) -> None:
        """A callable class that raises internally triggers contract-1 TypeError."""

        class RaisingIndicator:
            def __call__(self, data: np.ndarray, **kwargs: object) -> np.ndarray:
                msg = "internal failure"
                raise RuntimeError(msg)

        with pytest.raises(TypeError):
            validate_custom_indicator(RaisingIndicator())


# ---------------------------------------------------------------------------
# validate_custom_indicator — full conforming indicator smoke tests
# ---------------------------------------------------------------------------


class TestConformingIndicatorSmoke:
    """A range of well-formed indicators must all pass validation silently."""

    def test_all_nan_output_passes(self) -> None:
        """All-NaN float64 output (pure warmup) must pass all contracts."""
        validate_custom_indicator(lambda d: np.full_like(d, np.nan, dtype=np.float64))

    def test_all_zeros_output_passes(self) -> None:
        """All-zeros float64 output must pass all contracts."""
        validate_custom_indicator(_all_zeros_indicator)

    def test_identity_output_passes(self) -> None:
        """Returning a copy of the input must pass all contracts."""
        validate_custom_indicator(_identity_indicator)

    def test_sma_like_output_passes(self) -> None:
        """An indicator that computes a simple rolling mean must pass."""

        def _simple_sma(data: np.ndarray, **kwargs: object) -> np.ndarray:
            period = 5
            out = np.full_like(data, np.nan, dtype=np.float64)
            if len(data) >= period:
                cs = np.cumsum(data)
                out[period - 1] = cs[period - 1] / period
                if period < len(data):
                    out[period:] = (cs[period:] - cs[: len(data) - period]) / period
            return out

        validate_custom_indicator(_simple_sma)

    def test_returns_none_for_all_inputs_raises_contract_2(self) -> None:
        """Verify that the None-returning indicator hits the right contract check."""
        with pytest.raises(TypeError, match="np.ndarray"):
            validate_custom_indicator(lambda _d: None)  # type: ignore[return-value, arg-type]
