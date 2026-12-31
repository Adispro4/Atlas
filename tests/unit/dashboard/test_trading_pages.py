"""The trading page of an account: what it shows, what its dialogs say, and what its commands send (R24 to R31)."""

from __future__ import annotations

import os
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient

from src.core.live_api import PositionCheck, PositionDifference
from src.core.releases import ReleaseStore
from src.core.run_window import trading_lock
from src.dashboard.account_view import default_weight
from src.dashboard.actions import ActionFailed, ActionRefused
from src.dashboard.app import create_app
from src.dashboard.settings import load_settings
from tests.unit.dashboard.conftest import BASE_URL
from tests.unit.dashboard.trading_helpers import held, live_state, release, sql, strategy, write_accounts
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

    def _send(self, *command: Any) -> str:
        if self.fails is not None:
            raise self.fails
        self.sent.append(command)
        return "Done by Atlas."

    def stop(self) -> str:
        return self._send("stop")

    def pause(self, name: str) -> str:
        return self._send("pause", name)

    def resume(self, name: str, *, cause_solved: bool = False) -> str:
        return self._send("resume", name, cause_solved)

    def remove(self, name: str) -> str:
        return self._send("remove", name)

    def close_position(self, name: str, symbol: str) -> str:
        return self._send("close", name, symbol)

    def reduce_position(self, name: str, symbol: str, quantity: float) -> str:
        return self._send("reduce", name, symbol, quantity)

    def enter_price(self, trade_id: int, price: Decimal) -> str:
        return self._send("price", trade_id, price)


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
def atlas(board: Dashboard) -> Iterator[_Client]:
    """A paper process that runs: its lock is held and ``_Client`` answers."""
    client = _Client()
    board.trading["paper"].client = client  # type: ignore[assignment]
    with trading_lock("paper"):
        yield client


def _page(web: TestClient, board: Dashboard, path: str = "/trading/paper") -> str:
    board.trading["paper"]._last = None
    response = web.get(path)
    assert response.status_code == 200, response.text
    return response.text


def _post(web: TestClient, board: Dashboard, command: str, confirmed: str = "yes", **data: str) -> tuple[int, str]:
    board.trading["paper"]._last = None
    response = web.post(
        f"/trading/paper/{command}", data={"confirmed": confirmed, **data}, headers={"X-Atlas-Token": board.token}
    )
    return response.status_code, response.text


def _ask(web: TestClient, board: Dashboard, command: str, **params: str) -> str:
    board.trading["paper"]._last = None
    response = web.get(f"/trading/paper/confirm/{command}", params=params)
    assert response.status_code == 200, response.text
    return response.text


def _button(text: str, key: str) -> str:
    return text.split(f'id="ask-{key}"')[1].split("</button>")[0]


def _stamp(board: Dashboard) -> str:
    return board.portfolios["paper"].read().stamp


# ── What the page shows ──────────────────────────────────────────────────


def test_a_stopped_account(web: TestClient, board: Dashboard, account: Account) -> None:
    make_databases(account.state_db, account.audit_db, positions=0)
    now = datetime.now(UTC).isoformat()
    sql(
        account.state_db,
        "INSERT INTO strategy_positions (strategy_name, symbol, side, quantity, avg_entry_price, entry_time, "
        "last_update_time) VALUES ('trend', 'AAPL', 'long', 10, 101.5, ?, ?)",
        now,
        now,
    )
    sql(
        account.state_db,
        "INSERT INTO strategy_state (strategy_name, current_state, transition_reason, last_transition_at, "
        "isolation_count) VALUES ('trend', 'paused', 'graceful_shutdown', ?, 0)",
        now,
    )

    text = _page(web, board)

    assert "Atlas is not running. Pause, resume, close and reduce are not possible now." in text
    assert "Shown as Atlas last recorded it." in text
    assert "It goes on at the next start of Atlas." in text
    assert "10 long at USD" in text
    assert "disabled" in _button(text, "close-trend-AAPL")
    assert "disabled" in _button(text, "pause-trend")
    assert "disabled" in _button(text, "resume-trend")
    assert "disabled" in _button(text, "stop-account")
    assert "disabled" not in _button(text, "start-account")
    assert "Close what it holds before you take it out." in text
    assert "Its backtest" in text
    assert "/backtests/run-1" in text
    assert "Release of 2 Mar 2026" in text
    assert "Weights add up to 25.00%" in text


