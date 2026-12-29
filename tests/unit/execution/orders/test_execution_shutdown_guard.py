"""Unit tests for ExecutionManager shutdown guard in submit_signal().

Feature: graceful-shutdown
Property 9: Shutdown Submission Guard — for any signal submitted via
submit_signal() while shutdown_event.is_set() is True, the result SHALL
have status="validation_error" and rejection_reason="shutdown_in_progress".

Validates: Requirements 7.5
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path  # noqa: TC003 — used at runtime
from typing import Any
from unittest.mock import MagicMock

from hypothesis import given, settings
from hypothesis import strategies as st

from src.core.config import SystemConfig
from src.core.context import LiveContext
from src.core.contracts import EquityContract
from src.core.request_ids import RequestIdDispenser
from src.execution.orders.execution import ExecutionManager
from src.execution.orders.risk import RiskGate
from src.gateway.order_ids import OrderIdDispenser
from src.strategy.models import SignalOutput


# ── Helpers ───────────────────────────────────────────────────────────────────


class _MockGateway:
    """Records outbound calls.  No calls expected when guard triggers."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any, ...]] = []

    async def place_order(self, order_id: int, contract: Any, order: Any) -> None:
        self.calls.append(("place_order", order_id, contract, order))

    async def cancel_order(self, order_id: int, order_cancel: Any = None) -> None:
        self.calls.append(("cancel_order", order_id))

    async def request_global_cancel(self) -> None:
        self.calls.append(("global_cancel",))

    async def place_emergency_order(self, order_id: int, contract: Any, order: Any) -> None:
        self.calls.append(("emergency_order", order_id, contract, order))

    async def request_emergency_global_cancel(self) -> None:
        self.calls.append(("emergency_global_cancel",))


def _make_em(
    tmp_path: Path,
    *,
    shutdown_event: asyncio.Event | None = None,
) -> tuple[ExecutionManager, _MockGateway]:
    """Create a wired ExecutionManager with the given shutdown_event."""
    config = SystemConfig(
        risk={
            "per_strategy_max_notional_usd": 250000,
            "per_strategy_max_contracts": 10000,
            "max_position_size_usd": 500000,
        },
    )
    mock_queue: Any = MagicMock()
    mock_queue.sync_q = MagicMock()
    mock_queue.async_q = MagicMock()
    mock_queue.async_q.get_nowait.side_effect = asyncio.QueueEmpty

    dispenser = OrderIdDispenser(db_path=tmp_path / "order_ids.sqlite", start_id=100)
    context = LiveContext(
        config=config,
        janus_queue=mock_queue,
        request_id_dispenser=RequestIdDispenser(start_id=1000),
        audit_db_path=tmp_path / "audit.sqlite",
        order_id_dispenser=dispenser,
    )
    ks = asyncio.Event()
    risk_gate = RiskGate(config=config, kill_switch_event=ks)
    gw = _MockGateway()
    em = ExecutionManager(
        context=context,
        gateway=gw,
        kill_switch_event=ks,
        risk_gate=risk_gate,
        shutdown_event=shutdown_event,
    )
    em.initialize_audit_db()
    return em, gw


def _valid_signal() -> SignalOutput:
    return SignalOutput(
        signal=1,
        confidence=0.8,
        target_position_size=100.0,
        metadata={"stop_loss_price": 145.0, "take_profit_price": 160.0},
    )


def _valid_contract() -> EquityContract:
    return EquityContract(symbol="AAPL", exchange="SMART", currency="USD")


def _fresh_bar_close() -> datetime:
    """Return a bar_close_time that is always fresh (5 seconds ago)."""
    return datetime.now(UTC) - timedelta(seconds=5)


# ══════════════════════════════════════════════════════════════════════════════
# Shutdown guard unit tests
# ══════════════════════════════════════════════════════════════════════════════


