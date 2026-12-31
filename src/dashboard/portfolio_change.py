"""What a new version of a portfolio file would change, and what has to be so before it may be saved (R31, R32).

It only compares and refuses. ``portfolio_file.py`` writes.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from src.core.config import RiskConfig
from src.core.portfolio import LIMITS


if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from src.core.portfolio import Portfolio, PortfolioEntry


__all__: list[str] = ["LOSS_LIMITS", "PortfolioChange", "compare"]

LOSS_LIMITS: tuple[str, ...] = ("daily_loss_limit", "kill_switch_max_drawdown_pct")
"""Limits that end trading after a loss. A larger one needs a confirmation of its own."""


@dataclass(frozen=True)
class PortfolioChange:
    """The difference between two versions."""

    added: Sequence[str]
    removed: Sequence[str]
    entries: Mapping[str, tuple[PortfolioEntry, PortfolioEntry]]
    """Strategies of both versions whose weight or drift check changed: old and new."""
    limits: Mapping[str, tuple[Any, Any]]
    """Limits that changed: old and new. One that a version leaves out counts with its default."""
    reordered: bool
    muted: bool
    """Whether other alerts are switched off than before."""
    affected: Sequence[str]
    """Strategies of both versions that must be paused. A limit holds for all of them."""

    @property
    def anything(self) -> bool:
        return bool(self.added or self.removed or self.entries or self.limits or self.reordered or self.muted)

    @property
    def larger_losses(self) -> list[str]:
        """Loss limits that the new version loosens."""
        return [name for name in LOSS_LIMITS if name in self.limits and _larger(*self.limits[name])]


def compare(before: Portfolio, after: Portfolio) -> PortfolioChange:
    """What saving *after* in place of *before* changes."""
    both = [name for name in before.strategies if name in after.strategies]
    entries = {
        name: (before.strategies[name], after.strategies[name])
        for name in both
        if before.strategies[name] != after.strategies[name]
    }
    limits = {
        name: (_limit(before, name), _limit(after, name))
        for name in LIMITS
        if _limit(before, name) != _limit(after, name) or (name in before.risk) != (name in after.risk)
    }
    return PortfolioChange(
        added=[name for name in after.strategies if name not in before.strategies],
        removed=[name for name in before.strategies if name not in after.strategies],
        entries=entries,
        limits=limits,
        reordered=both != [name for name in after.strategies if name in before.strategies],
        muted=set(before.muted_events or ()) != set(after.muted_events or ()),
        affected=both if limits else list(entries),
    )


def _limit(portfolio: Portfolio, name: str) -> Any:
    return portfolio.risk.get(name, RiskConfig.model_fields[name].default)


def _larger(before: Any, after: Any) -> bool:
    """Whether *after* allows more. A value that is no number is refused later, by the check of the whole config."""
    try:
        return bool(after > before)
    except TypeError:
        return True
