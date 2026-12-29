"""Unit tests for src/strategy/base.py.

Covers BaseStrategy ABC enforcement, TimeframeLiteral, VALID_TIMEFRAMES,
NAME_PATTERN, and NAME_MAX_LENGTH.

Test strategy
-------------
* ABC enforcement — confirm TypeError is raised when any abstract member
  is missing from a subclass at instantiation time.
* Full implementation — confirm a correctly-implemented subclass
  instantiates without error.
* TimeframeLiteral — confirm it contains exactly the six canonical values.
* VALID_TIMEFRAMES — confirm it is derived from TimeframeLiteral via
  typing.get_args() and is a frozenset of exactly 6 strings.
* NAME_PATTERN — confirm it accepts valid names and rejects invalid ones.
* NAME_MAX_LENGTH — confirm it equals 64.
* __all__ — confirm it exports exactly ["BaseStrategy", "TimeframeLiteral"].

Requirements traced: 1.1, 1.2, 1.3, 1.4, 1.5, 1.6, 1.7, 1.8, 2.1
"""

import typing

import pandas as pd
import pytest

from src.strategy.base import (
    NAME_MAX_LENGTH,
    NAME_PATTERN,
    VALID_TIMEFRAMES,
    BaseStrategy,
    TimeframeLiteral,
)


# ---------------------------------------------------------------------------
# Minimal concrete strategy fixture
# ---------------------------------------------------------------------------


class _MinimalStrategy(BaseStrategy):
    """Fully-implemented concrete strategy used across multiple tests."""

    class Parameters:
        pass  # schema discovery tested in validation_gate tests

    @property
    def name(self) -> str:
        return "minimal_strategy"

    @property
    def timeframe(self) -> TimeframeLiteral:
        return "5 mins"

    @property
    def min_warmup_bars(self) -> int:
        return 20

    def generate_signals(self, data: pd.DataFrame) -> dict:
        return {
            "signal": 0,
            "confidence": 0.0,
            "target_position_size": 0.0,
            "metadata": {"stop_loss_price": 1.0, "take_profit_price": 2.0},
        }

    def on_fill(self, fill_event: dict) -> None:
        return None


# ---------------------------------------------------------------------------
# ABC enforcement — missing abstract members raise TypeError
# ---------------------------------------------------------------------------


class TestABCEnforcement:
    """Req 1.1 — instantiating an incomplete subclass raises TypeError."""

    def test_direct_instantiation_of_base_raises(self):
        """BaseStrategy itself cannot be instantiated."""
        with pytest.raises(TypeError):
            BaseStrategy()  # type: ignore[abstract]

    def test_missing_name_raises(self):
        class _MissingName(BaseStrategy):
            @property
            def timeframe(self) -> TimeframeLiteral:
                return "1 min"

            @property
            def min_warmup_bars(self) -> int:
                return 1

            def generate_signals(self, data: pd.DataFrame) -> dict:
                return {}

            def on_fill(self, fill_event: dict) -> None:
                return None

        with pytest.raises(TypeError):
            _MissingName()

    def test_missing_timeframe_raises(self):
        class _MissingTimeframe(BaseStrategy):
            @property
            def name(self) -> str:
                return "s"

            @property
            def min_warmup_bars(self) -> int:
                return 1

            def generate_signals(self, data: pd.DataFrame) -> dict:
                return {}

            def on_fill(self, fill_event: dict) -> None:
                return None

        with pytest.raises(TypeError):
            _MissingTimeframe()

    def test_missing_min_warmup_bars_raises(self):
        class _MissingWarmup(BaseStrategy):
            @property
            def name(self) -> str:
                return "s"

            @property
            def timeframe(self) -> TimeframeLiteral:
                return "1 day"

            def generate_signals(self, data: pd.DataFrame) -> dict:
                return {}

            def on_fill(self, fill_event: dict) -> None:
                return None

        with pytest.raises(TypeError):
            _MissingWarmup()

    def test_missing_generate_signals_raises(self):
        class _MissingGenerate(BaseStrategy):
            @property
            def name(self) -> str:
                return "s"

            @property
            def timeframe(self) -> TimeframeLiteral:
                return "1 hour"

            @property
            def min_warmup_bars(self) -> int:
                return 1

            def on_fill(self, fill_event: dict) -> None:
                return None

        with pytest.raises(TypeError):
            _MissingGenerate()

    def test_missing_on_fill_raises(self):
        class _MissingOnFill(BaseStrategy):
            @property
            def name(self) -> str:
                return "s"

            @property
            def timeframe(self) -> TimeframeLiteral:
                return "4 hours"

            @property
            def min_warmup_bars(self) -> int:
                return 1

            def generate_signals(self, data: pd.DataFrame) -> dict:
                return {}

        with pytest.raises(TypeError):
            _MissingOnFill()

    def test_missing_all_members_raises(self):
        class _Empty(BaseStrategy):
            pass

        with pytest.raises(TypeError):
            _Empty()


