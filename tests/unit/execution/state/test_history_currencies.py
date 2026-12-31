"""Currency exposure in the daily records, and ``audit.sqlite`` from before they had currencies."""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest
import time_machine

from src.core.config import ListingConfig
from src.core.currency import NewestRate
from src.execution.orders.execution import VirtualLedger
from src.execution.orders.prices import PriceBook
from src.execution.orders.rates import LiveRates
from src.execution.state.history import HISTORY_DDLS, EquityRecorder, HistoryStore
from tests.unit.execution.state.test_currency_state import _context, _open


if TYPE_CHECKING:
    from pathlib import Path


ZERO = Decimal(0)


def _rows(database: Path, sql: str) -> list[tuple[Any, ...]]:
    with closing(sqlite3.connect(database)) as connection:
        return connection.execute(sql).fetchall()


# ── What depends on each currency ────────────────────────────────────────────

_LONDON = {"primary_exchange": "LSEETF", "currency": "GBP", "market": "LONDON"}
_LISTINGS = {"VUAG": ListingConfig(**_LONDON, exposure="USD"), "VUKE": ListingConfig(**_LONDON)}


def _listing(symbol: str) -> ListingConfig:
    return _LISTINGS.get(symbol, ListingConfig())


class _Source:
    async def newest_rate(self, contract: Any) -> NewestRate:
        return NewestRate(Decimal("1.25"), datetime.now(UTC))


class _Store:
    def load_rate(self, pair: tuple[str, str]) -> NewestRate | None:
        return None

    def save_rate(self, pair: tuple[str, str], rate: NewestRate) -> None:
        pass


class _Equity:
    async def get_equity(self) -> Decimal:
        return Decimal(100_000)


def test_a_fund_in_pounds_that_holds_dollar_shares_is_recorded_as_dollars(tmp_path: Path) -> None:
    database = tmp_path / "audit.sqlite"
    with closing(sqlite3.connect(database)) as connection, connection:
        for ddl in HISTORY_DDLS:
            connection.execute(ddl)
    rates = LiveRates("GBP", lambda symbol: _listing(symbol).currency, _Source())
    asyncio.run(rates.start(_Store()))
    ledger = VirtualLedger(rates)
    for strategy, symbol, quantity in [("s", "VUAG", 10), ("s", "VUKE", 3), ("t", "VUAG", -4)]:
        ledger.on_fill(
            strategy_name=strategy,
            symbol=symbol,
            fill_qty=Decimal(quantity),
            fill_price=Decimal(100),
            perm_id=1,
            timestamp=datetime.now(UTC),
        )
    prices = PriceBook(gateway=MagicMock())
    prices.cash = {"GBP": Decimal(500), "USD": Decimal(-20)}
    prices.broker_net_liquidation, prices.account_currency = Decimal(1000), "GBP"
    allocator = MagicMock()
    allocator.get_all_summaries.return_value = {}
    recorder = EquityRecorder(
        history=HistoryStore(database),
        equity_provider=_Equity(),  # type: ignore[arg-type]
        ledger=ledger,
        allocator=allocator,
        initial_equity={"GBP": Decimal(100_000), "USD": Decimal(125_000)},
        commissions=lambda _view: {},
        prices=prices,
        rates=rates,
        exposure_currency=lambda symbol: _listing(symbol).exposure_currency,
    )

    with time_machine.travel(datetime(2026, 12, 29, 15, tzinfo=UTC), tick=False):
        asyncio.run(recorder.record())

    query = (
        "SELECT strategy_name, currency, exposure_gbp, exposure_usd, cash FROM currency_exposure "
        "ORDER BY strategy_name, currency"
    )
    assert _rows(database, query) == [
        ("", "GBP", 300.0, 375.0, 500.0),
        ("", "USD", 600.0, 750.0, -20.0),  # 10 long and 4 short
        ("s", "GBP", 300.0, 375.0, None),
        ("s", "USD", 1000.0, 1250.0, None),
        ("t", "USD", -400.0, -500.0, None),
    ]
    broker = "SELECT currency, broker_net_liquidation FROM portfolio_equity ORDER BY currency"
    assert _rows(database, broker) == [("GBP", 1000.0), ("USD", 1250.0)]


# ── audit.sqlite of version 3 ────────────────────────────────────────────────

_VERSION_3 = """
CREATE TABLE strategy_signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT, recorded_at TEXT NOT NULL, bar_time TEXT, strategy_name TEXT NOT NULL,
    strategy_type TEXT NOT NULL, symbol TEXT, signal INTEGER, target_quantity REAL, confidence REAL,
    limit_price REAL, stop_price REAL, target_price REAL, last_price REAL, outcome TEXT NOT NULL, reason TEXT,
    order_id INTEGER, rebalance_id TEXT, release_id TEXT, capital REAL, account_equity REAL, entry_block TEXT
);
CREATE INDEX idx_strategy_signals_strategy ON strategy_signals (strategy_name, recorded_at);
CREATE INDEX idx_strategy_signals_rebalance ON strategy_signals (rebalance_id);
CREATE TABLE portfolio_equity (
    session_date TEXT PRIMARY KEY, as_of TEXT NOT NULL, equity REAL NOT NULL, initial_equity REAL NOT NULL,
    exposure REAL NOT NULL, broker_net_liquidation REAL
);
CREATE TABLE strategy_equity (
    session_date TEXT NOT NULL, strategy_name TEXT NOT NULL, as_of TEXT NOT NULL, realized_pnl REAL NOT NULL,
    unrealized_pnl REAL NOT NULL, commission REAL NOT NULL, exposure REAL NOT NULL, market_value REAL NOT NULL,
    open_positions INTEGER NOT NULL, allocated REAL, PRIMARY KEY (session_date, strategy_name)
);
CREATE TABLE schema_version (version INTEGER NOT NULL, applied_at TEXT NOT NULL);
INSERT INTO schema_version VALUES (1, 'x'), (2, 'x'), (3, 'x');
"""

