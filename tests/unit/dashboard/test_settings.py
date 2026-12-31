"""Settings files that are right and wrong."""

from __future__ import annotations

from pathlib import Path

import pytest

from src.core.errors import ConfigurationError
from src.dashboard.settings import Settings, load_settings
from tests.unit.dashboard.workspace import account_config, write_yaml


_REPOSITORY = Path(__file__).resolve().parents[3]


def _dashboard(workspace: Path, **changes: object) -> Path:
    data = {"accounts": ["config/config.yaml"], **changes}
    return write_yaml(workspace / "config" / "d.yaml", data)


def test_accounts_are_read_from_their_config_files(settings: Settings, workspace: Path) -> None:
    paper, live = settings.accounts

    assert (paper.mode, paper.label, paper.api_port) == ("paper", "PAPER", 8421)
    assert (live.mode, live.label, live.api_port) == ("live", "LIVE", 8422)
    assert paper.state_db == workspace / "data" / "live_state.sqlite"
    assert live.audit_db == workspace / "data" / "live" / "audit.sqlite"
    assert paper.kill_switch_file == workspace / "data" / "KILLSWITCH_PAPER"
    assert live.lock_file == workspace / "data" / ".trading_live.lock"
    assert paper.log_file == workspace / "logs" / "live_paper.jsonl"
    assert paper.config_path == workspace / "config" / "config.yaml"
    assert settings.own_database == workspace / "data" / "dashboard.sqlite"
    assert settings.url == "http://127.0.0.1:8420"
    assert str(settings.time_zone) == "Europe/London"
    assert settings.allow_live_start is False


def test_dry_run_has_its_own_label(workspace: Path) -> None:
    write_yaml(workspace / "config" / "dry.yaml", account_config("dry_run", 8423))

    account = load_settings(_dashboard(workspace, accounts=["config/dry.yaml"])).accounts[0]

    assert account.label == "DRY RUN"
    assert account.kill_switch_file.name == "KILLSWITCH_DRY_RUN"


def test_shipped_settings_are_valid_and_live_start_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(_REPOSITORY)
    monkeypatch.setenv("DATA_DIR", "./data")

    settings = load_settings(_REPOSITORY / "config" / "dashboard.yaml")

    assert settings.port == 8420
    assert [a.mode for a in settings.accounts] == ["paper"]
    assert settings.allow_live_start is False


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"accounts": []}, "accounts"),
        ({"port": 80}, "port"),
        ({"port": 70000}, "port"),
        ({"time_zone": "Mars/Olympus"}, "unknown time zone"),
        ({"host": "0.0.0.0"}, "host"),  # noqa: S104
    ],
)
def test_wrong_dashboard_settings_name_the_file(workspace: Path, changes: dict[str, object], message: str) -> None:
    with pytest.raises(ConfigurationError, match=message) as raised:
        load_settings(_dashboard(workspace, **changes))

    assert "d.yaml" in str(raised.value)


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("ibkr: [unclosed", "not valid YAML"),
        ("ibkr: {trading_mode: imaginary}", "ibkr.trading_mode"),
        ("ibkr: {host: '${ATLAS_TEST_UNSET}'}", "ATLAS_TEST_UNSET"),
        ("- a list", "not valid"),
    ],
)
def test_wrong_account_config_names_the_file(workspace: Path, content: str, message: str) -> None:
    (workspace / "config" / "bad.yaml").write_text(content, encoding="utf-8")

    with pytest.raises(ConfigurationError, match=message) as raised:
        load_settings(_dashboard(workspace, accounts=["config/bad.yaml"]))

    assert "bad.yaml" in str(raised.value)


def test_values_of_a_wrong_config_are_not_repeated(workspace: Path) -> None:
    write_yaml(workspace / "config" / "bad.yaml", {"logging": {"retention_days": "a-secret-token"}})

    with pytest.raises(ConfigurationError) as raised:
        load_settings(_dashboard(workspace, accounts=["config/bad.yaml"]))

    assert "a-secret-token" not in str(raised.value)


def test_the_portfolio_file_counts_as_part_of_the_config(workspace: Path) -> None:
    portfolio = workspace / "config" / "portfolio.yaml"
    portfolio.write_text("strategies: {ant: {weight: 0.2}}\nrisk: {daily_loss_limit: 77}\n", encoding="utf-8")
    write_yaml(
        workspace / "config" / "config.yaml", account_config("paper", 8421, portfolio_file="./config/portfolio.yaml")
    )
    settings = load_settings(_dashboard(workspace))
    assert settings.accounts[0].portfolio_file == portfolio
    assert settings.research.capital.strategy_weights == {"ant": 0.2}
    assert settings.research.risk.daily_loss_limit == 77

    write_yaml(
        workspace / "config" / "second.yaml", account_config("live", 8422, portfolio_file="config/portfolio.yaml")
    )
    with pytest.raises(ConfigurationError, match="same portfolio file"):
        load_settings(_dashboard(workspace, accounts=["config/config.yaml", "config/second.yaml"]))

    portfolio.write_text("strategies: {ant: {weight: 2}}\n", encoding="utf-8")
    with pytest.raises(ConfigurationError, match=r"portfolio\.yaml is not valid\. strategies\.ant\.weight"):
        load_settings(_dashboard(workspace))


@pytest.mark.parametrize("missing", ["config/nothing.yaml", "config"])
def test_missing_config_file(workspace: Path, missing: str) -> None:
    with pytest.raises(ConfigurationError, match="Cannot read"):
        load_settings(_dashboard(workspace, accounts=[missing]))
    with pytest.raises(ConfigurationError, match="Cannot read"):
        load_settings(workspace / missing)


def test_missing_research_config(workspace: Path) -> None:
    with pytest.raises(ConfigurationError, match="nothing.yaml"):
        load_settings(_dashboard(workspace, research_config="nothing.yaml"))


@pytest.mark.parametrize(
    ("second", "message"),
    [
        (account_config("paper", 8422, live_state_db="./data/b.sqlite", audit_db="./data/c.sqlite"), "trading mode"),
        (account_config("live", 8422, live_state_db="./data/live_state.sqlite"), "same database"),
        (account_config("live", 8422, audit_db="./data/audit.sqlite"), "same database"),
        (account_config("live", 8422, audit_db="./data/live_state.sqlite"), "same database"),
        (account_config("live", 8421), "same API port"),
        (account_config("live", 8422, audit_db="./data/live/live_state.sqlite"), "one file"),
    ],
)
def test_accounts_that_share_something_are_refused(workspace: Path, second: dict[str, object], message: str) -> None:
    write_yaml(workspace / "config" / "second.yaml", second)
    path = _dashboard(workspace, accounts=["config/config.yaml", "config/second.yaml"])

    with pytest.raises(ConfigurationError, match=message) as raised:
        load_settings(path)

    assert "second.yaml" in str(raised.value)
