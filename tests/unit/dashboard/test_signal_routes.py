"""The signals that would differ on the comparison page, and the download on the Data page."""

from __future__ import annotations

import html
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from src.core.definitions import DefinitionStore
from src.dashboard import preview_routes
from src.strategy.building import save_draft
from src.strategy.definition import read_draft
from tests.unit.dashboard.test_data_pages import make_bars, store_bars
from tests.unit.strategy.built import CLOSE, above, number, ranked, side, single


if TYPE_CHECKING:
    from fastapi.testclient import TestClient
    from httpx import Response

    from src.dashboard.rendering import Dashboard


_COMPARE = "/data/compare?symbol=AAA&bar_size=1+day&sec_type=STK&first=ibkr&second=yahoo"
_SIGNALS = "/data/compare/signals"
_CHOSEN = {"symbol": "AAA", "first": "ibkr", "second": "yahoo", "strategy": "cross"}


def _registry(dashboard: Dashboard) -> Path:
    return Path(dashboard.settings.research.storage.strategy_registry_db).resolve()


def _save(dashboard: Dashboard, values: dict[str, Any], workspace: Path) -> None:
    implementations = workspace / "src" / "strategy" / "implementations"
    implementations.mkdir(parents=True, exist_ok=True)
    for name in ("built_single", "built_ranked"):
        (implementations / f"{name}.py").write_text("", encoding="utf-8")
    save_draft(read_draft(values), DefinitionStore(_registry(dashboard)), implementations=implementations)


@pytest.fixture
def stored(workspace: Path, dashboard: Dashboard) -> Path:
    """AAA from two providers that differ on one day, a strategy on it, and one on another symbol."""
    store_bars(workspace, "AAA", make_bars([99.0, 101.0, 99.0, 102.0]))
    store_bars(workspace, "AAA", make_bars([99.0, 99.5, 99.0, 102.0]), provider="yahoo")
    buys = side(above(CLOSE, number(100)))
    _save(dashboard, {"symbol": "AAA", "definition": single("cross", long=buys)}, workspace)
    _save(dashboard, {"symbol": "BBB", "definition": single("elsewhere", long=buys)}, workspace)
    _save(dashboard, {"definition": ranked("ranks", symbols=["AAA", "BBB", "CCC"])}, workspace)
    return workspace


def post(client: TestClient, dashboard: Dashboard, values: dict[str, str]) -> Response:
    return client.post(_SIGNALS, data=values, headers={"X-Atlas-Token": dashboard.token, "HX-Request": "true"})


def words(response: Response) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", response.text)).split())


def test_the_comparison_offers_the_strategies_that_use_the_symbol(client: TestClient, stored: Path) -> None:
    page = client.get(_COMPARE).text

    assert re.findall(r'<option value="([a-z]+)">', page.split('name="strategy"')[1].split("</select>")[0]) == [
        "cross",
        "ranks",
    ]
    assert 'hx-post="/data/compare/signals"' in page


def test_the_comparison_without_such_a_strategy_says_so(client: TestClient, workspace: Path) -> None:
    store_bars(workspace, "AAA", make_bars([1.0, 2.0]))
    store_bars(workspace, "AAA", make_bars([1.0, 2.0]), provider="yahoo")

    page = client.get(_COMPARE).text

    assert "No saved strategy uses AAA." in page
    assert "Compare signals" not in page


def test_other_bar_sizes_have_no_signals(client: TestClient, workspace: Path) -> None:
    for provider in ("ibkr", "yahoo"):
        store_bars(workspace, "AAA", make_bars([1.0, 2.0]), provider=provider, bar_size="5 mins")

    page = client.get(_COMPARE.replace("1+day", "5+mins")).text

    assert "Signals that would have differed" not in page


def test_the_days_that_differ_come_from_research_py(client: TestClient, dashboard: Dashboard, stored: Path) -> None:
    response = post(client, dashboard, _CHOSEN)

    assert response.status_code == 200
    text = words(response)
    assert "On 1 of 4 days the rule to buy would have differed." in text
    assert "3 Mar 2026 ibkr 101 99.5" in text
    assert "cross, version 1, from 2 Mar 2026 to 5 Mar 2026." in text


def test_a_refusal_of_the_command_is_shown_in_words(client: TestClient, dashboard: Dashboard, stored: Path) -> None:
    response = post(client, dashboard, _CHOSEN | {"strategy": "ranks"})

    assert response.status_code == 200
    assert "There are no stored daily prices of BBB, CCC from ibkr." in words(response)


