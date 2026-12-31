"""The backtest form and the days that are kept aside, the provider of the prices and the idea (R70, R87, R90)."""

from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING, Any

import pytest
import yaml
from fastapi.testclient import TestClient

from src.backtest.sessions import sessions_of
from src.core.definitions import DefinitionStore
from src.core.markets import LONDON, US
from src.core.research_store import ResearchPeriods, first_unseen_day
from src.dashboard.app import create_app
from src.dashboard.settings import load_settings
from src.data.historical.parquet_store import ParquetStore
from src.data.historical.providers import provider_root
from src.strategy.building import save_draft
from src.strategy.definition import read_draft
from tests.unit.dashboard.test_backtest_routes import (
    _today,  # noqa: F401 - the fixed day, for every test here
    build,
    built_run,
    folder,  # noqa: F401 - fixtures
    form,
    post,
    queued,
    request_of,
    settings,  # noqa: F401
    text_of,
)
from tests.unit.dashboard.workspace import write_yaml
from tests.unit.strategy.built import CLOSE, above, number, ranked, side, single


if TYPE_CHECKING:
    from src.dashboard.rendering import Dashboard
    from tests.unit.backtest.test_strategy_runs import Folder


_CHECK = "/parts/backtests/check"
_START = date(2026, 2, 2)
_NEWEST = date(2026, 3, 13)
"""The last session before the fixed day of these tests."""

DIP = {"name": "dip", "shown": "dip", "version": "1"}


def day(value: date) -> str:
    return f"{value.day} {value:%b %Y}"


def expected_day() -> date:
    """What the first run from ``_START`` keeps the days from, by the rule of the backtest itself."""
    return first_unseen_day(sessions_of(US, _START, _NEWEST), 0.3)


def keep_from(folder: Folder, name: str, first: date) -> None:  # noqa: F811
    ResearchPeriods(folder.database).set(name, first)


def import_bars(folder: Folder, symbol: str, provider: str = "yahoo") -> None:  # noqa: F811
    bars = folder.store.read(symbol, "STK", "1 day")
    assert bars is not None
    ParquetStore(provider_root(folder.root / "historical", provider)).write(bars, symbol, "STK", "1 day")


def period_of(text: str) -> str:
    return text.split('<p id="period-note" hx-swap-oob="true">')[1].split("</p>")[0]


def error_of(text: str, field: str) -> str:
    return text.split(f'<p id="error-{field}" class="field-error" hx-swap-oob="true">')[1].split("</p>")[0]


# ── The days that are kept aside ─────────────────────────────────────────


def test_the_form_says_before_the_start_what_is_tested_and_what_is_kept_aside(
    client: TestClient,
    dashboard: Dashboard,
    folder: Folder,  # noqa: F811
) -> None:
    build(folder)
    unseen = expected_day()
    before = max(d for d in sessions_of(US, _START, _NEWEST) if d < unseen)

    said = period_of(post(client, dashboard, _CHECK, form(DIP)).text)

    assert said == (
        f"Tests {day(_START)} to {day(before)}. The days from {day(unseen)} are kept aside for the check on "
        "unseen data. That day is fixed at the first test."
    )
    assert ResearchPeriods(folder.database).unseen_from("dip") is None, "looking at the form fixes nothing"


def test_the_day_is_the_one_that_the_run_then_keeps(
    client: TestClient,
    dashboard: Dashboard,
    folder: Folder,  # noqa: F811
) -> None:
    build(folder)
    said = period_of(post(client, dashboard, _CHECK, form(DIP)).text)
    assert post(client, dashboard, "/backtests/start", form(DIP)).status_code == 204
    wanted = request_of(queued(client)[0])
    assert wanted.develop
    assert wanted.provider == "ibkr"

    run_id = built_run(folder, develop=True)

    unseen = ResearchPeriods(folder.database).unseen_from("dip")
    assert unseen is not None
    assert f"from {day(unseen)} are kept aside" in said
    [(last,)] = folder.rows("SELECT last_day FROM backtest_runs WHERE run_id = ?", run_id)
    assert date.fromisoformat(last[:10]) < unseen
    assert f"to {day(date.fromisoformat(last[:10]))}." in said


def test_a_day_that_is_set_already_counts_and_of_several_the_earliest(
    client: TestClient,
    dashboard: Dashboard,
    folder: Folder,  # noqa: F811
) -> None:
    build(folder)
    build(folder, "rise", "BBB")
    keep_from(folder, "dip", date(2026, 3, 9))

    only = period_of(post(client, dashboard, _CHECK, form(DIP)).text)

    assert f"from {day(date(2026, 3, 9))} are kept aside" in only
    assert "fixed at the first test" not in only
    keep_from(folder, "rise", date(2026, 2, 18))
    both = post(client, dashboard, _CHECK, form(DIP, {"name": "rise", "shown": "rise", "version": "1"}))
    assert f"to {day(date(2026, 2, 17))}. The days from {day(date(2026, 2, 18))}" in period_of(both.text)


