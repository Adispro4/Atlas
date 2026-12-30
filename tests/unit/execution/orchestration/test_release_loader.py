"""Which releases trade, and why others do not (strategy backtest plan, R29, R31, R35).

What then happens at the broker is tested in ``tests/e2e/test_releases.py``.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.core.config import SystemConfig
from src.core.errors import ConfigurationError
from src.core.releases import Release, ReleaseStore, TestedForm, shared_code_hash, trade_settings
from src.execution.orchestration.release_loader import load_releases


if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

_SINGLE = """
from pydantic import BaseModel
from src.strategy.base import BaseStrategy

class Trend(BaseStrategy):
    class Parameters(BaseModel):
        length: int = 5
    name = "trend"
    timeframe = "1 day"
    @property
    def min_warmup_bars(self):
        return self.parameters["length"]
    def generate_signals(self, data):
        return {}
    def on_fill(self, fill_event):
        pass
"""

_UNIVERSE = """
from pydantic import BaseModel
from src.strategy.base_universe import BaseUniverseStrategy

class Basket(BaseUniverseStrategy):
    class Parameters(BaseModel):
        top: int = 1
    name = "basket"
    universe_symbols = ["KO", "PEP"]
    rebalance_frequency = "weekly"
    min_warmup_bars = 3
    def generate_portfolio(self, universe_data):
        return {}
    def on_fill(self, fill_event):
        pass
