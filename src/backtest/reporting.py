"""Backtest reporting — Markdown report generation with vectorbt/plotly charts.

Produces comprehensive reports from parameter sweep results and evaluation
outcomes. Renders equity curves, drawdowns, trade markers, and parameter
heatmaps using vectorbt's built-in plotly integration with headless-only
rendering (kaleido backend for PNG, write_html for interactive).

Classes:
    ChartRenderer: Renders vectorbt/plotly charts to PNG and HTML files.
    ReportGenerator: Assembles Markdown reports (Layer 2 — implemented later).

Functions:
    _safe_pct: Division-safe percentage formatting helper.
"""

from __future__ import annotations

import logging
import math
import re
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from pathlib import Path

    import numpy as np
    import pandas as pd
    from numpy.typing import NDArray

logger = logging.getLogger(__name__)

__all__: list[str] = [
    "ChartRenderer",
    "ReportGenerator",
]

_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}

# Filesystem safety pattern — matches characters unsafe for path components.
# Copied from src/data/historical/models.py to avoid circular dependency.
_UNSAFE_PATTERN: re.Pattern[str] = re.compile(r'[/\\<>:"|?*\x00]')

# Maximum number of heatmap cells before downsampling is triggered.
_HEATMAP_MAX_CELLS: int = 10_000

# Maximum bins per axis when downsampling large heatmaps.
_HEATMAP_MAX_BINS: int = 100


def _safe_pct(numerator: float | None, denominator: float | None) -> str:
    """Compute percentage safely, returning 'N/A' for non-finite inputs.

    Guards against ZeroDivisionError, None, NaN, and Inf in both
    numerator and denominator. Used in discrepancy and degradation
    calculations throughout the report.

    Parameters
    ----------
    numerator : float | None
        The dividend value.
    denominator : float | None
        The divisor value.

    Returns
    -------
    str
        Formatted percentage string (e.g. "42.5%") or "N/A" if the
        computation would be unsafe.
    """
    if denominator is None:
        return "N/A"
    if numerator is None:
        return "N/A"
    if not math.isfinite(denominator) or denominator == 0.0:
        return "N/A"
    if not math.isfinite(numerator):
        return "N/A"
    return f"{(numerator / denominator) * 100:.1f}%"


