"""The pages of the steps on what ``research.py`` really saves, from one run of every step.

It also holds the hand-made results of the other tests to the same keys.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
import time_machine

from src.backtest import research_steps, robustness
from src.dashboard.settings import load_settings
from tests.unit.backtest.research_lab import RANGES, START
from tests.unit.backtest.test_robustness import FIXED, checked, develop, make_lab, step
from tests.unit.backtest.test_strategy_runs import TODAY
from tests.unit.dashboard import step_helpers as made
from tests.unit.dashboard.workspace import account_config, write_yaml


if TYPE_CHECKING:
    from pathlib import Path

    from fastapi.testclient import TestClient

    from src.core.research_store import ResearchStep
    from src.dashboard.settings import Settings
    from tests.unit.backtest.test_robustness import StressLab


@pytest.fixture(scope="module")
def saved(tmp_path_factory: pytest.TempPathFactory) -> tuple[StressLab, dict[str, ResearchStep]]:
    with time_machine.travel(TODAY, tick=True):
        lab = make_lab(tmp_path_factory.mktemp("results"))
        lab.define(FIXED | {"name": "twin"})
        steps = {
            "search": step(lab, research_steps.search, version=2, ranges=RANGES, start=START),
            "walk_forward": step(lab, research_steps.walk_forward, version=2),
        }
        develop(lab)
        steps["stress"] = step(lab, robustness.stress, version=2)
        steps["check"] = step(lab, research_steps.check, version=2)
        checked(lab, "twin")
        for name in ("costs", "monte_carlo", "correlation"):
            steps[name] = step(lab, getattr(robustness, name), version=2)
    assert {one.status for one in steps.values()} == {"finished"}, {k: one.error for k, one in steps.items()}
    return lab, steps


@pytest.fixture
def settings(workspace: Path, saved: tuple[StressLab, dict[str, ResearchStep]]) -> Settings:
    write_yaml(
        workspace / "config" / "config.yaml",
        account_config("paper", 8421, strategy_registry_db=str(saved[0].database)),
    )
    return load_settings(workspace / "config" / "dashboard.yaml")


@pytest.mark.parametrize(
    ("kind", "words"),
    [
        ("search", "What it proposes"),
        ("walk_forward", "All test windows together"),
        ("check", "Versions tested"),
        ("costs", "Usual and doubled costs"),
        ("stress", "Kept aside."),
        ("monte_carlo", "What a year can look like"),
        ("correlation", "Other strategies"),
    ],
)
def test_the_page_shows_what_research_saved(
    client: TestClient, saved: tuple[StressLab, dict[str, ResearchStep]], kind: str, words: str
) -> None:
    response = client.get(f"/steps/{saved[1][kind].step_id}")

    assert response.status_code == 200
    assert "cannot be shown" not in response.text
    assert words in made.text_of(response)


def test_the_list_has_a_line_for_each(client: TestClient) -> None:
    response = client.get("/strategies/dip/steps")

    assert response.status_code == 200
    assert "cannot be read" not in response.text


def _keys(value: Any) -> Any:
    """The names in a result, without its values. A list has those of all its entries."""
    if isinstance(value, dict):
        return {name: _keys(item) for name, item in value.items()}
    if isinstance(value, list):
        found: dict[str, Any] = {}
        for item in value:
            if isinstance(item, dict):
                found |= _keys(item)
        return found or None
    return None


def test_the_hand_made_results_have_the_keys_of_the_real_ones(
    saved: tuple[StressLab, dict[str, ResearchStep]],
) -> None:
    ranges = [(made.DAYS, [2, 3, 5])]
    ours = {
        "search": made.search_result(ranges, (0,), (0,)),
        "walk_forward": made.walk_result([made.window({made.DAYS: 2})]),
        "check": made.check_result(),
        "costs": made.costs_result(),
        "stress": made.stress_result(),
        "monte_carlo": made.monte_carlo_result(),
        "correlation": made.correlation_result(made.other("twin")),
    }
    real = {name: _keys(one.result) for name, one in saved[1].items()}
    numbers = dict.fromkeys((made.DAYS,))
    for name, result in ours.items():
        expected = _keys(result)
        if name == "search":
            # The numbers are named by the ranges of the search.
            for where in ("proposed", "best"):
                real[name][where]["numbers"] = numbers
        if name == "walk_forward":
            real[name]["windows"]["numbers"] = numbers
        assert real[name] == expected, name
