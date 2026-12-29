"""The daily loss limit across restarts and days."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest
import time_machine

from src.core.config import SystemConfig
from src.execution.orders.risk import DailyCircuitBreaker
from src.execution.state.state import DailySession


ET = ZoneInfo("America/New_York")


class _Store:
    """The two methods of ``StatePersistence`` that the breaker saves with."""

    def __init__(self) -> None:
        self.saved: DailySession | None = None

    def load_daily_session(self) -> DailySession | None:
        return self.saved

    def save_daily_session(self, *, session_date: date, start_equity: Decimal, halt_date: date | None) -> None:
        self.saved = DailySession(session_date, start_equity, halt_date)

    def write_risk_event(self, **_: object) -> None: ...


def _breaker(store: _Store) -> DailyCircuitBreaker:
    config = SystemConfig(risk={"daily_loss_limit_usd": 1000})
    breaker = DailyCircuitBreaker(config=config, gateway=MagicMock(cancel_order=AsyncMock()), state_persistence=store)  # type: ignore[arg-type]
    breaker.restore()
    return breaker


def _tick(breaker: DailyCircuitBreaker, equity: int) -> bool:
    breaker.try_session_reset(Decimal(equity), datetime.now(ET))
    return breaker.evaluate(Decimal(equity))


@pytest.fixture
def clock() -> time_machine.Coordinates:  # type: ignore[misc]
    with time_machine.travel(datetime(2026, 12, 29, 10, 0, tzinfo=ET), tick=False) as traveller:
        yield traveller  # type: ignore[misc]


def test_halt_and_session_start_survive_a_restart(clock: time_machine.Coordinates) -> None:
    store = _Store()
    first = _breaker(store)
    _tick(first, 100_000)
    assert _tick(first, 99_000)

    second = _breaker(store)
    assert second.is_halted, "before the first equity check"
    assert not _tick(second, 99_500)
    assert second.is_halted
    assert second.state is not None
    assert second.state.session_start_equity == 100_000


def test_a_loss_before_the_restart_still_counts(clock: time_machine.Coordinates) -> None:
    store = _Store()
    first = _breaker(store)
    _tick(first, 100_000)
    _tick(first, 99_400)
    assert _tick(_breaker(store), 99_000)


def test_the_halt_ends_for_the_next_morning(clock: time_machine.Coordinates) -> None:
    store = _Store()
    first = _breaker(store)
    _tick(first, 100_000)
    _tick(first, 99_000)
    clock.move_to(datetime(2026, 12, 29, 23, 59, tzinfo=ET))
    assert first.is_halted
    clock.move_to(datetime(2026, 12, 30, 9, 0, tzinfo=ET))
    assert not first.is_halted, "the run before the open may trade"
    assert not _breaker(store).is_halted

    clock.move_to(datetime(2026, 12, 30, 9, 30, tzinfo=ET))
    after_open = _breaker(store)
    assert not _tick(after_open, 98_900), "the day starts from the equity at the open"
    assert _tick(after_open, 97_900)


def test_the_day_before_does_not_carry_over(clock: time_machine.Coordinates) -> None:
    store = _Store()
    _tick(_breaker(store), 100_000)
    clock.move_to(datetime(2026, 12, 30, 11, 0, tzinfo=ET))
    breaker = _breaker(store)
    assert breaker.state is None
    assert not _tick(breaker, 90_000)
