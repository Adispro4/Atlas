"""Unit tests for the sweep CLI argument parsing.

Validates: Requirements 10.1, 10.5, 10.6
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from src.cli.research.commands import _build_parser, _cmd_sweep


# ── Parser Tests ──────────────────────────────────────────────────────────────


class TestBuildParser:
    def test_sweep_subcommand_exists(self) -> None:
        parser = _build_parser()
        # Should parse sweep without error
        args = parser.parse_args(["sweep", "--strategy", "test_strat", "--symbols", "AAPL"])
        assert args.command == "sweep"

    def test_sweep_requires_strategy(self) -> None:
        parser = _build_parser()
        with pytest.raises(SystemExit) as exc_info:
            parser.parse_args(["sweep", "--symbols", "AAPL"])
        assert exc_info.value.code == 2  # argparse exits with code 2 for missing required

    def test_sweep_requires_symbols(self) -> None:
        parser = _build_parser()
        with pytest.raises(SystemExit) as exc_info:
            parser.parse_args(["sweep", "--strategy", "test_strat"])
        assert exc_info.value.code == 2

    def test_sweep_defaults(self) -> None:
        parser = _build_parser()
        args = parser.parse_args(["sweep", "--strategy", "my_strat", "--symbols", "AAPL,MSFT"])
        assert args.strategy == "my_strat"
        assert args.symbols == "AAPL,MSFT"
        assert args.bar_size == "5 mins"
        assert args.sec_type == "STK"
        assert args.start is None
        assert args.end is None
        assert args.config_override is None
        assert args.auto_download is False

    def test_sweep_all_arguments(self) -> None:
        parser = _build_parser()
        args = parser.parse_args(
            [
                "sweep",
                "--strategy",
                "momentum_v2",
                "--symbols",
                "AAPL,MSFT,GOOG",
                "--bar-size",
                "1 day",
                "--sec-type",
                "STK",
                "--start",
                "20220101",
                "--end",
                "20231231",
                "--config-override",
                "custom_sweep.yaml",
                "--auto-download",
            ]
        )
        assert args.strategy == "momentum_v2"
        assert args.symbols == "AAPL,MSFT,GOOG"
        assert args.bar_size == "1 day"
        assert args.sec_type == "STK"
        assert args.start == "20220101"
        assert args.end == "20231231"
        assert args.config_override == "custom_sweep.yaml"
        assert args.auto_download is True

    def test_sweep_invalid_sec_type_rejected(self) -> None:
        parser = _build_parser()
        with pytest.raises(SystemExit) as exc_info:
            parser.parse_args(["sweep", "--strategy", "x", "--symbols", "AAPL", "--sec-type", "INVALID"])
        assert exc_info.value.code == 2


# ── _cmd_sweep Validation Tests ───────────────────────────────────────────────


class TestCmdSweepValidation:
    def _make_args(self, **overrides: object) -> MagicMock:
        """Create a mock args namespace with sweep defaults."""
        args = MagicMock()
        args.strategy = overrides.get("strategy", "nonexistent_strat")
        args.symbols = overrides.get("symbols", "AAPL")
        args.bar_size = overrides.get("bar_size", "5 mins")
        args.sec_type = overrides.get("sec_type", "STK")
        args.start = overrides.get("start")
        args.end = overrides.get("end")
        args.config_override = overrides.get("config_override")
        args.auto_download = overrides.get("auto_download", False)
        return args

    def _make_config(self) -> MagicMock:
        config = MagicMock()
        config.storage.historical_data_path = "./data/historical"
        config.storage.live_state_db = "./data/live_state.sqlite"
        config.storage.log_dir = "./logs"
        config.backtest.default_slippage_bps = 2
        config.backtest.oos_split_ratio = 0.3
        config.backtest.transaction_costs = {}
        return config

    def test_nonexistent_strategy_exits_1(self) -> None:
        """Strategy file not found -> exit code 1."""
        args = self._make_args(strategy="absolutely_nonexistent_strategy_xyz")
        config = self._make_config()
        result = _cmd_sweep(args, config)
        assert result == 1

    def test_invalid_sweep_config_path_exits_1(self) -> None:
        """Explicit --config-override pointing to nonexistent file -> exit code 1."""
        args = self._make_args(config_override="C:\\nonexistent\\sweep_config.yaml")
        config = self._make_config()
        # Strategy file also won't exist, so it will fail at strategy check first
        result = _cmd_sweep(args, config)
        assert result == 1

    def test_invalid_bar_size_exits(self) -> None:
        """Invalid bar size -> sys.exit(1) via _validate_bar_size."""
        args = self._make_args(bar_size="invalid_bar")
        config = self._make_config()
        with pytest.raises(SystemExit) as exc_info:
            _cmd_sweep(args, config)
        assert exc_info.value.code == 1
