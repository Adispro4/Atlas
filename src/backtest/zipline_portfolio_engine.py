"""Zipline Portfolio Engine — multi-strategy portfolio simulation.

Orchestrates multi-strategy portfolio simulation using Zipline's event-driven
TradingAlgorithm loop with realistic capital allocation, runs a secondary
vectorbt simulation for cross-verification, computes comprehensive metrics,
and persists results to the Strategy Registry SQLite database.

Three classes in this module:
- ZiplinePortfolioEngine: Top-level orchestrator (DI, single run() entry point)
- ZiplineAdapter: Wraps strategies into Zipline TradingAlgorithm
- VectorbtPortfolioAdapter: Secondary validation engine consuming cached signals

All Zipline and vectorbt imports are deferred to method bodies so the module
can be imported without those libraries installed.

Entry point: research.py only. No imports from src/live/.
"""

from __future__ import annotations

# Runtime import: Pydantic resolves model field annotations when the model class
# is built. Exempted from TC003 repo-wide via the flake8-type-checking
# runtime-evaluated-base-classes setting in pyproject.toml.
import datetime
import hashlib
import inspect
import json
import logging
import math
import re
import sqlite3
import time
from dataclasses import dataclass, field
from math import floor
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field, model_validator

from src.core.const import BAR_SIZE_MINUTES


if TYPE_CHECKING:
    import numpy as np
    from numpy.typing import NDArray

    from src.backtest.zipline_bundle_ingest import ZiplineBundleIngest
    from src.core.config import SystemConfig
    from src.data.historical.parquet_store import ParquetStore
    from src.strategy.base import BaseStrategy
    from src.strategy.models import BacktestAssumptions

__all__: list[str] = [
    "AllocationWeightsModel",
    "PortfolioSimConfig",
    "PortfolioSimResult",
    "TrackingErrorResult",
    "VectorbtPortfolioAdapter",
    "ZiplineAdapter",
    "ZiplinePortfolioEngine",
    "ZiplineSimOutput",
]

logger = logging.getLogger(__name__)


# ── Pydantic Validation Models ───────────────────────────────────────────────


class PortfolioSimConfig(BaseModel):
    """Validates run() parameters before simulation begins.

    Enforces:
    - initial_capital within [1_000.0, 1_000_000_000.0]
    - start_date strictly before end_date
    - tracking_error_threshold within [0.0, 1.0]
    """

    model_config = {"strict": True, "frozen": True}

    initial_capital: float = Field(default=100_000.0, ge=1_000.0, le=1_000_000_000.0)
    start_date: datetime.date
    end_date: datetime.date
    tracking_error_threshold: float = Field(default=0.005, ge=0.0, le=1.0)
    allow_overallocation: bool = False

    @model_validator(mode="after")
    def _validate_date_range(self) -> PortfolioSimConfig:
        if self.start_date >= self.end_date:
            msg = f"start_date ({self.start_date}) must be strictly before end_date ({self.end_date})"
            raise ValueError(msg)
        return self


class AllocationWeightsModel(BaseModel):
    """Validates allocation weight constraints.

    Enforces:
    - No negative weights
    - No NaN or Inf weights
    - Sum <= 1.0 (with 1e-9 tolerance) when allow_overallocation is False
    """

    model_config = {"strict": True, "frozen": True}

    weights: dict[str, float]
    allow_overallocation: bool = False

    @model_validator(mode="after")
    def _validate_weights(self) -> AllocationWeightsModel:
        for key, value in self.weights.items():
            if not math.isfinite(value):
                msg = f"Weight for '{key}' is not finite: {value}"
                raise ValueError(msg)
            if value < 0.0:
                msg = f"Weight for '{key}' is negative: {value}"
                raise ValueError(msg)
        if not self.allow_overallocation:
            total = sum(self.weights.values())
            if total > 1.0 + 1e-9:
                msg = f"Weight sum {total:.6f} exceeds 1.0"
                raise ValueError(msg)
        return self


# ── Result Dataclasses ────────────────────────────────────────────────────────


@dataclass(frozen=True)
class TrackingErrorResult:
    """Cross-verification gate output.

    Stores per-strategy and aggregate tracking error between Zipline
    and vectorbt simulations.
    """

    aggregate_tracking_error: float | None
    per_strategy: dict[str, float] = field(default_factory=dict)
    threshold_exceeded: bool = False


@dataclass(frozen=True)
class ZiplineSimOutput:
    """Internal output from ZiplineAdapter.run_simulation().

    Contains raw simulation results before metrics computation.
    """

    per_strategy_equity_curves: dict[str, NDArray[np.float64]] = field(default_factory=dict)
    per_strategy_close: dict[str, NDArray[np.float64]] = field(default_factory=dict)
    signal_cache: dict[str, list[int]] = field(default_factory=dict)
    trade_records: dict[str, NDArray[np.float64]] = field(default_factory=dict)
    trade_pnls: dict[str, NDArray[np.float64]] = field(default_factory=dict)


@dataclass(frozen=True)
class PortfolioSimResult:
    """Structured result object returned by ZiplinePortfolioEngine.run().

    Contains all simulation outputs needed by downstream features:
    - Feature 3.4 (Evaluation Pipeline): per_strategy_metrics
    - Feature 3.5 (Reporting): vbt_portfolios, per_strategy_equity_curves
    - Feature 5.3 (Drift Monitor): per_strategy_metrics via Registry DB
    """

    per_strategy_equity_curves: dict[str, NDArray[np.float64]] = field(default_factory=dict)
    per_strategy_metrics: dict[str, dict[str, float]] = field(default_factory=dict)
    aggregate_metrics: dict[str, float] = field(default_factory=dict)
    tracking_error: TrackingErrorResult | None = None
    vbt_portfolios: dict[str, object] | None = None
    signal_cache: dict[str, list[int]] = field(default_factory=dict)


# ── Strategy Registry DB Schema Initialization ───────────────────────────────

_STRATEGIES_TABLE_DDL: str = """
CREATE TABLE IF NOT EXISTS strategies (
    strategy_name TEXT PRIMARY KEY,
    source_hash TEXT NOT NULL,
    optimized_parameters TEXT NOT NULL,
    oos_split_ratio REAL NOT NULL,
    oos_bar_count INTEGER NOT NULL,
    is_bar_count INTEGER NOT NULL,
    timestamp TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'screened',
    metrics_json TEXT NOT NULL,
    selected_sizing_rule TEXT,
    sizing_parameters TEXT,
    sizing_adjusted_metrics TEXT,
    strategy_type TEXT NOT NULL DEFAULT 'single_symbol'
);
""".strip()


def _init_registry_db(db_path: Path) -> None:
    """Initialize the Strategy Registry SQLite database schema.

    Creates parent directories if they do not exist, opens a connection to
    the database file at ``db_path``, applies performance PRAGMAs, and
    executes CREATE TABLE IF NOT EXISTS for the ``strategies`` table.

    This function is idempotent — calling it multiple times on the same
    database file produces no errors and no schema changes beyond the
    initial creation.

    Parameters
    ----------
    db_path:
        Absolute or relative path to the SQLite database file.
        Parent directories are created automatically.

    Raises
    ------
    sqlite3.Error
        On any unrecoverable database error (permission denied, disk full,
        corrupt file). Propagated to caller without suppression.
    """
    db_path.parent.mkdir(parents=True, exist_ok=True)

    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute(_STRATEGIES_TABLE_DDL)
        _ensure_strategy_type_column(conn)
        _ensure_backtest_assumptions_column(conn)
        conn.commit()

    logger.info(
        "Strategy Registry DB initialized at %s",
        db_path,
        extra={"domain": "[SYSTEM.DATA]"},
    )


