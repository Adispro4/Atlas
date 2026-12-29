"""Evaluation pipeline — ABC, evaluator implementations, and result models.

Implements the polymorphic evaluation framework for strategy quality gating.
Three evaluators assess IS/OOS metric degradation using an OR-gate composition:
any single evaluator returning True (discard) triggers strategy archival.

Module layout:
- AbstractStrategyEvaluator: two-method ABC (metric_name property + evaluate method)
- ZeroSharpeEvaluator: pre-filter for non-viable strategies (OOS Sharpe <= 0, NaN, None)
- SharpeRatioEvaluator: IS→OOS Sharpe degradation ratio check
- MaxDrawdownEvaluator: IS→OOS max drawdown ratio check
- Result models: EvaluatorOutcome, EvaluationResult, BatchEvaluationResult, DiscardMetadata
- EVALUATOR_REGISTRY: plain dict mapping config names to evaluator classes

Requirement Trace: Req 1.1-1.6, 2.2-2.6, 3.1-3.4, 4.1-4.4, 5.3, 5.6, 9.1-9.4, 11.1-11.3, 14.1, 14.4
"""

from __future__ import annotations

import abc
import json
import logging
import math
import shutil
import sqlite3
import time
from pathlib import Path  # noqa: TC003

from pydantic import BaseModel, Field, ValidationError

from src.backtest.vectorbt_screener import SweepMetadata


logger = logging.getLogger(__name__)

_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}


__all__: list[str] = [
    "EVALUATOR_REGISTRY",
    "AbstractStrategyEvaluator",
    "BatchEvaluationResult",
    "DiscardEngine",
    "DiscardMetadata",
    "EvaluationPipeline",
    "EvaluationResult",
    "EvaluatorOutcome",
    "MaxDrawdownEvaluator",
    "SharpeRatioEvaluator",
    "TurnoverEvaluator",
    "ZeroSharpeEvaluator",
    "update_strategy_registry",
]


# ── ABC (Task 3.1) ───────────────────────────────────────────────────────────


class AbstractStrategyEvaluator(abc.ABC):
    """Abstract base for strategy evaluation metrics.

    Two-method interface only — no lifecycle hooks, no configuration protocol.
    Each concrete evaluator implements a single quality gate that returns True
    if the strategy SHOULD BE DISCARDED.
    """

    @property
    @abc.abstractmethod
    def metric_name(self) -> str:
        """Short identifier for this evaluator (used in result dicts and logs)."""

    @abc.abstractmethod
    def evaluate(
        self,
        in_sample_metrics: dict[str, float | None],
        out_of_sample_metrics: dict[str, float | None],
    ) -> bool:
        """Evaluate strategy quality from IS and OOS metrics.

        Parameters
        ----------
        in_sample_metrics : dict[str, float | None]
            Metric values computed on the in-sample data slice.
        out_of_sample_metrics : dict[str, float | None]
            Metric values computed on the out-of-sample data slice.

        Returns
        -------
        bool
            True if the strategy SHOULD BE DISCARDED. False if it passes this gate.
        """


# ── ZeroSharpeEvaluator (Task 3.2) ───────────────────────────────────────────


class ZeroSharpeEvaluator(AbstractStrategyEvaluator):
    """Pre-filter: discard strategies with non-positive OOS Sharpe.

    Returns True (discard) when OOS Sharpe is:
    - None (metric not computable)
    - NaN (degenerate computation)
    - <= 0 (no risk-adjusted return)

    Returns False (pass) only when OOS Sharpe is > 0 and finite.

    NaN classification (ZERO_TRADES, DIV_BY_ZERO, ZERO_VARIANCE) is NOT
    performed here — it lives on the pipeline orchestrator's
    _classify_nan_reason() method (Task 8.2).
    """

    @property
    def metric_name(self) -> str:
        return "zero_sharpe"

    def evaluate(
        self,
        in_sample_metrics: dict[str, float | None],  # noqa: ARG002
        out_of_sample_metrics: dict[str, float | None],
    ) -> bool:
        """Return True (discard) if OOS Sharpe is <= 0, NaN, or None."""
        oos_sharpe = out_of_sample_metrics.get("sharpe")

        # None → not computable → discard
        if oos_sharpe is None:
            return True

        # NaN or Inf → degenerate → discard
        if math.isnan(oos_sharpe) or math.isinf(oos_sharpe):
            return True

        # Non-positive → no risk-adjusted return → discard
        return oos_sharpe <= 0.0


# ── SharpeRatioEvaluator (Task 3.3) ──────────────────────────────────────────


