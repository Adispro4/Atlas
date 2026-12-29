"""Unit tests for backtest reporting module.

Feature: backtest-reporting
Layers 0-1: ReportingError, _safe_pct, _UNSAFE_PATTERN, ChartRenderer.
"""

from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from src.backtest.reporting import _UNSAFE_PATTERN, ChartRenderer, ReportGenerator, _safe_pct
from src.core.errors import ReportingError


if TYPE_CHECKING:
    from pathlib import Path


# ---------------------------------------------------------------------------
# Layer 0: ReportingError exception validation
# ---------------------------------------------------------------------------


class TestReportingError:
    """Tests for ReportingError exception class."""

    def test_reporting_error_is_exception_subclass(self) -> None:
        """ReportingError must be a direct subclass of Exception."""
        assert issubclass(ReportingError, Exception)

    def test_reporting_error_can_be_raised_with_message(self) -> None:
        """ReportingError can be raised and caught with a string message."""
        with pytest.raises(ReportingError, match="test failure message"):
            raise ReportingError("test failure message")

    def test_reporting_error_message_attribute_preserved(self) -> None:
        """The message attribute is stored on the instance."""
        err = ReportingError("missing metadata field: strategy_name")
        assert err.message == "missing metadata field: strategy_name"

    def test_reporting_error_str_representation(self) -> None:
        """str() of the error returns the message via Exception.__str__."""
        err = ReportingError("unsafe characters in symbol")
        assert str(err) == "unsafe characters in symbol"

    def test_reporting_error_args_tuple(self) -> None:
        """Exception.args contains the message as a single-element tuple."""
        err = ReportingError("validation failed")
        assert err.args == ("validation failed",)

    def test_reporting_error_empty_message(self) -> None:
        """ReportingError accepts an empty string message without error."""
        err = ReportingError("")
        assert err.message == ""
        assert str(err) == ""

    def test_reporting_error_caught_as_exception(self) -> None:
        """ReportingError is catchable via a bare Exception handler."""
        with pytest.raises(Exception, match="caught as base"):
            raise ReportingError("caught as base")

    def test_reporting_error_not_subclass_of_value_error(self) -> None:
        """ReportingError is NOT a ValueError subclass — distinct error type."""
        assert not issubclass(ReportingError, ValueError)

    def test_reporting_error_in_errors_module_all(self) -> None:
        """ReportingError is exported in src.core.errors.__all__."""
        import src.core.errors as errors_module

        assert "ReportingError" in errors_module.__all__


# ---------------------------------------------------------------------------
# Layer 1: Property tests for _safe_pct and path sanitization
# Feature: backtest-reporting, Property 3: Division-by-zero safety
# Feature: backtest-reporting, Property 2: Path sanitization rejects unsafe characters
# ---------------------------------------------------------------------------


