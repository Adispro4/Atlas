"""The Data page: the list of stored prices, one series, its bars and the comparison of providers."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

import numpy as np
import pandas as pd
import pytest

from src.core.config import ExecutionConfig
from src.core.markets import LONDON, US
from src.dashboard import data_routes
from src.dashboard.price_data import PriceData, sessions
from src.data.historical.accepted_jumps import accept_jump
from src.data.historical.metadata import MetadataIndex
from src.data.historical.parquet_store import ParquetStore
from src.data.historical.providers import provider_root


if TYPE_CHECKING:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient


_DAYS = ["2026-03-02", "2026-03-03", "2026-03-04", "2026-03-05", "2026-03-06", "2026-03-09", "2026-03-10"]


def make_bars(closes: list[float], days: list[str] | None = None) -> pd.DataFrame:
    days = days or _DAYS[: len(closes)]
    values = np.array(closes, dtype="float64")
    index = pd.DatetimeIndex(pd.to_datetime(days, utc=True), name="timestamp").as_unit("ns")
    return pd.DataFrame(
        {"open": values, "high": values + 1, "low": values - 1, "close": values, "volume": 1000.0}, index=index
    )


def store_bars(
    workspace: Path, symbol: str, bars: pd.DataFrame, provider: str = "ibkr", bar_size: str = "1 day"
) -> Path:
    """Store bars and their metadata as a download or an import does."""
    root = provider_root(workspace / "data" / "historical", provider)
    root.mkdir(parents=True, exist_ok=True)
    path = ParquetStore(root).write(bars, symbol, "STK", bar_size)
    metadata = MetadataIndex(root / "metadata.sqlite")
    metadata.upsert_import_metadata(
        symbol,
        "STK",
        "SMART",
        "USD",
        bar_size,
        bars.index[0].to_pydatetime(),
        bars.index[-1].to_pydatetime(),
        "ibkr" if provider == "ibkr" else "user_import",
        None,
        None,
    )
    metadata.close()
    return path


def series_url(symbol: str, provider: str = "ibkr", path: str = "/data/series", bar_size: str = "1 day") -> str:
    return f"{path}?{urlencode({'provider': provider, 'symbol': symbol, 'bar_size': bar_size, 'sec_type': 'STK'})}"


def symbols_shown(text: str) -> list[str]:
    return re.findall(r'<a href="/data/series\?[^"]*">([^<]+)</a>', text)


def strict_json(text: str) -> Any:
    def refuse(constant: str) -> None:
        msg = f"not a finite number: {constant}"
        raise ValueError(msg)

    return json.loads(text, parse_constant=refuse)


def snapshot(*folders: Path) -> dict[str, str]:
    return {
        str(path): hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "folder"
        for folder in folders
        for path in folder.rglob("*")
    }


# ── list ─────────────────────────────────────────────────────────────────


def test_empty_list_says_how_to_get_prices(client: TestClient, workspace: Path) -> None:
    response = client.get("/data")

    assert response.status_code == 200
    assert "No prices are stored yet" in response.text
    assert "research.py download" in response.text
    assert 'href="/data/import"' in response.text
    assert not (workspace / "data" / "historical").exists()


def test_list_shows_every_provider_and_filters(client: TestClient, workspace: Path) -> None:
    store_bars(workspace, "SPY", make_bars([10, 11, 12]))
    store_bars(workspace, "SPY", make_bars([10, 11]), provider="yahoo")
    store_bars(workspace, "BRK B", make_bars([10]))
    store_bars(workspace, "EUR.USD", make_bars([1, 2]), bar_size="1 hour")

    assert symbols_shown(client.get("/data").text) == ["BRK B", "EUR.USD", "SPY", "SPY"]
    assert symbols_shown(client.get("/data?q=sp").text) == ["SPY", "SPY"]
    assert symbols_shown(client.get("/data?provider=yahoo").text) == ["SPY"]
    assert symbols_shown(client.get("/data?bar_size=1+hour").text) == ["EUR.USD"]
    assert "No series matches" in client.get("/data?q=zzz").text
    assert "USD" in client.get("/data").text


@pytest.mark.parametrize(
    ("query", "first"),
    [("sort=bars&dir=desc", "CCC"), ("sort=bars&dir=asc", "BBB"), ("sort=symbol&dir=desc", "CCC"),
     ("sort=nonsense&dir=sideways", "AAA"), ("sort=last&dir=desc", "CCC")],
)  # fmt: skip
def test_list_sorting(client: TestClient, workspace: Path, query: str, first: str) -> None:
    store_bars(workspace, "AAA", make_bars([1, 2]))
    store_bars(workspace, "BBB", make_bars([1]))
    store_bars(workspace, "CCC", make_bars([1, 2, 3]))

    assert symbols_shown(client.get(f"/data?{query}").text)[0] == first


@pytest.mark.parametrize(
    ("page", "expected"), [("1", "S00"), ("2", "S50"), ("99", "S50"), ("-3", "S00"), ("x", "S00"), ("²", "S00")]
)
def test_list_pages_on_the_server(client: TestClient, workspace: Path, page: str, expected: str) -> None:
    for number in range(52):
        store_bars(workspace, f"S{number:02d}", make_bars([1]))

    text = client.get("/data", params={"page": page}).text

    assert symbols_shown(text)[0] == expected
    assert "52 of 52 series" in text


def test_htmx_gets_the_part_only(client: TestClient, workspace: Path) -> None:
    store_bars(workspace, "SPY", make_bars([10]))

    part = client.get("/data", headers={"HX-Request": "true"}).text

    assert symbols_shown(part) == ["SPY"]
    assert "<html" not in part


def test_search_text_is_escaped(client: TestClient, workspace: Path) -> None:
    store_bars(workspace, "SPY", make_bars([10]))

    text = client.get("/data", params={"q": '"><script>alert(1)</script>', "provider": "<b>x</b>"}).text

    assert "<script>alert(1)</script>" not in text
    assert "<b>x</b>" not in text


def test_age_counts_closed_sessions(app: FastAPI, client: TestClient, workspace: Path) -> None:
    store_bars(workspace, "SPY", make_bars([10, 11], ["2026-03-05", "2026-03-06"]))
    prices = app.state.data_pages.prices

    # Friday 6 March is the newest bar. Monday's session closes at 21:00 UTC (standard time until 8 March: DST after).
    before_close = prices.listing(datetime(2026, 3, 9, 19, 59, tzinfo=UTC)).series[0]
    after_close = prices.listing(datetime(2026, 3, 9, 20, 0, tzinfo=UTC)).series[0]
    weekend = prices.listing(datetime(2026, 3, 8, 12, 0, tzinfo=UTC)).series[0]

    assert (weekend.behind, before_close.behind, after_close.behind) == (0, 0, 1)


def _london(app: FastAPI) -> PriceData:
    """The prices of the app, with ``VUSA`` listed in London."""
    execution = ExecutionConfig.model_validate(
        {"listings": {"VUSA": {"primary_exchange": "LSEETF", "currency": "GBP", "market": "LONDON"}}}
    )
    prices: PriceData = app.state.data_pages.prices
    return PriceData(prices.storage_root, prices.registry, prices.data, execution)


def test_age_counts_the_sessions_of_each_market(app: FastAPI, client: TestClient, workspace: Path) -> None:
    # London was open on 16 February 2026 and New York was not.
    for symbol in ("SPY", "VUSA"):
        store_bars(workspace, symbol, make_bars([10], ["2026-02-13"]))

    listed = _london(app).listing(datetime(2026, 2, 16, 23, 0, tzinfo=UTC)).series

    assert {item.symbol: item.behind for item in listed} == {"SPY": 0, "VUSA": 1}


def test_a_london_day_closes_at_the_london_time(app: FastAPI, client: TestClient, workspace: Path) -> None:
    store_bars(workspace, "VUSA", make_bars([10], ["2026-02-13"]))
    prices = _london(app)

    ages = [prices.listing(datetime(2026, 2, 16, 16, minute, tzinfo=UTC)).series[0].behind for minute in (29, 30)]

    assert ages == [0, 1]


def test_missing_days_are_those_of_the_market_of_the_symbol(app: FastAPI, client: TestClient, workspace: Path) -> None:
    for symbol in ("SPY", "VUSA"):
        store_bars(workspace, symbol, make_bars([10, 10], ["2026-02-13", "2026-02-17"]))
    prices = _london(app)

    missing = {}
    for item in prices.listing().series:
        found = prices.findings(item, prices.read(item), [])
        missing[item.symbol] = [finding.day for finding in found or [] if finding.kind == "missing"]

    assert missing == {"SPY": [], "VUSA": [date(2026, 2, 16)]}


def test_sessions_of_two_markets_count_each_day_once() -> None:
    first, last = date(2026, 2, 13), date(2026, 2, 17)

    assert sessions(first, last, [US]) == [first, last]
    assert sessions(first, last, [US, LONDON]) == [first, date(2026, 2, 16), last]
    assert sessions(last, first, [US]) == []


def test_placeholders_are_not_prices(client: TestClient, workspace: Path) -> None:
    bars = make_bars([10, 11, 11])
    bars["synthetic"] = [False, False, True]
    store_bars(workspace, "SPY", bars)

    listed = client.get("/data").text
    detail = client.get(series_url("SPY")).text
    points = strict_json(client.get(series_url("SPY", path="/data/bars")).text)

    assert "<td>2</td>" in listed
    assert "<td>3 Mar 2026</td>" in listed
    assert "1 placeholders not counted" in detail
    assert "Placeholder, no price" in detail
    assert [bar["time"] for bar in points["bars"]] == ["2026-03-02", "2026-03-03"]


def test_damaged_metadata_is_a_problem_on_the_page(client: TestClient, workspace: Path) -> None:
    store_bars(workspace, "SPY", make_bars([10, 11]))
    (workspace / "data" / "historical" / "metadata.sqlite").write_bytes(b"not a database " * 500)

    response = client.get("/data")
    detail = client.get(series_url("SPY"))

    assert response.status_code == 200
    assert "metadata.sqlite of ibkr cannot be read" in response.text
    assert symbols_shown(response.text) == ["SPY"]
    assert detail.status_code == 200
    assert "recorded gaps cannot be read" in detail.text


def test_damaged_parquet_is_a_problem_on_the_page(client: TestClient, workspace: Path) -> None:
    path = store_bars(workspace, "SPY", make_bars([10, 11]))
    path.write_bytes(b"not parquet " * 100)

    listed = client.get("/data")
    detail = client.get(series_url("SPY"))
    bars = client.get(series_url("SPY", path="/data/bars"))

    assert listed.status_code == 200
    assert "The price file cannot be read" in listed.text
    assert detail.status_code == 200
    assert "cannot be read" in detail.text
    assert "data-src" not in detail.text
    assert bars.status_code == 422
    assert "cannot be read" in bars.json()["error"]


def test_file_without_price_columns(client: TestClient, workspace: Path) -> None:
    path = store_bars(workspace, "SPY", make_bars([10, 11]))
    make_bars([10, 11])[["open"]].to_parquet(path)

    detail = client.get(series_url("SPY"))

    assert detail.status_code == 200
    assert "not stored as bars" in detail.text


def test_metadata_without_a_price_file(client: TestClient, workspace: Path) -> None:
    store_bars(workspace, "SPY", make_bars([10])).unlink()

    assert "The price file is missing" in client.get("/data").text
    assert client.get(series_url("SPY")).status_code == 200


# ── one series ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "changes",
    [
        {"symbol": "../SPY"},
        {"symbol": ".."},
        {"symbol": "SPY' OR '1'='1"},
        {"symbol": "<img src=x>"},
        {"provider": "../.."},
        {"provider": "yahoo"},
        {"bar_size": "1 day/../.."},
        {"sec_type": "OPT"},
        {"symbol": "*"},
    ],
)
@pytest.mark.parametrize("path", ["/data/series", "/data/bars"])
def test_only_stored_series_are_opened(client: TestClient, workspace: Path, path: str, changes: dict[str, str]) -> None:
    store_bars(workspace, "SPY", make_bars([10]))
    query = {"provider": "ibkr", "symbol": "SPY", "bar_size": "1 day", "sec_type": "STK", **changes}

    response = client.get(path, params=query)

    assert response.status_code == 404
    assert "<img src=x>" not in response.text


def test_series_page(client: TestClient, workspace: Path) -> None:
    store_bars(workspace, "BRK B", make_bars([10, 11, 40]))
    store_bars(workspace, "BRK B", make_bars([10, 11]), provider="yahoo")

    text = client.get(series_url("BRK B")).text

    assert "2 Mar 2026 to 4 Mar 2026" in text
    assert "+273%" in text
    assert "+272.7%" in text
    assert "/data/compare?symbol=BRK+B" in text
    assert "lightweight-charts-5.4.0.min.js" in text
    assert "Accepted as real jumps: none" in text


def test_accepted_jumps_are_not_findings(client: TestClient, workspace: Path) -> None:
    store_bars(workspace, "SPY", make_bars([10, 11, 40]))
    accept_jump(workspace / "research" / "strategy_registry.sqlite", "SPY", date(2026, 3, 4))

    text = client.get(series_url("SPY")).text
    markers = client.get(series_url("SPY", path="/data/bars")).json()["markers"]

    assert "Nothing found" in text
    assert "Accepted as real jumps: 4 Mar 2026" in text
    assert markers == []


def test_damaged_registry_is_a_problem_on_the_page(client: TestClient, workspace: Path) -> None:
    store_bars(workspace, "SPY", make_bars([10]))
    registry = workspace / "research" / "strategy_registry.sqlite"
    registry.parent.mkdir()
    registry.write_bytes(b"not a database " * 500)

    response = client.get(series_url("SPY"))

    assert response.status_code == 200
    assert "accepted jumps cannot be read" in response.text


def test_missing_session_is_found_and_marked(client: TestClient, workspace: Path) -> None:
    store_bars(workspace, "SPY", make_bars([10, 11], ["2026-03-02", "2026-03-04"]))

    markers = client.get(series_url("SPY", path="/data/bars")).json()["markers"]

    assert markers == [{"time": "2026-03-04", "text": "SPY has no bar of 2026-03-03"}]


def test_bars_hold_finite_numbers_only(client: TestClient, workspace: Path) -> None:
    bars = make_bars([10, 11, 12])
    bars.iloc[0, bars.columns.get_loc("volume")] = np.nan
    bars.iloc[1, bars.columns.get_loc("close")] = np.inf
    store_bars(workspace, "SPY", bars)

    data = strict_json(client.get(series_url("SPY", path="/data/bars")).text)

    assert data["daily"] is True
    assert [bar["time"] for bar in data["bars"]] == ["2026-03-02", "2026-03-04"]
    assert "volume" not in data["bars"][0]
    assert data["bars"][1]["volume"] == 1000.0


def test_intraday_bars_are_in_epoch_seconds(client: TestClient, workspace: Path) -> None:
    store_bars(workspace, "SPY", make_bars([10, 11], ["2026-03-02 15:00", "2026-03-02 16:00"]), bar_size="1 hour")

    data = client.get(series_url("SPY", path="/data/bars", bar_size="1 hour")).json()
    detail = client.get(series_url("SPY", bar_size="1 hour")).text

    assert data["daily"] is False
    assert data["bars"][0]["time"] == int(datetime(2026, 3, 2, 15, tzinfo=UTC).timestamp())
    assert "2 Mar 2026, 15:00" in detail
    assert "daily bars of shares and indices only" in detail


def test_a_long_series_sends_the_newest_bars(
    client: TestClient, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(data_routes, "_MAX_BARS", 2)
    store_bars(workspace, "SPY", make_bars([10, 11, 12]))

    data = client.get(series_url("SPY", path="/data/bars")).json()

    assert [bar["close"] for bar in data["bars"]] == [11, 12]
    assert data["note"] == "The chart shows the newest 2 of 3 bars."


# ── comparison ───────────────────────────────────────────────────────────

_COMPARE = "symbol=SPY&bar_size=1+day&first=ibkr&second=yahoo"


def test_comparison(client: TestClient, workspace: Path) -> None:
    store_bars(workspace, "SPY", make_bars([10, 11, 12, 13, 14]))
    store_bars(workspace, "SPY", make_bars([20, 22, 24, 13], _DAYS[:4]), provider="yahoo")

    page = client.get(f"/data/compare?{_COMPARE}")
    line = strict_json(client.get(f"/data/compare/bars?{_COMPARE}").text)["line"]

    assert page.status_code == 200
    assert "yahoo is about 2 times ibkr" in page.text
    assert "1 bars only in ibkr" in page.text
    assert "+100.00%" in page.text
    assert line[0] == {"time": "2026-03-02", "value": 100.0}
    assert line[-1] == {"time": "2026-03-05", "value": 0.0}


@pytest.mark.parametrize(
    "query",
    [
        "symbol=SPY&bar_size=1+day&first=ibkr&second=ibkr",
        "symbol=SPY&bar_size=1+day&first=ibkr&second=nobody",
        "symbol=../x&bar_size=1+day&first=ibkr&second=yahoo",
        "symbol=SPY&bar_size=1+hour&first=ibkr&second=yahoo",
        "",
    ],
)
@pytest.mark.parametrize("path", ["/data/compare", "/data/compare/bars"])
def test_comparison_of_what_is_not_stored(client: TestClient, workspace: Path, path: str, query: str) -> None:
    store_bars(workspace, "SPY", make_bars([10]))
    store_bars(workspace, "SPY", make_bars([10]), provider="yahoo")

    assert client.get(f"{path}?{query}").status_code == 404


def test_comparison_with_a_damaged_file(client: TestClient, workspace: Path) -> None:
    store_bars(workspace, "SPY", make_bars([10]))
    store_bars(workspace, "SPY", make_bars([10]), provider="yahoo").write_bytes(b"broken " * 100)

    page = client.get(f"/data/compare?{_COMPARE}")

    assert page.status_code == 200
    assert "cannot be compared" in page.text
    assert client.get(f"/data/compare/bars?{_COMPARE}").status_code == 422


# ── reading changes nothing ──────────────────────────────────────────────


def test_reading_changes_and_creates_no_file(client: TestClient, workspace: Path) -> None:
    placeholders = make_bars([10, 11, 11])
    placeholders["synthetic"] = [False, False, True]
    store_bars(workspace, "SPY", placeholders)
    store_bars(workspace, "SPY", make_bars([10, 11]), provider="yahoo")
    accept_jump(workspace / "research" / "strategy_registry.sqlite", "SPY", date(2026, 3, 4))
    folders = (workspace / "data" / "historical", workspace / "research")
    before = snapshot(*folders)

    for url in (
        "/data",
        series_url("SPY"),
        series_url("SPY", path="/data/bars"),
        series_url("SPY", "yahoo"),
        f"/data/compare?{_COMPARE}",
        f"/data/compare/bars?{_COMPARE}",
        "/data/import",
    ):
        assert client.get(url).status_code == 200, url

    assert snapshot(*folders) == before


def test_data_is_in_the_navigation(client: TestClient) -> None:
    assert '<a href="/data" aria-current="page">Data</a>' in client.get("/data").text


def test_chart_script_is_served(client: TestClient) -> None:
    script = client.get("/static/price-chart.js")

    assert script.status_code == 200
    assert "data-src" in script.text
    assert Path(data_routes.__file__).parent.joinpath("static", "price-chart.js").is_file()
