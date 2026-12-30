"""What each single-symbol strategy trades, confirmed with IBKR."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal


if TYPE_CHECKING:
    from src.core.config import ExecutionConfig
    from src.core.contracts import EquityContract
    from src.execution.orchestration.broker_requests import BrokerRequests
    from src.execution.orders.trading_hours import TradingHours


class InstrumentError(Exception):
    """A configured instrument cannot be traded."""


@dataclass(frozen=True)
class Instrument:
    """A US stock or ETF."""

    model: EquityContract
    schedule: Literal["daily", "weekly"]

    @property
    def symbol(self) -> str:
        """Ticker."""
        return self.model.symbol


async def resolve(
    execution: ExecutionConfig, strategy_name: str, requests: BrokerRequests, hours: TradingHours
) -> Instrument:
    """Find the one IBKR contract that a strategy trades, and record its trading hours.

    Raises ``InstrumentError`` if there is not exactly one, or if it is not
    a US stock or ETF in dollars. Raises ``IBKRError`` or ``TimeoutError``
    if IBKR does not answer.
    """
    config = execution.instruments[strategy_name]
    contract = execution.contract(config.symbol)
    found: dict[int, dict[str, Any]] = {
        details["conId"]: details for details in await requests.contract_details(contract.to_ibapi_contract())
    }
    if len(found) != 1:
        exchanges = sorted({str(details["primaryExchange"]) for details in found.values()})
        msg = f"IBKR has {len(found)} contracts for {config.symbol} (listed on {exchanges}). Set primary_exchange"
        raise InstrumentError(msg)
    (details,) = found.values()
    if details["secType"] != "STK" or details["currency"] != "USD":
        msg = f"{config.symbol} is {details['secType']} in {details['currency']}, not a US stock or ETF in USD"
        raise InstrumentError(msg)
    hours.update(config.symbol, details["liquidHours"], details["timeZoneId"])
    return Instrument(model=contract, schedule=config.schedule)
