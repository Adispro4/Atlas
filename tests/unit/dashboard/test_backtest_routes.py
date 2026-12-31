"""The Backtests pages, on real saved runs of the strategy backtest."""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import time_machine

from src.backtest.strategy_runs import StrategyBacktestRequest, StrategyRun, run_backtest
from src.cli.research.strategy_backtest_commands import _filled
from src.core.backtest_results import BacktestStore
from src.core.definitions import DefinitionStore
from src.core.research_store import NewStep, ResearchStore
from src.dashboard.jobs import JobStatus
from src.dashboard.settings import load_settings
from src.strategy.building import save_draft
from src.strategy.definition import read_draft
from tests.unit.backtest.test_strategy_runs import TODAY, Folder, buyer, london_buyer
from tests.unit.dashboard.step_helpers import check_result
from tests.unit.dashboard.workspace import account_config, write_yaml
from tests.unit.strategy.built import CLOSE, above, number, side, single


if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from fastapi.testclient import TestClient
    from httpx import Response

    from src.dashboard.rendering import Dashboard
    from src.dashboard.settings import Settings


_ATLAS_STRATEGIES = Path(__file__).resolve().parents[3] / "src" / "strategy" / "implementations"

NEVER = """
from src.strategy.base import BaseStrategy


class Never(BaseStrategy):
    name = property(lambda self: "never")
    timeframe = property(lambda self: "1 day")
    min_warmup_bars = property(lambda self: 5)

    def generate_signals(self, data):
        price = float(data["close"].iloc[-1])
        return {
            "signal": 0, "confidence": 0.0, "target_position_size": 0.0,
            "metadata": {"stop_loss_price": price * 0.9, "take_profit_price": price * 1.1},
        }

    def on_fill(self, fill_event):
        pass
"""


@pytest.fixture(autouse=True)
def _today() -> Iterator[None]:
    with time_machine.travel(TODAY, tick=False):
        yield


def make_folder(workspace: Path) -> Folder:
    """Prices, rates and strategy files, and a research config that names them."""
    made = Folder(workspace)
    made.write_strategy("never", NEVER)
    code = workspace / "src" / "strategy" / "implementations"
    code.mkdir(parents=True)
    for file in made.implementations.glob("*.py"):
        shutil.copy(file, code / file.name)
    made.bars("AAA")
    made.bars("BBB")
    made.rates()
    write_yaml(
        workspace / "config" / "config.yaml",
        account_config(
            "paper", 8421, historical_data_path=str(workspace / "historical"), strategy_registry_db=str(made.database)
        ),
    )
    return made


@pytest.fixture
def folder(workspace: Path) -> Folder:
    return make_folder(workspace)


@pytest.fixture
def settings(folder: Folder) -> Settings:
    """After the research config is written, so that the dashboard reads the folder of the test."""
    return load_settings(folder.root / "config" / "dashboard.yaml")


def build(folder: Folder, name: str = "dip", symbol: str = "AAA", threshold: float = 0) -> None:
    """Save a version of a built strategy."""
    draft = read_draft({"symbol": symbol, "definition": single(name, long=side(above(CLOSE, number(threshold))))})
    save_draft(draft, DefinitionStore(folder.database), implementations=folder.implementations)


def run(folder: Folder, *strategies: StrategyRun, **request: Any) -> str:
    run_id, ended = folder.run(*strategies, **request)
    assert ended == "finished", folder.events[-1].text
    return run_id


def built_run(folder: Folder, **request: Any) -> str:
    """A run of the built strategy ``dip``, as the command makes it."""
    wanted = StrategyBacktestRequest.model_validate(
        {"strategies": [{"name": "dip", "weight": 0.5}], "start": "2026-02-02"} | request
    )
    events: list[Any] = []
    run_id = run_backtest(
        _filled(wanted, folder.settings()),
        folder.settings(),
        implementations=_ATLAS_STRATEGIES,
        on_event=events.append,
        stop_requested=lambda: False,
    )
    assert events[-1].kind == "finished", events[-1].text
    return run_id


def post(client: TestClient, dashboard: Dashboard, address: str, data: dict[str, Any]) -> Response:
    return client.post(address, data=data, headers={"X-Atlas-Token": dashboard.token, "HX-Request": "true"})


def form(*rows: dict[str, str], **fields: str) -> dict[str, Any]:
    values: dict[str, Any] = {"row": [str(index) for index in range(len(rows))], "start": "2026-02-02"}
    for index, row in enumerate(rows):
        values.update({f"{name}-{index}": value for name, value in ({"weight": "50"} | row).items()})
    return values | fields


def queued(client: TestClient) -> list[Any]:
    return client.app.state.jobs.queued()  # type: ignore[attr-defined]


