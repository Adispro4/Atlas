"""Entries that wait for a price level, against paper TWS (docs/specs/stop-entries/spec.md, task 9).

Every test needs an account without positions or orders and is skipped
otherwise. They trade one share of a symbol and close it afterwards.

1. Before the open, started between 08:30 and 09:15 New York time. It ends
   shortly after the open::

       pytest tests/e2e/test_paper_stop_entries.py -k open --run-tws -m requires_tws -s

2. During US trading hours::

       pytest tests/e2e/test_paper_stop_entries.py -k session --run-tws -m requires_tws -s
"""

from __future__ import annotations

import asyncio
from datetime import datetime, time
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import pytest

from tests.e2e import test_paper_tws


if TYPE_CHECKING:
    from tests.e2e.harness import Atlas
    from tests.e2e.paper_account import OpenOrder
    from tests.e2e.test_paper_tws import PaperTws

pytestmark = pytest.mark.requires_tws

tws = test_paper_tws.tws
"""The fixture: a workspace on an empty paper account, which is empty again afterwards."""

_ET = ZoneInfo("America/New_York")
_MORNING_SECONDS = 75 * 60.0
_TRIGGER_SECONDS = 180.0


def _now() -> time:
    return datetime.now(_ET).time()


async def _price_now(tws: PaperTws, atlas: Atlas, symbol: str) -> float:
    """What one share costs now, from buying and selling one. Prices without a subscription are 15 minutes old."""
    old = await asyncio.to_thread(tws.account.price, symbol)
    limits = {"price": round(old * 1.019, 2), "stop": round(old * 0.85, 2), "goal": round(old * 1.25, 2)}
    result = await atlas.want(1, symbol, last=old, **limits)
    assert result.status == "submitted", result.rejection_reason
    await atlas.until(lambda: atlas.held("trend", symbol) == 1, f"one {symbol} to be bought", timeout=60)
    await atlas.settle(3)
    assert atlas.execution_manager is not None
    price = float(atlas.execution_manager.ledger.get_position("trend", symbol).avg_entry_price)
    await tws.want(atlas, 0, symbol)
    return price


async def _enter(
    tws: PaperTws,
    atlas: Atlas,
    symbol: str,
    distance: float,
    limit: float | None = None,
    *,
    price: float | None = None,
) -> None:
    """Send a buy of one share whose level is *distance* from *price* or the newest known one, as a share of it."""
    if price is None:
        price = await asyncio.to_thread(tws.account.price, symbol)
    result = await atlas.want(
        1,
        symbol,
        last=price,
        level=round(price * (1 + distance), 2),
        price=round(price * (1 + limit), 2) if limit is not None else None,
        stop=round(price * 0.85, 2),
        goal=round(price * 1.25, 2),
    )
    assert result.status == "submitted", result.rejection_reason


async def _orders(tws: PaperTws, symbol: str) -> list[tuple[str, str]]:
    found: list[OpenOrder] = await asyncio.to_thread(tws.account.open_orders)
    return sorted((order.kind, order.action) for order in found if order.symbol == symbol)


def _waiting(kind: str) -> list[tuple[str, str]]:
    return sorted([(kind, "BUY"), ("LMT", "SELL"), ("STP", "SELL")])


def _report(tws: PaperTws) -> None:
    columns = "symbol, order_type, action, aux_price, limit_price, status, avg_fill_price, error_code, rejection_reason"
    print(*tws.rows("audit", f"SELECT {columns} FROM order_audit ORDER BY id"), sep="\n")  # noqa: S608