class SharpeRatioEvaluator(AbstractStrategyEvaluator):
    """Detect excessive IS→OOS Sharpe degradation.

    Computes `(IS_Sharpe - OOS_Sharpe) / IS_Sharpe` and discards if the
    degradation ratio exceeds the configured threshold (default 0.35 = 35%).

    Guards:
    - IS_Sharpe <= 0: returns False (defer to ZeroSharpeEvaluator or other gates)
    - IS_Sharpe or OOS_Sharpe is None/NaN: returns False (cannot compute ratio)
    """

    def __init__(self, threshold: float = 0.35) -> None:
        self._threshold = threshold

    @property
    def metric_name(self) -> str:
        return "sharpe_degradation"

    @property
    def threshold(self) -> float:
        """Read-only threshold value."""
        return self._threshold

    def evaluate(
        self,
        in_sample_metrics: dict[str, float | None],
        out_of_sample_metrics: dict[str, float | None],
    ) -> bool:
        """Return True (discard) if Sharpe degradation exceeds threshold."""
        is_sharpe = in_sample_metrics.get("sharpe")
        oos_sharpe = out_of_sample_metrics.get("sharpe")

        # Cannot compute ratio if either metric is missing
        if is_sharpe is None or oos_sharpe is None:
            return False

        # Cannot compute ratio if either is NaN/Inf
        if math.isnan(is_sharpe) or math.isinf(is_sharpe):
            return False
        if math.isnan(oos_sharpe) or math.isinf(oos_sharpe):
            return False

        # Guard: IS Sharpe <= 0 → cannot compute meaningful ratio, defer
        if is_sharpe <= 0.0:
            return False

        degradation = (is_sharpe - oos_sharpe) / is_sharpe
        return degradation > self._threshold


# ── MaxDrawdownEvaluator (Task 3.4) ──────────────────────────────────────────


class MaxDrawdownEvaluator(AbstractStrategyEvaluator):
    """Detect excessive OOS max drawdown relative to IS.

    Computes `abs(OOS_MaxDD) > threshold * abs(IS_MaxDD)` and discards if
    the OOS drawdown is disproportionately worse (default threshold 1.5x).

    Guards:
    - IS_MaxDD == 0: returns False (no drawdown reference — cannot evaluate)
    - Either metric is None/NaN: returns False (cannot compute ratio)
    """

    def __init__(self, threshold: float = 1.5) -> None:
        self._threshold = threshold

    @property
    def metric_name(self) -> str:
        return "max_drawdown_ratio"

    @property
    def threshold(self) -> float:
        """Read-only threshold value."""
        return self._threshold

    def evaluate(
        self,
        in_sample_metrics: dict[str, float | None],
        out_of_sample_metrics: dict[str, float | None],
    ) -> bool:
        """Return True (discard) if OOS max drawdown exceeds threshold x IS max drawdown."""
        is_dd = in_sample_metrics.get("max_drawdown")
        oos_dd = out_of_sample_metrics.get("max_drawdown")

        # Cannot compute if either metric is missing
        if is_dd is None or oos_dd is None:
            return False

        # Cannot compute if either is NaN/Inf
        if math.isnan(is_dd) or math.isinf(is_dd):
            return False
        if math.isnan(oos_dd) or math.isinf(oos_dd):
            return False

        # Guard: IS drawdown is zero — no reference point
        if is_dd == 0.0:
            return False

        return abs(oos_dd) > self._threshold * abs(is_dd)


class TurnoverEvaluator(AbstractStrategyEvaluator):
    """Discard universe strategies with excessive annualized turnover.

    Returns True (discard) if the OOS ``annualized_turnover`` exceeds the
    configured threshold.  Returns False (pass) for non-universe strategies
    (missing key), None/NaN/Inf values, or values within threshold.

    Requirement Trace: Req 9.1-9.6
    """

    def __init__(self, threshold: float = 12.0) -> None:
        self._threshold = threshold

    @property
    def metric_name(self) -> str:
        return "turnover"

    @property
    def threshold(self) -> float:
        """Read-only threshold value."""
        return self._threshold

    def evaluate(
        self,
        in_sample_metrics: dict[str, float | None],  # noqa: ARG002
        out_of_sample_metrics: dict[str, float | None],
    ) -> bool:
        """Return True (discard) if OOS annualized_turnover exceeds threshold."""
        val = out_of_sample_metrics.get("annualized_turnover")
        if val is None:
            return False
        if math.isnan(val) or math.isinf(val):
            return False
        return val > self._threshold


# ── Pydantic Result Models (Task 3.5) ────────────────────────────────────────


class EvaluatorOutcome(BaseModel):
    """Result of a single evaluator's assessment of one strategy candidate."""

    model_config = {"frozen": True}

    metric_name: str
    passed: bool
    computed_value: float | None = None
    threshold: float | None = None
    nan_reason: str | None = None
    error: str | None = None


