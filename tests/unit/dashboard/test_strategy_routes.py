"""The Strategies pages: the list, the builder's routes, versions, templates and wishes."""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from html import unescape
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from src.core.definitions import DefinitionStore, StoredDefinition
from src.dashboard import strategy_routes
from src.dashboard.strategy_changes import changes_between
from src.dashboard.strategy_templates import TEMPLATES, template_draft
from src.strategy.building import check_draft


if TYPE_CHECKING:
    from fastapi.testclient import TestClient

    from src.dashboard.rendering import Dashboard
    from src.dashboard.settings import Settings


def _draft(name: str = "ko_pullback", **changes: Any) -> dict[str, Any]:
    draft = template_draft("rsi_pullback")
    assert draft is not None
    draft["definition"]["name"] = name
    draft["symbol"] = "KO"
    draft.update(changes)
    return draft


def _ranked(name: str = "movers") -> dict[str, Any]:
    draft = template_draft("momentum_ranking")
    assert draft is not None
    draft["definition"].update(name=name, symbols=["KO", "PEP", "MCD", "JNJ", "PG", "XOM"])
    return draft


@pytest.fixture
def token(dashboard: Dashboard) -> dict[str, str]:
    return {"X-Atlas-Token": dashboard.token}


@pytest.fixture
def store(settings: Settings) -> DefinitionStore:
    return DefinitionStore(Path(settings.research.storage.strategy_registry_db).resolve())


def _save(client: TestClient, token: dict[str, str], draft: dict[str, Any]) -> Any:
    return client.post("/strategies/save", json=draft, headers=token)


def _page_data(text: str) -> dict[str, Any]:
    found = re.search(r'<script type="application/json" id="builder-data">(.*?)</script>', text, re.DOTALL)
    assert found is not None
    return json.loads(found.group(1))


def _fields(answer: Any) -> dict[str, str]:
    return {problem["field"]: problem["text"] for problem in answer.json()["problems"]}


# ── The list ─────────────────────────────────────────────────────────────


def test_the_empty_list(client: TestClient) -> None:
    text = client.get("/strategies").text

    assert "No strategy is saved yet" in text
    assert "Nothing is wished for." in text
    assert '<a href="/strategies" aria-current="page">Strategies</a>' in text
    assert text.index('href="/strategies"') < text.index('href="/runs"')  # first under Research


def test_the_list_shows_the_newest_version_of_each(client: TestClient, token: dict[str, str]) -> None:
    _save(client, token, _draft())
    _save(client, token, _draft(symbol="PEP", created_by="agent-1", batch="winter", opened="ko_pullback"))
    _save(client, token, _ranked())

    text = client.get("/strategies").text

    assert text.count('href="/strategies/ko_pullback"') == 1
    assert "PEP" in text
    assert "6 symbols" in text
    assert "Monthly" in text
    assert "Daily" in text
    assert 'href="/backtests/new?strategy=ko_pullback"' in text
    assert 'href="/strategies/new?copy=movers"' in text


def test_filters_by_creator_and_batch(client: TestClient, token: dict[str, str]) -> None:
    _save(client, token, _draft("mine"))
    _save(client, token, _draft("agents", created_by="agent-1", batch="winter"))

    by = client.get("/strategies?by=agent-1").text
    batch = client.get("/strategies?batch=winter").text
    neither = client.get("/strategies?by=operator&batch=winter").text

    assert "/strategies/agents" in by
    assert 'href="/strategies/mine"' not in by
    assert 'href="/strategies/mine"' not in batch
    assert "No strategy matches these filters." in neither


def test_names_ideas_and_notes_are_shown_as_text(
    client: TestClient, token: dict[str, str], store: DefinitionStore
) -> None:
    evil = "<img src=x onerror=alert(1)></script>"
    _save(client, token, _draft(idea=evil, note=evil, created_by=evil, batch=evil))
    client.post("/strategies/wish", json={"text": evil, "strategy": evil[:64]}, headers=token)

    listing = client.get("/strategies").text
    page = client.get("/strategies/ko_pullback").text

    assert "<img src=x" not in listing
    assert "<img src=x" not in page
    assert evil in unescape(listing)
    assert _page_data(page)["draft"]["idea"] == evil


