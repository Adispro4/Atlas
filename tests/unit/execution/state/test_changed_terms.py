"""Weights and limits that changed while a strategy was not paused stop its entries at the next start."""

from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

from src.core.config import SystemConfig
from src.execution.state.changed_terms import pause_after_changes
from src.execution.state.state import SHUTDOWN_PAUSE_REASON
from tests.unit.execution.state.test_currency_state import _open, _run


if TYPE_CHECKING:
    from pathlib import Path

    from src.execution.state.state import StatePersistence


def _config(weight: float = 0.1, **risk: Any) -> SystemConfig:
    return SystemConfig.model_validate(
        {"capital": {"strategy_weights": {"ant": weight, "bee": 0.2}}, "risk": {"daily_loss_limit": 2000, **risk}}
    )


def _starts(
    tmp_path: Path,
    second: SystemConfig,
    *,
    ended: str | None = SHUTDOWN_PAUSE_REASON,
    notifier: Any = None,
) -> tuple[list[str], dict[str, bool], dict[str, str]]:
    """Start with ``_config()``, end as *ended* says, and start with *second*.

    Returns what the second start paused, what then runs, and all states.
    """

    async def body() -> tuple[list[str], dict[str, bool], dict[str, str]]:
        async with _open(tmp_path) as (state, _ledger):
            assert await pause_after_changes(state, _config(), ["ant", "bee"], None) == []
            for name in ("ant", "bee"):
                assert state.activate_strategy(name)
                if ended is not None:
                    state.transition_state(name, "paused", reason=ended)
        async with _open(tmp_path) as (state, _ledger):
            paused = await pause_after_changes(state, second, ["ant", "bee"], notifier)
            runs = {name: state.activate_strategy(name) for name in ("ant", "bee")}
            return paused, runs, state.get_all_states()

    return _run(body)  # type: ignore[no-any-return]


@pytest.mark.parametrize("ended", [SHUTDOWN_PAUSE_REASON, None], ids=["shutdown", "crash"])
def test_a_changed_weight_pauses_only_its_strategy(tmp_path: Path, ended: str | None) -> None:
    notifier = AsyncMock()
    paused, runs, states = _starts(tmp_path, _config(0.15), ended=ended, notifier=notifier)
    assert paused == ["ant"]
    assert states == {"ant": "paused", "bee": "active"}
    assert runs == {"ant": True, "bee": True}, "a paused one still runs, to close what it holds"
    ((severity, event, text, name),) = [call.args for call in notifier.send_alert.await_args_list]
    assert (severity, event, name) == ("CRITICAL", "strategy_paused", "ant")
    assert "weight was 0.1 and is 0.15" in text
    with sqlite3.connect(tmp_path / "audit.sqlite") as audit:
        query = (
            "SELECT to_state, reason FROM strategy_transitions WHERE strategy_name = 'ant' ORDER BY rowid DESC LIMIT 1"
        )
        (last,) = audit.execute(query).fetchall()
    assert last == ("paused", "changed while it was not paused: weight was 0.1 and is 0.15")


def test_a_changed_limit_pauses_all(tmp_path: Path) -> None:
    paused, _runs, states = _starts(tmp_path, _config(daily_loss_limit=3000))
    assert paused == ["ant", "bee"]
    assert states == {"ant": "paused", "bee": "paused"}


@pytest.mark.parametrize("limit", [{"concentration_limit_pct": 25.0}, {"max_currency_exposure_pct": 10.0}])
def test_every_limit_counts_wherever_it_is_written(tmp_path: Path, limit: dict[str, float]) -> None:
    assert _starts(tmp_path, _config(**limit))[0] == ["ant", "bee"]


def test_without_a_change_both_go_on(tmp_path: Path) -> None:
    paused, _runs, states = _starts(tmp_path, _config())
    assert (paused, states) == ([], {"ant": "active", "bee": "active"})


