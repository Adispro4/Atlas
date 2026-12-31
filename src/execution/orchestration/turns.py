"""Who sends its orders first in the morning.

Strategies that trade the same symbol share the concentration limit, and all of
them share a limit on foreign currencies if there is one. The order of the
portfolio file says who gets what is left of such a limit. Single-symbol and
universe strategies run side by side, and bars can be late, so a strategy waits
here for those before it. The strategy backtest goes through its list in the
same way.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from src.core.waiting import sleep_or_stop


if TYPE_CHECKING:
    import asyncio
    from collections.abc import Container, Iterable, Mapping
    from datetime import date

    from src.core.config import SystemConfig
    from src.execution.orchestration.release_loader import TradingRelease
    from src.execution.orchestration.schedule import MorningSchedule


__all__: list[str] = ["MorningTurns"]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[STRATEGY.EXEC]"}

LAST_WAIT_BEFORE_DEADLINE = timedelta(minutes=2)
"""From here on a strategy goes ahead without those before it, because no order at all would be worse."""
_LOOK_AGAIN_SECONDS: float = 0.2


class MorningTurns:
    """Lets strategies that share a limit go in the order of the configuration."""

    def __init__(self, releases: Mapping[str, TradingRelease], config: SystemConfig) -> None:
        execution, everybody = config.execution, config.risk.max_currency_exposure_pct is not None
        self._before: dict[str, list[str]] = {}
        symbols: dict[str, set[str]] = {}
        markets: dict[str, str] = {}
        self._kinds: dict[str, str] = {}
        for name, item in releases.items():
            form = item.release.form
            symbols[name] = set(form.symbols)
            markets[name] = execution.market_of(form.symbols[0]).name
            self._kinds[name] = form.kind
            self._before[name] = [
                other
                for other in self._before
                if markets[other] == markets[name] and (everybody or symbols[other] & symbols[name])
            ]
        self._done: dict[str, date] = {}
        self._absent: set[str] = set()

    def only(self, kind: str, running: Container[str], among: Iterable[str] | None = None) -> None:
        """Say which strategies of a *kind* run now. Nobody waits for the others."""
        names = {name for name in (self._kinds if among is None else among) if self._kinds.get(name) == kind}
        self._absent = (self._absent - names) | {name for name in names if name not in running}

    def finished(self, name: str, day: date) -> None:
        """Say that a strategy sends nothing more before the open of *day*, or is not due then."""
        self._done[name] = day

    def waits_for(self, name: str, day: date, schedule: MorningSchedule) -> list[str]:
        """The strategies whose orders must go first. None once the deadline is close."""
        if datetime.now(UTC) >= schedule.deadline(day) - LAST_WAIT_BEFORE_DEADLINE:
            return []
        return [
            other for other in self._before.get(name, []) if other not in self._absent and self._done.get(other) != day
        ]

    async def wait(self, name: str, day: date, schedule: MorningSchedule, *stop: asyncio.Event) -> bool:
        """Wait until it is the turn of *name*. ``False`` if a *stop* event is set first."""
        others = self.waits_for(name, day, schedule)
        if others:
            logger.info("'%s' waits for the orders of %s", name, ", ".join(others), extra=_DOMAIN)
        while self.waits_for(name, day, schedule):
            if not await sleep_or_stop(_LOOK_AGAIN_SECONDS, *stop):
                return False
        return True
