"""Only what has passed the real steps of research can be promoted, and only from the run of its check."""

from __future__ import annotations

from dataclasses import fields
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any

import pytest
import time_machine

from src.backtest.promotion import check_stages, promote
from src.backtest.strategy_runs import StrategyRun
from src.core import releases
from src.core.config import StressTestConfig
from src.core.releases import ReleaseError
from src.core.research_store import NewStep
from src.core.set_aside import SetAsideStore
from src.data.historical.metadata import MetadataIndex
from src.strategy.ranges import Range
from tests.unit.backtest.research_lab import DIP, START, Lab
from tests.unit.backtest.test_promotion import with_parameters
from tests.unit.backtest.test_research_steps import check, search, walk
from tests.unit.backtest.test_strategy_runs import SINGLE, TODAY, UNIVERSE


if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from src.backtest.promotion import Stage
    from src.core.research_store import ResearchStep


@pytest.fixture(autouse=True)
def _today() -> Iterator[None]:
    with time_machine.travel(TODAY, tick=True):
        yield


@pytest.fixture
def lab(tmp_path: Path) -> Lab:
    """Prices of IBKR that rise, and marks that a few months can reach."""
    made = Lab(tmp_path)
    made.change(lambda _day: True, lambda count: 1.004**count)
    metadata = MetadataIndex(tmp_path / "historical" / "metadata.sqlite")
    for symbol in ("AAA", "BBB"):
        metadata.update_last_downloaded(symbol, "STK", "SMART", "USD", "1 day", datetime(2026, 3, 16, tzinfo=UTC))
    metadata.close()
    made.backtest |= {"least_confidence": 0.5, "least_unseen_trades": 1}
    return made


def passed(step: ResearchStep) -> str:
    """The run of a check that passed."""
    assert step.result is not None
    assert step.result["passed"], step.result["reasons"]
    assert step.run_id is not None
    return step.run_id


def missing(lab: Lab, run_id: str, strategy: str = "dip") -> dict[str, str]:
    return {stage.name: stage.text for stage in check_stages(lab.config(), run_id, strategy) if not stage.passed}


def test_without_a_search_walk_forward_and_the_check_are_enough(lab: Lab) -> None:
    walk(lab, start=START)
    done = check(lab)

    release = promote(lab.config(), passed(done), "dip")

    assert release.form.fingerprint == done.fingerprint
    assert release.unseen_from == done.result["unseen_from"]  # type: ignore[index]
    stages = {stage["name"]: stage for stage in release.stages}
    assert stages["search"]["text"] == "not needed, because no ranges of numbers were tried"
    assert (stages["unseen data"]["value"], stages["unseen data"]["mark"]) == (done.result["score"], 0.5)  # type: ignore[index]


def test_what_is_set_aside_is_not_promoted_and_what_trades_is_not_set_aside(lab: Lab) -> None:
    walk(lab, start=START)
    run_id = passed(check(lab))
    decisions = SetAsideStore(lab.database)
    decisions.add("dip", 1, "too much like trend_ko")

    assert missing(lab, run_id)["set aside"].endswith(
        ": too much like trend_ko. Take it back first with `research.py define take-back dip`"
    )
    with pytest.raises(ReleaseError, match="version 1 was set aside"):
        promote(lab.config(), run_id, "dip")

    decisions.take_back("dip", 1)
    assert promote(lab.config(), run_id, "dip", name="dip_aaa").name == "dip_aaa"
    with pytest.raises(ValueError, match="released for trading as dip_aaa"):
        decisions.add("dip", 1, "no edge")


def test_a_backtest_alone_is_not_enough(lab: Lab) -> None:
    run_id, ended = lab.run(_dip(lab), start=START)
    assert ended == "finished"

    assert missing(lab, run_id) == {
        "walk-forward": "there is no finished walk-forward of exactly this form. Run "
        "`research.py step walk-forward dip`",
        "unseen data": "there is no finished check on unseen data of exactly this form. Run "
        "`research.py step check dip`",
    }
    walk(lab, start=START)
    assert set(missing(lab, run_id)) == {"unseen data"}
    done = check(lab)
    assert missing(lab, run_id) == {
        "unseen data": f"run {run_id} is not the one of the check. Promote run {done.run_id}"
    }


