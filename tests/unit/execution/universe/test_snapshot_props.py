# Feature: universe-live-execution-path
# Task 5.10: Property test for Property 13 — Snapshot price extraction
"""Hypothesis property test for ``_SnapshotCollector._is_valid_price()``
and LAST→CLOSE fallback logic.

P13: Valid prices (>0.0, finite, not -1.0) accepted; invalid prices
     (≤0.0, NaN, Inf, -1.0) rejected. Fallback: valid LAST → LAST used;
     invalid LAST + valid CLOSE → CLOSE; both invalid → symbol excluded.

``@settings(max_examples=200)``.

Requirements traced: Req 3.4.
"""

from __future__ import annotations

import asyncio
import math
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from hypothesis import given, settings
from hypothesis import strategies as st

from src.execution.universe.universe_scheduler import _SnapshotCollector


# ── Helpers ──────────────────────────────────────────────────────────────────


def _is_valid_reference(price: float) -> bool:
    """Reference implementation of the validity check for property assertion."""
    if price == -1.0:
        return False
    if price <= 0.0:
        return False
    return not (math.isnan(price) or math.isinf(price))


def _make_gateway() -> MagicMock:
    """Build a mock gateway."""
    gw = MagicMock()
    gw.request_market_data = AsyncMock()
    gw.cancel_market_data = AsyncMock()
    gw.register_consumer = MagicMock()
    gw.deregister_consumer = MagicMock()
    return gw


def _make_dispenser(start: int = 1000) -> MagicMock:
    """Build a mock RequestIdDispenser."""
    counter = {"val": start}

    def _next() -> int:
        v = counter["val"]
        counter["val"] += 1
        return v

    disp = MagicMock()
    disp.next = _next
    return disp


def _tick_event(req_id: int, tick_type: int, price: float) -> dict[str, Any]:
    """Build a tick_price event dict."""
    return {
        "type": "tick_price",
        "req_id": req_id,
        "tick_type": tick_type,
        "price": price,
        "attrib": None,
    }


# ── Price generation strategies ──────────────────────────────────────────────

# Prices that include sentinels.
_sentinel_prices = st.sampled_from([-1.0, 0.0, float("nan"), float("inf"), float("-inf")])

_valid_prices = st.floats(min_value=0.01, max_value=100000.0, allow_nan=False, allow_infinity=False)

_any_prices = st.one_of(_sentinel_prices, _valid_prices)


# ── Property 13a: _is_valid_price correctness ────────────────────────────────


@settings(max_examples=200)
@given(price=_any_prices)
def test_prop_13a_is_valid_price_correctness(price: float) -> None:
    """_is_valid_price matches reference implementation for all floats."""
    result = _SnapshotCollector._is_valid_price(price)
    expected = _is_valid_reference(price)
    assert result == expected, f"_is_valid_price({price!r}) = {result}, expected {expected}"


# ── Property 13b: LAST→CLOSE fallback integration ───────────────────────────


@settings(max_examples=200)
@given(last_price=_any_prices, close_price=_any_prices)
def test_prop_13b_fallback_logic(last_price: float, close_price: float) -> None:
    """Verify LAST→CLOSE fallback: valid LAST → LAST; invalid LAST + valid CLOSE → CLOSE; both invalid → empty."""

    async def _run() -> None:
        gw = _make_gateway()
        disp = _make_dispenser(9000)
        collector = _SnapshotCollector(
            gateway=gw,
            request_id_dispenser=disp,
            kill_switch_event=asyncio.Event(),
            shutdown_event=asyncio.Event(),
            snapshot_timeout_sec=0.2,
        )

        captured_queue: asyncio.Queue[dict[str, Any]] | None = None

        def _capture_register(name: str, queue: Any, event_types: Any) -> None:
            nonlocal captured_queue
            captured_queue = queue

        gw.register_consumer.side_effect = _capture_register

        async def _feed() -> None:
            await asyncio.sleep(0.02)
            assert captured_queue is not None
            # Always send CLOSE first, then LAST.
            await captured_queue.put(_tick_event(9000, 9, close_price))
            await captured_queue.put(_tick_event(9000, 4, last_price))

        symbols = ["AAPL"]
        contracts = {"AAPL": MagicMock()}

        feeder = asyncio.create_task(_feed())
        result = await collector.collect(symbols, contracts)
        await feeder

        last_valid = _is_valid_reference(last_price)
        close_valid = _is_valid_reference(close_price)

        if last_valid:
            assert "AAPL" in result
            assert result["AAPL"] == last_price
        elif close_valid:
            assert "AAPL" in result
            assert result["AAPL"] == close_price
        else:
            assert "AAPL" not in result

    asyncio.run(_run())
