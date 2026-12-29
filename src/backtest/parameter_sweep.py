"""Parameter sweep data models, signal rules, ranking engine, and configuration.

Provides the declarative type system for defining strategy parameter spaces,
signal entry/exit rules, metric-weighted ranking, and sweep configuration.
All models are frozen (immutable) Pydantic BaseModels for serialization safety.

Layer 1: Data models (ParamRange, SignalRule hierarchy, IndicatorDef,
         ParameterSpace, SweepConfig hierarchy).
Layer 2: Processing logic (RankingEngine) — added in Task 5.5.

No imports from src/live/, src/dashboard/, or src/notifications/.
"""

from __future__ import annotations

import logging
from itertools import product
from pathlib import Path  # noqa: TC003 — used at runtime in load_sweep_config()
from typing import TYPE_CHECKING, Annotated, Literal

import numpy as np
import yaml
from pydantic import BaseModel, Field, model_validator

from src.core.errors import SweepConfigurationError


if TYPE_CHECKING:
    from numpy.typing import NDArray


__all__: list[str] = [
    "AllOf",
    "AnyOf",
    "CrossAbove",
    "CrossBelow",
    "IndicatorDef",
    "MetricWeights",
    "ParamRange",
    "ParameterSpace",
    "PolarityConfig",
    "PruningConfig",
    "RankingEngine",
    "SelectionConfig",
    "SignalRule",
    "SweepConfig",
    "ThresholdAbove",
    "ThresholdBelow",
    "TimeInBars",
    "build_param_grid",
    "load_sweep_config",
]

logger = logging.getLogger(__name__)


# ── ParamRange ────────────────────────────────────────────────────────────────


class ParamRange(BaseModel):
    """Single parameter range defined by (start, stop, step). Immutable.

    When step == 0, the range produces a single value [start].
    When step > 0, generates discrete values from start to stop inclusive.
    """

    model_config = {"frozen": True}

    start: float
    stop: float
    step: float = Field(ge=0.0)

    @model_validator(mode="after")
    def _validate_range(self) -> ParamRange:
        """Reject invalid ranges: start > stop with positive step."""
        if self.step > 0 and self.start > self.stop:
            msg = f"start ({self.start}) must be <= stop ({self.stop}) when step ({self.step}) is positive"
            raise ValueError(msg)
        return self

    def generate_values(self) -> list[float]:
        """Generate discrete parameter values from this range.

        Uses n_steps = int(round((stop - start) / step)) to avoid
        floating-point drift. No while-loop.
        """
        if self.step == 0:
            return [self.start]
        n_steps = round((self.stop - self.start) / self.step)
        return [self.start + i * self.step for i in range(n_steps + 1)]


# ── Signal Rules ──────────────────────────────────────────────────────────────


class SignalRule(BaseModel):
    """Base for all declarative signal rules. JSON-serializable, immutable."""

    model_config = {"frozen": True}
    rule_type: str


class CrossAbove(SignalRule):
    """Fires when indicator_a crosses above indicator_b."""

    rule_type: Literal["cross_above"] = "cross_above"
    indicator_a: str
    indicator_b: str


class CrossBelow(SignalRule):
    """Fires when indicator_a crosses below indicator_b."""

    rule_type: Literal["cross_below"] = "cross_below"
    indicator_a: str
    indicator_b: str


class ThresholdAbove(SignalRule):
    """Fires when indicator exceeds a threshold (parameterized)."""

    rule_type: Literal["threshold_above"] = "threshold_above"
    indicator: str
    threshold_param: str


class ThresholdBelow(SignalRule):
    """Fires when indicator drops below a threshold (parameterized)."""

    rule_type: Literal["threshold_below"] = "threshold_below"
    indicator: str
    threshold_param: str


class TimeInBars(SignalRule):
    """Fires after N bars in a position (time-based exit)."""

    rule_type: Literal["time_in_bars"] = "time_in_bars"
    bar_count_param: str