def test_a_running_account(web: TestClient, board: Dashboard, atlas: _Client) -> None:
    atlas.answer = live_state(
        strategy("trend", positions=[held()], working_orders=1, no_entries="its release changed <b>"),
        strategy("orphan", "no_strategy", release_id=None, running=False, positions=[held("MSFT", "-3")]),
        next_runs=[{"city": "London", "at": "2026-03-02T07:30:00+00:00"}],
        halted_today=True,
    )

    text = _page(web, board)

    assert "Running" in text
    assert "Connected to IBKR, since" in text
    assert "London: <time" in text
    assert "The daily loss limit was reached." in text
    assert "It opens no positions: its release changed &lt;b&gt;" in text
    assert "Belongs to no strategy" in text
    assert "3 short at" in text
    assert "Orders at IBKR that have not filled: 1." in text
    assert "disabled" not in _button(text, "close-orphan-MSFT")
    assert "disabled" not in _button(text, "reduce-orphan-MSFT")
    assert "ask-pause-orphan" not in text
    assert "disabled" not in _button(text, "pause-trend")
    assert "ask-resume-trend" not in text
    assert "ask-take-out-trend" not in text
    assert "disabled" not in _button(text, "stop-account")
    assert "disabled" in _button(text, "start-account")
    assert web.get("/parts/trading/paper").status_code == 200


def test_a_strategy_stopped_after_errors(web: TestClient, board: Dashboard, atlas: _Client) -> None:
    atlas.answer = live_state(
        strategy(
            "trend",
            "disabled",
            running=False,
            reason="ValueError in generate_signals",
            times_stopped=3,
            needs_confirmation=True,
            positions=[held()],
        )
    )

    text = _page(web, board)
    dialog = _ask(web, board, "resume", name="trend")

    assert "Stopped after repeated errors" in text
    assert "Its closing rule does not run, because its code failed. Stop-loss and target stay at IBKR." in text
    assert "ask-reduce-trend" not in text, "Atlas reduces only for a strategy that is active or paused"
    assert "disabled" not in _button(text, "close-trend-AAPL")
    assert "3 times so far" in dialog
    assert "ValueError in generate_signals" in dialog
    assert 'name="cause_solved" value="yes" required' in dialog


def test_paused_once_needs_no_tick(web: TestClient, board: Dashboard, atlas: _Client) -> None:
    atlas.answer = live_state(strategy("trend", "paused", reason="paused by the operator"))

    dialog = _ask(web, board, "resume", name="trend")

    assert "open positions again" in dialog
    assert "cause_solved" not in dialog


@pytest.mark.parametrize(
    ("change", "words"),
    [
        ("file", "The portfolio file was changed after Atlas started."),
        ("added", "Not started yet: trend."),
        ("removed", "No longer in the portfolio: gone."),
        ("release", "trend has a newer release than the one that runs."),
    ],
)
def test_changes_that_wait_for_a_restart(
    web: TestClient, board: Dashboard, account: Account, atlas: _Client, change: str, words: str
) -> None:
    later = datetime.now(UTC) + timedelta(hours=1)
    assert account.portfolio_file is not None
    atlas.answer = live_state(strategy("trend"), started_at=later)
    assert "Changes wait for a restart" not in _page(web, board)

    if change == "file":
        atlas.answer = live_state(strategy("trend"), started_at=datetime.now(UTC) - timedelta(hours=1))
        now = time.time()
        os.utime(account.portfolio_file, (now, now))
    elif change == "added":
        atlas.answer = live_state(started_at=later)
    elif change == "removed":
        atlas.answer = live_state(strategy("trend"), strategy("gone"), started_at=later)
    else:
        ReleaseStore(account.releases_db).add(
            type(release("trend"))(**{**vars(release("trend")), "release_id": "trend-2"})
        )
    text = _page(web, board)

    assert words in text
    assert "disabled" not in _button(text, "restart-account")


