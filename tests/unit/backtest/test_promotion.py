"""From a saved backtest to a release: what is refused, and what a repeated test finds."""

from __future__ import annotations

import sqlite3
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any

import pytest
import time_machine

from src.backtest import strategy_runs
from src.backtest.promotion import check_stages, promote, recheck, retire
from src.backtest.strategy_runs import StrategyRun, repeat_run
from src.core import releases
from src.core.config import SystemConfig
from src.core.errors import StrategyBacktestError
from src.core.releases import ReleaseError, ReleaseStore, why_no_entries
from src.data.historical.metadata import MetadataIndex
from tests.passed_steps import pass_steps
from tests.unit.backtest.test_strategy_runs import SINGLE, TODAY, UNIVERSE, Folder, buyer


if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


@pytest.fixture(autouse=True)
def _today() -> Iterator[None]:
    with time_machine.travel(TODAY, tick=False):
        yield


def with_parameters(source: str) -> str:
    """The same strategy with a Parameters model, which live trading asks for."""
    head, rest = source.split("    name = ", 1)
    model = "    class Parameters(BaseModel):\n        unused: int = 1\n\n"
    return f"from pydantic import BaseModel\n{head}{model}    name = {rest}"


@pytest.fixture
def folder(tmp_path: Path) -> Folder:
    made = Folder(tmp_path)
    made.write_strategy("buyer", with_parameters(SINGLE))
    made.write_strategy("pair", with_parameters(UNIVERSE))
    made.bars("AAA")
    made.bars("BBB")
    made.rates()
    metadata = MetadataIndex(tmp_path.resolve() / "historical" / "metadata.sqlite")
    for symbol in ("AAA", "BBB"):
        metadata.update_last_downloaded(symbol, "STK", "SMART", "USD", "1 day", datetime(2026, 3, 16, tzinfo=UTC))
    metadata.close()
    return made


def settings(folder: Folder, **sections: dict[str, Any]) -> SystemConfig:
    values = folder.settings().model_dump(mode="json")
    values["storage"] |= {
        "live_state_db": str(folder.root / "state.sqlite"),
        "audit_db": str(folder.root / "audit.sqlite"),
    }
    for name, changed in sections.items():
        values[name] |= changed
    return SystemConfig.model_validate(values)


def account(folder: Folder, **positions: float) -> None:
    """The databases of an account that holds *positions* under the name ``buyer``."""
    for file, table in (
        ("state", "strategy_positions (strategy_name TEXT, symbol TEXT, quantity REAL)"),
        ("audit", "order_audit (strategy_name TEXT, status TEXT)"),
    ):
        connection = sqlite3.connect(folder.root / f"{file}.sqlite")
        connection.execute(f"CREATE TABLE {table}")
        if file == "state":
            rows = [("buyer", symbol, quantity) for symbol, quantity in positions.items()]
            connection.executemany("INSERT INTO strategy_positions VALUES (?, ?, ?)", rows)
        connection.commit()
        connection.close()


def change(folder: Folder, sql: str) -> None:
    connection = sqlite3.connect(folder.database)
    connection.execute(sql)
    connection.commit()
    connection.close()


def tuned(**values: Any) -> StrategyRun:
    return StrategyRun(**{"name": "tuned", "symbol": "AAA"} | values)


def ready(folder: Folder, *strategies: StrategyRun, **request: Any) -> str:
    """The ID of a finished run whose strategies have passed walk-forward and the check on unseen data."""
    run_id, ended = folder.run(*strategies, **request)
    assert ended == "finished"
    for strategy in strategies or [buyer()]:
        pass_steps(folder.database, run_id, strategy.name)
    return run_id


# ── Promotion ────────────────────────────────────────────────────────────────


def test_a_release_holds_exactly_what_the_run_tested(folder: Folder) -> None:
    run_id = ready(folder, tuned(parameters={"share": 0.05}, schedule="weekly"), unseen_from=date(2026, 3, 1))
    folder.write_strategy("tuned", "changed after the test")

    release = promote(settings(folder), run_id, "tuned", name="tuned_aaa", primary_exchange="NYSE", note="first")

    assert (release.name, release.form.strategy, release.level) == ("tuned_aaa", "tuned", "paper")
    assert (release.run_id, release.primary_exchange, release.note) == (run_id, "NYSE", "first")
    assert "class Tuned" in release.form.source
    assert release.form.parameters == {"share": 0.05, "hold": 3}
    assert (release.form.symbols, release.form.extra_symbols, release.form.schedule) == (["AAA"], ["BBB"], "weekly")
    assert release.unseen_from == "2026-03-01"
    assert [stage["name"] for stage in release.stages] == [
        "backtest",
        "current form",
        "strategy",
        "trades",
        "prices",
        "search",
        "walk-forward",
        "unseen data",
        "costs",
        "repeated",
    ]
    assert all(stage["passed"] for stage in release.stages)
    [(saved,)] = folder.rows("SELECT fingerprint FROM backtest_strategies")
    assert release.form.fingerprint == saved


