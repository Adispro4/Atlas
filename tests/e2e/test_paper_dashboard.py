"""From a new strategy to a filled order on paper TWS, everything through the pages of the dashboard.

Start this between 08:15 and 09:00 New York time, with TWS in paper mode and an
empty account. It downloads prices, tests and promotes a strategy that always
buys, sends one share to the opening auction, and closes it from the page. It
ends at about 09:40::

    pytest tests/e2e/test_paper_dashboard.py --run-tws -m requires_tws -s

The walk-forward and the check on unseen data are written into the database of
the test, because no strategy that is sure to trade is sure to pass them.
``test_from_idea_to_paper.py`` goes through them with a simulated broker.
"""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from tests.e2e.dashboard_operator import Operator
from tests.e2e.harness import Workspace
from tests.e2e.paper_account import PaperAccount
from tests.e2e.test_paper_auction import _now
from tests.passed_steps import pass_steps
from tests.unit.strategy.built import CLOSE, above, number, side, single


if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = pytest.mark.requires_tws

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SYMBOL = "KO"
_ALWAYS = single("always", long=side(above(CLOSE, number(1)), close_after=5))
_A_MORNING = 100 * 60.0


@pytest.fixture
def pc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Operator, PaperAccount]]:
    if not time(8, 15) <= _now() <= time(9, 0):
        pytest.skip("start this between 08:15 and 09:00 in New York")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    workspace = Workspace(tmp_path, monkeypatch, _REPO_ROOT)
    ibkr = workspace.config["ibkr"]
    assert ibkr["trading_mode"] == "paper"
    workspace.config["risk"]["per_strategy_max_contracts"] = 1
    account = PaperAccount(ibkr["host"], int(ibkr["port"]))
    try:
        if account.positions() or account.open_orders():
            pytest.skip("the paper account holds positions or orders, which this test would close")
        operator = Operator(workspace, _REPO_ROOT)
        try:
            yield operator, account
        finally:
            operator.end()
            account.clean_up()
    finally:
        account.disconnect()


def test_from_a_new_strategy_to_a_closed_trade(pc: tuple[Operator, PaperAccount]) -> None:
    operator, account = pc
    today = datetime.now(UTC).date()
    first = today - timedelta(days=400)

    # Prices from TWS, a backtest on the last year, and the promotion.
    operator.run_job("/backtests/download", symbols=_SYMBOL, start=f"{first:%Y%m%d}", seconds=600)
    operator.run_job("/backtests/rates", start=f"{first:%Y%m%d}", seconds=600)
    operator.save_strategy(_ALWAYS, _SYMBOL)
    start = (today - timedelta(days=300)).isoformat()
    form = {"row": "0", "name-0": "always", "weight-0": "100", "start": start}
    operator.run_job("/backtests/start", **form)
    [(run,)] = _runs(operator)
    pass_steps(Path(operator.workspace.config["storage"]["strategy_registry_db"]), run, "always")
    print(operator.run_job("/promote", run=run, strategy="always", name="always_ko")[-600:])

    # The morning run sends one share to the auction.
    operator.add_to_portfolio("always_ko", "20")
    operator.press("/trading/paper/start")
    operator.shows("/parts/trading/paper", "always_ko Active Weight 20.00%", seconds=120)
    operator.wait(lambda: _now() >= time(9, 22), "the morning run", _A_MORNING)
    orders = [(o.symbol, o.action, o.kind, o.tif) for o in account.open_orders() if o.action == "BUY"]
    print("orders before the open:", orders)
    assert orders == [(_SYMBOL, "BUY", "LMT", "OPG")]
    operator.wait(lambda: operator.held() == {("always_ko", _SYMBOL): 1}, "the fill in the auction", _A_MORNING)
    operator.shows("/parts/trading/paper", f"{_SYMBOL} 1 long at USD")
    assert account.positions() == {_SYMBOL: 1}
    print(operator.page("/parts/trading/paper"))

    # The operator closes it, and its stop and target go with it.
    operator.wait(lambda: _now() >= time(9, 33), "the market to be open", 600)
    operator.press("/trading/paper/close", name="always_ko", symbol=_SYMBOL)
    operator.wait(lambda: operator.held() == {}, "the closing order", 120)
    account.until(lambda: not account.positions() and not account.open_orders(), "an empty account")
    trades = operator.workspace.rows(
        "live_state", "SELECT side, quantity, exit_reason FROM strategy_trades ORDER BY id"
    )
    assert trades == [("BUY", 1, None), ("SELL", 1, "operator")]
    operator.press("/trading/paper/stop")
    operator.shows("/parts/trading/paper", "Atlas Stopped", seconds=90)


def _runs(operator: Operator) -> list[tuple[str]]:
    import sqlite3
    from contextlib import closing

    with closing(sqlite3.connect(operator.workspace.config["storage"]["strategy_registry_db"])) as connection:
        return connection.execute("SELECT run_id FROM backtest_runs").fetchall()