def test_apply_waits_around_a_morning_run(web: TestClient, board: Dashboard, atlas: _Client) -> None:
    atlas.answer = live_state(started_at=datetime.now(UTC), busy_until=datetime(2026, 3, 2, 14, 40, tzinfo=UTC))

    text = _page(web, board)

    assert "disabled" in _button(text, "restart-account")
    assert "Try again after 14:40" in text


def test_the_last_check_and_difference_in_words(web: TestClient, board: Dashboard, atlas: _Client) -> None:
    difference = PositionDifference(
        symbol="AAPL", atlas="10", broker="8", shares={"trend": "-1", "orphan": "-1"}, paused=["trend"],
        price_known=False,
    )  # fmt: skip
    found = PositionCheck(at=datetime.now(UTC), occasion="reconnection", result="taken over", differences=[difference])
    atlas.answer = live_state(last_check=found, last_difference=found)

    text = _page(web, board)

    assert "after a lost connection" in text
    assert "AAPL: Atlas had 10, IBKR had 8. Changed for trend -1, no strategy -1. Paused: trend." in text
    assert "IBKR did not report the price." in text


def test_a_trade_without_a_price(web: TestClient, board: Dashboard, account: Account) -> None:
    make_databases(account.state_db, account.audit_db, positions=0)
    sql(
        account.state_db,
        "INSERT INTO strategy_trades (strategy_name, symbol, trade_time, side, quantity, fill_price, perm_id, "
        "price_unknown) VALUES ('trend', 'AAPL', '2026-03-02T10:00:00+00:00', 'SELL', 2, 99.5, 0, 1)",
    )

    stopped = _page(web, board)
    assert "python live.py price --trade N --price P --config" in stopped
    assert 'name="price"' not in stopped

    client = _Client()
    board.trading["paper"].client = client  # type: ignore[assignment]
    with trading_lock("paper"):
        running = _page(web, board)
        dialog = _ask(web, board, "price", trade="1", price="101.25")
        status, text = _post(web, board, "price", trade="1", price="101.25")
        wrong = _ask(web, board, "price", trade="1", price="-1")
        unknown = _ask(web, board, "price", trade="9", price="1")

    assert 'name="price"' in running
    assert "counts with a price of 101.25 USD instead of 99.5" in dialog
    assert (status, client.sent) == (200, [("price", 1, Decimal("101.25"))])
    assert "Done by Atlas." in text
    assert "cannot be below zero" in wrong
    assert "does not wait for a price" in unknown


@pytest.mark.parametrize(
    ("weights", "expected"),
    [([], "10"), ([0.25], "10"), ([0.95], "5"), ([0.5, 0.5], None), ([0.7, 0.3], None), ([0.999], "0.1")],
)
def test_the_weight_that_is_offered(weights: list[float], expected: str | None) -> None:
    assert default_weight(weights) == expected


def test_releases_that_can_be_added(web: TestClient, board: Dashboard, account: Account) -> None:
    ReleaseStore(account.releases_db).add(release("real", level="live"))

    text = _page(web, board)

    assert "Add to paper trading" in text
    assert 'name="weight" value="10"' in text
    assert "ask-add-other" in text
    assert "ask-add-trend" not in text
    assert "ask-add-real" not in text
    live = _page(web, board, "/trading/live")
    assert "ask-add-" not in live


