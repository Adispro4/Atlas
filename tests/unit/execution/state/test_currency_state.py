"""Currencies and exchange rates in the state database."""

from __future__ import annotations

import asyncio
import itertools
import logging
import sqlite3
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path  # noqa: TC003 — used at runtime
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest

from src.core.config import SystemConfig
from src.core.context import LiveContext
from src.core.currency import VIEW_CURRENCIES, NewestRate
from src.core.errors import IBKRError, StateError
from src.core.request_ids import RequestIdDispenser
from src.execution.orders.execution import ExecutionManager, VirtualLedger, VirtualPosition
from src.execution.orders.risk import RiskGate
from src.execution.state._position_utils import compute_net_virtual_positions, identity_by_symbol
from src.execution.state.rate_history import complete_trades
from src.execution.state.state import CURRENT_SCHEMA_VERSION, StatePersistence
from src.gateway.order_ids import OrderIdDispenser


if TYPE_CHECKING:
    from collections.abc import Callable, Mapping


ZERO = Decimal(0)
START = datetime(2026, 12, 1, 15, tzinfo=UTC)


class Rates:
    """AAPL and MSFT trade in dollars, VUAG and VUSA in pounds. ``pound`` is a pound in dollars."""

    def __init__(self, pound: str = "1.25", **listed: str) -> None:
        self.pound = Decimal(pound)
        self.listed = {"VUAG": "GBP", "VUSA": "GBP", **listed}

    def currency_of(self, symbol: str) -> str:
        return self.listed.get(symbol, "USD")

    def in_views(self, currency: str) -> Mapping[str, Decimal]:
        if currency == "USD":
            return {"GBP": Decimal(1) / self.pound, "USD": Decimal(1)}
        return {"GBP": Decimal(1), "USD": self.pound}


def _context(tmp_path: Path) -> LiveContext:
    queue: Any = MagicMock()
    queue.async_q.get_nowait.side_effect = asyncio.QueueEmpty
    return LiveContext(
        config=SystemConfig(),
        janus_queue=queue,
        request_id_dispenser=RequestIdDispenser(start_id=1000),
        order_id_dispenser=OrderIdDispenser(db_path=tmp_path / "order_ids.sqlite", start_id=100),
        state_db_path=tmp_path / "live_state.sqlite",
        audit_db_path=tmp_path / "audit.sqlite",
    )


@asynccontextmanager
async def _open(tmp_path: Path, rates: Rates | None = None):  # type: ignore[no-untyped-def]
    ledger = VirtualLedger(rates or Rates())
    async with StatePersistence(_context(tmp_path), ledger) as state:
        yield state, ledger


def _run(body: Callable[[], Any]) -> Any:
    return asyncio.run(body())


def _manager(tmp_path: Path, state: StatePersistence, ledger: VirtualLedger) -> ExecutionManager:
    context = _context(tmp_path)
    kill = asyncio.Event()
    return ExecutionManager(
        context=context,
        gateway=MagicMock(),
        kill_switch_event=kill,
        risk_gate=RiskGate(config=context.config, kill_switch_event=kill),
        ledger=ledger,
        state_persistence=state,
    )


_ids = itertools.count(1)


def _fill(
    manager: ExecutionManager,
    quantity: int,
    price: int,
    *,
    symbol: str = "AAPL",
    strategy: str = "s",
    commission: tuple[str, str] | None = None,
) -> str:
    number = next(_ids)
    exec_id = f"exec{number}.01"
    manager._record_fill(
        strategy_name=strategy,
        symbol=symbol,
        action="BUY" if quantity > 0 else "SELL",
        fill_qty=Decimal(quantity),
        fill_price=Decimal(price),
        perm_id=number,
        sec_type="STK",
        callback={},
        trade_time=START + timedelta(minutes=number),
        exec_id=exec_id,
        commission=None if commission is None else (Decimal(commission[0]), commission[1]),
    )
    return exec_id


def _amounts(ledger: VirtualLedger, price: int = 130) -> list[float]:
    ledger.mark_to_market(lambda _symbol: Decimal(price))
    result = []
    for view in VIEW_CURRENCIES:
        value = ledger.valuation("s", view)
        result += [value.realized.price, value.realized.currency, value.unrealized.price, value.unrealized.currency]
        result += [value.market_value, value.exposure]
    return [float(amount) for amount in result]