# Leaf signal rules (non-composite) for use inside AnyOf.
AnySignalRuleLeaf = Annotated[
    CrossAbove | CrossBelow | ThresholdAbove | ThresholdBelow | TimeInBars,
    Field(discriminator="rule_type"),
]


class AnyOf(SignalRule):
    """Fires when ANY of its sub-rules trigger (OR combinator).

    Use for composite exits: e.g., exit on signal reversal OR time limit,
    whichever comes first.

    Sub-rules are evaluated independently and the results OR'd together.
    TimeInBars sub-rules apply their hold logic relative to the entry
    from the parent entry_rule.
    """

    rule_type: Literal["any_of"] = "any_of"
    rules: list[AnySignalRuleLeaf]


class AllOf(SignalRule):
    """Fires when ALL of its sub-rules trigger simultaneously (AND combinator).

    Use for composite entries: e.g., enter when SMA crossover AND RSI > 50
    (trend confirmation + momentum filter).

    Sub-rules are evaluated independently and the results AND'd together.
    All conditions must be true on the same bar for the composite to fire.
    """

    rule_type: Literal["all_of"] = "all_of"
    rules: list[AnySignalRuleLeaf]


# Top-level discriminated union including the composite AnyOf and AllOf rules.
AnySignalRule = Annotated[
    CrossAbove | CrossBelow | ThresholdAbove | ThresholdBelow | TimeInBars | AnyOf | AllOf,
    Field(discriminator="rule_type"),
]


# ── Indicator Definition ──────────────────────────────────────────────────────


class IndicatorDef(BaseModel):
    """Declares one indicator computation for the vectorized sweep.

    References a function in src/indicators/core by name and maps a
    ParameterSpace field to the indicator's period/parameter argument.

    For non-parameterized indicators (e.g., VWAP, OBV) that don't take
    a period from the parameter grid, set param_key to "" (empty string).
    The indicator will be computed once and broadcast across all combos.

    For multi-input indicators, use secondary_inputs to map function
    argument names to price_data column keys (e.g., {"volume": "volume"}).
    """

    model_config = {"frozen": True}

    func: str = Field(min_length=1)
    input_col: str = Field(min_length=1)
    param_key: str = Field(default="")
    output_name: str = Field(min_length=1)
    secondary_inputs: dict[str, str] = Field(default_factory=dict)


# ── ParameterSpace ────────────────────────────────────────────────────────────


class ParameterSpace(BaseModel):
    """Strategy parameter space definition.

    Lives as a class attribute on strategy classes. Defines parameter ranges,
    indicator computations, and entry/exit signal rules.

    For long+short strategies (e.g., futures), set short_entry_rule and
    short_exit_rule. When None (default), the strategy is long-only.
    Both directions can fire independently — the simulator ensures only
    one position at a time (flat → long or flat → short, never both).
    """

    model_config = {"frozen": True}

    parameters: dict[str, ParamRange]
    indicators: list[IndicatorDef]
    entry_rule: AnySignalRule
    exit_rule: AnySignalRule
    short_entry_rule: AnySignalRule | None = None
    short_exit_rule: AnySignalRule | None = None

    def grid_cardinality(self) -> int:
        """Compute total Cartesian product size across all parameter ranges."""
        cardinality = 1
        for param_range in self.parameters.values():
            cardinality *= len(param_range.generate_values())
        return cardinality


def build_param_grid(space: ParameterSpace, max_grid_size: int) -> list[dict[str, float]]:
    """Compute the Cartesian product of all parameter ranges.

    Raises SweepConfigurationError if the grid cardinality exceeds max_grid_size.

    Parameters
    ----------
    space:
        The parameter space defining all ranges.
    max_grid_size:
        Maximum permitted grid size. If exceeded, raises immediately.

    Returns
    -------
    list[dict[str, float]]
        Each element is one parameter combination mapping names to values.
    """
    cardinality = space.grid_cardinality()
    if cardinality > max_grid_size:
        msg = (
            f"Grid cardinality {cardinality} exceeds maximum allowed size {max_grid_size}. "
            f"Reduce parameter ranges or increase selection.max_grid_size."
        )
        raise SweepConfigurationError(msg)

    param_names = list(space.parameters.keys())
    param_values = [space.parameters[name].generate_values() for name in param_names]

    grid: list[dict[str, float]] = [
        dict(zip(param_names, combination, strict=True)) for combination in product(*param_values)
    ]

    return grid


