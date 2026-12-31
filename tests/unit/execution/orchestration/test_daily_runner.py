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

from src.core.alerts import alert_of
from src.core.bar_checks import BarChecker
from src.core.config import DataConfig, ExecutionConfig, InstrumentConfig, SystemConfig
from src.core.const import EXTRA_BARS
from src.core.contracts import EquityContract
from src.core.errors import IBKRError
from src.core.markets import LONDON, US
from src.execution.orchestration import instruments, schedule
from src.execution.orchestration.daily_runner import DailyRunner
from src.execution.orchestration.instruments import Instrument, InstrumentFinder, OtherSymbol
from src.execution.orchestration.turns import MorningTurns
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
    requests: Any,
    *strategies: Any,
    tries: int = 3,
    notifier: Any = None,
    ledger: VirtualLedger | None = None,
    london: Any = None,
    turns: MorningTurns | None = None,
    keeper: Any = None,
    repeats: date | None = None,
) -> tuple[list[Any], MagicMock]:
    """Run one morning. Returns the calls to the strategies, and the state database."""
    morning = MagicMock(last_session=LAST_SESSION, market=US)
    morning.is_past_deadline.return_value = False
    morning.new_sessions.return_value = [LAST_SESSION]
    morning.new_sessions_of_other.side_effect = lambda _frequency, _day, calendar: [calendar.last_session]
    if repeats is not None:
        morning.is_due.return_value = False
        morning.last_weekly_run.return_value = repeats
        for calendar in (morning, london):
            calendar.sessions_since.side_effect = lambda _day, of=calendar: [of.last_session]
    morning.can_retry.side_effect = [True] * (tries - 1) + [False]
    morning.deadline.return_value = datetime.now(UTC) + timedelta(minutes=20)
    morning.sessions_held = AsyncMock(side_effect=_sessions_held)
    state = MagicMock()
    runner = DailyRunner(
        schedules={"US": morning},
        calendars={"US": morning, "LONDON": london},
        requests=requests,
        finder=MagicMock(),
        prices=MagicMock(),
        state_persistence=state,
        execution_manager=_execution(ledger or VirtualLedger()),
        checker=BarChecker(DataConfig(), frozenset),
        notifier=notifier,
        turns=turns,
        keeper=keeper,
    )
    calls: list[Any] = []

    async def dispatch(strategy: Any, when: datetime, frame: Any, price: float, position: Any, others: Any) -> None:
        calls.append((strategy.name, when, frame, price, position))
        strategy.others_seen = others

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


def _in_turn(*names: str) -> MorningTurns:
    """All of them trade AAPL."""
    form = SimpleNamespace(kind="single", symbols=["AAPL"])
    return MorningTurns({name: MagicMock(release=SimpleNamespace(form=form)) for name in names}, SystemConfig())


def test_a_strategy_does_not_overtake_one_with_late_bars() -> None:
    """The first request fails. The second strategy would get its bars at once."""
    requests = _Requests(TimeoutError(), _bars(100))
    calls, _state = _run(requests, _strategy("first"), _strategy("second"), turns=_in_turn("first", "second"))
    assert [name for name, *_ in calls] == ["first", "second"]


def test_a_strategy_goes_ahead_once_the_one_before_is_given_up(monkeypatch: pytest.MonkeyPatch) -> None:
    async def never(self: Any, _schedule: Any, strategy: Any, *_args: Any) -> Any:
        return "no bar" if strategy.name == "first" else await original(self, _schedule, strategy, *_args)

    original = DailyRunner._bars_for
    monkeypatch.setattr(DailyRunner, "_bars_for", never)
    calls, state = _run(
        _Requests(_bars(100)), _strategy("first"), _strategy("second"), turns=_in_turn("first", "second"), tries=2
    )
    assert [name for name, *_ in calls] == ["second"]
    state.history.record_signal.assert_called_once_with("first", "missed", reason="no bar", symbol="AAPL")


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


# ── Symbols that a strategy only reads ───────────────────────────────────────