@pytest.mark.parametrize("broken", ["portfolio", "releases", "state", "config", "dashboard"])
def test_the_page_stays_up_when_something_is_broken(
    web: TestClient, board: Dashboard, account: Account, broken: str
) -> None:
    garbage = b"not a database " * 500
    if broken == "portfolio":
        assert account.portfolio_file is not None
        account.portfolio_file.write_text("strategies: [<script>", encoding="utf-8")
    elif broken == "releases":
        account.releases_db.write_bytes(garbage)
    elif broken == "state":
        account.state_db.parent.mkdir(exist_ok=True)
        account.state_db.write_bytes(garbage)
        account.audit_db.write_bytes(garbage)
    elif broken == "config":
        account.config_path.unlink()
    else:
        board.database.path.write_bytes(garbage)

    text = _page(web, board)

    assert "<script>" not in text.split("</head>")[1]
    assert web.get("/parts/trading/paper").status_code == 200
    assert web.get("/parts/status").status_code == 200
    assert "Stop trading" in _ask(web, board, "stop")
    words = {"portfolio": "cannot be read", "releases": "cannot be read", "state": "cannot be read"}
    assert words.get(broken, "Strategies") in text


def test_the_reason_of_a_failed_start_is_escaped(web: TestClient, board: Dashboard, account: Account) -> None:
    account.log_dir.mkdir(exist_ok=True)
    account.log_file.write_text(
        '{"level": "INFO", "message": "Starting live system"}\n'
        '{"level": "CRITICAL", "message": "<img src=x onerror=alert(1)>"}\n',
        encoding="utf-8",
    )

    text = _page(web, board)

    assert "Why it ended" in text
    assert "&lt;img src=x" in text
    assert "<img" not in text


def test_an_unknown_account_and_command(web: TestClient, board: Dashboard) -> None:
    for path in ("/trading/nope", "/parts/trading/nope", "/trading/nope/confirm/start", "/trading/paper/confirm/nope"):
        assert web.get(path).status_code == 404, path


# ── Commands ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("command", "data", "sent", "action"),
    [
        ("pause", {"name": "trend"}, ("pause", "trend"), "trading.pause"),
        ("resume", {"name": "trend"}, ("resume", "trend", False), "trading.resume"),
        ("resume", {"name": "trend", "cause_solved": "yes"}, ("resume", "trend", True), "trading.resume"),
        ("close", {"name": "trend", "symbol": "AAPL"}, ("close", "trend", "AAPL"), "trading.close"),
        (
            "reduce",
            {"name": "orphan", "symbol": "AAPL", "quantity": "4"},
            ("reduce", "orphan", "AAPL", 4.0),
            "trading.reduce",
        ),
        ("stop", {}, ("stop",), "trading.stop"),
    ],
)
def test_commands_reach_atlas_and_are_recorded(
    web: TestClient,
    board: Dashboard,
    atlas: _Client,
    command: str,
    data: dict[str, str],
    sent: tuple[object, ...],
    action: str,
) -> None:
    status, text = _post(web, board, command, **data)

    assert status == 200, text
    assert atlas.sent == [sent]
    assert "notice-good" in text
    record = board.database.recent_actions()[0]
    assert (record.action, record.status, record.from_address) == (action, "done", "testclient")


@pytest.mark.parametrize(
    "command", ["start", "stop", "restart", "pause", "resume", "close", "reduce", "add", "take-out"]
)
def test_a_command_without_confirmation_is_refused(
    web: TestClient, board: Dashboard, atlas: _Client, command: str
) -> None:
    status, text = _post(web, board, command, confirmed="", name="trend", symbol="AAPL", quantity="1", weight="10")

    assert status == 400
    assert "needs to be confirmed" in text
    assert atlas.sent == []