def test_numbers_of_a_search_pass_with_all_three_steps(lab: Lab) -> None:
    found = search(lab)
    assert found.result is not None
    version = found.result["version"]
    assert version == 2
    walk(lab)
    done = check(lab)

    release = promote(lab.config(), passed(done), "dip")

    assert dict(release.form.parameters) == dict(lab.definitions.get("dip", 2).definition)  # type: ignore[union-attr]
    assert release.combinations_tried == 9
    assert next(stage["text"] for stage in release.stages if stage["name"] == "search") == (
        f"search {found.step_id} shows no sign of luck"
    )


def test_a_search_after_the_check_asks_for_a_walk_forward_with_its_ranges(lab: Lab) -> None:
    walk(lab, start=START)
    run_id = passed(check(lab))
    search(lab)

    found = missing(lab, run_id)

    assert set(found) == {"search", "walk-forward"}
    assert "with the ranges of its search" in found["walk-forward"]
    with pytest.raises(ReleaseError, match="numbers of it were tried over ranges"):
        promote(lab.config(), run_id, "dip")


def test_flagged_numbers_are_refused_also_if_they_were_typed_in(lab: Lab) -> None:
    # Closing after one day pays, after 20 or 40 days the stop-loss is hit most of the time.
    search(lab, ranges=(Range(paths=("long.close_after",), values=(1, 20, 40)),))
    tries = {one.setting: one for one in lab.research.tries(lab.research.steps("dip")[0].step_id)}
    worst = min(tries, key=lambda setting: tries[setting].sharpe)
    lab.backtest["least_neighbour_share"] = 1.0  # any setting below the best is a flag
    typed = DIP | {"long": DIP["long"] | {"close_after": (1, 20, 40)[worst[0]]}}
    version = lab.define(typed)
    walk(lab, version=version)
    run_id = check(lab, version=version).run_id
    assert run_id is not None

    assert "its numbers look like luck in search" in missing(lab, run_id)["search"]
    with pytest.raises(ReleaseError, match="look like luck"):
        promote(lab.config(), run_id, "dip")


@pytest.mark.parametrize("change", [{"default_slippage_bps": 9}, {"rebalance_fixed_cost_usd": 1.0}])
def test_steps_with_other_costs_do_not_count(lab: Lab, change: dict[str, Any]) -> None:
    walk(lab, start=START)
    run_id = passed(check(lab))
    lab.backtest |= change

    assert missing(lab, run_id) == {
        "costs": "the walk-forward and the check on unseen data ran with other costs than those of today. "
        "Run the steps again"
    }


def test_a_stricter_mark_counts_for_what_is_not_promoted_yet(lab: Lab) -> None:
    walk(lab, start=START)
    run_id = passed(check(lab))
    lab.backtest["least_unseen_trades"] = 1000

    assert "did not pass: There is not enough evidence" in missing(lab, run_id)["unseen data"]


def test_a_search_with_older_code_does_not_count(lab: Lab, monkeypatch: pytest.MonkeyPatch) -> None:
    search(lab)
    monkeypatch.setattr(releases, "version", lambda _name: "99.0")
    walk(lab)
    run_id = check(lab).run_id
    assert run_id is not None

    assert set(missing(lab, run_id)) == {"search"}
    assert "has changed since search" in missing(lab, run_id)["search"]


def test_a_failed_check_is_no_way_in(lab: Lab) -> None:
    walk(lab, start=START)
    unseen = lab.periods.unseen_from("dip")
    assert unseen is not None
    lab.change(lambda day: day >= unseen, lambda count: 0.95**count)
    run_id = check(lab).run_id
    assert run_id is not None

    with pytest.raises(ReleaseError, match="did not make money after costs"):
        promote(lab.config(), run_id, "dip")


# ── Stress periods that the config requires ─────────────────────────────


REQUIRED = {"name": "Crash", "start": "2025-09-01", "end": "2025-10-31", "fail_action": "ABANDON"}
SURVIVED = {
    "name": "Crash",
    "start": "2025-09-01",
    "end": "2025-10-31",
    "required": True,
    "state": "tested",
    "text": "",
    "max_drawdown": -0.3,
    "lowest_equity": 0.8,
    "trades": 4,
}


def stress_stage(lab: Lab, run_id: str, scenario: dict[str, Any]) -> list[Stage]:
    config = lab.config()
    config = config.model_copy(update={"stress_test": StressTestConfig.model_validate({"scenarios": [scenario]})})
    return [stage for stage in check_stages(config, run_id, "dip") if stage.name == "stress periods"]


