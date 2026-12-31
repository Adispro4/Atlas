"""The operator's commands to a running Atlas, sent through its real API with the token (dashboard plan R28 to R100)."""

from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import date
from typing import TYPE_CHECKING, Any

import httpx
import live
import pytest

from src.core.config import load_and_validate_config
from src.core.live_api import TOKEN_HEADER, LiveState, StrategyStatus, read_token, token_file
from src.core.run_window import trading_lock
from tests.e2e.harness import signal


if TYPE_CHECKING:
    from tests.e2e.harness import Atlas, Harness

FLAT = signal(0, side=0, stop=1, goal=2)


class Api:
    """The API of the running process, as the dashboard uses it."""

    def __init__(self, harness: Harness) -> None:
        self._database = harness.folder / "data/live_state.sqlite"
        self._url = f"http://127.0.0.1:{harness.config['monitoring']['api_port']}"

    async def ask(self, method: str, path: str, *, token: str | None = None, **body: Any) -> httpx.Response:
        given = token if token is not None else read_token(self._database)
        async with httpx.AsyncClient(trust_env=False, timeout=10) as client:
            headers = {TOKEN_HEADER: given or ""}
            return await client.request(method, self._url + path, headers=headers, json=body or None)

    async def do(self, command: str, name: str = "trend", **body: Any) -> str:
        """Carry out a command and return the answer."""
        response = await self.ask("POST", f"/api/strategy/{name}/{command}", **body)
        assert response.status_code == 200, response.text
        return str(response.json()["message"])

    async def refusal(self, command: str, name: str = "trend", **body: Any) -> str:
        response = await self.ask("POST", f"/api/strategy/{name}/{command}", **body)
        assert response.status_code == 409, response.text
        return str(response.json()["detail"])

    async def state(self) -> LiveState:
        response = await self.ask("GET", "/api/state")
        assert response.status_code == 200, response.text
        return LiveState.model_validate(response.json())

    async def strategy(self, name: str = "trend") -> StrategyStatus:
        return next(item for item in (await self.state()).strategies if item.name == name)


async def _api(atlas: Atlas, harness: Harness) -> Api:
    """The API, once Atlas has started and all strategies run."""
    await atlas.started()
    api = Api(harness)

    async def answers() -> bool:
        try:
            return all(item.state != "not_started" for item in (await api.state()).strategies)
        except httpx.ConnectError:
            return False

    for _ in range(200):
        if await answers():
            return api
        await asyncio.sleep(0.05)
    pytest.fail("the API did not answer")


def _open_market_hours(harness: Harness) -> None:
    """A strategy for the orders of the test, an hour after the open."""
    harness.set_time("2026-12-29T10:30:00")
    harness.allow_orders()


def _bars(harness: Harness, last: date = date(2026, 12, 28)) -> None:
    harness.broker.add_history("AAPL", [100.0] * 60, last)


def test_nothing_is_answered_without_the_token_of_this_start(harness: Harness) -> None:
    _open_market_hours(harness)
    tokens: list[str | None] = []
    database = harness.folder / "data/live_state.sqlite"

    async def script(atlas: Atlas) -> None:
        api = await _api(atlas, harness)
        for wrong in ("", "wrong", *filter(None, tokens)):
            for method, path in (("GET", "/api/state"), ("POST", "/api/stop"), ("POST", "/api/strategy/trend/pause")):
                assert (await api.ask(method, path, token=wrong)).status_code == 403
        tokens.append(read_token(database))
        if sys.platform != "win32":
            assert token_file(database).stat().st_mode & 0o777 == 0o600
        assert (await api.strategy()).state == "active"
        assert (await api.ask("POST", "/api/stop")).status_code == 200

    assert harness.run(script) == 0
    assert read_token(database) is None, "the token goes with the process"
    assert harness.run(script) == 0
    assert tokens[0] != tokens[1]


def test_stop_is_the_orderly_shutdown(harness: Harness) -> None:
    async def script(atlas: Atlas) -> None:
        api = await _api(atlas, harness)
        harness.broker.open_market(AAPL=100.0)
        await atlas.want(100)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 100, "the entry")
        assert (await api.ask("POST", "/api/stop")).json()["message"].startswith("Trading stops")

    _open_market_hours(harness)
    assert harness.run(script) == 0
    stops = [(o.order.orderType, o.quantity) for o in harness.broker.working_orders()]
    assert sorted(stops) == [("LMT", 100), ("STP", 100)], "stop and target stay at the broker"
    last = "SELECT event_type, reason FROM risk_events ORDER BY id DESC LIMIT 1"
    assert harness.rows("live_state", last) == [("graceful_shutdown", "the operator stopped it")]
    assert harness.rows("live_state", "SELECT phase FROM session_state") == [("stopped",)]
    assert harness.rows("audit", "SELECT trigger_source FROM shutdown_snapshots") == [("operator",)]
    harness.assert_consistent()