@pytest.mark.parametrize(
    ("command", "data", "words"),
    [
        ("pause", {"name": "../x"}, "not the name of a strategy"),
        ("close", {"name": "trend", "symbol": "a b"}, "not a symbol"),
        ("reduce", {"name": "trend", "symbol": "AAPL", "quantity": "0"}, "more than zero"),
        ("reduce", {"name": "trend", "symbol": "AAPL", "quantity": "nan"}, "must be a number"),
        ("reduce", {"name": "trend", "symbol": "AAPL", "quantity": "1e999"}, "more than zero"),
        ("price", {"trade": "x", "price": "1"}, "not the number of a trade"),
        ("add", {"name": "other", "weight": "101"}, "at most 100%"),
        ("add", {"name": "other", "weight": "ten"}, "must be a number"),
    ],
)
def test_wrong_values_reach_nobody(
    web: TestClient, board: Dashboard, atlas: _Client, command: str, data: dict[str, str], words: str
) -> None:
    status, text = _post(web, board, command, **data)

    assert status == 400, text
    assert words in text
    assert atlas.sent == []


@pytest.mark.parametrize(
    ("error", "status"), [(ActionRefused("Atlas refused."), 400), (ActionFailed("Nobody knows."), 500)]
)
def test_what_atlas_answers_is_shown_beside_the_button(
    web: TestClient, board: Dashboard, atlas: _Client, error: Exception, status: int
) -> None:
    atlas.fails = error

    found, text = _post(web, board, "pause", name="trend")

    assert (found, str(error) in text, "notice-bad" in text) == (status, True, True)


def test_adding_and_taking_out(web: TestClient, board: Dashboard, atlas: _Client, account: Account) -> None:
    dialog = _ask(web, board, "add", name="other", weight="10", stamp=_stamp(board))
    assert "weight of 10.00%. The weights then add up to 35.00%" in dialog

    status, text = _post(web, board, "add", name="other", weight="10", stamp=_stamp(board))
    assert (status, list(board.portfolios["paper"].read().portfolio.strategies)) == (200, ["trend", "other"]), text

    old = _stamp(board)
    status, text = _post(web, board, "take-out", name="trend", stamp=old)
    assert (status, atlas.sent) == (200, [("remove", "trend")]), text
    status, text = _post(web, board, "take-out", name="other", stamp=old)
    assert status == 400
    assert "has changed since this page was loaded" in text


def test_start_is_refused_while_it_runs(web: TestClient, board: Dashboard, atlas: _Client) -> None:
    status, text = _post(web, board, "start")

    assert status == 400
    assert "Its state is: running" in text


def test_the_dialogs_say_what_happens(web: TestClient, board: Dashboard, atlas: _Client, account: Account) -> None:
    atlas.answer = live_state(strategy("trend", positions=[held()]))

    assert "compares orders and positions with IBKR" in _ask(web, board, "start")
    assert "Stops and targets stay at IBKR. Orders that have not filled stay there too" in _ask(web, board, "stop")
    account.config_path.write_text(
        account.config_path.read_text(encoding="utf-8") + "shutdown: {leave_orders_on_exchange: false}\n",
        encoding="utf-8",
    )
    assert "have not filled are cancelled" in _ask(web, board, "stop")
    assert "Stops and targets stay at IBKR" in _ask(web, board, "restart")
    assert "stop-loss, target and closing rule go on" in _ask(web, board, "pause", name="trend")
    assert "closes all 10 AAPL of trend" in _ask(web, board, "close", name="trend", symbol="AAPL")
    reduce = _ask(web, board, "reduce", name="trend", symbol="AAPL")
    assert 'max="10"' in reduce
    assert "holds no MSFT" in _ask(web, board, "close", name="trend", symbol="MSFT")
    assert 'hx-post="/trading/paper/stop"' in _ask(web, board, "stop")
    assert "LIVE account" not in _ask(web, board, "stop")
    assert "LIVE account" in web.get("/trading/live/confirm/start").text


def test_a_dialog_for_a_stopped_account_says_why_not(web: TestClient, board: Dashboard) -> None:
    dialog = _ask(web, board, "resume", name="trend")

    assert "Atlas is not running." in dialog
    assert "hx-post" not in dialog
