"""Unit and property tests for SimulationConfig Pydantic models (Feature 9.7)."""

from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from src.backtest.portfolio_simulator import (
    INDICATOR_DISPATCH,
    MULTI_OUTPUT_SELECTORS,
    ExitLimitConfig,
    ExitStopConfig,
    IndicatorCondition,
    IndicatorRef,
    LimitPriceConfig,
    RankingConfig,
    SimulationConfig,
)
from src.backtest.sizing_rules import FixedFractionalRule


# ── Hypothesis strategies for Property 2 ──────────────────────────────────────

_SINGLE_OUTPUT_INDICATORS = sorted(set(INDICATOR_DISPATCH.keys()) - {"macd", "bollinger_bands", "stochastic"})


def _st_indicator_ref_single() -> st.SearchStrategy[IndicatorRef]:
    """Generate an IndicatorRef for a single-output indicator."""
    return st.builds(
        IndicatorRef,
        indicator=st.sampled_from(_SINGLE_OUTPUT_INDICATORS),
        column=st.sampled_from(["close", "open", "high", "low"]),
        params=st.fixed_dictionaries({"period": st.integers(min_value=2, max_value=50)}),
        output_selector=st.none(),
    )


def _st_indicator_ref_multi() -> st.SearchStrategy[IndicatorRef]:
    """Generate an IndicatorRef for a multi-output indicator with valid selector."""
    return st.one_of(
        st.builds(
            IndicatorRef,
            indicator=st.just("macd"),
            column=st.just("close"),
            params=st.just({}),
            output_selector=st.sampled_from(sorted(MULTI_OUTPUT_SELECTORS["macd"].keys())),
        ),
        st.builds(
            IndicatorRef,
            indicator=st.just("bollinger_bands"),
            column=st.just("close"),
            params=st.just({}),
            output_selector=st.sampled_from(sorted(MULTI_OUTPUT_SELECTORS["bollinger_bands"].keys())),
        ),
        st.builds(
            IndicatorRef,
            indicator=st.just("stochastic"),
            column=st.just("close"),
            params=st.just({}),
            output_selector=st.sampled_from(sorted(MULTI_OUTPUT_SELECTORS["stochastic"].keys())),
        ),
    )


def _st_indicator_ref() -> st.SearchStrategy[IndicatorRef]:
    """Generate any valid IndicatorRef."""
    return st.one_of(_st_indicator_ref_single(), _st_indicator_ref_multi())


def _st_cross_condition() -> st.SearchStrategy[IndicatorCondition]:
    """Generate a cross_above or cross_below condition."""
    return st.builds(
        IndicatorCondition,
        left=_st_indicator_ref(),
        right=_st_indicator_ref(),
        rule=st.sampled_from(["cross_above", "cross_below"]),
    )


def _st_threshold_condition() -> st.SearchStrategy[IndicatorCondition]:
    """Generate a threshold_above or threshold_below condition."""
    return st.builds(
        IndicatorCondition,
        left=_st_indicator_ref(),
        right=st.floats(min_value=-1000.0, max_value=1000.0, allow_nan=False, allow_infinity=False),
        rule=st.sampled_from(["threshold_above", "threshold_below"]),
    )


def _st_indicator_condition() -> st.SearchStrategy[IndicatorCondition]:
    """Generate any valid IndicatorCondition."""
    return st.one_of(_st_cross_condition(), _st_threshold_condition())


def _st_simulation_config() -> st.SearchStrategy[SimulationConfig]:
    """Generate a valid SimulationConfig for property testing."""
    return st.builds(
        SimulationConfig,
        name=st.from_regex(r"[a-z][a-z0-9_]{0,15}", fullmatch=True),
        direction=st.sampled_from(["long", "short", "both"]),
        entry_setup=st.lists(_st_indicator_condition(), min_size=1, max_size=3),
        entry_rank=st.just(RankingConfig()),
        quantity=st.none(),
        exit_rule=st.one_of(st.none(), st.lists(_st_indicator_condition(), min_size=1, max_size=2)),
        exit_stop=st.one_of(st.none(), st.just(ExitStopConfig(mode="atr", multiplier=2.0))),
        exit_limit=st.one_of(st.none(), st.just(ExitLimitConfig(mode="atr", multiplier=3.0))),
        fill_model=st.sampled_from(["NEXT_OPEN", "SAME_CLOSE"]),
        limit_price=st.none(),
        atr_period=st.integers(min_value=1, max_value=50),
    )


