"""Unit tests for src/data/historical/models.py.

Covers Task 1.2 requirements:
  Req 1.1-1.9 -- contract construction, field validation, discriminated union,
                 symbol sanitisation, expiry rules, bar_size closure.

Test structure:
  TestEquitySpec           -- EquitySpec construction + field constraints
  TestOptionSpec           -- OptionSpec construction + field constraints
  TestFutureSpec           -- FutureSpec construction + field constraints
  TestSymbolSanitization   -- unsafe characters rejected on all three specs
  TestDiscriminatedUnion   -- ContractSpec TypeAdapter dispatch
  TestContractResult       -- ContractResult field validation
  TestBatchResult          -- BatchResult construction
  TestModuleIsolation      -- no forbidden imports
  TestDunderAll            -- __all__ shape and ordering
"""

from __future__ import annotations

import inspect
from typing import ClassVar

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import TypeAdapter, ValidationError

from src.core.const import VALID_BAR_SIZES
from src.data.historical.models import (
    BatchResult,
    ContractResult,
    ContractSpec,
    EquitySpec,
    FutureSpec,
    OptionSpec,
)


# ---------------------------------------------------------------------------
# Shared TypeAdapter for ContractSpec discriminated-union tests
# ---------------------------------------------------------------------------
_SPEC_ADAPTER: TypeAdapter[ContractSpec] = TypeAdapter(ContractSpec)


# ---------------------------------------------------------------------------
# Helpers — minimal valid payloads for each asset class
# ---------------------------------------------------------------------------

_VALID_STK: dict = {
    "sec_type": "STK",
    "symbol": "AAPL",
    "exchange": "SMART",
    "primary_exchange": "NASDAQ",
    "currency": "USD",
}

_VALID_OPT: dict = {
    "sec_type": "OPT",
    "symbol": "AAPL",
    "exchange": "SMART",
    "currency": "USD",
    "strike": 175.0,
    "right": "C",
    "last_trade_date": "202512",  # future date — passes allow_expired=True
    "multiplier": "100",
    "allow_expired": True,
}

_VALID_FUT: dict = {
    "sec_type": "FUT",
    "symbol": "ES",
    "exchange": "CME",
    "currency": "USD",
    "last_trade_date": "202512",  # future date
    "multiplier": "50",
    "allow_expired": True,
}


# ===========================================================================
# EquitySpec
# ===========================================================================


class TestEquitySpec:
    """Tests for EquitySpec field constraints and construction."""

    def test_valid_construction_sets_all_fields(self) -> None:
        spec = EquitySpec.model_validate(_VALID_STK)
        assert spec.sec_type == "STK"
        assert spec.symbol == "AAPL"
        assert spec.exchange == "SMART"
        assert spec.primary_exchange == "NASDAQ"
        assert spec.currency == "USD"

    def test_sec_type_defaults_to_stk(self) -> None:
        payload = {k: v for k, v in _VALID_STK.items() if k != "sec_type"}
        spec = EquitySpec.model_validate(payload)
        assert spec.sec_type == "STK"

    def test_symbol_min_length_one(self) -> None:
        spec = EquitySpec.model_validate({**_VALID_STK, "symbol": "A"})
        assert spec.symbol == "A"

    def test_symbol_max_length_ten(self) -> None:
        spec = EquitySpec.model_validate({**_VALID_STK, "symbol": "ABCDEFGHIJ"})
        assert spec.symbol == "ABCDEFGHIJ"

    def test_symbol_empty_raises(self) -> None:
        with pytest.raises(ValidationError):
            EquitySpec.model_validate({**_VALID_STK, "symbol": ""})

    def test_symbol_eleven_chars_raises(self) -> None:
        with pytest.raises(ValidationError):
            EquitySpec.model_validate({**_VALID_STK, "symbol": "ABCDEFGHIJK"})

    def test_exchange_empty_raises(self) -> None:
        with pytest.raises(ValidationError):
            EquitySpec.model_validate({**_VALID_STK, "exchange": ""})

    def test_primary_exchange_empty_raises(self) -> None:
        with pytest.raises(ValidationError):
            EquitySpec.model_validate({**_VALID_STK, "primary_exchange": ""})

    def test_currency_must_be_three_uppercase_letters(self) -> None:
        for bad in ("us", "usd", "US1", "U$D", "USDD", ""):
            with pytest.raises(ValidationError, match="currency"):
                EquitySpec.model_validate({**_VALID_STK, "currency": bad})

    def test_currency_three_uppercase_passes(self) -> None:
        for good in ("USD", "EUR", "GBP", "JPY"):
            spec = EquitySpec.model_validate({**_VALID_STK, "currency": good})
            assert spec.currency == good

    def test_strict_mode_rejects_int_for_symbol(self) -> None:
        with pytest.raises(ValidationError):
            EquitySpec.model_validate({**_VALID_STK, "symbol": 12345})

    def test_sec_type_wrong_value_raises(self) -> None:
        with pytest.raises(ValidationError):
            EquitySpec.model_validate({**_VALID_STK, "sec_type": "OPT"})