def request_of(job: Any) -> StrategyBacktestRequest:
    path = job.arguments[job.arguments.index("--request") + 1]
    return StrategyBacktestRequest.model_validate_json(Path(path).read_text(encoding="utf-8"))


def text_of(response: Response) -> str:
    return " ".join(re.sub(r"<[^>]+>", " ", response.text).split())


# ── The list ─────────────────────────────────────────────────────────────


def test_an_old_or_missing_database_shows_an_empty_page(client: TestClient, folder: Folder) -> None:
    assert not folder.database.exists()
    page = client.get("/backtests")
    assert page.status_code == 200
    assert "No backtest has been saved yet" in page.text
    assert not folder.database.exists()
    folder.database.parent.mkdir(exist_ok=True)
    with closing(sqlite3.connect(folder.database)) as connection, connection:
        connection.execute("CREATE TABLE strategy_releases (x)")
    assert "No backtest has been saved yet" in client.get("/backtests").text


def test_a_damaged_database_is_said_and_does_not_break_the_page(client: TestClient, folder: Folder) -> None:
    folder.database.parent.mkdir(exist_ok=True)
    folder.database.write_bytes(b"not a database" * 100)
    page = client.get("/backtests")
    assert page.status_code == 200
    assert "cannot be read" in page.text


def test_the_list_shows_every_backtest_but_no_replay(client: TestClient, folder: Folder) -> None:
    finished = run(folder, buyer(), label="one buyer")
    two = run(folder, buyer(weight=0.5), buyer(name="pair", symbol="", weight=0.5))
    failed, ended = folder.run(buyer(symbol="ZZZ"), label="no prices")
    assert ended == "failed"
    stopped, ended = folder.run(buyer(), stop=lambda: True, label="stopped run")
    assert ended == "stopped"
    replay = run(folder, buyer(), label="a replay")
    with closing(sqlite3.connect(folder.database)) as connection, connection:
        connection.execute("UPDATE backtest_runs SET release_id = 'r1' WHERE run_id = ?", (replay,))

    page = client.get("/backtests")
    for run_id in (finished, two, failed, stopped):
        assert f"/backtests/{run_id}" in page.text
    assert replay not in page.text
    assert "4 backtests" in text_of(page)
    assert "operator" in page.text

    assert "1 backtest," in text_of(client.get("/backtests?status=failed"))
    assert "1 backtest," in text_of(client.get("/backtests?strategy=pair"))
    assert "No backtest matches" in client.get("/backtests?by=nobody").text
    assert "4 backtests" in text_of(client.get("/backtests?page=abc"))


def test_the_list_is_newest_first(client: TestClient, folder: Folder) -> None:
    older, newer = run(folder, buyer()), run(folder, buyer())
    with closing(sqlite3.connect(folder.database)) as connection, connection:
        connection.execute(
            "UPDATE backtest_runs SET created_at = '2026-01-01T00:00:00+00:00' WHERE run_id = ?", (older,)
        )
    page = client.get("/backtests").text
    assert page.index(newer) < page.index(older)


def test_the_list_is_cut_into_pages(client: TestClient, folder: Folder) -> None:
    for _ in range(26):
        folder.run(buyer(), stop=lambda: True)
    assert "page 1 of 2" in client.get("/backtests").text
    assert "page 2 of 2" in client.get("/backtests?page=99").text


def test_a_run_left_running_is_not_shown_as_running(client: TestClient, folder: Folder) -> None:
    run_id = run(folder, buyer())
    with closing(sqlite3.connect(folder.database)) as connection, connection:
        connection.execute("UPDATE backtest_runs SET status = 'running' WHERE run_id = ?", (run_id,))
    assert "Unknown, started outside the dashboard" in client.get("/backtests").text
    page = client.get(f"/backtests/{run_id}")
    assert 'id="run-progress"' in page.text
    assert "did not finish" not in page.text
    assert client.get(f"/parts/backtests/{run_id}/progress").status_code == 200
    with closing(sqlite3.connect(folder.database)) as connection, connection:
        connection.execute("UPDATE backtest_runs SET status = 'finished' WHERE run_id = ?", (run_id,))
    assert client.get(f"/parts/backtests/{run_id}/progress").headers["HX-Refresh"] == "true"


# ── The result ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "address", ["/backtests/0123456789ab", "/backtests/nonsense", "/backtests/new?run=0123456789ab"]
)
def test_a_run_that_does_not_exist_is_not_found(client: TestClient, folder: Folder, address: str) -> None:
    response = client.get(address)
    assert response.status_code == 404
    assert "Page not found" in response.text


