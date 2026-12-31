"""The real live process against paper TWS, during US trading hours.

Every test needs an account without positions or orders, because the kill
switch closes everything and cleaning up afterwards does too. The tests are
skipped otherwise. They trade one share at a time.

Run with:
    pytest tests/e2e/test_paper_tws.py --run-tws -m requires_tws -v
"""

from __future__ import annotations

import asyncio
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from src.core.live_api import TOKEN_HEADER, read_token
from src.core.precision import to_execution_decimal
from tests.e2e.harness import Atlas, Workspace
from tests.e2e.paper_account import PaperAccount


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator

pytestmark = pytest.mark.requires_tws

_REPO_ROOT = Path(__file__).resolve().parents[2]
_FILL_SECONDS = 30.0
_RUN_SECONDS = 240.0


class PaperTws(Workspace):
    """A workspace connected to paper TWS."""

    account: PaperAccount

    def run_live(self, script: Callable[[Atlas], Awaitable[None]]) -> int:
        """Run one Atlas process while *script* drives it."""
        return self.run(script, timeout=_RUN_SECONDS)

    async def ready(self, atlas: Atlas) -> None:
        """Wait until Atlas may trade. ``Atlas.want()`` waits for the strategy."""
        await atlas.until(lambda: atlas.shutdown_manager, "startup", timeout=90)
        assert atlas.shutdown_manager is not None
        await asyncio.wait_for(atlas.shutdown_manager._kill_switch_monitor.equity_known.wait(), 90)
        await atlas.settle(1)

    async def want(self, atlas: Atlas, target: int, symbol: str = "AAPL") -> None:
        """Ask for a position, wait until Atlas holds it, and check that the broker agrees."""
        price = await asyncio.to_thread(self.account.price, symbol)
        side = -1 if target < 0 else 1
        result = await atlas.want(
            target,
            symbol,
            last=price,
            price=round(price * (1 + 0.01 * side), 2),
            stop=round(price * (1 - 0.1 * side), 2),
            goal=round(price * (1 + 0.1 * side), 2),
        )
        assert result.status == "submitted", result.rejection_reason
        await atlas.until(lambda: atlas.held("trend", symbol) == target, f"{target} {symbol}", timeout=_FILL_SECONDS)
        await atlas.settle(3)
        positions = await asyncio.to_thread(self.account.positions)
        assert positions.get(symbol, 0) == target
        await self.check_protection(atlas, target, symbol)

    async def check_protection(self, atlas: Atlas, held: int, symbol: str = "AAPL") -> None:
        """One stop and one target at the broker for a position, and no order without one."""
        closing = "SELL" if held > 0 else "BUY"
        expected = [("LMT", closing, 1.0), ("STP", closing, 1.0)] if held else []

        def at_broker() -> list[tuple[str, str, float]]:
            return sorted((o.kind, o.action, o.quantity) for o in self.account.open_orders() if o.symbol == symbol)

        assert await asyncio.to_thread(at_broker) == expected
        assert atlas.execution_manager is not None
        in_atlas = atlas.execution_manager.working_orders("trend", symbol)
        assert sorted((o.order_type, o.action, o.quantity) for o in in_atlas) == expected


