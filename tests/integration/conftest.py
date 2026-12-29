"""Shared fixtures for Phase 4 live TWS integration tests.

Every fixture in this file creates real infrastructure (janus queues,
dispensers, gateways) connected to a live TWS/IB Gateway instance.
All tests consuming these fixtures MUST be marked ``@pytest.mark.requires_tws``
and will be auto-skipped unless ``--run-tws`` or ``TWS_HOST`` is set.

Prerequisites:
  - Paper TWS / IB Gateway running on the host:port in config/config.yaml
  - No other process using the same client_id_paper at the same time
  - US equity market data subscription (for AAPL/MSFT tick tests)
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import janus
import pytest

from src.core.config import SystemConfig, load_and_validate_config, resolve_config_path
from src.core.context import LiveContext
from src.core.request_ids import RequestIdDispenser
from src.gateway.gateway import ConnectionState, IBKRGateway
from src.gateway.order_ids import OrderIdDispenser
from src.gateway.rate_limiter import AsyncTokenBucketRateLimiter


if TYPE_CHECKING:
    from pathlib import Path


# ── Configuration ─────────────────────────────────────────────────────────────


@pytest.fixture(scope="session")
def tws_config() -> SystemConfig:
    """Load and validate the real config.yaml once per test session."""
    return load_and_validate_config(resolve_config_path(None))


# ── Low-level building blocks ─────────────────────────────────────────────────


@pytest.fixture
def janus_queue() -> janus.Queue[dict[str, Any]]:
    """Create a janus queue, close it on teardown."""
    q: janus.Queue[dict[str, Any]] = janus.Queue()
    yield q
    q.close()


@pytest.fixture
def request_id_dispenser() -> RequestIdDispenser:
    """Fresh dispenser starting at 50 000 (avoids collision with live IDs)."""
    return RequestIdDispenser(start_id=50_000)


@pytest.fixture
def rate_limiter(tws_config: SystemConfig) -> AsyncTokenBucketRateLimiter:
    """Real rate limiter matching config capacity."""
    rl = AsyncTokenBucketRateLimiter(
        capacity=tws_config.ibkr.outbound_msg_rate_limit,
        refill_rate=float(tws_config.ibkr.outbound_msg_rate_limit),
    )
    yield rl
    rl.close()


@pytest.fixture
def order_id_dispenser(tmp_path: Path) -> OrderIdDispenser:
    """Fresh OrderIdDispenser persisting to a temp DB."""
    return OrderIdDispenser(db_path=tmp_path / "oid_live.sqlite", start_id=1)


@pytest.fixture
def live_context(
    tws_config: SystemConfig,
    janus_queue: janus.Queue[dict[str, Any]],
    request_id_dispenser: RequestIdDispenser,
    order_id_dispenser: OrderIdDispenser,
    rate_limiter: AsyncTokenBucketRateLimiter,
    tmp_path: Path,
) -> LiveContext:
    """Fully wired LiveContext for integration tests."""
    return LiveContext(
        config=tws_config,
        janus_queue=janus_queue,
        request_id_dispenser=request_id_dispenser,
        order_id_dispenser=order_id_dispenser,
        rate_limiter=rate_limiter,
        state_db_path=tmp_path / "live_state.sqlite",
        audit_db_path=tmp_path / "audit.sqlite",
    )


# ── Gateway fixtures ──────────────────────────────────────────────────────────


@pytest.fixture
def gateway(
    live_context: LiveContext,
    rate_limiter: AsyncTokenBucketRateLimiter,
) -> IBKRGateway:
    """Construct an IBKRGateway (NOT connected). Tests call connect() themselves."""
    return IBKRGateway(live_context, rate_limiter=rate_limiter)


@pytest.fixture
def connected_gateway(
    gateway: IBKRGateway,
    janus_queue: janus.Queue[dict[str, Any]],
) -> IBKRGateway:
    """A gateway that is connected on entry and disconnected on teardown.

    Uses asyncio.run() so the fixture works in both sync and async tests.
    """

    async def _connect() -> None:
        await gateway.connect()

    async def _disconnect() -> None:
        await gateway.disconnect()

    asyncio.run(_connect())
    assert gateway._connection_state == ConnectionState.CONNECTED
    yield gateway
    asyncio.run(_disconnect())
    janus_queue.close()


# ── Helpers ───────────────────────────────────────────────────────────────────


def drain_events(
    q: janus.Queue[dict[str, Any]],
    *,
    timeout_sec: float = 10.0,
    stop_on: str | None = None,
) -> list[dict[str, Any]]:
    """Drain janus async_q until *stop_on* event type or timeout.

    Runs inside asyncio.run() — call from sync test functions.
    """

    async def _drain() -> list[dict[str, Any]]:
        collected: list[dict[str, Any]] = []
        deadline = asyncio.get_event_loop().time() + timeout_sec
        while True:
            remaining = deadline - asyncio.get_event_loop().time()
            if remaining <= 0:
                break
            try:
                ev = await asyncio.wait_for(q.async_q.get(), timeout=min(remaining, 1.0))
                collected.append(ev)
                if stop_on and ev.get("type") == stop_on:
                    break
            except TimeoutError:
                if stop_on is None:
                    break
                continue
        return collected

    return asyncio.run(_drain())


def collect_events_async(
    queue: asyncio.Queue[dict[str, Any]],
    *,
    timeout_sec: float = 10.0,
    stop_on: str | None = None,
) -> list[dict[str, Any]]:
    """Collect events from an asyncio.Queue (consumer queue) synchronously."""

    async def _collect() -> list[dict[str, Any]]:
        collected: list[dict[str, Any]] = []
        deadline = asyncio.get_event_loop().time() + timeout_sec
        while True:
            remaining = deadline - asyncio.get_event_loop().time()
            if remaining <= 0:
                break
            try:
                ev = await asyncio.wait_for(queue.get(), timeout=min(remaining, 1.0))
                collected.append(ev)
                if stop_on and ev.get("type") == stop_on:
                    break
            except TimeoutError:
                if stop_on is None:
                    break
                continue
        return collected

    return asyncio.run(_collect())


def make_aapl_contract() -> Any:
    """Return a minimal AAPL STK contract for SMART routing."""
    from ibapi.contract import Contract

    c = Contract()
    c.symbol = "AAPL"
    c.secType = "STK"
    c.exchange = "SMART"
    c.primaryExchange = "NASDAQ"
    c.currency = "USD"
    return c


def make_msft_contract() -> Any:
    """Return a minimal MSFT STK contract for SMART routing."""
    from ibapi.contract import Contract

    c = Contract()
    c.symbol = "MSFT"
    c.secType = "STK"
    c.exchange = "SMART"
    c.primaryExchange = "NASDAQ"
    c.currency = "USD"
    return c