def test_a_result_shows_the_stored_figures_in_the_currency_of_the_switch(
    client: TestClient, dashboard: Dashboard, folder: Folder
) -> None:
    run_id = run(folder, buyer(weight=0.5), buyer(name="pair", symbol="", weight=0.5), label="two")
    stored = BacktestStore(folder.database).run(run_id)
    assert stored is not None
    for currency in ("GBP", "USD"):
        dashboard.database.set_setting("currency", currency)
        page = client.get(f"/backtests/{run_id}")
        assert page.status_code == 200
        end = stored.metrics[currency]["end_equity"]
        assert f"{currency}\u00a0{end:,.2f}" in page.text
        curves = client.get(f"/backtests/{run_id}/curves").json()
        assert curves["currency"] == currency
        assert [line["name"] for line in curves["strategies"]] == ["buyer", "pair"]
        start = stored.metrics[currency]["start_equity"]
        assert curves["portfolio"]["profit"][-1] == pytest.approx(end - start, abs=0.01)
        assert min(curves["portfolio"]["drawdown"]) == pytest.approx(stored.metrics[currency]["max_drawdown"] * 100)
        # The same length as the backtest counts, which it gives in hours of 390 minutes a day.
        days = round(stored.metrics[currency]["max_drawdown_duration"] / 6.5)
        assert f"{days:,} trading day" in page.text
    assert "Monthly returns" in page.text
    assert "Trades AAA" not in page.text  # written as code, so no words


def test_a_run_without_trades_shows_dashes(client: TestClient, folder: Folder) -> None:
    run_id = run(folder, buyer(name="never"))
    page = client.get(f"/backtests/{run_id}")
    assert page.status_code == 200
    assert "This run closed no trade." in page.text
    assert "Best and worst point" not in page.text
    assert client.get(f"/backtests/{run_id}/excursions").json() == {"points": [], "note": ""}


def test_a_failed_and_a_stopped_run_show_why(client: TestClient, folder: Folder) -> None:
    failed, _ = folder.run(buyer(symbol="ZZZ"))
    page = client.get(f"/backtests/{failed}")
    assert "no daily bars of ZZZ" in page.text
    assert "Figures" not in page.text
    assert client.get(f"/backtests/{failed}/curves").status_code == 404
    stopped, _ = folder.run(buyer(), stop=lambda: True)
    assert "so there are no results" in client.get(f"/backtests/{stopped}").text


def test_trades_are_filtered_and_paged(client: TestClient, folder: Folder) -> None:
    run_id = run(folder, buyer())
    trades = BacktestStore(folder.database).trades(run_id)
    assert trades
    reason = trades[0]["exit_reason"]
    wanted = sum(t["exit_reason"] == reason for t in trades)
    part = client.get(f"/parts/backtests/{run_id}/trades?reason={reason}&page=1")
    assert f"{wanted} trade" in text_of(part)
    assert "No trade matches" in client.get(f"/parts/backtests/{run_id}/trades?symbol=NOPE").text


def test_signals_are_filtered_by_outcome(client: TestClient, folder: Folder) -> None:
    run_id = run(folder, buyer())
    outcomes = BacktestStore(folder.database).outcomes(run_id)
    assert "submitted" in outcomes
    part = client.get(f"/parts/backtests/{run_id}/signals?outcome=submitted")
    assert "Order sent" in part.text
    assert "filled at USD" in text_of(part)
    total = BacktestStore(folder.database).signals(run_id, "submitted", 1, 1)[1]
    assert f"{total} signal" in text_of(part)
    assert client.get(f"/parts/backtests/{run_id}/signals?outcome=x&page=999").status_code == 200


def test_best_and_worst_points_are_taken_from_the_stored_bars(client: TestClient, folder: Folder) -> None:
    run_id = run(folder, buyer())
    trade = BacktestStore(folder.database).trades(run_id)[0]
    bars = folder.store.read("AAA", "STK", "1 day")
    assert bars is not None
    held = bars.loc[trade["entry_day"] : trade["exit_day"]]
    entry = trade["entry_price"]
    up, down = held["high"].max() / entry - 1, 1 - held["low"].min() / entry
    best, worst = (down, up) if trade["side"] == "short" else (up, down)
    point = client.get(f"/backtests/{run_id}/excursions").json()["points"][0]
    assert point["best"] == pytest.approx(max(best, 0) * 100, abs=1e-3)
    assert point["worst"] == pytest.approx(max(worst, 0) * 100, abs=1e-3)


def test_the_chart_marks_the_trades_and_says_when_prices_changed(client: TestClient, folder: Folder) -> None:
    run_id = run(folder, buyer())
    chart = client.get(f"/backtests/{run_id}/bars?symbol=AAA").json()
    assert "changed" not in chart["note"]
    assert len(chart["trades"]) == 2 * len(BacktestStore(folder.database).trades(run_id))
    assert chart["bars"][-1]["time"] == BacktestStore(folder.database).run(run_id).last_day  # type: ignore[union-attr]
    assert client.get(f"/backtests/{run_id}/bars?symbol=BBB").status_code == 404
    folder.bars("AAA", first=date(2025, 12, 1))
    assert "have changed since this run" in client.get(f"/backtests/{run_id}/bars?symbol=AAA").json()["note"]
    shutil.rmtree(folder.root / "historical" / "STK" / "AAA")
    assert client.get(f"/backtests/{run_id}/bars?symbol=AAA").status_code == 422
    page = client.get(f"/backtests/{run_id}/excursions").json()
    assert page["points"] == []
    assert "no stored prices" in page["note"]


