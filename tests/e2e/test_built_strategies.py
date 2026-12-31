"""Strategies built from components, all the way: saved, tested, promoted, traded by ``live.py``, and run again.

Every step runs the command that Adam uses, and only IBKR is simulated. The
trades of each release must equal those of its backtest over the same days.
"""

from __future__ import annotations

import json
import random
import sqlite3
import sys
from collections import defaultdict
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pandas as pd
import pytest

from src.cli.research import commands
from src.data.historical.metadata import MetadataIndex
from src.data.historical.parquet_store import ParquetStore
from src.execution.orders import position_changes
from tests.e2e import test_backtest_matches_live as matches
from tests.passed_steps import pass_steps
from tests.unit.strategy.built import CLOSE, above, below, number, ranked, side, single


if TYPE_CHECKING:
    from collections.abc import Callable

    from tests.e2e.harness import Atlas, Harness

    type Research = Callable[..., dict[str, Any]]

FIRST_DAY = date(2026, 8, 31)
HISTORY, TRADED = 90, 28
RSI2 = {"type": "rsi", "days": 2}


def _average(days: int, symbol: str = "") -> dict[str, Any]:
    return {"type": "sma", "days": days, "source": {"type": "price", "symbol": symbol}}


DRAFTS: dict[str, dict[str, Any]] = {
    "pullback": {
        "symbol": "AAPL",
        "definition": single(
            "pullback",
            long=side(
                {
                    "type": "any",
                    "conditions": [below(RSI2, number(45)), below(CLOSE, {"type": "bollinger", "width": 1})],
                },
                stop={"type": "atr", "multiple": 1.5, "days": 5},
                target={"type": "risk", "multiple": 1.5},
                close_when=above(RSI2, number(80)),
                close_after=5,
            ),
            size={"type": "risk", "percent": 1},
        ),
    },
    "both_ways": {
        "symbol": "KO",
        "definition": single(
            "both_ways",
            long=side(
                above(CLOSE, _average(4)),
                entry={"type": "limit", "at": {"type": "times", "left": CLOSE, "right": number(0.99)}},
                stop={"type": "percent", "percent": 4},
                target={"type": "percent", "percent": 3},
                close_when=below(CLOSE, _average(4)),
            ),
            short=side(
                {"type": "not", "condition": above(CLOSE, _average(4))},
                stop={"type": "percent", "percent": 4},
                target={"type": "percent", "percent": 3},
                close_after=3,
            ),
            size={"type": "capital", "percent": 60},
        ),
    },
    "weekly": {
        "symbol": "PEP",
        "schedule": "weekly",
        "definition": single(
            "weekly",
            long=side(
                above(CLOSE, number(5)),
                stop={
                    "type": "price",
                    "at": {"type": "times", "left": {"type": "lowest", "days": 9}, "right": number(0.96)},
                },
                target={"type": "percent", "percent": 9},
                close_when=below({"type": "change", "days": 5}, number(-1)),
            ),
            size={"type": "shares", "shares": 12},
        ),
    },
    "ranks": {
        "definition": ranked(
            "ranks",
            symbols=["JPM", "MCD", "PG", "WMT"],
            rank_by={"type": "change", "days": 5},
            only_if=above(CLOSE, {"type": "ema", "days": 6}),
            weights={"type": "inverse_volatility", "days": 10},
            invested=90,
            frequency="weekly",
        ),
    },
}
WEIGHT = 0.2


def _symbols(name: str) -> list[str]:
    return [DRAFTS[name]["symbol"]] if "symbol" in DRAFTS[name] else DRAFTS[name]["definition"]["symbols"]


def _bars(seed: int) -> tuple[list[date], dict[str, list[matches.Bar]]]:
    """Random prices, too narrow for the stop-loss and the target of one entry within a day."""
    dice = random.Random(seed)  # noqa: S311 — not a secret
    days: list[date] = []
    day = FIRST_DAY - timedelta(days=HISTORY * 2)
    while len([one for one in days if one >= FIRST_DAY]) < TRADED:
        if day.weekday() < 5 and day not in {
            date(2026, 4, 3),
            date(2026, 5, 25),
            date(2026, 6, 19),
            date(2026, 7, 3),
            date(2026, 9, 7),
        }:
            days.append(day)
        day += timedelta(days=1)
    bars: dict[str, list[matches.Bar]] = {}
    for symbol in sorted({symbol for name in DRAFTS for symbol in _symbols(name)}):
        close, rows = dice.uniform(60, 140), []
        for one in days:
            open_ = close * dice.uniform(0.985, 1.015)
            close = open_ * dice.uniform(0.98, 1.021)
            high, low = max(open_, close) * dice.uniform(1, 1.01), min(open_, close) * dice.uniform(0.99, 1)
            rows.append((one, *(round(price, 2) for price in (open_, high, low, close)), 1e6))
            close = rows[-1][4]
        bars[symbol] = rows  # type: ignore[assignment]
    return days, bars


