"""Amounts of risk are in the base currency."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from src.core.config import RiskConfig, SystemConfig


AMOUNTS = (
    "initial_equity",
    "daily_loss_limit",
    "max_position_size",
    "per_strategy_max_notional",
    "margin_excess_liquidity_floor",
)


@pytest.mark.parametrize("name", AMOUNTS)
def test_an_old_name_in_dollars_is_refused_and_named(name: str) -> None:
    with pytest.raises(ValidationError, match=rf"base_currency.*{name}_usd"):
        SystemConfig(risk={f"{name}_usd": 10_000})


def test_every_old_name_is_listed_at_once() -> None:
    with pytest.raises(ValidationError) as refused:
        RiskConfig.model_validate({f"{name}_usd": 1000 for name in AMOUNTS})
    message = str(refused.value)
    assert all(f"{name}_usd" in message for name in AMOUNTS)


def test_an_old_name_is_refused_even_beside_the_new_one() -> None:
    with pytest.raises(ValidationError, match="daily_loss_limit_usd"):
        RiskConfig.model_validate({"daily_loss_limit": 500, "daily_loss_limit_usd": 500})


def test_all_amounts_are_left_out_by_default() -> None:
    assert RiskConfig().amounts_left_out == list(AMOUNTS)


@pytest.mark.parametrize("missing", AMOUNTS)
def test_the_amount_that_nobody_chose_is_named(missing: str) -> None:
    config = RiskConfig.model_validate({name: 1000 for name in AMOUNTS if name != missing})
    assert config.amounts_left_out == [missing]


def test_amounts_named_with_their_default_value_count_as_chosen() -> None:
    defaults = RiskConfig()
    config = RiskConfig.model_validate({name: getattr(defaults, name) for name in AMOUNTS})
    assert config.amounts_left_out == []


def test_base_currency_is_pounds_unless_set() -> None:
    assert RiskConfig().base_currency == "GBP"
    assert RiskConfig(base_currency="USD").base_currency == "USD"


@pytest.mark.parametrize("currency", ["EUR", "gbp", ""])
def test_another_base_currency_is_refused(currency: str) -> None:
    with pytest.raises(ValidationError, match="base_currency"):
        RiskConfig.model_validate({"base_currency": currency})