def test_only_the_price_chart_is_left_to_the_script_of_price_charts(client: TestClient, folder: Folder) -> None:
    """``price-chart.js`` draws every element with ``data-src``, and fails on one that is not its chart."""
    page = client.get(f"/backtests/{run(folder, buyer())}").text
    [source] = re.findall(r'data-src="([^"]*)"', page)
    assert "/bars?symbol=" in source
    assert 'data-from="' in page


def test_prices_of_no_recorded_provider_are_not_said_to_come_from_unknown(client: TestClient, folder: Folder) -> None:
    run_id = run(folder, buyer())
    assert (
        client.get(f"/backtests/{run_id}/bars?symbol=AAA").json()["note"] == "Daily prices, over the days of the run."
    )
    page = client.get(f"/backtests/{run_id}")
    assert "<td>Not recorded</td>" in page.text
    assert "<td>unknown</td>" not in page.text


def test_the_equity_table_is_paged(client: TestClient, folder: Folder) -> None:
    run_id = run(folder, buyer())
    part = client.get(f"/parts/backtests/{run_id}/equity?page=99")
    assert part.status_code == 200
    assert "Drawdown" in part.text


def test_a_built_strategy_is_told_in_words(client: TestClient, folder: Folder) -> None:
    build(folder)
    run_id = built_run(folder)
    page = client.get(f"/backtests/{run_id}")
    assert "Trades AAA and decides after each close." in page.text
    assert "dip, version 1, weight 50%" in page.text


# ── The form ─────────────────────────────────────────────────────────────


def test_the_form_without_strategies_points_to_the_builder(client: TestClient, folder: Folder) -> None:
    assert 'href="/strategies/new"' in client.get("/backtests/new").text


def test_the_form_shows_versions_prices_and_costs(client: TestClient, folder: Folder) -> None:
    build(folder)
    build(folder, threshold=1)
    page = client.get("/backtests/new?strategy=dip")
    assert "Version 2 (newest)" in page.text
    assert "Version 1" in page.text
    assert "AAA: daily prices from 3 Nov 2025 to 13 Mar 2026." in page.text
    assert "per share" in page.text
    assert "Slippage" in page.text
    assert "GBP 100,000" in page.text


def test_a_valid_form_queues_the_request_that_the_command_takes(
    client: TestClient, dashboard: Dashboard, folder: Folder
) -> None:
    build(folder)
    build(folder, "rise", "BBB")
    build(folder, threshold=1)
    response = post(
        client,
        dashboard,
        "/backtests/start",
        form(
            {"name": "dip", "shown": "dip", "version": "1", "weight": "60"},
            {"name": "rise", "shown": "rise", "version": "1", "weight": "30.5"},
            end="2026-03-02",
            equity="50,000",
            label="first try",
        ),
    )
    assert response.status_code == 204, response.text
    [job] = queued(client)
    assert response.headers["HX-Redirect"] == f"/runs/{job.id}"
    assert job.kind == "strategy_backtest"
    assert job.arguments[1:3] == ("strategy-backtest", "--request")
    assert job.arguments[-1] == "--json"
    wanted = request_of(job)
    assert [(s.name, s.version, s.weight) for s in wanted.strategies] == [("dip", 1, 0.6), ("rise", 1, 0.305)]
    assert (str(wanted.start), str(wanted.end), wanted.initial_equity, wanted.label) == (
        "2026-02-02",
        "2026-03-02",
        50000.0,
        "first try",
    )
    filled = _filled(wanted, folder.settings())
    assert filled.strategies[0].parameters["long"]["when"]["right"]["value"] == 0
    kind = client.app.state.jobs.kinds[job.kind]  # type: ignore[attr-defined]
    assert (
        kind.describe(job.arguments) == "Test dip, rise on stored daily prices, from 2 February 2026 to 2 March 2026."
    )