# ---------------------------------------------------------------------------
# Full implementation — successful instantiation
# ---------------------------------------------------------------------------


class TestFullImplementation:
    """A correctly-implemented subclass instantiates without error."""

    def test_minimal_strategy_instantiates(self):
        """Req 1.1 — fully-implemented subclass must not raise."""
        s = _MinimalStrategy()
        assert isinstance(s, BaseStrategy)

    def test_name_property_returns_str(self):
        """Req 1.2 — name must return str."""
        s = _MinimalStrategy()
        assert isinstance(s.name, str)
        assert s.name == "minimal_strategy"

    def test_timeframe_property_returns_valid_value(self):
        """Req 1.3 — timeframe must return a TimeframeLiteral value."""
        s = _MinimalStrategy()
        assert s.timeframe in VALID_TIMEFRAMES

    def test_min_warmup_bars_returns_int(self):
        """Req 1.4 — min_warmup_bars must return int."""
        s = _MinimalStrategy()
        assert isinstance(s.min_warmup_bars, int)
        assert s.min_warmup_bars >= 1

    def test_generate_signals_returns_dict(self):
        """Req 1.5 — generate_signals must return dict."""
        s = _MinimalStrategy()
        df = pd.DataFrame({"open": [1.0], "high": [2.0], "low": [0.5], "close": [1.5], "volume": [100.0]})
        result = s.generate_signals(df)
        assert isinstance(result, dict)

    def test_on_fill_returns_none(self):
        """Req 1.6 — on_fill must return None."""
        s = _MinimalStrategy()
        result = s.on_fill({"perm_id": 1, "avg_price": 100.0, "filled_qty": 10, "timestamp": "2024-01-01"})
        assert result is None

    def test_no_on_bar_or_on_tick_defined(self):
        """Req 1.7 — BaseStrategy must NOT define on_bar or on_tick."""
        assert not hasattr(BaseStrategy, "on_bar"), "BaseStrategy must not define on_bar"
        assert not hasattr(BaseStrategy, "on_tick"), "BaseStrategy must not define on_tick"


# ---------------------------------------------------------------------------
# TimeframeLiteral — canonical values
# ---------------------------------------------------------------------------


class TestTimeframeLiteral:
    """Req 2.1 — TimeframeLiteral must contain exactly the six canonical values."""

    def test_timeframe_literal_contains_exactly_six_values(self):
        args = typing.get_args(TimeframeLiteral)
        assert len(args) == 6

    def test_timeframe_literal_contains_one_min(self):
        assert "1 min" in typing.get_args(TimeframeLiteral)

    def test_timeframe_literal_contains_five_mins(self):
        assert "5 mins" in typing.get_args(TimeframeLiteral)

    def test_timeframe_literal_contains_fifteen_mins(self):
        assert "15 mins" in typing.get_args(TimeframeLiteral)

    def test_timeframe_literal_contains_one_hour(self):
        assert "1 hour" in typing.get_args(TimeframeLiteral)

    def test_timeframe_literal_contains_four_hours(self):
        assert "4 hours" in typing.get_args(TimeframeLiteral)

    def test_timeframe_literal_contains_one_day(self):
        assert "1 day" in typing.get_args(TimeframeLiteral)

    def test_no_extra_values_in_literal(self):
        """No undocumented timeframes must be present."""
        expected = {"1 min", "5 mins", "15 mins", "1 hour", "4 hours", "1 day"}
        assert set(typing.get_args(TimeframeLiteral)) == expected


