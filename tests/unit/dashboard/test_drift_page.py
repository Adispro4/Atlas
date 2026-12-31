"""The Drift pages, with figures worked out by hand (task 25b: R51, R96, R102)."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime, time
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient

from src.backtest.strategy_runs import _TABLES
from src.core.drift import Expected
from src.core.releases import ReleaseStore
from src.core.research_store import NewStep, ResearchDay, ResearchStore
from src.dashboard.app import create_app
from src.dashboard.settings import load_settings
from tests.unit.dashboard.conftest import BASE_URL
from tests.unit.dashboard.performance_helpers import add_trade, weekdays
from tests.unit.dashboard.step_helpers import text_of
from tests.unit.dashboard.trading_helpers import release, sql, write_accounts
from tests.unit.dashboard.workspace import account_config, make_databases, write_yaml


if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from src.core.releases import Release


END = date(2026, 3, 20)
FLAT = (0.001,) * 100
"""Every drawn period of these days is the same, so each range is one value."""


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    write_accounts(tmp_path, releases=())
    config = account_config(
        "paper",
        8421,
        portfolio_file="config/portfolio_paper.yaml",
        strategy_registry_db="research/strategy_registry.sqlite",
    )
    config["execution"] = {
        "listings": {"VUAG": {"currency": "GBP", "market": "LONDON", "primary_exchange": "LSEETF", "exposure": "USD"}}
    }
    write_yaml(tmp_path / "config" / "config.yaml", config)
    (tmp_path / "data").mkdir(exist_ok=True)
    make_databases(tmp_path / "data" / "live_state.sqlite", tmp_path / "data" / "audit.sqlite", positions=0)
    return tmp_path


@pytest.fixture
def web(workspace: Path) -> TestClient:
    return TestClient(create_app(load_settings(workspace / "config" / "dashboard.yaml")), base_url=BASE_URL)


def _releases(root: Path) -> ReleaseStore:
    return ReleaseStore(root / "research" / "strategy_registry.sqlite")


def _portfolio(root: Path, *names: str) -> None:
    lines = "".join(f"  {name}: {{weight: 0.05}}\n" for name in names)
    (root / "config" / "portfolio_paper.yaml").write_text(
        f"strategies:\n{lines}\nrisk:\n  initial_equity: 100000\n", encoding="utf-8"
    )


def _release(
    root: Path,
    name: str,
    returns: Sequence[float] | None = FLAT,
    *,
    closings: tuple[int, int] | None = (1, 3),
    symbols: Sequence[str] = ("AAPL",),
    release_id: str | None = None,
    run_id: str = "run-1",
    unseen_from: str | None = None,
) -> Release:
    made = release(name)
    made = replace(
        made,
        release_id=release_id or made.release_id,
        run_id=run_id,
        unseen_from=unseen_from,
        form=replace(made.form, symbols=list(symbols)),
        expected=None if returns is None else Expected(returns=list(returns), closings=closings, slippage_bps=5.0),
    )
    _releases(root).add(made)
    return made


def _check(  # noqa: PLR0913 - one argument for each column that matters
    root: Path,
    name: str,
    day: date,
    value: float | None,
    *,
    release_id: str | None = None,
    fall: float = 0.0,
    level: int = 0,
    could_open: bool = True,
    limits: tuple[float, float] | None = (0.1, 0.2),
) -> None:
    look, act = limits or (None, None)
    sql(
        root / "data" / "live_state.sqlite",
        "INSERT INTO drift_sessions (strategy_name, release_id, session_date, measured_at, begins, capital, totals, "
        "daily_return, fall, look_limit, act_limit, level, could_open) "
        "VALUES (?, ?, ?, ?, ?, 20000, '{}', ?, ?, ?, ?, ?, ?)",
        name,
        release_id or f"{name}-1",
        day.isoformat(),
        datetime.now(UTC).isoformat(),
        int(value is None),
        value,
        fall,
        look,
        act,
        level,
        int(could_open),
    )


def _traded(root: Path, name: str, returns: Sequence[float], **values: Any) -> list[date]:
    """A row that begins the measuring, and one check for each of *returns*. Returns the days of the checks."""
    days = weekdays(len(returns) + 1, END)
    _check(root, name, days[0], None, **values)
    for day, value in zip(days[1:], returns, strict=True):
        _check(root, name, day, value, **values)
    return days[1:]


def _page(web: TestClient, address: str) -> str:
    response = web.get(address)
    assert response.status_code == 200, response.text
    return text_of(response.text)


def _row(html: str, label: str) -> str:
    """The text of the row of the side by side table that *label* names."""
    start = html.index(f'<th scope="row">{label}</th>')
    return text_of(html[start : html.index("</tr>", start)])


# ── Missing things are said in words ─────────────────────────────────────────


def test_a_strategy_without_a_release_says_so(workspace: Path, web: TestClient) -> None:
    _portfolio(workspace, "gone")

    listed = _page(web, "/trading/paper/drift")
    one = _page(web, "/trading/paper/drift/gone")

    assert "No release is in use, so nothing is measured." in listed
    assert "there is no release gone" in one.lower()
    assert "No release is in use, so there is nothing to compare." in one
    assert web.get("/trading/paper/drift/gone/series").json()["days"] == []


def test_a_release_from_before_the_drift_check_is_not_measured(workspace: Path, web: TestClient) -> None:
    _portfolio(workspace, "old")
    _release(workspace, "old", None)
    _traded(workspace, "old", [0.01] * 25, limits=None)

    listed = _page(web, "/trading/paper/drift")
    one = web.get("/trading/paper/drift/old").text
    data = web.get("/trading/paper/drift/old/series").json()

    assert "Not measured: its release says nothing about what to expect" in listed
    assert "None yet" in listed
    assert "so there is no range" in text_of(one)
    assert "Not known" in _row(one, "Return a year")
    assert "Likely" not in _row(one, "Return a year")
    assert (data["low"], data["middle"], data["high"]) == (None, None, None)
    assert len(data["strategy"]) == 26


def test_a_release_with_few_backtest_days_has_no_range(workspace: Path, web: TestClient) -> None:
    _portfolio(workspace, "thin")
    _release(workspace, "thin", [0.001] * 59)
    _traded(workspace, "thin", [0.001] * 25)

    one = _page(web, "/trading/paper/drift/thin")

    assert "fewer than 60 days of its backtest, so there is no range" in one
    assert web.get("/trading/paper/drift/thin/series").json()["low"] is None


def test_too_few_days_and_trades_are_said(workspace: Path, web: TestClient) -> None:
    _portfolio(workspace, "young")
    _release(workspace, "young", run_id="aaaaaaaaaaaa")
    _traded(workspace, "young", [0.001] * 19)

    one = web.get("/trading/paper/drift/young").text

    assert "Not enough days 19 of 20 needed" in _row(one, "Return a year")
    assert "Not enough days 19 of 63 needed" in _row(one, "Closed trades in 63 sessions")
    assert "Not enough trades 0 of 10 needed" in _row(one, "Share of winners")
    assert "Not enough trades 0 of 10 orders needed" in _row(one, "Slippage of a fill")
    assert "The run of its backtest is not stored" in _row(one, "Share of winners")


def test_a_strategy_without_any_check_is_not_measured_yet(workspace: Path, web: TestClient) -> None:
    _portfolio(workspace, "new")
    _release(workspace, "new")

    one = _page(web, "/trading/paper/drift/new")

    assert "Not measured yet." in one
    assert "No day of this release is measured yet" in one
    assert "The check has not asked about this strategy." in one
    assert "The check has not changed the size of its positions." in one


# ── Figures ──────────────────────────────────────────────────────────────────


def test_figures_of_trading_are_marked_outside_the_range(workspace: Path, web: TestClient) -> None:
    _portfolio(workspace, "trend")
    _release(workspace, "trend")
    _traded(workspace, "trend", [0.01, -0.01] * 10)

    one = web.get("/trading/paper/drift/trend").text

    # The backtest: every day 0.1%, so a year is 1.001^252 - 1 and it never falls.
    yearly, fall = _row(one, "Return a year"), _row(one, "Largest fall")
    assert "28.64% Over 100 days" in yearly
    # Trading: 0.9999^10 - 1 in 20 days, compounded to 252 days.
    assert "\u22121.25% Likely: 28.64% to 28.64% Below the range" in yearly
    # The highest point is after the first day, at 1.01.
    assert "1.09% Likely: 0.00% to 0.00% Larger than usual" in fall
    assert "0.00" in _row(one, "Sharpe ratio")


def test_the_trades_of_trading_and_of_the_backtest(workspace: Path, web: TestClient) -> None:
    _portfolio(workspace, "trend")
    made = _release(workspace, "trend", run_id="aaaaaaaaaaaa", unseen_from="2025-06-01")
    database = workspace / "research" / "strategy_registry.sqlite"
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.executescript(_TABLES)
        connection.execute(
            "INSERT INTO backtest_strategies (run_id, position, strategy, parameters, symbols, extra_symbols, metrics) "
            "VALUES (?, 0, ?, '{}', '[]', '[]', '{}')",
            (made.run_id, made.form.strategy),
        )
        # 10 trades on unseen days: 5 long gain 4%, 5 short lose 2%. One before them does not count.
        trades = [("long", 104.0, "2025-07-01")] * 5 + [("short", 102.0, "2025-07-02")] * 5
        trades.append(("long", 300.0, "2025-05-30"))
        connection.executemany(
            "INSERT INTO backtest_trades (run_id, number, strategy, symbol, side, entry_price, exit_price, exit_day) "
            "VALUES (?, ?, ?, 'AAPL', ?, 100, ?, ?)",
            [(made.run_id, number, made.form.strategy, *trade) for number, trade in enumerate(trades)],
        )
    days = _traded(workspace, "trend", [0.001] * 70)
    state = workspace / "data" / "live_state.sqlite"
    # 10 closings in the last 63 sessions: 6 gain 10%, 4 lose 5%.
    for number, day in enumerate(days[-10:]):
        at = datetime.combine(day, time(15), tzinfo=UTC)
        add_trade(state, "trend", at.replace(hour=14), "BUY", 10, 100.0)
        add_trade(state, "trend", at, "SELL", 10, 110.0 if number < 6 else 95.0, reason="signal")
        sql(
            state,
            "INSERT INTO drift_orders (perm_id, strategy_name, release_id, symbol, session_date, reference_price, "
            "fill_price, cost_bps, assumed_bps) VALUES (?, 'trend', 'trend-1', 'AAPL', ?, 100, 100.1, 10, 5)",
            number + 1,
            day.isoformat(),
        )
    sql(state, "UPDATE strategy_trades SET release_id = 'trend-1'")

    one = web.get("/trading/paper/drift/trend").text

    assert "50.00% Of 10 closed trades" in _row(one, "Share of winners")
    assert "4.00%" in _row(one, "Average winner")
    assert "\u22122.00%" in _row(one, "Average loser")
    assert "60.00% Of 10 closed trades" in _row(one, "Share of winners")
    assert "10.00%" in _row(one, "Average winner")
    assert "\u22125.00%" in _row(one, "Average loser")
    counts = _row(one, "Closed trades in 63 sessions")
    assert "1 to 3" in counts
    assert "9.0 on average Backtest: 1 to 3 Above the range" in counts
    assert "10 Backtest: 1 to 3 Above the range" in counts
    slippage = _row(one, "Slippage of a fill")
    assert "0.05% Assumed" in slippage
    assert "0.10% Of 10 orders" in slippage


def test_the_last_60_sessions_stand_for_themselves(workspace: Path, web: TestClient) -> None:
    _portfolio(workspace, "trend")
    _release(workspace, "trend")
    _traded(workspace, "trend", [-0.01] * 20 + [0.001] * 60)

    one = web.get("/trading/paper/drift/trend").text

    # Since it began: 0.99^20 * 1.001^60 in 80 days. The last 60: 0.1% a day, as the backtest.
    whole = (0.99**20 * 1.001**60) ** (252 / 80) - 1
    yearly = _row(one, "Return a year")
    assert f"\u2212{abs(whole):.2%} Likely: 28.64% to 28.64% Below the range 28.64% Likely: 28.64% to 28.64%" in yearly
    assert "both columns of trading are alike" not in text_of(one)


def test_a_database_that_cannot_be_read_is_said(workspace: Path, web: TestClient) -> None:
    _portfolio(workspace, "trend")
    _release(workspace, "trend")
    (workspace / "data" / "live_state.sqlite").write_bytes(b"not a database" * 100)

    assert "live_state.sqlite cannot be read" in _page(web, "/trading/paper/drift")
    assert "live_state.sqlite cannot be read" in _page(web, "/trading/paper/drift/trend")


def test_closings_are_not_judged_while_it_could_not_open_in_full_size(workspace: Path, web: TestClient) -> None:
    _portfolio(workspace, "trend")
    _release(workspace, "trend")
    _traded(workspace, "trend", [0.001] * 70, could_open=False)

    counts = _row(web.get("/trading/paper/drift/trend").text, "Closed trades in 63 sessions")

    assert "Not judged, as it could not always open in full size" in counts
    assert "Below the range" not in counts


def test_the_curve_and_its_range_by_day(workspace: Path, web: TestClient) -> None:
    _portfolio(workspace, "trend")
    _release(workspace, "trend")
    days = _traded(workspace, "trend", [0.01, 0.01])

    data = web.get("/trading/paper/drift/trend/series").json()
    table = _page(web, "/parts/trading/paper/drift/trend/values")

    assert data["days"][1:] == [day.isoformat() for day in days]
    assert data["strategy"] == [0.0, 1.0, 2.01]
    assert data["low"] == data["middle"] == data["high"] == [0.0, 0.1, 0.2001]
    assert "2.01%" in table
    assert "95 of 100 are below" in table


def test_a_new_release_starts_a_new_curve_and_keeps_the_old_prompts(workspace: Path, web: TestClient) -> None:
    _portfolio(workspace, "trend")
    _release(workspace, "trend", release_id="first")
    _traded(workspace, "trend", [0.05] * 5, release_id="first")
    _release(workspace, "trend", release_id="second")
    _traded(workspace, "trend", [0.01], release_id="second")
    sql(
        workspace / "data" / "live_state.sqlite",
        "INSERT INTO drift_prompts (strategy_name, release_id, raised_at, session_date, level, reason, done, "
        "answered_at, answer, note) VALUES ('trend', 'first', ?, '2026-03-02', 2, 'It fell <b>far</b>', NULL, ?, "
        "'keep', '<script>alert(1)</script>')",
        datetime.now(UTC).isoformat(),
        datetime.now(UTC).isoformat(),
    )
    sql(
        workspace / "data" / "live_state.sqlite",
        "INSERT INTO size_changes (strategy_name, changed_at, factor, reason) VALUES ('trend', ?, 0.5, 'fall of 12%')",
        datetime.now(UTC).isoformat(),
    )

    response = web.get("/trading/paper/drift/trend")
    listed = web.get("/trading/paper/drift").text

    assert web.get("/trading/paper/drift/trend/series").json()["strategy"] == [0.0, 1.0]
    assert "of an earlier release" in text_of(response.text)
    assert "Keep trading" in response.text
    assert "New positions get half their size" in response.text
    for html in (response.text, listed):
        assert "<script>alert(1)" not in html
        assert "<b>far</b>" not in html
    assert "&lt;script&gt;alert(1)" in response.text


def test_those_that_need_a_look_come_first_and_an_open_prompt_links_to_the_overview(
    workspace: Path, web: TestClient
) -> None:
    _portfolio(workspace, "aaa", "zzz")
    _release(workspace, "aaa")
    _release(workspace, "zzz")
    _traded(workspace, "aaa", [0.001])
    _traded(workspace, "zzz", [-0.15], fall=0.15, level=1)
    sql(
        workspace / "data" / "live_state.sqlite",
        "INSERT INTO drift_prompts (strategy_name, release_id, raised_at, session_date, level, reason) "
        "VALUES ('zzz', 'zzz-1', ?, '2026-03-20', 1, 'It fell by 15%')",
        datetime.now(UTC).isoformat(),
    )

    html = web.get("/trading/paper/drift").text

    assert html.index("drift/zzz") < html.index("drift/aaa")
    assert '<a href="/">Waits for your answer</a>' in html
    assert "15.00%" in html
    assert "Look at 10.00%, soon at 20.00%" in text_of(html)


# ── Do the strategies differ ─────────────────────────────────────────────────


def _research(root: Path, made: Release, days: dict[date, float], *, run_id: str) -> None:
    """A finished check whose unseen days are *days*: the first half from its walk-forward, the rest from its run."""
    database = root / "research" / "strategy_registry.sqlite"
    store = ResearchStore(database)
    ordered = sorted(days)
    tested, kept = ordered[: len(ordered) // 2], ordered[len(ordered) // 2 :]

    def step(kind: str, source: str | None, result: dict[str, Any], walked: list[date]) -> str:
        step_id = store.begin(
            NewStep(
                strategy=made.form.strategy,
                version=None,
                step=kind,
                fingerprint=made.form.fingerprint,
                parameters={},
                symbol="AAPL",
                schedule="daily",
                provider="ibkr",
                start=ordered[0],
                settings={},
                code_version=None,
                created_by="operator",
                batch=None,
                source_step=source,
            )
        )
        store.finish(
            step_id,
            result=result,
            first_day=ordered[0],
            last_day=ordered[-1],
            days=[ResearchDay(1, day, days[day]) for day in walked],
        )
        return step_id

    walk = step("walk_forward", None, {}, tested)
    check = step("check", walk, {"unseen_from": kept[0].isoformat()}, [])
    store.progress(check, 1.0, run_id=run_id)
    equity, rows = 1000.0, [(run_id, tested[-1].isoformat(), made.form.strategy, 1000.0)]
    for day in kept:
        equity *= 1 + days[day]
        rows.append((run_id, day.isoformat(), made.form.strategy, equity))
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.executescript(_TABLES)
        connection.execute(
            "INSERT INTO backtest_runs (run_id, status, created_at, request, settings, initial_equity) "
            "VALUES (?, 'finished', '', '{}', '{}', 1000)",
            (run_id,),
        )
        connection.executemany(
            "INSERT INTO backtest_equity (run_id, day, strategy, currency, equity) VALUES (?, ?, ?, 'GBP', ?)", rows
        )


def _member(root: Path, number: int, values: Sequence[float], *, symbol: str = "AAPL") -> str:
    """A strategy with a release and the dated days of its backtest."""
    name = f"s{number:02d}"
    days = dict(zip(weekdays(len(values), END), values, strict=True))
    # The parameters give each its own fingerprint, so that each finds its own check.
    made = release(name)
    made = replace(
        made,
        form=replace(made.form, symbols=[symbol], parameters={"number": number}),
        expected=Expected(returns=[days[day] for day in sorted(days)], closings=None, slippage_bps=5.0),
    )
    _releases(root).add(made)
    _research(root, made, days, run_id=f"{number:012x}")
    return name


def _wave(length: int = 200) -> list[float]:
    """Ups and downs that differ from week to week."""
    return [0.01 * (((number // 5) * 7) % 11 - 5) / 5 for number in range(length)]


def test_one_strategy_has_nothing_to_compare_with(workspace: Path, web: TestClient) -> None:
    _portfolio(workspace, _member(workspace, 1, _wave()))

    html = _page(web, "/trading/paper/drift")

    assert "A comparison needs at least two strategies" in html
    assert "Do their days move together?" not in html


def test_two_strategies_that_do_the_same_are_marked(workspace: Path, web: TestClient) -> None:
    _portfolio(workspace, _member(workspace, 1, _wave()), _member(workspace, 2, _wave()))

    html = _page(web, "/trading/paper/drift")

    assert "1.00 200 shared days Very alike" in html
    assert "Are they far down at the same time?" in html
    assert "In trading" not in html


@pytest.mark.parametrize(("length", "marked"), [(200, False), (600, True)])
def test_days_on_which_both_are_far_down(workspace: Path, web: TestClient, length: int, marked: bool) -> None:
    # Every drawn year of these days falls by 1 - 0.999^252, and half of that is the mark of a deep day.
    half = (1 - 0.999**252) / 2
    deep = sum(1 - 0.999**day > half for day in range(1, length + 1))
    falling = [-0.001] * length
    _portfolio(workspace, _member(workspace, 1, falling), _member(workspace, 2, falling))

    html = _page(web, "/trading/paper/drift")

    assert f"{deep / length:.2%} {deep} of {length} days" in html
    assert ("Often together 100" in html or f"{length} days Often together" in html) is marked


def test_other_opening_hours_are_compared_by_weeks(workspace: Path, web: TestClient) -> None:
    _portfolio(workspace, _member(workspace, 1, _wave()), _member(workspace, 2, _wave(), symbol="VUAG"))

    html = _page(web, "/trading/paper/drift")

    assert "shared weeks" in html
    assert "shared days" not in html


def test_after_sixty_days_together_trading_has_its_own_figure(workspace: Path, web: TestClient) -> None:
    first, second = _member(workspace, 1, _wave()), _member(workspace, 2, _wave())
    _portfolio(workspace, first, second)
    _traded(workspace, first, _wave(60))
    _traded(workspace, second, [-value for value in _wave(60)])

    html = _page(web, "/trading/paper/drift")

    assert "In trading: \u22121.00" in html


def test_twelve_strategies_make_a_grid_of_twelve(workspace: Path, web: TestClient) -> None:
    names = [_member(workspace, number, _wave(80)) for number in range(1, 13)]
    _portfolio(workspace, *names)

    html = web.get("/trading/paper/drift").text

    assert html.count('class="pair-grid"') == 2
    assert html.count("Itself") == 24
    assert text_of(html).count("1.00 80 shared days Very alike") == 12 * 11


def test_a_release_whose_days_cannot_be_found_is_left_out_by_name(workspace: Path, web: TestClient) -> None:
    _portfolio(workspace, "lost", _member(workspace, 1, _wave()), _member(workspace, 2, _wave()))
    _release(workspace, "lost")

    html = _page(web, "/trading/paper/drift")

    assert "lost: the dates of the days of its backtest are not found in research." in html


# ── Addresses ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "address",
    [
        "/trading/other/drift",
        "/trading/paper/drift/nothing",
        "/trading/other/drift/trend",
        "/trading/paper/drift/No%20Name",
        "/trading/paper/drift/__orphan__",
        "/trading/paper/drift/nothing/series",
        "/parts/trading/paper/drift/nothing/values",
    ],
)
def test_unknown_accounts_and_strategies_are_not_found(workspace: Path, web: TestClient, address: str) -> None:
    _portfolio(workspace, "trend")

    assert web.get(address).status_code == 404


def test_the_links_to_the_pages(workspace: Path, web: TestClient) -> None:
    _portfolio(workspace, "trend")
    _release(workspace, "trend")

    assert 'href="/trading/paper/drift"' in web.get("/trading/paper/risk").text
    assert 'href="/trading/paper/drift/trend"' in web.get("/trading/paper/strategy/trend").text