def test_state_tells_what_runs_and_what_it_holds(harness: Harness) -> None:
    _open_market_hours(harness)
    harness.config["execution"]["strategies"].append("no_such_release")
    harness.config["capital"]["strategy_weights"] = {"trend": 0.5, "no_such_release": 0.5}

    async def script(atlas: Atlas) -> None:
        api = await _api(atlas, harness)
        harness.broker.open_market(AAPL=100.0)
        await atlas.want(100)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 100, "the entry")
        state = await api.state()
        assert (state.mode, state.status, state.halted_today) == ("paper", "running", False)
        assert state.connection.connected
        assert [(run.city, run.at.isoformat()) for run in state.next_runs] == [
            ("New York", "2026-12-30T14:00:00+00:00")
        ]
        trend, missing = state.strategies
        assert (trend.name, trend.state, trend.running, trend.release_id) == ("trend", "active", True, "release-trend")
        assert [(p.symbol, p.quantity, p.currency) for p in trend.positions] == [("AAPL", "100", "USD")]
        assert trend.working_orders == 0, "stops and targets do not count"
        assert (missing.name, missing.state, missing.running) == ("no_such_release", "refused", False)
        assert missing.reason
        await atlas.stop()

    assert harness.run(script) == 0


def test_a_paused_strategy_opens_nothing_and_resumes_without_a_restart(harness: Harness) -> None:
    """R28: a working entry is withdrawn, the position keeps its stop and target, and the pause outlives a restart."""
    _open_market_hours(harness)

    async def first(atlas: Atlas) -> None:
        api, broker = await _api(atlas, harness), harness.broker
        broker.open_market(AAPL=101.0)
        order_id = (await atlas.want(100, price=100.0)).order_id
        assert order_id is not None
        broker.fill(order_id, 40, 100.0)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 40, "part of the entry")

        assert "is paused" in await api.do("pause")
        await atlas.settle()
        assert not [o for o in broker.working_orders() if o.order.action == "BUY"], "the rest of the entry is withdrawn"
        assert sorted((o.order.orderType, o.remaining) for o in broker.working_orders()) == [("LMT", 40), ("STP", 40)]
        assert (await atlas.want(100)).rejection_reason == "the strategy is paused"
        status = await api.strategy()
        assert (status.state, status.running, status.reason) == ("paused", True, "paused by the operator")
        await atlas.stop()

    async def second(atlas: Atlas) -> None:
        api = await _api(atlas, harness)
        harness.broker.open_market(AAPL=100.0)
        assert (await atlas.want(100)).rejection_reason == "the strategy is paused", "after a restart as well"
        assert "is active" in await api.do("resume")
        assert (await atlas.want(100)).status == "submitted"
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 100, "the rest")
        await atlas.stop()

    assert harness.run(first) == 0
    harness.assert_consistent()
    assert harness.run(second) == 0
    harness.assert_consistent()
    moves = harness.rows("audit", "SELECT from_state, to_state, reason FROM strategy_transitions ORDER BY id")
    assert ("active", "paused", "paused by the operator") in moves
    assert ("paused", "active", "operator_resume") in moves


def test_an_entry_that_could_not_be_withdrawn_is_withdrawn_after_the_reconnection(harness: Harness) -> None:
    _open_market_hours(harness)

    async def script(atlas: Atlas) -> None:
        api, broker = await _api(atlas, harness), harness.broker
        broker.open_market(AAPL=101.0)
        await atlas.want(100, price=100.0)
        await atlas.settle()
        broker.drop_connection()
        await atlas.until(lambda: not atlas.gateway.is_connected, "the loss of the connection")
        connection = (await api.state()).connection
        assert (connection.connected, connection.problem) == (False, "no connection to TWS")
        assert "did not confirm that its entry orders in AAPL are cancelled" in await api.do("pause")
        await atlas.until(lambda: atlas.gateway.is_connected, "the reconnection")
        await atlas.until(lambda: not broker.working_orders(), "the entry to be withdrawn")
        assert (await api.state()).connection.connected
        await atlas.stop()

    assert harness.run(script) == 0


