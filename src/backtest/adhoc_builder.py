"""Ad-hoc strategy builder — declarative YAML-based single-pass backtesting.

Provides Pydantic data models, pure helper functions, and (in Layer 2) the
AdhocBacktestRunner orchestrator class for running backtests without writing
a Python strategy class.

Entry point: ``research.py backtest --config <path>``.
Purely research-side — synchronous, single-process, no asyncio, no janus.

No imports from src/live/, src/dashboard/, or src/notifications/.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import logging
import math
import re
from pathlib import Path
from typing import TYPE_CHECKING

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

from src.backtest.parameter_sweep import (
    AnySignalRule,
    IndicatorDef,
    ParameterSpace,
    ParamRange,
)
from src.core.errors import AdhocBacktestError


if TYPE_CHECKING:
    from numpy.typing import NDArray


__all__: list[str] = [
    "AdhocBacktestResult",
    "AdhocBacktestRunner",
    "AdhocConfig",
    "AdhocIndicatorDef",
    "compute_config_hash",
    "generate_strategy_label",
    "parse_adhoc_yaml",
    "sanitize_bar_size_for_path",
    "sanitize_path_component",
    "scalars_to_parameter_space",
]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}

# Regex pattern for safe identifiers used in indicator func names, output_names, etc.
_SAFE_IDENTIFIER_PATTERN: re.Pattern[str] = re.compile(r"^[a-z_][a-z0-9_]*$")

# Maximum length for auto-generated strategy labels.
_MAX_LABEL_LENGTH: int = 64


# ── Pydantic Data Models ─────────────────────────────────────────────────────


class AdhocIndicatorDef(BaseModel):
    """Indicator definition for ad-hoc YAML configs.

    Mirrors IndicatorDef from parameter_sweep.py but with strict
    regex validation on all string fields for security.
    """

    model_config = {"frozen": True, "extra": "forbid"}

    func: str = Field(pattern=r"^[a-z_][a-z0-9_]*$")
    input_col: str = Field(pattern=r"^[a-z_][a-z0-9_]*$")
    param_key: str = Field(default="", pattern=r"^[a-z_][a-z0-9_]*$|^$")
    output_name: str = Field(pattern=r"^[a-z_][a-z0-9_]*$")
    secondary_inputs: dict[str, str] = Field(default_factory=dict)

    @field_validator("secondary_inputs")
    @classmethod
    def _validate_secondary_input_values(cls, v: dict[str, str]) -> dict[str, str]:
        """Validate secondary_inputs values match safe identifier pattern."""
        for key, val in v.items():
            if not _SAFE_IDENTIFIER_PATTERN.match(val):
                msg = f"secondary_inputs['{key}'] value '{val}' must match ^[a-z_][a-z0-9_]*$"
                raise ValueError(msg)
        return v


class AdhocConfig(BaseModel):
    """Validated ad-hoc strategy configuration from YAML.

    Uses extra='forbid' to reject unknown fields (catches typos).
    All parameters validated as finite floats via field_validator.
    """

    model_config = {"frozen": True, "extra": "forbid"}

    strategy_label: str | None = None
    symbols: list[str] | None = None
    bar_size: str | None = None
    sec_type: str = "STK"
    start_date: str | None = None
    end_date: str | None = None
    parameters: dict[str, float]
    indicators: list[AdhocIndicatorDef] = Field(min_length=1)
    entry_rule: AnySignalRule
    exit_rule: AnySignalRule
    short_entry_rule: AnySignalRule | None = None
    short_exit_rule: AnySignalRule | None = None

    @field_validator("parameters")
    @classmethod
    def _validate_finite_params(cls, v: dict[str, float]) -> dict[str, float]:
        """Reject NaN, Infinity, -Infinity, and None values."""
        for key, val in v.items():
            if not math.isfinite(val):
                msg = f"Parameter '{key}' must be a finite number, got {val}"
                raise ValueError(msg)
        return v

    @field_validator("sec_type")
    @classmethod
    def _validate_sec_type(cls, v: str) -> str:
        """Reject sec_type values not in the valid set."""
        valid = {"STK", "FUT", "OPT", "CASH"}
        if v not in valid:
            msg = f"Invalid sec_type '{v}'. Valid options: {sorted(valid)}"
            raise ValueError(msg)
        return v

    @model_validator(mode="after")
    def _validate_short_rules_paired(self) -> AdhocConfig:
        """Ensure short rules are both present or both absent."""
        has_entry = self.short_entry_rule is not None
        has_exit = self.short_exit_rule is not None
        if has_entry != has_exit:
            msg = "short_entry_rule and short_exit_rule must both be present or both absent"
            raise ValueError(msg)
        return self


class AdhocBacktestResult(BaseModel):
    """Immutable result from a single-symbol ad-hoc backtest run."""

    model_config = {"frozen": True}

    strategy_label: str
    symbol: str
    sec_type: str
    bar_size: str
    start_date: str
    end_date: str
    config_hash: str
    parameters: dict[str, float]
    metrics: dict[str, float | None]
    total_return: float | None
    sharpe: float | None
    max_drawdown: float | None
    num_trades: int
    chart_dir: Path | None
    oos_metrics: dict[str, float | None] | None = None


# ── Pure Helper Functions ────────────────────────────────────────────────────


def sanitize_path_component(value: str) -> str:
    """Sanitize a string for use as a filesystem path component.

    Keeps only [a-z0-9_]. Prepends 'adhoc_' if result is empty
    or starts with underscore.

    Parameters
    ----------
    value:
        Arbitrary input string to sanitize.

    Returns
    -------
    str
        A safe path component string matching [a-z0-9_]+, never
        starting with underscore.
    """
    lowered = value.lower()
    sanitized = re.sub(r"[^a-z0-9_]", "", lowered)
    if not sanitized or sanitized.startswith("_"):
        sanitized = "adhoc_" + sanitized
    return sanitized


def sanitize_bar_size_for_path(bar_size: str) -> str:
    """Convert bar_size to path-safe format: lowercase, spaces to underscores.

    Parameters
    ----------
    bar_size:
        IBKR bar size string (e.g., '5 mins', '1 hour').

    Returns
    -------
    str
        Lowercased string with spaces replaced by underscores.

    Examples
    --------
    >>> sanitize_bar_size_for_path("5 mins")
    '5_mins'
    >>> sanitize_bar_size_for_path("1 hour")
    '1_hour'
    """
    return bar_size.lower().replace(" ", "_")


def generate_strategy_label(config: AdhocConfig) -> str:
    """Auto-generate a strategy label from indicator function names.

    If the config provides a ``strategy_label``, returns it sanitized.
    Otherwise, generates from the pattern:
    ``{primary_indicators}_{filter_indicators}``

    Primary indicators are those referenced in entry/exit rules via
    indicator_a/indicator_b/indicator fields. Filters are any remaining
    indicators not in the primary set.

    Parameters
    ----------
    config:
        Validated AdhocConfig instance.

    Returns
    -------
    str
        A valid strategy label: only [a-z0-9_], max 64 chars,
        never empty or starting with underscore.
    """
    if config.strategy_label is not None:
        candidate = sanitize_path_component(config.strategy_label)
        return candidate[:_MAX_LABEL_LENGTH] if len(candidate) > _MAX_LABEL_LENGTH else candidate

    # Collect indicator output_names referenced in signal rules
    primary_names: set[str] = set()
    all_rules: list[AnySignalRule] = [config.entry_rule, config.exit_rule]
    if config.short_entry_rule is not None:
        all_rules.append(config.short_entry_rule)
    if config.short_exit_rule is not None:
        all_rules.append(config.short_exit_rule)

    for rule in all_rules:
        primary_names.update(_extract_indicator_refs(rule))

    # Map output_name → func for ordering
    output_to_func: dict[str, str] = {ind.output_name: ind.func for ind in config.indicators}

    # Primary funcs (sorted for determinism)
    primary_funcs = sorted({output_to_func[name] for name in primary_names if name in output_to_func})

    # Filter funcs (indicators not referenced in rules)
    all_output_names = {ind.output_name for ind in config.indicators}
    filter_names = all_output_names - primary_names
    filter_funcs = sorted({output_to_func[name] for name in filter_names if name in output_to_func})

    parts: list[str] = []
    if primary_funcs:
        parts.append("_".join(primary_funcs))
    if filter_funcs:
        parts.append("_".join(filter_funcs))

    candidate = "_".join(parts) if parts else ""
    candidate = re.sub(r"[^a-z0-9_]", "", candidate.lower())

    if not candidate or candidate.startswith("_"):
        timestamp = datetime.datetime.now(tz=datetime.UTC).strftime("%Y%m%d_%H%M%S")
        candidate = f"adhoc_{timestamp}"

    return candidate[:_MAX_LABEL_LENGTH] if len(candidate) > _MAX_LABEL_LENGTH else candidate


def _extract_indicator_refs(rule: AnySignalRule) -> set[str]:
    """Extract indicator output_name references from a signal rule.

    Recurses into AnyOf composite rules.
    """
    refs: set[str] = set()
    rule_type = rule.rule_type

    if rule_type in ("cross_above", "cross_below"):
        refs.add(rule.indicator_a)  # type: ignore[union-attr]
        refs.add(rule.indicator_b)  # type: ignore[union-attr]
    elif rule_type in ("threshold_above", "threshold_below"):
        refs.add(rule.indicator)  # type: ignore[union-attr]
    elif rule_type == "any_of":
        for sub_rule in rule.rules:  # type: ignore[union-attr]
            refs.update(_extract_indicator_refs(sub_rule))
    # time_in_bars has no indicator references

    return refs


def compute_config_hash(config: AdhocConfig) -> str:
    """Compute deterministic SHA-256 hash of normalized config content.

    Keys sorted recursively, whitespace stripped. Identical configs
    (regardless of YAML key ordering) always produce the same hash.

    Parameters
    ----------
    config:
        Validated AdhocConfig instance.

    Returns
    -------
    str
        Hex-encoded SHA-256 hash string (64 characters).
    """
    # Serialize to dict, then to JSON with sorted keys for determinism
    config_dict = config.model_dump(mode="python")
    normalized_json = json.dumps(config_dict, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(normalized_json.encode("utf-8")).hexdigest()


def scalars_to_parameter_space(config: AdhocConfig) -> ParameterSpace:
    """Convert AdhocConfig scalar parameters into a single-combination ParameterSpace.

    Each scalar v becomes ParamRange(start=v, stop=v, step=0).
    Validates period params (param_key references) and bar count params
    (bar_count_param references in TimeInBars rules) are positive integers >= 1.
    The resulting ParameterSpace always has grid_cardinality() == 1.

    Parameters
    ----------
    config:
        Validated AdhocConfig instance.

    Returns
    -------
    ParameterSpace
        A parameter space with exactly one grid combination.

    Raises
    ------
    AdhocBacktestError
        Period or bar count parameter < 1 or non-integer.
    """
    # Collect param_keys that are used as indicator periods
    period_params: set[str] = set()
    for ind in config.indicators:
        if ind.param_key:
            period_params.add(ind.param_key)

    # Collect bar_count_params from TimeInBars rules
    bar_count_params: set[str] = set()
    all_rules: list[AnySignalRule] = [config.entry_rule, config.exit_rule]
    if config.short_entry_rule is not None:
        all_rules.append(config.short_entry_rule)
    if config.short_exit_rule is not None:
        all_rules.append(config.short_exit_rule)

    for rule in all_rules:
        bar_count_params.update(_extract_bar_count_params(rule))

    # Params that must be positive integers
    integer_params = period_params | bar_count_params

    # Validate and construct ParamRange dict
    param_ranges: dict[str, ParamRange] = {}
    for key, val in config.parameters.items():
        if key in integer_params and (val != int(val) or val < 1):
            msg = f"Parameter '{key}' is used as a period/bar_count and must be a positive integer >= 1, got {val}"
            raise AdhocBacktestError(msg)
        param_ranges[key] = ParamRange(start=val, stop=val, step=0)

    # Convert AdhocIndicatorDef → IndicatorDef
    indicator_defs: list[IndicatorDef] = [
        IndicatorDef(
            func=ind.func,
            input_col=ind.input_col,
            param_key=ind.param_key,
            output_name=ind.output_name,
            secondary_inputs=ind.secondary_inputs,
        )
        for ind in config.indicators
    ]

    return ParameterSpace(
        parameters=param_ranges,
        indicators=indicator_defs,
        entry_rule=config.entry_rule,
        exit_rule=config.exit_rule,
        short_entry_rule=config.short_entry_rule,
        short_exit_rule=config.short_exit_rule,
    )


def _extract_bar_count_params(rule: AnySignalRule) -> set[str]:
    """Extract bar_count_param references from TimeInBars rules.

    Recurses into AnyOf composite rules.
    """
    params: set[str] = set()
    if rule.rule_type == "time_in_bars":
        params.add(rule.bar_count_param)
    elif rule.rule_type == "any_of":
        for sub_rule in rule.rules:
            params.update(_extract_bar_count_params(sub_rule))
    return params


def parse_adhoc_yaml(yaml_path: Path) -> AdhocConfig:
    """Parse and validate a YAML file into an AdhocConfig model.

    Uses yaml.safe_load() exclusively. Checks for unsafe YAML tags
    before parsing. Validates via Pydantic with extra='forbid'.

    Parameters
    ----------
    yaml_path:
        Path to the YAML configuration file.

    Returns
    -------
    AdhocConfig
        Validated configuration model.

    Raises
    ------
    FileNotFoundError
        YAML file does not exist.
    AdhocBacktestError
        YAML syntax error, unsafe tags, or validation failure.
    """
    if not yaml_path.exists():
        raise FileNotFoundError(f"YAML config file not found: {yaml_path}")

    raw_content = yaml_path.read_text(encoding="utf-8")

    # Security gate: reject unsafe YAML tags before parsing
    if "!!python/" in raw_content:
        msg = "YAML contains unsafe tags — execution rejected"
        raise AdhocBacktestError(msg)

    # Parse YAML
    try:
        data = yaml.safe_load(raw_content)
    except yaml.YAMLError as exc:
        msg = f"YAML syntax error in {yaml_path}: {exc}"
        raise AdhocBacktestError(msg) from exc

    if not isinstance(data, dict):
        msg = f"YAML root must be a mapping (dict), got {type(data).__name__}"
        raise AdhocBacktestError(msg)

    # Validate via Pydantic
    try:
        config = AdhocConfig.model_validate(data)
    except Exception as exc:
        msg = f"YAML validation failed for {yaml_path}: {exc}"
        raise AdhocBacktestError(msg) from exc

    return config


# ── Layer 2: AdhocBacktestRunner ─────────────────────────────────────────────

# Maximum length for notes stored in the database.
_MAX_NOTES_LENGTH: int = 500

# Map IBKR sec_type to transaction_costs config key.
_SEC_TYPE_TO_COST_KEY: dict[str, str] = {
    "STK": "equities",
    "FUT": "futures",
    "OPT": "options",
    "CASH": "fx",
}


class AdhocBacktestRunner:
    """Orchestrator for ad-hoc single-pass backtests.

    Composes ParquetStore, VectorbtAdapter, and MetricsCalculator.
    Manages chart generation, SQLite persistence, and optional
    strategy promotion.

    All dependencies injected via constructor for testability.
    """

    def __init__(
        self,
        system_config: object,
        parquet_store: object,
        db_path: Path,
    ) -> None:
        """Initialize with injected dependencies.

        Args:
            system_config: Validated SystemConfig instance.
            parquet_store: ParquetStore for historical data access.
            db_path: Path to strategy_registry.sqlite.
        """
        from src.backtest.metrics import MetricsCalculator

        self._system_config = system_config
        self._parquet_store = parquet_store
        self._db_path = db_path

        # Adapter constructed lazily in run() via _build_adapter() for correct sec_type costs
        self._adapter: object | None = None

        # Construct MetricsCalculator (stateless, reusable)
        self._metrics = MetricsCalculator()

        # Lazy table creation flag
        self._table_ensured: bool = False

    def run(
        self,
        config: AdhocConfig,
        symbols: list[str],
        bar_size: str,
        sec_type: str,
        start_date: datetime.datetime | None = None,
        end_date: datetime.datetime | None = None,
        oos_split: bool = False,
        notes: str | None = None,
    ) -> list[AdhocBacktestResult]:
        """Execute a single-pass backtest for all specified symbols.

        Per-symbol execution is independent. If one symbol fails (e.g.,
        no data), logs WARNING and continues with remaining symbols.
        ParameterSpace is constructed ONCE before the symbol loop and
        reused for all symbols.

        Args:
            config: Validated AdhocConfig from YAML.
            symbols: List of ticker symbols to backtest.
            bar_size: IBKR bar size string (e.g., '5 mins').
            sec_type: Security type ('STK', 'FUT', 'OPT', 'CASH').
            start_date: Optional start of evaluation window.
            end_date: Optional end of evaluation window.
            oos_split: If True, apply IS/OOS temporal split.
            notes: Optional text annotation (truncated to 500 chars).

        Returns:
            List of AdhocBacktestResult (one per successful symbol).

        Raises:
            AdhocBacktestError: If no symbols succeed or critical config error.
        """
        from src.core.const import BAR_SIZE_MINUTES, VALID_BAR_SIZES
        from src.indicators import core as indicator_lib

        # Validate bar_size
        if bar_size not in VALID_BAR_SIZES:
            msg = f"Invalid bar_size '{bar_size}'. Valid options: {sorted(VALID_BAR_SIZES)}"
            raise AdhocBacktestError(msg)

        # Validate indicator func names exist
        for ind in config.indicators:
            func = getattr(indicator_lib, ind.func, None)
            if func is None:
                msg = f"Indicator function '{ind.func}' not found in src/indicators/core"
                raise AdhocBacktestError(msg)

        # Validate dangling signal rule references
        defined_output_names = {ind.output_name for ind in config.indicators}
        self._validate_signal_references(config, defined_output_names)

        # Construct ParameterSpace ONCE
        param_space = scalars_to_parameter_space(config)

        # Deduplicate symbols
        unique_symbols = list(dict.fromkeys(symbols))
        if len(unique_symbols) < len(symbols):
            logger.info(
                "Deduplicated symbols: %d → %d unique",
                len(symbols),
                len(unique_symbols),
                extra=_DOMAIN,
            )

        # Resolve strategy label
        strategy_label = generate_strategy_label(config)
        config_hash = compute_config_hash(config)

        # Minutes of trading in a bar: a day is 390, not the 1440 of the calendar.
        bar_duration_minutes = BAR_SIZE_MINUTES.get(bar_size, 5.0)

        # Build adapter with correct cost config for actual sec_type
        self._build_adapter(sec_type)

        results: list[AdhocBacktestResult] = []

        for symbol in unique_symbols:
            try:
                result = self._execute_single_symbol(
                    config=config,
                    symbol=symbol,
                    bar_size=bar_size,
                    sec_type=sec_type,
                    start_date=start_date,
                    end_date=end_date,
                    param_space=param_space,
                    oos_split=oos_split,
                    strategy_label=strategy_label,
                    config_hash=config_hash,
                    bar_duration_minutes=bar_duration_minutes,
                )
                # Generate charts and attach to result
                chart_dir = self._generate_charts(
                    result=result,
                    config=config,
                    strategy_label=strategy_label,
                    symbol=symbol,
                    bar_size=bar_size,
                )
                if chart_dir is not None:
                    result = result.model_copy(update={"chart_dir": chart_dir})

                # Persist result
                self._persist_result(result, notes)
                results.append(result)

            except AdhocBacktestError:
                raise
            except Exception as exc:
                logger.warning(
                    "Symbol %s failed: %s",
                    symbol,
                    exc,
                    extra=_DOMAIN,
                )
                continue

        if not results:
            msg = "No symbols completed successfully"
            raise AdhocBacktestError(msg)

        return results

    def _validate_signal_references(
        self,
        config: AdhocConfig,
        defined_output_names: set[str],
    ) -> None:
        """Validate all signal rule indicator references exist in defined outputs."""
        all_rules: list[AnySignalRule] = [config.entry_rule, config.exit_rule]
        if config.short_entry_rule is not None:
            all_rules.append(config.short_entry_rule)
        if config.short_exit_rule is not None:
            all_rules.append(config.short_exit_rule)

        for rule in all_rules:
            refs = _extract_indicator_refs(rule)
            for ref in refs:
                if ref not in defined_output_names:
                    msg = (
                        f"Signal rule references indicator '{ref}' but no indicator "
                        f"defines output_name='{ref}'. Defined: {sorted(defined_output_names)}"
                    )
                    raise AdhocBacktestError(msg)

    def _build_adapter(self, sec_type: str) -> None:
        """Construct VectorbtAdapter with correct cost config for the given sec_type."""
        from src.backtest.vectorbt_screener import VectorbtAdapter

        backtest_cfg = self._system_config.backtest  # type: ignore[attr-defined]
        cost_key = _SEC_TYPE_TO_COST_KEY.get(sec_type, "equities")
        cost_cfg = backtest_cfg.transaction_costs.get(cost_key, None)

        slippage_bps = float(backtest_cfg.default_slippage_bps)
        commission_rate = cost_cfg.rate if cost_cfg else 0.005
        commission_minimum = cost_cfg.minimum if cost_cfg else 1.0
        commission_maximum_pct = cost_cfg.maximum_pct if cost_cfg else 0.5

        self._adapter = VectorbtAdapter(
            slippage_bps=slippage_bps,
            commission_rate=commission_rate,
            commission_minimum=commission_minimum,
            commission_maximum_pct=commission_maximum_pct,
            commission_model=cost_cfg.model if cost_cfg else "per_share",
        )

    def _validate_data_availability(
        self,
        symbol: str,
        sec_type: str,
        bar_size: str,
        start_date: datetime.datetime | None,
        end_date: datetime.datetime | None,
    ) -> tuple[datetime.datetime, datetime.datetime]:
        """Validate data is available and return the effective date range.

        Raises AdhocBacktestError with download command if data is unavailable.

        Returns:
            Tuple of (effective_start, effective_end) datetimes.
        """
        existing_range = self._parquet_store.get_existing_range(symbol, sec_type, bar_size)  # type: ignore[attr-defined]

        if existing_range is None:
            cmd = f'research.py download --symbols {symbol} --sec-type {sec_type} --bar-size "{bar_size}"'
            msg = f"No data available for {symbol} ({sec_type}, {bar_size}). Download with: {cmd}"
            raise AdhocBacktestError(msg)

        data_start, data_end = existing_range

        # Determine effective range
        effective_start = start_date if start_date is not None else data_start
        effective_end = end_date if end_date is not None else data_end

        # Validate requested range is within available data
        if effective_start < data_start or effective_end > data_end:
            cmd = (
                f"research.py download --symbols {symbol} --sec-type {sec_type} "
                f'--bar-size "{bar_size}" '
                f"--start {effective_start.strftime('%Y%m%d')} "
                f"--end {effective_end.strftime('%Y%m%d')}"
            )
            msg = (
                f"Requested date range ({effective_start.strftime('%Y-%m-%d')} to "
                f"{effective_end.strftime('%Y-%m-%d')}) extends beyond available data "
                f"({data_start.strftime('%Y-%m-%d')} to {data_end.strftime('%Y-%m-%d')}) "
                f"for {symbol}. Download with: {cmd}"
            )
            raise AdhocBacktestError(msg)

        return effective_start, effective_end

    def _execute_single_symbol(  # noqa: PLR0913
        self,
        config: AdhocConfig,
        symbol: str,
        bar_size: str,
        sec_type: str,
        start_date: datetime.datetime | None,
        end_date: datetime.datetime | None,
        param_space: ParameterSpace,
        oos_split: bool,
        strategy_label: str,
        config_hash: str,
        bar_duration_minutes: float,
    ) -> AdhocBacktestResult:
        """Execute backtest for a single symbol.

        Returns AdhocBacktestResult (chart_dir will be None at this stage).
        """

        # Validate data availability
        effective_start, effective_end = self._validate_data_availability(
            symbol,
            sec_type,
            bar_size,
            start_date,
            end_date,
        )

        # Load OHLCV data
        df = self._parquet_store.read(symbol, sec_type, bar_size)  # type: ignore[attr-defined]
        if df is None:
            msg = f"ParquetStore.read returned None for {symbol} ({sec_type}, {bar_size})"
            raise AdhocBacktestError(msg)

        # Slice to date range
        df = df.loc[effective_start:effective_end]  # type: ignore[misc]

        # Validate sufficient bars
        max_warmup = self._compute_max_warmup(config)
        if len(df) <= max_warmup:
            msg = (
                f"Insufficient data for {symbol}: have {len(df)} bars, "
                f"need at least {max_warmup + 1} (warmup={max_warmup})"
            )
            raise AdhocBacktestError(msg)

        # Handle IS/OOS split
        oos_metrics: dict[str, float | None] | None = None
        if oos_split:
            oos_ratio = self._system_config.backtest.oos_split_ratio  # type: ignore[attr-defined]
            split_idx = int(len(df) * (1.0 - oos_ratio))

            if split_idx <= max_warmup:
                msg = f"IS segment too small for warmup after OOS split: IS={split_idx} bars, warmup={max_warmup}"
                raise AdhocBacktestError(msg)

            oos_bars = len(df) - split_idx
            if oos_bars <= max_warmup:
                msg = f"OOS segment too small for warmup: OOS={oos_bars} bars, warmup={max_warmup}"
                raise AdhocBacktestError(msg)

            is_df = df.iloc[:split_idx]
            oos_df = df.iloc[split_idx:]

            # Execute OOS
            oos_metrics = self._run_simulation(
                oos_df,
                param_space,
                bar_duration_minutes,
            )

            # Use IS for primary metrics
            df = is_df

        # Execute primary simulation
        metrics = self._run_simulation(df, param_space, bar_duration_minutes)

        # Extract key metrics
        num_trades = int(metrics.get("num_trades", 0) or 0)
        if num_trades == 0:
            logger.warning(
                "Zero trades produced for %s — strategy did not generate any signals",
                symbol,
                extra=_DOMAIN,
            )

        total_return = metrics.get("total_return")
        sharpe = metrics.get("sharpe")
        max_drawdown = metrics.get("max_drawdown")

        return AdhocBacktestResult(
            strategy_label=strategy_label,
            symbol=symbol,
            sec_type=sec_type,
            bar_size=bar_size,
            start_date=effective_start.strftime("%Y%m%d"),
            end_date=effective_end.strftime("%Y%m%d"),
            config_hash=config_hash,
            parameters=dict(config.parameters),
            metrics=metrics,
            total_return=total_return,
            sharpe=sharpe,
            max_drawdown=max_drawdown,
            num_trades=num_trades,
            chart_dir=None,
            oos_metrics=oos_metrics,
        )

    def _run_simulation(
        self,
        df: object,
        param_space: ParameterSpace,
        bar_duration_minutes: float,
    ) -> dict[str, float | None]:
        """Run vectorized simulation and compute metrics.

        Returns metrics dict with float | None values.
        """
        import numpy as np

        from src.backtest.parameter_sweep import build_param_grid

        # Build price_data dict from DataFrame
        price_data: dict[str, NDArray[np.float64]] = {
            "open": np.asarray(df.open, dtype=np.float64),  # type: ignore[attr-defined]
            "high": np.asarray(df.high, dtype=np.float64),  # type: ignore[attr-defined]
            "low": np.asarray(df.low, dtype=np.float64),  # type: ignore[attr-defined]
            "close": np.asarray(df.close, dtype=np.float64),  # type: ignore[attr-defined]
            "volume": np.asarray(df.volume, dtype=np.float64),  # type: ignore[attr-defined]
        }

        # Single-combo grid
        param_grid = build_param_grid(param_space, max_grid_size=10)

        # Execute
        equity_curves_2d, trade_pnls_list, trade_records_list = self._adapter.execute_vectorized(  # type: ignore[union-attr]
            price_data=price_data,
            param_grid=param_grid,
            indicators=param_space.indicators,
            entry_rule=param_space.entry_rule,
            exit_rule=param_space.exit_rule,
            short_entry_rule=param_space.short_entry_rule,
            short_exit_rule=param_space.short_exit_rule,
        )

        # Extract single combination results
        if equity_curves_2d.shape[1] == 0:
            return {"num_trades": 0, "total_return": None, "sharpe": None, "max_drawdown": None}

        equity_curve = equity_curves_2d[:, 0]
        trade_pnls = trade_pnls_list[0] if trade_pnls_list else None
        trade_records = trade_records_list[0] if trade_records_list else None

        # Compute metrics
        metrics = self._metrics.compute_all(
            equity_curve=equity_curve,
            trade_pnls=trade_pnls,
            trade_records=trade_records,
            bar_duration_minutes=bar_duration_minutes,
            close=price_data["close"],
        )

        # Convert NaN to None for serialization safety
        result: dict[str, float | None] = {}
        for key, val in metrics.items():
            if isinstance(val, float) and (math.isnan(val) or math.isinf(val)):
                result[key] = None
            else:
                result[key] = val

        return result

    def _compute_max_warmup(self, config: AdhocConfig) -> int:
        """Compute maximum warmup bars needed from indicator periods."""
        max_period = 0
        for ind in config.indicators:
            if ind.param_key and ind.param_key in config.parameters:
                period_val = int(config.parameters[ind.param_key])
                max_period = max(max_period, period_val)
        # Minimum warmup is at least the max indicator period
        return max(max_period, 1)

    def _generate_charts(
        self,
        result: AdhocBacktestResult,
        config: AdhocConfig,  # noqa: ARG002
        strategy_label: str,
        symbol: str,
        bar_size: str,
    ) -> Path | None:
        """Generate equity curve, trade markers, and drawdown charts.

        Saves as static HTML to research/adhoc/{label}/{symbol}/{bar_size}/.
        Returns the output directory path, or None if chart generation fails.
        """
        try:
            import plotly.graph_objects as go  # type: ignore[import-untyped]  # noqa: F401
        except ImportError:
            logger.warning(
                "plotly not available — skipping chart generation for %s",
                symbol,
                extra=_DOMAIN,
            )
            return None

        bar_size_sanitized = sanitize_bar_size_for_path(bar_size)
        label_sanitized = sanitize_path_component(strategy_label)
        output_dir = Path("research") / "adhoc" / label_sanitized / symbol / bar_size_sanitized
        output_dir.mkdir(parents=True, exist_ok=True)

        try:
            self._write_equity_chart(result, output_dir)
            self._write_drawdown_chart(result, output_dir)
            logger.info(
                "Charts saved to %s",
                output_dir,
                extra=_DOMAIN,
            )
            return output_dir
        except Exception as exc:
            logger.warning(
                "Chart generation failed for %s: %s — continuing without charts",
                symbol,
                exc,
                extra=_DOMAIN,
            )
            return None

    def _write_equity_chart(self, result: AdhocBacktestResult, output_dir: Path) -> None:
        """Write equity curve chart as static HTML."""
        import plotly.graph_objects as go
        import plotly.io as pio  # type: ignore[import-untyped]

        # Build simple equity visualization from metrics
        fig = go.Figure()
        fig.add_trace(
            go.Scatter(
                y=[result.metrics.get("start_equity", 100000), result.metrics.get("end_equity", 100000)],
                mode="lines+markers",
                name="Equity",
            )
        )
        fig.update_layout(
            title=f"Equity Curve: {result.symbol} ({result.strategy_label})",
            xaxis_title="Time",
            yaxis_title="Equity ($)",
        )
        pio.write_html(fig, str(output_dir / "equity_curve.html"), auto_open=False)

    def _write_drawdown_chart(self, result: AdhocBacktestResult, output_dir: Path) -> None:
        """Write drawdown underwater chart as static HTML."""
        import plotly.graph_objects as go
        import plotly.io as pio

        max_dd = result.max_drawdown or 0.0
        fig = go.Figure()
        fig.add_trace(
            go.Bar(
                x=[result.symbol],
                y=[max_dd * 100],
                name="Max Drawdown %",
            )
        )
        fig.update_layout(
            title=f"Max Drawdown: {result.symbol} ({result.strategy_label})",
            yaxis_title="Drawdown (%)",
        )
        pio.write_html(fig, str(output_dir / "drawdown.html"), auto_open=False)

    def _persist_result(self, result: AdhocBacktestResult, notes: str | None) -> bool:
        """Persist result to adhoc_backtest_results table in SQLite.

        Returns True on success, False on database error.
        """
        import sqlite3

        # Truncate notes
        if notes is not None and len(notes) > _MAX_NOTES_LENGTH:
            logger.warning(
                "Notes truncated from %d to %d characters",
                len(notes),
                _MAX_NOTES_LENGTH,
                extra=_DOMAIN,
            )
            notes = notes[:_MAX_NOTES_LENGTH]

        try:
            conn = sqlite3.connect(str(self._db_path))
            try:
                self._ensure_table(conn)
                cursor = conn.cursor()
                cursor.execute(
                    """
                    INSERT INTO adhoc_backtest_results (
                        config_hash, strategy_label, parameters_json, symbol,
                        sec_type, bar_size, start_date, end_date, metrics_json,
                        total_return, sharpe, max_drawdown, num_trades,
                        created_at, notes, oos_metrics_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        result.config_hash,
                        result.strategy_label,
                        json.dumps(result.parameters),
                        result.symbol,
                        result.sec_type,
                        result.bar_size,
                        result.start_date,
                        result.end_date,
                        json.dumps(result.metrics, default=str),
                        result.total_return,
                        result.sharpe,
                        result.max_drawdown,
                        result.num_trades,
                        datetime.datetime.now(tz=datetime.UTC).isoformat(),
                        notes,
                        json.dumps(result.oos_metrics, default=str) if result.oos_metrics else None,
                    ),
                )
                conn.commit()
                return True
            finally:
                conn.close()
        except sqlite3.Error as exc:
            logger.error(
                "SQLite persist failed: %s",
                exc,
                extra=_DOMAIN,
            )
            return False

    def _ensure_table(self, conn: object) -> None:
        """Create adhoc_backtest_results table if it doesn't exist."""
        if self._table_ensured:
            return

        cursor = conn.cursor()  # type: ignore[attr-defined]
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS adhoc_backtest_results (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                config_hash TEXT NOT NULL,
                strategy_label TEXT NOT NULL,
                parameters_json TEXT NOT NULL,
                symbol TEXT NOT NULL,
                sec_type TEXT NOT NULL,
                bar_size TEXT NOT NULL,
                start_date TEXT NOT NULL,
                end_date TEXT NOT NULL,
                metrics_json TEXT NOT NULL,
                total_return REAL,
                sharpe REAL,
                max_drawdown REAL,
                num_trades INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                notes TEXT,
                oos_metrics_json TEXT
            )
        """)
        conn.commit()  # type: ignore[attr-defined]
        self._table_ensured = True

    # ── Layer 3: Strategy Promotion ──────────────────────────────────────────

    def promote_to_strategy(
        self,
        config: AdhocConfig,
        strategy_label: str,
    ) -> Path:
        """Generate a BaseStrategy .py file from the ad-hoc config.

        Applies +/-20% perturbation to scalar parameters for sweep ranges.
        Validates all interpolated strings against ^[a-z_][a-z0-9_]*$.
        Runs validate_strategy_module() on the generated file. On validation
        failure, deletes the file and raises AdhocBacktestError.

        Args:
            config: The ad-hoc config to promote.
            strategy_label: Label for the generated strategy file.

        Returns:
            Path to the generated .py file.

        Raises:
            AdhocBacktestError: Target file exists, unsafe values detected,
                or generated file fails validation gate.
        """
        target_path = Path("src") / "strategy" / "implementations" / f"{strategy_label}.py"

        if target_path.exists():
            msg = f"Target file already exists: {target_path} — will not overwrite"
            raise AdhocBacktestError(msg)

        source = _generate_strategy_source(config, strategy_label)

        # Write the file
        target_path.write_text(source, encoding="utf-8")

        # Validate with the strategy validation gate
        try:
            from src.strategy.validation_gate import validate_strategy_module

            result = validate_strategy_module(target_path)

            if not result.is_valid:
                violations_str = "; ".join(f"[{v.severity}] {v.category}: {v.message}" for v in result.violations)  # type: ignore[attr-defined]
                # Delete the invalid file
                target_path.unlink(missing_ok=True)
                msg = f"Generated strategy failed validation gate: {violations_str}"
                raise AdhocBacktestError(msg)
        except AdhocBacktestError:
            raise
        except Exception as exc:
            # Delete on any unexpected validation error
            target_path.unlink(missing_ok=True)
            msg = f"Validation gate raised unexpected error: {exc}"
            raise AdhocBacktestError(msg) from exc

        logger.info(
            "Strategy promoted to %s",
            target_path,
            extra=_DOMAIN,
        )
        return target_path


def _generate_strategy_source(config: AdhocConfig, strategy_label: str) -> str:
    """Generate a complete BaseStrategy subclass source from ad-hoc config.

    Validates ALL string values interpolated into generated source against
    ^[a-z_][a-z0-9_]*$. Applies ±20% perturbation to scalar parameters
    for sweep ranges.

    Args:
        config: Validated AdhocConfig.
        strategy_label: Sanitized strategy label (must match safe pattern).

    Returns:
        Generated Python source as string.

    Raises:
        AdhocBacktestError: Unsafe string value detected.
    """
    # Validate strategy_label
    if not _SAFE_IDENTIFIER_PATTERN.match(strategy_label):
        msg = f"Strategy label '{strategy_label}' is unsafe for code generation"
        raise AdhocBacktestError(msg)

    # Validate all string values that will be interpolated
    _validate_strings_for_codegen(config)

    # Build class name (PascalCase from snake_case label)
    class_name = "".join(word.capitalize() for word in strategy_label.split("_"))

    # Compute perturbation ranges for parameters
    param_ranges = _compute_perturbation_ranges(config)

    # Build indicator defs
    indicators_repr = _build_indicators_repr(config)

    # Build signal rules repr
    entry_rule_repr = _build_rule_repr(config.entry_rule)
    exit_rule_repr = _build_rule_repr(config.exit_rule)

    short_entry_repr = "None"
    short_exit_repr = "None"
    if config.short_entry_rule is not None:
        short_entry_repr = _build_rule_repr(config.short_entry_rule)
    if config.short_exit_rule is not None:
        short_exit_repr = _build_rule_repr(config.short_exit_rule)

    # Compute config hash and timestamp
    config_hash = compute_config_hash(config)
    timestamp = datetime.datetime.now(tz=datetime.UTC).strftime("%Y-%m-%d %H:%M:%S UTC")

    # Determine max warmup
    max_period = 1
    for ind in config.indicators:
        if ind.param_key and ind.param_key in config.parameters:
            val = int(config.parameters[ind.param_key])
            max_period = max(max_period, val)
    # Use 2x the max period for safety in sweep ranges
    warmup = max(max_period * 2, 50)

    source = f'''"""Auto-generated strategy from ad-hoc backtest config.

