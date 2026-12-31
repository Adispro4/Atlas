"""The page of one step, from saved results of each kind."""

from __future__ import annotations

import re
import sqlite3
from contextlib import closing
from typing import TYPE_CHECKING, Any

import pytest

from src.core.definitions import DefinitionStore
from src.dashboard.settings import load_settings
from tests.unit.dashboard.step_helpers import (
    CLOSE_AFTER,
    DATABASE,
    DAYS,
    STOP,
    begin,
    check_result,
    correlation_result,
    costs_result,
    finished,
    grid,
    monte_carlo_result,
    other,
    research,
    save,
    search_result,
    stress_result,
    text_of,
    use_config,
    walk_result,
    window,
)


if TYPE_CHECKING:
    from pathlib import Path

    from fastapi.testclient import TestClient

    from src.dashboard.settings import Settings


@pytest.fixture
def settings(workspace: Path) -> Settings:
    use_config(workspace, capital={"strategy_weights": {"dip": 0.5}})
    save()
    return load_settings(workspace / "config" / "dashboard.yaml")


def page(client: TestClient, step_id: str, query: str = "") -> str:
    response = client.get(f"/steps/{step_id}{query}")
    assert response.status_code == 200
    assert "The result of this step cannot be shown" not in response.text
    return response.text


def cells(text: str, tag: str = "td") -> list[str]:
    return [text_of(found) for found in re.findall(rf"<{tag}[^>]*>(.*?)</{tag}>", text, re.DOTALL)]


# ── The search ───────────────────────────────────────────────────────────


def one_range(**values: Any) -> str:
    ranges = [(DAYS, [2, 3, 5])]
    tries = grid(*ranges, sharpes={(0,): -0.5, (1,): 1.5, (2,): 0.7})
    return finished("search", search_result(ranges, (2,), (1,), combinations=3, **values), tries=tries)


def test_a_search_over_one_range_has_a_line_and_its_values(client: TestClient) -> None:
    text = page(client, one_range(at_edge=["The days are at the last value"], version=2, left_out=4))

    assert '<svg class="line-chart"' in text
    assert "<polyline" in text
    words = text_of(text)
    assert "Long, Open when, Compared with, Days: 5" in words
    assert "SMA(3)" not in words
    assert "3 (best)" in words
    assert "5 (proposed)" in words
    assert "These numbers are version 2" in words
    assert "The days are at the last value." in words
    assert "4 left out because the strategy refuses them" in words
    assert "look like luck" not in words


def test_a_value_that_was_left_out_is_not_possible(client: TestClient) -> None:
    ranges = [(DAYS, [2, 3, 5])]
    tries = [one for one in grid(*ranges) if one.setting != (0,)]
    step_id = finished("search", search_result(ranges, (1,), (1,)), tries=tries)

    words = text_of(page(client, step_id))

    assert "2 Not possible \u2013 \u2013" in words
    assert "3 (proposed) (best)" in words


def two_ranges(flags: list[str]) -> str:
    ranges = [(DAYS, [2, 3, 5]), (STOP, [2.5, 5.0, 7.5])]
    tries = [one for one in grid(*ranges, sharpes={(1, 1): 1.0, (0, 0): -1.0, (2, 2): 0.0}) if one.setting != (2, 0)]
    result = search_result(ranges, (1, 1), (1, 1), flags=flags)
    return finished("search", result, tries=tries)


def test_two_ranges_make_a_table_with_marks(client: TestClient) -> None:
    text = page(client, two_ranges([]))

    assert 'class="heat"' in text
    assert "heat-near" not in text
    assert "heat-p4 heat-marked" in text
    assert "heat-n4" in text
    assert "heat-0" in text
    assert 'class="heat-none" title="Not possible"' in text
    assert '<span class="heat-word">proposed</span><span class="heat-word">best</span>' in text
    assert "A dashed border" not in text
    assert 'id="axis-x"' not in text
    assert "Across: Long, Open when, Compared with, Days. Down: Long, Stop-loss, Percent." in text_of(text)


def test_the_neighbours_are_dashed_only_with_a_flag(client: TestClient) -> None:
    text = page(client, two_ranges(["less than 60% of the neighbours make money"]))

    assert text.count("heat-near") == 4
    words = text_of(text)
    assert "These numbers look like luck: less than 60% of the neighbours make money." in words
    assert "A dashed border marks" in words