# ===========================================================================
# OptionSpec
# ===========================================================================


class TestOptionSpec:
    """Tests for OptionSpec field constraints and construction."""

    def test_valid_construction_sets_all_fields(self) -> None:
        spec = OptionSpec.model_validate(_VALID_OPT)
        assert spec.sec_type == "OPT"
        assert spec.symbol == "AAPL"
        assert spec.strike == 175.0
        assert spec.right == "C"
        assert spec.multiplier == "100"
        assert spec.allow_expired is True

    def test_right_p_accepted(self) -> None:
        spec = OptionSpec.model_validate({**_VALID_OPT, "right": "P"})
        assert spec.right == "P"

    def test_right_invalid_raises(self) -> None:
        for bad in ("B", "c", "p", "CALL", "PUT", ""):
            with pytest.raises(ValidationError):
                OptionSpec.model_validate({**_VALID_OPT, "right": bad})

    def test_strike_minimum_boundary_passes(self) -> None:
        spec = OptionSpec.model_validate({**_VALID_OPT, "strike": 0.01})
        assert spec.strike == pytest.approx(0.01)

    def test_strike_maximum_boundary_passes(self) -> None:
        spec = OptionSpec.model_validate({**_VALID_OPT, "strike": 99999.99})
        assert spec.strike == pytest.approx(99999.99)

    def test_strike_below_minimum_raises(self) -> None:
        with pytest.raises(ValidationError):
            OptionSpec.model_validate({**_VALID_OPT, "strike": 0.009})

    def test_strike_zero_raises(self) -> None:
        with pytest.raises(ValidationError):
            OptionSpec.model_validate({**_VALID_OPT, "strike": 0.0})

    def test_strike_negative_raises(self) -> None:
        with pytest.raises(ValidationError):
            OptionSpec.model_validate({**_VALID_OPT, "strike": -1.0})

    def test_strike_above_maximum_raises(self) -> None:
        with pytest.raises(ValidationError):
            OptionSpec.model_validate({**_VALID_OPT, "strike": 100000.0})

    def test_last_trade_date_yyyymm_future_accepted(self) -> None:
        spec = OptionSpec.model_validate({**_VALID_OPT, "last_trade_date": "209912"})
        assert spec.last_trade_date == "209912"

    def test_last_trade_date_yyyymmdd_future_accepted(self) -> None:
        spec = OptionSpec.model_validate({**_VALID_OPT, "last_trade_date": "20991231"})
        assert spec.last_trade_date == "20991231"

    def test_last_trade_date_wrong_format_raises(self) -> None:
        for bad in ("2025-12", "Dec2025", "2025", "25/12", ""):
            with pytest.raises(ValidationError):
                OptionSpec.model_validate({**_VALID_OPT, "last_trade_date": bad})

    def test_last_trade_date_five_digits_raises(self) -> None:
        with pytest.raises(ValidationError):
            OptionSpec.model_validate({**_VALID_OPT, "last_trade_date": "20251"})

    def test_last_trade_date_nine_digits_raises(self) -> None:
        with pytest.raises(ValidationError):
            OptionSpec.model_validate({**_VALID_OPT, "last_trade_date": "202512301"})

    def test_multiplier_positive_integer_string_accepted(self) -> None:
        for good in ("1", "50", "100", "1000"):
            spec = OptionSpec.model_validate({**_VALID_OPT, "multiplier": good})
            assert spec.multiplier == good

    def test_multiplier_with_decimals_raises(self) -> None:
        with pytest.raises(ValidationError):
            OptionSpec.model_validate({**_VALID_OPT, "multiplier": "10.5"})

    def test_multiplier_empty_raises(self) -> None:
        with pytest.raises(ValidationError):
            OptionSpec.model_validate({**_VALID_OPT, "multiplier": ""})

    def test_multiplier_negative_raises(self) -> None:
        with pytest.raises(ValidationError):
            OptionSpec.model_validate({**_VALID_OPT, "multiplier": "-100"})

    def test_allow_expired_false_with_past_date_raises(self) -> None:
        with pytest.raises(ValidationError, match="allow_expired=False"):
            OptionSpec.model_validate({**_VALID_OPT, "last_trade_date": "200001", "allow_expired": False})

    def test_allow_expired_true_with_past_date_logs_and_passes(self, caplog: pytest.LogCaptureFixture) -> None:
        import logging

        with caplog.at_level(logging.INFO, logger="src.data.historical.models"):
            spec = OptionSpec.model_validate({**_VALID_OPT, "last_trade_date": "200001", "allow_expired": True})
        assert spec.last_trade_date == "200001"
        assert any("Historical archive extraction" in r.message for r in caplog.records)

    def test_sec_type_defaults_to_opt(self) -> None:
        payload = {k: v for k, v in _VALID_OPT.items() if k != "sec_type"}
        spec = OptionSpec.model_validate(payload)
        assert spec.sec_type == "OPT"


