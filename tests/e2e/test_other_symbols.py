"""Strategies whose conditions read another symbol, also of another market, trade in ``live.py`` as they were tested.

Every step runs the command that Adam uses, and only IBKR is simulated. The
days include holidays of one market only and the weeks in which the clocks of
London and New York change on different days.
"""

from __future__ import annotations

import json
import random
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from src.backtest.sessions import sessions_of
from src.core.markets import LONDON, US
from src.data.historical.metadata import MetadataIndex
from src.data.historical.parquet_store import ParquetStore
from src.execution.orders import position_changes
from tests.e2e import test_backtest_matches_live as matches
from tests.e2e.test_built_strategies import _prepared, _replayed, _signals_of, research
from tests.passed_steps import pass_steps
from tests.unit.strategy.built import CLOSE, above, below, side, single


if TYPE_CHECKING:
    from tests.e2e.harness import Atlas, Harness
    from tests.e2e.test_built_strategies import Research

__all__ = ["_prepared", "research"]  # fixtures

UK = ZoneInfo("Europe/London")
CURRENCY = {"CSPX": "USD", "VUAG": "GBP", "AAPL": "USD", "KO": "USD", "PEP": "USD", "MSFT": "USD"}
MARKET = {symbol: LONDON if symbol in {"CSPX", "VUAG"} else US for symbol in CURRENCY}


def _of(symbol: str) -> dict[str, Any]:
    return CLOSE | {"symbol": symbol}


def _average(days: int, symbol: str = "") -> dict[str, Any]:
    return {"type": "sma", "days": days, "source": _of(symbol)}


def _draft(name: str, symbol: str, reads: str, schedule: str = "daily") -> dict[str, Any]:
    """Follows the other symbol, and closes when that turns."""
    return {
        "symbol": symbol,
        "schedule": schedule,
        "definition": single(
            name,
            long=side(
                {"type": "any", "conditions": [above(_of(reads), _average(3, reads)), below(CLOSE, _average(9))]},
                stop={"type": "percent", "percent": 4},
                target={"type": "percent", "percent": 3},
                close_when=below(_of(reads), _average(3, reads)),
            ),
            size={"type": "capital", "percent": 50},
        ),
    }


def _breakout(name: str, symbol: str, reads: str) -> dict[str, Any]:
    """The same, but it enters only above the highest close of two days, on any day of the week."""
    draft = _draft(name, symbol, reads, "weekly")
    level = {"type": "level", "at": {"type": "highest", "days": 2, "source": CLOSE}}
    draft["definition"]["long"]["entry"] = level
    return draft


DRAFTS = {
    "london": _draft("london", "CSPX", "KO"),
    "new_york": _draft("new_york", "AAPL", "VUAG"),
    "weekly": _draft("weekly", "PEP", "VUAG", "weekly"),
    "at_home": _draft("at_home", "PEP", "KO"),
    "breakout": _breakout("breakout", "MSFT", "VUAG"),
}
READS = {name: draft["definition"]["long"]["close_when"]["left"]["symbol"] for name, draft in DRAFTS.items()}


class _Days:
    """Random prices of both markets around the traded days."""

    def __init__(self, seed: int, first: date, last: date) -> None:
        dice = random.Random(seed)  # noqa: S311 - not a secret
        begin = first - timedelta(days=130)
        self.sessions = {market.name: sessions_of(market, begin, last) for market in (LONDON, US)}
        self.traded = sorted({day for own in self.sessions.values() for day in own if day >= first})
        self.missing = "KO", [day for day in self.sessions["US"] if day >= first][3]
        self.jump = "VUAG", [day for day in self.sessions["LONDON"] if day >= first][5]
        self.rows: dict[str, list[matches.Bar]] = {}
        for symbol, market in MARKET.items():
            close, rows = dice.uniform(60, 140), []
            for day in self.sessions[market.name]:
                if (symbol, day) == self.jump:
                    close *= 1.4
                open_ = close * dice.uniform(0.985, 1.015)
                close = open_ * dice.uniform(0.98, 1.021)
                high, low = max(open_, close) * dice.uniform(1, 1.01), min(open_, close) * dice.uniform(0.99, 1)
                rows.append((day, *(round(price, 2) for price in (open_, high, low, close)), 1e6))
                close = rows[-1][4]
            self.rows[symbol] = rows  # type: ignore[assignment]

    def until(self, symbol: str, day: date) -> list[matches.Bar]:
        """The bars up to *day* that a provider has."""
        return [row for row in self.rows[symbol] if row[0] <= day and (symbol, row[0]) != self.missing]

    def due(self, market: str, day: date) -> set[str]:
        own = self.sessions[market]
        if day not in own:
            return set()
        new_week = own[own.index(day) - 1].isocalendar()[1] != day.isocalendar()[1]
        return {
            name
            for name, draft in DRAFTS.items()
            if MARKET[draft["symbol"]].name == market and (draft["schedule"] == "daily" or new_week)
        }

    def waits(self, market: str, day: date) -> bool:
        """Whether a strategy of *market* looks in vain for the missing bar this morning."""
        symbol, gone = self.missing
        newest = max(session for session in self.sessions["US"] if session < day)
        return newest == gone and any(READS[name] == symbol for name in self.due(market, day))