class EvaluationResult(BaseModel):
    """Aggregate evaluation result for a single strategy candidate."""

    model_config = {"frozen": True}

    strategy_name: str
    decision: str  # "pass" | "discard"
    discard_reason: str | None = None
    nan_reason: str | None = None
    evaluator_results: dict[str, EvaluatorOutcome] = Field(default_factory=dict)
    persisted: bool = False


class BatchEvaluationResult(BaseModel):
    """Result of evaluating a batch of strategy candidates (e.g., from a sweep)."""

    model_config = {"frozen": True}

    results: list[EvaluationResult] = Field(default_factory=list)
    total_evaluated: int = 0
    total_passed: int = 0
    total_discarded: int = 0
    sweep_metadata: SweepMetadata | None = None


class DiscardMetadata(BaseModel):
    """Metadata written alongside archived strategy files in .failed_strategies/.

    Provides full audit trail for why a strategy was discarded, including
    both IS and OOS metrics, all evaluator results, and the data period.
    """

    model_config = {"frozen": True}

    source_hash: str
    parameters: dict[str, float]
    is_metrics: dict[str, float | None]
    oos_metrics: dict[str, float | None]
    evaluation_results: dict[str, EvaluatorOutcome]
    discard_reason: str
    nan_reason: str | None = None
    discard_timestamp: str
    is_period: str | None = None
    oos_period: str | None = None


# ── EVALUATOR_REGISTRY (Task 3.6) ────────────────────────────────────────────

EVALUATOR_REGISTRY: dict[str, type[AbstractStrategyEvaluator]] = {
    "zero_sharpe": ZeroSharpeEvaluator,
    "sharpe": SharpeRatioEvaluator,
    "max_drawdown": MaxDrawdownEvaluator,
    "turnover": TurnoverEvaluator,
}


# ── DiscardEngine (Task 5.1) ─────────────────────────────────────────────────


class DiscardEngine:
    """Archives discarded strategies to .failed_strategies/ with metadata.

    Moves strategy .py files to the archive directory and writes a companion
    _metadata.json file containing full audit trail (IS/OOS metrics, evaluator
    results, parameters, data period).

    Never deletes files — movement only. Handles missing source files, name
    collisions, and permission errors gracefully with structured logging.
    """

    def __init__(self, strategy_dir: Path, archive_dir: Path) -> None:
        self._strategy_dir = strategy_dir
        self._archive_dir = archive_dir
        self._archive_dir.mkdir(parents=True, exist_ok=True)

    def archive_strategy(  # noqa: PLR0913
        self,
        strategy_name: str,
        source_hash: str,
        parameters: dict[str, float],
        is_metrics: dict[str, float | None],
        oos_metrics: dict[str, float | None],
        evaluation_results: dict[str, EvaluatorOutcome],
        discard_reason: str,
        discard_timestamp: str,
        nan_reason: str | None = None,
        is_period: str | None = None,
        oos_period: str | None = None,
    ) -> None:
        """Archive a discarded strategy file and write companion metadata JSON.

        Parameters
        ----------
        strategy_name : str
            Name of the strategy (corresponds to {name}.py in strategy_dir).
        source_hash : str
            SHA-256 hash of the strategy source file.
        parameters : dict
            Optimized parameter values used during evaluation.
        is_metrics : dict
            In-sample metric values.
        oos_metrics : dict
            Out-of-sample metric values.
        evaluation_results : dict
            Per-evaluator outcome results.
        discard_reason : str
            The evaluator metric_name that triggered discard.
        discard_timestamp : str
            ISO 8601 UTC timestamp of the discard decision.
        nan_reason : str | None
            NaN classification reason (ZERO_TRADES, DIV_BY_ZERO, ZERO_VARIANCE).
        is_period : str | None
            IS data period (ISO 8601 interval or None).
        oos_period : str | None
            OOS data period (ISO 8601 interval or None).
        """
        # Determine target filenames (handle collisions)
        base_name = strategy_name
        dest_py = self._archive_dir / f"{base_name}.py"
        dest_json = self._archive_dir / f"{base_name}_metadata.json"

        if dest_py.exists() or dest_json.exists():
            suffix = f"_{int(time.time())}"
            base_name = f"{strategy_name}{suffix}"
            dest_py = self._archive_dir / f"{base_name}.py"
            dest_json = self._archive_dir / f"{base_name}_metadata.json"

        # Move source .py file
        source_py = self._strategy_dir / f"{strategy_name}.py"
        if not source_py.exists():
            logger.warning(
                "Strategy source file not found for archival: %s — writing metadata only",
                source_py,
                extra=_DOMAIN,
            )
        else:
            try:
                shutil.move(str(source_py), str(dest_py))
            except FileNotFoundError:
                logger.warning(
                    "Strategy file disappeared during archival: %s — proceeding with metadata",
                    source_py,
                    extra=_DOMAIN,
                )
            except PermissionError as exc:
                logger.error(
                    "Permission denied moving strategy file %s: %s — writing metadata anyway",
                    source_py,
                    exc,
                    extra=_DOMAIN,
                )

        # Build and validate metadata via Pydantic model
        try:
            metadata = DiscardMetadata(
                source_hash=source_hash,
                parameters=parameters,
                is_metrics=is_metrics,
                oos_metrics=oos_metrics,
                evaluation_results=evaluation_results,
                discard_reason=discard_reason,
                nan_reason=nan_reason,
                discard_timestamp=discard_timestamp,
                is_period=is_period,
                oos_period=oos_period,
            )
        except ValidationError as exc:
            logger.error(
                "DiscardMetadata validation failed for strategy '%s': %s — skipping metadata write",
                strategy_name,
                exc,
                extra=_DOMAIN,
            )
            return

        # Write metadata JSON
        dest_json.write_text(
            metadata.model_dump_json(indent=2),
            encoding="utf-8",
        )

        logger.info(
            "Archived strategy '%s' → %s",
            strategy_name,
            self._archive_dir,
            extra=_DOMAIN,
        )