def three_ranges() -> str:
    ranges = [(DAYS, [2, 3, 5]), (STOP, [2.5, 5.0, 7.5]), (CLOSE_AFTER, [1, 2, 3])]
    result = search_result(ranges, (1, 1, 1), (0, 1, 1))
    return finished("search", result, tries=grid(*ranges))


@pytest.mark.parametrize(
    ("query", "across", "down"),
    [
        ("", 0, 1),
        ("?x=2&y=0", 2, 0),
        ("?x=1&y=1", 1, 0),
        ("?x=0&y=0", 0, 1),
        ("?x=9&y=-1", 0, 1),
        ("?x=a&y=%C2%B2", 0, 1),
        (f"?x={'9' * 30}&y=2", 0, 2),
    ],
)
def test_three_ranges_show_the_axes_of_the_query(client: TestClient, query: str, across: int, down: int) -> None:
    text = page(client, three_ranges(), query)

    titles = ["Long, Open when, Compared with, Days", "Long, Stop-loss, Percent", "Long, Close after days"]
    words = text_of(text)
    assert f"Across: {titles[across]}. Down: {titles[down]}." in words
    [third] = {0, 1, 2} - {across, down}
    assert f"stay at the proposed setting: {titles[third]}:" in words
    assert 'id="axis-x"' in text


@pytest.mark.parametrize(
    ("query", "number", "links"),
    [
        ("", 1, {"page=2"}),
        ("?page=2", 2, {"page=1", "page=3"}),
        ("?page=3", 3, {"page=2"}),
        ("?page=99", 3, {"page=2"}),
        ("?page=0", 1, {"page=2"}),
        ("?page=x", 1, {"page=2"}),
        (f"?page={10**30}", 1, {"page=2"}),
    ],
)
def test_the_tries_are_cut_into_pages(client: TestClient, query: str, number: int, links: set[str]) -> None:
    ranges = [(DAYS, list(range(2, 13))), (STOP, [float(value) for value in range(1, 12)])]
    step_id = finished("search", search_result(ranges, (0, 0), (0, 0)), tries=grid(*ranges))

    text = page(client, step_id, query)

    assert f"Page {number} of 3" in text_of(text)
    assert set(re.findall(r"page=\d+", text)) == links
    rows = text.split('id="tries"')[1].split("<tbody>")[1].split("</tbody>")[0].count("<tr>")
    assert rows == (21 if number == 3 else 50)


def test_the_links_of_the_pages_keep_the_axes(client: TestClient) -> None:
    ranges = [(DAYS, list(range(2, 13))), (STOP, [float(value) for value in range(1, 12)])]
    step_id = finished("search", search_result(ranges, (0, 0), (0, 0)), tries=grid(*ranges))

    assert f"/steps/{step_id}?x=1&amp;y=0&amp;page=2#tries" in page(client, step_id, "?x=1&y=0&z=9")


# ── Walk-forward ─────────────────────────────────────────────────────────


def test_walk_forward_marks_what_changed_and_warns_of_a_low_efficiency(client: TestClient) -> None:
    windows = [window({DAYS: 2}), window({DAYS: 2}), window({DAYS: 5}, ["too few neighbours make money", "x"])]
    step_id = finished("walk_forward", walk_result(windows, efficiency=0.49))

    text = page(client, step_id)

    words = text_of(text)
    assert text.count('class="changed-word"') == 1
    assert "5 changed" in words
    assert "The efficiency is below 0.5" in words
    assert "Window 3: Too few neighbours make money; x." in words
    assert 'title="Too few neighbours make money; x"' in text
    assert "Long, Open when, Compared with, Days" in words


@pytest.mark.parametrize("efficiency", [0.5, 1.2, None])
def test_walk_forward_without_a_warning(client: TestClient, efficiency: float | None) -> None:
    step_id = finished("walk_forward", walk_result([window({})], efficiency))

    words = text_of(page(client, step_id))

    assert "The efficiency is below" not in words
    assert "A number that differs" not in words
    assert "looks like luck" not in words
    assert ("Efficiency \u2013" in words) == (efficiency is None)


# ── The check, the costs and the stress periods ──────────────────────────


