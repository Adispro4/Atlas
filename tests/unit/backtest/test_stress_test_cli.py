"""CLI integration tests for research.py stress-test subcommand (Feature 3.6)."""

import argparse

import pytest

from src.cli.research.commands import _build_parser, _cmd_stress_test
from src.cli.shared import _parse_symbols_arg
from src.core.config import SystemConfig


# ─── Helpers ─────────────────────────────────────────────────────────────────


def _make_args(**overrides: object) -> argparse.Namespace:
    """Build a minimal argparse Namespace for stress-test subcommand."""
    defaults = {
        "command": "stress-test",
        "config": None,
        "strategy": "test_strategy",
        "symbols": None,
        "bar_size": None,
        "start": None,
        "end": None,
        "scenario": None,
        "run_all_scenarios": False,
        "compare": False,
        "sec_type": "STK",
        "limit": 100,
    }
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


def _make_config() -> SystemConfig:
    """Build a minimal SystemConfig for testing."""
    return SystemConfig()


# ═══════════════════════════════════════════════════════════════════════════════
# Parser Tests
# ═══════════════════════════════════════════════════════════════════════════════


class TestStressTestParser:
    """Tests for stress-test subparser argument parsing."""

    def test_parser_has_stress_test_subcommand(self) -> None:
        parser = _build_parser()
        args = parser.parse_args(["stress-test", "--strategy", "my_strat", "--start", "20200201", "--end", "20200430"])
        assert args.command == "stress-test"
        assert args.strategy == "my_strat"
        assert args.start == "20200201"
        assert args.end == "20200430"

    def test_parser_strategy_required(self) -> None:
        parser = _build_parser()
        with pytest.raises(SystemExit):
            parser.parse_args(["stress-test", "--start", "20200201", "--end", "20200430"])

    def test_parser_defaults(self) -> None:
        parser = _build_parser()
        args = parser.parse_args(["stress-test", "--strategy", "x", "--compare"])
        assert args.symbols is None
        assert args.bar_size is None
        assert args.start is None
        assert args.end is None
        assert args.scenario is None
        assert args.run_all_scenarios is False
        assert args.compare is True
        assert args.sec_type == "STK"
        assert args.limit == 100

    def test_parser_all_args(self) -> None:
        parser = _build_parser()
        args = parser.parse_args(
            [
                "stress-test",
                "--strategy",
                "my_strat",
                "--symbols",
                "AAPL,MSFT",
                "--bar-size",
                "5 mins",
                "--start",
                "20200201",
                "--end",
                "20200430",
                "--sec-type",
                "FUT",
                "--limit",
                "50",
            ]
        )
        assert args.strategy == "my_strat"
        assert args.symbols == "AAPL,MSFT"
        assert args.bar_size == "5 mins"
        assert args.start == "20200201"
        assert args.end == "20200430"
        assert args.sec_type == "FUT"
        assert args.limit == 50

    def test_parser_scenario_flag(self) -> None:
        parser = _build_parser()
        args = parser.parse_args(["stress-test", "--strategy", "x", "--scenario", "COVID crash"])
        assert args.scenario == "COVID crash"

    def test_parser_run_all_scenarios_flag(self) -> None:
        parser = _build_parser()
        args = parser.parse_args(["stress-test", "--strategy", "x", "--run-all-scenarios"])
        assert args.run_all_scenarios is True


# ═══════════════════════════════════════════════════════════════════════════════
# Validation & Mode Dispatch Tests
# ═══════════════════════════════════════════════════════════════════════════════