# ── Registry Update Logic (Task 5.2) ─────────────────────────────────────────


def update_strategy_registry(
    db_path: Path,
    strategy_name: str,
    result: EvaluationResult,
) -> bool:
    """Update Strategy Registry DB with evaluation outcome.

    Performs a single SQLite transaction:
    1. SELECT existing metrics_json for the strategy
    2. Deserialize, merge 'evaluation' key with result data
    3. UPDATE status ('evaluated' if pass, 'discarded' if discard) and metrics_json

    Parameters
    ----------
    db_path : Path
        Path to strategy_registry.sqlite.
    strategy_name : str
        Name of the strategy to update.
    result : EvaluationResult
        The evaluation result to persist.

    Returns
    -------
    bool
        True if update succeeded, False if strategy not found or DB error.
    """
    try:
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA busy_timeout=5000;")

            row = conn.execute(
                "SELECT metrics_json FROM strategies WHERE strategy_name = ?",
                (strategy_name,),
            ).fetchone()

            if row is None:
                logger.warning(
                    "Strategy '%s' not found in registry DB — cannot update evaluation status",
                    strategy_name,
                    extra=_DOMAIN,
                )
                return False

            # Deserialize existing metrics_json
            existing_metrics: dict[str, object] = {}
            if row[0]:
                existing_metrics = json.loads(row[0])

            # Merge evaluation results into metrics blob
            evaluation_data: dict[str, object] = {
                "decision": result.decision,
                "discard_reason": result.discard_reason,
                "nan_reason": result.nan_reason,
                "evaluator_results": {name: outcome.model_dump() for name, outcome in result.evaluator_results.items()},
            }
            existing_metrics["evaluation"] = evaluation_data

            # Determine new status
            new_status = "evaluated" if result.decision == "pass" else "discarded"

            # UPDATE in single transaction
            conn.execute(
                "UPDATE strategies SET status = ?, metrics_json = ? WHERE strategy_name = ?",
                (new_status, json.dumps(existing_metrics, sort_keys=True), strategy_name),
            )
            conn.commit()

        logger.info(
            "Registry updated: strategy='%s', status='%s'",
            strategy_name,
            new_status,
            extra=_DOMAIN,
        )
        return True

    except sqlite3.Error as exc:
        logger.error(
            "Registry DB update failed for strategy '%s': %s",
            strategy_name,
            exc,
            extra=_DOMAIN,
        )
        return False


# ── EvaluationPipeline (Task 8, Layer 3) ──────────────────────────────────────