# ── SweepConfig hierarchy ─────────────────────────────────────────────────────


class MetricWeights(BaseModel):
    """Configurable metric weights for composite scoring.

    All weights must sum to a positive value. Individual weights may be zero
    (metric excluded from scoring) but never negative.
    Extended metrics default to 0.0 (info-only — not used in ranking).
    """

    model_config = {"frozen": True}

    sharpe: float = Field(default=0.30, ge=0.0)
    sortino: float = Field(default=0.20, ge=0.0)
    max_drawdown: float = Field(default=0.20, ge=0.0)
    calmar: float = Field(default=0.10, ge=0.0)
    win_rate: float = Field(default=0.10, ge=0.0)
    profit_factor: float = Field(default=0.10, ge=0.0)
    total_return: float = Field(default=0.0, ge=0.0)
    cagr: float = Field(default=0.0, ge=0.0)
    num_trades: float = Field(default=0.0, ge=0.0)
    avg_win_pct: float = Field(default=0.0, ge=0.0)
    avg_loss_pct: float = Field(default=0.0, ge=0.0)
    avg_win_dollars: float = Field(default=0.0, ge=0.0)
    avg_loss_dollars: float = Field(default=0.0, ge=0.0)
    avg_winner_duration: float = Field(default=0.0, ge=0.0)
    avg_loser_duration: float = Field(default=0.0, ge=0.0)
    avg_drawdown: float = Field(default=0.0, ge=0.0)
    max_drawdown_duration: float = Field(default=0.0, ge=0.0)
    return_mean: float = Field(default=0.0, ge=0.0)
    return_volatility: float = Field(default=0.0, ge=0.0)
    time_in_market_pct: float = Field(default=0.0, ge=0.0)

    @model_validator(mode="after")
    def _validate_positive_sum(self) -> MetricWeights:
        """Reject weight configurations that sum to zero or less."""
        total = sum(getattr(self, field) for field in type(self).model_fields)
        if total <= 0:
            msg = f"Metric weights must sum to a positive value, got {total}"
            raise ValueError(msg)
        return self


class PolarityConfig(BaseModel):
    """Polarity direction per metric: 'positive' means higher is better.

    For metrics that return negative values (max_drawdown, avg_drawdown,
    avg_loss_pct, avg_loss_dollars), polarity is 'positive' because
    less-negative = numerically higher = better. The 'negative' polarity
    is reserved for positive-valued metrics where lower is better (e.g.,
    durations in hours, volatility).
    """

    model_config = {"frozen": True}

    sharpe: Literal["positive", "negative"] = "positive"
    sortino: Literal["positive", "negative"] = "positive"
    max_drawdown: Literal["positive", "negative"] = "positive"
    calmar: Literal["positive", "negative"] = "positive"
    win_rate: Literal["positive", "negative"] = "positive"
    profit_factor: Literal["positive", "negative"] = "positive"
    total_return: Literal["positive", "negative"] = "positive"
    cagr: Literal["positive", "negative"] = "positive"
    num_trades: Literal["positive", "negative"] = "positive"
    avg_win_pct: Literal["positive", "negative"] = "positive"
    avg_loss_pct: Literal["positive", "negative"] = "positive"
    avg_win_dollars: Literal["positive", "negative"] = "positive"
    avg_loss_dollars: Literal["positive", "negative"] = "positive"
    avg_winner_duration: Literal["positive", "negative"] = "negative"
    avg_loser_duration: Literal["positive", "negative"] = "negative"
    avg_drawdown: Literal["positive", "negative"] = "positive"
    max_drawdown_duration: Literal["positive", "negative"] = "negative"
    return_mean: Literal["positive", "negative"] = "positive"
    return_volatility: Literal["positive", "negative"] = "negative"
    time_in_market_pct: Literal["positive", "negative"] = "positive"


