"""A weight that is changed on the Settings page counts for the next order (R31, R65, R66).

Everything runs as in ``test_from_idea_to_paper.py``: the pages, ``live.py`` as a process of its own, and a
simulated broker.
"""

from __future__ import annotations

import os
import re
from datetime import datetime
from html import unescape
from typing import TYPE_CHECKING

import pytest

from src.core.portfolio import read_portfolio
from tests.e2e.test_from_idea_to_paper import _IDEA, Pc


if TYPE_CHECKING:
    from collections.abc import Iterator

    from tests.e2e.harness import Harness


@pytest.fixture
def pc(harness: Harness) -> Iterator[Pc]:
    # Room for orders of different size, so that the weight decides it.
    harness.config["risk"]["per_strategy_max_contracts"] = 10_000
    pc = Pc(harness)
    yield pc
    pc.end()


def _form(pc: Pc) -> dict[str, str | list[str]]:
    """What the browser sends from the Settings page as it is."""
    page = pc.client.get("/trading/paper/settings").text
    found = re.search(r"<form[^>]*data-settings.*?</form>", page, re.DOTALL)
    assert found is not None, page
    fields: dict[str, str | list[str]] = {}
    for tag in re.findall(r"<input[^>]*>", found[0]):
        attributes = dict(re.findall(r'([\w-]+)="([^"]*)"', tag))
        bare = re.sub(r'="[^"]*"', "", tag)
        if "name" not in attributes or re.search(r"\bdisabled\b", bare):
            continue
        if attributes.get("type") in ("radio", "checkbox") and not re.search(r"\bchecked\b", bare):
            continue
        name, value = attributes["name"], unescape(attributes["value"])
        if name == "send":
            fields[name] = [*fields.get(name, []), value]
        else:
            fields[name] = value
    return fields


def _weight_field(pc: Pc) -> str:
    found = re.search(r'<input id="weight-dip_aapl"[^>]*>', pc.client.get("/trading/paper/settings").text)
    assert found is not None
    return found[0]


def _save(pc: Pc, weight: str) -> str:
    answer = pc.client.post(
        "/trading/paper/settings/save",
        data=_form(pc) | {"weight-dip_aapl": weight, "confirmed": "yes"},
        headers=pc.headers,
    )
    return unescape(answer.text)


def _trading_with_a_tenth(pc: Pc) -> float:
    """A release that trades with a weight of 10% and holds what its first order bought."""
    pc.save_strategy(_IDEA, "AAPL")
    pc.run_job("/strategies/dip/steps/start", step="cycle", until="", version="1", start="2025-08-01")
    path = pc.client.get("/parts/strategies/dip/path").text
    [run] = set(re.findall(r'href="/promote\?run=(\w+)&amp;strategy=dip"', path))
    pc.run_job("/promote", run=run, strategy="dip", name="dip_aapl")
    pc.add_to_portfolio("dip_aapl", "10")
    pc.sim.set_clock()
    pc.press("/trading/paper/start")
    pc.shows("/parts/trading/paper", "dip_aapl Active Weight 10.00%")
    pc.wait(lambda: pc.sim.call("sent") != "[]", "the order of the morning")
    pc.open_market("2026-12-29", pc.closes[-1])
    pc.wait(lambda: pc.held().get(("dip_aapl", "AAPL"), 0) > 0, "the fill")
    first = pc.held()[("dip_aapl", "AAPL")]

    return float(first)


def _closes_while_paused(pc: Pc) -> None:
    """The closing rule goes on while the strategy is paused, and sells on the third day."""
    # Its closing rule goes on while it is paused.
    pc.close_market("2026-12-29", 101.5)
    pc.move_clock("2026-12-30T09:05:00")
    pc.wait(lambda: pc.signals() >= 2, "the second morning run")
    pc.open_market("2026-12-30", 101.6)
    pc.close_market("2026-12-30", 102.1)
    pc.move_clock("2026-12-31T09:05:00")
    pc.wait(lambda: pc.signals() >= 3, "the third morning run")
    pc.open_market("2026-12-31", 102.7)
    pc.wait(lambda: pc.held() == {}, "the closing order")


def test_a_weight_changes_only_while_paused_and_sizes_the_next_order(pc: Pc) -> None:
    first = _trading_with_a_tenth(pc)

    # While it is active the page locks the weight, and the server refuses it.
    assert "disabled" in _weight_field(pc)
    refused = pc.client.post(
        "/trading/paper/settings/save",
        data=_form(pc) | {"weight-dip_aapl": "5", "confirmed": "yes"},
        headers=pc.headers,
    )
    assert "dip_aapl: It is not paused." in refused.text

    # Paused by the page.
    dialog = pc.client.get("/trading/paper/settings/confirm/pause").text
    assert 'name="name" value="dip_aapl"' in dialog
    pc.press("/trading/paper/settings/pause", name="dip_aapl")
    pc.shows("/parts/trading/paper", "dip_aapl Paused")
    pc.wait(lambda: "disabled" not in _weight_field(pc), "the field to open")

    # The dialog says that the position is larger than the new weight allows, and saving keeps it.
    checked = pc.client.get("/trading/paper/settings/confirm/change", params=_form(pc) | {"weight-dip_aapl": "5"}).text
    assert "Weight of dip_aapl: 10% before, 5% after." in unescape(checked)
    assert "Nothing is sold, and no entry follows until the position is smaller." in unescape(checked)
    assert "The change is saved." in _save(pc, "5")
    portfolio = pc.harness.folder / "portfolio.yaml"
    assert read_portfolio(portfolio).strategies["dip_aapl"].weight == 0.05
    now = datetime.now().timestamp()
    os.utime(portfolio, (now, now))  # a test can have another time than its files
    pc.shows("/parts/trading/paper/settings", "Changes wait for a restart")

    # Applied by a restart. The strategy stays paused, and keeps its position.
    # Not around the morning run, so only later in the day.
    pc.move_clock("2026-12-29T11:00:00")
    pc.shows("/parts/trading/paper/settings", "Apply")
    pc.wait(lambda: pc.process.look(fresh=True).live.busy_until is None, "the end of the morning run")
    pc.press("/trading/paper/restart")
    pc.shows("/parts/trading/paper", "dip_aapl Paused Weight 5.00%", seconds=60)
    pc.wait(lambda: pc.process.look(fresh=True).live is not None, "the new process", seconds=60)
    assert pc.held() == {("dip_aapl", "AAPL"): first}
    assert "Changes wait for a restart" not in pc.page("/parts/trading/paper/settings")

    _closes_while_paused(pc)

    # A dip at the last close of the year. Resumed, it buys with the new weight.
    pc.close_market("2026-12-31", 98.0)
    pc.press("/trading/paper/resume", name="dip_aapl")
    pc.shows("/parts/trading/paper", "dip_aapl Active Weight 5.00%")
    pc.move_clock("2027-01-04T09:05:00")
    pc.wait(lambda: pc.signals() >= 4, "the morning run of the new year")
    pc.open_market("2027-01-04", 98.0)
    pc.wait(lambda: pc.held().get(("dip_aapl", "AAPL"), 0) > 0, "the second entry")

    second = pc.held()[("dip_aapl", "AAPL")]
    assert second == pytest.approx(first / 2, rel=0.03)

    pc.press("/trading/paper/stop")
    pc.shows("/parts/trading/paper", "Atlas Stopped")
