"""The incident reports of a normal day and of a day on which somebody trades beside Atlas (R52 to R54).

``live.py`` and ``research.py`` are processes of their own and IBKR is simulated.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

import pytest

from tests.e2e.test_compare_with_backtest import _compare_by_button
from tests.e2e.test_from_idea_to_paper import _IDEA, Pc


if TYPE_CHECKING:
    from collections.abc import Iterator

    from src.dashboard.own_db import OwnDatabase, StoredIncident
    from tests.e2e.harness import Harness


@pytest.fixture
def pc(harness: Harness) -> Iterator[Pc]:
    pc = Pc(harness)
    yield pc
    pc.end()


def _database(pc: Pc) -> OwnDatabase:
    return pc.client.app.state.dashboard.database  # type: ignore[attr-defined]


def _found(pc: Pc, day: str) -> list[StoredIncident]:
    return _database(pc).incidents("paper", day=day)


def _words(found: list[StoredIncident]) -> list[tuple[str, str, str, str, list[str]]]:
    return [(item.check, item.status, item.happened, item.why, item.evidence) for item in found]


def _make(pc: Pc) -> None:
    pc.press("/trading/paper/incidents/make")


def test_a_normal_day_and_a_day_with_a_trade_beside_atlas(pc: Pc) -> None:
    pc.save_strategy(_IDEA, "AAPL")
    pc.run_job("/strategies/dip/steps/start", step="cycle", until="", version="1", start="2025-08-01")
    path = pc.client.get("/parts/strategies/dip/path").text
    [run] = set(re.findall(r'href="/promote\?run=(\w+)&amp;strategy=dip"', path))
    pc.run_job("/promote", run=run, strategy="dip", name="dip_aapl")
    pc.add_to_portfolio("dip_aapl", "25")
    pc.sim.set_clock()
    pc.press("/trading/paper/start")
    pc.wait(lambda: pc.sim.call("sent") != "[]", "the order of the morning")
    pc.open_market("2026-12-29", pc.closes[-1])
    pc.wait(lambda: pc.held() == {("dip_aapl", "AAPL"): 100}, "the fill")
    pc.close_market("2026-12-29", 101.5)
    pc.wait(lambda: len(pc.checked_days()) == 1, "the first drift check")
    pc.move_clock("2026-12-30T09:05:00")
    pc.wait(lambda: pc.signals() == 2, "the second morning run")
    pc.open_market("2026-12-30", 101.6)
    pc.move_clock("2026-12-30T10:00:00")  # after the time around the morning run
    pc.wait(lambda: pc.process.look(fresh=True).live.busy_until is None, "the end of the morning run")
    _compare_by_button(pc)

    _make(pc)
    assert _words(_found(pc, "2026-12-29")) == []
    assert _words(_found(pc, "2026-12-30")) == []
    assert "29 Dec 2026 No findings" in pc.page("/trading/paper/incidents")
    assert "open incident" not in pc.page("/parts/overview")

    # Somebody sells 40 of the 100 shares in TWS.
    pc.sim.call("trade_outside", symbol="AAPL", change=-40, price=101.6)
    pc.wait(lambda: pc.held() == {("dip_aapl", "AAPL"): 60}, "the difference")
    pc.press("/trading/paper/stop")
    pc.shows("/parts/trading/paper", "Atlas Stopped")
    _make(pc)

    assert _words(_found(pc, "2026-12-29")) == []
    [found] = _found(pc, "2026-12-30")
    assert (found.check, found.strategy, found.symbol, found.serious) == ("books", "dip_aapl", "AAPL", True)
    assert "Atlas had 100, IBKR has 60" in found.happened
    assert found.why == "IBKR reported a trade in AAPL that no order of Atlas made, such as one by hand in TWS."
    assert "1 open incident, 1 serious" in pc.page("/parts/overview")
    text = pc.client.get("/trading/paper/incidents/2026-12-30/text").text
    assert "Atlas had 100, IBKR has 60" in text
    assert "DU1234567" not in text
