"""Fills, commission and annualisation of the sweep engine (S19, S20, S21; requirement R28).

The vectorbt tests run only where vectorbt and its Rust engine can be imported.
"""

from __future__ import annotations

import contextlib
import sys
from decimal import Decimal
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import numpy as np
import pandas as pd
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from src.backtest._numpy_fallback import _compute_commission, simulate_portfolio
from src.backtest.daily_fills import CommissionRule
from src.backtest.metrics import MetricsCalculator
from src.backtest.parameter_sweep import (
    IndicatorDef,
    ParameterSpace,
    SweepConfig,
    ThresholdAbove,
    ThresholdBelow,
)
from src.backtest.pipeline import ResearchPipeline
from src.backtest.sensitivity import SensitivityAnalyzer
from src.backtest.vectorbt_screener import (
    SWEEP_FILL_RULES,
    SweepEngine,
    SweepMetadata,
    SweepOutput,
    VectorbtAdapter,
)
from src.core.config import TransactionCostConfig
from src.core.errors import PipelineExecutionError, SweepConfigurationError


if TYPE_CHECKING:
    from pathlib import Path


def _vectorbt_usable() -> bool:
    try:
        import vectorbt  # noqa: F401
        from vectorbt._engine import is_rust_available
    except (ImportError, ValueError):
        return False
    return bool(is_rust_available())


needs_vectorbt = pytest.mark.skipif(not _vectorbt_usable(), reason="vectorbt with its Rust engine is not installed")
ENGINES = [pytest.param(False, id="numpy"), pytest.param(True, id="vectorbt", marks=needs_vectorbt)]

# The price itself is the indicator, so a test says on which bars the signals are.
INDICATORS = [IndicatorDef(func="sma", input_col="close", param_key="p", output_name="price")]
ENTRY = ThresholdAbove(indicator="price", threshold_param="buy_above")
EXIT = ThresholdBelow(indicator="price", threshold_param="sell_below")
PARAMS = {"p": 1.0, "buy_above": 15.0, "sell_below": 8.0}


def _adapter(*, vectorbt: bool, rate: float = 0.0, minimum: float = 0.0, maximum_pct: float = 0.0) -> VectorbtAdapter:
    adapter = VectorbtAdapter(
        slippage_bps=0.0, commission_rate=rate, commission_minimum=minimum, commission_maximum_pct=maximum_pct
    )
    adapter._vectorbt_available = vectorbt
    return adapter


def _prices(open_: list[float], close: list[float]) -> dict[str, np.ndarray]:
    return {"open": np.array(open_, dtype=np.float64), "close": np.array(close, dtype=np.float64)}


def _run(adapter: VectorbtAdapter, price_data: dict[str, np.ndarray], **kwargs: object) -> tuple:
    if adapter._vectorbt_available:
        # Call the vectorbt path itself: execute_vectorized would hide its failure behind NumPy.
        adapter._run_numpy_fallback = MagicMock(side_effect=AssertionError("fell back to NumPy"))  # type: ignore[method-assign]
    equity, pnls, records = adapter.execute_vectorized(price_data, [PARAMS], INDICATORS, ENTRY, EXIT, **kwargs)
    return equity[:, 0], pnls[0], records[0]


# ── S19: a signal on a close fills at the next open ──────────────────────────


@pytest.mark.parametrize("vectorbt", ENGINES)
def test_entry_and_exit_fill_at_the_open_after_the_signal(vectorbt: bool) -> None:
    # Entry signal on bar 1 (close 20), exit signal on bar 3 (close 5).
    data = _prices([10.0, 11.0, 25.0, 22.0, 4.0], [10.0, 20.0, 20.0, 5.0, 5.0])

    equity, pnls, records = _run(_adapter(vectorbt=vectorbt), data)

    assert (records["entry_bar"][0], records["entry_price"][0]) == (2, 25.0)
    assert (records["exit_bar"][0], records["exit_price"][0]) == (4, 4.0)
    # 4,000 shares at 25, marked at the closes 20 and 5, sold at 4.
    np.testing.assert_allclose(equity, [100_000, 100_000, 80_000, 20_000, 16_000])
    np.testing.assert_allclose(pnls, [-84_000])