def test_stress_periods_only_count_if_one_is_required(lab: Lab) -> None:
    walk(lab, start=START)
    run_id = passed(check(lab))

    assert stress_stage(lab, run_id, REQUIRED | {"fail_action": "ADVISORY"}) == []
    [stage] = stress_stage(lab, run_id, REQUIRED)
    assert not stage.passed
    assert stage.text == "Crash is required and was not tested. Run `research.py step stress dip`."


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({}, None),
        ({"max_drawdown": -0.8, "lowest_equity": 0.3, "trades": 1}, None),
        ({"max_drawdown": -0.81}, "it fell by 81%, and at most 80% is allowed"),
        ({"lowest_equity": 0.29}, "its capital was down to 29%, and at least 30% must remain"),
        ({"trades": 0}, "it closed 0 trades, and at least 1 are needed"),
        ({"state": "no_prices", "text": "prices begin later"}, "could not be tested: prices begin later"),
        ({"end": "2025-09-30"}, "was not tested"),
    ],
)
def test_a_required_stress_period_must_be_survived(lab: Lab, change: dict[str, Any], problem: str | None) -> None:
    walk(lab, start=START)
    done = check(lab)
    run_id = passed(done)
    names = (field.name for field in fields(NewStep))
    values = {name: getattr(done, name) for name in names} | {"step": "stress"}
    step_id = lab.research.begin(NewStep(**values))
    lab.research.finish(step_id, result={"periods": [SURVIVED | change]}, first_day=START, last_day=START)

    [stage] = stress_stage(lab, run_id, REQUIRED)
    assert stage.passed == (problem is None)
    assert (problem or "every required period was survived") in stage.text

    lab.backtest["default_slippage_bps"] = 9
    [stage] = stress_stage(lab, run_id, REQUIRED)
    assert "was not tested" in stage.text


# ── A strategy written as code ───────────────────────────────────────────


def test_a_strategy_written_as_code_takes_the_same_steps(lab: Lab) -> None:
    lab.write_strategy("buyer", with_parameters(SINGLE))
    with pytest.raises(ValueError, match="written as code. Say with --run"):
        walk(lab, strategy="buyer", start=START)
    developed, _ = lab.run(StrategyRun(name="buyer", symbol="AAA", parameters={"unused": 4}), start=START, develop=True)

    walked = walk(lab, strategy="buyer", run=developed)
    done = check(lab, strategy="buyer", run=developed)

    assert (walked.version, walked.start, walked.fingerprint) == (None, START, done.fingerprint)
    assert dict(done.parameters) == {"unused": 4}
    stages = missing(lab, done.run_id or "", "buyer")
    assert set(stages) <= {"unseen data"}  # it is no good strategy
    assert not any(text.startswith("there is no") for text in stages.values())
    with pytest.raises(ValueError, match="Only a strategy built from components can be searched"):
        search(lab, strategy="buyer", run=developed)
    with pytest.raises(ValueError, match="no finished backtest nothing of buyer"):
        walk(lab, strategy="buyer", run="nothing")


def test_the_turnover_of_a_universe_strategy_is_limited(lab: Lab) -> None:
    lab.bars("AAA", first=date(2025, 1, 2))
    lab.bars("BBB", first=date(2025, 1, 2))
    lab.backtest["most_yearly_turnover"] = 2
    # It changes from one symbol to the other every week.
    source = with_parameters(UNIVERSE).replace(
        "{symbol: 0.4 for symbol in universe_data}",
        "{('AAA', 'BBB')[universe_data['AAA'].index[-1].isocalendar()[1] % 2]: 0.8}",
    )
    lab.write_strategy("pair", source)
    developed, ended = lab.run(StrategyRun(name="pair"), start=START, develop=True)
    assert ended == "finished"
    walk(lab, strategy="pair", run=developed)

    done = check(lab, strategy="pair", run=developed)

    assert done.result is not None
    # 8% of the capital of about 125,000 dollars, 100 shares of about 100, changes hands in 27 of the 36 weeks.
    assert done.result["turnover"] == pytest.approx(0.08 * 27 / (256 / 365.25), rel=0.1)
    assert any("at most 2 times are allowed" in reason for reason in done.result["reasons"])


def _dip(lab: Lab) -> StrategyRun:
    stored = lab.definitions.get("dip")
    assert stored is not None
    return StrategyRun(
        name="dip",
        file=stored.file,
        version=stored.version,
        symbol=stored.symbol,
        parameters=dict(stored.definition),
    )