def _ensure_strategy_type_column(conn: sqlite3.Connection) -> None:
    """Add ``strategy_type`` column to ``strategies`` table if absent.

    Idempotent migration following the ``_ensure_source_column()`` pattern
    in ``pipeline.py``.  Safe to call repeatedly on the same database.

    Parameters
    ----------
    conn:
        Open SQLite connection with an active transaction.
    """
    rows = conn.execute("PRAGMA table_info(strategies)").fetchall()
    existing_columns: set[str] = {row[1] for row in rows}
    if existing_columns and "strategy_type" not in existing_columns:
        conn.execute("ALTER TABLE strategies ADD COLUMN strategy_type TEXT NOT NULL DEFAULT 'single_symbol'")
        logger.info(
            "Added 'strategy_type' column to strategies table",
            extra={"domain": "[SYSTEM.DATA]"},
        )


def _ensure_backtest_assumptions_column(conn: sqlite3.Connection) -> None:
    """Add ``backtest_assumptions`` TEXT column to ``strategies`` if absent.

    Idempotent migration following the ``_ensure_strategy_type_column()``
    pattern.  The column stores a JSON-serialized ``BacktestAssumptions``
    blob; NULL means the strategy was created before Feature 9.9 and
    should be treated as having default assumptions (``NEXT_OPEN``).

    The function does NOT manage its own transaction — the caller is
    responsible for commit.

    Parameters
    ----------
    conn:
        Open SQLite connection.  The caller owns the transaction.

    Raises
    ------
    sqlite3.Error
        Propagated to caller without suppression (AC-2.7).
    """
    rows = conn.execute("PRAGMA table_info(strategies)").fetchall()
    existing_columns: set[str] = {row[1] for row in rows}
    if existing_columns and "backtest_assumptions" not in existing_columns:
        conn.execute("ALTER TABLE strategies ADD COLUMN backtest_assumptions TEXT DEFAULT NULL")
        logger.info(
            "Added 'backtest_assumptions' column to strategies table",
            extra={"domain": "[SYSTEM.DATA]"},
        )


# ── Trade Record Partitioning ────────────────────────────────────────────────


def _partition_trades(
    trade_records: NDArray[np.float64] | None,
    trade_pnls: NDArray[np.float64] | None,
    is_bar_count: int,
) -> tuple[NDArray[Any] | None, NDArray[Any] | None, NDArray[Any] | None, NDArray[Any] | None]:
    """Partition trade arrays into IS and OOS by ``exit_bar`` boundary.

    Trades with ``exit_bar < is_bar_count`` are assigned to the in-sample
    (IS) partition.  Trades with ``exit_bar >= is_bar_count`` go to the
    out-of-sample (OOS) partition.  ``trade_pnls[i]`` stays paired with
    ``trade_records[i]`` after the split (parallel array correspondence).

    Parameters
    ----------
    trade_records:
        Structured NumPy array with dtype ``TRADE_RECORD_DTYPE`` (from
        ``src/backtest/_numpy_fallback``).  ``None`` if trade tracking was
        not available for the simulation.
    trade_pnls:
        1-D ``float64`` array of per-trade PnL values, parallel to
        *trade_records*.  ``None`` when trade tracking is unavailable.
    is_bar_count:
        Number of bars in the in-sample period.  Trades whose ``exit_bar``
        is strictly less than this value belong to IS.

    Returns
    -------
    tuple[np.ndarray | None, np.ndarray | None,
          np.ndarray | None, np.ndarray | None]
        ``(is_records, is_pnls, oos_records, oos_pnls)``.

        * When either input is ``None``, all four outputs are ``None``.
        * When inputs are empty arrays (length 0), all four outputs are
          empty arrays of the correct dtype — not ``None``.
    """
    import numpy as np

    from src.backtest._numpy_fallback import TRADE_RECORD_DTYPE

    # ── Both inputs must be present for meaningful partitioning ──────
    if trade_records is None or trade_pnls is None:
        return None, None, None, None

    # ── Empty-array path (preserves dtype, returns empty, never None) ─
    if len(trade_records) == 0:
        empty_records = np.empty(0, dtype=TRADE_RECORD_DTYPE)
        empty_pnls = np.empty(0, dtype=np.float64)
        return empty_records, empty_pnls, empty_records.copy(), empty_pnls.copy()

    # ── Boolean mask: IS trades have exit_bar < is_bar_count ─────────
    exit_bars = trade_records["exit_bar"]  # type: ignore[call-overload]
    is_mask = exit_bars < is_bar_count

    is_records = trade_records[is_mask]
    is_pnls = trade_pnls[is_mask]

    oos_mask = ~is_mask
    oos_records = trade_records[oos_mask]
    oos_pnls = trade_pnls[oos_mask]

    return is_records, is_pnls, oos_records, oos_pnls


# ── VectorbtPortfolioAdapter ─────────────────────────────────────────────────


def _shift_signals_forward(signals: list[int], bar_count: int) -> list[bool]:
    """Shift signal array +1 for next-bar-open fill enforcement.

    Produces a boolean array of length ``bar_count`` where:
    - Index 0 is always False (no signal can fire on the first bar).
    - Each non-zero signal at index ``t`` in the input appears at index
      ``t + 1`` in the output.
    - If the shift would place a signal on the final bar (index
      ``bar_count - 1`` from a signal at ``bar_count - 2`` in input),
      it is discarded because no subsequent bar exists to fill.

    For vectorbt, we produce entry (signal==1) and exit (signal==-1)
    boolean arrays separately by calling this with filtered signals.

    Parameters
    ----------
    signals:
        Raw signal values from the signal cache (integers: -1, 0, 1).
    bar_count:
        Total number of bars in the price series.

    Returns
    -------
    list[bool]
        Boolean array of length ``bar_count`` with shifted signals.
    """
    shifted: list[bool] = [False] * bar_count
    for i, sig in enumerate(signals):
        target_idx = i + 1
        if sig != 0 and target_idx < bar_count:
            shifted[target_idx] = True
    return shifted


