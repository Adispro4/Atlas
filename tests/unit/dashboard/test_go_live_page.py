"""The page "Promote to live": what it shows, what it queues, and what it refuses (R23, R33, R72, R81)."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient

from src.core.releases import ReleaseStore
from src.dashboard import go_live_routes
from src.dashboard.app import create_app
from src.dashboard.jobs import RELEASE_GO_LIVE, JobStatus
from src.dashboard.research_routes import _next_page
from src.dashboard.settings import load_settings
from tests.unit.dashboard.step_helpers import DATABASE, post, save, text_of, use_config
from tests.unit.dashboard.test_promote_pages import EVIL, FakeCommand, add_release, queued
from tests.unit.dashboard.workspace import account_config, write_yaml


if TYPE_CHECKING:
    from pathlib import Path

    from fastapi import FastAPI

    from src.dashboard.rendering import Dashboard
    from src.dashboard.settings import Settings


ADDRESS = "/releases/dip/go-live"
CONFIRM = "/releases/dip/go-live/confirm?release=id_dip"


def live_config(root: Path, **sections: object) -> None:
    """The config of the live account, which reads the same releases as research."""
    config = account_config("live", 8422, strategy_registry_db=str(root / DATABASE)) | sections
    write_yaml(root / "config" / "config_live.yaml", config)


@pytest.fixture
def settings(workspace: Path) -> Settings:
    use_config(workspace)
    live_config(workspace)
    save()
    add_release()
    return load_settings(workspace / "config" / "dashboard.yaml")


def examined(**values: Any) -> dict[str, Any]:
    """An answer of ``research.py go-live --dry-run --json``."""
    return {
        "ok": True,
        "ready": True,
        "name": "dip",
        "strategy": "dip",
        "release_id": "id_dip",
        "run_id": "abc123",
        "since": "2026-03-02T09:00:00+00:00",
        "criteria": [
            {"name": "trading days", "passed": True, "text": "31 of 30"},
            {"name": "trades", "passed": True, "text": "12 of 10"},
        ],
        "likely": None,
        "problems": [],
        "changed": [],
        "blocked_on_paper": None,
        "replaces": None,
        "enabled": True,
        "start_share": 0.25,
        "matching_trades": 10,
        "in_portfolio": None,
    } | values


def missing(**values: Any) -> dict[str, Any]:
    return examined(
        ready=False,
        criteria=[{"name": "trades", "passed": False, "text": "3 of 10"}],
        likely="2027-03-05",
        **values,
    )


def answers(monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any] | None = None) -> FakeCommand:
    fake = FakeCommand(monkeypatch, (200, answer or examined()))
    monkeypatch.setattr(go_live_routes, "short_research", fake)
    return fake


def send(client: TestClient, dashboard: Dashboard, **values: str) -> Any:
    data = {"release": "id_dip", "note": "", "confirmed": "yes", "real_money": "yes"}
    return post(client, dashboard, ADDRESS, data | values)


def go_live_in_store() -> None:
    ReleaseStore(DATABASE, "live").go_live(ReleaseStore(DATABASE).get("dip"), [], None)


# ── The page ─────────────────────────────────────────────────────────────


def test_a_ready_release_shows_everything_and_the_button(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    fake = answers(monkeypatch, examined(replaces="old1", changed=["the collar is 3 and was 2"], in_portfolio=0.1))

    response = client.get(ADDRESS)

    live = next(account for account in settings.accounts if account.mode == "live")
    paper = next(account for account in settings.accounts if account.mode == "paper")
    assert fake.calls == [
        [
            "go-live",
            "dip",
            f"--paper-config={paper.config_path}",
            f"--dashboard-db={settings.own_database}",
            "--dry-run",
            "--json",
        ]
    ]
    words = text_of(response)
    for expected in (
        "This is real money.",
        "Passed Trading days : 31 of 30",
        "the collar is 3 and was 2",
        "It replaces release old1 of dip",
        "It starts with 25% of its weight until 10 live trades match its backtest.",
        "gives it 10% of the equity, so at first it works with 2.5%.",
        f"promotion.allow_live in {live.config_path} ) On.",
        "allow_live_start in config/dashboard.yaml ) Off.",
        "Only you do, by hand.",
    ):
        assert expected in words
    assert "likely reached" not in words
    assert 'id="go-live-button"' in response.text
    assert " disabled" not in response.text


def test_missing_criteria_disable_the_button_and_say_when(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, missing())

    response = client.get(ADDRESS)

    words = text_of(response)
    assert "Missing Trades : 3 of 10" in words
    assert "The days and trades are likely reached by 5 Mar 2027." in words
    assert "It cannot be promoted to live while something is missing." in words
    assert 'disabled aria-describedby="go-live-blocker"' in response.text


def test_the_switch_that_is_off_is_the_reason(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, examined(ready=False, enabled=False, problems=["going live is switched off"]))

    words = text_of(client.get(ADDRESS))

    assert "Going live is switched off in the config of the live account." in words
    assert ") Off. It is needed to promote." in words


def test_a_problem_disables_the_button(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, examined(ready=False, problems=[f"AAA holds the same as {EVIL}"]))

    response = client.get(ADDRESS)

    assert "while there is a problem" in response.text
    assert EVIL not in response.text
    assert "&lt;script&gt;" in response.text


def test_a_note_is_escaped(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch)

    assert '"><script>' not in client.get(ADDRESS, params={"note": f'">{EVIL}'}).text
    assert '"><script>' not in client.get(CONFIRM, params={"release": "id_dip", "note": f'">{EVIL}'}).text


def test_the_error_of_the_command_is_shown(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, {"ok": False, "problems": [{"field": "", "text": f"there is no release {EVIL}"}]})

    response = client.get(ADDRESS)

    assert response.status_code == 200
    assert "there is no release" in response.text
    assert EVIL not in response.text
    assert 'id="go-live-button"' not in response.text
    assert "The two switches" in response.text


@pytest.mark.parametrize("name", ["--json", "Bad%20name", "%3Cscript%3E"])
def test_a_bad_name_is_not_passed_on(client: TestClient, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    fake = answers(monkeypatch)

    response = client.get(f"/releases/{name}/go-live")

    assert response.status_code == 200
    assert "This is not the name of a release." in response.text
    assert "<script>" not in response.text.split("<main", 1)[-1].split("This is not", 1)[0]
    assert fake.calls == []


def test_unreadable_releases_are_said(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = answers(monkeypatch)
    DATABASE.write_bytes(b"not a database" * 100)

    assert "The releases cannot be read." in client.get(ADDRESS).text
    assert fake.calls == []


def test_what_is_in_the_live_account_is_said_to_be_promoted(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = answers(monkeypatch)
    go_live_in_store()

    response = client.get(ADDRESS)

    assert "It is promoted to live" in response.text
    assert 'href="/trading/live"' in response.text
    assert 'id="go-live-button"' not in response.text
    assert fake.calls == []


def test_without_a_live_account_the_page_says_how_to_add_one(
    workspace: Path, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = answers(monkeypatch)
    write_yaml(workspace / "config" / "dashboard.yaml", {"accounts": ["config/config.yaml"]})
    app = create_app(load_settings(workspace / "config" / "dashboard.yaml"))
    client = TestClient(app, base_url="http://127.0.0.1:8420")

    response = client.get(ADDRESS)

    words = text_of(response)
    for expected in ("config/config_live.yaml.example", "config/portfolio_live.yaml.example", "to accounts in"):
        assert expected in words
    assert 'id="go-live-button"' not in response.text
    assert fake.calls == []
    assert send(client, app.state.dashboard).status_code == 400
    assert queued(app, RELEASE_GO_LIVE.name) == []


# ── Confirming and queueing ──────────────────────────────────────────────


def test_the_confirmation_repeats_what_happens(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch)

    response = client.get(CONFIRM)

    words = text_of(response)
    assert "This is real money. Release id_dip starts with 25% of its weight. Nothing is started by this." in words
    assert 'type="checkbox" name="real_money" value="yes" required' in response.text


@pytest.mark.parametrize(
    ("answer", "release", "said"),
    [
        (missing(), "id_dip", "something is missing"),
        (examined(), "other", "Another release of dip is on paper now"),
    ],
)
def test_no_confirmation(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any], release: str, said: str
) -> None:
    answers(monkeypatch, answer)

    response = client.get(f"{ADDRESS}/confirm?release={release}", headers={"HX-Request": "true"})

    assert response.status_code == 400
    assert said in response.text


def test_the_command_is_queued_exactly(
    client: TestClient, dashboard: Dashboard, app: FastAPI, settings: Settings
) -> None:
    response = send(client, dashboard, note="  --json\nnow ")

    assert response.status_code == 204
    [job] = queued(app, RELEASE_GO_LIVE.name)
    assert response.headers["HX-Redirect"] == f"/runs/{job.id}"
    live = next(account for account in settings.accounts if account.mode == "live")
    paper = next(account for account in settings.accounts if account.mode == "paper")
    assert job.arguments == (
        f"--config={live.config_path}",
        "go-live",
        "dip",
        f"--paper-config={paper.config_path}",
        f"--dashboard-db={settings.own_database}",
        "--release=id_dip",
        "--note=--json now",
        "--json",
    )
    assert job.title == "Promote to live"
    assert "Promote release id_dip of dip to live, with real money." in client.get(f"/runs/{job.id}").text
    assert [action.action for action in dashboard.database.recent_actions()] == ["releases.go_live"]
    assert _next_page(dashboard, job) is None
    done = replace(job, status=JobStatus.FINISHED)
    assert _next_page(dashboard, done) == ("/trading/live", "Add it to live trading")


def test_it_is_not_queued_twice(client: TestClient, dashboard: Dashboard, app: FastAPI) -> None:
    send(client, dashboard)

    assert "already waiting" in send(client, dashboard).text
    assert len(queued(app, RELEASE_GO_LIVE.name)) == 1


@pytest.mark.parametrize(
    "values",
    [
        {"real_money": ""},
        {"confirmed": ""},
        {"release": "other"},
        {"release": "a b"},
        {"note": "{input}"},
        {"note": "x" * 501},
    ],
)
def test_what_is_not_queued(client: TestClient, dashboard: Dashboard, app: FastAPI, values: dict[str, str]) -> None:
    response = send(client, dashboard, **values)

    assert response.status_code == 400
    assert queued(app, RELEASE_GO_LIVE.name) == []


def test_what_is_live_already_is_not_queued(client: TestClient, dashboard: Dashboard, app: FastAPI) -> None:
    go_live_in_store()

    assert send(client, dashboard).status_code == 400
    assert queued(app, RELEASE_GO_LIVE.name) == []
