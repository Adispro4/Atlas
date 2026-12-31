"""The Settings page: what it shows, what its dialogs say, and what saving does (R31, R32, R55, R65, R66, R99, R103)."""

from __future__ import annotations

import html
import re
from typing import TYPE_CHECKING, Any

import pytest
import yaml
from fastapi.testclient import TestClient

from src.core.portfolio import Portfolio, PortfolioEntry, read_portfolio
from src.core.run_window import trading_lock
from src.dashboard import settings_view
from src.dashboard.actions import ActionFailed, ActionRefused
from src.dashboard.app import create_app
from src.dashboard.portfolio_file import to_text
from src.dashboard.settings import check_account, load_settings
from src.dashboard.settings_routes import _review_dialog
from tests.unit.dashboard.conftest import BASE_URL
from tests.unit.dashboard.trading_helpers import (
    held,
    live_comparison,
    live_state,
    sql,
    strategy,
    write_accounts,
    write_live,
)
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
        self.answer: LiveState = live_state(strategy("trend"), strategy("other", state="paused"))
        self.sent: list[str] = []
        self.fails: dict[str, Exception] = {}

    def state(self) -> LiveState:
        return self.answer

    def pause(self, name: str) -> str:
        if name in self.fails:
            raise self.fails[name]
        self.sent.append(name)
        self.answer = live_state(
            *[s.model_copy(update={"state": "paused"}) if s.name == name else s for s in self.answer.strategies]
        )
        return f"{name} is paused."


def _portfolio(**risk: Any) -> Portfolio:
    entries = {"trend": PortfolioEntry(weight=0.25), "other": PortfolioEntry(weight=0.123456)}
    limits = {"initial_equity": 100000, "daily_loss_limit": 5000, "max_currency_exposure_pct": None}
    return Portfolio(strategies=entries, risk=limits | risk)


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    write_accounts(tmp_path)
    (tmp_path / "config" / "portfolio_paper.yaml").write_text(to_text(_portfolio(), "paper"), encoding="utf-8")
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
def atlas(board: Dashboard) -> Iterator[_Client]:
    """A paper process that runs: ``trend`` is active and ``other`` paused."""
    client = _Client()
    board.trading["paper"].client = client  # type: ignore[assignment]
    with trading_lock("paper"):
        yield client


# ── Helpers ──────────────────────────────────────────────────────────────


def _fresh(board: Dashboard) -> None:
    board.trading["paper"]._last = None


def _page(web: TestClient, board: Dashboard, path: str = "/trading/paper/settings") -> str:
    _fresh(board)
    response = web.get(path)
    assert response.status_code == 200, response.text
    return response.text


