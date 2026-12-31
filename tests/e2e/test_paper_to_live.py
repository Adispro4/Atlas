"""From paper trading to real money through the pages, with a paper and a live account side by side (R23, R33, R81).

Everything runs in the folder of the test, and IBKR is simulated. Nothing here can reach TWS.
"""

from __future__ import annotations

import copy
import html
import json
import re
from contextlib import closing
from datetime import date
from typing import TYPE_CHECKING, Any

import pytest
import yaml

from src.core.releases import ReleaseStore, open_read_only
from src.dashboard.settings import check_account
from tests.e2e.dashboard_operator import stamp_of
from tests.e2e.harness import _free_port
from tests.e2e.live_with_sim_broker import Simulation
from tests.e2e.sim_broker import SimBroker
from tests.e2e.test_compare_with_backtest import _compare_by_button, _trade_a_few_sessions
from tests.e2e.test_from_idea_to_paper import _HOLIDAYS, Pc


if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from tests.e2e.harness import Harness

_NAME = "dip_aapl"
_MODES = ("paper", "live")


class TwoAccounts(Pc):
    """The PC with a second account in ``config/dashboard.yaml``, whose books are in ``live/``."""

    def _prepare(self, repo_root: Path) -> None:
        self.live_folder = self.workspace.folder / "live"
        self.live_folder.mkdir()
        # A few days and one trade are enough here, so that the test stays short.
        self.workspace.config["promotion"] = {
            "paper_trading_days": 3,
            "paper_least_trades": 1,
            "paper_most_trades": 1,
        }
        super()._prepare(repo_root)
        self.write_live(allow_live=False)
        self.allow_live_start(allowed=False)

    def write_live(self, *, allow_live: bool) -> None:
        """What the operator does by hand: a config of the live account, with its switch."""
        config = copy.deepcopy(self.workspace.config)
        config["ibkr"] |= {"trading_mode": "live", "port": _free_port()}  # where no TWS answers either
        config["storage"] |= {
            "live_state_db": str(self.live_folder / "live_state.sqlite"),
            "audit_db": str(self.live_folder / "audit.sqlite"),
            "portfolio_file": str(self.live_folder / "portfolio.yaml"),
        }
        config["monitoring"]["api_port"] = _free_port()
        config["promotion"] = {"allow_live": allow_live, "live_matching_trades": 1}
        del config["capital"]["strategy_weights"], config["execution"]["strategies"]
        config["drift"].pop("strategies", None)
        limits = yaml.safe_load((self.workspace.folder / "portfolio.yaml").read_text(encoding="utf-8"))["risk"]
        for limit in limits:
            config["risk"].pop(limit, None)
        portfolio = self.live_folder / "portfolio.yaml"
        if not portfolio.exists():
            portfolio.write_text(yaml.safe_dump({"strategies": {}, "risk": limits}), encoding="utf-8")
        self.live_config = self.live_folder / "config.yaml"
        self.live_config.write_text(yaml.safe_dump(config), encoding="utf-8")

    def allow_live_start(self, *, allowed: bool) -> None:
        settings = {
            "research_config": "config.yaml",
            "accounts": ["config.yaml", "live/config.yaml"],
            "allow_live_start": allowed,
        }
        (self.workspace.folder / "dashboard.yaml").write_text(yaml.safe_dump(settings), encoding="utf-8")

    def go_live(self, weight: str) -> str:
        """Trade the release a few sessions on paper, and put it into the live account. Returns its ID."""
        _trade_a_few_sessions(self)
        _compare_by_button(self)
        self.write_live(allow_live=True)
        release = ReleaseStore.of(check_account(self.harness.folder / "config.yaml")).get_id(_NAME)
        self.run_job(f"/releases/{_NAME}/go-live", release=release, real_money="yes")
        self.add_to_portfolio(_NAME, weight, "live")
        return release

    # ── Two brokers ──────────────────────────────────────────────────────

    def connect_live(self) -> None:
        """Give the live account a broker of its own, which knows the same prices, and allow its start."""
        broker = SimBroker(account="U0000000")
        broker.holidays |= _HOLIDAYS
        broker.pound_in_dollars = 1.25
        broker.add_history("AAPL", self.closes[-60:], date.fromisoformat(max(self.opens)), self._opens())
        self.live_sim = Simulation(self.live_folder)
        self.live_sim.prepare(broker)
        self.sim.set_clock()
        self.allow_live_start(allowed=True)
        self.open_dashboard()

    def _opens(self) -> dict[date, float]:
        return {date.fromisoformat(day): price for day, price in self.opens.items()}

    def both(self, name: str, **kwargs: Any) -> None:
        for sim in (self.sim, self.live_sim):
            sim.call(name, **kwargs)

    def both_clocks(self, text: str) -> None:
        self.harness.set_time(text)
        self.sim.set_clock(running=True)
        self.live_sim.set_clock(running=True)

    def day(self, day: str, opened: float, close: float) -> None:
        """One session of both exchanges, from the open until after the close."""
        self.open_both(day, opened)
        self.closes.append(close)
        self.both("trade", symbol="AAPL", price=close)
        self.both("close_market")
        self.both("add_history", symbol="AAPL", closes=self.closes[-60:], last=day, opens=self.opens)
        self.both_clocks(f"{day}T16:30:00")

    def open_both(self, day: str, opened: float) -> None:
        self.opens[day] = opened
        self.both_clocks(f"{day}T09:30:01")
        self.both("open_market", AAPL=opened)

    def morning(self, day: str, signals: tuple[int, int]) -> None:
        """The morning run of both. *signals* are how many each has saved afterwards."""
        self.both_clocks(f"{day}T09:05:00")
        self.wait(lambda: self.saved_signals() == signals, f"{signals} signals on {day}")

    def saved_signals(self) -> tuple[int, int]:
        return tuple(self.query(mode, "audit", "SELECT COUNT(*) FROM strategy_signals")[0][0] for mode in _MODES)

    def shares(self) -> tuple[float, float]:
        """What the paper and the live account hold, as each saved it."""
        sql = "SELECT COALESCE(SUM(quantity), 0) FROM strategy_positions"
        return tuple(self.query(mode, "live_state", sql)[0][0] for mode in _MODES)

    def capital(self, mode: str) -> float:
        """With what the strategy worked at its last signal."""
        return float(self.query(mode, "audit", "SELECT capital FROM strategy_signals ORDER BY id DESC LIMIT 1")[0][0])

    def query(self, mode: str, database: str, sql: str) -> list[tuple[Any, ...]]:
        account = self.trading[mode].account
        path = account.audit_db if database == "audit" else account.state_db
        with closing(open_read_only(path)) as connection:
            return connection.execute(sql).fetchall()


