"""What a release did in an account. That it leads to the same trades again is tested in ``tests/e2e``."""

from __future__ import annotations

import sqlite3
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pytest

from src.core.position_sizes import Scaled
from src.core.releases import ReleaseError
from src.core.traded_past import HeldLot, OutsideClose, TradedPast, read_traded_past


if TYPE_CHECKING:
    from pathlib import Path

D = Decimal
_SIGNALS = [
    "recorded_at",
    "symbol",
    "outcome",
    "reason",
    "signal",
    "target_quantity",
    "capital",
    "account_equity",
    "entry_block",
    "base_currency",
]
_ORDERS = [
    "symbol",
    "order_type",
    "quantity",
    "limit_price",
    "aux_price",
    "status",
    "parent_id",
    "created_at",
    "last_updated_at",
    "filled_qty",
]
_TRADES = ["symbol", "trade_time", "side", "quantity", "fill_price", "commission", "exit_reason"]


class Account:
    """The databases of an account in which only ``trend`` traded, as release ``new``."""

    def __init__(self, folder: Path) -> None:
        self.state, self.audit = folder / "state.sqlite", folder / "audit.sqlite"
        self._run(
            self.audit,
            f"CREATE TABLE strategy_signals (id INTEGER PRIMARY KEY, {', '.join(_SIGNALS)}, "
            "strategy_name DEFAULT 'trend', release_id DEFAULT 'new')",
        )
        self._run(
            self.audit,
            f"CREATE TABLE order_audit (id INTEGER PRIMARY KEY, {', '.join(_ORDERS)}, strategy_name DEFAULT 'trend')",
        )
        self._run(
            self.state,
            f"CREATE TABLE strategy_trades (id INTEGER PRIMARY KEY, {', '.join(_TRADES)}, "
            "strategy_name DEFAULT 'trend')",
        )

    @staticmethod
    def _run(database: Path, sql: str, values: tuple[Any, ...] = ()) -> None:
        connection = sqlite3.connect(database)
        with connection:
            connection.execute(sql, values)
        connection.close()

    def signal(self, at: str, outcome: str = "submitted", **values: Any) -> None:
        row = {
            "recorded_at": f"{at}+00:00",
            "outcome": outcome,
            "signal": 1,
            "capital": 500.0,
            "account_equity": 1000.0,
            "base_currency": "GBP",
        }
        self._add(self.audit, "strategy_signals", row | values)

    def order(self, kind: str, price: float, status: str, created: str, updated: str, parent: int = 1) -> None:
        column = "aux_price" if kind == "STP" else "limit_price"
        row = {
            "symbol": "KO",
            "order_type": kind,
            "quantity": 10.0,
            column: price,
            "status": status,
            "parent_id": parent,
        }
        self._add(
            self.audit, "order_audit", row | {"created_at": f"{created}+00:00", "last_updated_at": f"{updated}+00:00"}
        )

    def entry(self, kind: str, created: str, filled: float, parent: int | None = None) -> None:
        row = {"symbol": "KO", "order_type": kind, "quantity": 10.0, "filled_qty": filled, "parent_id": parent}
        self._add(self.audit, "order_audit", row | {"created_at": f"{created}+00:00"})

    def trade(self, at: str, side: str, quantity: float, price: float, reason: str | None = None) -> None:
        row = {"symbol": "KO", "trade_time": f"{at}+00:00", "side": side, "quantity": quantity, "fill_price": price}
        self._add(self.state, "strategy_trades", row | {"commission": 1.0, "exit_reason": reason})

    def size(self, at: str, factor: float) -> None:
        self._run(
            self.state,
            "CREATE TABLE IF NOT EXISTS size_changes (id INTEGER PRIMARY KEY, strategy_name, changed_at, factor)",
        )
        self._add(self.state, "size_changes", {"strategy_name": "trend", "changed_at": f"{at}+00:00", "factor": factor})

    def _add(self, database: Path, table: str, row: dict[str, Any]) -> None:
        marks = ", ".join("?" * len(row))
        self._run(database, f"INSERT INTO {table} ({', '.join(row)}) VALUES ({marks})", tuple(row.values()))  # noqa: S608

    def past(self, **options: Any) -> TradedPast:
        return read_traded_past("trend", "new", self.state, self.audit, base_currency="GBP", **options)


@pytest.fixture
def account(tmp_path: Path) -> Account:
    return Account(tmp_path)