def test_a_strategy_without_a_day_of_its_own_takes_the_earlier_of_both(
    client: TestClient,
    dashboard: Dashboard,
    folder: Folder,  # noqa: F811
) -> None:
    build(folder)
    build(folder, "rise", "BBB")
    keep_from(folder, "dip", _NEWEST)

    said = period_of(post(client, dashboard, _CHECK, form(DIP, {"name": "rise", "shown": "rise", "version": "1"})).text)

    assert f"from {day(expected_day())} are kept aside" in said
    assert "fixed at the first test" in said


@pytest.mark.parametrize(
    ("changes", "field", "words"),
    [
        ({"start": "2026-02-20"}, "start", "Choose an earlier first day."),
        ({"start": "2026-03-02"}, "start", "Choose an earlier first day."),
        ({"end": "2026-02-20"}, "end", "Choose an earlier last day, or leave it empty."),
    ],
)
def test_a_day_among_those_kept_aside_is_refused_beside_its_field(
    client: TestClient,
    dashboard: Dashboard,
    folder: Folder,  # noqa: F811
    changes: dict[str, str],
    field: str,
    words: str,
) -> None:
    build(folder)
    keep_from(folder, "dip", date(2026, 2, 20))

    response = post(client, dashboard, "/backtests/start", form(DIP, **changes))

    assert response.status_code == 200
    assert words in error_of(response.text, field)
    assert "20 Feb 2026 are kept aside" in error_of(response.text, field)
    assert queued(client) == []


def test_the_last_day_before_those_kept_aside_may_be_asked_for(
    client: TestClient,
    dashboard: Dashboard,
    folder: Folder,  # noqa: F811
) -> None:
    build(folder)
    keep_from(folder, "dip", date(2026, 2, 20))

    assert post(client, dashboard, "/backtests/start", form(DIP, end="2026-02-19")).status_code == 204


def test_too_few_days_to_keep_a_part_of_them_aside_are_said(
    client: TestClient,
    dashboard: Dashboard,
    folder: Folder,  # noqa: F811
) -> None:
    build(folder)

    response = post(client, dashboard, "/backtests/start", form(DIP, start=_NEWEST.isoformat()))

    assert "too few to keep 30% of them aside" in error_of(response.text, "start")
    assert queued(client) == []


def test_without_prices_no_day_is_promised(
    client: TestClient,
    dashboard: Dashboard,
    folder: Folder,  # noqa: F811
) -> None:
    build(folder, "far", "CCC")

    response = post(client, dashboard, _CHECK, form({"name": "far", "shown": "far", "version": "1"}))

    assert period_of(response.text) == ""
    assert "CCC: no daily prices stored. Download them first." in text_of(response)


# ── Where the prices come from ───────────────────────────────────────────


def test_the_choice_of_a_provider_is_hidden_while_there_is_only_ibkr(
    client: TestClient,
    dashboard: Dashboard,
    folder: Folder,  # noqa: F811
) -> None:
    build(folder)

    page = client.get("/backtests/new?strategy=dip").text

    assert 'id="provider-field" class="field" hidden' in page
    assert 'name="provider"' not in page


def test_a_provider_is_offered_only_if_it_has_every_symbol(
    client: TestClient,
    dashboard: Dashboard,
    folder: Folder,  # noqa: F811
) -> None:
    build(folder)
    build(folder, "rise", "BBB")
    import_bars(folder, "AAA")
    rise = {"name": "rise", "shown": "rise", "version": "1"}

    one = post(client, dashboard, _CHECK, form(DIP)).text
    both = post(client, dashboard, _CHECK, form(DIP, rise)).text

    assert '<option value="ibkr" selected>IBKR</option><option value="yahoo">yahoo</option>' in one
    assert 'name="provider"' not in both


def test_the_prices_of_the_chosen_provider_are_checked_and_sent(
    client: TestClient,
    dashboard: Dashboard,
    folder: Folder,  # noqa: F811
) -> None:
    build(folder)
    import_bars(folder, "AAA")
    values = form(DIP, provider="yahoo")

    response = post(client, dashboard, "/backtests/start", values)

    assert response.status_code == 204, response.text
    assert request_of(queued(client)[0]).provider == "yahoo"


