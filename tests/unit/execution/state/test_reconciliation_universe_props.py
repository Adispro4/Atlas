"""Property tests for boot reconciliation universe strategy integration.

Property 17: Orphaned position rehydration — verifies that orphaned strategy
positions are detected, included in the verification sum, logged as WARNING,
and NOT auto-flattened.  Reconciliation must not halt due to orphaned positions.

Feature 8.2, Task 10.4.
"""

from __future__ import annotations

import asyncio
import logging
import tempfile
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

from hypothesis import given, settings
from hypothesis import strategies as st

from src.core.config import SystemConfig
from src.core.context import LiveContext
from src.core.request_ids import RequestIdDispenser
from src.execution.orders.execution import VirtualLedger, VirtualPosition
from src.execution.state.reconciliation import BootReconciler


# ── Shared helpers ────────────────────────────────────────────────────────────

# Valid strategy name characters per BaseStrategy contract: [a-z][a-z0-9_]*
_STRATEGY_NAME_ALPHABET = "abcdefghijklmnopqrstuvwxyz0123456789_"

_RECON_LOGGER_NAME = "src.execution.state.reconciliation"


def _make_reconciler_for_props(
    base_path: Path,
    *,
    strategies: list[str],
    universe_strategies: list[str],
) -> tuple[BootReconciler, VirtualLedger]:
    """Create a BootReconciler with mocked dependencies for property tests.

    Returns (reconciler, ledger).
    """
    config = SystemConfig(
        risk={"reconciliation_policy": "auto_adopt"},
        execution={
            "strategies": strategies,
            "universe_strategies": universe_strategies,
        },
    )
    mock_q: Any = MagicMock()
    mock_q.sync_q = MagicMock()
    mock_q.async_q = MagicMock()
    context = LiveContext(
        config=config,
        janus_queue=mock_q,
        request_id_dispenser=RequestIdDispenser(start_id=5000),
        state_db_path=base_path / "live_state.sqlite",
        audit_db_path=base_path / "audit.sqlite",
    )

    mock_gw = MagicMock()
    ledger = VirtualLedger()
    mock_sp = MagicMock()
    mock_sp._write_incident = MagicMock()
    mock_sp.get_session_state = MagicMock(return_value=None)
    mock_sp.update_phase = MagicMock()
    mock_em = MagicMock()
    mock_em.mark_burned_orders = MagicMock()

    ks = asyncio.Event()

    reconciler = BootReconciler(
        context=context,
        gateway=mock_gw,
        ledger=ledger,
        state_persistence=mock_sp,
        execution_manager=mock_em,
        kill_switch_event=ks,
        request_timeout_sec=5.0,
    )
    return reconciler, ledger


def _make_position(
    strategy_name: str,
    symbol: str,
    quantity: Decimal,
) -> VirtualPosition:
    """Create a minimal VirtualPosition for property tests."""
    now = datetime(2024, 8, 1, 12, 0, 0, tzinfo=UTC)
    side = "LONG" if quantity > Decimal("0") else ("SHORT" if quantity < Decimal("0") else "FLAT")
    return VirtualPosition(
        strategy_name=strategy_name,
        symbol=symbol,
        side=side,
        quantity=quantity,
        avg_entry_price=Decimal("100.00"),
        entry_time=now,
        last_update_time=now,
        perm_id=None,
        unrealized_pnl=Decimal("0"),
        realized_pnl=Decimal("0"),
    )


class _LogCapture(logging.Handler):
    """Lightweight log handler for use in hypothesis property tests.

    Avoids the ``caplog`` fixture which triggers the
    ``FailedHealthCheck.function_scoped_fixture`` issue.
    """

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    def clear(self) -> None:
        self.records.clear()


# ── Hypothesis strategies for generating test data ────────────────────────────

# Strategy names: must start with lowercase letter, 3-20 chars
_strategy_name_st = st.text(
    alphabet=_STRATEGY_NAME_ALPHABET,
    min_size=3,
    max_size=20,
).filter(lambda s: s[0].isalpha())

# Symbol names: 1-5 uppercase letters
_symbol_st = st.text(
    alphabet="ABCDEFGHIJKLMNOPQRSTUVWXYZ",
    min_size=1,
    max_size=5,
)

# Decimal quantities: non-zero (positive or negative), reasonable range
_qty_st = st.decimals(
    min_value=Decimal("-10000"),
    max_value=Decimal("10000"),
    allow_nan=False,
    allow_infinity=False,
    places=2,
).filter(lambda d: d != Decimal("0") and d != Decimal("0.00"))

# Shared log capture handler — installed once, cleared between examples.
_log_capture = _LogCapture()


def setup_module() -> None:
    """Attach the shared log capture handler to the reconciliation logger."""
    recon_logger = logging.getLogger(_RECON_LOGGER_NAME)
    recon_logger.addHandler(_log_capture)
    recon_logger.setLevel(logging.DEBUG)


