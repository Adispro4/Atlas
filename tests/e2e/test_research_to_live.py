"""The whole way of a strategy: download, backtest, promotion, trading, and the same days again as a backtest.

The strategy is a real file and every step runs the command that Adam uses. Only
IBKR is simulated.
"""

from __future__ import annotations

import json
import random
import sqlite3
import sys
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pandas as pd
import pytest

from src.backtest.sessions import sessions_of
from src.cli.research import commands
from src.core.markets import US
from src.data.historical.metadata import MetadataIndex
from src.data.historical.parquet_store import ParquetStore
from tests.passed_steps import pass_steps


if TYPE_CHECKING:
    from tests.e2e.harness import Atlas, Harness

_STRATEGY = """
from pydantic import BaseModel, Field

from src.strategy.base import BaseStrategy


class Dip(BaseStrategy):
    class Parameters(BaseModel):
        share: float = Field(default=0.2, gt=0, le=1)
        hold: int = 2

    name = property(lambda self: "dip")
    timeframe = property(lambda self: "1 day")
    min_warmup_bars = property(lambda self: 3)

    def exit_reason(self, data):
        return "held long enough" if self.position.sessions_held >= self.parameters["hold"] else None

    def generate_signals(self, data):
        close = float(data["close"].iloc[-1])
        fell = close < float(data["close"].iloc[-2])
        return {
            "signal": int(fell and self.position is None), "confidence": 1.0, "target_position_size": 1.0,
            "capital_share": self.parameters["share"],
            "metadata": {"stop_loss_price": round(close * 0.8, 2), "take_profit_price": round(close * 1.2, 2)},
        }

    def on_fill(self, fill_event):
        pass
"""

_FIRST_BAR = date(2026, 6, 1)
_FIRST_DAY = date(2026, 9, 15)
_LAST_DAY = date(2026, 10, 9)
_LABOR_DAY = date(2026, 9, 7)
_RATE = 1.25
_PAUSED, _OFF, _FLATTENED = date(2026, 9, 17), date(2026, 9, 22), date(2026, 9, 25)
"""Days on which the operator pauses the strategy, leaves Atlas off, and closes the position."""


def _prices() -> pd.DataFrame:
    """Prices that never reach a stop-loss or target. The strategy wants to buy on the paused day and the day off."""
    dice = random.Random(536)  # noqa: S311 — not a secret
    close, rows = 100.0, []
    days = sessions_of(US, _FIRST_BAR, _LAST_DAY)
    for _day in days:
        open_ = round(close * dice.uniform(0.993, 1.007), 2)
        close = round(open_ * dice.uniform(0.992, 1.008), 2)
        rows.append((open_, max(open_, close) + 0.1, min(open_, close) - 0.1, close, 1e6))
    index = pd.DatetimeIndex([pd.Timestamp(day, tz="UTC") for day in days])
    return pd.DataFrame(rows, columns=["open", "high", "low", "close", "volume"], index=index)


def _store(harness: Harness, prices: pd.DataFrame) -> None:
    """What ``research.py download`` and ``research.py rates`` would leave."""
    store = ParquetStore(harness.folder / "historical")
    store.write(prices, "KO", "STK", "1 day")
    rates = pd.DataFrame(dict.fromkeys(("open", "high", "low", "close"), _RATE) | {"volume": 0.0}, index=prices.index)
    store.write(rates, "GBP.USD", "CASH", "1 day")
    metadata = MetadataIndex(harness.folder / "historical" / "metadata.sqlite")
    metadata.update_last_downloaded("KO", "STK", "SMART", "USD", "1 day", datetime.now(UTC))
    metadata.close()