class PruningConfig(BaseModel):
    """Pre-ranking pruning thresholds for filtering weak candidates."""

    model_config = {"frozen": True}

    min_trades: int = Field(default=10, ge=0)
    min_sharpe: float = 0.0


class SelectionConfig(BaseModel):
    """Top-N selection parameters and resource limits."""

    model_config = {"frozen": True}

    top_n: int = Field(default=5, ge=1)
    max_grid_size: int = Field(default=100_000, ge=1)
    max_memory_mb: int = Field(default=4096, ge=128)


class SweepConfig(BaseModel):
    """Root sweep configuration loaded from research/sweep_config.yaml.

    Composes all sub-configurations for metric weighting, polarity,
    normalization method, selection limits, and pruning thresholds.
    """

    model_config = {"frozen": True}

    metrics: MetricWeights = Field(default_factory=MetricWeights)
    polarity: PolarityConfig = Field(default_factory=PolarityConfig)
    normalization: Literal["min_max"] = "min_max"
    selection: SelectionConfig = Field(default_factory=SelectionConfig)
    pruning: PruningConfig = Field(default_factory=PruningConfig)


def load_sweep_config(path: Path) -> SweepConfig:
    """Load and validate sweep configuration from a YAML file.

    Uses yaml.safe_load() exclusively (never yaml.load()).
    Raises SweepConfigurationError on file I/O or validation failure.

    Parameters
    ----------
    path:
        Path to the YAML configuration file.

    Returns
    -------
    SweepConfig
        Validated, frozen configuration model.
    """
    if not path.exists():
        msg = f"Sweep config file not found: {path}"
        raise SweepConfigurationError(msg)

    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        msg = f"Cannot read sweep config file '{path}': {exc}"
        raise SweepConfigurationError(msg) from exc

    try:
        raw_data = yaml.safe_load(raw_text)
    except yaml.YAMLError as exc:
        msg = f"Invalid YAML in sweep config '{path}': {exc}"
        raise SweepConfigurationError(msg) from exc

    if raw_data is None:
        raw_data = {}

    if not isinstance(raw_data, dict):
        msg = f"Sweep config root must be a mapping, got {type(raw_data).__name__}"
        raise SweepConfigurationError(msg)

    try:
        return SweepConfig.model_validate(raw_data)
    except Exception as exc:
        msg = f"Sweep config validation failed for '{path}': {exc}"
        raise SweepConfigurationError(msg) from exc


# ── RankingEngine (Layer 2 — Task 5.5) ────────────────────────────────────────