@pytest.fixture
def tws(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[PaperTws]:
    """A workspace on an empty paper account, which is empty again afterwards."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    workspace = PaperTws(tmp_path, monkeypatch, _REPO_ROOT)
    assert workspace.config["ibkr"]["trading_mode"] == "paper"
    workspace.config["risk"].update(price_cap_pct=2.0)
    workspace.allow_orders()
    workspace.config["monitoring"]["position_poll_interval_sec"] = 5
    account = PaperAccount(workspace.config["ibkr"]["host"], int(workspace.config["ibkr"]["port"]))
    try:
        if account.positions() or account.open_orders():
            pytest.skip("the paper account holds positions or orders, which this test would close")
        workspace.account = account
        try:
            yield workspace
        finally:
            account.clean_up()
    finally:
        account.disconnect()


def test_round_trip_and_reversal(tws: PaperTws) -> None:
    """L1: buy with a stop and target, reverse to short, and close."""

    async def script(atlas: Atlas) -> None:
        await tws.ready(atlas)
        await tws.want(atlas, 1)
        await tws.want(atlas, -1)
        await tws.want(atlas, 0)
        await atlas.settle(3)
        await atlas.stop()

    assert tws.run_live(script) == 0
    trades = tws.rows("live_state", "SELECT side, quantity, commission > 0, exec_id FROM strategy_trades ORDER BY id")
    assert [trade[:3] for trade in trades] == [("BUY", 1, 1), ("SELL", 1, 1), ("SELL", 1, 1), ("BUY", 1, 1)]
    assert len({trade[3] for trade in trades}) == 4
    statuses = {status for (status,) in tws.rows("audit", "SELECT status FROM order_audit")}
    assert statuses <= {"FILLED", "CANCELLED"}


def test_restart_with_a_position(tws: PaperTws) -> None:
    """L2: a restart keeps the position, its stop and target, and the equity."""
    equity: list[float] = []

    async def buy(atlas: Atlas) -> None:
        await tws.ready(atlas)
        await tws.want(atlas, 1)
        equity.append(await atlas.equity())
        await atlas.stop()

    async def restart(atlas: Atlas) -> None:
        await tws.ready(atlas)
        assert atlas.held("trend", "AAPL") == 1
        await tws.check_protection(atlas, 1)
        equity.append(await atlas.equity())
        await tws.want(atlas, 0)
        await atlas.stop()

    assert tws.run_live(buy) == 0
    assert tws.run_live(restart) == 0
    assert equity[1] == pytest.approx(equity[0], abs=20), "one share moves little in a minute"


def test_kill_switch_closes_everything(tws: PaperTws) -> None:
    """L3: the limit starts above the market, because the known price is too high, and follows it down."""

    async def script(atlas: Atlas) -> None:
        await tws.ready(atlas)
        await tws.want(atlas, 1, "AAPL")
        await tws.want(atlas, 1, "MSFT")
        assert atlas.execution_manager is not None
        prices: Any = atlas.execution_manager._price_provider
        too_high = to_execution_decimal(await asyncio.to_thread(tws.account.price, "AAPL")) * 104 / 100
        original = prices.get_last_price
        prices.get_last_price = lambda symbol: too_high if symbol == "AAPL" else original(symbol)
        (tws.folder / "data/KILLSWITCH_PAPER").touch()
        await asyncio.sleep(_RUN_SECONDS)

    assert tws.run_live(script) == 1
    assert tws.account.positions() == {}
    assert tws.account.open_orders() == []
    liquidations = tws.rows(
        "audit", "SELECT symbol, order_type, status FROM order_audit WHERE timeframe = 'emergency' ORDER BY symbol"
    )
    assert liquidations == [("AAPL", "LMT", "FILLED"), ("MSFT", "LMT", "FILLED")]
    assert tws.rows("live_state", "SELECT symbol FROM strategy_positions WHERE quantity != 0") == []


def test_position_closed_outside_atlas(tws: PaperTws) -> None:
    """L5: the monitor notices, corrects the ledger and removes the stop and target."""

    async def script(atlas: Atlas) -> None:
        await tws.ready(atlas)
        await tws.want(atlas, 1)
        await asyncio.to_thread(tws.account.trade, "AAPL", -1)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 0, "the monitor to notice", timeout=60)
        await atlas.settle(8)
        await tws.check_protection(atlas, 0)
        await atlas.stop()

    assert tws.run_live(script) == 0


def test_flatten_through_the_api(tws: PaperTws) -> None:
    """L5: the operator's flatten command closes the position and its orders."""

    async def script(atlas: Atlas) -> None:
        await tws.ready(atlas)
        await tws.want(atlas, 1)
        port = tws.config["monitoring"]["api_port"]
        token = read_token(tws.folder / "data/live_state.sqlite")
        assert token
        url = f"http://127.0.0.1:{port}/api/strategy/trend/flatten/AAPL"
        request = urllib.request.Request(url, method="POST", headers={TOKEN_HEADER: token})  # noqa: S310
        await asyncio.to_thread(lambda: urllib.request.urlopen(request, timeout=30).read())  # noqa: S310
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 0, "the exit", timeout=_FILL_SECONDS)
        await atlas.settle(3)
        await tws.check_protection(atlas, 0)
        await atlas.stop()

    assert tws.run_live(script) == 0
