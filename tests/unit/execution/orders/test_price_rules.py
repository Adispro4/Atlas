"""Every price that Atlas sends for a London fund is one that IBKR accepts."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from hypothesis import given
from hypothesis import strategies as st

from src.core.config import SystemConfig
from src.core.context import LiveContext
from src.core.contracts import EquityContract
from src.core.order_rules import US_STEPS, PriceSteps
from src.core.request_ids import RequestIdDispenser
from src.execution.orders.execution import AuditedOrder, ExecutionManager, VirtualPosition
from src.execution.orders.position_changes import PositionChange, PositionChanger, Protection
from src.execution.orders.price_steps import PriceRules
from src.execution.orders.risk import BracketPolicy, RiskGate
from src.gateway.order_ids import OrderIdDispenser


if TYPE_CHECKING:
    from pathlib import Path


_LISTINGS = {"VUAG": {"primary_exchange": "LSEETF", "currency": "GBP", "market": "LONDON"}}
_VUAG_STEPS = PriceSteps(((Decimal(0), Decimal("0.02")),))


def _rules(*, known: bool = False) -> PriceRules:
    rules = PriceRules(SystemConfig(execution={"listings": _LISTINGS}).execution.listing)
    if known:
        rules.update("VUAG", _VUAG_STEPS)
    return rules


def test_a_us_stock_needs_no_rule() -> None:
    rules = _rules()
    assert rules.knows("AAPL")
    assert rules.steps("AAPL", Decimal(150)) == US_STEPS


@pytest.mark.parametrize(("price", "step"), [("112", "0.1"), ("75", "0.1"), ("800", "1")])
def test_an_unknown_london_fund_gets_a_step_that_fits_every_london_step(price: str, step: str) -> None:
    rules = _rules()
    assert not rules.knows("VUAG")
    coarse = rules.steps("VUAG", Decimal(price)).at(Decimal(price))
    assert coarse == Decimal(step)
    for real in ("0.0025", "0.01", "0.02", "0.05"):
        assert coarse % Decimal(real) == 0


@given(st.decimals("0.01", "100000", places=4))
def test_the_coarse_step_is_between_a_2000th_and_a_200th_of_the_price(price: Decimal) -> None:
    step = _rules().steps("VUAG", price).at(price)
    assert step.normalize().as_tuple().digits == (1,)
    assert price / 2000 <= step <= price / 200


def test_the_rule_of_ibkr_counts_once_it_is_there() -> None:
    rules = _rules(known=True)
    assert rules.knows("VUAG")
    assert rules.steps("VUAG", Decimal(112)) == _VUAG_STEPS


@pytest.mark.parametrize(("is_exit", "outcome"), [(False, "rejected"), (True, "accepted")])
def test_without_price_steps_the_gate_refuses_entries_only(is_exit: bool, outcome: str) -> None:
    gate = RiskGate(
        config=SystemConfig(execution={"listings": _LISTINGS}),
        kill_switch_event=asyncio.Event(),
        knows_price_steps=_rules().knows,
    )
    now = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
    result = gate.evaluate(
        strategy_name="trend",
        symbol="VUAG",
        action="SELL" if is_exit else "BUY",
        quantity=Decimal(10),
        limit_price=Decimal("112.3"),
        last_price=Decimal("112.3"),
        bar_close_time=now,
        timeframe="1 day",
        bracket_policy=BracketPolicy.EXEMPT,
        stop_loss_price=None,
        take_profit_price=None,
        is_exit_order=is_exit,
        now_utc=now,
    )
    assert result.outcome == outcome
    if not is_exit:
        assert result.rejection_reason == "price_steps_unknown"


def _manager(tmp_path: Path, rules: PriceRules) -> ExecutionManager:
    config = SystemConfig(execution={"listings": _LISTINGS})
    queue = MagicMock()
    queue.async_q.get_nowait.side_effect = asyncio.QueueEmpty
    context = LiveContext(
        config=config,
        janus_queue=queue,
        request_id_dispenser=RequestIdDispenser(start_id=1000),
        order_id_dispenser=OrderIdDispenser(db_path=tmp_path / "ids.sqlite", start_id=100),
    )
    stop = asyncio.Event()
    manager = ExecutionManager(
        context=context,
        gateway=MagicMock(),
        kill_switch_event=stop,
        risk_gate=RiskGate(config=config, kill_switch_event=stop),
        price_rules=rules,
    )
    manager._submit = AsyncMock()  # type: ignore[method-assign]
    return manager


def _change(**values: Any) -> PositionChange:
    return PositionChange(
        strategy_name="trend",
        contract=EquityContract(symbol="VUAG", currency="GBP", primary_exchange="LSEETF"),
        target=Decimal(10),
        last_price=Decimal("112.34"),
        bar_close_time=datetime(2026, 12, 28, tzinfo=UTC),
        timeframe="1 day",
        bracket_policy=BracketPolicy.MANDATORY,
        **values,
    )


@pytest.mark.parametrize(
    ("values", "limit"),
    [
        ({"before_open": True}, "114.58"),  # 2% above 112.34 is 114.5868, rounded down
        ({"limit_price": Decimal("112.35")}, "112.36"),
        ({}, "112.34"),
    ],
)
def test_an_entry_limit_is_a_step(tmp_path: Path, values: dict[str, Any], limit: str) -> None:
    assert _manager(tmp_path, _rules(known=True)).entry_price(_change(**values), "BUY") == Decimal(limit)


def test_the_bracket_of_an_entry_is_in_steps(tmp_path: Path) -> None:
    manager = _manager(tmp_path, _rules(known=True))
    change = _change(stop_price=Decimal("108.013"), target_price=Decimal("120.999"))
    asyncio.run(manager.submit_entry(change, "BUY", Decimal(10), Decimal("112.36"), MagicMock()))
    _parent, target, stop = (order for _id, _contract, order in manager._submit.await_args.args[1])  # type: ignore[attr-defined]
    assert (target.lmtPrice, stop.auxPrice) == (121.0, 108.02)


@pytest.mark.parametrize(("known", "target", "stop"), [(True, 121.0, 108.02), (False, 121.0, 108.0)])
def test_protection_of_a_position_is_in_steps(tmp_path: Path, known: bool, target: float, stop: float) -> None:
    manager = _manager(tmp_path, _rules(known=known))
    protection = Protection(stop=Decimal("108.013"), target=Decimal("120.999"), entry_order_id=1)
    asyncio.run(manager.submit_protection(_change(), "SELL", Decimal(10), protection, MagicMock()))
    limit, stopping = (order for _id, _contract, order in manager._submit.await_args.args[1])  # type: ignore[attr-defined]
    assert (limit.lmtPrice, stopping.auxPrice) == (target, stop)


@pytest.mark.parametrize(("known", "limit"), [(True, 111.22), (False, 111.2)])
def test_an_emergency_order_is_in_steps(tmp_path: Path, known: bool, limit: float) -> None:
    now = datetime.now(UTC)
    held = VirtualPosition(
        "trend", "VUAG", "LONG", Decimal(10), Decimal("112.34"), now, now, None, Decimal(0), Decimal(0)
    )
    contract, order = _manager(tmp_path, _rules(known=known)).build_emergency_order(held, "SELL", Decimal(10))
    assert (order.lmtPrice, contract.currency) == (limit, "GBP")  # 1% below 112.34 is 111.2166


@pytest.mark.parametrize(("known", "limit"), [(True, "111.22"), (False, "111.2")])
def test_an_exit_is_in_steps(tmp_path: Path, known: bool, limit: str) -> None:
    manager = _manager(tmp_path, _rules(known=known))
    manager.check_risk = MagicMock(return_value=MagicMock(outcome="accepted"))  # type: ignore[method-assign]
    manager.submit_exit = AsyncMock()  # type: ignore[method-assign]
    changer = PositionChanger(manager, None)
    asyncio.run(changer._send_exit(_change(), Decimal(-10), in_auction=False))
    assert manager.submit_exit.await_args.args[3] == Decimal(limit)


@pytest.mark.parametrize(("parent", "sends"), [(None, True), (0, True), (7, False)])
def test_only_a_stop_that_belongs_to_an_entry_protects_a_position(parent: int | None, sends: bool) -> None:
    """A short stop entry that waits also sells with a STP order, but it closes nothing."""
    manager = MagicMock(is_killed=False, is_dry_run=False)
    manager.ledger.get_position.return_value.quantity = Decimal(10)
    manager.working_orders.return_value = [
        AuditedOrder(1, None, "trend", "VUAG", "SELL", 10, 0, "SUBMITTED", parent, None, 100.0, "STP", "1 day")
    ]
    manager.refusal.return_value = None
    manager.submit_protection = AsyncMock(return_value=MagicMock(status="submitted"))
    protection = Protection(stop=Decimal(100), target=Decimal(120), entry_order_id=1)

    assert asyncio.run(PositionChanger(manager, None).protect(_change(), protection))

    assert manager.submit_protection.await_count == int(sends)
    if sends:
        assert manager.submit_protection.await_args.args[2] == Decimal(10)