_OLD_ROWS = """
INSERT INTO strategy_signals (recorded_at, strategy_name, strategy_type, outcome, capital, account_equity)
    VALUES ('a', 's', 'single_symbol', 'submitted', 500, 1000), ('b', 's', 'single_symbol', 'missed', NULL, NULL);
INSERT INTO portfolio_equity VALUES
    ('2026-12-28', 'a', 100499, 100000, 10500, 99000),
    ('2026-12-29', 'b', 99990, 100000, 0, NULL);
INSERT INTO strategy_equity VALUES
    ('2026-12-28', 's', 'a', 0, 500, 1, 10500, 10500, 1, 50000),
    ('2026-12-28', 't', 'a', 2, 0, 2.5, 0, 0, 0, NULL),
    ('2026-12-28', 'u', 'a', 0, 3, 0, 0, 0, 0, NULL);
"""

_TABLES = ("strategy_signals", "portfolio_equity", "strategy_equity", "currency_exposure")


def _version_3(folder: Path, rows: str = "") -> Path:
    with closing(sqlite3.connect(folder / "audit.sqlite")) as connection:
        connection.executescript(_VERSION_3 + rows)
    return folder / "audit.sqlite"


def _start(folder: Path) -> None:
    """Start the state persistence, which migrates both databases."""

    async def body() -> None:
        async with _open(folder):
            pass

    asyncio.run(body())


def _layout(database: Path) -> dict[str, list[tuple[Any, ...]]]:
    return {table: _rows(database, f"PRAGMA table_info({table})") for table in _TABLES}


def test_old_equity_becomes_the_dollar_view_without_currency_profit(tmp_path: Path) -> None:
    database = _version_3(tmp_path, _OLD_ROWS)
    assert _context(tmp_path).audit_db_path == database

    _start(tmp_path)

    assert _rows(database, "SELECT MAX(version) FROM schema_version") == [(4,)]
    columns = (
        "session_date, currency, as_of, equity, initial_equity, price_pnl, currency_pnl, commission, exposure, "
        "broker_net_liquidation"
    )
    paid = 1 + 2.5
    assert _rows(database, f"SELECT {columns} FROM portfolio_equity ORDER BY session_date") == [  # noqa: S608 — names from this file
        ("2026-12-28", "USD", "a", 100499.0, 100000.0, 499 + paid, 0.0, paid, 10500.0, 99000.0),
        ("2026-12-29", "USD", "b", 99990.0, 100000.0, -10.0, 0.0, 0.0, 0.0, None),
    ]
    columns = (
        "session_date, strategy_name, currency, as_of, realized_pnl, unrealized_pnl, price_pnl, currency_pnl, "
        "commission, exposure, market_value, open_positions, allocated"
    )
    assert _rows(database, f"SELECT {columns} FROM strategy_equity ORDER BY strategy_name") == [  # noqa: S608 — names from this file
        ("2026-12-28", "s", "USD", "a", 0.0, 500.0, 500.0, 0.0, 1.0, 10500.0, 10500.0, 1, 50000.0),
        ("2026-12-28", "t", "USD", "a", 2.0, 0.0, 2.0, 0.0, 2.5, 0.0, 0.0, 0, None),
        ("2026-12-28", "u", "USD", "a", 0.0, 3.0, 3.0, 0.0, 0.0, 0.0, 0.0, 0, None),
    ]
    signals = "SELECT recorded_at, capital, base_currency FROM strategy_signals ORDER BY id"
    assert _rows(database, signals) == [("a", 500.0, "USD"), ("b", None, None)]
    assert _rows(database, "SELECT name FROM sqlite_master WHERE name LIKE '%_v3'") == []
    assert _rows(database, "SELECT COUNT(*) FROM currency_exposure") == [(0,)]


def test_a_second_start_leaves_the_migrated_rows(tmp_path: Path) -> None:
    database = _version_3(tmp_path, _OLD_ROWS)
    _start(tmp_path)
    before = [_rows(database, f"SELECT * FROM {table}") for table in _TABLES]  # noqa: S608 — names from this file

    _start(tmp_path)

    assert [_rows(database, f"SELECT * FROM {table}") for table in _TABLES] == before  # noqa: S608 — names from this file


@pytest.mark.parametrize("rows", ["", _OLD_ROWS], ids=["empty", "with rows"])
def test_a_migrated_database_has_the_layout_of_a_new_one(tmp_path: Path, rows: str) -> None:
    (tmp_path / "old").mkdir()
    (tmp_path / "new").mkdir()
    migrated = _version_3(tmp_path / "old", rows)

    _start(tmp_path / "old")
    _start(tmp_path / "new")

    assert _layout(migrated) == _layout(tmp_path / "new" / "audit.sqlite")
    assert all(_layout(migrated).values())
