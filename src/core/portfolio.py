"""The portfolio file of an account: which releases trade, in which order, with how much, and the limits.

It holds what changes in daily use. All else stays in the hand-written config
file, which names it in ``storage.portfolio_file``. ``with_portfolio()`` puts
its values where the rest of Atlas reads them: ``execution.strategies``,
``capital.strategy_weights``, ``drift.strategies``, ``promotion.strategies``, ``risk`` and ``notifications.muted_events``. A setting
that stands in both files is refused, because then nobody could tell which one counts.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import yaml  # type: ignore[import-untyped]
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

from src.core.const import NAME_MAX_LENGTH, NAME_PATTERN
from src.core.errors import ConfigurationError


if TYPE_CHECKING:
    from collections.abc import Hashable


__all__: list[str] = [
    "LIMITS",
    "DriftRule",
    "LiveStart",
    "Portfolio",
    "PortfolioEntry",
    "parse_portfolio",
    "read_portfolio",
    "with_portfolio",
]

LIMITS: tuple[str, ...] = (
    "initial_equity",
    "daily_loss_limit",
    "kill_switch_max_drawdown_pct",
    "max_position_size",
    "per_strategy_max_notional",
    "per_strategy_max_contracts",
    "concentration_limit_pct",
    "max_currency_exposure_pct",
    "entry_collar_pct",
)
"""Settings of ``risk`` that the file may hold. Code reads each of them, and they hold for the whole account."""


class DriftRule(BaseModel):
    """What follows when one strategy differs from its backtest (R103)."""

    model_config = {"frozen": True, "extra": "forbid"}

    drift_action: Literal["alert", "automatic"] = "alert"
    """``alert`` only asks the operator. ``automatic`` also halves new positions, then pauses."""
    pause_at_fall_pct: float | None = Field(default=None, gt=0, lt=100, allow_inf_nan=False)
    """An automatic strategy pauses at this fall already, if it is less than the one of ``drift.act_share``."""

    @model_validator(mode="after")
    def _only_if_automatic(self) -> DriftRule:
        if self.pause_at_fall_pct is not None and self.drift_action != "automatic":
            msg = "pause_at_fall_pct has an effect only with drift_action: automatic"
            raise ValueError(msg)
        return self


class LiveStart(BaseModel):
    """How one strategy starts in the live account (R81). It has no meaning in another account."""

    model_config = {"frozen": True, "extra": "forbid"}

    start_share: float | None = Field(default=None, gt=0, le=1, strict=True, allow_inf_nan=False)
    """The share of its weight that a new release trades at first. ``None``: ``promotion.live_start_share``."""
    matching_trades: int | None = Field(default=None, ge=1, strict=True)
    """Matching trades before the full weight is offered. ``None``: ``promotion.live_matching_trades``."""
    full_weight_release: str | None = None
    """The release that trades the full weight, as the operator confirmed. Any other one starts small."""


class PortfolioEntry(DriftRule, LiveStart):
    """What an account decides about one release. All else about it is part of the release."""

    weight: float = Field(gt=0, le=1, strict=True, allow_inf_nan=False)
    """Share of the equity that it works with."""

    @property
    def drift_rule(self) -> dict[str, Any]:
        """Its settings for the drift check, as ``DriftConfig`` takes them."""
        return self.model_dump(include=set(DriftRule.model_fields))

    @property
    def live_start(self) -> dict[str, Any]:
        """How it starts in the live account, as ``PromotionConfig`` takes it. Empty without a value of its own."""
        return self.model_dump(include=set(LiveStart.model_fields), exclude_none=True)


class Portfolio(BaseModel):
    """What the file may contain. ``SystemConfig`` checks the values of the limits."""

    model_config = {"frozen": True, "extra": "forbid"}

    strategies: dict[str, PortfolioEntry] = Field(default_factory=dict)
    """By name of the release. The first ones get what is left of a shared limit."""
    risk: dict[str, Any] = Field(default_factory=dict)
    muted_events: list[str] | None = None
    """Alerts that are not sent, by name. ``None``: the config file says it."""

    @field_validator("strategies", "risk", mode="before")
    @classmethod
    def _empty_section(cls, value: Any) -> Any:
        return {} if value is None else value

    @field_validator("strategies")
    @classmethod
    def _known_form_of_names(cls, value: dict[str, PortfolioEntry]) -> dict[str, PortfolioEntry]:
        if wrong := [name for name in value if len(name) > NAME_MAX_LENGTH or not NAME_PATTERN.match(name)]:
            msg = f"not a name of a release: {', '.join(wrong)}"
            raise ValueError(msg)
        return value

    @field_validator("risk")
    @classmethod
    def _known_limits(cls, value: dict[str, Any]) -> dict[str, Any]:
        if foreign := [name for name in value if name not in LIMITS]:
            msg = f"{', '.join(foreign)} cannot be set here. It may hold {', '.join(LIMITS)}"
            raise ValueError(msg)
        return value


class _NothingTwice(yaml.SafeLoader):  # type: ignore[misc]
    """YAML would silently take the last of two entries with one name."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Hashable, Any]:
        names = [self.construct_object(key, deep=deep) for key, _value in node.value]
        if twice := sorted({str(name) for name in names if names.count(name) > 1}):
            msg = f"{', '.join(twice)} stands there twice"
            raise yaml.constructor.ConstructorError(None, None, msg, node.start_mark)
        return super().construct_mapping(node, deep=deep)  # type: ignore[no-any-return]