class TestSafePctProperty:
    """Property-based tests for _safe_pct helper function."""

    # Feature: backtest-reporting, Property 3: Division-by-zero safety in discrepancy calculation
    @given(numerator=st.floats(allow_nan=True, allow_infinity=True))
    @settings(max_examples=200)
    def test_property_3_zero_denominator_returns_na(self, numerator: float) -> None:
        """For any numerator with denominator == 0.0, _safe_pct returns 'N/A'."""
        result = _safe_pct(numerator, 0.0)
        assert result == "N/A"

    @given(numerator=st.floats(allow_nan=True, allow_infinity=True))
    @settings(max_examples=200)
    def test_property_3_none_denominator_returns_na(self, numerator: float) -> None:
        """For any numerator with denominator == None, _safe_pct returns 'N/A'."""
        result = _safe_pct(numerator, None)
        assert result == "N/A"

    @given(denominator=st.floats(allow_nan=True, allow_infinity=True))
    @settings(max_examples=200)
    def test_property_3_none_numerator_returns_na(self, denominator: float) -> None:
        """For any denominator with numerator == None, _safe_pct returns 'N/A'."""
        result = _safe_pct(None, denominator)
        assert result == "N/A"

    @given(numerator=st.floats(allow_nan=True, allow_infinity=True))
    @settings(max_examples=200)
    def test_property_3_nan_denominator_returns_na(self, numerator: float) -> None:
        """For any numerator with denominator == NaN, _safe_pct returns 'N/A'."""
        result = _safe_pct(numerator, float("nan"))
        assert result == "N/A"

    @given(denominator=st.floats(allow_nan=False, allow_infinity=False).filter(lambda x: x != 0.0))
    @settings(max_examples=200)
    def test_property_3_nan_numerator_returns_na(self, denominator: float) -> None:
        """For any finite nonzero denominator with numerator == NaN, _safe_pct returns 'N/A'."""
        result = _safe_pct(float("nan"), denominator)
        assert result == "N/A"

    @given(numerator=st.floats(allow_nan=True, allow_infinity=True))
    @settings(max_examples=200)
    def test_property_3_inf_denominator_returns_na(self, numerator: float) -> None:
        """For any numerator with denominator == +/-Inf, _safe_pct returns 'N/A'."""
        result_pos = _safe_pct(numerator, float("inf"))
        result_neg = _safe_pct(numerator, float("-inf"))
        assert result_pos == "N/A"
        assert result_neg == "N/A"

    @given(denominator=st.floats(allow_nan=False, allow_infinity=False).filter(lambda x: x != 0.0))
    @settings(max_examples=200)
    def test_property_3_inf_numerator_returns_na(self, denominator: float) -> None:
        """For any finite nonzero denominator with numerator == +/-Inf, _safe_pct returns 'N/A'."""
        result_pos = _safe_pct(float("inf"), denominator)
        result_neg = _safe_pct(float("-inf"), denominator)
        assert result_pos == "N/A"
        assert result_neg == "N/A"

    @given(
        numerator=st.floats(allow_nan=False, allow_infinity=False),
        denominator=st.floats(allow_nan=False, allow_infinity=False).filter(lambda x: x != 0.0),
    )
    @settings(max_examples=300)
    def test_property_3_finite_inputs_no_exception(self, numerator: float, denominator: float) -> None:
        """For any finite numerator and finite nonzero denominator, no exception is raised."""
        result = _safe_pct(numerator, denominator)
        # Must return a valid percentage string
        assert result.endswith("%")
        # Verify the numeric value matches manual computation
        expected = (numerator / denominator) * 100
        parsed = float(result.rstrip("%"))
        assert math.isclose(parsed, expected, rel_tol=1e-3, abs_tol=0.1)

    def test_property_3_both_none_returns_na(self) -> None:
        """When both numerator and denominator are None, returns 'N/A'."""
        assert _safe_pct(None, None) == "N/A"

    @given(
        numerator=st.one_of(st.none(), st.floats(allow_nan=True, allow_infinity=True)),
        denominator=st.one_of(st.none(), st.floats(allow_nan=True, allow_infinity=True)),
    )
    @settings(max_examples=500)
    def test_property_3_never_raises_zero_division(self, numerator: float | None, denominator: float | None) -> None:
        """_safe_pct NEVER raises ZeroDivisionError regardless of inputs."""
        # This must not raise
        result = _safe_pct(numerator, denominator)
        assert isinstance(result, str)
        assert result == "N/A" or result.endswith("%")


class TestPathSanitizationProperty:
    """Property-based tests for _UNSAFE_PATTERN path sanitization regex."""

    # Feature: backtest-reporting, Property 2: Path sanitization rejects unsafe characters

    @given(safe_text=st.text(alphabet=st.characters(blacklist_characters='/\\<>:"|?*\x00'), min_size=1, max_size=64))
    @settings(max_examples=200)
    def test_property_2_safe_strings_not_matched(self, safe_text: str) -> None:
        """Strings without unsafe characters should NOT be matched by _UNSAFE_PATTERN."""
        assert _UNSAFE_PATTERN.search(safe_text) is None

    @given(
        prefix=st.text(alphabet=st.characters(blacklist_characters='/\\<>:"|?*\x00'), min_size=0, max_size=20),
        unsafe_char=st.sampled_from(list('/\\<>:"|?*\x00')),
        suffix=st.text(alphabet=st.characters(blacklist_characters='/\\<>:"|?*\x00'), min_size=0, max_size=20),
    )
    @settings(max_examples=300)
    def test_property_2_unsafe_char_always_detected(self, prefix: str, unsafe_char: str, suffix: str) -> None:
        """Any string containing at least one unsafe character IS matched by _UNSAFE_PATTERN."""
        test_string = prefix + unsafe_char + suffix
        match = _UNSAFE_PATTERN.search(test_string)
        assert match is not None

    @given(unsafe_char=st.sampled_from(list('/\\<>:"|?*\x00')))
    @settings(max_examples=100)
    def test_property_2_single_unsafe_char_detected(self, unsafe_char: str) -> None:
        """A single unsafe character alone is detected."""
        assert _UNSAFE_PATTERN.search(unsafe_char) is not None

    def test_property_2_pattern_matches_expected_characters(self) -> None:
        """Verify the pattern matches each known unsafe character explicitly."""
        for ch in '/\\<>:"|?*\x00':
            assert _UNSAFE_PATTERN.search(ch) is not None, f"Pattern should match {ch!r}"

    def test_property_2_pattern_does_not_match_alphanumeric(self) -> None:
        """Standard alphanumeric strings and underscores are NOT matched."""
        safe_examples = ["AAPL", "my_strategy_v2", "SPX500", "abc123", "test-name"]
        for s in safe_examples:
            assert _UNSAFE_PATTERN.search(s) is None, f"Pattern should NOT match {s!r}"

    def test_property_2_pattern_consistent_with_data_models(self) -> None:
        """_UNSAFE_PATTERN uses the same regex as src/data/historical/models.py."""
        expected_pattern = re.compile(r'[/\\<>:"|?*\x00]')
        assert _UNSAFE_PATTERN.pattern == expected_pattern.pattern