def test_a_check_that_passed(client: TestClient) -> None:
    step_id = finished("check", check_result())
    research().progress(step_id, 1.0, run_id="abc123")

    text = page(client, step_id)

    words = text_of(text)
    assert "Passed Score 97.00%" in words
    assert "Mark to reach 95.00%" in words
    assert "from 5 Jan 2026" in words
    assert "Turnover" not in words
    assert 'href="/backtests/abc123"' in text


def test_a_check_that_did_not_pass(client: TestClient) -> None:
    result = check_result(score=None, passed=False, turnover=12.34, reasons=["<i>Too few trades.</i>"])
    step_id = finished("check", result)

    text = page(client, step_id)

    words = text_of(text)
    assert "Not passed Score Not known" in words
    assert "Turnover 12.3 times a year" in words
    assert "<i>Too few trades.</i>" not in text
    assert "&lt;i&gt;Too few trades.&lt;/i&gt;" in text
    assert "Open its backtest" not in words


@pytest.mark.parametrize(("doubled", "loses"), [(0.02, False), (0.0, False), (-0.001, True)])
def test_doubled_costs(client: TestClient, doubled: float, loses: bool) -> None:
    text = page(client, finished("costs", costs_result(doubled)))

    words = text_of(text)
    assert ("With doubled costs it loses money." in words) == loses
    assert "Sharpe ratio 1.10 0.30" in words
    assert "Trades 7 7" in words


def test_stress_periods_in_all_three_states(client: TestClient) -> None:
    text = page(client, finished("stress", stress_result()))

    words = text_of(text)
    assert "Not passed Old is required and was not tested." in words
    assert "Crash 1 Feb 2020 to 30 Apr 2020 Yes \u221212.00% \u221230.00% \u22120.50 \u221220.00% 85.00% 4" in words
    assert "No No prices. The prices do not cover it" in words
    assert "Yes Kept aside. It reaches into the days kept aside" in words


# ── The likely year and the likeness ─────────────────────────────────────


def test_a_likely_year_with_a_weight_says_amounts(client: TestClient) -> None:
    words = text_of(page(client, finished("monte_carlo", monte_carlo_result())))

    assert "Its 250 unseen days" in words
    assert "it falls by 15.00%, about GBP 7,500.00 or more" in words
    assert "in 1 of 100 by 30.00%, about GBP 15,000.00 or more" in words
    assert "weight of 50.00% of the capital in the config, GBP 50,000.00." in words
    assert "10.00% or more 40.00%" in words


def test_a_likely_year_without_a_weight_is_in_percent(client: TestClient) -> None:
    save("plain")
    step_id = finished("monte_carlo", monte_carlo_result() | {"unseen": False}, "plain")

    words = text_of(page(client, step_id))

    assert "Its 250 days" in words
    assert "falls by 15.00% or more" in words
    assert "about" not in words.split("What a year can look like")[1].split("The config")[0]
    assert "The config gives this strategy no weight" in words


def test_the_likeness_names_the_better_of_two_that_are_alike(client: TestClient) -> None:
    save("twin")
    result = correlation_result(
        other("twin", high=True, better="twin", correlation=0.99, trading=True),
        other("code", high=True, better=None, version=None),
        other("short", state="not_enough_days", correlation=None, count=3, unit="weeks", score=None),
        other("still", state="no_variation", correlation=None),
    )

    text = page(client, finished("correlation", result))

    words = text_of(text)
    assert "dip and twin are very alike. The one with the higher score is twin." in words
    assert "dip and code are very alike. " in words
    assert "dip and code are very alike. The one" not in words
    assert 'href="/strategies/twin/steps"' in text
    assert 'href="/strategies/code/steps"' not in text
    assert "Not enough shared days 3 weeks \u2013 \u2013" in words
    assert "One of them did not move" in words
    assert "twin 1 Yes Measured 120 days 0.99 very alike 90.00%" in words


def test_the_likeness_without_others(client: TestClient) -> None:
    words = text_of(page(client, finished("correlation", correlation_result())))

    assert "No other strategy has a finished check" in words


def test_names_from_the_database_are_escaped(client: TestClient) -> None:
    result = correlation_result(other('<img src="x">', high=True, better="<b>"))

    text = page(client, finished("correlation", result))

    assert "<img src=" not in text
    assert "&lt;img src=" in text
    assert "<b>" not in text


# ── Steps without a result ───────────────────────────────────────────────