def _words(text: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", text)))


def _tag(text: str, element: str) -> str:
    found = re.search(rf'<[^>]*\bid="{re.escape(element)}"[^>]*>', text)
    assert found is not None, element
    return found[0]


def _fields(text: str) -> list[tuple[str, str]]:
    """What a browser would send from the form of the page as it is."""
    form = re.search(r"<form[^>]*data-settings.*?</form>", text, re.DOTALL)
    assert form is not None, text
    sent = []
    for tag in re.findall(r"<input[^>]*>", form[0]):
        attributes = dict(re.findall(r'([\w-]+)="([^"]*)"', tag))
        bare = re.sub(r'="[^"]*"', "", tag)
        if "name" not in attributes or re.search(r"\bdisabled\b", bare):
            continue
        if attributes.get("type") in ("radio", "checkbox") and not re.search(r"\bchecked\b", bare):
            continue
        sent.append((attributes["name"], html.unescape(attributes.get("value", "on"))))
    return sent


def _form(web: TestClient, board: Dashboard, **changes: str) -> list[tuple[str, str]]:
    """The fields of the page, with *changes*. A name is written with ``__`` for ``-``."""
    fields = _fields(_page(web, board))
    wanted = {key.replace("__", "-"): value for key, value in changes.items()}
    sent = [(key, wanted.pop(key, value)) for key, value in fields]
    return sent + list(wanted.items())


def _check(web: TestClient, board: Dashboard, fields: list[tuple[str, str]]) -> str:
    _fresh(board)
    response = web.get("/trading/paper/settings/confirm/change", params=tuple(fields))  # type: ignore[arg-type]
    assert response.status_code == 200, response.text
    return response.text


def _post(
    web: TestClient, board: Dashboard, command: str, fields: list[tuple[str, str]], confirmed: str = "yes"
) -> tuple[int, str]:
    _fresh(board)
    data: dict[str, Any] = {}
    for key, value in [*fields, ("confirmed", confirmed)]:
        data.setdefault(key, []).append(value)
    response = web.post(f"/trading/paper/settings/{command}", data=data, headers={"X-Atlas-Token": board.token})
    return response.status_code, _words(response.text)


def _file(account: Account) -> Portfolio:
    assert account.portfolio_file is not None
    return read_portfolio(account.portfolio_file)


def _bytes(account: Account) -> bytes:
    assert account.portfolio_file is not None
    return account.portfolio_file.read_bytes()


def _pause_all(atlas: _Client) -> None:
    atlas.answer = live_state(strategy("trend", state="paused"), strategy("other", state="paused"))


# ── The page ─────────────────────────────────────────────────────────────


def test_the_page_shows_percent_limits_and_alerts(web: TestClient, board: Dashboard) -> None:
    page = _page(web, board)

    words = _words(page)
    assert 'value="25"' in _tag(page, "weight-trend")
    assert 'value="12.3456"' in _tag(page, "weight-other")
    assert "the weights add up to 37.3456%. 62.6544% is left" in words
    assert 'value="5000"' in _tag(page, "limit-daily_loss_limit")
    assert 'value=""' in _tag(page, "limit-max_currency_exposure_pct")
    assert "Daily loss limit" in words
    assert "daily_loss_limit" not in words
    assert "value that Atlas has built in counts" in words
    assert "KILL SWITCH (always on)" in words
    assert "disabled" in _tag(page, "send-kill_switch")
    assert "the strategies further up get it first" in words
    assert 'href="/trading/paper/settings" aria-current="page"' in page


def test_fields_of_what_is_not_paused_are_locked(web: TestClient, board: Dashboard, atlas: _Client) -> None:
    page = _page(web, board)

    assert "disabled" in _tag(page, "weight-trend")
    assert "disabled" in _tag(page, "drift-auto-trend")
    assert "disabled" not in _tag(page, "weight-other")
    assert "disabled" in _tag(page, "limit-daily_loss_limit")
    assert "disabled" not in _tag(page, "send-drift")
    words = _words(page)
    assert "trend: it is not paused." in words
    assert "Pause them" in words
    assert "data-locked='[\"trend\"]'" in _page(web, board, "/parts/trading/paper/settings")


@pytest.mark.parametrize("state", ["paused", "isolated", "disabled", "refused"])
def test_what_cannot_open_a_position_locks_nothing(
    web: TestClient, board: Dashboard, atlas: _Client, state: str
) -> None:
    atlas.answer = live_state(strategy("trend", state=state), strategy("other", state="paused"))

    page = _page(web, board)

    assert "disabled" not in _tag(page, "weight-trend")
    assert "disabled" not in _tag(page, "limit-daily_loss_limit")
    assert "Pause them" not in page


def test_a_process_that_does_not_answer_locks_everything(web: TestClient, board: Dashboard) -> None:
    with trading_lock("paper"):
        page = _page(web, board)

    assert "disabled" in _tag(page, "weight-trend")
    assert "So they cannot be paused from here." in _words(page)
    assert "Pause them" not in page


def test_a_stopped_atlas_locks_nothing(web: TestClient, board: Dashboard) -> None:
    page = _page(web, board)

    assert "disabled" not in _tag(page, "weight-trend")
    assert "Atlas is stopped, so everything can be changed." in _words(page)


def test_without_a_portfolio_file_there_are_no_fields(web: TestClient, board: Dashboard) -> None:
    page = _page(web, board, "/trading/live/settings")

    assert "stand in its config file" in _words(page)
    assert "data-settings" not in page


def test_a_limit_of_the_config_file_is_shown_and_locked(web: TestClient, board: Dashboard, account: Account) -> None:
    raw = yaml.safe_load(account.config_path.read_text(encoding="utf-8"))
    raw["risk"] = {"max_position_size": 40000}
    account.config_path.write_text(yaml.safe_dump(raw), encoding="utf-8")

    page = _page(web, board)

    tag = _tag(page, "limit-max_position_size")
    assert 'value="40000"' in tag
    assert "disabled" in tag
    assert "data-lock" not in tag
    assert "It stands in the config file of this account." in _words(page)


def test_text_from_the_files_is_escaped(web: TestClient, board: Dashboard, account: Account) -> None:
    assert account.portfolio_file is not None
    with board.database.config_change(
        who="<img src=x>", file=account.portfolio_file, what="<b>bad</b>", before="{", after="{"
    ):
        pass

    page = _page(web, board)

    assert "<img src=x>" not in page
    assert "<b>bad</b>" not in page
    assert "&lt;b&gt;bad&lt;/b&gt;" in page


# ── The round trip ───────────────────────────────────────────────────────


def test_an_untouched_form_changes_nothing(web: TestClient, board: Dashboard, account: Account) -> None:
    before = _bytes(account)
    fields = _form(web, board)

    asked = settings_view.proposal(board, "paper", fields)

    assert asked.after == asked.before
    assert repr(asked.after.risk) == repr(asked.before.risk), "100000 stays a whole number, and none stays none"
    assert asked.after.muted_events == asked.before.muted_events
    assert "Nothing was changed." in _check(web, board, fields)
    status, words = _post(web, board, "save", fields)
    assert (status, "Nothing was changed." in words) == (400, True)
    assert _bytes(account) == before


@pytest.mark.parametrize(
    ("typed", "weight"),
    [("7.3", 0.073), ("25 %", 0.25), (" 7.3% ", 0.073), (".5", 0.005), ("100", 1.0)],
)
def test_percent_becomes_an_exact_share(web: TestClient, board: Dashboard, typed: str, weight: float) -> None:
    fields = _form(web, board, weight__trend=typed, weight__other="0.0001")
    if weight == 1.0:
        fields = [(key, value) for key, value in fields if key not in ("weight-other",)]
        with pytest.raises(ActionRefused, match="add up to 112.3456%"):
            settings_view.proposal(board, "paper", fields)
        return

    asked = settings_view.proposal(board, "paper", fields)

    assert asked.after.strategies["trend"].weight == weight
    assert asked.after.strategies["other"].weight == 0.000001


@pytest.mark.parametrize(("typed", "amount"), [("78,000", 78000), ("78 000", 78000), ("78000.5", 78000.5)])
def test_thousands_separators_are_read(web: TestClient, board: Dashboard, typed: str, amount: float) -> None:
    asked = settings_view.proposal(board, "paper", _form(web, board, limit__initial_equity=typed))

    assert asked.after.risk["initial_equity"] == amount
    assert type(asked.after.risk["initial_equity"]) is type(amount)


@pytest.mark.parametrize(
    ("field", "typed", "words"),
    [
        ("limit__daily_loss_limit", "7,5", "Daily loss limit: this is not a clear number"),
        ("limit__daily_loss_limit", "1,23 456", "Daily loss limit: this is not a clear number"),
        ("limit__daily_loss_limit", "5000%", "Daily loss limit: this is not a clear number"),
        ("limit__daily_loss_limit", "", "Daily loss limit: the field is empty"),
        ("limit__daily_loss_limit", "1e5", "Daily loss limit: this is not a clear number"),
        ("limit__daily_loss_limit", "0", "cannot be saved. Daily loss limit"),
        ("limit__per_strategy_max_contracts", "1.5", "Most shares in one order: this must be a whole number"),
        ("limit__kill_switch_max_drawdown_pct", "101", "cannot be saved. Kill switch level"),
        ("weight__trend", "1,500", "Weight of trend: this is not a clear number"),
        ("weight__trend", "0", "The weight of trend must be more than 0%"),
        ("weight__trend", "101", "The weight of trend must be more than 0%"),
        ("weight__trend", "", "Weight of trend: this is not a clear number"),
        ("fall__trend", "12", "counts only if Atlas acts by itself"),
        ("drift__trend", "sell", "Choose for trend"),
    ],
)
def test_what_cannot_be_read_is_refused(
    web: TestClient, board: Dashboard, account: Account, field: str, typed: str, words: str
) -> None:
    before = _bytes(account)
    fields = _form(web, board, **{field: typed})

    assert words in _words(_check(web, board, fields))
    status, answer = _post(web, board, "save", fields)

    assert status == 400
    assert words in answer
    assert _bytes(account) == before


# ── The dialog ───────────────────────────────────────────────────────────


def test_the_dialog_names_each_change(web: TestClient, board: Dashboard) -> None:
    fields = _form(
        web,
        board,
        weight__trend="30",
        drift__trend="automatic",
        fall__trend="12",
        limit__max_currency_exposure_pct="50",
    )
    fields = [("order", "other"), ("order", "trend")] + [(k, v) for k, v in fields if k != "order"]
    fields = [(k, v) for k, v in fields if (k, v) != ("send", "drift")]

    dialog = _words(_check(web, board, fields))

    assert "Weight of trend: 25% before, 30% after." in dialog
    assert "Drift check of trend: only tells you before, acts by itself and pauses at a fall of 12% after." in dialog
    assert "The weights then add up to 42.3456%, which leaves 57.6544%." in dialog
    assert "Limit for each foreign currency: no limit before, 50% after." in dialog
    assert "Order of the strategies: trend, other before, other, trend after." in dialog
    assert "Alerts that are no longer sent: Strategy differs from its backtest." in dialog
    assert "This concerns trend and other." in dialog
    assert "Save" in dialog
    assert "LIVE" not in dialog


def test_a_change_of_order_and_alerts_concerns_nobody(web: TestClient, board: Dashboard, atlas: _Client) -> None:
    fields = [(k, v) for k, v in _form(web, board) if (k, v) != ("send", "drift") and k != "order"]
    fields += [("order", "other"), ("order", "trend")]

    dialog = _words(_check(web, board, fields))
    assert "No strategy has to be paused for this." in dialog
    status, words = _post(web, board, "save", fields)

    assert (status, "The change is saved." in words) == (200, True)
    saved = _file(board.trading["paper"].account)
    assert (list(saved.strategies), saved.muted_events) == (["other", "trend"], ["drift"])


def test_the_dialog_of_the_live_account_says_so(web: TestClient, board: Dashboard, account: Account) -> None:
    asked = settings_view.proposal(board, "paper", _form(web, board, weight__trend="30"))
    found = settings_view.review(board, "paper", asked)
    dialog = _review_dialog("live", "t", "Save", "/x", [], found)

    assert dialog.lines[0] == "This is the LIVE account. It trades real money."


def test_a_lower_weight_is_compared_with_what_is_held(
    web: TestClient, board: Dashboard, account: Account, atlas: _Client
) -> None:
    make_databases(account.state_db, account.audit_db, positions=0)
    holding = held("AAPL", "1000").model_copy(update={"currency": "GBP", "last_price": "30"})
    atlas.answer = live_state(strategy("trend", state="paused", positions=[holding]), strategy("other", state="paused"))

    over = _words(_check(web, board, _form(web, board, weight__trend="10")))
    within = _words(_check(web, board, _form(web, board, weight__trend="24.9", weight__other="1")))

    # The equity of the records is 101,234.56, and the position is worth 30,000 at its newest price.
    assert "A lower weight does not sell anything." in over
    assert "trend holds GBP 30,000.00, which is more than the GBP 10,123.46 that the new weight allows." in over
    assert "Nothing is sold, and no entry follows until the position is smaller." in over
    assert "trend holds GBP 30,000.00, which is more than the GBP 25,207.41" in within
    assert "other holds nothing now." in within


def test_what_is_not_known_is_said(web: TestClient, board: Dashboard) -> None:
    dialog = _words(_check(web, board, _form(web, board, weight__trend="10")))

    assert "Whether trend holds more than its new weight allows is not known" in dialog


def test_a_larger_loss_shows_both_amounts_and_needs_the_tick(
    web: TestClient, board: Dashboard, account: Account
) -> None:
    fields = _form(web, board, limit__daily_loss_limit="8,000")
    dialog = _check(web, board, fields)

    assert "This allows a larger loss than before." in _words(dialog)
    assert "In one day: GBP 5,000.00 before, GBP 8,000.00 after." in _words(dialog)
    assert "does not lift that halt" in _words(dialog)
    assert 'name="larger_loss" value="yes" required' in dialog

    before = _bytes(account)
    status, words = _post(web, board, "save", fields)
    assert (status, "larger loss than before. Confirm that as well." in words) == (400, True)
    assert _bytes(account) == before

    status, _words_of = _post(web, board, "save", [*fields, ("larger_loss", "yes")])
    assert status == 200
    assert _file(account).risk["daily_loss_limit"] == 8000


def test_the_price_limit_names_the_releases_that_then_open_nothing(
    web: TestClient, board: Dashboard, monkeypatch: pytest.MonkeyPatch
) -> None:
    def why(_store: Any, release: Any, config: Any) -> str | None:
        return "changed" if release.name == "trend" and config.risk.entry_collar_pct != 2.0 else None

    monkeypatch.setattr(settings_view, "why_no_entries", why)

    changed = _check(web, board, _form(web, board, limit__entry_collar_pct="3"))
    other = _check(web, board, _form(web, board, weight__trend="30"))

    assert "trend will open no new positions until checked again" in _words(changed)
    assert 'href="/trading/paper"' in changed
    assert "checked again" not in _words(other)


def test_a_stopped_atlas_names_the_strategies_that_will_start_paused(
    web: TestClient, board: Dashboard, account: Account
) -> None:
    make_databases(account.state_db, account.audit_db, positions=0)
    fields = _form(web, board, weight__trend="30")

    assert "none is paused at the next start" in _words(_check(web, board, fields))

    sql(
        account.state_db,
        "INSERT INTO strategy_state (strategy_name, current_state, transition_reason, last_transition_at) VALUES ('trend', 'paused', "
        "'graceful_shutdown', '2026-03-02T10:00:00+00:00')",
    )
    assert "At its next start it pauses trend" in _words(_check(web, board, fields))


def test_the_dialog_shows_what_is_in_the_way_and_offers_no_save(
    web: TestClient, board: Dashboard, atlas: _Client, account: Account
) -> None:
    before = _bytes(account)
    page_fields = _form(web, board)
    fields = [*[(k, v) for k, v in page_fields if k != "weight-trend"], ("weight-trend", "30")]

    dialog = _check(web, board, fields)
    status, words = _post(web, board, "save", fields)

    assert "It cannot be saved now." in _words(dialog)
    assert "trend: it is not paused." in _words(dialog)
    assert "account-command" not in dialog
    assert (status, "trend: It is not paused." in words) == (400, True)
    assert _bytes(account) == before


# ── Saving and undo ──────────────────────────────────────────────────────


def test_saving_while_paused_shows_apply(web: TestClient, board: Dashboard, account: Account, atlas: _Client) -> None:
    _pause_all(atlas)
    atlas.answer = live_state(
        strategy("trend", state="paused"), strategy("other", state="paused"), started_at="2026-01-01T00:00:00+00:00"
    )
    fields = _form(web, board, weight__trend="30")

    status, words = _post(web, board, "save", fields)

    assert (status, "The change is saved." in words) == (200, True)
    assert _file(account).strategies["trend"].weight == 0.3
    assert check_account(account.config_path).capital.strategy_weights["trend"] == 0.3
    state = _words(_page(web, board, "/parts/trading/paper/settings"))
    assert "Changes wait for a restart" in state
    assert "stay paused until you resume them" in state
    assert "Apply" in state
    history = _words(_page(web, board, "/parts/trading/paper/settings/history"))
    assert "Weight of trend: from 25% to 30%." in history
    action = board.database.recent_actions()[0]
    assert (action.action, action.status) == ("portfolio.change", "done")


def test_saving_needs_the_confirmation_and_the_version_of_the_page(
    web: TestClient, board: Dashboard, account: Account
) -> None:
    fields = _form(web, board, weight__trend="30")
    before = _bytes(account)

    status, words = _post(web, board, "save", fields, confirmed="")
    assert (status, "needs to be confirmed" in words) == (400, True)
    assert _bytes(account) == before

    assert account.portfolio_file is not None
    account.portfolio_file.write_text(to_text(_portfolio(daily_loss_limit=4000), "paper"), encoding="utf-8")
    status, words = _post(web, board, "save", fields)
    assert (status, "has changed since this page was loaded" in words) == (400, True)
    assert "has changed since" in _words(_check(web, board, fields))
    assert _file(account).strategies["trend"].weight == 0.25


def test_undo_shows_the_change_back_and_saves_it(web: TestClient, board: Dashboard, account: Account) -> None:
    assert _post(web, board, "save", _form(web, board, limit__daily_loss_limit="3000"))[0] == 200
    assert 'id="ask-settings-undo"' in _page(web, board)
    _fresh(board)
    dialog = web.get("/trading/paper/settings/confirm/undo").text

    assert "Daily loss limit: GBP 3,000.00 before, GBP 5,000.00 after." in _words(dialog)
    assert 'name="larger_loss"' in dialog
    stamp = re.search(r'name="stamp" value="([^"]+)"', dialog)
    assert stamp is not None

    status, words = _post(web, board, "undo", [("stamp", stamp[1])])
    assert (status, "Confirm that as well." in words) == (400, True)
    status, _answer = _post(web, board, "undo", [("stamp", stamp[1]), ("larger_loss", "yes")])

    assert status == 200
    assert _file(account) == _portfolio()
    assert board.database.recent_actions()[0].action == "portfolio.undo"
    status, words = _post(web, board, "undo", [("stamp", stamp[1]), ("larger_loss", "yes")])
    assert (status, "has changed since this page was loaded" in words) == (400, True)


def test_undo_of_nothing_is_not_offered(web: TestClient, board: Dashboard) -> None:
    assert "ask-settings-undo" not in _page(web, board)
    _fresh(board)
    assert "There is no change that can be undone" in web.get("/trading/paper/settings/confirm/undo").text


def test_an_added_strategy_cannot_be_undone_here(web: TestClient, board: Dashboard) -> None:
    file = board.portfolios["paper"]
    file.drop("other", file.read().stamp, "operator")

    page = _words(_page(web, board))

    assert "other was taken out." in page
    assert "Do the opposite on the trading page" in page
    assert "ask-settings-undo" not in page


def test_the_fields_are_reloaded_without_putting_back_what_was_typed(web: TestClient, board: Dashboard) -> None:
    page = _page(web, board)

    assert 'hx-get="/trading/paper/settings/form"' in page, "atlas.js keeps typed values only under /parts/"
    assert "data-settings" in _page(web, board, "/trading/paper/settings/form")


# ── Pausing ──────────────────────────────────────────────────────────────


def test_pause_them_asks_once_and_pauses_each(web: TestClient, board: Dashboard, atlas: _Client) -> None:
    atlas.answer = live_state(strategy("trend"), strategy("other"))
    _fresh(board)
    dialog = web.get("/trading/paper/settings/confirm/pause").text

    assert "trend, other" in _words(dialog)
    assert dialog.count('name="name"') == 2

    status, words = _post(web, board, "pause", [("name", "trend"), ("name", "other")])

    assert (status, atlas.sent) == (200, ["trend", "other"])
    assert "trend is paused." in words
    assert "other is paused." in words


@pytest.mark.parametrize("failure", [ActionRefused("No."), ActionFailed("No answer.")])
def test_one_that_cannot_be_paused_does_not_stop_the_others(
    web: TestClient, board: Dashboard, atlas: _Client, failure: Exception
) -> None:
    atlas.answer = live_state(strategy("trend"), strategy("other"))
    atlas.fails["trend"] = failure

    status, words = _post(web, board, "pause", [("name", "trend"), ("name", "other")])

    assert (status, atlas.sent) == (500, ["other"])
    assert f"Not paused: trend: {failure}" in words
    assert "Paused: other: other is paused." in words


def test_pause_of_no_strategy_is_refused(web: TestClient, board: Dashboard, atlas: _Client) -> None:
    assert _post(web, board, "pause", [])[0] == 400
    assert _post(web, board, "pause", [("name", "../x")])[0] == 400
    assert atlas.sent == []


def test_nothing_is_saved_without_the_token_of_the_page(web: TestClient, board: Dashboard, account: Account) -> None:
    before = _bytes(account)
    for command in ("save", "undo", "pause"):
        assert web.post(f"/trading/paper/settings/{command}", data={"confirmed": "yes"}).status_code == 403
    assert _bytes(account) == before


def test_an_unknown_account_or_dialog_is_not_found(web: TestClient) -> None:
    assert web.get("/trading/nobody/settings").status_code == 404
    assert web.get("/trading/paper/settings/confirm/nothing").status_code == 404


# ── The live account: the smaller size at the start (R81) ────────────────

_STARTS = "{weight: 0.1, start_share: 0.5, matching_trades: 3}"
_CONFIRMED = "{weight: 0.1, start_share: 0.5, matching_trades: 3, full_weight_release: real-1}"


def _live_web(root: Path, entry: str) -> tuple[TestClient, Dashboard]:
    write_live(root, entry)
    web = TestClient(create_app(load_settings(root / "config" / "dashboard.yaml")), base_url=BASE_URL)
    board: Dashboard = web.app.state.dashboard  # type: ignore[attr-defined]
    return web, board


@pytest.mark.parametrize(
    ("entry", "small"), [(_STARTS, True), (_CONFIRMED, False), ("{weight: 0.1, start_share: 1}", False)]
)
def test_the_live_settings_say_what_a_small_start_trades(workspace: Path, entry: str, small: bool) -> None:
    web, _board = _live_web(workspace, entry)

    text = web.get("/trading/live/settings").text

    assert 'name="weight-real" value="10"' in text
    assert ("At its start size it trades 5.00% now." in text) == small


def test_saving_another_weight_keeps_how_a_strategy_starts(workspace: Path) -> None:
    web, board = _live_web(workspace, _CONFIRMED)
    stamp = board.portfolios["live"].read().stamp

    response = web.post(
        "/trading/live/settings/save",
        data={"stamp": stamp, "weight-real": "8", "confirmed": "yes"},
        headers={"X-Atlas-Token": board.token},
    )

    assert response.status_code == 200, response.text
    assert board.portfolios["live"].read().portfolio.strategies["real"] == PortfolioEntry(
        weight=0.08, start_share=0.5, matching_trades=3, full_weight_release="real-1"
    )


def test_taking_back_the_full_weight_is_said_in_the_review_and_the_history(workspace: Path) -> None:
    web, board = _live_web(workspace, _STARTS)
    file = board.portfolios["live"]
    live_comparison(board.database, 3)
    file.use_full_weight(
        "real",
        "real-1",
        file.read().stamp,
        "operator",
        dashboard_db=board.database.path,
        not_paused=lambda _: {},
    )

    history = settings_view.history(board, "live")
    review = settings_view.review(board, "live", settings_view.undone(board, "live"))

    assert history is not None
    assert history.entries[0].lines == ["Size at the start of real: the full weight is confirmed for release real-1."]
    assert any("would start with a smaller size again" in line for line in review.lines)
    assert web.get("/trading/live/settings").status_code == 200