@pytest.mark.parametrize("vectorbt", ENGINES)
def test_short_entry_and_cover_fill_at_the_open_after_the_signal(vectorbt: bool) -> None:
    data = _prices([10.0, 11.0, 25.0, 22.0, 4.0], [10.0, 20.0, 20.0, 5.0, 5.0])
    never = ThresholdAbove(indicator="price", threshold_param="never")
    adapter = _adapter(vectorbt=vectorbt)
    if vectorbt:
        adapter._run_numpy_fallback = MagicMock(side_effect=AssertionError("fell back to NumPy"))  # type: ignore[method-assign]

    equity, _, records = adapter.execute_vectorized(
        data, [{**PARAMS, "never": 1e9}], INDICATORS, never, never, short_entry_rule=ENTRY, short_exit_rule=EXIT
    )

    assert records[0]["entry_price"][0] == 25.0
    assert records[0]["exit_price"][0] == 4.0
    # 4,000 shares sold at 25 and bought back at 4.
    np.testing.assert_allclose(equity[:, 0], [100_000, 100_000, 120_000, 180_000, 184_000])


@pytest.mark.parametrize("vectorbt", ENGINES)
def test_signal_on_the_last_bar_does_not_trade(vectorbt: bool) -> None:
    data = _prices([10.0, 10.0, 10.0], [10.0, 10.0, 20.0])

    equity, pnls, records = _run(_adapter(vectorbt=vectorbt), data)

    assert len(records) == 0
    assert len(pnls) == 0
    np.testing.assert_allclose(equity, [100_000, 100_000, 100_000])


def test_prices_without_opens_are_refused() -> None:
    with pytest.raises(SweepConfigurationError, match="open"):
        _adapter(vectorbt=False).execute_vectorized(
            {"close": np.array([10.0, 20.0, 20.0])}, [PARAMS], INDICATORS, ENTRY, EXIT
        )


@pytest.mark.parametrize("bad", [np.nan, 0.0, -1.0, np.inf])
def test_an_unusable_open_is_refused(bad: float) -> None:
    with pytest.raises(SweepConfigurationError, match="open"):
        _run(_adapter(vectorbt=False), _prices([10.0, 10.0, bad], [10.0, 20.0, 20.0]))


def test_simulate_portfolio_needs_opens_of_the_same_length() -> None:
    close = np.array([10.0, 11.0])
    flags = np.zeros(2, dtype=np.bool_)
    with pytest.raises(TypeError, match="open_prices"):
        simulate_portfolio(close, flags, flags, 0.0, 0.0, 0.0, 0.0)  # type: ignore[call-arg]
    with pytest.raises(ValueError, match="open_prices"):
        simulate_portfolio(close, flags, flags, 0.0, 0.0, 0.0, 0.0, open_prices=close[:1])


# ── S20: commission per share, per order ─────────────────────────────────────

# 100,000 buys exactly 2,000 shares at this price with 10 USD commission.
PRICE_OF_2000_SHARES = 49.995


@pytest.mark.parametrize("vectorbt", ENGINES)
def test_2000_shares_cost_10_usd_and_not_the_minimum(vectorbt: bool) -> None:
    p = PRICE_OF_2000_SHARES
    data = _prices([p] * 4, [20.0, 20.0, 5.0, 5.0])

    equity, pnls, records = _run(_adapter(vectorbt=vectorbt, rate=0.005, minimum=1.0, maximum_pct=0.5), data)

    assert records["entry_price"][0] == p
    np.testing.assert_allclose(pnls, [-20.0])
    np.testing.assert_allclose(equity[-1], 99_980.0)


def test_vectorbt_is_given_the_fee_of_each_order(monkeypatch: pytest.MonkeyPatch) -> None:
    """Runs without vectorbt: only what would be handed to it is checked."""
    fake = MagicMock()
    fake.Portfolio.from_signals.side_effect = RuntimeError("stop here")
    monkeypatch.setitem(sys.modules, "vectorbt", fake)
    adapter = _adapter(vectorbt=True, rate=0.005, minimum=1.0, maximum_pct=0.5)

    adapter.execute_vectorized(
        _prices([PRICE_OF_2000_SHARES] * 4, [20.0, 20.0, 5.0, 5.0]), [PARAMS], INDICATORS, ENTRY, EXIT
    )

    kwargs = fake.Portfolio.from_signals.call_args.kwargs
    assert kwargs["fees"] == 0.0
    np.testing.assert_allclose(kwargs["fixed_fees"][:, 0], [0.0, 10.0, 0.0, 10.0])
    np.testing.assert_allclose(kwargs["price"][:, 0], [PRICE_OF_2000_SHARES] * 4)