def test_each_day_has_the_capital_of_its_first_signal(account: Account) -> None:
    account.signal("2026-08-03T13:00:00")
    account.signal("2026-08-03T13:35:00", capital=520.0, account_equity=1040.0)
    account.signal("2026-08-04T13:00:00", "rejected", capital=250.0, entry_block="the strategy is paused")
    account.signal("2026-08-06T01:00:00", capital=300.0)  # still 5 August in New York

    past = account.past()

    assert past.start == date(2026, 8, 3)
    first, second = past.terms[date(2026, 8, 3)], past.terms[date(2026, 8, 4)]
    assert (first.capital, first.capital_after_sells, first.account_equity) == (D(500), D(520), D(1000))
    assert (first.entry_block, first.not_run) == (None, None)
    assert (second.capital, second.entry_block) == (D(250), "the strategy is paused")
    assert list(past.terms)[-1] == date(2026, 8, 5)

    unknown = past.terms_on(date(2026, 8, 7))
    assert (unknown.capital, unknown.not_run) == (D(300), "live trading has no record of a run")


@pytest.mark.parametrize(
    ("outcome", "values", "not_run"),
    [
        ("missed", {"signal": None, "reason": "no daily bar"}, "no daily bar"),
        ("failed", {"signal": None, "reason": "ValueError: x"}, "ValueError: x"),
        ("skipped", {"signal": None, "reason": "strategy is isolated"}, "strategy is isolated"),
        ("skipped", {"reason": "less than one share"}, None),
        ("skipped", {"signal": None, "target_quantity": 5.0, "reason": "no capital"}, None),
        ("no_signal", {"signal": None, "reason": "the portfolio already matches the target"}, None),
        ("submitted", {"capital": None, "account_equity": None}, "its capital was not known"),
    ],
)
def test_a_day_without_an_answer_did_not_run(
    account: Account, outcome: str, values: dict[str, Any], not_run: str | None
) -> None:
    account.signal("2026-08-03T13:00:00")
    account.signal("2026-08-04T13:00:00", outcome, **values)
    terms = account.past().terms[date(2026, 8, 4)]
    assert (terms.not_run, terms.capital) == (not_run, D(500))


def test_the_position_on_the_first_day_has_its_lots_and_working_orders(account: Account) -> None:
    account.trade("2026-07-01T13:30:00", "SELL", 5, 90)
    account.trade("2026-07-02T13:30:00", "BUY", 25, 100, "reversal")  # 5 close, 20 open
    account.trade("2026-07-06T13:30:00", "BUY", 10, 110)
    account.trade("2026-07-07T13:30:00", "SELL", 15, 120, "signal")
    account.trade("2026-08-03T13:30:00", "SELL", 15, 130, "stop_loss")
    account.order("STP", 80, "CANCELLED", "2026-07-02T12:00:00", "2026-07-06T12:00:00")
    account.order("LMT", 180, "CANCELLED", "2026-07-02T12:00:00", "2026-07-06T12:00:00")
    account.order("STP", 95, "FILLED", "2026-07-06T12:00:00", "2026-08-03T13:30:00", parent=2)
    account.order("LMT", 150, "SUBMITTED", "2026-07-06T12:00:00", "2026-07-06T12:00:01", parent=2)
    account.order("STP", 70, "SUBMITTED", "2026-08-03T12:59:00", "2026-08-03T12:59:00", parent=3)
    account.order("LMT", 190, "SUBMITTED", "2026-08-03T12:59:00", "2026-08-03T12:59:00", parent=3)
    account.signal("2026-08-03T13:00:00")
    account.signal("2026-08-04T13:00:00")

    [held] = account.past().positions

    assert (held.symbol, held.sign, held.opened) == ("KO", 1, date(2026, 7, 2))
    assert held.lots == [
        HeldLot(D(5), D(100), date(2026, 7, 2), D("0.2")),
        HeldLot(D(10), D(110), date(2026, 7, 6), D(1)),
    ]
    assert held.brackets == [(D(10), D(95), D(150))]
    assert account.past(start=date(2026, 8, 4)).positions == []


def test_closings_from_outside_are_kept_by_day(account: Account) -> None:
    account.trade("2026-07-31T13:30:00", "BUY", 10, 100)
    account.signal("2026-08-03T13:00:00")
    account.trade("2026-08-03T15:00:00", "SELL", 4, 101, "operator")
    account.trade("2026-08-04T15:00:00", "SELL", 2, 99, "stop_loss")
    account.trade("2026-08-05T15:00:00", "SELL", 4, 90, "kill_switch")
    account.trade("2026-08-06T15:00:00", "SELL", 1, 89, "outside")
    assert account.past().outside_closes == {
        date(2026, 8, 3): [OutsideClose("KO", "SELL", D(4), D(101), "operator")],
        date(2026, 8, 5): [OutsideClose("KO", "SELL", D(4), D(90), "kill_switch")],
        date(2026, 8, 6): [OutsideClose("KO", "SELL", D(1), D(89), "outside")],
    }


