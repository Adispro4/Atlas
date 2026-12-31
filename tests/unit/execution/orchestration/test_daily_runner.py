"""Tests for DailyRunner: which bars a daily strategy sees, and what happens if they are late."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import time_machine
from hypothesis import given
from hypothesis import strategies as st

from src.core.bar_checks import BarChecker
from src.core.config import DataConfig, ExecutionConfig, InstrumentConfig
from src.core.const import EXTRA_BARS
from src.core.contracts import EquityContract
from src.core.errors import IBKRError
from src.core.markets import US
from src.execution.orchestration import instruments, schedule
from src.execution.orchestration.daily_runner import DailyRunner
from src.execution.orchestration.instruments import Instrument, InstrumentFinder
from src.execution.orders.execution import VirtualLedger
from src.execution.orders.price_steps import PriceRules
from src.strategy.models import PositionView


TODAY = date(2026, 12, 29)
LAST_SESSION = date(2026, 12, 28)


def _bar(day: date, close: float = 100.0) -> dict[str, Any]:
    prices = dict.fromkeys(("open", "high", "low", "close"), close)
    return {"timestamp": datetime(day.year, day.month, day.day, tzinfo=UTC), **prices, "volume": 1.0}


def _bars(count: int, newest: date = LAST_SESSION) -> list[dict[str, Any]]:
    return [_bar(newest - timedelta(days=back), 100.0 + back) for back in reversed(range(count))]


class _Requests:
    """Gives one of *answers* per request, and keeps giving the last."""

    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.asked: list[str] = []

    async def daily_bars(self, contract: Any, _sessions: int) -> list[dict[str, Any]]:
        self.asked.append(contract.symbol)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer  # type: ignore[no-any-return]


def _strategy(name: str = "trend", symbol: str = "AAPL", warmup: int = 5) -> Any:
    instrument = Instrument(EquityContract(symbol=symbol), "daily", US)
    return SimpleNamespace(name=name, instrument=instrument, min_warmup_bars=warmup, bars_delivered=0)


async def _sessions_held(entry_day: date) -> int:
    if entry_day.year < TODAY.year:
        raise TimeoutError
    return (TODAY - entry_day).days


def _execution(ledger: VirtualLedger) -> Any:
    return MagicMock(ledger=ledger, **{"waiting_dry_run_entries.return_value": []})


def _run(
    requests: _Requests, *strategies: Any, tries: int = 3, notifier: Any = None, ledger: VirtualLedger | None = None
) -> tuple[list[Any], MagicMock]:
    """Run one morning. Returns the calls to the strategies, and the state database."""
    morning = MagicMock(last_session=LAST_SESSION, market=US)
    morning.is_past_deadline.return_value = False
    morning.new_sessions.return_value = [LAST_SESSION]
    morning.can_retry.side_effect = [True] * (tries - 1) + [False]
    morning.sessions_held = AsyncMock(side_effect=_sessions_held)
    state = MagicMock()
    runner = DailyRunner(
        schedules={"US": morning},
        requests=requests,  # type: ignore[arg-type]
        finder=MagicMock(),
        prices=MagicMock(),
        state_persistence=state,
        execution_manager=_execution(ledger or VirtualLedger()),
        checker=BarChecker(DataConfig(), frozenset),
        notifier=notifier,
    )
    calls: list[Any] = []

    async def dispatch(strategy: Any, when: datetime, frame: Any, price: float, position: Any) -> None:
        calls.append((strategy.name, when, frame, price, position))

    asyncio.run(runner._run_morning(morning, TODAY, list(strategies), dispatch, asyncio.Event()))
    return calls, state


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(schedule, "RETRY_SECONDS", 0.0)
    monkeypatch.setattr(instruments, "_RETRY_SECONDS", 0.0)


def test_strategy_runs_on_the_last_close() -> None:
    calls, state = _run(_Requests([*_bars(100), _bar(TODAY, 999.0)]), _strategy())

    ((name, when, frame, price, position),) = calls
    assert (name, when.date(), price, position) == ("trend", LAST_SESSION, 100.0, None)
    assert frame.index[-1].date() == LAST_SESSION
    assert len(frame) == 5 + EXTRA_BARS
    state.record_run.assert_called_once_with("trend", TODAY)


@given(st.lists(st.integers(min_value=-5, max_value=20), min_size=1, unique=True))
def test_no_bar_of_today_or_later_reaches_a_strategy(days_ago: list[int]) -> None:
    bars = [_bar(TODAY - timedelta(days=days)) for days in sorted({*days_ago, 1}, reverse=True)]
    calls, _state = _run(_Requests(bars), _strategy(warmup=1))
    assert all(stamp.date() < TODAY for stamp in calls[0][2].index)


def test_late_bar_is_waited_for() -> None:
    late = _bars(100, newest=LAST_SESSION - timedelta(days=3))
    requests = _Requests(late, TimeoutError(), _bars(100))
    calls, _state = _run(requests, _strategy())
    assert (len(calls), len(requests.asked)) == (1, 3)


@pytest.mark.parametrize(
    "answer",
    [
        _bars(100, newest=LAST_SESSION - timedelta(days=3)),
        [],
        TimeoutError(),
        IBKRError(162, "transient", "no data"),
        [*_bars(20, newest=LAST_SESSION - timedelta(days=1)), _bar(LAST_SESSION, float("nan"))],
        [*_bars(20, newest=LAST_SESSION - timedelta(days=1)), _bar(LAST_SESSION, 0.0)],
    ],
)
def test_strategy_without_the_last_close_sends_nothing(caplog: pytest.LogCaptureFixture, answer: Any) -> None:
    calls, state = _run(_Requests(answer), _strategy())
    assert calls == []
    state.record_run.assert_not_called()
    assert any(r.levelname == "CRITICAL" and "sends no order" in r.getMessage() for r in caplog.records)


def test_strategy_skips_the_day_after_a_jump_and_reports_it() -> None:
    bars = [*_bars(100, newest=LAST_SESSION - timedelta(days=1)), _bar(LAST_SESSION, 50.0)]
    notifier = MagicMock(send_alert=AsyncMock())
    calls, state = _run(_Requests(bars), _strategy(), notifier=notifier)
    assert calls == []
    state.record_run.assert_not_called()
    reason = "daily bars to check: AAPL moved by -50% on 2026-12-28, and more than 25% may be wrong data"
    state.history.record_signal.assert_called_once_with("trend", "missed", reason=reason, symbol="AAPL")
    severity, event, message, strategy = notifier.send_alert.await_args.args
    assert (severity, event, strategy) == ("CRITICAL", "strategy_skipped", "trend")
    assert message.endswith(reason)


@pytest.mark.parametrize(
    ("shares", "entered", "expected"),
    [
        (10, "2026-12-22T14:30:01+00:00", PositionView("long", 10.0, 95.5, 7)),
        (-4, "2026-12-23T01:00:00+00:00", PositionView("short", 4.0, 95.5, 7)),  # still the 22nd in New York
    ],
)
def test_strategy_is_told_about_its_position(shares: int, entered: str, expected: PositionView) -> None:
    calls, _state = _run(_Requests(_bars(100)), _strategy(), ledger=_ledger(shares, entered))
    assert calls[0][4] == expected


def test_strategy_does_not_run_if_the_age_of_its_position_is_unknown(caplog: pytest.LogCaptureFixture) -> None:
    ledger = _ledger(10, "2025-12-22T14:30:01+00:00")
    calls, _state = _run(_Requests(_bars(100)), _strategy("old"), _strategy("trend"), ledger=ledger)
    assert [call[0] for call in calls] == ["old"]  # which holds nothing
    assert "did not say how many sessions its position is old" in caplog.text


def _ledger(shares: int, entered: str) -> VirtualLedger:
    ledger = VirtualLedger()
    ledger.on_fill(
        strategy_name="trend",
        symbol="AAPL",
        fill_qty=Decimal(shares),
        fill_price=Decimal("95.5"),
        perm_id=1,
        timestamp=datetime.fromisoformat(entered),
    )
    return ledger


def test_an_older_jump_does_not_stop_a_strategy() -> None:
    halved = [_bar(bar["timestamp"].date(), 50.0) for bar in _bars(100)[:-5]]
    bars = [*halved, *_bars(5)]
    assert len(_run(_Requests(bars), _strategy())[0]) == 1


def test_strategies_on_one_symbol_share_one_download() -> None:
    requests = _Requests(_bars(100))
    calls, _state = _run(requests, _strategy("one"), _strategy("two"))
    assert [call[0] for call in calls] == ["one", "two"]
    assert requests.asked == ["AAPL"]


def test_strategy_with_too_little_history_does_not_run(caplog: pytest.LogCaptureFixture) -> None:
    calls, _state = _run(_Requests(_bars(4)), _strategy(warmup=5))
    assert calls == []
    assert "needs 5 daily bars and IBKR has 4" in caplog.text


@pytest.mark.parametrize(
    ("answers", "found"),
    [
        ([[{"conId": 1}]], True),
        ([TimeoutError(), [{"conId": 1}]], True),
        ([TimeoutError()], False),
        ([[{"conId": 1}, {"conId": 2}]], False),
        ([[{"conId": 1, "secType": "FUT"}]], False),
        ([[{"conId": 1, "currency": "CAD"}]], False),
        ([[]], False),
    ],
)
def test_find_instrument(answers: list[Any], found: bool) -> None:
    usual = {
        "secType": "STK",
        "currency": "USD",
        "primaryExchange": "NASDAQ",
        "liquidHours": "20261229:0930-20261229:1600",
        "timeZoneId": "US/Eastern",
        "priceMagnifier": 1,
        "validExchanges": "SMART,NASDAQ",
        "marketRuleIds": "26,26",
    }

    async def contract_details(_contract: Any) -> list[dict[str, Any]]:
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(answer, Exception):
            raise answer
        return [usual | details for details in answer]

    hours = MagicMock()
    execution = ExecutionConfig(instruments={"trend": InstrumentConfig(symbol="AAPL")})
    requests = SimpleNamespace(contract_details=contract_details)
    runner = DailyRunner(
        schedules={},
        requests=requests,  # type: ignore[arg-type]
        finder=InstrumentFinder(execution, requests, hours, PriceRules(execution.listing)),  # type: ignore[arg-type]
        prices=MagicMock(),
        state_persistence=MagicMock(),
        execution_manager=_execution(VirtualLedger()),
        checker=MagicMock(),
    )
    with time_machine.travel("2026-12-29T14:00:00Z", tick=False):
        instrument = asyncio.run(runner.find_instrument("trend", asyncio.Event()))
    assert (instrument is not None) is found
    assert hours.update.called is found
