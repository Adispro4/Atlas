"""Search, walk-forward and the check on unseen data on a small data folder."""

from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING, Any

import numpy as np
import pytest
import time_machine

from src.backtest import research_steps, tries
from src.backtest.research_rules import confidence
from src.backtest.research_steps import StepRequest, covering_search, needs_search
from src.core.config import TransactionCostConfig
from src.strategy.ranges import Range
from tests.unit.backtest.research_lab import DIP, FIRST, RANGES, START, Lab
from tests.unit.backtest.test_strategy_runs import TODAY, StrategyRun
from tests.unit.strategy.built import CLOSE, below, ranked, side, single


if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from src.backtest.strategy_runs import RunEvent
    from src.core.research_store import ResearchStep


@pytest.fixture(autouse=True)
def _today() -> Iterator[None]:
    with time_machine.travel(TODAY, tick=True):
        yield


@pytest.fixture
def lab(tmp_path: Path) -> Lab:
    return Lab(tmp_path)


def step(
    lab: Lab, function: Callable[..., str], stop: Callable[[list[RunEvent]], bool] = lambda _: False, **values: Any
) -> ResearchStep:
    """Run a step and return it. ``lab.events`` holds what it told."""
    lab.events.clear()
    step_id = function(
        StepRequest(**{"strategy": "dip"} | values),
        lab.config(),
        implementations=lab.implementations,
        on_event=lab.events.append,
        stop_requested=lambda: stop(lab.events),
    )
    saved = lab.research.get(step_id)
    assert saved is not None
    assert lab.events[0].kind == "started"
    assert lab.events[-1].kind == saved.status, lab.events[-1].text
    assert {event.run_id for event in lab.events} == {step_id}
    return saved


def search(lab: Lab, **values: Any) -> ResearchStep:
    return step(lab, research_steps.search, **{"ranges": RANGES, "start": START} | values)


def walk(lab: Lab, **values: Any) -> ResearchStep:
    return step(lab, research_steps.walk_forward, **values)


def check(lab: Lab, **values: Any) -> ResearchStep:
    return step(lab, research_steps.check, **values)


# ── Search ───────────────────────────────────────────────────────────────


def test_a_search_saves_every_try_and_the_proposed_numbers_as_a_version(lab: Lab) -> None:
    found = search(lab, version=1, created_by="agent", batch="dips")

    assert (found.status, found.step, found.version, found.provider) == ("finished", "search", 1, "ibkr")
    assert (len(found.fingerprint), found.settings["backtest"]["least_neighbour_share"]) == (64, 0.6)
    unseen = lab.periods.unseen_from("dip")
    assert unseen is not None
    assert (found.first_day, found.start) == (START, START)
    assert found.last_day < unseen  # type: ignore[operator]
    result = found.result
    assert result is not None
    tried = lab.research.tries(found.step_id)
    assert (result["combinations"], result["left_out"], len(tried)) == (9, 0, 9)
    assert result["flags"] == []
    proposed = next(one for one in tried if one.numbers == result["proposed"]["numbers"])
    assert proposed.neighbourhood == max(one.neighbourhood for one in tried) == result["proposed"]["neighbourhood"]
    assert result["best"]["sharpe"] == max(one.sharpe for one in tried)
    assert result["version"] == 2
    saved = lab.definitions.get("dip")
    assert saved is not None
    assert (saved.version, saved.note, saved.created_by, saved.batch) == (
        2, f"Numbers from search {found.step_id}", "agent", "dips",
    )  # fmt: skip
    assert saved.definition["long"]["close_after"] == result["proposed"]["numbers"]["long.close_after"]
    assert covering_search(lab.research, saved).step_id == found.step_id  # type: ignore[union-attr]


def test_numbers_that_an_older_version_holds_are_not_saved_again(lab: Lab) -> None:
    search(lab, version=1)
    lab.define(DIP | {"size": {"type": "shares", "shares": 1}})  # version 3

    again = search(lab, version=1)

    assert again.result is not None
    assert again.result["version"] == 2
    assert len(lab.definitions.versions("dip")) == 3


def test_a_flagged_proposal_is_not_saved(lab: Lab) -> None:
    lab.backtest["least_neighbour_share"] = 1.0

    found = search(lab)

    assert found.result is not None
    assert "less than 100%" in found.result["flags"][0]
    assert found.result["version"] is None
    assert len(lab.definitions.versions("dip")) == 1