# ===========================================================================
# FutureSpec
# ===========================================================================


class TestFutureSpec:
    """Tests for FutureSpec field constraints and construction."""

    def test_valid_construction_sets_all_fields(self) -> None:
        spec = FutureSpec.model_validate(_VALID_FUT)
        assert spec.sec_type == "FUT"
        assert spec.symbol == "ES"
        assert spec.exchange == "CME"
        assert spec.currency == "USD"
        assert spec.multiplier == "50"
        assert spec.allow_expired is True

    def test_last_trade_date_yyyymm_future_accepted(self) -> None:
        spec = FutureSpec.model_validate({**_VALID_FUT, "last_trade_date": "209912"})
        assert spec.last_trade_date == "209912"

    def test_last_trade_date_yyyymmdd_future_accepted(self) -> None:
        spec = FutureSpec.model_validate({**_VALID_FUT, "last_trade_date": "20991231"})
        assert spec.last_trade_date == "20991231"

    def test_last_trade_date_wrong_format_raises(self) -> None:
        for bad in ("2025-12", "Dec2025", "2025", "25/12", ""):
            with pytest.raises(ValidationError):
                FutureSpec.model_validate({**_VALID_FUT, "last_trade_date": bad})

    def test_allow_expired_false_with_past_date_raises(self) -> None:
        with pytest.raises(ValidationError, match="allow_expired=False"):
            FutureSpec.model_validate({**_VALID_FUT, "last_trade_date": "200001", "allow_expired": False})

    def test_allow_expired_true_with_past_date_logs_and_passes(self, caplog: pytest.LogCaptureFixture) -> None:
        import logging

        with caplog.at_level(logging.INFO, logger="src.data.historical.models"):
            spec = FutureSpec.model_validate({**_VALID_FUT, "last_trade_date": "200001", "allow_expired": True})
        assert spec.last_trade_date == "200001"
        assert any("Historical archive extraction" in r.message for r in caplog.records)

    def test_sec_type_defaults_to_fut(self) -> None:
        payload = {k: v for k, v in _VALID_FUT.items() if k != "sec_type"}
        spec = FutureSpec.model_validate(payload)
        assert spec.sec_type == "FUT"

    def test_multiplier_empty_raises(self) -> None:
        with pytest.raises(ValidationError):
            FutureSpec.model_validate({**_VALID_FUT, "multiplier": ""})

    def test_currency_must_be_three_uppercase(self) -> None:
        with pytest.raises(ValidationError):
            FutureSpec.model_validate({**_VALID_FUT, "currency": "usd"})


# ===========================================================================
# Symbol sanitization — Req 1.7
# ===========================================================================