class VectorbtPortfolioAdapter:
    """Secondary validation engine consuming cached signal arrays.

    Does NOT re-invoke generate_signals(). Uses signal cache from
    ZiplineAdapter to drive per-strategy vbt.Portfolio.from_signals()
    for cross-verification against the primary Zipline simulation.

    All vectorbt imports are deferred to run_validation() so the module
    remains importable without vectorbt installed.
    """

    def __init__(
        self,
        strategies: list[BaseStrategy],
        allocation_weights: dict[str, float],
        system_config: SystemConfig,
        parquet_store: ParquetStore,
    ) -> None:
        self._strategies = strategies
        self._allocation_weights = allocation_weights
        self._system_config = system_config
        self._parquet_store = parquet_store

    def run_validation(
        self,
        signal_cache: dict[str, list[int]],
        strategy_symbols: dict[str, str],
        sec_type: str,
        initial_capital: float,
        start_date: datetime.date,
        end_date: datetime.date,
    ) -> dict[str, object] | None:
        """Run vectorbt simulation using cached signals for cross-verification.

        Parameters
        ----------
        signal_cache:
            Dict mapping strategy name to list of signal integers from
            the Zipline simulation pass.
        strategy_symbols:
            Dict mapping strategy name to its trading symbol.
        sec_type:
            Security type string (e.g. "STK").
        initial_capital:
            Total portfolio initial capital.
        start_date:
            Simulation start date (for data filtering).
        end_date:
            Simulation end date (for data filtering).

        Returns
        -------
        dict[str, object] | None
            Dict mapping strategy name to vbt.Portfolio object, or None
            if vectorbt is not importable.
        """
        try:
            import vectorbt as vbt  # type: ignore[import-untyped]
        except (ImportError, ValueError) as exc:
            # ImportError: vectorbt not installed
            # ValueError: plotly version incompatibility (scattermapbox → scattermap)
            logger.warning(
                "vectorbt not importable, skipping cross-verification: %s",
                exc,
                extra={"domain": "[SYSTEM.DATA]"},
            )
            return None

        import numpy as np
        import pandas as pd

        backtest_cfg = self._system_config.backtest
        slippage_frac = backtest_cfg.default_slippage_bps / 10_000.0

        # Determine commission minimum from transaction costs config
        cost_key = self._sec_type_to_cost_key(sec_type)
        cost_cfg = backtest_cfg.transaction_costs.get(cost_key, None)
        fixed_fees = cost_cfg.minimum if cost_cfg else 1.0

        portfolios: dict[str, object] = {}

        for strategy in self._strategies:
            name = strategy.name
            weight = self._allocation_weights.get(name, 0.0)
            symbol = strategy_symbols.get(name)

            if symbol is None:
                logger.warning(
                    "No symbol mapping for strategy '%s', skipping vectorbt validation",
                    name,
                    extra={"domain": "[SYSTEM.DATA]"},
                )
                continue

            if name not in signal_cache:
                logger.warning(
                    "No signal cache for strategy '%s', skipping vectorbt validation",
                    name,
                    extra={"domain": "[SYSTEM.DATA]"},
                )
                continue

            # Load OHLCV from ParquetStore
            bar_size = strategy.timeframe
            df = self._parquet_store.read(symbol, sec_type, bar_size)

            if df is None:
                logger.warning(
                    "ParquetStore returned None for %s/%s/%s, excluding '%s' from cross-verification",
                    symbol,
                    sec_type,
                    bar_size,
                    name,
                    extra={"domain": "[SYSTEM.DATA]"},
                )
                continue

            # Filter to date range
            start_ts = pd.Timestamp(start_date, tz="UTC")
            end_ts = pd.Timestamp(end_date, tz="UTC")
            df = df[(df.index >= start_ts) & (df.index <= end_ts)]

            if len(df) == 0:
                logger.warning(
                    "No data in date range for %s/%s, excluding '%s' from cross-verification",
                    symbol,
                    bar_size,
                    name,
                    extra={"domain": "[SYSTEM.DATA]"},
                )
                continue

            close = df["close"].to_numpy(dtype=np.float64)
            bar_count = len(close)
            signals = signal_cache[name]

            # Build entry/exit boolean arrays with +1 shift
            entries = _shift_signals_forward(
                [1 if s == 1 else 0 for s in signals],
                bar_count,
            )
            exits = _shift_signals_forward(
                [1 if s == -1 else 0 for s in signals],
                bar_count,
            )

            entry_arr = np.array(entries, dtype=bool)
            exit_arr = np.array(exits, dtype=bool)

            # Run vbt.Portfolio.from_signals()
            strategy_capital = initial_capital * weight
            pf = vbt.Portfolio.from_signals(
                close=pd.Series(close, index=df.index),
                entries=pd.Series(entry_arr, index=df.index),
                exits=pd.Series(exit_arr, index=df.index),
                init_cash=strategy_capital,
                slippage=slippage_frac,
                fixed_fees=fixed_fees,
                freq="1D",
            )
            portfolios[name] = pf

        return portfolios if portfolios else None

    @staticmethod
    def _sec_type_to_cost_key(sec_type: str) -> str:
        """Map IBKR sec_type to transaction_costs config key."""
        mapping = {"STK": "equities", "FUT": "futures", "OPT": "options", "CASH": "fx"}
        return mapping.get(sec_type, "equities")


# ── ZiplineAdapter ───────────────────────────────────────────────────────────

_STRATEGY_TIMEOUT_MS: float = 5000.0
"""Maximum wall-clock time (ms) for a single generate_signals() call."""


def _process_strategy_bar(
    strategy: BaseStrategy,
    name: str,
    weight: float,
    sym: str,
    data: object,
    portfolio_value: float,
    warmup_count: int,
    state: dict[str, object],
) -> int:
    """Process a single strategy for one bar: warmup check, signal generation, validation.

    Returns the validated signal value (0 if skipped/failed).
    Appends to signal_cache and per_strategy_equity in state dict as side effects.

    Parameters
    ----------
    state:
        Dict with keys 'signal_cache' (dict[str, list[int]]) and
        'per_strategy_equity' (dict[str, list[float]]).
    """
    from src.strategy.models import SignalOutput

    signal_cache: dict[str, list[int]] = state["signal_cache"]  # type: ignore[assignment]
    per_strategy_equity: dict[str, list[float]] = state["per_strategy_equity"]  # type: ignore[assignment]

    # Check warmup threshold
    if warmup_count < strategy.min_warmup_bars:
        signal_cache[name].append(0)
        per_strategy_equity[name].append(weight * portfolio_value)
        return 0

    # Construct DataFrame for strategy
    try:
        from zipline.api import symbol as zipline_symbol  # type: ignore[import-untyped]

        asset = zipline_symbol(sym)
        history_df = data.history(  # type: ignore[attr-defined]
            asset,
            fields=["open", "high", "low", "close", "volume"],
            bar_count=warmup_count,
            frequency="1d",
        )
    except Exception as exc:
        logger.warning(
            "Failed to construct DataFrame for strategy '%s': %s",
            name,
            exc,
            extra={"domain": "[SYSTEM.DATA]"},
        )
        signal_cache[name].append(0)
        per_strategy_equity[name].append(weight * portfolio_value)
        return 0

    # Call generate_signals() with timeout measurement
    try:
        start_ns = time.perf_counter_ns()
        raw_signal = strategy.generate_signals(history_df)
        elapsed_ms = (time.perf_counter_ns() - start_ns) / 1_000_000.0

        if elapsed_ms > _STRATEGY_TIMEOUT_MS:
            logger.warning(
                "Strategy '%s' exceeded timeout: %.1fms > %.1fms",
                name,
                elapsed_ms,
                _STRATEGY_TIMEOUT_MS,
                extra={"domain": "[SYSTEM.DATA]"},
            )
            signal_cache[name].append(0)
            per_strategy_equity[name].append(weight * portfolio_value)
            return 0

        # Validate via SignalOutput
        validated = SignalOutput.model_validate(raw_signal)
        signal_value = validated.signal
        entry_stop = validated.metadata.entry_stop_price

    except Exception as exc:
        logger.warning(
            "Strategy '%s' generate_signals() failed: %s: %s",
            name,
            type(exc).__name__,
            exc,
            extra={"domain": "[SYSTEM.DATA]"},
        )
        signal_cache[name].append(0)
        per_strategy_equity[name].append(weight * portfolio_value)
        return 0

    # Outside the try: an order that ignored the level would give wrong results without a word
    if entry_stop is not None:
        msg = (
            f"Strategy '{name}' gives entry_stop_price {entry_stop}, and the Zipline engine cannot simulate "
            "stop entries. Use 'research.py strategy-backtest' instead."
        )
        raise ValueError(msg)

    # Cache signal and record equity
    signal_cache[name].append(signal_value)
    per_strategy_equity[name].append(weight * portfolio_value)
    return signal_value