def test_the_end_of_a_range_is_said_in_words(lab: Lab) -> None:
    found = search(lab)

    assert found.result is not None
    for text in found.result["at_edge"]:
        assert "value of the range from" in text
    numbers = found.result["proposed"]["numbers"]
    edges = (numbers["long.when.right.days"] in {2, 5}) + (numbers["long.close_after"] in {1, 3})
    assert len(found.result["at_edge"]) == edges


def test_what_the_strategy_refuses_is_left_out_and_counted(lab: Lab) -> None:
    stops = Range(paths=("long.stop.percent",), values=(5, 50, 150))  # a long stop must be below 100

    found = search(lab, ranges=(stops,))

    assert found.result is not None
    assert (found.result["combinations"], found.result["left_out"]) == (2, 1)


def test_a_ranked_list_is_searched_too(lab: Lab) -> None:
    lab.bars("BBB", first=date(2025, 1, 7))  # the same pattern, shifted, so that the best one changes
    lab.write_strategy("built_ranked", "from src.strategy.rule_strategy import RankedRuleStrategy\n")
    rules = ranked(symbols=["AAA", "BBB"], hold=1, frequency="weekly")
    lab.define(rules, symbol="")
    days = Range(paths=("rank_by.days",), values=(2, 3, 5))

    found = search(lab, strategy="ranks", ranges=(days,))

    assert found.status == "finished", found.error
    assert [one.numbers["rank_by.days"] for one in lab.research.tries(found.step_id)] == [2, 3, 5]
    assert all(one.trades > 0 for one in lab.research.tries(found.step_id))


@pytest.mark.parametrize(
    ("values", "text"),
    [
        ({"strategy": "buyer"}, "written as code"),
        ({"strategy": "nobody"}, "there is no strategy nobody"),
        ({"version": 9}, "there is no version 9 of dip"),
        ({"ranges": ()}, "at least one range"),
        ({"start": None}, "from which day"),
        ({"ranges": (Range(paths=("long.close_after",), values=(0, 1, 2)),)}, "at least 1"),
        ({"ranges": (Range(paths=("long.stop.percent",), values=(120, 130, 140)),)}, "refuses all 3"),
    ],
)
def test_what_cannot_begin_is_refused_and_saves_nothing(lab: Lab, values: dict[str, Any], text: str) -> None:
    with pytest.raises(ValueError, match=text):
        search(lab, **values)

    assert lab.research.steps("dip", "buyer", "nobody") == []
    assert lab.periods.unseen_from("dip") is None


def test_the_days_that_are_kept_aside_stay_and_a_later_start_fails(lab: Lab) -> None:
    search(lab)
    unseen = lab.periods.unseen_from("dip")
    assert unseen is not None

    failed = search(lab, start=unseen)

    assert (failed.status, failed.result) == ("failed", None)
    assert "kept aside" in failed.error  # type: ignore[operator]
    assert lab.periods.unseen_from("dip") == unseen


def test_all_combinations_begin_on_the_day_that_the_longest_warmup_allows(lab: Lab) -> None:
    days = Range(paths=("long.when.right.days",), values=(2, 10, 100))

    found = search(lab, ranges=(days,), start=FIRST)  # the first bar, so nothing has its warm-up yet

    assert found.status == "finished"
    first = found.first_day
    assert first is not None
    assert first > date(2025, 5, 1)  # 100 bars after the first
    with_2 = lab.run(_dip(2), start=FIRST, end=found.last_day)[0]
    assert lab.one("first_day", with_2) < "2025-02-01"  # alone, it could have begun months before
    for one, value in zip(lab.research.tries(found.step_id), (2, 10, 100), strict=True):
        run_id = lab.run(_dip(value), start=first, end=found.last_day)[0]
        assert lab.one("first_day", run_id) == first.isoformat()
        assert lab.rows("SELECT COUNT(*) FROM backtest_trades WHERE run_id = ?", run_id) == [(one.trades,)]


def _dip(days: int) -> StrategyRun:
    definition = single("dip", long=side(below(CLOSE, {"type": "sma", "days": days}), close_after=2))
    return StrategyRun(name="dip", file="built_single", symbol="AAA", parameters=definition)


@pytest.mark.parametrize("function", [search, walk])
def test_a_stopped_step_keeps_no_results(lab: Lab, function: Callable[..., ResearchStep]) -> None:
    values: dict[str, Any] = {} if function is search else {"start": START}

    stopped = function(lab, stop=lambda events: events[-1].kind == "progress", **values)

    assert (stopped.status, stopped.result) == ("stopped", None)
    assert lab.research.tries(stopped.step_id) == lab.research.days(stopped.step_id) == []