def test_an_unknown_step_is_not_found(client: TestClient) -> None:
    assert client.get("/steps/0123456789ab").status_code == 404
    assert client.get("/parts/steps/0123456789ab").status_code == 404


def test_a_step_of_an_unknown_kind_shows_its_facts_only(client: TestClient) -> None:
    step_id = finished("<later>", {"anything": 1})

    text = page(client, step_id)

    assert "<later>" not in text
    assert "&lt;later&gt;" in text
    assert "Finished" in text
    assert text.count('<section class="card">') == 1


@pytest.mark.parametrize(
    ("step", "result"),
    [("search", {}), ("walk_forward", {"windows": 3}), ("check", {"passed": True}), ("stress", {"periods": [1]})],
)
def test_a_broken_result_is_said(client: TestClient, step: str, result: dict[str, Any]) -> None:
    response = client.get(f"/steps/{finished(step, result)}")

    assert response.status_code == 200
    assert "The result of this step cannot be shown." in response.text


def test_a_step_that_cannot_be_read(client: TestClient) -> None:
    step_id = begin("search")
    with closing(sqlite3.connect(DATABASE)) as connection, connection:
        connection.execute("UPDATE research_steps SET parameters = 'x'")

    for address in (f"/steps/{step_id}", f"/parts/steps/{step_id}"):
        response = client.get(address)
        assert response.status_code == 200
        assert "The saved steps cannot be read." in response.text


def test_the_error_of_a_failed_step_is_escaped(client: TestClient) -> None:
    step_id = begin("search")
    research().close(step_id, "failed", "<script>alert(1)</script>")

    text = page(client, step_id)

    assert "<script>alert(1)</script>" not in text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in text
    assert "hx-trigger" not in text.split('id="step"')[1]


def test_a_stopped_step(client: TestClient) -> None:
    step_id = begin("costs")
    research().close(step_id, "stopped")

    assert "The step was stopped, so there are no results." in page(client, step_id)


def test_a_step_that_was_started_outside_the_dashboard_refreshes_slowly(client: TestClient) -> None:
    step_id = begin("search")

    text = page(client, step_id)

    assert "Unknown, started outside the dashboard" in text
    assert f'hx-get="/parts/steps/{step_id}" hx-trigger="every 5s' in text
    assert "Output of the job" not in text


@pytest.mark.parametrize(
    ("job_status", "state", "interval"),
    [("running", "Running", "2s"), ("stopping", "Running", "2s"), ("failed", "Failed", None)],
)
def test_a_step_that_a_job_runs(client: TestClient, job_status: str, state: str, interval: str | None) -> None:
    step_id = begin("search")
    research().progress(step_id, 0.425)
    queue = client.app.state.jobs  # type: ignore[attr-defined]
    number = queue.add("research_step", "A step", ["step", "search", "dip"], None)
    with queue.database.connect() as connection:
        connection.execute("UPDATE jobs SET status = ?, run_id = ? WHERE id = ?", (job_status, step_id, number))

    text = page(client, step_id)

    assert state in text
    if interval is None:
        assert "hx-trigger" not in text.split('id="step"')[1]
        assert "The process ended without a result." in text
    else:
        assert f'hx-trigger="every {interval}' in text
        assert f'href="/runs/{number}"' in text
        assert 'value="42"' in text
        assert (f'id="stop-{number}"' in text) == (job_status == "running")


def test_a_step_of_a_cycle_whose_job_names_another_step(client: TestClient) -> None:
    step_id = begin("walk_forward")
    queue = client.app.state.jobs  # type: ignore[attr-defined]
    number = queue.add("research_cycle", "A cycle", ["--config=c.yaml", "cycle", "dip"], None)
    with queue.database.connect() as connection:
        connection.execute("UPDATE jobs SET status = 'running', run_id = 'other' WHERE id = ?", (number,))

    text = page(client, step_id)

    assert "Running" in text
    assert f'href="/runs/{number}"' in text


def test_a_step_of_a_strategy_written_as_code_has_no_link_to_it(client: TestClient) -> None:
    step_id = begin("walk_forward", "by_hand", version=None, parameters={"window": 3})

    text = page(client, step_id)

    assert 'href="/strategies/by_hand' not in text
    assert "by_hand" in text
    assert DefinitionStore(DATABASE).get("by_hand") is None
