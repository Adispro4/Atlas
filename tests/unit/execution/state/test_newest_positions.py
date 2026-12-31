"""Tests for ``newest_positions``: TWS repeats position reports, and each replaces the last."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from src.execution.state._position_utils import broker_costs, newest_positions


def _report(symbol: str, quantity: float, exchange: str = "NASDAQ") -> dict[str, Any]:
    contract = {"symbol": symbol, "secType": "STK", "exchange": exchange, "currency": "USD"}
    return {"type": "position", "contract": contract, "position": quantity, "avg_cost": 100.0}


def test_repeated_reports_count_once() -> None:
    events = [_report("AAPL", 1), _report("MSFT", 5), {"type": "position_end"}, _report("AAPL", 1)]
    assert {key[0]: quantity for key, quantity in newest_positions(events).items()} == {
        "AAPL": Decimal(1),
        "MSFT": Decimal(5),
    }


def test_newest_report_wins_even_from_another_exchange() -> None:
    newest = newest_positions([_report("AAPL", 1), _report("AAPL", 0, exchange="")])
    assert newest == {("AAPL", "STK", "", "USD"): Decimal(0)}


def test_invalid_reports_are_left_out() -> None:
    broken = {**_report("AAPL", 1), "position": "one"}
    assert newest_positions([_report("AAPL", 2), broken]) == {("AAPL", "STK", "NASDAQ", "USD"): Decimal(2)}


def test_converted_money_is_no_position() -> None:
    converted = _report("GBP", -10_000)
    converted["contract"]["secType"] = "CASH"
    events = [converted, _report("AAPL", 1)]
    assert newest_positions(events) == {("AAPL", "STK", "NASDAQ", "USD"): Decimal(1)}
    assert broker_costs(events) == {"AAPL": {"USD": Decimal(100)}}