# ═══════════════════════════════════════════════════════════════════════════════
# IndicatorRef tests
# ═══════════════════════════════════════════════════════════════════════════════


class TestIndicatorRef:
    """Tests for IndicatorRef Pydantic model."""

    def test_valid_single_output_all_indicators(self) -> None:
        """All single-output indicator names are accepted."""
        for name in _SINGLE_OUTPUT_INDICATORS:
            ref = IndicatorRef(indicator=name, column="close", params={"period": 14})
            assert ref.indicator == name

    def test_valid_multi_output_with_selector(self) -> None:
        """Multi-output indicators with valid selector are accepted."""
        ref = IndicatorRef(indicator="macd", column="close", output_selector="macd_line")
        assert ref.output_selector == "macd_line"

    def test_custom_column(self) -> None:
        """Non-default column is accepted."""
        ref = IndicatorRef(indicator="sma", column="high", params={"period": 10})
        assert ref.column == "high"

    def test_custom_params(self) -> None:
        """Arbitrary numeric params dict is accepted."""
        ref = IndicatorRef(
            indicator="macd",
            column="close",
            params={"fast_period": 8, "slow_period": 21, "signal_period": 9},
            output_selector="histogram",
        )
        assert ref.params["fast_period"] == 8

    def test_frozen_immutability(self) -> None:
        """IndicatorRef is frozen — mutation raises error."""
        ref = IndicatorRef(indicator="sma")
        with pytest.raises(ValidationError):
            ref.indicator = "ema"  # type: ignore[misc]


# ═══════════════════════════════════════════════════════════════════════════════
# IndicatorCondition tests
# ═══════════════════════════════════════════════════════════════════════════════


class TestIndicatorCondition:
    """Tests for IndicatorCondition Pydantic model."""

    def test_cross_above_with_indicator_right(self) -> None:
        """cross_above with IndicatorRef right operand is accepted."""
        cond = IndicatorCondition(
            left=IndicatorRef(indicator="sma", params={"period": 10}),
            right=IndicatorRef(indicator="sma", params={"period": 30}),
            rule="cross_above",
        )
        assert cond.rule == "cross_above"
        assert isinstance(cond.right, IndicatorRef)

    def test_cross_below_with_indicator_right(self) -> None:
        """cross_below with IndicatorRef right operand is accepted."""
        cond = IndicatorCondition(
            left=IndicatorRef(indicator="ema", params={"period": 12}),
            right=IndicatorRef(indicator="ema", params={"period": 26}),
            rule="cross_below",
        )
        assert cond.rule == "cross_below"

    def test_threshold_above_with_float_right(self) -> None:
        """threshold_above with float right operand is accepted."""
        cond = IndicatorCondition(
            left=IndicatorRef(indicator="rsi", params={"period": 14}),
            right=70.0,
            rule="threshold_above",
        )
        assert cond.right == 70.0

    def test_threshold_below_with_float_right(self) -> None:
        """threshold_below with float right operand is accepted."""
        cond = IndicatorCondition(
            left=IndicatorRef(indicator="rsi", params={"period": 14}),
            right=30.0,
            rule="threshold_below",
        )
        assert cond.right == 30.0

    def test_frozen_immutability(self) -> None:
        """IndicatorCondition is frozen — mutation raises error."""
        cond = IndicatorCondition(
            left=IndicatorRef(indicator="sma", params={"period": 10}),
            right=50.0,
            rule="threshold_above",
        )
        with pytest.raises(ValidationError):
            cond.rule = "cross_above"  # type: ignore[misc]


# ═══════════════════════════════════════════════════════════════════════════════
# ExitStopConfig and ExitLimitConfig tests
# ═══════════════════════════════════════════════════════════════════════════════