@pytest.mark.parametrize(
    ("changes", "field", "message"),
    [
        ({"start": ""}, "start", "Choose the first day."),
        ({"start": "2026-13-01"}, "start", "This is not a date."),
        ({"start": "2026-03-16"}, "start", "before today"),
        ({"end": "2026-01-01"}, "end", "before the first day"),
        ({"equity": "-5"}, "equity", "above 0"),
        ({"equity": "nan"}, "equity", "above 0"),
        ({"label": "x" * 201}, "label", "at most 200"),
        ({"weight-0": "0"}, "info-0", "above 0 and up to 100"),
        ({"weight-0": "101"}, "info-0", "above 0 and up to 100"),
        ({"weight-0": "lots"}, "info-0", "above 0 and up to 100"),
        ({"name-0": ""}, "info-0", "Choose a strategy."),
        ({"name-0": "gone", "shown-0": "gone"}, "info-0", "There is no strategy gone"),
        ({"row": []}, "strategies", "Add at least one strategy."),
    ],
)
def test_an_invalid_entry_is_refused_beside_its_field(
    client: TestClient, dashboard: Dashboard, folder: Folder, changes: dict[str, Any], field: str, message: str
) -> None:
    build(folder)
    values = form({"name": "dip", "shown": "dip", "version": "1"}) | changes
    response = post(client, dashboard, "/backtests/start", values)
    assert response.status_code == 200
    slot = response.text.split(f'id="{field if field.startswith("info") else "error-" + field}"', 1)[1]
    assert message in slot.split("</div>" if field.startswith("info") else "</p>")[0]
    assert "Not started" in response.text
    assert queued(client) == []


def test_weights_above_the_whole_and_a_strategy_twice_are_refused(
    client: TestClient, dashboard: Dashboard, folder: Folder
) -> None:
    build(folder)
    row = {"name": "dip", "shown": "dip", "version": "1", "weight": "60"}
    response = post(client, dashboard, "/backtests/start", form(row, row))
    assert "add up to 120%" in response.text
    assert "in the list twice" in response.text
    assert queued(client) == []


def test_a_form_without_a_chosen_strategy_gives_no_money_away(client: TestClient, folder: Folder) -> None:
    build(folder)
    assert "of the money is given" not in client.get("/backtests/new").text


def test_all_of_the_money_may_be_given(client: TestClient, dashboard: Dashboard, folder: Folder) -> None:
    build(folder)
    values = form({"name": "dip", "shown": "dip", "version": "1", "weight": "100"})
    assert "0% stays in cash" in post(client, dashboard, "/parts/backtests/check", values).text
    assert post(client, dashboard, "/backtests/start", values).status_code == 204


def test_missing_prices_and_rates_are_refused_with_a_download(
    client: TestClient, dashboard: Dashboard, folder: Folder
) -> None:
    build(folder, "far", "CCC")
    shutil.rmtree(folder.root / "historical" / "CASH")
    values = form({"name": "far", "shown": "far", "version": "1"})
    response = post(client, dashboard, "/backtests/start", values)
    assert response.text.count("CCC: no daily prices stored") == 1
    assert "/backtests/confirm/download" in response.text
    assert "/backtests/confirm/rates" in response.text
    assert "Download the exchange rates first." in response.text
    assert queued(client) == []


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"start": "2026-03-13"}, None),
        ({"start": "2026-03-14"}, "the stored prices end before the start."),
    ],
)
def test_prices_that_end_before_the_start_are_said_once(
    client: TestClient, dashboard: Dashboard, folder: Folder, fields: dict[str, str], message: str | None
) -> None:
    build(folder)
    values = form({"name": "dip", "shown": "dip", "version": "1"}, **fields)
    text = post(client, dashboard, "/parts/backtests/check", values).text
    if message is None:
        assert "end before the start" not in text
    else:
        assert text.count("end before the start") == 1
        assert "AAA: daily prices from 3 Nov 2025 to 13 Mar 2026." in text


def test_too_few_days_for_the_strategy_is_said_once(client: TestClient, dashboard: Dashboard, folder: Folder) -> None:
    draft = read_draft(
        {
            "symbol": "AAA",
            "definition": single("slower", long=side(above(CLOSE, {"type": "sma", "days": 200, "source": CLOSE}))),
        }
    )
    save_draft(draft, DefinitionStore(folder.database), implementations=folder.implementations)
    values = form({"name": "slower", "shown": "slower", "version": "1"})
    text = post(client, dashboard, "/backtests/start", values).text
    assert text.count("the strategy needs more than") == 1
    assert "/backtests/confirm/download" in text
    assert queued(client) == []


def test_the_download_buttons_in_the_form_show_their_dialog(
    client: TestClient, dashboard: Dashboard, folder: Folder
) -> None:
    """The form swaps nothing, and HTMX hands that down to a button unless the button says otherwise."""
    build(folder, "far", "CCC")
    shutil.rmtree(folder.root / "historical" / "CASH")
    values = form({"name": "far", "shown": "far", "version": "1"})
    for text in (
        client.get("/backtests/new?strategy=far").text,
        post(client, dashboard, "/parts/backtests/check", values).text,
    ):
        buttons = re.findall(r"<button[^>]*/backtests/confirm/[^>]*>", text)
        assert len(buttons) == 2
        assert all('hx-swap="innerHTML"' in button for button in buttons)