# ---------------------------------------------------------------------------
# VALID_TIMEFRAMES — derived from TimeframeLiteral, single source of truth
# ---------------------------------------------------------------------------


class TestValidTimeframes:
    """VALID_TIMEFRAMES must be a frozenset derived from TimeframeLiteral."""

    def test_is_frozenset(self):
        assert isinstance(VALID_TIMEFRAMES, frozenset)

    def test_contains_exactly_six_values(self):
        assert len(VALID_TIMEFRAMES) == 6

    def test_matches_timeframe_literal_args(self):
        """Single source of truth: VALID_TIMEFRAMES == frozenset(get_args(TimeframeLiteral))."""
        assert frozenset(typing.get_args(TimeframeLiteral)) == VALID_TIMEFRAMES

    def test_all_values_are_strings(self):
        assert all(isinstance(v, str) for v in VALID_TIMEFRAMES)

    def test_contains_all_expected_values(self):
        expected = {"1 min", "5 mins", "15 mins", "1 hour", "4 hours", "1 day"}
        assert expected == VALID_TIMEFRAMES

    def test_does_not_contain_invalid_timeframe(self):
        assert "1min" not in VALID_TIMEFRAMES
        assert "5min" not in VALID_TIMEFRAMES
        assert "daily" not in VALID_TIMEFRAMES
        assert "" not in VALID_TIMEFRAMES


# ---------------------------------------------------------------------------
# NAME_PATTERN — valid and invalid name strings
# ---------------------------------------------------------------------------


class TestNamePattern:
    """Req 1.2 — NAME_PATTERN must accept [a-z][a-z0-9_]* names."""

    # Valid names
    @pytest.mark.parametrize(
        "name",
        [
            "a",
            "z",
            "ma_crossover",
            "strategy1",
            "mean_reversion_v2",
            "abc123",
            "a_b_c",
            "x" * 64,  # exactly at max length
        ],
    )
    def test_valid_names_match(self, name: str):
        assert NAME_PATTERN.match(name) is not None, f"Expected match for: {name!r}"

    # Invalid names
    @pytest.mark.parametrize(
        "name",
        [
            "",  # empty
            "A",  # uppercase start
            "1abc",  # digit start
            "_abc",  # underscore start
            "abc-def",  # hyphen
            "abc def",  # space
            "ABC",  # all uppercase
            "MaCrossover",  # mixed case
            "abc!",  # special char
            "abc.def",  # dot
        ],
    )
    def test_invalid_names_do_not_match(self, name: str):
        assert NAME_PATTERN.match(name) is None, f"Expected no match for: {name!r}"


# ---------------------------------------------------------------------------
# NAME_MAX_LENGTH
# ---------------------------------------------------------------------------


class TestNameMaxLength:
    """Req 1.2 — NAME_MAX_LENGTH must equal 64."""

    def test_name_max_length_is_64(self):
        assert NAME_MAX_LENGTH == 64

    def test_name_at_max_length_matches_pattern(self):
        """A 64-char valid name must match the pattern."""
        name = "a" * 64
        assert NAME_PATTERN.match(name) is not None

    def test_name_one_char_matches_pattern(self):
        """A single lowercase letter is the minimum valid name."""
        assert NAME_PATTERN.match("a") is not None


# ---------------------------------------------------------------------------
# Module __all__ exports
# ---------------------------------------------------------------------------


