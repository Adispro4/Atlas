"""The drift check on the pages: what it asks, how it is answered, and what is chosen for a release (R73, R101, R103)."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import date
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from fastapi.testclient import TestClient

from src.core.definitions import DefinitionStore
from src.core.drift import DRIFT_PAUSE, Level
from src.core.live_api import create_token
from src.core.releases import ReleaseStore
from src.core.run_window import trading_lock
from src.dashboard import promote_routes, store
from src.dashboard.actions import ActionRefused
from src.dashboard.app import create_app
from src.dashboard.live_client import LiveClient
from src.dashboard.own_db import OwnDatabase
from src.dashboard.portfolio_file import PortfolioFile
from src.dashboard.settings import load_settings
from src.execution.state.drift_records import DriftRecords
from tests.unit.dashboard.conftest import BASE_URL
from tests.unit.dashboard.step_helpers import text_of
from tests.unit.dashboard.test_promote_pages import preview
from tests.unit.dashboard.trading_helpers import live_state, strategy, write_accounts
from tests.unit.dashboard.workspace import make_databases


if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from src.core.live_api import LiveState
    from src.dashboard.rendering import Dashboard
    from src.dashboard.settings import Account


class _Client:
    """Stands for the API of the paper account."""

    def __init__(self) -> None:
        self.answer: LiveState = live_state(strategy("trend"))
        self.sent: list[tuple[Any, ...]] = []
        self.fails: Exception | None = None

    def state(self) -> LiveState:
        return self.answer

    def answer_drift(self, name: str, prompt_id: int, answer: str, note: str = "") -> str:
        if self.fails is not None:
            raise self.fails
        self.sent.append((name, prompt_id, answer, note))
        return "Saved by Atlas."


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    write_accounts(tmp_path)
    return tmp_path


@pytest.fixture
def web(workspace: Path) -> TestClient:
    return TestClient(create_app(load_settings(workspace / "config" / "dashboard.yaml")), base_url=BASE_URL)


@pytest.fixture
def board(web: TestClient) -> Dashboard:
    result: Dashboard = web.app.state.dashboard  # type: ignore[attr-defined]
    return result


@pytest.fixture
def account(board: Dashboard) -> Account:
    return board.trading["paper"].account


@pytest.fixture
def state(account: Account) -> Path:
    make_databases(account.state_db, account.audit_db, positions=0)
    return account.state_db


@pytest.fixture
def atlas(board: Dashboard) -> Iterator[_Client]:
    """A paper process that runs: its lock is held and ``_Client`` answers."""
    client = _Client()
    board.trading["paper"].client = client  # type: ignore[assignment]
    with trading_lock("paper"):
        yield client


def ask(
    state: Path, name: str = "trend", level: Level = Level.LOOK, reason: str = "It fell", done: str | None = None
) -> int:
    with closing(sqlite3.connect(state)) as connection, connection:
        records = DriftRecords(connection)
        records.ask(name, f"{name}-1", date(2026, 3, 2), level, reason, done)
        found = records.open_prompt(name)
    assert found is not None
    return found


def strategy_state(state: Path, name: str, current: str, reason: str) -> None:
    with closing(sqlite3.connect(state)) as connection, connection:
        connection.execute(
            "INSERT INTO strategy_state (strategy_name, current_state, transition_reason, last_transition_at, "
            "isolation_count) VALUES (?, ?, ?, '2026-03-02T10:00:00+00:00', 0)",
            (name, current, reason),
        )


def page(web: TestClient, board: Dashboard, path: str = "/", **params: str) -> str:
    board.trading["paper"]._last = None
    response = web.get(path, params=params)
    assert response.status_code == 200, response.text
    return response.text


def dialog(web: TestClient, board: Dashboard, command: str, prompt_id: int, name: str = "trend") -> str:
    return page(web, board, f"/trading/paper/confirm/{command}", name=name, prompt_id=str(prompt_id))


def post(web: TestClient, board: Dashboard, path: str, confirmed: str = "yes", **data: str) -> tuple[int, str]:
    board.trading["paper"]._last = None
    response = web.post(
        f"/trading/paper/{path}", data={"confirmed": confirmed, **data}, headers={"X-Atlas-Token": board.token}
    )
    return response.status_code, response.text


def button(text: str, key: str) -> str:
    return text.split(f'id="ask-{key}"')[1].split("</button>")[0]


# ── The Overview ─────────────────────────────────────────────────────────


def test_an_open_prompt_stands_at_the_top_of_its_card(
    web: TestClient, board: Dashboard, state: Path, atlas: _Client
) -> None:
    number = ask(state, reason="It has fallen <b>12%</b> since 2026-02-01", done="New positions get half")

    text = page(web, board)

    assert "Look at it when you can" in text
    assert "Drift check of 2 Mar 2026" in text
    assert "It has fallen &lt;b&gt;12%&lt;/b&gt; since 1 Feb 2026" in text
    assert "<b>12%" not in text
    assert "New positions get half" in text
    assert text.index("Drift check of") < text.index("Equity")
    for command, label in (("drift-keep", "Keep trading"), ("drift-pause", "Pause"), ("drift-change", "Change")):
        found = button(text, f"{command}-paper-{number}")
        assert label in found
        assert "disabled" not in found
        assert f"/trading/paper/confirm/{command}" in found
    assert f"Drift check of {'trend'}" in page(web, board, "/parts/overview")


def test_the_more_urgent_prompt_comes_first(web: TestClient, board: Dashboard, state: Path, atlas: _Client) -> None:
    ask(state, "trend", Level.LOOK)
    ask(state, "other", Level.LOOK_SOON)

    text = page(web, board)

    assert "Look at it soon" in text
    assert text.index("Drift check of other") < text.index("Drift check of trend")


def test_paused_by_the_check_is_traded_again_and_not_paused(
    web: TestClient, board: Dashboard, state: Path, atlas: _Client
) -> None:
    strategy_state(state, "trend", "paused", f"{DRIFT_PAUSE}fall of 20%, limit 18%")
    number = ask(state, level=Level.LOOK_SOON)

    text = page(web, board)

    assert "Trade again" in button(text, f"drift-keep-paper-{number}")
    assert f"drift-pause-paper-{number}" not in text
    assert f"ask-drift-change-paper-{number}" in text
    asked = dialog(web, board, "drift-keep", number)
    assert "measured anew" in asked
    assert "Why does it keep trading?" in asked
    assert "stays paused" in dialog(web, board, "drift-change", number)


def test_a_pause_for_another_reason_keeps_the_usual_buttons(
    web: TestClient, board: Dashboard, state: Path, atlas: _Client
) -> None:
    strategy_state(state, "trend", "paused", "paused by the operator")
    number = ask(state)

    text = page(web, board)

    assert "Keep trading" in button(text, f"drift-keep-paper-{number}")
    assert f"drift-pause-paper-{number}" in text


def test_an_answered_prompt_is_gone(web: TestClient, board: Dashboard, state: Path, atlas: _Client) -> None:
    number = ask(state)
    with closing(sqlite3.connect(state)) as connection:
        DriftRecords(connection).answer(number, "keep", "fine")

    assert "Drift check of" not in page(web, board)
    assert "no longer open" in dialog(web, board, "drift-keep", number)


def test_without_the_trading_process_nothing_can_be_answered(web: TestClient, board: Dashboard, state: Path) -> None:
    number = ask(state)

    text = page(web, board)
    asked = dialog(web, board, "drift-keep", number)

    for command in ("drift-keep", "drift-pause", "drift-change"):
        assert "disabled" in button(text, f"{command}-paper-{number}")
    assert "Atlas is not running. Only the trading process saves your answer." in text
    assert "Atlas is not running." in asked
    assert "<textarea" not in asked


def test_no_database_and_a_database_from_before_the_check(web: TestClient, board: Dashboard, account: Account) -> None:
    assert "Drift check of" not in page(web, board)

    account.state_db.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(account.state_db)) as connection, connection:
        connection.execute("CREATE TABLE strategy_state (strategy_name TEXT, current_state TEXT)")

    found = store.read_drift(account)
    assert (found.prompts, found.halved, found.problem) == ((), frozenset(), None)
    assert "Drift check of" not in page(web, board)


def test_a_database_that_cannot_be_read_is_said(web: TestClient, board: Dashboard, account: Account) -> None:
    account.state_db.parent.mkdir(parents=True, exist_ok=True)
    account.state_db.write_bytes(b"not a database " * 500)

    found = store.read_drift(account)

    assert found.prompts == ()
    assert found.problem is not None and "cannot be read" in found.problem
    assert "cannot be read" in page(web, board)


def test_reading_changes_nothing(account: Account, state: Path) -> None:
    ask(state)
    before = state.read_bytes()

    assert len(store.read_drift(account).prompts) == 1
    assert state.read_bytes() == before


# ── Answering ────────────────────────────────────────────────────────────


def test_keeping_asks_for_a_note_and_sends_it(web: TestClient, board: Dashboard, state: Path, atlas: _Client) -> None:
    number = ask(state)

    asked = dialog(web, board, "drift-keep", number)
    status, text = post(web, board, "drift-answer", name="trend", prompt_id=str(number), answer="keep", note="a month")

    assert 'name="note" rows="3" maxlength="2000" required autofocus' in asked
    assert f'name="prompt_id" value="{number}"' in asked
    assert (status, atlas.sent) == (200, [("trend", number, "keep", "a month")])
    assert "Saved by Atlas." in text
    assert "/strategies/new" not in text


def test_pausing_has_an_optional_note(web: TestClient, board: Dashboard, state: Path, atlas: _Client) -> None:
    number = ask(state)

    asked = dialog(web, board, "drift-pause", number)

    assert "Note (optional)" in asked
    assert "required" not in asked
    assert post(web, board, "drift-answer", name="trend", prompt_id=str(number), answer="pause")[0] == 200
    assert atlas.sent == [("trend", number, "pause", "")]


@pytest.mark.parametrize(
    ("data", "words"),
    [
        ({"prompt_id": "x"}, "not the number of a question"),
        ({"answer": "remove"}, "not an answer"),
        ({"name": "Bad Name"}, "not the name of a strategy"),
        ({"note": "a" * 2001}, "too long"),
        ({"confirmed": ""}, "confirmed"),
    ],
)
def test_an_answer_that_is_not_passed_on(
    web: TestClient, board: Dashboard, state: Path, atlas: _Client, data: dict[str, str], words: str
) -> None:
    values = {"name": "trend", "prompt_id": "1", "answer": "keep", "note": "n"} | data

    status, text = post(web, board, "drift-answer", **values)

    assert status == 400
    assert words in text
    assert atlas.sent == []


def test_what_the_trading_process_refuses_is_shown(
    web: TestClient, board: Dashboard, state: Path, atlas: _Client
) -> None:
    atlas.fails = ActionRefused("Write down why <trend> keeps trading.")

    status, text = post(web, board, "drift-answer", name="trend", prompt_id="1", answer="change")

    assert status == 400
    assert "Write down why &lt;trend&gt; keeps trading." in text
    assert "/strategies/new" not in text


def test_change_links_to_a_copy_in_the_builder(
    web: TestClient, board: Dashboard, state: Path, atlas: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    number = ask(state)
    monkeypatch.setattr(DefinitionStore, "get", lambda _self, name, version=None: object())

    status, text = post(web, board, "drift-answer", name="trend", prompt_id=str(number), answer="change")

    assert status == 200
    assert 'href="/strategies/new?copy=trend_following"' in text


def test_change_of_a_strategy_written_as_code(
    web: TestClient, board: Dashboard, state: Path, atlas: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    number = ask(state)
    monkeypatch.setattr(DefinitionStore, "get", lambda _self, name, version=None: None)

    status, text = post(web, board, "drift-answer", name="trend", prompt_id=str(number), answer="change")

    assert status == 200
    assert "trend_following has no version in the builder" in text
    assert "/strategies/new" not in text


def test_the_client_sends_the_answer_to_live(account: Account, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"message": "saved"})

    real = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: real(transport=httpx.MockTransport(answer), **kwargs))
    create_token(account.state_db)

    assert LiveClient(account).answer_drift("trend", 4, "keep", "why") == "Saved."
    assert seen[0].url.path == "/api/strategy/trend/drift-answer"
    assert json.loads(seen[0].content) == {"prompt_id": 4, "answer": "keep", "note": "why"}


# ── Choosing what follows ────────────────────────────────────────────────


@pytest.fixture
def file(account: Account, tmp_path: Path) -> PortfolioFile:
    return PortfolioFile(account, OwnDatabase(tmp_path / "data" / "dashboard.sqlite"))


def test_alert_is_the_default_and_is_not_written(file: PortfolioFile, account: Account) -> None:
    said = file.add("other", 0.1, file.read().stamp, "operator")

    entry = file.read().portfolio.strategies["other"]
    assert (entry.drift_action, entry.pause_at_fall_pct) == ("alert", None)
    assert "Atlas only tells you" in said
    assert account.portfolio_file is not None
    assert "drift_action: automatic" not in account.portfolio_file.read_text(encoding="utf-8").split("strategies:")[1]


@pytest.mark.parametrize(("pause", "words"), [(None, "at the second."), (12.0, "already at a fall of 12%.")])
def test_automatic_is_written_and_recorded(
    file: PortfolioFile, account: Account, tmp_path: Path, pause: float | None, words: str
) -> None:
    said = file.add("other", 0.1, file.read().stamp, "operator", drift_action="automatic", pause_at_fall_pct=pause)

    entry = file.read().portfolio.strategies["other"]
    assert (entry.drift_action, entry.pause_at_fall_pct) == ("automatic", pause)
    assert said.endswith(words)
    change = OwnDatabase(tmp_path / "data" / "dashboard.sqlite").config_changes(file.path)[0]  # type: ignore[arg-type]
    assert "drift check: acts by itself" in change.what
    assert ("pauses at 12%" in change.what) == (pause is not None)


@pytest.mark.parametrize(
    ("action", "pause", "words"),
    [
        ("alert", 12.0, "only if Atlas acts by itself"),
        ("automatic", 0.0, "more than 0% and less than 100%"),
        ("automatic", 100.0, "more than 0% and less than 100%"),
        ("automatic", float("nan"), "more than 0% and less than 100%"),
        ("other", None, "Choose whether"),
    ],
)
def test_a_choice_that_cannot_be_written(
    file: PortfolioFile, account: Account, action: str, pause: float | None, words: str
) -> None:
    assert account.portfolio_file is not None
    before = account.portfolio_file.read_text(encoding="utf-8")

    with pytest.raises(ActionRefused, match=words):
        file.add("other", 0.1, file.read().stamp, "operator", drift_action=action, pause_at_fall_pct=pause)

    assert account.portfolio_file.read_text(encoding="utf-8") == before


def add(web: TestClient, board: Dashboard, **data: str) -> tuple[int, str]:
    values = {"name": "other", "weight": "10", "stamp": board.portfolios["paper"].read().stamp} | data
    return post(web, board, "add", **values)


def test_the_dialog_of_add_asks_what_follows(web: TestClient, board: Dashboard) -> None:
    stamp = board.portfolios["paper"].read().stamp

    text = page(web, board, "/trading/paper/confirm/add", name="other", weight="10", stamp=stamp)

    assert "If it falls further than its backtest makes likely" in text
    assert 'name="drift_action" value="alert" checked' in text
    assert 'name="drift_action" value="automatic"' in text
    assert 'name="pause_at_fall_pct"' in text


@pytest.mark.parametrize(
    ("data", "words"),
    [
        ({"pause_at_fall_pct": "12"}, "only if Atlas acts by itself"),
        ({"drift_action": "automatic", "pause_at_fall_pct": "0"}, "more than 0% and less than 100%"),
        ({"drift_action": "automatic", "pause_at_fall_pct": "100"}, "more than 0% and less than 100%"),
        ({"drift_action": "automatic", "pause_at_fall_pct": "soon"}, "must be a number"),
    ],
)
def test_add_refuses_a_wrong_choice(web: TestClient, board: Dashboard, data: dict[str, str], words: str) -> None:
    status, text = add(web, board, **data)

    assert status == 400
    assert words in text
    assert "other" not in board.portfolios["paper"].read().portfolio.strategies


@pytest.mark.parametrize(
    ("data", "action", "pause"),
    [
        ({}, "alert", None),
        ({"drift_action": "automatic", "pause_at_fall_pct": " 12.5% "}, "automatic", 12.5),
        ({"drift_action": "automatic", "pause_at_fall_pct": ""}, "automatic", None),
    ],
)
def test_add_takes_the_choice(
    web: TestClient, board: Dashboard, data: dict[str, str], action: str, pause: float | None
) -> None:
    assert add(web, board, **data)[0] == 200

    entry = board.portfolios["paper"].read().portfolio.strategies["other"]
    assert (entry.drift_action, entry.pause_at_fall_pct) == (action, pause)


def test_the_trading_page_says_what_is_set_and_who_has_half_size(
    web: TestClient, board: Dashboard, account: Account, state: Path
) -> None:
    assert account.portfolio_file is not None
    account.portfolio_file.write_text(
        "strategies:\n  trend: {weight: 0.25, drift_action: automatic, pause_at_fall_pct: 12}\n"
        "  other: {weight: 0.1}\nrisk:\n  initial_equity: 100000\n",
        encoding="utf-8",
    )
    text = page(web, board, "/trading/paper")
    assert "Drift check: acts by itself, pauses at 12%" in text
    assert "Drift check: asks you" in text
    assert "half their size" not in text

    with closing(sqlite3.connect(state)) as connection, connection:
        for factor in (0.5, 1.0, 0.5):
            connection.execute(
                "INSERT INTO size_changes (strategy_name, changed_at, factor, reason) VALUES ('trend', 'x', ?, 'r')",
                (factor,),
            )
        connection.execute(
            "INSERT INTO size_changes (strategy_name, changed_at, factor, reason) VALUES ('other', 'x', 0.5, 'r')"
        )
        connection.execute(
            "INSERT INTO size_changes (strategy_name, changed_at, factor, reason) VALUES ('other', 'x', 1, 'r')"
        )

    text = page(web, board, "/trading/paper")

    assert text.count("New positions have half their size.") == 1
    assert store.read_drift(account).halved == {"trend"}
    assert ReleaseStore(account.releases_db).names()


# ── The Promote page ─────────────────────────────────────────────────────


LIMITS_FOUND = {"look": 0.12, "act": 0.21, "days": 340, "look_share": 0.2, "act_share": 0.01}


def promote_page(web: TestClient, board: Dashboard, monkeypatch: pytest.MonkeyPatch, **answer: Any) -> str:
    async def command(*_args: Any, **_kwargs: Any) -> tuple[int, dict[str, Any]]:
        return 200, {"ok": True} | preview(**answer)

    monkeypatch.setattr(promote_routes, "short_research", command)
    return text_of(page(web, board, "/parts/promote", run="abc123", strategy="dip"))


def test_both_falls_in_percent_and_money_for_the_offered_weight(
    web: TestClient, board: Dashboard, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = promote_page(web, board, monkeypatch, drift=LIMITS_FOUND)

    # 10% of GBP 100,000 is offered, because 75% are left.
    assert "A fall of 12.00%, which is about GBP 1,200.00. Of 100 strategies that still work, 20 would" in text
    assert "A fall of 21.00%, which is about GBP 2,100.00. Of 100 strategies that still work, 1 would" in text
    assert "weight of 10.00% of the GBP 100,000.00" in text
    assert "340 days" in text


def test_the_weight_in_the_portfolio_counts_if_it_is_listed(
    web: TestClient, board: Dashboard, monkeypatch: pytest.MonkeyPatch
) -> None:
    listed = {"listed": True, "weight": 0.25}

    text = promote_page(web, board, monkeypatch, drift=LIMITS_FOUND, in_portfolio=listed)

    assert "about GBP 3,000.00" in text


def test_a_full_portfolio_gives_percent_only(
    web: TestClient, board: Dashboard, account: Account, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert account.portfolio_file is not None
    account.portfolio_file.write_text("strategies:\n  trend: {weight: 1.0}\n", encoding="utf-8")

    text = promote_page(web, board, monkeypatch, drift=LIMITS_FOUND)

    assert "A fall of 12.00%. Of 100" in text
    assert "The amounts are not known. The weights in the portfolio add up to 100% already." in text


def test_without_limits_falls_are_not_judged(
    web: TestClient, board: Dashboard, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = promote_page(web, board, monkeypatch, drift=None)

    assert "Falls will not be judged, because there are fewer than 60 unseen days." in text
    assert "A fall of" not in text
