"""Where each symbol is listed, and the one contract that follows from it."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from src.core.config import ExecutionConfig


_CSPX = {"primary_exchange": "LSEETF", "currency": "USD", "market": "LONDON"}


def test_a_symbol_without_an_entry_is_a_us_stock() -> None:
    contract = ExecutionConfig().contract("AAPL")
    assert (contract.symbol, contract.exchange, contract.currency, contract.primary_exchange) == (
        "AAPL",
        "SMART",
        "USD",
        "",
    )
    assert ExecutionConfig().listing("AAPL").market == "US"


def test_the_contract_follows_the_entry() -> None:
    execution = ExecutionConfig.model_validate({"listings": {"VUAG": _CSPX | {"currency": "GBP"}}})
    contract = execution.contract("VUAG")
    assert (contract.exchange, contract.currency, contract.primary_exchange) == ("SMART", "GBP", "LSEETF")


def test_a_us_stock_is_on_the_exchange_that_its_release_names() -> None:
    instruments = {
        "other": {"symbol": "PEP", "primary_exchange": "NASDAQ"},
        "plain": {"symbol": "KO"},
        "named": {"symbol": "KO", "primary_exchange": "NYSE"},
    }
    execution = ExecutionConfig.model_validate({"instruments": instruments})
    assert execution.contract("KO").primary_exchange == "NYSE"


@pytest.mark.parametrize(
    "wrong",
    [
        {"currency": "GBP"},
        {"market": "LONDON"},
        _CSPX | {"currency": "EUR"},
        _CSPX | {"market": "PARIS"},
        _CSPX | {"tick": 1},
    ],
)
def test_entries_that_are_refused(wrong: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        ExecutionConfig.model_validate({"listings": {"CSPX": wrong}})