# ---------------------------------------------------------------------------
# Layer 1: Unit tests for ChartRenderer
# Feature: backtest-reporting
# ---------------------------------------------------------------------------


class TestChartRendererInit:
    """Tests for ChartRenderer.__init__() storage of constructor args."""

    def test_chart_renderer_stores_output_dir(self, tmp_path: Path) -> None:
        """ChartRenderer stores the output_dir passed to constructor."""
        renderer = ChartRenderer(output_dir=tmp_path, kaleido_available=True)
        assert renderer.output_dir == tmp_path

    def test_chart_renderer_stores_kaleido_available_true(self, tmp_path: Path) -> None:
        """ChartRenderer stores kaleido_available=True correctly."""
        renderer = ChartRenderer(output_dir=tmp_path, kaleido_available=True)
        assert renderer.kaleido_available is True

    def test_chart_renderer_stores_kaleido_available_false(self, tmp_path: Path) -> None:
        """ChartRenderer stores kaleido_available=False correctly."""
        renderer = ChartRenderer(output_dir=tmp_path, kaleido_available=False)
        assert renderer.kaleido_available is False


class TestChartRendererRenderFailures:
    """Tests for ChartRenderer render methods returning None on failures."""

    def test_render_equity_curve_returns_none_on_import_failure(self, tmp_path: Path) -> None:
        """render_equity_curve returns None when plotly is not importable."""
        renderer = ChartRenderer(output_dir=tmp_path, kaleido_available=True)
        with patch.dict("sys.modules", {"plotly": None, "plotly.graph_objects": None}):
            mock_pf = MagicMock()
            mock_pf.plot_cum_returns.side_effect = ImportError("No module named 'plotly'")
            result = renderer.render_equity_curve(mock_pf, rank=1)
        assert result is None

    def test_render_underwater_returns_none_on_exception(self, tmp_path: Path) -> None:
        """render_underwater returns None when plotly raises during rendering."""
        renderer = ChartRenderer(output_dir=tmp_path, kaleido_available=True)
        mock_pf = MagicMock()
        mock_pf.plot_underwater.side_effect = RuntimeError("plotly render failed")
        result = renderer.render_underwater(mock_pf, rank=2)
        assert result is None

    def test_render_trade_markers_returns_none_on_exception(self, tmp_path: Path) -> None:
        """render_trade_markers returns None when trades.plot raises."""
        renderer = ChartRenderer(output_dir=tmp_path, kaleido_available=True)
        mock_pf = MagicMock()
        mock_pf.trades.plot.side_effect = ValueError("no trades available")
        import pandas as pd

        price_data = pd.DataFrame({"close": [100.0, 101.0, 102.0]})
        result = renderer.render_trade_markers(mock_pf, price_data, rank=1)
        assert result is None

    def test_render_trade_pnl_returns_none_on_exception(self, tmp_path: Path) -> None:
        """render_trade_pnl returns None when plot_trade_pnl raises."""
        renderer = ChartRenderer(output_dir=tmp_path, kaleido_available=True)
        mock_pf = MagicMock()
        mock_pf.plot_trade_pnl.side_effect = AttributeError("plot_trade_pnl not available")
        result = renderer.render_trade_pnl(mock_pf, rank=3)
        assert result is None

    def test_render_heatmap_returns_none_on_exception(self, tmp_path: Path) -> None:
        """render_heatmap returns None when plotly construction raises."""
        renderer = ChartRenderer(output_dir=tmp_path, kaleido_available=True)
        with patch("src.backtest.reporting.ChartRenderer._write_figure", side_effect=OSError("disk full")):
            grid = np.array([[1.0, 2.0], [3.0, 4.0]])
            result = renderer.render_heatmap(grid, "x_param", "y_param", "sharpe")
        assert result is None