class TestStressTestCmdValidation:
    """Tests for _cmd_stress_test argument validation and mode dispatch."""

    def test_invalid_strategy_name_rejected(self) -> None:
        """Strategy name with invalid pattern rejected with exit code 1."""
        args = _make_args(strategy="INVALID_NAME!")
        config = _make_config()
        result = _cmd_stress_test(args, config)
        assert result == 1

    def test_mutual_exclusivity_scenario_with_start_end(self) -> None:
        """--scenario combined with --start/--end rejected."""
        args = _make_args(scenario="COVID crash", start="20200201", end="20200430")
        config = _make_config()
        result = _cmd_stress_test(args, config)
        assert result == 1

    def test_mutual_exclusivity_compare_with_start_end(self) -> None:
        """--compare combined with --start/--end rejected."""
        args = _make_args(compare=True, start="20200201", end="20200430")
        config = _make_config()
        result = _cmd_stress_test(args, config)
        assert result == 1

    def test_mutual_exclusivity_run_all_with_scenario(self) -> None:
        """--run-all-scenarios combined with --scenario rejected."""
        args = _make_args(run_all_scenarios=True, scenario="COVID crash")
        config = _make_config()
        result = _cmd_stress_test(args, config)
        assert result == 1

    def test_no_mode_specified_rejected(self) -> None:
        """Neither scenario nor dates nor compare specified → usage error."""
        args = _make_args()  # All None/False
        config = _make_config()
        result = _cmd_stress_test(args, config)
        assert result == 1

    def test_ad_hoc_missing_end_rejected(self) -> None:
        """--start without --end rejected."""
        args = _make_args(start="20200201")
        config = _make_config()
        # This counts as mode_count=1 (start is not None), so passes mutual exclusivity
        # but fails the ad-hoc mode validation (needs both start AND end)
        result = _cmd_stress_test(args, config)
        # Will fail at registry DB not found or at the ad-hoc mode validation
        assert result == 1

    def test_compare_with_no_results_exits_0(self, tmp_path) -> None:
        """--compare with no prior results prints info and exits 0."""
        import sqlite3

        # Create a minimal registry DB at the path that config will resolve to
        db_path = tmp_path / "strategy_registry.sqlite"
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "CREATE TABLE strategies (strategy_name TEXT PRIMARY KEY, status TEXT, "
            "optimized_parameters TEXT, metrics_json TEXT, source_hash TEXT)"
        )
        conn.commit()
        conn.close()

        # Also create the historical data path so ParquetStore doesn't fail
        hist_path = tmp_path / "historical"
        hist_path.mkdir()

        config = SystemConfig(storage={"strategy_registry_db": str(db_path), "historical_data_path": str(hist_path)})
        args = _make_args(strategy="test_strat", compare=True)

        result = _cmd_stress_test(args, config)
        assert result == 0

    def test_run_all_scenarios_empty_config_exits_0(self, tmp_path) -> None:
        """--run-all-scenarios with empty config prints info and exits 0."""
        import sqlite3

        db_path = tmp_path / "strategy_registry.sqlite"
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "CREATE TABLE strategies (strategy_name TEXT PRIMARY KEY, status TEXT, "
            "optimized_parameters TEXT, metrics_json TEXT, source_hash TEXT)"
        )
        conn.commit()
        conn.close()

        hist_path = tmp_path / "historical"
        hist_path.mkdir()

        # Empty stress_test.scenarios list (default)
        config = SystemConfig(storage={"strategy_registry_db": str(db_path), "historical_data_path": str(hist_path)})
        args = _make_args(strategy="test_strat", run_all_scenarios=True)

        result = _cmd_stress_test(args, config)
        assert result == 0


# ═══════════════════════════════════════════════════════════════════════════════
# Symbol Parsing Tests
# ═══════════════════════════════════════════════════════════════════════════════


class TestParseSymbolsArg:
    """Tests for _parse_symbols_arg helper function."""

    def test_single_symbol(self) -> None:
        assert _parse_symbols_arg("AAPL") == ["AAPL"]

    def test_multiple_symbols(self) -> None:
        assert _parse_symbols_arg("AAPL,MSFT,GOOG") == ["AAPL", "MSFT", "GOOG"]

    def test_whitespace_stripped(self) -> None:
        assert _parse_symbols_arg(" AAPL , MSFT , GOOG ") == ["AAPL", "MSFT", "GOOG"]

    def test_empty_tokens_filtered(self) -> None:
        assert _parse_symbols_arg("AAPL,,MSFT,,,") == ["AAPL", "MSFT"]

    def test_all_empty_returns_empty(self) -> None:
        assert _parse_symbols_arg(",,,") == []

    def test_whitespace_only_returns_empty(self) -> None:
        assert _parse_symbols_arg("  ,  ,  ") == []

    def test_bar_size_with_spaces_in_symbols(self) -> None:
        """Verify symbols with dots work correctly."""
        assert _parse_symbols_arg("BRK.B,ES_FUT") == ["BRK.B", "ES_FUT"]
