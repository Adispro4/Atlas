"""Changing weights and limits: only while paused, never a larger loss unasked, and the way back (R31, R32, R66)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import pytest

from src.core.portfolio import LIMITS, Portfolio, PortfolioEntry, read_portfolio
from src.dashboard.actions import ActionRefused
from src.dashboard.own_db import OwnDatabase
from src.dashboard.portfolio_change import compare
from src.dashboard.portfolio_file import PortfolioFile, to_text
from src.dashboard.settings import check_account, load_settings
from src.dashboard.trading_process import ProcessState, ProcessView, TradingProcess
from tests.unit.dashboard.trading_helpers import write_accounts


if TYPE_CHECKING:
    from collections.abc import Iterable

    from src.dashboard.settings import Account


@pytest.fixture
def account(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Account:
    monkeypatch.chdir(tmp_path)
    write_accounts(tmp_path, ("trend", "other"))
    account = load_settings(tmp_path / "config" / "dashboard.yaml").accounts[0]
    assert account.portfolio_file is not None
    account.portfolio_file.write_text(to_text(_portfolio(), "paper"), encoding="utf-8")
    return account


@pytest.fixture
def file(account: Account, tmp_path: Path) -> PortfolioFile:
    return PortfolioFile(account, OwnDatabase(tmp_path / "data" / "dashboard.sqlite"))


def _portfolio(**risk: Any) -> Portfolio:
    limits = {"initial_equity": 100000, "daily_loss_limit": 5000, "kill_switch_max_drawdown_pct": 5.0}
    entries = {"trend": PortfolioEntry(weight=0.25), "other": PortfolioEntry(weight=0.25)}
    return Portfolio(strategies=entries, risk=limits | risk)


def _with(name: str, **values: Any) -> Portfolio:
    before = _portfolio()
    entry = PortfolioEntry(**(before.strategies[name].model_dump() | values))
    return before.model_copy(update={"strategies": {**before.strategies, name: entry}})


def _save(file: PortfolioFile, after: Portfolio, *active: str, confirmed: bool = False) -> str:
    """Save *after* while the strategies *active* are not paused."""

    def not_paused(names: Iterable[str]) -> dict[str, str]:
        return {name: "it is not paused" for name in names if name in active}

    return file.save(after, file.read().stamp, "operator", not_paused=not_paused, larger_loss_confirmed=confirmed)


# ── What a change concerns ───────────────────────────────────────────────


def test_a_weight_concerns_its_strategy_and_a_limit_all_of_them() -> None:
    before = _portfolio()

    assert compare(before, _with("trend", weight=0.3)).affected == ["trend"]
    assert compare(before, _with("other", drift_action="automatic")).affected == ["other"]
    for limit in LIMITS:
        change = compare(before, _portfolio(**{limit: 7}))
        assert (list(change.limits), change.affected) == ([limit], ["trend", "other"])
    assert not compare(before, before).anything


def test_the_order_and_the_muted_alerts_concern_no_strategy() -> None:
    before = _portfolio()
    turned = before.model_copy(update={"strategies": dict(reversed(before.strategies.items()))})
    muted = before.model_copy(update={"muted_events": ["drift"]})

    assert compare(before, turned).reordered
    assert compare(before, muted).muted
    assert [compare(before, after).affected for after in (turned, muted)] == [[], []]


@pytest.mark.parametrize(
    ("limits", "larger"),
    [
        ({"daily_loss_limit": 5001}, ["daily_loss_limit"]),
        ({"daily_loss_limit": 4999}, []),
        ({"kill_switch_max_drawdown_pct": 6.0, "daily_loss_limit": 6000}, None),
        ({"max_position_size": 1_000_000}, []),
    ],
)
def test_which_limits_allow_a_larger_loss(limits: dict[str, float], larger: list[str] | None) -> None:
    expected = ["daily_loss_limit", "kill_switch_max_drawdown_pct"] if larger is None else larger

    assert compare(_portfolio(), _portfolio(**limits)).larger_losses == expected


def test_a_limit_that_the_new_version_leaves_out_counts_with_its_default() -> None:
    after = _portfolio()
    risk = {name: value for name, value in after.risk.items() if name != "daily_loss_limit"}

    change = compare(_portfolio(), after.model_copy(update={"risk": risk}))

    assert change.limits["daily_loss_limit"] == (5000, 10000)
    assert change.larger_losses == ["daily_loss_limit"]


# ── Saving ───────────────────────────────────────────────────────────────


def test_a_weight_is_saved_with_its_old_value(file: PortfolioFile) -> None:
    assert "from the next start" in _save(file, _with("trend", weight=0.3), "other")

    assert file.read().portfolio == _with("trend", weight=0.3)
    last = file.last_change()
    assert last is not None
    assert last.what == "trend: weight 0.25 to 0.3"


@pytest.mark.parametrize(
    ("after", "words"),
    [
        (_with("trend", weight=0.3), "trend: It is not paused"),
        (_with("trend", drift_action="automatic", pause_at_fall_pct=12.0), "trend: It is not paused"),
        (_portfolio(daily_loss_limit=4000), "trend: It is not paused"),
        (_portfolio(), "Nothing was changed"),
        (Portfolio(strategies={"trend": PortfolioEntry(weight=0.25)}), "added and taken out on the trading page"),
        (_with("other", weight=0.8), "stays as it was"),
        (_portfolio(daily_loss_limit="many"), "stays as it was|larger loss"),
    ],
)
def test_what_is_refused_leaves_the_file_alone(
    file: PortfolioFile, account: Account, after: Portfolio, words: str
) -> None:
    assert account.portfolio_file is not None
    before = account.portfolio_file.read_bytes()

    with pytest.raises(ActionRefused, match=words):
        _save(file, after, "trend")

    assert account.portfolio_file.read_bytes() == before
    assert file.last_change() is None


def test_a_larger_loss_needs_its_own_confirmation(file: PortfolioFile) -> None:
    after = _portfolio(daily_loss_limit=8000)
    with pytest.raises(ActionRefused, match="larger loss"):
        _save(file, after)

    _save(file, after, confirmed=True)

    assert file.read().portfolio.risk["daily_loss_limit"] == 8000


def test_muted_alerts_reach_the_config_of_the_account(file: PortfolioFile, account: Account) -> None:
    after = _portfolio().model_copy(update={"muted_events": ["drift", "connection_back"]})

    _save(file, after, "trend", "other")

    assert check_account(account.config_path).notifications.muted_events == ["drift", "connection_back"]
    unknown = after.model_copy(update={"muted_events": ["no such alert"]})
    with pytest.raises(ActionRefused, match="stays as it was"):
        _save(file, unknown)


# ── Undo ─────────────────────────────────────────────────────────────────


def test_undo_goes_back_and_forth_under_the_same_rules(file: PortfolioFile) -> None:
    _save(file, _portfolio(daily_loss_limit=3000))
    _last, before = file.before_last_change()

    with pytest.raises(ActionRefused, match="larger loss"):
        _save(file, before)
    with pytest.raises(ActionRefused, match="not paused"):
        _save(file, before, "other", confirmed=True)
    _save(file, before, confirmed=True)

    assert file.read().portfolio == _portfolio()
    assert file.before_last_change()[1] == _portfolio(daily_loss_limit=3000)


def test_what_cannot_be_undone(file: PortfolioFile, account: Account) -> None:
    with pytest.raises(ActionRefused, match="no change that can be undone"):
        file.before_last_change()
    file.drop("other", file.read().stamp, "operator")
    with pytest.raises(ActionRefused, match="took one out"):
        file.before_last_change()
    assert account.portfolio_file is not None
    account.portfolio_file.write_text(to_text(_portfolio(), "paper"), encoding="utf-8")
    with pytest.raises(ActionRefused, match="edited by hand"):
        file.before_last_change()


def test_the_shipped_files_say_which_alerts_are_muted() -> None:
    folder = Path(__file__).resolve().parents[3] / "config"

    for name in ("portfolio_paper.yaml", "portfolio_live.yaml.example"):
        assert read_portfolio(folder / name).muted_events == []


# ── Who may trade ────────────────────────────────────────────────────────


def _asked(account: Account, monkeypatch: pytest.MonkeyPatch, view: ProcessView, *names: str) -> dict[str, str]:
    process = TradingProcess(account, time_zone=ZoneInfo("Europe/London"))
    monkeypatch.setattr(process, "look", lambda *, fresh=False: view)
    return process.not_paused(names)


def test_only_what_cannot_open_a_position_counts_as_paused(account: Account, monkeypatch: pytest.MonkeyPatch) -> None:
    states = ["active", "not_started", "something new", "paused", "isolated", "disabled", "refused", "no_strategy"]
    live: Any = SimpleNamespace(strategies=[SimpleNamespace(name=f"in {state}", state=state) for state in states])
    view = ProcessView(ProcessState.RUNNING, running=True, live=live)

    found = _asked(account, monkeypatch, view, *(f"in {state}" for state in states), "added since")

    assert list(found) == ["in active", "in not_started", "in something new"]


@pytest.mark.parametrize(("running", "in_the_way"), [(False, []), (True, ["trend"]), (None, ["trend"])])
def test_a_process_that_says_nothing(
    account: Account, monkeypatch: pytest.MonkeyPatch, running: bool | None, in_the_way: list[str]
) -> None:
    view = ProcessView(ProcessState.UNKNOWN, running=running)

    assert list(_asked(account, monkeypatch, view, "trend")) == in_the_way
    assert _asked(account, monkeypatch, view) == {}
