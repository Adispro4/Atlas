"""The portfolio file: what it may contain, and how it becomes part of the configuration."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
import yaml

from src.core.config import RiskConfig, SystemConfig, load_and_validate_config
from src.core.errors import ConfigurationError
from src.core.portfolio import LIMITS, DriftRule, Portfolio, PortfolioEntry, read_portfolio, with_portfolio


if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def file(tmp_path: Path) -> Path:
    return tmp_path / "portfolio.yaml"


def _config(file: Path, **sections: Any) -> dict[str, Any]:
    return {"storage": {"portfolio_file": str(file)}, **sections}


def test_its_values_reach_the_settings_that_atlas_reads(file: Path) -> None:
    file.write_text(
        "strategies:\n  zebra: {weight: 0.1}\n  ant: {weight: 0.25}\nrisk: {daily_loss_limit: 2000}\n", encoding="utf-8"
    )
    raw = _config(file, risk={"base_currency": "USD"}, execution={"weekly_rebalance_day": 2}, capital=None)

    config = SystemConfig.model_validate(with_portfolio(raw))

    assert config.execution.strategies == ["zebra", "ant"], "the order of the file counts, not the alphabet"
    assert config.capital.strategy_weights == {"zebra": 0.1, "ant": 0.25}
    assert config.risk.daily_loss_limit == 2000
    assert (config.risk.base_currency, config.execution.weekly_rebalance_day) == ("USD", 2)
    assert "daily_loss_limit" not in config.risk.amounts_left_out
    assert raw["risk"] == {"base_currency": "USD"}, "what was passed in stays as it was"


def test_without_a_file_the_config_stays_as_it_is() -> None:
    raw = {"risk": {"daily_loss_limit": 5}, "storage": {"log_dir": "./logs"}}
    assert with_portfolio(raw) is raw
    assert with_portfolio({}) == {}


@pytest.mark.parametrize("text", ["", "# nothing yet\n", "strategies:\nrisk:\n", "strategies: {}\n"])
def test_a_file_without_entries_trades_nothing(file: Path, text: str) -> None:
    file.write_text(text, encoding="utf-8")
    config = SystemConfig.model_validate(with_portfolio(_config(file)))
    assert config.execution.strategies == []
    assert config.capital.strategy_weights == {}


@pytest.mark.parametrize(
    ("sections", "named"),
    [
        ({"risk": {"daily_loss_limit": 2000}}, "risk.daily_loss_limit"),
        ({"risk": {"daily_loss_limit": None}}, "risk.daily_loss_limit"),
        ({"execution": {"strategies": []}}, "execution.strategies"),
        ({"capital": {"strategy_weights": {"ant": 0.1}}}, "capital.strategy_weights"),
    ],
)
def test_a_setting_in_both_files_is_refused(file: Path, sections: dict[str, Any], named: str) -> None:
    file.write_text("risk: {daily_loss_limit: 2000}\n", encoding="utf-8")
    with pytest.raises(ConfigurationError, match="also stands in the config file") as refused:
        with_portfolio(_config(file, **sections))
    assert named in str(refused.value)
    assert str(file) in str(refused.value)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("strategies: {ant: {weight: 0.1, parameters: {length: 5}}}", "strategies.ant.parameters"),
        ("strategies: {ant: {}}", "strategies.ant.weight"),
        ("strategies: {ant: {weight: 0}}", "strategies.ant.weight"),
        ("strategies: {ant: {weight: 1.01}}", "strategies.ant.weight"),
        ("strategies: {ant: {weight: .nan}}", "strategies.ant.weight"),
        ("strategies: {ant: {weight: true}}", "strategies.ant.weight"),
        ("strategies: {ant: {weight: '0.1'}}", "strategies.ant.weight"),
        ("strategies: {ant: }", "strategies.ant"),
        ("strategies: [ant]", "strategies"),
        ("strategies: {Ant-1: {weight: 0.1}}", "Ant-1"),
        ("strategies: {1: {weight: 0.1}}", "strategies"),
        ("strategies:\n  ant: {weight: 0.1}\n  bee: {weight: 0.1}\n  ant: {weight: 0.2}", "ant stands there twice"),
        ("strategies: {}\nstrategies: {ant: {weight: 0.1}}", "strategies stands there twice"),
        ("strategies: {ant: {weight: 0.1, weight: 0.2}}", "weight stands there twice"),
        ("risk: {base_currency: USD}", "base_currency cannot be set here"),
        ("risk: {portfolio: {max_position_weight: 0.1}}", "portfolio cannot be set here"),
        ("risk: 5", "risk"),
        ("execution: {strategies: [ant]}", "execution"),
        ("just words", "file"),
        ("strategies: {ant", "not valid YAML"),
        ("strategies: !!python/object/apply:os.getcwd []", "not valid YAML"),
    ],
)
def test_a_wrong_file_is_refused_with_its_name_and_the_fault(file: Path, text: str, message: str) -> None:
    file.write_text(text, encoding="utf-8")
    with pytest.raises(ConfigurationError) as refused:
        read_portfolio(file)
    assert message in str(refused.value)
    assert str(file) in str(refused.value)


def test_a_missing_file_is_refused(file: Path) -> None:
    with pytest.raises(ConfigurationError, match="cannot read the portfolio file"):
        with_portfolio(_config(file))


def test_every_limit_is_a_setting_of_risk() -> None:
    assert set(LIMITS) <= RiskConfig.model_fields.keys()


@pytest.mark.parametrize("weights", [[0.7, 0.2, 0.1], [0.1] * 10, [0.55, 0.3, 0.15]])
def test_weights_that_add_up_to_exactly_one_are_allowed(file: Path, weights: list[float]) -> None:
    lines = "".join(f"  s{number}: {{weight: {weight}}}\n" for number, weight in enumerate(weights))
    file.write_text(f"strategies:\n{lines}", encoding="utf-8")
    assert len(SystemConfig.model_validate(with_portfolio(_config(file))).execution.strategies) == len(weights)


@pytest.mark.parametrize(
    ("portfolio", "fault"),
    [
        ("strategies: {a: {weight: 0.6}, b: {weight: 0.5}}", "exceeds 1.0"),
        ("risk: {daily_loss_limit: -1}", "daily_loss_limit"),
        ("strategies: {a: {weight: 0.6}, a: {weight: 0.5}}", "twice"),
    ],
)
def test_the_loader_of_live_and_research_ends_the_process(
    tmp_path: Path, file: Path, caplog: pytest.LogCaptureFixture, portfolio: str, fault: str
) -> None:
    file.write_text(portfolio, encoding="utf-8")
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(_config(file)), encoding="utf-8")
    with pytest.raises(SystemExit):
        load_and_validate_config(path)
    assert fault in caplog.text


def test_the_path_counts_from_the_working_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "portfolio.yaml").write_text("strategies: {ant: {weight: 0.1}}", encoding="utf-8")
    path = tmp_path / "config" / "config.yaml"
    path.write_text(yaml.safe_dump({"storage": {"portfolio_file": "./config/portfolio.yaml"}}), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert load_and_validate_config(path).execution.strategies == ["ant"]


def test_a_portfolio_given_in_memory_counts_instead_of_the_file(file: Path) -> None:
    file.write_text("strategies:\n  old: {weight: 0.1}\n", encoding="utf-8")
    meant = Portfolio(strategies={"new": PortfolioEntry(weight=0.5)}, risk={"daily_loss_limit": 7})

    config = with_portfolio(_config(file), meant)
    assert (config["execution"]["strategies"], config["risk"]) == (["new"], {"daily_loss_limit": 7})

    file.write_text("strategies: [", encoding="utf-8")
    assert with_portfolio(_config(file), meant)["execution"]["strategies"] == ["new"], "the file is not read"
    with pytest.raises(ConfigurationError, match="also stands in the config file"):
        with_portfolio(_config(file, risk={"daily_loss_limit": 9}), meant)
    assert with_portfolio({"storage": {}}, meant) == {"storage": {}}, "without a file in the config nothing is added"


# ── What follows for a strategy that differs from its backtest (R103) ────


def test_the_drift_rule_of_each_entry_reaches_the_drift_settings(file: Path) -> None:
    file.write_text(
        "strategies:\n  ant: {weight: 0.1}\n  bee: {weight: 0.1, drift_action: automatic, pause_at_fall_pct: 12}\n",
        encoding="utf-8",
    )
    config = SystemConfig.model_validate(with_portfolio(_config(file)))

    assert config.drift.rule("ant") == DriftRule(drift_action="alert", pause_at_fall_pct=None)
    assert config.drift.rule("bee") == DriftRule(drift_action="automatic", pause_at_fall_pct=12)
    assert config.drift.rule("unknown") == DriftRule()


@pytest.mark.parametrize(
    "rule",
    [
        {"drift_action": "pause"},
        {"pause_at_fall_pct": 12},
        {"drift_action": "alert", "pause_at_fall_pct": 12},
        {"drift_action": "automatic", "pause_at_fall_pct": 0},
        {"drift_action": "automatic", "pause_at_fall_pct": 100},
        {"drift_action": "automatic", "pause_at_fall_pct": float("nan")},
        {"drift_action": "automatic", "pause_at": 12},
    ],
)
def test_a_wrong_drift_rule_is_refused(file: Path, rule: dict[str, Any]) -> None:
    file.write_text(yaml.safe_dump({"strategies": {"ant": {"weight": 0.1, **rule}}}), encoding="utf-8")
    with pytest.raises(ConfigurationError):
        read_portfolio(file)


def test_drift_rules_in_both_files_are_refused(file: Path) -> None:
    file.write_text("strategies: {ant: {weight: 0.1}}\n", encoding="utf-8")
    with pytest.raises(ConfigurationError, match=r"drift\.strategies"):
        with_portfolio(_config(file, drift={"strategies": {"ant": {"drift_action": "automatic"}}}))
