"""A few sessions on paper, compared with their replay by ``research.py replay`` (R50).

``live.py`` and ``research.py`` are processes of their own and IBKR is simulated. Then one record of a copy of
the account is changed at a time, and the comparison names exactly that.
"""

from __future__ import annotations

import re
import shutil
import sqlite3
import time
from contextlib import closing
from datetime import date
from typing import TYPE_CHECKING

import pytest

from src.core import compare_rows
from src.core.live_compare import Comparison, compare
from src.core.markets import US
from src.dashboard.jobs import ENDED
from src.data.historical.parquet_store import ParquetStore
from tests.e2e.test_from_idea_to_paper import _IDEA, Pc


if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from tests.e2e.harness import Harness


@pytest.fixture
def pc(harness: Harness) -> Iterator[Pc]:
    pc = Pc(harness)
    yield pc
    pc.end()


def _trade_a_few_sessions(pc: Pc) -> None:
    """Promote a strategy and let it buy, hold and sell, then run one more morning so that all bars are stored."""
    pc.save_strategy(_IDEA, "AAPL")
    pc.run_job("/strategies/dip/steps/start", step="cycle", until="", version="1", start="2025-08-01")
    path = pc.client.get("/parts/strategies/dip/path").text
    [run] = set(re.findall(r'href="/promote\?run=(\w+)&amp;strategy=dip"', path))
    pc.run_job("/promote", run=run, strategy="dip", name="dip_aapl")
    pc.add_to_portfolio("dip_aapl", "25")
    pc.sim.set_clock()
    # Before the first day is over, there is nothing to compare with.
    refused = pc.client.post("/trading/paper/strategy/dip_aapl/compare", headers=pc.headers)
    assert refused.status_code == 400
    pc.press("/trading/paper/start")
    pc.wait(lambda: pc.sim.call("sent") != "[]", "the order of the morning")
    pc.open_market("2026-12-29", pc.closes[-1])
    pc.wait(lambda: pc.held() == {("dip_aapl", "AAPL"): 100}, "the fill")
    pc.close_market("2026-12-29", 101.5)
    pc.wait(lambda: len(pc.checked_days()) == 1, "the first drift check")
    pc.move_clock("2026-12-30T09:05:00")
    pc.wait(lambda: pc.signals() == 2, "the second morning run")
    pc.open_market("2026-12-30", 101.6)
    pc.close_market("2026-12-30", 102.1)
    pc.wait(lambda: len(pc.checked_days()) == 2, "the second drift check")
    pc.move_clock("2026-12-31T09:05:00")
    pc.wait(lambda: pc.signals() == 3, "the third morning run")
    pc.open_market("2026-12-31", 102.7)
    pc.wait(lambda: pc.held() == {}, "the closing order")
    pc.close_market("2026-12-31", 103.0)
    pc.wait(lambda: len(pc.checked_days()) == 3, "the third drift check")
    # The bar of 31 December is stored before the next open.
    pc.move_clock("2027-01-04T09:05:00")
    pc.wait(lambda: pc.signals() == 4, "the fourth morning run")
    pc.press("/trading/paper/stop")
    pc.shows("/parts/trading/paper", "Atlas Stopped")


def _compare_by_button(pc: Pc, mode: str = "paper") -> None:
    pc.press(f"/trading/{mode}/strategy/dip_aapl/compare")
    [job] = pc.jobs.queued()
    end = time.monotonic() + 240
    while (job := pc.jobs.get(job.id)).status not in ENDED:
        assert time.monotonic() < end, pc.jobs.tail(job.id, 30)
        pc.jobs.tick()
        time.sleep(0.1)
    assert job.status.value == "finished", (job.error, pc.jobs.tail(job.id, 40))
    pc.client.app.state.comparer.collect()  # type: ignore[attr-defined]


def _with_one_change(pc: Pc, folder: Path, database: str, change: str, run_id: str, release_id: str) -> Comparison:
    """The comparison of a copy of the account in which *change* was made, with the replay that ran."""
    folder.mkdir()
    for name in ("live_state", "audit"):
        original = pc.harness.folder / "data" / f"{name}.sqlite"
        with closing(sqlite3.connect(original)) as source, closing(sqlite3.connect(folder / f"{name}.sqlite")) as copy:
            source.backup(copy)
    with closing(sqlite3.connect(folder / f"{database}.sqlite")) as connection, connection:
        assert connection.execute(change).rowcount == 1
    account = pc.process.account
    replay = compare_rows.read_replay(account.releases_db, run_id, "dip_aapl")
    live = compare_rows.read_live(
        "dip_aapl", release_id, folder / "live_state.sqlite", folder / "audit.sqlite", zone_of=lambda _symbol: US.zone
    )
    shutil.rmtree(folder)
    return compare(
        live,
        replay.records,
        first_day=date(2026, 12, 29),
        last_day=replay.last_day,
        held={},
        slippage=replay.slippage,
    )


def test_what_atlas_did_is_compared_with_its_replay(pc: Pc, tmp_path: Path) -> None:
    _trade_a_few_sessions(pc)
    # The morning runs stored the prices and rates that they used, so nothing has to be downloaded.
    store = ParquetStore(pc.harness.folder / "historical")
    for symbol, sec_type in (("AAPL", "STK"), ("GBP.USD", "CASH")):
        assert store.read(symbol, sec_type, "1 day").index[-1].date() >= date(2026, 12, 31)

    _compare_by_button(pc)

    [(release,)] = pc.harness.rows("audit", "SELECT DISTINCT release_id FROM strategy_signals")
    database = pc.client.app.state.dashboard.database  # type: ignore[attr-defined]
    [found] = database.comparisons("paper", release)
    assert found.problem is None
    assert (found.first_day, found.last_day) == ("2026-12-29", "2026-12-31")
    assert found.differences == [], found.differences
    assert (found.counts["differences"], found.counts["trades"], found.counts["trades_different"]) == (0, 1, 0)
    assert found.counts["same"] == found.counts["compared"] == 3
    text = pc.page("/trading/paper/strategy/dip_aapl")
    assert "Complete trades that match 1" in text
    assert "Matching trades 1 of" in text
    assert "from its backtest" not in pc.page("/parts/overview")

    # A second replay takes the place of the first.
    _compare_by_button(pc)
    registry = pc.process.account.releases_db
    with closing(sqlite3.connect(registry)) as connection:
        replays = connection.execute("SELECT run_id FROM backtest_runs WHERE release_id IS NOT NULL").fetchall()
    [found] = database.comparisons("paper", release)
    assert replays == [(found.run_id,)]

    wanted = _with_one_change(
        pc,
        tmp_path / "wanted",
        "audit",
        "UPDATE strategy_signals SET target_quantity = 90 WHERE id = 1",
        found.run_id or "",
        release,
    )
    assert [(item.day, item.symbol, item.title) for item in wanted.differences] == [
        (date(2026, 12, 29), "AAPL", "another signal")
    ]
    assert wanted.findings[0].text == "Atlas wanted to hold 90 shares. The backtest wanted to hold 317 shares."

    price = _with_one_change(
        pc,
        tmp_path / "price",
        "live_state",
        "UPDATE strategy_trades SET fill_price = 105 WHERE side = 'BUY'",
        found.run_id or "",
        release,
    )
    [item] = price.findings
    assert (item.day, item.title) == (date(2026, 12, 29), "another price")
    assert "Atlas bought at 105." in item.text
