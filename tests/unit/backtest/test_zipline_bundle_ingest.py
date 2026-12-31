"""Unit and property tests for src/backtest/zipline_bundle_ingest.py.

Tests cover the pure utility functions (_validate_symbol, _assign_sids) and
module-level constants of the ZiplineBundleIngest class.

All tests mock ParquetStore — no filesystem access or Zipline dependency required.
"""

from __future__ import annotations

import ast
import json
import logging
import os
import string
import sys
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from src.backtest.zipline_bundle_ingest import ZiplineBundleIngest
from src.core.errors import BundleIngestError, ZiplineCompatibilityError


if TYPE_CHECKING:
    from pathlib import Path


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def ingest(tmp_path: Path) -> ZiplineBundleIngest:
    """Provide a ZiplineBundleIngest instance with a mocked ParquetStore."""
    mock_store = MagicMock()

    # Mock the calendar import since exchange_calendars/trading_calendars may not be installed
    mock_get_calendar = MagicMock(return_value=MagicMock())

    original_import = __builtins__.__import__ if hasattr(__builtins__, "__import__") else __import__

    def fake_import(name: str, *args: object, **kwargs: object) -> object:
        if name == "exchange_calendars":
            mock_ec = MagicMock()
            mock_ec.get_calendar = mock_get_calendar
            return mock_ec
        return original_import(name, *args, **kwargs)

    with patch("builtins.__import__", side_effect=fake_import):
        return ZiplineBundleIngest(
            parquet_store=mock_store,
            project_root=tmp_path,
            base_bar_interval="5 mins",
        )


# ---------------------------------------------------------------------------
# Helper — Create ZiplineBundleIngest with mocked calendar import
# ---------------------------------------------------------------------------


def _create_ingest(parquet_store: object, project_root: Path, base_bar_interval: str = "5 mins") -> ZiplineBundleIngest:
    """Create a ZiplineBundleIngest instance with mocked calendar imports."""
    original_import = __builtins__.__import__ if hasattr(__builtins__, "__import__") else __import__

    def fake_import(name: str, *args: object, **kwargs: object) -> object:
        if name == "exchange_calendars":
            mock_ec = MagicMock()
            mock_ec.get_calendar = MagicMock(return_value=MagicMock())
            return mock_ec
        return original_import(name, *args, **kwargs)

    with patch("builtins.__import__", side_effect=fake_import):
        return ZiplineBundleIngest(
            parquet_store=parquet_store,
            project_root=project_root,
            base_bar_interval=base_bar_interval,
        )


# ---------------------------------------------------------------------------
# Property-based tests (Hypothesis)
# ---------------------------------------------------------------------------

# Strategy: unique symbol strings of 1-10 safe characters (uppercase + digits)
_SAFE_CHARS = string.ascii_uppercase + string.digits
_safe_symbol_strategy = st.text(alphabet=_SAFE_CHARS, min_size=1, max_size=10)