"""

_BRACKETS = {
    "bracket_policy": "atr_bracket",
    "stop_loss_atr_multiplier": 2.0,
    "take_profit_atr_multiplier": 3.0,
    "atr_period": 14,
}


def _config(tmp_path: Path, *names: str, mode: str = "paper", **execution: Any) -> SystemConfig:
    return SystemConfig.model_validate(
        {
            "ibkr": {"trading_mode": mode},
            "storage": {
                "strategy_registry_db": str(tmp_path / "registry.sqlite"),
                "live_state_db": str(tmp_path / "state.sqlite"),
                "audit_db": str(tmp_path / "audit.sqlite"),
            },
            "execution": {"strategies": list(names), **execution},
        }
    )


def _promote(tmp_path: Path, name: str, source: str = _SINGLE, primary_exchange: str = "NYSE", **values: Any) -> None:
    """Save a release that nothing is wrong with, apart from what *values* change in its form."""
    universe = source.startswith(_UNIVERSE[:60])
    kind = "universe" if universe else "single"
    symbols = ["KO", "PEP"] if universe else ["KO"]
    schedule = "weekly" if universe else "daily"
    parameters: Mapping[str, Any] = {"top": 1} if universe else {"length": 5}
    form = TestedForm(
        strategy=name,
        kind=kind,  # type: ignore[arg-type]
        source=source,
        parameters=parameters,
        symbols=symbols,
        extra_symbols=[],
        schedule=schedule,
        settings=trade_settings(_config(tmp_path), kind=kind, schedule=schedule, symbols=symbols),
        brackets=None,
        code_hash=shared_code_hash(source),
    )
    release = Release(f"id-{name}", name, replace(form, **values), run_id="run", primary_exchange=primary_exchange)
    ReleaseStore(tmp_path / "registry.sqlite").add(release)


def test_symbols_schedule_and_brackets_come_from_the_releases(tmp_path: Path) -> None:
    _promote(tmp_path, "trend_ko", parameters={"length": 9})
    _promote(tmp_path, "basket", _UNIVERSE, brackets=_BRACKETS)
    other = {"basket": {**_BRACKETS, "stop_loss_atr_multiplier": 5.0}, "third": _BRACKETS}
    loaded = load_releases(_config(tmp_path, "basket", "trend_ko", "basket", universe_bracket_overrides=other))

    execution = loaded.config.execution
    assert (execution.strategies, execution.universe_strategies) == (["trend_ko"], ["basket"])
    assert execution.instruments["trend_ko"].model_dump(exclude_defaults=True) == {
        "symbol": "KO",
        "primary_exchange": "NYSE",
    }
    assert {name: item.stop_loss_atr_multiplier for name, item in execution.universe_bracket_overrides.items()} == {
        "basket": 2.0
    }
    assert loaded.ids == {"trend_ko": "id-trend_ko", "basket": "id-basket"}
    assert loaded.trading["trend_ko"].strategy.min_warmup_bars == 9
    assert loaded.refused == {}


@pytest.mark.parametrize(
    ("source", "values", "reason"),
    [
        (_SINGLE.replace("length: int = 5", "length: int = open('x')"), {}, "does not pass the checks"),
        (_SINGLE + "\nraise ValueError('broken')\n", {}, "broken"),
        ("import math\n", {}, "No BaseStrategy"),
        (_SINGLE, {"parameters": {"length": "many"}}, "expected int"),
        (_SINGLE, {"parameters": {"length": 0}}, "value 0 is < 1"),
        (_UNIVERSE, {"symbols": ["KO"]}, "other symbols or another schedule"),
        (_UNIVERSE, {"schedule": "daily"}, "other symbols or another schedule"),
        (_SINGLE, {"kind": "universe"}, "other symbols or another schedule"),
    ],
)
def test_a_release_that_cannot_be_traded_as_tested_is_refused(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, source: str, values: dict[str, Any], reason: str
) -> None:
    _promote(tmp_path, "bad", source, **values)
    _promote(tmp_path, "good")
    loaded = load_releases(_config(tmp_path, "bad", "good", "missing"))
    assert set(loaded.trading) == {"good"}
    assert reason in loaded.refused["bad"]
    assert "there is no release missing" in loaded.refused["missing"]
    assert "Strategy 'bad' does not trade" in caplog.text


@pytest.mark.parametrize("source", [_SINGLE, _UNIVERSE])
def test_london_is_refused_for_now(tmp_path: Path, source: str) -> None:
    _promote(tmp_path, "trend", source)
    listing = {"primary_exchange": "LSEETF", "currency": "GBP", "market": "LONDON"}
    loaded = load_releases(_config(tmp_path, "trend", listings={"KO": listing}))
    assert loaded.trading == {}
    assert "KO is listed in the market LONDON" in loaded.refused["trend"]


def test_a_ticker_means_one_contract(tmp_path: Path) -> None:
    for name, exchange in (("first", ""), ("second", "NYSE"), ("third", "ARCA"), ("fourth", "NYSE")):
        _promote(tmp_path, name, primary_exchange=exchange)
    loaded = load_releases(_config(tmp_path, "first", "second", "third", "fourth"))
    assert set(loaded.refused) == {"third"}
    assert "trades KO on ARCA" in loaded.refused["third"]
    assert loaded.config.execution.contract("KO").primary_exchange == "NYSE"

    listed = load_releases(_config(tmp_path, "second", "third", listings={"KO": {"primary_exchange": "ARCA"}}))
    assert set(listed.refused) == {"second"}


def test_only_promotion_to_live_lets_a_release_trade_live(tmp_path: Path) -> None:
    _promote(tmp_path, "trend")
    store = ReleaseStore(tmp_path / "registry.sqlite")
    store.add(replace(store.get("trend"), release_id="id-real", name="real", level="live"))
    for mode, trading in (("paper", {"trend", "real"}), ("live", {"real"})):
        assert set(load_releases(_config(tmp_path, "trend", "real", mode=mode)).trading) == trading


def test_the_configuration_may_not_say_what_a_strategy_trades(tmp_path: Path) -> None:
    config = _config(tmp_path, "trend", instruments={"trend": {"symbol": "KO"}}, universe_strategies=["basket"])
    with pytest.raises(ConfigurationError, match=r"remove execution\.instruments and execution\.universe_strategies"):
        load_releases(config)


def test_who_may_open_positions(tmp_path: Path) -> None:
    for name in ("trend", "changed"):
        _promote(tmp_path, name, **({"code_hash": "older"} if name == "changed" else {}))
    loaded = load_releases(_config(tmp_path, "trend", "changed", "missing"))
    state = MagicMock()
    states = {"trend": "active", "changed": "active"}
    state.get_state.side_effect = states.__getitem__

    assert loaded.why_no_entry("trend", state) is None
    assert "recheck changed" in str(loaded.why_no_entry("changed", state))
    assert "no release missing" in str(loaded.why_no_entry("missing", state))
    assert "not one of the releases" in str(loaded.why_no_entry("stranger", state))
    states["trend"] = "paused"
    assert loaded.why_no_entry("trend", state) == "the strategy is paused"
    del states["trend"]
    assert loaded.why_no_entry("trend", state) == "the strategy has not started"


def test_adam_is_told_about_every_problem(tmp_path: Path) -> None:
    _promote(tmp_path, "trend")
    _promote(tmp_path, "changed", code_hash="older")
    loaded = load_releases(_config(tmp_path, "trend", "changed", "missing"))
    notifier = MagicMock(send_alert=AsyncMock(side_effect=[OSError("no network"), None]))
    asyncio.run(loaded.alert(notifier))
    assert [call.args[3] for call in notifier.send_alert.await_args_list] == ["missing", "changed"]
    asyncio.run(loaded.alert(None))