@pytest.fixture
def pc(harness: Harness) -> Iterator[TwoAccounts]:
    pc = TwoAccounts(harness)
    yield pc
    pc.end()


def test_a_release_goes_from_paper_to_the_live_account(pc: TwoAccounts) -> None:
    live_releases = ReleaseStore.of(check_account(pc.live_config))
    _trade_a_few_sessions(pc)
    release = ReleaseStore.of(check_account(pc.harness.folder / "config.yaml")).get(_NAME)

    # Not compared with its backtest yet, and switched off.
    page = pc.page(f"/releases/{_NAME}/go-live")
    assert "Missing" in page
    assert "Going live is switched off" in page
    _compare_by_button(pc)
    pc.client.app.state.incidents.make("paper")  # type: ignore[attr-defined]
    page = pc.page(f"/releases/{_NAME}/go-live")
    assert "Missing" not in page, page
    assert "Going live is switched off" in page
    asked = pc.client.get(f"/releases/{_NAME}/go-live/confirm?release={release.release_id}")
    assert asked.status_code == 400
    choice = {"release": release.release_id, "real_money": "yes"}
    refused = pc.run_job(f"/releases/{_NAME}/go-live", ends="failed", **choice)
    assert "going live is switched off" in refused
    assert live_releases.names() == []

    # The operator switches it on by hand.
    pc.write_live(allow_live=True)
    assert "Promote dip_aapl to live?" in pc.page(f"/releases/{_NAME}/go-live/confirm?release={release.release_id}")
    promoted = pc.run_job(f"/releases/{_NAME}/go-live", **choice)
    assert "with 25% of its weight at first" in promoted
    assert live_releases.get(_NAME).release_id == release.release_id

    # In the portfolio it has its full weight, and trades a part of it.
    pc.add_to_portfolio(_NAME, "40", "live")
    page = pc.page("/trading/live")
    assert "Trades 10.00% of its 40.00% weight at the start" in page
    assert "Weight 25.00%" in pc.page("/trading/paper"), "the paper account keeps its own"
    assert check_account(pc.live_config).traded_weight(_NAME, release.release_id) == pytest.approx(0.1)

    # The second switch is still off, so nothing starts.
    refused = pc.client.post("/trading/live/start", data={"confirmed": "yes"}, headers=pc.headers)
    assert refused.status_code == 400
    assert "allow_live_start" in refused.text
    assert not (pc.live_folder / "audit.sqlite").exists()