def test_a_damaged_research_database_is_said_on_the_page(client: TestClient, store: DefinitionStore) -> None:
    store._database.parent.mkdir(parents=True, exist_ok=True)
    store._database.write_bytes(b"not a database " * 500)

    for address in ("/strategies", "/strategies/ko_pullback", "/strategies/new?copy=ko_pullback"):
        response = client.get(address)

        assert response.status_code == 200, address
        assert "cannot be read" in response.text
        assert "sqlite" not in response.text.lower()
        assert "Traceback" not in response.text


def test_saving_into_a_damaged_database_is_refused_plainly(
    client: TestClient, token: dict[str, str], store: DefinitionStore
) -> None:
    store._database.parent.mkdir(parents=True, exist_ok=True)
    store._database.write_bytes(b"not a database " * 500)

    answer = _save(client, token, _draft())

    assert answer.status_code == 422
    assert "could not be saved" in answer.json()["message"]
    assert "sqlite" not in answer.text.lower()


# ── Checking ─────────────────────────────────────────────────────────────


def test_a_complete_draft_is_answered_with_sentences(client: TestClient, token: dict[str, str]) -> None:
    answer = client.post("/strategies/check", json=_draft(), headers=token).json()

    assert answer["ok"] is True
    assert answer["problems"] == []
    assert answer["bars_needed"] == 200
    assert "Buy at the next open when the close is above SMA(200) and RSI(2) is below 10." in answer["text"]


@pytest.mark.parametrize(
    ("change", "field", "words"),
    [
        (lambda d: d["definition"].pop("name"), "definition.name", "this is missing"),
        (lambda d: d["definition"].update(name="Ko Pullback"), "definition.name", "the name"),
        (lambda d: d.update(symbol=""), "symbol", "choose the symbol"),
        (lambda d: d.update(symbol="k o"), "symbol", "is not a symbol"),
        (lambda d: d["definition"]["long"].pop("stop"), "definition.long.stop", "this is missing"),
        (lambda d: d["definition"]["long"].update(close_after=2.5), "definition.long.close_after", "whole number"),
        (lambda d: d["definition"]["long"].update(close_after="x"), "definition.long.close_after", "whole number"),
        (lambda d: d["definition"]["size"].update(percent=None), "definition.size.percent", "enter a number"),
        (lambda d: d["definition"]["size"].update(percent=0), "definition.size.percent", "greater than 0"),
        (
            lambda d: d["definition"]["long"]["stop"].clear(),
            "definition.long.stop",
            "choose a component",
        ),
        (
            lambda d: d["definition"]["long"]["when"].update(conditions=[]),
            "definition.long.when.conditions",
            "add at least one",
        ),
        (
            lambda d: d["definition"]["long"]["when"]["conditions"][0]["right"].pop("days"),
            "definition.long.when.conditions.0.right.days",
            "this is missing",
        ),
        (lambda d: d["definition"].pop("long"), "definition", "can never trade"),
        (
            lambda d: d["definition"]["long"].update(stop={"type": "percent", "percent": 100}),
            "definition.long.stop",
            "less than 100%",
        ),
    ],
)
def test_each_problem_names_its_field(
    client: TestClient, token: dict[str, str], change: Any, field: str, words: str
) -> None:
    draft = _draft()
    change(draft)

    answer = client.post("/strategies/check", json=draft, headers=token)

    assert answer.json()["ok"] is False
    assert words in _fields(answer)[field]


@pytest.mark.parametrize(
    ("change", "field"),
    [
        ({"symbols": ["KO", "KO"]}, "definition.symbols"),
        ({"symbols": ["KO", "not one"]}, "definition.symbols"),
        ({"symbols": ["KO"]}, "definition.symbols"),
        ({"rank_by": {"type": "number", "value": 3}}, "definition.rank_by"),
        ({"only_if": None, "hold": 6}, "definition.hold"),
    ],
)
def test_problems_of_a_ranked_list(
    client: TestClient, token: dict[str, str], change: dict[str, Any], field: str
) -> None:
    draft = _ranked()
    draft["definition"].update(change)

    answer = client.post("/strategies/check", json=draft, headers=token)

    assert field in _fields(answer)


def test_deeply_nested_parts_are_refused_not_crashed(client: TestClient, token: dict[str, str]) -> None:
    condition = '{"type": "not", "condition": ' * 5_000 + "{}" + "}" * 5_000
    body = '{"definition": {"name": "deep", "long": {"when": ' + condition + "}}}"

    answer = client.post("/strategies/check", content=body, headers={**token, "Content-Type": "application/json"})

    assert answer.status_code in (200, 400)
    assert answer.json()["ok"] is False


