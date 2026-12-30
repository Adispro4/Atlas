"""``live.py`` trades releases, and nothing else (strategy backtest plan, R29 to R36)."""

from __future__ import annotations

import shutil
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import date
from typing import TYPE_CHECKING, Any

import pytest

from src.core.releases import settings_today, shared_code_hash
from tests.e2e.harness import signal


if TYPE_CHECKING:
    from collections.abc import Callable

    from src.strategy.models import PositionView
    from tests.e2e.harness import Atlas, Harness

_SIGNALS = "SELECT strategy_name, outcome, reason, release_id FROM strategy_signals ORDER BY id"


@pytest.fixture
def traded(harness: Harness) -> Harness:
    """Strategy ``trend`` wants 10 AAPL every morning. The last close is 100."""
    harness.add_strategy("trend", lambda _data: signal(10, stop=90, goal=120))
    harness.broker.add_history("AAPL", [100.0] * 60, date(2026, 12, 28))
    return harness


def _run(harness: Harness, *, seconds: float = 0.7) -> int:
    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.settle(seconds)
        await atlas.stop()

    return harness.run(script)


def _buy(harness: Harness) -> None:
    """Run until the entry at the open has filled."""

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.until(lambda: len(harness.broker.sent) == 3, "the bracket")
        harness.set_time("2026-12-29T09:30:00")
        harness.broker.open_market(AAPL=100.0)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 10, "the entry")
        await atlas.settle()
        await atlas.stop()

    assert harness.run(script) == 0


# ── What may start ───────────────────────────────────────────────────────────


def test_a_strategy_without_a_release_does_not_trade(traded: Harness, caplog: pytest.LogCaptureFixture) -> None:
    """The file is there, and it is in the configuration with a weight. The others trade."""
    traded.releases().retire("trend", "a test")
    traded.add_strategy("other", lambda _data: signal(5, stop=90, goal=120), weight=0.0)
    traded.config["capital"]["strategy_weights"] = {"trend": 0.5, "other": 0.5}
    traded._tested.pop("trend")

    assert _run(traded) == 0
    assert "Strategy 'trend' does not trade: there is no release trend" in caplog.text
    assert {(name, outcome) for name, outcome, *_ in traded.rows("audit", _SIGNALS)} == {("other", "submitted")}


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("instruments", {"trend": {"symbol": "AAPL", "schedule": "daily"}}),
        ("universe_strategies", ["trend"]),
        ("strategy_dispatch_modes", {"trend": "tick"}),
    ],
)
def test_the_configuration_may_not_describe_a_strategy(
    traded: Harness, caplog: pytest.LogCaptureFixture, key: str, value: Any
) -> None:
    traded.config["execution"][key] = value

    assert _run(traded) == 1
    assert f"remove execution.{key}" in caplog.text
    assert traded.broker.calls == [], "it did not even connect"


def test_a_paper_release_does_not_trade_live(traded: Harness, caplog: pytest.LogCaptureFixture) -> None:
    traded.releases()
    traded.config["ibkr"]["trading_mode"] = "live"
    traded.broker.account = "U0000000"

    assert _run(traded) == 0
    assert "is for paper trading only" in caplog.text
    assert traded.broker.sent == []


def test_a_release_changed_in_the_database_does_not_trade(traded: Harness, caplog: pytest.LogCaptureFixture) -> None:
    store = traded.releases()
    with closing(sqlite3.connect(store._database)) as connection, connection:
        connection.execute("UPDATE strategy_releases SET form = replace(form, 'unused: int = 1', 'unused: int = 2')")

    assert _run(traded) == 0
    assert "was changed after its promotion" in caplog.text
    assert traded.broker.sent == []


# ── What trades ──────────────────────────────────────────────────────────────


def test_editing_the_file_changes_nothing(traded: Harness) -> None:
    traded.releases()
    shutil.rmtree(traded.folder / "src")

    assert _run(traded) == 0
    assert len(traded.broker.sent) == 3


def test_a_release_trades_under_its_own_name(traded: Harness, caplog: pytest.LogCaptureFixture) -> None:
    """Two releases of one strategy, with everything recorded for the right one."""
    store = traded.releases()
    first = store.get("trend")
    settings = dict(first.form.settings) | {"data.max_daily_move_pct": {"MSFT": 25.0}}
    second = replace(first, release_id="release-2", name="second", run_id="run-2")
    store.add(replace(second, form=replace(first.form, symbols=["MSFT"], settings=settings)))
    traded.config["execution"]["strategies"].append("second")
    traded.config["capital"]["strategy_weights"] = {"trend": 0.5, "second": 0.5}
    caplog.set_level("INFO")
    traded.plans["second"] = lambda _data: signal(4, stop=90, goal=120)
    traded.broker.add_history("MSFT", [100.0] * 60, date(2026, 12, 28))

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.until(lambda: len(traded.broker.sent) == 6, "both brackets")
        traded.set_time("2026-12-29T09:30:00")
        traded.broker.open_market(AAPL=100.0, MSFT=100.0)
        await atlas.until(lambda: atlas.held("second", "MSFT") == 4, "the entry")
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 10, "the entry")
        await atlas.settle()
        await atlas.stop()

    assert traded.run(script) == 0
    expected = {("trend", "release-trend"), ("second", "release-2")}
    for database, table in (("audit", "strategy_signals"), ("audit", "order_audit"), ("live_state", "strategy_trades")):
        assert set(traded.rows(database, f"SELECT strategy_name, release_id FROM {table}")) == expected  # noqa: S608
    assert "Strategy 'second': release release-2 of " in caplog.text
    assert f"fingerprint {store.get('second').form.fingerprint[:12]}, backtest run-2" in caplog.text