def test_a_universe_strategy_keeps_its_brackets(folder: Folder) -> None:
    config = settings(folder)
    run_id = ready(folder, StrategyRun(name="pair"))
    # It never sells, so it has no closed trade and cannot be promoted.
    with pytest.raises(ReleaseError, match="closed 0 trades and needs at least 1"):
        promote(config, run_id, "pair")
    assert not next(stage for stage in check_stages(config, run_id, "pair") if stage.name == "trades").passed


def test_versions_that_were_tried_are_counted(folder: Folder) -> None:
    for share in (0.01, 0.02, 0.02, 0.03):
        run_id = ready(folder, tuned(parameters={"share": share}))
    assert promote(settings(folder), run_id, "tuned").combinations_tried == 3


@pytest.mark.parametrize(
    ("sql", "message"),
    [
        ("UPDATE backtest_runs SET status = 'stopped'", "is stopped. Only a finished backtest counts"),
        ("UPDATE backtest_strategies SET form = replace(form, '10.0', '99.0')", "was changed in the database"),
        ("UPDATE backtest_symbols SET provider = 'yahoo'", "the prices of AAA are not IBKR's"),
        ("DELETE FROM backtest_trades", "needs at least 1"),
        ("UPDATE backtest_trades SET quantity = 11 WHERE number = 2", "repeated: trade of .* quantity was 11.0"),
        ("DELETE FROM backtest_trades WHERE number = 2", "repeated: "),
        (
            "CREATE TABLE pipeline_runs AS SELECT 'buyer' AS strategy_name",
            "an engine that does not follow the rules of live",
        ),
    ],
)
def test_what_may_not_be_promoted(folder: Folder, sql: str, message: str) -> None:
    run_id = ready(folder)
    change(folder, sql)
    with pytest.raises(ReleaseError, match=message):
        promote(settings(folder), run_id, "buyer")
    assert ReleaseStore(folder.database).names() == []


def test_a_strategy_written_as_code_cannot_have_searched_parameters(folder: Folder) -> None:
    run_id = ready(folder, tuned(combinations_tried=40))
    with pytest.raises(ReleaseError, match="Build the strategy from components and search there"):
        promote(settings(folder), run_id, "tuned")


def test_a_failed_run_an_unknown_run_and_an_unknown_strategy(folder: Folder) -> None:
    config = settings(folder)
    with pytest.raises(ReleaseError, match="does not exist"):
        promote(config, "nothing", "buyer")
    run_id, ended = folder.run(buyer(symbol="ZZZ"))
    assert ended == "failed"
    for run, strategy, message in (
        (run_id, "buyer", "is failed"),
        ("nothing", "buyer", "there is no run nothing"),
        (run_id, "pair", "did not test pair"),
    ):
        with pytest.raises(ReleaseError, match=message):
            promote(config, run, strategy)
    with pytest.raises(ReleaseError, match="not a valid name"):
        promote(config, run_id, "buyer", name="Not Valid")


def test_a_strategy_that_answers_differently_is_refused(folder: Folder) -> None:
    source = (folder.implementations / "buyer.py").read_text()
    folder.write_strategy(
        "buyer", "import random\n\n" + source.replace("len(data) % 7", "random.SystemRandom().randrange(7)")
    )
    run_id = ready(folder)
    with pytest.raises(ReleaseError, match="does not give the same result when it is repeated"):
        promote(settings(folder), run_id, "buyer")


def test_a_file_of_the_adhoc_builder_and_forbidden_code_are_refused(folder: Folder) -> None:
    source = (folder.implementations / "buyer.py").read_text()
    folder.write_strategy("buyer", '"""Auto-generated strategy from ad-hoc backtest config.\n"""\n' + source)
    run_id = ready(folder)
    with pytest.raises(ReleaseError, match="ad-hoc builder"):
        promote(settings(folder), run_id, "buyer")
    folder.write_strategy("buyer", "import socket\n" + source)
    run_id = ready(folder)
    with pytest.raises(ReleaseError, match="breaks the rules for strategies"):
        promote(settings(folder), run_id, "buyer")


def test_a_run_with_other_settings_or_code_must_be_done_again(folder: Folder, monkeypatch: pytest.MonkeyPatch) -> None:
    run_id = ready(folder)
    with pytest.raises(ReleaseError, match=r"entry_collar_pct is 3.0 and was 2.0. Test the strategy again"):
        promote(settings(folder, risk={"entry_collar_pct": 3}), run_id, "buyer")
    monkeypatch.setattr(releases, "version", lambda _name: "99.0")
    with pytest.raises(ReleaseError, match="the code of Atlas that decides its trades has changed"):
        promote(settings(folder), run_id, "buyer")


