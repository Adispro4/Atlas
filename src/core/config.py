"""Configuration loading with Pydantic validation.

Implements the fail-fast startup pattern: parse config.yaml,
resolve ${ENV_VAR} placeholders, validate via strict Pydantic models,
and terminate on any failure before network connections are established.
"""

import logging
import math
import os
import re
import sys
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, Field, field_validator, model_validator

from src.core.alerts import AlertEvent
from src.core.const import RANKING_MAX_LOOKBACK, RANKING_VALID_LOOKBACK_KEYS, RANKING_VALID_WEIGHT_KEYS
from src.core.contracts import EquityContract
from src.core.errors import ConfigurationError
from src.core.markets import LONDON, MARKETS, US, Market
from src.core.order_rules import StopEntryRule
from src.core.portfolio import DriftRule, LiveStart, with_portfolio
from src.core.precision import to_execution_decimal


__all__: list[str] = [
    "BacktestConfig",
    "BenchmarkSymbolConfig",
    "CapitalConfig",
    "CorrelationConfig",
    "CorrelationThresholdsConfig",
    "DataConfig",
    "DriftConfig",
    "ExecutionConfig",
    "IBKRConfig",
    "LLMConfig",
    "ListingConfig",
    "LoggingConfig",
    "NotificationsConfig",
    "PipelineConfig",
    "PortfolioRiskConfig",
    "PortfolioRiskOverrideConfig",
    "RiskConfig",
    "ShutdownConfig",
    "StorageConfig",
    "StrategyConfig",
    "StressTestConfig",
    "StressTestScenarioConfig",
    "StressTestThresholdsConfig",
    "SystemConfig",
    "TransactionCostConfig",
    "UniverseBracketOverrideConfig",
    "WinnerSelectionConfig",
    "load_and_validate_config",
    "resolve_config_path",
]

logger = logging.getLogger(__name__)

_ENV_VAR_PATTERN: re.Pattern[str] = re.compile(r"\$\{([^}]+)\}")
_DEFAULT_CONFIG_PATH: Path = Path("config/config.yaml")


# ─── Sub-Models (all frozen) ────────────────────────────────────────────────


class IBKRConfig(BaseModel):
    """IBKR connection parameters."""

    model_config = {"frozen": True}

    host: str = "127.0.0.1"
    port: int = Field(default=7497, ge=1, le=65535)
    client_id_live: int = Field(default=1, ge=0)
    client_id_paper: int = Field(default=2, ge=0)
    client_id_dry_run: int = Field(default=3, ge=0)
    client_id_research: int = Field(default=4, ge=0)
    heartbeat_timeout_sec: int = Field(default=10, ge=4)
    outbound_msg_rate_limit: int = Field(default=50, ge=1)
    trading_mode: Literal["live", "paper", "dry_run"] = "paper"
    daily_restart_window_start: str = Field(default="23:40", pattern=r"^\d{2}:\d{2}$")
    daily_restart_window_end: str = Field(default="00:05", pattern=r"^\d{2}:\d{2}$")
    daily_restart_tolerance_minutes: int = Field(default=10, ge=1, le=30)

    @model_validator(mode="after")
    def _validate_client_ids_distinct(self) -> "IBKRConfig":
        """Ensure that the client IDs of live, paper, dry run and research differ.

        IBKR refuses a second connection with the same ID, so research needs its
        own to download while Atlas trades.
        """
        ids: dict[str, int] = {
            "client_id_live": self.client_id_live,
            "client_id_paper": self.client_id_paper,
            "client_id_dry_run": self.client_id_dry_run,
            "client_id_research": self.client_id_research,
        }
        seen: dict[int, str] = {}
        for name, value in ids.items():
            if value in seen:
                msg = (
                    f"{seen[value]} ({value}) and {name} ({value}) must differ — "
                    f"each process needs a client ID of its own"
                )
                raise ValueError(msg)
            seen[value] = name
        return self

    @property
    def active_client_id(self) -> int:
        """Return the client ID for the active trading mode.

        Derived from ``trading_mode``: ``client_id_live`` for ``"live"``,
        ``client_id_paper`` for ``"paper"``, ``client_id_dry_run`` for
        ``"dry_run"``.
        """
        if self.trading_mode == "dry_run":
            return self.client_id_dry_run
        if self.trading_mode == "live":
            return self.client_id_live
        return self.client_id_paper


class StorageConfig(BaseModel):
    """File path configuration for all persistent storage."""

    model_config = {"frozen": True}

    historical_data_path: str = "./data/historical"
    strategy_registry_db: str = "./research/strategy_registry.sqlite"
    live_state_db: str = "./data/live_state.sqlite"
    audit_db: str = "./data/audit.sqlite"
    log_dir: str = "./logs"
    portfolio_file: str | None = None
    """Holds the strategies, their weights and the limits, see ``src/core/portfolio.py``. ``None``: this file does."""
    heartbeat_interval_sec: int = Field(default=30, ge=5, le=300)
    max_backup_count: int = Field(default=5, ge=1)


class PortfolioRiskOverrideConfig(BaseModel):
    """Per-strategy portfolio risk overrides.

    All fields are optional (``None`` means "inherit from global
    ``PortfolioRiskConfig``").  When a field is set, it takes
    precedence over the corresponding global value for the named
    strategy.
    """

    model_config = {"frozen": True}

    violation_policy: Literal["reject", "truncate", "warn"] | None = None
    max_position_weight_pct: float | None = Field(default=None, gt=0.0, le=100.0)
    max_sector_weight_pct: float | None = Field(default=None, gt=0.0, le=100.0)
    max_turnover_pct: float | None = Field(default=None, gt=0.0, le=200.0)
    max_new_positions: int | None = Field(default=None, ge=0, le=500)


class PortfolioRiskConfig(BaseModel):
    """Portfolio-level risk policy configuration.

    Controls weight caps, sector caps, turnover limits, and
    max-new-positions for universe strategies.  All checks
    default to disabled (sentinel values at their maximal bounds).

    ``strategy_overrides`` keys must match the strategy name
    pattern ``^[a-z][a-z0-9_]{0,63}$``.
    """

    model_config = {"frozen": True}

    violation_policy: Literal["reject", "truncate", "warn"] = "warn"
    max_position_weight_pct: float = Field(default=100.0, gt=0.0, le=100.0)
    max_sector_weight_pct: float = Field(default=100.0, gt=0.0, le=100.0)
    max_turnover_pct: float = Field(default=200.0, gt=0.0, le=200.0)
    max_new_positions: int = Field(default=500, ge=0, le=500)
    strategy_overrides: dict[str, PortfolioRiskOverrideConfig] = Field(default_factory=dict)

    _STRATEGY_NAME_RE: ClassVar[re.Pattern[str]] = re.compile(r"^[a-z][a-z0-9_]{0,63}$")

    @model_validator(mode="after")
    def _validate_override_keys(self) -> "PortfolioRiskConfig":
        """Reject strategy_overrides keys that don't match the name pattern."""
        for key in self.strategy_overrides:
            if not PortfolioRiskConfig._STRATEGY_NAME_RE.fullmatch(key):
                raise ValueError(
                    f"strategy_overrides key '{key}' does not match required pattern ^[a-z][a-z0-9_]{{0,63}}$"
                )
        return self