def _broken(harness: Harness, *, fails: list[bool], runs: list[int]) -> None:
    """A strategy that fails while ``fails[0]``, and closes its position once it does not."""

    def plan(data: Any) -> dict[str, Any]:
        runs.append(len(data))
        if fails[0]:
            msg = "no such column"
            raise ValueError(msg)
        return FLAT

    def closes(_data: Any, _position: Any) -> str | None:
        if fails[0]:
            msg = "no such column"
            raise ValueError(msg)
        return "rule"

    harness.add_strategy("trend", plan, closes=closes)


def test_a_strategy_that_failed_starts_again_without_a_restart(harness: Harness) -> None:
    """R97: its closing rule does not run while it is stopped, and does at the next run after it was started again."""
    fails, runs = [True], list[int]()
    _broken(harness, fails=fails, runs=runs)
    _bars(harness)

    async def script(atlas: Atlas) -> None:
        api, broker = await _api(atlas, harness), harness.broker
        await atlas.until(lambda: runs, "the run that fails")
        await atlas.settle()
        status = await api.strategy()
        assert (status.state, status.running, status.times_stopped) == ("isolated", False, 1)
        assert status.reason == "unhandled_signal_exception: ValueError: no such column"
        assert not status.needs_confirmation

        fails[0] = False
        assert "acts at its next run" in await api.do("resume")
        status = await api.strategy()
        assert (status.state, status.running) == ("active", True)

        harness.set_time("2026-12-29T10:00:00")
        broker.open_market(AAPL=100.0)
        await atlas.want(100)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 100, "an entry")
        broker.close_market()
        _bars(harness, date(2026, 12, 29))
        harness.set_time("2026-12-30T09:01:00")
        await atlas.until(lambda: any(o.order.orderType == "MKT" for o in broker.working_orders()), "the closing order")
        harness.set_time("2026-12-30T09:30:00")
        broker.open_market(AAPL=101.0)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 0, "the position to be closed by its rule")
        await atlas.stop()

    assert harness.run(script) == 0
    harness.assert_consistent()


def test_a_failed_strategy_stays_stopped_after_a_restart(harness: Harness) -> None:
    """Only the operator starts it again, also after an orderly stop."""
    fails, runs = [True], list[int]()
    _broken(harness, fails=fails, runs=runs)
    _bars(harness)

    async def fail_and_stop(atlas: Atlas) -> None:
        api = await _api(atlas, harness)
        await atlas.until(lambda: runs, "the run that fails")
        await atlas.settle()
        await api.ask("POST", "/api/stop")

    async def look(atlas: Atlas) -> None:
        status = await (await _api(atlas, harness)).strategy()
        assert (status.state, status.running, status.times_stopped) == ("isolated", False, 1)
        assert status.reason == "unhandled_signal_exception: ValueError: no such column"
        await atlas.stop()

    assert harness.run(fail_and_stop) == 0
    assert harness.run(look) == 0
    assert len(runs) == 1


def test_after_the_third_failure_the_operator_must_confirm(harness: Harness) -> None:
    """R97 and D23: with the confirmation it runs again, also through the command line after a restart."""
    fails, runs = [True], list[int]()
    _broken(harness, fails=fails, runs=runs)
    _bars(harness)

    async def fail_twice_more(atlas: Atlas) -> None:
        api = await _api(atlas, harness)
        day = 29
        for times in (1, 2, 3):
            await atlas.until(lambda times=times: len(runs) == times, f"failure {times}")
            await atlas.settle()
            assert (await api.strategy()).times_stopped == times
            if times < 3:
                await api.do("resume")
                _bars(harness, date(2026, 12, day))
                day += 1
                harness.set_time(f"2026-12-{day}T09:01:00")
        status = await api.strategy()
        assert (status.state, status.needs_confirmation, status.running) == ("disabled", True, False)
        assert "confirm that the cause is solved" in await api.refusal("resume")
        assert (await api.strategy()).state == "disabled"
        await api.do("resume", cause_solved=True)
        assert (await api.strategy()).state == "active"
        assert (await api.strategy()).running
        await atlas.stop()

    assert harness.run(fail_twice_more) == 0


