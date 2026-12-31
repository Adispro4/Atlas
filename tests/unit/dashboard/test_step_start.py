"""Starting a step or the full cycle from a page, and the estimate of a search."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from src.cli.research.commands import _build_parser
from src.core.research_store import ResearchPeriods
from src.dashboard import step_routes
from src.dashboard.settings import load_settings
from src.dashboard.step_words import STEPS
from src.strategy.ranges import Range
from tests.unit.dashboard.step_helpers import (
    CLOSE_AFTER,
    DATABASE,
    DAYS,
    FIRST_DAY,
    STOP,
    post,
    save,
    text_of,
    use_config,
)


if TYPE_CHECKING:
    from fastapi.testclient import TestClient
    from httpx import Response

    from src.dashboard.jobs import Job
    from src.dashboard.rendering import Dashboard
    from src.dashboard.settings import Settings


START = "/strategies/dip/steps/start"
ESTIMATE = "/strategies/dip/search/estimate"


@pytest.fixture
def settings(workspace: Path) -> Settings:
    use_config(workspace)
    save()
    return load_settings(workspace / "config" / "dashboard.yaml")


def queued(client: TestClient) -> list[Job]:
    found: list[Job] = client.app.state.jobs.queued()  # type: ignore[attr-defined]
    return found


def command_of(job: Job, settings: Settings) -> list[str]:
    """The arguments after ``--config``, which ``research.py`` must be able to read."""
    assert job.arguments[0] == f"--config={settings.research_config_path}"
    _build_parser().parse_args(job.arguments)
    return list(job.arguments[1:])


def input_of(job: Job) -> list[Range]:
    path = next(a for a in job.arguments if a.startswith("--ranges=")).removeprefix("--ranges=")
    return [Range.model_validate(item) for item in json.loads(Path(path).read_text(encoding="utf-8"))]


def ticked(path: str, low: str = "2", high: str = "4", step: str = "1", tie: str = "") -> dict[str, str]:
    return {f"try-{path}": "yes", f"from-{path}": low, f"to-{path}": high, f"step-{path}": step, f"tie-{path}": tie}


def search_form(*ranges: dict[str, str], **fields: str) -> dict[str, Any]:
    values: dict[str, Any] = {
        "version": "1",
        "from": "search",
        "numbers": "5",
        "step": "search",
        "start": "2025-07-01",
        "ask": "yes",
    }
    for one in ranges:
        values |= one
    return values | fields


def errors(response: Response) -> dict[str, str]:
    """The text of each place that the answer fills."""
    assert response.status_code == 200
    found = {}
    for part in response.text.split('<p id="error-')[1:]:
        place, rest = part.split('"', 1)
        found[place] = text_of(f"<p {rest}".split("</p>")[0].partition(">")[2])
    return found


# ── What is queued ───────────────────────────────────────────────────────


def test_a_search_is_queued_with_its_ranges(client: TestClient, dashboard: Dashboard, settings: Settings) -> None:
    response = post(client, dashboard, START, search_form(ticked(DAYS), ticked(STOP, "0.1", "0.5", "0.1")))

    assert response.status_code == 204
    [job] = queued(client)
    assert response.headers["HX-Redirect"] == f"/runs/{job.id}"
    words = command_of(job, settings)
    ranges_argument = words.pop(5)
    assert words == ["step", "search", "dip", "--version=1", "--start=20250701", "--provider=ibkr", "--json"]
    assert ranges_argument.startswith("--ranges=")
    days, stops = input_of(job)
    assert (days.paths, days.values) == ((DAYS,), (2, 3, 4))
    assert all(type(value) is int for value in days.values)
    assert stops.values == (0.1, 0.2, 0.3, 0.4, 0.5)
    assert job.title == "Search over ranges of dip version 1"


def test_commas_and_tied_numbers(client: TestClient, dashboard: Dashboard) -> None:
    form = search_form(ticked(DAYS, "2,0", "4,0", "1,0"), ticked(CLOSE_AFTER, "", "", "", tie=DAYS))

    assert post(client, dashboard, START, form).status_code == 204
    [job] = queued(client)
    [together] = input_of(job)
    assert together.paths == (DAYS, CLOSE_AFTER)
    assert together.values == (2, 3, 4)


@pytest.mark.parametrize("step", [name for name in STEPS if name != "search"])
def test_every_other_step_is_queued(client: TestClient, dashboard: Dashboard, settings: Settings, step: str) -> None:
    form = {"version": "1", "step": step, "start": "2025-07-01", "until": "check", "confirmed": "yes"}

    assert post(client, dashboard, START, form).status_code == 204
    [job] = queued(client)
    assert command_of(job, settings) == ["step", STEPS[step].command, "dip", "--version=1", "--json"]
    assert job.title == f"{STEPS[step].title} of dip version 1"


def test_the_full_cycle_without_ranges(client: TestClient, dashboard: Dashboard, settings: Settings) -> None:
    form = {"step": "cycle", "until": "walk-forward", "ask": "yes"}

    assert post(client, dashboard, START, form).status_code == 204
    [job] = queued(client)
    assert command_of(job, settings) == ["cycle", "dip", "--version=1", "--until=walk-forward", "--json"]


def test_the_full_cycle_with_everything(client: TestClient, dashboard: Dashboard, settings: Settings) -> None:
    form = search_form(ticked(DAYS), step="cycle", until="backtest")

    assert post(client, dashboard, START, form).status_code == 204
    [job] = queued(client)
    words = command_of(job, settings)
    assert words.pop(4).startswith("--ranges=")
    assert words == ["cycle", "dip", "--version=1", "--start=20250701", "--until=backtest", "--json"]
    assert input_of(job)[0].values == (2, 3, 4)


@pytest.mark.parametrize("until", [value for value, _ in step_routes.UNTIL if value])
def test_every_place_where_the_cycle_can_stop_is_one_that_research_knows(
    client: TestClient, dashboard: Dashboard, settings: Settings, until: str
) -> None:
    form = {"step": "cycle", "until": until, "confirmed": "yes"}

    assert post(client, dashboard, START, form).status_code == 204
    assert f"--until={until}" in command_of(queued(client)[0], settings)


# ── The unseen days ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "form",
    [
        {"step": "check"},
        {"step": "cycle", "until": ""},
        {"step": "cycle", "until": "check"},
        {"step": "cycle", "until": "costs"},
        {"step": "cycle", "until": "correlation"},
    ],
)
def test_the_unseen_days_need_a_confirmation(client: TestClient, dashboard: Dashboard, form: dict[str, str]) -> None:
    ResearchPeriods(DATABASE).set("dip", FIRST_DAY)

    refused = post(client, dashboard, START, form)
    dialog = post(client, dashboard, START, form | {"ask": "yes"})

    assert refused.status_code == 400
    assert "This action needs to be confirmed." in refused.text
    assert dialog.status_code == 200
    assert dialog.headers["HX-Retarget"] == "#dialog-area"
    assert dialog.headers["HX-Reswap"] == "innerHTML"
    words = text_of(dialog)
    assert "Show the unseen days" in words
    assert ("The full cycle goes on to the check" in words) == (form["step"] == "cycle")
    assert "0 versions have been tested so far" in words
    assert 'name="confirmed" value="yes"' in dialog.text
    assert 'name="ask"' not in dialog.text
    assert f'name="step" value="{form["step"]}"' in dialog.text
    assert queued(client) == []

    confirmed = post(client, dashboard, START, form | {"confirmed": "yes"})

    assert confirmed.status_code == 204
    assert len(queued(client)) == 1


@pytest.mark.parametrize("until", ["search", "backtest", "walk-forward"])
def test_a_cycle_that_stops_before_the_check_needs_none(client: TestClient, dashboard: Dashboard, until: str) -> None:
    assert post(client, dashboard, START, {"step": "cycle", "until": until}).status_code == 204


# ── What is refused ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("form", "text"),
    [
        ({"step": "walk_forward", "version": "9"}, "There is no such version of this strategy."),
        ({"step": "walk_forward", "version": "1 --run=x"}, "There is no such version of this strategy."),
        ({}, "Choose a step."),
        ({"step": "everything"}, "Choose a step."),
        ({"step": "costs", "run": "0123456789ab"}, "There is no such run of this strategy."),
        ({"step": "cycle", "run": "--help"}, "There is no such run of this strategy."),
        ({"step": "cycle", "until": "the-end"}, "Choose where the cycle stops."),
    ],
)
def test_an_unknown_value_queues_nothing(
    client: TestClient, dashboard: Dashboard, form: dict[str, str], text: str
) -> None:
    response = post(client, dashboard, START, form)

    assert response.status_code == 400
    assert text in text_of(response)
    assert queued(client) == []


def test_a_strategy_that_is_not_there_cannot_be_started(client: TestClient, dashboard: Dashboard) -> None:
    assert post(client, dashboard, "/strategies/nobody/steps/start", {"step": "check"}).status_code == 404


def _day(offset: int) -> str:
    return (datetime.now(UTC).date() + timedelta(days=offset)).isoformat()


@pytest.mark.parametrize(
    ("start", "text"),
    [
        ("", "Choose the first day."),
        ("yesterday", "This is not a date."),
        ("2025-02-30", "This is not a date."),
        (_day(0), "The first day must be a date before today."),
        (_day(1), "The first day must be a date before today."),
    ],
)
def test_a_wrong_first_day_is_said_beside_it(client: TestClient, dashboard: Dashboard, start: str, text: str) -> None:
    found = errors(post(client, dashboard, START, search_form(ticked(DAYS), start=start)))

    assert found["start"] == text
    assert found["step"] == "Not started. Correct what is marked."
    assert queued(client) == []


def test_the_first_day_may_be_yesterday(client: TestClient, dashboard: Dashboard) -> None:
    assert post(client, dashboard, START, search_form(ticked(DAYS), start=_day(-1))).status_code == 204


def test_a_first_day_on_the_steps_page_is_said_at_the_buttons(client: TestClient, dashboard: Dashboard) -> None:
    found = errors(post(client, dashboard, START, {"step": "cycle", "until": "search", "start": "soon"}))

    assert found == {"step": "Not started. This is not a date."}


def test_an_unknown_provider(client: TestClient, dashboard: Dashboard) -> None:
    found = errors(post(client, dashboard, START, search_form(ticked(DAYS), provider="elsewhere")))

    assert found["provider"] == "There are no stored prices of these symbols from this provider."
    assert queued(client) == []


@pytest.mark.parametrize(
    ("form", "place", "text"),
    [
        ({"provider": "elsewhere", **ticked(DAYS)}, "provider", "The full cycle uses IBKR's prices only."),
        ({}, "ranges", 'Tick "try" at one number at least, or start the cycle on the Steps page.'),
    ],
)
def test_the_cycle_from_the_search_page(
    client: TestClient, dashboard: Dashboard, form: dict[str, str], place: str, text: str
) -> None:
    found = errors(post(client, dashboard, START, search_form(step="cycle", until="search") | form))

    assert found[place] == text
    assert queued(client) == []


@pytest.mark.parametrize(
    ("values", "text"),
    [
        (("a", "4", "1"), "enter from, to and step as numbers"),
        (("2", "", "1"), "enter from, to and step as numbers"),
        (("2", "4", "nan"), "enter from, to and step as numbers"),
        (("2", "inf", "1"), "enter from, to and step as numbers"),
        (("2", "1e13", "1"), "enter from, to and step as numbers"),
        (("2", "4", "0"), "the step must be more than 0"),
        (("2", "4", "-1"), "the step must be more than 0"),
        (("4", "2", "1"), '"to" must not be smaller than "from"'),
        (("2", "2", "1"), "this makes 1 value, and a range needs at least 3"),
        (("2", "3", "1"), "this makes 2 values, and a range needs at least 3"),
        (("1", "2001", "1"), "this makes more than 2,000 values"),
        (("1", "4", "1e-999999999"), "this makes more than 2,000 values"),
        (("2", "4", "0.5"), "it must be a whole number, not 2.5"),
        (("0", "2", "1"), "it must be at least 1, not 0"),
    ],
)
def test_a_range_that_cannot_be_is_said_beside_its_number(
    client: TestClient, dashboard: Dashboard, values: tuple[str, str, str], text: str
) -> None:
    found = errors(post(client, dashboard, START, search_form(ticked(DAYS, *values))))

    assert found["range-1"] == text
    assert found["range-2"] == ""
    assert queued(client) == []


def test_the_most_values_of_a_range_are_taken(client: TestClient, dashboard: Dashboard) -> None:
    form = search_form(ticked(STOP, "0.01", "20", "0.01"))

    assert post(client, dashboard, START, form).status_code == 204
    values = input_of(queued(client)[0])[0].values
    assert len(values) == 2000
    assert values[-1] == float(Decimal("20"))


def test_too_many_combinations(client: TestClient, dashboard: Dashboard) -> None:
    form = search_form(ticked(DAYS, "1", "100", "1"), ticked(STOP, "1", "21", "1"))

    found = errors(post(client, dashboard, START, form))

    assert found["ranges"] == "there are 2,100 combinations, and at most 2,000 are possible"
    assert queued(client) == []


def test_nothing_ticked(client: TestClient, dashboard: Dashboard) -> None:
    found = errors(post(client, dashboard, START, search_form()))

    assert found["ranges"] == 'Tick "try" at one number at least.'


@pytest.mark.parametrize(
    "fields",
    [
        # Tied to itself.
        ticked(DAYS, tie=DAYS),
        # Tied to a number that is not ticked.
        ticked(DAYS, tie=CLOSE_AFTER),
        # Tied to a number that is tied itself.
        ticked(DAYS, tie=CLOSE_AFTER) | ticked(CLOSE_AFTER, tie=STOP) | ticked(STOP),
    ],
)
def test_a_tie_that_cannot_be(client: TestClient, dashboard: Dashboard, fields: dict[str, str]) -> None:
    found = errors(post(client, dashboard, START, search_form(fields)))

    assert found["range-1"] == "tie it to a number that is tried and has its own values"
    assert queued(client) == []


# ── The token and the site ───────────────────────────────────────────────


@pytest.mark.parametrize("address", [START, ESTIMATE])
def test_a_post_without_the_token_or_from_another_site_is_refused(
    client: TestClient, dashboard: Dashboard, address: str
) -> None:
    form = search_form(ticked(DAYS))
    token = {"X-Atlas-Token": dashboard.token}

    assert client.post(address, data=form).status_code == 403
    assert client.post(address, data=form, headers={"X-Atlas-Token": "wrong"}).status_code == 403
    assert client.post(address, data=form, headers=token | {"Origin": "http://evil.example"}).status_code == 403
    assert client.post(address, data=form, headers=token | {"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert queued(client) == []


# ── The estimate ─────────────────────────────────────────────────────────


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    """Stands in for ``short_research``. The answer is the last entry, which a test may replace."""
    calls: list[tuple[Any, ...]] = [
        (200, {"ok": True, "combinations": 1200, "left_out": 3, "processes": 4, "seconds": 30.0})
    ]

    async def fake(config: Path, arguments: list[str], what: str, given: str) -> tuple[int, dict[str, Any]]:
        calls.insert(-1, (config, arguments, what, given))
        answer: tuple[int, dict[str, Any]] = calls[-1]
        return answer

    monkeypatch.setattr(step_routes, "short_research", fake)
    return calls


def test_the_estimate_asks_research_and_queues_nothing(
    client: TestClient, dashboard: Dashboard, settings: Settings, asked: list[tuple[Any, ...]]
) -> None:
    response = post(client, dashboard, ESTIMATE, search_form(ticked(DAYS), step="cycle"))

    [(config, arguments, what, given), _] = asked
    assert (config, what) == (settings.research_config_path, "estimate")
    assert arguments == [
        "step", "search", "dip", "--version=1", "--start=20250701", "--provider=ibkr",
        "--ranges=-", "--estimate", "--json",
    ]  # fmt: skip
    _build_parser().parse_args(arguments)
    assert json.loads(given) == [{"paths": [DAYS], "values": [2, 3, 4]}]
    assert text_of(response) == (
        "1,200 combinations to try. 3 more are left out, because the strategy refuses them. "
        "About 30 seconds on 4 processor cores."
    )
    assert queued(client) == []


@pytest.mark.parametrize(
    ("seconds", "words"),
    [
        (0.0, "1 seconds"),
        (89.0, "89 seconds"),
        (90.0, "2 minutes"),
        (5399.0, "90 minutes"),
        (5400.0, "1.5 hours"),
    ],
)
def test_the_length_of_the_estimate_in_words(
    client: TestClient, dashboard: Dashboard, asked: list[tuple[Any, ...]], seconds: float, words: str
) -> None:
    asked[-1] = (200, {"ok": True, "combinations": 3, "left_out": 0, "processes": 1, "seconds": seconds})

    text = text_of(post(client, dashboard, ESTIMATE, search_form(ticked(DAYS))))

    assert text == f"3 combinations to try. About {words} on 1 processor core."


@pytest.mark.parametrize(
    ("answer", "text"),
    [
        ((200, {"ok": False, "problems": [{"text": "<b>No prices.</b>"}, {"text": "No rates."}]}), "No rates."),
        ((429, {"ok": False, "problems": [{"text": "Another preview is being made."}]}), "Another preview"),
        ((200, {"ok": True}), "The estimate did not work."),
        ((200, {"ok": True, "combinations": "many", "left_out": 0, "processes": 1, "seconds": 1}), "did not work"),
        ((200, {"ok": False, "problems": [{}]}), "The estimate did not work."),
    ],
)
def test_an_estimate_that_did_not_work(
    client: TestClient,
    dashboard: Dashboard,
    asked: list[tuple[Any, ...]],
    answer: tuple[int, dict[str, Any]],
    text: str,
) -> None:
    asked[-1] = answer

    response = post(client, dashboard, ESTIMATE, search_form(ticked(DAYS)))

    assert response.status_code == 200
    assert 'class="field-error"' in response.text
    assert text in text_of(response)
    assert "<b>No prices.</b>" not in response.text


def test_an_estimate_of_a_wrong_form_says_why_and_asks_nothing(
    client: TestClient, dashboard: Dashboard, asked: list[tuple[Any, ...]]
) -> None:
    found = errors(post(client, dashboard, ESTIMATE, search_form(ticked(DAYS, "2", "3", "1"))))

    assert found["range-1"] == "this makes 2 values, and a range needs at least 3"
    assert len(asked) == 1
    assert post(client, dashboard, ESTIMATE, search_form(ticked(DAYS), version="7")).status_code == 400