def read_portfolio(path: Path) -> Portfolio:
    """Read and check the portfolio file. Raises ``ConfigurationError``, which names the file and the fault."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        msg = f"cannot read the portfolio file {path}: {exc}"
        raise ConfigurationError(msg) from exc
    return parse_portfolio(text, path)


def parse_portfolio(text: str, path: Path) -> Portfolio:
    """The content of a portfolio file, which *path* names in an error. Raises ``ConfigurationError``."""
    try:
        # A subclass of SafeLoader, so it builds only plain values.
        raw = yaml.load(text, Loader=_NothingTwice)  # noqa: S506
        return Portfolio.model_validate({} if raw is None else raw)
    except yaml.YAMLError as exc:
        msg = f"the portfolio file {path} is not valid YAML: {' '.join(str(exc).split())}"
    except ValidationError as exc:
        faults = "; ".join(f"{'.'.join(map(str, e['loc'])) or 'file'}: {e['msg']}" for e in exc.errors())
        msg = f"the portfolio file {path} is not valid. {faults}"
    raise ConfigurationError(msg)


def with_portfolio(raw: dict[str, Any], portfolio: Portfolio | None = None) -> dict[str, Any]:
    """The values of a config file, with those of the portfolio file that it names, or of *portfolio* in its place.

    Without ``storage.portfolio_file`` they stay as they are. Raises
    ``ConfigurationError`` if the file is wrong or a setting stands in both.
    """
    storage = raw.get("storage") if isinstance(raw, dict) else None
    name = storage.get("portfolio_file") if isinstance(storage, dict) else None
    if name is None:
        return raw
    path = Path(str(name)).resolve()
    portfolio = portfolio or read_portfolio(path)
    added: dict[str, dict[str, Any]] = {
        "execution": {"strategies": list(portfolio.strategies)},
        "capital": {"strategy_weights": {name: entry.weight for name, entry in portfolio.strategies.items()}},
        "risk": dict(portfolio.risk),
        "drift": {"strategies": {name: entry.drift_rule for name, entry in portfolio.strategies.items()}},
    }
    if starts := {name: entry.live_start for name, entry in portfolio.strategies.items() if entry.live_start}:
        added["promotion"] = {"strategies": starts}
    if portfolio.muted_events is not None:
        added["notifications"] = {"muted_events": portfolio.muted_events}
    sections = {section: raw.get(section) or {} for section in added}
    if both := [f"{section}.{key}" for section, values in added.items() for key in values if key in sections[section]]:
        msg = (
            f"{', '.join(both)}: this belongs in the portfolio file {path}, and also stands in the config file. "
            "Remove it from the config file, so that only one of them counts"
        )
        raise ConfigurationError(msg)
    return raw | {section: sections[section] | values for section, values in added.items()}
