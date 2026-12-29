"""Orders for the opening auction on paper TWS, through the real morning run. One attempt a day.

Two steps, on an account that is otherwise empty:

1. During any US session, buy the share that the next morning's run sells.
   It stays in the account overnight::

       pytest tests/e2e/test_paper_auction.py -k prepare --run-tws -m requires_tws

   Then, in the same session, buy the shares of a universe strategy that the
   next morning rebalances. Without this step the morning only buys for it::

       pytest tests/e2e/test_paper_auction.py -k basket --run-tws -m requires_tws

2. On the next trading day, start this between 08:30 and 09:15 New York time.
   It ends at about 09:40 and closes everything it bought::

       pytest tests/e2e/test_paper_auction.py -k morning --run-tws -m requires_tws

Both need the environment variable ``ATLAS_PAPER_FOLDER``: a folder outside the
project, where the databases of the test are kept from one step to the next.
"""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, time
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import pytest

from src.core.contracts import EquityContract
from src.execution.orders.risk import BracketPolicy
from tests.e2e.harness import Atlas, signal
from tests.e2e.paper_account import OpenOrder, PaperAccount
from tests.e2e.test_paper_tws import PaperTws


if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = pytest.mark.requires_tws

_REPO_ROOT = Path(__file__).resolve().parents[2]
_ET = ZoneInfo("America/New_York")
_WHOLE_MORNING_SECONDS = 100 * 60.0
_WEIGHT = 0.25
_BASKET = ["PEP", "INTC", "CSCO"]
_BASKET_BEFORE = {"PEP": 2, "CSCO": 1}
"""The morning halves PEP, closes CSCO and opens INTC."""


def _now() -> time:
    return datetime.now(_ET).time()


@pytest.fixture
def tws(monkeypatch: pytest.MonkeyPatch) -> Iterator[PaperTws]:
    """A workspace in ``ATLAS_PAPER_FOLDER``. The account keeps what the test leaves in it."""
    name = os.environ.get("ATLAS_PAPER_FOLDER")
    if not name:
        pytest.skip("ATLAS_PAPER_FOLDER is not set")
    folder = Path(name)
    folder.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(folder)
    monkeypatch.setenv("DATA_DIR", str(folder))
    workspace = PaperTws(folder, monkeypatch, _REPO_ROOT)
    assert workspace.config["ibkr"]["trading_mode"] == "paper"
    workspace.config["risk"].update(price_cap_pct=2.0)
    workspace.config["capital"]["strategy_weights"] = {"trend": _WEIGHT}
    workspace.account = PaperAccount(workspace.config["ibkr"]["host"], int(workspace.config["ibkr"]["port"]))
    try:
        yield workspace
    finally:
        workspace.account.disconnect()


def test_prepare_a_position_for_the_next_open(tws: PaperTws) -> None:
    if tws.account.positions() or tws.account.open_orders():
        pytest.skip("the paper account holds positions or orders")

    async def buy(atlas: Atlas) -> None:
        await tws.ready(atlas)
        await tws.want(atlas, 1, "KO")
        await atlas.stop()

    assert tws.run_live(buy) == 0
    assert tws.account.positions() == {"KO": 1}


def _no_plan(_data: Any) -> dict[str, Any]:
    msg = "the basket must not run during the session"
    raise AssertionError(msg)


def test_buy_the_basket_to_rebalance(tws: PaperTws) -> None:
    if tws.account.positions() != {"KO": 1}:
        pytest.skip("run the prepare step first, on an otherwise empty account")
    if not time(9, 35) <= _now() <= time(15, 45):
        pytest.skip("the market is closed or about to close")
    orders_before = {(o.symbol, o.action, o.kind, o.quantity) for o in tws.account.open_orders()}
    tws.config["capital"]["strategy_weights"]["basket"] = _WEIGHT
    tws.add_universe_strategy("basket", _BASKET, _no_plan, weight=_WEIGHT)

    async def buy(atlas: Atlas) -> None:
        await tws.ready(atlas)
        manager = atlas.execution_manager
        assert manager is not None
        await atlas.until(lambda: manager.is_strategy_registered("basket"), "the basket to be active")
        for symbol, quantity in _BASKET_BEFORE.items():
            price = await asyncio.to_thread(tws.account.price, symbol)
            result = await manager.submit_signal(
                strategy_name="basket",
                signal=signal(quantity, stop=0.01, goal=99_999, price=round(price * 1.01, 2)),
                contract=EquityContract(symbol=symbol),
                last_price=price,
                bar_close_time=datetime.now(UTC),
                timeframe="1 day",
                bracket_policy=BracketPolicy.EXEMPT,
                strategy_type="universe",
            )
            assert result.status == "submitted", result.rejection_reason
        await atlas.until(
            lambda: all(atlas.held("basket", symbol) == held for symbol, held in _BASKET_BEFORE.items()),
            "the basket",
            timeout=60,
        )
        await atlas.stop()

    assert tws.run_live(buy) == 0
    assert tws.account.positions() == {"KO": 1, **_BASKET_BEFORE}
    assert {(o.symbol, o.action, o.kind, o.quantity) for o in tws.account.open_orders()} == orders_before


