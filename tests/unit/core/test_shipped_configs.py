"""The config files in the repository are valid, and give every account files of its own."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from src.core.config import SystemConfig, load_and_validate_config


_FOLDER = Path(__file__).resolve().parents[3] / "config"
_FILES = {
    "paper": "config.yaml",
    "live": "config_live.yaml.example",
    "dry_run": "config_dry_run.yaml.example",
}


@pytest.fixture
def configs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, SystemConfig]:
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.delenv("CONFIG_PATH", raising=False)
    # The live account has its own files, copied from the examples.
    (tmp_path / "config").mkdir()
    for file in _FOLDER.glob("*.yaml*"):
        shutil.copy(file, tmp_path / "config" / file.name.removesuffix(".example"))
    monkeypatch.chdir(tmp_path)
    return {mode: load_and_validate_config(_FOLDER / file) for mode, file in _FILES.items()}


def test_each_file_is_for_its_own_mode(configs: dict[str, SystemConfig]) -> None:
    assert {mode: config.ibkr.trading_mode for mode, config in configs.items()} == {mode: mode for mode in _FILES}


def test_accounts_share_nothing(configs: dict[str, SystemConfig]) -> None:
    databases = [
        Path(path).resolve()
        for config in configs.values()
        for path in (config.storage.live_state_db, config.storage.audit_db)
    ]
    assert len(set(databases)) == len(databases)
    assert len({config.monitoring.api_port for config in configs.values()}) == len(configs)
    assert len({config.ibkr.active_client_id for config in configs.values()}) == len(configs)


def test_all_files_agree_on_the_client_ids(configs: dict[str, SystemConfig]) -> None:
    """Otherwise two processes started from different files could use the same one."""
    ids = {
        (c.ibkr.client_id_live, c.ibkr.client_id_paper, c.ibkr.client_id_dry_run, c.ibkr.client_id_research)
        for c in configs.values()
    }
    assert len(ids) == 1


def test_all_files_agree_on_what_a_ticker_means(configs: dict[str, SystemConfig]) -> None:
    listings = [config.execution.listings for config in configs.values()]
    assert listings[0]
    assert all(other == listings[0] for other in listings)


def test_every_trading_account_names_its_limits(configs: dict[str, SystemConfig]) -> None:
    """``live.py`` does not start otherwise."""
    assert {mode: config.risk.amounts_left_out for mode, config in configs.items()} == {mode: [] for mode in _FILES}


def test_paper_and_live_have_a_portfolio_file_of_their_own(configs: dict[str, SystemConfig]) -> None:
    assert configs["paper"].storage.portfolio_file == "./config/portfolio_paper.yaml"
    assert configs["live"].storage.portfolio_file == "./config/portfolio_live.yaml"


def test_nothing_trades_until_adam_adds_it(configs: dict[str, SystemConfig]) -> None:
    for config in configs.values():
        assert not config.execution.strategies
        assert not config.execution.universe_strategies
