"""Position changes of a strategy at half size (R103)."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pytest

from src.execution.orders import position_changes
from src.execution.orders.sizes import PositionSizes
from tests.unit.execution.orders.test_submit_signal import (
    MockGateway,
    _count_audit_rows,
    _fresh_bar_close,
    _make_em,
    _valid_contract,
)


if TYPE_CHECKING:
    from pathlib import Path

    from src.execution.orders.execution import ExecutionManager, OrderResult


@pytest.fixture(autouse=True)
def _short_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    """An exit goes on in the background, and nothing fills it here."""
    monkeypatch.setattr(position_changes, "CANCEL_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(position_changes, "EXIT_FILL_TIMEOUT_SECONDS", 0.05)


def _manager(tmp_path: Path, *, factor: str = "0.5") -> tuple[ExecutionManager, MockGateway]:
    gateway = MockGateway()
    manager = _make_em(tmp_path, gateway=gateway)
    manager.sizes.set_factor("trend", Decimal(factor))
    return manager, gateway


def _hold(manager: ExecutionManager, quantity: int) -> None:
    manager.ledger.on_fill(
        strategy_name="trend",
        symbol="AAPL",
        fill_qty=Decimal(quantity),
        fill_price=Decimal(150),
        perm_id=1,
        timestamp=datetime.now(UTC),
    )


def _filled(manager: ExecutionManager, gateway: MockGateway, shares: int) -> None:
    """The entry that was sent has filled *shares*, and nothing of it is left working."""
    conn = manager._get_audit_conn()
    with conn:
        conn.execute("UPDATE order_audit SET status = 'FILLED', remaining_qty = 0")
    _hold(manager, shares)
    gateway.calls.clear()


def _want(manager: ExecutionManager, shares: int, **options: Any) -> OrderResult:
    async def send() -> OrderResult:
        return await manager.submit_signal(
            strategy_name="trend",
            signal={
                "signal": 1,
                "confidence": 1.0,
                "target_position_size": float(shares),
                "metadata": {"stop_loss_price": 145.0, "take_profit_price": 160.0},
            },
            contract=_valid_contract(),
            last_price=150.0,
            bar_close_time=_fresh_bar_close(),
            timeframe="1 day",
            **options,
        )

    return asyncio.run(send())


def _sent(gateway: MockGateway) -> list[tuple[str, int]]:
    """Action and shares of each order that went to the broker."""
    return [(call[3].action, int(call[3].totalQuantity)) for call in gateway.calls if call[0] == "place_order"]


def test_a_new_position_is_half_as_large_rounded_down(tmp_path: Path) -> None:
    manager, gateway = _manager(tmp_path)
    assert _want(manager, 101).status == "submitted"
    assert _sent(gateway) == [("BUY", 50), ("SELL", 50), ("SELL", 50)]
    assert manager.sizes.as_wanted("trend", "AAPL", Decimal(50)) == 101


def test_a_position_that_was_opened_in_full_is_not_halved(tmp_path: Path) -> None:
    manager, gateway = _manager(tmp_path)
    _hold(manager, 100)
    assert _want(manager, 100).status == "no_delta"
    assert _sent(gateway) == []


@pytest.mark.parametrize(("wanted", "orders"), [(300, [("BUY", 100)]), (100, [])])
def test_a_half_position_grows_at_its_own_share(tmp_path: Path, wanted: int, orders: list[tuple[str, int]]) -> None:
    manager, gateway = _manager(tmp_path)
    _want(manager, 100)
    _filled(manager, gateway, 50)
    manager.sizes.set_factor("trend", Decimal(1))

    _want(manager, wanted)

    assert [order for order in _sent(gateway) if order[0] == "BUY"] == orders


def test_a_half_position_shrinks_at_its_own_share(tmp_path: Path) -> None:
    manager, gateway = _manager(tmp_path)
    _want(manager, 200)
    _filled(manager, gateway, 100)

    _want(manager, 60)

    assert _sent(gateway)[0] == ("SELL", 70), "30 of the 100 stay"


def test_a_reduction_of_the_operator_is_not_scaled(tmp_path: Path) -> None:
    manager, gateway = _manager(tmp_path)
    _hold(manager, 100)

    _want(manager, 60, exit_reason="operator")

    assert _sent(gateway)[0] == ("SELL", 40)
    assert manager.sizes.share("trend", "AAPL") == 1


def test_half_of_one_share_is_refused_and_says_why(tmp_path: Path) -> None:
    manager, gateway = _manager(tmp_path)
    result = _want(manager, 1)
    assert (result.status, result.rejection_reason) == ("rejected", "half_size_is_less_than_one_share")
    assert _sent(gateway) == []


def test_no_order_goes_out_if_the_size_cannot_be_saved(tmp_path: Path) -> None:
    class Records:
        def size_factors(self) -> dict[str, Decimal]:
            return {"trend": Decimal("0.5")}

        def position_sizes(self) -> dict[tuple[str, str], Any]:
            return {}

        def save_position_size(self, *_args: object) -> None:
            raise sqlite3.OperationalError("disk full")

    manager, gateway = _manager(tmp_path)
    manager.sizes = PositionSizes(Records())  # type: ignore[arg-type]

    result = _want(manager, 100)

    assert result.status != "submitted"
    assert _sent(gateway) == []
    assert _count_audit_rows(tmp_path / "audit.sqlite") == 0
