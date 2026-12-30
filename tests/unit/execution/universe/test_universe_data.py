"""Which daily bars a universe strategy gets, and what is downloaded first."""

from __future__ import annotations

import asyncio
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pandas as pd
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from src.core.config import ExecutionConfig
from src.core.errors import IBKRError
from src.data.historical.parquet_store import ParquetStore
from src.execution.orchestration import schedule
from src.execution.universe.universe_scheduler import (
    EODRefreshTask,
    UniverseRebalanceScheduler,
    _ActiveUniverseStrategy,
    _parse_bar_date,
)
from tests.unit.execution.universe.doubles import DAY, LAST_SESSION, daily_bars, morning_inputs


if TYPE_CHECKING:
    from pathlib import Path

WARMUP = 5


class _Broker:
    """Answers with the bars it has. A list of answers is used up one by one."""

    def __init__(self, **answers: Any) -> None:
        self.answers = answers
        self.asked: list[tuple[str, int]] = []

    async def daily_bars(self, contract: Any, sessions: int) -> list[dict[str, Any]]:
        self.asked.append((contract.symbol, sessions))
        answer = self.answers.get(contract.symbol, [])
        if isinstance(answer, list) and answer:
            answer = answer.pop(0)
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, list):
            return answer
        return [{"timestamp": stamp, **row} for stamp, row in answer.to_dict("index").items()]


def _load(store: Any, broker: _Broker, symbols: list[str], *, needed: float = 90.0, checks: int = 30) -> Any:
    """Load the data on the morning of ``DAY``. The time is up after so many *checks* of the clock."""
    inputs = morning_inputs() | {"requests": broker}
    remaining = iter([True] * checks)
    inputs["schedule"].can_retry = lambda: next(remaining, False)
    inputs["schedule"].new_sessions.return_value = [LAST_SESSION]
    context = MagicMock()
    context.config.execution = ExecutionConfig(min_fresh_data_pct=needed)
    scheduler = UniverseRebalanceScheduler(
        rates=MagicMock(to_base=MagicMock(return_value=Decimal(1))),
        context=context,
        execution_manager=MagicMock(),
        state_persistence=MagicMock(),
        capital_allocator=MagicMock(),
        parquet_store=store,
        kill_switch_event=asyncio.Event(),
        **inputs,
        releases={},
    )
    strategy = _ActiveUniverseStrategy(MagicMock(), "momentum", symbols, "daily", WARMUP, "exempt", None)
    return asyncio.run(scheduler._load_universe_data(strategy, DAY, asyncio.Event()))


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(schedule, "RETRY_SECONDS", 0.0)


@pytest.fixture
def store(tmp_path: Path) -> ParquetStore:
    return ParquetStore(tmp_path)


def test_complete_data_is_used_without_a_download(store: ParquetStore) -> None:
    store.write(daily_bars(100.0), "AAA", "STK", "1 day")
    broker = _Broker()
    data = _load(store, broker, ["AAA"])
    assert broker.asked == []
    assert data["AAA"].index[-1].date() == LAST_SESSION


def test_todays_bar_is_left_out(store: ParquetStore) -> None:
    store.write(daily_bars(100.0, last=DAY), "AAA", "STK", "1 day")
    assert _load(store, _Broker(), ["AAA"])["AAA"].index[-1].date() == LAST_SESSION


def test_new_symbol_gets_its_warm_up_and_todays_bar_is_not_stored(store: ParquetStore) -> None:
    broker = _Broker(AAA=daily_bars(100.0, last=DAY, count=80))
    data = _load(store, broker, ["AAA"])
    assert broker.asked == [("AAA", WARMUP + 50)]
    stored = store.read("AAA", "STK", "1 day")
    assert stored is not None
    assert len(stored) == 79
    assert len(data["AAA"]) == WARMUP + 50  # a backtest hands over the same number
    assert store.read("AAA", "STK", "1 day").index[-1].date() == LAST_SESSION


def test_stale_symbol_gets_every_missing_day(store: ParquetStore) -> None:
    store.write(daily_bars(100.0, last=date(2026, 12, 9)), "AAA", "STK", "1 day")
    broker = _Broker(AAA=daily_bars(110.0, count=15))
    data = _load(store, broker, ["AAA"])
    assert broker.asked == [("AAA", 20)]
    assert data["AAA"]["close"].iloc[-1] == 110.0
    assert list(data["AAA"].index) == list(pd.bdate_range(data["AAA"].index[0].date(), LAST_SESSION, tz="UTC"))


def test_late_bar_is_asked_for_again(store: ParquetStore) -> None:
    late = daily_bars(100.0, last=date(2026, 12, 24))
    broker = _Broker(AAA=[late, IBKRError(162, "transient", "busy"), TimeoutError(), daily_bars(100.0)])
    assert "AAA" in _load(store, broker, ["AAA"])
    assert len(broker.asked) == 4


def test_no_retries_once_enough_symbols_are_complete(store: ParquetStore) -> None:
    store.write(daily_bars(), "AAA", "STK", "1 day")
    broker = _Broker()
    assert list(_load(store, broker, ["AAA", "BBB"], needed=50.0)) == ["AAA"]
    assert len(broker.asked) == 2


def test_gives_up_before_the_deadline(store: ParquetStore, caplog: pytest.LogCaptureFixture) -> None:
    store.write(daily_bars(), "AAA", "STK", "1 day")
    assert _load(store, _Broker(), ["AAA", "BBB"]) is None
    assert "only 1 of 2" in caplog.text


