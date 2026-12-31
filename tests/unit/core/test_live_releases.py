"""A live account has a release of its own under a name (R23), and starts it with a smaller size (R81)."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any

import pytest
from pydantic import ValidationError

from src.core.config import SystemConfig
from src.core.portfolio import parse_portfolio, with_portfolio
from src.core.releases import ReleaseError, ReleaseStore
from src.core.set_aside import SetAsideStore
from tests.unit.core.test_releases import release


if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def paper(tmp_path: Path) -> ReleaseStore:
    return ReleaseStore(tmp_path / "registry.sqlite")


@pytest.fixture
def live(tmp_path: Path) -> ReleaseStore:
    return ReleaseStore(tmp_path / "registry.sqlite", "live")


def test_a_release_on_paper_is_not_live(paper: ReleaseStore, live: ReleaseStore) -> None:
    paper.add(release("r1"))
    assert live.names() == []
    with pytest.raises(ReleaseError, match="is for paper trading only"):
        live.get("trend")
    with pytest.raises(ReleaseError, match="there is no live release trend"):
        live.get_id("trend")


def test_the_same_release_trades_in_both_accounts(paper: ReleaseStore, live: ReleaseStore) -> None:
    paper.add(release("r1"))
    before = paper.get("trend")
    live.go_live(before, [{"name": "trading days", "passed": True}], "first one")

    found = live.get("trend")
    assert (found.release_id, found.level, found.form) == ("r1", "live", before.form)
    assert (found.stages, found.note) == ([{"name": "trading days", "passed": True}], "first one")
    assert found.created_at > before.created_at
    assert paper.get("trend") == before


def test_a_new_version_on_paper_leaves_the_live_one(paper: ReleaseStore, live: ReleaseStore) -> None:
    """Otherwise the live account would lose the release that looks after its position."""
    paper.add(release("r1"))
    live.go_live(paper.get("trend"), [], None)
    paper.add(release("r2", parameters={"length": 50}))

    assert paper.get("trend").release_id == "r2"
    assert live.get("trend").release_id == "r1"
    paper.retire("trend", "no longer wanted")
    assert live.names() == ["trend"]
    paper.add(release("r3", parameters={"length": 60}))
    live.go_live(paper.get("trend"), [], None)
    assert live.get("trend").release_id == "r3"


def test_retiring_concerns_one_account(paper: ReleaseStore, live: ReleaseStore) -> None:
    paper.add(release("r1"))
    live.go_live(paper.get("trend"), [], None)
    live.retire("trend", "stopped")
    assert (paper.names(), live.names()) == (["trend"], [])
    # The same release may go live again later.
    live.go_live(paper.get("trend"), [], None)
    assert live.names() == ["trend"]


def test_a_new_release_cannot_skip_paper(paper: ReleaseStore, live: ReleaseStore) -> None:
    for store, one in ((live, release()), (paper, replace(release(), level="live"))):
        with pytest.raises(ReleaseError, match="goes to paper first"):
            store.add(one)


@pytest.mark.parametrize(("mode", "level"), [("paper", "paper"), ("dry_run", "paper"), ("live", "live")])
def test_the_config_says_which_account(mode: str, level: str, tmp_path: Path) -> None:
    storage = {
        "strategy_registry_db": str(tmp_path / "r.sqlite"),
        "live_state_db": str(tmp_path / "s.sqlite"),
        "audit_db": str(tmp_path / "a.sqlite"),
    }
    config = SystemConfig.model_validate({"ibkr": {"trading_mode": mode}, "storage": storage})
    assert ReleaseStore.of(config).level == level


def test_what_trades_live_cannot_be_set_aside(paper: ReleaseStore, live: ReleaseStore, tmp_path: Path) -> None:
    paper.add(release("r1"))
    live.go_live(paper.get("trend"), [], None)
    paper.retire("trend", "only live from now on")
    with pytest.raises(ValueError, match="released for trading as trend"):
        SetAsideStore(tmp_path / "registry.sqlite").add("trend", 1, "enough")


# ── The size at the start ────────────────────────────────────────────────────


def _config(mode: str, entry: str, tmp_path: Path, **promotion: Any) -> SystemConfig:
    portfolio = parse_portfolio(f"strategies:\n  trend: {entry}\n", tmp_path / "portfolio.yaml")
    raw = {
        "ibkr": {"trading_mode": mode},
        "storage": {"portfolio_file": "portfolio.yaml"},
        "promotion": promotion,
    }
    return SystemConfig.model_validate(with_portfolio(raw, portfolio))


@pytest.mark.parametrize(
    ("mode", "entry", "weight"),
    [
        ("paper", "{weight: 0.2}", 0.2),
        ("live", "{weight: 0.2}", 0.05),
        ("live", "{weight: 0.2, start_share: 0.5}", 0.1),
        ("live", "{weight: 0.2, full_weight_release: r1}", 0.2),
        ("live", "{weight: 0.2, full_weight_release: r0}", 0.05),
    ],
)
def test_the_weight_that_counts(mode: str, entry: str, weight: float, tmp_path: Path) -> None:
    config = _config(mode, entry, tmp_path)
    assert config.traded_weight("trend", "r1") == pytest.approx(weight)
    assert config.capital.strategy_weights == {"trend": 0.2}
    assert config.traded_weight("other", "r1") is None


def test_the_settings_of_the_account_and_of_a_strategy(tmp_path: Path) -> None:
    config = _config("live", "{weight: 0.2, matching_trades: 4}", tmp_path, live_start_share=0.1)
    assert (config.promotion.start_share("trend"), config.promotion.matching_trades("trend")) == (0.1, 4)
    assert config.promotion.matching_trades("other") == 10
    assert not SystemConfig().promotion.allow_live


@pytest.mark.parametrize("entry", ["{weight: 0.2, start_share: 0.5}", "{weight: 0.2, full_weight_release: r1}"])
def test_only_the_live_account_starts_small(entry: str, tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="only in the live account"):
        _config("paper", entry, tmp_path)


@pytest.mark.parametrize("wrong", ["start_share: 0", "start_share: 1.5", "matching_trades: 0", "matching_trades: 2.5"])
def test_wrong_values_are_refused(wrong: str, tmp_path: Path) -> None:
    with pytest.raises(Exception, match="not valid"):
        _config("live", f"{{weight: 0.2, {wrong}}}", tmp_path)
