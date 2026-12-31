"""The base currency and the cash of the account at IBKR."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.core.config import SystemConfig
from src.core.context import LiveContext
from src.core.request_ids import RequestIdDispenser
from src.execution.orders.prices import PriceBook
from src.gateway.gateway import IBKRGateway


def _book() -> tuple[PriceBook, asyncio.Queue[dict[str, Any]]]:
    gateway = MagicMock()
    gateway.request_account_updates = AsyncMock()
    book = PriceBook(gateway=gateway)
    return book, gateway.register_consumer.call_args.args[1]


def _value(key: str, currency: str, value: float) -> dict[str, Any]:
    return {"type": "account_value", "timestamp": datetime.now(UTC), "key": key, "currency": currency, "value": value}


def _while_running(book: PriceBook, body: Any) -> Any:
    async def run() -> Any:
        task = asyncio.create_task(book.run())
        try:
            return await asyncio.wait_for(body(), 5)
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    return asyncio.run(run())


def test_the_account_currency_arrives_in_time() -> None:
    book, queue = _book()

    async def body() -> str | None:
        waiting = asyncio.create_task(book.wait_for_account_currency(5))
        await asyncio.sleep(0)
        queue.put_nowait(_value("CashBalance", "USD", 10))
        queue.put_nowait(_value("NetLiquidation", "GBP", 12_345.67))
        return await waiting

    assert _while_running(book, body) == "GBP"
    assert book.broker_net_liquidation == Decimal("12345.67")


def test_a_known_currency_is_answered_without_waiting() -> None:
    book, queue = _book()

    async def body() -> str | None:
        queue.put_nowait(_value("NetLiquidation", "USD", 1))
        await book.wait_for_account_currency(5)
        return await book.wait_for_account_currency(0)

    assert _while_running(book, body) == "USD"


@pytest.mark.parametrize("timeout", [0.0, 0.05])
def test_without_a_net_liquidation_the_wait_ends_with_none(timeout: float) -> None:
    book, queue = _book()

    async def body() -> str | None:
        queue.put_nowait(_value("CashBalance", "GBP", 10))
        return await book.wait_for_account_currency(timeout)

    assert _while_running(book, body) is None


def test_cash_is_kept_by_currency_and_may_be_a_loan() -> None:
    book, queue = _book()

    async def body() -> None:
        queue.put_nowait(_value("CashBalance", "GBP", 500.25))
        queue.put_nowait(_value("CashBalance", "USD", 100))
        queue.put_nowait(_value("CashBalance", "USD", -250.5))
        while not queue.empty():
            await asyncio.sleep(0)

    _while_running(book, body)
    assert book.cash == {"GBP": Decimal("500.25"), "USD": Decimal("-250.5")}
    assert book.broker_net_liquidation is None
    assert book.account_currency is None


def test_margin_is_kept_apart_from_the_cash() -> None:
    book, queue = _book()

    async def body() -> None:
        queue.put_nowait(_value("ExcessLiquidity", "GBP", 9000.5))
        queue.put_nowait(_value("InitMarginReq", "GBP", 1000))
        queue.put_nowait(_value("ExcessLiquidity", "GBP", -20))
        while not queue.empty():
            await asyncio.sleep(0)

    _while_running(book, body)
    assert book.margin == {"ExcessLiquidity": Decimal(-20), "InitMarginReq": Decimal(1000)}
    assert book.cash == {}
    assert book.broker_net_liquidation is None
    assert book.account_values_at is not None


def _gateway() -> tuple[IBKRGateway, MagicMock]:
    queue = MagicMock()
    queue.async_q.get_nowait.side_effect = asyncio.QueueEmpty
    context = LiveContext(config=SystemConfig(), janus_queue=queue, request_id_dispenser=RequestIdDispenser())
    return IBKRGateway(context), queue


@pytest.mark.parametrize(
    ("key", "currency"),
    [
        ("NetLiquidation", "GBP"),
        ("CashBalance", "GBP"),
        ("CashBalance", "USD"),
        ("AvailableFunds", "GBP"),
        ("ExcessLiquidity", "GBP"),
        ("InitMarginReq", "GBP"),
        ("MaintMarginReq", "GBP"),
    ],
)
def test_the_gateway_passes_on_value_margin_and_cash_per_currency(key: str, currency: str) -> None:
    gateway, queue = _gateway()
    gateway.updateAccountValue(key, "-12.50", currency, "DU1")
    event = queue.sync_q.put.call_args.args[0]
    assert (event["type"], event["key"], event["currency"], event["value"]) == ("account_value", key, currency, -12.5)


@pytest.mark.parametrize(
    ("key", "currency"),
    [
        ("CashBalance", "BASE"),
        ("NetLiquidation", ""),
        ("BuyingPower", "GBP"),
        ("NetLiquidationByCurrency", "USD"),
        ("TotalCashBalance", "USD"),
        ("ExcessLiquidity-S", "GBP"),
    ],
)
def test_the_gateway_leaves_out_totals_and_other_figures(key: str, currency: str) -> None:
    gateway, queue = _gateway()
    gateway.updateAccountValue(key, "12", currency, "DU1")
    queue.sync_q.put.assert_not_called()


def test_an_unreadable_value_does_not_reach_the_ibapi_thread_as_an_error(caplog: pytest.LogCaptureFixture) -> None:
    gateway, queue = _gateway()
    gateway.updateAccountValue("CashBalance", "n/a", "USD", "DU1")
    queue.sync_q.put.assert_not_called()
    assert "updateAccountValue callback failed" in caplog.text