@pytest.mark.parametrize("bad", [0.0, -1.0, float("nan")])
def test_invalid_bars_are_not_stored(store: ParquetStore, bad: float) -> None:
    bars = daily_bars()
    bars.loc[bars.index[-1], "close"] = bad
    assert _load(store, _Broker(AAA=bars), ["AAA"]) is None
    assert store.read("AAA", "STK", "1 day") is None


def test_too_short_history_is_left_out(store: ParquetStore) -> None:
    store.write(daily_bars(count=WARMUP - 1), "AAA", "STK", "1 day")
    store.write(daily_bars(), "BBB", "STK", "1 day")
    assert list(_load(store, _Broker(), ["AAA", "BBB"], needed=50.0)) == ["BBB"]


def test_one_symbol_with_a_jump_stops_the_whole_rebalance(
    store: ParquetStore, caplog: pytest.LogCaptureFixture
) -> None:
    bars = daily_bars(100.0)
    bars.iloc[-1, :4] = 60.0
    store.write(bars, "AAA", "STK", "1 day")
    store.write(daily_bars(), "BBB", "STK", "1 day")
    assert _load(store, _Broker(), ["AAA", "BBB"], needed=50.0) is None
    assert "momentum does not rebalance on 2026-12-29: daily bars to check: AAA moved by -40%" in caplog.text


def test_placeholders_do_not_count_as_bars(store: ParquetStore) -> None:
    bars = daily_bars()
    store.write(bars.assign(synthetic=bars.index == bars.index[-1]), "AAA", "STK", "1 day")
    assert _load(store, _Broker(), ["AAA"]) is None


def test_after_a_split_the_whole_history_is_replaced_and_the_day_skipped(
    store: ParquetStore, caplog: pytest.LogCaptureFixture
) -> None:
    store.write(daily_bars(100.0, last=date(2026, 12, 24), count=40), "AAA", "STK", "1 day")
    broker = _Broker(AAA=[daily_bars(50.0, count=10), daily_bars(50.0, count=30)])
    assert _load(store, broker, ["AAA"]) is None
    assert broker.asked == [("AAA", 5), ("AAA", WARMUP + 50)]
    assert "AAA are now 0.5 times the stored ones" in caplog.text
    stored = store.read("AAA", "STK", "1 day")
    assert stored is not None
    assert len(stored) == 42
    assert set(stored["close"]) == {50.0}
    assert set(stored["volume"]) == {1000.0, 2000.0}  # the oldest bars, which IBKR did not send again, are converted
    assert "AAA" in _load(store, _Broker(), ["AAA"])


@settings(max_examples=60, deadline=None)
@given(st.data())
def test_prop_5_freshness_gate(data: st.DataObject) -> None:
    """No rebalance iff the share of complete symbols is below the threshold."""
    total = data.draw(st.integers(1, 20))
    complete = data.draw(st.integers(0, total))
    needed = data.draw(st.floats(1.0, 100.0))
    stale = daily_bars(last=date(2026, 12, 24))
    store = MagicMock()
    store.read.side_effect = lambda symbol, *_: daily_bars() if int(symbol) < complete else stale
    result = _load(store, _Broker(), [str(i) for i in range(total)], needed=needed)
    if 100.0 * complete / total < needed:
        assert result is None
    else:
        assert len(result) == complete


# ── The refresh after the close ──────────────────────────────────────────────


def _us_context() -> MagicMock:
    context = MagicMock()
    context.config.execution = ExecutionConfig()
    return context


@pytest.mark.parametrize("text", ["20261228", "1798416000"])
def test_bar_dates(text: str) -> None:
    parsed = _parse_bar_date(text)
    assert parsed is not None
    assert parsed.isoformat() == "2026-12-28T00:00:00+00:00"


def test_unreadable_bar_date() -> None:
    assert _parse_bar_date("later") is None


@pytest.mark.parametrize(("hour", "stored"), [(20, False), (22, True)])
def test_refresh_stores_todays_bar_only_after_the_close(
    store: ParquetStore, time_machine: Any, hour: int, stored: bool
) -> None:
    """15:00 and 17:00 in New York."""
    time_machine.move_to(pd.Timestamp(f"2026-12-29T{hour}:00Z").to_pydatetime(), tick=False)
    store.write(daily_bars(last=date(2026, 12, 23)), "AAA", "STK", "1 day")
    task = EODRefreshTask(_us_context(), MagicMock(), store, asyncio.Event(), releases={})
    assert task._missing_duration("AAA", "STK") == "13 D"  # and a week that is known already
    assert task._missing_duration("BBB", "STK") == "1 D"
    bar = dict.fromkeys(("open", "high", "low", "close", "volume"), 100.0)
    task._write_bars([bar | {"date": "20261228"}, bar | {"date": "20261229"}], "AAA", "STK")
    assert store.read("AAA", "STK", "1 day").index[-1].date() == (DAY if stored else LAST_SESSION)


def test_refresh_leaves_a_split_to_the_next_morning(store: ParquetStore) -> None:
    store.write(daily_bars(100.0), "AAA", "STK", "1 day")
    task = EODRefreshTask(_us_context(), MagicMock(), store, asyncio.Event(), releases={})
    bar = dict.fromkeys(("open", "high", "low", "close", "volume"), 50.0)
    days = pd.bdate_range("2026-12-21", "2026-12-28")
    assert not task._write_bars([bar | {"date": f"{day:%Y%m%d}"} for day in days], "AAA", "STK")
    assert set(store.read("AAA", "STK", "1 day")["close"]) == {100.0}