class TestExitStopConfig:
    """Tests for ExitStopConfig Pydantic model."""

    def test_atr_mode_valid(self) -> None:
        cfg = ExitStopConfig(mode="atr", multiplier=2.5)
        assert cfg.mode == "atr"
        assert cfg.multiplier == 2.5

    def test_pct_mode_valid(self) -> None:
        cfg = ExitStopConfig(mode="pct", pct=3.0)
        assert cfg.pct == 3.0

    def test_fixed_mode_valid(self) -> None:
        cfg = ExitStopConfig(mode="fixed", offset=1.5)
        assert cfg.offset == 1.5

    def test_absolute_mode_valid(self) -> None:
        cfg = ExitStopConfig(mode="absolute", price=150.0)
        assert cfg.price == 150.0

    def test_pct_mode_rejects_none(self) -> None:
        """mode='pct' requires pct to be set."""
        with pytest.raises(ValidationError, match="pct"):
            ExitStopConfig(mode="pct")

    def test_fixed_mode_rejects_none(self) -> None:
        with pytest.raises(ValidationError, match="offset"):
            ExitStopConfig(mode="fixed")

    def test_absolute_mode_rejects_none(self) -> None:
        with pytest.raises(ValidationError, match="price"):
            ExitStopConfig(mode="absolute")

    def test_frozen_immutability(self) -> None:
        cfg = ExitStopConfig(mode="atr", multiplier=2.0)
        with pytest.raises(ValidationError):
            cfg.mode = "pct"  # type: ignore[misc]


class TestExitLimitConfig:
    """Tests for ExitLimitConfig Pydantic model."""

    def test_atr_mode_valid(self) -> None:
        cfg = ExitLimitConfig(mode="atr", multiplier=3.5)
        assert cfg.multiplier == 3.5

    def test_pct_mode_valid(self) -> None:
        cfg = ExitLimitConfig(mode="pct", pct=5.0)
        assert cfg.pct == 5.0

    def test_fixed_mode_valid(self) -> None:
        cfg = ExitLimitConfig(mode="fixed", offset=2.0)
        assert cfg.offset == 2.0

    def test_absolute_mode_valid(self) -> None:
        cfg = ExitLimitConfig(mode="absolute", price=200.0)
        assert cfg.price == 200.0

    def test_pct_mode_rejects_none(self) -> None:
        with pytest.raises(ValidationError, match="pct"):
            ExitLimitConfig(mode="pct")


# ═══════════════════════════════════════════════════════════════════════════════
# RankingConfig tests
# ═══════════════════════════════════════════════════════════════════════════════


class TestRankingConfig:
    """Tests for RankingConfig Pydantic model."""

    def test_default_values(self) -> None:
        cfg = RankingConfig()
        assert cfg.score == "momentum"
        assert cfg.period == 14
        assert cfg.weights == {}
        assert cfg.lookback_periods == {}

    def test_all_score_types(self) -> None:
        for score in ("momentum", "strength", "vol_adj_return", "composite"):
            cfg = RankingConfig(score=score)
            assert cfg.score == score

    def test_composite_with_weights(self) -> None:
        cfg = RankingConfig(
            score="composite",
            weights={"momentum": 0.5, "strength": 0.3, "vol_adj_return": 0.2},
            lookback_periods={"momentum_period": 20},
        )
        assert cfg.weights["momentum"] == 0.5


# ═══════════════════════════════════════════════════════════════════════════════
# LimitPriceConfig tests
# ═══════════════════════════════════════════════════════════════════════════════


class TestLimitPriceConfig:
    """Tests for LimitPriceConfig Pydantic model."""

    def test_fixed_mode(self) -> None:
        cfg = LimitPriceConfig(mode="fixed", price=100.0)
        assert cfg.mode == "fixed"
        assert cfg.price == 100.0

    def test_offset_pct_mode(self) -> None:
        cfg = LimitPriceConfig(mode="offset_pct", offset_pct=0.5)
        assert cfg.mode == "offset_pct"
        assert cfg.offset_pct == 0.5


# ═══════════════════════════════════════════════════════════════════════════════
# SimulationConfig tests
# ═══════════════════════════════════════════════════════════════════════════════


def _make_sma_cross_condition(fast: int = 10, slow: int = 30) -> IndicatorCondition:
    """Helper: minimal SMA crossover condition."""
    return IndicatorCondition(
        left=IndicatorRef(indicator="sma", params={"period": fast}),
        right=IndicatorRef(indicator="sma", params={"period": slow}),
        rule="cross_above",
    )