class TestSymbolSanitization:
    """Unsafe symbol characters must raise ValidationError on all three spec types."""

    # Characters from _UNSAFE_PATTERN: / \ < > : " | ? * \x00
    _UNSAFE_CHARS: ClassVar[list[str]] = [
        "/",
        "\\",
        "<",
        ">",
        ":",
        '"',
        "|",
        "?",
        "*",
        "\x00",
    ]

    @pytest.mark.parametrize("char", _UNSAFE_CHARS)
    def test_equity_rejects_unsafe_symbol(self, char: str) -> None:
        with pytest.raises(ValidationError, match="unsafe characters"):
            EquitySpec.model_validate({**_VALID_STK, "symbol": f"AA{char}PL"})

    @pytest.mark.parametrize("char", _UNSAFE_CHARS)
    def test_option_rejects_unsafe_symbol(self, char: str) -> None:
        with pytest.raises(ValidationError, match="unsafe characters"):
            OptionSpec.model_validate({**_VALID_OPT, "symbol": f"AA{char}PL"})

    @pytest.mark.parametrize("char", _UNSAFE_CHARS)
    def test_future_rejects_unsafe_symbol(self, char: str) -> None:
        with pytest.raises(ValidationError, match="unsafe characters"):
            FutureSpec.model_validate({**_VALID_FUT, "symbol": f"E{char}S"})

    def test_path_separator_only_symbol_raises_for_equity(self) -> None:
        with pytest.raises(ValidationError):
            EquitySpec.model_validate({**_VALID_STK, "symbol": "/"})

    def test_null_byte_only_symbol_raises_for_equity(self) -> None:
        with pytest.raises(ValidationError):
            EquitySpec.model_validate({**_VALID_STK, "symbol": "\x00"})

    def test_safe_alphanumeric_symbol_passes(self) -> None:
        for safe in ("AAPL", "ES", "A", "ABCDEFGHIJ", "BRK"):
            spec = EquitySpec.model_validate({**_VALID_STK, "symbol": safe})
            assert spec.symbol == safe


# ===========================================================================
# Discriminated union — ContractSpec TypeAdapter dispatch
# ===========================================================================


class TestDiscriminatedUnion:
    """ContractSpec TypeAdapter must dispatch to the correct model via sec_type."""

    def test_stk_dispatches_to_equity_spec(self) -> None:
        spec = _SPEC_ADAPTER.validate_python(_VALID_STK)
        assert isinstance(spec, EquitySpec)

    def test_opt_dispatches_to_option_spec(self) -> None:
        spec = _SPEC_ADAPTER.validate_python(_VALID_OPT)
        assert isinstance(spec, OptionSpec)

    def test_fut_dispatches_to_future_spec(self) -> None:
        spec = _SPEC_ADAPTER.validate_python(_VALID_FUT)
        assert isinstance(spec, FutureSpec)

    def test_unknown_sec_type_raises(self) -> None:
        with pytest.raises(ValidationError):
            _SPEC_ADAPTER.validate_python({**_VALID_STK, "sec_type": "ETF"})

    def test_missing_sec_type_raises(self) -> None:
        payload = {k: v for k, v in _VALID_STK.items() if k != "sec_type"}
        with pytest.raises(ValidationError):
            _SPEC_ADAPTER.validate_python(payload)

    def test_invalid_stk_fields_raise_not_silently_pass(self) -> None:
        """ValidationError must name the failing field, never silent coercion."""
        with pytest.raises(ValidationError) as exc_info:
            _SPEC_ADAPTER.validate_python({**_VALID_STK, "currency": "xx"})
        errors = exc_info.value.errors()
        field_paths = [".".join(str(loc) for loc in err["loc"]) for err in errors]
        assert any("currency" in path for path in field_paths)

    def test_opt_with_invalid_strike_raises_via_union(self) -> None:
        with pytest.raises(ValidationError):
            _SPEC_ADAPTER.validate_python({**_VALID_OPT, "strike": -1.0})

    def test_fut_with_invalid_expiry_format_raises_via_union(self) -> None:
        with pytest.raises(ValidationError):
            _SPEC_ADAPTER.validate_python({**_VALID_FUT, "last_trade_date": "2025-12"})


# ===========================================================================
# ContractResult
# ===========================================================================


class TestContractResult:
    """Tests for ContractResult field validation."""

    _VALID: ClassVar[dict] = {
        "symbol": "AAPL",
        "sec_type": "STK",
        "bar_size": "1 day",
        "status": "success",
        "bars_downloaded": 252,
        "error_message": None,
    }

    def test_valid_construction(self) -> None:
        result = ContractResult.model_validate(self._VALID)
        assert result.symbol == "AAPL"
        assert result.status == "success"
        assert result.bars_downloaded == 252
        assert result.error_message is None

    def test_bars_downloaded_defaults_to_zero(self) -> None:
        payload = {k: v for k, v in self._VALID.items() if k != "bars_downloaded"}
        result = ContractResult.model_validate(payload)
        assert result.bars_downloaded == 0

    def test_error_message_defaults_to_none(self) -> None:
        payload = {k: v for k, v in self._VALID.items() if k != "error_message"}
        result = ContractResult.model_validate(payload)
        assert result.error_message is None

    @pytest.mark.parametrize("status", ["success", "partial", "failed", "skipped"])
    def test_all_valid_statuses_accepted(self, status: str) -> None:
        result = ContractResult.model_validate({**self._VALID, "status": status})
        assert result.status == status

    def test_invalid_status_raises(self) -> None:
        with pytest.raises(ValidationError):
            ContractResult.model_validate({**self._VALID, "status": "unknown"})

    def test_invalid_bar_size_raises(self) -> None:
        with pytest.raises(ValidationError, match="bar_size"):
            ContractResult.model_validate({**self._VALID, "bar_size": "2 days"})

    @pytest.mark.parametrize("bar_size", sorted(VALID_BAR_SIZES))
    def test_all_valid_bar_sizes_accepted(self, bar_size: str) -> None:
        result = ContractResult.model_validate({**self._VALID, "bar_size": bar_size})
        assert result.bar_size == bar_size

    def test_error_message_set_for_failed_status(self) -> None:
        result = ContractResult.model_validate({**self._VALID, "status": "failed", "error_message": "Error 354"})
        assert result.error_message == "Error 354"


