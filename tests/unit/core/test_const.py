"""Unit tests for src/core/const.py."""

import inspect
import typing
from datetime import timedelta

from src.core import const
from src.core.const import (
    DURATION_STR_MAP,
    MAX_DURATION_MAP,
    MIN_SUPPORTED_SERVER_VERSION,
    VALID_BAR_SIZES,
)


class TestMinSupportedServerVersion:
    """Tests for the MIN_SUPPORTED_SERVER_VERSION constant."""

    def test_is_int(self) -> None:
        """MIN_SUPPORTED_SERVER_VERSION must be an int."""
        assert isinstance(MIN_SUPPORTED_SERVER_VERSION, int)

    def test_value_equals_176(self) -> None:
        """MIN_SUPPORTED_SERVER_VERSION must equal 176."""
        assert MIN_SUPPORTED_SERVER_VERSION == 176

    def test_typing_final_annotation(self) -> None:
        """MIN_SUPPORTED_SERVER_VERSION must be annotated with typing.Final[int]."""
        hints = typing.get_type_hints(const, include_extras=True)
        annotation = hints["MIN_SUPPORTED_SERVER_VERSION"]
        # typing.Final[int] has __origin__ = Final
        assert typing.get_origin(annotation) is typing.Final
        # The argument should be int
        args = typing.get_args(annotation)
        assert args == (int,)


class TestModuleIsolation:
    """Tests verifying no forbidden imports from src/live/, src/backtest/, or src/dashboard/."""

    def test_no_forbidden_imports(self) -> None:
        """Module source must not import from src/live/, src/backtest/, or src/dashboard/."""
        source = inspect.getsource(const)
        forbidden_patterns = [
            "from src.live",
            "from src.backtest",
            "from src.dashboard",
            "import src.live",
            "import src.backtest",
            "import src.dashboard",
        ]
        for pattern in forbidden_patterns:
            assert pattern not in source, f"Forbidden import found: {pattern}"


class TestDunderAll:
    """Tests for the __all__ export list."""

    def test_all_is_alphabetically_sorted(self) -> None:
        """__all__ must be alphabetically sorted."""
        assert const.__all__ == sorted(const.__all__)

    def test_all_contains_all_four_public_names(self) -> None:
        """__all__ must expose all public constants."""
        expected = {
            "BAR_PERIOD_SECONDS",
            "BAR_SIZE_MINUTES",
            "DURATION_STR_MAP",
            "EXTRA_BARS",
            "FIRST_LIVE_REQUEST_ID",
            "KILL_SWITCH_DIR",
            "MAX_DURATION_MAP",
            "MIN_SUPPORTED_SERVER_VERSION",
            "NAME_MAX_LENGTH",
            "NAME_PATTERN",
            "ORPHAN_STRATEGY_NAME",
            "PAUSED_BY_OPERATOR",
            "RANKING_DEFAULT_LOOKBACK",
            "RANKING_MAX_LOOKBACK",
            "RANKING_VALID_LOOKBACK_KEYS",
            "RANKING_VALID_WEIGHT_KEYS",
            "RTH_MINUTES_PER_DAY",
            "STOP_ENTRY_TYPES",
            "SYMBOL_PATTERN",
            "VALID_BAR_SIZES",
            "WORKING_ORDER_STATUSES",
        }
        assert set(const.__all__) == expected


# ---------------------------------------------------------------------------
# MAX_DURATION_MAP tests
# ---------------------------------------------------------------------------