class ZiplineAdapter:
    """Wraps BaseStrategy instances into a Zipline TradingAlgorithm simulation.

    Creates a single simulation run managing all strategies within one
    Zipline event loop. Each strategy is iterated within handle_data(),
    evaluated for warmup, signal generation, validation, and order submission.

    All Zipline imports are deferred to run_simulation() so the module
    can be imported without Zipline installed.
    """

    def __init__(
        self,
        strategies: list[BaseStrategy],
        allocation_weights: dict[str, float],
        strategy_symbols: dict[str, str],
        system_config: SystemConfig,
        bundle_ingest: ZiplineBundleIngest,
        bundle_name: str = "ibkr_stk",
    ) -> None:
        self._strategies = strategies
        self._allocation_weights = allocation_weights
        self._strategy_symbols = strategy_symbols
        self._system_config = system_config
        self._bundle_ingest = bundle_ingest
        self._bundle_name = bundle_name

    def run_simulation(
        self,
        initial_capital: float,
        start_date: datetime.date,
        end_date: datetime.date,
    ) -> ZiplineSimOutput:
        """Execute Zipline simulation wrapping all strategies.

        Parameters
        ----------
        initial_capital:
            Total starting portfolio value.
        start_date:
            Simulation start date.
        end_date:
            Simulation end date.

        Returns
        -------
        ZiplineSimOutput
            Contains equity curves, signal cache, trade records, trade PnLs.

        Raises
        ------
        ZiplineCompatibilityError
            If Zipline cannot be imported (propagated from deferred import).
        """
        import pandas as pd

        # Deferred Zipline imports
        try:
            from zipline import run_algorithm  # type: ignore[import-untyped]
            from zipline.data.bundles import register  # type: ignore[import-untyped]
            from zipline.finance.slippage import FixedBasisPointsSlippage  # type: ignore[import-untyped]
        except ImportError as exc:
            from src.core.errors import ZiplineCompatibilityError

            msg = f"Zipline not importable for simulation: {exc}"
            raise ZiplineCompatibilityError(msg) from exc

        # Register the bundle with Zipline's in-process registry.
        # Bundle files live on disk (compiled by ZiplineBundleIngest) but
        # Zipline's registry is process-global and not persistent, so we
        # must re-register on every simulation run. The no-op ingest
        # callable is fine — data already exists in the bcolz directory.
        self._register_bundle(register)

        backtest_cfg = self._system_config.backtest
        slippage_bps = backtest_cfg.default_slippage_bps

        # State containers shared with the algorithm callbacks
        signal_cache: dict[str, list[int]] = {s.name: [] for s in self._strategies}
        warmup_counters: dict[str, int] = {s.name: 0 for s in self._strategies}
        per_strategy_equity: dict[str, list[float]] = {s.name: [] for s in self._strategies}

        strategies = self._strategies
        allocation_weights = self._allocation_weights
        strategy_symbols = self._strategy_symbols

        def initialize(context):  # type: ignore[no-untyped-def]
            """Configure slippage/commission, store strategy refs."""
            context.set_slippage(FixedBasisPointsSlippage(basis_points=slippage_bps))

        def handle_data(context, data):  # type: ignore[no-untyped-def]
            """Per-bar callback: iterate strategies, generate signals, submit orders."""
            from zipline.api import order_target_value
            from zipline.api import symbol as zipline_symbol

            portfolio_value = context.portfolio.portfolio_value

            for strategy in strategies:
                name = strategy.name
                weight = allocation_weights.get(name, 0.0)
                sym = strategy_symbols.get(name)

                if sym is None:
                    signal_cache[name].append(0)
                    continue

                warmup_counters[name] = warmup_counters.get(name, 0) + 1

                signal_value = _process_strategy_bar(
                    strategy=strategy,
                    name=name,
                    weight=weight,
                    sym=sym,
                    data=data,
                    portfolio_value=portfolio_value,
                    warmup_count=warmup_counters[name],
                    state={"signal_cache": signal_cache, "per_strategy_equity": per_strategy_equity},
                )

                # Submit orders based on signal
                if signal_value != 0:
                    try:
                        asset = zipline_symbol(sym)
                        if signal_value == 1:
                            order_target_value(asset, weight * portfolio_value)
                        elif signal_value == -1:
                            order_target_value(asset, 0.0)
                    except Exception as exc:
                        logger.warning(
                            "Order submission failed for strategy '%s': %s",
                            name,
                            exc,
                            extra={"domain": "[SYSTEM.DATA]"},
                        )

        # Run the Zipline algorithm
        start_ts = pd.Timestamp(start_date, tz="UTC")
        end_ts = pd.Timestamp(end_date, tz="UTC")

        run_algorithm(
            start=start_ts,
            end=end_ts,
            initialize=initialize,
            handle_data=handle_data,
            capital_base=initial_capital,
            bundle=self._bundle_name,
        )

        return self._build_output(signal_cache, per_strategy_equity)

    def _register_bundle(self, register_fn: object) -> None:
        """Register the bundle with Zipline's in-process registry and set ZIPLINE_ROOT.

        Extracted from ``run_simulation`` to stay within the statement budget.
        Suppresses the ``UserWarning: Overwriting bundle`` that fires on repeat
        registration in the same process (e.g. when the pipeline runs multiple
        candidates sequentially).
        """
        import os
        import warnings

        zipline_root = self._bundle_ingest._resolve_zipline_root()

        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message="Overwriting bundle", category=UserWarning)
            register_fn(  # type: ignore[operator]
                self._bundle_name,
                lambda *_a, **_kw: None,
                calendar_name="XNYS",
            )

        os.environ["ZIPLINE_ROOT"] = str(zipline_root)

    def _build_output(
        self,
        signal_cache: dict[str, list[int]],
        per_strategy_equity: dict[str, list[float]],
    ) -> ZiplineSimOutput:
        """Build ZiplineSimOutput from accumulated state after simulation."""
        import numpy as np

        per_strategy_curves: dict[str, NDArray[np.float64]] = {}
        per_strategy_close: dict[str, NDArray[np.float64]] = {}
        trade_records: dict[str, NDArray[np.float64]] = {}
        trade_pnls: dict[str, NDArray[np.float64]] = {}

        for strategy in self._strategies:
            name = strategy.name
            equity_list = per_strategy_equity.get(name, [])
            per_strategy_curves[name] = np.array(equity_list, dtype=np.float64)
            per_strategy_close[name] = np.array(equity_list, dtype=np.float64)
            trade_records[name] = np.array([], dtype=np.float64)
            trade_pnls[name] = np.array([], dtype=np.float64)

        return ZiplineSimOutput(
            per_strategy_equity_curves=per_strategy_curves,
            per_strategy_close=per_strategy_close,
            signal_cache=signal_cache,
            trade_records=trade_records,
            trade_pnls=trade_pnls,
        )


# ── ZiplinePortfolioEngine ───────────────────────────────────────────────────

_STRATEGY_NAME_RE: re.Pattern[str] = re.compile(r"^[a-z][a-z0-9_]*\Z")
_STRATEGY_NAME_MAX_LEN: int = 64
_STRATEGY_COUNT_MIN: int = 1
_STRATEGY_COUNT_MAX: int = 25
_PARAMS_MAX_BYTES: int = 65_536