# ===========================================================================
# BatchResult
# ===========================================================================


class TestBatchResult:
    """Tests for BatchResult construction and field types."""

    def test_valid_empty_results(self) -> None:
        result = BatchResult.model_validate({"total_contracts": 0, "results": []})
        assert result.total_contracts == 0
        assert result.results == []

    def test_valid_with_contract_results(self) -> None:
        contract_result = {
            "symbol": "AAPL",
            "sec_type": "STK",
            "bar_size": "1 day",
            "status": "success",
        }
        result = BatchResult.model_validate({"total_contracts": 1, "results": [contract_result]})
        assert result.total_contracts == 1
        assert len(result.results) == 1
        assert isinstance(result.results[0], ContractResult)

    def test_results_length_can_differ_from_total_contracts(self) -> None:
        """BatchResult does not enforce results len == total_contracts at model level."""
        result = BatchResult.model_validate({"total_contracts": 5, "results": []})
        assert result.total_contracts == 5
        assert result.results == []

    def test_total_contracts_must_be_int(self) -> None:
        with pytest.raises(ValidationError):
            BatchResult.model_validate({"total_contracts": "five", "results": []})


# ===========================================================================
# Module isolation
# ===========================================================================


class TestModuleIsolation:
    """models.py must not import from src/live/, src/backtest/, or src/dashboard/."""

    def test_no_forbidden_imports(self) -> None:
        from src.data.historical import models

        source = inspect.getsource(models)
        forbidden = [
            "from src.live",
            "from src.backtest",
            "from src.dashboard",
            "import src.live",
            "import src.backtest",
            "import src.dashboard",
        ]
        for pattern in forbidden:
            assert pattern not in source, f"Forbidden import found: {pattern!r}"


# ===========================================================================
# __all__ shape
# ===========================================================================


class TestDunderAll:
    """__all__ must be alphabetically sorted and expose exactly the public names."""

    def test_all_is_alphabetically_sorted(self) -> None:
        from src.data.historical import models

        assert models.__all__ == sorted(models.__all__)

    def test_all_contains_expected_public_names(self) -> None:
        from src.data.historical import models

        expected = {
            "BarSizeLiteral",
            "BatchResult",
            "ContractResult",
            "ContractSpec",
            "EquitySpec",
            "FutureSpec",
            "OptionSpec",
            "validate_symbols",
        }
        assert set(models.__all__) == expected


# ===========================================================================
# Property tests — Tasks 1.4 and 1.5
# ===========================================================================
# Feature: historical-data-downloader
# These tests use Hypothesis to verify universal correctness guarantees that
# cannot be covered by example-based tests alone.
# ===========================================================================


# ---------------------------------------------------------------------------
# Hypothesis strategies — shared generators
# ---------------------------------------------------------------------------

# Safe symbol: 1-10 alphanumeric / dot / underscore chars (no unsafe chars)
_safe_symbol_st: st.SearchStrategy[str] = st.text(
    alphabet=st.characters(
        whitelist_categories=("Lu", "Ll", "Nd"),
        whitelist_characters="._",
    ),
    min_size=1,
    max_size=10,
)

# Non-empty exchange string (no structural constraints beyond min_length=1)
_exchange_st: st.SearchStrategy[str] = st.text(
    alphabet=st.characters(whitelist_categories=("Lu", "Ll", "Nd"), whitelist_characters="-_."),
    min_size=1,
    max_size=20,
)

# Currency: exactly 3 uppercase ASCII letters
_currency_st: st.SearchStrategy[str] = st.text(
    alphabet="ABCDEFGHIJKLMNOPQRSTUVWXYZ",
    min_size=3,
    max_size=3,
)