def test_a_combination_that_fails_fails_the_whole_step(lab: Lab, monkeypatch: pytest.MonkeyPatch) -> None:
    real = tries.trade_plan

    def trade(plan: Any, *values: Any, **named: Any) -> Any:
        if plan.strategies[0].strategy.parameters["long"]["close_after"] == 3:
            msg = "made to fail"
            raise RuntimeError(msg)
        return real(plan, *values, **named)

    monkeypatch.setattr(tries, "trade_plan", trade)

    failed = search(lab)

    assert (failed.status, failed.result, lab.research.tries(failed.step_id)) == ("failed", None, [])
    assert "long.close_after = 3 failed: RuntimeError: made to fail" in failed.error  # type: ignore[operator]


# ── Which versions a search covers ───────────────────────────────────────


def test_a_version_is_covered_by_the_same_rules_with_tried_numbers(lab: Lab) -> None:
    assert not needs_search(lab.research, "dip")
    found = search(lab)

    def covered(definition: dict[str, Any], **values: Any) -> bool:
        version = lab.define(definition, **values)
        stored = lab.definitions.get(definition["name"], version)
        return covering_search(lab.research, stored) is not None  # type: ignore[arg-type]

    tried = DIP | {"long": DIP["long"] | {"close_after": 3}}
    assert needs_search(lab.research, "dip")
    assert covered(tried)
    assert not covered(DIP | {"long": DIP["long"] | {"close_after": 4}})  # not among the values
    assert not covered(DIP | {"size": {"type": "shares", "shares": 2}})  # other rules
    assert not covered(tried, schedule="weekly")
    with pytest.raises(ValueError, match="no search covers version"):
        walk(lab, version=lab.define(DIP | {"size": {"type": "shares", "shares": 2}}))

    copy = tried | {"name": "dip_copy"}
    draft_version = research_steps.DefinitionStore(lab.database)
    stored = draft_version.get("dip", 1)
    assert stored is not None
    draft_version.save(type(stored)(**vars(stored) | {"name": "dip_copy", "definition": copy, "copied_from": "dip 1"}))
    assert needs_search(lab.research, "dip_copy")
    assert covering_search(lab.research, draft_version.get("dip_copy")).step_id == found.step_id  # type: ignore[union-attr,arg-type]


# ── Walk-forward ─────────────────────────────────────────────────────────


def test_without_a_search_the_version_runs_on_each_test_window(lab: Lab) -> None:
    done = walk(lab, start=START)

    assert (done.status, done.source_step, done.first_day) == ("finished", None, START)
    result = done.result
    assert result is not None
    windows = result["windows"]
    assert [(item["numbers"], item["flags"]) for item in windows] == [({}, []), ({}, [])]
    assert windows[-1]["test_to"] == done.last_day.isoformat()  # type: ignore[union-attr]
    assert done.last_day < lab.periods.unseen_from("dip")  # type: ignore[operator]
    days = lab.research.days(done.step_id)
    for number, window in enumerate(windows, start=1):
        of_window = [day.day.isoformat() for day in days if day.window == number]
        assert (of_window[0], of_window[-1]) == (window["test_from"], window["test_to"])
        run_id = lab.run(_dip(3), start=date.fromisoformat(window["test_from"]),
                         end=date.fromisoformat(window["test_to"]))[0]  # fmt: skip
        assert lab.one("first_day", run_id) == window["test_from"]
        assert lab.rows("SELECT COUNT(*) FROM backtest_trades WHERE run_id = ?", run_id) == [(window["trades"],)]
    overall = result["overall"]
    assert overall["total_return"] == pytest.approx(np.prod([1 + day.daily_return for day in days]) - 1)
    assert overall["trades"] == sum(window["trades"] for window in windows)
    tuning = sum(window["tuning_sharpe"] for window in windows) / 2
    assert overall["efficiency"] == pytest.approx(overall["sharpe"] / tuning)


def test_after_a_search_each_window_chooses_its_own_numbers(lab: Lab) -> None:
    found = search(lab)

    done = walk(lab)

    assert (done.version, done.source_step, done.start) == (2, found.step_id, START)
    assert done.result is not None
    for window in done.result["windows"]:
        assert set(window["numbers"]) == {"long.when.right.days", "long.close_after"}