def test_a_change_while_paused_is_taken_over_and_the_pause_stays(tmp_path: Path) -> None:
    paused, _runs, states = _starts(tmp_path, _config(0.15), ended="operator_pause")
    assert (paused, states) == ([], {"ant": "paused", "bee": "paused"})

    async def third_start() -> None:
        async with _open(tmp_path) as (state, _ledger):
            state.transition_state("ant", "active", reason="operator_resume")
            assert await pause_after_changes(state, _config(0.15), ["ant", "bee"], None) == []

    _run(third_start)


def test_one_stopped_after_errors_stays_so(tmp_path: Path) -> None:
    async def body() -> None:
        async with _open(tmp_path) as (state, _ledger):
            await pause_after_changes(state, _config(), ["ant"], None)
            state.activate_strategy("ant")
            state.transition_state("ant", "isolated", reason="errors")
            assert await pause_after_changes(state, _config(0.15), ["ant"], None) == []
            assert state.get_state("ant") == "isolated"
            assert state.load_terms("ant") == {**(state.load_terms("ant") or {}), "weight": 0.15}

    _run(body)


def test_a_strategy_that_comes_back_is_compared_with_its_own_last_start(tmp_path: Path) -> None:
    async def body() -> None:
        async with _open(tmp_path) as (state, _ledger):
            await pause_after_changes(state, _config(), ["ant", "bee"], None)
            state.activate_strategy("ant")
            state.transition_state("ant", "paused", reason=SHUTDOWN_PAUSE_REASON)
            await pause_after_changes(state, _config(0.3), ["bee"], None)  # taken out of the file for a while
            assert await pause_after_changes(state, _config(0.3), ["ant", "bee"], None) == ["ant"]

    _run(body)


def test_a_setting_that_another_version_did_not_know_is_no_change(tmp_path: Path) -> None:
    async def body() -> None:
        async with _open(tmp_path) as (state, _ledger):
            await pause_after_changes(state, _config(), ["ant"], None)
            state.activate_strategy("ant")
            known = state.load_terms("ant") or {}
            del known["entry_collar_pct"]
            state.save_terms("ant", known | {"an_old_limit": 7})
            assert await pause_after_changes(state, _config(), ["ant"], None) == []
            assert "entry_collar_pct" in (state.load_terms("ant") or {})

    _run(body)


def test_an_alert_that_fails_does_not_stop_the_start(tmp_path: Path) -> None:
    notifier = AsyncMock()
    notifier.send_alert.side_effect = OSError("no network")
    assert _starts(tmp_path, _config(daily_loss_limit=1), notifier=notifier)[0] == ["ant", "bee"]


def _pause(state: StatePersistence, name: str) -> bool:
    return state.pause_at_start(name, "a change")


def test_an_unknown_strategy_is_not_paused(tmp_path: Path) -> None:
    async def body() -> None:
        async with _open(tmp_path) as (state, _ledger):
            assert _pause(state, "nobody") is False
            state.register_strategy("new", "promoted")
            assert _pause(state, "new") is False

    _run(body)


def _with_rule(**rule: Any) -> SystemConfig:
    config = _config().model_dump()
    config["drift"] = {"strategies": {"ant": rule}}
    return SystemConfig.model_validate(config)


@pytest.mark.parametrize(
    "rule", [{"drift_action": "automatic"}, {"drift_action": "automatic", "pause_at_fall_pct": 12}]
)
def test_a_changed_drift_rule_pauses_only_its_strategy(tmp_path: Path, rule: dict[str, Any]) -> None:
    paused, _runs, states = _starts(tmp_path, _with_rule(**rule))
    assert paused == ["ant"]
    assert states == {"ant": "paused", "bee": "active"}


def test_a_setting_that_the_older_version_did_not_know_is_no_change(tmp_path: Path) -> None:
    async def body() -> None:
        async with _open(tmp_path) as (state, _ledger):
            state.activate_strategy("ant")
            state.save_terms("ant", {"weight": 0.1, "daily_loss_limit": 2000.0})
            assert await pause_after_changes(state, _with_rule(drift_action="automatic"), ["ant"], None) == []
            saved = state.load_terms("ant")
            assert saved is not None
            assert saved["drift_action"] == "automatic", "from now on it counts"

    _run(body)
