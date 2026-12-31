"""Prices that IBKR did not report, entered from the statement (R91)."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import live
import pytest

from src.core.config import SystemConfig
from src.core.errors import StateError
from src.execution.orders.execution import VirtualLedger
from src.execution.state.outside_changes import Difference
from src.execution.state.trade_prices import enter_price, enter_price_while_stopped, open_prices
from tests.unit.execution.position_doubles import run


if TYPE_CHECKING:
    from pathlib import Path

    from tests.unit.execution.position_doubles import World


def _d(value: str | int) -> Decimal:
    return Decimal(value)


def _outside(world: World, broker: int, *, symbol: str = "AAPL") -> None:
    """A change outside Atlas of which no execution is reported, so that the price is an estimate."""
    atlas = sum((held[symbol].quantity for held in world.ledger.get_all_positions().values() if symbol in held), _d(0))
    difference = Difference(symbol=symbol, currency=world.rates.currency_of(symbol), atlas=atlas, broker=_d(broker))
    world.changes.take_over([difference], [], "running")


def _enter(world: World, trade_id: int, price: str | int, *, strategy: str = "s", symbol: str = "AAPL") -> None:
    """As the running process does it, and checks that a restart would see the same."""
    name, found, entry = enter_price(world.state.get_connection(), trade_id, _d(price))
    assert (name, found) == (strategy, symbol)
    world.ledger.put_entry(name, found, entry)
    fresh = VirtualLedger(world.rates)
    world.state.rehydrate_positions(fresh)
    kept, lots, realised = world.ledger.entry(name, symbol)
    again, again_lots, again_realised = fresh.entry(name, symbol)
    assert kept is not None
    assert again is not None
    for field in ("quantity", "avg_entry_price", "realized_pnl", "entry_time", "perm_id", "close_reason", "currency"):
        assert getattr(kept, field) == getattr(again, field), field
    assert [(lot.price, lot.remaining) for lot in lots] == [(lot.price, lot.remaining) for lot in again_lots]
    assert world.ledger.realized(name, symbol) == fresh.realized(name, symbol)


def _position(world: World, symbol: str = "AAPL", strategy: str = "s") -> tuple[Any, ...]:
    held = world.ledger.get_position(strategy, symbol)
    return held.quantity, held.avg_entry_price, held.realized_pnl


def _database(world: World) -> list[list[tuple[Any, ...]]]:
    return [world.rows("SELECT * FROM strategy_trades"), world.rows("SELECT * FROM strategy_positions")]


def test_the_trades_without_a_price_are_listed(tmp_path: Path) -> None:
    async def body(world: World) -> None:
        conn = world.state.get_connection()
        assert open_prices(conn) == []
        world.fill(100, 100)
        _outside(world, 60)
        _outside(world, 30, symbol="VUAG")
        first, second = open_prices(conn)
        assert (first.trade_id, first.strategy_name, first.symbol, first.side) == (2, "s", "AAPL", "SELL")
        assert (first.quantity, first.estimate, first.currency) == (_d(40), _d(100), "USD")
        assert (second.strategy_name, second.symbol, second.side, second.currency) == ("orphan", "VUAG", "BUY", "GBP")
        assert str(first).startswith("trade 2: s, SELL 40 AAPL, found on ")
        assert str(first).endswith("counted with 100.0 USD so far")

    run(tmp_path, body)


def test_a_closing_trade(tmp_path: Path) -> None:
    async def body(world: World) -> None:
        world.fill(100, 100)
        _outside(world, 60)
        assert _position(world) == (60, 100, 0)
        _enter(world, 2, 105)
        assert _position(world) == (60, 100, 200)
        assert world.ledger.realized("s", "AAPL")["USD"].total == 200
        assert world.ledger.realized("s", "AAPL")["GBP"].total == 160
        assert world.rows("SELECT fill_price, realized_pnl_delta, price_unknown FROM strategy_trades WHERE id = 2") == [
            (105.0, 200.0, 0)
        ]
        assert open_prices(world.state.get_connection()) == []

    run(tmp_path, body)


def test_an_opening_trade(tmp_path: Path) -> None:
    async def body(world: World) -> None:
        _outside(world, 30)
        _enter(world, 1, "52.5", strategy="orphan")
        assert _position(world, strategy="orphan") == (30, _d("52.5"), 0)

    run(tmp_path, body, last_price=lambda _symbol: _d(50))


def test_later_trades_are_worked_out_again(tmp_path: Path) -> None:
    async def body(world: World) -> None:
        world.fill(100, 100)
        _outside(world, 150)  # fifty more, counted at 100
        world.fill(-120, 130)
        world.fill(-10, 140)
        assert _position(world) == (20, 100, 4000)
        _enter(world, 2, 70)
        # first in, first out: 100 at 100 and 20 at 70, then 10 at 70
        assert _position(world) == (20, 70, 100 * 30 + 20 * 60 + 10 * 70)
        assert world.rows("SELECT realized_pnl_delta FROM strategy_trades ORDER BY id") == [
            (0.0,),
            (0.0,),
            (4200.0,),
            (700.0,),
        ]

    run(tmp_path, body)


def test_shares_from_a_split_cost_nothing(tmp_path: Path) -> None:
    async def body(world: World) -> None:
        world.fill(100, 100)
        _outside(world, 200)
        _enter(world, 2, 0)
        assert _position(world) == (200, 50, 0)

    run(tmp_path, body)


def test_closed_completely_keeps_its_reason_and_entry_time(tmp_path: Path) -> None:
    async def body(world: World) -> None:
        world.fill(100, 100)
        _outside(world, 0)
        before = world.ledger.get_position("s", "AAPL")
        _enter(world, 2, 90)
        after = world.ledger.get_position("s", "AAPL")
        assert (after.quantity, after.realized_pnl) == (0, -1000)
        assert (after.entry_time, after.perm_id, after.close_reason, after.sec_type) == (
            before.entry_time,
            before.perm_id,
            "reconciliation_adopt",
            "STK",
        )

    run(tmp_path, body)


def test_the_rates_are_those_of_the_trade_not_of_today(tmp_path: Path) -> None:
    async def body(world: World) -> None:
        world.fill(100, 100, symbol="VUAG")
        _outside(world, 60, symbol="VUAG")
        world.rates.pound = _d(2)
        _enter(world, 2, 110, symbol="VUAG")
        realised = world.ledger.realized("s", "VUAG")
        assert (realised["GBP"].total, realised["USD"].total) == (400, 500)

    run(tmp_path, body)


@pytest.mark.parametrize("trade_id", [1, 99], ids=["price known", "no such trade"])
def test_only_a_trade_without_a_price_takes_one(tmp_path: Path, trade_id: int) -> None:
    async def body(world: World) -> None:
        world.fill(100, 100)
        _outside(world, 60)
        before = _database(world)
        with pytest.raises(StateError, match="does not exist, or its price is known already"):
            enter_price(world.state.get_connection(), trade_id, _d(1))
        assert _database(world) == before

    run(tmp_path, body)


def test_a_second_price_is_refused(tmp_path: Path) -> None:
    async def body(world: World) -> None:
        world.fill(100, 100)
        _outside(world, 60)
        _enter(world, 2, 105)
        with pytest.raises(StateError, match="known already"):
            enter_price(world.state.get_connection(), 2, _d(106))

    run(tmp_path, body)


@pytest.mark.parametrize(
    ("spoil", "why"),
    [
        ("UPDATE strategy_trades SET gbp_rate = NULL WHERE id = 1", "no exchange rate yet"),
        ("UPDATE strategy_trades SET usd_rate = NULL WHERE id = 2", "no exchange rate yet"),
        ("UPDATE strategy_positions SET quantity = 55", "do not add up to its position"),
        ("DELETE FROM strategy_positions", "do not add up to its position"),
    ],
)
def test_a_position_that_cannot_be_worked_out_is_left_alone(tmp_path: Path, spoil: str, why: str) -> None:
    async def body(world: World) -> None:
        world.fill(100, 100)
        _outside(world, 60)
        conn = world.state.get_connection()
        conn.execute(spoil)
        conn.commit()
        before = _database(world)
        with pytest.raises(StateError, match=why):
            enter_price(conn, 2, _d(105))
        assert _database(world) == before

    run(tmp_path, body)


def test_a_price_that_cannot_be_saved_changes_nothing(tmp_path: Path) -> None:
    async def body(world: World) -> None:
        world.fill(100, 100)
        _outside(world, 60)
        conn = world.state.get_connection()
        conn.execute(
            "CREATE TRIGGER full BEFORE INSERT ON strategy_positions BEGIN SELECT RAISE(ABORT, 'disk full'); END"
        )
        before = _database(world)
        with pytest.raises(sqlite3.Error, match="disk full"):
            enter_price(conn, 2, _d(105))
        assert _database(world) == before

    run(tmp_path, body)


def test_while_atlas_does_not_run(tmp_path: Path) -> None:
    async def body(world: World) -> None:
        world.fill(100, 100)
        _outside(world, 60)

    run(tmp_path, body)
    database = tmp_path / "live_state.sqlite"
    enter_price_while_stopped(database, 2, _d(105))
    with closing(sqlite3.connect(database)) as conn:
        assert conn.execute("SELECT realized_pnl FROM strategy_positions").fetchall() == [(200.0,)]
        assert open_prices(conn) == []
    with pytest.raises(StateError):
        enter_price_while_stopped(database, 2, _d(105))


# ── python live.py price ─────────────────────────────────────────────────


def _config(tmp_path: Path) -> SystemConfig:
    return SystemConfig.model_validate({"storage": {"live_state_db": str(tmp_path / "live_state.sqlite")}})


def _with_an_open_price(tmp_path: Path) -> None:
    async def body(world: World) -> None:
        world.fill(100, 100)
        _outside(world, 60)

    run(tmp_path, body)


@pytest.fixture
def _in_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The lock of the trading process is in ``data/`` of the working folder."""
    monkeypatch.chdir(tmp_path)


