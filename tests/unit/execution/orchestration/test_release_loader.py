"""Which releases trade, and why others do not (strategy backtest plan, R29, R31, R35).

What then happens at the broker is tested in ``tests/e2e/test_releases.py``.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.core.config import ExecutionConfig, SystemConfig
from src.core.errors import ConfigurationError
from src.core.markets import LONDON, US
from src.core.releases import Release, ReleaseStore, TestedForm, same_group, shared_code_hash, trade_settings
from src.execution.orchestration.release_loader import load_releases, rebuilt
from src.strategy.parameters import ParameterError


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


_LSE = {"primary_exchange": "LSEETF", "currency": "GBP", "market": "LONDON"}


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
def test_a_london_release_loads_and_its_market_is_in_use(tmp_path: Path, source: str) -> None:
    listings = dict.fromkeys(("KO", "PEP"), _LSE)
    config = _config(tmp_path, "trend", listings=listings)
    kind = "universe" if source == _UNIVERSE else "single"
    symbols = ["KO", "PEP"] if source == _UNIVERSE else ["KO"]
    schedule = "weekly" if source == _UNIVERSE else "daily"
    settings = trade_settings(config, kind=kind, schedule=schedule, symbols=symbols)
    _promote(tmp_path, "trend", source, primary_exchange="", settings=settings)

    loaded = load_releases(config)

    assert loaded.refused == {}
    assert loaded.trading["trend"].no_entries is None
    assert loaded.markets == [LONDON]


def test_a_release_may_read_a_symbol_of_another_market(tmp_path: Path) -> None:
    source = _SINGLE.replace('timeframe = "1 day"', 'timeframe = "1 day"\n    extra_symbols = ["VUAG"]')
    _promote(tmp_path, "trend", source, extra_symbols=["VUAG"])

    loaded = load_releases(_config(tmp_path, "trend", listings={"VUAG": _LSE}))

    assert loaded.refused == {}
    assert (loaded.markets, loaded.markets_read) == ([US], [LONDON])


def test_a_second_fund_of_a_group_is_refused_and_the_first_in_the_configuration_wins(tmp_path: Path) -> None:
    _promote(tmp_path, "trend_ko")
    _promote(tmp_path, "trend_pep", symbols=["PEP"])
    listings = {symbol: {"group": "COLA"} for symbol in ("KO", "PEP")}

    for first, second, funds in (
        ("trend_ko", "trend_pep", "PEP holds the same as KO"),
        ("trend_pep", "trend_ko", "KO holds the same as PEP"),
    ):
        loaded = load_releases(_config(tmp_path, first, second, listings=listings))
        assert set(loaded.trading) == {first}
        assert loaded.refused == {second: f"{funds}, which {first} trades. An account trades only one of them"}


def test_strategies_may_share_a_fund_of_a_group(tmp_path: Path) -> None:
    _promote(tmp_path, "first")
    _promote(tmp_path, "second")
    loaded = load_releases(_config(tmp_path, "first", "second", listings={"KO": {"group": "COLA"}}))
    assert set(loaded.trading) == {"first", "second"}


def test_a_universe_with_two_funds_of_a_group_is_refused(tmp_path: Path) -> None:
    _promote(tmp_path, "basket", _UNIVERSE)
    loaded = load_releases(_config(tmp_path, "basket", listings={s: {"group": "COLA"} for s in ("KO", "PEP")}))
    assert loaded.trading == {}
    assert loaded.refused["basket"] == "KO holds the same as PEP, which it trades. An account trades only one of them"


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
    _promote(tmp_path, "real")
    ReleaseStore(tmp_path / "registry.sqlite", "live").go_live(store.get("real"), [], None)
    for mode, trading in (("paper", {"trend", "real"}), ("live", {"real"})):
        loaded = load_releases(_config(tmp_path, "trend", "real", mode=mode))
        assert set(loaded.trading) == trading
    assert "is for paper trading only" in loaded.refused["trend"]


def test_the_live_account_keeps_its_release_when_paper_gets_a_new_one(tmp_path: Path) -> None:
    store = ReleaseStore(tmp_path / "registry.sqlite")
    _promote(tmp_path, "trend")
    ReleaseStore(tmp_path / "registry.sqlite", "live").go_live(store.get("trend"), [], None)
    store.add(replace(store.get("trend"), release_id="id-newer"))

    ids = {mode: load_releases(_config(tmp_path, "trend", mode=mode)).ids for mode in ("paper", "live")}
    assert ids == {"paper": {"trend": "id-newer"}, "live": {"trend": "id-trend"}}


@pytest.mark.parametrize(
    ("mode", "start", "weight"),
    [
        ("paper", {}, 0.4),
        ("live", {}, 0.1),
        ("live", {"start_share": 0.5}, 0.2),
        ("live", {"full_weight_release": "id-trend"}, 0.4),
        ("live", {"full_weight_release": "id-older"}, 0.1),
    ],
)
def test_a_release_starts_small_in_the_live_account(
    tmp_path: Path, mode: str, start: dict[str, Any], weight: float
) -> None:
    """Also one that replaces a release which had its full weight. All else gets the weight that counts."""
    _promote(tmp_path, "trend")
    ReleaseStore(tmp_path / "registry.sqlite", "live").go_live(
        ReleaseStore(tmp_path / "registry.sqlite").get("trend"), [], None
    )
    raw = _config(tmp_path, "trend", mode=mode).model_dump(mode="json")
    raw["capital"]["strategy_weights"] = {"trend": 0.4, "missing": 0.3}
    raw["promotion"]["strategies"] = {"trend": start} if start else {}

    loaded = load_releases(SystemConfig.model_validate(raw))

    assert loaded.config.capital.strategy_weights == {"trend": pytest.approx(weight), "missing": 0.3}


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


@pytest.mark.parametrize(
    ("symbols", "others", "found"),
    [
        (["CSPX"], ["VUAG"], ("CSPX", "VUAG")),
        (["KO", "VUAG"], ["AAPL", "CSPX"], ("VUAG", "CSPX")),
        (["CSPX"], ["CSPX"], None),  # the same fund
        (["CSPX"], ["KO"], None),  # no group
        (["KO"], ["PEP"], None),  # neither has one
        (["CSPX"], ["VUKE"], None),  # another group
        ([], ["CSPX"], None),
    ],
)
def test_same_group(symbols: list[str], others: list[str], found: tuple[str, str] | None) -> None:
    execution = ExecutionConfig.model_validate(
        {"listings": {"CSPX": {"group": "SP500"}, "VUAG": {"group": "SP500"}, "VUKE": {"group": "FTSE"}}}
    )
    assert same_group(symbols, others, execution) == found


@pytest.mark.parametrize("source", [_SINGLE, _UNIVERSE], ids=["single", "universe"])
def test_a_strategy_is_made_anew_from_its_release(tmp_path: Path, source: str) -> None:
    values = {"brackets": _BRACKETS} if source is _UNIVERSE else {"parameters": {"length": 9}}
    _promote(tmp_path, "name", source, **values)
    item = replace(load_releases(_config(tmp_path, "name")).trading["name"], no_entries="blocked")
    item.strategy.damaged = True  # type: ignore[attr-defined]
    new = rebuilt(item)
    assert new.strategy is not item.strategy
    assert not hasattr(new.strategy, "damaged")
    assert new.strategy.parameters == item.strategy.parameters
    assert new.release is item.release
    assert new.no_entries == "blocked"


def test_a_release_whose_code_no_longer_fits_raises(tmp_path: Path) -> None:
    _promote(tmp_path, "trend")
    item = load_releases(_config(tmp_path, "trend")).trading["trend"]
    form = replace(item.release.form, parameters={"length": "many"})
    with pytest.raises(ParameterError):
        rebuilt(replace(item, release=replace(item.release, form=form)))
