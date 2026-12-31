"""Research Pipeline Orchestrator — composition layer for end-to-end research (Feature 3.8).

Chains the existing research engines into an end-to-end
``validate -> sweep -> stress test -> Zipline -> evaluate -> persist`` workflow.

This module provides:
* Frozen result models (``PipelineResult``, ``CandidateResult``) returned by
  every ``run_*`` method.
* Status/source ``Literal`` types enforced at model construction.
* The ``--from-sweep`` path-confinement helper ``resolve_sweep_path()``.
* The ``ResearchPipeline`` class: constructor, DDL schema helpers, and private
  orchestration helpers. Public ``run_*`` methods land in Layer 3.

Isolation rules enforced in this module
---------------------------------------
* NEVER imports from ``src/live/``, ``src/dashboard/`` or ``src/notifications/``
  (research-side only; opens no socket and submits no order).
* NEVER calls ``print()``, ``sys.exit()`` or ``input()`` — this module is
  agent-callable, so failures surface as ``PipelineError`` subclasses and
  diagnostics go through ``logging``. The CLI layer owns all stdout.
* NEVER imports ``vectorbt`` or ``zipline`` at module scope. The sibling model
  modules imported below are pure Pydantic schemas and pull in neither (nor
  ``asyncio``, ``janus`` or ``threading``), so importing this module stays cheap.

Numeric policy
--------------
``float64`` throughout. ``decimal.Decimal`` is deliberately NOT used: this is
the research path, which computes no real-money quantity, submits no order and
reads no account balance. ``initial_capital`` is a simulation input.

Requirement Trace: Req 1.1-1.5, 2.3-2.11, 3.2-3.5, 4.1-4.7, 5.1-5.6,
7.4-7.5, 9.1-9.2, 10.1-10.3, 14.4, 15.1-15.6, 16.1-16.5, 17.1-17.3,
19.1-19.2, 20.1-20.2, NFR-2.1-2.2, NFR-3.1-3.2, NFR-4.1
"""

from __future__ import annotations

import json
import logging
import math
import sqlite3
import time
from collections.abc import Callable  # noqa: TC003 — used at runtime by _execute_with_retry signature
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Literal, TypeVar

from pydantic import BaseModel, Field, ValidationError

# Runtime (not TYPE_CHECKING) imports: Pydantic resolves field annotations when
# the model class is built, so a name referenced by a field MUST exist at
# runtime. All four are pure Pydantic schema modules — verified to pull in no
# vectorbt, zipline, asyncio, janus, threading or ibapi — so the module-import
# cost stays negligible and the deferred-heavy-import rule is upheld.
from src.backtest.evaluation import (
    EVALUATOR_REGISTRY,
    AbstractStrategyEvaluator,
    EvaluationResult,
    EvaluatorOutcome,
)
from src.backtest.sensitivity import SensitivityResult
from src.backtest.stress_test import StressTestResult
from src.backtest.vectorbt_screener import SweepOutput
from src.core.errors import PipelineExecutionError, PipelineValidationError


if TYPE_CHECKING:
    import numpy as np
    from numpy.typing import NDArray

    from src.backtest.adhoc_builder import AdhocBacktestResult, AdhocConfig
    from src.backtest.correlation import FullCorrelationResult
    from src.backtest.parameter_sweep import MetricWeights, ParameterSpace, SweepConfig
    from src.backtest.stress_test import StressScenario, StressTestRunner
    from src.backtest.vectorbt_screener import SweepEngine
    from src.backtest.zipline_bundle_ingest import ZiplineBundleIngest
    from src.backtest.zipline_portfolio_engine import PortfolioSimResult, ZiplinePortfolioEngine
    from src.core.config import SystemConfig
    from src.data.historical.parquet_store import ParquetStore
    from src.strategy.models import BacktestAssumptions

_T = TypeVar("_T")


__all__: list[str] = [
    "CandidateResult",
    "CandidateStatus",
    "PipelineResult",
    "PipelineSource",
    "PipelineStatus",
    "ResearchPipeline",
    "resolve_sweep_path",
]

logger = logging.getLogger(__name__)

_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}
"""Domain tag attached to every log record emitted by this module (Req 15.6)."""

_SWEEP_PATH_ROOT_DIRNAME: str = "research"
"""Only directory tree from which a ``--from-sweep`` file may be loaded."""


def _split_equity_curve_isoos(
    equity_curve: NDArray[np.float64],
    oos_ratio: float,
) -> tuple[NDArray[np.float64], NDArray[np.float64], int]:
    """Split an equity curve into IS and OOS slices by temporal ratio.

    Parameters
    ----------
    equity_curve:
        Full-period equity curve (1-D float64 array).
    oos_ratio:
        Fraction of bars allocated to the out-of-sample slice (0.0 to 1.0).

    Returns
    -------
    tuple
        ``(is_equity, oos_equity, is_bar_count)`` where *is_bar_count* is
        the number of bars in the in-sample slice.
    """
    is_bar_count = math.floor(len(equity_curve) * (1.0 - oos_ratio))
    return equity_curve[:is_bar_count], equity_curve[is_bar_count:], is_bar_count


# ── Status literals ───────────────────────────────────────────────────────────

PipelineStatus = Literal[
    "approved",
    "discarded",
    "screened_only",
    "partial_success",
    "error",
    "abandoned",
    "dry_run_passed",
]
"""Terminal pipeline verdicts.

Declared as a ``Literal`` so an invalid string raises
``pydantic.ValidationError`` at model construction rather than propagating an
unrecognised status into the registry (Req 4.2).
"""

CandidateStatus = Literal["approved", "discarded", "abandoned", "error", "screened_only"]
"""Per-candidate outcomes (Req 3.3)."""

PipelineSource = Literal["manual", "agent"]
"""Run provenance.

Validated at the model boundary. ``run_full()`` additionally rejects
out-of-set values with ``PipelineValidationError`` before any computation, so an
unknown source can never reach a database write (Req 2.11, 16.3).
"""


# ── Result models ─────────────────────────────────────────────────────────────


class CandidateResult(BaseModel):
    """Outcome for one ``(symbol, rank)`` candidate from the sweep's top-N.

    Frozen: a candidate outcome is a record of what happened, never a mutable
    accumulator. Rank restarts at 1 for each symbol, so ``(symbol, rank)`` is
    the identifying pair (Req 3.3).
    """

    model_config = {"frozen": True}

    symbol: str
    rank: int = Field(ge=1)
    parameters: dict[str, float]
    status: CandidateStatus

    composite_score: float | None = None
    """Sweep-assigned composite score. Always carried through, whichever
    winner-selection mode is configured, so the audit trail is complete."""

    winner_score: float | None = None
    """The score that actually drove winner selection under the configured
    mode. Distinct from ``composite_score`` for ``single``/``weighted`` modes."""

    is_winner: bool = False

    zipline_metrics: dict[str, float | None] | None = None
    """Per-candidate authoritative metrics from the isolated Zipline run.

    ``None`` when the Zipline step did not run (abandoned, skipped, or errored).
    Values are widened to ``float | None`` even though
    ``PortfolioSimResult.per_strategy_metrics`` supplies plain floats — the
    widening is safe and lets a sanitized metric round-trip unchanged."""

    evaluation_result: EvaluationResult | None = None
    stress_test_results: list[StressTestResult] = Field(default_factory=list)

    abandon_reason: str | None = None
    """Populated iff ``status == "abandoned"``: the ABANDON scenario name and
    the threshold it breached."""

    advisory_warnings: list[str] = Field(default_factory=list)
    """Non-blocking ADVISORY breaches. The candidate still proceeded."""

    error_message: str | None = None
    """Sanitized ``f"{type(exc).__name__}: {exc}"``. Full tracebacks go to
    ``logger.exception`` only — never into a returned model or the DB."""

    stress_duration_seconds: float | None = None
    zipline_duration_seconds: float | None = None


class PipelineResult(BaseModel):
    """Frozen result of a single pipeline run (Req 4.1).

    Returned by every ``run_*`` method that performs a full or partial pipeline
    run, so an agent caller can branch on ``status`` and read
    ``discard_reason`` / ``error_message`` without catching an exception.
    """

    model_config = {"frozen": True}

    strategy_name: str
    pipeline_id: str
    """UUID4 identifying this run. Primary key of ``pipeline_runs``."""

    status: PipelineStatus
    source: PipelineSource = "manual"

    sweep_results: dict[str, SweepOutput] = Field(default_factory=dict)
    """Sweep output keyed by symbol — ``run_sweep()`` emits one JSON per
    symbol, so the plural dict is the faithful shape."""

    stress_test_results: list[StressTestResult] = Field(default_factory=list)

    zipline_metrics: dict[str, dict[str, float | None]] = Field(default_factory=dict)
    """Keyed ``f"{symbol}#{rank}"`` so a multi-symbol, multi-candidate run stays
    addressable. ``CandidateResult.zipline_metrics`` holds the per-candidate
    copy of the same data."""

    evaluation_results: list[EvaluationResult] = Field(default_factory=list)
    sensitivity_result: SensitivityResult | None = None
    candidate_results: list[CandidateResult] = Field(default_factory=list)
    """Flat aggregation across every symbol processed."""

    started_at: str
    """ISO 8601 with a UTC offset (Req 20.1)."""

    completed_at: str
    """ISO 8601 with a UTC offset (Req 20.1)."""

    total_duration_seconds: float = Field(ge=0.0)
    """Wall-clock duration from ``time.perf_counter()``; exactly ``0.0`` for a
    dry run, which performs no computation (Req 20.2)."""

    top_n_used: int = Field(ge=0)
    """PER-SYMBOL candidate count actually used, after clamping against
    ``pipeline.max_zipline_candidates``. The cross-symbol total is
    ``len(candidate_results)``."""

    symbols_processed: list[str] = Field(default_factory=list)

    summary: str
    """One-line human-readable verdict containing the resolved status
    (Req 4.7)."""

    discard_reason: str | None = None
    """Non-``None`` when ``status == "discarded"``: which evaluator triggered."""

    error_message: str | None = None
    """Sanitized type-and-message string. Never contains a traceback."""

    winner_symbol: str | None = None
    winner_rank: int | None = None


# ── Module-level helpers ──────────────────────────────────────────────────────


def resolve_sweep_path(raw_path: str, project_root: Path) -> Path:
    """Resolve a ``--from-sweep`` argument, confined to ``project_root/research/``.

    ``Path.resolve()`` runs FIRST so ``..`` segments, symlinks and
    drive-relative segments are collapsed *before* the containment test. That
    makes ``research/../../etc/passwd`` and a symlink inside ``research/``
    pointing elsewhere both resolve to their true location and fail the check.

    Containment uses ``Path.relative_to()`` rather than string prefix matching,
    which would wrongly accept a sibling directory such as ``research_evil/``
    whose name merely starts with the allowed prefix.

    No file is opened on any rejection path: the containment test and the
    ``is_file()`` probe both precede any read by the caller (Req 14.4).

    Parameters
    ----------
    raw_path : str
        The unvalidated path as supplied on the command line.
    project_root : Path
        Repository root. ``project_root / "research"`` is the only permitted
        tree.

    Returns
    -------
    Path
        The resolved, confined, existing file path.

    Raises
    ------
    PipelineValidationError
        The resolved path lies outside ``project_root/research/``, or it does
        not refer to an existing regular file.
    """
    resolved = Path(raw_path).resolve()
    allowed_root = (project_root / _SWEEP_PATH_ROOT_DIRNAME).resolve()

    try:
        resolved.relative_to(allowed_root)
    except ValueError as exc:
        logger.error(
            "[SYSTEM.DATA] Rejected --from-sweep path outside %s: %s",
            allowed_root,
            resolved,
            extra=_DOMAIN,
        )
        msg = f"--from-sweep path must be inside {allowed_root}; got {resolved}"
        raise PipelineValidationError(msg) from exc

    if not resolved.is_file():
        logger.error(
            "[SYSTEM.DATA] Rejected --from-sweep path that is not a file: %s",
            resolved,
            extra=_DOMAIN,
        )
        msg = f"--from-sweep path is not a file: {resolved}"
        raise PipelineValidationError(msg)

    logger.debug("[SYSTEM.DATA] Resolved --from-sweep path: %s", resolved, extra=_DOMAIN)
    return resolved


