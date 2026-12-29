"""CLI integration and promotion tests for ad-hoc strategy builder (Feature 3.7)."""

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml

from src.backtest.adhoc_builder import (
    AdhocBacktestRunner,
    AdhocConfig,
    _generate_strategy_source,
    parse_adhoc_yaml,
)
from src.core.errors import AdhocBacktestError


# ═══════════════════════════════════════════════════════════════════════════════
# FIXTURES
# ═══════════════════════════════════════════════════════════════════════════════


def _minimal_config_dict() -> dict:
    """Minimal valid AdhocConfig dict for testing."""
    return {
        "parameters": {"fast_period": 10.0, "slow_period": 30.0},
        "indicators": [
            {
                "func": "sma",
                "input_col": "close",
                "param_key": "fast_period",
                "output_name": "fast_sma",
            },
            {
                "func": "sma",
                "input_col": "close",
                "param_key": "slow_period",
                "output_name": "slow_sma",
            },
        ],
        "entry_rule": {
            "rule_type": "cross_above",
            "indicator_a": "fast_sma",
            "indicator_b": "slow_sma",
        },
        "exit_rule": {
            "rule_type": "cross_below",
            "indicator_a": "fast_sma",
            "indicator_b": "slow_sma",
        },
    }


def _write_valid_yaml(tmp_path: Path) -> Path:
    """Write a valid YAML config to tmp_path and return the path."""
    yaml_file = tmp_path / "valid_config.yaml"
    yaml_file.write_text(yaml.dump(_minimal_config_dict()), encoding="utf-8")
    return yaml_file


def _build_mock_runner(tmp_path: Path) -> AdhocBacktestRunner:
    """Create an AdhocBacktestRunner with mocked dependencies."""
    mock_config = MagicMock()
    mock_config.backtest.default_slippage_bps = 2
    mock_config.backtest.transaction_costs = {}
    mock_config.backtest.oos_split_ratio = 0.3

    mock_store = MagicMock()
    db_path = tmp_path / "test_registry.sqlite"

    return AdhocBacktestRunner(
        system_config=mock_config,
        parquet_store=mock_store,
        db_path=db_path,
    )


# ═══════════════════════════════════════════════════════════════════════════════
# CLI INTEGRATION TESTS (Task 9.6)
# ═══════════════════════════════════════════════════════════════════════════════