def _rows(state: StatePersistence, sql: str) -> list[tuple[Any, ...]]:
    return state.get_connection().execute(sql).fetchall()


# ── The database of version 3 ────────────────────────────────────────────────

_VERSION_3 = """
CREATE TABLE strategy_positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, strategy_name TEXT NOT NULL, symbol TEXT NOT NULL, side TEXT NOT NULL,
    quantity REAL NOT NULL, avg_entry_price REAL NOT NULL, entry_time TEXT NOT NULL, last_update_time TEXT NOT NULL,
    perm_id INTEGER, unrealized_pnl REAL NOT NULL DEFAULT 0.0, realized_pnl REAL NOT NULL DEFAULT 0.0,
    close_reason TEXT, sec_type TEXT NOT NULL DEFAULT 'STK', UNIQUE(strategy_name, symbol)
);
CREATE TABLE strategy_trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT, strategy_name TEXT NOT NULL, symbol TEXT NOT NULL, trade_time TEXT NOT NULL,
    side TEXT NOT NULL, quantity REAL NOT NULL, fill_price REAL NOT NULL, perm_id INTEGER NOT NULL,
    commission REAL NOT NULL DEFAULT 0.0, realized_pnl_delta REAL NOT NULL DEFAULT 0.0,
    exec_id TEXT, exit_reason TEXT, release_id TEXT
);
CREATE UNIQUE INDEX idx_strategy_trades_exec_id ON strategy_trades (exec_id) WHERE exec_id IS NOT NULL;
CREATE TABLE strategy_state (
    strategy_name TEXT PRIMARY KEY, current_state TEXT NOT NULL, previous_state TEXT, transition_reason TEXT,
    last_transition_at TEXT NOT NULL, isolation_count INTEGER NOT NULL DEFAULT 0, activated_at TEXT,
    dispatch_mode TEXT, last_run_date TEXT
);
CREATE TABLE risk_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT NOT NULL, strategy_name TEXT NOT NULL, symbol TEXT NOT NULL,
    event_type TEXT NOT NULL, gate_number INTEGER, error_code INTEGER, reason TEXT NOT NULL, severity TEXT NOT NULL
);
CREATE TABLE session_state (
    id INTEGER PRIMARY KEY CHECK (id = 1), session_dirty INTEGER NOT NULL, process_start_time TEXT NOT NULL,
    last_heartbeat_time TEXT NOT NULL, trading_mode TEXT NOT NULL, active_strategy_count INTEGER NOT NULL DEFAULT 0,
    phase TEXT NOT NULL DEFAULT 'stopped', pid INTEGER, active_strategies TEXT DEFAULT '[]',
    high_water_mark_equity TEXT, daily_halt_date TEXT, daily_session_date TEXT, daily_session_start_equity TEXT,
    hwm_initial_capital TEXT
);
CREATE TABLE schema_version (version INTEGER NOT NULL, applied_at TEXT NOT NULL);
INSERT INTO schema_version VALUES (1, 'x'), (2, 'x'), (3, 'x');
INSERT INTO session_state (id, session_dirty, process_start_time, last_heartbeat_time, trading_mode,
    high_water_mark_equity, daily_session_date, daily_session_start_equity, hwm_initial_capital)
    VALUES (1, 0, 'x', 'x', 'paper', '123456', '2026-12-29', '120000', '100000');
"""


def _version_3(tmp_path: Path, trades: list[tuple[str, str, str, float, float, float]], held: float) -> None:
    """*trades* are symbol, day, side, quantity, price and commission."""
    conn = sqlite3.connect(tmp_path / "live_state.sqlite")
    conn.executescript(_VERSION_3)
    for number, (symbol, day, side, quantity, price, commission) in enumerate(trades, start=1):
        conn.execute(
            "INSERT INTO strategy_trades (strategy_name, symbol, trade_time, side, quantity, fill_price, perm_id, "
            "commission, exec_id) VALUES ('s', ?, ?, ?, ?, ?, ?, ?, ?)",
            (symbol, f"{day}T15:00:00+00:00", side, quantity, price, number, commission, f"old{number}.01"),
        )
    if trades:
        conn.execute(
            "INSERT INTO strategy_positions (strategy_name, symbol, side, quantity, avg_entry_price, entry_time, "
            "last_update_time, perm_id, realized_pnl) VALUES ('s', 'AAPL', 'LONG', ?, 110.0, ?, ?, 1, 250.0)",
            (held, START.isoformat(), START.isoformat()),
        )
    conn.commit()
    conn.close()