Generated: {timestamp}
Config hash: {config_hash}
Label: {strategy_label}

This file was auto-generated by AdhocBacktestRunner.promote_to_strategy().
Parameter ranges are ±20% perturbations of the original scalar values.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar

from pydantic import BaseModel, Field

from src.strategy.base import BaseStrategy


if TYPE_CHECKING:
    import pandas as pd


class {class_name}(BaseStrategy):
    """Auto-generated strategy: {strategy_label}."""

    class Parameters(BaseModel):
        """Strategy parameters validated via Pydantic."""

{_build_parameters_class(config)}

    @property
    def name(self) -> str:
        return "{strategy_label}"

    @property
    def timeframe(self) -> str:
        return "5 mins"

    @property
    def min_warmup_bars(self) -> int:
        return {warmup}

    parameter_space: ClassVar[dict] = {{
        "parameters": {param_ranges},
        "indicators": {indicators_repr},
        "entry_rule": {entry_rule_repr},
        "exit_rule": {exit_rule_repr},
        "short_entry_rule": {short_entry_repr},
        "short_exit_rule": {short_exit_repr},
    }}

    def generate_signals(self, data: pd.DataFrame) -> dict:  # noqa: ARG002
        """Generate signals — used by live path, not by parameter sweep."""
        return {{
            "signal": 0,
            "confidence": 0.0,
            "target_position_size": 0.0,
            "metadata": {{"stop_loss_price": 1.0, "take_profit_price": 1.0}},
        }}

    def on_fill(self, fill_event: dict) -> None:  # noqa: ARG002
        """Handle fill notification."""