class EvaluationPipeline:
    """Orchestrates strategy evaluation: chain evaluators, archive discards, update registry.

    Instantiates evaluators from config, validates configuration against the
    EVALUATOR_REGISTRY, and provides three evaluation entry points:
    - evaluate_sweep(): batch evaluation from a SweepOutput
    - evaluate_strategy(): standalone evaluation by strategy name (from registry)
    - evaluate_all_screened(): batch evaluation of all screened strategies in registry
    """

    def __init__(
        self,
        config: object,
        registry_db_path: Path,
        strategy_dir: Path,
        archive_dir: Path,
        parquet_store: object | None = None,
    ) -> None:
        """Initialize the evaluation pipeline with config validation.

        Parameters
        ----------
        config : SystemConfig
            System configuration (must have .backtest.evaluation_metrics and
            .backtest.evaluator_thresholds).
        registry_db_path : Path
            Path to strategy_registry.sqlite.
        strategy_dir : Path
            Path to src/strategy/implementations/.
        archive_dir : Path
            Path to src/strategy/.failed_strategies/.
        parquet_store : ParquetStore | None
            Optional ParquetStore for data access (used in evaluate_strategy).

        Raises
        ------
        ConfigurationError
            If evaluation_metrics contains unknown evaluator names or required
            thresholds are missing.
        EvaluationError
            If registry DB is unreachable.
        """
        from src.core.errors import ConfigurationError, EvaluationError

        self._config = config
        self._registry_db_path = registry_db_path
        self._parquet_store = parquet_store

        # Validate evaluation_metrics against registry
        backtest_cfg = config.backtest  # type: ignore[attr-defined]
        evaluation_metrics: list[str] = backtest_cfg.evaluation_metrics
        evaluator_thresholds: dict[str, float] = backtest_cfg.evaluator_thresholds

        for name in evaluation_metrics:
            if name not in EVALUATOR_REGISTRY:
                msg = (
                    f"Unknown evaluator '{name}' in evaluation_metrics. "
                    f"Valid options: {sorted(EVALUATOR_REGISTRY.keys())}"
                )
                raise ConfigurationError(msg)

        # Instantiate evaluators with thresholds where applicable
        self._evaluators: list[AbstractStrategyEvaluator] = []
        for name in evaluation_metrics:
            cls = EVALUATOR_REGISTRY[name]
            if name == "sharpe":
                threshold = evaluator_thresholds.get("sharpe_degradation_limit", 0.35)
                self._evaluators.append(cls(threshold=threshold))  # type: ignore[call-arg]
            elif name == "max_drawdown":
                threshold = evaluator_thresholds.get("max_drawdown_ratio_limit", 1.5)
                self._evaluators.append(cls(threshold=threshold))  # type: ignore[call-arg]
            elif name == "turnover":
                threshold = evaluator_thresholds.get("max_annualized_turnover", 12.0)
                self._evaluators.append(cls(threshold=threshold))  # type: ignore[call-arg]
            else:
                self._evaluators.append(cls())

        # Instantiate DiscardEngine
        self._discard_engine = DiscardEngine(strategy_dir=strategy_dir, archive_dir=archive_dir)

        # Verify registry DB is reachable
        try:
            conn = sqlite3.connect(str(registry_db_path))
            conn.execute("SELECT 1")
            conn.close()
        except sqlite3.Error as exc:
            msg = f"Strategy Registry DB unreachable at {registry_db_path}: {exc}"
            raise EvaluationError(msg) from exc

        logger.info(
            "EvaluationPipeline initialized: %d evaluator(s) [%s]",
            len(self._evaluators),
            ", ".join(e.metric_name for e in self._evaluators),
            extra=_DOMAIN,
        )

    def _classify_nan_reason(self, oos_metrics: dict[str, float | None]) -> str | None:
        """Classify NaN Sharpe reason from OOS metrics context.

        Returns None if OOS Sharpe is not NaN. Otherwise returns one of:
        - "ZERO_TRADES": num_trades == 0
        - "DIV_BY_ZERO": equity curve too short (< 2 bars)
        - "ZERO_VARIANCE": returns have zero standard deviation
        """
        oos_sharpe = oos_metrics.get("sharpe")
        if oos_sharpe is None:
            return "ZERO_TRADES"

        if not (isinstance(oos_sharpe, float) and math.isnan(oos_sharpe)):
            return None

        # NaN Sharpe — classify reason
        num_trades = oos_metrics.get("num_trades")
        if num_trades is not None and num_trades == 0:
            return "ZERO_TRADES"

        # Check if equity curve was too short (heuristic: start_equity == end_equity and no trades)
        start_eq = oos_metrics.get("start_equity")
        end_eq = oos_metrics.get("end_equity")
        if start_eq is not None and end_eq is not None and start_eq == end_eq:
            return "DIV_BY_ZERO"

        return "ZERO_VARIANCE"

    def _compute_diagnostic_value(
        self,
        metric_name: str,
        is_metrics: dict[str, float | None],
        oos_metrics: dict[str, float | None],
    ) -> float | None:
        """Compute the diagnostic numeric value for a given evaluator.

        Returns the intermediate computation that the evaluator uses for its
        decision — useful for audit trail and reporting. Returns None if the
        value cannot be computed (missing/NaN inputs).
        """
        if metric_name == "zero_sharpe":
            return self._diag_zero_sharpe(oos_metrics)
        if metric_name == "sharpe_degradation":
            return self._diag_sharpe_degradation(is_metrics, oos_metrics)
        if metric_name == "max_drawdown_ratio":
            return self._diag_max_drawdown_ratio(is_metrics, oos_metrics)
        return None

    def _diag_zero_sharpe(self, oos_metrics: dict[str, float | None]) -> float | None:
        """Extract OOS Sharpe value for audit trail (None if non-finite)."""
        oos_sharpe = oos_metrics.get("sharpe")
        if oos_sharpe is None:
            return None
        if isinstance(oos_sharpe, float) and (math.isnan(oos_sharpe) or math.isinf(oos_sharpe)):
            return None
        return oos_sharpe

    def _diag_sharpe_degradation(
        self,
        is_metrics: dict[str, float | None],
        oos_metrics: dict[str, float | None],
    ) -> float | None:
        """Compute (IS_Sharpe - OOS_Sharpe) / IS_Sharpe for audit trail."""
        is_sharpe = is_metrics.get("sharpe")
        oos_sharpe = oos_metrics.get("sharpe")
        if is_sharpe is None or oos_sharpe is None:
            return None
        if not math.isfinite(is_sharpe) or not math.isfinite(oos_sharpe):
            return None
        if is_sharpe <= 0.0:
            return None
        return (is_sharpe - oos_sharpe) / is_sharpe

    def _diag_max_drawdown_ratio(
        self,
        is_metrics: dict[str, float | None],
        oos_metrics: dict[str, float | None],
    ) -> float | None:
        """Compute abs(OOS_DD) / abs(IS_DD) for audit trail."""
        is_dd = is_metrics.get("max_drawdown")
        oos_dd = oos_metrics.get("max_drawdown")
        if is_dd is None or oos_dd is None:
            return None
        if not math.isfinite(is_dd) or not math.isfinite(oos_dd):
            return None
        if is_dd == 0.0:
            return None
        return abs(oos_dd) / abs(is_dd)

    def _run_evaluator_chain(
        self,
        strategy_name: str,
        is_metrics: dict[str, float | None],
        oos_metrics: dict[str, float | None],
    ) -> EvaluationResult:
        """Execute ALL configured evaluators — no short-circuit.

        Returns an EvaluationResult with OR-gate composition:
        any evaluator returning True → decision="discard".
        """
        # Classify NaN reason before chain
        nan_reason = self._classify_nan_reason(oos_metrics)

        evaluator_results: dict[str, EvaluatorOutcome] = {}
        first_discard_metric: str | None = None

        for evaluator in self._evaluators:
            try:
                should_discard = evaluator.evaluate(is_metrics, oos_metrics)
                passed = not should_discard

                # Compute diagnostic value for audit trail (mirrors evaluator logic)
                computed_value: float | None = self._compute_diagnostic_value(
                    evaluator.metric_name, is_metrics, oos_metrics
                )
                threshold_val: float | None = None

                if hasattr(evaluator, "threshold"):
                    threshold_val = evaluator.threshold

                outcome = EvaluatorOutcome(
                    metric_name=evaluator.metric_name,
                    passed=passed,
                    computed_value=computed_value,
                    threshold=threshold_val,
                    nan_reason=nan_reason if not passed and evaluator.metric_name == "zero_sharpe" else None,
                )
                evaluator_results[evaluator.metric_name] = outcome

                if should_discard and first_discard_metric is None:
                    first_discard_metric = evaluator.metric_name

                if passed:
                    logger.info(
                        "Evaluator '%s' PASSED for strategy '%s'",
                        evaluator.metric_name,
                        strategy_name,
                        extra=_DOMAIN,
                    )
                else:
                    logger.warning(
                        "Evaluator '%s' FAILED (discard) for strategy '%s'",
                        evaluator.metric_name,
                        strategy_name,
                        extra=_DOMAIN,
                    )

            except Exception as exc:
                logger.error(
                    "Evaluator '%s' raised exception for strategy '%s': %s",
                    evaluator.metric_name,
                    strategy_name,
                    exc,
                    extra=_DOMAIN,
                )
                evaluator_results[evaluator.metric_name] = EvaluatorOutcome(
                    metric_name=evaluator.metric_name,
                    passed=False,
                    error=str(exc),
                )
                if first_discard_metric is None:
                    first_discard_metric = evaluator.metric_name

        # OR-gate decision
        decision = "discard" if first_discard_metric is not None else "pass"

        return EvaluationResult(
            strategy_name=strategy_name,
            decision=decision,
            discard_reason=first_discard_metric,
            nan_reason=nan_reason if decision == "discard" else None,
            evaluator_results=evaluator_results,
        )

    def evaluate_sweep(self, sweep_output: object) -> BatchEvaluationResult:
        """Evaluate all candidates from a SweepOutput (quick path).

        Parameters
        ----------
        sweep_output : SweepOutput
            Output from SweepEngine.run_sweep() containing metadata and results.

        Returns
        -------
        BatchEvaluationResult
            Aggregated evaluation results with pass/discard counts.
        """
        from src.backtest.vectorbt_screener import SweepOutput as SweepOutputType

        so: SweepOutputType = sweep_output  # type: ignore[assignment]
        results: list[EvaluationResult] = []
        total_passed = 0
        total_discarded = 0

        for profile in so.results:
            is_metrics = profile.is_metrics.model_dump()
            oos_metrics = profile.oos_metrics.model_dump()
            strategy_name = so.metadata.strategy_name

            eval_result = self._run_evaluator_chain(strategy_name, is_metrics, oos_metrics)

            # Archive discarded candidates
            if eval_result.decision == "discard":
                self._discard_engine.archive_strategy(
                    strategy_name=strategy_name,
                    source_hash=so.metadata.source_hash,
                    parameters=profile.parameters,
                    is_metrics=is_metrics,
                    oos_metrics=oos_metrics,
                    evaluation_results=eval_result.evaluator_results,
                    discard_reason=eval_result.discard_reason or "unknown",
                    discard_timestamp=so.metadata.timestamp,
                    nan_reason=eval_result.nan_reason,
                    is_period=so.metadata.data_start_date,
                    oos_period=so.metadata.data_end_date,
                )
                total_discarded += 1
            else:
                total_passed += 1

            # Update registry for all candidates
            update_strategy_registry(self._registry_db_path, strategy_name, eval_result)
            results.append(eval_result)

        logger.info(
            "Sweep evaluation complete: %d evaluated, %d passed, %d discarded",
            len(results),
            total_passed,
            total_discarded,
            extra=_DOMAIN,
        )

        return BatchEvaluationResult(
            results=results,
            total_evaluated=len(results),
            total_passed=total_passed,
            total_discarded=total_discarded,
            sweep_metadata=so.metadata,
        )

    def evaluate_strategy(self, strategy_name: str) -> EvaluationResult:
        """Evaluate a single strategy by name from the registry DB.

        Queries the registry, reconstructs IS/OOS metrics, runs the evaluator
        chain, archives if discarded, and updates the registry.

        Parameters
        ----------
        strategy_name : str
            Name of the strategy in the registry.

        Returns
        -------
        EvaluationResult
            The evaluation outcome.

        Raises
        ------
        EvaluationError
            If strategy not found in registry or metrics cannot be reconstructed.
        """
        from src.core.errors import EvaluationError

        try:
            conn = sqlite3.connect(str(self._registry_db_path))
            conn.execute("PRAGMA journal_mode=WAL;")
            row = conn.execute(
                "SELECT metrics_json, source_hash, optimized_parameters, timestamp "
                "FROM strategies WHERE strategy_name = ?",
                (strategy_name,),
            ).fetchone()
            conn.close()
        except sqlite3.Error as exc:
            msg = f"Registry DB query failed for strategy '{strategy_name}': {exc}"
            raise EvaluationError(msg, strategy_name=strategy_name) from exc

        if row is None:
            msg = f"Strategy '{strategy_name}' not found in registry DB"
            raise EvaluationError(msg, strategy_name=strategy_name)

        metrics_json_str, source_hash, params_json, metrics_timestamp = row

        # ── Parse metrics_json - structured format only (Req 2.1-2.5) ──
        # Flat-format fallback has been removed.  If the blob is absent,
        # corrupt, or lacks the structured keys, fail fast.

        if not metrics_json_str:
            msg = (
                f"Strategy '{strategy_name}' has NULL or empty metrics_json. "
                f"Run: research.py sweep --strategy {strategy_name} to regenerate."
            )
            raise EvaluationError(msg, strategy_name=strategy_name)

        try:
            metrics_data: dict[str, object] = json.loads(metrics_json_str)
        except (json.JSONDecodeError, TypeError) as exc:
            msg = (
                f"Strategy '{strategy_name}' has corrupt metrics_json (not valid JSON): {exc}. "
                f"Run: research.py sweep --strategy {strategy_name} to regenerate."
            )
            raise EvaluationError(msg, strategy_name=strategy_name) from exc

        if not isinstance(metrics_data, dict):
            msg = (
                f"Strategy '{strategy_name}' has metrics_json that is not a JSON object. "
                f"Run: research.py sweep --strategy {strategy_name} to regenerate."
            )
            raise EvaluationError(msg, strategy_name=strategy_name)

        if "is_metrics" not in metrics_data or "oos_metrics" not in metrics_data:
            msg = (
                f"Strategy '{strategy_name}' has metrics_json without structured "
                f"'is_metrics'/'oos_metrics' keys.  Re-run through the Zipline portfolio "
                f"engine to produce structured format: research.py sweep --strategy {strategy_name}"
            )
            raise EvaluationError(msg, strategy_name=strategy_name)

        is_metrics: dict[str, float | None] = metrics_data["is_metrics"]  # type: ignore[assignment]
        oos_metrics: dict[str, float | None] = metrics_data["oos_metrics"]  # type: ignore[assignment]

        # Validate minimum required metrics exist in OOS
        required_metrics = {"sharpe", "max_drawdown"}
        oos_available = set(oos_metrics.keys())
        oos_missing = required_metrics - oos_available

        if oos_missing:
            msg = (
                f"Strategy '{strategy_name}' oos_metrics missing required keys. "
                f"Run: research.py sweep --strategy {strategy_name} to regenerate."
            )
            raise EvaluationError(
                msg,
                available_metrics={k: v for k, v in oos_metrics.items() if k in oos_available},
                missing_metrics=sorted(oos_missing),
                strategy_name=strategy_name,
                metrics_timestamp=metrics_timestamp,
            )

        # Validate minimum required metrics exist in IS
        is_available = set(is_metrics.keys())
        is_missing = required_metrics - is_available

        if is_missing:
            msg = (
                f"Strategy '{strategy_name}' is_metrics missing required keys. "
                f"Run: research.py sweep --strategy {strategy_name} to regenerate."
            )
            raise EvaluationError(
                msg,
                available_metrics={k: v for k, v in is_metrics.items() if k in is_available},
                missing_metrics=sorted(is_missing),
                strategy_name=strategy_name,
                metrics_timestamp=metrics_timestamp,
            )

        # Run evaluator chain
        eval_result = self._run_evaluator_chain(strategy_name, is_metrics, oos_metrics)

        # Parse parameters
        parameters: dict[str, float] = {}
        if params_json:
            parameters = json.loads(params_json)

        # Archive if discarded
        if eval_result.decision == "discard":
            data_start = metrics_data.get("data_start_date")
            data_end = metrics_data.get("data_end_date")
            self._discard_engine.archive_strategy(
                strategy_name=strategy_name,
                source_hash=source_hash or "",
                parameters=parameters,
                is_metrics=is_metrics,
                oos_metrics=oos_metrics,
                evaluation_results=eval_result.evaluator_results,
                discard_reason=eval_result.discard_reason or "unknown",
                discard_timestamp=metrics_timestamp or "",
                nan_reason=eval_result.nan_reason,
                is_period=str(data_start) if data_start else None,
                oos_period=str(data_end) if data_end else None,
            )

        # Update registry
        update_strategy_registry(self._registry_db_path, strategy_name, eval_result)

        return eval_result

    def evaluate_all_screened(self) -> BatchEvaluationResult:
        """Evaluate all strategies with status='screened' in the registry.

        Returns
        -------
        BatchEvaluationResult
            Aggregated results. Strategies that fail individually are logged
            and skipped — they do not abort the batch.
        """
        from src.core.errors import EvaluationError

        # Query all screened strategies
        try:
            conn = sqlite3.connect(str(self._registry_db_path))
            conn.execute("PRAGMA journal_mode=WAL;")
            rows = conn.execute("SELECT strategy_name FROM strategies WHERE status = 'screened'").fetchall()
            conn.close()
        except sqlite3.Error as exc:
            msg = f"Registry DB query failed for screened strategies: {exc}"
            raise EvaluationError(msg) from exc

        strategy_names = [row[0] for row in rows]
        results: list[EvaluationResult] = []
        total_passed = 0
        total_discarded = 0

        for name in strategy_names:
            try:
                eval_result = self.evaluate_strategy(name)
                results.append(eval_result)
                if eval_result.decision == "pass":
                    total_passed += 1
                else:
                    total_discarded += 1
            except Exception as exc:
                logger.error(
                    "Evaluation failed for strategy '%s': %s — skipping",
                    name,
                    exc,
                    extra=_DOMAIN,
                )

        logger.info(
            "Batch evaluation complete: %d evaluated, %d passed, %d discarded (of %d screened)",
            len(results),
            total_passed,
            total_discarded,
            len(strategy_names),
            extra=_DOMAIN,
        )

        return BatchEvaluationResult(
            results=results,
            total_evaluated=len(results),
            total_passed=total_passed,
            total_discarded=total_discarded,
        )