TRADES = [
    ("AAPL", "2026-12-01", "BUY", 10.0, 100.0, 1.0),
    ("AAPL", "2026-12-02", "BUY", 10.0, 110.0, 1.0),
    ("AAPL", "2026-12-07", "SELL", 15.0, 120.0, 2.0),
]
DAILY = {date(2026, 12, 1): Decimal("1.25"), date(2026, 12, 2): Decimal("1.50"), date(2026, 12, 4): Decimal("1.60")}


class Daily:
    def __init__(self, answer: dict[date, Decimal] | Exception) -> None:
        self.answer = answer
        self.asked: list[date] = []

    async def daily_rates(self, contract: object, since: date) -> dict[date, Decimal]:
        self.asked.append(since)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def test_migration_from_version_3_keeps_the_data_and_calls_it_dollars(tmp_path: Path) -> None:
    _version_3(tmp_path, TRADES, 5.0)

    async def body() -> None:
        async with _open(tmp_path) as (state, _ledger):
            assert _rows(state, "SELECT MAX(version) FROM schema_version") == [(CURRENT_SCHEMA_VERSION,)]
            assert _rows(state, "SELECT currency, gbp_rate, usd_rate FROM strategy_positions") == [("USD", None, None)]
            assert _rows(
                state,
                "SELECT DISTINCT currency, commission_currency, gbp_rate, usd_rate, price_pnl_gbp, currency_pnl_gbp, "
                "price_pnl_usd, currency_pnl_usd, commission_gbp, commission_usd FROM strategy_trades",
            ) == [("USD", "USD", None, None, None, None, None, None, None, None)]
            assert _rows(state, "SELECT COUNT(*) FROM strategy_trades") == [(3,)]
            assert _rows(state, "SELECT base_currency, high_water_mark_equity FROM session_state") == [
                ("USD", "123456")
            ]
            assert state.load_rate(("GBP", "USD")) is None

    _run(body)
    copies = list(tmp_path.glob("live_state.v3-*.sqlite"))
    assert len(copies) == 1
    old = sqlite3.connect(copies[0])
    assert "currency" not in {row[1] for row in old.execute("PRAGMA table_info(strategy_trades)")}
    old.close()


def test_the_same_base_currency_keeps_peak_and_daily_start(tmp_path: Path) -> None:
    _version_3(tmp_path, [], 0)

    async def body() -> None:
        async with _open(tmp_path) as (state, _ledger):
            state.use_base_currency("USD")
            assert state.load_hwm() == Decimal(123456)
            assert state.load_daily_session() is not None

    _run(body)


def test_a_new_base_currency_forgets_peak_and_daily_start_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _version_3(tmp_path, [], 0)

    async def body() -> None:
        async with _open(tmp_path) as (state, _ledger):
            state.use_base_currency("GBP")
            assert state.load_hwm() is None
            assert state.load_daily_session() is None
            assert _rows(state, "SELECT base_currency, hwm_initial_capital FROM session_state") == [("GBP", None)]
            state.persist_hwm(Decimal(90000))
        async with _open(tmp_path) as (state, _ledger):
            state.use_base_currency("GBP")
            assert state.load_hwm() == Decimal(90000)

    _run(body)
    assert [r.levelno for r in caplog.records if "base currency is now" in r.getMessage()] == [logging.WARNING]


def test_a_new_base_currency_does_not_lift_a_halt(tmp_path: Path) -> None:
    day = START.date()

    async def body() -> None:
        async with _open(tmp_path) as (state, _ledger):
            state.save_daily_session(session_date=day, start_equity=Decimal(100000), halt_date=day)
            state.use_base_currency("GBP")
            session = state.load_daily_session()
            assert session is not None
            assert (session.session_date, session.halt_date) == (day, day)

    _run(body)


def test_the_saved_rate_survives_a_restart_and_is_replaced(tmp_path: Path) -> None:
    first = NewestRate(Decimal("1.234567"), START)
    second = NewestRate(Decimal("1.3"), START + timedelta(hours=1))

    async def body() -> None:
        async with _open(tmp_path) as (state, _ledger):
            assert state.load_rate(("GBP", "USD")) is None
            state.save_rate(("GBP", "USD"), first)
        async with _open(tmp_path) as (state, _ledger):
            assert state.load_rate(("GBP", "USD")) == first
            state.save_rate(("GBP", "USD"), second)
            assert state.load_rate(("GBP", "USD")) == second
            assert _rows(state, "SELECT COUNT(*) FROM exchange_rates") == [(1,)]

    _run(body)