class RankingEngine:
    """Weighted multi-criteria ranking of parameter sweep candidates.

    Normalizes metric scores via min-max scaling, applies polarity corrections,
    computes weighted composite scores, and returns candidates sorted descending.

    Requirement Trace: Req 7.1 to 7.8
    """

    def __init__(self, sweep_config: SweepConfig) -> None:
        self._weights = sweep_config.metrics
        self._polarity = sweep_config.polarity

    def rank(self, metrics: list[dict[str, float]]) -> list[tuple[int, float]]:
        """Rank candidates by weighted composite score.

        Parameters
        ----------
        metrics:
            List of metric dictionaries, one per candidate. Each dict maps
            metric name (e.g. "sharpe") to its float value.

        Returns
        -------
        list[tuple[int, float]]
            List of (original_index, composite_score) tuples sorted by
            composite_score in descending order. Candidates with ALL
            active metrics as NaN are excluded; candidates with partial
            NaN are scored using only their available metrics (weights
            re-normalized proportionally).
        """
        if not metrics:
            return []

        metric_names = self._get_active_metric_names()
        if not metric_names:
            return []

        n_candidates = len(metrics)

        # Build raw score matrix: (n_candidates, n_active_metrics)
        raw_matrix = np.full((n_candidates, len(metric_names)), np.nan, dtype=np.float64)
        for i, candidate_metrics in enumerate(metrics):
            for j, name in enumerate(metric_names):
                raw_matrix[i, j] = candidate_metrics.get(name, float("nan"))

        # Normalize each column, apply polarity, compute composite
        normalized_matrix = np.full_like(raw_matrix, np.nan)

        for j, name in enumerate(metric_names):
            column = raw_matrix[:, j]
            weight = self._get_weight(name)

            if weight == 0.0:
                continue

            # Skip column if all NaN
            finite_mask = np.isfinite(column)
            if not np.any(finite_mask):
                continue

            # Apply polarity before normalization
            polarized = self._apply_polarity(name, column)

            # Normalize using min-max on finite values
            normalized = self._normalize_min_max(polarized)
            normalized_matrix[:, j] = normalized

        # Compute composite scores with proportional weight re-normalization
        composite_scores = np.zeros(n_candidates, dtype=np.float64)
        valid_mask = np.zeros(n_candidates, dtype=np.bool_)

        for i in range(n_candidates):
            total_weight = 0.0
            weighted_sum = 0.0
            has_any_metric = False

            for j, name in enumerate(metric_names):
                weight = self._get_weight(name)
                if weight == 0.0:
                    continue
                val = normalized_matrix[i, j]
                if np.isfinite(val):
                    weighted_sum += val * weight
                    total_weight += weight
                    has_any_metric = True

            if has_any_metric and total_weight > 0.0:
                # Re-normalize: scale score as if only available metrics existed
                composite_scores[i] = weighted_sum / total_weight * self._total_active_weight()
                valid_mask[i] = True

        # Collect valid results
        results: list[tuple[int, float]] = [
            (i, float(composite_scores[i])) for i in range(n_candidates) if valid_mask[i]
        ]

        # Sort by composite score descending
        results.sort(key=lambda x: x[1], reverse=True)
        return results

    def _total_active_weight(self) -> float:
        """Sum of all non-zero metric weights."""
        total = 0.0
        for name in self._get_active_metric_names():
            total += self._get_weight(name)
        return total

    def _get_active_metric_names(self) -> list[str]:
        """Return metric names that have non-zero weight."""
        names: list[str] = []
        for name in type(self._weights).model_fields:
            weight = getattr(self._weights, name, 0.0)
            if weight > 0.0:
                names.append(name)
        return names

    def _get_weight(self, metric_name: str) -> float:
        """Retrieve the configured weight for a metric."""
        return getattr(self._weights, metric_name, 0.0)

    def _normalize_min_max(self, values: NDArray[np.float64]) -> NDArray[np.float64]:
        """Min-max normalize an array to [0, 1].

        Handles NaN values by preserving them in output.
        If all finite values are identical, normalizes to 0.0.
        """
        result = np.full_like(values, np.nan)
        finite_mask = np.isfinite(values)

        if not np.any(finite_mask):
            return result

        finite_values = values[finite_mask]
        min_val = np.min(finite_values)
        max_val = np.max(finite_values)

        if min_val == max_val:
            result[finite_mask] = 0.0
        else:
            result[finite_mask] = (finite_values - min_val) / (max_val - min_val)

        return result

    def _apply_polarity(self, metric_name: str, values: NDArray[np.float64]) -> NDArray[np.float64]:
        """Apply polarity correction: multiply by -1 for negative polarity.

        This ensures that after correction, higher values always mean "better"
        regardless of the original metric direction.
        """
        polarity = getattr(self._polarity, metric_name, "positive")
        if polarity == "negative":
            return values * -1.0
        return values.copy()