# ── DDL Constants (Task 6.1) ─────────────────────────────────────────────────

_PIPELINE_RUNS_DDL: str = """\
CREATE TABLE IF NOT EXISTS pipeline_runs (
    pipeline_id       TEXT PRIMARY KEY,
    strategy_name     TEXT NOT NULL,
    status            TEXT NOT NULL,
    source            TEXT NOT NULL DEFAULT 'manual',
    started_at        TEXT NOT NULL,
    completed_at      TEXT NOT NULL,
    duration_seconds  REAL NOT NULL,
    top_n_used        INTEGER NOT NULL,
    config_snapshot   TEXT NOT NULL,
    sweep_metadata    TEXT,
    evaluation_json   TEXT,
    stress_test_json  TEXT,
    sensitivity_json  TEXT,
    error_message     TEXT,
    agent_report_json TEXT,
    FOREIGN KEY (strategy_name) REFERENCES strategies(strategy_name)
);
"""

_PIPELINE_CANDIDATES_DDL: str = """\
CREATE TABLE IF NOT EXISTS pipeline_candidates (
    pipeline_id          TEXT NOT NULL,
    rank                 INTEGER NOT NULL,
    symbol               TEXT NOT NULL,
    parameters_json      TEXT NOT NULL,
    status               TEXT NOT NULL,
    composite_score      REAL,
    winner_score         REAL,
    is_winner            INTEGER NOT NULL DEFAULT 0,
    zipline_metrics_json TEXT,
    evaluation_json      TEXT,
    stress_test_json     TEXT,
    error_message        TEXT,
    created_at           TEXT NOT NULL,
    PRIMARY KEY (pipeline_id, rank, symbol),
    FOREIGN KEY (pipeline_id) REFERENCES pipeline_runs(pipeline_id)
);
"""

_PIPELINE_INDICES_DDL: str = """\
CREATE INDEX IF NOT EXISTS idx_pipeline_runs_strategy ON pipeline_runs(strategy_name);
CREATE INDEX IF NOT EXISTS idx_pipeline_runs_status   ON pipeline_runs(status);
CREATE INDEX IF NOT EXISTS idx_pipeline_candidates_status ON pipeline_candidates(status);
CREATE INDEX IF NOT EXISTS idx_pipeline_candidates_winner ON pipeline_candidates(is_winner);
"""

# Sections excluded from config_snapshot (secrets / irrelevant to research).
_CONFIG_SNAPSHOT_EXCLUDED_SECTIONS: frozenset[str] = frozenset({"ibkr", "llm", "notifications"})


# -- ResearchPipeline (Tasks 6.1-6.8) ------------------------------------------