class TestMaxDurationMap:
    """Tests for MAX_DURATION_MAP."""

    def test_is_dict(self) -> None:
        """MAX_DURATION_MAP must be a dict."""
        assert isinstance(MAX_DURATION_MAP, dict)

    def test_contains_exactly_21_entries(self) -> None:
        """MAX_DURATION_MAP must contain exactly 21 bar-size entries per IBKR API docs."""
        assert len(MAX_DURATION_MAP) == 21

    def test_all_values_are_timedeltas(self) -> None:
        """Every value in MAX_DURATION_MAP must be a timedelta instance."""
        for bar_size, duration in MAX_DURATION_MAP.items():
            assert isinstance(duration, timedelta), (
                f"Value for '{bar_size}' is {type(duration).__name__}, expected timedelta"
            )

    def test_all_durations_are_positive(self) -> None:
        """Every timedelta in MAX_DURATION_MAP must be strictly positive."""
        for bar_size, duration in MAX_DURATION_MAP.items():
            assert duration.total_seconds() > 0, f"Duration for '{bar_size}' is not positive: {duration}"

    def test_known_entries_have_correct_values(self) -> None:
        """Spot-check specific bar-size → duration mappings from the IBKR API docs."""
        assert MAX_DURATION_MAP["1 sec"] == timedelta(seconds=1800)
        assert MAX_DURATION_MAP["5 secs"] == timedelta(hours=1)
        assert MAX_DURATION_MAP["10 secs"] == timedelta(hours=4)
        assert MAX_DURATION_MAP["15 secs"] == timedelta(hours=4)
        assert MAX_DURATION_MAP["30 secs"] == timedelta(hours=8)
        assert MAX_DURATION_MAP["1 min"] == timedelta(weeks=1)
        assert MAX_DURATION_MAP["5 mins"] == timedelta(weeks=1)
        assert MAX_DURATION_MAP["10 mins"] == timedelta(weeks=1)
        assert MAX_DURATION_MAP["15 mins"] == timedelta(weeks=2)
        assert MAX_DURATION_MAP["20 mins"] == timedelta(weeks=2)
        assert MAX_DURATION_MAP["30 mins"] == timedelta(days=30)
        assert MAX_DURATION_MAP["1 hour"] == timedelta(days=30)
        assert MAX_DURATION_MAP["2 hours"] == timedelta(days=30)
        assert MAX_DURATION_MAP["3 hours"] == timedelta(days=30)
        assert MAX_DURATION_MAP["4 hours"] == timedelta(days=30)
        assert MAX_DURATION_MAP["8 hours"] == timedelta(days=30)
        assert MAX_DURATION_MAP["1 day"] == timedelta(days=30)
        assert MAX_DURATION_MAP["1 week"] == timedelta(days=30)
        assert MAX_DURATION_MAP["1 month"] == timedelta(days=30)

    def test_all_keys_are_strings(self) -> None:
        """Every key in MAX_DURATION_MAP must be a str."""
        for key in MAX_DURATION_MAP:
            assert isinstance(key, str), f"Key {key!r} is not a str"

    def test_typing_final_annotation(self) -> None:
        """MAX_DURATION_MAP must be annotated with typing.Final."""
        hints = typing.get_type_hints(const, include_extras=True)
        annotation = hints["MAX_DURATION_MAP"]
        assert typing.get_origin(annotation) is typing.Final


# ---------------------------------------------------------------------------
# DURATION_STR_MAP tests
# ---------------------------------------------------------------------------


class TestDurationStrMap:
    """Tests for DURATION_STR_MAP."""

    def test_is_dict(self) -> None:
        """DURATION_STR_MAP must be a dict."""
        assert isinstance(DURATION_STR_MAP, dict)

    def test_contains_exactly_21_entries(self) -> None:
        """DURATION_STR_MAP must contain exactly 21 bar-size entries per IBKR API docs."""
        assert len(DURATION_STR_MAP) == 21

    def test_keys_match_max_duration_map_exactly(self) -> None:
        """DURATION_STR_MAP keys must be identical to MAX_DURATION_MAP keys."""
        assert set(DURATION_STR_MAP.keys()) == set(MAX_DURATION_MAP.keys())

    def test_all_values_are_strings(self) -> None:
        """Every value in DURATION_STR_MAP must be a non-empty str."""
        for bar_size, duration_str in DURATION_STR_MAP.items():
            assert isinstance(duration_str, str), (
                f"Value for '{bar_size}' is {type(duration_str).__name__}, expected str"
            )
            assert len(duration_str) > 0, f"Duration string for '{bar_size}' is empty"

    def test_known_entries_have_correct_ibkr_strings(self) -> None:
        """Spot-check specific bar-size → IBKR durationStr mappings from the API docs."""
        assert DURATION_STR_MAP["1 sec"] == "1800 S"
        assert DURATION_STR_MAP["5 secs"] == "3600 S"
        assert DURATION_STR_MAP["10 secs"] == "14400 S"
        assert DURATION_STR_MAP["15 secs"] == "14400 S"
        assert DURATION_STR_MAP["30 secs"] == "28800 S"
        assert DURATION_STR_MAP["1 min"] == "1 W"
        assert DURATION_STR_MAP["2 mins"] == "1 W"
        assert DURATION_STR_MAP["3 mins"] == "1 W"
        assert DURATION_STR_MAP["5 mins"] == "1 W"
        assert DURATION_STR_MAP["10 mins"] == "1 W"
        assert DURATION_STR_MAP["15 mins"] == "2 W"
        assert DURATION_STR_MAP["20 mins"] == "2 W"
        assert DURATION_STR_MAP["30 mins"] == "1 M"
        assert DURATION_STR_MAP["1 hour"] == "1 M"
        assert DURATION_STR_MAP["2 hours"] == "1 M"
        assert DURATION_STR_MAP["3 hours"] == "1 M"
        assert DURATION_STR_MAP["4 hours"] == "1 M"
        assert DURATION_STR_MAP["8 hours"] == "1 M"
        assert DURATION_STR_MAP["1 day"] == "1 M"
        assert DURATION_STR_MAP["1 week"] == "1 M"
        assert DURATION_STR_MAP["1 month"] == "1 M"

    def test_typing_final_annotation(self) -> None:
        """DURATION_STR_MAP must be annotated with typing.Final."""
        hints = typing.get_type_hints(const, include_extras=True)
        annotation = hints["DURATION_STR_MAP"]
        assert typing.get_origin(annotation) is typing.Final