class ZiplinePortfolioEngine:
    """Top-level orchestrator for multi-strategy portfolio simulation.

    Constructor-injected dependencies. Single public method: run().
    All heavy initialization (DB schema, bundle validation) occurs inside run()
    before the simulation loop.
    """

    def __init__(
        self,
        system_config: SystemConfig,
        parquet_store: ParquetStore,
        bundle_ingest: ZiplineBundleIngest,
    ) -> None:
        self._system_config = system_config
        self._parquet_store = parquet_store
        self._bundle_ingest = bundle_ingest
        self._metrics_calculator: object | None = None

    def _get_metrics_calculator(self) -> object:
        """Lazy-init MetricsCalculator to avoid circular import at module level."""
        if self._metrics_calculator is None:
            from src.backtest.metrics import MetricsCalculator

            self._metrics_calculator = MetricsCalculator()
        return self._metrics_calculator

    # ──────────────────────────────────────────────────────────────────────────
    # Validation Helpers (all fail-fast, called before simulation)
    # ──────────────────────────────────────────────────────────────────────────

    def _validate_allocation(
        self,
        strategies: list[BaseStrategy],
        weights: dict[str, float],
        allow_overallocation: bool,
    ) -> None:
        """Validate strategy-weight bijection, count bounds, and weight constraints.

        Raises CapitalAllocationError on any violation.
        """
        from src.core.errors import CapitalAllocationError

        # Count bounds
        count = len(strategies)
        if count < _STRATEGY_COUNT_MIN or count > _STRATEGY_COUNT_MAX:
            msg = f"Strategy count {count} outside permitted range {_STRATEGY_COUNT_MIN} to {_STRATEGY_COUNT_MAX}"
            raise CapitalAllocationError(msg)

        # Bijection check: every strategy must have a weight key
        strategy_names = {s.name for s in strategies}
        weight_keys = set(weights.keys())

        unallocated = strategy_names - weight_keys
        if unallocated:
            msg = f"Strategy '{sorted(unallocated)[0]}' has no corresponding allocation key"
            raise CapitalAllocationError(msg)

        orphaned = weight_keys - strategy_names
        if orphaned:
            msg = f"Allocation key '{sorted(orphaned)[0]}' has no matching strategy in the provided list"
            raise CapitalAllocationError(msg)

        # Weight constraints via AllocationWeightsModel (raises ValidationError → wrap)
        try:
            AllocationWeightsModel(weights=weights, allow_overallocation=allow_overallocation)
        except Exception as exc:
            msg = str(exc)
            raise CapitalAllocationError(msg) from exc

    def _validate_strategies(self, strategies: list[BaseStrategy]) -> None:
        """Validate strategy names and parameters.

        Raises ValueError on name/parameter violations.
        """
        for strategy in strategies:
            name = strategy.name

            # Name regex validation
            if not _STRATEGY_NAME_RE.match(name):
                msg = f"Strategy name '{name}' does not match pattern [a-z][a-z0-9_]* (1-64 chars)"
                raise ValueError(msg)
            if len(name) > _STRATEGY_NAME_MAX_LEN:
                msg = f"Strategy name '{name}' exceeds maximum length of {_STRATEGY_NAME_MAX_LEN} chars"
                raise ValueError(msg)

            # Parameters existence and type check
            params = getattr(strategy, "parameters", None)
            if not isinstance(params, dict):
                msg = f"Strategy '{name}' does not expose a 'parameters' dict attribute"
                raise ValueError(msg)

            # JSON-serializability check
            try:
                serialized = json.dumps(params, sort_keys=True)
            except (TypeError, ValueError) as exc:
                msg = f"Strategy '{name}' parameters are not JSON-serializable: {exc}"
                raise ValueError(msg) from exc

            # Size check
            if len(serialized.encode("utf-8")) > _PARAMS_MAX_BYTES:
                msg = (
                    f"Strategy '{name}' serialized parameters exceed {_PARAMS_MAX_BYTES} bytes "
                    f"({len(serialized.encode('utf-8'))} bytes)"
                )
                raise ValueError(msg)

    def _validate_config(
        self,
        initial_capital: float,
        start_date: datetime.date | None,
        end_date: datetime.date | None,
        tracking_error_threshold: float,
        allow_overallocation: bool,
    ) -> PortfolioSimConfig:
        """Validate simulation configuration via PortfolioSimConfig model.

        Returns the validated config on success. Raises ValidationError on failure.
        """
        if start_date is None or end_date is None:
            msg = "start_date and end_date are required"
            raise ValueError(msg)

        return PortfolioSimConfig(
            initial_capital=initial_capital,
            start_date=start_date,
            end_date=end_date,
            tracking_error_threshold=tracking_error_threshold,
            allow_overallocation=allow_overallocation,
        )

    def _validate_bundle(
        self,
        strategy_symbols: dict[str, str],
        sec_type: str,
    ) -> None:
        """Validate that the Zipline bundle directory exists and contains all symbols.

        Checks the actual compiled bcolz bundle directory for an ``assets.sqlite``
        file that lists the ingested symbols, rather than using a Parquet daily-data
        read as a proxy. This ensures validation works when only minute-bar data
        has been ingested (no daily Parquet needed).

        Aggregates all missing symbols into a single error message.
        Raises BundleIngestError on failure.
        """
        import sqlite3 as _sqlite3

        from src.backtest.zipline_bundle_ingest import _BUNDLE_CONFIG
        from src.core.errors import BundleIngestError

        zipline_root = self._bundle_ingest._resolve_zipline_root()

        if not zipline_root.exists():
            msg = f"Zipline bundle directory does not exist at {zipline_root}. Run ZiplineBundleIngest.refresh() first."
            raise BundleIngestError(msg)

        # Resolve the bundle name for this sec_type.
        bundle_name: str | None = None
        for name, cfg in _BUNDLE_CONFIG.items():
            if cfg["sec_type"] == sec_type:
                bundle_name = name
                break

        if bundle_name is None:
            msg = f"No bundle configured for sec_type '{sec_type}'. Known: {sorted(_BUNDLE_CONFIG.keys())}"
            raise BundleIngestError(msg)

        # Zipline stores bundles under ZIPLINE_ROOT/data/<bundle_name>/ — the
        # data/ subdirectory is added by Zipline's data_root() helper.
        bundle_dir = zipline_root / "data" / bundle_name
        if not bundle_dir.exists():
            msg = (
                f"Bundle directory '{bundle_name}' does not exist at {bundle_dir}. "
                f"Run ZiplineBundleIngest.ingest_minute_bundle('{bundle_name}') first."
            )
            raise BundleIngestError(msg)

        # Check the assets.sqlite inside the bundle for ingested symbols.
        assets_db = bundle_dir / "assets.sqlite"
        if not assets_db.exists():
            msg = f"No assets.sqlite in bundle '{bundle_name}' at {bundle_dir}. Bundle may be corrupt — re-ingest."
            raise BundleIngestError(msg)

        try:
            conn = _sqlite3.connect(str(assets_db))
            rows = conn.execute("SELECT symbol FROM equities").fetchall()
            conn.close()
            ingested_symbols = {row[0] for row in rows}
        except _sqlite3.Error:
            # If we can't read the asset DB, fall back to checking the base bar
            # interval in ParquetStore (the data source for the bundle).
            ingested_symbols = set()
            unique_symbols = set(strategy_symbols.values())
            bar_size = self._bundle_ingest._base_bar_interval
            for symbol in unique_symbols:
                df = self._parquet_store.read(symbol, sec_type, bar_size)
                if df is not None:
                    ingested_symbols.add(symbol)

        missing_symbols = [s for s in sorted(set(strategy_symbols.values())) if s not in ingested_symbols]

        if missing_symbols:
            msg = f"Missing symbols in bundle '{bundle_name}': {', '.join(missing_symbols)}"
            raise BundleIngestError(msg)

    # ──────────────────────────────────────────────────────────────────────────
    # Public API
    # ──────────────────────────────────────────────────────────────────────────

    def _warn_same_close_strategies(self, strategies: list[BaseStrategy], db_path: Path) -> None:
        """Log a WARNING for each strategy whose registry entry has SAME_CLOSE timing.

        Zipline always fills at next-open. When a strategy's ``backtest_assumptions``
        in the registry specifies ``execution_timing='SAME_CLOSE'``, the user
        should switch to the Portfolio Simulator for accurate close-price fills.

        This is a best-effort advisory — ALL errors are silently swallowed so
        that a missing or corrupt registry never blocks a Zipline run.

        Parameters
        ----------
        strategies:
            The strategies about to be simulated.
        db_path:
            Path to the Strategy Registry SQLite database.
        """
        try:
            conn = sqlite3.connect(str(db_path))
            try:
                conn.execute("PRAGMA busy_timeout=1000;")
                for strategy in strategies:
                    row = conn.execute(
                        "SELECT backtest_assumptions FROM strategies WHERE strategy_name = ?",
                        (strategy.name,),
                    ).fetchone()
                    if row is None or row[0] is None:
                        continue
                    try:
                        parsed = json.loads(row[0])
                    except (json.JSONDecodeError, TypeError):
                        continue
                    if isinstance(parsed, dict) and parsed.get("execution_timing") == "SAME_CLOSE":
                        logger.warning(
                            "Strategy '%s' has execution_timing='SAME_CLOSE' but Zipline always "
                            "fills at next-open. Use 'research.py simulate' with fill_model=SAME_CLOSE "
                            "for close-price fills, or pass --execution-timing NEXT_OPEN to the pipeline.",
                            strategy.name,
                            extra={"domain": "[SYSTEM.DATA]"},
                        )
            finally:
                conn.close()
        except Exception:  # S110: silent by design — registry is optional (AC-5.4)
            logger.debug("SAME_CLOSE warning check failed silently", exc_info=True)

    def run(  # noqa: PLR0913
        self,
        strategies: list[BaseStrategy],
        allocation_weights: dict[str, float],
        strategy_symbols: dict[str, str],
        sec_type: str = "STK",
        initial_capital: float = 100_000.0,
        start_date: datetime.date | None = None,
        end_date: datetime.date | None = None,
        tracking_error_threshold: float = 0.005,
        allow_overallocation: bool = False,
        persist: bool = True,
    ) -> PortfolioSimResult:
        """Execute multi-strategy portfolio simulation.

        Orchestrates the full pipeline: validation, simulation, cross-verification,
        metrics computation, DB persistence.

        Parameters
        ----------
        strategies:
            List of 1-25 BaseStrategy instances with optimized parameters.
        allocation_weights:
            Dict mapping strategy.name to fractional weight [0.0, 1.0].
        strategy_symbols:
            Dict mapping strategy.name to its trading symbol.
        sec_type:
            Security type (default "STK").
        initial_capital:
            Starting portfolio value (default 100,000).
        start_date:
            Simulation start date.
        end_date:
            Simulation end date.
        tracking_error_threshold:
            Cross-verification threshold (default 0.005 = 0.5%).
        allow_overallocation:
            If True, allow weight sum > 1.0.
        persist:
            Whether to write the per-strategy results to the Strategy Registry
            DB (default True, preserving existing behaviour for every current
            caller). The research pipeline passes False so each candidate's
            isolated simulation produces metrics WITHOUT claiming the
            strategy's registry row — the pipeline performs exactly one
            registry write per run, after the winner is resolved.

            The schema initialization in Step 6 is deliberately NOT gated on
            this flag: it is idempotent DDL, costs nothing when the schema
            already exists, and the returned metrics are unaffected either way.

        Returns
        -------
        PortfolioSimResult
            Complete simulation results. Identical regardless of `persist`.

        Raises
        ------
        CapitalAllocationError
            On weight/count/bijection validation failure.
        ValueError
            On strategy name/parameter/config validation failure.
        BundleIngestError
            On missing bundle directory or symbols.
        ZiplineCompatibilityError
            If Zipline cannot be imported.
        """
        import numpy as np

        from src.backtest.metrics import MetricsCalculator

        # ── Step 1: Zipline compatibility gate ────────────────────────────────
        compat_result = self._bundle_ingest.check_compatibility()
        logger.info(
            "Zipline compatibility: Python %s, zipline %s",
            compat_result.get("python_version"),
            compat_result.get("zipline_version"),
            extra={"domain": "[SYSTEM.DATA]"},
        )

        # ── Step 2: Validate allocation weights ──────────────────────────────
        self._validate_allocation(strategies, allocation_weights, allow_overallocation)

        # ── Step 3: Validate strategy parameters & names ─────────────────────
        self._validate_strategies(strategies)

        # ── Step 4: Validate simulation config ───────────────────────────────
        sim_config = self._validate_config(
            initial_capital, start_date, end_date, tracking_error_threshold, allow_overallocation
        )

        # ── Step 5: Validate bundle availability ─────────────────────────────
        self._validate_bundle(strategy_symbols, sec_type)

        # ── Step 6: Initialize Strategy Registry DB schema ───────────────────
        db_path = Path(self._system_config.storage.strategy_registry_db)
        _init_registry_db(db_path)

        # ── Step 6b: Warn about SAME_CLOSE strategies (informational) ────────
        self._warn_same_close_strategies(strategies, db_path)

        # ── Step 7: Run Zipline simulation ───────────────────────────────────
        # Resolve the bundle name from sec_type using _BUNDLE_CONFIG.
        from src.backtest.zipline_bundle_ingest import _BUNDLE_CONFIG

        resolved_bundle_name = "ibkr_stk"  # default
        for bname, bcfg in _BUNDLE_CONFIG.items():
            if bcfg["sec_type"] == sec_type:
                resolved_bundle_name = bname
                break

        zipline_adapter = ZiplineAdapter(
            strategies=strategies,
            allocation_weights=allocation_weights,
            strategy_symbols=strategy_symbols,
            system_config=self._system_config,
            bundle_ingest=self._bundle_ingest,
            bundle_name=resolved_bundle_name,
        )
        sim_output = zipline_adapter.run_simulation(
            initial_capital=initial_capital,
            start_date=sim_config.start_date,
            end_date=sim_config.end_date,
        )

        # ── Step 8: Conditionally run VectorbtPortfolioAdapter ───────────────
        vbt_adapter = VectorbtPortfolioAdapter(
            strategies=strategies,
            allocation_weights=allocation_weights,
            system_config=self._system_config,
            parquet_store=self._parquet_store,
        )
        vbt_portfolios = vbt_adapter.run_validation(
            signal_cache=sim_output.signal_cache,
            strategy_symbols=strategy_symbols,
            sec_type=sec_type,
            initial_capital=initial_capital,
            start_date=sim_config.start_date,
            end_date=sim_config.end_date,
        )

        # ── Step 9: Cross-verification gate ──────────────────────────────────
        tracking_error = self._compute_tracking_error(
            sim_output=sim_output,
            vbt_portfolios=vbt_portfolios,
            allocation_weights=allocation_weights,
            threshold=tracking_error_threshold,
        )

        # ── Step 10: Compute per-strategy metrics ────────────────────────────
        metrics_calc = MetricsCalculator()
        per_strategy_metrics: dict[str, dict[str, float]] = {}

        for strategy in strategies:
            name = strategy.name
            equity_curve = sim_output.per_strategy_equity_curves.get(name, np.array([]))
            trade_pnl = sim_output.trade_pnls.get(name, None)
            trade_rec = sim_output.trade_records.get(name, None)
            close_arr = sim_output.per_strategy_close.get(name, None)
            bar_minutes = self._bar_size_to_minutes(strategy.timeframe)

            if len(equity_curve) == 0:
                per_strategy_metrics[name] = {}
                continue

            metrics = metrics_calc.compute_all(
                equity_curve,
                trade_pnl if trade_pnl is not None and len(trade_pnl) > 0 else None,
                trade_rec if trade_rec is not None and len(trade_rec) > 0 else None,
                bar_minutes,
                close_arr,
            )
            per_strategy_metrics[name] = metrics

        # ── Step 11: Compute aggregate portfolio metrics ─────────────────────
        aggregate_metrics = self._compute_aggregate_metrics(
            strategies=strategies,
            sim_output=sim_output,
            metrics_calc=metrics_calc,
            per_strategy_metrics=per_strategy_metrics,
        )

        # ── Step 12: Persist to Strategy Registry DB ─────────────────────────
        if persist:
            self._persist_to_registry(
                db_path=db_path,
                strategies=strategies,
                per_strategy_metrics=per_strategy_metrics,
                sim_output=sim_output,
                data_start_date=start_date.isoformat() if start_date is not None else None,
                data_end_date=end_date.isoformat() if end_date is not None else None,
            )
        else:
            logger.info(
                "Registry persistence skipped (persist=False) for %d strategy/strategies",
                len(strategies),
                extra={"domain": "[SYSTEM.DATA]"},
            )

        # ── Step 13: Return PortfolioSimResult ───────────────────────────────
        return PortfolioSimResult(
            per_strategy_equity_curves=sim_output.per_strategy_equity_curves,
            per_strategy_metrics=per_strategy_metrics,
            aggregate_metrics=aggregate_metrics,
            tracking_error=tracking_error,
            vbt_portfolios=vbt_portfolios,
            signal_cache=sim_output.signal_cache,
        )

    # ──────────────────────────────────────────────────────────────────────────
    # Private Helpers — Cross-Verification & Metrics
    # ──────────────────────────────────────────────────────────────────────────

    def _compute_tracking_error(
        self,
        sim_output: ZiplineSimOutput,
        vbt_portfolios: dict[str, object] | None,
        allocation_weights: dict[str, float],
        threshold: float,
    ) -> TrackingErrorResult | None:
        """Compute per-strategy and aggregate tracking error between engines."""
        if vbt_portfolios is None:
            logger.info(
                "Cross-verification skipped (vectorbt not available)",
                extra={"domain": "[SYSTEM.DATA]"},
            )
            return None

        per_strategy_te: dict[str, float] = {}

        for name, pf in vbt_portfolios.items():
            zipline_equity = sim_output.per_strategy_equity_curves.get(name)
            if zipline_equity is None or len(zipline_equity) == 0:
                continue

            # Compute cumulative return from Zipline
            zipline_cum_ret = (
                (zipline_equity[-1] - zipline_equity[0]) / zipline_equity[0] if zipline_equity[0] != 0 else 0.0
            )

            # Compute cumulative return from vectorbt Portfolio
            try:
                vbt_total_return = float(pf.total_return())  # type: ignore[attr-defined]
            except (AttributeError, TypeError):
                vbt_total_return = 0.0

            te = abs(zipline_cum_ret - vbt_total_return)
            per_strategy_te[name] = te

        # Aggregate: allocation-weighted sum of per-strategy tracking errors
        aggregate_te = 0.0
        for name, te in per_strategy_te.items():
            weight = allocation_weights.get(name, 0.0)
            aggregate_te += weight * te

        threshold_exceeded = bool(aggregate_te > threshold)

        if threshold_exceeded:
            logger.warning(
                "Cross-verification tracking error %.6f exceeds threshold %.6f. Per-strategy: %s",
                aggregate_te,
                threshold,
                per_strategy_te,
                extra={"domain": "[SYSTEM.DATA]"},
            )

        return TrackingErrorResult(
            aggregate_tracking_error=float(aggregate_te),
            per_strategy=per_strategy_te,
            threshold_exceeded=threshold_exceeded,
        )

    def _compute_aggregate_metrics(
        self,
        strategies: list[BaseStrategy],
        sim_output: ZiplineSimOutput,
        metrics_calc: object,
        per_strategy_metrics: dict[str, dict[str, float]],
    ) -> dict[str, float]:
        """Compute portfolio-level aggregate metrics from weighted equity curves."""
        import numpy as np

        if len(strategies) == 1:
            name = strategies[0].name
            return dict(per_strategy_metrics.get(name, {}))

        # Build combined equity curve: bar-by-bar sum of weighted contributions
        max_len = 0
        for strategy in strategies:
            curve = sim_output.per_strategy_equity_curves.get(strategy.name, np.array([]))
            max_len = max(max_len, len(curve))

        if max_len == 0:
            return {}

        combined = np.zeros(max_len, dtype=np.float64)
        for strategy in strategies:
            name = strategy.name
            curve = sim_output.per_strategy_equity_curves.get(name, np.array([]))
            if len(curve) > 0:
                # Pad shorter curves with their last value
                padded = np.full(max_len, curve[-1] if len(curve) > 0 else 0.0, dtype=np.float64)
                padded[: len(curve)] = curve
                combined += padded

        bar_minutes = self._bar_size_to_minutes(strategies[0].timeframe)
        return metrics_calc.compute_all(combined, None, None, bar_minutes, None)  # type: ignore[no-any-return, attr-defined]

    def _persist_to_registry(  # noqa: PLR0915
        self,
        db_path: Path,
        strategies: list[BaseStrategy],
        per_strategy_metrics: dict[str, dict[str, float]],  # noqa: ARG002
        sim_output: ZiplineSimOutput,
        data_start_date: str | None = None,
        data_end_date: str | None = None,
        backtest_assumptions: BacktestAssumptions | None = None,
    ) -> None:
        """Persist simulation results with structured IS/OOS metrics.

        For each strategy, splits the equity curve (and close prices, trade
        records, trade PnLs) at the IS/OOS boundary, computes metrics for
        each slice independently via ``MetricsCalculator.compute_all()``,
        and writes a structured JSON blob with five top-level keys to
        ``strategies.metrics_json``.

        The method signature is unchanged — all existing callers of
        ``_persist_to_registry()`` continue to work.

        Parameters
        ----------
        per_strategy_metrics:
            Full-period metrics dict returned by the run step. Retained in
            the signature for caller compatibility; IS/OOS metrics are now
            computed from the equity curve directly.
        backtest_assumptions:
            Optional ``BacktestAssumptions`` instance to persist alongside
            the strategy.  Serialized to JSON via ``model_dump_json()``
            and stored in the ``backtest_assumptions`` TEXT column.
            ``None`` writes SQL NULL (AC-3.1, AC-3.3).
        """
        from datetime import UTC
        from datetime import datetime as dt_cls

        from src.backtest.metrics import MetricsCalculator

        _min_bars = 2  # Minimum bars for MetricsCalculator.compute_all()

        oos_split_ratio = self._system_config.backtest.oos_split_ratio
        timestamp = dt_cls.now(tz=UTC).isoformat()
        metrics_calc = MetricsCalculator()

        try:
            with sqlite3.connect(str(db_path)) as conn:
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.execute("PRAGMA synchronous=NORMAL;")
                conn.execute("PRAGMA busy_timeout=5000;")

                for strategy in strategies:
                    name = strategy.name
                    equity_curve = sim_output.per_strategy_equity_curves.get(name)
                    total_bar_count = len(equity_curve) if equity_curve is not None else 0

                    if total_bar_count <= 0:
                        logger.warning(
                            "Skipping DB write for strategy '%s': zero bar count",
                            name,
                            extra={"domain": "[SYSTEM.DATA]"},
                        )
                        continue

                    is_bar_count = floor(total_bar_count * (1.0 - oos_split_ratio))
                    oos_bar_count = total_bar_count - is_bar_count

                    # ── Split equity curve ────────────────────────────  # type: ignore[index]
                    is_equity = equity_curve[:is_bar_count]  # type: ignore[index]
                    oos_equity = equity_curve[is_bar_count:]  # type: ignore[index]

                    # ── Split close prices (if available) ─────────────
                    close = sim_output.per_strategy_close.get(name)
                    is_close = close[:is_bar_count] if close is not None and len(close) == total_bar_count else None
                    oos_close = close[is_bar_count:] if close is not None and len(close) == total_bar_count else None

                    # ── Split trade arrays ────────────────────────────
                    trade_records = sim_output.trade_records.get(name)
                    trade_pnls = sim_output.trade_pnls.get(name)
                    is_records, is_pnls, oos_records, oos_pnls = _partition_trades(
                        trade_records,
                        trade_pnls,
                        is_bar_count,
                    )

                    # ── Compute per-slice metrics ─────────────────────
                    bar_minutes = self._bar_size_to_minutes(strategy.timeframe)

                    is_metrics: dict[str, float]
                    if len(is_equity) >= _min_bars:
                        is_metrics = metrics_calc.compute_all(
                            is_equity,
                            is_pnls,
                            is_records,
                            bar_minutes,
                            is_close,
                        )
                    else:
                        is_metrics = {}
                        logger.warning(
                            "Strategy '%s': IS slice has %d bars (< %d), persisting empty IS metrics",
                            name,
                            len(is_equity),
                            _min_bars,
                            extra={"domain": "[SYSTEM.DATA]"},
                        )

                    oos_metrics: dict[str, float]
                    if len(oos_equity) >= _min_bars:
                        oos_metrics = metrics_calc.compute_all(
                            oos_equity,
                            oos_pnls,
                            oos_records,
                            bar_minutes,
                            oos_close,
                        )
                    else:
                        oos_metrics = {}
                        logger.warning(
                            "Strategy '%s': OOS slice has %d bars (< %d), persisting empty OOS metrics",
                            name,
                            len(oos_equity),
                            _min_bars,
                            extra={"domain": "[SYSTEM.DATA]"},
                        )

                    # ── Serialize and persist ─────────────────────────
                    source_hash = self._compute_source_hash(strategy)
                    params_json = json.dumps(getattr(strategy, "parameters", {}), sort_keys=True)
                    metrics_json = self._serialize_structured_metrics(
                        is_metrics,
                        oos_metrics,
                        data_start_date,
                        data_end_date,
                        strategy.timeframe,
                    )

                    conn.execute(
                        """INSERT OR REPLACE INTO strategies (
                            strategy_name, source_hash, optimized_parameters,
                            oos_split_ratio, oos_bar_count, is_bar_count,
                            timestamp, status, metrics_json,
                            backtest_assumptions
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            name,
                            source_hash,
                            params_json,
                            oos_split_ratio,
                            oos_bar_count,
                            is_bar_count,
                            timestamp,
                            "screened",
                            metrics_json,
                            backtest_assumptions.model_dump_json() if backtest_assumptions is not None else None,
                        ),
                    )

                    logger.info(
                        "Persisted structured metrics for strategy '%s': IS bars=%d, OOS bars=%d",
                        name,
                        is_bar_count,
                        oos_bar_count,
                        extra={"domain": "[SYSTEM.DATA]"},
                    )

                conn.commit()

            logger.info(
                "Persisted %d strategy results to registry DB at %s",
                len(strategies),
                db_path,
                extra={"domain": "[SYSTEM.DATA]"},
            )

        except sqlite3.Error as exc:
            logger.error(
                "Strategy Registry DB write failed: %s",
                exc,
                extra={"domain": "[SYSTEM.DATA]"},
            )
            raise

    @staticmethod
    def _serialize_structured_metrics(
        is_metrics: dict[str, float],
        oos_metrics: dict[str, float],
        data_start_date: str | None,
        data_end_date: str | None,
        bar_size: str,
    ) -> str:
        """Serialize IS/OOS metrics to structured JSON with NaN/Inf → null.

        Produces a JSON blob with exactly five top-level keys:
        ``is_metrics``, ``oos_metrics``, ``data_start_date``,
        ``data_end_date``, ``bar_size``.  Values of ``NaN`` and ``Inf``
        (positive or negative) inside the metric sub-dicts are replaced
        with ``None`` (``null`` in JSON).

        Parameters
        ----------
        is_metrics:
            In-sample metric dict.  Keys are metric names, values are
            ``float`` (may include ``NaN`` / ``Inf``).
        oos_metrics:
            Out-of-sample metric dict.
        data_start_date:
            ISO 8601 date string for the first bar, or ``None``.
        data_end_date:
            ISO 8601 date string for the last bar, or ``None``.
        bar_size:
            IBKR bar-size string matching the strategy's ``timeframe``
            property (e.g. ``"5 mins"``, ``"1 day"``).

        Returns
        -------
        str
            JSON string with exactly five top-level keys.
        """

        def _sanitize(metrics: dict[str, float]) -> dict[str, float | None]:
            sanitized: dict[str, float | None] = {}
            for key, value in metrics.items():
                if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
                    sanitized[key] = None
                else:
                    sanitized[key] = value
            return sanitized

        blob: dict[str, object] = {
            "is_metrics": _sanitize(is_metrics),
            "oos_metrics": _sanitize(oos_metrics),
            "data_start_date": data_start_date,
            "data_end_date": data_end_date,
            "bar_size": bar_size,
        }
        return json.dumps(blob, sort_keys=True)

    @staticmethod
    def _compute_source_hash(strategy: BaseStrategy) -> str:
        """Compute SHA-256 hash of strategy source file."""
        try:
            source_file = inspect.getfile(strategy.__class__)
            content = Path(source_file).read_bytes()
            return hashlib.sha256(content).hexdigest()
        except (TypeError, OSError):
            return hashlib.sha256(strategy.name.encode()).hexdigest()

    @staticmethod
    def _bar_size_to_minutes(bar_size: str) -> float:
        """Convert IBKR bar size string to minutes.

        Delegates to the shared ``BAR_SIZE_MINUTES`` constant in
        ``src.core.const``.  Retained as a method for backward-compatible
        call sites within this class.
        """
        return BAR_SIZE_MINUTES.get(bar_size, 5.0)
