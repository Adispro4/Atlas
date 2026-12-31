"""The list of the steps of a strategy, and the form of the ranges."""

from __future__ import annotations

import html
import re
import sqlite3
from contextlib import closing
from typing import TYPE_CHECKING

import pytest

from src.core.definitions import DefinitionStore
from src.core.research_store import ResearchPeriods
from src.dashboard import step_routes, step_words
from src.dashboard.settings import load_settings
from src.strategy.ranges import NumberField
from tests.unit.dashboard.step_helpers import (
    DATABASE,
    DAYS,
    FIRST_DAY,
    begin,
    check_result,
    costs_result,
    finished,
    monte_carlo_result,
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
    use_config(
        workspace,
        execution={"listings": {"VOD": {"currency": "GBP", "market": "LONDON", "primary_exchange": "LSEETF"}}},
    )
    return load_settings(workspace / "config" / "dashboard.yaml")


# ── The list ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("name", ["nobody", "Not A Name"])
def test_an_unknown_strategy_is_not_found(client: TestClient, name: str) -> None:
    for page in ("steps", "search"):
        assert client.get(f"/strategies/{name}/{page}").status_code == 404


def test_a_deleted_strategy_is_not_found(client: TestClient) -> None:
    save()
    DefinitionStore(DATABASE).delete("dip")

    assert client.get("/strategies/dip/steps").status_code == 404
    assert client.get("/strategies/dip/search").status_code == 404


def test_a_strategy_without_steps_says_so(client: TestClient) -> None:
    save()

    page = text_of(client.get("/strategies/dip/steps"))

    assert "No step has run yet." in page
    assert "0 versions have been tested." in page
    assert "No days are kept aside yet" in page


def test_every_kind_of_step_has_its_line(client: TestClient) -> None:
    save()
    ResearchPeriods(DATABASE).set("dip", FIRST_DAY)
    finished("search", search_result([(DAYS, [2, 3, 5])], (1,), (1,), combinations=1234, version=2, flags=["x"]))
    finished("walk_forward", walk_result([window({})], efficiency=None))
    finished("check", check_result(score=None, passed=False))
    finished("costs", costs_result(doubled=-0.01))
    finished("stress", stress_result())
    finished("monte_carlo", monte_carlo_result())
    finished("correlation", {"score": 1, "others": [{"high": True}, {"high": False}], "source_run": "a"})

    page = text_of(client.get("/strategies/dip/steps"))

    assert "Looks like luck. 1,234 tried, proposed Sharpe 1.25. Saved as version 2." in page
    assert "Return 7.00%, Sharpe 0.90, efficiency \u2013." in page
    assert "Not passed. Score not known, mark 95.00%." in page
    assert "Return 5.00%, with doubled costs \u22121.00%." in page
    assert "Not passed. 1 of 3 periods tested." in page
    assert "1 year in 5 falls by 15.00% or more. Chance of a loss 25.00%." in page
    assert "Compared with 2, 1 very alike." in page
    assert "The days from 1 Jul 2025 are kept aside" in page


def test_the_states_of_steps(client: TestClient) -> None:
    save()
    begin("search")
    research().close(begin("check"), "failed", "<b>no prices</b>")
    research().close(begin("stress"), "stopped")
    finished("costs", {"broken": True})

    response = client.get("/strategies/dip/steps")
    page = text_of(response)

    assert "Unknown, started outside the dashboard" in page
    assert '<span class="run-failed">Failed</span>' in response.text
    assert '<span class="run-stopped">Stopped</span>' in response.text
    assert '<span class="run-finished">Finished</span>' in response.text
    assert "The result cannot be read." in page
    assert "<b>no prices</b>" not in response.text
    assert "&lt;b&gt;no prices&lt;/b&gt;" in response.text
    assert "From 1 Jul 2025" in page
    assert "1 Jul 2025 to 31 Dec 2025" in page


def test_a_database_that_cannot_be_read_is_said(client: TestClient) -> None:
    save()
    begin("search")
    with closing(sqlite3.connect(DATABASE)) as connection, connection:
        connection.execute("UPDATE research_steps SET parameters = 'not json'")

    response = client.get("/strategies/dip/steps")

    assert response.status_code == 200
    assert "The saved steps cannot be read." in response.text
    assert "No step has run yet." not in response.text


@pytest.mark.parametrize(("symbol", "city"), [("VOD", "London"), ("AAA", "New York")])
def test_the_time_on_hover_is_that_of_the_exchange(client: TestClient, symbol: str, city: str) -> None:
    save(definition=None, symbol=symbol)
    begin("search", symbol=symbol, parameters={"symbols": [symbol]})

    page = client.get("/strategies/dip/steps").text

    assert re.findall(r'<time datetime="[^"]+" title="([^:]+):', page) == [city]


def test_the_step_page_shows_the_time_of_the_exchange_too(client: TestClient) -> None:
    save(symbol="VOD")
    step_id = begin("search", symbol="VOD")

    assert 'title="London:' in client.get(f"/steps/{step_id}").text


# ── The form of the ranges ───────────────────────────────────────────────


def test_the_form_names_the_place_without_the_value_and_says_now(client: TestClient) -> None:
    save()

    page = text_of(client.get("/strategies/dip/search"))

    assert "Days Long, Open when, Compared with (now 3)" in page
    assert "Percent Long, Stop-loss (now 5)" in page
    assert "Close after days Long (now 2)" in page
    assert "Compared with: SMA(3) (now" not in page


def test_the_form_keeps_the_full_place_of_numbers_that_would_read_the_same(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    save()
    same = [
        NumberField(f"n.{index}", "Days", f"Long: SMA({value})", value, whole=True)
        for index, value in enumerate((3, 9))
    ]
    other = NumberField("n.2", "Days", "Short: SMA(4)", 4, whole=True)
    monkeypatch.setattr(step_routes, "numbers_of", lambda _definition: [*same, other])
    monkeypatch.setattr(step_words, "numbers_of", lambda _definition: [*same, other])

    page = text_of(client.get("/strategies/dip/search"))

    assert "Days Long: SMA(3) (now 3)" in page
    assert "Days Long: SMA(9) (now 9)" in page
    assert "Days Short (now 4)" in page
    assert step_words.number_labels({}) == {
        "n.0": "Long: SMA(3), Days",
        "n.1": "Long: SMA(9), Days",
        "n.2": "Short, Days",
    }


def test_the_labels_of_a_strategy_written_as_code_are_empty() -> None:
    assert step_words.number_labels({"window": 3}) == {}


def test_the_form_shows_the_version_asked_for(client: TestClient) -> None:
    save()
    save(definition={"kind": "single", "long": {
        "when": {"type": "above", "left": {"type": "price"}, "right": {"type": "number", "value": 7}},
        "stop": {"type": "percent", "percent": 5},
        "target": {"type": "percent", "percent": 10},
    }})  # fmt: skip

    newest = text_of(client.get("/strategies/dip/search"))
    older = text_of(client.get("/strategies/dip/search?version=1"))

    assert "Numbers of version 2" in newest
    assert "(now 7)" in newest
    assert "Numbers of version 1" in older
    assert "(now 3)" in older


def test_the_form_says_that_there_is_no_such_version(client: TestClient) -> None:
    save()

    response = client.get("/strategies/dip/search?version=9")

    assert response.status_code == 200
    assert "There is no such version of this strategy." in response.text


def test_the_form_starts_from_the_newest_finished_search(client: TestClient) -> None:
    save()
    finished("search", search_result([(DAYS, [2, 3, 5])], (1,), (1,)))

    page = html.unescape(client.get("/strategies/dip/search").text)

    assert 'name="start" type="date"' in page
    assert f'value="{FIRST_DAY.isoformat()}"' in page