def test_a_fill_belongs_to_the_release_that_sent_the_order(traded: Harness) -> None:
    """The new release takes over the position, and its stop belongs to the old one."""
    _buy(traded)
    store = traded.releases()
    store.add(replace(store.get("trend"), release_id="release-new"))

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        traded.broker.trade("AAPL", 89.0)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 0, "the stop")
        await atlas.settle()
        await atlas.stop()

    assert traded.run(script) == 0
    assert traded.rows("live_state", "SELECT side, release_id FROM strategy_trades ORDER BY id") == [
        ("BUY", "release-trend"),
        ("SELL", "release-trend"),
    ]


# ── Changed since the backtest ───────────────────────────────────────────────


def _change_the_code(harness: Harness) -> None:
    store = harness.releases()
    release = store.get("trend")
    store.add(replace(release, release_id="old-code", form=replace(release.form, code_hash="older")))


def _change_a_setting(harness: Harness) -> None:
    harness.releases()
    harness.config["risk"]["entry_collar_pct"] = 1.5


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (_change_the_code, "the code of Atlas that decides its trades has changed"),
        (_change_a_setting, "risk.entry_collar_pct is 1.5 and was 2.0"),
    ],
)
def test_a_changed_strategy_opens_nothing_until_it_is_checked(
    traded: Harness, change: Callable[[Harness], None], reason: str
) -> None:
    change(traded)

    assert _run(traded) == 0
    [(_, outcome, why, _)] = traded.rows("audit", _SIGNALS)
    assert outcome == "rejected"
    assert reason in why
    assert "research.py recheck trend" in why
    assert traded.broker.sent == []

    store = traded.releases()
    release = store.get("trend")
    config, _path = traded.write_config()
    store.record_check(release, shared_code_hash(release.form.source), settings_today(release.form, config), None)
    assert _run(traded) == 0
    assert len(traded.broker.sent) == 3


@pytest.mark.parametrize("stopped_by", ["change", "pause"])
def test_its_closing_rule_and_stop_go_on(harness: Harness, stopped_by: str) -> None:
    def closes(_data: Any, position: PositionView) -> str | None:
        return "seen enough" if position.sessions_held >= 1 else None

    harness.add_strategy("trend", lambda _data: signal(10, stop=90, goal=120), closes=closes)
    harness.broker.add_history("AAPL", [100.0] * 60, date(2026, 12, 28))
    _buy(harness)
    if stopped_by == "change":
        _change_the_code(harness)
    harness.broker.close_market()
    harness.broker.add_history("AAPL", [100.0] * 61, date(2026, 12, 29))
    harness.set_time("2026-12-30T08:50:00")
    assert len(harness.broker.working_orders()) == 2, "stop and target stay"

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        assert atlas.shutdown_manager is not None
        if stopped_by == "pause":
            await atlas.until(lambda: _registered(atlas), "the strategy")
            atlas.shutdown_manager._state_persistence.transition_state("trend", "paused", reason="operator")
        harness.set_time("2026-12-30T09:05:00")
        await atlas.until(lambda: len(harness.rows("audit", _SIGNALS)) == 2, "the closing")
        harness.set_time("2026-12-30T09:30:00")
        harness.broker.open_market(AAPL=100.0)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 0, "the exit")
        await atlas.settle()
        await atlas.stop()

    assert harness.run(script) == 0
    assert harness.rows("audit", _SIGNALS)[1][1:3] == ("submitted", "seen enough")
    harness.assert_consistent()


def _registered(atlas: Atlas) -> bool:
    assert atlas.execution_manager is not None
    return atlas.execution_manager.is_strategy_registered("trend")


def test_a_paused_universe_strategy_sells_and_does_not_buy(harness: Harness) -> None:
    harness.config["risk"]["concentration_limit_pct"] = 100.0
    targets = [{"AAPL": 0.05}, {"MSFT": 0.05}]
    harness.add_universe_strategy(
        "rotate", ["AAPL", "MSFT"], lambda _data: {"positions": targets[0], "confidence": 1.0, "metadata": {}}
    )
    for symbol in ("AAPL", "MSFT"):
        harness.broker.add_history(symbol, [100.0] * 60, date(2026, 12, 28))

    async def first(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.until(lambda: harness.broker.sent, "the buy")
        harness.set_time("2026-12-29T09:30:00")
        harness.broker.open_market(AAPL=100.0, MSFT=100.0)
        await atlas.until(lambda: atlas.held("rotate", "AAPL") > 0, "the entry")
        await atlas.settle()
        assert atlas.shutdown_manager is not None
        atlas.shutdown_manager._state_persistence.transition_state("rotate", "paused", reason="operator")
        await atlas.stop()

    async def second(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.until(lambda: harness.broker.sent, "the sell")
        harness.set_time("2026-12-30T09:30:00")
        harness.broker.open_market(AAPL=100.0, MSFT=100.0)
        await atlas.until(lambda: atlas.held("rotate", "AAPL") == 0, "the exit")
        await atlas.settle(1)
        await atlas.stop()

    assert harness.run(first) == 0
    harness.broker.close_market()
    targets.pop(0)
    for symbol in ("AAPL", "MSFT"):
        harness.broker.add_history(symbol, [100.0] * 61, date(2026, 12, 29))
    harness.set_time("2026-12-30T09:05:00")
    harness.broker.sent.clear()
    assert harness.run(second) == 0
    assert {order.order.action for order in harness.broker.sent} == {"SELL"}
    assert harness.rows("live_state", "SELECT symbol FROM strategy_positions WHERE quantity <> 0") == []
    harness.assert_consistent()