def _confirm_the_full_weight(pc: TwoAccounts, release: str) -> None:
    page = pc.client.get("/trading/live").text
    assert "It may trade its full weight now." in page
    [values] = re.findall(r'hx-get="/trading/live/confirm/full-weight"[^>]*hx-vals=\'([^\']*)\'', page)
    dialog = pc.client.get("/trading/live/confirm/full-weight", params=json.loads(html.unescape(values))).text
    assert "it trades 20.00%" in dialog
    pc.press("/trading/live/full-weight", name=_NAME, release_id=release, stamp=stamp_of(dialog))
    pc.age_portfolio("live")


def test_paper_and_live_trade_side_by_side(pc: TwoAccounts) -> None:
    release = pc.go_live("20")
    pc.connect_live()
    for mode in _MODES:
        pc.press(f"/trading/{mode}/start")
    pc.shows("/parts/trading/paper", f"{_NAME} Active Weight 25.00%")
    pc.shows("/parts/trading/live", f"{_NAME} Active Weight 20.00%")
    pc.wait(lambda: pc.saved_signals() == (5, 1), "the morning run of both")

    # The close of Monday is a dip, so both buy on Tuesday. Live works with a quarter of its weight.
    pc.day("2027-01-04", 102.0, 99.0)
    pc.morning("2027-01-05", (6, 2))
    pc.day("2027-01-05", 99.2, 101.0)
    pc.wait(lambda: pc.shares() == (100, 63), "both fills")
    assert pc.query("live", "audit", "SELECT capital, target_quantity FROM strategy_signals WHERE id = 2") == [
        (5_000, 63)
    ]
    assert "AAPL 63 long" in pc.page("/parts/trading/live")
    assert "AAPL 100 long" in pc.page("/parts/trading/paper")

    # Both hold for two days, as in the backtest, and close at the open.
    pc.morning("2027-01-06", (7, 3))
    pc.day("2027-01-06", 101.2, 102.0)
    pc.morning("2027-01-07", (8, 4))
    pc.day("2027-01-07", 102.4, 102.5)
    pc.wait(lambda: pc.shares() == (0, 0), "both closing orders")
    # Live: 63 shares from 99.2 to 102.4, less two dollars, at 1.25 dollars a pound. Paper has its own two trades.
    pc.shows("/parts/overview", "GBP 100,159.68")
    pc.shows("/parts/overview", "GBP 100,588.80")

    # One live trade matches the backtest, which is enough here for the full weight.
    pc.morning("2027-01-08", (9, 5))
    pc.press("/trading/live/stop")
    pc.shows("/parts/trading/live", "Atlas Stopped")
    assert "Atlas Running" in pc.page("/parts/trading/paper")
    _compare_by_button(pc, "live")
    _confirm_the_full_weight(pc, release)
    pc.press("/trading/live/start")
    pc.shows("/parts/trading/live", "Atlas Running")
    assert f"{_NAME} Paused" in pc.page("/parts/trading/live")
    pc.press("/trading/live/resume", name=_NAME)
    pc.shows("/parts/trading/live", f"{_NAME} Active")
    pc.day("2027-01-08", 102.0, 99.0)
    pc.both_clocks("2027-01-11T09:05:00")
    pc.wait(lambda: pc.capital("live") == pytest.approx(0.2 * 100_159.68), "the full weight")
    pc.open_both("2027-01-11", 99.2)
    pc.wait(lambda: pc.shares() == (100, 100), "both fills")

    # The kill switch of one account closes that account, and the other one trades on.
    pc.press("/trading/live/kill-switch")
    pc.wait(lambda: pc.shares() == (100, 0), "the live positions to be closed")
    pc.shows("/trading/live/kill-switch", "In its records no position is open")
    files = pc.trading["live"].account.kill_switch_file, pc.trading["paper"].account.kill_switch_file
    assert [file.exists() for file in files] == [True, False]
    assert "Atlas Running" in pc.page("/parts/trading/paper")
    refused = pc.client.post("/trading/live/start", data={"confirmed": "yes"}, headers=pc.headers)
    assert refused.status_code == 400

    # The same the other way round.
    pc.press("/trading/paper/kill-switch")
    pc.wait(lambda: pc.shares() == (0, 0), "the paper positions to be closed")
    pc.shows("/trading/paper/kill-switch", "In its records no position is open")
    assert files[1].exists()
