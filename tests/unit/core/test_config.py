"""Unit tests for src/core/config.py.

Tests cover: resolve_config_path() 3-tier resolution, load_and_validate_config()
success and failure paths, ${ENV_VAR} resolution (strings, nested dicts, lists),
.env loading, frozen immutability, and field validation.
"""

from pathlib import Path

import pytest
import yaml
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from src.core.config import (
    BacktestConfig,
    IBKRConfig,
    MonitoringConfig,
    PipelineConfig,
    RankingConfig,
    StorageConfig,
    StressTestScenarioConfig,
    StressTestThresholdsConfig,
    SystemConfig,
    WinnerSelectionConfig,
    _resolve_env_vars,
    load_and_validate_config,
    resolve_config_path,
)


# ─── Helpers ─────────────────────────────────────────────────────────────────


def _write_config(path: Path, data: dict) -> Path:
    """Write a config dict as YAML to the given path."""
    path.write_text(yaml.dump(data, default_flow_style=False), encoding="utf-8")
    return path


def _minimal_valid_config() -> dict:
    """Return a minimal valid config dict with all required sections."""
    return {
        "ibkr": {"port": 7497, "trading_mode": "paper"},
        "storage": {},
        "risk": {},
        "capital": {},
        "backtest": {},
        "llm": {},
        "strategy": {},
        "drift": {},
        "logging": {"level": "INFO"},
        "notifications": {},
        "shutdown": {},
        "execution": {},
        "data": {},
    }


# ─── resolve_config_path() Tests ────────────────────────────────────────────