_AMOUNTS_IN_BASE_CURRENCY: tuple[str, ...] = (
    "initial_equity",
    "daily_loss_limit",
    "max_position_size",
    "per_strategy_max_notional",
    "margin_excess_liquidity_floor",
)
"""Settings of ``risk`` that are amounts of money."""


class RiskConfig(BaseModel):
    """Risk management thresholds. Amounts are in ``base_currency``."""

    model_config = {"frozen": True}

    base_currency: Literal["GBP", "USD"] = "GBP"
    """The base currency of the IBKR account. ``live.py`` compares them and does not start if they differ."""

    kill_switch_max_drawdown_pct: float = Field(default=5.0, gt=0, le=100)
    drawdown_reference: Literal["high_water_mark", "session_start"] = "high_water_mark"
    daily_drawdown_reference: Literal["session_start", "high_water_mark"] = "session_start"
    max_position_size: float = Field(default=50000, gt=0)
    daily_loss_limit: float = Field(default=10000, gt=0)
    per_strategy_max_notional: float = Field(default=25000, gt=0)
    per_strategy_max_contracts: int = Field(default=100, ge=1)
    max_currency_exposure_pct: float | None = Field(default=None, gt=0)
    """Largest exposure to one foreign currency as a share of the equity. ``None``: no limit, only shown."""
    concentration_limit_pct: float = Field(default=30.0, gt=0, le=100)
    margin_excess_liquidity_floor: float = Field(default=5000, ge=0)
    gap_scenario_action: Literal["flatten_and_halt", "alert_only"] = "flatten_and_halt"
    reconciliation_policy: Literal["halt_and_alert", "auto_adopt"] = "auto_adopt"
    initial_equity: float = Field(default=100_000.0, gt=0)
    price_cap_pct: float = Field(default=0.5, ge=0.1, le=5.0)
    entry_collar_pct: float = Field(default=2.0, ge=0.1, le=20.0)
    entry_stop_limit_pct: float | None = Field(default=2.0, ge=0.1, le=20.0)
    """How far beyond its level a stop entry may pay. ``None``: only the strategy's own prices count."""
    plain_stop_reserve_pct: float = Field(default=5.0, ge=0.0, le=50.0)
    """What the risk gate sets aside for a gap if a stop entry has no price limit."""
    liquidation_limit_steps_pct: list[Annotated[float, Field(ge=0.1, le=20.0)]] = Field(
        default=[1.0, 3.0, 5.0], min_length=1, max_length=5
    )
    portfolio: PortfolioRiskConfig = Field(default_factory=PortfolioRiskConfig)

    @property
    def stop_entries(self) -> StopEntryRule:
        """The rule for entries that wait for a level."""
        limit = self.entry_stop_limit_pct
        return StopEntryRule(
            limit_pct=to_execution_decimal(limit) if limit is not None else None,
            reserve_pct=to_execution_decimal(self.plain_stop_reserve_pct),
        )

    @property
    def amounts_left_out(self) -> list[str]:
        """Amounts that the config file does not name, so that nobody chose them. ``live.py`` needs them all."""
        return [name for name in _AMOUNTS_IN_BASE_CURRENCY if name not in self.model_fields_set]

    @model_validator(mode="before")
    @classmethod
    def _refuse_amounts_in_dollars(cls, values: Any) -> Any:
        """10,000 USD must not silently become 10,000 GBP."""
        old = [name for name in _AMOUNTS_IN_BASE_CURRENCY if isinstance(values, dict) and f"{name}_usd" in values]
        if old:
            msg = (
                f"Settings of risk were in dollars and now count in risk.base_currency. Convert these amounts and "
                f"remove _usd from their names: {', '.join(f'{name}_usd' for name in old)}"
            )
            raise ValueError(msg)
        return values


class CapitalConfig(BaseModel):
    """Capital allocation configuration."""

    model_config = {"frozen": True}

    allocation_model: str = "weighted"
    strategy_weights: dict[str, float] = Field(default_factory=dict)
    reservation_mode: str = "hard"

    @model_validator(mode="after")
    def _validate_weights_sum(self) -> "CapitalConfig":
        total = sum(self.strategy_weights.values())
        # In binary, weights that add up to exactly 1 can come to a little more.
        if total > 1.0 and sum(Decimal(str(weight)) for weight in self.strategy_weights.values()) > 1:
            raise ValueError(f"strategy_weights sum ({total:.4f}) exceeds 1.0")
        return self


class TransactionCostConfig(BaseModel):
    """Per-asset-class transaction cost model."""

    model_config = {"frozen": True}

    model: str = "per_share"
    rate: float = Field(default=0.005, ge=0)
    minimum: float = Field(default=1.0, ge=0)
    maximum_pct: float = Field(default=0.5, ge=0, le=100)


def _london_costs() -> dict[Literal["GBP", "USD"], TransactionCostConfig]:
    """IBKR's fixed prices for shares and ETFs in London with SmartRouting, per order.

    0.05% of the trade value, at least 3.00 GBP or 4.00 USD by the currency of
    the listing, without a maximum. Source:
    https://www.interactivebrokers.co.uk/en/pricing/commissions-stocks.php
    (read 30 December 2026). TWS quoted the same minimum for one VUAG and one
    CSPX that day. UK stamp duty on purchases of shares is not included; ETFs
    pay none.
    """
    return {
        "GBP": TransactionCostConfig(model="basis_points", rate=5.0, minimum=3.0, maximum_pct=0.0),
        "USD": TransactionCostConfig(model="basis_points", rate=5.0, minimum=4.0, maximum_pct=0.0),
    }