class _BySymbol:
    """Gives the next of the answers of each symbol, and keeps giving the last."""

    def __init__(self, **answers: list[Any]) -> None:
        self.of = {symbol: _Requests(*its) for symbol, its in answers.items()}

    async def daily_bars(self, contract: Any, sessions: int) -> list[dict[str, Any]]:
        return await self.of[contract.symbol].daily_bars(contract, sessions)


def _reader(*others: tuple[str, Any], name: str = "reader") -> Any:
    strategy = _strategy(name)
    read = tuple(OtherSymbol(EquityContract(symbol=symbol), market) for symbol, market in others)
    strategy.instrument = Instrument(EquityContract(symbol="AAPL"), "daily", US, read)
    return strategy


def _london(last_session: date, *refreshes: Any) -> Any:
    return MagicMock(last_session=last_session, market=LONDON, refresh=AsyncMock(side_effect=[*refreshes, *[None] * 9]))


def test_other_symbols_come_with_the_last_session_of_their_own_market() -> None:
    """London was closed on the 28th. The bar that it makes today must not be seen."""
    friday = date(2026, 12, 24)
    requests = _BySymbol(AAPL=[_bars(100)], KO=[_bars(100)], VUAG=[[*_bars(100, newest=friday), _bar(TODAY, 999.0)]])
    strategy = _reader(("KO", US), ("VUAG", LONDON))
    calls, state = _run(requests, strategy, london=_london(friday))
    assert len(calls) == 1
    assert {symbol: (len(bars), bars.index[-1].date()) for symbol, bars in strategy.others_seen.items()} == {
        "KO": (5 + EXTRA_BARS, LAST_SESSION),
        "VUAG": (5 + EXTRA_BARS, friday),
    }
    state.record_run.assert_called_once_with("reader", TODAY)


def _until(newest: date, *closes: float) -> list[dict[str, Any]]:
    """100 bars that end on *newest*, the last of them with these *closes*."""
    bars = _bars(100, newest=newest)
    for bar, close in zip(bars[-len(closes) :], closes, strict=True):
        bar.update(_bar(bar["timestamp"].date(), close))
    return bars


def test_a_repeated_weekly_run_shows_both_symbols_as_they_were_then() -> None:
    """The weekly run was before the open of the 28th. The bars that came since are only checked."""
    requests = _BySymbol(AAPL=[_until(LAST_SESSION, 101.0, 102.0)], VUAG=[_until(LAST_SESSION, 103.0, 104.0)])
    strategy = _reader(("VUAG", LONDON))
    calls, _state = _run(requests, strategy, london=_london(LAST_SESSION), repeats=LAST_SESSION)
    ((_name, when, frame, price, _position),) = calls
    assert (when.date(), price, len(frame)) == (date(2026, 12, 27), 101.0, 5 + EXTRA_BARS)
    seen = strategy.others_seen["VUAG"]
    assert (seen.index[-1].date(), seen["close"].iloc[-1], len(seen)) == (date(2026, 12, 27), 103.0, 5 + EXTRA_BARS)


def test_a_repeated_weekly_run_is_skipped_after_a_jump_of_the_other_symbol() -> None:
    requests = _BySymbol(AAPL=[_bars(100)], VUAG=[_until(LAST_SESSION, 50.0)])
    calls, state = _run(requests, _reader(("VUAG", LONDON)), london=_london(LAST_SESSION), repeats=LAST_SESSION)
    assert calls == []
    reason = "daily bars to check: VUAG moved by -50% on 2026-12-28, and more than 25% may be wrong data"
    state.history.record_signal.assert_called_once_with("reader", "missed", reason=reason, symbol="AAPL")


def test_a_late_bar_or_calendar_of_another_symbol_is_waited_for() -> None:
    late = _bars(100, newest=LAST_SESSION - timedelta(days=3))
    requests = _BySymbol(AAPL=[_bars(100)], VUAG=[late, _bars(100)])
    calls, _state = _run(requests, _reader(("VUAG", LONDON)), london=_london(LAST_SESSION, TimeoutError()))
    assert len(calls) == 1
    assert len(requests.of["VUAG"].asked) == 2


