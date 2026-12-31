"""Pauses strategies whose weight or limits changed while they were not paused.

Weights and limits may only change while the strategies that they affect are
paused. The dashboard takes care of that, but the files can also be edited by
hand. So each start compares them with those of the last one.
"""

from __future__ import annotations

import contextlib
import logging
from typing import TYPE_CHECKING, Any

from src.core.portfolio import LIMITS


if TYPE_CHECKING:
    from collections.abc import Iterable

    from src.core.config import SystemConfig
    from src.core.types import NotifierProtocol
    from src.execution.state.state import StatePersistence


__all__: list[str] = ["pause_after_changes"]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[STRATEGY.EXEC]"}


async def pause_after_changes(
    state: StatePersistence, config: SystemConfig, strategies: Iterable[str], notifier: NotifierProtocol | None
) -> list[str]:
    """Compare what each strategy may use now with its last start. Returns the ones that this paused.

    Call it before anything can send an order. A strategy that was paused, or
    stopped after errors, takes the new values over and stays as it is.
    """
    paused: list[str] = []
    for name in strategies:
        now = _terms(config, name)
        before = state.load_terms(name)
        # A setting that only one version of Atlas knows has not been changed by anybody.
        changes = [
            f"{key} was {before[key]} and is {value}"
            for key, value in now.items()
            if before is not None and key in before and before[key] != value
        ]
        if changes:
            reason = f"changed while it was not paused: {', '.join(changes)}"
            if state.pause_at_start(name, reason):
                paused.append(name)
                message = (
                    f"Strategy '{name}' is paused, because its weight or limits {reason}. It opens no positions "
                    f"until you resume it. Its stop-loss, target and closing rule go on"
                )
                logger.critical(message, extra=_DOMAIN)
                if notifier is not None:
                    with contextlib.suppress(OSError, RuntimeError):
                        await notifier.send_alert("CRITICAL", "strategy_paused", message, name)
            else:
                logger.info("New values for '%s': %s", name, ", ".join(changes), extra=_DOMAIN)
        if now != before:
            state.save_terms(name, now)
    return paused


def _terms(config: SystemConfig, name: str) -> dict[str, Any]:
    return (
        {"weight": config.capital.strategy_weights.get(name)}
        | config.drift.rule(name).model_dump()
        | {limit: getattr(config.risk, limit) for limit in LIMITS}
    )