def test_a_strategy_that_uses_another_file_cannot_even_be_tested(folder: Folder) -> None:
    source = (folder.implementations / "buyer.py").read_text()
    folder.write_strategy("buyer", source + "\nfrom src.strategy.implementations import sma_crossover\n")
    run_id, ended = folder.run()
    assert ended == "failed"
    assert "file of another strategy" in folder.one("error", run_id)


# ── Replacing and retiring ───────────────────────────────────────────────────


def test_a_new_version_takes_over_the_position_in_the_same_symbol(folder: Folder) -> None:
    config = settings(folder)
    first = ready(folder)
    promote(config, first, "buyer")
    account(folder, AAA=10)
    second = ready(folder, label="again")
    assert promote(config, second, "buyer").run_id == second


def test_a_new_version_for_another_symbol_waits_until_the_position_is_closed(folder: Folder) -> None:
    config = settings(folder)
    first = ready(folder)
    promote(config, first, "buyer")
    other = ready(folder, buyer(symbol="BBB"))
    with pytest.raises(ReleaseError, match="cannot be read"):
        promote(config, other, "buyer")
    account(folder, AAA=10)
    with pytest.raises(ReleaseError, match="still has 10 AAA, which the new release would not look after"):
        promote(config, other, "buyer")
    assert promote(config, other, "buyer", name="buyer_bbb").form.symbols == ["BBB"]
    change_state = sqlite3.connect(folder.root / "state.sqlite")
    change_state.execute("UPDATE strategy_positions SET quantity = 0")
    change_state.commit()
    change_state.close()
    assert promote(config, other, "buyer").form.symbols == ["BBB"]


def test_retiring_needs_an_empty_account(folder: Folder) -> None:
    config = settings(folder)
    run_id = ready(folder)
    promote(config, run_id, "buyer")
    with pytest.raises(ReleaseError, match="cannot be read"):
        retire(config, "buyer", "test")
    account(folder, AAA=-3)
    with pytest.raises(ReleaseError, match="buyer still has -3 AAA"):
        retire(config, "buyer", "test")
    connection = sqlite3.connect(folder.root / "state.sqlite")
    connection.execute("DELETE FROM strategy_positions")
    connection.commit()
    connection.close()
    retire(config, "buyer", "test")
    assert ReleaseStore(folder.database).names() == []


# ── One fund of a group ──────────────────────────────────────────────────────


def one_group(folder: Folder) -> SystemConfig:
    """AAA and BBB hold the same thing."""
    folder.listings = {"AAA": {"group": "SP500"}, "BBB": {"group": "SP500"}}
    return settings(folder)


def test_a_second_fund_of_a_group_waits_until_the_other_is_retired(folder: Folder) -> None:
    config = one_group(folder)
    first = ready(folder)
    promote(config, first, "buyer")
    other = ready(folder, buyer(symbol="BBB"))
    with pytest.raises(ReleaseError) as refused:
        promote(config, other, "buyer", name="buyer_bbb")
    assert str(refused.value) == (
        "BBB holds the same as AAA, which buyer trades. An account trades only one of them. "
        "Test the strategy with AAA, or retire buyer first"
    )
    assert ReleaseStore(folder.database).names() == ["buyer"]

    account(folder)
    retire(config, "buyer", "changed the fund")
    assert promote(config, other, "buyer", name="buyer_bbb").form.symbols == ["BBB"]


def test_a_new_version_may_change_the_fund_if_nothing_is_held(folder: Folder) -> None:
    config = one_group(folder)
    first = ready(folder)
    promote(config, first, "buyer")
    other = ready(folder, buyer(symbol="BBB"))
    account(folder, AAA=10)
    with pytest.raises(ReleaseError, match="still has 10 AAA"):
        promote(config, other, "buyer")
    connection = sqlite3.connect(folder.root / "state.sqlite")
    connection.execute("DELETE FROM strategy_positions")
    connection.commit()
    connection.close()
    assert promote(config, other, "buyer").form.symbols == ["BBB"]


def test_a_universe_with_two_funds_of_a_group_is_not_promoted(folder: Folder) -> None:
    """It holds both and sells them in turn, so that everything else of the promotion passes."""
    turns = 'positions = {symbol: 0.4 for symbol in universe_data} if universe_data["AAA"].index[-1].isocalendar()[1] % 2 else {}'
    source = UNIVERSE.replace(
        '        return {"positions": {symbol: 0.4 for symbol in universe_data},',
        f'        {turns}\n        return {{"positions": positions,',
    )
    folder.write_strategy("pair", with_parameters(source))
    config = one_group(folder)
    run_id = ready(folder, StrategyRun(name="pair"))
    with pytest.raises(ReleaseError, match="AAA holds the same as BBB, and an account trades only one of them"):
        promote(config, run_id, "pair")