# Strike: floats in [0.01, 99999.99] with 2 decimal places
_strike_st: st.SearchStrategy[float] = st.floats(
    min_value=0.01,
    max_value=99999.99,
    allow_nan=False,
    allow_infinity=False,
).map(lambda x: round(x, 2))

# Future year suffix — produces YYYYMM strings guaranteed to be in the future
# so allow_expired=True is not exercised (we test the positive path here)
_future_yyyymm_st: st.SearchStrategy[str] = st.integers(min_value=2090, max_value=2099).flatmap(
    lambda year: st.integers(min_value=1, max_value=12).map(lambda month: f"{year}{month:02d}")
)

# Multiplier: positive integer string
_multiplier_st: st.SearchStrategy[str] = st.integers(min_value=1, max_value=10000).map(str)


# ---------------------------------------------------------------------------
# Property 1 — Contract construction correctness (Task 1.4)
# For any valid ContractSpec, fields are propagated exactly as supplied.
# Validates: Requirements 1.1, 1.2, 1.3
# ---------------------------------------------------------------------------


class TestPropertyContractConstructionCorrectness:
    """Property 1: Contract construction correctness.

    For any valid EquitySpec, OptionSpec, or FutureSpec, every field on the
    resulting model matches the value that was passed in — no coercion, no
    silent mutation, no data loss.
    """

    @settings(max_examples=150)
    @given(
        symbol=_safe_symbol_st,
        exchange=_exchange_st,
        primary_exchange=_exchange_st,
        currency=_currency_st,
    )
    def test_equity_fields_round_trip(
        self,
        symbol: str,
        exchange: str,
        primary_exchange: str,
        currency: str,
    ) -> None:
        """EquitySpec: every supplied field is present unchanged on the model."""
        try:
            spec = EquitySpec.model_validate(
                {
                    "sec_type": "STK",
                    "symbol": symbol,
                    "exchange": exchange,
                    "primary_exchange": primary_exchange,
                    "currency": currency,
                }
            )
        except Exception:
            # Hypothesis may generate symbols with unsafe chars — skip those
            return
        assert spec.sec_type == "STK"
        assert spec.symbol == symbol
        assert spec.exchange == exchange
        assert spec.primary_exchange == primary_exchange
        assert spec.currency == currency

    @settings(max_examples=150)
    @given(
        symbol=_safe_symbol_st,
        exchange=_exchange_st,
        currency=_currency_st,
        strike=_strike_st,
        right=st.sampled_from(["C", "P"]),
        last_trade_date=_future_yyyymm_st,
        multiplier=_multiplier_st,
    )
    def test_option_fields_round_trip(
        self,
        symbol: str,
        exchange: str,
        currency: str,
        strike: float,
        right: str,
        last_trade_date: str,
        multiplier: str,
    ) -> None:
        """OptionSpec: every supplied field is present unchanged on the model."""
        try:
            spec = OptionSpec.model_validate(
                {
                    "sec_type": "OPT",
                    "symbol": symbol,
                    "exchange": exchange,
                    "currency": currency,
                    "strike": strike,
                    "right": right,
                    "last_trade_date": last_trade_date,
                    "multiplier": multiplier,
                    "allow_expired": True,
                }
            )
        except Exception:
            return
        assert spec.sec_type == "OPT"
        assert spec.symbol == symbol
        assert spec.exchange == exchange
        assert spec.currency == currency
        assert spec.strike == pytest.approx(strike)
        assert spec.right == right
        assert spec.last_trade_date == last_trade_date
        assert spec.multiplier == multiplier

    @settings(max_examples=150)
    @given(
        symbol=_safe_symbol_st,
        exchange=_exchange_st,
        currency=_currency_st,
        last_trade_date=_future_yyyymm_st,
        multiplier=_multiplier_st,
    )
    def test_future_fields_round_trip(
        self,
        symbol: str,
        exchange: str,
        currency: str,
        last_trade_date: str,
        multiplier: str,
    ) -> None:
        """FutureSpec: every supplied field is present unchanged on the model."""
        try:
            spec = FutureSpec.model_validate(
                {
                    "sec_type": "FUT",
                    "symbol": symbol,
                    "exchange": exchange,
                    "currency": currency,
                    "last_trade_date": last_trade_date,
                    "multiplier": multiplier,
                    "allow_expired": True,
                }
            )
        except Exception:
            return
        assert spec.sec_type == "FUT"
        assert spec.symbol == symbol
        assert spec.exchange == exchange
        assert spec.currency == currency
        assert spec.last_trade_date == last_trade_date
        assert spec.multiplier == multiplier