@pytest.mark.parametrize("strategy", ["elsewhere", "gone", "", "--config=x"])
def test_only_a_strategy_that_uses_the_symbol_is_run(
    client: TestClient, dashboard: Dashboard, stored: Path, strategy: str
) -> None:
    response = post(client, dashboard, _CHOSEN | {"strategy": strategy})

    assert "Choose a strategy that uses AAA." in words(response)


@pytest.mark.parametrize("changes", [{"second": "ibkr"}, {"second": "nobody"}, {"symbol": "ZZZ"}])
def test_two_stored_series_are_needed(
    client: TestClient, dashboard: Dashboard, stored: Path, changes: dict[str, str]
) -> None:
    assert post(client, dashboard, _CHOSEN | changes).status_code == 404


def test_it_needs_the_token_of_the_page(client: TestClient, stored: Path) -> None:
    assert client.post(_SIGNALS, data=_CHOSEN).status_code == 403


def test_one_calculation_runs_at_a_time(client: TestClient, dashboard: Dashboard, stored: Path) -> None:
    assert preview_routes._running.acquire(blocking=False)
    try:
        response = post(client, dashboard, _CHOSEN)
    finally:
        preview_routes._running.release()

    assert "is being made. Try again in a moment." in words(response)


def test_a_process_that_takes_too_long_is_said(
    client: TestClient, dashboard: Dashboard, stored: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(preview_routes, "_SCRIPT", stored / "slow.py")
    (stored / "slow.py").write_text("import time\ntime.sleep(60)\n", encoding="utf-8")
    monkeypatch.setattr(preview_routes, "_TIMEOUT_SECONDS", 1.0)

    response = post(client, dashboard, _CHOSEN)

    assert "The comparison took more than 1 seconds and was stopped." in words(response)
    assert preview_routes._running.acquire(blocking=False), "the lock is free again"
    preview_routes._running.release()


# ── The download on the Data page ────────────────────────────────────────


def test_the_data_page_offers_a_download_also_without_any_prices(client: TestClient) -> None:
    page = client.get("/data").text

    assert "Download from IBKR" in page
    assert 'hx-get="/data/confirm/download?what=prices"' in page
    assert 'id="queued"' in page


def test_a_download_from_the_data_page_is_confirmed_and_queued(client: TestClient, dashboard: Dashboard) -> None:
    dialog = client.get("/data/confirm/download?what=prices&symbols=spy,+qqq&start=2025-01-01&page=data")

    assert "SPY, QQQ from IBKR, from 1 January 2025" in dialog.text
    assert "TWS or IB Gateway" in dialog.text
    assert 'name="page" value="data"' in dialog.text
    sent = {"symbols": "SPY,QQQ", "start": "20250101", "page": "data", "confirmed": "yes"}
    queued = client.post(
        "/backtests/download", data=sent, headers={"X-Atlas-Token": dashboard.token, "HX-Request": "true"}
    )
    assert "reload this page" in queued.text
    [job] = client.app.state.jobs.queued()  # type: ignore[attr-defined]
    assert job.arguments[1:] == ("download", "--symbols=SPY,QQQ", "--start=20250101")


def test_exchange_rates_are_offered_with_their_own_dialog(client: TestClient) -> None:
    dialog = client.get("/data/confirm/download?what=rates&start=2010-01-01")

    assert dialog.status_code == 200
    assert "/backtests/rates" in dialog.text


@pytest.mark.parametrize(
    "query",
    ["what=prices&symbols=&start=2025-01-01", "what=prices&symbols=--x&start=2025-01-01",
     "what=prices&symbols=SPY&start=", "what=prices&symbols=SPY&start=2999-01-01", "what=rates&start=nonsense"],
)  # fmt: skip
def test_a_download_that_the_form_would_refuse_is_refused_here_too(client: TestClient, query: str) -> None:
    assert client.get(f"/data/confirm/download?{query}").status_code == 400


def test_the_list_links_to_the_comparison_where_another_provider_has_the_series(
    client: TestClient, workspace: Path
) -> None:
    for provider in ("ibkr", "yahoo"):
        store_bars(workspace, "AAA", make_bars([1.0, 2.0]), provider=provider)
    store_bars(workspace, "BBB", make_bars([1.0, 2.0]))

    rows = client.get("/data").text.split("<tbody>")[1].split("</tr>")

    of = {symbol: [row for row in rows if f">{symbol}</a>" in row] for symbol in ("AAA", "BBB")}
    assert "Compare with yahoo" in of["AAA"][0]
    assert "Compare with ibkr" in of["AAA"][1]
    assert "Compare with" not in of["BBB"][0]