def _store(harness: Harness, bars: dict[str, list[matches.Bar]], before: date) -> None:
    """What ``research.py download`` and ``research.py rates`` would leave."""
    folder = harness.folder / "historical"
    folder.mkdir(exist_ok=True)
    store, metadata = ParquetStore(folder), MetadataIndex(folder / "metadata.sqlite")
    for symbol, every_row in bars.items():
        rows = [row for row in every_row if row[0] < before]
        index = pd.DatetimeIndex([pd.Timestamp(row[0], tz="UTC") for row in rows])
        frame = pd.DataFrame([row[1:] for row in rows], columns=["open", "high", "low", "close", "volume"], index=index)
        store.write(frame, symbol, "STK", "1 day")
        metadata.update_last_downloaded(symbol, "STK", "SMART", "USD", "1 day", datetime.now(UTC))
        store.write(frame.assign(open=1.25, high=1.25, low=1.25, close=1.25, volume=0.0), "GBP.USD", "CASH", "1 day")
    metadata.close()


@pytest.fixture
def research(harness: Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Research:
    """Runs ``research.py`` with the options given, and returns the last line that it wrote."""

    def run(*options: str) -> dict[str, Any]:
        _config, path = harness.write_config()
        monkeypatch.setattr(sys, "argv", ["research.py", "--config", str(path), *options])
        capsys.readouterr()
        with pytest.raises(SystemExit) as ended:
            commands.main()
        output = capsys.readouterr()
        assert ended.value.code == 0, output
        answer: dict[str, Any] = json.loads([line for line in output.out.splitlines() if line.startswith("{")][-1])
        return answer

    return run


@pytest.fixture(autouse=True)
def _prepared(monkeypatch: pytest.MonkeyPatch) -> None:
    """The helpers of the other comparison follow the strategies that it names."""
    singles = {name: (draft["symbol"], "", 0.0) for name, draft in DRAFTS.items() if "symbol" in draft}
    monkeypatch.setattr(matches, "STRATEGIES", singles)
    monkeypatch.setattr(
        matches, "UNIVERSES", {name: (_symbols(name), "", 0.0) for name in DRAFTS if name not in singles}
    )
    monkeypatch.setattr(position_changes, "CANCEL_TIMEOUT_SECONDS", 2.0)
    monkeypatch.setattr(position_changes, "EXIT_FILL_TIMEOUT_SECONDS", 0.5)


def _trade(harness: Harness, days: list[date], bars: dict[str, list[matches.Bar]]) -> None:
    broker = harness.broker
    broker.holidays.add(matches.LABOR_DAY)
    broker.pound_in_dollars = 1.25  # as the stored rates
    start = next(place for place, day in enumerate(days) if day >= FIRST_DAY)

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        for place, day in enumerate(days[start:], start=start):
            for symbol, rows in bars.items():
                broker.bars[symbol] = rows[:place]
                broker.prices[symbol] = rows[place - 1][4]
            await matches._refresh_equity(atlas)
            harness.set_time(f"{day}T09:00:00")
            new_week = days[place - 1].isocalendar()[1] != day.isocalendar()[1]
            due = set(DRAFTS) if new_week else {"pullback", "both_ways"}
            await atlas.until(lambda day=day, due=due: matches._answered(harness, day) >= due, f"the run of {day}")
            await matches._quiet(harness, atlas, before_open=True)
            harness.set_time(f"{day}T09:30:01")
            broker.open_market(**{symbol: rows[place][1] for symbol, rows in bars.items()})
            await matches._quiet(harness, atlas)
            for symbol, rows in bars.items():
                await matches._walk(harness, atlas, symbol, rows[place])
            harness.set_time(f"{day}T16:00:01")
            broker.close_market()
            broker.send_marks()
            await matches._quiet(harness, atlas)
        await atlas.stop()

    harness.set_time(f"{days[start]}T08:30:00")
    assert harness.run(script, timeout=240) == 0


@pytest.mark.parametrize("seed", [8, 11])
def test_what_was_built_trades_as_it_was_tested(harness: Harness, research: Research, seed: int) -> None:
    for file in ("built_single", "built_ranked"):
        source = Path(__file__).parents[2] / f"src/strategy/implementations/{file}.py"
        (harness.folder / f"src/strategy/implementations/{file}.py").write_text(source.read_text(encoding="utf-8"))
    matches._settings(harness)
    days, bars = _bars(seed)
    harness.set_time(f"{FIRST_DAY}T07:00:00")
    _store(harness, bars, before=FIRST_DAY)

    for name, draft in DRAFTS.items():
        path = harness.folder / f"{name}.json"
        path.write_text(json.dumps(draft), encoding="utf-8")
        assert research("define", "save", str(path))["version"] == 1
        tested = research("strategy-backtest", "--strategy", name, "--start", "20260803", "--json")
        assert tested["kind"] == "finished", tested
        pass_steps(Path(harness.config["storage"]["strategy_registry_db"]), tested["run_id"], name)
        research("promote", "--run", tested["run_id"], "--strategy", name, "--json")
    # What is built after the test must change nothing.
    changed = DRAFTS["weekly"] | {"definition": single("weekly", long=side(above(CLOSE, number(9999))))}
    path = harness.folder / "changed.json"
    path.write_text(json.dumps(changed), encoding="utf-8")
    assert research("define", "save", str(path))["version"] == 2

    harness.config["execution"]["strategies"] = list(DRAFTS)
    harness.config["capital"]["strategy_weights"] = dict.fromkeys(DRAFTS, WEIGHT)
    _trade(harness, days, bars)
    harness.assert_consistent()

    harness.set_time(f"{days[-1] + timedelta(days=1)}T07:00:00")
    _store(harness, bars, before=days[-1] + timedelta(days=1))
    reasons: set[str] = set()
    sides: set[str] = set()
    for name in DRAFTS:
        replayed = research("replay", name, "--json")
        assert replayed["kind"] == "finished", replayed
        signals, fills = _replayed(harness, replayed["run_id"])
        assert signals == _signals_of(harness, name)
        assert fills == matches._fills_of(harness, name)
        exits = harness.rows(
            "live_state",
            "SELECT side, exit_reason FROM strategy_trades WHERE strategy_name = ? AND exit_reason IS NOT NULL",
            name,
        )
        assert exits, f"{name} closed no position, so it shows nothing"
        reasons |= {str(reason).split(":")[0] for _side, reason in exits}
        sides |= {str(one) for one, _reason in exits}
    assert {"closing rule", "held for 3 trading days", "stop_loss", "take_profit"} <= reasons
    assert len(sides) == 2  # long and short positions were closed


def _signals_of(harness: Harness, name: str) -> list[tuple[Any, ...]]:
    query = (
        "SELECT recorded_at, outcome, reason, COALESCE(target_quantity, 0) FROM strategy_signals "
        "WHERE strategy_name = ? ORDER BY id"
    )
    rows = harness.rows("audit", query, name)
    return sorted(((datetime.fromisoformat(at).date(), *rest) for at, *rest in rows), key=str)


def _replayed(harness: Harness, run_id: str) -> tuple[list[tuple[Any, ...]], dict[matches.Fill, float]]:
    """The signals and the fills of a run."""
    with closing(sqlite3.connect(harness.config["storage"]["strategy_registry_db"])) as connection:
        signals = connection.execute(
            "SELECT day, outcome, reason, COALESCE(wanted, 0) FROM backtest_signals WHERE run_id = ?", (run_id,)
        ).fetchall()
        orders = connection.execute(
            "SELECT day, symbol, action, fill_price, filled_quantity FROM backtest_orders AS orders "
            "JOIN backtest_signals AS signals ON signals.run_id = orders.run_id AND signals.number = signal_number "
            "WHERE orders.run_id = ? AND fill_price IS NOT NULL",
            (run_id,),
        ).fetchall()
        orders += connection.execute(
            "SELECT exit_day, symbol, CASE side WHEN 'long' THEN 'SELL' ELSE 'BUY' END, exit_price, quantity "
            "FROM backtest_trades WHERE run_id = ? AND exit_reason IN ('stop_loss', 'take_profit')",
            (run_id,),
        ).fetchall()
    fills: dict[matches.Fill, float] = defaultdict(float)
    for day, symbol, action, price, quantity in orders:
        fills[date.fromisoformat(day), symbol, action, price] += quantity
    return sorted(((date.fromisoformat(day), *rest) for day, *rest in signals), key=str), fills
