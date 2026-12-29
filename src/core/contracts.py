"""Unified contract model (CT-01) for multi-asset instrument specification.

Provides typed Pydantic models for Equity, Future, Option, and FX contracts
with a ``to_ibapi_contract()`` method that constructs the ibapi ``Contract``
object at the gateway boundary.

This module is the system's internal contract representation. All code
outside ``src/gateway/`` and ``src/data/research_client.py`` should work
with these models rather than raw ibapi ``Contract`` objects.

The download-specific models in ``src/data/historical/models.py``
(``EquitySpec``, ``OptionSpec``, ``FutureSpec``) remain for backward
compatibility — they carry download-only fields (``allow_expired``,
``primary_exchange``) not needed in the general contract model.
"""

import logging
from typing import Literal

from pydantic import BaseModel, Field, field_validator


__all__: list[str] = [
    "ContractModel",
    "EquityContract",
    "ForexContract",
    "FutureContract",
    "OptionContract",
]

logger = logging.getLogger(__name__)

_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.CORE]"}


class EquityContract(BaseModel):
    """Equity (STK) contract specification.

    Covers common stocks and ETFs traded on IBKR-supported exchanges.
    """

    model_config = {"frozen": True, "strict": True}

    sec_type: Literal["STK"] = "STK"
    symbol: str = Field(min_length=1, max_length=10)
    exchange: str = Field(default="SMART", min_length=1)
    currency: str = Field(default="USD", min_length=3, max_length=3, pattern=r"^[A-Z]{3}$")
    primary_exchange: str = ""
    """Listing exchange, such as ``NASDAQ``. Tells apart companies that share a ticker."""

    def to_ibapi_contract(self) -> object:
        """Construct an ibapi Contract object for this equity.

        Returns ``object`` to avoid a hard import dependency on ibapi
        in ``src/core/``. The caller (gateway or research_client) can
        cast to ``ibapi.contract.Contract``.
        """
        from ibapi.contract import Contract

        c = Contract()
        c.symbol = self.symbol
        c.secType = self.sec_type
        c.exchange = self.exchange
        c.currency = self.currency
        c.primaryExchange = self.primary_exchange
        return c


class FutureContract(BaseModel):
    """Futures (FUT) contract specification.

    ``last_trade_date`` uses IBKR's YYYYMM or YYYYMMDD format.
    """

    model_config = {"frozen": True, "strict": True}

    sec_type: Literal["FUT"] = "FUT"
    symbol: str = Field(min_length=1, max_length=10)
    exchange: str = Field(min_length=1)
    currency: str = Field(default="USD", min_length=3, max_length=3, pattern=r"^[A-Z]{3}$")
    last_trade_date: str = Field(pattern=r"^\d{6}(\d{2})?$")
    multiplier: str = Field(pattern=r"^\d+$")

    def to_ibapi_contract(self) -> object:
        """Construct an ibapi Contract object for this future."""
        from ibapi.contract import Contract

        c = Contract()
        c.symbol = self.symbol
        c.secType = self.sec_type
        c.exchange = self.exchange
        c.currency = self.currency
        c.lastTradeDateOrContractMonth = self.last_trade_date
        c.multiplier = self.multiplier
        return c


class OptionContract(BaseModel):
    """Options (OPT) contract specification.

    ``right`` is "C" (call) or "P" (put).
    """

    model_config = {"frozen": True, "strict": True}

    sec_type: Literal["OPT"] = "OPT"
    symbol: str = Field(min_length=1, max_length=10)
    exchange: str = Field(min_length=1)
    currency: str = Field(default="USD", min_length=3, max_length=3, pattern=r"^[A-Z]{3}$")
    strike: float = Field(ge=0.01, le=99999.99)
    right: Literal["C", "P"]
    last_trade_date: str = Field(pattern=r"^\d{6}(\d{2})?$")
    multiplier: str = Field(default="100", pattern=r"^\d+$")

    def to_ibapi_contract(self) -> object:
        """Construct an ibapi Contract object for this option."""
        from ibapi.contract import Contract

        c = Contract()
        c.symbol = self.symbol
        c.secType = self.sec_type
        c.exchange = self.exchange
        c.currency = self.currency
        c.strike = self.strike
        c.right = self.right
        c.lastTradeDateOrContractMonth = self.last_trade_date
        c.multiplier = self.multiplier
        return c


class ForexContract(BaseModel):
    """Foreign exchange (CASH) contract specification.

    ``symbol`` is the base currency, ``currency`` is the quote currency.
    E.g., symbol="EUR", currency="USD" for EUR.USD.
    """

    model_config = {"frozen": True, "strict": True}

    sec_type: Literal["CASH"] = "CASH"
    symbol: str = Field(min_length=3, max_length=3, pattern=r"^[A-Z]{3}$")
    exchange: str = Field(default="IDEALPRO", min_length=1)
    currency: str = Field(min_length=3, max_length=3, pattern=r"^[A-Z]{3}$")

    @field_validator("currency")
    @classmethod
    def _validate_currency_differs_from_symbol(cls, v: str, info: object) -> str:
        """Quote currency must differ from base currency (symbol)."""
        data = info.data if hasattr(info, "data") else {}
        symbol = data.get("symbol")
        if symbol and v == symbol:
            raise ValueError(f"Currency '{v}' must differ from symbol (base currency)")
        return v

    def to_ibapi_contract(self) -> object:
        """Construct an ibapi Contract object for this forex pair."""
        from ibapi.contract import Contract

        c = Contract()
        c.symbol = self.symbol
        c.secType = self.sec_type
        c.exchange = self.exchange
        c.currency = self.currency
        return c


# Discriminated union of all contract types
ContractModel = EquityContract | FutureContract | OptionContract | ForexContract
"""Union type for dispatching on sec_type across the system."""
