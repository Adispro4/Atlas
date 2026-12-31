"""The smaller size with which a release starts in the live account, and when the full one is offered (R81).

``live.py`` trades the smaller size by itself until the portfolio file names the
release under ``full_weight_release``. Here is only what the pages say about it,
and what must be so before the operator may confirm the full weight.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import TYPE_CHECKING

from src.core.paper_evidence import compared


if TYPE_CHECKING:
    from pathlib import Path

    from src.core.config import SystemConfig
    from src.core.releases import Release
    from src.dashboard.settings import Account


__all__: list[str] = ["LiveStartState", "live_start"]


@dataclass(frozen=True)
class LiveStartState:
    """Where a release stands between its first live trade and its full weight."""

    full: bool
    """It trades its full weight."""
    weight: float
    """The full one."""
    traded: float
    """What it trades now."""
    trades: int = 0
    """Complete live trades that match the backtest, or rebalances."""
    trades_needed: int = 0
    missing: str | None = None
    """Why the full weight is not offered yet. ``None`` if it is."""


def live_start(account: Account, config: SystemConfig, release: Release, dashboard_db: Path) -> LiveStartState:
    """The state of *release*, which is in use in the live *account* with this *config*."""
    name = release.name
    weight = config.capital.strategy_weights.get(name, 0.0)
    if account.mode != "live" or config.promotion.full_weight(name, release.release_id):
        return LiveStartState(full=True, weight=weight, traded=weight)
    traded = config.traded_weight(name, release.release_id) or 0.0
    needed = config.promotion.matching_trades(name)
    try:
        found = compared(dashboard_db, account.mode, release)
    except (sqlite3.Error, ValueError, KeyError, TypeError) as exc:
        missing: str | None = f"the comparison with the backtest cannot be read: {exc}"
        return LiveStartState(full=False, weight=weight, traded=traded, trades_needed=needed, missing=missing)
    missing = None
    what = "rebalances" if release.form.kind == "universe" else "trades"
    if found.problem is not None:
        missing = f"the last comparison with the backtest is missing: {found.problem}"
    elif found.open_differences:
        one = found.open_differences == 1
        missing = f"{found.open_differences} difference{'' if one else 's'} from the backtest {'has' if one else 'have'} no explanation yet"
    elif found.trades < needed:
        missing = f"{found.trades} of {needed} live {what} match the backtest"
    return LiveStartState(False, weight, traded, found.trades, needed, missing)