def _store(harness: Harness, prices: _Days, newest: date) -> None:
    """What ``research.py download`` and ``research.py rates`` would leave."""
    folder = harness.folder / "historical"
    folder.mkdir(exist_ok=True)
    store, metadata = ParquetStore(folder), MetadataIndex(folder / "metadata.sqlite")
    for symbol, currency in CURRENCY.items():
        rows = prices.until(symbol, newest)
        index = pd.DatetimeIndex([pd.Timestamp(row[0], tz="UTC") for row in rows])
        frame = pd.DataFrame([row[1:] for row in rows], columns=["open", "high", "low", "close", "volume"], index=index)
        store.write(frame, symbol, "STK", "1 day")
        metadata.update_last_downloaded(symbol, "STK", "SMART", currency, "1 day", datetime.now(UTC))
    days = pd.DatetimeIndex(pd.date_range(prices.rows["KO"][0][0], newest, tz="UTC"))
    rate = pd.DataFrame(1.25, index=days, columns=["open", "high", "low", "close"]).assign(volume=0.0)
    store.write(rate, "GBP.USD", "CASH", "1 day")
    metadata.close()


def _trade(harness: Harness, prices: _Days) -> None:
    broker = harness.broker
    weekdays = [prices.sessions["US"][0] + timedelta(days=n) for n in range(200)]
    broker.london = {"CSPX": "USD", "VUAG": "GBP"}
    broker.holidays = {day for day in weekdays if day not in prices.sessions["US"] and day <= prices.traded[-1]}
    broker.london_holidays = {
        day for day in weekdays if day not in prices.sessions["LONDON"] and day <= prices.traded[-1]
    }
    broker.pound_in_dollars = 1.25  # as the stored rates

    async def morning(atlas: Atlas, market: str, day: date, run: str, late: str, zone: ZoneInfo) -> None:
        await matches._refresh_equity(atlas)
        harness.set_time(f"{day}T{run}", zone)
        due, seen = prices.due(market, day), f"the run of {day} in {market}"
        if prices.waits(market, day):
            await atlas.settle(0.5)
            assert not {name for name in due if READS[name] == "KO"} & matches._answered(harness, day)
            harness.set_time(f"{day}T{late}", zone)
        await atlas.until(lambda: matches._answered(harness, day) >= due, seen)
        await matches._quiet(harness, atlas, before_open=True)

    async def session(atlas: Atlas, market: str, day: date) -> None:
        today = {s: row for s, rows in prices.rows.items() if MARKET[s].name == market for row in rows if row[0] == day}
        broker.open_market(market, **{symbol: row[1] for symbol, row in today.items()})
        await matches._quiet(harness, atlas)
        for symbol, row in today.items():
            await matches._walk(harness, atlas, symbol, row)

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        for day in prices.traded:
            for symbol in MARKET:
                broker.bars[symbol] = prices.until(symbol, day - timedelta(days=1))
                broker.prices.setdefault(symbol, broker.bars[symbol][-1][4])
            if day in prices.sessions["LONDON"]:
                await morning(atlas, "LONDON", day, "07:15:00", "07:41:00", UK)
                harness.set_time(f"{day}T08:00:01", UK)
                await session(atlas, "LONDON", day)
            if day in prices.sessions["US"]:
                for symbol in ("CSPX", "VUAG"):  # IBKR has a bar of the session that goes on in London
                    broker.bars[symbol] = prices.until(symbol, day)
                await morning(atlas, "US", day, "09:00:00", "09:21:00", US.zone)
            broker.close_market("LONDON")
            if day in prices.sessions["US"]:
                harness.set_time(f"{day}T09:30:01")
                await session(atlas, "US", day)
            harness.set_time(f"{day}T16:00:01")
            broker.close_market()
            broker.send_marks()
            await matches._quiet(harness, atlas)
        await atlas.stop()

    harness.set_time(f"{prices.traded[0]}T06:30:00", UK)
    assert harness.run(script, timeout=240) == 0