def test_too_few_days_before_the_start_warns_but_starts(
    client: TestClient, dashboard: Dashboard, folder: Folder
) -> None:
    draft = read_draft(
        {
            "symbol": "AAA",
            "definition": single("slow", long=side(above(CLOSE, {"type": "sma", "days": 30, "source": CLOSE}))),
        }
    )
    save_draft(draft, DefinitionStore(folder.database), implementations=folder.implementations)
    values = form({"name": "slow", "shown": "slow", "version": "1"}, start="2025-11-20")
    response = post(client, dashboard, "/parts/backtests/check", values)
    assert "so the run starts later" in response.text
    assert "/backtests/confirm/download" in response.text
    assert post(client, dashboard, "/backtests/start", values).status_code == 204


def test_a_change_of_strategy_brings_its_versions(client: TestClient, dashboard: Dashboard, folder: Folder) -> None:
    build(folder)
    values = form({"name": "dip", "shown": "", "version": ""})
    response = post(client, dashboard, "/parts/backtests/check", values)
    assert 'id="versions-0"' in response.text
    assert "Version 1 (newest)" in response.text


def test_run_again_keeps_the_version_and_says_when_it_is_not_the_newest(
    client: TestClient, dashboard: Dashboard, folder: Folder
) -> None:
    build(folder)
    run_id = built_run(folder, label="again", initial_equity=25000, batch="ideas 1")
    build(folder, threshold=1)
    page = client.get(f"/backtests/new?run={run_id}")
    assert "This run used version 1. The newest is now version 2." in page.text
    assert re.search(r'<option value="1" selected>', page.text)
    assert 'value="25000"' in page.text
    assert 'value="50"' in page.text
    values = form({"name": "dip", "shown": "dip", "version": "1", "keep": "0"}, source_run=run_id)
    assert post(client, dashboard, "/backtests/start", values).status_code == 204
    wanted = request_of(queued(client)[0])
    assert (wanted.strategies[0].version, wanted.batch) == (1, "ideas 1")


def test_run_again_of_a_deleted_strategy_says_so(client: TestClient, folder: Folder) -> None:
    build(folder)
    run_id = built_run(folder)
    assert DefinitionStore(folder.database).delete("dip")
    page = client.get(f"/backtests/new?run={run_id}")
    assert "The strategy was deleted since. Its version 1, as saved, is used." in page.text


def test_run_again_of_searched_numbers_sends_them_as_they_were(
    client: TestClient, dashboard: Dashboard, folder: Folder
) -> None:
    build(folder)
    stored = DefinitionStore(folder.database).get("dip")
    assert stored is not None
    numbers = json.loads(json.dumps(stored.definition))
    numbers["long"]["stop"]["percent"] = 7.5
    run_id = built_run(folder, strategies=[{"name": "dip", "weight": 0.5, "parameters": numbers}])
    build(folder, threshold=1)
    page = client.get(f"/backtests/new?run={run_id}")
    assert "not a saved version" in page.text
    values = form({"name": "dip", "shown": "dip", "version": "run", "keep": "0"}, source_run=run_id)
    assert post(client, dashboard, "/backtests/start", values).status_code == 204
    [strategy] = request_of(queued(client)[0]).strategies
    assert (strategy.version, strategy.file) == (None, "built_single")
    assert strategy.parameters["long"]["stop"]["percent"] == 7.5


def test_run_again_of_a_strategy_written_as_code(client: TestClient, dashboard: Dashboard, folder: Folder) -> None:
    run_id = run(folder, buyer(weight=0.25))
    page = client.get(f"/backtests/new?run={run_id}")
    assert "Written as code. It runs with today" in page.text
    values = form({"name": "buyer", "shown": "buyer", "version": "run", "keep": "0", "weight": "25"}, source_run=run_id)
    assert post(client, dashboard, "/backtests/start", values).status_code == 204
    [strategy] = request_of(queued(client)[0]).strategies
    assert (strategy.name, strategy.symbol, strategy.weight) == ("buyer", "AAA", 0.25)
    (folder.root / "src" / "strategy" / "implementations" / "buyer.py").unlink()
    assert "is not there any more" in client.get(f"/backtests/new?run={run_id}").text


def test_the_form_is_not_taken_for_a_run(client: TestClient, folder: Folder) -> None:
    """``/backtests/new`` must be answered by the form, and not by the page of a result."""
    assert "New backtest" in client.get("/backtests/new").text


def test_a_start_without_the_token_is_refused(client: TestClient, folder: Folder) -> None:
    assert client.post("/backtests/start", data=form()).status_code == 403


# ── Downloads and the job page ───────────────────────────────────────────