def test_a_commission_counts_at_the_rate_of_its_fill_however_late_it_arrives(tmp_path: Path) -> None:
    async def body() -> None:
        rates = Rates("1.25")
        async with _open(tmp_path, rates) as (state, ledger):
            manager = _manager(tmp_path, state, ledger)
            late = _fill(manager, 10, 100)
            _fill(manager, 10, 100, symbol="VUAG", commission=("3", "GBP"))
            _fill(manager, 1, 100, strategy="other", commission=("5", "USD"))
            _fill(manager, 1, 100, strategy="free")
            rates.pound = Decimal("1.50")
            manager.apply_commission(late, 1.5, "USD")

            pounds = state.get_commissions("GBP")
            dollars = state.get_commissions("USD")
            assert float(pounds["s"]) == pytest.approx(3 + 1.5 / 1.25)
            assert float(dollars["s"]) == pytest.approx(3 * 1.25 + 1.5)
            assert (pounds["other"], dollars["other"]) == (Decimal(4), Decimal(5))
            assert (pounds["free"], dollars["free"]) == (ZERO, ZERO)

    _run(body)


def test_a_commission_that_arrives_before_its_execution_is_kept_with_its_currency(tmp_path: Path) -> None:
    async def body() -> None:
        async with _open(tmp_path) as (state, ledger):
            manager = _manager(tmp_path, state, ledger)
            manager.apply_commission("unknown.01", 2.0, "GBP")
            assert manager._early_commissions == {"unknown.01": (Decimal("2.0"), "GBP")}
            assert state.get_commissions("GBP") == {}

    _run(body)


@pytest.mark.parametrize("symbol", ["AAPL", "VUAG"])
def test_a_restart_gives_the_same_valuation_in_both_views(tmp_path: Path, symbol: str) -> None:
    async def body() -> None:
        rates = Rates("1.25")
        async with _open(tmp_path, rates) as (state, ledger):
            manager = _manager(tmp_path, state, ledger)
            _fill(manager, 10, 100, symbol=symbol)
            rates.pound = Decimal("1.50")
            _fill(manager, 10, 120, symbol=symbol)
            rates.pound = Decimal("1.40")
            _fill(manager, -15, 125, symbol=symbol)
            rates.pound = Decimal("1.60")
            _fill(manager, 7, 90, symbol=symbol)
            before = _amounts(ledger)
            entry_rates = ledger.get_position("s", symbol).entry_rates
            await state.stop_heartbeat()  # saves all positions again

        rates = Rates("1.60")
        async with _open(tmp_path, rates) as (state, ledger):
            assert state.rehydrate_positions(ledger) == 1
            assert _amounts(ledger) == pytest.approx(before, abs=1e-9)
            restored = ledger.get_position("s", symbol)
            assert restored.currency == rates.currency_of(symbol)
            assert entry_rates is not None
            assert restored.entry_rates == pytest.approx(entry_rates, abs=Decimal("1e-12"))
            manager = _manager(tmp_path, state, ledger)
            _fill(manager, -12, 130, symbol=symbol)
            assert ledger.valuation("s", "GBP").open_positions == 0

    _run(body)


def test_a_closed_position_keeps_its_result_through_a_restart(tmp_path: Path) -> None:
    async def body() -> None:
        rates = Rates("1.25")
        async with _open(tmp_path, rates) as (state, ledger):
            manager = _manager(tmp_path, state, ledger)
            _fill(manager, -10, 100)
            rates.pound = Decimal("1.60")
            _fill(manager, 10, 90)
            before = _amounts(ledger)

        async with _open(tmp_path, Rates("2", AAPL="GBP")) as (state, ledger):
            assert state.rehydrate_positions(ledger) == 0
            assert _amounts(ledger) == pytest.approx(before, abs=1e-9)

    _run(body)


def test_a_held_position_whose_listing_now_has_another_currency_stops_the_start(tmp_path: Path) -> None:
    async def body() -> None:
        async with _open(tmp_path) as (state, ledger):
            _fill(_manager(tmp_path, state, ledger), 10, 100)
        async with _open(tmp_path, Rates(AAPL="GBP")) as (state, ledger):
            with pytest.raises(StateError, match=r"s holds AAPL in USD, but execution\.listings now says GBP"):
                state.rehydrate_positions(ledger)

    _run(body)