@given(
    shares=st.integers(min_value=1, max_value=100_000),
    price=st.decimals(min_value=Decimal("0.50"), max_value=Decimal("2000"), places=2),
    model=st.sampled_from(["per_share", "per_contract", "basis_points"]),
    rate=st.sampled_from([0.0, 0.005, 0.2, 5.0]),
    minimum=st.sampled_from([0.0, 1.0, 4.0]),
    maximum_pct=st.sampled_from([0.0, 0.5, 100.0]),
)
@settings(max_examples=300)
def test_commission_is_that_of_the_commission_rule(
    shares: int, price: Decimal, model: str, rate: float, minimum: float, maximum_pct: float
) -> None:
    config = TransactionCostConfig(model=model, rate=rate, minimum=minimum, maximum_pct=maximum_pct)
    expected = CommissionRule(config).commission(Decimal(shares), price)

    result = _compute_commission(shares * float(price), float(shares), rate, minimum, maximum_pct, model)

    assert result == pytest.approx(float(expected), rel=1e-9, abs=1e-9)


@pytest.mark.parametrize("vectorbt", ENGINES)
def test_each_order_is_charged_by_itself_in_basis_points(vectorbt: bool) -> None:
    adapter = VectorbtAdapter(
        slippage_bps=0.0,
        commission_rate=5.0,
        commission_minimum=4.0,
        commission_maximum_pct=0.0,
        commission_model="basis_points",
    )
    adapter._vectorbt_available = vectorbt
    # Buy 100,000 / 1.0005 of shares' value at 25, sell it at 4.
    data = _prices([10.0, 11.0, 25.0, 22.0, 4.0], [10.0, 20.0, 20.0, 5.0, 5.0])

    equity, _, records = _run(adapter, data)

    shares = 100_000 / (25 * 1.0005)
    sold = shares * 4
    np.testing.assert_allclose(equity[-1], sold * (1 - 0.0005))  # 0.05% of the sale, above the minimum
    np.testing.assert_allclose(records["pnl"][0], sold * (1 - 0.0005) - 100_000)


@needs_vectorbt
def test_both_engines_give_the_same_trades_and_equity() -> None:
    rng = np.random.default_rng(7)
    close = 100.0 * np.exp(np.cumsum(rng.normal(0.0, 0.02, 400)))
    open_ = close * (1.0 + rng.normal(0.0, 0.01, 400))
    data = {"open": open_, "close": close}
    signals = [rng.random((400, 3)) < 0.15 for _ in range(4)]  # many signals on the same bars
    numpy_adapter = VectorbtAdapter(
        slippage_bps=5.0, commission_rate=0.005, commission_minimum=1.0, commission_maximum_pct=0.5
    )

    eq_np, pnls_np, rec_np = numpy_adapter._run_numpy_fallback(close, *signals, open_prices=data["open"])
    eq_vbt, pnls_vbt, rec_vbt = numpy_adapter._run_vectorbt_simulation(close, *signals, open_prices=data["open"])

    np.testing.assert_allclose(eq_vbt, eq_np, rtol=1e-9)
    for col in range(3):
        assert len(rec_np[col]) > 10
        np.testing.assert_allclose(pnls_vbt[col], pnls_np[col], rtol=1e-6, atol=1e-6)
        for field in ("entry_bar", "exit_bar", "entry_price", "exit_price", "return_pct"):
            np.testing.assert_allclose(rec_vbt[col][field], rec_np[col][field], rtol=1e-6, atol=1e-6)


