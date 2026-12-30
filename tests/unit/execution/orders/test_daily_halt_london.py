"""The day of the daily loss limit begins with the open of the first market in use."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest
import time_machine

from src.core.config import SystemConfig
from src.core.markets import LONDON, US, Market
from src.execution.orders.risk import DailyCircuitBreaker
from tests.unit.execution.orders.test_daily_halt_restart import _Store


def _utc(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


def _breaker(store: _Store, market: Market) -> DailyCircuitBreaker:
    breaker = DailyCircuitBreaker(
        config=SystemConfig(risk={"daily_loss_limit": 1000}),
        gateway=MagicMock(cancel_order=AsyncMock()),
        state_persistence=store,  # type: ignore[arg-type]
        first_market=market,
    )
    breaker.restore()
    return breaker


def _tick(breaker: DailyCircuitBreaker, equity: int) -> bool:
    breaker.try_session_reset(Decimal(equity), datetime.now(UTC))
    return breaker.evaluate(Decimal(equity))


@pytest.mark.parametrize(
    ("market", "before", "open_"),
    [
        (LONDON, "2026-07-02T06:59:59", "2026-07-02T07:00"),
        (LONDON, "2026-12-30T07:59:59", "2026-12-30T08:00"),
        (US, "2026-07-02T13:29:59", "2026-07-02T13:30"),
        (US, "2026-03-10T13:29:59", "2026-03-10T13:30"),
    ],
)
def test_a_new_day_of_the_limit_begins_at_the_first_open(market: Market, before: str, open_: str) -> None:
    with time_machine.travel(_utc(before).replace(hour=0, minute=0, second=0), tick=False) as clock:
        clock.shift(-4 * 3600)  # the afternoon of the day before
        breaker = _breaker(_Store(), market)
        _tick(breaker, 100_000)
        clock.move_to(_utc(before))
        _tick(breaker, 99_500)
        assert breaker.state is not None
        assert breaker.state.session_start_equity == 100_000
        clock.move_to(_utc(open_))
        _tick(breaker, 99_500)
        assert breaker.state.session_start_equity == 99_500


@pytest.mark.parametrize("restarted", [False, True])
def test_a_halt_in_the_us_afternoon_ends_for_the_next_london_run(restarted: bool) -> None:
    store = _Store()
    with time_machine.travel(_utc("2026-07-01T14:00"), tick=False) as clock:
        breaker = _breaker(store, LONDON)
        _tick(breaker, 100_000)
        clock.move_to(_utc("2026-07-01T19:00"))
        assert _tick(breaker, 99_000)
        clock.move_to(_utc("2026-07-01T22:59"))  # 23:59 in London
        assert breaker.is_halted
        clock.move_to(_utc("2026-07-02T06:15"))  # 07:15 in London
        if restarted:
            breaker = _breaker(store, LONDON)
        assert not breaker.is_halted