def test_morning_run(tws: PaperTws) -> None:
    """L4 and L6: exits, entries with and without a price, and a universe rebalance, all in one auction."""
    held_before = tws.account.positions()
    if held_before not in ({"KO": 1}, {"KO": 1, **_BASKET_BEFORE}):
        pytest.skip("run the prepare step first, on an otherwise empty account")
    if "PEP" in held_before:
        basket_orders = {("PEP", "SELL", "MKT", "OPG"), ("CSCO", "SELL", "MKT", "OPG"), ("INTC", "BUY", "LMT", "OPG")}
    else:
        basket_orders = {("PEP", "BUY", "LMT", "OPG"), ("INTC", "BUY", "LMT", "OPG")}
    if not time(8, 30) <= _now() <= time(9, 15):
        pytest.skip("start this between 08:30 and 09:15 in New York")

    def close_of(data: Any) -> float:
        return float(data["close"].iloc[-1])

    def enter(data: Any, through: float | None) -> dict[str, Any]:
        close = close_of(data)
        price = round(close * through, 2) if through else None
        return signal(1, stop=round(close * 0.9, 2), goal=round(close * 1.1, 2), price=price)

    def basket(data: dict[str, Any]) -> dict[str, Any]:
        capital = _WEIGHT * tws.config["risk"].get("initial_equity_usd", 100_000)
        return {
            "positions": {symbol: 1.5 * close_of(data[symbol]) / capital for symbol in ("PEP", "INTC")},
            "confidence": 1.0,
            "metadata": {},
        }

    tws.add_strategy("trend", lambda _data: signal(0, stop=1, goal=1000), symbol="KO", weight=_WEIGHT)
    tws.add_strategy("opener", lambda data: enter(data, None), symbol="AAPL", weight=_WEIGHT)
    tws.add_strategy("priced", lambda data: enter(data, 1.015), symbol="MSFT", weight=_WEIGHT)
    tws.add_universe_strategy("basket", _BASKET, basket, weight=_WEIGHT)
    before_open: list[OpenOrder] = []

    async def script(atlas: Atlas) -> None:
        await atlas.until(lambda: _now() >= time(9, 22), "the morning run", timeout=_WHOLE_MORNING_SECONDS)
        before_open.extend(await asyncio.to_thread(tws.account.open_orders))
        await atlas.until(lambda: _now() >= time(9, 38), "the open", timeout=_WHOLE_MORNING_SECONDS)
        positions = await asyncio.to_thread(tws.account.positions)
        orders = await asyncio.to_thread(tws.account.open_orders)
        print("orders before the open:", *before_open, sep="\n  ")
        print("positions after the open:", positions)
        print("orders after the open:", *orders, sep="\n  ")
        assert {
            (o.symbol, o.action, o.kind, o.tif)
            for o in before_open
            if o.action == "BUY" or o.symbol not in {"AAPL", "MSFT"}  # leave out the stops and targets of the entries
        } == basket_orders | {
            ("KO", "SELL", "MKT", "OPG"),
            ("AAPL", "BUY", "LMT", "OPG"),
            ("MSFT", "BUY", "LMT", "DAY"),
        }
        assert positions == {"AAPL": 1, "MSFT": 1, "PEP": 1, "INTC": 1}
        assert {(o.symbol, o.action, o.kind) for o in orders} == {
            (symbol, "SELL", kind) for symbol in ("AAPL", "MSFT") for kind in ("LMT", "STP")
        }
        for strategy, symbol in (("opener", "AAPL"), ("priced", "MSFT"), ("basket", "PEP"), ("basket", "INTC")):
            assert atlas.held(strategy, symbol) == 1
        assert atlas.held("trend", "KO") == 0
        assert atlas.held("basket", "CSCO") == 0
        await atlas.stop()

    try:
        assert tws.run(script, timeout=_WHOLE_MORNING_SECONDS) == 0
        print(*tws.rows("audit", "SELECT * FROM order_audit"), sep="\n")
    finally:
        tws.account.clean_up()