@pytest.mark.parametrize(
    ("seed", "first", "last"),
    [
        (
            3,
            date(2026, 8, 25),
            date(2026, 9, 11),
        ),  # 31 August is a holiday in London only, 7 September in New York only
        (4, date(2026, 10, 20), date(2026, 11, 6)),  # clocks change in London on 25 October, in New York a week later
    ],
    ids=["holidays", "clocks"],
)
def test_conditions_on_another_symbol_decide_live_as_they_were_tested(
    harness: Harness, research: Research, monkeypatch: pytest.MonkeyPatch, seed: int, first: date, last: date
) -> None:
    source = Path(__file__).parents[2] / "src/strategy/implementations/built_single.py"
    (harness.folder / "src/strategy/implementations/built_single.py").write_text(source.read_text(encoding="utf-8"))
    matches._settings(harness)
    monkeypatch.setattr(matches, "STRATEGIES", {name: (draft["symbol"], "", 0.0) for name, draft in DRAFTS.items()})
    monkeypatch.setattr(matches, "UNIVERSES", {})
    monkeypatch.setattr(position_changes, "EXIT_FILL_TIMEOUT_SECONDS", 0.5)
    prices = _Days(seed, first, last)
    harness.set_time(f"{first}T05:00:00", UK)
    _store(harness, prices, first - timedelta(days=1))

    start = f"{first - timedelta(days=28):%Y%m%d}"
    for name, draft in DRAFTS.items():
        path = harness.folder / f"{name}.json"
        path.write_text(json.dumps(draft), encoding="utf-8")
        assert research("define", "save", str(path))["version"] == 1
        tested = research("strategy-backtest", "--strategy", name, "--start", start, "--json")
        assert tested["kind"] == "finished", tested
        pass_steps(Path(harness.config["storage"]["strategy_registry_db"]), tested["run_id"], name)
        research("promote", "--run", tested["run_id"], "--strategy", name, "--json")
    harness.config["execution"]["strategies"] = list(DRAFTS)
    harness.config["capital"]["strategy_weights"] = dict.fromkeys(DRAFTS, 0.2)

    _trade(harness, prices)
    harness.assert_consistent()

    harness.set_time(f"{last + timedelta(days=1)}T07:00:00")
    _store(harness, prices, last)
    for name in DRAFTS:
        replayed = research("replay", name, "--json")
        assert replayed["kind"] == "finished", replayed
        signals, fills = _replayed(harness, replayed["run_id"])
        live = [
            (day, outcome, reason and reason.removeprefix("IBKR has "), wanted)
            for day, outcome, reason, wanted in _signals_of(harness, name)
        ]
        assert sorted(signals, key=str) == sorted(live, key=str)
        assert fills == matches._fills_of(harness, name)
        sent = [day for day, outcome, _reason, _wanted in live if outcome == "submitted"]
        sent_again = name == "breakout" and len({day for day in sent if (day - sent[0]).days < 5}) > 1
        assert fills or sent_again, f"{name} traded nothing, so it shows nothing"
        missed = [str(reason) for _day, outcome, reason, _wanted in live if outcome == "missed"]
        gone = prices.missing[1]
        texts = (
            [f"no daily bar of KO for {gone}", f"KO has no bar of {gone}"] if READS[name] == "KO" else ["VUAG moved"]
        )
        assert any(text in reason for reason in missed for text in texts), (name, missed)