# ---------------------------------------------------------------------------
# VALID_BAR_SIZES tests
# ---------------------------------------------------------------------------


class TestValidBarSizes:
    """Tests for VALID_BAR_SIZES."""

    def test_is_frozenset(self) -> None:
        """VALID_BAR_SIZES must be a frozenset."""
        assert isinstance(VALID_BAR_SIZES, frozenset)

    def test_contains_exactly_21_members(self) -> None:
        """VALID_BAR_SIZES must contain exactly 21 members per IBKR API docs."""
        assert len(VALID_BAR_SIZES) == 21

    def test_equals_max_duration_map_keys(self) -> None:
        """VALID_BAR_SIZES must be the exact set of MAX_DURATION_MAP keys."""
        assert frozenset(MAX_DURATION_MAP.keys()) == VALID_BAR_SIZES

    def test_all_members_are_strings(self) -> None:
        """Every member of VALID_BAR_SIZES must be a str."""
        for member in VALID_BAR_SIZES:
            assert isinstance(member, str), f"Member {member!r} is not a str"

    def test_contains_all_expected_ibkr_bar_sizes(self) -> None:
        """VALID_BAR_SIZES must contain all 21 IBKR-documented barSizeSetting strings."""
        expected = {
            # Sub-minute
            "1 sec",
            "5 secs",
            "10 secs",
            "15 secs",
            "30 secs",
            # Minute
            "1 min",
            "2 mins",
            "3 mins",
            "5 mins",
            "10 mins",
            "15 mins",
            "20 mins",
            "30 mins",
            # Hour
            "1 hour",
            "2 hours",
            "3 hours",
            "4 hours",
            "8 hours",
            # Day and above
            "1 day",
            "1 week",
            "1 month",
        }
        assert expected == VALID_BAR_SIZES

    def test_is_immutable(self) -> None:
        """VALID_BAR_SIZES must be immutable (frozenset raises AttributeError on add)."""
        assert not hasattr(VALID_BAR_SIZES, "add"), "VALID_BAR_SIZES must not have a mutable 'add' method"

    def test_invalid_bar_size_not_in_set(self) -> None:
        """Arbitrary invalid strings must not be members of VALID_BAR_SIZES."""
        invalid_sizes = ["2 days", "4 mins", "daily", "5min", "1h", "", "1DAY"]
        for invalid in invalid_sizes:
            assert invalid not in VALID_BAR_SIZES, (
                f"Invalid bar size {invalid!r} was unexpectedly found in VALID_BAR_SIZES"
            )

    def test_typing_final_annotation(self) -> None:
        """VALID_BAR_SIZES must be annotated with typing.Final."""
        hints = typing.get_type_hints(const, include_extras=True)
        annotation = hints["VALID_BAR_SIZES"]
        assert typing.get_origin(annotation) is typing.Final


# ---------------------------------------------------------------------------
# Cross-structure consistency tests
# ---------------------------------------------------------------------------


class TestConstantsConsistency:
    """Cross-structure consistency between the three new constants."""

    def test_valid_bar_sizes_derived_from_max_duration_map(self) -> None:
        """VALID_BAR_SIZES must be exactly frozenset(MAX_DURATION_MAP.keys())."""
        assert frozenset(MAX_DURATION_MAP.keys()) == VALID_BAR_SIZES

    def test_duration_str_map_covers_all_valid_bar_sizes(self) -> None:
        """Every member of VALID_BAR_SIZES must have an entry in DURATION_STR_MAP."""
        for bar_size in VALID_BAR_SIZES:
            assert bar_size in DURATION_STR_MAP, (
                f"Bar size '{bar_size}' is in VALID_BAR_SIZES but missing from DURATION_STR_MAP"
            )

    def test_max_duration_map_covers_all_valid_bar_sizes(self) -> None:
        """Every member of VALID_BAR_SIZES must have an entry in MAX_DURATION_MAP."""
        for bar_size in VALID_BAR_SIZES:
            assert bar_size in MAX_DURATION_MAP, (
                f"Bar size '{bar_size}' is in VALID_BAR_SIZES but missing from MAX_DURATION_MAP"
            )

    def test_all_three_structures_have_identical_key_sets(self) -> None:
        """MAX_DURATION_MAP, DURATION_STR_MAP, and VALID_BAR_SIZES must share identical keys."""
        assert set(MAX_DURATION_MAP.keys()) == set(DURATION_STR_MAP.keys())
        assert set(MAX_DURATION_MAP.keys()) == set(VALID_BAR_SIZES)