def test_resume_by_command_starts_the_strategy_of_the_running_process(
    harness: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    fails, runs = [True], list[int]()
    _broken(harness, fails=fails, runs=runs)
    _bars(harness)

    async def script(atlas: Atlas) -> None:
        api = await _api(atlas, harness)
        await atlas.until(lambda: runs, "the run that fails")
        await atlas.settle()
        config = load_and_validate_config(harness.folder / "config.yaml")
        with trading_lock("paper"):  # live.main() holds it
            assert await asyncio.to_thread(live._resume_strategy, config, "trend") == 0
            assert await asyncio.to_thread(live._resume_strategy, config, "nobody") == 1
        assert (await api.strategy()).running
        await atlas.stop()

    assert harness.run(script) == 0
    printed = capsys.readouterr()
    assert "'trend' is active" in printed.out
    assert "no strategy 'nobody'" in printed.err


def test_a_strategy_is_removed_only_when_it_holds_nothing(harness: Harness) -> None:
    """R98."""
    _open_market_hours(harness)

    async def script(atlas: Atlas) -> None:
        api, broker = await _api(atlas, harness), harness.broker
        broker.open_market(AAPL=100.0)
        await atlas.want(100)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 100, "the entry")
        assert "still holds 100 AAPL" in await api.refusal("remove")
        assert (await api.strategy()).state == "active", "a refusal changes nothing"
        config = load_and_validate_config(harness.folder / "config.yaml")
        args = argparse.Namespace(strategy="trend", symbol="AAPL")
        assert await live._run_cli_command(config, "flatten", args) == 0
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 0, "the closing")
        await atlas.settle()
        assert "no longer runs" in await api.do("remove")
        status = await api.strategy()
        assert (status.state, status.running, status.reason) == ("paused", False, "removed by the operator")
        await atlas.stop()

    assert harness.run(script) == 0
    harness.assert_consistent()


def test_a_universe_strategy_that_failed_starts_again(harness: Harness) -> None:
    """The only one of its kind, so its scheduler had nothing left to do."""
    fails, runs = [True], list[int]()

    def plan(data: Any) -> dict[str, Any]:
        runs.append(len(data))
        if fails[0]:
            msg = "no such column"
            raise ValueError(msg)
        return {"positions": {"AAPL": 0.5}, "confidence": 0.9, "metadata": {}}

    harness.add_universe_strategy("basket", ["AAPL"], plan)
    _bars(harness)

    async def script(atlas: Atlas) -> None:
        api, broker = await _api(atlas, harness), harness.broker
        for day in (29, 30, 31):
            await atlas.until(lambda count=day - 28: len(runs) == count, f"the run of {day} December")
            await atlas.settle()
            if day < 31:
                _bars(harness, date(2026, 12, day))
                harness.set_time(f"2026-12-{day + 1}T09:01:00")
        status = await api.strategy("basket")
        assert (status.state, status.running) == ("isolated", False)
        assert status.reason == "3 consecutive failures: ValueError: no such column"
        fails[0] = False
        await api.do("resume", "basket")
        assert (await api.strategy("basket")).running
        _bars(harness, date(2027, 1, 1))  # a session like any other to the simulated broker
        harness.set_time("2027-01-04T09:01:00")
        await atlas.until(lambda: broker.working_orders("AAPL"), "the order of the next run")
        await atlas.stop()

    assert harness.run(script, timeout=40) == 0
    assert len(runs) == 4


def test_after_a_lost_connection_the_stop_names_the_run_that_is_missed(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R100: the reason is saved, so that the dashboard can show it after the process has ended."""
    from src.gateway.gateway import IBKRGateway

    monkeypatch.setattr(IBKRGateway, "_RTH_BUDGET_SECONDS", 0.2)
    _open_market_hours(harness)

    async def script(atlas: Atlas) -> None:
        await _api(atlas, harness)
        monkeypatch.setattr(IBKRGateway, "_attempt_reconnect", lambda _self, _attempt: asyncio.sleep(0, result=False))
        harness.broker.drop_connection()
        assert atlas.shutdown_manager is not None
        await atlas.until(lambda: atlas.shutdown_manager.shutdown_in_progress, "the shutdown")

    assert harness.run(script) == 1
    ((reason,),) = harness.rows("live_state", "SELECT reason FROM risk_events WHERE event_type = 'graceful_shutdown'")
    assert reason == (
        "TWS was not back after 0 seconds. Unless Atlas is started again before, "
        "it misses the run in New York on 30 December at 09:00 local time"
    )
