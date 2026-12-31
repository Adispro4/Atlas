"""The Promote page, the releases on the Strategies page, recheck and retire (R15 to R18, R22)."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import pytest

from src.core.releases import Release, ReleaseStore, TestedForm
from src.dashboard import promote_routes
from src.dashboard.jobs import RELEASE_PROMOTE, RELEASE_RECHECK, JobStatus
from src.dashboard.preview_routes import _lines
from src.dashboard.research_routes import _next_page
from src.dashboard.settings import load_settings
from tests.unit.dashboard.step_helpers import DATABASE, check_result, finished, post, save, text_of, use_config
from tests.unit.dashboard.workspace import account_config, write_yaml


if TYPE_CHECKING:
    from pathlib import Path

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from src.dashboard.jobs import Job
    from src.dashboard.rendering import Dashboard
    from src.dashboard.settings import Settings


ADDRESS = "/promote?run=abc123&strategy=dip"
EVIL = "<script>alert(1)</script>"


@pytest.fixture
def settings(workspace: Path) -> Settings:
    use_config(workspace)
    save()
    return load_settings(workspace / "config" / "dashboard.yaml")


def preview(**values: Any) -> dict[str, Any]:
    """An answer of ``research.py promote --dry-run --json``."""
    return {
        "ok": True,
        "strategy": "dip",
        "version": 1,
        "name": "dip",
        "run_id": "abc123",
        "stages": [
            {"name": "backtest", "passed": True, "value": None, "mark": None, "text": "finished"},
            {"name": "repeated", "passed": None, "value": None, "mark": None, "text": "done when you promote"},
        ],
        "can_promote": True,
        "description": ["Trades AAA and decides after each close."],
        "idea": "Dips come back",
        "conditions": 1,
        "numbers": 4,
        "symbols": ["AAA"],
        "extra_symbols": [],
        "kind": "single",
        "schedule": "daily",
        "settings": [{"text": "Worst entry price against the last close", "value": "2%"}],
        "problems": [],
        "replaces": None,
        "holds": None,
        "in_portfolio": {"listed": False, "weight": None},
        "drift": None,
    } | values


def replaces(**values: Any) -> dict[str, Any]:
    return {
        "release_id": "r1",
        "since": "2026-03-02T09:00:00+00:00",
        "note": "first",
        "run_id": "old123",
        "differences": ["Number: 5, was 3"],
    } | values


class FakeCommand:
    """Stands in for ``short_research`` and keeps what was asked."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *answers: tuple[int, dict[str, Any]]) -> None:
        self.calls: list[list[str]] = []
        self.answers = list(answers)
        monkeypatch.setattr(promote_routes, "short_research", self)

    async def __call__(
        self,
        config: Path,
        arguments: list[str],
        what: str,
        given: str = "",
        *,
        own_turn: bool = False,
        every_line: bool = False,
    ) -> tuple[int, dict[str, Any]]:
        self.calls.append(list(arguments))
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]


def answers(monkeypatch: pytest.MonkeyPatch, **values: Any) -> FakeCommand:
    return FakeCommand(monkeypatch, (200, preview(**values)))


def add_release(name: str = "dip", note: str | None = None) -> None:
    DATABASE.parent.mkdir(exist_ok=True)
    form = TestedForm(
        strategy="dip",
        kind="single",
        source="x = 1\n",
        parameters={},
        symbols=["AAA"],
        extra_symbols=[],
        schedule="daily",
        settings={},
        brackets=None,
        code_hash="h",
    )
    ReleaseStore(DATABASE).add(Release(release_id=f"id_{name}", name=name, form=form, run_id="abc123", note=note))


def queued(app: FastAPI, kind: str) -> list[Job]:
    return [job for job in app.state.jobs.queued() if job.kind == kind]


def confirm(dashboard: Dashboard, client: TestClient, **values: str) -> Any:
    data = {"run": "abc123", "strategy": "dip", "name": "dip", "note": "", "choice": "", "confirmed": "yes"}
    return post(client, dashboard, "/promote", data | values)


