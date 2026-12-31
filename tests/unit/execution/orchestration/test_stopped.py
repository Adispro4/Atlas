"""What the operator is told about a strategy that was stopped after errors (dashboard plan R97)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import MagicMock

import pytest

from src.execution.orchestration.stopped import stopped_message, with_error
from src.execution.orders.execution import VirtualLedger


@pytest.mark.parametrize(("error", "expected"), [(None, "why"), ("", "why"), ("KeyError: 'x'", "why: KeyError: 'x'")])
def test_the_reason_with_the_error(error: str | None, expected: str) -> None:
    assert with_error("why", error) == expected


def _ledger(*fills: tuple[str, str]) -> VirtualLedger:
    ledger = VirtualLedger()
    for symbol, quantity in fills:
        ledger.on_fill(
            strategy_name="trend",
            symbol=symbol,
            fill_qty=Decimal(quantity),
            fill_price=Decimal(100),
            perm_id=1,
            timestamp=datetime(2026, 12, 29, tzinfo=UTC),
        )
    return ledger


def test_without_a_position() -> None:
    state = MagicMock()
    state.get_state.return_value = "isolated"
    text = stopped_message("trend", "boom", _ledger(("AAPL", "5"), ("AAPL", "-5")), state)
    assert text == "Strategy 'trend' is stopped after an error (boom). It opens nothing until you start it again"


def test_with_positions() -> None:
    state = MagicMock()
    state.get_state.return_value = "isolated"
    text = stopped_message("trend", "boom", _ledger(("AAPL", "100"), ("KO", "-7")), state)
    assert "It still holds 100 AAPL, -7 KO. Its closing rule cannot run. Stop-loss and target stay at IBKR" in text
    assert "Close the position yourself" in text


def test_after_several_stops_it_asks_for_confirmation() -> None:
    state = MagicMock()
    state.get_state.return_value = "disabled"
    text = stopped_message("trend", "boom", VirtualLedger(), state)
    assert text.endswith("it starts again only once you confirm that the cause is solved")


def test_a_strategy_without_a_state() -> None:
    state = MagicMock()
    state.get_state.side_effect = KeyError("trend")
    assert stopped_message("trend", "boom", VirtualLedger(), state).endswith("until you start it again")