class BacktestConfig(BaseModel):
    """Backtesting engine configuration."""

    model_config = {"frozen": True}

    default_slippage_bps: int = Field(default=2, ge=0)
    end_of_data_haircut_pct: float = Field(default=0.0, ge=0.0, lt=100.0)
    """Portfolio simulator: how far below its last close a position closes whose data ends before the run."""
    short_borrow_pct: float = Field(default=1.0, ge=0.0, le=100.0)
    """Portfolio simulator: what borrowing shares for a short position costs a year, on their value."""
    transaction_cost_model: str = "tiered"
    oos_split_ratio: float = Field(default=0.3, gt=0, lt=1)
    data_split_method: str = "temporal"
    transaction_costs: dict[str, TransactionCostConfig] = Field(default_factory=dict)
    london_costs: dict[Literal["GBP", "USD"], TransactionCostConfig] = Field(default_factory=_london_costs)
    """Costs of symbols that ``execution.listings`` puts in London, by the currency of the listing."""
    evaluation_metrics: list[str] = Field(default_factory=lambda: ["zero_sharpe", "sharpe", "max_drawdown"])
    evaluator_thresholds: dict[str, float] = Field(
        default_factory=lambda: {
            "sharpe_degradation_limit": 0.35,
            "max_drawdown_ratio_limit": 1.5,
            "max_annualized_turnover": 12.0,
        }
    )
    universe_computation_timeout_sec: int | None = Field(default=120, ge=1)
    rebalance_fixed_cost_usd: float = Field(default=0.0, ge=0.0)
    promotion_min_trades: int = Field(default=1, ge=1)
    """Closed trades that a backtest needs before its strategy can be promoted."""
    least_neighbour_share: float = Field(default=0.6, gt=0, le=1)
    """A search flags numbers whose neighbours reach less than this share of the best Sharpe ratio."""
    walk_forward_windows: int = Field(default=5, ge=1, le=50)
    walk_forward_tuning_ratio: int = Field(default=3, ge=1, le=20)
    """How many times as long as a test window the tuning before it is."""
    walk_forward_fixed_start: bool = False
    """Whether every tuning window begins at the first day and grows."""
    least_confidence: float = Field(default=0.95, ge=0.5, lt=1)
    """Score that one version needs on unseen data. More versions raise it."""
    least_unseen_trades: int = Field(default=30, ge=1)
    search_processes: int | None = Field(default=None, ge=1, le=256)
    """Processes of a search. ``None``: one less than the cores, which is also the most."""
    most_yearly_turnover: float = Field(default=12.0, gt=0)
    """How often a universe strategy may exchange its whole capital in a year. 12 is once a month."""
    cash_rate_pct: float = Field(default=4.0, ge=0, allow_inf_nan=False)
    """Interest a year that cash is compared with."""

    @field_validator("london_costs")
    @classmethod
    def _validate_both_london_currencies(
        cls, v: dict[Literal["GBP", "USD"], TransactionCostConfig]
    ) -> dict[Literal["GBP", "USD"], TransactionCostConfig]:
        if set(v) != {"GBP", "USD"}:
            msg = "london_costs needs an entry for GBP and one for USD"
            raise ValueError(msg)
        return v

    @field_validator("evaluation_metrics")
    @classmethod
    def _validate_evaluation_metrics_not_empty(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError(
                "evaluation_metrics must contain at least one evaluator name; "
                "valid options include: 'zero_sharpe', 'sharpe', 'max_drawdown', 'turnover'"
            )
        return v


class LLMConfig(BaseModel):
    """LLM provider configuration."""

    model_config = {"frozen": True}

    provider: str = "generic"
    model: str = ""
    api_key_env_var: str = "LLM_API_KEY"
    max_refinement_iterations: int = Field(default=3, ge=1)


class StrategyConfig(BaseModel):
    """Strategy execution parameters."""

    model_config = {"frozen": True}

    computation_time_budget_ms: int = Field(default=100, ge=10)
    computation_time_budgets_ms: dict[str, int] = Field(
        default_factory=lambda: {
            "1 min": 50,
            "5 mins": 100,
            "15 mins": 200,
            "1 hour": 500,
            "4 hours": 1000,
            "1 day": 2000,
        }
    )
    budget_violation_warn_threshold: int = Field(default=1, ge=1)
    budget_violation_disable_threshold: int = Field(default=3, ge=1)

    @model_validator(mode="after")
    def _validate_budget_safety(self) -> "StrategyConfig":
        """Ensure each per-timeframe budget is < 10% of the timeframe interval."""
        timeframe_seconds: dict[str, int] = {
            "1 min": 60,
            "5 mins": 300,
            "15 mins": 900,
            "1 hour": 3600,
            "4 hours": 14400,
            "1 day": 86400,
        }
        min_budget_ms = 10
        for tf, budget in self.computation_time_budgets_ms.items():
            if budget < min_budget_ms:
                raise ValueError(f"Budget for '{tf}' must be >= {min_budget_ms}ms, got {budget}")
            tf_seconds = timeframe_seconds.get(tf)
            if tf_seconds is None:
                raise ValueError(
                    f"Unknown timeframe '{tf}' in computation_time_budgets_ms. "
                    f"Valid: {sorted(timeframe_seconds.keys())}"
                )
            max_budget = tf_seconds * 100  # 10% of interval in ms
            if budget > max_budget:
                raise ValueError(
                    f"Budget for '{tf}' ({budget}ms) exceeds 10% of interval ({tf_seconds}s = {max_budget}ms max)"
                )
        return self


class PromotionConfig(BaseModel):
    """What the paper step needs before a strategy may go live, and how it starts there (R23, R72, R81, R93).

    These settings belong to no release, so a change makes none count as changed.
    """

    model_config = {"frozen": True}

    paper_trading_days: int = Field(default=30, ge=1)
    """Trading days that paper needs at least."""
    paper_months: int = Field(default=3, ge=1, le=120)
    """Paper needs the trades that the backtest of the release makes on average in this many months."""
    paper_months_slow: int = Field(default=6, ge=1, le=120)
    """The same for a strategy that decides weekly or less often."""
    paper_least_trades: int = Field(default=3, ge=1)
    """Paper never needs fewer trades than this."""
    paper_most_trades: int = Field(default=30, ge=1)
    """Paper never needs more trades than this."""
    allow_live: bool = False
    """Whether a release may go live at all. Only the config of the live account counts, and only the operator
    changes it by hand."""
    live_start_share: float = Field(default=0.25, gt=0, le=1)
    """The share of its weight that a release trades at first in the live account."""
    live_matching_trades: int = Field(default=10, ge=1)
    """Live trades that must match the backtest before the full weight is offered."""
    strategies: dict[str, LiveStart] = Field(default_factory=dict)
    """Comes from the portfolio file."""

    @model_validator(mode="after")
    def _bounds_in_order(self) -> "PromotionConfig":
        if self.paper_most_trades < self.paper_least_trades:
            msg = "promotion.paper_most_trades must be at least promotion.paper_least_trades"
            raise ValueError(msg)
        return self

    def start_share(self, name: str) -> float:
        """The share of its weight with which a release of this name starts in the live account."""
        own = self.strategies.get(name)
        return self.live_start_share if own is None or own.start_share is None else own.start_share

    def matching_trades(self, name: str) -> int:
        """The live trades that must match before the full weight of this name is offered."""
        own = self.strategies.get(name)
        return self.live_matching_trades if own is None or own.matching_trades is None else own.matching_trades

    def full_weight(self, name: str, release_id: str) -> bool:
        """Whether the operator confirmed the full weight for exactly this release."""
        own = self.strategies.get(name)
        return own is not None and own.full_weight_release == release_id


class DriftConfig(BaseModel):
    """When a strategy differs so much from its backtest that it needs a look (R73)."""

    model_config = {"frozen": True}

    look_share: float = Field(default=0.20, gt=0, lt=1)
    """The first limit is the fall that this share of working strategies reaches in a year."""
    act_share: float = Field(default=0.01, gt=0, lt=1)
    """The same for the second limit."""
    strategies: dict[str, DriftRule] = Field(default_factory=dict)
    """Comes from the portfolio file."""

    @model_validator(mode="after")
    def _second_limit_is_rarer(self) -> "DriftConfig":
        if self.act_share >= self.look_share:
            msg = "drift.act_share must be less than drift.look_share"
            raise ValueError(msg)
        return self

    def rule(self, strategy: str) -> DriftRule:
        """What follows for *strategy*."""
        return self.strategies.get(strategy, DriftRule())


class LoggingConfig(BaseModel):
    """Logging configuration."""

    model_config = {"frozen": True}

    level: str = "INFO"
    retention_days: int = Field(default=90, ge=1, le=365)
    rotate_max_mb: int = Field(default=50, ge=1, le=1000)

    @field_validator("level")
    @classmethod
    def _validate_level(cls, v: str) -> str:
        if v.upper() not in ("DEBUG", "INFO", "WARNING", "ERROR"):
            raise ValueError(f"Invalid log level: '{v}'")
        return v.upper()


class NotificationsConfig(BaseModel):
    """Notification/alerting configuration."""

    model_config = {"frozen": True}

    telegram_bot_token_env_var: str = "TELEGRAM_BOT_TOKEN"  # noqa: S105
    telegram_chat_id: str = ""
    """Empty: ``TELEGRAM_CHAT_ID`` in ``.env`` is used."""
    muted_events: list[AlertEvent] = Field(default_factory=list)
    """Events that are not sent. Those of ``ALWAYS_SENT`` are sent even so."""


class ShutdownConfig(BaseModel):
    """Graceful shutdown configuration.

    Per-phase timeout fields define ceilings for each teardown phase.
    The ``model_validator`` rejects configs where the sum of phase
    timeouts exceeds ``total_budget_seconds`` (Req 13.3, 13.4).
    """

    model_config = {"frozen": True}

    mode: Literal["pause", "full"] = "full"
    leave_orders_on_exchange: bool = True

    phase1_timeout_seconds: int = Field(default=10, gt=0)
    phase2_timeout_seconds: int = Field(default=10, gt=0)
    phase3_timeout_seconds: int = Field(default=5, gt=0)
    phase4_timeout_seconds: int = Field(default=5, gt=0)
    total_budget_seconds: int = Field(default=30, gt=0)

    @model_validator(mode="after")
    def _validate_phase_sum(self) -> "ShutdownConfig":
        """Reject configs where the sum of phase timeouts exceeds the total budget."""
        phase_sum = (
            self.phase1_timeout_seconds
            + self.phase2_timeout_seconds
            + self.phase3_timeout_seconds
            + self.phase4_timeout_seconds
        )
        if phase_sum > self.total_budget_seconds:
            msg = f"Sum of phase timeouts ({phase_sum}s) exceeds total_budget_seconds ({self.total_budget_seconds}s)"
            raise ValueError(msg)
        return self


class UniverseBracketOverrideConfig(BaseModel):
    """Per-strategy bracket configuration override for universe strategies."""

    model_config = {"frozen": True}

    bracket_policy: Literal["exempt", "atr_bracket"]
    atr_period: int = Field(default=14, ge=2)
    stop_loss_atr_multiplier: float = Field(default=2.0, gt=0.0)
    take_profit_atr_multiplier: float = Field(default=3.0, gt=0.0)


class ListingConfig(BaseModel):
    """Where a stock or ETF is listed. The default is a US stock."""

    model_config = {"frozen": True, "extra": "forbid"}

    primary_exchange: str = ""
    """Listing exchange, such as ``LSEETF``. Outside the US, IBKR does not find a ticker without it."""
    currency: Literal["USD", "GBP"] = "USD"
    market: Literal["US", "LONDON"] = "US"
    """Whose hours and calendar count."""
    exposure: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")
    """The currency of what a fund holds, if it is not the one it is priced in: VUAG is priced in GBP and holds US shares."""

    group: str | None = Field(default=None, pattern=r"^[A-Z0-9_]{1,32}$")
    """Shared by listings that hold the same thing, such as all funds of the S&P 500. An account trades only one of them."""

    @property
    def exposure_currency(self) -> str:
        """The currency whose moves change the value of the holdings."""
        return self.exposure or self.currency

    @model_validator(mode="after")
    def _check(self) -> "ListingConfig":
        if self.market == "US" and self.currency != "USD":
            msg = "a listing in the market US must be in USD"
            raise ValueError(msg)
        if self.market != "US" and not self.primary_exchange:
            msg = f"a listing in the market {self.market} needs its primary_exchange"
            raise ValueError(msg)
        return self


class InstrumentConfig(BaseModel):
    """The stock or ETF that a single-symbol strategy trades, and how often it runs."""

    model_config = {"frozen": True, "extra": "forbid"}

    symbol: str = Field(min_length=1, max_length=10, pattern=r"^[A-Z0-9][A-Z0-9. ]*$")
    primary_exchange: str = ""
    """Listing exchange, such as ``NASDAQ``, ``NYSE`` or ``ARCA``. Needed if IBKR finds several matches."""
    schedule: Literal["daily", "weekly"] = "daily"


_HH_MM: re.Pattern[str] = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


class MarketTimes(BaseModel):
    """When strategies run before the open of a market, in its own time."""

    model_config = {"frozen": True, "extra": "forbid"}

    run: str
    """``HH:MM``. Daily and weekly strategies decide on the last close."""
    deadline: str
    """``HH:MM``. No strategy order for the open is sent after this. A missed run is skipped."""


class MarketsConfig(BaseModel):
    """The times of each market."""

    model_config = {"frozen": True, "extra": "forbid"}

    US: MarketTimes = MarketTimes(run="09:00", deadline="09:20")
    LONDON: MarketTimes = MarketTimes(run="07:15", deadline="07:45")

    def of(self, market: Market) -> MarketTimes:
        """The times of *market*."""
        times: MarketTimes = getattr(self, market.name)
        return times

    @model_validator(mode="after")
    def _check(self) -> "MarketsConfig":
        for market in (US, LONDON):
            times, key = self.of(market), f"execution.markets.{market.name}"
            for name, value in (("run", times.run), ("deadline", times.deadline)):
                if not _HH_MM.fullmatch(value):
                    raise ConfigurationError(f"{key}.{name} = '{value}' is not valid HH:MM (00:00-23:59)")
            if times.run >= times.deadline:
                raise ConfigurationError(f"{key}.run ('{times.run}') must be before its deadline ('{times.deadline}')")
            if times.deadline > (latest := market.latest_deadline.strftime("%H:%M")):
                raise ConfigurationError(
                    f"{key}.deadline ('{times.deadline}') must not be after {latest}, because exchanges stop taking "
                    "orders for the opening auction shortly after that"
                )
        return self


_MOVED_TIMES = {"daily_wake_time_et": "run", "order_submission_deadline_et": "deadline"}


class ExecutionConfig(BaseModel):
    """Order execution lifecycle configuration."""

    model_config = {"frozen": True}

    lifecycle_policy: Literal["market_close", "indefinite", "time_bound"] = "market_close"
    time_bound_default_seconds: int = Field(default=30, ge=1)

    # ── Dispatch mode fields (Feature 5.1) ───────────────────────────
    dispatch_mode: Literal["tick", "historical_wake"] = "tick"
    """Global default: ``"tick"`` (Mode A) or ``"historical_wake"`` (Mode B)."""

    strategy_dispatch_modes: dict[str, str] = Field(default_factory=dict)
    """Per-strategy dispatch mode overrides.  Keys are strategy names,
    values must be ``"tick"`` or ``"historical_wake"``.
    """

    strategies: list[str] = Field(default_factory=list)
    """Releases to trade, in the order in which they get capital. All else about them comes from the release."""

    instruments: dict[str, InstrumentConfig] = Field(default_factory=dict)
    """What each strategy trades. ``live.py`` takes it from the releases and refuses to start if a file sets it."""

    listings: dict[str, ListingConfig] = Field(default_factory=dict)
    """Symbols that are not plain US stocks. One ticker has one listing."""

    markets: MarketsConfig = MarketsConfig()

    mode_b_mtm_snapshots: bool = True
    """If *True*, Mode B fetches snapshot prices for mark-to-market.
    Falls back to the latest bar close if snapshot fails.
    """

    # ── Universe strategy fields (Feature 8.2) ───────────────────────
    universe_strategies: list[str] = Field(default_factory=list)
    """Those of ``strategies`` that trade a universe. Set by ``live.py``, like ``instruments``."""
    weekly_rebalance_day: int = Field(default=0, ge=0, le=4)
    eod_refresh_time_et: str = Field(default="16:30")
    eod_refresh_enabled: bool = True
    snapshot_failure_alert_threshold_pct: float = Field(default=0.0, ge=0.0, le=100.0)
    min_fresh_data_pct: float = Field(default=90.0, gt=0.0, le=100.0)
    universe_bracket_overrides: dict[str, UniverseBracketOverrideConfig] = Field(default_factory=dict)
    """For backtests, by strategy. In trading, the brackets of the release count."""
    eod_refresh_retry_time_et: str = Field(default="08:00")
    eod_refresh_retry_enabled: bool = True

    # ── Compiled regexes for universe field validation ────────────────
    _STRATEGY_NAME_RE: ClassVar[re.Pattern[str]] = re.compile(r"^[a-z][a-z0-9_]{0,63}$")

    def listing(self, symbol: str) -> ListingConfig:
        """Where *symbol* is listed: its own entry, or a US stock on the exchange its release names."""
        if symbol in self.listings:
            return self.listings[symbol]
        exchanges = (item.primary_exchange for item in self.instruments.values() if item.symbol == symbol)
        return ListingConfig(primary_exchange=next(filter(None, exchanges), ""))

    def market_of(self, symbol: str) -> Market:
        """Whose hours and holidays count for *symbol*."""
        return MARKETS[self.listing(symbol).market]

    def contract(self, symbol: str) -> EquityContract:
        """The contract of *symbol*. Every order and data request in trading uses this one."""
        listing = self.listing(symbol)
        return EquityContract(symbol=symbol, currency=listing.currency, primary_exchange=listing.primary_exchange)

    @model_validator(mode="before")
    @classmethod
    def _refuse_moved_times(cls, values: Any) -> Any:
        if isinstance(values, dict) and (old := sorted(_MOVED_TIMES.keys() & values.keys())):
            moves = ", ".join(f"execution.{name} is now execution.markets.US.{_MOVED_TIMES[name]}" for name in old)
            raise ConfigurationError(f"each market has its own times: {moves}")
        return values

    @model_validator(mode="after")
    def _validate_dispatch_modes(self) -> "ExecutionConfig":
        """Reject invalid dispatch mode values in per-strategy overrides."""
        _valid_modes = {"tick", "historical_wake"}
        for name, mode in self.strategy_dispatch_modes.items():
            if mode not in _valid_modes:
                msg = f"Invalid dispatch mode '{mode}' for strategy '{name}'. Must be one of {sorted(_valid_modes)}"
                raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _warn_orphan_dispatch_overrides(self) -> "ExecutionConfig":
        """Detect override keys for strategies not in the ``strategies`` list.

        Stores orphan keys as a frozen set on a private attribute for the
        dispatcher to log at startup.  Does NOT raise — orphans are a
        soft warning, not a hard error.
        """
        strategies_set = frozenset(self.strategies)
        orphans = frozenset(name for name in self.strategy_dispatch_modes if name not in strategies_set)
        # frozen model requires __setattr__ bypass
        object.__setattr__(self, "_orphan_dispatch_keys", orphans)
        return self

    @model_validator(mode="after")
    def _validate_universe_times(self) -> "ExecutionConfig":
        """Validate universe strategy time fields and strategy name format.

        Rules enforced:
        (d) The *_et time fields must match HH:MM 24-hour format.
        (e) Each universe_strategies name must be a valid snake_case identifier
            with no path separators.
        (b) eod_refresh_time_et must be strictly after the US deadline.
        (c) When eod_refresh_retry_enabled, eod_refresh_retry_time_et must be
            strictly before the US run.
        """
        # (d) HH:MM format validation
        time_fields = {
            "eod_refresh_time_et": self.eod_refresh_time_et,
            "eod_refresh_retry_time_et": self.eod_refresh_retry_time_et,
        }
        for field_name, value in time_fields.items():
            if not _HH_MM.fullmatch(value):
                raise ConfigurationError(f"execution.{field_name} = '{value}' is not valid HH:MM (00:00-23:59)")

        # (e) Strategy name validation
        for name in self.universe_strategies:
            if not ExecutionConfig._STRATEGY_NAME_RE.fullmatch(name):
                raise ConfigurationError(
                    f"execution.universe_strategies entry '{name}' is invalid: "
                    "must be lowercase alphanumeric + underscores, 1-64 chars, "
                    "no path separators"
                )

        # (b) EOD refresh must be strictly after deadline
        us = self.markets.US
        if self.eod_refresh_time_et <= us.deadline:
            raise ConfigurationError(
                f"execution.eod_refresh_time_et ('{self.eod_refresh_time_et}') "
                f"must be strictly after execution.markets.US.deadline ('{us.deadline}')"
            )

        # (c) When retry enabled, retry must be strictly before the run
        if self.eod_refresh_retry_enabled and self.eod_refresh_retry_time_et >= us.run:
            raise ConfigurationError(
                f"execution.eod_refresh_retry_time_et ('{self.eod_refresh_retry_time_et}') "
                f"must be strictly before execution.markets.US.run "
                f"('{us.run}') when eod_refresh_retry_enabled is True"
            )

        return self


class DataConfig(BaseModel):
    """Data ingestion configuration."""

    model_config = {"frozen": True}

    base_bar_interval: str = "5 mins"
    aggregation_targets: list[str] = Field(default_factory=list)

    max_daily_move_pct: float = Field(default=25.0, gt=0.0)
    """A daily bar further than this from the close before counts as wrong until Adam accepts it."""

    max_daily_move_pct_by_symbol: dict[str, Annotated[float, Field(gt=0.0)]] = Field(default_factory=dict)
    """Limits of single symbols that move more, or less, than others."""


class StressTestScenarioConfig(BaseModel):
    """A single named stress test scenario from config.yaml.

    Defines a reusable market environment (date range) that can be
    referenced by name in the ``research.py stress-test --scenario`` CLI.

    ``fail_action`` declares the CONSEQUENCE of a threshold breach for this
    scenario when run inside the research pipeline: ``"ABANDON"`` removes
    the candidate before the Zipline step, ``"ADVISORY"`` records a warning
    and lets the candidate continue. Whether a breach occurred is decided
    separately by ``PipelineConfig.stress_test_thresholds``. The default of
    ``"ADVISORY"`` keeps every pre-existing ``config.yaml`` valid and
    non-blocking.
    """

    model_config = {"frozen": True}

    name: str
    start: str
    end: str
    fail_action: Literal["ABANDON", "ADVISORY"] = "ADVISORY"

    @field_validator("name")
    @classmethod
    def _validate_name(cls, v: str) -> str:
        if not re.match(r"^[a-zA-Z0-9_ -]{1,128}$", v):
            raise ValueError(f"Scenario name must match ^[a-zA-Z0-9_ -]{{1,128}}$, got '{v}'")
        return v

    @model_validator(mode="after")
    def _validate_date_ordering(self) -> "StressTestScenarioConfig":
        if self.start >= self.end:
            raise ValueError(
                f"Scenario '{self.name}': start date '{self.start}' must be strictly before end date '{self.end}'"
            )
        return self


class StressTestConfig(BaseModel):
    """Cross-dataset stress testing configuration section.

    Defines reusable named scenarios for stress testing evaluated
    strategies against alternate market environments. An empty
    scenario list is valid (ad-hoc mode still works via CLI args).
    """

    model_config = {"frozen": True}

    scenarios: list[StressTestScenarioConfig] = Field(default_factory=list)

    @field_validator("scenarios")
    @classmethod
    def _validate_unique_scenario_names(cls, v: list[StressTestScenarioConfig]) -> list[StressTestScenarioConfig]:
        names: list[str] = [s.name for s in v]
        seen: set[str] = set()
        duplicates: list[str] = []
        for name in names:
            if name in seen:
                duplicates.append(name)
            seen.add(name)
        if duplicates:
            raise ValueError(f"Duplicate scenario names are not allowed: {sorted(set(duplicates))}")
        return v


class StressTestThresholdsConfig(BaseModel):
    """Catastrophic-collapse thresholds for research pipeline stress testing.

    These values decide WHETHER a stress scenario counts as a breach. The
    consequence of a breach comes from the scenario's own ``fail_action``,
    not from these values.
    """

    model_config = {"frozen": True}

    max_drawdown_floor: float = Field(default=-0.80, le=0.0)
    min_trades_per_scenario: int = Field(default=1, ge=0)
    equity_survival_floor: float = Field(default=0.30, gt=0.0, lt=1.0)


class WinnerSelectionConfig(BaseModel):
    """How the winning candidate is chosen among evaluation-passing candidates.

    STRUCTURAL validation only — this model deliberately knows nothing about
    ``src/backtest/``, because ``src/core/`` must never import from it (not
    even via a function-scoped deferred import, which import-linter's static
    AST traversal would still register as a real edge).

    ``metric`` is checked for shape here and for membership in the backtest
    metric registry by ``ResearchPipeline.__init__``; ``weights`` keys are
    checked for shape here and against the ``MetricWeights`` field set by
    ``ResearchPipeline.__init__``.
    """

    model_config = {"frozen": True}

    mode: Literal["single", "weighted", "composite_score"] = "weighted"
    metric: str = Field(default="sharpe", pattern=r"^[a-z][a-z0-9_]*$")
    weights: dict[str, float] = Field(default_factory=lambda: {"sharpe": 0.50, "calmar": 0.30, "max_drawdown": 0.20})

    @field_validator("weights")
    @classmethod
    def _validate_weights(cls, v: dict[str, float]) -> dict[str, float]:
        """Shape checks only: non-empty, key pattern, finite, non-negative, positive sum."""
        if not v:
            raise ValueError("winner_selection.weights must not be empty")
        for key, weight in v.items():
            if not re.match(r"^[a-z][a-z0-9_]*$", key):
                raise ValueError(f"winner_selection.weights key '{key}' must match ^[a-z][a-z0-9_]*$")
            if not math.isfinite(weight):
                raise ValueError(f"winner_selection.weights['{key}'] must be finite, got {weight}")
            if weight < 0.0:
                raise ValueError(f"winner_selection.weights['{key}'] must be >= 0.0, got {weight}")
        total = sum(v.values())
        if total <= 0.0:
            raise ValueError(f"winner_selection.weights must sum to a positive value, got {total}")
        return v


class PipelineConfig(BaseModel):
    """Research pipeline orchestration configuration (Feature 3.8)."""

    model_config = {"frozen": True}

    max_zipline_candidates: int = Field(default=5, ge=1, le=25)
    stress_test_thresholds: StressTestThresholdsConfig = Field(default_factory=StressTestThresholdsConfig)
    winner_selection: WinnerSelectionConfig = Field(default_factory=WinnerSelectionConfig)
    sqlite_retry_attempts: int = Field(default=3, ge=1, le=10)
    sqlite_retry_backoff_ms: int = Field(default=100, ge=0, le=5_000)


# ─── Correlation Config (Feature 3.9) ────────────────────────────────────────


class BenchmarkSymbolConfig(BaseModel):
    """A single benchmark symbol definition for correlation analysis.

    Each entry maps a human-readable benchmark name to a ParquetStore
    symbol and security type, used by ``CorrelationAnalyzer`` to load
    daily close prices for regime profiling.
    """

    model_config = {"frozen": True}

    name: str = Field(min_length=1, max_length=128)
    symbol: str = Field(min_length=1, max_length=20, pattern=r"^[A-Z0-9._]{1,20}$")
    sec_type: str = "STK"


class CorrelationThresholdsConfig(BaseModel):
    """Redundancy and diversification threshold configuration.

    ``diversification_ceiling`` must be strictly less than
    ``redundancy_floor`` — a gap between the two thresholds is mandatory
    so that a single correlation value is never simultaneously classified
    as both redundant and diversifying.
    """

    model_config = {"frozen": True}

    redundancy_floor: float = Field(default=0.70, ge=0.0, le=1.0)
    diversification_ceiling: float = Field(default=0.20, ge=0.0, le=1.0)

    @model_validator(mode="after")
    def _validate_threshold_ordering(self) -> "CorrelationThresholdsConfig":
        if self.diversification_ceiling >= self.redundancy_floor:
            raise ValueError(
                f"diversification_ceiling ({self.diversification_ceiling}) must be "
                f"strictly less than redundancy_floor ({self.redundancy_floor})"
            )
        return self


class CorrelationConfig(BaseModel):
    """Correlation & portfolio fit analysis configuration (Feature 3.9).

    Controls benchmark symbols, classification thresholds, comparison
    limits, and the dual-mode (OOS/full/both) computation strategy.
    An empty ``benchmark_symbols`` list signals use of default ETF proxies
    (SPY, QQQ, IWM, AGG, GLD) — the defaults live in business logic
    inside ``CorrelationAnalyzer``, not here.
    """

    model_config = {"frozen": True}

    benchmark_symbols: list[BenchmarkSymbolConfig] = Field(default_factory=list)
    thresholds: CorrelationThresholdsConfig = Field(default_factory=CorrelationThresholdsConfig)
    max_comparisons: int = Field(default=30, ge=1, le=100)
    mode: str = Field(default="both", pattern=r"^(oos|full|both)$")
    classification_basis: str = Field(default="oos", pattern=r"^(oos|full)$")

    @field_validator("benchmark_symbols")
    @classmethod
    def _validate_no_duplicate_symbols(cls, v: list[BenchmarkSymbolConfig]) -> list[BenchmarkSymbolConfig]:
        symbols: list[str] = [b.symbol for b in v]
        seen: set[str] = set()
        duplicates: list[str] = []
        for s in symbols:
            if s in seen:
                duplicates.append(s)
            seen.add(s)
        if duplicates:
            raise ValueError(f"Duplicate benchmark symbols: {sorted(set(duplicates))}")
        return v

    @model_validator(mode="after")
    def _validate_basis_compatible_with_mode(self) -> "CorrelationConfig":
        """Ensure classification_basis is computable under the chosen mode."""
        if self.mode == "oos" and self.classification_basis == "full":
            raise ValueError(
                "classification_basis='full' is incompatible with mode='oos' "
                "(full-period correlations are not computed in OOS-only mode)"
            )
        if self.mode == "full" and self.classification_basis == "oos":
            raise ValueError(
                "classification_basis='oos' is incompatible with mode='full' "
                "(OOS correlations are not computed in full-period-only mode)"
            )
        return self


# ─── Monitoring Config (Feature 9.2) ────────────────────────────────────────


class MonitoringConfig(BaseModel):
    """Position monitoring and operator API settings (Feature 9.2).

    Controls the periodic ``reqPositions()`` polling loop that detects
    external position changes, and the lightweight FastAPI server
    that hosts flatten/reduce endpoints.
    """

    model_config = {"frozen": True}

    position_poll_interval_sec: int = Field(default=30, ge=5, le=300)
    """Seconds between ``reqPositions()`` poll cycles (Req 1.1)."""

    position_monitor_enabled: bool = True
    """Master switch for the position monitor task (Req 1.4).
    Ignored when ``trading_mode == "dry_run"`` — monitor is always
    disabled in that mode regardless of this flag (Req 1.2).
    """

    api_port: int = Field(default=8421, ge=1024, le=65535)
    """TCP port for the operator position-management API server."""


class RankingConfig(BaseModel):
    """Entry priority ranking configuration (Feature 9.6).

    Controls the signal ranking engine that scores and sorts pending
    entry signals when multiple strategies compete for limited capital.
    Disabled by default - all signals submitted in arrival order.
    """

    model_config = {"frozen": True}

    enabled: bool = False
    """Master toggle. When false, all ranking bypassed (arrival-order submission)."""

    cross_strategy_enabled: bool = False
    """Tier 2 toggle. When true, strategies ordered by strategy_priority list."""

    universe_ranking_enabled: bool = False
    """Universe delta-order ranking toggle."""

    weights: dict[str, float] = Field(
        default_factory=lambda: {
            "momentum": 0.4,
            "strength": 0.3,
            "vol_adj_return": 0.3,
        },
    )
    """Component blend weights. Keys: "momentum", "strength", "vol_adj_return"."""

    lookback_periods: dict[str, int | float] = Field(
        default_factory=lambda: {
            "momentum_period": 14,
            "strength_rsi_period": 14,
            "strength_adx_period": 14,
            "vol_adj_atr_period": 14,
            "vol_adj_return_period": 14,
        },
    )
    """Per-component lookback periods. Validated as positive integers [1, 500]."""

    strategy_priority: list[str] = Field(default_factory=list)
    """Ordered strategy names for Tier 2 (descending priority). Empty = alphabetical."""

    # ── Class-level constants ────────────────────────────────────
    _STRATEGY_NAME_RE: ClassVar[re.Pattern[str]] = re.compile(r"^[a-z][a-z0-9_]*$")

    @model_validator(mode="after")
    def _validate_when_enabled(self) -> "RankingConfig":
        """Validate weights, lookbacks, and priority list when ranking is enabled.

        Only runs substantive validation when ``enabled=True`` (Req 10.3).
        When disabled, weights and lookbacks are irrelevant and unchecked.
        """
        if not self.enabled:
            return self
        self._check_weights()
        self._check_lookback_periods()
        self._check_strategy_priority()
        return self

    def _check_weights(self) -> None:
        """Validate weight keys and values: recognized, finite, non-negative."""
        for key in self.weights:
            if key not in RANKING_VALID_WEIGHT_KEYS:
                raise ConfigurationError(
                    f"ranking.weights contains unrecognized key '{key}'. "
                    f"Valid keys: {sorted(RANKING_VALID_WEIGHT_KEYS)}"
                )
        for key, val in self.weights.items():
            if not isinstance(val, int | float):
                raise ConfigurationError(f"ranking.weights.{key} must be numeric, got {type(val).__name__}")
            if not math.isfinite(val):
                raise ConfigurationError(f"ranking.weights.{key} = {val} is not finite")
            if val < 0:
                raise ConfigurationError(f"ranking.weights.{key} = {val} is negative")

    def _check_lookback_periods(self) -> None:
        """Validate lookback keys and values: recognized, integer, [1, 500]."""
        for key in self.lookback_periods:
            if key not in RANKING_VALID_LOOKBACK_KEYS:
                raise ConfigurationError(
                    f"ranking.lookback_periods contains unrecognized key '{key}'. "
                    f"Valid keys: {sorted(RANKING_VALID_LOOKBACK_KEYS)}"
                )
        for key, val in self.lookback_periods.items():
            if not isinstance(val, int) or isinstance(val, bool):
                raise ConfigurationError(f"ranking.lookback_periods.{key} = {val!r} is not an integer")
            if val < 1 or val > RANKING_MAX_LOOKBACK:
                raise ConfigurationError(
                    f"ranking.lookback_periods.{key} = {val} outside valid range [1, {RANKING_MAX_LOOKBACK}]"
                )

    def _check_strategy_priority(self) -> None:
        """Validate strategy_priority: name pattern and uniqueness."""
        seen: set[str] = set()
        for name in self.strategy_priority:
            if not RankingConfig._STRATEGY_NAME_RE.fullmatch(name):
                raise ConfigurationError(
                    f"ranking.strategy_priority entry '{name}' invalid: must match [a-z][a-z0-9_]*"
                )
            if name in seen:
                raise ConfigurationError(f"ranking.strategy_priority contains duplicate '{name}'")
            seen.add(name)


# ─── Root Model ──────────────────────────────────────────────────────────────


class SystemConfig(BaseModel):
    """Root configuration model. Immutable after validation.

    All sections validated atomically at startup. Any failure
    terminates the process before network connections are established.
    """

    model_config = {"frozen": True}

    ibkr: IBKRConfig = Field(default_factory=IBKRConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    risk: RiskConfig = Field(default_factory=RiskConfig)
    capital: CapitalConfig = Field(default_factory=CapitalConfig)
    backtest: BacktestConfig = Field(default_factory=BacktestConfig)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    strategy: StrategyConfig = Field(default_factory=StrategyConfig)
    drift: DriftConfig = Field(default_factory=DriftConfig)
    promotion: PromotionConfig = Field(default_factory=PromotionConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    notifications: NotificationsConfig = Field(default_factory=NotificationsConfig)
    shutdown: ShutdownConfig = Field(default_factory=ShutdownConfig)
    execution: ExecutionConfig = Field(default_factory=ExecutionConfig)
    data: DataConfig = Field(default_factory=DataConfig)
    stress_test: StressTestConfig = Field(default_factory=StressTestConfig)
    pipeline: PipelineConfig = Field(default_factory=PipelineConfig)
    correlation: CorrelationConfig = Field(default_factory=CorrelationConfig)
    monitoring: MonitoringConfig = Field(default_factory=MonitoringConfig)
    ranking: RankingConfig = Field(default_factory=RankingConfig)

    @model_validator(mode="after")
    def _warn_universe_strategy_weights(self) -> "SystemConfig":
        """Log WARNING for each universe strategy missing from capital.strategy_weights."""
        for name in self.execution.universe_strategies:
            if name not in self.capital.strategy_weights:
                logger.warning(
                    "[SYSTEM.CORE] Universe strategy '%s' has no entry in "
                    "capital.strategy_weights — it will receive zero capital allocation",
                    name,
                    extra={"domain": "[SYSTEM.CORE]"},
                )
        for key in self.risk.portfolio.strategy_overrides:
            if key not in {*self.execution.strategies, *self.execution.universe_strategies}:
                logger.warning(
                    "[SYSTEM.CORE] Portfolio risk override key '%s' has no matching "
                    "entry in execution.strategies — override will be unused",
                    key,
                    extra={"domain": "[SYSTEM.CORE]"},
                )
        return self

    def traded_weight(self, name: str, release_id: str) -> float | None:
        """The weight that a release trades, which is smaller at the start in the live account (R81).

        ``None`` if the configuration gives it no weight.
        """
        weight = self.capital.strategy_weights.get(name)
        if weight is None or self.ibkr.trading_mode != "live" or self.promotion.full_weight(name, release_id):
            return weight
        return weight * self.promotion.start_share(name)

    @model_validator(mode="after")
    def _live_start_only_when_live(self) -> "SystemConfig":
        if self.promotion.strategies and self.ibkr.trading_mode != "live":
            msg = (
                f"start_share, matching_trades and full_weight_release of {', '.join(self.promotion.strategies)} "
                "have an effect only in the live account. Remove them"
            )
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _validate_dry_run_path_isolation(self) -> "SystemConfig":
        """Fail-fast guard: dry run storage paths must not collide with live/paper defaults.

        Accidental path contamination (writing simulated fills into a live state DB)
        is a data integrity violation. Only checked when ``trading_mode == "dry_run"``.

        Requirements: 2.4, 10.1, EC-6 (dry-run-mode spec).
        """
        if self.ibkr.trading_mode != "dry_run":
            return self

        default_live_state = Path("./data/live_state.sqlite").resolve()
        default_audit = Path("./data/audit.sqlite").resolve()
        dry_run_state = Path(self.storage.live_state_db).resolve()
        dry_run_audit = Path(self.storage.audit_db).resolve()

        if dry_run_state == default_live_state:
            raise ConfigurationError(
                f"Dry run storage.live_state_db resolves to the default live/paper path "
                f"({default_live_state}). Use a distinct path (e.g. './data/dry_run_state.sqlite') "
                f"to prevent data contamination."
            )
        if dry_run_audit == default_audit:
            raise ConfigurationError(
                f"Dry run storage.audit_db resolves to the default live/paper path "
                f"({default_audit}). Use a distinct path (e.g. './data/dry_run_audit.sqlite') "
                f"to prevent data contamination."
            )
        return self


# ─── Config Loading ──────────────────────────────────────────────────────────


def _resolve_env_vars(obj: Any) -> Any:
    """Recursively resolve ${ENV_VAR} placeholders in string values.

    Raises ConfigurationError if a referenced env var is undefined.
    """
    if isinstance(obj, str):

        def _replacer(match: re.Match[str]) -> str:
            var_name = match.group(1)
            value = os.environ.get(var_name)
            if value is None:
                raise ConfigurationError(
                    f"Undefined environment variable '${{{var_name}}}' referenced in configuration"
                )
            return value

        return _ENV_VAR_PATTERN.sub(_replacer, obj)
    if isinstance(obj, dict):
        return {k: _resolve_env_vars(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_resolve_env_vars(item) for item in obj]
    return obj


def resolve_config_path(cli_path: str | None = None) -> Path:
    """Resolve the configuration file path using 3-tier hierarchy.

    Resolution order:
      1. cli_path parameter (from --config CLI flag) — highest priority
      2. CONFIG_PATH environment variable
      3. ./config/config.yaml relative to CWD (default)

    Parameters
    ----------
    cli_path : str | None
        Path provided via --config CLI argument. None if not specified.

    Returns
    -------
    Path
        Resolved absolute path to the configuration file.
    """
    if cli_path is not None:
        return Path(cli_path).resolve()

    env_path = os.environ.get("CONFIG_PATH")
    if env_path is not None:
        return Path(env_path).resolve()

    return (Path.cwd() / _DEFAULT_CONFIG_PATH).resolve()


def load_and_validate_config(config_path: Path) -> SystemConfig:
    """Load config.yaml and validate via Pydantic. Terminate on failure.

    This function MUST be called BEFORE any network socket is opened.
    Any validation error triggers immediate process termination.

    The config_path should be obtained from resolve_config_path() which
    implements the 3-tier resolution: --config > CONFIG_PATH > default.

    Parameters
    ----------
    config_path : Path
        Absolute or relative path to the YAML configuration file.

    Returns
    -------
    SystemConfig
        Validated, frozen configuration model.
    """
    # Load .env from CWD (silent if missing)
    load_dotenv(dotenv_path=Path.cwd() / ".env", override=False)

    # Read and parse YAML
    try:
        raw_text = config_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        logger.critical(
            "[SYSTEM.CORE] Configuration file not found: %s",
            config_path,
            extra={"domain": "[SYSTEM.CORE]"},
        )
        sys.exit(1)
    except OSError as exc:
        logger.critical(
            "[SYSTEM.CORE] Cannot read configuration file '%s': %s",
            config_path,
            exc,
            extra={"domain": "[SYSTEM.CORE]"},
        )
        sys.exit(1)

    try:
        raw = yaml.safe_load(raw_text)
    except yaml.YAMLError as exc:
        logger.critical(
            "[SYSTEM.CORE] YAML parse error in '%s': %s",
            config_path,
            exc,
            extra={"domain": "[SYSTEM.CORE]"},
        )
        sys.exit(1)

    if raw is None:
        raw = {}

    # Resolve ${ENV_VAR} placeholders, and add the strategies and limits of the portfolio file
    try:
        resolved = with_portfolio(_resolve_env_vars(raw))
    except ConfigurationError as exc:
        logger.critical(
            "[SYSTEM.CORE] Configuration validation FAILED: %s",
            exc,
            extra={"domain": "[SYSTEM.CORE]"},
        )
        sys.exit(1)

    # Validate via Pydantic
    try:
        config = SystemConfig.model_validate(resolved)
    except Exception as exc:
        logger.critical(
            "[SYSTEM.CORE] Configuration validation FAILED: %s",
            exc,
            extra={"domain": "[SYSTEM.CORE]"},
        )
        sys.exit(1)

    logger.info(
        "[SYSTEM.CORE] Configuration validated successfully from %s",
        config_path,
        extra={"domain": "[SYSTEM.CORE]"},
    )
    return config