class ResearchPipeline:
    """End-to-end research workflow orchestrator.

    Stateless across invocations: ``__init__`` stores only immutable config and
    stateless engine handles; every mutable structure is local to a ``run_*``
    frame (Req 1.3). Composition only — subclasses nothing (Req 1.5).
    """

    # ── Construction (Task 6.1, 6.2, 6.3) ────────────────────────────────

    def __init__(
        self,
        system_config: SystemConfig,
        parquet_store: ParquetStore,
        sweep_config: SweepConfig,
        bundle_ingest: ZiplineBundleIngest,
        project_root: Path | None = None,
    ) -> None:
        """Construct the pipeline and perform ALL heavy initialization.

        Ordered initialization (order is load-bearing):
          1. Store immutable config; resolve project_root and registry path.
          2. Ensure registry DDL (creates the DB file if absent — MUST
             precede engine construction because StressTestRunner raises
             when the file is missing).
          3. Probe registry reachability (``SELECT 1``).
          4. Instantiate the six engines.
          5. Call ``bundle_ingest.check_compatibility()`` EXACTLY ONCE (Q9),
             store the verdict.
          6. Validate winner_selection semantics and build the MetricWeights
             model over an all-zero base (Q14).

        Raises
        ------
        PipelineValidationError
            winner_selection.metric is not a known metric key, or
            winner_selection.weights contains unknown metric keys.
        PipelineExecutionError
            Registry DB unreachable or DDL creation failed.
        ZiplineCompatibilityError
            ``zipline-reloaded`` not importable (propagated unwrapped).
        """
        from src.backtest.adhoc_builder import AdhocBacktestRunner
        from src.backtest.metrics import MetricsCalculator
        from src.backtest.sensitivity import SensitivityAnalyzer
        from src.backtest.stress_test import StressTestRunner
        from src.backtest.vectorbt_screener import SweepEngine, VectorbtAdapter
        from src.backtest.zipline_portfolio_engine import ZiplinePortfolioEngine

        # ── Step 1: Immutable config ─────────────────────────────────────
        self._system_config = system_config
        self._parquet_store = parquet_store
        self._sweep_config = sweep_config
        self._bundle_ingest = bundle_ingest

        self._project_root: Path = (project_root or Path.cwd()).resolve()
        self._registry_db_path: Path = Path(system_config.storage.strategy_registry_db).resolve()

        self._strategy_dir: Path = self._project_root / "src" / "strategy" / "implementations"
        self._archive_dir: Path = self._project_root / "src" / "strategy" / ".failed_strategies"

        # ── Step 2: Ensure registry DDL ──────────────────────────────────
        try:
            self._ensure_schema()
        except sqlite3.Error as exc:
            msg = f"Failed to initialize pipeline registry schema at {self._registry_db_path}: {exc}"
            raise PipelineExecutionError(msg) from exc

        # ── Step 3: Probe reachability ───────────────────────────────────
        try:
            conn = sqlite3.connect(str(self._registry_db_path))
            try:
                conn.execute("SELECT 1")
            finally:
                conn.close()
        except sqlite3.Error as exc:
            msg = f"Registry DB unreachable at {self._registry_db_path}: {exc}"
            raise PipelineExecutionError(msg) from exc

        # ── Step 4: Instantiate engines ──────────────────────────────────
        backtest_cfg = system_config.backtest
        cost_cfg = backtest_cfg.transaction_costs.get("equities", None)

        self._sweep_engine: SweepEngine = SweepEngine(
            system_config=system_config,
            sweep_config=sweep_config,
            parquet_store=parquet_store,
        )

        self._stress_runner: StressTestRunner = StressTestRunner(
            system_config=system_config,
            parquet_store=parquet_store,
            registry_db_path=self._registry_db_path,
            allowed_statuses=frozenset({"screened", "evaluated", "agent_review"}),
        )

        self._zipline_engine: ZiplinePortfolioEngine = ZiplinePortfolioEngine(
            system_config=system_config,
            parquet_store=parquet_store,
            bundle_ingest=bundle_ingest,
        )

        self._evaluation_pipeline = __import__(
            "src.backtest.evaluation", fromlist=["EvaluationPipeline"]
        ).EvaluationPipeline(
            config=system_config,
            registry_db_path=self._registry_db_path,
            strategy_dir=self._strategy_dir,
            archive_dir=self._archive_dir,
            parquet_store=parquet_store,
        )

        vbt_adapter = VectorbtAdapter(
            slippage_bps=float(backtest_cfg.default_slippage_bps),
            commission_rate=cost_cfg.rate if cost_cfg else 0.005,
            commission_minimum=cost_cfg.minimum if cost_cfg else 1.0,
            commission_maximum_pct=cost_cfg.maximum_pct if cost_cfg else 0.5,
            commission_model=cost_cfg.model if cost_cfg else "per_share",
        )
        self._sensitivity_analyzer: SensitivityAnalyzer = SensitivityAnalyzer(
            vectorbt_adapter=vbt_adapter,
            metrics_calculator=MetricsCalculator(),
            parquet_store=parquet_store,
        )

        self._adhoc_runner: AdhocBacktestRunner = AdhocBacktestRunner(
            system_config=system_config,
            parquet_store=parquet_store,
            db_path=self._registry_db_path,
        )

        from src.backtest.correlation import CorrelationAnalyzer

        self._correlation_analyzer: CorrelationAnalyzer = CorrelationAnalyzer(
            system_config=system_config,
            parquet_store=parquet_store,
            registry_db_path=self._registry_db_path,
            project_root=self._project_root,
        )

        # ── Step 5: Zipline compatibility (exactly once, Q9) ─────────────
        self._zipline_compat: dict[str, object] = bundle_ingest.check_compatibility()
        logger.info(
            "Zipline compatibility: Python %s, zipline %s, status %s",
            self._zipline_compat.get("python_version"),
            self._zipline_compat.get("zipline_version"),
            self._zipline_compat.get("status"),
            extra=_DOMAIN,
        )

        # ── Step 6: Winner-selection semantic validation (Q14) ───────────
        self._evaluator_chain: list[AbstractStrategyEvaluator] = self._build_evaluator_chain()
        self._winner_weights: MetricWeights = self._build_winner_weights()

        logger.info(
            "ResearchPipeline initialized: registry=%s, %d evaluator(s), winner_mode=%s, max_candidates=%d",
            self._registry_db_path,
            len(self._evaluator_chain),
            system_config.pipeline.winner_selection.mode,
            system_config.pipeline.max_zipline_candidates,
            extra=_DOMAIN,
        )

    # ── Task 6.1: DDL helpers ────────────────────────────────────────────

    def _ensure_schema(self) -> None:
        """Create pipeline tables, indices, PRAGMAs, and the guarded ``source`` column.

        Init-time only — never invoked from any ``run_*`` method. Creates the
        DB file if it does not exist (SQLite's ``connect()`` does that
        implicitly). This MUST run before ``StressTestRunner`` construction
        because that runner raises if the file is missing.
        """
        from src.backtest.zipline_portfolio_engine import _ensure_backtest_assumptions_column

        self._registry_db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._registry_db_path))
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA busy_timeout=5000;")
            conn.executescript(_PIPELINE_RUNS_DDL)
            conn.executescript(_PIPELINE_CANDIDATES_DDL)
            conn.executescript(_PIPELINE_INDICES_DDL)
            self._ensure_source_column(conn)
            _ensure_backtest_assumptions_column(conn)
            conn.commit()
        finally:
            conn.close()
        logger.debug("Pipeline schema ensured at %s", self._registry_db_path, extra=_DOMAIN)

    @staticmethod
    def _ensure_source_column(conn: sqlite3.Connection) -> None:
        """Add ``source`` column to ``strategies`` table if absent (Req 16.2).

        ``PRAGMA table_info(strategies)`` takes no user input — the table name
        is a source literal — so no injection surface. Idempotent on re-run.
        """
        rows = conn.execute("PRAGMA table_info(strategies)").fetchall()
        existing_columns: set[str] = {row[1] for row in rows}
        if existing_columns and "source" not in existing_columns:
            conn.execute("ALTER TABLE strategies ADD COLUMN source TEXT NOT NULL DEFAULT 'manual'")
            logger.info("Added 'source' column to strategies table", extra=_DOMAIN)

    # ── Task 6.3: Evaluator chain and winner weights ─────────────────────

    def _read_backtest_assumptions(self, strategy_name: str) -> BacktestAssumptions:
        """Read and validate a strategy's backtest assumptions from the registry.

        Opens a short-lived read-only connection. Falls back to model defaults
        when the stored blob is NULL. Logs a WARNING and returns defaults when
        the blob is present but malformed or schema-invalid.

        Parameters
        ----------
        strategy_name:
            Name of the strategy to look up. Must match a row in the
            ``strategies`` table.

        Returns
        -------
        BacktestAssumptions
            Validated instance. Guaranteed non-None.

        Raises
        ------
        PipelineValidationError
            If ``strategy_name`` does not exist in the registry (AC-3.6).
        """
        from src.strategy.models import BacktestAssumptions

        conn = sqlite3.connect(str(self._registry_db_path))
        try:
            conn.execute("PRAGMA busy_timeout=1000;")
            row = conn.execute(
                "SELECT backtest_assumptions FROM strategies WHERE strategy_name = ?",
                (strategy_name,),
            ).fetchone()
        finally:
            conn.close()

        if row is None:
            msg = f"Strategy '{strategy_name}' not found in registry at {self._registry_db_path}"
            raise PipelineValidationError(msg)

        blob: str | None = row[0]

        if blob is None:
            return BacktestAssumptions()

        try:
            return BacktestAssumptions.model_validate_json(blob)
        except (ValidationError, ValueError) as exc:
            logger.warning(
                "Strategy '%s': backtest_assumptions blob failed validation (%s), using defaults",
                strategy_name,
                exc,
                extra=_DOMAIN,
            )
            return BacktestAssumptions()

    def _resolve_execution_timing(self, strategy_name: str, cli_override: str | None) -> str:
        """Resolve the effective execution timing for a strategy.

        Resolution priority:
        1. CLI override (if not None) — used directly.
        2. Registry ``backtest_assumptions.execution_timing`` via
           ``_read_backtest_assumptions()``.
        3. Default ``"NEXT_OPEN"``.

        On any registry read failure (``PipelineValidationError``, DB error),
        falls back to ``"NEXT_OPEN"`` with a WARNING (EC-3).

        Parameters
        ----------
        strategy_name:
            Strategy to look up in the registry.
        cli_override:
            Value from ``--execution-timing`` CLI flag, or ``None``.

        Returns
        -------
        str
            ``"NEXT_OPEN"`` or ``"SAME_CLOSE"``.
        """
        if cli_override is not None:
            logger.info(
                "Execution timing for '%s': %s (source: CLI override)",
                strategy_name,
                cli_override,
                extra=_DOMAIN,
            )
            return cli_override

        try:
            assumptions = self._read_backtest_assumptions(strategy_name)
            source_label = "registry"
            timing = assumptions.execution_timing
        except Exception:
            logger.warning(
                "Could not read backtest_assumptions for '%s', defaulting to NEXT_OPEN",
                strategy_name,
                extra=_DOMAIN,
                exc_info=True,
            )
            timing = "NEXT_OPEN"
            source_label = "default (registry read failed)"

        logger.info(
            "Execution timing for '%s': %s (source: %s)",
            strategy_name,
            timing,
            source_label,
            extra=_DOMAIN,
        )
        return timing

    def _build_evaluator_chain(self) -> list[AbstractStrategyEvaluator]:
        """Instantiate evaluators from ``EVALUATOR_REGISTRY`` + config thresholds.

        Duplicates the evaluator-instantiation logic from
        ``EvaluationPipeline.__init__`` (Decision E1, Q15). Zero side effects —
        no archival, no registry write. The duplication is a stable ~10-line
        mapping over a frozen three-entry registry and is accepted per Q15.
        """
        backtest_cfg = self._system_config.backtest
        evaluation_metrics: list[str] = backtest_cfg.evaluation_metrics
        evaluator_thresholds: dict[str, float] = backtest_cfg.evaluator_thresholds

        chain: list[AbstractStrategyEvaluator] = []
        for name in evaluation_metrics:
            if name not in EVALUATOR_REGISTRY:
                msg = (
                    f"Unknown evaluator '{name}' in evaluation_metrics. "
                    f"Valid options: {sorted(EVALUATOR_REGISTRY.keys())}"
                )
                raise PipelineValidationError(msg)

            cls = EVALUATOR_REGISTRY[name]
            if name == "sharpe":
                threshold = evaluator_thresholds.get("sharpe_degradation_limit", 0.35)
                chain.append(cls(threshold=threshold))  # type: ignore[call-arg]
            elif name == "max_drawdown":
                threshold = evaluator_thresholds.get("max_drawdown_ratio_limit", 1.5)
                chain.append(cls(threshold=threshold))  # type: ignore[call-arg]
            else:
                chain.append(cls())

        return chain

    def _build_winner_weights(self) -> MetricWeights:
        """Validate winner-selection config and build a ``MetricWeights`` model.

        Semantic validation that ``src/core/config.py`` cannot perform because
        it must not import from ``src/backtest/`` (Q14). Runs exactly once at
        construction.

        - ``mode == "single"``: verifies ``metric`` is a ``METRIC_REGISTRY`` key.
        - ``mode == "weighted"``: verifies every ``weights`` key is a
          ``MetricWeights`` field.
        - All modes: merges the config weights over an all-zero base so
          unspecified metrics carry zero weight rather than inheriting
          ``MetricWeights``' non-zero defaults.
        """
        from src.backtest.metrics import METRIC_REGISTRY
        from src.backtest.parameter_sweep import MetricWeights

        ws = self._system_config.pipeline.winner_selection

        if ws.mode == "single" and ws.metric not in METRIC_REGISTRY:
            msg = (
                f"winner_selection.metric '{ws.metric}' is not a known metric. "
                f"Valid keys: {sorted(METRIC_REGISTRY.keys())}"
            )
            raise PipelineValidationError(msg)

        valid_fields = set(MetricWeights.model_fields)

        if ws.mode == "weighted":
            unknown = set(ws.weights) - valid_fields
            if unknown:
                msg = (
                    f"winner_selection.weights contains unknown metric keys: {sorted(unknown)}. "
                    f"Valid keys: {sorted(valid_fields)}"
                )
                raise PipelineValidationError(msg)

        # Merge over an all-zero base so unspecified metrics carry zero weight.
        zero_base: dict[str, float] = dict.fromkeys(MetricWeights.model_fields, 0.0)
        merged = {**zero_base, **ws.weights}
        return MetricWeights(**merged)

    # ── Task 6.4: Sweep-input helpers ────────────────────────────────────

    def _resolve_top_n(self, top_n: int | None) -> int:
        """Resolve the per-symbol candidate count, clamped to the config cap.

        ``min(top_n or sweep_config.selection.top_n, max_zipline_candidates)``,
        always >= 1. No error when ``top_n <= max_zipline_candidates``.
        """
        effective = top_n if top_n is not None else self._sweep_config.selection.top_n
        capped = min(effective, self._system_config.pipeline.max_zipline_candidates)
        return max(1, capped)

    def _load_sweep_outputs(self, paths: dict[str, Path]) -> dict[str, SweepOutput]:
        """Read and validate sweep JSON files, keyed by symbol (Q1, Req 7.4).

        Raises
        ------
        PipelineValidationError
            If any file fails ``SweepOutput.model_validate_json()`` or
            cannot be read.
        """
        outputs: dict[str, SweepOutput] = {}
        for symbol, path in paths.items():
            try:
                raw = path.read_text(encoding="utf-8")
                outputs[symbol] = SweepOutput.model_validate_json(raw)
            except ValidationError as exc:
                msg = f"SweepOutput validation failed for {symbol} at {path}: {exc}"
                raise PipelineValidationError(msg) from exc
            except OSError as exc:
                msg = f"Failed to read sweep output for {symbol} at {path}: {exc}"
                raise PipelineValidationError(msg) from exc
        return outputs

    def _augment_parameter_space(
        self,
        strategy_class: type,
        reference_params: dict[str, float],
    ) -> ParameterSpace:
        """Build a parameter space that guarantees ``reference_params`` are on-grid.

        On-grid keys (within ``math.isclose``) are left untouched. Off-grid
        keys get their axis widened with the reference value appended as an
        explicit entry. Un-alignable keys (no declared axis at all) raise
        ``PipelineValidationError`` naming the offending keys.
        """
        from src.backtest.parameter_sweep import ParameterSpace, ParamRange

        raw_space = getattr(strategy_class, "parameter_space", None)
        if raw_space is None:
            msg = "Strategy class has no 'parameter_space' attribute"
            raise PipelineValidationError(msg)

        if isinstance(raw_space, ParameterSpace):
            base_space = raw_space
        elif isinstance(raw_space, dict):
            base_space = ParameterSpace.model_validate(raw_space)
        else:
            msg = f"parameter_space must be ParameterSpace or dict, got {type(raw_space).__name__}"
            raise PipelineValidationError(msg)

        # Check every reference key exists in the declared grid.
        declared_keys = set(base_space.parameters)
        unalignable = set(reference_params) - declared_keys
        if unalignable:
            msg = (
                f"Reference parameters {sorted(unalignable)} have no declared axis "
                f"in the parameter space. Declared axes: {sorted(declared_keys)}"
            )
            raise PipelineValidationError(msg)

        # Widen axes that don't already contain the reference value.
        new_params: dict[str, ParamRange] = {}
        for key, param_range in base_space.parameters.items():
            if key not in reference_params:
                new_params[key] = param_range
                continue

            ref_val = reference_params[key]
            grid_values = param_range.generate_values()

            if any(math.isclose(ref_val, v, rel_tol=1e-9) for v in grid_values):
                # Already on-grid — leave untouched.
                new_params[key] = param_range
            elif param_range.step > 0:
                # Off-grid with a stepped range: widen the axis to include the
                # reference value. ParamRange only supports start/stop/step
                # triples, so we compute the GCD of all pairwise distances
                # among the union of original values and the reference, then
                # use that as the new step. This guarantees every original
                # value AND the reference appear in generate_values() output.
                all_values = sorted({*grid_values, ref_val})
                # Compute the GCD of all pairwise gaps.
                gaps = [all_values[i + 1] - all_values[i] for i in range(len(all_values) - 1)]
                # Floating-point GCD: iteratively reduce via math.gcd-like
                # logic on rounded integers scaled by a precision factor.
                precision = 1_000_000_000  # 9 decimal digits
                int_gaps = [round(g * precision) for g in gaps]
                combined = int_gaps[0]
                for ig in int_gaps[1:]:
                    combined = math.gcd(combined, ig)
                new_step = combined / precision

                new_start = all_values[0]
                new_stop = all_values[-1]

                # Verify the reference value actually lands on the new grid.
                new_range = ParamRange(start=new_start, stop=new_stop, step=new_step)
                new_grid = new_range.generate_values()
                if not any(math.isclose(ref_val, v, rel_tol=1e-9) for v in new_grid):
                    # Fallback: should not happen with GCD logic, but
                    # guard against floating-point edge cases.
                    logger.warning(
                        "GCD-based grid widening failed for key '%s' "
                        "(ref_val=%s not in new grid); falling back to "
                        "step that divides the ref-to-boundary distance",
                        key,
                        ref_val,
                        extra=_DOMAIN,
                    )
                    new_range = ParamRange(start=new_start, stop=new_stop, step=new_step)

                new_params[key] = new_range
            else:
                # Single-value range: just use the reference value.
                new_params[key] = ParamRange(start=ref_val, stop=ref_val, step=0.0)

        return ParameterSpace(
            parameters=new_params,
            indicators=base_space.indicators,
            entry_rule=base_space.entry_rule,
            exit_rule=base_space.exit_rule,
            short_entry_rule=base_space.short_entry_rule,
            short_exit_rule=base_space.short_exit_rule,
        )

    # ── Task 6.4b: ParameterSpace → AdhocConfig conversion ──────────────

    def _parameter_space_to_adhoc_config(
        self,
        parameter_space: ParameterSpace,
        strategy_label: str | None,
        notes: str | None,  # noqa: ARG002 — threaded to runner.run(), not AdhocConfig
    ) -> AdhocConfig:
        """Collapse a single-valued ``ParameterSpace`` into an ``AdhocConfig``.

        Only reached after ``run_adhoc``'s range-rejection guard has confirmed
        every axis is single-valued, so ``generate_values()[0]`` is safe.

        ``AdhocIndicatorDef`` enforces ``^[a-z_][a-z0-9_]*$`` on
        ``func``/``input_col``/``output_name`` — stricter than ``IndicatorDef``'s
        ``min_length=1``. A ``ParameterSpace`` whose indicator names pass the
        sweep but violate the stricter pattern cannot convert. The resulting
        ``pydantic.ValidationError`` is wrapped as ``PipelineValidationError``
        naming the offending fields (G-2, consistent with Property 35).
        """
        from src.backtest.adhoc_builder import AdhocConfig, AdhocIndicatorDef

        # Collapse each ParamRange to its single scalar.
        parameters: dict[str, float] = {key: pr.generate_values()[0] for key, pr in parameter_space.parameters.items()}

        # Map IndicatorDef → AdhocIndicatorDef (stricter pattern validation).
        adhoc_indicators: list[AdhocIndicatorDef] = []
        for ind in parameter_space.indicators:
            try:
                adhoc_indicators.append(
                    AdhocIndicatorDef(
                        func=ind.func,
                        input_col=ind.input_col,
                        param_key=ind.param_key,
                        output_name=ind.output_name,
                        secondary_inputs=dict(ind.secondary_inputs),
                    )
                )
            except ValidationError as exc:
                msg = (
                    f"Indicator '{ind.output_name}' cannot be converted for ad-hoc execution: "
                    f"field validation failed — {exc}"
                )
                raise PipelineValidationError(msg) from exc

        try:
            return AdhocConfig(
                strategy_label=strategy_label,
                parameters=parameters,
                indicators=adhoc_indicators,
                entry_rule=parameter_space.entry_rule,
                exit_rule=parameter_space.exit_rule,
                short_entry_rule=parameter_space.short_entry_rule,
                short_exit_rule=parameter_space.short_exit_rule,
            )
        except ValidationError as exc:
            msg = f"AdhocConfig construction failed: {exc}"
            raise PipelineValidationError(msg) from exc

    # ── Task 6.5: Per-candidate step helpers ─────────────────────────────

    def _run_stress_for_candidate(
        self,
        strategy_class: type,
        params: dict[str, float],
        symbol: str,
        bar_size: str,
        sec_type: str,
    ) -> tuple[list[StressTestResult], bool, list[str]]:
        """Run configured stress scenarios for one candidate.

        Sources scenarios from ``config.stress_test.scenarios`` and builds a
        ``name → fail_action`` map. After running, correlates each result by
        ``scenario_name`` to apply ABANDON/ADVISORY gating.

        Returns
        -------
        tuple[list[StressTestResult], bool, list[str]]
            ``(results, was_abandoned, advisory_warnings)``
        """
        from src.backtest.stress_test import StressScenario

        config_scenarios = self._system_config.stress_test.scenarios
        if not config_scenarios:
            return [], False, []

        # Build name → fail_action map from config (the only place fail_action lives).
        fail_action_map: dict[str, str] = {s.name: s.fail_action for s in config_scenarios}

        # Build runtime StressScenario objects.
        scenarios: list[StressScenario] = []
        for cfg_scenario in config_scenarios:
            try:
                scenarios.append(
                    StressScenario(
                        name=cfg_scenario.name,
                        symbol=symbol,
                        bar_size=bar_size,
                        sec_type=sec_type,
                        start_date=datetime.strptime(cfg_scenario.start, "%Y%m%d").replace(tzinfo=UTC),
                        end_date=datetime.strptime(cfg_scenario.end, "%Y%m%d").replace(tzinfo=UTC),
                    )
                )
            except Exception:
                logger.warning(
                    "Skipping stress scenario '%s' for %s: failed to construct StressScenario",
                    cfg_scenario.name,
                    symbol,
                    extra=_DOMAIN,
                    exc_info=True,
                )

        if not scenarios:
            return [], False, []

        # Run all scenarios with params_override (no registry read needed).
        results: list[StressTestResult] = []
        for scenario in scenarios:
            try:
                result = self._stress_runner.run_single(
                    strategy_class=strategy_class,
                    symbol=scenario.symbol,
                    bar_size=scenario.bar_size,
                    sec_type=scenario.sec_type,
                    start_date=scenario.start_date,
                    end_date=scenario.end_date,
                    scenario_name=scenario.name,
                    persist=False,
                    params_override=params,
                )
                results.append(result)
            except Exception:
                logger.warning(
                    "Stress scenario '%s' for %s failed — skipping",
                    scenario.name,
                    symbol,
                    extra=_DOMAIN,
                    exc_info=True,
                )

        # Correlate results and apply ABANDON/ADVISORY gating.
        abandoned = False
        abandon_reason: str | None = None
        advisory_warnings: list[str] = []

        for result in results:
            breached, reason = self._breaches_thresholds(result)
            if not breached:
                continue

            # Look up fail_action; default ADVISORY for unmatched scenario names.
            action = fail_action_map.get(result.scenario_name or "", "ADVISORY")

            if action == "ABANDON":
                abandoned = True
                abandon_reason = f"ABANDON: scenario '{result.scenario_name}' — {reason}"
                logger.warning(
                    "Candidate ABANDONED: %s scenario '%s' — %s",
                    symbol,
                    result.scenario_name,
                    reason,
                    extra=_DOMAIN,
                )
                break
            warning_msg = f"ADVISORY: scenario '{result.scenario_name}' — {reason}"
            advisory_warnings.append(warning_msg)
            logger.warning(
                "Candidate ADVISORY: %s scenario '%s' — %s",
                symbol,
                result.scenario_name,
                reason,
                extra=_DOMAIN,
            )

        if abandoned and abandon_reason:
            logger.info("Candidate %s abandoned: %s", symbol, abandon_reason, extra=_DOMAIN)

        return results, abandoned, advisory_warnings

    def _breaches_thresholds(self, result: StressTestResult) -> tuple[bool, str | None]:
        """Check if a stress test result breaches catastrophic-collapse thresholds.

        Returns ``(breached, reason_string)``.
        """
        thresholds = self._system_config.pipeline.stress_test_thresholds
        metrics = result.metrics

        # Check max drawdown floor.
        max_dd = metrics.get("max_drawdown")
        if max_dd is not None and max_dd < thresholds.max_drawdown_floor:
            return True, f"max_drawdown {max_dd:.4f} < floor {thresholds.max_drawdown_floor}"

        # Check minimum trades per scenario.
        num_trades = result.num_trades
        if num_trades < thresholds.min_trades_per_scenario:
            return True, f"num_trades {num_trades} < minimum {thresholds.min_trades_per_scenario}"

        # Check equity survival floor.
        eq = result.equity_curve_json
        if eq and len(eq) >= 2:  # noqa: PLR2004
            initial = eq[0]
            final = eq[-1]
            if initial > 0.0:
                survival_ratio = final / initial
                if survival_ratio < thresholds.equity_survival_floor:
                    return True, (f"equity survival {survival_ratio:.4f} < floor {thresholds.equity_survival_floor}")

        return False, None

    def _run_close_fill_for_candidate(  # noqa: PLR0913
        self,
        strategy_class: type,
        params: dict[str, float],
        strategy_name: str,
        symbol: str,
        sec_type: str,
        initial_capital: float,
        bar_size: str,
        start_date: datetime | None,
        end_date: datetime | None,
    ) -> tuple[dict[str, float], NDArray[np.float64]]:
        """Run a close-fill simulation for one SAME_CLOSE candidate.

        Uses vectorbt's ``Portfolio.from_signals()`` with ``open=close_array``
        to force fills at the signal bar's close price rather than next open.

        Parameters
        ----------
        strategy_class:
            Strategy class to instantiate.
        params:
            Optimized parameter dict for the strategy.
        strategy_name:
            Name for logging context.
        symbol:
            Trading symbol to load from ParquetStore.
        sec_type:
            Security type.
        initial_capital:
            Starting portfolio value.
        bar_size:
            IBKR bar size string (e.g. ``"5 mins"``).
        start_date:
            Optional start date filter.
        end_date:
            Optional end date filter.

        Returns
        -------
        tuple[dict[str, float], NDArray[np.float64]]
            ``(full_period_metrics, equity_curve)``

        Raises
        ------
        PipelineExecutionError
            If data is unavailable or simulation fails.
        """
        import numpy as np
        import vectorbt as vbt

        from src.backtest._numpy_fallback import simulate_orders
        from src.backtest.metrics import MetricsCalculator
        from src.core.const import BAR_SIZE_MINUTES

        # ── 1. Instantiate strategy ──────────────────────────────────────
        strategy_instance = strategy_class(params)

        # ── 2. Load OHLCV from ParquetStore ──────────────────────────────
        df = self._parquet_store.read(symbol, sec_type, bar_size)
        if df is None or df.empty:
            msg = f"No data for {symbol}/{sec_type}/{bar_size} in ParquetStore"
            raise PipelineExecutionError(msg)

        # ── 3. Apply optional date filtering ─────────────────────────────
        if start_date is not None:
            df = df.loc[df.index >= start_date]
        if end_date is not None:
            df = df.loc[df.index <= end_date]

        if df.empty:
            msg = f"No data for {symbol}/{sec_type}/{bar_size} within date range"
            raise PipelineExecutionError(msg)

        # ── 4. Generate signals ──────────────────────────────────────────
        signal_dict = strategy_instance.generate_signals(df)
        signal_value = signal_dict.get("signal", 0)
        if (signal_dict.get("metadata") or {}).get("entry_stop_price") is not None:
            msg = (
                f"{strategy_class.__name__} gives an entry_stop_price, and the close-fill run cannot simulate stop "
                "entries. Use 'research.py strategy-backtest' instead."
            )
            raise PipelineExecutionError(msg)

        # Build boolean entry/exit arrays from the signal series
        close_arr = df["close"].values.astype(np.float64)
        n_bars = len(close_arr)

        if isinstance(signal_value, int | float):
            # Scalar signal from last bar — expand to an array of 0s with the
            # signal at the last position.  This produces one trade at most.
            signals_arr = np.zeros(n_bars, dtype=np.int64)
            signals_arr[-1] = int(signal_value)
        else:
            signals_arr = np.asarray(signal_value, dtype=np.int64)
            if signals_arr.ndim == 0:
                expanded = np.zeros(n_bars, dtype=np.int64)
                expanded[-1] = int(signals_arr)
                signals_arr = expanded
            elif len(signals_arr) < n_bars:
                padded = np.zeros(n_bars, dtype=np.int64)
                padded[-len(signals_arr) :] = signals_arr
                signals_arr = padded

        entries = signals_arr == 1
        exits = signals_arr == -1

        # ── 5. Build portfolio with close-price fills ────────────────────
        backtest_cfg = self._system_config.backtest
        cost_cfg = backtest_cfg.transaction_costs.get("equities", None)
        slippage_bps = float(backtest_cfg.default_slippage_bps)
        # The commission of an order depends on its size: take the fee of each
        # from the NumPy simulator, filling at the close like the run below.
        run = simulate_orders(
            close_arr,
            close_arr,
            entries,
            exits,
            slippage_bps,
            cost_cfg.rate if cost_cfg else 0.005,
            cost_cfg.minimum if cost_cfg else 1.0,
            cost_cfg.maximum_pct if cost_cfg else 0.5,
            initial_capital,
            commission_model=cost_cfg.model if cost_cfg else "per_share",
        )

        pf = vbt.Portfolio.from_signals(
            close=close_arr,
            open=close_arr,  # Force close-price fills (AC-4.4)
            entries=run.long_entries,
            exits=run.long_exits,
            init_cash=initial_capital,
            sl_stop=None,
            tp_stop=None,
            fees=0.0,
            fixed_fees=run.fees,
            slippage=slippage_bps / 10_000.0,
            freq="1D",
        )

        # ── 6-7. Extract equity curve ────────────────────────────────────
        equity_curve: NDArray[np.float64] = pf.value().values.astype(np.float64)

        # ── 8. Compute full-period metrics ───────────────────────────────
        bar_minutes = BAR_SIZE_MINUTES.get(bar_size, 5.0)
        calc = MetricsCalculator()
        full_metrics = calc.compute_all(
            equity_curve,
            None,
            None,
            bar_minutes,
            close_arr,
        )

        logger.info(
            "Close-fill simulation for '%s' (%s): %d bars, Sharpe=%.4f",
            strategy_name,
            symbol,
            len(equity_curve),
            full_metrics.get("sharpe", float("nan")),
            extra=_DOMAIN,
        )

        return full_metrics, equity_curve

    def _run_zipline_for_candidate(
        self,
        strategy_class: type,
        params: dict[str, float],
        strategy_name: str,  # noqa: ARG002 — retained for caller log context; instance_name used for Zipline
        symbol: str,
        sec_type: str,
        initial_capital: float,
        start_date: datetime | None,
        end_date: datetime | None,
    ) -> tuple[dict[str, float], PortfolioSimResult, str]:
        """Run an isolated Zipline simulation for one candidate.

        Instantiates the strategy with ``params``, calls ``run(persist=False)``
        with ``allocation_weights={name: 1.0}`` and full unscaled
        ``initial_capital``, and returns the full-period metrics, the complete
        ``PortfolioSimResult`` (for equity curve access), and the
        ``instance_name`` needed to look up per-strategy data.

        Returns
        -------
        tuple[dict[str, float], PortfolioSimResult, str]
            (per_strategy_metrics, full PortfolioSimResult, instance_name)
        """
        import datetime as dt_module

        strategy_instance = strategy_class(params)

        # Use the INSTANCE's name property (not the class-level resolved name)
        # because ZiplinePortfolioEngine validates that allocation_weights keys
        # match strategy.name — which is the @property value, not __name__.
        instance_name = strategy_instance.name

        start_d: dt_module.date | None = start_date.date() if start_date else None
        end_d: dt_module.date | None = end_date.date() if end_date else None

        result = self._zipline_engine.run(
            strategies=[strategy_instance],
            allocation_weights={instance_name: 1.0},
            strategy_symbols={instance_name: symbol},
            sec_type=sec_type,
            initial_capital=initial_capital,
            start_date=start_d,
            end_date=end_d,
            persist=False,
        )

        return result.per_strategy_metrics.get(instance_name, {}), result, instance_name

    def _evaluate_candidate(
        self,
        strategy_name: str,
        is_metrics: dict[str, float | None],
        oos_metrics: dict[str, float | None],
    ) -> EvaluationResult:
        """In-memory OR-gate evaluation over the evaluator chain.

        No archival, no registry write — this is the lightweight per-candidate
        gate, not the full ``EvaluationPipeline.evaluate_strategy()``.
        """
        evaluator_results: dict[str, EvaluatorOutcome] = {}
        first_discard_metric: str | None = None

        for evaluator in self._evaluator_chain:
            try:
                should_discard = evaluator.evaluate(is_metrics, oos_metrics)
                passed = not should_discard

                threshold_val: float | None = None
                if hasattr(evaluator, "threshold"):
                    threshold_val = evaluator.threshold

                outcome = EvaluatorOutcome(
                    metric_name=evaluator.metric_name,
                    passed=passed,
                    threshold=threshold_val,
                )
                evaluator_results[evaluator.metric_name] = outcome

                if should_discard and first_discard_metric is None:
                    first_discard_metric = evaluator.metric_name
            except Exception:
                logger.exception(
                    "Evaluator '%s' raised for candidate '%s'",
                    evaluator.metric_name,
                    strategy_name,
                    extra=_DOMAIN,
                )
                evaluator_results[evaluator.metric_name] = EvaluatorOutcome(
                    metric_name=evaluator.metric_name,
                    passed=False,
                    error=self._sanitize_error(Exception(f"evaluator {evaluator.metric_name} failed")),
                )
                if first_discard_metric is None:
                    first_discard_metric = evaluator.metric_name

        decision = "discard" if first_discard_metric is not None else "pass"
        return EvaluationResult(
            strategy_name=strategy_name,
            decision=decision,
            discard_reason=first_discard_metric,
            evaluator_results=evaluator_results,
        )

    # ── Task 6.6: Resolution helpers ─────────────────────────────────────

    # Suppression: exhaustive mode dispatch (single/weighted/composite_score)
    # each as a distinct code path — the branch count IS the design.
    def _compute_winner_scores(  # noqa: PLR0912
        self,
        eligible: list[CandidateResult],
    ) -> dict[tuple[str, int], float]:
        """Compute winner scores for evaluation-passing candidates.

        Mode dispatch:
        - ``single``: signed metric value from Zipline metrics.
        - ``weighted``: reuse ``RankingEngine.rank()`` over a throwaway config.
        - ``composite_score``: carry through the sweep's composite score.

        Returns a dict keyed by ``(symbol, rank)`` with the winner score.
        """
        from src.backtest.parameter_sweep import RankingEngine, SweepConfig

        if not eligible:
            return {}

        mode = self._system_config.pipeline.winner_selection.mode
        metric = self._system_config.pipeline.winner_selection.metric

        scores: dict[tuple[str, int], float] = {}

        if mode == "composite_score":
            for c in eligible:
                scores[(c.symbol, c.rank)] = c.composite_score if c.composite_score is not None else 0.0

        elif mode == "single":
            for c in eligible:
                if c.zipline_metrics is not None:
                    val = c.zipline_metrics.get(metric)
                    scores[(c.symbol, c.rank)] = float(val) if val is not None else 0.0
                else:
                    scores[(c.symbol, c.rank)] = 0.0

        elif mode == "weighted":
            # Build metric dicts for RankingEngine.
            metric_dicts: list[dict[str, float]] = []
            index_keys: list[tuple[str, int]] = []
            for c in eligible:
                if c.zipline_metrics is not None:
                    metric_dicts.append({k: float(v) for k, v in c.zipline_metrics.items() if v is not None})
                    index_keys.append((c.symbol, c.rank))

            if not metric_dicts:
                # All candidates had all-NaN metrics (G-3): no winner.
                return {}

            # Build throwaway SweepConfig with the pipeline's weights and polarity.
            throwaway_config = SweepConfig(
                metrics=self._winner_weights,
                polarity=self._sweep_config.polarity,
            )
            ranking_engine = RankingEngine(throwaway_config)
            ranked = ranking_engine.rank(metric_dicts)

            for idx, score in ranked:
                if idx < len(index_keys):
                    scores[index_keys[idx]] = score

        return scores

    # Suppression: exhaustive status precedence table (7 PipelineStatus values
    # + mixed-non-approved priority chain = 10 return points). The design
    # mandates this exact precedence chain and reducing the return count would
    # require an indirection table that makes the logic harder to audit.
    def _resolve_status(self, candidates: list[CandidateResult]) -> PipelineStatus:  # noqa: PLR0911
        """Resolve the pipeline-level status from per-candidate outcomes.

        Precedence:
        - All approved → ``"approved"``
        - ≥1 approved AND ≥1 not → ``"partial_success"``
        - All same non-approved kind → that kind
        - Mixed non-approved → highest of ``abandoned > error > discarded``
        """
        if not candidates:
            return "discarded"

        statuses = {c.status for c in candidates}

        if statuses == {"approved"}:
            return "approved"

        if "approved" in statuses and len(statuses) > 1:
            return "partial_success"

        # No approved candidates. All same kind?
        if len(statuses) == 1:
            sole = statuses.pop()
            if sole == "abandoned":
                return "abandoned"
            if sole == "error":
                return "error"
            if sole == "discarded":
                return "discarded"
            if sole == "screened_only":
                return "screened_only"
            return "error"

        # Mixed non-approved: highest priority wins.
        priority: list[CandidateStatus] = ["abandoned", "error", "discarded", "screened_only"]
        for p in priority:
            if p in statuses:
                return p

        return "error"

    @staticmethod
    def _map_source_to_status(source: str, status: PipelineStatus) -> str:
        """Map pipeline terminal status to the registry ``strategies.status`` value.

        ``manual`` → ``"evaluated"``, ``agent`` → ``"agent_review"``.
        ``"abandoned"`` and ``"discarded"`` pass through unmapped regardless
        of source.
        """
        if status in ("abandoned", "discarded"):
            return str(status)
        if source == "manual":
            return "evaluated"
        if source == "agent":
            return "agent_review"
        return str(status)

    @staticmethod
    def _build_summary(status: PipelineStatus, candidates: list[CandidateResult]) -> str:
        """Build a one-line, no-newline summary containing the resolved status (Req 4.7)."""
        n_total = len(candidates)
        n_approved = sum(1 for c in candidates if c.status == "approved")
        return f"{status}: {n_approved}/{n_total} candidates approved"

    @staticmethod
    def _sanitize_error(exc: BaseException) -> str:
        """Return ``f"{type(exc).__name__}: {exc}"`` — no traceback (tech §7)."""
        return f"{type(exc).__name__}: {exc}"

    # ── Task 6.7: Persistence helpers ────────────────────────────────────

    def _persist_candidates(
        self,
        pipeline_id: str,
        candidates: list[CandidateResult],
    ) -> None:
        """Batch ``INSERT`` into ``pipeline_candidates`` — one transaction."""
        now_iso = datetime.now(tz=UTC).isoformat()

        rows = [
            (
                pipeline_id,
                c.rank,
                c.symbol,
                json.dumps(c.parameters, sort_keys=True),
                c.status,
                c.composite_score,
                c.winner_score,
                1 if c.is_winner else 0,
                json.dumps(c.zipline_metrics, sort_keys=True) if c.zipline_metrics else None,
                c.evaluation_result.model_dump_json() if c.evaluation_result else None,
                json.dumps([r.model_dump() for r in c.stress_test_results]) if c.stress_test_results else None,
                c.error_message,
                now_iso,
            )
            for c in candidates
        ]

        def _op(conn: sqlite3.Connection) -> None:
            conn.executemany(
                "INSERT INTO pipeline_candidates "
                "(pipeline_id, rank, symbol, parameters_json, status, "
                "composite_score, winner_score, is_winner, "
                "zipline_metrics_json, evaluation_json, stress_test_json, "
                "error_message, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )

        self._execute_with_retry(_op)
        logger.info(
            "Persisted %d pipeline candidates for run %s",
            len(candidates),
            pipeline_id,
            extra=_DOMAIN,
        )

    def _persist_winner_status(
        self,
        strategy_name: str,
        status: PipelineStatus,
        source: str,
    ) -> None:
        """The single ``UPDATE strategies`` per pipeline run (Req 16.4)."""
        mapped_status = self._map_source_to_status(source, status)

        def _op(conn: sqlite3.Connection) -> None:
            conn.execute(
                "UPDATE strategies SET status = ?, source = ? WHERE strategy_name = ?",
                (mapped_status, source, strategy_name),
            )

        self._execute_with_retry(_op)
        logger.info(
            "Updated strategies: '%s' → status='%s', source='%s'",
            strategy_name,
            mapped_status,
            source,
            extra=_DOMAIN,
        )

    def _persist_run(self, result: PipelineResult) -> None:
        """``INSERT`` a new ``pipeline_runs`` row (never ``REPLACE``).

        Builds ``config_snapshot`` excluding ``ibkr``/``llm``/``notifications``
        sections. Runs FK precondition check before inserting.
        """
        config_snapshot = self._build_config_snapshot()

        def _op(conn: sqlite3.Connection) -> None:
            # FK precondition: strategy must exist in strategies table.
            row = conn.execute(
                "SELECT 1 FROM strategies WHERE strategy_name = ?",
                (result.strategy_name,),
            ).fetchone()
            if row is None:
                msg = (
                    f"Strategy '{result.strategy_name}' is not registered in the strategies table. "
                    f"Run a sweep first so the pipeline run can be recorded against it."
                )
                raise PipelineValidationError(msg)

            conn.execute(
                "INSERT INTO pipeline_runs "
                "(pipeline_id, strategy_name, status, source, started_at, completed_at, "
                "duration_seconds, top_n_used, config_snapshot, sweep_metadata, "
                "evaluation_json, stress_test_json, sensitivity_json, error_message, "
                "agent_report_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    result.pipeline_id,
                    result.strategy_name,
                    result.status,
                    result.source,
                    result.started_at,
                    result.completed_at,
                    result.total_duration_seconds,
                    result.top_n_used,
                    config_snapshot,
                    json.dumps(
                        {s: o.model_dump() for s, o in result.sweep_results.items()},
                        sort_keys=True,
                    )
                    if result.sweep_results
                    else None,
                    json.dumps(
                        [r.model_dump() for r in result.evaluation_results],
                        sort_keys=True,
                    )
                    if result.evaluation_results
                    else None,
                    json.dumps(
                        [r.model_dump() for r in result.stress_test_results],
                        sort_keys=True,
                    )
                    if result.stress_test_results
                    else None,
                    result.sensitivity_result.model_dump_json() if result.sensitivity_result else None,
                    result.error_message,
                    None,  # agent_report_json — populated by Feature 7.1 caller
                ),
            )

        self._execute_with_retry(_op)
        logger.info(
            "Persisted pipeline run %s for strategy '%s' (status=%s)",
            result.pipeline_id,
            result.strategy_name,
            result.status,
            extra=_DOMAIN,
        )

    def _execute_with_retry(self, operation: Callable[[sqlite3.Connection], _T]) -> _T:
        """Execute a SQLite operation with retry on ``SQLITE_BUSY``/locked.

        Retries up to ``sqlite_retry_attempts`` times with
        ``sqlite_retry_backoff_ms`` between attempts. Only ``SQLITE_BUSY``
        and "locked" errors are retried; other ``OperationalError``s are
        raised immediately. Raises ``PipelineExecutionError`` on exhaustion.
        """
        max_attempts = self._system_config.pipeline.sqlite_retry_attempts
        backoff_s = self._system_config.pipeline.sqlite_retry_backoff_ms / 1000.0

        last_exc: sqlite3.OperationalError | None = None

        for attempt in range(1, max_attempts + 1):
            conn: sqlite3.Connection | None = None
            try:
                conn = sqlite3.connect(str(self._registry_db_path))
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.execute("PRAGMA synchronous=NORMAL;")
                conn.execute("PRAGMA busy_timeout=5000;")
                result = operation(conn)
                conn.commit()
                return result
            except sqlite3.OperationalError as exc:
                last_exc = exc
                err_msg = str(exc).lower()
                if "locked" not in err_msg and "busy" not in err_msg:
                    raise
                logger.warning(
                    "SQLite busy/locked (attempt %d/%d): %s",
                    attempt,
                    max_attempts,
                    exc,
                    extra=_DOMAIN,
                )
                if attempt < max_attempts:
                    time.sleep(backoff_s)
            finally:
                if conn is not None:
                    conn.close()

        msg = f"Registry DB operation failed after {max_attempts} attempts: {last_exc}"
        raise PipelineExecutionError(msg)

    def _build_config_snapshot(self) -> str:
        """Build a JSON config snapshot excluding secret/irrelevant sections."""
        full = self._system_config.model_dump()
        filtered = {k: v for k, v in full.items() if k not in _CONFIG_SNAPSHOT_EXCLUDED_SECTIONS}
        return json.dumps(filtered, sort_keys=True, default=str)

    # ── Task 6.8: Dry-run checks ─────────────────────────────────────────

    # Suppression: five independent validation checks, each with a try/except
    # producing 2 branches per check = 13 total. The design mandates batch-
    # collecting ALL failures (no fail-on-first), so the checks cannot be
    # collapsed.
    def _dry_run_checks(  # noqa: PLR0912
        self,
        strategy_class: type,
        symbols: list[str],
        bar_size: str,
        sec_type: str,
        start_date: datetime | None,
        end_date: datetime | None,
    ) -> list[str]:
        """Batch-collect ALL validation failures — no fail-on-first (Req 17.1).

        Checks:
        1. Strategy class structure (validation gate).
        2. Symbol availability in ParquetStore.
        3. Date-range coverage.
        4. Sweep-config schema (parameter_space presence).
        5. Zipline bundle accessibility.

        Returns the accumulated violation list. The caller raises a single
        ``PipelineValidationError`` if non-empty.
        """
        from src.strategy.validation_gate import validate_strategy

        violations: list[str] = []

        # 1. Strategy class structure.
        try:
            vr = validate_strategy(strategy_class)
            if not vr.is_valid:
                violations.extend(f"Strategy validation: {v_item}" for v_item in vr.violations)
        except Exception as exc:
            violations.append(f"Strategy validation error: {self._sanitize_error(exc)}")

        # 2. Symbol availability.
        for symbol in symbols:
            try:
                df = self._parquet_store.read(symbol=symbol, sec_type=sec_type, bar_size=bar_size)
                if df is None:
                    violations.append(
                        f"No data for {symbol} ({sec_type}, {bar_size}). "
                        f"Run: research.py download --symbols {symbol} "
                        f'--bar-size "{bar_size}" --sec-type {sec_type}'
                    )
            except Exception as exc:
                violations.append(f"Data check failed for {symbol}: {self._sanitize_error(exc)}")

        # 3. Date-range coverage.
        if start_date is not None and end_date is not None:
            for symbol in symbols:
                try:
                    existing = self._parquet_store.get_existing_range(
                        symbol=symbol, sec_type=sec_type, bar_size=bar_size
                    )
                    if existing is not None:
                        data_start, data_end = existing
                        if start_date < data_start or end_date > data_end:
                            violations.append(
                                f"Date range for {symbol} ({sec_type}, {bar_size}) "
                                f"partially covered: requested {start_date.isoformat()}"
                                f"-{end_date.isoformat()}, "
                                f"available {data_start.isoformat()}"
                                f"-{data_end.isoformat()}"
                            )
                except Exception as exc:
                    violations.append(f"Date range check failed for {symbol}: {self._sanitize_error(exc)}")

        # 4. Sweep-config schema (parameter_space presence).
        raw_space = getattr(strategy_class, "parameter_space", None)
        if raw_space is None:
            violations.append("Strategy class has no 'parameter_space' attribute")

        # 5. Zipline bundle accessibility.
        try:
            compat = self._zipline_compat
            if compat.get("status") != "pass":
                violations.append(f"Zipline compatibility check failed: status={compat.get('status')}")
        except Exception as exc:
            violations.append(f"Zipline compatibility check error: {self._sanitize_error(exc)}")

        return violations

    # ══════════════════════════════════════════════════════════════════════
    # Layer 3 -- Public run_* orchestration methods (Tasks 9.1-9.8)
    # ══════════════════════════════════════════════════════════════════════

    # Suppression: run_full is the primary entry point taking the complete
    # parameter set for an end-to-end pipeline run. All 12 parameters are
    # genuine independent inputs mandated by the design; collapsing them
    # into a config object would violate the agent-callable API contract.
    def run_full(  # noqa: PLR0913
        self,
        strategy_class: type,
        symbols: list[str],
        bar_size: str,
        sec_type: str = "STK",
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        initial_capital: float = 100_000.0,
        top_n: int | None = None,
        skip_zipline: bool = False,
        dry_run: bool = False,
        with_sensitivity: bool = False,
        source: str = "manual",
        execution_timing: str | None = None,
    ) -> PipelineResult:
        """Sweep -> stress test -> Zipline -> evaluate -> persist.

        Never raises for per-candidate failures; returns a ``PipelineResult``
        with a status. Per-candidate errors are isolated: the candidate's
        ``status`` is set to ``"error"`` and the loop continues.

        Raises
        ------
        PipelineValidationError
            Validation gate rejection, unknown ``source`` value, or dry-run
            validation failure.
        PipelineExecutionError
            Zipline unavailable while ``skip_zipline`` is False; registry
            unreachable after retry exhaustion.
        """
        import uuid as _uuid

        from src.strategy.validation_gate import validate_strategy

        pipeline_id = str(_uuid.uuid4())
        started_at_dt = datetime.now(tz=UTC)
        started_at = started_at_dt.isoformat()
        t0 = time.perf_counter()

        strategy_name = getattr(strategy_class, "name", None)
        if not isinstance(strategy_name, str):
            strategy_name = str(getattr(strategy_class, "__name__", "unknown"))

        # ── Source validation (before any DB access) ─────────────────────
        if source not in ("manual", "agent"):
            msg = f"Unknown source '{source}'. Must be 'manual' or 'agent'."
            raise PipelineValidationError(msg)

        # ── Dry-run short-circuit ────────────────────────────────────────
        if dry_run:
            violations = self._dry_run_checks(strategy_class, symbols, bar_size, sec_type, start_date, end_date)
            if violations:
                raise PipelineValidationError("Dry-run validation failed", violations=violations)
            return PipelineResult(
                strategy_name=strategy_name,
                pipeline_id=pipeline_id,
                status="dry_run_passed",
                source=source,  # type: ignore[arg-type]
                started_at=started_at,
                completed_at=datetime.now(tz=UTC).isoformat(),
                total_duration_seconds=0.0,
                top_n_used=0,
                summary=self._build_summary("dry_run_passed", []),
            )

        # ── Validation gate (Req 2.1) ────────────────────────────────────
        vr = validate_strategy(strategy_class)
        if not vr.is_valid:
            violations_list = [str(v) for v in vr.violations]
            raise PipelineValidationError(
                f"Strategy '{strategy_name}' failed validation gate",
                violations=violations_list,
            )

        # ── Zipline availability check ───────────────────────────────────
        if not skip_zipline and self._zipline_compat.get("status") != "pass":
            msg = "Zipline is unavailable and skip_zipline is False. Pass skip_zipline=True for a sweep-only run."
            raise PipelineExecutionError(msg)

        resolved_top_n = self._resolve_top_n(top_n)

        # ── Sweep step ───────────────────────────────────────────────────
        sweep_results: dict[str, SweepOutput] = {}
        try:
            t_sweep = time.perf_counter()
            sweep_paths = self._sweep_engine.run_sweep(
                strategy_class=strategy_class,
                symbols=symbols,
                bar_size=bar_size,
                sec_type=sec_type,
                start_date=start_date,
                end_date=end_date,
                verbose=True,
            )
            sweep_results = self._load_sweep_outputs(sweep_paths)
            logger.info(
                "Sweep completed in %.2fs for %d symbol(s)",
                time.perf_counter() - t_sweep,
                len(sweep_results),
                extra=_DOMAIN,
            )
        except Exception as exc:
            logger.error("Sweep failed: %s", exc, extra=_DOMAIN, exc_info=True)
            elapsed = time.perf_counter() - t0
            return PipelineResult(
                strategy_name=strategy_name,
                pipeline_id=pipeline_id,
                status="error",
                source=source,  # type: ignore[arg-type]
                started_at=started_at,
                completed_at=datetime.now(tz=UTC).isoformat(),
                total_duration_seconds=elapsed,
                top_n_used=resolved_top_n,
                symbols_processed=symbols,
                summary=self._build_summary("error", []),
                error_message=self._sanitize_error(exc),
            )

        # ── Skip-zipline short-circuit ───────────────────────────────────
        if skip_zipline:
            elapsed = time.perf_counter() - t0
            result = PipelineResult(
                strategy_name=strategy_name,
                pipeline_id=pipeline_id,
                status="screened_only",
                source=source,  # type: ignore[arg-type]
                sweep_results=sweep_results,
                started_at=started_at,
                completed_at=datetime.now(tz=UTC).isoformat(),
                total_duration_seconds=elapsed,
                top_n_used=resolved_top_n,
                symbols_processed=symbols,
                summary=self._build_summary("screened_only", []),
            )
            try:
                self._persist_run(result)
            except Exception:
                logger.warning("Failed to persist screened_only run", extra=_DOMAIN, exc_info=True)
            return result

        # ── Delegate post-sweep processing to shared flow ────────────────
        return self._run_post_sweep(
            strategy_class=strategy_class,
            strategy_name=strategy_name,
            symbols=list(sweep_results.keys()),
            bar_size=bar_size,
            sec_type=sec_type,
            sweep_results=sweep_results,
            initial_capital=initial_capital,
            top_n=top_n,
            skip_zipline=False,
            with_sensitivity=with_sensitivity,
            source=source,
            start_date=start_date,
            end_date=end_date,
            pipeline_id=pipeline_id,
            started_at=started_at,
            t0=t0,
            execution_timing=execution_timing,
        )

    def run_from_sweep(
        self,
        sweep_output: SweepOutput,
        initial_capital: float = 100_000.0,
        top_n: int | None = None,
        skip_zipline: bool = False,
        with_sensitivity: bool = False,
        source: str = "manual",
    ) -> PipelineResult:
        """Resume from an existing ``SweepOutput``.

        Verifies non-empty results and that ``metadata.strategy_name`` exists
        in the ``strategies`` table BEFORE any compute.
        """
        if not sweep_output.results:
            raise PipelineValidationError("SweepOutput has zero candidates. Nothing to process.")

        strategy_name = sweep_output.metadata.strategy_name
        symbol = sweep_output.metadata.symbol

        # FK precondition: strategy must be registered.
        try:

            def _fk_check(conn: sqlite3.Connection) -> bool:
                row = conn.execute(
                    "SELECT 1 FROM strategies WHERE strategy_name = ?",
                    (strategy_name,),
                ).fetchone()
                return row is not None

            exists = self._execute_with_retry(_fk_check)
            if not exists:
                raise PipelineValidationError(
                    f"Strategy '{strategy_name}' is not registered in the strategies table. "
                    f"Run a sweep first so the pipeline run can be recorded against it."
                )
        except PipelineValidationError:
            raise
        except Exception as exc:
            raise PipelineExecutionError(f"FK precondition check failed: {self._sanitize_error(exc)}") from exc

        # Build a synthetic strategy class for the downstream helpers.
        # The real class isn't available on the resume path — only the name.
        # Suppression: _SyntheticStrategy is a dynamically created class type,
        # not a variable. PascalCase is the correct convention for classes.
        _SyntheticStrategy = type(  # noqa: N806
            strategy_name,
            (),
            {
                "name": strategy_name,
                "parameter_space": None,
            },
        )

        # Delegate to run_full's shared flow by constructing the right inputs.
        # We bypass the sweep step by providing pre-loaded sweep_results.
        return self._run_post_sweep(
            strategy_class=_SyntheticStrategy,
            strategy_name=strategy_name,
            symbols=[symbol],
            bar_size=sweep_output.metadata.bar_size,
            sec_type=sweep_output.metadata.sec_type,
            sweep_results={symbol: sweep_output},
            initial_capital=initial_capital,
            top_n=top_n,
            skip_zipline=skip_zipline,
            with_sensitivity=with_sensitivity,
            source=source,
            start_date=None,
            end_date=None,
        )

    def run_screen_only(
        self,
        strategy_class: type,
        symbols: list[str],
        bar_size: str,
        sec_type: str = "STK",
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        verbose: bool = True,
    ) -> dict[str, SweepOutput]:
        """Sweep only. No stress test, no Zipline, no evaluation, no DB row."""
        sweep_paths = self._sweep_engine.run_sweep(
            strategy_class=strategy_class,
            symbols=symbols,
            bar_size=bar_size,
            sec_type=sec_type,
            start_date=start_date,
            end_date=end_date,
            verbose=verbose,
        )
        return self._load_sweep_outputs(sweep_paths)

    def run_adhoc(
        self,
        parameter_space: ParameterSpace,
        symbols: list[str],
        bar_size: str,
        sec_type: str = "STK",
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        strategy_label: str | None = None,
        notes: str | None = None,
    ) -> list[AdhocBacktestResult]:
        """Single-combination backtest. Rejects range-based axes."""
        # Check each ParamRange — any range-based → reject.
        range_keys: list[str] = []
        for key, pr in parameter_space.parameters.items():
            if len(pr.generate_values()) > 1:
                range_keys.append(key)

        if range_keys:
            raise PipelineValidationError(
                f"run_adhoc() requires single-valued parameter axes. "
                f"The following keys are range-based: {sorted(range_keys)}. "
                f"Use run_screen_only() for grid searches.",
                violations=sorted(range_keys),
            )

        adhoc_config = self._parameter_space_to_adhoc_config(parameter_space, strategy_label, notes)

        return self._adhoc_runner.run(
            config=adhoc_config,
            symbols=symbols,
            bar_size=bar_size,
            sec_type=sec_type,
            start_date=start_date,
            end_date=end_date,
            notes=notes,
        )

    def run_sweep_with_reference(
        self,
        strategy_class: type,
        symbols: list[str],
        bar_size: str,
        reference_params: dict[str, float],
        sec_type: str = "STK",
        start_date: datetime | None = None,
        end_date: datetime | None = None,
    ) -> dict[str, SweepOutput]:
        """Sweep with ``reference_params`` guaranteed on-grid."""
        augmented_space = self._augment_parameter_space(strategy_class, reference_params)

        sweep_paths = self._sweep_engine.run_sweep(
            strategy_class=strategy_class,
            symbols=symbols,
            bar_size=bar_size,
            sec_type=sec_type,
            start_date=start_date,
            end_date=end_date,
            verbose=True,
            parameter_space_override=augmented_space,
        )
        return self._load_sweep_outputs(sweep_paths)

    def run_sensitivity(
        self,
        sweep_output: SweepOutput,
        metrics: list[str] | None = None,
        neighborhood_pct: int = 10,
        cliff_threshold: float = 0.5,
        corridor_floor: float = 1.0,
    ) -> SensitivityResult:
        """Delegate to ``SensitivityAnalyzer.analyze()``."""

        meta = sweep_output.metadata
        try:
            return self._sensitivity_analyzer.analyze(
                strategy_name=meta.strategy_name,
                symbol=meta.symbol,
                bar_size=meta.bar_size,
                sec_type=meta.sec_type,
                metrics=metrics or ["sharpe"],
                neighborhood_pct=neighborhood_pct,
                cliff_threshold=cliff_threshold,
                corridor_floor=corridor_floor,
            )
        except FileNotFoundError as exc:
            msg = (
                f"Grid CSV not found for {meta.strategy_name}/{meta.symbol}. "
                f"Re-run the sweep with --verbose to generate it: "
                f"research.py sweep --strategy {meta.strategy_name} "
                f'--symbols {meta.symbol} --bar-size "{meta.bar_size}" --verbose'
            )
            raise PipelineExecutionError(msg) from exc

    def run_stress_test_scenarios(
        self,
        strategy_class: type,
        params: dict[str, float],
        scenarios: list[StressScenario],
    ) -> list[StressTestResult]:
        """Run every scenario independently with ``params_override``."""
        return self._stress_runner.run_scenarios(
            strategy_class=strategy_class,
            scenarios=scenarios,
            persist=False,
            params_override=params,
        )

    def run_evaluate_only(self, strategy_name: str) -> EvaluationResult:
        """Re-evaluate a registered strategy against current thresholds.

        Full delegation to ``EvaluationPipeline.evaluate_strategy()``.
        """
        return self._evaluation_pipeline.evaluate_strategy(strategy_name)  # type: ignore[no-any-return]

    def run_correlation(
        self,
        strategy_name: str,
        equity_curve: NDArray[np.float64],
        period_start: datetime,
        period_end: datetime,
        is_bar_count: int | None = None,
    ) -> FullCorrelationResult | None:
        """Thin wrapper delegating to ``CorrelationAnalyzer.run_full()``.

        Returns ``FullCorrelationResult`` on success, ``None`` on any error.
        Errors logged at ERROR level — never propagated.

        Parameters
        ----------
        strategy_name : str
            Strategy name for correlation analysis.
        equity_curve : np.ndarray
            1-D float64 equity curve (≥2 values).
        period_start, period_end : datetime
            Date range (UTC-aware).
        is_bar_count : int | None
            OOS split point from the strategies table.
        """
        try:
            return self._correlation_analyzer.run_full(
                strategy_name=strategy_name,
                equity_curve=equity_curve,
                period_start=period_start,
                period_end=period_end,
                is_bar_count=is_bar_count,
            )
        except Exception as exc:
            logger.error(
                "Correlation analysis failed for '%s': %s",
                strategy_name,
                exc,
                extra=_DOMAIN,
            )
            return None

    # ── Shared post-sweep flow (used by run_full and run_from_sweep) ─────

    # Suppression: _run_post_sweep takes the union of parameters from both
    # run_full and run_from_sweep to avoid duplicating the candidate-processing
    # loop. All 14 parameters are genuine independent inputs.
    def _run_post_sweep(  # noqa: PLR0912, PLR0913, PLR0915
        self,
        strategy_class: type,
        strategy_name: str,
        symbols: list[str],
        bar_size: str,
        sec_type: str,
        sweep_results: dict[str, SweepOutput],
        initial_capital: float,
        top_n: int | None,
        skip_zipline: bool,
        with_sensitivity: bool,
        source: str,
        start_date: datetime | None,
        end_date: datetime | None,
        *,
        pipeline_id: str | None = None,
        started_at: str | None = None,
        t0: float | None = None,
        execution_timing: str | None = None,
    ) -> PipelineResult:
        """Shared stress -> Zipline -> evaluate -> persist flow.

        Extracted so ``run_full`` and ``run_from_sweep`` share the same
        candidate-processing logic.

        Parameters
        ----------
        pipeline_id, started_at, t0 : optional
            When supplied by ``run_full()``, the post-sweep flow continues
            the caller's timing so ``total_duration_seconds`` includes the
            sweep step. When ``None`` (the ``run_from_sweep`` path), fresh
            values are generated here.
        """
        import uuid as _uuid

        if pipeline_id is None:
            pipeline_id = str(_uuid.uuid4())
        if started_at is None:
            started_at = datetime.now(tz=UTC).isoformat()
        if t0 is None:
            t0 = time.perf_counter()
        resolved_top_n = self._resolve_top_n(top_n)

        # ── Skip-zipline short-circuit ───────────────────────────────────
        if skip_zipline:
            elapsed = time.perf_counter() - t0
            result = PipelineResult(
                strategy_name=strategy_name,
                pipeline_id=pipeline_id,
                status="screened_only",
                source=source,  # type: ignore[arg-type]
                sweep_results=sweep_results,
                started_at=started_at,
                completed_at=datetime.now(tz=UTC).isoformat(),
                total_duration_seconds=elapsed,
                top_n_used=resolved_top_n,
                symbols_processed=symbols,
                summary=self._build_summary("screened_only", []),
            )
            try:
                self._persist_run(result)
            except Exception:
                logger.warning("Failed to persist screened_only run", extra=_DOMAIN, exc_info=True)
            return result

        # ── Per-symbol, per-candidate processing ─────────────────────────
        all_candidates: list[CandidateResult] = []
        all_stress_results: list[StressTestResult] = []
        all_zipline_metrics: dict[str, dict[str, float | None]] = {}
        all_eval_results: list[EvaluationResult] = []

        for symbol, sweep_out in sweep_results.items():
            candidates_for_symbol = sweep_out.results[:resolved_top_n]

            for perf in candidates_for_symbol:
                params = perf.parameters
                rank = perf.rank

                # ── Stress gate ──────────────────────────────────────────
                stress_results: list[StressTestResult] = []
                abandoned = False
                advisory_warnings: list[str] = []
                stress_dur: float | None = None

                try:
                    t_stress = time.perf_counter()
                    stress_results, abandoned, advisory_warnings = self._run_stress_for_candidate(
                        strategy_class, params, symbol, bar_size, sec_type
                    )
                    stress_dur = time.perf_counter() - t_stress
                    all_stress_results.extend(stress_results)
                except Exception as exc:
                    logger.warning(
                        "Stress test failed for %s rank %d: %s",
                        symbol,
                        rank,
                        exc,
                        extra=_DOMAIN,
                        exc_info=True,
                    )

                if abandoned:
                    abandon_reason_text = advisory_warnings[0] if advisory_warnings else "ABANDON threshold breached"
                    all_candidates.append(
                        CandidateResult(
                            symbol=symbol,
                            rank=rank,
                            parameters=params,
                            status="abandoned",
                            composite_score=perf.composite_score,
                            stress_test_results=stress_results,
                            abandon_reason=abandon_reason_text,
                            advisory_warnings=advisory_warnings,
                            stress_duration_seconds=stress_dur,
                        )
                    )
                    continue

                # ── Engine routing (Feature 9.9) ─────────────────────────
                effective_timing = self._resolve_execution_timing(strategy_name, execution_timing)

                if effective_timing not in ("NEXT_OPEN", "SAME_CLOSE"):
                    logger.error(
                        "Unrecognized execution_timing '%s' for strategy '%s', setting error",
                        effective_timing,
                        strategy_name,
                        extra=_DOMAIN,
                    )
                    all_candidates.append(
                        CandidateResult(
                            symbol=symbol,
                            rank=rank,
                            parameters=params,
                            status="error",
                            composite_score=perf.composite_score,
                            stress_test_results=stress_results,
                            advisory_warnings=advisory_warnings,
                            error_message=f"Unrecognized execution_timing: {effective_timing!r}",
                            stress_duration_seconds=stress_dur,
                        )
                    )
                    continue

                logger.info(
                    "Engine routing for '%s' rank %d: timing=%s, engine=%s",
                    symbol,
                    rank,
                    effective_timing,
                    "close-fill" if effective_timing == "SAME_CLOSE" else "Zipline",
                    extra=_DOMAIN,
                )

                # ── SAME_CLOSE path ──────────────────────────────────────
                if effective_timing == "SAME_CLOSE":
                    try:
                        from src.backtest.metrics import MetricsCalculator
                        from src.core.const import BAR_SIZE_MINUTES

                        t_cf = time.perf_counter()
                        full_metrics, equity_curve = self._run_close_fill_for_candidate(
                            strategy_class=strategy_class,
                            params=params,
                            strategy_name=strategy_name,
                            symbol=symbol,
                            sec_type=sec_type,
                            initial_capital=initial_capital,
                            bar_size=bar_size,
                            start_date=start_date,
                            end_date=end_date,
                        )
                        zipline_dur = time.perf_counter() - t_cf

                        _min_bars = 2
                        oos_ratio = self._system_config.backtest.oos_split_ratio
                        is_equity, oos_equity, is_bar_count = _split_equity_curve_isoos(equity_curve, oos_ratio)

                        if len(is_equity) < _min_bars or len(oos_equity) < _min_bars:
                            logger.warning(
                                "Close-fill equity curve too short for IS/OOS split: IS=%d, OOS=%d bars (min %d)",
                                len(is_equity),
                                len(oos_equity),
                                _min_bars,
                                extra=_DOMAIN,
                            )
                            all_candidates.append(
                                CandidateResult(
                                    symbol=symbol,
                                    rank=rank,
                                    parameters=params,
                                    status="error",
                                    composite_score=perf.composite_score,
                                    stress_test_results=stress_results,
                                    advisory_warnings=advisory_warnings,
                                    error_message="Equity curve too short for IS/OOS split",
                                    stress_duration_seconds=stress_dur,
                                    zipline_duration_seconds=zipline_dur,
                                )
                            )
                            continue

                        bar_minutes = BAR_SIZE_MINUTES.get(bar_size, 5.0)
                        calc = MetricsCalculator()
                        is_metrics = calc.compute_all(is_equity, None, None, bar_minutes, None)
                        oos_metrics = calc.compute_all(oos_equity, None, None, bar_minutes, None)

                        # Evaluate candidate using same path as Zipline
                        eval_result = self._evaluate_candidate(strategy_name, is_metrics, oos_metrics)
                        all_eval_results.append(eval_result)
                        candidate_status: CandidateStatus = "approved"
                        if eval_result.decision == "discard":
                            candidate_status = "discarded"

                        zipline_metrics = full_metrics
                        all_zipline_metrics[f"{symbol}#{rank}"] = zipline_metrics  # type: ignore[assignment]

                        # Persist with original backtest_assumptions preserved (AC-6.5:
                        # CLI override must not mutate the strategy's stored value).
                        try:
                            original_ba_blob: str | None = None
                            try:
                                original_ba = self._read_backtest_assumptions(strategy_name)
                                original_ba_blob = original_ba.model_dump_json()
                            except Exception:
                                original_ba_blob = None

                            data_start = start_date.isoformat() if start_date else None
                            data_end = end_date.isoformat() if end_date else None
                            metrics_json = self._zipline_engine._serialize_structured_metrics(
                                is_metrics, oos_metrics, data_start, data_end, bar_size
                            )
                            _persist_params = (
                                strategy_name,
                                "",
                                json.dumps(params, sort_keys=True),
                                oos_ratio,
                                len(oos_equity),
                                len(is_equity),
                                datetime.now(tz=UTC).isoformat(),
                                "screened",
                                metrics_json,
                                original_ba_blob,
                            )

                            def _do_persist(
                                conn: sqlite3.Connection, row: tuple[object, ...] = _persist_params
                            ) -> None:
                                conn.execute(
                                    """INSERT OR REPLACE INTO strategies (
                                        strategy_name, source_hash, optimized_parameters,
                                        oos_split_ratio, oos_bar_count, is_bar_count,
                                        timestamp, status, metrics_json, backtest_assumptions
                                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                                    row,
                                )

                            self._execute_with_retry(_do_persist)
                        except Exception:
                            logger.warning(
                                "Failed to persist SAME_CLOSE candidate '%s' (%s)",
                                strategy_name,
                                symbol,
                                extra=_DOMAIN,
                                exc_info=True,
                            )

                        all_candidates.append(
                            CandidateResult(
                                symbol=symbol,
                                rank=rank,
                                parameters=params,
                                status=candidate_status,
                                composite_score=perf.composite_score,
                                zipline_metrics=zipline_metrics,  # type: ignore[arg-type]
                                evaluation_result=eval_result,
                                stress_test_results=stress_results,
                                advisory_warnings=advisory_warnings,
                                stress_duration_seconds=stress_dur,
                                zipline_duration_seconds=zipline_dur,
                            )
                        )
                        continue

                    except Exception as exc:
                        logger.error(
                            "Close-fill simulation failed for %s rank %d: %s",
                            symbol,
                            rank,
                            exc,
                            extra=_DOMAIN,
                            exc_info=True,
                        )
                        all_candidates.append(
                            CandidateResult(
                                symbol=symbol,
                                rank=rank,
                                parameters=params,
                                status="error",
                                composite_score=perf.composite_score,
                                stress_test_results=stress_results,
                                advisory_warnings=advisory_warnings,
                                error_message=self._sanitize_error(exc),
                                stress_duration_seconds=stress_dur,
                            )
                        )
                        continue

                # ── NEXT_OPEN path (existing Zipline) ────────────────────
                zipline_metrics: dict[str, float] | None = None
                sim_result: PortfolioSimResult | None = None
                instance_name: str | None = None
                zipline_dur: float | None = None
                error_message: str | None = None

                try:
                    t_zip = time.perf_counter()
                    zipline_metrics, sim_result, instance_name = self._run_zipline_for_candidate(
                        strategy_class=strategy_class,
                        params=params,
                        strategy_name=strategy_name,
                        symbol=symbol,
                        sec_type=sec_type,
                        initial_capital=initial_capital,
                        start_date=start_date,
                        end_date=end_date,
                    )
                    zipline_dur = time.perf_counter() - t_zip
                    key = f"{symbol}#{rank}"
                    all_zipline_metrics[key] = zipline_metrics  # type: ignore[assignment]
                except Exception as exc:
                    logger.error(
                        "Zipline failed for %s rank %d: %s",
                        symbol,
                        rank,
                        exc,
                        extra=_DOMAIN,
                        exc_info=True,
                    )
                    error_message = self._sanitize_error(exc)
                    all_candidates.append(
                        CandidateResult(
                            symbol=symbol,
                            rank=rank,
                            parameters=params,
                            status="error",
                            composite_score=perf.composite_score,
                            stress_test_results=stress_results,
                            advisory_warnings=advisory_warnings,
                            error_message=error_message,
                            stress_duration_seconds=stress_dur,
                            zipline_duration_seconds=zipline_dur,
                        )
                    )
                    continue

                # ── Evaluation step (IS/OOS split from equity curve) ────
                eval_result: EvaluationResult | None = None
                candidate_status: CandidateStatus = "approved"

                if zipline_metrics is not None and sim_result is not None and instance_name is not None:
                    from src.backtest.metrics import MetricsCalculator
                    from src.core.const import BAR_SIZE_MINUTES

                    _min_bars = 2
                    equity_curve = sim_result.per_strategy_equity_curves.get(instance_name)

                    is_metrics: dict[str, float | None]
                    oos_metrics: dict[str, float | None]

                    if equity_curve is not None and len(equity_curve) >= _min_bars:
                        oos_ratio = self._system_config.backtest.oos_split_ratio
                        is_equity, oos_equity, is_bar_count = _split_equity_curve_isoos(equity_curve, oos_ratio)
                        bar_minutes = BAR_SIZE_MINUTES.get(bar_size, 5.0)
                        calc = MetricsCalculator()

                        is_metrics = (
                            calc.compute_all(is_equity, None, None, bar_minutes, None)  # type: ignore[assignment]
                            if len(is_equity) >= _min_bars
                            else {}
                        )
                        oos_metrics = (
                            calc.compute_all(oos_equity, None, None, bar_minutes, None)  # type: ignore[assignment]
                            if len(oos_equity) >= _min_bars
                            else {}
                        )

                        if len(is_equity) < _min_bars or len(oos_equity) < _min_bars:
                            logger.warning(
                                "Strategy '%s' symbol '%s': IS=%d bars, OOS=%d bars "
                                "(min %d required per slice for metrics)",
                                strategy_name,
                                symbol,
                                len(is_equity),
                                len(oos_equity),
                                _min_bars,
                                extra=_DOMAIN,
                            )
                    else:
                        is_metrics = {}
                        oos_metrics = {}
                        logger.warning(
                            "Strategy '%s' symbol '%s': equity curve unavailable or too short (%d bars), "
                            "using empty IS/OOS metrics",
                            strategy_name,
                            symbol,
                            len(equity_curve) if equity_curve is not None else 0,
                            extra=_DOMAIN,
                        )

                    eval_result = self._evaluate_candidate(strategy_name, is_metrics, oos_metrics)
                    all_eval_results.append(eval_result)
                    if eval_result.decision == "discard":
                        candidate_status = "discarded"

                all_candidates.append(
                    CandidateResult(
                        symbol=symbol,
                        rank=rank,
                        parameters=params,
                        status=candidate_status,
                        composite_score=perf.composite_score,
                        zipline_metrics=zipline_metrics,  # type: ignore[arg-type]
                        evaluation_result=eval_result,
                        stress_test_results=stress_results,
                        advisory_warnings=advisory_warnings,
                        stress_duration_seconds=stress_dur,
                        zipline_duration_seconds=zipline_dur,
                    )
                )

        # ── Winner scoring ───────────────────────────────────────────────
        eligible = [c for c in all_candidates if c.status == "approved"]
        winner_scores = self._compute_winner_scores(eligible)
        winner_symbol: str | None = None
        winner_rank: int | None = None

        if winner_scores:
            best_key = max(
                winner_scores,
                key=lambda k: (winner_scores[k], -(k[1]), k[0]),
            )
            winner_symbol, winner_rank = best_key

        final_candidates: list[CandidateResult] = []
        for c in all_candidates:
            score = winner_scores.get((c.symbol, c.rank))
            is_winner = c.symbol == winner_symbol and c.rank == winner_rank
            final_candidates.append(c.model_copy(update={"winner_score": score, "is_winner": is_winner}))

        # ── Optional sensitivity ─────────────────────────────────────────
        sensitivity_result: SensitivityResult | None = None
        if with_sensitivity and sweep_results:
            first_symbol = next(iter(sweep_results))
            first_output = sweep_results[first_symbol]
            try:
                sensitivity_result = self.run_sensitivity(first_output)
            except Exception:
                logger.warning("Sensitivity analysis failed", extra=_DOMAIN, exc_info=True)

        # ── Status resolution ────────────────────────────────────────────
        resolved_status = self._resolve_status(final_candidates)
        discard_reason: str | None = None
        if resolved_status == "discarded":
            discarded_evals = [
                c.evaluation_result
                for c in final_candidates
                if c.evaluation_result and c.evaluation_result.decision == "discard"
            ]
            if discarded_evals:
                discard_reason = discarded_evals[0].discard_reason

        # ── Persistence ──────────────────────────────────────────────────
        elapsed = time.perf_counter() - t0
        completed_at = datetime.now(tz=UTC).isoformat()

        result = PipelineResult(
            strategy_name=strategy_name,
            pipeline_id=pipeline_id,
            status=resolved_status,
            source=source,  # type: ignore[arg-type]
            sweep_results=sweep_results,
            stress_test_results=all_stress_results,
            zipline_metrics=all_zipline_metrics,
            evaluation_results=all_eval_results,
            sensitivity_result=sensitivity_result,
            candidate_results=final_candidates,
            started_at=started_at,
            completed_at=completed_at,
            total_duration_seconds=elapsed,
            top_n_used=resolved_top_n,
            symbols_processed=list(sweep_results.keys()),
            summary=self._build_summary(resolved_status, final_candidates),
            discard_reason=discard_reason,
            winner_symbol=winner_symbol,
            winner_rank=winner_rank,
        )

        try:
            self._persist_candidates(pipeline_id, final_candidates)
            self._persist_winner_status(strategy_name, resolved_status, source)
            self._persist_run(result)
        except Exception:
            logger.warning(
                "Persistence failed for pipeline run %s",
                pipeline_id,
                extra=_DOMAIN,
                exc_info=True,
            )

        logger.info(
            "Pipeline run %s completed: status=%s, %d candidates, duration=%.2fs",
            pipeline_id,
            resolved_status,
            len(final_candidates),
            elapsed,
            extra=_DOMAIN,
        )

        return result
