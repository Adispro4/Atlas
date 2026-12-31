"""What each strategy trades, confirmed with IBKR."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from src.core.alerts import alert
from src.core.errors import IBKRError
from src.core.waiting import sleep_or_stop


if TYPE_CHECKING:
    import asyncio
    from collections.abc import Iterable, Sequence

    from src.core.config import ExecutionConfig
    from src.core.contracts import EquityContract
    from src.core.markets import Market
    from src.execution.orchestration.broker_requests import BrokerRequests
    from src.execution.orders.price_steps import PriceRules
    from src.execution.orders.trading_hours import TradingHours


logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[STRATEGY.EXEC]"}

_ATTEMPTS = 3
_RETRY_SECONDS: float = 5.0


class InstrumentError(Exception):
    """A configured instrument cannot be traded."""


@dataclass(frozen=True)
class OtherSymbol:
    """A symbol that a strategy reads the bars of without trading it."""

    model: EquityContract
    market: Market


@dataclass(frozen=True)
class Instrument:
    """The stock or ETF of a single-symbol strategy."""

    model: EquityContract
    schedule: Literal["daily", "weekly"]
    market: Market
    others: tuple[OtherSymbol, ...] = ()

    @property
    def symbol(self) -> str:
        """Ticker."""
        return self.model.symbol


class InstrumentFinder:
    """Confirms contracts with IBKR, and records their trading hours and price steps."""

    def __init__(
        self, execution: ExecutionConfig, requests: BrokerRequests, hours: TradingHours, price_rules: PriceRules
    ) -> None:
        self._execution = execution
        self._requests = requests
        self._hours = hours
        self._price_rules = price_rules

    async def find(self, strategy_name: str, *stop: asyncio.Event, reads: Sequence[str] = ()) -> Instrument | None:
        """What a single-symbol strategy trades and *reads*, or ``None`` with the reason logged."""
        config = self._execution.instruments.get(strategy_name)
        if config is None:
            logger.error(
                "Strategy '%s' is not activated: execution.instruments has no entry for it",
                strategy_name,
                extra=_DOMAIN,
            )
            return None
        if not await self.confirm(strategy_name, [config.symbol, *reads], *stop):
            return None
        return Instrument(
            model=self._execution.contract(config.symbol),
            schedule=config.schedule,
            market=self._execution.market_of(config.symbol),
            others=tuple(
                OtherSymbol(self._execution.contract(symbol), self._execution.market_of(symbol)) for symbol in reads
            ),
        )

    async def confirm(self, strategy_name: str, symbols: list[str], *stop: asyncio.Event) -> bool:
        """Whether IBKR has the one contract of each symbol. Logs why the strategy cannot be activated."""
        for symbol in symbols:
            problem: Exception | None = None
            for attempt in range(_ATTEMPTS):
                if attempt and not await sleep_or_stop(_RETRY_SECONDS, *stop):
                    return False
                try:
                    await self._confirm(symbol)
                    problem = None
                    break
                except (InstrumentError, IBKRError) as exc:
                    problem = exc
                    if isinstance(exc, InstrumentError) or exc.severity == "fatal":
                        break
                except TimeoutError:
                    problem = TimeoutError(f"IBKR did not answer about {symbol}")
            if problem is not None:
                logger.critical(
                    "Strategy '%s' is not activated: %s",
                    strategy_name,
                    problem,
                    extra=_DOMAIN | alert("strategy_not_started", strategy_name),
                )
                return False
        return True

    async def look_up(self, symbols: Iterable[str]) -> None:
        """Learn the hours and price steps of what the account holds. Without them, prices are rounded further."""
        for symbol in symbols:
            try:
                await self._confirm(symbol)
            except (InstrumentError, IBKRError, TimeoutError) as exc:
                logger.warning("No price steps of %s from IBKR: %s", symbol, exc or "no answer", extra=_DOMAIN)

    async def _confirm(self, symbol: str) -> None:
        listing, contract = self._execution.listing(symbol), self._execution.contract(symbol)
        found: dict[int, dict[str, Any]] = {
            details["conId"]: details for details in await self._requests.contract_details(contract.to_ibapi_contract())
        }
        if len(found) != 1:
            exchanges = sorted({str(details["primaryExchange"]) for details in found.values()})
            msg = f"IBKR has {len(found)} contracts for {symbol} (listed on {exchanges}). Set primary_exchange"
            raise InstrumentError(msg)
        (details,) = found.values()
        if details["secType"] != "STK" or details["currency"] != listing.currency:
            msg = f"{symbol} is {details['secType']} in {details['currency']}, not a stock or ETF in {listing.currency}"
            raise InstrumentError(msg)
        if details["priceMagnifier"] not in {0, 1}:
            msg = f"IBKR gives prices of {symbol} in 1/{details['priceMagnifier']} {listing.currency}, such as pence"
            raise InstrumentError(msg)
        self._hours.update(symbol, details["liquidHours"], details["timeZoneId"])
        if listing.market != "US":
            try:
                self._price_rules.update(symbol, await self._requests.price_steps(details))
            except ValueError as exc:
                raise InstrumentError(str(exc)) from exc