class TestModuleAll:
    """__all__ must export exactly BaseStrategy and TimeframeLiteral."""

    def test_all_contains_expected_names(self):
        import src.strategy.base as m

        assert len(m.__all__) == 5
        assert "BaseStrategy" in m.__all__
        assert "TimeframeLiteral" in m.__all__
        assert "NAME_PATTERN" in m.__all__
        assert "NAME_MAX_LENGTH" in m.__all__
        assert "VALID_TIMEFRAMES" in m.__all__

    def test_all_is_sorted(self):
        import src.strategy.base as m

        assert m.__all__ == sorted(m.__all__)

    def test_valid_timeframes_in_all(self):
        """VALID_TIMEFRAMES is a module-level public constant, now exported."""
        import src.strategy.base as m

        assert "VALID_TIMEFRAMES" in m.__all__


# ---------------------------------------------------------------------------
# __init__(parameters) and the read-only parameters property (Task 1.3,
# research-pipeline-orchestrator). Req 2.6.
# ---------------------------------------------------------------------------


class TestParametersConstructor:
    """BaseStrategy.__init__ stores a defensive copy of the parameter set."""

    def test_zero_arg_construction_still_works(self):
        """Backward compatibility: every pre-existing strategy takes no args."""
        s = _MinimalStrategy()
        assert s.parameters == {}

    def test_explicit_none_yields_empty_dict(self):
        s = _MinimalStrategy(None)
        assert s.parameters == {}

    def test_parameters_stored_when_provided(self):
        s = _MinimalStrategy({"fast_period": 10.0, "slow_period": 30.0})
        assert s.parameters == {"fast_period": 10.0, "slow_period": 30.0}

    def test_empty_dict_accepted(self):
        s = _MinimalStrategy({})
        assert s.parameters == {}

    def test_keyword_argument_form_accepted(self):
        s = _MinimalStrategy(parameters={"hold_bars": 24.0})
        assert s.parameters == {"hold_bars": 24.0}

    def test_constructor_copies_input_dict(self):
        """Mutating the caller's dict afterwards must not affect the instance."""
        source = {"fast_period": 10.0}
        s = _MinimalStrategy(source)
        source["fast_period"] = 999.0
        source["injected"] = 1.0
        assert s.parameters == {"fast_period": 10.0}

    def test_backing_store_is_a_distinct_object_from_input(self):
        source = {"a": 1.0}
        s = _MinimalStrategy(source)
        assert s._parameters is not source
        assert s._parameters == source

    def test_two_instances_have_independent_parameter_stores(self):
        """No shared mutable class-level state."""
        a = _MinimalStrategy({"p": 1.0})
        b = _MinimalStrategy({"p": 2.0})
        assert a.parameters == {"p": 1.0}
        assert b.parameters == {"p": 2.0}
        assert a._parameters is not b._parameters

    def test_int_values_preserved(self):
        """Existing strategies declare integer periods; values pass through as given."""
        s = _MinimalStrategy({"fast_period": 10, "slow_period": 30})
        assert s.parameters == {"fast_period": 10, "slow_period": 30}


class TestParametersProperty:
    """The parameters property is read-only and returns a defensive copy."""

    def test_returns_dict(self):
        s = _MinimalStrategy({"a": 1.0})
        assert isinstance(s.parameters, dict)

    def test_is_a_property_not_a_method(self):
        assert isinstance(BaseStrategy.parameters, property)

    def test_has_no_setter(self):
        assert BaseStrategy.parameters.fset is None

    def test_has_no_deleter(self):
        assert BaseStrategy.parameters.fdel is None

    def test_direct_assignment_raises(self):
        """Read-only: external attribute mutation is rejected."""
        s = _MinimalStrategy({"a": 1.0})
        with pytest.raises(AttributeError):
            s.parameters = {"b": 2.0}  # type: ignore[misc]

    def test_returned_dict_is_a_copy(self):
        """Mutating the returned dict must not alter internal state."""
        s = _MinimalStrategy({"fast_period": 10.0})
        returned = s.parameters
        returned["fast_period"] = 999.0
        returned["injected"] = 1.0
        assert s.parameters == {"fast_period": 10.0}

    def test_each_access_returns_a_fresh_object(self):
        s = _MinimalStrategy({"a": 1.0})
        assert s.parameters is not s.parameters

    def test_returned_dict_is_not_the_backing_store(self):
        s = _MinimalStrategy({"a": 1.0})
        assert s.parameters is not s._parameters

    def test_repeated_access_is_stable(self):
        s = _MinimalStrategy({"a": 1.0, "b": 2.0})
        first = s.parameters
        s.parameters["a"] = 999.0  # discarded — operates on a copy
        assert s.parameters == first

    def test_is_json_serializable(self):
        """The portfolio engine json.dumps() the parameter set before persisting."""
        import json

        s = _MinimalStrategy({"fast_period": 10.0, "slow_period": 30.0})
        assert json.loads(json.dumps(s.parameters, sort_keys=True)) == s.parameters

    def test_parameters_not_abstract(self):
        """Concrete on the base — subclasses need not implement it."""
        assert not getattr(BaseStrategy.parameters.fget, "__isabstractmethod__", False)

    def test_parameters_not_in_abstractmethods(self):
        assert "parameters" not in BaseStrategy.__abstractmethods__


