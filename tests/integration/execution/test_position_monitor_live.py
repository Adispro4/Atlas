# Feature: manual-position-close-detection
# Task 17.1: Deferred live integration tests for PositionMonitor
"""Live integration tests for PositionMonitor (Feature 9.2).

All tests require a live TWS/IB Gateway paper-trading connection.
Auto-skipped unless ``--run-tws`` is passed or ``TWS_HOST`` env var is set.

These tests verify:
  - ``reqPositions()`` round-trip data format for monitor consumption.
  - ``reqExecutions()`` fill format for discrepancy classification.
  - Flatten via the position-management API endpoint in paper mode.
  - External close detection when a position is closed via TWS desktop.

SAFETY: Tests interact with a PAPER account only.  Small positions
(1-2 shares) are used and cleaned up in ``finally`` blocks.

Run with:
    pytest tests/integration/execution/test_position_monitor_live.py --run-tws -v --tb=short
"""

from __future__ import annotations

import pytest


@pytest.mark.requires_tws
def test_reqpositions_position_monitor_roundtrip() -> None:
    """Real ``reqPositions()`` → collect → verify format for monitor consumption.

    Verifies that the gateway's ``request_positions()`` method produces
    position events with the exact dict schema expected by
    ``_collect_positions()``:
      - ``type: "position"`` / ``"position_end"``
      - ``contract: {symbol, secType, exchange, currency}`` (all str)
      - ``position: int | float``
      - ``avg_cost: int | float``

    Also verifies that ``position_end`` is received as the terminal
    event, matching the drain-until-end pattern in ``_collect_positions()``.
    """
    pytest.skip("Deferred until TWS connection available")


@pytest.mark.requires_tws
def test_reqexecutions_classification_roundtrip() -> None:
    """Real ``reqExecutions()`` → verify fill format for classification.

    Verifies that the gateway's ``request_executions()`` method produces
    execution detail events with the schema expected by
    ``_fetch_execution_reports()``:
      - ``type: "exec_details"`` / ``"exec_details_end"``
      - ``perm_id: int``
      - ``contract: {symbol, secType, exchange, currency}``
      - ``shares: int | float``
      - ``price: int | float``
      - ``side: str`` (``"BOT"`` or ``"SLD"``)

    Submits a small market order, waits for fill, then issues
    ``reqExecutions()`` with a time filter and verifies the fill
    appears in the response with matching ``perm_id``.
    """
    pytest.skip("Deferred until TWS connection available")


@pytest.mark.requires_tws
def test_flatten_via_api_paper_mode() -> None:
    """Real flatten via API endpoint in paper mode.

    End-to-end test:
      1. Start ``live.py`` in paper mode (background process).
      2. Submit a small BUY order via ``submit_signal()`` to establish
         a position.
      3. Call ``POST /api/strategy/{name}/flatten/{symbol}`` via httpx.
      4. Verify the response is ``{"status": "submitted", "order_id": N}``.
      5. Wait for the fill callback and verify the position is flat
         in the virtual ledger.
      6. Clean up: ensure position is flat before exiting.

    Requires the FastAPI server to be running on the configured
    ``monitoring.api_port`` (default 8421).
    """
    pytest.skip("Deferred until TWS connection available")


@pytest.mark.requires_tws
def test_external_close_detection_paper_mode() -> None:
    """Manually close a position in TWS, verify monitor detects it.

    This test requires MANUAL interaction:
      1. Start ``live.py`` in paper mode with position monitor enabled.
      2. Submit a small BUY order to establish a position.
      3. **Manually close the position in TWS desktop** (or via IBKR
         mobile) — the test pauses and waits for operator action.
      4. Verify that within ``2 x position_poll_interval_sec`` seconds,
         the monitor:
           a. Detects the discrepancy via ``_classify_discrepancies()``.
           b. Classifies it as ``"external_close"`` (unmatched PermId).
           c. Adjusts the virtual ledger to match the broker.
           d. Transitions the affected strategy to ``"paused"``.
           e. Writes a CRITICAL risk event and incident journal entry.

    Due to the manual interaction requirement, this test is expected
    to be run interactively by the operator, not in CI.
    """
    pytest.skip("Deferred until TWS connection available")
