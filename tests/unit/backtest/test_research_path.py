"""Where a strategy stands on the path from idea to live, from the steps that are saved."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import time_machine

from src.backtest import robustness
from src.backtest.promotion import promote, retire
from src.backtest.research_path import strategy_paths
from src.backtest.strategy_runs import StrategyRun
from src.core.config import StressTestConfig, StressTestScenarioConfig
from src.core.releases import ReleaseStore
from src.core.set_aside import SetAsideStore
from src.data.historical.metadata import MetadataIndex
from tests.passed_steps import pass_steps
from tests.unit.backtest.research_lab import DIP, START, Lab
from tests.unit.backtest.test_research_steps import check, search, step, walk
from tests.unit.backtest.test_strategy_runs import TODAY
from tests.unit.strategy.built import CLOSE, above, number, side, single


if TYPE_CHECKING:
    from collections.abc import Iterator

    from src.core.config import SystemConfig


STEPS = ["build", "backtest", "search", "check", "robustness", "promote", "paper", "promote_live", "drift"]


class PathLab(Lab):
    """A ``Lab`` whose stress periods can be set."""

    stress: list[StressTestScenarioConfig]

    def __init__(self, root: Path) -> None:
        self.stress = []
        super().__init__(root)

    def config(self) -> SystemConfig:
        config = super().config()
        storage = config.storage.model_copy(
            update={"live_state_db": str(self.root / "state.sqlite"), "audit_db": str(self.root / "audit.sqlite")}
        )
        return config.model_copy(update={"storage": storage, "stress_test": StressTestConfig(scenarios=self.stress)})


@pytest.fixture(autouse=True)
def _today() -> Iterator[None]:
    with time_machine.travel(TODAY, tick=True):
        yield


@pytest.fixture
def lab(tmp_path: Path) -> PathLab:
    """Prices of IBKR that rise, and marks that a few months can reach."""
    made = PathLab(tmp_path)
    made.change(lambda _day: True, lambda count: 1.004**count)
    metadata = MetadataIndex(tmp_path / "historical" / "metadata.sqlite")
    metadata.update_last_downloaded("AAA", "STK", "SMART", "USD", "1 day", datetime(2026, 3, 16, tzinfo=UTC))
    metadata.close()
    made.backtest |= {"least_confidence": 0.5, "least_unseen_trades": 1}
    for name, table in (
        ("state", "strategy_positions (strategy_name TEXT, symbol TEXT, quantity REAL)"),
        ("audit", "order_audit (strategy_name TEXT, status TEXT)"),
    ):
        with closing(sqlite3.connect(tmp_path / f"{name}.sqlite")) as connection, connection:
            connection.execute(f"CREATE TABLE {table}")
    return made


def paths(lab: Lab, *names: str, version: int | None = None) -> list[dict[str, Any]]:
    return strategy_paths(lab.config(), names or ("dip",), version, implementations=lab.implementations)


def path(lab: Lab, version: int | None = None) -> dict[str, Any]:
    [found] = paths(lab, version=version)
    assert "problem" not in found, found
    assert [item["step"] for item in found["steps"]] == STEPS
    return found


def states(found: dict[str, Any]) -> dict[str, str]:
    return {item["step"]: item["state"] for item in found["steps"]}


def part(found: dict[str, Any], name: str) -> dict[str, Any]:
    return next(item for item in found["steps"] if item["step"] == name)


def backtest(lab: Lab) -> str:
    """Backtest the newest version of ``dip`` on the days to develop."""
    stored = lab.definitions.get("dip")
    assert stored is not None
    run_id, ended = lab.run(_entry(stored), start=START, develop=True)
    assert ended == "finished"
    return run_id


def _entry(stored: Any) -> StrategyRun:
    return StrategyRun(
        name=stored.name,
        file=stored.file,
        version=stored.version,
        symbol=stored.symbol,
        parameters=dict(stored.definition),
    )


def ready(lab: Lab) -> str:
    """Backtest, walk forward and check ``dip``, and return the run of the check."""
    backtest(lab)
    walk(lab, start=START)
    done = check(lab)
    assert done.run_id is not None
    assert done.result is not None
    assert done.result["passed"], done.result["reasons"]
    return done.run_id


def test_a_new_version_is_a_draft_whose_next_step_is_the_backtest(lab: PathLab) -> None:
    found = path(lab)

    assert (found["state"], found["version"], found["versions_tested"], found["reason"]) == ("draft", 1, 0, None)
    assert states(found)["build"] == "done"
    assert states(found)["backtest"] == "next"
    assert states(found)["search"] == "open"
    assert found["next"]["action"] == "idea"
    assert found["releases"] == []
    [walk_criterion] = part(found, "search")["criteria"]
    assert (walk_criterion["text"], walk_criterion["passed"]) == ("Walk-forward", None)
    assert part(found, "check")["criteria"][0]["mark"] == "at least 1"
    assert not (lab.root / "research" / "registry.sqlite-journal").exists()


def test_with_an_idea_the_next_thing_is_the_backtest(lab: PathLab) -> None:
    lab.define(DIP | {"size": {"type": "shares", "shares": 2}}, idea="Dips are bought back.")

    assert path(lab)["next"]["action"] == "backtest"


def test_a_backtest_makes_it_tested_and_walk_forward_comes_next(lab: PathLab) -> None:
    run_id = backtest(lab)

    found = path(lab)

    assert (found["state"], found["versions_tested"]) == ("tested", 1)
    assert part(found, "backtest")["link"] == {"kind": "run", "id": run_id}
    assert [item["passed"] for item in part(found, "backtest")["criteria"]] == [True, True]
    assert found["next"]["action"] == "walk_forward"
    assert states(found)["search"] == "next"


def test_a_backtest_without_a_trade_fails_its_step(lab: PathLab) -> None:
    lab.define(single("dip", long=side(above(CLOSE, number(100_000)))))
    backtest(lab)

    found = path(lab)

    assert states(found)["backtest"] == "failed"
    assert part(found, "backtest")["criteria"][1]["value"] == "0"
    assert (found["state"], found["next"]["action"]) == ("tested", "new_version")


def test_a_passed_check_makes_it_ready_and_robustness_informs(lab: PathLab) -> None:
    run_id = ready(lab)

    found = path(lab)

    assert found["state"] == "ready"
    assert [states(found)[name] for name in ("backtest", "search", "check")] == ["done", "done", "done"]
    assert states(found)["robustness"] == "next"
    assert found["next"]["action"] == "costs"
    criteria = {item["text"]: item for item in part(found, "check")["criteria"]}
    assert criteria["Confidence score on unseen days"]["passed"]
    assert criteria["Confidence score on unseen days"]["value"].endswith("%")
    robustness = part(found, "robustness")["criteria"]
    assert not any(item["required"] for item in robustness)
    sharpe = next(item for item in robustness if item["text"].startswith("Sharpe ratio"))
    assert sharpe["passed"] is not None
    assert "on unseen days" in sharpe["value"]
    promotion = part(found, "promote")["criteria"]
    assert all(item["passed"] for item in promotion)
    assert all(item["text"][0].isupper() and "`" not in item["text"] for item in promotion)
    assert part(found, "promote")["link"] == {"kind": "run", "id": run_id}
    assert part(found, "check")["link"] == {"kind": "run", "id": run_id}
    for item in found["steps"]:
        for criterion in item["criteria"]:
            assert criterion["value"] is None or isinstance(criterion["value"], str)
            assert criterion["mark"] is None or isinstance(criterion["mark"], str)


def test_after_the_robustness_steps_it_can_be_promoted(lab: PathLab) -> None:
    ready(lab)
    for function in (robustness.costs, robustness.monte_carlo, robustness.correlation):
        step(lab, function)

    found = path(lab)

    assert states(found)["robustness"] == "done"
    assert states(found)["promote"] == "next"
    assert found["next"]["action"] == "promote"


@pytest.mark.parametrize(("required", "state", "action"), [(False, "done", "promote"), (True, "failed", "new_version")])
def test_a_stress_period_counts_only_if_it_is_required(lab: PathLab, required: bool, state: str, action: str) -> None:
    lab.stress = [
        StressTestScenarioConfig(
            name="Spring", start="20250303", end="20250502", fail_action="ABANDON" if required else "ADVISORY"
        )
    ]
    config = lab.config()
    marks = config.pipeline.stress_test_thresholds.model_copy(update={"min_trades_per_scenario": 1000})
    made = config.model_copy(update={"pipeline": config.pipeline.model_copy(update={"stress_test_thresholds": marks})})
    lab.config = lambda: made  # type: ignore[method-assign]
    ready(lab)
    for function in (robustness.costs, robustness.stress, robustness.monte_carlo, robustness.correlation):
        step(lab, function)

    found = path(lab)

    assert states(found)["robustness"] == state
    assert found["next"]["action"] == action
    stress = [item for item in part(found, "robustness")["criteria"] if item["text"] == "Required stress periods"]
    assert [(item["required"], item["passed"]) for item in stress] == ([(True, False)] if required else [])
    assert found["state"] == ("tested" if required else "ready")


def test_not_enough_trades_is_not_set_aside(lab: PathLab) -> None:
    lab.backtest["least_unseen_trades"] = 10_000
    backtest(lab)
    walk(lab, start=START)
    check(lab)

    found = path(lab)

    assert (found["state"], found["reason"]) == ("tested", None)
    assert states(found)["check"] == "failed"
    assert "next" not in states(found).values(), "nothing comes after a step that failed"
    assert found["next"]["action"] == "new_version"
    assert "longer period or more symbols" in found["next"]["text"]
    trades = part(found, "check")["criteria"][0]
    assert (trades["passed"], trades["mark"]) == (False, "at least 10000")
    assert part(found, "check")["link"]["kind"] == "step"


def test_a_failed_check_sets_the_version_aside_and_the_next_one_starts_as_a_draft(lab: PathLab) -> None:
    run_id = backtest(lab)
    pass_steps(lab.database, run_id, "dip", unseen_return=-0.02)

    found = path(lab)

    assert found["state"] == "set_aside"
    assert (found["reason"]["by"], found["reason"]["can_take_back"]) == ("check", False)
    assert "did not make money after costs: -2.00%" in found["reason"]["text"]
    assert found["next"]["action"] == "new_version"
    assert states(found)["check"] == "failed"
    assert "next" not in states(found).values()

    lab.define(DIP | {"size": {"type": "shares", "shares": 2}})
    newer = path(lab)
    assert (newer["version"], newer["state"], newer["reason"]) == (2, "draft", None)
    assert path(lab, version=1)["state"] == "set_aside"


def test_a_decision_sets_aside_until_it_is_taken_back(lab: PathLab) -> None:
    ready(lab)
    decisions = SetAsideStore(lab.database)
    decisions.add("dip", 1, "too much like trend_ko", created_by="adam")

    found = path(lab)

    assert found["state"] == "set_aside"
    assert found["reason"] == {
        "text": "too much like trend_ko",
        "at": found["reason"]["at"],
        "by": "adam",
        "can_take_back": True,
    }
    assert "Take it back" in found["next"]["text"]

    decisions.take_back("dip", 1)
    assert path(lab)["state"] == "ready"


def test_a_release_is_on_paper_and_a_retired_one_sets_aside(lab: PathLab) -> None:
    run_id = ready(lab)
    release = promote(lab.config(), run_id, "dip", name="dip_aaa")

    found = path(lab)

    assert found["state"] == "on_paper"
    [entry] = found["releases"]
    assert (entry["name"], entry["id"], entry["level"], entry["same_form"], entry["no_entries"]) == (
        "dip_aaa",
        release.release_id,
        "paper",
        True,
        None,
    )
    assert states(found)["promote"] == "done"
    assert part(found, "paper")["text"].startswith("Released for paper trading since ")
    assert found["next"]["action"] == "wait"

    retire(lab.config(), "dip_aaa", "no longer wanted")
    gone = path(lab)
    assert gone["state"] == "set_aside"
    assert (gone["reason"]["text"], gone["reason"]["by"], gone["reason"]["can_take_back"]) == (
        "no longer wanted",
        "operator",
        False,
    )
    assert gone["releases"][0]["retired_reason"] == "no longer wanted"

    lab.define(DIP | {"size": {"type": "shares", "shares": 2}})
    assert path(lab)["state"] == "draft"


def test_a_release_that_went_live(lab: PathLab) -> None:
    run_id = ready(lab)
    release = promote(lab.config(), run_id, "dip", name="dip_aaa")
    database = Path(lab.config().storage.strategy_registry_db)
    ReleaseStore(database, "live").go_live(release, [], None)

    found = path(lab)

    assert found["state"] == "live"
    assert [(entry["level"], entry["same_form"]) for entry in found["releases"]] == [("live", True), ("paper", True)]
    assert (states(found)["paper"], states(found)["promote_live"]) == ("done", "done")

    retire(lab.config(), "dip_aaa", "only live from now on")
    assert path(lab)["state"] == "live"

    ReleaseStore(database, "live").retire("dip_aaa", "stopped")
    assert path(lab)["state"] == "set_aside"


def test_a_search_with_a_flag_fails_the_search_step(lab: PathLab) -> None:
    lab.backtest["least_neighbour_share"] = 1.0
    found_search = search(lab)
    assert found_search.result is not None
    assert found_search.result["flags"]
    backtest(lab)

    found = path(lab)

    assert states(found)["search"] == "failed"
    assert found["next"]["action"] == "new_version"
    luck = part(found, "search")["criteria"][0]
    assert (luck["passed"], luck["mark"]) == (False, "no flag")
    assert luck["value"].endswith(("flag", "flags"))


def test_after_a_search_the_version_needs_walk_forward(lab: PathLab) -> None:
    found_search = search(lab)
    assert found_search.result is not None
    assert not found_search.result["flags"]
    backtest(lab)

    found = path(lab)

    assert states(found)["search"] == "next"
    assert part(found, "search")["criteria"][0]["passed"]
    assert found["next"]["action"] == "walk_forward"


def test_a_changed_setting_makes_the_steps_outdated(lab: PathLab) -> None:
    ready(lab)
    base = lab.config()
    made = base.model_copy(update={"risk": base.risk.model_copy(update={"entry_collar_pct": 0.5})})
    lab.config = lambda: made  # type: ignore[method-assign]

    found = path(lab)

    assert [states(found)[name] for name in ("backtest", "search", "check")] == ["outdated"] * 3
    assert "risk.entry_collar_pct" in part(found, "backtest")["text"]
    assert found["state"] == "draft"
    assert found["next"]["action"] == "backtest"


def test_other_costs_make_the_backtest_outdated(lab: PathLab) -> None:
    backtest(lab)
    lab.backtest["default_slippage_bps"] = 9

    found = path(lab)

    assert states(found)["backtest"] == "outdated"
    assert "slippage" in part(found, "backtest")["text"]


def test_a_strategy_that_cannot_be_read_does_not_hide_the_others(lab: PathLab) -> None:
    lab.define(DIP | {"name": "other"})
    with closing(sqlite3.connect(lab.database)) as connection, connection:
        connection.execute("UPDATE strategy_definitions SET definition = '{}' WHERE name = 'dip'")

    broken, fine = strategy_paths(lab.config(), [], None, implementations=lab.implementations)

    assert broken["strategy"] == "dip"
    assert "can no longer be read" in broken["problem"]
    assert broken["steps"] == []
    assert (fine["strategy"], fine["state"]) == ("other", "draft")


def test_a_strategy_written_as_code_says_so_and_an_unknown_one_is_refused(lab: PathLab) -> None:
    [found] = paths(lab, "buyer")
    assert "written as code" in found["problem"]

    with pytest.raises(ValueError, match="there is no strategy nobody"):
        paths(lab, "nobody")
    with pytest.raises(ValueError, match="there is no version 7 of dip"):
        paths(lab, "dip", version=7)


def test_deleted_strategies_are_left_out(lab: PathLab) -> None:
    lab.definitions.delete("dip")

    assert strategy_paths(lab.config(), [], None, implementations=lab.implementations) == []