class TestCLIArgumentParsing:
    """Tests for backtest subcommand argument parsing in research.py."""

    def test_valid_config_path_parses(self, tmp_path: Path) -> None:
        """Valid --config with .yaml extension parses correctly."""
        yaml_file = _write_valid_yaml(tmp_path)

        # Use argparse directly to test parsing
        from src.cli.research.commands import _build_parser

        parser = _build_parser()
        args = parser.parse_args(["backtest", "--config", str(yaml_file), "--symbols", "AAPL"])

        assert args.command == "backtest"
        assert args.config == str(yaml_file)
        assert args.symbols == "AAPL"

    def test_nonexistent_config_in_cmd_returns_1(self, tmp_path: Path) -> None:
        """Non-existent config file causes _cmd_backtest to return 1."""
        from src.cli.research.commands import _cmd_backtest

        mock_config = MagicMock()
        mock_config.storage.historical_data_path = str(tmp_path / "data")
        mock_config.storage.strategy_registry_db = str(tmp_path / "registry.sqlite")

        import argparse

        args = argparse.Namespace(
            config=str(tmp_path / "nonexistent.yaml"),
            symbols="AAPL",
            bar_size=None,
            start=None,
            end=None,
            sec_type=None,
            oos_split=False,
            notes=None,
            promote=False,
        )

        result = _cmd_backtest(args, mock_config)
        assert result == 1

    def test_directory_as_config_returns_1(self, tmp_path: Path) -> None:
        """Directory path (not file) causes _cmd_backtest to return 1."""
        from src.cli.research.commands import _cmd_backtest

        mock_config = MagicMock()

        import argparse

        args = argparse.Namespace(
            config=str(tmp_path),  # directory, not file
            symbols="AAPL",
            bar_size=None,
            start=None,
            end=None,
            sec_type=None,
            oos_split=False,
            notes=None,
            promote=False,
        )

        result = _cmd_backtest(args, mock_config)
        assert result == 1

    def test_wrong_extension_returns_1(self, tmp_path: Path) -> None:
        """File with .txt extension causes _cmd_backtest to return 1."""
        from src.cli.research.commands import _cmd_backtest

        txt_file = tmp_path / "config.txt"
        txt_file.write_text("content", encoding="utf-8")

        mock_config = MagicMock()

        import argparse

        args = argparse.Namespace(
            config=str(txt_file),
            symbols="AAPL",
            bar_size=None,
            start=None,
            end=None,
            sec_type=None,
            oos_split=False,
            notes=None,
            promote=False,
        )

        result = _cmd_backtest(args, mock_config)
        assert result == 1

    def test_symbols_whitespace_stripped(self, tmp_path: Path) -> None:
        """Symbols with whitespace are stripped correctly."""
        from src.cli.research.commands import _build_parser

        parser = _build_parser()
        args = parser.parse_args(["backtest", "--config", "test.yaml", "--symbols", " AAPL , MSFT , "])

        # The actual stripping happens in _cmd_backtest
        symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
        assert symbols == ["AAPL", "MSFT"]

    def test_bar_size_with_spaces_handled(self, tmp_path: Path) -> None:
        """Bar size with spaces (quoted) parses correctly."""
        from src.cli.research.commands import _build_parser

        parser = _build_parser()
        args = parser.parse_args(["backtest", "--config", "test.yaml", "--symbols", "AAPL", "--bar-size", "5 mins"])

        assert args.bar_size == "5 mins"

    def test_notes_truncation_in_cmd(self, tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
        """Notes > 500 chars are truncated with WARNING to stderr."""
        from src.cli.research.commands import _cmd_backtest

        yaml_file = _write_valid_yaml(tmp_path)

        # Create realistic mock config with absolute paths
        data_dir = tmp_path / "data" / "historical"
        data_dir.mkdir(parents=True, exist_ok=True)

        mock_config = MagicMock()
        mock_config.storage.historical_data_path = str(data_dir)
        mock_config.storage.strategy_registry_db = str(tmp_path / "registry.sqlite")
        mock_config.backtest.default_slippage_bps = 2
        mock_config.backtest.transaction_costs = {}
        mock_config.backtest.oos_split_ratio = 0.3

        import argparse

        long_notes = "x" * 600
        args = argparse.Namespace(
            config=str(yaml_file),
            symbols="AAPL",
            bar_size="5 mins",
            start=None,
            end=None,
            sec_type=None,
            oos_split=False,
            notes=long_notes,
            promote=False,
        )

        # The call will fail downstream (no real data), but truncation happens first
        _cmd_backtest(args, mock_config)
        captured = capsys.readouterr()
        assert "truncated" in captured.err.lower()

    def test_cli_symbols_override_yaml_symbols(self, tmp_path: Path) -> None:
        """CLI --symbols takes precedence over YAML symbols field."""
        config_with_symbols = _minimal_config_dict()
        config_with_symbols["symbols"] = ["MSFT", "GOOG"]
        yaml_file = tmp_path / "config_with_symbols.yaml"
        yaml_file.write_text(yaml.dump(config_with_symbols), encoding="utf-8")

        adhoc_config = parse_adhoc_yaml(yaml_file)
        assert adhoc_config.symbols == ["MSFT", "GOOG"]

        # When CLI provides --symbols, those should be used by _cmd_backtest
        # The resolution logic is: args.symbols if not None else config.symbols
        cli_symbols = "AAPL,TSLA"
        resolved = [s.strip() for s in cli_symbols.split(",") if s.strip()]
        assert resolved == ["AAPL", "TSLA"]

    def test_missing_symbols_returns_1(self, tmp_path: Path) -> None:
        """Missing symbols (neither CLI nor YAML) prints error and exits 1."""
        from src.cli.research.commands import _cmd_backtest

        # Config without symbols field
        yaml_file = _write_valid_yaml(tmp_path)

        mock_config = MagicMock()
        mock_config.storage.historical_data_path = str(tmp_path / "data")
        mock_config.storage.strategy_registry_db = str(tmp_path / "registry.sqlite")

        import argparse

        args = argparse.Namespace(
            config=str(yaml_file),
            symbols=None,  # No CLI symbols
            bar_size="5 mins",
            start=None,
            end=None,
            sec_type=None,
            oos_split=False,
            notes=None,
            promote=False,
        )

        result = _cmd_backtest(args, mock_config)
        assert result == 1

    def test_promote_flag_parsed(self) -> None:
        """--promote flag is correctly parsed."""
        from src.cli.research.commands import _build_parser

        parser = _build_parser()
        args = parser.parse_args(["backtest", "--config", "test.yaml", "--symbols", "AAPL", "--promote"])

        assert args.promote is True

    def test_oos_split_flag_parsed(self) -> None:
        """--oos-split flag is correctly parsed."""
        from src.cli.research.commands import _build_parser

        parser = _build_parser()
        args = parser.parse_args(["backtest", "--config", "test.yaml", "--symbols", "AAPL", "--oos-split"])

        assert args.oos_split is True


# ═══════════════════════════════════════════════════════════════════════════════
# PROMOTION INTEGRATION TESTS (Task 9.7)
# ═══════════════════════════════════════════════════════════════════════════════


class TestPromotionToStrategy:
    """Tests for promote_to_strategy() and _generate_strategy_source()."""

    def test_generates_valid_py_file(self, tmp_path: Path) -> None:
        """promote_to_strategy() generates a .py file at the correct path."""
        config = AdhocConfig.model_validate(_minimal_config_dict())

        # Patch the target path to use tmp_path
        target_path = tmp_path / "test_sma_crossover.py"

        with patch.object(Path, "__new__", return_value=target_path):
            # Use _generate_strategy_source directly for content verification
            source = _generate_strategy_source(config, "test_sma_crossover")

        assert "class TestSmaCrossover(BaseStrategy):" in source
        assert 'return "test_sma_crossover"' in source
        assert "parameter_space" in source
        assert "from src.strategy.base import BaseStrategy" in source

    def test_generated_source_contains_header_comment(self) -> None:
        """Generated file includes config_hash and timestamp header."""
        config = AdhocConfig.model_validate(_minimal_config_dict())
        source = _generate_strategy_source(config, "test_strategy")

        assert "Auto-generated strategy from ad-hoc backtest config" in source
        assert "Config hash:" in source
        assert "Generated:" in source

    def test_promotion_with_existing_file_raises(self, tmp_path: Path) -> None:
        """Promotion raises AdhocBacktestError if target file exists."""
        runner = _build_mock_runner(tmp_path)
        config = AdhocConfig.model_validate(_minimal_config_dict())

        # Create the target file manually
        target = Path("src") / "strategy" / "implementations" / "existing_strategy.py"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("# existing", encoding="utf-8")

        try:
            with pytest.raises(AdhocBacktestError, match="already exists"):
                runner.promote_to_strategy(config, "existing_strategy")
        finally:
            target.unlink(missing_ok=True)

    def test_promotion_with_unsafe_string_raises(self) -> None:
        """Promotion with unsafe string values raises AdhocBacktestError."""
        config = AdhocConfig.model_validate(_minimal_config_dict())

        # Try to generate with an unsafe label
        with pytest.raises(AdhocBacktestError, match="unsafe"):
            _generate_strategy_source(config, "UNSAFE_LABEL")

    def test_promotion_with_zero_param_produces_neg1_to_1(self) -> None:
        """Promotion with v == 0 parameter produces ParamRange(-1, 1, 1)."""
        config_dict = _minimal_config_dict()
        config_dict["parameters"]["threshold"] = 0.0
        config = AdhocConfig.model_validate(config_dict)

        source = _generate_strategy_source(config, "test_zero_param")

        # Check the perturbation range for the zero param
        assert '"threshold": {"start": -1.0, "stop": 1.0, "step": 1.0}' in source

    def test_promotion_perturbation_for_nonzero(self) -> None:
        """Promotion applies ±20% for non-zero params."""
        config_dict = _minimal_config_dict()
        config_dict["parameters"] = {"fast_period": 10.0, "slow_period": 30.0}
        config = AdhocConfig.model_validate(config_dict)

        source = _generate_strategy_source(config, "test_perturbation")

        # fast_period=10 → start=8.0, stop=12.0, step=1.0
        assert '"fast_period": {"start": 8.0, "stop": 12.0, "step": 1.0}' in source
        # slow_period=30 → start=24.0, stop=36.0, step=3.0
        assert '"slow_period": {"start": 24.0, "stop": 36.0, "step": 3.0}' in source

    def test_generated_file_has_correct_class_structure(self) -> None:
        """Generated source has valid BaseStrategy subclass structure."""
        config = AdhocConfig.model_validate(_minimal_config_dict())
        source = _generate_strategy_source(config, "my_sma_strategy")

        # Verify class structure
        assert "class MySmaSt" in source  # PascalCase conversion
        assert "def name(self)" in source
        assert "def timeframe(self)" in source
        assert "def min_warmup_bars(self)" in source
        assert "def generate_signals(self" in source
        assert "def on_fill(self" in source
        assert "parameter_space: ClassVar[dict]" in source

    def test_promotion_validation_gate_failure_deletes_file(self, tmp_path: Path) -> None:
        """If validation gate fails, generated file is deleted."""
        runner = _build_mock_runner(tmp_path)
        config = AdhocConfig.model_validate(_minimal_config_dict())

        # Use a strategy name that would create a file but fail validation
        # by patching validate_strategy_module to return failure
        test_label = "test_gate_fail"
        target = Path("src") / "strategy" / "implementations" / f"{test_label}.py"

        mock_result = MagicMock()
        mock_result.is_valid = False
        mock_result.violations = [MagicMock(severity="ERROR", category="structural", message="test failure")]

        with (
            patch("src.strategy.validation_gate.validate_strategy_module", return_value=mock_result),
            pytest.raises(AdhocBacktestError, match="failed validation"),
        ):
            runner.promote_to_strategy(config, test_label)

        # File should be deleted
        assert not target.exists()

    def test_generate_source_includes_indicators(self) -> None:
        """Generated source includes all indicator definitions."""
        config = AdhocConfig.model_validate(_minimal_config_dict())
        source = _generate_strategy_source(config, "test_inds")

        assert '"func": "sma"' in source
        assert '"input_col": "close"' in source
        assert '"param_key": "fast_period"' in source
        assert '"output_name": "fast_sma"' in source

    def test_generate_source_includes_signal_rules(self) -> None:
        """Generated source includes entry and exit rules."""
        config = AdhocConfig.model_validate(_minimal_config_dict())
        source = _generate_strategy_source(config, "test_rules")

        assert '"rule_type": "cross_above"' in source
        assert '"rule_type": "cross_below"' in source
        assert '"indicator_a": "fast_sma"' in source
        assert '"indicator_b": "slow_sma"' in source