class ChartRenderer:
    """Renders vectorbt/plotly charts to PNG and HTML files.

    All vectorbt and plotly imports are deferred to function scope inside
    render methods to avoid import-time failures when these optional
    dependencies are unavailable.

    Parameters
    ----------
    output_dir : Path
        Directory where chart files will be written.
    kaleido_available : bool
        Whether kaleido is importable for static PNG export. When False,
        PNG generation is skipped and only HTML is produced.
    """

    def __init__(self, output_dir: Path, kaleido_available: bool) -> None:
        self._output_dir: Path = output_dir
        self._kaleido_available: bool = kaleido_available

    @property
    def output_dir(self) -> Path:
        """The output directory for chart files."""
        return self._output_dir

    @property
    def kaleido_available(self) -> bool:
        """Whether kaleido is available for PNG export."""
        return self._kaleido_available

    def render_equity_curve(self, pf: object, rank: int) -> str | None:
        """Render equity curve chart from a vectorbt Portfolio.

        Parameters
        ----------
        pf : object
            A vectorbt Portfolio instance.
        rank : int
            Candidate rank (used in filenames).

        Returns
        -------
        str | None
            Relative filename of the PNG chart, or None on failure.
        """
        try:
            import plotly.graph_objects as go  # type: ignore[import-untyped]  # noqa: F401

            fig = pf.plot_cum_returns()  # type: ignore[attr-defined]
            return self._write_figure(fig, f"equity_curve_rank{rank}")
        except Exception as exc:
            logger.warning(
                "Chart render failed for equity_curve_rank%d: %s",
                rank,
                exc,
                extra=_DOMAIN,
            )
            return None

    def render_underwater(self, pf: object, rank: int) -> str | None:
        """Render underwater (drawdown) plot from a vectorbt Portfolio.

        Parameters
        ----------
        pf : object
            A vectorbt Portfolio instance.
        rank : int
            Candidate rank (used in filenames).

        Returns
        -------
        str | None
            Relative filename of the PNG chart, or None on failure.
        """
        try:
            import plotly.graph_objects as go  # noqa: F401

            fig = pf.plot_underwater()  # type: ignore[attr-defined]
            return self._write_figure(fig, f"underwater_rank{rank}")
        except Exception as exc:
            logger.warning(
                "Chart render failed for underwater_rank%d: %s",
                rank,
                exc,
                extra=_DOMAIN,
            )
            return None

    def render_trade_markers(self, pf: object, price_data: pd.DataFrame, rank: int) -> str | None:
        """Render trade entry/exit markers on a price chart.

        Parameters
        ----------
        pf : object
            A vectorbt Portfolio instance.
        price_data : pd.DataFrame
            OHLCV DataFrame for the symbol.
        rank : int
            Candidate rank (used in filenames).

        Returns
        -------
        str | None
            Relative filename of the PNG chart, or None on failure.
        """
        try:
            import plotly.graph_objects as go  # noqa: F401

            fig = pf.trades.plot(close=price_data["close"])  # type: ignore[attr-defined]
            return self._write_figure(fig, f"trade_markers_rank{rank}")
        except Exception as exc:
            logger.warning(
                "Chart render failed for trade_markers_rank%d: %s",
                rank,
                exc,
                extra=_DOMAIN,
            )
            return None

    def render_trade_pnl(self, pf: object, rank: int) -> str | None:
        """Render per-trade PnL bar chart.

        Parameters
        ----------
        pf : object
            A vectorbt Portfolio instance.
        rank : int
            Candidate rank (used in filenames).

        Returns
        -------
        str | None
            Relative filename of the PNG chart, or None on failure.
        """
        try:
            import plotly.graph_objects as go  # noqa: F401

            fig = pf.plot_trade_pnl()  # type: ignore[attr-defined]
            return self._write_figure(fig, f"trade_pnl_rank{rank}")
        except Exception as exc:
            logger.warning(
                "Chart render failed for trade_pnl_rank%d: %s",
                rank,
                exc,
                extra=_DOMAIN,
            )
            return None

    def render_heatmap(
        self,
        metric_grid: NDArray[np.float64],
        x_label: str,
        y_label: str,
        metric_name: str,
    ) -> str | None:
        """Render a 2-D parameter heatmap.

        When the parameter grid exceeds 10,000 combinations, the grid is
        downsampled by binning each axis into at most 100 bins and averaging
        metric values within each bin.

        Parameters
        ----------
        metric_grid : np.ndarray
            2-D array of metric values (rows=y_param, cols=x_param).
        x_label : str
            Label for the x-axis parameter.
        y_label : str
            Label for the y-axis parameter.
        metric_name : str
            Name of the metric being displayed (used in title and filename).

        Returns
        -------
        str | None
            Relative filename of the PNG chart, or None on failure.
        """
        try:
            import numpy as np
            import plotly.graph_objects as go

            grid = np.asarray(metric_grid, dtype=np.float64)

            # Downsample if grid exceeds threshold
            original_rows, original_cols = grid.shape
            total_cells = original_rows * original_cols

            if total_cells > _HEATMAP_MAX_CELLS:
                target_rows = min(original_rows, _HEATMAP_MAX_BINS)
                target_cols = min(original_cols, _HEATMAP_MAX_BINS)

                grid = self._downsample_grid(grid, target_rows, target_cols)

                logger.info(
                    "Heatmap downsampled from %dx%d (%d cells) to %dx%d (%d cells) for %s",
                    original_rows,
                    original_cols,
                    total_cells,
                    grid.shape[0],
                    grid.shape[1],
                    grid.shape[0] * grid.shape[1],
                    metric_name,
                    extra=_DOMAIN,
                )

            fig = go.Figure(
                data=go.Heatmap(
                    z=grid,
                    colorscale="RdYlGn",
                    colorbar={"title": metric_name},
                ),
            )
            fig.update_layout(
                title=f"Parameter Heatmap: {metric_name}",
                xaxis_title=x_label,
                yaxis_title=y_label,
            )

            return self._write_figure(fig, f"heatmap_{metric_name.lower().replace(' ', '_')}")
        except Exception as exc:
            logger.warning(
                "Chart render failed for heatmap_%s: %s",
                metric_name,
                exc,
                extra=_DOMAIN,
            )
            return None

    def _downsample_grid(self, grid: NDArray[np.float64], target_rows: int, target_cols: int) -> NDArray[np.float64]:
        """Downsample a 2-D metric grid by binning and averaging.

        Uses pandas.cut() to assign each row/column index to a bin, then
        computes the mean within each bin cell.

        Parameters
        ----------
        grid : np.ndarray
            Original 2-D metric array.
        target_rows : int
            Maximum number of output rows.
        target_cols : int
            Maximum number of output columns.

        Returns
        -------
        np.ndarray
            Downsampled 2-D array with shape <= (target_rows, target_cols).
        """
        import numpy as np
        import pandas as pd

        rows, cols = grid.shape

        # Bin row indices
        row_indices = np.arange(rows)
        row_bins = pd.cut(row_indices, bins=target_rows, labels=False, include_lowest=True)

        # Bin column indices
        col_indices = np.arange(cols)
        col_bins = pd.cut(col_indices, bins=target_cols, labels=False, include_lowest=True)

        # Build output grid by averaging within each (row_bin, col_bin) cell
        n_row_bins = int(row_bins.max()) + 1
        n_col_bins = int(col_bins.max()) + 1
        result = np.full((n_row_bins, n_col_bins), np.nan, dtype=np.float64)

        for rb in range(n_row_bins):
            row_mask = row_bins == rb
            for cb in range(n_col_bins):
                col_mask = col_bins == cb
                cell_values = grid[np.ix_(row_mask, col_mask)]
                finite_values = cell_values[np.isfinite(cell_values)]
                if len(finite_values) > 0:
                    result[rb, cb] = float(np.mean(finite_values))

        return result

    def _write_figure(self, fig: object, base_name: str) -> str | None:
        """Write a plotly figure to PNG and HTML files.

        Parameters
        ----------
        fig : object
            A plotly Figure instance.
        base_name : str
            Base filename without extension.

        Returns
        -------
        str | None
            Relative PNG filename if written, or None if only HTML was produced.
        """
        html_dir = self._output_dir / "html"
        html_dir.mkdir(parents=True, exist_ok=True)

        # Always write HTML
        html_path = html_dir / f"{base_name}.html"
        fig.write_html(str(html_path))  # type: ignore[attr-defined]

        # Write PNG only if kaleido is available
        png_filename: str | None = None
        if self._kaleido_available:
            png_path = self._output_dir / f"{base_name}.png"
            fig.write_image(str(png_path))  # type: ignore[attr-defined]
            png_filename = f"{base_name}.png"
        else:
            logger.warning(
                "kaleido unavailable — skipping PNG for %s (HTML still generated)",
                base_name,
                extra=_DOMAIN,
            )

        return png_filename