def test_nothing_to_read_is_an_error(account: Account, tmp_path: Path) -> None:
    with pytest.raises(ReleaseError, match="release new of trend has not traded in this account"):
        account.past()
    account.signal("2026-08-03T13:00:00")
    with pytest.raises(ReleaseError, match="has not traded since 2026-08-04"):
        account.past(start=date(2026, 8, 4))
    with pytest.raises(ReleaseError, match="cannot be read"):
        read_traded_past("trend", "new", tmp_path / "none.sqlite", account.audit, base_currency="GBP")
    assert not (tmp_path / "none.sqlite").exists()


def test_days_counted_in_another_base_currency_are_left_out(account: Account) -> None:
    account.signal("2026-08-03T13:00:00", base_currency="USD", capital=900.0)
    account.signal("2026-08-04T13:00:00", base_currency="USD", capital=900.0)
    account.signal("2026-08-05T13:00:00", capital=500.0)

    past = account.past()

    assert past.start == date(2026, 8, 5)
    assert list(past.terms) == [date(2026, 8, 5)]
    assert past.terms[date(2026, 8, 5)].capital == D(500)
    with pytest.raises(ReleaseError, match="has not traded since 2026-08-06"):
        account.past(start=date(2026, 8, 6))


def test_nothing_is_read_if_every_day_was_counted_in_another_base_currency(account: Account) -> None:
    account.signal("2026-08-03T13:00:00", base_currency="USD")
    with pytest.raises(ReleaseError, match="has not traded in this account"):
        account.past()


def test_each_day_has_the_size_that_new_positions_got_then(account: Account) -> None:
    account.signal("2026-08-03T13:00:00")
    account.size("2026-08-03T20:21:00", 0.5)
    account.signal("2026-08-04T13:00:00")
    account.signal("2026-08-05T13:00:00", "missed", capital=None)
    account.size("2026-08-05T20:21:00", 1.0)
    account.signal("2026-08-06T13:00:00")

    past = account.past()

    assert [terms.size_factor for terms in past.terms.values()] == [D(1), D("0.5"), D("0.5"), D(1)]
    assert past.terms_on(date(2026, 8, 7)).size_factor == D(1)


@pytest.mark.parametrize(
    ("halved_at", "smaller"),
    [
        ("2026-08-03T20:21:00", Scaled(D(5), D(10), D("0.5"))),
        ("2026-08-04T20:21:00", None),  # it was opened before that, at its full size
    ],
)
def test_a_position_of_half_size_is_known_as_such_on_the_first_day(
    account: Account, halved_at: str, smaller: Scaled | None
) -> None:
    account.size(halved_at, 0.5)
    account.signal("2026-08-04T13:00:00", symbol="KO", target_quantity=10.0)
    account.trade("2026-08-04T13:30:00", "BUY", 5 if smaller else 10, 60.0)
    account.signal("2026-08-05T13:00:00", symbol="KO", target_quantity=10.0)

    (held,) = account.past(start=date(2026, 8, 5)).positions

    assert held.smaller == smaller


def test_the_entries_that_waited_before_the_first_day_say_whether_they_filled(account: Account) -> None:
    account.entry("STP LMT", "2026-07-27T12:00:00", 0.0)
    account.entry("STP", "2026-07-28T12:00:00", 0.0, parent=0)
    account.entry("STP LMT", "2026-07-29T12:00:00", 0.0)
    account.entry("STP", "2026-07-29T12:05:00", 3.0)  # a part counts as filled
    account.entry("STP LMT", "2026-07-29T12:10:00", 0.0)
    account.entry("STP", "2026-07-30T12:00:00", 0.0, parent=7)  # a stop-loss
    account.entry("LMT", "2026-07-30T12:00:00", 10.0)
    account.entry("STP LMT", "2026-08-01T01:00:00", 0.0)  # still 31 July in New York
    account.entry("STP LMT", "2026-08-03T12:00:00", 0.0)  # the first day itself is for the run
    account.signal("2026-08-03T13:00:00")

    assert account.past().stop_entries == {
        date(2026, 7, 27): False,
        date(2026, 7, 28): False,
        date(2026, 7, 29): True,
        date(2026, 7, 31): False,
    }