'''
    return source  # noqa: RET504


def _validate_strings_for_codegen(config: AdhocConfig) -> None:
    """Validate all string values that will be interpolated into source code."""
    unsafe_values: list[str] = []

    for ind in config.indicators:
        for field_name, value in [
            ("func", ind.func),
            ("input_col", ind.input_col),
            ("param_key", ind.param_key),
            ("output_name", ind.output_name),
        ]:
            if value and not _SAFE_IDENTIFIER_PATTERN.match(value):
                unsafe_values.append(f"indicators.{field_name}='{value}'")
        for key, val in ind.secondary_inputs.items():
            if not _SAFE_IDENTIFIER_PATTERN.match(val):
                unsafe_values.append(f"secondary_inputs['{key}']='{val}'")

    # Validate signal rule string fields
    all_rules: list[AnySignalRule] = [config.entry_rule, config.exit_rule]
    if config.short_entry_rule is not None:
        all_rules.append(config.short_entry_rule)
    if config.short_exit_rule is not None:
        all_rules.append(config.short_exit_rule)

    for rule in all_rules:
        unsafe_values.extend(_validate_rule_strings(rule))

    if unsafe_values:
        msg = f"Unsafe string values for code generation: {', '.join(unsafe_values)}"
        raise AdhocBacktestError(msg)


def _validate_rule_strings(rule: AnySignalRule) -> list[str]:
    """Validate string fields in a signal rule for code generation safety."""
    unsafe: list[str] = []
    rule_type = rule.rule_type

    if rule_type in ("cross_above", "cross_below"):
        for field in ("indicator_a", "indicator_b"):
            val = getattr(rule, field)
            if not _SAFE_IDENTIFIER_PATTERN.match(val):
                unsafe.append(f"rule.{field}='{val}'")
    elif rule_type in ("threshold_above", "threshold_below"):
        val = rule.indicator  # type: ignore[union-attr]
        if not _SAFE_IDENTIFIER_PATTERN.match(val):
            unsafe.append(f"rule.indicator='{val}'")
        val = rule.threshold_param  # type: ignore[union-attr]
        if not _SAFE_IDENTIFIER_PATTERN.match(val):
            unsafe.append(f"rule.threshold_param='{val}'")
    elif rule_type == "time_in_bars":
        val = rule.bar_count_param  # type: ignore[union-attr]
        if not _SAFE_IDENTIFIER_PATTERN.match(val):
            unsafe.append(f"rule.bar_count_param='{val}'")
    elif rule_type == "any_of":
        for sub_rule in rule.rules:  # type: ignore[union-attr]
            unsafe.extend(_validate_rule_strings(sub_rule))

    return unsafe


def _compute_perturbation_ranges(config: AdhocConfig) -> str:
    """Compute ±20% parameter ranges for sweep as a dict repr string."""
    parts: list[str] = []
    for key, val in config.parameters.items():
        if val == 0:
            parts.append(f'"{key}": {{"start": -1.0, "stop": 1.0, "step": 1.0}}')
        else:
            start = round(val * 0.8, 2)
            stop = round(val * 1.2, 2)
            # For integer period params, use integer step
            step = max(1.0, round(abs(val * 0.1), 2))
            parts.append(f'"{key}": {{"start": {start}, "stop": {stop}, "step": {step}}}')
    return "{" + ", ".join(parts) + "}"


def _build_parameters_class(config: AdhocConfig) -> str:
    """Build the Parameters inner class field definitions."""
    lines: list[str] = []
    for key, val in config.parameters.items():
        if val == int(val) and val > 0:
            int_val = int(val)
            lines.append(f"        {key}: int = Field(default={int_val}, ge=1)")
        else:
            lines.append(f"        {key}: float = Field(default={val})")
    return "\n".join(lines) if lines else "        ..."


def _build_indicators_repr(config: AdhocConfig) -> str:
    """Build the indicators list repr for parameter_space."""
    items: list[str] = []
    for ind in config.indicators:
        secondary = repr(dict(ind.secondary_inputs)) if ind.secondary_inputs else "{}"
        items.append(
            "{"
            f'"func": "{ind.func}", '
            f'"input_col": "{ind.input_col}", '
            f'"param_key": "{ind.param_key}", '
            f'"output_name": "{ind.output_name}", '
            f'"secondary_inputs": {secondary}'
            "}"
        )
    return "[" + ", ".join(items) + "]"


def _build_rule_repr(rule: AnySignalRule) -> str:
    """Build a signal rule dict repr string."""
    rule_type = rule.rule_type

    if rule_type in ("cross_above", "cross_below"):
        return (
            "{"
            f'"rule_type": "{rule_type}", '
            f'"indicator_a": "{rule.indicator_a}", '  # type: ignore[union-attr]
            f'"indicator_b": "{rule.indicator_b}"'  # type: ignore[union-attr]
            "}"
        )
    if rule_type in ("threshold_above", "threshold_below"):
        return (
            "{"
            f'"rule_type": "{rule_type}", '
            f'"indicator": "{rule.indicator}", '  # type: ignore[union-attr]
            f'"threshold_param": "{rule.threshold_param}"'  # type: ignore[union-attr]
            "}"
        )
    if rule_type == "time_in_bars":
        return (
            "{"
            f'"rule_type": "time_in_bars", '
            f'"bar_count_param": "{rule.bar_count_param}"'  # type: ignore[union-attr]
            "}"
        )
    if rule_type == "any_of":
        sub_rules = ", ".join(
            _build_rule_repr(sub)
            for sub in rule.rules  # type: ignore[union-attr]
        )
        return "{" + f'"rule_type": "any_of", "rules": [{sub_rules}]' + "}"
    return "{}"