def test_a_window_without_the_prices_that_it_needs_fails_the_step(lab: Lab) -> None:
    lab.backtest["walk_forward_tuning_ratio"] = 1
    start = date(2025, 3, 3)  # early enough, so that the gap lies behind the first day
    first = walk(lab, start=start)
    assert first.result is not None
    begin = date.fromisoformat(first.result["windows"][1]["tune_from"])
    days = [day for day in _days(lab) if day < begin][
        -56:-1
    ]  # more than the warm-up may miss. The last one ends a window
    frame = lab.store.read("AAA", "STK", "1 day")
    assert frame is not None
    next((lab.root / "historical" / "STK" / "AAA").rglob("*.parquet")).unlink()
    lab.store.write(frame[[stamp.date() not in days for stamp in frame.index]], "AAA", "STK", "1 day")

    failed = walk(lab, start=start)

    assert failed.status == "failed"
    assert f"do not allow a run from {begin}" in failed.error  # type: ignore[operator]


def test_a_period_that_is_too_short_for_the_windows_fails(lab: Lab) -> None:
    lab.backtest["walk_forward_windows"] = 20

    failed = walk(lab, start=START)

    assert failed.status == "failed"
    assert "too few for 20 test windows" in failed.error  # type: ignore[operator]


def _days(lab: Lab) -> list[date]:
    frame = lab.store.read("AAA", "STK", "1 day")
    assert frame is not None
    return [stamp.date() for stamp in frame.index]


# ── What may not be read ─────────────────────────────────────────────────


def _noise(count: int) -> float:
    return 1 + 0.3 * ((count * 7919) % 13 - 6) / 6


def test_no_unseen_day_is_read_by_a_search_or_a_walk_forward(lab: Lab) -> None:
    found, walked = search(lab, version=1), walk(lab, version=1)
    unseen = lab.periods.unseen_from("dip")
    assert unseen is not None

    assert lab.change(lambda day: day >= unseen, _noise) > 20
    found_after, walked_after = search(lab, version=1), walk(lab, version=1)

    assert found_after.result == found.result
    assert lab.research.tries(found_after.step_id) == lab.research.tries(found.step_id)
    assert walked_after.result == walked.result
    assert lab.research.days(walked_after.step_id) == lab.research.days(walked.step_id)


def test_no_bar_of_a_test_window_has_a_say_in_its_numbers(lab: Lab) -> None:
    search(lab)
    before = walk(lab)
    assert before.result is not None
    last = before.result["windows"][-1]
    test_from, test_to = date.fromisoformat(last["test_from"]), date.fromisoformat(last["test_to"])

    lab.change(lambda day: test_from <= day <= test_to, _noise)
    after = walk(lab)

    assert after.result is not None
    changed = after.result["windows"][-1]
    assert (changed["numbers"], changed["flags"], changed["tuning_sharpe"]) == (
        last["numbers"], last["flags"], last["tuning_sharpe"],
    )  # fmt: skip
    assert changed["total_return"] != last["total_return"]
    assert after.result["windows"][0] == before.result["windows"][0]


# ── The check on unseen data ─────────────────────────────────────────────


def test_the_check_scores_the_test_windows_and_the_unseen_days(lab: Lab) -> None:
    search(lab)
    walked = walk(lab)

    done = check(lab)

    assert (done.status, done.source_step, done.fingerprint) == ("finished", walked.step_id, walked.fingerprint)
    unseen = lab.periods.unseen_from("dip")
    assert done.run_id is not None
    assert lab.one("status", done.run_id) == "finished"
    assert lab.one("request ->> 'unseen_from'", done.run_id) == unseen.isoformat()  # type: ignore[union-attr]
    assert lab.one("request ->> 'develop'", done.run_id) == 0
    assert (done.first_day, done.last_day) == (START, date(2026, 3, 13))
    result = done.result
    assert result is not None

    equity = lab.rows(
        "SELECT day, equity FROM backtest_equity WHERE run_id = ? AND strategy = 'dip' AND currency = 'GBP' "
        "ORDER BY day",
        done.run_id,
    )
    before = [value for day, value in equity if day < unseen.isoformat()][-1]  # type: ignore[union-attr]
    after = [value for day, value in equity if day >= unseen.isoformat()]  # type: ignore[union-attr]
    returns = [value / earlier - 1 for earlier, value in zip([before, *after], after, strict=False)]
    closed = lab.rows(
        "SELECT COUNT(*) FROM backtest_trades WHERE run_id = ? AND exit_day >= ?", done.run_id, str(unseen)
    )[0][0]
    tested = [day.daily_return for day in lab.research.days(walked.step_id)]
    assert walked.result is not None
    expected = confidence(
        tested + returns, closed + walked.result["overall"]["trades"], result["versions"],
        least_score=0.95, least_trades=30,
    )  # fmt: skip
    assert result["score"] == expected.score
    assert (result["mark"], result["trades"]) == (expected.mark, closed + walked.result["overall"]["trades"])
    assert result["versions"] == lab.research.versions_tested("dip") >= 1
    assert result["unseen_return"] == pytest.approx(after[-1] / before - 1)
    assert result["passed"] == (expected.passed and after[-1] > before)


