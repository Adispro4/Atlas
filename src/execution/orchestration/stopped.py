"""What the operator is told about a strategy that was stopped after errors."""

from __future__ import annotations

from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from src.execution.orders.execution import VirtualLedger
    from src.execution.state.state import StatePersistence


__all__: list[str] = ["stopped_message", "with_error"]


def with_error(reason: str, error: str | None) -> str:
    """The reason of a stop, with the error itself if there was one."""
    return f"{reason}: {error}" if error else reason


def stopped_message(name: str, reason: str, ledger: VirtualLedger, state: StatePersistence) -> str:
    """The alert: why it stopped, what it still holds, and how to go on."""
    held = [
        f"{position.quantity.normalize():f} {symbol}"
        for symbol, position in ledger.get_positions_for_strategy(name).items()
        if position.quantity
    ]
    text = f"Strategy '{name}' is stopped after an error ({reason})."
    if held:
        text += (
            f" It still holds {', '.join(held)}. Its closing rule cannot run. Stop-loss and target stay at IBKR, "
            "if it has them. Close the position yourself if you do not want to wait for them."
        )
    try:
        again = state.get_state(name) == "disabled"
    except KeyError:
        again = False
    if again:
        return (
            f"{text} This has happened several times, so it starts again only once you confirm that the cause is solved"
        )
    return f"{text} It opens nothing until you start it again"