class TestProperty1DeterministicSIDAssignment:
    """Property 1: Deterministic SID Assignment.

    For any list of unique symbol strings (1-10 chars, safe chars), sorting
    alphabetically and assigning sequential SIDs from 0 produces the same
    mapping regardless of input order, and all SIDs are unique.

    # Feature: zipline-bundle-ingest, Property 1: Deterministic SID Assignment

    Validates: Req 4.5, 9.2
    """

    @given(
        symbols=st.lists(
            _safe_symbol_strategy,
            unique=True,
            min_size=1,
            max_size=50,
        )
    )
    @settings(max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property_1_same_mapping_regardless_of_input_order(
        self, symbols: list[str], ingest: ZiplineBundleIngest
    ) -> None:
        """SID assignment is identical regardless of input list order."""
        import random

        # Call with original order
        result_original = ingest._assign_sids(symbols)

        # Shuffle and call again
        shuffled = list(symbols)
        random.shuffle(shuffled)
        result_shuffled = ingest._assign_sids(shuffled)

        # Property: identical mapping regardless of input order
        assert result_original == result_shuffled

    @given(
        symbols=st.lists(
            _safe_symbol_strategy,
            unique=True,
            min_size=1,
            max_size=50,
        )
    )
    @settings(max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property_1_all_sids_unique(self, symbols: list[str], ingest: ZiplineBundleIngest) -> None:
        """All assigned SIDs within a mapping are unique integers."""
        result = ingest._assign_sids(symbols)

        sids = list(result.values())

        # Property: all SIDs are unique
        assert len(sids) == len(set(sids))

    @given(
        symbols=st.lists(
            _safe_symbol_strategy,
            unique=True,
            min_size=1,
            max_size=50,
        )
    )
    @settings(max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property_1_sids_are_sequential_from_zero(self, symbols: list[str], ingest: ZiplineBundleIngest) -> None:
        """SIDs form a contiguous range [0, N) where N = len(symbols)."""
        result = ingest._assign_sids(symbols)

        sids = sorted(result.values())
        expected = list(range(len(symbols)))

        # Property: sequential integers from 0
        assert sids == expected

    @given(
        symbols=st.lists(
            _safe_symbol_strategy,
            unique=True,
            min_size=1,
            max_size=50,
        )
    )
    @settings(max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property_1_alphabetically_first_symbol_gets_sid_zero(
        self, symbols: list[str], ingest: ZiplineBundleIngest
    ) -> None:
        """The alphabetically first symbol always receives SID 0."""
        result = ingest._assign_sids(symbols)

        first_symbol = sorted(symbols)[0]

        # Property: alphabetical first → SID 0
        assert result[first_symbol] == 0


# ---------------------------------------------------------------------------
# Property 2: Symbol Validation Correctness
# ---------------------------------------------------------------------------

# Unsafe characters that must cause rejection
_UNSAFE_CHARS = '/\\<>:"|?*\x00'

# Strategy: valid symbols — 1-10 chars from safe alphabet (uppercase + digits + dot)
_VALID_SYMBOL_CHARS = string.ascii_uppercase + string.digits + "."
_valid_symbol_strategy = st.text(alphabet=_VALID_SYMBOL_CHARS, min_size=1, max_size=10)

# Strategy: invalid symbols — contain at least one unsafe character
_invalid_symbol_with_unsafe_char_strategy = st.builds(
    lambda prefix, unsafe, suffix: prefix + unsafe + suffix,
    prefix=st.text(alphabet=_SAFE_CHARS, min_size=0, max_size=4),
    unsafe=st.sampled_from(list(_UNSAFE_CHARS)),
    suffix=st.text(alphabet=_SAFE_CHARS, min_size=0, max_size=4),
).filter(lambda s: 1 <= len(s) <= 10)

# Strategy: too-short symbol (empty string)
_too_short_strategy = st.just("")

# Strategy: too-long symbol (11-50 chars from safe alphabet)
_too_long_strategy = st.text(alphabet=_SAFE_CHARS, min_size=11, max_size=50)


class TestProperty2SymbolValidationCorrectness:
    """Property 2: Symbol Validation Correctness.

    For any string containing characters matching the unsafe pattern
    (``/\\<>:"|?*\\x00``) or exceeding length bounds (outside 1-10 characters),
    the validation function must reject it.  For any string of 1-10 characters
    containing none of these unsafe characters, the validation function must accept it.

    # Feature: zipline-bundle-ingest, Property 2: Symbol Validation Correctness

    Validates: Req 4.6, 5.7
    """

    @given(symbol=_valid_symbol_strategy)
    @settings(max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property_2_safe_symbols_always_accepted(self, symbol: str, ingest: ZiplineBundleIngest) -> None:
        """Any string of 1-10 safe characters must be accepted."""
        assert ingest._validate_symbol(symbol) is True

    @given(symbol=_invalid_symbol_with_unsafe_char_strategy)
    @settings(max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property_2_unsafe_chars_always_rejected(self, symbol: str, ingest: ZiplineBundleIngest) -> None:
        """Any string containing an unsafe character must be rejected."""
        assert ingest._validate_symbol(symbol) is False

    @given(symbol=_too_short_strategy)
    @settings(max_examples=1, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property_2_empty_string_always_rejected(self, symbol: str, ingest: ZiplineBundleIngest) -> None:
        """Empty string (length 0) must be rejected."""
        assert ingest._validate_symbol(symbol) is False

    @given(symbol=_too_long_strategy)
    @settings(max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property_2_too_long_symbols_always_rejected(self, symbol: str, ingest: ZiplineBundleIngest) -> None:
        """Any string exceeding 10 characters must be rejected."""
        assert ingest._validate_symbol(symbol) is False


# ---------------------------------------------------------------------------
# Unit tests — _validate_symbol
# ---------------------------------------------------------------------------


class TestValidateSymbol:
    """Example-based unit tests for _validate_symbol().

    Validates: Req 4.6, 5.7
    """

    @pytest.mark.parametrize(
        "symbol",
        [
            "AAPL",
            "MSFT",
            "GOOG",
            "BRK.B",
            "BRK.A",
            "600519",
            "A",
            "ABCDEFGHIJ",  # exactly 10 chars
            "X1",
            "ES",
            "NQ",
            "SPY",
        ],
    )
    def test_known_good_symbols_pass(self, symbol: str, ingest: ZiplineBundleIngest) -> None:
        """Specific known-good symbols must be accepted."""
        assert ingest._validate_symbol(symbol) is True

    @pytest.mark.parametrize(
        ("symbol", "reason"),
        [
            ("", "empty string"),
            ("ABCDEFGHIJK", "11 chars — exceeds max length"),
            ("TOOLONGSYMBOL", "13 chars — well over max"),
            ("A/B", "forward slash"),
            ("A\\B", "backslash"),
            ("A<B", "less-than"),
            ("A>B", "greater-than"),
            ("A:B", "colon"),
            ('A"B', "double quote"),
            ("A|B", "pipe"),
            ("A?B", "question mark"),
            ("A*B", "asterisk"),
            ("A\x00B", "null byte"),
        ],
    )
    def test_known_bad_symbols_rejected(self, symbol: str, reason: str, ingest: ZiplineBundleIngest) -> None:
        """Specific known-bad symbols must be rejected."""
        assert ingest._validate_symbol(symbol) is False, f"Should reject: {reason}"

    def test_boundary_length_1_accepted(self, ingest: ZiplineBundleIngest) -> None:
        """Single character (min boundary) is valid."""
        assert ingest._validate_symbol("A") is True

    def test_boundary_length_10_accepted(self, ingest: ZiplineBundleIngest) -> None:
        """Exactly 10 characters (max boundary) is valid."""
        assert ingest._validate_symbol("ABCDEFGHIJ") is True

    def test_boundary_length_11_rejected(self, ingest: ZiplineBundleIngest) -> None:
        """11 characters (one over max) is invalid."""
        assert ingest._validate_symbol("ABCDEFGHIJK") is False

    def test_spaces_are_accepted(self, ingest: ZiplineBundleIngest) -> None:
        """Spaces are NOT in the unsafe pattern — they are accepted.

        Note: This documents current behavior. The unsafe pattern matches
        only filesystem-dangerous characters. Spaces are legal in paths
        (though unusual for ticker symbols).
        """
        assert ingest._validate_symbol("AB CD") is True

    def test_dot_in_middle_accepted(self, ingest: ZiplineBundleIngest) -> None:
        """Dots (like BRK.B) are safe characters."""
        assert ingest._validate_symbol("BRK.B") is True

    def test_numeric_only_accepted(self, ingest: ZiplineBundleIngest) -> None:
        """Pure numeric symbols (Chinese tickers) are valid."""
        assert ingest._validate_symbol("000001") is True


# ---------------------------------------------------------------------------
# Unit tests — _assign_sids
# ---------------------------------------------------------------------------


class TestAssignSids:
    """Example-based unit tests for _assign_sids().

    Validates: Req 4.5, 9.2
    """

    def test_canonical_example(self, ingest: ZiplineBundleIngest) -> None:
        """The spec example: [MSFT, AAPL, GOOG] -> {AAPL: 0, GOOG: 1, MSFT: 2}."""
        result = ingest._assign_sids(["MSFT", "AAPL", "GOOG"])
        assert result == {"AAPL": 0, "GOOG": 1, "MSFT": 2}

    def test_empty_list_returns_empty_dict(self, ingest: ZiplineBundleIngest) -> None:
        """Empty input produces empty mapping."""
        result = ingest._assign_sids([])
        assert result == {}

    def test_single_symbol(self, ingest: ZiplineBundleIngest) -> None:
        """Single symbol gets SID 0."""
        result = ingest._assign_sids(["SPY"])
        assert result == {"SPY": 0}

    def test_already_sorted_input(self, ingest: ZiplineBundleIngest) -> None:
        """Pre-sorted input produces same result as unsorted."""
        result = ingest._assign_sids(["AAPL", "GOOG", "MSFT"])
        assert result == {"AAPL": 0, "GOOG": 1, "MSFT": 2}

    def test_reverse_sorted_input(self, ingest: ZiplineBundleIngest) -> None:
        """Reverse-sorted input produces correct alphabetical assignment."""
        result = ingest._assign_sids(["MSFT", "GOOG", "AAPL"])
        assert result == {"AAPL": 0, "GOOG": 1, "MSFT": 2}

    def test_produces_unique_values(self, ingest: ZiplineBundleIngest) -> None:
        """No two symbols share the same SID (no collisions)."""
        symbols = ["ES", "NQ", "YM", "RTY", "ZB"]
        result = ingest._assign_sids(symbols)
        sids = list(result.values())
        assert len(sids) == len(set(sids))

    def test_idempotent_same_input_same_output(self, ingest: ZiplineBundleIngest) -> None:
        """Calling with the same input twice produces identical results."""
        symbols = ["TSLA", "NVDA", "AMD", "INTC"]
        first = ingest._assign_sids(symbols)
        second = ingest._assign_sids(symbols)
        assert first == second

    def test_numeric_symbols_sorted_lexicographically(self, ingest: ZiplineBundleIngest) -> None:
        """Numeric strings sort lexicographically, not numerically."""
        result = ingest._assign_sids(["9", "10", "2", "1"])
        # Lexicographic: "1" < "10" < "2" < "9"
        assert result == {"1": 0, "10": 1, "2": 2, "9": 3}

    def test_mixed_alpha_numeric_sorting(self, ingest: ZiplineBundleIngest) -> None:
        """Digits sort before uppercase letters in ASCII."""
        result = ingest._assign_sids(["AAPL", "600519", "000001"])
        # ASCII: '0' < '6' < 'A'
        assert result == {"000001": 0, "600519": 1, "AAPL": 2}

    def test_result_keys_match_input(self, ingest: ZiplineBundleIngest) -> None:
        """Every input symbol appears as a key in the result."""
        symbols = ["X", "Y", "Z", "A", "B"]
        result = ingest._assign_sids(symbols)
        assert set(result.keys()) == set(symbols)

    def test_result_length_matches_input(self, ingest: ZiplineBundleIngest) -> None:
        """Result dict has exactly as many entries as input symbols."""
        symbols = ["SPY", "QQQ", "IWM", "DIA"]
        result = ingest._assign_sids(symbols)
        assert len(result) == len(symbols)


# ---------------------------------------------------------------------------
# Property 3: Compatibility Artifact Completeness
# ---------------------------------------------------------------------------


class TestProperty3CompatibilityArtifactCompleteness:
    """Property 3: Compatibility Artifact Completeness.

    For any Python version string and zipline version (string or None),
    the artifact JSON must contain exactly keys: python_version,
    zipline_version, timestamp, status; with status in {"pass", "fail"}.

    # Feature: zipline-bundle-ingest, Property 3: Compatibility Artifact Completeness

    Validates: Req 1.3
    """

    @given(
        python_version=st.from_regex(r"[0-9]+\.[0-9]+\.[0-9]+", fullmatch=True),
        zipline_version=st.one_of(
            st.none(),
            st.from_regex(r"[0-9]+\.[0-9]+(\.[0-9]+)?", fullmatch=True),
        ),
        status=st.sampled_from(["pass", "fail"]),
        timestamp=st.from_regex(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\+00:00",
            fullmatch=True,
        ),
    )
    @settings(max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property_3_artifact_contains_exactly_required_keys(
        self,
        python_version: str,
        zipline_version: str | None,
        status: str,
        timestamp: str,
        ingest: ZiplineBundleIngest,
        tmp_path: Path,
    ) -> None:
        """Artifact JSON always contains exactly the 4 required keys."""
        result: dict[str, object] = {
            "python_version": python_version,
            "zipline_version": zipline_version,
            "timestamp": timestamp,
            "status": status,
        }

        # Ensure ZIPLINE_ROOT is set so _write_compat_artifact can find it
        ingest._resolve_zipline_root()
        ingest._write_compat_artifact(result)

        # Read back the artifact
        artifact_path = tmp_path / "data" / "zipline_bundles" / "zipline_compat_check.json"
        assert artifact_path.exists(), "Artifact file must be created"

        with artifact_path.open("r", encoding="utf-8") as f:
            loaded = json.load(f)

        # Property: exactly these 4 keys
        expected_keys = {"python_version", "zipline_version", "timestamp", "status"}
        assert set(loaded.keys()) == expected_keys

        # Property: status is one of "pass" or "fail"
        assert loaded["status"] in {"pass", "fail"}

        # Property: values match what was written
        assert loaded["python_version"] == python_version
        assert loaded["zipline_version"] == zipline_version
        assert loaded["timestamp"] == timestamp
        assert loaded["status"] == status


# ---------------------------------------------------------------------------
# Property 8: Deferred Import Isolation
# ---------------------------------------------------------------------------


class TestProperty8DeferredImportIsolation:
    """Property 8: Deferred Import Isolation.

    Importing ``src.backtest.zipline_bundle_ingest`` must succeed without
    triggering Zipline code execution.  No ``zipline`` key in ``sys.modules``
    after import.  Module-level attributes are accessible.

    # Feature: zipline-bundle-ingest, Property 8: Deferred Import Isolation

    Validates: Req 8.1, 8.2, 8.3
    """

    def test_property_8_no_zipline_in_sys_modules_after_import(self) -> None:
        """Importing the module must not CAUSE zipline to load into sys.modules.

        Checks that no zipline modules were introduced by importing
        ``zipline_bundle_ingest``. Other test modules in the same pytest
        process may have already loaded zipline, so we verify by reimporting
        the module and checking the delta, not the absolute set.
        """
        import importlib
        import sys

        # Snapshot before reimport.
        before = {k for k in sys.modules if k == "zipline" or k.startswith("zipline.")}

        # Force a reimport (importlib.reload triggers the module body again).
        importlib.reload(sys.modules["src.backtest.zipline_bundle_ingest"])

        after = {k for k in sys.modules if k == "zipline" or k.startswith("zipline.")}
        new_zipline = sorted(after - before)
        assert new_zipline == [], f"Reimporting zipline_bundle_ingest loaded new zipline modules: {new_zipline}"

    def test_property_8_no_exchange_calendars_in_sys_modules_after_import(self) -> None:
        """Importing the module must not CAUSE exchange_calendars to load."""
        import importlib
        import sys

        before = {k for k in sys.modules if k == "exchange_calendars" or k.startswith("exchange_calendars.")}
        importlib.reload(sys.modules["src.backtest.zipline_bundle_ingest"])
        after = {k for k in sys.modules if k == "exchange_calendars" or k.startswith("exchange_calendars.")}
        new = sorted(after - before)
        assert new == [], f"Reimporting loaded new exchange_calendars modules: {new}"

    def test_property_8_no_trading_calendars_in_sys_modules_after_import(self) -> None:
        """Importing the module must not load trading_calendars."""
        import sys

        calendar_modules = [
            key for key in sys.modules if key == "trading_calendars" or key.startswith("trading_calendars.")
        ]
        assert calendar_modules == [], f"trading_calendars should not be loaded: {calendar_modules}"

    def test_property_8_module_level_constants_accessible(self) -> None:
        """Module-level constants are accessible without triggering imports."""
        from src.backtest.zipline_bundle_ingest import (
            _BUNDLE_CONFIG,
            _DOMAIN,
            _SYMBOL_MAX_LENGTH,
            _SYMBOL_MIN_LENGTH,
            _UNSAFE_SYMBOL_PATTERN,
        )

        assert isinstance(_DOMAIN, dict)
        assert "domain" in _DOMAIN
        assert _DOMAIN["domain"] == "[SYSTEM.DATA]"

        assert isinstance(_BUNDLE_CONFIG, dict)
        assert "ibkr_stk" in _BUNDLE_CONFIG
        assert "ibkr_opt" in _BUNDLE_CONFIG
        assert "ibkr_fut" in _BUNDLE_CONFIG

        assert _SYMBOL_MIN_LENGTH == 1
        assert _SYMBOL_MAX_LENGTH == 10

        assert _UNSAFE_SYMBOL_PATTERN.pattern == r'[/\\<>:"|?*\x00]'

    def test_property_8_class_accessible_without_zipline(self) -> None:
        """ZiplineBundleIngest class is importable without zipline installed."""
        from src.backtest.zipline_bundle_ingest import (
            ZiplineBundleIngest as ZiplineBundleIngestLocal,
        )

        assert ZiplineBundleIngestLocal is not None
        assert hasattr(ZiplineBundleIngestLocal, "_validate_symbol")
        assert hasattr(ZiplineBundleIngestLocal, "_assign_sids")
        assert hasattr(ZiplineBundleIngestLocal, "_resolve_calendar_getter")
        assert hasattr(ZiplineBundleIngestLocal, "_check_zipline_imports")
        assert hasattr(ZiplineBundleIngestLocal, "check_compatibility")

    def test_property_8_no_asyncio_or_threading_loaded(self) -> None:
        """Module must not import asyncio or threading (Req 12.4)."""
        # Note: asyncio may be loaded by pytest itself, so we check that
        # our module doesn't DIRECTLY import it. We verify by checking
        # that the module's own namespace doesn't reference these.
        import src.backtest.zipline_bundle_ingest as module

        module_attrs = dir(module)
        assert "asyncio" not in module_attrs
        assert "threading" not in module_attrs


# ---------------------------------------------------------------------------
# Unit tests — Calendar Resolution
# ---------------------------------------------------------------------------


class TestResolveCalendarGetter:
    """Unit tests for _resolve_calendar_getter().

    Validates: Req 1.1, 1.2, 1.4, 3.2, 3.4
    """

    def test_exchange_calendars_success_path(
        self, ingest: ZiplineBundleIngest, caplog: pytest.LogCaptureFixture
    ) -> None:
        """exchange_calendars available — uses it and logs INFO."""
        mock_ec = MagicMock()
        mock_ec.get_calendar = MagicMock(return_value="mock_calendar")

        with (
            patch.dict(sys.modules, {"exchange_calendars": mock_ec}),
            caplog.at_level(logging.INFO),
        ):
            result = ingest._resolve_calendar_getter()

        assert result is mock_ec.get_calendar
        assert any(
            "exchange_calendars" in record.message and record.levelno == logging.INFO for record in caplog.records
        )

    def test_fallback_to_trading_calendars(self, ingest: ZiplineBundleIngest, caplog: pytest.LogCaptureFixture) -> None:
        """exchange_calendars unavailable — falls back to trading_calendars."""
        mock_tc = MagicMock()
        mock_tc.get_calendar = MagicMock(return_value="mock_legacy_calendar")

        with (
            patch.dict(sys.modules, {"exchange_calendars": None}),
            patch.dict(sys.modules, {"trading_calendars": mock_tc}),
            caplog.at_level(logging.INFO),
        ):
            # exchange_calendars will raise ImportError when None is in sys.modules
            # We need to simulate the import failure differently
            pass

        # Use a more robust approach: patch builtins.__import__
        original_import = __builtins__.__import__ if hasattr(__builtins__, "__import__") else __import__

        def fake_import(name: str, *args: object, **kwargs: object) -> object:
            if name == "exchange_calendars":
                raise ImportError("No module named 'exchange_calendars'")
            if name == "trading_calendars":
                return mock_tc
            return original_import(name, *args, **kwargs)

        with (
            patch("builtins.__import__", side_effect=fake_import),
            caplog.at_level(logging.INFO),
        ):
            result = ingest._resolve_calendar_getter()

        assert result is mock_tc.get_calendar
        assert any(
            "trading_calendars" in record.message and record.levelno == logging.INFO for record in caplog.records
        )

    def test_both_unavailable_raises_zipline_compatibility_error(
        self, ingest: ZiplineBundleIngest, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Neither calendar library available — raises ZiplineCompatibilityError."""
        original_import = __builtins__.__import__ if hasattr(__builtins__, "__import__") else __import__

        def fake_import(name: str, *args: object, **kwargs: object) -> object:
            if name in ("exchange_calendars", "trading_calendars"):
                raise ImportError(f"No module named '{name}'")
            return original_import(name, *args, **kwargs)

        with (
            patch("builtins.__import__", side_effect=fake_import),
            caplog.at_level(logging.CRITICAL),
            pytest.raises(ZiplineCompatibilityError, match="Neither.*exchange_calendars.*nor.*trading_calendars"),
        ):
            ingest._resolve_calendar_getter()

        assert any(record.levelno == logging.CRITICAL for record in caplog.records)

    def test_info_log_includes_resolved_package_name(
        self, ingest: ZiplineBundleIngest, caplog: pytest.LogCaptureFixture
    ) -> None:
        """INFO log explicitly names which calendar package was resolved."""
        mock_ec = MagicMock()
        mock_ec.get_calendar = MagicMock()

        original_import = __builtins__.__import__ if hasattr(__builtins__, "__import__") else __import__

        def fake_import(name: str, *args: object, **kwargs: object) -> object:
            if name == "exchange_calendars":
                return mock_ec
            return original_import(name, *args, **kwargs)

        with (
            patch("builtins.__import__", side_effect=fake_import),
            caplog.at_level(logging.INFO),
        ):
            ingest._resolve_calendar_getter()

        info_messages = [r.message for r in caplog.records if r.levelno == logging.INFO]
        assert any("exchange_calendars" in msg for msg in info_messages)


# ---------------------------------------------------------------------------
# Unit tests — _check_zipline_imports
# ---------------------------------------------------------------------------


class TestCheckZiplineImports:
    """Unit tests for _check_zipline_imports().

    Validates: Req 1.1, 1.2
    """

    def test_raises_on_import_error(self, ingest: ZiplineBundleIngest, caplog: pytest.LogCaptureFixture) -> None:
        """ImportError from zipline triggers ZiplineCompatibilityError with CRITICAL log."""
        original_import = __builtins__.__import__ if hasattr(__builtins__, "__import__") else __import__

        def fake_import(name: str, *args: object, **kwargs: object) -> object:
            if name.startswith("zipline"):
                raise ImportError(f"No module named '{name}'")
            return original_import(name, *args, **kwargs)

        with (
            patch("builtins.__import__", side_effect=fake_import),
            caplog.at_level(logging.CRITICAL),
            pytest.raises(ZiplineCompatibilityError, match="zipline-reloaded is not importable"),
        ):
            ingest._check_zipline_imports()

        assert any(record.levelno == logging.CRITICAL for record in caplog.records)

    def test_raises_on_module_not_found_error(
        self, ingest: ZiplineBundleIngest, caplog: pytest.LogCaptureFixture
    ) -> None:
        """ModuleNotFoundError from zipline triggers ZiplineCompatibilityError."""
        original_import = __builtins__.__import__ if hasattr(__builtins__, "__import__") else __import__

        def fake_import(name: str, *args: object, **kwargs: object) -> object:
            if name.startswith("zipline"):
                raise ModuleNotFoundError(f"No module named '{name}'")
            return original_import(name, *args, **kwargs)

        with (
            patch("builtins.__import__", side_effect=fake_import),
            pytest.raises(ZiplineCompatibilityError),
        ):
            ingest._check_zipline_imports()

    def test_critical_log_includes_python_version(
        self, ingest: ZiplineBundleIngest, caplog: pytest.LogCaptureFixture
    ) -> None:
        """CRITICAL log message includes the Python version string."""
        original_import = __builtins__.__import__ if hasattr(__builtins__, "__import__") else __import__

        def fake_import(name: str, *args: object, **kwargs: object) -> object:
            if name.startswith("zipline"):
                raise ImportError("test failure")
            return original_import(name, *args, **kwargs)

        with (
            patch("builtins.__import__", side_effect=fake_import),
            caplog.at_level(logging.CRITICAL),
            pytest.raises(ZiplineCompatibilityError),
        ):
            ingest._check_zipline_imports()

        python_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
        critical_msgs = [r.message for r in caplog.records if r.levelno == logging.CRITICAL]
        assert any(python_ver in msg for msg in critical_msgs)


# ---------------------------------------------------------------------------
# Unit tests — check_compatibility
# ---------------------------------------------------------------------------


class TestCheckCompatibility:
    """Unit tests for check_compatibility() public method.

    Validates: Req 1.3, 1.5, 3.2, 3.4
    """

    def test_writes_pass_artifact_on_success(self, ingest: ZiplineBundleIngest, tmp_path: Path) -> None:
        """Successful compatibility check writes a pass artifact."""
        mock_zipline = MagicMock()
        mock_zipline.__version__ = "3.0.1"
        mock_zipline.data = MagicMock()
        mock_zipline.data.bundles = MagicMock()
        mock_zipline.data.bcolz_daily_bars = MagicMock()

        original_import = __builtins__.__import__ if hasattr(__builtins__, "__import__") else __import__

        def fake_import(name: str, *args: object, **kwargs: object) -> object:
            if name == "zipline":
                return mock_zipline
            if name.startswith("zipline."):
                return MagicMock()
            return original_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=fake_import):
            result = ingest.check_compatibility()

        assert result["status"] == "pass"
        assert result["python_version"] == f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
        assert result["zipline_version"] == "3.0.1"
        assert "timestamp" in result

        # Verify artifact file exists
        artifact_path = tmp_path / "data" / "zipline_bundles" / "zipline_compat_check.json"
        assert artifact_path.exists()

        with artifact_path.open("r", encoding="utf-8") as f:
            loaded = json.load(f)
        assert loaded["status"] == "pass"
        assert loaded["zipline_version"] == "3.0.1"

    def test_writes_fail_artifact_and_raises_on_import_failure(
        self, ingest: ZiplineBundleIngest, tmp_path: Path
    ) -> None:
        """Failed compatibility check writes fail artifact THEN raises."""
        original_import = __builtins__.__import__ if hasattr(__builtins__, "__import__") else __import__

        def fake_import(name: str, *args: object, **kwargs: object) -> object:
            if name.startswith("zipline"):
                raise ImportError(f"No module named '{name}'")
            return original_import(name, *args, **kwargs)

        with (
            patch("builtins.__import__", side_effect=fake_import),
            pytest.raises(ZiplineCompatibilityError),
        ):
            ingest.check_compatibility()

        # Artifact must exist even though exception was raised
        artifact_path = tmp_path / "data" / "zipline_bundles" / "zipline_compat_check.json"
        assert artifact_path.exists(), "Fail artifact must be written before raising"

        with artifact_path.open("r", encoding="utf-8") as f:
            loaded = json.load(f)
        assert loaded["status"] == "fail"
        assert loaded["zipline_version"] is None

    def test_creates_zipline_root_directory(self, ingest: ZiplineBundleIngest, tmp_path: Path) -> None:
        """check_compatibility creates the ZIPLINE_ROOT directory if missing."""
        zipline_root = tmp_path / "data" / "zipline_bundles"
        assert not zipline_root.exists()

        original_import = __builtins__.__import__ if hasattr(__builtins__, "__import__") else __import__

        def fake_import(name: str, *args: object, **kwargs: object) -> object:
            if name.startswith("zipline"):
                return MagicMock()
            return original_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=fake_import):
            ingest.check_compatibility()

        assert zipline_root.exists()
        assert zipline_root.is_dir()

    def test_result_dict_has_required_keys(self, ingest: ZiplineBundleIngest, tmp_path: Path) -> None:
        """Return dict always contains the 4 required keys."""
        original_import = __builtins__.__import__ if hasattr(__builtins__, "__import__") else __import__

        def fake_import(name: str, *args: object, **kwargs: object) -> object:
            if name.startswith("zipline"):
                return MagicMock()
            return original_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=fake_import):
            result = ingest.check_compatibility()

        assert set(result.keys()) == {"python_version", "zipline_version", "timestamp", "status"}


# ---------------------------------------------------------------------------
# Property 4: Atomic Rebuild Preserves Previous on Failure
# ---------------------------------------------------------------------------


class TestProperty4AtomicRebuildPreservesPrevious:
    """Property 4: Atomic Rebuild Preserves Previous on Failure.

    For any bundle name with existing valid directory, if write_fn raises
    any exception, the original directory content must remain byte-identical
    and no temp directory must remain on the filesystem.

    # Feature: zipline-bundle-ingest, Property 4: Atomic Rebuild Preserves Previous on Failure

    Validates: Req 6.2, 6.3
    """

    @pytest.mark.parametrize(
        "exception_type",
        [
            OSError,
            RuntimeError,
            BundleIngestError,
            KeyboardInterrupt,
        ],
        ids=["OSError", "RuntimeError", "BundleIngestError", "KeyboardInterrupt"],
    )
    def test_property_4_original_preserved_on_write_failure(
        self, exception_type: type, ingest: ZiplineBundleIngest, tmp_path: Path
    ) -> None:
        """Original bundle dir remains byte-identical after write_fn failure."""
        # Setup: create a pre-existing bundle directory with known content
        ingest._resolve_zipline_root()
        zipline_root = tmp_path / "data" / "zipline_bundles"
        bundle_dir = zipline_root / "test_bundle"
        bundle_dir.mkdir(parents=True)

        # Write known content to the original bundle
        original_file = bundle_dir / "data.bin"
        original_content = b"original bundle content -- do not modify"
        original_file.write_bytes(original_content)

        marker_file = bundle_dir / "marker.txt"
        marker_content = b"integrity marker"
        marker_file.write_bytes(marker_content)

        # Define a write_fn that raises the specified exception
        def failing_write_fn(staging_path: Path) -> None:
            # Write something to staging to prove it gets cleaned up
            (staging_path / "partial_output.bin").write_bytes(b"partial data")
            raise exception_type("simulated failure during bundle write")

        # Execute: attempt the atomic write — should fail
        if exception_type is KeyboardInterrupt:
            with pytest.raises(KeyboardInterrupt):
                ingest._atomic_bundle_write("test_bundle", failing_write_fn)
        elif exception_type is BundleIngestError:
            with pytest.raises(BundleIngestError):
                ingest._atomic_bundle_write("test_bundle", failing_write_fn)
        else:
            with pytest.raises(BundleIngestError):
                ingest._atomic_bundle_write("test_bundle", failing_write_fn)

        # Verify: original content is byte-identical
        assert original_file.exists(), "Original file must still exist"
        assert original_file.read_bytes() == original_content
        assert marker_file.exists(), "Marker file must still exist"
        assert marker_file.read_bytes() == marker_content

    @pytest.mark.parametrize(
        "exception_type",
        [
            OSError,
            RuntimeError,
            BundleIngestError,
            KeyboardInterrupt,
        ],
        ids=["OSError", "RuntimeError", "BundleIngestError", "KeyboardInterrupt"],
    )
    def test_property_4_no_temp_directory_remains(
        self, exception_type: type, ingest: ZiplineBundleIngest, tmp_path: Path
    ) -> None:
        """No temporary staging directory remains after write_fn failure."""
        # Setup: ensure ZIPLINE_ROOT exists
        ingest._resolve_zipline_root()
        zipline_root = tmp_path / "data" / "zipline_bundles"

        # Create an existing bundle
        bundle_dir = zipline_root / "test_bundle"
        bundle_dir.mkdir(parents=True, exist_ok=True)
        (bundle_dir / "existing.bin").write_bytes(b"existing")

        def failing_write_fn(staging_path: Path) -> None:
            (staging_path / "partial.bin").write_bytes(b"partial")
            raise exception_type("simulated failure")

        # Execute
        if exception_type is KeyboardInterrupt:
            with pytest.raises(KeyboardInterrupt):
                ingest._atomic_bundle_write("test_bundle", failing_write_fn)
        else:
            with pytest.raises(BundleIngestError):
                ingest._atomic_bundle_write("test_bundle", failing_write_fn)

        # Verify: no staging directories remain under ZIPLINE_ROOT
        staging_dirs = [d for d in zipline_root.iterdir() if d.is_dir() and d.name.startswith(".test_bundle_staging_")]
        assert staging_dirs == [], f"Staging dirs should be cleaned up: {staging_dirs}"

    def test_property_4_no_existing_bundle_no_directory_created_on_failure(
        self, ingest: ZiplineBundleIngest, tmp_path: Path
    ) -> None:
        """If no previous bundle existed, failure leaves no bundle dir either."""
        ingest._resolve_zipline_root()
        zipline_root = tmp_path / "data" / "zipline_bundles"
        bundle_dir = zipline_root / "new_bundle"

        assert not bundle_dir.exists()

        def failing_write_fn(staging_path: Path) -> None:
            (staging_path / "output.bin").write_bytes(b"data")
            raise RuntimeError("fail before completion")

        with pytest.raises(BundleIngestError):
            ingest._atomic_bundle_write("new_bundle", failing_write_fn)

        # Bundle dir should NOT exist (was never created since staging failed)
        assert not bundle_dir.exists(), "No bundle dir should be created on failure"


# ---------------------------------------------------------------------------
# Unit tests — _resolve_zipline_root
# ---------------------------------------------------------------------------


class TestResolveZiplineRoot:
    """Unit tests for _resolve_zipline_root().

    Validates: Req 2.1, 2.2, 2.3, 2.5, 11.3
    """

    def test_zipline_root_env_var_set_to_correct_path(
        self, ingest: ZiplineBundleIngest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """ZIPLINE_ROOT env var is set to the resolved absolute path."""
        # Clear any pre-existing value
        monkeypatch.delenv("ZIPLINE_ROOT", raising=False)
        ingest._zipline_root_set = False

        result = ingest._resolve_zipline_root()

        expected = (tmp_path / "data" / "zipline_bundles").resolve()
        assert os.environ["ZIPLINE_ROOT"] == str(expected)
        assert str(result) == str(expected)

    def test_directory_created_if_not_exists(self, ingest: ZiplineBundleIngest, tmp_path: Path) -> None:
        """ZIPLINE_ROOT directory is created (including parents) if missing."""
        zipline_root = tmp_path / "data" / "zipline_bundles"
        assert not zipline_root.exists()

        ingest._resolve_zipline_root()

        assert zipline_root.exists()
        assert zipline_root.is_dir()

    def test_idempotent_second_call_same_path(
        self, ingest: ZiplineBundleIngest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Second call returns same path without re-setting env var."""
        monkeypatch.delenv("ZIPLINE_ROOT", raising=False)
        ingest._zipline_root_set = False

        first = ingest._resolve_zipline_root()
        # Manually change env var to verify it's NOT overwritten on second call
        os.environ["ZIPLINE_ROOT"] = "SHOULD_NOT_BE_OVERWRITTEN"
        second = ingest._resolve_zipline_root()

        assert str(first) == str(second)
        # Because _zipline_root_set is True, env var should NOT be modified
        assert os.environ["ZIPLINE_ROOT"] == "SHOULD_NOT_BE_OVERWRITTEN"

    def test_returns_absolute_path(self, tmp_path: Path) -> None:
        """Result path is always absolute regardless of project_root input."""
        mock_store = MagicMock()
        # Use tmp_path which is already absolute
        ingest = _create_ingest(mock_store, tmp_path)

        result = ingest._resolve_zipline_root()

        # result is a Path object at runtime — verify it's absolute
        assert result.is_absolute()  # type: ignore[union-attr]

    def test_existing_directory_not_recreated(self, ingest: ZiplineBundleIngest, tmp_path: Path) -> None:
        """If directory already exists, no error and no modification."""
        zipline_root = tmp_path / "data" / "zipline_bundles"
        zipline_root.mkdir(parents=True)
        marker = zipline_root / "pre_existing_marker.txt"
        marker.write_text("marker")

        ingest._resolve_zipline_root()

        assert marker.exists()
        assert marker.read_text() == "marker"


# ---------------------------------------------------------------------------
# Unit tests — _atomic_bundle_write (success path)
# ---------------------------------------------------------------------------


class TestAtomicBundleWrite:
    """Unit tests for _atomic_bundle_write().

    Validates: Req 6.1, 6.2, 6.3, 6.4, 11.3
    """

    def test_successful_write_replaces_target_directory(self, ingest: ZiplineBundleIngest, tmp_path: Path) -> None:
        """Successful write_fn replaces the target bundle directory with new content."""
        ingest._resolve_zipline_root()
        zipline_root = tmp_path / "data" / "zipline_bundles"

        # Create existing bundle with old content
        bundle_dir = zipline_root / "my_bundle"
        bundle_dir.mkdir(parents=True)
        (bundle_dir / "old_file.txt").write_text("old content")

        def write_fn(staging_path: Path) -> None:
            (staging_path / "new_file.txt").write_text("new content")
            (staging_path / "data.bin").write_bytes(b"\x01\x02\x03")

        ingest._atomic_bundle_write("my_bundle", write_fn)

        # Old content gone, new content present
        assert not (bundle_dir / "old_file.txt").exists()
        assert (bundle_dir / "new_file.txt").exists()
        assert (bundle_dir / "new_file.txt").read_text() == "new content"
        assert (bundle_dir / "data.bin").read_bytes() == b"\x01\x02\x03"

    def test_successful_write_creates_new_bundle_directory(self, ingest: ZiplineBundleIngest, tmp_path: Path) -> None:
        """If no previous bundle exists, creates the directory with new content."""
        ingest._resolve_zipline_root()
        zipline_root = tmp_path / "data" / "zipline_bundles"
        bundle_dir = zipline_root / "fresh_bundle"

        assert not bundle_dir.exists()

        def write_fn(staging_path: Path) -> None:
            (staging_path / "output.parquet").write_bytes(b"parquet_data")

        ingest._atomic_bundle_write("fresh_bundle", write_fn)

        assert bundle_dir.exists()
        assert (bundle_dir / "output.parquet").read_bytes() == b"parquet_data"

    def test_failed_write_preserves_original_content(self, ingest: ZiplineBundleIngest, tmp_path: Path) -> None:
        """Failed write_fn leaves original bundle directory unchanged."""
        ingest._resolve_zipline_root()
        zipline_root = tmp_path / "data" / "zipline_bundles"

        # Create existing bundle
        bundle_dir = zipline_root / "preserved_bundle"
        bundle_dir.mkdir(parents=True)
        (bundle_dir / "important.dat").write_bytes(b"preserve_me")

        def failing_write_fn(staging_path: Path) -> None:
            (staging_path / "partial.tmp").write_bytes(b"incomplete")
            raise RuntimeError("write failed midway")

        with pytest.raises(BundleIngestError, match="write failed midway"):
            ingest._atomic_bundle_write("preserved_bundle", failing_write_fn)

        # Original content intact
        assert (bundle_dir / "important.dat").read_bytes() == b"preserve_me"

    def test_failed_write_cleans_up_staging_directory(self, ingest: ZiplineBundleIngest, tmp_path: Path) -> None:
        """Failed write_fn removes the temp staging directory."""
        ingest._resolve_zipline_root()
        zipline_root = tmp_path / "data" / "zipline_bundles"

        def failing_write_fn(staging_path: Path) -> None:
            (staging_path / "junk.bin").write_bytes(b"junk")
            raise OSError("disk full")

        with pytest.raises(BundleIngestError):
            ingest._atomic_bundle_write("cleanup_test", failing_write_fn)

        # No staging dirs should remain
        staging_remnants = [
            d for d in zipline_root.iterdir() if d.is_dir() and d.name.startswith(".cleanup_test_staging_")
        ]
        assert staging_remnants == []

    def test_bundle_ingest_error_raised_with_descriptive_message(
        self, ingest: ZiplineBundleIngest, tmp_path: Path
    ) -> None:
        """BundleIngestError message includes bundle name and original exception info."""
        ingest._resolve_zipline_root()

        def failing_write_fn(staging_path: Path) -> None:
            raise ValueError("bad data format")

        with pytest.raises(BundleIngestError, match="bad data format") as exc_info:
            ingest._atomic_bundle_write("error_msg_test", failing_write_fn)

        assert "error_msg_test" in exc_info.value.message
        assert "ValueError" in exc_info.value.message

    def test_bundle_ingest_error_not_wrapped_twice(self, ingest: ZiplineBundleIngest, tmp_path: Path) -> None:
        """BundleIngestError raised by write_fn propagates directly (not re-wrapped)."""
        ingest._resolve_zipline_root()

        def failing_write_fn(staging_path: Path) -> None:
            raise BundleIngestError("original error from write_fn")

        with pytest.raises(BundleIngestError, match="original error from write_fn"):
            ingest._atomic_bundle_write("no_wrap_test", failing_write_fn)

    def test_keyboard_interrupt_propagates_directly(self, ingest: ZiplineBundleIngest, tmp_path: Path) -> None:
        """KeyboardInterrupt is not wrapped in BundleIngestError."""
        ingest._resolve_zipline_root()

        def interrupting_write_fn(staging_path: Path) -> None:
            raise KeyboardInterrupt("user cancelled")

        with pytest.raises(KeyboardInterrupt):
            ingest._atomic_bundle_write("interrupt_test", interrupting_write_fn)

    def test_resolve_handles_nested_project_root(self, tmp_path: Path) -> None:
        """Path.resolve() correctly handles deeply nested project root."""
        mock_store = MagicMock()
        nested_root = tmp_path / "deeply" / "nested" / "project"
        nested_root.mkdir(parents=True)

        ingest = _create_ingest(mock_store, nested_root)

        result = ingest._resolve_zipline_root()
        expected = (nested_root / "data" / "zipline_bundles").resolve()
        assert str(result) == str(expected)
        assert expected.exists()


# ---------------------------------------------------------------------------
# Property 5: Minute Data Calendar Alignment
# ---------------------------------------------------------------------------


class _MockCalendar:
    """Mock exchange calendar for testing minute filtering.

    Simulates XNYS sessions: Monday-Friday, 09:30-16:00 US/Eastern.
    Provides sessions_in_range() and minutes_for_sessions_in_range().
    """

    first_session = pd.Timestamp("2020-01-02", tz="UTC")
    last_session = pd.Timestamp("2025-12-31", tz="UTC")

    def sessions_in_range(self, start: pd.Timestamp, end: pd.Timestamp) -> pd.DatetimeIndex:
        """Return business days (Mon-Fri) between start and end."""
        return pd.bdate_range(start, end, tz="UTC")

    def minutes_for_sessions_in_range(self, start_session: pd.Timestamp, end_session: pd.Timestamp) -> pd.DatetimeIndex:
        """Return trading minutes (09:30-16:00 ET = 14:30-21:00 UTC) for each session."""
        sessions = pd.bdate_range(start_session, end_session, tz="UTC")
        all_minutes: list[pd.DatetimeIndex] = []
        for session in sessions:
            # Market hours: 14:30 UTC to 20:59 UTC (09:30-15:59 ET, last bar at 15:59)
            session_date = session.normalize()
            market_open = session_date + pd.Timedelta(hours=14, minutes=30)
            market_close = session_date + pd.Timedelta(hours=21)  # exclusive
            minutes = pd.date_range(market_open, market_close, freq="min", inclusive="left")
            all_minutes.append(minutes)
        if not all_minutes:
            return pd.DatetimeIndex([], tz="UTC")
        return all_minutes[0].append(all_minutes[1:])  # type: ignore[arg-type]


class TestProperty5MinuteDataCalendarAlignment:
    """Property 5: Minute Data Calendar Alignment.

    For any DataFrame with UTC minute timestamps and valid exchange calendar,
    after alignment filtering, all remaining timestamps correspond to valid
    trading minutes on that calendar (no bars outside sessions).

    # Feature: zipline-bundle-ingest, Property 5: Minute Data Calendar Alignment

    Validates: Req 5.5
    """

    def test_property_5_all_retained_timestamps_are_valid_trading_minutes(
        self, ingest: ZiplineBundleIngest, tmp_path: Path
    ) -> None:
        """After filtering, every remaining timestamp is a valid trading minute."""
        calendar = _MockCalendar()

        # Create a DataFrame spanning a week with bars every 5 minutes (including weekends/after-hours)
        start = pd.Timestamp("2024-01-08 00:00", tz="UTC")  # Monday
        end = pd.Timestamp("2024-01-14 23:55", tz="UTC")  # Sunday
        full_index = pd.date_range(start, end, freq="5min")

        rng = np.random.default_rng(42)
        df = pd.DataFrame(
            {
                "open": rng.uniform(100, 200, len(full_index)),
                "high": rng.uniform(100, 200, len(full_index)),
                "low": rng.uniform(100, 200, len(full_index)),
                "close": rng.uniform(100, 200, len(full_index)),
                "volume": rng.uniform(1000, 10000, len(full_index)),
            },
            index=full_index,
        )

        # Mock ParquetStore to return this DataFrame
        ingest._parquet_store.read = MagicMock(return_value=df)

        # Run minute generator
        sid_map = {"TEST": 0}
        results = list(ingest._minute_data_generator(["TEST"], "STK", sid_map, calendar))

        assert len(results) == 1
        sid, filtered_df = results[0]

        # Get the set of valid trading minutes from the calendar
        valid_minutes = calendar.minutes_for_sessions_in_range(
            pd.Timestamp("2024-01-08", tz="UTC"),
            pd.Timestamp("2024-01-14", tz="UTC"),
        )
        valid_set = set(valid_minutes)

        # Property: every timestamp in the filtered result is a valid trading minute
        for ts in filtered_df.index:
            assert ts in valid_set, f"Timestamp {ts} is not a valid trading minute"

    def test_property_5_weekend_bars_are_discarded(self, ingest: ZiplineBundleIngest, tmp_path: Path) -> None:
        """Bars on Saturday and Sunday are completely discarded."""
        calendar = _MockCalendar()

        # Create bars only on a Saturday
        saturday = pd.Timestamp("2024-01-13 15:00", tz="UTC")
        index = pd.date_range(saturday, periods=10, freq="5min")
        df = pd.DataFrame(
            {
                "open": np.ones(10) * 100,
                "high": np.ones(10) * 101,
                "low": np.ones(10) * 99,
                "close": np.ones(10) * 100.5,
                "volume": np.ones(10) * 1000,
            },
            index=index,
        )

        ingest._parquet_store.read = MagicMock(return_value=df)
        sid_map = {"SAT": 0}
        results = list(ingest._minute_data_generator(["SAT"], "STK", sid_map, calendar))

        # All bars on Saturday should be discarded — symbol skipped entirely
        assert results == []

    def test_property_5_after_hours_bars_are_discarded(self, ingest: ZiplineBundleIngest, tmp_path: Path) -> None:
        """Bars outside 14:30-21:00 UTC on a weekday are discarded."""
        calendar = _MockCalendar()

        # Create bars at 22:00-23:00 UTC on a Wednesday (after market close)
        wednesday_late = pd.Timestamp("2024-01-10 22:00", tz="UTC")
        index = pd.date_range(wednesday_late, periods=12, freq="5min")
        df = pd.DataFrame(
            {
                "open": np.ones(12) * 150,
                "high": np.ones(12) * 151,
                "low": np.ones(12) * 149,
                "close": np.ones(12) * 150.5,
                "volume": np.ones(12) * 500,
            },
            index=index,
        )

        ingest._parquet_store.read = MagicMock(return_value=df)
        sid_map = {"LATE": 0}
        results = list(ingest._minute_data_generator(["LATE"], "STK", sid_map, calendar))

        # All after-hours bars should be discarded
        assert results == []

    def test_property_5_in_session_bars_are_retained(self, ingest: ZiplineBundleIngest, tmp_path: Path) -> None:
        """Bars within 14:30-21:00 UTC on a weekday are retained."""
        calendar = _MockCalendar()

        # Create bars at 15:00-15:55 UTC on a Wednesday (during market hours)
        wednesday_session = pd.Timestamp("2024-01-10 15:00", tz="UTC")
        index = pd.date_range(wednesday_session, periods=12, freq="5min")
        df = pd.DataFrame(
            {
                "open": np.ones(12) * 200,
                "high": np.ones(12) * 201,
                "low": np.ones(12) * 199,
                "close": np.ones(12) * 200.5,
                "volume": np.ones(12) * 2000,
            },
            index=index,
        )

        ingest._parquet_store.read = MagicMock(return_value=df)
        sid_map = {"MID": 0}
        results = list(ingest._minute_data_generator(["MID"], "STK", sid_map, calendar))

        assert len(results) == 1
        _, filtered_df = results[0]
        # All 12 bars should be retained (15:00-15:55 is within 14:30-21:00)
        assert len(filtered_df) == 12


# ---------------------------------------------------------------------------
# Property 6: Streaming Generator Memory Bound
# ---------------------------------------------------------------------------


class TestProperty6StreamingGeneratorMemoryBound:
    """Property 6: Streaming Generator Memory Bound.

    For any list of N symbols, the generator yields one (sid, df) at a time.
    Verify via mock ParquetStore that read() is called sequentially —
    call N is NOT made until yield N-1 has been consumed. No pre-fetching
    or bulk loading.

    # Feature: zipline-bundle-ingest, Property 6: Streaming Generator Memory Bound

    Validates: Req 14.2, 14.3, 5.6
    """

    def test_property_6_daily_generator_reads_sequentially(self, ingest: ZiplineBundleIngest, tmp_path: Path) -> None:
        """Daily generator calls read() for symbol N only after yield N-1 is consumed."""
        symbols = ["AAPL", "GOOG", "MSFT"]
        sid_map = {"AAPL": 0, "GOOG": 1, "MSFT": 2}

        call_log: list[str] = []

        def mock_read(symbol: str, sec_type: str, bar_size: str) -> pd.DataFrame:
            call_log.append(symbol)
            index = pd.date_range("2024-01-01", periods=5, freq="D", tz="UTC")
            return pd.DataFrame(
                {
                    "open": np.ones(5) * 100,
                    "high": np.ones(5) * 101,
                    "low": np.ones(5) * 99,
                    "close": np.ones(5) * 100.5,
                    "volume": np.ones(5) * 1000,
                },
                index=index,
            )

        ingest._parquet_store.read = mock_read

        gen = ingest._daily_data_generator(symbols, "STK", sid_map)

        # Before consuming anything, only the first read should NOT have happened yet
        # (generator is lazy — no calls until first next())
        assert call_log == []

        # Consume first yield
        first = next(gen)
        assert first[0] == 0  # AAPL → SID 0
        assert call_log == ["AAPL"]

        # Consume second yield
        second = next(gen)
        assert second[0] == 1  # GOOG → SID 1
        assert call_log == ["AAPL", "GOOG"]

        # Consume third yield
        third = next(gen)
        assert third[0] == 2  # MSFT → SID 2
        assert call_log == ["AAPL", "GOOG", "MSFT"]

        # Generator exhausted
        with pytest.raises(StopIteration):
            next(gen)

    def test_property_6_minute_generator_reads_sequentially(self, ingest: ZiplineBundleIngest, tmp_path: Path) -> None:
        """Minute generator calls read() for symbol N only after yield N-1 is consumed."""
        calendar = _MockCalendar()
        symbols = ["ES", "NQ", "YM"]
        sid_map = {"ES": 0, "NQ": 1, "YM": 2}

        call_log: list[str] = []

        def mock_read(symbol: str, sec_type: str, bar_size: str) -> pd.DataFrame:
            call_log.append(symbol)
            # Create bars during market hours (15:00 UTC on a Wednesday)
            index = pd.date_range("2024-01-10 15:00", periods=10, freq="5min", tz="UTC")
            return pd.DataFrame(
                {
                    "open": np.ones(10) * 50,
                    "high": np.ones(10) * 51,
                    "low": np.ones(10) * 49,
                    "close": np.ones(10) * 50.5,
                    "volume": np.ones(10) * 500,
                },
                index=index,
            )

        ingest._parquet_store.read = mock_read

        gen = ingest._minute_data_generator(symbols, "FUT", sid_map, calendar)

        # Lazy — no reads yet
        assert call_log == []

        # Consume first
        first = next(gen)
        assert first[0] == 0  # ES → SID 0
        assert call_log == ["ES"]

        # Consume second
        second = next(gen)
        assert second[0] == 1  # NQ → SID 1
        assert call_log == ["ES", "NQ"]

        # Consume third
        third = next(gen)
        assert third[0] == 2  # YM → SID 2
        assert call_log == ["ES", "NQ", "YM"]

    def test_property_6_no_bulk_accumulation(self, ingest: ZiplineBundleIngest, tmp_path: Path) -> None:
        """Generator never holds more than one DataFrame at a time.

        Verified by checking that after consuming each yield, the call count
        matches exactly the number of yields consumed (no ahead-of-time reads).
        """
        symbols = [f"SYM{i:02d}" for i in range(10)]
        sid_map = {sym: i for i, sym in enumerate(sorted(symbols))}

        read_count = [0]

        def mock_read(symbol: str, sec_type: str, bar_size: str) -> pd.DataFrame:
            read_count[0] += 1
            index = pd.date_range("2024-01-01", periods=3, freq="D", tz="UTC")
            return pd.DataFrame(
                {
                    "open": np.ones(3) * 100,
                    "high": np.ones(3) * 101,
                    "low": np.ones(3) * 99,
                    "close": np.ones(3) * 100.5,
                    "volume": np.ones(3) * 1000,
                },
                index=index,
            )

        ingest._parquet_store.read = mock_read

        gen = ingest._daily_data_generator(symbols, "STK", sid_map)

        for expected_count, _ in enumerate(gen, start=1):
            # After each yield, exactly expected_count reads have occurred
            assert read_count[0] == expected_count

        # Total reads = total symbols (no extra pre-fetching)
        assert read_count[0] == 10


# ---------------------------------------------------------------------------
# Property 7: Asset Metadata Date Range Accuracy
# ---------------------------------------------------------------------------


class TestProperty7AssetMetadataDateRangeAccuracy:
    """Property 7: Asset Metadata Date Range Accuracy.

    For any symbol's DataFrame with a UTC DatetimeIndex, the start_date
    recorded in asset metadata must equal the DataFrame's index minimum,
    and the end_date must equal the index maximum.

    # Feature: zipline-bundle-ingest, Property 7: Asset Metadata Date Range Accuracy

    Validates: Req 9.3
    """

    @given(
        n_bars=st.integers(min_value=1, max_value=200),
        start_offset_days=st.integers(min_value=0, max_value=3650),
    )
    @settings(max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property_7_daily_generator_preserves_index_boundaries(
        self,
        n_bars: int,
        start_offset_days: int,
        ingest: ZiplineBundleIngest,
        tmp_path: Path,
    ) -> None:
        """Daily generator yields DataFrames whose index.min/max match original data."""
        start = pd.Timestamp("2010-01-04", tz="UTC") + pd.Timedelta(days=start_offset_days)
        index = pd.bdate_range(start, periods=n_bars, tz="UTC")

        rng = np.random.default_rng(start_offset_days + n_bars)
        df = pd.DataFrame(
            {
                "open": rng.uniform(50, 300, len(index)),
                "high": rng.uniform(50, 300, len(index)),
                "low": rng.uniform(50, 300, len(index)),
                "close": rng.uniform(50, 300, len(index)),
                "volume": rng.uniform(100, 100000, len(index)),
            },
            index=index,
        )

        expected_start = df.index.min()
        expected_end = df.index.max()

        ingest._parquet_store.read = MagicMock(return_value=df)

        sid_map = {"PROP7": 0}
        results = list(ingest._daily_data_generator(["PROP7"], "STK", sid_map))

        assert len(results) == 1
        _, yielded_df = results[0]

        # Property: index boundaries preserved exactly
        assert yielded_df.index.min() == expected_start
        assert yielded_df.index.max() == expected_end

    @given(
        n_bars=st.integers(min_value=1, max_value=500),
        start_hour=st.integers(min_value=14, max_value=20),
        start_minute=st.sampled_from([0, 5, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55]),
    )
    @settings(max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property_7_minute_generator_preserves_filtered_index_boundaries(
        self,
        n_bars: int,
        start_hour: int,
        start_minute: int,
        ingest: ZiplineBundleIngest,
        tmp_path: Path,
    ) -> None:
        """Minute generator preserves index.min/max of the FILTERED DataFrame.

        After calendar alignment, the yielded DataFrame's index boundaries
        match the first and last valid trading minute in the original data.
        """
        calendar = _MockCalendar()

        # Generate minute bars on a Wednesday within market hours (14:30-21:00 UTC)
        base = pd.Timestamp(f"2024-01-10 {start_hour:02d}:{start_minute:02d}", tz="UTC")
        index = pd.date_range(base, periods=n_bars, freq="5min")

        rng = np.random.default_rng(n_bars + start_hour)
        df = pd.DataFrame(
            {
                "open": rng.uniform(50, 300, len(index)),
                "high": rng.uniform(50, 300, len(index)),
                "low": rng.uniform(50, 300, len(index)),
                "close": rng.uniform(50, 300, len(index)),
                "volume": rng.uniform(100, 100000, len(index)),
            },
            index=index,
        )

        ingest._parquet_store.read = MagicMock(return_value=df)
        sid_map = {"MINPROP": 0}
        results = list(ingest._minute_data_generator(["MINPROP"], "STK", sid_map, calendar))

        if len(results) == 0:
            # All bars were outside trading hours — valid (nothing to check)
            return

        _, yielded_df = results[0]

        # Get valid trading minutes to compute expected boundaries
        valid_minutes = calendar.minutes_for_sessions_in_range(
            pd.Timestamp("2024-01-10", tz="UTC"),
            pd.Timestamp(index.max()).normalize(),
        )
        expected_filtered = df.loc[df.index.isin(valid_minutes)]

        # Property: yielded boundaries match the filtered data boundaries
        assert yielded_df.index.min() == expected_filtered.index.min()
        assert yielded_df.index.max() == expected_filtered.index.max()


# ---------------------------------------------------------------------------
# Unit tests — _daily_data_generator
# ---------------------------------------------------------------------------


class TestDailyDataGenerator:
    """Unit tests for _daily_data_generator().

    Validates: Req 4.1, 4.4, 4.7, 7.5, 14.2
    """

    def test_yields_correct_sid_df_tuples_in_sid_order(self, ingest: ZiplineBundleIngest) -> None:
        """Generator yields (sid, df) in SID order matching sid_map."""
        symbols = ["MSFT", "AAPL", "GOOG"]
        sid_map = {"AAPL": 0, "GOOG": 1, "MSFT": 2}

        def mock_read(symbol: str, sec_type: str, bar_size: str) -> pd.DataFrame:
            index = pd.date_range("2024-01-01", periods=3, freq="D", tz="UTC")
            return pd.DataFrame(
                {
                    "open": [100.0] * 3,
                    "high": [101.0] * 3,
                    "low": [99.0] * 3,
                    "close": [100.5] * 3,
                    "volume": [1000.0] * 3,
                },
                index=index,
            )

        ingest._parquet_store.read = mock_read

        results = list(ingest._daily_data_generator(symbols, "STK", sid_map))

        # Yields in input order (symbols list order), not SID order
        assert len(results) == 3
        assert results[0][0] == sid_map["MSFT"]  # 2
        assert results[1][0] == sid_map["AAPL"]  # 0
        assert results[2][0] == sid_map["GOOG"]  # 1

    def test_none_symbols_skipped_with_warning(
        self, ingest: ZiplineBundleIngest, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Symbols returning None from ParquetStore are skipped with WARNING log."""
        symbols = ["AAPL", "MISSING", "GOOG"]
        sid_map = {"AAPL": 0, "GOOG": 1, "MISSING": 2}

        def mock_read(symbol: str, sec_type: str, bar_size: str) -> pd.DataFrame | None:
            if symbol == "MISSING":
                return None
            index = pd.date_range("2024-01-01", periods=3, freq="D", tz="UTC")
            return pd.DataFrame(
                {
                    "open": [100.0] * 3,
                    "high": [101.0] * 3,
                    "low": [99.0] * 3,
                    "close": [100.5] * 3,
                    "volume": [1000.0] * 3,
                },
                index=index,
            )

        ingest._parquet_store.read = mock_read

        with caplog.at_level(logging.WARNING):
            results = list(ingest._daily_data_generator(symbols, "STK", sid_map))

        # Only 2 results (MISSING skipped)
        assert len(results) == 2
        sids = [r[0] for r in results]
        assert sid_map["AAPL"] in sids
        assert sid_map["GOOG"] in sids
        assert sid_map["MISSING"] not in sids

        # WARNING log emitted for MISSING
        assert any(
            "MISSING" in record.message and "None" in record.message and record.levelno == logging.WARNING
            for record in caplog.records
        )

    def test_read_exception_raises_bundle_ingest_error(self, ingest: ZiplineBundleIngest) -> None:
        """ParquetStore.read() exception aborts with BundleIngestError."""
        symbols = ["AAPL", "BAD_SYMBOL"]
        sid_map = {"AAPL": 0, "BAD_SYMBOL": 1}

        call_count = [0]

        def mock_read(symbol: str, sec_type: str, bar_size: str) -> pd.DataFrame:
            call_count[0] += 1
            if symbol == "BAD_SYMBOL":
                raise OSError("disk read error")
            index = pd.date_range("2024-01-01", periods=3, freq="D", tz="UTC")
            return pd.DataFrame(
                {
                    "open": [100.0] * 3,
                    "high": [101.0] * 3,
                    "low": [99.0] * 3,
                    "close": [100.5] * 3,
                    "volume": [1000.0] * 3,
                },
                index=index,
            )

        ingest._parquet_store.read = mock_read

        with pytest.raises(BundleIngestError, match="disk read error"):
            list(ingest._daily_data_generator(symbols, "STK", sid_map))

    def test_debug_progress_log_emitted_per_symbol(
        self, ingest: ZiplineBundleIngest, caplog: pytest.LogCaptureFixture
    ) -> None:
        """DEBUG log 'Processing symbol N/M: SYM' emitted for each symbol."""
        symbols = ["AAPL", "MSFT"]
        sid_map = {"AAPL": 0, "MSFT": 1}

        def mock_read(symbol: str, sec_type: str, bar_size: str) -> pd.DataFrame:
            index = pd.date_range("2024-01-01", periods=2, freq="D", tz="UTC")
            return pd.DataFrame(
                {
                    "open": [100.0] * 2,
                    "high": [101.0] * 2,
                    "low": [99.0] * 2,
                    "close": [100.5] * 2,
                    "volume": [1000.0] * 2,
                },
                index=index,
            )

        ingest._parquet_store.read = mock_read

        with caplog.at_level(logging.DEBUG):
            list(ingest._daily_data_generator(symbols, "STK", sid_map))

        debug_msgs = [r.message for r in caplog.records if r.levelno == logging.DEBUG]
        assert any("1/2" in msg and "AAPL" in msg for msg in debug_msgs)
        assert any("2/2" in msg and "MSFT" in msg for msg in debug_msgs)

    def test_empty_symbols_list_yields_nothing(self, ingest: ZiplineBundleIngest) -> None:
        """Empty symbol list produces no yields."""
        results = list(ingest._daily_data_generator([], "STK", {}))
        assert results == []


# ---------------------------------------------------------------------------
# Unit tests — _minute_data_generator
# ---------------------------------------------------------------------------


class TestMinuteDataGenerator:
    """Unit tests for _minute_data_generator().

    Validates: Req 5.1, 5.5, 5.8, 7.5, 14.2
    """

    def test_filters_out_of_session_bars(self, ingest: ZiplineBundleIngest) -> None:
        """Bars outside trading hours are filtered out."""
        calendar = _MockCalendar()
        symbols = ["SPY"]
        sid_map = {"SPY": 0}

        # Mix of in-session (15:00 UTC) and out-of-session (23:00 UTC) bars
        in_session = pd.date_range("2024-01-10 15:00", periods=5, freq="5min", tz="UTC")
        out_session = pd.date_range("2024-01-10 23:00", periods=5, freq="5min", tz="UTC")
        full_index = in_session.append(out_session)

        df = pd.DataFrame(
            {
                "open": np.ones(10) * 100,
                "high": np.ones(10) * 101,
                "low": np.ones(10) * 99,
                "close": np.ones(10) * 100.5,
                "volume": np.ones(10) * 1000,
            },
            index=full_index,
        )

        ingest._parquet_store.read = MagicMock(return_value=df)

        results = list(ingest._minute_data_generator(symbols, "STK", sid_map, calendar))

        assert len(results) == 1
        _, filtered_df = results[0]
        # Only the 5 in-session bars should remain
        assert len(filtered_df) == 5
        assert all(ts.hour >= 14 and ts.hour < 21 for ts in filtered_df.index)

    def test_warning_log_includes_discard_count(
        self, ingest: ZiplineBundleIngest, caplog: pytest.LogCaptureFixture
    ) -> None:
        """WARNING log includes aggregate count of discarded bars."""
        calendar = _MockCalendar()
        symbols = ["QQQ"]
        sid_map = {"QQQ": 0}

        # 3 in-session + 7 out-of-session
        in_session = pd.date_range("2024-01-10 15:00", periods=3, freq="5min", tz="UTC")
        out_session = pd.date_range("2024-01-10 22:00", periods=7, freq="5min", tz="UTC")
        full_index = in_session.append(out_session)

        df = pd.DataFrame(
            {
                "open": np.ones(10) * 200,
                "high": np.ones(10) * 201,
                "low": np.ones(10) * 199,
                "close": np.ones(10) * 200.5,
                "volume": np.ones(10) * 5000,
            },
            index=full_index,
        )

        ingest._parquet_store.read = MagicMock(return_value=df)

        with caplog.at_level(logging.WARNING):
            list(ingest._minute_data_generator(symbols, "STK", sid_map, calendar))

        warning_msgs = [r.message for r in caplog.records if r.levelno == logging.WARNING]
        assert any("discarded 7" in msg and "QQQ" in msg for msg in warning_msgs)

    def test_none_symbols_skipped_with_warning(
        self, ingest: ZiplineBundleIngest, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Symbols returning None are skipped with WARNING log."""
        calendar = _MockCalendar()
        symbols = ["EXIST", "GONE"]
        sid_map = {"EXIST": 0, "GONE": 1}

        def mock_read(symbol: str, sec_type: str, bar_size: str) -> pd.DataFrame | None:
            if symbol == "GONE":
                return None
            index = pd.date_range("2024-01-10 15:00", periods=5, freq="5min", tz="UTC")
            return pd.DataFrame(
                {
                    "open": np.ones(5) * 100,
                    "high": np.ones(5) * 101,
                    "low": np.ones(5) * 99,
                    "close": np.ones(5) * 100.5,
                    "volume": np.ones(5) * 1000,
                },
                index=index,
            )

        ingest._parquet_store.read = mock_read

        with caplog.at_level(logging.WARNING):
            results = list(ingest._minute_data_generator(symbols, "STK", sid_map, calendar))

        assert len(results) == 1
        assert results[0][0] == 0  # EXIST

        assert any("GONE" in r.message and "None" in r.message and r.levelno == logging.WARNING for r in caplog.records)

    def test_read_exception_raises_bundle_ingest_error(self, ingest: ZiplineBundleIngest) -> None:
        """ParquetStore.read() exception aborts with BundleIngestError."""
        calendar = _MockCalendar()
        symbols = ["FAIL"]
        sid_map = {"FAIL": 0}

        def mock_read(symbol: str, sec_type: str, bar_size: str) -> pd.DataFrame:
            raise OSError("corrupted parquet file")

        ingest._parquet_store.read = mock_read

        with pytest.raises(BundleIngestError, match="corrupted parquet file"):
            list(ingest._minute_data_generator(symbols, "STK", sid_map, calendar))

    def test_debug_progress_log_emitted(self, ingest: ZiplineBundleIngest, caplog: pytest.LogCaptureFixture) -> None:
        """DEBUG progress log emitted per symbol."""
        calendar = _MockCalendar()
        symbols = ["A", "B", "C"]
        sid_map = {"A": 0, "B": 1, "C": 2}

        def mock_read(symbol: str, sec_type: str, bar_size: str) -> pd.DataFrame:
            index = pd.date_range("2024-01-10 15:00", periods=3, freq="5min", tz="UTC")
            return pd.DataFrame(
                {
                    "open": np.ones(3) * 100,
                    "high": np.ones(3) * 101,
                    "low": np.ones(3) * 99,
                    "close": np.ones(3) * 100.5,
                    "volume": np.ones(3) * 1000,
                },
                index=index,
            )

        ingest._parquet_store.read = mock_read

        with caplog.at_level(logging.DEBUG):
            list(ingest._minute_data_generator(symbols, "STK", sid_map, calendar))

        debug_msgs = [r.message for r in caplog.records if r.levelno == logging.DEBUG]
        assert any("1/3" in msg for msg in debug_msgs)
        assert any("2/3" in msg for msg in debug_msgs)
        assert any("3/3" in msg for msg in debug_msgs)

    def test_all_bars_discarded_skips_symbol(
        self, ingest: ZiplineBundleIngest, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Symbol with all bars outside session hours is skipped entirely."""
        calendar = _MockCalendar()
        symbols = ["AFTERHOURS"]
        sid_map = {"AFTERHOURS": 0}

        # All bars at 23:00 UTC — outside market hours
        index = pd.date_range("2024-01-10 23:00", periods=10, freq="5min", tz="UTC")
        df = pd.DataFrame(
            {
                "open": np.ones(10) * 100,
                "high": np.ones(10) * 101,
                "low": np.ones(10) * 99,
                "close": np.ones(10) * 100.5,
                "volume": np.ones(10) * 1000,
            },
            index=index,
        )

        ingest._parquet_store.read = MagicMock(return_value=df)

        with caplog.at_level(logging.WARNING):
            results = list(ingest._minute_data_generator(symbols, "STK", sid_map, calendar))

        assert results == []
        assert any("all bars discarded" in r.message for r in caplog.records)

    def test_uses_configured_base_bar_interval(self, tmp_path: Path) -> None:
        """Minute generator reads with self._base_bar_interval, not hardcoded '5 mins'."""
        mock_store = MagicMock()
        ingest = _create_ingest(mock_store, tmp_path, base_bar_interval="1 min")

        calendar = _MockCalendar()
        symbols = ["TEST"]
        sid_map = {"TEST": 0}

        index = pd.date_range("2024-01-10 15:00", periods=5, freq="1min", tz="UTC")
        df = pd.DataFrame(
            {
                "open": np.ones(5) * 100,
                "high": np.ones(5) * 101,
                "low": np.ones(5) * 99,
                "close": np.ones(5) * 100.5,
                "volume": np.ones(5) * 1000,
            },
            index=index,
        )
        mock_store.read = MagicMock(return_value=df)

        list(ingest._minute_data_generator(symbols, "STK", sid_map, calendar))

        # Verify read was called with "1 min" (the configured interval)
        mock_store.read.assert_called_once_with("TEST", "STK", "1 min")


# ---------------------------------------------------------------------------
# Unit tests — ingest_daily_bundle
# ---------------------------------------------------------------------------


class TestIngestDailyBundle:
    """Unit tests for ingest_daily_bundle().

    Validates: Req 3.1, 4.1, 4.7, 4.8, 9.1, 9.3, 10.2
    """

    def _setup_zipline_mocks(self) -> dict[str, MagicMock]:
        """Create mock Zipline modules for deferred import patching."""
        mock_writer = MagicMock()
        # Make writer.write() actually consume the generator (to trigger bars_written counting)
        mock_writer.write = MagicMock(side_effect=lambda gen: list(gen))

        mock_bcolz_daily = MagicMock()
        mock_bcolz_daily.BcolzDailyBarWriter = MagicMock(return_value=mock_writer)

        mock_assets = MagicMock()
        mock_asset_db_writer = MagicMock()
        mock_assets.AssetDBWriter = MagicMock(return_value=mock_asset_db_writer)

        mock_bundles = MagicMock()
        mock_bundles.register = MagicMock()

        mock_zipline = MagicMock()
        mock_zipline.data = MagicMock()
        mock_zipline.data.bcolz_daily_bars = mock_bcolz_daily
        mock_zipline.data.bundles = mock_bundles
        mock_zipline.assets = mock_assets

        return {
            "zipline": mock_zipline,
            "zipline.data": mock_zipline.data,
            "zipline.data.bcolz_daily_bars": mock_bcolz_daily,
            "zipline.data.bundles": mock_bundles,
            "zipline.assets": mock_assets,
            "writer": mock_writer,
            "asset_db_writer": mock_asset_db_writer,
            "register": mock_bundles.register,
        }

    def test_happy_path_returns_correct_summary(self, ingest: ZiplineBundleIngest, tmp_path: Path) -> None:
        """Successful ingest returns summary with correct keys and counts."""
        mocks = self._setup_zipline_mocks()

        # Setup: ParquetStore returns symbols and data
        ingest._parquet_store.list_symbols = MagicMock(return_value=["AAPL", "MSFT"])
        index = pd.date_range("2024-01-02", periods=10, freq="B", tz="UTC")
        df = pd.DataFrame(
            {
                "open": np.ones(10) * 150,
                "high": np.ones(10) * 151,
                "low": np.ones(10) * 149,
                "close": np.ones(10) * 150.5,
                "volume": np.ones(10) * 5000,
            },
            index=index,
        )
        ingest._parquet_store.read = MagicMock(return_value=df)

        # Mock calendar
        mock_calendar = MagicMock()
        mock_calendar.first_session = pd.Timestamp("2020-01-02", tz="UTC")
        mock_calendar.last_session = pd.Timestamp("2025-01-02", tz="UTC")
        mock_calendar.sessions_in_range = MagicMock(return_value=pd.bdate_range("2020-01-02", "2025-01-02", tz="UTC"))
        ingest._calendar_getter = MagicMock(return_value=mock_calendar)

        original_import = __builtins__.__import__ if hasattr(__builtins__, "__import__") else __import__

        def fake_import(name: str, *args: object, **kwargs: object) -> object:
            if name == "zipline.data.bcolz_daily_bars":
                return mocks["zipline.data.bcolz_daily_bars"]
            if name == "zipline.assets":
                return mocks["zipline.assets"]
            if name == "zipline.data.bundles":
                return mocks["zipline.data.bundles"]
            return original_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=fake_import):
            result = ingest.ingest_daily_bundle("ibkr_stk")

        assert set(result.keys()) == {"symbols_processed", "bars_written", "date_range", "elapsed_seconds"}
        assert result["symbols_processed"] == 2
        assert result["bars_written"] == 20  # 2 symbols x 10 bars
        assert result["date_range"] is not None
        assert isinstance(result["elapsed_seconds"], float)

    def test_zero_valid_symbols_raises_bundle_ingest_error(self, ingest: ZiplineBundleIngest, tmp_path: Path) -> None:
        """Zero valid symbols after filtering raises BundleIngestError (R4.8)."""
        ingest._parquet_store.list_symbols = MagicMock(return_value=[])

        with pytest.raises(BundleIngestError, match="Zero valid symbols"):
            ingest.ingest_daily_bundle("ibkr_stk")

    def test_parquet_read_exception_aborts_bundle(self, ingest: ZiplineBundleIngest, tmp_path: Path) -> None:
        """ParquetStore.read() exception aborts — no partial write visible."""
        mocks = self._setup_zipline_mocks()

        ingest._parquet_store.list_symbols = MagicMock(return_value=["AAPL", "FAIL"])

        call_count = [0]

        def mock_read(symbol: str, sec_type: str, bar_size: str) -> pd.DataFrame:
            call_count[0] += 1
            if symbol == "FAIL":
                raise OSError("disk error")
            index = pd.date_range("2024-01-02", periods=5, freq="B", tz="UTC")
            return pd.DataFrame(
                {
                    "open": np.ones(5) * 100,
                    "high": np.ones(5) * 101,
                    "low": np.ones(5) * 99,
                    "close": np.ones(5) * 100.5,
                    "volume": np.ones(5) * 1000,
                },
                index=index,
            )

        ingest._parquet_store.read = mock_read

        mock_calendar = MagicMock()
        mock_calendar.first_session = pd.Timestamp("2020-01-02", tz="UTC")
        mock_calendar.last_session = pd.Timestamp("2025-01-02", tz="UTC")
        mock_calendar.sessions_in_range = MagicMock(return_value=pd.bdate_range("2020-01-02", "2025-01-02", tz="UTC"))
        ingest._calendar_getter = MagicMock(return_value=mock_calendar)

        original_import = __builtins__.__import__ if hasattr(__builtins__, "__import__") else __import__

        def fake_import(name: str, *args: object, **kwargs: object) -> object:
            if name in ("zipline.data.bcolz_daily_bars", "zipline.assets", "zipline.data.bundles"):
                return mocks.get(name, MagicMock())
            return original_import(name, *args, **kwargs)

        with (
            patch("builtins.__import__", side_effect=fake_import),
            pytest.raises(BundleIngestError, match="disk error"),
        ):
            ingest.ingest_daily_bundle("ibkr_stk")

    def test_none_symbols_skipped_in_summary(self, ingest: ZiplineBundleIngest, tmp_path: Path) -> None:
        """Symbols returning None are skipped but valid ones are still processed."""
        mocks = self._setup_zipline_mocks()

        ingest._parquet_store.list_symbols = MagicMock(return_value=["AAPL", "MISSING", "GOOG"])

        def mock_read(symbol: str, sec_type: str, bar_size: str) -> pd.DataFrame | None:
            if symbol == "MISSING":
                return None
            index = pd.date_range("2024-01-02", periods=5, freq="B", tz="UTC")
            return pd.DataFrame(
                {
                    "open": np.ones(5) * 100,
                    "high": np.ones(5) * 101,
                    "low": np.ones(5) * 99,
                    "close": np.ones(5) * 100.5,
                    "volume": np.ones(5) * 1000,
                },
                index=index,
            )

        ingest._parquet_store.read = mock_read

        mock_calendar = MagicMock()
        mock_calendar.first_session = pd.Timestamp("2020-01-02", tz="UTC")
        mock_calendar.last_session = pd.Timestamp("2025-01-02", tz="UTC")
        mock_calendar.sessions_in_range = MagicMock(return_value=pd.bdate_range("2020-01-02", "2025-01-02", tz="UTC"))
        ingest._calendar_getter = MagicMock(return_value=mock_calendar)

        original_import = __builtins__.__import__ if hasattr(__builtins__, "__import__") else __import__

        def fake_import(name: str, *args: object, **kwargs: object) -> object:
            if name in ("zipline.data.bcolz_daily_bars", "zipline.assets", "zipline.data.bundles"):
                return mocks.get(name, MagicMock())
            return original_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=fake_import):
            result = ingest.ingest_daily_bundle("ibkr_stk")

        # 3 valid symbols in list, MISSING skipped → only 2 symbols produced bars
        assert result["symbols_processed"] == 3
        assert result["bars_written"] == 10  # 2 symbols x 5 bars

    def test_info_logs_at_start_and_completion(
        self, ingest: ZiplineBundleIngest, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """INFO logs emitted at start and completion with [SYSTEM.DATA] domain."""
        mocks = self._setup_zipline_mocks()

        ingest._parquet_store.list_symbols = MagicMock(return_value=["SPY"])
        index = pd.date_range("2024-01-02", periods=3, freq="B", tz="UTC")
        df = pd.DataFrame(
            {
                "open": np.ones(3) * 400,
                "high": np.ones(3) * 401,
                "low": np.ones(3) * 399,
                "close": np.ones(3) * 400.5,
                "volume": np.ones(3) * 10000,
            },
            index=index,
        )
        ingest._parquet_store.read = MagicMock(return_value=df)

        mock_calendar = MagicMock()
        mock_calendar.first_session = pd.Timestamp("2020-01-02", tz="UTC")
        mock_calendar.last_session = pd.Timestamp("2025-01-02", tz="UTC")
        mock_calendar.sessions_in_range = MagicMock(return_value=pd.bdate_range("2020-01-02", "2025-01-02", tz="UTC"))
        ingest._calendar_getter = MagicMock(return_value=mock_calendar)

        original_import = __builtins__.__import__ if hasattr(__builtins__, "__import__") else __import__

        def fake_import(name: str, *args: object, **kwargs: object) -> object:
            if name in ("zipline.data.bcolz_daily_bars", "zipline.assets", "zipline.data.bundles"):
                return mocks.get(name, MagicMock())
            return original_import(name, *args, **kwargs)

        with (
            patch("builtins.__import__", side_effect=fake_import),
            caplog.at_level(logging.INFO),
        ):
            ingest.ingest_daily_bundle("ibkr_stk")

        info_msgs = [r.message for r in caplog.records if r.levelno == logging.INFO]
        assert any("starting" in msg and "ibkr_stk" in msg for msg in info_msgs)
        assert any("completed" in msg and "ibkr_stk" in msg for msg in info_msgs)


# ---------------------------------------------------------------------------
# Unit tests — ingest_minute_bundle
# ---------------------------------------------------------------------------


class TestIngestMinuteBundle:
    """Unit tests for ingest_minute_bundle().

    Validates: Req 3.1, 5.8, 5.9, 9.1, 9.3, 10.2
    """

    def _setup_zipline_mocks(self) -> dict[str, MagicMock]:
        """Create mock Zipline modules for deferred import patching."""
        mock_writer = MagicMock()
        # Make writer.write() actually consume the generator
        mock_writer.write = MagicMock(side_effect=lambda gen: list(gen))

        mock_bcolz_minute = MagicMock()
        mock_bcolz_minute.BcolzMinuteBarWriter = MagicMock(return_value=mock_writer)

        mock_assets = MagicMock()
        mock_asset_db_writer = MagicMock()
        mock_assets.AssetDBWriter = MagicMock(return_value=mock_asset_db_writer)

        mock_bundles = MagicMock()
        mock_bundles.register = MagicMock()

        return {
            "zipline.data.bcolz_minute_bars": mock_bcolz_minute,
            "zipline.data.bundles": mock_bundles,
            "zipline.assets": mock_assets,
            "writer": mock_writer,
            "asset_db_writer": mock_asset_db_writer,
            "register": mock_bundles.register,
        }

    def test_happy_path_returns_correct_summary(self, ingest: ZiplineBundleIngest, tmp_path: Path) -> None:
        """Successful minute ingest returns summary with correct keys and counts."""
        mocks = self._setup_zipline_mocks()

        ingest._parquet_store.list_symbols = MagicMock(return_value=["AAPL"])
        # Create bars during market hours (15:00 UTC on a Wednesday)
        index = pd.date_range("2024-01-10 15:00", periods=20, freq="5min", tz="UTC")
        df = pd.DataFrame(
            {
                "open": np.ones(20) * 150,
                "high": np.ones(20) * 151,
                "low": np.ones(20) * 149,
                "close": np.ones(20) * 150.5,
                "volume": np.ones(20) * 5000,
            },
            index=index,
        )
        ingest._parquet_store.read = MagicMock(return_value=df)

        # Use our _MockCalendar for minute filtering
        mock_calendar = _MockCalendar()
        ingest._calendar_getter = MagicMock(return_value=mock_calendar)

        original_import = __builtins__.__import__ if hasattr(__builtins__, "__import__") else __import__

        def fake_import(name: str, *args: object, **kwargs: object) -> object:
            if name in ("zipline.data.bcolz_minute_bars", "zipline.assets", "zipline.data.bundles"):
                return mocks.get(name, MagicMock())
            return original_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=fake_import):
            result = ingest.ingest_minute_bundle("ibkr_stk")

        assert set(result.keys()) == {"symbols_processed", "bars_written", "date_range", "elapsed_seconds"}
        assert result["symbols_processed"] == 1
        assert result["bars_written"] == 20  # All within market hours
        assert isinstance(result["elapsed_seconds"], float)

    def test_zero_valid_symbols_raises_bundle_ingest_error(self, ingest: ZiplineBundleIngest, tmp_path: Path) -> None:
        """Zero valid symbols after filtering raises BundleIngestError (R5.9)."""
        ingest._parquet_store.list_symbols = MagicMock(return_value=[])

        with pytest.raises(BundleIngestError, match="Zero valid symbols"):
            ingest.ingest_minute_bundle("ibkr_stk")

    def test_parquet_read_exception_aborts_bundle(self, ingest: ZiplineBundleIngest, tmp_path: Path) -> None:
        """ParquetStore.read() exception aborts entire minute bundle."""
        mocks = self._setup_zipline_mocks()

        ingest._parquet_store.list_symbols = MagicMock(return_value=["FAIL"])

        def mock_read(symbol: str, sec_type: str, bar_size: str) -> pd.DataFrame:
            raise OSError("corrupted file")

        ingest._parquet_store.read = mock_read

        mock_calendar = _MockCalendar()
        ingest._calendar_getter = MagicMock(return_value=mock_calendar)

        original_import = __builtins__.__import__ if hasattr(__builtins__, "__import__") else __import__

        def fake_import(name: str, *args: object, **kwargs: object) -> object:
            if name in ("zipline.data.bcolz_minute_bars", "zipline.assets", "zipline.data.bundles"):
                return mocks.get(name, MagicMock())
            return original_import(name, *args, **kwargs)

        with (
            patch("builtins.__import__", side_effect=fake_import),
            pytest.raises(BundleIngestError, match="corrupted file"),
        ):
            ingest.ingest_minute_bundle("ibkr_stk")

    def test_info_logs_at_start_and_completion(
        self, ingest: ZiplineBundleIngest, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """INFO logs emitted at start and completion."""
        mocks = self._setup_zipline_mocks()

        ingest._parquet_store.list_symbols = MagicMock(return_value=["ES"])
        index = pd.date_range("2024-01-10 15:00", periods=5, freq="5min", tz="UTC")
        df = pd.DataFrame(
            {
                "open": np.ones(5) * 50,
                "high": np.ones(5) * 51,
                "low": np.ones(5) * 49,
                "close": np.ones(5) * 50.5,
                "volume": np.ones(5) * 500,
            },
            index=index,
        )
        ingest._parquet_store.read = MagicMock(return_value=df)

        mock_calendar = _MockCalendar()
        ingest._calendar_getter = MagicMock(return_value=mock_calendar)

        original_import = __builtins__.__import__ if hasattr(__builtins__, "__import__") else __import__

        def fake_import(name: str, *args: object, **kwargs: object) -> object:
            if name in ("zipline.data.bcolz_minute_bars", "zipline.assets", "zipline.data.bundles"):
                return mocks.get(name, MagicMock())
            return original_import(name, *args, **kwargs)

        with (
            patch("builtins.__import__", side_effect=fake_import),
            caplog.at_level(logging.INFO),
        ):
            ingest.ingest_minute_bundle("ibkr_fut")

        info_msgs = [r.message for r in caplog.records if r.levelno == logging.INFO]
        assert any("starting" in msg and "ibkr_fut" in msg for msg in info_msgs)
        assert any("completed" in msg and "ibkr_fut" in msg for msg in info_msgs)

    def test_summary_dict_has_correct_keys(self, ingest: ZiplineBundleIngest, tmp_path: Path) -> None:
        """Result dict always contains the 4 required keys."""
        mocks = self._setup_zipline_mocks()

        ingest._parquet_store.list_symbols = MagicMock(return_value=["NQ"])
        index = pd.date_range("2024-01-10 15:00", periods=3, freq="5min", tz="UTC")
        df = pd.DataFrame(
            {
                "open": np.ones(3) * 100,
                "high": np.ones(3) * 101,
                "low": np.ones(3) * 99,
                "close": np.ones(3) * 100.5,
                "volume": np.ones(3) * 1000,
            },
            index=index,
        )
        ingest._parquet_store.read = MagicMock(return_value=df)

        mock_calendar = _MockCalendar()
        ingest._calendar_getter = MagicMock(return_value=mock_calendar)

        original_import = __builtins__.__import__ if hasattr(__builtins__, "__import__") else __import__

        def fake_import(name: str, *args: object, **kwargs: object) -> object:
            if name in ("zipline.data.bcolz_minute_bars", "zipline.assets", "zipline.data.bundles"):
                return mocks.get(name, MagicMock())
            return original_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=fake_import):
            result = ingest.ingest_minute_bundle("ibkr_fut")

        assert set(result.keys()) == {"symbols_processed", "bars_written", "date_range", "elapsed_seconds"}


# ---------------------------------------------------------------------------
# Unit tests — Constructor
# ---------------------------------------------------------------------------


class TestConstructor:
    """Unit tests for ZiplineBundleIngest constructor.

    Validates: Req 7.1, 10.4, 12.4
    """

    def test_constructor_stores_parquet_store(self, ingest: ZiplineBundleIngest) -> None:
        """Constructor stores the injected ParquetStore instance."""
        assert ingest._parquet_store is not None
        assert isinstance(ingest._parquet_store, MagicMock)

    def test_constructor_stores_project_root(self, ingest: ZiplineBundleIngest, tmp_path: Path) -> None:
        """Constructor stores the project_root Path."""
        assert str(ingest._project_root) == str(tmp_path)

    def test_constructor_stores_base_bar_interval(self, ingest: ZiplineBundleIngest) -> None:
        """Constructor stores the configured base_bar_interval."""
        assert ingest._base_bar_interval == "5 mins"

    def test_constructor_calls_resolve_calendar_getter(self, tmp_path: Path) -> None:
        """Constructor calls _resolve_calendar_getter() and stores result on self."""
        mock_store = MagicMock()
        mock_get_calendar = MagicMock(return_value="mock_calendar_instance")

        original_import = __builtins__.__import__ if hasattr(__builtins__, "__import__") else __import__

        def fake_import(name: str, *args: object, **kwargs: object) -> object:
            if name == "exchange_calendars":
                mock_ec = MagicMock()
                mock_ec.get_calendar = mock_get_calendar
                return mock_ec
            return original_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=fake_import):
            instance = ZiplineBundleIngest(
                parquet_store=mock_store,
                project_root=tmp_path,
            )

        # _calendar_getter should be the get_calendar function from the mock
        assert instance._calendar_getter is mock_get_calendar

    def test_constructor_default_base_bar_interval(self, tmp_path: Path) -> None:
        """Default base_bar_interval is '5 mins' when not specified."""
        instance = _create_ingest(MagicMock(), tmp_path)
        assert instance._base_bar_interval == "5 mins"

    def test_constructor_custom_base_bar_interval(self, tmp_path: Path) -> None:
        """Custom base_bar_interval is stored correctly."""
        instance = _create_ingest(MagicMock(), tmp_path, base_bar_interval="1 min")
        assert instance._base_bar_interval == "1 min"


# ---------------------------------------------------------------------------
# Unit tests — refresh()
# ---------------------------------------------------------------------------


class TestRefresh:
    """Unit tests for refresh() orchestration method.

    Validates: Req 7.1, 7.3, 7.4, 10.2, 10.4, 12.4, 13.4
    """

    def test_refresh_all_bundles_calls_daily_and_minute_for_each(self, ingest: ZiplineBundleIngest) -> None:
        """refresh() with no filter invokes ingest_daily + ingest_minute for all 3 sec_types."""
        daily_summary = {"symbols_processed": 5, "bars_written": 100, "date_range": None, "elapsed_seconds": 1.0}
        minute_summary = {"symbols_processed": 5, "bars_written": 500, "date_range": None, "elapsed_seconds": 2.0}

        ingest.ingest_daily_bundle = MagicMock(return_value=daily_summary)
        ingest.ingest_minute_bundle = MagicMock(return_value=minute_summary)
        ingest._check_zipline_imports = MagicMock()

        result = ingest.refresh()

        # Should call daily + minute for each of the 3 bundles in _BUNDLE_CONFIG
        assert ingest.ingest_daily_bundle.call_count == 3
        assert ingest.ingest_minute_bundle.call_count == 3

        # Summary aggregation
        assert result["bundles_rebuilt"] == 3
        assert result["total_symbols"] == 30  # 3 bundles x (5 daily + 5 minute)
        assert result["total_bars"] == 1800  # 3 bundles x (100 daily + 500 minute)

    def test_refresh_sec_type_stk_only_rebuilds_ibkr_stk(self, ingest: ZiplineBundleIngest) -> None:
        """refresh(sec_type='STK') only rebuilds ibkr_stk bundle."""
        daily_summary = {"symbols_processed": 2, "bars_written": 50, "date_range": None, "elapsed_seconds": 0.5}
        minute_summary = {"symbols_processed": 2, "bars_written": 200, "date_range": None, "elapsed_seconds": 1.0}

        ingest.ingest_daily_bundle = MagicMock(return_value=daily_summary)
        ingest.ingest_minute_bundle = MagicMock(return_value=minute_summary)
        ingest._check_zipline_imports = MagicMock()

        result = ingest.refresh(sec_type="STK")

        # Only ibkr_stk should be rebuilt
        ingest.ingest_daily_bundle.assert_called_once_with("ibkr_stk")
        ingest.ingest_minute_bundle.assert_called_once_with("ibkr_stk")
        assert result["bundles_rebuilt"] == 1

    def test_refresh_sec_type_fut_only_rebuilds_ibkr_fut(self, ingest: ZiplineBundleIngest) -> None:
        """refresh(sec_type='FUT') only rebuilds ibkr_fut bundle."""
        daily_summary = {"symbols_processed": 3, "bars_written": 75, "date_range": None, "elapsed_seconds": 0.3}
        minute_summary = {"symbols_processed": 3, "bars_written": 300, "date_range": None, "elapsed_seconds": 0.8}

        ingest.ingest_daily_bundle = MagicMock(return_value=daily_summary)
        ingest.ingest_minute_bundle = MagicMock(return_value=minute_summary)
        ingest._check_zipline_imports = MagicMock()

        result = ingest.refresh(sec_type="FUT")

        ingest.ingest_daily_bundle.assert_called_once_with("ibkr_fut")
        ingest.ingest_minute_bundle.assert_called_once_with("ibkr_fut")
        assert result["bundles_rebuilt"] == 1

    def test_refresh_bundle_ingest_error_propagates_uncaught(self, ingest: ZiplineBundleIngest) -> None:
        """BundleIngestError from ingest_daily_bundle propagates through refresh() (R13.4)."""
        ingest.ingest_daily_bundle = MagicMock(side_effect=BundleIngestError("zero symbols for ibkr_stk"))
        ingest._check_zipline_imports = MagicMock()

        with pytest.raises(BundleIngestError, match="zero symbols for ibkr_stk"):
            ingest.refresh()

    def test_refresh_zipline_compatibility_error_propagates_uncaught(self, ingest: ZiplineBundleIngest) -> None:
        """ZiplineCompatibilityError from _check_zipline_imports propagates (R13.4)."""
        ingest._check_zipline_imports = MagicMock(side_effect=ZiplineCompatibilityError("zipline not installed"))

        with pytest.raises(ZiplineCompatibilityError, match="zipline not installed"):
            ingest.refresh()

    def test_refresh_summary_has_correct_keys(self, ingest: ZiplineBundleIngest) -> None:
        """Return dict has exactly the 4 required keys."""
        daily_summary = {"symbols_processed": 1, "bars_written": 10, "date_range": None, "elapsed_seconds": 0.1}
        minute_summary = {"symbols_processed": 1, "bars_written": 50, "date_range": None, "elapsed_seconds": 0.2}

        ingest.ingest_daily_bundle = MagicMock(return_value=daily_summary)
        ingest.ingest_minute_bundle = MagicMock(return_value=minute_summary)
        ingest._check_zipline_imports = MagicMock()

        result = ingest.refresh()

        assert set(result.keys()) == {"bundles_rebuilt", "total_symbols", "total_bars", "elapsed_seconds"}

    def test_refresh_info_logging_at_start_and_completion(
        self, ingest: ZiplineBundleIngest, caplog: pytest.LogCaptureFixture
    ) -> None:
        """INFO logs emitted at start and completion with [SYSTEM.DATA] domain."""
        daily_summary = {"symbols_processed": 1, "bars_written": 10, "date_range": None, "elapsed_seconds": 0.1}
        minute_summary = {"symbols_processed": 1, "bars_written": 50, "date_range": None, "elapsed_seconds": 0.2}

        ingest.ingest_daily_bundle = MagicMock(return_value=daily_summary)
        ingest.ingest_minute_bundle = MagicMock(return_value=minute_summary)
        ingest._check_zipline_imports = MagicMock()

        with caplog.at_level(logging.INFO):
            ingest.refresh()

        info_msgs = [r.message for r in caplog.records if r.levelno == logging.INFO]
        assert any("starting" in msg for msg in info_msgs)
        assert any("completed" in msg for msg in info_msgs)

    def test_refresh_no_asyncio_or_threading_in_module(self) -> None:
        """Module must not use asyncio or threading (R12.4)."""
        import src.backtest.zipline_bundle_ingest as module

        module_attrs = dir(module)
        assert "asyncio" not in module_attrs
        assert "threading" not in module_attrs


# ---------------------------------------------------------------------------
# Integration test — Import Isolation
# ---------------------------------------------------------------------------


class TestImportIsolation:
    """Integration test verifying import isolation for ZiplineBundleIngest.

    Verifies that importing the module via src.backtest does not pull in
    live execution, dashboard, notification, or Zipline dependencies.

    # Feature: zipline-bundle-ingest, Import Isolation

    Validates: Req 8.1, 8.2, 8.3, 10.6, 12.1, 12.2, 12.3, 12.4
    """

    def test_import_isolation_from_src_backtest_succeeds(self) -> None:
        """'from src.backtest import ZiplineBundleIngest' succeeds without zipline."""
        from src.backtest import ZiplineBundleIngest as ZiplineBundleIngestViaPackage

        assert ZiplineBundleIngestViaPackage is not None

    def test_import_isolation_no_src_live_modules(self) -> None:
        """No src.live modules imported transitively."""
        live_modules = [key for key in sys.modules if key.startswith("src.live")]
        assert live_modules == [], f"src.live modules should not be loaded: {live_modules}"

    def test_import_isolation_no_src_dashboard_modules(self) -> None:
        """No src.dashboard modules imported transitively by zipline_bundle_ingest.

        Note: ``src.dashboard.*`` modules may be present in ``sys.modules``
        when other test files (e.g. ``test_position_routes.py``) are collected
        in the same session.  This is a test-ordering artifact, not a real
        import boundary violation.  The ``lint-imports`` contract
        ``backtest must not import gateway or execution`` enforces the
        architectural boundary independently.  Skipped when dashboard
        modules are already loaded from other tests.
        """
        dashboard_modules = [key for key in sys.modules if key.startswith("src.dashboard")]
        # If dashboard modules are loaded, verify they aren't from our module's import chain
        # by doing an AST check instead of a sys.modules check
        if dashboard_modules:
            import ast
            from pathlib import Path

            source_path = Path("src/backtest/zipline_bundle_ingest.py")
            tree = ast.parse(source_path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module is not None:
                    assert not node.module.startswith("src.dashboard"), (
                        f"zipline_bundle_ingest.py imports src.dashboard: {node.module} at line {node.lineno}"
                    )

    def test_import_isolation_no_src_notifications_modules(self) -> None:
        """No src.notifications modules imported transitively.

        Looked at in a process of its own, because other tests of a session load these modules.
        """
        import subprocess

        code = (
            "import sys, src.backtest.zipline_bundle_ingest\n"
            "print([name for name in sys.modules if name.startswith('src.notifications')])"
        )
        done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)  # noqa: S603
        assert done.stdout.splitlines()[-1] == "[]"

    def test_import_isolation_no_zipline_modules(self) -> None:
        """Reimporting the module must not introduce new zipline modules.

        Other tests in the same pytest process may have loaded zipline already;
        what matters is that this module's own import does not cause it.
        """
        import importlib

        before = {k for k in sys.modules if k == "zipline" or k.startswith("zipline.")}
        importlib.reload(sys.modules["src.backtest.zipline_bundle_ingest"])
        after = {k for k in sys.modules if k == "zipline" or k.startswith("zipline.")}
        new_zipline = sorted(after - before)
        assert new_zipline == [], f"Reimporting loaded new zipline modules: {new_zipline}"

    def test_import_isolation_no_socket_module(self) -> None:
        """No network connections established (socket not directly imported by our module)."""
        import src.backtest.zipline_bundle_ingest as module

        module_attrs = dir(module)
        assert "socket" not in module_attrs, "socket should not be in module namespace"

    def test_import_isolation_no_asyncio_in_module(self) -> None:
        """No asyncio imported by the module (R12.4)."""
        import src.backtest.zipline_bundle_ingest as module

        module_attrs = dir(module)
        assert "asyncio" not in module_attrs

    def test_import_isolation_no_threading_in_module(self) -> None:
        """No threading imported by the module (R12.4)."""
        import src.backtest.zipline_bundle_ingest as module

        module_attrs = dir(module)
        assert "threading" not in module_attrs

    def test_import_isolation_no_print_calls_in_source(self) -> None:
        """No print() calls in the module source code (R10.6)."""
        from pathlib import Path as _Path

        import src.backtest.zipline_bundle_ingest as module

        source_path = _Path(module.__file__)  # type: ignore[arg-type]
        source_code = source_path.read_text(encoding="utf-8")
        tree = ast.parse(source_code)

        print_calls: list[int] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                if isinstance(func, ast.Name) and func.id == "print":
                    print_calls.append(node.lineno)

        assert print_calls == [], f"print() calls found at lines: {print_calls}"