def test_a_download_is_confirmed_and_queued(client: TestClient, dashboard: Dashboard, folder: Folder) -> None:
    dialog = client.get("/backtests/confirm/download?symbols=CCC,DDD&start=20250101")
    assert "CCC, DDD from IBKR, from 1 January 2025" in dialog.text
    assert "TWS or IB Gateway" in dialog.text
    assert post(client, dashboard, "/backtests/download", {"symbols": "CCC", "start": "20250101"}).status_code == 400
    assert queued(client) == []
    values = {"symbols": "CCC", "start": "20250101", "confirmed": "yes"}
    assert "queued" in post(client, dashboard, "/backtests/download", values).text
    rates = post(client, dashboard, "/backtests/rates", {"start": "20100101", "confirmed": "yes"})
    assert rates.status_code == 200
    prices, exchange = queued(client)
    assert prices.arguments[1:] == ("download", "--symbols=CCC", "--start=20250101")
    assert exchange.arguments[1:] == ("rates", "--start=20100101")
    assert exchange.status is JobStatus.QUEUED


@pytest.mark.parametrize(
    "query",
    ["symbols=&start=20250101", "symbols=--x&start=20250101", "symbols=KO&start=2025", "symbols=KO&start=20260316"],
)
def test_a_download_of_anything_else_is_refused(client: TestClient, folder: Folder, query: str) -> None:
    assert client.get(f"/backtests/confirm/download?{query}").status_code == 400


def test_the_job_page_links_to_the_result(client: TestClient, dashboard: Dashboard, folder: Folder) -> None:
    build(folder)
    post(client, dashboard, "/backtests/start", form({"name": "dip", "shown": "dip", "version": "1"}))
    [job] = queued(client)
    assert "Open the result" not in client.get(f"/runs/{job.id}").text
    with dashboard.database.connect() as connection:
        connection.execute("UPDATE jobs SET run_id = '0123456789ab' WHERE id = ?", (job.id,))
    assert 'href="/backtests/0123456789ab"' in client.get(f"/runs/{job.id}").text


# ── Beside holding (R80) ─────────────────────────────────────────────────


def test_a_result_stands_beside_holding_and_cash(client: TestClient, dashboard: Dashboard, folder: Folder) -> None:
    run_id = run(folder, buyer(), label="one")
    for currency in ("GBP", "USD"):
        dashboard.database.set_setting("currency", currency)
        stored = BacktestStore(folder.database).holding_figures(run_id, currency)[""]
        page = text_of(client.get(f"/backtests/{run_id}"))
        assert "Beside holding" in page
        assert "buyer Holding AAA Cash at 4%" in page
        assert f"{stored['holding']['total_return']:.2%}".lstrip("-") in page
        assert "Dividends are not counted" in page
        curves = client.get(f"/backtests/{run_id}/curves").json()
        assert set(curves["holding"]) == {"", "buyer"}
        assert curves["holding"][""]["name"] == "Holding AAA"
        held = BacktestStore(folder.database).holding(run_id, currency)[""]
        assert len(curves["holding"][""]["profit"]) == len(curves["days"]) == len(held)
    assert "Holding AAA" in client.get(f"/parts/backtests/{run_id}/equity").text


def test_several_strategies_are_held_in_their_weights(client: TestClient, folder: Folder) -> None:
    run_id = run(folder, buyer(weight=0.5), buyer(name="pair", symbol="", weight=0.25))

    page = client.get(f"/backtests/{run_id}").text

    assert "Holding in the same weights" in page
    assert "Holding all 2 in equal parts" in page
    assert 'data-scope="buyer" hidden' in page
    assert 'data-scope="">' in page


def test_one_strategy_with_a_part_of_the_money_says_so(client: TestClient, folder: Folder) -> None:
    run_id = run(folder, buyer(weight=0.5))
    assert "Holding AAA with 50%, the rest in money" in client.get(f"/backtests/{run_id}").text


@pytest.mark.parametrize(
    ("factor", "expected"), [(3.0, "It made less than holding AAA."), (0.5, None)], ids=["more", "less"]
)
def test_the_warning_shows_only_for_a_result_below_holding(
    client: TestClient, folder: Folder, factor: float, expected: str | None
) -> None:
    run_id = run(folder, buyer())
    stored = BacktestStore(folder.database).run(run_id)
    assert stored is not None
    own = stored.metrics["GBP"]["total_return"]
    held = json.dumps({"total_return": own + abs(own) * (factor - 1), "cagr": 0.1, "sharpe": 1, "max_drawdown": -0.99})
    with closing(sqlite3.connect(folder.database)) as connection, connection:
        connection.execute("UPDATE backtest_holding_figures SET holding = ?", (held,))

    page = client.get(f"/backtests/{run_id}").text

    if expected is None:
        assert "It made less than" not in page
    else:
        assert f"{expected} Its largest drawdown was smaller." in page


