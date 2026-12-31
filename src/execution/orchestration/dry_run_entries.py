"""Fills or ends the stop entries of a dry run once the bar of their day is known.

Nothing reaches the broker in a dry run, so an entry that waits for a level is
decided on the next morning, before the strategies run again.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from src.core.bar_checks import usable_bars
from src.core.const import EXTRA_BARS
from src.core.errors import IBKRError
from src.core.precision import to_execution_decimal


if TYPE_CHECKING:
    from datetime import date

    from src.execution.orchestration.broker_requests import BrokerRequests
    from src.execution.orchestration.schedule import MorningSchedule
    from src.execution.orders.execution import ExecutionManager


__all__: list[str] = ["settle_dry_run_entries"]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[STRATEGY.EXEC]"}


async def settle_dry_run_entries(
    execution: ExecutionManager, requests: BrokerRequests, schedule: MorningSchedule, day: date
) -> None:
    """Decide the entries in the market of *schedule* that were made before *day*.

    The morning runs of single-symbol and of universe strategies both call
    this, because either may be first. An entry is settled only once.
    """
    import pandas as pd

    for order, made_at in execution.waiting_dry_run_entries():
        made_on = made_at.astimezone(schedule.market.zone).date()
        if execution.market_of(order.symbol) is not schedule.market or made_on >= day:
            continue
        sessions = schedule.sessions_since(made_on)
        try:
            contract = execution.contract(order.symbol).to_ibapi_contract()
            bars = await requests.daily_bars(contract, len(sessions) + EXTRA_BARS)
        except (IBKRError, TimeoutError) as exc:
            logger.warning("No daily bars of %s to settle its entry: %s", order.symbol, exc, extra=_DOMAIN)
            continue
        of_day = [bar for bar in bars if bar["timestamp"].date() == made_on]
        usable = usable_bars(pd.DataFrame(of_day)) if of_day else pd.DataFrame()
        if usable.empty and made_on in sessions:
            logger.warning("IBKR has no usable bar of %s for %s yet", order.symbol, made_on, extra=_DOMAIN)
            continue
        prices = None
        if not usable.empty:
            opens, high, low = (to_execution_decimal(float(usable[name].iloc[0])) for name in ("open", "high", "low"))
            prices = opens, high, low
        execution.settle_dry_run_entry(order, made_at, prices)