def test_a_provider_without_the_prices_of_a_symbol_offers_no_download(
    client: TestClient,
    dashboard: Dashboard,
    folder: Folder,  # noqa: F811
) -> None:
    build(folder, "rise", "BBB")
    import_bars(folder, "AAA")
    values = form({"name": "rise", "shown": "rise", "version": "1"}, provider="yahoo")

    response = post(client, dashboard, "/backtests/start", values)

    text = text_of(response)
    assert "BBB: no daily prices stored from yahoo. Import them first." in text
    assert "Download these prices" not in text
    assert queued(client) == []


@pytest.mark.parametrize("provider", ["nobody", "../x"])
def test_an_unknown_provider_is_refused_beside_the_field(
    client: TestClient,
    dashboard: Dashboard,
    folder: Folder,  # noqa: F811
    provider: str,
) -> None:
    build(folder)

    response = post(client, dashboard, "/backtests/start", form(DIP, provider=provider))

    assert response.status_code == 200
    assert f"There are no stored prices from {provider}." in text_of(response)
    assert queued(client) == []


# ── Run again ────────────────────────────────────────────────────────────


def test_run_again_fills_the_provider_of_the_run(
    client: TestClient,
    folder: Folder,  # noqa: F811
) -> None:
    build(folder)
    import_bars(folder, "AAA")
    run_id = built_run(folder, develop=True, provider="yahoo")

    page = client.get(f"/backtests/new?run={run_id}").text

    assert '<option value="yahoo" selected>yahoo</option>' in page
    assert "went up to" not in page


def test_run_again_of_a_run_over_the_whole_period_says_that_the_new_one_stops_earlier(
    client: TestClient,
    folder: Folder,  # noqa: F811
) -> None:
    build(folder)
    run_id = built_run(folder)

    page = client.get(f"/backtests/new?run={run_id}").text

    assert f"The run that this is filled from went up to {day(_NEWEST)}. The new run stops earlier" in page


def test_run_again_leaves_out_a_last_day_that_the_new_run_cannot_reach(
    client: TestClient,
    folder: Folder,  # noqa: F811
) -> None:
    build(folder)
    run_id = built_run(folder, end="2026-03-12")

    page = client.get(f"/backtests/new?run={run_id}").text

    assert 'name="end" type="date" value=""' in page
    assert "The new run stops earlier" in page


# ── The idea ─────────────────────────────────────────────────────────────


def test_a_strategy_without_an_idea_gets_a_hint_with_a_link(
    client: TestClient,
    dashboard: Dashboard,
    folder: Folder,  # noqa: F811
) -> None:
    build(folder)
    draft = read_draft(
        {"symbol": "AAA", "definition": single("thought", long=side(above(CLOSE, number(0)))), "idea": "Trend."}
    )
    save_draft(draft, DefinitionStore(folder.database), implementations=folder.implementations)

    without = post(client, dashboard, _CHECK, form(DIP)).text
    with_one = post(client, dashboard, _CHECK, form({"name": "thought", "shown": "thought", "version": "1"})).text

    assert "has no idea saved" in without
    assert '<a href="/strategies/dip">Add it in the builder</a>' in without
    assert "has no idea saved" not in with_one
    assert post(client, dashboard, "/backtests/start", form(DIP)).status_code == 204, "a hint refuses nothing"


def test_the_whole_request_of_the_form(
    client: TestClient,
    dashboard: Dashboard,
    folder: Folder,  # noqa: F811
) -> None:
    build(folder)

    post(client, dashboard, "/backtests/start", form(DIP))

    wanted: Any = request_of(queued(client)[0])
    assert (wanted.develop, wanted.provider, wanted.created_by, wanted.unseen_from) == (True, "ibkr", "operator", None)


# ── London and the base currency ─────────────────────────────────────────


def _with_london(folder: Folder, base: str = "GBP") -> tuple[TestClient, Dashboard]:  # noqa: F811
    """A dashboard whose research config lists ``LDN``, a fund in London, and has its prices."""
    path = folder.root / "config" / "config.yaml"
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    raw["execution"] = {"listings": {"LDN": {"primary_exchange": "LSEETF", "currency": "GBP", "market": "LONDON"}}}
    raw["risk"] = {"base_currency": base}
    write_yaml(path, raw)
    folder.bars("LDN", market=LONDON)
    app = create_app(load_settings(folder.root / "config" / "dashboard.yaml"))
    return TestClient(app, base_url="http://127.0.0.1:8420"), app.state.dashboard


def _page_of(client: TestClient, strategy: str) -> str:
    return text_of(client.get(f"/backtests/new?strategy={strategy}"))