def _make_rsi_threshold_condition(threshold: float = 70.0) -> IndicatorCondition:
    """Helper: RSI threshold condition."""
    return IndicatorCondition(
        left=IndicatorRef(indicator="rsi", params={"period": 14}),
        right=threshold,
        rule="threshold_above",
    )


class TestSimulationConfig:
    """Tests for SimulationConfig Pydantic model."""

    def test_minimal_valid_config(self) -> None:
        """Minimal config with single entry_setup and defaults."""
        cfg = SimulationConfig(
            name="my_strat",
            entry_setup=[_make_sma_cross_condition()],
        )
        assert cfg.name == "my_strat"
        assert cfg.direction == "long"
        assert cfg.fill_model == "NEXT_OPEN"
        assert cfg.quantity is None
        assert cfg.exit_rule is None
        assert cfg.exit_stop is None
        assert cfg.exit_limit is None

    def test_full_config(self) -> None:
        """Full config with all optional fields set."""
        cfg = SimulationConfig(
            name="full_strat",
            direction="both",
            entry_setup=[_make_sma_cross_condition(), _make_rsi_threshold_condition()],
            entry_rank=RankingConfig(score="composite", weights={"momentum": 1.0}),
            quantity=FixedFractionalRule(risk_pct=0.02),
            exit_rule=[_make_rsi_threshold_condition(30.0)],
            exit_stop=ExitStopConfig(mode="atr", multiplier=2.0),
            exit_limit=ExitLimitConfig(mode="atr", multiplier=3.0),
            fill_model="SAME_CLOSE",
            atr_period=20,
        )
        assert cfg.direction == "both"
        assert len(cfg.entry_setup) == 2

    def test_rejects_invalid_name_uppercase(self) -> None:
        with pytest.raises(ValidationError, match="name"):
            SimulationConfig(name="MyStrat", entry_setup=[_make_sma_cross_condition()])

    def test_rejects_invalid_name_special_chars(self) -> None:
        with pytest.raises(ValidationError, match="name"):
            SimulationConfig(name="my-strat!", entry_setup=[_make_sma_cross_condition()])

    def test_rejects_empty_name(self) -> None:
        with pytest.raises(ValidationError, match="name"):
            SimulationConfig(name="", entry_setup=[_make_sma_cross_condition()])

    def test_rejects_name_too_long(self) -> None:
        with pytest.raises(ValidationError, match="name"):
            SimulationConfig(name="a" * 65, entry_setup=[_make_sma_cross_condition()])

    def test_rejects_unrecognized_indicator_name(self) -> None:
        """Req 2 AC-7: unrecognized indicator function name rejected."""
        bad_cond = IndicatorCondition(
            left=IndicatorRef(indicator="nonexistent_indicator"),
            right=50.0,
            rule="threshold_above",
        )
        with pytest.raises(ValidationError, match="Unrecognized indicator"):
            SimulationConfig(name="bad_ind", entry_setup=[bad_cond])

    def test_rejects_multi_output_without_selector(self) -> None:
        """Req 2 AC-8: macd without output_selector rejected."""
        bad_cond = IndicatorCondition(
            left=IndicatorRef(indicator="macd"),
            right=0.0,
            rule="threshold_above",
        )
        with pytest.raises(ValidationError, match="multi-output"):
            SimulationConfig(name="bad_macd", entry_setup=[bad_cond])

    def test_rejects_bollinger_without_selector(self) -> None:
        """Req 2 AC-8: bollinger_bands without output_selector rejected."""
        bad_cond = IndicatorCondition(
            left=IndicatorRef(indicator="bollinger_bands"),
            right=0.0,
            rule="threshold_above",
        )
        with pytest.raises(ValidationError, match="multi-output"):
            SimulationConfig(name="bad_bb", entry_setup=[bad_cond])

    def test_rejects_stochastic_without_selector(self) -> None:
        """Req 2 AC-8: stochastic without output_selector rejected."""
        bad_cond = IndicatorCondition(
            left=IndicatorRef(indicator="stochastic"),
            right=80.0,
            rule="threshold_above",
        )
        with pytest.raises(ValidationError, match="multi-output"):
            SimulationConfig(name="bad_stoch", entry_setup=[bad_cond])

    def test_rejects_limit_fill_without_limit_price(self) -> None:
        """Req 7 AC-1: fill_model=LIMIT without limit_price rejected."""
        with pytest.raises(ValidationError, match="limit_price"):
            SimulationConfig(
                name="bad_limit",
                entry_setup=[_make_sma_cross_condition()],
                fill_model="LIMIT",
            )

    def test_accepts_limit_fill_with_limit_price(self) -> None:
        """LIMIT fill model with limit_price is valid."""
        cfg = SimulationConfig(
            name="good_limit",
            entry_setup=[_make_sma_cross_condition()],
            fill_model="LIMIT",
            limit_price=LimitPriceConfig(mode="fixed", price=100.0),
        )
        assert cfg.fill_model == "LIMIT"

    def test_rejects_cross_above_with_float_right(self) -> None:
        """cross_above requires IndicatorRef right operand."""
        bad_cond = IndicatorCondition(
            left=IndicatorRef(indicator="sma", params={"period": 10}),
            right=50.0,
            rule="cross_above",
        )
        with pytest.raises(ValidationError, match="IndicatorRef"):
            SimulationConfig(name="bad_cross", entry_setup=[bad_cond])

    def test_rejects_cross_below_with_float_right(self) -> None:
        """cross_below requires IndicatorRef right operand."""
        bad_cond = IndicatorCondition(
            left=IndicatorRef(indicator="ema", params={"period": 12}),
            right=100.0,
            rule="cross_below",
        )
        with pytest.raises(ValidationError, match="IndicatorRef"):
            SimulationConfig(name="bad_cross_b", entry_setup=[bad_cond])

    def test_rejects_threshold_above_with_indicator_right(self) -> None:
        """threshold_above requires float right operand."""
        bad_cond = IndicatorCondition(
            left=IndicatorRef(indicator="rsi", params={"period": 14}),
            right=IndicatorRef(indicator="sma", params={"period": 10}),
            rule="threshold_above",
        )
        with pytest.raises(ValidationError, match="numeric constant"):
            SimulationConfig(name="bad_thresh", entry_setup=[bad_cond])

    def test_rejects_threshold_below_with_indicator_right(self) -> None:
        """threshold_below requires float right operand."""
        bad_cond = IndicatorCondition(
            left=IndicatorRef(indicator="rsi", params={"period": 14}),
            right=IndicatorRef(indicator="ema", params={"period": 26}),
            rule="threshold_below",
        )
        with pytest.raises(ValidationError, match="numeric constant"):
            SimulationConfig(name="bad_thresh_b", entry_setup=[bad_cond])

    def test_frozen_immutability(self) -> None:
        cfg = SimulationConfig(name="frozen_test", entry_setup=[_make_sma_cross_condition()])
        with pytest.raises(ValidationError):
            cfg.name = "changed"  # type: ignore[misc]

    def test_rejects_unrecognized_indicator_in_exit_rule(self) -> None:
        """Validator scans exit_rule as well."""
        bad_exit = IndicatorCondition(
            left=IndicatorRef(indicator="fake_indicator"),
            right=50.0,
            rule="threshold_above",
        )
        with pytest.raises(ValidationError, match="Unrecognized indicator"):
            SimulationConfig(
                name="bad_exit",
                entry_setup=[_make_sma_cross_condition()],
                exit_rule=[bad_exit],
            )

    def test_rejects_multi_output_in_right_operand(self) -> None:
        """Multi-output check applies to right operand IndicatorRefs too."""
        bad_cond = IndicatorCondition(
            left=IndicatorRef(indicator="sma", params={"period": 10}),
            right=IndicatorRef(indicator="macd"),  # missing output_selector
            rule="cross_above",
        )
        with pytest.raises(ValidationError, match="multi-output"):
            SimulationConfig(name="bad_right", entry_setup=[bad_cond])


# ═══════════════════════════════════════════════════════════════════════════════
# Property 2: Config round-trip
# ═══════════════════════════════════════════════════════════════════════════════


class TestProperty2ConfigRoundTrip:
    """Property 2: Config round-trip serialization."""

    @given(config=_st_simulation_config())
    @settings(max_examples=50, deadline=None)
    def test_property_2_roundtrip(self, config: SimulationConfig) -> None:
        """For any valid SimulationConfig, model_dump_json() -> model_validate_json() == original."""
        json_str = config.model_dump_json()
        restored = SimulationConfig.model_validate_json(json_str)
        assert restored == config