# ── The page ─────────────────────────────────────────────────────────────


def test_it_shows_stages_what_will_trade_and_the_button(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = answers(monkeypatch)

    response = client.get(ADDRESS)

    words = text_of(response)
    assert fake.calls == [["promote", "--run=abc123", "--strategy=dip", "--dry-run", "--json"]]
    for expected in (
        "Passed Backtest : finished",
        "Later Repeated : done when you promote",
        "No stage can be skipped.",
        "Trades AAA and decides after each close.",
        "Idea Dips come back",
        "Adjustable numbers 4",
        "Worst entry price against the last close 2%",
        "You set it when you add it to paper trading.",
        "No release called dip is in use.",
    ):
        assert expected in words
    assert 'id="promote-button"' in response.text
    assert " disabled>Promote" not in response.text


def test_a_missing_stage_disables_the_button(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    stage = {"name": "trades", "passed": False, "value": 3, "mark": 30, "text": "needs at least 30"}
    answers(monkeypatch, stages=[stage], can_promote=False)

    text = client.get(ADDRESS).text

    assert "Missing" in text
    assert " disabled>Promote" in text
    assert "It cannot be promoted while a stage is missing." in text


def test_a_problem_disables_the_button(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, problems=["AAA holds the same as BBB"])

    text = client.get(ADDRESS).text

    assert "AAA holds the same as BBB" in text
    assert " disabled>Promote" in text


def test_what_it_replaces_and_closing_first_is_preselected(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, replaces=replaces(), holds={"positions": {"AAA": 5.0}, "orders": 1})

    text = client.get(ADDRESS).text

    words = text_of(text)
    assert "Number: 5, was 3" in words
    assert "5 AAA and 1 working order." in words
    assert 'value="close" checked' in text
    assert 'href="/trading/paper"' in text
    assert "then come back to this page" in words
    assert " disabled>Promote" in text

    kept = client.get("/parts/promote?run=abc123&strategy=dip&choice=keep&note=n").text
    assert 'value="keep" checked' in kept
    assert " disabled>Promote" not in kept
    assert 'value="n"' in kept


def test_a_replaced_release_without_a_position_asks_nothing(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    answers(monkeypatch, replaces=replaces(), holds={"positions": {}, "orders": 0})

    text = client.get(ADDRESS).text

    assert 'name="choice"' not in text
    assert " disabled>Promote" not in text


def test_what_is_held_is_not_known(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, replaces=replaces(), holds={"problem": "the databases cannot be read"})

    text = client.get(ADDRESS).text

    assert "the databases cannot be read" in text
    assert " disabled>Promote" in text


def test_the_name_is_asked_again_and_is_never_an_option(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = answers(monkeypatch, name="--json")

    client.get("/parts/promote?run=abc123&strategy=dip&name=--json")

    assert fake.calls[0][3] == "--as=--json"


def test_the_refusal_of_the_command_is_shown_escaped(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    FakeCommand(monkeypatch, (200, {"ok": False, "problems": [{"field": "", "text": f"no run {EVIL}"}]}))

    response = client.get(ADDRESS)

    assert response.status_code == 200
    assert EVIL not in response.text
    assert "&lt;script&gt;" in response.text


def test_texts_of_the_strategy_are_escaped(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, description=[EVIL], idea=EVIL, replaces=replaces(note=EVIL, differences=[EVIL]))

    assert EVIL not in client.get(ADDRESS).text


@pytest.mark.parametrize(
    "address",
    [
        "/promote",
        "/promote?run=abc123",
        "/promote?run=../x&strategy=dip",
        "/promote?run=abc123&strategy=Bad%20one",
    ],
)
def test_what_cannot_be_asked_is_not_asked(client: TestClient, monkeypatch: pytest.MonkeyPatch, address: str) -> None:
    fake = answers(monkeypatch)

    response = client.get(address)

    assert response.status_code == 200
    assert fake.calls == []
    assert 'id="promote-button"' not in response.text


def test_a_name_that_cannot_be_an_argument_is_not_passed_on(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = answers(monkeypatch)

    text = client.get("/promote?run=abc123&strategy=dip&name=a%00b").text

    assert fake.calls == []
    assert "has characters that cannot be used" in text
    assert " disabled>Promote" in text


def test_without_databases_the_page_stays_up(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, strategy="code")
    DATABASE.unlink()

    assert client.get("/promote?run=abc123&strategy=code").status_code == 200


# ── Confirming and queueing ──────────────────────────────────────────────


def test_the_confirmation_says_what_happens(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch)

    words = text_of(client.get("/promote/confirm?run=abc123&strategy=dip&name=dip"))

    assert "The backtest of dip is repeated first" in words
    assert "Nothing trades until the release is added to the portfolio or trading is restarted." in words


def test_no_confirmation_while_something_stands_in_the_way(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, replaces=replaces(), holds={"positions": {"AAA": 5.0}, "orders": 0})

    response = client.get("/promote/confirm?run=abc123&strategy=dip&name=dip", headers={"HX-Request": "true"})

    assert response.status_code == 400
    assert "Close the position first" in response.text


def test_promoting_queues_the_command_with_the_values_behind_their_options(
    client: TestClient, dashboard: Dashboard, app: FastAPI
) -> None:
    response = confirm(dashboard, client, name="dip_aaa", note="  --json\nsecond  ")

    assert response.status_code == 204
    [job] = queued(app, RELEASE_PROMOTE.name)
    assert response.headers["HX-Redirect"] == f"/runs/{job.id}"
    assert job.arguments[1:] == (
        "promote",
        "--run=abc123",
        "--strategy=dip",
        "--as=dip_aaa",
        "--note=--json second",
        "--json",
    )
    assert "Promote dip to paper trading as dip_aaa" in client.get(f"/runs/{job.id}").text
    assert [action.action for action in dashboard.database.recent_actions()] == ["releases.promote"]


@pytest.mark.parametrize(
    "values",
    [
        {"confirmed": ""},
        {"name": "Bad Name"},
        {"name": "--as"},
        {"run": "a b"},
        {"note": "{input}"},
        {"note": "x" * 501},
    ],
)
def test_what_is_not_queued(client: TestClient, dashboard: Dashboard, app: FastAPI, values: dict[str, str]) -> None:
    response = confirm(dashboard, client, **values)

    assert response.status_code == 400
    assert queued(app, RELEASE_PROMOTE.name) == []


def test_a_position_must_be_kept_or_closed(
    client: TestClient, dashboard: Dashboard, app: FastAPI, workspace: Path
) -> None:
    add_release("s")
    for file, table in (
        ("live_state", "strategy_positions (strategy_name TEXT, symbol TEXT, quantity REAL)"),
        ("audit", "order_audit (strategy_name TEXT, status TEXT)"),
    ):
        with closing(sqlite3.connect(workspace / "data" / f"{file}.sqlite")) as connection, connection:
            connection.execute(f"CREATE TABLE {table}")
            if file == "live_state":
                connection.execute("INSERT INTO strategy_positions VALUES ('s', 'AAA', 5)")

    assert "holds a position" in confirm(dashboard, client, name="s", choice="close").text
    assert queued(app, RELEASE_PROMOTE.name) == []
    kept = confirm(dashboard, client, name="s", choice="keep")
    assert kept.status_code == 204, kept.text


def test_the_same_promotion_is_not_queued_twice(client: TestClient, dashboard: Dashboard, app: FastAPI) -> None:
    confirm(dashboard, client)

    assert "already waiting" in confirm(dashboard, client).text
    assert len(queued(app, RELEASE_PROMOTE.name)) == 1


def test_a_finished_promotion_links_to_paper_trading(
    client: TestClient, dashboard: Dashboard, app: FastAPI, workspace: Path
) -> None:
    confirm(dashboard, client)
    [job] = queued(app, RELEASE_PROMOTE.name)
    done = replace(job, status=JobStatus.FINISHED)

    assert _next_page(dashboard, job) is None
    assert _next_page(dashboard, done) == ("/trading/paper", "Add it to paper trading")

    config = workspace / "config" / "config.yaml"
    config.write_text(config.read_text() + "execution:\n  strategies: [dip]\n")
    assert _next_page(dashboard, done) == ("/trading/paper", "Restart trading so that it counts")


# ── From the run and the check ───────────────────────────────────────────


@pytest.mark.parametrize("passed", [True, False])
def test_the_check_page_offers_promote_only_if_it_passed(client: TestClient, passed: bool) -> None:
    step_id = finished("check", check_result(passed=passed, reasons=[] if passed else ["It lost."]))
    with closing(sqlite3.connect(DATABASE)) as connection, connection:
        connection.execute("UPDATE research_steps SET run_id = 'abc123' WHERE step_id = ?", (step_id,))

    assert ('href="/promote?run=abc123&amp;strategy=dip"' in client.get(f"/steps/{step_id}").text) is passed


# ── The Strategies page ──────────────────────────────────────────────────


def test_releases_are_listed_and_damaged_ones_too(client: TestClient) -> None:
    add_release(note=EVIL)
    add_release("broken")
    with closing(sqlite3.connect(DATABASE)) as connection, connection:
        connection.execute("UPDATE strategy_releases SET form = '{}' WHERE name = 'broken'")

    text = client.get("/strategies").text

    assert EVIL not in text
    assert "&lt;script&gt;" in text
    assert "was changed after its promotion" in text
    assert 'id="retire-dip"' in text
    assert 'hx-get="/parts/releases/blocked"' in text


def test_releases_that_would_open_nothing(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    lines = [
        {"status": "blocked", "name": "dip", "text": f"since its backtest, {EVIL}"},
        {"status": "ready", "name": "fine", "text": "may open positions"},
        {"status": "failed", "name": "broken", "text": "was changed"},
    ]
    fake = FakeCommand(monkeypatch, (200, {"ok": True, "lines": lines}))

    text = client.get("/parts/releases/blocked").text
    again = client.get("/parts/releases/blocked").text

    assert fake.calls == [["recheck", "--dry-run", "--json"]]  # the second one is kept
    assert again == text
    assert EVIL not in text
    assert 'id="recheck-dip"' in text
    assert 'id="recheck-broken"' in text
    assert "recheck-fine" not in text
    assert 'id="recheck-all"' in text


def test_nothing_blocked_shows_nothing(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    FakeCommand(monkeypatch, (200, {"ok": True, "lines": []}))

    assert "Recheck" not in client.get("/parts/releases/blocked").text


def test_blocked_releases_that_cannot_be_asked(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    FakeCommand(monkeypatch, (500, {"ok": False, "problems": [{"field": "", "text": "It did not work."}]}))

    assert "Whether every release may open positions is not known. It did not work." in text_of(
        client.get("/parts/releases/blocked")
    )


def test_recheck_queues_the_named_releases(client: TestClient, dashboard: Dashboard, app: FastAPI) -> None:
    add_release("dip")
    add_release("two")

    response = post(client, dashboard, "/releases/recheck", {"name": ["dip", "two"]})

    assert response.status_code == 204
    [job] = queued(app, RELEASE_RECHECK.name)
    assert job.arguments[1:] == ("recheck", "dip", "two", "--json")
    assert "already waiting" in post(client, dashboard, "/releases/recheck", {"name": ["dip", "two"]}).text


@pytest.mark.parametrize("names", [[], ["nobody"], ["--dry-run"]])
def test_recheck_of_what_is_no_release(
    client: TestClient, dashboard: Dashboard, app: FastAPI, names: list[str]
) -> None:
    add_release()

    assert post(client, dashboard, "/releases/recheck", {"name": names}).status_code == 400
    assert queued(app, RELEASE_RECHECK.name) == []


# ── Retiring ─────────────────────────────────────────────────────────────


def retired(status: str = "retired", text: str = "retired") -> tuple[int, dict[str, Any]]:
    return 200, {"ok": True, "lines": [{"status": status, "name": "dip", "text": text}]}


def retire(client: TestClient, dashboard: Dashboard, reason: str = "too slow", **values: str) -> Any:
    return post(client, dashboard, "/releases/dip/retire", {"reason": reason, "confirmed": "yes"} | values)


def test_retiring_runs_the_command_with_the_reason(
    client: TestClient, dashboard: Dashboard, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeCommand(monkeypatch, retired())

    assert "Retire dip" in client.get("/releases/dip/confirm-retire").text
    response = retire(client, dashboard, "--json is\nnot wanted")

    assert response.status_code == 204
    assert response.headers["HX-Refresh"] == "true"
    assert fake.calls == [["retire", "dip", "--reason=--json is not wanted", "--json"]]
    assert [a.action for a in dashboard.database.recent_actions()] == ["releases.retire"]


def test_the_refusal_of_the_command_is_said(
    client: TestClient, dashboard: Dashboard, monkeypatch: pytest.MonkeyPatch
) -> None:
    FakeCommand(monkeypatch, retired("failed", "not retired: dip still has 5 AAA. Close them first"))

    response = retire(client, dashboard)

    assert response.status_code == 400
    assert "still has 5 AAA" in response.text


@pytest.mark.parametrize("values", [{"reason": ""}, {"confirmed": ""}])
def test_no_retirement_without_reason_and_confirmation(
    client: TestClient, dashboard: Dashboard, monkeypatch: pytest.MonkeyPatch, values: dict[str, str]
) -> None:
    fake = FakeCommand(monkeypatch, retired())

    assert retire(client, dashboard, **values).status_code == 400
    assert fake.calls == []


def test_no_retirement_while_the_portfolio_lists_it(
    client: TestClient, dashboard: Dashboard, monkeypatch: pytest.MonkeyPatch, workspace: Path
) -> None:
    fake = FakeCommand(monkeypatch, retired())
    config = workspace / "config" / "config.yaml"
    config.write_text(config.read_text() + "execution:\n  strategies: [dip]\n")

    dialog = client.get("/releases/dip/confirm-retire", headers={"HX-Request": "true"})
    response = retire(client, dashboard)

    for answer in (dialog, response):
        assert answer.status_code == 400
        assert "Take it out on /trading/paper first." in answer.text
    assert fake.calls == []


# ── The lines of the commands ────────────────────────────────────────────


def test_every_line_of_a_command_is_read() -> None:
    lines = [{"status": "ready", "name": "a", "text": "t"}, {"status": "blocked", "name": "b", "text": "u"}]
    output = "\n".join(["log", *(json.dumps(line) for line in lines), '{"level": "INFO"}']).encode()

    assert _lines(output, 0) == {"ok": True, "lines": lines}
    assert _lines(b"", 0) == {"ok": True, "lines": []}
    assert _lines(output, 1) is None  # an error that no line says
    failed = json.dumps({"status": "failed", "name": "a", "text": "no"}).encode()
    assert _lines(failed, 1) is not None


# ── The releases of the live account ─────────────────────────────────────


def live_release(workspace: Path, name: str = "dip", **sections: object) -> Path:
    """Put the release *name* into use in the live account, which reads the same database. Returns its config."""
    config = account_config("live", 8422, strategy_registry_db=str(workspace / DATABASE)) | sections
    path = write_yaml(workspace / "config" / "config_live.yaml", config)
    add_release(name)
    ReleaseStore(DATABASE, "live").go_live(ReleaseStore(DATABASE).get(name), [], None)
    return path


@pytest.fixture
def live_path(workspace: Path) -> Path:
    """The live account reads the releases of research. Named before ``client``, so the settings see it."""
    config = account_config("live", 8422, strategy_registry_db=str(workspace / DATABASE))
    return write_yaml(workspace / "config" / "config_live.yaml", config)


def test_both_accounts_are_listed_with_a_badge(live_path: Path, client: TestClient, workspace: Path) -> None:
    live_release(workspace)
    add_release("new")

    text = client.get("/strategies").text

    for expected in ('class="badge badge-paper">Paper', 'class="badge badge-live">Live', 'id="retire-live-dip"'):
        assert expected in text
    assert 'href="/releases/new/go-live"' in text
    assert 'href="/releases/dip/go-live"' not in text  # this release is live already


def test_retiring_a_live_release_uses_the_config_of_the_live_account(
    live_path: Path, client: TestClient, dashboard: Dashboard, monkeypatch: pytest.MonkeyPatch, workspace: Path
) -> None:
    fake = FakeCommand(monkeypatch, retired())
    configs: list[Path] = []

    async def command(config: Path, arguments: list[str], what: str, **options: bool) -> tuple[int, dict[str, Any]]:
        configs.append(config)
        return await fake(config, arguments, what, **options)

    monkeypatch.setattr(promote_routes, "short_research", command)
    # The paper portfolio lists it, which says nothing about the live account.
    paper = workspace / "config" / "config.yaml"
    paper.write_text(paper.read_text() + "execution:\n  strategies: [dip]\n")

    dialog = client.get("/releases/dip/confirm-retire?level=live")
    assert "real money" in dialog.text
    assert 'name="level" value="live"' in dialog.text
    assert retire(client, dashboard, level="live").status_code == 204
    assert configs == [live_path.resolve()]


def test_a_live_release_in_the_live_portfolio_is_not_retired(
    client: TestClient, dashboard: Dashboard, monkeypatch: pytest.MonkeyPatch, workspace: Path
) -> None:
    fake = FakeCommand(monkeypatch, retired())
    config = account_config("live", 8422, strategy_registry_db=str(workspace / DATABASE))
    write_yaml(workspace / "config" / "config_live.yaml", config | {"execution": {"strategies": ["dip"]}})
    dashboard.settings = load_settings(workspace / "config" / "dashboard.yaml")

    response = retire(client, dashboard, level="live")

    assert "Take it out on /trading/live first." in response.text
    assert fake.calls == []
    # The paper release of the same name is free.
    assert retire(client, dashboard, level="paper").status_code == 204


@pytest.mark.parametrize("level", ["dry_run", "", "LIVE"])
def test_only_two_levels_are_known(
    client: TestClient, dashboard: Dashboard, monkeypatch: pytest.MonkeyPatch, level: str
) -> None:
    fake = FakeCommand(monkeypatch, retired())

    assert client.get(f"/releases/dip/confirm-retire?level={level}").status_code == 400
    if level:  # an empty field of a form is the default
        assert retire(client, dashboard, level=level).status_code == 400
    assert fake.calls == []


def test_blocked_releases_of_the_live_account(
    live_path: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch, workspace: Path
) -> None:
    live_release(workspace)
    lines = [{"status": "blocked", "name": "dip", "text": "the code changed"}]
    configs: list[Path] = []

    async def command(config: Path, arguments: list[str], what: str, **options: bool) -> tuple[int, dict[str, Any]]:
        configs.append(config)
        return 200, {"ok": True, "lines": lines}

    monkeypatch.setattr(promote_routes, "short_research", command)

    text = client.get("/parts/releases/blocked").text

    assert [config.name for config in configs] == ["config.yaml", "config_live.yaml"]
    assert 'id="recheck-dip"' in text
    assert 'id="recheck-live-dip"' in text
    assert '"level": "live"' in text


def test_without_a_live_release_nothing_more_is_run(
    live_path: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_release()
    fake = FakeCommand(monkeypatch, (200, {"ok": True, "lines": []}))

    client.get("/parts/releases/blocked")

    assert len(fake.calls) == 1


def test_recheck_of_a_live_release(
    live_path: Path, client: TestClient, dashboard: Dashboard, app: FastAPI, workspace: Path
) -> None:
    live_release(workspace)

    response = post(client, dashboard, "/releases/recheck", {"name": ["dip"], "level": "live"})

    assert response.status_code == 204
    [job] = queued(app, RELEASE_RECHECK.name)
    assert job.arguments == (f"--config={live_path.resolve()}", "recheck", "dip", "--json")
    assert job.title == "Recheck live releases"