class TestParametersSubclassOverride:
    """Subclass __init__ interaction — documented fail-fast behaviour."""

    def test_subclass_forwarding_to_super_works(self):
        class _Forwarding(_MinimalStrategy):
            def __init__(self, parameters: dict[str, float] | None = None) -> None:
                super().__init__(parameters)

        s = _Forwarding({"a": 1.0})
        assert s.parameters == {"a": 1.0}

    def test_subclass_omitting_super_call_fails_loudly(self):
        """No silent empty-dict fallback — the bug surfaces as AttributeError."""

        class _Broken(_MinimalStrategy):
            def __init__(self) -> None:
                pass  # deliberately does NOT call super().__init__()

        s = _Broken()
        with pytest.raises(AttributeError):
            _ = s.parameters

    def test_subclass_may_hardcode_its_own_parameters(self):
        class _Preset(_MinimalStrategy):
            def __init__(self) -> None:
                super().__init__({"fast_period": 12.0})

        assert _Preset().parameters == {"fast_period": 12.0}


class TestParametersEngineHandoffContract:
    """The inherited attribute satisfies the portfolio engine's real contract.

    ``ZiplinePortfolioEngine._validate_strategies()`` reads the parameter set
    with ``getattr(strategy, "parameters", None)``, rejects the strategy when
    the result is not a dict, and later persists it via
    ``json.dumps(getattr(strategy, "parameters", {}), sort_keys=True)``.
    These tests assert exactly that access pattern against a strategy shaped
    like the shipped implementations — no ``__init__`` of its own.

    NOTE: deliberately does NOT import src.strategy.implementations.* —
    doing so binds ``implementations`` onto the src.strategy package
    namespace as an import side effect, which breaks
    tests/unit/strategy/test_init.py::test_package_init_has_no_logic_symbols.
    Verifying the shipped implementation is covered by the engine
    backward-compatibility task (3.8).
    """

    def test_getattr_access_pattern_returns_a_dict_for_zero_arg_strategy(self):
        strategy = _MinimalStrategy()
        params = getattr(strategy, "parameters", None)
        assert isinstance(params, dict)

    def test_getattr_access_pattern_returns_the_supplied_parameters(self):
        strategy = _MinimalStrategy({"fast_period": 10.0, "slow_period": 30.0})
        params = getattr(strategy, "parameters", None)
        assert params == {"fast_period": 10.0, "slow_period": 30.0}

    def test_engine_serialization_call_succeeds(self):
        """Mirrors the engine's exact persistence call."""
        import json

        strategy = _MinimalStrategy({"fast_period": 10.0})
        serialized = json.dumps(getattr(strategy, "parameters", {}), sort_keys=True)
        assert serialized == '{"fast_period": 10.0}'

    def test_engine_serialization_call_succeeds_for_empty_parameters(self):
        import json

        strategy = _MinimalStrategy()
        assert json.dumps(getattr(strategy, "parameters", {}), sort_keys=True) == "{}"