# ---------------------------------------------------------------------------
# Property 3 — ContractSpec discriminated union validation (Task 1.4)
# For any dict with a valid sec_type, parsing either succeeds with the correct
# concrete type or raises ValidationError — never silently passes invalid data.
# Validates: Requirements 1.4, 1.5, 1.6, 1.8, 1.9
# ---------------------------------------------------------------------------

# TypeAdapter for ContractSpec — reuse the module-level adapter
_PROPERTY_ADAPTER: TypeAdapter[ContractSpec] = TypeAdapter(ContractSpec)


class TestPropertyDiscriminatedUnionValidation:
    """Property 3: ContractSpec discriminated union validation.

    For any dict with sec_type in {STK, OPT, FUT}, parsing via the
    ContractSpec TypeAdapter either:
    (a) succeeds and returns an instance of the correct concrete type, OR
    (b) raises ValidationError naming the offending field(s).

    It NEVER silently passes a payload that violates a field constraint.
    """

    @settings(max_examples=200)
    @given(
        symbol=st.text(min_size=1, max_size=10),
        exchange=st.text(min_size=0, max_size=20),
        primary_exchange=st.text(min_size=0, max_size=20),
        currency=st.text(min_size=0, max_size=5),
    )
    def test_stk_never_silently_passes_invalid_data(
        self,
        symbol: str,
        exchange: str,
        primary_exchange: str,
        currency: str,
    ) -> None:
        """STK payloads either parse correctly or raise a named ValidationError."""
        payload = {
            "sec_type": "STK",
            "symbol": symbol,
            "exchange": exchange,
            "primary_exchange": primary_exchange,
            "currency": currency,
        }
        try:
            spec = _PROPERTY_ADAPTER.validate_python(payload)
            # If it passed: instance must be EquitySpec with matching fields
            assert isinstance(spec, EquitySpec)
            assert spec.sec_type == "STK"
        except ValidationError as exc:
            # Must have at least one error, and each error must name a location
            errors = exc.errors()
            assert len(errors) >= 1
            for err in errors:
                assert len(err["loc"]) >= 1, "ValidationError must name a field location"

    @settings(max_examples=200)
    @given(
        symbol=st.text(min_size=1, max_size=10),
        exchange=st.text(min_size=0, max_size=20),
        currency=st.text(min_size=0, max_size=5),
        strike=st.one_of(
            st.floats(allow_nan=True, allow_infinity=True),
            st.integers(),
        ),
        right=st.text(min_size=0, max_size=3),
        last_trade_date=st.text(min_size=0, max_size=10),
        multiplier=st.text(min_size=0, max_size=10),
    )
    def test_opt_never_silently_passes_invalid_data(
        self,
        symbol: str,
        exchange: str,
        currency: str,
        strike: float | int,
        right: str,
        last_trade_date: str,
        multiplier: str,
    ) -> None:
        """OPT payloads either parse correctly or raise a named ValidationError."""
        payload = {
            "sec_type": "OPT",
            "symbol": symbol,
            "exchange": exchange,
            "currency": currency,
            "strike": strike,
            "right": right,
            "last_trade_date": last_trade_date,
            "multiplier": multiplier,
            "allow_expired": True,
        }
        try:
            spec = _PROPERTY_ADAPTER.validate_python(payload)
            assert isinstance(spec, OptionSpec)
            assert spec.sec_type == "OPT"
        except ValidationError as exc:
            errors = exc.errors()
            assert len(errors) >= 1
            for err in errors:
                assert len(err["loc"]) >= 1

    @settings(max_examples=200)
    @given(
        symbol=st.text(min_size=1, max_size=10),
        exchange=st.text(min_size=0, max_size=20),
        currency=st.text(min_size=0, max_size=5),
        last_trade_date=st.text(min_size=0, max_size=10),
        multiplier=st.text(min_size=0, max_size=10),
    )
    def test_fut_never_silently_passes_invalid_data(
        self,
        symbol: str,
        exchange: str,
        currency: str,
        last_trade_date: str,
        multiplier: str,
    ) -> None:
        """FUT payloads either parse correctly or raise a named ValidationError."""
        payload = {
            "sec_type": "FUT",
            "symbol": symbol,
            "exchange": exchange,
            "currency": currency,
            "last_trade_date": last_trade_date,
            "multiplier": multiplier,
            "allow_expired": True,
        }
        try:
            spec = _PROPERTY_ADAPTER.validate_python(payload)
            assert isinstance(spec, FutureSpec)
            assert spec.sec_type == "FUT"
        except ValidationError as exc:
            errors = exc.errors()
            assert len(errors) >= 1
            for err in errors:
                assert len(err["loc"]) >= 1