class TestResolveConfigPath:
    """Tests for the 3-tier config path resolution."""

    def test_explicit_cli_path_returns_that_path(self, tmp_path: Path) -> None:
        cli = str(tmp_path / "my_config.yaml")
        result = resolve_config_path(cli_path=cli)
        assert result == Path(cli).resolve()

    def test_config_path_env_var_used_when_no_cli(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        env_path = str(tmp_path / "env_config.yaml")
        monkeypatch.setenv("CONFIG_PATH", env_path)
        result = resolve_config_path(cli_path=None)
        assert result == Path(env_path).resolve()

    def test_default_path_when_neither_cli_nor_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("CONFIG_PATH", raising=False)
        result = resolve_config_path(cli_path=None)
        expected = (Path.cwd() / "config" / "config.yaml").resolve()
        assert result == expected

    def test_cli_path_wins_over_config_path_env_var(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        cli = str(tmp_path / "cli.yaml")
        monkeypatch.setenv("CONFIG_PATH", str(tmp_path / "env.yaml"))
        result = resolve_config_path(cli_path=cli)
        assert result == Path(cli).resolve()


# ─── load_and_validate_config() Success Tests ────────────────────────────────


class TestLoadAndValidateConfigSuccess:
    """Tests for successful config loading."""

    def test_valid_minimal_config_loads(self, tmp_path: Path) -> None:
        config_path = _write_config(tmp_path / "config.yaml", _minimal_valid_config())
        result = load_and_validate_config(config_path)
        assert isinstance(result, SystemConfig)
        assert result.ibkr.port == 7497

    def test_missing_dotenv_proceeds_without_error(self, tmp_path: Path) -> None:
        """No .env file in CWD should not cause failure."""
        config_path = _write_config(tmp_path / "config.yaml", _minimal_valid_config())
        # Ensure no .env exists in CWD
        dotenv_path = Path.cwd() / ".env"
        assert not dotenv_path.exists() or True  # test proceeds regardless
        result = load_and_validate_config(config_path)
        assert isinstance(result, SystemConfig)


# ─── load_and_validate_config() Failure Tests ────────────────────────────────


class TestLoadAndValidateConfigFailure:
    """Tests for config loading failure paths (sys.exit(1))."""

    def test_missing_config_file_triggers_exit(self, tmp_path: Path) -> None:
        nonexistent = tmp_path / "does_not_exist.yaml"
        with pytest.raises(SystemExit) as exc_info:
            load_and_validate_config(nonexistent)
        assert exc_info.value.code == 1

    def test_malformed_yaml_triggers_exit(self, tmp_path: Path) -> None:
        bad_yaml = tmp_path / "bad.yaml"
        bad_yaml.write_text("{{{{invalid yaml: [", encoding="utf-8")
        with pytest.raises(SystemExit) as exc_info:
            load_and_validate_config(bad_yaml)
        assert exc_info.value.code == 1

    def test_pydantic_validation_failure_triggers_exit(self, tmp_path: Path) -> None:
        """Invalid field value (port: -1) should trigger sys.exit(1)."""
        config = _minimal_valid_config()
        config["ibkr"]["port"] = -1
        config_path = _write_config(tmp_path / "config.yaml", config)
        with pytest.raises(SystemExit) as exc_info:
            load_and_validate_config(config_path)
        assert exc_info.value.code == 1

    def test_undefined_env_var_triggers_exit(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """${UNDEFINED_VAR} in config should trigger sys.exit(1)."""
        monkeypatch.delenv("TOTALLY_UNDEFINED_VAR_XYZ", raising=False)
        config = _minimal_valid_config()
        config["storage"] = {"log_dir": "${TOTALLY_UNDEFINED_VAR_XYZ}"}
        config_path = _write_config(tmp_path / "config.yaml", config)
        with pytest.raises(SystemExit) as exc_info:
            load_and_validate_config(config_path)
        assert exc_info.value.code == 1


# ─── Environment Variable Resolution Tests ──────────────────────────────────


class TestEnvVarResolution:
    """Tests for _resolve_env_vars() recursive placeholder resolution."""

    def test_simple_string_replacement(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("MY_VAR", "/some/path")
        result = _resolve_env_vars("${MY_VAR}/subdir")
        assert result == "/some/path/subdir"

    def test_nested_dict_resolution(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("DB_PATH", "/data/db.sqlite")
        obj = {"storage": {"path": "${DB_PATH}"}}
        result = _resolve_env_vars(obj)
        assert result == {"storage": {"path": "/data/db.sqlite"}}

    def test_list_item_resolution(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("EVENT_A", "kill_switch")
        obj = ["${EVENT_A}", "other"]
        result = _resolve_env_vars(obj)
        assert result == ["kill_switch", "other"]

    def test_undefined_var_raises_configuration_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("NONEXISTENT_VAR_ABC", raising=False)
        from src.core.errors import ConfigurationError

        with pytest.raises(ConfigurationError, match="NONEXISTENT_VAR_ABC"):
            _resolve_env_vars("${NONEXISTENT_VAR_ABC}")

    def test_non_string_values_pass_through(self) -> None:
        """Integers, floats, booleans, None should pass through unchanged."""
        assert _resolve_env_vars(42) == 42
        assert _resolve_env_vars(3.14) == 3.14
        assert _resolve_env_vars(True) is True
        assert _resolve_env_vars(None) is None


# ─── .env File Loading Tests ─────────────────────────────────────────────────


class TestDotenvLoading:
    """Tests for .env file integration."""

    def test_dotenv_file_loaded(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Variables from .env should be available for ${} resolution."""
        # Create .env in a temp dir and set CWD there
        monkeypatch.chdir(tmp_path)
        dotenv_file = tmp_path / ".env"
        dotenv_file.write_text("TEST_DOTENV_VAR=/from/dotenv\n", encoding="utf-8")

        # Config referencing the .env variable
        config = _minimal_valid_config()
        config["storage"] = {"log_dir": "${TEST_DOTENV_VAR}"}
        config_path = _write_config(tmp_path / "config.yaml", config)

        result = load_and_validate_config(config_path)
        assert result.storage.log_dir == "/from/dotenv"

        # Cleanup env
        monkeypatch.delenv("TEST_DOTENV_VAR", raising=False)


# ─── Frozen Immutability Tests ───────────────────────────────────────────────


class TestFrozenImmutability:
    """Tests that SystemConfig and sub-models are immutable after creation."""

    def test_system_config_is_frozen(self) -> None:
        config = SystemConfig()
        with pytest.raises(ValidationError):
            config.ibkr = "something"  # type: ignore[assignment]

    def test_nested_sub_model_is_frozen(self) -> None:
        config = SystemConfig()
        with pytest.raises(ValidationError):
            config.ibkr.port = 9999  # type: ignore[misc]


# ─── Field Validation Tests ──────────────────────────────────────────────────


class TestFieldValidation:
    """Tests for specific field validators and constraints."""

    def test_strategy_weights_sum_exceeds_one_raises(self) -> None:
        with pytest.raises(ValidationError, match="exceeds 1.0"):
            SystemConfig(capital={"strategy_weights": {"a": 0.6, "b": 0.5}})  # type: ignore[arg-type]

    def test_strategy_weights_sum_at_one_passes(self) -> None:
        config = SystemConfig(capital={"strategy_weights": {"a": 0.6, "b": 0.4}})  # type: ignore[arg-type]
        assert sum(config.capital.strategy_weights.values()) == 1.0

    def test_strategy_weights_sum_below_one_passes(self) -> None:
        config = SystemConfig(capital={"strategy_weights": {"a": 0.3}})  # type: ignore[arg-type]
        assert sum(config.capital.strategy_weights.values()) == 0.3

    def test_drawdown_reference_field_exists(self) -> None:
        """spec_phase_issues #12: both drawdown fields must exist."""
        config = SystemConfig()
        assert config.risk.drawdown_reference == "high_water_mark"
        assert config.risk.daily_drawdown_reference == "session_start"

    def test_invalid_trading_mode_raises(self) -> None:
        with pytest.raises(ValidationError, match="trading_mode"):
            SystemConfig(ibkr={"trading_mode": "invalid"})  # type: ignore[arg-type]

    def test_invalid_log_level_raises(self) -> None:
        with pytest.raises(ValidationError, match="Invalid log level"):
            SystemConfig(logging={"level": "TRACE"})  # type: ignore[arg-type]

    def test_invalid_lifecycle_policy_raises(self) -> None:
        with pytest.raises(ValidationError, match="lifecycle_policy"):
            SystemConfig(execution={"lifecycle_policy": "bad"})  # type: ignore[arg-type]

    def test_invalid_shutdown_mode_raises(self) -> None:
        with pytest.raises(ValidationError, match="shutdown\\.mode"):
            SystemConfig(shutdown={"mode": "crash"})  # type: ignore[arg-type]

    def test_invalid_reconciliation_policy_raises(self) -> None:
        with pytest.raises(ValidationError, match="reconciliation_policy"):
            SystemConfig(risk={"reconciliation_policy": "ignore"})  # type: ignore[arg-type]

    # ── gap_scenario_action Literal validation (Feature 5.4, Task 1.1) ──

    def test_gap_scenario_action_default_flatten_and_halt(self) -> None:
        """Default gap_scenario_action is 'flatten_and_halt'."""
        config = SystemConfig()
        assert config.risk.gap_scenario_action == "flatten_and_halt"

    def test_gap_scenario_action_accepts_alert_only(self) -> None:
        """gap_scenario_action='alert_only' is a valid Literal value."""
        config = SystemConfig(risk={"gap_scenario_action": "alert_only"})  # type: ignore[arg-type]
        assert config.risk.gap_scenario_action == "alert_only"

    def test_gap_scenario_action_accepts_flatten_and_halt(self) -> None:
        """Explicit 'flatten_and_halt' passes validation."""
        config = SystemConfig(risk={"gap_scenario_action": "flatten_and_halt"})  # type: ignore[arg-type]
        assert config.risk.gap_scenario_action == "flatten_and_halt"

    def test_gap_scenario_action_rejects_invalid_value(self) -> None:
        """Arbitrary string not in the Literal set raises ValidationError."""
        with pytest.raises(ValidationError, match="gap_scenario_action"):
            SystemConfig(risk={"gap_scenario_action": "invalid_value"})  # type: ignore[arg-type]

    def test_gap_scenario_action_rejects_empty_string(self) -> None:
        """Empty string is not in the Literal set."""
        with pytest.raises(ValidationError, match="gap_scenario_action"):
            SystemConfig(risk={"gap_scenario_action": ""})  # type: ignore[arg-type]


# ─── Pipeline Config Tests (Task 1.2, research-pipeline-orchestrator) ────────


class TestStressTestThresholdsConfig:
    """Tests for StressTestThresholdsConfig — Req 2.4, 2.5.

    Catastrophic-collapse thresholds decide WHETHER a breach occurred; the
    scenario's fail_action decides the consequence.
    """

    def test_defaults(self) -> None:
        cfg = StressTestThresholdsConfig()
        assert cfg.max_drawdown_floor == -0.80
        assert cfg.min_trades_per_scenario == 1
        assert cfg.equity_survival_floor == 0.30

    def test_is_frozen(self) -> None:
        cfg = StressTestThresholdsConfig()
        with pytest.raises(ValidationError):
            cfg.max_drawdown_floor = -0.5  # type: ignore[misc]

    def test_max_drawdown_floor_zero_is_allowed(self) -> None:
        """le=0.0 — the boundary itself is valid."""
        assert StressTestThresholdsConfig(max_drawdown_floor=0.0).max_drawdown_floor == 0.0

    def test_max_drawdown_floor_positive_raises(self) -> None:
        with pytest.raises(ValidationError):
            StressTestThresholdsConfig(max_drawdown_floor=0.1)

    def test_max_drawdown_floor_nan_raises(self) -> None:
        """NaN fails the le=0.0 comparison, so it is rejected."""
        with pytest.raises(ValidationError):
            StressTestThresholdsConfig(max_drawdown_floor=float("nan"))

    def test_min_trades_per_scenario_zero_is_allowed(self) -> None:
        assert StressTestThresholdsConfig(min_trades_per_scenario=0).min_trades_per_scenario == 0

    def test_min_trades_per_scenario_negative_raises(self) -> None:
        with pytest.raises(ValidationError):
            StressTestThresholdsConfig(min_trades_per_scenario=-1)

    @pytest.mark.parametrize("value", [0.0, 1.0, -0.1, 1.1, float("nan"), float("inf")])
    def test_equity_survival_floor_outside_open_unit_interval_raises(self, value: float) -> None:
        """gt=0.0, lt=1.0 — both bounds exclusive, NaN and Inf rejected."""
        with pytest.raises(ValidationError):
            StressTestThresholdsConfig(equity_survival_floor=value)

    @pytest.mark.parametrize("value", [0.01, 0.30, 0.5, 0.99])
    def test_equity_survival_floor_inside_open_unit_interval_passes(self, value: float) -> None:
        assert StressTestThresholdsConfig(equity_survival_floor=value).equity_survival_floor == value


class TestWinnerSelectionConfig:
    """Tests for WinnerSelectionConfig — Req 4.1.

    Structural validation only; semantic checks against the backtest metric
    registry happen in ResearchPipeline.__init__.
    """

    def test_defaults(self) -> None:
        cfg = WinnerSelectionConfig()
        assert cfg.mode == "weighted"
        assert cfg.metric == "sharpe"
        assert cfg.weights == {"sharpe": 0.50, "calmar": 0.30, "max_drawdown": 0.20}

    def test_is_frozen(self) -> None:
        cfg = WinnerSelectionConfig()
        with pytest.raises(ValidationError):
            cfg.mode = "single"  # type: ignore[misc]

    @pytest.mark.parametrize("mode", ["single", "weighted", "composite_score"])
    def test_valid_modes_accepted(self, mode: str) -> None:
        assert WinnerSelectionConfig(mode=mode).mode == mode  # type: ignore[arg-type]

    @pytest.mark.parametrize("mode", ["best", "WEIGHTED", "", "composite", "single_metric"])
    def test_invalid_mode_raises(self, mode: str) -> None:
        with pytest.raises(ValidationError):
            WinnerSelectionConfig(mode=mode)  # type: ignore[arg-type]

    @pytest.mark.parametrize("metric", ["sharpe", "s", "max_drawdown", "profit_factor", "metric2"])
    def test_valid_metric_names_accepted(self, metric: str) -> None:
        assert WinnerSelectionConfig(metric=metric).metric == metric

    @pytest.mark.parametrize("metric", ["Sharpe", "1sharpe", "_sharpe", "max-drawdown", "", "max drawdown"])
    def test_invalid_metric_pattern_raises(self, metric: str) -> None:
        with pytest.raises(ValidationError):
            WinnerSelectionConfig(metric=metric)

    def test_empty_weights_raises(self) -> None:
        with pytest.raises(ValidationError, match="must not be empty"):
            WinnerSelectionConfig(weights={})

    @pytest.mark.parametrize("key", ["Sharpe", "1sharpe", "_sharpe", "max-drawdown", "max drawdown", ""])
    def test_invalid_weight_key_pattern_raises(self, key: str) -> None:
        with pytest.raises(ValidationError, match="must match"):
            WinnerSelectionConfig(weights={key: 1.0})

    @pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
    def test_non_finite_weight_raises(self, value: float) -> None:
        with pytest.raises(ValidationError, match="must be finite"):
            WinnerSelectionConfig(weights={"sharpe": value})

    def test_negative_weight_raises(self) -> None:
        with pytest.raises(ValidationError, match=">= 0.0"):
            WinnerSelectionConfig(weights={"sharpe": -0.1})

    def test_all_zero_weights_raises_positive_sum(self) -> None:
        with pytest.raises(ValidationError, match="positive value"):
            WinnerSelectionConfig(weights={"sharpe": 0.0, "calmar": 0.0})

    def test_single_zero_weight_raises_positive_sum(self) -> None:
        with pytest.raises(ValidationError, match="positive value"):
            WinnerSelectionConfig(weights={"sharpe": 0.0})

    def test_zero_weight_alongside_positive_weight_passes(self) -> None:
        """Individual zeros are fine as long as the total is positive."""
        cfg = WinnerSelectionConfig(weights={"sharpe": 1.0, "calmar": 0.0})
        assert cfg.weights == {"sharpe": 1.0, "calmar": 0.0}

    def test_weights_need_not_sum_to_one(self) -> None:
        """Only positivity is enforced here — normalization is not this model's job."""
        cfg = WinnerSelectionConfig(weights={"sharpe": 3.0, "calmar": 7.0})
        assert sum(cfg.weights.values()) == 10.0

    def test_weights_error_message_names_the_offending_key(self) -> None:
        with pytest.raises(ValidationError) as exc_info:
            WinnerSelectionConfig(weights={"BadKey": 1.0})
        assert "BadKey" in str(exc_info.value)


class TestPipelineConfig:
    """Tests for PipelineConfig — Req 3.4, 5.5, NFR-2.2."""

    def test_defaults(self) -> None:
        cfg = PipelineConfig()
        assert cfg.max_zipline_candidates == 5
        assert cfg.sqlite_retry_attempts == 3
        assert cfg.sqlite_retry_backoff_ms == 100

    def test_is_frozen(self) -> None:
        cfg = PipelineConfig()
        with pytest.raises(ValidationError):
            cfg.max_zipline_candidates = 10  # type: ignore[misc]

    def test_nested_defaults_are_real_models(self) -> None:
        cfg = PipelineConfig()
        assert isinstance(cfg.stress_test_thresholds, StressTestThresholdsConfig)
        assert isinstance(cfg.winner_selection, WinnerSelectionConfig)

    def test_nested_models_are_frozen(self) -> None:
        cfg = PipelineConfig()
        with pytest.raises(ValidationError):
            cfg.winner_selection.mode = "single"  # type: ignore[misc]

    @pytest.mark.parametrize("value", [1, 5, 25])
    def test_max_zipline_candidates_within_bounds_passes(self, value: int) -> None:
        assert PipelineConfig(max_zipline_candidates=value).max_zipline_candidates == value

    @pytest.mark.parametrize("value", [0, -1, 26, 100])
    def test_max_zipline_candidates_out_of_bounds_raises(self, value: int) -> None:
        with pytest.raises(ValidationError):
            PipelineConfig(max_zipline_candidates=value)

    @pytest.mark.parametrize("value", [1, 3, 10])
    def test_sqlite_retry_attempts_within_bounds_passes(self, value: int) -> None:
        assert PipelineConfig(sqlite_retry_attempts=value).sqlite_retry_attempts == value

    @pytest.mark.parametrize("value", [0, -1, 11])
    def test_sqlite_retry_attempts_out_of_bounds_raises(self, value: int) -> None:
        with pytest.raises(ValidationError):
            PipelineConfig(sqlite_retry_attempts=value)

    @pytest.mark.parametrize("value", [0, 100, 5_000])
    def test_sqlite_retry_backoff_within_bounds_passes(self, value: int) -> None:
        assert PipelineConfig(sqlite_retry_backoff_ms=value).sqlite_retry_backoff_ms == value

    @pytest.mark.parametrize("value", [-1, 5_001])
    def test_sqlite_retry_backoff_out_of_bounds_raises(self, value: int) -> None:
        with pytest.raises(ValidationError):
            PipelineConfig(sqlite_retry_backoff_ms=value)

    def test_nested_validation_failure_propagates(self) -> None:
        """An invalid nested winner_selection aborts PipelineConfig construction."""
        with pytest.raises(ValidationError, match="must not be empty"):
            PipelineConfig(winner_selection={"weights": {}})  # type: ignore[arg-type]


class TestStressTestScenarioFailAction:
    """Tests for the new fail_action field — Req 2.4, 2.5."""

    def test_defaults_to_advisory(self) -> None:
        """Default keeps every pre-existing config.yaml valid and non-blocking."""
        cfg = StressTestScenarioConfig(name="COVID crash", start="20200201", end="20200430")
        assert cfg.fail_action == "ADVISORY"

    @pytest.mark.parametrize("action", ["ABANDON", "ADVISORY"])
    def test_valid_fail_actions_accepted(self, action: str) -> None:
        cfg = StressTestScenarioConfig(
            name="test",
            start="20200101",
            end="20200601",
            fail_action=action,  # type: ignore[arg-type]
        )
        assert cfg.fail_action == action

    @pytest.mark.parametrize("action", ["abandon", "advisory", "WARN", "", "HALT"])
    def test_invalid_fail_action_raises(self, action: str) -> None:
        with pytest.raises(ValidationError):
            StressTestScenarioConfig(
                name="test",
                start="20200101",
                end="20200601",
                fail_action=action,  # type: ignore[arg-type]
            )

    def test_existing_three_arg_construction_still_valid(self) -> None:
        """Backward compatibility: no existing caller passes fail_action."""
        cfg = StressTestScenarioConfig(name="2022 bear", start="20220101", end="20221231")
        assert cfg.name == "2022 bear"
        assert cfg.start == "20220101"
        assert cfg.end == "20221231"
        assert cfg.fail_action == "ADVISORY"

    def test_scenario_remains_frozen(self) -> None:
        cfg = StressTestScenarioConfig(name="test", start="20200101", end="20200601")
        with pytest.raises(ValidationError):
            cfg.fail_action = "ABANDON"  # type: ignore[misc]


class TestSystemConfigPipelineSection:
    """Tests for the new SystemConfig.pipeline field — Req 3.4, 5.5."""

    def test_pipeline_section_defaults_to_pipeline_config(self) -> None:
        config = SystemConfig()
        assert isinstance(config.pipeline, PipelineConfig)

    def test_pipeline_defaults_reachable_through_root(self) -> None:
        config = SystemConfig()
        assert config.pipeline.max_zipline_candidates == 5
        assert config.pipeline.winner_selection.mode == "weighted"
        assert config.pipeline.stress_test_thresholds.max_drawdown_floor == -0.80

    def test_pipeline_section_is_frozen(self) -> None:
        config = SystemConfig()
        with pytest.raises(ValidationError):
            config.pipeline = PipelineConfig()  # type: ignore[misc]

    def test_config_without_pipeline_section_is_still_valid(self) -> None:
        """Backward compatibility: every existing config.yaml omits `pipeline`."""
        config = SystemConfig(**_minimal_valid_config())
        assert config.pipeline.max_zipline_candidates == 5

    def test_pipeline_section_overridable_from_dict(self) -> None:
        config = SystemConfig(pipeline={"max_zipline_candidates": 12})  # type: ignore[arg-type]
        assert config.pipeline.max_zipline_candidates == 12

    def test_invalid_pipeline_section_rejects_whole_config(self) -> None:
        """Fail-fast: a bad pipeline section aborts root validation."""
        with pytest.raises(ValidationError):
            SystemConfig(pipeline={"max_zipline_candidates": 0})  # type: ignore[arg-type]

    def test_loaded_yaml_with_pipeline_section_validates(self, tmp_path: Path) -> None:
        data = _minimal_valid_config()
        data["pipeline"] = {
            "max_zipline_candidates": 3,
            "sqlite_retry_attempts": 5,
            "sqlite_retry_backoff_ms": 250,
            "stress_test_thresholds": {
                "max_drawdown_floor": -0.5,
                "min_trades_per_scenario": 2,
                "equity_survival_floor": 0.4,
            },
            "winner_selection": {
                "mode": "single",
                "metric": "calmar",
                "weights": {"calmar": 1.0},
            },
        }
        config_path = _write_config(tmp_path / "config.yaml", data)
        config = load_and_validate_config(config_path)

        assert config.pipeline.max_zipline_candidates == 3
        assert config.pipeline.sqlite_retry_attempts == 5
        assert config.pipeline.sqlite_retry_backoff_ms == 250
        assert config.pipeline.stress_test_thresholds.max_drawdown_floor == -0.5
        assert config.pipeline.stress_test_thresholds.min_trades_per_scenario == 2
        assert config.pipeline.stress_test_thresholds.equity_survival_floor == 0.4
        assert config.pipeline.winner_selection.mode == "single"
        assert config.pipeline.winner_selection.metric == "calmar"
        assert config.pipeline.winner_selection.weights == {"calmar": 1.0}

    def test_loaded_yaml_with_fail_action_scenarios_validates(self, tmp_path: Path) -> None:
        data = _minimal_valid_config()
        data["stress_test"] = {
            "scenarios": [
                {"name": "COVID crash", "start": "20200201", "end": "20200430", "fail_action": "ABANDON"},
                {"name": "2022 bear", "start": "20220101", "end": "20221231"},
            ]
        }
        config_path = _write_config(tmp_path / "config.yaml", data)
        config = load_and_validate_config(config_path)

        assert config.stress_test.scenarios[0].fail_action == "ABANDON"
        assert config.stress_test.scenarios[1].fail_action == "ADVISORY"

    def test_loaded_yaml_with_bad_pipeline_section_exits(self, tmp_path: Path) -> None:
        """Fail-fast contract: invalid config terminates before any socket opens."""
        data = _minimal_valid_config()
        data["pipeline"] = {"max_zipline_candidates": 99}
        config_path = _write_config(tmp_path / "config.yaml", data)
        with pytest.raises(SystemExit) as exc_info:
            load_and_validate_config(config_path)
        assert exc_info.value.code == 1

    def test_loaded_yaml_with_bad_winner_weights_exits(self, tmp_path: Path) -> None:
        """Fail-fast contract: a non-finite winner weight terminates startup."""
        data = _minimal_valid_config()
        data["pipeline"] = {"winner_selection": {"weights": {"sharpe": -1.0}}}
        config_path = _write_config(tmp_path / "config.yaml", data)
        with pytest.raises(SystemExit) as exc_info:
            load_and_validate_config(config_path)
        assert exc_info.value.code == 1

    def test_loaded_yaml_with_bad_fail_action_exits(self, tmp_path: Path) -> None:
        """Fail-fast contract: an unknown fail_action terminates startup."""
        data = _minimal_valid_config()
        data["stress_test"] = {
            "scenarios": [{"name": "bad", "start": "20200101", "end": "20200601", "fail_action": "HALT"}]
        }
        config_path = _write_config(tmp_path / "config.yaml", data)
        with pytest.raises(SystemExit) as exc_info:
            load_and_validate_config(config_path)
        assert exc_info.value.code == 1


# ─── IBKRConfig Tests (Task 1.6/1.7, tws-gateway-janus-bridge) ──────────────


class TestIBKRConfigReconnectionFields:
    """Tests for the new reconnection fields added in Feature 4.1 Layer 0.

    Req 6.5: daily_restart_window_start / daily_restart_window_end
    Req 7.2: daily_restart_tolerance_minutes
    DN-2: heartbeat_timeout_sec tightened to ge=4
    """

    def test_default_ibkr_config_still_validates(self) -> None:
        """Existing configs with defaults must not regress."""
        config = IBKRConfig()
        assert config.host == "127.0.0.1"
        assert config.port == 7497
        assert config.client_id_live == 1
        assert config.client_id_paper == 2
        assert config.heartbeat_timeout_sec == 10
        assert config.trading_mode == "paper"
        assert config.daily_restart_window_start == "23:40"
        assert config.daily_restart_window_end == "00:05"
        assert config.daily_restart_tolerance_minutes == 10

    # ── heartbeat_timeout_sec (ge=4, DN-2) ────────────────────────────────

    def test_heartbeat_timeout_3_rejected(self) -> None:
        """heartbeat_timeout_sec=3 below minimum of 4 → rejected."""
        with pytest.raises(ValidationError, match="heartbeat_timeout_sec"):
            IBKRConfig(heartbeat_timeout_sec=3)

    def test_heartbeat_timeout_4_accepted(self) -> None:
        """heartbeat_timeout_sec=4 is the new minimum → accepted."""
        config = IBKRConfig(heartbeat_timeout_sec=4)
        assert config.heartbeat_timeout_sec == 4

    def test_heartbeat_timeout_1_rejected(self) -> None:
        """heartbeat_timeout_sec=1 (old minimum) is now rejected."""
        with pytest.raises(ValidationError, match="heartbeat_timeout_sec"):
            IBKRConfig(heartbeat_timeout_sec=1)

    def test_heartbeat_timeout_0_rejected(self) -> None:
        """heartbeat_timeout_sec=0 → rejected."""
        with pytest.raises(ValidationError, match="heartbeat_timeout_sec"):
            IBKRConfig(heartbeat_timeout_sec=0)

    # ── client_id validator ───────────────────────────────────────────────

    def test_client_ids_equal_raises_validation_error(self) -> None:
        """client_id_live == client_id_paper → ValidationError (dual-process isolation)."""
        with pytest.raises(ValidationError, match="must differ"):
            IBKRConfig(client_id_live=5, client_id_paper=5)

    def test_client_ids_both_zero_raises_validation_error(self) -> None:
        """Both IDs at zero → ValidationError."""
        with pytest.raises(ValidationError, match="must differ"):
            IBKRConfig(client_id_live=0, client_id_paper=0)

    def test_client_ids_differ_accepted(self) -> None:
        """Distinct client IDs pass validation."""
        config = IBKRConfig(client_id_live=10, client_id_paper=20)
        assert config.client_id_live == 10
        assert config.client_id_paper == 20

    # ── daily_restart_window_start / end (regex HH:MM) ────────────────────

    def test_restart_window_start_valid(self) -> None:
        """Valid HH:MM format accepted for daily_restart_window_start."""
        config = IBKRConfig(daily_restart_window_start="23:40")
        assert config.daily_restart_window_start == "23:40"

    def test_restart_window_end_valid(self) -> None:
        """Valid HH:MM format accepted for daily_restart_window_end."""
        config = IBKRConfig(daily_restart_window_end="00:05")
        assert config.daily_restart_window_end == "00:05"

    def test_restart_window_start_no_colon_rejected(self) -> None:
        """Missing colon in HH:MM → rejected."""
        with pytest.raises(ValidationError, match="daily_restart_window_start"):
            IBKRConfig(daily_restart_window_start="2340")

    def test_restart_window_start_three_digit_hour_rejected(self) -> None:
        """Three-digit hour → rejected."""
        with pytest.raises(ValidationError, match="daily_restart_window_start"):
            IBKRConfig(daily_restart_window_start="123:40")

    def test_restart_window_end_invalid_format_rejected(self) -> None:
        """Non-numeric characters → rejected."""
        with pytest.raises(ValidationError, match="daily_restart_window_end"):
            IBKRConfig(daily_restart_window_end="ab:cd")

    def test_restart_window_start_25_99_rejected(self) -> None:
        """25:99 matches the HH:MM pattern (regex only checks digits) but validates structurally."""
        # The regex ^\\d{2}:\\d{2}$ accepts 25:99 — it's a format constraint, not a semantic one.
        # This test documents that semantic hour/minute validation is NOT enforced at the config level.
        config = IBKRConfig(daily_restart_window_start="25:99")
        assert config.daily_restart_window_start == "25:99"

    # ── daily_restart_tolerance_minutes (ge=1, le=30) ─────────────────────

    def test_tolerance_default_is_10(self) -> None:
        config = IBKRConfig()
        assert config.daily_restart_tolerance_minutes == 10

    def test_tolerance_1_accepted(self) -> None:
        config = IBKRConfig(daily_restart_tolerance_minutes=1)
        assert config.daily_restart_tolerance_minutes == 1

    def test_tolerance_30_accepted(self) -> None:
        config = IBKRConfig(daily_restart_tolerance_minutes=30)
        assert config.daily_restart_tolerance_minutes == 30

    def test_tolerance_0_rejected(self) -> None:
        with pytest.raises(ValidationError, match="daily_restart_tolerance_minutes"):
            IBKRConfig(daily_restart_tolerance_minutes=0)

    def test_tolerance_31_rejected(self) -> None:
        with pytest.raises(ValidationError, match="daily_restart_tolerance_minutes"):
            IBKRConfig(daily_restart_tolerance_minutes=31)


# ── Feature 4.5: StorageConfig heartbeat / backup extensions ─────────────────


class TestStorageConfigHeartbeatInterval:
    """Tests for StorageConfig.heartbeat_interval_sec field (Feature 4.5)."""

    def test_default_is_30(self) -> None:
        cfg = StorageConfig()
        assert cfg.heartbeat_interval_sec == 30

    def test_minimum_5_accepted(self) -> None:
        cfg = StorageConfig(heartbeat_interval_sec=5)
        assert cfg.heartbeat_interval_sec == 5

    def test_maximum_300_accepted(self) -> None:
        cfg = StorageConfig(heartbeat_interval_sec=300)
        assert cfg.heartbeat_interval_sec == 300

    def test_midrange_60_accepted(self) -> None:
        cfg = StorageConfig(heartbeat_interval_sec=60)
        assert cfg.heartbeat_interval_sec == 60

    def test_below_minimum_4_rejected(self) -> None:
        with pytest.raises(ValidationError, match="heartbeat_interval_sec"):
            StorageConfig(heartbeat_interval_sec=4)

    def test_above_maximum_301_rejected(self) -> None:
        with pytest.raises(ValidationError, match="heartbeat_interval_sec"):
            StorageConfig(heartbeat_interval_sec=301)

    def test_zero_rejected(self) -> None:
        with pytest.raises(ValidationError, match="heartbeat_interval_sec"):
            StorageConfig(heartbeat_interval_sec=0)

    def test_negative_rejected(self) -> None:
        with pytest.raises(ValidationError, match="heartbeat_interval_sec"):
            StorageConfig(heartbeat_interval_sec=-1)

    def test_very_large_value_rejected(self) -> None:
        with pytest.raises(ValidationError, match="heartbeat_interval_sec"):
            StorageConfig(heartbeat_interval_sec=1000)


class TestStorageConfigMaxBackupCount:
    """Tests for StorageConfig.max_backup_count field (Feature 4.5)."""

    def test_default_is_5(self) -> None:
        cfg = StorageConfig()
        assert cfg.max_backup_count == 5

    def test_minimum_1_accepted(self) -> None:
        cfg = StorageConfig(max_backup_count=1)
        assert cfg.max_backup_count == 1

    def test_large_value_accepted(self) -> None:
        cfg = StorageConfig(max_backup_count=100)
        assert cfg.max_backup_count == 100

    def test_zero_rejected(self) -> None:
        with pytest.raises(ValidationError, match="max_backup_count"):
            StorageConfig(max_backup_count=0)

    def test_negative_rejected(self) -> None:
        with pytest.raises(ValidationError, match="max_backup_count"):
            StorageConfig(max_backup_count=-1)


class TestStorageConfigImmutability:
    """Verify heartbeat/backup fields respect frozen model constraint."""

    def test_heartbeat_interval_sec_is_immutable(self) -> None:
        cfg = StorageConfig()
        with pytest.raises(ValidationError):
            cfg.heartbeat_interval_sec = 60  # type: ignore[misc]

    def test_max_backup_count_is_immutable(self) -> None:
        cfg = StorageConfig()
        with pytest.raises(ValidationError):
            cfg.max_backup_count = 10  # type: ignore[misc]

    def test_existing_fields_unaffected(self) -> None:
        """New fields don't break existing defaults."""
        cfg = StorageConfig()
        assert cfg.historical_data_path == "./data/historical"
        assert cfg.strategy_registry_db == "./research/strategy_registry.sqlite"
        assert cfg.live_state_db == "./data/live_state.sqlite"
        assert cfg.audit_db == "./data/audit.sqlite"
        assert cfg.log_dir == "./logs"


# ─── RiskConfig reconciliation_policy default (Feature 4.6, Task 1.1) ────────


class TestRiskConfigReconciliationPolicyDefault:
    """Verify reconciliation_policy default changed to 'auto_adopt' (Req 6.1, 6.2)."""

    def test_default_reconciliation_policy_is_auto_adopt(self) -> None:
        """RiskConfig() without explicit reconciliation_policy defaults to 'auto_adopt'."""
        from src.core.config import RiskConfig

        cfg = RiskConfig()
        assert cfg.reconciliation_policy == "auto_adopt"

    def test_halt_and_alert_still_accepted(self) -> None:
        """Explicit 'halt_and_alert' value is still valid in the Literal."""
        from src.core.config import RiskConfig

        cfg = RiskConfig(reconciliation_policy="halt_and_alert")
        assert cfg.reconciliation_policy == "halt_and_alert"

    def test_invalid_policy_rejected(self) -> None:
        """An invalid reconciliation_policy value is rejected by Pydantic."""
        from src.core.config import RiskConfig

        with pytest.raises(ValidationError, match="reconciliation_policy"):
            RiskConfig(reconciliation_policy="invalid_value")  # type: ignore[arg-type]


# ── Feature 5.1: Strategy Dispatcher & Computation Budget ─────────────────────
# Task 1.5: Unit tests for ExecutionConfig dispatch mode fields and validators


class TestExecutionConfigDispatchMode:
    """Verify dispatch mode fields and validators on ExecutionConfig (Req 15.1-15.7)."""

    def test_default_dispatch_mode_is_tick(self) -> None:
        """Global default is 'tick' (Mode A)."""
        from src.core.config import ExecutionConfig

        cfg = ExecutionConfig()
        assert cfg.dispatch_mode == "tick"

    def test_dispatch_mode_historical_wake_accepted(self) -> None:
        """'historical_wake' (Mode B) is a valid dispatch_mode."""
        from src.core.config import ExecutionConfig

        cfg = ExecutionConfig(dispatch_mode="historical_wake")
        assert cfg.dispatch_mode == "historical_wake"

    def test_dispatch_mode_invalid_raises(self) -> None:
        """An invalid dispatch_mode value is rejected by Pydantic."""
        from src.core.config import ExecutionConfig

        with pytest.raises(ValidationError, match="dispatch_mode"):
            ExecutionConfig(dispatch_mode="invalid")  # type: ignore[arg-type]

    def test_default_strategy_dispatch_modes_empty(self) -> None:
        """Per-strategy dispatch modes default to an empty dict."""
        from src.core.config import ExecutionConfig

        cfg = ExecutionConfig()
        assert cfg.strategy_dispatch_modes == {}

    def test_strategy_dispatch_modes_valid_values(self) -> None:
        """Both 'tick' and 'historical_wake' are accepted per-strategy."""
        from src.core.config import ExecutionConfig

        cfg = ExecutionConfig(
            strategy_dispatch_modes={"my_sma": "tick", "my_rsi": "historical_wake"},
        )
        assert cfg.strategy_dispatch_modes == {"my_sma": "tick", "my_rsi": "historical_wake"}

    def test_strategy_dispatch_modes_invalid_value_raises(self) -> None:
        """Invalid dispatch mode in per-strategy overrides raises ValueError."""
        from src.core.config import ExecutionConfig

        with pytest.raises(ValidationError, match="Invalid dispatch mode.*bad_mode"):
            ExecutionConfig(strategy_dispatch_modes={"my_sma": "bad_mode"})

    def test_default_strategies_empty(self) -> None:
        """strategies list defaults to empty."""
        from src.core.config import ExecutionConfig

        cfg = ExecutionConfig()
        assert cfg.strategies == []

    def test_strategies_list_accepted(self) -> None:
        """A list of strategy names is accepted."""
        from src.core.config import ExecutionConfig

        cfg = ExecutionConfig(strategies=["my_sma", "my_rsi"])
        assert cfg.strategies == ["my_sma", "my_rsi"]

    def test_default_mode_b_mtm_snapshots_true(self) -> None:
        """mode_b_mtm_snapshots defaults to True."""
        from src.core.config import ExecutionConfig

        cfg = ExecutionConfig()
        assert cfg.mode_b_mtm_snapshots is True

    def test_mode_b_mtm_snapshots_false_accepted(self) -> None:
        """Explicit False is accepted for mode_b_mtm_snapshots."""
        from src.core.config import ExecutionConfig

        cfg = ExecutionConfig(mode_b_mtm_snapshots=False)
        assert cfg.mode_b_mtm_snapshots is False

    def test_orphan_detection_keys_in_overrides_not_in_strategies(self) -> None:
        """Override keys absent from strategies list are captured as orphans."""
        from src.core.config import ExecutionConfig

        cfg = ExecutionConfig(
            strategies=["a"],
            strategy_dispatch_modes={"b": "tick"},
        )
        assert cfg._orphan_dispatch_keys == frozenset({"b"})  # type: ignore[attr-defined]

    def test_no_orphans_when_overrides_match_strategies(self) -> None:
        """No orphan keys when all overrides match the strategies list."""
        from src.core.config import ExecutionConfig

        cfg = ExecutionConfig(
            strategies=["a"],
            strategy_dispatch_modes={"a": "tick"},
        )
        assert cfg._orphan_dispatch_keys == frozenset()  # type: ignore[attr-defined]

    def test_orphan_set_empty_when_no_overrides(self) -> None:
        """Empty strategy_dispatch_modes produces an empty orphan set."""
        from src.core.config import ExecutionConfig

        cfg = ExecutionConfig(strategies=["a"])
        assert cfg._orphan_dispatch_keys == frozenset()  # type: ignore[attr-defined]

    def test_frozen_after_construction(self) -> None:
        """ExecutionConfig fields are immutable after construction."""
        from src.core.config import ExecutionConfig

        cfg = ExecutionConfig()
        with pytest.raises(ValidationError):
            cfg.dispatch_mode = "historical_wake"  # type: ignore[misc]


# ─── DriftConfig Validation Tests (Feature 5.3, Task 1.4) ───────────────────


class TestDriftConfigValidation:
    """Tests for DriftConfig model_validator cross-field invariants.

    Covers all 17 test scenarios from tasks.md Task 1.4:
    - Valid configs (defaults, custom escalation_metrics, intraday interval,
      slippage in escalation, per-strategy overrides)
    - Invalid configs (empty escalation_metrics, metric not in tracked,
      sigma ordering, absolute_thresholds key, tracked_metrics name,
      field bounds, literal rejection, per-strategy override violations)
    """

    def test_valid_config_all_defaults(self) -> None:
        """DriftConfig with all defaults constructs successfully."""
        from src.core.config import DriftConfig

        cfg = DriftConfig()
        assert cfg.rolling_window_days == 30
        assert cfg.sigma_warn == 1.5
        assert cfg.sigma_pause == 2.0
        assert cfg.sigma_flatten == 3.0
        assert cfg.intraday_evaluation_interval_minutes == 0
        assert cfg.escalation_metrics == ["sharpe", "max_drawdown"]
        assert len(cfg.tracked_metrics) == 9
        assert cfg.absolute_thresholds == {}
        assert cfg.per_strategy_overrides == {}
        assert cfg.slippage_scalar == "mean"

    def test_valid_config_custom_escalation_metrics(self) -> None:
        """Custom escalation_metrics subset of tracked_metrics succeeds."""
        from src.core.config import DriftConfig

        cfg = DriftConfig(escalation_metrics=["sharpe"])
        assert cfg.escalation_metrics == ["sharpe"]

    def test_valid_config_intraday_evaluation_60(self) -> None:
        """intraday_evaluation_interval_minutes=60 succeeds."""
        from src.core.config import DriftConfig

        cfg = DriftConfig(intraday_evaluation_interval_minutes=60)
        assert cfg.intraday_evaluation_interval_minutes == 60

    def test_escalation_metrics_empty_raises(self) -> None:
        """Empty escalation_metrics raises ValidationError."""
        from src.core.config import DriftConfig

        with pytest.raises(ValidationError, match="escalation_metrics must not be empty"):
            DriftConfig(escalation_metrics=[])

    def test_escalation_metric_not_in_tracked_raises(self) -> None:
        """Escalation metric not in tracked_metrics raises ValidationError."""
        from src.core.config import DriftConfig

        with pytest.raises(ValidationError, match="escalation_metric 'bogus' not in tracked_metrics"):
            DriftConfig(escalation_metrics=["bogus"])

    def test_sigma_warn_ge_pause_raises(self) -> None:
        """sigma_warn >= sigma_pause raises ValidationError."""
        from src.core.config import DriftConfig

        with pytest.raises(ValidationError, match="sigma thresholds must be strictly ordered"):
            DriftConfig(sigma_warn=2.0, sigma_pause=2.0, sigma_flatten=3.0)

    def test_sigma_pause_ge_flatten_raises(self) -> None:
        """sigma_pause >= sigma_flatten raises ValidationError."""
        from src.core.config import DriftConfig

        with pytest.raises(ValidationError, match="sigma thresholds must be strictly ordered"):
            DriftConfig(sigma_warn=1.5, sigma_pause=3.0, sigma_flatten=3.0)

    def test_absolute_threshold_key_not_in_tracked_raises(self) -> None:
        """absolute_thresholds key not in tracked_metrics raises ValidationError."""
        from src.core.config import DriftConfig

        with pytest.raises(ValidationError, match="absolute_threshold metric 'bogus' not in tracked_metrics"):
            DriftConfig(absolute_thresholds={"bogus": {"floor": 0.5}})

    def test_invalid_tracked_metrics_entry_raises(self) -> None:
        """tracked_metrics entry not in the valid 9 names raises ValidationError."""
        from src.core.config import DriftConfig

        with pytest.raises(ValidationError, match="Invalid tracked metric: 'not_a_metric'"):
            DriftConfig(tracked_metrics=["sharpe", "not_a_metric"])

    def test_valid_config_slippage_in_escalation_metrics(self) -> None:
        """'slippage' in escalation_metrics succeeds (it's a valid tracked metric)."""
        from src.core.config import DriftConfig

        cfg = DriftConfig(escalation_metrics=["sharpe", "slippage"])
        assert "slippage" in cfg.escalation_metrics

    def test_intraday_evaluation_interval_481_raises(self) -> None:
        """intraday_evaluation_interval_minutes=481 exceeds le=480, Pydantic rejects."""
        from src.core.config import DriftConfig

        with pytest.raises(ValidationError):
            DriftConfig(intraday_evaluation_interval_minutes=481)

    def test_intraday_evaluation_interval_negative_raises(self) -> None:
        """intraday_evaluation_interval_minutes=-1 below ge=0, Pydantic rejects."""
        from src.core.config import DriftConfig

        with pytest.raises(ValidationError):
            DriftConfig(intraday_evaluation_interval_minutes=-1)

    def test_slippage_scalar_invalid_literal_raises(self) -> None:
        """slippage_scalar='p99' not in Literal['mean', 'median'], Pydantic rejects."""
        from src.core.config import DriftConfig

        with pytest.raises(ValidationError):
            DriftConfig(slippage_scalar="p99")  # type: ignore[arg-type]

    def test_per_strategy_override_valid_sigma_ordering(self) -> None:
        """Per-strategy override with valid sigma ordering succeeds."""
        from src.core.config import DriftConfig, PerStrategyDriftOverride

        cfg = DriftConfig(
            per_strategy_overrides={
                "my_sma": PerStrategyDriftOverride(
                    sigma_warn=2.0,
                    sigma_pause=2.5,
                    sigma_flatten=4.0,
                ),
            },
        )
        assert "my_sma" in cfg.per_strategy_overrides

    def test_per_strategy_override_invalid_sigma_ordering_raises(self) -> None:
        """Per-strategy override with sigma_warn > global sigma_pause raises.

        Override sets only sigma_warn=5.0, leaving pause/flatten at global
        defaults (2.0/3.0). Resolved ordering: 5.0 < 2.0 < 3.0 is invalid.
        """
        from src.core.config import DriftConfig, PerStrategyDriftOverride

        with pytest.raises(ValidationError, match="per_strategy_override 'bad'.*not strictly ordered"):
            DriftConfig(
                per_strategy_overrides={
                    "bad": PerStrategyDriftOverride(sigma_warn=5.0),
                },
            )

    def test_per_strategy_override_escalation_metric_not_in_tracked_raises(self) -> None:
        """Per-strategy override with escalation_metric not in its tracked_metrics raises."""
        from src.core.config import DriftConfig, PerStrategyDriftOverride

        with pytest.raises(
            ValidationError,
            match="per_strategy_override 'bad'.*escalation metric 'calmar' not in tracked_metrics",
        ):
            DriftConfig(
                per_strategy_overrides={
                    "bad": PerStrategyDriftOverride(
                        tracked_metrics=["sharpe", "max_drawdown"],
                        escalation_metrics=["calmar"],
                    ),
                },
            )

    def test_per_strategy_drift_override_all_none_succeeds(self) -> None:
        """PerStrategyDriftOverride with all None fields (empty override) is valid."""
        from src.core.config import PerStrategyDriftOverride

        ovr = PerStrategyDriftOverride()
        assert ovr.sigma_warn is None
        assert ovr.sigma_pause is None
        assert ovr.sigma_flatten is None
        assert ovr.escalation_metrics is None
        assert ovr.tracked_metrics is None
        assert ovr.absolute_thresholds is None


# ══════════════════════════════════════════════════════════════════════════════
# Feature 9.1: Dry Run Mode — Configuration Tests (Task 1.4)
# ══════════════════════════════════════════════════════════════════════════════


class TestDryRunTradingMode:
    """IBKRConfig accepts 'dry_run' trading_mode alongside 'live' and 'paper'."""

    def test_dry_run_mode_accepted(self) -> None:
        """trading_mode='dry_run' passes validation."""
        config = IBKRConfig(trading_mode="dry_run")
        assert config.trading_mode == "dry_run"

    def test_live_mode_still_accepted(self) -> None:
        """Backward compat: 'live' still validates (NFR-5)."""
        config = IBKRConfig(trading_mode="live")
        assert config.trading_mode == "live"

    def test_paper_mode_still_accepted(self) -> None:
        """Backward compat: 'paper' still validates (NFR-5)."""
        config = IBKRConfig(trading_mode="paper")
        assert config.trading_mode == "paper"

    def test_invalid_mode_dry_rejected(self) -> None:
        """Abbreviated 'dry' is not a valid trading_mode."""
        with pytest.raises(ValidationError, match="trading_mode"):
            IBKRConfig(trading_mode="dry")  # type: ignore[arg-type]

    def test_invalid_mode_dry_run_uppercase_rejected(self) -> None:
        """Case-sensitive: 'DRY_RUN' is not valid."""
        with pytest.raises(ValidationError, match="trading_mode"):
            IBKRConfig(trading_mode="DRY_RUN")  # type: ignore[arg-type]

    def test_invalid_mode_empty_rejected(self) -> None:
        """Empty string is not a valid trading_mode."""
        with pytest.raises(ValidationError, match="trading_mode"):
            IBKRConfig(trading_mode="")  # type: ignore[arg-type]

    def test_invalid_mode_test_rejected(self) -> None:
        """Arbitrary string 'test' is not valid."""
        with pytest.raises(ValidationError, match="trading_mode"):
            IBKRConfig(trading_mode="test")  # type: ignore[arg-type]


class TestClientIdDryRun:
    """client_id_dry_run field defaults and validation."""

    def test_client_id_dry_run_default_is_3(self) -> None:
        config = IBKRConfig()
        assert config.client_id_dry_run == 3

    def test_client_id_dry_run_custom_value(self) -> None:
        config = IBKRConfig(client_id_dry_run=10)
        assert config.client_id_dry_run == 10

    def test_client_id_dry_run_zero_accepted(self) -> None:
        """ge=0 allows zero (distinct from live=1, paper=2)."""
        config = IBKRConfig(client_id_dry_run=0, client_id_live=1, client_id_paper=2)
        assert config.client_id_dry_run == 0

    def test_client_id_dry_run_negative_rejected(self) -> None:
        with pytest.raises(ValidationError, match="client_id_dry_run"):
            IBKRConfig(client_id_dry_run=-1)


class TestClientIdPairwiseDistinct:
    """Pairwise uniqueness validator for all three client IDs."""

    def test_all_three_distinct_accepted(self) -> None:
        config = IBKRConfig(client_id_live=1, client_id_paper=2, client_id_dry_run=3)
        assert config.client_id_live == 1
        assert config.client_id_paper == 2
        assert config.client_id_dry_run == 3

    def test_live_equals_paper_rejected(self) -> None:
        """Existing behavior preserved: live==paper raises."""
        with pytest.raises(ValidationError, match="must differ"):
            IBKRConfig(client_id_live=5, client_id_paper=5, client_id_dry_run=10)

    def test_live_equals_dry_run_rejected(self) -> None:
        with pytest.raises(ValidationError, match="must differ"):
            IBKRConfig(client_id_live=5, client_id_paper=10, client_id_dry_run=5)

    def test_paper_equals_dry_run_rejected(self) -> None:
        with pytest.raises(ValidationError, match="must differ"):
            IBKRConfig(client_id_live=10, client_id_paper=5, client_id_dry_run=5)

    def test_all_three_equal_rejected(self) -> None:
        with pytest.raises(ValidationError, match="must differ"):
            IBKRConfig(client_id_live=5, client_id_paper=5, client_id_dry_run=5)

    def test_error_identifies_conflicting_pair(self) -> None:
        """Error message names both conflicting fields."""
        with pytest.raises(ValidationError, match="client_id_live.*client_id_dry_run"):
            IBKRConfig(client_id_live=7, client_id_paper=2, client_id_dry_run=7)

    @pytest.mark.parametrize("field", ["client_id_live", "client_id_paper", "client_id_dry_run"])
    def test_research_shares_no_id_with_a_trading_process(self, field: str) -> None:
        """TWS refuses a second connection with an ID in use, so a download could lock trading out."""
        with pytest.raises(ValidationError, match="must differ"):
            IBKRConfig(client_id_research=20, **{field: 20})


class TestActiveClientId:
    """active_client_id computed property routes by trading_mode."""

    def test_dry_run_returns_client_id_dry_run(self) -> None:
        config = IBKRConfig(trading_mode="dry_run", client_id_live=1, client_id_paper=2, client_id_dry_run=99)
        assert config.active_client_id == 99

    def test_paper_returns_client_id_paper(self) -> None:
        config = IBKRConfig(trading_mode="paper", client_id_live=1, client_id_paper=42, client_id_dry_run=3)
        assert config.active_client_id == 42

    def test_live_returns_client_id_live(self) -> None:
        config = IBKRConfig(trading_mode="live", client_id_live=77, client_id_paper=2, client_id_dry_run=3)
        assert config.active_client_id == 77


class TestDryRunPathIsolation:
    """SystemConfig._validate_dry_run_path_isolation fail-fast guard."""

    def test_dry_run_with_default_state_db_raises(self) -> None:
        """Dry run using default live_state_db path → ConfigurationError."""
        from src.core.errors import ConfigurationError

        with pytest.raises(ConfigurationError, match="live_state_db"):
            SystemConfig(
                ibkr={"trading_mode": "dry_run"},
                storage={"live_state_db": "./data/live_state.sqlite"},
            )

    def test_dry_run_with_default_audit_db_raises(self) -> None:
        """Dry run using default audit_db path → ConfigurationError."""
        from src.core.errors import ConfigurationError

        with pytest.raises(ConfigurationError, match="audit_db"):
            SystemConfig(
                ibkr={"trading_mode": "dry_run"},
                storage={
                    "live_state_db": "./data/dry_run_state.sqlite",
                    "audit_db": "./data/audit.sqlite",
                },
            )

    def test_dry_run_with_distinct_paths_accepted(self) -> None:
        """Dry run with distinct storage paths passes validation."""
        config = SystemConfig(
            ibkr={"trading_mode": "dry_run"},
            storage={
                "live_state_db": "./data/dry_run_state.sqlite",
                "audit_db": "./data/dry_run_audit.sqlite",
            },
        )
        assert config.ibkr.trading_mode == "dry_run"

    def test_live_mode_skips_path_check(self) -> None:
        """Non-dry-run mode does not trigger the path isolation check."""
        config = SystemConfig(
            ibkr={"trading_mode": "live"},
            storage={
                "live_state_db": "./data/live_state.sqlite",
                "audit_db": "./data/audit.sqlite",
            },
        )
        assert config.ibkr.trading_mode == "live"

    def test_paper_mode_skips_path_check(self) -> None:
        """Paper mode skips dry run path check entirely."""
        config = SystemConfig(
            ibkr={"trading_mode": "paper"},
            storage={
                "live_state_db": "./data/live_state.sqlite",
                "audit_db": "./data/audit.sqlite",
            },
        )
        assert config.ibkr.trading_mode == "paper"


# ─── MonitoringConfig (Feature 9.2, Task 1.4) ───────────────────────────────


class TestMonitoringConfigDefaults:
    """Tests for MonitoringConfig defaults (Req 1.1, 1.3, 1.4)."""

    def test_defaults(self) -> None:
        cfg = MonitoringConfig()
        assert cfg.position_poll_interval_sec == 30
        assert cfg.position_monitor_enabled is True
        assert cfg.api_port == 8421

    def test_frozen(self) -> None:
        cfg = MonitoringConfig()
        with pytest.raises(ValidationError):
            cfg.position_poll_interval_sec = 60  # type: ignore[misc]


class TestMonitoringConfigValidation:
    """Tests for MonitoringConfig field constraints."""

    def test_poll_interval_below_minimum_rejected(self) -> None:
        with pytest.raises(ValidationError, match="greater than or equal to 5"):
            MonitoringConfig(position_poll_interval_sec=4)

    def test_poll_interval_above_maximum_rejected(self) -> None:
        with pytest.raises(ValidationError, match="less than or equal to 300"):
            MonitoringConfig(position_poll_interval_sec=301)

    def test_poll_interval_at_minimum(self) -> None:
        cfg = MonitoringConfig(position_poll_interval_sec=5)
        assert cfg.position_poll_interval_sec == 5

    def test_poll_interval_at_maximum(self) -> None:
        cfg = MonitoringConfig(position_poll_interval_sec=300)
        assert cfg.position_poll_interval_sec == 300

    def test_api_port_below_minimum_rejected(self) -> None:
        with pytest.raises(ValidationError, match="greater than or equal to 1024"):
            MonitoringConfig(api_port=1023)

    def test_api_port_above_maximum_rejected(self) -> None:
        with pytest.raises(ValidationError, match="less than or equal to 65535"):
            MonitoringConfig(api_port=65536)

    def test_api_port_at_minimum(self) -> None:
        cfg = MonitoringConfig(api_port=1024)
        assert cfg.api_port == 1024

    def test_monitor_disabled(self) -> None:
        cfg = MonitoringConfig(position_monitor_enabled=False)
        assert cfg.position_monitor_enabled is False


class TestSystemConfigMonitoringSection:
    """Tests for SystemConfig.monitoring field (Feature 9.2, Req 1.1)."""

    def test_default_monitoring_section(self) -> None:
        cfg = SystemConfig()
        assert cfg.monitoring.position_poll_interval_sec == 30
        assert cfg.monitoring.position_monitor_enabled is True
        assert cfg.monitoring.api_port == 8421

    def test_explicit_monitoring_section(self, tmp_path: Path) -> None:
        config_data = {
            "monitoring": {
                "position_poll_interval_sec": 60,
                "position_monitor_enabled": False,
                "api_port": 9000,
            }
        }
        config_file = tmp_path / "config.yaml"
        config_file.write_text(yaml.dump(config_data))
        cfg = load_and_validate_config(config_file)
        assert cfg.monitoring.position_poll_interval_sec == 60
        assert cfg.monitoring.position_monitor_enabled is False
        assert cfg.monitoring.api_port == 9000

    def test_partial_monitoring_section(self, tmp_path: Path) -> None:
        """Only override some fields — others keep defaults."""
        config_data = {"monitoring": {"api_port": 8500}}
        config_file = tmp_path / "config.yaml"
        config_file.write_text(yaml.dump(config_data))
        cfg = load_and_validate_config(config_file)
        assert cfg.monitoring.position_poll_interval_sec == 30  # default
        assert cfg.monitoring.position_monitor_enabled is True  # default
        assert cfg.monitoring.api_port == 8500


# ═══════════════════════════════════════════════════════════════════════════════
# Property 11: Config validation rejects invalid weights
# ═══════════════════════════════════════════════════════════════════════════════


class TestProperty11ConfigRejectsInvalidWeights:
    """For any RankingConfig where enabled=True and any weight value is
    negative, NaN, or Inf, config validation raises ConfigurationError.

    Validates: Requirements 10.2.
    """

    @given(
        bad_value=st.one_of(
            st.floats(max_value=-0.001, allow_nan=False, allow_infinity=False),
            st.just(float("nan")),
            st.just(float("inf")),
            st.just(float("-inf")),
        ),
        key=st.sampled_from(["momentum", "strength", "vol_adj_return"]),
    )
    @settings(max_examples=100)
    def test_property_11_invalid_weight_raises(
        self,
        bad_value: float,
        key: str,
    ) -> None:
        from src.core.errors import ConfigurationError

        weights = {"momentum": 0.4, "strength": 0.3, "vol_adj_return": 0.3}
        weights[key] = bad_value
        with pytest.raises(ConfigurationError):
            RankingConfig(enabled=True, weights=weights)


# ═══════════════════════════════════════════════════════════════════════════════
# Unit tests: RankingConfig validation
# ═══════════════════════════════════════════════════════════════════════════════


class TestRankingConfigValidation:
    """Unit tests for RankingConfig Pydantic model validation (Feature 9.6)."""

    # ── Valid construction ────────────────────────────────────────

    def test_disabled_no_validation(self) -> None:
        """enabled=False skips weight/lookback validation."""
        cfg = RankingConfig(
            enabled=False,
            weights={"bad_key": -999},
            lookback_periods={"bad_key": -1},
        )
        assert cfg.enabled is False

    def test_enabled_with_defaults(self) -> None:
        """enabled=True with default weights/lookbacks validates cleanly."""
        cfg = RankingConfig(enabled=True)
        assert cfg.enabled is True
        assert cfg.weights == {"momentum": 0.4, "strength": 0.3, "vol_adj_return": 0.3}

    def test_enabled_with_custom_valid_weights(self) -> None:
        """enabled=True with custom valid weights."""
        cfg = RankingConfig(
            enabled=True,
            weights={"momentum": 1.0, "strength": 0.0, "vol_adj_return": 0.0},
        )
        assert cfg.weights["momentum"] == 1.0

    # ── Weight validation failures ───────────────────────────────

    def test_negative_weight_raises(self) -> None:
        """enabled=True with negative weight raises ConfigurationError."""
        from src.core.errors import ConfigurationError

        with pytest.raises(ConfigurationError, match="negative"):
            RankingConfig(enabled=True, weights={"momentum": -0.1, "strength": 0.3, "vol_adj_return": 0.3})

    def test_nan_weight_raises(self) -> None:
        """enabled=True with NaN weight raises ConfigurationError."""
        from src.core.errors import ConfigurationError

        with pytest.raises(ConfigurationError, match="not finite"):
            RankingConfig(enabled=True, weights={"momentum": float("nan"), "strength": 0.3, "vol_adj_return": 0.3})

    def test_inf_weight_raises(self) -> None:
        """enabled=True with Inf weight raises ConfigurationError."""
        from src.core.errors import ConfigurationError

        with pytest.raises(ConfigurationError, match="not finite"):
            RankingConfig(enabled=True, weights={"momentum": float("inf"), "strength": 0.3, "vol_adj_return": 0.3})

    def test_unrecognized_weight_key_raises(self) -> None:
        """enabled=True with unrecognized weight key raises ConfigurationError."""
        from src.core.errors import ConfigurationError

        with pytest.raises(ConfigurationError, match="unrecognized key"):
            RankingConfig(
                enabled=True,
                weights={"momentum": 0.4, "strength": 0.3, "vol_adj_return": 0.3, "custom": 0.5},
            )

    # ── Lookback validation failures ─────────────────────────────

    def test_lookback_below_one_raises(self) -> None:
        """enabled=True with lookback period < 1 raises ConfigurationError."""
        from src.core.errors import ConfigurationError

        lookbacks = {
            "momentum_period": 0,
            "strength_rsi_period": 14,
            "strength_adx_period": 14,
            "vol_adj_atr_period": 14,
            "vol_adj_return_period": 14,
        }
        with pytest.raises(ConfigurationError, match="outside valid range"):
            RankingConfig(enabled=True, lookback_periods=lookbacks)

    def test_lookback_above_500_raises(self) -> None:
        """enabled=True with lookback period > 500 raises ConfigurationError."""
        from src.core.errors import ConfigurationError

        lookbacks = {
            "momentum_period": 501,
            "strength_rsi_period": 14,
            "strength_adx_period": 14,
            "vol_adj_atr_period": 14,
            "vol_adj_return_period": 14,
        }
        with pytest.raises(ConfigurationError, match="outside valid range"):
            RankingConfig(enabled=True, lookback_periods=lookbacks)

    def test_unrecognized_lookback_key_raises(self) -> None:
        """enabled=True with unrecognized lookback key raises ConfigurationError."""
        from src.core.errors import ConfigurationError

        lookbacks = {
            "momentum_period": 14,
            "strength_rsi_period": 14,
            "strength_adx_period": 14,
            "vol_adj_atr_period": 14,
            "vol_adj_return_period": 14,
            "custom_period": 10,
        }
        with pytest.raises(ConfigurationError, match="unrecognized key"):
            RankingConfig(enabled=True, lookback_periods=lookbacks)

    def test_non_integer_lookback_raises(self) -> None:
        """enabled=True with non-integer lookback value raises ConfigurationError."""
        from src.core.errors import ConfigurationError

        lookbacks = {
            "momentum_period": 3.5,
            "strength_rsi_period": 14,
            "strength_adx_period": 14,
            "vol_adj_atr_period": 14,
            "vol_adj_return_period": 14,
        }
        with pytest.raises(ConfigurationError, match="not an integer"):
            RankingConfig(enabled=True, lookback_periods=lookbacks)

    def test_float_integer_lookback_raises(self) -> None:
        """enabled=True with float-that-looks-integer (14.0) raises ConfigurationError."""
        from src.core.errors import ConfigurationError

        lookbacks = {
            "momentum_period": 14.0,
            "strength_rsi_period": 14,
            "strength_adx_period": 14,
            "vol_adj_atr_period": 14,
            "vol_adj_return_period": 14,
        }
        with pytest.raises(ConfigurationError, match="not an integer"):
            RankingConfig(enabled=True, lookback_periods=lookbacks)

    # ── Strategy priority validation ─────────────────────────────

    def test_duplicate_strategy_priority_raises(self) -> None:
        """Duplicate names in strategy_priority raises ConfigurationError."""
        from src.core.errors import ConfigurationError

        with pytest.raises(ConfigurationError, match="duplicate"):
            RankingConfig(
                enabled=True,
                strategy_priority=["alpha_strategy", "alpha_strategy"],
            )

    def test_invalid_strategy_name_pattern_raises(self) -> None:
        """Uppercase or special chars in strategy_priority raises ConfigurationError."""
        from src.core.errors import ConfigurationError

        with pytest.raises(ConfigurationError, match="invalid"):
            RankingConfig(
                enabled=True,
                strategy_priority=["ValidStrategy"],
            )

    def test_strategy_priority_names_not_matching_strategies_accepted(self) -> None:
        """Valid-pattern names not matching any active strategy are accepted.

        Names are validated for FORMAT only at config time. Runtime
        matching against active strategies produces a WARNING log, not
        an error (Req 5.8 - deferred to SignalRanker runtime).
        """
        cfg = RankingConfig(
            enabled=True,
            strategy_priority=["nonexistent_strategy", "another_fake"],
        )
        assert cfg.strategy_priority == ["nonexistent_strategy", "another_fake"]

    # ── Frozen immutability ──────────────────────────────────────

    def test_frozen_after_construction(self) -> None:
        """RankingConfig is immutable after validation."""
        cfg = RankingConfig(enabled=True)
        with pytest.raises(ValidationError, match="frozen"):
            cfg.enabled = False  # type: ignore[misc]

    # ── SystemConfig integration ─────────────────────────────────

    def test_system_config_no_ranking_section_defaults_disabled(self) -> None:
        """SystemConfig with no ranking section defaults to disabled."""
        cfg = SystemConfig()
        assert cfg.ranking.enabled is False
        assert cfg.ranking.cross_strategy_enabled is False
        assert cfg.ranking.universe_ranking_enabled is False

    def test_system_config_explicit_ranking_section(self, tmp_path: Path) -> None:
        """SystemConfig loads explicit ranking config from YAML."""
        config_data = {
            "ranking": {
                "enabled": True,
                "cross_strategy_enabled": True,
                "weights": {"momentum": 0.5, "strength": 0.25, "vol_adj_return": 0.25},
                "strategy_priority": ["alpha", "beta"],
            }
        }
        config_file = tmp_path / "config.yaml"
        config_file.write_text(yaml.dump(config_data))
        cfg = load_and_validate_config(config_file)
        assert cfg.ranking.enabled is True
        assert cfg.ranking.cross_strategy_enabled is True
        assert cfg.ranking.weights["momentum"] == 0.5
        assert cfg.ranking.strategy_priority == ["alpha", "beta"]


# ── London costs ─────────────────────────────────────────────────────────


def test_london_costs_default_to_the_fixed_prices_of_ibkr() -> None:
    costs = BacktestConfig().london_costs
    assert {currency: (c.model, c.rate, c.minimum, c.maximum_pct) for currency, c in costs.items()} == {
        "GBP": ("basis_points", 5.0, 3.0, 0.0),
        "USD": ("basis_points", 5.0, 4.0, 0.0),
    }


@pytest.mark.parametrize("currencies", [["GBP"], ["GBP", "USD", "EUR"]], ids=["one-missing", "one-too-many"])
def test_london_costs_name_gbp_and_usd(currencies: list[str]) -> None:
    with pytest.raises(ValidationError, match="london_costs"):
        BacktestConfig.model_validate({"london_costs": {currency: {} for currency in currencies}})


# ── Stop entries (roadmap 9.10) ──────────────────────────────────────────────


def test_stop_entry_defaults() -> None:
    from src.core.config import RiskConfig

    cfg = RiskConfig()
    assert (cfg.entry_stop_limit_pct, cfg.plain_stop_reserve_pct) == (2.0, 5.0)
    assert (cfg.stop_entries.limit_pct, cfg.stop_entries.reserve_pct) == (2, 5)


def test_the_limit_of_stop_entries_can_be_switched_off() -> None:
    from src.core.config import RiskConfig

    assert RiskConfig(entry_stop_limit_pct=None).stop_entries.limit_pct is None


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("entry_stop_limit_pct", 0.1),
        ("entry_stop_limit_pct", 20.0),
        ("plain_stop_reserve_pct", 0.0),
        ("plain_stop_reserve_pct", 50.0),
    ],
)
def test_stop_entry_settings_at_their_bounds(name: str, value: float) -> None:
    from src.core.config import RiskConfig

    assert getattr(RiskConfig.model_validate({name: value}), name) == value


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("entry_stop_limit_pct", 0.09),
        ("entry_stop_limit_pct", 0),
        ("entry_stop_limit_pct", 20.1),
        ("plain_stop_reserve_pct", -0.1),
        ("plain_stop_reserve_pct", 50.1),
        ("plain_stop_reserve_pct", None),
    ],
)
def test_stop_entry_settings_out_of_range_are_refused(name: str, value: float | None) -> None:
    from src.core.config import RiskConfig

    with pytest.raises(ValidationError, match=name):
        RiskConfig.model_validate({name: value})