@pytest.mark.parametrize("address", ["/strategies/check", "/strategies/save", "/strategies/wish"])
def test_what_a_json_route_refuses(client: TestClient, token: dict[str, str], address: str) -> None:
    json_headers = {**token, "Content-Type": "application/json"}

    no_token = client.post(address, json={})
    wrong_type = client.post(address, content="a=1", headers={**token, "Content-Type": "text/plain"})
    broken = client.post(address, content="{", headers=json_headers)
    listed = client.post(address, content="[1]", headers=json_headers)
    large = client.post(address, content=b" " * (strategy_routes.MAX_BODY_BYTES + 1), headers=json_headers)

    assert no_token.status_code == 403
    assert wrong_type.status_code == 415
    assert broken.status_code == 400
    assert listed.status_code == 400
    assert large.status_code == 413
    assert "Error" not in broken.text


def test_a_body_at_the_limit_is_read(client: TestClient, token: dict[str, str]) -> None:
    body = b"{}" + b" " * (strategy_routes.MAX_BODY_BYTES - 2)

    answer = client.post("/strategies/check", content=body, headers={**token, "Content-Type": "application/json"})

    assert answer.status_code == 200


# ── Saving and versions ──────────────────────────────────────────────────


def test_saving_makes_versions_and_says_when_nothing_changed(
    client: TestClient, token: dict[str, str], store: DefinitionStore, dashboard: Dashboard
) -> None:
    first = _save(client, token, _draft()).json()
    same = _save(client, token, _draft(note="only a note", opened="ko_pullback")).json()
    second = _save(client, token, _draft(symbol="PEP", note="other symbol", opened="ko_pullback")).json()

    assert (first["version"], first["unchanged"], first["url"]) == (1, False, "/strategies/ko_pullback?saved=1")
    assert (same["version"], same["unchanged"]) == (1, True)
    assert same["url"] == "/strategies/ko_pullback?unchanged=1"
    assert second["version"] == 2
    assert [item.version for item in store.versions("ko_pullback")] == [2, 1]
    assert "no new version was made" in client.get(same["url"]).text
    assert "Saved as version 1." in client.get(first["url"]).text
    record = dashboard.database.recent_actions()[0]
    assert (record.action, record.target, record.status) == ("strategies.save", "ko_pullback", "done")


def test_a_refused_save_stores_nothing_and_is_recorded(
    client: TestClient, token: dict[str, str], store: DefinitionStore, dashboard: Dashboard
) -> None:
    answer = _save(client, token, _draft(symbol=""))

    assert answer.status_code == 422
    assert "symbol" in _fields(answer)
    assert store.newest() == []
    assert dashboard.database.recent_actions()[0].status == "refused"


def test_a_new_strategy_does_not_become_a_version_of_another(
    client: TestClient, token: dict[str, str], store: DefinitionStore
) -> None:
    _save(client, token, _draft())

    answer = _save(client, token, _draft(symbol="PEP"))

    assert answer.status_code == 422
    assert "already a strategy ko_pullback" in _fields(answer)["definition.name"]
    assert len(store.versions("ko_pullback")) == 1