def test_too_few_trades_are_not_enough_evidence(lab: Lab) -> None:
    lab.backtest["least_unseen_trades"] = 10_000
    walk(lab, start=START)

    result = check(lab).result

    assert result is not None
    assert not result["passed"]
    assert "not enough evidence" in result["reasons"][0]


def test_a_loss_on_the_unseen_days_does_not_pass(lab: Lab) -> None:
    lab.backtest |= {"least_unseen_trades": 1, "least_confidence": 0.5}
    walk(lab, start=START)
    unseen = lab.periods.unseen_from("dip")
    lab.change(lambda day: day >= unseen, lambda count: 0.95**count)  # type: ignore[operator]

    result = check(lab).result

    assert result is not None
    assert result["unseen_return"] < 0
    assert not result["passed"]
    assert "did not make money after costs" in result["reasons"][-1]


def test_the_check_needs_a_walk_forward_of_exactly_this_candidate(lab: Lab) -> None:
    with pytest.raises(ValueError, match="no finished walk-forward"):
        check(lab)
    search(lab, version=1)
    walk(lab, version=1)
    with pytest.raises(ValueError, match="no finished walk-forward"):
        check(lab, version=2)  # the proposed numbers have not been walked forward
    with pytest.raises(ValueError, match="IBKR's prices only"):
        check(lab, version=1, provider="norgate")

    assert lab.periods.unseen_from("dip") is not None
    assert [item.step for item in lab.research.steps("dip")] == ["walk_forward", "search"]


def test_after_a_search_the_check_needs_a_walk_forward_that_chose_the_numbers(lab: Lab) -> None:
    walk(lab, version=1, start=START)
    assert needs_search(lab.research, "dip") is False
    search(lab, version=1)

    with pytest.raises(ValueError, match="with the ranges of its search"):
        check(lab, version=1)


@pytest.mark.parametrize(
    "change", [{"default_slippage_bps": 7}, {"rebalance_fixed_cost_usd": 2.0}, {"transaction_costs": {}}]
)
def test_the_check_needs_a_walk_forward_with_the_costs_of_today(lab: Lab, change: dict[str, Any]) -> None:
    lab.backtest["transaction_costs"] = {"etf": TransactionCostConfig()}
    walk(lab, start=START)
    lab.backtest |= change

    with pytest.raises(ValueError, match="no finished walk-forward"):
        check(lab)


def test_a_check_can_be_stopped(lab: Lab) -> None:
    walk(lab, start=START)

    stopped = check(lab, stop=lambda events: events[-1].kind == "progress")

    assert (stopped.status, stopped.result) == ("stopped", None)
    assert stopped.run_id is not None
    assert lab.one("status", stopped.run_id) == "stopped"


def test_a_check_whose_backtest_fails_keeps_the_run_and_the_reason(lab: Lab) -> None:
    walk(lab, start=START)
    broken = (lab.implementations / "built_single.py").read_text()
    real = research_steps.run_backtest

    def fail(*values: Any, **named: Any) -> str:
        (lab.implementations / "built_single.py").write_text("raise RuntimeError('broken')\n")
        try:
            return real(*values, **named)
        finally:
            (lab.implementations / "built_single.py").write_text(broken)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(research_steps, "run_backtest", fail)
        failed = check(lab)

    assert (failed.status, failed.result) == ("failed", None)
    assert failed.run_id is not None
    assert lab.one("status", failed.run_id) == "failed"


# ── The estimate ─────────────────────────────────────────────────────────


def test_an_estimate_counts_and_times_but_saves_nothing(lab: Lab) -> None:
    lab.backtest["search_processes"] = None

    found = research_steps.estimate(
        StepRequest(strategy="dip", start=START, ranges=RANGES), lab.config(), implementations=lab.implementations
    )

    assert (found["combinations"], found["left_out"], found["processes"]) == (9, 0, min(9, tries.process_count(None)))
    assert found["seconds"] >= 0
    assert lab.research.steps("dip") == []
    assert lab.periods.unseen_from("dip") is None