def teardown_module() -> None:
    """Remove the shared log capture handler after all tests in this module."""
    recon_logger = logging.getLogger(_RECON_LOGGER_NAME)
    recon_logger.removeHandler(_log_capture)


# ═══════════════════════════════════════════════════════════════════════════════
# Property 17: Orphaned position rehydration
# ═══════════════════════════════════════════════════════════════════════════════


@settings(max_examples=200)
@given(
    configured_names=st.lists(_strategy_name_st, min_size=0, max_size=5, unique=True),
    orphan_names=st.lists(_strategy_name_st, min_size=1, max_size=5, unique=True),
    symbols_per_strat=st.lists(_symbol_st, min_size=1, max_size=3, unique=True),
    quantities=st.lists(_qty_st, min_size=1, max_size=3),
)
def test_prop17_orphaned_strategies_detected_and_included_in_sum(
    configured_names: list[str],
    orphan_names: list[str],
    symbols_per_strat: list[str],
    quantities: list[Decimal],
) -> None:
    """All orphaned positions are rehydrated and included in the
    verification sum.  WARNING is logged per orphaned strategy.
    Positions are NOT auto-flattened.  Reconciliation does not halt.
    """
    _log_capture.clear()

    # Ensure orphan names don't collide with configured names
    orphan_names = [n for n in orphan_names if n not in configured_names]
    if not orphan_names:
        return  # Degenerate case — skip

    base_path = Path(tempfile.mkdtemp())

    # Split configured_names between single-symbol and universe
    mid = len(configured_names) // 2
    single_strats = configured_names[:mid]
    universe_strats = configured_names[mid:]

    reconciler, ledger = _make_reconciler_for_props(
        base_path,
        strategies=single_strats,
        universe_strategies=universe_strats,
    )

    # Add configured strategy positions
    for strat_name in configured_names:
        for i, symbol in enumerate(symbols_per_strat):
            qty = quantities[i % len(quantities)]
            ledger.restore_position(_make_position(strat_name, symbol, qty))

    # Add orphan strategy positions
    for orphan_name in orphan_names:
        for i, symbol in enumerate(symbols_per_strat):
            qty = quantities[i % len(quantities)]
            ledger.restore_position(_make_position(orphan_name, symbol, qty))

    # Run orphan detection
    detected = reconciler._detect_orphaned_universe_strategies()

    # Verify: all orphan names are detected
    assert set(detected) == set(orphan_names), f"Expected orphans {set(orphan_names)}, got {set(detected)}"

    # Verify: WARNING logged for each orphan
    warning_messages = [r.message for r in _log_capture.records if r.levelno == logging.WARNING]
    for orphan_name in orphan_names:
        assert any(orphan_name in msg for msg in warning_messages), f"No WARNING logged for orphan '{orphan_name}'"

    # Verify: orphaned positions are still in the ledger (NOT auto-flattened)
    all_positions = ledger.get_all_positions()
    for orphan_name in orphan_names:
        assert orphan_name in all_positions, f"Orphan '{orphan_name}' was removed from ledger (auto-flattened?)"
        orphan_positions = all_positions[orphan_name]
        for symbol in symbols_per_strat:
            assert symbol in orphan_positions, f"Orphan '{orphan_name}' position for '{symbol}' was removed"
            pos = orphan_positions[symbol]
            assert pos.quantity != Decimal("0"), f"Orphan '{orphan_name}' position for '{symbol}' was zeroed"

    # Verify: orphaned positions are included in the verification sum
    net = reconciler._compute_net_virtual_positions()

    # For each symbol, compute expected sum across all strategies
    for symbol in symbols_per_strat:
        expected = Decimal("0")
        all_strat_names = list(configured_names) + list(orphan_names)
        for strat_name in all_strat_names:
            strat_pos = all_positions.get(strat_name, {})
            if symbol in strat_pos:
                expected += strat_pos[symbol].quantity

        identity = (symbol, "STK", "SMART", "USD")
        actual = net.get(identity, Decimal("0"))
        assert actual == expected, f"Net sum mismatch for {symbol}: expected={expected}, actual={actual}"


@settings(max_examples=200)
@given(
    configured_names=st.lists(_strategy_name_st, min_size=1, max_size=5, unique=True),
)
def test_prop17_no_orphans_when_all_configured(
    configured_names: list[str],
) -> None:
    """When all strategies with positions are configured, no orphans are detected."""
    base_path = Path(tempfile.mkdtemp())

    mid = len(configured_names) // 2
    single_strats = configured_names[:mid]
    universe_strats = configured_names[mid:]

    reconciler, ledger = _make_reconciler_for_props(
        base_path,
        strategies=single_strats,
        universe_strategies=universe_strats,
    )

    # Add positions for each configured strategy
    for strat_name in configured_names:
        ledger.restore_position(_make_position(strat_name, "AAPL", Decimal("100")))

    detected = reconciler._detect_orphaned_universe_strategies()

    assert detected == [], f"Expected no orphans, but got {detected}"
