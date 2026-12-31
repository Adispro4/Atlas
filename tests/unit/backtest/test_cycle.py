"""The full cycle: the same results as the single commands, and going on where it stopped."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import date
from typing import TYPE_CHECKING, Any

import pytest
import time_machine

from src.backtest import cycle, research_steps, robustness
from src.backtest.cycle import done_backtest, done_check, done_robustness, done_search, done_walk_forward
from src.backtest.step_base import StepRequest, candidate_of
from src.backtest.strategy_runs import StrategyBacktestRequest, StrategyRun, run_backtest
from src.core.config import StressTestConfig, StressTestScenarioConfig
from src.strategy.ranges import Range
from tests.unit.backtest.research_lab import START, Lab
from tests.unit.backtest.test_strategy_runs import TODAY
from tests.unit.strategy.built import CLOSE, above, number, side, single


if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from src.backtest.step_base import Candidate
    from src.backtest.strategy_runs import RunEvent
    from src.core.config import SystemConfig


RANGES = (Range(paths=("long.close_after",), values=(1, 2, 3)),)
ALL = ["search", "walk_forward", "check", "costs", "stress", "monte_carlo", "correlation"]


class CycleLab(Lab):
    """A ``Lab`` with low marks, so that the check passes, and one stress period."""

    required: str = "ADVISORY"

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.backtest |= {"least_unseen_trades": 1, "least_confidence": 0.5}

    def config(self) -> SystemConfig:
        period = StressTestScenarioConfig(
            name="Spring",
            start="20250303",
            end="20250502",
            fail_action=self.required,  # type: ignore[arg-type]
        )
        return super().config().model_copy(update={"stress_test": StressTestConfig(scenarios=[period])})


@pytest.fixture(autouse=True)
def _today() -> Iterator[None]:
    with time_machine.travel(TODAY, tick=True):
        yield


@pytest.fixture
def lab(tmp_path: Path) -> CycleLab:
    return CycleLab(tmp_path)


def run_cycle(
    lab: Lab,
    stop: Callable[[list[RunEvent]], bool] = lambda _: False,
    until: str | None = None,
    one_step: bool = False,
    **values: Any,
) -> RunEvent:
    """Run a cycle and return how it ended."""
    lab.events.clear()
    cycle.cycle(
        StepRequest(**{"strategy": "dip", "start": START} | values),
        lab.config(),
        implementations=lab.implementations,
        on_event=lab.events.append,
        stop_requested=lambda: stop(lab.events),
        until=until,
        one_step=one_step,
    )
    assert lab.events[0].kind == "started"
    assert [event.kind for event in lab.events].count("started") == 1
    assert lab.events[-1].kind in {"finished", "failed", "stopped"}
    shares = [event.share for event in lab.events if event.kind == "progress"]
    assert shares == sorted(shares)  # type: ignore[type-var]
    return lab.events[-1]


def steps(lab: Lab) -> list[tuple[str, str]]:
    """Kind and ID of the saved steps, the oldest first."""
    return [(item.step, item.step_id) for item in reversed(lab.research.steps("dip"))]


def kinds(lab: Lab) -> list[str]:
    return [kind for kind, _ in steps(lab)]


def runs(lab: Lab) -> int:
    if not lab.rows("SELECT 1 FROM sqlite_master WHERE name = 'backtest_runs'"):
        return 0
    return lab.rows("SELECT COUNT(*) FROM backtest_runs")[0][0]


@pytest.fixture(scope="module")
def whole(tmp_path_factory: pytest.TempPathFactory) -> Iterator[CycleLab]:
    """A lab in which one cycle ran to its end. Tests must not change it."""
    with time_machine.travel(TODAY, tick=True):
        made = CycleLab(tmp_path_factory.mktemp("whole"))
        ended = run_cycle(made, ranges=RANGES)
        assert (ended.kind, ended.text) == ("finished", "the cycle ran up to the correlation.")
        yield made


def test_a_cycle_runs_every_step_once_on_the_proposed_version(whole: CycleLab) -> None:
    assert kinds(whole) == ALL
    saved = {item.step: item for item in whole.research.steps("dip")}
    assert saved["search"].result["version"] == 2  # type: ignore[index]
    assert {item.version for name, item in saved.items() if name != "search"} == {2}
    check = saved["check"]
    assert {saved[name].result["source_run"] for name in ALL[3:]} == {check.run_id}  # type: ignore[index]
    assert runs(whole) == 2  # to develop, and the check
    assert [event.share for event in whole.events if event.kind == "progress"][-1] == 1.0


def test_a_second_cycle_finds_every_step_done(whole: CycleLab) -> None:
    before = steps(whole), runs(whole)

    for values in ({"ranges": RANGES}, {"ranges": RANGES, "start": None}, {"ranges": RANGES, "version": 1}):
        ended = run_cycle(whole, **values)

        assert ended.kind == "finished"
        assert (steps(whole), runs(whole)) == before
        done = [event.text for event in whole.events if "was done already" in event.text]
        assert [text.rsplit(" ", 1)[1] for text in done if "backtest" not in text] == [one for _, one in before[0]]
        assert len(done) == len(ALL) + 1


def test_the_single_commands_one_by_one_give_the_same(whole: CycleLab, lab: CycleLab) -> None:
    def single_step(function: Callable[..., str], **values: Any) -> None:
        function(
            StepRequest(**{"strategy": "dip"} | values),
            lab.config(),
            implementations=lab.implementations,
            on_event=lab.events.append,
            stop_requested=lambda: False,
        )

    single_step(research_steps.search, ranges=RANGES, start=START)
    stored = lab.definitions.get("dip")
    assert stored is not None
    run_backtest(
        StrategyBacktestRequest(
            strategies=[
                StrategyRun(
                    name="dip",
                    file=stored.file,
                    version=stored.version,
                    symbol="AAA",
                    parameters=dict(stored.definition),
                )
            ],
            start=START,
            develop=True,
        ),
        lab.config(),
        implementations=lab.implementations,
        on_event=lab.events.append,
        stop_requested=lambda: False,
    )
    single_step(research_steps.walk_forward)
    single_step(research_steps.check)
    for function in (robustness.costs, robustness.stress, robustness.monte_carlo, robustness.correlation):
        single_step(function)

    def outcome(of: Lab) -> list[tuple[Any, ...]]:
        return [
            (
                item.step,
                item.status,
                item.version,
                item.fingerprint,
                item.parameters,
                item.provider,
                item.first_day,
                item.last_day,
                {key: value for key, value in (item.result or {}).items() if key != "source_run"},
            )  # fmt: skip
            for item in reversed(of.research.steps("dip"))
        ]

    assert outcome(lab) == outcome(whole)
    assert runs(lab) == runs(whole)
    assert lab.research.tries(steps(lab)[0][1]) == whole.research.tries(steps(whole)[0][1])


def test_one_step_at_a_time_and_until(lab: CycleLab) -> None:
    ended = run_cycle(lab, one_step=True, ranges=RANGES)
    assert (ended.kind, ended.text) == ("finished", "the cycle ran up to the search.")
    assert (kinds(lab), runs(lab)) == (["search"], 0)

    ended = run_cycle(lab, one_step=True, ranges=RANGES)
    assert ended.text == "the cycle ran up to the backtest."
    assert (kinds(lab), runs(lab)) == (["search"], 1)

    ended = run_cycle(lab, until="walk_forward", ranges=RANGES)
    assert ended.text == "the cycle ran up to the walk-forward."
    assert (kinds(lab), runs(lab)) == (["search", "walk_forward"], 1)


def test_a_stop_keeps_what_is_finished_and_the_next_cycle_goes_on(lab: CycleLab) -> None:
    def after_the_backtest(events: list[RunEvent]) -> bool:
        return any(event.text.startswith("the backtest is done") for event in events)

    ended = run_cycle(lab, stop=after_the_backtest)
    assert (ended.kind, ended.text) == ("stopped", "the cycle was stopped")
    assert (kinds(lab), runs(lab)) == ([], 1)

    ended = run_cycle(lab, stop=lambda events: events[-1].text.startswith("the walk-forward:"))
    assert (ended.kind, ended.text) == ("stopped", "the walk-forward was stopped")
    assert [item.status for item in lab.research.steps("dip")] == ["stopped"]

    ended = run_cycle(lab, until="check")
    assert ended.kind == "finished"
    assert [(item.step, item.status) for item in lab.research.steps("dip")][:2] == [
        ("check", "finished"),
        ("walk_forward", "finished"),
    ]
    assert runs(lab) == 2


def test_it_ends_at_a_flag(lab: CycleLab) -> None:
    lab.backtest["least_neighbour_share"] = 1.0

    ended = run_cycle(lab, ranges=RANGES)

    assert ended.kind == "finished"
    assert "look like luck" in ended.text
    assert (kinds(lab), runs(lab)) == (["search"], 0)


def test_it_ends_at_a_backtest_without_trades(lab: CycleLab) -> None:
    lab.define(single("dip", long=side(above(CLOSE, number(100_000)))))

    ended = run_cycle(lab)

    assert ended.kind == "finished"
    assert "closed no trade" in ended.text
    assert (kinds(lab), runs(lab)) == ([], 1)


def test_it_ends_at_a_check_that_does_not_pass(lab: CycleLab) -> None:
    lab.backtest["least_unseen_trades"] = 10_000

    ended = run_cycle(lab)

    assert ended.kind == "finished"
    assert "did not pass: There is not enough evidence" in ended.text
    assert kinds(lab) == ["walk_forward", "check"]


def test_a_required_stress_period_that_was_not_survived_is_said_at_the_end(lab: CycleLab) -> None:
    lab.required = "ABANDON"
    config = lab.config()
    marks = config.pipeline.stress_test_thresholds.model_copy(update={"min_trades_per_scenario": 1000})
    pipeline = config.pipeline.model_copy(update={"stress_test_thresholds": marks})
    lab.config = lambda: config.model_copy(update={"pipeline": pipeline})  # type: ignore[method-assign]

    ended = run_cycle(lab)

    assert ended.kind == "finished"
    assert "A required stress period was not survived: Spring: it closed" in ended.text
    assert kinds(lab)[-1] == "correlation"


def test_a_step_that_fails_fails_the_cycle(lab: CycleLab) -> None:
    lab.backtest["walk_forward_windows"] = 20

    ended = run_cycle(lab)

    assert ended.kind == "failed"
    assert ended.text.startswith("the walk-forward failed: ")


def test_what_cannot_begin(lab: CycleLab) -> None:
    with pytest.raises(ValueError, match="there is no strategy nobody"):
        run_cycle(lab, strategy="nobody")
    with pytest.raises(ValueError, match="a search needs ranges"):
        run_cycle(lab, until="search")
    assert run_cycle(lab, start=None).text == "say from which day: dip version 1 has not been tested to develop it yet"


# ── Why an older step does not count ─────────────────────────────────────


def candidate(lab: Lab, config: SystemConfig | None = None, **values: Any) -> Candidate:
    return candidate_of(config or lab.config(), StepRequest(strategy="dip", **values), lab.implementations)


def answers(lab: Lab, config: SystemConfig, of: Candidate) -> list[bool]:
    """Whether search, backtest, walk-forward, check and the costs are done."""
    saved = {item.step: item for item in lab.research.steps("dip")}
    check = saved["check"]
    walk = saved["walk_forward"]
    return [
        done_search(lab.research, config, of, RANGES, START) is not None,
        done_backtest(config, of, START) is not None,
        done_walk_forward(lab.research, config, of, START) is not None,
        done_check(lab.research, config, of, walk.step_id) is not None,
        done_robustness(lab.research, config, of, "costs", check.run_id or "") is not None,
    ]


def version_of(lab: Lab) -> int:
    return next(item.version for item in lab.research.steps("dip") if item.step == "check")  # type: ignore[return-value]


def test_a_step_counts_for_its_own_form_costs_and_source(whole: CycleLab) -> None:
    config = whole.config()
    of = candidate(whole, version=version_of(whole))
    assert answers(whole, config, of) == [True] * 5

    slower = config.model_copy(update={"backtest": config.backtest.model_copy(update={"default_slippage_bps": 7})})
    assert answers(whole, slower, of) == [False] * 5

    execution = config.execution.model_copy(update={"min_fresh_data_pct": 50.0})
    risk = config.risk.model_copy(update={"entry_collar_pct": 3.0})
    changed = config.model_copy(update={"execution": execution, "risk": risk})
    other = candidate(whole, changed, version=version_of(whole))
    assert other.form.fingerprint != of.form.fingerprint
    assert answers(whole, changed, other) == [False] * 5

    stored = {item.step: item for item in whole.research.steps("dip")}
    assert (
        done_search(whole.research, config, of, (Range(paths=("long.close_after",), values=(1, 2, 4)),), START) is None
    )
    assert done_search(whole.research, config, of, RANGES, date(2025, 8, 1)) is None
    assert done_backtest(config, of, date(2025, 8, 1)) is None
    assert done_walk_forward(whole.research, config, of, date(2025, 8, 1)) is None
    assert done_check(whole.research, config, of, "another walk-forward") is None
    assert done_robustness(whole.research, config, of, "costs", "another run") is None
    assert done_robustness(whole.research, config, of, "stress", stored["check"].run_id or "") is not None
    period = StressTestScenarioConfig(name="Summer", start="20250602", end="20250801")
    periods = config.model_copy(update={"stress_test": StressTestConfig(scenarios=[period])})
    assert done_robustness(whole.research, periods, of, "stress", stored["check"].run_id or "") is None


def test_steps_on_the_prices_of_another_provider_do_not_count(lab: CycleLab) -> None:
    assert run_cycle(lab, ranges=RANGES).kind == "finished"
    config = lab.config()
    of = candidate(lab, version=version_of(lab))

    with closing(sqlite3.connect(lab.database)) as connection, connection:
        connection.execute("UPDATE research_steps SET provider = 'norgate'")
        connection.execute("UPDATE backtest_runs SET request = json_set(request, '$.provider', 'norgate')")

    assert answers(lab, config, of) == [False] * 5


def test_a_walk_forward_from_before_the_search_does_not_count(lab: CycleLab) -> None:
    assert run_cycle(lab, until="walk_forward").kind == "finished"
    assert done_walk_forward(lab.research, lab.config(), candidate(lab), START) is not None

    assert run_cycle(lab, until="search", ranges=RANGES).kind == "finished"

    assert done_walk_forward(lab.research, lab.config(), candidate(lab, version=1), START) is None
