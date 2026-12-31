"""Where each strategy stands: the column of the list, the path on the page of the steps, and setting aside."""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from src.core.definitions import DefinitionStore
from src.core.set_aside import SetAsideStore
from src.dashboard import strategy_path
from src.dashboard.settings import load_settings
from tests.unit.backtest.research_lab import DIP
from tests.unit.dashboard import path_helpers as made
from tests.unit.dashboard.step_helpers import DATABASE, post, save, text_of, use_config


if TYPE_CHECKING:
    from fastapi.testclient import TestClient
    from httpx import Response

    from src.dashboard.rendering import Dashboard
    from src.dashboard.settings import Settings


_IMPLEMENTATIONS = Path(__file__).resolve().parents[3] / "src" / "strategy" / "implementations"
LIST_PART = "/parts/strategies/path"
PART = "/parts/strategies/dip/path"


@pytest.fixture
def settings(workspace: Path) -> Settings:
    use_config(workspace)
    save()
    save("other")
    return load_settings(workspace / "config" / "dashboard.yaml")


def part(client: TestClient, address: str = PART) -> str:
    response = client.get(address)
    assert response.status_code == 200
    return response.text


def one(monkeypatch: pytest.MonkeyPatch, **values: Any) -> made.FakePath:
    return made.FakePath(monkeypatch, (200, made.answer(made.strategy(**values))))


# ── The list ─────────────────────────────────────────────────────────────