def test_sent_before_the_open(tws: PaperTws) -> None:
    """L4: it sleeps until regular hours. One level is below the last close, so the open is probably beyond it."""
    if not time(8, 30) <= _now() <= time(9, 15):
        pytest.skip("start this between 08:30 and 09:15 in New York")
    # The limit of AAPL is 5.2% above its level, so that it fills wherever the market opens.
    tws.config["risk"]["entry_stop_limit_pct"] = 6.0
    held: dict[str, Any] = {}

    async def script(atlas: Atlas) -> None:
        await tws.ready(atlas)
        await _enter(tws, atlas, "AAPL", -0.03, limit=0.02)
        await _enter(tws, atlas, "MSFT", 0.10)
        await atlas.settle(5)
        assert await _orders(tws, "AAPL") == _waiting("STP LMT")
        assert await _orders(tws, "MSFT") == _waiting("STP LMT")
        await atlas.until(lambda: _now() >= time(9, 29, 30), "the open", timeout=_MORNING_SECONDS)
        assert atlas.held("trend", "AAPL") == 0, "nothing fills before regular hours"
        await atlas.until(lambda: _now() >= time(9, 32), "the first minutes", timeout=300)
        held["AAPL"] = atlas.held("trend", "AAPL")
        assert atlas.held("trend", "MSFT") == 0
        assert await _orders(tws, "MSFT") == _waiting("STP LMT")
        if held["AAPL"]:
            await tws.check_protection(atlas, 1, "AAPL")
        await atlas.stop()

    try:
        assert tws.run(script, timeout=_MORNING_SECONDS) == 0
    finally:
        _report(tws)
    # ``leave_orders_on_exchange`` is on: an entry may still fill after Atlas has ended, until the close.
    assert {order.symbol for order in tws.account.open_orders()} == {"AAPL", "MSFT"}
    assert held["AAPL"] == 1


def test_in_the_session_with_a_limit(tws: PaperTws) -> None:
    """L1 to L3: levels just above the market, below it, and far above it."""
    near = ("KO", "INTC", "CSCO")
    tws.config["shutdown"]["leave_orders_on_exchange"] = False

    async def script(atlas: Atlas) -> None:
        await tws.ready(atlas)
        await _enter(tws, atlas, "AAPL", 0.10)
        await _enter(tws, atlas, "MSFT", -0.005, limit=0.01, price=await _price_now(tws, atlas, "MSFT"))
        await atlas.until(lambda: atlas.held("trend", "MSFT") == 1, "the entry below the market", timeout=60)
        await atlas.settle(3)
        await tws.check_protection(atlas, 1, "MSFT")
        for symbol in near:
            await _enter(tws, atlas, symbol, 0.0003, limit=0.015, price=await _price_now(tws, atlas, symbol))
        await atlas.settle(5)
        print("just above the market:", {symbol: await _orders(tws, symbol) for symbol in near})
        await atlas.until(
            lambda: any(atlas.held("trend", symbol) for symbol in near),
            f"one of {near} to rise by 0.03%",
            timeout=_TRIGGER_SECONDS,
        )
        await atlas.settle(3)
        filled = next(symbol for symbol in near if atlas.held("trend", symbol))
        await tws.check_protection(atlas, 1, filled)
        assert atlas.held("trend", "AAPL") == 0
        assert await _orders(tws, "AAPL") == _waiting("STP LMT")
        await atlas.stop()

    try:
        assert tws.run(script, timeout=_TRIGGER_SECONDS + 420) == 0
    finally:
        _report(tws)
    assert "AAPL" not in {order.symbol for order in tws.account.open_orders()}, "the end cancels the waiting entry"


def test_in_the_session_without_a_limit(tws: PaperTws) -> None:
    """L5: with the setting off, a plain stop order with its stop-loss and target."""
    tws.config["risk"]["entry_stop_limit_pct"] = None

    async def script(atlas: Atlas) -> None:
        await tws.ready(atlas)
        await _enter(tws, atlas, "AAPL", 0.10)
        await _enter(tws, atlas, "MSFT", -0.005, price=await _price_now(tws, atlas, "MSFT"))
        await atlas.until(lambda: atlas.held("trend", "MSFT") == 1, "the entry below the market", timeout=60)
        await atlas.settle(3)
        await tws.check_protection(atlas, 1, "MSFT")
        assert await _orders(tws, "AAPL") == _waiting("STP")
        await atlas.stop()

    try:
        assert tws.run(script, timeout=300) == 0
    finally:
        _report(tws)