def test_pipeline_close_fill_charges_per_share(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = MagicMock()
    fake.Portfolio.from_signals.return_value.value.return_value.values = np.full(4, 100_000.0)
    monkeypatch.setitem(sys.modules, "vectorbt", fake)
    pipeline = object.__new__(ResearchPipeline)
    index = pd.date_range("2025-01-01", periods=4, tz="UTC")
    pipeline._parquet_store = MagicMock()
    pipeline._parquet_store.read.return_value = pd.DataFrame({"close": [PRICE_OF_2000_SHARES] * 4}, index=index)
    pipeline._system_config = SimpleNamespace(
        backtest=SimpleNamespace(default_slippage_bps=0, transaction_costs={"equities": TransactionCostConfig()})
    )

    class Strategy:
        def __init__(self, params: dict[str, float]) -> None:
            pass

        def generate_signals(self, df: pd.DataFrame) -> dict[str, object]:
            return {"signal": np.array([1, 0, -1, 0])}

    pipeline._run_close_fill_for_candidate(Strategy, {}, "s", "AAA", "STK", 100_000.0, "1 day", None, None)

    kwargs = fake.Portfolio.from_signals.call_args.kwargs
    assert kwargs["fees"] == 0.0
    # Filled at the close of the signal itself, as SAME_CLOSE means: bars 0 and 2.
    np.testing.assert_allclose(kwargs["fixed_fees"], [10.0, 0.0, 10.0, 0.0])


def test_pipeline_close_fill_refuses_a_stop_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = MagicMock()
    monkeypatch.setitem(sys.modules, "vectorbt", fake)
    pipeline = object.__new__(ResearchPipeline)
    index = pd.date_range("2025-01-01", periods=4, tz="UTC")
    pipeline._parquet_store = MagicMock()
    pipeline._parquet_store.read.return_value = pd.DataFrame({"close": [100.0] * 4}, index=index)

    class Breakout:
        def __init__(self, params: dict[str, float]) -> None:
            pass

        def generate_signals(self, df: pd.DataFrame) -> dict[str, object]:
            return {"signal": 1, "metadata": {"entry_stop_price": 105.0}}

    with pytest.raises(PipelineExecutionError, match="Breakout gives an entry_stop_price"):
        pipeline._run_close_fill_for_candidate(Breakout, {}, "s", "AAA", "STK", 100_000.0, "1 day", None, None)
    fake.Portfolio.from_signals.assert_not_called()


# ── S21: the length of a bar is given in minutes ─────────────────────────────

STRATEGY_FILE = """
from src.backtest.parameter_sweep import IndicatorDef, ParameterSpace, ThresholdAbove, ThresholdBelow

space = ParameterSpace.model_validate({space})
"""


def test_sensitivity_annualises_daily_bars_as_daily_bars(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    space = ParameterSpace(
        parameters={
            "p": {"start": 1, "stop": 1, "step": 0},
            "buy_above": {"start": 100, "stop": 100, "step": 0},
            "sell_below": {"start": 99, "stop": 100, "step": 1},
        },
        indicators=INDICATORS,
        entry_rule=ENTRY,
        exit_rule=EXIT,
    )
    strategy_path = tmp_path / "s.py"
    strategy_path.write_text(STRATEGY_FILE.format(space=space.model_dump()), encoding="utf-8")
    rng = np.random.default_rng(3)
    close = 100.0 + rng.normal(0.0, 2.0, 120)
    frame = pd.DataFrame({"open": close, "high": close, "low": close, "close": close, "volume": close})
    store = MagicMock()
    store.read.return_value = frame
    adapter = _adapter(vectorbt=False)
    analyzer = SensitivityAnalyzer(
        vectorbt_adapter=adapter, metrics_calculator=MetricsCalculator(), parquet_store=store
    )
    monkeypatch.chdir(tmp_path)

    with contextlib.suppress(ValueError):  # the grid file is written before the check for enough rows
        analyzer._rerun_grid(strategy_path, "AAA", "1 day", "STK")

    written = pd.read_csv(tmp_path / "research" / "sensitivity" / "s" / "STK" / "1 day" / "AAA_full_grid.csv")
    data = {name: frame[name].to_numpy() for name in frame}
    equity, pnls, records = adapter.execute_vectorized(
        data, [{"p": 1.0, "buy_above": 100.0, "sell_below": 99.0}], INDICATORS, ENTRY, EXIT
    )
    daily = MetricsCalculator().compute_all(equity[:, 0], pnls[0], records[0], 390.0)
    row = written[written["sell_below"] == 99.0]
    assert row["is_sharpe"].iloc[0] == pytest.approx(daily["sharpe"])


def test_saved_sweep_results_name_their_fill_rules(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = MagicMock()
    config.backtest.oos_split_ratio = 0.3
    engine = SweepEngine(config, SweepConfig(), MagicMock())
    monkeypatch.chdir(tmp_path)

    path = engine._write_results([], "hash", "s", "AAA", "1 day", "STK", 1, 1)

    written = SweepOutput.model_validate_json(path.read_text(encoding="utf-8"))
    assert written.metadata.fill_rules == SWEEP_FILL_RULES == 2
    # A result saved before the field existed was made with the first rules.
    old = written.metadata.model_dump(exclude={"fill_rules"})
    assert SweepMetadata.model_validate(old).fill_rules == 1