def test_old_trades_get_the_rates_of_their_day(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Sold 15 of 10 at 100 (rate 1.25) and 10 at 110 (rate 1.50), at 120 when the last rate was 1.60."""
    _version_3(tmp_path, TRADES, 5.0)
    source = Daily(DAILY)

    async def body() -> None:
        async with _open(tmp_path, Rates("2")) as (state, ledger):
            await complete_trades(state, source)
            rows = _rows(
                state,
                "SELECT gbp_rate, usd_rate, price_pnl_gbp, currency_pnl_gbp, price_pnl_usd, currency_pnl_usd, "
                "commission_gbp, commission_usd, commission_currency FROM strategy_trades ORDER BY id",
            )
            assert rows[0][:8] == pytest.approx((0.8, 1, 0, 0, 0, 0, 0.8, 1))
            assert rows[1][:8] == pytest.approx((1 / 1.5, 1, 0, 0, 0, 0, 1 / 1.5, 1))
            price = 10 * 20 * 0.8 + 5 * 10 / 1.5
            currency = 10 * 120 * (1 / 1.6 - 0.8) + 5 * 120 * (1 / 1.6 - 1 / 1.5)
            assert rows[2][:8] == pytest.approx((1 / 1.6, 1, price, currency, 250, 0, 2 / 1.6, 2))
            assert price + currency == pytest.approx(15 * 120 / 1.6 - (10 * 100 * 0.8 + 5 * 110 / 1.5))
            assert {row[8] for row in rows} == {"USD"}

            assert state.rehydrate_positions(ledger) == 1
            realized = ledger.valuation("s", "GBP").realized
            assert float(realized.price) == pytest.approx(price)
            assert float(realized.currency) == pytest.approx(currency)
            position = ledger.get_position("s", "AAPL")
            assert position.entry_rates is not None
            assert float(position.entry_rates["GBP"]) == pytest.approx(1 / 1.5)
            assert float(state.get_commissions("GBP")["s"]) == pytest.approx(0.8 + 1 / 1.5 + 1.25)

            await complete_trades(state, source)
            assert len(source.asked) == 1

    _run(body)
    assert source.asked == [date(2026, 11, 21)]
    assert not [record for record in caplog.records if record.levelno >= logging.CRITICAL]


@pytest.mark.parametrize(
    "answer",
    [IBKRError(162, "transient", "no data"), TimeoutError(), {}, {date(2026, 12, 2): Decimal("1.5")}],
    ids=["error", "timeout", "empty", "starts-too-late"],
)
def test_without_rates_from_ibkr_old_trades_are_left_alone(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, answer: dict[date, Decimal] | Exception
) -> None:
    _version_3(tmp_path, TRADES, 5.0)

    async def body() -> None:
        async with _open(tmp_path) as (state, _ledger):
            before = _rows(state, "SELECT * FROM strategy_trades ORDER BY id")
            await complete_trades(state, Daily(answer))
            assert _rows(state, "SELECT * FROM strategy_trades ORDER BY id") == before

    _run(body)
    critical = [record for record in caplog.records if record.levelno == logging.CRITICAL]
    assert len(critical) == 1
    assert critical[0].getMessage().startswith("3 trades have no exchange rate")


def test_no_request_when_there_are_no_trades(tmp_path: Path) -> None:
    source = Daily(DAILY)

    async def body() -> None:
        async with _open(tmp_path) as (state, _ledger):
            await complete_trades(state, source)

    _run(body)
    assert source.asked == []


# ── Values, and the rate of the first day ────────────────────────────────────


def test_values_are_signed_and_leave_out_closed_positions(tmp_path: Path) -> None:
    async def body() -> None:
        rates = Rates("1.25")
        async with _open(tmp_path, rates) as (state, ledger):
            manager = _manager(tmp_path, state, ledger)
            _fill(manager, 10, 100)
            _fill(manager, -5, 100, symbol="VUAG", strategy="other")
            _fill(manager, 3, 100, symbol="MSFT")
            _fill(manager, -3, 100, symbol="MSFT")
            ledger.mark_to_market(lambda _symbol: Decimal(110))
            rates.pound = Decimal("1.6")

            assert ledger.values("GBP") == {("s", "AAPL"): Decimal("687.5"), ("other", "VUAG"): Decimal(-550)}
            assert ledger.values("USD") == {("s", "AAPL"): Decimal(1100), ("other", "VUAG"): Decimal(-880)}

    _run(body)


def test_the_first_rate_stays_through_restarts_until_the_base_currency_changes(tmp_path: Path) -> None:
    async def first_rate(base: str, rate_now: str) -> Decimal:
        async with _open(tmp_path) as (state, _ledger):
            state.use_base_currency(base)
            return state.first_rate(Decimal(rate_now))

    async def body() -> None:
        assert await first_rate("GBP", "1.25") == Decimal("1.25")
        assert await first_rate("GBP", "1.50") == Decimal("1.25")
        assert await first_rate("USD", "1.60") == Decimal("1.60")
        assert await first_rate("USD", "1.70") == Decimal("1.60")
        assert await first_rate("GBP", "1.80") == Decimal("1.80")

    _run(body)


# ── Matching broker positions ────────────────────────────────────────────────

LONDON = ("VUSA", "STK", "LSEETF", "GBP")
AMSTERDAM = ("VUSA", "STK", "AEB", "EUR")


@pytest.mark.parametrize("physical", [[LONDON, AMSTERDAM], [AMSTERDAM, LONDON]])
def test_a_listing_in_another_currency_does_not_match(physical: list[tuple[str, str, str, str]]) -> None:
    rates = Rates()
    ledger = VirtualLedger(rates)
    ledger.on_fill(
        strategy_name="s", symbol="VUSA", fill_qty=Decimal(10), fill_price=Decimal(100), perm_id=1, timestamp=START
    )
    identities = identity_by_symbol(physical, rates.currency_of)
    assert identities == {"VUSA": LONDON}
    assert compute_net_virtual_positions(ledger, identities) == {LONDON: Decimal(10)}


def test_only_a_foreign_listing_at_the_broker_matches_nothing() -> None:
    ledger = VirtualLedger(Rates())
    ledger.restore_position(
        VirtualPosition(
            strategy_name="s",
            symbol="VUSA",
            side="LONG",
            quantity=Decimal(10),
            avg_entry_price=Decimal(100),
            entry_time=START,
            last_update_time=START,
            perm_id=None,
            unrealized_pnl=ZERO,
            realized_pnl=ZERO,
        )
    )
    assert identity_by_symbol([AMSTERDAM], ledger.currency_of) == {}
    expected = {("VUSA", "STK", "SMART", "GBP"): Decimal(10)}
    assert compute_net_virtual_positions(ledger, {}) == expected
    assert compute_net_virtual_positions(ledger, {"VUSA": AMSTERDAM}) == expected


def test_migration_from_version_5_adds_what_a_change_outside_atlas_needs(tmp_path: Path) -> None:
    async def first() -> None:
        async with _open(tmp_path) as (state, ledger):
            manager = _manager(tmp_path, state, ledger)
            _fill(manager, 10, 100)
            _fill(manager, -4, 120)

    _run(first)
    with sqlite3.connect(tmp_path / "live_state.sqlite") as conn:
        conn.execute("ALTER TABLE strategy_trades DROP COLUMN price_unknown")
        conn.execute("DROP TABLE outside_executions")
        conn.execute("DELETE FROM schema_version WHERE version >= 6")

    async def body() -> None:
        async with _open(tmp_path) as (state, ledger):
            assert _rows(state, "SELECT MAX(version) FROM schema_version") == [(7,)]
            assert _rows(state, "SELECT quantity, price_unknown FROM strategy_trades ORDER BY id") == [(10, 0), (4, 0)]
            assert _rows(state, "SELECT COUNT(*) FROM outside_executions") == [(0,)]
            state.rehydrate_positions(ledger)
            assert ledger.get_position("s", "AAPL").quantity == 6
            state.persist_outside_trades([], ["x.01", "x.01"])
            assert state.is_outside_execution_known("x.01")
            assert not state.is_outside_execution_known("y.01")

    _run(body)
    _run(body_again(tmp_path))


def body_again(tmp_path: Path) -> Callable[[], Any]:
    """A second start leaves a migrated database as it is."""

    async def body() -> None:
        async with _open(tmp_path) as (state, _ledger):
            assert _rows(state, "SELECT COUNT(*) FROM schema_version WHERE version = 6") == [(1,)]
            assert state.is_outside_execution_known("x.01")

    return body