@pytest.fixture
def research(harness: Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Any:
    """Runs ``research.py`` with the options given, and returns the last line that it wrote."""

    def run(*options: str) -> dict[str, Any]:
        _config, path = harness.write_config()
        monkeypatch.setattr(sys, "argv", ["research.py", "--config", str(path), *options, "--json"])
        capsys.readouterr()
        with pytest.raises(SystemExit) as ended:
            commands.main()
        output = capsys.readouterr()
        written = [line for line in output.out.splitlines() if line.startswith("{")]
        assert ended.value.code == 0, output
        answer: dict[str, Any] = json.loads(written[-1])
        return answer

    return run


def _trade(harness: Harness, prices: pd.DataFrame) -> None:
    """Run ``live.py`` once on every day but one."""
    broker = harness.broker
    broker.holidays.add(_LABOR_DAY)
    broker.pound_in_dollars = _RATE
    for day in sessions_of(US, _FIRST_DAY, _LAST_DAY):
        past = prices[prices.index < pd.Timestamp(day, tz="UTC")]
        today = prices.loc[pd.Timestamp(day, tz="UTC")]
        broker.close_market()
        broker.add_history("KO", list(past["close"]), past.index[-1].date())
        if day == _OFF:
            harness.set_time(f"{day}T09:30:01")
            broker.open_market(KO=today["open"])
            continue
        harness.set_time(f"{day}T08:50:00")

        async def script(atlas: Atlas, day: date = day, opening: float = today["open"]) -> None:
            await atlas.started()
            assert atlas.shutdown_manager is not None
            assert atlas.execution_manager is not None
            state = atlas.shutdown_manager._state_persistence
            await atlas.until(lambda: atlas.execution_manager.is_strategy_registered("dip"), "the strategy")  # type: ignore[union-attr]
            if day == _PAUSED:
                state.transition_state("dip", "paused", reason="operator")
            elif state.get_state("dip") == "paused":
                state.transition_state("dip", "active", reason="operator")
            seen = len(harness.rows("audit", "SELECT id FROM strategy_signals"))
            harness.set_time(f"{day}T09:00:01")
            await atlas.until(lambda: len(harness.rows("audit", "SELECT id FROM strategy_signals")) > seen, "the run")
            await atlas.settle(0.1)
            harness.set_time(f"{day}T09:30:01")
            broker.open_market(KO=opening)
            await atlas.until(lambda: broker.position("KO") == atlas.held("dip", "KO"), "the fill")
            await atlas.settle(0.2)
            if day == _FLATTENED:
                held = atlas.held("dip", "KO")
                assert held > 0, "nothing to close, so choose another day"
                await atlas.execution_manager.submit_operator_command(
                    strategy_name="dip", symbol="KO", target_quantity=Decimal(0), current_side="LONG", source="cli"
                )
                await atlas.until(lambda: atlas.held("dip", "KO") == 0, "the operator's exit")
            await atlas.stop()

        assert harness.run(script) == 0, day


def test_from_a_backtest_to_trading_and_back(harness: Harness, research: Any) -> None:
    path = harness.folder / "src/strategy/implementations/dip.py"
    path.write_text(_STRATEGY, encoding="utf-8")
    harness.config["backtest"]["default_slippage_bps"] = 0
    prices = _prices()
    harness.set_time(f"{_FIRST_DAY}T07:00:00")
    _store(harness, prices[prices.index < pd.Timestamp(_FIRST_DAY, tz="UTC")])

    options = ("--symbol", "KO", "--params", '{"share": 0.1}', "--start", "20260615")
    tested = research("strategy-backtest", "--strategy", "dip", *options)
    assert tested["kind"] == "finished"
    pass_steps(Path(harness.config["storage"]["strategy_registry_db"]), tested["run_id"], "dip")
    promoted = research("promote", "--run", tested["run_id"], "--strategy", "dip")
    path.write_text(_STRATEGY.replace("fell and", "not fell and"), encoding="utf-8")  # must change nothing

    harness.config["execution"]["strategies"] = ["dip"]
    harness.config["capital"]["strategy_weights"] = {"dip": 0.5}
    _trade(harness, prices)
    harness.assert_consistent()

    harness.set_time("2026-10-12T07:00:00")
    _store(harness, prices)
    replayed = research("replay", "dip")
    assert replayed["kind"] == "finished"
    traded, repeated = _traded(harness), _replayed(harness, replayed["run_id"])
    [while_off] = [row for row in repeated["signals"] if row[0] == _OFF]
    repeated["signals"].remove(while_off)
    assert traded == repeated
    assert while_off[1:3] == ("skipped", "not run live: live trading has no record of a run")

    signals = {day: (outcome, reason) for day, outcome, reason, _ in traded["signals"]}
    assert signals[_PAUSED] == ("rejected", "the strategy is paused")
    reasons = [reason for *_, reason in traded["exits"]]
    assert set(reasons) == {"held long enough", "operator"}
    assert len(reasons) >= 4
    assert harness.rows("audit", "SELECT DISTINCT release_id FROM strategy_signals") == [(promoted["release_id"],)]

    # A repeated trading time is no backtest, so it cannot become a release.
    with pytest.raises(AssertionError, match="Only a backtest can be promoted"):
        research("promote", "--run", replayed["run_id"], "--strategy", "dip")


def _traded(harness: Harness) -> dict[str, list[Any]]:
    """What the account did, in the words of the backtest tables."""
    signals = harness.rows(
        "audit",
        "SELECT recorded_at, outcome, reason, COALESCE(target_quantity, 0) FROM strategy_signals ORDER BY id",
    )
    fills = harness.rows(
        "live_state", "SELECT trade_time, side, quantity, fill_price, exit_reason FROM strategy_trades ORDER BY id"
    )
    return {
        "signals": [(datetime.fromisoformat(at).date(), *rest) for at, *rest in signals],
        "entries": [(datetime.fromisoformat(at).date(), *rest) for at, _side, *rest, why in fills if why is None],
        "exits": [(datetime.fromisoformat(at).date(), *rest, why) for at, _side, *rest, why in fills if why],
    }


def _replayed(harness: Harness, run_id: str) -> dict[str, list[Any]]:
    connection = sqlite3.connect(harness.config["storage"]["strategy_registry_db"])

    def rows(sql: str) -> list[Any]:
        found = connection.execute(f"SELECT {sql}", (run_id,)).fetchall()
        return [(date.fromisoformat(day), *rest) for day, *rest in found]

    try:
        entries = rows(
            "day, filled_quantity, fill_price FROM backtest_orders JOIN backtest_signals USING (run_id) "
            "WHERE run_id = ? AND signal_number = backtest_signals.number AND order_type = 'LMT' "
            "AND fill_price IS NOT NULL ORDER BY day"
        )
        return {
            "signals": rows(
                "day, outcome, reason, COALESCE(wanted, 0) FROM backtest_signals WHERE run_id = ? ORDER BY number"
            ),
            "entries": entries,
            "exits": rows(
                "exit_day, quantity, exit_price, exit_reason FROM backtest_trades WHERE run_id = ? ORDER BY number"
            ),
        }
    finally:
        connection.close()