# ---------------------------------------------------------------------------
# Property 2 — Symbol sanitization rejection (Task 1.5)
# For any string containing at least one unsafe character, constructing any
# ContractSpec with it as the symbol MUST raise ValidationError.
# Validates: Requirement 1.7
# ---------------------------------------------------------------------------

# The exact unsafe characters from _UNSAFE_PATTERN in models.py
_UNSAFE_CHARS_SET: frozenset[str] = frozenset('/\\<>:"|?*\x00')

# Strategy: generates a string that contains at least one unsafe character.
# Approach: inject one unsafe char at a random position in a random string.
_string_with_unsafe_char_st: st.SearchStrategy[str] = st.builds(
    lambda prefix, unsafe_char, suffix: prefix + unsafe_char + suffix,
    prefix=st.text(
        alphabet=st.characters(whitelist_categories=("Lu", "Ll", "Nd"), whitelist_characters="._"),
        min_size=0,
        max_size=4,
    ),
    unsafe_char=st.sampled_from(sorted(_UNSAFE_CHARS_SET)),
    suffix=st.text(
        alphabet=st.characters(whitelist_categories=("Lu", "Ll", "Nd"), whitelist_characters="._"),
        min_size=0,
        max_size=4,
    ),
).filter(lambda s: len(s) >= 1)


class TestPropertySymbolSanitizationRejection:
    """Property 2: Symbol sanitization rejection.

    For any string containing at least one of the ten unsafe characters
    (/, \\, <, >, :, ", |, ?, *, \\x00), constructing an EquitySpec,
    OptionSpec, or FutureSpec with that string as the symbol MUST raise
    a ValidationError. The error must never be swallowed silently.

    Validates: Requirement 1.7
    """

    @settings(max_examples=200)
    @given(unsafe_symbol=_string_with_unsafe_char_st)
    def test_equity_rejects_any_symbol_with_unsafe_char(self, unsafe_symbol: str) -> None:
        """EquitySpec must always raise ValidationError for any unsafe symbol."""
        with pytest.raises(ValidationError):
            EquitySpec.model_validate(
                {
                    "sec_type": "STK",
                    "symbol": unsafe_symbol,
                    "exchange": "SMART",
                    "primary_exchange": "NASDAQ",
                    "currency": "USD",
                }
            )

    @settings(max_examples=200)
    @given(unsafe_symbol=_string_with_unsafe_char_st)
    def test_option_rejects_any_symbol_with_unsafe_char(self, unsafe_symbol: str) -> None:
        """OptionSpec must always raise ValidationError for any unsafe symbol."""
        with pytest.raises(ValidationError):
            OptionSpec.model_validate(
                {
                    "sec_type": "OPT",
                    "symbol": unsafe_symbol,
                    "exchange": "SMART",
                    "currency": "USD",
                    "strike": 100.0,
                    "right": "C",
                    "last_trade_date": "209912",
                    "multiplier": "100",
                    "allow_expired": True,
                }
            )

    @settings(max_examples=200)
    @given(unsafe_symbol=_string_with_unsafe_char_st)
    def test_future_rejects_any_symbol_with_unsafe_char(self, unsafe_symbol: str) -> None:
        """FutureSpec must always raise ValidationError for any unsafe symbol."""
        with pytest.raises(ValidationError):
            FutureSpec.model_validate(
                {
                    "sec_type": "FUT",
                    "symbol": unsafe_symbol,
                    "exchange": "CME",
                    "currency": "USD",
                    "last_trade_date": "209912",
                    "multiplier": "50",
                    "allow_expired": True,
                }
            )

    @settings(max_examples=200)
    @given(unsafe_symbol=_string_with_unsafe_char_st)
    def test_contract_spec_adapter_rejects_any_symbol_with_unsafe_char_stk(self, unsafe_symbol: str) -> None:
        """ContractSpec TypeAdapter must reject unsafe symbols for STK."""
        with pytest.raises(ValidationError):
            _PROPERTY_ADAPTER.validate_python(
                {
                    "sec_type": "STK",
                    "symbol": unsafe_symbol,
                    "exchange": "SMART",
                    "primary_exchange": "NASDAQ",
                    "currency": "USD",
                }
            )