def test_an_older_run_says_that_it_has_no_comparison(client: TestClient, folder: Folder) -> None:
    run_id = run(folder, buyer())
    with closing(sqlite3.connect(folder.database)) as connection, connection:
        connection.execute("DROP TABLE backtest_holding")
        connection.execute("DROP TABLE backtest_holding_figures")

    page = client.get(f"/backtests/{run_id}")

    assert page.status_code == 200
    assert "This run was saved without the comparison with holding." in page.text
    assert client.get(f"/backtests/{run_id}/curves").json()["holding"] == {}
    assert client.get(f"/parts/backtests/{run_id}/equity").status_code == 200


# ── The settings of a saved run ──────────────────────────────────────────


def _change_settings(folder: Folder, run_id: str, change: Callable[[dict[str, Any]], None]) -> None:
    with closing(sqlite3.connect(folder.database)) as connection, connection:
        [text] = connection.execute("SELECT settings FROM backtest_runs WHERE run_id = ?", (run_id,)).fetchone()
        settings = json.loads(text)
        change(settings)
        connection.execute("UPDATE backtest_runs SET settings = ? WHERE run_id = ?", (json.dumps(settings), run_id))


def test_the_limits_of_a_run_are_named_in_its_base_currency(client: TestClient, folder: Folder) -> None:
    run_id = run(folder, buyer())

    text = text_of(client.get(f"/backtests/{run_id}"))

    assert "Daily loss limit (GBP)" in text
    assert "Largest position (GBP) 50,000" in text
    assert "One order of a strategy at most (GBP) 25,000" in text
    assert "One order at most (shares) 100" in text
    assert "(USD)" not in text
    assert "per share" in text


def test_a_run_saved_before_the_base_currency_keeps_its_dollars(client: TestClient, folder: Folder) -> None:
    run_id = run(folder, buyer())

    def as_before(settings: dict[str, Any]) -> None:
        risk = settings["risk"]
        del risk["base_currency"]
        risk["daily_loss_limit_usd"] = 1234
        risk["max_position_size_usd"] = 4321
        del risk["daily_loss_limit"], risk["max_position_size"], settings["backtest"]["london_costs"]
        del settings["execution"]["listings"]

    _change_settings(folder, run_id, as_before)
    text = text_of(client.get(f"/backtests/{run_id}"))

    assert "Daily loss limit (USD) 1,234" in text
    assert "Largest position (USD) 4,321" in text
    assert "per share" in text


def test_a_run_of_a_london_fund_shows_the_costs_of_london(client: TestClient, folder: Folder) -> None:
    run_id = run(folder, london_buyer(folder))

    text = text_of(client.get(f"/backtests/{run_id}"))

    assert "Commission for each order in London, listed in USD" in text
    assert "0.05% of the value of an order, at least 4 USD, with no maximum" in text
    assert "per share" not in text


# ── Promote (R15) ────────────────────────────────────────────────────────


def test_a_run_without_a_check_says_what_is_missing_instead_of_promote(client: TestClient, folder: Folder) -> None:
    build(folder)
    run_id = run(folder, buyer(), label="one")

    page = client.get(f"/backtests/{run_id}").text

    assert "only the run of a finished check on unseen data can be promoted" in page
    assert f"/promote?run={run_id}&amp;strategy=buyer" in page
    assert "research.py step check buyer" in page  # written as code, so it has no page of steps
    assert "Promote buyer…" not in page


@pytest.mark.parametrize("passed", [True, False])
def test_the_run_of_a_finished_check_offers_promote(client: TestClient, folder: Folder, passed: bool) -> None:
    run_id = run(folder, buyer(weight=0.5), StrategyRun(name="tuned", symbol="AAA", weight=0.5), label="two")
    store = ResearchStore(folder.database)
    step_id = store.begin(
        NewStep(
            strategy="buyer",
            step="check",
            version=None,
            fingerprint="f",
            parameters={},
            symbol="AAA",
            schedule="daily",
            settings={},
            code_version=None,
            created_by="operator",
            batch=None,
            provider="ibkr",
            start=date(2026, 2, 2),
        )
    )
    store.finish(step_id, result=check_result(passed=passed), first_day=date(2026, 2, 2), last_day=date(2026, 3, 2))
    with closing(sqlite3.connect(folder.database)) as connection, connection:
        connection.execute("UPDATE research_steps SET run_id = ? WHERE step_id = ?", (run_id, step_id))

    page = client.get(f"/backtests/{run_id}").text

    assert ("Promote buyer…" in page) is passed
    assert ("its check on unseen data did not pass" in page) is not passed
    # One line for each strategy of the run.
    assert f"/promote?run={run_id}&amp;strategy=buyer" in page
    assert f"/promote?run={run_id}&amp;strategy=tuned" in page