# ── Repeating the test ───────────────────────────────────────────────────────


def test_an_identical_repeat_frees_the_release(folder: Folder, monkeypatch: pytest.MonkeyPatch) -> None:
    config = settings(folder)
    run_id = ready(folder, buyer(weight=0.5), StrategyRun(name="pair", weight=0.5), end=date(2026, 3, 6))
    promote(config, run_id, "buyer")
    folder.bars("BBB")
    folder.write_strategy("buyer", "changed")
    monkeypatch.setattr(releases, "version", lambda _name: "99.0")
    store = ReleaseStore(folder.database)
    assert why_no_entries(store, store.get("buyer"), config) is not None

    assert recheck(config, "buyer") is None

    assert why_no_entries(store, store.get("buyer"), config) is None
    assert len(folder.rows("SELECT * FROM backtest_runs")) == 1  # a repeat is no new run


def test_a_setting_that_changes_the_trades_is_found(folder: Folder) -> None:
    run_id = ready(folder)
    promote(settings(folder), run_id, "buyer")
    config = settings(folder, risk={"entry_collar_pct": 0.1})
    difference = recheck(config, "buyer")
    assert difference == "signal of 2026-02-03: outcome was no_delta and is submitted"  # the entry did not fill
    store = ReleaseStore(folder.database)
    assert difference in str(why_no_entries(store, store.get("buyer"), config))


def test_changed_code_that_changes_the_result_is_found(folder: Folder, monkeypatch: pytest.MonkeyPatch) -> None:
    run_id = ready(folder)
    promote(settings(folder), run_id, "buyer")
    monkeypatch.setattr("src.backtest.strategy_backtest.whole_shares", lambda size: size.to_integral_value() - 1)
    assert "wanted was" in str(recheck(settings(folder), "buyer"))


def test_changed_limits_and_costs_do_not_matter_to_the_repeat(folder: Folder) -> None:
    run_id = ready(folder)
    config = settings(folder, risk={"per_strategy_max_contracts": 1}, backtest={"default_slippage_bps": 50})
    assert repeat_run(run_id, "buyer", config) is None


def test_changed_prices_cannot_be_compared(folder: Folder) -> None:
    run_id = ready(folder)
    promote(settings(folder), run_id, "buyer")
    folder.bars("AAA", first=date(2025, 11, 4))
    with pytest.raises(ReleaseError, match="stored prices of AAA have changed"):
        recheck(settings(folder), "buyer")


def test_a_run_that_does_not_exist_cannot_be_repeated(folder: Folder) -> None:
    folder.run()
    with pytest.raises(StrategyBacktestError, match="no finished run"):
        repeat_run("nothing", "buyer", settings(folder))


def test_every_kind_of_difference_is_put_in_words() -> None:
    def tables(**rows: Any) -> dict[str, list[dict[str, Any]]]:
        signal = {"number": 1, "strategy": "s", "day": "d", "reason": "a"}
        base: dict[str, list[dict[str, Any]]] = {
            "backtest_signals": [signal],
            "backtest_orders": [{"signal_number": 1, "number": 1, "refused": "too large", "quantity": 1.0}],
            "backtest_trades": [{"number": 1, "strategy": "s", "exit_day": "d", "quantity": 1.0}],
            "backtest_equity": [{"strategy": "s", "day": "d", "currency": "GBP", "equity": 100.0}],
        }
        return base | rows

    difference = strategy_runs._first_difference
    assert difference(tables(), tables(), "s") is None
    reworded = tables(backtest_signals=[{"number": 7, "strategy": "s", "day": "d", "reason": "b"}])
    reworded["backtest_orders"] = [{"signal_number": 7, "number": 1, "refused": "bigger", "quantity": 1.0 + 1e-13}]
    assert difference(tables(), reworded, "s") is None
    accepted = tables(backtest_orders=[{"signal_number": 1, "number": 1, "refused": None, "quantity": 1.0}])
    assert difference(tables(), accepted, "s") == "order of d: refused was True and is False"
    assert difference(tables(), tables(backtest_trades=[]), "s") == "it had 1 trades and has 0"
    equity = [{"strategy": "s", "day": "d", "currency": "GBP", "equity": 100.01}]
    assert difference(tables(), tables(backtest_equity=equity), "s") == (
        "daily value of d: equity was 100.0 and is 100.01"
    )