class TestShutdownGuardRejectsWhenSet:
    """When shutdown_event is set, submit_signal returns immediate rejection."""

    def test_shutdown_event_set_returns_validation_error(self, tmp_path: Path) -> None:
        event = asyncio.Event()
        event.set()
        em, gw = _make_em(tmp_path, shutdown_event=event)
        result = asyncio.run(
            em.submit_signal(
                strategy_name="sma_cross",
                signal=_valid_signal(),
                contract=_valid_contract(),
                last_price=150.0,
                bar_close_time=_fresh_bar_close(),
                timeframe="5 mins",
            )
        )
        assert result.status == "validation_error"
        assert result.rejection_reason == "shutdown_in_progress"

    def test_shutdown_event_set_no_gateway_calls(self, tmp_path: Path) -> None:
        event = asyncio.Event()
        event.set()
        em, gw = _make_em(tmp_path, shutdown_event=event)
        asyncio.run(
            em.submit_signal(
                strategy_name="sma_cross",
                signal=_valid_signal(),
                contract=_valid_contract(),
                last_price=150.0,
                bar_close_time=_fresh_bar_close(),
                timeframe="5 mins",
            )
        )
        assert gw.calls == []

    def test_shutdown_event_set_rejection_logged(self, tmp_path: Path, caplog: Any) -> None:
        import logging

        event = asyncio.Event()
        event.set()
        em, _gw = _make_em(tmp_path, shutdown_event=event)
        with caplog.at_level(logging.INFO):
            asyncio.run(
                em.submit_signal(
                    strategy_name="sma_cross",
                    signal=_valid_signal(),
                    contract=_valid_contract(),
                    last_price=150.0,
                    bar_close_time=_fresh_bar_close(),
                    timeframe="5 mins",
                )
            )
        assert "shutdown_in_progress" in caplog.text
        assert "sma_cross" in caplog.text


class TestShutdownGuardPassesWhenNotSet:
    """When shutdown_event is NOT set, signal proceeds past the guard."""

    def test_shutdown_event_not_set_proceeds(self, tmp_path: Path) -> None:
        event = asyncio.Event()  # not set
        em, _gw = _make_em(tmp_path, shutdown_event=event)
        result = asyncio.run(
            em.submit_signal(
                strategy_name="sma_cross",
                signal=_valid_signal(),
                contract=_valid_contract(),
                last_price=150.0,
                bar_close_time=_fresh_bar_close(),
                timeframe="5 mins",
            )
        )
        # Signal proceeds — reaches downstream processing (not rejected by guard)
        assert result.status != "validation_error" or result.rejection_reason != "shutdown_in_progress"


class TestShutdownGuardNoneBackwardCompat:
    """When shutdown_event is None, submit_signal proceeds normally."""

    def test_none_event_proceeds(self, tmp_path: Path) -> None:
        em, _gw = _make_em(tmp_path, shutdown_event=None)
        result = asyncio.run(
            em.submit_signal(
                strategy_name="sma_cross",
                signal=_valid_signal(),
                contract=_valid_contract(),
                last_price=150.0,
                bar_close_time=_fresh_bar_close(),
                timeframe="5 mins",
            )
        )
        # Signal proceeds — not rejected by shutdown guard
        assert result.status != "validation_error" or result.rejection_reason != "shutdown_in_progress"


# ══════════════════════════════════════════════════════════════════════════════
# Property 9 — Hypothesis
# ══════════════════════════════════════════════════════════════════════════════


class TestShutdownGuardProperty9:
    """Hypothesis property test for shutdown submission guard.

    # Feature: graceful-shutdown, Property 9: Shutdown Submission Guard
    """

    @given(
        strategy_name=st.from_regex(r"[a-z][a-z0-9_]{0,10}", fullmatch=True),
        signal_value=st.sampled_from([-1, 0, 1]),
        confidence=st.floats(min_value=0.0, max_value=1.0, allow_nan=False),
        target_size=st.floats(min_value=0.0, max_value=10000.0, allow_nan=False),
    )
    @settings(max_examples=50)
    def test_shutdown_set_always_rejects(
        self,
        tmp_path_factory: Any,
        strategy_name: str,
        signal_value: int,
        confidence: float,
        target_size: float,
    ) -> None:
        """For any valid signal while shutdown_event.is_set(), result is validation_error."""
        tmp_path = tmp_path_factory.mktemp("guard")
        event = asyncio.Event()
        event.set()
        em, gw = _make_em(tmp_path, shutdown_event=event)
        signal = SignalOutput(
            signal=signal_value,
            confidence=confidence,
            target_position_size=target_size,
            metadata={"stop_loss_price": 145.0, "take_profit_price": 160.0},
        )
        result = asyncio.run(
            em.submit_signal(
                strategy_name=strategy_name,
                signal=signal,
                contract=_valid_contract(),
                last_price=150.0,
                bar_close_time=_fresh_bar_close(),
                timeframe="5 mins",
            )
        )
        assert result.status == "validation_error"
        assert result.rejection_reason == "shutdown_in_progress"
        assert gw.calls == []
