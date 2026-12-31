"""Taking over what IBKR holds when it differs from Atlas (R91): shares, price, pausing, records."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st

from src.core.live_api import PositionDifference
from src.execution.state.outside_changes import Difference, in_words, shared_out
from src.execution.state.state import SHUTDOWN_PAUSE_REASON
from tests.unit.execution.position_doubles import execution_event, run


if TYPE_CHECKING:
    from pathlib import Path

    from tests.unit.execution.position_doubles import World


def _d(value: str | int) -> Decimal:
    return Decimal(value)


def _diff(atlas: str | int, broker: str | int, *, symbol: str = "AAPL", cost: str | None = None) -> Difference:
    return Difference(
        symbol=symbol,
        currency="USD",
        atlas=_d(atlas),
        broker=_d(broker),
        broker_cost=None if cost is None else _d(cost),
    )


# ── shared_out ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("broker", "held", "changes"),
    [
        # one holder
        (60, {"a": 100}, {"a": -40}),
        (130, {"a": 100}, {"a": 30}),
        # by size
        (100, {"a": 150, "b": 50}, {"a": -75, "b": -25}),
        (300, {"a": 150, "b": 50}, {"a": 75, "b": 25}),
        # the last whole share goes to who was cut most
        (199, {"a": 100, "b": 100}, {"a": -1}),
        (7, {"a": 6, "b": 3}, {"a": -1, "b": -1}),
        # nobody holds it
        (30, {}, {"orphan": 30}),
        (-30, {"a": 0}, {"orphan": -30}),
        # broker flat
        (0, {"a": 100, "b": -40, "orphan": 5}, {"a": -100, "b": 40, "orphan": -5}),
        (0, {"a": 0}, {}),
        # the unowned position is reduced first
        (80, {"a": 100, "orphan": 30}, {"orphan": -30, "a": -20}),
        (110, {"a": 100, "orphan": 30}, {"orphan": -20}),
        # an increase goes to strategies, not to the unowned
        (150, {"a": 100, "orphan": 30}, {"a": 20}),
        # a flip leaves the rest without a strategy
        (-30, {"a": 100}, {"a": -100, "orphan": -30}),
        (-5, {"orphan": 10}, {"orphan": -15}),
        # opposite sides
        (90, {"a": 100, "b": -40}, {"b": 30}),
        (20, {"a": 100, "b": -40}, {"a": -40}),
        (-70, {"a": 100, "b": -40}, {"a": -100, "b": -30}),
    ],
)
def test_who_takes_the_difference(broker: int, held: dict[str, int], changes: dict[str, int]) -> None:
    owned = {name: _d(quantity) for name, quantity in held.items()}
    difference = _diff(str(sum(owned.values(), _d(0))), broker)
    assert shared_out(difference, owned) == {name: _d(change) for name, change in changes.items()}


def test_fractions_are_shared_to_four_places() -> None:
    held = {"a": _d("1.5"), "b": _d("1.5"), "c": _d("1.5")}
    changes = shared_out(_diff("4.5", "3.5"), held)
    assert sum(changes.values()) == _d(-1)
    assert sorted(changes.values()) == [_d("-0.3334"), _d("-0.3333"), _d("-0.3333")]


_HOLDERS = st.dictionaries(
    st.sampled_from(["a", "b", "c", "d", "orphan"]), st.integers(min_value=-500, max_value=500), max_size=5
)


@settings(max_examples=300, deadline=None)
@given(held=_HOLDERS, broker=st.integers(min_value=-1500, max_value=1500))
def test_shares_add_up_stay_whole_and_turn_no_strategy_round(held: dict[str, int], broker: int) -> None:
    owned = {name: _d(quantity) for name, quantity in held.items()}
    atlas = sum(owned.values(), _d(0))
    assume(atlas != broker)
    changes = shared_out(_diff(str(atlas), broker), owned)

    assert sum(changes.values(), _d(0)) == broker - atlas
    assert all(change != 0 and change == change.to_integral_value() for change in changes.values())
    after = {name: owned.get(name, _d(0)) + changes.get(name, _d(0)) for name in owned.keys() | changes.keys()}
    for name, quantity in owned.items():
        if name != "orphan":
            assert quantity * after[name] >= 0, f"{name} went from {quantity} to {after[name]}"
    if broker == 0:
        assert all(quantity == 0 for quantity in after.values())
    delta = broker - atlas
    unowned = owned.get("orphan", _d(0))
    if broker != 0 and unowned * delta < 0:
        assert abs(changes["orphan"]) >= min(abs(unowned), abs(delta))


@settings(max_examples=200, deadline=None)
@given(
    held=st.dictionaries(
        st.sampled_from(["a", "b", "c"]),
        st.decimals(min_value="0.0001", max_value="1000", places=4),
        min_size=1,
    ),
    broker=st.decimals(min_value="0", max_value="2000", places=4),
)
def test_fractional_shares_add_up_and_turn_nobody_round(held: dict[str, Decimal], broker: Decimal) -> None:
    atlas = sum(held.values(), _d(0))
    changes = shared_out(Difference(symbol="AAPL", currency="USD", atlas=atlas, broker=broker), held)
    assert sum(changes.values(), _d(0)) == broker - atlas
    assert all(held[name] + change >= 0 for name, change in changes.items())


# ── The price ────────────────────────────────────────────────────────────


def _take(world: World, broker: int, executions: list[dict[str, Any]], **difference: Any) -> None:
    atlas = sum((held["AAPL"].quantity for held in world.ledger.get_all_positions().values() if "AAPL" in held), _d(0))
    world.changes.take_over([_diff(str(atlas), broker, **difference)], executions, "running")


def _booked(world: World) -> tuple[float, int]:
    ((price, unknown),) = world.rows(
        "SELECT fill_price, price_unknown FROM strategy_trades WHERE exit_reason = 'outside'"
    )
    return price, unknown


@pytest.mark.parametrize(
    ("executions", "price"),
    [
        ([(-40, 105, "10:00:00")], 105),
        ([(-10, 100, "10:00:00"), (-30, 104, "10:01:00")], 103),
        # only the newest ones that add up
        ([(-5, 50, "09:00:00"), (-40, 105, "10:00:00")], 105),
        ([(-40, 105, "10:00:00"), (-30, 99, "09:00:00"), (-10, 1, "08:00:00")], 105),
    ],
)
def test_the_price_of_executions_that_add_up(tmp_path: Path, executions: list[Any], price: int) -> None:
    async def body(world: World) -> None:
        world.fill(100, 100)
        reports = [
            execution_event("AAPL", quantity, value, exec_id=f"x{number}.01", time=f"20261229-{clock}")
            for number, (quantity, value, clock) in enumerate(executions)
        ]
        _take(world, 60, reports)
        assert _booked(world) == (price, 0)

    run(tmp_path, body)


@pytest.mark.parametrize(
    "executions",
    [
        [(-30, "USD")],  # too few
        [(-60, "USD")],  # too many
        [(40, "USD")],  # the other direction
        [(-40, "GBP")],  # another listing
        [(-40, "USD"), (10, "USD")],  # the newest goes the other way
    ],
    ids=["short", "over", "wrong side", "other currency", "newest wrong"],
)
def test_executions_that_do_not_explain_it_give_an_estimate(tmp_path: Path, executions: list[Any]) -> None:
    async def body(world: World) -> None:
        world.fill(100, 100)
        reports = [
            execution_event(
                "AAPL", quantity, 105, exec_id=f"x{number}.01", currency=currency, time=f"20261229-1{number}:00:00"
            )
            for number, (quantity, currency) in enumerate(executions)
        ]
        _take(world, 60, reports)
        assert _booked(world) == (100, 1), "the average entry, for want of anything better"

    run(tmp_path, body, last_price=lambda _symbol: None)


@pytest.mark.parametrize(
    "broken",
    [{"price": float("nan")}, {"shares": "many"}, {"exec_id": ""}],
    ids=["no price", "invalid", "no id"],
)
def test_a_broken_execution_is_not_used(tmp_path: Path, broken: dict[str, Any]) -> None:
    async def body(world: World) -> None:
        world.fill(100, 100)
        _take(world, 60, [execution_event("AAPL", -40, 105) | broken])
        assert _booked(world) == (100, 1)

    run(tmp_path, body)


def test_executions_of_our_orders_and_other_events_are_not_used(tmp_path: Path) -> None:
    async def body(world: World) -> None:
        world.fill(100, 100)
        world.order(perm_id=7, action="SELL")
        ours = execution_event("AAPL", -40, 105, perm_id=7)
        commission = {"type": "commission_report", "exec_id": "c", "commission": 1.0, "currency": "USD"}
        _take(world, 60, [ours, commission])
        assert _booked(world) == (100, 1)

    run(tmp_path, body)


def test_an_execution_is_used_once(tmp_path: Path) -> None:
    async def body(world: World) -> None:
        world.fill(100, 100)
        reports = [execution_event("AAPL", -40, 105)]
        _take(world, 60, reports)
        assert world.state.is_outside_execution_known("out1.01")
        _take(world, 20, reports)
        assert world.rows(
            "SELECT fill_price, price_unknown FROM strategy_trades WHERE exit_reason = 'outside' ORDER BY id"
        ) == [(105.0, 0), (100.0, 1)]

    run(tmp_path, body)


@pytest.mark.parametrize(
    ("cost", "last", "expected"),
    [("52.5", "60", (52.5, 0)), (None, "60", (60.0, 1)), ("0", None, (0.0, 1)), (None, None, (0.0, 1))],
    ids=["what IBKR paid", "last price", "cost zero", "nothing"],
)
def test_the_price_of_a_new_position(tmp_path: Path, cost: str | None, last: str | None, expected: Any) -> None:
    async def body(world: World) -> None:
        _take(world, 30, [], cost=cost)
        assert _booked(world) == expected

    run(tmp_path, body, last_price=lambda _symbol: None if last is None else _d(last))


def test_the_last_price_is_preferred_to_the_cost_of_a_held_position(tmp_path: Path) -> None:
    async def body(world: World) -> None:
        world.fill(100, 100)
        _take(world, 60, [], cost="90")
        assert _booked(world) == (120, 1)

    run(tmp_path, body, last_price=lambda _symbol: _d(120))


# ── Pausing ──────────────────────────────────────────────────────────────


def test_everybody_who_has_to_do_with_the_symbol_is_paused(tmp_path: Path) -> None:
    async def body(world: World) -> None:
        world.fill(100, 100, strategy="holder")
        world.order(strategy="orderer")
        world.ledger.on_fill(
            strategy_name="orphan",
            symbol="AAPL",
            fill_qty=_d(5),
            fill_price=_d(100),
            perm_id=0,
            timestamp=datetime.now(UTC),
        )
        paused = world.changes.pause_strategies(_diff(105, 60))
        assert sorted(paused) == ["holder", "new", "orderer", "trader"]
        records = world.state.strategy_records()
        assert {name: records[name].state for name in paused} == dict.fromkeys(paused, "paused")
        assert records["new"].reason == "its position differed from IBKR: Atlas had 105 AAPL, IBKR has 60"
        assert "orphan" not in records
        assert "elsewhere" not in paused
        assert records["elsewhere"].state == "active"

    run(
        tmp_path,
        body,
        strategies=("holder", "orderer", "trader", "elsewhere"),
        symbols={"trader": ["AAPL"], "new": ["AAPL"], "elsewhere": ["MSFT"]},
    )


@pytest.mark.parametrize(
    ("state", "reason"), [("isolated", "boom"), ("paused", "paused by the operator"), ("disabled", "boom")]
)
def test_one_stopped_already_keeps_its_state_and_reason(tmp_path: Path, state: str, reason: str) -> None:
    async def body(world: World) -> None:
        if state == "disabled":
            world.state.transition_state("s", "isolated", reason=reason)
        world.state.transition_state("s", state, reason=reason)
        assert world.changes.pause_strategies(_diff(100, 60)) == []
        assert world.status() == (state, reason)

    run(tmp_path, body, symbols={"s": ["AAPL"]})


def test_a_pause_of_the_shutdown_does_not_end_at_the_next_start(tmp_path: Path) -> None:
    async def body(world: World) -> None:
        world.state.transition_state("s", "paused", reason=SHUTDOWN_PAUSE_REASON)
        assert world.changes.pause_strategies(_diff(100, 60)) == ["s"]
        assert world.state.activate_strategy("s")
        assert world.status() == ("paused", "its position differed from IBKR: Atlas had 100 AAPL, IBKR has 60")

    run(tmp_path, body, symbols={"s": ["AAPL"]})


def test_a_holder_that_never_started_is_not_made(tmp_path: Path) -> None:
    async def body(world: World) -> None:
        world.fill(100, 100, strategy="gone")
        assert world.changes.pause_strategies(_diff(100, 60)) == []
        assert "gone" not in world.state.strategy_records()

    run(tmp_path, body)


# ── Booking, records and alerts ──────────────────────────────────────────


def test_two_holders_share_a_difference(tmp_path: Path) -> None:
    async def body(world: World) -> None:
        world.fill(150, 100, strategy="a")
        world.fill(50, 100, strategy="b")
        paused = world.changes.take_over([_diff(200, 100)], [execution_event("AAPL", -100, 110)], "start")
        assert sorted(paused) == ["a", "b"]
        assert (world.held(strategy="a"), world.held(strategy="b")) == (_d(75), _d(25))
        assert world.outside_trades() == [("a", "AAPL", "SELL", 75, 110, 0), ("b", "AAPL", "SELL", 25, 110, 0)]
        check = world.changes.last_check
        assert check is not None
        assert check is world.changes.last_with_differences
        assert (check.occasion, check.result) == ("start", "taken over")
        (found,) = check.differences
        assert (found.atlas, found.broker, found.shares) == ("200", "100", {"a": "-75", "b": "-25"})
        assert (sorted(found.paused), found.price, found.price_known) == (["a", "b"], "110", True)

    run(tmp_path, body, strategies=("a", "b"))


def test_what_is_recorded_and_said(tmp_path: Path) -> None:
    async def body(world: World) -> None:
        world.fill(100, 100)
        world.changes.take_over([_diff(100, 60)], [], "running")
        check = world.changes.last_check
        assert check is not None
        reason = (
            "The position in AAPL differs: Atlas had 100, IBKR has 60. Atlas took over the figure of IBKR (s -40). "
            "Paused: s. Resume after you have found the cause. IBKR did not report the price, so Atlas counts with "
            "100 for now. Enter the one from the IBKR statement with: python live.py price"
        )
        assert world.rows("SELECT strategy_name, symbol, event_type, reason, severity FROM risk_events") == [
            ("s", "AAPL", "position_difference", reason, "CRITICAL")
        ]
        (incident,) = world.incidents()
        assert '"taken over"' in incident.read_text(encoding="utf-8")
        await world.changes.tell(check)
        assert world.alerts() == [reason]

    run(tmp_path, body)


@pytest.mark.parametrize(
    ("taken_over", "shares", "paused", "known", "text"),
    [
        (True, {"orphan": "30"}, [], True, " Atlas took over the figure of IBKR (no strategy +30)."),
        (False, {}, [], True, ""),
        (False, {}, ["a", "b"], False, " Paused: a, b. Resume after you have found the cause."),
    ],
)
def test_a_difference_in_words(
    taken_over: bool, shares: dict[str, str], paused: list[str], known: bool, text: str
) -> None:
    found = PositionDifference(symbol="X", atlas="1", broker="31", shares=shares, paused=paused, price_known=known)
    assert in_words(found, taken_over=taken_over) == f"The position in X differs: Atlas had 1, IBKR has 31.{text}"


def test_a_difference_as_text_has_no_exponent() -> None:
    assert str(_diff("1E+2", "0.50")) == "Atlas had 100 AAPL, IBKR has 0.5"
    assert _diff(100, 60).delta == _d(-40)


def test_only_what_is_new_is_saved(tmp_path: Path) -> None:
    async def body(world: World) -> None:
        found = [PositionDifference(symbol="AAPL", atlas="1", broker="2")]
        first = world.changes.record("running", "not settled", found, problem="why")
        world.changes.record("running", "not settled", found, problem="why", is_new=False)
        assert world.changes.last_with_differences is first
        assert world.rows("SELECT COUNT(*) FROM risk_events") == [(1,)]
        assert len(world.incidents()) == 1
        agreed = world.changes.record("running", "agreed")
        assert world.changes.last_check is agreed
        assert world.changes.last_with_differences is first
        await world.changes.tell(first)
        assert world.alerts() == ["The position in AAPL differs: Atlas had 1, IBKR has 2. why."]

    run(tmp_path, body)


def test_records_that_fail_do_not_stop_the_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def body(world: World) -> None:
        def fail(*_args: Any, **_kwargs: Any) -> None:
            raise sqlite3.OperationalError("locked")

        monkeypatch.setattr(world.state, "write_risk_event", fail)
        monkeypatch.setattr(world.state, "write_incident", fail)
        world.fill(100, 100)
        assert world.changes.take_over([_diff(100, 60)], [], "running") == ["s"]
        assert world.held() == 60
        assert world.changes.last_check is not None

    run(tmp_path, body)


@pytest.mark.parametrize("error", [None, OSError("x"), RuntimeError("x"), TimeoutError()])
def test_an_alert_never_raises_what_a_network_raises(tmp_path: Path, error: Exception | None) -> None:
    async def body(world: World) -> None:
        world.notifier.send_alert.side_effect = error
        await world.changes.alert("hello")
        world.notifier.send_alert.assert_awaited_once_with("CRITICAL", "position_difference", "hello")

    run(tmp_path, body)


# ── Profit and failure ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("symbol", "usd", "gbp"),
    [
        # sold in dollars, when a pound has gone from 1.25 to 1.60 dollars
        ("AAPL", 200.0, 40 * 105 / 1.6 - 40 * 100 / 1.25),
        # sold in pounds
        ("VUAG", 40 * 105 * 1.6 - 40 * 100 * 1.25, 200.0),
    ],
)
def test_the_realised_profit_in_both_currencies(tmp_path: Path, symbol: str, usd: float, gbp: float) -> None:
    async def body(world: World) -> None:
        world.fill(100, 100, symbol=symbol)
        world.rates.pound = _d("1.6")
        difference = Difference(symbol=symbol, currency=world.rates.currency_of(symbol), atlas=_d(100), broker=_d(60))
        report = execution_event(symbol, -40, 105, currency=world.rates.currency_of(symbol))
        world.changes.take_over([difference], [report], "running")
        ((delta, price_usd, rate_usd, price_gbp, rate_gbp, gbp_rate, usd_rate, commission),) = world.rows(
            "SELECT realized_pnl_delta, price_pnl_usd, currency_pnl_usd, price_pnl_gbp, currency_pnl_gbp, gbp_rate, "
            "usd_rate, commission FROM strategy_trades WHERE exit_reason = 'outside'"
        )
        assert delta == 200
        assert price_usd + rate_usd == pytest.approx(usd)
        assert price_gbp + rate_gbp == pytest.approx(gbp)
        assert (gbp_rate, usd_rate) == ((0.625, 1.0) if symbol == "AAPL" else (1.0, 1.6))
        assert commission == 0
        realised = world.ledger.realized("s", symbol)
        assert float(realised["USD"].total) == pytest.approx(usd)
        assert float(realised["GBP"].total) == pytest.approx(gbp)

    run(tmp_path, body)


@pytest.mark.parametrize("table", ["strategy_trades", "strategy_positions", "outside_executions"])
def test_a_change_that_cannot_be_saved_leaves_everything_as_before(tmp_path: Path, table: str) -> None:
    async def body(world: World) -> None:
        world.fill(150, 100, strategy="a")
        world.fill(50, 100, strategy="b")
        before = {name: world.ledger.entry(name, "AAPL") for name in ("a", "b")}
        rows = "SELECT * FROM strategy_positions", "SELECT * FROM strategy_trades"
        saved = [world.rows(query) for query in rows]
        world.state.get_connection().execute(
            f"CREATE TRIGGER full BEFORE INSERT ON {table} BEGIN SELECT RAISE(ABORT, 'disk full'); END"
        )
        with pytest.raises(sqlite3.Error, match="disk full"):
            world.changes.take_over([_diff(200, 100)], [execution_event("AAPL", -100, 110)], "running")
        assert {name: world.ledger.entry(name, "AAPL") for name in ("a", "b")} == before
        assert [world.rows(query) for query in rows] == saved
        assert not world.state.is_outside_execution_known("out1.01")
        assert world.changes.last_check is None
        assert world.status("a") == ("active", "activation")

    run(tmp_path, body, strategies=("a", "b"))


def test_several_differences_are_booked_together_or_not_at_all(tmp_path: Path) -> None:
    """Else the one that was saved would never be reported, because the next check no longer finds it."""

    async def body(world: World) -> None:
        world.fill(150, 100, strategy="a")
        world.state.get_connection().execute(
            "CREATE TRIGGER full BEFORE INSERT ON strategy_trades WHEN NEW.symbol = 'MSFT' "
            "BEGIN SELECT RAISE(ABORT, 'disk full'); END"
        )
        msft = _diff(0, 30, symbol="MSFT")
        with pytest.raises(sqlite3.Error, match="disk full"):
            world.changes.take_over([_diff(150, 100), msft], [], "running")
        assert world.ledger.get_position("a", "AAPL").quantity == 150
        assert len(world.rows("SELECT * FROM strategy_trades")) == 1
        assert world.status("a") == ("active", "activation")
        assert world.changes.last_check is None

    run(tmp_path, body, strategies=("a",))


def test_an_alert_that_cannot_be_sent_is_logged(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    async def body(world: World) -> None:
        world.changes._notifier = AsyncMock()
        world.changes._notifier.send_alert.side_effect = RuntimeError("no internet")
        await world.changes.alert("something differs")

    run(tmp_path, body)
    assert "Notification delivery failed: something differs" in caplog.text


def test_a_position_that_did_not_exist_is_gone_again(tmp_path: Path) -> None:
    async def body(world: World) -> None:
        world.state.get_connection().execute(
            "CREATE TRIGGER full BEFORE INSERT ON strategy_trades BEGIN SELECT RAISE(ABORT, 'disk full'); END"
        )
        with pytest.raises(sqlite3.Error):
            world.changes.take_over([_diff(0, 30)], [], "running")
        assert "AAPL" not in world.ledger.get_all_positions().get("orphan", {})

    run(tmp_path, body)