def test_the_costs_are_those_of_the_market_of_the_strategy(folder: Folder) -> None:  # noqa: F811
    client, _ = _with_london(folder)
    build(folder, "us", "AAA")
    build(folder, "uk", "LDN")

    american = _page_of(client, "us")
    british = _page_of(client, "uk")

    assert "0.005 per share, at least 1, at most 0.5% of the value" in american
    assert "London" not in american
    assert "Commission for each order in London, listed in GBP" in british
    assert "0.05% of the value of an order, at least 3 GBP, with no maximum" in british
    assert "per share" not in british


def test_two_strategies_of_two_markets_show_both_costs(folder: Folder) -> None:  # noqa: F811
    client, dashboard = _with_london(folder)
    build(folder, "us", "AAA")
    build(folder, "uk", "LDN")
    rows = [{"name": name, "shown": name, "version": "1"} for name in ("us", "uk")]

    response = post(client, dashboard, _CHECK, form(*rows))

    assert "Commission for each order in New York" in response.text
    assert "Commission for each order in London, listed in GBP" in response.text
    assert 'id="cost-facts" class="facts" hx-swap-oob="true"' in response.text
    assert 'id="info-0" class="row-info" hx-swap-oob="true"' in response.text
    assert 'id="provider-field" class="field" hx-swap-oob="true"' in response.text
    assert "&#34;true" not in response.text
    assert "A backtest refuses" not in response.text


def test_a_strategy_of_two_markets_is_refused_before_the_start(folder: Folder) -> None:  # noqa: F811
    client, dashboard = _with_london(folder)
    definition = ranked("both", symbols=["AAA", "LDN"], hold=1)
    save_draft(
        read_draft({"definition": definition}),
        DefinitionStore(folder.database),
        implementations=folder.implementations,
    )

    response = post(client, dashboard, "/backtests/start", form({"name": "both", "shown": "both", "version": "1"}))

    assert "both trades symbols from London and New York, which open at different times." in response.text
    assert queued(client) == []


def test_a_strategy_may_read_a_symbol_of_another_market(folder: Folder) -> None:  # noqa: F811
    """Its costs are those of the market in which it trades, and so are its days."""
    client, dashboard = _with_london(folder)
    build(folder, "alone", "AAA")
    definition = single("reader", long=side(above(CLOSE | {"symbol": "LDN"}, number(100))))
    save_draft(
        read_draft({"definition": definition, "symbol": "AAA"}),
        DefinitionStore(folder.database),
        implementations=folder.implementations,
    )

    def period(name: str) -> str:
        response = post(client, dashboard, _CHECK, form({"name": name, "shown": name, "version": "1"}))
        assert "open at different times" not in response.text
        assert "0.005 per share" in (page := _page_of(client, name))
        assert "London" not in page
        return period_of(response.text)

    assert period("reader") == period("alone") != ""
    response = post(client, dashboard, "/backtests/start", form({"name": "reader", "shown": "reader", "version": "1"}))
    assert response.status_code < 400
    assert len(queued(client)) == 1


def test_the_days_kept_aside_count_the_sessions_of_london(folder: Folder) -> None:  # noqa: F811
    client, dashboard = _with_london(folder)
    build(folder, "uk", "LDN")
    days = sessions_of(LONDON, _START, _NEWEST)
    unseen = first_unseen_day(days, 0.3)
    assert unseen != expected_day()  # New York was closed on 16 February

    response = post(client, dashboard, _CHECK, form({"name": "uk", "shown": "uk", "version": "1"}))

    assert f"from {day(unseen)} are kept aside" in period_of(response.text)


@pytest.mark.parametrize("base", ["GBP", "USD"])
def test_the_starting_money_is_in_the_base_currency(folder: Folder, base: str) -> None:  # noqa: F811
    client, _ = _with_london(folder, base)
    build(folder)

    text = _page_of(client, "")

    assert f"Starting money in {base}" in text
    assert f"the amount of the config, {base} 100,000." in text
    assert "Choose a strategy to see the commission" in text


def test_run_again_does_not_take_over_an_amount_of_another_currency(
    client: TestClient,
    folder: Folder,  # noqa: F811
) -> None:
    build(folder)
    run_id = built_run(folder, initial_equity=25000)
    assert 'value="25000"' in client.get(f"/backtests/new?run={run_id}").text

    other, _ = _with_london(folder, "USD")
    page = other.get(f"/backtests/new?run={run_id}")

    assert 'value="25000"' not in page.text
    assert "counted in GBP, so its amount is not filled in." in text_of(page)
