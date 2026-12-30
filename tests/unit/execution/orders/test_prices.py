"""PriceBook and the valuation of positions."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

from src.execution.orders.execution import VirtualLedger
from src.execution.orders.prices import PriceBook
from src.execution.orders.risk import TickBasedEquityProvider


NOW = datetime(2026, 12, 29, 15, tzinfo=UTC)


def _fill(ledger: VirtualLedger, quantity: int, price: int) -> None:
    ledger.on_fill(
        strategy_name="s",
        symbol="AAPL",
        fill_qty=Decimal(quantity),
        fill_price=Decimal(price),
        perm_id=1,
        timestamp=NOW,
    )


def test_older_and_unusable_prices_are_ignored() -> None:
    prices = PriceBook(gateway=MagicMock())
    assert prices.get_last_price("AAPL") is None
    prices.update("AAPL", 100.0, NOW)
    prices.update("AAPL", 90.0, NOW - timedelta(hours=1))
    for bad in (0.0, -1.0, float("nan"), float("inf")):
        prices.update("AAPL", bad, NOW + timedelta(hours=1))
    assert prices.get_last_price("AAPL") == Decimal("100")


def test_the_close_replaces_prices_of_its_session_and_gives_way_to_later_ones() -> None:
    prices = PriceBook(gateway=MagicMock())
    midnight = NOW.replace(hour=0)  # daily bars are stamped with the start of their day
    prices.update("AAPL", 97.0, NOW)
    prices.update_close("AAPL", 100.0, midnight)
    assert prices.get_last_price("AAPL") == Decimal(100)
    prices.update("AAPL", 101.0, NOW + timedelta(days=1))
    prices.update_close("AAPL", 100.0, midnight)
    assert prices.get_last_price("AAPL") == Decimal(101)


def test_short_position_loses_when_the_price_rises() -> None:
    ledger, prices = VirtualLedger(), PriceBook(gateway=MagicMock())
    _fill(ledger, -10, 100)
    prices.update("AAPL", 103.0, NOW)
    provider = TickBasedEquityProvider(
        ledger, Decimal(1000), prices=prices, total_commission=lambda: Decimal("1.5"), currency="GBP"
    )
    assert asyncio.run(provider.get_equity()) == Decimal("968.5")
    assert ledger.get_position("s", "AAPL").unrealized_pnl == Decimal(-30)


def test_waits_for_prices_of_held_positions_only() -> None:
    async def run() -> None:
        ledger, prices = VirtualLedger(), PriceBook(gateway=MagicMock())
        assert await prices.wait_for(ledger.open_symbols, 0.01) == set()
        _fill(ledger, 10, 100)
        assert await prices.wait_for(ledger.open_symbols, 0.01) == {"AAPL"}
        waiting = asyncio.create_task(prices.wait_for(ledger.open_symbols, 5))
        await asyncio.sleep(0)
        prices.update("AAPL", 101.0, NOW)
        assert await waiting == set()

    asyncio.run(run())


def test_a_listing_in_another_currency_does_not_price_the_one_that_atlas_trades() -> None:
    async def scenario() -> Decimal | None:
        gateway = MagicMock(request_account_updates=AsyncMock())
        prices = PriceBook(gateway=gateway, currency_of={"VUSA": "GBP"}.__getitem__)
        events = gateway.register_consumer.call_args.args[1]
        for currency, price in (("GBP", 100.0), ("EUR", 115.0)):
            events.put_nowait(
                {
                    "type": "portfolio_update",
                    "timestamp": NOW,
                    "contract": {"symbol": "VUSA", "currency": currency},
                    "position": 5.0,
                    "market_price": price,
                }
            )
        task = asyncio.create_task(prices.run())
        await prices.wait_for(lambda: {"VUSA"}, timeout=1)
        for _ in range(5):
            await asyncio.sleep(0)
        task.cancel()
        assert events.empty()
        return prices.get_last_price("VUSA")

    assert asyncio.run(scenario()) == Decimal(100)
