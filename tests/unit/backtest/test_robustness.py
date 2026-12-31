"""Doubled costs, stress periods, Monte Carlo and correlation on a small data folder."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any

import pytest
import time_machine

from src.backtest import research_steps, robustness
from src.backtest.robustness import compare_returns, doubled_costs
from src.backtest.step_base import StepRequest
from src.backtest.strategy_runs import StrategyBacktestRequest, run_backtest
from src.core.config import StressTestConfig, StressTestScenarioConfig, TransactionCostConfig
from src.core.markets import LONDON
from src.core.releases import Release, ReleaseStore, TestedForm
from tests.unit.backtest.research_lab import DIP, START, Lab
from tests.unit.backtest.test_strategy_runs import TODAY, StrategyRun
from tests.unit.strategy.built import CLOSE, above, number


if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from src.core.config import SystemConfig
    from src.core.research_store import ResearchStep


FIXED = DIP | {"size": {"type": "shares", "shares": 10}}
PERIODS = {
    "Before the prices": ("20240102", "20240301", "ADVISORY"),
    "No warm-up": ("20250102", "20250131", "ADVISORY"),
    "Spring": ("20250303", "20250502", "ABANDON"),
    "Unseen": ("20260202", "20260227", "ADVISORY"),
}


class StressLab(Lab):
    """A ``Lab`` with stress periods."""

    periods: dict[str, tuple[str, str, str]] = PERIODS

    def config(self) -> SystemConfig:
        scenarios = [
            StressTestScenarioConfig(name=name, start=start, end=end, fail_action=action)  # type: ignore[arg-type]
            for name, (start, end, action) in self.periods.items()
        ]
        return super().config().model_copy(update={"stress_test": StressTestConfig(scenarios=scenarios)})


@pytest.fixture(autouse=True)
def _today() -> Iterator[None]:
    with time_machine.travel(TODAY, tick=True):
        yield


def make_lab(root: Path) -> StressLab:
    lab = StressLab(root)
    lab.backtest["default_slippage_bps"] = 0
    lab.define(FIXED)  # version 2: always 10 shares, so that what an order costs is known
    return lab


@pytest.fixture
def lab(tmp_path: Path) -> StressLab:
    return make_lab(tmp_path)


def develop(lab: Lab, definition: dict[str, Any] = FIXED, **values: Any) -> str:
    """A backtest to develop, as the dashboard asks for one."""
    name = definition["name"]
    run = StrategyRun(name=name, file="built_single", symbol="AAA", parameters=definition)
    lab.events.clear()
    run_id = run_backtest(
        StrategyBacktestRequest(strategies=[run], **{"develop": True, "start": START} | values),
        lab.config(),
        implementations=lab.implementations,
        on_event=lab.events.append,
        stop_requested=lambda: False,
    )
    assert lab.events[-1].kind == "finished", lab.events[-1].text
    return run_id


def step(lab: Lab, function: Callable[..., str], **values: Any) -> ResearchStep:
    lab.events.clear()
    step_id = function(
        StepRequest(**{"strategy": "dip"} | values),
        lab.config(),
        implementations=lab.implementations,
        on_event=lab.events.append,
        stop_requested=lambda: False,
    )
    saved = lab.research.get(step_id)
    assert saved is not None
    assert lab.events[-1].kind == saved.status, lab.events[-1].text
    return saved


def checked(lab: Lab, name: str = "dip") -> ResearchStep:
    step(lab, research_steps.walk_forward, strategy=name, start=START)
    done = step(lab, research_steps.check, strategy=name)
    assert done.status == "finished", done.error
    return done


def sql(lab: Lab, text: str, *values: object) -> None:
    with closing(sqlite3.connect(lab.database)) as connection, connection:
        connection.execute(text, values)


def runs(lab: Lab) -> int:
    return lab.rows("SELECT COUNT(*) FROM backtest_runs")[0][0]


# ── Which run a step begins at ───────────────────────────────────────────


@pytest.mark.parametrize(
    "function", [robustness.costs, robustness.stress, robustness.monte_carlo, robustness.correlation]
)
def test_without_a_run_of_this_form_nothing_is_saved(lab: StressLab, function: Callable[..., str]) -> None:
    develop(lab, DIP)  # version 1 has another form

    with pytest.raises(ValueError, match="no finished backtest of dip version 2"):
        step(lab, function)

    assert lab.research.steps("dip") == []


def test_a_run_of_another_form_is_refused(lab: StressLab) -> None:
    other = develop(lab, DIP)

    with pytest.raises(ValueError, match="did not test version 2 of dip"):
        step(lab, robustness.costs, version=2, run=other)
    first = develop(lab)
    lab.write_strategy("built_single", "from src.strategy.rule_strategy import RuleStrategy  # changed\n")
    with pytest.raises(ValueError, match="did not test dip as it and Atlas are now"):
        step(lab, robustness.costs, run=first)


def test_it_begins_at_the_run_asked_for_else_the_check_else_the_newest(lab: StressLab) -> None:
    first = develop(lab)
    second = develop(lab, start=date(2025, 8, 1))

    newest = step(lab, robustness.costs)
    assert f"run {second} of a backtest" in lab.events[1].text
    asked = step(lab, robustness.costs, run=first)

    assert newest.result is not None
    assert asked.result is not None
    assert (newest.result["source_run"], asked.result["source_run"]) == (second, first)
    assert (newest.first_day, asked.first_day) == (date(2025, 8, 1), START)
    assert (newest.provider, newest.source_step, newest.run_id) == ("ibkr", None, None)

    check = checked(lab)
    of_check = step(lab, robustness.costs)

    assert of_check.result is not None
    assert (of_check.result["source_run"], of_check.source_step) == (check.run_id, check.step_id)
    assert of_check.last_day == check.last_day


# ── Doubled costs ────────────────────────────────────────────────────────


def test_every_cost_is_doubled_and_the_default_of_us_shares_too(lab: StressLab) -> None:
    lab.backtest |= {
        "rebalance_fixed_cost_usd": 3.0,
        "default_slippage_bps": 2,
        "transaction_costs": {"futures": TransactionCostConfig(rate=0.85, minimum=1.0, maximum_pct=80)},
    }

    doubled = doubled_costs(lab.config()).backtest

    assert (doubled.default_slippage_bps, doubled.rebalance_fixed_cost_usd) == (4, 6.0)
    equities, futures = doubled.transaction_costs["equities"], doubled.transaction_costs["futures"]
    assert (equities.rate, equities.minimum, equities.maximum_pct) == (0.01, 2.0, 1.0)
    assert (futures.rate, futures.maximum_pct) == (1.7, 100.0)
    london = doubled.london_costs["GBP"]
    assert (london.rate, london.minimum, london.maximum_pct) == (10.0, 6.0, 0.0)


def test_doubled_costs_take_one_more_minimum_commission_from_each_order(lab: StressLab) -> None:
    run_id = develop(lab)
    before = runs(lab)

    done = step(lab, robustness.costs)

    assert done.result is not None
    usual, doubled = done.result["usual"], done.result["doubled"]
    assert runs(lab) == before  # no run is saved, so none can be promoted
    trades = lab.rows("SELECT commission FROM backtest_trades WHERE run_id = ?", run_id)
    assert {value for (value,) in trades} == {2.0}  # 1 USD to buy and 1 USD to sell
    [(orders,)] = lab.rows("SELECT COUNT(*) FROM backtest_orders WHERE run_id = ? AND filled_quantity > 0", run_id)
    assert usual["trades"] == doubled["trades"] == len(trades)
    # 1 USD more for each order, at about 1.2545 USD to the pound, of 100,000
    assert usual["total_return"] - doubled["total_return"] == pytest.approx(orders / 1.2545 / 100_000, rel=0.02)
    [(metrics,)] = lab.rows("SELECT metrics ->> '$.GBP.total_return' FROM backtest_strategies WHERE run_id = ?", run_id)
    assert usual["total_return"] == pytest.approx(metrics)


def test_a_source_run_without_its_prices_fails(lab: StressLab) -> None:
    develop(lab)
    lab.bars("AAA", first=date(2025, 6, 27))  # too few before the first day now

    failed = step(lab, robustness.costs)

    assert failed.status == "failed"
    assert "too few daily bars before 2025-07-01" in failed.error  # type: ignore[operator]


# ── Stress periods ───────────────────────────────────────────────────────


@pytest.mark.parametrize(("last", "state"), [(date(2025, 5, 2), "tested"), (date(2025, 5, 1), "no_prices")])
def test_a_symbol_of_another_market_needs_its_own_sessions_only(lab: StressLab, last: date, state: str) -> None:
    """London was closed on Monday 5 May 2025, so its last bar for a period up to then is that of Friday."""
    lab.periods = {"Spring": ("20250303", "20250505", "ADVISORY")}
    lab.listings["LDN"] = {"primary_exchange": "LSEETF", "currency": "USD", "market": "LONDON"}
    lab.bars("LDN", first=date(2025, 1, 2), last=last, market=LONDON)
    either = {"type": "any", "conditions": [FIXED["long"]["when"], above(CLOSE | {"symbol": "LDN"}, number(500))]}
    definition = FIXED | {"long": FIXED["long"] | {"when": either}}
    lab.define(definition)
    develop(lab, definition)

    done = step(lab, robustness.stress)

    assert done.result is not None
    [spring] = done.result["periods"]
    assert spring["state"] == state, spring


def test_each_period_is_tested_in_full_or_says_why_not(lab: StressLab) -> None:
    develop(lab)

    done = step(lab, robustness.stress)

    assert done.result is not None
    periods = {one["name"]: one for one in done.result["periods"]}
    assert [one["state"] for one in periods.values()] == ["no_prices", "no_prices", "tested", "kept_aside"]
    assert "AAA has daily bars from 2025-01-02" in periods["Before the prices"]["text"]
    assert "too few daily bars before 2025-01-02" in periods["No warm-up"]["text"]
    assert "kept aside" in periods["Unseen"]["text"]
    assert "total_return" not in periods["No warm-up"]
    spring = periods["Spring"]
    assert (spring["start"], spring["end"], spring["required"], spring["text"]) == ("20250303", "20250502", True, "")
    run_id = develop(lab, start=date(2025, 3, 3), end=date(2025, 5, 2))
    [(metrics,)] = lab.rows("SELECT metrics ->> '$.GBP.total_return' FROM backtest_strategies WHERE run_id = ?", run_id)
    assert spring["total_return"] == pytest.approx(metrics)
    curve = [value for (value,) in lab.rows(
        "SELECT equity FROM backtest_equity WHERE run_id = ? AND strategy = 'dip' AND currency = 'GBP'", run_id
    )]  # fmt: skip
    assert spring["lowest_equity"] == pytest.approx(min(1.0, min(curve) / 100_000))
    held = lab.rows(
        "SELECT value FROM backtest_holding WHERE run_id = ? AND strategy = 'dip' AND currency = 'GBP' "
        "ORDER BY day DESC LIMIT 1",
        run_id,
    )[0][0]
    assert spring["holding_return"] == pytest.approx(held / 100_000 - 1)
    assert done.result["passed"]
    assert done.result["reasons"] == []


def test_a_required_period_without_prices_is_not_passed(lab: StressLab) -> None:
    develop(lab)
    lab.periods = {"Long ago": ("20240102", "20240301", "ABANDON")}

    done = step(lab, robustness.stress)

    assert done.result is not None
    assert not done.result["passed"]
    assert "could not be tested" in done.result["reasons"][0]


def test_after_the_check_the_unseen_days_are_tested_too(lab: StressLab) -> None:
    develop(lab)
    checked(lab)
    lab.periods = {"Unseen": PERIODS["Unseen"]}

    done = step(lab, robustness.stress)

    assert done.result is not None
    assert [one["state"] for one in done.result["periods"]] == ["tested"]


def test_a_stress_test_needs_periods(lab: StressLab) -> None:
    lab.periods = {}

    with pytest.raises(ValueError, match="no stress periods"):
        step(lab, robustness.stress)


# ── Monte Carlo ──────────────────────────────────────────────────────────


def test_the_likely_years_of_known_returns(lab: StressLab) -> None:
    run_id = develop(lab)
    days = lab.rows(
        "SELECT day FROM backtest_equity WHERE run_id = ? AND strategy = 'dip' AND currency = 'GBP' ORDER BY day",
        run_id,
    )
    for place, (day,) in enumerate(days, start=1):
        sql(
            lab,
            "UPDATE backtest_equity SET equity = ? WHERE run_id = ? AND strategy = 'dip' AND currency = 'GBP' "
            "AND day = ?",
            100_000 * 1.001**place,
            run_id,
            day,
        )

    done = step(lab, robustness.monte_carlo)

    result = done.result
    assert result is not None
    assert (result["days"], result["unseen"], result["chance_of_loss"]) == (len(days), False, 0.0)
    assert result["return_worst_5"] == pytest.approx(1.001**252 - 1)
    assert [result["return_middle"], result["return_best_5"]] == pytest.approx([1.001**252 - 1] * 2)
    assert [(item["fall"], item["chance"]) for item in result["falls"]] == [(0.1, 0.0), (0.2, 0.0), (0.3, 0.0)]
    assert result["fall_of_1_in_5"] == result["fall_of_1_in_100"] == pytest.approx(0.0)


def test_too_few_days_for_likely_years(lab: StressLab) -> None:
    develop(lab, end=START + timedelta(days=50))

    failed = step(lab, robustness.monte_carlo)

    assert failed.status == "failed"
    assert "at least 60 are needed" in failed.error  # type: ignore[operator]


# ── Correlation ──────────────────────────────────────────────────────────


def _series(values: list[float], first: date = date(2025, 1, 6)) -> dict[date, float]:
    """One return for each weekday."""
    days: list[date] = []
    day = first
    while len(days) < len(values):
        if day.weekday() < 5:
            days.append(day)
        day += timedelta(days=1)
    return dict(zip(days, values, strict=True))


def test_the_correlation_of_days_is_one_or_minus_one() -> None:
    values = [0.01 * ((number * 7) % 5 - 2) for number in range(30)]
    one = _series(values)

    same = compare_returns(one, _series(values), same_markets=True)
    opposite = compare_returns(one, _series([-value for value in values]), same_markets=True)

    assert (same.state, same.unit, same.count, same.correlation) == ("measured", "days", 30, pytest.approx(1))
    assert opposite.correlation == pytest.approx(-1)


def test_too_few_days_and_returns_that_do_not_move() -> None:
    values = [0.01 * (number % 3) for number in range(20)]

    assert compare_returns(_series(values[:19]), _series(values[:19]), same_markets=True).state == "not_enough_days"
    assert compare_returns(_series(values), _series(values), same_markets=True).state == "measured"
    still = compare_returns(_series(values), _series([0.0] * 20), same_markets=True)
    assert (still.state, still.correlation) == ("no_variation", None)


def test_other_markets_are_compared_by_weeks() -> None:
    values = [0.001 * ((number // 5 * 7) % 11 - 5) for number in range(150)]
    one = _series(values)
    # The same return in each week, but on other days of it, as with another market's holidays
    other = {day: value for day, value in one.items() if day.weekday() != 0}
    other = {day: (1 + value) ** (5 / 4) - 1 for day, value in other.items()}

    compared = compare_returns(one, other, same_markets=False)

    assert (compared.unit, compared.state) == ("weeks", "measured")
    assert compared.count == 30
    assert compared.correlation == pytest.approx(1, abs=2e-3)
    short = compare_returns(_series(values[:90]), _series(values[:90]), same_markets=False)
    assert (short.state, short.count) == ("not_enough_days", 18)


@pytest.fixture(scope="module")
def two(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[StressLab, dict[str, ResearchStep]]]:
    """``dip``, a strategy with the same rules under another name, and a copy of ``dip``, all checked."""
    with time_machine.travel(TODAY, tick=True):
        lab = make_lab(tmp_path_factory.mktemp("two"))
        lab.define(FIXED | {"name": "twin"})
        lab.define(FIXED | {"name": "copy_of_dip"})
        sql(lab, "UPDATE strategy_definitions SET copied_from = 'dip 2' WHERE name = 'copy_of_dip'")
        yield lab, {name: checked(lab, name) for name in ("dip", "twin", "copy_of_dip")}


def test_a_very_alike_strategy_is_named_with_the_better_of_the_two(
    two: tuple[StressLab, dict[str, ResearchStep]],
) -> None:
    lab, checks = two
    ReleaseStore(lab.database).add(_release(lab, checks["twin"]))
    sql(
        lab,
        "UPDATE research_steps SET result = json_set(result, '$.score', ?) WHERE step_id = ?",
        0.999,
        checks["twin"].step_id,
    )

    done = step(lab, robustness.correlation)

    assert done.result is not None
    assert (done.result["source_run"], done.source_step) == (checks["dip"].run_id, checks["dip"].step_id)
    [other] = done.result["others"]  # the copy is left out
    assert (other["strategy"], other["version"], other["trading"]) == ("twin", 1, True)
    assert (other["state"], other["unit"], other["correlation"]) == ("measured", "days", pytest.approx(1))
    assert (other["score"], other["high"], other["better"]) == (0.999, True, "twin")
    assert other["count"] > 20


def test_a_comparison_needs_a_check_and_not_only_a_run(lab: StressLab) -> None:
    develop(lab)

    with pytest.raises(ValueError, match="step check dip"):
        step(lab, robustness.correlation)

    assert lab.research.steps("dip") == []


def _release(lab: Lab, check: ResearchStep) -> Release:
    [(form,)] = lab.rows("SELECT form FROM backtest_strategies WHERE run_id = ?", check.run_id)
    return Release(
        release_id="one",
        name="twin_on_paper",
        form=TestedForm.from_json(form),
        run_id=check.run_id or "",
        primary_exchange="",
        stages=[],
        combinations_tried=1,
        unseen_from=None,
        note=None,
    )
