"""One-off questions to IBKR: contract details, daily bars, past sessions and exchange rates.

Every request listens on a queue of its own, so requests that run at the same
time never take each other's answers.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any

from src.core.currency import NewestRate
from src.core.errors import IBKRError
from src.core.order_rules import PriceSteps
from src.core.precision import to_execution_decimal


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping
    from decimal import Decimal

    from src.core.request_ids import RequestIdDispenser


logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}

HISTORY_PACING_SECONDS: float = 11.0
"""Least time between two historical requests (data-pipeline.md §1)."""

_CONTRACT_TIMEOUT_SECONDS: float = 15.0
_HISTORY_TIMEOUT_SECONDS: float = 30.0
_DAYS_PER_YEAR = 365

ROUTE = "SMART"
"""Where Atlas sends its orders. IBKR has a price step for each exchange."""


class BrokerRequests:
    """Asks IBKR and waits for the complete answer.

    Every method raises ``IBKRError`` if IBKR refuses the request and
    ``TimeoutError`` if the answer does not arrive.
    """

    def __init__(self, gateway: Any, request_ids: RequestIdDispenser) -> None:
        self._gateway = gateway
        self._request_ids = request_ids
        self._history_lock = asyncio.Lock()
        self._next_history_at: float = 0.0

    async def contract_details(self, contract: Any) -> list[dict[str, Any]]:
        """Every contract that matches *contract*."""
        answers = await self._ask(
            lambda req_id: self._gateway.request_contract_details(req_id, contract),
            answer="contract_details",
            end="contract_details_end",
            timeout=_CONTRACT_TIMEOUT_SECONDS,
        )
        return [answer["contract_details"] for answer in answers]

    async def price_steps(self, details: Mapping[str, Any]) -> PriceSteps:
        """The steps in which the contract of these *details* is priced where Atlas sends its orders.

        Raises ``ValueError`` if IBKR names no usable rule.
        """
        rules = dict(zip(details["validExchanges"].split(","), details["marketRuleIds"].split(","), strict=True))
        if ROUTE not in rules:
            msg = f"IBKR has no price steps of {details['symbol']} for {ROUTE}"
            raise ValueError(msg)
        rule_id = int(rules[ROUTE])
        (answer,) = await self._ask(
            lambda _req_id: self._gateway.request_market_rule(rule_id),
            answer="market_rule",
            end=None,
            timeout=_CONTRACT_TIMEOUT_SECONDS,
            about=("market_rule_id", rule_id),
        )
        return PriceSteps(
            tuple(sorted((to_execution_decimal(low), to_execution_decimal(step)) for low, step in answer["steps"]))
        )

    async def daily_bars(self, contract: Any, sessions: int) -> list[dict[str, Any]]:
        """At least the last *sessions* daily bars, oldest first, stamped with midnight UTC of their day.

        The newest may be a bar of today that is still changing.
        """
        days = sessions * 7 // 5 + 15  # weekends, and a margin for holidays
        answers = await self._ask_history(contract, _duration(days), "TRADES", "historical_data", "historical_data_end")
        bars = [
            {
                "timestamp": datetime.strptime(answer["bar"]["date"][:8], "%Y%m%d").replace(tzinfo=UTC),
                **{field: float(answer["bar"][field]) for field in ("open", "high", "low", "close", "volume")},
                "synthetic": False,
            }
            for answer in answers
        ]
        return sorted(bars, key=lambda bar: bar["timestamp"])

    async def past_sessions(self, contract: Any, since: date) -> set[date]:
        """Days on which *contract* traded, from *since* until now. May include today."""
        days = (datetime.now(UTC).date() - since).days + 1
        answers = await self._ask_history(contract, _duration(days), "SCHEDULE", "historical_schedule", None)
        sessions = {
            datetime.strptime(session["date"][:8], "%Y%m%d").replace(tzinfo=UTC).date()
            for session in answers[0]["sessions"]
        }
        return {day for day in sessions if day >= since}

    async def newest_rate(self, contract: Any) -> NewestRate:
        """The newest exchange rate, halfway between bid and ask. It is at most an hour old while currencies trade."""
        answers = await self._ask_history(
            contract, "5 D", "MIDPOINT", "historical_data", "historical_data_end", bar_size="1 hour", all_hours=True
        )
        if not answers:
            raise IBKRError(0, "transient", "IBKR sent no exchange rate")
        newest = max((answer["bar"] for answer in answers), key=lambda bar: int(bar["date"]))
        if not newest["close"] > 0:
            raise IBKRError(0, "transient", f"IBKR sent an exchange rate of {newest['close']}")
        return NewestRate(to_execution_decimal(newest["close"]), datetime.fromtimestamp(int(newest["date"]), UTC))

    async def daily_rates(self, contract: Any, since: date) -> dict[date, Decimal]:
        """The exchange rate at the end of each day from *since* until now."""
        days = (datetime.now(UTC).date() - since).days + 1
        answers = await self._ask_history(
            contract, _duration(days), "MIDPOINT", "historical_data", "historical_data_end", all_hours=True
        )
        return {
            datetime.strptime(answer["bar"]["date"][:8], "%Y%m%d").replace(tzinfo=UTC).date(): to_execution_decimal(
                answer["bar"]["close"]
            )
            for answer in answers
        }

    async def _ask_history(
        self,
        contract: Any,
        duration: str,
        what: str,
        answer: str,
        end: str | None,
        *,
        bar_size: str = "1 day",
        all_hours: bool = False,
    ) -> list[dict[str, Any]]:
        async with self._history_lock:
            loop = asyncio.get_running_loop()
            await asyncio.sleep(max(self._next_history_at - loop.time(), 0.0))
            try:
                return await self._ask(
                    lambda req_id: self._gateway.request_historical_data(
                        req_id,
                        contract,
                        "",
                        duration,
                        bar_size,
                        what,
                        0 if all_hours else 1,
                        1 if bar_size == "1 day" else 2,  # as a date, or in seconds since 1970
                        False,
                    ),
                    answer=answer,
                    end=end,
                    timeout=_HISTORY_TIMEOUT_SECONDS,
                )
            finally:
                self._next_history_at = loop.time() + HISTORY_PACING_SECONDS

    async def _ask(
        self,
        send: Callable[[int], Awaitable[None]],
        *,
        answer: str,
        end: str | None,
        timeout: float,
        about: tuple[str, int] | None = None,
    ) -> list[dict[str, Any]]:
        """Send one request and collect its answers until *end*, or until the first one if there is no end event.

        *about* is the field and value that mark the answer if IBKR does not repeat the number of the request.
        """
        req_id = self._request_ids.next()
        field, value = about or ("req_id", req_id)
        name = f"request_{req_id}"
        events: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._gateway.register_consumer(name, events, frozenset({answer, "error"} | ({end} if end else set())))
        answers: list[dict[str, Any]] = []
        try:
            async with asyncio.timeout(timeout):
                await send(req_id)
                while True:
                    event = await events.get()
                    if event.get(field) != value:
                        continue
                    if event["type"] == end:
                        return answers
                    if event["type"] == answer:
                        answers.append(event)
                        if end is None:
                            return answers
                    elif event["severity"] != "informational":
                        raise IBKRError(event["error_code"], event["severity"], event["error_string"])
        finally:
            self._gateway.deregister_consumer(name)


def _duration(days: int) -> str:
    """How far back to ask, as IBKR wants it: more than a year only in years."""
    return f"{days} D" if days <= _DAYS_PER_YEAR else f"{days // _DAYS_PER_YEAR + 1} Y"
