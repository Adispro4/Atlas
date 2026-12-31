"""What the operator is told about, by name (R44, R47).

A part of Atlas reports an event in one of two ways. Where it has the notifier,
it calls ``send_alert()``. Elsewhere it marks the line that it logs anyway::

    logger.critical("%s has no stop", symbol, extra=_DOMAIN | alert("position_without_stop", strategy))

``src/notifications/`` sends both. Without it, the line is only logged.
"""

from __future__ import annotations

from typing import Any, get_args

from src.core.types import AlertEvent, Severity


__all__: list[str] = ["ALWAYS_SENT", "TITLES", "AlertEvent", "Severity", "alert", "alert_of"]

TITLES: dict[AlertEvent, str] = {
    "kill_switch": "KILL SWITCH",
    "start_failed": "Trading did not start",
    "trading_ended": "Trading ended because of an error",
    "shutdown": "Trading stops",
    "daily_loss_limit": "Daily loss limit reached",
    "drawdown": "Large fall of the equity",
    "connection_lost": "No connection to IBKR",
    "connection_back": "Connected to IBKR again",
    "position_difference": "Position differs from IBKR",
    "position_without_stop": "Position without a stop",
    "exit_failed": "A position was not closed as planned",
    "order_refused": "IBKR refused an order",
    "strategy_skipped": "No run today",
    "rebalance_skipped": "No rebalance",
    "strategy_stopped": "Strategy stopped after an error",
    "strategy_paused": "Strategy paused",
    "strategy_not_started": "Strategy not started",
    "release_problem": "Problem with a release",
    "drift": "Strategy differs from its backtest",
    "crash_found": "Started after a crash",
    "unknown_order": "An order at IBKR that Atlas does not know",
    "records_failed": "Atlas could not read or save its records",
    "limits_unchecked": "The loss limits do not see everything",
    "run_summary": "Morning run",
    "day_summary": "The day",
    "process_lost": "Atlas has gone or does not respond",
    "incident": "Trading differs from its backtest",
}
"""Every event, in the words of the message."""

ALWAYS_SENT: frozenset[AlertEvent] = frozenset({"kill_switch", "start_failed", "trading_ended", "shutdown"})
"""They cannot be switched off, and never wait for an earlier message of the same kind."""

if set(TITLES) != set(get_args(AlertEvent)):
    msg = "every alert needs a title"
    raise RuntimeError(msg)

_KEY = "atlas_alert"


def alert(event: AlertEvent, strategy: str | None = None, *, text: str | None = None) -> dict[str, Any]:
    """The ``extra`` of a log line that the operator is told about, with *text* instead of the line if given."""
    return {_KEY: (event, strategy, text)}


def alert_of(record: object) -> tuple[AlertEvent, str | None, str | None] | None:
    """Event, strategy and text that ``alert()`` put on a log record, or ``None``."""
    found: tuple[AlertEvent, str | None, str | None] | None = getattr(record, _KEY, None)
    return found
