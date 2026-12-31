"""Strategies that share a limit send their orders in the order of the portfolio file."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from src.core.config import SystemConfig
from src.execution.orchestration import turns as turns_module
from src.execution.orchestration.turns import MorningTurns


DAY = date(2026, 12, 29)
_LISTINGS = {"VUAG": {"primary_exchange": "LSEETF", "currency": "GBP", "market": "LONDON"}}


def _release(kind: str, *symbols: str) -> Any:
    return SimpleNamespace(release=SimpleNamespace(form=SimpleNamespace(kind=kind, symbols=list(symbols))))


def _schedule(minutes_left: float = 20) -> Any:
    deadline = datetime.now(UTC) + timedelta(minutes=minutes_left)
    return SimpleNamespace(deadline=lambda _day: deadline)


def _turns(currency_limit: float | None = None, **releases: Any) -> MorningTurns:
    config = SystemConfig.model_validate(
        {"execution": {"listings": _LISTINGS}, "risk": {"max_currency_exposure_pct": currency_limit}}
    )
    return MorningTurns(releases, config)


def _three(currency_limit: float | None = None) -> MorningTurns:
    return _turns(
        currency_limit,
        first=_release("single", "KO"),
        basket=_release("universe", "KO", "PEP"),
        other=_release("single", "AAPL"),
        last=_release("single", "PEP"),
    )


def test_only_strategies_with_a_common_symbol_wait() -> None:
    turns, schedule = _three(), _schedule()
    waits = {name: turns.waits_for(name, DAY, schedule) for name in ("first", "basket", "other", "last")}
    assert waits == {"first": [], "basket": ["first"], "other": [], "last": ["basket"]}


def test_a_currency_limit_is_shared_by_all_of_a_market() -> None:
    turns = _turns(
        20.0, first=_release("single", "KO"), london=_release("single", "VUAG"), last=_release("single", "AAPL")
    )
    assert turns.waits_for("last", DAY, _schedule()) == ["first"]
    assert turns.waits_for("london", DAY, _schedule()) == [], "London opens hours before"


def test_it_ends_when_those_before_are_done_for_the_day() -> None:
    turns, schedule = _three(), _schedule()
    turns.finished("first", DAY - timedelta(days=1))
    assert turns.waits_for("basket", DAY, schedule) == ["first"], "that was yesterday"
    turns.finished("first", DAY)
    assert turns.waits_for("basket", DAY, schedule) == []


def test_nobody_waits_for_what_does_not_run() -> None:
    turns, schedule = _three(), _schedule()
    turns.only("single", {"last": object()})
    assert turns.waits_for("basket", DAY, schedule) == []
    assert turns.waits_for("last", DAY, schedule) == ["basket"], "it is of the other kind"
    turns.only("universe", {}, ["elsewhere"])
    assert turns.waits_for("last", DAY, schedule) == ["basket"], "another market said this"
    turns.only("universe", {}, ["basket"])
    assert turns.waits_for("last", DAY, schedule) == []


@pytest.mark.parametrize(("minutes_left", "waits"), [(2.1, True), (1.9, False), (-1, False)])
def test_close_to_the_deadline_nobody_waits(minutes_left: float, waits: bool) -> None:
    assert bool(_three().waits_for("basket", DAY, _schedule(minutes_left))) is waits


def test_waiting_ends_with_the_turn_or_a_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(turns_module, "_LOOK_AGAIN_SECONDS", 0.01)

    async def body(end: str) -> bool:
        turns, stop = _three(), asyncio.Event()
        waiting = asyncio.create_task(turns.wait("basket", DAY, _schedule(), stop))
        await asyncio.sleep(0.05)
        assert not waiting.done()
        turns.finished("first", DAY) if end == "turn" else stop.set()
        return await asyncio.wait_for(waiting, 1)

    assert asyncio.run(body("turn")) is True
    assert asyncio.run(body("stop")) is False


@pytest.mark.parametrize("among", [None, ["first", "basket", "other", "last"]])
def test_one_that_runs_again_is_waited_for_again(among: list[str] | None) -> None:
    turns, schedule = _three(), _schedule()
    turns.only("single", {"last": object()}, among)
    assert turns.waits_for("basket", DAY, schedule) == []
    turns.only("single", {"first": object(), "last": object()}, among)
    assert turns.waits_for("basket", DAY, schedule) == ["first"]


def test_saying_who_runs_of_one_market_keeps_what_another_said() -> None:
    turns, schedule = _three(), _schedule()
    turns.only("single", {}, ["first"])
    turns.only("single", {"other": object()}, ["other"])
    assert turns.waits_for("basket", DAY, schedule) == [], "first is still absent"
