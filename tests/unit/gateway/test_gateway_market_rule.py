"""The request and callback for the price steps of a market rule."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src.core.errors import IBKRConnectionError
from tests.unit.gateway.test_gateway_outbound import _make_connected_gateway, _make_gateway


def test_the_rule_is_asked_for_by_its_number() -> None:
    gateway, _queue = _make_connected_gateway()
    with patch("src.gateway.gateway.EClient.reqMarketRule") as sent:
        asyncio.run(gateway.request_market_rule(239))
    sent.assert_called_once_with(gateway, 239)


def test_nothing_is_asked_without_a_connection() -> None:
    gateway, _queue = _make_gateway()
    with patch("src.gateway.gateway.EClient.reqMarketRule") as sent, pytest.raises(IBKRConnectionError):
        asyncio.run(gateway.request_market_rule(239))
    sent.assert_not_called()


def test_the_answer_names_the_rule_and_its_steps() -> None:
    gateway, queue = _make_gateway()
    steps = [SimpleNamespace(lowEdge=0.0, increment=0.0001), SimpleNamespace(lowEdge=100.0, increment=0.02)]
    gateway.marketRule(239, steps)
    event = queue.sync_q.put.call_args.args[0]
    assert (event["type"], event["market_rule_id"], event["steps"]) == (
        "market_rule",
        239,
        [(0.0, 0.0001), (100.0, 0.02)],
    )