def test_names_that_cannot_be_used(
    client: TestClient,
    token: dict[str, str],
    store: DefinitionStore,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    (tmp_path / "by_code.py").write_text("", encoding="utf-8")
    monkeypatch.setattr(strategy_routes, "_IMPLEMENTATIONS", tmp_path)

    new = _save(client, token, _draft("new"))
    code = _save(client, token, _draft("by_code"))

    assert "used by the dashboard" in _fields(new)["definition.name"]
    assert "written as code" in _fields(code)["definition.name"]
    assert store.newest() == []


def test_a_copy_keeps_its_origin(client: TestClient, token: dict[str, str], store: DefinitionStore) -> None:
    _save(client, token, _draft(created_by="agent-1", batch="winter", note="first"))

    data = _page_data(client.get("/strategies/new?copy=ko_pullback").text)
    saved = _save(client, token, {**data["draft"], "copied_from": data["copied_from"]})

    assert data["draft"]["definition"]["name"] == "ko_pullback_copy"
    assert data["draft"]["note"] == ""
    assert data["draft"]["created_by"] == "operator"
    assert data["draft"]["batch"] == "winter"
    assert saved.status_code == 200
    copy = store.get("ko_pullback_copy")
    assert copy is not None
    assert copy.copied_from == "ko_pullback 1"
    assert "Copied from ko_pullback 1" in client.get("/strategies/ko_pullback_copy").text


@pytest.mark.parametrize("field", ["opened", "copied_from"])
def test_a_name_from_the_page_that_is_not_one(client: TestClient, token: dict[str, str], field: str) -> None:
    for wrong in (5, "../x", ["a"]):
        assert _save(client, token, _draft(**{field: wrong})).status_code == 400


def test_copying_from_what_is_not_there(client: TestClient, token: dict[str, str]) -> None:
    answer = _save(client, token, _draft(copied_from="gone"))

    assert answer.status_code == 422
    assert "no strategy gone" in answer.json()["message"].lower()


def test_versions_and_what_differs(client: TestClient, token: dict[str, str]) -> None:
    _save(client, token, _draft(note="the start"))
    changed = _draft(note="slower, and one more rule", opened="ko_pullback", batch="winter")
    long = changed["definition"]["long"]
    long["when"]["conditions"][1]["right"]["value"] = 5
    long["when"]["conditions"].append({"type": "rising", "value": {"type": "price"}, "days": 3})
    long["stop"] = {"type": "percent", "percent": 4}
    del long["close_after"]
    _save(client, token, changed)

    text = unescape(client.get("/strategies/ko_pullback").text)
    old = client.get("/strategies/ko_pullback?version=1")

    assert "slower, and one more rule" in text
    assert "the start" in text
    flat = " ".join(re.sub(r"<[^>]+>", " ", text).split())
    assert "Long \u203a Open when \u203a Conditions \u203a 2 \u203a Compared with \u203a Number: 10 \u2192 5" in flat
    assert "Conditions, added: the close has risen for 3 days" in flat
    assert "Long \u203a Stop-loss: 2 x ATR(14) \u2192 4%" in flat
    assert "Long \u203a Close after days: 10 \u2192 nothing" in flat
    assert "Batch of ideas: nothing \u2192 winter" in flat
    assert "This is version 1, not the newest" in old.text
    assert _page_data(old.text)["draft"]["definition"]["long"]["close_after"] == 10


def test_removing_the_first_condition_changes_only_that_one(store: DefinitionStore) -> None:
    before = _stored(_draft())
    shorter = _draft()
    del shorter["definition"]["long"]["when"]["conditions"][0]

    changes = changes_between(before, _stored(shorter))

    assert [(change.field.split()[-1], change.new) for change in changes] == [
        ("removed", "the close is above SMA(200)")
    ]


def test_long_lists_of_symbols_show_what_was_added_and_removed() -> None:
    before, after = _ranked(), _ranked()
    before["definition"]["symbols"] = [f"S{number}" for number in range(20)]
    after["definition"]["symbols"] = [f"S{number}" for number in range(1, 21)]

    changes = {change.field: change.new for change in changes_between(_stored(before), _stored(after))}

    assert changes == {"Symbols, added": "S20", "Symbols, removed": "S0"}


def test_a_version_that_can_no_longer_be_read_is_still_listed() -> None:
    old = StoredDefinition("x", 1, "single", "KO", "daily", {"name": "x", "long": {"when": {"type": "gone"}}})

    changes = changes_between(old, _stored(_draft("x")))

    assert changes[0].field == "Rules"


def _stored(values: dict[str, Any]) -> StoredDefinition:
    draft, problems = check_draft(values)
    assert draft is not None, problems
    return StoredDefinition(
        draft.definition.name,
        1,
        draft.definition.kind,
        draft.symbol,
        draft.schedule,
        draft.definition.model_dump(mode="json"),
    )


@pytest.mark.parametrize(
    "address",
    [
        "/strategies/nothing",
        "/strategies/Not-A-Name",
        "/strategies/ko_pullback?version=2",
        "/strategies/ko_pullback?version=abc",
        "/strategies/ko_pullback?version=" + "9" * 30,
        "/strategies/new?copy=nothing",
        "/strategies/new?copy=../x",
        "/strategies/new?template=nothing",
    ],
)
def test_addresses_that_are_not_there(client: TestClient, token: dict[str, str], address: str) -> None:
    _save(client, token, _draft())

    assert client.get(address).status_code == 404


# ── Starting a strategy ──────────────────────────────────────────────────


def test_the_choice_of_a_start(client: TestClient) -> None:
    text = client.get("/strategies/new").text

    assert "One symbol" in text
    assert "Ranked list" in text
    for template in TEMPLATES:
        assert f"/strategies/new?template={template.key}" in text


@pytest.mark.parametrize("kind", ["single", "ranked"])
def test_the_empty_form(client: TestClient, kind: str) -> None:
    text = client.get(f"/strategies/new?kind={kind}").text
    data = _page_data(text)

    assert data["fresh"] is True
    assert data["draft"] == {"definition": {"kind": kind}}
    assert data["schema"]["components"]["condition"]
    assert '<section id="rule-preview" class="card"></section>' in text
    assert text.index("builder.js") < text.index("rule-preview.js")
    assert text.index("price-chart.js") < text.index("builder.js")
    assert not re.search(r"<script(?![^>]*\b(src|type=\"application/json\"))", text)
    assert not re.search(r"\son[a-z]+=", text)


@pytest.mark.parametrize("template", TEMPLATES, ids=lambda item: item.key)
def test_every_template_is_complete_with_a_name_and_a_symbol(template: Any) -> None:
    draft = template_draft(template.key)
    assert draft is not None
    draft["definition"]["name"] = template.key
    if template.definition["kind"] == "ranked":
        draft["definition"]["symbols"] = ["KO", "PEP", "MCD"]
    else:
        draft["symbol"] = "KO"

    checked, problems = check_draft(draft)

    assert problems == []
    assert checked is not None


def test_a_template_opens_as_a_new_draft_and_stays_unchanged(client: TestClient) -> None:
    data = _page_data(client.get("/strategies/new?template=breakout").text)
    first = template_draft("breakout")
    assert first is not None
    first["definition"]["long"]["when"].clear()

    assert data["opened"] is None
    assert data["draft"]["definition"]["long"]["when"]["right"]["type"] == "ago"
    again = template_draft("breakout")
    assert again is not None
    assert again["definition"]["long"]["when"]
    assert template_draft("nothing") is None


def test_no_component_is_named_in_the_script() -> None:
    script = (Path(strategy_routes.__file__).parent / "static" / "builder.js").read_text(encoding="utf-8")
    schema = strategy_routes.components_schema()
    types = {item["type"] for group in schema["components"].values() for item in group}
    # These are also kinds of fields, names of events or ordinary words of a script.
    ordinary = {"number", "price", "open", "volume", "change"}

    named = {name for name in types - ordinary if re.search(rf"[\"']{name}[\"']", script)}

    assert named == set()


# ── Deleting ─────────────────────────────────────────────────────────────


def test_deleting_asks_first_and_keeps_the_versions(
    client: TestClient, token: dict[str, str], store: DefinitionStore, dashboard: Dashboard
) -> None:
    _save(client, token, _draft())
    htmx = {**token, "HX-Request": "true"}

    question = client.get("/strategies/ko_pullback/confirm-delete", headers={"HX-Request": "true"})
    unconfirmed = client.post("/strategies/ko_pullback/delete", headers=htmx)
    still_there = store.get("ko_pullback")
    done = client.post("/strategies/ko_pullback/delete", data={"confirmed": "yes"}, headers=htmx)
    again = client.post("/strategies/ko_pullback/delete", data={"confirmed": "yes"}, headers=htmx)

    assert "Its versions, its backtest runs and its releases stay" in question.text
    assert unconfirmed.status_code == 400
    assert still_there is not None
    assert done.status_code == 204
    assert done.headers["HX-Redirect"] == "/strategies?deleted=ko_pullback"
    assert again.status_code == 400
    assert "There is no strategy ko_pullback." in again.text
    assert "Deleted ko_pullback." in client.get(done.headers["HX-Redirect"]).text
    assert client.get("/strategies/ko_pullback").status_code == 404
    opened = client.get("/strategies/ko_pullback?version=1")
    assert "This strategy is deleted." in opened.text
    assert _page_data(opened.text)["opened"] is None
    assert dashboard.database.recent_actions()[0].action == "strategies.delete"


def test_saving_a_deleted_strategy_brings_it_back(
    client: TestClient, token: dict[str, str], store: DefinitionStore
) -> None:
    _save(client, token, _draft())
    store.delete("ko_pullback")

    answer = _save(client, token, _draft())

    assert answer.json()["version"] == 2
    assert "This strategy is deleted." not in client.get("/strategies/ko_pullback?version=1").text


def test_a_copy_of_a_deleted_version_names_no_origin(
    client: TestClient, token: dict[str, str], store: DefinitionStore
) -> None:
    _save(client, token, _draft())
    store.delete("ko_pullback")

    data = _page_data(client.get("/strategies/new?copy=ko_pullback&version=1").text)

    assert data["copied_from"] is None
    assert client.get("/strategies/new?copy=ko_pullback").status_code == 404


# ── Wishes ───────────────────────────────────────────────────────────────


def test_a_wish_is_saved_listed_and_marked_as_done(
    client: TestClient, token: dict[str, str], dashboard: Dashboard
) -> None:
    htmx = {**token, "HX-Request": "true"}

    saved = client.post("/strategies/wish", json={"text": "  a trailing stop ", "strategy": "ko"}, headers=token)
    listing = client.get("/strategies").text
    done = client.post("/strategies/wishes/1/done", headers=htmx)
    again = client.post("/strategies/wishes/1/done", headers=htmx)
    after = client.get("/strategies").text

    assert saved.json()["ok"] is True
    assert "a trailing stop" in listing
    assert "for ko" in listing
    assert "Mark as done" in listing
    assert done.status_code == 204
    assert done.headers["HX-Refresh"] == "true"
    assert again.status_code == 400
    assert "Mark as done" not in after
    assert "Done <time" in after
    assert dashboard.database.wishes()[0].text == "a trailing stop"


@pytest.mark.parametrize(
    ("body", "words"),
    [
        ({"text": "   "}, "Write what you want"),
        ({"text": 5}, "Write what you want"),
        ({}, "Write what you want"),
        ({"text": "x" * 2001}, "at most 2,000"),
        ({"text": "x", "strategy": "n" * 65}, "at most 64"),
    ],
)
def test_wishes_that_are_refused(
    client: TestClient, token: dict[str, str], dashboard: Dashboard, body: dict[str, Any], words: str
) -> None:
    answer = client.post("/strategies/wish", json=body, headers=token)

    assert answer.status_code == 422
    assert words in answer.json()["message"]
    assert dashboard.database.wishes() == []


def test_the_longest_wish(client: TestClient, token: dict[str, str]) -> None:
    assert client.post("/strategies/wish", json={"text": "x" * 2000}, headers=token).json()["ok"] is True


@pytest.mark.parametrize("number", ["0", "7", "99999999999999999999"])
def test_a_wish_that_is_not_there(client: TestClient, token: dict[str, str], number: str) -> None:
    answer = client.post(f"/strategies/wishes/{number}/done", headers={**token, "HX-Request": "true"})

    assert answer.status_code == 400


def test_the_wishes_table_is_added_to_a_database_that_has_none(dashboard: Dashboard) -> None:
    with closing(sqlite3.connect(dashboard.database.path)) as connection, connection:
        connection.execute("DROP TABLE wishes")

    reopened = type(dashboard.database)(dashboard.database.path)

    assert reopened.wishes() == []


# ── The page of the builder ──────────────────────────────────────────────


def test_save_stands_in_the_side_column_and_still_sends_the_form(client: TestClient, token: dict[str, str]) -> None:
    _save(client, token, _draft())

    text = client.get("/strategies/ko_pullback").text

    words = text.index('id="builder-words"')
    button = text.index('<button type="submit" form="builder-form" id="save-button"')
    assert text.index("</form>") < words < button < text.index('class="versions"')
    for part in ("builder-problems", "save-status", "wish-button"):
        assert words < text.index(f'id="{part}"') < text.index('class="versions"')


def test_a_problem_page_of_the_builder_has_no_form_and_no_script(
    client: TestClient, token: dict[str, str], store: DefinitionStore
) -> None:
    path = store._database
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"not a database" * 100)

    for address in ("/strategies/ko_pullback", "/strategies/new?copy=ko_pullback"):
        response = client.get(address)

        assert response.status_code == 200
        assert "cannot be read" in response.text
        assert 'id="builder-data"' not in response.text
        assert "builder.js" not in response.text
        assert 'id="save-button"' not in response.text


def test_a_version_that_can_no_longer_be_read_opens_in_the_builder(client: TestClient, store: DefinitionStore) -> None:
    definition = {"kind": "single", "name": "old", "long": {"when": {"type": "gone"}}}
    store.save(StoredDefinition("old", 0, "single", "KO", "daily", definition))

    response = client.get("/strategies/old")

    assert response.status_code == 200
    assert _page_data(response.text)["draft"]["definition"] == definition
