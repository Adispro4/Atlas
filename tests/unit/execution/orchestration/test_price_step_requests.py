"""Which market rule is asked for, and whose answer is whose."""

from __future__ import annotations

import asyncio
from decimal import Decimal
from typing import Any

import pytest

from src.core.request_ids import RequestIdDispenser
from src.execution.orchestration import broker_requests
from src.execution.orchestration.broker_requests import BrokerRequests


_RULES = {26: [(0.0, 0.01)], 239: [(100.0, 0.02), (0.0, 0.0001)], 500: [(0.0, 0.0025)]}


class _Gateway:
    """Answers once *wait_for* rules have been asked for, the last one first. Everyone hears every answer."""

    def __init__(self, wait_for: int = 1) -> None:
        self.wait_for = wait_for
        self.asked: list[int] = []
        self.queues: dict[str, asyncio.Queue[dict[str, Any]]] = {}

    def register_consumer(self, name: str, queue: asyncio.Queue[dict[str, Any]], _types: frozenset[str]) -> None:
        self.queues[name] = queue

    def deregister_consumer(self, name: str) -> None:
        del self.queues[name]

    async def request_market_rule(self, rule_id: int) -> None:
        self.asked.append(rule_id)
        if len(self.asked) != self.wait_for:
            return
        for asked in reversed(self.asked):
            for queue in self.queues.values():
                queue.put_nowait({"type": "market_rule", "market_rule_id": asked, "steps": _RULES[asked]})


def _details(exchanges: str, rules: str) -> dict[str, Any]:
    return {"symbol": "VUAG", "validExchanges": exchanges, "marketRuleIds": rules}


def _requests(gateway: _Gateway) -> BrokerRequests:
    return BrokerRequests(gateway, RequestIdDispenser(start_id=1))


def test_the_rule_of_smart_counts_out_of_several_exchanges() -> None:
    gateway = _Gateway()
    steps = asyncio.run(_requests(gateway).price_steps(_details("LSEETF,SMART,AEB", "26,239,500")))
    assert gateway.asked == [239]
    assert steps.ladder == ((Decimal(0), Decimal("0.0001")), (Decimal(100), Decimal("0.02")))
    assert gateway.queues == {}


@pytest.mark.parametrize(
    ("exchanges", "rules"), [("LSEETF,AEB", "26,500"), ("", ""), ("SMART", ""), ("SMART,LSEETF", "239")]
)
def test_details_without_a_usable_rule_are_refused(exchanges: str, rules: str) -> None:
    gateway = _Gateway()
    with pytest.raises(ValueError, match=r".+"):
        asyncio.run(_requests(gateway).price_steps(_details(exchanges, rules)))
    assert gateway.asked == []


def test_two_rules_asked_at_the_same_time_keep_their_own_answers() -> None:
    requests = _requests(_Gateway(wait_for=2))

    async def both() -> list[Any]:
        return await asyncio.gather(
            requests.price_steps(_details("SMART", "26")), requests.price_steps(_details("SMART", "500"))
        )

    first, second = asyncio.run(both())
    assert (first.ladder, second.ladder) == (((Decimal(0), Decimal("0.01")),), ((Decimal(0), Decimal("0.0025")),))


def test_no_answer_is_a_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(broker_requests, "_CONTRACT_TIMEOUT_SECONDS", 0.05)
    gateway = _Gateway(wait_for=99)
    with pytest.raises(TimeoutError):
        asyncio.run(_requests(gateway).price_steps(_details("SMART", "26")))
    assert gateway.queues == {}