def test_the_list_asks_for_the_states_after_loading_and_shows_dots_until_then(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = one(monkeypatch)

    text = part(client, "/strategies?by=operator")

    assert 'hx-get="/parts/strategies/path?by=operator&amp;batch="' in text
    assert 'hx-trigger="load"' in text
    assert "hx-request='{\"timeout\": 130000}'" in text
    assert "Stands at" in text
    assert "…" in text
    assert fake.calls == []


@pytest.mark.parametrize(
    ("state", "word"),
    [
        ("draft", "Draft"),
        ("tested", "Tested"),
        ("ready", "Ready"),
        ("on_paper", "On paper"),
        ("live", "Live"),
    ],
)
def test_the_column_says_the_state_in_words_and_links_the_next_thing(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, state: str, word: str
) -> None:
    fake = one(monkeypatch, state=state)

    text = part(client, LIST_PART)

    assert word in text_of(text)
    assert '<a class="stands-next" id="next-dip" href="/backtests/new?strategy=dip">Run a backtest</a>' in text
    assert 'hx-get="/parts' not in text
    assert fake.calls == [["path"]]
    # The other strategy was not in the answer.
    assert "Not known" in text


@pytest.mark.parametrize(
    ("action", "url"),
    [
        ("idea", "/strategies/dip"),
        ("new_version", "/strategies/dip"),
        ("search", "/strategies/dip/search"),
        ("walk_forward", "/strategies/dip/steps"),
        ("check", "/strategies/dip/steps"),
        ("promote", "/strategies/dip/steps"),
    ],
)
def test_the_next_thing_links_to_what_exists(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, action: str, url: str
) -> None:
    one(monkeypatch, next={"action": action, "text": "Do it"})

    assert f'href="{url}">Do it</a>' in part(client, LIST_PART)


def test_nothing_to_do_is_no_link(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    one(monkeypatch, next={"action": "wait", "text": "Wait for trades"})

    text = part(client, LIST_PART)

    assert '<span class="stands-next muted">Wait for trades</span>' in text


def test_strategies_set_aside_are_in_their_own_closed_section(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    made.FakePath(
        monkeypatch,
        (
            200,
            made.answer(
                made.strategy(state="set_aside", version=3, reason=made.reason("It lost <money>", by="check")),
                made.strategy("other"),
            ),
        ),
    )

    text = part(client, LIST_PART)
    table, aside = text.split('<details class="set-aside">')

    assert '<details class="set-aside" open' not in text
    assert 'href="/strategies/dip"' not in table
    assert 'href="/strategies/other"' in table
    words = text_of(aside)
    assert "Set aside (1)" in words
    assert "dip , version 3" in words
    assert "It lost <money>" in words
    assert "<money>" not in aside
    assert "4 May 2026, by the check on unseen data" in words
    assert 'href="/strategies/dip"' in aside
    assert 'href="/strategies/new?copy=dip"' in aside


def test_when_all_are_set_aside_the_list_says_so(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    aside = {"state": "set_aside", "reason": made.reason()}
    made.FakePath(monkeypatch, (200, made.answer(made.strategy(**aside), made.strategy("other", **aside))))

    text = part(client, LIST_PART)

    assert "Every strategy listed here is set aside." in text


def test_an_error_is_said_once_and_every_cell_is_not_known(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    made.FakePath(monkeypatch, (504, {"ok": False, "problems": [{"field": "", "text": "It took <too> long."}]}))

    text = part(client, LIST_PART)

    assert text.count("It took &lt;too&gt; long.") == 1
    assert "<too>" not in text
    assert text.count("Not known") == 2
    assert "dip" in text


def test_a_strategy_that_cannot_be_read_does_not_hide_the_others(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    made.FakePath(
        monkeypatch,
        (200, made.answer({"strategy": "dip", "problem": "It cannot be read."}, made.strategy("other", state="live"))),
    )

    words = text_of(part(client, LIST_PART))

    assert "Not known It cannot be read." in words
    assert "Live" in words


@pytest.mark.parametrize(
    "broken",
    [
        {"ok": True},
        made.answer(made.strategy(state="sleeping")),
        made.answer(made.strategy(next={"action": "dance", "text": "x"})),
        made.answer(made.strategy(steps=made.steps(check={"link": {"kind": "step", "id": "../x"}}))),
        made.answer(made.strategy(steps=made.steps(check={"criteria": [made.criterion("a", passed="yes")]}))),
    ],
)
def test_an_answer_of_another_shape_is_not_shown(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, broken: dict[str, Any]
) -> None:
    made.FakePath(monkeypatch, (200, broken))

    with caplog.at_level(logging.WARNING):
        text = part(client, LIST_PART)

    assert "could not be read" in text
    assert "cannot be read" in caplog.text


# ── The cache ────────────────────────────────────────────────────────────


def touch(path: Path) -> None:
    stamp = path.stat().st_mtime_ns if path.exists() else 0
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
    os.utime(path, ns=(stamp + 10**9, stamp + 10**9))


def test_the_answer_is_kept_until_something_that_it_depends_on_changes(
    client: TestClient, dashboard: Dashboard, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sources = tmp_path / "sources"
    (sources / "deep").mkdir(parents=True)
    (sources / "deep" / "code.py").write_text("a = 1", encoding="utf-8")
    monkeypatch.setattr(strategy_path, "_SOURCES", sources)
    portfolio = tmp_path / "portfolio.yaml"
    research = dashboard.settings.research
    storage = research.storage.model_copy(update={"portfolio_file": str(portfolio)})
    settings = replace(dashboard.settings, research=research.model_copy(update={"storage": storage}))
    monkeypatch.setattr(dashboard, "settings", settings)
    fake = one(monkeypatch)
    database = DATABASE.resolve()

    part(client, LIST_PART)
    part(client, LIST_PART)
    assert len(fake.calls) == 1

    changes = [
        database,
        database.with_name(f"{database.name}-wal"),
        dashboard.settings.research_config_path,
        portfolio,
        sources / "deep" / "code.py",
        sources / "new.py",
    ]
    for count, changed in enumerate(changes, start=2):
        touch(changed)
        part(client, LIST_PART)
        part(client, LIST_PART)
        assert len(fake.calls) == count, changed

    (sources / "deep" / "code.pyc").write_bytes(b"compiled")
    part(client, LIST_PART)
    assert len(fake.calls) == len(changes) + 1


def test_a_bad_answer_is_asked_for_again(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = made.FakePath(
        monkeypatch,
        (500, {"ok": False, "problems": [{"field": "", "text": "No."}]}),
        (200, made.answer(made.strategy(state="live"))),
    )

    assert "No." in part(client, LIST_PART)
    assert "Live" in part(client, LIST_PART)
    assert "Live" in part(client, LIST_PART)
    assert len(fake.calls) == 2


def test_one_strategy_is_asked_for_by_name(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = one(monkeypatch)

    part(client)
    part(client, LIST_PART)

    assert fake.calls == [["path", "dip"], ["path"]]


def test_it_waits_while_the_command_of_a_closed_page_runs(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(strategy_path, "_RETRY_SECONDS", 0.001)
    busy = (429, {"ok": False, "problems": [{"field": "", "text": "Another overview is being made."}]})
    fake = made.FakePath(monkeypatch, busy, busy, (200, made.answer(made.strategy(state="ready"))))

    assert "Ready" in part(client, LIST_PART)
    assert len(fake.calls) == 3


def test_it_gives_up_waiting_in_the_end(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(strategy_path, "_RETRY_SECONDS", 0.001)
    monkeypatch.setattr(strategy_path, "_WAIT_SECONDS", 0.01)
    made.FakePath(monkeypatch, (429, {"ok": False, "problems": [{"field": "", "text": "Another preview."}]}))

    assert "Another preview." in part(client, LIST_PART)


def test_requests_at_the_same_time_run_the_command_once(dashboard: Dashboard, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    async def slow(_config: Path, arguments: list[str], _what: str, *, own_turn: bool) -> tuple[int, dict[str, Any]]:
        assert own_turn
        calls.append(arguments)
        await asyncio.sleep(0.05)
        return 200, made.answer(made.strategy())

    monkeypatch.setattr(strategy_path, "short_research", slow)

    async def both() -> None:
        cache = strategy_path.PathCache()
        first, second = await asyncio.gather(cache.get(dashboard), cache.get(dashboard))
        assert first.strategies == second.strategies

    asyncio.run(both())

    assert len(calls) == 1


# ── The page of the steps ────────────────────────────────────────────────


def test_the_page_of_the_steps_loads_the_path_after_itself(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = one(monkeypatch)

    text = part(client, "/strategies/dip/steps")

    assert f'hx-get="{PART}"' in text
    assert "Start a step" in text
    assert fake.calls == []


def test_the_path_shows_each_step_with_its_criteria_and_link(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    changed = made.steps(
        build={"state": "done", "text": "The idea is written down."},
        backtest={"state": "done", "link": {"kind": "run", "id": "abc123"}},
        search={"state": "done", "criteria": [made.criterion("Walk-forward")]},
        check={
            "state": "failed",
            "link": {"kind": "step", "id": "s-9"},
            "criteria": [
                made.criterion("Confidence", "90.00%", "95.00%", passed=False),
                made.criterion("Trades", "40", "30", passed=True),
            ],
        },
        robustness={
            "state": "outdated",
            "text": "The costs <changed>.",
            "criteria": [
                made.criterion("Corr", required=False),
                made.criterion("Doubled", "return 3.00%", required=False),
            ],
        },
        promote={"state": "next"},
    )
    one(monkeypatch, steps=changed, versions_tested=4, state="tested")

    text = part(client)
    words = text_of(text)

    assert "Stands at: ◐ Tested version 1, 4 tested so far" in words
    for title in (
        "Build Done",
        "Backtest Done",
        "Search and walk-forward Done",
        "Check on unseen data Failed",
        "Robustness Out of date",
        "Promote to paper Next",
        "Paper trading Not yet",
        "Promote to live Not yet",
        "Drift check Not yet",
    ):
        assert title in words
    assert "✕ Not met Confidence: 90.00% (mark 95.00%)" in words
    assert "✓ Met Trades: 40 (mark 30)" in words
    assert "? Not known Walk-forward" in words
    assert "? Not known Corr For information." in words
    assert "\u2013 Result Doubled: return 3.00%" in words
    assert 'href="/backtests/abc123" aria-label="Open the run: Backtest"' in text
    assert 'href="/steps/s-9"' in text
    assert "The costs &lt;changed&gt;." in text
    assert "<changed>" not in text


@pytest.mark.parametrize(
    ("action", "button", "url"),
    [
        ("idea", "Open the builder", "/strategies/dip"),
        ("new_version", "Change the strategy", "/strategies/dip"),
        ("backtest", "New backtest…", "/backtests/new?strategy=dip"),
        ("search", "Search over ranges…", "/strategies/dip/search"),
    ],
)
def test_the_next_action_is_one_button_that_leads_on(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, action: str, button: str, url: str
) -> None:
    one(monkeypatch, next={"action": action, "text": "Do it"})

    text = part(client)

    assert f'<a class="button button-primary" id="path-next" href="{url}">{button}</a>' in text
    assert text.count("button-primary") == 1


@pytest.mark.parametrize(
    ("action", "button"),
    [
        ("walk_forward", "Start: Walk-forward"),
        ("check", "Start: Check on unseen data…"),
        ("costs", "Start: Doubled costs"),
        ("stress", "Start: Stress periods"),
        ("monte_carlo", "Start: Likely year"),
        ("correlation", "Start: Likeness to other strategies"),
    ],
)
def test_the_next_step_starts_from_the_button(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, action: str, button: str
) -> None:
    one(monkeypatch, next={"action": action, "text": "Do it"}, version=2)

    text = part(client)

    assert f'<input type="hidden" name="step" value="{action}">' in text
    assert '<input type="hidden" name="version" value="2">' in text
    assert '<input type="hidden" name="ask" value="yes">' in text
    assert 'hx-post="/strategies/dip/steps/start"' in text
    assert f">{button}</button>" in text


def test_the_button_of_the_check_asks_before_it_starts(
    client: TestClient, dashboard: Dashboard, monkeypatch: pytest.MonkeyPatch
) -> None:
    one(monkeypatch, next={"action": "check", "text": "Check it"})

    response = post(client, dashboard, "/strategies/dip/steps/start", {"step": "check", "version": "1", "ask": "yes"})

    assert "Show the unseen days" in response.text


def test_promotion_has_a_button_to_the_promote_page_and_keeps_the_command(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    one(
        monkeypatch,
        next={"action": "promote", "text": "Promote it"},
        steps=made.steps(check={"link": {"kind": "run", "id": "run42"}}),
    )

    text = part(client)

    assert 'class="button button-primary" id="path-next" href="/promote?run=run42&amp;strategy=dip"' in text
    assert "research.py promote --run run42 --strategy dip" in text


def test_what_is_released_is_said(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    one(
        monkeypatch,
        state="on_paper",
        releases=[made.release("dip_uk", same_form=False, no_entries="the code <changed>")],
        next={"action": "wait", "text": "Wait"},
    )

    text = part(client)
    words = text_of(text)

    assert "Released for trading as dip_uk: Paper since 2 Mar 2026." in words
    assert "It trades another version than this one." in words
    assert "It opens no new positions: the code <changed>" in words
    assert "<changed>" not in text
    assert "button-primary" not in text


def test_set_aside_with_its_reason_offers_to_take_it_back(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    one(monkeypatch, state="set_aside", reason=made.reason("<b>no</b>"))

    text = part(client)

    assert "Set aside: &lt;b&gt;no&lt;/b&gt;" in text
    assert 'hx-post="/strategies/dip/take-back"' in text
    assert "confirm-set-aside" not in text


def test_a_failed_check_cannot_be_taken_back(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    one(monkeypatch, state="set_aside", reason=made.reason(by="check", can_take_back=False))

    text = part(client)

    assert "take-back" not in text
    assert "by the check on unseen data" in text


def test_the_criteria_and_their_changes(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    at = "2026-06-01T12:00:00+00:00"
    changes = [
        {"at": at, "name": "confidence", "text": "Confidence", "old": "at least 90.00%", "new": "at least 95.00%"},
        {"at": at, "name": "correlation", "text": "Correlation", "old": None, "new": "below 0.70"},
        {"at": at, "name": "turnover", "text": "Turnover", "old": "at most 12", "new": None},
    ]
    made.FakePath(monkeypatch, (200, made.answer(made.strategy(), criteria=made.criteria(changes))))

    text = part(client)
    words = text_of(text)

    assert '<details class="criteria">' in text
    assert "open" not in text.split('<details class="criteria">')[0].rsplit("<", 1)[1]
    assert "Closed trades that a backtest needs at least 30" in words
    assert "Stress periods that must be survived Crash, Rates" in words
    assert "Confidence, from at least 90.00% to at least 95.00%" in words
    assert "Correlation is new: below 0.70" in words
    assert "Turnover was at most 12 and is no longer used" in words
    assert "A release keeps the marks of the day it was promoted." in words


def test_without_changes_the_card_says_so(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    one(monkeypatch)

    assert "Nothing has changed." in part(client)


def test_an_error_stands_in_place_of_the_path(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    made.FakePath(monkeypatch, (500, {"ok": False, "problems": [{"field": "", "text": "It did not work."}]}))

    words = text_of(part(client))

    assert "Where this strategy stands is not known. It did not work." in words
    assert "Criteria" not in words


@pytest.mark.parametrize(
    ("given", "said"),
    [
        (made.answer(), "does not have this strategy"),
        (made.answer({"strategy": "dip", "problem": "It cannot be read."}), "It cannot be read."),
    ],
)
def test_a_strategy_without_a_path(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, given: dict[str, Any], said: str
) -> None:
    made.FakePath(monkeypatch, (200, given))

    assert said in part(client)


def test_the_path_of_an_unknown_strategy_is_not_there(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = one(monkeypatch)

    assert client.get("/parts/strategies/nobody/path").status_code == 404
    assert client.get("/parts/strategies/Not-A-Name/path").status_code == 404
    assert fake.calls == []


def test_a_retired_release_is_said_with_its_reason(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    retired = made.release("dip_uk", retired_at="2026-04-01T09:00:00+00:00", retired_reason="too slow")
    one(monkeypatch, releases=[retired])

    words = text_of(part(client))

    assert "Was released for trading as dip_uk (Paper). Retired on 1 Apr 2026: too slow" in words
    assert "another version" not in words


def test_a_damaged_database_stands_in_place_of_the_path(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = one(monkeypatch)
    DATABASE.write_bytes(b"not a database " * 500)

    assert "The saved strategies cannot be read." in part(client)
    assert fake.calls == []


# ── Setting aside and taking back ────────────────────────────────────────


def decided(version: int = 1, name: str = "dip") -> Any:
    return SetAsideStore(DATABASE).get(name, version)


def aside(client: TestClient, dashboard: Dashboard, reason: str, name: str = "dip", **more: str) -> Response:
    return post(client, dashboard, f"/strategies/{name}/set-aside", {"reason": reason, "confirmed": "yes"} | more)


def test_the_dialog_asks_for_the_reason(client: TestClient) -> None:
    text = client.get("/strategies/dip/confirm-set-aside").text

    assert 'maxlength="500" required' in text
    assert 'hx-post="/strategies/dip/set-aside"' in text
    assert client.get("/strategies/Bad.Name/confirm-set-aside").status_code == 404


def test_the_pages_read_what_the_real_command_answers(
    client: TestClient, dashboard: Dashboard, workspace: Path
) -> None:
    # The command reads the classes of built strategies from the folder where it runs.
    implementations = workspace / "src" / "strategy" / "implementations"
    implementations.mkdir(parents=True)
    for name in ("built_single.py", "built_ranked.py"):
        shutil.copy(_IMPLEMENTATIONS / name, implementations / name)
    listed = text_of(part(client, LIST_PART))
    page = text_of(part(client))

    assert "Draft" in listed
    assert "Not known" not in listed
    assert "Stands at: ○ Draft version 1" in page
    assert "Closed trades that a backtest needs" in page

    assert aside(client, dashboard, "Not worth it").status_code == 204
    assert "Set aside (1)" in text_of(part(client, LIST_PART))
    assert "Set aside: Not worth it" in text_of(part(client))

    # Nothing changed since, so the answer is the kept one.
    kept = dict(client.app.state.path_cache._kept)  # type: ignore[attr-defined]
    part(client)
    part(client)
    assert client.app.state.path_cache._kept == kept  # type: ignore[attr-defined]


def test_set_aside_and_take_back_the_newest_version(client: TestClient, dashboard: Dashboard) -> None:
    changed = {**DIP, "long": {**DIP["long"], "close_after": 7}}
    newest = save(definition=changed)
    assert newest == 2
    response = aside(client, dashboard, "  Too few trades  ")

    assert (response.status_code, response.headers["HX-Refresh"]) == (204, "true")
    assert decided(newest).reason == "Too few trades"
    assert decided(newest).created_by == "operator"
    record = dashboard.database.recent_actions()[0]
    assert (record.action, record.target, record.status) == ("strategies.set_aside", "dip", "done")

    response = post(client, dashboard, "/strategies/dip/take-back", {})

    assert (response.status_code, response.headers["HX-Refresh"]) == (204, "true")
    assert decided(newest) is None
    assert dashboard.database.recent_actions()[0].action == "strategies.take_back"


@pytest.mark.parametrize("reason", ["", "   ", "x" * 501])
def test_set_aside_needs_a_reason_of_fair_length(client: TestClient, dashboard: Dashboard, reason: str) -> None:
    response = aside(client, dashboard, reason)

    assert response.status_code == 400
    assert "Say why, in at most 500 characters." in response.text
    assert decided() is None


def test_a_reason_of_500_characters_is_taken(client: TestClient, dashboard: Dashboard) -> None:
    assert aside(client, dashboard, "x" * 500).status_code == 204
    assert decided() is not None


def test_set_aside_needs_the_dialog(client: TestClient, dashboard: Dashboard) -> None:
    response = post(client, dashboard, "/strategies/dip/set-aside", {"reason": "why"})

    assert response.status_code == 400
    assert "needs to be confirmed" in response.text
    assert decided() is None


def test_set_aside_twice_is_refused(client: TestClient, dashboard: Dashboard) -> None:
    aside(client, dashboard, "one")

    response = aside(client, dashboard, "two")

    assert response.status_code == 400
    assert "Version 1 of dip is set aside already." in response.text


def test_take_back_without_a_decision_is_refused(client: TestClient, dashboard: Dashboard) -> None:
    response = post(client, dashboard, "/strategies/dip/take-back", {})

    assert response.status_code == 400
    assert "Version 1 of dip is not set aside." in response.text


@pytest.mark.parametrize("name", ["nobody", "dip"])
def test_a_strategy_that_is_not_there_or_deleted_is_refused(
    client: TestClient, dashboard: Dashboard, name: str
) -> None:
    DefinitionStore(DATABASE).delete("dip")

    response = aside(client, dashboard, "why", name)

    assert response.status_code == 400
    assert f"There is no strategy {name}." in response.text


def test_a_damaged_database_is_said_in_plain_words(client: TestClient, dashboard: Dashboard) -> None:
    DATABASE.write_bytes(b"not a database " * 500)

    response = aside(client, dashboard, "why")

    assert response.status_code == 400
    assert "may be in use or damaged" in response.text


def test_a_release_in_use_must_be_retired_first(
    client: TestClient, dashboard: Dashboard, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refused(*_args: Any, **_values: Any) -> None:
        msg = "dip is released for trading as dip_uk. Retire it first"
        raise ValueError(msg)

    monkeypatch.setattr(SetAsideStore, "add", refused)

    response = aside(client, dashboard, "why")

    assert "dip is released for trading as dip_uk. Retire it first." in response.text


@pytest.mark.parametrize("action", ["set-aside", "take-back"])
def test_changes_need_the_token(client: TestClient, action: str) -> None:
    response = client.post(f"/strategies/dip/{action}", data={"reason": "why", "confirmed": "yes"})

    assert response.status_code == 403
    assert decided() is None


def test_a_database_without_the_table_reads_as_not_set_aside(client: TestClient) -> None:
    with closing(sqlite3.connect(DATABASE)) as connection:
        tables = {name for (name,) in connection.execute("SELECT name FROM sqlite_master")}

    assert "strategies_set_aside" not in tables
    assert decided() is None


# ── What the newest version is (R17) ─────────────────────────────────────


@pytest.mark.parametrize(
    ("values", "words"),
    [
        ({"state": "draft"}, "Newest version: Untested"),
        ({"state": "tested"}, "Newest version: Tested"),
        ({"state": "on_paper", "releases": [made.release("dip_uk")]}, "Newest version: The same as release dip_uk"),
        (
            {"state": "draft", "releases": [made.release(same_form=False)]},
            "Newest version: Untested, changed since release dip",
        ),
        (
            {"state": "ready", "releases": [made.release(same_form=False)]},
            "Newest version: Tested, changed since release dip",
        ),
        (
            {"state": "draft", "releases": [made.release(retired_at="2026-04-01T09:00:00+00:00", retired_reason="x")]},
            "Newest version: Untested",
        ),
    ],
)
def test_the_list_marks_what_the_newest_version_is(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, values: dict[str, Any], words: str
) -> None:
    one(monkeypatch, **values)

    assert words in text_of(part(client, LIST_PART))


def test_the_next_thing_of_a_ready_strategy_is_the_promote_page(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    one(
        monkeypatch,
        state="ready",
        next={"action": "promote", "text": "Promote it"},
        steps=made.steps(check={"link": {"kind": "run", "id": "run42"}}),
    )

    assert 'href="/promote?run=run42&amp;strategy=dip">Promote it</a>' in part(client, LIST_PART)


@pytest.mark.parametrize("levels", [["paper"], ["paper", "live"]])
def test_the_step_to_live_leads_to_the_release_on_paper(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, levels: list[str]
) -> None:
    one(monkeypatch, state="on_paper", releases=[made.release("dip_uk", level) for level in levels])

    text = part(client)

    assert 'href="/releases/dip_uk/go-live"' in text
    words = text_of(text)
    assert all(f"dip_uk: {level.capitalize()} since" in words for level in levels)
    assert "release dip_uk, dip_uk" not in words


@pytest.mark.parametrize(
    "releases",
    [
        [],
        [made.release("dip_uk", "live")],
        [made.release("dip_uk", retired_at="2026-04-01T09:00:00+00:00", retired_reason="x")],
    ],
)
def test_no_link_to_live_without_a_release_on_paper(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, releases: list[dict[str, Any]]
) -> None:
    one(monkeypatch, releases=releases)

    assert "/go-live" not in part(client)
