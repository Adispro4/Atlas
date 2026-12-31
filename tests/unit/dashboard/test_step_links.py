"""What leads to the steps: the job of a step, and the card and the line on the page of a backtest."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import date
from typing import TYPE_CHECKING, Any

import pytest

from src.core.definitions import DefinitionStore
from src.core.research_store import NewStep, ResearchStore
from src.dashboard.jobs import JOB_KINDS, RESEARCH_CYCLE, RESEARCH_STEP
from src.dashboard.settings import load_settings
from tests.unit.backtest.test_strategy_runs import buyer
from tests.unit.dashboard.step_helpers import check_result, costs_result, post, text_of
from tests.unit.dashboard.test_backtest_routes import _today, build, built_run, make_folder, run


if TYPE_CHECKING:
    from pathlib import Path

    from fastapi.testclient import TestClient

    from src.dashboard.rendering import Dashboard
    from src.dashboard.settings import Settings
    from tests.unit.backtest.test_strategy_runs import Folder


__all__ = ["_today"]  # the runs are saved on the day of the made-up prices


@pytest.fixture
def folder(workspace: Path) -> Folder:
    return make_folder(workspace)


@pytest.fixture
def settings(folder: Folder) -> Settings:
    return load_settings(folder.root / "config" / "dashboard.yaml")


def store(folder: Folder) -> ResearchStore:
    return ResearchStore(folder.database)


def saved(folder: Folder, step: str, result: dict[str, Any] | None = None, **values: Any) -> str:
    new: dict[str, Any] = {
        "strategy": "dip",
        "version": 1,
        "step": step,
        "fingerprint": "f" * 64,
        "parameters": {},
        "symbol": "AAA",
        "schedule": "daily",
        "provider": "ibkr",
        "start": date(2026, 2, 2),
        "settings": {},
        "code_version": None,
        "created_by": "operator",
        "batch": None,
    }
    step_id = store(folder).begin(NewStep(**new | values))
    if result is not None:
        store(folder).finish(step_id, result=result, first_day=date(2026, 2, 2), last_day=date(2026, 3, 13))
    return step_id


def run_part(client: TestClient, run_id: str) -> str:
    response = client.get(f"/backtests/{run_id}")
    assert response.status_code == 200
    return response.text


def card(client: TestClient, run_id: str) -> str:
    text = run_part(client, run_id)
    assert 'id="doubled-costs"' in text
    return text.split('id="doubled-costs"')[1].split("</section>")[0]


# ── The job of a step ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("kind", "arguments", "text"),
    [
        (
            RESEARCH_STEP,
            ["step", "search", "dip", "--version=2", "--start=20250701"],
            "Search over ranges of dip version 2, from 1 July 2025.",
        ),
        (
            RESEARCH_STEP,
            ["step", "monte-carlo", "dip", "--version=2", "--run=abc"],
            "Likely year of dip version 2, from the saved run abc.",
        ),
        (RESEARCH_STEP, ["step", "later", "dip"], "Run one step of research on a strategy."),
        (RESEARCH_STEP, ["step"], "Run one step of research on a strategy."),
        (
            RESEARCH_CYCLE,
            ["cycle", "dip", "--version=1"],
            "Run the steps of dip version 1 one after the other, up to the end.",
        ),
        (
            RESEARCH_CYCLE,
            ["cycle", "dip", "--version=1", "--until=walk-forward"],
            "Run the steps of dip version 1 one after the other, up to Walk-forward.",
        ),
        (
            RESEARCH_CYCLE,
            ["cycle", "dip", "--version=1", "--until=backtest"],
            "Run the steps of dip version 1 one after the other, up to Backtest.",
        ),
        (RESEARCH_CYCLE, ["cycle"], "Run every step of research on a strategy."),
    ],
)
def test_what_a_job_of_research_asks(kind: Any, arguments: list[str], text: str) -> None:
    assert JOB_KINDS[kind.name] is kind
    assert kind.describe(["--config=config.yaml", *arguments]) == text
    assert kind.describe(arguments) == text


@pytest.mark.parametrize(
    ("kind", "arguments", "run_id", "link"),
    [
        ("research_step", ["step", "costs", "dip"], "abc123", ("/steps/abc123", "Open the step")),
        ("research_step", ["step", "costs", "dip"], None, None),
        ("research_cycle", ["cycle", "dip"], "abc123", ("/strategies/dip/steps", "Open the steps")),
        ("research_cycle", ["cycle", "dip"], None, ("/strategies/dip/steps", "Open the steps")),
        ("research_cycle", ["cycle", "../x"], None, None),
        ("research_cycle", ["cycle"], None, None),
        ("reference_check", ["reference", "check"], None, ("/backtests/references", "Reference runs")),
    ],
)
def test_the_page_of_a_job_leads_to_what_it_made(
    client: TestClient, kind: str, arguments: list[str], run_id: str | None, link: tuple[str, str] | None
) -> None:
    queue = client.app.state.jobs  # type: ignore[attr-defined]
    number = queue.add(kind, "A job", ["--config=config.yaml", *arguments], None)
    with queue.database.connect() as connection:
        connection.execute("UPDATE jobs SET run_id = ? WHERE id = ?", (run_id, number))

    text = client.get(f"/runs/{number}").text

    if link is None:
        assert 'id="open-result"' not in text
    else:
        assert f'<a id="open-result" class="button" href="{link[0]}">{link[1]}</a>' in text
    assert "Saved run abc123" not in text


# ── The card with doubled costs ──────────────────────────────────────────


def test_the_card_of_doubled_costs_in_each_of_its_states(
    client: TestClient, dashboard: Dashboard, folder: Folder
) -> None:
    build(folder)
    run_id = built_run(folder)

    offered = card(client, run_id)

    assert "Work out with doubled costs" in offered
    assert f'name="run" value="{run_id}"' in offered
    assert 'name="version" value="1"' in offered

    # The button of the card queues what it says.
    form = {"step": "costs", "version": "1", "run": run_id}
    assert post(client, dashboard, "/strategies/dip/steps/start", form).status_code == 204
    [job] = client.app.state.jobs.queued()  # type: ignore[attr-defined]
    assert job.arguments[1:] == ("step", "costs", "dip", "--version=1", f"--run={run_id}", "--json")

    waiting = card(client, run_id)
    assert "They are being worked out." in waiting
    assert f'href="/runs/{job.id}"' in waiting

    saved(folder, "costs", costs_result(-0.01, source_run="another"))
    assert "They are being worked out." in card(client, run_id)

    step_id = saved(folder, "costs", costs_result(-0.01, source_run=run_id))
    shown = card(client, run_id)
    assert "With doubled costs it loses money." in shown
    assert f'href="/steps/{step_id}"' in shown
    assert "Return 5.00% \u22121.00%" in text_of(shown)

    saved(folder, "costs", costs_result(0.01, source_run=run_id))
    assert "loses money" not in card(client, run_id)


def test_a_cycle_can_begin_at_a_saved_run(client: TestClient, dashboard: Dashboard, folder: Folder) -> None:
    build(folder)
    build(folder, "other")
    run_id = built_run(folder)
    form = {"step": "cycle", "run": run_id, "until": "walk-forward"}

    assert post(client, dashboard, "/strategies/dip/steps/start", form).status_code == 204
    [job] = client.app.state.jobs.queued()  # type: ignore[attr-defined]
    assert f"--run={run_id}" in job.arguments
    refused = post(client, dashboard, "/strategies/other/steps/start", form)
    assert "There is no such run of this strategy." in refused.text


def test_a_strategy_written_as_code_is_left_to_the_command(client: TestClient, folder: Folder) -> None:
    text = card(client, run(folder, buyer(), label="one"))

    assert "research.py step costs" in text
    assert "<button" not in text


def test_a_card_that_cannot_be_read_stays_empty_and_the_page_works(client: TestClient, folder: Folder) -> None:
    build(folder)
    run_id = built_run(folder)
    saved(folder, "costs", costs_result(source_run=run_id))
    with closing(sqlite3.connect(folder.database)) as connection, connection:
        connection.execute("UPDATE research_steps SET result = 'x'")

    text = card(client, run_id)

    assert "Open the step" not in text


def test_a_run_of_two_strategies_or_a_deleted_one(client: TestClient, folder: Folder) -> None:
    build(folder)
    build(folder, "other", symbol="BBB")
    both = built_run(folder, strategies=[{"name": "dip", "weight": 0.4}, {"name": "other", "weight": 0.4}])
    alone = built_run(folder)
    DefinitionStore(folder.database).delete("dip")

    assert 'id="doubled-costs"' not in run_part(client, both)
    assert "<button" not in card(client, alone)


def test_the_card_of_a_deleted_strategy_says_so(client: TestClient, folder: Folder) -> None:
    build(folder)
    run_id = built_run(folder)
    assert "The strategy was deleted." not in card(client, run_id)

    DefinitionStore(folder.database).delete("dip")

    shown = card(client, run_id)
    assert "The strategy was deleted." in shown
    assert "research.py step costs" not in shown


# ── The line about the check ─────────────────────────────────────────────


def test_a_run_that_a_check_made_says_so(client: TestClient, folder: Folder) -> None:
    build(folder)
    run_id = built_run(folder)
    assert "made by a check" not in run_part(client, run_id)

    step_id = saved(folder, "check")
    store(folder).progress(step_id, 0.5, run_id=run_id)
    running = text_of(run_part(client, run_id))
    assert "This run was made by a check on unseen data: Running." in running

    store(folder).finish(
        step_id, result=check_result(), first_day=store(folder).get(step_id).start,  # type: ignore[union-attr]
        last_day=store(folder).get(step_id).start,  # type: ignore[union-attr]
    )  # fmt: skip
    done = run_part(client, run_id)
    assert "Passed. Score 97.00%, mark 95.00%." in text_of(done)
    assert f'<a href="/steps/{step_id}">Open the check</a>' in done