@pytest.mark.usefixtures("_in_tmp")
def test_without_a_database(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert live._trade_prices(_config(tmp_path), None, None) == 1
    assert "no state database" in capsys.readouterr().err
    assert not (tmp_path / "live_state.sqlite").exists()


@pytest.mark.usefixtures("_in_tmp")
@pytest.mark.parametrize(
    ("trade", "price"),
    [(2, None), (None, "1"), (2, "-0.01"), (2, "NaN"), (2, "Infinity")],
    ids=["no price", "no trade", "negative", "nan", "infinite"],
)
def test_arguments_that_are_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], trade: int | None, price: str | None
) -> None:
    _with_an_open_price(tmp_path)
    assert live._trade_prices(_config(tmp_path), trade, None if price is None else _d(price)) == 1
    assert "give both --trade and --price" in capsys.readouterr().err
    with closing(sqlite3.connect(tmp_path / "live_state.sqlite")) as conn:
        assert len(open_prices(conn)) == 1


@pytest.mark.usefixtures("_in_tmp")
def test_list_and_enter(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _with_an_open_price(tmp_path)
    config = _config(tmp_path)
    assert live._trade_prices(config, None, None) == 0
    assert "trade 2: s, SELL 40 AAPL" in capsys.readouterr().out
    assert live._trade_prices(config, 7, _d(1)) == 1
    assert "trade 7 does not exist" in capsys.readouterr().err
    assert live._trade_prices(config, 2, _d(0)) == 0
    assert "Trade 2 now counts with a price of 0" in capsys.readouterr().out
    assert live._trade_prices(config, None, None) == 0
    assert "The price of every trade is known." in capsys.readouterr().out


@pytest.mark.usefixtures("_in_tmp")
def test_a_database_that_cannot_be_read(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "live_state.sqlite").write_bytes(b"")
    assert live._trade_prices(_config(tmp_path), None, None) == 1
    assert "Error:" in capsys.readouterr().err


@pytest.mark.usefixtures("_in_tmp")
@pytest.mark.parametrize(("answer", "code"), [({"message": "done by the process"}, 0), (None, 1)])
def test_a_running_process_enters_it_itself(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    answer: dict[str, str] | None,
    code: int,
) -> None:
    _with_an_open_price(tmp_path)
    ask = AsyncMock(return_value=answer)
    monkeypatch.setattr(live, "_ask_live", ask)
    monkeypatch.setattr("src.core.file_lock.is_locked", lambda _path: True)
    config = _config(tmp_path)
    assert live._trade_prices(config, 2, _d("105.5")) == code
    ask.assert_awaited_once_with(config, "/api/trades/2/price", {"price": "105.5"})
    assert ("done by the process" in capsys.readouterr().out) == (answer is not None)
    with closing(sqlite3.connect(tmp_path / "live_state.sqlite")) as conn:
        assert len(open_prices(conn)) == 1, "the command itself writes nothing"


def test_a_price_that_is_no_number_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        live._build_parser().parse_args(["price", "--trade", "1", "--price", "abc"])
    assert "not a number: 'abc'" in capsys.readouterr().err