@pytest.mark.parametrize(
    ("bars", "refreshes", "reason"),
    [
        (_bars(100, newest=date(2026, 12, 23)), [], "IBKR has no daily bar of VUAG for 2026-12-28"),
        (TimeoutError(), [], "IBKR has no daily bar of VUAG for 2026-12-28"),
        (_bars(100), [TimeoutError()] * 3, "IBKR sent no trading calendar of London"),
        (
            [*_bars(100, newest=LAST_SESSION - timedelta(days=1)), _bar(LAST_SESSION, 50.0)],
            [],
            "daily bars to check: VUAG moved by -50% on 2026-12-28, and more than 25% may be wrong data",
        ),
    ],
)
def test_without_good_bars_of_another_symbol_only_its_reader_skips_the_day(
    bars: Any, refreshes: list[Any], reason: str
) -> None:
    requests = _BySymbol(AAPL=[_bars(100)], VUAG=[bars])
    strategies = [_reader(("VUAG", LONDON)), _strategy("trend")]
    calls, state = _run(requests, *strategies, london=_london(LAST_SESSION, *refreshes))
    assert [call[0] for call in calls] == ["trend"]
    state.history.record_signal.assert_called_once_with("reader", "missed", reason=reason, symbol="AAPL")


@pytest.mark.parametrize("known", [True, False])
def test_what_a_strategy_reads_is_confirmed_with_ibkr_too(known: bool, caplog: pytest.LogCaptureFixture) -> None:
    listing = {"primary_exchange": "LSEETF", "currency": "GBP", "market": "LONDON"}
    execution = ExecutionConfig.model_validate(
        {"instruments": {"trend": {"symbol": "AAPL"}}, "listings": {"VUAG": listing}}
    )
    finder = InstrumentFinder(execution, MagicMock(), MagicMock(), MagicMock())
    asked: list[str] = []

    async def confirm(symbol: str) -> None:
        asked.append(symbol)
        if symbol == "VUAG" and not known:
            raise instruments.InstrumentError("IBKR has 0 contracts for VUAG")

    finder._confirm = confirm  # type: ignore[method-assign]
    found = asyncio.run(finder.find("trend", reads=["VUAG"]))
    assert asked == ["AAPL", "VUAG"]
    if known:
        assert found is not None
        assert [(other.model.symbol, other.model.currency, other.market) for other in found.others] == [
            ("VUAG", "GBP", LONDON)
        ]
    else:
        assert found is None
        assert "'trend' is not activated: IBKR has 0 contracts for VUAG" in caplog.text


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


def test_a_strategy_that_is_not_activated_is_reported(caplog: pytest.LogCaptureFixture) -> None:
    finder = InstrumentFinder(
        ExecutionConfig.model_validate({"instruments": {"trend": {"symbol": "AAPL"}}}),
        MagicMock(),
        MagicMock(),
        MagicMock(),
    )
    finder._confirm = AsyncMock(side_effect=instruments.InstrumentError("IBKR has 0 contracts"))  # type: ignore[method-assign]

    assert asyncio.run(finder.find("trend")) is None

    found = [alert_of(record) for record in caplog.records]
    assert [item for item in found if item is not None] == [("strategy_not_started", "trend", None)]


def test_the_bars_are_stored_after_the_strategies_ran() -> None:
    order: list[str] = []
    keeper = MagicMock()
    keeper.keep = AsyncMock(side_effect=lambda bars, day: order.append(f"{sorted(bars)} {day}"))
    strategy = _strategy()

    calls, _state = _run(_Requests(_bars(100)), strategy, keeper=keeper)

    assert len(calls) == 1
    assert order == [f"['AAPL'] {TODAY}"]
    assert keeper.keep.await_args.args[0]["AAPL"].index[-1].date() == LAST_SESSION