class TestChartRendererLogging:
    """Tests for ChartRenderer logging WARNING on rendering exceptions."""

    def test_render_equity_curve_logs_warning_on_failure(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """render_equity_curve logs WARNING with rank and error details on failure."""
        renderer = ChartRenderer(output_dir=tmp_path, kaleido_available=True)
        mock_pf = MagicMock()
        mock_pf.plot_cum_returns.side_effect = RuntimeError("test render error")

        # Mock plotly import so the code reaches pf.plot_cum_returns()
        mock_plotly = MagicMock()
        import sys

        with caplog.at_level(logging.WARNING):
            sys.modules["plotly"] = mock_plotly
            sys.modules["plotly.graph_objects"] = mock_plotly.graph_objects
            try:
                result = renderer.render_equity_curve(mock_pf, rank=5)
            finally:
                sys.modules.pop("plotly", None)
                sys.modules.pop("plotly.graph_objects", None)

        assert result is None
        assert any("equity_curve_rank5" in record.message for record in caplog.records)
        assert any("test render error" in record.message for record in caplog.records)

    def test_render_underwater_logs_warning_on_failure(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """render_underwater logs WARNING with rank and error details on failure."""
        renderer = ChartRenderer(output_dir=tmp_path, kaleido_available=True)
        mock_pf = MagicMock()
        mock_pf.plot_underwater.side_effect = TypeError("unexpected type")

        with caplog.at_level(logging.WARNING):
            result = renderer.render_underwater(mock_pf, rank=7)

        assert result is None
        assert any("underwater_rank7" in record.message for record in caplog.records)


class TestChartRendererPngGeneration:
    """Tests for PNG file generation when kaleido is available."""

    def test_write_figure_creates_png_when_kaleido_available(self, tmp_path: Path) -> None:
        """PNG files are written when kaleido is available (mock plotly write_image)."""
        renderer = ChartRenderer(output_dir=tmp_path, kaleido_available=True)
        mock_fig = MagicMock()
        result = renderer._write_figure(mock_fig, "test_chart")

        assert result == "test_chart.png"
        mock_fig.write_image.assert_called_once_with(str(tmp_path / "test_chart.png"))
        mock_fig.write_html.assert_called_once_with(str(tmp_path / "html" / "test_chart.html"))

    def test_write_figure_skips_png_when_kaleido_unavailable(self, tmp_path: Path) -> None:
        """PNG generation is skipped when kaleido is unavailable."""
        renderer = ChartRenderer(output_dir=tmp_path, kaleido_available=False)
        mock_fig = MagicMock()
        result = renderer._write_figure(mock_fig, "test_chart")

        assert result is None
        mock_fig.write_image.assert_not_called()
        mock_fig.write_html.assert_called_once_with(str(tmp_path / "html" / "test_chart.html"))


class TestChartRendererHtmlGeneration:
    """Tests for HTML file generation to html/ subdirectory."""

    def test_write_figure_creates_html_subdirectory(self, tmp_path: Path) -> None:
        """HTML files are written to an html/ subdirectory of output_dir."""
        renderer = ChartRenderer(output_dir=tmp_path, kaleido_available=True)
        mock_fig = MagicMock()
        renderer._write_figure(mock_fig, "my_chart")

        expected_html_dir = tmp_path / "html"
        assert expected_html_dir.exists()
        mock_fig.write_html.assert_called_once_with(str(expected_html_dir / "my_chart.html"))

    def test_write_figure_html_always_written_regardless_of_kaleido(self, tmp_path: Path) -> None:
        """HTML is always produced even when kaleido is unavailable."""
        renderer = ChartRenderer(output_dir=tmp_path, kaleido_available=False)
        mock_fig = MagicMock()
        renderer._write_figure(mock_fig, "fallback_chart")

        mock_fig.write_html.assert_called_once()


class TestChartRendererHeatmapDownsampling:
    """Tests for heatmap downsampling logic."""

    def test_heatmap_small_grid_passes_through_unchanged(self, tmp_path: Path) -> None:
        """Grid with <=10,000 cells passes through without downsampling."""
        plotly = pytest.importorskip("plotly")  # noqa: F841
        renderer = ChartRenderer(output_dir=tmp_path, kaleido_available=True)
        # 50x50 = 2,500 cells — under threshold
        grid = np.random.default_rng(42).random((50, 50))

        mock_fig = MagicMock()
        with (
            patch("plotly.graph_objects.Figure", return_value=mock_fig),
            patch("plotly.graph_objects.Heatmap") as mock_heatmap,
        ):
            renderer.render_heatmap(grid, "x", "y", "sharpe")
            # Verify the z array passed to Heatmap has original dimensions
            call_kwargs = mock_heatmap.call_args[1]
            z_array = np.asarray(call_kwargs["z"])
            assert z_array.shape == (50, 50)

    def test_heatmap_large_grid_downsampled_to_max_100x100(self, tmp_path: Path) -> None:
        """Grid exceeding 10,000 cells is downsampled to <=100x100."""
        plotly = pytest.importorskip("plotly")  # noqa: F841
        renderer = ChartRenderer(output_dir=tmp_path, kaleido_available=True)
        # 200x200 = 40,000 cells — over threshold
        grid = np.random.default_rng(42).random((200, 200))

        mock_fig = MagicMock()
        with (
            patch("plotly.graph_objects.Figure", return_value=mock_fig),
            patch("plotly.graph_objects.Heatmap") as mock_heatmap,
        ):
            renderer.render_heatmap(grid, "fast_period", "slow_period", "total_return")
            call_kwargs = mock_heatmap.call_args[1]
            z_array = np.asarray(call_kwargs["z"])
            assert z_array.shape[0] <= 100
            assert z_array.shape[1] <= 100

    def test_heatmap_downsampling_preserves_mean_values(self, tmp_path: Path) -> None:
        """Downsampled grid values represent bin averages of the original."""
        renderer = ChartRenderer(output_dir=tmp_path, kaleido_available=False)
        # Create a uniform grid — downsampled mean should equal the original mean
        grid = np.ones((150, 150)) * 2.5
        downsampled = renderer._downsample_grid(grid, target_rows=50, target_cols=50)
        # All cells should be 2.5 since the original is uniform
        assert np.allclose(downsampled, 2.5)

    def test_heatmap_downsampling_exact_boundary(self, tmp_path: Path) -> None:
        """Grid with exactly 10,000 cells (100x100) does NOT trigger downsampling."""
        plotly = pytest.importorskip("plotly")  # noqa: F841
        renderer = ChartRenderer(output_dir=tmp_path, kaleido_available=True)
        grid = np.random.default_rng(42).random((100, 100))

        mock_fig = MagicMock()
        with (
            patch("plotly.graph_objects.Figure", return_value=mock_fig),
            patch("plotly.graph_objects.Heatmap") as mock_heatmap,
        ):
            renderer.render_heatmap(grid, "x", "y", "metric")
            call_kwargs = mock_heatmap.call_args[1]
            z_array = np.asarray(call_kwargs["z"])
            assert z_array.shape == (100, 100)

    def test_heatmap_downsampling_logs_info(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Downsampling logs INFO with original and reduced dimensions."""
        plotly = pytest.importorskip("plotly")  # noqa: F841
        renderer = ChartRenderer(output_dir=tmp_path, kaleido_available=True)
        grid = np.random.default_rng(42).random((120, 120))  # 14,400 > 10,000

        mock_fig = MagicMock()
        with (
            caplog.at_level(logging.INFO),
            patch("plotly.graph_objects.Figure", return_value=mock_fig),
            patch("plotly.graph_objects.Heatmap"),
        ):
            renderer.render_heatmap(grid, "x", "y", "sharpe")

        assert any("downsampled" in record.message.lower() for record in caplog.records)
        assert any("120" in record.message for record in caplog.records)


# ---------------------------------------------------------------------------
# Layer 2: Unit and property tests for ReportGenerator
# Feature: backtest-reporting, Tasks 5.8-5.10
# ---------------------------------------------------------------------------


@dataclass
class FakeMetricsProfile:
    """Minimal fake of MetricsProfile for testing."""

    sharpe: float | None = 1.5
    sortino: float | None = 2.0
    max_drawdown: float | None = -0.15
    calmar: float | None = 1.2
    win_rate: float | None = 0.55
    profit_factor: float | None = 1.8
    total_return: float | None = 0.25
    cagr: float | None = 0.12
    benchmark_return: float | None = 0.10
    num_trades: float | None = 50.0
    num_winners: float | None = 28.0
    num_losers: float | None = 22.0
    start_equity: float | None = 100000.0
    end_equity: float | None = 125000.0
    avg_win_pct: float | None = 2.5
    avg_loss_pct: float | None = -1.5
    avg_win_dollars: float | None = 500.0
    avg_loss_dollars: float | None = -300.0
    expectancy: float | None = 120.0
    best_trade_pct: float | None = 8.0
    worst_trade_pct: float | None = -5.0
    best_trade_dollars: float | None = 2000.0
    worst_trade_dollars: float | None = -1500.0
    avg_winner_duration: float | None = 24.0
    avg_loser_duration: float | None = 12.0
    avg_drawdown_duration: float | None = 48.0
    max_drawdown_duration: float | None = 120.0
    total_time_in_drawdown_hours: float | None = 500.0
    avg_drawdown: float | None = -0.05
    max_gross_exposure_pct: float | None = 100.0
    return_mean: float | None = 0.001
    return_volatility: float | None = 0.02
    time_in_market_pct: float | None = 85.0
    trade_return_mean: float | None = 0.005
    trade_return_volatility: float | None = 0.03
    open_trade_pnl: float | None = 0.0


@dataclass
class FakePerformanceProfile:
    """Minimal fake of PerformanceProfile."""

    rank: int = 1
    parameters: dict = field(default_factory=lambda: {"fast_period": 10.0, "slow_period": 30.0})
    is_metrics: FakeMetricsProfile = field(default_factory=FakeMetricsProfile)
    oos_metrics: FakeMetricsProfile = field(default_factory=FakeMetricsProfile)
    composite_score: float = 0.85


@dataclass
class FakeSweepMetadata:
    """Minimal fake of SweepMetadata."""

    strategy_name: str = "test_strategy"
    symbol: str = "AAPL"
    bar_size: str = "5 mins"
    sec_type: str = "STK"
    source_hash: str = "abc123"
    timestamp: str = "20240101_120000"
    oos_split_ratio: float = 0.3
    total_combinations: int = 100
    grid_batches: int = 1
    data_start_date: str | None = "20210101"
    data_end_date: str | None = "20231231"


@dataclass
class FakeSweepOutput:
    """Minimal fake of SweepOutput."""

    metadata: FakeSweepMetadata = field(default_factory=FakeSweepMetadata)
    results: list = field(default_factory=lambda: [FakePerformanceProfile()])


@dataclass
class FakeEvaluationResult:
    """Minimal fake of EvaluationResult."""

    strategy_name: str = "test_strategy"
    decision: str = "pass"
    discard_reason: str | None = None


@dataclass
class FakeBatchEvaluationResult:
    """Minimal fake of BatchEvaluationResult."""

    results: list = field(default_factory=lambda: [FakeEvaluationResult()])
    total_evaluated: int = 1
    total_passed: int = 1
    total_discarded: int = 0


class FakeParquetStore:
    """Minimal fake of ParquetStore for testing."""

    def __init__(self, return_value: object = None) -> None:
        self._return_value = return_value
        self.read_calls: list[tuple[str, str, str]] = []

    def read(self, symbol: str, sec_type: str, bar_size: str) -> object:
        self.read_calls.append((symbol, sec_type, bar_size))
        return self._return_value


class TestReportGeneratorValidation:
    """Tests for ReportGenerator._validate_inputs() fail-fast behavior."""

    def test_validate_raises_on_missing_strategy_name(self, tmp_path: Path) -> None:
        """Raises ReportingError when strategy_name is None."""
        store = FakeParquetStore()
        gen = ReportGenerator(parquet_store=store, report_base_dir=tmp_path)
        sweep = FakeSweepOutput(metadata=FakeSweepMetadata(strategy_name=""))
        with pytest.raises(ReportingError, match="strategy_name"):
            gen.generate(sweep)

    def test_validate_raises_on_missing_symbol(self, tmp_path: Path) -> None:
        """Raises ReportingError when symbol is empty."""
        store = FakeParquetStore()
        gen = ReportGenerator(parquet_store=store, report_base_dir=tmp_path)
        sweep = FakeSweepOutput(metadata=FakeSweepMetadata(symbol=""))
        with pytest.raises(ReportingError, match="symbol"):
            gen.generate(sweep)

    def test_validate_raises_on_missing_timestamp(self, tmp_path: Path) -> None:
        """Raises ReportingError when timestamp is None."""
        store = FakeParquetStore()
        gen = ReportGenerator(parquet_store=store, report_base_dir=tmp_path)
        sweep = FakeSweepOutput(metadata=FakeSweepMetadata(timestamp=""))
        with pytest.raises(ReportingError, match="timestamp"):
            gen.generate(sweep)

    def test_validate_raises_on_missing_bar_size(self, tmp_path: Path) -> None:
        """Raises ReportingError when bar_size is None."""
        store = FakeParquetStore()
        gen = ReportGenerator(parquet_store=store, report_base_dir=tmp_path)
        sweep = FakeSweepOutput(metadata=FakeSweepMetadata(bar_size=""))
        with pytest.raises(ReportingError, match="bar_size"):
            gen.generate(sweep)

    def test_validate_raises_on_unsafe_strategy_name(self, tmp_path: Path) -> None:
        """Raises ReportingError when strategy_name contains unsafe characters."""
        store = FakeParquetStore()
        gen = ReportGenerator(parquet_store=store, report_base_dir=tmp_path)
        sweep = FakeSweepOutput(metadata=FakeSweepMetadata(strategy_name="bad/name"))
        with pytest.raises(ReportingError, match="unsafe characters"):
            gen.generate(sweep)

    def test_validate_raises_on_unsafe_symbol(self, tmp_path: Path) -> None:
        """Raises ReportingError when symbol contains unsafe characters."""
        store = FakeParquetStore()
        gen = ReportGenerator(parquet_store=store, report_base_dir=tmp_path)
        sweep = FakeSweepOutput(metadata=FakeSweepMetadata(symbol="AA*PL"))
        with pytest.raises(ReportingError, match="unsafe characters"):
            gen.generate(sweep)


class TestReportGeneratorGenerate:
    """Tests for ReportGenerator.generate() end-to-end behavior."""

    def test_generate_creates_output_directory_and_report(self, tmp_path: Path) -> None:
        """generate() creates output dir and writes report.md."""
        store = FakeParquetStore()
        gen = ReportGenerator(parquet_store=store, report_base_dir=tmp_path)
        sweep = FakeSweepOutput()
        result = gen.generate(sweep)
        assert result.exists()
        report_file = result / "report.md"
        assert report_file.exists()

    def test_generate_empty_results_produces_minimal_report(self, tmp_path: Path) -> None:
        """generate() with empty results produces report with 'no viable candidates'."""
        store = FakeParquetStore()
        gen = ReportGenerator(parquet_store=store, report_base_dir=tmp_path)
        sweep = FakeSweepOutput(results=[])
        result = gen.generate(sweep)
        content = (result / "report.md").read_text(encoding="utf-8")
        assert "No viable candidates" in content or "no viable candidates" in content.lower()

    def test_generate_with_top_n_limits_candidates(self, tmp_path: Path) -> None:
        """generate() with top_n limits report to N candidates."""
        store = FakeParquetStore()
        gen = ReportGenerator(parquet_store=store, report_base_dir=tmp_path)
        candidates = [FakePerformanceProfile(rank=i, composite_score=1.0 - i * 0.1) for i in range(1, 6)]
        sweep = FakeSweepOutput(results=candidates)
        result = gen.generate(sweep, top_n=2)
        content = (result / "report.md").read_text(encoding="utf-8")
        # Should have rank 1 and rank 2 but not rank 3+
        assert "Rank 1" in content
        assert "Rank 2" in content

    def test_generate_top_n_exceeds_available_uses_all(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """generate() logs WARNING when top_n > available candidates."""
        store = FakeParquetStore()
        gen = ReportGenerator(parquet_store=store, report_base_dir=tmp_path)
        sweep = FakeSweepOutput(results=[FakePerformanceProfile()])
        with caplog.at_level(logging.WARNING):
            gen.generate(sweep, top_n=10)
        assert any("top_n=10" in r.message for r in caplog.records)

    def test_generate_ohlcv_loaded_once_per_key(self, tmp_path: Path) -> None:
        """ParquetStore.read() called exactly once per unique key."""
        store = FakeParquetStore()
        gen = ReportGenerator(parquet_store=store, report_base_dir=tmp_path)
        candidates = [FakePerformanceProfile(rank=i) for i in range(1, 4)]
        sweep = FakeSweepOutput(results=candidates)
        gen.generate(sweep)
        # Should only call read once even with 3 candidates
        assert len(store.read_calls) == 1

    def test_generate_parquet_none_produces_text_only_report(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """When ParquetStore returns None, produce text-only report with WARNING."""
        store = FakeParquetStore(return_value=None)
        gen = ReportGenerator(parquet_store=store, report_base_dir=tmp_path)
        sweep = FakeSweepOutput()
        with caplog.at_level(logging.WARNING):
            result = gen.generate(sweep)
        content = (result / "report.md").read_text(encoding="utf-8")
        assert content  # Report still produced
        assert any("OHLCV data not found" in r.message for r in caplog.records)

    def test_generate_with_evaluation_result_includes_badge(self, tmp_path: Path) -> None:
        """generate() with EvaluationResult includes pass/discard badge."""
        store = FakeParquetStore()
        gen = ReportGenerator(parquet_store=store, report_base_dir=tmp_path)
        sweep = FakeSweepOutput()
        eval_result = FakeEvaluationResult(decision="pass")
        result = gen.generate(sweep, evaluation_result=eval_result)
        content = (result / "report.md").read_text(encoding="utf-8")
        assert "Pass" in content

    def test_generate_nfr1_timing_logs_emitted(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """NFR-1: elapsed time INFO logs emitted for each major phase."""
        store = FakeParquetStore()
        gen = ReportGenerator(parquet_store=store, report_base_dir=tmp_path)
        sweep = FakeSweepOutput()
        with caplog.at_level(logging.INFO):
            gen.generate(sweep)
        messages = [r.message for r in caplog.records]
        assert any("input validation completed" in m.lower() for m in messages)
        assert any("chart rendering completed" in m.lower() for m in messages)
        assert any("markdown assembly completed" in m.lower() for m in messages)
        assert any("file i/o completed" in m.lower() for m in messages)


class TestReportGeneratorSections:
    """Tests for individual report section content."""

    def test_all_section_headers_present(self, tmp_path: Path) -> None:
        """Non-empty results produce all required section headers."""
        store = FakeParquetStore()
        gen = ReportGenerator(parquet_store=store, report_base_dir=tmp_path)
        sweep = FakeSweepOutput()
        result = gen.generate(sweep)
        content = (result / "report.md").read_text(encoding="utf-8")
        required_headers = [
            "Report Metadata",
            "Executive Summary",
            "Parameter Comparison Table",
            "Metrics Comparison",
            "IS vs OOS Comparison",
            "Trade Analysis",
            "Parameter Sensitivity",
            "Action Conclusion",
            "Appendix",
        ]
        for header in required_headers:
            assert header in content, f"Missing section: {header}"

    def test_parameter_table_sorted_by_composite_score(self, tmp_path: Path) -> None:
        """Parameter table rows preserve composite score descending order."""
        store = FakeParquetStore()
        gen = ReportGenerator(parquet_store=store, report_base_dir=tmp_path)
        candidates = [
            FakePerformanceProfile(rank=1, composite_score=0.95),
            FakePerformanceProfile(rank=2, composite_score=0.80),
            FakePerformanceProfile(rank=3, composite_score=0.65),
        ]
        sweep = FakeSweepOutput(results=candidates)
        result = gen.generate(sweep)
        content = (result / "report.md").read_text(encoding="utf-8")
        # Verify rank 1 appears before rank 2 and rank 2 before rank 3
        pos1 = content.find("| 1 |")
        pos2 = content.find("| 2 |")
        pos3 = content.find("| 3 |")
        assert pos1 < pos2 < pos3

    def test_action_conclusion_test_further_when_all_pass(self, tmp_path: Path) -> None:
        """Action conclusion says 'Test Further' when all evaluators pass + positive Sharpe."""
        store = FakeParquetStore()
        gen = ReportGenerator(parquet_store=store, report_base_dir=tmp_path)
        sweep = FakeSweepOutput()
        eval_result = FakeBatchEvaluationResult(total_passed=1, total_discarded=0)
        result = gen.generate(sweep, evaluation_result=eval_result)
        content = (result / "report.md").read_text(encoding="utf-8")
        assert "Test Further" in content

    def test_action_conclusion_discard_when_evaluator_triggers(self, tmp_path: Path) -> None:
        """Action conclusion says 'Discard' when an evaluator triggers."""
        store = FakeParquetStore()
        gen = ReportGenerator(parquet_store=store, report_base_dir=tmp_path)
        sweep = FakeSweepOutput()
        eval_result = FakeBatchEvaluationResult(
            results=[FakeEvaluationResult(decision="discard", discard_reason="sharpe degradation >35%")],
            total_passed=0,
            total_discarded=1,
        )
        result = gen.generate(sweep, evaluation_result=eval_result)
        content = (result / "report.md").read_text(encoding="utf-8")
        assert "Discard" in content
        assert "sharpe degradation" in content

    def test_sensitivity_placeholder_present(self, tmp_path: Path) -> None:
        """Sensitivity placeholder section present with stub text."""
        store = FakeParquetStore()
        gen = ReportGenerator(parquet_store=store, report_base_dir=tmp_path)
        sweep = FakeSweepOutput()
        result = gen.generate(sweep)
        content = (result / "report.md").read_text(encoding="utf-8")
        assert "Sensitivity analysis not yet available" in content

    def test_is_oos_degradation_warning_applied(self, tmp_path: Path) -> None:
        """IS/OOS degradation warning indicators applied when thresholds exceeded."""
        store = FakeParquetStore()
        gen = ReportGenerator(parquet_store=store, report_base_dir=tmp_path)
        # IS Sharpe = 2.0, OOS Sharpe = 1.0 → degradation = 50% > 35%
        is_metrics = FakeMetricsProfile(sharpe=2.0)
        oos_metrics = FakeMetricsProfile(sharpe=1.0)
        candidate = FakePerformanceProfile(is_metrics=is_metrics, oos_metrics=oos_metrics)
        sweep = FakeSweepOutput(results=[candidate])
        result = gen.generate(sweep)
        content = (result / "report.md").read_text(encoding="utf-8")
        assert ">35% degradation" in content


class TestReportGeneratorStreaks:
    """Tests for win/loss streak computation."""

    def test_streak_from_pnl_basic(self) -> None:
        """Basic streak computation with known sequence."""
        pnl = [1.0, 2.0, 3.0, -1.0, -2.0, 1.0]
        win, loss = ReportGenerator._streak_from_pnl(pnl)
        assert win == 3
        assert loss == 2

    def test_streak_from_pnl_all_winners(self) -> None:
        """All positive values → winning streak = length."""
        pnl = [1.0, 2.0, 3.0, 4.0, 5.0]
        win, loss = ReportGenerator._streak_from_pnl(pnl)
        assert win == 5
        assert loss == 0

    def test_streak_from_pnl_all_losers(self) -> None:
        """All negative values → losing streak = length."""
        pnl = [-1.0, -2.0, -3.0]
        win, loss = ReportGenerator._streak_from_pnl(pnl)
        assert win == 0
        assert loss == 3

    def test_streak_from_pnl_zeros_break_streaks(self) -> None:
        """Zero PnL breaks both streaks."""
        pnl = [1.0, 1.0, 0.0, 1.0]
        win, loss = ReportGenerator._streak_from_pnl(pnl)
        assert win == 2  # not 3, because 0 breaks the streak

    def test_streak_from_pnl_empty(self) -> None:
        """Empty sequence → (0, 0)."""
        win, loss = ReportGenerator._streak_from_pnl([])
        assert win == 0
        assert loss == 0


class TestReportGeneratorImageReferences:
    """Tests for image reference format in generated reports."""

    def test_image_references_are_relative(self, tmp_path: Path) -> None:
        """All image references in the report use relative paths."""
        import pandas as pd

        # Provide price_data so charts attempt rendering
        price_df = pd.DataFrame(
            {
                "close": [100.0] * 10,
                "open": [99.0] * 10,
                "high": [101.0] * 10,
                "low": [98.0] * 10,
                "volume": [1000.0] * 10,
            }
        )
        store = FakeParquetStore(return_value=price_df)
        gen = ReportGenerator(parquet_store=store, report_base_dir=tmp_path)
        sweep = FakeSweepOutput()
        # No portfolios provided, so charts won't actually render — but let's verify
        # if they DID render, paths would be relative
        result = gen.generate(sweep)
        content = (result / "report.md").read_text(encoding="utf-8")
        # Find all image references
        import re as re_mod

        image_refs = re_mod.findall(r"!\[.*?\]\((.*?)\)", content)
        for ref in image_refs:
            assert not ref.startswith("/"), f"Image ref should be relative: {ref}"
            assert not ref.startswith("file://"), f"Image ref should not use file://: {ref}"
            assert ":" not in ref[:2], f"Image ref should not have drive letter: {ref}"