# ── Layer 2: ReportGenerator ──────────────────────────────────────────────────

# Default tolerance for metrics discrepancy flagging (5%)
_DISCREPANCY_TOLERANCE: float = 0.05


class ReportGenerator:
    """Assembles Markdown reports from sweep results and evaluation outcomes.

    Consumes SweepOutput (ranked candidates with IS/OOS metrics), optional
    EvaluationResult (per-evaluator pass/discard outcomes), and optional
    pre-computed vectorbt Portfolio objects. Produces a comprehensive Markdown
    report with embedded chart references and writes it to the filesystem.

    Parameters
    ----------
    parquet_store : ParquetStore
        Store for loading OHLCV price data (used for chart rendering).
    report_base_dir : Path
        Root directory under which reports are written. Defaults to
        ``research/reports``.
    """

    def __init__(self, parquet_store: object, report_base_dir: Path | None = None) -> None:
        import pathlib

        self._parquet_store = parquet_store
        self._report_base_dir: pathlib.Path = (
            pathlib.Path(report_base_dir) if report_base_dir is not None else pathlib.Path("research/reports")
        )

    def generate(
        self,
        sweep_output: object,
        evaluation_result: object | None = None,
        top_n: int | None = None,
        portfolios: list[object] | None = None,
        sensitivity_result: object | None = None,
    ) -> Path:
        """Generate a full Markdown report from sweep results.

        Returns the output directory where report.md and charts are written.

        Raises ReportingError on input validation failure and OSError on
        file write failure.
        """
        import pathlib
        import time as time_mod

        # ── Phase 1: Input validation ──
        t0 = time_mod.perf_counter()
        self._validate_and_sanitize(sweep_output)
        metadata = sweep_output.metadata  # type: ignore[attr-defined]
        strategy_name: str = metadata.strategy_name
        symbol: str = metadata.symbol
        logger.info("Report input validation completed in %.3fs", time_mod.perf_counter() - t0, extra=_DOMAIN)

        # ── Phase 2: Determine candidate list ──
        effective_results = self._resolve_candidates(sweep_output, top_n)

        # ── Phase 3: Load OHLCV data ──
        t1 = time_mod.perf_counter()
        price_data = self._load_price_data(metadata)
        logger.info("Portfolio re-instantiation completed in %.3fs", time_mod.perf_counter() - t1, extra=_DOMAIN)

        # ── Phase 4: Chart rendering ──
        t2 = time_mod.perf_counter()
        output_dir = self._create_output_dir(strategy_name, symbol)
        chart_filenames, chart_count = self._render_charts(effective_results, portfolios, price_data, output_dir)
        logger.info(
            "Chart rendering completed in %.3fs (%d charts)", time_mod.perf_counter() - t2, chart_count, extra=_DOMAIN
        )

        # ── Phase 5: Markdown assembly ──
        t3 = time_mod.perf_counter()
        markdown_content = self._assemble_markdown(
            metadata, effective_results, evaluation_result, portfolios, chart_filenames, sensitivity_result
        )
        logger.info("Markdown assembly completed in %.3fs", time_mod.perf_counter() - t3, extra=_DOMAIN)

        # ── Phase 6: File I/O ──
        t4 = time_mod.perf_counter()
        report_path = output_dir / "report.md"
        report_path.write_text(markdown_content, encoding="utf-8")
        logger.info("File I/O completed in %.3fs", time_mod.perf_counter() - t4, extra=_DOMAIN)

        return pathlib.Path(output_dir)

    # ── Private orchestration helpers ──

    def _validate_and_sanitize(self, sweep_output: object) -> None:
        """Validate inputs and sanitize path components. Raises ReportingError."""
        from src.core.errors import ReportingError

        self._validate_inputs(sweep_output)
        metadata = sweep_output.metadata  # type: ignore[attr-defined]

        if _UNSAFE_PATTERN.search(metadata.strategy_name):
            raise ReportingError(
                f"strategy_name contains unsafe characters: {metadata.strategy_name!r} "
                f"(matched pattern: {_UNSAFE_PATTERN.pattern})"
            )
        if _UNSAFE_PATTERN.search(metadata.symbol):
            raise ReportingError(
                f"symbol contains unsafe characters: {metadata.symbol!r} (matched pattern: {_UNSAFE_PATTERN.pattern})"
            )

    def _resolve_candidates(self, sweep_output: object, top_n: int | None) -> list[object]:
        """Determine effective candidate list, handling top_n overflow."""
        results: list[object] = sweep_output.results  # type: ignore[attr-defined]
        if top_n is None:
            return list(results)
        if top_n > len(results):
            logger.warning(
                "top_n=%d exceeds available candidates (%d) — using all available",
                top_n,
                len(results),
                extra=_DOMAIN,
            )
        return results[: min(top_n, len(results))]

    def _load_price_data(self, metadata: object) -> object | None:
        """Load OHLCV data from ParquetStore (once per unique key)."""
        symbol = metadata.symbol  # type: ignore[attr-defined]
        sec_type = metadata.sec_type  # type: ignore[attr-defined]
        bar_size = metadata.bar_size  # type: ignore[attr-defined]

        loaded = self._parquet_store.read(symbol, sec_type, bar_size)  # type: ignore[attr-defined]
        if loaded is None:
            logger.warning(
                "OHLCV data not found for %s/%s. "
                "Run: research.py download --symbols %s --bar-size %s then re-run report generation.",
                symbol,
                bar_size,
                symbol,
                bar_size,
                extra=_DOMAIN,
            )
        return loaded  # type: ignore[no-any-return]

    def _create_output_dir(self, strategy_name: str, symbol: str) -> Path:
        """Create and return the timestamped output directory."""
        import pathlib
        from datetime import UTC, datetime

        timestamp_str = datetime.now(tz=UTC).strftime("%Y%m%d_%H%M%S")
        output_dir = self._report_base_dir / strategy_name / symbol / timestamp_str
        output_dir.mkdir(parents=True, exist_ok=True)
        return pathlib.Path(output_dir)

    def _render_charts(
        self,
        results: list[object],
        portfolios: list[object] | None,
        price_data: object | None,
        output_dir: Path,
    ) -> tuple[list[dict[str, str | None]], int]:
        """Render charts for all candidates. Returns (chart_filenames, chart_count)."""
        kaleido_available = False
        try:
            import kaleido  # type: ignore[import-not-found]  # noqa: F401

            kaleido_available = True
        except ImportError:
            pass

        renderer = ChartRenderer(output_dir=output_dir, kaleido_available=kaleido_available)
        chart_filenames: list[dict[str, str | None]] = []
        chart_count = 0

        for idx, candidate in enumerate(results):
            rank = candidate.rank  # type: ignore[attr-defined]
            candidate_charts: dict[str, str | None] = {}

            pf = portfolios[idx] if portfolios is not None and idx < len(portfolios) else None

            if pf is not None and price_data is not None:
                candidate_charts["equity_curve"] = renderer.render_equity_curve(pf, rank)
                candidate_charts["underwater"] = renderer.render_underwater(pf, rank)
                candidate_charts["trade_markers"] = renderer.render_trade_markers(pf, price_data, rank)
                candidate_charts["trade_pnl"] = renderer.render_trade_pnl(pf, rank)
                chart_count += sum(1 for v in candidate_charts.values() if v is not None)

            chart_filenames.append(candidate_charts)

        return chart_filenames, chart_count

    def _assemble_markdown(
        self,
        metadata: object,
        results: list[object],
        evaluation_result: object | None,
        portfolios: list[object] | None,
        chart_filenames: list[dict[str, str | None]],
        sensitivity_result: object | None,
    ) -> str:
        """Assemble all Markdown sections into the final report string."""
        sections: list[str] = [
            self._build_header(metadata),
            self._build_executive_summary(results, evaluation_result),
            self._build_parameter_table(results, evaluation_result),
        ]

        for idx, candidate in enumerate(results):
            rank = candidate.rank  # type: ignore[attr-defined]
            charts = chart_filenames[idx] if idx < len(chart_filenames) else {}
            pf = portfolios[idx] if portfolios and idx < len(portfolios) else None

            sections.append(self._build_metrics_comparison(candidate, None))
            sections.append(self._build_is_oos_table(candidate))
            sections.append(self._build_trade_analysis(candidate, pf))

            for key, alt in [
                ("equity_curve", f"Equity Curve Rank {rank}"),
                ("underwater", f"Underwater Plot Rank {rank}"),
                ("trade_markers", f"Trade Markers Rank {rank}"),
                ("trade_pnl", f"Trade PnL Rank {rank}"),
            ]:
                if charts.get(key):
                    sections.append(f"\n![{alt}]({charts[key]})\n")

        sections.append(self._build_sensitivity_placeholder(sensitivity_result))
        sections.append(self._build_action_conclusion(results, evaluation_result))
        sections.append(self._build_appendix(results, metadata))

        return "\n".join(sections)

    # ── Input validation ──

    def _validate_inputs(self, sweep_output: object) -> None:
        """Validate that SweepOutput contains all required metadata fields.

        Raises ReportingError if any required field is None or empty.
        """
        from src.core.errors import ReportingError

        if not hasattr(sweep_output, "metadata"):
            raise ReportingError("SweepOutput missing 'metadata' attribute")

        metadata = sweep_output.metadata

        required_fields = ["strategy_name", "symbol", "timestamp", "bar_size"]
        for field_name in required_fields:
            value = getattr(metadata, field_name, None)
            if value is None or (isinstance(value, str) and value.strip() == ""):
                raise ReportingError(
                    f"SweepOutput.metadata.{field_name} is missing or empty — cannot generate report without this field"
                )

    # ── Section builders ──

    def _build_header(self, metadata: object) -> str:
        """Build the report header section with metadata."""
        from datetime import UTC, datetime

        strategy_name = metadata.strategy_name  # type: ignore[attr-defined]
        symbol = metadata.symbol  # type: ignore[attr-defined]
        bar_size = metadata.bar_size  # type: ignore[attr-defined]
        sec_type = metadata.sec_type  # type: ignore[attr-defined]
        oos_split_ratio = metadata.oos_split_ratio  # type: ignore[attr-defined]
        total_combinations = metadata.total_combinations  # type: ignore[attr-defined]
        data_start = getattr(metadata, "data_start_date", None) or "N/A"
        data_end = getattr(metadata, "data_end_date", None) or "N/A"
        report_timestamp = datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

        return (
            f"# Backtest Report: {strategy_name} — {symbol}\n\n"
            f"## Report Metadata\n\n"
            f"| Field | Value |\n|-------|-------|\n"
            f"| Strategy | {strategy_name} |\n"
            f"| Symbol | {symbol} |\n"
            f"| Bar Size | {bar_size} |\n"
            f"| Security Type | {sec_type} |\n"
            f"| Data Range | {data_start} to {data_end} |\n"
            f"| OOS Split Ratio | {oos_split_ratio} |\n"
            f"| Total Parameter Combinations | {total_combinations} |\n"
            f"| Report Generated | {report_timestamp} |\n"
        )

    def _build_executive_summary(self, results: list[object], eval_result: object | None) -> str:
        """Build the executive summary section."""
        if not results:
            return "## Executive Summary\n\nNo viable candidates found in this parameter sweep.\n"

        best = results[0]
        best_rank = best.rank  # type: ignore[attr-defined]
        best_params = best.parameters  # type: ignore[attr-defined]
        best_oos_sharpe = best.oos_metrics.sharpe  # type: ignore[attr-defined]
        best_oos_dd = best.oos_metrics.max_drawdown  # type: ignore[attr-defined]

        passed_count, discarded_count = self._count_eval_outcomes(eval_result)
        verdict = self._determine_verdict(eval_result, passed_count, discarded_count, best_oos_sharpe)

        params_str = ", ".join(f"{k}={v}" for k, v in best_params.items())
        sharpe_str = f"{best_oos_sharpe:.4f}" if best_oos_sharpe is not None else "N/A"
        dd_str = f"{best_oos_dd:.4f}" if best_oos_dd is not None else "N/A"

        return (
            f"## Executive Summary\n\n"
            f"| Metric | Value |\n|--------|-------|\n"
            f"| Best Candidate | Rank {best_rank} ({params_str}) |\n"
            f"| Best OOS Sharpe | {sharpe_str} |\n"
            f"| Best OOS Max Drawdown | {dd_str} |\n"
            f"| Candidates Passing | {passed_count} |\n"
            f"| Candidates Discarded | {discarded_count} |\n"
            f"| Overall Verdict | **{verdict}** |\n"
        )

    def _count_eval_outcomes(self, eval_result: object | None) -> tuple[int, int]:
        """Extract pass/discard counts from evaluation result."""
        if eval_result is None:
            return 0, 0
        if hasattr(eval_result, "results"):
            return getattr(eval_result, "total_passed", 0), getattr(eval_result, "total_discarded", 0)
        if hasattr(eval_result, "decision"):
            if eval_result.decision == "pass":
                return 1, 0
            return 0, 1
        return 0, 0

    def _determine_verdict(
        self, eval_result: object | None, passed: int, discarded: int, best_oos_sharpe: float | None
    ) -> str:
        """Determine the overall report verdict string."""
        if eval_result is not None:
            if discarded > 0:
                return "Discard"
            if passed > 0 and best_oos_sharpe is not None and best_oos_sharpe > 0:
                return "Test Further"
            return "Inconclusive"
        # No evaluation result
        if best_oos_sharpe is not None and best_oos_sharpe > 0:
            return "Test Further (pending evaluation)"
        return "Discard (non-positive OOS Sharpe)"

    def _build_parameter_table(self, results: list[object], eval_result: object | None) -> str:
        """Build the parameter comparison table sorted by composite score."""
        if not results:
            return "## Parameter Comparison Table\n\nNo candidates to display.\n"

        first_params = results[0].parameters  # type: ignore[attr-defined]
        param_names = list(first_params.keys())

        header_cols = ["Rank", *param_names, "Score", "OOS Sharpe", "OOS MaxDD", "OOS Return", "OOS WinRate"]
        if eval_result is not None:
            header_cols.append("Status")

        header_line = "| " + " | ".join(header_cols) + " |"
        separator = "|" + "|".join(["---"] * len(header_cols)) + "|"

        rows: list[str] = []
        for candidate in results:
            rank = candidate.rank  # type: ignore[attr-defined]
            params = candidate.parameters  # type: ignore[attr-defined]
            score = candidate.composite_score  # type: ignore[attr-defined]
            oos = candidate.oos_metrics  # type: ignore[attr-defined]

            row_vals = [str(rank)]
            row_vals.extend(str(params.get(pn, "N/A")) for pn in param_names)
            row_vals.append(f"{score:.4f}")
            row_vals.append(f"{oos.sharpe:.4f}" if oos.sharpe is not None else "N/A")
            row_vals.append(f"{oos.max_drawdown:.4f}" if oos.max_drawdown is not None else "N/A")
            row_vals.append(f"{oos.total_return:.4f}" if oos.total_return is not None else "N/A")
            row_vals.append(f"{oos.win_rate:.4f}" if oos.win_rate is not None else "N/A")

            if eval_result is not None:
                row_vals.append(self._get_eval_badge(eval_result))

            rows.append("| " + " | ".join(row_vals) + " |")

        table = "\n".join([header_line, separator, *rows])
        return f"## Parameter Comparison Table\n\n{table}\n"

    def _get_eval_badge(self, eval_result: object) -> str:
        """Determine pass/discard badge from evaluation result."""
        if hasattr(eval_result, "results"):
            for r in eval_result.results:
                return "Pass" if r.decision == "pass" else "Discard"
        elif hasattr(eval_result, "decision"):
            return "Pass" if eval_result.decision == "pass" else "Discard"
        return "N/A"

    def _build_metrics_comparison(self, candidate: object, vbt_stats: dict[str, float] | None) -> str:
        """Build side-by-side metrics comparison with discrepancy flagging."""
        rank = candidate.rank  # type: ignore[attr-defined]
        oos = candidate.oos_metrics  # type: ignore[attr-defined]

        header = f"### Metrics Comparison — Rank {rank}\n\n"

        if vbt_stats is None:
            rows = ["| Metric | Our Value |", "|--------|-----------|"]
            metric_fields = [
                ("Sharpe", oos.sharpe),
                ("Sortino", oos.sortino),
                ("Max Drawdown", oos.max_drawdown),
                ("Calmar", oos.calmar),
                ("Win Rate", oos.win_rate),
                ("Profit Factor", oos.profit_factor),
                ("Total Return", oos.total_return),
                ("Num Trades", oos.num_trades),
            ]
            for name, value in metric_fields:
                val_str = f"{value:.4f}" if value is not None else "N/A"
                rows.append(f"| {name} | {val_str} |")
            return header + "\n".join(rows) + "\n"

        rows = [
            "| Metric | Our Value | VBT Value | Discrepancy | Flag |",
            "|--------|-----------|-----------|-------------|------|",
        ]
        comparisons = [
            ("Sharpe", oos.sharpe, vbt_stats.get("sharpe")),
            ("Sortino", oos.sortino, vbt_stats.get("sortino")),
            ("Max Drawdown", oos.max_drawdown, vbt_stats.get("max_drawdown")),
            ("Win Rate", oos.win_rate, vbt_stats.get("win_rate")),
            ("Total Return", oos.total_return, vbt_stats.get("total_return")),
        ]
        for name, our_val, vbt_val in comparisons:
            our_str = f"{our_val:.4f}" if our_val is not None else "N/A"
            vbt_str = f"{vbt_val:.4f}" if vbt_val is not None else "N/A"
            disc_str, flag = self._compute_discrepancy(our_val, vbt_val)
            rows.append(f"| {name} | {our_str} | {vbt_str} | {disc_str} | {flag} |")
        return header + "\n".join(rows) + "\n"

    def _compute_discrepancy(self, our_value: float | None, vbt_value: float | None) -> tuple[str, str]:
        """Compute discrepancy. Returns (discrepancy_string, flag_string)."""
        disc_str = _safe_pct(
            abs(our_value - vbt_value) if our_value is not None and vbt_value is not None else None,
            abs(our_value) if our_value is not None else None,
        )
        if disc_str == "N/A":
            logger.debug("Discrepancy N/A: our_value=%s, vbt_value=%s", our_value, vbt_value, extra=_DOMAIN)
            return "N/A", ""
        try:
            pct_value = float(disc_str.rstrip("%")) / 100.0
            if pct_value > _DISCREPANCY_TOLERANCE:
                return disc_str, "\u26a0\ufe0f"
        except ValueError:
            return disc_str, ""
        return disc_str, ""

    def _build_is_oos_table(self, candidate: object) -> str:
        """Build IS vs OOS comparison table with degradation percentages."""
        rank = candidate.rank  # type: ignore[attr-defined]
        is_m = candidate.is_metrics  # type: ignore[attr-defined]
        oos_m = candidate.oos_metrics  # type: ignore[attr-defined]

        header = f"### IS vs OOS Comparison — Rank {rank}\n\n"
        rows = [
            "| Metric | IS Value | OOS Value | Degradation | Warning |",
            "|--------|----------|-----------|-------------|---------|",
        ]

        comparisons = [
            ("Sharpe", is_m.sharpe, oos_m.sharpe, True),
            ("Sortino", is_m.sortino, oos_m.sortino, False),
            ("Max Drawdown", is_m.max_drawdown, oos_m.max_drawdown, True),
            ("Calmar", is_m.calmar, oos_m.calmar, False),
            ("Win Rate", is_m.win_rate, oos_m.win_rate, False),
            ("Profit Factor", is_m.profit_factor, oos_m.profit_factor, False),
            ("Total Return", is_m.total_return, oos_m.total_return, False),
            ("Num Trades", is_m.num_trades, oos_m.num_trades, False),
        ]

        for name, is_val, oos_val, is_critical in comparisons:
            is_str = f"{is_val:.4f}" if is_val is not None else "N/A"
            oos_str = f"{oos_val:.4f}" if oos_val is not None else "N/A"
            degradation_str = _safe_pct(
                (is_val - oos_val) if is_val is not None and oos_val is not None else None,
                abs(is_val) if is_val is not None else None,
            )
            warning = self._check_degradation_warning(name, is_val, oos_val, is_critical)
            rows.append(f"| {name} | {is_str} | {oos_str} | {degradation_str} | {warning} |")

        return header + "\n".join(rows) + "\n"

    @staticmethod
    def _check_degradation_warning(name: str, is_val: float | None, oos_val: float | None, is_critical: bool) -> str:
        """Check if a metric degradation warrants a warning indicator."""
        if not is_critical or is_val is None or oos_val is None or is_val == 0:
            return ""
        if name == "Sharpe":
            deg_pct = (is_val - oos_val) / abs(is_val) * 100
            if deg_pct > 35:  # noqa: PLR2004
                return "\u26a0\ufe0f >35% degradation"
        elif name == "Max Drawdown" and abs(oos_val) > 1.5 * abs(is_val):
            return "\u26a0\ufe0f >1.5x IS drawdown"
        return ""

    def _build_trade_analysis(self, candidate: object, pf: object | None) -> str:
        """Build trade analysis section with win/loss streaks."""
        rank = candidate.rank  # type: ignore[attr-defined]
        oos = candidate.oos_metrics  # type: ignore[attr-defined]

        header = f"### Trade Analysis — Rank {rank}\n\n"
        rows = ["| Metric | Value |", "|--------|-------|"]

        rows.append(f"| Total Trades | {self._fmt_val(oos.num_trades, decimals=0)} |")
        rows.append(f"| Winners | {self._fmt_val(oos.num_winners, decimals=0)} |")
        rows.append(f"| Losers | {self._fmt_val(oos.num_losers, decimals=0)} |")
        rows.append(f"| Avg Win ($) | {self._fmt_val(oos.avg_win_dollars)} |")
        rows.append(f"| Avg Loss ($) | {self._fmt_val(oos.avg_loss_dollars)} |")
        rows.append(f"| Best Trade ($) | {self._fmt_val(oos.best_trade_dollars)} |")
        rows.append(f"| Worst Trade ($) | {self._fmt_val(oos.worst_trade_dollars)} |")
        rows.append(f"| Avg Winner Duration (hrs) | {self._fmt_val(oos.avg_winner_duration)} |")
        rows.append(f"| Avg Loser Duration (hrs) | {self._fmt_val(oos.avg_loser_duration)} |")

        winning_streak, losing_streak = self._compute_streaks(pf)
        rows.append(f"| Longest Winning Streak | {winning_streak} |")
        rows.append(f"| Longest Losing Streak | {losing_streak} |")

        return header + "\n".join(rows) + "\n"

    def _compute_streaks(self, pf: object | None) -> tuple[int, int]:
        """Compute longest winning and losing streaks from portfolio trades."""
        if pf is None:
            return 0, 0
        try:
            trades = pf.trades.records_readable  # type: ignore[attr-defined]
            if trades is None or len(trades) == 0:
                return 0, 0
            pnl_col = next((c for c in ("PnL", "pnl", "Return", "return") if c in trades.columns), None)
            if pnl_col is None:
                return 0, 0
            return self._streak_from_pnl(trades[pnl_col].to_numpy())
        except Exception:
            return 0, 0

    @staticmethod
    def _streak_from_pnl(pnl_values: object) -> tuple[int, int]:
        """Compute max consecutive winning/losing streaks from PnL array."""
        max_win = 0
        max_loss = 0
        current_win = 0
        current_loss = 0

        for val in pnl_values:  # type: ignore[attr-defined]
            if val > 0:
                current_win += 1
                current_loss = 0
                max_win = max(max_win, current_win)
            elif val < 0:
                current_loss += 1
                current_win = 0
                max_loss = max(max_loss, current_loss)
            else:
                current_win = 0
                current_loss = 0

        return max_win, max_loss

    def _build_action_conclusion(self, results: list[object], eval_result: object | None) -> str:
        """Build the action conclusion section with verdict and reasoning."""
        header = "## Action Conclusion\n\n"

        if not results:
            return header + "**Verdict: Discard** \u2014 No viable candidates produced by this sweep.\n"

        best_oos_sharpe = results[0].oos_metrics.sharpe  # type: ignore[attr-defined]
        best_oos_dd = results[0].oos_metrics.max_drawdown  # type: ignore[attr-defined]
        all_pass, failed_evaluators, discard_reasons = self._extract_eval_details(eval_result)
        highest_degradation = self._compute_highest_degradation(results)

        lines: list[str] = []
        lines.extend(
            self._build_verdict_lines(eval_result, all_pass, best_oos_sharpe, failed_evaluators, discard_reasons)
        )

        # Risk summary
        lines.append("\n### Risk Summary\n")
        lines.append("| Metric | Value |\n|--------|-------|\n")
        lines.append(f"| Highest Degradation | {highest_degradation} |\n")
        dd_str = f"{best_oos_dd:.4f}" if best_oos_dd is not None else "N/A"
        lines.append(f"| OOS Max Drawdown | {dd_str} |\n")
        lines.append(f"| Failed Evaluators | {failed_evaluators} |\n")

        return header + "".join(lines)

    def _extract_eval_details(self, eval_result: object | None) -> tuple[bool, int, list[str]]:
        """Extract pass/fail details from evaluation result."""
        all_pass = True
        failed_evaluators = 0
        discard_reasons: list[str] = []

        if eval_result is None:
            return all_pass, failed_evaluators, discard_reasons

        if hasattr(eval_result, "results"):
            for r in eval_result.results:
                if r.decision != "pass":
                    all_pass = False
                    failed_evaluators += 1
                    if r.discard_reason:
                        discard_reasons.append(r.discard_reason)
        elif hasattr(eval_result, "decision") and eval_result.decision != "pass":
            all_pass = False
            failed_evaluators = 1
            dr = getattr(eval_result, "discard_reason", None)
            if dr:
                discard_reasons.append(dr)

        return all_pass, failed_evaluators, discard_reasons

    def _build_verdict_lines(
        self,
        eval_result: object | None,
        all_pass: bool,
        best_oos_sharpe: float | None,
        failed_evaluators: int,
        discard_reasons: list[str],
    ) -> list[str]:
        """Build verdict and reasoning lines for action conclusion."""
        lines: list[str] = []

        if eval_result is not None and all_pass and best_oos_sharpe is not None and best_oos_sharpe > 0:
            lines.append("**Verdict: Test Further**\n")
            lines.append("### Reasoning\n")
            lines.append("All evaluators passed. OOS Sharpe is positive.\n")
            lines.append("### Recommended Next Steps\n")
            lines.append("1. Run stress testing: `research.py stress-test --strategy <name>`\n")
            lines.append("2. Run sensitivity analysis: `research.py sensitivity --strategy <name>`\n")
            lines.append("3. Consider live paper trial after manual review\n")
        elif eval_result is not None and not all_pass:
            lines.append("**Verdict: Discard**\n")
            lines.append("### Reasoning\n")
            lines.extend(f"- {reason}\n" for reason in discard_reasons)
            lines.append(f"\n{failed_evaluators} evaluator(s) triggered discard.\n")
        elif best_oos_sharpe is not None and best_oos_sharpe > 0:
            lines.append("**Verdict: Test Further (pending evaluation)**\n")
            lines.append("### Reasoning\n")
            lines.append("OOS Sharpe is positive. Run `research.py evaluate` for formal quality gate.\n")
        else:
            sharpe_str = f"{best_oos_sharpe:.4f}" if best_oos_sharpe is not None else "N/A"
            lines.append("**Verdict: Discard (non-positive OOS Sharpe)**\n")
            lines.append("### Reasoning\n")
            lines.append(f"Best OOS Sharpe = {sharpe_str}. Strategy not viable.\n")

        return lines

    def _compute_highest_degradation(self, results: list[object]) -> str:
        """Find the highest IS->OOS Sharpe degradation across all candidates."""
        max_deg: float | None = None
        for candidate in results:
            is_sharpe = candidate.is_metrics.sharpe  # type: ignore[attr-defined]
            oos_sharpe = candidate.oos_metrics.sharpe  # type: ignore[attr-defined]
            if is_sharpe is not None and oos_sharpe is not None and is_sharpe != 0:
                deg = (is_sharpe - oos_sharpe) / abs(is_sharpe) * 100
                if max_deg is None or deg > max_deg:
                    max_deg = deg
        return f"{max_deg:.1f}%" if max_deg is not None else "N/A"

    def _build_appendix(self, results: list[object], metadata: object) -> str:
        """Build the appendix section with full metric dumps and config."""
        lines: list[str] = ["## Appendix\n"]

        lines.append("### Configuration\n")
        lines.append("| Setting | Value |")
        lines.append("|---------|-------|")
        lines.append(f"| OOS Split Ratio | {metadata.oos_split_ratio} |")  # type: ignore[attr-defined]
        lines.append(f"| Total Combinations | {metadata.total_combinations} |")  # type: ignore[attr-defined]
        lines.append(f"| Bar Size | {metadata.bar_size} |")  # type: ignore[attr-defined]
        lines.append(f"| Security Type | {metadata.sec_type} |")  # type: ignore[attr-defined]
        lines.append("")

        for candidate in results:
            rank = candidate.rank  # type: ignore[attr-defined]
            is_m = candidate.is_metrics  # type: ignore[attr-defined]
            oos_m = candidate.oos_metrics  # type: ignore[attr-defined]
            lines.append(f"### Full Metrics \u2014 Rank {rank}\n")
            lines.append("#### In-Sample\n")
            lines.append(self._dump_metrics_profile(is_m))
            lines.append("#### Out-of-Sample\n")
            lines.append(self._dump_metrics_profile(oos_m))

        lines.append("### Discrepancy Notes\n")
        lines.append(
            "Metrics without vectorbt equivalent (not compared): "
            "Calmar, Profit Factor, Expectancy, Avg Win/Loss Duration, "
            "Time in Market %, Open Trade PnL.\n"
        )
        return "\n".join(lines)

    def _dump_metrics_profile(self, metrics: object) -> str:
        """Dump all fields of a MetricsProfile as a Markdown table."""
        lines = ["| Metric | Value |", "|--------|-------|"]
        field_names = [
            "sharpe",
            "sortino",
            "max_drawdown",
            "calmar",
            "win_rate",
            "profit_factor",
            "total_return",
            "cagr",
            "benchmark_return",
            "num_trades",
            "num_winners",
            "num_losers",
            "start_equity",
            "end_equity",
            "avg_win_pct",
            "avg_loss_pct",
            "avg_win_dollars",
            "avg_loss_dollars",
            "expectancy",
            "best_trade_pct",
            "worst_trade_pct",
            "best_trade_dollars",
            "worst_trade_dollars",
            "avg_winner_duration",
            "avg_loser_duration",
            "avg_drawdown_duration",
            "max_drawdown_duration",
            "total_time_in_drawdown_hours",
            "avg_drawdown",
            "max_gross_exposure_pct",
            "return_mean",
            "return_volatility",
            "time_in_market_pct",
            "trade_return_mean",
            "trade_return_volatility",
            "open_trade_pnl",
        ]
        for field in field_names:
            value = getattr(metrics, field, None)
            val_str = f"{value:.6f}" if value is not None else "N/A"
            display_name = field.replace("_", " ").title()
            lines.append(f"| {display_name} | {val_str} |")
        lines.append("")
        return "\n".join(lines)

    def _build_sensitivity_placeholder(self, sensitivity_result: object | None) -> str:
        """Build the parameter sensitivity section."""
        header = "## Parameter Sensitivity\n\n"
        if sensitivity_result is not None:
            return header + "Sensitivity data provided \u2014 rendering deferred to Feature 3.5b integration.\n"
        return (
            header
            + "Sensitivity analysis not yet available. "
            + "Run `research.py sensitivity --strategy <name>` after Feature 3.5b is implemented.\n"
        )

    @staticmethod
    def _fmt_val(value: float | None, decimals: int = 2) -> str:
        """Format a numeric value for display, returning 'N/A' for None."""
        if value is None:
            return "N/A"
        if decimals == 0:
            return str(int(value))
        return f"{value:.{decimals}f}"
