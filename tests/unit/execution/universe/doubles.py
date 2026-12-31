"""Stand-ins for what ``UniverseRebalanceScheduler`` works with."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pandas as pd

from src.core.bar_checks import BarChecker
from src.core.config import DataConfig
from src.execution.orders.prices import PriceBook


DAY = date(2026, 12, 29)
LAST_SESSION = date(2026, 12, 28)


def morning_inputs(*, past_deadline: bool = False) -> dict[str, Any]:
    """The schedule, broker requests, prices and equity on the morning of ``DAY``."""
    schedule = MagicMock(last_session=LAST_SESSION)
    schedule.is_past_deadline.return_value = past_deadline
    schedule.can_retry.return_value = not past_deadline
    return {
        "schedule": schedule,
        "finder": MagicMock(confirm=AsyncMock(return_value=True)),
        "requests": MagicMock(daily_bars=AsyncMock(return_value=[])),
        "prices": PriceBook(gateway=MagicMock()),
        "checker": BarChecker(DataConfig(), frozenset),
        "equity_provider": MagicMock(get_equity=AsyncMock(return_value=Decimal("100000"))),
    }


def unlimited_capital(scheduler: Any) -> Any:
    """Let every buy fit, and let sells finish at once."""
    scheduler._capital_allocator.get_capital_summary.return_value.available = Decimal("1e9")
    scheduler._execution_manager.reserved_capital = MagicMock(return_value=Decimal(0))
    scheduler._execution_manager.wait_for_exits = AsyncMock()
    return scheduler


def daily_bars(close: float = 100.0, *, last: date = LAST_SESSION, count: int = 30) -> pd.DataFrame:
    """Daily bars as ``ParquetStore`` returns them."""
    index = pd.bdate_range(end=last, periods=count, tz="UTC", name="timestamp")
    columns = {"open": close, "high": close + 1, "low": close - 1, "close": close, "volume": 1000.0}
    return pd.DataFrame(columns, index=index)
