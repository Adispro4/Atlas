"""Many runs of one built strategy, in place and on several processes."""

from __future__ import annotations

import json
from datetime import date
from typing import TYPE_CHECKING, Any

import pytest
import time_machine

from src.backtest.strategy_runs import StrategyRun, load_symbols, source_reader, stored_rates
from src.backtest.tries import Setup, Tries, Try, process_count, run_try
from src.core.errors import StrategyBacktestError
from src.core.releases import shared_code_hash
from src.strategy.ranges import with_numbers
from tests.unit.backtest.research_lab import DIP, RANGES, START, Lab
from tests.unit.backtest.test_strategy_runs import TODAY


if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


END = date(2025, 11, 28)


@pytest.fixture(autouse=True)
def _today() -> Iterator[None]:
    with time_machine.travel(TODAY, tick=True):
        yield


@pytest.fixture
def lab(tmp_path: Path) -> Lab:
    return Lab(tmp_path)


def setup(lab: Lab) -> Setup:
    config = lab.config()
    run = StrategyRun(name="dip", file="built_single", symbol="AAA")
    source = source_reader(lab.implementations)(run)
    return Setup(
        config=config,
        strategy="dip",
        file="built_single",
        symbol="AAA",
        schedule="daily",
        source=source,
        code_hash=shared_code_hash(source),
        provider="ibkr",
        symbols=load_symbols(["AAA"], lab.root / "historical"),
        rates=stored_rates(config),
    )


def parameters(place: tuple[int, int]) -> dict[str, Any]:
    return with_numbers(DIP, RANGES, place)


def tries(*places: tuple[int, int], **values: Any) -> list[Try]:
    return [Try(str(place), parameters(place), **{"start": START, "end": END} | values) for place in places]


PLACES = [(a, b) for a in range(3) for b in range(2)]


def test_a_try_gives_what_the_same_saved_backtest_gives_to_the_last_digit(lab: Lab) -> None:
    run = StrategyRun(name="dip", file="built_single", symbol="AAA", parameters=parameters((1, 1)))
    run_id, ended = lab.run(run, start=START, end=END)

    done = run_try(setup(lab), *tries((1, 1), with_days=True), lambda: False)

    assert ended == "finished"
    assert done is not None
    [(text,)] = lab.rows("SELECT metrics FROM backtest_strategies WHERE run_id = ?", run_id)
    metrics = json.loads(text)["GBP"]
    assert (done.total_return, done.sharpe, done.max_drawdown) == (
        metrics["total_return"], metrics["sharpe"], metrics["max_drawdown"],
    )  # fmt: skip
    assert done.trades == lab.rows("SELECT COUNT(*) FROM backtest_trades WHERE run_id = ?", run_id)[0][0] > 0
    saved = lab.rows(
        "SELECT day, equity FROM backtest_equity WHERE run_id = ? AND strategy = 'dip' AND currency = 'GBP' "
        "ORDER BY day",
        run_id,
    )
    before = metrics["start_equity"]
    returns = []
    for day, equity in saved:
        returns.append((date.fromisoformat(day), equity / before - 1))
        before = equity
    assert done.days == tuple(returns)
    assert (done.days[0][0], done.days[-1][0]) == (START, END)


def test_a_strategy_that_never_trades_has_a_sharpe_of_0(lab: Lab) -> None:
    never = DIP | {"long": DIP["long"] | {"when": {"type": "below", "left": {"type": "price"}, "right": {"type": "number", "value": 1}}}}  # fmt: skip

    done = run_try(setup(lab), Try("never", never, START, END), lambda: False)

    assert done is not None
    assert (done.sharpe, done.total_return, done.trades, done.days) == (0.0, 0.0, 0, ())


def test_one_process_and_two_give_the_same(lab: Lab) -> None:
    wanted = tries(*PLACES, with_days=True)
    done: list[int] = []
    with Tries(setup(lab), 1) as alone:
        expected = alone.run(wanted, lambda: False)
    with Tries(setup(lab), 2) as pair:
        first = pair.run(wanted, lambda: False, lambda: done.append(1))
        again = pair.run(wanted[:2], lambda: False)

    assert first == expected
    assert again == expected[:2]  # type: ignore[index]
    assert len(done) == len(wanted)
    assert len({item.total_return for item in expected}) > 1  # type: ignore[union-attr]


@pytest.mark.parametrize("processes", [1, 2])
def test_a_stop_ends_the_work(lab: Lab, processes: int) -> None:
    done: list[int] = []

    with Tries(setup(lab), processes) as work:
        result = work.run(tries(*PLACES), lambda: bool(done), lambda: done.append(1))

    assert result is None
    assert len(done) < len(PLACES)


@pytest.mark.parametrize("processes", [1, 2])
def test_a_try_that_fails_ends_the_step_with_its_reason(lab: Lab, processes: int) -> None:
    wanted = [*tries((0, 0)), Try("the early one", DIP, date(2025, 1, 2), END), *tries((0, 1), (1, 1))]

    with (
        Tries(setup(lab), processes) as work,
        pytest.raises(StrategyBacktestError, match="the early one failed: .*do not allow a run from 2025-01-02"),
    ):
        work.run(wanted, lambda: False)


def test_a_day_without_prices_at_the_end_is_refused(lab: Lab) -> None:
    with pytest.raises(StrategyBacktestError, match="it could only go from 2025-07-01 to 2026-03-13"):
        run_try(setup(lab), Try("late", DIP, START, date(2026, 6, 30)), lambda: False)


@pytest.mark.parametrize(("cores", "wanted", "count"), [(8, None, 7), (8, 3, 3), (8, 20, 7), (1, None, 1), (2, 4, 1)])
def test_one_core_stays_free(monkeypatch: pytest.MonkeyPatch, cores: int, wanted: int | None, count: int) -> None:
    monkeypatch.setattr("os.cpu_count", lambda: cores)

    assert process_count(wanted) == count
